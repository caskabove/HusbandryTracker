"""Install on this computer (see CONTEXT.md: Connect Your AI Assistant; ADR 0070).

Every test runs in a throwaway home folder (conftest.py's _no_real_ai_assistants). Claude Code's
`claude mcp` command is faked: it records each call and keeps ~/.claude.json the way Claude Code
would. Bob is a Keeper, Alice the Admin.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from active_plugins import write_active_plugins
from assistant_keys import ENV_VAR, hash_key
from db.db import get_connection
from web import assistant_install as ai
from web import auth_queries as authq


@pytest.fixture
def fake_claude_code(_no_real_ai_assistants, monkeypatch):
    home: Path = _no_real_ai_assistants
    state = home / ".claude.json"
    calls: list[list[str]] = []

    def run(*args: str) -> subprocess.CompletedProcess:
        calls.append(list(args))
        data = json.loads(state.read_text(encoding="utf-8")) if state.exists() else {}
        servers = data.setdefault("mcpServers", {})
        if args[:2] == ("mcp", "add"):
            env = dict(args[i + 1].split("=", 1) for i, a in enumerate(args[:args.index("--")]) if a == "-e")
            servers[args[2]] = {"command": args[args.index("--") + 1], "args": list(args[args.index("--") + 2:]), "env": env}
        elif args[:2] == ("mcp", "remove"):
            servers.pop(args[2], None)
        state.write_text(json.dumps(data), encoding="utf-8")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(ai, "claude_cli", lambda: "claude")
    monkeypatch.setattr(ai, "_run_cli", run)
    return calls


@pytest.fixture
def store_desktop(_no_real_ai_assistants) -> Path:
    """The Microsoft Store build of Claude Desktop, installed but never configured."""
    package = _no_real_ai_assistants / "AppData" / "Local" / "Packages" / "Claude_pzs8sxrjxfjjc"
    package.mkdir(parents=True)
    return package / "LocalCache" / "Roaming" / "Claude" / "claude_desktop_config.json"


@pytest.fixture
def accounts(temp_db, active_plugins_path):
    write_active_plugins(["husbandry_assistant"])
    return {name: authq.create_user(name, f"{name}-password", role) for name, role in (("alice", "admin"), ("bob", "keeper"))}


def _client(username: str) -> TestClient:
    from web.main import app
    client = TestClient(app, follow_redirects=False)
    client.__enter__()
    client.post("/login", data={"username": username, "password": f"{username}-password", "next": ""})
    return client


def _desktop_key(path: Path) -> str:
    return json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["husbandry-tracker"]["env"][ENV_VAR]


def _code_key(home: Path) -> str:
    return json.loads((home / ".claude.json").read_text(encoding="utf-8"))["mcpServers"]["husbandry-tracker"]["env"][ENV_VAR]


# ---- Finding what's on this computer ----------------------------------------------------------------

def test_nothing_installed_shows_as_not_available(accounts):
    rows = ai.status({}, None)
    assert [(r["label"], r["available"], r["connection"]) for r in rows] == [
        ("Claude Code", False, "missing"), ("Claude Desktop", False, "missing")]


def test_the_store_build_of_claude_desktop_is_found(store_desktop):
    assert ai.claude_desktop_config_file() == store_desktop


def test_the_claude_data_folder_wins_over_a_leftover_older_config(accounts, store_desktop, _no_real_ai_assistants):
    """Newer Claude Desktops read only Claude-Data, but the older file can still be there."""
    store_desktop.parent.mkdir(parents=True)
    leftover = json.dumps({"mcpServers": {"husbandry-tracker": {"env": {ENV_VAR: "old"}}}})
    store_desktop.write_text(leftover, encoding="utf-8")
    root = _no_real_ai_assistants / "AppData" / "Local" / "Claude-Data"
    (root / "claude_another").mkdir(parents=True)
    folder = root / "claude_pzs8sxrjxfjjc"  # the installed package's own folder
    folder.mkdir()
    assert ai.connection_key_hashes() == {}  # the leftover doesn't count as installed
    config = folder / "claude_desktop_config.json"
    config.write_text(json.dumps({"preferences": {"a": 1}}), encoding="utf-8")
    _client("bob").post("/account/assistant/install", data={"target": "claude_desktop"})
    assert hash_key(_desktop_key(config)) == authq.get_assistant_key_hash(accounts["bob"])
    assert json.loads(config.read_text(encoding="utf-8"))["preferences"] == {"a": 1}
    assert store_desktop.read_text(encoding="utf-8") == leftover


def test_a_claude_data_folder_without_a_store_package_is_found(_no_real_ai_assistants):
    folder = _no_real_ai_assistants / "AppData" / "Local" / "Claude-Data" / "claude_abc"
    folder.mkdir(parents=True)
    assert ai.claude_desktop_config_file() == folder / "claude_desktop_config.json"


def test_the_account_page_says_the_desktop_skill_is_optional_and_what_to_ask(accounts, store_desktop):
    page = _client("bob").get("/account").text
    assert "It works without the skill" in page and "Upload a skill" in page
    assert "<code>Using Husbandry Tracker, what&#39;s overdue?</code>" in page and "/husbandry-assistant" not in page


def test_the_classic_claude_desktop_is_found(_no_real_ai_assistants):
    (_no_real_ai_assistants / "AppData" / "Local" / "AnthropicClaude").mkdir(parents=True)
    assert ai.claude_desktop_config_file() == (
        _no_real_ai_assistants / "AppData" / "Roaming" / "Claude" / "claude_desktop_config.json")


# ---- Install ----------------------------------------------------------------------------------------

def test_install_for_claude_code_puts_in_the_skill_and_a_working_key(accounts, fake_claude_code, _no_real_ai_assistants):
    client = _client("bob")
    response = client.post("/account/assistant/install", data={"target": "claude_code"})
    assert "Installed+for+Claude+Code" in response.headers["location"] or "Installed%20for%20Claude%20Code" in response.headers["location"]
    skill = _no_real_ai_assistants / ".claude" / "skills" / "husbandry-assistant"
    assert (skill / "SKILL.md").exists() and (skill / "abilities" / "log.md").exists()
    key = _code_key(_no_real_ai_assistants)
    assert hash_key(key) == authq.get_assistant_key_hash(accounts["bob"])  # the key it holds works
    assert key not in client.get("/account").text  # and is never shown
    page = client.get("/account").text
    assert "Start a new Claude Code session to finish" in page and "Remove from this computer" in page


def test_install_for_claude_desktop_keeps_other_entries_and_saves_a_backup(accounts, store_desktop):
    store_desktop.parent.mkdir(parents=True)
    store_desktop.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}, "theme": "dark"}), encoding="utf-8")
    _client("bob").post("/account/assistant/install", data={"target": "claude_desktop"})
    config = json.loads(store_desktop.read_text(encoding="utf-8"))
    assert config["theme"] == "dark" and config["mcpServers"]["other"] == {"command": "x"}
    assert hash_key(_desktop_key(store_desktop)) == authq.get_assistant_key_hash(accounts["bob"])
    assert len(list(store_desktop.parent.glob("claude_desktop_config.json.*.bak"))) == 1


def test_a_config_that_isnt_json_is_left_alone_and_the_old_key_kept(accounts, store_desktop):
    authq.generate_assistant_key(accounts["bob"])
    before = authq.get_assistant_key_hash(accounts["bob"])
    store_desktop.parent.mkdir(parents=True)
    store_desktop.write_text("{ not json", encoding="utf-8")
    response = _client("bob").post("/account/assistant/install", data={"target": "claude_desktop"})
    assert "error=" in response.headers["location"]
    assert store_desktop.read_text(encoding="utf-8") == "{ not json"
    assert authq.get_assistant_key_hash(accounts["bob"]) == before


def test_a_different_skill_in_the_folder_is_left_alone(accounts, fake_claude_code, _no_real_ai_assistants):
    folder = _no_real_ai_assistants / ".claude" / "skills" / "husbandry-assistant"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: something-else\n---\n", encoding="utf-8")
    response = _client("bob").post("/account/assistant/install", data={"target": "claude_code"})
    assert "error=" in response.headers["location"]
    assert "something-else" in (folder / "SKILL.md").read_text(encoding="utf-8")


# ---- One key, everywhere it's installed ----------------------------------------------------------------

def test_a_new_key_reaches_every_connection_install_put_here(accounts, fake_claude_code, store_desktop, _no_real_ai_assistants):
    client = _client("bob")
    client.post("/account/assistant/install", data={"target": "claude_code"})
    client.post("/account/assistant/install", data={"target": "claude_desktop"})
    current = authq.get_assistant_key_hash(accounts["bob"])
    assert hash_key(_code_key(_no_real_ai_assistants)) == current == hash_key(_desktop_key(store_desktop))
    client.post("/account/assistant-key")  # a new key by hand
    current = authq.get_assistant_key_hash(accounts["bob"])
    assert hash_key(_code_key(_no_real_ai_assistants)) == current == hash_key(_desktop_key(store_desktop))


def test_another_accounts_connection_is_named_and_survives_removing_yours(accounts, fake_claude_code, store_desktop):
    _client("alice").post("/account/assistant/install", data={"target": "claude_code"})
    bob = _client("bob")
    assert "Connected as <strong>alice</strong>" in bob.get("/account").text
    bob.post("/account/assistant/install", data={"target": "claude_desktop"})
    bob.post("/account/assistant-key/remove", data={"also_uninstall": "true"})
    assert "husbandry-tracker" not in json.loads(store_desktop.read_text(encoding="utf-8")).get("mcpServers", {})
    assert ai.connection_key_hashes()[ai.CLAUDE_CODE] == authq.get_assistant_key_hash(accounts["alice"])


def test_remove_from_this_computer_takes_out_the_skill_and_connections(accounts, fake_claude_code, _no_real_ai_assistants):
    client = _client("bob")
    client.post("/account/assistant/install", data={"target": "claude_code"})
    client.post("/account/assistant/uninstall")
    assert not (_no_real_ai_assistants / ".claude" / "skills" / "husbandry-assistant").exists()
    assert ai.connection_key_hashes() == {}
    assert authq.get_assistant_key_hash(accounts["bob"]) is not None  # the key itself stays


def test_a_guest_cant_install(accounts, fake_claude_code):
    guest = authq.get_guest_account(accounts["bob"])
    authq.set_guest_account(accounts["bob"], True, "editable", "sitter-password")
    from web.main import app
    with TestClient(app, follow_redirects=False) as client:
        client.post("/login", data={"username": guest["username"], "password": "sitter-password", "next": ""})
        client.post("/account/assistant/install", data={"target": "claude_code"})
    assert fake_claude_code == []


def test_activating_points_to_the_install_step(accounts):
    write_active_plugins([])
    alice = _client("alice")
    button = 'href="/account#assistant" class="button-link"'
    assert button not in alice.get("/admin/plugins/husbandry_assistant").text
    page = alice.post("/admin/plugins/husbandry_assistant/activate", follow_redirects=True).text
    assert "Husbandry Assistant is on. Next, connect your Claude." in page and "Install on this computer" in page
    assert 'id="assistant"' in page
    assert button in alice.get("/admin/plugins/husbandry_assistant").text


# ---- Working or only installed -------------------------------------------------------------------------

def _use(user_id: int, app: str) -> None:
    with get_connection() as conn:
        conn.execute("INSERT INTO assistant_app_use VALUES (?, ?, datetime('now', 'localtime'))", (user_id, app))


def test_one_app_working_doesnt_make_the_other_look_working(accounts, fake_claude_code, store_desktop):
    client = _client("bob")
    client.post("/account/assistant/install", data={"target": "claude_code"})
    client.post("/account/assistant/install", data={"target": "claude_desktop"})
    _use(accounts["bob"], "claude_code")
    page = client.get("/account").text
    assert page.count("<strong>Working.</strong> Last used today at") == 1
    assert "Restart Claude Desktop to finish" in page


def test_a_connection_from_before_tracking_asks_for_a_reinstall(accounts, store_desktop):
    key = authq.generate_assistant_key(accounts["bob"])
    store_desktop.parent.mkdir(parents=True)
    store_desktop.write_text(json.dumps({"mcpServers": {"husbandry-tracker": {"env": {ENV_VAR: key}}}}), encoding="utf-8")
    assert "Click Reinstall to track" in _client("bob").get("/account").text


def test_a_failed_install_keeps_each_apps_last_used(accounts, store_desktop):
    authq.generate_assistant_key(accounts["bob"])
    _use(accounts["bob"], "claude_code")
    before = authq.get_assistant_key_info(accounts["bob"])
    store_desktop.parent.mkdir(parents=True)
    store_desktop.write_text("{ not json", encoding="utf-8")
    _client("bob").post("/account/assistant/install", data={"target": "claude_desktop"})
    assert authq.get_assistant_key_info(accounts["bob"]) == before


# ---- Restart Claude Desktop ----------------------------------------------------------------------------

STORE_EXE = r"C:\Program Files\WindowsApps\Claude_20.3155.1.0_x64__pzs8sxrjxfjjc\app\Claude.exe"
RESTART = "/account/assistant/restart-desktop"


def test_the_restart_puts_the_connection_back_if_claude_desktop_dropped_it(accounts, store_desktop, monkeypatch):
    client = _client("bob")
    client.post("/account/assistant/install", data={"target": "claude_desktop"})
    installed, opened = _desktop_key(store_desktop), []

    def close():
        store_desktop.write_text(json.dumps({"preferences": {"a": 1}}), encoding="utf-8")
        return STORE_EXE
    monkeypatch.setattr(ai.claude_desktop_app, "close", close)
    monkeypatch.setattr(ai.claude_desktop_app, "open_again", lambda exe: opened.append(exe))
    assert "notice=" in client.post(RESTART).headers["location"]
    assert _desktop_key(store_desktop) == installed and opened == [STORE_EXE]
    assert json.loads(store_desktop.read_text(encoding="utf-8"))["preferences"] == {"a": 1}


def test_claude_desktop_is_reopened_even_if_its_settings_cant_be_fixed(accounts, store_desktop, monkeypatch):
    client = _client("bob")
    client.post("/account/assistant/install", data={"target": "claude_desktop"})
    opened = []

    def close():
        store_desktop.write_text("{ not json", encoding="utf-8")
        return STORE_EXE
    monkeypatch.setattr(ai.claude_desktop_app, "close", close)
    monkeypatch.setattr(ai.claude_desktop_app, "open_again", lambda exe: opened.append(exe))
    assert "error=" in client.post(RESTART).headers["location"]
    assert opened == [STORE_EXE]


def test_a_restart_that_fails_points_to_the_manual_steps(accounts, store_desktop, monkeypatch):
    client = _client("bob")
    client.post("/account/assistant/install", data={"target": "claude_desktop"})

    def close():
        raise ai.claude_desktop_app.RestartError("Claude Desktop didn't close.")
    monkeypatch.setattr(ai.claude_desktop_app, "close", close)
    assert "by%20hand" in client.post(RESTART).headers["location"]
    assert "Restart it yourself" in client.get("/account").text


def test_no_restart_from_another_device_or_without_your_own_connection(accounts, store_desktop, monkeypatch):
    def close():
        raise AssertionError("closed Claude Desktop")
    monkeypatch.setattr(ai.claude_desktop_app, "close", close)
    client = _client("bob")
    assert "Install%20it%20first" in client.post(RESTART).headers["location"]
    client.post("/account/assistant/install", data={"target": "claude_desktop"})
    monkeypatch.setattr(ai.claude_desktop_app, "is_running", lambda: True)
    assert RESTART in client.get("/account").text
    monkeypatch.setattr("web.main._is_local_request", lambda request: False)
    assert "only%20be%20restarted%20from" in client.post(RESTART).headers["location"]
    assert RESTART not in client.get("/account").text


def test_only_claude_desktops_own_app_is_closed_never_claude_code(monkeypatch):
    app = ai.claude_desktop_app
    monkeypatch.setattr(app, "_claude_processes", lambda: [
        (1, 99, r"C:\Users\x\.local\bin\claude.exe"), (2, 99, STORE_EXE), (3, 2, STORE_EXE)])
    assert app._main_processes() == [(2, STORE_EXE)]
    assert app.launch_command(STORE_EXE) == ["explorer.exe", r"shell:AppsFolder\Claude_pzs8sxrjxfjjc!Claude"]


# ---- After activating ------------------------------------------------------------------------------------

def test_activating_goes_straight_to_the_connect_panel(accounts):
    write_active_plugins([])
    location = _client("alice").post("/admin/plugins/husbandry_assistant/activate").headers["location"]
    assert location.startswith("/account?notice=") and location.endswith("#assistant")


def test_keepers_are_told_once_that_they_can_connect(accounts):
    message = "You can now connect Claude"
    bob = _client("bob")
    assert message in bob.get("/").text
    assert message not in _client("alice").get("/?setup=skip").text  # the Admin came through Activate
    write_active_plugins([])
    assert message not in bob.get("/").text
    write_active_plugins(["husbandry_assistant"])
    bob.post("/account/assistant/dismiss-intro")
    assert message not in bob.get("/").text


def test_the_message_goes_away_once_the_keeper_connects(accounts):
    authq.generate_assistant_key(accounts["bob"])
    assert "You can now connect Claude" not in _client("bob").get("/").text
