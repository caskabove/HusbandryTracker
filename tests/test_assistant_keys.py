"""Assistant Keys and Connect Your AI Assistant (see CONTEXT.md: Assistant Key, Connect Your AI
Assistant; ADR 0069; RHA-139).

Alice is the Admin; Bob and Carol are Keepers with one Enclosure (and Animal) each, in a shared
Room that also has a Room Sensor. The Husbandry Assistant is Active.
"""
from __future__ import annotations

import io
import json
import re
import zipfile

import pytest
from starlette.testclient import TestClient

import assistant_keys
from active_plugins import write_active_plugins
from db.db import get_connection
from ingest import ingest
from ingest.ingest import _drain_inbox, _export_husbandry_assistant_registry, _load_validator
from plugins.husbandry_assistant import core
from web import auth_queries as authq
from web import assistant_connect


@pytest.fixture
def home(json_dirs, temp_db, active_plugins_path, monkeypatch):
    write_active_plugins(["husbandry_assistant"])
    monkeypatch.setattr(core, "_last_seen", {})
    ingest._reading_summary_cache["at"] = None
    ids = {name: authq.create_user(name, f"{name}-password", role)
           for name, role in (("alice", "admin"), ("bob", "keeper"), ("carol", "keeper"))}
    with get_connection() as conn:
        def insert(sql, params=()):
            return conn.execute(sql, params).lastrowid
        ids["rack"] = insert("INSERT INTO room (name) VALUES ('Rack')")
        ids["attic"] = insert("INSERT INTO room (name) VALUES ('Attic')")
        ids["bob_tank"] = insert("INSERT INTO enclosure (name, room_id, owner_user_id) VALUES ('Bob tank', ?, ?)",
                                 (ids["rack"], ids["bob"]))
        ids["carol_tank"] = insert("INSERT INTO enclosure (name, room_id, owner_user_id) VALUES ('Carol tank', ?, ?)",
                                   (ids["rack"], ids["carol"]))
        ids["attic_tank"] = insert("INSERT INTO enclosure (name, room_id, owner_user_id) VALUES ('Attic tank', ?, ?)",
                                   (ids["attic"], ids["carol"]))
        ids["bob_snake"] = insert("INSERT INTO animal (enclosure_id, name) VALUES (?, 'Noodle')", (ids["bob_tank"],))
        ids["carol_gecko"] = insert("INSERT INTO animal (enclosure_id, name) VALUES (?, 'Pickle')", (ids["carol_tank"],))
        ids["bob_probe"] = insert("INSERT INTO sensor (enclosure_id, label, tracking_mode) VALUES (?, 'Bob probe', 'manual')",
                                  (ids["bob_tank"],))
        ids["carol_probe"] = insert(
            "INSERT INTO sensor (enclosure_id, label, tracking_mode) VALUES (?, 'Carol probe', 'manual')", (ids["carol_tank"],))
        ids["rack_sensor"] = insert("INSERT INTO sensor (room_id, label, tracking_mode) VALUES (?, 'Rack air', 'manual')",
                                    (ids["rack"],))
        ids["attic_sensor"] = insert("INSERT INTO sensor (room_id, label, tracking_mode) VALUES (?, 'Attic air', 'manual')",
                                     (ids["attic"],))
    return ids


def _connect_as(monkeypatch, user_id: int) -> str:
    """Makes the user a key, exports it, and connects 'the AI Assistant' with it."""
    key = authq.generate_assistant_key(user_id)
    _export_husbandry_assistant_registry()
    monkeypatch.setenv(assistant_keys.ENV_VAR, key)
    return key


def _inbox_events(json_dirs, kind: str) -> list[dict]:
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted((json_dirs["inbox"] / kind).glob("*.json"))]


# ---- Keys --------------------------------------------------------------------------------------

def test_only_the_hash_is_stored_and_a_guest_gets_no_key(home):
    key = authq.generate_assistant_key(home["bob"])
    assert key.startswith("ht_") and len(key) > 40
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM user WHERE id = ?", (home["bob"],)).fetchone()
        guest_id = conn.execute("SELECT id FROM user WHERE guest_of_user_id = ?", (home["bob"],)).fetchone()[0]
    assert row["assistant_key_hash"] == assistant_keys.hash_key(key)
    assert key not in json.dumps(dict(row))
    with pytest.raises(ValueError, match="Guest"):
        authq.generate_assistant_key(guest_id)


