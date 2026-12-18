"""Record ownership — who owns what, and what the logged-in user may see (see CONTEXT.md:
Enclosure (Owner), Role, Room; ADR 0065; RHA-132).

Every Enclosure has one Owner (`enclosure.owner_user_id`). Its Animals, Plants, Notes, Care Events
and Sensors belong to the same Owner through it; a Plug or Plug Group belongs to the Owner of the
Enclosures it serves (they always share one). Rooms, and the Sensors and Plugs a Room owns, are the
Admin's; a Keeper sees a Room read-only when it holds at least one of their own Enclosures.

The Admin sees everything. A Keeper sees only their own records: AuthMiddleware sets the viewer
for each request (set_viewer), checks any record named in the address (check_path), and list
queries narrow themselves with keeper_scope()/scope_sql(). With no viewer set — Ingest, alerts,
the tray, tests calling a query directly — nothing is narrowed.
"""
from __future__ import annotations

import re
import sys
from contextvars import ContextVar
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import HTTPException

from db.db import get_connection

_viewer: ContextVar[dict | None] = ContextVar("viewer", default=None)


def set_viewer(user: dict | None):
    return _viewer.set(dict(user) if user is not None else None)


def reset_viewer(token) -> None:
    _viewer.reset(token)


def current_user() -> dict | None:
    return _viewer.get()


def current_user_id() -> int | None:
    user = _viewer.get()
    return user["id"] if user else None


# How an entry is being logged: None for the app itself, "assistant" while Ingest applies an event
# the Husbandry Assistant wrote with someone's Assistant Key (ADR 0069). Stored as logged_via.
_via: ContextVar[str | None] = ContextVar("logged_via", default=None)


def set_logged_via(via: str | None):
    return _via.set(via)


def reset_logged_via(token) -> None:
    _via.reset(token)


def current_logged_via() -> str | None:
    return _via.get()


def keeper_scope() -> int | None:
    """The user id to narrow by when the viewer is not the Admin; None means "see everything"
    (the Admin, or no request at all). A Guest Account sees its keeper's records, so it narrows by
    that keeper, even when the keeper is the Admin (RHA-133)."""
    user = _viewer.get()
    if user is None:
        return None
    if user["role"] == "guest":
        return user["guest_of_user_id"]
    if user["role"] == "admin":
        return None
    return user["id"]


def scope_sql(enclosure_alias: str = "e") -> tuple[str, tuple]:
    """An " AND <alias>.owner_user_id = ?" clause (and its parameter) for the current viewer, or
    nothing for the Admin."""
    scope = keeper_scope()
    if scope is None:
        return "", ()
    return f" AND {enclosure_alias}.owner_user_id = ?", (scope,)


# ---- Who owns a record ---------------------------------------------------------------------------
# Each returns the set of Owner ids behind a record (normally one), or None when the record doesn't
# exist. A Room-owned record (a Room, its Sensors and Plugs) returns the Owners of the Enclosures in
# that Room instead, with room=True: it belongs to the Admin, but every keeper in it may view it.

def _owners(conn, sql: str, params: tuple) -> set[int]:
    return {row[0] for row in conn.execute(sql, params) if row[0] is not None}


def _room_owners(conn, room_id: int) -> set[int]:
    return _owners(conn, "SELECT owner_user_id FROM enclosure WHERE room_id = ?", (room_id,))


