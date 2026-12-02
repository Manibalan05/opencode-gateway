#!/usr/bin/env python3
"""OpenAI-compatible gateway backed by a local OpenCode CLI.

Any app can call http://127.0.0.1:8765/v1 and get a working free model.

Normal latency is ~2-4s: requests go to the warm OpenCode background
service through its HTTP API instead of starting a private CLI server for
every message.
"""

import http.client
import json
import os
import shutil
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOME = os.path.expanduser("~")
OPENCODE_DIR = Path(HOME) / ".opencode" / "bin"
_OPENCODE_EXE = "opencode.exe" if os.name == "nt" else "opencode"
OPENCODE = shutil.which("opencode") or str(OPENCODE_DIR / _OPENCODE_EXE)
# Only models that the OpenCode catalog lists AND that actually serve a reply.
# Verified 2026-12-02. Order is fastest-first and is used as the fallback chain
# when the configured default has been retired. Unavailable entries observed:
# beam-free (removed), deepseek-v4-flash-free, nemotron-3-ultra-free,
# tidepool-alpha-free, muse-spark-1.2/1.3-contributor-free.
FREE_MODELS = [
    "opencode/deepseek-v4.1-flash-free",
    "opencode/hy4-flash-free",
    "opencode/big-pickle",
    "opencode/iceman-free",
    "opencode/nemotron-3.5-lightning-free",
    "opencode/flint-40b-free",
    "opencode/mimo-v2.6-flash-free",
    "opencode/seaglass-alpha-free",
    "opencode/nemotron-3.5-super-vl-free",
]
DEFAULT_MODEL = os.environ.get("GATEWAY_MODEL") or FREE_MODELS[0]
PUBLIC_MODEL = "default"
MODEL_MAP = {PUBLIC_MODEL: DEFAULT_MODEL}
for _model in FREE_MODELS:
    MODEL_MAP[_model] = _model
    MODEL_MAP[_model.split("/", 1)[1]] = _model
TIMEOUT = 120
MAX_PROMPT = 100_000

# --- Tool-calling passthrough ---------------------------------------------
# `opencode run` is an *agent*: it flattens the conversation to text, so the
# caller never receives tool_calls and its own tools never fire. Anything that
# sends a `tools` array is instead proxied raw to an OpenAI-compatible
# upstream, so tool calls flow back to the caller.
TOOL_MODEL_MAP = {
    "default": "nvidia/nemotron-3.5-super-vl:free",
    "nemotron": "nvidia/nemotron-3.5-super-vl:free",
    "cohere": "cohere/north-mini-code:free",
    "dots": "dots-studio/dots-3-note-preview:free",
    "lfm": "liquid/lfm-3-1.7b:free",
}
DEFAULT_TOOL_MODEL = "nvidia/nemotron-3.5-super-vl:free"
OPENROUTER_KEY_FILE = Path(HOME) / ".config/opencode/.secrets/openrouter_api_key"


def openrouter_key():
    try:
        return OPENROUTER_KEY_FILE.read_text().strip()
    except OSError:
        return ""


def resolve_model(requested):
    """Map a client model id to an upstream id.

    The gateway serves a single model. The `model` field exists only because
    OpenAI clients always send one, so a missing or unknown id falls back to
    the configured default rather than failing the request.
    """
    return MODEL_MAP.get(requested) or DEFAULT_MODEL


def estimate_tokens(text):
    """Rough token count, good enough for the usage fields."""
    return max(1, len(text) // 4)


def anthropic_messages(body):
    """Convert an Anthropic Messages body into OpenAI-style messages.

    Anthropic puts the system prompt at the top level and allows content
    blocks; this normalises both into the shape build_prompt expects.
    """
    messages = []
    system = body.get("system")
    if isinstance(system, str):
        system = system.strip()
    elif isinstance(system, list):
        system = "".join(
            b.get("text", "") for b in system
            if isinstance(b, dict) and b.get("type", "text") == "text"
        ).strip()
    else:
        system = ""
    if system:
        messages.append({"role": "system", "content": system})

    for m in body.get("messages") or []:
        content = m.get("content", "")
        if isinstance(content, list):
            content = "".join(
                b.get("text", "") for b in content
                if isinstance(b, dict) and b.get("type", "text") == "text"
            )
        messages.append({"role": m.get("role", "user"), "content": content})
    return messages


def build_prompt(messages):
    parts = []
    for m in messages:
        role = m.get("role", "user")
        content = m.get("content", "")
        if isinstance(content, list):
            content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
        if role == "system":
            parts.append(f"System: {content}")
        elif role == "assistant":
            parts.append(f"Assistant: {content}")
        else:
            parts.append(content if len(messages) == 1 else f"User: {content}")
    return "\n\n".join(parts)


def last_user(messages):
    for m in reversed(messages):
        if m.get("role") == "user":
            content = m.get("content", "")
            if isinstance(content, list):
                content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
            return content
    return ""


def _opencode_api(args, payload=None, timeout=TIMEOUT):
    """Call the warm OpenCode background service through `opencode api`."""
    env = os.environ.copy()
    env.setdefault("HOME", HOME)
    # Append rather than replace, and use the platform separator.
    if str(OPENCODE_DIR) not in env.get("PATH", ""):
        env["PATH"] = os.pathsep.join(p for p in (str(OPENCODE_DIR), env.get("PATH", "")) if p)
    cmd = [OPENCODE, "api", *args]
    if payload is not None:
        cmd += ["--data", json.dumps(payload)]
    proc = subprocess.run(
        cmd, capture_output=True, text=True, timeout=timeout, cwd=HOME, env=env,
    )
    out = (proc.stdout or "").strip()
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or out or "opencode api failed")[-2000:])
    if not out:
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        raise RuntimeError(f"unexpected opencode api output: {out[-500:]}")


