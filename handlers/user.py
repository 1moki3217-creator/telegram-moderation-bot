"""
handlers/user.py
-----------------
Обработка входящих сообщений от обычных пользователей в личных сообщениях боту.

Поддерживаемые типы контента: текст, фото, видео, документ, голосовые,
видео-кружки (video_note), аудио, GIF/анимации, альбомы (media group).

Логика:
1. /start — приветствие с объяснением правил.
2. Любое другое сообщение:
   а) если это часть альбома — буферизуем через MediaGroupCollector;
   б) иначе — обрабатываем как одиночное сообщение.
3. Для каждого сообщения/альбома:
   - извлекаем текст (text/caption) для модерации;
   - прогоняем через moderate_post();
   - при необходимости и включённом флаге — проверяем изображение через Vision API;
   - если всё ок — кладём в очередь (database.add_post) и отвечаем пользователю;
   - если нарушение — отклоняем и объясняем причину.
"""

import logging

from aiogram import Router, F, Bot
from aiogram.filters import Command, CommandStart
from aiogram.types import Message

from database import Database
from utils.moderation import moderate_post, moderate_image_bytes
from utils.media_group import MediaGroupCollector

logger = logging.getLogger("bot.handlers.user")

router = Router(name="user")

# Единственный на весь процесс сборщик альбомов (сохраняет состояние между хендлерами)
media_group_collector = MediaGroupCollector()

# Типы контента, которые бот умеет принимать и публиковать
SUPPORTED_CONTENT_TYPES = {
    "text",
    "photo",
    "video",
    "document",
    "voice",
    "video_note",
    "audio",
    "animation",
}


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await message.answer(
        "👋 Привет! Пришли мне текст, фото, видео, документ, голосовое или альбом — "
        "после проверки пост автоматически опубликуется в канале.\n\n"
        "⚠️ Не публикуются: 18+ контент, насилие/жестокость, реклама сторонних "
        "каналов/ботов/услуг, политика/экстремизм, спам и капс, чрезмерный мат.\n\n"
        "Обычно публикация занимает несколько минут, максимум — до 30 минут."
    )


async def _reject(message: Message, db: Database, content_type: str, reason: str, text_preview: str | None) -> None:
    """Общая логика отклонения поста: сохраняем в БД для статистики + объясняем пользователю."""
    user = message.from_user
    await db.reject_post_immediately(user.id, message.chat.id, content_type, reason, text_preview)
    await db.increment_user_counter(user.id, "total_rejected")
    await message.reply(
        f"❌ Пост не может быть опубликован.\n\nПричина: {reason}\n\n"
        f"Если считаете, что это ошибка — отредактируйте сообщение и отправьте снова."
    )
    logger.info("Пост от user_id=%s отклонён: %s", user.id, reason)


async def _accept(
    message: Message,
    db: Database,
    content_type: str,
    text_preview: str | None,
    message_id: int | None = None,
    media_group_ids: list[int] | None = None,
) -> None:
    """Общая логика приёма поста: кладём в очередь + подтверждаем пользователю."""
    user = message.from_user
    post_id = await db.add_post(
        user_id=user.id,
        chat_id=message.chat.id,
        content_type=content_type,
        message_id=message_id,
        media_group_ids=media_group_ids,
        text_preview=text_preview,
    )
    await db.increment_user_counter(user.id, "total_sent")
    await message.reply(
        "✅ Пост принят и добавлен в очередь на публикацию.\n"
        "Обычно это занимает несколько минут (максимум — до 30 минут)."
    )
    logger.info("Пост #%s от user_id=%s принят в очередь (%s)", post_id, user.id, content_type)


async def _maybe_check_image(bot: Bot, message: Message) -> tuple[bool, str | None]:
    """
    Если сообщение содержит фото — опционально скачивает его и прогоняет через
    moderate_image_bytes (заглушку/внешний API). Возвращает (allowed, reason).
    Для видео/документов скачивание полного файла может быть дорогим, поэтому
    по умолчанию проверяем только фото; при необходимости легко расширить.
    """
    if message.content_type != "photo":
        return True, None

    try:
        photo = message.photo[-1]  # берём самое большое разрешение
        file = await bot.get_file(photo.file_id)
        file_bytes_io = await bot.download_file(file.file_path)
        result = await moderate_image_bytes(file_bytes_io.read())
        return result.allowed, result.reason
    except Exception:
        # Если проверка изображения не удалась технически — не блокируем публикацию из-за этого,
        # но логируем для последующего разбора.
        logger.exception("Не удалось проверить изображение через image-moderation API")
        return True, None


@router.message(F.media_group_id.is_not(None), F.chat.type == "private")
async def handle_album_part(message: Message, bot: Bot, db: Database) -> None:
    """Каждая часть альбома сначала попадает сюда и буферизуется."""
    if await db.is_banned(message.from_user.id):
        return  # забаненным просто молчим / можно ответить один раз, опустим для простоты

    async def on_flush(messages: list[Message]) -> None:
        first = messages[0]
        # Caption у альбома обычно прикреплён только к первому сообщению группы
        text_preview = next((m.caption for m in messages if m.caption), None)

        moderation = moderate_post(text_preview, "album")
        if not moderation.allowed:
            await _reject(first, db, "album", moderation.reason, text_preview)
            return

        media_group_ids = [m.message_id for m in messages]
        await _accept(first, db, "album", text_preview, media_group_ids=media_group_ids)

    await media_group_collector.add_message(message, on_flush)


@router.message(F.chat.type == "private", F.content_type.in_(SUPPORTED_CONTENT_TYPES))
async def handle_single_message(message: Message, bot: Bot, db: Database) -> None:
    """Обработка одиночных (не альбомных) сообщений с поддерживаемым типом контента."""
    if await db.is_banned(message.from_user.id):
        await message.answer("🚫 Вам ограничен доступ к публикации постов.")
        return

    text_preview = message.text or message.caption

    # 1. Текстовая модерация (работает и для caption у медиа)
    moderation = moderate_post(text_preview, message.content_type)
    if not moderation.allowed:
        await _reject(message, db, message.content_type, moderation.reason, text_preview)
        return

    # 2. Модерация изображения (если применимо и включена в конфиге)
    image_ok, image_reason = await _maybe_check_image(bot, message)
    if not image_ok:
        await _reject(message, db, message.content_type, image_reason or "Недопустимое изображение.", text_preview)
        return

    # 3. Всё чисто — кладём в очередь
    await _accept(message, db, message.content_type, text_preview, message_id=message.message_id)


@router.message(F.chat.type == "private")
async def handle_unsupported(message: Message) -> None:
    """Fallback для типов контента, которые бот не публикует (стикеры, локации, контакты и т.д.)."""
    await message.reply(
        "⚠️ Этот тип контента не поддерживается ботом для публикации. "
        "Пожалуйста, пришлите текст, фото, видео, документ, голосовое сообщение или альбом."
    )
