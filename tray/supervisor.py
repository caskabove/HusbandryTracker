"""Supervisor — see CONTEXT.md: Supervisor; ADR 0015. A tray-icon process supervisor that starts,
stops, restarts, and watches the four processes that make up a running Husbandry Tracker: Website
(uvicorn), Ingest, and the Govee/Tuya Plugins. Replaces start.bat as the normal way to run this day
to day.

Runs windowless — launch it with pythonw.exe (see tray/install.py), never python.exe, or you'll get
exactly the console window this exists to avoid. It launches its four children with a hidden
console of their own (CREATE_NO_WINDOW) and their stdout/stderr redirected to data/logs/<name>.log,
since a hidden window can't be watched directly the way start.bat's visible ones could.

Not a Plugin, not part of the Inbox/Registry/Outbox contract (see ADR 0013/0014), and almost never
opens the database itself (see CONTEXT.md: Backup; ADR 0019) — a manual "Back Up Now" click just
touches a request file for Ingest to notice, the same filesystem-contract shape Command/Outbox
already use. Two exceptions: Restore swaps the live database file for a backup, which fundamentally
needs every process that could have it open to be stopped first, which only the Supervisor can do,
so it lives here as a plain file copy performed while everything it's supervising sits stopped.
"Reset admin password" (see CONTEXT.md: User Account, Role; ADR 0058; RHA-99) is the second — a
single bounded UPDATE + DELETE no different in kind from what web/ingest already do to this same
database constantly, so it imports db.db directly rather than inventing a request-file round-trip
just to avoid that import; nothing needs to be stopped first. Schema migrations (RHA-101; ADR 0059)
are the third: they run here, before any child starts (and again after a Restore, since an older
backup may need upgrading), for the same reason Restore lives here: nothing else has the database
open yet. If they fail, the database has been restored from its pre-migration backup and the
Supervisor refuses to start anything.
"""
from __future__ import annotations

import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime
from pathlib import Path

import pystray
from PIL import Image, ImageDraw

# Run by path (e.g. "pythonw.exe tray\supervisor.py", which is how the Desktop/Startup shortcuts
# invoke it — see install.py and enable_autostart() below), Python puts this file's own directory
# on sys.path rather than the repo root, so the top-level app_paths module wouldn't otherwise be
# importable. Add the repo root explicitly so this works the same run as a script or as -m tray.supervisor.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app_paths import APP_ROOT

REPO_ROOT = APP_ROOT
VENV_PYTHON = REPO_ROOT / ".venv" / "Scripts" / "python.exe"
VENV_PYTHONW = REPO_ROOT / ".venv" / "Scripts" / "pythonw.exe"
LOG_DIR = REPO_ROOT / "data" / "logs"
DASHBOARD_URL = "http://localhost:22255"
DASHBOARD_OPEN_DELAY_SECONDS = 3  # give uvicorn a moment to come up first, same as start.bat did

# Mirrors ingest.py's own DB_PATH/BACKUP_DIR/BACKUP_REQUEST_PATH/IMAGES_DIR constants rather than
# importing them — see the module docstring above on why this process still never imports db.db.
DB_PATH = REPO_ROOT / "data" / "husbandrytracker.db"
BACKUP_DIR = REPO_ROOT / "data" / "backups"
BACKUP_REQUEST_PATH = REPO_ROOT / "data" / "backup_requested"
BACKUP_MENU_LIMIT = 20  # most recent backups shown in the Restore submenu
# Animal Photo / Enclosure Photo (see CONTEXT.md: Animal Photo, Enclosure Photo) — ingest.py backs
# this folder up as "<db backup stem>-images" alongside each .db snapshot; see _restore_backup().
IMAGES_DIR = REPO_ROOT / "data" / "images"

