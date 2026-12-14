"""Record ownership (see CONTEXT.md: Enclosure (Owner), Role, Room; ADR 0065; RHA-132).

A small collective: Alice is the Admin, Bob and Carol are Keepers. Bob and Carol each have an
Enclosure in the shared "Rack" Room; Carol has a second Enclosure of her own. Every request goes
through the real app (AuthMiddleware included), logged in as one of them.
"""
from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from db.db import get_connection
from web import auth_queries as authq


def _client() -> TestClient:
    from web.main import app
    return TestClient(app, follow_redirects=False)


def _login(client: TestClient, username: str) -> None:
    response = client.post("/login", data={"username": username, "password": f"{username}-password", "next": ""})
    assert response.status_code == 303 and response.headers["location"] == "/", response.headers.get("location")


@pytest.fixture
def collective(temp_db):
    ids = {name: authq.create_user(name, f"{name}-password", role)
           for name, role in (("alice", "admin"), ("bob", "keeper"), ("carol", "keeper"))}
    with get_connection() as conn:
        def insert(sql, params):
            return conn.execute(sql, params).lastrowid
        ids["rack"] = insert("INSERT INTO room (name) VALUES ('Rack')", ())
        ids["empty_room"] = insert("INSERT INTO room (name) VALUES ('Spare Room')", ())
        ids["alice_tank"] = insert("INSERT INTO enclosure (name, owner_user_id) VALUES ('Alice tank', ?)", (ids["alice"],))
        ids["bob_tank"] = insert("INSERT INTO enclosure (name, room_id, owner_user_id) VALUES ('Bob tank', ?, ?)",
                                 (ids["rack"], ids["bob"]))
        ids["carol_tank"] = insert("INSERT INTO enclosure (name, room_id, owner_user_id) VALUES ('Carol tank', ?, ?)",
                                   (ids["rack"], ids["carol"]))
        ids["carol_tub"] = insert("INSERT INTO enclosure (name, owner_user_id) VALUES ('Carol tub', ?)", (ids["carol"],))
        ids["bob_snake"] = insert("INSERT INTO animal (enclosure_id, name) VALUES (?, 'Noodle')", (ids["bob_tank"],))
        ids["carol_gecko"] = insert("INSERT INTO animal (enclosure_id, name) VALUES (?, 'Pickle')", (ids["carol_tank"],))
        ids["bob_sensor"] = insert(
            "INSERT INTO sensor (enclosure_id, label, tracking_mode) VALUES (?, 'Bob probe', 'manual')", (ids["bob_tank"],))
        ids["carol_sensor"] = insert(
            "INSERT INTO sensor (enclosure_id, label, tracking_mode) VALUES (?, 'Carol probe', 'manual')", (ids["carol_tank"],))
        ids["rack_sensor"] = insert(
            "INSERT INTO sensor (room_id, label, tracking_mode) VALUES (?, 'Rack air', 'manual')", (ids["rack"],))
        ids["carol_plug"] = insert(
            "INSERT INTO plug (label, purpose, tracking_mode) VALUES ('Carol heat', 'heat', 'manual')", ())
        conn.execute("INSERT INTO plug_enclosure (plug_id, enclosure_id) VALUES (?, ?)", (ids["carol_plug"], ids["carol_tank"]))
        ids["carol_feed"] = insert(
            "INSERT INTO care_event (enclosure_id, kind, occurred_at) VALUES (?, 'feeding', '2026-12-01 12:00:00')",
            (ids["carol_tank"],))
        ids["carol_weight"] = insert(
            "INSERT INTO animal_log (animal_id, weight_g, occurred_at) VALUES (?, 40, '2026-12-01 12:00:00')",
            (ids["carol_gecko"],))
        ids["carol_reading"] = insert(
            "INSERT INTO sensor_reading (sensor_id, recorded_at, temperature_c) VALUES (?, '2026-12-01 12:00:00', 30)",
            (ids["carol_sensor"],))
    return ids


# ---- What a Keeper sees ------------------------------------------------------------------------

