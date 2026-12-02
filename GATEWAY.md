# Gateway reference

Deeper detail than the README: exact routes, error semantics, container
internals and limits.

## Routes

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `GET` | `/health` | no | Liveness + model count |
| `GET` | `/v1/models` | yes | Model list (one entry) |
| `POST` | `/v1/chat/completions` | yes | Chat completion (OpenAI) |
| `POST` | `/v1/responses` | yes | Responses API (OpenAI, Codex) |
| `POST` | `/v1/messages` | yes | Messages (Anthropic) |
| `POST` | `/v1/messages/count_tokens` | yes | Token estimate (Anthropic) |
| `GET` | `/favicon.ico` | no | Empty `204` |

Everything else returns `404`.

Both auth styles are accepted: `Authorization: Bearer <key>` for OpenAI clients
and `x-api-key: <key>` for Anthropic clients.

The Anthropic and Responses routes are translation layers over the same
backend. `system`/`instructions` and content blocks are flattened into one
prompt, then the reply is re-shaped into the client's format, including SSE
event sequences for streaming.

**Tool calling.** When a request carries `tools` and `OPENROUTER_API_KEY` is
set, the gateway converts the tool schemas to chat-completions format, calls the
tool-capable upstream named by `GATEWAY_TOOL_MODEL` (a free model by default),
and converts `tool_calls` back into Anthropic `tool_use` blocks or Responses
`function_call` items. Subsequent turns carrying `tool_result` /
`function_call_output` are converted back to `tool` messages, so multi-step
agent loops work. Without a key, tools are ignored and the request is answered
as plain text. `GATEWAY_TOOLS=off` ignores tools even when a key is present,
which is how a model without tool support is served for every request.

## Request handling

1. **Auth.** `Authorization` must equal `Bearer <GATEWAY_API_KEY>`, or
   `x-api-key` must equal the key. An empty configured key disables the check.
   Failures return `401` before the body is read.
2. **Model.** The `model` field is optional. A missing or unknown id resolves to
   the configured default, so a client configured with any model string still
   works.
3. **Prompt.** `messages` is flattened into a single prompt: system turns become
   `System: …`, assistant turns `Assistant: …`, and a lone user turn is passed
   as-is. An empty result returns `400`.
4. **Truncation.** Prompts over 100 000 characters are cut down to the last user
   message, keeping the child process below command-line size limits.
5. **Generation.** A fresh OpenCode session is created, `/generate` is called,
   and the session is deleted in a `finally` block so failures cannot leak
   sessions.
6. **Response.** OpenAI `chat.completion` shape, with `model` echoing whatever
   the caller sent (or the placeholder id when it sent nothing).

## Streaming

`"stream": true` returns `text/event-stream` with:

- one `chat.completion.chunk` carrying the full text,
- one chunk with `finish_reason: "stop"`,
- `data: [DONE]`.

The framing is valid, but it is not token-by-token output: the upstream call is
synchronous, so the whole answer is emitted at once.

## Errors

| Status | Cause |
|---|---|
| `401` | Missing or wrong bearer key |
| `400` | No messages, so no prompt |
| `404` | Unknown path |
| `502` | OpenCode returned an error, or `opencode api` failed |
| `504` | The OpenCode call exceeded the 120 s timeout |

The gateway never substitutes a different model or a canned reply to turn an
error into a success.

## Container internals

- Base image is `python:3.12-slim-bookworm`; the OpenCode 2 binary is installed
  at build time into the image.
- The container runs as a non-root user and starts its own OpenCode service on
  container port `49380`, so it can coexist with any OpenCode install on the
  host, and never reads or writes that install.
- The entrypoint waits for `opencode api get /api/info` to answer before
  starting the gateway, so the first request does not race the service.
- State lives in the named volume mounted at
  `/home/app/.local/share/opencode`. Deleting the volume resets the container's
  OpenCode state; the next start recreates it, which makes the first reply
  slower.
- Endpoint is `0.0.0.0:8765` inside the container; the compose file publishes it
  to `127.0.0.1` on the host.
- `docker compose down` keeps the volume; `down -v` removes it.

## Tool calling

A request containing a `tools` array is proxied to an OpenAI-compatible
upstream instead of the local CLI, because the CLI flattens conversations to
text and would drop `tool_calls`.

This path is optional and needs an OpenRouter key readable at
`~/.config/opencode/.secrets/openrouter_api_key`. Without it, the gateway logs
the failure and falls back to the local model, which does not emit tool calls.

## Choosing the upstream model

`GATEWAY_MODEL` selects the upstream model:

```bash
GATEWAY_MODEL='provider/model-id' docker compose up -d --force-recreate
```

It is read at process start, so a restart is required. The value is never
published by the API; `/v1/models` always reports the same placeholder id.

## Resource profile

- Idle: one Python process, small footprint.
- Per request: one `opencode api` child process, plus the shared background
  service.
- No model weights and no GPU: inference happens in the provider's cloud.

## Security notes

- Default bind is `127.0.0.1` only.
- The default key is a demo value; change it before exposing the port.
- The API key is compared as a plain string and sent in clear text over HTTP.
  Put a TLS-terminating reverse proxy in front of it if it leaves loopback.
- Tool passthrough forwards the caller's request unchanged to the upstream, so
  the upstream sees whatever the caller sent.

## Files

- `gateway.py` — the server
- `test_gateway.py` — offline self-check
- `start_gateway.sh` — native launcher (warm-up, PID file)
- `Dockerfile`, `docker-compose.yml`, `docker-entrypoint.sh` — container path
