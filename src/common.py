import asyncio
import json
import logging
import math
import os
import random
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from dotenv import load_dotenv

import httpx
from aiogram import Bot, Dispatcher, F, types
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)

from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, String, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from faster_whisper import WhisperModel

# ==========================================
# 1. НАСТРОЙКИ ПУТЕЙ И ОКРУЖЕНИЯ
# ==========================================
load_dotenv()
TOKEN = os.getenv("BOT_TOKEN")
COMFYUI_URL = os.getenv("COMFYUI_URL", "http://127.0.0.1:8188")
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434/api/generate")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "hermes3-video")

if not TOKEN:
    raise ValueError("Токен бота не найден! Проверь файл .env")

BASE_DIR = Path(__file__).parent.resolve()
DATA_DIR = BASE_DIR / "data"
MEDIA_DIR = BASE_DIR / "media"
WORKFLOWS_DIR = BASE_DIR / "workflows"
STYLES_FILE = WORKFLOWS_DIR / "prompt_styles.json"

# Настройки для s2.cpp (TTS и клонирование голоса)
S2_ROOT = Path(os.getenv("S2_ROOT", "/home/t2g/project/s2.cpp")).resolve()
S2_BIN = S2_ROOT / "build" / "s2"
S2_MODEL = S2_ROOT / "models" / "s2-pro-q4_k_m.gguf"
S2_TOKENIZER = S2_ROOT / "models" / "tokenizer.json"
S2_VOICE_DIR = S2_ROOT / "voices"

MAX_CHARS = 100
TTS_TIMEOUT = 300
REFERENCE_TEXT = (
    "Что ж, привет. Полагаю, вы задаетесь вопросом, зачем я вас "
    "сегодня позвал. Ответ прост: я сделал открытие, которое может "
    "всё изменить. А теперь слушайте внимательно. Сначала нам нужно "
    "проверить результаты, сопоставить цифры и убедиться, что всё "
    "в порядке. Звучит просто!"
)

DATA_DIR.mkdir(exist_ok=True)
MEDIA_DIR.mkdir(exist_ok=True)
WORKFLOWS_DIR.mkdir(parents=True, exist_ok=True)
S2_VOICE_DIR.mkdir(parents=True, exist_ok=True)

PAGE_SIZE = 10

PRICES = {
    "photo": 5,           # Обычная генерация фото
    "character": 5,       # Генерация персонажа
    "location": 5,        # Генерация локации
    "simple_video": 20,   # Простая генерация видео
    "complex_video": 30,  # Сложная генерация видео (Kaleido-14B-S2V)
    "tts": 2,             # Озвучка текста / Audio-to-Audio
}

# Инициализация модели Whisper для распознавания речи (STT)
# Можно выбрать размер модели: "tiny", "base", "small", "medium"
whisper_model = WhisperModel("small", device="cpu", compute_type="int8")


def get_ffmpeg_path() -> str:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        return ffmpeg
    for common_path in ["/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/bin/ffmpeg"]:
        if os.path.exists(common_path):
            return common_path
    raise RuntimeError("FFmpeg не найден на сервере.")


def get_user_media_dir(telegram_id: int, folder_type: str) -> Path:
    if folder_type == "temp":
        folder = MEDIA_DIR / "temp"
    else:
        folder = MEDIA_DIR / "users" / str(telegram_id) / folder_type

    folder.mkdir(parents=True, exist_ok=True)
    return folder


# ==========================================
# 2. БАЗА ДАННЫХ (SQLAlchemy + SQLite)
# ==========================================
DB_URL = f"sqlite+aiosqlite:///{DATA_DIR}/bot.db"
engine = create_async_engine(DB_URL, echo=False)
async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    username: Mapped[str | None] = mapped_column(String(255))
    balance: Mapped[int] = mapped_column(Integer, default=15)


