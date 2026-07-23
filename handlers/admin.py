"""
handlers/admin.py
------------------
Простая админ-панель на основе команд, доступных только пользователям
из списка config.ADMIN_IDS.

Команды:
  /admin              — список доступных команд
  /stats              — статистика (сколько в очереди / опубликовано / отклонено)
  /queue [страница]   — список постов, ожидающих публикации
  /ban <user_id>      — забанить пользователя (перестанет иметь возможность постить)
  /unban <user_id>    — разбанить пользователя
  /delete <post_id>   — удалить конкретный пост из очереди, не публикуя
"""

import logging
import time
from datetime import timedelta

from aiogram import Router, F
from aiogram.filters import Command
from aiogram.types import Message

from database import Database
from config import ADMIN_IDS

logger = logging.getLogger("bot.handlers.admin")

router = Router(name="admin")

# Простой фильтр: обрабатываем команды в этом роутере только если отправитель — админ
router.message.filter(F.from_user.id.in_(ADMIN_IDS))


@router.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    await message.answer(
        "🛠 <b>Админ-панель</b>\n\n"
        "/stats — статистика бота\n"
        "/queue [страница] — посты в очереди на публикацию\n"
        "/ban &lt;user_id&gt; — забанить пользователя\n"
        "/unban &lt;user_id&gt; — разбанить пользователя\n"
        "/delete &lt;post_id&gt; — удалить пост из очереди без публикации",
        parse_mode="HTML",
    )


@router.message(Command("stats"))
async def cmd_stats(message: Message, db: Database) -> None:
    stats = await db.get_stats()
    oldest_age = await db.get_oldest_pending_age_sec()
    oldest_str = str(timedelta(seconds=int(oldest_age))) if oldest_age is not None else "—"

    await message.answer(
        "📊 <b>Статистика</b>\n\n"
        f"Всего постов: {stats['total']}\n"
        f"⏳ В очереди: {stats['pending']}\n"
        f"✅ Опубликовано: {stats['published']}\n"
        f"❌ Отклонено модерацией: {stats['rejected']}\n"
        f"⚠️ Не удалось опубликовать: {stats['failed']}\n"
        f"👥 Всего пользователей: {stats['total_users']}\n\n"
        f"Возраст старейшего поста в очереди: {oldest_str}",
        parse_mode="HTML",
    )


@router.message(Command("queue"))
async def cmd_queue(message: Message, db: Database) -> None:
    parts = message.text.split()
    page = 1
    if len(parts) > 1 and parts[1].isdigit():
        page = int(parts[1])

    page_size = 10
    posts = await db.get_pending_posts_page(limit=page_size, offset=(page - 1) * page_size)

    if not posts:
        await message.answer(f"Очередь пуста (страница {page}).")
        return

    lines = [f"📋 <b>Очередь (страница {page})</b>\n"]
    now = time.time()
    for post in posts:
        age = timedelta(seconds=int(now - post.created_at))
        preview = (post.text_preview or "").strip().replace("\n", " ")
        preview = (preview[:40] + "…") if len(preview) > 40 else preview
        lines.append(
            f"#{post.id} | {post.content_type} | user_id={post.user_id} | в очереди {age}"
            + (f' | "{preview}"' if preview else "")
        )

    await message.answer("\n".join(lines), parse_mode="HTML")


@router.message(Command("ban"))
async def cmd_ban(message: Message, db: Database) -> None:
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Использование: /ban <user_id>")
        return

    target_id = int(parts[1])
    await db.set_banned(target_id, True)
    await message.answer(f"🚫 Пользователь {target_id} забанен.")
    logger.info("Админ %s забанил пользователя %s", message.from_user.id, target_id)


@router.message(Command("unban"))
async def cmd_unban(message: Message, db: Database) -> None:
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Использование: /unban <user_id>")
        return

    target_id = int(parts[1])
    await db.set_banned(target_id, False)
    await message.answer(f"✅ Пользователь {target_id} разбанен.")
    logger.info("Админ %s разбанил пользователя %s", message.from_user.id, target_id)


@router.message(Command("delete"))
async def cmd_delete(message: Message, db: Database) -> None:
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Использование: /delete <post_id>")
        return

    post_id = int(parts[1])
    post = await db.get_post(post_id)
    if not post:
        await message.answer(f"Пост #{post_id} не найден.")
        return

    await db.delete_post(post_id)
    await message.answer(f"🗑 Пост #{post_id} удалён из очереди.")
    logger.info("Админ %s удалил пост #%s", message.from_user.id, post_id)
