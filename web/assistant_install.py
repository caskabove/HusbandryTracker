"""Install the Husbandry Assistant on this computer, on request (see CONTEXT.md: Connect Your AI
Assistant; ADR 0070).

The Account page's Install buttons put the skill and the MCP connection into the AI Assistant on
the computer running Husbandry Tracker. That's the only computer the connection can work on: the
MCP server reads this install's Registry. Nothing here runs unless the person clicks Install or
Remove, and it touches only what's Husbandry Tracker's own:
- Claude Code: the skill folder .claude\\skills\\husbandry-assistant\\ (replaced only if it's ours),
  and the "husbandry-tracker" server, registered with Claude Code's own `claude mcp` command.
- Claude Desktop: the "husbandry-tracker" entry in claude_desktop_config.json. Every other entry is
  kept, a backup is saved first, and a file that isn't valid JSON is left alone. Claude Desktop
  keeps uploaded skills in the person's Claude account, so its skill upload stays manual (and optional).

Each connection is matched to an account by the hash of the key in it, so the page can say whose
it is, and a key rotation can carry the new key to every connection that held the old one.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from datetime import date, datetime
from pathlib import Path

from assistant_keys import APP_ENV_VAR, APPS, CLAUDE_CODE, CLAUDE_DESKTOP, ENV_VAR, hash_key
from web import claude_desktop_app
from web.assistant_connect import SERVER_NAME, SKILL_DIR, SKILL_FOLDER_NAME, server_command

TARGETS = APPS
LABELS = {CLAUDE_CODE: "Claude Code", CLAUDE_DESKTOP: "Claude Desktop"}
CLI_TIMEOUT_SECONDS = 60
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class InstallError(Exception):
    """Something the person needs to fix or do by hand; the message says what."""


# ---- Where things are ------------------------------------------------------------------------------

def home() -> Path:
    return Path(os.environ.get("USERPROFILE") or Path.home())


def _local_app_data() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or home() / "AppData" / "Local")


def _app_data() -> Path:
    return Path(os.environ.get("APPDATA") or home() / "AppData" / "Roaming")


def claude_code_skill_dir() -> Path:
    return home() / ".claude" / "skills" / SKILL_FOLDER_NAME


def claude_code_state_file() -> Path:
    """Where Claude Code keeps user-scope MCP servers (read only, to show status)."""
    return home() / ".claude.json"


def claude_cli() -> str | None:
    found = shutil.which("claude")
    if found:
        return found
    for candidate in (home() / ".local" / "bin" / "claude.exe", _app_data() / "npm" / "claude.cmd"):
        if candidate.exists():
            return str(candidate)
    return None


def _store_package() -> Path | None:
    """The Microsoft Store build of Claude Desktop's package folder, where older versions keep their settings."""
    packages = _local_app_data() / "Packages"
    if packages.is_dir():
        for package in sorted(packages.glob("Claude_*")):
            if package.is_dir():
                return package
    return None


def _claude_data_folder(package: Path | None) -> Path | None:
    """Newer versions of Claude Desktop keep their settings in %LOCALAPPDATA%\\Claude-Data\\claude_<id>,
    named after the Store package. The installed package's own folder wins over any other."""
    root = _local_app_data() / "Claude-Data"
    if package is not None and (root / package.name.lower()).is_dir():
        return root / package.name.lower()
    if root.is_dir():
        for folder in sorted(root.glob("claude_*")):
            if folder.is_dir():
                return folder
    return None


def claude_desktop_config_file() -> Path | None:
    """claude_desktop_config.json for the Claude Desktop installed here, or None if there isn't one.
    A Claude-Data folder wins even if it has no config yet: once Claude Desktop has moved there it no
    longer reads the older locations, though their files can still be around. Otherwise an existing
    file wins, then the Store build's older location if that's what's installed."""
    classic = _app_data() / "Claude" / "claude_desktop_config.json"
    package = _store_package()
    data_folder = _claude_data_folder(package)
    if data_folder is not None:
        return data_folder / "claude_desktop_config.json"
    store = package / "LocalCache" / "Roaming" / "Claude" / "claude_desktop_config.json" if package else None
    for path in (store, classic):
        if path is not None and path.exists():
            return path
    if store is not None:
        return store
    if (_local_app_data() / "AnthropicClaude").is_dir() or classic.parent.is_dir():
        return classic
    return None


# ---- Status ----------------------------------------------------------------------------------------

def _shipped_skill_files() -> dict[str, bytes]:
    return {p.relative_to(SKILL_DIR).as_posix(): p.read_bytes() for p in sorted(SKILL_DIR.rglob("*"))
            if p.is_file() and "__pycache__" not in p.parts}


