#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# Bonsai local environment setup.
#
# Walks you through:
#   1. target repository (owner/repo)
#   2. your PAT (admin on the repo) for registering the self-hosted runner
#   3. agent identity: GitHub App (recommended) or user PAT
#   4. local LLM endpoint (auto-detects the model from /models) — or skip
#      to use OpenCode's free models
#
# Then: builds the Docker image, starts the container, runs a test query to
# verify the LLM, and optionally installs the workflow into a local checkout
# of the target repo.
# ---------------------------------------------------------------------------
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
IMAGE="bonsai:harness"

echo "=============================================="
echo " Bonsai local environment setup"
echo "=============================================="

# Print a section header: a blank line before, so each step stands out.
section() {
  echo ""
  echo "============ $1 ============"
}

# base64url-encode stdin (JWT needs base64url without padding).
b64url() {
  openssl base64 -A | tr '+/' '-_' | tr -d '='
}

# Mint a short-lived GitHub App JWT signed with the app's PEM private key.
# "iss" must be the App ID - GitHub rejects the token without it.
# Uses openssl only, so no Python cryptography dependency on the host.
app_jwt() {
  local app_id="$1" pem="$2" now header payload signing_input sig
  now="$(date -u +%s)"
  header="$(printf '%s' '{"alg":"RS256","typ":"JWT"}' | b64url)"
  payload="$(printf '%s' "{\"iss\":\"$app_id\",\"iat\":$((now - 60)),\"exp\":$((now + 599))}" | b64url)"
  signing_input="${header}.${payload}"
  sig="$(printf '%s' "$signing_input" | openssl dgst -sha256 -sign "$pem" | b64url)"
  printf '%s.%s' "$signing_input" "$sig"
}

# --- 0. Docker -------------------------------------------------------------
section "Docker check"
if ! command -v docker >/dev/null 2>&1; then
  {
    echo "ERROR: Docker is not installed."
    echo "  Install Docker Desktop: https://www.docker.com/products/docker-desktop/"
    echo "  (macOS / Windows / Linux)"
  } >&2
  exit 1
fi
if ! docker info >/dev/null 2>&1; then
  {
    echo "ERROR: Docker daemon is not running."
    echo "  macOS / Windows: open Docker Desktop (it starts the daemon automatically)."
    echo "  Linux:           sudo systemctl start docker"
  } >&2
  exit 1
fi

# --- 1. Target repository ---------------------------------------------------
section "Target repository"
read -rp "Target repository (owner/repo): " TARGET_REPO
if [[ ! "$TARGET_REPO" =~ ^[^/]+/[^/]+$ ]]; then
  echo "ERROR: expected 'owner/repo' format." >&2
  exit 1
fi
REPO_NAME="${TARGET_REPO##*/}"

# --- 2. Your PAT for the runner --------------------------------------------
section "Runner registration token (PAT)"
echo "The self-hosted runner is registered with YOUR token (needs admin on the repo)."
echo "IMPORTANT: this token is used ONLY to register the self-hosted runner."
echo "            It is NOT used by the agent - the agent gets its own identity"
echo "            (GitHub App or bot PAT) in the next step."
cat <<'PATGUIDE'
  How to create it:
    1. Go to https://github.com/settings/tokens/new
    2. "Note": whatever (e.g. "bonsai runner")
    3. Expiration: as you like (Never is fine for local)
    4. Fine-grained token -> "Repository access" -> "Only select repositories"
         -> pick $TARGET_REPO -> permission "Administration: Read and write"
       (or a classic token with "repo" scope)
  Your account must be an owner/admin of the target repo.
PATGUIDE
read -rsp "Your GitHub PAT (admin on $TARGET_REPO) [Enter to skip, register the runner manually later]: " ADMIN_TOKEN
echo ""
if [ -n "$ADMIN_TOKEN" ]; then
  STATUS="$(curl -s -o /dev/null -w '%{http_code}' \
    -H "Authorization: token ${ADMIN_TOKEN}" https://api.github.com/user)"
  if [ "$STATUS" != "200" ]; then
    echo "ERROR: PAT validation failed (HTTP $STATUS)." >&2
    exit 1
  fi
else
  echo "Skipping the PAT: you will register the self-hosted runner manually."
  echo "Right after the container starts, setup will offer to register it for you"
  echo "inside the container - just paste the token GitHub shows you."
