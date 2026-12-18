"""Setting up phone Alerts from the Account page (see CONTEXT.md: Alert Topic, Urgent Alert;
ADR 0067; RHA-136): a long random ntfy topic, a QR code that subscribes the ntfy app to it, and a
warning for a typed topic that's easy to guess.

The QR code holds an ntfy:// link. ntfy's docs say the Android app subscribes from such a link;
they don't cover iPhone, so the page also offers one-tap copy of the topic with iPhone steps.
"""
from __future__ import annotations

import re
import secrets
import string
from urllib.parse import quote, urlsplit

import segno

TOPIC_PREFIX = "ht-"
TOPIC_RANDOM_LENGTH = 12
_ALPHABET = string.ascii_lowercase + string.digits
# Shorter than this, all letters, or one of these words: anyone could guess it.
SAFE_TOPIC_LENGTH = 12
_GUESSABLE_WORDS = ("husbandry", "husbandrytracker", "reptile", "reptiles", "snake", "gecko", "alerts", "alert",
                    "test", "home", "pets", "mytopic")
GUESSABLE_WARNING = "Anyone who guesses this topic can read your Alerts."


def new_topic() -> str:
    """e.g. ht-k7q2m9x4f8w3: about 62 bits of randomness, too long to guess."""
    return TOPIC_PREFIX + "".join(secrets.choice(_ALPHABET) for _ in range(TOPIC_RANDOM_LENGTH))


_GENERATED = re.compile(rf"^{TOPIC_PREFIX}[a-z0-9]{{{TOPIC_RANDOM_LENGTH}}}$")


def is_guessable(topic: str | None) -> bool:
    """Short, a common word, or common words plus a name ("husbandrytracker-sam"). A topic this
    page generated never is."""
    if not topic or _GENERATED.match(topic):
        return False
    plain = topic.lower()
    if plain in _GUESSABLE_WORDS or len(topic) < SAFE_TOPIC_LENGTH:
        return True
    words_only = re.sub(r"[-_]", "", plain).isalpha()
    return words_only and any(word in plain for word in _GUESSABLE_WORDS)


def subscribe_link(server_url: str | None, topic: str) -> str | None:
    """ntfy://host/topic?display=Husbandry%20Tracker (plus secure=false for a plain-HTTP server)."""
    if not server_url:
        return None
    parts = urlsplit(server_url if "://" in server_url else f"https://{server_url}")
    host = parts.netloc + parts.path.rstrip("/")
    link = f"ntfy://{host}/{quote(topic)}?display={quote('Husbandry Tracker')}"
    return link + ("&secure=false" if parts.scheme == "http" else "")


def qr_svg(link: str) -> str:
    """An inline <svg> QR code of the link (no image file, no outside service)."""
    # Dark on white whatever the theme, so phone cameras can read it.
    return segno.make(link, error="m").svg_inline(scale=5, border=2, dark="#000", light="#fff")
