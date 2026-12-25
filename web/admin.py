"""Admin UI routes — the browser-based counterpart to tools/register_device.py.

Target temps are entered/shown in Fahrenheit here (matching how you actually think about
enclosure temps) and converted to Celsius for storage, since the schema's canonical unit is
Celsius (the Govee sensors' native unit — see plugins/govee_ble/protocol.py).
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlencode

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from active_plugins import is_plugin_active
from app_paths import APP_ROOT
from schemas import enclosure_types as et
from schemas import species_profile_kb as skb
from web import admin_queries as q
from web import auth_queries as authq
from web.auth import is_admin, require_admin
from web import ownership as own
from web import gene_catalog_queries as gcq
from web import genetics_queries as genq
from web import lineage_queries as linq
from web import graphs_queries as gq
from web import plugin_catalog
from web import plugin_queries as pq
from web import mailer
from web.heat_source import HEAT_SOURCE_PATTERN
from web import status_report
from web import species_kb_queries as skq
from web import view_data_queries as vd
from web.govee_refresh import discover_govee, refresh_sensors
from web.plug_probe import probe_plug
from web.queries import (
    ANIMAL_CONDITION_LABELS, ANIMAL_CONDITIONS, CARE_EVENT_KINDS, FEEDING_RESULT_LABELS, FEEDING_RESULTS,
    PERIOD_SLOT_HHMM, PREY_STATE_LABELS, PREY_STATES, SHED_COMPLETENESS, SHED_COMPLETENESS_LABELS,
    SHED_STUCK_LOCATION_LABELS, SHED_STUCK_LOCATIONS, log_care_event, log_reading,
)
from web.status import acknowledged_drift_status, care_interval_status, schedule_drift_status, target_range_status
from web.theme import install as install_theme

_WEB_DIR = APP_ROOT / "web"
router = APIRouter(prefix="/admin")
templates = Jinja2Templates(directory=_WEB_DIR / "templates")
install_theme(templates)  # data-theme on <html> (see web/theme.py; RHA-118)
templates.env.globals["care_interval_status"] = care_interval_status
# Heat Source (RHA-136): the Add Plug form pre-ticks its box with the same guess as the server.
templates.env.globals["HEAT_SOURCE_PATTERN"] = HEAT_SOURCE_PATTERN
templates.env.globals["target_range_status"] = target_range_status
templates.env.globals["schedule_drift_status"] = schedule_drift_status
templates.env.globals["acknowledged_drift_status"] = acknowledged_drift_status
templates.env.globals["ENCLOSURE_TYPES"] = et.ENCLOSURE_TYPES
templates.env.globals["ENCLOSURE_TYPE_LABELS"] = et.ENCLOSURE_TYPE_LABELS
templates.env.globals["target_range_metrics_for"] = et.target_range_metrics_for
templates.env.globals["TARGET_RANGE_METRICS"] = et.TARGET_RANGE_METRICS
templates.env.globals["is_plugin_active"] = is_plugin_active
# Cache-busting for /static/app.js and /static/style.css (see web/main.py's identical setup and
# comment) — this router has its own separate Jinja2Templates instance, so its own globals need
# this too; missing it here left every admin_*.html page rendering "?v=" (empty) instead of a real
# version, silently defeating the cache-busting these pages' <link>/<script> tags already expect.
templates.env.globals["asset_version"] = str(int(
    max(f.stat().st_mtime for f in (_WEB_DIR / "static").iterdir() if f.is_file())
))
# See web/main.py's identical filter + comment — Graphs (graphs.html) needs this too.
templates.env.filters["tojson"] = json.dumps


def _add_retry(request: Request) -> dict | None:
    """A just-failed Add's attempted date/period_slot/time, carried back via the error redirect's
    query params (see CONTEXT.md: View Data, Period Slot; ADR 0034) — None on a plain page visit."""
    date = request.query_params.get("date")
    if not date:
        return None
    return {
        "date": date,
        "period_slot": request.query_params.get("period_slot", ""),
        "time": request.query_params.get("time", ""),
    }


def _f_to_c(fahrenheit: float | None) -> float | None:
    return None if fahrenheit is None else (fahrenheit - 32) * 5 / 9


def _c_to_f(celsius: float | None) -> float | None:
    return None if celsius is None else celsius * 9 / 5 + 32


templates.env.filters["c_to_f"] = _c_to_f


def _clock_12h(hhmm: str | None) -> str | None:
    """Shows a stored 24-hour "HH:MM" time as "8:00 AM" for the Schedules pills. Anything that isn't
    a parseable time (None, empty, a stray value) is returned unchanged so the template can still
    fall back to its "—" placeholder."""
    try:
        when = datetime.strptime(hhmm, "%H:%M")
    except (TypeError, ValueError):
        return hhmm
    return f"{when.hour % 12 or 12}:{when.minute:02d} {'AM' if when.hour < 12 else 'PM'}"


templates.env.filters["clock_12h"] = _clock_12h


def _utc_stamp_as_clock(recorded_at: str | None) -> str | None:
    """A UTC "YYYY-MM-DD HH:MM:SS" stamp (command requests, plug readings — see plugins/common.py and
    web/outbox.py) shown as the local 12-hour time, e.g. "6:05 PM"."""
    if not recorded_at:
        return recorded_at
    return _clock_12h(q.utc_clock_to_local(recorded_at))


templates.env.filters["utc_clock"] = _utc_stamp_as_clock


def _sensor_target_ranges(
    temp_min_f: float | None, temp_max_f: float | None, humidity_min: float | None, humidity_max: float | None,
    uvb_min: float | None, uvb_max: float | None,
    ph_min: float | None, ph_max: float | None, tds_min: float | None, tds_max: float | None,
    nitrate_min: float | None, nitrate_max: float | None,
    specific_gravity_min: float | None, specific_gravity_max: float | None,
    salinity_min: float | None, salinity_max: float | None, alkalinity_min: float | None, alkalinity_max: float | None,
    calcium_min: float | None, calcium_max: float | None, magnesium_min: float | None, magnesium_max: float | None,
    phosphate_min: float | None, phosphate_max: float | None,
) -> q.TargetRanges:
    """Assembles the schemas.enclosure_types-shaped target_ranges dict (see schemas/enclosure_types.py)
    from the Sensor form's many individual Form() fields. Only temperature gets a unit conversion
    (stored as Celsius, entered/shown as Fahrenheit) — every other metric is already the stored unit."""
    return {
        "temperature": (_f_to_c(temp_min_f), _f_to_c(temp_max_f)),
        "humidity": (humidity_min, humidity_max),
        "uvb": (uvb_min, uvb_max),
        "ph": (ph_min, ph_max),
        "tds": (tds_min, tds_max),
        "nitrate": (nitrate_min, nitrate_max),
        "specific_gravity": (specific_gravity_min, specific_gravity_max),
        "salinity": (salinity_min, salinity_max),
        "alkalinity": (alkalinity_min, alkalinity_max),
        "calcium": (calcium_min, calcium_max),
        "magnesium": (magnesium_min, magnesium_max),
        "phosphate": (phosphate_min, phosphate_max),
    }


def _sensor_volatility(
    volatility_temperature: str, volatility_humidity: str, volatility_uvb: str, volatility_ph: str,
    volatility_tds: str, volatility_nitrate: str,
    volatility_specific_gravity: str, volatility_salinity: str, volatility_alkalinity: str,
    volatility_calcium: str, volatility_magnesium: str, volatility_phosphate: str,
) -> q.Volatility:
    """Assembles the schemas.enclosure_types-shaped Volatility dict (see CONTEXT.md: Volatility;
    ADR 0025) from the Sensor form's per-metric <select> fields — "" (Default), "fast", or "slow".
    Same one-param-per-metric shape as _sensor_target_ranges() above, for the same reason."""
    return {
        "temperature": volatility_temperature or None,
        "humidity": volatility_humidity or None,
        "uvb": volatility_uvb or None,
        "ph": volatility_ph or None,
        "tds": volatility_tds or None,
        "nitrate": volatility_nitrate or None,
        "specific_gravity": volatility_specific_gravity or None,
        "salinity": volatility_salinity or None,
        "alkalinity": volatility_alkalinity or None,
        "calcium": volatility_calcium or None,
        "magnesium": volatility_magnesium or None,
        "phosphate": volatility_phosphate or None,
    }


@router.get("/")
def admin_index(request: Request):
    # enclosures/rooms/plug_groups here are for the Add Sensor/Add Plug forms' own Belongs-to/Plug-
    # Group pickers (see ADR 0055), not for listing anything — plug_groups also backs the Plug
    # Groups table above them.
    context = {
        "sensors": q.list_sensors(), "plugs": q.list_plugs(),
        "plug_groups": q.list_plug_groups(),
        "enclosures": q.list_enclosures(), "rooms": q.list_rooms(),
        "settings": q.get_settings(),
        "error": request.query_params.get("error"),
    }
    context.update(skq.species_profile_js_context())
    return templates.TemplateResponse(request, "admin_index.html", context)


@router.get("/app")
def admin_app(request: Request):
    # See CONTEXT.md: App Admin; ADR 0048/0049/0055/0065. Admin-only, and holds only what the Admin
    # alone may do: Users, Knowledge Base, Gene Catalog, Plugins and App Settings. Every "Add X"
    # form lives next to the table it adds to instead (Enclosures: Room, Enclosure, Animal, Add New
    # Pet, Backfill; Devices: Sensor, Plug, Plug Group; RHA-131).
    context = {
        "plugins": plugin_catalog.list_plugins(),
        "settings": q.get_settings(),
        # Email for Status Reports (RHA-135; ADR 0066).
        "mail": status_report.mail_settings(), "mail_presets": mailer.PRESETS, "outlook_note": mailer.OUTLOOK_NOTE,
        "users": authq.list_users(), "current_user": request.state.user,
        "error": request.query_params.get("error"),
        "notice": request.query_params.get("notice"),
    }
    return templates.TemplateResponse(request, "admin_app.html", context)


@router.post("/app/users")
def admin_create_user(username: str = Form(...), password: str = Form(...)):
    """Adds a Keeper. The Admin is created only at first-run setup or by a handover (ADR 0065)."""
    try:
        authq.create_user(username, password, "keeper")
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/app/?error={quote(str(exc))}", status_code=303)
    authq.log_audit("user_created", detail=f"{username} (keeper)")
    return RedirectResponse(url=f"/admin/app/?notice={quote(f'Created user {username}.')}#users", status_code=303)


@router.post("/app/users/{user_id}/active")
def admin_set_user_active(request: Request, user_id: int, is_active: bool = Form(...)):
    try:
        authq.set_user_active(user_id, is_active)
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/app/?error={quote(str(exc))}#users", status_code=303)
    authq.log_audit(
        "user_enabled" if is_active else "user_disabled",
        actor_user_id=request.state.user["id"], detail=f"user {user_id}",
    )
    return RedirectResponse(url="/admin/app/#users", status_code=303)


@router.post("/app/users/{user_id}/make-admin")
def admin_hand_over_admin(request: Request, user_id: int):
    """Hands the install's one Admin role to a Keeper; the current Admin becomes a Keeper and so
    can no longer open App Admin, hence the redirect to the Dashboard (see ADR 0065)."""
    try:
        authq.hand_over_admin(request.state.user["id"], user_id)
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/app/?error={quote(str(exc))}#users", status_code=303)
    authq.log_audit(
        "admin_handed_over", actor_user_id=request.state.user["id"], detail=f"user {user_id}",
    )
    return RedirectResponse(url="/", status_code=303)


@router.post("/app/users/{user_id}/reset-password")
def admin_reset_user_password(request: Request, user_id: int, new_password: str = Form(...)):
    try:
        authq.reset_user_password(user_id, new_password)
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/app/?error={quote(str(exc))}#users", status_code=303)
    authq.log_audit(
        "password_reset", actor_user_id=request.state.user["id"], detail=f"user {user_id}",
    )
    return RedirectResponse(url=f"/admin/app/?notice={quote('Password reset.')}#users", status_code=303)


def _plugin_page_url(name: str, *, error: str | None = None, notice: str | None = None, anchor: str = "") -> str:
    query = f"?error={quote(error)}" if error else (f"?notice={quote(notice)}" if notice else "")
    return f"/admin/plugins/{quote(name)}{query}{anchor}"


def _plugin_or_404(name: str):
    plugin = plugin_catalog.get_plugin(name)
    if plugin is None:
        raise HTTPException(status_code=404, detail=f"No such Plugin: {name}")
    return plugin


@router.get("/plugins/{name}")
def admin_plugin_settings(request: Request, name: str):
    """A Plugin's own Settings page (see CONTEXT.md: Plugin Settings Page; ADR 0061) — everything
    about one Plugin in one place: what it does and doesn't do (from its manifest), Activate/
    Deactivate, its own settings fields, and, for a Plugin with discovery, a Scan that lists every
    reachable device so each can be named (a Known Device) before or after it's registered."""
    plugin = _plugin_or_404(name)
    context = {
        "plugin": plugin,
        "settings_view": pq.public_plugin_settings(name, plugin.settings) if plugin.valid else {},
        "known_devices": pq.list_known_devices(name) if plugin.kind == "device" else [],
        "error": request.query_params.get("error"),
        "notice": request.query_params.get("notice"),
    }
    return templates.TemplateResponse(request, "admin_plugin.html", context)


@router.post("/plugins/{name}/activate")
def admin_activate_plugin(name: str):
    # See CONTEXT.md: Active Plugin, Plugin Contract; ADR 0045 — activation is one atomic action:
    # the Plugin's own init.activate() runs first, and only on success does plugin_catalog actually
    # add it to data/active_plugins.json, so there's never a state where a Plugin is listed Active
    # but its init never ran. Refused outright for a Plugin that fails the Plugin Standard (ADR 0061).
    plugin = _plugin_or_404(name)
    try:
        plugin_catalog.activate_plugin(name)
    except ValueError as exc:
        return RedirectResponse(url=_plugin_page_url(name, error=str(exc)), status_code=303)
    # A real action took place (a Skill's AI Assistant connection becomes available; a device
    # Plugin's Sensors/Plugs start being allowed to update again) — see ADR 0052, this gets a notice.
    if name == "husbandry_assistant":
        # Activating installs nothing (ADR 0070), so say so and point at the page's connect button.
        notice = (f"{plugin.display_name} activated. This doesn't install it in your AI Assistant. "
                  "If you haven't done that yet, click Connect your AI Assistant below.")
    elif plugin.kind == "skill":
        notice = f"{plugin.display_name} activated — connect your AI Assistant to start using it."
    else:
        notice = f"{plugin.display_name} activated — its Sensors/Plugs will resume background updates, and Refresh/Plug commands are allowed again."
    return RedirectResponse(url=_plugin_page_url(name, notice=notice), status_code=303)


