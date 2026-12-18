"""The Husbandry Assistant skill points at its own files and at the app, never at a project folder.

Beta testers' AI Assistants looked for abilities/ in their working folder, and when that folder was
the Husbandry Tracker source, treated its code and database as the user's records.
"""
from __future__ import annotations

import re

import pytest

from plugins.husbandry_assistant import mcp_server

SKILL = mcp_server.ABILITIES_DIR.parent / "SKILL.md"
ABILITIES = ("log", "reconcile", "check-in", "knowledge-base")


@pytest.mark.parametrize("ability", ABILITIES)
def test_ability_instructions_returns_the_shipped_file(ability):
    text = mcp_server.ability_instructions(ability)
    assert text == (mcp_server.ABILITIES_DIR / f"{ability}.md").read_text(encoding="utf-8")
    assert "one folder up from this file" in text


def test_every_ability_the_skill_routes_to_exists_and_has_a_tool_name():
    skill = SKILL.read_text(encoding="utf-8")
    routed = re.findall(r"`abilities/([a-z-]+)\.md`\s*\|\s*`([a-z-]+)`", skill)
    assert sorted(routed) == sorted((a, a) for a in ABILITIES)
    assert all((mcp_server.ABILITIES_DIR / f"{a}.md").is_file() for a in ABILITIES)


def test_the_skill_says_the_tools_are_the_only_way_in():
    skill = SKILL.read_text(encoding="utf-8")
    assert "this skill's own folder" in skill
    assert "Never open, search, read or edit Husbandry Tracker's files" in skill
    assert "that's the software, not the user's animals" in skill
    assert "never read or edit Husbandry Tracker's files" in mcp_server.INSTRUCTIONS
