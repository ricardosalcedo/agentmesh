"""``agentmesh mcp --http``: the MCP server over HTTP, for agents that aren't on this machine.

Apps such as Claude on a phone can't start a local process, so they reach an MCP server by
URL. This serves the same tools as the stdio server, with three limits for callers that
aren't on this machine:

- **A token.** Every request needs ``Authorization: Bearer <token>``. The token is made on
  first use and kept in ``mcp_http.json`` (owner-only) in the node's folder, or taken from
  ``AGENTMESH_MCP_TOKEN``.
- **Loopback only.** The server listens on 127.0.0.1 and refuses any other address. A tunnel
  on the same machine (Cloudflare Tunnel, ngrok, ``tailscale serve``) gives it an HTTPS URL;
  the tunnel ends TLS, so plain HTTP never leaves the machine.
- **A short skill list.** Callers may only ask peers for the skills given with
  ``--allow-skills`` (default: ``echo,text.stats``), and only see those in ``mesh_peers``.

It speaks the Streamable HTTP transport with JSON responses only: ``POST /mcp`` with one
JSON-RPC message, answered with one JSON object. There's no server-sent event stream, so
progress lines aren't forwarded; long tasks come back ``running`` and are followed with
``mesh_task``.
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import os
import secrets
import sys
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

from . import mcp
from .config import Json, home, read_json, write_json
from .server import BoundedHTTPServer

DEFAULT_PORT = 7780
DEFAULT_SKILLS = ("echo", "text.stats")
MAX_BODY = 1_000_000
MAX_CONNECTIONS = 32  # at once; more are closed straight away
SOCKET_TIMEOUT = 15  # seconds a read or write may stall: a slow client can't hold a thread for long
MAX_WAIT = 90.0  # seconds; Cloudflare closes a proxied request after 100
MIN_TOKEN = 32  # characters
PATH = "/mcp"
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


def check_host(host: str) -> str:
    """Only loopback addresses: the endpoint is meant to sit behind a tunnel on this machine."""
    try:
        loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        raise SetupError(
            f"--host {host} isn't a loopback address. The HTTP endpoint only listens on this machine; "
            "give it an HTTPS URL with a tunnel (see docs/INTEGRATIONS.md)"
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

    def do_GET(self) -> None:  # no server-initiated event stream
        self._send(405, {"error": "use POST"}, {"Allow": "POST"})

    def do_DELETE(self) -> None:  # no sessions to end
        self._send(405, {"error": "use POST"}, {"Allow": "POST"})


def make_server(host: str, port: int, token: str, allowed: frozenset[str]) -> BoundedHTTPServer:
    """Bind the server and set the policy for remote callers (doesn't start serving)."""
    mcp.POLICY.skills, mcp.POLICY.max_wait, mcp.POLICY.tools = allowed, MAX_WAIT, REMOTE_TOOLS

    class BoundHandler(Handler):
        pass

    BoundHandler.token = token
    return _Server((check_host(host), port), BoundHandler)


def run(host: str = "127.0.0.1", port: int = DEFAULT_PORT, allow_skills: str | None = None) -> None:
    created = not token_file().exists() and "AGENTMESH_MCP_TOKEN" not in os.environ
    server = make_server(host, port, load_token(), parse_skills(allow_skills))
    where = f"http://{host}:{server.server_address[1]}{PATH}"
    print(f"AgentMesh MCP over HTTP on {where} (this machine only; put a tunnel in front of it)", file=sys.stderr)
    print(f"skills callers may ask for: {', '.join(sorted(mcp.POLICY.skills or ()))}", file=sys.stderr)
    if created:
        print(f"made a new token in {token_file()}; `agentmesh mcp --show-token` prints it", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
