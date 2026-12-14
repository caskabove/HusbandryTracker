"""Guest Accounts (see CONTEXT.md: Guest Account, Role; ADR 0065; RHA-133).

Bob is a Keeper with one Enclosure, one Animal and one Manual Sensor; Carol is another Keeper.
Bob's Guest Account ("bob-guest") is turned on Read-only or Editable as each test needs. Requests
go through the real app, AuthMiddleware included.
"""
from __future__ import annotations

import re

import pytest
from starlette.testclient import TestClient

from db.db import get_connection
from web import auth_queries as authq
from web.auth import guest_allowed

GUEST_PASSWORD = "sitter-password"


def _client() -> TestClient:
    from web.main import app
    return TestClient(app, follow_redirects=False)


def _login(client: TestClient, username: str, password: str) -> None:
    response = client.post("/login", data={"username": username, "password": password, "next": ""})
    assert response.status_code == 303 and response.headers["location"] == "/", response.headers.get("location")


@pytest.fixture
def home(temp_db):
    ids = {name: authq.create_user(name, f"{name}-password", role)
           for name, role in (("alice", "admin"), ("bob", "keeper"), ("carol", "keeper"))}
    with get_connection() as conn:
        def insert(sql, params=()):
            return conn.execute(sql, params).lastrowid
        ids["rack"] = insert("INSERT INTO room (name) VALUES ('Rack')")
        ids["bob_tank"] = insert("INSERT INTO enclosure (name, room_id, owner_user_id, bioactive) VALUES ('Bob tank', ?, ?, 1)",
                                 (ids["rack"], ids["bob"]))
        ids["carol_tank"] = insert("INSERT INTO enclosure (name, owner_user_id) VALUES ('Carol tank', ?)", (ids["carol"],))
        ids["bob_snake"] = insert("INSERT INTO animal (enclosure_id, name) VALUES (?, 'Noodle')", (ids["bob_tank"],))
        ids["carol_gecko"] = insert("INSERT INTO animal (enclosure_id, name) VALUES (?, 'Pickle')", (ids["carol_tank"],))
        ids["bob_sensor"] = insert(
            "INSERT INTO sensor (enclosure_id, label, tracking_mode) VALUES (?, 'Bob probe', 'manual')", (ids["bob_tank"],))
        ids["bob_plug"] = insert("INSERT INTO plug (label, purpose, tracking_mode) VALUES ('Bob heat', 'heat', 'manual')")
        conn.execute("INSERT INTO plug_enclosure (plug_id, enclosure_id) VALUES (?, ?)", (ids["bob_plug"], ids["bob_tank"]))
        ids["bob_plant"] = insert("INSERT INTO plant (enclosure_id, name) VALUES (?, 'Pothos')", (ids["bob_tank"],))
        # Bob's own Feeding and Note, logged by Bob.
        ids["bob_feed"] = insert(
            "INSERT INTO care_event (enclosure_id, kind, occurred_at, logged_by_user_id) "
            "VALUES (?, 'feeding', '2026-12-01 12:00:00', ?)", (ids["bob_tank"], ids["bob"]))
        ids["bob_note"] = insert(
            "INSERT INTO enclosure_note (enclosure_id, note, logged_by_user_id) VALUES (?, 'Bob wrote this', ?)",
            (ids["bob_tank"], ids["bob"]))
        ids["guest"] = conn.execute("SELECT id FROM user WHERE guest_of_user_id = ?", (ids["bob"],)).fetchone()[0]
    return ids


def _guest(mode: str, home: dict) -> None:
    authq.set_guest_account(home["bob"], True, mode, GUEST_PASSWORD)


# ---- The account itself -----------------------------------------------------------------------

def test_every_admin_and_keeper_gets_one_guest_account_off_by_default(home):
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT o.username, g.username, g.is_active FROM user g JOIN user o ON o.id = g.guest_of_user_id "
            "ORDER BY o.username").fetchall()
    assert [tuple(r) for r in rows] == [("alice", "alice-guest", 0), ("bob", "bob-guest", 0), ("carol", "carol-guest", 0)]
    with _client() as client:
        response = client.post("/login", data={"username": "bob-guest", "password": "!", "next": ""})
        assert "error=" in response.headers["location"]


