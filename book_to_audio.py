#!/usr/bin/env python3
"""
PDF-книга -> текст по главам -> mp3 по главам.

Установка:
    pip install pymupdf edge-tts

Использование:
    python book_to_audio.py BOOK.pdf --text-only     # только текст, проверить глазами
    python book_to_audio.py BOOK.pdf                 # текст + озвучка (нужен интернет)
    python book_to_audio.py BOOK.pdf --only 1 2 3    # только главы 1-3 (по номеру в списке)
    python book_to_audio.py --list-voices            # русские голоса
"""
import argparse
import asyncio
import re
import sys
from pathlib import Path

import pymupdf  # PyMuPDF

# Что не озвучиваем (по названию закладки)
SKIP_TITLES = ("Об авторах", "Об обложке")

# Шрифты с кодом: такие фрагменты пропускаем
CODE_FONTS = ("consolas", "courier", "mono")

# Поля страницы (pt): отрезаем колонтитул сверху и номер снизу
TOP_MARGIN = 60
BOTTOM_MARGIN = 30

DEFAULT_VOICE = "ru-RU-DmitryNeural"  # мужской; женский: ru-RU-SvetlanaNeural
CHUNK_CHARS = 4000  # edge-tts лучше кормить кусками


# ---------- 1. Оглавление ----------

def get_chapters(doc):
    """Верхний уровень закладок -> [(название, первая_стр, последняя_стр)] (страницы с 0)."""
    toc = [t for t in doc.get_toc() if t[0] == 1]
    chapters = []
    for i, (_, title, page) in enumerate(toc):
        start = page - 1
        end = (toc[i + 1][2] - 2) if i + 1 < len(toc) else len(doc) - 1
        title = " ".join(title.split())
        if any(title.startswith(s) for s in SKIP_TITLES):
            continue
        chapters.append((title, start, max(start, end)))
    return chapters


# ---------- 2. Извлечение текста ----------

def page_text(page):
    """Текст страницы без колонтитулов, номеров страниц и кода."""
    rect = page.rect
    clip = pymupdf.Rect(0, TOP_MARGIN, rect.width, rect.height - BOTTOM_MARGIN)
    data = page.get_text("dict", clip=clip)
    lines_out = []
    for block in data["blocks"]:
        if block.get("type") != 0:
            continue
        for line in block["lines"]:
            spans = line["spans"]
            if not spans:
                continue
            # строка набрана моноширинным шрифтом -> код
            code_chars = sum(len(s["text"]) for s in spans
                             if any(f in s["font"].lower() for f in CODE_FONTS))
            all_chars = sum(len(s["text"]) for s in spans) or 1
            if code_chars / all_chars > 0.5:
                continue
            text = "".join(s["text"] for s in spans).strip()
            if text:
                lines_out.append(text)
    return "\n".join(lines_out)


