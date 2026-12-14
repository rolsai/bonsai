#!/usr/bin/env python3
"""Bonsai git helpers.

Kept in a separate module (rather than in the listener or the orchestrator)
so any component that needs to touch a repository checkout - the orchestrator
today, possibly others later - can import it without dragging in the rest of
that component.

The working tree is **per subject**: every issue and PR gets its own folder,
``<work-root>/<owner>/<repo>/<type>-<number>`` (e.g.
``/opt/bonsai/work/rolsai/bonsai/issue-7``). All roles of a subject work in
that *same* folder, so a hand-off (implementer -> tester -> reviewer) never
needs to re-clone - each role just sees what the previous role pushed.
"""

import os
import subprocess

WORK_ROOT = os.environ.get("BONSAI_WORK", "/opt/bonsai/work")


def log(message: str) -> None:
    print(message, flush=True)


def git(args, cwd=None, check=True) -> subprocess.CompletedProcess:
    """Run a git command with captured output; keeps each call to one line."""
    return subprocess.run(
        ["git", *args], cwd=cwd, check=check, capture_output=True, text=True,
    )


def _repo_url(token: str, owner: str, name: str) -> str:
    # Embed the (fresh) token in the clone URL. We also rewrite the remote
    # with it on every refresh so a stale credential (e.g. a user PAT left in
    # the URL of an earlier clone) can never be picked up by the agent.
    return f"https://x-access-token:{token}@github.com/{owner}/{name}.git"


def ensure_checkout(token, repo_full_name, subject_type, subject_number,
                    work_branch="", pr_number=None) -> str:
    """Clone/refresh the repository for one subject; return its local path.

    - PR subjects: fetch and check out the PR head (``pr-<N>``) so the
      reviewer works on the exact diff.
    - issue subjects: check out the flow's work branch if one exists, else
      start from a clean default-branch state.
    """
    owner, name = repo_full_name.split("/", 1)
    path = os.path.join(WORK_ROOT, owner, name, f"{subject_type}-{subject_number}")
    url = _repo_url(token, owner, name)

    if not os.path.isdir(os.path.join(path, ".git")):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        git(["clone", "--quiet", url, path])
        log(f"cloned {repo_full_name} for {subject_type} #{subject_number} -> {path}")
    else:
        git(["-C", path, "remote", "set-url", "origin", url])
        git(["-C", path, "fetch", "--all", "--prune"])

    if pr_number is not None:
        r1 = git(["-C", path, "fetch", "origin",
                  f"+refs/pull/{pr_number}/head:pr-{pr_number}"], check=False)
        r2 = git(["-C", path, "checkout", f"pr-{pr_number}"], check=False)
        if r2.returncode == 0:
            log(f"checked out PR #{pr_number} head in {path}")
            return path
        log(f"WARNING: could not check out PR #{pr_number} head: {r2.stderr.strip()}")

    if work_branch:
        r = git(["-C", path, "checkout", work_branch], check=False)
        if r.returncode == 0:
            log(f"checked out work branch {work_branch} in {path}")
            return path
        log(f"WARNING: could not check out {work_branch}: {r.stderr.strip()}")

    # Start from a clean default-branch state.
    default_ref = git(["-C", path, "symbolic-ref", "refs/remotes/origin/HEAD"],
                      check=False).stdout.strip()
    if default_ref:
        short = default_ref.rsplit("origin/", 1)[-1]
        git(["-C", path, "reset", "--hard", short])
        git(["-C", path, "clean", "-fd"])
    return path


def detect_work_branch(workdir: str) -> str:
    """Return the current branch if it is a bonsai work branch, else ''."""
    r = git(["-C", workdir, "branch", "--show-current"], check=False)
    branch = r.stdout.strip()
    return branch if branch.startswith("bonsai/") else ""