fi

# --- 3. Agent identity ------------------------------------------------------
section "Agent identity"
echo "How should the agent act on GitHub?"
echo "  [1] GitHub App (recommended) - agent acts as <app-name>[bot]"
echo "  [2] User account with a PAT - agent acts as a user/bot account"
read -rp "Choose [1/2] [1]: " AUTH_CHOICE
AUTH_CHOICE="${AUTH_CHOICE:-1}"

DOCKER_EXTRA_ENVS=()
PEM_FILE=""

if [ "$AUTH_CHOICE" = "1" ]; then
  cat <<'APPGUIDE'
  How to create a GitHub App (a few minutes):
    1. Open https://github.com/settings/apps/new  (personal) or
       https://github.com/organizations/<org>/settings/apps/new  (org)
    2. "GitHub App name": this becomes the bot identity, e.g. "bonsai" -> acts as bonsai[bot]
    3. "URL": any URL is fine, e.g. https://github.com/<you>/bonsai
    4. "Webhook": choose "Deactivate webhooks"
    5. "Repository permissions" -> set:
         Contents:        Read and write
         Issues:          Read and write
         Pull requests:   Read and write
         Workflows:       Read and write   (so the agent can create/modify CI workflow files)
         Actions:         Read only
    6. "Create your GitHub App"
    7. You land on the app's Settings tab: copy the "App ID" (shown right away)
    8. "Generate private key" -> "PEM" -> save the downloaded .pem file
       (if the popup does not appear: Credentials tab -> Key pairs ->
        "Generate a new key pair")
    9. "Install App" (top of the Settings tab) -> "Only on this
       organization/user" -> choose the target repo(s)
    10. (Only if the automatic lookup below fails:) open the installation's
        settings page and copy the "Installation ID" from its URL:
        https://github.com/settings/installations/<INSTALLATION_ID>
APPGUIDE
  read -rp "GitHub App ID (numeric): " APP_ID
  read -rp "Path to the App PEM private key: " PEM_FILE
  if [ ! -f "$PEM_FILE" ]; then
    echo "ERROR: PEM file not found: $PEM_FILE" >&2
    exit 1
  fi

  # From here on we can ask the GitHub API for the details ourselves:
  # a short-lived JWT minted from the App ID + PEM authenticates the calls.
  echo "Verifying the GitHub App (id: $APP_ID) and fetching its details..."
  APP_JWT="$(app_jwt "$APP_ID" "$PEM_FILE")" || APP_JWT=""
  APP_RESP="$(curl -s -H "Authorization: Bearer $APP_JWT" -H 'Accept: application/vnd.github+json' https://api.github.com/app 2>/dev/null)" || APP_RESP=""
  APP_NAME="$(printf '%s' "$APP_RESP" | python3 -c '
import json, sys
try: print(json.load(sys.stdin).get("name", ""))
except Exception: print("")')"
  if [ -n "$APP_NAME" ]; then
    echo "GitHub App found: $APP_NAME (the agent acts as ${APP_NAME}[bot])"
  else
    echo "WARNING: could not verify the GitHub App - you will type the details manually."
    echo "  API response: $(printf '%s' "$APP_RESP" | python3 -c 'import json,sys
try: d=json.load(sys.stdin); print(d.get("message", d))
except Exception: print(sys.stdin.read() or "empty")' 2>/dev/null)"
  fi

  # Agent login: pre-filled from the API, Enter to accept.
  AGENT_LOGIN="${APP_NAME}[bot]"
  read -rp "Agent login (the bot identity) [$AGENT_LOGIN]: " NEW_LOGIN
  [ -n "$NEW_LOGIN" ] && AGENT_LOGIN="$NEW_LOGIN"
  if [ -z "$AGENT_LOGIN" ]; then
    read -rp "Agent login (the bot identity, e.g. my-app[bot]): " AGENT_LOGIN
  fi
  echo "This login is filled into the installed workflow's agent_login variable"
  echo "for $TARGET_REPO - the workflow skips the agent's own events."

  # Installation ID: GET /app/installations, filtered by the target repo owner.
  OWNER="${TARGET_REPO%%/*}"
  INST_RESP="$(curl -s -H "Authorization: Bearer $APP_JWT" -H 'Accept: application/vnd.github+json' "https://api.github.com/app/installations?per_page=100" 2>/dev/null)" || INST_RESP=""
  INSTALLATION_ID="$(printf '%s' "$INST_RESP" | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
