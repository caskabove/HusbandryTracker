"""Covers the Husbandry Assistant end to end without an AI Assistant: Ingest's Registry export, the
core tools reading it, and each log_* tool's Inbox event being applied by Ingest's own drain. See
CONTEXT.md: Husbandry Assistant, Duplicate Check; ADR 0068.

Run with: pytest plugins/husbandry_assistant
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

import assistant_keys
from active_plugins import write_active_plugins
from ingest.ingest import (
    _drain_inbox,
    _export_husbandry_assistant_registry,
    _export_registry,
    _load_validator,
)
from plugins.husbandry_assistant import core


ADMIN_KEY = "ht_admin-test-key"


@pytest.fixture()
def world(json_dirs, temp_db, active_plugins_path, monkeypatch):
    """One Room, one Enclosure (weekly feeding, 3-day watering) with Sam in it, and a Manual Sensor
    tracking temperature and humidity. Exported, so core can read it. The AI Assistant is connected
    with the Admin's Assistant Key (ADR 0069)."""
    write_active_plugins(["husbandry_assistant"])
    conn = temp_db
    conn.execute("INSERT INTO user (username, password_hash, role, assistant_key_hash) VALUES ('admin', 'x', 'admin', ?)",
                 (assistant_keys.hash_key(ADMIN_KEY),))
    admin_id = conn.execute("SELECT id FROM user WHERE username = 'admin'").fetchone()["id"]
    monkeypatch.setenv(assistant_keys.ENV_VAR, ADMIN_KEY)
    monkeypatch.setattr(core, "_last_seen", {})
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
            "animal_id": animal_id, "sensor_id": sensor_id, "admin_id": admin_id}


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
    # The app stopped exporting; status must still move on. 15:00 is after the 14:00 watering, so it's
    # 7 whole days whatever time the test runs.
    later = datetime.now().replace(hour=15, minute=0) + timedelta(days=5)
    care = core.care_status(world["enclosure_id"], now=later)[0]["care"]["watering"]
    assert care["days_since_last"] == 7
    assert care["status"] == "red"


# --- Check-in: sensor readings (RHA-141) ---------------------------------------------------------

def _reexport() -> None:
    from ingest import ingest
    ingest._reading_summary_cache["at"] = None  # force the 10-minute summary to recompute
    _export_husbandry_assistant_registry()


def _manual_reading(world, local_at: str, temp_c: float) -> None:
    world["conn"].execute("INSERT INTO sensor_reading (sensor_id, recorded_at, temperature_c) VALUES (?, ?, ?)",
                          (world["sensor_id"], local_at, temp_c))
    world["conn"].commit()


