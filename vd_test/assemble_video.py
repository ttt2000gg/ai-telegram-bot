import argparse
import json
import shutil
import subprocess
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description="Склеить клипы в один MP4 без звука.")
    parser.add_argument("project", help="Папка проекта")
    args = parser.parse_args()

    project_dir = Path(args.project).expanduser().resolve()
    storyboard_path = project_dir / "storyboard.json"
    if not storyboard_path.is_file():
        raise FileNotFoundError(storyboard_path)
    if not shutil.which("ffmpeg"):
        raise RuntimeError("Не найден ffmpeg. Установи его и повтори запуск.")

    data = json.loads(storyboard_path.read_text(encoding="utf-8"))
    shots = data.get("shots", [])
    records = data.get("generated_videos", {})
    clips = []
    for i, shot in enumerate(shots, 1):
        shot_id = shot.get("shot_id", f"shot_{i:03d}")
        record = records.get(shot_id, {})
        rel = record.get("path", f"clips/{shot_id}.mp4")
        path = (project_dir / rel).resolve()
        if record.get("status") != "completed" or not path.is_file():
            raise FileNotFoundError(f"Клип для {shot_id} не готов: {path}")
        clips.append(path)

    # Нормализуем видео к одинаковому кодеку/пиксельному формату и удаляем аудио.
    normalized = project_dir / "normalized"
    normalized.mkdir(exist_ok=True)
    normalized_paths = []
    for i, clip in enumerate(clips, 1):
        target = normalized / f"clip_{i:03d}.mp4"
        cmd = [
            "ffmpeg", "-y", "-i", str(clip),
            "-map", "0:v:0", "-an",
            "-vf", "fps=24,scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p",
            "-c:v", "libopenh264", "-b:v", "8M",
            "-movflags", "+faststart", str(target),
        ]
        subprocess.run(cmd, check=True)
        normalized_paths.append(target)

    concat_file = normalized / "concat.txt"
    concat_file.write_text("".join(f"file '{p.as_posix()}'\n" for p in normalized_paths), encoding="utf-8")
    output = project_dir / "video_silent.mp4"
    cmd = [
        "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_file),
        "-an", "-c:v", "libopenh264", "-b:v", "8M",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(output),
    ]
    subprocess.run(cmd, check=True)
    print(f"\nГотово: {output}")
    print("Видео собрано без звука. Дикторскую дорожку можно добавить позже.")


if __name__ == "__main__":
    main()
