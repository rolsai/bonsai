#!/usr/bin/env python3
"""Bonsai Monitor.

A small host-side service that watches all local Docker containers running a
Bonsai runner and shows, on a localhost web page, the current state of each
runner's event queue (pending / processing / done / failed).

By default it matches container names that start with ``bonsai_``/``bonsai-``
or end with ``_bonsai``/``-bonsai`` (see ``BONSAI_MONITOR_MATCH``).

For every matching container the monitor runs a read-only query *inside* the
container (``docker exec ... python3``) against the SQLite queue at
``/opt/bonsai/db/bonsai.db`` - no volumes or mounts needed.

Configuration (environment variables, all optional):
    BONSAI_MONITOR_PORT      HTTP port                    (default 8889)
    BONSAI_MONITOR_BIND      bind address                 (default 127.0.0.1)
    BONSAI_MONITOR_INTERVAL  polling interval, seconds    (default 5)
    BONSAI_MONITOR_DB        queue path inside container  (default /opt/bonsai/db/bonsai.db)
    BONSAI_MONITOR_MATCH     container-name regex         (default see above)

Endpoints:
    /            the dashboard (auto-refreshes every ``BONSAI_MONITOR_INTERVAL`` s)
    /api/state   the same data as JSON (handy for scripting)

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
from string import Template

PORT = int(os.environ.get("BONSAI_MONITOR_PORT", "8889"))
BIND = os.environ.get("BONSAI_MONITOR_BIND", "127.0.0.1")
INTERVAL = float(os.environ.get("BONSAI_MONITOR_INTERVAL", "5"))
DB_PATH = os.environ.get("BONSAI_MONITOR_DB", "/opt/bonsai/db/bonsai.db")
NAME_RE = re.compile(os.environ.get(
    "BONSAI_MONITOR_MATCH", r"^(bonsai[_-])|([_-]bonsai$)"))

# Read-only query executed inside each runner container. It prints one JSON
# object on stdout; the monitor parses it. The queue file is read with
# mode="file:" so a stopped-but-existing file is fine, and a missing file or
# table is reported as an error instead of crashing the monitor.
QUERY_SCRIPT = """\
import json, os, sqlite3
db = os.environ.get("BONSAI_MONITOR_DB", "/opt/bonsai/db/bonsai.db")
out = {
    "exists": os.path.exists(db),
    "counts": {"pending": 0, "processing": 0, "done": 0, "failed": 0},
    "total": 0,
    "processing": [],
    "recent": [],
    "error": None,
}
if not out["exists"]:
    out["error"] = "queue not found: " + db
    print(json.dumps(out))
    raise SystemExit
