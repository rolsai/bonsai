#!/usr/bin/env python3
"""Bonsai v2 listener.

Polls the SQLite event queue. For each pending event it:

1. resolves the agent's GitHub token (GitHub App installation token or PAT),
2. hands the event to the v2 orchestrator (``orchestrator.handle_event``),
   which drives the multi-role agent flow for the subject:
   - issue creation / comments  -> ``dev`` workflow
     (human -> implementer -> tester -> reviewer),
   - pull request events       -> ``review`` workflow (reviewer only);
3. marks the event done/failed.

The entrypoint launches the listener as
``python3 listener.py --watchdog-token <token>``; the token is a
per-container-start marker that ``manage.sh`` matches against so it can
tell the real listener apart from any other process that happens to run
this same script (the agent testing it, a manual command, ...). The
argument itself is ignored.
"""

import json
import os
import sqlite3
import subprocess
import time

import orchestrator

BONSAI_DIR = os.environ.get("BONSAI_DIR", "/opt/bonsai")
DB_PATH = os.environ.get("BONSAI_DB", os.path.join(BONSAI_DIR, "db", "bonsai.db"))

AUTH_MODE = os.environ.get("BONSAI_AUTH_MODE", "app")
POLL_INTERVAL = int(os.environ.get("BONSAI_POLL_INTERVAL", "5"))

COLUMNS = (
    "id, event_name, action, repo_full_name, subject_type, subject_number, "
    "subject_url, comment_id, sender_login, payload, status"
)

# Same schema as enqueue.py; created idempotently so the listener can start
# polling before the first event has been enqueued.
SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at     TEXT    NOT NULL,
    event_name      TEXT    NOT NULL,
    action          TEXT    NOT NULL DEFAULT '',
    repo_full_name  TEXT    NOT NULL,
    subject_type    TEXT,
    subject_number  INTEGER,
    subject_url     TEXT,
    comment_id      INTEGER,
    sender_login    TEXT,
    payload         TEXT    NOT NULL,
    status          TEXT    NOT NULL DEFAULT 'pending'
);
"""


def log(message: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}", flush=True)


def connect() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(SCHEMA)
    conn.row_factory = sqlite3.Row
    return conn


def agent_token() -> str:
    """Return the GitHub token the agent should act with."""
    if AUTH_MODE == "pat":
        token = os.environ.get("BONSAI_AGENT_TOKEN", "")
        if not token:
            log("WARNING: auth mode is 'pat' but BONSAI_AGENT_TOKEN is empty")
        return token
    # GitHub App mode: mint a fresh installation token.
    try:
        out = subprocess.run(
            [
                "python3",
                os.path.join(BONSAI_DIR, "gh_token.py"),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
        log(f"WARNING: could not mint App token: {out.stderr.strip()}")
    except Exception as exc:  # noqa: BLE001
        log(f"WARNING: gh_token.py failed: {exc}")
    return ""


def mark(conn: sqlite3.Connection, event_id: int, status: str) -> None:
    conn.execute("UPDATE events SET status=? WHERE id=?", (status, event_id))
    conn.commit()


def process(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    event_id = row["id"]
    log(f"processing event #{event_id} ({row['event_name']} {row['action']}) for {row['repo_full_name']}")

    payload = json.loads(row["payload"])

    # One agent token per event: used for the git clone/refresh and for all
    # `gh` actions the agents take.
    token = agent_token()
    if not token:
        mark(conn, event_id, "failed")
        log(f"event #{event_id} failed: no agent token available (check auth config)")
        return

    # The orchestrator drives the whole multi-role flow for this subject and
    # returns once the flow is paused (waiting for the human, exchange limit
    # reached) or no outstanding messages remain.
    orchestrator.handle_event(conn, row["event_name"], row["action"], row, payload, token=token)

    mark(conn, event_id, "done")
    log(f"event #{event_id} done")


def main() -> None:
    conn = connect()
    log(f"listener started; polling {DB_PATH} every {POLL_INTERVAL}s")
    while True:
        cur = conn.execute(f"SELECT {COLUMNS} FROM events WHERE status='pending' ORDER BY id LIMIT 1")
        row = cur.fetchone()
        if row is None:
            time.sleep(POLL_INTERVAL)
            continue
        mark(conn, row["id"], "processing")
        try:
            process(conn, row)
        except Exception as exc:  # noqa: BLE001
            log(f"event #{row['id']} error: {exc}")
            mark(conn, row["id"], "failed")


if __name__ == "__main__":
    main()
