"""Covers retired_plugins.py — swapping a retired Plugin for its successor on upgrade. See
CONTEXT.md: Active Plugin, Husbandry Assistant; ADR 0068 (RHA-140).

Run with: pytest test_retired_plugins.py
"""
from __future__ import annotations

import pytest

import retired_plugins
from active_plugins import read_active_plugins, write_active_plugins


@pytest.fixture()
def app_root(tmp_path, monkeypatch):
    """Points the leftover cleanup at a private folder, never this repo's real .claude/ or data/."""
    root = tmp_path / "install"
    monkeypatch.setattr(retired_plugins, "APP_ROOT", root)
    return root


def _old_skill_files(root):
    skill_dir = root / ".claude" / "skills" / "log_husbandry"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("old", encoding="utf-8")
    registry = root / "data" / "registry" / "log_husbandry.json"
    registry.parent.mkdir(parents=True)
    registry.write_text("{}", encoding="utf-8")
    return skill_dir, registry


def test_active_log_husbandry_becomes_husbandry_assistant_in_place(active_plugins_path, app_root) -> None:
    write_active_plugins(["govee_ble", "log_husbandry", "tuya_lan"])
    skill_dir, registry = _old_skill_files(app_root)

    notices = retired_plugins.migrate_retired_plugins()

    assert read_active_plugins() == ["govee_ble", "husbandry_assistant", "tuya_lan"]
    assert len(notices) == 1 and "Husbandry Assistant" in notices[0]
    assert not skill_dir.exists()
    assert not registry.exists()


def test_already_active_successor_is_not_listed_twice(active_plugins_path, app_root) -> None:
    write_active_plugins(["husbandry_assistant", "log_husbandry"])

    notices = retired_plugins.migrate_retired_plugins()

    assert read_active_plugins() == ["husbandry_assistant"]
    assert len(notices) == 1


def test_inactive_retired_plugin_only_loses_its_leftovers(active_plugins_path, app_root) -> None:
    write_active_plugins(["tuya_lan"])
    skill_dir, registry = _old_skill_files(app_root)

    assert retired_plugins.migrate_retired_plugins() == []
    assert read_active_plugins() == ["tuya_lan"]
    assert not skill_dir.exists()
    assert not registry.exists()


def test_second_run_does_nothing(active_plugins_path, app_root) -> None:
    write_active_plugins(["log_husbandry"])
    retired_plugins.migrate_retired_plugins()

    assert retired_plugins.migrate_retired_plugins() == []
    assert read_active_plugins() == ["husbandry_assistant"]


def test_nothing_active_writes_nothing(active_plugins_path, app_root) -> None:
    assert retired_plugins.migrate_retired_plugins() == []
    assert not active_plugins_path.exists()


def test_successor() -> None:
    assert retired_plugins.successor("log_husbandry") == "husbandry_assistant"
    assert retired_plugins.successor("tuya_lan") == "tuya_lan"