MAX_LOG_BYTES = 5 * 1024 * 1024  # a log past this size is rotated the next time its process (re)starts
CRASH_BACKOFF_SECONDS = [2, 5, 15, 30, 60]  # capped, growing delay between auto-restarts of a crasher
MAX_CONSECUTIVE_FAILURES = 5  # stop auto-restarting and go to FAILED after this many quick deaths
MIN_HEALTHY_SECONDS = 60  # staying up this long resets a component's failure count back to 0

# True when running as a PyInstaller-frozen build (ADR 0018) rather than from a source checkout's
# venv — set by PyInstaller's bootloader, never by us.
IS_FROZEN = getattr(sys, "frozen", False)

# One entry per child process. "args" is what follows VENV_PYTHON on the command line when running
# from source; "frozen_exe" is that same child's sibling .exe name in the onedir build (see
# packaging/husbandrytracker.spec) when running frozen.
COMPONENTS = {
    "website": {
        "label": "Website",
        "args": ["-u", "-m", "uvicorn", "web.main:app", "--host", "127.0.0.1", "--port", "22255"],
        "frozen_exe": "HusbandryTrackerWeb.exe",
    },
    "ingest": {
        "label": "Ingest",
        "args": ["-u", "ingest/ingest.py"],
        "frozen_exe": "HusbandryTrackerIngest.exe",
    },
    "govee": {
        "label": "Sensor Plugin (Govee)",
        "args": ["-u", "plugins/govee_ble/plugin.py"],
        "frozen_exe": "HusbandryTrackerGovee.exe",
    },
    "tuya": {
        "label": "Plug Plugin (Tuya)",
        "args": ["-u", "plugins/tuya_lan/plugin.py"],
        "frozen_exe": "HusbandryTrackerTuya.exe",
    },
    "kasa": {
        "label": "Plug Plugin (Kasa/Tapo)",
        "args": ["-u", "plugins/kasa_lan/plugin.py"],
        "frozen_exe": "HusbandryTrackerKasa.exe",
    },
}


def _child_command(spec: dict) -> list[str]:
    if IS_FROZEN:
        return [str(REPO_ROOT / spec["frozen_exe"])]
    return [str(VENV_PYTHON), *spec["args"]]

STATUS_COLORS = {
    "running": (46, 160, 67, 255),
    "starting": (46, 160, 67, 255),
    "restarting": (219, 171, 9, 255),
    "failed": (209, 36, 47, 255),
    "stopped": (110, 118, 129, 255),
}


