from common import *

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
