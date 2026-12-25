"""Husbandry Tracker dashboard — FastAPI app, served by uvicorn on localhost:22255 (see docker-compose.yml).

Phase 2, v1 scope (see CONTEXT.md decisions): dashboard + logbook, no alerting. Login is now
required on every request (see web/auth.py's AuthMiddleware; CONTEXT.md: User Account, Role,
Session; ADR 0058; RHA-99). The dashboard is mostly a glance-only view — Schedules and Care logging live on the Enclosure's Admin
page instead (see web/admin.py), with the dashboard's Care pill linking straight there. One
deliberate exception to "glance-only": every Reading pill also carries a small Sparkline (see
CONTEXT.md: Sparkline; ADR 0022) — the full Graphs page itself lives only on the Admin side (see
web/admin.py), reached the same way as View Data. Three actions do live here directly rather than
redirecting to Admin, because they're tightly bound to what's already on screen: Refresh (a live BLE
read), a Manual Sensor's Log Reading form, and dragging an Enclosure panel onto a Room to reassign it
(see CONTEXT.md: Room) — the drop handlers are in web/static/app.js, persisted via
assign_enclosure_room below.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import markdown
from markupsafe import Markup
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from active_plugins import is_plugin_active
from app_paths import APP_ROOT
from version import APP_VERSION
from db.db import get_connection, init_db
from schemas import enclosure_types as et
from web.govee_refresh import refresh_sensors
from web.add_pet import router as add_pet_router
from web.admin import router as admin_router
from web.auth import AuthMiddleware, is_admin
from web.backfill import router as backfill_router
from web.admin_queries import get_settings, is_fresh_install
from web.image_storage import IMAGES_DIR
from web.login import router as login_router
from web.queries import CARE_EVENT_KINDS, assign_enclosure_room, get_dashboard_data, log_reading, reorder_rooms
from web.setup import router as setup_router
from ingest import alerts
from web.status import care_interval_status, target_range_status
from web import assistant_connect
from web import assistant_install
from web import mailer
from web import phone_alerts
from web import status_report
from web import auth_queries as auth_q
from web.theme import DEFAULT_SWATCH, THEMES, install as install_theme, theme_for_request

BASE_DIR = APP_ROOT / "web"
USER_GUIDE_PATH = APP_ROOT / "docs" / "USER_GUIDE.md"

app = FastAPI(title="Husbandry Tracker")
app.add_middleware(AuthMiddleware)
app.include_router(login_router)
app.include_router(admin_router)
app.include_router(setup_router)
app.include_router(add_pet_router)
app.include_router(backfill_router)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
# Animal Photo / Enclosure Photo (see CONTEXT.md: Animal Photo, Enclosure Photo) — served straight
# off disk, same as /static. Pre-created so this mount doesn't fail on a fresh install that's never
# had a photo uploaded yet (StaticFiles requires its directory to exist).
(IMAGES_DIR / "animals").mkdir(parents=True, exist_ok=True)
(IMAGES_DIR / "enclosures").mkdir(parents=True, exist_ok=True)
app.mount("/images", StaticFiles(directory=IMAGES_DIR), name="images")
templates = Jinja2Templates(directory=BASE_DIR / "templates")
install_theme(templates)  # data-theme on <html> (see web/theme.py; RHA-118)
templates.env.globals["target_range_status"] = target_range_status
templates.env.globals["care_interval_status"] = care_interval_status
# Lets dashboard.html's reading_row()/reading_log_form() macros loop over every possible Target
# Range metric (not just temperature/humidity) generically — see CONTEXT.md: Reading, Target Range.
templates.env.globals["TARGET_RANGE_METRICS"] = et.TARGET_RANGE_METRICS

# Cache-busting query string for /static/app.js and /static/style.css (every template appends
# ?v={{ asset_version }} to both) — browsers cache static JS/CSS aggressively, sometimes surviving
# an ordinary page refresh, so an edit to either file could otherwise run stale in an already-open
# tab even after the Website process itself has been restarted. The newest mtime across web/static/
# changes this value on any edit, forcing a fresh fetch; computed once at startup since a running
# process's own static files don't change underneath it (a genuine edit requires a restart anyway).
templates.env.globals["asset_version"] = str(int(
    max(f.stat().st_mtime for f in (BASE_DIR / "static").iterdir() if f.is_file())
))


@app.on_event("startup")
def _startup() -> None:
    init_db()


def _c_to_f(celsius: float | None) -> float | None:
    return None if celsius is None else celsius * 9 / 5 + 32


def _f_to_c(fahrenheit: float | None) -> float | None:
    return None if fahrenheit is None else (fahrenheit - 32) * 5 / 9


templates.env.filters["c_to_f"] = _c_to_f
# Embeds a Sparkline's points as a <canvas data-points="..."> attribute (see CONTEXT.md: Sparkline;
# ADR 0022) — Jinja2Templates has no built-in tojson (that's Flask-specific); plain json.dumps here
# still comes out HTML-attribute-safe because Jinja's default autoescaping still applies to a
# filter's string output, same as any other {{ }} expression.
templates.env.filters["tojson"] = json.dumps


@app.get("/")
def dashboard(request: Request):
    # Setup Wizard (see CONTEXT.md: Setup Wizard; ADR 0031) — auto-triggers on a database with zero
    # Rooms and zero Enclosures. ?setup=skip (set by the Wizard's own "Skip for now" link) bypasses
    # this once so skipping actually lands on the dashboard instead of redirecting straight back.
    # The Setup Wizard is Admin-only (it sets up Rooms), so a Keeper just sees the empty Dashboard.
    if request.query_params.get("setup") != "skip" and is_fresh_install() and is_admin(request):
        return RedirectResponse(url="/setup/", status_code=303)
    data = get_dashboard_data()
    user = getattr(request.state, "user", None)
    return templates.TemplateResponse(
        request, "dashboard.html",
        {"rooms": data["rooms"], "ungrouped": data["ungrouped"], "care_kinds": CARE_EVENT_KINDS,
         "error": request.query_params.get("error"),
         "assistant_intro": user is not None and is_plugin_active(ASSISTANT_PLUGIN)
                            and auth_q.show_assistant_intro(user["id"])}
    )


@app.get("/guide")
def guide(request: Request):
    # Rendered fresh on every request (not cached) — it's a local doc file that can be edited,
    # and page loads here are rare enough that re-parsing markdown each time is a non-issue.
    text = USER_GUIDE_PATH.read_text(encoding="utf-8")
    content_html = markdown.markdown(text, extensions=["tables", "fenced_code", "toc"])
    return templates.TemplateResponse(request, "guide.html", {"content_html": content_html})


# Help (see CONTEXT.md: Help; ADR 0039) — a separate, visual "what does this page show/do"
# reference, one topic per main screen, distinct from the Guide's own setup-walkthrough content.
# Each topic's actual write-up is a standalone HTML fragment (docs/help/{slug}.html, no Jinja
# inside it) so "the contents" stay reusable on their own, not entangled with this app's chrome.
HELP_DIR = APP_ROOT / "docs" / "help"
HELP_TOPICS: list[dict] = [
    {"slug": "dashboard", "title": "Dashboard", "summary": "Your Rooms and Enclosures at a glance — Readings, Sparklines, and quick actions."},
    {"slug": "rooms", "title": "Rooms", "summary": "Grouping Enclosures together, plus any shared ambient Sensors/Plugs."},
    {"slug": "enclosures", "title": "Enclosures", "summary": "The core unit — one per animal or tank, with its own Animals, Sensors, and Plugs."},
    {"slug": "plugs", "title": "Plugs", "summary": "Smart or manual outlets controlling heat, light, humidity, and more."},
    {"slug": "sensors", "title": "Sensors", "summary": "Tracking Temperature, Humidity, pH, and other metrics over time."},
    {"slug": "accounts", "title": "Accounts and Login", "summary": "The Admin, Keepers and Guest Accounts, and how to recover a lost password."},
]
_HELP_TOPICS_BY_SLUG = {topic["slug"]: topic for topic in HELP_TOPICS}


# Help's index also carries what used to be the separate About page (RHA-131): which version is
# installed (see version.py), so a user can tell whether they're on the latest release or quote it
# when asking for help.
RELEASES_URL = "https://github.com/caskabove/HusbandryTracker/releases"


@app.get("/help")
def help_index(request: Request):
    return templates.TemplateResponse(request, "help_index.html", {
        "topics": HELP_TOPICS, "app_version": APP_VERSION, "releases_url": RELEASES_URL,
    })


@app.get("/help/{slug}")
def help_topic(request: Request, slug: str):
    topic = _HELP_TOPICS_BY_SLUG.get(slug)
    if topic is None:
        raise HTTPException(status_code=404, detail="Unknown Help topic.")
    content_html = (HELP_DIR / f"{slug}.html").read_text(encoding="utf-8")
    return templates.TemplateResponse(request, "help.html", {"title": topic["title"], "content_html": content_html})


@app.get("/about")
def about():
    """Old About page, folded into Help (RHA-131); kept so bookmarks still land somewhere."""
    return RedirectResponse(url="/help#about", status_code=301)


# Account — the logged-in User Account's own page, open to every Role (unlike App Admin). Today
# that's the color Theme (see web/theme.py, CONTEXT.md: Theme; RHA-118).
@app.get("/settings")
def old_settings_page():
    """The per-user Settings page is now the Account page (RHA-131); kept for old bookmarks."""
    return RedirectResponse(url="/account", status_code=301)


def _account_response(request: Request, notice: str | None = None, error: str | None = None,
                      new_assistant_key: str | None = None):
    user = getattr(request.state, "user", None)
    # The keeper's own Guest Account card (CONTEXT.md: Guest Account; RHA-133); a guest itself
    # sees only its Theme.
    guest = auth_q.get_guest_account(user["id"]) if user and user["role"] != "guest" else None
    settings_row = get_settings() if guest is not None else None
    # Connect Your AI Assistant (CONTEXT.md; ADR 0069; RHA-139): the Admin and Keepers, once the
    # Admin has activated the Husbandry Assistant.
    assistant = None
    if guest is not None and is_plugin_active(ASSISTANT_PLUGIN):
        assistant = {**auth_q.get_assistant_key_info(user["id"]),
                     "vendor_labels": assistant_connect.vendor_labels(),
                     "vendors": assistant_connect.vendors(new_assistant_key) if new_assistant_key else None,
                     "new_key": new_assistant_key,
                     "desktop_skill_steps": assistant_connect.DESKTOP_SKILL_STEPS,
                     "first_question": assistant_connect.FIRST_QUESTION,
                     # Install on this computer (ADR 0070): what's there now, and whose it is.
                     "install": assistant_install.status(auth_q.assistant_key_owners(),
                                                         auth_q.get_assistant_key_hash(user["id"]),
                                                         auth_q.get_assistant_key_info(user["id"])["used_by_app"]),
                     "remote": not _is_local_request(request)}
    alerts_user = auth_q.get_user_by_id(user["id"]) if guest is not None else None
    phone = None
    if alerts_user is not None and alerts_user["ntfy_topic"]:
        link = phone_alerts.subscribe_link(settings_row["ntfy_server_url"], alerts_user["ntfy_topic"])
        phone = {"link": link, "qr": Markup(phone_alerts.qr_svg(link)) if link else None,
                 "guessable": phone_alerts.is_guessable(alerts_user["ntfy_topic"]),
                 "warning": phone_alerts.GUESSABLE_WARNING}
    # Status Reports (CONTEXT.md: Status Report; ADR 0066; RHA-135): the Admin and Keepers.
    reports = None
    if guest is not None:
        report_settings = status_report.get_settings(user["id"])
        slots = report_settings["times"] + [{"time_of_day": "", "format": "brief"}] * (
            status_report.MAX_REPORT_TIMES - len(report_settings["times"]))
        reports = {"settings": report_settings, "slots": slots,
                   "mail_ready": status_report.mail_settings()["configured"]}
    return templates.TemplateResponse(request, "account.html", {
        "guest": guest,
        "reports": reports,
        # Alerts card (RHA-134): the viewer's own topic, shown to the Admin and Keepers only.
        "alerts_user": alerts_user,
        # Phone alerts (RHA-136): the QR code for the account's topic, and a guessable-topic warning.
        "phone": phone,
        "ntfy_server_url": settings_row["ntfy_server_url"] if settings_row else None,
        "assistant": assistant,
        "themes": THEMES,
        "default_swatch": DEFAULT_SWATCH,
        "current_theme": theme_for_request(request),
        "notice": notice,
        "error": error,
    })


@app.get("/account")
def account_page(request: Request, notice: str | None = None, error: str | None = None):
    return _account_response(request, notice, error)


@app.post("/account/reports")
async def account_save_reports(request: Request):
    user = request.state.user
    form = await request.form()
    times = [(form.get(f"time_{n}", ""), form.get(f"format_{n}", "brief"))
             for n in range(1, status_report.MAX_REPORT_TIMES + 1)]
    try:
        status_report.save_settings(user["id"], form.get("recipients", ""), times,
                                    paused=form.get("paused") == "true",
                                    all_enclosures=form.get("all_enclosures") == "true")
    except ValueError as exc:
        return RedirectResponse(url=f"/account?error={quote(str(exc))}#reports", status_code=303)
    return RedirectResponse(url=f"/account?notice={quote('Status Reports saved.')}#reports", status_code=303)


@app.post("/account/reports/send-now")
def account_send_report_now(request: Request, format: str = Form("brief")):
    try:
        status_report.send_now(request.state.user["id"], format)
    except (ValueError, mailer.MailError) as exc:
        return RedirectResponse(url=f"/account?error={quote(str(exc))}#reports", status_code=303)
    return RedirectResponse(url=f"/account?notice={quote('Report sent. Check your inbox (and its spam folder).')}#reports",
                            status_code=303)


ASSISTANT_PLUGIN = "husbandry_assistant"


def _assistant_available(request: Request) -> None:
    """A guest can't reach these at all (web/auth.py's allow-list); this covers the Plugin being off."""
    if not is_plugin_active(ASSISTANT_PLUGIN):
        raise HTTPException(status_code=404, detail="The Husbandry Assistant isn't activated.")


def _is_local_request(request: Request) -> bool:
    host = request.client.host if request.client else ""
    return host in ("127.0.0.1", "::1", "localhost", "testclient")


def _refresh_note(updated: list[str], failed: list[str]) -> str:
    note = f" Also gave the new key to {', '.join(updated)} here." if updated else ""
    if failed:
        note += f" Couldn't update {', '.join(failed)}: install it again below."
    return note


@app.post("/account/assistant-key")
def account_generate_assistant_key(request: Request):
    """A new Assistant Key, shown once on the page this returns (not a redirect, so it never lands
    in the address bar or history), inside each AI Assistant's ready-to-paste setup. Replaces any
    old key, which stops working at once (ADR 0069), except in connections on this computer that
    Install put there: those get the new key (ADR 0070)."""
    _assistant_available(request)
    user = request.state.user
    old_holders = assistant_install.holding(auth_q.get_assistant_key_hash(user["id"]))
    try:
        key = auth_q.generate_assistant_key(user["id"])
    except ValueError as exc:
        return RedirectResponse(url=f"/account?error={quote(str(exc))}#assistant", status_code=303)
    auth_q.log_audit("assistant_key_generated", actor_user_id=user["id"])
    note = _refresh_note(*assistant_install.refresh(old_holders, key))
    response = _account_response(request, notice="New Assistant Key made. Copy your setup now: the key "
                                                 "isn't shown again." + note, new_assistant_key=key)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.post("/account/assistant-key/remove")
def account_remove_assistant_key(request: Request, also_uninstall: bool = Form(False)):
    user = request.state.user
    removed = []
    if also_uninstall:
        try:
            removed = assistant_install.remove_for(auth_q.get_assistant_key_hash(user["id"]))
        except (assistant_install.InstallError, OSError):
            removed = []
    auth_q.remove_assistant_key(user["id"])
    auth_q.log_audit("assistant_key_removed", actor_user_id=user["id"])
    notice = "Assistant Key removed. Your AI Assistant can no longer reach Husbandry Tracker."
    if removed:
        notice += f" Also removed it from {', '.join(removed)} on this computer."
    return RedirectResponse(url=f"/account?notice={quote(notice)}#assistant", status_code=303)


@app.post("/account/assistant/install")
def account_install_assistant(request: Request, target: str = Form("")):
    """Install on this computer (ADR 0070): a fresh key, written straight into the chosen AI
    Assistant (and, for Claude Code, the skill too), never shown. Connections here that held the
    old key get the new one. If the install fails, the old key is put back."""
    _assistant_available(request)
    user = request.state.user
    if target not in assistant_install.TARGETS:
        return RedirectResponse(url=f"/account?error={quote('Unknown AI Assistant.')}#assistant", status_code=303)
    old_hash = auth_q.get_assistant_key_hash(user["id"])
    old_info = auth_q.get_assistant_key_info(user["id"])
    old_holders = [t for t in assistant_install.holding(old_hash) if t != target]
    try:
        key = auth_q.generate_assistant_key(user["id"])
    except ValueError as exc:
        return RedirectResponse(url=f"/account?error={quote(str(exc))}#assistant", status_code=303)
    label = assistant_install.LABELS[target]
    try:
        assistant_install.install(target, key)
    except (assistant_install.InstallError, OSError) as exc:
        auth_q.restore_assistant_key(user["id"], old_hash, old_info)
        return RedirectResponse(url="/account?error=" + quote(f"Couldn't install for {label}: {exc}") + "#assistant",
                                status_code=303)
    auth_q.log_audit("assistant_installed", actor_user_id=user["id"], detail=label)
    note = _refresh_note(*assistant_install.refresh(old_holders, key))
    restart = "Start a new Claude Code session" if target == assistant_install.CLAUDE_CODE else \
        "Restart Claude Desktop to finish (see its row below)"
    return RedirectResponse(url="/account?notice=" + quote(f"Installed for {label}. {restart}, then ask: {assistant_connect.FIRST_QUESTION}" + note) + "#assistant",
                            status_code=303)


@app.post("/account/assistant/restart-desktop")
def account_restart_claude_desktop(request: Request):
    """Close and reopen Claude Desktop so it picks up this account's connection (ADR 0070). Only from
    the computer it's on: nobody should have their Claude closed from another room."""
    _assistant_available(request)
    user = request.state.user
    problem = None
    if not _is_local_request(request):
        problem = "Claude Desktop can only be restarted from the computer running Husbandry Tracker."
    elif assistant_install.CLAUDE_DESKTOP not in assistant_install.holding(auth_q.get_assistant_key_hash(user["id"])):
        problem = "Claude Desktop isn't connected with your key. Install it first."
    else:
        try:
            assistant_install.restart_claude_desktop()
        except (assistant_install.InstallError, OSError) as exc:
            problem = f"{exc} You can also restart it by hand: see the steps in its row below."
    if problem:
        return RedirectResponse(url=f"/account?error={quote(problem)}#assistant", status_code=303)
    notice = f"Claude Desktop restarted. Open a new chat in it and ask: {assistant_connect.FIRST_QUESTION}"
    return RedirectResponse(url=f"/account?notice={quote(notice)}#assistant", status_code=303)