@router.post("/plugins/{name}/deactivate")
def admin_deactivate_plugin(name: str):
    plugin = _plugin_or_404(name)
    try:
        plugin_catalog.deactivate_plugin(name)
    except ValueError as exc:
        return RedirectResponse(url=_plugin_page_url(name, error=str(exc)), status_code=303)
    if plugin.kind == "skill":
        notice = f"{plugin.display_name} deactivated — your AI Assistant can no longer read or log your records."
    else:
        notice = f"{plugin.display_name} deactivated — its Sensors/Plugs stop updating, and Refresh/Plug commands are now blocked."
    return RedirectResponse(url=_plugin_page_url(name, notice=notice), status_code=303)


@router.post("/plugins/{name}/settings")
async def admin_save_plugin_settings(request: Request, name: str):
    """Saves the fields declared in the Plugin's manifest "settings" (see
    pq.save_plugin_settings for the blank-secret-keeps-it rule)."""
    plugin = _plugin_or_404(name)
    if not plugin.valid:
        return RedirectResponse(url=_plugin_page_url(name, error="Fix this Plugin's problems before saving settings."), status_code=303)
    form = await request.form()
    submitted = {f["key"]: str(form.get(f["key"], "")) for f in plugin.settings}
    clear = {f["key"] for f in plugin.settings if f["type"] == "secret" and form.get(f"clear__{f['key']}")}
    try:
        pq.save_plugin_settings(name, plugin.settings, submitted, clear)
    except ValueError as exc:
        return RedirectResponse(url=_plugin_page_url(name, error=str(exc), anchor="#settings"), status_code=303)
    return RedirectResponse(url=_plugin_page_url(name, notice="Settings saved.", anchor="#settings"), status_code=303)


@router.post("/plugins/{name}/discover")
async def admin_plugin_discover(name: str):
    """Backs the Settings page's Scan button — a JSON endpoint (same exception to the
    redirect-and-redisplay convention as /sensors/discover, ADR 0029: the user may be partway
    through naming a long list). Each found device is marked with its saved name/registration, if
    any. Writes nothing; naming is a separate POST."""
    plugin = _plugin_or_404(name)
    if not plugin.valid or not plugin.discovery:
        return JSONResponse({"error": f"{plugin.display_name} doesn't support scanning for devices."}, status_code=400)
    settings = pq.get_plugin_settings(name)
    missing = [k for k in plugin.discovery.get("requires_settings", []) if not settings.get(k)]
    if missing:
        labels = [f["label"] for f in plugin.settings if f["key"] in missing]
        return JSONResponse({"error": f"Fill in {', '.join(labels)} under Settings below first."}, status_code=400)
    try:
        found = await plugin_catalog.run_discovery(name, settings, pq.list_known_devices(name))
    except Exception as exc:  # a Plugin's own message is meant to be shown as-is (docs/plugin-standard.md)
        return JSONResponse({"error": f"Scan failed: {exc}"}, status_code=502)
    known = {d["external_id"]: d for d in pq.list_known_devices(name)}
    devices = []
    for device in found:
        saved = known.get(device["external_id"])
        devices.append({
            "external_id": device["external_id"],
            "name": saved["name"] if saved else "",
            "suggested_name": device.get("suggested_name") or device["external_id"],
            "summary": device.get("summary") or "",
            "plugin_config": device.get("plugin_config"),
            "registered": saved["registered"] if saved else None,
            # For a Plug/Sensor form's own Discover Devices button (onDiscoverPluginClick in
            # app.js): which form fields to fill when this device is picked.
            "fields": plugin_catalog.registration_fields(name, device["external_id"], device.get("plugin_config")),
        })
    return JSONResponse({"devices": devices})


@router.post("/plugins/{name}/import")
async def admin_import_known_devices(request: Request, name: str, file: UploadFile = File(...)):
    """Backs the Settings page's import box (manifest device_import; ADR 0064), e.g. tuya_lan's Key
    File. The upload is parsed in memory by the Plugin and never stored; only the devices it
    yields are saved, as Known Devices. Admin-only: the file carries device keys."""
    require_admin(request)
    plugin = _plugin_or_404(name)
    content = await file.read(1_000_001)
    try:
        result = plugin_catalog.run_import(name, content)
    except ValueError as exc:
        return RedirectResponse(url=_plugin_page_url(name, error=str(exc), anchor="#devices"), status_code=303)
    saved = pq.import_known_devices(name, result["devices"], plugin_catalog.device_of(name))
    return RedirectResponse(url=_plugin_page_url(name, notice=_import_notice(plugin, result, saved), anchor="#devices"),
                            status_code=303)


def _import_notice(plugin, result: dict, saved: dict) -> str:
    strips = sum(1 for d in result["devices"] if d.get("is_strip"))
    plugs = len(result["devices"]) - strips
    parts = [f"Imported {plugs} plug{'s' if plugs != 1 else ''}"
             + (f" and {strips} power strip{'s' if strips != 1 else ''}" if strips else "")
             + (f" ({len(saved['added'])} new)" if saved["added"] else " (none new)") + "."]
    if saved["updated"]:
        names = ", ".join(sorted(set(saved["updated"])))
        parts.append(f"Updated the key for: {names}.")
    if result["skipped"]:
        skipped = "; ".join(f"{s['name']} ({s['reason']})" for s in result["skipped"])
        parts.append(f"Skipped {len(result['skipped'])}: {skipped}.")
    if plugin.device_import.get("after_import"):
        parts.append(plugin.device_import["after_import"])
    return " ".join(parts)


@router.post("/plugins/{name}/devices")
async def admin_save_known_device(request: Request, name: str):
    """Names one device, from either a scan result (JSON, carries plugin_config/summary) or the
    saved-devices table (a plain form, name only)."""
    plugin = _plugin_or_404(name)
    if plugin.kind != "device":
        raise HTTPException(status_code=400, detail="Only device Plugins have devices.")
    is_json = request.headers.get("content-type", "").startswith("application/json")
    data = await request.json() if is_json else dict(await request.form())
    try:
        pq.save_known_device(
            name, str(data.get("external_id", "")), str(data.get("name", "")),
            plugin_config=data.get("plugin_config") if is_json else None,
            summary=(data.get("summary") or None) if is_json else None,
            seen=is_json,
        )
    except ValueError as exc:
        if is_json:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return RedirectResponse(url=_plugin_page_url(name, error=str(exc), anchor="#devices"), status_code=303)
    if is_json:
        return JSONResponse({"ok": True})
    return RedirectResponse(url=_plugin_page_url(name, notice="Name saved.", anchor="#devices"), status_code=303)


@router.post("/plugins/{name}/devices/forget")
def admin_forget_known_device(name: str, external_id: str = Form(...)):
    _plugin_or_404(name)
    pq.forget_known_device(name, external_id)
    return RedirectResponse(url=_plugin_page_url(name, notice="Removed from the named list.", anchor="#devices"), status_code=303)


@router.get("/plugins/{name}/known-devices")
def admin_plugin_known_devices(name: str):
    """For the Add Sensor/Add Plug forms' "Named devices" picker (web/static/app.js): every named,
    not-yet-registered device, with the form fields to fill in for it (from the Plugin's own
    discover.registration_fields — Core never decodes an External ID itself)."""
    plugin = plugin_catalog.get_plugin(name)
    if plugin is None or not plugin.valid or not plugin.discovery:
        return JSONResponse({"devices": []})
    devices = [
        {"name": d["name"], "external_id": d["external_id"],
         "fields": plugin_catalog.registration_fields(name, d["external_id"], d["plugin_config"])}
        for d in pq.unregistered_known_devices(name)
    ]
    return JSONResponse({"devices": devices})


@router.post("/settings")
def admin_update_settings(
    ble_refresh_timeout_seconds: int = Form(30),
    alert_debounce_minutes: int = Form(10),
    ntfy_server_url: str = Form(""),
    schedule_drift_threshold_minutes: int = Form(15),
):
    try:
        q.update_settings(ble_refresh_timeout_seconds, alert_debounce_minutes,
                           ntfy_server_url or None, schedule_drift_threshold_minutes)
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/app/?error={quote(str(exc))}", status_code=303)
    return RedirectResponse(url="/admin/app/", status_code=303)


@router.post("/settings/mail")
def admin_update_mail_settings(
    smtp_host: str = Form(""),
    smtp_port: int = Form(587),
    smtp_security: str = Form("starttls"),
    smtp_username: str = Form(""),
    smtp_password: str = Form(""),
    smtp_from: str = Form(""),
    clear_password: str | None = Form(None),
    test_to: str = Form(""),
    action: str = Form("save"),
):
    """Email for Status Reports (see CONTEXT.md: Status Report; ADR 0066; RHA-135). The password
    is write-only: blank keeps the saved one. "Send test email" saves first, then sends."""
    try:
        status_report.save_mail_settings(smtp_host, smtp_port, smtp_security, smtp_username, smtp_password,
                                         smtp_from, clear_password=bool(clear_password))
        if action == "test":
            status_report.send_test_email(test_to)
            notice = f"Test email sent to {test_to.strip()}. Check that it arrived (and its spam folder)."
        else:
            notice = "Email settings saved."
    except (ValueError, mailer.MailError) as exc:
        return RedirectResponse(url=f"/admin/app/?error={quote(str(exc))}#mail", status_code=303)
    return RedirectResponse(url=f"/admin/app/?notice={quote(notice)}#mail", status_code=303)


@router.get("/enclosures")
def admin_enclosures(request: Request):
    """The Enclosures page (was Rooms and Enclosures) — the Enclosures card that used to sit on the Control Panel
    (see admin_index) plus the Rooms card that used to sit there too (see ADR 0033), plus the Add
    Room and Add Enclosure forms (see ADR 0055). The same /admin/enclosures path also takes the
    POST that creates an Enclosure."""
    enclosures = q.list_enclosures()
    rooms = q.list_rooms()
    # A Keeper's Rooms table lists only the Rooms holding one of their Enclosures, and counts only
    # their own Enclosures in each (see CONTEXT.md: Room; RHA-132).
    visible_rooms = q.list_visible_rooms()
    enclosure_count_by_room: dict[int, int] = {}
    for e in enclosures:
        if e["room_id"]:
            enclosure_count_by_room[e["room_id"]] = enclosure_count_by_room.get(e["room_id"], 0) + 1
    context = {
        "enclosures": enclosures, "rooms": visible_rooms, "rooms_by_id": {r["id"]: r["name"] for r in rooms},
        "enclosure_count_by_room": enclosure_count_by_room,
        "species_groups": skq.animal_species_groups(),  # Add Animal's species picker
        "error": request.query_params.get("error"),
    }
    context.update(skq.species_profile_js_context())
    return templates.TemplateResponse(request, "admin_enclosures.html", context)


@router.post("/enclosures")
def admin_create_enclosure(
    name: str = Form(...),
    enclosure_type: str = Form("basic"),
    bioactive: bool = Form(False),
    feeding_interval: int = Form(7),
    watering_interval: int = Form(3),
    spot_clean_interval: int = Form(7),
    deep_clean_interval: int = Form(30),
):
    # Care Dashboard-visibility (show_*_on_dashboard) isn't offered on this quick-create form — same
    # "secondary settings happen on the Enclosure's own page after it's created" deferral as Room
    # assignment below — so every kind just starts shown, matching the schema's own default.
    try:
        enclosure_id = q.create_enclosure(name, enclosure_type, bioactive, feeding_interval,
                                           watering_interval, spot_clean_interval, deep_clean_interval)
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/enclosures?error={quote(str(exc))}", status_code=303)
    return RedirectResponse(url=f"/admin/enclosures/{enclosure_id}", status_code=303)


@router.get("/enclosures/{enclosure_id}")
def admin_enclosure_detail(request: Request, enclosure_id: int):
    # Care Setup Prompt bookkeeping (see CONTEXT.md, ADR 0040) — must run before get_enclosure()
    # below so a freshly-bumped nag count (or a freshly-cleared one) shows in this same render.
    q.record_care_nags(enclosure_id)
    enclosure = q.get_enclosure(enclosure_id)
    if enclosure is None:
        return RedirectResponse(url="/admin/enclosures", status_code=303)
    # Fallback Sensor dropdown is scoped to the Enclosure's *current* Room's Sensors, and only
    # matters when it has none of its own — see CONTEXT.md: Fallback Sensor.
    room_sensors = []
    if enclosure["room_id"] and not enclosure["sensors"]:
        room = q.get_room(enclosure["room_id"])
        room_sensors = room["sensors"] if room else []
    response = templates.TemplateResponse(
        request, "admin_enclosure.html",
        {
            "enclosure": enclosure, "care_kinds": CARE_EVENT_KINDS, "rooms": q.list_rooms(),
            "room_sensors": room_sensors,
            # Only the Admin changes an Owner (see CONTEXT.md: Enclosure; ADR 0065).
            "owner_choices": authq.list_owner_choices() if is_admin(request) else [],
            "schedule_drift_threshold_minutes": q.get_settings()["schedule_drift_threshold_minutes"],
            "recent_foods": q.list_recent_foods(enclosure_id),
            "prey_states": PREY_STATES, "prey_state_labels": PREY_STATE_LABELS,
            "feeding_results": FEEDING_RESULTS, "feeding_result_labels": FEEDING_RESULT_LABELS,
            # Quick Log popup (see CONTEXT.md: Quick Log) — same vocab admin_edit_animal() passes
            # its own Growth & Condition / Shed Log forms below.
            "animal_conditions": ANIMAL_CONDITIONS, "animal_condition_labels": ANIMAL_CONDITION_LABELS,
            "shed_completeness": SHED_COMPLETENESS, "shed_completeness_labels": SHED_COMPLETENESS_LABELS,
            "shed_stuck_locations": SHED_STUCK_LOCATIONS, "shed_stuck_location_labels": SHED_STUCK_LOCATION_LABELS,
            "error": request.query_params.get("error"),
        }
    )
    # Never serve this page from the browser's cache on Back (an Animal edited on its own pages
    # changes the cards, Recent Activity and Care Timers here); admin_enclosure.html also reloads
    # on a back-forward-cache restore.
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/enclosures/{enclosure_id}/care-events/start-from-today")
def admin_start_care_events_from_today(enclosure_id: int):
    """Care Setup Prompt's "Start from Today" button (see CONTEXT.md, ADR 0040) — logs today for
    every currently-unlogged Care kind in one request; a kind with existing history is untouched.

    Registered *before* the generic .../care-events/{kind} route below — FastAPI matches path
    routes in registration order, so if that one came first it would swallow this path too,
    capturing kind="start-from-today" and failing log_care_event's CARE_EVENT_KINDS check."""
    q.start_care_events_from_today(enclosure_id)
    return RedirectResponse(url=f"/admin/enclosures/{enclosure_id}#care-section", status_code=303)


