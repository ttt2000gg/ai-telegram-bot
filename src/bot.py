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

    asset_type: Mapped[str] = mapped_column(String(20)) # 'character' или 'location'

    name: Mapped[str] = mapped_column(String(100))

    file_path: Mapped[str] = mapped_column(String(255))

    telegram_file_id: Mapped[str | None] = mapped_column(String(255), nullable=True)


class Generation(Base):

    __tablename__ = "generations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))

    prompt: Mapped[str] = mapped_column(String(500))

    media_type: Mapped[str] = mapped_column(String(20)) # 'photo', 'video', 'audio'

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

        if "text_g" in inputs: inputs["text_g"] = final_positive

        if "text_l" in inputs: inputs["text_l"] = final_positive

        if "text" in inputs: inputs["text"] = final_positive


    if "74" in workflow and isinstance(workflow["74"], dict):

        inputs = workflow["74"].setdefault("inputs", {})

        if "text_g" in inputs: inputs["text_g"] = final_negative

        if "text_l" in inputs: inputs["text_l"] = final_negative

        if "text" in inputs: inputs["text"] = final_negative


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

bot = Bot(token=TOKEN)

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


@dp.callback_query(F.data == "noop")

async def noop_callback(callback: types.CallbackQuery):

    await callback.answer()


# --- ГЛАВНОЕ МЕНЮ И СТАРТ ---

@dp.message(CommandStart())

async def cmd_start(message: types.Message, state: FSMContext):

    await state.clear()

    user = await get_or_create_user(message.from_user.id, message.from_user.username)

    await message.answer(

        f"🎬 **Добро пожаловать в AI Video & Voice Studio!**\n\n"

        f"💰 Твой баланс: **{user.balance} монет**\n\n"

        f"Выбери нужный режим в меню ниже:",

        reply_markup=kb_main_menu(),

        parse_mode="Markdown"

    )


@dp.callback_query(F.data == "menu_main")

async def back_to_main_menu(callback: types.CallbackQuery, state: FSMContext):

    await state.clear()

    await callback.answer()

    user = await get_or_create_user(callback.from_user.id, callback.from_user.username)

    await safe_edit_text(

        callback,

        f"🎬 **Главное меню Studio**\n\n💰 Твой баланс: **{user.balance} монет**\n\nВыбери нужный режим:",

        reply_markup=kb_main_menu(),

        parse_mode="Markdown"

    )


# --- РАЗДЕЛ TTS И КЛОНИРОВАНИЕ ГОЛОСА ---

@dp.callback_query(F.data == "menu_tts")

async def start_tts_menu(callback: types.CallbackQuery, state: FSMContext):

    await state.clear()

    await callback.answer()

    await safe_edit_text(

        callback,

        "🎙 **Студия работы с голосом (s2.cpp & Whisper)**\n\n"

        "Вы можете озвучить любой текст или отправить голосовое сообщение, чтобы полностью изменить в нём голос на любой другой!",

        reply_markup=kb_tts_menu(),

        parse_mode="Markdown"

    )


@dp.callback_query(F.data == "tts_select_voice")
@dp.callback_query(F.data.startswith("tts_voices_page:"))
async def tts_select_voice_handler(callback: types.CallbackQuery, state: FSMContext):
    await callback.answer()
    voices = get_voices()
    if not voices:
        await safe_edit_text(
            callback,
            "❌ **Сохранённых профилей не найдено.**\n\nСначала создайте свой голос!",
            reply_markup=kb_tts_menu(),
            parse_mode="Markdown"
        )
        return

    page = 1
    if ":" in callback.data:
        try:
            page = int(callback.data.split(":")[1])
        except ValueError:
            page = 1

    await safe_edit_text(
        callback,
        f"🗣 **Выберите голос для озвучки** (всего: {len(voices)}):",
        reply_markup=kb_voices_list(voices, page, "tts"),
        parse_mode="Markdown"
    )

@dp.callback_query(F.data.startswith("tts_use_voice:"))

async def tts_use_voice_handler(callback: types.CallbackQuery, state: FSMContext):

    await callback.answer()

    voice_name = callback.data.split(":")[1]

    await state.update_data(chosen_voice=voice_name)

    await state.set_state(TTSFlow.waiting_tts_text)

    

    price = PRICES["tts"]

    await safe_edit_text(

        callback,

        f"🗣 **Выбран голос:** `{voice_name}`\n"

        f"💰 **Стоимость:** {price} монет за озвучку\n\n"

        f"Отправьте текстовое сообщение, которое нужно озвучить:",

        parse_mode="Markdown"

    )


@dp.message(TTSFlow.waiting_tts_text)

async def process_tts_synthesis(message: types.Message, state: FSMContext):

    data = await state.get_data()

    voice_name = data.get("chosen_voice")

    text = message.text.strip() if message.text else ""


    if not text:

        await message.answer("Пожалуйста, отправьте текстовое сообщение.")

        return


    user = await get_or_create_user(message.from_user.id, message.from_user.username)

    price = PRICES["tts"]


    async with async_session() as session:

        if not await check_balance(session, user.id, price):

            await message.answer(

                f"❌ Недостаточно монет ({price} монет необходимо). Пополни баланс в профиле!",

                reply_markup=kb_main_menu()

            )

            await state.clear()

            return


    status = await message.answer(f"🎙 Синтезирую речь голосом `{voice_name}`...")


    save_dir = get_user_media_dir(message.from_user.id, "generations")

    output_mp3 = save_dir / f"tts_{uuid.uuid4().hex}.mp3"


    try:

        await synthesize_text_to_mp3(text, voice_name, output_mp3)


        async with async_session() as session:

            await change_balance(session, user.id, -price, "tts_gen", f"Озвучка: {text[:30]}")


            sent_audio = await message.answer_audio(

                FSInputFile(output_mp3),

                caption=f"✅ **Озвучка готова!**\n🗣 Голос: `{voice_name}`\n💰 Списано: {price} монет",

                parse_mode="Markdown"

            )


            audio_file_id = sent_audio.audio.file_id if sent_audio.audio else None

            session.add(Generation(

                user_id=user.id,

                prompt=f"[{voice_name}] {text}",

                media_type="audio",

                file_path=str(output_mp3),

                telegram_file_id=audio_file_id

            ))

            await session.commit()


        await status.delete()

        await message.answer("🎬 **Главное меню Studio**", reply_markup=kb_main_menu())

        await state.clear()


    except Exception as e:

        logging.error(f"Ошибка TTS: {e}")

        await status.edit_text(f"❌ **Ошибка при синтезе речи:** {e}\nМонеты не списаны.")


# --- РАЗДЕЛ AUDIO-TO-AUDIO (VOICE CHANGER) ---

