#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# Bonsai local environment setup.
#
# Walks you through:
#   1. target repository (owner/repo)
#   2. your PAT (admin on the repo) for registering the self-hosted runner
#   3. agent identity: GitHub App (recommended) or user PAT
#   4. local LLM endpoint + model id
#
# Then: builds the Docker image, starts the container, and optionally
# installs the workflow into a local checkout of the target repo.
# ---------------------------------------------------------------------------
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
IMAGE="bonsai:harness"

echo "=============================================="
echo " Bonsai local environment setup"
echo "=============================================="

# --- 0. Docker -------------------------------------------------------------
if ! command -v docker >/dev/null 2>&1; then
  echo "ERROR: Docker is not installed. Install Docker Desktop and try again." >&2
  exit 1
fi
if ! docker info >/dev/null 2>&1; then
  echo "ERROR: Docker daemon is not running. Start Docker Desktop and try again." >&2
  exit 1
fi

# --- 1. Target repository ---------------------------------------------------
echo ""
read -rp "Target repository (owner/repo): " TARGET_REPO
if [[ ! "$TARGET_REPO" =~ ^[^/]+/[^/]+$ ]]; then
  echo "ERROR: expected 'owner/repo' format." >&2
  exit 1
fi
REPO_NAME="${TARGET_REPO##*/}"

# --- 2. Your PAT for the runner --------------------------------------------
echo ""
echo "The self-hosted runner is registered with YOUR token (needs admin on the repo)."
read -rsp "Your GitHub PAT (admin on $TARGET_REPO): " ADMIN_TOKEN
echo ""
STATUS="$(curl -s -o /dev/null -w '%{http_code}' \
  -H "Authorization: token ${ADMIN_TOKEN}" https://api.github.com/user)"
if [ "$STATUS" != "200" ]; then
  echo "ERROR: PAT validation failed (HTTP $STATUS)." >&2
  exit 1
fi

# --- 3. Agent identity ------------------------------------------------------
echo ""
echo "How should the agent act on GitHub?"
echo "  [1] GitHub App (recommended) - agent acts as <app>[bot]"
echo "  [2] User account with a PAT - agent acts as a user/bot account"
read -rp "Choose [1/2] [1]: " AUTH_CHOICE
AUTH_CHOICE="${AUTH_CHOICE:-1}"

DOCKER_EXTRA_ENVS=()
PEM_FILE=""

if [ "$AUTH_CHOICE" = "1" ]; then
  read -rp "GitHub App ID (numeric): " APP_ID
  read -rp "Installation ID for $TARGET_REPO: " INSTALLATION_ID
  read -rp "Path to the App PEM private key: " PEM_FILE
  if [ ! -f "$PEM_FILE" ]; then
    echo "ERROR: PEM file not found: $PEM_FILE" >&2
    exit 1
  fi
  read -rp "Agent login (e.g. my-app[bot]): " AGENT_LOGIN
  DOCKER_EXTRA_ENVS+=(
    -e BONSAI_AUTH_MODE=app
    -e "BONSAI_APP_ID=$APP_ID"
    -e "BONSAI_INSTALLATION_ID=$INSTALLATION_ID"
  )
elif [ "$AUTH_CHOICE" = "2" ]; then
  read -rp "Agent GitHub login: " AGENT_LOGIN
  read -rsp "Agent GitHub PAT (repo scope): " AGENT_TOKEN
  echo ""
  STATUS="$(curl -s -o /dev/null -w '%{http_code}' \
    -H "Authorization: token ${AGENT_TOKEN}" https://api.github.com/user)"
  if [ "$STATUS" != "200" ]; then
    echo "ERROR: agent PAT validation failed (HTTP $STATUS)." >&2
    exit 1
  fi
  DOCKER_EXTRA_ENVS+=(
    -e BONSAI_AUTH_MODE=pat
    -e "BONSAI_AGENT_TOKEN=$AGENT_TOKEN"
  )
else
  echo "ERROR: invalid choice." >&2
  exit 1
fi

