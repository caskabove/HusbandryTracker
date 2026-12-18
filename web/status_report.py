"""Status Reports: building one, and each account's Status Report settings (see CONTEXT.md: Status
Report, Report Window, Report Format, Plug Check, Needs Attention; ADR 0066; RHA-135).

build_report() reads the database and returns a plain dict; render_report() turns it into a
subject, a plain-text body and a simple HTML body (no images, no tracking). Ingest's
ingest/status_reports.py decides when to send; the Account page's Send now uses the same two.

Times: Smart Sensor Readings and Alert history are stored in UTC, everything else in local time.
Everything here works in local time.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jinja2 import Environment, FileSystemLoader, select_autoescape

from app_paths import APP_ROOT
from db.db import get_connection
from schemas.enclosure_types import TARGET_RANGE_METRICS
from web import mailer
from web.status import Status, acknowledged_drift_status, care_interval_status, target_range_status

FORMATS = ("brief", "full")
MAX_REPORT_TIMES = 3
FIRST_WINDOW = timedelta(hours=24)
# A Report Window never reaches back further than this, e.g. after reports were paused for a month.
MAX_WINDOW = timedelta(days=7)
# A Smart Sensor Reading counts for at most this long when adding up time out of range, and a
# stretch this long with no Smart Sensor Reading at all is reported as "no readings collected".
READING_GAP = timedelta(minutes=30)
CARE_KINDS = ("feeding", "watering", "spot_clean", "deep_clean")
CARE_LABELS = {"feeding": "Feeding", "watering": "Watering", "spot_clean": "Spot clean", "deep_clean": "Deep clean"}
CONDITION_LABELS = {"unreachable": "Unreachable", "out_of_range": "Out of range",
                    "zero_power_while_on": "Drawing no power while on"}
TIMESTAMP = "%Y-%m-%d %H:%M:%S"

_env = Environment(loader=FileSystemLoader(str(APP_ROOT / "web" / "templates" / "email")),
                   autoescape=select_autoescape(["html"]), trim_blocks=True, lstrip_blocks=True)


def _ts(value: datetime) -> str:
    return value.strftime(TIMESTAMP)


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value[:19])


def _clock(value: str | None) -> str:
    """'2026-12-17 07:05:12' -> 'Thu 07:05'."""
    if not value:
        return ""
    return _parse(value).strftime("%a %H:%M")


def _duration(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() / 60 + 0.5)
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min" if minutes else f"{hours} h"


# ---- Scope ----------------------------------------------------------------------------------------

def _scope(conn, user: dict) -> tuple[list[dict], list[dict]]:
    """The account's Enclosures and the Rooms holding them. The Admin's own include Enclosures with
    no Owner yet (like Alerts); "include every keeper's Enclosures" makes it all of them."""
    if user["role"] == "admin" and user.get("report_all_enclosures"):
        rows = conn.execute("SELECT * FROM enclosure ORDER BY name")
    elif user["role"] == "admin":
        rows = conn.execute("SELECT * FROM enclosure WHERE owner_user_id = ? OR owner_user_id IS NULL "
                            "ORDER BY name", (user["id"],))
    else:
        rows = conn.execute("SELECT * FROM enclosure WHERE owner_user_id = ? ORDER BY name", (user["id"],))
    enclosures = [dict(r) for r in rows]
    room_ids = sorted({e["room_id"] for e in enclosures if e["room_id"] is not None})
    rooms = [dict(r) for r in conn.execute(
        f"SELECT * FROM room WHERE id IN ({','.join('?' * len(room_ids))}) ORDER BY name", room_ids)] if room_ids else []
    return enclosures, rooms


# ---- Sensors --------------------------------------------------------------------------------------

def _shown_metrics(sensor: dict) -> list:
    return [m for m in TARGET_RANGE_METRICS
            if m.key in ("temperature", "humidity")
            or sensor[m.min_column] is not None or sensor[m.max_column] is not None]


def _show(metric, value: float | None) -> str:
    if value is None:
        return "–"
    if metric.converts_f_c:
        value = value * 9 / 5 + 32
    unit = metric.unit.strip()
    unit = f"°{unit}" if metric.converts_f_c else unit
    text = f"{value:.{metric.decimals}f}"
    return f"{text}{unit}" if unit in ("%", "°F") else f"{text} {unit}".rstrip()


def _target(metric, sensor: dict) -> str | None:
    low, high = sensor[metric.min_column], sensor[metric.max_column]
    if low is None and high is None:
        return None
    if low is not None and high is not None:
        return f"{_show(metric, low)}–{_show(metric, high)}"
    return f"≥ {_show(metric, low)}" if low is not None else f"≤ {_show(metric, high)}"


def _readings(conn, sensor: dict, start: datetime, end: datetime) -> list[dict]:
    """Every Reading of the Sensor in the window, oldest first, with a local `at`."""
    smart = sensor["tracking_mode"] == "smart"
    local = "datetime(recorded_at, 'localtime')" if smart else "recorded_at"
    # Filter on the raw column (indexed); a day's margin covers the UTC offset either way.
    rows = conn.execute(
        f"SELECT *, {local} AS local_at FROM sensor_reading WHERE sensor_id = ? AND recorded_at >= ? "
        f"AND recorded_at <= ? ORDER BY recorded_at",
        (sensor["id"], _ts(start - timedelta(days=1)), _ts(end + timedelta(days=1))))
    return [dict(r) for r in rows if _ts(start) <= r["local_at"] <= _ts(end)]


def _sensor_report(conn, sensor: dict, start: datetime, end: datetime) -> dict:
    readings = _readings(conn, sensor, start, end)
    smart = sensor["tracking_mode"] == "smart"
    local = "datetime(recorded_at, 'localtime')" if smart else "recorded_at"
    metrics = []
    for metric in _shown_metrics(sensor):
        column = metric.reading_column
        latest = conn.execute(
            f"SELECT {column} AS value, {local} AS at FROM sensor_reading WHERE sensor_id = ? AND {column} IS NOT NULL "
            f"ORDER BY recorded_at DESC LIMIT 1", (sensor["id"],)).fetchone()
        low, high = sensor[metric.min_column], sensor[metric.max_column]
        if latest is None and low is None and high is None:
            continue  # temperature or humidity it has never reported and isn't meant to
        points = [(r["local_at"], r[column]) for r in readings if r[column] is not None]
        values = [v for _, v in points]
        current = latest["value"] if latest else None
        now_status = target_range_status(current, low, high)
        out_count = sum(1 for v in values if target_range_status(v, low, high) == Status.RED)
        out_for = timedelta()
        if smart:
            for i, (at, value) in enumerate(points):
                if target_range_status(value, low, high) != Status.RED:
                    continue
                following = _parse(points[i + 1][0]) if i + 1 < len(points) else end
                out_for += min(following - _parse(at), READING_GAP)
        if smart:
            out_text = _duration(out_for) if out_for else "never"
        else:
            out_text = f"{out_count} of {len(values)} readings" if values else "no readings"
        metrics.append({
            "label": metric.label or metric.key.upper(),
            "current": _show(metric, current),
            "current_at": _clock(latest["at"]) if latest else None,
            "low": _show(metric, min(values)) if values else None,
            "high": _show(metric, max(values)) if values else None,
            "target": _target(metric, sensor),
            "out_now": now_status == Status.RED,
            "was_out": bool(out_for) or out_count > 0,
            "out_text": out_text,
        })
    return {"id": sensor["id"], "label": sensor["label"], "smart": smart, "metrics": metrics,
            "out_now": [m for m in metrics if m["out_now"]]}


def _collection_gaps(conn, sensor_ids: list[int], start: datetime, end: datetime) -> list[str]:
    """Stretches of the window with no Smart Sensor Reading at all (Husbandry Tracker wasn't
    running, most likely), so a quiet night isn't mistaken for a good one."""
    if not sensor_ids:
        return []
    marks = ",".join("?" * len(sensor_ids))
    times = [_parse(r[0]) for r in conn.execute(
        f"SELECT datetime(recorded_at, 'localtime') AS at FROM sensor_reading WHERE sensor_id IN ({marks}) "
        f"AND recorded_at >= ? AND recorded_at <= ? ORDER BY recorded_at",
        (*sensor_ids, _ts(start - timedelta(days=1)), _ts(end + timedelta(days=1))))]
    times = [t for t in times if start <= t <= end]
    gaps, previous = [], start
    for moment in [*times, end]:
        if moment - previous >= READING_GAP:
            gaps.append(f"{previous.strftime('%a %H:%M')} to {moment.strftime('%a %H:%M')} ({_duration(moment - previous)})")
        previous = moment
    return gaps


