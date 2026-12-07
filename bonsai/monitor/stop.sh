#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# Stop the Bonsai monitor (started by start.sh).
# ---------------------------------------------------------------------------
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PIDFILE="$DIR/.monitor.pid"

STOPPED=0
if [ -f "$PIDFILE" ]; then
  PID="$(cat "$PIDFILE")"
  if kill -0 "$PID" 2>/dev/null; then
    kill "$PID"
    echo "Stopped monitor (pid $PID)."
    STOPPED=1
  fi
  rm -f "$PIDFILE"
else
  # Fallback: no pidfile, try to find a running monitor.py instance.
  PIDS="$(pgrep -f "python3 $DIR/monitor.py" || true)"
  if [ -n "$PIDS" ]; then
    kill $PIDS && echo "Stopped monitor (pids $PIDS)." && STOPPED=1
  fi
fi

if [ "$STOPPED" -eq 0 ]; then
  echo "No running monitor found."
fi
