import asyncio
import logging

from common import bot, dp, init_db

# Импортируем модули, чтобы зарегистрировать обработчики в Dispatcher.
from handlers import main_menu
from handlers import voice
from handlers import photo
from handlers import video
from handlers import assets
from handlers import profile


async def main():
    logging.basicConfig(level=logging.INFO)
    await init_db()
    await bot.delete_webhook(drop_pending_updates=True)
    print("Бот работает!")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
