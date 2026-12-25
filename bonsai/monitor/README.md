# Bonsai Monitor

A small host-side service for people running one or more Bonsai containers in
Docker. It watches every Bonsai container and serves a **localhost dashboard**
that shows the multi-role agent system at work — and lets you operate the
containers from the page.

## What it shows

Since v2 the agent is no longer a single identity: an **orchestrator** drives
a team of roles (implementer / tester / reviewer) per subject, and several
subjects can be in flight at once. The dashboard makes that visible:

For each matching container:

- **Agent flows** — one row per subject (issue/PR) the orchestrator is
  driving: workflow (`dev` / `review`), state (`active` / `waiting_human` /
  `paused` / `done`), the role pipeline with **pending messages per role**,
  which roles have an OpenCode **session**, the work branch and the exchange
  count.
- **Agents awake right now** — the running `opencode run` processes, each
  attributed to its **role and subject** (parsed from the wake-up prompt),
  plus whether the run is a resumed session. This is the "multiple agents,
  not a single identity" view: you can see e.g. *implementer · issue #5* and
  *reviewer · PR #14* awake at the same time.
- **Services** — orchestrator, listener and runner state, using the same
  detection as `manage.sh status` (per-startup tokens, pause sentinels):
  running / paused / stopped / not-registered.
- **Event queue** — `pending` / `processing` / `done` / `failed` counts, the
  events processing right now (linked to GitHub), and the last 5 events.
- **Recent messages** — the last few entries of the roles' message backlog
  (sender → recipient, subject, pending flag), so the team conversation is
  visible too.

Plus a fleet-wide summary at the top (queue totals, container count, number
of agents awake). The page auto-refreshes on the polling interval.

## Action buttons

Every button runs the real `bonsai/scripts/manage.sh` for that container —
the dashboard is a thin, localhost-only front end to the same toolbox you use
in a terminal:

| Group | Buttons | manage.sh operation |
| --- | --- | --- |
| Container | start / stop / restart | `manage.sh start\|stop\|restart` |
| Orchestrator | start / stop / restart | `manage.sh orchestrator …` |
| Listener | start / stop / restart | `manage.sh listener …` |
| Runner | start / stop / restart | `manage.sh runner …` |
| Agents | stop agents | `manage.sh agent stop` |
| Queue | requeue (per event), clear queue | `manage.sh db set <id> pending`, `manage.sh db clear` |
| Danger | destroy container | `manage.sh destroy --force` |

Destructive buttons (stop agents, clear queue, destroy) ask for confirmation
in the browser. The result of every action (exit code + output) is shown on
the card, and the page refreshes immediately afterwards.

Operations that need interactive input stay in the terminal on purpose:
`create` (use `setup.sh`), `runner register` / `deregister` (tokens),
`db delete`, `run show` / `tail` (transcripts) and `logs`.

## Usage

```bash
./bonsai/monitor/start.sh    # starts the monitor in the background
./bonsai/monitor/stop.sh     # stops it
```

Then open **http://127.0.0.1:8889/** in a browser.

`start.sh` prints the URL, the log file location, and the stop command. The
log lives at `bonsai/monitor/monitor.log`.

## How it works

- **Watching** is read-only. The monitor lists local containers
  (`docker ps -a`) whose names start with `bonsai_`/`bonsai-` or end with
  `_bonsai`/`-bonsai` (override with `BONSAI_MONITOR_MATCH`), then runs a
  probe *inside* each running container (`docker exec ... python3`): a
  SQLite query in read-only mode (`mode=ro`) against
  `/opt/bonsai/db/bonsai.db` and a `/proc` scan for the service processes.
  No volumes, ports or mounts; nothing is modified. A stopped container is
  still listed, with a note in place of its live data.
- **Acting** goes through `manage.sh`: `POST /api/action`
  `{container, action[, id]}` validates the container against the ones it
  sees, refuses anything not on the whitelist above, and runs
  `manage.sh -c <container> <operation>`. The server binds to localhost and
  only accepts JSON request bodies, so a browser page you visit cannot
  trigger actions in the background.

## Options

All optional, set them as environment variables before `start.sh`
(e.g. `BONSAI_MONITOR_INTERVAL=10 ./bonsai/monitor/start.sh`):

| Variable | Default | Meaning |
| --- | --- | --- |
| `BONSAI_MONITOR_PORT` | `8889` | HTTP port |
| `BONSAI_MONITOR_BIND` | `127.0.0.1` | Bind address (localhost only by default) |
| `BONSAI_MONITOR_INTERVAL` | `5` | Polling interval in seconds (server re-queries Docker this often; the page refreshes on the same interval) |
| `BONSAI_MONITOR_DB` | `/opt/bonsai/db/bonsai.db` | Queue DB path *inside* the containers |
| `BONSAI_MONITOR_MATCH` | `^(bonsai[_-])\|([_-]bonsai$)` | Regex *searched* for in each container name |
| `BONSAI_MONITOR_MANAGE` | `../scripts/manage.sh` | Path to the manage.sh the buttons run |

## Endpoints

- `GET /` — the dashboard
- `GET /api/state` — the same data as JSON (handy for scripting)
- `POST /api/action` — run a whitelisted manage.sh operation (see above)

## Files

- `monitor.py` — the service: a stdlib-only Python HTTP server (page +
  `/api/state` + `/api/action`)
- `start.sh` — starts it in the background (pidfile: `.monitor.pid`)
- `stop.sh` — stops it (kills the pid from the pidfile, with a `pgrep` fallback)