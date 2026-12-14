#!/usr/bin/env python3
"""Bonsai listener.

Polls the SQLite event queue. For each pending event it translates it into a
human-originated message in the agent message database
(``orchestrator.enqueue_inbound``) and marks the event done/failed.

The listener does **not** drive the agent flow itself. It only writes the
message; the orchestrator daemon (a separate long-running process) picks the
message up and starts driving the flow for the subject. Decoupling the two
means several subjects can be handled at the same time, and the listener
stays thin.

The entrypoint launches the listener as
``python3 listener.py --watchdog-token <token>``; the token is a
per-container-start marker that ``manage.sh`` matches against so it can
tell the real listener apart from any other process that happens to run
this same script (a manual command, a test script, ...). The argument
itself is ignored.
"""

import argparse
import json
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import orchestrator  # noqa: E402
import schema        # noqa: E402

BONSAI_DIR = os.environ.get("BONSAI_DIR", "/opt/bonsai")
DB_PATH = os.environ.get("BONSAI_DB", os.path.join(BONSAI_DIR, "db", "bonsai.db"))

POLL_INTERVAL = int(os.environ.get("BONSAI_POLL_INTERVAL", "5"))

COLUMNS = (
    "id, event_name, action, repo_full_name, subject_type, subject_number, "
    "subject_url, comment_id, sender_login, payload, status"
)


def log(message: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [listener] {message}", flush=True)


def connect() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    schema.init(conn)
    return conn


def mark(conn: sqlite3.Connection, event_id: int, status: str) -> None:
    conn.execute("UPDATE events SET status=? WHERE id=?", (status, event_id))
    conn.commit()


def process(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    event_id = row["id"]
    log(f"processing event #{event_id} ({row['event_name']} {row['action']}) for {row['repo_full_name']}")

    payload = json.loads(row["payload"])
    orchestrator.enqueue_inbound(conn, row["event_name"], row["action"], row, payload)

    mark(conn, event_id, "done")
    log(f"event #{event_id} done (message handed to the orchestrator)")


def main() -> None:
    parser = argparse.ArgumentParser(description="Bonsai listener")
    parser.add_argument("--watchdog-token", default="",
                        help="per-startup token (identifies this process to manage.sh); ignored otherwise")
    parser.parse_args()

    conn = connect()
    log(f"listener started; polling {DB_PATH} every {POLL_INTERVAL}s")
    while True:
        cur = conn.execute(
            f"SELECT {COLUMNS} FROM events WHERE status='pending' ORDER BY id LIMIT 1"
        )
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
