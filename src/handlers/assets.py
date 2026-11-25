from common import *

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

    await safe_edit_text(callback, f"Напиши промпт для генерации персонажа rhenj🎨 (Стоимость: {price} монет)")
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