def test_the_registry_lists_hashes_of_active_admin_and_keeper_keys_only(home):
    alice_key = authq.generate_assistant_key(home["alice"])
    authq.generate_assistant_key(home["carol"])
    with get_connection() as conn:
        conn.execute("UPDATE user SET is_active = 0 WHERE id = ?", (home["carol"],))
    _export_husbandry_assistant_registry()
    snap = core._read_snapshot()
    assert [(k["username"], k["key_hash"]) for k in snap["assistant_keys"]] == [
        ("alice", assistant_keys.hash_key(alice_key))]
    assert alice_key not in json.dumps(snap)


def test_no_key_or_an_unknown_key_is_refused(home, monkeypatch):
    authq.generate_assistant_key(home["alice"])
    _export_husbandry_assistant_registry()
    monkeypatch.delenv(assistant_keys.ENV_VAR, raising=False)
    with pytest.raises(core.AssistantError, match="isn't connected with an Assistant Key"):
        core.overview()
    monkeypatch.setenv(assistant_keys.ENV_VAR, "ht_not-a-real-key")
    with pytest.raises(core.AssistantError, match="doesn't recognise"):
        core.overview()


def test_regenerating_cuts_off_the_old_key(home, monkeypatch):
    old = _connect_as(monkeypatch, home["bob"])
    assert core.overview()["connected_as"] == {"username": "bob", "role": "keeper"}
    authq.generate_assistant_key(home["bob"])
    _export_husbandry_assistant_registry()
    monkeypatch.setenv(assistant_keys.ENV_VAR, old)
    with pytest.raises(core.AssistantError, match="doesn't recognise"):
        core.overview()


# ---- What a key sees -----------------------------------------------------------------------------

def test_a_keepers_key_sees_only_their_own_records(home, monkeypatch):
    _connect_as(monkeypatch, home["bob"])
    snap = core.load_snapshot()
    assert [e["name"] for e in snap["enclosures"]] == ["Bob tank"]
    assert [a["name"] for a in snap["animals"]] == ["Noodle"]
    assert [r["name"] for r in snap["rooms"]] == ["Rack"]
    # Their own probe to log to; the Room Sensor of the Room they're in to read, not log to.
    assert [s["label"] for s in snap["manual_sensors"]] == ["Bob probe"]
    assert sorted(s["label"] for s in snap["sensors"]) == ["Bob probe", "Rack air"]
    assert "assistant_keys" not in snap
    assert core.find("Pickle")["animals"] == []
    with pytest.raises(core.AssistantError):
        core.log_care_event(home["carol_tank"], "watering", confirmed=True)


def test_the_admins_key_sees_everything(home, monkeypatch):
    _connect_as(monkeypatch, home["alice"])
    snap = core.load_snapshot()
    assert sorted(e["name"] for e in snap["enclosures"]) == ["Attic tank", "Bob tank", "Carol tank"]


def test_only_the_admins_key_may_change_the_knowledge_base(home, monkeypatch):
    _connect_as(monkeypatch, home["bob"])
    with pytest.raises(core.AssistantError, match="Only the Admin"):
        core.knowledge_base_change("snake", {"basking_max_f": 95}, "told by Admin", profile_key="ball_python")


# ---- Ingest checks again ---------------------------------------------------------------------

def test_an_entry_is_logged_as_the_key_owner_via_the_assistant(home, monkeypatch, json_dirs):
    _connect_as(monkeypatch, home["bob"])
    core.log_care_event(home["bob_tank"], "watering", confirmed=True)
    [event] = _inbox_events(json_dirs, "care_event")
    assert event["assistant_key_hash"] == assistant_keys.hash_key(__import__("os").environ[assistant_keys.ENV_VAR])
    _drain_inbox(_load_validator())
    with get_connection() as conn:
        row = conn.execute("SELECT logged_by_user_id, logged_via FROM care_event WHERE enclosure_id = ?",
                           (home["bob_tank"],)).fetchone()
        last_used = conn.execute("SELECT assistant_key_last_used_at FROM user WHERE id = ?",
                                 (home["bob"],)).fetchone()[0]
    assert (row["logged_by_user_id"], row["logged_via"]) == (home["bob"], "assistant")
    assert last_used is not None