def test_keeper_lists_show_only_their_own_records(collective):
    with _client() as client:
        _login(client, "bob")
        enclosures = client.get("/admin/enclosures").text
        assert "Bob tank" in enclosures
        assert "Carol tank" not in enclosures and "Alice tank" not in enclosures
        # Rooms: only the one holding Bob's Enclosure, counting only his.
        assert "Rack" in enclosures and "Spare Room" not in enclosures
        devices = client.get("/admin/").text
        assert "Bob probe" in devices and "Rack air" in devices
        assert "Carol probe" not in devices and "Carol heat" not in devices
        dashboard = client.get("/").text
        assert "Bob tank" in dashboard and "Carol tank" not in dashboard and "Alice tank" not in dashboard
        assert "Spare Room" not in dashboard
        room = client.get(f"/admin/rooms/{collective['rack']}").text
        assert "Bob tank" in room and "Carol tank" not in room
        backfill = client.get("/backfill/scope")
        assert backfill.status_code == 200
        assert "Noodle" in backfill.text and "Pickle" not in backfill.text


def test_admin_sees_everything_with_owners(collective):
    with _client() as client:
        _login(client, "alice")
        enclosures = client.get("/admin/enclosures").text
        for name in ("Alice tank", "Bob tank", "Carol tank", "Carol tub", "Spare Room"):
            assert name in enclosures
        assert "<th>Owner</th>" in enclosures
        devices = client.get("/admin/").text
        assert "Bob probe" in devices and "Carol probe" in devices and "Carol heat" in devices


CAROLS_PAGES = [
    "/admin/enclosures/{carol_tank}",
    "/admin/enclosures/{carol_tank}/data",
    "/admin/enclosures/{carol_tank}/graphs",
    "/admin/enclosures/{carol_tank}/care-events/feeding",
    "/admin/animals/{carol_gecko}",
    "/admin/animals/{carol_gecko}/edit",
    "/admin/animals/{carol_gecko}/log/condition",
    "/admin/animals/{carol_gecko}/log/metric/weight_g",
    "/admin/sensors/{carol_sensor}/edit",
    "/admin/sensors/{carol_sensor}/readings/temperature",
    "/admin/plugs/{carol_plug}/edit",
    "/admin/plugs/{carol_plug}/status",
    "/admin/rooms/{empty_room}",
    "/add-pet/enclosures/{carol_tank}/animals",
    "/backfill/enclosures/{carol_tank}/sensors",
    "/backfill/enclosures/select?enclosure_id={carol_tank}",
    "/backfill/animals/select?animal_id={carol_gecko}",
    "/add-pet/enclosures/select?enclosure_id={carol_tank}",
]


@pytest.mark.parametrize("path_template", CAROLS_PAGES)
def test_keeper_gets_not_found_for_another_keepers_pages(collective, path_template):
    with _client() as client:
        _login(client, "bob")
        assert client.get(path_template.format(**collective)).status_code == 404


@pytest.mark.parametrize("path_template", [p for p in CAROLS_PAGES if "empty_room" not in p])
def test_the_owner_reaches_the_same_pages(collective, path_template):
    """The mirror of the test above, so a mistyped path can't pass it by 404ing for everyone."""
    with _client() as client:
        _login(client, "carol")
        assert client.get(path_template.format(**collective)).status_code in (200, 303)


@pytest.mark.parametrize("path_template,data", [
    ("/admin/enclosures/{carol_tank}/update", {"name": "Mine now"}),
    ("/admin/enclosures/{carol_tank}/delete", {}),
    ("/admin/enclosures/{carol_tank}/care-events/feeding", {"days_ago": "0"}),
    ("/admin/enclosures/{carol_tank}/notes", {"note": "hi"}),
    ("/admin/animals/{carol_gecko}/update", {"enclosure_id": "{carol_tank}", "name": "X"}),
    ("/admin/animals/{carol_gecko}/delete", {"enclosure_id": "{carol_tank}"}),
    ("/admin/animals/{carol_gecko}/log-weight", {"weight_g": "50"}),
    ("/admin/sensors/{carol_sensor}/delete", {"enclosure_id": "{carol_tank}"}),
    ("/admin/sensors/{carol_sensor}/readings", {"temperature_f": "80"}),
    ("/sensors/{carol_sensor}/readings", {"temperature": "80"}),
    ("/admin/plugs/{carol_plug}/delete", {}),
    ("/admin/plugs/{carol_plug}/command", {"is_on": "true"}),
    ("/enclosures/{carol_tank}/assign-room", {"room_id": ""}),
])
def test_keeper_gets_not_found_changing_another_keepers_records(collective, path_template, data):
    with _client() as client:
        _login(client, "bob")
        response = client.post(path_template.format(**collective),
                               data={k: v.format(**collective) for k, v in data.items()})
        assert response.status_code == 404
    with get_connection() as conn:
        assert conn.execute("SELECT name FROM enclosure WHERE id = ?", (collective["carol_tank"],)).fetchone()[0] == "Carol tank"
        assert conn.execute("SELECT COUNT(*) FROM animal WHERE id = ?", (collective["carol_gecko"],)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM plug WHERE id = ?", (collective["carol_plug"],)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM care_event").fetchone()[0] == 1


