"""
utils/antiflood.py
-------------------
Middleware для защиты от флуда: ограничивает частоту сообщений от одного
пользователя. Проверка двухуровневая:
  1. Минимальный интервал между двумя последовательными сообщениями.
  2. Максимальное число сообщений в скользящем окне времени.

Данные о времени сообщений хранятся в БД (таблица flood_log), поэтому
ограничение переживает перезапуск бота.
"""

import logging
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import Message

from database import Database
from config import FLOOD_MIN_INTERVAL_SEC, FLOOD_MAX_MESSAGES, FLOOD_WINDOW_SEC

logger = logging.getLogger("bot.antiflood")


class AntiFloodMiddleware(BaseMiddleware):
    def __init__(self, db: Database):
        self.db = db
        super().__init__()

    async def __call__(
        self,
        handler: Callable[[Message, dict[str, Any]], Awaitable[Any]],
        event: Message,
        data: dict[str, Any],
    ) -> Any:
        user = event.from_user
        if user is None:
            return await handler(event, data)

        # Не ограничиваем администраторов — им нужно управлять ботом без задержек.
        admin_ids = data.get("admin_ids", set())
        if user.id in admin_ids:
            return await handler(event, data)

        last_ts = await self.db.get_last_message_time(user.id)
        import time

        now = time.time()

        if last_ts is not None and (now - last_ts) < FLOOD_MIN_INTERVAL_SEC:
            logger.info("Флуд-защита: слишком частые сообщения от user_id=%s", user.id)
            await event.answer(
                "⏳ Пожалуйста, не отправляйте сообщения так часто. Подождите пару секунд."
            )
            return

        recent_count = await self.db.get_recent_message_count(user.id, FLOOD_WINDOW_SEC)
        if recent_count >= FLOOD_MAX_MESSAGES:
            logger.info("Флуд-защита: превышен лимит сообщений в окне для user_id=%s", user.id)
            await event.answer(
                f"🚫 Вы отправили слишком много сообщений за последнюю минуту "
                f"(лимит {FLOOD_MAX_MESSAGES}). Подождите немного и попробуйте снова."
            )
            return

        await self.db.log_message_time(user.id)
        return await handler(event, data)
