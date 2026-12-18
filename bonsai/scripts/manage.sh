#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# Bonsai container management.
#
# A small toolbox for operating the bonsai-* Docker container from the host:
#
#   ./manage.sh status                      container, runner, listener,
#                                          agent, queue
#   ./manage.sh logs [N] [-f]              show last N lines of the container
#                                          logs (default 100); -f follows
#   ./manage.sh start | stop | restart      lifecycle (queue is kept on disk)
#   ./manage.sh destroy [--force]           stop + remove the container
#   ./manage.sh queue [N]                  list the last N queue events
#   ./manage.sh db set <id> <status>       set one queue row's status
#                                          (pending|processing|done|failed)
#   ./manage.sh db clear                   delete all rows from the queue
#   ./manage.sh run show <id>              print an agent run transcript
#   ./manage.sh run tail <id>              follow an agent run transcript
#   ./manage.sh tail <type> <number>       follow agent runs of a PR/issue,
#                                          type = issue | pr
#   ./manage.sh orchestrator status        is the orchestrator running/paused?
#   ./manage.sh orchestrator stop          pause the orchestrator (no new
#                                          roles are woken; in-flight runs finish)
#   ./manage.sh orchestrator start         resume the orchestrator
#   ./manage.sh orchestrator restart       stop + start the orchestrator
#   ./manage.sh listener status            is the listener running/paused?
#   ./manage.sh listener stop              pause the listener (runner stays up)
#   ./manage.sh listener start             resume the listener
#   ./manage.sh listener restart           stop + start the listener
#   ./manage.sh agent status               how many agent (role) processes are running?
#   ./manage.sh agent stop                 kill the currently running agent
#                                          (there can be several - one per role)
#   ./manage.sh runner status              is the runner running/paused?
#   ./manage.sh runner stop                pause the runner (listener stays up)
#   ./manage.sh runner start               resume the runner
#   ./manage.sh runner restart             stop + start the runner
#   ./manage.sh runner logs [N] [-f]       show/follow the container logs
#                                          (the runner writes to these)
#
# Options:
#   -c, --container NAME   target container name (default: the single
#                           bonsai-* container on this machine)
#   -R, --repo OWNER/REPO  derive the container name: bonsai-<repo>
#       --force            allow force operations (destroy of a running one)
# ---------------------------------------------------------------------------
set -euo pipefail

CONTAINER=""
FORCE=0

# --- argument parsing (host side) ------------------------------------------
while [ $# -gt 0 ]; do
  case "$1" in
    -c|--container) CONTAINER="$2"; shift 2 ;;
    -R|--repo)
      case "$2" in
        */*) CONTAINER="bonsai-${2##*/}" ;;
        *) echo "ERROR: --repo expects owner/repo" >&2; exit 1 ;;
      esac
      shift 2 ;;
    --force) FORCE=1; shift ;;
    *) break ;;
  esac
done

