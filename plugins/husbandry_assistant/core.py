"""The Husbandry Assistant's logic, kept apart from the MCP wiring (mcp_server.py) so it can be
tested without an AI Assistant. See CONTEXT.md: Husbandry Assistant, Skill Ability, Duplicate
Check, Estimate when never what; ADR 0068.

Like every Plugin, this never opens the database. Reads come from the Registry snapshot Ingest
exports (data/registry/husbandry_assistant.json); writes are Plugin Events dropped into the Inbox
for Ingest to re-check and apply, so they still land if Husbandry Tracker is stopped right now.

Everything a tool returns is plain JSON-ready data. A problem the AI Assistant should relay to the
user (an unknown id, an unconfirmed write, a likely duplicate) raises AssistantError with a message
written for that.
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta

import assistant_keys
import plugins.common as common
from web.status import care_interval_status, target_range_status

PLUGIN = "husbandry_assistant"

CARE_KINDS = ("feeding", "watering", "spot_clean", "deep_clean")
RECORD_TYPES = ("care_event", "animal_log", "shed_log", "enclosure_note", "manual_reading")

# Period Slots (see CONTEXT.md: Period Slot). Copies of web/queries.py's PERIOD_SLOTS and
# PERIOD_SLOT_HOUR_RANGES, since importing web.queries would pull in the database layer; a test
# keeps the two in step.
PERIOD_SLOT_ANCHOR_HOURS = {"morning": 8, "afternoon": 14, "night": 20}
PERIOD_SLOT_HOUR_RANGES = (("morning", 0, 11), ("afternoon", 12, 17), ("night", 18, 23))

# Metric key -> sensor_reading column. Temperature is said and shown in °F but stored in °C.
READING_COLUMNS = {
    "temperature": "temperature_c", "humidity": "humidity_pct", "uvb": "uvb_index", "ph": "ph",
    "alkalinity": "alkalinity_dkh", "tds": "tds_ppm", "nitrate": "nitrate_ppm",
    "specific_gravity": "specific_gravity", "salinity": "salinity_ppm", "calcium": "calcium_ppm",
    "magnesium": "magnesium_ppm", "phosphate": "phosphate_ppm",
}

SHED_STUCK_LOCATION_CODES = ("eye_caps", "tail_tip", "toes")

# Duplicate Window (see CONTEXT.md: Duplicate Check): a quarter of the Care Interval either side,
# but never narrower than half a day. A kind done daily or more often is judged by Period Slot
# instead: same day, same slot.
DUPLICATE_WINDOW_FRACTION = 0.25
DUPLICATE_WINDOW_MIN = timedelta(hours=12)

# log_husbandry is retired (RHA-140), but a Care Event it queued before the upgrade can still be
# waiting in the Inbox, and Ingest still applies it (retired_plugins.successor), so it counts.
_PENDING_SKILLS = ("husbandry_assistant", "log_husbandry")


class AssistantError(Exception):
    """A problem to tell the user about, in words they can act on."""


# --- the snapshot --------------------------------------------------------------------------------

def _read_snapshot() -> dict:
    path = common.REGISTRY_DIR / f"{PLUGIN}.json"
    if not path.exists():
        raise AssistantError(
            "Husbandry Tracker hasn't shared its records with the Husbandry Assistant yet. Make sure "
            "the Husbandry Assistant is activated (App Admin > Plugins) and Husbandry Tracker has "
            "been running for a few seconds since."
        )
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:  # caught mid-write; Ingest writes atomically, so just retry
        return json.loads(path.read_text(encoding="utf-8"))


def _account(snap: dict) -> dict:
    """The Admin or Keeper whose Assistant Key this AI Assistant connected with (see CONTEXT.md:
    Assistant Key; ADR 0069), from the key hashes Ingest exports."""
    key = os.environ.get(assistant_keys.ENV_VAR, "").strip()
    if not key:
        raise AssistantError(
            "This AI Assistant isn't connected with an Assistant Key. On Husbandry Tracker's Account "
            "page, open Connect Your AI Assistant, generate a key, and use the connection setup shown "
            "there."
        )
    key_hash = assistant_keys.hash_key(key)
    for account in snap.get("assistant_keys", []):
        if account["key_hash"] == key_hash:
            return account
    raise AssistantError(
        "Husbandry Tracker doesn't recognise this Assistant Key. It may have been regenerated or "
        "removed on the Account page, or the account disabled. If you've only just generated it, "
        "wait a few seconds for Husbandry Tracker to share it, then try again."
    )


def _scoped(snap: dict, account: dict) -> dict:
    """The snapshot as this account may see it, by ADR 0065's rules. The Admin sees everything. A
    Keeper sees their own Enclosures with their Animals, Sensors and history, plus the Rooms holding
    one of them and those Rooms' Sensors (read-only: a Room's Manual Sensors aren't theirs to log
    to). The Knowledge Base is shared."""
    scoped = {k: v for k, v in snap.items() if k != "assistant_keys"}
    scoped["viewer"] = {"username": account["username"], "role": account["role"]}
    scoped["_key_hash"] = account["key_hash"]
    if account["role"] == "admin":
        return scoped
    enclosures = [e for e in snap["enclosures"] if e.get("owner_user_id") == account["user_id"]]
    enclosure_ids = {e["id"] for e in enclosures}
    room_ids = {e["room_id"] for e in enclosures if e["room_id"] is not None}
    animals = [a for a in snap["animals"] if a["enclosure_id"] in enclosure_ids]
    animal_ids = {a["id"] for a in animals}
    # Plus each Enclosure's Fallback Sensor, which its Check-in reads from (also read-only).
    fallback_ids = {e["fallback_sensor_id"] for e in enclosures if e.get("fallback_sensor_id")}
    sensors = [s for s in snap.get("sensors", [])
               if s["enclosure_id"] in enclosure_ids or s["id"] in fallback_ids
               or (s["enclosure_id"] is None and s["room_id"] in room_ids)]
    sensor_ids = {s["id"] for s in sensors}
    scoped.update(
        rooms=[r for r in snap["rooms"] if r["id"] in room_ids],
        enclosures=enclosures,
        animals=animals,
        manual_sensors=[s for s in snap["manual_sensors"] if s["enclosure_id"] in enclosure_ids],
        sensors=sensors,
        care_events=[c for c in snap["care_events"] if c["enclosure_id"] in enclosure_ids],
        enclosure_notes=[n for n in snap["enclosure_notes"] if n["enclosure_id"] in enclosure_ids],
        animal_logs=[r for r in snap["animal_logs"] if r["animal_id"] in animal_ids],
        shed_logs=[r for r in snap["shed_logs"] if r["animal_id"] in animal_ids],
        manual_readings=[r for r in snap["manual_readings"] if r["sensor_id"] in sensor_ids],
        reading_days=[r for r in snap.get("reading_days", []) if r["sensor_id"] in sensor_ids],
    )
    return scoped


# The MCP server's "I'm in use" sign, for the key's "last used" on the Account page (ADR 0069): at
# most this often, so a chat full of tool calls doesn't fill the Inbox.
SEEN_EVERY = timedelta(minutes=10)
_last_seen: dict[str, datetime] = {}


def _app() -> str | None:
    """Which AI Assistant this connection is in (ADR 0070); None if its setup is from before that."""
    app = os.environ.get(assistant_keys.APP_ENV_VAR, "").strip()
    return app if app in assistant_keys.APPS else None


def _mark_seen(key_hash: str) -> None:
    now = datetime.now()
    if key_hash in _last_seen and now - _last_seen[key_hash] < SEEN_EVERY:
        return
    _last_seen[key_hash] = now
    try:
        common.write_event(PLUGIN, "assistant", "assistant_seen", {}, assistant_key_hash=key_hash,
                           assistant_app=_app())
    except OSError:
        pass  # "last used" is a nicety; never fail a question over it


def load_snapshot() -> dict:
    """The Registry snapshot, scoped to the account whose Assistant Key this AI Assistant connected
    with. Every tool reads through this, so none can see past that account."""
    snap = _read_snapshot()
    account = _account(snap)
    _mark_seen(account["key_hash"])
    return _scoped(snap, account)


def _write(snap: dict, external_id: str, kind: str, payload: dict) -> None:
    """Every event carries the key's hash, so Ingest can check it again (ADR 0069)."""
    common.write_event(PLUGIN, external_id, kind, payload, assistant_key_hash=snap["_key_hash"], assistant_app=_app())


