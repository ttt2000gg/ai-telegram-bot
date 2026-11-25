from common import *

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