def _open_log(name: str):
    """Open data/logs/<name>.log for append, rotating the previous one out of the way first if
    it's grown past MAX_LOG_BYTES. Rotation only happens here — at process (re)start — not
    continuously; see ADR 0015's Consequences for why that's an accepted tradeoff."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    path = LOG_DIR / f"{name}.log"
    if path.exists() and path.stat().st_size > MAX_LOG_BYTES:
        backup = LOG_DIR / f"{name}.log.1"
        try:
            if backup.exists():
                backup.unlink()
            path.rename(backup)
        except OSError:
            pass  # best-effort — a locked file just keeps growing until a rotation actually succeeds
    return open(path, "a", encoding="utf-8", errors="replace")


class Component:
    """One supervised child process. `_run` owns the whole start/wait/restart loop and is the only
    method that touches `self.process` from a background thread; everything else just reads state
    or requests a stop."""

    def __init__(self, key: str, spec: dict):
        self.key = key
        self.spec = spec
        self.process: subprocess.Popen | None = None
        self.state = "stopped"
        self.failure_count = 0
        self._stop_requested = False
        self._lock = threading.Lock()

    def start(self) -> None:
        with self._lock:
            if self.state in ("starting", "running", "restarting"):
                return
            self.failure_count = 0
            self._stop_requested = False
            self.state = "starting"
        threading.Thread(target=self._run, daemon=True).start()

    def stop(self) -> None:
        with self._lock:
            self._stop_requested = True
            proc = self.process
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()

    def restart(self) -> None:
        self.stop()
        self.start()

    def _run(self) -> None:
        while True:
            log_fh = _open_log(self.key)
            proc = subprocess.Popen(
                _child_command(self.spec),
                cwd=str(REPO_ROOT),
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            with self._lock:
                self.process = proc
                self.state = "running"
            started_at = time.monotonic()

            proc.wait()

            try:
                log_fh.close()
            except OSError:
                pass
            uptime = time.monotonic() - started_at

            with self._lock:
                stop_requested = self._stop_requested
                self.process = None
            if stop_requested:
                with self._lock:
                    self.state = "stopped"
                return

            # Crashed on its own — decide whether to auto-restart it.
            if uptime >= MIN_HEALTHY_SECONDS:
                self.failure_count = 0
            self.failure_count += 1
            if self.failure_count > MAX_CONSECUTIVE_FAILURES:
                with self._lock:
                    self.state = "failed"
                return

            with self._lock:
                self.state = "restarting"
            delay = CRASH_BACKOFF_SECONDS[min(self.failure_count - 1, len(CRASH_BACKOFF_SECONDS) - 1)]
            time.sleep(delay)
            with self._lock:
                if self._stop_requested:
                    self.state = "stopped"
                    return
            # loop around and start it again


components: dict[str, Component] = {key: Component(key, spec) for key, spec in COMPONENTS.items()}


def start_all() -> None:
    for comp in components.values():
        comp.start()


def stop_all() -> None:
    threads = [threading.Thread(target=comp.stop) for comp in components.values()]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)


def _run_powershell(script: str, capture: bool = False) -> str:
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        check=True, capture_output=capture, text=capture,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    return result.stdout.strip() if capture else ""


_startup_dir_cache: Path | None = None


def _startup_dir() -> Path:
    """The per-user Startup folder, resolved via .NET's Environment.GetFolderPath (the same
    official API Explorer itself uses) rather than assumed as %APPDATA%\\...\\Startup — a known
    folder can be redirected (OneDrive's "Known Folder Move" does this to Desktop on this same
    machine; see tray/install.py). Cached after the first call since this is checked on every tray
    menu refresh (~every 2s) and a redirected folder doesn't move again mid-session."""
    global _startup_dir_cache
    if _startup_dir_cache is None:
        _startup_dir_cache = Path(_run_powershell("[Environment]::GetFolderPath('Startup')", capture=True))
    return _startup_dir_cache


def _startup_shortcut_path() -> Path:
    return _startup_dir() / "HusbandryTracker.lnk"


def is_autostart_enabled() -> bool:
    return _startup_shortcut_path().exists()


def _supervisor_target_and_args() -> tuple[str, str]:
    """What the Startup-folder (and, when frozen, Desktop/Start Menu) shortcut should launch:
    the frozen Supervisor .exe itself with no arguments, or pythonw.exe + this script when running
    from a source checkout's venv."""
    if IS_FROZEN:
        return str(Path(sys.executable).resolve()), ""
    return str(VENV_PYTHONW), f'"{Path(__file__).resolve()}"'


def enable_autostart() -> None:
    """Drop a Startup-folder shortcut pointing at this same Supervisor invocation — the same
    mechanism Windows shortcuts always use, just written by PowerShell's WScript.Shell COM object
    instead of a bundled dependency (avoids adding pywin32 just for this)."""
    shortcut = _startup_shortcut_path()
    target, args = _supervisor_target_and_args()
    script = f'''
$ws = New-Object -ComObject WScript.Shell
$s = $ws.CreateShortcut("{shortcut}")
$s.TargetPath = "{target}"
$s.Arguments = '{args}'
$s.WorkingDirectory = "{REPO_ROOT}"
$s.Description = "Husbandry Tracker Supervisor"
$s.Save()
'''
    _run_powershell(script)


def disable_autostart() -> None:
    path = _startup_shortcut_path()
    if path.exists():
        path.unlink()


