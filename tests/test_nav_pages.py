"""Main menu and page split (see ADR 0033): every page shows the same four nav items, with the
current one marked. The Enclosures card lives on its own page at /admin/enclosures rather than on
Plugs and Sensors at /admin, and (per ADR 0033) the Rooms card lives there too, not on /admin.
"""
from __future__ import annotations

from starlette.requests import Request

from web import admin_queries as q
from web import admin as admin_routes
from web import main as main_routes


def _request(path: str, query: str = "", role: str = "admin") -> Request:
    """A bare GET request for calling a route function directly — no HTTP client needed — as a
    logged-in user of the given Role (the menu shows each Role only what it can use)."""
    from web.main import app
    scope = {"type": "http", "method": "GET", "path": path, "query_string": query.encode(),
             "headers": [], "app": app, "root_path": "",
             "state": {"user": {"id": 1, "username": role, "role": role}}}
    return Request(scope)


def _html(response) -> str:
    return response.body.decode("utf-8")


def _current_nav_item(html: str) -> str | None:
    """The label of the nav link marked aria-current="page", or None."""
    marker = 'aria-current="page"'
    if marker not in html:
        return None
    line = next(l for l in html.splitlines() if marker in l)
    return line.split(">")[1].split("<")[0]


def test_enclosures_page_lists_rooms_and_enclosures_and_is_marked_current(temp_db):
    q.create_enclosure("Dart", "basic", False, 7, 3, 7, 30)
    q.create_room("Living Room")

    html = _html(admin_routes.admin_enclosures(_request("/admin/enclosures")))

    assert "Husbandry Tracker Enclosures" in html
    assert "Dart" in html
    assert "+ Add Enclosure" in html
    assert "Living Room" in html
    assert "+ Add Room" in html
    # Moved here from App Admin (RHA-131).
    assert "+ Add Animal" in html and 'href="/add-pet/"' in html and 'href="/backfill/"' in html
    assert _current_nav_item(html) == "Enclosures"


def test_enclosures_page_hides_room_management_from_a_keeper(temp_db):
    q.create_room("Living Room")

    html = _html(admin_routes.admin_enclosures(_request("/admin/enclosures", role="keeper")))

    assert "Living Room" in html
    assert "+ Add Room" not in html
    assert "onRoomDragStart" not in html
    assert "+ Add Enclosure" in html and "+ Add Animal" in html


def test_devices_page_has_neither_the_enclosures_card_nor_the_rooms_card(temp_db):
    html = _html(admin_routes.admin_index(_request("/admin/")))

    assert "Husbandry Tracker Devices" in html
    assert "+ Add Enclosure" not in html
    assert "+ Add Room" not in html
    assert "+ Add Plug Group" in html  # moved here from App Admin (RHA-131)
    assert _current_nav_item(html) == "Devices"


def test_devices_page_offers_a_keeper_no_room_parent(temp_db):
    html = _html(admin_routes.admin_index(_request("/admin/", role="keeper")))
    assert '<option value="room">Room</option>' not in html
    assert '<option value="room">Room</option>' in _html(admin_routes.admin_index(_request("/admin/")))


def test_app_admin_holds_only_admin_only_cards(temp_db):
    html = _html(admin_routes.admin_app(_request("/admin/app/")))
    for title in ("Users", "Knowledge Base", "Gene Catalog", "Plugins", "App Settings"):
        assert f"<h2>{title}</h2>" in html
    for gone in ("+ Add Animal", "+ Add Room", "+ Add Enclosure", "+ Add Sensor", "+ Add Plug",
                 "Add New Pet", "Backfill Data"):
        assert gone not in html


def test_dashboard_nav_has_every_main_item_and_marks_dashboard(temp_db):
    # An empty DB counts as a fresh install, which redirects to the Setup Wizard (ADR 0031);
    # ?setup=skip is the Wizard's own "Skip for now" bypass, so the Dashboard itself renders.
    html = _html(main_routes.dashboard(_request("/", "setup=skip")))

    # The Guide is linked from Help (ADR 0039) rather than from the menu; About is part of Help.
    for label in ("Dashboard", "Enclosures", "Devices", "Account", "Admin", "Help"):
        assert f">{label}</a>" in html
    assert _current_nav_item(html) == "Dashboard"


def test_a_keeper_menu_has_no_admin_link(temp_db):
    html = _html(main_routes.dashboard(_request("/", "setup=skip", role="keeper")))
    for label in ("Dashboard", "Enclosures", "Devices", "Account", "Help"):
        assert f">{label}</a>" in html
    assert ">Admin</a>" not in html


def test_deleting_an_enclosure_returns_to_the_rooms_and_enclosures_page(temp_db):
    enclosure_id = q.create_enclosure("Dart", "basic", False, 7, 3, 7, 30)

    response = admin_routes.admin_delete_enclosure(enclosure_id)

    assert response.status_code == 303
    assert response.headers["location"] == "/admin/enclosures"


def test_deleting_a_room_returns_to_the_rooms_and_enclosures_page(temp_db):
    room_id = q.create_room("Living Room")

    response = admin_routes.admin_delete_room(room_id)

    assert response.status_code == 303
    assert response.headers["location"] == "/admin/enclosures"


def test_a_missing_room_redirects_to_the_rooms_and_enclosures_page(temp_db):
    response = admin_routes.admin_room_detail(_request("/admin/rooms/999999"), 999999)

    assert response.status_code == 303
    assert response.headers["location"] == "/admin/enclosures"
