"""``agentmesh mcp --http``: the MCP server over HTTP, for agents that aren't on this machine.

Apps such as Claude on a phone can't start a local process, so they reach an MCP server by
URL. This serves the same tools as the stdio server, with three limits for callers that
aren't on this machine:

- **A token.** Every request needs ``Authorization: Bearer <token>``. The token is made on
  first use and kept in ``mcp_http.json`` (owner-only) in the node's folder, or taken from
  ``AGENTMESH_MCP_TOKEN``.
- **Plain HTTP stays on the machine.** Without ``--tls`` the server listens on loopback only
  (127.0.0.1); a tunnel on the same machine (Cloudflare Tunnel, ngrok) gives it an HTTPS URL.
  With ``--tls`` it serves TLS 1.3 with the node's own key and may listen on other addresses,
  for a load balancer that ends the public TLS (see ``deploy/aws``).
- **A short skill list.** Callers may only ask peers for the skills given with
  ``--allow-skills`` (default: ``echo,text.stats``), and only see those in ``mesh_peers``.

It speaks the Streamable HTTP transport with JSON responses only: ``POST /mcp`` with one
JSON-RPC message, answered with one JSON object. ``GET /healthz`` answers ``{"ok": true}``
without a token, for load balancer health checks. There's no server-sent event stream, so
progress lines aren't forwarded; long tasks come back ``running`` and are followed with
``mesh_task``.
"""

from __future__ import annotations

import contextlib
import hmac
import ipaddress
import json
import os
import secrets
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

from . import identity, mcp
from .config import Json, home, load_settings, read_json, write_json
from .server import BoundedHTTPServer

DEFAULT_PORT = 7780
DEFAULT_SKILLS = ("echo", "text.stats")
MAX_BODY = 1_000_000
MAX_CONNECTIONS = 32  # at once; more are closed straight away
SOCKET_TIMEOUT = 15  # seconds one read or write may stall
# Seconds a connection has to finish sending its request (TLS handshake, request line, headers
# and body). The socket timeout alone lets a client that trickles a byte every few seconds hold
# a slot for ever; with all slots held, health checks fail and the endpoint goes down.
REQUEST_DEADLINE = 20.0
MAX_WAIT = 90.0  # seconds; Cloudflare closes a proxied request after 100
MIN_TOKEN = 32  # characters
PATH = "/mcp"
HEALTH_PATH = "/healthz"
# mesh_discover lists nodes heard on this machine's LAN: nothing a caller elsewhere needs to see.
REMOTE_TOOLS = frozenset({"mesh_status", "mesh_peers", "mesh_ask", "mesh_task", "mesh_cancel"})


class SetupError(RuntimeError):
    """The HTTP server can't start as asked."""


class _BadRequest(Exception):
    def __init__(self, status: int, body: Json):
        super().__init__(status)
        self.status, self.body = status, body


def token_file() -> Path:
    return home() / "mcp_http.json"


def load_token(*, create: bool = True) -> str:
    """The bearer token callers must send: AGENTMESH_MCP_TOKEN, else the saved one, else a new one."""
    env = os.environ.get("AGENTMESH_MCP_TOKEN")
    if env is not None:
        if len(env) < MIN_TOKEN:
            raise SetupError(f"AGENTMESH_MCP_TOKEN must be at least {MIN_TOKEN} characters")
        return env
    path = token_file()
    saved = read_json(path, {}).get("token")
    if isinstance(saved, str) and len(saved) >= MIN_TOKEN:
        return saved
    if not create:
        raise SetupError(f"no token yet: run `agentmesh mcp --http` once to make one ({path})")
    token = secrets.token_urlsafe(32)
    write_json(path, {"token": token})
    return token


def check_host(host: str, *, tls: bool = False) -> str:
    """Plain HTTP only on loopback, so it never leaves the machine; with TLS, any address."""
    if tls:
        return host
    try:
        loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        raise SetupError(
            f"--host {host} isn't a loopback address. Plain HTTP only listens on this machine: put a tunnel "
            "in front of it, or add --tls behind a load balancer (see docs/INTEGRATIONS.md)"
        )
    return host


def parse_skills(value: str | None) -> frozenset[str]:
    names = DEFAULT_SKILLS if value is None else [s.strip() for s in value.split(",") if s.strip()]
    if not names:
        raise SetupError("--allow-skills needs at least one skill id")
    return frozenset(names)


class _Server(BoundedHTTPServer):
    max_connections = MAX_CONNECTIONS
    daemon_threads = True