# ---- Plugs ----------------------------------------------------------------------------------------

def _open_alerts(conn, table: str, id_column: str, ids: list[int]) -> dict[int, list[str]]:
    if not ids:
        return {}
    found: dict[int, list[str]] = {}
    for row in conn.execute(f"SELECT {id_column} AS id, condition_kind FROM {table} WHERE state = 'alerting' "
                            f"AND {id_column} IN ({','.join('?' * len(ids))})", ids):
        found.setdefault(row["id"], []).append(row["condition_kind"])
    return found


def _plug_check(conn, plug: dict, open_alerts: list[str], drift_threshold: int) -> dict:
    """Each check is True (pass), False (fail) or None (not checked: it doesn't apply, or there's
    nothing to go on yet). See CONTEXT.md: Plug Check."""
    from web.admin_queries import _attach_schedule

    checks: list[tuple[str, bool | None, str]] = []
    checks.append(("Reachable", "unreachable" not in open_alerts, "Unreachable"))
    reports_watts = conn.execute("SELECT 1 FROM plug_reading WHERE plug_id = ? AND watts IS NOT NULL LIMIT 1",
                                 (plug["id"],)).fetchone() is not None
    checks.append(("Drawing power when on", ("zero_power_while_on" not in open_alerts) if reports_watts else None,
                   "Drawing no power while on"))
    if plug["controller_kind"] == "timer":
        _attach_schedule(conn, plug)
        drifting = any(
            acknowledged_drift_status(plug[f"matched_target_{side}_time"], plug[f"detected_{side}_time"],
                                      plug[f"timer_ack_{side}_time"], drift_threshold) in (Status.YELLOW, Status.RED)
            for side in ("on", "off"))
        checks.append(("On schedule", not drifting, "Off its schedule (Timer Warning)"))
    else:
        checks.append(("On schedule", None, ""))
    if plug["always_on"] and plug["controller_kind"] == "none":
        last = conn.execute("SELECT is_on FROM plug_state_transition WHERE plug_id = ? ORDER BY recorded_at DESC "
                            "LIMIT 1", (plug["id"],)).fetchone()
        checks.append(("Always On is on", None if last is None else bool(last["is_on"]), "Always On plug is off"))
    else:
        checks.append(("Always On is on", None, ""))
    problems = [problem for _, result, problem in checks if result is False]
    return {"id": plug["id"], "label": plug["label"], "purpose": plug["purpose"], "ok": not problems,
            "problems": problems,
            "checks": [{"name": name, "result": "pass" if r else ("fail" if r is False else "not checked")}
                       for name, r, _ in checks]}


