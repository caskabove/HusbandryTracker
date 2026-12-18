"""Status Reports (see CONTEXT.md: Status Report, Report Window, Report Format, Plug Check, Needs
Attention; ADR 0066; RHA-135).

Alice is the Admin; Bob is a Keeper with one Enclosure ("Bob tank", in the Rack Room) holding a
Smart Sensor and a Smart Plug; Carol is another Keeper with her own Enclosure. Nothing is really
emailed: mailer.send is replaced by a recorder.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

import pytest
from starlette.testclient import TestClient

from db.db import backup_database, get_connection
from ingest import alerts, status_reports
from web import auth_queries as authq
from web import mailer
from web import status_report as sr

NOW = datetime(2026, 12, 17, 7, 0, 30)


@pytest.fixture
def sent(monkeypatch):
    outbox: list[dict] = []

    def fake_send(account, recipients, subject, text, html=None):
        outbox.append({"to": recipients, "subject": subject, "text": text, "html": html})
    monkeypatch.setattr(mailer, "send", fake_send)
    return outbox


@pytest.fixture
def home(temp_db):
    ids = {name: authq.create_user(name, f"{name}-password", role)
           for name, role in (("alice", "admin"), ("bob", "keeper"), ("carol", "keeper"))}
    with get_connection() as conn:
        def insert(sql, params=()):
            return conn.execute(sql, params).lastrowid
        conn.execute("UPDATE app_setting SET smtp_host = 'smtp.example.com', smtp_username = 'ht@example.com', "
                     "smtp_password = 'app-pass' WHERE id = 1")
        ids["rack"] = insert("INSERT INTO room (name) VALUES ('Rack')")
        ids["bob_tank"] = insert("INSERT INTO enclosure (name, room_id, owner_user_id) VALUES ('Bob tank', ?, ?)",
                                 (ids["rack"], ids["bob"]))
        ids["carol_tank"] = insert("INSERT INTO enclosure (name, owner_user_id) VALUES ('Carol tank', ?)", (ids["carol"],))
        # 25-30 °C target.
        ids["bob_probe"] = insert(
            "INSERT INTO sensor (enclosure_id, label, tracking_mode, plugin, external_id, target_temp_min_c, target_temp_max_c) "
            "VALUES (?, 'Bob probe', 'smart', 'govee_ble', 'AA', 25, 30)", (ids["bob_tank"],))
        ids["carol_probe"] = insert(
            "INSERT INTO sensor (enclosure_id, label, tracking_mode, target_temp_min_c, target_temp_max_c) "
            "VALUES (?, 'Carol probe', 'manual', 25, 30)", (ids["carol_tank"],))
        ids["rack_air"] = insert("INSERT INTO sensor (room_id, label, tracking_mode) VALUES (?, 'Rack air', 'manual')",
                                 (ids["rack"],))
        ids["bob_heat"] = insert("INSERT INTO plug (label, purpose, tracking_mode, plugin, external_id, always_on) "
                                 "VALUES ('Bob heat', 'heat', 'smart', 'kasa_lan', 'p1', 1)")
        conn.execute("INSERT INTO plug_enclosure (plug_id, enclosure_id) VALUES (?, ?)", (ids["bob_heat"], ids["bob_tank"]))
        conn.execute("INSERT INTO plug_state_transition (plug_id, recorded_at, is_on) VALUES (?, '2026-12-16 00:00:00', 1)",
                     (ids["bob_heat"],))
    return ids


def _utc(local: str) -> str:
    """A local time as the UTC a Smart Sensor Reading is stored in."""
    return datetime.fromisoformat(local).astimezone().astimezone(__import__("datetime").timezone.utc).strftime(sr.TIMESTAMP)


def _smart_reading(sensor_id: int, local: str, temperature_c: float) -> None:
    with get_connection() as conn:
        conn.execute("INSERT INTO sensor_reading (sensor_id, recorded_at, temperature_c) VALUES (?, ?, ?)",
                     (sensor_id, _utc(local), temperature_c))


def _set_up_reports(user_id: int, times=(("07:00", "brief"),), recipients="bob@example.com", now=NOW - timedelta(days=1)):
    sr.save_settings(user_id, recipients, list(times), paused=False, now=now)


# ---- The report itself ----------------------------------------------------------------------------

def test_a_brief_report_shows_each_sensor_over_the_window_and_a_one_line_plug_check(home):
    # Every 10 minutes from 03:00 to 07:00; too cold (20 °C) from 03:00 to 03:50, fine after.
    for minute in range(0, 241, 10):
        at = datetime(2026, 12, 17, 3, 0) + timedelta(minutes=minute)
        _smart_reading(home["bob_probe"], at.strftime(sr.TIMESTAMP), 20 if minute < 60 else 27)
    report = sr.build_report(sr.get_user(home["bob"]), "brief", start=datetime(2026, 12, 17, 3, 0), end=NOW)
    [enclosure, room] = report["sections"]
    assert enclosure["name"] == "Bob tank" and room["name"] == "Rack (Room)"
    [probe] = enclosure["sensors"]
    temperature = probe["metrics"][0]
    assert (temperature["current"], temperature["low"], temperature["high"]) == ("80.6°F", "68.0°F", "80.6°F")
    assert temperature["target"] == "77.0°F–86.0°F" and temperature["out_text"] == "1 h"
    assert not temperature["out_now"]
    # Recovered since, so it doesn't count; the Always On plug is on, so it passes.
    assert report["attention"] == []
    subject, text, html = sr.render_report(report)
    assert subject.startswith("✅ All OK: Husbandry Tracker Brief report")
    assert "All 1 Smart Plug OK" in text and "Bob probe" in html
    assert "LOGGED IN THIS WINDOW" not in text  # Brief leaves the Full sections out


def test_a_keeper_sees_only_their_own_enclosures_plus_their_rooms(home):
    report = sr.build_report(sr.get_user(home["bob"]), "brief", end=NOW)
    names = [s["name"] for s in report["sections"]]
    assert names == ["Bob tank", "Rack (Room)"]
    admin = sr.build_report(sr.get_user(home["alice"]), "brief", end=NOW)
    assert [s["name"] for s in admin["sections"]] == []  # the Admin owns none of them
    with get_connection() as conn:
        conn.execute("UPDATE user SET report_all_enclosures = 1 WHERE id = ?", (home["alice"],))
    admin = sr.build_report(sr.get_user(home["alice"]), "brief", end=NOW)
    assert [s["name"] for s in admin["sections"]] == ["Bob tank", "Carol tank", "Rack (Room)"]


def test_needs_attention_counts_only_whats_wrong_now(home):
    _smart_reading(home["bob_probe"], "2026-12-17 06:50:00", 35)  # too hot now
    with get_connection() as conn:
        conn.execute("INSERT INTO plug_alert_state (plug_id, condition_kind, state) VALUES (?, 'unreachable', 'alerting')",
                     (home["bob_heat"],))
        conn.execute("INSERT INTO plug_state_transition (plug_id, recorded_at, is_on) VALUES (?, '2026-12-17 01:00:00', 0)",
                     (home["bob_heat"],))
    report = sr.build_report(sr.get_user(home["bob"]), "brief", end=NOW)
    assert report["attention"] == ["Bob probe: Temperature 95.0°F (target 77.0°F–86.0°F)",
                                   "Bob heat: Unreachable; Always On plug is off"]
    assert sr.subject_for(report).startswith("⚠ 2 need attention")


def test_a_plug_check_that_doesnt_apply_is_not_checked_never_a_pass(home):
    report = sr.build_report(sr.get_user(home["bob"]), "full", end=NOW)
    checks = {c["name"]: c["result"] for c in report["sections"][0]["plugs"][0]["checks"]}
    assert checks == {"Reachable": "pass", "Drawing power when on": "not checked",
                      "On schedule": "not checked", "Always On is on": "pass"}


def test_a_full_report_adds_alerts_logged_entries_and_overdue_care(home):
    with get_connection() as conn:
        conn.execute("INSERT INTO care_event (enclosure_id, kind, occurred_at, logged_by_user_id, logged_via) "
                     "VALUES (?, 'watering', '2026-12-16 20:00:00', ?, 'assistant')", (home["bob_tank"], home["bob"]))
        conn.execute("INSERT INTO care_event (enclosure_id, kind, occurred_at) VALUES (?, 'feeding', '2026-12-01 12:00:00')",
                     (home["bob_tank"],))
        conn.execute("INSERT INTO enclosure_note (enclosure_id, note, occurred_at, logged_by_user_id) "
                     "VALUES (?, 'Misted', '2026-12-17 06:00:00', ?)", (home["bob_tank"], home["alice"]))
        conn.execute("INSERT INTO alert_history (entity_kind, entity_id, condition_kind, event, subject, message, recorded_at) "
                     "VALUES ('plug', ?, 'unreachable', 'fired', 'Bob heat', 'Not seen for 10 min', ?)",
                     (home["bob_heat"], _utc("2026-12-17 02:00:00")))
    report = sr.build_report(sr.get_user(home["bob"]), "full", end=NOW)
    assert [(e["what"], e["who"]) for e in report["logged"]] == [("Watering", "bob via AI Assistant"),
                                                                ("Note: Misted", "alice")]
    assert [(a["event"], a["subject"]) for a in report["alerts"]] == [("fired", "Bob heat")]
    overdue = [c for c in report["care_due"] if c["overdue"]]
    assert ("Feeding", "16 days ago") in [(c["kind"], c["since"]) for c in overdue]
    assert any("Feeding overdue" in item for item in report["attention"])
    # Brief leaves overdue care out of the verdict.
    assert not any("overdue" in item for item in sr.build_report(sr.get_user(home["bob"]), "brief", end=NOW)["attention"])


def test_a_stretch_with_no_readings_is_stated(home):
    _smart_reading(home["bob_probe"], "2026-12-17 01:00:00", 27)
    _smart_reading(home["bob_probe"], "2026-12-17 06:55:00", 27)
    report = sr.build_report(sr.get_user(home["bob"]), "brief", start=datetime(2026, 12, 17, 0, 50), end=NOW)
    assert report["gaps"] == ["Thu 01:00 to Thu 06:55 (5 h 55 min)"]


# ---- When reports go out ---------------------------------------------------------------------------

def test_a_report_time_fires_once_and_moves_the_window(home, sent):
    _set_up_reports(home["bob"])
    status_reports.run_due_reports(now=NOW)
    status_reports.run_due_reports(now=NOW + timedelta(minutes=1))
    assert len(sent) == 1 and sent[0]["to"] == ["bob@example.com"]
    assert "(delayed)" not in sent[0]["subject"]
    user = sr.get_user(home["bob"])
    assert user["report_window_start"] == "2026-12-17 07:00:30"


def test_a_new_report_time_never_fires_for_a_moment_already_past(home, sent):
    _set_up_reports(home["bob"], times=(("06:00", "brief"),), now=NOW)
    status_reports.run_due_reports(now=NOW)
    assert sent == []


def test_after_downtime_only_the_latest_due_report_is_sent_marked_delayed(home, sent):
    _set_up_reports(home["bob"], times=(("07:00", "brief"), ("13:00", "full")))
    status_reports.run_due_reports(now=datetime(2026, 12, 17, 14, 30))
    assert len(sent) == 1
    assert "Full report (delayed)" in sent[0]["subject"]


def test_paused_reports_are_skipped_not_sent_later(home, sent):
    _set_up_reports(home["bob"])
    with get_connection() as conn:
        conn.execute("UPDATE user SET report_paused = 1 WHERE id = ?", (home["bob"],))
    status_reports.run_due_reports(now=NOW)
    with get_connection() as conn:
        conn.execute("UPDATE user SET report_paused = 0 WHERE id = ?", (home["bob"],))
    status_reports.run_due_reports(now=NOW + timedelta(minutes=5))
    assert sent == []


def test_a_failed_send_is_retried_then_reported_through_ntfy(home, monkeypatch):
    _set_up_reports(home["bob"])
    with get_connection() as conn:
        conn.execute("UPDATE user SET ntfy_topic = 'bob-topic' WHERE id = ?", (home["bob"],))
    attempts, pushes = [], []

    def failing_send(*args, **kwargs):
        attempts.append(1)
        raise mailer.MailError("Couldn't reach smtp.example.com:587")
    monkeypatch.setattr(mailer, "send", failing_send)
    monkeypatch.setattr(alerts, "_send_ntfy", lambda conn, topics, title, message, priority: pushes.append((topics, title)))
    moment = NOW
    for _ in range(8):  # every 5 minutes for 35 minutes
        status_reports.run_due_reports(now=moment)
        moment += timedelta(minutes=5)
    assert len(attempts) == 7  # the first try plus retries until 30 minutes had passed
    user = sr.get_user(home["bob"])
    assert user["report_last_error"].startswith("Couldn't reach")
    assert user["report_window_start"] is None  # the window didn't move forward
    assert user["report_retry_slot"] is None
    assert pushes == [(["bob-topic"], "Husbandry Tracker: Status Report not sent")]
    assert "bob's Status Report" in sr.mail_settings()["last_error"]


def test_a_retry_that_succeeds_clears_the_failure(home, monkeypatch, sent):
    _set_up_reports(home["bob"])
    real = mailer.send

    def fail_once(*args, **kwargs):
        monkeypatch.setattr(mailer, "send", real)
        raise mailer.MailError("temporary")
    monkeypatch.setattr(mailer, "send", fail_once)
    status_reports.run_due_reports(now=NOW)
    assert sr.get_settings(home["bob"])["retrying"]
    status_reports.run_due_reports(now=NOW + timedelta(minutes=5))
    assert len(sent) == 1 and not sr.get_settings(home["bob"])["retrying"]


# ---- Settings --------------------------------------------------------------------------------------

def test_settings_allow_three_times_and_need_a_recipient(home):
    with pytest.raises(ValueError, match="At most 3"):
        sr.save_settings(home["bob"], "bob@example.com",
                         [("07:00", "brief"), ("12:00", "brief"), ("18:00", "full"), ("21:00", "full")], False)
    with pytest.raises(ValueError, match="email address"):
        sr.save_settings(home["bob"], "", [("07:00", "brief")], False)
    with pytest.raises(ValueError, match="isn't an email"):
        sr.save_settings(home["bob"], "not-an-address", [("07:00", "brief")], False)
    sr.save_settings(home["bob"], "bob@example.com\nsitter@example.com", [("07:00", "brief"), ("", "full")], False)
    settings = sr.get_settings(home["bob"])
    assert settings["recipients"] == "bob@example.com\nsitter@example.com"
    assert [(t["time_of_day"], t["format"]) for t in settings["times"]] == [("07:00", "brief")]


def test_outlook_family_accounts_are_refused_with_the_reason(home):
    with pytest.raises(ValueError, match="Microsoft"):
        sr.save_mail_settings("smtp-mail.outlook.com", 587, "starttls", "me@outlook.com", "x", "")
    with pytest.raises(ValueError, match="Microsoft"):
        sr.save_mail_settings("smtp.example.com", 587, "starttls", "me@msn.com", "x", "")


def test_the_mail_password_is_kept_on_a_blank_save_and_left_out_of_backups(home, tmp_path):
    sr.save_mail_settings("smtp.gmail.com", 587, "starttls", "ht@gmail.com", "", "")
    assert sr.mail_settings()["password_set"]
    backup = tmp_path / "backup.db"
    backup_database(backup)
    with sqlite3.connect(backup) as conn:
        assert conn.execute("SELECT smtp_password, smtp_host FROM app_setting").fetchone() == (None, "smtp.gmail.com")
    assert sr.mail_settings()["password_set"]  # the live database keeps it


def test_an_alert_firing_and_resolving_is_kept_in_history(home):
    with get_connection() as conn:
        alerts._advance(conn, "plug_alert_state", "plug_id", home["bob_heat"], "unreachable", True,
                        "Bob heat", "Not seen", "Back", already_debounced=True)
        alerts._advance(conn, "plug_alert_state", "plug_id", home["bob_heat"], "unreachable", False,
                        "Bob heat", "Not seen", "Back")
        rows = conn.execute("SELECT event, message FROM alert_history ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [("fired", "Not seen"), ("resolved", "Back")]


# ---- Pages -------------------------------------------------------------------------------------------

def _client() -> TestClient:
    from web.main import app
    return TestClient(app, follow_redirects=False)


def _login(client: TestClient, username: str) -> None:
    assert client.post("/login", data={"username": username, "password": f"{username}-password", "next": ""}).status_code == 303


def test_the_account_page_saves_reports_and_sends_one_now(home, sent):
    with _client() as client:
        _login(client, "bob")
        assert "Status Reports" in client.get("/account").text
        response = client.post("/account/reports", data={"recipients": "bob@example.com", "time_1": "07:00",
                                                         "format_1": "full", "time_2": "", "format_2": "brief"})
        assert "notice=" in response.headers["location"]
        client.post("/account/reports/send-now", data={"format": "brief"})
    assert len(sent) == 1 and sent[0]["subject"].endswith("Brief report (test)")
    assert sr.get_user(home["bob"])["report_window_start"] is None  # Send now doesn't move the window


def test_a_guest_gets_no_status_reports(home):
    authq.set_guest_account(home["bob"], True, "editable", "sitter-password")
    with _client() as client:
        assert client.post("/login", data={"username": "bob-guest", "password": "sitter-password", "next": ""}).status_code == 303
        assert "Status Reports" not in client.get("/account").text
        assert client.post("/account/reports", data={"recipients": "x@example.com"}).status_code in (303, 403)
    assert sr.get_settings(home["bob"])["recipients"] == ""


def test_only_the_admin_sets_up_the_mail_account(home):
    with _client() as client:
        _login(client, "bob")
        assert client.post("/admin/settings/mail", data={"smtp_host": "evil.example.com"}).status_code in (303, 403)
    assert sr.mail_settings()["host"] == "smtp.example.com"
    with _client() as client:
        _login(client, "alice")
        page = client.get("/admin/app").text
        assert "Email for Status Reports" in page and "app-pass" not in page


# ---- The SMTP conversation ------------------------------------------------------------------------

class _FakeSMTP:
    instances: list["_FakeSMTP"] = []
    refuse_login = False

    def __init__(self, host, port, timeout=None, context=None):
        self.host, self.port, self.calls = host, port, []
        _FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        self.calls.append("starttls")

    def login(self, username, password):
        if _FakeSMTP.refuse_login:
            import smtplib
            raise smtplib.SMTPAuthenticationError(535, b"5.7.139 basic authentication is disabled")
        self.calls.append(("login", username, password))

    def send_message(self, message):
        self.calls.append(("send", message["To"], message["Subject"], message.get_content_type()))


def test_mailer_signs_in_with_starttls_and_sends_text_plus_html(monkeypatch):
    import smtplib
    _FakeSMTP.instances, _FakeSMTP.refuse_login = [], False
    monkeypatch.setattr(smtplib, "SMTP", _FakeSMTP)
    account = mailer.MailAccount("smtp.gmail.com", 587, "starttls", "ht@gmail.com", "app-pass", "ht@gmail.com")
    real_send = mailer.__dict__["send"]
    real_send(account, ["a@example.com", "b@example.com"], "Hello", "text body", "<p>html</p>")
    [server] = _FakeSMTP.instances
    assert server.calls == ["starttls", ("login", "ht@gmail.com", "app-pass"),
                            ("send", "a@example.com, b@example.com", "Hello", "multipart/alternative")]


def test_a_refused_outlook_sign_in_says_why(monkeypatch):
    import smtplib
    _FakeSMTP.instances, _FakeSMTP.refuse_login = [], True
    monkeypatch.setattr(smtplib, "SMTP", _FakeSMTP)
    account = mailer.MailAccount("smtp-mail.outlook.com", 587, "starttls", "me@hotmail.com", "x", "me@hotmail.com")
    with pytest.raises(mailer.MailError, match="Microsoft only allows its own sign-in"):
        mailer.send(account, ["a@example.com"], "Hello", "text")