@app.post("/account/assistant/dismiss-intro")
def account_dismiss_assistant_intro(request: Request):
    """The keeper closed the Dashboard's "you can now connect Claude" message."""
    auth_q.dismiss_assistant_intro(request.state.user["id"])
    return RedirectResponse(url="/", status_code=303)


@app.post("/account/assistant/uninstall")
def account_uninstall_assistant(request: Request):
    """Take this account's connections (and Claude Code's skill) off this computer; the key stays."""
    user = request.state.user
    try:
        removed = assistant_install.remove_for(auth_q.get_assistant_key_hash(user["id"]))
    except (assistant_install.InstallError, OSError) as exc:
        return RedirectResponse(url=f"/account?error={quote(str(exc))}#assistant", status_code=303)
    message = f"Removed from {', '.join(removed)} on this computer." if removed else "Nothing of yours was installed here."
    return RedirectResponse(url=f"/account?notice={quote(message)}#assistant", status_code=303)


@app.get("/account/assistant/skill.zip")
def account_assistant_skill_bundle(request: Request):
    _assistant_available(request)
    return Response(content=assistant_connect.skill_bundle(), media_type="application/zip",
                    headers={"Content-Disposition": 'attachment; filename="husbandry-assistant.zip"'})


@app.post("/account/theme")
def account_set_theme(request: Request, theme: str = Form("")):
    user = getattr(request.state, "user", None)
    if user is None:
        return RedirectResponse(url="/login", status_code=303)
    try:
        auth_q.set_user_theme(user["id"], theme)
    except ValueError as exc:
        return RedirectResponse(url=f"/account?error={quote(str(exc))}", status_code=303)
    label = THEMES[theme]["label"] if theme else "Default"
    return RedirectResponse(url=f"/account?notice={quote(f'Theme set to {label}.')}", status_code=303)


