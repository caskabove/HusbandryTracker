# Handoff: Husbandry Tracker, continuing on a new machine

**Date:** 2026-12-17
**Repo:** https://github.com/caskabove/HusbandryTracker (branch `main`, at `be56bf9`)
**Previous machine:** Windows 11, repo at `C:\Users\<user>\source\repos\HusbandryTracker`

## State at handoff

- Everything is merged and pushed. `main` is the only branch, locally and on GitHub. No open PRs,
  no stashes, nothing uncommitted.
- Latest merged work: PR #8 (RHA-137 Husbandry Assistant design docs, RHA-138 local MCP server and
  Registry export), PR #9 (README note on local PyInstaller builds), PR #10 (the 2026-08-28 storage
  pivot handoff doc, force-added past the `handoff-*.md` ignore rule).
- Workflow used in this repo: one branch per Jira ticket (`rha-<n>-<slug>`), PR into `main`,
  merge commit, then delete the branch.

## Set up the new machine

1. `git clone https://github.com/caskabove/HusbandryTracker.git`, then follow README
   "Building from source". The previous machine used Python 3.11.4.
2. Copy these by hand from the old machine if you need them. Git ignores them on purpose:
   - `data/` (the live database) and `data.live-backup-20261018-201956/`
   - `devices.json`, `tinytuya.json`, `snapshot.json`, `tuya-raw.json`. `tinytuya.json` holds
     plug keys: transfer it privately and never commit it.
3. Local PyInstaller builds: if the venv comes from Anaconda, read README
   "Local PyInstaller builds from an Anaconda-based venv" (four missing DLLs; CI unaffected).
4. Never run a locally built Supervisor against a copy of real data: the Tuya plugin can switch
   real plugs.

## Standing decisions (carry these over; they lived only in the old machine's agent memory)

- **Tuya (RHA-81):** recommend Kasa/Tapo plugs first. Tuya plugs are added only by importing a Key
  File; the developer account is gone. Never embed a Tuya QR-code or email login flow.
  See `docs/adr/0064-tuya-keys-from-key-file-import-no-developer-account.md`.

## Where to pick up

Designed and accepted, not yet built (check Jira project `RHA` for the build tickets):

- Status Reports by email through the keeper's own SMTP account:
  `docs/adr/0066-status-reports-via-keepers-own-smtp.md` (RHA-135)
- Urgent Alerts that repeat and escalate to the Admin:
  `docs/adr/0067-urgent-alerts-repeat-and-escalate.md` (RHA-136)
- Husbandry Assistant follow-ups after the RHA-138 MCP server:
  `docs/adr/0068-husbandry-assistant-local-mcp-server.md`. The ADR retires `log_husbandry`, but a
  `log_husbandry` skill still exists, so check whether its removal is still pending.

Domain language lives in `CONTEXT.md`. Decisions live in `docs/adr/`. The plan and requirements
live in `Reptile_App_Project_Plan.md` and `Reptile_App_Technical_Requirements.md`.

## Suggested skills

- `grill-with-docs`: before building RHA-135 or RHA-136, to check the plan against `CONTEXT.md`
  and the ADRs.
- `run`: to start the app on the new machine and confirm the setup works.
- `code-review`: on each feature branch before opening its PR.

## Redactions

Usernames in local paths are replaced with `<user>`. No credentials or keys are included. The Tuya
key files are named but not copied.