if [ $# -lt 1 ]; then
  awk 'NR > 1 {
    if ($0 ~ /^#/) on = 1
    if (on && $0 !~ /^#/) exit
    if (on) { sub(/^# ?/, ""); print }
  }' "$0"
  exit 1
fi

if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
  echo "ERROR: Docker is not available or the daemon is not running." >&2
  exit 1
fi

# Resolve the target container.
if [ -z "$CONTAINER" ]; then
  NAMES="$(docker ps -a --format '{{.Names}}' | grep '^bonsai-' || true)"
  COUNT=0
  FIRST=""
  while IFS= read -r n; do
    if [ -n "$n" ]; then
      COUNT=$((COUNT + 1))
      [ "$COUNT" -eq 1 ] && FIRST="$n"
    fi
  done <<<"$NAMES"
  if [ "$COUNT" -eq 1 ]; then
    CONTAINER="$FIRST"
  elif [ "$COUNT" -gt 1 ]; then
    echo "ERROR: multiple bonsai containers found ($NAMES). Pick one with -c." >&2
    exit 1
  else
    echo "ERROR: no bonsai-* container found. Run ./bonsai/scripts/setup.sh first." >&2
    exit 1
  fi
fi

if ! docker ps -a --format '{{.Names}}' | grep -q "^${CONTAINER}$"; then
  echo "ERROR: container $CONTAINER does not exist." >&2
  exit 1
fi

container_up() {
  [ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null || echo false)" = "true" ]
}

require_up() {
  if ! container_up; then
    echo "ERROR: container $CONTAINER is not running (docker start $CONTAINER)." >&2
    exit 1
  fi
}

# Run a command inside the container. Any leading `-e KEY=VAL` pairs are
# forwarded to `docker exec`, which requires them *before* the container
# name (everything after the name is the command to run). Values are
# carried in a quoted array so they may contain spaces (e.g. the
# listener match pattern); the ${envs[@]+...} guard keeps this safe
# under `set -u` on bash 3.2 (macOS default).
de() {
  local -a envs=()
  while [ "${1:-}" = "-e" ]; do
    envs+=(-e "$2")
    shift 2
  done
  docker exec ${envs[@]+"${envs[@]}"} "$CONTAINER" "$@"
}

# Identify the listener by the per-startup token the entrypoint watchdog
# passes it as --watchdog-token (stored in /opt/bonsai/listener.token).
# Only the watchdog-launched listener carries that exact command line, so
# a process that merely *runs* 'python3 /opt/bonsai/listener.py' - the
# agent testing it, a manual command, a test script - is never mistaken
# for the real listener. On images older than the token, fall back to
# the anchored command-line match.
LISTENER_TOKEN="$(de sh -c 'cat /opt/bonsai/listener.token 2>/dev/null' || true)"
if [ -n "$LISTENER_TOKEN" ]; then
  LISTENER_PATTERN="^python3 /opt/bonsai/listener\.py --watchdog-token ${LISTENER_TOKEN}\$"
else
  LISTENER_PATTERN='^python3 /opt/bonsai/listener\.py( |$)'
fi

# Identify the orchestrator by the per-startup token the entrypoint watchdog
# passes it as --orchestrator-token (stored in /opt/bonsai/orchestrator.token).
# Same reasoning as the listener: only the watchdog-launched orchestrator
# carries that exact command line, so a process that merely runs
# 'python3 /opt/bonsai/orchestrator.py' is never mistaken for the real one.
# On images older than the token, fall back to the anchored match.
ORCHESTRATOR_TOKEN="$(de sh -c 'cat /opt/bonsai/orchestrator.token 2>/dev/null' || true)"
if [ -n "$ORCHESTRATOR_TOKEN" ]; then
  ORCHESTRATOR_PATTERN="^python3 /opt/bonsai/orchestrator\.py --orchestrator-token ${ORCHESTRATOR_TOKEN}\$"
else
  ORCHESTRATOR_PATTERN='^python3 /opt/bonsai/orchestrator\.py( |$)'
fi

# --- commands ----------------------------------------------------------------
CMD="$1"; shift
sub="${1:-}"

case "$CMD" in
  status)
    STATE="$(docker inspect -f '{{.State.Status}}' "$CONTAINER")"
    echo "Container: $CONTAINER ($STATE)"
    if container_up; then
      if de test -f /opt/gh-runner/runner.paused >/dev/null 2>&1; then
        echo "Runner:    paused (stopped via 'manage.sh runner stop')"
      elif de test -f /opt/gh-runner/.runner >/dev/null 2>&1; then
        if de pgrep -f "[g]h-runner" >/dev/null 2>&1; then
          echo "Runner:    configured, running"
        else
          echo "Runner:    configured, stopped"
        fi
      else
        echo "Runner:    not registered yet (see setup.sh manual guide)"
      fi
      # Report the actual process state first: a live listener is "running"
      # even if a stale sentinel exists, so an out-of-sync image is visible.
      if de pgrep -f "$ORCHESTRATOR_PATTERN" >/dev/null 2>&1; then
        OSTATE="running"
      elif de test -f /opt/bonsai/orchestrator.paused >/dev/null 2>&1; then
        OSTATE="paused (stopped via 'manage.sh orchestrator stop')"
      else
        OSTATE="stopped"
      fi
      echo "Orchestrator: $OSTATE"
      if de pgrep -f "$LISTENER_PATTERN" >/dev/null 2>&1; then
        LSTATE="running"
      elif de test -f /opt/bonsai/listener.paused >/dev/null 2>&1; then
        LSTATE="paused (stopped via 'manage.sh listener stop')"
      else
        LSTATE="stopped"
      fi
      echo "Listener:  $LSTATE"
      # There can be more than one agent at once (one opencode run per role
      # that is awake), so report the count rather than a plain running/idle.
      AGENT_COUNT="$(de pgrep -f "[o]pencode" 2>/dev/null | wc -l | tr -d ' ' || true)"
      if [ "$AGENT_COUNT" -gt 0 ]; then
        echo "Agents:    $AGENT_COUNT running (roles share one folder per subject; kill with 'manage.sh agent stop')"
      else
        echo "Agents:    idle"
      fi
      QUEUE="$(de python3 -c '
import sqlite3
c = sqlite3.connect("/opt/bonsai/db/bonsai.db")
try:
    rows = c.execute("SELECT status, COUNT(*) FROM events GROUP BY status").fetchall()
except Exception:
    rows = []
d = dict(rows)
print("pending=%d processing=%d done=%d failed=%d" % (
    d.get("pending", 0), d.get("processing", 0), d.get("done", 0), d.get("failed", 0)))
')"
      echo "Queue:     $QUEUE"
    else
      echo "Container is stopped; start it with: manage.sh start"
    fi
    ;;

  logs)
    N="${1:-100}"
    case "$N" in ''|*[!0-9]*) echo "ERROR: line count must be numeric" >&2; exit 1 ;; esac
    shift
    FOLLOW=0
    for a in "$@"; do case "$a" in -f|--follow) FOLLOW=1 ;; esac; done
    if [ "$FOLLOW" -eq 1 ]; then
      docker logs --tail "$N" -f "$CONTAINER"
    else
      docker logs --tail "$N" "$CONTAINER"
    fi
    ;;

  start)
    if container_up; then
      echo "Container $CONTAINER is already running."
    else
      docker start "$CONTAINER"
      echo "Container $CONTAINER started."
    fi
    ;;

  stop)
    if container_up; then
      docker stop "$CONTAINER"
      echo "Container $CONTAINER stopped. Queue is kept on disk."
    else
      echo "Container $CONTAINER is already stopped."
    fi
    ;;

  restart)
    docker restart "$CONTAINER"
    echo "Container $CONTAINER restarted."
    ;;

  destroy)
    if container_up && [ "$FORCE" -ne 1 ]; then
      echo "Container is running. Use --force to remove it anyway (queue will be lost)." >&2
      exit 1
    fi
    docker stop "$CONTAINER" >/dev/null 2>&1 || true
    docker rm -f "$CONTAINER"
    echo "Container $CONTAINER removed."
    echo "Remember to also delete the runner on GitHub: repo settings -> Actions -> Runners."
    ;;

  queue)
    require_up
    N="${1:-10}"
    case "$N" in ''|*[!0-9]*) echo "ERROR: N must be numeric" >&2; exit 1 ;; esac
    de -e "LIM=$N" python3 -c '
