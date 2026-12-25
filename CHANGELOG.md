# Changelog

What was built in each release of the Bonsai harness.

## Unreleased

A **localhost dashboard** for the multi-role system (`bonsai/monitor/`):

- **Multiple agents, visible** — per container, the orchestrator's flows
  (one per issue/PR subject: workflow, state, pending messages per role,
  OpenCode sessions) and the agent processes awake right now, each
  attributed to its role and subject (parsed from the wake-up prompt via
  a read-only `/proc` scan).
- **Service status** — orchestrator / listener / runner / queue state, with
  the same detection as `manage.sh status` (per-startup tokens, pause
  sentinels), plus the event queue and the recent role messages.
- **manage.sh action buttons** — container, orchestrator, listener and
  runner lifecycle, stopping the awake agents, requeueing/clearing the
  queue, and destroy: every button runs the real `manage.sh` for that
  container (whitelisted, localhost-only `POST /api/action`), with
  confirmation for destructive operations.

## v2

Replaced the single free-form agent with a **multi-role agent flow** driven
by a Python orchestrator.

- **Roles** — the agent is now a small team of roles that hand work to each
  other. Guidance for every role lives in the repository: `AGENTS.md` points
  at `bonsai/agents/common.md` (the shared message protocol and working
  rules) and at one short file per role.
- **Workflows** — `issues` / `issue_comment` events drive the `dev` flow
  (`human → implementer → tester → reviewer`); pull-request events drive the
  `review` flow (`human → reviewer`).
- **Orchestrator** — a long-running daemon that watches the flow's message
  database and wakes the role that has an outstanding message (highest
  priority first). Multiple issues can be handled at the same time, one
  subject folder per issue/PR so all of its roles share a checkout.
- **Messaging** — roles never post to GitHub directly; they write a message
  to the database with `send_message.py` (each message has an id and can be
  linked to a thread with `--reply-to`). The orchestrator relays each message
  as a tagged comment on the subject (`[bonsai to:<recipient>]`) so the
  discussion stays visible to the human; a message for the human pauses the
  flow until they reply.
- **Listener** — now thin: it only writes the human-originated message into
  the database. The flow is started automatically by the orchestrator.
- **Structure** — the database DDL moved to a single `schema.py` and the git
  helpers to `gitutil.py`, shared by the components that need them.
- **Container ops** — added `manage.sh`, a day-to-day toolbox for the
  container: lifecycle, queue/database inspection, agent run transcripts, and
  independent control of the runner, the listener, and the orchestrator.
  The listener and orchestrator each run under a watchdog and are identified
  by a per-startup token, so a pause survives container restarts.

## v1

The first, minimal release. A single event-driven agent working out of a
local SQLite queue, with one container per repository.

- **Capture** — a GitHub Actions workflow enqueues events (issues, comments,
  PRs, reviews) into a SQLite queue on a self-hosted runner.
- **Act** — a Python listener polls the queue, clones the repository, feeds
  a compact prompt to OpenCode, and lets the agent act on GitHub via the `gh`
  CLI. Every run is logged locally.
- **Setup** — everything is configured by `setup.sh`; the agent is driven by
  a compact prompt plus the `gh` CLI.
