"""Write/CRUD access backing the admin UI — the browser-based counterpart to tools/register_device.py.
Both talk to the same tables; nothing here changes the schema or the CLI tool, which stays useful
for scripting/bulk setup.
"""
from __future__ import annotations

import sys
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from active_plugins import is_plugin_active
from db.db import get_connection
from plugins.govee_ble import identity as govee_identity
from plugins.kasa_lan import identity as kasa_identity
from plugins.tuya_lan import identity as tuya_identity
from schemas import enclosure_types as et
from web import genetics_queries as genq
from web import lineage_queries as linq
from web import image_storage as img
from web.outbox import write_command
from web.heat_source import guess_heat_source
from web.ownership import (current_logged_via, current_user_id, default_owner_id, logged_by_sql, scope_sql,
                           visible_scope)
from web.status import nearest_target_time
from web.queries import (
    ANIMAL_CONDITION_LABELS, ANIMAL_CONDITIONS, ANIMAL_SEXES, CARE_EVENT_KINDS, FEEDING_RESULT_LABELS, FEEDING_RESULTS,
    PREY_STATE_LABELS, PREY_STATES, SHED_COMPLETENESS, SHED_COMPLETENESS_LABELS, SHED_STUCK_LOCATION_LABELS,
    _latest_reading, _normalize_datetime_local, _sparklines, days_since, get_latest_feeding_detail_any,
    log_care_event,
)


def _decode_sensor(row_dict: dict) -> dict:
    """Backfills the legacy `mac_address` key onto a sensor row dict from its Plugin/External ID
    (see CONTEXT.md: Plugin, External ID; ADR 0013) — every existing template/route keeps reading
    the field name it already expects. Govee is the only Smart Sensor Plugin this build supports,
    so External ID *is* the MAC address for every Smart Sensor row today."""
    row_dict["mac_address"] = row_dict.get("external_id")
    return row_dict


def _decode_plug(row_dict: dict) -> dict:
    """Backfills the legacy tuya_device_id/tuya_local_key/tuya_ip_address/switch_dps_key keys onto
    a plug row dict from its Plugin/External ID/Plugin Config (see CONTEXT.md: Plugin, External ID,
    Plugin Config; ADR 0013) — every existing template/route keeps reading the field names it
    already expects."""
    if row_dict.get("plugin") == tuya_identity.PLUGIN_NAME and row_dict.get("external_id"):
        device_id, dps_key = tuya_identity.decode_external_id(row_dict["external_id"])
        config = tuya_identity.unpack_config(row_dict.get("plugin_config"))
        row_dict["tuya_device_id"] = device_id
        row_dict["switch_dps_key"] = dps_key
        row_dict["tuya_local_key"] = config["local_key"]
        row_dict["tuya_ip_address"] = config["ip_address"]
    else:
        row_dict["tuya_device_id"] = None
        row_dict["tuya_local_key"] = None
        row_dict["tuya_ip_address"] = None
        row_dict["switch_dps_key"] = "1"
    # Plug type on the Add/Edit Plug forms (ADR 0062): which device Plugin a Smart Plug uses, plus
    # kasa_lan's own fields, decoded the same way as the tuya_* keys above.
    row_dict["plug_plugin"] = row_dict.get("plugin") or tuya_identity.PLUGIN_NAME
    if row_dict.get("plugin") == kasa_identity.PLUGIN_NAME and row_dict.get("external_id"):
        mac, outlet = kasa_identity.decode_external_id(row_dict["external_id"])
        row_dict["kasa_mac"] = mac
        row_dict["kasa_outlet"] = str(outlet) if outlet else ""
        row_dict["kasa_host"] = kasa_identity.unpack_config(row_dict.get("plugin_config"))["host"] or ""
    else:
        row_dict["kasa_mac"] = row_dict["kasa_outlet"] = row_dict["kasa_host"] = ""
    return row_dict


def _encode_sensor_identity(tracking_mode: str, mac_address: str | None) -> tuple[str | None, str | None]:
    """See CONTEXT.md: Plugin, External ID; ADR 0013. Govee is the only Smart Sensor Plugin this
    build supports — a future second Sensor Plugin would need its own Admin form/field, same as
    Tuya and Govee already have distinct ones, but wouldn't need another schema change."""
    if tracking_mode != "smart" or not mac_address:
        return None, None
    return govee_identity.PLUGIN_NAME, govee_identity.encode_external_id(mac_address)


PLUG_PLUGINS = (tuya_identity.PLUGIN_NAME, kasa_identity.PLUGIN_NAME)


def _encode_plug_identity(tracking_mode: str, tuya_device_id: str | None, tuya_local_key: str | None,
                           tuya_ip_address: str | None, switch_dps_key: str | None,
                           plugin: str = tuya_identity.PLUGIN_NAME, kasa_mac: str | None = None,
                           kasa_outlet: str | None = None,
                           kasa_host: str | None = None) -> tuple[str | None, str | None, str | None]:
    """See CONTEXT.md: Plugin, External ID, Plugin Config; ADR 0013. plugin picks which device
    Plugin a Smart Plug belongs to (ADR 0062); each encodes its own External ID."""
    if tracking_mode != "smart":
        return None, None, None
    if plugin == kasa_identity.PLUGIN_NAME:
        if not (kasa_mac or "").strip():
            raise ValueError("A Kasa/Tapo Plug needs its MAC address. Use Discover Devices to fill it in.")
        external_id = kasa_identity.encode_external_id(kasa_mac, (kasa_outlet or "").strip() or None)
        return kasa_identity.PLUGIN_NAME, external_id, kasa_identity.pack_config(kasa_host)
    if plugin != tuya_identity.PLUGIN_NAME:
        raise ValueError(f"Unknown plug type: {plugin!r}")
    if not tuya_device_id:
        return None, None, None
    external_id = tuya_identity.encode_external_id(tuya_device_id, switch_dps_key)
    plugin_config = tuya_identity.pack_config(tuya_local_key, tuya_ip_address)
    return tuya_identity.PLUGIN_NAME, external_id, plugin_config


def _check_external_id_available(conn, plugin: str | None, external_id: str | None,
                                  exclude_plug_id: int | None = None) -> None:
    """Raises a friendly ValueError instead of letting plug's UNIQUE(plugin, external_id) constraint
    fail as a raw sqlite3.IntegrityError (500 Internal Server Error) — same device_id/switch_dps_key
    combination can't back two Plug rows at once (see CONTEXT.md: External ID). The common real
    trigger: a multi-outlet strip's DPS key already claimed by an existing standalone Plug — the fix
    is attaching that existing Plug via set_plug_group(), not creating a second row for it."""
    if plugin is None or external_id is None:
        return
    query = "SELECT id, label FROM plug WHERE plugin = ? AND external_id = ?"
    params: tuple = (plugin, external_id)
    if exclude_plug_id is not None:
        query += " AND id != ?"
        params += (exclude_plug_id,)
    existing = conn.execute(query, params).fetchone()
    if existing is not None:
        raise ValueError(
            f"That device (and outlet) is already registered as Plug {existing['label']!r} "
            f"(id {existing['id']}) — edit that existing Plug instead of creating a new one for it."
        )


def is_fresh_install() -> bool:
    """True only when the database has zero Rooms and zero Enclosures — the Setup Wizard's trigger
    condition (see CONTEXT.md: Setup Wizard; ADR 0031). No persistent "dismissed" flag: a user who
    deliberately deletes every Room and Enclosure later will see the Wizard again."""
    with get_connection() as conn:
        (room_count,) = conn.execute("SELECT COUNT(*) FROM room").fetchone()
        (enclosure_count,) = conn.execute("SELECT COUNT(*) FROM enclosure").fetchone()
    return room_count == 0 and enclosure_count == 0


def list_enclosures() -> list[dict]:
    """The viewer's Enclosures: every one for the Admin, only their own for a Keeper (see
    web/ownership.py). Each row carries owner_name for the Admin's Owner column."""
    clause, params = scope_sql("e")
    with get_connection() as conn:
        return [dict(row) for row in conn.execute(
            f"""SELECT e.*, u.username AS owner_name FROM enclosure e
                LEFT JOIN user u ON u.id = e.owner_user_id WHERE 1 = 1{clause} ORDER BY e.name""",
            params)]


def get_enclosure(enclosure_id: int) -> dict | None:
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM enclosure WHERE id = ?", (enclosure_id,)).fetchone()
        if row is None:
            return None
        enclosure = dict(row)
        enclosure["animals"] = [dict(r) for r in conn.execute("SELECT * FROM animal WHERE enclosure_id = ? ORDER BY name", (enclosure_id,))]
        # Quick Log popup (see CONTEXT.md: Quick Log) — each Animal's own Animal Log/Shed Log
        # history, the same lookups admin_edit_animal() already does for the Animal's own Edit
        # page, so the popup can show it without a second request.
        for animal in enclosure["animals"]:
            animal["logs"] = list_animal_logs(animal["id"])
            animal["shed_logs"] = list_shed_logs(animal["id"])
            # Genetics and Morph in standard notation (see CONTEXT.md: Genetics; RHA-105), None
            # when they don't apply to this Animal.
            animal["genetics_line"] = genq.genetics_line(animal)
            # Lineages that will keep a snapshot of it if it is removed (RHA-108).
            animal["lineages_linking"] = linq.lineages_linking(animal["id"])
        # Recent Activity (see CONTEXT.md: Recent Activity; grill-me decision) — the Animals card's
        # quick-view strip, merged across every Animal in this Enclosure.
        enclosure["activity"] = list_enclosure_activity(enclosure_id)
        enclosure["sensors"] = [_decode_sensor(dict(r)) for r in conn.execute("SELECT * FROM sensor WHERE enclosure_id = ? ORDER BY label", (enclosure_id,))]
        # Current Reading — same "what's actually happening right now" info the Dashboard already
        # shows for this Enclosure's Sensors, and Room Sensors already get on their own Admin page
        # (get_room() below); this page just didn't fetch it before.
        for sensor in enclosure["sensors"]:
            # Each metric's own newest value — see web/queries.py's _latest_reading (CONTEXT.md: Reading).
            sensor["latest_reading"] = _latest_reading(conn, sensor)
            sensor["sparklines"] = _sparklines(conn, sensor, sensor["latest_reading"])
        enclosure["plugs"] = [_decode_plug(dict(r)) for r in conn.execute(
            """SELECT p.* FROM plug p JOIN plug_enclosure pe ON pe.plug_id = p.id
               WHERE pe.enclosure_id = ? ORDER BY p.label""",
            (enclosure_id,),
        )]
        for plug in enclosure["plugs"]:
            _attach_schedule(conn, plug)
            plug["last_command"] = _command_status(conn, plug)
            plug["current_status"] = _current_plug_status(conn, plug)
            # "everything on one switch" — see CONTEXT.md: Plug, ADR 0006. Names the *other*
            # Enclosures sharing this Plug, so it's obvious here it's not exclusive to this one.
            plug["shared_with"] = [r["name"] for r in conn.execute(
                """SELECT e.name FROM enclosure e JOIN plug_enclosure pe ON pe.enclosure_id = e.id
                   WHERE pe.plug_id = ? AND pe.enclosure_id != ? ORDER BY e.name""",
                (plug["id"], enclosure_id),
            )]

        enclosure["care"] = {}
        for kind in CARE_EVENT_KINDS:
            latest = conn.execute(
                """SELECT occurred_at FROM care_event
                   WHERE enclosure_id = ? AND kind = ? ORDER BY occurred_at DESC LIMIT 1""",
                (enclosure_id, kind),
            ).fetchone()
            occurred_at = latest["occurred_at"] if latest else None
            enclosure["care"][kind] = {"occurred_at": occurred_at, "days_since": days_since(occurred_at)}
        # Log Feeding Dialog defaults (see CONTEXT.md: Log Feeding Dialog; ADR 0043) — one entry
        # per Who ("" = whole enclosure, else str(animal_id)), computed once here rather than
        # fetched live each time the dialog's Who field changes, since Enclosures here hold few
        # Animals. "last_detail" is the single most recent Feeding regardless of Who (whole-
        # enclosure or Spot-feed alike) — the Feeding row's own "Last fed" preview cares about
        # whichever Feeding actually happened most recently, not just the whole-enclosure one.
        feeding_defaults_by_who = {"": get_last_feeding_detail(enclosure_id)}
        for animal in enclosure["animals"]:
            feeding_defaults_by_who[str(animal["id"])] = get_last_feeding_detail(enclosure_id, animal["id"])
        enclosure["care"]["feeding"]["last_detail"] = get_latest_feeding_detail_any(enclosure_id)
        enclosure["care"]["feeding"]["defaults_by_who"] = feeding_defaults_by_who

        # Plant / Plant Health (see CONTEXT.md: Plant, Plant Health) — only ever populated for a
        # Bioactive Enclosure in practice (create_plant enforces it), but harmless to fetch
        # regardless so a page just shows empty lists rather than needing a special case here.
        enclosure["plants"] = [dict(r) for r in conn.execute(
            "SELECT * FROM plant WHERE enclosure_id = ? ORDER BY name", (enclosure_id,)
        )]
        enclosure["plant_health_log"] = [dict(r) for r in conn.execute(
            """SELECT phl.*, p.name AS plant_name FROM plant_health_log phl
               LEFT JOIN plant p ON p.id = phl.plant_id
               WHERE phl.enclosure_id = ? ORDER BY phl.occurred_at DESC LIMIT 10""",
            (enclosure_id,),
        )]

        # Enclosure Notes (see CONTEXT.md: Enclosure Note; RHA-116) — full history, newest first;
        # the template shows the first ENCLOSURE_NOTES_VISIBLE and tucks the rest behind "Show all".
        enclosure["notes"] = [dict(r) for r in conn.execute(
            f"""SELECT n.*, {logged_by_sql("n", "n.enclosure_id")} FROM enclosure_note n
                WHERE n.enclosure_id = ? ORDER BY n.occurred_at DESC, n.id DESC""",
            (enclosure_id,),
        )]

        return enclosure