def test_keeper_cannot_point_a_form_at_another_keepers_records(collective):
    c = collective
    with _client() as client:
        _login(client, "bob")
        # Add an Animal to Carol's Enclosure, or move his own Animal into it.
        assert client.post("/admin/animals", data={"enclosure_id": c["carol_tank"], "name": "Sneaky"}).status_code == 404
        assert client.post(f"/admin/animals/{c['bob_snake']}/update",
                           data={"enclosure_id": c["carol_tank"], "name": "Noodle"}).status_code == 404
        # Spot-feed Carol's Animal from his own Enclosure.
        assert client.post(f"/admin/enclosures/{c['bob_tank']}/care-events/feeding",
                           data={"days_ago": "0", "animal_id": c["carol_gecko"]}).status_code == 404
        # A Sensor or Plug on Carol's Enclosure.
        assert client.post("/admin/sensors", data={"label": "x", "tracking_mode": "manual",
                                                   "enclosure_id": c["carol_tank"]}).status_code == 404
        response = client.post("/admin/plugs", data={"label": "x", "purpose": "heat", "tracking_mode": "manual",
                                                     "enclosure_ids": [c["bob_tank"], c["carol_tank"]]})
        assert response.status_code == 404
        # View Data: edit or delete Carol's entries through his own records' addresses.
        assert client.post(f"/admin/enclosures/{c['bob_tank']}/care-events/feeding/entries",
                           data={"action": "delete", "entry_id": c["carol_feed"]}).status_code == 404
        assert client.post(f"/admin/animals/{c['bob_snake']}/log/metric/weight_g/entries",
                           data={"action": "delete", "entry_id": c["carol_weight"]}).status_code == 404
        assert client.post(f"/admin/sensors/{c['bob_sensor']}/readings/temperature/entries",
                           data={"action": "delete", "entry_id": c["carol_reading"]}).status_code == 404
    with get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM animal").fetchone()[0] == 2
        assert conn.execute("SELECT enclosure_id FROM animal WHERE id = ?", (c["bob_snake"],)).fetchone()[0] == c["bob_tank"]
        assert conn.execute("SELECT COUNT(*) FROM care_event").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM animal_log").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM sensor_reading").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM sensor").fetchone()[0] == 3


def test_keeper_works_normally_on_their_own_records(collective):
    c = collective
    with _client() as client:
        _login(client, "bob")
        assert client.get(f"/admin/enclosures/{c['bob_tank']}").status_code == 200
        assert client.post(f"/admin/enclosures/{c['bob_tank']}/care-events/feeding",
                           data={"days_ago": "0"}).status_code == 303
        assert client.post("/admin/enclosures", data={"name": "Bob tub"}).status_code == 303
        # He can move his Enclosure into any Room, even one he had nothing in.
        assert client.post(f"/enclosures/{c['bob_tank']}/assign-room",
                           data={"room_id": c["empty_room"]}).status_code in (200, 303)
    with get_connection() as conn:
        assert conn.execute("SELECT logged_by_user_id FROM care_event WHERE enclosure_id = ?",
                            (c["bob_tank"],)).fetchone()[0] == c["bob"]
        assert conn.execute("SELECT owner_user_id FROM enclosure WHERE name = 'Bob tub'").fetchone()[0] == c["bob"]
        assert conn.execute("SELECT room_id FROM enclosure WHERE id = ?", (c["bob_tank"],)).fetchone()[0] == c["empty_room"]


# ---- The Admin --------------------------------------------------------------------------------