def test_a_key_regenerated_after_the_event_was_written_is_quarantined(home, monkeypatch, json_dirs):
    _connect_as(monkeypatch, home["bob"])
    core.log_care_event(home["bob_tank"], "watering", confirmed=True)
    authq.generate_assistant_key(home["bob"])  # the old key is cut off before Ingest runs
    _drain_inbox(_load_validator())
    with get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM care_event").fetchone()[0] == 0
    assert list((json_dirs["inbox"] / "_rejected" / "care_event").glob("*.json"))


def test_a_disabled_account_is_quarantined(home, monkeypatch, json_dirs):
    _connect_as(monkeypatch, home["bob"])
    core.log_enclosure_note(home["bob_tank"], "Misted", confirmed=True)
    with get_connection() as conn:
        conn.execute("UPDATE user SET is_active = 0 WHERE id = ?", (home["bob"],))
    _drain_inbox(_load_validator())
    with get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM enclosure_note").fetchone()[0] == 0


def test_ingest_refuses_a_keepers_event_for_someone_elses_record(home, monkeypatch, json_dirs):
    """A forged or stale event naming another keeper's Enclosure, or a Room Sensor they only read."""
    key = authq.generate_assistant_key(home["bob"])
    from plugins.common import write_event
    write_event("husbandry_assistant", "x", "care_event", {"enclosure_id": home["carol_tank"], "care_kind": "watering"},
                assistant_key_hash=assistant_keys.hash_key(key))
    write_event("husbandry_assistant", "y", "manual_reading",
                {"sensor_id": home["rack_sensor"], "values": {"temperature_c": 27}},
                assistant_key_hash=assistant_keys.hash_key(key))
    _drain_inbox(_load_validator())
    with get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM care_event").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM sensor_reading").fetchone()[0] == 0


def test_ingest_refuses_a_keepers_knowledge_base_change(home, json_dirs):
    key = authq.generate_assistant_key(home["bob"])
    from plugins.common import write_event
    write_event("husbandry_assistant", "kb", "kb_update",
                {"category": "snake", "profile_key": "ball_python", "values": {"basking_max_f": 99},
                 "expected": {}, "source": "told by Admin"},
                assistant_key_hash=assistant_keys.hash_key(key))
    _drain_inbox(_load_validator())
    assert list((json_dirs["inbox"] / "_rejected" / "kb_update").glob("*.json"))


def test_an_event_without_a_key_is_quarantined(home, json_dirs):
    from plugins.common import write_event
    write_event("husbandry_assistant", "x", "care_event", {"enclosure_id": home["bob_tank"], "care_kind": "watering"})
    _drain_inbox(_load_validator())
    with get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM care_event").fetchone()[0] == 0


def test_reading_alone_updates_last_used_at_most_every_ten_minutes(home, monkeypatch, json_dirs):
    _connect_as(monkeypatch, home["bob"])
    core.overview()
    core.care_status()
    assert len(_inbox_events(json_dirs, "assistant_seen")) == 1
    _drain_inbox(_load_validator())
    assert authq.get_assistant_key_info(home["bob"])["last_used_at"] is not None


def test_each_app_gets_its_own_last_used_until_the_key_changes(home, monkeypatch, json_dirs):
    _connect_as(monkeypatch, home["bob"])
    monkeypatch.setenv(assistant_keys.APP_ENV_VAR, "claude_code")
    core.log_care_event(home["bob_tank"], "watering", confirmed=True)
    _drain_inbox(_load_validator())
    assert set(authq.get_assistant_key_info(home["bob"])["used_by_app"]) == {"claude_code"}
    authq.generate_assistant_key(home["bob"])
    assert authq.get_assistant_key_info(home["bob"])["used_by_app"] == {}


def test_an_unknown_or_missing_app_label_still_counts_as_use(home, monkeypatch, json_dirs):
    _connect_as(monkeypatch, home["bob"])
    monkeypatch.setenv(assistant_keys.APP_ENV_VAR, "something-else")
    core.log_care_event(home["bob_tank"], "watering", confirmed=True)
    _drain_inbox(_load_validator())
    info = authq.get_assistant_key_info(home["bob"])
    assert info["last_used_at"] is not None and info["used_by_app"] == {}


