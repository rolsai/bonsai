#!/usr/bin/env python3
"""Bonsai v2 orchestrator.

Drives the multi-role agent flow for one GitHub subject (issue or PR):

- a SQLite database (same file as the v1 event queue) holds, per subject,
  the message backlog between the actors: ``human``, ``implementer``,
  ``tester``, ``reviewer``;
- the orchestrator loops: it wakes the actor that has an outstanding
  message, highest priority first (human > implementer > tester > reviewer);
  one wake-up consumes *all* of that actor's outstanding messages;
- waking an actor = one ``opencode run`` of that role in a repo checkout,
  resuming the role's persistent session keyed by subject;
- actors communicate only through comments on the subject: a comment tagged
  ``[bonsai to:<role>]`` becomes a message for that role; an untagged
  comment is a message for the human (and the flow pauses until the human
  replies);
- role-to-role discussion is bounded (default 3 exchanges per cycle);
  beyond that the orchestrator asks the human to intervene;
- the flow ends for now when no outstanding message remains.

Built-in workflows:

- ``dev``    human -> implementer -> tester -> reviewer   (issue subjects)
- ``review`` human -> reviewer                            (PR subjects)

The listener calls :func:`handle_event` for every event it routes through
v2. The script can also run standalone: it reads one GitHub event payload
(the same JSON the workflow enqueues) on stdin.
"""

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone

BONSAI_DIR = os.environ.get("BONSAI_DIR", "/opt/bonsai")
DB_PATH = os.environ.get("BONSAI_DB", os.path.join(BONSAI_DIR, "db", "bonsai.db"))
WORK_ROOT = os.environ.get("BONSAI_WORK", os.path.join(BONSAI_DIR, "work"))
LOG_DIR = os.environ.get("BONSAI_LOGS", os.path.join(BONSAI_DIR, "logs"))

AUTH_MODE = os.environ.get("BONSAI_AUTH_MODE", "app")
OPENCODE_BIN = os.environ.get("BONSAI_OPENCODE", "opencode")
GH_BIN = os.environ.get("BONSAI_GH", "gh")
RUN_TIMEOUT = int(os.environ.get("BONSAI_RUN_TIMEOUT", "1800"))

# Role priority for wake-ups: who to run next when several actors have
# outstanding messages. "human" is first because a message for the human
# always ends the loop (it is posted and the flow pauses).
PRIORITY = ("human", "implementer", "tester", "reviewer")

# Multi-agent workflow definitions: the order of roles for a subject type.
WORKFLOWS = {
    "dev": ("implementer", "tester", "reviewer"),
    "review": ("reviewer",),
}

# Maximum role-to-role messages per cycle before the human is asked to
# intervene (the issue asks for "three iterations" of back-and-forth).
# The two canonical forward hand-offs of the pipeline (implementer -> tester,
# tester -> reviewer) never count; every other role-to-role message does.
MAX_AGENT_EXCHANGES = 3

ROLE_ORDER = {"implementer": 0, "tester": 1, "reviewer": 2}
FORWARD_HANDOFFS = {("implementer", "tester"), ("tester", "reviewer")}

# `[bonsai to:implementer] ...` at the start of a comment => message for
# that role. Anything else is a message for the human.
TAG_RE = re.compile(r"^\[bonsai to:(\w+)\]\s*(.*)$", re.DOTALL)

SCHEMA = """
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
CREATE TABLE IF NOT EXISTS agent_messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_type    TEXT    NOT NULL,
    subject_number  INTEGER NOT NULL,
    sender          TEXT    NOT NULL,
    recipient       TEXT    NOT NULL,
    body            TEXT    NOT NULL,
    status          TEXT    NOT NULL DEFAULT 'pending',  -- pending|consumed
    created_at      TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_messages_subject
    ON agent_messages (subject_type, subject_number, status);
CREATE TABLE IF NOT EXISTS agent_sessions (
    subject_type  TEXT    NOT NULL,
    subject_number INTEGER NOT NULL,
    role          TEXT    NOT NULL,
    session_id    TEXT    NOT NULL,
    PRIMARY KEY (subject_type, subject_number, role)
);
"""


