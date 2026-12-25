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

`setup.sh` is the interactive onboarding wizard. It walks you through:

1. the **target repository** (`owner/repo`)
2. **your PAT** (admin on the repo) — used to register the self-hosted runner
3. the **agent identity** (guided, step by step):
   - GitHub App: the **App ID** and path to the **PEM** private key — the
     agent login and **Installation ID** are fetched from the GitHub API
     automatically (manual entry is the fallback)
     - or — a bot/user **login** and **PAT**
4. the **LLM endpoint** (e.g. `http://host.docker.internal:8000/v1`). The script
   **pings `{endpoint}/models`** and auto-detects the model id and context
   length for you. Leave it empty to use OpenCode's built-in free models.
5. optionally the **API key** for the LLM, if it requires one
6. optionally a few **container tuning knobs** (runner name, queue poll
   interval, agent run timeout, LLM max output tokens)

It then drives `manage.sh` to **create the container** (building the image if
needed), **register the self-hosted runner** (automatically, or by pasting the
token GitHub shows you), **verifies the LLM connection with a test query**,
and offers to **install the workflow into a local checkout of your repo**
(via `install.sh`, asking you for its path and the allowed senders). If you
decline, you can install it later with `install.sh` directly.

Once it is up and running, `./bonsai/scripts/manage.sh` is your day-to-day
control panel for the container — see [Operating the container](#operating-the-container) —
and `./bonsai/monitor/start.sh` serves the same operations (plus the live
multi-role view) as a [web dashboard](#dashboard).

> **Design note:** `manage.sh` is the *atomic, non-interactive* layer — one
> operation per call, plain flags, no prompts. `setup.sh` is the
> *interactive* layer on top of it: it asks the questions, then calls the
> `manage.sh` operations. `install.sh` stays the plain, scriptable installer
> for the workflow files. You can skip the wizard and compose the pieces
> yourself.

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
3. **Act** — a tiny Python listener polls the queue and, for each event,
   writes a message into the flow's message database. A separate
   **orchestrator** daemon watches that database and wakes the agent role
   (implementer / tester / reviewer) in a per-subject checkout via OpenCode.
   The roles act on GitHub through the `gh` CLI and talk to each other and the
   human through the orchestrator. Every agent run is logged locally.

## What gets installed in your repository

Bonsai is designed to be installed into **any** repository by **copying**
its files (`install.sh` does this for you, then
commits and pushes a branch and tells you which PR to open):

- `.github/workflows/bonsai.yml` — the event-capture workflow. Its
  `agent_login` variable holds the GitHub login the agent acts as (e.g.
  `my-app[bot]`); `install.sh` fills it in for you. The workflow
  **skips events caused by the agent itself**, so it never reacts to its
  own comments while still reacting to yours.
- `AGENTS.md` + `bonsai/agents/` — the agent guidance: a minimal root
  entry point (`AGENTS.md`) that points at the shared rules
  (`common.md`) and the one short file per role, so each role can read its
  instructions from its own working tree.

Everything else — the runner, the queue, the listener, the orchestrator, the
agent runtime — lives inside one Docker container on your machine and is set
up by a single script.

> **Why copy instead of submodule?** GitHub Actions only reads workflows from
> the repository's root `.github/workflows/` directory, so a submodule cannot
> carry the workflow by itself. Copying the files keeps the consumer repo
> clean, version-pinned, and easy to review.

## Repository layout

```
bonsai/
├── README.md                  ← you are here
├── CHANGELOG.md              ← what was built in each release
├── AGENTS.md                 ← agent entry point (points at bonsai/agents/)
├── .github/
│   └── workflows/
│       └── bonsai.yml        ← workflow that captures GitHub events (agent_login inside)
└── bonsai/
    ├── Dockerfile            ← ubuntu image: runner + opencode + gh + python
    ├── entrypoint.sh         ← configures runner, generates opencode config,
    │                           starts runner + orchestrator + listener (watchdogs)
    ├── agents/               ← agent guidance (shared + one file per role)
    │   ├── common.md         ← shared message protocol, working rules
    │   ├── implementer.md    ← role: implement the issue, manual e2e checks
    │   ├── tester.md         ← role: minimal, reproducible, CI-runnable tests
    │   └── reviewer.md       ← role: line-referenced review, PR, human report
    ├── monitor/              ← localhost dashboard: live agent flows (roles,
    │                           subjects, awake agents) + manage.sh action
    │                           buttons (start.sh / stop.sh / monitor.py)
    └── scripts/
        ├── enqueue.py        ← writes an event into the SQLite queue
        ├── listener.py       ← polls the queue, writes inbound messages
        ├── orchestrator.py   ← daemon: multi-role agent flow per subject
        ├── send_message.py   ← agent tool: write a message to the flow DB
        ├── schema.py         ← all SQLite DDL (one place, no drift)
        ├── gitutil.py        ← git helpers (per-subject checkouts)
        ├── gh_token.py       ← mints GitHub App installation tokens
        ├── setup.sh          ← interactive onboarding wizard: asks the
        │                       questions, then delegates to manage.sh
        │                       (create, runner register) + install.sh
        ├── install.sh        ← scriptable: copies workflow + agent files
        │                       into a target repo, pushes a PR branch
        └── manage.sh         ← atomic, non-interactive container ops:
                                  create/destroy, runner register/deregister,
                                  db create/delete, queue, run, listener/runner/...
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

`./bonsai/scripts/manage.sh` is the day-to-day toolbox for the `bonsai-<repo>`
container. It condenses the most useful `docker` / `docker exec` commands into
short, memorable verbs. Running it with no arguments prints the full reference:

```bash
# Health check: container, runner, orchestrator, listener, agents and queue
./bonsai/scripts/manage.sh status

# Container lifecycle
./bonsai/scripts/manage.sh create -R owner/repo [flags]   # build image + create & start the container
./bonsai/scripts/manage.sh start
./bonsai/scripts/manage.sh stop
./bonsai/scripts/manage.sh restart
./bonsai/scripts/manage.sh destroy --force   # stop + deregister the runner + remove; the queue is lost

# Queue & database
./bonsai/scripts/manage.sh queue 20           # list the last 20 queue events
./bonsai/scripts/manage.sh db create          # create the queue database (no-op if it exists)
./bonsai/scripts/manage.sh db delete          # delete the queue database
./bonsai/scripts/manage.sh db set 42 pending  # requeue one event
./bonsai/scripts/manage.sh db clear           # delete every queue row

# Agent run transcripts
./bonsai/scripts/manage.sh run show 42        # print one run's transcript
./bonsai/scripts/manage.sh run tail 42        # follow one run live
./bonsai/scripts/manage.sh tail issue 12      # follow all runs of an issue
./bonsai/scripts/manage.sh tail pr 7          # ... or of a PR

# Orchestrator control (drives the agent flows; one per container)
./bonsai/scripts/manage.sh orchestrator status
./bonsai/scripts/manage.sh orchestrator stop  # pause; no new roles are woken
./bonsai/scripts/manage.sh orchestrator start # resume
./bonsai/scripts/manage.sh orchestrator restart

# Listener control
./bonsai/scripts/manage.sh listener status
./bonsai/scripts/manage.sh listener stop      # pause; the runner stays up
./bonsai/scripts/manage.sh listener start     # resume
./bonsai/scripts/manage.sh listener restart

# Kill the currently running agent (or all of them at once)
./bonsai/scripts/manage.sh agent stop        # requeue with: db set <id> pending

# Runner control
./bonsai/scripts/manage.sh runner status
./bonsai/scripts/manage.sh runner register -t <token>   # register on GitHub (config.sh) + start
./bonsai/scripts/manage.sh runner deregister [-t <token>]  # deregister on GitHub (config.sh remove)
./bonsai/scripts/manage.sh runner stop       # pause; events are no longer captured
./bonsai/scripts/manage.sh runner start      # resume
./bonsai/scripts/manage.sh runner restart
./bonsai/scripts/manage.sh runner logs -f    # the runner writes to the container logs

# Container logs
./bonsai/scripts/manage.sh logs 200 -f
```

When several bonsai containers run on one machine, target a specific one with
`-c <name>` or `-R <owner>/<repo>`.

Under the hood, both the **orchestrator** and the **listener** run under a
small watchdog inside the container: if either crashes, it is restarted after
5 seconds unless it was deliberately paused (`orchestrator stop` /
`listener stop`), which leaves a sentinel file in place so the pause survives
container restarts. The same sentinel mechanism is used for the runner
(`runner stop`), so a runner pause also survives container restarts. The
container itself is kept alive by `tail -f /dev/null`, so the orchestrator
and listener can be stopped and restarted independently of the runner.

Each watchdog starts its process with a per-startup token on the command
line (`--orchestrator-token <token>` / `--watchdog-token <token>`);
`manage.sh` matches that token, so each process is identified precisely and a
process that merely runs the same script (a manual command, a test, ...) is
never mistaken for the real one.

> Every `manage.sh` command is just a wrapper around plain `docker` calls, so
> you can always fall back to those (e.g. `docker logs -f bonsai-<repo-name>`).
>
> To fully remove the container, use `./bonsai/scripts/manage.sh destroy --force`.
> It deregisters the self-hosted runner on GitHub first (it uses `-t <token>` or
> the container's `BONSAI_ADMIN_TOKEN`); if no token is available it tells you
> to delete the runner manually: repo settings → Actions → runners → Delete.

## Dashboard

`./bonsai/monitor/start.sh` starts a small **localhost web dashboard**
(default http://127.0.0.1:8889/, `stop.sh` stops it) for people running one
or more Bonsai containers:

- **The multi-role team, visible.** Since v2 the agent is a team of roles
  (implementer / tester / reviewer) driven by the orchestrator, one flow per
  issue/PR subject, several subjects at once. The dashboard shows each
  container's **agent flows** — subject, workflow, state, pending messages
  per role — and the **agents awake right now**, each attributed to its role
  and subject.
- **Service status** — orchestrator, listener, runner and queue state, using
  the same detection as `manage.sh status`.
- **Action buttons** — the day-to-day `manage.sh` operations as buttons per
  container: start/stop/restart (container, orchestrator, listener, runner),
  stop agents, requeue/clear the queue, destroy. Every button runs the real
  `manage.sh` for that container; destructive ones ask for confirmation.

Details and configuration: [`bonsai/monitor/README.md`](bonsai/monitor/README.md).

## Configuration reference

All behaviour is controlled by environment variables on the container:

| Variable | Required | Meaning |
| --- | --- | --- |
| `BONSAI_REPO` | yes | `owner/repo` the runner is configured for |
| `BONSAI_RUNNER_NAME` | no | Runner name shown in GitHub's runner list |
| `BONSAI_ADMIN_TOKEN` | no* | Your PAT, used only to register the self-hosted runner (can be skipped — register later with `manage.sh runner register -t <token>`) |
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

\* Skippable: if you skip the PAT in `setup.sh`, the container still starts and you can register the self-hosted runner later with `manage.sh runner register -t <token>` (the wizard prints a guide).

> Note: the agent's **login** (used to skip its own events) is **not** a container env var. It is the `agent_login` variable inside the installed workflow file (`.github/workflows/bonsai.yml`), which the workflow reads on every run. `install.sh` fills it in for you.
>
> There is a second workflow variable, `allowed_senders`: a comma-separated list of GitHub logins that may trigger the agent at all. The self-skip (`agent_login`) is applied on top of this, so the agent never reacts to its own events even if its login is in the list. `install.sh` overwrites both values for every target repo (it does not inherit the self-hosted values), defaulting `allowed_senders` to the repo owner so a public repo cannot be woken by strangers. Add trusted collaborators to the list if you want them to trigger the agent.

## Releases

See [`CHANGELOG.md`](CHANGELOG.md) for what was built in each version.
