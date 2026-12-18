#!/usr/bin/env python3
"""Bonsai database schema.

Every Python component (``enqueue.py``, ``listener.py``, ``orchestrator.py``,
``send_message.py``) reads and writes the same SQLite file. Keeping the DDL in
one place means the tables cannot drift between the processes that share the
file:

- ``events``          the inbound GitHub event queue (one row per event);
- ``agent_issues``    one row per subject the agent flow is driving
                      (an issue or a PR) and its current state;
- ``agent_messages``  the message backlog between the actors (the human and
                      the agent roles). This is how the roles - and the human -
                      talk to each other;
- ``agent_sessions``  the OpenCode session id per subject + role, so a role's
                      context is resumed across wake-ups.
"""

import sqlite3

SCHEMA = """
-- Inbound GitHub events (written by enqueue.py, consumed by listener.py)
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
    status          TEXT    NOT NULL DEFAULT 'pending'  -- pending|processing|done|failed
);

-- One row per subject the multi-role flow is driving.
CREATE TABLE IF NOT EXISTS agent_issues (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_type    TEXT    NOT NULL,      -- 'issue' | 'pull_request'
    subject_number  INTEGER NOT NULL,
    repo_full_name  TEXT    NOT NULL,
    workflow        TEXT    NOT NULL,      -- 'dev' | 'review'
    state           TEXT    NOT NULL DEFAULT 'active',  -- active|waiting_human|paused|done
    work_branch     TEXT    NOT NULL DEFAULT '',
    exchange_count  INTEGER NOT NULL DEFAULT 0,
    pending_role    TEXT    NOT NULL DEFAULT '',
    last_comment_id INTEGER NOT NULL DEFAULT 0,
    issue_url       TEXT    NOT NULL DEFAULT '',
    issue_title     TEXT    NOT NULL DEFAULT '',
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL,
    UNIQUE (subject_type, subject_number)
);

-- The message backlog: the only channel between actors.
CREATE TABLE IF NOT EXISTS agent_messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_type    TEXT    NOT NULL,
    subject_number  INTEGER NOT NULL,
    sender          TEXT    NOT NULL,
    recipient       TEXT    NOT NULL,
    body            TEXT    NOT NULL,
    thread_id       INTEGER NOT NULL DEFAULT 0,  -- 0 = top level; reply ids link a discussion thread
    status          TEXT    NOT NULL DEFAULT 'pending',  -- pending|consumed
    created_at      TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_messages_subject
    ON agent_messages (subject_type, subject_number, status);

-- OpenCode session ids so a role's context resumes across wake-ups.
CREATE TABLE IF NOT EXISTS agent_sessions (
    subject_type  TEXT    NOT NULL,
    subject_number INTEGER NOT NULL,
    role          TEXT    NOT NULL,
    session_id    TEXT    NOT NULL,
    PRIMARY KEY (subject_type, subject_number, role)
);
"""


def init(conn: sqlite3.Connection) -> None:
    """Create any missing tables (idempotent) and enable Row access."""
    conn.executescript(SCHEMA)
    conn.row_factory = sqlite3.Row