def record_care_nags(enclosure_id: int) -> None:
    """Care Setup Prompt bookkeeping (see CONTEXT.md: Care Setup Prompt, Care Interval; ADR 0040) —
    called once per GET of the Enclosure's own Admin page, the only place the prompt appears. For
    each Care kind still unlogged, bumps its nag count at most once per calendar day (dedupe via
    *_nag_last_date) so repeat visits in one sitting don't inflate it. For a kind that already has
    real data, clears any stale nag state instead, so a future revert to no-data (every entry later
    deleted) starts the grace period fresh rather than reading an old count."""
    today = date.today().isoformat()
    with get_connection() as conn:
        for kind in CARE_EVENT_KINDS:
            has_data = conn.execute(
                "SELECT 1 FROM care_event WHERE enclosure_id = ? AND kind = ? LIMIT 1",
                (enclosure_id, kind),
            ).fetchone() is not None
            if has_data:
                conn.execute(
                    f"UPDATE enclosure SET {kind}_nag_count = 0, {kind}_nag_last_date = NULL "
                    f"WHERE id = ? AND {kind}_nag_count != 0",
                    (enclosure_id,),
                )
                continue
            last_date = conn.execute(
                f"SELECT {kind}_nag_last_date FROM enclosure WHERE id = ?", (enclosure_id,)
            ).fetchone()[0]
            if last_date == today:
                continue
            conn.execute(
                f"UPDATE enclosure SET {kind}_nag_count = {kind}_nag_count + 1, "
                f"{kind}_nag_last_date = ? WHERE id = ?",
                (today, enclosure_id),
            )


def start_care_events_from_today(enclosure_id: int) -> list[str]:
    """Care Setup Prompt's "Start from Today" (see CONTEXT.md) — logs today for every currently-
    unlogged Care kind on this Enclosure; a kind that already has history is left untouched. Returns
    the kinds actually logged."""
    with get_connection() as conn:
        unlogged = [
            kind for kind in CARE_EVENT_KINDS
            if conn.execute(
                "SELECT 1 FROM care_event WHERE enclosure_id = ? AND kind = ? LIMIT 1", (enclosure_id, kind)
            ).fetchone() is None
        ]
    for kind in unlogged:
        log_care_event(enclosure_id, kind)
    return unlogged


def get_last_feeding_detail(enclosure_id: int, animal_id: int | None = None) -> dict | None:
    """The most recent Feeding's detail for this Enclosure — or, for a Spot-feed, this one Animal
    specifically — used both to prefill the Advanced form's defaults and to auto-copy for the
    Today/Yesterday/2-days-ago quick-log buttons (see CONTEXT.md: Feeding Detail; RHA-91).
    animal_id=None matches the ordinary whole-Enclosure case the same way care_event.animal_id
    itself does — an enclosure-wide Feeding never mixes with a specific Animal's Spot-feed history
    here, same scoping care_event already applies."""
    with get_connection() as conn:
        row = conn.execute(
            """SELECT fd.* FROM feeding_detail fd JOIN care_event ce ON ce.id = fd.care_event_id
               WHERE ce.enclosure_id = ? AND ce.kind = 'feeding'
               AND ((? IS NULL AND ce.animal_id IS NULL) OR ce.animal_id = ?)
               ORDER BY ce.occurred_at DESC LIMIT 1""",
            (enclosure_id, animal_id, animal_id),
        ).fetchone()
        return dict(row) if row else None


def list_recent_foods(enclosure_id: int, limit: int = 8) -> list[str]:
    """Distinct recent `food` values logged for this Enclosure's Feedings, newest first — feeds the
    Advanced form's autocomplete <datalist> (see CONTEXT.md: Feeding Detail), since the same food
    tends to repeat across Feedings."""
    with get_connection() as conn:
        rows = conn.execute(
            """SELECT fd.food, MAX(ce.occurred_at) AS last_occurred_at
               FROM feeding_detail fd JOIN care_event ce ON ce.id = fd.care_event_id
               WHERE ce.enclosure_id = ? AND fd.food IS NOT NULL AND fd.food != ''
               GROUP BY fd.food ORDER BY last_occurred_at DESC LIMIT ?""",
            (enclosure_id, limit),
        ).fetchall()
        return [row["food"] for row in rows]


def log_feeding(enclosure_id: int, note: str | None = None, occurred_at: str | None = None,
                 animal_id: int | None = None, food: str | None = None, count: int | None = None,
                 prey_state: str | None = None, result: str = "accepted") -> None:
    """Logs a Feeding Care Event and its Feeding Detail together (see CONTEXT.md: Feeding Detail;
    RHA-91) — the care_event row keeps Feeding's existing Care Interval/staleness/nag tracking
    unchanged; feeding_detail carries the richer fields care_event never had room for. Always
    writes a feeding_detail row, even for a bare repeat, so get_last_feeding_detail() always has
    the real most-recent Feeding to chain from rather than skipping back to an older one."""
    if prey_state is not None and prey_state not in PREY_STATES:
        raise ValueError(f"Unknown prey state: {prey_state!r}")
    if result not in FEEDING_RESULTS:
        raise ValueError(f"Unknown Feeding result: {result!r}")
    care_event_id = log_care_event(enclosure_id, "feeding", note, occurred_at, animal_id)
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO feeding_detail (care_event_id, food, count, prey_state, result) VALUES (?, ?, ?, ?, ?)",
            (care_event_id, food or None, count, prey_state, result),
        )


def create_plant(enclosure_id: int, name: str, species: str | None) -> None:
    """See CONTEXT.md: Plant. Only meaningful on a Bioactive Enclosure — enforced here, not in the
    schema, same pattern as this file's other cross-row invariants (e.g. Manual Sensor's Target
    Range requirement)."""
    with get_connection() as conn:
        row = conn.execute("SELECT bioactive FROM enclosure WHERE id = ?", (enclosure_id,)).fetchone()
        if row is None or not row["bioactive"]:
            raise ValueError("Only a Bioactive Enclosure can have Plants — check Bioactive in Enclosure Settings first.")
        conn.execute(
            "INSERT INTO plant (enclosure_id, name, species) VALUES (?, ?, ?)",
            (enclosure_id, name, species or None),
        )


def delete_plant(plant_id: int) -> None:
    with get_connection() as conn:
        conn.execute("DELETE FROM plant WHERE id = ?", (plant_id,))


def log_plant_health(enclosure_id: int, note: str, plant_id: int | None = None,
                      occurred_at: str | None = None) -> None:
    """See CONTEXT.md: Plant Health. plant_id None means an Enclosure-wide observation rather than
    one specific Plant — backdatable like a Care Event, but kept in its own table (see
    db/schema.sql's comment on plant_health_log for why)."""
    if not note or not note.strip():
        raise ValueError("Enter a note describing what you observed.")
    occurred_at = _normalize_datetime_local(occurred_at)
    with get_connection() as conn:
        conn.execute(
            """INSERT INTO plant_health_log (enclosure_id, plant_id, note, occurred_at, logged_by_user_id)
               VALUES (?, ?, ?, ?, ?)""",
            (enclosure_id, plant_id, note, occurred_at, current_user_id()),
        )


def log_enclosure_note(enclosure_id: int, note: str, occurred_at: str | None = None) -> None:
    """See CONTEXT.md: Enclosure Note. Backdatable like Plant Health (blank occurred_at = now)."""
    if not note or not note.strip():
        raise ValueError("Enter a note.")
    occurred_at = _normalize_datetime_local(occurred_at)
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO enclosure_note (enclosure_id, note, occurred_at, logged_by_user_id, logged_via) "
            "VALUES (?, ?, ?, ?, ?)",
            (enclosure_id, note.strip(), occurred_at, current_user_id(), current_logged_via()),
        )


def delete_enclosure_note(note_id: int, enclosure_id: int) -> None:
    """Scoped to enclosure_id too, so a stale or hand-edited form can't delete another
    Enclosure's note."""
    with get_connection() as conn:
        conn.execute("DELETE FROM enclosure_note WHERE id = ? AND enclosure_id = ?", (note_id, enclosure_id))


def _validate_enclosure_type(enclosure_type: str) -> None:
    if enclosure_type not in et.ENCLOSURE_TYPES:
        raise ValueError(f"Unknown Enclosure Type: {enclosure_type!r}")


def create_enclosure(name: str, enclosure_type: str, bioactive: bool, feeding: int, watering: int,
                      spot: int, deep: int, show_feeding: bool = True, show_watering: bool = True,
                      show_spot_clean: bool = True, show_deep_clean: bool = True) -> int:
    # Room assignment happens as a follow-up edit (see update_enclosure), not at creation — keeps
    # this quick-create form minimal, matching how Sensor/Plug reassignment already works.
    _validate_enclosure_type(enclosure_type)
    with get_connection() as conn:
        cur = conn.execute(
            """INSERT INTO enclosure (name, enclosure_type, bioactive, feeding_interval_days, watering_interval_days,
                                       spot_clean_interval_days, deep_clean_interval_days,
                                       show_feeding_on_dashboard, show_watering_on_dashboard,
                                       show_spot_clean_on_dashboard, show_deep_clean_on_dashboard,
                                       owner_user_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (name, enclosure_type, int(bioactive), feeding, watering, spot, deep,
             int(show_feeding), int(show_watering), int(show_spot_clean), int(show_deep_clean),
             default_owner_id(conn)),
        )
        return cur.lastrowid


def set_enclosure_owner(enclosure_id: int, owner_user_id: int) -> int | None:
    """Gives an Enclosure a new Owner (see CONTEXT.md: Enclosure; ADR 0065); its Animals, Plants,
    Notes, Care Events and Sensors go with it. Returns the previous Owner's id.

    Refused when the Enclosure shares a Plug or Plug Group with another Enclosure, since a Plug can
    only serve Enclosures with one Owner: those Plugs have to be split or moved first."""
    with get_connection() as conn:
        row = conn.execute("SELECT owner_user_id FROM enclosure WHERE id = ?", (enclosure_id,)).fetchone()
        if row is None:
            raise ValueError("Enclosure not found.")
        previous = row["owner_user_id"]
        if previous == owner_user_id:
            return previous
        user = conn.execute("SELECT is_active FROM user WHERE id = ?", (owner_user_id,)).fetchone()
        if user is None or not user["is_active"]:
            raise ValueError("Pick an active account as the Owner.")
        shared = conn.execute(
            """SELECT 1 FROM plug_enclosure a JOIN plug_enclosure b
                 ON b.plug_id = a.plug_id AND b.enclosure_id != a.enclosure_id
               WHERE a.enclosure_id = ?
               UNION ALL
               SELECT 1 FROM plug_group_enclosure a JOIN plug_group_enclosure b
                 ON b.plug_group_id = a.plug_group_id AND b.enclosure_id != a.enclosure_id
               WHERE a.enclosure_id = ? LIMIT 1""",
            (enclosure_id, enclosure_id)).fetchone()
        if shared:
            raise ValueError("This Enclosure shares a Plug or Plug Group with another Enclosure. "
                             "Give that Plug only this Enclosure, or move it to their Room, before changing the Owner.")
        conn.execute("UPDATE enclosure SET owner_user_id = ? WHERE id = ?", (owner_user_id, enclosure_id))
        return previous


def update_enclosure(enclosure_id: int, name: str, enclosure_type: str, bioactive: bool, feeding: int,
                      watering: int, spot: int, deep: int,
                      room_id: int | None, fallback_sensor_id: int | None,
                      show_feeding: bool = True, show_watering: bool = True,
                      show_spot_clean: bool = True, show_deep_clean: bool = True,
                      dashboard_thumbnail_source: str = "enclosure",
                      dashboard_thumbnail_animal_id: int | None = None) -> None:
    """room_id and fallback_sensor_id see CONTEXT.md: Room, Fallback Sensor. The Admin UI only ever
    offers a Fallback Sensor dropdown scoped to the chosen Room's own Sensors and only when this
    Enclosure has none of its own, so no extra cross-check is done here — display logic (see
    web/queries.py) also always prefers an Enclosure's own Sensors over its Fallback Sensor
    regardless, so a stale fallback_sensor_id left over after adding a real Sensor is harmless.

    Changing enclosure_type doesn't retroactively clear any of this Enclosure's Sensors' now-
    inapplicable Target Range values (e.g. Saltwater -> Basic leaves salinity values sitting
    unused) — see CONTEXT.md: Enclosure Type. They're just hidden/unvalidated going forward, not
    wiped; a deliberate scope cut, not an oversight.

    show_feeding/watering/spot_clean/deep_clean are each Care kind's Dashboard visibility (see
    CONTEXT.md: Care Interval) — unlike Animal/Sensor/Plug's show_on_dashboard there's no per-row
    edit page for these, so they're saved together with the rest of this same Enclosure Settings
    form instead of through a standalone toggle endpoint.

    dashboard_thumbnail_source/dashboard_thumbnail_animal_id (see CONTEXT.md: Dashboard Thumbnail)
    pick which photo, if any, this Enclosure's own Dashboard panel shows. dashboard_thumbnail_animal_id
    is only meaningful alongside source='animal' — like Fallback Sensor, the Admin UI's dropdown
    only ever offers this Enclosure's own Animals, so no extra cross-check is done here."""
    _validate_enclosure_type(enclosure_type)
    if dashboard_thumbnail_source not in ("enclosure", "animal"):
        raise ValueError(f"Unknown Dashboard Thumbnail source: {dashboard_thumbnail_source!r}")
    if dashboard_thumbnail_source != "animal":
        dashboard_thumbnail_animal_id = None
    with get_connection() as conn:
        conn.execute(
            """UPDATE enclosure SET name = ?, enclosure_type = ?, bioactive = ?, feeding_interval_days = ?,
                                     watering_interval_days = ?, spot_clean_interval_days = ?,
                                     deep_clean_interval_days = ?, room_id = ?, fallback_sensor_id = ?,
                                     show_feeding_on_dashboard = ?, show_watering_on_dashboard = ?,
                                     show_spot_clean_on_dashboard = ?, show_deep_clean_on_dashboard = ?,
                                     dashboard_thumbnail_source = ?, dashboard_thumbnail_animal_id = ?
                                     WHERE id = ?""",
            (name, enclosure_type, int(bioactive), feeding, watering, spot, deep, room_id, fallback_sensor_id,
             int(show_feeding), int(show_watering), int(show_spot_clean), int(show_deep_clean),
             dashboard_thumbnail_source, dashboard_thumbnail_animal_id, enclosure_id),
        )


