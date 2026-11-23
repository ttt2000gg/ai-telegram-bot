import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = ROOT.parent
load_dotenv(PROJECT_ROOT / ".env")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

COMFYUI_URL = os.getenv(
    "COMFYUI_URL",
    "http://127.0.0.1:8188"
).rstrip("/")

WORKFLOW_PATH = ROOT / "minimax_h3.json"

TEMP_DIR = ROOT / "temp"
TEMP_DIR.mkdir(exist_ok=True)

GENERATION_LOCK = asyncio.Lock()

LORA_PAGE_SIZE = 8

# Разрешённые значения Resolution Selector.
ALLOWED_MEGAPIXELS = {
    Decimal("0.2"),
    Decimal("0.3"),
    Decimal("0.4"),
    Decimal("0.5"),
    Decimal("0.6"),
    Decimal("0.7"),
    Decimal("0.8"),
    Decimal("0.9"),
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    handlers=[logging.StreamHandler()]
)

log = logging.getLogger("minimax-bot")


@dataclass
class GenerationJob:
    photos: list[tuple[bytes, str]]
    audios: list[tuple[bytes, str]]
    video_format: str
    selected_loras: list[str]
    duration: float
    megapixels: float
    prompt: str


@dataclass
class UserSession:
    jobs: list[GenerationJob] = field(default_factory=list)

    expected_photos: int = 0
    photos: list[tuple[bytes, str]] = field(default_factory=list)
    expected_audios: int = 0
    audios: list[tuple[bytes, str]] = field(default_factory=list)
    video_format: str = "auto"

    stage: str = "idle"

    available_loras: list[str] = field(default_factory=list)
    selected_loras: list[str] = field(default_factory=list)

    duration: float | None = None
    megapixels: float | None = None


sessions: dict[int, UserSession] = {}


# ============================================================
# KEYBOARDS
# ============================================================

def count_keyboard(prefix: str, maximum: int, label: str):
    rows = []
    for start in range(0, maximum + 1, 3):
        rows.append([
            InlineKeyboardButton(text=f"{count} {label}", callback_data=f"{prefix}:{count}")
            for count in range(start, min(start + 3, maximum + 1))
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def format_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="MP4", callback_data="format:mp4"),
        InlineKeyboardButton(text="WebM", callback_data="format:webm"),
        InlineKeyboardButton(text="Авто", callback_data="format:auto"),
    ]])


def add_prompt_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Да, добавить", callback_data="queue:yes"),
        InlineKeyboardButton(text="Нет, запускать", callback_data="queue:no"),
    ]])


def lora_keyboard(user_session: UserSession, page: int = 0):

    names = user_session.available_loras

    pages = max(
        1,
        (len(names) + LORA_PAGE_SIZE - 1) // LORA_PAGE_SIZE
    )

    page = max(0, min(page, pages - 1))

    start = page * LORA_PAGE_SIZE
    subset = names[start:start + LORA_PAGE_SIZE]

    rows = []

    for offset in range(0, len(subset), 2):

        row = []

        for index in range(offset, min(offset + 2, len(subset))):

            name = subset[index]
            absolute_index = start + index

            selected = name in user_session.selected_loras
            prefix = "☑ " if selected else "▫ "

            label = prefix + name

            if len(label) > 60:
                label = prefix + name[:55] + "…"

            row.append(
                InlineKeyboardButton(
                    text=label,
                    callback_data=f"lora:t:{absolute_index}:{page}"
                )
            )

        rows.append(row)

    navigation = []

    if page > 0:
        navigation.append(
            InlineKeyboardButton(
                text="‹ Назад",
                callback_data=f"lora:p:{page - 1}"
            )
        )

    navigation.append(
        InlineKeyboardButton(
            text=f"{page + 1}/{pages}",
            callback_data="lora:noop"
        )
    )

    if page + 1 < pages:
        navigation.append(
            InlineKeyboardButton(
                text="Вперёд ›",
                callback_data=f"lora:p:{page + 1}"
            )
        )

    rows.append(navigation)

    rows.append([
        InlineKeyboardButton(
            text="Готово",
            callback_data="lora:done"
        )
    ])

    rows.append([
        InlineKeyboardButton(
            text="Без LoRA",
            callback_data="lora:none"
        )
    ])

    return InlineKeyboardMarkup(inline_keyboard=rows)


