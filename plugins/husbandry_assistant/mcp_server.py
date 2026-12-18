"""The Husbandry Assistant's local MCP server — see CONTEXT.md: Husbandry Assistant; ADR 0068.

The user's own AI Assistant starts this over stdio when they talk to it. It's a thin layer: every
tool calls plugins/husbandry_assistant/core.py, which reads the Registry snapshot Ingest exports and
drops confirmed entries into the Inbox. It never opens the database, so it works while Husbandry
Tracker is stopped.

Run it from the install folder:
    .venv\\Scripts\\python.exe -m plugins.husbandry_assistant.mcp_server
or by path (the install folder is put on sys.path below):
    .venv\\Scripts\\python.exe plugins\\husbandry_assistant\\mcp_server.py
(the installed build has it as HusbandryTrackerAssistant.exe), with the account's Assistant Key in
the HUSBANDRY_TRACKER_ASSISTANT_KEY environment variable (ADR 0069). The Account page's Connect
Your AI Assistant panel gives each AI Assistant its ready-made setup.

stdout is the MCP channel: nothing in here may print to it.
"""
from __future__ import annotations

import functools
import sys
from pathlib import Path
from typing import Any, Callable, Literal

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
from mcp.types import ToolAnnotations  # noqa: E402

from app_paths import APP_ROOT  # noqa: E402
from plugins.husbandry_assistant import core  # noqa: E402

# The skill's ability files, as shipped with this install (packaging/husbandrytracker.spec).
ABILITIES_DIR = APP_ROOT / "plugins" / "husbandry_assistant" / "skill" / "abilities"

INSTRUCTIONS = """\
Husbandry Tracker is the user's reptile/animal care logbook. These tools read their records and
queue new entries, as the account whose Assistant Key you were connected with: you see and log
only what that account may (overview says who). These tools are the only way to the user's
records: never read or edit Husbandry Tracker's files, database or source code instead, even if
your working folder is the Husbandry Tracker source (that's the software, not the user's animals).
For an ability's full instructions (log, reconcile, check-in, knowledge-base), call
ability_instructions. Rules that always apply:
- Find Enclosures and Animals by name with `find`. If there's no match or several, ask; never guess.
- Never record a value the user didn't say. You may estimate WHEN something happened, never WHAT.
- Before any log_* call, show the user everything you're about to log (one combined list for the
  whole request) and get their go-ahead. Only then call with confirmed=true.
- If a log call says it looks already logged, show the user the existing entry and ask. Use
  allow_duplicate=true only if they say it's a separate one.
- Watering and cleaning are for the whole Enclosure, even when the user names an Animal.
- Times: "now", "YYYY-MM-DD HH:MM", "YYYY-MM-DD morning|afternoon|night", or "YYYY-MM-DD"
  (= afternoon). Local time. Never the future.
- Several of one kind on one day with no times ("fed the fish 3 times today"): 1 -> afternoon,
  2 -> morning + night, 3 -> morning, afternoon + night. More than 3: ask for the times.
- Care the user can't pin to a day ("4 water changes", "sometime last week"): get the days from
  spread_dates, never work them out yourself. Show every estimate marked as estimated, as a
  numbered list the user can change ("move 3 to Tuesday", "drop 2"), before logging anything.
- Questions about their records ("what's overdue?", "when did I last feed Sam?", "how warm has
  the tub been?") are answered from care_status, history and sensor_readings, never from memory,
  and never write anything. Overdue means the tool's status says red; don't work it out yourself.
- Care questions: Knowledge Base first (knowledge_base_lookup), and say the numbers come from it.
  Anything it doesn't cover may come from your own knowledge, labelled as such. Where the two
  disagree, the Knowledge Base value is the answer and you point out the difference.
- If a tool says the Assistant Key is missing or not recognised, tell the user exactly that and to
  check Connect Your AI Assistant on Husbandry Tracker's Account page; don't retry around it.
- Knowledge Base changes are the Admin's only (the tools refuse anyone else's key). Use only the fields it has and only values the
  source states; never split one range into several. Show knowledge_base_change's field-by-field
  list and apply only what the Admin accepts. Husbandry Tracker never fetches a web page: you read
  it, or ask the user to paste the text.
- Temperatures are °F.
- Entries apply when Husbandry Tracker next runs its Ingest; say so instead of claiming they're
  already on the Dashboard.
"""

server = MCPServer(name="Husbandry Tracker", instructions=INSTRUCTIONS, version="0.7.0")

_READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)