@router.post("/enclosures/{enclosure_id}/care-events/{kind}")
def admin_create_care_event(
    enclosure_id: int, kind: str, note: str = Form(default=None), occurred_at: str = Form(default=""),
    days_ago: str = Form(default=""), animal_id: str = Form(default=""),
    # Feeding Detail fields (see CONTEXT.md: Feeding Detail; RHA-91) — only ever submitted by
    # Feeding's own Advanced form (admin_enclosure.html); ignored for every other kind, same
    # precedent as animal_id (Spot-feed) above being feeding-only on this same shared route.
    food: str = Form(default=""), count: str = Form(default=""), prey_state: str = Form(default=""),
    result: str = Form(default=""),
):
    # A quick-log button (Today/Yesterday/2 days ago) wins over the Advanced datetime picker if
    # both are somehow present — the three buttons are the common case this exists to simplify.
    own.require_visible("animal", animal_id)
    if days_ago:
        occurred_at = (datetime.now() - timedelta(days=int(days_ago))).strftime("%Y-%m-%dT%H:%M")
    animal_id_int = int(animal_id) if animal_id else None
    try:
        if kind == "feeding":
            # The three quick-log buttons never submit food/count/prey_state/result — only the
            # Advanced form does. An empty submission here means "repeat the last Feeding" (the
            # whole point of the quick-log buttons for Feeding — see CONTEXT.md: Feeding Detail),
            # so it's filled in from get_last_feeding_detail() instead of logging nothing fed.
            if food or count or prey_state or result:
                q.log_feeding(
                    enclosure_id, note, occurred_at, animal_id_int, food or None,
                    int(count) if count else None, prey_state or None, result or "accepted",
                )
            else:
                last = q.get_last_feeding_detail(enclosure_id, animal_id_int)
                q.log_feeding(
                    enclosure_id, note, occurred_at, animal_id_int,
                    last["food"] if last else None, last["count"] if last else None,
                    last["prey_state"] if last else None, last["result"] if last else "accepted",
                )
        else:
            log_care_event(enclosure_id, kind, note, occurred_at, animal_id_int)
    except ValueError as exc:
        return RedirectResponse(
            url=f"/admin/enclosures/{enclosure_id}?error={quote(str(exc))}#care-{kind}", status_code=303
        )
    return RedirectResponse(url=f"/admin/enclosures/{enclosure_id}#care-{kind}", status_code=303)


@router.post("/enclosures/{enclosure_id}/update")
def admin_update_enclosure(
    enclosure_id: int,
    name: str = Form(...),
    enclosure_type: str = Form("basic"),
    bioactive: bool = Form(False),
    feeding_interval: int = Form(7),
    watering_interval: int = Form(3),
    spot_clean_interval: int = Form(7),
    deep_clean_interval: int = Form(30),
    room_id: str = Form(""),
    fallback_sensor_id: str = Form(""),
    show_feeding_on_dashboard: bool = Form(False),
    show_watering_on_dashboard: bool = Form(False),
    show_spot_clean_on_dashboard: bool = Form(False),
    show_deep_clean_on_dashboard: bool = Form(False),
    dashboard_thumbnail_source: str = Form("enclosure"),
    dashboard_thumbnail_animal_id: str = Form(""),
    owner_user_id: str = Form(""),
):
    own.require_visible("sensor", fallback_sensor_id)
    own.require_visible("animal", dashboard_thumbnail_animal_id)
    try:
        if owner_user_id and own.keeper_scope() is None:
            # Only the Admin changes an Enclosure's Owner (see CONTEXT.md: Enclosure; ADR 0065).
            previous = q.set_enclosure_owner(enclosure_id, int(owner_user_id))
            if previous != int(owner_user_id):
                authq.log_audit("owner_changed", actor_user_id=own.current_user_id(),
                                detail=f"enclosure {enclosure_id}: owner {previous} -> {owner_user_id}")
        q.update_enclosure(
            enclosure_id, name, enclosure_type, bioactive, feeding_interval, watering_interval,
            spot_clean_interval, deep_clean_interval,
            int(room_id) if room_id else None, int(fallback_sensor_id) if fallback_sensor_id else None,
            show_feeding_on_dashboard, show_watering_on_dashboard,
            show_spot_clean_on_dashboard, show_deep_clean_on_dashboard,
            dashboard_thumbnail_source,
            int(dashboard_thumbnail_animal_id) if dashboard_thumbnail_animal_id else None,
        )
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/enclosures/{enclosure_id}?error={quote(str(exc))}", status_code=303)
    return RedirectResponse(url=f"/admin/enclosures/{enclosure_id}", status_code=303)


@router.post("/enclosures/{enclosure_id}/image")
async def admin_upload_enclosure_image(enclosure_id: int, image: UploadFile = File(...)):
    """Enclosure Photo (see CONTEXT.md: Enclosure Photo) — uploaded from the Enclosure Settings
    form. A separate route/form from the rest of Settings, same "one-field action, own endpoint"
    precedent as dashboard-visibility toggles, since a file input can't ride along with
    update_enclosure()'s plain Form() fields."""
    try:
        q.set_enclosure_image(enclosure_id, image.content_type, await image.read())
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/enclosures/{enclosure_id}?error={quote(str(exc))}", status_code=303)
    return RedirectResponse(url=f"/admin/enclosures/{enclosure_id}", status_code=303)


@router.post("/enclosures/{enclosure_id}/image/remove")
def admin_remove_enclosure_image(enclosure_id: int):
    q.remove_enclosure_image(enclosure_id)
    return RedirectResponse(url=f"/admin/enclosures/{enclosure_id}", status_code=303)


@router.post("/enclosures/{enclosure_id}/delete")
def admin_delete_enclosure(enclosure_id: int):
    q.delete_enclosure(enclosure_id)
    return RedirectResponse(url="/admin/enclosures", status_code=303)


@router.post("/animals")
def admin_create_animal_global(
    enclosure_id: str = Form(""),
    name: str = Form(...),
    common: str = Form(""),
    scientific: str = Form(""),
    dob: str = Form(""),
    sex: str = Form("unknown"),
    species_profile: str = Form(""),
):
    """The global Add Animal form on Admin (see admin_app.html; ADR 0050) — same as the Enclosure
    page's own Add Animal used to be, just with its own Enclosure picker instead of being scoped to
    one Enclosure via the URL."""
    if not enclosure_id:
        return RedirectResponse(url=f"/admin/enclosures?error={quote('Pick an Enclosure.')}#add-animal", status_code=303)
    own.require_visible("enclosure", enclosure_id)
    q.create_animal(int(enclosure_id), name, common, scientific, dob, species_profile, sex=sex)
    return RedirectResponse(url=f"/admin/enclosures/{enclosure_id}", status_code=303)


@router.post("/animals/{animal_id}/delete")
def admin_delete_animal(animal_id: int, enclosure_id: int = Form(...)):
    q.delete_animal(animal_id)
    return RedirectResponse(url=f"/admin/enclosures/{enclosure_id}", status_code=303)


@router.post("/animals/{animal_id}/dashboard-visibility")
def admin_set_animal_dashboard_visibility(
    animal_id: int, enclosure_id: int = Form(...), show_on_dashboard: bool = Form(False),
):
    q.set_animal_dashboard_visibility(animal_id, show_on_dashboard)
    return RedirectResponse(url=f"/admin/enclosures/{enclosure_id}", status_code=303)


@router.post("/enclosures/{enclosure_id}/plants")
def admin_create_plant(enclosure_id: int, name: str = Form(...), species: str = Form("")):
    try:
        q.create_plant(enclosure_id, name, species or None)
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/enclosures/{enclosure_id}?error={quote(str(exc))}", status_code=303)
    return RedirectResponse(url=f"/admin/enclosures/{enclosure_id}", status_code=303)


@router.post("/plants/{plant_id}/delete")
def admin_delete_plant(plant_id: int, enclosure_id: int = Form(...)):
    q.delete_plant(plant_id)
    return RedirectResponse(url=f"/admin/enclosures/{enclosure_id}", status_code=303)


@router.post("/enclosures/{enclosure_id}/plant-health")
def admin_log_plant_health(
    enclosure_id: int, note: str = Form(...), plant_id: str = Form(""), occurred_at: str = Form(""),
):
    try:
        q.log_plant_health(enclosure_id, note, int(plant_id) if plant_id else None, occurred_at)
    except ValueError as exc:
        return RedirectResponse(
            url=f"/admin/enclosures/{enclosure_id}?error={quote(str(exc))}#plant-health", status_code=303
        )
    return RedirectResponse(url=f"/admin/enclosures/{enclosure_id}#plant-health", status_code=303)


@router.post("/enclosures/{enclosure_id}/notes")
def admin_log_enclosure_note(enclosure_id: int, note: str = Form(""), occurred_at: str = Form("")):
    try:
        q.log_enclosure_note(enclosure_id, note, occurred_at)
    except ValueError as exc:
        return RedirectResponse(
            url=f"/admin/enclosures/{enclosure_id}?error={quote(str(exc))}#notes", status_code=303
        )
    return RedirectResponse(url=f"/admin/enclosures/{enclosure_id}#notes", status_code=303)


@router.post("/enclosures/{enclosure_id}/notes/{note_id}/delete")
def admin_delete_enclosure_note(enclosure_id: int, note_id: int):
    own.require_entry("enclosure_note", note_id, "enclosure_id", enclosure_id)
    q.delete_enclosure_note(note_id, enclosure_id)
    return RedirectResponse(url=f"/admin/enclosures/{enclosure_id}#notes", status_code=303)


@router.get("/animals/{animal_id}")
def admin_animal_detail(request: Request, animal_id: int, page: int = 1):
    """Animal page (see CONTEXT.md: Recent Activity; grill-me decision) — a read-first profile for
    one Animal: photo/species/DOB, a breadcrumb back to its Enclosure, the full merged Activity
    history (paginated), and the same Quick Log popup the Enclosure's Animals card already has.
    Edits (name/species/DOB, photo) stay on the existing Edit Animal page — that route is
    unchanged."""
    animal = q.get_animal(animal_id)
    if animal is None:
        return RedirectResponse(url="/admin", status_code=303)
    page = max(page, 1)
    activity, has_more = q.list_animal_activity(animal_id, page)
    animal["logs"] = q.list_animal_logs(animal_id)
    animal["shed_logs"] = q.list_shed_logs(animal_id)
    response = templates.TemplateResponse(
        request, "admin_animal.html",
        {
            "animal": animal, "enclosure_name": q.get_enclosure_name(animal["enclosure_id"]),
            "genetics_line": genq.genetics_line(animal),
            "lineage_tree": linq.lineage_tree(animal_id) if genq.genetics_species(animal) else [],
            "offspring": linq.offspring(animal_id),
            "activity": activity, "page": page, "has_more": has_more,
            "animal_conditions": ANIMAL_CONDITIONS, "animal_condition_labels": ANIMAL_CONDITION_LABELS,
            "shed_completeness": SHED_COMPLETENESS, "shed_completeness_labels": SHED_COMPLETENESS_LABELS,
            "shed_stuck_locations": SHED_STUCK_LOCATIONS, "shed_stuck_location_labels": SHED_STUCK_LOCATION_LABELS,
            "error": request.query_params.get("error"),
        }
    )
    # Same as admin_enclosure_detail(): Back from the Edit page must show the edits.
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/animals/{animal_id}/edit")
def admin_edit_animal(request: Request, animal_id: int):
    animal = q.get_animal(animal_id)
    if animal is None:
        return RedirectResponse(url="/admin", status_code=303)
    return templates.TemplateResponse(
        request, "admin_animal_edit.html",
        {
            "animal": animal, "enclosures": q.list_enclosures(),
            "enclosure_name": q.get_enclosure_name(animal["enclosure_id"]),
            "species_groups": skq.animal_species_groups(),
            **_genetics_context(animal),
            "logs": q.list_animal_logs(animal_id),
            "animal_conditions": ANIMAL_CONDITIONS, "animal_condition_labels": ANIMAL_CONDITION_LABELS,
            "shed_logs": q.list_shed_logs(animal_id),
            "shed_completeness": SHED_COMPLETENESS, "shed_completeness_labels": SHED_COMPLETENESS_LABELS,
            "shed_stuck_locations": SHED_STUCK_LOCATIONS, "shed_stuck_location_labels": SHED_STUCK_LOCATION_LABELS,
            "error": request.query_params.get("error"),
        }
    )


@router.post("/animals/{animal_id}/update")
def admin_update_animal(
    animal_id: int,
    enclosure_id: int = Form(...),
    name: str = Form(...),
    common: str = Form(""),
    scientific: str = Form(""),
    dob: str = Form(""),
    sex: str = Form("unknown"),
    species_profile: str = Form(""),
):
    own.require_visible("enclosure", enclosure_id)
    before = own.owners_of("animal", animal_id)
    try:
        q.update_animal(animal_id, enclosure_id, name, common, scientific, dob, sex, species_profile)
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/animals/{animal_id}/edit?error={quote(str(exc))}", status_code=303)
    after = own.owners_of("animal", animal_id)
    if before and after and before[0] != after[0]:
        # Moving an Animal to another keeper's Enclosure gives it a new Owner (ADR 0065); only the
        # Admin can, since a Keeper only sees their own Enclosures.
        authq.log_audit("owner_changed", actor_user_id=own.current_user_id(),
                        detail=f"animal {animal_id}: owner {sorted(before[0])} -> {sorted(after[0])}")
    return RedirectResponse(url=f"/admin/enclosures/{enclosure_id}", status_code=303)