class Transaction(Base):
    __tablename__ = "transactions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    amount: Mapped[int] = mapped_column(Integer)
    tx_type: Mapped[str] = mapped_column(String(50))
    description: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class Asset(Base):
    __tablename__ = "assets"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    asset_type: Mapped[str] = mapped_column(String(20))  # 'character' или 'location'
    name: Mapped[str] = mapped_column(String(100))
    file_path: Mapped[str] = mapped_column(String(255))
    telegram_file_id: Mapped[str | None] = mapped_column(String(255), nullable=True)


class Generation(Base):
    __tablename__ = "generations"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    prompt: Mapped[str] = mapped_column(String(500))
    media_type: Mapped[str] = mapped_column(String(20))  # 'photo', 'video', 'audio'
    file_path: Mapped[str] = mapped_column(String(255))
    telegram_file_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


async def init_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


# ==========================================
# 3. ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ S2.CPP (TTS & STT & VOICE CLONING)
# ==========================================
def run_s2(command, timeout=TTS_TIMEOUT):
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=S2_ROOT,
    )


def get_voices():
    found_voices = set()
    if S2_VOICE_DIR.exists():
        for file in S2_VOICE_DIR.glob("*"):
            if file.is_file() and file.suffix in [".s2voice", ".voice", ""]:
                found_voices.add(file.stem)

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
                        found_voices.add(line.strip())
        except Exception as e:
            logging.error(f"Ошибка получения списка голосов: {e}")

    return sorted(found_voices)


def split_sentences(text):
    return [
        part.strip()
        for part in re.split(r"(?<=[.!?…])\s+", text.strip())
        if part.strip()
    ]


def make_chunks(text, limit=MAX_CHARS):
    chunks = []
    current = ""
    for sentence in split_sentences(text):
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


def split_failed_text(text):
    sentences = split_sentences(text)
    if len(sentences) >= 2:
        middle = len(sentences) // 2
        return " ".join(sentences[:middle]), " ".join(sentences[middle:])
    parts = [p.strip() for p in re.split(r"(?<=[,;:—])\s+", text) if p.strip()]
    if len(parts) >= 2:
        middle = len(parts) // 2
        return " ".join(parts[:middle]), " ".join(parts[middle:])
    words = text.split()
    if len(words) < 2:
        raise RuntimeError(f"Не удалось сгенерировать фрагмент: {text!r}")
    middle = len(words) // 2
    return " ".join(words[:middle]), " ".join(words[middle:])


def generate_s2_chunk(text, output_path, voice, depth=0):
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
    except subprocess.TimeoutExpired:
        output_path.unlink(missing_ok=True)
        raise RuntimeError(f"Превышен таймаут {TTS_TIMEOUT} секунд.")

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
    memory_error = any(marker in low for marker in (
        "outofdevicememory", "failed to allocate", "allocation failed",
        "decode failed", "synthesis failed",
    ))

    if not memory_error or depth >= 8:
        raise RuntimeError("Ошибка s2.cpp:\n" + (log[-2000:].strip() or "Нет подробностей."))

    left, right = split_failed_text(text)
    left_files = generate_s2_chunk(left, output_path.with_name(output_path.stem + "_a.wav"), voice, depth + 1)
    right_files = generate_s2_chunk(right, output_path.with_name(output_path.stem + "_b.wav"), voice, depth + 1)
    return left_files + right_files


async def convert_ogg_to_wav(ogg_path: Path, wav_path: Path):
    ffmpeg_exe = get_ffmpeg_path()
    cmd = [
        ffmpeg_exe, "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(ogg_path),
        "-vn",
        "-t", "60",   # ограничение длины эталона, 60 сек. достаточно
        "-ar", "22050", "-ac", "1",
        str(wav_path)
    ]

    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    stdout, stderr = await proc.communicate()

    if proc.returncode != 0:
        raise RuntimeError(f"Ошибка конвертации FFmpeg: {stderr.decode('utf-8', errors='ignore')}")


async def transcribe_audio_to_text(wav_path: Path) -> str:
    """Распознаёт речь из WAV файла через Whisper (STT)."""
    loop = asyncio.get_running_loop()

    def _transcribe():
        segments, _ = whisper_model.transcribe(str(wav_path), language="ru")
        return " ".join([segment.text for segment in segments]).strip()

    return await loop.run_in_executor(None, _transcribe)


