"""Ingest — see CONTEXT.md: Ingest; ADR 0013. The one core process that:

1. Exports each Plugin's Registry (data/registry/<plugin>.json) from the sensor/plug tables, so a
   Plugin never queries the database directly to learn what to watch — plus one Skill-specific
   export, the Husbandry Assistant's snapshot of the collection, recent history and the Knowledge
   Base (see CONTEXT.md: Skill, Husbandry Assistant; ADR 0068).
   Every Registry export, device Plugin or Skill alike, is gated on being an Active Plugin (see
   CONTEXT.md: Active Plugin; ADR 0045/0047) — deactivating one removes its file the same way
   deregistering its last device already did.
2. Drains the Inbox (data/inbox/<kind>/*.json), validating every Plugin Event against
   schemas/plugin_event.schema.json before writing the resulting Reading/Plug State Transition/
   Data Capture/Log Event/Care Event (or a Husbandry Assistant Animal Log/Shed Log/Enclosure
   Note/Manual Sensor Reading), then evaluating Alert Conditions. A device-observation kind
   whose Plugin isn't Active is silently dropped, same as an unregistered device (routine, not
   worth surfacing); a Log Event skips Alert evaluation entirely (it's not about a registered
   Sensor/Plug); a Care Event Plugin Event also skips it, and quarantines — rather than silently
   dropping — on a stale entity reference *or* an inactive Plugin, since it represents a specific,
   human-confirmed action, not a routine poll (see CONTEXT.md: Log Event, Care Event Plugin Event,
   Active Plugin; ADR 0044/0045/0046/0047).
3. Periodically re-evaluates Unreachable for every registered Smart Sensor/Plug, since that
   condition needs to fire even when *nothing* arrives, not just when something does.

Device-observation kinds (sensor_reading/plug_state/plug_telemetry) deliberately contain no
vendor-specific code — resolving one only ever keys off its generic (plugin, external_id) pair,
never a vendor's own field names, and adding a new device Plugin never requires a change here.
The Husbandry Assistant's Registry export and its care_event handling are the one deliberate exception
— see each one's own docstring/comment for why a Skill doesn't fit that same generic shape yet.
"""
from __future__ import annotations

import json
import shutil
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import jsonschema

from active_plugins import read_active_plugins
from assistant_keys import KEY_ROLES
from app_paths import APP_ROOT
from retired_plugins import migrate_retired_plugins, successor
from db.db import backup_database, get_connection, init_db
from ingest import alerts
from schemas.enclosure_types import TARGET_RANGE_METRICS
from schemas.species_profile_kb import PROFILE_CATEGORIES
from web.admin_queries import (
    create_shed_log,
    get_last_feeding_detail,
    log_animal_entry,
    log_enclosure_note,
    log_feeding,
)
from ingest import status_reports
from web import ownership
from web import species_kb_queries as skq
from web.image_storage import IMAGES_DIR
from web.queries import log_care_event, log_reading

INBOX_DIR = APP_ROOT / "data" / "inbox"
REGISTRY_DIR = APP_ROOT / "data" / "registry"
REJECTED_DIR = INBOX_DIR / "_rejected"
SCHEMA_PATH = APP_ROOT / "schemas" / "plugin_event.schema.json"
# The Skill-written kinds (care_event onward) carry a specific, human-confirmed action, so each one
# quarantines rather than silently dropping when it can't be applied — see _apply_event.
SKILL_EVENT_KINDS = ["care_event", "animal_log", "shed_log", "enclosure_note", "manual_reading", "kb_update"]
# The Husbandry Assistant's "I'm in use" sign, for its Assistant Key's "last used" (ADR 0069).
EVENT_KINDS = ["sensor_reading", "plug_state", "plug_telemetry", "log", *SKILL_EVENT_KINDS, "assistant_seen"]

# How far back the Husbandry Assistant's Registry export reaches for history (see
# _export_husbandry_assistant_registry). Long enough for a once-a-week keeper's Reconcile and for
# Check-in's "lately" questions; the latest Care Event of each kind is always included regardless.
ASSISTANT_HISTORY_DAYS = 120

# Check-in's sensor questions ("what's the tub been running at this week?") read a per-day min/avg/
# max of every Sensor's Readings rather than the raw rows: a Smart Sensor can write a row every few
# seconds (see web/queries.py's _sparkline), so a month of raw would be tens of thousands of rows.
# The daily summary scans that month, so it's refreshed at most this often, not on every 5-second
# pass; each Sensor's latest Reading is cheap and stays fresh on every pass.
ASSISTANT_READING_DAYS = 31
ASSISTANT_READING_SUMMARY_REFRESH = timedelta(minutes=10)
_reading_summary_cache: dict = {"at": None, "database": None, "days": [], "latest": {}}

DEFAULT_SCAN_INTERVAL_SECONDS = 5

# See CONTEXT.md: Backup; ADR 0019. BACKUP_REQUEST_PATH is a trigger file — tray/supervisor.py
# touches it when "Back Up Now" is clicked, deliberately never importing db.db itself (matches this
# codebase's existing "each process's own half of a filesystem contract" pattern, e.g. Outbox/
# Command — see web/outbox.py's docstring), so Ingest is still the only process that ever opens the
# database for anything beyond a Supervisor-orchestrated restore's stop-everything file swap.
BACKUP_DIR = APP_ROOT / "data" / "backups"
BACKUP_REQUEST_PATH = APP_ROOT / "data" / "backup_requested"
BACKUP_RETENTION_DAYS = 14
_BACKUP_STEM_FMT = "husbandrytracker-%Y%m%d-%H%M%S"


def _load_validator() -> jsonschema.Draft202012Validator:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    return jsonschema.Draft202012Validator(schema)


def _atomic_write_json(path: Path, data) -> None:
    import os
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + f".tmp-{os.getpid()}")
    tmp_path.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp_path, path)