@dp.callback_query(F.data == "a2a_select_voice")
@dp.callback_query(F.data.startswith("a2a_voices_page:"))
async def a2a_select_voice_handler(callback: types.CallbackQuery):
    await callback.answer()
    voices = get_voices()
    if not voices:
        await safe_edit_text(
            callback,
            "❌ **Сохранённых профилей не найдено.**\n\nСначала создайте свой голос!",
            reply_markup=kb_tts_menu(),
            parse_mode="Markdown"
        )
        return

    page = 1
    if ":" in callback.data:
        try:
            page = int(callback.data.split(":")[1])
        except ValueError:
            page = 1

    await safe_edit_text(
        callback,
        f"🗣 **Выберите целевой голос, в который нужно преобразовать ваше аудио** (всего: {len(voices)}):",
        reply_markup=kb_voices_list(voices, page, "a2a"),
        parse_mode="Markdown"
    )

@dp.callback_query(F.data.startswith("a2a_use_voice:"))

async def a2a_use_voice_handler(callback: types.CallbackQuery, state: FSMContext):

    await callback.answer()

    voice_name = callback.data.split(":")[1]

    await state.update_data(chosen_voice=voice_name)

    await state.set_state(TTSFlow.waiting_audio_for_conversion)


    price = PRICES["tts"]

    await safe_edit_text(

        callback,

        f"🗣 **Целевой голос:** `{voice_name}`\n"

        f"💰 **Стоимость:** {price} монет\n\n"

        f"🎙 **Запишите и отправьте мне ГОЛОСОВОЕ СООБЩЕНИЕ**, голос в котором нужно изменить:",

        parse_mode="Markdown"

    )


@dp.message(TTSFlow.waiting_audio_for_conversion, F.voice)

async def process_audio_to_audio(message: types.Message, state: FSMContext):

    data = await state.get_data()

    voice_name = data.get("chosen_voice")

    user = await get_or_create_user(message.from_user.id, message.from_user.username)

    price = PRICES["tts"]


    async with async_session() as session:

        if not await check_balance(session, user.id, price):

            await message.answer(

                f"❌ Недостаточно монет ({price} монет необходимо). Пополни баланс в профиле!",

                reply_markup=kb_main_menu()

            )

            await state.clear()

            return


    status = await message.answer("⏳ Скачиваю и конвертирую ваше голосовое сообщение...")


    temp_dir = get_user_media_dir(message.from_user.id, "temp")

    ogg_path = temp_dir / f"a2a_src_{uuid.uuid4().hex}.ogg"

    wav_path = temp_dir / f"a2a_src_{uuid.uuid4().hex}.wav"

    save_dir = get_user_media_dir(message.from_user.id, "generations")

    output_mp3 = save_dir / f"a2a_out_{uuid.uuid4().hex}.mp3"


    try:

        # 1. Скачивание и конвертация в WAV

        voice_file = await bot.get_file(message.voice.file_id)

        await bot.download_file(voice_file.file_path, destination=ogg_path)

        await convert_ogg_to_wav(ogg_path, wav_path)


        # 2. Распознавание речи через Whisper

        await status.edit_text("✍️ Распознаю текст сообщения через Whisper...")

        transcribed_text = await transcribe_audio_to_text(wav_path)


        if not transcribed_text:

            await status.edit_text("❌ Не удалось распознать речь в аудиосообщении. Попробуйте записать чётче.")

            return


        # 3. Синтез новым голосом через s2.cpp

        await status.edit_text(f"🎙 Переозвучиваю голосом `{voice_name}`...\n\n_Распознанный текст: «{transcribed_text}»_")

        await synthesize_text_to_mp3(transcribed_text, voice_name, output_mp3)


        # 4. Списание баланса и отправка результата

        async with async_session() as session:

            await change_balance(session, user.id, -price, "a2a_gen", f"Audio-to-Audio: {transcribed_text[:30]}")


            sent_audio = await message.answer_audio(

                FSInputFile(output_mp3),

                caption=(

                    f"✅ **Преобразование завершено!**\n"

                    f"🗣 Новый голос: `{voice_name}`\n"

                    f"📝 Распознано: _{transcribed_text}_\n"

                    f"💰 Списано: {price} монет"

                ),

                parse_mode="Markdown"

            )


            audio_file_id = sent_audio.audio.file_id if sent_audio.audio else None

            session.add(Generation(

                user_id=user.id,

                prompt=f"[Audio->Audio: {voice_name}] {transcribed_text}",

                media_type="audio",

                file_path=str(output_mp3),

                telegram_file_id=audio_file_id

            ))

            await session.commit()


        await status.delete()

        await message.answer("🎬 **Главное меню Studio**", reply_markup=kb_main_menu())

        await state.clear()


    except Exception as e:

        logging.error(f"Ошибка Audio-to-Audio: {e}")

        await status.edit_text(f"❌ **Ошибка при обработке:** {e}\nМонеты не списаны.")

    finally:

        ogg_path.unlink(missing_ok=True)

        wav_path.unlink(missing_ok=True)


@dp.message(TTSFlow.waiting_audio_for_conversion, ~F.voice)

async def process_audio_to_audio_error(message: types.Message):

    await message.answer("⚠️ Пожалуйста, отправьте именно **голосовое сообщение**!")


@dp.callback_query(F.data == "tts_create_voice")

async def tts_create_voice_start(callback: types.CallbackQuery, state: FSMContext):

    await callback.answer()

    await state.set_state(TTSFlow.waiting_voice_name)

    await safe_edit_text(

        callback,

        "🎙 **Создание нового голосового профиля**\n\n"

        "Введите название для вашего нового голоса.\n"

        "*(Разрешены только латинские буквы, цифры, `_` и `-`)*:",

        parse_mode="Markdown"

    )


@dp.message(TTSFlow.waiting_voice_name)

async def process_voice_name(message: types.Message, state: FSMContext):

    name = message.text.strip() if message.text else ""


    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):

        await message.answer("❌ Используйте только латинские буквы, цифры, `_` и `-`!")

        return


    if name in get_voices():

        await message.answer("❌ Профиль с таким именем уже существует. Введите другое имя:")

        return


    await state.update_data(new_voice_name=name)

    await state.set_state(TTSFlow.waiting_voice_audio)

    prompt_text = (
        f"✅ Имя голоса: `{name}`\n\n"
        f"🎙 **Отправьте голосовое сообщение или аудиофайл** (mp3, wav, m4a, ogg...) "
        f"с чистой речью 10–30 секунд. Говорить можно что угодно."
    )

    await message.answer(prompt_text, parse_mode="Markdown")


