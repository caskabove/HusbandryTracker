"""Knowledge Base Source (see CONTEXT.md: Knowledge Base; RHA-143).

Adds to each of the 7 Knowledge Base tables:
- source: where the row's current values came from, a URL or "told by Admin".
- source_at: the day (YYYY-MM-DD) it was last set.

Every change sets both from then on, whether made on the Knowledge Base page or through the
Husbandry Assistant (web/species_kb_queries.py). Existing rows are given one now: a built-in
species (one m0024 seeds) gets the seed document, anything an Admin added gets "told by Admin",
each dated the local day the row was created (created_at is UTC). A built-in row an Admin has
since edited can't be told apart, so it gets the seed document too; its next save sets the right
Source.

backfill() is also a seed step (db/migrations/__init__.py's SEEDS), so the built-in rows of a
brand-new database, which skips migrations, get their Source the same way.
"""
from __future__ import annotations

import re
import sqlite3

from db.migrations.m0024_species_profile_kb import SEED_SQL
from schemas.species_profile_kb import PROFILE_CATEGORIES

SEED_SOURCE = "Reptile Care Parameters Knowledge Base (built-in seed data)"
TOLD_BY_ADMIN = "told by Admin"  # same value as web/species_kb_queries.py's TOLD_BY_ADMIN

# Each seeded row starts "    ('<profile_key>', ...".
BUILT_IN_PROFILE_KEYS = frozenset(re.findall(r"^\s+\('([a-z0-9_]+)',", SEED_SQL, flags=re.MULTILINE))


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def backfill(conn: sqlite3.Connection) -> int:
    """Give every row with no Source one. Idempotent: a row that has one is left alone."""
    keys = sorted(BUILT_IN_PROFILE_KEYS)
    placeholders = ", ".join("?" for _ in keys)
    changed = 0
    for category in PROFILE_CATEGORIES:
        changed += conn.execute(
            f"UPDATE {category.table} SET source = ?, source_at = date(created_at, 'localtime') "
            f"WHERE source IS NULL AND profile_key IN ({placeholders})", (SEED_SOURCE, *keys)).rowcount
        changed += conn.execute(
            f"UPDATE {category.table} SET source = ?, source_at = date(created_at, 'localtime') "
            f"WHERE source IS NULL", (TOLD_BY_ADMIN,)).rowcount
    return changed


def migrate(conn: sqlite3.Connection) -> None:
    for category in PROFILE_CATEGORIES:
        columns = _columns(conn, category.table)
        if "source" not in columns:
            conn.execute(f"ALTER TABLE {category.table} ADD COLUMN source TEXT")
        if "source_at" not in columns:
            conn.execute(f"ALTER TABLE {category.table} ADD COLUMN source_at TEXT")
    print("  [done] Knowledge Base source, source_at")
    print(f"  [done] Source given to {backfill(conn)} existing Knowledge Base rows")