@app.post("/account/alerts")
def account_set_alerts(request: Request, ntfy_topic: str = Form(""), receive_all_alerts: bool = Form(False),
                       urgent_breaks_dnd: bool = Form(False)):
    """The account's own Alert topic, the Admin's "receive every Alert" switch (see CONTEXT.md:
    Alert; RHA-134) and "Let urgent Alerts break through Do Not Disturb" (RHA-136). A guest can't
    reach this (web/auth.py's allow-list)."""
    user = request.state.user
    try:
        auth_q.set_alert_settings(user["id"], ntfy_topic, receive_all_alerts, urgent_breaks_dnd)
    except ValueError as exc:
        return RedirectResponse(url=f"/account?error={quote(str(exc))}#alerts", status_code=303)
    return RedirectResponse(url=f"/account?notice={quote('Alerts saved.')}#alerts", status_code=303)


@app.post("/account/alerts/phone")
def account_set_up_phone_alerts(request: Request):
    """Set up phone alerts (RHA-136): a new long random topic, shown back as a QR code to scan in
    the ntfy app. Replaces any typed topic, so phones on the old one stop getting Alerts."""
    user = auth_q.get_user_by_id(request.state.user["id"])
    auth_q.set_alert_settings(user["id"], phone_alerts.new_topic(), bool(user["receive_all_alerts"]),
                              bool(user["urgent_breaks_dnd"]))
    return RedirectResponse(url=f"/account?notice={quote('New alert topic made: scan the code below on your phone.')}#alerts",
                            status_code=303)