def set_enclosure_room(enclosure_id: int, room_id: int | None) -> None:
    """Used by the Setup Wizard (see CONTEXT.md: Setup Wizard; ADR 0031) to assign a brand-new
    Enclosure to a Room right after creation, without re-submitting the rest of Enclosure Settings
    through update_enclosure()."""
    with get_connection() as conn:
        conn.execute("UPDATE enclosure SET room_id = ? WHERE id = ?", (room_id, enclosure_id))


def set_enclosure_fallback_sensor(enclosure_id: int, fallback_sensor_id: int | None) -> None:
    """See CONTEXT.md: Fallback Sensor. Used by the Setup Wizard to offer a Room's existing Sensor
    as a brand-new Enclosure's Fallback Sensor without the full Enclosure Settings form."""
    with get_connection() as conn:
        conn.execute(
            "UPDATE enclosure SET fallback_sensor_id = ? WHERE id = ?", (fallback_sensor_id, enclosure_id)
        )


def _get_or_create_unassigned_enclosure(conn, exclude_id: int | None = None) -> int:
    """See CONTEXT.md: Unassigned. exclude_id skips a row by that id — used when the Enclosure
    literally named "Unassigned" is itself the one being deleted, so a fresh one gets created
    instead of pointing back at the row that's about to disappear."""
    row = conn.execute("SELECT id FROM enclosure WHERE name = 'Unassigned' AND id != ?", (exclude_id or -1,)).fetchone()
    if row:
        return row["id"]
    # The Admin's, like everything not yet placed (see CONTEXT.md: Unassigned, Enclosure).
    admin = conn.execute("SELECT id FROM user WHERE role = 'admin' AND is_active = 1 ORDER BY id LIMIT 1").fetchone()
    cur = conn.execute("INSERT INTO enclosure (name, owner_user_id) VALUES ('Unassigned', ?)",
                       (admin[0] if admin else None,))
    return cur.lastrowid


def set_enclosure_image(enclosure_id: int, content_type: str | None, data: bytes) -> None:
    """Enclosure Photo (see CONTEXT.md: Enclosure Photo) — uploaded from the Enclosure Settings
    form. Raises ValueError (unsupported type/too large — see web/image_storage.py) before touching
    the row, so a rejected upload leaves the previous photo in place."""
    filename = img.save_image("enclosures", enclosure_id, content_type, data)
    with get_connection() as conn:
        conn.execute("UPDATE enclosure SET image_filename = ? WHERE id = ?", (filename, enclosure_id))


def remove_enclosure_image(enclosure_id: int) -> None:
    img.remove_image("enclosures", enclosure_id)
    with get_connection() as conn:
        conn.execute("UPDATE enclosure SET image_filename = NULL WHERE id = ?", (enclosure_id,))


def delete_enclosure(enclosure_id: int) -> None:
    # A Plug whose ONLY Enclosure link is this one would otherwise lose its last parent (and its
    # Tuya credentials/history with it) — move it to Unassigned first instead. See ADR 0006.
    with get_connection() as conn:
        orphaned = conn.execute(
            """SELECT plug_id FROM plug_enclosure WHERE enclosure_id = ?
               AND plug_id NOT IN (SELECT plug_id FROM plug_enclosure WHERE enclosure_id != ?)""",
            (enclosure_id, enclosure_id),
        ).fetchall()
        if orphaned:
            unassigned_id = _get_or_create_unassigned_enclosure(conn, exclude_id=enclosure_id)
            for row in orphaned:
                conn.execute(
                    "INSERT OR IGNORE INTO plug_enclosure (plug_id, enclosure_id) VALUES (?, ?)",
                    (row["plug_id"], unassigned_id),
                )
        conn.execute("DELETE FROM enclosure WHERE id = ?", (enclosure_id,))  # cascades via FK


def create_animal(
    enclosure_id: int, name: str, common: str | None, scientific: str | None, dob: str | None,
    species_profile: str | None = None, sex: str = "unknown",
) -> None:
    """show_on_dashboard (see CONTEXT.md: Animal) defaults on for only the first 3 Animals in an
    Enclosure — counting those already shown, not total Animals, so an Enclosure that's had some
    hidden by hand doesn't have that count "used up" by them. Past 3, a new Animal defaults off
    until picked from the Enclosure's Admin page; the user can always flip any Animal's flag
    either way regardless of this default.

    species_profile (see CONTEXT.md: Species Profile) comes from Admin's Add Animal species picker
    (RHA-103), or from the Setup/Add New Pet Wizard, which carries its Enclosure step's pick
    through to this call (RHA-94).

    sex (see CONTEXT.md: Animal; RHA-102) defaults to Unknown; raises ValueError for anything
    outside ANIMAL_SEXES."""
    sex = _validated_sex(sex)
    species_profile = (species_profile or "").strip() or None
    with get_connection() as conn:
        (shown_count,) = conn.execute(
            "SELECT COUNT(*) FROM animal WHERE enclosure_id = ? AND show_on_dashboard = 1", (enclosure_id,)
        ).fetchone()
        conn.execute(
            "INSERT INTO animal (enclosure_id, name, species_common, species_scientific, species_profile, dob, sex, show_on_dashboard) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (enclosure_id, name, common or None, scientific or None, species_profile or None, dob or None, sex,
             1 if shown_count < 3 else 0),
        )


def _validated_sex(sex: str | None) -> str:
    """An empty value means Unknown (a blank pick, or a caller that predates the field)."""
    sex = (sex or "unknown").strip().lower()
    if sex not in ANIMAL_SEXES:
        raise ValueError(f"Unknown sex {sex!r}; expected one of {', '.join(ANIMAL_SEXES)}.")
    return sex


def delete_animal(animal_id: int) -> None:
    """Lineage Entries linking to this Animal as a parent first become described snapshots of it
    (name, Morph, Genetics and its own Lineage; see CONTEXT.md: Lineage; RHA-108), in the same
    transaction, so offspring trees stay intact. Its own logs etc. go by ON DELETE CASCADE."""
    with get_connection() as conn:
        linq.snapshot_links_to(conn, animal_id)
        conn.execute("DELETE FROM animal WHERE id = ?", (animal_id,))


def get_animal(animal_id: int) -> dict | None:
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM animal WHERE id = ?", (animal_id,)).fetchone()
        return dict(row) if row else None


def get_enclosure_name(enclosure_id: int) -> str | None:
    """Just the name — for the Animal page's breadcrumb back to its Enclosure, which doesn't need
    get_enclosure()'s much heavier Sensors/Plugs/Care fetch."""
    with get_connection() as conn:
        row = conn.execute("SELECT name FROM enclosure WHERE id = ?", (enclosure_id,)).fetchone()
        return row["name"] if row else None


_ANIMAL_LOG_LABEL_FIELDS = (("weight_g", "Weight"), ("length_cm", "Length"), ("count", "Count"), ("condition", "Condition"))


def _animal_log_label(row: dict) -> str:
    """animal_log stores all four metrics as nullable columns on one shared row — a given entry
    normally fills in just one, but can carry more than one at once (see CONTEXT.md: Animal Log).
    The Recent Activity feed names whichever of them are actually present on this row (grill-me
    decision), rather than a fixed generic label."""
    fields = [label for column, label in _ANIMAL_LOG_LABEL_FIELDS if row[column] is not None]
    return f"{', '.join(fields)} logged" if fields else "Growth/condition logged"


def list_enclosure_activity(enclosure_id: int, limit: int = 5) -> list[dict]:
    """Recent Activity (see CONTEXT.md: Recent Activity; grill-me decision) — the Animals card's
    quick-view strip on the Enclosure's own Admin page: the most recent `limit` entries merged
    across every log source for this Enclosure — care_event (Feeding/Watering/Spot-clean/Deep-clean;
    animal_id is NULL for a whole-Enclosure event not scoped to one Animal — labeled "Enclosure",
    same precedent as get_enclosure()'s own Care section last-feeding display), Animal Log
    (Growth & Condition), and Shed Log. Each of the three source queries is already capped at
    `limit` rows — the merged top-`limit` can never need more than that from any single source.
    Deliberately minimal (kind + Animal + day) — full detail lives on the Animal's own page via
    list_animal_activity() below."""
    with get_connection() as conn:
        care_rows = conn.execute(
            f"""SELECT ce.occurred_at, ce.kind, ce.animal_id, a.name AS animal_name,
                       {logged_by_sql("ce", "ce.enclosure_id")}
                FROM care_event ce LEFT JOIN animal a ON a.id = ce.animal_id
                WHERE ce.enclosure_id = ? ORDER BY ce.occurred_at DESC LIMIT ?""",
            (enclosure_id, limit),
        ).fetchall()
        growth_rows = conn.execute(
            f"""SELECT al.*, a.name AS animal_name, {logged_by_sql("al", "a.enclosure_id")}
                FROM animal_log al JOIN animal a ON a.id = al.animal_id
                WHERE a.enclosure_id = ? ORDER BY al.occurred_at DESC LIMIT ?""",
            (enclosure_id, limit),
        ).fetchall()
        shed_rows = conn.execute(
            f"""SELECT sl.occurred_at, sl.animal_id, sl.completeness, a.name AS animal_name,
                       {logged_by_sql("sl", "a.enclosure_id")}
                FROM shed_log sl JOIN animal a ON a.id = sl.animal_id
                WHERE a.enclosure_id = ? ORDER BY sl.occurred_at DESC LIMIT ?""",
            (enclosure_id, limit),
        ).fetchall()

    entries = []
    for r in care_rows:
        entries.append({
            "occurred_at": r["occurred_at"], "animal_id": r["animal_id"],
            "animal_name": r["animal_name"] or "Enclosure",
            "label": r["kind"].replace("_", " ").capitalize(), "logged_by": r["logged_by"],
        })
    for r in growth_rows:
        entries.append({
            "occurred_at": r["occurred_at"], "animal_id": r["animal_id"], "animal_name": r["animal_name"],
            "label": _animal_log_label(r), "logged_by": r["logged_by"],
        })
    for r in shed_rows:
        entries.append({
            "occurred_at": r["occurred_at"], "animal_id": r["animal_id"], "animal_name": r["animal_name"],
            "label": f"Shed ({SHED_COMPLETENESS_LABELS[r['completeness']].lower()})",
            "logged_by": r["logged_by"],
        })
    entries.sort(key=lambda e: e["occurred_at"], reverse=True)
    entries = entries[:limit]
    for e in entries:
        e["days_since"] = days_since(e["occurred_at"])
    return entries


_ANIMAL_ACTIVITY_FETCH_CAP = 500


def list_animal_activity(animal_id: int, page: int = 1, page_size: int = 25) -> tuple[list[dict], bool]:
    """Full merged history (Care Events + Growth/Condition + Shed Log) for the Animal's own page
    (see CONTEXT.md: Recent Activity; grill-me decision) — same 3 sources as
    list_enclosure_activity() above, but with every detail field (not a one-line label) and
    page_size-at-a-time paging instead of a fixed top-N, since an Animal's lifetime history can run
    far longer than the Enclosure card's 5-entry quick view. Merging 3 differently-shaped sources
    isn't practical in SQL, so each is fetched up to _ANIMAL_ACTIVITY_FETCH_CAP rows (generous for
    this app's hobbyist scale, and keeps this "most-recent-N, not truly unbounded" — same idiom as
    list_animal_logs/list_shed_logs) and merged/sorted/paged here in Python."""
    with get_connection() as conn:
        care_rows = conn.execute(
            f"""SELECT ce.occurred_at, ce.kind, ce.note, fd.food, fd.count, fd.prey_state, fd.result,
                       {logged_by_sql("ce", "ce.enclosure_id")}
                FROM care_event ce LEFT JOIN feeding_detail fd ON fd.care_event_id = ce.id
                WHERE ce.animal_id = ? ORDER BY ce.occurred_at DESC LIMIT ?""",
            (animal_id, _ANIMAL_ACTIVITY_FETCH_CAP),
        ).fetchall()
        growth_rows = conn.execute(
            f"""SELECT al.*, {logged_by_sql("al", "a.enclosure_id")} FROM animal_log al
                JOIN animal a ON a.id = al.animal_id WHERE al.animal_id = ? ORDER BY al.occurred_at DESC LIMIT ?""",
            (animal_id, _ANIMAL_ACTIVITY_FETCH_CAP),
        ).fetchall()
        shed_rows = conn.execute(
            f"""SELECT sl.*, {logged_by_sql("sl", "a.enclosure_id")} FROM shed_log sl
                JOIN animal a ON a.id = sl.animal_id WHERE sl.animal_id = ? ORDER BY sl.occurred_at DESC LIMIT ?""",
            (animal_id, _ANIMAL_ACTIVITY_FETCH_CAP),
        ).fetchall()

    entries = []
    for r in care_rows:
        if r["kind"] == "feeding":
            detail = r["food"] or "(no food recorded)"
            if r["count"]:
                detail += f" ×{r['count']}"
            if r["prey_state"]:
                detail += f", {PREY_STATE_LABELS.get(r['prey_state'], r['prey_state'])}"
            if r["result"] and r["result"] != "accepted":
                detail += f" — {FEEDING_RESULT_LABELS.get(r['result'], r['result'])}"
        else:
            detail = r["note"] or ""
        entries.append({
            "occurred_at": r["occurred_at"], "label": r["kind"].replace("_", " ").capitalize(), "detail": detail,
            "logged_by": r["logged_by"],
        })
    for r in growth_rows:
        parts = []
        if r["weight_g"] is not None:
            parts.append(f"Weight: {r['weight_g']:.1f} g")
        if r["length_cm"] is not None:
            parts.append(f"Length: {r['length_cm']:.1f} cm")
        if r["count"] is not None:
            parts.append(f"Count: {r['count']}")
        if r["condition"] is not None:
            parts.append(f"Condition: {ANIMAL_CONDITION_LABELS[r['condition']]}")
        detail = ", ".join(parts)
        if r["note"]:
            detail += f' — "{r["note"]}"'
        entries.append({"occurred_at": r["occurred_at"], "label": "Growth/condition", "detail": detail,
                        "logged_by": r["logged_by"]})
    for r in shed_rows:
        codes = r["stuck_locations"].split(",") if r["stuck_locations"] else []
        locations = [SHED_STUCK_LOCATION_LABELS.get(code, code) for code in codes]
        detail = SHED_COMPLETENESS_LABELS[r["completeness"]]
        if locations:
            detail += f" — stuck: {', '.join(locations)}"
        if r["note"]:
            detail += f' — "{r["note"]}"'
        entries.append({"occurred_at": r["occurred_at"], "label": "Shed", "detail": detail,
                        "logged_by": r["logged_by"]})

    entries.sort(key=lambda e: e["occurred_at"], reverse=True)
    start = (page - 1) * page_size
    page_entries = entries[start:start + page_size]
    has_more = len(entries) > start + page_size
    return page_entries, has_more


