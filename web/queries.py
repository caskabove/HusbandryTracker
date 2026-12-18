"""Read-only DB access for the dashboard. Opens a short-lived connection per call (same pattern
as the collectors) rather than holding one open — deliberately, since this SQLite file is also
being written by a host-process collector; short-lived connections keep cross-process WAL
behavior simple instead of holding a long-lived handle open across a bind-mounted volume.
"""
from __future__ import annotations

import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from active_plugins import is_plugin_active
from db.db import get_connection
from schemas import enclosure_types as et
from web.ownership import current_logged_via, current_user_id, scope_sql, keeper_scope

CARE_EVENT_KINDS = ["feeding", "watering", "spot_clean", "deep_clean"]

# animal_log.condition's allowed values — see CONTEXT.md: Animal Log. Must match the CHECK
# constraint in db/schema.sql.
ANIMAL_CONDITIONS = ["poor", "ok", "good", "really_good"]
ANIMAL_CONDITION_LABELS = {
    "poor": "Poor", "ok": "OK", "good": "Good", "really_good": "Really Good",
}

# animal.sex's allowed values � see CONTEXT.md: Animal (RHA-102). Must match the CHECK constraint
# in db/schema.sql. Unknown is the default and is listed first in forms.
ANIMAL_SEXES = ["unknown", "male", "female"]
ANIMAL_SEX_LABELS = {"unknown": "Unknown", "male": "Male", "female": "Female"}

# feeding_detail's allowed values — see CONTEXT.md: Feeding Detail. Must match the CHECK
# constraints in db/schema.sql.
PREY_STATES = ["live", "frozen_thawed", "dry"]
PREY_STATE_LABELS = {"live": "Live", "frozen_thawed": "Frozen-thawed", "dry": "Dry"}
FEEDING_RESULTS = ["accepted", "refused"]
FEEDING_RESULT_LABELS = {"accepted": "Accepted", "refused": "Refused"}

# shed_log's allowed values — see CONTEXT.md: Shed Log. completeness must match the CHECK
# constraint in db/schema.sql; stuck_locations is free-form (comma-joined codes from this list
# plus optional free text), not itself a CHECK constraint.
SHED_COMPLETENESS = ["full", "partial"]
SHED_COMPLETENESS_LABELS = {"full": "Full", "partial": "Partial"}
SHED_STUCK_LOCATIONS = ["eye_caps", "tail_tip", "toes"]
SHED_STUCK_LOCATION_LABELS = {"eye_caps": "Eye caps", "tail_tip": "Tail tip", "toes": "Toes"}

# Morning/Afternoon/Night anchor hours — see CONTEXT.md: Period Slot; ADR 0026. Shared by both this
# concept's uses: View Data's cell editors (entry — see web/view_data_queries.py) and Graphs' Care
# Event marker snapping (display — see web/graphs_queries.py's _PERIOD_SLOT_ANCHORS), so the three
# hours only ever live in one place.
PERIOD_SLOTS: tuple[tuple[str, int], ...] = (("morning", 8), ("afternoon", 14), ("night", 20))
PERIOD_SLOT_HHMM: dict[str, str] = {name: f"{hour:02d}:00" for name, hour in PERIOD_SLOTS}

# Local-hour windows a logged timestamp's hour falls into for Period Slot display-snap purposes —
# wide enough to classify a Smart Sensor's continuous readings, not just a Manual entry's exact
# anchor hour (8/14/20 above, always inside its own window). Shared by Graphs' Care Event marker
# snapping (web/graphs_queries.py's _PERIOD_SLOT_ANCHORS) and pH's day/night band below, so these
# three ranges only ever live in one place too.
PERIOD_SLOT_HOUR_RANGES: tuple[tuple[str, int, int], ...] = (("morning", 0, 11), ("afternoon", 12, 17), ("night", 18, 23))


def period_slot_for_hour(hour: int) -> str:
    for name, lo, hi in PERIOD_SLOT_HOUR_RANGES:
        if lo <= hour <= hi:
            return name
    return "afternoon"  # unreachable — the three ranges above cover every hour 0-23