@app.post("/account/alerts/test")
def account_send_test_alert(request: Request):
    user = auth_q.get_user_by_id(request.state.user["id"])
    try:
        alerts.send_test_alert(user["ntfy_topic"])
    except ValueError as exc:
        return RedirectResponse(url=f"/account?error={quote(str(exc))}#alerts", status_code=303)
    return RedirectResponse(url=f"/account?notice={quote('Test alert sent at urgent priority. It should arrive within a few seconds.')}#alerts",
                            status_code=303)


@app.post("/account/guest")
def account_set_guest(request: Request, is_active: bool = Form(False), guest_mode: str = Form("read_only"),
                      new_password: str = Form(""), confirm_password: str = Form("")):
    """The keeper's own Guest Account: on or off, Read-only or Editable, and its password (see
    CONTEXT.md: Guest Account; RHA-133). A guest can't reach this (web/auth.py's allow-list)."""
    user = request.state.user
    if new_password != confirm_password:
        return RedirectResponse(url=f"/account?error={quote('Passwords do not match.')}#guest", status_code=303)
    try:
        auth_q.set_guest_account(user["id"], is_active, guest_mode, new_password)
    except ValueError as exc:
        return RedirectResponse(url=f"/account?error={quote(str(exc))}#guest", status_code=303)
    auth_q.log_audit("guest_account_changed", actor_user_id=user["id"],
                     detail=f"{'on' if is_active else 'off'}, {guest_mode}{', new password' if new_password else ''}")
    return RedirectResponse(url=f"/account?notice={quote('Guest Account saved.')}#guest", status_code=303)