# The Husbandry Assistant's Registry export (_export_husbandry_assistant_registry) is a Skill's, not
# a device Plugin's — it's never a key in _export_registry()'s entries_by_plugin (no sensor/plug row
# ever references it), so _export_registry()'s own stale-file cleanup below must not treat its file
# as an orphan and delete it out from under that other function. See CONTEXT.md: Plugin Contract.
# (A retired Skill's file, e.g. log_husbandry.json, is not listed, so that cleanup removes it.)
_SKILL_REGISTRY_NAMES = {"husbandry_assistant"}


def _export_registry() -> None:
    """See CONTEXT.md: Registry, Active Plugin; ADR 0013/0045/0047. Groups every Smart Sensor/Plug
    row by its own `plugin` value, whatever that happens to be, but only actually writes a
    Registry file for one that's currently an Active Plugin — a device Plugin referenced by a
    registered device but not (yet, or anymore) Active has its file removed, same treatment as one
    with no devices registered to it at all."""
    active = set(read_active_plugins())
    entries_by_plugin: dict[str, list[dict]] = {}
    with get_connection() as conn:
        for table in ("sensor", "plug"):
            rows = conn.execute(
                f"SELECT plugin, external_id, plugin_config, auto_update_enabled FROM {table} "
                f"WHERE tracking_mode = 'smart' AND plugin IS NOT NULL"
            ).fetchall()
            for row in rows:
                entries_by_plugin.setdefault(row["plugin"], []).append({
                    "external_id": row["external_id"],
                    "plugin_config": json.loads(row["plugin_config"]) if row["plugin_config"] else None,
                    "auto_update_enabled": bool(row["auto_update_enabled"]),
                })

    REGISTRY_DIR.mkdir(parents=True, exist_ok=True)
    existing_files = {p.stem for p in REGISTRY_DIR.glob("*.json")}
    for plugin_name, entries in entries_by_plugin.items():
        if plugin_name in active:
            _atomic_write_json(REGISTRY_DIR / f"{plugin_name}.json", entries)
        else:
            (REGISTRY_DIR / f"{plugin_name}.json").unlink(missing_ok=True)
    for stale in existing_files - entries_by_plugin.keys() - _SKILL_REGISTRY_NAMES:
        (REGISTRY_DIR / f"{stale}.json").unlink(missing_ok=True)


def _export_runtime_settings() -> None:
    """See docs/plugin-standard.md section 6; ADR 0062. A Plugin's background process never reads
    the database, so the manifest settings it marks "runtime": true are copied to
    data/registry/settings/<name>.json while it's Active, and removed when it isn't (or it has
    none saved). Only runtime-marked keys are written, so e.g. tuya_lan's cloud secret, which only
    the web process's Scan needs, never lands on disk outside the database."""
    from web import plugin_catalog  # deferred: keeps the import cheap for tests that don't need it

    active = set(read_active_plugins())
    wanted: dict[str, dict[str, str]] = {}
    with get_connection() as conn:
        for plugin in plugin_catalog.list_plugins():
            keys = [f["key"] for f in plugin.settings if f.get("runtime")]
            if not keys or plugin.name not in active or not plugin.valid:
                continue
            placeholders = ",".join("?" * len(keys))
            rows = conn.execute(
                f"SELECT key, value FROM plugin_setting WHERE plugin = ? AND key IN ({placeholders})",
                (plugin.name, *keys),
            ).fetchall()
            values = {row["key"]: row["value"] for row in rows if row["value"]}
            if values:
                wanted[plugin.name] = values
    # A subfolder, so _export_registry's *.json stale-file cleanup never sees these files.
    settings_dir = REGISTRY_DIR / "settings"
    settings_dir.mkdir(parents=True, exist_ok=True)
    for name, values in wanted.items():
        path = settings_dir / f"{name}.json"
        try:
            if json.loads(path.read_text(encoding="utf-8")) == values:
                continue  # unchanged; skip rewriting it every scan
        except (OSError, json.JSONDecodeError):
            pass
        _atomic_write_json(path, values)
    for path in settings_dir.glob("*.json"):
        if path.stem not in wanted:
            path.unlink(missing_ok=True)


_CARE_KINDS = ("feeding", "watering", "spot_clean", "deep_clean")
_METRICS_BY_COLUMN = {m.reading_column: m for m in TARGET_RANGE_METRICS}


def _c_to_f(value: float | None) -> float | None:
    return None if value is None else round(value * 9 / 5 + 32, 1)


