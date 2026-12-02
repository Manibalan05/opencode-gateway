#!/usr/bin/env python3
"""Minimal self-check for gateway.py."""
import json
import os

from gateway import (
    DEFAULT_MODEL,
    FREE_MODELS,
    MAX_PROMPT,
    MODEL_MAP,
    OPENCODE,
    PUBLIC_MODEL,
    anthropic_blocks,
    anthropic_chat_messages,
    anthropic_messages,
    anthropic_tools,
    build_prompt,
    fit_prompt,
    resolve_model,
    responses_messages,
    responses_tools,
    run_model,
    stop_reason_for,
)

assert OPENCODE.endswith("opencode" + (".exe" if os.name == "nt" else ""))
assert PUBLIC_MODEL == "default"
assert resolve_model(None) == DEFAULT_MODEL
assert resolve_model("anything-a-client-invents") == DEFAULT_MODEL
assert resolve_model(PUBLIC_MODEL) == DEFAULT_MODEL
assert all(MODEL_MAP[m] == m for m in FREE_MODELS)
assert anthropic_messages({
    "system": "be brief",
    "messages": [{"role": "user", "content": "hi"}],
}) == [{"role": "system", "content": "be brief"},
      {"role": "user", "content": "hi"}]
assert anthropic_messages({
    "system": [{"type": "text", "text": "be brief"}],
    "messages": [{"role": "user",
                  "content": [{"type": "text", "text": "hi"}]}],
}) == [{"role": "system", "content": "be brief"},
      {"role": "user", "content": "hi"}]
assert responses_messages({
    "instructions": "be brief",
    "input": [{"type": "message", "role": "user",
               "content": [{"type": "input_text", "text": "hi"}]}],
}) == [{"role": "system", "content": "be brief"},
      {"role": "user", "content": "hi"}]
assert responses_messages({"input": "hi"}) == [{"role": "user", "content": "hi"}]
assert responses_messages({"input": [
    {"type": "function_call", "name": "shell",
     "arguments": '{"cmd": "ls"}', "call_id": "c1"},
    {"type": "function_call_output", "call_id": "c1", "output": "ok"},
]}) == [
    {"role": "assistant", "content": None, "tool_calls": [
        {"id": "c1", "type": "function",
         "function": {"name": "shell", "arguments": '{"cmd": "ls"}'}}]},
    {"role": "tool", "tool_call_id": "c1", "content": "ok"},
]
assert responses_tools([
    {"type": "function", "name": "f", "parameters": {"type": "object"}},
    {"type": "namespace", "name": "ignored"},
]) == [{"type": "function", "function": {
    "name": "f", "description": "", "parameters": {"type": "object"}}}]
assert anthropic_tools([{"name": "f", "input_schema": {"type": "object"}}]) == [
    {"type": "function", "function": {
        "name": "f", "description": "", "parameters": {"type": "object"}}}]
assert anthropic_chat_messages({"messages": [
    {"role": "assistant", "content": [
        {"type": "tool_use", "id": "t1", "name": "shell", "input": {"cmd": "ls"}}]},
    {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]},
]}) == [
    {"role": "assistant", "content": "", "tool_calls": [
        {"id": "t1", "type": "function",
         "function": {"name": "shell", "arguments": json.dumps({"cmd": "ls"})}}]},
    {"role": "tool", "tool_call_id": "t1", "content": "ok"},
]
blocks, usage = anthropic_blocks(
    {"content": None, "tool_calls": [
        {"id": "t1", "type": "function",
         "function": {"name": "shell", "arguments": '{"cmd": "ls"}'}}]},
    {"prompt_tokens": 5, "completion_tokens": 2})
assert blocks == [{"type": "tool_use", "id": "t1", "name": "shell",
                   "input": {"cmd": "ls"}}]
assert usage == {"input_tokens": 5, "output_tokens": 2}
assert stop_reason_for(blocks) == "tool_use"
assert stop_reason_for([{"type": "text", "text": "x"}]) == "end_turn"
assert all(MODEL_MAP[m.split("/", 1)[1]] == m for m in FREE_MODELS)
assert build_prompt([{"role": "user", "content": "hi"}]) == "hi"
assert build_prompt([
    {"role": "system", "content": "be brief"},
    {"role": "user", "content": "hi"},
]) == "System: be brief\n\nUser: hi"
assert fit_prompt([{"role": "user", "content": "hi"}], "hi") == "hi"
long_prompt = "x" * (MAX_PROMPT + 500)
trimmed = fit_prompt([{"role": "user", "content": long_prompt}], long_prompt)
assert len(trimmed) == MAX_PROMPT
assert len(FREE_MODELS) >= 5
assert DEFAULT_MODEL in FREE_MODELS or os.environ.get("GATEWAY_MODEL")
assert all(m in MODEL_MAP for m in FREE_MODELS)
assert callable(run_model)
print("gateway self-check: ok")
