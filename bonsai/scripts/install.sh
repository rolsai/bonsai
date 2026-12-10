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
BRANCH="${3:-bonsai/install-v2}"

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

# v2: the agent definitions live in the target repo so each role can read
# them from its own working tree:
#   AGENTS.md         -> repo root (points at bonsai/agents/ + the role file)
#   bonsai/agents/    -> shared guidance + one file per role
if [ -f "$SOURCE_DIR/AGENTS.md" ] && [ -d "$SOURCE_DIR/bonsai/agents" ]; then
  cp "$SOURCE_DIR/AGENTS.md" "$TARGET_DIR/AGENTS.md"
  mkdir -p "$TARGET_DIR/bonsai/agents"
  cp "$SOURCE_DIR"/bonsai/agents/*.md "$TARGET_DIR/bonsai/agents/"
  echo "Copied AGENTS.md + bonsai/agents/ into the target repo"
else
  echo "WARNING: AGENTS.md or bonsai/agents/ not found in $SOURCE_DIR; v2 role files will be missing in $TARGET_DIR"
fi

# Fill in the agent login and the allowlist in the installed workflow.
# Both are overwritten unconditionally (the sed matches the line regardless of
# the value the template currently carries), so the self-hosted values that
# live in the bonsai repo never leak into another repository.
#
# allowed_senders: the agent's own login is intentionally NOT part of this
# list - its events are skipped by the workflow's self-skip anyway.
#   - explicit 4th argument: used verbatim (empty = no sender filter, the
#     agent's own events are still skipped)
#   - no 4th argument: defaults to the repo owner, safe for public repos
REMOTE_URL="$(git -C "$TARGET_DIR" remote get-url origin 2>/dev/null || echo "")"
OWNER_REPO="$(echo "$REMOTE_URL" | sed -E 's#(https?://|git@)github\.com[:/]##; s#\.git$##')"
OWNER="${OWNER_REPO%%/*}"
if [ "$#" -ge 4 ]; then
  ALLOWED_SENDERS="$4"
else
  ALLOWED_SENDERS="$OWNER"
fi

TMP_FILE="$(mktemp)"
sed -E \
  -e "s#^([[:space:]]*agent_login:).*\$#\1 \"$AGENT_LOGIN\"#" \
  -e "s#^([[:space:]]*allowed_senders:).*\$#\1 \"$ALLOWED_SENDERS\"#" \
  "$TARGET_DIR/.github/workflows/bonsai.yml" > "$TMP_FILE"
mv "$TMP_FILE" "$TARGET_DIR/.github/workflows/bonsai.yml"

# Verify each replacement actually happened (the workflow may have been
# hand-edited, in which case the line could be missing or reformatted).
if grep -qF "agent_login: \"$AGENT_LOGIN\"" "$TARGET_DIR/.github/workflows/bonsai.yml"; then
  echo "Filled agent_login='$AGENT_LOGIN' into .github/workflows/bonsai.yml"
else
  echo "WARNING: could not verify agent_login='$AGENT_LOGIN' in the workflow." >&2
fi
if grep -qF "allowed_senders: \"$ALLOWED_SENDERS\"" "$TARGET_DIR/.github/workflows/bonsai.yml"; then
  echo "Filled allowed_senders='$ALLOWED_SENDERS' into .github/workflows/bonsai.yml"
else
  echo "WARNING: could not verify allowed_senders='$ALLOWED_SENDERS' in the workflow." >&2
fi

git -C "$TARGET_DIR" add .github/workflows/bonsai.yml
if [ -f "$TARGET_DIR/AGENTS.md" ]; then
  git -C "$TARGET_DIR" add AGENTS.md bonsai/agents
fi

git -C "$TARGET_DIR" commit -m "chore: add Bonsai agentic harness (v2)

- .github/workflows/bonsai.yml: captures GitHub events on a self-hosted runner
- agent_login variable: agent identity for self-event skipping (filled in at install time)
- AGENTS.md + bonsai/agents/: v2 multi-role agent definitions (implementer, tester, reviewer)"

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
