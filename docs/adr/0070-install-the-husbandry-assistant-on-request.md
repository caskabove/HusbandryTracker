# Install the Husbandry Assistant on this computer, on request

**Status**: accepted. Amends ADR 0069 and Connect Your AI Assistant (RHA-139), which said Husbandry
Tracker never edits another app's settings itself.

Beta testing showed the manual setup was too fiddly for keepers. Windows' Extract All put the skill
one folder too deep, so Claude Code never saw it. Testers didn't know where Claude Desktop's config
file was, and the Microsoft Store build keeps it somewhere else again. So the Account page's
Connect Your AI Assistant panel gets an **Install** button for each AI Assistant
(`web/assistant_install.py`). The pasted setup stays available as the by-hand route.

- **Only on a click, only Husbandry Tracker's own entries.** Nothing is installed when the Admin
  activates the Husbandry Assistant: activation is once per install, but the connection carries
  one person's own Assistant Key, and putting the Admin's there would make everything a keeper
  logs look like the Admin's. Install touches only:
  - **Claude Code:** the `.claude\skills\husbandry-assistant\` folder (replaced only if its
    `SKILL.md` is ours), and the `husbandry-tracker` server, registered through Claude Code's own
    `claude mcp add` / `remove` rather than by editing its state file.
  - **Claude Desktop:** the `husbandry-tracker` entry in `claude_desktop_config.json`. Every other
    entry is kept, a timestamped backup is saved first, and a file that isn't valid JSON is left
    alone with an error. Newer versions keep the file in `%LOCALAPPDATA%\Claude-Data\claude_*`, so
    that folder wins whenever it exists. Older ones keep it under the Store package folder
    (`Packages\Claude_*\LocalCache\Roaming\Claude`) or, for the classic install, `%APPDATA%\Claude`.
    *Amended 2026-12-25:* the `Claude-Data` location was found on a real Store install (20.3155.1.0),
    where Install had been writing to the package folder, which Claude Desktop no longer read, and the
    panel still said "installed". None of these locations are from Anthropic's docs, so a future
    version can move the file again.
  - Claude Desktop keeps uploaded skills in the person's Claude account, not on disk, so its skill
    upload stays manual. *Amended 2026-12-25:* it's also optional. The connection answered from real
    records without the skill, because the MCP server sends the main rules and serves each ability's
    instructions. The panel gives one plain question to ask instead of `/husbandry-assistant`, which
    exists only where the skill does.
- **The computer running Husbandry Tracker.** The MCP server reads this install's Registry, so it
  can only work there. From another device, the panel says the install goes on that computer.
- **A fresh key, never shown.** The key exists in plain text only when it's made (ADR 0069), so
  Install makes a new one and writes it straight into the AI Assistant. If the install fails, the
  old key's hash is put back, so nothing that worked stops working. Connections are matched to
  accounts by the hash of the key they hold, which lets the panel show "installed (you)",
  "connected as <account>" or "an old key", and lets any new key (Install or Make a new key) be
  carried to every connection on this computer that held the old one.
- **One Windows user, one account per AI Assistant.** Keepers sharing the computer's Windows login
  share its Claude settings. Installing over another account's connection asks first. Removing a
  key (with the box ticked) or Remove from this computer takes out only connections holding that
  account's key.

**Guided setup** (amended 2026-12-25). Setup is Activate, Install, restart, ask one question, and the
app helps with each step:

- **Activate leads to the connect panel**, and keepers get a Dashboard message until they connect or
  close it. Activating still installs nothing, for the reason above.
- **Restart Claude Desktop for me.** Claude Desktop reads its connections only at start, and closing
  its window leaves it in the system tray. The button (`web/claude_desktop_app.py`) asks it to exit
  through Windows' Restart Manager, the way installers do, and never kills it. It puts our entry back
  if Claude Desktop dropped it, then opens it again. It works only from the computer it's on, only for
  a connection holding your key, and after a confirmation. Checked against the Store build; the
  classic build's path is untested.
- **Connected isn't working.** Each connection carries a label for its app
  (`HUSBANDRY_TRACKER_ASSISTANT_APP`) beside the shared key, and Ingest keeps a last-used time for
  each (`assistant_app_use`). The panel says "Working" only once that app has used the current key. A
  new key clears the times, since each app has to restart to pick it up. The label is only for this
  display: it grants nothing.

**Considered Options**: install on activation (wrong key, writes for people who never asked);
keep it manual and only reword the steps (the failures were in the steps themselves); edit Claude
Code's `~/.claude.json` directly (it's Claude Code's live state file, so its own command is safer);
a separate key for each app (tells them apart too, but changes how keys are made, replaced and
removed everywhere); installing on activation, asked again for ease (same answer:
keepers' entries would be logged as the Admin's).