def test_admin_logging_on_a_keepers_record_shows_who_and_is_audited(collective):
    c = collective
    with _client() as client:
        _login(client, "alice")
        assert client.post(f"/admin/enclosures/{c['carol_tank']}/notes", data={"note": "Topped up water"}).status_code == 303
        page = client.get(f"/admin/enclosures/{c['carol_tank']}").text
        assert "by alice" in page
    with get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM audit_log WHERE action = 'admin_changed_keeper_record'").fetchone()[0] == 1
    # Carol's own entries don't carry a "by" label.
    with _client() as client:
        _login(client, "carol")
        client.post(f"/admin/enclosures/{c['carol_tank']}/notes", data={"note": "Shed today"})
        page = client.get(f"/admin/enclosures/{c['carol_tank']}").text
        assert "by carol" not in page and "by alice" in page


def test_admin_changes_an_enclosures_owner(collective):
    c = collective
    with _client() as client:
        _login(client, "alice")
        page = client.get(f"/admin/enclosures/{c['carol_tub']}").text
        assert 'name="owner_user_id"' in page
        response = client.post(f"/admin/enclosures/{c['carol_tub']}/update",
                               data={"name": "Carol tub", "owner_user_id": c["bob"]})
        assert response.status_code == 303 and "error" not in response.headers["location"]
    with get_connection() as conn:
        assert conn.execute("SELECT owner_user_id FROM enclosure WHERE id = ?", (c["carol_tub"],)).fetchone()[0] == c["bob"]
        assert conn.execute("SELECT COUNT(*) FROM audit_log WHERE action = 'owner_changed'").fetchone()[0] == 1
    with _client() as client:
        _login(client, "bob")
        assert client.get(f"/admin/enclosures/{c['carol_tub']}").status_code == 200


def test_keeper_cannot_change_an_owner(collective):
    c = collective
    with _client() as client:
        _login(client, "bob")
        assert 'name="owner_user_id"' not in client.get(f"/admin/enclosures/{c['bob_tank']}").text
        client.post(f"/admin/enclosures/{c['bob_tank']}/update", data={"name": "Bob tank", "owner_user_id": c["carol"]})
    with get_connection() as conn:
        assert conn.execute("SELECT owner_user_id FROM enclosure WHERE id = ?", (c["bob_tank"],)).fetchone()[0] == c["bob"]


def test_admin_moves_a_single_animal_to_another_keeper(collective):
    c = collective
    with _client() as client:
        _login(client, "alice")
        response = client.post(f"/admin/animals/{c['carol_gecko']}/update",
                               data={"enclosure_id": c["bob_tank"], "name": "Pickle"})
        assert response.status_code == 303
    with get_connection() as conn:
        assert conn.execute("SELECT enclosure_id FROM animal WHERE id = ?", (c["carol_gecko"],)).fetchone()[0] == c["bob_tank"]
        assert conn.execute("SELECT COUNT(*) FROM audit_log WHERE action = 'owner_changed'").fetchone()[0] == 1


def test_owner_change_refused_while_a_plug_spans_enclosures(collective):
    from web import admin_queries as aq
    c = collective
    with get_connection() as conn:
        conn.execute("INSERT INTO plug_enclosure (plug_id, enclosure_id) VALUES (?, ?)", (c["carol_plug"], c["carol_tub"]))
    with pytest.raises(ValueError, match="shares a Plug"):
        aq.set_enclosure_owner(c["carol_tub"], c["bob"])


def test_a_plug_cannot_span_two_owners(collective):
    c = collective
    with _client() as client:
        _login(client, "alice")
        response = client.post("/admin/plugs", data={"label": "Shared", "purpose": "heat", "tracking_mode": "manual",
                                                     "enclosure_ids": [c["bob_tank"], c["carol_tank"]]})
        assert response.status_code == 303 and "same+Owner" in response.headers["location"].replace("%20", "+")
    with get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM plug WHERE label = 'Shared'").fetchone()[0] == 0


# ---- Accounts ----------------------------------------------------------------------------------

def test_keeper_with_enclosures_cannot_be_disabled_until_reassigned(collective):
    from web import admin_queries as aq
    c = collective
    with pytest.raises(ValueError, match="still owns 1"):
        authq.set_user_active(c["bob"], False)
    aq.set_enclosure_owner(c["bob_tank"], c["alice"])
    authq.set_user_active(c["bob"], False)


def test_first_admin_claims_enclosures_made_before_it(temp_db):
    with get_connection() as conn:
        conn.execute("INSERT INTO enclosure (name) VALUES ('Old tank')")
    admin_id = authq.create_user("alice", "alice-password", "admin")
    with get_connection() as conn:
        assert conn.execute("SELECT owner_user_id FROM enclosure").fetchone()[0] == admin_id
