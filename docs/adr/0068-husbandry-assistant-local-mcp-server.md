# The Husbandry Assistant reaches the install through a local MCP server it ships

**Status**: accepted. Supersedes parts of ADR 0046 (the Registry may now carry care history; `log_husbandry` is retired).

AI use in Husbandry Tracker is opt-in and vendor-neutral: the user brings their own AI Assistant (Claude first, ChatGPT and Google's assistant later), and the app is only the tracking interface. A skill file alone can't reach a local install from most assistants. Only coding agents (Claude Code, Codex CLI, Gemini CLI) can read `data/registry/` and write `data/inbox/`. So the one Husbandry Assistant Plugin ships a small local MCP server. The assistant starts it on demand, and it offers a fixed set of tools (find, care history, log a Care Event, Knowledge Base lookup, propose a Knowledge Base change). Behind those tools it keeps the ADR 0013/0046 contract: it reads Registry exports and writes Inbox files, never the database, so it still works while Husbandry Tracker is stopped, and Ingest stays the only writer. The skill text becomes vendor-neutral guidance on how to use those tools.

Because Reconcile can't avoid double-logging without knowing what's already logged, the Registry export for this Plugin now carries recent care history. ADR 0046 rejected exactly that, back when only Log existed.

**Considered Options**:
- **File contract only** (as ADR 0046): rejected because it limits AI use to coding agents.
- **A local HTTP API in the web app**: rejected because it only works while the app runs, and it would put a second writer path next to Ingest.
- **Browser-only chatbots** (ChatGPT/Gemini on the web) are deliberately unreachable. A local-only product has nothing for them to connect to until the paid relay (RHA-6) exists.
