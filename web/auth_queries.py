"""Write/read access backing login, sessions, and user management — the auth-system counterpart
to web/admin_queries.py (same short-lived-connection-per-call, ValueError-for-user-facing-errors
conventions). See CONTEXT.md: User Account, Role, Session, Audit Log; ADR 0058; RHA-99 Phase 1.
"""
from __future__ import annotations

import re
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError

from db.db import get_connection

_hasher = PasswordHasher()

# "Per account and per IP" (RHA-99) in one query: a login_failed row within this window counts
# against both its username_attempted and its ip_address.
_RATE_LIMIT_WINDOW_MINUTES = 15
_RATE_LIMIT_MAX_ATTEMPTS = 5


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, InvalidHashError):
        # InvalidHashError: a Guest Account whose owner hasn't set a password yet ("!").
        return False


def has_any_admin() -> bool:
    """True once at least one active admin exists — the first-run gate AuthMiddleware checks on
    every request (see web/auth.py). Derived live from table state, same "no persisted flag"
    shape as admin_queries.is_fresh_install(); safe to recompute because set_user_active() and
    hand_over_admin() below never leave an install without its one active Admin."""
    with get_connection() as conn:
        (count,) = conn.execute(
            "SELECT COUNT(*) FROM user WHERE role = 'admin' AND is_active = 1"
        ).fetchone()
    return count > 0


def list_users() -> list[dict]:
    """The Admin and Keepers, for App Admin's Users card. Guest Accounts are left out: each is
    managed by its own keeper on their Account page (see CONTEXT.md: Guest Account)."""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM user WHERE role != 'guest' ORDER BY username COLLATE NOCASE").fetchall()
    return [dict(row) for row in rows]


def get_user_by_username(username: str) -> dict | None:
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM user WHERE username = ?", (username,)).fetchone()
    return dict(row) if row else None


def get_user_by_id(user_id: int) -> dict | None:
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM user WHERE id = ?", (user_id,)).fetchone()
    return dict(row) if row else None


ROLES = ("admin", "keeper")


def create_user(username: str, password: str, role: str = "keeper") -> int:
    """Creates a Keeper, or the install's one Admin when none exists yet (first-run setup).
    A later Admin only ever comes from hand_over_admin() (see CONTEXT.md: Role; ADR 0065)."""
    username = username.strip()
    if not username:
        raise ValueError("Enter a username.")
    if role not in ROLES:
        raise ValueError("Pick a valid role.")
    if role == "admin" and has_any_admin():
        raise ValueError("An install has exactly one Admin; hand the Admin role over instead.")
    if username.lower().endswith("-guest"):
        raise ValueError('Names ending in "-guest" are kept for Guest Accounts.')
    if len(password) < 8:
        raise ValueError("Password must be at least 8 characters.")
    with get_connection() as conn:
        if conn.execute("SELECT 1 FROM user WHERE username = ?", (username,)).fetchone():
            raise ValueError(f'"{username}" is already taken.')
        cur = conn.execute(
            "INSERT INTO user (username, password_hash, role) VALUES (?, ?, ?)",
            (username, hash_password(password), role),
        )
        if role == "admin":
            # Enclosures made before the first Admin existed (an upgraded install) have no Owner
            # yet; they're the Admin's (see CONTEXT.md: Enclosure; RHA-132). Likewise an install-wide
            # ntfy topic set before then becomes the Admin's own (RHA-134).
            conn.execute("UPDATE enclosure SET owner_user_id = ? WHERE owner_user_id IS NULL", (cur.lastrowid,))
            conn.execute("UPDATE user SET ntfy_topic = (SELECT ntfy_topic FROM app_setting WHERE id = 1) "
                         "WHERE id = ?", (cur.lastrowid,))
        _create_guest_account(conn, cur.lastrowid, username)
        return cur.lastrowid


def _create_guest_account(conn, owner_id: int, owner_username: str) -> None:
    """Every Admin or Keeper comes with exactly one Guest Account, off and with no password until
    its owner turns it on (see CONTEXT.md: Guest Account; RHA-133)."""
    from db.migrations.m0037_guest_accounts import NO_PASSWORD, guest_username
    conn.execute(
        "INSERT INTO user (username, password_hash, role, is_active, guest_of_user_id) VALUES (?, ?, 'guest', 0, ?)",
        (guest_username(conn, owner_username), NO_PASSWORD, owner_id),
    )