def _require_admin(snap: dict) -> None:
    if snap["viewer"]["role"] != "admin":
        raise AssistantError("Only the Admin can change the Knowledge Base. Tell the user to ask the Admin.")


def _by_id(rows: list[dict], row_id: int, what: str) -> dict:
    for row in rows:
        if row["id"] == row_id:
            return row
    raise AssistantError(f"There's no {what} with id {row_id}. Use find to look it up by name.")


def _enclosure(snap: dict, enclosure_id: int) -> dict:
    return _by_id(snap["enclosures"], enclosure_id, "Enclosure")


def _animal(snap: dict, animal_id: int) -> dict:
    return _by_id(snap["animals"], animal_id, "Animal")


def _sensor(snap: dict, sensor_id: int) -> dict:
    return _by_id(snap["manual_sensors"], sensor_id, "Manual Sensor")


def _names(snap: dict) -> tuple[dict[int, str], dict[int, str], dict[int, str]]:
    return ({r["id"]: r["name"] for r in snap["rooms"]},
            {e["id"]: e["name"] for e in snap["enclosures"]},
            {a["id"]: a["name"] for a in snap["animals"]})


# --- time ----------------------------------------------------------------------------------------

def period_slot_for_hour(hour: int) -> str:
    for name, low, high in PERIOD_SLOT_HOUR_RANGES:
        if low <= hour <= high:
            return name
    raise ValueError(hour)


def parse_when(value: str | None, now: datetime | None = None) -> datetime | None:
    """When something happened, from what the AI Assistant passes: None/"now" for now,
    "YYYY-MM-DD HH:MM" for an exact time, "YYYY-MM-DD morning|afternoon|night" for a Period Slot,
    or a bare "YYYY-MM-DD", which lands at Afternoon (see CONTEXT.md: Slot Spread). Local time.
    Returns None for now. Never accepts the future."""
    now = now or datetime.now()
    if value is None or value.strip().lower() in ("", "now"):
        return None
    text = value.strip()
    parts = text.split()
    try:
        if len(parts) == 1:
            when = datetime.combine(date.fromisoformat(parts[0]), datetime.min.time()).replace(
                hour=PERIOD_SLOT_ANCHOR_HOURS["afternoon"])
        elif len(parts) == 2 and parts[1].lower() in PERIOD_SLOT_ANCHOR_HOURS:
            when = datetime.combine(date.fromisoformat(parts[0]), datetime.min.time()).replace(
                hour=PERIOD_SLOT_ANCHOR_HOURS[parts[1].lower()])
        else:
            when = datetime.strptime(text, "%Y-%m-%d %H:%M")
    except ValueError:
        raise AssistantError(
            f"I couldn't read the time {value!r}. Use \"YYYY-MM-DD HH:MM\", \"YYYY-MM-DD morning\" "
            "(or afternoon/night), a bare \"YYYY-MM-DD\", or \"now\"."
        ) from None
    if when > now + timedelta(minutes=5):
        raise AssistantError(f"{text} is in the future. Only care that already happened can be logged.")
    return when


def _fmt(when: datetime | None) -> str | None:
    return None if when is None else when.strftime("%Y-%m-%d %H:%M")


def _parse_stored(value: str) -> datetime:
    return datetime.strptime(value[:16], "%Y-%m-%d %H:%M")


# --- reads ---------------------------------------------------------------------------------------