except Exception:
    sys.exit(0)
# The API may return a bare list or an object with total_count + installations.
insts = d if isinstance(d, list) else d.get("installations", [])
owner = sys.argv[1].lower()
for i in insts:
    if i.get("account", {}).get("login", "").lower() == owner:
        print(i["id"])
        break
' "$OWNER" 2>/dev/null)"
  if [ -n "$INSTALLATION_ID" ]; then
    echo "Found Installation ID for $OWNER: $INSTALLATION_ID"
  else
    echo "Could not look up the Installation ID automatically."
    echo "Find it on the installation settings page and copy it from the URL:"
    echo "  https://github.com/settings/installations/<INSTALLATION_ID>"
    read -rp "Installation ID for $TARGET_REPO (numeric): " INSTALLATION_ID
  fi
  case "$INSTALLATION_ID" in
    ''|*[!0-9]*)
      echo "ERROR: Installation ID must be numeric (got: '$INSTALLATION_ID')." >&2
      exit 1
      ;;
  esac
  DOCKER_EXTRA_ENVS+=(
    -e BONSAI_AUTH_MODE=app
    -e "BONSAI_APP_ID=$APP_ID"
    -e "BONSAI_INSTALLATION_ID=$INSTALLATION_ID"
  )
elif [ "$AUTH_CHOICE" = "2" ]; then
  cat <<'BOTGUIDE'
  How to create a bot account + PAT:
    1. Sign up for a free GitHub account for the agent, e.g. <name>-bot
    2. Log in as that bot account, then create a PAT at
       https://github.com/settings/tokens/new  with "repo" scope
       (fine-grained: access to the target repo with Contents/Issues/Pull
        requests: Read and write)
    3. In the target repo, add the bot account as a collaborator:
       Settings -> Collaborators and teams -> add the bot (at least Write,
       Admin recommended so it can open PRs)
BOTGUIDE
  read -rp "Agent GitHub login: " AGENT_LOGIN
  echo "This login is filled into the installed workflow's agent_login variable"
  echo "for $TARGET_REPO - the workflow skips the agent's own events."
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
section "Local LLM"
echo "Local LLM (any OpenAI-compatible server with tool calling support)."
echo "Tip: from inside Docker reach your machine via http://host.docker.internal:<port>/v1"
echo "(Press Enter to skip and use OpenCode's built-in free models.)"
echo ""
read -rp "LLM endpoint URL [Enter to skip]: " LLM_URL

DOCKER_LLM_ENVS=()
LLM_NAME=""
LLM_CONTEXT=""

if [ -n "$LLM_URL" ]; then
  # Normalise the URL the user pasted:
  #   http://host:8000/v1/chat/completions  ->  http://host:8000/v1
  #   http://host:8000/v1/                  ->  http://host:8000/v1
  BASE_URL="${LLM_URL%/}"
  case "$BASE_URL" in
    */chat/completions) BASE_URL="${BASE_URL%/chat/completions}" ;;
  esac
  [ "${BASE_URL%/}" != "$BASE_URL" ] && BASE_URL="${BASE_URL%/}"

  read -rp "LLM API key (Enter to skip if none): " LLM_KEY

  AUTH_OPT=""
  [ -n "${LLM_KEY:-}" ] && AUTH_OPT="-H Authorization:Bearer\ ${LLM_KEY}"

  echo "Querying ${BASE_URL}/models for available models..."
  MODELS_JSON="$(curl -fsS $AUTH_OPT "${BASE_URL}/models" 2>/dev/null || echo "")"

  MODEL_LINES="$(printf '%s' "$MODELS_JSON" | python3 -c '
import sys, json
def get(m, *keys):
    for k in keys:
        if k in m and m[k]:
            return m[k]
    return ""
try:
    d = json.load(sys.stdin)
except Exception:
    sys.exit(0)
for m in d.get("data", []):
    mid = m.get("id", "")
    ctx = get(m, "max_model_len", "maxModelLen", "context_length",
              "max_context", "context_length", "max_input_tokens")
    print(f"{mid}\t{ctx}")