async def _refresh_smart_sensors(column: str, entity_id: int) -> str | None:
    """Runs a live BLE Refresh for every Smart Sensor owned by the given Enclosure or Room — never
    anything it merely borrows (a Fallback Sensor) or a sibling entity's own Sensors (see
    CONTEXT.md: Refresh). A Sensor whose Plugin is deactivated (see CONTEXT.md: Active Plugin) is
    skipped rather than scanned for — the rest still get a live read. Returns a friendly message
    naming whatever didn't report in time and/or got skipped, else None."""
    with get_connection() as conn:
        rows = conn.execute(
            f"SELECT id, label, external_id, plugin FROM sensor WHERE {column} = ? AND tracking_mode = 'smart' "
            f"AND plugin = 'govee_ble'",
            (entity_id,),
        ).fetchall()
    if not rows:
        return None

    active_rows = [row for row in rows if is_plugin_active(row["plugin"])]
    skipped_labels = [row["label"] for row in rows if not is_plugin_active(row["plugin"])]

    sensors_by_mac = {row["external_id"].upper(): (row["id"], row["label"]) for row in active_rows}
    sensor_ids_by_mac = {mac: sensor_id for mac, (sensor_id, _label) in sensors_by_mac.items()}

    messages = []
    if sensor_ids_by_mac:
        timeout = get_settings()["ble_refresh_timeout_seconds"]
        results = await refresh_sensors(sensor_ids_by_mac, timeout)
        missing = [label for mac, (_id, label) in sensors_by_mac.items() if mac not in results]
        if missing:
            messages.append(f"No fresh reading within {timeout}s from: {', '.join(missing)}.")
    if skipped_labels:
        messages.append(f"Skipped (Plugin deactivated): {', '.join(skipped_labels)}.")
    return " ".join(messages) if messages else None


