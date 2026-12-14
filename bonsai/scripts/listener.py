#!/usr/bin/env python3
"""Bonsai listener.

Polls the SQLite event queue. For each pending event it:

1. resolves the agent's GitHub token (GitHub App installation token or PAT),
2. clones or refreshes the target repository under ``/opt/bonsai/work``,
   checking out the PR head for pull request events,
3. runs ``opencode run "<prompt>"`` in the checkout, letting the agent
   decide what to do and act on GitHub via the ``gh`` CLI,
4. marks the event done/failed and writes the transcript to
   ``/opt/bonsai/logs/event-<id>.log``.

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

BONSAI_DIR = os.environ.get("BONSAI_DIR", "/opt/bonsai")
DB_PATH = os.environ.get("BONSAI_DB", os.path.join(BONSAI_DIR, "db", "bonsai.db"))
WORK_ROOT = os.environ.get("BONSAI_WORK", os.path.join(BONSAI_DIR, "work"))
LOG_DIR = os.environ.get("BONSAI_LOGS", os.path.join(BONSAI_DIR, "logs"))

AUTH_MODE = os.environ.get("BONSAI_AUTH_MODE", "app")
OPENCODE_BIN = os.environ.get("BONSAI_OPENCODE", "opencode")
POLL_INTERVAL = int(os.environ.get("BONSAI_POLL_INTERVAL", "5"))
RUN_TIMEOUT = int(os.environ.get("BONSAI_RUN_TIMEOUT", "1800"))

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


def git(args, cwd=None, check=True):
    """Run a git command with captured output; keeps each call to one line."""
    return subprocess.run(
        ["git", *args], cwd=cwd, check=check, capture_output=True, text=True,
    )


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


def ensure_checkout(repo_full_name: str, pr_number, token: str) -> str:
    """Clone or refresh the repository; return its local path."""
    owner, name = repo_full_name.split("/", 1)
    path = os.path.join(WORK_ROOT, owner, name)
    # Always rewrite the remote with the fresh App token. This prevents a
    # stale credential (e.g. a user PAT left in the URL of an earlier clone)
    # from ever being picked up by the agent.
    url = f"https://x-access-token:{token}@github.com/{owner}/{name}.git"

    if not os.path.isdir(os.path.join(path, ".git")):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        git(["clone", "--quiet", url, path])
        log(f"cloned {repo_full_name} -> {path}")
    else:
        git(["-C", path, "remote", "set-url", "origin", url])
        git(["-C", path, "fetch", "--all", "--prune"])
        # Reset to the remote default branch so the agent starts clean.
        default_ref = git(["-C", path, "symbolic-ref", "refs/remotes/origin/HEAD"], check=False).stdout.strip()
        if default_ref:
            short = default_ref.rsplit("origin/", 1)[-1]
            git(["-C", path, "reset", "--hard", short])
            git(["-C", path, "clean", "-fd"])

    # For PR events, also check out the PR head so the agent can see the diff.
    if pr_number is not None:
        try:
            git(["-C", path, "fetch", "origin", f"+refs/pull/{pr_number}/head:pr-{pr_number}"])
            git(["-C", path, "checkout", f"pr-{pr_number}"])
            log(f"checked out PR #{pr_number} head in {path}")
        except subprocess.CalledProcessError as exc:
            log(f"could not check out PR #{pr_number} ({exc}); continuing on default branch")
    return path


def build_prompt(row: sqlite3.Row, payload: dict) -> str:
    lines = [
        f"You are an autonomous agent working in the GitHub repository {row['repo_full_name']}.",
        "",
        "New GitHub event:",
        f"- Event: {row['event_name']} ({row['action']})",
        f"- Subject: {row['subject_type'] or 'unknown'} #{row['subject_number'] or '-'} — {row['subject_url'] or ''}",
        f"- By: {row['sender_login']}",
    ]

    # Attach the comment/review body when the event carries one.
    comment = payload.get("comment") or {}
    review = payload.get("review") or {}
    body = comment.get("body") or review.get("body")
    if body:
        lines.append("- Comment/Review text:")
        lines.append(body)

    # For PR events, note merge status when relevant.
    pull = payload.get("pull_request") or {}
    if pull:
        if pull.get("merged"):
            lines.append("- This PR was merged.")
        elif pull.get("state") == "closed":
            lines.append("- This PR was closed without merging.")

    lines += [
        "",
        "You have full read/write access to the code in the current working directory.",
        "Decide what, if anything, should happen next, and take the actions you think are right:",
        "- post a comment on the issue/PR to reply, explain, or ask a question",
        "- create, update, close, or reopen issues and pull requests",
        "- implement code changes: commit on a new branch, push it, and open a PR",
        "- review a PR, or simply do nothing if the event needs no response",
        "",
        "Use the `gh` CLI for all GitHub actions; a token is already configured in the environment.",
        "GitHub comments are the ONLY interface with the human user.",
        "If you are unsure what the user wants, ask one short, concrete clarifying question in a comment instead of guessing.",
        "Be concise. Do not spam. If nothing needs to be done, say nothing and finish.",
    ]
    return "\n".join(lines)


def mark(conn: sqlite3.Connection, event_id: int, status: str) -> None:
    conn.execute("UPDATE events SET status=? WHERE id=?", (status, event_id))
    conn.commit()


def process(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    event_id = row["id"]
    log(f"processing event #{event_id} ({row['event_name']} {row['action']}) for {row['repo_full_name']}")

    payload = json.loads(row["payload"])
    pr_number = row["subject_number"] if row["subject_type"] == "pull_request" else None

    # One agent token per event: used for the git clone/refresh and for all
    # `gh` actions the agent takes.
    token = agent_token()
    if not token:
        mark(conn, event_id, "failed")
        log(f"event #{event_id} failed: no agent token available (check auth config)")
        return

    workdir = ensure_checkout(row["repo_full_name"], pr_number, token)
    prompt = build_prompt(row, payload)

    os.makedirs(LOG_DIR, exist_ok=True)
    log_file = os.path.join(LOG_DIR, f"event-{event_id}.log")

    env = os.environ.copy()
    env["GH_TOKEN"] = token
    env["GITHUB_TOKEN"] = token

    with open(log_file, "w", encoding="utf-8") as fh:
        fh.write(f"=== Bonsai agent run for event #{event_id} ===\n")
        fh.write(f"--- prompt ---\n{prompt}\n\n--- opencode output ---\n")
        fh.flush()
        try:
            proc = subprocess.run(
                [OPENCODE_BIN, "run", prompt],
                cwd=workdir,
                env=env,
                stdout=fh,
                stderr=subprocess.STDOUT,
                timeout=RUN_TIMEOUT,
            )
            fh.write(f"\n=== opencode exit code: {proc.returncode} ===\n")
            if proc.returncode == 0:
                mark(conn, event_id, "done")
                log(f"event #{event_id} done")
            else:
                mark(conn, event_id, "failed")
                log(f"event #{event_id} failed (exit {proc.returncode}); see {log_file}")
        except subprocess.TimeoutExpired:
            mark(conn, event_id, "failed")
            log(f"event #{event_id} timed out after {RUN_TIMEOUT}s; see {log_file}")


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