def make_icon_image(color: tuple[int, int, int, int]) -> Image.Image:
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((4, 4, 60, 60), fill=color, outline=(30, 30, 30, 255), width=3)
    draw.text((24, 16), "H", fill="white")
    return img


def _overall_color() -> tuple[int, int, int, int]:
    states = {comp.state for comp in components.values()}
    if "failed" in states:
        return STATUS_COLORS["failed"]
    if "restarting" in states:
        return STATUS_COLORS["restarting"]
    if "starting" in states:
        return STATUS_COLORS["starting"]
    if states == {"stopped"}:
        return STATUS_COLORS["stopped"]
    if states == {"running"}:
        return STATUS_COLORS["running"]
    return STATUS_COLORS["starting"]  # mixed running/stopped — treat as "in flux", not alarming


def _open_dashboard(icon=None, item=None) -> None:
    webbrowser.open(DASHBOARD_URL)


def _open_logs(icon=None, item=None) -> None:
    os.startfile(LOG_DIR)  # noqa: S606 — trusted, fixed, local path; not user input


def _open_backups_folder(icon=None, item=None) -> None:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    os.startfile(BACKUP_DIR)  # noqa: S606 — trusted, fixed, local path; not user input


def _toggle_autostart(icon, item) -> None:
    if is_autostart_enabled():
        disable_autostart()
    else:
        enable_autostart()


def _quit(icon, item) -> None:
    stop_all()
    icon.stop()


def _backup_now(icon=None, item=None) -> None:
    """Touches BACKUP_REQUEST_PATH — see the module docstring and ingest.py's _run_backup_check()
    for why this doesn't back up the database directly. Lands within one Ingest scan interval
    (default 5s), not instantly."""
    BACKUP_REQUEST_PATH.parent.mkdir(parents=True, exist_ok=True)
    BACKUP_REQUEST_PATH.touch()


def _list_backups() -> list[Path]:
    if not BACKUP_DIR.is_dir():
        return []
    return sorted(BACKUP_DIR.glob("husbandrytracker-*.db"), key=lambda p: p.stat().st_mtime, reverse=True)


_BACKUP_REASON_LABELS = {
    "auto": "automatic",
    "manual": "manual",
    "prerestore": "safety copy before a restore",
    "premigration": "safety copy before an upgrade",
}


def _backup_label(path: Path) -> str:
    parts = path.stem.split("-")  # ["husbandrytracker", "YYYYMMDD", "HHMMSS", reason]
    try:
        when = datetime.strptime(parts[1] + parts[2], "%Y%m%d%H%M%S")
    except (IndexError, ValueError):
        return path.name
    reason = _BACKUP_REASON_LABELS.get(parts[3], parts[3]) if len(parts) > 3 else ""
    return f"{when:%Y-%m-%d %H:%M} ({reason})" if reason else f"{when:%Y-%m-%d %H:%M}"


def _confirm(message: str, title: str) -> bool:
    """A native Windows Yes/No dialog via .NET's MessageBox — same "shell out to PowerShell for a
    bit of native Windows UI" pattern _run_powershell()'s other callers already use (shortcut
    creation, Startup-folder resolution), rather than adding a GUI toolkit dependency just for this
    one confirmation."""
    script = f'''
Add-Type -AssemblyName System.Windows.Forms
$result = [System.Windows.Forms.MessageBox]::Show("{message}", "{title}", [System.Windows.Forms.MessageBoxButtons]::YesNo, [System.Windows.Forms.MessageBoxIcon]::Warning)
Write-Output $result
'''
    return _run_powershell(script, capture=True) == "Yes"


