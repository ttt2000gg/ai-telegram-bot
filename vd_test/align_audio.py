#!/usr/bin/env python3

import argparse
import json
from pathlib import Path
from faster_whisper import WhisperModel
import os

os.environ["HF_HOME"] = str(
    Path.home() / "ai-telegram-bot" / "data" / "huggingface"
)

def srt_time(seconds):
    """Преобразует секунды в формат времени SRT."""
    milliseconds = max(0, round(seconds * 1000))
    hours, milliseconds = divmod(milliseconds, 3_600_000)
    minutes, milliseconds = divmod(milliseconds, 60_000)
    seconds, milliseconds = divmod(milliseconds, 1000)

    return (
        f"{hours:02}:{minutes:02}:"
        f"{seconds:02},{milliseconds:03}"
    )


def write_srt(path, records, text_key):
    """Сохраняет фразы или отдельные слова в формате SRT."""
    lines = []

    for index, record in enumerate(records, start=1):
        text = record.get(text_key, "").strip()

        if not text:
            continue

        lines.extend([
            str(index),
            f"{srt_time(record['start'])} --> "
            f"{srt_time(record['end'])}",
            text,
            "",
        ])

    Path(path).write_text(
        "\n".join(lines),
        encoding="utf-8",
    )


def main():
    parser = argparse.ArgumentParser(
        description="Распознавание речи и получение таймкодов слов"
    )

    parser.add_argument(
        "--audio",
        required=True,
        help="Путь к аудиофайлу",
    )

    parser.add_argument(
        "--output-dir",
        required=True,
        help="Каталог для результатов",
    )

    parser.add_argument(
        "--model",
        default="small",
        help="Модель Whisper",
    )

    args = parser.parse_args()

    audio_path = Path(args.audio)
    output_dir = Path(args.output_dir)

    if not audio_path.is_file():
        raise SystemExit(f"Аудиофайл не найден: {audio_path}")

    output_dir.mkdir(parents=True, exist_ok=True)

    model = WhisperModel(
        args.model,
        device="cpu",
        compute_type="int8",
        local_files_only=True,
    )

    segments, info = model.transcribe(
        str(audio_path),
        language="ru",
        word_timestamps=True,
        vad_filter=True,
        beam_size=5,
    )

    phrases = []
    words = []
    transcript_parts = []

    for segment in segments:
        phrase_text = segment.text.strip()

        if phrase_text:
            phrases.append({
                "start": round(segment.start, 3),
                "end": round(segment.end, 3),
                "text": phrase_text,
            })
            transcript_parts.append(phrase_text)

        for word in segment.words or []:
            word_text = word.word.strip()

            if not word_text:
                continue

            words.append({
                "start": round(word.start, 3),
                "end": round(word.end, 3),
                "word": word_text,
            })

    result = {
        "text": " ".join(transcript_parts),
        "phrases": phrases,
        "words": words,
    }

    # Основные данные для последующих этапов генерации.
    (output_dir / "alignment.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    # Субтитры целыми фразами.
    write_srt(
        output_dir / "phrases.srt",
        phrases,
        "text",
    )

    # Субтитры по одному слову с его таймкодами.
    write_srt(
        output_dir / "words.srt",
        words,
        "word",
    )

    # Обычный текст распознанной озвучки.
    (output_dir / "transcript.txt").write_text(
        result["text"] + "\n",
        encoding="utf-8",
    )

    print(f"Длительность аудио: {info.duration:.2f} сек.")
    print(f"Распознано фраз: {len(phrases)}")
    print(f"Распознано слов: {len(words)}")
    print(f"Результаты сохранены в: {output_dir}")


if __name__ == "__main__":
    main()

