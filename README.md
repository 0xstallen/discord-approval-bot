# Discord + SQLite Production Approval Bot

**Hands-free approval workflow for video production teams.** Clip finders submit, managers review, and the owner only sees manager-approved handoffs — with duplicate clicks, stale buttons and lost cards designed out.

Built with Python, `discord.py` and SQLite. No external database, no queue service, no dashboard to babysit: one bot process and one database file.

---

## The problem it solves

A production pipeline (titles → clips → manager review → owner approval → scripting → handoff) usually lives in Discord messages and memory. Cards get lost, approvals are clicked twice, the owner is pinged on every revision, and nobody knows who approved what.

This bot makes the **SQLite state machine the source of truth** and Discord only the interface:

- Every item moves through explicit states and records an audit event.
- The owner receives an approval card **only after a manager approves**, with buttons bound to that exact version and a time-limited token.
- Duplicate clicks are ignored via the Discord interaction id; stale buttons return a clear "this handoff changed" warning instead of approving outdated work.
- Overdue items trigger a one-time reminder.

## Workflow

```
ASSIGNED ──submit──▶ SUBMITTED ──start_review──▶ IN_REVIEW
   ▲                     │                          │
   │                     └──── manager_review ──────┤
   │                                  │             │
   │                     CHANGES_REQUESTED ◀────────┘ (not approved)
   │                            │
   │                         submit (again)
   │
   └── assign (before first submission)
                                     │ approved
                                     ▼
                            MANAGER_APPROVED  (token issued, owner buttons posted)
                                     │
                        owner_review │ approve / send back
                                     ▼
                            OWNER_APPROVED ──deliver──▶ DELIVERED
```

## Slash commands

| Command | Who | What it does |
|---|---|---|
| `/assign title member [due_hours]` | Manager / Owner | Creates an item and assigns it to a clip finder. |
| `/submit item_id [note]` | Assignee (or manager/owner) | Sends the item to the manager review queue. |
| `/review item_id approve [note]` | Manager / Owner | Approves the item to the owner (posts owner buttons) or requests changes. |
| `/deliver item_id [note]` | Manager / Owner | Marks an owner-approved item as delivered. |
| `/queue` | Anyone | Lists active items with state, assignee and version. |
| `/status item_id` | Anyone | Shows the item plus its last audit events. |

Owner decisions happen through **Approve / Send back** buttons posted in the log channel by `/review approve`. Only members with an owner role can click them.

## What prevents duplicate clicks, stale approvals and double work

| Risk | Guard |
|---|---|
| Double click / replayed interaction | `interaction.id` is stored as an idempotency key in the same transaction; the second call is a no-op. |
| Old buttons on revised work | Every transition bumps `version`; buttons carry the version and token they were rendered with. A mismatch raises `stale`. |
| Owner approves after a revision | Manager re-approval clears the old token and issues a new one, invalidating every older button. |
| Expired approval request | Token TTL (`TOKEN_TTL_HOURS`, default 48h) is checked on click. |
| Two owners clicking at once | `BEGIN IMMEDIATE` transaction + state/version check: exactly one transition wins, the other gets `invalid_state`. |
| Wrong person acting | Role checks by Discord role IDs (owner / manager / assigned finder) are enforced in the service layer, not only in the UI. |
| Lost history | Every transition writes an append-only `events` audit row (actor, role, action, from → to, timestamp). |
| Forgotten items | Scheduled scan of `due_at` sends a one-time reminder per item (`mark_reminder_sent`). |

## Quick start

Requirements: Python 3.11+.

```bash
git clone https://github.com/0xstallen/discord-approval-bot.git
cd discord-approval-bot
python -m venv .venv
# Windows: .venv\Scripts\activate      Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
```

Create a bot at the Discord Developer Portal, enable the **applications.commands** scope, invite it with `bot` + `applications.commands`, then:

```bash
# copy .env.example values into your environment
export DISCORD_TOKEN="..."
export MANAGER_ROLE_IDS="111111111111111111"
export OWNER_ROLE_IDS="222222222222222222"
export LOG_CHANNEL_ID="333333333333333333"
python -m bot.bot
```

The bot syncs its slash commands on startup and starts the reminder loop.

## Configuration (environment variables)

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `DISCORD_TOKEN` | yes | — | Bot token. |
| `MANAGER_ROLE_IDS` | yes | — | Comma-separated Discord role IDs allowed to create/review. |
| `OWNER_ROLE_IDS` | yes | — | Comma-separated Discord role IDs allowed to approve/send back. |
| `LOG_CHANNEL_ID` | recommended | — | Channel for status updates, approval cards and reminders. |
| `DB_PATH` | no | `workflow.db` | SQLite file (WAL mode). |
| `REMINDER_INTERVAL_MINUTES` | no | `15` | How often overdue items are checked. |
| `TOKEN_TTL_HOURS` | no | `48` | Lifetime of an owner approval request. |

## Run the demo (no Discord needed)

```bash
python demo.py
```

```
created #1 -> ASSIGNED
submitted -> SUBMITTED
manager approved -> MANAGER_APPROVED (v3, token issued)
owner approved -> OWNER_APPROVED (applied=True)
duplicate click ignored -> applied=False
stale click rejected -> invalid_state: Item is OWNER_APPROVED; expected one of MANAGER_APPROVED
delivered -> DELIVERED

audit trail:
  2026-12-23T06:07:55+00:00 manager-1 [manager] create - -> ASSIGNED
  2026-12-23T06:07:55+00:00 finder-1 [assignee] submit ASSIGNED -> SUBMITTED
  2026-12-23T06:07:55+00:00 manager-1 [manager] manager_approve SUBMITTED -> MANAGER_APPROVED
  2026-12-23T06:07:55+00:00 owner-1 [owner] owner_approve MANAGER_APPROVED -> OWNER_APPROVED
  2026-12-23T06:07:55+00:00 manager-1 [manager] deliver OWNER_APPROVED -> DELIVERED
```

## Tests

```bash
python -m unittest discover -s tests -t . -v
```

9 tests cover the happy path, idempotent duplicate clicks, stale version/token rejection, expired tokens, second owner click, role checks, one-time reminders and empty titles.

## Architecture

```
Discord slash commands / buttons
              │  (interaction.id = idempotency key)
              ▼
        bot/bot.py  ── adapter: parses commands, role checks, renders messages
              │
              ▼
        bot/state.py ── WorkflowDB: SQLite WAL + BEGIN IMMEDIATE transactions
              │
              ├── items            (current state, version, assignee, token, due date)
              ├── events           (append-only audit trail)
              └── processed_actions (idempotency ledger)
```

- `bot/bot.py` — Discord adapter: slash commands, owner approval buttons, status announcements, reminder loop.
- `bot/state.py` — state machine, transitions, idempotency and audit (stdlib only, testable without Discord).
- `bot/config.py` — environment parsing.
- `bot/reminders.py` — standalone due-item scanner (`python -m bot.reminders workflow.db`).
- `demo.py` — runnable CLI walkthrough.
- `tests/` — unittest suite.

## Project layout

```
discord-approval-bot/
├── bot/
│   ├── __init__.py
│   ├── bot.py
│   ├── config.py
│   ├── reminders.py
│   └── state.py
├── tests/
│   ├── __init__.py
│   └── test_state.py
├── demo.py
├── requirements.txt
├── .env.example
├── .gitignore
├── LICENSE
└── README.md
```

## License

MIT — see [LICENSE](LICENSE).
