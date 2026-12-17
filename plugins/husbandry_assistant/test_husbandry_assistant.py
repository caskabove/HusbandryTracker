"""Covers the Husbandry Assistant end to end without an AI Assistant: Ingest's Registry export, the
core tools reading it, and each log_* tool's Inbox event being applied by Ingest's own drain. See
CONTEXT.md: Husbandry Assistant, Duplicate Check; ADR 0068.

Run with: pytest plugins/husbandry_assistant
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta

import pytest

from active_plugins import write_active_plugins
from ingest.ingest import (
    _drain_inbox,
    _export_husbandry_assistant_registry,
    _export_registry,
    _load_validator,
)
from plugins.husbandry_assistant import core


@pytest.fixture()
def world(json_dirs, temp_db, active_plugins_path):
    """One Room, one Enclosure (weekly feeding, 3-day watering) with Sam in it, and a Manual Sensor
    tracking temperature and humidity. Exported, so core can read it."""
    write_active_plugins(["husbandry_assistant"])
    conn = temp_db
    conn.execute("INSERT INTO room (name) VALUES ('Reptile Room')")
    room_id = conn.execute("SELECT id FROM room").fetchone()["id"]
    conn.execute("INSERT INTO enclosure (name, room_id, feeding_interval_days, watering_interval_days) "
                 "VALUES ('Sam Tub', ?, 7, 3)", (room_id,))
    enclosure_id = conn.execute("SELECT id FROM enclosure").fetchone()["id"]
    conn.execute("INSERT INTO animal (enclosure_id, name, species_common) VALUES (?, 'Sam', 'Corn Snake')",
                 (enclosure_id,))
    animal_id = conn.execute("SELECT id FROM animal").fetchone()["id"]
    conn.execute("INSERT INTO sensor (enclosure_id, label, tracking_mode, target_temp_min_c, target_temp_max_c, "
                 "target_humidity_min, target_humidity_max) VALUES (?, 'Probe', 'manual', 25, 30, 40, 60)",
                 (enclosure_id,))
    sensor_id = conn.execute("SELECT id FROM sensor").fetchone()["id"]
    conn.commit()
    _export_husbandry_assistant_registry()
    return {"conn": conn, "dirs": json_dirs, "room_id": room_id, "enclosure_id": enclosure_id,
            "animal_id": animal_id, "sensor_id": sensor_id}


def _drain() -> None:
    _drain_inbox(_load_validator())


def _rejected(world) -> list:
    return list(world["dirs"]["rejected"].rglob("*.json")) if world["dirs"]["rejected"].exists() else []


def _days_ago(days: int, hour: int = 14) -> str:
    return (datetime.now() - timedelta(days=days)).replace(hour=hour, minute=0).strftime("%Y-%m-%d %H:%M")


# --- Registry export -----------------------------------------------------------------------------

def test_export_contains_collection_care_status_and_sensor_metrics(world) -> None:
    data = json.loads((world["dirs"]["registry"] / "husbandry_assistant.json").read_text(encoding="utf-8"))
    enclosure = data["enclosures"][0]
    assert enclosure["name"] == "Sam Tub"
    assert enclosure["care"]["feeding"]["interval_days"] == 7
    assert enclosure["care"]["feeding"]["status"] == "unknown"  # never logged
    assert data["animals"][0]["name"] == "Sam"
    metrics = {m["key"]: m for m in data["manual_sensors"][0]["metrics"]}
    assert set(metrics) == {"temperature", "humidity"}
    assert metrics["temperature"]["target_min"] == 77.0  # 25 °C shown as °F
    assert "snake" in data["knowledge_base"]


def test_export_removed_when_not_active_and_kept_by_device_registry_cleanup(world) -> None:
    path = world["dirs"]["registry"] / "husbandry_assistant.json"
    _export_registry()  # device-registry cleanup must not treat a Skill's file as an orphan
    assert path.exists()
    write_active_plugins([])
    _export_husbandry_assistant_registry()
    assert not path.exists()


def test_export_includes_latest_care_event_older_than_history_window(world) -> None:
    old = (datetime.now() - timedelta(days=400)).strftime("%Y-%m-%d %H:%M:%S")
    world["conn"].execute("INSERT INTO care_event (enclosure_id, kind, occurred_at) VALUES (?, 'deep_clean', ?)",
                          (world["enclosure_id"], old))
    world["conn"].commit()
    _export_husbandry_assistant_registry()
    records = core.history("care_event", care_kind="deep_clean")["records"]
    assert [r["occurred_at"] for r in records] == [old]


# --- reads ---------------------------------------------------------------------------------------

def test_find_prefers_exact_match_and_is_case_insensitive(world) -> None:
    result = core.find("sam")
    assert [a["name"] for a in result["animals"]] == ["Sam"]
    assert result["animals"][0]["enclosure"] == "Sam Tub"
    assert [e["name"] for e in core.find("tub")["enclosures"]] == ["Sam Tub"]


def test_care_status_is_recomputed_against_now(world) -> None:
    world["conn"].execute("INSERT INTO care_event (enclosure_id, kind, occurred_at) VALUES (?, 'watering', ?)",
                          (world["enclosure_id"], _days_ago(2) + ":00"))
    world["conn"].commit()
    _export_husbandry_assistant_registry()
    later = datetime.now() + timedelta(days=5)  # the app stopped exporting; status must still move on
    care = core.care_status(world["enclosure_id"], now=later)[0]["care"]["watering"]
    assert care["days_since_last"] == 7
    assert care["status"] == "red"


def test_kb_lookup_finds_seeded_species(world) -> None:
    results = core.kb_lookup("corn snake")
    assert results and results[0]["category"] == "Snakes"
    assert any(v["label"].startswith("Basking") for v in results[0]["values"])


# --- parse_when ----------------------------------------------------------------------------------

def test_parse_when_forms() -> None:
    now = datetime(2026, 12, 13, 18, 0)
    assert core.parse_when(None, now) is None
    assert core.parse_when("now", now) is None
    assert core.parse_when("2026-12-12", now) == datetime(2026, 12, 12, 14, 0)
    assert core.parse_when("2026-12-12 morning", now) == datetime(2026, 12, 12, 8, 0)
    assert core.parse_when("2026-12-12 night", now) == datetime(2026, 12, 12, 20, 0)
    assert core.parse_when("2026-12-12 07:30", now) == datetime(2026, 12, 12, 7, 30)
    with pytest.raises(core.AssistantError, match="future"):
        core.parse_when("2026-12-14", now)
    with pytest.raises(core.AssistantError, match="couldn't read"):
        core.parse_when("last Friday", now)


def test_period_slot_copies_match_web() -> None:
    from web import queries
    assert core.PERIOD_SLOT_ANCHOR_HOURS == dict(queries.PERIOD_SLOTS)
    assert core.PERIOD_SLOT_HOUR_RANGES == queries.PERIOD_SLOT_HOUR_RANGES


def test_reading_columns_match_target_range_metrics() -> None:
    from schemas.enclosure_types import TARGET_RANGE_METRICS
    assert core.READING_COLUMNS == {m.key: m.reading_column for m in TARGET_RANGE_METRICS}


# --- writes round-trip through Ingest ------------------------------------------------------------

def test_unconfirmed_write_queues_nothing(world) -> None:
    with pytest.raises(core.AssistantError, match="confirmed=true"):
        core.log_care_event(world["enclosure_id"], "watering", confirmed=False)
    assert not (world["dirs"]["inbox"] / "care_event").exists()


def test_backdated_spot_feed_round_trip(world) -> None:
    when = _days_ago(1, hour=8)
    core.log_care_event(world["enclosure_id"], "feeding", confirmed=True, when=when.split()[0] + " morning",
                        animal_id=world["animal_id"], food="small rat", count=1, prey_state="frozen_thawed")
    _drain()
    row = world["conn"].execute(
        "SELECT ce.occurred_at, ce.animal_id, fd.food, fd.result FROM care_event ce "
        "JOIN feeding_detail fd ON fd.care_event_id = ce.id").fetchone()
    assert row["occurred_at"] == when + ":00"
    assert row["animal_id"] == world["animal_id"]
    assert row["food"] == "small rat"
    assert row["result"] == "accepted"  # not said: falls back
    assert not _rejected(world)


def test_watering_cannot_be_for_one_animal(world) -> None:
    with pytest.raises(core.AssistantError, match="whole Enclosure"):
        core.log_care_event(world["enclosure_id"], "watering", confirmed=True, animal_id=world["animal_id"])


def test_duplicate_check_blocks_then_allows(world) -> None:
    world["conn"].execute("INSERT INTO care_event (enclosure_id, kind, occurred_at) VALUES (?, 'feeding', ?)",
                          (world["enclosure_id"], _days_ago(1) + ":00"))
    world["conn"].commit()
    _export_husbandry_assistant_registry()
    when = _days_ago(2)  # one day off, inside a weekly Feeding's window
    with pytest.raises(core.AssistantError, match="already logged"):
        core.log_care_event(world["enclosure_id"], "feeding", confirmed=True, when=when)
    core.log_care_event(world["enclosure_id"], "feeding", confirmed=True, when=when, allow_duplicate=True)
    assert len(list((world["dirs"]["inbox"] / "care_event").glob("*.json"))) == 1


def test_duplicate_check_sees_queued_events_and_spares_distant_ones(world) -> None:
    core.log_care_event(world["enclosure_id"], "watering", confirmed=True, when=_days_ago(6))
    assert core.find_duplicates(world["enclosure_id"], "watering", _days_ago(6)), "queued one counts"
    assert core.find_duplicates(world["enclosure_id"], "watering", _days_ago(3)) == []  # 3 days apart


def test_daily_kind_duplicates_by_period_slot(world) -> None:
    world["conn"].execute("UPDATE enclosure SET feeding_interval_days = 1")
    world["conn"].commit()
    _export_husbandry_assistant_registry()
    day = _days_ago(1).split()[0]
    core.log_care_event(world["enclosure_id"], "feeding", confirmed=True, when=f"{day} morning")
    assert core.find_duplicates(world["enclosure_id"], "feeding", f"{day} morning")
    assert core.find_duplicates(world["enclosure_id"], "feeding", f"{day} night") == []


def test_animal_entry_shed_and_note_round_trip(world) -> None:
    core.log_animal_entry(world["animal_id"], confirmed=True, weight_g=412, condition="good")
    core.log_shed(world["animal_id"], "partial", confirmed=True, stuck_locations=["tail_tip"])
    core.log_enclosure_note(world["enclosure_id"], "Moved the hide to the cool side", confirmed=True)
    _drain()
    log = world["conn"].execute("SELECT weight_g, condition FROM animal_log").fetchone()
    assert (log["weight_g"], log["condition"]) == (412, "good")
    assert world["conn"].execute("SELECT stuck_locations FROM shed_log").fetchone()["stuck_locations"] == "tail_tip"
    assert world["conn"].execute("SELECT note FROM enclosure_note").fetchone()["note"].startswith("Moved")
    assert not _rejected(world)


def test_reading_converts_fahrenheit_and_rejects_untracked_metric(world) -> None:
    with pytest.raises(core.AssistantError, match="doesn't track 'ph'"):
        core.log_reading(world["sensor_id"], {"ph": 7.8}, confirmed=True)
    core.log_reading(world["sensor_id"], {"temperature": 84, "humidity": 55}, confirmed=True,
                     when=_days_ago(0, hour=8).split()[0] + " morning")
    _drain()
    row = world["conn"].execute("SELECT temperature_c, humidity_pct FROM sensor_reading").fetchone()
    assert row["temperature_c"] == pytest.approx(28.89)
    assert row["humidity_pct"] == 55


# --- Ingest's own checks (a snapshot can be stale by the time Ingest applies an event) -------------

def _event(kind: str, payload: dict) -> dict:
    return {"schema_version": 1, "plugin": "husbandry_assistant", "kind": kind, "external_id": "app",
            "observed_at": "2026-01-01 00:00:00", "payload": payload}


def _drop(world, kind: str, event: dict) -> None:
    folder = world["dirs"]["inbox"] / kind
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "e.json").write_text(json.dumps(event), encoding="utf-8")


@pytest.mark.parametrize("kind,payload", [
    ("care_event", {"enclosure_id": 1, "care_kind": "watering", "occurred_at": "2999-01-01 08:00"}),
    ("animal_log", {"animal_id": 999, "weight_g": 10}),
    ("enclosure_note", {"enclosure_id": 999, "note": "x"}),
    ("manual_reading", {"sensor_id": 999, "values": {"ph": 7.0}}),
])
def test_ingest_quarantines_future_or_stale(world, kind, payload) -> None:
    _drop(world, kind, _event(kind, payload))
    _drain()
    assert len(_rejected(world)) == 1


def test_ingest_quarantines_reading_for_untracked_metric(world) -> None:
    _drop(world, "manual_reading", _event("manual_reading", {"sensor_id": world["sensor_id"], "values": {"ph": 7.0}}))
    _drain()
    assert len(_rejected(world)) == 1
    assert world["conn"].execute("SELECT COUNT(*) AS n FROM sensor_reading").fetchone()["n"] == 0


def test_ingest_quarantines_when_plugin_inactive(world) -> None:
    core.log_enclosure_note(world["enclosure_id"], "hi", confirmed=True)
    write_active_plugins([])
    _drain()
    assert len(_rejected(world)) == 1


# --- MCP wiring ----------------------------------------------------------------------------------

def test_mcp_server_lists_tools_and_turns_assistant_errors_into_tool_errors(world) -> None:
    from mcp.server.mcpserver.exceptions import ToolError
    from plugins.husbandry_assistant import mcp_server

    names = {tool.name for tool in asyncio.run(mcp_server.server.list_tools())}
    assert {"find", "overview", "care_status", "history", "find_duplicates", "knowledge_base_lookup",
            "log_care_event", "log_animal_entry", "log_shed", "log_enclosure_note", "log_reading"} <= names
    with pytest.raises(ToolError, match="confirmed=true"):
        mcp_server.log_enclosure_note(world["enclosure_id"], "x", confirmed=False)