def find(name: str) -> dict:
    """Rooms, Enclosures, Animals and Manual Sensors matching a name, case-insensitive. Exact
    matches win; with none, anything containing the text. Never guesses between several."""
    snap = load_snapshot()
    rooms, enclosures, _ = _names(snap)
    needle = name.strip().lower()

    def match(rows: list[dict], key: str) -> list[dict]:
        exact = [r for r in rows if (r.get(key) or "").lower() == needle]
        return exact or [r for r in rows if needle and needle in (r.get(key) or "").lower()]

    return {
        "rooms": [{"id": r["id"], "name": r["name"]} for r in match(snap["rooms"], "name")],
        "enclosures": [{"id": e["id"], "name": e["name"], "room": rooms.get(e["room_id"])}
                       for e in match(snap["enclosures"], "name")],
        "animals": [{"id": a["id"], "name": a["name"], "species": a["species_common"],
                     "enclosure_id": a["enclosure_id"], "enclosure": enclosures.get(a["enclosure_id"])}
                    for a in match(snap["animals"], "name")],
        "manual_sensors": [{"id": s["id"], "label": s["label"], "enclosure_id": s["enclosure_id"],
                            "enclosure": enclosures.get(s["enclosure_id"]), "room": rooms.get(s["room_id"])}
                           for s in match(snap["manual_sensors"], "label")],
        # Every Sensor, Smart ones too, for reading questions (sensor_readings); only a Manual
        # Sensor above can be logged to.
        "sensors": [{"id": s["id"], "label": s["label"], "tracking_mode": s["tracking_mode"],
                     "enclosure": enclosures.get(s["enclosure_id"]), "room": rooms.get(s["room_id"])}
                    for s in match(snap.get("sensors", []), "label")],
    }


def _live_care(enclosure: dict, now: datetime) -> dict:
    """Care Interval status recomputed against the current time with the Dashboard's own rule, so
    the answer stays right even if Husbandry Tracker stopped exporting a while ago."""
    result = {}
    for kind, care in enclosure["care"].items():
        days = None if care["last_at"] is None else (now - datetime.fromisoformat(care["last_at"])).days
        result[kind] = {
            "interval_days": care["interval_days"],
            "last_at": care["last_at"],
            "days_since_last": days,
            "status": care_interval_status(days, care["interval_days"], care.get("nag_count", 0)).value,
        }
    return result


def overview(now: datetime | None = None) -> dict:
    """The whole collection at a glance: each Enclosure with its Animals, Manual Sensors and Care
    Interval status (green/yellow/red/unknown, same as the Dashboard)."""
    snap = load_snapshot()
    now = now or datetime.now()
    rooms, _, _ = _names(snap)
    return {
        "as_of": snap["generated_at"],
        "connected_as": snap["viewer"],
        "enclosures": [{
            "id": e["id"], "name": e["name"], "room": rooms.get(e["room_id"]),
            "enclosure_type": e["enclosure_type"], "bioactive": e["bioactive"],
            "animals": [{"id": a["id"], "name": a["name"], "species": a["species_common"], "sex": a["sex"]}
                        for a in snap["animals"] if a["enclosure_id"] == e["id"]],
            "manual_sensors": [{"id": s["id"], "label": s["label"], "metrics": s["metrics"]}
                               for s in snap["manual_sensors"] if s["enclosure_id"] == e["id"]],
            "care": _live_care(e, now),
        } for e in snap["enclosures"]],
    }


def care_status(enclosure_id: int | None = None, now: datetime | None = None) -> list[dict]:
    """Care Interval status per Enclosure (or one Enclosure): days since each kind was last done,
    and whether it's green, yellow, red, or unknown (never logged)."""
    snap = load_snapshot()
    now = now or datetime.now()
    enclosures = [_enclosure(snap, enclosure_id)] if enclosure_id is not None else snap["enclosures"]
    return [{"enclosure_id": e["id"], "enclosure": e["name"], "care": _live_care(e, now)} for e in enclosures]


def history(record_type: str = "care_event", enclosure_id: int | None = None, animal_id: int | None = None,
            care_kind: str | None = None, since: str | None = None, limit: int = 50) -> dict:
    """Logged records, newest first. record_type is one of care_event, animal_log, shed_log,
    enclosure_note, manual_reading. Narrow by Enclosure, Animal, Care kind or a start date
    ("YYYY-MM-DD"). Covers the last history_days days, plus the latest Care Event of each kind."""
    if record_type not in RECORD_TYPES:
        raise AssistantError(f"record_type must be one of {', '.join(RECORD_TYPES)}.")
    snap = load_snapshot()
    _, enclosures, animals = _names(snap)
    animal_enclosure = {a["id"]: a["enclosure_id"] for a in snap["animals"]}
    sensor_enclosure = {s["id"]: s["enclosure_id"] for s in snap["manual_sensors"]}
    rows = {"care_event": snap["care_events"], "animal_log": snap["animal_logs"], "shed_log": snap["shed_logs"],
            "enclosure_note": snap["enclosure_notes"], "manual_reading": snap["manual_readings"]}[record_type]

    def enclosure_of(row: dict) -> int | None:
        if "enclosure_id" in row:
            return row["enclosure_id"]
        if "animal_id" in row:
            return animal_enclosure.get(row["animal_id"])
        return sensor_enclosure.get(row.get("sensor_id"))

    out = []
    for row in rows:
        if enclosure_id is not None and enclosure_of(row) != enclosure_id:
            continue
        if animal_id is not None and row.get("animal_id") != animal_id and not (
                record_type == "care_event" and row.get("animal_id") is None
                and animal_enclosure.get(animal_id) == row["enclosure_id"]):
            continue  # an Animal's care includes its Enclosure's whole-Enclosure events
        if care_kind is not None and row.get("kind") != care_kind:
            continue
        if since is not None and row["occurred_at"][:10] < since:
            continue
        item = dict(row)
        if "enclosure_id" in row:
            item["enclosure"] = enclosures.get(row["enclosure_id"])
        if row.get("animal_id") is not None:
            item["animal"] = animals.get(row["animal_id"])
        out.append(item)
    out.sort(key=lambda r: r["occurred_at"], reverse=True)
    return {"as_of": snap["generated_at"], "covers_days": snap["history_days"],
            "records": out[:max(1, limit)], "total": len(out)}


