"""
bot.py
------
Точка входа в приложение. Здесь:
  1. Настраивается логирование.
  2. Создаются Bot и Dispatcher (aiogram 3.x).
  3. Инициализируется база данных.
  4. Подключаются роутеры (handlers/user.py, handlers/admin.py) и middleware антифлуда.
  5. Запускается фоновый воркер очереди публикаций (queue_manager.py).
  6. Стартует polling.

Запуск: python bot.py
(предварительно скопируйте .env.example в .env и заполните значения)
"""

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from config import BOT_TOKEN, ADMIN_IDS, CHANNEL_ID
from database import Database
from queue_manager import QueueManager
from utils.logger import setup_logging
from utils.antiflood import AntiFloodMiddleware

from handlers import user as user_handlers
from handlers import admin as admin_handlers

logger = logging.getLogger("bot.main")


async def main() -> None:
    setup_logging()

    if BOT_TOKEN == "PUT_YOUR_BOT_TOKEN_HERE":
        logger.error("BOT_TOKEN не задан! Заполните .env перед запуском (см. .env.example).")
        return

    # ---- Инициализация бота и диспетчера ----
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()

    # ---- База данных ----
    db = Database()
    await db.connect()

    # ---- Middleware ----
    # Антифлуд применяется только к сообщениям (не к callback-запросам и т.п.)
    dp.message.middleware(AntiFloodMiddleware(db))

    # ---- Роутеры ----
    # Порядок важен: сначала админский роутер (более специфичные команды),
    # затем пользовательский (общий обработчик сообщений).
    dp.include_router(admin_handlers.router)
    dp.include_router(user_handlers.router)

    # ---- Middleware для регистрации пользователей (простая функция-мидлварь) ----
    @dp.message.outer_middleware()
    async def register_user_middleware(handler, event, data):
        if event.from_user:
            await db.ensure_user(event.from_user.id, event.from_user.username)
        return await handler(event, data)

    # ---- Фоновый воркер публикации ----
    queue_manager = QueueManager(bot, db)
    worker_task = asyncio.create_task(queue_manager.run())

    logger.info("Бот запущен. Целевой канал: %s. Админы: %s", CHANNEL_ID, ADMIN_IDS)

    try:
        # Удаляем возможный старый webhook (на случай, если бот раньше работал через webhook)
        await bot.delete_webhook(drop_pending_updates=False)

        # db и admin_ids передаются как workflow_data — aiogram автоматически
        # прокинет их как аргументы в обработчики, где объявлен параметр с таким именем
        # (см. `db: Database` в handlers/user.py и handlers/admin.py).
        await dp.start_polling(bot, db=db, admin_ids=set(ADMIN_IDS))
    finally:
        queue_manager.stop()
        worker_task.cancel()
        try:
            await worker_task
        except asyncio.CancelledError:
            pass
        await db.close()
        await bot.session.close()
        logger.info("Бот остановлен.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Остановка по Ctrl+C")