def test_turning_it_on_needs_a_password(home):
    with pytest.raises(ValueError, match="Set a password"):
        authq.set_guest_account(home["bob"], True, "read_only")


def test_keeper_manages_their_guest_account_on_the_account_page(home):
    with _client() as client:
        _login(client, "bob", "bob-password")
        page = client.get("/account").text
        assert "bob-guest" in page and 'action="/account/guest"' in page
        response = client.post("/account/guest", data={"is_active": "true", "guest_mode": "editable",
                                                       "new_password": GUEST_PASSWORD, "confirm_password": GUEST_PASSWORD})
        assert "notice=" in response.headers["location"]
    guest = authq.get_guest_account(home["bob"])
    assert guest["is_active"] and guest["guest_mode"] == "editable"
    with _client() as client:
        _login(client, "bob-guest", GUEST_PASSWORD)


def test_turning_it_off_or_disabling_the_keeper_signs_the_guest_out(home):
    _guest("read_only", home)
    with _client() as client:
        _login(client, "bob-guest", GUEST_PASSWORD)
        assert client.get("/").status_code == 200
        authq.set_guest_account(home["bob"], False, "read_only")
        assert client.get("/").status_code == 303
    _guest("read_only", home)
    with _client() as client:
        _login(client, "bob-guest", GUEST_PASSWORD)
        with get_connection() as conn:
            conn.execute("UPDATE enclosure SET owner_user_id = ? WHERE owner_user_id = ?", (home["alice"], home["bob"]))
        authq.set_user_active(home["bob"], False)
        assert client.get("/").status_code == 303
    assert not authq.get_guest_account(home["bob"])["is_active"]


def test_guest_names_are_reserved_and_guests_are_not_in_the_users_list(home):
    with pytest.raises(ValueError, match="-guest"):
        authq.create_user("dave-guest", "dave-password")
    assert all(u["role"] != "guest" for u in authq.list_users())
    assert all(u["role"] != "guest" for u in authq.list_owner_choices())


def test_the_admin_role_cannot_go_to_a_guest(home):
    with pytest.raises(ValueError, match="active Keeper"):
        authq.hand_over_admin(home["alice"], home["guest"])


# ---- What a guest sees -----------------------------------------------------------------------

def test_guest_sees_only_its_keepers_records_and_a_short_menu(home):
    _guest("read_only", home)
    with _client() as client:
        _login(client, "bob-guest", GUEST_PASSWORD)
        dashboard = client.get("/").text
        assert "Bob tank" in dashboard and "Carol tank" not in dashboard
        nav = re.search(r"<nav>.*?</nav>", dashboard, re.S).group(0)
        assert re.findall(r'<a href="([^"]+)"', nav) == ["/", "/admin/enclosures", "/account", "/help"]
        assert client.get(f"/admin/enclosures/{home['carol_tank']}").status_code == 404
        assert client.get(f"/admin/animals/{home['carol_gecko']}").status_code == 404
        account = client.get("/account").text
        assert "Theme" in account and "Guest Account" not in account


def test_admins_guest_sees_only_the_admins_own_records(home):
    authq.set_guest_account(home["alice"], True, "read_only", GUEST_PASSWORD)
    with get_connection() as conn:
        conn.execute("INSERT INTO enclosure (name, owner_user_id) VALUES ('Alice tank', ?)", (home["alice"],))
    with _client() as client:
        _login(client, "alice-guest", GUEST_PASSWORD)
        page = client.get("/admin/enclosures").text
        assert "Alice tank" in page and "Bob tank" not in page and "Carol tank" not in page


GUEST_PAGES = [
    "/", "/admin/enclosures", "/admin/enclosures/{bob_tank}", "/admin/enclosures/{bob_tank}/data",
    "/admin/enclosures/{bob_tank}/graphs", "/admin/enclosures/{bob_tank}/care-events/feeding",
    "/admin/animals/{bob_snake}", "/admin/animals/{bob_snake}/log/condition",
    "/admin/animals/{bob_snake}/log/metric/weight_g", "/admin/sensors/{bob_sensor}/readings/temperature",
    "/admin/plugs/{bob_plug}/status", "/admin/rooms/{rack}", "/account", "/help",
]

