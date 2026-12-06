"""Работа с базой данных SQLite через aiosqlite.

Таблицы:
  users             — пользователи, роли, статусы, месячные лимиты;
  usage             — счётчик успешных генераций по месяцам (YYYY-MM);
  pending_approvals — разосланные админам сообщения с заявками.
"""
import os
from datetime import datetime
from typing import Optional

import aiosqlite

from config import DATA_DIR, DB_PATH


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def current_month() -> str:
    return datetime.now().strftime("%Y-%m")


async def init_db() -> None:
    """Создаёт папку data/ и все таблицы (идемпотентно)."""
    os.makedirs(DATA_DIR, exist_ok=True)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id       INTEGER PRIMARY KEY,
                username      TEXT,
                full_name     TEXT,
                role          TEXT NOT NULL DEFAULT 'user',
                status        TEXT NOT NULL DEFAULT 'pending',
                monthly_limit INTEGER NOT NULL DEFAULT 3,
                created_at    TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS usage (
                user_id    INTEGER NOT NULL,
                year_month TEXT NOT NULL,
                count      INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, year_month)
            );
            CREATE TABLE IF NOT EXISTS pending_approvals (
                target_user_id INTEGER NOT NULL,
                admin_id       INTEGER NOT NULL,
                message_id     INTEGER NOT NULL,
                PRIMARY KEY (target_user_id, admin_id)
            );
            """
        )
        await db.commit()


async def ensure_main_admin(user_id: int) -> Optional[dict]:
    """Гарантирует: главный админ существует, одобрен и имеет роль main_admin."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO users (user_id, username, full_name, role, status, monthly_limit, created_at)
            VALUES (?, NULL, 'Главный администратор', 'main_admin', 'approved', 0, ?)
            ON CONFLICT(user_id) DO UPDATE SET role = 'main_admin', status = 'approved'
            """,
            (user_id, _now()),
        )
        await db.commit()
    return await get_user(user_id)


async def get_user(user_id: int) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)) as cursor:
            row = await cursor.fetchone()
    return dict(row) if row else None


async def upsert_identity(user_id: int, username: Optional[str], full_name: Optional[str]) -> None:
    """Обновляет имя и @username, не затирая их пустыми значениями."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            UPDATE users
            SET username = COALESCE(?, username),
                full_name = COALESCE(?, full_name)
            WHERE user_id = ?
            """,
            (username, full_name, user_id),
        )
        await db.commit()


async def create_pending_user(
    user_id: int,
    username: Optional[str],
    full_name: Optional[str],
    monthly_limit: int,
) -> bool:
    """Создаёт заявку со статусом pending. Возвращает True, если пользователь создан."""
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            INSERT OR IGNORE INTO users
                (user_id, username, full_name, role, status, monthly_limit, created_at)
            VALUES (?, ?, ?, 'user', 'pending', ?, ?)
            """,
            (user_id, username, full_name, monthly_limit, _now()),
        )
        await db.commit()
        return cursor.rowcount > 0


async def update_status(user_id: int, status: str) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET status = ? WHERE user_id = ?", (status, user_id))
        await db.commit()


async def set_role(user_id: int, role: str) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET role = ? WHERE user_id = ?", (role, user_id))
        await db.commit()


async def set_limit(user_id: int, monthly_limit: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET monthly_limit = ? WHERE user_id = ?", (monthly_limit, user_id)
        )
        await db.commit()


async def list_users(status: str) -> list:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM users WHERE status = ? ORDER BY created_at", (status,)
        ) as cursor:
            rows = await cursor.fetchall()
    return [dict(row) for row in rows]


async def list_admins() -> list:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM users "
            "WHERE status = 'approved' AND role IN ('admin', 'main_admin') "
            "ORDER BY created_at"
        ) as cursor:
            rows = await cursor.fetchall()
    return [dict(row) for row in rows]


async def get_monthly_count(user_id: int) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT count FROM usage WHERE user_id = ? AND year_month = ?",
            (user_id, current_month()),
        ) as cursor:
            row = await cursor.fetchone()
    return row[0] if row else 0


async def increment_usage(user_id: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO usage (user_id, year_month, count) VALUES (?, ?, 1)
            ON CONFLICT(user_id, year_month) DO UPDATE SET count = count + 1
            """,
            (user_id, current_month()),
        )
        await db.commit()


async def add_pending_message(target_user_id: int, admin_id: int, message_id: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT OR REPLACE INTO pending_approvals (target_user_id, admin_id, message_id)
            VALUES (?, ?, ?)
            """,
            (target_user_id, admin_id, message_id),
        )
        await db.commit()


async def get_pending_messages(target_user_id: int) -> list:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM pending_approvals WHERE target_user_id = ?", (target_user_id,)
        ) as cursor:
            rows = await cursor.fetchall()
    return [dict(row) for row in rows]


async def clear_pending(target_user_id: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "DELETE FROM pending_approvals WHERE target_user_id = ?", (target_user_id,)
        )
        await db.commit()
