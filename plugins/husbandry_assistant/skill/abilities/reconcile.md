# Reconcile

Catches up care the user can't pin to a day: a count ("I've done 4 water changes"), a fuzzy span
("I fed Sam sometime last week"), or "I can't remember if I logged it". It's for the keeper who
checks in about once a week. Read the primary entry (`SKILL.md`, one folder up from this file) first: its rules and its one
combined review apply here too.

Reconcile is the only ability that estimates times, so every estimate is shown, marked as
estimated, and can be changed before anything is written.

## Estimate when, never what

Reconcile may estimate **when**. Everything it records, **what** was done and any value, must
be something the user said.

- "I checked the pH twice this week, both 7.8": fine. Two Readings of 7.8, days estimated.
- "Temps have been around 80 all week": not a Reading. Readings are never estimated or averaged.
  Point the user to the app's **Backfill Wizard** instead.
- "Fed him a couple of times": ask how many. Don't pick a number.

## Get the days from `spread_dates`

Never work the days out yourself. Call `spread_dates` and use what it returns.

| The user says...                                       | Call                                                                     |
|--------------------------------------------------------|--------------------------------------------------------------------------|
| "I've done 4 water changes"                            | `count=4`, `enclosure_id`, `care_kind="watering"`                        |
| "4 water changes, one of them Tuesday"                 | `count=3`, `pinned=["<Tuesday's date>"]`, plus the Enclosure and kind    |
| "fed Sam sometime last week"                           | `count=1`, `span_from`/`span_to` = last Monday to Sunday, `animal_id`    |
| "checked pH twice this week, both 7.8"                 | `count=2`, `span_from` = Monday, `span_to` = today, `include_today=true` only if they mean today could be one |
| a weight, shed or note with a fuzzy time               | `count=1` with the span; there's no Care Interval to go by               |

- `count` is the number of **undated** events. Dates the user did give go in `pinned` (any
  `when` form: a day, a day plus morning/afternoon/night, or a time); the estimates fill the
  gaps around them.
- For a Care Event, the estimates fall between the last one of that kind logged and today,
  evenly spaced, so none lands on today. If none is logged yet, they're spaced back from today at
  the Care Interval, and the result's `basis` says so: tell the user.
- A Feeding for one Animal in a shared Enclosure: pass `animal_id`.
- Several kinds in one message ("4 water changes and 2 spot cleans"): one call per kind.
- If the tool says there's no day left, or more than 3 would land on one day, ask the user which
  days they were instead.

## Already logged?

Each entry `spread_dates` returns lists any `possible_duplicates` already in Husbandry Tracker,
including ones entered in the app or still waiting to apply. Show them beside the estimate and
ask: same one (drop it) or a separate one (keep it, and pass `allow_duplicate=true` when you
write it).

"I can't remember if I logged it": look first with `history` (or `find_duplicates` for a rough
day). If it's there, say when, and log nothing. If it isn't, ask whether they'd like to add it,
and when.

## Spacing far off the Care Interval

If the result has an `interval_note`, mention it gently, once: "That's about every 10 days,
against Sam's weekly feeding. Does 2 sound right?" Never refuse, and never change the count or
days yourself because of it.

## The review

Put every estimate in the one combined review, marked as estimated, numbered so the user can
change it by replying:

1. Watering: Rack 3, Dec 9 afternoon *(estimated)*
2. Watering: Rack 3, Dec 11 afternoon *(estimated)*
3. Watering: Rack 3, Dec 13 afternoon *(estimated)*
4. Watering: Rack 3, Dec 15 afternoon *(estimated)* (already logged: Watering, Dec 15 morning, same one?)

"Spread evenly since the last watering you logged (Dec 7). Change any of them ("move 3 to
Tuesday", "drop 2"), or say go ahead."

- "Move 3 to Tuesday": that entry is now dated by the user. Run the Duplicate Check for its new
  day (`find_duplicates`) and show the corrected list again.
- "Drop 2": remove it, renumber, and show the list again.
- Write nothing until the user says go ahead; then one `log_*` call per entry, with each
  entry's `when` exactly as shown.
