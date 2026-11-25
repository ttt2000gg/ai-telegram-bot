from common import *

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