def _genetics_context(animal: dict) -> dict:
    """The Edit Animal page's Genetics & Morph card (see CONTEXT.md: Genetics, Morph; RHA-105).
    genetics_species is None when they don't apply, and the card is left out."""
    species = genq.genetics_species(animal)
    genetics = genq.list_animal_genetics(animal["id"]) if species else []
    return {
        "genetics_species": species, "genetics": genetics,
        "genetics_line": genq.genetics_line(animal, genetics) if species else None,
        "species_genes": genq.species_genes(animal) if species else [],
        "genetics_base": f"/admin/animals/{animal['id']}/genetics",
        "lineage_slots": linq.slots_for(animal["id"], None) if species else [],
        "lineage_copy_sources": linq.copy_sources(animal["id"]) if species else [],
        "lineage_count": linq.lineage_entry_count(animal["id"]) if species else 0,
        "lineage_tree": linq.lineage_tree(animal["id"]) if species else [],
        **_genetics_labels(),
    }


def _genetics_labels() -> dict:
    return {
        "gene_states": genq.STATES, "gene_state_labels": genq.STATE_LABELS,
        "valid_states": genq.VALID_STATES,
        "evidence_options": genq.EVIDENCE, "evidence_labels": genq.EVIDENCE_LABELS,
        "inheritances": gcq.INHERITANCES, "inheritance_labels": gcq.INHERITANCE_LABELS,
    }


def _genetics_redirect(animal_id: int, error: str | None = None) -> RedirectResponse:
    query = f"?error={quote(error)}" if error else ""
    return RedirectResponse(url=f"/admin/animals/{animal_id}/edit{query}#genetics", status_code=303)


@router.post("/animals/{animal_id}/morph")
def admin_set_morph(animal_id: int, morph: str = Form("")):
    try:
        genq.set_morph(animal_id, morph)
    except ValueError as exc:
        return _genetics_redirect(animal_id, str(exc))
    return _genetics_redirect(animal_id)


@router.post("/animals/{animal_id}/genetics/add")
def admin_add_animal_gene(
    animal_id: int,
    gene_id: str = Form(""),
    new_gene_name: str = Form(""),
    new_gene_inheritance: str = Form(""),
    state: str = Form(""),
    percent: str = Form(""),
    evidence: str = Form(""),
):
    """gene_id is a catalog Gene's id, or "new" to add new_gene_name to the species' catalog on the
    spot (see CONTEXT.md: Gene Catalog)."""
    try:
        genq.add_animal_gene(animal_id, int(gene_id) if gene_id.isdigit() else None, state, percent, evidence or None,
                             new_gene_name=new_gene_name, new_gene_inheritance=new_gene_inheritance)
    except ValueError as exc:
        return _genetics_redirect(animal_id, str(exc))
    return _genetics_redirect(animal_id)


@router.post("/animals/{animal_id}/genetics/{row_id}/update")
def admin_update_animal_gene(animal_id: int, row_id: int, state: str = Form(""), percent: str = Form(""),
                             evidence: str = Form("")):
    try:
        genq.update_animal_gene(animal_id, row_id, state, percent, evidence or None)
    except ValueError as exc:
        return _genetics_redirect(animal_id, str(exc))
    return _genetics_redirect(animal_id)


@router.post("/animals/{animal_id}/genetics/{row_id}/delete")
def admin_delete_animal_gene(animal_id: int, row_id: int):
    genq.delete_animal_gene(animal_id, row_id)
    return _genetics_redirect(animal_id)


@router.post("/animals/{animal_id}/image")
async def admin_upload_animal_image(animal_id: int, image: UploadFile = File(...)):
    """Animal Photo (see CONTEXT.md: Animal Photo) — uploaded from the Animal's own Edit page, not
    the Enclosure's Animals card grid (see grill-me decision: upload happens on Edit, the card is
    display-only)."""
    animal = q.get_animal(animal_id)
    if animal is None:
        return RedirectResponse(url="/admin", status_code=303)
    try:
        q.set_animal_image(animal_id, image.content_type, await image.read())
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/animals/{animal_id}/edit?error={quote(str(exc))}", status_code=303)
    return RedirectResponse(url=f"/admin/animals/{animal_id}/edit", status_code=303)


@router.post("/animals/{animal_id}/image/remove")
def admin_remove_animal_image(animal_id: int):
    q.remove_animal_image(animal_id)
    return RedirectResponse(url=f"/admin/animals/{animal_id}/edit", status_code=303)


def _quick_log_redirect(animal_id: int, enclosure_id: str, error: str | None = None, edit_anchor: str = "",
                         from_animal_page: str = "") -> str:
    """Growth & Condition / Shed quick-log forms (see CONTEXT.md: Animal Log, Shed Log, Quick Log)
    are rendered in three places sharing these same POST routes — the Animal's own Edit page, the
    Quick Log popup on its Enclosure's Admin page (admin_enclosure.html), and the same popup reused
    on the Animal's own page (admin_animal.html; see CONTEXT.md: Recent Activity; grill-me
    decision). enclosure_id is only populated by the Enclosure-page popup's own forms (a hidden
    field) and wins first; from_animal_page is only populated by the Animal-page popup's forms and
    is checked next; neither present falls back to the Edit page. edit_anchor only applies on that
    Edit-page fallback, matching each route's previous anchor behavior exactly."""
    if enclosure_id:
        base, frag = f"/admin/enclosures/{enclosure_id}", f"#animal-row-{animal_id}"
    elif from_animal_page:
        base, frag = f"/admin/animals/{animal_id}", ""
    else:
        base, frag = f"/admin/animals/{animal_id}/edit", (f"#{edit_anchor}" if edit_anchor else "")
    if error:
        return f"{base}?error={quote(error)}{frag}"
    return f"{base}{frag}"


@router.post("/animals/{animal_id}/log-weight")
def admin_log_animal_weight(
    animal_id: int, weight_g: float = Form(...), occurred_at: str = Form(""), enclosure_id: str = Form(""),
    from_animal_page: str = Form(""),
):
    try:
        q.log_animal_weight(animal_id, weight_g, occurred_at)
    except ValueError as exc:
        return RedirectResponse(
            url=_quick_log_redirect(animal_id, enclosure_id, str(exc), from_animal_page=from_animal_page),
            status_code=303,
        )
    return RedirectResponse(
        url=_quick_log_redirect(animal_id, enclosure_id, from_animal_page=from_animal_page), status_code=303
    )


@router.post("/animals/{animal_id}/log-length")
def admin_log_animal_length(
    animal_id: int, length_cm: float = Form(...), occurred_at: str = Form(""), enclosure_id: str = Form(""),
    from_animal_page: str = Form(""),
):
    try:
        q.log_animal_length(animal_id, length_cm, occurred_at)
    except ValueError as exc:
        return RedirectResponse(
            url=_quick_log_redirect(animal_id, enclosure_id, str(exc), from_animal_page=from_animal_page),
            status_code=303,
        )
    return RedirectResponse(
        url=_quick_log_redirect(animal_id, enclosure_id, from_animal_page=from_animal_page), status_code=303
    )


@router.post("/animals/{animal_id}/log-count")
def admin_log_animal_count(
    animal_id: int, count: int = Form(...), occurred_at: str = Form(""), enclosure_id: str = Form(""),
    from_animal_page: str = Form(""),
):
    try:
        q.log_animal_count(animal_id, count, occurred_at)
    except ValueError as exc:
        return RedirectResponse(
            url=_quick_log_redirect(animal_id, enclosure_id, str(exc), from_animal_page=from_animal_page),
            status_code=303,
        )
    return RedirectResponse(
        url=_quick_log_redirect(animal_id, enclosure_id, from_animal_page=from_animal_page), status_code=303
    )


@router.post("/animals/{animal_id}/log-condition")
def admin_log_animal_condition(
    animal_id: int, condition: str = Form(...), note: str = Form(""), occurred_at: str = Form(""),
    enclosure_id: str = Form(""), from_animal_page: str = Form(""),
):
    try:
        q.log_animal_condition(animal_id, condition, note, occurred_at)
    except ValueError as exc:
        return RedirectResponse(
            url=_quick_log_redirect(animal_id, enclosure_id, str(exc), from_animal_page=from_animal_page),
            status_code=303,
        )
    return RedirectResponse(
        url=_quick_log_redirect(animal_id, enclosure_id, from_animal_page=from_animal_page), status_code=303
    )


@router.post("/animals/{animal_id}/log-shed")
def admin_log_shed(
    animal_id: int, completeness: str = Form(...), stuck_locations: list[str] = Form(default=[]),
    stuck_location_other: str = Form(""), note: str = Form(""), occurred_at: str = Form(""),
    enclosure_id: str = Form(""), from_animal_page: str = Form(""),
):
    locations = list(stuck_locations)
    if stuck_location_other.strip():
        locations.append(stuck_location_other.strip())
    try:
        q.create_shed_log(animal_id, completeness, locations, note, occurred_at)
    except ValueError as exc:
        return RedirectResponse(
            url=_quick_log_redirect(
                animal_id, enclosure_id, str(exc), edit_anchor="shed-log", from_animal_page=from_animal_page
            ),
            status_code=303,
        )
    return RedirectResponse(
        url=_quick_log_redirect(animal_id, enclosure_id, edit_anchor="shed-log", from_animal_page=from_animal_page),
        status_code=303,
    )


@router.post("/sensors/discover")
async def admin_discover_govee_sensors():
    """Backs every Add Sensor form's "Discover Devices" button (see ADR 0029) — a plain JSON
    endpoint, unlike every other admin route, because the result fills in one field of a form the
    user may already be partway through filling out; a redirect-and-redisplay round trip (this
    app's usual pattern) would discard that. Never touches the database — see discover_govee()."""
    try:
        devices = await discover_govee()
    except Exception as exc:  # bleak can raise a range of OS/adapter errors if Bluetooth is off
        return JSONResponse({"error": f"Discovery failed: {exc}"}, status_code=502)
    return JSONResponse({"devices": devices})


@router.post("/sensors")
def admin_create_sensor_global(
    request: Request,
    label: str = Form(...),
    tracking_mode: str = Form("smart"),
    mac_address: str = Form(""),
    parent_type: str = Form("enclosure"),
    enclosure_id: str = Form(""),
    room_id: str = Form(""),
    temp_min_f: float | None = Form(None),
    temp_max_f: float | None = Form(None),
    humidity_min: float | None = Form(None),
    humidity_max: float | None = Form(None),
    uvb_min: float | None = Form(None),
    uvb_max: float | None = Form(None),
    ph_min: float | None = Form(None),
    ph_max: float | None = Form(None),
    tds_min: float | None = Form(None),
    tds_max: float | None = Form(None),
    nitrate_min: float | None = Form(None),
    nitrate_max: float | None = Form(None),
    specific_gravity_min: float | None = Form(None),
    specific_gravity_max: float | None = Form(None),
    salinity_min: float | None = Form(None),
    salinity_max: float | None = Form(None),
    alkalinity_min: float | None = Form(None),
    alkalinity_max: float | None = Form(None),
    calcium_min: float | None = Form(None),
    calcium_max: float | None = Form(None),
    magnesium_min: float | None = Form(None),
    magnesium_max: float | None = Form(None),
    phosphate_min: float | None = Form(None),
    phosphate_max: float | None = Form(None),
    volatility_temperature: str = Form(""),
    volatility_humidity: str = Form(""),
    volatility_uvb: str = Form(""),
    volatility_ph: str = Form(""),
    volatility_tds: str = Form(""),
    volatility_nitrate: str = Form(""),
    volatility_specific_gravity: str = Form(""),
    volatility_salinity: str = Form(""),
    volatility_alkalinity: str = Form(""),
    volatility_calcium: str = Form(""),
    volatility_magnesium: str = Form(""),
    volatility_phosphate: str = Form(""),
):
    """The global Add Sensor form on Plugs and Sensors (see admin_index.html; ADR 0049/0050/0055) —
    Smart or Manual, for either an Enclosure or a Room. Picking an Enclosure shows that Enclosure
    Type's own Target Range/Volatility fields (admin_index.html renders one block per Enclosure
    Type, client-side JS — see app.js's onGlobalSensorEnclosureChange — shows/enables just the one
    that matches); picking a Room always shows the same fixed temperature/humidity fields
    admin_room.html's own Add Sensor form has, since a Room has no Enclosure Type. Only the active
    block's fields are ever enabled, so only one value per field name is ever actually submitted
    even though the same name appears in more than one block."""
    if parent_type == "room":
        require_admin(request)  # a Room's Sensors are the Admin's (ADR 0065)
    else:
        own.require_visible("enclosure", enclosure_id)
    try:
        if parent_type == "room":
            if not room_id:
                raise ValueError("Pick a Room.")
            q.create_room_sensor(int(room_id), label, tracking_mode, mac_address or None,
                                  _f_to_c(temp_min_f), _f_to_c(temp_max_f), humidity_min, humidity_max,
                                  volatility_temperature or None, volatility_humidity or None)
        else:
            if not enclosure_id:
                raise ValueError("Pick an Enclosure.")
            target_ranges = _sensor_target_ranges(
                temp_min_f, temp_max_f, humidity_min, humidity_max, uvb_min, uvb_max, ph_min, ph_max,
                tds_min, tds_max, nitrate_min, nitrate_max,
                specific_gravity_min, specific_gravity_max, salinity_min, salinity_max,
                alkalinity_min, alkalinity_max, calcium_min, calcium_max, magnesium_min, magnesium_max,
                phosphate_min, phosphate_max,
            )
            volatility = _sensor_volatility(
                volatility_temperature, volatility_humidity, volatility_uvb, volatility_ph,
                volatility_tds, volatility_nitrate, volatility_specific_gravity,
                volatility_salinity, volatility_alkalinity, volatility_calcium, volatility_magnesium,
                volatility_phosphate,
            )
            q.create_sensor(int(enclosure_id), label, tracking_mode, mac_address or None, target_ranges, volatility)
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/?error={quote(str(exc))}", status_code=303)
    return RedirectResponse(url="/admin/", status_code=303)


@router.post("/sensors/{sensor_id}/delete")
def admin_delete_sensor(sensor_id: int, enclosure_id: int = Form(...)):
    q.delete_sensor(sensor_id)
    return RedirectResponse(url=f"/admin/enclosures/{enclosure_id}", status_code=303)


@router.post("/sensors/{sensor_id}/dashboard-visibility")
def admin_set_sensor_dashboard_visibility(
    sensor_id: int, enclosure_id: int = Form(...), show_on_dashboard: bool = Form(False),
):
    q.set_sensor_dashboard_visibility(sensor_id, show_on_dashboard)
    return RedirectResponse(url=f"/admin/enclosures/{enclosure_id}", status_code=303)