NOT_FOR_GUESTS = [
    "/admin/", "/admin/animals/{bob_snake}/edit",
    "/admin/sensors/{bob_sensor}/edit", "/admin/plugs/{bob_plug}/edit", "/add-pet/", "/backfill/",
    "/admin/app", "/setup/",
]


def _post_actions(html: str) -> set[str]:
    """Every form action on a page, plus fetch() endpoints a page wires up for drag and drop."""
    actions = set(re.findall(r'<form[^>]*method="post"[^>]*action="([^"]+)"', html, re.I))
    actions |= set(re.findall(r'<form[^>]*action="([^"]+)"[^>]*method="post"', html, re.I))
    actions |= set(re.findall(r'formaction="([^"]+)"', html, re.I))
    return actions


@pytest.mark.parametrize("mode", ["read_only", "editable"])
def test_guest_pages_open_and_offer_only_what_the_guest_may_do(home, mode):
    _guest(mode, home)
    user = authq.get_guest_account(home["bob"])
    with _client() as client:
        _login(client, "bob-guest", GUEST_PASSWORD)
        for template in GUEST_PAGES:
            path = template.format(**home)
            response = client.get(path)
            assert response.status_code == 200, path
            offered = {a for a in _post_actions(response.text) if not guest_allowed(user, "POST", a)}
            assert not offered, f"{path} offers {mode} guest forms it can't use: {sorted(offered)}"
            # Dragging an Enclosure to another Room, or reordering Rooms, changes the setup. (The
            # Enclosure page's card handles only save a layout in this browser, so they stay.)
            assert "onEnclosureDragStart" not in response.text and "onRoomDragStart" not in response.text, path
        for template in NOT_FOR_GUESTS:
            path = template.format(**home)
            assert client.get(path).status_code in (403, 404), path


def test_read_only_guest_pages_have_no_logging_forms(home):
    _guest("read_only", home)
    user = authq.get_guest_account(home["bob"])
    with _client() as client:
        _login(client, "bob-guest", GUEST_PASSWORD)
        page = client.get(f"/admin/enclosures/{home['bob_tank']}").text
        assert _post_actions(page) <= {"/logout"}


def test_editable_guest_page_keeps_the_logging_forms(home):
    _guest("editable", home)
    with _client() as client:
        _login(client, "bob-guest", GUEST_PASSWORD)
        page = client.get(f"/admin/enclosures/{home['bob_tank']}").text
        actions = _post_actions(page)
        assert f"/admin/enclosures/{home['bob_tank']}/care-events/feeding" in actions
        assert f"/admin/enclosures/{home['bob_tank']}/notes" in actions


# ---- What a guest can do ------------------------------------------------------------------------

@pytest.mark.parametrize("path_template,data", [
    ("/admin/enclosures/{bob_tank}/care-events/feeding", {"days_ago": "0"}),
    ("/admin/enclosures/{bob_tank}/notes", {"note": "fed and misted"}),
    ("/admin/enclosures/{bob_tank}/plant-health", {"note": "new leaf"}),
    ("/admin/animals/{bob_snake}/log-weight", {"weight_g": "120"}),
    ("/admin/animals/{bob_snake}/log-shed", {"completeness": "full"}),
    ("/admin/animals/{bob_snake}/log-condition", {"condition": "good"}),
    ("/sensors/{bob_sensor}/readings", {"temperature_f": "84"}),
])
def test_editable_guest_logs_care_and_read_only_guest_cannot(home, path_template, data):
    path = path_template.format(**home)

    def count_logged_by_guest():
        with get_connection() as conn:
            return sum(conn.execute(f"SELECT COUNT(*) FROM {t} WHERE logged_by_user_id = ?", (home["guest"],)).fetchone()[0]
                       for t in ("care_event", "enclosure_note", "plant_health_log", "animal_log", "shed_log", "sensor_reading"))

    _guest("read_only", home)
    with _client() as client:
        _login(client, "bob-guest", GUEST_PASSWORD)
        assert client.post(path, data=data).status_code == 403
    assert count_logged_by_guest() == 0

    _guest("editable", home)
    with _client() as client:
        _login(client, "bob-guest", GUEST_PASSWORD)
        response = client.post(path, data=data)
        assert response.status_code == 303 and "error=" not in response.headers["location"], response.headers["location"]
    assert count_logged_by_guest() == 1