# ---- Shown as "via AI Assistant" ----------------------------------------------------------------

def test_the_label_says_via_ai_assistant_even_on_the_owners_own_record(home):
    from web.ownership import logged_by_sql
    with get_connection() as conn:
        conn.execute("INSERT INTO care_event (enclosure_id, kind, occurred_at, logged_by_user_id, logged_via) "
                     "VALUES (?, 'watering', '2026-12-01 12:00:00', ?, 'assistant')", (home["bob_tank"], home["bob"]))
        conn.execute("INSERT INTO care_event (enclosure_id, kind, occurred_at, logged_by_user_id) "
                     "VALUES (?, 'spot_clean', '2026-12-01 12:00:00', ?)", (home["bob_tank"], home["bob"]))
        rows = conn.execute(f"SELECT kind, {logged_by_sql('ce', 'ce.enclosure_id')} FROM care_event ce "
                            "ORDER BY kind").fetchall()
    assert [(r["kind"], r["logged_by"]) for r in rows] == [("spot_clean", None), ("watering", "bob via AI Assistant")]


# ---- The Account page panel -----------------------------------------------------------------------

def _client() -> TestClient:
    from web.main import app
    return TestClient(app, follow_redirects=False)


def _login(client: TestClient, username: str) -> None:
    response = client.post("/login", data={"username": username, "password": f"{username}-password", "next": ""})
    assert response.status_code == 303


def test_the_panel_shows_only_once_the_assistant_is_active(home):
    with _client() as client:
        _login(client, "bob")
        assert "Connect Your AI Assistant" in client.get("/account").text
        write_active_plugins([])
        assert "Connect Your AI Assistant" not in client.get("/account").text
        assert client.post("/account/assistant-key").status_code == 404


def test_making_a_key_shows_it_once_inside_each_setup(home):
    with _client() as client:
        _login(client, "bob")
        response = client.post("/account/assistant-key")
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        key = re.search(r"ht_[A-Za-z0-9_-]{40,}", response.text).group(0)
        assert authq.get_assistant_key_info(home["bob"])["has_key"]
        assert response.text.count(key) == 2  # Claude Desktop's config and Claude Code's command
        assert "Claude Desktop" in response.text and "Claude Code" in response.text
        again = client.get("/account").text
        assert key not in again and "Last used: <strong>not yet</strong>" in again
        assert client.post("/account/assistant-key/remove").status_code == 303
        assert not authq.get_assistant_key_info(home["bob"])["has_key"]


def test_a_guest_gets_no_panel_and_cannot_make_a_key(home):
    authq.set_guest_account(home["bob"], True, "editable", "sitter-password")
    with _client() as client:
        response = client.post("/login", data={"username": "bob-guest", "password": "sitter-password", "next": ""})
        assert response.status_code == 303
        assert "Connect Your AI Assistant" not in client.get("/account").text
        assert client.post("/account/assistant-key").status_code in (303, 403)
    with get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM user WHERE assistant_key_hash IS NOT NULL").fetchone()[0] == 0


def test_the_setups_carry_the_key_and_the_server_command(home):
    claude_desktop, claude_code = assistant_connect.vendors("ht_example")
    config = json.loads(claude_desktop["setup"])["mcpServers"]["husbandry-tracker"]
    assert config["env"] == {assistant_keys.ENV_VAR: "ht_example", assistant_keys.APP_ENV_VAR: "claude_desktop"}
    assert [config["command"], *config["args"]] == assistant_connect.server_command()
    assert claude_code["setup"].startswith("claude mcp add husbandry-tracker --scope user -e "
                                           f"{assistant_keys.ENV_VAR}=ht_example "
                                           f"-e {assistant_keys.APP_ENV_VAR}=claude_code -- ")


def test_the_skill_bundle_is_one_husbandry_assistant_folder(home):
    with _client() as client:
        _login(client, "bob")
        response = client.get("/account/assistant/skill.zip")
    assert response.status_code == 200
    names = zipfile.ZipFile(io.BytesIO(response.content)).namelist()
    assert "husbandry-assistant/SKILL.md" in names
    assert all(n.startswith("husbandry-assistant/") for n in names)
    assert any(n.startswith("husbandry-assistant/abilities/") for n in names)