AUDIO_EXTS = {
    ".ogg", ".oga", ".opus", ".mp3", ".wav", ".m4a", ".aac", ".flac",
    ".wma", ".amr", ".webm", ".mp4", ".mov", ".mkv",
}


def extract_audio_source(message: types.Message):
    """Возвращает (file_id, расширение, is_voice) или None."""
    if message.voice:
        return message.voice.file_id, ".ogg", True
    if message.audio:
        ext = Path(message.audio.file_name or "").suffix.lower() or ".mp3"
        return message.audio.file_id, ext, False
    if message.video_note:
        return message.video_note.file_id, ".mp4", False
    if message.video:
        return message.video.file_id, ".mp4", False
    if message.document:
        doc = message.document
        ext = Path(doc.file_name or "").suffix.lower()
        mime = doc.mime_type or ""
        if mime.startswith(("audio/", "video/")) or ext in AUDIO_EXTS:
            return doc.file_id, ext or ".bin", False
    return None


@dp.message(
    TTSFlow.waiting_voice_audio,
    F.voice | F.audio | F.document | F.video | F.video_note,
)
async def process_voice_audio(message: types.Message, state: FSMContext):
    source = extract_audio_source(message)
    if source is None:
        await message.answer(
            "⚠️ Не похоже на аудио. Отправьте голосовое сообщение или файл "
            "(mp3, wav, m4a, ogg, flac и т.д.)."
        )
        return

    file_id, ext, is_voice = source
    data = await state.get_data()
    voice_name = data.get("new_voice_name")

    status = await message.answer("⏳ Скачиваю аудио и конвертирую в WAV...")

    temp_dir = get_user_media_dir(message.from_user.id, "temp")
    src_path = temp_dir / f"voice_{uuid.uuid4().hex}{ext}"
    wav_path = temp_dir / f"voice_{uuid.uuid4().hex}.wav"

    try:
        tg_file = await bot.get_file(file_id)
        await bot.download_file(tg_file.file_path, destination=src_path)

        await convert_ogg_to_wav(src_path, wav_path)

        await status.edit_text("✍️ Распознаю текст в записи...")
        prompt_text = await transcribe_audio_to_text(wav_path)
        if not prompt_text:
            await status.edit_text(
                "❌ Не удалось распознать речь. "
                "Нужна чёткая запись голоса без музыки и шумов."
            )
            return

        await status.edit_text(f"⚙️ Обрабатываю запись и создаю профиль «{voice_name}»...")
        await create_voice_profile_from_wav(voice_name, wav_path, prompt_text)

        await status.edit_text(
            f"🎉 **Голосовой профиль «{voice_name}» успешно создан!**\n\n"
            f"Теперь вы можете выбирать его для озвучки любого текста или аудио.",
            reply_markup=kb_tts_menu(),
            parse_mode="Markdown"
        )
        await state.clear()

    except Exception as e:
        logging.error(f"Ошибка создания голоса: {e}")
        await status.edit_text(f"❌ Ошибка при создании голосового профиля: {e}")
    finally:
        src_path.unlink(missing_ok=True)
        wav_path.unlink(missing_ok=True)


@dp.message(TTSFlow.waiting_voice_audio)
async def process_voice_audio_error(message: types.Message):
    await message.answer(
        "⚠️ Отправьте голосовое сообщение или аудиофайл (mp3, wav, m4a, ogg, flac...)."
    )

# --- РАЗДЕЛ 1: ГЕНЕРАЦИЯ ФОТО ---

@dp.callback_query(F.data == "menu_photo")

async def start_photo_gen(callback: types.CallbackQuery, state: FSMContext):

    await callback.answer()

    user = await get_or_create_user(callback.from_user.id, callback.from_user.username)

    price = PRICES["photo"]


    if user.balance < price:

        await safe_edit_text(

            callback,

            f"❌ **Недостаточно монет!**\n\n"

            f"Стоимость генерации: **{price} монет**.\n"

            f"Твой баланс: **{user.balance} монет**.",

            reply_markup=InlineKeyboardMarkup(inline_keyboard=[

                [InlineKeyboardButton(text="📁 Перейти в профиль", callback_data="menu_profile")],

                [InlineKeyboardButton(text="⬅️ Главное меню", callback_data="menu_main")]

            ]),

            parse_mode="Markdown"

        )

        return


    await safe_edit_text(

        callback,

        f"🎨 **Простая генерация фото** (Стоимость: {price} монет)\n\nНапиши промпт (описание картинки на любом языке):",

        parse_mode="Markdown"

    )

    await state.set_state(MainFlow.waiting_photo_prompt)


@dp.message(MainFlow.waiting_photo_prompt)

async def process_simple_photo(message: types.Message, state: FSMContext):

    user = await get_or_create_user(message.from_user.id, message.from_user.username)

    price = PRICES["photo"]


    async with async_session() as session:

        has_enough = await check_balance(session, user.id, price)

        if not has_enough:

            await message.answer(

                f"❌ Недостаточно монет ({price} монет необходимо). Пополни баланс в профиле!",

                reply_markup=kb_main_menu()

            )

            await state.clear()

            return


    status = await message.answer("🌐 Перевожу промпт и генерирую изображение...")

    

    try:

        img_bytes = await generate_image(message.text, mode="general")

        

        save_dir = get_user_media_dir(message.from_user.id, "generations")

        file_path = save_dir / f"gen_{uuid.uuid4().hex}.jpg"

        with open(file_path, "wb") as f:

            f.write(img_bytes)


        await status.delete()

        

        async with async_session() as session:

            await change_balance(session, user.id, -price, "photo_gen", f"Генерация фото: {message.text[:30]}")

            

            sent_msg = await message.answer_photo(

                BufferedInputFile(img_bytes, filename="result.jpg"),

                caption=f"✅ Готово! (Списано: {price} монет)\n**Промпт:** {message.text}",

                parse_mode="Markdown"

            )

            

            photo_file_id = sent_msg.photo[-1].file_id if sent_msg.photo else None

            session.add(Generation(

                user_id=user.id, 

                prompt=message.text, 

                media_type="photo", 

                file_path=str(file_path),

                telegram_file_id=photo_file_id

            ))

            await session.commit()


        await message.answer(

            "🎬 **Главное меню Studio**\n\nВыбери нужный режим:",

            reply_markup=kb_main_menu(),

            parse_mode="Markdown"

        )


        await state.clear()

    except Exception as e:

        await status.edit_text(f"❌ Ошибка генерации: {e}. Монеты не списаны.")


# --- РАЗДЕЛ 2: ПРОСТАЯ ГЕНЕРАЦИЯ ВИДЕО ---

@dp.callback_query(F.data == "menu_simple_video")

