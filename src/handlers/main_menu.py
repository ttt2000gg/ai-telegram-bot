from common import *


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
