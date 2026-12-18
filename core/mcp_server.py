# SPDX-License-Identifier: GPL-2.0-or-later
"""
Zero-Dependency Local MCP Server for Q-Copilot MCP (`core/mcp_server.py`).

Implements the Model Context Protocol (JSON-RPC 2.0 over Streamable HTTP, plain
`application/json` responses) using only the Python standard library, so that external
agents (Claude Code, Google Antigravity, MCP Inspector, ...) can call
every Q-Copilot QGIS tool.

This module deliberately imports nothing from `qgis` / Qt: all QGIS access goes through the
`backend` object (see `core/mcp_bridge.py`), which marshals calls onto the main Qt thread.

Security model (no token, so clients need zero configuration beyond the URL):
- Binds to `127.0.0.1` only, so other machines cannot connect.
- `Host` must be a loopback name and any `Origin` must be loopback (`Origin: null` is refused).
  A POST must be `application/json` with one `Content-Length` and no `Transfer-Encoding`: a browser
  sends JSON to another origin only after a CORS preflight, which this server never allows. Every
  refused request closes its connection, so a second request hidden in its body is never read.
  Web pages open in a browser therefore cannot drive QGIS (DNS-rebinding / cross-site request defence).
- What an agent may change is governed by the permission mode, the in-QGIS approval dialog,
  (see `core/mcp_bridge.py`).
"""

from __future__ import annotations

import json
import logging
import socket
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Protocol
from urllib.parse import urlsplit

_LOG = logging.getLogger("q_copilot_mcp")

MCP_PATH = "/mcp"
LATEST_PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
MAX_BODY_BYTES = 8 * 1024 * 1024
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})

# JSON-RPC error codes
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


class McpBackend(Protocol):
    """What the server needs from the QGIS side."""

    def server_info(self) -> dict[str, Any]: ...

    def instructions(self) -> str: ...

    def list_tools(self) -> list[dict[str, Any]]: ...

    def call_tool(self, session_id: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]: ...

    def session_closed(self, session_id: str) -> None: ...

    def set_accepting(self, on: bool) -> None: ...


class _RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _host_only(value: str) -> str:
    v = str(value or "").strip().lower()
    if v.startswith("["):
        end = v.find("]")
        return v[: end + 1] if end > 0 else v
    return v.rsplit(":", 1)[0] if v.count(":") == 1 else v


