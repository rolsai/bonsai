#!/usr/bin/env python3
"""Bonsai Monitor.

A small host-side service for people running one or more Bonsai containers in
Docker. It watches every Bonsai container and shows, on a localhost web page:

- the **agent flows** the orchestrator is driving (one row per issue/PR
  subject: workflow, state, the roles with pending messages, and which roles
  are awake right now - v2 replaced the single agent with a team of roles,
  so the dashboard shows the whole team per subject);
- the **services** inside each container (orchestrator, listener, runner,
  and the agent processes currently awake), with the same state logic
  ``manage.sh status`` uses (per-startup tokens, pause sentinels);
- the **event queue** (pending / processing / done / failed, the events
  processing right now, the last 5 events);
- and **buttons for the ``manage.sh`` actions**: container lifecycle,
  orchestrator / listener / runner start-stop-restart, killing the awake
  agents, requeueing / clearing the queue, and destroying the container.
  Every button runs the real ``bonsai/scripts/manage.sh`` for that
  container - the dashboard is a thin, localhost-only front end to it.

For every matching container the monitor runs a read-only probe *inside* the
container (``docker exec ... python3``): a SQLite query in read-only mode
against ``/opt/bonsai/db/bonsai.db`` and a ``/proc`` scan for the service
processes. Nothing is ever modified by watching; only the action buttons
change anything, and they do so through ``manage.sh``.

Configuration (environment variables, all optional):
    BONSAI_MONITOR_PORT      HTTP port                    (default 8889)
    BONSAI_MONITOR_BIND      bind address                 (default 127.0.0.1)
    BONSAI_MONITOR_INTERVAL  polling interval, seconds    (default 5)
    BONSAI_MONITOR_DB        queue path inside container  (default /opt/bonsai/db/bonsai.db)
    BONSAI_MONITOR_MATCH     container-name regex         (default see below)
    BONSAI_MONITOR_MANAGE    path to manage.sh            (default ../scripts/manage.sh)

Endpoints:
    /            the dashboard (auto-refreshes every ``BONSAI_MONITOR_INTERVAL`` s)
    /api/state   the same data as JSON (handy for scripting)
    /api/action  POST {container, action[, id]} - runs the whitelisted
                 manage.sh operation for that container (localhost only)

Only the Python standard library is used.
"""

import json
import os
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("BONSAI_MONITOR_PORT", "8889"))
BIND = os.environ.get("BONSAI_MONITOR_BIND", "127.0.0.1")
INTERVAL = float(os.environ.get("BONSAI_MONITOR_INTERVAL", "5"))
DB_PATH = os.environ.get("BONSAI_MONITOR_DB", "/opt/bonsai/db/bonsai.db")
NAME_RE = re.compile(os.environ.get(
    "BONSAI_MONITOR_MATCH", r"^(bonsai[_-])|([_-]bonsai$)"))
MANAGE_SH = os.environ.get(
    "BONSAI_MONITOR_MANAGE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)),
                 "..", "scripts", "manage.sh"))

# ---------------------------------------------------------------------------
# In-container probe (read-only)
# ---------------------------------------------------------------------------

