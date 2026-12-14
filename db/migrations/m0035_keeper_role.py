"""Renames the "user" Role to "keeper" and leaves exactly one Admin (see CONTEXT.md: Role, User
Account; ADR 0065; RHA-131).

SQLite can't ALTER a CHECK constraint in place, so this rebuilds `user` the same way m0020 rebuilt
feeding_detail: foreign keys off, create user_new with the new CHECK (otherwise identical to the
live schema), copy every row with 'user' mapped to 'keeper', drop the old table, rename, then
verify no foreign key (session, audit_log) is left dangling.

An install may have several Admins from ADR 0058's model; an install now has exactly one. The
earliest-created active Admin stays Admin and every other Admin becomes a Keeper, keeping their
login and history. With no active Admin at all, nothing is demoted (first-run setup handles that).
"""
from __future__ import annotations

import sqlite3

_NEW_USER_TABLE_SQL = """
CREATE TABLE user_new (
    id              INTEGER PRIMARY KEY,
    username        TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash   TEXT NOT NULL,
    role            TEXT NOT NULL CHECK (role IN ('admin', 'keeper')),
    is_active       INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    theme           TEXT
)
"""

_COLUMNS = "id, username, password_hash, role, is_active, created_at, theme"


def _already_renamed(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'user'").fetchone()
    return row is not None and "'keeper'" in row[0]


def migrate(conn: sqlite3.Connection) -> None:
    if not _already_renamed(conn):
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(_NEW_USER_TABLE_SQL)
        conn.execute(
            f"INSERT INTO user_new ({_COLUMNS}) "
            f"SELECT id, username, password_hash, CASE role WHEN 'user' THEN 'keeper' ELSE role END, "
            f"is_active, created_at, theme FROM user"
        )
        conn.execute("DROP TABLE user")
        conn.execute("ALTER TABLE user_new RENAME TO user")
        dangling = conn.execute("PRAGMA foreign_key_check").fetchall()
        if dangling:
            raise RuntimeError(f"Rebuild left dangling foreign keys, aborting: {dangling!r}")
        print("  [done] user.role: 'user' renamed to 'keeper'")
    else:
        print("  [skip] user.role already uses 'keeper'")

    keep = conn.execute(
        "SELECT id FROM user WHERE role = 'admin' AND is_active = 1 ORDER BY created_at, id LIMIT 1"
    ).fetchone()
    if keep is not None:
        demoted = conn.execute(
            "UPDATE user SET role = 'keeper' WHERE role = 'admin' AND id != ?", (keep[0],)
        ).rowcount
        print(f"  [done] one Admin kept; {demoted} other Admin(s) now Keepers")
