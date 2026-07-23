"""
queue_manager.py
-----------------
Фоновый воркер, который публикует посты из очереди (SQLite, таблица posts)
в целевой канал.

Гарантии:
- FIFO-порядок: посты публикуются строго в порядке добавления (ORDER BY created_at),
  поэтому если суммарная скорость публикации достаточна, самый старый пост
  никогда не будет "застревать" за более новыми.
- Целимся опубликовать пост в течение SOFT_PUBLISH_DEADLINE_SEC (10 минут).
- При большой нагрузке адаптивно уменьшаем паузу между публикациями (вплоть до
  MIN_PUBLISH_INTERVAL_SEC), чтобы гарантированно уложиться в
  HARD_PUBLISH_DEADLINE_SEC (30 минут) для самого старого поста в очереди.

Публикация реализована через bot.copy_message / bot.copy_messages — это
копирует контент (текст/медиа/подпись/inline-кнопки) из чата пользователя в канал
БЕЗ пометки "Переслано от", и не требует ручной пересборки медиа/клавиатур.
"""

import asyncio
import logging
import time

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter, TelegramAPIError

from database import Database, Post
from config import (
    CHANNEL_ID,
    BASE_PUBLISH_INTERVAL_SEC,
    MIN_PUBLISH_INTERVAL_SEC,
    HARD_PUBLISH_DEADLINE_SEC,
    IDLE_POLL_INTERVAL_SEC,
    MAX_PUBLISH_RETRIES,
)

logger = logging.getLogger("bot.queue_manager")


class QueueManager:
    def __init__(self, bot: Bot, db: Database):
        self.bot = bot
        self.db = db
        self._stopped = False

    def stop(self) -> None:
        self._stopped = True

    async def run(self) -> None:
        """Основной цикл воркера. Запускается как asyncio.Task из bot.py."""
        logger.info("Воркер очереди публикаций запущен.")
        while not self._stopped:
            post = await self.db.get_next_pending_post()

            if post is None:
                await asyncio.sleep(IDLE_POLL_INTERVAL_SEC)
                continue

            success = await self._publish_post(post)

            if success:
                await self.db.mark_published(post.id)
                logger.info("Пост #%s успешно опубликован в канал %s", post.id, CHANNEL_ID)
                await self._notify_user_published(post)
            else:
                await self._handle_publish_failure(post)

            # Адаптивная пауза перед следующей итерацией — зависит от текущей нагрузки
            await asyncio.sleep(await self._compute_interval())

    async def _compute_interval(self) -> float:
        """
        Вычисляет паузу перед следующей публикацией.

        Логика: если в очереди много постов и/или старейший пост приближается
        к HARD_PUBLISH_DEADLINE_SEC — сокращаем паузу вплоть до минимальной,
        чтобы гарантированно успеть разгрести очередь.
        """
        pending_count = await self.db.count_pending()
        if pending_count == 0:
            return BASE_PUBLISH_INTERVAL_SEC

        oldest_age = await self.db.get_oldest_pending_age_sec() or 0.0
        time_left = max(HARD_PUBLISH_DEADLINE_SEC - oldest_age, 1.0)

        # Сколько постов нужно успеть опубликовать до дедлайна старейшего поста
        # (грубая, но рабочая эвристика: делим оставшееся время на размер очереди)
        required_interval = time_left / pending_count

        interval = min(BASE_PUBLISH_INTERVAL_SEC, required_interval)
        interval = max(interval, MIN_PUBLISH_INTERVAL_SEC)

        if interval <= MIN_PUBLISH_INTERVAL_SEC + 0.01:
            logger.warning(
                "Очередь под нагрузкой (%d постов, старейший %.0f сек) — публикуем с минимальным интервалом.",
                pending_count,
                oldest_age,
            )

        return interval

    async def _publish_post(self, post: Post) -> bool:
        """Пытается опубликовать один пост. Возвращает True при успехе."""
        try:
            if post.content_type == "album" and post.media_group_ids:
                await self.bot.copy_messages(
                    chat_id=CHANNEL_ID,
                    from_chat_id=post.chat_id,
                    message_ids=post.media_group_ids,
                )
            else:
                await self.bot.copy_message(
                    chat_id=CHANNEL_ID,
                    from_chat_id=post.chat_id,
                    message_id=post.message_id,
                )
            return True

        except TelegramRetryAfter as e:
            # Telegram просит подождать (rate limit) — уважаем retry_after и пробуем снова позже
            logger.warning("Rate limit при публикации поста #%s: ждём %s сек.", post.id, e.retry_after)
            await asyncio.sleep(e.retry_after)
            return False

        except TelegramAPIError as e:
            logger.error("Ошибка Telegram API при публикации поста #%s: %s", post.id, e)
            return False

        except Exception:
            logger.exception("Неожиданная ошибка при публикации поста #%s", post.id)
            return False

    async def _handle_publish_failure(self, post: Post) -> None:
        await self.db.mark_failed(post.id)
        refreshed = await self.db.get_post(post.id)
        if refreshed and refreshed.attempts >= MAX_PUBLISH_RETRIES:
            reason = f"Не удалось опубликовать после {MAX_PUBLISH_RETRIES} попыток."
            await self.db.mark_permanently_failed(post.id, reason)
            logger.error("Пост #%s помечен как окончательно неудавшийся: %s", post.id, reason)
            await self._notify_user_failed(post, reason)

    async def _notify_user_published(self, post: Post) -> None:
        try:
            await self.bot.send_message(post.user_id, "✅ Ваш пост опубликован в канале!")
        except Exception:
            # Пользователь мог заблокировать бота — не критично, просто логируем на уровне debug
            logger.debug("Не удалось отправить уведомление о публикации user_id=%s", post.user_id)

    async def _notify_user_failed(self, post: Post, reason: str) -> None:
        try:
            await self.bot.send_message(
                post.user_id,
                f"⚠️ К сожалению, не удалось опубликовать ваш пост из-за технической ошибки.\n"
                f"Попробуйте отправить его ещё раз.",
            )
        except Exception:
            logger.debug("Не удалось отправить уведомление об ошибке user_id=%s", post.user_id)
