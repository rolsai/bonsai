# 🌳 bonsai

> Big trees take years. Good harnesses fit in one small repo.

**Bonsai** is a minimal orchestrator for agentic development.

It turns any existing GitHub repository into a place where an AI agent can work:
issues, comments, pull requests and merges are captured and handed to an
[OpenCode](https://opencode.ai) agent, which inspects what happened, decides what
should happen next, and acts directly on GitHub — posting comments, opening or
closing issues, creating pull requests, reviewing code, or simply staying
quiet when nothing needs to be done.

GitHub is the only interface. The human talks to the agent through issues and
comments; the agent talks back the same way.

## Quick start

From a checkout of this repository, just run:

```bash
./bonsai/scripts/setup.sh
```

`setup.sh` walks you through:

1. the **target repository** (`owner/repo`)
2. **your PAT** (admin on the repo) — used to register the self-hosted runner
3. the **agent identity** (guided, step by step):
   - GitHub App: the **App ID**, **Installation ID**, and path to the **PEM** private key
     - or — a bot/user **login** and **PAT**
4. the **LLM endpoint** (e.g. `http://host.docker.internal:8000/v1`). The script
   **pings `{endpoint}/models`** and auto-detects the model id and context
   length for you. Leave it empty to use OpenCode's built-in free models.
5. optionally the **API key** for the LLM, if it requires one
6. optionally a few **container tuning knobs** (runner name, queue poll
   interval, agent run timeout, LLM max output tokens)

It then builds the Docker image, starts the container, configures the runner,
**sends a test query to the agent to verify the LLM connection**, and offers to
**install the workflow into a local checkout of your repo** (asking you for its
path). If you decline, you can install it later with
`./bonsai/scripts/install.sh /path/to/your-repo`.

## How it works

```text
GitHub event                    local machine
┌──────────────────┐    ┌───────────────────────────────────────────────────┐
│ issue created    │    │  Docker container (ubuntu)                        │
│ comment added    │    │                                                  │
│ PR opened/merged │    │   self-hosted runner executes the workflow, which│
│ review posted    │───▶│   appends the event to a local SQLite queue.     │
└──────────────────┘    │                                                  │
                        │   listener polls the queue, clones the repo,     │
                        │   and runs:  opencode run "<prompt with event>"   │
                        │                                                  │
                        │   the agent then acts on GitHub via the gh CLI   │
                        └───────────────────────────────────────────────────┘
                              │
                              ▼
                     local LLM (e.g. vLLM)
```

1. **Capture** — a single GitHub Actions workflow (installed into your
   repository) watches issues, comments, pull requests and merges. When any of
   these events happens, the workflow runs on your **self-hosted runner** and
   does exactly one thing: append the event to a local queue.
2. **Queue** — the queue is a small SQLite database file on your machine. One
   row per event, with a status (`pending → processing → done / failed`) so
   events are never silently lost and can be inspected at any time. No server,
   no daemon, no external dependency.
3. **Act** — a tiny Python listener polls the queue and routes each event to
   the v2 orchestrator, which wakes the appropriate agent role
   (implementer / tester / reviewer) in a repo checkout via OpenCode. The
   roles then act on GitHub through the `gh` CLI, communicating with each
   other and the human through comments. Every agent run is logged locally.

## What gets installed in your repository

Bonsai is designed to be installed into **any** repository by **copying**
its files (`bonsai/scripts/install.sh` does this for you, then
commits and pushes a branch and tells you which PR to open):

- `.github/workflows/bonsai.yml` — the event-capture workflow. Its
  `agent_login` variable holds the GitHub login the agent acts as (e.g.
  `my-app[bot]`); `install.sh` fills it in for you. The workflow
  **skips events caused by the agent itself**, so it never reacts to its
  own comments while still reacting to yours.
- `AGENTS.md` + `bonsai/agents/` — the v2 agent guidance: a minimal root
  entry point that points at the shared rules (`common.md`) and the three
  role definitions (implementer, tester, reviewer).

Everything else — the runner, the queue, the listener, the agent runtime —
lives inside one Docker container on your machine and is set up by a single
script.

> **Why copy instead of submodule?** GitHub Actions only reads workflows from
> the repository's root `.github/workflows/` directory, so a submodule cannot
> carry the workflow by itself. Copying the file keeps the consumer repo clean,
> version-pinned, and easy to review.

## Repository layout

```
bonsai/
├── README.md                  ← you are here
├── AGENTS.md                 ← v2: minimal agent entry point (points at bonsai/agents/)
├── .github/
│   └── workflows/
│       └── bonsai.yml        ← workflow that captures GitHub events (agent_login inside)
└── bonsai/
    ├── Dockerfile            ← ubuntu image: runner + opencode + gh + python
    ├── entrypoint.sh         ← configures runner, generates opencode config, starts listener
    ├── agents/               ← v2: agent guidance (common + one file per role)
    │   ├── common.md         ← shared message protocol, loop limits, work rules
    │   ├── implementer.md    ← role: implement the issue, manual e2e checks
    │   ├── tester.md         ← role: minimal reproducible tests, CI-runnable
    │   └── reviewer.md       ← role: line-referenced review, PR, human report
    └── scripts/
        ├── enqueue.py        ← writes an event into the SQLite queue
        ├── listener.py       ← polls the queue, routes events to the orchestrator
        ├── orchestrator.py   ← v2: multi-role agent flow (message DB + wake-up loop)
        ├── gh_token.py       ← mints GitHub App installation tokens
        ├── setup.sh          ← interactive local setup (build, run, install)
        └── install.sh        ← copies workflow + v2 agent files into a target repo
```

## Prerequisites

- **Docker** — Docker Desktop on macOS or Windows is the recommended setup
  (`host.docker.internal` resolves to your machine out of the box, which the
  agent uses to reach a local LLM). If you use Docker Engine inside WSL2 on
  Windows, add `host.docker.internal` to `/etc/hosts` pointing at the WSL2
  default gateway.
- **A local LLM** — any OpenAI-compatible server with **tool calling** support,
  e.g. vLLM, Ollama or LM Studio. `setup.sh` auto-detects the model from your
  endpoint's `/models` and configures OpenCode for you; leave the endpoint
  empty to use OpenCode's built-in free models.
- **A GitHub App** (recommended) — see [Agent identity](#agent-identity).
- **A GitHub PAT for you** — used only to register the self-hosted runner with
  the repository. It needs admin access to the repo (owner access is enough).

## Agent identity

The agent needs a GitHub identity to act under. Two options:

- **GitHub App (recommended).** Create a GitHub App for your org in
  *Settings → Developer settings → GitHub Apps* (a few clicks). Give it
  repository access to the target repos with these permissions:
  `contents: read/write`, `issues: read/write`, `pull requests: read/write`,
  `actions: read`. Install it on the target repos. The agent then acts as
  `<app-name>[bot]` — no public user profile, clean separation from you, and
  fine-grained permissions. The harness generates installation tokens from your
  App's PEM key automatically, so the agent (and you) never handle JWTs.
  The bot login is filled into the `agent_login` variable of the installed
  workflow in the target repo; the workflow skips events sent by that login, so
  the agent never reacts to its own comments while still reacting to yours.
- **User account with a PAT.** Simpler (no App registration), but the agent
  acts as a real user account. Create a free bot account, give it a PAT with
  `repo` scope, and add it as a collaborator (admin, so it can register the
  runner too if you prefer). The bot's login is filled into the workflow's
  `agent_login` variable and its own events are skipped the same way.

## Operating the container

```bash
# Follow what the agent is doing
docker logs -f bonsai-<repo-name>

# Peek at the event queue
docker exec bonsai-<repo-name> python3 -c \
  'import sqlite3; [print(r) for r in sqlite3.connect("/opt/bonsai/db/bonsai.db").execute("SELECT id, event_name, action, repo_full_name, subject_number, status FROM events ORDER BY id DESC LIMIT 10")]'

# Stop / start without losing state (the queue lives on disk in the container)
docker stop bonsai-<repo-name>
docker start bonsai-<repo-name>

# Inspect an agent run's transcript
docker exec bonsai-<repo-name> cat /opt/bonsai/logs/event-42.log

# Teardown
docker stop bonsai-<repo-name> && docker rm bonsai-<repo-name>
# Also remove the runner in GitHub: repo settings → Actions → runners → Delete
```

## Configuration reference

All behaviour is controlled by environment variables on the container:

| Variable | Required | Meaning |
| --- | --- | --- |
| `BONSAI_REPO` | yes | `owner/repo` the runner is configured for |
| `BONSAI_RUNNER_NAME` | no | Runner name shown in GitHub's runner list |
| `BONSAI_ADMIN_TOKEN` | no* | Your PAT, used only to register the self-hosted runner (can be skipped — see the manual registration guide in `setup.sh`) |
| `BONSAI_AUTH_MODE` | no | `app` (default) or `pat` |
| `BONSAI_APP_ID` | app mode | The GitHub App ID |
| `BONSAI_INSTALLATION_ID` | app mode | The installation ID on the target repo |
| `BONSAI_APP_PEM_FILE` | app mode | Path to the App PEM key (mounted at `/opt/bonsai/app.pem`) |
| `BONSAI_AGENT_TOKEN` | pat mode | The agent's PAT |
| `BONSAI_LLM_URL` | no | OpenAI-compatible endpoint, e.g. `http://host.docker.internal:8000/v1`. If empty, the agent uses OpenCode's built-in free models. |
| `BONSAI_LLM_MODEL_ID` | no | Model id as served by the LLM |
| `BONSAI_LLM_NAME` | no | Display name for the model |
| `BONSAI_LLM_CONTEXT` | no | Context window size (default `131072`) |
| `BONSAI_LLM_OUTPUT` | no | Max output tokens (default `8192`) |
| `BONSAI_LLM_API_KEY` | no | API key if the LLM requires one |
| `BONSAI_POLL_INTERVAL` | no | Queue poll interval in seconds (default `5`) |
| `BONSAI_RUN_TIMEOUT` | no | Max seconds for one agent run (default `1800`) |

\* Skippable: if you skip the PAT in `setup.sh`, the container still starts and you can register the self-hosted runner manually (the setup script prints a guide).

> Note: the agent's **login** (used to skip its own events) is **not** a container env var. It is the `agent_login` variable inside the installed workflow file (`.github/workflows/bonsai.yml`), which the workflow reads on every run. `install.sh` fills it in for you.
>
> There is a second workflow variable, `allowed_senders`: a comma-separated list of GitHub logins that may trigger the agent at all. The self-skip (`agent_login`) is applied on top of this, so the agent never reacts to its own events even if its login is in the list. `install.sh` overwrites both values for every target repo (it does not inherit the self-hosted values), defaulting `allowed_senders` to the repo owner so a public repo cannot be woken by strangers. Add trusted collaborators to the list if you want them to trigger the agent.

## Roadmap

**v1** was a single, event-driven agent working out of a local
SQLite queue, with one container per repository.

**v2** (this release) replaces the free-form agent with a
**multi-role agent flow** managed by a Python orchestrator:

- `issues` and `issue_comment` events drive the **dev workflow**:
  `human → implementer → tester → reviewer`.
- Pull-request events drive the **review workflow**: `human → reviewer`
  (the reviewer comments its verdict back to the human on the PR).

The flow lives in the same SQLite database (tables `agent_issues`,
`agent_messages`, `agent_sessions`):

1. Creating an issue enqueues a `human → implementer` message; a human
   comment on the subject resumes the flow.
2. The orchestrator loops, waking the actor with the outstanding message of
   highest priority (`human > implementer > tester > reviewer`). One wake-up
   consumes **all** of that actor's outstanding messages.
3. Waking a role = one `opencode run` of that role in a repo checkout,
   resuming the role's session (keyed by subject + role). The prompt only
   carries the role and the event facts — all working and communication rules
   come from the repo's markdown files (`AGENTS.md` → `bonsai/agents/`).
4. Roles communicate by commenting on the subject: a comment tagged
   `[bonsai to:<role>]` becomes a message for that role; an untagged
   comment is a message **for the human** — the orchestrator posts it and
   pauses until the human replies.
5. Role-to-role discussion is bounded to **three exchanges** per cycle;
   beyond that the orchestrator posts an intervention request to the human.
6. The implementer verifies its change manually end-to-end; the tester adds
   concise, reproducible, CI-runnable tests written strictly from the
   interface; the reviewer reviews both with exact line references, opens
   the PR on approval, and reports back to the human.

The listener marks every processed event done/failed exactly as in v1; only
what happens after pickup changed: instead of one free-form agent prompt,
each routed event runs through `orchestrator.handle_event`.
