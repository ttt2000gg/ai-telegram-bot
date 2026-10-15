import asyncio
import json
import math
import os
import random
import uuid
import logging
from datetime import datetime
from pathlib import Path
from dotenv import load_dotenv

import httpx
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, BufferedInputFile, FSInputFile

from sqlalchemy import Integer, String, BigInteger, ForeignKey, DateTime, select, func
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

# ==========================================
# 1. НАСТРОЙКИ ПУТЕЙ И ОКРУЖЕНИЯ
# ==========================================
load_dotenv()
TOKEN = os.getenv("BOT_TOKEN")
COMFYUI_URL = os.getenv("COMFYUI_URL", "http://127.0.0.1:8188")

if not TOKEN:
    raise ValueError("Токен бота не найден! Проверь файл .env")

BASE_DIR = Path(__file__).parent
DATA_DIR = BASE_DIR / "data"
MEDIA_DIR = BASE_DIR / "media"
WORKFLOWS_DIR = BASE_DIR / "workflows"
STYLES_FILE = WORKFLOWS_DIR / "prompt_styles.json"

DATA_DIR.mkdir(exist_ok=True)
MEDIA_DIR.mkdir(exist_ok=True)
WORKFLOWS_DIR.mkdir(parents=True, exist_ok=True)

PAGE_SIZE = 10  # Количество элементов на страницу

PRICES = {
    "photo": 5,        # Обычная генерация фото
    "character": 5,    # Генерация персонажа
    "location": 5,     # Генерация локации
    "video": 50,       # Генерация видео (на будущее)
}

# ==========================================
# УПРАВЛЕНИЕ СТРУКТУРОЙ ПАПОК МЕДИА
# ==========================================
def get_user_media_dir(telegram_id: int, folder_type: str) -> Path:
    """
    Возвращает путь к нужной папке и создает её:
    - 'temp' -> media/temp/
    - 'characters' -> media/users/<id>/characters/
    - 'locations' -> media/users/<id>/locations/
    - 'generations' -> media/users/<id>/generations/
    """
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
    media_type: Mapped[str] = mapped_column(String(20)) # 'photo' или 'video'
    file_path: Mapped[str] = mapped_column(String(255))
    telegram_file_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)

async def init_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

# ==========================================
# 3. ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ КРЕДИТОВ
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
# 4. ФУНКЦИИ COMFYUI API И РАБОТА С СТИЛЯМИ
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

        raise TimeoutError("ComfyUI не вернул изображение за 10 минут")

async def generate_image(prompt: str, mode: str = "general") -> bytes:
    workflow = load_workflow("sdxl_artistic.json")
    styles = load_prompt_styles()

    style = styles.get(mode, styles.get("general", {}))
    pos_suffix = style.get("positive_suffix", "")
    neg_prompt = style.get("negative", "")

    final_positive = f"{prompt}, {pos_suffix}".strip(", ") if pos_suffix else prompt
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
# 5. МАШИНА СОСТОЯНИЙ (FSM)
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

# ==========================================
# 6. КЛАВИАТУРЫ
# ==========================================
def kb_main_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎨 Генерация фото (5 монет)", callback_data="menu_photo")],
        [InlineKeyboardButton(text="🎬 Простая генерация видео", callback_data="menu_simple_video")],
        [InlineKeyboardButton(text="⚙️ Сложная генерация (Сбор активов)", callback_data="menu_complex_video")],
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

# ==========================================
# 7. ЛОГИКА БОТА И ХЭНДЛЕРЫ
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
    """Сохраняет временную картинку в media/temp/"""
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
        f"🎬 **Добро пожаловать в AI Video Studio!**\n\n"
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
            f"Твой баланс: **{user.balance} монет**.\n\n"
            f"Зайди в профиль, чтобы получить бонусные монеты!",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="📁 Перейти в профиль", callback_data="menu_profile")],
                [InlineKeyboardButton(text="⬅️ Главное меню", callback_data="menu_main")]
            ]),
            parse_mode="Markdown"
        )
        return

    await safe_edit_text(
        callback,
        f"🎨 **Простая генерация фото** (Стоимость: {price} монет)\n\nНапиши промпт (описание картинки):",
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

    status = await message.answer("🎨 Генерирую изображение...")
    
    try:
        img_bytes = await generate_image(message.text, mode="general")
        
        # Сохраняем в media/users/<telegram_id>/generations/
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

# --- РАЗДЕЛ 2: ПРОСТАЯ ГЕНЕРАЦИЯ ВИДЕО (ЗАГЛУШКА) ---
@dp.callback_query(F.data == "menu_simple_video")
async def simple_video_stub(callback: types.CallbackQuery):
    await callback.answer("Раздел в разработке!", show_alert=True)
    await safe_edit_text(
        callback,
        "🎬 **Простая генерация видео**\n\n"
        "Этот раздел предназначен для быстрой генерации роликов по одному промпту. "
        "Кнопка готова и будет подключена сразу после деплоя видеомодели на сервер!",
        reply_markup=kb_main_menu(),
        parse_mode="Markdown"
    )

# --- РАЗДЕЛ 3: СЛОЖНАЯ ГЕНЕРАЦИЯ ВИДЕО ---
@dp.callback_query(F.data == "menu_complex_video")
async def start_complex_video(callback: types.CallbackQuery, state: FSMContext):
    await callback.answer()
    await safe_edit_text(
        callback,
        "⚙️ **Сложная генерация видео (Подготовка активов)**\n\n"
        "Сначала настроим базу персонажей и локаций для видео. Добавим **персонажей**?",
        reply_markup=kb_ask_asset("character"),
        parse_mode="Markdown"
    )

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
    
    # Сохраняем сразу в media/users/<telegram_id>/characters/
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

    status = await message.answer("🎨 Генерирую изображение...")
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
    
    # Если картинка из временной папки, перемещаем в личную папку юзера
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
    
    # Сохраняем сразу в media/users/<telegram_id>/locations/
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

    status = await message.answer("🎨 Генерирую окружение...")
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
    
    # Если картинка из временной папки, перемещаем в личную папку юзера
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
        "🎬 **Подготовка активов завершена!**\n\nВсе ресурсы успешно записаны в базу данных. Здесь в будущем развернется сценарный видеогенератор.",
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
        else:
            await callback.message.answer_video(item.telegram_file_id, caption=caption, parse_mode="Markdown", reply_markup=kb_back)
    elif os.path.exists(item.file_path):
        if item.media_type == "photo":
            await callback.message.answer_photo(FSInputFile(item.file_path), caption=caption, parse_mode="Markdown", reply_markup=kb_back)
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
# 8. ЗАПУСК БОТА
# ==========================================
async def main():
    logging.basicConfig(level=logging.INFO)
    await init_db()
    await bot.delete_webhook(drop_pending_updates=True)
    print("🤖 Бот запущен! Динамические медиа-папки активны.")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