def _sensor_report(sensor: dict, snap: dict, start_day: str, fallback_for: str | None) -> dict:
    days_by_metric: dict[str, list[dict]] = {}
    for row in snap.get("reading_days", []):
        if row["sensor_id"] == sensor["id"] and row["day"] >= start_day:
            days_by_metric.setdefault(row["metric"], []).append(
                {k: row[k] for k in ("day", "min", "avg", "max", "count")})
    metrics = []
    for metric in sensor["metrics"]:
        days = days_by_metric.get(metric["key"], [])
        latest = dict(metric["latest"]) if metric["latest"] else None
        if latest is not None and fallback_for is None:
            # The Dashboard's own rule. A Fallback Sensor's Reading is shown raw, never judged:
            # a Room's Target Range is about people, not this Enclosure's animals.
            latest["status"] = target_range_status(latest["value"], metric["target_min"], metric["target_max"]).value
        item = {"key": metric["key"], "label": metric["label"], "unit": metric["unit"], "latest": latest,
                "days": days}
        if fallback_for is None:
            item["target_min"], item["target_max"] = metric["target_min"], metric["target_max"]
        if days:
            total = sum(d["count"] for d in days)
            item["period"] = {"min": min(d["min"] for d in days), "max": max(d["max"] for d in days),
                              "avg": round(sum(d["avg"] * d["count"] for d in days) / total, 2),
                              "days_with_readings": len(days)}
            if fallback_for is None:
                low, high = metric["target_min"], metric["target_max"]
                item["period"]["days_outside_target"] = sum(
                    1 for d in days if (low is not None and d["min"] < low) or (high is not None and d["max"] > high))
        metrics.append(item)
    report = {"sensor_id": sensor["id"], "label": sensor["label"], "tracking_mode": sensor["tracking_mode"],
              "metrics": metrics}
    if fallback_for is not None:
        report["fallback_for"] = fallback_for
        report["note"] = ("This is the Room's Sensor, used because the Enclosure has none of its own. Like "
                          "the Dashboard, don't judge it against a Target Range.")
    return report


def sensor_readings(enclosure_id: int | None = None, sensor_id: int | None = None, days: int = 7,
                    now: datetime | None = None) -> dict:
    """How a Sensor's Readings have been running: per day min/avg/max, the period's overall
    min/max/avg, and the newest value with its Target Range status (green/red/unknown, the
    Dashboard's rule). For an Enclosure, its own Sensors, or its Fallback Sensor if it has none.
    With neither, every Sensor. days counts back from today, at most reading_days_covered."""
    snap = load_snapshot()
    now = now or datetime.now()
    covered = snap.get("reading_days_covered", 0)
    days = max(1, min(days, covered or days))
    start_day = (now.date() - timedelta(days=days - 1)).isoformat()
    sensors = snap.get("sensors", [])
    if sensor_id is not None:
        chosen = [(_by_id(sensors, sensor_id, "Sensor"), None)]
    elif enclosure_id is not None:
        enclosure = _enclosure(snap, enclosure_id)
        chosen = [(s, None) for s in sensors if s["enclosure_id"] == enclosure_id]
        if not chosen and enclosure.get("fallback_sensor_id") is not None:
            chosen = [(s, enclosure["name"]) for s in sensors if s["id"] == enclosure["fallback_sensor_id"]]
        if not chosen:
            raise AssistantError(f"{enclosure['name']} has no Sensor, and no Room Sensor standing in for one.")
    else:
        chosen = [(s, None) for s in sensors]
    return {"as_of": snap["generated_at"], "from_day": start_day, "days": days,
            "sensors": [_sensor_report(s, snap, start_day, fallback) for s, fallback in chosen]}


def _your_setup(snap: dict, row: dict) -> list[dict]:
    """The user's own Animals of this species (linked by its Species Profile, or the same common
    name), with their Enclosure's Care Intervals and its Sensors' Target Ranges, so an answer can
    say how their setup compares (see CONTEXT.md: Skill Ability, Knowledge Base)."""
    _, enclosure_names, _ = _names(snap)
    enclosures = {e["id"]: e for e in snap["enclosures"]}
    common = (row.get("common_name") or "").strip().lower()
    setup = []
    for animal in snap["animals"]:
        if animal.get("species_profile") != row["profile_key"] and \
                (not common or (animal.get("species_common") or "").strip().lower() != common):
            continue
        enclosure = enclosures.get(animal["enclosure_id"])
        if enclosure is None:
            continue
        setup.append({
            "animal": animal["name"], "enclosure_id": enclosure["id"], "enclosure": enclosure["name"],
            "care_interval_days": {kind: care["interval_days"] for kind, care in enclosure["care"].items()},
            "sensors": [{"label": s["label"],
                         "target_ranges": [{"metric": m["label"], "unit": m["unit"], "min": m["target_min"],
                                            "max": m["target_max"]}
                                           for m in s["metrics"] if m["target_min"] is not None
                                           or m["target_max"] is not None]}
                        for s in snap.get("sensors", []) if s["enclosure_id"] == enclosure["id"]],
        })
    return setup


def kb_lookup(query: str) -> list[dict]:
    """Knowledge Base rows whose common or scientific name contains the query: each field's value
    with its label and unit, the row's Source (where its values came from, and when), and the
    user's own Animals of that species with their Care Intervals and Target Ranges to compare."""
    snap = load_snapshot()
    needle = query.strip().lower()
    results = []
    for category, table in snap["knowledge_base"].items():
        for row in table["rows"]:
            names = f"{row.get('common_name') or ''} {row.get('scientific_name') or ''}".lower()
            if needle and needle in names:
                results.append({
                    "category": table["label"],
                    "category_key": category,
                    "profile_key": row["profile_key"],
                    "common_name": row["common_name"],
                    "scientific_name": row["scientific_name"],
                    "values": [{"field": f["column"], "label": f["label"], "unit": f["unit"],
                                "value": row.get(f["column"])}
                               for f in table["fields"] if row.get(f["column"]) not in (None, "")],
                    "notes": row.get("notes"),
                    "source": row.get("source"),
                    "source_at": row.get("source_at"),
                    "your_setup": _your_setup(snap, row),
                })
    return results


def knowledge_base_fields(category: str) -> dict:
    """The fields one Knowledge Base category has: the only ones a change may set."""
    snap = load_snapshot()
    table = snap["knowledge_base"].get(category)
    if table is None:
        raise AssistantError(f"category must be one of {', '.join(snap['knowledge_base'])}.")
    return {"category": category, "label": table["label"],
            "fields": [{"field": f["column"], "label": f["label"], "unit": f["unit"],
                        "kind": f.get("kind", "number")} for f in table["fields"]]}