@router.post("/sensors/{sensor_id}/readings")
def admin_create_reading(
    sensor_id: int,
    enclosure_id: int = Form(...),
    temperature_f: float | None = Form(default=None),
    humidity_pct: float | None = Form(default=None),
    uvb_index: float | None = Form(default=None),
    ph: float | None = Form(default=None),
    tds_ppm: float | None = Form(default=None),
    nitrate_ppm: float | None = Form(default=None),
    specific_gravity: float | None = Form(default=None),
    salinity_ppm: float | None = Form(default=None),
    alkalinity_dkh: float | None = Form(default=None),
    calcium_ppm: float | None = Form(default=None),
    magnesium_ppm: float | None = Form(default=None),
    phosphate_ppm: float | None = Form(default=None),
    recorded_at: str = Form(default=""),
):
    # Same hand-logged Reading as the dashboard's Log form (web/main.py's create_reading) — posted
    # from the Enclosure's own Sensors section instead, so it lands back on that page. Field names and
    # the Fahrenheit->Celsius conversion match main.py exactly; see schemas/enclosure_types.py.
    values = {
        "temperature_c": _f_to_c(temperature_f),
        "humidity_pct": humidity_pct,
        "uvb_index": uvb_index,
        "ph": ph,
        "tds_ppm": tds_ppm,
        "nitrate_ppm": nitrate_ppm,
        "specific_gravity": specific_gravity,
        "salinity_ppm": salinity_ppm,
        "alkalinity_dkh": alkalinity_dkh,
        "calcium_ppm": calcium_ppm,
        "magnesium_ppm": magnesium_ppm,
        "phosphate_ppm": phosphate_ppm,
    }
    try:
        log_reading(sensor_id, values, recorded_at)
    except ValueError as exc:
        return RedirectResponse(
            url=f"/admin/enclosures/{enclosure_id}?error={quote(str(exc))}#sensors", status_code=303
        )
    return RedirectResponse(url=f"/admin/enclosures/{enclosure_id}#sensors", status_code=303)


async def _refresh_one_sensor(sensor_id: int) -> str | None:
    """Live BLE listen for exactly one Sensor's own MAC — the Edit Sensor page's "test this Sensor"
    Refresh button (see admin_sensor_edit.html/admin_room_sensor_edit.html), same mechanism as
    web/main.py's Enclosure/Room-level Refresh (_refresh_smart_sensors), just scoped to a single
    device instead of every Smart Sensor a parent owns — the point here is testing one Sensor in
    isolation, e.g. right after entering its MAC address. Returns a friendly error message on
    timeout/misconfiguration, else None; a successful reading is already written to sensor_reading
    by refresh_sensors() itself."""
    sensor = q.get_sensor(sensor_id)
    if sensor is None or sensor["tracking_mode"] != "smart" or not sensor["mac_address"]:
        return "Refresh needs a Smart Sensor with a MAC address set."
    if not is_plugin_active(sensor["plugin"]):
        return f"{sensor['plugin']} is deactivated — reactivate it in Admin before using Refresh."
    timeout = q.get_settings()["ble_refresh_timeout_seconds"]
    mac = sensor["mac_address"].upper()
    results = await refresh_sensors({mac: sensor_id}, timeout)
    if mac not in results:
        return f"No fresh reading within {timeout}s — check the Sensor is powered and in range."
    return None


@router.post("/sensors/{sensor_id}/refresh")
async def admin_refresh_sensor(sensor_id: int):
    error = await _refresh_one_sensor(sensor_id)
    url = f"/admin/sensors/{sensor_id}/edit"
    return RedirectResponse(url=f"{url}?error={quote(error)}" if error else url, status_code=303)


@router.get("/sensors/{sensor_id}/edit")
def admin_edit_sensor(request: Request, sensor_id: int):
    sensor = q.get_sensor(sensor_id)
    if sensor is None:
        return RedirectResponse(url="/admin", status_code=303)
    sensor["target_temp_min_f"] = _c_to_f(sensor["target_temp_min_c"])
    sensor["target_temp_max_f"] = _c_to_f(sensor["target_temp_max_c"])
    # Which metric fields render depends on the Sensor's *current* Enclosure's Type — see
    # CONTEXT.md: Enclosure Type. If reassigned to a different-type Enclosure in the same submit,
    # a now-inapplicable value is still caught server-side (ValueError) rather than silently saved;
    # this page just doesn't live-update field visibility as the Enclosure dropdown changes.
    enclosure = q.get_enclosure(sensor["enclosure_id"]) if sensor["enclosure_id"] else None
    return templates.TemplateResponse(
        request, "admin_sensor_edit.html",
        {
            "sensor": sensor, "enclosures": q.list_enclosures(),
            "sensor_enclosure_type": enclosure["enclosure_type"] if enclosure else "basic",
            "error": request.query_params.get("error"),
        }
    )


@router.post("/sensors/{sensor_id}/update")
def admin_update_sensor(
    sensor_id: int,
    enclosure_id: int = Form(...),
    label: str = Form(...),
    tracking_mode: str = Form("smart"),
    mac_address: str = Form(""),
    temp_min_f: float | None = Form(None),
    temp_max_f: float | None = Form(None),
    humidity_min: float | None = Form(None),
    humidity_max: float | None = Form(None),
    uvb_min: float | None = Form(None),
    uvb_max: float | None = Form(None),
    ph_min: float | None = Form(None),
    ph_max: float | None = Form(None),
    tds_min: float | None = Form(None),
    tds_max: float | None = Form(None),
    nitrate_min: float | None = Form(None),
    nitrate_max: float | None = Form(None),
    specific_gravity_min: float | None = Form(None),
    specific_gravity_max: float | None = Form(None),
    salinity_min: float | None = Form(None),
    salinity_max: float | None = Form(None),
    alkalinity_min: float | None = Form(None),
    alkalinity_max: float | None = Form(None),
    calcium_min: float | None = Form(None),
    calcium_max: float | None = Form(None),
    magnesium_min: float | None = Form(None),
    magnesium_max: float | None = Form(None),
    phosphate_min: float | None = Form(None),
    phosphate_max: float | None = Form(None),
    auto_update_enabled: bool = Form(False),
    volatility_temperature: str = Form(""),
    volatility_humidity: str = Form(""),
    volatility_uvb: str = Form(""),
    volatility_ph: str = Form(""),
    volatility_tds: str = Form(""),
    volatility_nitrate: str = Form(""),
    volatility_specific_gravity: str = Form(""),
    volatility_salinity: str = Form(""),
    volatility_alkalinity: str = Form(""),
    volatility_calcium: str = Form(""),
    volatility_magnesium: str = Form(""),
    volatility_phosphate: str = Form(""),
):
    own.require_visible("enclosure", enclosure_id)
    target_ranges = _sensor_target_ranges(
        temp_min_f, temp_max_f, humidity_min, humidity_max, uvb_min, uvb_max, ph_min, ph_max, tds_min, tds_max,
        nitrate_min, nitrate_max, specific_gravity_min, specific_gravity_max,
        salinity_min, salinity_max,
        alkalinity_min, alkalinity_max, calcium_min, calcium_max, magnesium_min, magnesium_max,
        phosphate_min, phosphate_max,
    )
    volatility = _sensor_volatility(
        volatility_temperature, volatility_humidity, volatility_uvb, volatility_ph,
        volatility_tds, volatility_nitrate, volatility_specific_gravity,
        volatility_salinity, volatility_alkalinity, volatility_calcium, volatility_magnesium,
        volatility_phosphate,
    )
    try:
        q.update_sensor(sensor_id, enclosure_id, label, tracking_mode, mac_address or None, target_ranges,
                         auto_update_enabled, volatility)
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/sensors/{sensor_id}/edit?error={quote(str(exc))}", status_code=303)
    return RedirectResponse(url=f"/admin/enclosures/{enclosure_id}", status_code=303)


@router.post("/plugs")
def admin_create_plug(
    request: Request,
    label: str = Form(...),
    purpose: str = Form(...),
    tracking_mode: str = Form("smart"),
    tuya_device_id: str = Form(""),
    tuya_local_key: str = Form(""),
    tuya_ip_address: str = Form(""),
    switch_dps_key: str = Form("1"),
    target_on_time: str = Form(""),
    target_off_time: str = Form(""),
    target_on_time_2: str = Form(""),
    target_off_time_2: str = Form(""),
    target_on_time_3: str = Form(""),
    target_off_time_3: str = Form(""),
    always_on: bool = Form(False),
    room_id: str = Form(""),
    enclosure_ids: list[int] = Form(default=[]),
    controller_kind: str = Form("none"),
    target_temp_f: float | None = Form(None),
    target_humidity_pct: float | None = Form(None),
    plug_group_id: str = Form(""),
    plug_plugin: str = Form("tuya_lan"),
    kasa_mac: str = Form(""),
    kasa_outlet: str = Form(""),
    kasa_host: str = Form(""),
    heat_source: bool = Form(False),
    heat_source_shown: str = Form(""),
):
    if room_id:
        require_admin(request)  # a Room's Plugs are the Admin's (ADR 0065)
    own.require_visible("plug_group", plug_group_id)
    try:
        own.require_same_owner(enclosure_ids)
        if plug_group_id:
            # Belongs-to and Tuya credential fields are ignored here in favor of the Group's own —
            # see CONTEXT.md: Plug Group; ADR 0017. add_plug_to_group() inherits both.
            q.add_plug_to_group(int(plug_group_id), label, purpose, tracking_mode, switch_dps_key)
        else:
            q.create_plug(label, purpose, tracking_mode, tuya_device_id or None, tuya_local_key or None,
                           tuya_ip_address, switch_dps_key, target_on_time or None, target_off_time or None,
                           int(room_id) if room_id else None, enclosure_ids,
                           controller_kind, _f_to_c(target_temp_f), target_humidity_pct, always_on,
                           target_on_time_2=target_on_time_2 or None, target_off_time_2=target_off_time_2 or None,
                           target_on_time_3=target_on_time_3 or None, target_off_time_3=target_off_time_3 or None,
                           plugin=plug_plugin, kasa_mac=kasa_mac, kasa_outlet=kasa_outlet, kasa_host=kasa_host,
                           heat_source=heat_source if heat_source_shown else None)
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/?error={quote(str(exc))}", status_code=303)
    return RedirectResponse(url="/admin/", status_code=303)


def _require_admin_for_room_plug(request: Request, plug_id: int, new_room_id: str = "") -> None:
    """A Room's Plugs belong to the Admin (see CONTEXT.md: Room; ADR 0065): only the Admin edits or
    deletes one, or moves a Plug onto a Room."""
    plug = q.get_plug(plug_id)
    if new_room_id or (plug is not None and plug.get("room_id")):
        require_admin(request)


@router.post("/plugs/{plug_id}/delete")
def admin_delete_plug(request: Request, plug_id: int):
    _require_admin_for_room_plug(request, plug_id)
    q.delete_plug(plug_id)
    return RedirectResponse(url="/admin/", status_code=303)


@router.post("/plugs/{plug_id}/group")
def admin_set_plug_group(request: Request, plug_id: int, plug_group_id: str = Form("")):
    """Attaches/detaches an existing standalone Plug to/from a Plug Group — see CONTEXT.md: Plug
    Group; ADR 0017. Separate from the main update form for the same reason
    dashboard-visibility is: a one-field, dropdown-driven action, not part of the full edit form."""
    _require_admin_for_room_plug(request, plug_id)
    own.require_visible("plug_group", plug_group_id)
    try:
        q.set_plug_group(plug_id, int(plug_group_id) if plug_group_id else None)
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/plugs/{plug_id}/edit?error={quote(str(exc))}", status_code=303)
    return RedirectResponse(url=f"/admin/plugs/{plug_id}/edit", status_code=303)


@router.post("/plugs/{plug_id}/clear-timer-warning")
def admin_clear_timer_warning(request: Request, plug_id: int):
    """Called from the Timer Warning's "Clear warning" button on the Plug's Edit page (see
    CONTEXT.md: Timer Warning). Sent as a formaction of that page's own form, so only this route's
    side effect runs — the rest of the form's fields are ignored here."""
    _require_admin_for_room_plug(request, plug_id)
    q.clear_timer_warning(plug_id)
    return RedirectResponse(url=f"/admin/plugs/{plug_id}/edit", status_code=303)


@router.post("/plugs/{plug_id}/dashboard-visibility")
def admin_set_plug_dashboard_visibility(
    request: Request,
    plug_id: int, show_on_dashboard: bool = Form(False),
    enclosure_id: str = Form(""), room_id: str = Form(""),
):
    """A Plug's parent isn't a single fixed page the way an Animal's or Sensor's is — it's either
    one Room or one-or-more Enclosures (see CONTEXT.md: Plug) — so this one route (unlike Sensor's
    forked /sensors/ vs /room-sensors/ pair) takes whichever hidden id the calling page's form set
    and redirects back there, falling back to the main Admin page same as every other Plug route."""
    _require_admin_for_room_plug(request, plug_id)
    q.set_plug_dashboard_visibility(plug_id, show_on_dashboard)
    if enclosure_id:
        return RedirectResponse(url=f"/admin/enclosures/{enclosure_id}", status_code=303)
    if room_id:
        return RedirectResponse(url=f"/admin/rooms/{room_id}", status_code=303)
    return RedirectResponse(url="/admin/", status_code=303)


@router.post("/plugs/{plug_id}/command")
def admin_send_plug_command(
    request: Request,
    plug_id: int,
    is_on: bool = Form(...),
    note: str = Form(""),
    return_to: str = Form(""),
):
    """The on/off control on a Plug's edit page — see CONTEXT.md: Command, Interruption; ADR 0014. No
    confirmation dialog by design (see ADR 0014's Considered Options) — the driving use case is
    reacting quickly to an Alert, which a confirm dialog would work directly against. return_to is
    a fixed choice rather than a URL, so this route can't be used to redirect anywhere else."""
    _require_admin_for_room_plug(request, plug_id)
    back = f"/admin/plugs/{plug_id}/edit" if return_to == "plug" else "/admin/"
    try:
        q.send_plug_command(plug_id, is_on, note or None)
    except ValueError as exc:
        return RedirectResponse(url=f"{back}?error={quote(str(exc))}", status_code=303)
    return RedirectResponse(url=back, status_code=303)


