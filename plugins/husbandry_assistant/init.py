"""husbandry_assistant's activate/deactivate hooks — see CONTEXT.md: Plugin Contract, Husbandry
Assistant; ADR 0068.

Nothing to do on either side yet. Unlike log_husbandry, activating this Skill doesn't copy anything
into .claude/skills/: each Admin or Keeper connects their own AI Assistant from their Account page
(Connect Your AI Assistant, RHA-139), and Husbandry Tracker never writes another app's settings.
Ingest starts and stops exporting data/registry/husbandry_assistant.json on its own as this Plugin
becomes Active or not.
"""
from __future__ import annotations


def activate() -> None:
    pass


def deactivate() -> None:
    pass