def list_animals() -> list[dict]:
    """Every Animal across every Enclosure, with its Enclosure's name alongside it — for the
    Backfill Wizard's "pick an Animal" step (see CONTEXT.md: Backfill Wizard), which has no other
    reason to list Animals across the whole install the way list_enclosures()/list_rooms() already
    do for their own entities."""
    clause, params = scope_sql("e")
    with get_connection() as conn:
        return [dict(row) for row in conn.execute(
            f"""SELECT a.*, e.name AS enclosure_name FROM animal a
                JOIN enclosure e ON e.id = a.enclosure_id WHERE 1 = 1{clause} ORDER BY a.name""", params
        )]


def update_animal(animal_id: int, enclosure_id: int, name: str, common: str | None,
                   scientific: str | None, dob: str | None, sex: str = "unknown",
                   species_profile: str | None = None) -> None:
    """Re-sexing is always allowed and never deletes anything (see CONTEXT.md: Animal; RHA-102).
    species_profile is the Edit form's Knowledge Base species pick (RHA-103); blank clears it.

    Raises ValueError if the species would change while the Animal has Genetics or Lineage: Genes
    and linked parents belong to one species (see CONTEXT.md: Genetics, Gene, Lineage; RHA-105,
    RHA-106), so they'd silently stop making sense."""
    sex = _validated_sex(sex)
    species_profile = (species_profile or "").strip() or None
    with get_connection() as conn:
        current = conn.execute("SELECT species_profile FROM animal WHERE id = ?", (animal_id,)).fetchone()
        if current is not None and current["species_profile"] != species_profile:
            genes = conn.execute("SELECT COUNT(*) FROM animal_gene WHERE animal_id = ?", (animal_id,)).fetchone()[0]
            parents = conn.execute("SELECT COUNT(*) FROM lineage_entry WHERE child_animal_id = ?", (animal_id,)).fetchone()[0]
            if genes or parents:
                held = " and ".join(part for part in (
                    f"{genes} Gene{'s' if genes != 1 else ''} in its Genetics" if genes else "",
                    f"{parents} parent{'s' if parents != 1 else ''} in its Lineage" if parents else "") if part)
                raise ValueError(f"This Animal has {held}, which belong to its current species. "
                                 "Remove them before changing its species.")
        conn.execute(
            "UPDATE animal SET enclosure_id = ?, name = ?, species_common = ?, species_scientific = ?, dob = ?, sex = ?, "
            "species_profile = ? WHERE id = ?",
            (enclosure_id, name, common or None, scientific or None, dob or None, sex,
             species_profile, animal_id),
        )


def set_animal_image(animal_id: int, content_type: str | None, data: bytes) -> None:
    """Animal Photo (see CONTEXT.md: Animal Photo) — uploaded from the Animal's own Edit page.
    Raises ValueError (unsupported type/too large — see web/image_storage.py) before touching the
    row, so a rejected upload leaves the previous photo in place."""
    filename = img.save_image("animals", animal_id, content_type, data)
    with get_connection() as conn:
        conn.execute("UPDATE animal SET image_filename = ? WHERE id = ?", (filename, animal_id))


def remove_animal_image(animal_id: int) -> None:
    img.remove_image("animals", animal_id)
    with get_connection() as conn:
        conn.execute("UPDATE animal SET image_filename = NULL WHERE id = ?", (animal_id,))


def set_animal_dashboard_visibility(animal_id: int, show_on_dashboard: bool) -> None:
    """Toggled from a checkbox on the Enclosure's Admin page (see CONTEXT.md: Animal) — independent
    of update_animal() since this is a one-field, checkbox-driven action rather than part of the
    full Animal edit form."""
    with get_connection() as conn:
        conn.execute(
            "UPDATE animal SET show_on_dashboard = ? WHERE id = ?",
            (1 if show_on_dashboard else 0, animal_id),
        )


def list_animal_logs(animal_id: int, limit: int = 20) -> list[dict]:
    """Most-recent-first Animal Log history (see CONTEXT.md: Animal Log) for the Animal's own Edit
    page — mirrors get_enclosure()'s plant_health_log fetch (most recent N, not the full history)."""
    with get_connection() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM animal_log WHERE animal_id = ? ORDER BY occurred_at DESC LIMIT ?",
            (animal_id, limit),
        )]


def _insert_animal_log(animal_id: int, occurred_at: str | None, **fields) -> None:
    occurred_at = _normalize_datetime_local(occurred_at)
    columns = [*fields.keys(), "occurred_at", "logged_by_user_id", "logged_via"]
    values = [*fields.values(), occurred_at, current_user_id(), current_logged_via()]
    placeholders = ", ".join("?" for _ in columns)
    with get_connection() as conn:
        conn.execute(
            f"INSERT INTO animal_log (animal_id, {', '.join(columns)}) VALUES (?, {placeholders})",
            (animal_id, *values),
        )


def log_animal_entry(animal_id: int, occurred_at: str | None = None, weight_g: float | None = None,
                     length_cm: float | None = None, count: int | None = None,
                     condition: str | None = None, note: str | None = None) -> None:
    """One Animal Log row carrying whichever of the four metrics were given (see CONTEXT.md: Animal
    Log) — for a caller that receives them together, like Ingest applying a Husbandry Assistant
    event (ADR 0068). The per-metric log_animal_* functions below stay the web forms' path."""
    if weight_g is not None and weight_g <= 0:
        raise ValueError("Weight must be greater than zero.")
    if length_cm is not None and length_cm <= 0:
        raise ValueError("Length must be greater than zero.")
    if count is not None and count < 0:
        raise ValueError("Count can't be negative.")
    if condition is not None and condition not in ANIMAL_CONDITIONS:
        raise ValueError(f"Unknown Condition: {condition!r}")
    fields = {name: value for name, value in (("weight_g", weight_g), ("length_cm", length_cm),
                                               ("count", count), ("condition", condition))
              if value is not None}
    if not fields:
        raise ValueError("An Animal Log entry needs a weight, length, count or condition.")
    _insert_animal_log(animal_id, occurred_at, **fields, note=note or None)


def log_animal_weight(animal_id: int, weight_g: float, occurred_at: str | None = None) -> None:
    if weight_g <= 0:
        raise ValueError("Weight must be greater than zero.")
    _insert_animal_log(animal_id, occurred_at, weight_g=weight_g)


def log_animal_length(animal_id: int, length_cm: float, occurred_at: str | None = None) -> None:
    if length_cm <= 0:
        raise ValueError("Length must be greater than zero.")
    _insert_animal_log(animal_id, occurred_at, length_cm=length_cm)


def log_animal_count(animal_id: int, count: int, occurred_at: str | None = None) -> None:
    if count < 0:
        raise ValueError("Count can't be negative.")
    _insert_animal_log(animal_id, occurred_at, count=count)


def log_animal_condition(animal_id: int, condition: str, note: str | None = None,
                          occurred_at: str | None = None) -> None:
    if condition not in ANIMAL_CONDITIONS:
        raise ValueError(f"Unknown Condition: {condition!r}")
    _insert_animal_log(animal_id, occurred_at, condition=condition, note=note or None)


def list_shed_logs(animal_id: int, limit: int = 20) -> list[dict]:
    """Most-recent-first Shed Log history (see CONTEXT.md: Shed Log) for the Animal's own Edit
    page — mirrors list_animal_logs()'s shape. stuck_locations comes back split into a list, each
    piece mapped through SHED_STUCK_LOCATION_LABELS when it's one of the fixed codes; a piece that
    isn't recognized is passed through as-is, which is how a free-text "other" entry displays."""
    with get_connection() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM shed_log WHERE animal_id = ? ORDER BY occurred_at DESC LIMIT ?",
            (animal_id, limit),
        )]
    for row in rows:
        codes = row["stuck_locations"].split(",") if row["stuck_locations"] else []
        row["stuck_location_labels"] = [SHED_STUCK_LOCATION_LABELS.get(code, code) for code in codes]
    return rows


def create_shed_log(animal_id: int, completeness: str, stuck_locations: list[str] | None = None,
                     note: str | None = None, occurred_at: str | None = None) -> None:
    """See CONTEXT.md: Shed Log. stuck_locations is only meaningful alongside completeness ==
    'partial' — a Full shed's stuck_locations is always cleared to NULL regardless of what was
    submitted, same "clear the inapplicable fields" pattern Plug's Controller Kind already uses
    (see web/admin_queries.py's create_plug/update_plug)."""
    if completeness not in SHED_COMPLETENESS:
        raise ValueError(f"Unknown shed completeness: {completeness!r}")
    joined_locations = None
    if completeness == "partial" and stuck_locations:
        joined_locations = ",".join(loc.strip() for loc in stuck_locations if loc and loc.strip())
    occurred_at = _normalize_datetime_local(occurred_at)
    with get_connection() as conn:
        conn.execute(
            """INSERT INTO shed_log (animal_id, completeness, stuck_locations, note, occurred_at, logged_by_user_id,
                                    logged_via)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (animal_id, completeness, joined_locations, note or None, occurred_at, current_user_id(),
             current_logged_via()),
        )


TargetRanges = dict[str, tuple[float | None, float | None]]


def _validate_sensor(tracking_mode: str, mac_address: str | None, target_ranges: TargetRanges,
                      enclosure_type: str | None) -> None:
    """See CONTEXT.md: Tracking Mode, Target Range, Enclosure Type. Raised as ValueError so the
    Admin route can show a friendly message instead of a raw SQLite CHECK failure.

    target_ranges maps a schemas.enclosure_types metric key (e.g. "temperature", "ph") to its
    submitted (min, max) pair — see schemas/enclosure_types.py. enclosure_type is None for a
    Room-owned Sensor: a Room has no Enclosure Type (see CONTEXT.md: Room), so only
    temperature/humidity are ever offered there and the et.validate_target_ranges() check below is
    skipped entirely rather than gated against a type that doesn't apply.
    """
    if tracking_mode not in ("smart", "manual"):
        raise ValueError(f"Unknown Tracking Mode: {tracking_mode!r}")
    if tracking_mode == "smart":
        if not mac_address:
            raise ValueError("A Smart Sensor needs a MAC address.")
    else:
        if mac_address:
            raise ValueError("A Manual Sensor has no physical device — leave the MAC address blank.")
        if not any(mn is not None and mx is not None for mn, mx in target_ranges.values()):
            raise ValueError(
                "A Manual Sensor needs a complete Target Range (both min and max) on at least one "
                "metric before it can be saved — there's nothing to judge a hand-logged Reading against otherwise."
            )
    if enclosure_type is not None:
        provided = [key for key, (mn, mx) in target_ranges.items() if mn is not None or mx is not None]
        et.validate_target_ranges(enclosure_type, provided)


Volatility = dict[str, str | None]  # metric key -> "fast" / "slow" / None (None = use metric default)


def _volatility_sql(volatility: Volatility) -> tuple[list[str], list[str | None]]:
    """Column names + values for every Target Range metric's Volatility override (see CONTEXT.md:
    Volatility; ADR 0025), in schemas.enclosure_types' fixed order — same shape as
    _target_range_sql() below, and for the same reason (a single source of truth for the column
    list). A metric missing from volatility (every caller but admin_create_sensor/admin_update_sensor
    only ever supplies temperature/humidity) is written as NULL, meaning "use that metric's own
    default_volatility" rather than forcing a choice."""
    columns: list[str] = []
    values: list[str | None] = []
    for metric in et.TARGET_RANGE_METRICS:
        columns.append(metric.volatility_column)
        values.append(volatility.get(metric.key) or None)
    return columns, values