async def create_voice_profile_from_wav(name: str, wav_path: Path, prompt_text: str = REFERENCE_TEXT):
    S2_VOICE_DIR.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="s2_profile_") as tmp:
        test_output = Path(tmp) / "profile_test.wav"
        command = [
            str(S2_BIN),
            "--model", str(S2_MODEL),
            "--tokenizer", str(S2_TOKENIZER),
            "--prompt-audio", str(wav_path),
            "--prompt-text", prompt_text,
            "--voice", name,
            "--save-voice",
            "--text", "Проверка сохранения голосового профиля.",
            "--vulkan", "0",
            "--gpu-layers", "-1",
            "--codec-cpu",
            "--voice-dir", str(S2_VOICE_DIR),
            "--output", str(test_output),
        ]

        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(None, run_s2, command)

        log = (result.stdout or "") + "\n" + (result.stderr or "")

        if result.returncode != 0:
            raise RuntimeError("s2.cpp не смог создать профиль:\n" + log[-2000:])

        if "encode failed, running without reference audio" in log.lower():
            raise RuntimeError("Не удалось обработать эталонную запись. Попробуйте записать чётче.")

        voices = get_voices()
        if name not in voices:
            raise RuntimeError("Профиль не появился в списке сохраненных голосов.")


async def synthesize_text_to_mp3(text: str, voice_name: str, output_mp3: Path):
    ffmpeg_exe = get_ffmpeg_path()
    chunks = make_chunks(text)
    loop = asyncio.get_running_loop()

    with tempfile.TemporaryDirectory(prefix="s2_tts_") as tmp:
        temp = Path(tmp)
        wav_files = []

        for i, chunk in enumerate(chunks, start=1):
            chunk_wavs = await loop.run_in_executor(
                None, generate_s2_chunk, chunk, temp / f"chunk_{i:04d}.wav", voice_name
            )
            wav_files.extend(chunk_wavs)

        concat_file = temp / "concat.txt"
        concat_file.write_text(
            "".join(f"file '{p.as_posix()}'\n" for p in wav_files),
            encoding="utf-8",
        )

        cmd = [
            ffmpeg_exe, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "concat", "-safe", "0",
            "-i", str(concat_file),
            "-vn", "-c:a", "libmp3lame", "-q:a", "2",
            str(output_mp3),
        ]

        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        _, stderr = await proc.communicate()

        if proc.returncode != 0:
            raise RuntimeError("Ошибка склейки FFmpeg:\n" + stderr.decode("utf-8", errors="ignore"))


# ==========================================
# 4. ИНТЕГРАЦИЯ OLLAMA
# ==========================================
async def query_ollama(system_prompt: str, user_prompt: str) -> str:
    payload = {
        "model": OLLAMA_MODEL,
        "prompt": f"{system_prompt}\n\nUser Input: {user_prompt}",
        "stream": False
    }
    async with httpx.AsyncClient(timeout=60.0) as client:
        try:
            res = await client.post(OLLAMA_URL, json=payload)
            res.raise_for_status()
            return res.json().get("response", "").strip()
        except Exception as e:
            logging.error(f"Ошибка обращения к Ollama: {e}")
            return user_prompt


async def translate_to_english(text: str) -> str:
    system = "Translate the following user input into a clean, accurate English prompt for AI generation. Output ONLY the translated English text."
    return await query_ollama(system, text)


async def expand_video_prompt(user_text: str, changes: str | None = None) -> dict:
    system = (
        "You are an AI video director. Task:\n"
        "1. Create a highly dynamic, cinematic English prompt for video generation.\n"
        "2. Provide a short explanation of what will happen in Russian.\n"
        "3. Specify recommended video duration in seconds (e.g. 5 seconds).\n"
        "Return output strictly in valid JSON format:\n"
        '{"english_prompt": "...", "russian_explanation": "...", "duration": "5 секунд"}'
    )
    prompt_input = user_text
    if changes:
        prompt_input += f"\n[User Requested Modifications]: {changes}"

    response_raw = await query_ollama(system, prompt_input)

    try:
        json_start = response_raw.find("{")
        json_end = response_raw.rfind("}") + 1
        if json_start != -1 and json_end != 0:
            return json.loads(response_raw[json_start:json_end])
    except Exception as e:
        logging.error(f"Ошибка парсинга JSON от Ollama: {e}")

    return {
        "english_prompt": user_text,
        "russian_explanation": f"Видео по вашему запросу: {user_text}",
        "duration": "5 секунд"
    }