# ---- Full-only sections ---------------------------------------------------------------------------

def _who(row) -> str:
    name = row["logged_by"] or ""
    if name and row["via"] == "assistant":
        return f"{name} via AI Assistant"
    return name


def _logged(conn, enclosure_ids: list[int], start: datetime, end: datetime) -> list[dict]:
    if not enclosure_ids:
        return []
    marks = ",".join("?" * len(enclosure_ids))
    window = (_ts(start), _ts(end))
    who = "(SELECT username FROM user WHERE id = x.logged_by_user_id) AS logged_by"
    entries = []
    for row in conn.execute(
            f"SELECT x.*, e.name AS enclosure, a.name AS animal, fd.food, fd.count, fd.result, {who}, "
            f"x.logged_via AS via FROM care_event x JOIN enclosure e ON e.id = x.enclosure_id "
            f"LEFT JOIN animal a ON a.id = x.animal_id LEFT JOIN feeding_detail fd ON fd.care_event_id = x.id "
            f"WHERE x.enclosure_id IN ({marks}) AND x.occurred_at BETWEEN ? AND ?", (*enclosure_ids, *window)):
        detail = CARE_LABELS.get(row["kind"], row["kind"])
        if row["kind"] == "feeding" and (row["food"] or row["result"] == "refused"):
            food = " ".join(str(p) for p in (row["count"], row["food"]) if p)
            detail += f": {food}" if food else ""
            detail += " (refused)" if row["result"] == "refused" else ""
        if row["animal"]:
            detail += f" ({row['animal']})"
        if row["note"]:
            detail += f" – {row['note']}"
        entries.append({"at": row["occurred_at"], "where": row["enclosure"], "what": detail, "who": _who(row)})
    for row in conn.execute(
            f"SELECT x.*, e.name AS enclosure, {who}, x.logged_via AS via FROM enclosure_note x "
            f"JOIN enclosure e ON e.id = x.enclosure_id WHERE x.enclosure_id IN ({marks}) AND x.occurred_at BETWEEN ? AND ?",
            (*enclosure_ids, *window)):
        entries.append({"at": row["occurred_at"], "where": row["enclosure"], "what": f"Note: {row['note']}",
                        "who": _who(row)})
    for row in conn.execute(
            f"SELECT x.*, e.name AS enclosure, p.name AS plant, {who}, NULL AS via FROM plant_health_log x "
            f"JOIN enclosure e ON e.id = x.enclosure_id LEFT JOIN plant p ON p.id = x.plant_id "
            f"WHERE x.enclosure_id IN ({marks}) AND x.occurred_at BETWEEN ? AND ?", (*enclosure_ids, *window)):
        entries.append({"at": row["occurred_at"], "where": row["enclosure"],
                        "what": f"Plant health{' (' + row['plant'] + ')' if row['plant'] else ''}: {row['note']}",
                        "who": _who(row)})
    for row in conn.execute(
            f"SELECT x.*, e.name AS enclosure, a.name AS animal, {who}, x.logged_via AS via FROM animal_log x "
            f"JOIN animal a ON a.id = x.animal_id JOIN enclosure e ON e.id = a.enclosure_id "
            f"WHERE a.enclosure_id IN ({marks}) AND x.occurred_at BETWEEN ? AND ?", (*enclosure_ids, *window)):
        parts = [f"{row['weight_g']:g} g" if row["weight_g"] is not None else None,
                 f"{row['length_cm']:g} cm" if row["length_cm"] is not None else None,
                 f"count {row['count']}" if row["count"] is not None else None,
                 row["condition"], row["note"]]
        entries.append({"at": row["occurred_at"], "where": row["enclosure"],
                        "what": f"{row['animal']}: " + ", ".join(p for p in parts if p), "who": _who(row)})
    for row in conn.execute(
            f"SELECT x.*, e.name AS enclosure, a.name AS animal, {who}, x.logged_via AS via FROM shed_log x "
            f"JOIN animal a ON a.id = x.animal_id JOIN enclosure e ON e.id = a.enclosure_id "
            f"WHERE a.enclosure_id IN ({marks}) AND x.occurred_at BETWEEN ? AND ?", (*enclosure_ids, *window)):
        what = f"{row['animal']}: {row['completeness']} shed"
        if row["stuck_locations"]:
            what += f" (stuck: {row['stuck_locations'].replace(',', ', ')})"
        entries.append({"at": row["occurred_at"], "where": row["enclosure"], "what": what, "who": _who(row)})
    entries.sort(key=lambda e: e["at"])
    for entry in entries:
        entry["at"] = _clock(entry["at"])
    return entries


