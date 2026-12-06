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

## 3. How `setup.sh` configures OpenCode

### Auto-detection from your endpoint

You only need to paste the endpoint — for example the full
`http://host.docker.internal:8000/v1/chat/completions` URL. `setup.sh` will:

1. Normalise the URL to its base (strip `/chat/completions` and trailing
   slashes), so `.../v1/chat/completions` becomes `.../v1`.
2. **Ping `{base}/models`** (sending your API key if you provided one).
3. If the server lists exactly one model, it is selected automatically. If it
   lists several, you pick one from the printed list.
4. Capture the **model id** (e.g. `Qwen/Qwen3-Coder-30B-A3B-Instruct`) and,
   when the server reports it, the **context length** (`max_model_len` or
   similar fields); otherwise it falls back to `131072`.
5. If the model list can't be fetched, it falls back to asking for the model
   id and limits manually.
6. **Pressing Enter to skip the endpoint entirely** is supported: the agent
   then runs on OpenCode's built-in free models instead of your local LLM.

With the endpoint + model id in hand, the container's entrypoint generates
OpenCode's global config (`~/.config/opencode/opencode.json`) with a **custom
OpenAI-compatible provider** and explicitly enables tools:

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

`setup.sh` verifies the connection **automatically** right after the
container starts: it sends a test query through OpenCode
(`opencode run "Reply with exactly the word: hello"`) and reports success or
a pointer to the container logs.

You can also verify manually, before any GitHub events arrive:

```bash
# From the container, confirm the LLM is reachable:
docker exec -it <container> curl -s http://host.docker.internal:8000/v1/models

# Send a test query yourself:
docker exec -it <container> opencode run "Reply with exactly the word: hello"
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