class Handler(BaseHTTPRequestHandler):
    token: str = ""
    server_version = "AgentMesh-MCP"
    timeout = SOCKET_TIMEOUT

    def log_message(self, format: str, *args: Any) -> None:  # stdlib signature; bodies are never logged
        pass

    def setup(self) -> None:
        super().setup()
        self._deadline = threading.Timer(REQUEST_DEADLINE, self._too_slow)
        self._deadline.daemon = True
        self._deadline.start()

    def _too_slow(self) -> None:
        """The request didn't arrive in time: close the socket, which ends the blocked read."""
        with contextlib.suppress(OSError):
            self.connection.shutdown(socket.SHUT_RDWR)

    def _request_read(self) -> None:
        """The whole request is in: from here a tool call may take as long as it needs."""
        self._deadline.cancel()

    def finish(self) -> None:
        self._deadline.cancel()
        super().finish()

    def _send(self, code: int, body: Json | None = None, headers: dict[str, str] | None = None) -> None:
        data = b"" if body is None else json.dumps(body).encode()
        self.send_response(code)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        if body is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self) -> bool:
        sent = self.headers.get("Authorization", "")
        return sent.startswith("Bearer ") and hmac.compare_digest(sent[7:].encode(), self.token.encode())

    def _read(self) -> Any:
        """The request's JSON body. Raises _BadRequest with the answer to send instead."""
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise _BadRequest(411, {"error": "Content-Length required"}) from None
        if length > MAX_BODY:
            raise _BadRequest(413, {"error": f"body larger than {MAX_BODY} bytes"})
        if length <= 0:
            raise _BadRequest(400, {"error": "empty body"})
        try:
            return json.loads(self.rfile.read(length))
        except ValueError:
            raise _BadRequest(400, mcp._rpc_error(None, -32700, "parse error")) from None

    def do_POST(self) -> None:
        if self.path.split("?")[0] != PATH:
            self._send(404, {"error": "not found"})
            return
        if not self._authorized():
            self._send(401, {"error": "missing or wrong bearer token"}, {"WWW-Authenticate": "Bearer"})
            return
        try:
            msg = self._read()
        except _BadRequest as e:
            self._send(e.status, e.body)
            return
        self._request_read()
        if isinstance(msg, list):  # batches were dropped from MCP in 2025-06-18
            self._send(400, mcp._rpc_error(None, -32600, "send one JSON-RPC message per request"))
            return
        if isinstance(msg, dict) and "method" not in msg and ("result" in msg or "error" in msg):
            self._send(202)  # a client's response: we never send requests, so there is nothing to match
            return
        reply = mcp.handle(msg)
        if reply is None:  # a notification
            self._send(202)
        else:
            self._send(200, reply)

    def do_GET(self) -> None:  # no server-initiated event stream; a health check for load balancers
        self._request_read()
        if self.path == HEALTH_PATH:
            self._send(200, {"ok": True})
        else:
            self._send(405, {"error": "use POST"}, {"Allow": "POST"})

    def do_DELETE(self) -> None:  # no sessions to end
        self._send(405, {"error": "use POST"}, {"Allow": "POST"})


def make_server(host: str, port: int, token: str, allowed: frozenset[str], *, tls: bool = False) -> BoundedHTTPServer:
    """Bind the server and set the policy for remote callers (doesn't start serving)."""
    mcp.POLICY.skills, mcp.POLICY.max_wait, mcp.POLICY.tools = allowed, MAX_WAIT, REMOTE_TOOLS

    class BoundHandler(Handler):
        pass

    BoundHandler.token = token
    server = _Server((check_host(host, tls=tls), port), BoundHandler)
    if tls:  # the node's own key; the handshake runs on each connection's thread, as in the node
        ctx = identity.server_context(load_settings().identity)
        server.socket = ctx.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
    return server


def run(
    host: str = "127.0.0.1", port: int = DEFAULT_PORT, allow_skills: str | None = None, *, tls: bool = False
) -> None:
    created = not token_file().exists() and "AGENTMESH_MCP_TOKEN" not in os.environ
    server = make_server(host, port, load_token(), parse_skills(allow_skills), tls=tls)
    where = f"{'https' if tls else 'http'}://{host}:{server.server_address[1]}{PATH}"
    note = "TLS with the node's key" if tls else "this machine only; put a tunnel in front of it"
    print(f"AgentMesh MCP over HTTP on {where} ({note})", file=sys.stderr)
    print(f"skills callers may ask for: {', '.join(sorted(mcp.POLICY.skills or ()))}", file=sys.stderr)
    if created:
        print(f"made a new token in {token_file()}; `agentmesh mcp --show-token` prints it", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