def _export_husbandry_assistant_registry() -> None:
    """See CONTEXT.md: Husbandry Assistant, Skill Ability; ADR 0068. Everything the Husbandry
    Assistant's local MCP server needs to answer and to check before it writes, since it never
    opens the database: the collection (with each Enclosure's Owner, for Assistant Key scoping),
    Care Intervals with the Dashboard's own Care Interval status (computed here with web/status.py,
    so Check-in and the app can't disagree), Manual Sensors with their Target Ranges, every Sensor's
    newest Reading and a per-day summary of its Readings for Check-in (see _assistant_sensors),
    recent history for the Duplicate Check and Day Spread, and the Knowledge Base. ADR 0046 kept
    history out of log_husbandry's export; ADR 0068 reverses that for this Skill only.

    Temperatures are given in °F alongside the stored °C, since °F is what the app shows and what
    a keeper says. Only exported while husbandry_assistant is an Active Plugin."""
    from web.queries import days_since  # deferred: same import-cost reason as _export_runtime_settings
    from web.status import care_interval_status

    path = REGISTRY_DIR / "husbandry_assistant.json"
    if "husbandry_assistant" not in read_active_plugins():
        path.unlink(missing_ok=True)
        return

    since = (datetime.now() - timedelta(days=ASSISTANT_HISTORY_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    with get_connection() as conn:
        rooms = [dict(row) for row in conn.execute("SELECT id, name FROM room ORDER BY name")]

        enclosures = []
        for row in conn.execute("SELECT * FROM enclosure ORDER BY name"):
            care = {}
            for kind in _CARE_KINDS:
                last = conn.execute(
                    "SELECT MAX(occurred_at) AS at FROM care_event WHERE enclosure_id = ? AND kind = ?",
                    (row["id"], kind),
                ).fetchone()["at"]
                interval = row[f"{kind}_interval_days"]
                since_last = days_since(last)
                care[kind] = {
                    "interval_days": interval,
                    "nag_count": row[f"{kind}_nag_count"],
                    "last_at": last,
                    "days_since_last": since_last,
                    "status": care_interval_status(since_last, interval, row[f"{kind}_nag_count"]).value,
                }
            enclosures.append({
                "id": row["id"], "name": row["name"], "room_id": row["room_id"],
                "owner_user_id": row["owner_user_id"], "enclosure_type": row["enclosure_type"],
                "bioactive": bool(row["bioactive"]), "fallback_sensor_id": row["fallback_sensor_id"],
                "care": care,
            })

        animals = [dict(row) for row in conn.execute(
            "SELECT id, name, enclosure_id, species_common, species_scientific, species_profile, sex "
            "FROM animal ORDER BY name"
        )]

        manual_sensors = []
        for row in conn.execute("SELECT * FROM sensor WHERE tracking_mode = 'manual' ORDER BY label"):
            metrics = []
            for metric in TARGET_RANGE_METRICS:
                low, high = row[metric.min_column], row[metric.max_column]
                if low is None and high is None:
                    continue  # a Manual Sensor only logs the metrics it tracks (see CONTEXT.md: Reading)
                if metric.converts_f_c:
                    low, high = _c_to_f(low), _c_to_f(high)
                metrics.append({"key": metric.key, "label": metric.label or metric.key,
                                "unit": metric.unit.strip(), "target_min": low, "target_max": high})
            manual_sensors.append({"id": row["id"], "label": row["label"], "enclosure_id": row["enclosure_id"],
                                   "room_id": row["room_id"], "metrics": metrics})

        # Recent Care Events, plus the latest of each kind per Enclosure however old, so a Day
        # Spread always has its starting point (see CONTEXT.md: Day Spread).
        care_events = [dict(row) for row in conn.execute(
            """SELECT ce.id, ce.enclosure_id, ce.animal_id, ce.kind, ce.occurred_at, ce.note,
                      ce.logged_by_user_id, fd.food, fd.count, fd.prey_state, fd.result
               FROM care_event ce LEFT JOIN feeding_detail fd ON fd.care_event_id = ce.id
               WHERE ce.occurred_at >= ?
                  OR ce.id IN (SELECT id FROM care_event c2
                               WHERE c2.occurred_at = (SELECT MAX(c3.occurred_at) FROM care_event c3
                                                       WHERE c3.enclosure_id = c2.enclosure_id
                                                         AND c3.kind = c2.kind))
               ORDER BY ce.occurred_at""",
            (since,),
        )]
        animal_logs = [dict(row) for row in conn.execute(
            "SELECT id, animal_id, weight_g, length_cm, count, condition, note, occurred_at, logged_by_user_id "
            "FROM animal_log WHERE occurred_at >= ? ORDER BY occurred_at", (since,))]
        shed_logs = [dict(row) for row in conn.execute(
            "SELECT id, animal_id, completeness, stuck_locations, note, occurred_at, logged_by_user_id "
            "FROM shed_log WHERE occurred_at >= ? ORDER BY occurred_at", (since,))]
        enclosure_notes = [dict(row) for row in conn.execute(
            "SELECT id, enclosure_id, note, occurred_at, logged_by_user_id "
            "FROM enclosure_note WHERE occurred_at >= ? ORDER BY occurred_at", (since,))]

        reading_columns = ", ".join(m.reading_column for m in TARGET_RANGE_METRICS)
        manual_readings = []
        for row in conn.execute(
            f"""SELECT r.id, r.sensor_id, r.recorded_at, r.logged_by_user_id, {reading_columns}
                FROM sensor_reading r JOIN sensor s ON s.id = r.sensor_id
                WHERE s.tracking_mode = 'manual' AND r.recorded_at >= ? ORDER BY r.recorded_at""",
            (since,),
        ):
            values = {}
            for column, metric in _METRICS_BY_COLUMN.items():
                if row[column] is not None:
                    values[metric.key] = _c_to_f(row[column]) if metric.converts_f_c else row[column]
            manual_readings.append({"id": row["id"], "sensor_id": row["sensor_id"],
                                    "occurred_at": row["recorded_at"],
                                    "logged_by_user_id": row["logged_by_user_id"], "values": values})

        sensors, reading_days = _assistant_sensors(conn)

        # Only hashes, and only of keys an active Admin or Keeper holds: the MCP server checks a key
        # against these and scopes everything to that account (ADR 0069).
        assistant_keys = [dict(row) for row in conn.execute(
            f"SELECT assistant_key_hash AS key_hash, id AS user_id, username, role FROM user "
            f"WHERE assistant_key_hash IS NOT NULL AND is_active = 1 "
            f"AND role IN ({', '.join('?' for _ in KEY_ROLES)})", KEY_ROLES)]

        knowledge_base = {}
        for category in PROFILE_CATEGORIES:
            columns = ["profile_key", "common_name", "scientific_name", *(f.column for f in category.fields), "notes",
                       "source", "source_at"]
            knowledge_base[category.key] = {
                "label": category.label,
                "fields": [{"column": f.column, "label": f.label, "unit": f.unit, "kind": f.kind}
                           for f in category.fields],
                "rows": [dict(row) for row in conn.execute(
                    f"SELECT {', '.join(columns)} FROM {category.table} ORDER BY sort_order, common_name")],
            }

    _atomic_write_json(path, {
        "schema_version": 1,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "history_days": ASSISTANT_HISTORY_DAYS,
        "rooms": rooms,
        "enclosures": enclosures,
        "animals": animals,
        "manual_sensors": manual_sensors,
        "care_events": care_events,
        "animal_logs": animal_logs,
        "shed_logs": shed_logs,
        "enclosure_notes": enclosure_notes,
        "manual_readings": manual_readings,
        "sensors": sensors,
        "reading_days": reading_days,
        "reading_days_covered": ASSISTANT_READING_DAYS,
        "knowledge_base": knowledge_base,
        "assistant_keys": assistant_keys,
    })


# A Smart Sensor's recorded_at is true UTC (it's the Plugin's observed_at); a Manual Sensor's is the
# local wall-clock time it was logged for (web/queries.py's log_reading). Everything the Husbandry
# Assistant sees is local time, so a Smart Sensor's is converted before it's grouped into days.
def _local_recorded_at_sql(tracking_mode: str) -> str:
    return "datetime(recorded_at, 'localtime')" if tracking_mode == "smart" else "recorded_at"


def _shown_metrics(sensor) -> list:
    """The metrics a Sensor's Reading shows on the Dashboard: temperature and humidity always, plus
    any metric with a Target Range set (the same set web/queries.py's _latest_reading looks up)."""
    return [m for m in TARGET_RANGE_METRICS
            if m.key in ("temperature", "humidity")
            or sensor[m.min_column] is not None or sensor[m.max_column] is not None]


def _assistant_sensors(conn) -> tuple[list[dict], list[dict]]:
    """Every Sensor, Smart and Manual alike, for Check-in, and the per-day summary of its Readings
    (see _assistant_reading_summary). Each Sensor lists the metrics it shows, with its Target Range
    and newest value, in °F for temperature.

    The newest value comes from the Sensor's newest Reading row, read fresh on every pass. A metric
    missing from that row (a Manual Sensor logged temperature only, say) falls back to the cached
    per-metric lookup, which can be up to ASSISTANT_READING_SUMMARY_REFRESH old: looking each one
    up on every 5-second pass could scan a Sensor's whole history for a metric it never reports."""
    rows = [dict(row) for row in conn.execute("SELECT * FROM sensor ORDER BY label")]
    summary = _assistant_reading_summary(conn, rows)
    sensors = []
    for row in rows:
        local = _local_recorded_at_sql(row["tracking_mode"])
        newest = conn.execute(
            f"SELECT *, {local} AS local_at FROM sensor_reading WHERE sensor_id = ? "
            f"ORDER BY recorded_at DESC LIMIT 1",
            (row["id"],),
        ).fetchone()
        metrics = []
        for metric in _shown_metrics(row):
            low, high = row[metric.min_column], row[metric.max_column]
            if newest is not None and newest[metric.reading_column] is not None:
                latest = {"at": newest["local_at"], "value": newest[metric.reading_column]}
            else:
                latest = summary["latest"].get((row["id"], metric.reading_column))
            if latest is None and low is None and high is None:
                continue  # temperature/humidity it has never reported and isn't meant to
            convert = _c_to_f if metric.converts_f_c else (lambda v: v)
            metrics.append({
                "key": metric.key, "label": metric.label or metric.key, "unit": metric.unit.strip(),
                "target_min": convert(low), "target_max": convert(high),
                "latest": None if latest is None else {"at": latest["at"][:16], "value": convert(latest["value"])},
            })
        sensors.append({"id": row["id"], "label": row["label"], "enclosure_id": row["enclosure_id"],
                        "room_id": row["room_id"], "tracking_mode": row["tracking_mode"], "metrics": metrics})
    return sensors, summary["days"]


def _assistant_reading_summary(conn, sensor_rows: list[dict]) -> dict:
    """{"days": per Sensor, per local day, per metric: min, avg, max and how many Readings over the
    last ASSISTANT_READING_DAYS days; "latest": (sensor_id, column) -> each shown metric's newest
    Reading however old}. Cached for ASSISTANT_READING_SUMMARY_REFRESH (see there)."""
    import db.db as db_module  # the module, not DB_PATH itself: tests point it at their own file

    now = datetime.now()
    database = str(db_module.DB_PATH)
    cached_at = _reading_summary_cache["at"]
    if (cached_at is not None and _reading_summary_cache["database"] == database
            and now - cached_at < ASSISTANT_READING_SUMMARY_REFRESH):
        return _reading_summary_cache
    start_day = (now - timedelta(days=ASSISTANT_READING_DAYS)).strftime("%Y-%m-%d")
    # Filter on the raw column so the (sensor_id, recorded_at) index is used; a day's margin covers
    # the UTC offset, and the exact local-day cut is made on the grouped rows below.
    cutoff = (now - timedelta(days=ASSISTANT_READING_DAYS + 1)).strftime("%Y-%m-%d")
    days, latest = [], {}
    for sensor in sensor_rows:
        local = _local_recorded_at_sql(sensor["tracking_mode"])
        metrics = _shown_metrics(sensor)
        for metric in metrics:
            column = metric.reading_column
            found = conn.execute(
                f"SELECT {local} AS at, {column} AS value FROM sensor_reading "
                f"WHERE sensor_id = ? AND {column} IS NOT NULL ORDER BY recorded_at DESC LIMIT 1",
                (sensor["id"],),
            ).fetchone()
            if found is not None:
                latest[(sensor["id"], column)] = {"at": found["at"], "value": found["value"]}
        aggregates = ", ".join(
            f"MIN({m.reading_column}) AS {m.key}_min, AVG({m.reading_column}) AS {m.key}_avg, "
            f"MAX({m.reading_column}) AS {m.key}_max, COUNT({m.reading_column}) AS {m.key}_n"
            for m in metrics)
        for row in conn.execute(
            f"SELECT date({local}) AS day, {aggregates} FROM sensor_reading "
            f"WHERE sensor_id = ? AND recorded_at >= ? GROUP BY day ORDER BY day",
            (sensor["id"], cutoff),
        ):
            if row["day"] < start_day:
                continue
            for m in metrics:
                if not row[f"{m.key}_n"]:
                    continue
                convert = _c_to_f if m.converts_f_c else (lambda v: round(v, 2))
                days.append({"sensor_id": sensor["id"], "day": row["day"], "metric": m.key,
                             "min": convert(row[f"{m.key}_min"]), "avg": convert(row[f"{m.key}_avg"]),
                             "max": convert(row[f"{m.key}_max"]), "count": row[f"{m.key}_n"]})
    _reading_summary_cache.update(at=now, database=database, days=days, latest=latest)
    return _reading_summary_cache


def _quarantine(path: Path, reason: str) -> None:
    dest_dir = REJECTED_DIR / path.parent.name
    dest_dir.mkdir(parents=True, exist_ok=True)
    print(f"[ingest] rejecting {path.name}: {reason}")
    path.replace(dest_dir / path.name)


ASSISTANT_PLUGIN = "husbandry_assistant"


def _assistant_account(event: dict) -> dict:
    """The active Admin or Keeper whose Assistant Key wrote this Husbandry Assistant event (see
    CONTEXT.md: Assistant Key; ADR 0069), checked again here because the key may have been
    regenerated, or the account disabled, since the MCP server checked it. Also checks that account
    may change the record the event names. Raises ValueError (quarantine) otherwise."""
    key_hash = event.get("assistant_key_hash")
    if not key_hash:
        raise ValueError("this Husbandry Assistant event carries no Assistant Key (it was written before "
                         "Assistant Keys, or by hand); connect the AI Assistant with a key from the Account page")
    with get_connection() as conn:
        row = conn.execute(
            f"SELECT * FROM user WHERE assistant_key_hash = ? AND is_active = 1 "
            f"AND role IN ({', '.join('?' for _ in KEY_ROLES)})", (key_hash, *KEY_ROLES)).fetchone()
    if row is None:
        raise ValueError("its Assistant Key is no longer valid (regenerated or removed, or the account was "
                         "disabled)")
    user = dict(row)
    kind, payload = event["kind"], event["payload"]
    if kind == "kb_update" and user["role"] != "admin":
        raise ValueError(f"only the Admin may change the Knowledge Base ({user['username']} is a Keeper)")
    record = None
    if kind in ("care_event", "enclosure_note"):
        record = ("enclosure", payload["enclosure_id"])
    elif kind in ("animal_log", "shed_log"):
        record = ("animal", payload["animal_id"])
    elif kind == "manual_reading":
        record = ("sensor", payload["sensor_id"])
    if record is not None and user["role"] != "admin":
        found = ownership.owners_of(*record)
        # A missing record falls through to the kind's own "does not exist" check.
        if found is not None and (found[1] or user["id"] not in found[0]):
            raise ValueError(f"{user['username']} may not change {record[0]} {record[1]}: it isn't theirs")
    return user


def _touch_assistant_key(user_id: int, app: str | None) -> None:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_connection() as conn:
        conn.execute("UPDATE user SET assistant_key_last_used_at = ? WHERE id = ?", (now, user_id))
        if app is not None:  # which AI Assistant it was (ADR 0070)
            conn.execute("INSERT INTO assistant_app_use (user_id, app, last_used_at) VALUES (?, ?, ?) "
                         "ON CONFLICT (user_id, app) DO UPDATE SET last_used_at = excluded.last_used_at",
                         (user_id, app, now))


def _apply_event(event: dict) -> None:
    """See _apply_plugin_event. A Husbandry Assistant event is first checked against its Assistant
    Key, then applied as that account (logged_by_user_id is theirs, logged_via 'assistant'), and
    the key's "last used" moves on (ADR 0069). An `assistant_seen` event does only the last part:
    the MCP server's sign that it's in use, even when nothing is logged."""
    if event["plugin"] != ASSISTANT_PLUGIN or event["kind"] not in (*SKILL_EVENT_KINDS, "assistant_seen"):
        _apply_plugin_event(event)
        return
    try:
        user = _assistant_account(event)
    except ValueError:
        if event["kind"] == "assistant_seen":
            return  # nothing to keep: a stale key's "in use" sign is just dropped
        raise
    if event["kind"] != "assistant_seen":
        viewer, via = ownership.set_viewer(user), ownership.set_logged_via("assistant")
        try:
            _apply_plugin_event(event)
        finally:
            ownership.reset_logged_via(via)
            ownership.reset_viewer(viewer)
    _touch_assistant_key(user["id"], event.get("assistant_app"))


def _apply_plugin_event(event: dict) -> None:
    """Writes the event's DB row(s) in one short-lived connection, closes it, THEN evaluates Alert
    Conditions — each alerts.py function opens its own connection (see ingest/alerts.py), and this
    app's non-WAL journal mode (ADR 0002) means a same-process connection can't stay open while
    another one writes without hitting "database is locked". Mirrors how the pre-ADR-0013
    collectors always called alerts.* only after their own `with get_connection()` block had
    already closed."""
    plugin = event["plugin"]
    external_id = event["external_id"]
    kind = event["kind"]
    observed_at = event["observed_at"]
    payload = event["payload"]

    # See CONTEXT.md: Active Plugin; ADR 0045/0047. Only the three device-observation kinds are
    # gated here — a device Plugin deactivated mid-flight is the same as it never having watched
    # that device at all, so this is silently dropped exactly like the "not registered" case just
    # below, not quarantined. `log`/`care_event` have their own, kind-specific handling further
    # down (care_event's own Active check raises instead of silently dropping — see its branch).
    if kind in ("sensor_reading", "plug_state", "plug_telemetry") and plugin not in read_active_plugins():
        return

    if kind == "sensor_reading":
        with get_connection() as conn:
            sensor = conn.execute(
                "SELECT id FROM sensor WHERE plugin = ? AND external_id = ? "
                "AND tracking_mode = 'smart' AND auto_update_enabled = 1",
                (plugin, external_id),
            ).fetchone()
            if sensor is None:
                return  # not registered (or paused) — e.g. deregistered after the Plugin last read the Registry
            conn.execute(
                "INSERT INTO sensor_reading (sensor_id, recorded_at, temperature_c, humidity_pct, battery_pct) "
                "VALUES (?, ?, ?, ?, ?)",
                (sensor["id"], observed_at, payload.get("temperature_c"), payload.get("humidity_pct"),
                 payload.get("battery_pct")),
            )
            sensor_id = sensor["id"]
        alerts.evaluate_sensor_out_of_range(sensor_id)
        alerts.evaluate_sensor_unreachable(sensor_id)

    elif kind == "plug_state":
        with get_connection() as conn:
            plug = conn.execute(
                "SELECT id FROM plug WHERE plugin = ? AND external_id = ? "
                "AND tracking_mode = 'smart' AND auto_update_enabled = 1",
                (plugin, external_id),
            ).fetchone()
            if plug is None:
                return
            plug_id = plug["id"]
            is_on = bool(payload["is_on"])
            last = conn.execute(
                "SELECT is_on FROM plug_state_transition WHERE plug_id = ? ORDER BY recorded_at DESC LIMIT 1",
                (plug_id,),
            ).fetchone()
            if last is None or bool(last["is_on"]) != is_on:  # edge-triggered — see CONTEXT.md: Ingest
                conn.execute(
                    "INSERT INTO plug_state_transition (plug_id, recorded_at, is_on) VALUES (?, ?, ?)",
                    (plug_id, observed_at, int(is_on)),
                )
            conn.execute(
                "INSERT INTO plug_last_seen (plug_id, last_seen_at) VALUES (?, ?) "
                "ON CONFLICT(plug_id) DO UPDATE SET last_seen_at = excluded.last_seen_at",
                (plug_id, observed_at),
            )
        alerts.evaluate_plug_unreachable(plug_id)
        alerts.evaluate_plug_zero_power(plug_id)

    elif kind == "plug_telemetry":
        with get_connection() as conn:
            plug = conn.execute(
                "SELECT id FROM plug WHERE plugin = ? AND external_id = ? "
                "AND tracking_mode = 'smart' AND auto_update_enabled = 1",
                (plugin, external_id),
            ).fetchone()
            if plug is None:
                return
            plug_id = plug["id"]
            conn.execute(
                "INSERT INTO plug_reading (plug_id, recorded_at, watts, volts, amps, countdown_seconds) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (plug_id, observed_at, payload.get("watts"), payload.get("volts"), payload.get("amps"),
                 payload.get("countdown_seconds")),
            )
        alerts.evaluate_plug_zero_power(plug_id)

    elif kind == "log":
        # Deliberately no Registry match and no Alert evaluation — a Log Event isn't about a
        # registered Sensor/Plug (see CONTEXT.md: Log Event; ADR 0044), so every well-formed one
        # is written straight through.
        with get_connection() as conn:
            conn.execute(
                "INSERT INTO event_log (source, scope, level, message, data, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (plugin, external_id, payload.get("level", "info"), payload["message"],
                 json.dumps(payload["data"]) if "data" in payload else None, observed_at),
            )

    elif kind == "care_event":
        # See CONTEXT.md: Care Event Plugin Event; ADR 0046. enclosure_id/animal_id are already
        # resolved ids from the Skill's own Registry snapshot (_export_husbandry_assistant_registry) —
        # re-validated here since that snapshot can be stale by the time this file is actually
        # drained (the Skill may have written it while nothing was even running). A mismatch
        # raises ValueError, which _drain_inbox's own try/except already quarantines rather than
        # silently dropping — this is a specific, human-confirmed action, not a routine device
        # poll, so a failure needs to stay visible.
        #
        # occurred_at is deliberately NOT taken from this event's own observed_at (UTC, when the
        # file was written) — care_event.occurred_at is stored as LOCAL wall-clock time (see
        # web/queries.py's _normalize_datetime_local). A backdated event carries the user's own
        # local time in payload.occurred_at (ADR 0068); without one, None lets it default to "now"
        # in the right timezone instead of misinterpreting a UTC stamp as local.
        #
        # Unlike the three device kinds above (silently dropped when their Plugin isn't Active —
        # see this function's own top), a care_event whose Plugin isn't currently Active raises
        # instead, for the same "stay visible" reason as a stale enclosure_id/animal_id below —
        # e.g. the Skill wrote this while Active, then got deactivated before Ingest drained it.
        _require_active(plugin)
        enclosure_id = payload["enclosure_id"]
        animal_id = payload.get("animal_id")
        care_kind = payload["care_kind"]
        note = payload.get("note")
        occurred_at = _checked_occurred_at(payload)

        _require_enclosure(enclosure_id)
        if animal_id is not None:
            _require_animal(animal_id, enclosure_id)

        if care_kind == "feeding":
            food = payload.get("food")
            count = payload.get("count")
            prey_state = payload.get("prey_state")
            result = payload.get("result")
            if food is None or count is None or prey_state is None or result is None:
                # "Repeat last Feeding" fallback — same rule the Log Feeding Dialog's quick-log
                # buttons already use (ADR 0042), applied per-field rather than all-or-nothing,
                # since a sentence often states some Feeding Detail fields but not others.
                last = get_last_feeding_detail(enclosure_id, animal_id)
                if food is None and last is not None:
                    food = last["food"]
                if count is None and last is not None:
                    count = last["count"]
                if prey_state is None:
                    prey_state = last["prey_state"] if last is not None else "frozen_thawed"
                if result is None:
                    result = last["result"] if last is not None else "accepted"
            log_feeding(enclosure_id, note=note, occurred_at=occurred_at, animal_id=animal_id,
                        food=food, count=count, prey_state=prey_state, result=result)
        else:
            log_care_event(enclosure_id, care_kind, note=note, occurred_at=occurred_at, animal_id=animal_id)

    # The Husbandry Assistant's other record kinds (ADR 0068). Same treatment as care_event: an
    # inactive Plugin, a stale id or a bad value raises, so _drain_inbox quarantines it in view.
    # No Alert evaluation, matching the web forms' own hand-logging of these.
    elif kind == "animal_log":
        _require_active(plugin)
        _require_animal(payload["animal_id"])
        log_animal_entry(payload["animal_id"], occurred_at=_checked_occurred_at(payload),
                         weight_g=payload.get("weight_g"), length_cm=payload.get("length_cm"),
                         count=payload.get("count"), condition=payload.get("condition"),
                         note=payload.get("note"))

    elif kind == "shed_log":
        _require_active(plugin)
        _require_animal(payload["animal_id"])
        create_shed_log(payload["animal_id"], payload["completeness"],
                        stuck_locations=payload.get("stuck_locations"), note=payload.get("note"),
                        occurred_at=_checked_occurred_at(payload))

    elif kind == "enclosure_note":
        _require_active(plugin)
        _require_enclosure(payload["enclosure_id"])
        log_enclosure_note(payload["enclosure_id"], payload["note"], occurred_at=_checked_occurred_at(payload))

    elif kind == "manual_reading":
        _require_active(plugin)
        sensor_id = payload["sensor_id"]
        values = payload["values"]
        with get_connection() as conn:
            sensor = conn.execute("SELECT * FROM sensor WHERE id = ?", (sensor_id,)).fetchone()
        if sensor is None:
            raise ValueError(f"Sensor {sensor_id} does not exist")
        if sensor["tracking_mode"] != "manual":
            raise ValueError(f"Sensor {sensor_id} is a Smart Sensor; only a Manual Sensor takes hand-logged Readings")
        for column in values:
            metric = _METRICS_BY_COLUMN[column]
            if sensor[metric.min_column] is None and sensor[metric.max_column] is None:
                raise ValueError(f"Sensor {sensor_id} doesn't track {metric.key} (no Target Range set)")
        log_reading(sensor_id, values, recorded_at=_checked_occurred_at(payload))

    # A Knowledge Base change the Admin accepted through the Husbandry Assistant (RHA-143). Every
    # check (known fields, value types, Source, and that nobody edited the row since the Admin
    # reviewed it) is in apply_assistant_change, which raises so the event is quarantined in view.
    elif kind == "kb_update":
        _require_active(plugin)
        skq.apply_assistant_change(
            payload["category"], payload["values"], payload["source"], profile_key=payload.get("profile_key"),
            expected=payload.get("expected"), common_name=payload.get("common_name"),
            scientific_name=payload.get("scientific_name"))