' 2>/dev/null)"

  if [ -n "$MODEL_LINES" ]; then
    if [ "$(printf '%s\n' "$MODEL_LINES" | wc -l)" -eq 1 ]; then
      CHOSEN="$(printf '%s\n' "$MODEL_LINES" | head -1)"
    else
      echo "Available models:"
      printf '%s\n' "$MODEL_LINES" | nl | while read -r n line; do
        echo "  $n. $line"
      done
      read -rp "Select model number: " IDX
      CHOSEN="$(printf '%s\n' "$MODEL_LINES" | sed -n "${IDX}p")"
    fi
    LLM_MODEL_ID="${CHOSEN%%	*}"
    LLM_NAME="${LLM_MODEL_ID}"
    LLM_CONTEXT="${CHOSEN##*	}"
    [ -z "$LLM_CONTEXT" ] && LLM_CONTEXT=131072
    echo "Detected model: $LLM_MODEL_ID (context: $LLM_CONTEXT)"
    DOCKER_LLM_ENVS+=(
      -e "BONSAI_LLM_URL=$BASE_URL"
      -e "BONSAI_LLM_MODEL_ID=$LLM_MODEL_ID"
      -e "BONSAI_LLM_NAME=$LLM_NAME"
      -e "BONSAI_LLM_CONTEXT=$LLM_CONTEXT"
    )
    [ -n "${LLM_KEY:-}" ] && DOCKER_LLM_ENVS+=(-e "BONSAI_LLM_API_KEY=$LLM_KEY")
  else
    echo "WARNING: could not fetch model list from ${BASE_URL}/models."
    echo "Falling back to manual entry."
    read -rp "Model id (as served by the LLM): " LLM_MODEL_ID
    read -rp "Display name [$LLM_MODEL_ID]: " LLM_NAME
    LLM_NAME="${LLM_NAME:-$LLM_MODEL_ID}"
    read -rp "Context length [131072]: " LLM_CONTEXT
    LLM_CONTEXT="${LLM_CONTEXT:-131072}"
    read -rp "LLM API key (Enter to skip if none): " LLM_KEY
    DOCKER_LLM_ENVS+=(
      -e "BONSAI_LLM_URL=$BASE_URL"
      -e "BONSAI_LLM_MODEL_ID=$LLM_MODEL_ID"
      -e "BONSAI_LLM_NAME=$LLM_NAME"
      -e "BONSAI_LLM_CONTEXT=$LLM_CONTEXT"
    )
    [ -n "${LLM_KEY:-}" ] && DOCKER_LLM_ENVS+=(-e "BONSAI_LLM_API_KEY=$LLM_KEY")
  fi
fi

# --- 4b. Optional: container tuning -------------------------------------------
section "Container tuning (optional)"
echo "Optional: tune a few container settings (press Enter to keep the default)."
read -rp "Runner name shown in GitHub's runner list [bonsai-runner-$REPO_NAME]: " ADV_RUNNER_NAME
ADV_RUNNER_NAME="${ADV_RUNNER_NAME:-bonsai-runner-$REPO_NAME}"
ADV_ENVS=()
read -rp "BONSAI_POLL_INTERVAL - seconds the listener waits between queue checks [5]: " ADV_POLL_INTERVAL
[ -n "$ADV_POLL_INTERVAL" ] && ADV_ENVS+=(-e "BONSAI_POLL_INTERVAL=$ADV_POLL_INTERVAL")
read -rp "BONSAI_RUN_TIMEOUT - max seconds allowed for one agent run [1800]: " ADV_RUN_TIMEOUT
[ -n "$ADV_RUN_TIMEOUT" ] && ADV_ENVS+=(-e "BONSAI_RUN_TIMEOUT=$ADV_RUN_TIMEOUT")
read -rp "BONSAI_LLM_OUTPUT - max output tokens for the LLM [8192]: " ADV_LLM_OUTPUT
[ -n "$ADV_LLM_OUTPUT" ] && ADV_ENVS+=(-e "BONSAI_LLM_OUTPUT=$ADV_LLM_OUTPUT")

# --- 5. Build image ----------------------------------------------------------
section "Build the Docker image"
echo "Building Docker image $IMAGE ..."
docker build -t "$IMAGE" -f "$REPO_DIR/bonsai/Dockerfile" "$REPO_DIR/bonsai"

