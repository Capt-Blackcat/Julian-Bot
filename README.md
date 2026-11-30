# Discord Event Ops

A single-server Discord bot for native **Interested** subscriptions, a masked public calendar, and private organizer checklists. Python 3.12, discord.py and SQLite; no paid APIs or separate database service.

For installation and the complete Russian workflow, open **[START_RU.md](START_RU.md)**.

## What it does

- Grants the **existing** configured event role when a human subscribes to a native Discord scheduled event. Removes it after unsubscribe, completion, cancellation, deletion, or an explicit scheduled end. Keeps the role while **any other eligible subscription** remains.
- Reconciles all subscriptions and actual role holders on startup, reconnect and every 10 minutes. Processes normal gateway changes immediately; explicit end times are checked every 30 seconds. Failed REST reads never overwrite the previous subscription snapshot.
- Imports existing native events automatically. Internal calendar events can be announced as native external events without losing their checklist or history.
- Shows only **“Событие” and dates** on shared calendar cards. The persistent **“Мой календарь”** button opens a private response using the caller's current roles. Organizers see titles, groups, owners, stages and event selection; regular members see dates only.
- Provides tasks, up to four hierarchy levels, one responsible member per item, prerequisites, blocked reasons, status buttons, notes and author/time audit history. Rejects dependency cycles, unfinished parent completion and invalid prerequisite transitions.
- Stores shared calendar cards and data across restarts. Refreshes changed cards within 30 seconds and avoids unchanged message edits.

## Run locally

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install .
cp .env.example .env
# Fill token, guild and role IDs in .env.
.venv/bin/python -m eventops
```

Windows PowerShell:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install .
Copy-Item .env.example .env
notepad .env
.\.venv\Scripts\python.exe -m eventops
```

Or, with Docker Engine and Compose already installed:

```bash
cp .env.example .env
# Fill .env, then:
docker compose up -d --build
docker compose logs -f
```

The Docker volume stores SQLite. Run only **one bot process per token/database**. Software is free; an existing PC/server must stay online. Sleeping machines cannot process Discord events.

## Discord setup

Create an application and bot in the [Discord Developer Portal](https://discord.com/developers/applications).
Enable **Server Members Intent** on the bot page. Message Content and Presence intents are unnecessary.
Invite with `bot` and `applications.commands` scopes, **Server Install**, and these permissions:

| Permission | Use |
| --- | --- |
| View Channels | Read server/event context and operate in the calendar channel |
| Send Messages | Publish calendar cards |
| Embed Links | Render cards |
| Read Message History | Operate on existing calendar messages |
| Manage Roles | Add/remove the configured event role |
| Create Events | Optional: `/событие анонсировать` |

Do **not** grant Administrator. Put the bot's highest role **above “Ивентовый”**. The existing event role must be a dedicated normal role, not `@everyone`, a managed role or the organizer role. Its membership is controlled by this bot: manual assignments without subscriptions are removed during reconciliation.

Set `GUILD_ID`, `EVENT_ROLE_ID`, `ORGANIZER_ROLE_ID` by ID, not by name. A server Administrator can also use organizer actions. All mutations and private views check access at runtime, including callbacks and submitted forms. Command visibility alone is not authorization.

## Configuration

| Variable | Meaning |
| --- | --- |
| `DISCORD_TOKEN` | Bot token, never a user-account token |
| `GUILD_ID` | One supported Discord server |
| `EVENT_ROLE_ID` | Existing “Ивентовый” role |
| `ORGANIZER_ROLE_ID` | Existing organizer role |
| `TIMEZONE` | Default `Europe/Moscow`; stored timestamps use UTC |
| `DATABASE_PATH` | Default `data/eventops.sqlite3` |
| `RECONCILE_SECONDS` | Default `600`, minimum `60` |

Only guild-scoped slash commands are registered. Deploy this as a separate bot application; syncing replaces the configured guild's command set for that application.

## Workflow and limits

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for state and consistency rules and [START_RU.md](START_RU.md) for commands and examples.

A shared Discord message cannot render different content for each viewer. Private interaction responses solve that limitation. Shared cards always mask metadata, including when an organizer creates them. Cards display the first eight entries; the button opens pagination. There are at most ten shared cards; private calendars and checklists paginate without an event count limit.

Masking applies **to the bot's calendar**. Names of native Discord events may still be visible in Discord's own Events screen. Keep sensitive preparation in internal events or restricted channels until announcement. Announcing is an explicit publication of the title and dates.

Existing native voice/stage events with no end time keep subscriptions eligible until Discord marks them finished/canceled/deleted. The bot does not invent a duration. They display “окончание не задано”. Recurring Discord occurrence-specific subscriptions are not implemented: role tracking uses the event ID exposed by discord.py, without occurrence-specific controls.

Calendar drafts are visible to organizers only. Public calendars exclude draft, completed, canceled and archived entries. Completed native events still allow post-event checklist work and notes. Removing an event from the bot archives it; it does not delete its native Discord event or cancel subscriptions. Native titles/dates/start/finish are edited in Discord. Preparation stages, groups and responsible members remain available in the bot while a native event is scheduled.

Private views expire after ten minutes; open the command again. Shared panel buttons survive restarts. Private views are snapshots with an Update button; they do not push background edits into old private responses.

## Development and verification

```bash
python -m pip install '.[dev]'
python -m pytest -q
python -m ruff check .
python -m ruff format --check .
```

Automated tests use a real temporary SQLite database and simulated Discord REST/gateway behavior. They cover role unions, duplicate events, offline changes, REST failures, full subscriber pagination, snapshot races, announcement linking, privacy, role revocation, hierarchy, dependencies, notes and command serialization. They do not replace a live test using your bot application and server.

For backup, stop the process and copy the **entire `data` directory** (including any SQLite WAL/SHM files). For a live backup, use SQLite's `Connection.backup()` API instead of copying a live `.sqlite3` file. Keep backups and `.env` private. Schema version is checked on startup; unknown versions are rejected.

## Sources

- [discord.py API reference](https://discordpy.readthedocs.io/en/stable/api.html): scheduled events, user subscription callbacks, pagination and interaction responses.
- [Discord scheduled event API](https://docs.discord.com/developers/resources/guild-scheduled-event).
- [Discord permission reference](https://docs.discord.com/developers/topics/permissions).

## License

MIT. See [LICENSE](LICENSE).