# A small allowance for clock skew between the machine the AI Assistant wrote on and this one.
_FUTURE_SLACK = timedelta(minutes=5)


def _require_active(plugin: str) -> None:
    # An event a retired Plugin queued before the upgrade (e.g. a log_husbandry care_event still
    # in the Inbox) counts as its successor's, so a confirmed entry isn't quarantined just because
    # the Plugin that wrote it was replaced in the meantime (retired_plugins.py; RHA-140).
    if successor(plugin) not in read_active_plugins():
        raise ValueError(f"{plugin!r} is not an Active Plugin")


def _require_enclosure(enclosure_id: int) -> None:
    with get_connection() as conn:
        if conn.execute("SELECT 1 FROM enclosure WHERE id = ?", (enclosure_id,)).fetchone() is None:
            raise ValueError(f"Enclosure {enclosure_id} does not exist")


def _require_animal(animal_id: int, enclosure_id: int | None = None) -> None:
    with get_connection() as conn:
        row = conn.execute("SELECT enclosure_id FROM animal WHERE id = ?", (animal_id,)).fetchone()
    if row is None:
        raise ValueError(f"Animal {animal_id} does not exist")
    if enclosure_id is not None and row["enclosure_id"] != enclosure_id:
        raise ValueError(f"Animal {animal_id} does not belong to Enclosure {enclosure_id}")