# ==========================================
# 5. ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ КРЕДИТОВ
# ==========================================
async def check_balance(session: AsyncSession, user_id: int, required_amount: int) -> bool:
    result = await session.execute(select(User.balance).where(User.id == user_id))
    current_balance = result.scalar_one_or_none() or 0
    return current_balance >= required_amount


async def change_balance(
    session: AsyncSession,
    user_id: int,
    amount: int,
    tx_type: str,
    description: str | None = None
) -> bool:
    result = await session.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        return False

    if amount < 0 and (user.balance + amount < 0):
        return False

    user.balance += amount
    tx = Transaction(user_id=user.id, amount=amount, tx_type=tx_type, description=description)
    session.add(tx)
    await session.commit()
    return True


# ==========================================
# 6. ФУНКЦИИ COMFYUI API И РАБОТА СО СТИЛЯМИ
# ==========================================
def load_workflow(filename: str) -> dict:
    path = WORKFLOWS_DIR / filename
    if not path.exists():
        raise FileNotFoundError(f"Workflow не найден: {path}")
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def load_prompt_styles() -> dict:
    if not STYLES_FILE.exists():
        return {
            "general": {
                "positive_suffix": "masterpiece, best quality, highly detailed",
                "negative": "worst quality, low quality, lowres, blurry"
            }
        }
    with open(STYLES_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


async def run_workflow(workflow: dict) -> bytes:
    seed = random.randint(0, 2**63 - 1)

    for node in workflow.values():
        if isinstance(node, dict) and node.get("class_type") == "KSampler":
            node.setdefault("inputs", {})["seed"] = seed

    timeout = httpx.Timeout(30.0, read=660.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        response = await client.post(f"{COMFYUI_URL}/prompt", json={"prompt": workflow})
        response.raise_for_status()
        result = response.json()

        prompt_id = result.get("prompt_id")
        if not prompt_id:
            raise RuntimeError(f"ComfyUI не принял workflow: {result}")

        for _ in range(600):
            await asyncio.sleep(1)
            response = await client.get(f"{COMFYUI_URL}/history/{prompt_id}")
            response.raise_for_status()
            history = response.json()

            if prompt_id not in history:
                continue

            entry = history[prompt_id]
            outputs = entry.get("outputs", {})

            for output in outputs.values():
                for img in output.get("images", []):
                    img_response = await client.get(
                        f"{COMFYUI_URL}/view",
                        params={
                            "filename": img["filename"],
                            "subfolder": img.get("subfolder", ""),
                            "type": img.get("type", "output"),
                        },
                    )
                    img_response.raise_for_status()
                    return img_response.content

            status_info = entry.get("status", {})
            if status_info.get("status_str") == "error":
                raise RuntimeError(f"Ошибка генерации ComfyUI: {status_info}")

        raise TimeoutError("ComfyUI не вернул результат за 10 минут")


async def generate_image(prompt: str, mode: str = "general") -> bytes:
    workflow = load_workflow("sdxl_artistic.json")
    styles = load_prompt_styles()

    english_prompt = await translate_to_english(prompt)

    style = styles.get(mode, styles.get("general", {}))
    pos_suffix = style.get("positive_suffix", "")
    neg_prompt = style.get("negative", "")

    final_positive = f"{english_prompt}, {pos_suffix}".strip(", ") if pos_suffix else english_prompt
    final_negative = neg_prompt

    if "73" in workflow and isinstance(workflow["73"], dict):
        inputs = workflow["73"].setdefault("inputs", {})
        if "text_g" in inputs:
            inputs["text_g"] = final_positive
        if "text_l" in inputs:
            inputs["text_l"] = final_positive
        if "text" in inputs:
            inputs["text"] = final_positive

    if "74" in workflow and isinstance(workflow["74"], dict):
        inputs = workflow["74"].setdefault("inputs", {})
        if "text_g" in inputs:
            inputs["text_g"] = final_negative
        if "text_l" in inputs:
            inputs["text_l"] = final_negative
        if "text" in inputs:
            inputs["text"] = final_negative

    return await run_workflow(workflow)


# ==========================================
# 7. МАШИНА СОСТОЯНИЙ (FSM)
# ==========================================
class MainFlow(StatesGroup):
    waiting_photo_prompt = State()


class SetupFlow(StatesGroup):
    waiting_char_photo = State()
    waiting_char_prompt = State()
    waiting_char_name = State()

    waiting_loc_photo = State()
    waiting_loc_prompt = State()
    waiting_loc_name = State()


class SimpleVideoFlow(StatesGroup):
    waiting_initial_prompt = State()
    reviewing_prompt = State()
    waiting_modifications = State()


class ComplexVideoFlow(StatesGroup):
    selecting_assets = State()
    waiting_prompt = State()


class TTSFlow(StatesGroup):
    waiting_voice_selection = State()
    waiting_tts_text = State()
    waiting_voice_name = State()
    waiting_voice_audio = State()
    waiting_audio_for_conversion = State()  # Состояние для Audio-to-Audio


# ==========================================
# 8. КЛАВИАТУРЫ
# ==========================================
def kb_main_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎨 Генерация фото (5 монет)", callback_data="menu_photo")],
        [InlineKeyboardButton(text="🎙 Студия голоса (TTS / Voice Changer)", callback_data="menu_tts")],
        [InlineKeyboardButton(text="🎬 Простая генерация видео (20 монет)", callback_data="menu_simple_video")],
        [InlineKeyboardButton(text="⚙️ Сложная генерация (Kaleido S2V)", callback_data="menu_complex_video")],
        [InlineKeyboardButton(text="📂 Профиль / Монеты / История", callback_data="menu_profile")]
    ])