async def start_simple_video(callback: types.CallbackQuery, state: FSMContext):

    await callback.answer()

    user = await get_or_create_user(callback.from_user.id, callback.from_user.username)

    price = PRICES["simple_video"]


    if user.balance < price:

        await safe_edit_text(

            callback,

            f"❌ **Недостаточно монет!**\n\n"

            f"Стоимость видео: **{price} монет**.\n"

            f"Твой баланс: **{user.balance} монет**.",

            reply_markup=InlineKeyboardMarkup(inline_keyboard=[

                [InlineKeyboardButton(text="📁 Перейти в профиль", callback_data="menu_profile")],

                [InlineKeyboardButton(text="⬅️ Главное меню", callback_data="menu_main")]

            ]),

            parse_mode="Markdown"

        )

        return


    await safe_edit_text(

        callback,

        "🎬 **Простая генерация видео**\n\n"

        "Напиши коротко свою идею для видеоролика (например: *котик пьет кофе в дождливом Париже*):",

        parse_mode="Markdown"

    )

    await state.set_state(SimpleVideoFlow.waiting_initial_prompt)


@dp.message(SimpleVideoFlow.waiting_initial_prompt)

async def process_simple_video_initial(message: types.Message, state: FSMContext):

    status = await message.answer("🤖 Режиссер Hermes 3 составляет сценарий и переводит промпт...")

    

    video_data = await expand_video_prompt(message.text)

    await state.update_data(

        initial_prompt=message.text,

        english_prompt=video_data["english_prompt"],

        russian_explanation=video_data["russian_explanation"],

        duration=video_data["duration"]

    )


    await status.delete()

    

    text = (

        f"🎬 **Превью сценария от ИИ:**\n\n"

        f"📝 **Как ИИ понял задачу (RU):**\n*{video_data['russian_explanation']}*\n\n"

        f"⏱ **Длительность ролика:** `{video_data['duration']}`\n\n"

        f"🇬🇧 **Промпт для видеомодели (EN):**\n`{video_data['english_prompt']}`\n\n"

        f"Всё устраивает или нужно внести правки?"

    )

    await message.answer(text, reply_markup=kb_simple_video_review(), parse_mode="Markdown")

    await state.set_state(SimpleVideoFlow.reviewing_prompt)


@dp.callback_query(SimpleVideoFlow.reviewing_prompt, F.data == "simple_video_modify")

async def ask_simple_video_modifications(callback: types.CallbackQuery, state: FSMContext):

    await callback.answer()

    await safe_edit_text(

        callback,

        "✏️ **Что бы вы хотели изменить в промпте?**\n\n"

        "Опишите пожелания (например: *сделай атмосферу более мрачной, добавь неоновый свет*):",

        parse_mode="Markdown"

    )

    await state.set_state(SimpleVideoFlow.waiting_modifications)


@dp.message(SimpleVideoFlow.waiting_modifications)

async def process_simple_video_modifications(message: types.Message, state: FSMContext):

    data = await state.get_data()

    status = await message.answer("🤖 Обновляю сценарий с учетом твоих правок...")

    

    video_data = await expand_video_prompt(data.get("initial_prompt", ""), changes=message.text)

    await state.update_data(

        english_prompt=video_data["english_prompt"],

        russian_explanation=video_data["russian_explanation"],

        duration=video_data["duration"]

    )


    await status.delete()

    

    text = (

        f"🎬 **Обновленный сценарий:**\n\n"

        f"📝 **Описание (RU):**\n*{video_data['russian_explanation']}*\n\n"

        f"⏱ **Длительность:** `{video_data['duration']}`\n\n"

        f"🇬🇧 **Итоговый промпт (EN):**\n`{video_data['english_prompt']}`\n\n"

        f"Теперь подходит?"

    )

    await message.answer(text, reply_markup=kb_simple_video_review(), parse_mode="Markdown")

    await state.set_state(SimpleVideoFlow.reviewing_prompt)


@dp.callback_query(SimpleVideoFlow.reviewing_prompt, F.data == "simple_video_confirm")

async def confirm_simple_video(callback: types.CallbackQuery, state: FSMContext):

    await callback.answer()

    data = await state.get_data()

    user = await get_or_create_user(callback.from_user.id, callback.from_user.username)

    price = PRICES["simple_video"]


    async with async_session() as session:

        if not await check_balance(session, user.id, price):

            await safe_edit_text(callback, "❌ Недостаточно монет для генерации видео!")

            await state.clear()

            return


        await change_balance(session, user.id, -price, "simple_video_gen", f"Видео: {data['english_prompt'][:30]}")


    await safe_edit_text(

        callback,

        f"🚀 **Запрос утвержден и отправлен в видеомодель!**\n\n"

        f"📌 **Английский промпт:**\n`{data['english_prompt']}`\n\n"

        f"⏱ **Длительность:** {data['duration']}\n"

        f"💰 **Списано:** {price} монет\n\n"

        f"*(Подключение рендера видео произойдет после запуска видеомодели на сервере)*",

        reply_markup=kb_main_menu(),

        parse_mode="Markdown"

    )

    await state.clear()


# --- РАЗДЕЛ 3: СЛОЖНАЯ ГЕНЕРАЦИЯ ВИДЕО (KALEIDO-14B-S2V) ---

@dp.callback_query(F.data == "menu_complex_video")

async def start_complex_video(callback: types.CallbackQuery, state: FSMContext):

    await callback.answer()

    user = await get_or_create_user(callback.from_user.id, callback.from_user.username)

    price = PRICES["complex_video"]


    if user.balance < price:

        await safe_edit_text(

            callback,

            f"❌ **Недостаточно монет!**\n\n"

            f"Стоимость видеогенерации: **{price} монет**.\n"

            f"Твой баланс: **{user.balance} монет**.",

            reply_markup=InlineKeyboardMarkup(inline_keyboard=[

                [InlineKeyboardButton(text="📁 Перейти в профиль", callback_data="menu_profile")],

                [InlineKeyboardButton(text="⬅️ Главное меню", callback_data="menu_main")]

            ]),

            parse_mode="Markdown"

        )

        return


    async with async_session() as session:

        result = await session.execute(select(Asset).where(Asset.user_id == user.id))

        user_assets = result.scalars().all()


    if not user_assets:

        await safe_edit_text(

            callback,

            "⚙️ **Сложная генерация видео (Kaleido-14B-S2V)**\n\n"

            "У тебя пока нет сохраненных персонажей или локаций. Добавим первый актив?",

            reply_markup=kb_ask_asset("character"),

            parse_mode="Markdown"

        )

        return


    await state.set_state(ComplexVideoFlow.selecting_assets)

    await state.update_data(selected_asset_ids=[])


    keyboard = kb_build_asset_selection(user_assets, set())

    await safe_edit_text(

        callback,

        "⚙️ **Конструктор сцены (Kaleido-14B-S2V)**\n\n"

        "Отметь галочками персонажей и локации, которые должны участвовать в кадре как референсы:",

        reply_markup=keyboard,

        parse_mode="Markdown"

    )


