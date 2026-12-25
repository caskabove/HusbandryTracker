"""Which AI Assistant used an Assistant Key, and when (see CONTEXT.md: Connect Your AI Assistant; ADR
0070): one key can be in both Claude Desktop and Claude Code, so the Account page can say which of
them is really working.

Adds the assistant_app_use table, and user.assistant_intro_dismissed: the keeper closed the
Dashboard's "you can now connect Claude" message.
"""
from __future__ import annotations

import sqlite3


def migrate(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS assistant_app_use (
        user_id       INTEGER NOT NULL REFERENCES user(id) ON DELETE CASCADE,
        app           TEXT NOT NULL,
        last_used_at  TEXT NOT NULL,
        PRIMARY KEY (user_id, app)
    )""")
    if "assistant_intro_dismissed" not in {row[1] for row in conn.execute("PRAGMA table_info(user)")}:
        conn.execute("ALTER TABLE user ADD COLUMN assistant_intro_dismissed INTEGER NOT NULL DEFAULT 0")
    print("  [done] assistant_app_use, user.assistant_intro_dismissed")
