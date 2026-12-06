# Pointing OpenCode at a local LLM

Bonsai runs the agent ([OpenCode](https://opencode.ai)) **inside the Docker
container**. Your LLM usually runs on the host machine (e.g. vLLM on your GPU).
This page explains how the two connect and what the setup script writes.

## 1. Serve your model with tool calling

The agent drives GitHub through tools (`gh`, shell, file edits). A model that
cannot do tool calls will only be able to *talk*, not *act*. Pick a runtime
that supports tool calling and enable it:

### vLLM

```bash
vllm serve <model-or-hf-path> \
  --port 8000 \
  --enable-auto-tool-choice \
  --tool-call-parser <parser>   # e.g. hermes, qwen3_coder, llama4_json...
```

Use the parser that matches your model family (see the vLLM docs for the
supported list). If you serve a model whose name contains slashes (e.g.
`Qwen/Qwen3-Coder-30B-A3B-Instruct`), that exact string is the *model id*
OpenCode will use.

### Ollama

```bash
ollama serve              # on the host, default port 11434
```

Ollama exposes an OpenAI-compatible endpoint at `http://host:11434/v1`.

### LM Studio

Run the local server (default `http://127.0.0.1:1234/v1`) and enable the
OpenAI-compatible server in its settings.

## 2. Reach the host from inside Docker

From a container, your machine is `host.docker.internal` on Docker Desktop
(macOS **and** Windows). So:

| LLM on host | URL to use in Bonsai |
| --- | --- |
| vLLM on port 8000 | `http://host.docker.internal:8000/v1` |
| Ollama on 11434 | `http://host.docker.internal:11434/v1` |
| LM Studio on 1234 | `http://host.docker.internal:1234/v1` |

**Windows + WSL2 Docker Engine note:** `host.docker.internal` is **not**
resolved automatically. Add it to your WSL `/etc/hosts`:

```bash
# inside WSL
GW=$(ip route show default | awk '{print $3}')
echo "0.0.0.0 host.docker.internal $GW" | sudo tee -a /etc/hosts
```

## 3. What `setup.sh` writes for OpenCode

When you enter the endpoint + model id in `setup.sh`, the container's
entrypoint generates OpenCode's global config
(`~/.config/opencode/opencode.json`) with a **custom OpenAI-compatible
provider** and explicitly enables tools:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "model": "local/<your-model-id>",
  "providers": {
    "local": {
      "name": "Bonsai local LLM",
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": { "baseURL": "<your-endpoint-url>" },
      "models": {
        "<your-model-id>": {
          "name": "<display name>",
          "capabilities": { "tools": true, "input": ["text"], "output": ["text"] },
          "limit": { "context": 131072, "output": 8192 }
        }
      }
    }
  }
}
```

Details that matter:

- **`capabilities.tools: true`** — OpenCode's built-in vLLM *discovery*
  starts models with tools disabled; defining the model explicitly turns
  tools on, which the agent needs to call the `gh` CLI and edit files.
- **`limit.context` / `limit.output`** — set these to match the real model
  limits so OpenCode's auto-compaction doesn't over-pack the prompt.
- **API key** — if your endpoint requires auth, give it in setup and
  `setup.sh` passes `BONSAI_LLM_API_KEY`, which the generated config maps
  to the provider's credential env var. Most local vLLM/Ollama servers don't
  need a key; leave it empty.
- **Model id vs display name** — the *model id* must be exactly what the
  server reports (check `curl <url>/v1/models`). The display name is free
  text shown in logs/UI.

## 4. Verify connectivity

After `setup.sh` completes, before any GitHub events:

```bash
# From the container, confirm the LLM is reachable:
docker exec -it <container> curl -s http://host.docker.internal:8000/v1/models
```

And check that the generated config looks right:

```bash
docker exec -it <container> cat /root/.config/opencode/opencode.json
```

## 5. Changing the LLM later

Re-run the entrypoint's config generation (or just restart the container)
with the new `BONSAI_LLM_URL` / `BONSAI_LLM_MODEL_ID` environment values:

```bash
docker stop <container>
docker rm <container>
docker run -d --name <container> \
  -e BONSAI_REPO=... \
  -e BONSAI_LLM_URL=http://host.docker.internal:9000/v1 \
  -e BONSAI_LLM_MODEL_ID=new-model \
  ... <existing env vars> \
  bonsai:harness
```

The queue file persists in the container layer, so pending events survive a
restart (don't `docker rm` if you want to keep the queue; use `stop`/`start`).
