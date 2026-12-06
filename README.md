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
3. **Act** — a tiny Python listener polls the queue. For each event it clones
   (or refreshes) the repository, feeds a compact prompt to OpenCode, and lets
   the agent decide and act on GitHub. Every agent run is logged locally.

## What gets installed in your repository

Bonsai is designed to be installed into **any** repository by **copying two
small files** (`bonsai/scripts/install.sh` does this for you, then commits and
pushes a branch and tells you which PR to open):

- `.github/workflows/bonsai.yml` — the event-capture workflow
- `.github/bonsai/config.json` — agent identity: `agent_login` is the GitHub
  login the agent acts as (e.g. `my-app[bot]`). The workflow reads this file
  and **skips events caused by the agent itself**, so it never reacts to its
  own comments while still reacting to yours. (In later versions this file
  also carries agent policy.)

Everything else — the runner, the queue, the listener, the agent runtime — lives
inside one Docker container on your machine and is set up by a single script.

> **Why copy instead of submodule?** GitHub Actions only reads workflows from
> the repository's root `.github/workflows/` directory, so a submodule cannot
> carry the workflow by itself. Copying two files keeps the consumer repo clean,
> version-pinned, and easy to review. (Submodules remain usable in v2 for
> versioning the agent policies, with the workflow still copied in.)

## Repository layout

```
bonsai/
├── README.md                  ← you are here
├── .github/
│   ├── workflows/
│   │   └── bonsai.yml        ← workflow that captures GitHub events
│   └── bonsai/
│       └── config.json       ← agent identity (agent_login), read by the workflow
├── bonsai/
│   ├── Dockerfile            ← ubuntu image: runner + opencode + gh + python
│   ├── entrypoint.sh         ← configures runner, generates opencode config, starts listener
│   └── scripts/
│       ├── enqueue.py        ← writes an event into the SQLite queue
│       ├── listener.py       ← polls the queue, drives opencode
│       ├── gh_token.py       ← mints GitHub App installation tokens
│       ├── setup.sh          ← interactive local setup (build, run, install)
│       └── install.sh        ← copies workflow+config into a target repo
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
  The bot login is recorded in `.github/bonsai/config.json` of the target
  repo; the workflow skips events sent by that login, so the agent never
  reacts to its own comments while still reacting to yours.
- **User account with a PAT.** Simpler (no App registration), but the agent
  acts as a real user account. Create a free bot account, give it a PAT with
  `repo` scope, and add it as a collaborator (admin, so it can register the
  runner too if you prefer). The bot's login is recorded in
  `.github/bonsai/config.json` and its own events are skipped the same way.

## Quick start

From a checkout of this repository:

```bash
# 1. Set up your local environment (Docker, runner, agent auth, LLM endpoint)
./bonsai/scripts/setup.sh

# 2. Install the harness into a target repository
#    (setup.sh offers this at the end; you can also run it standalone)
./bonsai/scripts/install.sh /path/to/your-repo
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
**sends a test query to the agent to verify the LLM connection**, and
(optionally) installs the workflow into your target repo on a new branch —
you open the PR it suggests to enable Bonsai.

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
| `BONSAI_RUNNER_NAME` | no | Runner name shown in GitHub's runner list (default `bonsai-runner`) |
| `BONSAI_ADMIN_TOKEN` | yes | Your PAT, used only to register the self-hosted runner |
| `BONSAI_AUTH_MODE` | no | `app` (default) or `pat` |
| `BONSAI_APP_ID` | app mode | The GitHub App ID |
| `BONSAI_INSTALLATION_ID` | app mode | The installation ID on the target repo |
| `BONSAI_APP_PEM_FILE` | app mode | Path to the App PEM key (mounted at `/opt/bonsai/app.pem`) |
| `BONSAI_AGENT_TOKEN` | pat mode | The agent's PAT |
| `BONSAI_LLM_URL` | no | OpenAI-compatible endpoint, e.g. `http://host.docker.internal:8000/v1`. If empty, the agent uses OpenCode's built-in free models. |
| `BONSAI_LLM_MODEL_ID` | no | Model id as served by the LLM |

> The agent's **login** (used to skip its own events) is **not** a container
> env var — it lives in `.github/bonsai/config.json` in the target repo, which
> the workflow reads on every run.
| `BONSAI_LLM_NAME` | no | Display name for the model |
| `BONSAI_LLM_CONTEXT` | no | Context window size (default `131072`) |
| `BONSAI_LLM_OUTPUT` | no | Max output tokens (default `8192`) |
| `BONSAI_LLM_API_KEY` | no | API key if the LLM requires one |
| `BONSAI_POLL_INTERVAL` | no | Queue poll interval in seconds (default `5`) |
| `BONSAI_RUN_TIMEOUT` | no | Max seconds for one agent run (default `1800`) |

## Roadmap

- **v1** — this release: single agent, event-driven, local SQLite queue, one repo per container.
- **v2** — multiple agents with explicit roles (e.g. an organizer that opens issues, and resolvers that pick them up), agent-to-agent coordination over the local queue, and richer context/rules for each agent.

## Notes & limitations

- One container per target repository (the runner is configured per repo).
- The agent works on a fresh checkout per event; long-running local state is not preserved between events.
- The LLM must support tool calling for the agent to drive GitHub actions reliably.
- The self-hosted runner is registered with a user token, so treat the container and its tokens as sensitive.