def _care_due(conn, enclosures: list[dict], now: datetime) -> list[dict]:
    due = []
    for enclosure in enclosures:
        for kind in CARE_KINDS:
            interval = enclosure[f"{kind}_interval_days"]
            last = conn.execute("SELECT MAX(occurred_at) FROM care_event WHERE enclosure_id = ? AND kind = ?",
                                (enclosure["id"], kind)).fetchone()[0]
            days = None if last is None else (now.date() - _parse(last).date()).days
            status = care_interval_status(days, interval, enclosure[f"{kind}_nag_count"])
            if status in (Status.YELLOW, Status.RED):
                due.append({"enclosure": enclosure["name"], "kind": CARE_LABELS[kind], "overdue": status == Status.RED,
                            "since": "never logged" if days is None else f"{days} days ago",
                            "interval": interval})
    return due


def _alert_history(conn, sensor_ids: list[int], plug_ids: list[int], start: datetime, end: datetime) -> list[dict]:
    rows = conn.execute(
        "SELECT *, datetime(recorded_at, 'localtime') AS local_at FROM alert_history "
        "WHERE recorded_at >= ? AND recorded_at <= ? ORDER BY recorded_at",
        (_ts(start - timedelta(days=1)), _ts(end + timedelta(days=1))))
    found = []
    for row in rows:
        ids = sensor_ids if row["entity_kind"] == "sensor" else plug_ids
        if row["entity_id"] in ids and _ts(start) <= row["local_at"] <= _ts(end):
            found.append({"at": _clock(row["local_at"]), "event": row["event"], "subject": row["subject"],
                          "message": row["message"]})
    return found


