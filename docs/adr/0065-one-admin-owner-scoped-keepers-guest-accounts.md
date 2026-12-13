# One Admin, owner-scoped Keepers, per-keeper Guest Accounts, shared Admin-owned Rooms

**Status**: accepted (RHA-99). Updates ADR 0058's Roles: the "User" Role becomes Keeper, and a
third Role, Guest, is added.

The install serves a collective: two or three roommates or partners who each keep their own animals
under one Husbandry Tracker, and each is responsible for their own logging. Some of them also hand a
pet-sitter or family helper a login. So there are three Roles:

- **Admin**: exactly one per install, the first account created. Sees and edits everything,
  including logging Care, commanding Plugs and deleting records on another keeper's Enclosures. Each
  such change shows who made it. Only the Admin creates Keeper accounts, changes an Owner, adds or
  removes Rooms, manages Plugins (settings, credentials, Scan), edits the Knowledge Base, cleans up
  the Gene Catalog, and changes app-wide settings. The Admin can hand the Role to a Keeper in one
  confirmed step and becomes a Keeper themselves.
- **Keeper**: sees and edits only what they own. Every Enclosure has one Owner, and its Animals,
  Sensors, Plugs, Plug Groups, Care Events and Notes belong to the same Owner. A Keeper can't see,
  log against or change another keeper's records. They register devices only through Plugins the
  Admin has activated.
- **Guest**: every Admin or Keeper account has exactly one Guest Account, off by default, which its
  owner turns on or off and sets to Read-only or Editable. A guest sees only its keeper's records.
  Editable lets it log Care Events, Quick Log entries, Notes and Manual Sensor readings, and correct
  or delete only its own entries. A guest never commands a Plug or edits the system.

**Rooms are the one shared thing.** A Room, with its Sensors, Light Schedule and Plugs, belongs to the
Admin. A Keeper sees, read-only, each Room that holds one of their Enclosures (showing only their own
Enclosures in it), and can move their own Enclosures into or out of any Room. A Plug or Plug Group
can only span Enclosures with the same Owner. A device two keepers genuinely share goes on a Room.

**Alerts follow ownership.** An Enclosure's Alerts go to its Owner's own ntfy topic. A Room's Alerts go
to the Admin and to every keeper with an Enclosure in it. The Admin can opt in to every Alert. The
ntfy server and Alert Debounce stay app-wide.

A keeper who leaves is disabled, never deleted, and only after the Admin has moved their Enclosures
to another Owner, so no animal is left without someone responsible for it.

The UI shows each Role only what it can use rather than showing links that answer 403. App Admin
holds only Admin-only things. Add New Pet and Backfill move to the Enclosures page.

**Considered Options**

- *Shared household* (every keeper a full Admin over one collection): rejected. The collective
  needs separate responsibilities, so one keeper must not be able to log against or change another's
  animals.
- *Fully separate collections, including separate Rooms*: rejected. Keepers in a collective share
  physical rooms, room heaters and room sensors (a tub's Fallback Sensor is often the Room's).
  Splitting a Room per keeper would duplicate one physical space.
- *Several Admins*: rejected. "The Admin sees all" is one person's responsibility, and several Admins
  would need rules for who gets every Alert and who may change Owners. A handover replaces it.
- *Plug commands for Editable guests*: rejected. A guest switching the wrong Plug can harm an
  animal, and the keeper or Admin can do it remotely.
- *Keepers can run a Plugin Scan*: rejected. A Scan returns device keys, including those of devices
  other keepers haven't registered yet.

**Consequences**

Delivered in four phases, each its own ticket: (1) RHA-131, menu and App Admin cleanup with the
Keeper rename, (2) RHA-132, ownership: an Owner on every Enclosure, filtering on every page and
query, the read-only shared Room view, owner changes, the Admin handover, and moving Enclosures
before a keeper is disabled, (3) RHA-133, Guest Accounts, and (4) RHA-134, per-keeper Alerts. Until phase 2 ships, a Keeper still sees every
Enclosure, as ADR 0058's User does. Ownership has to be checked on every route, not by URL prefix
alone: ADR 0058's prefix gate left device edit and delete pages reachable by non-Admins.
