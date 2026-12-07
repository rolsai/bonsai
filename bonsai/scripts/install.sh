#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# Install the Bonsai harness into a target repository.
#
# Copies the workflow into the target repo (filling in the agent login),
# commits on a new branch, pushes the branch, and prints a hint for
# opening the PR.
#
# Usage:
#   install.sh <path-to-repo> [agent-login] [branch-name] [allowed-senders]
#
# allowed-senders: comma-separated GitHub logins that may trigger the agent.
#   - given (possibly empty): used verbatim; empty = no sender filter
#   - omitted: defaults to the repo owner (safe for public repos)
# ---------------------------------------------------------------------------
set -euo pipefail

if [ $# -lt 1 ]; then
  echo "usage: install.sh <path-to-repo> [agent-login] [branch-name] [allowed-senders]"
  exit 1
fi

TARGET_DIR="$1"
AGENT_LOGIN="${2:-}"
BRANCH="${3:-bonsai/install-v1}"

# The bonsai repo root is two levels up from this script (bonsai/scripts/).
SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

if [ ! -d "$TARGET_DIR/.git" ]; then
  echo "ERROR: $TARGET_DIR is not a git repository." >&2
  exit 1
fi

if [ ! -f "$SOURCE_DIR/.github/workflows/bonsai.yml" ]; then
  echo "ERROR: cannot find $SOURCE_DIR/.github/workflows/bonsai.yml" >&2
  exit 1
fi

echo "Target repo: $TARGET_DIR"
echo "Source:      $SOURCE_DIR"

# Make sure we start from the current upstream state.
git -C "$TARGET_DIR" checkout main 2>/dev/null || true
git -C "$TARGET_DIR" pull --ff-only || echo "WARN: could not fast-forward; continuing."

if git -C "$TARGET_DIR" show-ref --verify --quiet "refs/heads/$BRANCH"; then
  echo "ERROR: branch $BRANCH already exists in the target repo." >&2
  exit 1
fi

git -C "$TARGET_DIR" checkout -b "$BRANCH"

mkdir -p "$TARGET_DIR/.github/workflows"
cp "$SOURCE_DIR/.github/workflows/bonsai.yml" "$TARGET_DIR/.github/workflows/bonsai.yml"

# Fill in the agent login in the installed workflow (empty in the template),
# so the workflow can skip the agent's own events.
if [ -n "$AGENT_LOGIN" ]; then
  TMP_FILE="$(mktemp)"
  sed "s/agent_login: \"\"/agent_login: \"$AGENT_LOGIN\"/" \
    "$TARGET_DIR/.github/workflows/bonsai.yml" > "$TMP_FILE"
  mv "$TMP_FILE" "$TARGET_DIR/.github/workflows/bonsai.yml"
  echo "Filled agent_login='$AGENT_LOGIN' into .github/workflows/bonsai.yml"
else
  echo "No agent login given; agent_login stays empty and every event is captured."
fi

# Fill in the allowlist (allowed_senders). The agent's own login is
# intentionally NOT part of the list - its events are skipped either way.
# - When an explicit 4th argument is given, use it verbatim (empty = no
#   sender filter at all, except the agent's own events).
# - When no 4th argument is given, default to the repo owner, so in a
#   public repo only the owner can wake the agent.
REMOTE_URL="$(git -C "$TARGET_DIR" remote get-url origin 2>/dev/null || echo "")"
OWNER_REPO="$(echo "$REMOTE_URL" | sed -E 's#(https?://|git@)github\.com[:/]##; s#\.git$##')"
OWNER="${OWNER_REPO%%/*}"
if [ "$#" -ge 4 ]; then
  ALLOWED_SENDERS="$4"
else
  ALLOWED_SENDERS="$OWNER"
fi
if [ -n "$ALLOWED_SENDERS" ]; then
  TMP_FILE="$(mktemp)"
  sed "s/allowed_senders: \"\"/allowed_senders: \"$ALLOWED_SENDERS\"/" \
    "$TARGET_DIR/.github/workflows/bonsai.yml" > "$TMP_FILE"
  mv "$TMP_FILE" "$TARGET_DIR/.github/workflows/bonsai.yml"
  echo "Filled allowed_senders='$ALLOWED_SENDERS' into .github/workflows/bonsai.yml"
else
  echo "No allowlist set; allowed_senders stays empty and every sender can trigger the agent."
fi

git -C "$TARGET_DIR" add .github/workflows/bonsai.yml
git -C "$TARGET_DIR" commit -m "chore: add Bonsai agentic harness (v1)

- .github/workflows/bonsai.yml: captures GitHub events on a self-hosted runner
- agent_login variable: agent identity for self-event skipping (filled in at install time)"

git -C "$TARGET_DIR" push -u origin "$BRANCH"

# Build a PR hint (REMOTE_URL/OWNER_REPO were derived above).
echo ""
echo "================================================"
echo " Installed on branch: $BRANCH"
echo " Open a PR to enable Bonsai, e.g.:"
echo ""
echo "   gh pr create -R $OWNER_REPO --head $BRANCH \\"
echo "     --title 'chore: add Bonsai agentic harness' \\"
echo "     --body 'Installs the Bonsai workflow + agent identity config.'"
echo "================================================"