# ---- The report -----------------------------------------------------------------------------------

def build_report(user: dict, report_format: str, start: datetime | None = None, end: datetime | None = None,
                 delayed: bool = False, test: bool = False) -> dict:
    """Everything one Status Report says. start defaults to the account's Report Window start."""
    if report_format not in FORMATS:
        raise ValueError(f"Unknown Report Format: {report_format}")
    end = end or datetime.now().replace(microsecond=0)
    if start is None:
        start = _parse(user["report_window_start"]) if user.get("report_window_start") else end - FIRST_WINDOW
    capped = end - start > MAX_WINDOW
    start = max(start, end - MAX_WINDOW)
    full = report_format == "full"
    with get_connection() as conn:
        drift = conn.execute("SELECT schedule_drift_threshold_minutes FROM app_setting WHERE id = 1").fetchone()[0]
        enclosures, rooms = _scope(conn, user)
        enclosure_ids = [e["id"] for e in enclosures]
        room_ids = [r["id"] for r in rooms]
        enc_marks, room_marks = ",".join("?" * len(enclosure_ids)), ",".join("?" * len(room_ids))
        sensors = [dict(r) for r in conn.execute(
            f"SELECT * FROM sensor WHERE enclosure_id IN ({enc_marks}) ORDER BY label", enclosure_ids)] if enclosure_ids else []
        room_sensors = [dict(r) for r in conn.execute(
            f"SELECT * FROM sensor WHERE enclosure_id IS NULL AND room_id IN ({room_marks}) ORDER BY label",
            room_ids)] if room_ids else []
        plugs = [dict(r) for r in conn.execute(
            f"SELECT DISTINCT p.*, pe.enclosure_id AS for_enclosure FROM plug p JOIN plug_enclosure pe ON pe.plug_id = p.id "
            f"WHERE pe.enclosure_id IN ({enc_marks}) ORDER BY p.label", enclosure_ids)] if enclosure_ids else []
        room_plugs = [dict(r) for r in conn.execute(
            f"SELECT * FROM plug WHERE room_id IN ({room_marks}) ORDER BY label", room_ids)] if room_ids else []
        all_sensors = sensors + room_sensors
        sensor_alerts = _open_alerts(conn, "sensor_alert_state", "sensor_id", [s["id"] for s in all_sensors])
        smart_plugs = {p["id"]: p for p in plugs + room_plugs if p["tracking_mode"] == "smart"}
        plug_alerts = _open_alerts(conn, "plug_alert_state", "plug_id", list(smart_plugs))
        checks = {pid: _plug_check(conn, dict(p), plug_alerts.get(pid, []), drift) for pid, p in smart_plugs.items()}

        def sensor_block(sensor: dict) -> dict:
            block = _sensor_report(conn, sensor, start, end)
            block["alerts"] = [CONDITION_LABELS.get(c, c) for c in sensor_alerts.get(sensor["id"], [])
                               if c != "out_of_range"]
            return block

        sections = []
        for enclosure in enclosures:
            own_plugs = [checks[p["id"]] for p in plugs if p["for_enclosure"] == enclosure["id"] and p["id"] in checks]
            sections.append({"name": enclosure["name"], "kind": "enclosure",
                             "sensors": [sensor_block(s) for s in sensors if s["enclosure_id"] == enclosure["id"]],
                             "plugs": own_plugs})
        for room in rooms:
            sections.append({"name": f"{room['name']} (Room)", "kind": "room",
                             "sensors": [sensor_block(s) for s in room_sensors if s["room_id"] == room["id"]],
                             "plugs": [checks[p["id"]] for p in room_plugs if p["id"] in checks]})

        attention: list[str] = []
        for section in sections:
            for block in section["sensors"]:
                problems = [f"{m['label']} {m['current']}" + (f" (target {m['target']})" if m["target"] else "")
                            for m in block["out_now"]] + block["alerts"]
                if problems:
                    attention.append(f"{block['label']}: " + "; ".join(problems))
        for check in checks.values():
            if not check["ok"]:
                attention.append(f"{check['label']}: " + "; ".join(check["problems"]))
        care_due = _care_due(conn, enclosures, end) if full else []
        if full:
            attention += [f"{c['enclosure']}: {c['kind']} overdue ({c['since']}, every {c['interval']} days)"
                          for c in care_due if c["overdue"]]
        smart_ids = [s["id"] for s in all_sensors if s["tracking_mode"] == "smart"]
        report = {
            "username": user["username"], "format": report_format, "full": full, "delayed": delayed, "test": test,
            "start": _clock(_ts(start)), "end": _clock(_ts(end)), "start_at": _ts(start), "end_at": _ts(end),
            "first": not user.get("report_window_start"), "capped": capped,
            "sections": sections, "attention": attention,
            "plug_total": len(checks), "plugs_failing": [c for c in checks.values() if not c["ok"]],
            "gaps": _collection_gaps(conn, smart_ids, start, end),
            "alerts": _alert_history(conn, [s["id"] for s in all_sensors], list(smart_plugs), start, end) if full else [],
            "logged": _logged(conn, enclosure_ids, start, end) if full else [],
            "care_due": care_due,
            "all_enclosures": user["role"] == "admin" and bool(user.get("report_all_enclosures")),
        }
    return report


