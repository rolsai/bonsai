#!/usr/bin/env python3
"""Bonsai orchestrator.

The orchestrator is a long-running daemon. It watches the agent message
database (``agent_messages``) and, for every subject that has an outstanding
message, drives the multi-role agent flow:

- one **subject** (an issue or a PR) is a unit of work. Each subject gets its
  own repository folder, so all of its roles work in the same checkout.
- roles wake up in priority order (implementer > tester > reviewer); one
  wake-up consumes *all* of that role's outstanding messages.
- waking a role = one ``opencode run`` in the subject's checkout, resuming
  the role's OpenCode session (keyed by subject + role).
- roles never post to GitHub directly: they write a message to the database
  with ``send_message.py``. The orchestrator relays that message as a tagged
  comment on the subject (``[bonsai to:<recipient>] ...``) so the whole
  discussion is visible to the human, then hands it to the right actor.
  Human-originated messages (already visible on GitHub) are not re-posted.
- a message for the human is posted and the flow pauses until the human
  replies on the subject.
- role-to-role discussion is bounded (3 exchanges per cycle by default);
  beyond that the orchestrator posts an intervention request to the human.
- multiple subjects are independent: the daemon runs one flow at a time per
  subject, so two issues can be handled at the same time.

Workflows:

- ``dev``    human -> implementer -> tester -> reviewer   (issue subjects)
- ``review`` human -> reviewer                            (PR subjects)

The listener no longer drives flows; it only writes human-originated
messages into ``agent_messages`` (via :func:`enqueue_inbound`). This module
is started as a daemon by ``entrypoint.sh``.
"""

import os
import sqlite3
import subprocess
import sys
import threading
import time
import json
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import schema    # noqa: E402
import gitutil   # noqa: E402

BONSAI_DIR = os.environ.get("BONSAI_DIR", "/opt/bonsai")
DB_PATH = os.environ.get("BONSAI_DB", os.path.join(BONSAI_DIR, "db", "bonsai.db"))
LOG_DIR = os.environ.get("BONSAI_LOGS", os.path.join(BONSAI_DIR, "logs"))

AUTH_MODE = os.environ.get("BONSAI_AUTH_MODE", "app")
OPENCODE_BIN = os.environ.get("BONSAI_OPENCODE", "opencode")
GH_BIN = os.environ.get("BONSAI_GH", "gh")
RUN_TIMEOUT = int(os.environ.get("BONSAI_RUN_TIMEOUT", "1800"))
POLL_INTERVAL = int(os.environ.get("BONSAI_POLL_INTERVAL", "5"))

# Role wake-up priority: who to run next when several roles have outstanding
# messages. "human" is listed first but is never woken (a message for the
# human always ends the loop: it is posted and the flow pauses).
PRIORITY = ("human", "implementer", "tester", "reviewer")
ALL_ROLES = ("implementer", "tester", "reviewer")
ROLE_ORDER = {"implementer": 0, "tester": 1, "reviewer": 2}

# Workflow definitions: the order of roles for a subject type.
WORKFLOWS = {
    "dev": ("implementer", "tester", "reviewer"),
    "review": ("reviewer",),
}

# Maximum role-to-role messages per cycle before the human is asked to
# intervene. The two canonical forward hand-offs of the pipeline
# (implementer -> tester, tester -> reviewer) never count; every other
# role-to-role message does.
MAX_AGENT_EXCHANGES = 3
FORWARD_HANDOFFS = {("implementer", "tester"), ("tester", "reviewer")}


