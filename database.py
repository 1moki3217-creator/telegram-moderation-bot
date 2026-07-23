"""
database.py
-----------
Асинхронный слой работы с SQLite (через aiosqlite).

Хранит:
- posts       — очередь постов (pending / published / rejected / failed)
- users       — информация о пользователях (для антифлуда, бана, статистики)
- flood_log   — временные метки сообщений для антифлуд-проверки

Почему SQLite, а не Redis:
Для задачи (очередь FIFO + гарантия публикации в течение 30 минут при разумной
нагрузке в одном канале) SQLite полностью достаточно и не требует поднятия
отдельного сервиса. Redis имел бы смысл при очень высокой нагрузке (десятки
сообщений в секунду) или при горизонтальном масштабировании на несколько
процессов/серверов — тут это не требуется.
"""

import json
import time
import logging
from dataclasses import dataclass
from typing import Any, Optional

import aiosqlite

from config import DB_PATH

logger = logging.getLogger("bot.database")


# ============================== СХЕМА БД ==============================

SCHEMA = """
CREATE TABLE IF NOT EXISTS posts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL,
    chat_id         INTEGER NOT NULL,       -- чат, откуда копируем сообщение (обычно = user_id)
    message_id      INTEGER,                -- id одиночного сообщения (если не альбом)
    media_group_ids TEXT,                   -- JSON-список message_id, если это альбом
    content_type    TEXT NOT NULL,          -- text/photo/video/document/voice/animation/album/...
    text_preview    TEXT,                   -- текст/caption для модерации и админ-панели
    status          TEXT NOT NULL DEFAULT 'pending',  -- pending/published/rejected/failed
    reject_reason   TEXT,
    created_at      REAL NOT NULL,
    published_at    REAL,
    attempts        INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_posts_status_created ON posts(status, created_at);

CREATE TABLE IF NOT EXISTS users (
    user_id         INTEGER PRIMARY KEY,
    username        TEXT,
    first_seen      REAL NOT NULL,
    is_banned       INTEGER NOT NULL DEFAULT 0,
    total_sent      INTEGER NOT NULL DEFAULT 0,
    total_rejected  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS flood_log (
    user_id         INTEGER NOT NULL,
    ts              REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_flood_user_ts ON flood_log(user_id, ts);
"""


@dataclass
class Post:
    """Удобное представление строки таблицы posts."""
    id: int
    user_id: int
    chat_id: int
    message_id: Optional[int]
    media_group_ids: Optional[list[int]]
    content_type: str
    text_preview: Optional[str]
    status: str
    reject_reason: Optional[str]
    created_at: float
    published_at: Optional[float]
    attempts: int

    @classmethod
    def from_row(cls, row: aiosqlite.Row) -> "Post":
        return cls(
            id=row["id"],
            user_id=row["user_id"],
            chat_id=row["chat_id"],
            message_id=row["message_id"],
            media_group_ids=json.loads(row["media_group_ids"]) if row["media_group_ids"] else None,
            content_type=row["content_type"],
            text_preview=row["text_preview"],
            status=row["status"],
            reject_reason=row["reject_reason"],
            created_at=row["created_at"],
            published_at=row["published_at"],
            attempts=row["attempts"],
        )