def subject_for(report: dict) -> str:
    count = len(report["attention"])
    verdict = "✅ All OK" if not count else f"⚠ {count} need{'s' if count == 1 else ''} attention"
    label = "Full" if report["full"] else "Brief"
    extra = " (delayed)" if report["delayed"] else (" (test)" if report["test"] else "")
    return f"{verdict}: Husbandry Tracker {label} report{extra}"


def render_report(report: dict) -> tuple[str, str, str]:
    """(subject, plain text, HTML)."""
    context = {"r": report, "subject": subject_for(report)}
    return (context["subject"], _env.get_template("status_report.txt").render(context),
            _env.get_template("status_report.html").render(context))


# ---- Each account's settings ---------------------------------------------------------------------

def latest_slot(time_of_day: str, now: datetime) -> datetime:
    """The most recent moment, at or before now, that a daily 'HH:MM' Report Time fell on."""
    hour, minute = int(time_of_day[:2]), int(time_of_day[3:5])
    slot = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return slot if slot <= now else slot - timedelta(days=1)


def get_settings(user_id: int) -> dict:
    with get_connection() as conn:
        user = dict(conn.execute("SELECT * FROM user WHERE id = ?", (user_id,)).fetchone())
        times = [dict(r) for r in conn.execute(
            "SELECT * FROM report_time WHERE user_id = ? ORDER BY time_of_day", (user_id,))]
    return {"recipients": user["report_recipients"] or "", "paused": bool(user["report_paused"]),
            "all_enclosures": bool(user["report_all_enclosures"]), "times": times,
            "last_sent_at": user["report_last_sent_at"], "last_error": user["report_last_error"],
            "last_error_at": user["report_last_error_at"], "retrying": user["report_retry_slot"] is not None}


def save_settings(user_id: int, recipients: str, times: list[tuple[str, str]], paused: bool,
                  all_enclosures: bool = False, now: datetime | None = None) -> None:
    """Recipients (one per line), up to three (HH:MM, format) Report Times (blank times dropped),
    the pause switch, and for the Admin "include every keeper's Enclosures". A new Report Time
    starts from the next time it comes round, never from a moment already past today."""
    now = now or datetime.now()
    addresses = mailer.parse_recipients(recipients)
    cleaned: list[tuple[str, str]] = []
    for time_of_day, report_format in times:
        time_of_day = (time_of_day or "").strip()
        if not time_of_day:
            continue
        try:
            parsed = datetime.strptime(time_of_day[:5], "%H:%M")
        except ValueError:
            raise ValueError(f"\"{time_of_day}\" isn't a time of day (HH:MM).") from None
        time_of_day = parsed.strftime("%H:%M")
        if report_format not in FORMATS:
            raise ValueError("Pick Brief or Full for each Report Time.")
        if time_of_day in (t for t, _ in cleaned):
            raise ValueError(f"{time_of_day} is listed twice.")
        cleaned.append((time_of_day, report_format))
    if len(cleaned) > MAX_REPORT_TIMES:
        raise ValueError(f"At most {MAX_REPORT_TIMES} Report Times a day.")
    if cleaned and not addresses:
        raise ValueError("Add at least one email address to send the reports to.")
    with get_connection() as conn:
        user = conn.execute("SELECT role FROM user WHERE id = ?", (user_id,)).fetchone()
        if user is None or user["role"] not in ("admin", "keeper"):
            raise ValueError("Guest Accounts get no Status Report.")
        kept = {r["time_of_day"]: r["last_slot_at"] for r in conn.execute(
            "SELECT time_of_day, last_slot_at FROM report_time WHERE user_id = ?", (user_id,))}
        conn.execute("DELETE FROM report_time WHERE user_id = ?", (user_id,))
        for time_of_day, report_format in cleaned:
            last_slot = kept.get(time_of_day) or _ts(latest_slot(time_of_day, now))
            conn.execute("INSERT INTO report_time (user_id, time_of_day, format, last_slot_at) VALUES (?, ?, ?, ?)",
                         (user_id, time_of_day, report_format, last_slot))
        conn.execute("UPDATE user SET report_recipients = ?, report_paused = ?, report_all_enclosures = ? WHERE id = ?",
                     ("\n".join(addresses) or None, int(paused), int(all_enclosures and user["role"] == "admin"),
                      user_id))


