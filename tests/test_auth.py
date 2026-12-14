"""Login, roles, and sessions (see CONTEXT.md: User Account, Role, Session, Audit Log; ADR 0058;
RHA-99 Phase 1). Uses starlette's TestClient — the first endpoint-level (real ASGI dispatch,
middleware included) test in this repo; every earlier test either calls a route function directly
with a hand-built Request (tests/test_nav_pages.py — which never goes through AuthMiddleware) or
exercises pure query functions against the temp_db fixture. Needed here because AuthMiddleware
only exists in the real request pipeline.
"""
from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from web import auth_queries as q


def _make_client() -> TestClient:
    from web.main import app
    return TestClient(app, follow_redirects=False)


def test_fresh_install_redirects_to_setup_admin(temp_db):
    with _make_client() as client:
        response = client.get("/")
    assert response.status_code == 303
    assert response.headers["location"] == "/setup-admin"


def test_setup_admin_creates_first_admin_and_logs_in(temp_db):
    with _make_client() as client:
        response = client.post(
            "/setup-admin",
            data={"username": "alice", "password": "supersecret1", "confirm_password": "supersecret1"},
        )
        assert response.status_code == 303
        assert response.headers["location"] == "/"

        # Session cookie from setup-admin carries forward — no longer bounced to /setup-admin or /login.
        response = client.get("/")
        assert response.status_code in (200, 303)
        if response.status_code == 303:
            assert response.headers["location"] == "/setup/"  # the existing, unrelated first-run Room/Enclosure wizard


def test_wrong_password_fails_with_generic_message_and_then_rate_limits(temp_db):
    q.create_user("alice", "supersecret1", "admin")
    with _make_client() as client:
        for _ in range(5):
            response = client.post("/login", data={"username": "alice", "password": "wrong", "next": ""})
            assert response.status_code == 303
            assert "error=Incorrect" in response.headers["location"]

        # 6th attempt within the window trips the rate limit instead of checking the password again.
        response = client.post("/login", data={"username": "alice", "password": "wrong", "next": ""})
        assert "Too+many+attempts" in response.headers["location"] or "Too%20many%20attempts" in response.headers["location"]


def test_successful_login_and_logout(temp_db):
    q.create_user("alice", "supersecret1", "admin")
    with _make_client() as client:
        response = client.post("/login", data={"username": "alice", "password": "supersecret1", "next": ""})
        assert response.status_code == 303
        assert response.headers["location"] == "/"
        assert "session" in client.cookies

        response = client.get("/admin/app")
        assert response.status_code == 200

        response = client.post("/logout")
        assert response.status_code == 303
        assert response.headers["location"] == "/login"

        response = client.get("/admin/app")
        assert response.status_code == 303
        assert response.headers["location"].startswith("/login")


def _keeper_client(client):
    q.create_user("alice", "supersecret1", "admin")
    q.create_user("bob", "supersecret2")
    client.post("/login", data={"username": "bob", "password": "supersecret2", "next": ""})


def test_keeper_is_forbidden_from_admin_only_pages(temp_db):
    with _make_client() as client:
        _keeper_client(client)
        assert client.get("/admin/app").status_code == 403
        assert client.get("/admin/app/knowledge-base").status_code == 403
        assert client.get("/admin/app/gene-catalog").status_code == 403
        assert client.get("/setup/").status_code == 403
        # Plugin Settings pages and their endpoints carry device keys and Plugin secrets.
        assert client.get("/admin/plugins/tuya_lan").status_code == 403
        assert client.get("/admin/plugins/tuya_lan/known-devices").status_code == 403
        assert client.post("/admin/plugins/kasa_lan/settings", data={"password": "x"}).status_code == 403
        assert client.post("/admin/plugins/tuya_lan/activate").status_code == 403
        assert client.post("/admin/plugins/kasa_lan/discover").status_code == 403
        # App Settings.
        assert client.post("/admin/settings", data={"alert_debounce_minutes": "5"}).status_code == 403


def test_keeper_can_reach_devices_enclosures_add_new_pet_and_backfill(temp_db):
    with _make_client() as client:
        _keeper_client(client)
        for path in ("/", "/admin/", "/admin/enclosures", "/add-pet/", "/backfill/", "/account", "/help"):
            assert client.get(path).status_code == 200, path