import os, sqlite3
conn = sqlite3.connect("/opt/bonsai/db/bonsai.db")
lim = int(os.environ.get("LIM", "10"))
try:
    rows = conn.execute(
        "SELECT id, substr(received_at,12,8), event_name, action, subject_type, subject_number, sender_login, status "
        "FROM events ORDER BY id DESC LIMIT ?", (lim,)).fetchall()
except sqlite3.OperationalError:
    rows = []
if not rows:
    print("Queue is empty.")
    raise SystemExit
cols = ["ID", "TIME", "EVENT", "ACTION", "TYPE", "NUM", "SENDER", "STATUS"]
w = [max(len(str(c)), max((len(str(r[i])) for r in rows), default=0)) for i, c in enumerate(cols)]
fmt = "  ".join("{:<%d}" % x for x in w)
print(fmt.format(*cols))
print("-" * len("  ".join(" " * x for x in w)))
for r in rows:
    print(fmt.format(*[x if x is not None else "-" for x in r]))
'
    ;;

  db)
    require_up
    # Skip the subcommand so $1/$2 are the id and status.
    [ -n "$sub" ] && shift
    case "$sub" in
      set)
        ID="${1:-}"; STATUS="${2:-}"
        case "$ID" in ''|*[!0-9]*) echo "ERROR: id must be numeric" >&2; exit 1 ;; esac
        case "$STATUS" in
          pending|processing|done|failed) ;;
          complete|completed|closed) STATUS="done" ;;
          open) STATUS="pending" ;;
          *) echo "ERROR: status must be pending|processing|done|failed (got: $STATUS)" >&2; exit 1 ;;
        esac
        de -e "BONSAI_DB_ID=$ID" -e "BONSAI_DB_STATUS=$STATUS" python3 -c '