def _restore_backup(path: Path) -> None:
    """Stops every supervised process, safety-backs-up the current database, then swaps in the
    chosen backup — see the module docstring on why this, uniquely, lives in the Supervisor rather
    than being a request file for Ingest to notice: nothing may hold the database open while the
    file underneath it gets replaced, and only the Supervisor can guarantee that."""
    if not _confirm(
        f"Restore the database from {_backup_label(path)}?\n\n"
        "This stops Husbandry Tracker, replaces the current database with this backup, and restarts it. "
        "Your current data is saved as a new backup first, so this can be undone.",
        "Restore Husbandry Tracker Backup",
    ):
        return
    stop_all()
    try:
        safety_stem = f"husbandrytracker-{datetime.now().strftime('%Y%m%d-%H%M%S')}-prerestore"
        if DB_PATH.exists():
            BACKUP_DIR.mkdir(parents=True, exist_ok=True)
            shutil.copy2(DB_PATH, BACKUP_DIR / f"{safety_stem}.db")
        shutil.copy2(path, DB_PATH)
        # Photos (see CONTEXT.md: Animal Photo, Enclosure Photo) aren't inside husbandrytracker.db —
        # restore them from this backup's own "<stem>-images" folder, same safety-copy-first
        # pattern as the database above, so this step can itself be undone the same way.
        images_backup = path.with_name(f"{path.stem}-images")
        if images_backup.is_dir():
            if IMAGES_DIR.is_dir():
                shutil.copytree(IMAGES_DIR, BACKUP_DIR / f"{safety_stem}-images")
                shutil.rmtree(IMAGES_DIR)
            shutil.copytree(images_backup, IMAGES_DIR)
    finally:
        # A backup from an older version needs upgrading before anything opens it.
        if _apply_pending_migrations():
            start_all()


def _make_restore(path: Path):
    def action(icon, item) -> None:
        threading.Thread(target=_restore_backup, args=(path,), daemon=True).start()

    return action


_SQLITE_HEADER = b"SQLite format 3\x00"


def _show_message(message: str, title: str, icon: str = "Error") -> None:
    """An OK-only dialog — "Error" by default (its original/only use before "Reset admin
    password" below needed an "Information" variant to reveal a freshly-generated password without
    looking like something went wrong). The message can contain a user's file name, so it's
    escaped for a PowerShell double-quoted string (backtick, double quote, dollar sign) before
    being embedded."""

    def ps_escape(text: str) -> str:
        return text.replace("`", "``").replace('"', '`"').replace("$", "`$")

    script = f'''
Add-Type -AssemblyName System.Windows.Forms
[System.Windows.Forms.MessageBox]::Show("{ps_escape(message)}", "{title}", [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::{icon}) | Out-Null
'''
    _run_powershell(script)


def _pick_backup_file() -> Path | None:
    """A native Windows file-open dialog, via the same PowerShell/.NET route _confirm() uses.
    Returns None if the user cancels."""
    script = '''
Add-Type -AssemblyName System.Windows.Forms
$dialog = New-Object System.Windows.Forms.OpenFileDialog
$dialog.Title = "Choose a Husbandry Tracker backup to restore"
$dialog.Filter = "Husbandry Tracker backup (*.db)|*.db|All files (*.*)|*.*"
if ($dialog.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $dialog.FileName }
'''
    chosen = _run_powershell(script, capture=True)
    return Path(chosen) if chosen else None


def _restore_from_file() -> None:
    """Lets someone restore a backup kept anywhere (USB stick, older install) without first copying
    it into BACKUP_DIR. Checks the SQLite file header before offering the restore, so a wrong file
    is rejected here rather than copied over the live database."""
    chosen = _pick_backup_file()
    if chosen is None:
        return
    try:
        with chosen.open("rb") as f:
            is_sqlite = f.read(len(_SQLITE_HEADER)) == _SQLITE_HEADER
    except OSError as exc:
        _show_message(f"Couldn't read {chosen.name}:\n\n{exc}", "Restore Husbandry Tracker Backup")
        return
    if not is_sqlite:
        _show_message(
            f"{chosen.name} isn't a Husbandry Tracker database backup, so it wasn't restored.",
            "Restore Husbandry Tracker Backup",
        )
        return
    _restore_backup(chosen)