def skill_status() -> str:
    """Claude Code's copy of the skill: "current", "outdated" (an older Husbandry Tracker's),
    "missing", or "not ours" (a different skill using the folder name)."""
    folder = claude_code_skill_dir()
    if not (folder / "SKILL.md").exists():
        return "missing"
    if not _is_our_skill(folder):
        return "not ours"
    installed = {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    return "current" if installed == _shipped_skill_files() else "outdated"


def _is_our_skill(folder: Path) -> bool:
    try:
        head = (folder / "SKILL.md").read_text(encoding="utf-8")[:400]
    except OSError:
        return False
    return f"name: {SKILL_FOLDER_NAME}" in head


def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise InstallError(f"{path} isn't valid JSON, so Husbandry Tracker left it alone. Fix or remove it, "
                           "then try again.") from None


def _key_in(entry: dict | None) -> str | None:
    if not isinstance(entry, dict):
        return None
    env = entry.get("env")
    return env.get(ENV_VAR) if isinstance(env, dict) else None


def _connections() -> dict[str, dict]:
    """Each target's husbandry-tracker connection. A target that has none, isn't installed, or whose
    file can't be read, is left out."""
    found: dict[str, dict] = {}
    try:
        state = _read_json(claude_code_state_file())
    except InstallError:
        state = None
    if claude_cli() and state is not None:
        entry = (state.get("mcpServers") or {}).get(SERVER_NAME)
        if entry is not None:
            found[CLAUDE_CODE] = entry
    path = claude_desktop_config_file()
    if path is not None:
        try:
            config = _read_json(path) or {}
        except InstallError:
            config = {}
        entry = (config.get("mcpServers") or {}).get(SERVER_NAME)
        if entry is not None:
            found[CLAUDE_DESKTOP] = entry
    return found


def connection_key_hashes() -> dict[str, str | None]:
    """For each target with a connection, the hash of the Assistant Key it holds (None if none)."""
    keys = {target: _key_in(entry) for target, entry in _connections().items()}
    return {target: hash_key(key) if key else None for target, key in keys.items()}


def _is_labelled(entry) -> bool:
    env = entry.get("env") if isinstance(entry, dict) else None
    return isinstance(env, dict) and env.get(APP_ENV_VAR) in APPS


def _friendly_time(stamp: str) -> str:
    at, today = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S"), date.today()
    clock = at.strftime("%I:%M %p").lstrip("0")
    if at.date() == today:
        return f"today at {clock}"
    return f"yesterday at {clock}" if (today - at.date()).days == 1 else f"{at:%Y-%m-%d} at {clock}"


def status(account_names_by_hash: dict[str, str], own_hash: str | None,
           used_by_app: dict[str, str] | None = None) -> list[dict]:
    """What the Account page shows for each AI Assistant on this computer. "last_used" is set only
    once that AI Assistant has really used the key: installed isn't the same as working."""
    connections, hashes = _connections(), connection_key_hashes()
    rows = []
    for target in TARGETS:
        available = bool(claude_cli()) if target == CLAUDE_CODE else claude_desktop_config_file() is not None
        row = {"key": target, "label": LABELS[target], "available": available,
               "skill": skill_status() if target == CLAUDE_CODE else None, "connection": "missing", "owner": None,
               "tracked": _is_labelled(connections.get(target)), "last_used": None,
               "running": target == CLAUDE_DESKTOP and claude_desktop_app.is_running()}
        if target in hashes:
            key_hash = hashes[target]
            if key_hash and key_hash == own_hash:
                row["connection"] = "yours"
                if (used_by_app or {}).get(target):
                    row["last_used"] = _friendly_time(used_by_app[target])
            elif key_hash in account_names_by_hash:
                row["connection"], row["owner"] = "other", account_names_by_hash[key_hash]
            else:
                row["connection"] = "stale"  # an old or removed key: it no longer works
        rows.append(row)
    return rows


# ---- Install / remove ------------------------------------------------------------------------------

def install_skill() -> None:
    """Copy this install's skill into Claude Code's skills folder, replacing an older copy of ours."""
    folder = claude_code_skill_dir()
    if (folder / "SKILL.md").exists() and not _is_our_skill(folder):
        raise InstallError(f"{folder} holds a different skill, so Husbandry Tracker left it alone.")
    if folder.exists():
        shutil.rmtree(folder)
    shutil.copytree(SKILL_DIR, folder, ignore=shutil.ignore_patterns("__pycache__"))


def remove_skill() -> None:
    folder = claude_code_skill_dir()
    if folder.exists() and _is_our_skill(folder):
        shutil.rmtree(folder)


def _run_cli(*args: str) -> subprocess.CompletedProcess:
    cli = claude_cli()
    if cli is None:
        raise InstallError("Claude Code isn't installed on this computer (no `claude` command found).")
    try:
        return subprocess.run([cli, *args], capture_output=True, text=True, timeout=CLI_TIMEOUT_SECONDS,
                              creationflags=_NO_WINDOW, cwd=str(home()))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InstallError(f"Couldn't run Claude Code's `claude mcp` command ({exc}).") from None


def install_claude_code_connection(key: str) -> None:
    _run_cli("mcp", "remove", SERVER_NAME, "--scope", "user")  # fine if it wasn't there
    command = server_command()
    result = _run_cli("mcp", "add", SERVER_NAME, "--scope", "user", "-e", f"{ENV_VAR}={key}",
                      "-e", f"{APP_ENV_VAR}={CLAUDE_CODE}", "--", *command)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise InstallError("Claude Code didn't accept the connection"
                           + (f": {detail[-1]}" if detail else "."))


def remove_claude_code_connection() -> None:
    _run_cli("mcp", "remove", SERVER_NAME, "--scope", "user")


def _write_desktop_config(change) -> None:
    path = claude_desktop_config_file()
    if path is None:
        raise InstallError("Claude Desktop isn't installed on this computer.")
    config = _read_json(path)
    if config is None:
        config = {}
    elif not isinstance(config, dict):
        raise InstallError(f"{path} isn't a settings object, so Husbandry Tracker left it alone.")
    else:
        backup = path.with_name(f"{path.name}.{time.strftime('%Y%m%d-%H%M%S')}.bak")
        shutil.copy2(path, backup)
    servers = config.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    change(servers)
    if servers:
        config["mcpServers"] = servers
    else:
        config.pop("mcpServers", None)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(config, indent=2), encoding="utf-8")
    os.replace(temp, path)


