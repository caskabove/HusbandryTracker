"""Status Reports (see CONTEXT.md: Status Report; ADR 0066; RHA-135).

Adds the install's mail account to app_setting, each account's Status Report settings to user,
and (through schema.sql, replayed after this) the report_time and alert_history tables.
"""
from __future__ import annotations

import sqlite3

APP_SETTING_COLUMNS = (
    ("smtp_host", "TEXT"),
    ("smtp_port", "INTEGER NOT NULL DEFAULT 587"),
    ("smtp_security", "TEXT NOT NULL DEFAULT 'starttls'"),
    ("smtp_username", "TEXT"),
    ("smtp_password", "TEXT"),
    ("smtp_from", "TEXT"),
    ("smtp_last_error", "TEXT"),
    ("smtp_last_error_at", "TEXT"),
)
USER_COLUMNS = (
    ("report_recipients", "TEXT"),
    ("report_paused", "INTEGER NOT NULL DEFAULT 0"),
    ("report_all_enclosures", "INTEGER NOT NULL DEFAULT 0"),
    ("report_window_start", "TEXT"),
    ("report_last_sent_at", "TEXT"),
    ("report_last_error", "TEXT"),
    ("report_last_error_at", "TEXT"),
    ("report_retry_time_id", "INTEGER"),
    ("report_retry_slot", "TEXT"),
    ("report_retry_first_at", "TEXT"),
    ("report_retry_next_at", "TEXT"),
)


def _add(conn: sqlite3.Connection, table: str, columns) -> None:
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    for name, decl in columns:
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def migrate(conn: sqlite3.Connection) -> None:
    _add(conn, "app_setting", APP_SETTING_COLUMNS)
    _add(conn, "user", USER_COLUMNS)
    print("  [done] app_setting smtp_*; user report_*")