def _tool(annotations: ToolAnnotations) -> Callable:
    """Registers a tool, turning core.AssistantError into a ToolError so the AI Assistant gets the
    message as a deliberate answer to relay, not a crash."""
    def decorate(fn: Callable) -> Callable:
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return fn(*args, **kwargs)
            except core.AssistantError as exc:
                raise ToolError(str(exc)) from None
        return server.tool(annotations=annotations)(wrapper)
    return decorate


CareKind = Literal["feeding", "watering", "spot_clean", "deep_clean"]
RecordType = Literal["care_event", "animal_log", "shed_log", "enclosure_note", "manual_reading"]
KbCategory = Literal["snake", "lizard", "insect", "saltwater_fish", "freshwater_fish", "saltwater_invert",
                     "freshwater_invert"]


@_tool(_READ)
def find(name: str) -> dict:
    """Look up Rooms, Enclosures, Animals and Manual Sensors by name (case-insensitive). Returns ids
    to use with the other tools."""
    return core.find(name)


@_tool(_READ)
def overview() -> dict:
    """The whole collection: every Enclosure with its Animals, Manual Sensors (and the metrics each
    tracks, with Target Ranges) and Care Interval status for Feeding, Watering, Spot-clean and
    Deep-clean (green/yellow/red/unknown, the same rule the Dashboard uses)."""
    return core.overview()


@_tool(_READ)
def care_status(enclosure_id: int | None = None) -> list[dict]:
    """What's due or overdue: days since each Care kind was last done and its status, for every
    Enclosure or just one."""
    return core.care_status(enclosure_id)


@_tool(_READ)
def history(record_type: RecordType = "care_event", enclosure_id: int | None = None,
            animal_id: int | None = None, care_kind: CareKind | None = None, since: str | None = None,
            limit: int = 50) -> dict:
    """Logged records, newest first. Narrow by Enclosure, Animal, Care kind, or a start date
    ("YYYY-MM-DD"). Covers the recent past (see covers_days) plus the latest Care Event of each
    kind however old."""
    return core.history(record_type, enclosure_id, animal_id, care_kind, since, limit)


@_tool(_READ)
def sensor_readings(enclosure_id: int | None = None, sensor_id: int | None = None, days: int = 7) -> dict:
    """How temperature, humidity and other Readings have been running: per day min/avg/max over the
    last `days` days, the period's overall range, and the newest value with its Target Range status
    (the Dashboard's rule). For an Enclosure, its own Sensors (or the Room Sensor standing in for
    them); or one Sensor; or, with neither, every Sensor. Covers Smart and Manual Sensors."""
    return core.sensor_readings(enclosure_id, sensor_id, days)


@_tool(_READ)
def spread_dates(count: int, enclosure_id: int | None = None, care_kind: CareKind | None = None,
                 animal_id: int | None = None, pinned: list[str] | None = None,
                 span_from: str | None = None, span_to: str | None = None,
                 include_today: bool = False) -> dict:
    """Estimated days for care the user can't date (Day Spread). `count` is how many UNDATED events
    to place; `pinned` holds any they did date (same `when` forms as log_*), which the estimates
    fill around. For a Care Event, give enclosure_id + care_kind (+ animal_id for one Animal's
    Feeding): estimates fall between the last one logged and today. For a fuzzy span ("last week")
    or anything that isn't a Care Event (a Reading, weight, shed, note), give span_from/span_to
    (inclusive "YYYY-MM-DD"). Never lands on today unless include_today. Writes nothing; each
    entry lists possible duplicates, and `interval_note` says if the spacing is far off the Care
    Interval."""
    return core.spread_dates(count, enclosure_id, care_kind, animal_id, pinned, span_from, span_to,
                             include_today)


@_tool(_READ)
def find_duplicates(enclosure_id: int, care_kind: CareKind, when: str | None = None,
                    animal_id: int | None = None) -> list[dict]:
    """Care Events already logged (or queued) close enough to `when` that a new one might be the
    same thing. The window scales with that kind's Care Interval. Use before proposing entries,
    especially when catching up several days."""
    return core.find_duplicates(enclosure_id, care_kind, when, animal_id)


@_tool(_READ)
def knowledge_base_lookup(query: str) -> list[dict]:
    """Care numbers from the user's own Knowledge Base for species whose common or scientific name
    contains the query, with each row's Source, and `your_setup`: the user's own Animals of that
    species with their Care Intervals and Target Ranges to compare. Quote the numbers as coming
    from their Knowledge Base."""
    return core.kb_lookup(query)


@_tool(_READ)
def knowledge_base_fields(category: KbCategory) -> dict:
    """The fields a Knowledge Base category has. A change may only set these."""
    return core.knowledge_base_fields(category)


