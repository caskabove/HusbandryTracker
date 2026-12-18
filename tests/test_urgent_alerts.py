"""Urgent Alerts, Heat Source and phone setup (see CONTEXT.md: Urgent Alert, Heat Source, Alert
Topic; ADR 0067; RHA-136).

Alice is the Admin; Bob is a Keeper whose Enclosure has a Smart Sensor (25-30 °C) and two Smart
Plugs: a heat mat (a Heat Source) and a light. Nothing is really sent: ntfy calls are recorded.
"""
from __future__ import annotations

import re
import sqlite3

import pytest
from starlette.testclient import TestClient

from db.db import get_connection
from db.migrations import m0042_urgent_alerts
from ingest import alerts
from web import admin_queries as q
from web import auth_queries as authq
from web import phone_alerts
from web.heat_source import guess_heat_source


@pytest.fixture
def pushes(monkeypatch):
    sent: list[tuple[str, str, str]] = []

    def fake_send(conn, topics, title, message, priority):
        for topic in topics:
            sent.append((topic, title, priority))
    monkeypatch.setattr(alerts, "_send_ntfy", fake_send)
    return sent


@pytest.fixture
def home(temp_db):
    ids = {name: authq.create_user(name, f"{name}-password", role) for name, role in (("alice", "admin"), ("bob", "keeper"))}
    authq.set_alert_settings(ids["alice"], "topic-alice")
    authq.set_alert_settings(ids["bob"], "topic-bob")
    with get_connection() as conn:
        def insert(sql, params=()):
            return conn.execute(sql, params).lastrowid
        conn.execute("UPDATE app_setting SET ntfy_server_url = 'https://ntfy.sh' WHERE id = 1")
        ids["tank"] = insert("INSERT INTO enclosure (name, owner_user_id) VALUES ('Bob tank', ?)", (ids["bob"],))
        ids["probe"] = insert(
            "INSERT INTO sensor (enclosure_id, label, tracking_mode, plugin, external_id, target_temp_min_c, target_temp_max_c, "
            "target_humidity_min, target_humidity_max) VALUES (?, 'Bob probe', 'smart', 'govee_ble', 'AA', 25, 30, 40, 60)",
            (ids["tank"],))
        ids["mat"] = insert("INSERT INTO plug (label, purpose, tracking_mode, plugin, external_id, heat_source) "
                            "VALUES ('Heat mat', 'heat mat', 'smart', 'kasa_lan', 'p1', 1)")
        ids["light"] = insert("INSERT INTO plug (label, purpose, tracking_mode, plugin, external_id) "
                              "VALUES ('Light', 'light', 'smart', 'kasa_lan', 'p2')")
        for plug in (ids["mat"], ids["light"]):
            conn.execute("INSERT INTO plug_enclosure (plug_id, enclosure_id) VALUES (?, ?)", (plug, ids["tank"]))
    return ids


def _reading(sensor_id: int, temperature_c: float, humidity: float = 50) -> None:
    with get_connection() as conn:
        conn.execute("INSERT INTO sensor_reading (sensor_id, temperature_c, humidity_pct) VALUES (?, ?, ?)",
                     (sensor_id, temperature_c, humidity))


def _out_of_range_now(sensor_id: int) -> None:
    """Evaluate twice with the pending state backdated past Alert Debounce, so it fires."""
    alerts.evaluate_sensor_out_of_range(sensor_id)
    with get_connection() as conn:
        conn.execute("UPDATE sensor_alert_state SET state_entered_at = datetime('now', '-11 minutes') WHERE sensor_id = ?",
                     (sensor_id,))
    alerts.evaluate_sensor_out_of_range(sensor_id)


def _ten_minutes_pass(table: str) -> None:
    with get_connection() as conn:
        conn.execute(f"UPDATE {table} SET last_sent_at = datetime('now', '-11 minutes')")


# ---- Which Alerts are urgent ----------------------------------------------------------------------

def test_a_temperature_out_of_range_is_urgent_humidity_alone_is_not(home, pushes):
    _reading(home["probe"], 27, humidity=80)
    _out_of_range_now(home["probe"])
    assert pushes == [("topic-bob", "Husbandry Tracker Alert: Bob probe out of range", "high")]
    _reading(home["probe"], 35, humidity=80)  # now the temperature too
    alerts.evaluate_sensor_out_of_range(home["probe"])
    assert pushes[-1] == ("topic-bob", "Husbandry Tracker Alert (now urgent): Bob probe out of range", "urgent")


