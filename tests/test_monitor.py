#!/usr/bin/env python3
"""Tests for the Bonsai monitor (bonsai/monitor/monitor.py, issue #5).

Covers the monitor's public contract:

- ``docker_ps`` / ``container_meta``: container listing and metadata via the
  docker CLI, exercised with a stub docker binary (no Docker needed);
- the read-only in-container probe (``PROBE_SCRIPT``): run for real against a
  seeded v2 database - queue counts, per-subject flows with pending messages
  per role and sessions, recent messages - plus the pre-v2 and missing-DB
  paths, and ``/proc`` attribution of fake ``opencode run`` processes to
  role + subject;
- ``run_action``: the manage.sh action whitelist, its input validation and
  the manage.sh invocation (stub manage.sh);
- ``get_state``: the once-per-interval collection cache;
- the HTTP API (``/``, ``/api/state``, ``/api/action``): content-type, body,
  container and action validation, the rc -> HTTP status mapping, the
  dashboard's interval-honoring refresh contract, and the quiet request log
  (404 lines are filtered from stderr);
- ``start.sh`` / ``stop.sh``: the documented entry points, end to end.

The tests are hermetic: no network, no Docker daemon, no pytest. Where a
result depends on processes actually running on the host (the probe's /proc
scan), assertions are made about the processes this test started, looked up
by pid - so the suite is correct on a quiet CI runner and on a live bonsai
host at the same time.

Run:  python3 tests/test_monitor.py
"""

import importlib.util
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
MONITOR_DIR = os.path.join(REPO_ROOT, "bonsai", "monitor")

sys.path.insert(0, os.path.join(REPO_ROOT, "bonsai", "scripts"))
import schema  # noqa: E402