def set_user_active(user_id: int, is_active: bool) -> None:
    with get_connection() as conn:
        row = conn.execute("SELECT role, is_active FROM user WHERE id = ?", (user_id,)).fetchone()
        if row is None:
            raise ValueError("User not found.")
        if not is_active and row["role"] == "admin" and row["is_active"]:
            raise ValueError("Can't disable the Admin. Hand the Admin role to a Keeper first.")
        if not is_active:
            # A leaving keeper is disabled, never deleted, and only once their Enclosures have a new
            # Owner, so nothing is left that no active account looks after (ADR 0065).
            (owned,) = conn.execute(
                "SELECT COUNT(*) FROM enclosure WHERE owner_user_id = ?", (user_id,)).fetchone()
            if owned:
                raise ValueError(f"This Keeper still owns {owned} Enclosure(s). "
                                 "Give them a new Owner before disabling the account.")
        conn.execute("UPDATE user SET is_active = ? WHERE id = ?", (int(is_active), user_id))
        guest = None
        if not is_active:
            # Disabling a keeper also turns off their Guest Account (ADR 0065).
            guest = conn.execute("SELECT id FROM user WHERE guest_of_user_id = ?", (user_id,)).fetchone()
            if guest is not None:
                conn.execute("UPDATE user SET is_active = 0 WHERE id = ?", (guest["id"],))
    if not is_active:
        delete_all_sessions_for_user(user_id)
        if guest is not None:
            delete_all_sessions_for_user(guest["id"])


def set_user_theme(user_id: int, theme: str | None) -> None:
    """Stores the user's color Theme (see web/theme.py; RHA-118). None/"" resets to Default."""
    from web.theme import is_valid_theme
    if not is_valid_theme(theme):
        raise ValueError("Pick a valid theme.")
    with get_connection() as conn:
        conn.execute("UPDATE user SET theme = ? WHERE id = ?", (theme or None, user_id))


def hand_over_admin(from_user_id: int, to_user_id: int) -> None:
    """Makes an active Keeper the install's Admin and the current Admin a Keeper, in one
    transaction, so there's never zero or two Admins (see CONTEXT.md: Role; ADR 0065)."""
    with get_connection() as conn:
        current = conn.execute("SELECT role, is_active FROM user WHERE id = ?", (from_user_id,)).fetchone()
        target = conn.execute("SELECT role, is_active FROM user WHERE id = ?", (to_user_id,)).fetchone()
        if current is None or current["role"] != "admin" or not current["is_active"]:
            raise ValueError("Only the Admin can hand over the Admin role.")
        if target is None:
            raise ValueError("User not found.")
        if target["role"] != "keeper" or not target["is_active"]:
            raise ValueError("The Admin role can only go to an active Keeper.")
        conn.execute("UPDATE user SET role = 'keeper' WHERE id = ?", (from_user_id,))
        conn.execute("UPDATE user SET role = 'admin' WHERE id = ?", (to_user_id,))


def reset_user_password(user_id: int, new_password: str) -> None:
    """Admin-triggered reset of someone else's password — also signs them out everywhere (RHA-99's
    "sign out everywhere" semantics), same as a tray password reset (see tray/supervisor.py)."""
    if len(new_password) < 8:
        raise ValueError("Password must be at least 8 characters.")
    with get_connection() as conn:
        if conn.execute("SELECT 1 FROM user WHERE id = ?", (user_id,)).fetchone() is None:
            raise ValueError("User not found.")
        conn.execute("UPDATE user SET password_hash = ? WHERE id = ?", (hash_password(new_password), user_id))
    delete_all_sessions_for_user(user_id)