_TOLD_BY_ADMIN = "told by Admin"  # web/species_kb_queries.py's TOLD_BY_ADMIN


def _kb_change(snap: dict, category: str, values: dict, source: str, profile_key: str | None,
               common_name: str | None) -> dict:
    """Checks a proposed Knowledge Base change against the snapshot and lays it out field by field.
    The same checks Ingest makes again when it applies it (apply_assistant_change)."""
    table = snap["knowledge_base"].get(category)
    if table is None:
        raise AssistantError(f"category must be one of {', '.join(snap['knowledge_base'])}.")
    source = (source or "").strip()
    if source.lower() == _TOLD_BY_ADMIN.lower():
        source = _TOLD_BY_ADMIN
    elif not (source.startswith("http://") or source.startswith("https://")) or " " in source:
        raise AssistantError('source must be the web address the values came from, or "told by Admin" when the '
                             "Admin told you them.")
    if not values:
        raise AssistantError("Give at least one value.")
    fields = {f["column"]: f for f in table["fields"]}
    for column, value in values.items():
        field = fields.get(column)
        if field is None:
            raise AssistantError(f"The {table['label']} Knowledge Base has no field {column!r}. Only its own fields "
                                 f"can be set: {', '.join(fields)}.")
        if field.get("kind", "number") == "text":
            if not isinstance(value, str) or not value.strip():
                raise AssistantError(f"{field['label']} takes text.")
        elif isinstance(value, bool) or not isinstance(value, (int, float)):
            raise AssistantError(f"{field['label']} takes a number.")
    if profile_key is not None:
        row = next((r for r in table["rows"] if r["profile_key"] == profile_key), None)
        if row is None:
            raise AssistantError(f"There's no {profile_key!r} in the {table['label']} Knowledge Base. Use "
                                 "knowledge_base_lookup to find it.")
    else:
        if not (common_name or "").strip():
            raise AssistantError("A species that isn't in the Knowledge Base yet needs its common_name.")
        for other in snap["knowledge_base"].values():
            for r in other["rows"]:
                if (r.get("common_name") or "").lower() == common_name.strip().lower():
                    raise AssistantError(f"{r['common_name']} is already in the {other['label']} Knowledge Base "
                                         f"(profile_key {r['profile_key']!r}): change that row instead.")
        row = {}
    changes = []
    for column, value in values.items():
        current = row.get(column)
        changes.append({"field": column, "label": fields[column]["label"], "unit": fields[column]["unit"],
                        "current": current, "from_source": value, "changed": current != value})
    merged = {**row, **values}
    for column, field in fields.items():
        partner = column.replace("_min", "_max", 1)
        if "_min" in column and partner in fields and merged.get(column) is not None \
                and merged.get(partner) is not None and merged[column] > merged[partner]:
            raise AssistantError(f"{field['label']} ({merged[column]}) would be above its max ({merged[partner]}).")
    return {"category": table["label"], "category_key": category, "new_row": profile_key is None,
            "species": row.get("common_name") or common_name.strip(), "profile_key": profile_key,
            "source": source, "current_source": row.get("source"), "current_source_at": row.get("source_at"),
            "changes": changes, "row": row}


def knowledge_base_change(category: str, values: dict, source: str, profile_key: str | None = None,
                          common_name: str | None = None) -> dict:
    """A proposed Knowledge Base change laid out field by field (current vs. from the source), for
    the Admin to accept in whole or in part. Writes nothing."""
    snap = load_snapshot()
    _require_admin(snap)
    change = _kb_change(snap, category, values, source, profile_key, common_name)
    change.pop("row")
    if not any(c["changed"] for c in change["changes"]):
        change["note"] = "The Knowledge Base already has these values; there's nothing to change."
    return change


def update_knowledge_base(category: str, values: dict, source: str, confirmed: bool,
                          profile_key: str | None = None, common_name: str | None = None,
                          scientific_name: str | None = None) -> dict:
    """Queue a Knowledge Base change the Admin accepted: only the fields they accepted, each with
    the source's own value. profile_key changes that row; without it, a new row named common_name
    is added. Husbandry Tracker refuses it if the row was edited since the Admin saw it."""
    _require_confirmed(confirmed)
    snap = load_snapshot()
    _require_admin(snap)
    change = _kb_change(snap, category, values, source, profile_key, common_name)
    accepted = {c["field"]: c["from_source"] for c in change["changes"] if c["changed"]}
    if not accepted:
        raise AssistantError("The Knowledge Base already has these values; nothing was queued.")
    payload = {"category": category, "values": accepted, "source": change["source"]}
    if profile_key is not None:
        payload["profile_key"] = profile_key
        payload["expected"] = {column: change["row"].get(column) for column in accepted}
        scope = f"kb:{category}:{profile_key}"
    else:
        payload["common_name"] = common_name.strip()
        if scientific_name and scientific_name.strip():
            payload["scientific_name"] = scientific_name.strip()
        scope = f"kb:{category}:new"
    _write(snap, scope, "kb_update", payload)
    fields = ", ".join(c["label"] for c in change["changes"] if c["changed"])
    verb = "New Knowledge Base row" if profile_key is None else "Knowledge Base change"
    return _queued(f"{verb} for {change['species']}: {fields} (Source: {change['source']}).")


# --- Duplicate Check -----------------------------------------------------------------------------

def _pending_care_events() -> list[dict]:
    """Care Events already confirmed and waiting in the Inbox, so asking twice before Ingest runs
    doesn't log twice."""
    pending = []
    for path in (common.INBOX_DIR / "care_event").glob("*.json"):
        try:
            event = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if event.get("plugin") not in _PENDING_SKILLS:
            continue
        payload = event.get("payload", {})
        pending.append({"enclosure_id": payload.get("enclosure_id"), "animal_id": payload.get("animal_id"),
                        "kind": payload.get("care_kind"), "pending": True,
                        "occurred_at": payload.get("occurred_at") or _utc_to_local(event.get("observed_at"))})
    return pending