import os, sqlite3
conn = sqlite3.connect("/opt/bonsai/db/bonsai.db")
# Read the env values into locals first: the payload is wrapped in single
# quotes on the bash side, so every character in it must be double-quoted
# for Python lookups. Using plain local names in the f-string keeps it
# safe on both sides.
db_id = os.environ["BONSAI_DB_ID"]
db_status = os.environ["BONSAI_DB_STATUS"]
n = conn.execute("UPDATE events SET status=? WHERE id=?", (db_status, int(db_id))).rowcount
conn.commit()
print(f"Updated {n} row(s): event #{db_id} -> {db_status}")
if n == 0: print("WARNING: no row with that id exists.")
'
        ;;
      clear)
        de python3 -c '
import sqlite3
conn = sqlite3.connect("/opt/bonsai/db/bonsai.db")
n = conn.execute("DELETE FROM events").rowcount
conn.commit()
print(f"Cleared {n} row(s) from the queue.")
'
        ;;
      *)
        echo "usage: manage.sh db set <id> <status> | manage.sh db clear" >&2
        exit 1
        ;;
    esac
    ;;

  run)
    require_up
    # Skip the subcommand so $1 is the event id.
    [ -n "$sub" ] && shift
    case "$sub" in
      show)
        ID="${1:-}"
        case "$ID" in ''|*[!0-9]*) echo "ERROR: event id must be numeric" >&2; exit 1 ;; esac
        de sh -c "test -f /opt/bonsai/logs/event-$ID.log && cat /opt/bonsai/logs/event-$ID.log || echo 'No transcript for event #$ID (file /opt/bonsai/logs/event-$ID.log not found)'"
        ;;
      tail)
        ID="${1:-}"
        case "$ID" in ''|*[!0-9]*) echo "ERROR: event id must be numeric" >&2; exit 1 ;; esac
        de sh -c "test -f /opt/bonsai/logs/event-$ID.log && tail -n 50 -f /opt/bonsai/logs/event-$ID.log || echo 'No transcript for event #$ID yet'"
        ;;
      *)
        echo "usage: manage.sh run show|tail <event-id>" >&2
        exit 1
        ;;
    esac
    ;;

  tail)
    require_up
    TYPE="${1:-}"; NUMBER="${2:-}"
    case "$TYPE" in
      pr|pull_request) TYPE="pull_request" ;;
      issue) ;;
      *) echo "ERROR: type must be 'issue' or 'pr' (got: $TYPE)" >&2; exit 1 ;;
    esac
    case "$NUMBER" in ''|*[!0-9]*) echo "ERROR: number must be numeric" >&2; exit 1 ;; esac
    FILES="$(de -e "ST=$TYPE" -e "SN=$NUMBER" python3 -c '
import os, sqlite3
conn = sqlite3.connect("/opt/bonsai/db/bonsai.db")
ids = [r[0] for r in conn.execute(
    "SELECT id FROM events WHERE subject_type=? AND subject_number=?",
    (os.environ["ST"], int(os.environ["SN"]))).fetchall()]
