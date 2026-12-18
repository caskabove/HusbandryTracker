"""Retired Plugins and their successors — see CONTEXT.md: Active Plugin, Husbandry Assistant;
ADR 0068 (RHA-140).

A retired Plugin's folder is gone from plugins/, but an install upgraded from an older build can
still list it in data/active_plugins.json and still have the files its init.activate() once wrote.
migrate_retired_plugins() swaps it for its successor in the Active Plugin list and removes those
leftovers. It's idempotent and cheap, so it runs on every startup: the Supervisor runs it first
(and tells the user what changed), and Ingest runs it again for processes started on their own.

Lives at the repo root next to active_plugins.py for the same reason that module does: both the
Supervisor and Ingest need it.
"""
from __future__ import annotations

import importlib
import shutil

from active_plugins import read_active_plugins, write_active_plugins
from app_paths import APP_ROOT

# Retired Plugin -> the Plugin that replaces it.
RETIRED_PLUGINS = {"log_husbandry": "husbandry_assistant"}

_NOTICES = {
    "log_husbandry": (
        "Log Husbandry has been replaced by the Husbandry Assistant, which logs the same care and "
        "more (weights, sheds, notes, readings, catching up on missed days). It's been turned on "
        "for you in its place. The old /log_husbandry command is gone: connect your AI Assistant "
        "to the Husbandry Assistant instead (User Guide, section 4.9)."
    ),
}


def successor(plugin: str) -> str:
    """The Plugin now standing in for `plugin`: its successor if it's retired, else itself."""
    return RETIRED_PLUGINS.get(plugin, plugin)


def _remove_leftovers(name: str) -> None:
    # What a retired Plugin's init.activate() or its Registry export left on disk. Its own
    # deactivate() can't run any more: its code is gone.
    shutil.rmtree(APP_ROOT / ".claude" / "skills" / name, ignore_errors=True)
    (APP_ROOT / "data" / "registry" / f"{name}.json").unlink(missing_ok=True)


def migrate_retired_plugins() -> list[str]:
    """Replaces every retired Plugin in the Active Plugin list with its successor and removes the
    retired Plugin's leftovers. Returns one notice per Plugin that was actually Active, written
    for the user; an empty list when there was nothing to do."""
    names = read_active_plugins()
    notices = []
    updated = list(names)
    for retired, replacement in RETIRED_PLUGINS.items():
        _remove_leftovers(retired)
        if retired not in names:
            continue
        if replacement not in updated:
            # Same order as web/plugin_catalog.activate_plugin(): init first, then the list.
            importlib.import_module(f"plugins.{replacement}.init").activate()
            updated[updated.index(retired)] = replacement
        else:
            updated.remove(retired)
        notices.append(_NOTICES[retired])
    if updated != names:
        write_active_plugins(updated)
    return notices
