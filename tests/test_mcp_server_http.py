# SPDX-License-Identifier: GPL-2.0-or-later
"""A web page must not be able to call tools through the local MCP server.

Each test talks to a real server over a raw socket, the way a browser or an attacker would.
"""
from __future__ import annotations

import json
import re
import socket
import unittest

from ._support import load

server_mod = load("core.mcp_server")

CALL = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "delete_everything"}}).encode()


class FakeBackend:
    def __init__(self):
        self.calls = []
        self.accepting = []
        self.closed_sessions = []

    def server_info(self):
        return {"name": "test", "version": "0"}

    def instructions(self):
        return ""

    def list_tools(self):
        return []

    def call_tool(self, session_id, name, arguments):
        self.calls.append(name)
        return {"content": [], "isError": False}

    def session_closed(self, session_id):
        self.closed_sessions.append(session_id)

    def set_accepting(self, on):
        self.accepting.append(on)


def request(method="POST", headers=None, body=b""):
    lines = [f"{method} /mcp HTTP/1.1"] + [f"{k}: {v}" for k, v in (headers or {}).items()]
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


def json_post(body=CALL, **extra):
    headers = {"Host": "127.0.0.1", "Content-Type": "application/json", "Content-Length": str(len(body))}
    headers.update(extra)
    return request("POST", headers, body)


class ServerTestCase(unittest.TestCase):
    def setUp(self):
        self.backend = FakeBackend()
        self.server = server_mod.McpHttpServer(self.backend, port=0)
        self.server.start()
        self.addCleanup(self.server.stop)

    def exchange(self, raw):
        """Sends raw bytes; returns (status codes of all responses, whether the server closed the connection)."""
        with socket.create_connection(("127.0.0.1", self.server.port), timeout=5) as sock:
            sock.sendall(raw)
            sock.settimeout(1.5)
            data, closed = b"", False
            while True:
                try:
                    chunk = sock.recv(65536)
                except socket.timeout:
                    break
                except ConnectionError:
                    closed = True
                    break
                if not chunk:
                    closed = True
                    break
                data += chunk
        return [int(code) for code in re.findall(rb"HTTP/1\.[01] (\d{3})", data)], closed


class WebPagesAreRefused(ServerTestCase):
    def test_a_normal_client_call_works(self):
        statuses, _closed = self.exchange(json_post())
        self.assertEqual(statuses, [200])
        self.assertEqual(self.backend.calls, ["delete_everything"])

    def test_json_with_charset_is_accepted(self):
        statuses, _closed = self.exchange(json_post(**{"Content-Type": "application/json; charset=utf-8"}))
        self.assertEqual(statuses, [200])

    def test_a_client_can_keep_its_connection_open(self):
        statuses, closed = self.exchange(json_post() + json_post())
        self.assertEqual(statuses, [200, 200])
        self.assertFalse(closed)
        self.assertEqual(len(self.backend.calls), 2)

    def test_origin_null_is_refused(self):
        # sandboxed iframes and local HTML files send "Origin: null"
        statuses, _closed = self.exchange(json_post(Origin="null"))
        self.assertEqual(statuses, [403])
        self.assertEqual(self.backend.calls, [])

    def test_a_browser_form_or_text_post_is_refused(self):
        # without a CORS preflight a browser can only send these content types
        for content_type in ("text/plain", "text/plain;charset=UTF-8", "application/x-www-form-urlencoded",
                             "multipart/form-data; boundary=x", "application/json-seq", ""):
            with self.subTest(content_type=content_type):
                statuses, _closed = self.exchange(json_post(**{"Content-Type": content_type}))
                self.assertEqual(statuses, [415])
        self.assertEqual(self.backend.calls, [])

    def test_a_request_hidden_in_a_refused_body_is_not_run(self):
        hidden = json_post()
        raw = json_post(body=hidden, Origin="https://evil.example", **{"Content-Type": "text/plain"})
        statuses, closed = self.exchange(raw)
        self.assertEqual(statuses, [403])
        self.assertTrue(closed)
        self.assertEqual(self.backend.calls, [])

    def test_every_refusal_closes_the_connection(self):
        hidden = json_post()
        refused = {
            "bad origin": json_post(body=hidden, Origin="https://evil.example"),
            "origin null": json_post(body=hidden, Origin="null"),
            "bad host": json_post(body=hidden, Host="evil.example"),
            "text body": json_post(body=hidden, **{"Content-Type": "text/plain"}),
            "wrong path": request("POST", {"Host": "127.0.0.1", "Content-Type": "application/json",
                                           "Content-Length": str(len(hidden))}, hidden).replace(b"/mcp", b"/x", 1),
            "too large": json_post(body=hidden, **{"Content-Length": str(server_mod.MAX_BODY_BYTES + 1)}),
            "get": request("GET", {"Host": "127.0.0.1", "Content-Length": str(len(hidden))}, hidden),
        }
        for name, raw in refused.items():
            with self.subTest(name):
                statuses, closed = self.exchange(raw)
                self.assertEqual(len(statuses), 1, statuses)
                self.assertGreaterEqual(statuses[0], 400)
                self.assertTrue(closed)
        self.assertEqual(self.backend.calls, [])

    def test_chunked_bodies_are_refused(self):
        hidden = json_post()
        chunked = f"{len(hidden):x}\r\n".encode() + hidden + b"\r\n0\r\n\r\n"
        raw = request("POST", {"Host": "127.0.0.1", "Content-Type": "application/json",
                               "Transfer-Encoding": "chunked"}, chunked)
        statuses, closed = self.exchange(raw)
        self.assertEqual(statuses, [411])
        self.assertTrue(closed)
        self.assertEqual(self.backend.calls, [])

    def test_a_post_without_length_is_refused(self):
        raw = request("POST", {"Host": "127.0.0.1", "Content-Type": "application/json"}) + CALL
        statuses, closed = self.exchange(raw)
        self.assertEqual(statuses, [411])
        self.assertTrue(closed)
        self.assertEqual(self.backend.calls, [])

    def test_a_delete_with_a_body_does_not_run_it(self):
        hidden = json_post()
        raw = request("DELETE", {"Host": "127.0.0.1", "Content-Length": str(len(hidden))}, hidden)
        statuses, closed = self.exchange(raw)
        self.assertEqual(len(statuses), 1)
        self.assertTrue(closed)
        self.assertEqual(self.backend.calls, [])



