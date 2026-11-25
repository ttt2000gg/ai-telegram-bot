from common import *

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
