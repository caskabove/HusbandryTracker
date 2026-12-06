"""Deletes every saved Tuya Cloud Credential (see ADR 0064): Husbandry Tracker no longer uses a
Tuya developer account, since Tuya keys now arrive only through an imported Key File. An unused
secret on disk is only a liability, so it's removed from both places it may still be: tuya_lan's
plugin_setting rows (ADR 0061), and the legacy app_setting columns m0033 copied them from and left
in place (SQLite can't drop a column without a rebuild, so those are blanked instead).
Known Devices and Plugs set up through the old cloud lookup keep their keys untouched.
"""
from __future__ import annotations

import sqlite3


def migrate(conn: sqlite3.Connection) -> None:
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    removed = 0
    if "plugin_setting" in tables:
        removed = conn.execute(
            "DELETE FROM plugin_setting WHERE plugin = 'tuya_lan' AND key IN ('access_id', 'access_secret', 'api_region')"
        ).rowcount
    print(f"  [done] removed {removed} tuya_lan cloud setting(s)")
    columns = {row[1] for row in conn.execute("PRAGMA table_info(app_setting)")}
    if {"tuya_access_id", "tuya_access_secret"} <= columns:
        conn.execute("UPDATE app_setting SET tuya_access_id = NULL, tuya_access_secret = NULL")
        print("  [done] blanked legacy app_setting Tuya credentials")
