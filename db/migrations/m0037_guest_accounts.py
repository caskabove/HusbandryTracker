"""Guest Accounts (see CONTEXT.md: Guest Account, Role; ADR 0065; RHA-133).

Rebuilds `user` (SQLite can't ALTER a CHECK in place; same steps as m0035) so that:
- role also allows 'guest';
- a guest row points at the Admin or Keeper it belongs to (guest_of_user_id), at most one each;
- guest_mode is 'read_only' or 'editable' (meaningful only on a guest row).

Then gives every Admin and Keeper their Guest Account, off and with no password yet: username
"<owner>-guest" (a number is added in the rare case that name is taken), password_hash "!" (never
matches; the owner sets a real password when turning it on).
"""
from __future__ import annotations

import sqlite3

NO_PASSWORD = "!"

_NEW_USER_TABLE_SQL = """
CREATE TABLE user_new (
    id                INTEGER PRIMARY KEY,
    username          TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash     TEXT NOT NULL,
    role              TEXT NOT NULL CHECK (role IN ('admin', 'keeper', 'guest')),
    is_active         INTEGER NOT NULL DEFAULT 1,
    created_at        TEXT NOT NULL DEFAULT (datetime('now')),
    theme             TEXT,
    guest_of_user_id  INTEGER UNIQUE REFERENCES user(id),
    guest_mode        TEXT NOT NULL DEFAULT 'read_only' CHECK (guest_mode IN ('read_only', 'editable')),
    CHECK ((role = 'guest') = (guest_of_user_id IS NOT NULL))
)
"""

_OLD_COLUMNS = "id, username, password_hash, role, is_active, created_at, theme"


def _has_guests(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'user'").fetchone()
    return row is not None and "'guest'" in row[0]


def guest_username(conn: sqlite3.Connection, owner_username: str) -> str:
    base = f"{owner_username}-guest"
    name, n = base, 2
    while conn.execute("SELECT 1 FROM user WHERE username = ?", (name,)).fetchone():
        name, n = f"{base}{n}", n + 1
    return name


def migrate(conn: sqlite3.Connection) -> None:
    if not _has_guests(conn):
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(_NEW_USER_TABLE_SQL)
        conn.execute(f"INSERT INTO user_new ({_OLD_COLUMNS}) SELECT {_OLD_COLUMNS} FROM user")
        conn.execute("DROP TABLE user")
        conn.execute("ALTER TABLE user_new RENAME TO user")
        dangling = conn.execute("PRAGMA foreign_key_check").fetchall()
        if dangling:
            raise RuntimeError(f"Rebuild left dangling foreign keys, aborting: {dangling!r}")
        print("  [done] user: 'guest' Role, guest_of_user_id, guest_mode")
    else:
        print("  [skip] user already has Guest Accounts")

    owners = conn.execute(
        """SELECT id, username FROM user u WHERE role IN ('admin', 'keeper')
             AND NOT EXISTS (SELECT 1 FROM user g WHERE g.guest_of_user_id = u.id)"""
    ).fetchall()
    for owner_id, owner_username in owners:
        conn.execute(
            "INSERT INTO user (username, password_hash, role, is_active, guest_of_user_id) VALUES (?, ?, 'guest', 0, ?)",
            (guest_username(conn, owner_username), NO_PASSWORD, owner_id),
        )
    print(f"  [done] {len(owners)} Guest Account(s) created, off")