class McpProtocol:
    """Transport-independent JSON-RPC dispatcher (unit-testable without sockets)."""

    def __init__(self, backend: McpBackend) -> None:
        self._backend = backend
        self._lock = threading.Lock()
        self._sessions: dict[str, dict[str, Any]] = {}
        self._stopped = False
        self.calls_total = 0
        self.last_call: str = ""
        self.last_call_at: float = 0.0

    @property
    def stopped(self) -> bool:
        return self._stopped

    def stop(self) -> None:
        """The server was switched OFF: refuse every message from now on and close all sessions."""
        self._stopped = True
        with self._lock:
            sessions = list(self._sessions)
        for sid in sessions:
            self.close_session(sid)

    # ---- session bookkeeping -------------------------------------------------
    @property
    def session_count(self) -> int:
        with self._lock:
            return len(self._sessions)

    def open_session(self, client_info: dict[str, Any] | None) -> str:
        sid = uuid.uuid4().hex
        now = time.time()
        with self._lock:
            self._sessions[sid] = {"client": dict(client_info or {}), "opened": now, "last_seen": now, "calls": 0}
        return sid

    def touch_session(self, sid: str) -> str:
        """Unknown / missing ids are adopted leniently (e.g. after a QGIS restart)."""
        sid = str(sid or "").strip() or "anonymous"
        now = time.time()
        with self._lock:
            sess = self._sessions.setdefault(sid, {"client": {}, "opened": now, "last_seen": now, "calls": 0})
            sess["last_seen"] = now
        return sid

    def sessions_snapshot(self) -> list[dict[str, Any]]:
        """Copy of every known session: client name/version, opened, last_seen (epoch s) and tool calls."""
        with self._lock:
            return [
                {
                    "id": sid,
                    "client": str((s.get("client") or {}).get("name") or ""),
                    "version": str((s.get("client") or {}).get("version") or ""),
                    "opened": s.get("opened", 0.0),
                    "last_seen": s.get("last_seen", 0.0),
                    "calls": s.get("calls", 0),
                }
                for sid, s in self._sessions.items()
            ]

    def close_session(self, sid: str) -> None:
        with self._lock:
            existed = self._sessions.pop(str(sid or ""), None) is not None
        if existed:
            try:
                self._backend.session_closed(sid)
            except Exception:
                _LOG.debug("session_closed hook failed", exc_info=True)

    def client_label(self, sid: str) -> str:
        """'Claude Code 2.1' for the session, or '' when its client did not say who it is."""
        with self._lock:
            c = (self._sessions.get(str(sid or "")) or {}).get("client") or {}
        name = str(c.get("name") or "").strip()
        return f"{name} {c.get('version') or ''}".strip() if name else ""

    def client_names(self) -> list[str]:
        with self._lock:
            out = []
            for s in self._sessions.values():
                c = s.get("client") or {}
                name = str(c.get("name") or "").strip()
                if name:
                    out.append(f"{name} {c.get('version') or ''}".strip())
            return out

    # ---- dispatch -----------------------------------------------------------
    def handle_payload(self, payload: Any, session_id: str) -> tuple[Any, str]:
        """Returns (response_or_None, session_id_to_echo)."""
        if isinstance(payload, list):
            if not payload:
                return _error_response(None, INVALID_REQUEST, "Empty batch"), session_id
            out = []
            for msg in payload:
                resp, session_id = self._handle_one(msg, session_id)
                if resp is not None:
                    out.append(resp)
            return (out or None), session_id
        return self._handle_one(payload, session_id)

    def _handle_one(self, msg: Any, session_id: str) -> tuple[Any, str]:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return _error_response(None, INVALID_REQUEST, "Not a JSON-RPC 2.0 message"), session_id
        method = msg.get("method")
        msg_id = msg.get("id")
        is_notification = "id" not in msg
        if not isinstance(method, str):
            # A response from the client (we never send requests) - acknowledge silently.
            return None, session_id
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if self._stopped:  # read just before OFF was clicked
            return (None if is_notification else _error_response(
                msg_id, INTERNAL_ERROR, "Q-Copilot MCP was switched OFF in QGIS.")), session_id

        try:
            if method == "initialize":
                session_id = self.open_session(params.get("clientInfo"))
                result = self._initialize(params)
            else:
                session_id = self.touch_session(session_id)
                result = self._dispatch(method, params, session_id)
        except _RpcError as exc:
            return (None if is_notification else _error_response(msg_id, exc.code, exc.message)), session_id
        except Exception as exc:  # never let a tool crash the server
            _LOG.debug("MCP method %s failed", method, exc_info=True)
            return (None if is_notification else _error_response(msg_id, INTERNAL_ERROR, f"{type(exc).__name__}: {exc}")), session_id

        if is_notification:
            return None, session_id
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}, session_id

    def _initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        requested = str(params.get("protocolVersion") or "")
        version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else LATEST_PROTOCOL_VERSION
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}, "logging": {}},
            "serverInfo": self._backend.server_info(),
            "instructions": self._backend.instructions(),
        }

    def _dispatch(self, method: str, params: dict[str, Any], session_id: str) -> Any:
        if method.startswith("notifications/"):
            return {}
        if method == "ping":
            return {}
        if method == "logging/setLevel":
            return {}
        if method == "tools/list":
            return {"tools": self._backend.list_tools()}
        if method == "tools/call":
            name = params.get("name")
            if not isinstance(name, str) or not name:
                raise _RpcError(INVALID_PARAMS, "tools/call requires a string `name`")
            args = params.get("arguments")
            if args is None:
                args = {}
            if not isinstance(args, dict):
                raise _RpcError(INVALID_PARAMS, "`arguments` must be an object")
            with self._lock:
                self.calls_total += 1
                self.last_call = name
                self.last_call_at = time.time()
                sess = self._sessions.get(session_id)
                if sess is not None:
                    sess["calls"] = sess.get("calls", 0) + 1
            return self._backend.call_tool(session_id, name, args)
        if method in ("resources/list", "resources/templates/list"):
            return {"resources": []} if method == "resources/list" else {"resourceTemplates": []}
        if method == "prompts/list":
            return {"prompts": []}
        raise _RpcError(METHOD_NOT_FOUND, f"Method not found: {method}")


