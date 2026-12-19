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
#   ./manage.sh destroy [--force]           stop + deregister the runner + remove
#                                          the container (--force if it is running)
#   ./manage.sh create -R owner/repo [flags]
#                                          build the image (if missing) + create
#                                          and start the container; flags:
#                                            --name N            runner name shown in GitHub
#                                            --admin-token T     PAT to auto-register the runner
#                                            --auth app|pat      agent identity kind
#                                            --app-id ID         (app: GitHub App ID)
#                                            --installation-id ID (app: installation ID)
#                                            --pem PATH          (app: App PEM private key)
#                                            --agent-token T     (pat: the agent's PAT)
#                                            --llm-url URL       local OpenAI-compatible LLM base URL
#                                            --llm-model ID      model id
#                                            --llm-name NAME     display name
#                                            --llm-context N     context window size
#                                            --llm-output N      max output tokens
#                                            --llm-key KEY       LLM API key (if required)
#                                            --poll-interval N   seconds between queue checks
#                                            --run-timeout N     max seconds for one agent run
#   ./manage.sh install --dir <checkout> --login <agent-login> [flags]
#                                          install the workflow + agent files into a local
#                                          checkout of the target repo; flags:
#                                            --branch N          (default bonsai/install)
#                                            --senders LIST        (default: the repo owner)
#   ./manage.sh queue [N]                  list the last N queue events
#   ./manage.sh db create                  create the queue database (no-op if it exists)
#   ./manage.sh db delete                  delete the queue database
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
#   ./manage.sh runner register -t TOKEN   register the self-hosted runner on
#                                          GitHub (config.sh, unattended) and start it
#   ./manage.sh runner deregister [-t TOKEN]
#                                          deregister the runner on GitHub
#                                          (config.sh remove) and clear its local config
#   ./manage.sh runner logs [N] [-f]       show/follow the container logs
#                                          (the runner writes to these)
#
# Options (accepted before or after the command):
#   -c, --container NAME   target container name (default: the single
#                           bonsai-* container on this machine)
#   -R, --repo OWNER/REPO  derive the container name: bonsai-<repo>
#   -t, --token TOKEN      token for runner register/deregister (default for
#                           deregister/destroy: the container's BONSAI_ADMIN_TOKEN)
#       --force            allow force operations (destroy of a running one)
# ---------------------------------------------------------------------------
set -euo pipefail

CONTAINER=""
REPO_REF=""
TOKEN=""
FORCE=0

# --- argument parsing (host side) ------------------------------------------
# Global options may appear before or after the command (both
# `manage.sh --force destroy` and `manage.sh destroy --force` work);
# everything else is collected and re-passed to the command's own parser.
# -R is consumed globally (it names the container), but the raw value is kept
# in REPO_REF so commands like `create` can also use it.
ARGS=()
while [ $# -gt 0 ]; do
  case "$1" in
    -c|--container) CONTAINER="$2"; shift 2 ;;
    -R|--repo)
      case "$2" in
        */*) REPO_REF="$2"; CONTAINER="bonsai-${2##*/}"; shift 2 ;;
        *) ARGS+=("$1" "$2"); shift 2 ;;
      esac
      ;;
    -t|--token) TOKEN="$2"; shift 2 ;;
    --force) FORCE=1; shift ;;
    *) ARGS+=("$1"); shift ;;
  esac