def read_response(sock):
    """Reads one HTTP response; returns (status, headers text, body) or None when the server closed the connection."""
    data = b""
    try:
        while b"\r\n\r\n" not in data:
            chunk = sock.recv(65536)
            if not chunk:
                return None
            data += chunk
        head, body = data.split(b"\r\n\r\n", 1)
        length = int(re.search(rb"Content-Length: (\d+)", head).group(1))
        while len(body) < length:
            chunk = sock.recv(65536)
            if not chunk:
                return None
            body += chunk
    except (ConnectionError, socket.timeout):
        return None
    return int(head.split(b" ", 2)[1]), head.decode("latin-1"), body


INITIALIZE = json.dumps({"jsonrpc": "2.0", "id": 0, "method": "initialize",
                         "params": {"clientInfo": {"name": "agent"}}}).encode()


class SwitchingOff(ServerTestCase):
    def test_off_ends_connections_that_are_still_open(self):
        with socket.create_connection(("127.0.0.1", self.server.port), timeout=5) as sock:
            sock.sendall(json_post())
            self.assertEqual(read_response(sock)[0], 200)
            self.server.stop()
            try:
                sock.sendall(json_post())
            except ConnectionError:
                pass
            self.assertIsNone(read_response(sock))
        self.assertEqual(self.backend.calls, ["delete_everything"])

    def test_off_refuses_new_connections(self):
        port = self.server.port
        self.server.stop()
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=2).close()

    def test_off_tells_the_backend_and_closes_the_sessions(self):
        with socket.create_connection(("127.0.0.1", self.server.port), timeout=5) as sock:
            sock.sendall(json_post(body=INITIALIZE))
            status, head, _body = read_response(sock)
        self.assertEqual(status, 200)
        session = re.search(r"Mcp-Session-Id: (\S+)", head).group(1)
        self.assertEqual(self.backend.accepting, [True])
        self.server.stop()
        self.assertEqual(self.backend.accepting, [True, False])
        self.assertEqual(self.backend.closed_sessions, [session])
        self.assertEqual(self.server.protocol.session_count, 0)

    def test_a_request_that_was_already_read_is_refused(self):
        protocol = self.server.protocol
        self.server.stop()
        response, _session = protocol.handle_payload(json.loads(CALL), "")
        self.assertIn("error", response)
        self.assertIn("OFF", response["error"]["message"])
        self.assertEqual(self.backend.calls, [])


if __name__ == "__main__":
    unittest.main()


class OnePortOneQgis(ServerTestCase):
    def test_a_second_server_cannot_take_the_same_port(self):
        """Two QGIS windows on one port: the agent would reach the wrong project when the first one closes."""
        second = server_mod.McpHttpServer(FakeBackend(), port=self.server.port)
        with self.assertRaises(OSError):
            second.start()
        second.stop()
        self.assertEqual(self.exchange(json_post())[0], [200])


class ClientNames(unittest.TestCase):
    def test_the_label_of_a_session_names_its_client(self):
        proto = server_mod.McpProtocol(FakeBackend())
        sid = proto.open_session({"name": "Claude Code", "version": "2.1"})
        self.assertEqual((proto.client_label(sid), proto.client_label(proto.open_session({})), proto.client_label("x")),
                         ("Claude Code 2.1", "", ""))