@dp.callback_query(ComplexVideoFlow.selecting_assets, F.data.startswith("toggle_asset_"))

async def toggle_asset_selection(callback: types.CallbackQuery, state: FSMContext):

    await callback.answer()

    asset_id = int(callback.data.split("_")[2])

    data = await state.get_data()

    selected_ids = set(data.get("selected_asset_ids", []))


    if asset_id in selected_ids:

        selected_ids.remove(asset_id)

    else:

        if len(selected_ids) >= 3:

            await callback.answer("⚠️ Можно выбрать не более 3 референсов одновременно!", show_alert=True)

            return

        selected_ids.add(asset_id)


    await state.update_data(selected_asset_ids=list(selected_ids))


    user = await get_or_create_user(callback.from_user.id, callback.from_user.username)

    async with async_session() as session:

        result = await session.execute(select(Asset).where(Asset.user_id == user.id))

        user_assets = result.scalars().all()


    keyboard = kb_build_asset_selection(user_assets, selected_ids)

    await callback.message.edit_reply_markup(reply_markup=keyboard)


@dp.callback_query(ComplexVideoFlow.selecting_assets, F.data == "complex_add_new_asset")

async def complex_add_new_asset(callback: types.CallbackQuery, state: FSMContext):

    await callback.answer()

    await safe_edit_text(

        callback,

        "Добавим **персонажей**?",

        reply_markup=kb_ask_asset("character"),

        parse_mode="Markdown"

    )


@dp.callback_query(ComplexVideoFlow.selecting_assets, F.data == "complex_confirm_assets")

async def confirm_asset_selection(callback: types.CallbackQuery, state: FSMContext):

    await callback.answer()

    data = await state.get_data()

    selected_ids = data.get("selected_asset_ids", [])


    if not selected_ids:

        await callback.answer("⚠️ Выберите хотя бы один референс для сцены!", show_alert=True)

        return


    async with async_session() as session:

        result = await session.execute(select(Asset).where(Asset.id.in_(selected_ids)))

        selected_assets = result.scalars().all()


    names_list = "\n".join([f"• `{asset.name}` ({'персонаж' if asset.asset_type == 'character' else 'локация'})" for asset in selected_assets])

    

    await safe_edit_text(

        callback,

        f"✅ **Выбранные референсы:**\n{names_list}\n\n"

        f"Теперь введи текстовое описание действия (промпт) для сцены.\n"

        f"*(Например: заходит в комнату, оглядывается и улыбается)*",

        parse_mode="Markdown"

    )

    await state.set_state(ComplexVideoFlow.waiting_prompt)


@dp.message(ComplexVideoFlow.waiting_prompt)

async def process_complex_video_prompt(message: types.Message, state: FSMContext):

    data = await state.get_data()

    selected_ids = data.get("selected_asset_ids", [])

    user = await get_or_create_user(message.from_user.id, message.from_user.username)

    price = PRICES["complex_video"]


    async with async_session() as session:

        if not await check_balance(session, user.id, price):

            await message.answer("❌ Недостаточно монет! Генерация отменена.")

            await state.clear()

            return


        result = await session.execute(select(Asset).where(Asset.id.in_(selected_ids)))

        selected_assets = result.scalars().all()


    translated_action = await translate_to_english(message.text)


    ref_descriptions = []

    for idx, asset in enumerate(selected_assets, start=1):

        ref_descriptions.append(f"image {idx} is {asset.asset_type} '{asset.name}'")

    

    formatted_prompt = f"Using {', '.join(ref_descriptions)}: {translated_action}"


    status = await message.answer("🎬 Подготавливаю кадры и зажигаю Kaleido-14B-S2V...")

    await asyncio.sleep(2)

    

    await status.edit_text(

        f"🚀 **Запрос сформирован для Kaleido-14B-S2V!**\n\n"

        f"📌 **Итоговый промпт:**\n`{formatted_prompt}`\n\n"

        f"🖼 **Прикрепленные файлы:** {len(selected_assets)} шт.\n\n"

        f"*(Подключение ComfyUI видеомодели произойдет после деплоя на сервер)*",

        reply_markup=kb_main_menu(),

        parse_mode="Markdown"

    )

    await state.clear()


# --- ВСПОМОГАТЕЛЬНЫЕ ХЭНДЛЕРЫ ДОБАВЛЕНИЯ АКТИВОВ ---

@dp.callback_query(F.data == "add_char_upload")

async def char_upload(callback: types.CallbackQuery, state: FSMContext):

    await callback.answer()

    await safe_edit_text(callback, "Отправь мне фотографию персонажа 📸")

    await state.set_state(SetupFlow.waiting_char_photo)


@dp.callback_query(F.data == "add_char_gen")

async def char_gen(callback: types.CallbackQuery, state: FSMContext):

    await callback.answer()

    user = await get_or_create_user(callback.from_user.id, callback.from_user.username)

    price = PRICES["character"]


    if user.balance < price:

        await callback.answer(f"❌ Недостаточно монет ({price} монет необходимо)!", show_alert=True)

        return


    await safe_edit_text(callback, f"Напиши промпт для генерации персонажа 🎨 (Стоимость: {price} монет)")

    await state.set_state(SetupFlow.waiting_char_prompt)


@dp.message(SetupFlow.waiting_char_photo, F.photo)

async def process_char_photo(message: types.Message, state: FSMContext):

    photo = message.photo[-1]

    

    save_dir = get_user_media_dir(message.from_user.id, "characters")

    file_path = save_dir / f"{photo.file_id}.jpg"

    await bot.download(photo, destination=file_path)

    

    await state.update_data(saved_photo_path=str(file_path), telegram_file_id=photo.file_id)

    await message.answer("Фото сохранено! Как зовут персонажа?")

    await state.set_state(SetupFlow.waiting_char_name)


@dp.message(SetupFlow.waiting_char_prompt)

async def process_char_prompt(message: types.Message, state: FSMContext):

    user = await get_or_create_user(message.from_user.id, message.from_user.username)

    price = PRICES["character"]


    async with async_session() as session:

        if not await check_balance(session, user.id, price):

            await message.answer("❌ Недостаточно монет! Генерация отменена.")

            await state.clear()

            return


    status = await message.answer("🎨 Перевожу промпт и генерирую изображение...")

    try:

        img_bytes = await generate_image(message.text, mode="character")

        

        async with async_session() as session:

            await change_balance(session, user.id, -price, "char_gen", "Генерация персонажа")


        await save_temp_image(img_bytes, state)

        await status.delete()

        sent_msg = await message.answer_photo(

            BufferedInputFile(img_bytes, filename="gen.jpg"),

            caption=f"Вот результат! (Списано: {price} монет). Подходит?",

            reply_markup=kb_review_generated("character")

        )

        if sent_msg.photo:

            await state.update_data(telegram_file_id=sent_msg.photo[-1].file_id)

    except Exception as e:

        await status.edit_text(f"❌ Ошибка генерации: {e}. Монеты не списаны.")