def _utc_to_local(observed_at: str | None) -> str | None:
    if not observed_at:
        return None
    from datetime import timezone
    utc = datetime.strptime(observed_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return utc.astimezone().replace(tzinfo=None).strftime("%Y-%m-%d %H:%M")


def _is_within_window(existing: datetime, when: datetime, interval_days: int) -> bool:
    if interval_days <= 1:
        return existing.date() == when.date() and \
            period_slot_for_hour(existing.hour) == period_slot_for_hour(when.hour)
    half_width = max(DUPLICATE_WINDOW_MIN, timedelta(days=interval_days * DUPLICATE_WINDOW_FRACTION))
    return abs(existing - when) <= half_width


def find_duplicates(enclosure_id: int, care_kind: str, when: str | None = None,
                    animal_id: int | None = None, now: datetime | None = None) -> list[dict]:
    """Existing (or already-queued) Care Events of the same kind, for the same Enclosure, inside
    the Duplicate Window around `when` (see CONTEXT.md: Duplicate Check). A Spot-feed also matches
    a whole-Enclosure Feeding, and the other way round."""
    if care_kind not in CARE_KINDS:
        raise AssistantError(f"care_kind must be one of {', '.join(CARE_KINDS)}.")
    snap = load_snapshot()
    now = now or datetime.now()
    _enclosure(snap, enclosure_id)
    return _duplicates(snap, enclosure_id, care_kind, parse_when(when, now) or now, animal_id)


def _duplicates(snap: dict, enclosure_id: int, care_kind: str, target: datetime,
                animal_id: int | None = None) -> list[dict]:
    interval = _enclosure(snap, enclosure_id)["care"][care_kind]["interval_days"]
    matches = []
    for row in [*snap["care_events"], *_pending_care_events()]:
        if row["enclosure_id"] != enclosure_id or row["kind"] != care_kind or not row["occurred_at"]:
            continue
        if animal_id is not None and row.get("animal_id") not in (None, animal_id):
            continue  # a different Animal's own Spot-feed
        if _is_within_window(_parse_stored(row["occurred_at"]), target, interval):
            matches.append({k: row.get(k) for k in ("id", "occurred_at", "animal_id", "food", "count",
                                                   "result", "note", "pending") if row.get(k) is not None})
    return matches


# --- Day Spread (Reconcile) ----------------------------------------------------------------------

# A spread is called "far off" the Care Interval when its average gap is under half of it or over
# double it (see CONTEXT.md: Day Spread: mentioned gently, never refused).
FAR_OFF_INTERVAL_LOW, FAR_OFF_INTERVAL_HIGH = 0.5, 2.0
_SLOT_SPREAD = {1: ("afternoon",), 2: ("morning", "night"), 3: ("morning", "afternoon", "night")}


def _place(points: list[float], count: int) -> list[float]:
    """Spread `count` events through the gaps between sorted `points` (the outer two are bounds,
    any between are pinned dates). Each event goes where it leaves the widest spacing; within a
    gap that got k events they divide it into k + 1 equal parts."""
    gaps = [[points[i], points[i + 1], 0] for i in range(len(points) - 1)]
    for _ in range(count):
        widest = max(gaps, key=lambda g: (g[1] - g[0]) / (g[2] + 1))
        widest[2] += 1
    placed = []
    for low, high, k in gaps:
        placed += [low + (high - low) * j / (k + 1) for j in range(1, k + 1)]
    return placed


def _last_logged(snap: dict, enclosure_id: int, care_kind: str, animal_id: int | None) -> datetime | None:
    times = [_parse_stored(row["occurred_at"]) for row in [*snap["care_events"], *_pending_care_events()]
             if row["enclosure_id"] == enclosure_id and row["kind"] == care_kind and row["occurred_at"]
             and (animal_id is None or row.get("animal_id") in (None, animal_id))]
    return max(times, default=None)


def spread_dates(count: int, enclosure_id: int | None = None, care_kind: str | None = None,
                 animal_id: int | None = None, pinned: list[str] | None = None,
                 span_from: str | None = None, span_to: str | None = None,
                 include_today: bool = False, now: datetime | None = None) -> dict:
    """Day Spread (see CONTEXT.md): proposed `when`s for `count` events the user can't date,
    around any `pinned` ones they did date. Writes nothing; the result is for the review.

    - With care_kind and no span: between the last same-kind Care Event and today, divided into
      count + 1 parts (pins split it further). With none logged, spaced back from today at the
      Care Interval.
    - With span_from/span_to ("last week", inclusive "YYYY-MM-DD"): spread inside it, so one
      event lands at its middle. Required for anything that isn't a Care Event (a Reading, a
      weight, a shed, a note), which has no Care Interval or last event to go by.
    - Never on today unless include_today. Each estimate lands at Afternoon; several on one day
      follow Slot Spread, and more than 3 on one day is refused (ask the user).
    Each Care Event entry carries any duplicates found, as find_duplicates would report them."""
    snap = load_snapshot()
    now = now or datetime.now()
    today = now.date()
    pinned = pinned or []
    if count < 0 or (count == 0 and not pinned):
        raise AssistantError("count is how many undated events to place; give at least one.")
    if care_kind is not None:
        if care_kind not in CARE_KINDS:
            raise AssistantError(f"care_kind must be one of {', '.join(CARE_KINDS)}.")
        if enclosure_id is None:
            raise AssistantError("A Care Event needs its enclosure_id.")
        enclosure = _enclosure(snap, enclosure_id)
        interval = enclosure["care"][care_kind]["interval_days"]
    else:
        interval = None
    pins = [parse_when(p, now) or now for p in pinned]
    end = today.toordinal() + (1 if include_today else 0)  # exclusive
    if span_from or span_to:
        if not (span_from and span_to):
            raise AssistantError("Give both span_from and span_to (\"YYYY-MM-DD\", inclusive).")
        try:
            first, last = date.fromisoformat(span_from), date.fromisoformat(span_to)
        except ValueError:
            raise AssistantError("span_from and span_to must be \"YYYY-MM-DD\".") from None
        if first > last:
            first, last = last, first
        if first > today:
            raise AssistantError("That span is in the future. Only care that already happened can be logged.")
        low, high = first.toordinal() - 1, min(last.toordinal() + 1, end)
        basis = f"spread evenly through {first.isoformat()} to {date.fromordinal(high - 1).isoformat()}"
    elif care_kind is None:
        raise AssistantError("Without a Care Interval or a last entry to go by, give the span the user "
                             "means (span_from/span_to), or ask them for the days.")
    else:
        last_at = _last_logged(snap, enclosure_id, care_kind, animal_id)
        if last_at is not None:
            low, high = last_at.date().toordinal(), end
            basis = (f"spread evenly between the last {care_kind.replace('_', '-')} logged "
                     f"({_fmt(last_at)}) and today")
        else:
            high = end
            low = high - (count + 1) * interval
            if pins:
                low = min(low, min(p.date().toordinal() for p in pins) - interval)
            basis = (f"no {care_kind.replace('_', '-')} is logged yet, so these are spaced back from today "
                     f"every {interval} day{'s' if interval != 1 else ''} (the Care Interval). Tell the user so.")
    if high - low < 2 and count:
        raise AssistantError("There's no day left to place these on (it would be today or the day of the last "
                             "entry). Ask the user which days they were.")

    pin_days = sorted({p.date().toordinal() for p in pins if low < p.date().toordinal() < high})
    placed_days = [min(max(int(x + 0.5), low + 1), high - 1) for x in _place([low, *pin_days, high], count)]

    # Slots: a day with only estimates follows Slot Spread; estimates sharing a day with a pinned
    # entry take the slots it left free.
    by_day: dict[int, int] = {}
    for d in placed_days:
        by_day[d] = by_day.get(d, 0) + 1
    entries = []
    for p in pins:
        entries.append({"when": _fmt(p), "estimated": False, "at": p})
    for day, k in sorted(by_day.items()):
        taken = {period_slot_for_hour(p.hour) for p in pins if p.date().toordinal() == day}
        if k + len(taken) > 3:
            raise AssistantError(
                f"That would put {k + len(taken)} on {date.fromordinal(day).isoformat()}, more than one per "
                "Period Slot. Ask the user which days or times they were.")
        slots = _SLOT_SPREAD[k] if not taken else [s for s in ("afternoon", "morning", "night") if s not in taken][:k]
        for slot in slots:
            at = datetime.combine(date.fromordinal(day), datetime.min.time()).replace(hour=PERIOD_SLOT_ANCHOR_HOURS[slot])
            if at > now:
                raise AssistantError(f"An estimate would land on {date.fromordinal(day).isoformat()} {slot}, which "
                                     "hasn't happened yet. Ask the user for the times.")
            entries.append({"when": f"{at.date().isoformat()} {slot}", "estimated": True, "at": at})
    entries.sort(key=lambda e: e["at"])

    result_entries = []
    for n, entry in enumerate(entries, 1):
        item = {"n": n, "when": entry["when"], "estimated": entry["estimated"]}
        if care_kind is not None:
            dupes = _duplicates(snap, enclosure_id, care_kind, entry["at"], animal_id)
            if dupes:
                item["possible_duplicates"] = dupes
        result_entries.append(item)

    result = {"entries": result_entries, "basis": basis}
    if interval and len(entries) >= 1 and care_kind is not None:
        times = [e["at"] for e in entries]
        last_at = _last_logged(snap, enclosure_id, care_kind, animal_id)
        if last_at is not None and last_at < times[0]:
            times.insert(0, last_at)
        if len(times) >= 2:
            average = (times[-1] - times[0]).total_seconds() / 86400 / (len(times) - 1)
            if average < interval * FAR_OFF_INTERVAL_LOW or average > interval * FAR_OFF_INTERVAL_HIGH:
                result["interval_note"] = (
                    f"These average about {average:.1f} days apart, against a Care Interval of {interval} "
                    "days. Mention it gently in case a number or day is off; don't refuse.")
    return result


# --- writes --------------------------------------------------------------------------------------

def _require_confirmed(confirmed: bool) -> None:
    if confirmed is not True:
        raise AssistantError(
            "Nothing was logged. Show the user exactly what will be logged, get their go-ahead in "
            "this conversation, then call again with confirmed=true."
        )


def _queued(summary: str) -> dict:
    return {
        "queued": True,
        "summary": summary,
        "note": "Husbandry Tracker applies this the next time its Ingest runs: within seconds if it's "
                "running, otherwise next time it starts. It re-checks everything first.",
    }


def _scope(enclosure_id: int | None = None, animal_id: int | None = None, sensor_id: int | None = None) -> str:
    if animal_id is not None:
        return f"animal:{animal_id}"
    if sensor_id is not None:
        return f"sensor:{sensor_id}"
    return f"enclosure:{enclosure_id}"


def log_care_event(enclosure_id: int, care_kind: str, confirmed: bool, when: str | None = None,
                   animal_id: int | None = None, note: str | None = None, food: str | None = None,
                   count: int | None = None, prey_state: str | None = None, result: str | None = None,
                   allow_duplicate: bool = False) -> dict:
    """Queue one Care Event. Feeding Detail fields are Feeding-only; leave out any the user didn't
    say and Husbandry Tracker repeats the last Feeding's. animal_id makes a Feeding a Spot-feed;
    Watering and Cleaning are always the whole Enclosure."""
    _require_confirmed(confirmed)
    snap = load_snapshot()
    enclosure = _enclosure(snap, enclosure_id)
    if care_kind not in CARE_KINDS:
        raise AssistantError(f"care_kind must be one of {', '.join(CARE_KINDS)}.")
    if animal_id is not None:
        if care_kind != "feeding":
            raise AssistantError("Only a Feeding can be for one Animal. Watering and cleaning are for the "
                                 "whole Enclosure: leave animal_id out.")
        if _animal(snap, animal_id)["enclosure_id"] != enclosure_id:
            raise AssistantError(f"Animal {animal_id} isn't in {enclosure['name']}.")
    feeding_fields = {"food": food, "count": count, "prey_state": prey_state, "result": result}
    if care_kind != "feeding" and any(v is not None for v in feeding_fields.values()):
        raise AssistantError("food, count, prey_state and result only apply to a Feeding.")
    if prey_state is not None and prey_state not in ("live", "frozen_thawed", "dry"):
        raise AssistantError("prey_state must be live, frozen_thawed or dry.")
    if result is not None and result not in ("accepted", "refused"):
        raise AssistantError("result must be accepted or refused.")
    if count is not None and count < 0:
        raise AssistantError("count can't be negative.")
    occurred = parse_when(when)
    if not allow_duplicate:
        duplicates = find_duplicates(enclosure_id, care_kind, _fmt(occurred), animal_id)
        if duplicates:
            raise AssistantError(
                f"This looks already logged: {care_kind.replace('_', '-')} for {enclosure['name']} "
                f"close to that time: {json.dumps(duplicates)}. Ask the user whether it's the same one. "
                "Only if they say it's a separate one, call again with allow_duplicate=true."
            )
    payload = {"enclosure_id": enclosure_id, "care_kind": care_kind,
               **({"animal_id": animal_id} if animal_id is not None else {}),
               **({"note": note} if note else {}),
               **{k: v for k, v in feeding_fields.items() if v is not None},
               **({"occurred_at": _fmt(occurred)} if occurred else {})}
    _write(snap, _scope(enclosure_id, animal_id), "care_event", payload)
    who = _animal(snap, animal_id)["name"] if animal_id is not None else enclosure["name"]
    return _queued(f"{care_kind.replace('_', '-').capitalize()} for {who}, {_fmt(occurred) or 'now'}.")


def log_animal_entry(animal_id: int, confirmed: bool, when: str | None = None, weight_g: float | None = None,
                     length_cm: float | None = None, count: int | None = None, condition: str | None = None,
                     note: str | None = None) -> dict:
    """Queue one Animal Log entry: any of weight (grams), length (cm), count, condition
    (poor/ok/good/really_good), with an optional note. Only values the user actually said."""
    _require_confirmed(confirmed)
    snap = load_snapshot()
    animal = _animal(snap, animal_id)
    values = {"weight_g": weight_g, "length_cm": length_cm, "count": count, "condition": condition}
    if all(v is None for v in values.values()):
        raise AssistantError("Give at least one of weight_g, length_cm, count or condition.")
    if condition is not None and condition not in ("poor", "ok", "good", "really_good"):
        raise AssistantError("condition must be poor, ok, good or really_good.")
    for field in ("weight_g", "length_cm"):
        if values[field] is not None and values[field] <= 0:
            raise AssistantError(f"{field} must be greater than zero.")
    if count is not None and count < 0:
        raise AssistantError("count can't be negative.")
    occurred = parse_when(when)
    payload = {"animal_id": animal_id, **{k: v for k, v in values.items() if v is not None},
               **({"note": note} if note else {}), **({"occurred_at": _fmt(occurred)} if occurred else {})}
    _write(snap, _scope(animal_id=animal_id), "animal_log", payload)
    return _queued(f"Animal Log for {animal['name']}, {_fmt(occurred) or 'now'}.")


def log_shed(animal_id: int, completeness: str, confirmed: bool, when: str | None = None,
             stuck_locations: list[str] | None = None, note: str | None = None) -> dict:
    """Queue one Shed Log entry. completeness is full or partial; stuck_locations (partial only)
    takes eye_caps, tail_tip, toes, or the user's own words."""
    _require_confirmed(confirmed)
    snap = load_snapshot()
    animal = _animal(snap, animal_id)
    if completeness not in ("full", "partial"):
        raise AssistantError("completeness must be full or partial.")
    if stuck_locations and completeness != "partial":
        raise AssistantError("stuck_locations only applies to a partial shed.")
    occurred = parse_when(when)
    payload = {"animal_id": animal_id, "completeness": completeness,
               **({"stuck_locations": stuck_locations} if stuck_locations else {}),
               **({"note": note} if note else {}), **({"occurred_at": _fmt(occurred)} if occurred else {})}
    _write(snap, _scope(animal_id=animal_id), "shed_log", payload)
    return _queued(f"{completeness.capitalize()} shed for {animal['name']}, {_fmt(occurred) or 'now'}.")


def log_enclosure_note(enclosure_id: int, note: str, confirmed: bool, when: str | None = None) -> dict:
    """Queue one Enclosure Note."""
    _require_confirmed(confirmed)
    snap = load_snapshot()
    enclosure = _enclosure(snap, enclosure_id)
    if not note or not note.strip():
        raise AssistantError("The note is empty.")
    occurred = parse_when(when)
    payload = {"enclosure_id": enclosure_id, "note": note.strip(),
               **({"occurred_at": _fmt(occurred)} if occurred else {})}
    _write(snap, _scope(enclosure_id), "enclosure_note", payload)
    return _queued(f"Note on {enclosure['name']}, {_fmt(occurred) or 'now'}.")


def log_reading(sensor_id: int, values: dict[str, float], confirmed: bool, when: str | None = None) -> dict:
    """Queue one Manual Sensor Reading. values maps a metric key the Sensor tracks (see overview)
    to the number the user said, in the units shown there: temperature in °F. Only values the
    user actually measured (see CONTEXT.md: Estimate when, never what)."""
    _require_confirmed(confirmed)
    snap = load_snapshot()
    sensor = _sensor(snap, sensor_id)
    tracked = {m["key"] for m in sensor["metrics"]}
    if not values:
        raise AssistantError("Give at least one value.")
    stored = {}
    for key, value in values.items():
        if key not in tracked:
            raise AssistantError(f"{sensor['label']} doesn't track {key!r}. It tracks: "
                                 f"{', '.join(sorted(tracked)) or 'nothing yet'}.")
        stored[READING_COLUMNS[key]] = round((value - 32) * 5 / 9, 2) if key == "temperature" else value
    occurred = parse_when(when)
    payload = {"sensor_id": sensor_id, "values": stored, **({"occurred_at": _fmt(occurred)} if occurred else {})}
    _write(snap, _scope(sensor_id=sensor_id), "manual_reading", payload)
    return _queued(f"Reading on {sensor['label']}, {_fmt(occurred) or 'now'}.")