def log(message: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}", flush=True)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def connect() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(SCHEMA)
    conn.row_factory = sqlite3.Row
    return conn


def git(args, cwd=None, check=True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, check=check,
                          capture_output=True, text=True)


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


# ---------------------------------------------------------------------------
# Message backlog (the flow's database)
# ---------------------------------------------------------------------------

def ensure_subject(conn, subject_type, number, repo, workflow,
                   url="", title=""):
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
        # A reply/comment can resume a subject that was waiting.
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


def add_message(conn, subject_type, number, sender, recipient, body):
    cur = conn.execute(
        """INSERT INTO agent_messages
           (subject_type, subject_number, sender, recipient, body, created_at)
           VALUES (?,?,?,?,?,?)""",
        (subject_type, number, sender, recipient, body, now_iso()),
    )
    conn.commit()
    log(f"  message {cur.lastrowid}: {sender} -> {recipient} ({subject_type} #{number})")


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


# ---------------------------------------------------------------------------
# Working tree
# ---------------------------------------------------------------------------

def ensure_checkout(token: str, repo_full_name: str, work_branch: str,
                    pr_number=None) -> str:
    """Clone/refresh the repo.

    - PR subjects: check out the PR head so the reviewer can see and run the
      diff (``pr-<N>``).
    - issue subjects: prefer the flow's work branch, else a clean default
      branch state.
    """
    owner, name = repo_full_name.split("/", 1)
    path = os.path.join(WORK_ROOT, owner, name)
    # Always rewrite the remote with the fresh token. This prevents a
    # stale credential (e.g. a user PAT left in the URL of an earlier
    # clone) from ever being picked up by the agents.
    url = f"https://x-access-token:{token}@github.com/{owner}/{name}.git"

    if not os.path.isdir(os.path.join(path, ".git")):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        git(["clone", "--quiet", url, path])
        log(f"cloned {repo_full_name} -> {path}")
    else:
        git(["-C", path, "remote", "set-url", "origin", url])
        git(["-C", path, "fetch", "--all", "--prune"])

    if pr_number is not None:
        r1 = git(["-C", path, "fetch", "origin",
                  f"+refs/pull/{pr_number}/head:pr-{pr_number}"], check=False)
        r2 = git(["-C", path, "checkout", f"pr-{pr_number}"], check=False)
        if r2.returncode == 0:
            log(f"checked out PR #{pr_number} head (pr-{pr_number})")
            return path
        log(f"WARNING: could not check out PR #{pr_number} head: {r2.stderr.strip()}")

    if work_branch:
        r = git(["-C", path, "checkout", work_branch], check=False)
        if r.returncode == 0:
            log(f"checked out work branch {work_branch}")
            return path
        log(f"WARNING: could not check out {work_branch}: {r.stderr.strip()}")

    # Start from a clean default-branch state.
    default_ref = git(["-C", path, "symbolic-ref", "refs/remotes/origin/HEAD"], check=False).stdout.strip()
    if default_ref:
        short = default_ref.rsplit("origin/", 1)[-1]
        git(["-C", path, "reset", "--hard", short])
        git(["-C", path, "clean", "-fd"])
    return path


def detect_work_branch(workdir: str) -> str:
    r = git(["-C", workdir, "branch", "--show-current"], check=False)
    branch = r.stdout.strip()
    return branch if branch.startswith("bonsai/") else ""


# ---------------------------------------------------------------------------
# Agent wake-up
# ---------------------------------------------------------------------------