done
if [ ${#ARGS[@]} -gt 0 ]; then
  set -- "${ARGS[@]}"
fi

if [ $# -lt 1 ]; then
  awk 'NR > 1 {
    if ($0 ~ /^#/) on = 1
    if (on && $0 !~ /^#/) exit
    if (on) { sub(/^# ?/, ""); print }
  }' "$0"
  exit 1
fi

# The bonsai repo root (two levels up from this script) and the image name
# `create` builds/uses.
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
IMAGE="bonsai:harness"

# Extract the command so the container-dependent setup below can be skipped
# for host-side-only commands (e.g. `install`).
CMD="$1"; shift
sub="${1:-}"

# Everything except `create`/`install` needs Docker and a target container.
# `create` builds/starts the container itself; `install` only touches a local
# git checkout, so it must also work on machines without Docker running.
if [ "$CMD" != "install" ] && [ "$CMD" != "create" ]; then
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
      echo "ERROR: no bonsai-* container found. Run ./bonsai/scripts/install.sh first." >&2
      exit 1
    fi
  fi

  if ! docker ps -a --format '{{.Names}}' | grep -q "^${CONTAINER}$"; then
    echo "ERROR: container $CONTAINER does not exist." >&2
    exit 1
  fi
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

# Read one env var out of the container's configured environment.
container_env() {
  docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$CONTAINER" 2>/dev/null \
    | sed -n "s/^$1=//p" | head -1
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
# (Skipped for `create`/`install`: they do not talk to an existing container.)
if [ "$CMD" != "install" ] && [ "$CMD" != "create" ]; then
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
fi

# --- commands ----------------------------------------------------------------
case "$CMD" in
  create)
    # Build the image (if missing) and create + start the container.
    # All environment is taken from flags: the agent identity ("setup auth"),
    # the local LLM, the runner, and optional tuning. Non-interactive on
    # purpose - install.sh is the interactive wrapper around this.
    C_REPO=""
    C_RUNNER_NAME=""
    C_ADMIN_TOKEN=""
    C_AUTH=""
    C_APP_ID=""
    C_INST_ID=""
    C_PEM=""
    C_AGENT_TOKEN=""
    C_LLM_URL=""
    C_LLM_MODEL=""
    C_LLM_NAME=""
    C_LLM_CONTEXT=""
    C_LLM_OUTPUT=""
    C_LLM_KEY=""
    C_POLL=""
    C_RUN_TIMEOUT=""
    while [ $# -gt 0 ]; do
      case "$1" in
        -R|--repo) C_REPO="$2"; shift 2 ;;
        --name) C_RUNNER_NAME="$2"; shift 2 ;;
        --admin-token) C_ADMIN_TOKEN="$2"; shift 2 ;;
        --auth) C_AUTH="$2"; shift 2 ;;
        --app-id) C_APP_ID="$2"; shift 2 ;;
        --installation-id) C_INST_ID="$2"; shift 2 ;;
        --pem) C_PEM="$2"; shift 2 ;;
        --agent-token) C_AGENT_TOKEN="$2"; shift 2 ;;
        --llm-url) C_LLM_URL="$2"; shift 2 ;;
        --llm-model) C_LLM_MODEL="$2"; shift 2 ;;
        --llm-name) C_LLM_NAME="$2"; shift 2 ;;
        --llm-context) C_LLM_CONTEXT="$2"; shift 2 ;;
        --llm-output) C_LLM_OUTPUT="$2"; shift 2 ;;
        --llm-key) C_LLM_KEY="$2"; shift 2 ;;
        --poll-interval) C_POLL="$2"; shift 2 ;;
        --run-timeout) C_RUN_TIMEOUT="$2"; shift 2 ;;
        *) echo "ERROR: unknown option for create: $1" >&2; exit 1 ;;
      esac
    done
    # -R may have been consumed by the global parser (it names the container);
    # fall back to the raw value it kept there.
    C_REPO="${C_REPO:-$REPO_REF}"
    if [ -z "$C_REPO" ]; then
      echo "ERROR: create requires -R owner/repo." >&2
      exit 1
    fi
    C_NAME="${C_REPO##*/}"
    C_CONTAINER="bonsai-$C_NAME"
    if [ -n "$C_RUNNER_NAME" ]; then
      C_RUNNER_NAME_DISPLAY="$C_RUNNER_NAME"
    else
      C_RUNNER_NAME_DISPLAY="bonsai-runner-$C_NAME"
    fi

    if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
      echo "ERROR: Docker is not available or the daemon is not running." >&2
      exit 1
    fi

    # Validate the agent identity ("auth") block.
    case "$C_AUTH" in
      app)
        [ -n "$C_APP_ID" ] || { echo "ERROR: --auth app requires --app-id." >&2; exit 1; }
        [ -n "$C_INST_ID" ] || { echo "ERROR: --auth app requires --installation-id." >&2; exit 1; }
        [ -n "$C_PEM" ] || { echo "ERROR: --auth app requires --pem <path>." >&2; exit 1; }
        [ -f "$C_PEM" ] || { echo "ERROR: PEM file not found: $C_PEM" >&2; exit 1; }
        ;;
      pat)
        [ -n "$C_AGENT_TOKEN" ] || { echo "ERROR: --auth pat requires --agent-token." >&2; exit 1; }
        ;;
      "") ;;  # no agent identity: the container will start, the agent just cannot act on GitHub
      *) echo "ERROR: --auth must be 'app' or 'pat' (got: $C_AUTH)." >&2; exit 1 ;;
    esac

    # Build the image if it is missing.
    if docker image inspect "$IMAGE" >/dev/null 2>&1; then
      echo "Docker image $IMAGE is present."
    else
      echo "Building Docker image $IMAGE ..."
      docker build -t "$IMAGE" -f "$REPO_DIR/bonsai/Dockerfile" "$REPO_DIR/bonsai" || {
        echo "ERROR: image build failed." >&2
        exit 1
      }
    fi

    if docker ps -a --format '{{.Names}}' | grep -q "^${C_CONTAINER}$"; then
      echo "ERROR: container $C_CONTAINER already exists. Stop or remove it first (manage.sh stop/destroy)." >&2
      exit 1
    fi

    # Assemble docker run arguments (env + optional PEM mount).
    ENV=()
    ENV+=(-e "BONSAI_REPO=$C_REPO")
    ENV+=(-e "BONSAI_RUNNER_NAME=$C_RUNNER_NAME_DISPLAY")
    [ -n "$C_ADMIN_TOKEN" ] && ENV+=(-e "BONSAI_ADMIN_TOKEN=$C_ADMIN_TOKEN")
    case "$C_AUTH" in
      app)
        ENV+=(-e "BONSAI_AUTH_MODE=app")
        ENV+=(-e "BONSAI_APP_ID=$C_APP_ID")
        ENV+=(-e "BONSAI_INSTALLATION_ID=$C_INST_ID")
        ;;
      pat)
        ENV+=(-e "BONSAI_AUTH_MODE=pat")
        ENV+=(-e "BONSAI_AGENT_TOKEN=$C_AGENT_TOKEN")
        ;;
    esac
    if [ -n "$C_LLM_URL" ]; then
      ENV+=(-e "BONSAI_LLM_URL=$C_LLM_URL")
      ENV+=(-e "BONSAI_LLM_MODEL_ID=$C_LLM_MODEL")
      ENV+=(-e "BONSAI_LLM_NAME=${C_LLM_NAME:-$C_LLM_MODEL}")
      [ -n "$C_LLM_CONTEXT" ] && ENV+=(-e "BONSAI_LLM_CONTEXT=$C_LLM_CONTEXT")
      [ -n "$C_LLM_OUTPUT" ] && ENV+=(-e "BONSAI_LLM_OUTPUT=$C_LLM_OUTPUT")
      [ -n "$C_LLM_KEY" ] && ENV+=(-e "BONSAI_LLM_API_KEY=$C_LLM_KEY")
    fi
    [ -n "$C_POLL" ] && ENV+=(-e "BONSAI_POLL_INTERVAL=$C_POLL")
    [ -n "$C_RUN_TIMEOUT" ] && ENV+=(-e "BONSAI_RUN_TIMEOUT=$C_RUN_TIMEOUT")

    VOLUMES=()
    [ -n "$C_PEM" ] && VOLUMES+=(-v "$C_PEM:/opt/bonsai/app.pem:ro")

    echo "Creating container $C_CONTAINER for $C_REPO ..."
    # shellcheck disable=SC2086
    docker run -d --name "$C_CONTAINER" ${ENV[@]+"${ENV[@]}"} ${VOLUMES[@]+"${VOLUMES[@]}"} "$IMAGE" \
      || { echo "ERROR: container creation failed." >&2; exit 1; }

    echo "Container $C_CONTAINER is up."
    echo "  - Target repo : $C_REPO"
    echo "  - Runner name : $C_RUNNER_NAME_DISPLAY"
    [ "$C_AUTH" = "app" ] && echo "  - Agent auth  : GitHub App (id $C_APP_ID, installation $C_INST_ID)"
    [ "$C_AUTH" = "pat" ] && echo "  - Agent auth  : user PAT"
    [ "$C_AUTH" = "" ] && echo "  - Agent auth  : none configured"
    [ -n "$C_LLM_URL" ] && echo "  - LLM         : $C_LLM_URL (model $C_LLM_MODEL)"
    [ -z "$C_LLM_URL" ] && echo "  - LLM         : not configured (OpenCode free models)"
    if [ -n "$C_ADMIN_TOKEN" ]; then
      echo "Waiting for the self-hosted runner to auto-register ..."
      for _ in $(seq 1 20); do
        if docker exec "$C_CONTAINER" test -f /opt/gh-runner/.runner >/dev/null 2>&1; then
          echo "Self-hosted runner registered: $C_RUNNER_NAME_DISPLAY"
          exit 0
        fi
        sleep 2
      done
      echo "Runner did not auto-register. You can register it manually with:"
      echo "  manage.sh runner register -t <token-from-Github-page>"
    else
      echo "No admin token given - register the self-hosted runner manually with:"
      echo "  manage.sh runner register -t <token-from-Github-page>"
    fi
    ;;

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
        echo "Runner:    not registered yet (use 'manage.sh runner register -t <token>')"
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

    # Deregister the self-hosted runner on GitHub first, so the repo does not
    # keep pointing at a container that is about to disappear. The removal
    # needs a token with admin on the repo: use -t/--token, or fall back to
    # the container's own BONSAI_ADMIN_TOKEN (the one used for registration).
    DEREQ_TOKEN="$TOKEN"
    if [ -z "$DEREQ_TOKEN" ]; then
      DEREQ_TOKEN="$(container_env BONSAI_ADMIN_TOKEN)" || true
    fi

    if [ -n "$DEREQ_TOKEN" ]; then
      # config.sh runs inside the container, so it must be running to exec it.
      if ! container_up; then
        echo "Starting the container briefly to deregister the runner ..."
        docker start "$CONTAINER" >/dev/null 2>&1 || true
        sleep 1
      fi
      if de test -f /opt/gh-runner/.runner >/dev/null 2>&1; then
        echo "Deregistering the self-hosted runner from GitHub ..."
        de sh -c 'pkill -f "[g]h-runner" || true'
        if docker exec \
          -e "ACTIONS_RUNNER_INPUT_TOKEN=$DEREQ_TOKEN" \
          "$CONTAINER" /opt/gh-runner/config.sh remove --unattended --token "$DEREQ_TOKEN" >/dev/null 2>&1; then
          echo "Runner deregistered from GitHub."
        else
          echo "WARNING: automatic deregistration failed." >&2
          echo "         If the runner still appears, delete it in the repo settings -> Actions -> Runners." >&2
        fi
      else
        echo "Runner was not registered locally; nothing to deregister."
      fi
    else
      echo "No runner token available (-t or the container's BONSAI_ADMIN_TOKEN)." >&2
      echo "If a runner is registered, delete it manually: repo settings -> Actions -> Runners." >&2
    fi

    docker stop "$CONTAINER" >/dev/null 2>&1 || true
    docker rm -f "$CONTAINER"
    echo "Container $CONTAINER removed. The local queue is gone with the container."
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
      create)
        # Create the queue database (and its full schema) if it does not exist
        # yet. Uses the shared schema.py so every table is initialised at once.
        de python3 -c '