# Sent to the container on stdin (``python3 -``), so the probe source itself
# never appears in any process command line. It prints one JSON object:
# services, awake agents, queue, flows and recent messages. Read-only:
# SQLite is opened in mode=ro and /proc is only read.
PROBE_SCRIPT = r'''
import json, os, re, sqlite3

out = {
    "services": {},
    "agents": [],
    "queue": {"exists": False, "counts": {}, "total": 0,
              "processing": [], "recent": []},
    "flows": [],
    "messages": [],
    "error": None,
}


def read_file(path):
    try:
        with open(path) as fh:
            return fh.read().strip()
    except OSError:
        return None


def processes():
    """[(pid, argv)] for every visible process; this probe excluded."""
    procs = []
    me = os.getpid()
    for entry in os.listdir("/proc"):
        if not entry.isdigit() or int(entry) == me:
            continue
        try:
            with open("/proc/" + entry + "/cmdline", "rb") as fh:
                raw = fh.read()
        except OSError:
            continue
        args = [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]
        if args:
            procs.append((int(entry), args))
    return procs


PROCS = processes()


def find_script(script_name):
    """The process whose argv contains a path ending in script_name."""
    for pid, args in PROCS:
        for a in args:
            if a.rsplit("/", 1)[-1] == script_name:
                return pid, args
    return None, None


# --- orchestrator / listener: identified by the per-startup token the
# entrypoint watchdog passes on the command line (the same mechanism
# manage.sh uses), so an unrelated process running the same script is
# never mistaken for the real one.
for kind, script, token_file, flag in (
        ("orchestrator", "orchestrator.py",
         "/opt/bonsai/orchestrator.token", "--orchestrator-token"),
        ("listener", "listener.py",
         "/opt/bonsai/listener.token", "--watchdog-token")):
    token = read_file(token_file)
    state = "stopped"
    pid, args = find_script(script)
    if pid is not None:
        if token is None or (flag + " " + token) in " ".join(args):
            state = "running"
    elif os.path.exists("/opt/bonsai/" + kind + ".paused"):
        state = "paused"
    out["services"][kind] = state

# --- runner: pause sentinel first, then registration + process (as in
# manage.sh runner status).
if os.path.exists("/opt/gh-runner/runner.paused"):
    out["services"]["runner"] = "paused"
elif os.path.exists("/opt/gh-runner/.runner"):
    running = any("gh-runner" in " ".join(args) for _, args in PROCS)
    out["services"]["runner"] = ("configured-running" if running
                                  else "configured-stopped")
else:
    out["services"]["runner"] = "not-registered"

# --- agents awake right now: `opencode run` processes. The wake-up prompt
# is passed as one argv element and carries the role and the subject, so
# each running agent can be attributed to a role and a subject - this is
# the "multiple agents, not a single identity" view.
for pid, args in PROCS:
    # argv[0] is the opencode binary; when it is started through a shebang
    # wrapper the binary path can sit at argv[1] - look for the pair
    # ("opencode", "run") anywhere in the command line.
    at = next((i for i in range(len(args) - 1)
               if args[i].rsplit("/", 1)[-1] == "opencode"
               and args[i + 1] == "run"), None)
    if at is None:
        continue
    joined = " ".join(args)
    role = re.search(r"Your role:\s*(\w+)", joined)
    subj = re.search(r"Subject:\s*(issue|pull request)\s*#(\d+)", joined)
    out["agents"].append({
        "pid": pid,
        "role": role.group(1) if role else "?",
        "subject_type": subj.group(1).replace(" ", "_") if subj else None,
        "subject_number": int(subj.group(2)) if subj else None,
        "resumed": "--session" in args,
    })

# --- database (read-only) ---
db = os.environ.get("BONSAI_MONITOR_DB", "/opt/bonsai/db/bonsai.db")
if not os.path.exists(db):
    out["error"] = "database not found: " + db
    print(json.dumps(out))
    raise SystemExit
try:
    conn = sqlite3.connect("file:" + db + "?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
except Exception as exc:
    out["error"] = "cannot open database: %s" % exc
    print(json.dumps(out))
    raise SystemExit


def q(sql, *params):
    """Run a query; a missing table (e.g. a pre-v2 database) yields []."""
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    except sqlite3.Error:
        return []


# Event queue.
counts = {r["status"]: r["n"] for r in q(
    "SELECT status, COUNT(*) AS n FROM events GROUP BY status")}
out["queue"]["exists"] = True
out["queue"]["counts"] = {s: counts.get(s, 0)
                          for s in ("pending", "processing", "done", "failed")}
out["queue"]["total"] = sum(counts.values())
sel = ("SELECT id, event_name, action, repo_full_name, subject_type, "
       "subject_number, subject_url, sender_login, received_at, status "
       "FROM events")
out["queue"]["processing"] = q(sel + " WHERE status='processing' ORDER BY id")
out["queue"]["recent"] = q(sel + " ORDER BY id DESC LIMIT 5")

# Agent flows (v2 tables; absent on pre-v2 databases).
rows = q("SELECT subject_type, subject_number, repo_full_name, workflow, "
         "state, work_branch, exchange_count, pending_role, issue_url, "
         "issue_title, updated_at FROM agent_issues ORDER BY id")
pend = {}
for r in q("SELECT subject_type, subject_number, recipient, COUNT(*) AS n "
           "FROM agent_messages WHERE status='pending' "
           "GROUP BY subject_type, subject_number, recipient"):
    pend[(r["subject_type"], r["subject_number"], r["recipient"])] = r["n"]
sess = {}
for r in q("SELECT subject_type, subject_number, role FROM agent_sessions"):
    sess.setdefault((r["subject_type"], r["subject_number"]), []).append(r["role"])
for r in rows:
    key = (r["subject_type"], r["subject_number"])
    r["pending"] = {role: pend.get(key + (role,), 0)
                    for role in ("implementer", "tester", "reviewer", "human")}
    r["sessions"] = sess.get(key, [])
    r["awake"] = [a["role"] for a in out["agents"]
                  if (a["subject_type"], a["subject_number"]) == key]
    out["flows"].append(r)

# Recent messages (any subject) for the conversation view.
out["messages"] = q(
    "SELECT id, subject_type, subject_number, sender, recipient, status, "
    "substr(body, 1, 140) AS body, thread_id, created_at "
    "FROM agent_messages ORDER BY id DESC LIMIT 6")

print(json.dumps(out))
'''

# ---------------------------------------------------------------------------
# Docker state collection (host side)
# ---------------------------------------------------------------------------

