"""Per-keeper Alert topics (see CONTEXT.md: Alert; ADR 0065; RHA-134).

Alice is the Admin, Bob and Carol are Keepers. Bob and Carol each have an Enclosure in the "Rack"
Room; Dave is a Keeper with no Enclosures there. Each has their own ntfy topic.
"""
from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from db.db import get_connection
from ingest import alerts
from web import auth_queries as authq


@pytest.fixture
def collective(temp_db):
    ids = {name: authq.create_user(name, f"{name}-password", role)
           for name, role in (("alice", "admin"), ("bob", "keeper"), ("carol", "keeper"), ("dave", "keeper"))}
    for name in ("alice", "bob", "carol", "dave"):
        authq.set_alert_settings(ids[name], f"topic-{name}")
    with get_connection() as conn:
        def insert(sql, params=()):
            return conn.execute(sql, params).lastrowid
        conn.execute("UPDATE app_setting SET ntfy_server_url = 'https://ntfy.example' WHERE id = 1")
        ids["rack"] = insert("INSERT INTO room (name) VALUES ('Rack')")
        ids["bob_tank"] = insert("INSERT INTO enclosure (name, room_id, owner_user_id) VALUES ('Bob tank', ?, ?)",
                                 (ids["rack"], ids["bob"]))
        ids["carol_tank"] = insert("INSERT INTO enclosure (name, room_id, owner_user_id) VALUES ('Carol tank', ?, ?)",
                                   (ids["rack"], ids["carol"]))
        ids["bob_sensor"] = insert(
            "INSERT INTO sensor (enclosure_id, label, tracking_mode, plugin, external_id) "
            "VALUES (?, 'Bob probe', 'smart', 'govee_ble', 'AA:BB')", (ids["bob_tank"],))
        ids["rack_sensor"] = insert(
            "INSERT INTO sensor (room_id, label, tracking_mode, plugin, external_id) "
            "VALUES (?, 'Rack air', 'smart', 'govee_ble', 'CC:DD')", (ids["rack"],))
        ids["carol_plug"] = insert("INSERT INTO plug (label, purpose, tracking_mode) VALUES ('Carol heat', 'heat', 'manual')")
        conn.execute("INSERT INTO plug_enclosure (plug_id, enclosure_id) VALUES (?, ?)", (ids["carol_plug"], ids["carol_tank"]))
        ids["rack_plug"] = insert("INSERT INTO plug (label, purpose, room_id, tracking_mode) VALUES ('Rack light', 'light', ?, 'manual')",
                                  (ids["rack"],))
    return ids


def _topics(table: str, record_id: int) -> list[str]:
    with get_connection() as conn:
        return alerts.alert_topics(conn, table, record_id)


def test_an_enclosures_alerts_go_to_its_owner(collective):
    assert _topics("sensor_alert_state", collective["bob_sensor"]) == ["topic-bob"]
    assert _topics("plug_alert_state", collective["carol_plug"]) == ["topic-carol"]


def test_a_rooms_alerts_go_to_the_admin_and_every_keeper_in_it(collective):
    assert _topics("sensor_alert_state", collective["rack_sensor"]) == ["topic-alice", "topic-bob", "topic-carol"]
    assert _topics("plug_alert_state", collective["rack_plug"]) == ["topic-alice", "topic-bob", "topic-carol"]


def test_the_admin_can_receive_every_alert(collective):
    authq.set_alert_settings(collective["alice"], "topic-alice", receive_all_alerts=True)
    assert _topics("sensor_alert_state", collective["bob_sensor"]) == ["topic-alice", "topic-bob"]
    # Only the Admin can switch it on.
    authq.set_alert_settings(collective["dave"], "topic-dave", receive_all_alerts=True)
    with get_connection() as conn:
        assert conn.execute("SELECT receive_all_alerts FROM user WHERE id = ?", (collective["dave"],)).fetchone()[0] == 0


def test_no_topic_or_a_disabled_keeper_gets_nothing(collective):
    authq.set_alert_settings(collective["bob"], "")
    assert _topics("sensor_alert_state", collective["bob_sensor"]) == []
    with get_connection() as conn:
        conn.execute("UPDATE user SET is_active = 0 WHERE id = ?", (collective["carol"],))
    assert _topics("sensor_alert_state", collective["rack_sensor"]) == ["topic-alice"]


def test_guests_get_no_alerts_of_their_own(collective):
    guest = authq.get_guest_account(collective["bob"])
    with pytest.raises(ValueError, match="Guest Account"):
        authq.set_alert_settings(guest["id"], "topic-sitter")


def test_topic_must_be_a_valid_ntfy_topic(collective):
    with pytest.raises(ValueError, match="64 letters"):
        authq.set_alert_settings(collective["bob"], "has spaces/and slashes")


def test_a_firing_alert_posts_to_each_recipients_topic(collective, monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(alerts.urllib.request, "urlopen", lambda req, timeout: sent.append(req.full_url))
    # Rack air has never reported, so it's Unreachable straight away.
    alerts.evaluate_sensor_unreachable(collective["rack_sensor"])
    assert sorted(sent) == ["https://ntfy.example/topic-alice", "https://ntfy.example/topic-bob",
                            "https://ntfy.example/topic-carol"]
    sent.clear()
    alerts.evaluate_sensor_unreachable(collective["bob_sensor"])
    assert sent == ["https://ntfy.example/topic-bob"]


def test_account_page_alerts_card(collective):
    from web.main import app
    with TestClient(app, follow_redirects=False) as client:
        client.post("/login", data={"username": "bob", "password": "bob-password", "next": ""})
        page = client.get("/account").text
        assert 'action="/account/alerts"' in page and 'value="topic-bob"' in page
        assert "receive_all_alerts" not in page  # the Admin's switch only
        response = client.post("/account/alerts", data={"ntfy_topic": "bob-new"})
        assert "notice=" in response.headers["location"]
    with get_connection() as conn:
        assert conn.execute("SELECT ntfy_topic FROM user WHERE id = ?", (collective["bob"],)).fetchone()[0] == "bob-new"
    with TestClient(app, follow_redirects=False) as client:
        client.post("/login", data={"username": "alice", "password": "alice-password", "next": ""})
        assert "receive_all_alerts" in client.get("/account").text
        assert 'name="ntfy_topic"' not in client.get("/admin/app").text


def test_guest_cannot_set_alerts(collective):
    from web.main import app
    authq.set_guest_account(collective["bob"], True, "editable", "sitter-password")
    with TestClient(app, follow_redirects=False) as client:
        client.post("/login", data={"username": "bob-guest", "password": "sitter-password", "next": ""})
        assert 'action="/account/alerts"' not in client.get("/account").text
        assert client.post("/account/alerts", data={"ntfy_topic": "x"}).status_code == 403