def install_claude_desktop_connection(key: str) -> None:
    command = server_command()

    def add(servers: dict) -> None:
        servers[SERVER_NAME] = {"command": command[0], "args": command[1:],
                                "env": {ENV_VAR: key, APP_ENV_VAR: CLAUDE_DESKTOP}}
    _write_desktop_config(add)


def remove_claude_desktop_connection() -> None:
    _write_desktop_config(lambda servers: servers.pop(SERVER_NAME, None))


def restart_claude_desktop() -> None:
    """Close Claude Desktop and open it again, so it picks up the connection. It writes its own
    settings to the same file while it runs, so if our entry got lost, it's put back in between."""
    entry = _connections().get(CLAUDE_DESKTOP)
    try:
        exe = claude_desktop_app.close()
        if exe is None:
            raise InstallError("Claude Desktop isn't open. Open it, and it will pick up the connection.")
        try:
            if entry is not None and _connections().get(CLAUDE_DESKTOP) != entry:
                _write_desktop_config(lambda servers: servers.update({SERVER_NAME: entry}))
        finally:
            claude_desktop_app.open_again(exe)
    except claude_desktop_app.RestartError as exc:
        raise InstallError(str(exc)) from None


def install(target: str, key: str) -> None:
    """Install `target` with `key`: for Claude Code, the skill and the connection."""
    if target == CLAUDE_CODE:
        install_skill()
        install_claude_code_connection(key)
    elif target == CLAUDE_DESKTOP:
        install_claude_desktop_connection(key)
    else:
        raise InstallError("Unknown AI Assistant.")


def holding(key_hash: str | None, hashes: dict[str, str | None] | None = None) -> list[str]:
    """The targets here whose connection holds the key with this hash."""
    hashes = connection_key_hashes() if hashes is None else hashes
    return [t for t, h in hashes.items() if key_hash and h == key_hash]


def refresh(targets: list[str], key: str) -> tuple[list[str], list[str]]:
    """Carry a new key to connections that held the one it replaced, so a new key doesn't cut them
    off. Returns (updated labels, labels that failed and need installing again)."""
    updated, failed = [], []
    for target in targets:
        try:
            (install_claude_code_connection if target == CLAUDE_CODE else install_claude_desktop_connection)(key)
            updated.append(LABELS[target])
        except (InstallError, OSError):
            failed.append(LABELS[target])
    return updated, failed


def remove_for(own_hash: str | None) -> list[str]:
    """Take out every connection here that holds this account's key (and Claude Code's skill with
    it). Another account's connection is left alone. Returns what was removed."""
    removed = []
    for target in holding(own_hash):
        if target == CLAUDE_CODE:
            remove_claude_code_connection()
            remove_skill()
        else:
            remove_claude_desktop_connection()
        removed.append(LABELS[target])
    return removed
