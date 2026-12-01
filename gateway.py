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
# Verified 2026-12-01. Removed: crouton-alpha-free, glm-5.3-flash-free,
# pulse-alpha-free (dropped from the catalog). Listed but unavailable upstream,
# so deliberately not included: deepseek-v4-flash-free, nemotron-3-ultra-free,
# tidepool-alpha-free, muse-spark-1.2/1.3-contributor-free.
FREE_MODELS = [
    "opencode/beam-free",
    "opencode/big-pickle",
    "opencode/deepseek-v4.1-flash-free",
    "opencode/flint-40b-free",
    "opencode/hy4-flash-free",
    "opencode/iceman-free",
    "opencode/mimo-v2.6-flash-free",
    "opencode/nemotron-3.5-lightning-free",
    "opencode/nemotron-3.5-super-vl-free",
    "opencode/seaglass-alpha-free",
]
DEFAULT_MODEL = os.environ.get("GATEWAY_MODEL") or "opencode/beam-free"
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


def run_model(model, prompt, timeout=TIMEOUT):
    """Generate one reply using the already-running OpenCode service.

    A fresh session is created per request and deleted afterwards, so the
    gateway stays stateless and concurrent requests cannot share context.
    """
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

    def do_POST(self):
        if self.path.rstrip("/") != "/v1/chat/completions":
            return self._send(404, {"error": {"message": "not found"}})
        key = self.server.api_key
        if key and self.headers.get("Authorization", "") != f"Bearer {key}":
            return self._send(401, {"error": {"message": "invalid api key"}})
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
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