def _target_range_sql(target_ranges: TargetRanges) -> tuple[list[str], list[float | None]]:
    """Column names + values for every Target Range metric, in schemas.enclosure_types' fixed
    order — the single source of truth for the column list, so it can't drift from db/schema.sql or
    from the Enclosure Type gating logic. A metric missing from target_ranges (Room Sensor calls
    only ever supply temperature/humidity) is written as NULL, same as if it were left blank."""
    columns: list[str] = []
    values: list[float | None] = []
    for metric in et.TARGET_RANGE_METRICS:
        mn, mx = target_ranges.get(metric.key, (None, None))
        columns += [metric.min_column, metric.max_column]
        values += [mn, mx]
    return columns, values


def _get_enclosure_type(enclosure_id: int) -> str:
    with get_connection() as conn:
        row = conn.execute("SELECT enclosure_type FROM enclosure WHERE id = ?", (enclosure_id,)).fetchone()
    return row["enclosure_type"] if row else "basic"


def _next_show_on_dashboard(conn, parent_column: str, parent_id: int) -> int:
    """show_on_dashboard (see CONTEXT.md: Sensor) defaults on for only the first 3 Sensors under
    the same parent (Enclosure or Room) — counting those already shown, not total Sensors, same
    "top 3" reasoning as create_animal()'s show_on_dashboard default."""
    (shown_count,) = conn.execute(
        f"SELECT COUNT(*) FROM sensor WHERE {parent_column} = ? AND show_on_dashboard = 1", (parent_id,)
    ).fetchone()
    return 1 if shown_count < 3 else 0


def _check_sensor_external_id_available(conn, plugin: str | None, external_id: str | None,
                                         exclude_sensor_id: int | None = None) -> None:
    """Raises a friendly ValueError instead of letting sensor's UNIQUE(plugin, external_id)
    constraint fail as a raw sqlite3.IntegrityError (500 Internal Server Error) — same MAC address
    can't back two Sensor rows at once (see CONTEXT.md: External ID). The common real trigger: a
    Govee Sensor's Temp and Humidity display as two separate rows (see reading_row's only_metric in
    dashboard.html), which can look like they need two Sensor records — they don't, one Sensor row
    with this MAC already reports both."""
    if plugin is None or external_id is None:
        return
    query = "SELECT id, label FROM sensor WHERE plugin = ? AND external_id = ?"
    params: tuple = (plugin, external_id)
    if exclude_sensor_id is not None:
        query += " AND id != ?"
        params += (exclude_sensor_id,)
    existing = conn.execute(query, params).fetchone()
    if existing is not None:
        raise ValueError(
            f"That MAC address is already registered as Sensor {existing['label']!r} (id {existing['id']}) — "
            f"a Smart Sensor's Temp and Humidity show as two rows on the Dashboard automatically, no need "
            f"for a second Sensor. Edit that existing Sensor instead of creating a new one for it."
        )


def create_sensor(enclosure_id: int, label: str, tracking_mode: str, mac_address: str | None,
                   target_ranges: TargetRanges, volatility: Volatility | None = None) -> None:
    _validate_sensor(tracking_mode, mac_address, target_ranges, _get_enclosure_type(enclosure_id))
    plugin, external_id = _encode_sensor_identity(tracking_mode, mac_address)
    columns, values = _target_range_sql(target_ranges)
    v_columns, v_values = _volatility_sql(volatility or {})
    columns, values = columns + v_columns, values + v_values
    with get_connection() as conn:
        _check_sensor_external_id_available(conn, plugin, external_id)
        show_on_dashboard = _next_show_on_dashboard(conn, "enclosure_id", enclosure_id)
        conn.execute(
            f"""INSERT INTO sensor (enclosure_id, label, tracking_mode, plugin, external_id, show_on_dashboard,
                                     {", ".join(columns)})
                VALUES (?, ?, ?, ?, ?, ?, {", ".join("?" for _ in columns)})""",
            (enclosure_id, label, tracking_mode, plugin, external_id, show_on_dashboard, *values),
        )


def delete_sensor(sensor_id: int) -> None:
    with get_connection() as conn:
        conn.execute("DELETE FROM sensor WHERE id = ?", (sensor_id,))


def get_sensor(sensor_id: int) -> dict | None:
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM sensor WHERE id = ?", (sensor_id,)).fetchone()
        if row is None:
            return None
        sensor = _decode_sensor(dict(row))
        # For the Edit Sensor page's own "test this Sensor" Refresh button (see web/main.py's
        # admin_refresh_sensor()) — see web/queries.py's _latest_reading (CONTEXT.md: Reading).
        sensor["latest_reading"] = _latest_reading(conn, sensor)
        return sensor


def set_sensor_dashboard_visibility(sensor_id: int, show_on_dashboard: bool) -> None:
    """Toggled from a checkbox on the Sensor's parent (Enclosure or Room) Admin page — see
    CONTEXT.md: Sensor. Independent of update_sensor()/update_room_sensor() for the same reason as
    set_animal_dashboard_visibility(): a one-field, checkbox-driven action, not part of the full
    edit form."""
    with get_connection() as conn:
        conn.execute(
            "UPDATE sensor SET show_on_dashboard = ? WHERE id = ?",
            (1 if show_on_dashboard else 0, sensor_id),
        )


def update_sensor(sensor_id: int, enclosure_id: int, label: str, tracking_mode: str, mac_address: str | None,
                   target_ranges: TargetRanges, auto_update_enabled: bool = True,
                   volatility: Volatility | None = None) -> None:
    """auto_update_enabled: see CONTEXT.md: Auto-Update. Pausing has no effect on a Manual Sensor
    (there's no background collection to pause), but the column and toggle stay uniform regardless."""
    _validate_sensor(tracking_mode, mac_address, target_ranges, _get_enclosure_type(enclosure_id))
    plugin, external_id = _encode_sensor_identity(tracking_mode, mac_address)
    columns, values = _target_range_sql(target_ranges)
    v_columns, v_values = _volatility_sql(volatility or {})
    columns, values = columns + v_columns, values + v_values
    set_clause = ", ".join(f"{c} = ?" for c in columns)
    with get_connection() as conn:
        _check_sensor_external_id_available(conn, plugin, external_id, exclude_sensor_id=sensor_id)
        conn.execute(
            f"""UPDATE sensor SET enclosure_id = ?, label = ?, tracking_mode = ?, plugin = ?, external_id = ?,
                                   auto_update_enabled = ?, {set_clause} WHERE id = ?""",
            (enclosure_id, label, tracking_mode, plugin, external_id,
             int(auto_update_enabled), *values, sensor_id),
        )


