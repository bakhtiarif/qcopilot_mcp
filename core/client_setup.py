# SPDX-License-Identifier: GPL-2.0-or-later
"""
One-click registration of the Q-Copilot MCP server in AI agent clients (`core/client_setup.py`).

Pure standard library (no QGIS imports) so it can be unit-tested with a fake home folder.
Every writer:
- keeps every other server / setting already in the client's config,
- writes a `.bak` copy of the previous file first,
- refuses to touch a config file it cannot parse (and says so).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

SERVER_KEY = "qgis"

# status values
NOT_FOUND = "not_found"        # client does not seem to be installed
NOT_CONNECTED = "not_connected"
CONNECTED = "connected"
OUTDATED = "outdated"          # registered, but for another URL/port
UNKNOWN = "unknown"            # cannot tell (e.g. CLI present but unreadable config)


def mcp_url(port: int) -> str:
    return f"http://127.0.0.1:{int(port)}/mcp"


def home_dir() -> Path:
    return Path(os.environ.get("QCOPILOT_MCP_HOME") or Path.home())


@dataclass
class ClientInfo:
    key: str
    title: str
    status: Callable[[int], str]
    connect: Callable[[int], "tuple[bool, str]"]
    manual: Callable[[int], str]
    after_connect_hint: str


def _backup(path: Path) -> None:
    if path.is_file():
        shutil.copy2(path, path.with_name(path.name + ".bak"))


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


# ---------------------------------------------------------------------------- Antigravity
def antigravity_config_path() -> Path:
    return home_dir() / ".gemini" / "config" / "mcp_config.json"


def _antigravity_installed() -> bool:
    g = home_dir() / ".gemini"
    return (g / "antigravity").is_dir() or (g / "antigravity-ide").is_dir() or antigravity_config_path().is_file()


def _read_json_config(path: Path) -> "tuple[dict | None, str]":
    if not path.is_file():
        return {}, ""
    raw = path.read_text(encoding="utf-8-sig").strip()
    if not raw:
        return {}, ""
    try:
        data = json.loads(raw)
    except ValueError as exc:
        return None, f"{path} is not valid JSON ({exc}); fix or empty it, then try again."
    if not isinstance(data, dict):
        return None, f"{path} does not contain a JSON object."
    return data, ""


def antigravity_status(port: int) -> str:
    if not _antigravity_installed():
        return NOT_FOUND
    data, err = _read_json_config(antigravity_config_path())
    if data is None:
        return UNKNOWN
    entry = (data.get("mcpServers") or {}).get(SERVER_KEY) if isinstance(data.get("mcpServers"), dict) else None
    if not isinstance(entry, dict):
        return NOT_CONNECTED
    url = entry.get("url") or entry.get("serverUrl")
    return CONNECTED if url == mcp_url(port) else OUTDATED


def antigravity_connect(port: int) -> "tuple[bool, str]":
    path = antigravity_config_path()
    data, err = _read_json_config(path)
    if data is None:
        return False, err
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    servers[SERVER_KEY] = {"url": mcp_url(port)}
    data["mcpServers"] = servers
    _backup(path)
    _write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    return True, f"Antigravity configured ({path})."


def antigravity_manual(port: int) -> str:
    return (
        f"File: {antigravity_config_path()}\n"
        "(Antigravity: Additional Options (...) > MCP Servers shows the active servers.)\n\n"
        + json.dumps({"mcpServers": {SERVER_KEY: {"url": mcp_url(port)}}}, indent=2)
        + "\n"
    )


# ---------------------------------------------------------------------------- Codex CLI
def codex_config_path() -> Path:
    return home_dir() / ".codex" / "config.toml"


_TOML_TABLE_RE = re.compile(r"^\s*\[\[?\s*([^\]]+?)\s*\]\]?\s*(#.*)?$")


def _codex_block(port: int) -> str:
    return f'[mcp_servers.{SERVER_KEY}]\nurl = "{mcp_url(port)}"\n'


def _split_codex_qgis(text: str) -> "tuple[list[str], list[str] | None]":
    """Returns (lines without the qgis server tables, qgis table lines or None)."""
    kept: list[str] = []
    qgis: list[str] | None = None
    in_qgis = False
    names = (f"mcp_servers.{SERVER_KEY}", f'mcp_servers."{SERVER_KEY}"')
    for line in text.splitlines():
        m = _TOML_TABLE_RE.match(line)
        if m:
            name = m.group(1).replace(" ", "")
            in_qgis = any(name == n or name.startswith(n + ".") for n in names)
            if in_qgis and qgis is None:
                qgis = []
        if in_qgis:
            qgis.append(line)  # type: ignore[union-attr]
        else:
            kept.append(line)
    return kept, qgis


def codex_status(port: int) -> str:
    path = codex_config_path()
    if not path.parent.is_dir():
        return NOT_FOUND
    if not path.is_file():
        return NOT_CONNECTED
    _, qgis = _split_codex_qgis(path.read_text(encoding="utf-8-sig"))
    if qgis is None:
        return NOT_CONNECTED
    return CONNECTED if any(mcp_url(port) in ln for ln in qgis) else OUTDATED


def codex_connect(port: int) -> "tuple[bool, str]":
    path = codex_config_path()
    text = path.read_text(encoding="utf-8-sig") if path.is_file() else ""
    kept, _ = _split_codex_qgis(text)
    body = "\n".join(kept).rstrip()
    new_text = (body + "\n\n" if body else "") + _codex_block(port)
    _backup(path)
    _write_text(path, new_text)
    return True, f"Codex CLI configured ({path})."


def codex_manual(port: int) -> str:
    return f"File: {codex_config_path()}\n\n" + _codex_block(port)


# ---------------------------------------------------------------------------- Claude Code
def _claude_cli() -> str:
    found = shutil.which("claude")
    if found:
        return found
    # QGIS is often started without the user's shell PATH; try the usual install spots.
    home = home_dir()
    candidates = [
        home / ".local" / "bin" / ("claude.exe" if sys.platform.startswith("win") else "claude"),
        home / ".claude" / "local" / ("claude.exe" if sys.platform.startswith("win") else "claude"),
        Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming") / "npm" / "claude.cmd",
    ]
    for c in candidates:
        if c.is_file():
            return str(c)
    return ""


def _claude_user_config() -> Path:
    return home_dir() / ".claude.json"


def claude_status(port: int) -> str:
    cfg = _claude_user_config()
    if not _claude_cli() and not cfg.is_file():
        return NOT_FOUND
    data, _ = _read_json_config(cfg)
    if data is None:
        return UNKNOWN
    entry = (data.get("mcpServers") or {}).get(SERVER_KEY) if isinstance(data.get("mcpServers"), dict) else None
    if not isinstance(entry, dict):
        return NOT_CONNECTED
    return CONNECTED if entry.get("url") == mcp_url(port) else OUTDATED


def _run(cmd: "list[str]") -> "tuple[int, str]":
    flags = 0x08000000 if sys.platform.startswith("win") else 0  # CREATE_NO_WINDOW
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, creationflags=flags)  # noqa: S603  # nosec B603 - list args, no shell; cmd[0] is the Claude CLI found by shutil.which
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def claude_connect(port: int) -> "tuple[bool, str]":
    cli = _claude_cli()
    if not cli:
        return False, "Claude Code CLI not found. Install it, or run the command shown under Manual setup."
    _run([cli, "mcp", "remove", SERVER_KEY, "--scope", "user"])  # ignore "not found"
    code, out = _run([cli, "mcp", "add", "--transport", "http", "--scope", "user", SERVER_KEY, mcp_url(port)])
    if code != 0:
        return False, f"`claude mcp add` failed: {out[-400:]}"
    return True, "Claude Code configured (user scope)."


def claude_manual(port: int) -> str:
    return f"claude mcp add --transport http --scope user {SERVER_KEY} {mcp_url(port)}\n\n# check:  claude mcp list\n"


# ---------------------------------------------------------------------------- registry
CLIENTS: "tuple[ClientInfo, ...]" = (
    ClientInfo("antigravity", "Antigravity", antigravity_status, antigravity_connect, antigravity_manual,
               "In Antigravity open Additional Options (...) > MCP Servers and refresh, or restart Antigravity."),
    ClientInfo("claude", "Claude Code", claude_status, claude_connect, claude_manual,
               "Start a new Claude Code session; `claude mcp list` should show qgis."),
    ClientInfo("codex", "Codex CLI", codex_status, codex_connect, codex_manual,
               "Start a new Codex session; `/mcp` should list qgis."),
)


def identify_client(raw_name: str) -> "tuple[str, str]":
    """Maps an MCP `clientInfo.name` to (client key, friendly title). Unknown clients keep their own name."""
    low = str(raw_name or "").strip().lower()
    if not low:
        return "other", "Unknown client"
    if "antigravity" in low or "jetski" in low or "gemini" in low:
        return "antigravity", "Antigravity"
    if "claude" in low:
        return "claude", "Claude Code"
    if "codex" in low:
        return "codex", "Codex CLI"
    if "inspector" in low:
        return "other", "MCP Inspector"
    return "other", str(raw_name).strip()


def generic_manual(port: int, bridge_script: str) -> str:
    return (
        f"Endpoint:   {mcp_url(port)}\n"
        "Transport:  Streamable HTTP (JSON responses), no authentication header needed\n\n"
        "For clients that only support stdio:\n"
        f'  command: python   args: "{bridge_script}" --port {port}\n\n'
        "MCP Inspector:  npx @modelcontextprotocol/inspector  -> Streamable HTTP, URL above\n"
    )
