"""
utils/media_group.py
---------------------
Telegram присылает альбомы (media group) как несколько ОТДЕЛЬНЫХ сообщений
с одним общим `media_group_id`, приходящих друг за другом почти мгновенно.
aiogram не группирует их "из коробки" — это нужно делать вручную.

MediaGroupCollector буферизует сообщения с одинаковым media_group_id и,
если в течение MEDIA_GROUP_COLLECT_TIMEOUT_SEC не пришло новых сообщений
этой группы, вызывает переданный callback со списком всех собранных сообщений.
"""

import asyncio
import logging
from typing import Awaitable, Callable

from aiogram.types import Message

from config import MEDIA_GROUP_COLLECT_TIMEOUT_SEC

logger = logging.getLogger("bot.media_group")

FlushCallback = Callable[[list[Message]], Awaitable[None]]


class MediaGroupCollector:
    def __init__(self):
        self._buffers: dict[str, list[Message]] = {}
        self._timers: dict[str, asyncio.Task] = {}

    async def add_message(self, message: Message, on_flush: FlushCallback) -> None:
        group_id = message.media_group_id
        assert group_id is not None, "add_message вызван для сообщения без media_group_id"

        self._buffers.setdefault(group_id, []).append(message)

        # Если уже был запущен таймер ожидания для этой группы — отменяем его и запускаем заново,
        # т.к. только что пришло ещё одно сообщение группы.
        if group_id in self._timers:
            self._timers[group_id].cancel()

        self._timers[group_id] = asyncio.create_task(self._flush_after_timeout(group_id, on_flush))

    async def _flush_after_timeout(self, group_id: str, on_flush: FlushCallback) -> None:
        try:
            await asyncio.sleep(MEDIA_GROUP_COLLECT_TIMEOUT_SEC)
        except asyncio.CancelledError:
            return  # таймер был перезапущен — ничего не делаем

        messages = self._buffers.pop(group_id, [])
        self._timers.pop(group_id, None)

        if messages:
            # Сортируем по message_id, чтобы сохранить исходный порядок медиа в альбоме
            messages.sort(key=lambda m: m.message_id)
            logger.info("Альбом %s собран: %d сообщений", group_id, len(messages))
            await on_flush(messages)
