"""Per-keeper Alert topics (see CONTEXT.md: Alert, Account page; ADR 0065; RHA-134).

Adds to `user`:
- ntfy_topic: the account's own ntfy topic. An Enclosure's Alerts go to its Owner's topic; a
  Room's to the Admin's and every keeper's with an Enclosure in it.
- receive_all_alerts: the Admin's "receive every Alert" switch (0/1).

The install-wide app_setting.ntfy_topic becomes the Admin's topic. That column stays in the table,
unused, since SQLite can't drop it without a rebuild; the ntfy server address stays app-wide.
"""
from __future__ import annotations

import sqlite3


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def migrate(conn: sqlite3.Connection) -> None:
    columns = _columns(conn, "user")
    if "ntfy_topic" not in columns:
        conn.execute("ALTER TABLE user ADD COLUMN ntfy_topic TEXT")
    if "receive_all_alerts" not in columns:
        conn.execute("ALTER TABLE user ADD COLUMN receive_all_alerts INTEGER NOT NULL DEFAULT 0")
    print("  [done] user.ntfy_topic, user.receive_all_alerts")
    row = conn.execute("SELECT ntfy_topic FROM app_setting WHERE id = 1").fetchone()
    if row is not None and row[0]:
        n = conn.execute(
            "UPDATE user SET ntfy_topic = ? WHERE role = 'admin' AND is_active = 1 AND ntfy_topic IS NULL",
            (row[0],)).rowcount
        print(f"  [done] install-wide ntfy topic moved to the Admin ({n})")
