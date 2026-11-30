# Architecture and operational rules

## Scope

One Python process and one configured Discord guild. The planner and community use separate SQLite files. No web server, queue broker, paid calendar integration or message-content access. Discord supplies buttons, forms, identity, dates and role permissions.

| Module | Responsibility |
| --- | --- |
| `config.py` | Environment validation and timezone |
| `db.py` | Versioned schema, serialized async transactions, WAL |
| `domain.py` | Event/task invariants, dependency validation, append-only audit |
| `roles.py` | Native subscription union, REST recovery, event publication and editing |
| `ui.py` | Masked/shared versus private rendering, pagination, forms, authorization |
| `help.py` | In-Discord command reference and workflow |
| `notifications.py` | Delivery ledger, reminder schedules, role and user mentions |
| `commands.py` | Slash command adapters and organizer checks |
| `bot.py` | Gateway listeners, command registration, periodic work |
| `attendance.py` | Frozen event rosters, staff approval, reputation replay and expiry |
| `profiles.py` | Group-derived participation, characters, achievements and publication approval |
| `community.py` | Restriction roles, feedback threads and durable DM delivery |
| `community_db.py` | Community schema and delivery records |
| `community_ui.py`, `community_commands.py` | Guild-scoped profile, roll call and feedback interactions |

## Interest role

An event is eligible if its Discord status is scheduled/active and its explicit end is absent or still in the future. Event start is not required: Interested grants the role immediately.

A human without an active attendance restriction should hold the role iff they subscribe to at least one eligible native event. Internal planner records do not grant roles. Bot accounts are excluded. This role must be dedicated to this feature.

`interests(event_id,user_id)` has a compound primary key. Duplicate gateway deliveries cannot double-count. `role_events` stores eligibility independently from planner archives: hiding a calendar item cannot silently cancel a live Discord subscription.

Role changes use Discord's dedicated add/remove-role endpoints; they never replace the member's complete role list. The delta handler serializes work, commits the subscription change, reads the current member, and changes only the configured role. A failed write is repaired by reconciliation.

Reconciliation first fetches all native events, every page of subscribers, and all current members/role holders. Only a complete successful read replaces the snapshot. Gateway deltas increment a revision before taking the same lock; a revision change during reads invalidates the snapshot and requests another pass. Any deltas queued after snapshot validation run after the reconciliation lock is released. During initial recovery, incomplete gateway deltas request recovery instead of modifying an uninitialized snapshot.

The resulting desired/actual role-set symmetric difference determines who needs a fresh member lookup and possible role mutation. Stable members cause no per-member REST writes or extra per-member fetch. HTTP failures retain retry intent and are visible through `/сервис статус` and process logs. discord.py handles Discord rate-limit responses; no unbounded parallel role writes are started.

Startup/reconnect and the periodic worker recover offline changes. Explicit end times are swept every 30 seconds. Native events without end times require a terminal Discord status. A native event absent from a complete REST list after offline time is recorded as “completed or deleted while offline”; the exact terminal reason cannot be reconstructed.

Recurring occurrence-specific controls are outside this implementation. Subscription identity is the scheduled event ID supplied by discord.py.

## Event planning

The bot can hold internal events before publication. An announcement creates a native voice or external scheduled event with the calendar title, description, dates and optional attached cover. The organizer supplies a voice channel or external venue in the publication command. External events require an end time. The role synchronization lock serializes publication and gateway import so both paths use the same planner row. The native ID is persisted on that row with its task tree and journal. A failed local link attempts to delete the new native event as compensation. If that deletion also fails, the process log includes its ID for manual removal. After an unconfirmed create, check Discord before retrying.

Native title, description and dates are authoritative once an event is linked. The editor fetches the latest native data, sends the requested changes, and saves the accepted Discord response in the calendar. Groups and preparation stages are planner data. The native live or terminal status takes precedence over planning. New native events made outside the bot import into group “Ивент”. Planner archiving leaves the native event and its subscriptions intact.

Task status is `todo`, `doing`, `blocked`, or `done`. Every task belongs to exactly one event. Parent and prerequisite references must belong to the same event. Four task levels and one direct prerequisite are supported. Parent-to-child completion edges plus prerequisite edges are checked with Kahn's algorithm to reject indirect deadlocks. A parent completes only after descendants. A prerequisite cannot be reopened while a dependent is working/completed, or while an ancestor is completed. Adding work/reopening work invalidates `ready`.