def _restore_from_file_action(icon, item) -> None:
    threading.Thread(target=_restore_from_file, daemon=True).start()


def _list_active_admins() -> list[tuple[int, str]]:
    from db.db import get_connection  # see module docstring — a bounded, narrowly-scoped exception
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id, username FROM user WHERE role = 'admin' AND is_active = 1 ORDER BY username COLLATE NOCASE"
        ).fetchall()
    return [(row["id"], row["username"]) for row in rows]


def _pick_admin_username(admins: list[tuple[int, str]]) -> int | None:
    """pystray/PowerShell has no built-in list-picker, so this is a plain text-entry dialog listing
    the active admin usernames to type one of — "anyone at the PC is trusted" (RHA-99), same as
    every other tray action here."""
    names = ", ".join(name for _id, name in admins)
    script = f'''
Add-Type -AssemblyName Microsoft.VisualBasic
$result = [Microsoft.VisualBasic.Interaction]::InputBox("Active admin accounts: {names}`n`nType the username to reset:", "Reset Husbandry Tracker Admin Password", "")
Write-Output $result
'''
    typed = _run_powershell(script, capture=True)
    if not typed:
        return None
    for user_id, name in admins:
        if name.lower() == typed.strip().lower():
            return user_id
    _show_message(f'No active admin named "{typed}".', "Reset Husbandry Tracker Admin Password")
    return None


def _reset_admin_password() -> None:
    from argon2 import PasswordHasher
    from db.db import get_connection  # see module docstring

    admins = _list_active_admins()
    if not admins:
        _show_message(
            "No active admin account exists yet — use the app's own first-run setup screen instead.",
            "Reset Husbandry Tracker Admin Password",
        )
        return
    user_id = _pick_admin_username(admins)
    if user_id is None:
        return
    new_password = secrets.token_urlsafe(9)  # ~12 URL-safe characters
    with get_connection() as conn:
        conn.execute("UPDATE user SET password_hash = ? WHERE id = ?", (PasswordHasher().hash(new_password), user_id))
        # "Sign out everywhere" (RHA-99) — same as an admin resetting someone else's password from
        # the Users card (web/auth_queries.py's reset_user_password()).
        conn.execute("DELETE FROM session WHERE user_id = ?", (user_id,))
        conn.execute(
            "INSERT INTO audit_log (action, detail) VALUES ('password_reset_tray', ?)",
            (f"user {user_id} via tray",),
        )
    _show_message(
        f"New password: {new_password}\n\n"
        "This is shown once, so write it down now. Every existing session for this account has "
        "been signed out.",
        "Reset Husbandry Tracker Admin Password", icon="Information",
    )


def _reset_admin_password_action(icon, item) -> None:
    threading.Thread(target=_reset_admin_password, daemon=True).start()


def _restore_menu_items():
    """A callable, not a fixed item list — pystray re-evaluates this every time the submenu opens
    (see pystray.Menu's docs), so it always reflects whatever's currently in BACKUP_DIR."""
    backups = _list_backups()[:BACKUP_MENU_LIMIT]
    if backups:
        for path in backups:
            yield pystray.MenuItem(_backup_label(path), _make_restore(path))
    else:
        yield pystray.MenuItem("(no backups yet)", lambda icon, item: None, enabled=False)
    yield pystray.Menu.SEPARATOR
    yield pystray.MenuItem("Restore from File...", _restore_from_file_action)


def _component_text(key: str):
    def text(item):
        comp = components[key]
        return f"{comp.spec['label']} — {comp.state}"

    return text


def _make_start(key: str):
    return lambda icon, item: components[key].start()


def _make_stop(key: str):
    return lambda icon, item: components[key].stop()


def _make_restart(key: str):
    return lambda icon, item: components[key].restart()


def _can_start(key: str):
    return lambda item: components[key].state in ("stopped", "failed")


