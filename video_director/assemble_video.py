
#!/usr/bin/env python3
import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


PROJECTS_DIR = Path(__file__).resolve().parent / "projects"
VIDEO_FPS = 30
VIDEO_WIDTH = 1920
VIDEO_HEIGHT = 1080


def load_json(path):
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def find_audio(project_dir, data, explicit_audio=None):
    """Ищет исходную озвучку в переданном пути или данных проекта."""
    if explicit_audio:
        audio = Path(explicit_audio).expanduser().resolve()
        if not audio.is_file():
            raise FileNotFoundError(f"Аудиофайл не найден: {audio}")
        return audio

    extensions = {".wav", ".mp3", ".m4a", ".aac", ".ogg", ".flac", ".opus"}

    # Проверяем поля source и другие поля JSON, похожие на пути к аудио.
    candidates = []

    def walk(obj, key=""):
        if isinstance(obj, dict):
            for k, v in obj.items():
                walk(v, str(k).lower())
        elif isinstance(obj, list):
            for item in obj:
                walk(item, key)
        elif isinstance(obj, str):
            p = Path(obj).expanduser()
            if (
                p.suffix.lower() in extensions
                and any(word in key for word in
                        ("audio", "source", "file", "path", "voice", "sound"))
            ):
                candidates.append(p if p.is_absolute() else project_dir / p)

    walk(data)

    for candidate in candidates:
        candidate = candidate.resolve()
        if candidate.is_file():
            return candidate

    # Если путь не записан в JSON, ищем аудио внутри папки проекта.
    found = sorted(
        p for p in project_dir.rglob("*")
        if p.is_file()
        and p.suffix.lower() in extensions
        and "venv" not in p.parts
        and "images" not in p.parts
    )

    if len(found) == 1:
        return found[0]

    if found:
        print("Найдено несколько аудиофайлов:")
        for p in found:
            print(f"  {p}")
        raise RuntimeError(
            "Укажи нужный файл явно через параметр --audio."
        )

    raise FileNotFoundError(
        "Не удалось найти исходную озвучку. "
        "Укажи путь через --audio /путь/к/озвучке.wav"
    )


def run_ffmpeg(args):
    print("\nЗапуск FFmpeg:")
    print(" ".join(str(a) for a in args))
    subprocess.run(args, check=True)


