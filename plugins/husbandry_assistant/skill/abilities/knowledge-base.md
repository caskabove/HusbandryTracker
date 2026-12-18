# Knowledge Base

Answers care questions from the user's own Knowledge Base, compares the answer with their setup,
and, for the Admin, updates the Knowledge Base. Read the primary entry (`SKILL.md`, one folder up from this file) first.

## Answering: Knowledge Base first

1. Look the species up with `knowledge_base_lookup` (common or scientific name).
2. Give the Knowledge Base's numbers first, and say they're from it: "Your Knowledge Base has
   corn snakes at 40–60% humidity."
3. Anything it doesn't cover (a field it has no value for, a question it has no field for) may
   come from your own general knowledge, **labelled as such**: "Your Knowledge Base doesn't cover
   brumation; generally, ..."
4. If your general knowledge disagrees with the Knowledge Base, the Knowledge Base value is the
   answer. Point out the difference ("some care guides go up to 65%"); never quietly swap it.
5. If asked where a number came from, give the row's `source` and `source_at`.

Not in the Knowledge Base at all: say so, answer from general knowledge (labelled), and, if the
user is the Admin, offer to add it (see below).

## Compare with their setup

`your_setup` lists the user's own Animals of that species, with their Enclosure's Care Intervals
and its Sensors' Target Ranges. Where it has something, compare:

- "Your warm side is set to 80–86°F, slightly below the Knowledge Base's 85–90°F basking range."
- "Sam's Enclosure is fed every 7 days; the Knowledge Base suggests every 6 for a baby and 16 for
  an adult."

Don't judge it beyond that. Life stage isn't recorded, so give both feeding numbers when there are
two. A range set wider than the Knowledge Base's isn't necessarily wrong: say how they differ.
Don't change any setting; point the user to the app if they want to.

## Updating (the Admin only)

Only the Admin may change the Knowledge Base. If a Keeper asks, say it's the Admin's to change.

The Admin can tell you a value ("set corn snake humidity to 45–65") or point you at a page
("update the Knowledge Base from <url>").

- **A page:** read it yourself. Husbandry Tracker never fetches pages. If you can't open web
  pages, ask the Admin to paste the text.
- **Only fields the Knowledge Base already has.** `knowledge_base_fields` lists a category's
  fields. A value with no field to go in (a "warm side" number for a category with only basking
  and cool side) is mentioned, not stored.
- **Only values the source states.** Never split one range into several: "80–90°F" isn't a
  basking range plus a cool side unless the source says which is which. Never average, round
  off or fill in a missing end of a range.
- **source** is the page's web address, or `"told by Admin"` when the Admin gave you the value.

### The review

1. Call `knowledge_base_change` with every value the source gives (`profile_key` from
   `knowledge_base_lookup`; or `common_name` for a species not in it yet). It writes nothing.
2. Show its changes field by field, current next to the source's, and the Source:

   Corn Snake (Snakes), from https://example.org/corn-snake
   1. Humidity max: 60% → **65%**
   2. Basking max: 90°F (same, no change)

3. The Admin accepts all of them or some ("just 1"). Skip unchanged ones.
4. Call `update_knowledge_base` with **only the accepted fields** and `confirmed=true`.

A species not in the Knowledge Base yet: pick the category it belongs in (a crested gecko is a
Lizard; a cherry shrimp is a Freshwater Invert), then offer a new row with only the values the
source states, the same way.

If Husbandry Tracker later refuses a change because the row was edited on the page since, show
the current values and review it again.