@pytest.mark.parametrize("path_template,data", [
    ("/admin/plugs/{bob_plug}/command", {"is_on": "true"}),
    ("/admin/enclosures/{bob_tank}/update", {"name": "Renamed"}),
    ("/admin/enclosures/{bob_tank}/delete", {}),
    ("/admin/enclosures/{bob_tank}/image/remove", {}),
    ("/admin/enclosures/{bob_tank}/care-events/start-from-today", {}),
    ("/admin/enclosures/{bob_tank}/plants", {"name": "Fern"}),
    ("/admin/animals", {"enclosure_id": "{bob_tank}", "name": "New"}),
    ("/admin/animals/{bob_snake}/update", {"enclosure_id": "{bob_tank}", "name": "X"}),
    ("/admin/animals/{bob_snake}/delete", {"enclosure_id": "{bob_tank}"}),
    ("/admin/sensors", {"label": "x", "tracking_mode": "manual", "enclosure_id": "{bob_tank}"}),
    ("/admin/sensors/{bob_sensor}/delete", {"enclosure_id": "{bob_tank}"}),
    ("/admin/plugs/{bob_plug}/delete", {}),
    ("/enclosures/{bob_tank}/assign-room", {"room_id": ""}),
    ("/admin/enclosures", {"name": "Guest tank"}),
    ("/account/guest", {"is_active": "true", "guest_mode": "editable"}),
])
def test_editable_guest_still_cannot_change_the_setup(home, path_template, data):
    _guest("editable", home)
    with _client() as client:
        _login(client, "bob-guest", GUEST_PASSWORD)
        response = client.post(path_template.format(**home), data={k: v.format(**home) for k, v in data.items()})
        assert response.status_code == 403
    with get_connection() as conn:
        assert conn.execute("SELECT name FROM enclosure WHERE id = ?", (home["bob_tank"],)).fetchone()[0] == "Bob tank"
        assert conn.execute("SELECT COUNT(*) FROM animal").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM plug_command_log").fetchone()[0] == 0


def test_editable_guest_corrects_only_its_own_entries(home):
    _guest("editable", home)
    tank = home["bob_tank"]
    with _client() as client:
        _login(client, "bob-guest", GUEST_PASSWORD)
        # Bob's own entries are off limits.
        assert client.post(f"/admin/enclosures/{tank}/care-events/feeding/entries",
                           data={"action": "delete", "entry_id": home["bob_feed"]}).status_code == 404
        assert client.post(f"/admin/enclosures/{tank}/notes/{home['bob_note']}/delete").status_code == 404
        # Its own are fine.
        client.post(f"/admin/enclosures/{tank}/notes", data={"note": "mine"})
        with get_connection() as conn:
            note_id = conn.execute("SELECT id FROM enclosure_note WHERE note = 'mine'").fetchone()[0]
        assert client.post(f"/admin/enclosures/{tank}/notes/{note_id}/delete").status_code == 303
        # And its entry shows who logged it.
        client.post(f"/admin/enclosures/{tank}/notes", data={"note": "sitter was here"})
    with _client() as client:
        _login(client, "bob", "bob-password")
        assert "by bob-guest" in client.get(f"/admin/enclosures/{tank}").text
    with get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM care_event WHERE id = ?", (home["bob_feed"],)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM enclosure_note WHERE id = ?", (home["bob_note"],)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM enclosure_note WHERE note = 'mine'").fetchone()[0] == 0


def test_no_link_on_a_guest_page_leads_to_a_refusal(home):
    _guest("editable", home)
    with _client() as client:
        _login(client, "bob-guest", GUEST_PASSWORD)
        checked: dict[str, int] = {}
        for template in GUEST_PAGES:
            page = client.get(template.format(**home)).text
            for href in set(re.findall(r'<a [^>]*href="(/[^"#]*)', page)):
                if href.startswith("/static/") or href in checked:
                    continue
                checked[href] = client.get(href).status_code
        refused = sorted(href for href, status in checked.items() if status in (403, 404))
        assert not refused, f"links a guest can't open: {refused}"