@_tool(_READ)
def knowledge_base_change(category: KbCategory, values: dict[str, float | str], source: str,
                          profile_key: str | None = None, common_name: str | None = None) -> dict:
    """Lay out a proposed Knowledge Base change field by field (current vs. from the source) for the
    Admin to accept in whole or in part. values maps field -> the value the source states. source
    is the page's web address, or "told by Admin". profile_key for an existing row; common_name
    for a species not in the Knowledge Base yet. Writes nothing."""
    return core.knowledge_base_change(category, values, source, profile_key, common_name)


@_tool(_WRITE)
def update_knowledge_base(category: KbCategory, values: dict[str, float | str], source: str, confirmed: bool,
                          profile_key: str | None = None, common_name: str | None = None,
                          scientific_name: str | None = None) -> dict:
    """Queue the Knowledge Base change the Admin accepted: only the accepted fields. Requires
    confirmed=true after the Admin approved exactly these values. Only the Admin may change the
    Knowledge Base."""
    return core.update_knowledge_base(category, values, source, confirmed, profile_key, common_name,
                                      scientific_name)


@_tool(_WRITE)
def log_care_event(enclosure_id: int, care_kind: CareKind, confirmed: bool, when: str | None = None,
                   animal_id: int | None = None, note: str | None = None, food: str | None = None,
                   count: int | None = None,
                   prey_state: Literal["live", "frozen_thawed", "dry"] | None = None,
                   result: Literal["accepted", "refused"] | None = None,
                   allow_duplicate: bool = False) -> dict:
    """Queue a Feeding, Watering, Spot-clean or Deep-clean. animal_id makes a Feeding a Spot-feed
    for one Animal (Feeding only). Leave out Feeding details the user didn't say; Husbandry Tracker
    repeats the last Feeding's. Requires confirmed=true after the user approved it."""
    return core.log_care_event(enclosure_id, care_kind, confirmed, when, animal_id, note, food, count,
                               prey_state, result, allow_duplicate)


@_tool(_WRITE)
def log_animal_entry(animal_id: int, confirmed: bool, when: str | None = None, weight_g: float | None = None,
                     length_cm: float | None = None, count: int | None = None,
                     condition: Literal["poor", "ok", "good", "really_good"] | None = None,
                     note: str | None = None) -> dict:
    """Queue a Growth & Condition entry for one Animal: weight (g), length (cm), count, and/or
    condition. Requires confirmed=true after the user approved it."""
    return core.log_animal_entry(animal_id, confirmed, when, weight_g, length_cm, count, condition, note)


@_tool(_WRITE)
def log_shed(animal_id: int, completeness: Literal["full", "partial"], confirmed: bool, when: str | None = None,
             stuck_locations: list[str] | None = None, note: str | None = None) -> dict:
    """Queue a shed for one Animal. For a partial shed, stuck_locations takes eye_caps, tail_tip,
    toes, or the user's own words. Requires confirmed=true after the user approved it."""
    return core.log_shed(animal_id, completeness, confirmed, when, stuck_locations, note)


@_tool(_WRITE)
def log_enclosure_note(enclosure_id: int, note: str, confirmed: bool, when: str | None = None) -> dict:
    """Queue a free-text note about an Enclosure. Requires confirmed=true after the user approved it."""
    return core.log_enclosure_note(enclosure_id, note, confirmed, when)


@_tool(_WRITE)
def log_reading(sensor_id: int, values: dict[str, float], confirmed: bool, when: str | None = None) -> dict:
    """Queue a Manual Sensor Reading. values maps metric keys the Sensor tracks (see overview, e.g.
    "temperature", "humidity", "ph") to what the user measured; temperature in °F. Requires
    confirmed=true after the user approved it."""
    return core.log_reading(sensor_id, values, confirmed, when)


@_tool(_READ)
def ability_instructions(ability: Literal["log", "reconcile", "check-in", "knowledge-base"]) -> str:
    """The Husbandry Assistant skill's full instructions for one ability: log (care the user can put
    a time on), reconcile (care they can't date), check-in (questions about their records) or
    knowledge-base (care questions; Admin updates). The same text as the skill's abilities/ files,
    for when those can't be opened."""
    try:
        return (ABILITIES_DIR / f"{ability}.md").read_text(encoding="utf-8")
    except OSError:
        raise core.AssistantError(f"This install's {ability} instructions are missing; reinstall "
                                  "Husbandry Tracker.") from None


def main() -> None:
    server.run("stdio")


if __name__ == "__main__":
    main()
