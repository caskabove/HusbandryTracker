"""Knowledge Base Source (RHA-143; see CONTEXT.md: Knowledge Base; db/migrations/m0039_kb_source.py):
every row says where its current values came from and when, set by page edits and by the
Husbandry Assistant alike."""
from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path

import pytest
from starlette.requests import Request

import db.db as db_module
from db.migrate import run_migrations
from db.migrations import LATEST_VERSION
from db.migrations.m0039_kb_source import BUILT_IN_PROFILE_KEYS, SEED_SOURCE
from web import admin as admin_routes
from web import species_kb_queries as skq

TODAY = date.today().isoformat()


def _corn(conn) -> sqlite3.Row:
    return conn.execute("SELECT * FROM snake_profile WHERE profile_key = 'corn_snake'").fetchone()


def _form(row: sqlite3.Row, **changes) -> dict:
    values = {c: (None if row[c] is None else str(row[c])) for c in
              ("basking_min_f", "basking_max_f", "cool_min_f", "cool_max_f", "night_min_f", "night_max_f",
               "humidity_min_pct", "humidity_max_pct", "feeding_baby_interval_days", "feeding_adult_interval_days")}
    values.update(changes)
    return values


def test_fresh_install_built_ins_carry_the_seed_document(temp_db):
    corn = _corn(temp_db)
    assert corn["source"] == SEED_SOURCE
    assert corn["source_at"] == TODAY  # created_at is UTC; source_at is the local day
    assert {"corn_snake", "ball_python", "snake_other"} <= BUILT_IN_PROFILE_KEYS


def test_migration_39_gives_existing_rows_a_source(tmp_path: Path, monkeypatch):
    path = tmp_path / "husbandrytracker.db"
    monkeypatch.setattr(db_module, "DB_PATH", path)
    run_migrations()
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("INSERT INTO lizard_profile (profile_key, common_name) VALUES ('my_gecko', 'My Gecko')")
    for table in ("snake_profile", "lizard_profile"):
        conn.execute(f"UPDATE {table} SET source = NULL, source_at = NULL")
    conn.execute("PRAGMA user_version = 38")
    conn.commit()
    conn.close()

    assert run_migrations() == LATEST_VERSION - 38
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    assert _corn(conn)["source"] == SEED_SOURCE
    mine = conn.execute("SELECT source, source_at FROM lizard_profile WHERE profile_key = 'my_gecko'").fetchone()
    assert (mine["source"], mine["source_at"]) == (skq.TOLD_BY_ADMIN, TODAY)
    conn.close()


def test_page_edit_of_a_value_makes_the_source_told_by_admin(temp_db):
    corn = _corn(temp_db)
    skq.update_profile("snake", corn["id"], corn["common_name"], corn["scientific_name"], corn["notes"],
                       _form(corn, basking_max_f="92"), source=corn["source"])
    after = _corn(temp_db)
    assert (after["basking_max_f"], after["source"], after["source_at"]) == (92, skq.TOLD_BY_ADMIN, TODAY)


def test_page_edit_with_a_new_url_keeps_that_url(temp_db):
    corn = _corn(temp_db)
    skq.update_profile("snake", corn["id"], corn["common_name"], corn["scientific_name"], corn["notes"],
                       _form(corn, basking_max_f="92"), source="https://example.org/corn-snake")
    assert _corn(temp_db)["source"] == "https://example.org/corn-snake"


def test_saving_unchanged_leaves_source_alone_and_a_bad_source_is_refused(temp_db):
    corn = _corn(temp_db)
    skq.update_profile("snake", corn["id"], corn["common_name"], corn["scientific_name"], corn["notes"],
                       _form(corn), source=corn["source"])
    assert (_corn(temp_db)["source"], _corn(temp_db)["source_at"]) == (corn["source"], corn["source_at"])
    with pytest.raises(ValueError, match="web address"):
        skq.update_profile("snake", corn["id"], corn["common_name"], None, None, _form(corn), source="a book")


def test_new_row_typed_on_the_page_is_told_by_admin(temp_db):
    skq.create_profile("lizard", "Mourning Gecko", None, None, {"humidity_min_pct": "60"})
    row = temp_db.execute("SELECT source, source_at FROM lizard_profile WHERE common_name = 'Mourning Gecko'").fetchone()
    assert (row["source"], row["source_at"]) == (skq.TOLD_BY_ADMIN, TODAY)


def test_assistant_change_applies_with_source_and_refuses_stale_or_unknown(temp_db):
    url = "https://example.org/corn"
    skq.apply_assistant_change("snake", {"humidity_max_pct": 65}, url, profile_key="corn_snake",
                               expected={"humidity_max_pct": 60})
    corn = _corn(temp_db)
    assert (corn["humidity_max_pct"], corn["source"], corn["source_at"]) == (65, url, TODAY)
    with pytest.raises(ValueError, match="changed since"):  # the Admin was shown 60; it's 65 now
        skq.apply_assistant_change("snake", {"humidity_max_pct": 70}, url, profile_key="corn_snake",
                                   expected={"humidity_max_pct": 60})
    with pytest.raises(ValueError, match="no field"):
        skq.apply_assistant_change("snake", {"basking_temp_f": 90}, url, profile_key="corn_snake")
    with pytest.raises(ValueError, match="above its max"):
        skq.apply_assistant_change("snake", {"basking_min_f": 99}, url, profile_key="corn_snake")


def test_assistant_new_row_and_duplicate_species(temp_db):
    key = skq.apply_assistant_change("lizard", {"humidity_min_pct": 60, "humidity_max_pct": 80}, skq.TOLD_BY_ADMIN,
                                     common_name="Mourning Gecko", scientific_name="Lepidodactylus lugubris")
    row = temp_db.execute("SELECT * FROM lizard_profile WHERE profile_key = ?", (key,)).fetchone()
    assert (row["common_name"], row["humidity_max_pct"], row["source"]) == ("Mourning Gecko", 80, skq.TOLD_BY_ADMIN)
    with pytest.raises(ValueError, match="already in the Snakes"):
        skq.apply_assistant_change("lizard", {"humidity_min_pct": 50}, skq.TOLD_BY_ADMIN, common_name="corn snake")


def test_knowledge_base_page_shows_source_and_date(temp_db):
    from web.main import app
    request = Request({"type": "http", "method": "GET", "path": "/admin/app/knowledge-base", "query_string": b"",
                       "headers": [], "app": app, "root_path": "", "state": {"user": None}})
    html = admin_routes.admin_knowledge_base(request).body.decode("utf-8")
    assert f'name="source" value="{SEED_SOURCE}"' in html
    assert 'class="kb-source-at"' in html