@app.post("/enclosures/{enclosure_id}/refresh")
async def refresh_enclosure(enclosure_id: int):
    error = await _refresh_smart_sensors("enclosure_id", enclosure_id)
    if error:
        return RedirectResponse(url=f"/?error={quote(error)}", status_code=303)
    return RedirectResponse(url="/", status_code=303)


@app.post("/enclosures/{enclosure_id}/assign-room")
def assign_room(enclosure_id: int, room_id: str = Form(default="")):
    """Dashboard drag-and-drop target (see CONTEXT.md: Room; web/static/app.js's onRoomDrop) —
    room_id "" (dropped on Ungrouped) means None."""
    assign_enclosure_room(enclosure_id, int(room_id) if room_id else None)
    return RedirectResponse(url="/", status_code=303)


@app.post("/rooms/reorder")
def reorder_rooms_route(room_ids: str = Form(...)):
    """Dashboard drag-and-drop target (see CONTEXT.md: Room; web/static/app.js's onRoomDrop) —
    room_ids is every Room's id, comma-separated, in its new top-to-bottom display order."""
    reorder_rooms([int(rid) for rid in room_ids.split(",") if rid])
    return RedirectResponse(url="/", status_code=303)


@app.post("/rooms/{room_id}/refresh")
async def refresh_room(room_id: int):
    error = await _refresh_smart_sensors("room_id", room_id)
    if error:
        return RedirectResponse(url=f"/?error={quote(error)}", status_code=303)
    return RedirectResponse(url="/", status_code=303)


@app.post("/sensors/{sensor_id}/readings")
def create_reading(
    sensor_id: int,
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
    # One Form field per schemas.enclosure_types.TARGET_RANGE_METRICS entry (see
    # dashboard.html's reading_log_form() macro, which only ever renders the ones this particular
    # Sensor tracks) — keyed here by sensor_reading column name; temperature is the one metric
    # needing a unit conversion (Fahrenheit entry -> Celsius storage), every other value is already
    # in its storage unit.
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
        return RedirectResponse(url=f"/?error={quote(str(exc))}", status_code=303)
    return RedirectResponse(url="/", status_code=303)
