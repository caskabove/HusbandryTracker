"""Write/read access backing login, sessions, and user management — the auth-system counterpart
to web/admin_queries.py (same short-lived-connection-per-call, ValueError-for-user-facing-errors
conventions). See CONTEXT.md: User Account, Role, Session, Audit Log; ADR 0058; RHA-99 Phase 1.
"""
from __future__ import annotations

import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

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
    except VerifyMismatchError:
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
    with get_connection() as conn:
        rows = conn.execute("SELECT * FROM user ORDER BY username COLLATE NOCASE").fetchall()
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
            # yet; they're the Admin's (see CONTEXT.md: Enclosure; RHA-132).
            conn.execute("UPDATE enclosure SET owner_user_id = ? WHERE owner_user_id IS NULL", (cur.lastrowid,))
        return cur.lastrowid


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
    if not is_active:
        delete_all_sessions_for_user(user_id)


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
        row = conn.execute(
            """SELECT u.* FROM session s JOIN user u ON u.id = s.user_id
               WHERE s.token = ? AND u.is_active = 1""",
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
            "SELECT id, username, role FROM user WHERE is_active = 1 ORDER BY role = 'keeper', username COLLATE NOCASE")]
