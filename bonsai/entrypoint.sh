#!/bin/sh
set -eu

# ---------------------------------------------------------------------------
# 1. Generate the OpenCode config for the configured local LLM.
#    The LLM must be any OpenAI-compatible server; we enable tools so the
#    agent can drive the gh CLI and edit files.
# ---------------------------------------------------------------------------
if [ -n "${BONSAI_LLM_URL:-}" ] && [ -n "${BONSAI_LLM_MODEL_ID:-}" ]; then
  mkdir -p "$HOME/.config/opencode"

  # Only add the credential lookup if the LLM actually wants a key.
  if [ -n "${BONSAI_LLM_API_KEY:-}" ]; then
    APIKEY_LINE='"env": ["BONSAI_LLM_API_KEY"],'
  else
    APIKEY_LINE=""
  fi

  # The model name is shown in OpenCode's UI/logs.
  MODEL_NAME="${BONSAI_LLM_NAME:-$BONSAI_LLM_MODEL_ID}"

  cat > "$HOME/.config/opencode/opencode.json" <<EOF
{
  "\$schema": "https://opencode.ai/config.json",
  "model": "local/$BONSAI_LLM_MODEL_ID",
  "providers": {
    "local": {
      "name": "Bonsai local LLM",
      $APIKEY_LINE
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": {
        "baseURL": "$BONSAI_LLM_URL"
      },
      "models": {
        "$BONSAI_LLM_MODEL_ID": {
          "name": "$MODEL_NAME",
          "capabilities": { "tools": true, "input": ["text"], "output": ["text"] },
          "limit": { "context": ${BONSAI_LLM_CONTEXT:-131072}, "output": ${BONSAI_LLM_OUTPUT:-8192} }
        }
      }
    }
  }
}
EOF
  echo "[entrypoint] opencode configured for $BONSAI_LLM_URL (model: $BONSAI_LLM_MODEL_ID)"
else
  echo "[entrypoint] WARNING: BONSAI_LLM_URL/BONSAI_LLM_MODEL_ID not set; agent has no model configured"
fi

# ---------------------------------------------------------------------------
# 2. Configure the self-hosted runner on first start.
#    The runner needs a user token with admin on the repo (BONSAI_ADMIN_TOKEN).
# ---------------------------------------------------------------------------
if [ ! -f /opt/gh-runner/.runner ]; then
  if [ -n "${BONSAI_ADMIN_TOKEN:-}" ] && [ -n "${BONSAI_REPO:-}" ]; then
    echo "[entrypoint] registering self-hosted runner for $BONSAI_REPO ..."
    if ( cd /opt/gh-runner && ./config.sh \
        --url "https://github.com/$BONSAI_REPO" \
        --token "$BONSAI_ADMIN_TOKEN" \
        --name "${BONSAI_RUNNER_NAME:-bonsai-runner}" \
        --labels "self-hosted,bonsai" \
        --unattended --no-prompt ); then
      echo "[entrypoint] self-hosted runner registered."
    else
      echo "[entrypoint] ERROR: runner registration failed (bad token? repo access?)."
      echo "[entrypoint] The container stays running - install.sh will offer to"
      echo "[entrypoint] register the runner for you interactively."
    fi
  else
    echo "[entrypoint] WARNING: no BONSAI_ADMIN_TOKEN given; runner NOT registered."
    echo "[entrypoint] install.sh will offer to register the self-hosted runner for you."
  fi
else
  echo "[entrypoint] runner already configured"
fi

# ---------------------------------------------------------------------------
# 3. Start services.
#    - runner in the background (skipped while the runner.paused sentinel
#      left by manage.sh is in place, so a pause survives restarts)
#    - orchestrator under a small watchdog: the long-running daemon that
#      drives the multi-role agent flows; restarted after 5s if it crashes,
#      unless deliberately stopped via manage.sh (sentinel file)
#    - listener under a small watchdog: enqueues inbound events; restarted
#      after 5s if it crashes, unless deliberately stopped via manage.sh
#    - the container is kept alive by `tail`, so the listener and
#      orchestrator can be stopped/started independently of the runner
# ---------------------------------------------------------------------------
LISTENER_PAUSED_FILE=/opt/bonsai/listener.paused

