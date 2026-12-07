#!/usr/bin/env python3
"""Enqueue a GitHub event into the Bonsai SQLite queue.

The GitHub Actions workflow pipes the event JSON on stdin (the runner
writes the payload to the file at ``$GITHUB_EVENT_PATH`` and the workflow
cats it); ``BONSAI_EVENT_NAME`` carries the triggering event name
(issues, issue_comment, pull_request, ...). One row is appended to the
``events`` table with status ``pending``.

Example events (abridged, real payloads are much larger)::

    # issues / opened  (a new issue)
    {
      "action": "opened",
      "repository": {"full_name": "rolsai/demo"},
      "sender":     {"login": "alice"},
      "issue":      {"number": 7, "title": "Crash on save",
                     "html_url": "https://github.com/rolsai/demo/issues/7"}
    }

    # issue_comment / created  (a new comment on an issue)
    {
      "action": "created",
      "repository": {"full_name": "rolsai/demo"},
      "sender":     {"login": "bob"},
      "issue":      {"number": 7, "html_url": "https://github.com/rolsai/demo/issues/7"},
      "comment":    {"id": 99, "body": "I can reproduce this on macOS.",
                     "html_url": "https://github.com/rolsai/demo/issues/7#issuecomment-99"}
    }

    # pull_request / opened  (a new PR)
    {
      "action": "opened",
      "repository": {"full_name": "rolsai/demo"},
      "sender":     {"login": "alice"},
      "pull_request": {"number": 12, "title": "Fix save crash",
                       "html_url": "https://github.com/rolsai/demo/pull/12",
                       "head": {"sha": "abc123"}, "state": "open"}
    }

    # pull_request_review_comment / created  (an inline review comment)
    {
      "action": "created",
      "repository": {"full_name": "rolsai/demo"},
      "sender":     {"login": "bob"},
      "pull_request": {"number": 12, "html_url": "https://github.com/rolsai/demo/pull/12"},
      "comment":    {"id": 123, "path": "src/save.py", "body": "What about the edge case?",
                     "html_url": "https://github.com/rolsai/demo/pull/12#discussion_r123"}
    }

    # pull_request / closed  (with merged=true when the PR was merged)
    {
      "action": "closed",
      "repository": {"full_name": "rolsai/demo"},
      "sender":     {"login": "alice"},
      "pull_request": {"number": 12, "html_url": "https://github.com/rolsai/demo/pull/12",
                       "state": "closed", "merged": true}
    }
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
