from pathlib import Path
import aiosqlite


class Database:
    """SQLite storage for bridge settings, known chats, dedicated bots, forum topics, and message mappings."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._conn: aiosqlite.Connection | None = None

    async def init(self) -> None:
        self._conn = await aiosqlite.connect(self._db_path)
        await self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS known_chats (
                max_chat_id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                last_incoming_msg_id TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS chat_bots (
                max_chat_id INTEGER PRIMARY KEY,
                bot_token TEXT NOT NULL,
                bot_username TEXT NOT NULL,
                owner_tg_id INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS allowed_users (
                user_id INTEGER PRIMARY KEY,
                label TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS chat_topics (
                max_chat_id INTEGER PRIMARY KEY,
                tg_topic_id INTEGER NOT NULL,
                title TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS message_map (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                bot_id INTEGER NOT NULL DEFAULT 0,
                tg_chat_id INTEGER NOT NULL,
                tg_msg_id INTEGER NOT NULL,
                max_chat_id INTEGER NOT NULL,
                max_msg_id TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE INDEX IF NOT EXISTS idx_msg_map_tg
                ON message_map (bot_id, tg_chat_id, tg_msg_id);
            CREATE INDEX IF NOT EXISTS idx_msg_map_max
                ON message_map (max_chat_id, max_msg_id);
            """
        )
        # Migration: ensure bot_id column exists in older message_map tables
        async with self._conn.execute("PRAGMA table_info(message_map)") as cur:
            cols = {row[1] for row in await cur.fetchall()}
        if "bot_id" not in cols:
            await self._conn.execute("ALTER TABLE message_map ADD COLUMN bot_id INTEGER NOT NULL DEFAULT 0")
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database not initialized")
        return self._conn

    async def get_setting(self, key: str) -> str | None:
        async with self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,)) as cur:
            row = await cur.fetchone()
            return row[0] if row else None

    async def set_setting(self, key: str, value: str | None) -> None:
        if value is None:
            await self.conn.execute("DELETE FROM settings WHERE key = ?", (key,))
        else:
            await self.conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
        await self.conn.commit()

    async def get_int_setting(self, key: str) -> int | None:
        val = await self.get_setting(key)
        return int(val) if val is not None else None

    async def upsert_known_chat(
        self, max_chat_id: int, title: str, last_incoming_msg_id: int | str | None = None
    ) -> None:
        if last_incoming_msg_id is not None:
            await self.conn.execute(
                "INSERT INTO known_chats (max_chat_id, title, last_incoming_msg_id, updated_at) "
                "VALUES (?, ?, ?, CURRENT_TIMESTAMP) "
                "ON CONFLICT(max_chat_id) DO UPDATE SET "
                "title = excluded.title, "
                "last_incoming_msg_id = excluded.last_incoming_msg_id, "
                "updated_at = CURRENT_TIMESTAMP",
                (max_chat_id, title, str(last_incoming_msg_id)),
            )
        else:
            await self.conn.execute(
                "INSERT INTO known_chats (max_chat_id, title, updated_at) "
                "VALUES (?, ?, CURRENT_TIMESTAMP) "
                "ON CONFLICT(max_chat_id) DO UPDATE SET "
                "title = excluded.title, "
                "updated_at = CURRENT_TIMESTAMP",
                (max_chat_id, title),
            )
        await self.conn.commit()

    async def list_known_chats(self, limit: int = 20) -> list[tuple[int, str]]:
        async with self.conn.execute(
            "SELECT max_chat_id, title FROM known_chats ORDER BY updated_at DESC LIMIT ?",
            (limit,),
        ) as cur:
            rows = await cur.fetchall()
            return [(int(r[0]), str(r[1])) for r in rows]

    async def pop_last_incoming_msg_id(self, max_chat_id: int) -> int | None:
        async with self.conn.execute(
            "SELECT last_incoming_msg_id FROM known_chats WHERE max_chat_id = ?",
            (max_chat_id,),
        ) as cur:
            row = await cur.fetchone()
        if row and row[0]:
            await self.conn.execute(
                "UPDATE known_chats SET last_incoming_msg_id = NULL WHERE max_chat_id = ?",
                (max_chat_id,),
            )
            await self.conn.commit()
            try:
                return int(row[0])
            except ValueError:
                return None
        return None

    async def set_chat_bot(
        self, max_chat_id: int, bot_token: str, bot_username: str, owner_tg_id: int
    ) -> None:
        await self.conn.execute(
            "INSERT INTO chat_bots (max_chat_id, bot_token, bot_username, owner_tg_id) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(max_chat_id) DO UPDATE SET "
            "bot_token = excluded.bot_token, bot_username = excluded.bot_username, owner_tg_id = excluded.owner_tg_id",
            (max_chat_id, bot_token, bot_username, owner_tg_id),
        )
        await self.conn.commit()

    async def get_chat_bot(self, max_chat_id: int) -> dict | None:
        async with self.conn.execute(
            "SELECT max_chat_id, bot_token, bot_username, owner_tg_id FROM chat_bots WHERE max_chat_id = ?",
            (max_chat_id,),
        ) as cur:
            row = await cur.fetchone()
            if not row:
                return None
            return {
                "max_chat_id": int(row[0]),
                "bot_token": str(row[1]),
                "bot_username": str(row[2]),
                "owner_tg_id": int(row[3]),
            }

    async def delete_chat_bot(self, max_chat_id: int) -> None:
        await self.conn.execute("DELETE FROM chat_bots WHERE max_chat_id = ?", (max_chat_id,))
        await self.conn.commit()

    async def list_chat_bots(self) -> list[dict]:
        async with self.conn.execute(
            "SELECT max_chat_id, bot_token, bot_username, owner_tg_id FROM chat_bots"
        ) as cur:
            rows = await cur.fetchall()
            return [
                {
                    "max_chat_id": int(r[0]),
                    "bot_token": str(r[1]),
                    "bot_username": str(r[2]),
                    "owner_tg_id": int(r[3]),
                }
                for r in rows
            ]

    async def add_allowed_user(self, user_id: int, label: str) -> None:
        await self.conn.execute(
            "INSERT INTO allowed_users (user_id, label) VALUES (?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET label = excluded.label",
            (user_id, label),
        )
        await self.conn.commit()

    async def remove_allowed_user(self, user_id: int) -> None:
        await self.conn.execute("DELETE FROM allowed_users WHERE user_id = ?", (user_id,))
        await self.conn.commit()

    async def list_allowed_users(self) -> list[dict]:
        async with self.conn.execute("SELECT user_id, label FROM allowed_users ORDER BY created_at") as cur:
            rows = await cur.fetchall()
            return [{"user_id": int(r[0]), "label": str(r[1])} for r in rows]

    async def is_user_allowed(self, user_id: int) -> bool:
        owner_id = await self.get_int_setting("owner_id")
        if owner_id == user_id:
            return True
        async with self.conn.execute("SELECT 1 FROM allowed_users WHERE user_id = ?", (user_id,)) as cur:
            return (await cur.fetchone()) is not None

    async def get_topic_id(self, max_chat_id: int) -> int | None:
        async with self.conn.execute(
            "SELECT tg_topic_id FROM chat_topics WHERE max_chat_id = ?", (max_chat_id,)
        ) as cur:
            row = await cur.fetchone()
            return int(row[0]) if row else None

    async def get_max_chat_by_topic(self, tg_topic_id: int) -> int | None:
        async with self.conn.execute(
            "SELECT max_chat_id FROM chat_topics WHERE tg_topic_id = ?", (tg_topic_id,)
        ) as cur:
            row = await cur.fetchone()
            return int(row[0]) if row else None

    async def save_topic(self, max_chat_id: int, tg_topic_id: int, title: str) -> None:
        await self.conn.execute(
            "INSERT INTO chat_topics (max_chat_id, tg_topic_id, title) VALUES (?, ?, ?) "
            "ON CONFLICT(max_chat_id) DO UPDATE SET tg_topic_id = excluded.tg_topic_id, title = excluded.title",
            (max_chat_id, tg_topic_id, title),
        )
        await self.conn.commit()

    async def save_message_map(
        self, tg_chat_id: int, tg_msg_id: int, max_chat_id: int, max_msg_id: int | str, bot_id: int = 0
    ) -> None:
        await self.conn.execute(
            "INSERT INTO message_map (bot_id, tg_chat_id, tg_msg_id, max_chat_id, max_msg_id) VALUES (?, ?, ?, ?, ?)",
            (bot_id, tg_chat_id, tg_msg_id, max_chat_id, str(max_msg_id)),
        )
        await self.conn.commit()

    async def find_max_by_tg_msg(
        self, tg_chat_id: int, tg_msg_id: int, bot_id: int = 0
    ) -> tuple[int, str] | None:
        async with self.conn.execute(
            "SELECT max_chat_id, max_msg_id FROM message_map "
            "WHERE bot_id = ? AND tg_chat_id = ? AND tg_msg_id = ? "
            "ORDER BY id DESC LIMIT 1",
            (bot_id, tg_chat_id, tg_msg_id),
        ) as cur:
            row = await cur.fetchone()
            return (int(row[0]), str(row[1])) if row else None

    async def find_tg_by_max_msg(
        self, tg_chat_id: int, max_chat_id: int, max_msg_id: int | str, bot_id: int = 0
    ) -> int | None:
        async with self.conn.execute(
            "SELECT tg_msg_id FROM message_map "
            "WHERE bot_id = ? AND tg_chat_id = ? AND max_chat_id = ? AND max_msg_id = ? "
            "ORDER BY id DESC LIMIT 1",
            (bot_id, tg_chat_id, max_chat_id, str(max_msg_id)),
        ) as cur:
            row = await cur.fetchone()
            return int(row[0]) if row else None

    async def find_any_tg_by_max_msg(
        self, max_chat_id: int, max_msg_id: int | str
    ) -> tuple[int, int, int] | None:
        """Returns (bot_id, tg_chat_id, tg_msg_id) for the given MAX message."""
        async with self.conn.execute(
            "SELECT bot_id, tg_chat_id, tg_msg_id FROM message_map WHERE max_chat_id = ? AND max_msg_id = ? "
            "ORDER BY id DESC LIMIT 1",
            (max_chat_id, str(max_msg_id)),
        ) as cur:
            row = await cur.fetchone()
            return (int(row[0]), int(row[1]), int(row[2])) if row else None

    async def find_all_tg_by_max_msg(
        self, max_chat_id: int, max_msg_id: int | str
    ) -> list[tuple[int, int, int]]:
        """Returns all (bot_id, tg_chat_id, tg_msg_id) mapped to the given MAX message."""
        async with self.conn.execute(
            "SELECT bot_id, tg_chat_id, tg_msg_id FROM message_map WHERE max_chat_id = ? AND max_msg_id = ?",
            (max_chat_id, str(max_msg_id)),
        ) as cur:
            rows = await cur.fetchall()
            return [(int(r[0]), int(r[1]), int(r[2])) for r in rows]
