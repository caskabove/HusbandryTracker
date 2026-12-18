"""When Status Reports go out (see CONTEXT.md: Status Report, Report Window; ADR 0066; RHA-135).
Called from Ingest's loop every pass; web/status_report.py builds and renders each report.

- Each Report Time fires once a day. If more than one came due while Husbandry Tracker wasn't
  running, only the latest is sent (its Report Window covers the whole stretch), marked delayed if
  its time is more than DELAYED_AFTER past.
- A paused account, or one with no recipients, has its due times marked handled without sending,
  so un-pausing doesn't send a delayed report for a moment that was paused. The same goes for any
  time no mail account is set up.
- A failed send is retried every RETRY_EVERY for RETRY_FOR. Then the failure is shown on the
  Account page and the Admin's mail settings, the keeper is told through ntfy if they have a topic,
  and the Report Window stays where it was, so the next report covers everything since the last
  one delivered.

Sending happens in the loop itself, with mailer.SEND_TIMEOUT_SECONDS as the limit, so an
unreachable mail server holds up one Ingest pass by at most that, once per RETRY_EVERY.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from db.db import get_connection
from ingest import alerts
from web import mailer
from web import status_report as sr

RETRY_EVERY = timedelta(minutes=5)
RETRY_FOR = timedelta(minutes=30)
DELAYED_AFTER = timedelta(minutes=10)


def _due(conn, user_id: int, now: datetime) -> list[tuple[datetime, dict]]:
    due = []
    for row in conn.execute("SELECT * FROM report_time WHERE user_id = ?", (user_id,)):
        slot = sr.latest_slot(row["time_of_day"], now)
        if row["last_slot_at"] is None or sr._ts(slot) > row["last_slot_at"]:
            due.append((slot, dict(row)))
    return due


def run_due_reports(now: datetime | None = None) -> None:
    now = (now or datetime.now()).replace(microsecond=0)
    with get_connection() as conn:
        settings = dict(conn.execute("SELECT * FROM app_setting WHERE id = 1").fetchone())
        users = [dict(r) for r in conn.execute(
            "SELECT * FROM user WHERE is_active = 1 AND role IN ('admin', 'keeper') ORDER BY id")]
    account = mailer.account_from_settings(settings)
    for user in users:
        with get_connection() as conn:
            due = _due(conn, user["id"], now)
            for slot, row in due:
                conn.execute("UPDATE report_time SET last_slot_at = ? WHERE id = ?", (sr._ts(slot), row["id"]))
            recipients = _recipients(user)
            if account is None or not recipients or user["report_paused"]:
                if user["report_retry_slot"]:
                    _clear_retry(conn, user["id"])
                continue
        if due:
            slot, row = max(due, key=lambda d: d[0])
            _attempt(user, account, recipients, row["id"], row["format"], slot, now, first_at=now)
        elif user["report_retry_slot"] and user["report_retry_next_at"] <= sr._ts(now):
            with get_connection() as conn:
                row = conn.execute("SELECT format FROM report_time WHERE id = ?",
                                   (user["report_retry_time_id"],)).fetchone()
            _attempt(user, account, recipients, user["report_retry_time_id"], row["format"] if row else "brief",
                     sr._parse(user["report_retry_slot"]), now, first_at=sr._parse(user["report_retry_first_at"]))


def _recipients(user: dict) -> list[str]:
    try:
        return mailer.parse_recipients(user["report_recipients"])
    except ValueError:
        return []


def _clear_retry(conn, user_id: int) -> None:
    conn.execute("UPDATE user SET report_retry_time_id = NULL, report_retry_slot = NULL, report_retry_first_at = NULL, "
                 "report_retry_next_at = NULL WHERE id = ?", (user_id,))


def _attempt(user: dict, account, recipients: list[str], time_id: int, report_format: str, slot: datetime,
             now: datetime, first_at: datetime) -> None:
    try:
        report = sr.build_report(user, report_format, end=now, delayed=now - slot > DELAYED_AFTER)
        subject, text, html = sr.render_report(report)
        mailer.send(account, recipients, subject, text, html)
    except mailer.MailError as exc:
        _failed(user, time_id, slot, now, first_at, str(exc))
        return
    with get_connection() as conn:
        conn.execute("UPDATE user SET report_window_start = ?, report_last_sent_at = ?, report_last_error = NULL, "
                     "report_last_error_at = NULL WHERE id = ?", (report["end_at"], sr._ts(now), user["id"]))
        _clear_retry(conn, user["id"])
    print(f"[status-report] sent {report_format} report to {user['username']}'s {len(recipients)} recipient(s)")


def _failed(user: dict, time_id: int, slot: datetime, now: datetime, first_at: datetime, reason: str) -> None:
    with get_connection() as conn:
        if now - first_at < RETRY_FOR:
            conn.execute("UPDATE user SET report_retry_time_id = ?, report_retry_slot = ?, report_retry_first_at = ?, "
                         "report_retry_next_at = ? WHERE id = ?",
                         (time_id, sr._ts(slot), sr._ts(first_at), sr._ts(now + RETRY_EVERY), user["id"]))
            print(f"[status-report] {user['username']}'s report failed, retrying in "
                  f"{int(RETRY_EVERY.total_seconds() // 60)} min: {reason}")
            return
        _clear_retry(conn, user["id"])
        conn.execute("UPDATE user SET report_last_error = ?, report_last_error_at = ? WHERE id = ?",
                     (reason, sr._ts(now), user["id"]))
        conn.execute("UPDATE app_setting SET smtp_last_error = ?, smtp_last_error_at = ? WHERE id = 1",
                     (f"{user['username']}'s Status Report: {reason}", sr._ts(now)))
        print(f"[status-report] {user['username']}'s report couldn't be sent: {reason}")
        # Email can't report its own failure: tell the keeper through ntfy if they have a topic.
        if user["ntfy_topic"]:
            alerts._send_ntfy(conn, [user["ntfy_topic"]], "Husbandry Tracker: Status Report not sent",
                              f"Your {slot.strftime('%H:%M')} Status Report couldn't be emailed: {reason}", "default")