@pytest.fixture()
def gecko_tank(world):
    """A second Enclosure with no Sensor of its own, using the Room's Smart Sensor as its Fallback
    Sensor. The Room Sensor's Readings are stored in UTC, the way a Smart Sensor's are."""
    conn = world["conn"]
    conn.execute("INSERT INTO sensor (room_id, label, tracking_mode, plugin, external_id, target_temp_min_c, "
                 "target_temp_max_c) VALUES (?, 'Room Govee', 'smart', 'govee_ble', 'AA:BB', 18, 24)",
                 (world["room_id"],))
    room_sensor = conn.execute("SELECT id FROM sensor WHERE label = 'Room Govee'").fetchone()["id"]
    conn.execute("INSERT INTO enclosure (name, room_id, fallback_sensor_id) VALUES ('Gecko Tank', ?, ?)",
                 (world["room_id"], room_sensor))
    enclosure_id = conn.execute("SELECT id FROM enclosure WHERE name = 'Gecko Tank'").fetchone()["id"]
    yesterday_noon_local = (datetime.now() - timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
    for minutes, temp_c in ((0, 20.0), (10, 22.0), (20, 30.0)):
        utc = (yesterday_noon_local + timedelta(minutes=minutes)).astimezone(timezone.utc)
        conn.execute("INSERT INTO sensor_reading (sensor_id, recorded_at, temperature_c, humidity_pct) "
                     "VALUES (?, ?, ?, 50)", (room_sensor, utc.strftime("%Y-%m-%d %H:%M:%S"), temp_c))
    conn.commit()
    _reexport()
    return {"enclosure_id": enclosure_id, "sensor_id": room_sensor,
            "day": yesterday_noon_local.date().isoformat(),
            "last_local": (yesterday_noon_local + timedelta(minutes=20)).strftime("%Y-%m-%d %H:%M")}


def test_sensor_readings_summarise_days_and_judge_latest_with_dashboard_rule(world) -> None:
    _manual_reading(world, _days_ago(2) + ":00", 26.0)  # 78.8 °F, inside 77-86
    _manual_reading(world, _days_ago(1) + ":00", 31.0)  # 87.8 °F, above
    _reexport()
    report = core.sensor_readings(enclosure_id=world["enclosure_id"])["sensors"]
    assert [s["label"] for s in report] == ["Probe"]
    temp = next(m for m in report[0]["metrics"] if m["key"] == "temperature")
    assert [d["max"] for d in temp["days"]] == [78.8, 87.8]
    assert temp["latest"] == {"at": _days_ago(1), "value": 87.8, "status": "red"}
    assert temp["period"]["days_outside_target"] == 1
    assert (temp["target_min"], temp["target_max"]) == (77.0, 86.0)
    assert core.sensor_readings(enclosure_id=world["enclosure_id"], days=1)["sensors"][0]["metrics"][0]["days"] == []


def test_sensor_readings_smart_sensor_days_are_local_and_fallback_is_not_judged(world, gecko_tank) -> None:
    report = core.sensor_readings(enclosure_id=gecko_tank["enclosure_id"])["sensors"]
    assert len(report) == 1 and report[0]["fallback_for"] == "Gecko Tank"
    temp = next(m for m in report[0]["metrics"] if m["key"] == "temperature")
    assert [(d["day"], d["min"], d["max"], d["count"]) for d in temp["days"]] == [(gecko_tank["day"], 68.0, 86.0, 3)]
    assert temp["latest"] == {"at": gecko_tank["last_local"], "value": 86.0}  # no status: a Room's range is for people
    assert "target_min" not in temp and "days_outside_target" not in temp["period"]
    # Asked about the Sensor itself, it's judged against its own Target Range like on the Dashboard.
    own = core.sensor_readings(sensor_id=gecko_tank["sensor_id"])["sensors"][0]
    assert next(m for m in own["metrics"] if m["key"] == "temperature")["latest"]["status"] == "red"


def test_find_lists_smart_sensors_for_reading_questions(world, gecko_tank) -> None:
    result = core.find("govee")
    assert result["manual_sensors"] == []  # can't be logged to
    assert [(s["label"], s["tracking_mode"], s["room"]) for s in result["sensors"]] == \
        [("Room Govee", "smart", "Reptile Room")]


def test_latest_reading_is_fresh_between_summary_refreshes(world) -> None:
    _manual_reading(world, _days_ago(1) + ":00", 26.0)
    _reexport()
    _manual_reading(world, _days_ago(0, hour=datetime.now().hour) + ":00", 27.0)
    _export_husbandry_assistant_registry()  # inside the 10-minute window: summary cached
    temp = core.sensor_readings(enclosure_id=world["enclosure_id"])["sensors"][0]["metrics"][0]
    assert temp["latest"]["value"] == 80.6  # newest row, read on every pass
    assert len(temp["days"]) == 1  # today's day not summarised until the next refresh


def test_sensor_readings_enclosure_without_any_sensor(world) -> None:
    world["conn"].execute("INSERT INTO enclosure (name) VALUES ('Empty Tub')")
    world["conn"].commit()
    _reexport()
    empty = core.find("Empty Tub")["enclosures"][0]["id"]
    with pytest.raises(core.AssistantError, match="no Sensor"):
        core.sensor_readings(enclosure_id=empty)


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
    assert {"find", "overview", "care_status", "history", "sensor_readings", "spread_dates", "find_duplicates",
            "knowledge_base_lookup", "knowledge_base_fields", "knowledge_base_change",
            "update_knowledge_base", "log_care_event", "log_animal_entry", "log_shed", "log_enclosure_note", "log_reading"} <= names
    with pytest.raises(ToolError, match="confirmed=true"):
        mcp_server.log_enclosure_note(world["enclosure_id"], "x", confirmed=False)


# --- Reconcile: Day Spread (RHA-142) -------------------------------------------------------------

def _evening() -> datetime:
    return datetime.now().replace(hour=18, minute=0, second=0, microsecond=0)


def _day(offset: int) -> str:
    return (_evening() + timedelta(days=offset)).date().isoformat()


def _care(world, kind: str, offset: int, hour: int = 14) -> None:
    at = (_evening() + timedelta(days=offset)).replace(hour=hour).strftime("%Y-%m-%d %H:%M:%S")
    world["conn"].execute("INSERT INTO care_event (enclosure_id, kind, occurred_at) VALUES (?, ?, ?)",
                          (world["enclosure_id"], kind, at))
    world["conn"].commit()
    _export_husbandry_assistant_registry()


def _whens(result: dict) -> list[tuple[str, bool]]:
    return [(e["when"], e["estimated"]) for e in result["entries"]]


def test_spread_divides_span_since_last_logged_into_count_plus_one(world) -> None:
    _care(world, "watering", -10)
    result = core.spread_dates(4, world["enclosure_id"], "watering", now=_evening())
    assert _whens(result) == [(f"{_day(d)} afternoon", True) for d in (-8, -6, -4, -2)]
    assert "last watering logged" in result["basis"]
    assert "interval_note" not in result  # every 2 days against a 3-day interval: close enough


def test_spread_fills_around_pinned_dates(world) -> None:
    _care(world, "feeding", -14)
    result = core.spread_dates(1, world["enclosure_id"], "feeding", pinned=[_day(-3)], now=_evening())
    # The 11-day gap before the pin is wider than the 3 days after it, so the estimate goes there.
    assert _whens(result) == [(f"{_day(-8)} afternoon", True), (f"{_day(-3)} 14:00", False)]


def test_spread_with_nothing_logged_steps_back_at_care_interval(world) -> None:
    result = core.spread_dates(2, world["enclosure_id"], "watering", now=_evening())
    assert _whens(result) == [(f"{_day(-6)} afternoon", True), (f"{_day(-3)} afternoon", True)]
    assert "no watering is logged yet" in result["basis"]


def test_fuzzy_span_lands_one_event_at_its_middle_and_works_for_readings(world) -> None:
    result = core.spread_dates(1, span_from=_day(-13), span_to=_day(-7), now=_evening())
    assert _whens(result) == [(f"{_day(-10)} afternoon", True)]
    with pytest.raises(core.AssistantError, match="span"):
        core.spread_dates(2, now=_evening())  # not a Care Event, no span: nothing to go by


def test_spread_never_lands_on_today_unless_asked(world) -> None:
    _care(world, "watering", -1)
    with pytest.raises(core.AssistantError, match="no day left"):
        core.spread_dates(1, world["enclosure_id"], "watering", now=_evening())
    result = core.spread_dates(1, world["enclosure_id"], "watering", include_today=True, now=_evening())
    assert _whens(result) == [(f"{_day(0)} afternoon", True)]


def test_crowded_day_uses_slot_spread_and_more_than_three_is_refused(world) -> None:
    _care(world, "watering", -2)
    result = core.spread_dates(3, world["enclosure_id"], "watering", now=_evening())
    assert [e["when"] for e in result["entries"]] == [f"{_day(-1)} {s}" for s in ("morning", "afternoon", "night")]
    with pytest.raises(core.AssistantError, match="more than one per Period Slot"):
        core.spread_dates(4, world["enclosure_id"], "watering", now=_evening())


def test_spread_flags_duplicates_and_far_off_interval(world) -> None:
    _care(world, "feeding", -30)
    _care(world, "watering", -5)
    span = core.spread_dates(1, world["enclosure_id"], "watering", span_from=_day(-6), span_to=_day(-4),
                             now=_evening())
    assert span["entries"][0]["possible_duplicates"][0]["occurred_at"].startswith(_day(-5))
    lonely = core.spread_dates(1, world["enclosure_id"], "feeding", now=_evening())
    assert lonely["entries"][0]["when"] == f"{_day(-15)} afternoon"
    assert "Care Interval of 7" in lonely["interval_note"]  # ~15 days apart: mentioned, not refused


def test_spread_estimate_round_trips_through_log_care_event(world) -> None:
    _care(world, "watering", -10)
    when = core.spread_dates(1, world["enclosure_id"], "watering")["entries"][0]["when"]
    core.log_care_event(world["enclosure_id"], "watering", confirmed=True, when=when)
    _drain()
    stored = world["conn"].execute(
        "SELECT occurred_at FROM care_event WHERE kind = 'watering' ORDER BY occurred_at DESC LIMIT 1").fetchone()
    assert stored["occurred_at"].startswith(when.split()[0] + " 14:00")


# --- Knowledge Base ability (RHA-143) ------------------------------------------------------------

def test_kb_lookup_gives_source_and_your_setup(world) -> None:
    corn = core.kb_lookup("corn snake")[0]
    assert (corn["category_key"], corn["profile_key"]) == ("snake", "corn_snake")
    assert corn["source"].startswith("Reptile Care Parameters Knowledge Base") and corn["source_at"]
    assert any(v["field"] == "humidity_max_pct" for v in corn["values"])
    setup = corn["your_setup"]
    assert [(s["animal"], s["enclosure"]) for s in setup] == [("Sam", "Sam Tub")]  # same common name
    assert setup[0]["care_interval_days"]["feeding"] == 7
    ranges = {r["metric"]: (r["min"], r["max"]) for r in setup[0]["sensors"][0]["target_ranges"]}
    assert ranges["Temperature"] == (77.0, 86.0)


def test_knowledge_base_change_lays_out_fields_and_refuses_what_the_kb_lacks(world) -> None:
    change = core.knowledge_base_change("snake", {"humidity_max_pct": 65, "basking_max_f": 90},
                                        "https://example.org/corn", profile_key="corn_snake")
    by_field = {c["field"]: c for c in change["changes"]}
    assert (by_field["humidity_max_pct"]["current"], by_field["humidity_max_pct"]["changed"]) == (60, True)
    assert by_field["basking_max_f"]["changed"] is False  # already 90
    with pytest.raises(core.AssistantError, match="no field"):
        core.knowledge_base_change("snake", {"warm_side_f": 90}, "https://example.org", profile_key="corn_snake")
    with pytest.raises(core.AssistantError, match="web address"):
        core.knowledge_base_change("snake", {"humidity_max_pct": 65}, "a forum post", profile_key="corn_snake")
    with pytest.raises(core.AssistantError, match="already in the Snakes"):
        core.knowledge_base_change("lizard", {"humidity_max_pct": 65}, "told by admin", common_name="Corn Snake")


def test_update_knowledge_base_round_trips_through_ingest(world) -> None:
    with pytest.raises(core.AssistantError, match="confirmed=true"):
        core.update_knowledge_base("snake", {"humidity_max_pct": 65}, "https://example.org/corn", False,
                                   profile_key="corn_snake")
    core.update_knowledge_base("snake", {"humidity_max_pct": 65, "basking_max_f": 90}, "https://example.org/corn",
                               True, profile_key="corn_snake")
    core.update_knowledge_base("lizard", {"humidity_min_pct": 60}, "told by Admin", True,
                               common_name="Mourning Gecko", scientific_name="Lepidodactylus lugubris")
    _drain()
    assert _rejected(world) == []
    corn = world["conn"].execute("SELECT humidity_max_pct, source FROM snake_profile "
                                 "WHERE profile_key = 'corn_snake'").fetchone()
    assert (corn["humidity_max_pct"], corn["source"]) == (65, "https://example.org/corn")
    gecko = world["conn"].execute("SELECT humidity_min_pct, source FROM lizard_profile "
                                  "WHERE common_name = 'Mourning Gecko'").fetchone()
    assert (gecko["humidity_min_pct"], gecko["source"]) == (60, "told by Admin")


def test_update_knowledge_base_is_quarantined_if_edited_since_review(world) -> None:
    core.update_knowledge_base("snake", {"humidity_max_pct": 65}, "https://example.org/corn", True,
                               profile_key="corn_snake")
    world["conn"].execute("UPDATE snake_profile SET humidity_max_pct = 55 WHERE profile_key = 'corn_snake'")
    world["conn"].commit()  # the Admin edited it on the page before Ingest ran
    _drain()
    assert len(_rejected(world)) == 1
    assert world["conn"].execute("SELECT humidity_max_pct FROM snake_profile "
                                 "WHERE profile_key = 'corn_snake'").fetchone()[0] == 55
