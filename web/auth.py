"""Login enforcement — see CONTEXT.md: User Account, Role, Session; ADR 0058; RHA-99 Phase 1.

AuthMiddleware is the first middleware this app has ever had (web/main.py's app.add_middleware
was previously unused). It runs in front of every route, including the dashboard and every /admin
page — there is deliberately no "skip login for localhost" shortcut (Windows port forwarding and
Tailscale can make an outside request look like localhost — see RHA-99). Two gates, in order:

1. No admin account exists yet (has_any_admin() is False) -> everything redirects to /setup-admin
   except /setup-admin itself and the allowlisted static/login paths.
2. Otherwise, every non-allowlisted path needs a valid session cookie -> redirects to /login.

A second, narrower gate lives here too: ADMIN_ONLY_PREFIXES and ADMIN_ONLY_ROUTES name what only
the Admin may do (see CONTEXT.md: Role; docs/adr/0058, 0065): App Admin (Users, App Settings,
Knowledge Base, Gene Catalog upkeep), Plugins, the Setup Wizard, and Rooms (creating, editing,
deleting, reordering, and their own Sensors). Checks that depend on the submitted form (a Plug or
Sensor being put on a Room) live in the route itself, via require_admin(). Everything else (the
Dashboard, Devices, an Enclosure's own page, Add New Pet, Backfill, Animal/Care/Plant editing) is
open to a Keeper; per-record ownership filtering is RHA-132's job, not this middleware's.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import HTTPException, Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import PlainTextResponse, RedirectResponse

from web import auth_queries as q
from web import ownership

SESSION_COOKIE_NAME = "session"
SESSION_COOKIE_MAX_AGE_SECONDS = 180 * 24 * 60 * 60  # ~180 days — "phone PWA stays signed in" (RHA-99)

# Reachable with no session at all.
_PUBLIC_EXACT = {"/login", "/favicon.ico"}
_PUBLIC_PREFIXES = ("/static/",)

# Reachable only while has_any_admin() is False.
_SETUP_ADMIN_PATH = "/setup-admin"

# Whole subtrees that are Admin-only (see module docstring). "/admin/app" is App Admin (Users, App
# Settings, Knowledge Base, Gene Catalog, the Plugins card); "/admin/plugins" is each Plugin's
# Settings page and its JSON endpoints, which handle device keys and Plugin secrets (activate/
# deactivate, settings, Scan, Key File import, the known-devices pick-list); "/setup" is the Setup
# Wizard, which sets up Rooms.
ADMIN_ONLY_PREFIXES = ("/admin/app", "/admin/plugins", "/setup")

# Single Admin-only routes, as (method, path pattern). Rooms and everything a Room owns belong to
# the Admin (CONTEXT.md: Room): a Keeper can view a Room and move their own Enclosures in or out,
# but can't create, rename, delete or reorder Rooms, or manage a Room's own Sensors.
ADMIN_ONLY_ROUTES = [
    (method, re.compile(pattern)) for method, pattern in (
        ("POST", r"/admin/rooms/?"),
        ("POST", r"/admin/rooms/\d+/(update|delete|sensors|plugs)"),
        ("GET", r"/admin/room-sensors/\d+/edit"),
        ("POST", r"/admin/room-sensors/\d+/(update|delete|dashboard-visibility)"),
        ("POST", r"/rooms/reorder"),
        ("POST", r"/add-pet/rooms"),
        ("POST", r"/admin/settings"),  # App Settings (alert debounce, ntfy, drift threshold, ...)
        ("POST", r"/admin/settings/mail"),  # Email for Status Reports (SMTP account, test email)
    )
]


# Guest Accounts (see CONTEXT.md: Guest Account; ADR 0065; RHA-133) get an allow-list rather than a
# deny-list, so a page added later stays closed to guests until someone decides it shouldn't be.
# What a guest sees is still narrowed to its keeper's records by web/ownership.py.
_GUEST_PAGES = [re.compile(pattern) for pattern in (
    r"/", r"/admin/enclosures", r"/admin/enclosures/\d+", r"/admin/enclosures/\d+/(data|graphs)",
    r"/admin/enclosures/\d+/care-events/[a-z_]+",
    r"/admin/animals/\d+", r"/admin/animals/\d+/log/condition", r"/admin/animals/\d+/log/metric/[a-z_]+",
    r"/admin/sensors/\d+/readings/[a-z_]+",
    r"/admin/plugs/\d+/status", r"/admin/plugs/\d+/telemetry/[a-z_]+",
    r"/admin/rooms/\d+", r"/admin/rooms/\d+/(data|graphs)",
    r"/account", r"/settings", r"/help", r"/help/[a-z0-9-]+", r"/guide", r"/about",
)]
# Every guest, Read-only or not: its own Theme, and logging out.
_GUEST_ACCOUNT_ACTIONS = [re.compile(pattern) for pattern in (r"/account/theme", r"/logout")]
# An Editable guest also logs what a caretaker needs. Correcting or deleting an entry is further
# limited to the guest's own entries (web/ownership.py's require_entry).
_GUEST_LOG_ACTIONS = [re.compile(pattern) for pattern in (
    r"/admin/enclosures/\d+/care-events/(feeding|watering|spot_clean|deep_clean)",
    r"/admin/enclosures/\d+/care-events/(feeding|watering|spot_clean|deep_clean)/entries",
    r"/admin/enclosures/\d+/notes", r"/admin/enclosures/\d+/notes/\d+/delete",
    r"/admin/enclosures/\d+/plant-health",
    r"/admin/animals/\d+/log-(weight|length|count|condition|shed)",
    r"/admin/animals/\d+/log/condition/entries", r"/admin/animals/\d+/log/metric/[a-z_]+/entries",
    r"/admin/sensors/\d+/readings", r"/sensors/\d+/readings", r"/admin/sensors/\d+/readings/[a-z_]+/entries",
)]


def guest_allowed(user: dict, method: str, path: str) -> bool:
    if method in ("GET", "HEAD"):
        return any(p.fullmatch(path) for p in _GUEST_PAGES)
    if method != "POST":
        return False
    if any(p.fullmatch(path) for p in _GUEST_ACCOUNT_ACTIONS):
        return True
    return user["guest_mode"] == "editable" and any(p.fullmatch(path) for p in _GUEST_LOG_ACTIONS)


def is_guest(request: Request | None) -> bool:
    """Jinja global too (web/theme.py), so pages hide what a guest can't use."""
    user = getattr(getattr(request, "state", None), "user", None) if request is not None else None
    return user is not None and user["role"] == "guest"


