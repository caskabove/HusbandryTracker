"""Covers web/plugin_catalog.py — Plugin discovery and (de)activation. See CONTEXT.md: Plugin
Contract, Active Plugin, Skill; ADR 0045/0046.

Run with: pytest web/test_plugin_catalog.py
"""
from __future__ import annotations

import json

import pytest

from web import plugin_catalog


# --- list_plugins (against the real plugins/ dir — proves the shipped manifest.json is found) --

def test_list_plugins_finds_husbandry_assistant(active_plugins_path) -> None:
    found = {p.name: p for p in plugin_catalog.list_plugins()}

    assert "husbandry_assistant" in found
    assert found["husbandry_assistant"].kind == "skill"
    assert found["husbandry_assistant"].active is False


def test_list_plugins_no_longer_lists_retired_log_husbandry(active_plugins_path) -> None:
    assert "log_husbandry" not in {p.name for p in plugin_catalog.list_plugins()}


def test_list_plugins_reflects_active_status(active_plugins_path) -> None:
    from active_plugins import write_active_plugins
    write_active_plugins(["husbandry_assistant"])

    found = {p.name: p for p in plugin_catalog.list_plugins()}
    assert found["husbandry_assistant"].active is True


# --- activate_plugin / deactivate_plugin (real husbandry_assistant, whose hooks write nothing) ---

def test_activate_plugin_marks_active(active_plugins_path) -> None:
    plugin_catalog.activate_plugin("husbandry_assistant")

    from active_plugins import read_active_plugins
    assert "husbandry_assistant" in read_active_plugins()


def test_deactivate_plugin_unmarks_active(active_plugins_path) -> None:
    plugin_catalog.activate_plugin("husbandry_assistant")
    plugin_catalog.deactivate_plugin("husbandry_assistant")

    from active_plugins import read_active_plugins
    assert "husbandry_assistant" not in read_active_plugins()


def test_activating_twice_does_not_duplicate_active_list_entry(active_plugins_path) -> None:
    plugin_catalog.activate_plugin("husbandry_assistant")
    plugin_catalog.activate_plugin("husbandry_assistant")

    from active_plugins import read_active_plugins
    assert read_active_plugins() == ["husbandry_assistant"]


# --- error paths, against a synthetic plugin folder ----------------------------------------------

def test_activate_unknown_plugin_raises(active_plugins_path) -> None:
    with pytest.raises(ValueError):
        plugin_catalog.activate_plugin("no_such_plugin")


def test_plugin_with_no_importable_init_cannot_be_activated(active_plugins_path, tmp_path, monkeypatch) -> None:
    # _load_init's manifest-existence check is satisfied via a synthetic PLUGINS_DIR, but
    # importlib still resolves plugins.<name>.init against the real package tree — there's no
    # such real package, so this exercises the same failure path a Plugin satisfying only half
    # the contract (a manifest, no init.py — tuya_lan/govee_ble's actual shape today, ADR 0045)
    # would hit.
    plugins_dir = tmp_path / "plugins"
    plugin_dir = plugins_dir / "half_contract"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "manifest.json").write_text(
        json.dumps({"name": "half_contract", "description": "no init.py", "kind": "device"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(plugin_catalog, "PLUGINS_DIR", plugins_dir)

    with pytest.raises(ValueError):
        plugin_catalog.activate_plugin("half_contract")