def test_keeper_cannot_create_change_delete_or_reorder_rooms(temp_db):
    from web import admin_queries as aq
    room_id = aq.create_room("Rack")
    with _make_client() as client:
        _keeper_client(client)
        assert client.post("/admin/rooms", data={"name": "New"}).status_code == 403
        assert client.post("/add-pet/rooms", data={"name": "New"}).status_code == 403
        assert client.post(f"/admin/rooms/{room_id}/update", data={"name": "X"}).status_code == 403
        assert client.post(f"/admin/rooms/{room_id}/delete").status_code == 403
        assert client.post(f"/admin/rooms/{room_id}/sensors", data={"label": "s"}).status_code == 403
        assert client.post("/rooms/reorder", json={"room_ids": [room_id]}).status_code == 403
        # Viewing a Room that holds one of their own Enclosures is fine, read-only (RHA-132).
        from db.db import get_connection
        with get_connection() as conn:
            bob_id = conn.execute("SELECT id FROM user WHERE username = 'bob'").fetchone()[0]
            conn.execute("INSERT INTO enclosure (name, room_id, owner_user_id) VALUES ('Bob tank', ?, ?)",
                         (room_id, bob_id))
        page = client.get(f"/admin/rooms/{room_id}")
        assert page.status_code == 200
        assert f'action="/admin/rooms/{room_id}/update"' not in page.text
        assert "Only the Admin can change a Room" in page.text
    assert [r["name"] for r in aq.list_rooms()] == ["Rack"]


def test_keeper_cannot_put_a_device_on_a_room(temp_db):
    from web import admin_queries as aq
    room_id = aq.create_room("Rack")
    with _make_client() as client:
        _keeper_client(client)
        response = client.post("/admin/sensors", data={"label": "s", "tracking_mode": "manual",
                                                       "parent_type": "room", "room_id": str(room_id)})
        assert response.status_code == 403
        response = client.post("/admin/plugs", data={"label": "p", "purpose": "heat", "tracking_mode": "manual",
                                                     "room_id": str(room_id)})
        assert response.status_code == 403
    assert aq.list_sensors() == [] and aq.list_plugs() == []


def test_menu_shows_each_role_only_what_it_can_use(temp_db):
    with _make_client() as client:
        _keeper_client(client)
        html = client.get("/").text
    for label in ("Dashboard", "Enclosures", "Devices", "Account", "Help"):
        assert f">{label}</a>" in html
    assert 'href="/admin/app"' not in html
    assert ">About</a>" not in html and ">Settings</a>" not in html

    with _make_client() as client:
        client.post("/login", data={"username": "alice", "password": "supersecret1", "next": ""})
        assert 'href="/admin/app"' in client.get("/help").text


def test_the_admin_cannot_be_disabled_and_there_is_only_one(temp_db):
    user_id = q.create_user("alice", "supersecret1", "admin")
    with pytest.raises(ValueError):
        q.set_user_active(user_id, False)
    with pytest.raises(ValueError):
        q.create_user("carol", "supersecret3", "admin")


def test_handing_over_admin_swaps_roles(temp_db):
    alice = q.create_user("alice", "supersecret1", "admin")
    bob = q.create_user("bob", "supersecret2")
    q.hand_over_admin(alice, bob)
    assert q.get_user_by_id(alice)["role"] == "keeper"
    assert q.get_user_by_id(bob)["role"] == "admin"
    with pytest.raises(ValueError):
        q.hand_over_admin(alice, bob)  # alice isn't the Admin any more


def test_admin_cannot_hand_over_to_a_disabled_keeper(temp_db):
    alice = q.create_user("alice", "supersecret1", "admin")
    bob = q.create_user("bob", "supersecret2")
    q.set_user_active(bob, False)
    with pytest.raises(ValueError):
        q.hand_over_admin(alice, bob)
    assert q.get_user_by_id(alice)["role"] == "admin"


def test_make_admin_route_hands_over_and_sends_the_old_admin_home(temp_db):
    q.create_user("alice", "supersecret1", "admin")
    bob = q.create_user("bob", "supersecret2")
    with _make_client() as client:
        client.post("/login", data={"username": "alice", "password": "supersecret1", "next": ""})
        response = client.post(f"/admin/app/users/{bob}/make-admin")
        assert response.status_code == 303 and response.headers["location"] == "/"
        assert client.get("/admin/app").status_code == 403
    assert q.get_user_by_id(bob)["role"] == "admin"


