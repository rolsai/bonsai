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
      echo "[entrypoint] The container stays running - setup.sh will offer to"
      echo "[entrypoint] register the runner for you interactively."
    fi
  else
    echo "[entrypoint] WARNING: no BONSAI_ADMIN_TOKEN given; runner NOT registered."
    echo "[entrypoint] setup.sh will offer to register the self-hosted runner for you."
  fi
else
  echo "[entrypoint] runner already configured"
fi

# ---------------------------------------------------------------------------
# 3. Start services.
#    - runner in the background
#    - listener in the foreground (keeps the container alive)
# ---------------------------------------------------------------------------
if [ -f /opt/gh-runner/.runner ]; then
  echo "[entrypoint] starting runner ..."
  /opt/gh-runner/run.sh &
else
  echo "[entrypoint] runner not registered yet; will start once you register it manually"
fi

echo "[entrypoint] starting listener ..."
exec python3 /opt/bonsai/listener.py