# ============================================================
# VALIDATION
# ============================================================

def parse_duration(value: str) -> float | None:

    """
    Принимает любое положительное конечное число секунд.
    Поддерживает точку и запятую в качестве десятичного разделителя.
    """

    try:
        number = Decimal(value.strip().replace(",", "."))

    except InvalidOperation:
        return None

    if not number.is_finite() or number <= 0:
        return None

    return float(number)


def parse_megapixels(value: str) -> float | None:

    """
    Разрешает строго 0.2, 0.3, ... 0.9.
    Значения 0.21, 0.74 и прочие отклоняются.
    """

    try:
        number = Decimal(value.strip().replace(",", "."))

    except InvalidOperation:
        return None

    if number not in ALLOWED_MEGAPIXELS:
        return None

    return float(number)


# ============================================================
# COMFYUI
# ============================================================

def load_workflow():

    with WORKFLOW_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


async def get_available_loras(http):

    errors = []

    for node_type in (
        "LoraLoaderModelOnly",
        "LoraLoader",
    ):

        try:

            async with http.get(
                f"{COMFYUI_URL}/object_info/{node_type}"
            ) as response:

                if response.status != 200:
                    errors.append(
                        f"{node_type}: HTTP {response.status}"
                    )
                    continue

                info = await response.json()

            node = info.get(node_type, {})

            required = node.get(
                "input", {}
            ).get("required", {})

            field = required.get("lora_name")

            if field and isinstance(field[0], list):

                names = [
                    str(x)
                    for x in field[0]
                    if str(x).lower() != "none"
                ]

                if names:
                    return sorted(set(names), key=str.lower)

        except Exception as exc:
            errors.append(str(exc))

    raise RuntimeError(
        "Не удалось получить список LoRA из ComfyUI. "
        + "; ".join(errors)
    )