def _render_plug_edit(request: Request, plug_id: int, error: str | None = None,
                       probe_result: dict | None = None):
    """Shared by the GET edit page and the POST /probe route (see CONTEXT.md: Probe, ADR 0016) —
    Probe renders this same page directly instead of redirecting, since its raw dps result doesn't
    fit cleanly through a redirect's query string the way a plain `error` message does."""
    plug = q.get_plug(plug_id)
    if plug is None:
        return None
    plug["target_temp_f"] = _c_to_f(plug["target_temp_c"])
    # target_humidity_pct needs no unit conversion (already %, see CONTEXT.md: Hydrostat-Controlled)
    # — q.get_plug's row already carries it through as-is.
    return templates.TemplateResponse(
        request, "admin_plug_edit.html",
        {
            "plug": plug, "enclosures": q.list_enclosures(), "rooms": q.list_rooms(),
            "plug_groups": q.list_plug_groups(),
            "schedule_drift_threshold_minutes": q.get_settings()["schedule_drift_threshold_minutes"],
            "error": error,
            "probe_result": probe_result,
        }
    )


@router.get("/plugs/{plug_id}/edit")
def admin_edit_plug(request: Request, plug_id: int):
    _require_admin_for_room_plug(request, plug_id)
    response = _render_plug_edit(request, plug_id, error=request.query_params.get("error"))
    if response is None:
        return RedirectResponse(url="/admin", status_code=303)
    return response


@router.post("/plugs/{plug_id}/probe")
def admin_probe_plug(
    request: Request,
    plug_id: int,
    tracking_mode: str = Form("smart"),
    switch_dps_key: str = Form("1"),
    tuya_device_id: str = Form(""),
    tuya_local_key: str = Form(""),
    tuya_ip_address: str = Form(""),
    plug_plugin: str = Form("tuya_lan"),
):
    """Diagnostic, read-only — see CONTEXT.md: Probe, ADR 0016. Uses whatever's currently in the
    edit form (formnovalidate, same <form> as Save — see admin_plug_edit.html), even if unsaved, so
    new credentials can be tested before committing them. Never writes to the database; nothing
    here is persisted. Renders the edit page directly rather than redirecting."""
    error = None
    probe_result = None
    if plug_plugin != "tuya_lan":
        error = ("Probe only works with Tuya plugs. For a Kasa/Tapo plug, its Plugin's Settings page "
                 "scan shows whether it's reachable and on or off.")
    elif tracking_mode != "smart" or not tuya_device_id or not tuya_local_key:
        error = "Probe needs a Smart Plug with a Tuya device_id and local_key filled in."
    else:
        try:
            probe_result = probe_plug(tuya_device_id, tuya_local_key, tuya_ip_address or None, switch_dps_key)
        except RuntimeError as exc:
            error = f"Probe failed — could not reach device: {exc}"
    response = _render_plug_edit(request, plug_id, error=error, probe_result=probe_result)
    if response is None:
        return RedirectResponse(url="/admin", status_code=303)
    return response


@router.post("/plugs/{plug_id}/update")
def admin_update_plug(
    request: Request,
    plug_id: int,
    label: str = Form(...),
    purpose: str = Form(...),
    tracking_mode: str = Form("smart"),
    switch_dps_key: str = Form("1"),
    tuya_device_id: str = Form(""),
    tuya_local_key: str = Form(""),
    tuya_ip_address: str = Form(""),
    target_on_time: str = Form(""),
    target_off_time: str = Form(""),
    target_on_time_2: str = Form(""),
    target_off_time_2: str = Form(""),
    target_on_time_3: str = Form(""),
    target_off_time_3: str = Form(""),
    always_on: bool = Form(False),
    room_id: str = Form(""),
    enclosure_ids: list[int] = Form(default=[]),
    controller_kind: str = Form("none"),
    target_temp_f: float | None = Form(None),
    target_humidity_pct: float | None = Form(None),
    auto_update_enabled: bool = Form(False),
    plug_plugin: str = Form("tuya_lan"),
    kasa_mac: str = Form(""),
    kasa_outlet: str = Form(""),
    kasa_host: str = Form(""),
    heat_source: bool = Form(False),
    heat_source_shown: str = Form(""),
):
    _require_admin_for_room_plug(request, plug_id, room_id)
    try:
        own.require_same_owner(enclosure_ids)
        q.update_plug(plug_id, label, purpose, tracking_mode, switch_dps_key,
                       tuya_device_id or None, tuya_local_key or None, tuya_ip_address,
                       target_on_time or None, target_off_time or None,
                       int(room_id) if room_id else None, enclosure_ids,
                       controller_kind, _f_to_c(target_temp_f), target_humidity_pct, auto_update_enabled,
                       always_on,
                       target_on_time_2=target_on_time_2 or None, target_off_time_2=target_off_time_2 or None,
                       target_on_time_3=target_on_time_3 or None, target_off_time_3=target_off_time_3 or None,
                       plugin=plug_plugin, kasa_mac=kasa_mac, kasa_outlet=kasa_outlet, kasa_host=kasa_host,
                       heat_source=heat_source if heat_source_shown else None)
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/plugs/{plug_id}/edit?error={quote(str(exc))}", status_code=303)
    return RedirectResponse(url="/admin/", status_code=303)


@router.post("/plug-groups")
def admin_create_plug_group(
    request: Request,
    name: str = Form(...),
    room_id: str = Form(""),
    enclosure_ids: list[int] = Form(default=[]),
    tuya_device_id: str = Form(""),
    tuya_local_key: str = Form(""),
    tuya_ip_address: str = Form(""),
    relay1_label: str = Form("Outlet 1"),
    relay1_purpose: str = Form(...),
    relay1_dps: str = Form("1"),
    relay2_label: str = Form("Outlet 2"),
    relay2_purpose: str = Form(...),
    relay2_dps: str = Form("2"),
    relay3_label: str = Form("Outlet 3"),
    relay3_purpose: str = Form(...),
    relay3_dps: str = Form("3"),
    usb_label: str = Form("USB"),
    usb_purpose: str = Form(...),
    usb_dps: str = Form("7"),
    ao1_label: str = Form("Always-On 1"),
    ao1_purpose: str = Form(...),
    ao2_label: str = Form("Always-On 2"),
    ao2_purpose: str = Form(...),
    ao3_label: str = Form("Always-On 3"),
    ao3_purpose: str = Form(...),
):
    """Creates a Plug Group from the "3 relays + USB + 3 Always-On" Plug Group Template — see
    CONTEXT.md: Plug Group, Plug Group Template; ADR 0017. Only template offered today; a device
    that doesn't match this shape still gets added one outlet at a time via the plain Add Plug
    form above."""
    if room_id:
        require_admin(request)  # a Room's Plug Groups are the Admin's (ADR 0065)
    smart_members = [
        {"label": relay1_label, "purpose": relay1_purpose, "switch_dps_key": relay1_dps},
        {"label": relay2_label, "purpose": relay2_purpose, "switch_dps_key": relay2_dps},
        {"label": relay3_label, "purpose": relay3_purpose, "switch_dps_key": relay3_dps},
        {"label": usb_label, "purpose": usb_purpose, "switch_dps_key": usb_dps},
    ]
    manual_members = [
        {"label": ao1_label, "purpose": ao1_purpose},
        {"label": ao2_label, "purpose": ao2_purpose},
        {"label": ao3_label, "purpose": ao3_purpose},
    ]
    try:
        own.require_same_owner(enclosure_ids)
        q.create_plug_group(
            name, int(room_id) if room_id else None, enclosure_ids,
            tuya_device_id or None, tuya_local_key or None, tuya_ip_address or None,
            smart_members, manual_members,
        )
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/?error={quote(str(exc))}", status_code=303)
    return RedirectResponse(url="/admin/", status_code=303)


@router.post("/plug-groups/{plug_group_id}/delete")
def admin_delete_plug_group(request: Request, plug_group_id: int):
    """Ungroups member Plugs rather than deleting them — see CONTEXT.md: Plug Group; ADR 0017."""
    group = q.get_plug_group(plug_group_id)
    if group and group["room_id"]:
        require_admin(request)
    q.delete_plug_group(plug_group_id)
    return RedirectResponse(url="/admin/", status_code=303)


@router.post("/plug-groups/{plug_group_id}/command")
def admin_send_plug_group_command(request: Request, plug_group_id: int, is_on: bool = Form(...)):
    """All On/All Off — see CONTEXT.md: All On / All Off; ADR 0017. Fans out to the Group's Smart
    members only; Always-On Outlets have no relay to command."""
    group = q.get_plug_group(plug_group_id)
    if group and group["room_id"]:
        require_admin(request)  # a Room's Plug Groups are the Admin's (ADR 0065)
    try:
        q.send_plug_group_command(plug_group_id, is_on)
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/?error={quote(str(exc))}", status_code=303)
    return RedirectResponse(url="/admin/", status_code=303)


@router.post("/rooms")
def admin_create_room(name: str = Form(...)):
    room_id = q.create_room(name)
    return RedirectResponse(url=f"/admin/rooms/{room_id}", status_code=303)


@router.get("/rooms/{room_id}")
def admin_room_detail(request: Request, room_id: int):
    room = q.get_room(room_id)
    if room is None:
        return RedirectResponse(url="/admin/enclosures", status_code=303)
    return templates.TemplateResponse(
        request, "admin_room.html",
        {
            "room": room,
            "schedule_drift_threshold_minutes": q.get_settings()["schedule_drift_threshold_minutes"],
            "error": request.query_params.get("error"),
        }
    )


@router.post("/rooms/{room_id}/update")
def admin_update_room(
    room_id: int,
    name: str = Form(...),
    light_on_time: str = Form(""),
    light_off_time: str = Form(""),
    light_notes: str = Form(""),
):
    try:
        q.update_room(room_id, name, light_on_time or None, light_off_time or None, light_notes or None)
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/rooms/{room_id}?error={quote(str(exc))}", status_code=303)
    return RedirectResponse(url=f"/admin/rooms/{room_id}", status_code=303)


@router.post("/rooms/{room_id}/delete")
def admin_delete_room(room_id: int):
    q.delete_room(room_id)
    return RedirectResponse(url="/admin/enclosures", status_code=303)


@router.post("/rooms/{room_id}/sensors")
def admin_create_room_sensor(
    room_id: int,
    label: str = Form(...),
    tracking_mode: str = Form("smart"),
    mac_address: str = Form(""),
    temp_min_f: float | None = Form(None),
    temp_max_f: float | None = Form(None),
    humidity_min: float | None = Form(None),
    humidity_max: float | None = Form(None),
    volatility_temperature: str = Form(""),
    volatility_humidity: str = Form(""),
):
    try:
        q.create_room_sensor(room_id, label, tracking_mode, mac_address or None,
                              _f_to_c(temp_min_f), _f_to_c(temp_max_f), humidity_min, humidity_max,
                              volatility_temperature or None, volatility_humidity or None)
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/rooms/{room_id}?error={quote(str(exc))}", status_code=303)
    return RedirectResponse(url=f"/admin/rooms/{room_id}", status_code=303)


@router.post("/room-sensors/{sensor_id}/delete")
def admin_delete_room_sensor(sensor_id: int, room_id: int = Form(...)):
    q.delete_sensor(sensor_id)
    return RedirectResponse(url=f"/admin/rooms/{room_id}", status_code=303)


@router.post("/room-sensors/{sensor_id}/dashboard-visibility")
def admin_set_room_sensor_dashboard_visibility(
    sensor_id: int, room_id: int = Form(...), show_on_dashboard: bool = Form(False),
):
    q.set_sensor_dashboard_visibility(sensor_id, show_on_dashboard)
    return RedirectResponse(url=f"/admin/rooms/{room_id}", status_code=303)


@router.post("/room-sensors/{sensor_id}/refresh")
async def admin_refresh_room_sensor(sensor_id: int):
    error = await _refresh_one_sensor(sensor_id)
    url = f"/admin/room-sensors/{sensor_id}/edit"
    return RedirectResponse(url=f"{url}?error={quote(error)}" if error else url, status_code=303)


@router.get("/room-sensors/{sensor_id}/edit")
def admin_edit_room_sensor(request: Request, sensor_id: int):
    sensor = q.get_sensor(sensor_id)
    if sensor is None:
        return RedirectResponse(url="/admin", status_code=303)
    sensor["target_temp_min_f"] = _c_to_f(sensor["target_temp_min_c"])
    sensor["target_temp_max_f"] = _c_to_f(sensor["target_temp_max_c"])
    return templates.TemplateResponse(
        request, "admin_room_sensor_edit.html",
        {"sensor": sensor, "rooms": q.list_rooms(), "error": request.query_params.get("error")}
    )


@router.post("/room-sensors/{sensor_id}/update")
def admin_update_room_sensor(
    sensor_id: int,
    room_id: int = Form(...),
    label: str = Form(...),
    tracking_mode: str = Form("smart"),
    mac_address: str = Form(""),
    temp_min_f: float | None = Form(None),
    temp_max_f: float | None = Form(None),
    humidity_min: float | None = Form(None),
    humidity_max: float | None = Form(None),
    auto_update_enabled: bool = Form(False),
    volatility_temperature: str = Form(""),
    volatility_humidity: str = Form(""),
):
    try:
        q.update_room_sensor(sensor_id, room_id, label, tracking_mode, mac_address or None,
                              _f_to_c(temp_min_f), _f_to_c(temp_max_f), humidity_min, humidity_max,
                              auto_update_enabled, volatility_temperature or None, volatility_humidity or None)
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/room-sensors/{sensor_id}/edit?error={quote(str(exc))}", status_code=303)
    return RedirectResponse(url=f"/admin/rooms/{room_id}", status_code=303)


def _view_data_window(range: str, end: str) -> dict:
    """Shared GET-side window/navigation bits for Graphs (see CONTEXT.md: Graphs; ADR 0022) — View
    Data itself dropped its own Range picker under ADR 0027."""
    start, end_date, days = vd.compute_window(range, end)
    today = datetime.now().date()
    next_end = end_date + timedelta(days=days)
    return {
        "dates": vd.date_list(start, end_date),
        "range": range if range in {key for key, _, _ in vd.RANGE_OPTIONS} else vd.DEFAULT_RANGE_KEY,
        "end": end_date.isoformat(),
        "range_options": vd.RANGE_OPTIONS,
        "prev_end": (start - timedelta(days=1)).isoformat(),
        "next_end": None if end_date >= today else min(next_end, today).isoformat(),
    }


@router.get("/rooms/{room_id}/data")
def admin_room_data(request: Request, room_id: int):
    """View Data index (see CONTEXT.md: View Data; ADR 0027) — a title per row, nothing else;
    clicking one opens that row's own detail page below."""
    room = q.get_room(room_id)
    if room is None:
        return RedirectResponse(url="/admin/enclosures", status_code=303)
    return templates.TemplateResponse(
        request, "view_data.html",
        {
            "owner_label": room["name"],
            "owner_kind": "room",
            "back_url": f"/admin/rooms/{room_id}",
            "sections": vd.build_room_sections(room_id),
            "error": request.query_params.get("error"),
        }
    )