@dp.callback_query(F.data == "char_gen_retry")

async def char_retry(callback: types.CallbackQuery, state: FSMContext):

    await callback.answer()

    user = await get_or_create_user(callback.from_user.id, callback.from_user.username)

    price = PRICES["character"]


    if user.balance < price:

        await callback.answer(f"❌ Недостаточно монет ({price} монет необходимо)!", show_alert=True)

        return


    await callback.message.edit_reply_markup()

    await callback.message.answer(f"Напиши новый промпт для персонажа 🎨 ({price} монет)")

    await state.set_state(SetupFlow.waiting_char_prompt)


@dp.callback_query(F.data == "char_gen_ok")

async def char_ok(callback: types.CallbackQuery, state: FSMContext):

    await callback.answer()

    await callback.message.edit_reply_markup()

    await callback.message.answer("Супер! Как зовут этого персонажа?")

    await state.set_state(SetupFlow.waiting_char_name)


@dp.message(SetupFlow.waiting_char_name)

async def process_char_name(message: types.Message, state: FSMContext):

    data = await state.get_data()

    user = await get_or_create_user(message.from_user.id, message.from_user.username)

    

    current_path = Path(data["saved_photo_path"])

    

    if "temp" in str(current_path) and current_path.exists():

        target_dir = get_user_media_dir(message.from_user.id, "characters")

        final_path = target_dir / f"char_{uuid.uuid4().hex}.jpg"

        os.rename(current_path, final_path)

        saved_path = str(final_path)

    else:

        saved_path = str(current_path)


    async with async_session() as session:

        session.add(Asset(

            user_id=user.id, 

            asset_type="character", 

            name=message.text, 

            file_path=saved_path,

            telegram_file_id=data.get("telegram_file_id")

        ))

        await session.commit()


    await message.answer(f"✅ Персонаж '{message.text}' добавлен!\n\nЧто делаем дальше?", reply_markup=kb_ask_asset("character"))


@dp.callback_query(F.data == "skip_char")

async def transition_to_locations(callback: types.CallbackQuery):

    await callback.answer()

    await safe_edit_text(

        callback,

        "Переходим к окружению. Добавим **локации**?",

        reply_markup=kb_ask_asset("location"),

        parse_mode="Markdown"

    )


@dp.callback_query(F.data == "add_loc_upload")

async def loc_upload(callback: types.CallbackQuery, state: FSMContext):

    await callback.answer()

    await safe_edit_text(callback, "Отправь мне фотографию локации 🏞")

    await state.set_state(SetupFlow.waiting_loc_photo)


@dp.callback_query(F.data == "add_loc_gen")

async def loc_gen(callback: types.CallbackQuery, state: FSMContext):

    await callback.answer()

    user = await get_or_create_user(callback.from_user.id, callback.from_user.username)

    price = PRICES["location"]


    if user.balance < price:

        await callback.answer(f"❌ Недостаточно монет ({price} монет необходимо)!", show_alert=True)

        return


    await safe_edit_text(callback, f"Напиши промпт для генерации локации 🎨 (Стоимость: {price} монет)")

    await state.set_state(SetupFlow.waiting_loc_prompt)


@dp.message(SetupFlow.waiting_loc_photo, F.photo)

async def process_loc_photo(message: types.Message, state: FSMContext):

    photo = message.photo[-1]

    

    save_dir = get_user_media_dir(message.from_user.id, "locations")

    file_path = save_dir / f"{photo.file_id}.jpg"

    await bot.download(photo, destination=file_path)

    

    await state.update_data(saved_photo_path=str(file_path), telegram_file_id=photo.file_id)

    await message.answer("Фон сохранен! Напиши краткое название локации.")

    await state.set_state(SetupFlow.waiting_loc_name)


@dp.message(SetupFlow.waiting_loc_prompt)

async def process_loc_prompt(message: types.Message, state: FSMContext):

    user = await get_or_create_user(message.from_user.id, message.from_user.username)

    price = PRICES["location"]


    async with async_session() as session:

        if not await check_balance(session, user.id, price):

            await message.answer("❌ Недостаточно монет! Генерация отменена.")

            await state.clear()

            return


    status = await message.answer("🎨 Перевожу промпт и генерирую окружение...")

    try:

        img_bytes = await generate_image(message.text, mode="location")

        

        async with async_session() as session:

            await change_balance(session, user.id, -price, "loc_gen", "Генерация локации")


        await save_temp_image(img_bytes, state)

        await status.delete()

        sent_msg = await message.answer_photo(

            BufferedInputFile(img_bytes, filename="gen.jpg"),

            caption=f"Вот результат! (Списано: {price} монет). Подходит?",

            reply_markup=kb_review_generated("location")

        )

        if sent_msg.photo:

            await state.update_data(telegram_file_id=sent_msg.photo[-1].file_id)

    except Exception as e:

        await status.edit_text(f"❌ Ошибка генерации: {e}. Монеты не списаны.")


@dp.callback_query(F.data == "loc_gen_retry")

async def loc_retry(callback: types.CallbackQuery, state: FSMContext):

    await callback.answer()

    user = await get_or_create_user(callback.from_user.id, callback.from_user.username)

    price = PRICES["location"]


    if user.balance < price:

        await callback.answer(f"❌ Недостаточно монет ({price} монет необходимо)!", show_alert=True)

        return


    await callback.message.edit_reply_markup()

    await callback.message.answer(f"Напиши новый промпт для локации 🎨 ({price} монет)")

    await state.set_state(SetupFlow.waiting_loc_prompt)


@dp.callback_query(F.data == "loc_gen_ok")

async def loc_ok(callback: types.CallbackQuery, state: FSMContext):

    await callback.answer()

    await callback.message.edit_reply_markup()

    await callback.message.answer("Отлично! Как назовем эту локацию?")

    await state.set_state(SetupFlow.waiting_loc_name)


@dp.message(SetupFlow.waiting_loc_name)

