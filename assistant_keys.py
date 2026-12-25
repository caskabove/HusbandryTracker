"""Assistant Key helpers shared by the website (which makes keys), Ingest (which exports and
re-checks them) and the Husbandry Assistant's MCP server (which checks them). See CONTEXT.md:
Assistant Key; ADR 0069.

Only the hash is ever stored or exported. A key is a random secret rather than a password, so a
plain SHA-256 is enough: there's nothing to guess.
"""
from __future__ import annotations

import hashlib
import secrets

KEY_PREFIX = "ht_"
# The environment variable the AI Assistant's MCP connection settings put the key in.
ENV_VAR = "HUSBANDRY_TRACKER_ASSISTANT_KEY"
# Which AI Assistant the connection is in, set beside the key, so "last used" is known for each.
APP_ENV_VAR = "HUSBANDRY_TRACKER_ASSISTANT_APP"
CLAUDE_CODE = "claude_code"
CLAUDE_DESKTOP = "claude_desktop"
APPS = (CLAUDE_CODE, CLAUDE_DESKTOP)
# Roles that may hold a key: a Guest Account never does (ADR 0065).
KEY_ROLES = ("admin", "keeper")


def new_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hash_key(key: str) -> str:
    return hashlib.sha256(key.strip().encode("utf-8")).hexdigest()
