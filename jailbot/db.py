"""SQLite storage. Every row is scoped by guild_id."""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS guild_config (
    guild_id         INTEGER PRIMARY KEY,
    staff_role_id    INTEGER,
    jail_role_id     INTEGER,
    category_id      INTEGER,
    room_id          INTEGER,
    log_channel_id   INTEGER,
    default_duration INTEGER NOT NULL DEFAULT 86400,  -- seconds, 0 = permanent
    room_locked      INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS jail_records (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id        INTEGER NOT NULL,
    user_id         INTEGER NOT NULL,
    moderator_id    INTEGER NOT NULL,
    reason          TEXT NOT NULL,
    original_roles  TEXT NOT NULL,          -- JSON list of role IDs removed by the bot
    started_at      INTEGER NOT NULL,
    expires_at      INTEGER,                -- NULL = permanent
    active          INTEGER NOT NULL DEFAULT 1,
    released_at     INTEGER,
    released_by     INTEGER,
    release_type    TEXT,                   -- 'manual' or 'expired'
    restore_pending INTEGER NOT NULL DEFAULT 0,  -- released while the member was away
    retry_at        INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_jail
    ON jail_records (guild_id, user_id) WHERE active = 1;
CREATE INDEX IF NOT EXISTS due_jails ON jail_records (active, expires_at);
CREATE TABLE IF NOT EXISTS member_locks (
    guild_id    INTEGER NOT NULL,
    user_id     INTEGER NOT NULL,
    channel_id  INTEGER NOT NULL,
    had_entry   INTEGER NOT NULL,   -- did a member overwrite exist before?
    prior_view  INTEGER,            -- its view_channel value: 1, 0 or NULL
    PRIMARY KEY (guild_id, user_id, channel_id)
);
"""

CONFIG_FIELDS = {
    "staff_role_id", "jail_role_id", "category_id", "room_id",
    "log_channel_id", "default_duration", "room_locked",
}


@dataclass(frozen=True)
class GuildConfig:
    guild_id: int
    staff_role_id: int | None = None
    jail_role_id: int | None = None
    category_id: int | None = None
    room_id: int | None = None
    log_channel_id: int | None = None
    default_duration: int = 86400
    room_locked: int = 0


@dataclass(frozen=True)
class JailRecord:
    id: int
    guild_id: int
    user_id: int
    moderator_id: int
    reason: str
    original_roles: list[int]
    started_at: int
    expires_at: int | None
    active: int
    released_at: int | None
    released_by: int | None
    release_type: str | None
    restore_pending: int
    retry_at: int | None


def _record(row: sqlite3.Row | None) -> JailRecord | None:
    if row is None:
        return None
    data = dict(row)
    data["original_roles"] = json.loads(data["original_roles"])
    return JailRecord(**data)


class Database:
    def __init__(self, path: str) -> None:
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, isolation_level=None)  # autocommit
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        self.conn.close()

    # -- configuration ---------------------------------------------------
    def get_config(self, guild_id: int) -> GuildConfig:
        row = self.conn.execute("SELECT * FROM guild_config WHERE guild_id=?", (guild_id,)).fetchone()
        return GuildConfig(**dict(row)) if row else GuildConfig(guild_id)

    def set_config(self, guild_id: int, **values: int | None) -> None:
        unknown = set(values) - CONFIG_FIELDS
        if unknown:
            raise ValueError(f"Unknown config fields: {unknown}")
        self.conn.execute("INSERT OR IGNORE INTO guild_config (guild_id) VALUES (?)", (guild_id,))
        for key, value in values.items():  # keys are whitelisted above
            self.conn.execute(f"UPDATE guild_config SET {key}=? WHERE guild_id=?", (value, guild_id))

    # -- records ----------------------------------------------------------
    def create_record(self, guild_id: int, user_id: int, moderator_id: int, reason: str,
                      original_roles: list[int], duration: int) -> JailRecord:
        """Raises sqlite3.IntegrityError if the member already has an active jail."""
        now = int(time.time())
        cur = self.conn.execute(
            "INSERT INTO jail_records (guild_id,user_id,moderator_id,reason,original_roles,"
            "started_at,expires_at) VALUES (?,?,?,?,?,?,?)",
            (guild_id, user_id, moderator_id, reason, json.dumps(original_roles),
             now, now + duration if duration else None),
        )
        return self.get_record(cur.lastrowid)

    def delete_record(self, record_id: int) -> None:
        self.conn.execute("DELETE FROM jail_records WHERE id=?", (record_id,))

    def get_record(self, record_id: int) -> JailRecord | None:
        return _record(self.conn.execute("SELECT * FROM jail_records WHERE id=?", (record_id,)).fetchone())

    def active_record(self, guild_id: int, user_id: int) -> JailRecord | None:
        return _record(self.conn.execute(
            "SELECT * FROM jail_records WHERE guild_id=? AND user_id=? AND active=1",
            (guild_id, user_id)).fetchone())

    def active_records(self, guild_id: int) -> list[JailRecord]:
        rows = self.conn.execute(
            "SELECT * FROM jail_records WHERE guild_id=? AND active=1 ORDER BY started_at, id", (guild_id,))
        return [_record(r) for r in rows]

    def history(self, guild_id: int, user_id: int | None = None, limit: int = 200) -> list[JailRecord]:
        sql, args = "SELECT * FROM jail_records WHERE guild_id=?", [guild_id]
        if user_id is not None:
            sql += " AND user_id=?"
            args.append(user_id)
        rows = self.conn.execute(sql + " ORDER BY id DESC LIMIT ?", (*args, limit))
        return [_record(r) for r in rows]

    def due_records(self, now: int) -> list[JailRecord]:
        rows = self.conn.execute(
            "SELECT * FROM jail_records WHERE active=1 AND expires_at IS NOT NULL AND expires_at<=? "
            "AND (retry_at IS NULL OR retry_at<=?) ORDER BY expires_at", (now, now))
        return [_record(r) for r in rows]

    def set_retry(self, record_id: int, retry_at: int) -> None:
        self.conn.execute("UPDATE jail_records SET retry_at=? WHERE id=?", (retry_at, record_id))

    def release(self, record_id: int, released_by: int | None, release_type: str,
                restore_pending: bool) -> None:
        self.conn.execute(
            "UPDATE jail_records SET active=0, released_at=?, released_by=?, release_type=?, "
            "restore_pending=? WHERE id=? AND active=1",
            (int(time.time()), released_by, release_type, int(restore_pending), record_id))

    def pending_restores(self, guild_id: int, user_id: int | None = None) -> list[JailRecord]:
        sql, args = "SELECT * FROM jail_records WHERE guild_id=? AND restore_pending=1", [guild_id]
        if user_id is not None:
            sql += " AND user_id=?"
            args.append(user_id)
        return [_record(r) for r in self.conn.execute(sql, args)]

    def clear_pending(self, record_id: int) -> None:
        self.conn.execute("UPDATE jail_records SET restore_pending=0 WHERE id=?", (record_id,))

    # -- temporary per-member channel denies -------------------------------
    def add_lock(self, guild_id: int, user_id: int, channel_id: int, had_entry: bool,
                 prior_view: bool | None) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO member_locks VALUES (?,?,?,?,?)",
            (guild_id, user_id, channel_id, int(had_entry),
             None if prior_view is None else int(prior_view)))

    def get_locks(self, guild_id: int, user_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM member_locks WHERE guild_id=? AND user_id=?", (guild_id, user_id)).fetchall()

    def remove_lock(self, guild_id: int, user_id: int, channel_id: int) -> None:
        self.conn.execute("DELETE FROM member_locks WHERE guild_id=? AND user_id=? AND channel_id=?",
                          (guild_id, user_id, channel_id))