RUNNER_PAUSED_FILE=/opt/gh-runner/runner.paused

# Unique marker for *this container's* listener, minted on every start.
# The watchdog passes it to the listener as --watchdog-token, so
# manage.sh can recognise the real listener and never mistake a process
# that merely runs the same 'python3 /opt/bonsai/listener.py' command
# (the agent testing it, a manual command, a test script, ...) for it.
LISTENER_TOKEN_FILE=/opt/bonsai/listener.token
LISTENER_TOKEN="$(head -c 8 /dev/urandom | od -An -v -tx1 | tr -d ' \n')"
printf '%s' "$LISTENER_TOKEN" > "$LISTENER_TOKEN_FILE"

# Same marker treatment for the orchestrator daemon: a per-startup token on
# its command line (--orchestrator-token) so manage.sh can identify the real
# orchestrator and never mistake another process for it.
ORCHESTRATOR_PAUSED_FILE=/opt/bonsai/orchestrator.paused
ORCHESTRATOR_TOKEN_FILE=/opt/bonsai/orchestrator.token
ORCHESTRATOR_TOKEN="$(head -c 8 /dev/urandom | od -An -v -tx1 | tr -d ' \n')"
printf '%s' "$ORCHESTRATOR_TOKEN" > "$ORCHESTRATOR_TOKEN_FILE"

if [ -f /opt/gh-runner/.runner ]; then
  if [ -f "$RUNNER_PAUSED_FILE" ]; then
    # Deliberately stopped by manage.sh: stay out of the way.
    echo "[entrypoint] runner is paused (sentinel found); start it with: manage.sh runner start"
  else
    echo "[entrypoint] starting runner ..."
    /opt/gh-runner/run.sh &
  fi
else
  echo "[entrypoint] runner not registered yet; will start once you register it manually"
fi

echo "[entrypoint] starting orchestrator (watchdog enabled) ..."
(
  while true; do
    if [ -f "$ORCHESTRATOR_PAUSED_FILE" ]; then
      # Deliberately stopped by manage.sh: stay out of the way.
      sleep 5
      continue
    fi
    # `|| true`: the orchestrator is *expected* to exit non-zero when
    # manage.sh pkills it (or when it crashes). See the listener note above
    # for why this keeps the watchdog alive.
    python3 /opt/bonsai/orchestrator.py --orchestrator-token "$ORCHESTRATOR_TOKEN" || true
    if [ -f "$ORCHESTRATOR_PAUSED_FILE" ]; then
      continue
    fi
    echo "[entrypoint] orchestrator exited unexpectedly; restarting in 5s ..."
    sleep 5
  done
) &

echo "[entrypoint] starting listener (watchdog enabled) ..."
(
  while true; do
    if [ -f "$LISTENER_PAUSED_FILE" ]; then
      # Deliberately stopped by manage.sh: stay out of the way.
      sleep 5
      continue
    fi
    # `|| true`: the listener is *expected* to exit non-zero when
    # manage.sh pkills it (or when it crashes), and under `set -e` a
    # failing command would otherwise kill this watchdog subshell, so the
    # sentinel check below (and the auto-restart) would never be reached.
    # The --watchdog-token argument is ignored by the listener; it only
    # lets manage.sh identify this exact process (see LISTENER_TOKEN above).
    python3 /opt/bonsai/listener.py --watchdog-token "$LISTENER_TOKEN" || true
    if [ -f "$LISTENER_PAUSED_FILE" ]; then
      continue
    fi
    echo "[entrypoint] listener exited unexpectedly; restarting in 5s ..."
    sleep 5
  done
) &

# Keep the container alive independently of the listener.
tail -f /dev/null
