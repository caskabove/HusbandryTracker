# Handoff: Storage Backend Pivot + Entity Schema Layer — HerpMonitor

**Date:** 2026-08-28
**Repo:** `C:\Users\TheRe\source\repos\HerpMonitor` (branch `Dev`)
**Handed off via:** Claude in IntelliJ (JetBrains)
**Scope of this handoff:** a business/architecture decision made outside the repo (in Jira +
planning chat) that changes the direction of the entity-schema work in progress. This is not a
full project handoff — read the prior schema-layer handoff first (see below).

## Read first (don't re-derive — these are the source of truth)

1. **Prior technical handoff:** `handoff-entity-schema-layer-2026-08-28.md` (same date, earlier
   session) — covers what's built (`schemas/sensor.py`, `schemas/plug.py`, `schemas/enums.py`,
   the test pattern, the CHECK-constraint boundary rule) and the entity-by-entity plan. **This
   document supersedes only the tech-stack/storage-backend parts of that handoff — everything
   else in it still stands.**
2. **Jira (project key `RHA`, "Reptile Husbandry App"):**
   - `RHA-3` — tech stack decision, now updated to reflect this pivot
   - `RHA-22` — Design storage abstraction layer (new, High priority)
   - `RHA-23` — Implement SQLite backend / default (new, blocked by RHA-22)
   - `RHA-24` — Implement Postgres/TimescaleDB backend / optional analytics (new, Low priority,
     blocked by RHA-22)
   - `RHA-25` — Schema: care_event entity (new subtask of RHA-2)
   - `RHA-14`–`RHA-21` — the 8 original entity tickets, several corrected this session (see below)
   - Read ticket descriptions directly in Jira rather than this doc; they're the durable record
     going forward, this file isn't.
3. `Reptile_App_Technical_Requirements.md` §9.14 and §9.15 — still the source of truth for
   in-repo spec details. §9.14 (generic-vs-shim migration) is now understood to be the *same
   question* as RHA-22 (storage abstraction), just narrower in original scope — don't treat them
   as two separate open items going forward.

## What changed this session (decision, not yet implemented)

**Storage backend is now pluggable, not fixed to SQLite:**
- **Default:** SQLite — zero-config, single file. Matches the "simple setup" product requirement
  and the Home Assistant/Nabu Casa self-hosting template this project's pricing model follows.
- **Optional, opt-in:** Postgres + the TimescaleDB extension — for advanced analytics (growth-rate
  charts, environmental stability trends, time-bucketed aggregates) that the product side wants
  eventually. Not built yet; low priority relative to the default path.
- Both backends will implement a common storage interface (RHA-22) so `web/admin_queries.py`'s
  `create_*`/`update_*`/`_validate_*` functions — and the entity Pydantic schemas themselves —
  don't need to know which backend is active.

**What this does NOT invalidate:**
- `schemas/sensor.py` and `schemas/plug.py` remain correct as written. Pydantic schemas are
  backend-agnostic by construction; nothing about them needs to change for this pivot.
- The CHECK-constraint validation boundary rule (model only what's a real CHECK on that table in
  `db/schema.sql`; everything else stays in `_validate_*`) still applies **but is now understood
  to be specific to the SQLite backend's implementation**, not a universal rule across all future
  backends. A Postgres/Timescale backend may enforce validation differently — that's an open
  design question for RHA-22/RHA-24, not a contradiction of existing SQLite work.
- `db/schema.sql` stays the source of truth for the SQLite backend specifically (RHA-23), not for
  the app as a whole going forward.

## Corrections made to existing entity tickets (discovered via cross-checking Jira against the
## prior technical handoff — worth a quick sanity-check against the live code)

- **RHA-19 (Plug):** ticket previously assumed a simple `enclosure_id` field. Corrected to reflect
  what's actually implemented: a many-to-many relationship via a separate `plug_enclosure` join
  table, exposed as `enclosure_ids: list[int]` (write-only) on `PlugCreate`/`PlugUpdate`. If the
  live code doesn't match this, the ticket is wrong and needs re-syncing — this was inferred from
  the prior handoff's text, not independently verified against the file.
- **RHA-15 (Enclosure):** ticket now explicitly says `enclosure_type` must import from the
  existing `schemas/enclosure_types.py` (`ENCLOSURE_TYPES` tuple) rather than defining a new
  `EnclosureType` enum in `schemas/enums.py`. Not yet built — this is a correction to the plan,
  not a report of a mistake already made in code.
- **RHA-18 (Sensor):** ticket marked as already built / review-only, matching reality.

## New / deferred entities

- **`care_event` (RHA-25):** flagged in the prior handoff as the smallest remaining entity, no
  cross-row rules, `CareEventKind` enum already exists in `schemas/enums.py`. Good next pick.
  Follow the same Base→Create→Update→Read pattern as Sensor/Plug. Check `db/schema.sql`'s
  `care_event` table CHECK constraints before finalizing fields — not yet done.
- **Camera, Hub/Gateway (RHA-20, RHA-21):** deferred. Neither appears in the technical
  requirements doc's schema-layer scope (§9.15) nor in `db/schema.sql` as of the prior handoff.
  Kept as placeholder tickets, not actively worked. Don't build these without checking back in —
  their absence from schema.sql might mean "not designed yet" or might mean "descoped," and that
  wasn't resolved this session.

## Suggested order of work

1. **RHA-22 (design storage abstraction layer)** — do this before finishing more entities if at
   all possible. It defines the interface `admin_queries.py` needs to satisfy, and touches the
   validation-boundary question that affects how every subsequent entity ticket gets implemented.
   This is the "expensive to unwind" decision — see suggested skills below.
2. **RHA-25 (care_event)** — can proceed in parallel / independently, since it's a schema-only
   addition against the existing SQLite path and doesn't depend on the abstraction layer existing
   first.
3. **RHA-23 (SQLite backend)** and **RHA-24 (Postgres/Timescale backend)** — blocked by RHA-22,
   don't start until that's designed.
4. Animal, Plant, Room, Enclosure entity tickets (RHA-14, 15, 16, 17) — same as before, still open,
   unaffected in priority by this pivot beyond the Enclosure correction above.

## Suggested skills for the next session

- **`grill-me`** — strongly recommended before writing RHA-22's interface design. This is exactly
  the kind of decision (validation-boundary semantics across two backends, what's truly
  backend-agnostic vs. what leaks SQLite-specific assumptions) that's expensive to unwind later,
  and the prior handoff already flagged this shape of decision as grill-me-worthy for the
  narrower §9.14 version of the same question.
- **`code-review`** — once `care_event` and the storage abstraction layer both land, to catch any
  drift between how different entities/backends express the same kind of rule, per the prior
  handoff's own recommendation.

## Redactions

No credentials, API keys, or personally identifiable information were part of this session —
nothing redacted.