def clean(text):
    # Мягкие переносы (U+00AD) вместе с пробелом после них: "программ\u00ad ного" -> "программного"
    text = re.sub(r"\u00ad\s*", "", text)
    # Неразрывные и широкие пробелы -> обычный пробел
    text = re.sub(r"[\u00a0\u2003\u2002\u2009\u202f]", " ", text)
    # Жёсткие переносы на конце строки: "программ-\nного" -> "программного"
    text = re.sub(r"(\w)-\n(\w)", r"\1\2", text)
    # Одинокие точки и маркеры-декорации
    text = re.sub(r"^[\.\u2022•·]+(\n|$)", "", text, flags=re.M)
    # Подписи к рисункам и таблицам
    text = re.sub(r"^(Рис|Табл)\. ?\d+\.\d+.*(\n|$)", "", text, flags=re.M)
    # Строки, где только число (номера страниц, нумерация)
    text = re.sub(r"^\d{1,3}(\n|$)", "", text, flags=re.M)
    # Пробелы в начале строк (остаются после склейки страниц)
    text = re.sub(r"\n[ \t]+", "\n", text)
    # Заголовки: короткая строка без знака препинания в конце -> добавляем точку (пауза при озвучке)
    text = re.sub(r"^([^\n]{3,70}[^\s\.\!\?:;,»\)\-—])$(?=\n[A-ZА-ЯЁ])", r"\1.", text, flags=re.M)
    # Склеиваем строки внутри абзаца: перенос без точки в конце -> пробел
    text = re.sub(r"(?<![\.\!\?:;»\)])\n(?=[a-zа-яё«\(])", " ", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def extract_chapter(doc, start, end, title=""):
    raw = "\n".join(page_text(doc[p]) for p in range(start, end + 1))
    text = clean(raw)
    # Название главы озвучивается отдельно, повтор в начале текста убираем
    short = re.sub(r"^Глава \d+\.\s*", "", title)
    lines = text.split("\n")
    while lines and (lines[0].strip() in ("", short, title) or re.fullmatch(r"\d{1,2}", lines[0].strip())):
        lines.pop(0)
    return "\n".join(lines).strip()


# ---------- 3. Озвучка ----------

def split_chunks(text, limit=CHUNK_CHARS):
    """Режем по абзацам, не превышая limit символов."""
    chunks, cur = [], ""
    for para in text.split("\n"):
        para = para.strip()
        if not para:
            continue
        while len(para) > limit:  # очень длинный абзац режем по предложениям
            cut = para.rfind(". ", 0, limit)
            cut = cut + 1 if cut > 0 else limit
            chunks.append(para[:cut])
            para = para[cut:].strip()
        if len(cur) + len(para) + 1 > limit:
            chunks.append(cur)
            cur = para
        else:
            cur = f"{cur}\n{para}" if cur else para
    if cur:
        chunks.append(cur)
    return chunks


async def synth_chapter(title, text, out_path, voice, rate):
    import edge_tts
    with open(out_path, "wb") as f:
        # Название главы озвучиваем в начале
        for chunk in split_chunks(f"{title}.\n{text}"):
            for attempt in range(3):
                try:
                    comm = edge_tts.Communicate(chunk, voice, rate=rate)
                    async for msg in comm.stream():
                        if msg["type"] == "audio":
                            f.write(msg["data"])
                    break
                except Exception as e:  # сеть моргнула -> повтор
                    if attempt == 2:
                        raise
                    print(f"   повтор после ошибки: {e}")
                    await asyncio.sleep(2)


async def list_voices():
    import edge_tts
    for v in await edge_tts.list_voices():
        if v["Locale"].startswith("ru-"):
            print(v["ShortName"], "-", v["Gender"])


# ---------- main ----------

def safe_name(s):
    s = re.sub(r"[^\w\- ]", "", s, flags=re.U).strip()
    return re.sub(r"\s+", "_", s)[:60]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pdf", nargs="?")
    ap.add_argument("--out", default="audiobook")
    ap.add_argument("--voice", default=DEFAULT_VOICE)
    ap.add_argument("--rate", default="+0%", help='скорость, например "+10%%" или "-5%%"')
    ap.add_argument("--text-only", action="store_true")
    ap.add_argument("--only", nargs="*", type=int, help="номера глав из списка (с 1)")
    ap.add_argument("--list-voices", action="store_true")
    args = ap.parse_args()

    if args.list_voices:
        asyncio.run(list_voices())
        return
    if not args.pdf:
        ap.error("укажи PDF")

    doc = pymupdf.open(args.pdf)
    chapters = get_chapters(doc)
    if not chapters:
        sys.exit("В PDF нет закладок. Скажи Claude, сделаем разбивку по заголовкам.")

    out = Path(args.out)
    out.mkdir(exist_ok=True)

    print(f"Найдено разделов: {len(chapters)}")
    for n, (title, s, e) in enumerate(chapters, 1):
        if args.only and n not in args.only:
            continue
        text = extract_chapter(doc, s, e, title)
        base = f"{n:02d}_{safe_name(title)}"
        (out / f"{base}.txt").write_text(f"{title}\n\n{text}\n", encoding="utf-8")
        print(f"[{n:02d}] {title}  (стр. {s + 1}-{e + 1}, {len(text)} симв.)")
        if not args.text_only:
            mp3 = out / f"{base}.mp3"
            if mp3.exists() and mp3.stat().st_size > 0:
                print("     уже есть, пропускаю")
                continue
            asyncio.run(synth_chapter(title, text, mp3, args.voice, args.rate))
            print(f"     -> {mp3.name}")


if __name__ == "__main__":
    main()
