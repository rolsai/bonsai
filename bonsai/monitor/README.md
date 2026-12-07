# Bonsai Monitor

A small host-side service for people running **multiple Bonsai runners** in
Docker. It watches every runner container and shows, on a **localhost web
page**, the current state of each runner's event queue — so you can see which
requests are still queued, which ones the agent is processing right now, and
which are done or failed.

## What it shows

For each matching container:

- Docker status (running / stopped)
- Event counts: `pending`, `processing`, `done`, `failed`
- The events **processing right now** (with a link to the GitHub issue/PR)
- The last 5 events

Plus a fleet-wide summary at the top. The page auto-refreshes on the
configurable polling interval.

## Usage

```bash
./bonsai/monitor/start.sh    # starts the monitor in the background
./bonsai/monitor/stop.sh     # stops it
```

Then open **http://127.0.0.1:8889/** in a browser.

`start.sh` prints the URL, the log file location, and the stop command. The
log lives at `bonsai/monitor/monitor.log`.

## How it finds your runners

It lists all local Docker containers (`docker ps -a`) and keeps the ones whose
names start with `bonsai_`/`bonsai-` or end with `_bonsai`/`-bonsai`
(covering both `bonsai-myrepo` from `setup.sh` and `<repo>_bonsai` style
names). Override with `BONSAI_MONITOR_MATCH` (a regex matched against the
container name).

For each runner it runs a **read-only** query inside the container
(`docker exec ... python3`) against the SQLite queue at
`/opt/bonsai/db/bonsai.db`. No volumes, ports or mounts are needed, and
nothing is ever modified. A stopped container is still listed, with an
error note in place of its queue data.

## Options

All optional, set them as environment variables before `start.sh`
(e.g. `BONSAI_MONITOR_INTERVAL=10 ./bonsai/monitor/start.sh`):

| Variable | Default | Meaning |
| --- | --- | --- |
| `BONSAI_MONITOR_PORT` | `8889` | HTTP port |
| `BONSAI_MONITOR_BIND` | `127.0.0.1` | Bind address (localhost only by default) |
| `BONSAI_MONITOR_INTERVAL` | `5` | Polling interval in seconds (server re-queries Docker this often, and the page refreshes on the same interval) |
| `BONSAI_MONITOR_DB` | `/opt/bonsai/db/bonsai.db` | Queue DB path *inside* the containers |
| `BONSAI_MONITOR_MATCH` | `^(bonsai[_-])\|([_-]bonsai$)` | Regex *searched* for in each container name |

## Files

- `monitor.py` — the service: a stdlib-only Python HTTP server (page + `/api/state` JSON endpoint)
- `start.sh` — starts it in the background (pidfile: `.monitor.pid`)
- `stop.sh` — stops it (kills the pid from the pidfile, with a `pgrep` fallback)