# --- 6. Start container ------------------------------------------------------
section "Start the container"
CONTAINER_NAME="bonsai-$REPO_NAME"
docker rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true

DOCKER_PEM_MOUNT=()
if [ "$AUTH_CHOICE" = "1" ]; then
  DOCKER_PEM_MOUNT+=(-v "$PEM_FILE:/opt/bonsai/app.pem:ro")
fi

if [ -n "$ADMIN_TOKEN" ]; then
  ADMIN_TOKEN_ENV=("-e" "BONSAI_ADMIN_TOKEN=$ADMIN_TOKEN")
else
  ADMIN_TOKEN_ENV=()
fi

echo "Starting container $CONTAINER_NAME ..."
docker run -d --name "$CONTAINER_NAME" \
  -e "BONSAI_REPO=$TARGET_REPO" \
  -e "BONSAI_RUNNER_NAME=$ADV_RUNNER_NAME" \
  ${ADMIN_TOKEN_ENV[@]+"${ADMIN_TOKEN_ENV[@]}"} \
  ${DOCKER_EXTRA_ENVS[@]+"${DOCKER_EXTRA_ENVS[@]}"} \
  ${DOCKER_PEM_MOUNT[@]+"${DOCKER_PEM_MOUNT[@]}"} \
  ${DOCKER_LLM_ENVS[@]+"${DOCKER_LLM_ENVS[@]}"} \
  ${ADV_ENVS[@]+"${ADV_ENVS[@]}"} \
  "$IMAGE"

# --- 6b. Make sure the self-hosted runner is registered -----------------------
RUNNER_READY=0
if [ -n "$ADMIN_TOKEN" ]; then
  echo "Waiting for the self-hosted runner to register..."
  for _ in $(seq 1 20); do
    if docker exec "$CONTAINER_NAME" test -f /opt/gh-runner/.runner >/dev/null 2>&1; then
      RUNNER_READY=1
      break
    fi
    sleep 2
  done
  if [ "$RUNNER_READY" -eq 1 ]; then
    echo "Self-hosted runner registered: $ADV_RUNNER_NAME"
  fi
fi

if [ "$RUNNER_READY" -ne 1 ]; then
  section "Manual self-hosted runner registration"
  if [ -n "$ADMIN_TOKEN" ]; then
    echo "The runner did not register automatically (check: docker logs $CONTAINER_NAME)."
  fi
  echo "I can register the runner for you, right inside the container."
  echo ""
  echo " 1. On GitHub, open $TARGET_REPO -> Settings -> Actions -> Runners"
  echo "    -> 'New self-hosted runner'."
  echo " 2. Choose your OS and architecture, then Generate."
  echo " 3. Copy the token from the command GitHub prints:"
  echo "      ./config.sh --url https://github.com/$TARGET_REPO --token <TOKEN>"
  echo " (No label field needed on that page: the 'self-hosted,bonsai' labels are"
  echo "  set automatically when the runner is registered in the container.)"
  echo ""
  read -rp "Paste the RUNNER token [Enter to skip for now]: " RUNNER_TOKEN
  echo ""
  if [ -n "$RUNNER_TOKEN" ]; then
    echo "Registering the runner inside $CONTAINER_NAME ..."
    if docker exec \
        -e "ACTIONS_RUNNER_INPUT_URL=https://github.com/$TARGET_REPO" \
        -e "ACTIONS_RUNNER_INPUT_NAME=$ADV_RUNNER_NAME" \
        -e "ACTIONS_RUNNER_INPUT_TOKEN=$RUNNER_TOKEN" \
        -e "ACTIONS_RUNNER_INPUT_LABELS=self-hosted,bonsai" \
        "$CONTAINER_NAME" /opt/gh-runner/config.sh --unattended --no-prompt; then
      echo "Runner configured. Starting it now ..."
      docker exec -d "$CONTAINER_NAME" /opt/gh-runner/run.sh
      echo ""
      echo "Open $TARGET_REPO -> Settings -> Actions -> Runners on GitHub."
      read -rp "Press Enter once the runner shows as 'Online': "
      echo "Runner is up and running - the workflow can now pick up jobs."
    else
      echo "ERROR: runner registration failed. Double-check the token and try again."
    fi
  else
    echo "Skipping runner registration for now."
    echo "To register it later, run:"
    echo "  docker exec -e ACTIONS_RUNNER_INPUT_URL=https://github.com/$TARGET_REPO \\"
    echo "    -e ACTIONS_RUNNER_INPUT_NAME=$ADV_RUNNER_NAME \\"
    echo "    -e ACTIONS_RUNNER_INPUT_TOKEN=<token> \\"
    echo "    -e ACTIONS_RUNNER_INPUT_LABELS=self-hosted,bonsai \\"
    echo "    $CONTAINER_NAME /opt/gh-runner/config.sh --unattended --no-prompt"
    echo "  docker exec -d $CONTAINER_NAME /opt/gh-runner/run.sh"
  fi
