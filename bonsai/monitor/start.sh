#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# Start the Bonsai monitor in the background.
#
# The monitor watches every Bonsai container and serves a dashboard on
# http://127.0.0.1:8889/ (see README.md for all options). Besides the live
# agent-flow view, its buttons run the real manage.sh operations
# (bonsai/scripts/manage.sh) for the target container.
#
# Environment variables (optional):
#   BONSAI_MONITOR_PORT      HTTP port                     (default 8889)
#   BONSAI_MONITOR_BIND      bind address                  (default 127.0.0.1)
#   BONSAI_MONITOR_INTERVAL  polling interval, seconds     (default 5)
#   BONSAI_MONITOR_DB        queue path in the containers  (default /opt/bonsai/db/bonsai.db)
#   BONSAI_MONITOR_MATCH     container-name regex          (default bonsai[_-]... / ...[_-]bonsai)
#   BONSAI_MONITOR_MANAGE    path to manage.sh             (default ../scripts/manage.sh)
# ---------------------------------------------------------------------------
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PIDFILE="$DIR/.monitor.pid"
LOGFILE="$DIR/monitor.log"

if ! command -v python3 >/dev/null 2>&1; then
  echo "ERROR: python3 is required but was not found on PATH." >&2
  exit 1
fi
if ! command -v docker >/dev/null 2>&1; then
  echo "ERROR: the docker CLI is required but was not found on PATH." >&2
  exit 1
fi

if [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
  echo "Bonsai monitor is already running (pid $(cat "$PIDFILE"))."
  exit 0
fi
rm -f "$PIDFILE"

export BONSAI_MONITOR_PORT="${BONSAI_MONITOR_PORT:-8889}"
export BONSAI_MONITOR_BIND="${BONSAI_MONITOR_BIND:-127.0.0.1}"
export BONSAI_MONITOR_INTERVAL="${BONSAI_MONITOR_INTERVAL:-5}"
export BONSAI_MONITOR_DB="${BONSAI_MONITOR_DB:-/opt/bonsai/db/bonsai.db}"

nohup python3 "$DIR/monitor.py" >>"$LOGFILE" 2>&1 &
echo $! >"$PIDFILE"

# Give the server a moment to bind, then verify it actually started.
for _ in 1 2 3 4 5 6 7 8 9 10; do
  if kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
    break
  fi
  sleep 0.5
done
if ! kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
  echo "ERROR: monitor failed to start; last log lines:" >&2
  tail -5 "$LOGFILE" >&2 2>/dev/null || true
  exit 1
fi

echo "Bonsai monitor started (pid $(cat "$PIDFILE"))."
echo "  Dashboard:  http://$BONSAI_MONITOR_BIND:$BONSAI_MONITOR_PORT/"
echo "  API:        http://$BONSAI_MONITOR_BIND:$BONSAI_MONITOR_PORT/api/state"
echo "  Log:        $LOGFILE"
echo "  Stop:       $DIR/stop.sh"