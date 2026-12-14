"""tuya_lan's Key File import and local network check (see CONTEXT.md: Key File, Known Device;
ADR 0064). No network or Tuya cloud access: the LAN scan and key checks are monkeypatched."""
from __future__ import annotations

import asyncio
import io
import json
import sqlite3

import pytest
from starlette.datastructures import Headers, UploadFile
from starlette.requests import Request

from db.db import get_connection
from db.migrations import m0034_drop_tuya_cloud_credentials as m0034
from plugins.tuya_lan import discover as tuya_discover
from plugins.tuya_lan.key_file import KeyFileError, parse_key_file
from web import admin as admin_routes
from web import admin_queries as q
from web import plugin_catalog
from web import plugin_queries as pq

HEADER = "name,id,uuid,local_key,product_id,product_name,category,ip,online,sub,support_local\n"


def _csv(*rows: str) -> bytes:
    return (HEADER + "".join(r + "\n" for r in rows)).encode("utf-8")


PLUG = "Basking lamp,dev1,u1,key1,p1,Mini Smart Plug,cz,73.1.2.3,true,false,true"
STRIP = "Rack strip,dev2,u2,key2,p2,Smart Plug,pc,73.1.2.3,true,false,true"
SENSOR = "T&H,dev3,u3,key3,p3,T & H Sensor with external probe,qxj,73.1.2.3,true,false,true"
ZIGBEE = "Hub plug,dev4,u4,key4,p4,Zigbee Plug,cz,73.1.2.3,true,true,true"


def _request(path: str, role: str = "admin") -> Request:
    from web.main import app
    return Request({"type": "http", "method": "POST", "path": path, "query_string": b"", "headers": [],
                    "app": app, "root_path": "", "state": {"user": {"id": 1, "role": role}}})


def _upload(content: bytes) -> UploadFile:
    return UploadFile(io.BytesIO(content), filename="tuya-local-key.csv", headers=Headers({"content-type": "text/csv"}))


def _import(content: bytes, role: str = "admin"):
    return asyncio.run(admin_routes.admin_import_known_devices(_request("/admin/plugins/tuya_lan/import", role), "tuya_lan", _upload(content)))


# --- Parsing ---------------------------------------------------------------------------------------

def test_plugs_and_strips_are_imported_and_the_rest_explained():
    result = parse_key_file(_csv(PLUG, STRIP, SENSOR, ZIGBEE))
    assert [(d["external_id"], d["suggested_name"], d["is_strip"]) for d in result["devices"]] == [
        ("dev1:1", "Basking lamp", False), ("dev2:1", "Rack strip", True)]
    assert result["devices"][0]["plugin_config"] == {"local_key": "key1", "ip_address": None}
    assert "Add Plug Group" in result["devices"][1]["summary"]
    reasons = {s["name"]: s["reason"] for s in result["skipped"]}
    assert "Manual Sensor" in reasons["T&H"]
    assert "hub" in reasons["Hub plug"]


def test_public_ip_column_is_never_used():
    (device,) = parse_key_file(_csv(PLUG))["devices"]
    assert "73.1.2.3" not in json.dumps(device)


def test_columns_are_found_by_name_not_position():
    content = b"\xef\xbb\xbfcategory,local_key,ID,Name\ncz,key1,dev1,Lamp\n"  # BOM, reordered, mixed case
    (device,) = parse_key_file(content)["devices"]
    assert device["external_id"] == "dev1:1" and device["suggested_name"] == "Lamp"


@pytest.mark.parametrize("content, message", [
    (b"name,id\nLamp,dev1\n", "local_key"),
    (b"\xff\xfe\x00junk", "isn't a CSV"),
    (HEADER.encode(), "no devices"),
    (b"x" * 1_000_001, "too big"),
], ids=["no-key-column", "not-text", "empty", "too-big"])
def test_files_that_arent_key_files_are_refused(content, message):
    with pytest.raises(KeyFileError, match=message):
        parse_key_file(content)


# --- Importing ---------------------------------------------------------------------------------------