def period_slot_daily_series(conn, table: str, id_column: str, id_value: int, ts_column: str,
                              value_column: str, start: date, end: date) -> list[list]:
    """pH's day/night band (see CONTEXT.md: Period Slot, pH Band; ADR 0037) — groups a Sensor's
    readings (Manual or Smart, ts_column a true-UTC stamp) by local calendar day, averaging
    whatever falls in each Period Slot's hour window that day. A day's missing slot(s) resolve to
    its Afternoon value — or the average of whatever's left, if Afternoon itself is missing —
    rather than inventing a value or dropping the day; a day with nothing logged at all is left
    out entirely. Returns [epoch_ms, morning, afternoon, night] rows, oldest first, each anchored
    to that day's Afternoon slot hour (PERIOD_SLOT_HHMM) — reused by both Sparkline
    (_sparkline_points below) and Graphs (web/graphs_queries.py's _reading_line_row) for any
    TargetRangeMetric with period_slot_band=True."""
    start_s = (datetime.combine(start, datetime.min.time()) - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    end_s = (datetime.combine(end, datetime.min.time()) + timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
    rows = conn.execute(
        f"SELECT {ts_column} AS ts, {value_column} AS value FROM {table} "
        f"WHERE {id_column} = ? AND {value_column} IS NOT NULL AND {ts_column} BETWEEN ? AND ? "
        f"ORDER BY {ts_column} ASC",
        (id_value, start_s, end_s),
    ).fetchall()

    by_day: dict[str, dict[str, list[float]]] = {}
    for row in rows:
        utc_dt = datetime.strptime(row["ts"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        local_dt = utc_dt.astimezone()
        day_key = local_dt.date().isoformat()
        slot = period_slot_for_hour(local_dt.hour)
        by_day.setdefault(day_key, {"morning": [], "afternoon": [], "night": []})[slot].append(row["value"])

    series = []
    for day_key in sorted(by_day):
        averaged = {name: (sum(vals) / len(vals) if vals else None) for name, vals in by_day[day_key].items()}
        present = [v for v in averaged.values() if v is not None]
        if not present:
            continue
        center = averaged["afternoon"] if averaged["afternoon"] is not None else sum(present) / len(present)
        morning = averaged["morning"] if averaged["morning"] is not None else center
        night = averaged["night"] if averaged["night"] is not None else center
        anchor = datetime.strptime(f"{day_key} {PERIOD_SLOT_HHMM['afternoon']}:00", "%Y-%m-%d %H:%M:%S").astimezone()
        series.append([int(anchor.timestamp() * 1000), morning, center, night])
    return series


def days_since(occurred_at: str | None) -> int | None:
    if occurred_at is None:
        return None
    then = datetime.fromisoformat(occurred_at)
    return (datetime.now() - then).days


def _normalize_datetime_local(value: str | None) -> str:
    """Browser <input type="datetime-local"> submits "YYYY-MM-DDTHH:MM" — normalize to the
    "YYYY-MM-DD HH:MM:SS" shape every other timestamp in the DB uses, so backdated rows sort/compare
    consistently with auto-generated ones. A blank value means "log as now" — returns local
    wall-clock time rather than leaving the column out for the table's own schema-level
    DEFAULT (datetime('now')) to fill in: that default evaluates in UTC, which doesn't match the
    explicit-occurred_at rows above (always local) or days_since()'s comparison against local
    datetime.now(), and previously made a just-logged "now" row sort/compare as if it were hours in
    the future."""
    if not value:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return value.replace("T", " ") + ":00"


def _latest_reading(conn, sensor: dict) -> dict | None:
    """The Sensor's current Reading — each metric's own newest value, not the newest row's. A hand-
    logged Reading only fills in the metrics entered in it, so a later temperature-only log used to
    blank out this Sensor's SG/salinity/etc. pills until the next SG-bearing log. recorded_at stays
    the newest row's time (the "as of" the page shows).

    Only metrics this Sensor can actually show get their own lookup: temperature/humidity (the
    dashboard always checks those) plus any metric with a Target Range set. Looking up every column
    would scan a Sensor's entire history for each metric it never reports. Every metric column is
    still present in the returned dict (None where skipped), since the dashboard's reading_row()
    reads them by name."""
    newest = conn.execute(
        "SELECT * FROM sensor_reading WHERE sensor_id = ? ORDER BY recorded_at DESC LIMIT 1",
        (sensor["id"],),
    ).fetchone()
    if newest is None:
        return None
    reading = dict(newest)
    for metric in et.TARGET_RANGE_METRICS:
        column = metric.reading_column
        tracked = sensor.get(metric.min_column) is not None or sensor.get(metric.max_column) is not None
        if not (tracked or column in ("temperature_c", "humidity_pct")):
            continue
        row = conn.execute(
            f"SELECT {column} FROM sensor_reading WHERE sensor_id = ? AND {column} IS NOT NULL "
            f"ORDER BY recorded_at DESC LIMIT 1",
            (sensor["id"],),
        ).fetchone()
        reading[column] = row[column] if row else None
    return reading


# Every window Sparkline offers, keyed by the name used in templates/graphs.js (ADR 0032) — a
# viewer picks one per chart, client-side, from data this already fetches both of up front.
_SPARKLINE_RANGES: tuple[tuple[str, int], ...] = (("week", 7), ("month", 30))

# Trailing buckets averaged into each smoothed point (see CONTEXT.md: Sparkline; ADR 0024) — a
# Smart Sensor's daily min/avg/max buckets get this before drawing, so a Sparkline reads as a trend
# rather than a day-to-day zigzag. Index-based, not calendar-based: a bucket only exists for a day
# that actually had a Reading, so this is "the last 3 buckets", not "the last 3 calendar days".
_SPARKLINE_SMOOTHING_WINDOW = 3


def _sparkline_c_to_f(celsius: float | None) -> float | None:
    return None if celsius is None else celsius * 9 / 5 + 32


def _sparkline_epoch_ms(ts: str, fmt: str = "%Y-%m-%d %H:%M:%S") -> int:
    return int(datetime.strptime(ts, fmt).replace(tzinfo=timezone.utc).timestamp() * 1000)


def _sparkline_smoothed(points: list[list]) -> list[list]:
    """A trailing _SPARKLINE_SMOOTHING_WINDOW-bucket moving average over every numeric column but
    the leading epoch_ms one, applied to a Smart Sensor's bucketed [epoch_ms, min, avg, max] rows
    (see CONTEXT.md: Sparkline; ADR 0024) — min/avg/max all get the same treatment so the band's
    edges stay consistent with the line drawn inside it."""
    smoothed = []
    for i, point in enumerate(points):
        window = points[max(0, i - _SPARKLINE_SMOOTHING_WINDOW + 1):i + 1]
        smoothed.append([point[0]] + [sum(p[c] for p in window) / len(window) for c in range(1, len(point))])
    return smoothed


def _sparkline_points(conn, sensor: dict, metric, days: int) -> list[list]:
    """One window's worth of points for one metric, already in the metric's display unit
    (Fahrenheit for Temperature, same as every pill) — [epoch_ms, value] pairs for a Manual Sensor,
    [epoch_ms, min, avg, max] rows for a Smart Sensor. Factored out of _sparkline (see its
    docstring for the raw/bucket/smooth reasoning) so Sparkline can fetch more than one window's
    worth of the same metric (ADR 0032) without duplicating that reasoning per window.
    sensor_reading.recorded_at is true UTC with no backdating path (see view_data_queries.py's
    module docstring) — converted here so epoch_ms lines up with the viewer's actual wall-clock,
    same as every other chart in this app.

    pH (metric.period_slot_band — see ADR 0037) skips all of this: it's always a day/night band,
    Manual or Smart alike, never smoothed — see period_slot_daily_series above."""
    column = metric.reading_column
    if metric.period_slot_band:
        end = datetime.now().date()
        return period_slot_daily_series(conn, "sensor_reading", "sensor_id", sensor["id"], "recorded_at",
                                         column, end - timedelta(days=days), end)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    if sensor["tracking_mode"] == "manual":
        rows = conn.execute(
            f"SELECT recorded_at, {column} AS value FROM sensor_reading "
            f"WHERE sensor_id = ? AND {column} IS NOT NULL AND recorded_at >= ? ORDER BY recorded_at ASC",
            (sensor["id"], cutoff),
        ).fetchall()
        points = [[_sparkline_epoch_ms(row["recorded_at"]), row["value"]] for row in rows]
    else:
        rows = conn.execute(
            f"SELECT strftime('%Y-%m-%d', recorded_at) AS bucket, "
            f"MIN({column}) AS lo, AVG({column}) AS avg, MAX({column}) AS hi FROM sensor_reading "
            f"WHERE sensor_id = ? AND {column} IS NOT NULL AND recorded_at >= ? "
            f"GROUP BY bucket ORDER BY bucket ASC",
            (sensor["id"], cutoff),
        ).fetchall()
        points = [
            [_sparkline_epoch_ms(row["bucket"], "%Y-%m-%d"), row["lo"], row["avg"], row["hi"]]
            for row in rows
        ]
        points = _sparkline_smoothed(points)
    if metric.converts_f_c:
        points = [[p[0]] + [_sparkline_c_to_f(v) for v in p[1:]] for p in points]
    return points


def _sparkline(conn, sensor: dict, metric) -> dict:
    """A Sparkline's points for one metric, in every window Sparkline offers, plus the Sensor's
    own Target Range for that metric (see CONTEXT.md: Sparkline; ADR 0023, ADR 0024, ADR 0028, ADR
    0032) — {"ranges": {"week": [...], "month": [...]}, "target_min": float | None, "target_max":
    float | None}. A viewer picks the window client-side (graphs.js's setSparklineRange) from
    whichever of these two this already fetched, rather than round-tripping to the server per
    click — both windows reuse the same per-window raw/bucket/smooth split (_sparkline_points): a
    Smart Sensor's daily min/avg/max buckets, 3-day-smoothed; a Manual Sensor's raw, unsmoothed
    points, sparse enough that even the month window is never large.

    A Smart Sensor's dedupe window is only 5 seconds (see plugins/govee_ble/plugin.py), so it can
    write a new sensor_reading row every 5-30 seconds continuously — even a month of that raw would
    be tens of thousands of points for a chart this small, repeated on every Dashboard load. Its
    Sparkline aggregates into daily buckets regardless of window, so the month window is still only
    ~30 points, not ~30x the week window's raw row count."""
    ranges = {key: _sparkline_points(conn, sensor, metric, days) for key, days in _SPARKLINE_RANGES}
    target_min = sensor[metric.min_column]
    target_max = sensor[metric.max_column]
    if metric.converts_f_c:
        target_min = _sparkline_c_to_f(target_min)
        target_max = _sparkline_c_to_f(target_max)
    return {"ranges": ranges, "target_min": target_min, "target_max": target_max}


def _sparklines(conn, sensor: dict, reading: dict | None) -> dict[str, dict]:
    """Only fetches a Sparkline for a metric this Sensor's Reading pill is actually showing right
    now (reading[column] is not None) — same restriction _latest_reading already applies to which
    metrics it looks up at all, so this never scans a column this Sensor has never reported."""
    if reading is None:
        return {}
    return {
        metric.reading_column: _sparkline(conn, sensor, metric)
        for metric in et.TARGET_RANGE_METRICS
        if reading.get(metric.reading_column) is not None
    }


def _current_plug_status(conn, plug: dict) -> dict:
    """What's actually happening with a Plug right now, for its Dashboard status pill — mirrors
    web/admin_queries.py's own _current_plug_status() (see its docstring for the full reasoning),
    kept as a separate, leaner read here since the Dashboard only ever needs on/off + Unreachable,
    never the full Command-confirmation bookkeeping the Admin pages also show. {"unreachable":
    bool, "is_on": bool | None} — is_on is None when there's nothing to report yet."""
    if plug["tracking_mode"] != "smart":
        last = conn.execute(
            "SELECT is_on FROM plug_command_log WHERE plug_id = ? ORDER BY requested_at DESC, id DESC LIMIT 1",
            (plug["id"],),
        ).fetchone()
        return {"unreachable": False, "is_on": bool(last["is_on"]) if last else None}

    alert = conn.execute(
        "SELECT state FROM plug_alert_state WHERE plug_id = ? AND condition_kind = 'unreachable'",
        (plug["id"],),
    ).fetchone()
    unreachable = alert is not None and alert["state"] == "alerting"

    transition = conn.execute(
        "SELECT is_on FROM plug_state_transition WHERE plug_id = ? ORDER BY recorded_at DESC LIMIT 1",
        (plug["id"],),
    ).fetchone()
    return {"unreachable": unreachable, "is_on": bool(transition["is_on"]) if transition else None}


def get_dashboard_data() -> dict:
    """Returns {"rooms": [...], "ungrouped": [...]} — the dashboard groups Enclosure panels by
    Room (see CONTEXT.md: Room), with Room-less Enclosures falling into "ungrouped"."""
    with get_connection() as conn:
        # A Keeper's Dashboard shows only their own Enclosures, and only the Rooms holding one of
        # them (see web/ownership.py; CONTEXT.md: Room).
        clause, params = scope_sql("e")
        enclosures = [dict(row) for row in conn.execute(
            f"SELECT e.* FROM enclosure e WHERE 1 = 1{clause} ORDER BY e.name", params)]

        for enclosure in enclosures:
            eid = enclosure["id"]

            # show_on_dashboard (see CONTEXT.md: Animal) is opt-in per Animal, toggled on the
            # Enclosure's own Admin page — that page still lists every Animal regardless (see
            # web/admin_queries.py's get_enclosure()), only the Dashboard panel filters. animal_count
            # (unfiltered) lets the template tell "nothing registered" apart from "registered but
            # none picked to show here".
            (enclosure["animal_count"],) = conn.execute(
                "SELECT COUNT(*) FROM animal WHERE enclosure_id = ?", (eid,)
            ).fetchone()
            enclosure["animals"] = [
                dict(row) for row in conn.execute(
                    "SELECT * FROM animal WHERE enclosure_id = ? AND show_on_dashboard = 1 ORDER BY name", (eid,)
                )
            ]

            # Dashboard Thumbnail (see CONTEXT.md: Dashboard Thumbnail) — this Enclosure's own
            # Enclosure Photo, or one specific Animal's Photo, never both. The picked Animal is
            # looked up directly (not via enclosure["animals"] above, which is filtered to
            # show_on_dashboard=1 — the thumbnail picker deliberately offers every Animal
            # regardless, see admin_enclosure.html) and may be None if none was ever picked, no
            # photo's been uploaded yet, or the picked Animal was since deleted
            # (dashboard_thumbnail_animal_id is ON DELETE SET NULL) — any of those just means no
            # thumbnail shows, not an error.
            enclosure["dashboard_thumbnail_url"] = None
            if enclosure["dashboard_thumbnail_source"] == "animal":
                if enclosure["dashboard_thumbnail_animal_id"]:
                    thumb_animal = conn.execute(
                        "SELECT image_filename FROM animal WHERE id = ?",
                        (enclosure["dashboard_thumbnail_animal_id"],),
                    ).fetchone()
                    if thumb_animal and thumb_animal["image_filename"]:
                        enclosure["dashboard_thumbnail_url"] = f"/images/animals/{thumb_animal['image_filename']}"
            elif enclosure["image_filename"]:
                enclosure["dashboard_thumbnail_url"] = f"/images/enclosures/{enclosure['image_filename']}"

            # sensor_count is the *unfiltered* count — used below to decide Fallback Sensor
            # eligibility (must reflect whether this Enclosure truly has no Sensor of its own,
            # regardless of show_on_dashboard) and by the template to tell "no sensors registered"
            # apart from "registered but none picked to show here" (see CONTEXT.md: Sensor).
            sensors = [dict(row) for row in conn.execute("SELECT * FROM sensor WHERE enclosure_id = ?", (eid,))]
            for sensor in sensors:
                sensor["latest_reading"] = _latest_reading(conn, sensor)
                sensor["sparklines"] = _sparklines(conn, sensor, sensor["latest_reading"])
            enclosure["sensor_count"] = len(sensors)
            enclosure["sensors"] = [s for s in sensors if s["show_on_dashboard"]]
            # Whether the Dashboard's own Refresh button has anything to actually refresh — a
            # Smart Sensor on a deactivated Plugin (see CONTEXT.md: Active Plugin; ADR 0052) is
            # never worth a live BLE scan, but the button still works if even one Smart Sensor
            # here is on an Active Plugin.
            enclosure["can_refresh"] = any(
                s["tracking_mode"] == "smart" and is_plugin_active(s["plugin"]) for s in enclosure["sensors"]
            )

            # Fallback Sensor (see CONTEXT.md) — only relevant when this Enclosure has none of its
            # own; its Reading is never colored (no Target Range comparison), see ADR 0004.
            enclosure["fallback_sensor"] = None
            enclosure["fallback_reading"] = None
            enclosure["fallback_sparklines"] = {}
            if not sensors and enclosure["fallback_sensor_id"]:
                fb_row = conn.execute("SELECT * FROM sensor WHERE id = ?", (enclosure["fallback_sensor_id"],)).fetchone()
                if fb_row:
                    enclosure["fallback_sensor"] = dict(fb_row)
                    enclosure["fallback_reading"] = _latest_reading(conn, dict(fb_row))
                    enclosure["fallback_sparklines"] = _sparklines(conn, fb_row, enclosure["fallback_reading"])

            # Schedules aren't rendered on the dashboard (glance-only — see web/main.py's module
            # docstring); that stays Admin-only, fetched there via web/admin_queries.py. A Plug's
            # current status (on/off, or Unreachable) is glance-appropriate though, same as a
            # Sensor's Reading — opt-in per Plug (show_on_dashboard), same pattern as Animal/Sensor.
            plugs = [dict(row) for row in conn.execute(
                """SELECT p.* FROM plug p JOIN plug_enclosure pe ON pe.plug_id = p.id
                   WHERE pe.enclosure_id = ? ORDER BY p.label""",
                (eid,),
            )]
            for plug in plugs:
                plug["current_status"] = _current_plug_status(conn, plug)
            enclosure["plug_count"] = len(plugs)
            enclosure["plugs"] = [p for p in plugs if p["show_on_dashboard"]]

            care = {}
            for kind in CARE_EVENT_KINDS:
                latest = conn.execute(
                    """SELECT occurred_at FROM care_event
                       WHERE enclosure_id = ? AND kind = ? ORDER BY occurred_at DESC LIMIT 1""",
                    (eid, kind),
                ).fetchone()
                occurred_at = latest["occurred_at"] if latest else None
                care[kind] = {"occurred_at": occurred_at, "days_since": days_since(occurred_at)}
            # Last fed / Who (see admin_enclosure.html's identical Feeding row) — same "Last fed"
            # preview on the Dashboard's own Care card, so the two views read consistently rather
            # than the Dashboard showing less than the Admin page does for the same Enclosure.
            care["feeding"]["last_detail"] = _latest_feeding_detail_any(conn, eid)
            enclosure["care"] = care

        # sort_order (see CONTEXT.md: Room) is the user's own drag-set display order — app.js's
        # onRoomDrop/reorderRoom, persisted via reorder_rooms() below. `name` only breaks ties
        # among Rooms that happen to share a sort_order (e.g. two never reordered since creation).
        rooms = [dict(row) for row in conn.execute("SELECT * FROM room ORDER BY sort_order, name")]
        if keeper_scope() is not None:
            own_rooms = {e["room_id"] for e in enclosures}
            rooms = [room for room in rooms if room["id"] in own_rooms]
        for room in rooms:
            room_sensors = [dict(row) for row in conn.execute("SELECT * FROM sensor WHERE room_id = ?", (room["id"],))]
            for sensor in room_sensors:
                sensor["latest_reading"] = _latest_reading(conn, sensor)
                sensor["sparklines"] = _sparklines(conn, sensor, sensor["latest_reading"])
            room["sensor_count"] = len(room_sensors)  # unfiltered — see the Enclosure loop above
            room["sensors"] = [s for s in room_sensors if s["show_on_dashboard"]]
            # See the Enclosure loop's identical can_refresh above.
            room["can_refresh"] = any(
                s["tracking_mode"] == "smart" and is_plugin_active(s["plugin"]) for s in room["sensors"]
            )

            room_plugs = [dict(row) for row in conn.execute("SELECT * FROM plug WHERE room_id = ? ORDER BY label", (room["id"],))]
            for plug in room_plugs:
                plug["current_status"] = _current_plug_status(conn, plug)
            room["plug_count"] = len(room_plugs)
            room["plugs"] = [p for p in room_plugs if p["show_on_dashboard"]]

            room["enclosures"] = [e for e in enclosures if e["room_id"] == room["id"]]

        ungrouped = [e for e in enclosures if e["room_id"] is None]

    return {"rooms": rooms, "ungrouped": ungrouped}


def _latest_feeding_detail_any(conn, enclosure_id: int) -> dict | None:
    """The single most recent Feeding for this Enclosure, whole-enclosure or Spot-feed alike —
    unlike web/admin_queries.py's get_last_feeding_detail() (which keeps a Spot-feed's history
    scoped to its own Animal), this is the one both the Dashboard's and the Admin Enclosure page's
    "Last fed" preview want: whichever Feeding actually happened most recently. Carries
    animal_name (None for a whole-enclosure Feeding) so the caller can label who it was for.
    Takes an already-open conn so get_dashboard_data()'s per-enclosure loop above doesn't open a
    fresh connection per Enclosure just for this."""
    row = conn.execute(
        """SELECT fd.*, ce.animal_id, a.name AS animal_name
           FROM feeding_detail fd JOIN care_event ce ON ce.id = fd.care_event_id
           LEFT JOIN animal a ON a.id = ce.animal_id
           WHERE ce.enclosure_id = ? AND ce.kind = 'feeding'
           ORDER BY ce.occurred_at DESC LIMIT 1""",
        (enclosure_id,),
    ).fetchone()
    return dict(row) if row else None


def get_latest_feeding_detail_any(enclosure_id: int) -> dict | None:
    """Standalone-connection wrapper around _latest_feeding_detail_any() above, for a caller (e.g.
    web/admin_queries.py's get_enclosure()) that doesn't already have a conn open at this point."""
    with get_connection() as conn:
        return _latest_feeding_detail_any(conn, enclosure_id)


def log_care_event(enclosure_id: int, kind: str, note: str | None = None, occurred_at: str | None = None,
                    animal_id: int | None = None) -> int:
    """occurred_at lets a Care Event be backdated to when it actually happened instead of always
    being "now" — see CONTEXT.md: Care Event. Pass None (the default) to log it as now.

    animal_id is Spot-feed only (see CONTEXT.md: Spot-feed) — scopes a Feeding to one Animal in the
    Enclosure instead of the whole Enclosure. Only valid alongside kind == "feeding"; a non-None
    value for any other kind is a friendly ValueError rather than a silently-ignored form field.

    Returns the new row's id — web/admin_queries.py's log_feeding() needs it to attach a
    feeding_detail row to the care_event it just created (see CONTEXT.md: Feeding Detail)."""
    if kind not in CARE_EVENT_KINDS:
        raise ValueError(f"Unknown care event kind: {kind!r}")
    if animal_id is not None and kind != "feeding":
        raise ValueError("Spot-feed (picking one Animal) only applies to Feeding.")
    occurred_at = _normalize_datetime_local(occurred_at)
    with get_connection() as conn:
        cur = conn.execute(
            """INSERT INTO care_event (enclosure_id, animal_id, kind, occurred_at, note, logged_by_user_id, logged_via)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (enclosure_id, animal_id, kind, occurred_at, note, current_user_id(), current_logged_via()),
        )
        return cur.lastrowid


def log_reading(sensor_id: int, values: dict[str, float | None], recorded_at: str | None = None) -> None:
    """Hand-logs a Reading for a Manual Sensor (see CONTEXT.md: Reading) — reuses the same
    sensor_reading table a Smart Sensor's auto-collected Readings go into, so the dashboard's latest-
    reading and Target Range color-coding work unchanged either way. recorded_at backdates it to when
    the measurement was actually taken; pass None (the default) to log it as now.

    values maps a sensor_reading column name (e.g. "temperature_c", "ph", "tds_ppm" — see
    schemas/enclosure_types.py's TARGET_RANGE_METRICS.reading_column, the fixed set of names this
    can ever be) to the value to log, already in storage units — web/main.py's create_reading()
    does the one unit conversion needed (Fahrenheit input -> Celsius) before calling this, same as
    before this was generalized past temperature/humidity. Only non-None entries are written; a
    dict with nothing set is a friendly error rather than a Reading row with every column NULL."""
    provided = {column: value for column, value in values.items() if value is not None}
    if not provided:
        raise ValueError("Enter at least one value to log a Reading.")
    recorded_at = _normalize_datetime_local(recorded_at)
    columns = list(provided.keys())
    column_list = ", ".join(columns)
    placeholders = ", ".join("?" for _ in columns)
    with get_connection() as conn:
        conn.execute(
            f"""INSERT INTO sensor_reading (sensor_id, recorded_at, {column_list}, logged_by_user_id, logged_via)
                VALUES (?, ?, {placeholders}, ?, ?)""",
            (sensor_id, recorded_at, *provided.values(), current_user_id(), current_logged_via()),
        )


def assign_enclosure_room(enclosure_id: int, room_id: int | None) -> None:
    """Drag-and-drop Room reassignment from the dashboard (see CONTEXT.md: Room) — room_id None
    moves the Enclosure to Ungrouped. Clears fallback_sensor_id (see CONTEXT.md: Fallback Sensor)
    whenever room_id actually changes: a Fallback Sensor is scoped to a specific Room's own
    Sensors, so whatever was picked (if anything) is stale the instant the Room changes, or goes
    away entirely. A no-op drop back onto the Enclosure's current Room leaves it untouched instead
    of pointlessly clearing a Fallback Sensor selection that's still perfectly valid."""
    with get_connection() as conn:
        current = conn.execute("SELECT room_id FROM enclosure WHERE id = ?", (enclosure_id,)).fetchone()
        if current is None or current["room_id"] == room_id:
            return
        conn.execute(
            "UPDATE enclosure SET room_id = ?, fallback_sensor_id = NULL WHERE id = ?",
            (room_id, enclosure_id),
        )


def reorder_rooms(room_ids: list[int]) -> None:
    """Dashboard drag-and-drop display-order change (see CONTEXT.md: Room; web/static/app.js's
    onRoomDragStart/onRoomDrop) — room_ids is every Room's id in its new top-to-bottom order;
    each one's sort_order becomes its index in that list."""
    with get_connection() as conn:
        conn.executemany(
            "UPDATE room SET sort_order = ? WHERE id = ?",
            list(enumerate(room_ids)),
        )