async def process_loc_name(message: types.Message, state: FSMContext):

    data = await state.get_data()

    user = await get_or_create_user(message.from_user.id, message.from_user.username)

    

    current_path = Path(data["saved_photo_path"])

    

    if "temp" in str(current_path) and current_path.exists():

        target_dir = get_user_media_dir(message.from_user.id, "locations")

        final_path = target_dir / f"loc_{uuid.uuid4().hex}.jpg"

        os.rename(current_path, final_path)

        saved_path = str(final_path)

    else:

        saved_path = str(current_path)


    async with async_session() as session:

        session.add(Asset(

            user_id=user.id, 

            asset_type="location", 

            name=message.text, 

            file_path=saved_path,

            telegram_file_id=data.get("telegram_file_id")

        ))

        await session.commit()


    await message.answer(f"✅ Локация '{message.text}' добавлена!\n\nЧто делаем дальше?", reply_markup=kb_ask_asset("location"))


@dp.callback_query(F.data == "skip_loc")

async def finish_setup(callback: types.CallbackQuery, state: FSMContext):

    await callback.answer()

    await state.clear()

    await safe_edit_text(

        callback,

        "🎬 **Подготовка активов завершена!**\n\nВсе ресурсы успешно записаны в базу данных.",

        reply_markup=kb_main_menu(),

        parse_mode="Markdown"

    )


# --- РАЗДЕЛ 4: БАЗА ДАННЫХ И ИСТОРИЯ ПОЛЬЗОВАТЕЛЯ ---

@dp.callback_query(F.data == "menu_profile")

async def open_profile(callback: types.CallbackQuery):

    await callback.answer()

    user = await get_or_create_user(callback.from_user.id, callback.from_user.username)

    

    text = (

        f"📁 **Мой профиль**\n\n"

        f"👤 Пользователь: @{user.username or 'без_юзернейма'}\n"

        f"💰 Твой баланс: **{user.balance} монет**\n\n"

        f"Здесь хранится твоя библиотека активов и история генераций:"

    )

    await safe_edit_text(callback, text, reply_markup=kb_profile_menu(), parse_mode="Markdown")


@dp.callback_query(F.data == "get_free_coins")

async def get_free_coins(callback: types.CallbackQuery):

    user = await get_or_create_user(callback.from_user.id, callback.from_user.username)

    

    async with async_session() as session:

        await change_balance(session, user.id, 5, "daily_bonus", "Бесплатный бонус")

        

    await callback.answer("🎉 Тебе зачислено +5 бонусных монет!", show_alert=True)

    

    async with async_session() as session:

        updated_user = await session.get(User, user.id)

        balance = updated_user.balance if updated_user else 0


    text = (

        f"📁 **Мой профиль**\n\n"

        f"👤 Пользователь: @{user.username or 'без_юзернейма'}\n"

        f"💰 Твой баланс: **{balance} монет**\n\n"

        f"Здесь хранится твоя библиотека активов и история генераций:"

    )

    await safe_edit_text(callback, text, reply_markup=kb_profile_menu(), parse_mode="Markdown")


# --- ИНТЕРАКТИВНЫЙ ПРОСМОТР АКТИВОВ С ПАГИНАЦИЕЙ ---

@dp.callback_query(F.data == "view_chars")

@dp.callback_query(F.data.startswith("view_chars_page:"))

@dp.callback_query(F.data == "view_locs")

@dp.callback_query(F.data.startswith("view_locs_page:"))

async def view_assets_list(callback: types.CallbackQuery):

    await callback.answer()

    user = await get_or_create_user(callback.from_user.id, callback.from_user.username)

    

    asset_type = "character" if "chars" in callback.data else "location"

    page = 1

    if ":" in callback.data:

        try:

            page = int(callback.data.split(":")[1])

        except ValueError:

            page = 1


    async with async_session() as session:

        count_stmt = select(func.count()).select_from(Asset).where(

            Asset.user_id == user.id, Asset.asset_type == asset_type

        )

        total_count = (await session.execute(count_stmt)).scalar() or 0


        title_type = "персонажи" if asset_type == "character" else "локации"

        emoji = "👤" if asset_type == "character" else "🏞"


        if total_count == 0:

            await safe_edit_text(

                callback,

                f"{emoji} **У тебя пока нет сохраненных {title_type}.**",

                reply_markup=InlineKeyboardMarkup(inline_keyboard=[

                    [InlineKeyboardButton(text="⬅️ Назад в профиль", callback_data="menu_profile")]

                ]),

                parse_mode="Markdown"

            )

            return


        total_pages = math.ceil(total_count / PAGE_SIZE)

        page = max(1, min(page, total_pages))


        items_stmt = (

            select(Asset)

            .where(Asset.user_id == user.id, Asset.asset_type == asset_type)

            .order_by(Asset.id.desc())

            .offset((page - 1) * PAGE_SIZE)

            .limit(PAGE_SIZE)

        )

        items = (await session.execute(items_stmt)).scalars().all()


    prefix = "chars" if asset_type == "character" else "locs"

    text_lines = [f"{emoji} **Твои {title_type} (Стр. {page}/{total_pages}):**\n"]

    num_buttons = []


    for idx, item in enumerate(items, start=1):

        text_lines.append(f"**{idx}.** {item.name} (ID: `{item.id}`)")

        num_buttons.append(InlineKeyboardButton(text=f"{idx}", callback_data=f"asset_show_{item.id}_{prefix}_{page}"))


    keyboard_rows = []

    for i in range(0, len(num_buttons), 5):

        keyboard_rows.append(num_buttons[i:i+5])


    if total_pages > 1:

        nav_row = []

        if page > 1:

            nav_row.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"view_{prefix}_page:{page - 1}"))

        else:

            nav_row.append(InlineKeyboardButton(text=" ", callback_data="noop"))


        nav_row.append(InlineKeyboardButton(text=f"{page}/{total_pages}", callback_data="noop"))


        if page < total_pages:

            nav_row.append(InlineKeyboardButton(text="Вперед ▶️", callback_data=f"view_{prefix}_page:{page + 1}"))

        else:

            nav_row.append(InlineKeyboardButton(text=" ", callback_data="noop"))


        keyboard_rows.append(nav_row)


    keyboard_rows.append([InlineKeyboardButton(text="⬅️ Назад в профиль", callback_data="menu_profile")])


    await safe_edit_text(

        callback,

        "\n".join(text_lines),

        reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard_rows),

        parse_mode="Markdown"

    )


@dp.callback_query(F.data.startswith("asset_show_"))