def test_import_adds_known_devices_and_reports_what_it_skipped(temp_db, active_plugins_path):
    response = _import(_csv(PLUG, STRIP, SENSOR))
    assert response.status_code == 303
    notice = response.headers["location"]
    assert "Imported%201%20plug%20and%201%20power%20strip" in notice
    assert "Skipped%201" in notice and "delete%20it%20from%20your%20Downloads" in notice
    devices = {d["external_id"]: d for d in pq.list_known_devices("tuya_lan")}
    assert set(devices) == {"dev1:1", "dev2:1"}
    assert devices["dev1:1"]["name"] == "Basking lamp"
    assert devices["dev1:1"]["plugin_config"]["local_key"] == "key1"


def test_import_is_admin_only(temp_db, active_plugins_path):
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        _import(_csv(PLUG), role="viewer")
    assert exc.value.status_code == 403
    assert pq.list_known_devices("tuya_lan") == []


def test_a_bad_file_is_explained_and_saves_nothing(temp_db, active_plugins_path):
    response = _import(b"name,id\nLamp,dev1\n")
    assert "error=" in response.headers["location"]
    assert pq.list_known_devices("tuya_lan") == []


def test_reimport_keeps_names_updates_keys_and_never_deletes(temp_db, active_plugins_path):
    _import(_csv(PLUG, STRIP))
    pq.save_known_device("tuya_lan", "dev1:1", "Hot side lamp")  # the user's own name
    _import(_csv(PLUG.replace("key1", "key1-new")))  # strip missing from the new file
    devices = {d["external_id"]: d for d in pq.list_known_devices("tuya_lan")}
    assert devices["dev1:1"]["name"] == "Hot side lamp"
    assert devices["dev1:1"]["plugin_config"]["local_key"] == "key1-new"
    assert "dev2:1" in devices


def _strip_plug(enclosure_id: int, dps: str, ip: str | None = "10.0.0.9") -> int:
    return q.create_plug(enclosure_ids=[enclosure_id], room_id=None, label=f"Outlet {dps}", purpose="heat",
                         tracking_mode="smart", tuya_device_id="dev2", tuya_local_key="old-key",
                         tuya_ip_address=ip, switch_dps_key=dps)


def test_new_key_reaches_every_registered_outlet_and_keeps_a_pinned_ip(temp_db, active_plugins_path):
    enclosure_id = q.create_enclosure("Rack", "basic", False, 1, 1, 1, 1)
    first, second = _strip_plug(enclosure_id, "1"), _strip_plug(enclosure_id, "2")
    response = _import(_csv(STRIP))
    assert "Updated%20the%20key%20for" in response.headers["location"]
    with get_connection() as conn:
        configs = [json.loads(r["plugin_config"]) for r in
                   conn.execute("SELECT plugin_config FROM plug WHERE id IN (?, ?) ORDER BY id", (first, second))]
    assert configs == [{"local_key": "key2", "ip_address": "10.0.0.9"}] * 2


# --- Scan: local network check --------------------------------------------------------------------

def _scan(monkeypatch, network: dict, outcomes: dict, known: list[dict]):
    monkeypatch.setattr(tuya_discover, "_scan_network", lambda: network)
    monkeypatch.setattr(tuya_discover, "_check_key", lambda device_id, ip, key, version: outcomes[device_id])
    return {d["external_id"]: d["summary"] for d in asyncio.run(tuya_discover.discover({}, known))}


def test_scan_reports_working_stale_offline_and_unknown_devices(monkeypatch):
    known = [{"external_id": f"dev{i}:1", "name": f"Plug {i}", "plugin_config": {"local_key": f"k{i}"}, "registered": None}
             for i in (1, 2, 3)]
    found = _scan(monkeypatch,
                  network={"dev1": ("10.0.0.1", "3.3"), "dev2": ("10.0.0.2", "3.3"), "dev9": ("10.0.0.9", "3.3")},
                  outcomes={"dev1": "ok", "dev2": "rejected"}, known=known)
    assert "Key works" in found["dev1:1"]
    assert "out of date" in found["dev2:1"]
    assert "Not found" in found["dev3:1"]
    assert "not in your Key File" in found["dev9:1"]