# --- 4. Local LLM ----------------------------------------------------------
echo ""
echo "Local LLM (any OpenAI-compatible server with tool calling support)."
echo "Tip: from inside Docker reach your machine via http://host.docker.internal:<port>/v1"
echo "     See docs/LLM.md for vLLM/Ollama/LM Studio setup."
read -rp "LLM endpoint URL: " LLM_URL
read -rp "Model id (as served by the LLM): " LLM_MODEL_ID
read -rp "Display name [same as model id]: " LLM_NAME
LLM_NAME="${LLM_NAME:-$LLM_MODEL_ID}"
read -rp "Context length [131072]: " LLM_CONTEXT
LLM_CONTEXT="${LLM_CONTEXT:-131072}"
read -rp "Max output tokens [8192]: " LLM_OUTPUT
LLM_OUTPUT="${LLM_OUTPUT:-8192}"
read -rp "LLM API key (Enter to skip): " LLM_KEY

# --- 5. Build image ----------------------------------------------------------
echo ""
echo "Building Docker image $IMAGE ..."
docker build -t "$IMAGE" -f "$REPO_DIR/harness/Dockerfile" "$REPO_DIR/harness"

# --- 6. Start container ------------------------------------------------------
CONTAINER_NAME="bonsai-$REPO_NAME"
docker rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true

DOCKER_PEM_MOUNT=()
if [ "$AUTH_CHOICE" = "1" ]; then
  DOCKER_PEM_MOUNT+=(-v "$PEM_FILE:/opt/bonsai/app.pem:ro")
fi

echo "Starting container $CONTAINER_NAME ..."
# ${arr[@]+...} keeps this compatible with bash 3.2 + set -u (macOS default).
docker run -d --name "$CONTAINER_NAME" \
  -e "BONSAI_REPO=$TARGET_REPO" \
  -e "BONSAI_RUNNER_NAME=bonsai-runner-$REPO_NAME" \
  -e "BONSAI_ADMIN_TOKEN=$ADMIN_TOKEN" \
  -e "BONSAI_AGENT_LOGIN=$AGENT_LOGIN" \
  ${DOCKER_EXTRA_ENVS[@]+"${DOCKER_EXTRA_ENVS[@]}"} \
  ${DOCKER_PEM_MOUNT[@]+"${DOCKER_PEM_MOUNT[@]}"} \
  -e "BONSAI_LLM_URL=$LLM_URL" \
  -e "BONSAI_LLM_MODEL_ID=$LLM_MODEL_ID" \
  -e "BONSAI_LLM_NAME=$LLM_NAME" \
  -e "BONSAI_LLM_CONTEXT=$LLM_CONTEXT" \
  -e "BONSAI_LLM_OUTPUT=$LLM_OUTPUT" \
  ${LLM_KEY:+-e "BONSAI_LLM_API_KEY=$LLM_KEY"} \
  "$IMAGE"

echo ""
echo "Done. Container '$CONTAINER_NAME' is running."
echo "  Watch:    docker logs -f $CONTAINER_NAME"
echo "  Queue:    docker exec $CONTAINER_NAME python3 -c \"import sqlite3; [print(r) for r in sqlite3.connect('/opt/bonsai/db/bonsai.db').execute('SELECT id,event_name,action,repo_full_name,status FROM events ORDER BY id DESC LIMIT 10')]\""
echo "  Agent log: docker exec $CONTAINER_NAME ls /opt/bonsai/logs/"

# --- 7. Optional: install into the target repo --------------------------------
echo ""
read -rp "Install the workflow into a local checkout of $TARGET_REPO now? [Y/n]: " DO_INSTALL
if [[ ! "$DO_INSTALL" =~ ^[Nn]$ ]]; then
  read -rp "Path to the local checkout (absolute): " TARGET_DIR
  "$REPO_DIR/harness/scripts/install.sh" "$TARGET_DIR" "$AGENT_LOGIN"
fi

echo ""
echo "All set. Open the suggested PR, and Bonsai will start acting on GitHub events for $TARGET_REPO."