async def comfy_upload_image(http, image_bytes, filename):

    data = aiohttp.FormData()

    suffix = Path(filename).suffix.lower()
    image_mime = {".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                  ".png": "image/png", ".webp": "image/webp"}.get(suffix, "application/octet-stream")
    data.add_field("image", image_bytes, filename=filename, content_type=image_mime)

    data.add_field("type", "input")
    data.add_field("overwrite", "false")

    async with http.post(
        f"{COMFYUI_URL}/upload/image",
        data=data
    ) as response:

        body = await response.text()

        if response.status != 200:
            raise RuntimeError(
                f"Image upload failed: {body[:1000]}"
            )

        result = json.loads(body)

    if not result.get("name"):
        raise RuntimeError(
            f"Invalid upload response: {result}"
        )

    return result["name"]


async def comfy_upload_audio(http, audio_bytes, filename):
    data = aiohttp.FormData()
    suffix = Path(filename).suffix.lower()
    mime = {
        ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4",
        ".ogg": "audio/ogg", ".flac": "audio/flac", ".aac": "audio/aac",
    }.get(suffix, "application/octet-stream")
    data.add_field("audio", audio_bytes, filename=filename, content_type=mime)
    data.add_field("type", "input")
    data.add_field("overwrite", "false")
    async with http.post(f"{COMFYUI_URL}/upload/audio", data=data) as response:
        body = await response.text()
        if response.status != 200:
            raise RuntimeError(f"Audio upload failed: {body[:1000]}")
        result = json.loads(body)
    if not result.get("name"):
        raise RuntimeError(f"Invalid audio upload response: {result}")
    return result["name"]


def add_lora_chain(workflow, selected_loras):

    if not selected_loras:
        return

    next_id = max(
        int(k)
        for k in workflow
        if str(k).isdigit()
    ) + 1

    model_source = ["127", 0]

    for lora_name in selected_loras:

        node_id = str(next_id)
        next_id += 1

        workflow[node_id] = {
            "inputs": {
                "model": model_source,
                "lora_name": lora_name,
                "strength_model": 1.0,
            },
            "class_type": "LoraLoaderModelOnly",
            "_meta": {
                "title": f"Telegram LoRA: {lora_name}"
            }
        }

        model_source = [node_id, 0]

    workflow["141"]["inputs"]["on_false"] = model_source
    workflow["141"]["inputs"]["on_true"] = model_source

    workflow["124"]["inputs"]["model"] = model_source


async def submit_workflow(http, workflow, client_id):

    payload = {
        "prompt": workflow,
        "client_id": client_id
    }

    async with http.post(
        f"{COMFYUI_URL}/prompt",
        json=payload
    ) as response:

        body = await response.text()

        if response.status != 200:
            raise RuntimeError(
                f"ComfyUI rejected workflow: {body[:3000]}"
            )

        result = json.loads(body)

    prompt_id = result.get("prompt_id")

    if not prompt_id:
        raise RuntimeError(
            f"No prompt_id: {result}"
        )

    return prompt_id


def find_video_output(history_item):

    outputs = history_item.get("outputs", {})
    save_output = outputs.get("92", {})

    candidates = []

    def walk(value):

        if isinstance(value, dict):

            if value.get("filename") and value.get("type"):
                candidates.append(value)

            for child in value.values():
                walk(child)

        elif isinstance(value, list):

            for child in value:
                walk(child)

    walk(save_output)

    for item in candidates:

        if item.get("filename"):

            return {
                "filename": item["filename"],
                "subfolder": item.get("subfolder", ""),
                "type": item.get("type", "output"),
            }

    return None


async def wait_for_video(
    http,
    prompt_id,
    timeout_seconds=10800
):

    started = time.monotonic()

    while time.monotonic() - started < timeout_seconds:

        async with http.get(
            f"{COMFYUI_URL}/history/{prompt_id}"
        ) as response:

            history = (
                await response.json()
                if response.status == 200
                else {}
            )

        item = history.get(prompt_id)

        if item:

            status = item.get("status", {})

            if str(status.get("status_str", "")).lower() == "error":

                raise RuntimeError(
                    f"ComfyUI error: {status.get('messages', [])[-3:]}"
                )

            video = find_video_output(item)

            if video:

                async with http.get(
                    f"{COMFYUI_URL}/view",
                    params=video
                ) as response:

                    if response.status != 200:
                        raise RuntimeError(
                            "Could not download generated video"
                        )

                    content = await response.read()

                path = TEMP_DIR / (
                    f"{prompt_id}_{Path(video['filename']).name}"
                )

                path.write_bytes(content)

                return path

            if status.get("completed") is True:

                raise RuntimeError(
                    "Generation finished, but video was not found in node 92."
                )

        await asyncio.sleep(2)

    raise TimeoutError("Generation timeout")


# ============================================================
# GENERATION
# ============================================================

async def run_generation(message, user_session, prompt_text, user_id):

    chat_id = message.chat.id

    status_message = await message.answer(
        "Подготавливаю генерацию MiniMax H3..."
    )

    try:

        async with GENERATION_LOCK:

            timeout = aiohttp.ClientTimeout(
                total=None,
                sock_connect=30
            )

            async with aiohttp.ClientSession(timeout=timeout) as http:

                workflow = load_workflow()

                image_nodes = ["139", "137", "156", "157", "158", "159"]
                image_keys = [
                    "ref_images.ref_image_0", "ref_images.ref_image_1",
                    "ref_images.ref_image_2", "ref_images.ref_image_3",
                    "ref_images.ref_image_4", "ref_images.ref_image_5",
                ]
                for node_id, key in zip(image_nodes, image_keys):
                    workflow["136"]["inputs"].pop(key, None)

                for index, (photo_bytes, filename) in enumerate(user_session.photos):
                    uploaded = await comfy_upload_image(
                        http, photo_bytes,
                        filename or f"telegram_{user_id}_{int(time.time())}_{index + 1}.jpg"
                    )
                    workflow[image_nodes[index]]["inputs"]["image"] = uploaded
                    workflow["136"]["inputs"][image_keys[index]] = [image_nodes[index], 0]

                audio_nodes = ["153", "154", "155"]
                audio_keys = [
                    "ref_audios.ref_audio_0", "ref_audios.ref_audio_1",
                    "ref_audios.ref_audio_2",
                ]
                for node_id, key in zip(audio_nodes, audio_keys):
                    workflow["136"]["inputs"].pop(key, None)

                for index, (audio_bytes, filename) in enumerate(user_session.audios):
                    uploaded = await comfy_upload_audio(
                        http, audio_bytes, filename or f"telegram_audio_{index + 1}.mp3"
                    )
                    workflow[audio_nodes[index]]["inputs"]["audio"] = uploaded
                    workflow["136"]["inputs"][audio_keys[index]] = [audio_nodes[index], 0]

                # Текст промпта.

                workflow["138"]["inputs"]["value"] = prompt_text

                # Длительность видео: Float (Duration), node 132.

                workflow["132"]["inputs"]["value"] = (
                    user_session.duration
                )

                # Качество: Resolution Selector (Size), node 115.

                workflow["115"]["inputs"]["megapixels"] = (
                    user_session.megapixels
                )

                workflow["92"]["inputs"]["format"] = user_session.video_format
                workflow["92"]["inputs"]["format.codec"] = "auto"
                workflow["92"]["inputs"]["codec"] = "auto"

                # LoRA.

                add_lora_chain(
                    workflow,
                    user_session.selected_loras
                )

                # Случайный seed.

                workflow["129"]["inputs"]["noise_seed"] = (
                    int.from_bytes(os.urandom(8), "big")
                    % (2**63 - 1)
                )

                # Имя выходного файла.

                workflow["92"]["inputs"]["filename_prefix"] = (
                    f"telegram/{chat_id}_{int(time.time())}/MiniMax_H3"
                )

                selected_text = (
                    ", ".join(user_session.selected_loras)
                    if user_session.selected_loras
                    else "без LoRA"
                )

                await status_message.edit_text(
                    "Параметры генерации:\n"
                    f"Длительность: {user_session.duration} сек.\n"
                    f"Качество: {user_session.megapixels} MP\n"
                    f"Фото: {len(user_session.photos)} | Аудио: {len(user_session.audios)}\n"
                    f"Формат: {user_session.video_format.upper()}\n"
                    f"LoRA: {selected_text}\n\n"
                    "Отправляю задачу в ComfyUI..."
                )

                prompt_id = await submit_workflow(
                    http,
                    workflow,
                    str(user_id)
                )

                log.info(
                    "Prompt %s submitted for user %s",
                    prompt_id,
                    user_id
                )

                await status_message.edit_text(
                    "MiniMax H3 генерирует видео.\n"
                    f"Длительность: {user_session.duration} сек.\n"
                    f"Качество: {user_session.megapixels} MP\n"
                    f"Фото: {len(user_session.photos)} | Аудио: {len(user_session.audios)}\n"
                    f"Формат: {user_session.video_format.upper()}\n"
                    f"LoRA: {selected_text}\n\n"
                    "Ожидай завершения."
                )

                video_path = await wait_for_video(
                    http,
                    prompt_id
                )

        size_mb = video_path.stat().st_size / (1024 * 1024)

        if size_mb > 49:

            await message.answer(
                f"Видео готово, но размер {size_mb:.1f} МБ. "
                f"Файл сохранён: {video_path}"
            )

        else:

            await status_message.edit_text(
                "Готово. Отправляю видео..."
            )

            caption = (
                f"MiniMax H3 | {size_mb:.1f} МБ\\n"
                f"Длительность: {user_session.duration} сек.\\n"
                f"Качество: {user_session.megapixels} MP\\n"
                f"Фото: {len(user_session.photos)} | Аудио: {len(user_session.audios)}\\n"
                f"Формат: {user_session.video_format.upper()}"
            )

            if user_session.video_format == "webm":
                await message.answer_document(
                    document=FSInputFile(video_path),
                    caption=caption
                )
            else:
                await message.answer_video(
                    video=FSInputFile(video_path),
                    caption=caption,
                    supports_streaming=True
                )

            await status_message.delete()

        video_path.unlink(missing_ok=True)

    except Exception as exc:

        log.exception("Generation failed")

        await status_message.edit_text(
            f"Ошибка генерации:\n{str(exc)[:2500]}"
        )



async def run_generation_queue(message, current, user_id):
    total = len(current.jobs)
    await message.answer(f"Очередь сформирована: {total} видео. Начинаю последовательную генерацию.")

    for index, job in enumerate(current.jobs, start=1):
        await message.answer(f"Запускаю видео {index}/{total}.")
        await run_generation(message, job, job.prompt, user_id)

    sessions.pop(user_id, None)
    await message.answer(
        f"Очередь завершена. Обработано промптов: {total}. Для новой генерации отправь /start."
    )


async def start_prompt_setup(message, current):
    current.expected_photos = 0
    current.photos.clear()
    current.expected_audios = 0
    current.audios.clear()
    current.video_format = "auto"
    current.available_loras.clear()
    current.selected_loras.clear()
    current.duration = None
    current.megapixels = None
    current.stage = "choosing_photos"
    await message.answer(
        f"Промпт №{len(current.jobs) + 1}. Сколько фотографий-референсов использовать? (0–5)",
        reply_markup=count_keyboard("refs", 5, "фото")
    )


# ============================================================
# BOT
# ============================================================

async def main():

    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN missing in .env")

    if not WORKFLOW_PATH.exists():
        raise RuntimeError(
            f"Workflow not found: {WORKFLOW_PATH}"
        )

    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()

    # --------------------------------------------------------
    # START
    # --------------------------------------------------------

    @dp.message(CommandStart())
    async def start_handler(message: Message):

        current = UserSession()
        sessions[message.from_user.id] = current
        await start_prompt_setup(message, current)

    # --------------------------------------------------------
    # CANCEL
    # --------------------------------------------------------

    @dp.message(Command("cancel"))
    async def cancel_handler(message: Message):

        current = sessions.get(message.from_user.id)

        if current and current.stage == "generating":

            await message.answer(
                "Генерация уже запущена в ComfyUI. "
                "Сброс диалога не отменяет GPU-задачу."
            )

        else:

            sessions.pop(message.from_user.id, None)

            await message.answer(
                "Диалог сброшен. Отправь /start."
            )

    # --------------------------------------------------------
    # PHOTO COUNT
    # --------------------------------------------------------

    @dp.callback_query(F.data.startswith("refs:"))
    async def refs_callback(callback: CallbackQuery):
        user_id = callback.from_user.id
        count = int(callback.data.split(":")[1])
        if not 0 <= count <= 5:
            await callback.answer("Выбери от 0 до 5.", show_alert=True)
            return
        current = sessions.setdefault(user_id, UserSession())
        current.expected_photos = count
        current.photos.clear()
        await callback.answer()
        if count:
            current.stage = "waiting_photos"
            await callback.message.edit_text(f"Выбрано фото: {count}. Отправляй их по одному.")
        else:
            current.stage = "choosing_audios"
            await callback.message.edit_text(
                "Фото-референсы отключены. Сколько аудиореференсов использовать? (0–3)",
                reply_markup=count_keyboard("audios", 3, "аудио")
            )

    @dp.callback_query(F.data.startswith("audios:"))
    async def audios_callback(callback: CallbackQuery):
        current = sessions.get(callback.from_user.id)
        if not current:
            await callback.answer("Сессия не найдена.", show_alert=True)
            return
        count = int(callback.data.split(":")[1])
        if not 0 <= count <= 3:
            await callback.answer("Выбери от 0 до 3.", show_alert=True)
            return
        current.expected_audios = count
        current.audios.clear()
        await callback.answer()
        if count:
            current.stage = "waiting_audios"
            await callback.message.edit_text(
                f"Выбрано аудио: {count}. Отправляй аудиофайлы по одному (MP3, WAV, M4A, OGG, FLAC, AAC)."
            )
        else:
            await continue_after_references(callback.message, current)

    @dp.callback_query(F.data.startswith("format:"))
    async def format_callback(callback: CallbackQuery):
        current = sessions.get(callback.from_user.id)
        if not current or current.stage != "choosing_format":
            await callback.answer("Сессия выбора формата не найдена.", show_alert=True)
            return
        selected = callback.data.split(":", 1)[1]
        if selected not in {"auto", "mp4", "webm"}:
            await callback.answer("Неизвестный формат.", show_alert=True)
            return
        current.video_format = selected
        current.stage = "waiting_duration"
        await callback.answer()
        await callback.message.edit_text(
            f"Формат: {selected.upper()}.\n"
            "Теперь введи длительность видео в секундах. Например: 8 или 5.5"
        )

    @dp.callback_query(F.data.startswith("queue:"))
    async def queue_callback(callback: CallbackQuery):
        user_id = callback.from_user.id
        current = sessions.get(user_id)
        if not current or current.stage != "asking_more":
            await callback.answer("Сессия настройки не найдена.", show_alert=True)
            return

        action = callback.data.split(":", 1)[1]
        await callback.answer()

        if action == "yes":
            await callback.message.edit_text("Добавляем следующий промпт.")
            await start_prompt_setup(callback.message, current)
            return

        if action == "no":
            if not current.jobs:
                await callback.message.edit_text("Очередь пуста. Отправь /start.")
                sessions.pop(user_id, None)
                return
            current.stage = "generating"
            await callback.message.edit_text("Настройка завершена. Запускаю очередь генераций.")
            await run_generation_queue(callback.message, current, user_id)
            return

        await callback.answer("Неизвестное действие.", show_alert=True)

    # --------------------------------------------------------
    # LORA CALLBACKS
    # --------------------------------------------------------

    @dp.callback_query(F.data.startswith("lora:"))
    async def lora_callback(callback: CallbackQuery):

        current = sessions.get(callback.from_user.id)

        if not current or current.stage != "choosing_loras":

            await callback.answer(
                "Сессия выбора LoRA не найдена.",
                show_alert=True
            )

            return

        parts = callback.data.split(":")
        action = parts[1]

        if action == "noop":

            await callback.answer()
            return

        if action == "t":

            index = int(parts[2])
            page = int(parts[3])

            name = current.available_loras[index]

            if name in current.selected_loras:
                current.selected_loras.remove(name)
            else:
                current.selected_loras.append(name)

            await callback.answer()

            await callback.message.edit_reply_markup(
                reply_markup=lora_keyboard(current, page)
            )

            return

        if action == "p":

            page = int(parts[2])

            await callback.answer()

            await callback.message.edit_reply_markup(
                reply_markup=lora_keyboard(current, page)
            )

            return

        if action == "none":

            current.selected_loras.clear()
            current.stage = "choosing_format"

            await callback.answer()

            await callback.message.edit_text(
                "Генерация без LoRA.\nВыбери формат выходного видео:",
                reply_markup=format_keyboard()
            )

            return

        if action == "done":

            current.stage = "choosing_format"

            await callback.answer()

            if current.selected_loras:

                listing = "\n".join(
                    f"• {name}"
                    for name in current.selected_loras
                )

                await callback.message.edit_text(
                    f"Выбрано LoRA: {len(current.selected_loras)}\n"
                    f"{listing}\n\nВыбери формат выходного видео:",
                    reply_markup=format_keyboard()
                )

            else:

                await callback.message.edit_text(
                    "LoRA не выбраны.\nВыбери формат выходного видео:",
                    reply_markup=format_keyboard()
                )

    # --------------------------------------------------------
    # PHOTOS
    # --------------------------------------------------------

    async def continue_after_references(message, current):
        current.stage = "choosing_loras"
        await message.answer("Референсы получены. Загружаю список LoRA...")
        try:
            async with aiohttp.ClientSession() as http:
                current.available_loras = await get_available_loras(http)
            current.selected_loras = []
            if not current.available_loras:
                current.stage = "choosing_format"
                await message.answer("LoRA не найдены. Выбери формат видео:", reply_markup=format_keyboard())
                return
            await message.answer(
                f"Найдено LoRA: {len(current.available_loras)}. Выбери нужные:",
                reply_markup=lora_keyboard(current)
            )
        except Exception as exc:
            log.exception("LoRA list loading failed")
            current.stage = "choosing_format"
            await message.answer(
                "Не удалось загрузить список LoRA; продолжаем без них.\n"
                f"{str(exc)[:1000]}\nВыбери формат видео:",
                reply_markup=format_keyboard()
            )

    async def accept_photo(message: Message, file_id: str, filename: str):
        current = sessions.get(message.from_user.id)
        if not current or current.stage != "waiting_photos":
            await message.answer("Сейчас бот не ожидает фотографии. Начни с /start.")
            return
        if len(current.photos) >= current.expected_photos:
            await message.answer("Все фотографии уже получены.")
            return
        file = await bot.get_file(file_id)
        downloaded = await bot.download_file(file.file_path)
        current.photos.append((downloaded.read(), filename))
        got, total = len(current.photos), current.expected_photos
        if got < total:
            await message.answer(f"Фото получено: {got}/{total}.")
            return
        await message.answer(f"Все фото получены ({got}/{total}).")
        current.stage = "choosing_audios"
        await message.answer(
            "Сколько аудиореференсов использовать? (0–3)",
            reply_markup=count_keyboard("audios", 3, "аудио")
        )

    async def accept_audio(message: Message, file_id: str, filename: str):
        current = sessions.get(message.from_user.id)
        if not current or current.stage != "waiting_audios":
            await message.answer("Сейчас бот не ожидает аудио. Начни с /start.")
            return
        if len(current.audios) >= current.expected_audios:
            await message.answer("Все аудиореференсы уже получены.")
            return
        file = await bot.get_file(file_id)
        downloaded = await bot.download_file(file.file_path)
        current.audios.append((downloaded.read(), filename))
        got, total = len(current.audios), current.expected_audios
        if got < total:
            await message.answer(f"Аудио получено: {got}/{total}.")
            return
        await message.answer(f"Все аудиореференсы получены ({got}/{total}).")
        await continue_after_references(message, current)

    @dp.message(F.photo)
    async def photo_handler(message: Message):
        photo = message.photo[-1]
        await accept_photo(message, photo.file_id, f"telegram_{photo.file_unique_id}.jpg")

    @dp.message(F.audio)
    async def audio_handler(message: Message):
        audio = message.audio
        await accept_audio(message, audio.file_id, audio.file_name or f"telegram_{audio.file_unique_id}.mp3")

    @dp.message(F.voice)
    async def voice_handler(message: Message):
        voice = message.voice
        await accept_audio(message, voice.file_id, f"telegram_voice_{voice.file_unique_id}.ogg")

    @dp.message(F.document)
    async def document_handler(message: Message):
        document = message.document
        mime = (document.mime_type or "").lower()
        filename = document.file_name or f"telegram_{document.file_unique_id}"
        suffix = Path(filename).suffix.lower()
        if mime.startswith("image/") or suffix in {".jpg", ".jpeg", ".png", ".webp"}:
            await accept_photo(message, document.file_id, filename)
        elif mime.startswith("audio/") or suffix in {".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac"}:
            await accept_audio(message, document.file_id, filename)
        else:
            await message.answer("Поддерживаются изображения и аудио MP3, WAV, M4A, OGG, FLAC, AAC.")

    # --------------------------------------------------------
    # TEXT / SETTINGS / PROMPT
    # --------------------------------------------------------

    @dp.message(F.text)
    async def text_handler(message: Message):

        current = sessions.get(message.from_user.id)

        if not current:

            await message.answer(
                "Отправь /start."
            )

            return

        text = (message.text or "").strip()

        if current.stage == "waiting_photos":
            await message.answer(f"Ожидаю фото: {len(current.photos)}/{current.expected_photos}.")
            return

        if current.stage == "waiting_audios":
            await message.answer(f"Ожидаю аудио: {len(current.audios)}/{current.expected_audios}.")
            return

        if current.stage == "choosing_audios":
            await message.answer("Выбери количество аудиореференсов кнопками.")
            return

        if current.stage == "asking_more":
            await message.answer("Используй кнопки «Да, добавить» или «Нет, запускать».")
            return

        if current.stage == "choosing_format":
            await message.answer("Выбери формат видео кнопками.")
            return

        if current.stage == "choosing_loras":

            await message.answer(
                "Сначала выбери LoRA кнопками и нажми «Готово»."
            )

            return

        if current.stage == "waiting_duration":

            duration = parse_duration(text)

            if duration is None:

                await message.answer(
                    "Некорректная длительность.\n"
                    "Введи положительное число секунд.\n"
                    "Например: 8 или 5.5"
                )

                return

            current.duration = duration
            current.stage = "waiting_quality"

            await message.answer(
                f"Длительность установлена: {duration} сек.\n\n"
                "Теперь введи качество (megapixels).\n\n"
                "Разрешены только:\n"
                "`0.2`, `0.3`, `0.4`, `0.5`, "
                "`0.6`, `0.7`, `0.8`, `0.9`",
                parse_mode="Markdown"
            )

            return

        if current.stage == "waiting_quality":

            megapixels = parse_megapixels(text)

            if megapixels is None:

                await message.answer(
                    "Недопустимое значение качества.\n\n"
                    "Можно вводить только одно из этих значений:\n"
                    "0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9\n\n"
                    "Например, 0.21 или 0.74 не подходят."
                )

                return

            current.megapixels = megapixels
            current.stage = "waiting_prompt"

            await message.answer(
                f"Качество установлено: {megapixels} MP.\n\n"
                "Теперь отправь текст промпта."
            )

            return

        if current.stage == "generating":

            await message.answer(
                "Генерация уже выполняется."
            )

            return

        if current.stage == "waiting_prompt":

            prompt = text

            if not prompt:

                await message.answer("Промпт пустой.")
                return

            if len(prompt) > 20000:

                await message.answer(
                    "Максимальная длина промпта — 20 000 символов."
                )

                return

            current.jobs.append(
                GenerationJob(
                    photos=list(current.photos),
                    audios=list(current.audios),
                    video_format=current.video_format,
                    selected_loras=list(current.selected_loras),
                    duration=current.duration,
                    megapixels=current.megapixels,
                    prompt=prompt,
                )
            )
            current.stage = "asking_more"
            await message.answer(
                f"Промпт №{len(current.jobs)} сохранён. "
                "Хотите добавить ещё один промпт?",
                reply_markup=add_prompt_keyboard()
            )

            return

        await message.answer(
            "Отправь /start, чтобы начать."
        )

    log.info(
        "Starting bot. ComfyUI: %s",
        COMFYUI_URL
    )

    await dp.start_polling(bot)


if __name__ == "__main__":

    asyncio.run(main())

