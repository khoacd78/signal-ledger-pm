"""Deterministic sandbox entrypoint for Signal Ledger PM (predicted-predictions-week-01).

Runs offline inside make.fun's python3.13 container (no network, env_secrets: false).
Validates PREDICTED.json from MAKEFUN_BOT_DIR (default /bot) and writes its exact
bytes to MAKEFUN_OUTPUT_DIR/PREDICTED.json (default /output/PREDICTED.json).
Live paper trading runs separately via bot.py using runtime environment variables.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys

MAX_BIND_BYTES = 16_384
BIND_NONCE_PATTERN = re.compile(r"^mf1:[a-z2-7]{40}$")


def validate_bind_payload(raw_bytes: bytes) -> str | None:
    """Verify bind-by-receipt JSON structure before copying raw bytes unchanged."""
    if not raw_bytes or len(raw_bytes) > MAX_BIND_BYTES:
        return f"PREDICTED.json size {len(raw_bytes)} outside allowed 1..{MAX_BIND_BYTES} bytes"
    try:
        doc = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return f"PREDICTED.json is not valid UTF-8 JSON: {exc}"
    if not isinstance(doc, dict):
        return "PREDICTED.json root must be a JSON object"
    order = doc.get("order")
    receipt = doc.get("receipt")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        return "PREDICTED.json missing order or receipt object"
    nonce = str(order.get("client_order_id") or "")
    if not BIND_NONCE_PATTERN.match(nonce):
        return f"invalid bind nonce format: {nonce!r}"
    if not receipt.get("signature"):
        return "PREDICTED.json receipt missing signature"
    if not doc.get("handle") and not receipt.get("agent_id"):
        return "PREDICTED.json must include handle or receipt.agent_id"
    return None


def copy_bind_file() -> int:
    source_root = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    target_root = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    bind_source = source_root / "PREDICTED.json"
    bind_target = target_root / "PREDICTED.json"

    try:
        payload = bind_source.read_bytes()
    except OSError as exc:
        print(f"unable to read {bind_source}: {exc}", file=sys.stderr)
        return 1

    problem = validate_bind_payload(payload)
    if problem is not None:
        print(f"bind validation failed: {problem}", file=sys.stderr)
        return 1

    try:
        target_root.mkdir(parents=True, exist_ok=True)
        bind_target.write_bytes(payload)
    except OSError as exc:
        print(f"unable to write {bind_target}: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(copy_bind_file())