def can_edit(request: Request | None) -> bool:
    """Whether the viewer may change things beyond logging: the Admin or a Keeper. Jinja global."""
    return not is_guest(request)


def can_log(request: Request | None) -> bool:
    """Whether the viewer may log care, notes and readings: anyone but a Read-only guest. Jinja
    global."""
    user = getattr(getattr(request, "state", None), "user", None) if request is not None else None
    return user is None or user["role"] != "guest" or user["guest_mode"] == "editable"


def is_admin_only(method: str, path: str) -> bool:
    if path.startswith(ADMIN_ONLY_PREFIXES):
        return True
    return any(method == m and pattern.fullmatch(path) for m, pattern in ADMIN_ONLY_ROUTES)


def is_admin(request: Request | None) -> bool:
    """True when the request's logged-in user is the Admin. Also a Jinja global (installed by
    web/theme.py's install()), so templates hide what a Keeper can't use."""
    user = getattr(getattr(request, "state", None), "user", None) if request is not None else None
    return user is not None and user["role"] == "admin"


def require_admin(request: Request) -> None:
    """Per-route Admin check, for rules that depend on more than the path (e.g. a Plug submitted
    with a Room as its parent) or for defense in depth."""
    if not is_admin(request):
        raise HTTPException(status_code=403, detail="Admin only.")


def set_session_cookie(response, request: Request, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE_NAME, token,
        max_age=SESSION_COOKIE_MAX_AGE_SECONDS,
        httponly=True, samesite="lax", secure=(request.url.scheme == "https"),
    )


def clear_session_cookie(response) -> None:
    response.delete_cookie(SESSION_COOKIE_NAME)


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path

        if path in _PUBLIC_EXACT or path.startswith(_PUBLIC_PREFIXES):
            return await call_next(request)

        if not q.has_any_admin():
            if path != _SETUP_ADMIN_PATH:
                return RedirectResponse(url=_SETUP_ADMIN_PATH, status_code=303)
            return await call_next(request)

        token = request.cookies.get(SESSION_COOKIE_NAME)
        user = q.get_session_user(token) if token else None
        if user is None:
            if request.method == "GET":
                return RedirectResponse(url=f"/login?next={path}", status_code=303)
            return RedirectResponse(url="/login", status_code=303)

        if user["role"] == "guest" and not guest_allowed(user, request.method, path):
            return PlainTextResponse("Not available to a Guest Account.", status_code=403)

        if user["role"] != "admin" and is_admin_only(request.method, path):
            # A plain Response, not raise HTTPException: this middleware sits outside Starlette's
            # ExceptionMiddleware in the stack, so an HTTPException raised here would be caught
            # only by ServerErrorMiddleware (a generic 500), not turned into a real 403.
            return PlainTextResponse("Admin only.", status_code=403)

        request.state.user = user
        # Record ownership (web/ownership.py; ADR 0065): a Keeper gets "not found" for any record
        # in the address that isn't theirs, the same answer as for one that doesn't exist; the
        # Admin's changes to another keeper's records go in the Audit Log.
        token = ownership.set_viewer(user)
        try:
            if user["role"] != "admin":
                if ownership.check_request(path, request.query_params) is not None:
                    return PlainTextResponse("Not found.", status_code=404)
            elif request.method == "POST":
                other = ownership.others_record(path)
                if other is not None:
                    kind, record_id, owners = other
                    q.log_audit("admin_changed_keeper_record", actor_user_id=user["id"],
                                detail=f"{path} ({kind} {record_id}, owner {', '.join(map(str, sorted(owners)))})")
            return await call_next(request)
        finally:
            ownership.reset_viewer(token)