def test_a_heat_source_going_unreachable_is_urgent_another_plug_is_not(home, pushes):
    alerts.evaluate_plug_unreachable(home["mat"])
    alerts.evaluate_plug_unreachable(home["light"])
    assert pushes == [("topic-bob", "Husbandry Tracker Alert: Heat mat unreachable", "urgent"),
                      ("topic-bob", "Husbandry Tracker Alert: Light unreachable", "high")]


def test_switching_off_break_through_dnd_sends_urgent_as_high(home, pushes):
    authq.set_alert_settings(home["bob"], "topic-bob", urgent_breaks_dnd=False)
    alerts.evaluate_plug_unreachable(home["mat"])
    assert pushes == [("topic-bob", "Husbandry Tracker Alert: Heat mat unreachable", "high")]


# ---- Repeat, then escalate ------------------------------------------------------------------------

def test_an_urgent_alert_repeats_three_times_then_goes_to_the_admin(home, pushes):
    alerts.evaluate_plug_unreachable(home["mat"])
    alerts.repeat_urgent_alerts()  # too soon: nothing
    assert len(pushes) == 1
    for _ in range(3):
        _ten_minutes_pass("plug_alert_state")
        alerts.repeat_urgent_alerts()
    assert [p[1] for p in pushes[1:]] == [
        f"Husbandry Tracker Alert (still not fixed, {n} of 3): Heat mat unreachable" for n in (1, 2, 3)]
    _ten_minutes_pass("plug_alert_state")
    alerts.repeat_urgent_alerts()
    assert pushes[-1] == ("topic-alice", "Husbandry Tracker Alert (escalated to you): Heat mat unreachable", "urgent")
    _ten_minutes_pass("plug_alert_state")
    alerts.repeat_urgent_alerts()
    assert len(pushes) == 5  # nothing more after escalating


def test_resolving_stops_the_repeats_and_tells_the_admin_if_escalated(home, pushes):
    alerts.evaluate_plug_unreachable(home["mat"])
    with get_connection() as conn:
        conn.execute("UPDATE plug_alert_state SET repeats_sent = 3, escalated = 1")
        conn.execute("INSERT INTO plug_last_seen (plug_id, last_seen_at) VALUES (?, datetime('now'))", (home["mat"],))
    alerts.evaluate_plug_unreachable(home["mat"])
    assert pushes[-2:] == [("topic-bob", "Husbandry Tracker Resolved: Heat mat unreachable", "default"),
                           ("topic-alice", "Husbandry Tracker Resolved: Heat mat unreachable", "default")]
    _ten_minutes_pass("plug_alert_state")
    alerts.repeat_urgent_alerts()
    assert len(pushes) == 3


def test_an_ordinary_alert_fires_once(home, pushes):
    alerts.evaluate_plug_unreachable(home["light"])
    for _ in range(3):
        _ten_minutes_pass("plug_alert_state")
        alerts.repeat_urgent_alerts()
    assert len(pushes) == 1


def test_no_escalation_when_the_admin_already_gets_it(home, pushes):
    authq.set_alert_settings(home["alice"], "topic-alice", receive_all_alerts=True)
    alerts.evaluate_plug_unreachable(home["mat"])
    with get_connection() as conn:
        conn.execute("UPDATE plug_alert_state SET repeats_sent = 3, last_sent_at = datetime('now', '-11 minutes')")
    before = len(pushes)
    alerts.repeat_urgent_alerts()
    assert len(pushes) == before


# ---- Heat Source ------------------------------------------------------------------------------------

def test_the_heat_source_guess(home):
    assert guess_heat_source("Basking lamp") and guess_heat_source("CHE") and guess_heat_source("UTH")
    assert guess_heat_source("light", "thermostat")
    assert not guess_heat_source("UVB light") and not guess_heat_source("pump")
    plug = q.create_plug("Lamp", "basking", "manual", None, None, None, enclosure_ids=[home["tank"]])
    fan = q.create_plug("Fan", "cooling", "manual", None, None, None, enclosure_ids=[home["tank"]])
    corrected = q.create_plug("Odd", "heat", "manual", None, None, None, enclosure_ids=[home["tank"]], heat_source=False)
    with get_connection() as conn:
        flags = {r["label"]: r["heat_source"] for r in conn.execute("SELECT label, heat_source FROM plug WHERE id IN (?, ?, ?)",
                                                                       (plug, fan, corrected))}
    assert flags == {"Lamp": 1, "Fan": 0, "Odd": 0}  # the box decides, not the Purpose


