import asyncio
import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.enums import ParseMode
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.types import Message
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
COMFY_URL = os.getenv("COMFY_URL", "http://127.0.0.1:8188").rstrip("/")
COMFY_DIR = Path(os.getenv("COMFY_DIR", str(Path.home() / "ai-telegram-bot/ComfyUI"))).expanduser()
COMFY_INPUT = COMFY_DIR / "input"
COMFY_OUTPUT = COMFY_DIR / "output"
DRAFT_WORKFLOW = Path(os.getenv("DRAFT_WORKFLOW", "workflows/draft_api.json"))
DECODE_WORKFLOW = Path(os.getenv("DECODE_WORKFLOW", "workflows/decode_api.json"))
BOT_API_BASE = os.getenv("BOT_API_BASE", "http://127.0.0.1:8081").rstrip("/")
CHUNK_SECONDS = 3
OUTPUT_FPS = 24
COMFY_TIMEOUT = int(os.getenv("COMFY_TIMEOUT", "7200"))
ALLOWED_USERS = {
    int(x.strip()) for x in os.getenv("ALLOWED_USERS", "").split(",")
    if x.strip().isdigit()
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
log = logging.getLogger("open-h3-bot")
gpu_lock = asyncio.Lock()


def run_cmd(args: list[str]) -> str:
    p = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if p.returncode:
        raise RuntimeError(
            f"Команда завершилась с кодом {p.returncode}:\n"
            f"{' '.join(args)}\n{p.stderr[-5000:]}"
        )
    return p.stdout.strip()


def probe_video(path: Path) -> tuple[float, bool]:
    data = json.loads(run_cmd([
        "ffprobe", "-v", "error", "-show_entries",
        "format=duration:stream=codec_type", "-of", "json", str(path)
    ]))
    duration = float(data["format"]["duration"])
    has_audio = any(s.get("codec_type") == "audio" for s in data.get("streams", []))
    return duration, has_audio


def split_video(source: Path, workdir: Path) -> list[tuple[Path, float]]:
    duration, has_audio = probe_video(source)
    count = int((duration + CHUNK_SECONDS - 1e-6) // CHUNK_SECONDS)
    if count < 1:
        count = 1
    chunks = []
    for i in range(count):
        start = i * CHUNK_SECONDS
        actual = min(CHUNK_SECONDS, duration - start)
        if actual <= 0:
            continue
        out = workdir / f"input_{i:04d}.mp4"
        # Pad the last short segment to 3s. The decoded result is trimmed back
        # to its real duration before final concatenation.
        if has_audio:
            args = [
                "ffmpeg", "-y", "-i", str(source), "-ss", f"{start:.6f}",
                "-t", str(CHUNK_SECONDS), "-map", "0:v:0", "-map", "0:a:0",
                "-vf", f"fps={OUTPUT_FPS},tpad=stop_mode=clone:stop_duration={CHUNK_SECONDS}",
                "-af", f"apad=pad_dur={CHUNK_SECONDS}",
                "-t", str(CHUNK_SECONDS), "-c:v", "libx264", "-preset", "veryfast",
                "-crf", "16", "-pix_fmt", "yuv420p", "-r", str(OUTPUT_FPS),
                "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                "-movflags", "+faststart", str(out)
            ]
        else:
            args = [
                "ffmpeg", "-y", "-i", str(source),
                "-f", "lavfi", "-t", str(CHUNK_SECONDS), "-i",
                "anullsrc=channel_layout=stereo:sample_rate=48000",
                "-ss", f"{start:.6f}", "-t", str(CHUNK_SECONDS),
                "-map", "0:v:0", "-map", "1:a:0",
                "-vf", f"fps={OUTPUT_FPS},tpad=stop_mode=clone:stop_duration={CHUNK_SECONDS}",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
                "-pix_fmt", "yuv420p", "-r", str(OUTPUT_FPS),
                "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                "-movflags", "+faststart", str(out)
            ]
        run_cmd(args)
        chunks.append((out, actual))
    return chunks


class ComfyClient:
    def __init__(self, session: aiohttp.ClientSession):
        self.session = session

    async def post_prompt(self, workflow: dict) -> str:
        async with self.session.post(
            f"{COMFY_URL}/prompt",
            json={"prompt": workflow},
            timeout=aiohttp.ClientTimeout(total=120)
        ) as r:
            body = await r.text()
            if r.status != 200:
                raise RuntimeError(f"ComfyUI /prompt HTTP {r.status}: {body[:4000]}")
            data = json.loads(body)
            if "prompt_id" not in data:
                raise RuntimeError(f"ComfyUI не вернул prompt_id: {body[:3000]}")
            return data["prompt_id"]

    async def wait(self, prompt_id: str) -> dict:
        started = time.monotonic()
        while time.monotonic() - started < COMFY_TIMEOUT:
            async with self.session.get(
                f"{COMFY_URL}/history/{prompt_id}",
                timeout=aiohttp.ClientTimeout(total=60)
            ) as r:
                if r.status == 200:
                    data = await r.json()
                    item = data.get(prompt_id)
                    if item:
                        status = item.get("status", {})
                        if status.get("status_str") == "error" or status.get("completed") is False and status.get("messages"):
                            raise RuntimeError("ComfyUI завершил задачу с ошибкой:\n" + json.dumps(status, ensure_ascii=False)[:5000])
                        if status.get("completed") is True or item.get("outputs"):
                            return item
            await asyncio.sleep(3)
        raise TimeoutError(f"ComfyUI не завершил задачу за {COMFY_TIMEOUT} секунд")

    async def submit_and_wait(self, workflow: dict) -> dict:
        prompt_id = await self.post_prompt(workflow)
        log.info("ComfyUI prompt_id=%s", prompt_id)
        return await self.wait(prompt_id)

    async def latent_options(self) -> list[str]:
        try:
            async with self.session.get(
                f"{COMFY_URL}/object_info/OpenH3LoadRefinedLatent",
                timeout=aiohttp.ClientTimeout(total=30)
            ) as r:
                if r.status != 200:
                    return []
                obj = await r.json()
            node = obj.get("OpenH3LoadRefinedLatent", {})
            required = node.get("input", {}).get("required", {})
            spec = required.get("latent_file")
            if spec and isinstance(spec[0], list):
                return [str(x) for x in spec[0]]
        except Exception as e:
            log.warning("Не удалось получить список latent_file: %s", e)
        return []


def find_output_video(history: dict, prefix: str) -> Path:
    # First use the exact file reference reported by SaveVideo node 7.
    outputs = history.get("outputs", {}).get("7", {})
    candidates: list[Path] = []
    def walk(obj: Any):
        if isinstance(obj, dict):
            filename = obj.get("filename")
            if filename:
                sub = obj.get("subfolder", "")
                typ = obj.get("type", "output")
                root = COMFY_OUTPUT if typ == "output" else COMFY_DIR / typ
                candidates.append(root / sub / filename)
            for v in obj.values():
                walk(v)
        elif isinstance(obj, list):
            for v in obj:
                walk(v)
    walk(outputs)
    for p in candidates:
        if p.is_file():
            return p
    # Fallback for custom SaveVideo node output metadata.
    base = Path(prefix).name
    matches = [p for p in COMFY_OUTPUT.rglob("*") if p.is_file() and p.name.startswith(base)]
    if matches:
        return max(matches, key=lambda p: p.stat().st_mtime)
    raise FileNotFoundError(
        "Не найден итоговый файл из SaveVideo (node 7). "
        f"Проверь output ComfyUI. Метаданные: {json.dumps(outputs, ensure_ascii=False)[:3000]}"
    )


def cleanup_prefix(root: Path, prefix: str):
    if not root.exists():
        return
    base = Path(prefix).name
    for p in root.rglob("*"):
        if p.is_file() and (base in p.name or prefix.replace("/", "_") in p.name):
            try:
                p.unlink()
            except OSError:
                pass


async def process_chunk(
    client: ComfyClient, chunk: Path, index: int, job_id: str, workdir: Path
) -> Path:
    unique = f"tg_{job_id}_part_{index:04d}"
    comfy_name = f"{unique}.mp4"
    COMFY_INPUT.mkdir(parents=True, exist_ok=True)
    shutil.copy2(chunk, COMFY_INPUT / comfy_name)

    draft = json.loads(DRAFT_WORKFLOW.read_text(encoding="utf-8"))
    draft["9"]["inputs"]["file"] = comfy_name
    draft["13"]["inputs"]["manual_prompt"] = "привет"
    draft["24"]["inputs"]["filename_prefix"] = unique

    await client.submit_and_wait(draft)

    # Prefer the exact latent generated by this chunk, if the node exposes it.
    latent_name = unique
    options = await client.latent_options()
    exact = next((x for x in options if unique in x), None)
    decode = json.loads(DECODE_WORKFLOW.read_text(encoding="utf-8"))
    decode["3"]["inputs"]["latent_file"] = exact if exact else "(newest)"
    decode["7"]["inputs"]["filename_prefix"] = f"video/{unique}_decoded"

    history = await client.submit_and_wait(decode)
    output = find_output_video(history, f"video/{unique}_decoded")
    saved = workdir / f"decoded_{index:04d}.mp4"
    shutil.copy2(output, saved)

    # Remove only files belonging to this job/segment.
    try:
        (COMFY_INPUT / comfy_name).unlink(missing_ok=True)
    except OSError:
        pass
    cleanup_prefix(COMFY_OUTPUT, unique)
    cleanup_prefix(COMFY_OUTPUT, f"{unique}_decoded")
    return saved


def concat_outputs(parts: list[tuple[Path, float]], output: Path):
    normalized = []
    for i, (src, duration) in enumerate(parts):
        dst = output.parent / f"normalized_{i:04d}.mp4"
        run_cmd([
            "ffmpeg", "-y", "-i", str(src), "-t", f"{duration:.6f}",
            "-vf", f"fps={OUTPUT_FPS},scale=2560:1440:flags=lanczos,setsar=1",
            "-af", "apad",
            "-c:v", "libx264", "-preset", "medium", "-crf", "16",
            "-pix_fmt", "yuv420p", "-r", str(OUTPUT_FPS),
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
            "-movflags", "+faststart", str(dst)
        ])
        normalized.append(dst)

    list_file = output.parent / "concat.txt"
    list_file.write_text(
        "".join(f"file '{p.as_posix()}'\n" for p in normalized),
        encoding="utf-8"
    )
    run_cmd([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(list_file),
        "-c", "copy", "-movflags", "+faststart", str(output)
    ])


async def handle_video(message: Message, bot: Bot):
    if ALLOWED_USERS and message.from_user.id not in ALLOWED_USERS:
        await message.answer("У тебя нет доступа к этому боту.")
        return

    media = message.video or message.document
    if not media:
        return
    if message.document and not (
        (message.document.mime_type or "").startswith("video/")
        or (message.document.file_name or "").lower().endswith((".mp4", ".mov", ".mkv", ".webm"))
    ):
        await message.answer("Отправь видео как видео или как файл.")
        return

    status = await message.answer("Видео принято. Жду очередь обработки…")
    job_id = uuid.uuid4().hex[:10]
    workdir = Path(tempfile.mkdtemp(prefix=f"open_h3_{job_id}_"))
    output_file = workdir / "upscaled_2k.mp4"

    try:
        async with gpu_lock:
            await status.edit_text("Скачиваю исходное видео…")
            source = workdir / "source_video"
            await bot.download(media, destination=source)

            duration, _ = probe_video(source)
            await status.edit_text(
                f"Видео: {duration:.1f} сек. Разбиваю на фрагменты по {CHUNK_SECONDS} сек."
            )
            chunks = split_video(source, workdir)
            await status.edit_text(
                f"Подготовлено фрагментов: {len(chunks)}. Начинаю обработку на ComfyUI…"
            )

            timeout = aiohttp.ClientTimeout(total=None, sock_connect=60, sock_read=120)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                client = ComfyClient(session)
                decoded = []
                for i, (chunk, actual_duration) in enumerate(chunks, start=1):
                    await status.edit_text(
                        f"Обработка фрагмента {i}/{len(chunks)}…\n"
                        "Сначала Draft Video, затем Decode Saved Latent."
                    )
                    decoded_file = await process_chunk(
                        client, chunk, i, job_id, workdir
                    )
                    decoded.append((decoded_file, actual_duration))

            await status.edit_text("Склеиваю фрагменты в итоговое видео 2K…")
            concat_outputs(decoded, output_file)

            size_mb = output_file.stat().st_size / (1024 * 1024)
            await status.edit_text(f"Готово. Отправляю видео ({size_mb:.1f} МБ)…")
            await message.answer_video(
                video=output_file,
                caption=f"Готово: 2K, {OUTPUT_FPS} FPS"
            )
            await status.delete()

    except Exception as e:
        log.exception("Ошибка обработки job=%s", job_id)
        try:
            await status.edit_text(f"Ошибка обработки:\n{str(e)[:3500]}")
        except Exception:
            await message.answer(f"Ошибка обработки:\n{str(e)[:3500]}")
    finally:
        # Also remove any leftover input and output files from this job.
        cleanup_prefix(COMFY_INPUT, f"tg_{job_id}")
        cleanup_prefix(COMFY_OUTPUT, f"tg_{job_id}")
        shutil.rmtree(workdir, ignore_errors=True)


async def main():
    if not BOT_TOKEN:
        raise RuntimeError("Укажи BOT_TOKEN в .env")
    if not COMFY_DIR.exists():
        raise RuntimeError(f"COMFY_DIR не существует: {COMFY_DIR}")
    if not DRAFT_WORKFLOW.exists() or not DECODE_WORKFLOW.exists():
        raise RuntimeError("Не найдены JSON-файлы workflows. Запускай из папки проекта.")

    # Local Bot API server: supports large downloads/uploads.
    is_local_api = not BOT_API_BASE.startswith("https://api.telegram.org") and not BOT_API_BASE.startswith("http://api.telegram.org")
    api = TelegramAPIServer.from_base(BOT_API_BASE, is_local=is_local_api)
    session = AiohttpSession(api=api)
    bot = Bot(token=BOT_TOKEN, session=session)
    dp = Dispatcher()

    @dp.message(F.video | F.document)
    async def video_handler(message: Message):
        await handle_video(message, bot)

    @dp.message(F.text)
    async def text_handler(message: Message):
        if message.text and message.text.startswith("/start"):
            await message.answer(
                "Отправь видео. Бот разделит его на куски по 3 секунды, "
                "обработает через Open-H3 Regenerate 2K и отправит результат."
            )

    log.info("Бот запущен. ComfyUI: %s | Telegram Bot API: %s", COMFY_URL, BOT_API_BASE)
    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
