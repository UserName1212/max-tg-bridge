from pathlib import Path
import aiosqlite


class Database:
    """Multi-tenant SQLite storage for MAX ↔ Telegram bridge."""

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

            CREATE TABLE IF NOT EXISTS allowed_users (
                user_id INTEGER PRIMARY KEY,
                label TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS user_settings (
                tg_user_id INTEGER NOT NULL,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                PRIMARY KEY (tg_user_id, key)
            );
            """
        )

        # Check if legacy tables need migration to multi-tenant (tg_user_id)
        owner_id = await self.get_int_setting("owner_id") or 0

        await self._migrate_known_chats(owner_id)
        await self._migrate_chat_bots(owner_id)
        await self._migrate_chat_topics(owner_id)
        await self._migrate_message_map(owner_id)

        # Migrate legacy global settings (max_phone, forum_chat_id, active_max_chat_id) into user_settings
        if owner_id:
            for k in ("max_phone", "forum_chat_id", "active_max_chat_id"):
                val = await self.get_setting(k)
                if val is not None and await self.get_user_setting(owner_id, k) is None:
                    await self.set_user_setting(owner_id, k, val)

        await self._conn.commit()

    async def _table_cols(self, table: str) -> set[str]:
        async with self.conn.execute(f"PRAGMA table_info({table})") as cur:
            return {row[1] for row in await cur.fetchall()}

    async def _migrate_known_chats(self, owner_id: int) -> None:
        cols = await self._table_cols("known_chats")
        if not cols:
            await self.conn.execute(
                """
                CREATE TABLE known_chats (
                    tg_user_id INTEGER NOT NULL,
                    max_chat_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    last_incoming_msg_id TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (tg_user_id, max_chat_id)
                )
                """
            )
        elif "tg_user_id" not in cols:
            await self.conn.executescript(
                f"""
                ALTER TABLE known_chats RENAME TO known_chats_old;
                CREATE TABLE known_chats (
                    tg_user_id INTEGER NOT NULL,
                    max_chat_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    last_incoming_msg_id TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (tg_user_id, max_chat_id)
                );
                INSERT INTO known_chats (tg_user_id, max_chat_id, title, last_incoming_msg_id, updated_at)
                SELECT {owner_id}, max_chat_id, title, last_incoming_msg_id, updated_at FROM known_chats_old;
                DROP TABLE known_chats_old;
                """
            )

    async def _migrate_chat_bots(self, owner_id: int) -> None:
        cols = await self._table_cols("chat_bots")
        if not cols:
            await self.conn.execute(
                """
                CREATE TABLE chat_bots (
                    tg_user_id INTEGER NOT NULL,
                    max_chat_id INTEGER NOT NULL,
                    bot_token TEXT NOT NULL,
                    bot_username TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (tg_user_id, max_chat_id)
                )
                """
            )
        elif "tg_user_id" not in cols:
            await self.conn.executescript(
                f"""
                ALTER TABLE chat_bots RENAME TO chat_bots_old;
                CREATE TABLE chat_bots (
                    tg_user_id INTEGER NOT NULL,
                    max_chat_id INTEGER NOT NULL,
                    bot_token TEXT NOT NULL,
                    bot_username TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (tg_user_id, max_chat_id)
                );
                INSERT INTO chat_bots (tg_user_id, max_chat_id, bot_token, bot_username, created_at)
                SELECT COALESCE(owner_tg_id, {owner_id}), max_chat_id, bot_token, bot_username, created_at FROM chat_bots_old;
                DROP TABLE chat_bots_old;
                """
            )

    async def _migrate_chat_topics(self, owner_id: int) -> None:
        cols = await self._table_cols("chat_topics")
        if not cols:
            await self.conn.execute(
                """
                CREATE TABLE chat_topics (
                    tg_user_id INTEGER NOT NULL,
                    max_chat_id INTEGER NOT NULL,
                    tg_topic_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    PRIMARY KEY (tg_user_id, max_chat_id)
                )
                """
            )
        elif "tg_user_id" not in cols:
            await self.conn.executescript(
                f"""
                ALTER TABLE chat_topics RENAME TO chat_topics_old;
                CREATE TABLE chat_topics (
                    tg_user_id INTEGER NOT NULL,
                    max_chat_id INTEGER NOT NULL,
                    tg_topic_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    PRIMARY KEY (tg_user_id, max_chat_id)
                );
                INSERT INTO chat_topics (tg_user_id, max_chat_id, tg_topic_id, title)
                SELECT {owner_id}, max_chat_id, tg_topic_id, title FROM chat_topics_old;
                DROP TABLE chat_topics_old;
                """
            )

    async def _migrate_message_map(self, owner_id: int) -> None:
        cols = await self._table_cols("message_map")
        if not cols:
            await self.conn.executescript(
                """
                CREATE TABLE message_map (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tg_user_id INTEGER NOT NULL DEFAULT 0,
                    bot_id INTEGER NOT NULL DEFAULT 0,
                    tg_chat_id INTEGER NOT NULL,
                    tg_msg_id INTEGER NOT NULL,
                    max_chat_id INTEGER NOT NULL,
                    max_msg_id TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX idx_msg_map_tg ON message_map (bot_id, tg_chat_id, tg_msg_id);
                CREATE INDEX idx_msg_map_max ON message_map (tg_user_id, max_chat_id, max_msg_id);
                """
            )
        elif "tg_user_id" not in cols:
            await self.conn.execute(
                f"ALTER TABLE message_map ADD COLUMN tg_user_id INTEGER NOT NULL DEFAULT {owner_id}"
            )
            await self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_msg_map_user_max ON message_map (tg_user_id, max_chat_id, max_msg_id)"
            )

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database not initialized")
        return self._conn

    # --- Global settings (owner_id) ---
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

    # --- Per-user settings ---
    async def get_user_setting(self, tg_user_id: int, key: str) -> str | None:
        async with self.conn.execute(
            "SELECT value FROM user_settings WHERE tg_user_id = ? AND key = ?", (tg_user_id, key)
        ) as cur:
            row = await cur.fetchone()
            return row[0] if row else None

    async def get_user_int(self, tg_user_id: int, key: str) -> int | None:
        val = await self.get_user_setting(tg_user_id, key)
        return int(val) if val is not None else None

    async def set_user_setting(self, tg_user_id: int, key: str, value: str | None) -> None:
        if value is None:
            await self.conn.execute(
                "DELETE FROM user_settings WHERE tg_user_id = ? AND key = ?", (tg_user_id, key)
            )
        else:
            await self.conn.execute(
                "INSERT INTO user_settings (tg_user_id, key, value) VALUES (?, ?, ?) "
                "ON CONFLICT(tg_user_id, key) DO UPDATE SET value = excluded.value",
                (tg_user_id, key, value),
            )
        await self.conn.commit()

    async def get_all_user_ids_with_phone(self) -> list[tuple[int, str]]:
        async with self.conn.execute(
            "SELECT tg_user_id, value FROM user_settings WHERE key = 'max_phone'"
        ) as cur:
            return [(int(r[0]), str(r[1])) for r in await cur.fetchall()]

    # --- Allowed users ---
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
            return [{"user_id": int(r[0]), "label": str(r[1])} for r in await cur.fetchall()]

    async def is_user_allowed(self, user_id: int) -> bool:
        owner_id = await self.get_int_setting("owner_id")
        if owner_id == user_id:
            return True
        async with self.conn.execute("SELECT 1 FROM allowed_users WHERE user_id = ?", (user_id,)) as cur:
            return (await cur.fetchone()) is not None

    # --- Known chats (per user) ---
    async def upsert_known_chat(
        self, tg_user_id: int, max_chat_id: int, title: str, last_incoming_msg_id: int | str | None = None
    ) -> None:
        if last_incoming_msg_id is not None:
            await self.conn.execute(
                "INSERT INTO known_chats (tg_user_id, max_chat_id, title, last_incoming_msg_id, updated_at) "
                "VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP) "
                "ON CONFLICT(tg_user_id, max_chat_id) DO UPDATE SET "
                "title = excluded.title, "
                "last_incoming_msg_id = excluded.last_incoming_msg_id, "
                "updated_at = CURRENT_TIMESTAMP",
                (tg_user_id, max_chat_id, title, str(last_incoming_msg_id)),
            )
        else:
            await self.conn.execute(
                "INSERT INTO known_chats (tg_user_id, max_chat_id, title, updated_at) "
                "VALUES (?, ?, ?, CURRENT_TIMESTAMP) "
                "ON CONFLICT(tg_user_id, max_chat_id) DO UPDATE SET "
                "title = excluded.title, "
                "updated_at = CURRENT_TIMESTAMP",
                (tg_user_id, max_chat_id, title),
            )
        await self.conn.commit()

    async def list_known_chats(self, tg_user_id: int, limit: int = 20) -> list[tuple[int, str]]:
        async with self.conn.execute(
            "SELECT max_chat_id, title FROM known_chats WHERE tg_user_id = ? ORDER BY updated_at DESC LIMIT ?",
            (tg_user_id, limit),
        ) as cur:
            return [(int(r[0]), str(r[1])) for r in await cur.fetchall()]

    async def pop_last_incoming_msg_id(self, tg_user_id: int, max_chat_id: int) -> int | None:
        async with self.conn.execute(
            "SELECT last_incoming_msg_id FROM known_chats WHERE tg_user_id = ? AND max_chat_id = ?",
            (tg_user_id, max_chat_id),
        ) as cur:
            row = await cur.fetchone()
        if row and row[0]:
            await self.conn.execute(
                "UPDATE known_chats SET last_incoming_msg_id = NULL WHERE tg_user_id = ? AND max_chat_id = ?",
                (tg_user_id, max_chat_id),
            )
            await self.conn.commit()
            try:
                return int(row[0])
            except ValueError:
                return None
        return None

    # --- Dedicated per-chat bots (per user) ---
    async def set_chat_bot(
        self, tg_user_id: int, max_chat_id: int, bot_token: str, bot_username: str
    ) -> None:
        await self.conn.execute(
            "INSERT INTO chat_bots (tg_user_id, max_chat_id, bot_token, bot_username) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(tg_user_id, max_chat_id) DO UPDATE SET "
            "bot_token = excluded.bot_token, bot_username = excluded.bot_username",
            (tg_user_id, max_chat_id, bot_token, bot_username),
        )
        await self.conn.commit()

    async def get_chat_bot(self, tg_user_id: int, max_chat_id: int) -> dict | None:
        async with self.conn.execute(
            "SELECT tg_user_id, max_chat_id, bot_token, bot_username FROM chat_bots "
            "WHERE tg_user_id = ? AND max_chat_id = ?",
            (tg_user_id, max_chat_id),
        ) as cur:
            row = await cur.fetchone()
            if not row:
                return None
            return {
                "tg_user_id": int(row[0]),
                "max_chat_id": int(row[1]),
                "bot_token": str(row[2]),
                "bot_username": str(row[3]),
            }

    async def delete_chat_bot(self, tg_user_id: int, max_chat_id: int) -> None:
        await self.conn.execute(
            "DELETE FROM chat_bots WHERE tg_user_id = ? AND max_chat_id = ?", (tg_user_id, max_chat_id)
        )
        await self.conn.commit()

    async def list_chat_bots(self, tg_user_id: int | None = None) -> list[dict]:
        if tg_user_id is None:
            sql = "SELECT tg_user_id, max_chat_id, bot_token, bot_username FROM chat_bots"
            params: tuple = ()
        else:
            sql = "SELECT tg_user_id, max_chat_id, bot_token, bot_username FROM chat_bots WHERE tg_user_id = ?"
            params = (tg_user_id,)
        async with self.conn.execute(sql, params) as cur:
            return [
                {
                    "tg_user_id": int(r[0]),
                    "max_chat_id": int(r[1]),
                    "bot_token": str(r[2]),
                    "bot_username": str(r[3]),
                }
                for r in await cur.fetchall()
            ]

    # --- Forum topics (per user) ---
    async def get_topic_id(self, tg_user_id: int, max_chat_id: int) -> int | None:
        async with self.conn.execute(
            "SELECT tg_topic_id FROM chat_topics WHERE tg_user_id = ? AND max_chat_id = ?",
            (tg_user_id, max_chat_id),
        ) as cur:
            row = await cur.fetchone()
            return int(row[0]) if row else None

    async def get_max_chat_by_topic(self, tg_user_id: int, tg_topic_id: int) -> int | None:
        async with self.conn.execute(
            "SELECT max_chat_id FROM chat_topics WHERE tg_user_id = ? AND tg_topic_id = ?",
            (tg_user_id, tg_topic_id),
        ) as cur:
            row = await cur.fetchone()
            return int(row[0]) if row else None

    async def save_topic(self, tg_user_id: int, max_chat_id: int, tg_topic_id: int, title: str) -> None:
        await self.conn.execute(
            "INSERT INTO chat_topics (tg_user_id, max_chat_id, tg_topic_id, title) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(tg_user_id, max_chat_id) DO UPDATE SET tg_topic_id = excluded.tg_topic_id, title = excluded.title",
            (tg_user_id, max_chat_id, tg_topic_id, title),
        )
        await self.conn.commit()

    # --- Message map ---
    async def save_message_map(
        self,
        tg_chat_id: int,
        tg_msg_id: int,
        max_chat_id: int,
        max_msg_id: int | str,
        bot_id: int = 0,
        tg_user_id: int = 0,
    ) -> None:
        await self.conn.execute(
            "INSERT INTO message_map (tg_user_id, bot_id, tg_chat_id, tg_msg_id, max_chat_id, max_msg_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (tg_user_id, bot_id, tg_chat_id, tg_msg_id, max_chat_id, str(max_msg_id)),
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

    async def find_all_tg_by_max_msg(
        self, tg_user_id: int, max_chat_id: int, max_msg_id: int | str
    ) -> list[tuple[int, int, int]]:
        async with self.conn.execute(
            "SELECT bot_id, tg_chat_id, tg_msg_id FROM message_map "
            "WHERE tg_user_id = ? AND max_chat_id = ? AND max_msg_id = ?",
            (tg_user_id, max_chat_id, str(max_msg_id)),
        ) as cur:
            return [(int(r[0]), int(r[1]), int(r[2])) for r in await cur.fetchall()]
