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
}
# Free model that handles tool calls. Override with GATEWAY_TOOL_MODEL to use a
# paid model (for example deepseek/deepseek-v4.1-flash) when the free roster has
# no tool-capable option you like.
TOOL_MODEL = os.environ.get("GATEWAY_TOOL_MODEL") or "nvidia/nemotron-3.5-super-vl:free"
# Set GATEWAY_TOOLS=off to ignore tool definitions and serve every request from
# the local free-model chain. Useful when a specific model is required and it
# has no tool-calling support.
TOOLS_ENABLED = os.environ.get("GATEWAY_TOOLS", "on").lower() not in (
    "0", "off", "false", "no")
OPENROUTER_KEY_FILE = Path(HOME) / ".config/opencode/.secrets/openrouter_api_key"


def openrouter_key():
    key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if key:
        return key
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


def openrouter_chat(payload, timeout=180):
    """POST a chat-completions payload to OpenRouter. None if unavailable."""
    key = openrouter_key()
    if not key:
        return None
    try:
        conn = http.client.HTTPSConnection("openrouter.ai", timeout=timeout)
        conn.request(
            "POST", "/api/v1/chat/completions", json.dumps(payload).encode(),
            {"Content-Type": "application/json",
             "Authorization": f"Bearer {key}",
             "HTTP-Referer": "http://localhost",
             "X-Title": "opencode-gateway"})
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
    except OSError as exc:
        sys.stderr.write(f"tool upstream unreachable: {exc}\n")
        return None
    if resp.status >= 400:
        sys.stderr.write(f"tool upstream {resp.status}: {raw[:400]!r}\n")
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def block_text(content):
    """Flatten a string or a list of content blocks into plain text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            b.get("text", "") for b in content
            if isinstance(b, dict) and "text" in b)
    return ""


def responses_messages(body):
    """Convert a Responses API body into OpenAI-style chat messages.

    Handles message items plus the function_call / function_call_output pairs
    Codex sends between turns, so tool loops survive.
    """
    messages = []
    instructions = body.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        messages.append({"role": "system", "content": instructions})

    payload = body.get("input")
    if isinstance(payload, str):
        messages.append({"role": "user", "content": payload})
        return messages

    for item in payload or []:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "function_call":
            call = {"id": item.get("call_id") or item.get("id"),
                    "type": "function",
                    "function": {"name": item.get("name"),
                                 "arguments": item.get("arguments") or "{}"}}
            if messages and messages[-1].get("tool_calls"):
                messages[-1]["tool_calls"].append(call)
            else:
                messages.append({"role": "assistant", "content": None,
                                 "tool_calls": [call]})
        elif kind == "function_call_output":
            messages.append({"role": "tool",
                             "tool_call_id": item.get("call_id"),
                             "content": str(item.get("output") or "")})
        elif kind in (None, "message") or "role" in item:
            role = item.get("role") or "user"
            if role == "developer":
                role = "system"
            messages.append({"role": role, "content": block_text(item.get("content"))})
    return messages


def responses_tools(tools):
    """Responses-format function tools -> chat-completions tools."""
    out = []
    for tool in tools or []:
        if tool.get("type") != "function" or not tool.get("name"):
            continue
        out.append({"type": "function", "function": {
            "name": tool["name"],
            "description": tool.get("description") or "",
            "parameters": tool.get("parameters") or {"type": "object", "properties": {}},
        }})
    return out


def anthropic_chat_messages(body):
    """Convert Anthropic messages (with tool blocks) into chat messages."""
    messages = []
    system = block_text(body.get("system")).strip()
    if system:
        messages.append({"role": "system", "content": system})

    for m in body.get("messages") or []:
        content = m.get("content")
        if isinstance(content, str):
            messages.append({"role": m.get("role", "user"), "content": content})
            continue

        texts, calls, results = [], [], []
        for b in content or []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text":
                texts.append(b.get("text", ""))
            elif b.get("type") == "tool_use":
                calls.append({"id": b.get("id"), "type": "function",
                              "function": {"name": b.get("name"),
                                           "arguments": json.dumps(b.get("input") or {})}})
            elif b.get("type") == "tool_result":
                results.append({"role": "tool", "tool_call_id": b.get("tool_use_id"),
                                "content": block_text(b.get("content"))})
        if results:
            messages.extend(results)
            if texts:
                messages.append({"role": "user", "content": "\n".join(texts)})
            continue
        message = {"role": m.get("role", "user"), "content": "\n".join(texts)}
        if calls:
            message["tool_calls"] = calls
        messages.append(message)
    return messages


def anthropic_tools(tools):
    """Anthropic tool definitions -> chat-completions tools."""
    out = []
    for tool in tools or []:
        if not tool.get("name"):
            continue
        out.append({"type": "function", "function": {
            "name": tool["name"],
            "description": tool.get("description") or "",
            "parameters": tool.get("input_schema") or {"type": "object", "properties": {}},
        }})
    return out


def anthropic_blocks(message, usage=None):
    """Chat message -> Anthropic content blocks plus usage."""
    blocks = []
    if message.get("content"):
        blocks.append({"type": "text", "text": message["content"]})
    for call in message.get("tool_calls") or []:
        fn = call.get("function") or {}
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except ValueError:
            args = {"raw": fn.get("arguments")}
        blocks.append({"type": "tool_use", "id": call.get("id") or "toolu_gateway",
                       "name": fn.get("name"), "input": args})
    if not blocks:
        blocks.append({"type": "text", "text": ""})
    tokens = usage or {}
    return blocks, {"input_tokens": int(tokens.get("prompt_tokens") or 0),
                    "output_tokens": int(tokens.get("completion_tokens") or 0)}


def stop_reason_for(blocks):
    return "tool_use" if any(b.get("type") == "tool_use" for b in blocks) else "end_turn"


def fit_prompt(messages, prompt):
    """Keep the prompt inside one argv string (MAX_ARG_STRLEN ~128 KiB).

    The warm OpenCode service is called with the prompt as a single `--data`
    argument, so anything larger than MAX_PROMPT would fail with E2BIG before
    reaching the model.
    """
    if len(prompt) <= MAX_PROMPT:
        return prompt
    return last_user(messages)[:MAX_PROMPT] or prompt[:MAX_PROMPT]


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
            requested if requested and ":" in requested else TOOL_MODEL)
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

    def _send_anthropic_stream(self, model, blocks, usage):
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

        for index, block in enumerate(blocks):
            if block.get("type") == "tool_use":
                event("content_block_start", {
                    "type": "content_block_start", "index": index,
                    "content_block": {"type": "tool_use", "id": block["id"],
                                      "name": block["name"], "input": {}}})
                event("content_block_delta", {
                    "type": "content_block_delta", "index": index,
                    "delta": {"type": "input_json_delta",
                              "partial_json": json.dumps(block.get("input") or {})}})
            else:
                event("content_block_start", {
                    "type": "content_block_start", "index": index,
                    "content_block": {"type": "text", "text": ""}})
                event("content_block_delta", {
                    "type": "content_block_delta", "index": index,
                    "delta": {"type": "text_delta", "text": block.get("text", "")}})
            event("content_block_stop", {"type": "content_block_stop", "index": index})

        event("message_delta", {"type": "message_delta",
                                "delta": {"stop_reason": stop_reason_for(blocks),
                                          "stop_sequence": None},
                                "usage": {"output_tokens": usage["output_tokens"]}})
        event("message_stop", {"type": "message_stop"})

    def _anthropic(self, body):
        """Serve POST /v1/messages in the Anthropic shape.

        Tool-carrying requests go to the tool-capable upstream when a key is
        configured, so Claude Code can actually run tools; everything else is
        answered by the local free-model chain.
        """
        model = body.get("model") or PUBLIC_MODEL
        blocks = None
        usage = None
        tools = anthropic_tools(body.get("tools")) if TOOLS_ENABLED else []
        if tools:
            choice = body.get("tool_choice")
            choice = choice.get("type") if isinstance(choice, dict) else "auto"
            chat = openrouter_chat({
                "model": TOOL_MODEL,
                "messages": anthropic_chat_messages(body),
                "tools": tools,
                "tool_choice": choice or "auto",
                "max_tokens": min(int(body.get("max_tokens") or 4096), 8192),
            })
            if chat:
                message = (chat.get("choices") or [{}])[0].get("message") or {}
                blocks, usage = anthropic_blocks(message, chat.get("usage"))
                sys.stderr.write(
                    f"{time.strftime('%H:%M:%S')} anthropic tools -> {TOOL_MODEL}\n")
        if blocks is None:
            messages = anthropic_messages(body)
            if body.get("tools") and not TOOLS_ENABLED:
                messages.insert(0, {
                    "role": "system",
                    "content": "No tools are available in this environment. "
                               "Do not claim to run commands or edit files; "
                               "answer in plain text."})
            prompt = fit_prompt(messages, build_prompt(messages).strip())
            if not prompt:
                return self._anthropic_error(400, "messages required")
            text = run_model(resolve_model(body.get("model")), prompt)
            sys.stderr.write(
                f"{time.strftime('%H:%M:%S')} anthropic {body.get('model')} -> "
                f"{resolve_model(body.get('model'))}\n")
            blocks = [{"type": "text", "text": text}]
            usage = {"input_tokens": estimate_tokens(prompt),
                     "output_tokens": estimate_tokens(text)}
        if body.get("stream"):
            return self._send_anthropic_stream(model, blocks, usage)
        self._send(200, {
            "id": "msg_gateway",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": blocks,
            "stop_reason": stop_reason_for(blocks),
            "stop_sequence": None,
            "usage": usage,
        })

    def _responses_payload(self, model, items, text, usage):
        tokens = usage or {}
        prompt_tokens = int(tokens.get("prompt_tokens") or 0)
        completion_tokens = int(tokens.get("completion_tokens") or 0)
        return {
            "id": "resp_gateway",
            "object": "response",
            "created_at": int(time.time()),
            "status": "completed",
            "model": model,
            "output": items,
            "output_text": text,
            "usage": {"input_tokens": prompt_tokens,
                      "output_tokens": completion_tokens,
                      "total_tokens": prompt_tokens + completion_tokens},
        }

    def _send_responses_stream(self, payload):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        sequence = [0]

        def emit(name, data):
            data["type"] = name
            data["sequence_number"] = sequence[0]
            sequence[0] += 1
            self.wfile.write(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())
            self.wfile.flush()

        created = dict(payload, status="in_progress", output=[])
        emit("response.created", {"response": created})
        emit("response.in_progress", {"response": created})

        for index, item in enumerate(payload["output"]):
            emit("response.output_item.added", {"output_index": index, "item": item})
            if item["type"] == "message":
                part = item["content"][0]
                emit("response.content_part.added", {
                    "item_id": item["id"], "output_index": index, "content_index": 0,
                    "part": {"type": "output_text", "text": "", "annotations": []}})
                emit("response.output_text.delta", {
                    "item_id": item["id"], "output_index": index, "content_index": 0,
                    "delta": part["text"]})
                emit("response.output_text.done", {
                    "item_id": item["id"], "output_index": index, "content_index": 0,
                    "text": part["text"]})
                emit("response.content_part.done", {
                    "item_id": item["id"], "output_index": index, "content_index": 0,
                    "part": part})
            else:
                emit("response.function_call_arguments.delta", {
                    "item_id": item["id"], "output_index": index,
                    "delta": item["arguments"]})
                emit("response.function_call_arguments.done", {
                    "item_id": item["id"], "output_index": index,
                    "arguments": item["arguments"]})
            emit("response.output_item.done", {"output_index": index, "item": item})

        emit("response.completed", {"response": payload})

    def _responses(self, body):
        """Serve POST /v1/responses (OpenAI Responses API), used by Codex."""
        model = body.get("model") or PUBLIC_MODEL
        messages = responses_messages(body)
        if not messages:
            return self._send(400, {"error": {"message": "input required"}})

        message = None
        usage = None
        tools = responses_tools(body.get("tools")) if TOOLS_ENABLED else []
        if tools:
            chat = openrouter_chat({
                "model": TOOL_MODEL,
                "messages": messages,
                "tools": tools,
                "tool_choice": body.get("tool_choice") or "auto",
                "max_tokens": min(int(body.get("max_tokens") or 4096), 8192),
            })
            if chat:
                message = (chat.get("choices") or [{}])[0].get("message") or {}
                usage = chat.get("usage")
                sys.stderr.write(
                    f"{time.strftime('%H:%M:%S')} responses tools -> {TOOL_MODEL}\n")

        if message is None:
            if body.get("tools") and not TOOLS_ENABLED:
                messages.insert(0, {
                    "role": "system",
                    "content": "No tools are available in this environment. "
                               "Do not claim to run commands or edit files; "
                               "answer in plain text."})
            prompt = fit_prompt(messages, build_prompt(messages).strip())
            if not prompt:
                return self._send(400, {"error": {"message": "input required"}})
            text = run_model(resolve_model(body.get("model")), prompt)
            sys.stderr.write(
                f"{time.strftime('%H:%M:%S')} responses {body.get('model')} -> "
                f"{resolve_model(body.get('model'))}\n")
            message = {"content": text}
            usage = {"prompt_tokens": estimate_tokens(prompt),
                     "completion_tokens": estimate_tokens(text)}

        text = message.get("content") or ""
        items = []
        if text:
            items.append({"type": "message", "id": "msg_gateway",
                          "role": "assistant", "status": "completed",
                          "content": [{"type": "output_text", "text": text,
                                       "annotations": []}]})
        for index, call in enumerate(message.get("tool_calls") or []):
            fn = call.get("function") or {}
            items.append({"type": "function_call", "id": f"fc_gateway_{index}",
                          "call_id": call.get("id") or f"call_gateway_{index}",
                          "name": fn.get("name"),
                          "arguments": fn.get("arguments") or "{}",
                          "status": "completed"})
        if not items:
            items.append({"type": "message", "id": "msg_gateway",
                          "role": "assistant", "status": "completed",
                          "content": [{"type": "output_text", "text": "",
                                       "annotations": []}]})

        payload = self._responses_payload(model, items, text, usage)
        if body.get("stream"):
            return self._send_responses_stream(payload)
        self._send(200, payload)

    def do_POST(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        if path not in ("/v1/chat/completions", "/v1/messages",
                        "/v1/messages/count_tokens", "/v1/responses"):
            return self._send(404, {"error": {"message": "not found"}})
        key = self.server.api_key
        if key and self._presented_key() != key:
            return self._send(401, {"error": {"message": "invalid api key"}})
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
            if path == "/v1/messages":
                return self._anthropic(body)
            if path == "/v1/responses":
                return self._responses(body)
            if path == "/v1/messages/count_tokens":
                prompt = build_prompt(anthropic_messages(body)).strip()
                return self._send(200, {"input_tokens": estimate_tokens(prompt)})
            requested = body.get("model")
            if body.get("tools") and TOOLS_ENABLED:
                if self._proxy_tools(body, requested):
                    return
                sys.stderr.write("tool passthrough failed; falling back to local model\n")
            messages = body.get("messages") or []
            prompt = fit_prompt(messages, build_prompt(messages).strip())
            if not prompt:
                return self._send(400, {"error": {"message": "messages required"}})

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