@router.get("/enclosures/{enclosure_id}/data")
def admin_enclosure_data(request: Request, enclosure_id: int):
    """View Data index for an Enclosure — see admin_room_data above (same shape, different row set,
    same split View Data has always drawn between a Room and an Enclosure)."""
    enclosure = q.get_enclosure(enclosure_id)
    if enclosure is None:
        return RedirectResponse(url="/admin/enclosures", status_code=303)
    return templates.TemplateResponse(
        request, "view_data.html",
        {
            "owner_label": enclosure["name"],
            "owner_kind": "enclosure",
            "back_url": f"/admin/enclosures/{enclosure_id}",
            "sections": vd.build_enclosure_sections(enclosure_id),
            "error": request.query_params.get("error"),
        }
    )


@router.get("/rooms/{room_id}/graphs")
def admin_room_graphs(request: Request, room_id: int, range: str = "month", end: str = ""):
    """Graphs (see CONTEXT.md: Graphs, Overlay; ADR 0022) — same rows as View Data, charted instead
    of tabled. Strictly read-only: no POST route exists here, unlike View Data's cell-edit routes."""
    room = q.get_room(room_id)
    if room is None:
        return RedirectResponse(url="/admin/enclosures", status_code=303)
    window = _view_data_window(range, end)
    dates = window["dates"]
    sections = gq.build_room_graph_sections(room_id, dates[0], dates[-1], len(dates))
    selected = request.query_params.getlist("rows")
    return templates.TemplateResponse(
        request, "graphs.html",
        {
            "owner_label": room["name"],
            "owner_kind": "room",
            "back_url": f"/admin/rooms/{room_id}",
            "sections": sections,
            "overlay_rows": gq.rows_by_key(sections, selected),
            "selected_keys": set(selected),
            "error": request.query_params.get("error"),
            **window,
        }
    )


@router.get("/enclosures/{enclosure_id}/graphs")
def admin_enclosure_graphs(request: Request, enclosure_id: int, range: str = "month", end: str = ""):
    """Graphs for an Enclosure — see admin_room_graphs above (same shape, different row set, same
    as View Data's own Room/Enclosure split)."""
    enclosure = q.get_enclosure(enclosure_id)
    if enclosure is None:
        return RedirectResponse(url="/admin/enclosures", status_code=303)
    window = _view_data_window(range, end)
    dates = window["dates"]
    sections = gq.build_enclosure_graph_sections(enclosure_id, dates[0], dates[-1], len(dates))
    selected = request.query_params.getlist("rows")
    return templates.TemplateResponse(
        request, "graphs.html",
        {
            "owner_label": enclosure["name"],
            "owner_kind": "enclosure",
            "back_url": f"/admin/enclosures/{enclosure_id}",
            "sections": sections,
            "overlay_rows": gq.rows_by_key(sections, selected),
            "selected_keys": set(selected),
            "error": request.query_params.get("error"),
            **window,
        }
    )


@router.get("/sensors/{sensor_id}/readings/{metric_key}")
def admin_reading_detail(request: Request, sensor_id: int, metric_key: str):
    """Every real Reading for one Sensor+metric (see CONTEXT.md: View Data; ADR 0027) — reached by
    clicking that row's title on the View Data index. Only ever editable for a Manual Sensor; a
    Smart one's Reading is shown read-only, same split View Data has always drawn."""
    sensor = q.get_sensor(sensor_id)
    if sensor is None:
        return RedirectResponse(url="/admin", status_code=303)
    try:
        metric = et.metric_by_key(metric_key)
    except ValueError:
        return RedirectResponse(url="/admin", status_code=303)
    owner_path = (
        f"/admin/rooms/{sensor['room_id']}/data" if sensor["room_id"]
        else f"/admin/enclosures/{sensor['enclosure_id']}/data"
    )
    entries = vd.list_reading_entries(sensor_id, metric_key)
    return templates.TemplateResponse(
        request, "view_data_detail.html",
        {
            "row_type": "reading",
            "title": f"{sensor['label']} — {metric.label or metric.key.replace('_', ' ').title()}",
            "editable": sensor["tracking_mode"] == "manual",
            "entries": entries,
            "prefill": vd.entry_prefill(entries, retry=_add_retry(request)),
            "metric": metric,
            "post_action": f"/admin/sensors/{sensor_id}/readings/{metric_key}/entries",
            "back_url": owner_path,
            "error": request.query_params.get("error"),
        }
    )


@router.post("/sensors/{sensor_id}/readings/{metric_key}/entries")
def admin_reading_entries(
    sensor_id: int,
    metric_key: str,
    action: str = Form(...),
    entry_id: str = Form(""),
    date: str = Form(""),
    period_slot: str = Form("afternoon"),
    value: str = Form(""),
):
    """Add/Edit/Delete one Reading entry (see CONTEXT.md: View Data, Period Slot; ADR 0026, ADR
    0027) — only ever reachable for a Manual Sensor; add_reading_entry() itself rejects a Smart
    one."""
    own.require_entry("sensor_reading", entry_id, "sensor_id", sensor_id)
    error = None
    try:
        metric = et.metric_by_key(metric_key)
        if action == "delete":
            vd.delete_reading_entry(int(entry_id), metric_key)
        else:
            try:
                parsed = float(value) if value.strip() else None
            except ValueError:
                raise ValueError(f"{value!r} isn't a valid number.")
            if parsed is None:
                raise ValueError("Enter a value.")
            if metric.converts_f_c:
                parsed = _f_to_c(parsed)
            if action == "add":
                vd.add_reading_entry(sensor_id, metric_key, date, period_slot, parsed)
            elif action == "update":
                vd.update_reading_entry(int(entry_id), metric_key, parsed)
            else:
                raise ValueError(f"Unknown action: {action!r}")
    except ValueError as exc:
        error = str(exc)
    params = {"error": error} if error else {}
    if error and action == "add":
        params.update(date=date, period_slot=period_slot)
    qs = f"?{urlencode(params)}" if params else ""
    return RedirectResponse(url=f"/admin/sensors/{sensor_id}/readings/{metric_key}{qs}", status_code=303)


@router.get("/enclosures/{enclosure_id}/care-events/{kind}")
def admin_care_event_detail(request: Request, enclosure_id: int, kind: str):
    """Every real Care Event of one kind for one Enclosure (see CONTEXT.md: View Data; ADR 0027)."""
    enclosure = q.get_enclosure(enclosure_id)
    if enclosure is None or kind not in CARE_EVENT_KINDS:
        return RedirectResponse(url="/admin/enclosures", status_code=303)
    entries = vd.list_care_event_entries(enclosure_id, kind)
    return templates.TemplateResponse(
        request, "view_data_detail.html",
        {
            "row_type": "care",
            "title": kind.replace("_", " ").capitalize(),
            "editable": True,
            "entries": entries,
            "prefill": vd.entry_prefill(entries, retry=_add_retry(request), allow_exact=True),
            "kind": kind,
            "animals": enclosure["animals"],
            "recent_foods": q.list_recent_foods(enclosure_id) if kind == "feeding" else [],
            "prey_states": PREY_STATES, "prey_state_labels": PREY_STATE_LABELS,
            "feeding_results": FEEDING_RESULTS, "feeding_result_labels": FEEDING_RESULT_LABELS,
            "post_action": f"/admin/enclosures/{enclosure_id}/care-events/{kind}/entries",
            "back_url": f"/admin/enclosures/{enclosure_id}/data",
            "error": request.query_params.get("error"),
        }
    )


@router.post("/enclosures/{enclosure_id}/care-events/{kind}/entries")
def admin_care_event_entries(
    enclosure_id: int,
    kind: str,
    action: str = Form(...),
    entry_id: str = Form(""),
    date: str = Form(""),
    time: str = Form(""),
    period_slot: str = Form("afternoon"),
    note: str = Form(""),
    animal_id: str = Form(""),
    # Feeding Detail fields (see CONTEXT.md: Feeding Detail; ADR 0042/0043) — only ever submitted
    # by this route's own feeding-kind Add/Edit forms; ignored for every other kind.
    food: str = Form(""),
    count: str = Form(""),
    prey_state: str = Form(""),
    result: str = Form(""),
):
    """Add/Edit/Delete one Care Event entry (see CONTEXT.md: View Data, Period Slot; ADR 0026, ADR
    0027) — period_slot "exact" means use the `time` field as-is; any other value (a Period Slot
    name) overrides whatever's in `time` with that slot's own fixed HH:MM."""
    own.require_entry("care_event", entry_id, "enclosure_id", enclosure_id)
    own.require_visible("animal", animal_id)
    error = None
    try:
        if action == "delete":
            vd.delete_care_event_entry(int(entry_id))
        else:
            resolved_time = time if period_slot == "exact" else PERIOD_SLOT_HHMM.get(period_slot)
            aid = int(animal_id) if animal_id else None
            count_val = int(count) if count else None
            if action == "add":
                vd.add_care_event_entry(
                    enclosure_id, kind, date, resolved_time or None, note or None, aid,
                    food or None, count_val, prey_state or None, result or "accepted",
                )
            elif action == "update":
                vd.update_care_event_entry(
                    int(entry_id), kind, date, resolved_time or None, note or None, aid,
                    food or None, count_val, prey_state or None, result or "accepted",
                )
            else:
                raise ValueError(f"Unknown action: {action!r}")
    except ValueError as exc:
        error = str(exc)
    params = {"error": error} if error else {}
    if error and action == "add":
        params.update(date=date, period_slot=period_slot, time=time)
    qs = f"?{urlencode(params)}" if params else ""
    return RedirectResponse(url=f"/admin/enclosures/{enclosure_id}/care-events/{kind}{qs}", status_code=303)


@router.get("/animals/{animal_id}/log/metric/{field}")
def admin_animal_metric_detail(request: Request, animal_id: int, field: str):
    """Every real Weight/Length/Count entry for one Animal (see CONTEXT.md: Animal Log, View Data;
    ADR 0027)."""
    animal = q.get_animal(animal_id)
    if animal is None:
        return RedirectResponse(url="/admin/enclosures", status_code=303)
    try:
        label, unit, decimals, step = vd.animal_metric_field_info(field)
    except ValueError:
        return RedirectResponse(url=f"/admin/enclosures/{animal['enclosure_id']}/data", status_code=303)
    entries = vd.list_animal_metric_entries(animal_id, field)
    return templates.TemplateResponse(
        request, "view_data_detail.html",
        {
            "row_type": "animal_metric",
            "title": f"{animal['name']} — {label}",
            "editable": True,
            "entries": entries,
            "prefill": vd.entry_prefill(entries, retry=_add_retry(request)),
            "unit": unit,
            "decimals": decimals,
            "step": step,
            "post_action": f"/admin/animals/{animal_id}/log/metric/{field}/entries",
            "back_url": f"/admin/enclosures/{animal['enclosure_id']}/data",
            "error": request.query_params.get("error"),
        }
    )


@router.post("/animals/{animal_id}/log/metric/{field}/entries")
def admin_animal_metric_entries(
    animal_id: int,
    field: str,
    action: str = Form(...),
    entry_id: str = Form(""),
    date: str = Form(""),
    period_slot: str = Form("afternoon"),
    value: str = Form(""),
):
    """Add/Edit/Delete one Weight/Length/Count entry (see CONTEXT.md: Animal Log, View Data, Period
    Slot; ADR 0026, ADR 0027)."""
    own.require_entry("animal_log", entry_id, "animal_id", animal_id)
    animal = q.get_animal(animal_id)
    error = None
    if animal is None:
        error = "Animal not found."
    else:
        try:
            if action == "delete":
                vd.delete_animal_metric_entry(int(entry_id), field)
            else:
                try:
                    parsed = (int(value) if field == "count" else float(value)) if value.strip() else None
                except ValueError:
                    raise ValueError(f"{value!r} isn't a valid number.")
                if parsed is None:
                    raise ValueError("Enter a value.")
                if action == "add":
                    vd.add_animal_metric_entry(animal_id, field, date, period_slot, parsed)
                elif action == "update":
                    vd.update_animal_metric_entry(int(entry_id), field, parsed)
                else:
                    raise ValueError(f"Unknown action: {action!r}")
        except ValueError as exc:
            error = str(exc)
    params = {"error": error} if error else {}
    if error and action == "add":
        params.update(date=date, period_slot=period_slot)
    qs = f"?{urlencode(params)}" if params else ""
    return RedirectResponse(url=f"/admin/animals/{animal_id}/log/metric/{field}{qs}", status_code=303)


@router.get("/animals/{animal_id}/log/condition")
def admin_animal_condition_detail(request: Request, animal_id: int):
    """Every real Condition entry for one Animal (see CONTEXT.md: Animal Log, View Data; ADR 0027)."""
    animal = q.get_animal(animal_id)
    if animal is None:
        return RedirectResponse(url="/admin/enclosures", status_code=303)
    entries = vd.list_animal_condition_entries(animal_id)
    return templates.TemplateResponse(
        request, "view_data_detail.html",
        {
            "row_type": "animal_condition",
            "title": f"{animal['name']} — Condition",
            "editable": True,
            "entries": entries,
            "prefill": vd.entry_prefill(entries, retry=_add_retry(request)),
            "animal_conditions": ANIMAL_CONDITIONS,
            "animal_condition_labels": ANIMAL_CONDITION_LABELS,
            "post_action": f"/admin/animals/{animal_id}/log/condition/entries",
            "back_url": f"/admin/enclosures/{animal['enclosure_id']}/data",
            "error": request.query_params.get("error"),
        }
    )


@router.post("/animals/{animal_id}/log/condition/entries")
def admin_animal_condition_entries(
    animal_id: int,
    action: str = Form(...),
    entry_id: str = Form(""),
    date: str = Form(""),
    period_slot: str = Form("afternoon"),
    condition: str = Form(""),
    note: str = Form(""),
):
    """Add/Edit/Delete one Condition entry (see CONTEXT.md: Animal Log, View Data, Period Slot; ADR
    0026, ADR 0027)."""
    own.require_entry("animal_log", entry_id, "animal_id", animal_id)
    error = None
    try:
        if action == "delete":
            vd.delete_animal_condition_entry(int(entry_id))
        elif action == "add":
            if not condition:
                raise ValueError("Pick a Condition.")
            vd.add_animal_condition_entry(animal_id, date, period_slot, condition, note or None)
        elif action == "update":
            if not condition:
                raise ValueError("Pick a Condition.")
            vd.update_animal_condition_entry(int(entry_id), condition, note or None)
        else:
            raise ValueError(f"Unknown action: {action!r}")
    except ValueError as exc:
        error = str(exc)
    params = {"error": error} if error else {}
    if error and action == "add":
        params.update(date=date, period_slot=period_slot)
    qs = f"?{urlencode(params)}" if params else ""
    return RedirectResponse(url=f"/admin/animals/{animal_id}/log/condition{qs}", status_code=303)