def _load_monitor():
    spec = importlib.util.spec_from_file_location(
        "bonsai_monitor", os.path.join(MONITOR_DIR, "monitor.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


monitor = _load_monitor()

# The state strings the probe's service detection can report.
SERVICE_STATES = {"running", "paused", "stopped",
                  "configured-running", "configured-stopped", "not-registered"}


def write_exec(path, body):
    """Write an executable /bin/sh script at path."""
    with open(path, "w") as fh:
        fh.write("#!/bin/sh\n" + body)
    os.chmod(path, 0o755)


class SandboxTest(unittest.TestCase):
    """Base: a throwaway directory, removed after each test."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bonsai-monitor-test-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# docker_ps / container_meta (stub docker binary)
# ---------------------------------------------------------------------------

class DockerCliTest(SandboxTest):
    def setUp(self):
        super().setUp()
        self.bindir = os.path.join(self.tmp, "bin")
        os.makedirs(self.bindir)
        self._saved_path = os.environ.get("PATH")
        os.environ["PATH"] = self.bindir + os.pathsep + (self._saved_path or "")

    def tearDown(self):
        os.environ["PATH"] = self._saved_path
        super().tearDown()

    def stub_docker(self, body):
        write_exec(os.path.join(self.bindir, "docker"), body)

    def test_ps_filters_matches_and_detects_running(self):
        self.stub_docker(
            'if [ "$1" != "ps" ]; then exit 9; fi\n'
            "printf 'bonsai_a\\tUp 2 hours\\tbonsai:latest\\n'\n"
            "printf 'my-bonsai\\tExited (137) 5 minutes ago\\tbonsai:latest\\n'\n"
            "printf 'unrelated\\tUp 1 hour\\tother:latest\\n'\n"
            "printf 'zz_bonsai\\tCreated\\tbonsai:latest\\n'\n"
        )
        found, err = monitor.docker_ps()
        self.assertIsNone(err)
        # only bonsai_-prefixed / -bonsai-suffixed names, sorted by name
        self.assertEqual([c["name"] for c in found],
                         ["bonsai_a", "my-bonsai", "zz_bonsai"])
        self.assertEqual([c["running"] for c in found], [True, False, False])
        self.assertEqual(found[0]["docker_status"], "Up 2 hours")
        self.assertEqual(found[0]["image"], "bonsai:latest")

    def test_ps_missing_cli_is_reported(self):
        os.environ["PATH"] = self.bindir  # no docker anywhere
        found, err = monitor.docker_ps()
        self.assertEqual(found, [])
        self.assertIn("not found", err)

    def test_ps_cli_failure_is_reported(self):
        self.stub_docker(
            'echo "Cannot connect to the Docker daemon" >&2\nexit 1\n')
        found, err = monitor.docker_ps()
        self.assertEqual(found, [])
        self.assertIn("Cannot connect", err)

    def test_container_meta_reads_env(self):
        self.stub_docker(
            'if [ "$1" != "inspect" ]; then exit 9; fi\n'
            "printf 'PATH=/usr/bin\\n'\n"
            "printf 'BONSAI_REPO=rolsai/demo\\n'\n"
            "printf 'BONSAI_RUNNER_NAME=runner-1\\n'\n"
        )
        meta = monitor.container_meta("bonsai_a")
        self.assertEqual(meta, {"repo": "rolsai/demo", "runner_name": "runner-1"})

    def test_container_meta_failure_yields_empty(self):
        self.stub_docker("exit 1\n")
        self.assertEqual(monitor.container_meta("bonsai_a"),
                         {"repo": "", "runner_name": ""})


# ---------------------------------------------------------------------------
# run_action (stub manage.sh)
# ---------------------------------------------------------------------------

class RunActionTest(SandboxTest):
    def setUp(self):
        super().setUp()
        self.log = os.path.join(self.tmp, "manage.calls")
        self.manage = os.path.join(self.tmp, "manage.sh")
        write_exec(self.manage,
                   'printf \'%s\\n\' "$*" >> "$STUB_MANAGE_LOG"\n'
                   'echo "stub-manage output"\n'
                   'exit "${STUB_MANAGE_RC:-0}"\n')
        self._saved_manage = monitor.MANAGE_SH
        self._saved_log = os.environ.get("STUB_MANAGE_LOG")
        self._saved_rc = os.environ.get("STUB_MANAGE_RC")
        monitor.MANAGE_SH = self.manage
        os.environ["STUB_MANAGE_LOG"] = self.log

    def tearDown(self):
        monitor.MANAGE_SH = self._saved_manage
        for key, val in (("STUB_MANAGE_LOG", self._saved_log),
                         ("STUB_MANAGE_RC", self._saved_rc)):
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        super().tearDown()

    def calls(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as fh:
            return [line.rstrip("\n") for line in fh]

    def test_unknown_action_is_refused(self):
        ok, rc, out = monitor.run_action("bonsai_a", "rm-rf-everything")
        self.assertFalse(ok)
        self.assertEqual(rc, 2)
        self.assertIn("unknown action", out)
        self.assertEqual(self.calls(), [])

    def test_requeue_requires_non_negative_integer_id(self):
        for bad in (None, "3", -1, 1.5):
            ok, rc, out = monitor.run_action(
                "bonsai_a", monitor.REQUEUE_ACTION, bad)
            self.assertFalse(ok, "id %r must be refused" % (bad,))
            self.assertEqual(rc, 2)
        self.assertEqual(self.calls(), [])

    def test_requeue_runs_db_set_pending(self):
        ok, rc, _ = monitor.run_action(
            "bonsai_a", monitor.REQUEUE_ACTION, 7)
        self.assertTrue(ok)
        self.assertEqual(rc, 0)
        self.assertEqual(self.calls(), ["-c bonsai_a db set 7 pending"])

    def test_whitelisted_actions_map_to_manage_operations(self):
        expected = {
            "container-start": "-c bonsai_a start",
            "container-stop": "-c bonsai_a stop",
            "container-restart": "-c bonsai_a restart",
            "orchestrator-start": "-c bonsai_a orchestrator start",
            "orchestrator-stop": "-c bonsai_a orchestrator stop",
            "orchestrator-restart": "-c bonsai_a orchestrator restart",
            "listener-start": "-c bonsai_a listener start",
            "listener-stop": "-c bonsai_a listener stop",
            "listener-restart": "-c bonsai_a listener restart",
            "runner-start": "-c bonsai_a runner start",
            "runner-stop": "-c bonsai_a runner stop",
            "runner-restart": "-c bonsai_a runner restart",
            "agent-stop": "-c bonsai_a agent stop",
            "queue-clear": "-c bonsai_a db clear",
            "destroy": "-c bonsai_a destroy --force",
        }
        self.assertEqual(set(expected), set(monitor.ACTIONS))
        for action, want in expected.items():
            ok, rc, _ = monitor.run_action("bonsai_a", action)
            self.assertTrue(ok, action)
            self.assertEqual(rc, 0, action)
            self.assertEqual(self.calls()[-1], want, action)

    def test_missing_manage_sh_is_reported(self):
        monitor.MANAGE_SH = os.path.join(self.tmp, "no-such", "manage.sh")
        ok, rc, out = monitor.run_action("bonsai_a", "container-start")
        self.assertFalse(ok)
        self.assertEqual(rc, 3)
        self.assertIn("manage.sh not found", out)

    def test_nonzero_exit_is_propagated(self):
        os.environ["STUB_MANAGE_RC"] = "7"
        ok, rc, out = monitor.run_action("bonsai_a", "container-stop")
        self.assertFalse(ok)
        self.assertEqual(rc, 7)
        self.assertIn("stub-manage output", out)


# ---------------------------------------------------------------------------
# get_state collection cache
# ---------------------------------------------------------------------------

class GetStateCacheTest(unittest.TestCase):
    def setUp(self):
        self._saved = (monitor.docker_ps, monitor._cache)
        self.calls = 0

        def fake_ps():
            self.calls += 1
            return [], None

        monitor.docker_ps = fake_ps
        monitor._cache = {"state": None, "at": 0.0}

    def tearDown(self):
        monitor.docker_ps, monitor._cache = self._saved

    def test_recollects_at_most_once_per_interval(self):
        first = monitor.get_state()
        second = monitor.get_state()
        self.assertIs(first, second)
        self.assertEqual(self.calls, 1)
        # once the interval has passed, the next call re-collects
        monitor._cache["at"] = time.time() - monitor.INTERVAL - 1
        monitor.get_state()
        self.assertEqual(self.calls, 2)

    def test_force_bypasses_the_cache(self):
        monitor.get_state()
        monitor.get_state(force=True)
        self.assertEqual(self.calls, 2)


# ---------------------------------------------------------------------------
# PROBE_SCRIPT: the read-only in-container probe, run for real
# ---------------------------------------------------------------------------

class ProbeScriptTest(SandboxTest):
    def setUp(self):
        super().setUp()
        self.db = os.path.join(self.tmp, "bonsai.db")
        self._fake_agents = []

    def tearDown(self):
        for proc in self._fake_agents:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        super().tearDown()

    def run_probe(self, db_path):
        """Run the probe exactly as the monitor does: python3 - < PROBE."""
        env = dict(os.environ)
        env["BONSAI_MONITOR_DB"] = db_path
        proc = subprocess.run(
            [sys.executable, "-"], input=monitor.PROBE_SCRIPT,
            capture_output=True, text=True, timeout=30, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def seed_v2_db(self):
        """A database with the full v2 schema and known contents."""
        conn = sqlite3.connect(self.db)
        schema.init(conn)
        now = "2026-12-25T00:00:00Z"
        statuses = ["pending", "pending", "processing",
                    "done", "done", "done", "failed"]
        for i, status in enumerate(statuses, 1):
            conn.execute(
                "INSERT INTO events (received_at, event_name, action,"
                " repo_full_name, subject_type, subject_number, subject_url,"
                " sender_login, payload, status) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (now, "issues", "opened", "rolsai/demo", "issue", i,
                 "https://github.com/rolsai/demo/issues/%d" % i,
                 "human-user", "{}", status))
        conn.execute(
            "INSERT INTO agent_issues (subject_type, subject_number,"
            " repo_full_name, workflow, state, work_branch, exchange_count,"
            " pending_role, issue_url, issue_title, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("issue", 5, "rolsai/demo", "dev", "active", "bonsai/issue-5", 3,
             "", "https://github.com/rolsai/demo/issues/5",
             "Add the monitor", now, now))
        conn.execute(
            "INSERT INTO agent_issues (subject_type, subject_number,"
            " repo_full_name, workflow, state, work_branch, exchange_count,"
            " pending_role, issue_url, issue_title, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("pull_request", 8, "rolsai/demo", "review", "waiting_human",
             "bonsai/pr-8", 1, "reviewer",
             "https://github.com/rolsai/demo/pull/8", "Fix the save bug",
             now, now))
        messages = [
            # (subject_type, number, sender, recipient, body, status)
            ("issue", 5, "implementer", "tester",
             "implemented on bonsai/issue-5", "pending"),
            ("issue", 5, "tester", "implementer", "please fix line 3",
             "pending"),
            ("issue", 5, "implementer", "reviewer", "ready for review",
             "pending"),
            ("issue", 5, "reviewer", "implementer", "old feedback", "consumed"),
            ("pull_request", 8, "reviewer", "human", "reviewed, lgtm",
             "pending"),
            ("issue", 5, "implementer", "tester", "X" * 200, "pending"),
        ]
        for st, num, sender, recipient, body, status in messages:
            conn.execute(
                "INSERT INTO agent_messages (subject_type, subject_number,"
                " sender, recipient, body, thread_id, status, created_at)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (st, num, sender, recipient, body, 0, status, now))
        for role in ("implementer", "tester"):
            conn.execute(
                "INSERT INTO agent_sessions (subject_type, subject_number,"
                " role, session_id) VALUES (?,?,?,?)",
                ("issue", 5, role, "ses_" + role))
        conn.execute(
            "INSERT INTO agent_sessions (subject_type, subject_number,"
            " role, session_id) VALUES (?,?,?,?)",
            ("pull_request", 8, "reviewer", "ses_reviewer"))
        conn.commit()
        conn.close()

    def start_fake_agent(self, role, subject_type, subject_number,
                         resumed=False):
        """Start a process that looks like an ``opencode run`` wake-up.

        The command line carries the role and the subject exactly like the
        orchestrator's wake-up prompt does, so the probe must attribute it.
        """
        bindir = os.path.join(
            self.tmp, "fake-bin-%s-%d" % (role, len(self._fake_agents)))
        os.makedirs(bindir)
        opencode = os.path.join(bindir, "opencode")
        write_exec(opencode, "sleep 300\n")
        kind = "issue" if subject_type == "issue" else "pull request"
        prompt = (
            "You are an autonomous agent working in the GitHub repository "
            "rolsai/demo.\n"
            "\n"
            "Your role: %s. Start by reading AGENTS.md at the repository "
            "root,\n"
            "Subject: %s #%d \u2014 https://github.com/rolsai/demo/%s\n"
            % (role, kind, subject_number,
               "issues" if subject_type == "issue" else "pull")
        )
        argv = [opencode, "run", "--format", "json"]
        if resumed:
            argv += ["--session", "ses_fake_" + role]
        argv.append(prompt)
        proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                start_new_session=True)
        self._fake_agents.append(proc)
        return proc

    # -- database-driven sections -----------------------------------------

    def test_probe_reads_queue_flows_and_messages(self):
        self.seed_v2_db()
        out = self.run_probe(self.db)
        self.assertIsNone(out["error"])

        # Event queue: counts per status, total, the processing event and
        # the 5 most recent ones (newest first).
        queue = out["queue"]
        self.assertTrue(queue["exists"])
        self.assertEqual(queue["counts"],
                         {"pending": 2, "processing": 1, "done": 3,
                          "failed": 1})
        self.assertEqual(queue["total"], 7)
        self.assertEqual([ev["id"] for ev in queue["processing"]], [3])
        self.assertEqual(queue["processing"][0]["event_name"], "issues")
        self.assertEqual([ev["id"] for ev in queue["recent"]],
                         [7, 6, 5, 4, 3])

        # Agent flows: one per subject, with pending messages per role and
        # the roles that have an OpenCode session.
        self.assertEqual(len(out["flows"]), 2)
        dev = next(f for f in out["flows"] if f["subject_number"] == 5)
        self.assertEqual(dev["subject_type"], "issue")
        self.assertEqual(dev["workflow"], "dev")
        self.assertEqual(dev["state"], "active")
        self.assertEqual(dev["work_branch"], "bonsai/issue-5")
        self.assertEqual(dev["exchange_count"], 3)
        self.assertEqual(dev["issue_title"], "Add the monitor")
        self.assertEqual(dev["pending"],
                         {"implementer": 1, "tester": 2, "reviewer": 1,
                          "human": 0})
        self.assertEqual(sorted(dev["sessions"]), ["implementer", "tester"])
        self.assertIsInstance(dev["awake"], list)
        review = next(f for f in out["flows"] if f["subject_number"] == 8)
        self.assertEqual(review["subject_type"], "pull_request")
        self.assertEqual(review["workflow"], "review")
        self.assertEqual(review["state"], "waiting_human")
        self.assertEqual(review["pending"],
                         {"implementer": 0, "tester": 0, "reviewer": 0,
                          "human": 1})
        self.assertEqual(review["sessions"], ["reviewer"])

        # Recent messages: the 6 most recent, newest first, bodies capped
        # at 140 chars.
        self.assertEqual([m["id"] for m in out["messages"]],
                         [6, 5, 4, 3, 2, 1])
        self.assertEqual(out["messages"][0]["sender"], "implementer")
        self.assertEqual(len(out["messages"][0]["body"]), 140)

        # Services: the three known services, each with a valid state.
        self.assertEqual(set(out["services"]),
                         {"orchestrator", "listener", "runner"})
        for kind, state in out["services"].items():
            self.assertIn(state, SERVICE_STATES, kind)

    def test_pre_v2_database_still_reports_the_queue(self):
        # v2 tables absent: flows and messages come back empty, the queue
        # (pre-v2) still works.
        conn = sqlite3.connect(self.db)
        schema.init(conn)
        for table in ("agent_issues", "agent_messages", "agent_sessions"):
            conn.execute("DROP TABLE " + table)
        conn.execute(
            "INSERT INTO events (received_at, event_name, action,"
            " repo_full_name, payload) VALUES (?,?,?,?,?)",
            ("2026-12-25T00:00:00Z", "issues", "opened", "rolsai/demo", "{}"))
        conn.commit()
        conn.close()
        out = self.run_probe(self.db)
        self.assertIsNone(out["error"])
        self.assertEqual(out["flows"], [])
        self.assertEqual(out["messages"], [])
        self.assertEqual(out["queue"]["counts"]["pending"], 1)
        self.assertEqual(out["queue"]["total"], 1)

    def test_missing_database_is_reported_as_error(self):
        out = self.run_probe(os.path.join(self.tmp, "no-such.db"))
        self.assertIsNotNone(out["error"])
        self.assertIn("database not found", out["error"])

    # -- /proc-driven section ----------------------------------------------

    def test_awake_agents_are_attributed_to_role_and_subject(self):
        self.seed_v2_db()
        plain = self.start_fake_agent("implementer", "issue", 5)
        resumed = self.start_fake_agent("reviewer", "pull_request", 8,
                                        resumed=True)
        out = self.run_probe(self.db)
        by_pid = {agent["pid"]: agent for agent in out["agents"]}
        self.assertIn(plain.pid, by_pid)
        self.assertIn(resumed.pid, by_pid)
        agent = by_pid[plain.pid]
        self.assertEqual(agent["role"], "implementer")
        self.assertEqual(agent["subject_type"], "issue")
        self.assertEqual(agent["subject_number"], 5)
        self.assertFalse(agent["resumed"])
        agent = by_pid[resumed.pid]
        self.assertEqual(agent["role"], "reviewer")
        self.assertEqual(agent["subject_type"], "pull_request")
        self.assertEqual(agent["subject_number"], 8)
        self.assertTrue(agent["resumed"])
        # ... and the flows they belong to show them awake.
        flows = {f["subject_number"]: f for f in out["flows"]}
        self.assertIn("implementer", flows[5]["awake"])
        self.assertIn("reviewer", flows[8]["awake"])


# ---------------------------------------------------------------------------
# HTTP API
# ---------------------------------------------------------------------------

def _canned_probe():
    return {
        "services": {"orchestrator": "running", "listener": "running",
                     "runner": "configured-running"},
        "agents": [],
        "queue": {"exists": True,
                  "counts": {"pending": 1, "processing": 0, "done": 2,
                             "failed": 0},
                  "total": 3, "processing": [], "recent": []},
        "flows": [], "messages": [], "error": None,
    }


class _StderrCapture:
    """Thread-safe stand-in for sys.stderr that records writes."""

    def __init__(self):
        self._lock = threading.Lock()
        self._parts = []

    def write(self, text):
        with self._lock:
            self._parts.append(text)

    def text(self):
        with self._lock:
            return "".join(self._parts)


class HttpApiTest(SandboxTest):
    CONTAINERS = [
        {"name": "bonsai_test", "docker_status": "Up 5 minutes",
         "image": "bonsai:latest", "running": True},
        {"name": "bonsai_stopped", "docker_status": "Exited (0) an hour ago",
         "image": "bonsai:latest", "running": False},
    ]

    def setUp(self):
        super().setUp()
        self.log = os.path.join(self.tmp, "manage.calls")
        self.manage = os.path.join(self.tmp, "manage.sh")
        write_exec(self.manage,
                   'printf \'%s\\n\' "$*" >> "$STUB_MANAGE_LOG"\n'
                   'echo "stub-manage output"\n'
                   'exit "${STUB_MANAGE_RC:-0}"\n')
        self._saved = {
            "docker_ps": monitor.docker_ps,
            "container_meta": monitor.container_meta,
            "probe_container": monitor.probe_container,
            "MANAGE_SH": monitor.MANAGE_SH,
            "INTERVAL": monitor.INTERVAL,
            "_cache": monitor._cache,
        }
        self._saved_env = {
            key: os.environ.get(key)
            for key in ("STUB_MANAGE_LOG", "STUB_MANAGE_RC")
        }
        monitor.docker_ps = lambda: ([dict(c) for c in self.CONTAINERS], None)
        monitor.container_meta = lambda name: {"repo": "rolsai/demo",
                                               "runner_name": ""}
        monitor.probe_container = lambda name: _canned_probe()
        monitor.MANAGE_SH = self.manage
        monitor._cache = {"state": None, "at": 0.0}
        os.environ["STUB_MANAGE_LOG"] = self.log

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), monitor.Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever,
                         daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        for key, val in self._saved.items():
            setattr(monitor, key, val)
        for key, val in self._saved_env.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        super().tearDown()

    # -- helpers -----------------------------------------------------------

    def request(self, method, path, body=None, raw=None,
                content_type="application/json"):
        url = "http://127.0.0.1:%d%s" % (self.port, path)
        if raw is not None:
            data = raw
        elif body is not None:
            data = json.dumps(body).encode("utf-8")
        else:
            data = None
        req = urllib.request.Request(url, data=data, method=method)
        if data is not None and content_type is not None:
            req.add_header("Content-Type", content_type)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.read(), resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), exc.headers.get("Content-Type", "")

    def calls(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as fh:
            return [line.rstrip("\n") for line in fh]

    # -- GET ----------------------------------------------------------------

    def test_dashboard_page_is_served(self):
        code, body, ctype = self.request("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn("text/html", ctype)
        self.assertIn("Bonsai Monitor", body.decode("utf-8"))

    def test_index_html_is_an_alias(self):
        code, _, _ = self.request("GET", "/index.html")
        self.assertEqual(code, 200)

    def test_unknown_path_is_404(self):
        code, _, _ = self.request("GET", "/nope")
        self.assertEqual(code, 404)

    def test_dashboard_page_has_no_fixed_period_refresh_timer(self):
        # The page refreshes through the refresh()/scheduleRefresh() chain,
        # which takes its period from the interval the API reports. A second
        # hard-coded timer (the old setInterval(refresh, 5000)) fought that
        # chain and forced a 5 s refresh regardless of the configured
        # BONSAI_MONITOR_INTERVAL, so the page must not contain one.
        code, body, _ = self.request("GET", "/")
        self.assertEqual(code, 200)
        self.assertNotIn("setInterval", body.decode("utf-8"))

    def test_state_endpoint_reports_the_configured_interval(self):
        # The dashboard's refresh chain schedules itself from this value,
        # which is what makes the page honor BONSAI_MONITOR_INTERVAL.
        monitor.INTERVAL = 7.0  # restored by tearDown via self._saved
        code, body, _ = self.request("GET", "/api/state")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["interval"], 7.0)

    def test_server_log_skips_404_request_lines(self):
        # log_message() filters on the rendered line: 404 responses (stray
        # probes, stale favicons, ...) leave no trace in the server log,
        # every other request line still goes to stderr.
        capture = _StderrCapture()
        saved_stderr = sys.stderr
        sys.stderr = capture
        try:
            code, _, _ = self.request("GET", "/nope")
            self.assertEqual(code, 404)
            code, _, _ = self.request("GET", "/api/state")
            self.assertEqual(code, 200)
        finally:
            sys.stderr = saved_stderr
        logged = capture.text()
        self.assertNotIn("404", logged)
        self.assertIn("[monitor]", logged)
        self.assertIn("/api/state", logged)

    def test_state_endpoint_reports_containers(self):
        code, body, _ = self.request("GET", "/api/state")
        self.assertEqual(code, 200)
        state = json.loads(body)
        for key in ("generated_at", "interval", "docker_error",
                    "manage_sh", "containers"):
            self.assertIn(key, state)
        self.assertEqual([c["name"] for c in state["containers"]],
                         ["bonsai_test", "bonsai_stopped"])
        live = state["containers"][0]
        self.assertIsNone(live["error"])
        self.assertEqual(live["services"]["orchestrator"], "running")
        stopped = state["containers"][1]
        self.assertEqual(stopped["error"], "container is not running")

    # -- POST /api/action ----------------------------------------------------

    def post_action(self, body=None, raw=None,
                    content_type="application/json", path="/api/action"):
        return self.request("POST", path, body=body, raw=raw,
                            content_type=content_type)

    def test_action_requires_json_content_type(self):
        code, _, _ = self.post_action(
            body={"container": "bonsai_test", "action": "container-start"},
            content_type="text/plain")
        self.assertEqual(code, 415)
        self.assertEqual(self.calls(), [])

    def test_action_without_content_type_is_refused(self):
        code, _, _ = self.post_action(
            raw=json.dumps({"container": "bonsai_test",
                            "action": "container-start"}).encode(),
            content_type=None)
        self.assertEqual(code, 415)

    def test_action_empty_body_is_400(self):
        code, _, _ = self.post_action(raw=b"")
        self.assertEqual(code, 400)
        self.assertEqual(self.calls(), [])

    def test_action_oversized_body_is_400(self):
        big = json.dumps({"container": "bonsai_test",
                          "action": "x" * 5000}).encode()
        code, _, _ = self.post_action(raw=big)
        self.assertEqual(code, 400)

    def test_action_invalid_json_is_400(self):
        code, _, _ = self.post_action(raw=b"{not json")
        self.assertEqual(code, 400)

    def test_action_non_string_fields_are_400(self):
        code, _, _ = self.post_action(body={"container": 5,
                                             "action": "container-start"})
        self.assertEqual(code, 400)
        code, _, _ = self.post_action(body={"container": "bonsai_test",
                                             "action": None})
        self.assertEqual(code, 400)

    def test_action_unknown_container_is_400(self):
        code, body, _ = self.post_action(
            body={"container": "some-other-container",
                  "action": "container-start"})
        self.assertEqual(code, 400)
        payload = json.loads(body)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["known"], ["bonsai_test", "bonsai_stopped"])
        self.assertEqual(self.calls(), [])

    def test_action_unknown_action_is_400(self):
        code, body, _ = self.post_action(
            body={"container": "bonsai_test", "action": "rm-rf"})
        self.assertEqual(code, 400)
        self.assertFalse(json.loads(body)["ok"])
        self.assertEqual(self.calls(), [])

    def test_action_runs_manage_sh_for_the_container(self):
        code, body, _ = self.post_action(
            body={"container": "bonsai_test", "action": "orchestrator-stop"})
        self.assertEqual(code, 200)
        payload = json.loads(body)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["rc"], 0)
        self.assertEqual(payload["container"], "bonsai_test")
        self.assertEqual(payload["action"], "orchestrator-stop")
        self.assertEqual(self.calls(), ["-c bonsai_test orchestrator stop"])

    def test_action_requeue_accepts_string_id(self):
        code, body, _ = self.post_action(
            body={"container": "bonsai_test", "action": "queue-requeue",
                  "id": "3"})
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(body)["ok"])
        self.assertEqual(self.calls(), ["-c bonsai_test db set 3 pending"])

    def test_action_nonzero_manage_rc_is_still_200(self):
        os.environ["STUB_MANAGE_RC"] = "7"
        code, body, _ = self.post_action(
            body={"container": "bonsai_test", "action": "container-stop"})
        self.assertEqual(code, 200)
        payload = json.loads(body)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["rc"], 7)

    def test_action_missing_manage_sh_is_500(self):
        monitor.MANAGE_SH = os.path.join(self.tmp, "no-manage.sh")
        code, body, _ = self.post_action(
            body={"container": "bonsai_test", "action": "container-start"})
        self.assertEqual(code, 500)
        self.assertFalse(json.loads(body)["ok"])

    def test_post_to_other_path_is_404(self):
        code, _, _ = self.post_action(
            body={"container": "bonsai_test", "action": "container-start"},
            path="/api/other")
        self.assertEqual(code, 404)


# ---------------------------------------------------------------------------
# start.sh / stop.sh: the documented entry points, end to end
# ---------------------------------------------------------------------------

class StartStopTest(SandboxTest):
    def setUp(self):
        super().setUp()
        # A copy of the monitor outside the repository: start.sh/stop.sh
        # write their pidfile and log next to themselves.
        for name in ("monitor.py", "start.sh", "stop.sh"):
            shutil.copy(os.path.join(MONITOR_DIR, name), self.tmp)
        # A stub docker CLI so start.sh's prerequisite check passes; it
        # reports no containers.
        self.bindir = os.path.join(self.tmp, "bin")
        os.makedirs(self.bindir)
        write_exec(os.path.join(self.bindir, "docker"), "exit 0\n")
        self._saved = {
            "PATH": os.environ.get("PATH"),
            "BONSAI_MONITOR_PORT": os.environ.get("BONSAI_MONITOR_PORT"),
            "BONSAI_MONITOR_INTERVAL": os.environ.get("BONSAI_MONITOR_INTERVAL"),
        }
        os.environ["PATH"] = self.bindir + os.pathsep + (self._saved["PATH"] or "")
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        sock.close()
        os.environ["BONSAI_MONITOR_PORT"] = str(self.port)
        os.environ["BONSAI_MONITOR_INTERVAL"] = "1"

    def tearDown(self):
        pidfile = os.path.join(self.tmp, ".monitor.pid")
        if os.path.exists(pidfile):
            try:
                os.kill(int(open(pidfile).read().strip()), signal.SIGKILL)
            except (ProcessLookupError, ValueError, PermissionError):
                pass
        for key, val in self._saved.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        super().tearDown()

    def run_script(self, name):
        return subprocess.run(["bash", os.path.join(self.tmp, name)],
                              capture_output=True, text=True, timeout=60)

    def api_state(self, timeout):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(
                        "http://127.0.0.1:%d/api/state" % self.port,
                        timeout=2) as resp:
                    return json.loads(resp.read())
            except (urllib.error.URLError, OSError):
                time.sleep(0.2)
        return None

    def test_start_serves_the_dashboard_and_stop_takes_it_down(self):
        res = self.run_script("start.sh")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("started", res.stdout)
        pidfile = os.path.join(self.tmp, ".monitor.pid")
        self.assertTrue(os.path.exists(pidfile))

        state = self.api_state(timeout=15)
        self.assertIsNotNone(state, "monitor did not answer on port %d"
                             % self.port)
        self.assertIn("containers", state)
        self.assertEqual(state["containers"], [])

        # Starting again is a no-op.
        res2 = self.run_script("start.sh")
        self.assertEqual(res2.returncode, 0)
        self.assertIn("already running", res2.stdout)

        res3 = self.run_script("stop.sh")
        self.assertEqual(res3.returncode, 0, res3.stderr)
        self.assertIn("Stopped monitor", res3.stdout)
        self.assertFalse(os.path.exists(pidfile))
        self.assertIsNone(self.api_state(timeout=10),
                          "monitor still answering after stop.sh")

        # Stopping again is a clean no-op.
        res4 = self.run_script("stop.sh")
        self.assertEqual(res4.returncode, 0)
        self.assertIn("No running monitor found", res4.stdout)


if __name__ == "__main__":
    unittest.main()