def get_user(user_id: int) -> dict:
    with get_connection() as conn:
        return dict(conn.execute("SELECT * FROM user WHERE id = ?", (user_id,)).fetchone())


def send_now(user_id: int, report_format: str) -> None:
    """Send now: a report of the current Report Window, on demand. It doesn't count toward the
    three a day or move the window forward. Raises ValueError or mailer.MailError."""
    user = get_user(user_id)
    recipients = mailer.parse_recipients(user["report_recipients"])
    if not recipients:
        raise ValueError("Add at least one email address first.")
    account = mailer.account_from_settings(_app_settings())
    if account is None:
        raise ValueError("The Admin hasn't set up the mail account yet (App Admin, Email for Status Reports).")
    subject, text, html = render_report(build_report(user, report_format, test=True))
    mailer.send(account, recipients, subject, text, html)


def _app_settings() -> dict:
    with get_connection() as conn:
        return dict(conn.execute("SELECT * FROM app_setting WHERE id = 1").fetchone())


# ---- The install's mail account (App Admin) ---------------------------------------------------------

def mail_settings() -> dict:
    """For the Admin page: everything but the password, which is only "set" or not."""
    settings = _app_settings()
    return {"host": settings["smtp_host"] or "", "port": settings["smtp_port"] or 587,
            "security": settings["smtp_security"] or "starttls", "username": settings["smtp_username"] or "",
            "sender": settings["smtp_from"] or "", "password_set": bool(settings["smtp_password"]),
            "last_error": settings["smtp_last_error"], "last_error_at": settings["smtp_last_error_at"],
            "configured": mailer.account_from_settings(settings) is not None}


def save_mail_settings(host: str, port: int, security: str, username: str, password: str, sender: str,
                       clear_password: bool = False) -> None:
    """A blank password keeps the saved one (the page never shows it)."""
    host, username, sender = host.strip(), username.strip(), sender.strip()
    if security not in mailer.SECURITY_CHOICES:
        raise ValueError("Pick a connection security option.")
    if not 1 <= int(port) <= 65535:
        raise ValueError("The port is a number from 1 to 65535.")
    if sender and not mailer.is_email(sender):
        raise ValueError("The From address isn't an email address.")
    if mailer.is_outlook_family(host) or mailer.is_outlook_family(username):
        raise ValueError(mailer.OUTLOOK_NOTE)
    with get_connection() as conn:
        conn.execute("UPDATE app_setting SET smtp_host = ?, smtp_port = ?, smtp_security = ?, smtp_username = ?, "
                     "smtp_from = ? WHERE id = 1", (host or None, int(port), security, username or None, sender or None))
        if clear_password:
            conn.execute("UPDATE app_setting SET smtp_password = NULL WHERE id = 1")
        elif password:
            conn.execute("UPDATE app_setting SET smtp_password = ? WHERE id = 1", (password,))


def send_test_email(to: str) -> None:
    if not mailer.is_email(to):
        raise ValueError("Enter the address to send the test to.")
    account = mailer.account_from_settings(_app_settings())
    if account is None:
        raise ValueError("Fill in the server, username and app password first.")
    mailer.send(account, [to.strip()], "Husbandry Tracker test email",
                "This is a test from Husbandry Tracker. Status Reports will be sent from this account.")