def create_room_sensor(room_id: int, label: str, tracking_mode: str, mac_address: str | None, temp_min: float | None,
                        temp_max: float | None, humidity_min: float | None, humidity_max: float | None,
                        temp_volatility: str | None = None, humidity_volatility: str | None = None) -> None:
    """A Room's ambient Sensor — same Sensor concept, Room instead of Enclosure as parent. See
    CONTEXT.md: Room, Sensor. Room Sensors aren't gated by Enclosure Type (a Room has none) — only
    temperature/humidity are ever offered here, matching what ambient room comfort needs."""
    target_ranges: TargetRanges = {"temperature": (temp_min, temp_max), "humidity": (humidity_min, humidity_max)}
    _validate_sensor(tracking_mode, mac_address, target_ranges, enclosure_type=None)
    plugin, external_id = _encode_sensor_identity(tracking_mode, mac_address)
    with get_connection() as conn:
        _check_sensor_external_id_available(conn, plugin, external_id)
        show_on_dashboard = _next_show_on_dashboard(conn, "room_id", room_id)
        conn.execute(
            """INSERT INTO sensor (room_id, label, tracking_mode, plugin, external_id, show_on_dashboard,
                                    target_temp_min_c, target_temp_max_c, target_humidity_min, target_humidity_max,
                                    volatility_temperature, volatility_humidity)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (room_id, label, tracking_mode, plugin, external_id, show_on_dashboard,
             temp_min, temp_max, humidity_min, humidity_max, temp_volatility or None, humidity_volatility or None),
        )


def update_room_sensor(sensor_id: int, room_id: int, label: str, tracking_mode: str, mac_address: str | None,
                        temp_min: float | None, temp_max: float | None, humidity_min: float | None,
                        humidity_max: float | None, auto_update_enabled: bool = True,
                        temp_volatility: str | None = None, humidity_volatility: str | None = None) -> None:
    target_ranges: TargetRanges = {"temperature": (temp_min, temp_max), "humidity": (humidity_min, humidity_max)}
    _validate_sensor(tracking_mode, mac_address, target_ranges, enclosure_type=None)
    plugin, external_id = _encode_sensor_identity(tracking_mode, mac_address)
    with get_connection() as conn:
        _check_sensor_external_id_available(conn, plugin, external_id, exclude_sensor_id=sensor_id)
        conn.execute(
            """UPDATE sensor SET room_id = ?, label = ?, tracking_mode = ?, plugin = ?, external_id = ?,
                                  auto_update_enabled = ?,
                                  target_temp_min_c = ?, target_temp_max_c = ?, target_humidity_min = ?,
                                  target_humidity_max = ?, volatility_temperature = ?, volatility_humidity = ?
                                  WHERE id = ?""",
            (room_id, label, tracking_mode, plugin, external_id,
             int(auto_update_enabled), temp_min, temp_max, humidity_min, humidity_max,
             temp_volatility or None, humidity_volatility or None, sensor_id),
        )


def _validate_plug(tracking_mode: str, tuya_device_id: str | None, tuya_local_key: str | None,
                    target_on_time: str | None, target_off_time: str | None,
                    room_id: int | None, enclosure_ids: list[int],
                    controller_kind: str, target_temp_c: float | None,
                    target_humidity_pct: float | None, always_on: bool = False,
                    target_on_time_2: str | None = None, target_off_time_2: str | None = None,
                    target_on_time_3: str | None = None, target_off_time_3: str | None = None,
                    plugin: str = tuya_identity.PLUGIN_NAME) -> None:
    """See CONTEXT.md: Tracking Mode, Target Schedule, Plug, Controller Kind, Always On. Raised as
    ValueError so the Admin route can show a friendly message instead of a raw SQLite CHECK failure
    (the Room-XOR-Enclosure-set rule can't be a CHECK at all — it depends on plug_enclosure row
    counts, a different table)."""
    if tracking_mode not in ("smart", "manual"):
        raise ValueError(f"Unknown Tracking Mode: {tracking_mode!r}")
    if controller_kind not in ("none", "timer", "thermostat", "hydrostat"):
        raise ValueError(f"Unknown Controller Kind: {controller_kind!r}")
    if tracking_mode == "smart":
        if plugin != tuya_identity.PLUGIN_NAME:
            pass  # checked by _encode_plug_identity, which knows that Plugin's own fields
        elif not tuya_device_id or not tuya_local_key:
            raise ValueError("A Smart Plug needs both a Tuya device_id and local_key.")
    else:
        if tuya_device_id or tuya_local_key:
            raise ValueError("A Manual Plug has no device credentials — leave the Tuya fields blank.")
    # Target Schedule's both-or-neither rule applies only to a Timer-Controlled Plug, Smart or
    # Manual alike (see ADR 0012, RHA-95) — 'none' carries no schedule at all any more, and Always
    # On (see CONTEXT.md) is 'none''s own, separate, optional attribute, not a third option sharing
    # this same case. A Timer-Controlled Plug can carry up to 3 such cycles (ADR 0057) — each is its
    # own both-or-neither pair, and cycles 2/3 are contiguous (2 needs 1, 3 needs 2) so there's never
    # a gap in which cycle is actually configured.
    if controller_kind == "timer":
        if bool(target_on_time) != bool(target_off_time):
            raise ValueError("Enter both a target on-time and off-time, or leave both blank.")
        if bool(target_on_time_2) != bool(target_off_time_2):
            raise ValueError("Enter both a Cycle 2 on-time and off-time, or leave both blank.")
        if bool(target_on_time_3) != bool(target_off_time_3):
            raise ValueError("Enter both a Cycle 3 on-time and off-time, or leave both blank.")
        if target_on_time_2 and not target_on_time:
            raise ValueError("Cycle 2 needs Cycle 1 set first.")
        if target_on_time_3 and not target_on_time_2:
            raise ValueError("Cycle 3 needs Cycle 2 set first.")
    if bool(room_id) == bool(enclosure_ids):
        raise ValueError("A Plug needs exactly one parent — pick a Room, or one or more Enclosures, not both or neither.")
    if controller_kind == "thermostat" and target_temp_c is None:
        raise ValueError("A Thermostat-Controlled Plug needs a Target Temperature.")
    if controller_kind == "hydrostat" and target_humidity_pct is None:
        raise ValueError("A Hydrostat-Controlled Plug needs a Target Humidity.")


def create_plug(label: str, purpose: str, tracking_mode: str, tuya_device_id: str | None,
                 tuya_local_key: str | None, tuya_ip_address: str | None, switch_dps_key: str = "1",
                 target_on_time: str | None = None, target_off_time: str | None = None,
                 room_id: int | None = None, enclosure_ids: list[int] | None = None,
                 controller_kind: str = "none", target_temp_c: float | None = None,
                 target_humidity_pct: float | None = None, always_on: bool = False,
                 plug_group_id: int | None = None,
                 target_on_time_2: str | None = None, target_off_time_2: str | None = None,
                 target_on_time_3: str | None = None, target_off_time_3: str | None = None,
                 plugin: str = tuya_identity.PLUGIN_NAME, kasa_mac: str | None = None,
                 kasa_outlet: str | None = None, kasa_host: str | None = None,
                 heat_source: bool | None = None) -> int:
    """heat_source: see CONTEXT.md: Heat Source. None (a form that doesn't show the box, like the
    Setup Wizard's) takes web/heat_source.py's guess."""
    enclosure_ids = enclosure_ids or []
    if heat_source is None:
        heat_source = guess_heat_source(purpose, controller_kind)
    # Always On only means anything alongside controller_kind = 'none' — see CONTEXT.md: Always On.
    # Normalized (not an error) the same way a stray Target Schedule alongside a Controller Kind is
    # silently cleared below, rather than rejecting the request over a field the UI already hides.
    if controller_kind != "none":
        always_on = False
    _validate_plug(tracking_mode, tuya_device_id, tuya_local_key, target_on_time, target_off_time,
                   room_id, enclosure_ids, controller_kind, target_temp_c, target_humidity_pct, always_on,
                   target_on_time_2, target_off_time_2, target_on_time_3, target_off_time_3, plugin=plugin)
    if controller_kind != "timer":
        # Target Schedule only means anything for a Timer-Controlled Plug (see CONTEXT.md:
        # Controller Kind, Timer-Controlled; RHA-95) — not meaningful for 'none' (nothing to
        # compare a hand-switched Plug's actual behavior against) or Thermostat-/Hydrostat-
        # Controlled (see ADR 0008). Clears all 3 cycles (ADR 0057), not just Cycle 1.
        target_on_time = target_off_time = None
        target_on_time_2 = target_off_time_2 = None
        target_on_time_3 = target_off_time_3 = None
    if controller_kind != "thermostat":
        target_temp_c = None
    if controller_kind != "hydrostat":
        target_humidity_pct = None
    plugin, external_id, plugin_config = _encode_plug_identity(
        tracking_mode, tuya_device_id, tuya_local_key, tuya_ip_address, switch_dps_key,
        plugin, kasa_mac, kasa_outlet, kasa_host,
    )
    with get_connection() as conn:
        _check_external_id_available(conn, plugin, external_id)
        show_on_dashboard = _next_plug_show_on_dashboard(conn, room_id, enclosure_ids)
        cur = conn.execute(
            """INSERT INTO plug (room_id, plug_group_id, label, purpose, tracking_mode, plugin, external_id,
                                  plugin_config, show_on_dashboard, target_on_time, target_off_time, always_on,
                                  controller_kind, target_temp_c, target_humidity_pct,
                                  target_on_time_2, target_off_time_2, target_on_time_3, target_off_time_3,
                                  heat_source)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (room_id, plug_group_id, label, purpose, tracking_mode, plugin, external_id, plugin_config,
             show_on_dashboard, target_on_time or None, target_off_time or None, int(always_on),
             controller_kind, target_temp_c, target_humidity_pct,
             target_on_time_2 or None, target_off_time_2 or None, target_on_time_3 or None, target_off_time_3 or None,
             int(heat_source)),
        )
        plug_id = cur.lastrowid
        for eid in enclosure_ids:
            conn.execute("INSERT INTO plug_enclosure (plug_id, enclosure_id) VALUES (?, ?)", (plug_id, eid))
        return plug_id


def _next_plug_show_on_dashboard(conn, room_id: int | None, enclosure_ids: list[int]) -> int:
    """show_on_dashboard (see CONTEXT.md: Plug) defaults on for only the first 3 Plugs under the
    same parent — same "top 3" reasoning as create_animal()/create_sensor()'s own default, just
    scoped differently: a Plug's parent is either one Room (room_id, same as Sensor) or one-or-more
    Enclosures via plug_enclosure (see CONTEXT.md: Plug, ADR 0006) — there's no plug.enclosure_id
    column to count against directly. For an Enclosure-linked Plug (almost always exactly one
    Enclosure; "everything on one switch" is the rare case), it's shown only if EVERY Enclosure it's
    attached to still has room for another — a shared Plug shouldn't get a more generous default
    just because it touches more than one Enclosure's count."""
    if room_id is not None:
        (shown_count,) = conn.execute(
            "SELECT COUNT(*) FROM plug WHERE room_id = ? AND show_on_dashboard = 1", (room_id,)
        ).fetchone()
        return 1 if shown_count < 3 else 0
    for enclosure_id in enclosure_ids:
        (shown_count,) = conn.execute(
            """SELECT COUNT(*) FROM plug p JOIN plug_enclosure pe ON pe.plug_id = p.id
               WHERE pe.enclosure_id = ? AND p.show_on_dashboard = 1""",
            (enclosure_id,),
        ).fetchone()
        if shown_count >= 3:
            return 0
    return 1


def delete_plug(plug_id: int) -> None:
    with get_connection() as conn:
        conn.execute("DELETE FROM plug WHERE id = ?", (plug_id,))


def set_plug_dashboard_visibility(plug_id: int, show_on_dashboard: bool) -> None:
    """Toggled from a checkbox on the Plug's parent (Enclosure or Room) Admin page — see
    CONTEXT.md: Plug. Independent of update_plug() for the same reason as
    set_animal_dashboard_visibility()/set_sensor_dashboard_visibility(): a one-field,
    checkbox-driven action, not part of the full edit form."""
    with get_connection() as conn:
        conn.execute(
            "UPDATE plug SET show_on_dashboard = ? WHERE id = ?",
            (1 if show_on_dashboard else 0, plug_id),
        )


def get_plug(plug_id: int) -> dict | None:
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM plug WHERE id = ?", (plug_id,)).fetchone()
        if row is None:
            return None
        plug = _decode_plug(dict(row))
        plug["enclosure_ids"] = [r["enclosure_id"] for r in conn.execute(
            "SELECT enclosure_id FROM plug_enclosure WHERE plug_id = ?", (plug_id,)
        )]
        _attach_schedule(conn, plug)
        plug["last_command"] = _command_status(conn, plug)
        # Data Capture (see CONTEXT.md, ADR 0009) only ever exists for a Smart Plug.
        plug["latest_reading"] = _latest_plug_reading(conn, plug_id) if plug["tracking_mode"] == "smart" else None
        return plug


def _latest_plug_reading(conn, plug_id: int) -> dict | None:
    """Data Capture's most recently stored value for this Plug (see CONTEXT.md: Data Capture) — the
    first place web/ ever reads plug_reading; every other admin view shows only the on/off Command
    state, never telemetry. None if nothing's ever been captured — a Smart Plug that's never
    reported a non-empty telemetry Plugin Event (see plugins/tuya_lan/plugin.py's
    _extract_telemetry — still empty for every device model in this collection as of ADR 0009's
    landing), or one whose Auto-Update has always been paused."""
    row = conn.execute(
        "SELECT watts, volts, amps, countdown_seconds, recorded_at FROM plug_reading "
        "WHERE plug_id = ? ORDER BY recorded_at DESC LIMIT 1", (plug_id,)
    ).fetchone()
    return dict(row) if row else None


def utc_clock_to_local(recorded_at: str) -> str:
    """plug_state_transition.recorded_at is written in UTC (see plugins/common.py's
    now_observed_at()), so its time-of-day has to be converted to this machine's local time before
    it's compared with a Target Schedule or shown next to one. Returns "HH:MM"."""
    utc = datetime.strptime(recorded_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return utc.astimezone().strftime("%H:%M")


def _detect_schedule(conn, plug_id: int) -> dict:
    """Detected Schedule (see CONTEXT.md) — the time-of-day of the most recent transition to on,
    and separately to off, for a Smart Plug, in local time. Not an average across days, just the
    latest observed instance of each (see ADR 0012). Either/both come back None if that kind of
    transition has never been seen. Computed on demand from plug_state_transition, not stored."""
    on_row = conn.execute(
        """SELECT recorded_at FROM plug_state_transition WHERE plug_id = ? AND is_on = 1
           ORDER BY recorded_at DESC LIMIT 1""",
        (plug_id,),
    ).fetchone()
    off_row = conn.execute(
        """SELECT recorded_at FROM plug_state_transition WHERE plug_id = ? AND is_on = 0
           ORDER BY recorded_at DESC LIMIT 1""",
        (plug_id,),
    ).fetchone()
    return {
        "on_time": utc_clock_to_local(on_row["recorded_at"]) if on_row else None,
        "off_time": utc_clock_to_local(off_row["recorded_at"]) if off_row else None,
    }


def _attach_schedule(conn, plug: dict) -> None:
    """Attaches Detected Schedule plus, for a Timer-Controlled Plug's up-to-3 cycles (see
    CONTEXT.md: Target Schedule; ADR 0057), which configured cycle each detected time is nearest
    to — the Timer Warning comparison runs against that matched cycle, not always cycle 1. Shared
    by every place a plug dict gets built for display (get_enclosure/get_plug/list_plugs/get_room),
    which all used to duplicate this block before cycles existed."""
    if plug["tracking_mode"] == "smart" and plug["controller_kind"] == "timer":
        detected = _detect_schedule(conn, plug["id"])
    else:
        detected = {"on_time": None, "off_time": None}
    plug["detected_on_time"] = detected["on_time"]
    plug["detected_off_time"] = detected["off_time"]
    on_cycles = [plug["target_on_time"], plug["target_on_time_2"], plug["target_on_time_3"]]
    off_cycles = [plug["target_off_time"], plug["target_off_time_2"], plug["target_off_time_3"]]
    plug["matched_target_on_time"] = nearest_target_time(detected["on_time"], on_cycles)
    plug["matched_target_off_time"] = nearest_target_time(detected["off_time"], off_cycles)
    plug["has_target_schedule"] = any(on and off for on, off in zip(on_cycles, off_cycles))


_TUYA_POLL_INTERVAL_SECONDS = 5  # matches plugins/tuya_lan/plugin.py's own POLL_INTERVAL_SECONDS —
                                  # duplicated rather than imported, same isolation reasoning as
                                  # web/outbox.py's module docstring; see ADR 0014


def _command_timed_out(requested_at: str, ingest_scan_interval_seconds: int) -> bool:
    """True once roughly 2x the Ingest scan interval plus the Plugin's own poll cadence has passed
    since a Command was requested with nothing confirming it — see ADR 0014 (~15-20s with current
    defaults). Comfortably longer than a normal round trip, short enough not to leave the UI saying
    "confirming..." forever when the device was actually unreachable."""
    requested = datetime.strptime(requested_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    timeout = 2 * ingest_scan_interval_seconds + _TUYA_POLL_INTERVAL_SECONDS
    return (datetime.now(timezone.utc) - requested).total_seconds() > timeout


def _current_plug_status(conn, plug: dict) -> dict:
    """What's actually happening with this Plug right now, for the Plugs table's Status column —
    distinct from last_command (what Core last *told* it to do, which a Controller Kind or
    Schedule may have long since overridden) and from the Schedules section's target/detected
    pills. {"unreachable": bool, "is_on": bool | None} — is_on is None when there's nothing to
    report yet (a Smart Plug that's never polled, or a Manual Plug never Commanded).

    Smart Plug: the latest observed relay state (plug_state_transition), plus whether it's
    currently flagged Unreachable — reusing the exact state ingest/alerts.py's
    evaluate_plug_unreachable() already maintains (see CONTEXT.md: Unreachable), not a fresh
    live poll.
    Manual Plug: no device to observe, so its Command log entry IS the state (see CONTEXT.md:
    Command) — never Unreachable, since there's nothing to lose contact with.
    """
    if plug["tracking_mode"] != "smart":
        last = plug.get("last_command") or _command_status(conn, plug)
        return {"unreachable": False, "is_on": last["is_on"] if last else None}

    alert = conn.execute(
        "SELECT state FROM plug_alert_state WHERE plug_id = ? AND condition_kind = 'unreachable'",
        (plug["id"],),
    ).fetchone()
    unreachable = alert is not None and alert["state"] == "alerting"

    transition = conn.execute(
        "SELECT is_on FROM plug_state_transition WHERE plug_id = ? ORDER BY recorded_at DESC LIMIT 1",
        (plug["id"],),
    ).fetchone()
    return {"unreachable": unreachable, "is_on": bool(transition["is_on"]) if transition else None}


def _command_status(conn, plug: dict) -> dict | None:
    """What to show next to a Plug's on/off control — see CONTEXT.md: Command, Interruption;
    ADR 0014. None if no Command has ever been sent for this Plug.

    A Manual Plug's Command IS the fact — no relay, no round trip — so it's always "confirmed".
    A Smart Plug's Command is "confirmed" once a poll has happened since it was requested
    (plug_last_seen advanced past requested_at) and the most recently observed relay state matches
    what was commanded; "failed" once _command_timed_out with no such poll; otherwise "confirming"."""
    last = conn.execute(
        "SELECT * FROM plug_command_log WHERE plug_id = ? ORDER BY requested_at DESC, id DESC LIMIT 1",
        (plug["id"],),
    ).fetchone()
    if last is None:
        return None
    last = dict(last)

    if plug["tracking_mode"] != "smart":
        return {**last, "status": "confirmed"}

    seen = conn.execute(
        "SELECT last_seen_at FROM plug_last_seen WHERE plug_id = ?", (plug["id"],)
    ).fetchone()
    current = conn.execute(
        "SELECT is_on FROM plug_state_transition WHERE plug_id = ? ORDER BY recorded_at DESC LIMIT 1",
        (plug["id"],),
    ).fetchone()
    confirmed = (
        seen is not None and seen["last_seen_at"] >= last["requested_at"]
        and current is not None and bool(current["is_on"]) == bool(last["is_on"])
    )
    if confirmed:
        status = "confirmed"
    else:
        scan_interval = conn.execute(
            "SELECT ingest_scan_interval_seconds FROM app_setting WHERE id = 1"
        ).fetchone()["ingest_scan_interval_seconds"]
        status = "failed" if _command_timed_out(last["requested_at"], scan_interval) else "confirming"
    return {**last, "status": status}


def list_plugs() -> list[dict]:
    """For the top-level Plugs admin list — each row's parent_label describes where it lives,
    whichever side of the Room/Enclosure-set split it's on. See CONTEXT.md: Plug."""
    with get_connection() as conn:
        plugs = [_decode_plug(dict(r)) for r in conn.execute("SELECT * FROM plug ORDER BY label")]
        room_names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM room")}
        scope = visible_scope(conn)
        if scope is not None:
            own_enclosures, own_rooms = scope
            served = {}
            for row in conn.execute("SELECT plug_id, enclosure_id FROM plug_enclosure"):
                served.setdefault(row["plug_id"], set()).add(row["enclosure_id"])
            plugs = [p for p in plugs if (p["room_id"] in own_rooms if p["room_id"]
                                          else served.get(p["id"], set()) & own_enclosures)]
        for plug in plugs:
            if plug["room_id"]:
                plug["parent_label"] = f"Room: {room_names.get(plug['room_id'], '?')}"
            else:
                names = [r["name"] for r in conn.execute(
                    """SELECT e.name FROM enclosure e JOIN plug_enclosure pe ON pe.enclosure_id = e.id
                       WHERE pe.plug_id = ? ORDER BY e.name""",
                    (plug["id"],),
                )]
                plug["parent_label"] = ", ".join(names) if names else "—"
            _attach_schedule(conn, plug)
            plug["last_command"] = _command_status(conn, plug)
        return plugs


def list_sensors() -> list[dict]:
    """For the top-level Sensors admin list — each row's parent_kind/parent_label describes where
    it lives, Enclosure or Room (see CONTEXT.md: Sensor); a Sensor always belongs to exactly one,
    never both or neither (db/schema.sql's own CHECK)."""
    with get_connection() as conn:
        sensors = [_decode_sensor(dict(r)) for r in conn.execute("SELECT * FROM sensor ORDER BY label")]
        scope = visible_scope(conn)
        if scope is not None:
            own_enclosures, own_rooms = scope
            sensors = [s for s in sensors if s["enclosure_id"] in own_enclosures or s["room_id"] in own_rooms]
        enclosure_names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM enclosure")}
        room_names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM room")}
        for sensor in sensors:
            if sensor["enclosure_id"]:
                sensor["parent_kind"] = "enclosure"
                sensor["parent_label"] = enclosure_names.get(sensor["enclosure_id"], "?")
            else:
                sensor["parent_kind"] = "room"
                sensor["parent_label"] = room_names.get(sensor["room_id"], "?")
            # Each metric's own newest value — see web/queries.py's _latest_reading (CONTEXT.md: Reading).
            sensor["latest_reading"] = _latest_reading(conn, sensor)
        return sensors


def update_plug(plug_id: int, label: str, purpose: str, tracking_mode: str, switch_dps_key: str,
                 tuya_device_id: str | None, tuya_local_key: str | None, tuya_ip_address: str | None,
                 target_on_time: str | None = None, target_off_time: str | None = None,
                 room_id: int | None = None, enclosure_ids: list[int] | None = None,
                 controller_kind: str = "none", target_temp_c: float | None = None,
                 target_humidity_pct: float | None = None, auto_update_enabled: bool = True,
                 always_on: bool = False,
                 target_on_time_2: str | None = None, target_off_time_2: str | None = None,
                 target_on_time_3: str | None = None, target_off_time_3: str | None = None,
                 plugin: str = tuya_identity.PLUGIN_NAME, kasa_mac: str | None = None,
                 kasa_outlet: str | None = None, kasa_host: str | None = None,
                 heat_source: bool | None = None) -> None:
    """auto_update_enabled: see CONTEXT.md: Auto-Update. Pausing has no effect on a Manual Plug
    (there's no background collection to pause), but the column and toggle stay uniform regardless.
    heat_source: see CONTEXT.md: Heat Source; None keeps what's saved."""
    enclosure_ids = enclosure_ids or []
    if controller_kind != "none":
        always_on = False  # see create_plug's identical normalization, and CONTEXT.md: Always On
    _validate_plug(tracking_mode, tuya_device_id, tuya_local_key, target_on_time, target_off_time,
                   room_id, enclosure_ids, controller_kind, target_temp_c, target_humidity_pct, always_on,
                   target_on_time_2, target_off_time_2, target_on_time_3, target_off_time_3, plugin=plugin)
    if controller_kind != "timer":
        # see create_plug's identical normalization; clears all 3 cycles (ADR 0057).
        target_on_time = target_off_time = None
        target_on_time_2 = target_off_time_2 = None
        target_on_time_3 = target_off_time_3 = None
    if controller_kind != "thermostat":
        target_temp_c = None
    if controller_kind != "hydrostat":
        target_humidity_pct = None
    plugin, external_id, plugin_config = _encode_plug_identity(
        tracking_mode, tuya_device_id, tuya_local_key, tuya_ip_address, switch_dps_key,
        plugin, kasa_mac, kasa_outlet, kasa_host,
    )
    with get_connection() as conn:
        _check_external_id_available(conn, plugin, external_id, exclude_plug_id=plug_id)
        current = conn.execute(
            """SELECT target_on_time, target_off_time, target_on_time_2, target_off_time_2,
                      target_on_time_3, target_off_time_3, timer_ack_on_time, timer_ack_off_time
               FROM plug WHERE id = ?""",
            (plug_id,),
        ).fetchone()
        new_targets = (
            target_on_time or None, target_off_time or None,
            target_on_time_2 or None, target_off_time_2 or None,
            target_on_time_3 or None, target_off_time_3 or None,
        )
        # A cleared Timer Warning only holds against the Target Schedule it was cleared under — see
        # CONTEXT.md: Timer Warning — so changing any of its up-to-3 cycles (ADR 0057) re-arms it.
        current_targets = (
            current["target_on_time"], current["target_off_time"],
            current["target_on_time_2"], current["target_off_time_2"],
            current["target_on_time_3"], current["target_off_time_3"],
        ) if current is not None else None
        if current_targets is not None and current_targets != new_targets:
            ack_on, ack_off = None, None
        else:
            ack_on, ack_off = (current["timer_ack_on_time"], current["timer_ack_off_time"]) if current else (None, None)
        conn.execute(
            """UPDATE plug SET room_id = ?, label = ?, purpose = ?, tracking_mode = ?,
                                plugin = ?, external_id = ?, plugin_config = ?,
                                target_on_time = ?, target_off_time = ?,
                                target_on_time_2 = ?, target_off_time_2 = ?,
                                target_on_time_3 = ?, target_off_time_3 = ?,
                                always_on = ?, auto_update_enabled = ?,
                                controller_kind = ?, target_temp_c = ?, target_humidity_pct = ?,
                                timer_ack_on_time = ?, timer_ack_off_time = ? WHERE id = ?""",
            (room_id, label, purpose, tracking_mode, plugin, external_id, plugin_config,
             new_targets[0], new_targets[1], new_targets[2], new_targets[3], new_targets[4], new_targets[5],
             int(always_on),
             int(auto_update_enabled), controller_kind, target_temp_c, target_humidity_pct,
             ack_on, ack_off, plug_id),
        )
        if heat_source is not None:
            conn.execute("UPDATE plug SET heat_source = ? WHERE id = ?", (int(heat_source), plug_id))
        conn.execute("DELETE FROM plug_enclosure WHERE plug_id = ?", (plug_id,))
        for eid in enclosure_ids:
            conn.execute("INSERT INTO plug_enclosure (plug_id, enclosure_id) VALUES (?, ?)", (plug_id, eid))


def clear_timer_warning(plug_id: int) -> None:
    """Clears the Timer Warning (see CONTEXT.md: Timer Warning) for whatever Detected Schedule the
    Plug has right now — stores both detected times as acknowledged. The warning stays hidden until
    a different time gets detected, or the Target Schedule changes (update_plug() resets this)."""
    with get_connection() as conn:
        detected = _detect_schedule(conn, plug_id)
        conn.execute(
            "UPDATE plug SET timer_ack_on_time = ?, timer_ack_off_time = ? WHERE id = ?",
            (detected["on_time"], detected["off_time"], plug_id),
        )


def list_plug_groups() -> list[dict]:
    """For the top-level Plug Groups admin list — see CONTEXT.md: Plug Group; ADR 0017. Each
    group's member Plugs come back decoded the same way list_plugs() decodes standalone ones, split
    into smart_members/manual_members so the template can render the All On/All Off action against
    only the Smart ones (see CONTEXT.md: All On / All Off — Always-On Outlets never included)."""
    with get_connection() as conn:
        groups = [dict(r) for r in conn.execute("SELECT * FROM plug_group ORDER BY name")]
        room_names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM room")}
        scope = visible_scope(conn)
        if scope is not None:
            own_enclosures, own_rooms = scope
            served = {}
            for row in conn.execute("SELECT plug_group_id, enclosure_id FROM plug_group_enclosure"):
                served.setdefault(row["plug_group_id"], set()).add(row["enclosure_id"])
            groups = [g for g in groups if (g["room_id"] in own_rooms if g["room_id"]
                                            else served.get(g["id"], set()) & own_enclosures)]
        for group in groups:
            if group["room_id"]:
                group["parent_label"] = f"Room: {room_names.get(group['room_id'], '?')}"
            else:
                names = [r["name"] for r in conn.execute(
                    """SELECT e.name FROM enclosure e JOIN plug_group_enclosure pge ON pge.enclosure_id = e.id
                       WHERE pge.plug_group_id = ? ORDER BY e.name""",
                    (group["id"],),
                )]
                group["parent_label"] = ", ".join(names) if names else "—"
            members = [_decode_plug(dict(r)) for r in conn.execute(
                "SELECT * FROM plug WHERE plug_group_id = ? ORDER BY label", (group["id"],)
            )]
            for member in members:
                member["last_command"] = _command_status(conn, member)
            group["members"] = members
            group["smart_members"] = [m for m in members if m["tracking_mode"] == "smart"]
            group["manual_members"] = [m for m in members if m["tracking_mode"] != "smart"]
        return groups


def get_plug_group(plug_group_id: int) -> dict | None:
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM plug_group WHERE id = ?", (plug_group_id,)).fetchone()
        if row is None:
            return None
        group = dict(row)
        group["enclosure_ids"] = [r["enclosure_id"] for r in conn.execute(
            "SELECT enclosure_id FROM plug_group_enclosure WHERE plug_group_id = ?", (plug_group_id,)
        )]
        members = [_decode_plug(dict(r)) for r in conn.execute(
            "SELECT * FROM plug WHERE plug_group_id = ? ORDER BY label", (plug_group_id,)
        )]
        for member in members:
            member["last_command"] = _command_status(conn, member)
        group["members"] = members
        group["smart_members"] = [m for m in members if m["tracking_mode"] == "smart"]
        group["manual_members"] = [m for m in members if m["tracking_mode"] != "smart"]
        return group


def create_plug_group(name: str, room_id: int | None, enclosure_ids: list[int] | None,
                       tuya_device_id: str | None, tuya_local_key: str | None, tuya_ip_address: str | None,
                       smart_members: list[dict], manual_members: list[dict]) -> int:
    """Creates a Plug Group and all of its member Plugs in one shot, from the (currently only)
    Plug Group Template: relay-controlled + USB outlets (smart_members) plus hardwired Always-On
    Outlets (manual_members) — see CONTEXT.md: Plug Group, Plug Group Template, Always-On Outlet;
    ADR 0017.

    smart_members: [{"label", "purpose", "switch_dps_key"}, ...] — share one physical device's
    tuya_device_id/local_key/ip_address, differing only by switch_dps_key (see CONTEXT.md: External
    ID — a multi-outlet strip's outlets already share one device_id today, this just creates all of
    them at once instead of one Add Plug trip per outlet).
    manual_members: [{"label", "purpose"}, ...] — created as ordinary Manual Plugs with
    always_on=True and no device credentials (see CONTEXT.md: Always-On Outlet — reuses the
    existing Plug/Manual/Always On model as-is).

    All members inherit the Group's own room_id/enclosure_ids — there is no per-member override
    (see CONTEXT.md: Plug Group)."""
    enclosure_ids = enclosure_ids or []
    if not name.strip():
        raise ValueError("A Plug Group needs a name.")
    if bool(room_id) == bool(enclosure_ids):
        raise ValueError("A Plug Group needs exactly one parent — pick a Room, or one or more Enclosures, not both or neither.")
    if not smart_members and not manual_members:
        raise ValueError("A Plug Group needs at least one member Plug.")
    if smart_members and (not tuya_device_id or not tuya_local_key):
        raise ValueError("A Plug Group's Smart outlets need a Tuya device_id and local_key.")

    # Check every Smart member's (plugin, external_id) against what's already registered *before*
    # inserting anything — a DPS key already claimed by an existing standalone Plug (e.g. one
    # outlet registered before anyone knew it was part of a bigger strip, same situation
    # set_plug_group() exists for) would otherwise fail on plug's UNIQUE(plugin, external_id)
    # constraint partway through the loop below, leaving the Group and any already-created members
    # committed but incomplete.
    with get_connection() as conn:
        for member in smart_members:
            external_id = tuya_identity.encode_external_id(tuya_device_id, member.get("switch_dps_key", "1"))
            existing = conn.execute(
                "SELECT id, label FROM plug WHERE plugin = ? AND external_id = ?",
                (tuya_identity.PLUGIN_NAME, external_id),
            ).fetchone()
            if existing is not None:
                raise ValueError(
                    f"DPS key {member.get('switch_dps_key', '1')!r} is already registered as Plug "
                    f"{existing['label']!r} (id {existing['id']}) — remove it from this Group's form, "
                    f"then attach that existing Plug to the Group afterward from its own Edit Plug page."
                )

    with get_connection() as conn:
        cur = conn.execute("INSERT INTO plug_group (name, room_id) VALUES (?, ?)", (name.strip(), room_id))
        group_id = cur.lastrowid
        for eid in enclosure_ids:
            conn.execute(
                "INSERT INTO plug_group_enclosure (plug_group_id, enclosure_id) VALUES (?, ?)",
                (group_id, eid),
            )

    for member in smart_members:
        create_plug(
            member["label"], member["purpose"], "smart", tuya_device_id, tuya_local_key, tuya_ip_address,
            member.get("switch_dps_key", "1"), room_id=room_id, enclosure_ids=enclosure_ids,
            plug_group_id=group_id,
        )
    for member in manual_members:
        create_plug(
            member["label"], member["purpose"], "manual", None, None, None,
            room_id=room_id, enclosure_ids=enclosure_ids, always_on=True, plug_group_id=group_id,
        )
    return group_id


def delete_plug_group(plug_group_id: int) -> None:
    """Ungroups member Plugs rather than deleting them — plug.plug_group_id is ON DELETE SET NULL
    (see db/schema.sql, CONTEXT.md: Plug Group — same "never destroy device history over an
    organizational action" precedent as Enclosure deletion falling back to Unassigned). No explicit
    UPDATE needed here; the FK's ON DELETE SET NULL does it as part of this same DELETE."""
    with get_connection() as conn:
        conn.execute("DELETE FROM plug_group WHERE id = ?", (plug_group_id,))


def add_plug_to_group(plug_group_id: int, label: str, purpose: str, tracking_mode: str,
                       switch_dps_key: str = "1") -> int:
    """Adds a brand-new member Plug directly into an existing Plug Group — see CONTEXT.md: Plug
    Group; ADR 0017. The one-step counterpart to create_plug() + set_plug_group(): inherits the
    Group's own Room/Enclosure assignment, and for a Smart outlet, the shared Tuya
    device_id/local_key/ip_address from whichever existing Smart member already has them (a
    Group's outlets are, by definition, one physical device sharing one device_id — see CONTEXT.md:
    External ID) — the caller only ever supplies the new outlet's own switch_dps_key.

    A Manual outlet added this way is always created as an Always-On Outlet (see CONTEXT.md) —
    there's no other kind of Manual Plug Group member in this model, so always_on is forced True
    rather than exposed as a separate choice here."""
    with get_connection() as conn:
        group = conn.execute("SELECT room_id FROM plug_group WHERE id = ?", (plug_group_id,)).fetchone()
        if group is None:
            raise ValueError(f"No such Plug Group: {plug_group_id}")
        room_id = group["room_id"]
        enclosure_ids = [r["enclosure_id"] for r in conn.execute(
            "SELECT enclosure_id FROM plug_group_enclosure WHERE plug_group_id = ?", (plug_group_id,)
        )]
        tuya_device_id = tuya_local_key = tuya_ip_address = None
        if tracking_mode == "smart":
            existing_smart = conn.execute(
                "SELECT external_id, plugin_config FROM plug WHERE plug_group_id = ? AND tracking_mode = 'smart' LIMIT 1",
                (plug_group_id,),
            ).fetchone()
            if existing_smart is None:
                raise ValueError(
                    "This Plug Group has no Smart outlet yet to inherit Tuya credentials from — add "
                    "its first Smart outlet the ordinary way (device_id/local_key filled in), then "
                    "attach it to the Group from its own Edit Plug page."
                )
            tuya_device_id, _ = tuya_identity.decode_external_id(existing_smart["external_id"])
            config = tuya_identity.unpack_config(existing_smart["plugin_config"])
            tuya_local_key = config["local_key"]
            tuya_ip_address = config["ip_address"]

    return create_plug(
        label, purpose, tracking_mode, tuya_device_id, tuya_local_key, tuya_ip_address,
        switch_dps_key, room_id=room_id, enclosure_ids=enclosure_ids,
        always_on=(tracking_mode != "smart"), plug_group_id=plug_group_id,
    )


def set_plug_group(plug_id: int, plug_group_id: int | None) -> None:
    """Attaches an existing standalone Plug to a Plug Group, or detaches it (plug_group_id=None) —
    see CONTEXT.md: Plug Group; ADR 0017. Covers the case create_plug_group() doesn't: a Plug
    registered before its Group existed (e.g. the first outlet found on a multi-outlet device,
    added the ordinary one-at-a-time way before anyone knew it was part of a bigger strip).

    Attaching copies the Group's own room_id/enclosure_ids onto the Plug — the Group is the source
    of truth for a member's parent, same as every member created directly by create_plug_group()
    already gets (see CONTEXT.md: Plug Group — no per-member override). Detaching leaves the Plug's
    current parent alone; only its Group membership clears."""
    with get_connection() as conn:
        if plug_group_id is None:
            conn.execute("UPDATE plug SET plug_group_id = NULL WHERE id = ?", (plug_id,))
            return
        group = conn.execute("SELECT room_id FROM plug_group WHERE id = ?", (plug_group_id,)).fetchone()
        if group is None:
            raise ValueError(f"No such Plug Group: {plug_group_id}")
        enclosure_ids = [r["enclosure_id"] for r in conn.execute(
            "SELECT enclosure_id FROM plug_group_enclosure WHERE plug_group_id = ?", (plug_group_id,)
        )]
        conn.execute(
            "UPDATE plug SET plug_group_id = ?, room_id = ? WHERE id = ?",
            (plug_group_id, group["room_id"], plug_id),
        )
        conn.execute("DELETE FROM plug_enclosure WHERE plug_id = ?", (plug_id,))
        for eid in enclosure_ids:
            conn.execute("INSERT INTO plug_enclosure (plug_id, enclosure_id) VALUES (?, ?)", (plug_id, eid))


def send_plug_group_command(plug_group_id: int, is_on: bool) -> list[dict]:
    """The Plug Group's All On/All Off action (see CONTEXT.md: All On / All Off; ADR 0017) — fans
    out an ordinary send_plug_command() to every Smart member (the relay-controlled and USB
    outlets), mirroring the strip's physical master button. Always-On Outlets are never included —
    they have no relay to command. Not a new Outbox/Plugin-level concept, just N existing Commands."""
    with get_connection() as conn:
        member_ids = [r["id"] for r in conn.execute(
            "SELECT id FROM plug WHERE plug_group_id = ? AND tracking_mode = 'smart'", (plug_group_id,)
        )]
    return [send_plug_command(plug_id, is_on) for plug_id in member_ids]


def send_plug_command(plug_id: int, is_on: bool, note: str | None = None) -> dict:
    """Sends a Command to one Plug, Smart or Manual alike — see CONTEXT.md: Command, Interruption;
    ADR 0014. Always logs one plug_command_log row; a Smart Plug additionally gets an Outbox file
    dropped for its own Plugin to execute on its next poll (a Manual Plug's row IS the whole
    action — there's no hardware behind it to actually command).

    A Command counts as an Interruption iff the Plug has a determined setting at the moment it's
    sent — any Controller Kind other than 'none' (Timer/Thermostat/Hydrostat all count; a Target
    Schedule is itself only ever set alongside 'timer' — see CONTEXT.md: Controller Kind,
    Timer-Controlled; RHA-95). Only an Interruption's `note` is meaningful; a plain toggle's is
    ignored even if one was passed.

    Sending a Command to a Smart Plug whose Auto-Update is currently paused resumes Auto-Update as
    a side effect (see CONTEXT.md: Auto-Update) — otherwise the confirming plug_state event would
    be silently dropped by Ingest's own auto_update_enabled = 1 gate.

    A Smart Plug whose Plugin is deactivated (see CONTEXT.md: Active Plugin) refuses outright rather
    than logging a Command nothing will ever execute — a Manual Plug has no Plugin to check, so it's
    never blocked here."""
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM plug WHERE id = ?", (plug_id,)).fetchone()
        if row is None:
            raise ValueError(f"No such Plug: {plug_id}")
        plug = dict(row)
        if plug["tracking_mode"] == "smart" and not is_plugin_active(plug["plugin"]):
            raise ValueError(f"{plug['plugin']} is deactivated — reactivate it in Admin before sending commands.")
        is_interruption = plug["controller_kind"] != "none"
        cur = conn.execute(
            "INSERT INTO plug_command_log (plug_id, is_on, is_interruption, note) VALUES (?, ?, ?, ?)",
            (plug_id, int(is_on), int(is_interruption), note if is_interruption else None),
        )
        log_id = cur.lastrowid
        if plug["tracking_mode"] == "smart" and not plug["auto_update_enabled"]:
            conn.execute("UPDATE plug SET auto_update_enabled = 1 WHERE id = ?", (plug_id,))
    # Outbox write happens after the connection above closes — same reasoning as
    # ingest/ingest.py::_apply_event calling alerts.* only once its own connection is closed
    # (this app's non-WAL journal mode means a same-process connection can't stay open while
    # another one writes without risking "database is locked").
    if plug["tracking_mode"] == "smart":
        write_command(plug["plugin"], plug["external_id"], is_on, request_id=log_id)
    return {"id": log_id, "is_interruption": is_interruption}


def list_rooms() -> list[dict]:
    """Every Room, for Room pickers: a Keeper may move their own Enclosure into any Room (see
    CONTEXT.md: Room). Pages that show Rooms themselves use list_visible_rooms()."""
    with get_connection() as conn:
        # Same user drag-set order as the dashboard (see web/queries.py's reorder_rooms()), so the
        # Rooms table and every Room picker match it; `name` only breaks sort_order ties.
        return [dict(row) for row in conn.execute("SELECT * FROM room ORDER BY sort_order, name")]


def create_room(name: str) -> int:
    with get_connection() as conn:
        # Appends to the end of the dashboard's drag-ordered Room list (see CONTEXT.md: Room;
        # web/queries.py's reorder_rooms()) rather than defaulting to sort_order 0, which would
        # jump a brand-new Room to the front.
        (next_order,) = conn.execute("SELECT COALESCE(MAX(sort_order), -1) + 1 FROM room").fetchone()
        cur = conn.execute("INSERT INTO room (name, sort_order) VALUES (?, ?)", (name, next_order))
        return cur.lastrowid


def get_room(room_id: int) -> dict | None:
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM room WHERE id = ?", (room_id,)).fetchone()
        if row is None:
            return None
        room = dict(row)
        room["sensors"] = [_decode_sensor(dict(r)) for r in conn.execute("SELECT * FROM sensor WHERE room_id = ? ORDER BY label", (room_id,))]
        for sensor in room["sensors"]:
            # Same helper as get_enclosure() above — a Room Sensor only ever tracks temp/humidity in
            # practice (create_room_sensor() never writes the others), so this stays uniform with it.
            sensor["latest_reading"] = _latest_reading(conn, sensor)
            sensor["sparklines"] = _sparklines(conn, sensor, sensor["latest_reading"])
        room["plugs"] = [_decode_plug(dict(r)) for r in conn.execute("SELECT * FROM plug WHERE room_id = ? ORDER BY label", (room_id,))]
        for plug in room["plugs"]:
            _attach_schedule(conn, plug)
            plug["last_command"] = _command_status(conn, plug)
            plug["current_status"] = _current_plug_status(conn, plug)
        clause, params = scope_sql("e")
        room["enclosures"] = [dict(r) for r in conn.execute(
            f"SELECT e.* FROM enclosure e WHERE e.room_id = ?{clause} ORDER BY e.name", (room_id, *params))]
        return room


def list_visible_rooms() -> list[dict]:
    """The Rooms the viewer sees: all of them for the Admin; for a Keeper, only those holding one
    of their own Enclosures (see CONTEXT.md: Room)."""
    rooms = list_rooms()
    with get_connection() as conn:
        scope = visible_scope(conn)
    if scope is None:
        return rooms
    return [room for room in rooms if room["id"] in scope[1]]


def _validate_light_schedule(light_on_time: str | None, light_off_time: str | None) -> None:
    """See CONTEXT.md: Light Schedule."""
    if bool(light_on_time) != bool(light_off_time):
        raise ValueError("Enter both a light on-time and off-time, or leave both blank.")


def update_room(room_id: int, name: str, light_on_time: str | None, light_off_time: str | None,
                 light_notes: str | None) -> None:
    _validate_light_schedule(light_on_time, light_off_time)
    with get_connection() as conn:
        conn.execute(
            "UPDATE room SET name = ?, light_on_time = ?, light_off_time = ?, light_notes = ? WHERE id = ?",
            (name, light_on_time or None, light_off_time or None, light_notes or None, room_id),
        )


def delete_room(room_id: int) -> None:
    # Cascades to the Room's own Sensors; Enclosures that belonged to it get room_id set NULL
    # (un-assigned, not deleted) via the FK's ON DELETE SET NULL — see ADR 0004.
    with get_connection() as conn:
        conn.execute("DELETE FROM room WHERE id = ?", (room_id,))


def get_settings() -> dict:
    """App-wide settings — a single row (see CONTEXT.md: Refresh, ADR 0005)."""
    with get_connection() as conn:
        return dict(conn.execute("SELECT * FROM app_setting WHERE id = 1").fetchone())


def update_settings(ble_refresh_timeout_seconds: int, alert_debounce_minutes: int,
                     ntfy_server_url: str | None,
                     schedule_drift_threshold_minutes: int = 15) -> None:
    """See CONTEXT.md: Refresh (ADR 0005), Alert Debounce (ADR 0010), Timer Warning (ADR 0012).
    ntfy_server_url left blank disables Send Alert delivery entirely — see ingest/alerts.py, which
    just logs to the console instead of sending in that case. Each account sets its own ntfy topic
    on its Account page (RHA-134)."""
    if ble_refresh_timeout_seconds < 1:
        raise ValueError("Refresh Timeout needs to be at least 1 second.")
    if alert_debounce_minutes < 1:
        raise ValueError("Alert Debounce needs to be at least 1 minute.")
    if schedule_drift_threshold_minutes < 1:
        raise ValueError("Schedule Drift Threshold needs to be at least 1 minute.")
    with get_connection() as conn:
        conn.execute(
            """UPDATE app_setting SET ble_refresh_timeout_seconds = ?, alert_debounce_minutes = ?,
                                       ntfy_server_url = ?,
                                       schedule_drift_threshold_minutes = ? WHERE id = 1""",
            (ble_refresh_timeout_seconds, alert_debounce_minutes, ntfy_server_url or None,
             schedule_drift_threshold_minutes),
        )