def build_prompt(repo, subject_type, number, url, title, role, messages, trigger):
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
    lines.append("Outstanding messages addressed to you — handle ALL of them in this run:")
    for i, m in enumerate(messages, 1):
        lines.append(f"  {i}. [from {m['sender']}] {m['body']}")
    lines += [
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
    log_file = os.path.join(LOG_DIR, f"flow-{workdir.split(os.sep)[-1]}-{role}-{int(time.time())}.log")

    with open(log_file, "w", encoding="utf-8") as fh:
        fh.write(f"=== Bonsai v2 agent run: role={role} ===\n--- prompt ---\n{prompt}\n\n--- output ---\n")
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
        # Flush our buffered writes first, then rewind to the start.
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


def fetch_new_comments(env, repo, number, since_id, agent_login):
    """Return comments newer than since_id authored by the agent."""
    out = gh_api(env, f"repos/{repo}/issues/{number}/comments?per_page=100")
    comments = json.loads(out)
    new = []
    for c in comments:
        if c["id"] <= since_id:
            continue
        if c.get("user", {}).get("login") != agent_login:
            continue
        new.append(c)
    return new


def get_agent_login(env):
    out = gh_api(env, "user")
    return json.loads(out).get("login", "")


# ---------------------------------------------------------------------------
# The flow loop
# ---------------------------------------------------------------------------

ALL_ROLES = set(WORKFLOWS["dev"])


def last_role_to_human(conn, st, number):
    row = conn.execute(
        "SELECT sender FROM agent_messages "
        "WHERE subject_type=? AND subject_number=? AND recipient='human' "
        "ORDER BY id DESC LIMIT 1",
        (st, number),
    ).fetchone()
    if row and row["sender"] in ALL_ROLES:
        return row["sender"]
    return None


def run_flow(conn, st, number, repo, token):
    """Loop the flow for one subject until it needs a human or runs dry."""
    row = conn.execute(
        "SELECT * FROM agent_issues WHERE subject_type=? AND subject_number=?",
        (st, number),
    ).fetchone()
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
        if human_msgs:
            for m in human_msgs:
                gh_post_comment(env, repo, number, m["body"])
                log(f"  posted message to human on {st} #{number}: {m['body'][:80]}")
            consume(human_msgs, conn)
            set_state(conn, st, number, "waiting_human")
            log(f"flow for {st} #{number}: waiting for human reply")
            break

        # Highest-priority agent role with outstanding messages.
        role = None
        for r in PRIORITY:  # "human" is filtered out: it never gets woken
            if any(m["recipient"] == r for m in pend):
                role = r
                break
        if role is None:
            # Only unexpected recipients are left; post them to the human.
            for m in pend:
                gh_post_comment(env, repo, number, m["body"])
            consume(pend, conn)
            set_state(conn, st, number, "waiting_human")
            break

        msgs = [m for m in pend if m["recipient"] == role]
        consume(msgs, conn)

        # Bounded role-to-role discussion: every role-to-role message counts
        # toward the limit except the two canonical forward hand-offs.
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
                # Remember which role was blocked so a human reply routes back
                # to the discussion that hit the limit.
                conn.execute(
                    "UPDATE agent_issues SET pending_role=? WHERE subject_type=? AND subject_number=?",
                    (role, st, number),
                )
                conn.commit()
                gh_post_comment(
                    env, repo, number,
                    "Bonsai: the role discussion on this subject reached its limit "
                    f"of {MAX_AGENT_EXCHANGES} exchanges without a resolution. "
                    "Please reply here to take over.",
                )
                set_state(conn, st, number, "waiting_human")
                log(f"flow for {st} #{number}: exchange limit reached, human intervention requested")
                break

        row = conn.execute(
            "SELECT * FROM agent_issues WHERE subject_type=? AND subject_number=?",
            (st, number),
        ).fetchone()
        workdir = ensure_checkout(
            token, repo, row["work_branch"],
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
            repo, st, number, row["issue_url"], row["issue_title"], role, msgs, trigger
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
        # The role that was blocked by the exchange limit has been woken with
        # the human's decision; it is no longer pending.
        if rc == 0:
            conn.execute(
                "UPDATE agent_issues SET pending_role='' WHERE subject_type=? AND subject_number=?",
                (st, number),
            )
            conn.commit()
        if rc != 0:
            log(f"agent {role} exited with code {rc}")
        if rc in (0, -1) and new_sid is None and session_id is None:
            log("WARNING: could not capture session id")

        # Pick up new comments the agent posted on the subject.
        comments = fetch_new_comments(
            env, repo, number, row["last_comment_id"], agent_login
        )
        if comments:
            max_id = 0
            for c in comments:
                body = c["body"]
                match = TAG_RE.match(body)
                if match and match.group(1) in ALL_ROLES:
                    recipient = match.group(1)
                    body = match.group(2)
                else:
                    recipient = "human"
                add_message(conn, st, number, role, recipient, body)
                max_id = max(max_id, c["id"])
            conn.execute(
                "UPDATE agent_issues SET last_comment_id=? WHERE subject_type=? AND subject_number=?",
                (max_id, st, number),
            )
            conn.commit()
    log(f"flow for {st} #{number} finished")


def _trigger_for(st, number):
    # Kept intentionally thin: the prompt only adds event-relevant facts.
    if st == "issue":
        return f"Trigger: a new issue #{number} was created; this is the start of the development flow."
    return f"Trigger: a new pull request #{number} event; review it."


# ---------------------------------------------------------------------------
# Event routing (called by the listener)
# ---------------------------------------------------------------------------

def _truncate(text, limit=1000):
    text = text or ""
    return text if len(text) <= limit else text[:limit] + "..."


def handle_event(conn, event_name, action, row, payload, token=None):
    """Route one enqueued event into the v2 flow."""
    if token is None:
        token = agent_token()
    if not token:
        log("no agent token available; skipping event")
        return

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
        run_flow(conn, "issue", number, repo, token)

    elif event_name in ("issue_comment", "pull_request_review_comment") and action == "created":
        # A human comment on the subject resumes the flow. Works for issue
        # and PR subjects alike (PRs are issues in GitHub's API).
        comment = payload.get("comment") or {}
        if st == "pull_request":
            add_message(conn, "pull_request", number, "human", "reviewer",
                        comment.get("body", ""))
            ensure_subject(conn, "pull_request", number, repo, "review",
                           url=row["subject_url"] or "", title="")
            run_flow(conn, "pull_request", number, repo, token)
        else:
            subject_url = row["subject_url"] or ""
            row = ensure_subject(conn, "issue", number, repo, "dev",
                                 url=subject_url, title="")
            recipient = last_role_to_human(conn, "issue", number) \
                or (row["pending_role"] if row["pending_role"] in ALL_ROLES else "") \
                or WORKFLOWS["dev"][0]
            add_message(conn, "issue", number, "human", recipient,
                        comment.get("body", ""))
            run_flow(conn, "issue", number, repo, token)

    elif event_name == "pull_request" and action in ("opened", "reopened", "ready_for_review", "closed") and st == "pull_request":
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
        run_flow(conn, "pull_request", number, repo, token)

    else:
        log(f"event {event_name}/{action} ({st}) is not routed in v2; skipping")
        return


def main() -> int:
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        print(f"orchestrator: invalid event JSON: {exc}", file=sys.stderr)
        return 1

    event_name = os.environ.get("BONSAI_EVENT_NAME", "unknown")
    action = payload.get("action", "") or ""
    repo = (payload.get("repository") or {}).get("full_name", "")
    issue = payload.get("issue") or {}
    pull = payload.get("pull_request") or {}
    if pull:
        st, number = "pull_request", pull.get("number")
    elif issue:
        st, number = "issue", issue.get("number")
    else:
        st, number = None, None

    row = {
        "repo_full_name": repo,
        "subject_type": st,
        "subject_number": number,
        "subject_url": (pull or issue).get("html_url", ""),
        "sender_login": (payload.get("sender") or {}).get("login", ""),
    }

    token = agent_token()
    conn = connect()
    handle_event(conn, event_name, action, row, payload, token=token)
    return 0


if __name__ == "__main__":
    sys.exit(main())