def _checked_occurred_at(payload: dict) -> str | None:
    """The payload's local occurred_at ("YYYY-MM-DD HH:MM", already shape-checked by the schema),
    or None for "now". A real calendar date is required, and never one in the future: the
    Husbandry Assistant only ever records what already happened."""
    value = payload.get("occurred_at")
    if value is None:
        return None
    try:
        when = datetime.strptime(value, "%Y-%m-%d %H:%M")
    except ValueError:
        raise ValueError(f"occurred_at {value!r} is not a real date and time") from None
    if when > datetime.now() + _FUTURE_SLACK:
        raise ValueError(f"occurred_at {value!r} is in the future")
    return value


def _drain_inbox(validator: jsonschema.Draft202012Validator) -> None:
    if not INBOX_DIR.exists():
        return
    for kind in EVENT_KINDS:
        kind_dir = INBOX_DIR / kind
        if not kind_dir.is_dir():
            continue
        for path in sorted(kind_dir.glob("*.json")):
            try:
                event = json.loads(path.read_text(encoding="utf-8"))
                validator.validate(event)
            except json.JSONDecodeError as exc:
                _quarantine(path, f"invalid JSON ({exc})")
                continue
            except jsonschema.ValidationError as exc:
                _quarantine(path, f"schema violation ({exc.message})")
                continue
            try:
                _apply_event(event)
            except Exception as exc:  # a bad/unexpected row shouldn't wedge the whole drain
                _quarantine(path, f"failed to apply ({exc})")
                continue
            path.unlink(missing_ok=True)