def owners_of(kind: str, record_id: int) -> tuple[set[int], bool] | None:
    with get_connection() as conn:
        if kind == "enclosure":
            row = conn.execute("SELECT owner_user_id FROM enclosure WHERE id = ?", (record_id,)).fetchone()
            return None if row is None else ({row[0]} - {None}, False)
        if kind == "animal":
            row = conn.execute(
                "SELECT e.owner_user_id FROM animal a JOIN enclosure e ON e.id = a.enclosure_id WHERE a.id = ?",
                (record_id,)).fetchone()
            return None if row is None else ({row[0]} - {None}, False)
        if kind == "plant":
            row = conn.execute(
                "SELECT e.owner_user_id FROM plant p JOIN enclosure e ON e.id = p.enclosure_id WHERE p.id = ?",
                (record_id,)).fetchone()
            return None if row is None else ({row[0]} - {None}, False)
        if kind == "room":
            if conn.execute("SELECT 1 FROM room WHERE id = ?", (record_id,)).fetchone() is None:
                return None
            return _room_owners(conn, record_id), True
        if kind == "sensor":
            row = conn.execute("SELECT enclosure_id, room_id FROM sensor WHERE id = ?", (record_id,)).fetchone()
            if row is None:
                return None
            if row["room_id"]:
                return _room_owners(conn, row["room_id"]), True
            return owners_of("enclosure", row["enclosure_id"])
        if kind == "plug":
            row = conn.execute("SELECT room_id FROM plug WHERE id = ?", (record_id,)).fetchone()
            if row is None:
                return None
            if row["room_id"]:
                return _room_owners(conn, row["room_id"]), True
            return _owners(conn, """SELECT e.owner_user_id FROM plug_enclosure pe
                                    JOIN enclosure e ON e.id = pe.enclosure_id WHERE pe.plug_id = ?""",
                           (record_id,)), False
        if kind == "plug_group":
            row = conn.execute("SELECT room_id FROM plug_group WHERE id = ?", (record_id,)).fetchone()
            if row is None:
                return None
            if row["room_id"]:
                return _room_owners(conn, row["room_id"]), True
            return _owners(conn, """SELECT e.owner_user_id FROM plug_group_enclosure pge
                                    JOIN enclosure e ON e.id = pge.enclosure_id WHERE pge.plug_group_id = ?""",
                           (record_id,)), False
    raise ValueError(f"Unknown record kind: {kind}")


def can_see(kind: str, record_id: int) -> bool:
    found = owners_of(kind, record_id)
    if found is None:
        return False
    scope = keeper_scope()
    if scope is None:
        return True
    owners, _room = found
    return scope in owners


def require_visible(kind: str, record_id: int | str | None) -> None:
    """404 unless the viewer may see this record — the same answer whether it's someone else's or
    doesn't exist, so ids can't be probed. A blank id passes (the field was optional)."""
    if record_id in (None, ""):
        return
    if not can_see(kind, int(record_id)):
        raise HTTPException(status_code=404, detail="Not found.")


def require_same_owner(enclosure_ids: list[int]) -> None:
    """A Plug or Plug Group can only span Enclosures with one Owner (CONTEXT.md: Plug)."""
    for enclosure_id in enclosure_ids:
        require_visible("enclosure", enclosure_id)
    if len(enclosure_ids) < 2:
        return
    with get_connection() as conn:
        placeholders = ",".join("?" * len(enclosure_ids))
        owners = {row[0] for row in conn.execute(
            f"SELECT owner_user_id FROM enclosure WHERE id IN ({placeholders})", tuple(enclosure_ids))}
    if len(owners) > 1:
        raise ValueError("A Plug can only serve Enclosures with the same Owner. "
                         "Put a Plug two keepers share on their Room instead.")


def entry_belongs(table: str, entry_id: int | str, parent_column: str, parent_id: int) -> bool:
    """Whether a logged entry (a Reading, Care Event, Animal Log row) sits under the parent named
    in the address — so a form can't edit another record's entry by its bare id."""
    if table not in ("sensor_reading", "care_event", "animal_log", "enclosure_note") or parent_column not in (
            "sensor_id", "enclosure_id", "animal_id"):
        raise ValueError("Unsupported entry table.")
    with get_connection() as conn:
        row = conn.execute(f"SELECT logged_by_user_id FROM {table} WHERE id = ? AND {parent_column} = ?",
                           (int(entry_id), parent_id)).fetchone()
    if row is None:
        return False
    # A guest corrects or deletes only entries it logged itself (CONTEXT.md: Guest Account).
    user = _viewer.get()
    if user is not None and user["role"] == "guest":
        return row[0] == user["id"]
    return True


def require_entry(table: str, entry_id: int | str | None, parent_column: str, parent_id: int) -> None:
    if entry_id in (None, ""):
        return
    if not entry_belongs(table, entry_id, parent_column, parent_id):
        raise HTTPException(status_code=404, detail="Not found.")