def test_the_migration_ticks_existing_plugs_by_the_guess(tmp_path):
    conn = sqlite3.connect(tmp_path / "old.db")
    conn.execute("CREATE TABLE plug (id INTEGER PRIMARY KEY, purpose TEXT, controller_kind TEXT)")
    conn.execute("CREATE TABLE user (id INTEGER PRIMARY KEY)")
    for table in ("sensor_alert_state", "plug_alert_state"):
        conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
    conn.executemany("INSERT INTO plug (purpose, controller_kind) VALUES (?, ?)",
                     [("heat mat", "none"), ("light", "none"), ("light", "thermostat")])
    m0042_urgent_alerts.migrate(conn)
    assert [r[0] for r in conn.execute("SELECT heat_source FROM plug ORDER BY id")] == [1, 0, 1]


# ---- Phone setup ------------------------------------------------------------------------------------

def test_a_generated_topic_is_long_random_and_never_flagged():
    topics = {phone_alerts.new_topic() for _ in range(20)}
    assert len(topics) == 20 and all(re.fullmatch(r"ht-[a-z0-9]{12}", t) for t in topics)
    assert not any(phone_alerts.is_guessable(t) for t in topics)
    assert phone_alerts.is_guessable("husbandrytracker") and phone_alerts.is_guessable("reptiles-sam")
    assert not phone_alerts.is_guessable("husbandrytracker-yourname-4821")


def test_the_subscribe_link_and_qr_code():
    assert phone_alerts.subscribe_link("https://ntfy.sh", "ht-abc") == "ntfy://ntfy.sh/ht-abc?display=Husbandry%20Tracker"
    assert phone_alerts.subscribe_link("http://192.168.1.5:8080/", "ht-abc").endswith("&secure=false")
    assert phone_alerts.qr_svg("ntfy://ntfy.sh/ht-abc").startswith("<svg")


def _client() -> TestClient:
    from web.main import app
    return TestClient(app, follow_redirects=False)


def test_setting_up_phone_alerts_shows_a_qr_code_and_sends_an_urgent_test(home, monkeypatch):
    sent = []
    monkeypatch.setattr(alerts, "send_test_alert", lambda topic: sent.append(topic))
    authq.set_alert_settings(home["bob"], "husbandry")  # a guessable typed topic
    with _client() as client:
        client.post("/login", data={"username": "bob", "password": "bob-password", "next": ""})
        assert "Anyone who guesses this topic can read your Alerts" in client.get("/account").text
        client.post("/account/alerts/phone")
        topic = authq.get_user_by_id(home["bob"])["ntfy_topic"]
        assert re.fullmatch(r"ht-[a-z0-9]{12}", topic)
        page = client.get("/account").text
        assert "<svg" in page and topic in page and "Anyone who guesses" not in page
        client.post("/account/alerts/test")
    assert sent == [topic]


def test_the_test_alert_says_when_it_cant_be_sent(home):
    with get_connection() as conn:
        conn.execute("UPDATE app_setting SET ntfy_server_url = NULL WHERE id = 1")
    with pytest.raises(ValueError, match="No ntfy server"):
        alerts.send_test_alert("topic-bob")


def test_the_plug_form_saves_the_heat_source_box(home):
    with _client() as client:
        client.post("/login", data={"username": "alice", "password": "alice-password", "next": ""})
        page = client.get("/admin/", follow_redirects=True).text
        assert 'name="heat_source" value="true" data-heat-source-guess="\\b(heat' in page
        response = client.post(f"/admin/plugs/{home['mat']}/update", data={
            "label": "Heat mat", "purpose": "heat mat", "tracking_mode": "smart", "plug_plugin": "kasa_lan",
            "kasa_mac": "AA:BB:CC:DD:EE:FF", "kasa_outlet": "", "kasa_host": "", "enclosure_ids": str(home["tank"]),
            "heat_source_shown": "1"})
        assert response.status_code == 303 and "error" not in response.headers["location"], response.headers["location"]
    with get_connection() as conn:
        assert conn.execute("SELECT heat_source FROM plug WHERE id = ?", (home["mat"],)).fetchone()[0] == 0
