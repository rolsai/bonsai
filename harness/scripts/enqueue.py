#!/usr/bin/env python3
"""Enqueue a GitHub event into the Bonsai SQLite queue.

The GitHub Actions workflow pipes the event JSON (via ``toJSON(event)``) on
stdin; ``BONSAI_EVENT_NAME`` carries the triggering event name (issues,
issue_comment, pull_request, ...). One row is appended to the ``events``
table with status ``pending``.
"""

import json
import os
import sqlite3
import sys
from datetime import datetime, timezone

DB_PATH = os.environ.get("BONSAI_DB", "/opt/bonsai/db/bonsai.db")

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


def _connect():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(SCHEMA)
    return conn


def main() -> int:
    raw = sys.stdin.read()
    try:
        event = json.loads(raw)
    except json.JSONDecodeError as exc:
        print(f"enqueue: invalid event JSON: {exc}", file=sys.stderr)
        return 1

    event_name = os.environ.get("BONSAI_EVENT_NAME", "unknown")
    repo = event.get("repository") or {}
    repo_full_name = repo.get("full_name", "")
    action = event.get("action", "") or ""
    sender = (event.get("sender") or {}).get("login", "") or ""

    issue = event.get("issue") or {}
    pull = event.get("pull_request") or {}
    comment = event.get("comment") or event.get("review") or {}

    subject_type = None
    subject_number = None
    subject_url = None
    if pull:
        subject_type = "pull_request"
        subject_number = pull.get("number")
        subject_url = pull.get("html_url")
    elif issue:
        subject_type = "issue"
        subject_number = issue.get("number")
        subject_url = issue.get("html_url")

    comment_id = comment.get("id") if comment else None

    conn = _connect()
    try:
        cur = conn.execute(
            """
            INSERT INTO events (
                received_at, event_name, action, repo_full_name,
                subject_type, subject_number, subject_url, comment_id,
                sender_login, payload, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
            """,
            (
                datetime.now(timezone.utc).isoformat(),
                event_name,
                action,
                repo_full_name,
                subject_type,
                subject_number,
                subject_url,
                comment_id,
                sender,
                raw,
            ),
        )
        conn.commit()
        print(
            f"enqueued event #{cur.lastrowid} "
            f"{event_name}/{action or '-'} for {repo_full_name}"
        )
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