def _run_periodic_unreachable_checks() -> None:
    with get_connection() as conn:
        sensor_ids = [row["id"] for row in conn.execute(
            "SELECT id FROM sensor WHERE tracking_mode = 'smart' AND auto_update_enabled = 1"
        )]
        plug_ids = [row["id"] for row in conn.execute(
            "SELECT id FROM plug WHERE tracking_mode = 'smart' AND auto_update_enabled = 1"
        )]
    for sensor_id in sensor_ids:
        alerts.evaluate_sensor_unreachable(sensor_id)
    for plug_id in plug_ids:
        alerts.evaluate_plug_unreachable(plug_id)
    alerts.repeat_urgent_alerts()  # Urgent Alerts' repeats and escalation (RHA-136; ADR 0067)


def _unique_backup_path(reason: str) -> Path:
    """Two backups requested within the same second (e.g. a manual click landing in the same
    second as the daily auto-check) would otherwise collide on filename and silently overwrite
    each other — append -2, -3, ... until the name's actually free."""
    stem = f"{datetime.now().strftime(_BACKUP_STEM_FMT)}-{reason}"
    dest = BACKUP_DIR / f"{stem}.db"
    n = 2
    while dest.exists():
        dest = BACKUP_DIR / f"{stem}-{n}.db"
        n += 1
    return dest


