# Julian Bot

Julian (Jul) is a Python Discord bot for community and event management, built with discord.py and SQLite.

## Development status

Early alpha. Historical snapshots are being imported from the original development archives; the repository is not yet ready for installation.

## Project scope

- Native Discord scheduled-event subscriptions and automatic event-role management.
- Organizer calendars, event scheduling, and task tracking with subtasks, dependencies and audit history.
- Local SQLite storage and deployment on Windows, Linux or Docker.

## Development

Python 3.12 or later. The bot uses a dedicated Discord application and a single configured server. Configuration belongs in a local `.env` file, not in Git.

The `alpha` branch is intended for development snapshots. Version labels will distinguish the historical iterations up to Julian 6.
