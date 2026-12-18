# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for Husbandry Tracker (see ADR 0018) — freezes all five entry points that
tray/supervisor.py manages (Supervisor itself, Website, Ingest, the Govee plugin, the Tuya plugin)
into one shared onedir build: five .exe's in a single output folder, sharing one lib directory,
rather than five independent bundles. MERGE() is what makes that sharing possible — see PyInstaller's
"Multi-Package Bundles" docs — without it, each Analysis below would produce its own fully
duplicated copy of Python + every dependency (fastapi, bleak, tinytuya, ...).

Build with (from the repo root, using a venv that has `pip install -r requirements.txt pyinstaller`):
    pyinstaller packaging/husbandrytracker.spec --distpath dist --workpath build --noconfirm

Output lands in dist/HusbandryTracker/ — that whole folder is what packaging/husbandrytracker.iss
wraps into the Windows installer. tray/supervisor.py's COMPONENTS dict expects these exact five
.exe names (HusbandryTrackerSupervisor.exe launches the other four as siblings in the same folder).
"""
import sys
from pathlib import Path

from PyInstaller.building.api import COLLECT, EXE, MERGE, PYZ
from PyInstaller.building.build_main import Analysis
from PyInstaller.utils.hooks import collect_all, collect_submodules, copy_metadata

REPO_ROOT = Path(SPECPATH).resolve().parent

# collect_submodules("plugins.*") below imports the `plugins` package while this spec runs — before
# Analysis applies PATHEX — so the repo root has to be importable here too. Without this, it silently
# returns [] wherever the repo root isn't already on sys.path (the GitHub Actions runner), and the
# installed build ships without any plugins.<name>.init, so Admin's "Activate" fails with "has no init.py".
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# Non-Python assets every entry point may need at runtime, resolved via app_paths.APP_ROOT (the
# folder holding the running .exe — see app_paths.py). Attached only to the "website" Analysis;
# COLLECT below places everything into one shared output folder regardless of which Analysis
# contributed it, so there's no need to repeat this list five times.
DATAS = [
    (str(REPO_ROOT / "web" / "templates"), "web/templates"),
    (str(REPO_ROOT / "web" / "static"), "web/static"),
    (str(REPO_ROOT / "docs" / "USER_GUIDE.md"), "docs"),
    (str(REPO_ROOT / "db" / "schema.sql"), "db"),
    (str(REPO_ROOT / "schemas" / "plugin_event.schema.json"), "schemas"),
    (str(REPO_ROOT / "schemas" / "plug_command.schema.json"), "schemas"),
    # web/plugin_catalog.py validates every manifest against this (the Plugin Standard, ADR 0061);
    # without it the installed build can't list Plugins at all.
    (str(REPO_ROOT / "schemas" / "plugin_manifest.schema.json"), "schemas"),
    # web/plugin_catalog.py's list_plugins() scans plugins/<name>/manifest.json straight off disk
    # (Path.iterdir() + .exists()), not via Python import — PyInstaller's Analysis never collects
    # non-code files like these, or a Skill's bundled skill/ just because something imports
    # a sibling .py in that same folder, so they need to be listed here explicitly or the installed
    # build's Admin "Plugins" card finds nothing.
    (str(REPO_ROOT / "plugins" / "govee_ble" / "manifest.json"), "plugins/govee_ble"),
    (str(REPO_ROOT / "plugins" / "tuya_lan" / "manifest.json"), "plugins/tuya_lan"),
    (str(REPO_ROOT / "plugins" / "kasa_lan" / "manifest.json"), "plugins/kasa_lan"),
    (str(REPO_ROOT / "plugins" / "husbandry_assistant" / "manifest.json"), "plugins/husbandry_assistant"),
    (str(REPO_ROOT / "plugins" / "husbandry_assistant" / "skill"), "plugins/husbandry_assistant/skill"),
]

# The release version (see version.py) — written from the git tag by .github/workflows/release.yml
# right before freezing. A local build without it still works; the About page then reports a
# development build.
if (REPO_ROOT / "VERSION").exists():
    DATAS.append((str(REPO_ROOT / "VERSION"), "."))

# uvicorn and bleak both pick implementations dynamically at runtime (uvicorn's protocol/loop
# backends by string name; bleak's Windows backend via the `winrt` WinRT-projection namespace
# package spread across several winrt-Windows.* distributions), which PyInstaller's static import
# analysis can't see. pystray similarly selects its backend (`pystray._win32` on Windows) at import
# time based on platform. collect_all/collect_submodules pull in everything under each so a
# hidden-import gets bundled even though nothing directly `import`s it by name.
HIDDEN_IMPORTS = (
    collect_submodules("uvicorn")
    + collect_submodules("winrt")
    + ["pystray._win32"]
    # web/plugin_catalog.py's activate_plugin()/deactivate_plugin() load each Plugin's init.py via
    # importlib.import_module(f"plugins.{name}.init") — a name built from a runtime string, which
    # PyInstaller's static import analysis can't follow. govee_ble/tuya_lan's init.py would at
    # least get swept in as a sibling of plugin.py (their actual Analysis entry point) by the
    # collect_submodules call below, but a Skill (husbandry_assistant) has no plugin.py/entry point at
    # all, so its init needs to be named explicitly or it's missing from the frozen build entirely.
    + collect_submodules("plugins.govee_ble")
    + collect_submodules("plugins.tuya_lan")
    + collect_submodules("plugins.kasa_lan")
    # python-kasa picks protocol/transport classes per device family at runtime.
    + collect_submodules("kasa")
    # Its init, so Admin can list and activate it. Its MCP server is its own exe below
    # (HusbandryTrackerAssistant), started by the user's AI Assistant, not by this app.
    + ["plugins.husbandry_assistant.init"]
    # Named explicitly as well, so they're resolved through Analysis's own PATHEX even if
    # collect_submodules above ever comes back empty again.
    + ["plugins.govee_ble.init", "plugins.tuya_lan.init", "plugins.kasa_lan.init"]
    # discover.py is also loaded by name (web/plugin_catalog.py's run_discovery), for the Scan button.
    + ["plugins.govee_ble.discover", "plugins.tuya_lan.discover", "plugins.kasa_lan.discover"]
    # Schema migrations (RHA-101; ADR 0059): every exe that opens the database runs them at startup
    # (the Supervisor first, then init_db() everywhere else). db/migrations/__init__.py imports each
    # module statically, and these entries are a safety net so a missing one can't silently ship
    # an installer that can't upgrade.
    + ["db.migrate"]
    + collect_submodules("db.migrations")
)

_REQUIRED_PLUGIN_MODULES = {
    "plugins.govee_ble.init", "plugins.tuya_lan.init", "plugins.kasa_lan.init",
    "plugins.husbandry_assistant.init",
    "plugins.govee_ble.discover", "plugins.tuya_lan.discover", "plugins.kasa_lan.discover",
}
UVICORN_DATAS, UVICORN_BINARIES, _ = collect_all("uvicorn")
WINRT_DATAS, WINRT_BINARIES, _ = collect_all("winrt")
DATAS += UVICORN_DATAS + WINRT_DATAS
EXTRA_BINARIES = UVICORN_BINARIES + WINRT_BINARIES

PATHEX = [str(REPO_ROOT)]

COMMON_EXCLUDES = ["tkinter", "pytest", "test", "tests"]


def _analysis(script: str, extra_datas=None) -> Analysis:
    return Analysis(
        [str(REPO_ROOT / script)],
        pathex=PATHEX,
        binaries=EXTRA_BINARIES,
        datas=(extra_datas or []),
        hiddenimports=HIDDEN_IMPORTS,
        excludes=COMMON_EXCLUDES,
        noarchive=False,
    )


a_supervisor = _analysis("tray/supervisor.py")
a_web = _analysis("packaging/entrypoints/run_web.py", DATAS)
# Fail the build rather than ship an installer whose Admin "Activate" can't load a Plugin's init.py.
_missing = _REQUIRED_PLUGIN_MODULES - {entry[0] for entry in a_web.pure}
if _missing:
    raise SystemExit(f"Website bundle is missing Plugin modules: {sorted(_missing)}")
a_ingest = _analysis("ingest/ingest.py")
a_govee = _analysis("plugins/govee_ble/plugin.py")
a_tuya = _analysis("plugins/tuya_lan/plugin.py")
a_kasa = _analysis("plugins/kasa_lan/plugin.py")
# The Husbandry Assistant's local MCP server (ADR 0068, ADR 0069): the AI Assistant starts it over
# stdio with the path the Account page's Connect Your AI Assistant setup gives
# (web/assistant_connect.py's FROZEN_SERVER_EXE). The mcp package and its dependencies only load
# here; its version metadata is read at runtime.
a_assistant = Analysis(
    [str(REPO_ROOT / "plugins" / "husbandry_assistant" / "mcp_server.py")],
    pathex=PATHEX,
    binaries=EXTRA_BINARIES,
    datas=copy_metadata("mcp"),
    # mcp.cli (the `mcp` command-line tool) exits on import without its optional typer dependency,
    # and the server never uses it, so it's left out.
    hiddenimports=HIDDEN_IMPORTS + collect_submodules("mcp", filter=lambda name: not name.startswith("mcp.cli"))
    + ["plugins.husbandry_assistant.core"],
    excludes=COMMON_EXCLUDES,
    noarchive=False,
)

MERGE(
    (a_supervisor, "supervisor", "HusbandryTrackerSupervisor"),
    (a_web, "run_web", "HusbandryTrackerWeb"),
    (a_ingest, "ingest", "HusbandryTrackerIngest"),
    (a_govee, "plugin", "HusbandryTrackerGovee"),
    (a_tuya, "plugin", "HusbandryTrackerTuya"),
    (a_kasa, "plugin", "HusbandryTrackerKasa"),
    (a_assistant, "mcp_server", "HusbandryTrackerAssistant"),
)


def _exe(analysis: Analysis, name: str, console: bool) -> EXE:
    pyz = PYZ(analysis.pure)
    return EXE(
        pyz,
        analysis.scripts,
        [],
        exclude_binaries=True,
        name=name,
        console=console,
        icon=None,
        # Flattens PyInstaller 6+'s default "everything but the exe goes in _internal/" onedir
        # layout back to the classic flat one (must be set per-EXE; COLLECT below just inherits it
        # from these) — app_paths.APP_ROOT resolves bundled data (web/templates, db/schema.sql,
        # ...) *and* the app's own writable data/ folder both directly beside the exe, and that
        # assumption is simpler to keep true than to special-case.
        contents_directory=".",
    )


# Supervisor is windowless (launched via pythonw-equivalent, no console — see ADR 0015); the
# other four keep a console=True subsystem even though Supervisor always launches them with
# CREATE_NO_WINDOW, matching how they already run today via python.exe (not pythonw.exe).
exe_supervisor = _exe(a_supervisor, "HusbandryTrackerSupervisor", console=False)
exe_web = _exe(a_web, "HusbandryTrackerWeb", console=True)
exe_ingest = _exe(a_ingest, "HusbandryTrackerIngest", console=True)
exe_govee = _exe(a_govee, "HusbandryTrackerGovee", console=True)
exe_tuya = _exe(a_tuya, "HusbandryTrackerTuya", console=True)
exe_kasa = _exe(a_kasa, "HusbandryTrackerKasa", console=True)
# console=True: stdin/stdout are its MCP channel to the AI Assistant.
exe_assistant = _exe(a_assistant, "HusbandryTrackerAssistant", console=True)

COLLECT(
    exe_supervisor, a_supervisor.binaries, a_supervisor.zipfiles, a_supervisor.datas,
    exe_web, a_web.binaries, a_web.zipfiles, a_web.datas,
    exe_ingest, a_ingest.binaries, a_ingest.zipfiles, a_ingest.datas,
    exe_govee, a_govee.binaries, a_govee.zipfiles, a_govee.datas,
    exe_tuya, a_tuya.binaries, a_tuya.zipfiles, a_tuya.datas,
    exe_kasa, a_kasa.binaries, a_kasa.zipfiles, a_kasa.datas,
    exe_assistant, a_assistant.binaries, a_assistant.zipfiles, a_assistant.datas,
    strip=False,
    upx=False,
    name="HusbandryTracker",
)