import os, sqlite3, sys
sys.path.insert(0, "/opt/bonsai")
import schema
db = "/opt/bonsai/db/bonsai.db"
if os.path.exists(db):
    print("Database already exists at", db)
else:
    os.makedirs(os.path.dirname(db), exist_ok=True)
    conn = sqlite3.connect(db)
    schema.init(conn)
    conn.close()
    print("Created database at", db, "with the bonsai schema.")
'
        ;;
      delete)
        # Delete the queue database entirely.
        de python3 -c '
import os
db = "/opt/bonsai/db/bonsai.db"
if os.path.exists(db):
    os.remove(db)
    print("Deleted database at", db)
    print("NOTE: restart the container (manage.sh restart) so the running")
    print("      listener/orchestrator reconnect to a fresh empty database.")
else:
    print("No database file found at", db, " - nothing to delete.")
'
        ;;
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
        echo "usage: manage.sh db create | delete | set <id> <status> | clear" >&2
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
          echo "Runner: not registered yet (use 'manage.sh runner register -t <token>')"
        fi
        ;;
      register)
        # Register the self-hosted runner on GitHub via the container's
        # config.sh (unattended), then start the runner. The token is the
        # one GitHub prints on the "New self-hosted runner" page.
        if [ -z "$TOKEN" ]; then
          echo "ERROR: runner register requires -t/--token (the token from GitHub's 'New self-hosted runner' page)." >&2
          exit 1
        fi
        REPO="$(container_env BONSAI_REPO)"
        RUNNER_NAME="$(container_env BONSAI_RUNNER_NAME)"
        if [ -z "$REPO" ]; then
          echo "ERROR: container has no BONSAI_REPO set; cannot derive the registration URL." >&2
          exit 1
        fi
        echo "Registering the self-hosted runner for $REPO ..."
        if docker exec \
          -e "ACTIONS_RUNNER_INPUT_URL=https://github.com/$REPO" \
          -e "ACTIONS_RUNNER_INPUT_NAME=${RUNNER_NAME:-$(hostname)}" \
          -e "ACTIONS_RUNNER_INPUT_TOKEN=$TOKEN" \
          -e "ACTIONS_RUNNER_INPUT_LABELS=self-hosted,bonsai" \
          "$CONTAINER" /opt/gh-runner/config.sh --unattended --no-prompt; then
          echo "Runner configured. Starting it ..."
          docker exec -d "$CONTAINER" /opt/gh-runner/run.sh
          echo "Runner is up. Confirm it shows 'Online' in $REPO settings -> Actions -> Runners."
        else
          echo "ERROR: runner registration failed. Double-check the token and try again." >&2
          exit 1
        fi
        ;;
      deregister)
        # Deregister the self-hosted runner from GitHub (config.sh remove),
        # then clear its local config so it will not reconnect on restart.
        DEREQ_TOKEN="$TOKEN"
        if [ -z "$DEREQ_TOKEN" ]; then
          DEREQ_TOKEN="$(container_env BONSAI_ADMIN_TOKEN)" || true
        fi
        if [ -z "$DEREQ_TOKEN" ]; then
          echo "ERROR: runner deregister requires -t/--token (or the container's BONSAI_ADMIN_TOKEN)." >&2
          exit 1
        fi
        de sh -c 'pkill -f "[g]h-runner" || true'
        if docker exec \
          -e "ACTIONS_RUNNER_INPUT_TOKEN=$DEREQ_TOKEN" \
          "$CONTAINER" /opt/gh-runner/config.sh remove --unattended --token "$DEREQ_TOKEN" >/dev/null 2>&1; then
          echo "Runner deregistered from GitHub; local runner config removed."
        else
          echo "WARNING: GitHub-side deregistration failed." >&2
          echo "         Delete it manually in the repo settings -> Actions -> Runners, then:" >&2
          de sh -c 'rm -rf /opt/gh-runner/.runner /opt/gh-runner/.credentials /opt/gh-runner/.credentials_rsaparams'
          echo "Local runner config cleared."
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
          echo "ERROR: runner not registered yet. Use 'manage.sh runner register -t <token>' to register it." >&2
          exit 1
        fi
        ;;
      restart)
        if de test -f /opt/gh-runner/.runner >/dev/null 2>&1; then
          de sh -c 'touch /opt/gh-runner/runner.paused; pkill -f "[g]h-runner" || true'
          de sh -c 'rm -f /opt/gh-runner/runner.paused; /opt/gh-runner/run.sh >/dev/null 2>&1 &'
          echo "Runner restarted."
        else
          echo "ERROR: runner not registered yet. Use 'manage.sh runner register -t <token>' to register it." >&2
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
        echo "usage: manage.sh runner status|register -t TOKEN|deregister [-t TOKEN]|stop|start|restart|logs [N] [-f]" >&2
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

  install)
    # Install the workflow + agent files into a local checkout of the target
    # repo (host-side only - no Docker required). Copies the workflow, fills in
    # the agent identity, commits on a branch, pushes, and prints a PR hint.
    I_DIR=""
    I_LOGIN=""
    I_BRANCH="bonsai/install"
    I_SENDERS="__UNSET__"
    while [ $# -gt 0 ]; do
      case "$1" in
        --dir) I_DIR="$2"; shift 2 ;;
        --login) I_LOGIN="$2"; shift 2 ;;
        --branch) I_BRANCH="$2"; shift 2 ;;
        --senders) I_SENDERS="$2"; shift 2 ;;
        *) echo "ERROR: unknown option for install: $1" >&2; exit 1 ;;
      esac
    done
    if [ -z "$I_DIR" ]; then
      echo "ERROR: install requires --dir <path-to-local-checkout>." >&2
      exit 1
    fi
    if [ ! -d "$I_DIR/.git" ]; then
      echo "ERROR: $I_DIR is not a git repository." >&2
      exit 1
    fi
    if [ ! -f "$REPO_DIR/.github/workflows/bonsai.yml" ]; then
      echo "ERROR: cannot find $REPO_DIR/.github/workflows/bonsai.yml" >&2
      exit 1
    fi
    echo "Target repo: $I_DIR"
    echo "Source:      $REPO_DIR"

    # Default the allowlist to the repo owner (safe for public repos) unless
    # an explicit --senders value (even empty = no filter) was supplied.
    REMOTE_URL="$(git -C "$I_DIR" remote get-url origin 2>/dev/null || echo "")"
    OWNER_REPO="$(echo "$REMOTE_URL" | sed -E 's#(https?://|git@)github\.com[:/]##; s#\.git$##')"
    OWNER="${OWNER_REPO%%/*}"
    if [ "$I_SENDERS" = "__UNSET__" ]; then
      I_SENDERS="$OWNER"
    fi

    git -C "$I_DIR" checkout main 2>/dev/null || true
    git -C "$I_DIR" pull --ff-only || echo "WARN: could not fast-forward; continuing."

    if git -C "$I_DIR" show-ref --verify --quiet "refs/heads/$I_BRANCH"; then
      echo "ERROR: branch $I_BRANCH already exists in the target repo." >&2
      exit 1
    fi
    git -C "$I_DIR" checkout -b "$I_BRANCH"

    mkdir -p "$I_DIR/.github/workflows"
    cp "$REPO_DIR/.github/workflows/bonsai.yml" "$I_DIR/.github/workflows/bonsai.yml"

    # Copy the agent definitions so each role can read them from its tree.
    if [ -f "$REPO_DIR/AGENTS.md" ] && [ -d "$REPO_DIR/bonsai/agents" ]; then
      cp "$REPO_DIR/AGENTS.md" "$I_DIR/AGENTS.md"
      mkdir -p "$I_DIR/bonsai/agents"
      cp "$REPO_DIR"/bonsai/agents/*.md "$I_DIR/bonsai/agents/"
      echo "Copied AGENTS.md + bonsai/agents/ into the target repo"
    fi

    # Overwrite agent_login + allowed_senders regardless of the template's
    # current values, then verify each replacement.
    TMP_FILE="$(mktemp)"
    sed -E \
      -e "s#^([[:space:]]*agent_login:).*\$#\1 \"$I_LOGIN\"#" \
      -e "s#^([[:space:]]*allowed_senders:).*\$#\1 \"$I_SENDERS\"#" \
      "$I_DIR/.github/workflows/bonsai.yml" > "$TMP_FILE"
    mv "$TMP_FILE" "$I_DIR/.github/workflows/bonsai.yml"

    if grep -qF "agent_login: \"$I_LOGIN\"" "$I_DIR/.github/workflows/bonsai.yml"; then
      echo "Filled agent_login='$I_LOGIN' into .github/workflows/bonsai.yml"
    else
      echo "WARNING: could not verify agent_login='$I_LOGIN' in the workflow." >&2
    fi
    if grep -qF "allowed_senders: \"$I_SENDERS\"" "$I_DIR/.github/workflows/bonsai.yml"; then
      echo "Filled allowed_senders='$I_SENDERS' into .github/workflows/bonsai.yml"
    else
      echo "WARNING: could not verify allowed_senders='$I_SENDERS' in the workflow." >&2
    fi

    git -C "$I_DIR" add .github/workflows/bonsai.yml
    if [ -f "$I_DIR/AGENTS.md" ]; then
      git -C "$I_DIR" add AGENTS.md bonsai/agents
    fi
    git -C "$I_DIR" commit -m "chore: add Bonsai agentic harness

- .github/workflows/bonsai.yml: captures GitHub events on a self-hosted runner
- agent_login variable: agent identity for self-event skipping (filled in at install time)
- AGENTS.md + bonsai/agents/: multi-role agent definitions (implementer, tester, reviewer)"

    git -C "$I_DIR" push -u origin "$I_BRANCH"

    echo ""
    echo "================================================"
    echo " Installed on branch: $I_BRANCH"
    echo " Open a PR to enable Bonsai, e.g.:"
    echo ""
    echo "   gh pr create -R $OWNER_REPO --head $I_BRANCH \\"
    echo "     --title 'chore: add Bonsai agentic harness' \\"
    echo "     --body 'Installs the Bonsai workflow + agent identity config.'"
    echo "================================================"
    ;;

  *)
    echo "Unknown command: $CMD" >&2
    echo "Run './manage.sh' with no arguments to see all commands." >&2
    exit 1
    ;;
esac