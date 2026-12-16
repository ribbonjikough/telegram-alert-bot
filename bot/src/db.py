"""SQLite storage (aiosqlite). Everything is scoped to owner_user_id for multi-tenant readiness."""
from __future__ import annotations

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS destinations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_user_id INTEGER NOT NULL,
    target_chat_id INTEGER NOT NULL,
    chat_type TEXT NOT NULL CHECK (chat_type IN ('private', 'group', 'supergroup', 'channel')),
    title TEXT NOT NULL,
    is_admin BOOLEAN NOT NULL DEFAULT 0,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (owner_user_id, target_chat_id)
);
CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_user_id INTEGER NOT NULL,
    target_chat_id INTEGER NOT NULL,
    twitter_username TEXT NOT NULL,
    twitter_url TEXT NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (target_chat_id, twitter_username)
);
CREATE TABLE IF NOT EXISTS posted_tweets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_chat_id INTEGER NOT NULL,
    twitter_username TEXT NOT NULL,
    tweet_id TEXT NOT NULL,
    posted_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (target_chat_id, tweet_id)
);
CREATE INDEX IF NOT EXISTS idx_posted_chat_user ON posted_tweets (target_chat_id, twitter_username);
"""


class Database:
    def __init__(self, path) -> None:
        self._path = str(path)
        self._db: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self._db = await aiosqlite.connect(self._path)
        self._db.row_factory = aiosqlite.Row
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.executescript(SCHEMA)
        await self._db.commit()

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    async def _write(self, sql: str, params: tuple = ()) -> int:
        cur = await self._db.execute(sql, params)
        await self._db.commit()
        return cur.rowcount

    async def _read(self, sql: str, params: tuple = ()) -> list:
        cur = await self._db.execute(sql, params)
        rows = await cur.fetchall()
        await cur.close()
        return list(rows)

    # destinations -----------------------------------------------------------------

    async def upsert_destination(self, owner: int, chat_id: int, chat_type: str, title: str, is_admin: bool = True) -> None:
        chat_type = getattr(chat_type, "value", chat_type)
        await self._write(
            "INSERT INTO destinations (owner_user_id, target_chat_id, chat_type, title, is_admin) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (owner_user_id, target_chat_id) DO UPDATE SET "
            "chat_type = excluded.chat_type, title = excluded.title, is_admin = excluded.is_admin",
            (owner, chat_id, str(chat_type), title, int(is_admin)),
        )

    async def list_destinations(self, owner: int) -> list:
        return await self._read("SELECT * FROM destinations WHERE owner_user_id = ? ORDER BY id", (owner,))

    async def get_destination(self, owner: int, chat_id: int):
        rows = await self._read(
            "SELECT * FROM destinations WHERE owner_user_id = ? AND target_chat_id = ?", (owner, chat_id)
        )
        return rows[0] if rows else None

    async def get_destination_by_chat(self, chat_id: int):
        rows = await self._read("SELECT * FROM destinations WHERE target_chat_id = ?", (chat_id,))
        return rows[0] if rows else None

    async def delete_destination(self, chat_id: int) -> bool:
        """Remove a destination together with its subscriptions and dedup memory (start over)."""
        cur = await self._db.execute("DELETE FROM destinations WHERE target_chat_id = ?", (chat_id,))
        existed = cur.rowcount > 0
        await self._db.execute("DELETE FROM subscriptions WHERE target_chat_id = ?", (chat_id,))
        await self._db.execute("DELETE FROM posted_tweets WHERE target_chat_id = ?", (chat_id,))
        await self._db.commit()
        return existed

    async def migrate_chat(self, old_id: int, new_id: int) -> None:
        """A group became a supergroup: Telegram gave it a new chat id."""
        for table in ("destinations", "subscriptions", "posted_tweets"):
            await self._db.execute(f"UPDATE {table} SET target_chat_id = ? WHERE target_chat_id = ?", (new_id, old_id))
        await self._db.commit()

    # subscriptions ----------------------------------------------------------------

    async def add_subscription(self, owner: int, chat_id: int, username: str, url: str) -> bool:
        added = await self._write(
            "INSERT OR IGNORE INTO subscriptions (owner_user_id, target_chat_id, twitter_username, twitter_url) "
            "VALUES (?, ?, ?, ?)",
            (owner, chat_id, username, url),
        )
        return added > 0

    async def remove_subscription(self, chat_id: int, username: str) -> bool:
        cur = await self._db.execute(
            "DELETE FROM subscriptions WHERE target_chat_id = ? AND twitter_username = ?", (chat_id, username)
        )
        removed = cur.rowcount > 0
        await self._db.execute(
            "DELETE FROM posted_tweets WHERE target_chat_id = ? AND twitter_username = ?", (chat_id, username)
        )
        await self._db.commit()
        return removed

    async def list_subscriptions(self, chat_id: int) -> list:
        return await self._read("SELECT * FROM subscriptions WHERE target_chat_id = ? ORDER BY id", (chat_id,))

    async def all_subscriptions(self) -> list:
        return await self._read("SELECT * FROM subscriptions ORDER BY id")

    # deduplication memory ---------------------------------------------------------

    async def count_posted(self, chat_id: int, username: str) -> int:
        rows = await self._read(
            "SELECT COUNT(*) AS n FROM posted_tweets WHERE target_chat_id = ? AND twitter_username = ?",
            (chat_id, username),
        )
        return rows[0]["n"]

    async def seen_ids(self, chat_id: int, tweet_ids: list[str]) -> set[str]:
        if not tweet_ids:
            return set()
        marks = ",".join("?" * len(tweet_ids))
        rows = await self._read(
            f"SELECT tweet_id FROM posted_tweets WHERE target_chat_id = ? AND tweet_id IN ({marks})",
            (chat_id, *tweet_ids),
        )
        return {r["tweet_id"] for r in rows}

    async def mark_posted(self, chat_id: int, username: str, tweet_id: str) -> None:
        await self.mark_posted_many(chat_id, username, [tweet_id])

    async def mark_posted_many(self, chat_id: int, username: str, tweet_ids: list[str]) -> None:
        for tweet_id in tweet_ids:
            await self._db.execute(
                "INSERT OR IGNORE INTO posted_tweets (target_chat_id, twitter_username, tweet_id) VALUES (?, ?, ?)",
                (chat_id, username, tweet_id),
            )
        await self._db.commit()
