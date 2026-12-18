# Assistant Keys: stored hashed, checked by the MCP server and again by Ingest

**Status**: accepted (RHA-139). Builds on ADR 0065 (Roles, Owner scoping) and ADR 0068 (the
Husbandry Assistant's local MCP server).

Each Admin or Keeper can generate one Assistant Key on their Account page and give it to their AI
Assistant, so the Husbandry Assistant acts as that account and only that account. Guest Accounts
never get one. The MCP server never opens the database (ADR 0068), so the key has to reach it
through the same file contracts as everything else.

- **The key** is `ht_` plus 32 random bytes (URL-safe). Only its SHA-256 hash is stored, in
  `user.assistant_key_hash`; the key itself is shown once, when it's generated, inside the
  ready-to-paste connection setup. It's a random secret, not a password, so an unsalted fast hash
  is enough: there's nothing to guess. Backups and exports only ever hold the hash.
- **The AI Assistant passes it** to the MCP server in an environment variable,
  `HUSBANDRY_TRACKER_ASSISTANT_KEY`, set in its MCP connection settings.
- **The MCP server checks it** against the hashes Ingest exports in the Husbandry Assistant's
  Registry file, which lists only active Admin and Keeper accounts. No key, or one that isn't
  listed, and every tool refuses. A matching key scopes the snapshot to that account by ADR 0065's
  rules: the Admin sees everything; a Keeper sees their own Enclosures, with their Animals,
  Sensors and history, plus read-only the Rooms holding one of them and those Rooms' Sensors. The
  Knowledge Base is shared, but only the Admin's key may change it.
- **Ingest checks it again.** Every event the MCP server writes carries the key's hash. Ingest
  applies it only if that hash still belongs to an active Admin or Keeper who may change that
  record. Otherwise it quarantines the event, so a regenerated (revoked) key or a disabled account
  stops working even for events already in the Inbox. While applying it, Ingest acts as that
  account, so the entry's `logged_by_user_id` is theirs and `logged_via` is `assistant`, which the
  app shows as "by Sam via AI Assistant".
- **"Last used"** is written by Ingest, never the MCP server: each applied event updates it, and
  the server also drops a small `assistant_seen` event at most every 10 minutes while it's in use,
  so reading alone still shows the connection works.

**Considered Options**:
- **The key in each Inbox event in the clear**: rejected because quarantined events stay on disk.
  The hash proves nothing more to someone who can already write the Inbox, who could equally
  write the database.
- **The MCP server reading the user table**: rejected; it would break ADR 0068's single-writer,
  no-database contract and stop working while Husbandry Tracker is stopped.
- **Keeping the snapshot per account** (one Registry file per key): rejected for now. Scoping in
  the MCP server is simpler, and anyone who can read the Registry folder can read the database
  too.

Events a Husbandry Assistant queued before this change carry no key and are quarantined with a
message saying so. Those `log_husbandry` queued before its retirement are still applied, as before.
