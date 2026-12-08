#!/usr/bin/env python3
"""
PDF-книга -> текст по главам -> mp3 по главам (локальная озвучка через Piper).

Установка:
    pip install pymupdf piper-tts
    brew install ffmpeg          # для сборки mp3 (macOS)

Использование:
    python book_to_audio.py BOOK.pdf --text-only     # только текст, проверить глазами
    python book_to_audio.py BOOK.pdf --only 1        # проба на одном разделе
    python book_to_audio.py BOOK.pdf                 # вся книга
"""
import argparse
import re
import shutil
import subprocess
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

# Русские голоса Piper: ru_RU-denis-medium, ru_RU-dmitri-medium (мужские),
# ru_RU-irina-medium (женский), ru_RU-ruslan-medium (мужской)
DEFAULT_VOICE = "ru_RU-denis-medium"
VOICES_DIR = Path("voices")  # сюда скачиваются модели голосов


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


# ---------- 3. Озвучка (Piper) ----------

def ensure_voice(voice):
    """Скачивает модель голоса при первом запуске. Возвращает путь к .onnx."""
    model = VOICES_DIR / f"{voice}.onnx"
    if model.exists() and (VOICES_DIR / f"{voice}.onnx.json").exists():
        return model
    VOICES_DIR.mkdir(exist_ok=True)
    print(f"Скачиваю голос {voice} (один раз, десятки МБ)...")
    r = subprocess.run([sys.executable, "-m", "piper.download_voices",
                        voice, "--download-dir", str(VOICES_DIR)])
    if r.returncode != 0 or not model.exists():
        sys.exit(
            f"Не удалось скачать голос {voice}.\n"
            f"Скачай вручную два файла ({voice}.onnx и {voice}.onnx.json) со страницы\n"
            f"https://huggingface.co/rhasspy/piper-voices/tree/main/ru/ru_RU\n"
            f"и положи их в папку {VOICES_DIR}/"
        )
    return model


def synth_chapter(title, text, out_path, model, speed, have_ffmpeg):
    """Озвучивает главу целиком одним вызовом Piper. Пишет через временные файлы."""
    wav = out_path.with_suffix(".wav")
    body = f"{title}.\n\n{text}\n"
    cmd = [sys.executable, "-m", "piper", "--model", str(model),
           "--output_file", str(wav), "--length-scale", f"{1 / speed:.3f}"]
    try:
        r = subprocess.run(cmd, input=body.encode("utf-8"), capture_output=True)
        if r.returncode != 0 or not wav.exists() or wav.stat().st_size == 0:
            err = r.stderr.decode("utf-8", errors="replace")[-800:]
            raise RuntimeError(f"Piper завершился с ошибкой:\n{err}")
        if not have_ffmpeg:
            return wav  # без ffmpeg остаётся WAV (большой)
        tmp = out_path.with_suffix(".mp3.part")
        r = subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", str(wav),
             "-codec:a", "libmp3lame", "-b:a", "64k", "-f", "mp3", str(tmp)],
            capture_output=True)
        if r.returncode != 0:
            tmp.unlink(missing_ok=True)
            raise RuntimeError("ffmpeg не смог собрать mp3:\n" + r.stderr.decode(errors="replace"))
        tmp.replace(out_path)
        wav.unlink(missing_ok=True)
        return out_path
    except BaseException:
        wav.unlink(missing_ok=True)
        raise


# ---------- main ----------

def safe_name(s):
    s = re.sub(r"[^\w\- ]", "", s, flags=re.U).strip()
    return re.sub(r"\s+", "_", s)[:60]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pdf")
    ap.add_argument("--out", default="audiobook")
    ap.add_argument("--voice", default=DEFAULT_VOICE)
    ap.add_argument("--speed", type=float, default=1.0,
                    help="скорость речи: 1.0 обычная, 1.15 быстрее, 0.9 медленнее")
    ap.add_argument("--text-only", action="store_true")
    ap.add_argument("--only", nargs="*", type=int, help="номера глав из списка (с 1)")
    args = ap.parse_args()

    doc = pymupdf.open(args.pdf)
    chapters = get_chapters(doc)
    if not chapters:
        sys.exit("В PDF нет закладок. Скажи Claude, сделаем разбивку по заголовкам.")

    model = None
    have_ffmpeg = shutil.which("ffmpeg") is not None
    if not args.text_only:
        if not have_ffmpeg:
            print("ВНИМАНИЕ: ffmpeg не найден, получатся тяжёлые WAV вместо mp3. "
                  "Установи: brew install ffmpeg")
        model = ensure_voice(args.voice)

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
        if args.text_only:
            continue
        mp3 = out / f"{base}.mp3"
        wav = out / f"{base}.wav"
        if (mp3.exists() and mp3.stat().st_size > 0) or (not have_ffmpeg and wav.exists()):
            print("     уже есть, пропускаю")
            continue
        res = synth_chapter(title, text, mp3, model, args.speed, have_ffmpeg)
        print(f"     -> {res.name}")


if __name__ == "__main__":
    main()