def test_scan_checks_a_strip_once_using_a_registered_outlets_key(monkeypatch):
    calls = []
    monkeypatch.setattr(tuya_discover, "_scan_network", lambda: {"dev2": ("10.0.0.2", "3.3")})
    monkeypatch.setattr(tuya_discover, "_check_key", lambda *args: calls.append(args) or "ok")
    known = [{"external_id": f"dev2:{dps}", "name": f"Outlet {dps}", "plugin_config": {"local_key": "k2"},
              "registered": {"type": "plug"}} for dps in ("1", "2", "3")]
    results = asyncio.run(tuya_discover.discover({}, known))
    assert len(results) == 1 and len(calls) == 1 and calls[0][2] == "k2"


def test_registered_plugs_without_a_known_device_still_have_their_key_for_scan(temp_db, active_plugins_path):
    enclosure_id = q.create_enclosure("Rack", "basic", False, 1, 1, 1, 1)
    _strip_plug(enclosure_id, "1")
    (device,) = pq.list_known_devices("tuya_lan")
    assert device["plugin_config"]["local_key"] == "old-key"


@pytest.mark.parametrize("err, outcome", [("904", "rejected"), ("914", "rejected"), ("901", "silent"), ("905", "silent")])
def test_key_check_tells_a_wrong_key_from_a_plug_that_didnt_answer(monkeypatch, err, outcome):
    import tinytuya

    class FakeDevice:
        def __init__(self, *args, **kwargs): pass
        def set_socketTimeout(self, _): pass
        def set_socketRetryLimit(self, _): pass
        def status(self): return {"Error": "x", "Err": err, "Payload": None}
    monkeypatch.setattr(tinytuya, "OutletDevice", FakeDevice)
    assert tuya_discover._check_key("dev1", "10.0.0.1", "key", "3.3") == outcome


# --- Page, manifest, migration --------------------------------------------------------------------

def test_plugin_page_shows_the_guided_steps_and_no_cloud_settings(temp_db, active_plugins_path):
    from tests.test_plugin_pages import _request as get_request
    html = admin_routes.admin_plugin_settings(get_request("/admin/plugins/tuya_lan"), "tuya_lan").body.decode("utf-8")
    assert 'action="/admin/plugins/tuya_lan/import"' in html and 'accept=".csv"' in html
    assert "docker run -d --name tuya-local-key -p 127.0.0.1:8000:8000" in html
    assert html.index("tuya_lan/import") < html.index("docker rm -f tuya-local-key")  # cleanup comes after
    assert "Access ID" not in html and "Access Secret" not in html and "plugin-warning" not in html


def test_tuya_manifest_has_no_cloud_settings():
    tuya = plugin_catalog.get_plugin("tuya_lan")
    assert tuya.valid and not tuya.settings and tuya.device_import
    assert "requires_settings" not in tuya.discovery


def test_migration_deletes_saved_cloud_credentials_and_keeps_other_settings():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE app_setting (id INTEGER PRIMARY KEY, tuya_access_id TEXT, "
                 "tuya_access_secret TEXT, tuya_api_region TEXT NOT NULL DEFAULT 'us')")
    conn.execute("INSERT INTO app_setting VALUES (1, 'id1', 'sec1', 'eu')")
    conn.execute("CREATE TABLE plugin_setting (plugin TEXT, key TEXT, value TEXT, PRIMARY KEY (plugin, key))")
    conn.executemany("INSERT INTO plugin_setting VALUES (?, ?, ?)", [
        ("tuya_lan", "access_id", "id1"), ("tuya_lan", "access_secret", "sec1"), ("tuya_lan", "api_region", "eu"),
        ("kasa_lan", "username", "me@example.com")])
    m0034.migrate(conn)
    m0034.migrate(conn)  # idempotent
    assert conn.execute("SELECT plugin, key FROM plugin_setting").fetchall() == [("kasa_lan", "username")]
    assert conn.execute("SELECT tuya_access_id, tuya_access_secret FROM app_setting").fetchone() == (None, None)
