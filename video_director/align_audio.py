#!/usr/bin/env python3
import argparse
import json
import os
import re
from pathlib import Path

from faster_whisper import WhisperModel


def srt_time(seconds):
    ms = max(0, round(seconds * 1000))
    hours, ms = divmod(ms, 3_600_000)
    minutes, ms = divmod(ms, 60_000)
    seconds, ms = divmod(ms, 1000)
    return f"{hours:02}:{minutes:02}:{seconds:02},{ms:03}"


def main():
    parser = argparse.ArgumentParser(
        description="Получение таймкодов русской речи через faster-whisper"
    )
    parser.add_argument("--audio", required=True, help="Путь к аудиофайлу внутри контейнера")
    parser.add_argument("--output-dir", required=True, help="Каталог результатов внутри контейнера")
    parser.add_argument("--model", default="small", help="Модель Whisper: small, medium и т. д.")
    parser.add_argument("--transcript", help="TXT с готовым текстом; пока используется только как справка")
    args = parser.parse_args()

    audio = Path(args.audio)
    if not audio.is_file():
        raise SystemExit(f"Аудиофайл не найден: {audio}")

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    model = WhisperModel(
        args.model,
        device="cpu",
        compute_type="int8",
        local_files_only=True,
    )

    segments, info = model.transcribe(
        str(audio),
        language="ru",
        word_timestamps=True,
        vad_filter=True,
        beam_size=5,
    )

    word_records = []
    phrase_records = []
    full_text = []

    for segment in segments:
        text = segment.text.strip()
        if text:
            phrase_records.append({
                "start": round(segment.start, 3),
                "end": round(segment.end, 3),
                "text": text,
            })
            full_text.append(text)

        for word in (segment.words or []):
            word_records.append({
                "start": round(word.start, 3),
                "end": round(word.end, 3),
                "word": word.word,
                "probability": round(word.probability, 4)
                if word.probability is not None else None,
            })

    result = {
        "audio": str(audio),
        "language": info.language,
        "duration": round(info.duration, 3),
        "text": " ".join(full_text),
        "phrases": phrase_records,
        "words": word_records,
    }

    json_path = output_dir / "alignment.json"
    json_path.write_text(
        json.dumps(result, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    def write_srt(records, text_key, path):
        with path.open("w", encoding="utf-8") as f:
            for i, item in enumerate(records, 1):
                f.write(
                    f"{i}\n"
                    f"{srt_time(item['start'])} --> {srt_time(item['end'])}\n"
                    f"{item[text_key].strip()}\n\n"
                )

    write_srt(word_records, "word", output_dir / "words.srt")
    write_srt(phrase_records, "text", output_dir / "phrases.srt")
    (output_dir / "transcript.txt").write_text(
        result["text"] + "\n", encoding="utf-8"
    )

    print(f"Язык: {info.language}")
    print(f"Длительность: {info.duration:.2f} сек.")
    print(f"Слов: {len(word_records)}")
    print(f"Фраз: {len(phrase_records)}")
    print(f"Результаты: {output_dir / 'alignment.json'}")
    print(f"Субтитры слов: {output_dir / 'words.srt'}")
    print(f"Субтитры фраз: {output_dir / 'phrases.srt'}")


if __name__ == "__main__":
    main()