def _can_stop_or_restart(key: str):
    return lambda item: components[key].state in ("running", "starting", "restarting")


def build_menu() -> pystray.Menu:
    component_items = [
        pystray.MenuItem(
            _component_text(key),
            pystray.Menu(
                pystray.MenuItem("Start", _make_start(key), enabled=_can_start(key)),
                pystray.MenuItem("Stop", _make_stop(key), enabled=_can_stop_or_restart(key)),
                pystray.MenuItem("Restart", _make_restart(key), enabled=_can_stop_or_restart(key)),
            ),
        )
        for key in COMPONENTS
    ]
    return pystray.Menu(
        pystray.MenuItem("Open Dashboard", _open_dashboard, default=True),
        pystray.Menu.SEPARATOR,
        *component_items,
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Start All", lambda icon, item: start_all()),
        pystray.MenuItem("Stop All", lambda icon, item: stop_all()),
        pystray.MenuItem("View Logs", _open_logs),
        pystray.MenuItem("Open Backups Folder", _open_backups_folder),
        pystray.MenuItem("Start with Windows", _toggle_autostart, checked=lambda item: is_autostart_enabled()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Back Up Now", _backup_now),
        pystray.MenuItem("Restore from Backup", pystray.Menu(_restore_menu_items)),
        pystray.MenuItem("Reset Admin Password", _reset_admin_password_action),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit", _quit),
    )


def _ui_refresh_loop(icon: pystray.Icon) -> None:
    last_color = None
    while True:
        color = _overall_color()
        if color != last_color:
            icon.icon = make_icon_image(color)
            last_color = color
        icon.update_menu()
        time.sleep(2)


def _delayed_open_dashboard() -> None:
    time.sleep(DASHBOARD_OPEN_DELAY_SECONDS)
    _open_dashboard()


def _apply_pending_migrations() -> bool:
    """Brings the database up to date (db/migrate.py; RHA-101, ADR 0059) while nothing else has
    it open. Returns False, after telling the user why, if it couldn't; the caller must then not
    start anything."""
    try:
        from db.migrate import run_migrations

        run_migrations()
        return True
    except Exception as exc:  # MigrationError or anything unexpected: either way, don't start
        _show_message(
            "Husbandry Tracker couldn't upgrade its database, so it hasn't been started.\n\n"
            f"{exc}",
            "Husbandry Tracker",
        )
        return False


def _migrate_retired_plugins() -> None:
    """Swaps any retired Plugin left Active by an older build for its successor (retired_plugins.py;
    RHA-140), before Ingest or the web app read the Active Plugin list, and tells the user once.
    A failure here never blocks startup: the worst case is a retired Plugin still listed, which
    nothing can load anyway."""
    try:
        from retired_plugins import migrate_retired_plugins

        notices = migrate_retired_plugins()
    except Exception as exc:
        print(f"[supervisor] couldn't migrate retired Plugins: {exc}")
        return
    if notices:
        # On its own thread: the dialog waits for OK, and startup shouldn't wait with it.
        threading.Thread(target=_show_message, args=("\n\n".join(notices), "Husbandry Tracker", "Information"),
                         daemon=True).start()


def main() -> None:
    if not IS_FROZEN and not VENV_PYTHON.exists():
        raise SystemExit(
            "Virtual environment not found (.venv). Run the one-time setup steps in "
            "docs\\USER_GUIDE.md first, then try again."
        )

    if not _apply_pending_migrations():
        raise SystemExit(1)
    _migrate_retired_plugins()

    start_all()
    threading.Thread(target=_delayed_open_dashboard, daemon=True).start()

    icon = pystray.Icon("husbandrytracker", make_icon_image(STATUS_COLORS["starting"]), "Husbandry Tracker", menu=build_menu())
    threading.Thread(target=_ui_refresh_loop, args=(icon,), daemon=True).start()
    icon.run()


if __name__ == "__main__":
    main()
