"""Urgent Alerts and Heat Source (see CONTEXT.md: Urgent Alert, Heat Source; ADR 0067; RHA-136).

Adds plug.heat_source and ticks it on existing Plugs by the same guess new Plugs get (the release
notes ask keepers to check them), user.urgent_breaks_dnd, and the repeat/escalation columns on
both Alert state tables.
"""
from __future__ import annotations

import sqlite3

from web.heat_source import guess_heat_source

STATE_COLUMNS = (("urgent", "INTEGER NOT NULL DEFAULT 0"), ("repeats_sent", "INTEGER NOT NULL DEFAULT 0"),
                 ("last_sent_at", "TEXT"), ("escalated", "INTEGER NOT NULL DEFAULT 0"))


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def migrate(conn: sqlite3.Connection) -> None:
    if "heat_source" not in _columns(conn, "plug"):
        conn.execute("ALTER TABLE plug ADD COLUMN heat_source INTEGER NOT NULL DEFAULT 0")
        ticked = 0
        for plug_id, purpose, controller_kind in conn.execute("SELECT id, purpose, controller_kind FROM plug").fetchall():
            if guess_heat_source(purpose, controller_kind):
                conn.execute("UPDATE plug SET heat_source = 1 WHERE id = ?", (plug_id,))
                ticked += 1
        print(f"  [done] plug.heat_source (ticked {ticked} by guess)")
    if "urgent_breaks_dnd" not in _columns(conn, "user"):
        conn.execute("ALTER TABLE user ADD COLUMN urgent_breaks_dnd INTEGER NOT NULL DEFAULT 1")
    for table in ("sensor_alert_state", "plug_alert_state"):
        existing = _columns(conn, table)
        for name, decl in STATE_COLUMNS:
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
    print("  [done] user.urgent_breaks_dnd; Alert state urgent/repeats_sent/last_sent_at/escalated")