def log(message: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [orchestrator] {message}", flush=True)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def connect() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    schema.init(conn)
    return conn


# ---------------------------------------------------------------------------
# GitHub helpers
# ---------------------------------------------------------------------------

def agent_token() -> str:
    """Return the GitHub token the agents should act with."""
    if AUTH_MODE == "pat":
        token = os.environ.get("BONSAI_AGENT_TOKEN", "")
        if not token:
            log("WARNING: auth mode is 'pat' but BONSAI_AGENT_TOKEN is empty")
        return token
    try:
        out = subprocess.run(
            ["python3", os.path.join(BONSAI_DIR, "gh_token.py")],
            capture_output=True, text=True, timeout=60,
        )
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
        log(f"WARNING: could not mint App token: {out.stderr.strip()}")
    except Exception as exc:  # noqa: BLE001
        log(f"WARNING: gh_token.py failed: {exc}")
    return ""


def gh_api(env: dict, endpoint: str) -> str:
    """Call the GitHub REST API via `gh api`; return the raw JSON body."""
    out = subprocess.run(
        [GH_BIN, "api", endpoint],
        capture_output=True, text=True, env=env, timeout=60,
    )
    if out.returncode != 0:
        raise RuntimeError(f"gh api {endpoint} failed: {out.stderr.strip()}")
    return out.stdout


def gh_post_comment(env: dict, repo: str, number: int, body: str) -> None:
    out = subprocess.run(
        [GH_BIN, "api", "-f", "body=" + body,
         f"repos/{repo}/issues/{number}/comments"],
        capture_output=True, text=True, env=env, timeout=60,
    )
    if out.returncode != 0:
        raise RuntimeError(f"failed to comment on #{number}: {out.stderr.strip()}")


def get_agent_login(env: dict) -> str:
    return json.loads(gh_api(env, "user")).get("login", "")


# ---------------------------------------------------------------------------
# Message backlog (the flow's database)
# ---------------------------------------------------------------------------

def ensure_subject(conn, subject_type, number, repo, workflow, url="", title=""):
    """Return the agent_issues row for a subject, creating it if needed.

    Re-encountering a subject (a new comment resuming a paused flow) resets
    it to 'active' and clears the exchange budget for the new cycle.
    """
    row = conn.execute(
        "SELECT * FROM agent_issues WHERE subject_type=? AND subject_number=?",
        (subject_type, number),
    ).fetchone()
    if row is None:
        conn.execute(
            """INSERT INTO agent_issues (subject_type, subject_number,
                repo_full_name, workflow, issue_url, issue_title,
                created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?)""",
            (subject_type, number, repo, workflow, url, title, now_iso(), now_iso()),
        )
    else:
        conn.execute(
            "UPDATE agent_issues SET state='active', exchange_count=0, updated_at=? "
            "WHERE subject_type=? AND subject_number=?",
            (now_iso(), subject_type, number),
        )
    conn.commit()
    return conn.execute(
        "SELECT * FROM agent_issues WHERE subject_type=? AND subject_number=?",
        (subject_type, number),
    ).fetchone()


def add_message(conn, subject_type, number, sender, recipient, body, thread_id=0):
    cur = conn.execute(
        """INSERT INTO agent_messages
           (subject_type, subject_number, sender, recipient, body, thread_id, created_at)
           VALUES (?,?,?,?,?,?,?)""",
        (subject_type, number, sender, recipient, body, thread_id, now_iso()),
    )
    conn.commit()
    log(f"  message {cur.lastrowid}: {sender} -> {recipient} ({subject_type} #{number})")
    return cur.lastrowid


def pending_messages(conn, subject_type, number):
    return conn.execute(
        """SELECT * FROM agent_messages
           WHERE subject_type=? AND subject_number=? AND status='pending'
           ORDER BY id""",
        (subject_type, number),
    ).fetchall()


def consume(rows, conn):
    if not rows:
        return
    conn.executemany("UPDATE agent_messages SET status='consumed' WHERE id=?",
                     [(r["id"],) for r in rows])
    conn.commit()


def set_state(conn, subject_type, number, state):
    conn.execute(
        "UPDATE agent_issues SET state=?, updated_at=? WHERE subject_type=? AND subject_number=?",
        (state, now_iso(), subject_type, number),
    )
    conn.commit()


def last_role_to_human(conn, st, number):
    """The role that most recently messaged the human (for reply routing)."""
    row = conn.execute(
        "SELECT sender FROM agent_messages "
        "WHERE subject_type=? AND subject_number=? AND recipient='human' "
        "ORDER BY id DESC LIMIT 1",
        (st, number),
    ).fetchone()
    if row and row["sender"] in ALL_ROLES:
        return row["sender"]
    return None


# ---------------------------------------------------------------------------
# Agent wake-up
# ---------------------------------------------------------------------------

def build_prompt(repo, subject_type, number, url, title, role, messages,
                 workdir, trigger=""):
    kind = "issue" if subject_type == "issue" else "pull request"
    lines = [
        f"You are an autonomous agent working in the GitHub repository {repo}.",
        "",
        f"Your role: {role}. Start by reading AGENTS.md at the repository root,",
        "then the shared guidance (bonsai/agents/common.md) and your role file",
        f"(bonsai/agents/{role}.md), and follow them.",
        "",
        f"Subject: {kind} #{number} — {url}",
    ]
    if title:
        lines.append(f"Title: {title}")
    if trigger:
        lines.append(f"Trigger: {trigger}")
    lines.append("")
    lines.append(
        f"Working directory: {workdir}"
    )
    lines.append(
        "This is the repository folder for this subject. All of your git and "
        "code work happens here; every role of this subject shares this folder."
    )
    lines.append("")
    lines.append("Outstanding messages addressed to you — handle ALL of them in this run:")
    for i, m in enumerate(messages, 1):
        thread = f" (re: message #{m['thread_id']})" if m["thread_id"] else ""
        lines.append(f"  {i}. [from {m['sender']}]{thread} {m['body']}")
    lines += [
        "",
        "To send a message (to another role or to the human) run:",
        f"  python3 {os.path.join(BONSAI_DIR, 'send_message.py')} {subject_type} {number} "
        f"--from {role} --to <recipient> --body \"<message>\" [--reply-to <message-id>]",
        "The orchestrator relays your messages on the subject and wakes the next role.",
        "",
        "A GitHub token is configured in your environment. Use the `gh` CLI for all GitHub actions.",
        "GitHub comments on the subject are the only interface with the human and other roles.",
        "When you are done, stop. Do not start new work beyond your role.",
    ]
    return "\n".join(lines)


def run_agent(env, workdir, role, prompt, session_id=None):
    """Run one agent wake-up; return (session_id, returncode)."""
    args = [OPENCODE_BIN, "run", "--format", "json"]
    if session_id:
        args += ["--session", session_id]
    args.append(prompt)

    os.makedirs(LOG_DIR, exist_ok=True)
    log_file = os.path.join(
        LOG_DIR, f"flow-{os.path.basename(workdir)}-{role}-{int(time.time())}.log"
    )

    with open(log_file, "w", encoding="utf-8") as fh:
        fh.write(
            f"=== Bonsai agent run: role={role} ===\n--- prompt ---\n{prompt}\n\n--- output ---\n"
        )
        fh.flush()
        try:
            proc = subprocess.run(
                args, cwd=workdir, env=env,
                stdout=fh, stderr=subprocess.STDOUT,
                timeout=RUN_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            fh.write(f"\n=== TIMEOUT after {RUN_TIMEOUT}s ===\n")
            log(f"agent {role} timed out after {RUN_TIMEOUT}s; see {log_file}")
            return session_id, -1

        # The log file contains JSON lines; scan it for the session id.
        fh.flush()
        fh.seek(0)
        for line in fh:
            try:
                event = json.loads(line)
            except Exception:
                continue
            if "sessionID" in event:
                return event["sessionID"], proc.returncode
        return session_id, proc.returncode


# ---------------------------------------------------------------------------
# The flow loop (one subject)
# ---------------------------------------------------------------------------

def run_flow(conn, st, number, repo, token):
    """Loop the flow for one subject until it needs a human or runs dry."""
    row = conn.execute(
        "SELECT * FROM agent_issues WHERE subject_type=? AND subject_number=?",
        (st, number),
    ).fetchone()
    if row is None:
        log(f"no agent_issues row for {st} #{number}; cannot run flow")
        return

    env = os.environ.copy()
    env["GH_TOKEN"] = token
    env["GITHUB_TOKEN"] = token
    agent_login = get_agent_login(env)
    log(f"flow for {st} #{number} starting (workflow={row['workflow']})")

    while True:
        pend = pending_messages(conn, st, number)
        if not pend:
            log(f"flow for {st} #{number}: no outstanding messages, pausing")
            set_state(conn, st, number, "paused")
            break

        human_msgs = [m for m in pend if m["recipient"] == "human"]

        # Relay agent-originated messages to GitHub so the whole discussion
        # is visible. Human-originated messages are already on GitHub.
        for m in pend:
            if m["sender"] != "human":
                body = f"[bonsai to:{m['recipient']}] {m['body']}"
                try:
                    gh_post_comment(env, repo, number, body)
                    log(f"  relayed message {m['id']} to GitHub: "
                        f"{m['sender']} -> {m['recipient']}")
                except Exception as exc:
                    log(f"  WARNING: could not relay message {m['id']}: {exc}")

        consume(pend, conn)

        if human_msgs:
            set_state(conn, st, number, "waiting_human")
            log(f"flow for {st} #{number}: waiting for human reply")
            break

        # Highest-priority agent role with outstanding messages.
        role = None
        for r in PRIORITY[1:]:
            if any(m["recipient"] == r for m in pend):
                role = r
                break
        if role is None:
            # Only unexpected recipients remain; relay to the human.
            for m in pend:
                body = f"[bonsai to:human] {m['body']}"
                gh_post_comment(env, repo, number, body)
            set_state(conn, st, number, "waiting_human")
            break

        msgs = [m for m in pend if m["recipient"] == role]

        # Bounded role-to-role discussion.
        exchanges = sum(
            1 for m in msgs
            if m["sender"] in ROLE_ORDER and m["recipient"] in ROLE_ORDER
            and (m["sender"], m["recipient"]) not in FORWARD_HANDOFFS
        )
        if exchanges:
            conn.execute(
                "UPDATE agent_issues SET exchange_count = exchange_count + ?, updated_at=? "
                "WHERE subject_type=? AND subject_number=?",
                (exchanges, now_iso(), st, number),
            )
            conn.commit()
            count = conn.execute(
                "SELECT exchange_count FROM agent_issues WHERE subject_type=? AND subject_number=?",
                (st, number),
            ).fetchone()[0]
            if count > MAX_AGENT_EXCHANGES:
                conn.execute(
                    "UPDATE agent_issues SET pending_role=? WHERE subject_type=? AND subject_number=?",
                    (role, st, number),
                )
                conn.commit()
                try:
                    gh_post_comment(
                        env, repo, number,
                        "Bonsai orchestrator: the role discussion on this subject reached "
                        f"its limit of {MAX_AGENT_EXCHANGES} exchanges without a resolution. "
                        "Please reply here to take over.",
                    )
                except Exception as exc:
                    log(f"  WARNING: could not post intervention comment: {exc}")
                set_state(conn, st, number, "waiting_human")
                log(f"flow for {st} #{number}: exchange limit reached, human intervention requested")
                break

        row = conn.execute(
            "SELECT * FROM agent_issues WHERE subject_type=? AND subject_number=?",
            (st, number),
        ).fetchone()
        workdir = gitutil.ensure_checkout(
            token, repo, st, number, row["work_branch"],
            pr_number=number if st == "pull_request" else None,
        )

        sess = conn.execute(
            "SELECT session_id FROM agent_sessions "
            "WHERE subject_type=? AND subject_number=? AND role=?",
            (st, number, role),
        ).fetchone()
        session_id = sess["session_id"] if sess else None

        trigger = _trigger_for(st, number)
        prompt = build_prompt(
            repo, st, number, row["issue_url"], row["issue_title"], role, msgs,
            workdir, trigger,
        )
        log(f"waking {role} for {st} #{number} ({len(msgs)} message(s), "
            f"session={'resume ' + session_id if session_id else 'new'})")

        new_sid, rc = run_agent(env, workdir, role, prompt, session_id)
        if new_sid:
            conn.execute(
                """INSERT INTO agent_sessions (subject_type, subject_number, role, session_id)
                   VALUES (?,?,?,?)
                   ON CONFLICT(subject_type, subject_number, role)
                   DO UPDATE SET session_id=excluded.session_id""",
                (st, number, role, new_sid),
            )
            conn.commit()
        if rc == 0:
            # The role that was blocked by the exchange limit has been woken with
            # the human's decision; it is no longer pending.
            conn.execute(
                "UPDATE agent_issues SET pending_role='' WHERE subject_type=? AND subject_number=?",
                (st, number),
            )
            conn.commit()
        if rc != 0:
            log(f"agent {role} exited with code {rc}")
        if rc in (0, -1) and new_sid is None and session_id is None:
            log("WARNING: could not capture session id")

        # Detect the work branch the agent created/used (issue subjects).
        if st == "issue":
            branch = gitutil.detect_work_branch(workdir)
            if branch and branch != row["work_branch"]:
                conn.execute(
                    "UPDATE agent_issues SET work_branch=?, updated_at=? "
                    "WHERE subject_type=? AND subject_number=?",
                    (branch, now_iso(), st, number),
                )
                conn.commit()
    log(f"flow for {st} #{number} finished")


def _trigger_for(st, number):
    if st == "issue":
        return f"Trigger: a new issue #{number} was created; this is the start of the development flow."
    return f"Trigger: a new pull request #{number} event; review it."


# ---------------------------------------------------------------------------
# Inbound event routing (called by the listener)
# ---------------------------------------------------------------------------

def _truncate(text, limit=1000):
    text = text or ""
    return text if len(text) <= limit else text[:limit] + "..."


def enqueue_inbound(conn, event_name, action, row, payload):
    """Translate one enqueued GitHub event into a human-originated message.

    Does NOT run the flow - the orchestrator daemon picks the message up and
    starts driving the flow for the subject.
    Returns True if a message was written, False if the event is not routed.
    """
    repo = row["repo_full_name"]
    number = row["subject_number"]
    st = row["subject_type"]

    if event_name == "issues" and action in ("opened", "reopened") and st == "issue":
        issue = payload.get("issue") or {}
        ensure_subject(
            conn, "issue", number, repo, "dev",
            url=issue.get("html_url", row["subject_url"] or ""),
            title=issue.get("title", ""),
        )
        add_message(
            conn, "issue", number, "human", "implementer",
            f"{issue.get('title', '')}\n{_truncate(issue.get('body', ''))}",
        )
        return True

    if event_name in ("issue_comment", "pull_request_review_comment") and action == "created":
        comment = payload.get("comment") or {}
        comment_id = comment.get("id") or 0
        # Skip if we have already processed this exact comment (e.g. replay).
        existing = conn.execute(
            "SELECT last_comment_id FROM agent_issues "
            "WHERE subject_type=? AND subject_number=?",
            (st, number),
        ).fetchone()
        if existing and comment_id and comment_id <= existing["last_comment_id"]:
            log(f"skipping duplicate comment {comment_id} on {st} #{number}")
            return False

        if st == "pull_request":
            ensure_subject(conn, "pull_request", number, repo, "review",
                           url=row["subject_url"] or "", title="")
            add_message(conn, "pull_request", number, "human", "reviewer",
                        comment.get("body", ""))
        else:
            issue_row = ensure_subject(conn, "issue", number, repo, "dev",
                                      url=row["subject_url"] or "", title="")
            recipient = last_role_to_human(conn, "issue", number) \
                or (issue_row["pending_role"] if issue_row["pending_role"] in ALL_ROLES else "") \
                or WORKFLOWS["dev"][0]
            add_message(conn, "issue", number, "human", recipient,
                        comment.get("body", ""))
        if comment_id:
            conn.execute(
                "UPDATE agent_issues SET last_comment_id=? "
                "WHERE subject_type=? AND subject_number=? "
                "AND (? > last_comment_id)",
                (comment_id, st, number, comment_id),
            )
            conn.commit()
        return True

    if event_name == "pull_request" and action in ("opened", "reopened", "ready_for_review", "closed") and st == "pull_request":
        pull = payload.get("pull_request") or {}
        ensure_subject(
            conn, "pull_request", number, repo, "review",
            url=pull.get("html_url", row["subject_url"] or ""),
            title=pull.get("title", ""),
        )
        detail = "merged" if pull.get("merged") else "closed without merging" if action == "closed" else ""
        add_message(
            conn, "pull_request", number, "human", "reviewer",
            f"Pull request {action}{(' ' + detail) if detail else ''}: {pull.get('title', '')}\n{_truncate(pull.get('body', ''))}",
        )
        return True

    log(f"event {event_name}/{action} ({st}) is not routed; skipping")
    return False


# ---------------------------------------------------------------------------
# Daemon loop
# ---------------------------------------------------------------------------

_running_subjects = set()
_running_lock = threading.Lock()


def _run_flow_safe(st, number):
    """Thread target: run the flow for one subject with its own DB connection."""
    try:
        conn = connect()
        issue_row = conn.execute(
            "SELECT * FROM agent_issues WHERE subject_type=? AND subject_number=?",
            (st, number),
        ).fetchone()
        if issue_row is None:
            return
        token = agent_token()
        if not token:
            log(f"WARNING: no token available; cannot start flow for {st} #{number}")
            return
        run_flow(conn, st, number, issue_row["repo_full_name"], token)
        conn.close()
    except Exception as exc:  # noqa: BLE001
        log(f"ERROR: flow for {st} #{number} crashed: {exc}")
    finally:
        with _running_lock:
            _running_subjects.discard((st, number))


def daemon_main() -> None:
    log(f"orchestrator daemon started; polling {DB_PATH} every {POLL_INTERVAL}s")
    conn = connect()
    while True:
        subjects = conn.execute(
            "SELECT DISTINCT subject_type, subject_number "
            "FROM agent_messages WHERE status='pending'"
        ).fetchall()
        for s in subjects:
            key = (s["subject_type"], s["subject_number"])
            if key in _running_subjects:
                continue
            log(f"spawning flow for {s['subject_type']} #{s['subject_number']}")
            with _running_lock:
                if key in _running_subjects:
                    continue
                _running_subjects.add(key)
            threading.Thread(
                target=_run_flow_safe, args=key, daemon=True
            ).start()
        time.sleep(POLL_INTERVAL)


def main() -> None:
    # The entrypoint launches the daemon as
    # ``python3 orchestrator.py --orchestrator-token <token>``; the token is a
    # per-container-start marker that ``manage.sh`` matches against so it can
    # tell the real orchestrator apart from any other process that happens to
    # run this same script. The argument itself is ignored.
    import argparse
    parser = argparse.ArgumentParser(description="Bonsai orchestrator daemon")
    parser.add_argument("--orchestrator-token", default="",
                        help="per-startup token (identifies this process to manage.sh); ignored otherwise")
    parser.parse_args()

    daemon_main()


if __name__ == "__main__":
    main()
