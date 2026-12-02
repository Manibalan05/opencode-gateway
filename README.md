# opencode-gateway

**An OpenAI-compatible API in front of OpenCode's free models.** One URL, one
key, any client — a Python script, LangChain, an OpenAI SDK, or anything that
speaks the OpenAI schema.

[![CI](https://github.com/Manibalan05/opencode-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/Manibalan05/opencode-gateway/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Docker](https://img.shields.io/badge/docker-compose-2496ED?logo=docker&logoColor=white)](docker-compose.yml)
[![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)

```
http://127.0.0.1:8765/v1   ·   Bearer local-secret
```

---

## Contents

- [Why this exists](#why-this-exists)
- [How it works](#how-it-works)
- [Quick start](#quick-start)
- [API reference](#api-reference)
- [Model field](#model-field)
- [Configuration](#configuration)
- [Project layout](#project-layout)
- [Troubleshooting](#troubleshooting)
- [Platform support](#platform-support)
- [License](#license)

## Why this exists

OpenCode ships free models but exposes them through its own CLI and session
API, not a stable OpenAI endpoint. Most tools — chat UIs, agent frameworks,
OpenAI SDK clients — expect `POST /v1/chat/completions` with a bearer key.

This gateway is that adapter. It is ~320 lines of Python standard library:

- No framework, no build step, no dependencies.
- Real OpenAI request/response shapes, including streaming.
- Honest HTTP errors — `401` for auth, `400` for a missing prompt, `502`/`504`
  when upstream fails. It never fakes a reply.
- Inference stays in OpenCode's cloud. **No GPU, no local model weights.**

## How it works

```
  your app / browser / SDK
          │  POST /v1/chat/completions   (Authorization: Bearer …)
          ▼
  gateway.py                     ← stdlib HTTP server
          │  1. check the API key
          │  2. resolve the model (field is optional)
          │  3. flatten messages into one prompt
          ▼
  opencode api                         ← OpenCode CLI, already running
          │  4. create a throwaway session
          │  5. POST /api/session/{id}/generate
          ▼
  OpenCode service  →  cloud  →  free model  →  text
          │  6. delete the session
          ▼
  OpenAI-shaped JSON back to your app
```

Two design choices worth knowing:

- **Warm service, not per-request startup.** It talks to the already-running
  OpenCode background service. The older `opencode run --standalone` path paid
  ~5.7 s of startup per request; this path answers in ~2–4 s.
- **Stateless.** Every request gets a fresh session and deletes it. Concurrent
  callers cannot leak context into each other. Conversation history is sent by
  the caller each time (as with any OpenAI client).

## Quick start

### Docker — Linux, macOS, Windows

Requirements: Docker Engine 24+ / Docker Desktop, ~700 MB disk, internet.
No OpenCode install, no account, no API key needed.

```bash
git clone https://github.com/Manibalan05/opencode-gateway.git
cd opencode-gateway
docker compose up -d
```

Then:

```bash
curl -s http://127.0.0.1:8765/health
```

```json
{"status": "ok", "model": "default", "free_models": 9}
```

```bash
docker compose logs -f      # follow logs
docker compose restart      # same URL afterwards
docker compose down         # stop, keep state
docker compose down -v      # stop, wipe container state
```

The container installs and runs **its own** OpenCode. It never touches an
OpenCode install on the host.

### Native, no Docker

Linux and macOS, with Python 3 and the OpenCode CLI:

```bash
curl -fsSL https://opencode.ai/v2/install | bash -s -- --no-modify-path
export PATH="$HOME/.opencode/bin:$PATH"
python3 test_gateway.py     # self-check
bash start_gateway.sh
```

Stop it with `kill "$(cat gateway.pid)"`. Port `8765` must be free — do not
run this while the container is up.

### Move it to another machine

```bash
docker save opencode-gateway:local | gzip -1 > gateway.tar.gz   # 171 MB
```

```bash
gunzip -c gateway.tar.gz | docker load
docker run -d --name opencode-gateway --init --restart unless-stopped \
  -p 127.0.0.1:8765:8765 -e GATEWAY_API_KEY=local-secret \
  -e GATEWAY_HOST=0.0.0.0 -e OPENROUTER_API_KEY="$OPENROUTER_API_KEY" \
  opencode-gateway:local
```

Full details, including arm64 notes: [SETUP.md](SETUP.md).

## API reference

All endpoints except `/health` require
`Authorization: Bearer <GATEWAY_API_KEY>` or, for Anthropic clients, `x-api-key`.

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/health` | Liveness + active model |
| `GET` | `/v1/models` | Model list (OpenAI shape) |
| `POST` | `/v1/chat/completions` | Chat completion (OpenAI) |
| `POST` | `/v1/responses` | Responses API (OpenAI, Codex) |
| `POST` | `/v1/messages` | Messages (Anthropic) |
| `POST` | `/v1/messages/count_tokens` | Token estimate (Anthropic) |

### Chat completion

```bash
curl -s http://127.0.0.1:8765/v1/chat/completions \
  -H "Authorization: Bearer local-secret" \
  -H "Content-Type: application/json" \
  -d '{
    "messages": [
      {"role": "system", "content": "Be terse."},
      {"role": "user", "content": "What is 19 + 23?"}
    ]
  }'
```

```json
{
  "id": "chatcmpl-gateway",
  "object": "chat.completion",
  "model": "default",
  "choices": [{
    "index": 0,
    "message": {"role": "assistant", "content": "42"},
    "finish_reason": "stop"
  }]
}
```

### OpenAI clients

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8765/v1", api_key="local-secret")
model_id = client.models.list().data[0].id      # the gateway's only model
print(client.chat.completions.create(
    model=model_id,
    messages=[{"role": "user", "content": "Say OK"}],
).choices[0].message.content)
```

### Anthropic clients

The gateway also speaks the Anthropic Messages shape, so the Anthropic SDK and
Claude Code can use it.

```python
import anthropic

client = anthropic.Anthropic(
    base_url="http://127.0.0.1:8765",
    api_key="local-secret",
)
print(client.messages.create(
    model="default",
    max_tokens=256,
    messages=[{"role": "user", "content": "Say OK"}],
).content[0].text)
```

```bash
curl -s http://127.0.0.1:8765/v1/messages \
  -H "x-api-key: local-secret" \
  -H "anthropic-version: 2023-06-01" \
  -H "Content-Type: application/json" \
  -d '{"model":"default","max_tokens":256,
       "messages":[{"role":"user","content":"Say OK"}]}'
```

Claude Code reads its endpoint from settings, and values already present in
`~/.claude/settings.json` win over exported shell variables. Point a settings
file at the gateway and pass it explicitly:

```json
{
  "apiKeyHelper": "echo local-secret",
  "env": {
    "ANTHROPIC_BASE_URL": "http://127.0.0.1:8765",
    "ANTHROPIC_MODEL": "default",
    "ANTHROPIC_DEFAULT_OPUS_MODEL": "default",
    "ANTHROPIC_DEFAULT_SONNET_MODEL": "default",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "default",
    "ANTHROPIC_SMALL_FAST_MODEL": "default"
  }
}
```

```bash
claude --settings ./gateway-settings.json -p "Explain this error: ECONNREFUSED"
```

> **Tool calling** is available when `OPENROUTER_API_KEY` is set (see
> [Configuration](#configuration)). The gateway translates Anthropic `tool_use`
> and OpenAI `function_call` items to a tool-capable upstream and back, so
> Claude Code and Codex can run commands and edit files. That upstream defaults
> to a free model and can be changed with `GATEWAY_TOOL_MODEL`; without a key,
> the `tools` array is ignored and the request is answered as plain text.

### Codex CLI

Codex requires the Responses API (`wire_api = "responses"`); older `chat` mode
is no longer accepted by recent releases.

```toml
# ~/.codex/config.toml
model = "default"
model_provider = "gateway"

[model_providers.gateway]
name = "Local Gateway"
base_url = "http://127.0.0.1:8765/v1"
wire_api = "responses"
env_key = "GATEWAY_API_KEY"
```

```bash
GATEWAY_API_KEY=local-secret codex exec "list the files in this directory"
```

### Client compatibility

| Client | Endpoint used | Status |
|---|---|---|
| OpenAI Python/JS SDK | `/v1/chat/completions` | ✅ |
| Any OpenAI-compatible app | `/v1/chat/completions` | ✅ |
| Anthropic SDK | `/v1/messages` | ✅ |
| Claude Code | `/v1/messages` | ✅ chat + tools |
| Codex CLI ≥ 0.146 | `/v1/responses` | ✅ chat + tools |
| LangChain / LlamaIndex | OpenAI or Anthropic base URL | ✅ |
| Gemini-native clients | `generateContent` | ❌ not an OpenAI/Anthropic shape |

### Streaming

Send `"stream": true` to get SSE chunks ending in `data: [DONE]`. The gateway
waits for the full upstream answer and then emits it as one content chunk plus
a `finish_reason: "stop"` chunk — the framing is correct, but it is **not**
token-by-token.

### Errors

| Status | Meaning |
|---|---|
| `401` | Missing or wrong bearer key |
| `400` | No messages, so there is no prompt to send |
| `502` | Upstream refused — usually the current free model was retired |
| `504` | OpenCode did not answer within the timeout |

### Tool calling

If a request includes a `tools` array, the gateway proxies it to OpenRouter
instead of the local CLI, so `tool_calls` reach the caller intact. This is
opt-in: it needs an OpenRouter key at
`~/.config/opencode/.secrets/openrouter_api_key` (mounted read-only into the
container). Without a key the request falls back to the local model, which
does not emit tool calls.

## Model field

The gateway serves **one** model and does not require you to know its name.

- `model` is optional. Omit it and the request uses the configured default.
- If a client sends any model id, it is resolved against the gateway's own
  default when unknown — so an OpenAI SDK configured with some other model
  string still works instead of erroring.
- `/v1/models` returns a single entry whose id is stable; read it if a client
  insists on a value.

Upstream free models are rotated by OpenCode without notice, so their names are
never published here or in API responses. When the upstream default changes,
point the gateway at a working one without touching code:

```bash
GATEWAY_MODEL='provider/model-id' docker compose up -d --force-recreate
```

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `GATEWAY_API_KEY` | `local-secret` | Bearer token; empty string disables auth |
| `GATEWAY_PORT` | `8765` | Host port |
| `GATEWAY_HOST` | `127.0.0.1` | Bind address; `0.0.0.0` for LAN/containers |
| `GATEWAY_MODEL` | built-in free model | Upstream model the gateway serves; set it when the default rotates |
| `OPENROUTER_API_KEY` | empty | Enables tool calling for Claude Code / Codex; free models only. Put it in `.env` so recreated containers keep it |
| `GATEWAY_TOOL_MODEL` | free tool-capable model | Upstream used when a request carries `tools`; set a paid model for better tool quality |
| `GATEWAY_TOOLS` | `on` | `off` ignores tool definitions and serves every request from the selected model (chat only) |
| `OPENCODE_PORT` | `49380` | Private OpenCode service port (container only) |

Behaviour changes take effect as follows:

```bash
GATEWAY_API_KEY='new' docker compose up -d --force-recreate   # env change
docker compose up -d --build                                  # code change
```

**Security note:** the default binds to loopback only. The default key is a
local demo value. If you expose this beyond `127.0.0.1`, change the key and put
a real reverse proxy in front of it.

## Project layout

```
gateway.py          gateway: routes, auth, model mapping, prompt building
start_gateway.sh           native (non-Docker) launcher with warm-up + PID file
Dockerfile                 Python 3.12 + OpenCode 2, non-root, healthcheck
docker-compose.yml          container, port, named volume, log caps
docker-entrypoint.sh       starts the private OpenCode service, then the gateway
test_gateway.py     stdlib self-check (CI: Linux + Windows, macOS on demand)
SETUP.md                   setup, migration, cross-platform notes
GATEWAY.md                 routes, errors, container internals, limits
```

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `permission denied` on `docker` | user not in `docker` group | `sudo usermod -aG docker $USER`, then log out/in |
| `port is already allocated` | something holds 8765 | stop it, or change the port mapping |
| `502` + upstream `503` | the current free model was retired | pick a working one and set `GATEWAY_MODEL` |
| `504` | upstream slow / timed out | retry; free tiers spike |
| Slow first reply only | OpenCode building state | expected, once per fresh volume |
| Health OK, chat fails | OpenCode service inside the container died | `docker compose restart` |

Do not confuse a `502` with a broken gateway: a wrong key is `401`, an empty
prompt is `400`. If you see those, the gateway is fine and the problem is
upstream.

## Platform support

| Platform | Docker (recommended) | Native |
|---|---|---|
| Linux `amd64` / `arm64` | ✅ tested | ✅ tested |
| macOS Intel / Apple Silicon | ✅ builds natively | ✅ expected |
| Windows 10/11 | ✅ Docker Desktop or WSL2 | ❌ use Docker |

- The container is Linux; on Windows and macOS it runs under Docker Desktop.
- On Apple Silicon, `docker compose build` builds an `arm64` image and the
  installer fetches the matching OpenCode binary. Loading a saved `amd64`
  image instead requires emulation.
- The Python self-check runs natively in CI on Ubuntu and Windows. The macOS
  job runs on demand (`workflow_dispatch`) because GitHub-hosted macOS runners
  are not reliably assigned to this account; it has passed when a runner was
  available.

## Documentation

- [SETUP.md](SETUP.md) — install, migrate, ports, OS quirks
- [GATEWAY.md](GATEWAY.md) — routes, errors, container internals

## License

[MIT](LICENSE)