def kb_profile_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎁 Получить бесплатные монеты (+5)", callback_data="get_free_coins")],
        [InlineKeyboardButton(text="👤 Мои персонажи", callback_data="view_chars")],
        [InlineKeyboardButton(text="🏞 Мои локации", callback_data="view_locs")],
        [InlineKeyboardButton(text="📜 История генераций", callback_data="view_history")],
        [InlineKeyboardButton(text="⬅️ Главное меню", callback_data="menu_main")]
    ])


def kb_tts_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔊 Озвучить текст (Text to Audio)", callback_data="tts_select_voice")],
        [InlineKeyboardButton(text="🔄 Изменить голос в аудио (Audio to Audio)", callback_data="a2a_select_voice")],
        [InlineKeyboardButton(text="🎙 Создать новый голос", callback_data="tts_create_voice")],
        [InlineKeyboardButton(text="⬅️ Главное меню", callback_data="menu_main")]
    ])


VOICES_PAGE_SIZE = 10


def kb_voices_list(voices: list[str], page: int = 1, mode: str = "tts"):
    """mode: 'tts' или 'a2a' - определяет, какие callback'и будут у кнопок."""
    total_pages = max(1, math.ceil(len(voices) / VOICES_PAGE_SIZE))
    page = max(1, min(page, total_pages))
    start = (page - 1) * VOICES_PAGE_SIZE
    chunk = voices[start:start + VOICES_PAGE_SIZE]

    keyboard = [
        [InlineKeyboardButton(text=f"🗣 {voice}", callback_data=f"{mode}_use_voice:{voice}")]
        for voice in chunk
    ]

    if total_pages > 1:
        nav_row = []
        if page > 1:
            nav_row.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"{mode}_voices_page:{page - 1}"))
        else:
            nav_row.append(InlineKeyboardButton(text=" ", callback_data="noop"))

        nav_row.append(InlineKeyboardButton(text=f"{page}/{total_pages}", callback_data="noop"))

        if page < total_pages:
            nav_row.append(InlineKeyboardButton(text="Вперед ▶️", callback_data=f"{mode}_voices_page:{page + 1}"))
        else:
            nav_row.append(InlineKeyboardButton(text=" ", callback_data="noop"))
        keyboard.append(nav_row)

    if mode == "tts":
        keyboard.append([InlineKeyboardButton(text="➕ Создать свой голос", callback_data="tts_create_voice")])
    keyboard.append([InlineKeyboardButton(text="⬅️ Назад в TTS меню", callback_data="menu_tts")])
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def kb_ask_asset(asset_type: str):
    prefix = "char" if asset_type == "character" else "loc"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📷 Загрузить фото (Бесплатно)", callback_data=f"add_{prefix}_upload")],
        [InlineKeyboardButton(text="🎨 Сгенерировать (5 монет)", callback_data=f"add_{prefix}_gen")],
        [InlineKeyboardButton(text="⏭ Пропустить / Далее", callback_data=f"skip_{prefix}")]
    ])