def _images_backup_dir(db_backup_path: Path) -> Path:
    """The Animal/Enclosure Photo folder (see CONTEXT.md: Animal Photo, Enclosure Photo) that goes
    with one particular database backup — named after it (same stem, "-images" suffix) so Restore
    can find the matching photos for whichever .db snapshot was picked, and so pruning an old .db
    backup prunes its photos too."""
    return db_backup_path.with_name(f"{db_backup_path.stem}-images")


def _perform_backup(reason: str) -> None:
    dest = _unique_backup_path(reason)
    try:
        backup_database(dest)
        print(f"[ingest] backup written: {dest.name}")
    except Exception as exc:  # a failed backup shouldn't crash the scan loop
        print(f"[ingest] backup failed: {exc}")
        return
    # Photos live as plain files, not inside the SQLite file backup_database() just snapshotted —
    # see CONTEXT.md: Backup ("the single file that fully recovers a working system") and
    # web/image_storage.py. Copied best-effort right alongside it so a Restore can bring both back
    # together; a failure here doesn't roll back the (already-good) database backup above.
    try:
        if IMAGES_DIR.is_dir() and any(IMAGES_DIR.iterdir()):
            shutil.copytree(IMAGES_DIR, _images_backup_dir(dest))
    except Exception as exc:
        print(f"[ingest] photo backup failed: {exc}")