def _generate(model, prompt, timeout):
    """One generation against a specific upstream model."""
    provider, model_id = model.split("/", 1)
    created = _opencode_api(
        ["post", "/api/session"],
        {"model": {"providerID": provider, "id": model_id}, "title": "gateway"},
        timeout,
    )
    session_id = ((created or {}).get("data") or {}).get("id")
    if not session_id:
        raise RuntimeError("opencode did not return a session id")
    try:
        result = _opencode_api(
            ["post", f"/api/session/{session_id}/generate"],
            {"prompt": prompt},
            timeout,
        )
        text = ((result or {}).get("data") or {}).get("text")
        if not text:
            raise RuntimeError("empty response from opencode")
        return text
    finally:
        try:
            _opencode_api(["delete", f"/api/session/{session_id}"], None, timeout=10)
        except Exception:  # noqa: BLE001 - cleanup must not mask the reply
            pass


_active_model = None


def run_model(model, prompt, timeout=TIMEOUT):
    """Generate a reply, falling back when a free model has been retired.

    A fresh session is created per request and deleted afterwards, so the
    gateway stays stateless and concurrent requests cannot share context.

    The upstream roster rotates without notice, so the configured model is
    tried first, then the model that worked last time, then the rest of the
    known free list. A winner is remembered for subsequent requests.
    """
    global _active_model
    candidates = []
    for candidate in (model, _active_model, *FREE_MODELS):
        if candidate and candidate not in candidates:
            candidates.append(candidate)

    last_error = None
    for index, candidate in enumerate(candidates[:3]):
        try:
            text = _generate(candidate, prompt, timeout)
        except subprocess.TimeoutExpired:
            raise
        except Exception as exc:  # noqa: BLE001 - try the next free model
            last_error = exc
            sys.stderr.write(
                f"model {candidate} failed, trying next: {str(exc)[:120]}\n")
            continue
        if index:
            sys.stderr.write(f"served by fallback model {candidate}\n")
        _active_model = candidate
        return text
    raise last_error or RuntimeError("no free model available")