# ---- Records named in the address -------------------------------------------------------------
# (path pattern, record kind). The first number in the path is the record's id.
_PATH_RECORDS = [(re.compile(pattern), kind) for pattern, kind in (
    (r"/admin/enclosures/(\d+)(/.*)?", "enclosure"),
    (r"/enclosures/(\d+)(/.*)?", "enclosure"),
    (r"/add-pet/enclosures/(\d+)(/.*)?", "enclosure"),
    (r"/backfill/enclosures/(\d+)(/.*)?", "enclosure"),
    (r"/admin/animals/(\d+)(/.*)?", "animal"),
    (r"/admin/plants/(\d+)(/.*)?", "plant"),
    (r"/admin/sensors/(\d+)(/.*)?", "sensor"),
    (r"/admin/room-sensors/(\d+)(/.*)?", "sensor"),
    (r"/sensors/(\d+)(/.*)?", "sensor"),
    (r"/admin/plugs/(\d+)(/.*)?", "plug"),
    (r"/admin/plug-groups/(\d+)(/.*)?", "plug_group"),
    (r"/admin/rooms/(\d+)(/.*)?", "room"),
    (r"/rooms/(\d+)(/.*)?", "room"),
)]

# Query-string ids some pages take (wizard pickers): checked the same way.
_QUERY_RECORDS = (("enclosure_id", "enclosure"), ("animal_id", "animal"))


def record_in_path(path: str) -> tuple[str, int] | None:
    for pattern, kind in _PATH_RECORDS:
        match = pattern.fullmatch(path)
        if match:
            return kind, int(match.group(1))
    return None


def check_request(path: str, query_params) -> tuple[str, int] | None:
    """Returns the (kind, id) of the first record the request names that the viewer may not see,
    or None when everything it names is visible."""
    named = record_in_path(path)
    if named and not can_see(*named):
        return named
    for param, kind in _QUERY_RECORDS:
        value = query_params.get(param)
        if value and value.isdigit() and not can_see(kind, int(value)):
            return kind, int(value)
    return None


def others_record(path: str) -> tuple[str, int, set[int]] | None:
    """For the Admin's audit trail: the record a request names, when it belongs to a keeper other
    than the Admin (Room-owned records are the Admin's own, so they never count)."""
    named = record_in_path(path)
    user_id = current_user_id()
    if named is None or user_id is None:
        return None
    found = owners_of(*named)
    if found is None:
        return None
    owners, room = found
    if room or not owners or owners == {user_id}:
        return None
    return named[0], named[1], owners


def default_owner_id(conn) -> int | None:
    """The Owner for a newly created Enclosure: whoever is making it, or the Admin when no one is
    logged in (Setup tools, tests); None only before the first Admin exists."""
    user_id = current_user_id()
    if user_id is not None:
        return user_id
    row = conn.execute("SELECT id FROM user WHERE role = 'admin' AND is_active = 1 ORDER BY id LIMIT 1").fetchone()
    return row[0] if row else None


def visible_scope(conn) -> tuple[set[int], set[int]] | None:
    """(the viewer's own Enclosure ids, the Room ids holding one of them) for a Keeper; None for
    the Admin or no request, meaning nothing is narrowed. For list queries that filter in Python."""
    scope = keeper_scope()
    if scope is None:
        return None
    rows = conn.execute("SELECT id, room_id FROM enclosure WHERE owner_user_id = ?", (scope,)).fetchall()
    return {row[0] for row in rows}, {row[1] for row in rows if row[1] is not None}


def logged_by_sql(alias: str, enclosure_id_expr: str) -> str:
    """A SELECT column, `logged_by`: the username of whoever logged the entry, but only when that
    isn't the Enclosure's Owner (e.g. the Admin logging on a keeper's record), so a page shows
    "by Sam" just where it tells you something. An entry the Husbandry Assistant logged always
    says so, "Sam via AI Assistant", even on the Owner's own record (ADR 0069). NULL for entries
    logged before RHA-132."""
    username = f"(SELECT username FROM user WHERE id = {alias}.logged_by_user_id)"
    return (f"CASE WHEN {alias}.logged_via = 'assistant' "
            f"THEN COALESCE({username}, 'someone') || ' via AI Assistant' "
            f"WHEN {alias}.logged_by_user_id IS NOT "
            f"(SELECT owner_user_id FROM enclosure WHERE id = {enclosure_id_expr}) "
            f"THEN {username} END AS logged_by")