def _prune_old_backups() -> None:
    cutoff = time.time() - BACKUP_RETENTION_DAYS * 86400
    for path in BACKUP_DIR.glob("husbandrytracker-*.db"):
        if path.stat().st_mtime < cutoff:
            path.unlink(missing_ok=True)
            images_dir = _images_backup_dir(path)
            if images_dir.is_dir():
                shutil.rmtree(images_dir, ignore_errors=True)


def _run_backup_check() -> None:
    """Runs a backup (see CONTEXT.md: Backup; ADR 0019) once a day automatically, plus on-demand
    whenever tray/supervisor.py's "Back Up Now" has touched BACKUP_REQUEST_PATH — checked every scan
    interval, so a manual request lands within one cycle (default 5s)."""
    manual_request = BACKUP_REQUEST_PATH.exists()
    if manual_request:
        BACKUP_REQUEST_PATH.unlink(missing_ok=True)

    today_prefix = f"husbandrytracker-{datetime.now():%Y%m%d}-"
    has_todays_backup = BACKUP_DIR.is_dir() and any(
        p.name.startswith(today_prefix) for p in BACKUP_DIR.glob("*.db")
    )

    if manual_request or not has_todays_backup:
        _perform_backup("manual" if manual_request else "auto")
        _prune_old_backups()


def _run_status_reports() -> None:
    """Status Reports due now (see ingest/status_reports.py; RHA-135). A failure here never stops
    the scan loop."""
    try:
        status_reports.run_due_reports()
    except Exception as exc:  # noqa: BLE001
        print(f"[ingest] status reports failed: {exc!r}")


def _scan_interval_seconds() -> int:
    with get_connection() as conn:
        row = conn.execute("SELECT ingest_scan_interval_seconds FROM app_setting WHERE id = 1").fetchone()
    return row["ingest_scan_interval_seconds"] if row else DEFAULT_SCAN_INTERVAL_SECONDS


def main() -> None:
    init_db()
    # Already done by the Supervisor when it started this; matters when Ingest runs on its own
    # (docker, a dev session). Idempotent either way.
    for notice in migrate_retired_plugins():
        print(f"[ingest] {notice}")
    for kind in EVENT_KINDS:
        (INBOX_DIR / kind).mkdir(parents=True, exist_ok=True)
    REGISTRY_DIR.mkdir(parents=True, exist_ok=True)
    validator = _load_validator()
    print("[ingest] starting...")

    try:
        while True:
            _export_registry()
            _export_husbandry_assistant_registry()
            _export_runtime_settings()
            _drain_inbox(validator)
            _run_periodic_unreachable_checks()
            _run_backup_check()
            _run_status_reports()
            time.sleep(_scan_interval_seconds())
    except KeyboardInterrupt:
        print("\n[ingest] stopping...")


if __name__ == "__main__":
    main()
