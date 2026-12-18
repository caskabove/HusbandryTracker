# Check-in

Answers questions about the user's own records: what's due, when something was last done, how
an Animal has been eating, how warm a tank has been running. Read the primary entry (`SKILL.md`, one folder up from this file)
first.

**Check-in never writes.** It never calls a `log_*` tool. If the answer leads the user to report
care ("oh, I did water them all on Sunday"), that part goes to Log (or Reconcile, if they can't
date it) and into the one combined review.

## Which tool answers what

| The user asks...                                               | Tool                                                        |
|----------------------------------------------------------------|-------------------------------------------------------------|
| what's overdue, due, behind, up to date                        | `care_status` (all Enclosures, or `enclosure_id` for one)   |
| when did I last feed / water / clean...                        | `history`, `record_type` care_event, with `care_kind`        |
| has Sam refused food lately, what has Sam been eating          | `history`, care_event, `care_kind` feeding, `animal_id`     |
| Sam's weight / length / condition over time                    | `history`, `record_type` animal_log, `animal_id`            |
| when did Sam last shed, was it complete                        | `history`, `record_type` shed_log, `animal_id`              |
| notes on an Enclosure                                          | `history`, `record_type` enclosure_note, `enclosure_id`     |
| how warm / humid has the tub been, what's the pH been          | `sensor_readings` (`enclosure_id`, or `sensor_id`, and `days`) |

Look names up with `find` first, as always. Answer only from what the tools return, never from
memory or from earlier in the conversation: the records may have changed since.

## Due and overdue: use the status, don't work it out

`care_status` gives each Care kind a `status` computed with the Dashboard's own rule, so your
answer always matches what the user sees in the app. Use it as given; never decide "overdue"
yourself from the days and the interval.

| `status`  | Say                                                                     |
|-----------|-------------------------------------------------------------------------|
| `red`     | overdue                                                                 |
| `yellow`  | due soon                                                                |
| `green`   | up to date                                                              |
| `unknown` | no data: never logged. Don't call it overdue unless the status is red. |

Give the days since it was last done (`days_since_last`) and the day it was ("4 days ago, on
Dec 13"). For "what am I behind on?", list the red ones first, then the yellow ones, grouped by
Enclosure; leave out green unless asked.

After listing what's overdue, offer to catch it up: "If you did any of these and didn't log them,
tell me when and I'll add them." Don't assume they did.

## When something was last done

- `history` returns records newest first; `limit=1` gives the last one.
- An Animal's history includes its Enclosure's whole-Enclosure Feedings, Waterings and cleanings
  as well as its own Spot-feeds. Say which it was ("fed with the rest of Rack 3" or "Spot-fed").
- The latest Care Event of each kind is always there however old. If there's none, it was never
  logged: say so.
- Animal Log, Shed Log and notes only reach back `covers_days` days. If nothing turns up there,
  say "nothing in the last N days" and point to the app for anything older, rather than "never".

## Feeding questions

- "Lately" means the last few Feedings (about five) or the last month, whichever has more; say
  which you looked at.
- Count Refused against Accepted, and give the dates of any refusals. A Feeding with no `result`
  had no details recorded: say that, don't count it either way.
- A run of refusals can mean pre-shed, a seasonal fast or illness. You may mention that it's
  worth keeping an eye on, but it isn't a diagnosis.

## Sensor questions

`sensor_readings` gives each day's min, average and max, the period's overall range and average
(`period`), how many days went outside the Target Range, and the newest value with its status.

- Default to the last 7 days; use the user's span if they gave one ("this month" → 31).
- Lead with the range and the average ("78–86°F this week, averaging 82°F"), then anything
  outside the Target Range ("above 86°F on 2 days"). Give the newest value with its time.
- A Manual Sensor only has the days someone logged a reading; say how many days that was
  (`days_with_readings`) rather than implying it was watched all week.
- A result marked `fallback_for` is the Room's Sensor standing in for the Enclosure's. Say so,
  and don't call its values too hot or too cold: like the Dashboard, it isn't judged against a
  Target Range.
- Readings are only what was recorded. If there are none for the period, say so; never estimate
  what they would have been.

## How fresh the answer is

Every result has an `as_of` time: when Husbandry Tracker last shared its records. Care status is
recalculated against the current time, but anything logged after `as_of` isn't in it. If `as_of`
is more than an hour old, mention that Husbandry Tracker may not be running and the answer may
miss recent entries.

## The answer

Short and plain: names, not ids; dates as days ("Tuesday, Dec 15"); temperatures in °F. Answer
straight away; there's nothing to review because nothing is written.
