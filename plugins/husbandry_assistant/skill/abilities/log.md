# Log

Records care the user can put a time on. Read the primary entry (`SKILL.md`, one folder up from this file) first: its rules
and its one combined review apply here too.

## What Log records

| The user says...                                    | Tool                 | Notes                                                   |
|-----------------------------------------------------|----------------------|---------------------------------------------------------|
| fed, watered, spot-cleaned, deep-cleaned            | `log_care_event`     | `care_kind`: feeding, watering, spot_clean, deep_clean  |
| a weight, length, count or condition for an Animal  | `log_animal_entry`   | weight in g, length in cm                               |
| an Animal shed                                      | `log_shed`           | `completeness`: full or partial                         |
| a note about an Enclosure ("rearranged the hides")  | `log_enclosure_note` | anything worth remembering that isn't a Care Event      |
| a measurement they took (temp, humidity, pH...)     | `log_reading`        | only metrics that Sensor tracks (see `overview`)        |

Anything else (creating or renaming Enclosures or Animals, devices, Plugs): say it can't be done
from here and point the user to the app.

## Finding the Enclosure or Animal

- Use `find` with the name the user used. One match: use it. No match or several: ask, listing
  what you found. Never guess between them.
- An Animal's Watering or cleaning is logged on its Enclosure. A Feeding for one named Animal in a
  shared Enclosure is a Spot-feed (`animal_id` set); a Feeding for "the tank" or "everyone" is the
  whole Enclosure.

## When it happened

Work out a `when` for every entry. Use today's date for "today"/"this morning" and count back for
"yesterday" or "Tuesday". Never a future time.

- Happening now, or just done: leave `when` out.
- The user said a time ("at 7"): `"YYYY-MM-DD HH:MM"`.
- The user said a part of the day: `"YYYY-MM-DD morning"`, `afternoon` or `night`.
- The user said only a day ("yesterday", "on Tuesday"): a bare `"YYYY-MM-DD"`, which lands at
  Afternoon, the same as entering it in View Data.
- The user can't say even roughly when ("at some point", "a few times this week" with no days):
  that's Reconcile (`reconcile.md`, next to this file), not Log. Don't invent a day.

### Slot Spread

Several of the same kind of care on one day, with no times ("fed the fish 3 times today"):

| How many | Where they go                 |
|----------|-------------------------------|
| 1        | Afternoon                     |
| 2        | Morning and Night             |
| 3        | Morning, Afternoon and Night  |
| more     | ask the user for the times; never put two in one slot |

If a slot would still be in the future (it's early in the day), ask the user for the times
instead. Never drop one or double up.

## What to record: only what was said

- **Feeding:** pass `food`, `count`, `prey_state` (live, frozen_thawed, dry) and `result`
  (accepted, refused) only if the user said them. Leave them out otherwise: Husbandry Tracker
  repeats the last Feeding's details, as the app's quick-log does. Say "same as last time" in
  the review.
- **Refused:** "Sam wouldn't eat" is a Feeding with `result: refused`.
- **Units:** convert what the user said into the tool's units (oz to g, inches to cm) and show
  both in the review, so they can check the conversion.
- **Readings:** one call per Sensor, with only the metrics they measured. "Temps have been around
  80 all week" is not a Reading: readings are never estimated. Point them to the app's Backfill
  Wizard instead.
- **Sheds:** a partial shed's `stuck_locations` takes eye_caps, tail_tip, toes, or the user's own
  words. Don't assume full or partial: ask if they didn't say.
- **Notes:** keep the user's own wording.

## Duplicate Check

Before you show the review, call `find_duplicates` for every Care Event in it (same Enclosure,
same kind, same `when`, plus `animal_id` for a Spot-feed). The window scales with that kind's Care
Interval, so a daily fish feeding and a weekly snake feeding are each judged on their own cadence.

- Nothing found: list the entry normally.
- Something found: list the entry with the existing one beside it ("already logged: Feeding,
  Dec 16 afternoon") and ask whether it's the same one or a separate one. Same: drop it.
  Separate: keep it, and pass `allow_duplicate=true` when you write it.
- `log_care_event` checks again as it writes. If it still says "looks already logged", treat it
  the same way: show it and ask.

## The review

One numbered list for the whole message, for example:

1. Feeding: Sam (Spot-feed in Rack 3), today afternoon, food same as last time
2. Watering: Rack 3 (whole Enclosure), today afternoon
3. Shed: Sam, full, yesterday

Then write each entry after the user's go-ahead, and finish with what was queued.