@router.get("/plugs/{plug_id}/status")
def admin_plug_status_detail(request: Request, plug_id: int):
    """Every Status transition for one Plug (see CONTEXT.md: View Data, Plug; ADR 0027) — read-only,
    always auto-collected (a Smart Plug's own detector) or self-reported (a Manual Plug's Command
    log), never hand-edited."""
    plug = q.get_plug(plug_id)
    if plug is None:
        return RedirectResponse(url="/admin", status_code=303)
    owner_path = (
        f"/admin/rooms/{plug['room_id']}/data" if plug["room_id"]
        else f"/admin/enclosures/{plug['enclosure_ids'][0]}/data" if plug["enclosure_ids"]
        else "/admin"
    )
    return templates.TemplateResponse(
        request, "view_data_detail.html",
        {
            "row_type": "plug_status",
            "title": f"{plug['label']} — Status",
            "editable": False,
            "entries": vd.list_plug_status_entries(plug_id),
            "back_url": owner_path,
            "error": request.query_params.get("error"),
        }
    )


@router.get("/plugs/{plug_id}/telemetry/{field}")
def admin_plug_telemetry_detail(request: Request, plug_id: int, field: str):
    """Every Data Capture reading of one field for one Plug — read-only, same as Status above (see
    CONTEXT.md: View Data, Plug; ADR 0027)."""
    plug = q.get_plug(plug_id)
    if plug is None:
        return RedirectResponse(url="/admin", status_code=303)
    try:
        unit = vd.plug_telemetry_unit(field)
    except ValueError:
        return RedirectResponse(url="/admin", status_code=303)
    owner_path = (
        f"/admin/rooms/{plug['room_id']}/data" if plug["room_id"]
        else f"/admin/enclosures/{plug['enclosure_ids'][0]}/data" if plug["enclosure_ids"]
        else "/admin"
    )
    return templates.TemplateResponse(
        request, "view_data_detail.html",
        {
            "row_type": "plug_telemetry",
            "title": f"{plug['label']} — {field.capitalize()}",
            "editable": False,
            "entries": vd.list_plug_telemetry_entries(plug_id, field),
            "unit": unit,
            "back_url": owner_path,
            "error": request.query_params.get("error"),
        }
    )


@router.get("/app/knowledge-base")
def admin_knowledge_base(request: Request):
    """The Species Profile Knowledge Base (see CONTEXT.md: Knowledge Base; ADR 0054) — 7 editable
    reference tables of care parameters on one page, with a search box filtering all of them live
    client-side (web/static/app.js's filterKnowledgeBase). Replaces the old static, uneditable
    SPECIES_PROFILES literal as the source every Species Profile picker across the app now reads
    from (see web/species_kb_queries.py's species_profile_js_context)."""
    return templates.TemplateResponse(
        request, "admin_knowledge_base.html",
        {
            "categories": skb.PROFILE_CATEGORIES,
            "profiles_by_category": skq.all_profiles_by_category(),
            "error": request.query_params.get("error"),
        }
    )


@router.post("/app/knowledge-base/{category_key}/create")
async def admin_create_knowledge_base_profile(category_key: str, request: Request):
    form = await request.form()
    category = skb.category_by_key(category_key)
    field_values = {f.column: form.get(f.column) for f in category.fields}
    try:
        skq.create_profile(
            category_key, form.get("common_name", ""), form.get("scientific_name") or None,
            form.get("notes") or None, field_values, source=form.get("source"),
        )
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/app/knowledge-base?error={quote(str(exc))}#kb-{category_key}", status_code=303)
    return RedirectResponse(url=f"/admin/app/knowledge-base#kb-{category_key}", status_code=303)


@router.post("/app/knowledge-base/{category_key}/{profile_id}/update")
async def admin_update_knowledge_base_profile(category_key: str, profile_id: int, request: Request):
    form = await request.form()
    category = skb.category_by_key(category_key)
    field_values = {f.column: form.get(f.column) for f in category.fields}
    try:
        skq.update_profile(
            category_key, profile_id, form.get("common_name", ""), form.get("scientific_name") or None,
            form.get("notes") or None, field_values, source=form.get("source"),
        )
    except ValueError as exc:
        return RedirectResponse(url=f"/admin/app/knowledge-base?error={quote(str(exc))}#kb-{category_key}", status_code=303)
    return RedirectResponse(url=f"/admin/app/knowledge-base#kb-{category_key}", status_code=303)


@router.post("/app/knowledge-base/{category_key}/{profile_id}/delete")
def admin_delete_knowledge_base_profile(category_key: str, profile_id: int):
    skb.category_by_key(category_key)  # raises ValueError (-> 500) on a bad category; never user-reachable
    skq.delete_profile(category_key, profile_id)
    return RedirectResponse(url=f"/admin/app/knowledge-base#kb-{category_key}", status_code=303)


@router.get("/app/gene-catalog")
def admin_gene_catalog(request: Request):
    """The Gene Catalog (see CONTEXT.md: Gene, Gene Catalog; RHA-104): every species' Genes on one
    page, inline-editable, with the Knowledge Base page's live search (filterKnowledgeBase)."""
    return templates.TemplateResponse(
        request, "admin_gene_catalog.html",
        {
            "genes_by_species": gcq.list_genes_by_species(),
            "species_choices": gcq.species_choices(),
            "inheritances": gcq.INHERITANCES, "inheritance_labels": gcq.INHERITANCE_LABELS,
            "error": request.query_params.get("error"),
        }
    )


def _gene_catalog_redirect(error: str | None = None, anchor: str = "") -> RedirectResponse:
    query = f"?error={quote(error)}" if error else ""
    return RedirectResponse(url=f"/admin/app/gene-catalog{query}{anchor}", status_code=303)


@router.post("/app/gene-catalog/create")
def admin_create_gene(species: str = Form(""), name: str = Form(""), inheritance: str = Form(""), notes: str = Form("")):
    """species arrives as "<category>:<profile_key>" from the Add Gene form's picker."""
    category, _, species_key = species.partition(":")
    try:
        gcq.create_gene(category, species_key, name, inheritance, notes)
    except ValueError as exc:
        return _gene_catalog_redirect(str(exc), "#gene-new")
    return _gene_catalog_redirect(anchor=f"#genes-{category}-{species_key}")


@router.post("/app/gene-catalog/{gene_id}/update")
def admin_update_gene(gene_id: int, name: str = Form(""), inheritance: str = Form(""), notes: str = Form("")):
    try:
        gcq.update_gene(gene_id, name, inheritance, notes)
    except ValueError as exc:
        return _gene_catalog_redirect(str(exc))
    return _gene_catalog_redirect()


@router.post("/app/gene-catalog/{gene_id}/delete")
def admin_delete_gene(gene_id: int):
    try:
        gcq.delete_gene(gene_id)
    except ValueError as exc:
        return _gene_catalog_redirect(str(exc))
    return _gene_catalog_redirect()


# --- Lineage (see CONTEXT.md: Lineage; RHA-106) ------------------------------------------------------

def _lineage_redirect(animal_id: int, owner_entry_id: int | None = None, error: str | None = None) -> RedirectResponse:
    """Back to wherever the slot lives: a described entry's page, or the Animal's Edit page."""
    query = f"?error={quote(error)}" if error else ""
    if owner_entry_id:
        return RedirectResponse(url=f"/admin/animals/{animal_id}/lineage/{owner_entry_id}{query}#lineage", status_code=303)
    return RedirectResponse(url=f"/admin/animals/{animal_id}/edit{query}#lineage", status_code=303)


def _entry_id(value: str) -> int | None:
    return int(value) if value and value.isdigit() else None


@router.post("/animals/{animal_id}/lineage/link")
def admin_link_parent(animal_id: int, owner_entry_id: str = Form(""), role: str = Form(""),
                      parent_animal_id: str = Form("")):
    owner = _entry_id(owner_entry_id)
    own.require_visible("animal", parent_animal_id if parent_animal_id.isdigit() else None)
    try:
        if not parent_animal_id.isdigit():
            raise ValueError("Pick an Animal to link.")
        linq.link_parent(animal_id, owner, role, int(parent_animal_id))
    except ValueError as exc:
        return _lineage_redirect(animal_id, owner, str(exc))
    return _lineage_redirect(animal_id, owner)


@router.post("/animals/{animal_id}/lineage/copy")
def admin_copy_lineage(animal_id: int, source_animal_id: str = Form(""), replace: str = Form("")):
    """Copy Lineage from another Animal (RHA-107): a deep copy, independent afterwards."""
    own.require_visible("animal", source_animal_id if source_animal_id.isdigit() else None)
    try:
        if not source_animal_id.isdigit():
            raise ValueError("Pick an Animal to copy the Lineage from.")
        linq.copy_lineage(animal_id, int(source_animal_id), replace=bool(replace))
    except ValueError as exc:
        return _lineage_redirect(animal_id, None, str(exc))
    return _lineage_redirect(animal_id)


@router.post("/animals/{animal_id}/lineage/describe")
def admin_describe_parent(animal_id: int, owner_entry_id: str = Form(""), role: str = Form(""),
                          name: str = Form(""), morph: str = Form("")):
    owner = _entry_id(owner_entry_id)
    try:
        linq.describe_parent(animal_id, owner, role, name, morph)
    except ValueError as exc:
        return _lineage_redirect(animal_id, owner, str(exc))
    return _lineage_redirect(animal_id, owner)


@router.get("/animals/{animal_id}/lineage/{entry_id}")
def admin_lineage_entry(request: Request, animal_id: int, entry_id: int):
    """A described Lineage Entry's own page: its name, Morph, Genetics and its Sire/Dam slots."""
    animal = q.get_animal(animal_id)
    try:
        if animal is None:
            raise ValueError("That Animal no longer exists.")
        entry = linq.get_entry(animal_id, entry_id)
    except ValueError:
        return RedirectResponse(url=f"/admin/animals/{animal_id}/edit#lineage" if animal else "/admin", status_code=303)
    if entry["linked_animal_id"]:
        return RedirectResponse(url=f"/admin/animals/{entry['linked_animal_id']}/edit#lineage", status_code=303)
    species = genq.genetics_species(animal)
    genetics = genq.list_genetics("entry", entry_id)
    if entry["child_entry_id"]:
        owner = linq.get_entry(animal_id, entry["child_entry_id"])
        back_url = f"/admin/animals/{animal_id}/lineage/{owner['id']}#lineage"
        back_label = owner["name"] or f"Unnamed {linq.ROLE_LABELS[owner['role']]}"
    else:
        back_url, back_label = f"/admin/animals/{animal_id}/edit#lineage", f"Edit {animal['name']}"
    return templates.TemplateResponse(
        request, "admin_lineage_entry.html",
        {
            "animal": animal, "entry": entry, "entry_label": linq.ROLE_LABELS[entry["role"]],
            "back_url": back_url, "back_label": back_label,
            "genetics_species": species, "genetics": genetics,
            "genetics_line": genq.notation(entry["morph"], genetics),
            "species_genes": genq.catalog_for(species),
            "genetics_base": f"/admin/animals/{animal_id}/lineage/{entry_id}/genetics",
            "slots": linq.slots_for(animal_id, entry_id),
            **_genetics_labels(),
            "error": request.query_params.get("error"),
        }
    )


def _entry_page(animal_id: int, entry_id: int, error: str | None = None, anchor: str = "") -> RedirectResponse:
    query = f"?error={quote(error)}" if error else ""
    return RedirectResponse(url=f"/admin/animals/{animal_id}/lineage/{entry_id}{query}{anchor}", status_code=303)


@router.post("/animals/{animal_id}/lineage/{entry_id}/update")
def admin_update_lineage_entry(animal_id: int, entry_id: int, name: str = Form(""), morph: str = Form("")):
    try:
        linq.update_described(animal_id, entry_id, name, morph)
    except ValueError as exc:
        return _entry_page(animal_id, entry_id, str(exc))
    return _entry_page(animal_id, entry_id)


@router.post("/animals/{animal_id}/lineage/{entry_id}/delete")
def admin_delete_lineage_entry(animal_id: int, entry_id: int):
    try:
        owner = linq.get_entry(animal_id, entry_id)["child_entry_id"]
        linq.remove_entry(animal_id, entry_id)
    except ValueError as exc:
        return _lineage_redirect(animal_id, None, str(exc))
    return _lineage_redirect(animal_id, owner)


@router.post("/animals/{animal_id}/lineage/{entry_id}/genetics/add")
def admin_add_entry_gene(animal_id: int, entry_id: int, gene_id: str = Form(""), new_gene_name: str = Form(""),
                         new_gene_inheritance: str = Form(""), state: str = Form(""), percent: str = Form(""),
                         evidence: str = Form("")):
    try:
        linq.add_entry_gene(animal_id, entry_id, int(gene_id) if gene_id.isdigit() else None, state, percent,
                            evidence or None, new_gene_name=new_gene_name, new_gene_inheritance=new_gene_inheritance)
    except ValueError as exc:
        return _entry_page(animal_id, entry_id, str(exc), "#genetics")
    return _entry_page(animal_id, entry_id, anchor="#genetics")


@router.post("/animals/{animal_id}/lineage/{entry_id}/genetics/{row_id}/update")
def admin_update_entry_gene(animal_id: int, entry_id: int, row_id: int, state: str = Form(""),
                            percent: str = Form(""), evidence: str = Form("")):
    try:
        linq.update_entry_gene(animal_id, entry_id, row_id, state, percent, evidence or None)
    except ValueError as exc:
        return _entry_page(animal_id, entry_id, str(exc), "#genetics")
    return _entry_page(animal_id, entry_id, anchor="#genetics")


@router.post("/animals/{animal_id}/lineage/{entry_id}/genetics/{row_id}/delete")
def admin_delete_entry_gene(animal_id: int, entry_id: int, row_id: int):
    try:
        linq.delete_entry_gene(animal_id, entry_id, row_id)
    except ValueError as exc:
        return _entry_page(animal_id, entry_id, str(exc), "#genetics")
    return _entry_page(animal_id, entry_id, anchor="#genetics")
