"""Assistant Keys (see CONTEXT.md: Assistant Key; ADR 0069; RHA-139).

Adds to `user`:
- assistant_key_hash: the SHA-256 hash of the account's Assistant Key, never the key itself.
- assistant_key_created_at, assistant_key_last_used_at.

Adds `logged_via` to the records the Husbandry Assistant can log (care_event, animal_log, shed_log,
enclosure_note, sensor_reading): 'assistant' when it logged them, so the app can say so.

SQLite can't ADD a UNIQUE column, so the hash's uniqueness comes from an index here; schema.sql
declares it UNIQUE on the column for brand-new databases instead (it can't carry the index, since
it's replayed on databases from before this column existed).
"""
from __future__ import annotations

import sqlite3

LOGGED_TABLES = ("care_event", "animal_log", "shed_log", "enclosure_note", "sensor_reading")


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def migrate(conn: sqlite3.Connection) -> None:
    columns = _columns(conn, "user")
    for column in ("assistant_key_hash", "assistant_key_created_at", "assistant_key_last_used_at"):
        if column not in columns:
            conn.execute(f"ALTER TABLE user ADD COLUMN {column} TEXT")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_user_assistant_key_hash ON user (assistant_key_hash)")
    print("  [done] user.assistant_key_hash, assistant_key_created_at, assistant_key_last_used_at")
    for table in LOGGED_TABLES:
        if "logged_via" not in _columns(conn, table):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN logged_via TEXT")
    print(f"  [done] logged_via on {', '.join(LOGGED_TABLES)}")