class Database:
    """Обёртка над aiosqlite-соединением. Используется как singleton в bot.py."""

    def __init__(self, path: str = DB_PATH):
        self.path = path
        self._conn: Optional[aiosqlite.Connection] = None

    async def connect(self) -> None:
        self._conn = await aiosqlite.connect(self.path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.executescript(SCHEMA)
        await self._conn.commit()
        logger.info("База данных инициализирована: %s", self.path)

    async def close(self) -> None:
        if self._conn:
            await self._conn.close()

    @property
    def conn(self) -> aiosqlite.Connection:
        assert self._conn is not None, "Database не подключена. Вызовите connect() перед использованием."
        return self._conn

    # ============================== ПОЛЬЗОВАТЕЛИ ==============================

    async def ensure_user(self, user_id: int, username: Optional[str]) -> None:
        """Создаёт запись пользователя, если её ещё нет; обновляет username."""
        await self.conn.execute(
            """
            INSERT INTO users (user_id, username, first_seen)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET username = excluded.username
            """,
            (user_id, username, time.time()),
        )
        await self.conn.commit()

    async def is_banned(self, user_id: int) -> bool:
        cur = await self.conn.execute("SELECT is_banned FROM users WHERE user_id = ?", (user_id,))
        row = await cur.fetchone()
        return bool(row and row["is_banned"])

    async def set_banned(self, user_id: int, banned: bool) -> None:
        await self.conn.execute("UPDATE users SET is_banned = ? WHERE user_id = ?", (int(banned), user_id))
        await self.conn.commit()

    async def increment_user_counter(self, user_id: int, field: str) -> None:
        assert field in ("total_sent", "total_rejected")
        await self.conn.execute(f"UPDATE users SET {field} = {field} + 1 WHERE user_id = ?", (user_id,))
        await self.conn.commit()

    # ============================== АНТИФЛУД ==============================

    async def log_message_time(self, user_id: int) -> None:
        now = time.time()
        await self.conn.execute("INSERT INTO flood_log (user_id, ts) VALUES (?, ?)", (user_id, now))
        # чистим старые записи (старше окна антифлуда + запас), чтобы таблица не росла бесконечно
        await self.conn.execute("DELETE FROM flood_log WHERE ts < ?", (now - 3600,))
        await self.conn.commit()

    async def get_recent_message_count(self, user_id: int, window_sec: float) -> int:
        since = time.time() - window_sec
        cur = await self.conn.execute(
            "SELECT COUNT(*) as cnt FROM flood_log WHERE user_id = ? AND ts >= ?", (user_id, since)
        )
        row = await cur.fetchone()
        return row["cnt"] if row else 0

    async def get_last_message_time(self, user_id: int) -> Optional[float]:
        cur = await self.conn.execute(
            "SELECT ts FROM flood_log WHERE user_id = ? ORDER BY ts DESC LIMIT 1", (user_id,)
        )
        row = await cur.fetchone()
        return row["ts"] if row else None

    # ============================== ОЧЕРЕДЬ ПОСТОВ ==============================

    async def add_post(
        self,
        user_id: int,
        chat_id: int,
        content_type: str,
        message_id: Optional[int] = None,
        media_group_ids: Optional[list[int]] = None,
        text_preview: Optional[str] = None,
    ) -> int:
        """Добавляет пост в очередь со статусом 'pending'. Возвращает id записи."""
        cur = await self.conn.execute(
            """
            INSERT INTO posts (user_id, chat_id, message_id, media_group_ids, content_type,
                                text_preview, status, created_at, attempts)
            VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, 0)
            """,
            (
                user_id,
                chat_id,
                message_id,
                json.dumps(media_group_ids) if media_group_ids else None,
                content_type,
                text_preview,
                time.time(),
            ),
        )
        await self.conn.commit()
        return cur.lastrowid

    async def reject_post_immediately(
        self, user_id: int, chat_id: int, content_type: str, reason: str, text_preview: Optional[str] = None
    ) -> int:
        """Сохраняет отклонённый (не прошедший модерацию) пост для истории/статистики."""
        cur = await self.conn.execute(
            """
            INSERT INTO posts (user_id, chat_id, content_type, text_preview, status,
                                reject_reason, created_at, attempts)
            VALUES (?, ?, ?, ?, 'rejected', ?, ?, 0)
            """,
            (user_id, chat_id, content_type, text_preview, reason, time.time()),
        )
        await self.conn.commit()
        return cur.lastrowid

    async def get_next_pending_post(self) -> Optional[Post]:
        """Возвращает самый старый pending-пост (FIFO)."""
        cur = await self.conn.execute(
            "SELECT * FROM posts WHERE status = 'pending' ORDER BY created_at ASC LIMIT 1"
        )
        row = await cur.fetchone()
        return Post.from_row(row) if row else None

    async def count_pending(self) -> int:
        cur = await self.conn.execute("SELECT COUNT(*) as cnt FROM posts WHERE status = 'pending'")
        row = await cur.fetchone()
        return row["cnt"]

    async def get_oldest_pending_age_sec(self) -> Optional[float]:
        """Возраст (в секундах) самого старого поста в очереди — нужен для адаптивной скорости публикации."""
        cur = await self.conn.execute(
            "SELECT created_at FROM posts WHERE status = 'pending' ORDER BY created_at ASC LIMIT 1"
        )
        row = await cur.fetchone()
        if not row:
            return None
        return time.time() - row["created_at"]

    async def mark_published(self, post_id: int) -> None:
        await self.conn.execute(
            "UPDATE posts SET status = 'published', published_at = ? WHERE id = ?",
            (time.time(), post_id),
        )
        await self.conn.commit()

    async def mark_failed(self, post_id: int, increment_attempts: bool = True) -> None:
        if increment_attempts:
            await self.conn.execute("UPDATE posts SET attempts = attempts + 1 WHERE id = ?", (post_id,))
        await self.conn.commit()

    async def mark_permanently_failed(self, post_id: int, reason: str) -> None:
        await self.conn.execute(
            "UPDATE posts SET status = 'failed', reject_reason = ? WHERE id = ?", (reason, post_id)
        )
        await self.conn.commit()

    # ============================== СТАТИСТИКА / АДМИН-ПАНЕЛЬ ==============================

    async def get_stats(self) -> dict[str, Any]:
        cur = await self.conn.execute(
            """
            SELECT
                SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) as pending,
                SUM(CASE WHEN status = 'published' THEN 1 ELSE 0 END) as published,
                SUM(CASE WHEN status = 'rejected' THEN 1 ELSE 0 END) as rejected,
                SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) as failed,
                COUNT(*) as total
            FROM posts
            """
        )
        row = await cur.fetchone()
        cur2 = await self.conn.execute("SELECT COUNT(*) as cnt FROM users")
        users_row = await cur2.fetchone()
        return {
            "pending": row["pending"] or 0,
            "published": row["published"] or 0,
            "rejected": row["rejected"] or 0,
            "failed": row["failed"] or 0,
            "total": row["total"] or 0,
            "total_users": users_row["cnt"] or 0,
        }

    async def get_pending_posts_page(self, limit: int = 10, offset: int = 0) -> list[Post]:
        cur = await self.conn.execute(
            "SELECT * FROM posts WHERE status = 'pending' ORDER BY created_at ASC LIMIT ? OFFSET ?",
            (limit, offset),
        )
        rows = await cur.fetchall()
        return [Post.from_row(r) for r in rows]

    async def get_post(self, post_id: int) -> Optional[Post]:
        cur = await self.conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,))
        row = await cur.fetchone()
        return Post.from_row(row) if row else None

    async def delete_post(self, post_id: int) -> None:
        await self.conn.execute("DELETE FROM posts WHERE id = ?", (post_id,))
        await self.conn.commit()
