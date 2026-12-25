"""Connect Your AI Assistant (see CONTEXT.md: Connect Your AI Assistant, Assistant Key; ADR 0068,
ADR 0069; RHA-139): what the Account page hands a keeper to hook their own AI Assistant up to the
Husbandry Assistant.

For each AI Assistant on the list: a few short steps, and the connection setup to paste, with the
keeper's Assistant Key already filled in: the by-hand route. The Install buttons
(web/assistant_install.py, ADR 0070) do the same for them on request. Adding an AI Assistant means
adding one entry to vendors().

The skill bundle is the Husbandry Assistant's skill folder, zipped as a `husbandry-assistant/`
folder, which is the shape both Claude Desktop's skill upload and Claude Code's skills folder take.
"""
from __future__ import annotations

import io
import json
import subprocess
import sys
import zipfile
from pathlib import Path

from app_paths import APP_ROOT
from assistant_keys import APP_ENV_VAR, CLAUDE_CODE, CLAUDE_DESKTOP, ENV_VAR

SERVER_NAME = "husbandry-tracker"
SKILL_DIR = APP_ROOT / "plugins" / "husbandry_assistant" / "skill"
SKILL_FOLDER_NAME = "husbandry-assistant"
# What to ask first. Naming Husbandry Tracker tells the AI Assistant which tools to use, and unlike
# /husbandry-assistant (Claude Code only, from the skill) it works in every AI Assistant.
FIRST_QUESTION = "Using Husbandry Tracker, what's overdue?"
# Optional: the connection works without the skill, because the MCP server sends the main rules and
# serves each ability's instructions. Claude Desktop keeps uploaded skills in the person's Claude
# account, so adding it is always by hand.
DESKTOP_SKILL_STEPS = (
    "Download the skill bundle below. In Claude Desktop, open Settings, then Capabilities, and turn on "
    "code execution (it may be called \"Create and edit files\"). Then open Customize, then Skills, click "
    "+, then Create skill, then Upload a skill, and choose the zip. If you see Plugins instead of "
    "Customize, open it and choose Add, then Upload plugin.")
# The installed build's MCP server (packaging/husbandrytracker.spec).
FROZEN_SERVER_EXE = "HusbandryTrackerAssistant.exe"


def server_command() -> list[str]:
    """How an AI Assistant starts the MCP server on this computer: the installed build's own exe,
    or, running from source, the checkout's Python with mcp_server.py."""
    if getattr(sys, "frozen", False):
        return [str(APP_ROOT / FROZEN_SERVER_EXE)]
    venv_python = APP_ROOT / ".venv" / "Scripts" / "python.exe"
    python = venv_python if venv_python.exists() else Path(sys.executable)
    return [str(python), str(APP_ROOT / "plugins" / "husbandry_assistant" / "mcp_server.py")]


def _claude_desktop(key: str) -> dict:
    command = server_command()
    config = {"mcpServers": {SERVER_NAME: {"command": command[0], "args": command[1:], 
                                            "env": {ENV_VAR: key, APP_ENV_VAR: CLAUDE_DESKTOP}}}}
    return {
        "key": "claude_desktop",
        "label": "Claude Desktop",
        "steps": [
            "In Claude Desktop, open Settings, then Developer, then Edit Config. Paste the setup below "
            "into claude_desktop_config.json. If the file already has an \"mcpServers\" section, add "
            f"just the \"{SERVER_NAME}\" entry inside it.",
            "Quit Claude Desktop completely and open it again.",
            f"Open a new chat and ask \"{FIRST_QUESTION}\" When it answers, Last used on this page fills in.",
            f"Optional: add the skill for extra guidance. It works without it. {DESKTOP_SKILL_STEPS}",
        ],
        "setup_label": "claude_desktop_config.json",
        "setup": json.dumps(config, indent=2),
    }


def _claude_code(key: str) -> dict:
    command = server_command()
    line = (f"claude mcp add {SERVER_NAME} --scope user -e {ENV_VAR}={key} "
            f"-e {APP_ENV_VAR}={CLAUDE_CODE} -- "
            + subprocess.list2cmdline(command))
    return {
        "key": "claude_code",
        "label": "Claude Code",
        "steps": [
            "Download the skill bundle below and unzip it into the skills folder in your user folder, "
            f"so you end up with .claude\\skills\\{SKILL_FOLDER_NAME}\\SKILL.md.",
            "Run the command below once, in a Command Prompt.",
            f"Start Claude Code and ask \"{FIRST_QUESTION}\" When it answers, Last used on this page "
            "fills in.",
        ],
        "setup_label": "Command Prompt",
        "setup": line,
    }


def vendors(key: str) -> list[dict]:
    """Every AI Assistant on the list, with its steps and its setup for this key."""
    return [_claude_desktop(key), _claude_code(key)]


def vendor_labels() -> list[str]:
    return [v["label"] for v in vendors("")]


def skill_bundle() -> bytes:
    """The skill folder as a zip holding one husbandry-assistant/ folder."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as bundle:
        for path in sorted(SKILL_DIR.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                bundle.write(path, f"{SKILL_FOLDER_NAME}/{path.relative_to(SKILL_DIR).as_posix()}")
    return buffer.getvalue()