def main():
    parser = argparse.ArgumentParser(
        description="Собрать видео из изображений раскадровки и аудио."
    )
    parser.add_argument(
        "project",
        nargs="?",
        default=None,
        help="Путь к папке проекта",
    )
    parser.add_argument(
        "--audio",
        default=None,
        help="Путь к исходной аудиодорожке",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Перезаписать существующий video.mp4",
    )
    parser.add_argument(
        "--fps",
        type=int,
        default=VIDEO_FPS,
        help="Частота кадров итогового видео (по умолчанию 30)",
    )
    args = parser.parse_args()

    if not shutil.which("ffmpeg"):
        sys.exit("ОШИБКА: FFmpeg не найден. Установи его и повтори запуск.")

    project_dir = (
        Path(args.project).expanduser().resolve()
        if args.project
        else None
    )

    if project_dir is None:
        projects = sorted(
            (p for p in PROJECTS_DIR.iterdir()
             if p.is_dir() and (p / "storyboard.json").is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if not projects:
            sys.exit(f"Не найдены проекты в {PROJECTS_DIR}")
        project_dir = projects[0]
        print(f"Автоматически выбран последний проект: {project_dir}")

    storyboard_path = project_dir / "storyboard.json"
    if not storyboard_path.is_file():
        sys.exit(f"Не найден файл: {storyboard_path}")

    data = load_json(storyboard_path)
    storyboard = data.get("storyboard", data)
    shots = storyboard.get("shots", [])

    if not shots:
        sys.exit("В storyboard.json нет списка кадров.")

    images_dir = project_dir / "images"
    output_path = project_dir / "video.mp4"

    if output_path.exists() and not args.force:
        sys.exit(
            f"Видео уже существует: {output_path}\n"
            "Чтобы заменить его, добавь параметр --force."
        )

    audio_path = find_audio(project_dir, data, args.audio)

    print(f"\nПроект: {project_dir}")
    print(f"Кадров в раскадровке: {len(shots)}")
    print(f"Аудио: {audio_path}")
    print(f"Результат: {output_path}")

    entries = []
    total_duration = 0.0

    for i, shot in enumerate(shots, start=1):
        image_path = images_dir / f"shot_{i:03d}.png"

        if not image_path.is_file():
            # Поддерживаем JPG и WEBP, если PNG отсутствует.
            alternatives = [
                images_dir / f"shot_{i:03d}.jpg",
                images_dir / f"shot_{i:03d}.webp",
            ]
            image_path = next(
                (p for p in alternatives if p.is_file()), None
            )

        if image_path is None:
            sys.exit(
                f"Не найдено изображение для кадра {i:03d}. "
                f"Проверь папку {images_dir}"
            )

        start = float(shot.get("start_seconds", total_duration))
        end = float(
            shot.get(
                "end_seconds",
                start + float(shot.get("duration_seconds", 0)),
            )
        )
        duration = end - start

        if duration <= 0:
            sys.exit(
                f"Некорректный тайминг кадра {i}: {start}–{end}"
            )

        entries.append((image_path.resolve(), duration))
        total_duration = max(total_duration, end)

    # FFmpeg concat demuxer: задаём длительность показа каждого кадра.
    with tempfile.TemporaryDirectory(prefix="video_director_") as temp:
        concat_file = Path(temp) / "frames.txt"

        with concat_file.open("w", encoding="utf-8") as f:
            for image_path, duration in entries:
                safe_path = str(image_path).replace("'", "'\\''")
                f.write(f"file '{safe_path}'\n")
                f.write(f"duration {duration:.6f}\n")

            # Последний файл нужен concat demuxer для правильной
            # длительности последнего кадра.
            last_path = str(entries[-1][0]).replace("'", "'\\''")
            f.write(f"file '{last_path}'\n")

        video_filter = (
            f"scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}:"
            "force_original_aspect_ratio=decrease,"
            f"pad={VIDEO_WIDTH}:{VIDEO_HEIGHT}:(ow-iw)/2:(oh-ih)/2,"
            "setsar=1,format=yuv420p"
        )

        # Сначала собираем видеоряд без звука.
        silent_video = Path(temp) / "silent.mp4"

        run_ffmpeg([
            "ffmpeg", "-y",
            "-hide_banner",
            "-f", "concat",
            "-safe", "0",
            "-i", str(concat_file),
            "-vf", video_filter,
            "-r", str(args.fps),
            "-t", f"{total_duration:.6f}",
            "-an",
            "-c:v", "libx264",
            "-preset", "medium",
            "-crf", "18",
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            str(silent_video),
        ])

        # Добавляем исходный звук. Если он короче видео,
        # тишина дополняет его до конца видеоряда.
        run_ffmpeg([
            "ffmpeg", "-y",
            "-hide_banner",
            "-i", str(silent_video),
            "-i", str(audio_path),
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-c:v", "copy",
            "-c:a", "aac",
            "-b:a", "192k",
            "-af", "apad",
            "-t", f"{total_duration:.6f}",
            "-movflags", "+faststart",
            str(output_path),
        ])

    print("\nГОТОВО")
    print(f"Видео: {output_path}")
    print(f"Разрешение: {VIDEO_WIDTH}x{VIDEO_HEIGHT}")
    print(f"FPS: {args.fps}")
    print(f"Длительность по раскадровке: {total_duration:.2f} сек.")
    print(f"Кадров: {len(entries)}")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as e:
        sys.exit(f"FFmpeg завершился с ошибкой (код {e.returncode}).")
    except Exception as e:
        sys.exit(f"ОШИБКА: {e}")

