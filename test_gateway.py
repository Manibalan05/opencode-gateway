#!/usr/bin/env python3
"""Minimal self-check for gateway.py."""
import os

from gateway import (
    DEFAULT_MODEL,
    FREE_MODELS,
    MODEL_MAP,
    OPENCODE,
    PUBLIC_MODEL,
    build_prompt,
    resolve_model,
    run_model,
)

assert OPENCODE.endswith("opencode" + (".exe" if os.name == "nt" else ""))
assert PUBLIC_MODEL == "default"
assert resolve_model(None) == DEFAULT_MODEL
assert resolve_model("anything-a-client-invents") == DEFAULT_MODEL
assert resolve_model(PUBLIC_MODEL) == DEFAULT_MODEL
assert all(MODEL_MAP[m] == m for m in FREE_MODELS)
assert all(MODEL_MAP[m.split("/", 1)[1]] == m for m in FREE_MODELS)
assert build_prompt([{"role": "user", "content": "hi"}]) == "hi"
assert build_prompt([
    {"role": "system", "content": "be brief"},
    {"role": "user", "content": "hi"},
]) == "System: be brief\n\nUser: hi"
assert len(FREE_MODELS) == 10
assert all(m in MODEL_MAP for m in FREE_MODELS)
assert callable(run_model)
print("gateway self-check: ok")