def kb_review_generated(asset_type: str):
    prefix = "char" if asset_type == "character" else "loc"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👍 Понравилось, берем!", callback_data=f"{prefix}_gen_ok")],
        [InlineKeyboardButton(text="🔄 Переделать (5 монет)", callback_data=f"{prefix}_gen_retry")]
    ])


def kb_simple_video_review():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👍 Всё супер, генерируем!", callback_data="simple_video_confirm")],
        [InlineKeyboardButton(text="✏️ Изменить детали", callback_data="simple_video_modify")],
        [InlineKeyboardButton(text="⬅️ Отмена", callback_data="menu_main")]
    ])


def kb_build_asset_selection(assets: list[Asset], selected_ids: set[int]):
    keyboard = []
    for asset in assets:
        icon = "👤" if asset.asset_type == "character" else "🏞"
        status = "✅" if asset.id in selected_ids else "⏹"
        button_text = f"{status} {icon} {asset.name}"
        keyboard.append([InlineKeyboardButton(text=button_text, callback_data=f"toggle_asset_{asset.id}")])

    keyboard.append([
        InlineKeyboardButton(text="➕ Добавить актив", callback_data="complex_add_new_asset"),
        InlineKeyboardButton(text="➡️ Далее к промпту", callback_data="complex_confirm_assets")
    ])
    keyboard.append([InlineKeyboardButton(text="⬅️ Отмена", callback_data="menu_main")])
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


# ==========================================
# 9. ЛОГИКА БОТА И ХЭНДЛЕРЫ
# ==========================================
session = AiohttpSession(proxy="socks5://127.0.0.1:1080")
bot = Bot(token=TOKEN, session=session)
dp = Dispatcher()


async def safe_edit_text(callback: types.CallbackQuery, text: str, reply_markup=None, parse_mode: str | None = "Markdown"):
    try:
        await callback.message.edit_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
    except Exception:
        try:
            await callback.message.delete()
        except Exception:
            pass
        await callback.message.answer(text, reply_markup=reply_markup, parse_mode=parse_mode)


async def get_or_create_user(telegram_id: int, username: str | None) -> User:
    async with async_session() as session:
        result = await session.execute(select(User).where(User.telegram_id == telegram_id))
        user = result.scalar_one_or_none()
        if not user:
            user = User(telegram_id=telegram_id, username=username, balance=15)
            session.add(user)
            await session.commit()
            await session.refresh(user)
        return user


async def save_temp_image(img_bytes: bytes, state: FSMContext):
    data = await state.get_data()
    old_path = data.get("saved_photo_path")
    if old_path and os.path.exists(old_path) and "temp" in old_path:
        try:
            os.remove(old_path)
        except Exception:
            pass

    temp_dir = get_user_media_dir(0, "temp")
    temp_path = temp_dir / f"temp_{uuid.uuid4().hex}.jpg"
    with open(temp_path, "wb") as f:
        f.write(img_bytes)

    await state.update_data(saved_photo_path=str(temp_path))