_cache = {"state": None, "at": 0.0}
_lock = threading.Lock()


def docker_ps():
    """Return (containers, error); only the matching containers."""
    try:
        proc = subprocess.run(
            ["docker", "ps", "-a", "--format",
             "{{.Names}}\t{{.Status}}\t{{.Image}}"],
            capture_output=True, text=True, timeout=15)
    except FileNotFoundError:
        return [], "Docker CLI not found on this host."
    except subprocess.TimeoutExpired:
        return [], "Docker CLI timed out."
    if proc.returncode != 0:
        return [], (proc.stderr.strip() or "docker ps failed")[:500]
    found = []
    for line in proc.stdout.strip().splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        name = parts[0]
        if NAME_RE.search(name):
            found.append({
                "name": name,
                "docker_status": parts[1],
                "image": parts[2] if len(parts) > 2 else "",
                "running": parts[1].lower().startswith("up"),
            })
    found.sort(key=lambda c: c["name"])
    return found, None


def container_meta(name):
    """The non-secret container settings the dashboard shows (repo name)."""
    meta = {"repo": "", "runner_name": ""}
    try:
        proc = subprocess.run(
            ["docker", "inspect", "-f",
             "{{range .Config.Env}}{{println .}}{{end}}", name],
            capture_output=True, text=True, timeout=15)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return meta
    if proc.returncode != 0:
        return meta
    for line in proc.stdout.splitlines():
        if line.startswith("BONSAI_REPO="):
            meta["repo"] = line[len("BONSAI_REPO="):]
        elif line.startswith("BONSAI_RUNNER_NAME="):
            meta["runner_name"] = line[len("BONSAI_RUNNER_NAME="):]
    return meta


def probe_container(name):
    """Run the read-only probe inside one container."""
    try:
        proc = subprocess.run(
            ["docker", "exec", "-i", "-e", "BONSAI_MONITOR_DB=" + DB_PATH,
             name, "python3", "-"],
            input=PROBE_SCRIPT, capture_output=True, text=True, timeout=20)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return {"error": "probe failed: %s" % exc}
    if proc.returncode != 0:
        hint = ("container is not running" if "not running" in proc.stderr
                else (proc.stderr.strip() or "docker exec failed")[:300])
        return {"error": hint}
    try:
        return json.loads(proc.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"error": "unexpected probe response: "
                         + proc.stdout.strip()[:200]}


def collect_state():
    containers, docker_error = docker_ps()
    for c in containers:
        c.update(container_meta(c["name"]))
        if c["running"]:
            c.update(probe_container(c["name"]))
            if "error" not in c:
                c["error"] = None
        else:
            c["error"] = "container is not running"
    return {
        "generated_at": time.time(),
        "interval": INTERVAL,
        "docker_error": docker_error,
        "manage_sh": os.path.abspath(MANAGE_SH),
        "containers": containers,
    }


def get_state(force=False):
    """Return the current state, re-collecting at most once per interval."""
    now = time.time()
    with _lock:
        if force or _cache["state"] is None or now - _cache["at"] >= INTERVAL:
            _cache["state"] = collect_state()
            _cache["at"] = time.time()
        return _cache["state"]


# ---------------------------------------------------------------------------
# Actions: the dashboard is a thin front end to manage.sh
# ---------------------------------------------------------------------------

# action name -> (manage.sh arguments, timeout seconds). Everything the
# buttons can do is listed here; anything not in this map is refused. The
# input-heavy operations (create, runner register/deregister, db delete/set
# with a custom status, transcripts, logs) stay in the terminal on purpose.
ACTIONS = {
    "container-start":         (["start"], 60),
    "container-stop":          (["stop"], 60),
    "container-restart":       (["restart"], 120),
    "orchestrator-start":      (["orchestrator", "start"], 60),
    "orchestrator-stop":       (["orchestrator", "stop"], 60),
    "orchestrator-restart":    (["orchestrator", "restart"], 60),
    "listener-start":          (["listener", "start"], 60),
    "listener-stop":           (["listener", "stop"], 60),
    "listener-restart":        (["listener", "restart"], 60),
    "runner-start":            (["runner", "start"], 60),
    "runner-stop":             (["runner", "stop"], 60),
    "runner-restart":          (["runner", "restart"], 90),
    "agent-stop":              (["agent", "stop"], 60),
    "queue-clear":             (["db", "clear"], 60),
    "destroy":                 (["destroy", "--force"], 180),
}
# Requeue one event: manage.sh db set <id> pending (the id comes from the
# queue table, validated to be an integer here).
REQUEUE_ACTION = "queue-requeue"

_action_locks = {}
_action_locks_guard = threading.Lock()


def _container_lock(name):
    with _action_locks_guard:
        return _action_locks.setdefault(name, threading.Lock())