try:
    # mode=rwc: read/write, never create the file (existence already checked).
    conn = sqlite3.connect("file:" + db + "?mode=rwc", uri=True)
    conn.row_factory = sqlite3.Row
    # Idempotent schema (same as enqueue.py/listener.py) so a runner that has
    # not seen any event yet still yields an empty, valid report.
    conn.executescript(\"\"\"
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
    \"\"\")
    out["total"] = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    for st in out["counts"]:
        out["counts"][st] = conn.execute(
            "SELECT COUNT(*) FROM events WHERE status=?", (st,)).fetchone()[0]
    sel = ("SELECT id, event_name, action, repo_full_name, subject_type, "
           "subject_number, subject_url, sender_login, received_at, status "
           "FROM events ")
    out["processing"] = [dict(r) for r in conn.execute(
        sel + "WHERE status='processing' ORDER BY id").fetchall()]
    out["recent"] = [dict(r) for r in conn.execute(
        sel + "ORDER BY id DESC LIMIT 5").fetchall()]
except Exception as exc:
    out["error"] = str(exc)
print(json.dumps(out))
"""

# ---------------------------------------------------------------------------
# Docker state collection
# ---------------------------------------------------------------------------

_cache = {"state": None, "at": 0.0}
_lock = threading.Lock()


def docker_ps():
    """Return (containers, error). containers is a list of dicts for the
    matching containers only."""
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
            })
    found.sort(key=lambda c: c["name"])
    return found, None


def query_container(container):
    """Run the read-only queue query inside one container."""
    try:
        proc = subprocess.run(
            ["docker", "exec", "-i", "-e", "BONSAI_MONITOR_DB=" + DB_PATH,
             container["name"], "python3", "-"],
            input=QUERY_SCRIPT, capture_output=True, text=True, timeout=15)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return {"error": f"docker exec failed: {exc}"}
    if proc.returncode != 0:
        hint = "container is not running" if "not running" in proc.stderr \
            else (proc.stderr.strip() or "docker exec failed")[:300]
        return {"error": hint}
    try:
        return json.loads(proc.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"error": "unexpected response from container: "
                         + proc.stdout.strip()[:200]}


def collect_state():
    containers, docker_error = docker_ps()
    for c in containers:
        c.update(query_container(c))
    return {
        "generated_at": time.time(),
        "interval": INTERVAL,
        "docker_error": docker_error,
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
# HTTP server
# ---------------------------------------------------------------------------

PAGE = Template("""\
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
  .runner h2 { margin: 0 0 8px; font-size: 17px; display: flex; gap: 10px; align-items: center; }
  .dstatus { font-size: 12px; font-weight: 400; color: #77706a; }
  .dstatus.running { color: #2e7d32; }
  .dstatus.exited { color: #b71c1c; }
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
</style>
</head>
<body>
<header>
  <h1>🌳 Bonsai Monitor</h1>
  <div id="meta">loading…</div>
</header>
<div id="app"><p class="muted">Loading…</p></div>
<script>
function esc(x) {
  return String(x === null || x === undefined ? '' : x).replace(
    /[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function chip(status, n) {
  return '<span class="chip ' + status + '">' + n + ' ' + status + '</span>';
}
function subjectCell(ev) {
  if (ev.subject_type) {
    var label = (ev.subject_type === 'pull_request' ? 'PR ' : 'Issue ') + '#' + ev.subject_number;
    return ev.subject_url
      ? '<a href="' + esc(ev.subject_url) + '" target="_blank">' + esc(label) + '</a>'
      : esc(label);
  }
  return esc(ev.repo_full_name || '-');
}
function eventLine(ev) {
  var subj = ev.subject_type
    ? (ev.subject_type === 'pull_request' ? 'PR #' + ev.subject_number : 'Issue #' + ev.subject_number)
    : (ev.repo_full_name || 'event');
  var link = ev.subject_url ? '<a href="' + esc(ev.subject_url) + '" target="_blank">' + esc(subj) + '</a>' : esc(subj);
  return '<div class="ev"><span class="ev-id">#' + ev.id + '</span> ' + link +
    ' <span class="ev-meta">' + esc(ev.event_name) + (ev.action ? ' / ' + esc(ev.action) : '') +
    (ev.sender_login ? ' · ' + esc(ev.sender_login) : '') + ' · ' + esc(ev.received_at) + '</span></div>';
}
function runnerCard(c) {
  var h = '<section class="runner">';
  var running = c.docker_status.toLowerCase().indexOf('up') === 0;
  h += '<h2>' + esc(c.name) + ' <span class="dstatus ' + (running ? 'running' : 'exited') + '">' + esc(c.docker_status) + '</span></h2>';
  if (c.error) { h += '<p class="err">' + esc(c.error) + '</p></section>'; return h; }
  h += '<p style="margin:4px 0">' +
    chip('pending', c.counts.pending) + ' ' + chip('processing', c.counts.processing) + ' ' +
    chip('done', c.counts.done) + ' ' + chip('failed', c.counts.failed) +
    ' <span class="total">' + c.total + ' total events</span></p>';
  if (c.processing && c.processing.length) {
    h += '<h3>Processing now</h3>';
    c.processing.forEach(function(ev) { h += eventLine(ev); });
  }
  if (c.recent && c.recent.length) {
    h += '<h3>Last 5 events</h3><table><tr><th>id</th><th>subject</th><th>event</th><th>status</th><th>received (UTC)</th></tr>';
    c.recent.forEach(function(ev) {
      h += '<tr><td>#' + ev.id + '</td><td>' + subjectCell(ev) + '</td><td>' +
        esc(ev.event_name) + ' ' + esc(ev.action) + '</td><td>' + esc(ev.status) + '</td><td>' +
        esc(ev.received_at) + '</td></tr>';
    });
    h += '</table>';
  } else {
    h += '<p class="muted">No events recorded yet.</p>';
  }
  h += '</section>';
  return h;
}
function refresh() {
  fetch('/api/state', { cache: 'no-store' })
    .then(function(r) { return r.json(); })
    .then(function(s) {
      var app = document.getElementById('app');
      document.getElementById('meta').textContent =
        'Updated ' + new Date(s.generated_at * 1000).toLocaleString() + ' · refreshes every ' + s.interval + 's';
      if (s.docker_error) {
        app.innerHTML = '<p class="err">Docker: ' + esc(s.docker_error) + '</p>';
        return;
      }
      if (!s.containers.length) {
        app.innerHTML = '<p class="muted">No Bonsai runners found. The monitor looks for containers ' +
          'named <code>bonsai_*</code> / <code>bonsai-*</code> / <code>*_bonsai</code> / <code>*-bonsai</code>.</p>';
        return;
      }
      var t = { pending: 0, processing: 0, done: 0, failed: 0 };
      s.containers.forEach(function(c) {
        if (c.counts) {
          t.pending += c.counts.pending || 0;
          t.processing += c.counts.processing || 0;
          t.done += c.counts.done || 0;
          t.failed += c.counts.failed || 0;
        }
      });
      app.innerHTML = '<div class="summary">' + chip('pending', t.pending) + ' ' +
        chip('processing', t.processing) + ' ' + chip('done', t.done) + ' ' + chip('failed', t.failed) +
        ' <span class="total">' + s.containers.length + ' runner(s)</span></div>';
      s.containers.forEach(function(c) { app.innerHTML += runnerCard(c); });
    })
    .catch(function(e) {
      document.getElementById('app').innerHTML =
        '<p class="err">Cannot reach monitor: ' + esc(e) + '</p>';
    });
}
refresh();
setInterval(refresh, $interval_ms);
</script>
</body>
</html>
""")


class Handler(BaseHTTPRequestHandler):
    server_version = "BonsaiMonitor/1.0"
    sys_version = ""

    def _send(self, code, body, content_type):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            body = PAGE.substitute(
                interval_ms=int(INTERVAL * 1000), interval=INTERVAL
            ).encode("utf-8")
            self._send(200, body, "text/html; charset=utf-8")
        elif path == "/api/state":
            state = get_state()
            self._send(200, json.dumps(state).encode("utf-8"), "application/json")
        else:
            self._send(404, b"not found", "text/plain; charset=utf-8")

    def log_message(self, fmt, *args):
        # Keep the server log quiet; only print errors.
        if "404" not in fmt:
            sys.stderr.write("[monitor] " + fmt % args + "\n")


def main():
    print(f"Starting Bonsai monitor on http://{BIND}:{PORT}/ "
          f"(poll every {INTERVAL:g}s, containers matching {NAME_RE.pattern!r})",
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