fi

# --- 7. Verify the agent runtime --------------------------------------------
section "Verify the agent"
if [ -n "${DOCKER_LLM_ENVS[*]:-}" ]; then
  echo "Running a test query to verify the LLM connection..."
  sleep 3
  if TEST_OUT="$(docker exec "$CONTAINER_NAME" opencode run "Reply with exactly the word: hello" 2>&1)"; then
    echo "✓ LLM connection verified. Agent replied:"
    echo "$TEST_OUT" | tail -3
  else
    echo "⚠ Test query failed. Check the LLM endpoint and container logs:"
    echo "    docker logs -f $CONTAINER_NAME"
  fi
else
  echo "Note: no local LLM configured; agent will use OpenCode's free models."
fi

echo ""
echo "===================================================="
echo " Done. Container '$CONTAINER_NAME' is running."
echo "===================================================="
echo "  Your control panel:  ./bonsai/scripts/manage.sh   (no args = full reference)"
echo "  Health check:        ./bonsai/scripts/manage.sh status"
echo "  Watch the agent:     ./bonsai/scripts/manage.sh logs -f"
echo "  Peek at the queue:   ./bonsai/scripts/manage.sh queue"
echo "  Read a transcript:   ./bonsai/scripts/manage.sh run show <event-id>"
echo "  Pause / resume the listener (runner stays up):"
echo "      ./bonsai/scripts/manage.sh listener stop"
echo "      ./bonsai/scripts/manage.sh listener start"
echo "  Stop / start the container (queue is kept on disk):"
echo "      ./bonsai/scripts/manage.sh stop"
echo "      ./bonsai/scripts/manage.sh start"
echo "  Change the LLM later: re-run ./bonsai/scripts/setup.sh"
echo "      (recreates the container - any still-pending queue events are lost)"
echo "  Teardown:"
echo "      ./bonsai/scripts/manage.sh destroy --force"
echo "      (also delete the runner: repo settings -> Actions -> Runners -> Delete)"

# --- 8. Optional: install into the target repo --------------------------------
section "Install the workflow into your repo"
echo "I can install the workflow into a local checkout of $TARGET_REPO now."
read -rp "Install it now? [Y/n]: " DO_INSTALL
if [[ "$DO_INSTALL" =~ ^[Nn]$ ]]; then
  echo "Skipped. You can do this later with:"
  echo "    $REPO_DIR/bonsai/scripts/install.sh /path/to/local-checkout $AGENT_LOGIN [allowed-senders]"
  echo ""
  echo "All set. Container '$CONTAINER_NAME' is running for $TARGET_REPO."
  exit 0
fi
read -rp "Path to the local checkout of $TARGET_REPO (absolute): " TARGET_DIR
echo ""
# Only the listed logins may wake the agent. Defaults to the repo owner so a
# public repo is not triggerable by strangers; the agent's own login is never
# part of the list (its events are always skipped by the workflow itself).
REPO_OWNER="${TARGET_REPO%%/*}"
echo "Sender filter: only the logins you list may wake the agent."
echo "(The agent's own login is never included - its events are always skipped.)"
read -rp "Allowed senders (comma-separated GitHub logins) [$REPO_OWNER]: " ALLOWED_SENDERS
ALLOWED_SENDERS="${ALLOWED_SENDERS:-$REPO_OWNER}"
"$REPO_DIR/bonsai/scripts/install.sh" "$TARGET_DIR" "$AGENT_LOGIN" "bonsai/install-v1" "$ALLOWED_SENDERS"

echo ""
echo "All set. Open the suggested PR, and Bonsai will start acting on GitHub events for $TARGET_REPO."