def _error_response(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "QCopilotMCP"
    sys_version = ""

    # Injected by McpHttpServer
    mcp: McpProtocol

    def log_message(self, fmt: str, *args: Any) -> None:  # silence stderr access log
        _LOG.debug("MCP HTTP " + fmt, *args)

    # ---- helpers ------------------------------------------------------------
    def _send_json(self, status: int, body: Any, extra_headers: dict[str, str] | None = None) -> None:
        raw = b"" if body is None else json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        if body is not None:
            self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if raw:
            self.wfile.write(raw)

    def _send_status(self, status: int, message: str, extra_headers: dict[str, str] | None = None) -> None:
        self._send_json(status, {"error": message}, extra_headers)

    def _refuse(self, status: int, message: str, extra_headers: dict[str, str] | None = None) -> None:
        """Answers and closes the connection, so unread bytes of this request are never parsed as a next request."""
        self.close_connection = True
        self._send_status(status, message, {**(extra_headers or {}), "Connection": "close"})

    def _guard(self) -> bool:
        if self.mcp.stopped:
            self._refuse(503, "Q-Copilot MCP is switched OFF in QGIS")
            return False
        path = urlsplit(self.path).path.rstrip("/") or "/"
        if path != MCP_PATH:
            self._refuse(404, f"Not found. The MCP endpoint is {MCP_PATH}")
            return False
        host = _host_only(self.headers.get("Host", ""))
        if host and host not in _LOOPBACK_HOSTS:
            self._refuse(403, "Forbidden host")
            return False
        origin = str(self.headers.get("Origin") or "").strip()
        # "null" comes from sandboxed frames and local HTML files, so it is a web page too
        if origin and (origin.lower() == "null" or _host_only(urlsplit(origin).netloc) not in _LOOPBACK_HOSTS):
            self._refuse(403, "Forbidden origin")
            return False
        return True

    # ---- verbs --------------------------------------------------------------
    def do_POST(self) -> None:  # noqa: N802
        if not self._guard():
            return
        lengths = self.headers.get_all("Content-Length") or []
        if self.headers.get("Transfer-Encoding") is not None or not lengths:
            self._refuse(411, "Send the body with a Content-Length header and without Transfer-Encoding")
            return
        # A browser can send JSON to another origin only after a CORS preflight, which this server never allows
        media_type = str(self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if media_type != "application/json":
            self._refuse(415, "Content-Type must be application/json")
            return
        try:
            length = int(lengths[0]) if len(lengths) == 1 else -1
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY_BYTES:
            self._refuse(413, "Request body too large or invalid Content-Length")
            return
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8") or "null")
        except (ValueError, UnicodeDecodeError):
            self._send_json(400, _error_response(None, PARSE_ERROR, "Parse error"))
            return

        session_in = str(self.headers.get("Mcp-Session-Id") or "")
        response, session_out = self.mcp.handle_payload(payload, session_in)
        headers = {"Mcp-Session-Id": session_out} if session_out and session_out != "anonymous" else {}
        if response is None:
            self._send_json(202, None, headers)
        else:
            self._send_json(200, response, headers)

    def do_GET(self) -> None:  # noqa: N802
        if not self._guard():
            return
        # No server-initiated stream is offered.
        self._refuse(405, "SSE stream not supported; use POST", {"Allow": "POST, DELETE"})

    def do_DELETE(self) -> None:  # noqa: N802
        if not self._guard():
            return
        self.mcp.close_session(str(self.headers.get("Mcp-Session-Id") or ""))
        # a body is never read here, so the connection ends with the session
        self.close_connection = True
        self._send_json(200, None, {"Connection": "close"})


class _Server(ThreadingHTTPServer):
    """Keeps the connections that are open, so that OFF can end them: an agent keeps its connection open
    between calls, and its handler thread would otherwise go on serving it."""

    daemon_threads = True
    # On Windows SO_REUSEADDR lets a second QGIS listen on the same port, and requests then go to the wrong
    # project when the first one closes. Elsewhere it only allows a restart while old connections wind down.
    allow_reuse_address = not hasattr(socket, "SO_EXCLUSIVEADDRUSE")

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._open: set[Any] = set()
        self._open_lock = threading.Lock()
        self._stopping = False
        super().__init__(*args, **kwargs)

    def server_bind(self) -> None:
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if exclusive is not None:
            self.socket.setsockopt(socket.SOL_SOCKET, exclusive, 1)  # nobody else may bind this port
        super().server_bind()

    def process_request(self, request: Any, client_address: Any) -> None:
        with self._open_lock:
            accepted = not self._stopping
            if accepted:
                self._open.add(request)
        if accepted:
            super().process_request(request, client_address)
        else:
            self.shutdown_request(request)

    def shutdown_request(self, request: Any) -> None:
        with self._open_lock:
            self._open.discard(request)
        super().shutdown_request(request)

    def handle_error(self, request: Any, client_address: Any) -> None:
        # mostly a connection that OFF or the client ended while a response was being written
        _LOG.debug("MCP connection %s ended with an error", client_address, exc_info=True)

    def end_open_connections(self) -> None:
        with self._open_lock:
            self._stopping = True
            open_now = list(self._open)
        for request in open_now:
            try:
                request.shutdown(socket.SHUT_RDWR)  # wakes the handler thread, which then closes it
            except OSError:
                _LOG.debug("MCP connection was already closed", exc_info=True)


class McpHttpServer:
    """Owns the listening socket and its background thread."""

    def __init__(self, backend: McpBackend, *, port: int = 8765, host: str = "127.0.0.1") -> None:
        self._backend = backend
        self.protocol = McpProtocol(backend)
        self._host = host
        self._port = int(port)
        self._httpd: _Server | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return self._httpd.server_address[1] if self._httpd is not None else self._port

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}{MCP_PATH}"

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        handler = type("_BoundHandler", (_Handler,), {"mcp": self.protocol})
        httpd = _Server((self._host, self._port), handler)
        self._httpd = httpd
        self._backend.set_accepting(True)
        self._thread = threading.Thread(target=httpd.serve_forever, name="q_copilot_mcp-http", daemon=True)
        self._thread.start()
        _LOG.info("Q-Copilot MCP server listening on %s", self.url)

    def stop(self) -> None:
        """Switches OFF at once: calls still waiting for QGIS are refused, and connected agents are disconnected."""
        try:
            self._backend.set_accepting(False)
        except Exception:
            _LOG.debug("set_accepting hook failed", exc_info=True)
        self.protocol.stop()
        httpd, self._httpd = self._httpd, None
        if httpd is not None:
            try:
                httpd.end_open_connections()
                httpd.shutdown()
            finally:
                httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
        self._thread = None
