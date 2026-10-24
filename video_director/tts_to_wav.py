#!/usr/bin/env python3
"""
Standalone TTS runner for the local s2.cpp setup used by the Telegram bot.

Examples:
  python tts_to_wav.py --voice rick --text "Привет, это тест."
  python tts_to_wav.py --voice moriarty --input script.txt
  python tts_to_wav.py --voice rick --input script.txt --output projects/test/audio.wav

By default, output is saved to:
  projects/<timestamp>/audio.wav
relative to this script's directory.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path


# The script is intended to live in /home/t2g/project/video_director.
PROJECT_DIR = Path(__file__).resolve().parent

# Match the paths and generation flags used in the supplied Telegram bot.
S2_ROOT = Path(
    os.getenv("S2_ROOT", "/home/t2g/project/s2.cpp")
).expanduser().resolve()
S2_BIN = S2_ROOT / "build" / "s2"
S2_MODEL = S2_ROOT / "models" / "s2-pro-q4_k_m.gguf"
S2_TOKENIZER = S2_ROOT / "models" / "tokenizer.json"
S2_VOICE_DIR = S2_ROOT / "voices"

MAX_CHARS = int(os.getenv("TTS_MAX_CHARS", "100"))
TTS_TIMEOUT = int(os.getenv("TTS_TIMEOUT", "300"))


def get_ffmpeg_path() -> str:
    path = shutil.which("ffmpeg")
    if path:
        return path
    for candidate in ("/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/bin/ffmpeg"):
        if Path(candidate).exists():
            return candidate
    raise RuntimeError("FFmpeg не найден. Установи ffmpeg и проверь PATH.")


def check_setup() -> None:
    missing = [
        path for path in (S2_BIN, S2_MODEL, S2_TOKENIZER)
        if not path.exists()
    ]
    if missing:
        lines = "\n".join(f"  - {path}" for path in missing)
        raise FileNotFoundError(
            "Не найдены файлы s2.cpp:\n"
            f"{lines}\n"
            "Если s2.cpp находится в другом месте, задай переменную S2_ROOT."
        )
    if not S2_VOICE_DIR.is_dir():
        raise FileNotFoundError(f"Каталог голосовых профилей не найден: {S2_VOICE_DIR}")
    get_ffmpeg_path()


def split_sentences(text: str) -> list[str]:
    # Same sentence-splitting logic as the bot.
    return [
        part.strip()
        for part in re.split(r"(?<=[.!?…])\s+", text.strip())
        if part.strip()
    ]


def make_chunks(text: str, limit: int = MAX_CHARS) -> list[str]:
    """Group whole sentences up to the bot's approximate 100-character limit."""
    if limit < 1:
        raise ValueError("Лимит символов должен быть больше нуля.")

    chunks: list[str] = []
    current = ""

    for sentence in split_sentences(text):
        # Keep overlong single sentences intact initially; if synthesis fails,
        # generate_s2_chunk() recursively divides them into smaller pieces.
        if not current:
            current = sentence
        elif len(current) + len(sentence) + 1 <= limit:
            current += " " + sentence
        else:
            chunks.append(current)
            current = sentence

    if current:
        chunks.append(current)
    return chunks


def split_failed_text(text: str) -> tuple[str, str]:
    sentences = split_sentences(text)
    if len(sentences) >= 2:
        middle = len(sentences) // 2
        return " ".join(sentences[:middle]), " ".join(sentences[middle:])

    parts = [
        part.strip()
        for part in re.split(r"(?<=[,;:—])\s+", text)
        if part.strip()
    ]
    if len(parts) >= 2:
        middle = len(parts) // 2
        return " ".join(parts[:middle]), " ".join(parts[middle:])

    words = text.split()
    if len(words) < 2:
        raise RuntimeError(f"Не удалось разделить проблемный фрагмент: {text!r}")

    middle = len(words) // 2
    return " ".join(words[:middle]), " ".join(words[middle:])


def run_s2(command: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=TTS_TIMEOUT,
        cwd=S2_ROOT,
    )


def generate_s2_chunk(
    text: str,
    output_path: Path,
    voice: str,
    depth: int = 0,
) -> list[Path]:
    """Generate one chunk; recursively split it if s2.cpp reports a synthesis/memory failure."""
    output_path.parent.mkdir(parents=True, exist_ok=True)

    command = [
        str(S2_BIN),
        "--model", str(S2_MODEL),
        "--tokenizer", str(S2_TOKENIZER),
        "--voice", voice,
        "--voice-dir", str(S2_VOICE_DIR),
        "--text", text,
        "--vulkan", "0",
        "--gpu-layers", "-1",
        "--codec-follow-backend",
        "--output", str(output_path),
    ]

    try:
        result = run_s2(command)
    except subprocess.TimeoutExpired as exc:
        output_path.unlink(missing_ok=True)
        raise RuntimeError(
            f"Синтез превысил таймаут {TTS_TIMEOUT} секунд. "
            "Попробуй более короткий текст."
        ) from exc

    log = (result.stdout or "") + "\n" + (result.stderr or "")
    valid_wav = (
        result.returncode == 0
        and output_path.exists()
        and output_path.stat().st_size > 44
    )
    if valid_wav:
        return [output_path]

    output_path.unlink(missing_ok=True)
    low = log.lower()
    failure_markers = (
        "outofdevicememory",
        "failed to allocate",
        "allocation failed",
        "decode failed",
        "synthesis failed",
    )
    can_retry_by_splitting = any(marker in low for marker in failure_markers)

    if not can_retry_by_splitting or depth >= 8:
        raise RuntimeError(
            "Ошибка s2.cpp при генерации фрагмента:\n"
            f"{text[:300]!r}\n\n"
            f"{log[-3000:].strip() or 's2.cpp не вернул подробностей.'}"
        )

    left, right = split_failed_text(text)
    print(
        f"Предупреждение: фрагмент не обработан, разбиваю на части "
        f"(уровень {depth + 1}).",
        file=sys.stderr,
    )
    left_files = generate_s2_chunk(
        left, output_path.with_name(output_path.stem + "_a.wav"), voice, depth + 1
    )
    right_files = generate_s2_chunk(
        right, output_path.with_name(output_path.stem + "_b.wav"), voice, depth + 1
    )
    return left_files + right_files


