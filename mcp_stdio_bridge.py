#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""
Q-Copilot MCP stdio bridge.

For MCP clients that launch servers as a subprocess over stdio (Codex CLI, Antigravity,
Claude Desktop, ...). It relays newline-delimited JSON-RPC between stdin/stdout and the
Q-Copilot MCP HTTP endpoint running inside QGIS.

Pure standard library; works with any Python 3.8+ (it does NOT need QGIS's Python).

Usage:
    python mcp_stdio_bridge.py [--port 8765] [--token TOKEN]
Environment:
    QCOPILOT_MCP_TOKEN  bearer token (alternative to --token, preferred)
    QCOPILOT_MCP_PORT   port (alternative to --port)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

NOT_RUNNING_HINT = (
    "Q-Copilot MCP is not reachable at {url}. Open QGIS, then in Plugins > Q-Copilot MCP > "
    "MCP Server... enable the server (and check that port and token match this configuration)."
)


def _write(obj: object) -> None:
    sys.stdout.buffer.write(json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()


def _log(text: str) -> None:
    sys.stderr.write(f"[q_copilot_mcp bridge] {text}\n")
    sys.stderr.flush()


def _error_for(message: object, code: int, text: str) -> list:
    """Builds JSON-RPC error responses for every request (not notification) in `message`."""
    msgs = message if isinstance(message, list) else [message]
    out = []
    for m in msgs:
        if isinstance(m, dict) and "id" in m and "method" in m:
            out.append({"jsonrpc": "2.0", "id": m["id"], "error": {"code": code, "message": text}})
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="stdio <-> HTTP relay for the Q-Copilot MCP server inside QGIS")
    ap.add_argument("--port", type=int, default=int(os.environ.get("QCOPILOT_MCP_PORT") or 8765))
    ap.add_argument("--token", default=os.environ.get("QCOPILOT_MCP_TOKEN") or "")
    ap.add_argument("--timeout", type=float, default=900.0, help="seconds to wait for one QGIS response")
    opts = ap.parse_args()

    url = f"http://127.0.0.1:{opts.port}/mcp"
    if not opts.token:
        _log("No token given: set QCOPILOT_MCP_TOKEN or pass --token (copy it from the MCP Server dialog in QGIS).")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never route localhost via a proxy
    session_id = ""

    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        try:
            message = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            _write({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            continue

        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {opts.token}",
        }
        if session_id:
            headers["Mcp-Session-Id"] = session_id
        req = urllib.request.Request(url, data=line, headers=headers, method="POST")
        try:
            with opener.open(req, timeout=opts.timeout) as resp:
                session_id = resp.headers.get("Mcp-Session-Id") or session_id
                body = resp.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            hint = " Check QCOPILOT_MCP_TOKEN." if exc.code == 401 else ""
            for err in _error_for(message, -32001, f"Q-Copilot MCP HTTP {exc.code}: {detail}{hint}"):
                _write(err)
            continue
        except (urllib.error.URLError, OSError) as exc:
            _log(f"{exc}")
            for err in _error_for(message, -32002, NOT_RUNNING_HINT.format(url=url)):
                _write(err)
            continue

        if not body.strip():
            continue  # 202 Accepted for notifications
        try:
            _write(json.loads(body.decode("utf-8")))
        except (ValueError, UnicodeDecodeError):
            for err in _error_for(message, -32603, "Invalid JSON from Q-Copilot MCP server"):
                _write(err)
    return 0


if __name__ == "__main__":
    sys.exit(main())