async def show_asset_item(callback: types.CallbackQuery):

    await callback.answer()

    parts = callback.data.split("_")

    asset_id = int(parts[2])

    prefix = parts[3]

    from_page = int(parts[4]) if len(parts) > 4 else 1


    async with async_session() as session:

        result = await session.execute(select(Asset).where(Asset.id == asset_id))

        item = result.scalar_one_or_none()


    if not item:

        await callback.message.answer("❌ Актив не найден.")

        return


    try:

        await callback.message.delete()

    except Exception:

        pass


    caption = f"👤 **Имя:** {item.name}\n🆔 ID актива: `{item.id}`" if item.asset_type == "character" else f"🏞 **Название:** {item.name}\n🆔 ID актива: `{item.id}`"


    kb_back = InlineKeyboardMarkup(inline_keyboard=[

        [InlineKeyboardButton(text="⬅️ Назад к списку", callback_data=f"view_{prefix}_page:{from_page}")]

    ])


    if item.telegram_file_id:

        await callback.message.answer_photo(item.telegram_file_id, caption=caption, parse_mode="Markdown", reply_markup=kb_back)

    elif os.path.exists(item.file_path):

        await callback.message.answer_photo(FSInputFile(item.file_path), caption=caption, parse_mode="Markdown", reply_markup=kb_back)

    else:

        await callback.message.answer("❌ Файл не найден на сервере.", reply_markup=kb_back)


# --- ИНТЕРАКТИВНАЯ ИСТОРИЯ ГЕНЕРАЦИЙ ---

@dp.callback_query(F.data == "view_history")

@dp.callback_query(F.data.startswith("view_history_page:"))

async def view_history(callback: types.CallbackQuery):

    await callback.answer()

    user = await get_or_create_user(callback.from_user.id, callback.from_user.username)

    

    page = 1

    if ":" in callback.data:

        try:

            page = int(callback.data.split(":")[1])

        except ValueError:

            page = 1


    async with async_session() as session:

        count_stmt = select(func.count()).select_from(Generation).where(Generation.user_id == user.id)

        total_count = (await session.execute(count_stmt)).scalar() or 0


        if total_count == 0:

            await safe_edit_text(

                callback,

                "📜 **История генераций пуста.**",

                reply_markup=InlineKeyboardMarkup(inline_keyboard=[

                    [InlineKeyboardButton(text="⬅️ Назад в профиль", callback_data="menu_profile")]

                ]),

                parse_mode="Markdown"

            )

            return


        total_pages = math.ceil(total_count / PAGE_SIZE)

        page = max(1, min(page, total_pages))


        items_stmt = (

            select(Generation)

            .where(Generation.user_id == user.id)

            .order_by(Generation.created_at.desc())

            .offset((page - 1) * PAGE_SIZE)

            .limit(PAGE_SIZE)

        )

        items = (await session.execute(items_stmt)).scalars().all()


    text_lines = [f"📜 **История генераций (Стр. {page}/{total_pages}):**\n"]

    num_buttons = []

    

    for idx, item in enumerate(items, start=1):

        prompt_short = item.prompt[:35] + "..." if len(item.prompt) > 35 else item.prompt

        text_lines.append(f"**{idx}.** {prompt_short}")

        num_buttons.append(InlineKeyboardButton(text=f"{idx}", callback_data=f"hist_show_{item.id}_{page}"))


    keyboard_rows = []

    for i in range(0, len(num_buttons), 5):

        keyboard_rows.append(num_buttons[i:i+5])


    if total_pages > 1:

        nav_row = []

        if page > 1:

            nav_row.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"view_history_page:{page - 1}"))

        else:

            nav_row.append(InlineKeyboardButton(text=" ", callback_data="noop"))


        nav_row.append(InlineKeyboardButton(text=f"{page}/{total_pages}", callback_data="noop"))


        if page < total_pages:

            nav_row.append(InlineKeyboardButton(text="Вперед ▶️", callback_data=f"view_history_page:{page + 1}"))

        else:

            nav_row.append(InlineKeyboardButton(text=" ", callback_data="noop"))


        keyboard_rows.append(nav_row)


    keyboard_rows.append([InlineKeyboardButton(text="⬅️ Назад в профиль", callback_data="menu_profile")])


    await safe_edit_text(

        callback,

        "\n".join(text_lines),

        reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard_rows),

        parse_mode="Markdown"

    )


@dp.callback_query(F.data.startswith("hist_show_"))

async def show_history_item(callback: types.CallbackQuery):

    await callback.answer()

    parts = callback.data.split("_")

    gen_id = int(parts[2])

    from_page = int(parts[3]) if len(parts) > 3 else 1


    async with async_session() as session:

        result = await session.execute(select(Generation).where(Generation.id == gen_id))

        item = result.scalar_one_or_none()


    if not item:

        await callback.message.answer("❌ Элемент истории не найден.")

        return


    try:

        await callback.message.delete()

    except Exception:

        pass


    date_str = item.created_at.strftime("%Y-%m-%d %H:%M")

    caption = f"🎨 **Промпт:** {item.prompt}\n📅 **Дата:** {date_str}"

    kb_back = InlineKeyboardMarkup(inline_keyboard=[

        [InlineKeyboardButton(text="⬅️ Назад к списку", callback_data=f"view_history_page:{from_page}")]

    ])


    if item.telegram_file_id:

        if item.media_type == "photo":

            await callback.message.answer_photo(item.telegram_file_id, caption=caption, parse_mode="Markdown", reply_markup=kb_back)

        elif item.media_type == "audio":

            await callback.message.answer_audio(item.telegram_file_id, caption=caption, parse_mode="Markdown", reply_markup=kb_back)

        else:

            await callback.message.answer_video(item.telegram_file_id, caption=caption, parse_mode="Markdown", reply_markup=kb_back)

    elif os.path.exists(item.file_path):

        if item.media_type == "photo":

            await callback.message.answer_photo(FSInputFile(item.file_path), caption=caption, parse_mode="Markdown", reply_markup=kb_back)

        elif item.media_type == "audio":

            await callback.message.answer_audio(FSInputFile(item.file_path), caption=caption, parse_mode="Markdown", reply_markup=kb_back)

        else:

            await callback.message.answer_video(FSInputFile(item.file_path), caption=caption, parse_mode="Markdown", reply_markup=kb_back)

    else:

        await callback.message.answer("❌ Файл не найден на сервере.", reply_markup=kb_back)


# ЗАЩИТА ОТ ОШИБОЧНОГО ВВОДА

@dp.message(SetupFlow.waiting_char_photo, ~F.photo)

@dp.message(SetupFlow.waiting_loc_photo, ~F.photo)

async def handle_photo_error(message: types.Message):

    await message.answer("Пожалуйста, отправь именно картинку.")


# ==========================================

# 10. ЗАПУСК БОТА

# ==========================================

async def main():

    logging.basicConfig(level=logging.INFO)

    await init_db()

    await bot.delete_webhook(drop_pending_updates=True)

    print("🤖 Бот запущен! Поддержка TTS, STT и Voice Changer активна.")

    await dp.start_polling(bot)


if __name__ == "__main__":

    asyncio.run(main()) 