def concat_wavs(wav_files: list[Path], output_wav: Path) -> None:
    if not wav_files:
        raise RuntimeError("Нет WAV-фрагментов для склейки.")

    ffmpeg = get_ffmpeg_path()
    output_wav.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="s2_concat_") as tmp_dir:
        concat_file = Path(tmp_dir) / "concat.txt"

        # FFmpeg concat demuxer expects paths in single quotes. Escape characters
        # that have special meaning in its file-list syntax.
        lines = []
        for wav in wav_files:
            escaped = str(wav.resolve()).replace("\\", "\\\\").replace("'", "'\\''")
            lines.append(f"file '{escaped}'")
        concat_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

        command = [
            ffmpeg,
            "-hide_banner", "-loglevel", "error", "-y",
            "-f", "concat", "-safe", "0",
            "-i", str(concat_file),
            "-vn",
            "-c:a", "pcm_s16le",
            str(output_wav),
        ]
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=TTS_TIMEOUT,
        )
        if result.returncode != 0:
            raise RuntimeError(
                "Ошибка склейки WAV через FFmpeg:\n"
                f"{result.stderr[-3000:] or 'Нет подробностей.'}"
            )

    if not output_wav.exists() or output_wav.stat().st_size <= 44:
        raise RuntimeError(f"Итоговый WAV не создан или пустой: {output_wav}")


def list_voices() -> list[str]:
    voices: set[str] = set()
    if S2_VOICE_DIR.exists():
        for file in S2_VOICE_DIR.iterdir():
            if file.is_file() and file.suffix in (".s2voice", ".voice", ""):
                voices.add(file.stem)

    if S2_BIN.exists():
        try:
            result = run_s2([
                str(S2_BIN),
                "--list-voices",
                "--voice-dir", str(S2_VOICE_DIR),
            ])
            if result.returncode == 0:
                reading = False
                for line in result.stdout.splitlines():
                    if "Saved voice profiles:" in line:
                        reading = True
                        continue
                    if reading and line.strip():
                        voices.add(line.strip())
        except (OSError, subprocess.SubprocessError):
            pass

    return sorted(voices)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Озвучивает текст через s2.cpp и сохраняет результат в WAV."
    )
    parser.add_argument("--voice", help="Имя сохранённого голосового профиля.")
    source = parser.add_mutually_exclusive_group(required=False)
    source.add_argument("--text", help="Текст для озвучки в кавычках.")
    source.add_argument("--input", type=Path, help="Путь к TXT-файлу со сценарием.")
    parser.add_argument(
        "--output",
        type=Path,
        help="Куда сохранить WAV. По умолчанию projects/<timestamp>/audio.wav.",
    )
    parser.add_argument(
        "--list-voices",
        action="store_true",
        help="Показать доступные голосовые профили и выйти.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()

    try:
        check_setup()

        if args.list_voices:
            voices = list_voices()
            print("Сохранённые голоса:")
            print("\n".join(voices) if voices else "(не найдены)")
            return 0

        if not args.voice:
            raise ValueError("Укажи голос через --voice. Список: --list-voices.")

        if args.text is not None:
            text = args.text.strip()
        elif args.input is not None:
            input_path = args.input.expanduser().resolve()
            if not input_path.is_file():
                raise FileNotFoundError(f"TXT-файл не найден: {input_path}")
            text = input_path.read_text(encoding="utf-8-sig").strip()
        else:
            raise ValueError("Укажи текст через --text или файл через --input.")

        if not text:
            raise ValueError("Текст пустой.")

        voices = list_voices()
        if voices and args.voice not in voices:
            raise ValueError(
                f"Голос {args.voice!r} не найден. Доступные: {', '.join(voices)}"
            )

        if args.output:
            output_wav = args.output.expanduser()
            if not output_wav.is_absolute():
                output_wav = PROJECT_DIR / output_wav
            output_wav = output_wav.resolve()
        else:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            output_wav = PROJECT_DIR / "projects" / timestamp / "audio.wav"

        output_wav.parent.mkdir(parents=True, exist_ok=True)
        chunks = make_chunks(text)
        print(f"Голос: {args.voice}")
        print(f"Символов: {len(text)}")
        print(f"Фрагментов: {len(chunks)}")
        print(f"Итоговый файл: {output_wav}")

        with tempfile.TemporaryDirectory(prefix="s2_tts_") as tmp:
            temp_dir = Path(tmp)
            wav_files: list[Path] = []

            for index, chunk in enumerate(chunks, start=1):
                print(f"[{index}/{len(chunks)}] Генерирую фрагмент ({len(chunk)} символов)...")
                generated = generate_s2_chunk(
                    chunk,
                    temp_dir / f"chunk_{index:04d}.wav",
                    args.voice,
                )
                wav_files.extend(generated)

            concat_wavs(wav_files, output_wav)

        print(f"\nГотово: {output_wav}")
        print(f"Размер: {output_wav.stat().st_size / (1024 * 1024):.2f} MiB")
        return 0

    except Exception as exc:
        print(f"ОШИБКА: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