class Handler(BaseHTTPRequestHandler):
    server_version = "OpenCodeGateway/1.0"

    def _proxy_tools(self, body, requested):
        """Forward a tool-calling request verbatim. Returns False if it could
        not even start (safe to fall back); True once anything is written."""
        key = openrouter_key()
        if not key:
            return False
        up = dict(body)
        up["model"] = TOOL_MODEL_MAP.get(requested) or (
            requested if requested and ":" in requested else DEFAULT_TOOL_MODEL)
        try:
            conn = http.client.HTTPSConnection("openrouter.ai", timeout=180)
            conn.request(
                "POST", "/api/v1/chat/completions", json.dumps(up).encode(),
                {"Content-Type": "application/json",
                 "Authorization": f"Bearer {key}",
                 "HTTP-Referer": "http://localhost",
                 "X-Title": "opencode-gateway"})
            resp = conn.getresponse()
        except OSError as exc:
            sys.stderr.write(f"tool upstream unreachable: {exc}\n")
            return False
        if resp.status >= 400:
            sys.stderr.write(f"tool upstream {resp.status}: {resp.read()[:400]!r}\n")
            conn.close()
            return False

        sys.stderr.write(f"{time.strftime('%H:%M:%S')} tools {requested} -> {up['model']}\n")
        if up.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                while True:
                    line = resp.readline()
                    if not line:
                        break
                    self.wfile.write(line)
                    self.wfile.flush()
            except OSError:
                pass
        else:
            data = resp.read()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        conn.close()
        return True

    def _send(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        if path in ("/v1/models", "/models"):
            # One stable public id. Upstream free models rotate, so their names
            # are internal and deliberately not advertised.
            self._send(200, {"object": "list", "data": [
                {"id": PUBLIC_MODEL, "object": "model", "owned_by": "opencode"}]})
        elif path == "/health":
            self._send(200, {"status": "ok", "model": PUBLIC_MODEL,
                             "free_models": len(FREE_MODELS)})
        elif path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
        else:
            self._send(404, {"error": {"message": "not found"}})

    def _presented_key(self):
        """Accept both OpenAI (`Authorization: Bearer`) and Anthropic (`x-api-key`)."""
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            return auth[len("Bearer "):]
        return self.headers.get("x-api-key", "")

    def _anthropic_error(self, code, message):
        self._send(code, {"type": "error",
                          "error": {"type": "invalid_request_error", "message": message}})

    def _send_anthropic_stream(self, model, text, usage):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        def event(name, data):
            self.wfile.write(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())
            self.wfile.flush()

        event("message_start", {"type": "message_start", "message": {
            "id": "msg_gateway", "type": "message", "role": "assistant",
            "model": model, "content": [], "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": usage["input_tokens"], "output_tokens": 0}}})
        event("content_block_start", {"type": "content_block_start", "index": 0,
                                      "content_block": {"type": "text", "text": ""}})
        event("content_block_delta", {"type": "content_block_delta", "index": 0,
                                      "delta": {"type": "text_delta", "text": text}})
        event("content_block_stop", {"type": "content_block_stop", "index": 0})
        event("message_delta", {"type": "message_delta",
                                "delta": {"stop_reason": "end_turn",
                                          "stop_sequence": None},
                                "usage": {"output_tokens": usage["output_tokens"]}})
        event("message_stop", {"type": "message_stop"})

    def _anthropic(self, body):
        """Serve POST /v1/messages in the Anthropic shape."""
        prompt = build_prompt(anthropic_messages(body)).strip()
        if not prompt:
            return self._anthropic_error(400, "messages required")
        text = run_model(resolve_model(body.get("model")), prompt)
        model = body.get("model") or PUBLIC_MODEL
        usage = {"input_tokens": estimate_tokens(prompt),
                 "output_tokens": estimate_tokens(text)}
        if body.get("stream"):
            return self._send_anthropic_stream(model, text, usage)
        self._send(200, {
            "id": "msg_gateway",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [{"type": "text", "text": text}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": usage,
        })

    def do_POST(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        if path not in ("/v1/chat/completions", "/v1/messages",
                        "/v1/messages/count_tokens"):
            return self._send(404, {"error": {"message": "not found"}})
        key = self.server.api_key
        if key and self._presented_key() != key:
            return self._send(401, {"error": {"message": "invalid api key"}})
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
            if path == "/v1/messages":
                return self._anthropic(body)
            if path == "/v1/messages/count_tokens":
                prompt = build_prompt(anthropic_messages(body)).strip()
                return self._send(200, {"input_tokens": estimate_tokens(prompt)})
            requested = body.get("model")
            if body.get("tools"):
                if self._proxy_tools(body, requested):
                    return
                sys.stderr.write("tool passthrough failed; falling back to local model\n")
            messages = body.get("messages") or []
            prompt = build_prompt(messages).strip()
            if not prompt:
                return self._send(400, {"error": {"message": "messages required"}})
            # Keep the CLI argv below Linux's argument limit.
            if len(prompt) > MAX_PROMPT:
                prompt = last_user(messages)[:MAX_PROMPT] or prompt[:MAX_PROMPT]

            model = resolve_model(requested)
            served = requested or PUBLIC_MODEL
            started = time.time()
            text = run_model(model, prompt)
            elapsed = time.time() - started
            sys.stderr.write(f"{time.strftime('%H:%M:%S')} {requested} -> {model} {elapsed:.1f}s\n")

            base = {"id": "chatcmpl-gateway", "model": served}
            if body.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                chunk = dict(base, object="chat.completion.chunk", choices=[{
                    "index": 0,
                    "delta": {"role": "assistant", "content": text},
                    "finish_reason": None}])
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                done = dict(base, object="chat.completion.chunk", choices=[{
                    "index": 0, "delta": {}, "finish_reason": "stop"}])
                self.wfile.write(f"data: {json.dumps(done)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")
                return
            self._send(200, {
                "id": "chatcmpl-gateway",
                "object": "chat.completion",
                "model": served,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                             "finish_reason": "stop"}],
            })
        except subprocess.TimeoutExpired:
            self._send(504, {"error": {"message": "opencode timed out"}})
        except Exception as exc:  # noqa: BLE001
            self._send(502, {"error": {"message": str(exc)}})

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))


def main():
    port = int(os.environ.get("GATEWAY_PORT", "8765"))
    host = os.environ.get("GATEWAY_HOST", "127.0.0.1")
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.api_key = os.environ.get("GATEWAY_API_KEY", "local-secret")
    print(f"gateway on {host}:{port} auth={'on' if srv.api_key else 'off'} "
          f"model={PUBLIC_MODEL}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