def create_session(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    with get_connection() as conn:
        conn.execute("INSERT INTO session (token, user_id) VALUES (?, ?)", (token, user_id))
    return token


def get_session_user(token: str) -> dict | None:
    """Looks up the active (is_active=1) user for a session token, bumping last_seen_at. A session
    for a now-disabled user resolves to None without being deleted outright — re-enabling the
    account should not require logging in again."""
    with get_connection() as conn:
        # A Guest Account's session also needs its keeper's account to be active.
        row = conn.execute(
            """SELECT u.* FROM session s JOIN user u ON u.id = s.user_id
               WHERE s.token = ? AND u.is_active = 1
                 AND (u.guest_of_user_id IS NULL OR EXISTS (
                      SELECT 1 FROM user o WHERE o.id = u.guest_of_user_id AND o.is_active = 1))""",
            (token,),
        ).fetchone()
        if row is None:
            return None
        conn.execute("UPDATE session SET last_seen_at = datetime('now') WHERE token = ?", (token,))
    return dict(row)


def delete_session(token: str) -> None:
    with get_connection() as conn:
        conn.execute("DELETE FROM session WHERE token = ?", (token,))


def delete_all_sessions_for_user(user_id: int) -> None:
    with get_connection() as conn:
        conn.execute("DELETE FROM session WHERE user_id = ?", (user_id,))


def log_audit(action: str, actor_user_id: int | None = None, username_attempted: str | None = None,
              ip_address: str | None = None, detail: str | None = None) -> None:
    with get_connection() as conn:
        conn.execute(
            """INSERT INTO audit_log (actor_user_id, username_attempted, ip_address, action, detail)
               VALUES (?, ?, ?, ?, ?)""",
            (actor_user_id, username_attempted, ip_address, action, detail),
        )


def record_login_attempt(username: str, ip_address: str | None, succeeded: bool, user_id: int | None = None) -> None:
    log_audit(
        "login_success" if succeeded else "login_failed",
        actor_user_id=user_id,
        username_attempted=None if succeeded else username,
        ip_address=ip_address,
    )


def is_rate_limited(username: str, ip_address: str | None) -> bool:
    with get_connection() as conn:
        (count,) = conn.execute(
            f"""SELECT COUNT(*) FROM audit_log
                WHERE action = 'login_failed'
                  AND (username_attempted = ? OR ip_address = ?)
                  AND at > datetime('now', '-{_RATE_LIMIT_WINDOW_MINUTES} minutes')""",
            (username, ip_address),
        ).fetchone()
    return count >= _RATE_LIMIT_MAX_ATTEMPTS


def list_owner_choices() -> list[dict]:
    """Active accounts that can own an Enclosure: the Admin and every active Keeper."""
    with get_connection() as conn:
        return [dict(row) for row in conn.execute(
            """SELECT id, username, role FROM user WHERE is_active = 1 AND role IN ('admin', 'keeper')
               ORDER BY role = 'keeper', username COLLATE NOCASE""")]


GUEST_MODES = ("read_only", "editable")


def get_guest_account(owner_id: int) -> dict | None:
    """The owner's Guest Account, with has_password (False until the owner first sets one)."""
    from db.migrations.m0037_guest_accounts import NO_PASSWORD
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM user WHERE guest_of_user_id = ?", (owner_id,)).fetchone()
    if row is None:
        return None
    guest = dict(row)
    guest["has_password"] = guest["password_hash"] != NO_PASSWORD
    return guest


def set_guest_account(owner_id: int, is_active: bool, guest_mode: str, new_password: str = "") -> None:
    """Turns the owner's Guest Account on or off, sets Read-only or Editable, and optionally sets a
    new password (see CONTEXT.md: Guest Account; RHA-133). Turning it off, or changing its
    password, signs it out everywhere; changing the mode applies on the guest's next page."""
    if guest_mode not in GUEST_MODES:
        raise ValueError("Pick Read-only or Editable.")
    if new_password and len(new_password) < 8:
        raise ValueError("Password must be at least 8 characters.")
    guest = get_guest_account(owner_id)
    if guest is None:
        raise ValueError("This account has no Guest Account.")
    if is_active and not guest["has_password"] and not new_password:
        raise ValueError("Set a password before turning your Guest Account on.")
    with get_connection() as conn:
        conn.execute("UPDATE user SET is_active = ?, guest_mode = ? WHERE id = ?",
                     (int(is_active), guest_mode, guest["id"]))
        if new_password:
            conn.execute("UPDATE user SET password_hash = ? WHERE id = ?", (hash_password(new_password), guest["id"]))
    if not is_active or new_password:
        delete_all_sessions_for_user(guest["id"])



_NTFY_TOPIC = re.compile(r"[A-Za-z0-9_-]{1,64}")


def set_alert_settings(user_id: int, ntfy_topic: str, receive_all_alerts: bool = False,
                       urgent_breaks_dnd: bool = True) -> None:
    """The account's own Alerts (see CONTEXT.md: Alert; RHA-134): its ntfy topic (blank for none),
    for the Admin only, "receive every Alert", and "Let urgent Alerts break through Do Not
    Disturb" (RHA-136)."""
    ntfy_topic = ntfy_topic.strip()
    if ntfy_topic and not _NTFY_TOPIC.fullmatch(ntfy_topic):
        raise ValueError("An ntfy topic is up to 64 letters, numbers, dashes or underscores.")
    with get_connection() as conn:
        row = conn.execute("SELECT role FROM user WHERE id = ?", (user_id,)).fetchone()
        if row is None or row["role"] == "guest":
            raise ValueError("A Guest Account gets no Alerts of its own.")
        conn.execute("UPDATE user SET ntfy_topic = ?, receive_all_alerts = ?, urgent_breaks_dnd = ? WHERE id = ?",
                     (ntfy_topic or None, int(receive_all_alerts and row["role"] == "admin"), int(urgent_breaks_dnd),
                      user_id))


# ---- Assistant Key (see CONTEXT.md: Assistant Key; ADR 0069; RHA-139) ----------------------------

def get_assistant_key_info(user_id: int) -> dict:
    """{"has_key", "created_at", "last_used_at", "used_by_app"}: never the key, which isn't stored.
    used_by_app is {app: last used} for each AI Assistant that has used this key (ADR 0070)."""
    with get_connection() as conn:
        row = conn.execute("SELECT assistant_key_hash, assistant_key_created_at, assistant_key_last_used_at "
                           "FROM user WHERE id = ?", (user_id,)).fetchone()
        used = {r["app"]: r["last_used_at"] for r in conn.execute(
            "SELECT app, last_used_at FROM assistant_app_use WHERE user_id = ?", (user_id,))}
    if row is None:
        return {"has_key": False, "created_at": None, "last_used_at": None, "used_by_app": {}}
    return {"has_key": row["assistant_key_hash"] is not None, "created_at": row["assistant_key_created_at"],
            "last_used_at": row["assistant_key_last_used_at"], "used_by_app": used}


def generate_assistant_key(user_id: int) -> str:
    """A new Assistant Key for an active Admin or Keeper, replacing any old one, which stops working
    at once. Returns the key: the only time it exists outside the AI Assistant's settings, since
    only its hash is stored."""
    from datetime import datetime

    from assistant_keys import KEY_ROLES, hash_key, new_key

    key = new_key()
    with get_connection() as conn:
        row = conn.execute("SELECT role, is_active FROM user WHERE id = ?", (user_id,)).fetchone()
        if row is None or not row["is_active"] or row["role"] not in KEY_ROLES:
            raise ValueError("Only the Admin and Keepers can have an Assistant Key. A Guest Account uses the app "
                             "directly.")
        conn.execute("UPDATE user SET assistant_key_hash = ?, assistant_key_created_at = ?, "
                     "assistant_key_last_used_at = NULL WHERE id = ?",
                     (hash_key(key), datetime.now().strftime("%Y-%m-%d %H:%M:%S"), user_id))
        # No AI Assistant has used the new key yet: each has to restart to pick it up.
        conn.execute("DELETE FROM assistant_app_use WHERE user_id = ?", (user_id,))
    return key


def get_assistant_key_hash(user_id: int) -> str | None:
    with get_connection() as conn:
        row = conn.execute("SELECT assistant_key_hash FROM user WHERE id = ?", (user_id,)).fetchone()
    return row["assistant_key_hash"] if row else None


def assistant_key_owners() -> dict[str, str]:
    """{key hash: username} for every account whose key works, so the Account page can say whose a
    connection on this computer is (web/assistant_install.py)."""
    with get_connection() as conn:
        rows = conn.execute("SELECT username, assistant_key_hash FROM user WHERE assistant_key_hash IS NOT NULL "
                            "AND is_active = 1").fetchall()
    return {row["assistant_key_hash"]: row["username"] for row in rows}


def restore_assistant_key(user_id: int, key_hash: str | None, info: dict) -> None:
    """Put back the key a failed Install replaced, so the old key works again. `info` is
    get_assistant_key_info() from before."""
    with get_connection() as conn:
        conn.execute("UPDATE user SET assistant_key_hash = ?, assistant_key_created_at = ?, "
                     "assistant_key_last_used_at = ? WHERE id = ?",
                     (key_hash, info["created_at"], info["last_used_at"], user_id))
        conn.executemany("INSERT OR REPLACE INTO assistant_app_use (user_id, app, last_used_at) VALUES (?, ?, ?)",
                         [(user_id, app, at) for app, at in info["used_by_app"].items()])


def show_assistant_intro(user_id: int) -> bool:
    """Whether the Dashboard tells this keeper they can connect Claude: until they make a key or
    close the message."""
    with get_connection() as conn:
        row = conn.execute("SELECT 1 FROM user WHERE id = ? AND role = 'keeper' AND assistant_key_hash IS NULL "
                           "AND assistant_intro_dismissed = 0", (user_id,)).fetchone()
    return row is not None


def dismiss_assistant_intro(user_id: int) -> None:
    with get_connection() as conn:
        conn.execute("UPDATE user SET assistant_intro_dismissed = 1 WHERE id = ?", (user_id,))


def remove_assistant_key(user_id: int) -> None:
    with get_connection() as conn:
        conn.execute("UPDATE user SET assistant_key_hash = NULL, assistant_key_created_at = NULL, "
                     "assistant_key_last_used_at = NULL WHERE id = ?", (user_id,))
        conn.execute("DELETE FROM assistant_app_use WHERE user_id = ?", (user_id,))
