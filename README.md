# Discord Event Ops

A single-server Discord bot for native **Interested** subscriptions, a private organizer calendar, and private event and task panels. Python 3.12, discord.py and SQLite; no paid APIs or separate database service.

For installation and the complete Russian workflow, open **[START_RU.md](START_RU.md)**.

## What it does

- Grants the **existing** configured event role when a human subscribes to a native Discord scheduled event. Removes it after unsubscribe, completion, cancellation, deletion, or an explicit scheduled end. Keeps the role while **any other eligible subscription** remains.
- Reconciles all subscriptions and actual role holders on startup, reconnect and every 10 minutes. Processes normal gateway changes immediately; explicit end times are checked every 30 seconds. Failed REST reads never overwrite the previous subscription snapshot.
- Imports existing native events automatically. Organizers can edit events in their cards and publish them as native voice or external events with an uploaded cover. The publication command takes the venue.
- Opens an organizer-only monthly grid, event search, and task lists by assignee. Calendar launchers and organizer replies are private.
- Organizes events into multiple groups. Group panels open events with expandable subtask lists and visible statuses.
- Supports multiple assignees per event or task, up to four levels of subtasks, descriptions, deadlines, and prerequisites. Task settings put editable fields, links, status and the task journal on one card. Notes and blockers can be sent to a chosen Discord channel with specific mentions.
- Supports scheduled reminders for Discord events, internal events, event deadlines and task deadlines. Discord reminders target the configured event role. Publication requires a private confirmation and queues a channel post.
- Provides a complete organizer guide through `/помощь` and `/help`. Both show an access notice for other members.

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
| Send Messages | Send explicitly requested notifications to channels |
| Embed Links | Render cards |
| Read Message History | Operate on existing calendar messages |
| Manage Roles | Add/remove the configured event role |
| Create Events | Publish a native event and edit events Julian created |
| Connect | Publish or edit an event in the selected voice channel |
| Manage Events | Edit native events created by other members |

Do **not** grant Administrator. Put the bot's highest role **above “Ивентовый”**. The existing event role must be a dedicated normal role, not `@everyone`, a managed role or the organizer role. Its membership is controlled by this bot: manual assignments without subscriptions are removed during reconciliation.

Set `GUILD_ID`, `EVENT_ROLE_ID`, `ORGANIZER_ROLE_ID` by ID, not by name. Administrators also need the configured organizer role. All mutations and private views check access at runtime, including callbacks and submitted forms. To expose slash commands to organizers, open the server's **Integrations → Julian** settings and allow the organizer role for the app's commands. The bot registers commands with default permissions disabled.

## Configuration

| Variable | Meaning |
| --- | --- |
| `DISCORD_TOKEN` | Bot token, never a user-account token |
| `GUILD_ID` | One supported Discord server |
| `EVENT_ROLE_ID` | Existing “Ивентовый” role |
| `ORGANIZER_ROLE_ID` | Existing organizer role |
| `TIMEZONE` | Default `Europe/Moscow`; stored timestamps use UTC |
| `DATABASE_PATH` | Default `data/julian-1.5.sqlite3` |
| `STATISTICS_DATABASE_PATH` | Optional path for profiles, attendance and feedback. Defaults to the planner file with extension `.profiles.sqlite3` |
| `RECONCILE_SECONDS` | Default `600`, minimum `60` |

Only guild-scoped slash commands are registered. Deploy this as a separate bot application; syncing replaces the configured guild's command set for that application.

## Workflow and limits

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for state and consistency rules and [START_RU.md](START_RU.md) for commands and examples.

Version 2.1.0 upgrades planner schemas 4 through 9 and creates a separate SQLite file for community data. With a fresh database, Julian imports the events currently on Discord after startup.
The organizer role gates calendar details and task operations. Task deadlines are stored in SQLite.
Native Discord event names follow their own visibility rules.

## Attendance, profiles and feedback

The guild owner configures the restriction role, discussion channel and private feedback log via
`/сервис сообщество`. Organizers close events and verify attendance with `/событие завершить`.
New task assignments, attendance notices and feedback invitations are delivered via DM.

Reputation and participation are stored independently. Every confirmed attendance adds one point
and clears one unpaid absence. Unpaid absences expire after 30 days. The third triggers 14 days
without the interest role; additional unpaid absences during the restriction extend it by a week.
The native Discord Interested button remains available. Julian controls its role grant.

Members can inspect reputation, maintain their own characters, curate visible event groups,
share a profile or approve a request from another member. Public cards capture the profile at
approval or publication. The owner can override individual participation entries.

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