Internal ready/done transitions require no open tasks. Native completion is authoritative even with unfinished prep; post-event tasks and notes stay editable. Deletions are soft archives; each mutation and its audit record commit atomically. Audit stores actor IDs, timestamp, before/after data, and automatic Discord-source entries. No external audit channel is required.

Task and event assignees are stored in separate association tables. Schema version 7 adds a group catalogue and an event-to-group association table. Group names use normalized case-insensitive keys. The upgrade to schema 8 preserves event IDs, tasks and groups and backfills task creators from the creation audit. The association changes and audit entry share a transaction. Unscheduled projects appear in the event list and search. Native announcements require a scheduled start. Task journals filter by the task identifier on audit entries. Reopening a task clears its current blocker and retains the journal entry.

## Notification delivery

Publication records the announced event and the post destination in the same SQLite transaction. Julian shows a private preview and checks the public fields again after confirmation. An organizer can change the channel and role used by future posts.

The notification worker evaluates four separate schedules every 30 seconds. It chooses the nearest elapsed threshold for a still-future deadline or start. Reminders are keyed by type, subject, time and offset. Discord's event role is used for all native reminders. Internal task deadlines can default to the creator and current assignees, with a toggle on the task itself.

Each delivery is claimed in SQLite before the network call. Permission failures can be retried. Connections interrupted after a send may leave delivery uncertain, so Julian avoids automatically repeating an unconfirmed ping. Post delivery status is visible in the service command. Notes saved and sent to a channel track delivery separately so the deletion command can distinguish local entries.

## Information boundaries

Calendar launchers, monthly views and organizer replies are ephemeral Discord messages visible to the caller.

Organizer access uses the configured role in the configured guild. It is checked for slash mutations, autocomplete, private component clicks, modal submissions and help pages. Notifications are optional. They are sent only to the organizer's selected channel, with the explicitly selected mentions or, for task notifications, the task's assignees.

Published events use Discord's native event visibility. Existing shared calendar buttons open privately for organizers and can be removed by message ID. Personal views have a ten-minute lifetime and refresh on demand.

## Attendance and community data

Schema 10 adds the task assignment DM queue to the planner database. The separate community
database is attached under the name `profiles`. It owns event rosters, attendance, restrictions,
participation adjustments, profile details and community delivery jobs. Writes that compose an
attendance mark, recalculation and delivery job stay in one community transaction. The native
status and its roster are staged separately so an interrupted clear of role subscriptions can
recover from the saved list.

Event completion captures the subscribers eligible for the interest role at the time of the
snapshot. A confirmed tally has one record per person per event. External completion queues a
private prompt for event leads or the guild owner. End times remove the role on schedule and
wake up the roll call when the native event is still active. The person keeps the role if they
have another eligible open subscription. Absences take effect after staff approval.

Reputation replays marks in event order. Balance counts every recorded attendance and absence.
The restriction uses a rolling 30-day queue of unpaid absences. Attendance pays the oldest one.
A correction to an old mark replays its effects. Applied restriction roles and expiry checks
are stored durably. Staff changes include the actor and reason.

Feedback invitations and consent buttons use persistent Discord component IDs. Reviews publish
to the discussion only after the closed log receives the entry under the actual user's identity.
Channel access is checked when the log is used. Known permission failures can be retried. The
worker records uncertainty if a send may already have reached Discord. Public profiles store a
copy approved by the owner. Viewing such a card uses the current public reputation without
adding later changes to the profile fields.

## Validation boundary

The automated suite uses temporary SQLite files and simulated Discord APIs. It checks domain invariants, failure recovery and rendering; it does not claim a live gateway test. Before production use, follow the short manual acceptance sequence below using an ordinary test member and an organizer.

1. Start bot; check `/сервис статус` and `/сервис сверить`.
2. Run `/календарь плашка` as an organizer. Verify only the caller sees the button, then open it and verify the calendar stays private.
3. Create two native events; subscribe to both; verify role granted.
4. Unsubscribe from one; verify role retained. Finish the remaining one; verify role removed.
5. Subscribe; stop bot; unsubscribe; restart; verify stale role removed.
6. Add parent/child and prerequisite tasks; confirm invalid completion is rejected and a blocked reason/author appears in the journal.
7. Remove organizer role with an open event card; confirm subsequent clicks/forms are denied.
8. Send an explicit notification to a selected channel and verify that the channel receives it.