def run_action(container, action, event_id=None):
    """Validate and run one whitelisted manage.sh operation. Returns
    (ok, rc, output)."""
    if action not in ACTIONS and action != REQUEUE_ACTION:
        return False, 2, "unknown action: " + str(action)
    if action == REQUEUE_ACTION:
        if not isinstance(event_id, int) or event_id < 0:
            return False, 2, "queue-requeue needs a non-negative integer id"
        args = ["db", "set", str(event_id), "pending"]
        timeout = 60
    else:
        args, timeout = ACTIONS[action]

    manage = os.path.abspath(MANAGE_SH)
    if not os.path.isfile(manage):
        return False, 3, ("manage.sh not found at %s "
                          "(set BONSAI_MONITOR_MANAGE)" % manage)

    with _container_lock(container):
        try:
            proc = subprocess.run(
                ["bash", manage, "-c", container] + args,
                capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return False, -1, "manage.sh timed out after %ss" % timeout
    output = (proc.stdout + (("\n" + proc.stderr) if proc.stderr else ""))
    return proc.returncode == 0, proc.returncode, output.strip()[:4000]


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------

PAGE = """\
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Bonsai Monitor</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  :root { color-scheme: light; }
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 24px; background: #f4f1ec; color: #26221c;
    font: 15px/1.5 -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  }
  header { display: flex; align-items: baseline; gap: 12px; flex-wrap: wrap; }
  h1 { margin: 0; font-size: 22px; }
  #meta { color: #77706a; font-size: 13px; }
  .summary {
    margin: 18px 0 6px; padding: 10px 14px; background: #fff;
    border-radius: 10px; box-shadow: 0 1px 3px rgba(0,0,0,.08);
    display: flex; gap: 10px; align-items: center; flex-wrap: wrap;
  }
  .runner {
    margin: 14px 0; padding: 14px 16px; background: #fff;
    border-radius: 10px; box-shadow: 0 1px 3px rgba(0,0,0,.08);
  }
  .runner h2 { margin: 0 0 8px; font-size: 17px; display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
  .dstatus { font-size: 12px; font-weight: 400; color: #77706a; }
  .dstatus.running { color: #2e7d32; }
  .dstatus.exited { color: #b71c1c; }
  .repo { font-size: 13px; font-weight: 400; }
  h3 { margin: 14px 0 6px; font-size: 13px; text-transform: uppercase; letter-spacing: .5px; color: #77706a; }
  .chip {
    display: inline-block; padding: 2px 10px; border-radius: 999px;
    font-size: 12px; font-weight: 600;
  }
  .chip.pending { background: #fff7d6; color: #8a6d00; }
  .chip.processing { background: #dbeafe; color: #1d4ed8; }
  .chip.done { background: #dcfce7; color: #15803d; }
  .chip.failed { background: #fee2e2; color: #b91c1c; }
  .total { font-size: 12px; color: #77706a; margin-left: auto; }
  .b { display: inline-block; padding: 1px 9px; border-radius: 999px; font-size: 12px; font-weight: 600; background: #ece7df; color: #57504a; }
  .b.ok { background: #dcfce7; color: #15803d; }
  .b.warn { background: #fff7d6; color: #8a6d00; }
  .b.bad { background: #fee2e2; color: #b91c1c; }
  .b.info { background: #dbeafe; color: #1d4ed8; }
  .svc { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; padding: 4px 0; border-bottom: 1px dashed #eee7dd; }
  .svc:last-of-type { border-bottom: 0; }
  .svc-name { font-weight: 600; font-size: 13px; min-width: 110px; }
  .svc-btns { margin-left: auto; display: flex; gap: 6px; flex-wrap: wrap; }
  .btn {
    font: 12px/1.2 inherit; padding: 4px 10px; border-radius: 6px; cursor: pointer;
    border: 1px solid #c9c2b8; background: #fff; color: #26221c;
  }
  .btn:hover { background: #f4f1ec; }
  .btn:disabled { opacity: .5; cursor: default; }
  .btn.danger { border-color: #e5b8b8; color: #b91c1c; }
  .btn.danger:hover { background: #fee2e2; }
  .agents-line { margin: 8px 0 0; font-size: 13px; }
  .agent { display: inline-block; margin: 2px 6px 2px 0; padding: 2px 10px; border-radius: 999px; background: #dbeafe; color: #1d4ed8; font-size: 12px; font-weight: 600; }
  .flow { padding: 8px 0; border-bottom: 1px dashed #eee7dd; }
  .flow:last-child { border-bottom: 0; }
  .flow-head { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; font-size: 14px; }
  .flow-title { color: #57504a; font-size: 13px; margin: 2px 0 4px; }
  .roles { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 4px; }
  .role { display: inline-block; padding: 2px 10px; border-radius: 999px; font-size: 12px; font-weight: 600; background: #ece7df; color: #57504a; }
  .role i { font-style: normal; font-weight: 400; }
  .role.hot { background: #fff7d6; color: #8a6d00; }
  .role.awake { background: #dbeafe; color: #1d4ed8; }
  .flow-meta { color: #77706a; font-size: 12px; margin-top: 4px; }
  .ev { padding: 4px 0; border-bottom: 1px dashed #e5e0d8; font-size: 14px; }
  .ev:last-child { border-bottom: 0; }
  .ev-id { font-weight: 600; color: #1d4ed8; }
  .ev-meta { color: #77706a; font-size: 12px; }
  table { width: 100%; border-collapse: collapse; margin-top: 6px; font-size: 13px; }
  th { text-align: left; color: #77706a; font-weight: 600; font-size: 12px; padding: 4px 8px 4px 0; }
  td { padding: 4px 8px 4px 0; border-top: 1px solid #eee; }
  a { color: #1d4ed8; text-decoration: none; }
  a:hover { text-decoration: underline; }
  .err { color: #b91c1c; background: #fee2e2; padding: 10px 14px; border-radius: 8px; }
  .muted { color: #77706a; }
  code { background: #ece7df; padding: 1px 5px; border-radius: 4px; font-size: 13px; }
  .banner { margin: 8px 0; padding: 8px 12px; border-radius: 8px; font-size: 13px; }
  .banner.run { background: #dbeafe; color: #1d4ed8; }
  .banner.ok { background: #dcfce7; color: #15803d; }
  .banner.bad { background: #fee2e2; color: #b91c1c; }
  .banner pre { margin: 6px 0 0; white-space: pre-wrap; font-size: 12px; max-height: 160px; overflow: auto; }
  .danger-zone { margin-top: 12px; padding-top: 8px; border-top: 1px solid #eee; }
  .msg { padding: 4px 0; border-bottom: 1px dashed #e5e0d8; font-size: 13px; }
  .msg:last-child { border-bottom: 0; }
  footer { margin-top: 18px; color: #77706a; font-size: 12px; }
</style>
</head>
<body>
<header>
  <h1>🌳 Bonsai Monitor</h1>
  <div id="meta">loading…</div>
</header>
<div id="app"><p class="muted">Loading…</p></div>
<footer id="foot"></footer>
<script>
var lastState = null;
var lastResult = {};    // container -> {action, ok, rc, output}
var pendingAction = null;  // {container, action}

var CONFIRM_ACTIONS = { 'agent-stop': 1, 'queue-clear': 1, 'destroy': 1 };

function esc(x) {
  return String(x === null || x === undefined ? '' : x).replace(
    /[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function qchip(status, n) {
  return '<span class="chip ' + status + '">' + n + ' ' + status + '</span>';
}
function badge(state) {
  var cls = 'b';
  if (state === 'running' || state === 'configured-running') cls += ' ok';
  else if (state === 'paused' || state === 'configured-stopped') cls += ' warn';
  else if (state === 'stopped' || state === 'not-registered') cls += ' bad';
  else if (state === 'active') cls += ' info';
  return '<span class="' + cls + '">' + esc(state || 'unknown') + '</span>';
}
function flowBadge(state) {
  var cls = 'b';
  if (state === 'active') cls += ' info';
  else if (state === 'waiting_human') cls += ' warn';
  else if (state === 'done') cls += ' ok';
  else if (state === 'paused') cls += '';
  return '<span class="' + cls + '">' + esc(state || 'unknown') + '</span>';
}
function subjectLabel(m) {
  if (!m.subject_type) return '';
  return (m.subject_type === 'pull_request' ? 'PR' : 'issue') + ' #' + m.subject_number;
}
function subjectLink(m, label) {
  if (m.subject_url) {
    return '<a href="' + esc(m.subject_url) + '" target="_blank">' + esc(label) + '</a>';
  }
  return esc(label);
}
function btn(container, action, label, cls, id) {
  var dis = pendingAction && pendingAction.container === container ? ' disabled' : '';
  var idAttr = id === null || id === undefined ? '' : ' data-id="' + id + '"';
  return '<button class="btn ' + (cls || '') + '" data-container="' + esc(container) +
    '" data-action="' + action + '"' + idAttr + dis + '>' + esc(label) + '</button>';
}
function svcRow(name, state, container, actions) {
  var h = '<div class="svc"><span class="svc-name">' + esc(name) + '</span> ' +
    badge(state) + '<span class="svc-btns">';
  actions.forEach(function(a) { h += btn(container, a[0], a[1]); });
  return h + '</span></div>';
}
function agentLine(c) {
  if (!c.agents || !c.agents.length) {
    return '<div class="svc"><span class="svc-name">Agents</span> <span class="b">idle</span>' +
      '<span class="svc-btns">' + btn(c.name, 'agent-stop', 'stop agents', 'danger') + '</span></div>';
  }
  var h = '<div class="svc"><span class="svc-name">Agents</span> ' +
    '<span class="b info">' + c.agents.length + ' awake</span>' +
    '<span class="svc-btns">' + btn(c.name, 'agent-stop', 'stop agents', 'danger') + '</span></div>';
  h += '<div class="agents-line">';
  c.agents.forEach(function(a) {
    var subj = a.subject_type ? subjectLabel(a) : '?';
    h += '<span class="agent">' + esc(a.role) + ' · ' + esc(subj) +
      (a.resumed ? ' · resumed' : '') + '</span>';
  });
  return h + '</div>';
}
function banner(container) {
  if (pendingAction && pendingAction.container === container) {
    return '<div class="banner run">Running ' + esc(pendingAction.action) +
      ' on ' + esc(container) + '…</div>';
  }
  var r = lastResult[container];
  if (!r) return '';
  var out = r.output ? esc(r.output.slice(0, 900)) : '';
  return '<div class="banner ' + (r.ok ? 'ok' : 'bad') + '">' + esc(r.action) +
    ' · exit ' + r.rc + (out ? '<pre>' + out + '</pre>' : '') + '</div>';
}
function flowCard(f) {
  var label = (f.subject_type === 'pull_request' ? 'PR' : 'issue') + ' #' + f.subject_number;
  var h = '<div class="flow"><div class="flow-head">' +
    subjectLink(f, label) + ' ' +
    '<span class="b">' + esc(f.workflow) + '</span> ' + flowBadge(f.state);
  if (f.exchange_count > 0) {
    h += ' <span class="ev-meta">' + f.exchange_count + ' exchange(s)</span>';
  }
  h += '</div>';
  if (f.issue_title) {
    h += '<div class="flow-title">' + esc(f.issue_title) + '</div>';
  }
  var roles = f.workflow === 'review' ? ['reviewer'] : ['implementer', 'tester', 'reviewer'];
  h += '<div class="roles">';
  roles.forEach(function(r) {
    var cls = 'role';
    var notes = [];
    if (f.pending && f.pending[r] > 0) { cls += ' hot'; notes.push(f.pending[r] + ' pending'); }
    if (f.awake && f.awake.indexOf(r) >= 0) { cls += ' awake'; notes.push('awake now'); }
    if (f.sessions && f.sessions.indexOf(r) >= 0) notes.push('session');
    h += '<span class="' + cls + '">' + r +
      (notes.length ? ' <i>(' + notes.join(', ') + ')</i>' : '') + '</span>';
  });
  if (f.pending && f.pending.human > 0) {
    h += '<span class="role hot">human <i>(' + f.pending.human + ' pending)</i></span>';
  }
  h += '</div>';
  var meta = [];
  if (f.work_branch) meta.push('branch: ' + f.work_branch);
  if (f.pending_role) meta.push('pending role: ' + f.pending_role);
  if (f.updated_at) meta.push('updated ' + f.updated_at);
  if (meta.length) h += '<div class="flow-meta">' + esc(meta.join(' · ')) + '</div>';
  return h + '</div>';
}
function eventRow(ev, container) {
  var subj = ev.subject_type
    ? subjectLink(ev, (ev.subject_type === 'pull_request' ? 'PR' : 'issue') + ' #' + ev.subject_number)
    : esc(ev.repo_full_name || '-');
  var requeue = ev.status !== 'pending'
    ? btn(container, 'queue-requeue', 'requeue', '', ev.id)
    : '';
  return '<tr><td>#' + ev.id + '</td><td>' + subj + '</td><td>' +
    esc(ev.event_name) + ' ' + esc(ev.action) + '</td><td>' +
    '<span class="chip ' + esc(ev.status) + '">' + esc(ev.status) + '</span></td><td>' +
    esc(ev.received_at) + '</td><td>' + requeue + '</td></tr>';
}
function msgLine(m) {
  var subj = m.subject_type ? subjectLink(m, subjectLabel(m)) : '';
  return '<div class="msg"><span class="ev-id">#' + m.id + '</span> <b>' +
    esc(m.sender) + '</b> → <b>' + esc(m.recipient) + '</b>: ' + esc(m.body) +
    (m.status === 'pending' ? ' <span class="chip pending">pending</span>' : '') +
    ' <span class="ev-meta">' + (subj ? subj + ' · ' : '') + esc(m.created_at) + '</span></div>';
}
function runnerCard(c) {
  var h = '<section class="runner">';
  var running = c.running;
  h += '<h2>' + esc(c.name) +
    ' <span class="dstatus ' + (running ? 'running' : 'exited') + '">' + esc(c.docker_status) + '</span>' +
    (c.repo ? ' <a class="repo" href="https://github.com/' + esc(c.repo) + '" target="_blank">' + esc(c.repo) + '</a>' : '') +
    '</h2>';
  h += banner(c.name);
  if (!running) {
    h += '<p class="err">' + esc(c.error || 'container is stopped') +
      ' — start it below.</p>';
  } else if (c.error) {
    h += '<p class="err">' + esc(c.error) + '</p>';
  }
  h += svcRow('Container', running ? 'running' : 'stopped', c.name,
    [['container-start', 'start'], ['container-stop', 'stop'], ['container-restart', 'restart']]);
  h += svcRow('Orchestrator', c.services && c.services.orchestrator, c.name,
    [['orchestrator-start', 'start'], ['orchestrator-stop', 'stop'], ['orchestrator-restart', 'restart']]);
  h += svcRow('Listener', c.services && c.services.listener, c.name,
    [['listener-start', 'start'], ['listener-stop', 'stop'], ['listener-restart', 'restart']]);
  h += svcRow('Runner', c.services && c.services.runner, c.name,
    [['runner-start', 'start'], ['runner-stop', 'stop'], ['runner-restart', 'restart']]);
  h += agentLine(c);

  if (c.flows && c.flows.length) {
    h += '<h3>Agent flows (' + c.flows.length + ')</h3>';
    c.flows.forEach(function(f) { h += flowCard(f); });
  } else if (running && !c.error) {
    h += '<h3>Agent flows</h3><p class="muted">No subjects being driven yet.</p>';
  }

  if (c.queue && c.queue.exists) {
    h += '<h3>Queue</h3><p style="margin:4px 0">' +
      qchip('pending', c.queue.counts.pending) + ' ' +
      qchip('processing', c.queue.counts.processing) + ' ' +
      qchip('done', c.queue.counts.done) + ' ' +
      qchip('failed', c.queue.counts.failed) +
      ' <span class="total">' + c.queue.total + ' event(s)</span></p>';
    if (c.queue.processing && c.queue.processing.length) {
      h += '<p class="muted" style="margin:4px 0;font-size:13px">Processing now:</p>';
      c.queue.processing.forEach(function(ev) { h += '<div class="ev">' + subjectLink(ev, subjectLabel(ev)) + ' <span class="ev-meta">#' + ev.id + ' · ' + esc(ev.event_name) + '</span></div>'; });
    }
    if (c.queue.recent && c.queue.recent.length) {
      h += '<table><tr><th>id</th><th>subject</th><th>event</th><th>status</th><th>received (UTC)</th><th></th></tr>';
      c.queue.recent.forEach(function(ev) { h += eventRow(ev, c.name); });
      h += '</table>';
    }
    h += '<div class="svc-btns" style="margin-top:8px">' + btn(c.name, 'queue-clear', 'clear queue', 'danger') + '</div>';
  } else if (running && !c.error) {
    h += '<h3>Queue</h3><p class="muted">No queue database yet.</p>';
  }

  if (c.messages && c.messages.length) {
    h += '<h3>Recent messages</h3>';
    c.messages.forEach(function(m) { h += msgLine(m); });
  }

  h += '<div class="danger-zone">' + btn(c.name, 'destroy', 'destroy container', 'danger') +
    '<span class="ev-meta"> — stops, deregisters the runner and removes the container (queue is lost)</span></div>';
  h += '</section>';
  return h;
}
function render() {
  var app = document.getElementById('app');
  var s = lastState;
  if (!s) return;
  document.getElementById('meta').textContent =
    'Updated ' + new Date(s.generated_at * 1000).toLocaleString() +
    ' · refreshes every ' + s.interval + 's';
  document.getElementById('foot').textContent =
    'Buttons run ' + (s.manage_sh || 'manage.sh') + ' for the target container.';
  if (s.docker_error) {
    app.innerHTML = '<p class="err">Docker: ' + esc(s.docker_error) + '</p>';
    return;
  }
  if (!s.containers.length) {
    app.innerHTML = '<p class="muted">No Bonsai containers found. The monitor looks for containers ' +
      'named <code>bonsai_*</code> / <code>bonsai-*</code> / <code>*_bonsai</code> / <code>*-bonsai</code>.</p>';
    return;
  }
  var t = { pending: 0, processing: 0, done: 0, failed: 0 };
  var agents = 0;
  s.containers.forEach(function(c) {
    agents += (c.agents || []).length;
    if (c.queue && c.queue.counts) {
      t.pending += c.queue.counts.pending || 0;
      t.processing += c.queue.counts.processing || 0;
      t.done += c.queue.counts.done || 0;
      t.failed += c.queue.counts.failed || 0;
    }
  });
  var h = '<div class="summary">' + qchip('pending', t.pending) + ' ' +
    qchip('processing', t.processing) + ' ' + qchip('done', t.done) + ' ' +
    qchip('failed', t.failed) +
    ' <span class="total">' + s.containers.length + ' container(s) · ' +
    agents + ' agent(s) awake</span></div>';
  s.containers.forEach(function(c) { h += runnerCard(c); });
  app.innerHTML = h;
}
var refreshTimer = null;
function scheduleRefresh(s) {
  var iv = s && s.interval > 0 ? s.interval : 5;
  if (refreshTimer) clearTimeout(refreshTimer);
  refreshTimer = setTimeout(refresh, iv * 1000);
}
function refresh() {
  fetch('/api/state', { cache: 'no-store' })
    .then(function(r) { return r.json(); })
    .then(function(s) { lastState = s; render(); scheduleRefresh(s); })
    .catch(function(e) {
      document.getElementById('app').innerHTML =
        '<p class="err">Cannot reach monitor: ' + esc(e) + '</p>';
      scheduleRefresh(null);
    });
}
document.getElementById('app').addEventListener('click', function(e) {
  var b = e.target.closest('button[data-action]');
  if (!b || b.disabled) return;
  var container = b.getAttribute('data-container');
  var action = b.getAttribute('data-action');
  var idAttr = b.getAttribute('data-id');
  if (CONFIRM_ACTIONS[action] &&
      !confirm('Run "' + action + '" on ' + container + '?')) return;
  var id = idAttr === null ? null : parseInt(idAttr, 10);
  pendingAction = { container: container, action: action };
  delete lastResult[container];
  render();
  fetch('/api/action', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ container: container, action: action, id: id })
  })
    .then(function(r) { return r.json(); })
    .then(function(res) {
      pendingAction = null;
      lastResult[container] = res;
      refresh();
    })
    .catch(function(err) {
      pendingAction = null;
      lastResult[container] = { action: action, ok: false, rc: -1, output: String(err) };
      render();
    });
});
refresh();
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    server_version = "BonsaiMonitor/2.0"
    sys_version = ""

    def _send(self, code, body, content_type):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, code, obj):
        self._send(code, json.dumps(obj).encode("utf-8"),
                   "application/json")

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/api/state":
            self._send_json(200, get_state())
        else:
            self._send(404, b"not found", "text/plain; charset=utf-8")

    def do_POST(self):
        path = self.path.split("?")[0]
        if path != "/api/action":
            self._send(404, b"not found", "text/plain; charset=utf-8")
            return
        # Only JSON bodies are accepted: a cross-origin form post cannot
        # set this content type without a (preflighted) CORS request, and
        # the server binds to localhost by default.
        ctype = self.headers.get("Content-Type", "")
        if not ctype.lower().startswith("application/json"):
            self._send_json(415, {"ok": False,
                                  "error": "Content-Type must be application/json"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > 4096:
            self._send_json(400, {"ok": False, "error": "bad content length"})
            return
        try:
            req = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send_json(400, {"ok": False, "error": "invalid JSON body"})
            return
        container = req.get("container")
        action = req.get("action")
        if not isinstance(container, str) or not isinstance(action, str):
            self._send_json(400, {"ok": False, "error": "container/action must be strings"})
            return
        # The container must be one we actually see: this keeps the endpoint
        # from being pointed at arbitrary containers.
        known = [c["name"] for c in get_state().get("containers", [])]
        if container not in known:
            self._send_json(400, {"ok": False,
                                  "error": "unknown container: " + container,
                                  "known": known})
            return
        event_id = req.get("id")
        if action == REQUEUE_ACTION:
            if isinstance(event_id, str) and event_id.isdigit():
                event_id = int(event_id)
        ok, rc, output = run_action(container, action, event_id)
        get_state(force=True)  # so the next page refresh shows the new state
        if ok:
            code = 200
        elif rc == 2:
            code = 400  # refused input (unknown action / bad id)
        elif rc == 3:
            code = 500  # manage.sh not found
        else:
            code = 200  # the action ran but manage.sh exited non-zero
        self._send_json(code,
                        {"ok": ok, "rc": rc, "output": output,
                         "container": container, "action": action})

    def log_message(self, fmt, *args):
        # Keep the server log quiet: 404 responses (stray probes, stale
        # favicons, ...) are not logged; everything else goes to stderr.
        # The status code is in the rendered line, not in fmt (which is
        # BaseHTTPRequestHandler's constant '"%s" %s %s' template), so we
        # must filter after formatting: request lines look like
        # '"GET /x HTTP/1.1" 404 -'.
        line = fmt % args
        if re.search(r'"\s+404\s', line):
            return
        sys.stderr.write("[monitor] " + line + "\n")


def main():
    print(f"Starting Bonsai monitor on http://{BIND}:{PORT}/ "
          f"(poll every {INTERVAL:g}s, containers matching {NAME_RE.pattern!r}, "
          f"actions via {os.path.abspath(MANAGE_SH)})",
          flush=True)
    server = ThreadingHTTPServer((BIND, PORT), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()