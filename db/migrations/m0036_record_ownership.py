"""Record ownership (see CONTEXT.md: Enclosure (Owner), Role; ADR 0065; RHA-132).

Adds `enclosure.owner_user_id`: the Admin or Keeper whose responsibility the Enclosure is. Its
Animals, Plants, Notes, Care Events and Sensors belong to the same Owner through it, so no other
table carries an owner. Every existing Enclosure goes to the install's Admin; with no Admin yet
(an install upgraded before first-run setup), they stay NULL and setup-admin claims them.

Also adds `logged_by_user_id` to every table a person logs into (Care Events, Animal Log, Sheds,
Enclosure Notes, Plant health notes, Manual Sensor readings), so an entry can show who logged it.
Existing rows stay NULL: who logged them was never recorded.
"""
from __future__ import annotations

import sqlite3

LOGGED_BY_TABLES = ("care_event", "animal_log", "shed_log", "enclosure_note", "plant_health_log", "sensor_reading")


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def migrate(conn: sqlite3.Connection) -> None:
    if "owner_user_id" not in _columns(conn, "enclosure"):
        conn.execute("ALTER TABLE enclosure ADD COLUMN owner_user_id INTEGER REFERENCES user(id)")
        print("  [done] enclosure.owner_user_id")
    admin = conn.execute(
        "SELECT id FROM user WHERE role = 'admin' AND is_active = 1 ORDER BY id LIMIT 1"
    ).fetchone()
    if admin is not None:
        n = conn.execute("UPDATE enclosure SET owner_user_id = ? WHERE owner_user_id IS NULL", (admin[0],)).rowcount
        print(f"  [done] {n} Enclosure(s) now owned by the Admin")
    for table in LOGGED_BY_TABLES:
        if "logged_by_user_id" not in _columns(conn, table):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN logged_by_user_id INTEGER REFERENCES user(id)")
    print("  [done] logged_by_user_id on " + ", ".join(LOGGED_BY_TABLES))