files = [f"/opt/bonsai/logs/event-{i}.log" for i in ids if os.path.exists(f"/opt/bonsai/logs/event-{i}.log")]
print("\n".join(files))
')"
    if [ -z "$FILES" ]; then
      echo "No agent run transcripts found for $TYPE #$NUMBER."
      echo "(Either no such event was enqueued, or its run has not started yet.)"
      exit 1
    fi
    # shellcheck disable=SC2086
    de tail -n 50 -f $FILES
    ;;

  listener)
    require_up
    case "$sub" in
      status)
        # Report the actual process state first: a live listener is
        # "running" even if a stale sentinel exists.
        if de pgrep -f "$LISTENER_PATTERN" >/dev/null 2>&1; then
          echo "Listener: running"
        elif de test -f /opt/bonsai/listener.paused >/dev/null 2>&1; then
          echo "Listener: paused (use 'manage.sh listener start' to resume)"
        else
          echo "Listener: stopped"
        fi
        ;;
      stop)
        if de pgrep -f "$LISTENER_PATTERN" >/dev/null 2>&1; then
          de -e "PAT=$LISTENER_PATTERN" sh -c 'touch /opt/bonsai/listener.paused; pkill -f "$PAT" || true'
          echo "Listener stopped (paused). The runner and container keep running."
          echo "Events will accumulate in the queue as pending until you resume."
        else
          # Set the sentinel even though nothing is running: this can hit
          # during the watchdog's 5 s restart window, and the sentinel keeps
          # the listener from coming back on its own.
          de sh -c 'touch /opt/bonsai/listener.paused'
          echo "Listener is not running; paused sentinel set, so it will not auto-restart."
        fi
        ;;
      start)
        # Always clear the sentinel: if the listener is live, the sentinel
        # is stale and should not remain; if it is stopped, clearing it is
        # what lets the watchdog bring it back.
        de sh -c 'rm -f /opt/bonsai/listener.paused'
        if de pgrep -f "$LISTENER_PATTERN" >/dev/null 2>&1; then
          echo "Listener is already running."
        else
          echo "Listener resumed - the entrypoint watchdog will restart it within a few seconds."
        fi
        ;;
      restart)
        de -e "PAT=$LISTENER_PATTERN" sh -c 'touch /opt/bonsai/listener.paused; pkill -f "$PAT" || true'
        de sh -c 'rm -f /opt/bonsai/listener.paused'
        echo "Listener restarted (watchdog will (re)start it within a few seconds)."
        ;;
      *)
        echo "usage: manage.sh listener status|stop|start|restart" >&2
        exit 1
        ;;
    esac
    ;;

  runner)
    require_up
    # Skip the subcommand so $1 is the argument of the subcommand.
    [ -n "$sub" ] && shift
    case "$sub" in
      status)
        if de test -f /opt/gh-runner/runner.paused >/dev/null 2>&1; then
          echo "Runner: paused (use 'manage.sh runner start' to resume)"
        elif de test -f /opt/gh-runner/.runner >/dev/null 2>&1; then
          if de pgrep -f "[g]h-runner" >/dev/null 2>&1; then
            echo "Runner: configured, running"
          else
            echo "Runner: configured, stopped"
          fi
        else
          echo "Runner: not registered yet (run setup.sh to register it)"
        fi
        ;;
      stop)
        if de pgrep -f "[g]h-runner" >/dev/null 2>&1; then
          de sh -c 'touch /opt/gh-runner/runner.paused; pkill -f "[g]h-runner" || true'
          echo "Runner stopped (paused). The listener and agent keep running."
          echo "New GitHub events will not be captured until you start it again."
        else
          echo "Runner is not running."
        fi
        ;;
      start)
        if de test -f /opt/gh-runner/.runner >/dev/null 2>&1; then
          if de pgrep -f "[g]h-runner" >/dev/null 2>&1; then
            echo "Runner is already running."
          else
            de sh -c 'rm -f /opt/gh-runner/runner.paused; /opt/gh-runner/run.sh >/dev/null 2>&1 &'
            echo "Runner started."
          fi
        else
          echo "ERROR: runner not registered yet. Run setup.sh to register it." >&2
          exit 1
        fi
        ;;
      restart)
        if de test -f /opt/gh-runner/.runner >/dev/null 2>&1; then
          de sh -c 'touch /opt/gh-runner/runner.paused; pkill -f "[g]h-runner" || true'
          de sh -c 'rm -f /opt/gh-runner/runner.paused; /opt/gh-runner/run.sh >/dev/null 2>&1 &'
          echo "Runner restarted."
        else
          echo "ERROR: runner not registered yet. Run setup.sh to register it." >&2
          exit 1
        fi
        ;;
      logs)
        N="${1:-100}"
        case "$N" in ''|*[!0-9]*) echo "ERROR: line count must be numeric" >&2; exit 1 ;; esac
        shift
        FOLLOW=0
        for a in "$@"; do case "$a" in -f|--follow) FOLLOW=1 ;; esac; done
        if [ "$FOLLOW" -eq 1 ]; then
          docker logs --tail "$N" -f "$CONTAINER"
        else
          docker logs --tail "$N" "$CONTAINER"
        fi
        ;;
      *)
        echo "usage: manage.sh runner status|stop|start|restart|logs [N] [-f]" >&2
        exit 1
        ;;
    esac
    ;;

  agent)
    require_up
    case "$sub" in
      status)
        # There can be more than one agent running at once - one opencode run
        # per role that is currently awake (implementer/tester/reviewer).
        # We cannot tell the role from the process command line, so we report
        # the count.
        RUNNING="$(de pgrep -f "[o]pencode" 2>/dev/null | wc -l | tr -d ' ' || true)"
        if [ "$RUNNING" -gt 0 ]; then
          echo "Agents: $RUNNING role process(es) running."
        else
          echo "Agents: none running."
        fi
        ;;
      stop)
        # `|| true`: pgrep exits 1 when nothing matches, and under
        # set -euo pipefail that would otherwise kill the script.
        KILLED="$(de pgrep -f "[o]pencode" 2>/dev/null | wc -l | tr -d ' ' || true)"
        if [ "$KILLED" -gt 0 ]; then
          de sh -c 'pkill -f "[o]pencode" || true'
          echo "Killed $KILLED running agent process(es)."
          echo "Any flow interrupted this way stays parked on its subject;"
          echo "the orchestrator resumes it from the message database."
        else
          echo "No agent (opencode) processes are currently running."
        fi
        ;;
      *)
        echo "usage: manage.sh agent status|stop" >&2
        exit 1
        ;;
    esac
    ;;

  orchestrator)
    require_up
    case "$sub" in
      status)
        # Report the actual process state first: a live orchestrator is
        # "running" even if a stale sentinel exists.
        if de pgrep -f "$ORCHESTRATOR_PATTERN" >/dev/null 2>&1; then
          echo "Orchestrator: running"
        elif de test -f /opt/bonsai/orchestrator.paused >/dev/null 2>&1; then
          echo "Orchestrator: paused (use 'manage.sh orchestrator start' to resume)"
        else
          echo "Orchestrator: stopped"
        fi
        ;;
      stop)
        if de pgrep -f "$ORCHESTRATOR_PATTERN" >/dev/null 2>&1; then
          de -e "PAT=$ORCHESTRATOR_PATTERN" sh -c 'touch /opt/bonsai/orchestrator.paused; pkill -f "$PAT" || true'
          echo "Orchestrator stopped (paused). No new roles will be woken."
          echo "In-flight agent runs finish, pending messages stay in the database."
        else
          # Set the sentinel even though nothing is running: this can hit
          # during the watchdog's 5 s restart window, and the sentinel keeps
          # the orchestrator from coming back on its own.
          de sh -c 'touch /opt/bonsai/orchestrator.paused'
          echo "Orchestrator is not running; paused sentinel set, so it will not auto-restart."
        fi
        ;;
      start)
        # Always clear the sentinel: if the orchestrator is live, the
        # sentinel is stale and should not remain; if it is stopped, clearing
        # it is what lets the watchdog bring it back.
        de sh -c 'rm -f /opt/bonsai/orchestrator.paused'
        if de pgrep -f "$ORCHESTRATOR_PATTERN" >/dev/null 2>&1; then
          echo "Orchestrator is already running."
        else
          echo "Orchestrator resumed - the entrypoint watchdog will restart it within a few seconds."
        fi
        ;;
      restart)
        de -e "PAT=$ORCHESTRATOR_PATTERN" sh -c 'touch /opt/bonsai/orchestrator.paused; pkill -f "$PAT" || true'
        de sh -c 'rm -f /opt/bonsai/orchestrator.paused'
        echo "Orchestrator restarted (watchdog will (re)start it within a few seconds)."
        ;;
      *)
        echo "usage: manage.sh orchestrator status|stop|start|restart" >&2
        exit 1
        ;;
    esac
    ;;

  *)
    echo "Unknown command: $CMD" >&2
    echo "Run './manage.sh' with no arguments to see all commands." >&2
    exit 1
    ;;
esac