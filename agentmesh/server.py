"""The node: an HTTP server that exposes this agent's skills to approved peers.

Routes
  GET  /.well-known/agent.json   public agent card (id, name, url, skills)
  POST /a2a/connect              ask to pair (unauthenticated; lands as "pending")
  POST /a2a/accept               the other side approved us (auth: our token)
  POST /a2a/tasks                run a skill           (auth: peer token)
  GET  /a2a/tasks/<id>           poll a task           (auth: peer token)
"""

from __future__ import annotations

import hmac
import json
import socketserver
import ssl
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from . import PROTOCOL_VERSION, __version__, discovery, identity, skills
from .client import MAX_SERVER_WAIT, MeshError, agent_card, approve
from .config import (
    BLOCKED,
    CONNECTED,
    OUTGOING,
    PENDING,
    InvalidURLError,
    Json,
    PeerStore,
    Settings,
    check_url,
    home,
)

MAX_BODY = 1_000_000
MAX_PENDING = 50
MAX_TASKS_KEPT = 500
MIN_TOKEN_LEN = 32
SOCKET_TIMEOUT = 30  # seconds; also bounds slow TLS handshakes (slowloris)
TASK_FIELDS = ("id", "skill", "status", "result", "error")


class HTTPError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


class _TLSServer(ThreadingHTTPServer):
    def handle_error(self, request: Any, client_address: Any) -> None:
        """Failed handshakes and dropped connections are routine on a network service."""
        if isinstance(sys.exc_info()[1], (ssl.SSLError, ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)

    def server_bind(self) -> None:
        """Bind without HTTPServer's reverse-DNS lookup of the bind address.

        `HTTPServer.server_bind` calls `socket.getfqdn(host)`, which can block for tens of
        seconds where reverse DNS is slow (seen on macOS). The name is never used here.
        """
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


def _require_token(body: Json) -> str:
    token = body.get("token")
    if not isinstance(token, str) or len(token) < MIN_TOKEN_LEN:
        raise HTTPError(400, f"a token of at least {MIN_TOKEN_LEN} characters is required")
    return token


class Node:
    def __init__(self, settings: Settings, peers: PeerStore | None = None, workers: int = 4):
        self.settings = settings
        self.peers = peers or PeerStore()
        self.tasks: dict[str, Json] = {}
        self.tasks_lock = threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=workers)
        self.stop_event = threading.Event()
        self.httpd: _TLSServer | None = None
        skills.AGENT_COMMAND[:] = settings.agent_command
        self.plugins = skills.load_plugins(home() / "skills")

    # ---- lifecycle -------------------------------------------------------

    def serve(self, *, block: bool = True) -> None:
        handler = type("BoundHandler", (_Handler,), {"node": self})
        self.httpd = _TLSServer((self.settings.host, self.settings.port), handler)
        # TLS only. The handshake runs on each connection's own thread (on first read),
        # so a slow or hostile client cannot stall the accept loop.
        tls = identity.server_context(self.settings.identity)
        self.httpd.socket = tls.wrap_socket(self.httpd.socket, server_side=True, do_handshake_on_connect=False)
        self.settings.port = self.httpd.server_address[1]  # resolves port 0 in tests
        if self.settings.discovery:
            discovery.start(lambda: agent_card(self.settings), self.stop_event)
        if block:
            self.httpd.serve_forever()
        else:
            threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def shutdown(self) -> None:
        self.stop_event.set()
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
        self.pool.shutdown(wait=False, cancel_futures=True)

    def audit(self, event: str, **fields: Any) -> None:
        line = json.dumps({"ts": time.time(), "event": event, **fields})
        with open(home() / "audit.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")

    # ---- auth ------------------------------------------------------------

    def authenticate(self, headers: Mapping[str, str], *, status: str = CONNECTED) -> Json:
        """`headers` must have lower-cased names."""
        peer_id = headers.get("x-agent-id", "")
        auth = headers.get("authorization", "")
        token = auth.removeprefix("Bearer ") if auth.startswith("Bearer ") else ""
        peer = self.peers.get(peer_id) if peer_id else None
        if not peer or not token or not hmac.compare_digest(token, peer.get("token_in", "")):
            raise HTTPError(401, "unknown peer or bad token")
        if peer.get("status") != status:
            raise HTTPError(403, f"peer is {peer.get('status')}")
        return peer

    # ---- handlers --------------------------------------------------------

    def on_connect(self, body: Json) -> Json:
        card = body.get("card") or {}
        peer_id, token = card.get("id"), _require_token(body)
        try:
            url = check_url(str(card.get("url", "")))
            fingerprint = identity.normalize_fingerprint(str(card.get("fingerprint", "")))
        except (InvalidURLError, identity.IdentityError) as e:
            raise HTTPError(400, str(e)) from None
        if peer_id != identity.node_id(fingerprint):
            raise HTTPError(400, "card.id does not match card.fingerprint")
        existing = self.peers.get(peer_id) or {}
        if existing.get("fingerprint") and not identity.fingerprints_match(existing["fingerprint"], fingerprint):
            raise HTTPError(409, "this id is already known with a different key")
        status = existing.get("status")
        if status == BLOCKED:
            raise HTTPError(403, "blocked")
        if status == CONNECTED:
            raise HTTPError(409, "already connected; the owner must remove the old pairing first")
        if len(self.peers.with_status(PENDING)) >= MAX_PENDING:
            raise HTTPError(429, "too many pending requests")
        self.peers.put(
            peer_id,
            {
                "name": str(card.get("name", peer_id))[:80],
                "url": url,
                "card": card,
                "fingerprint": fingerprint,  # verified when we call them back on approve
                "status": PENDING,
                "token_out": token,
                "note": str(body.get("note", ""))[:500],
                "requested_at": time.time(),
                "allowed": list(self.settings.default_allowed_skills),
            },
        )
        self.audit("connect_request", peer=peer_id, url=url)
        if self.settings.auto_accept:
            threading.Thread(target=self._auto_approve, args=(peer_id,), daemon=True).start()
        return {"status": PENDING, "id": self.settings.id}

    def _auto_approve(self, peer_id: str) -> None:
        time.sleep(0.2)  # let the requester finish recording its side
        try:
            approve(self.settings, self.peers, peer_id)
            self.audit("auto_approved", peer=peer_id)
        except MeshError as e:
            self.audit("auto_approve_failed", peer=peer_id, error=str(e))

    def on_accept(self, headers: Mapping[str, str], body: Json) -> Json:
        peer = self.authenticate(headers, status=OUTGOING)
        token = _require_token(body)
        card = body.get("card") or {}
        if card.get("fingerprint") != peer.get("fingerprint"):
            raise HTTPError(400, "card does not match the key pinned for this peer")
        self.peers.put(peer["id"], {"status": CONNECTED, "token_out": token, "card": card, "connected_at": time.time()})
        self.audit("connected", peer=peer["id"])
        return {"status": CONNECTED}

    def _authorize_skill(self, peer: Json, skill_id: Any) -> skills.Skill:
        sk = skills.REGISTRY.get(skill_id) if isinstance(skill_id, str) else None
        if not sk or not sk.public or not sk.available():
            raise HTTPError(404, f"no such skill: {skill_id}")
        allowed = peer.get("allowed", ["*"])
        if "*" not in allowed and sk.id not in allowed:
            raise HTTPError(403, f"peer not allowed to use {sk.id}")
        return sk

    def _store_task(self, task: Json) -> None:
        with self.tasks_lock:
            self.tasks[task["id"]] = task
            if len(self.tasks) > MAX_TASKS_KEPT:
                for old in sorted(self.tasks, key=lambda k: self.tasks[k]["created"])[:100]:
                    self.tasks.pop(old)

    def on_task(self, headers: Mapping[str, str], body: Json) -> Json:
        peer = self.authenticate(headers)
        sk = self._authorize_skill(peer, body.get("skill"))
        payload = body.get("input") or {}
        if not isinstance(payload, dict):
            raise HTTPError(400, "input must be an object")

        task: Json = {"id": uuid.uuid4().hex, "skill": sk.id, "status": "queued", "peer": peer["id"]}
        task["created"] = time.time()
        self._store_task(task)
        self.audit("task", peer=peer["id"], skill=sk.id, task=task["id"])
        done = threading.Event()

        def run() -> None:
            task["status"] = "running"
            try:
                task["result"] = sk.handler(payload)
                task["status"] = "completed"
            except Exception as e:  # a skill's failure is reported to the caller, not raised
                task["error"] = f"{type(e).__name__}: {e}"
                task["status"] = "failed"
            task["finished"] = time.time()
            done.set()

        self.pool.submit(run)
        try:
            wait = float(body.get("wait") or 0)
        except (TypeError, ValueError):
            wait = 0.0
        done.wait(timeout=max(0.0, min(wait, MAX_SERVER_WAIT)))
        return _public(task)

    def on_task_get(self, headers: Mapping[str, str], task_id: str) -> Json:
        peer = self.authenticate(headers)
        task = self.tasks.get(task_id)
        if not task or task["peer"] != peer["id"]:
            raise HTTPError(404, "no such task")
        return _public(task)


def _public(task: Json) -> Json:
    return {k: task[k] for k in TASK_FIELDS if k in task}


class _Handler(BaseHTTPRequestHandler):
    node: Node
    server_version = f"AgentMesh/{__version__}"
    timeout = SOCKET_TIMEOUT

    def log_message(self, format: str, *args: Any) -> None:  # stdlib signature
        """Silence per-request logging; the audit log records what matters."""

    def _send(self, code: int, data: Any) -> None:
        raw = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-AgentMesh-Protocol", PROTOCOL_VERSION)
        self.end_headers()
        self.wfile.write(raw)

    def _headers(self) -> dict[str, str]:
        return {k.lower(): v for k, v in self.headers.items()}

    def _body(self) -> Json:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise HTTPError(413, "body too large")
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            raise HTTPError(400, "invalid JSON") from None
        if not isinstance(data, dict):
            raise HTTPError(400, "body must be a JSON object")
        return data

    def _dispatch(self, fn: Callable[[], Json]) -> None:
        try:
            self._send(200, fn())
        except HTTPError as e:
            self._send(e.code, {"error": str(e)})
        except Exception as e:  # never leak a traceback to a remote caller
            self._send(500, {"error": f"internal error: {type(e).__name__}"})

    def do_GET(self) -> None:
        n = self.node
        if self.path == "/.well-known/agent.json":
            self._dispatch(lambda: agent_card(n.settings))
        elif self.path.startswith("/a2a/tasks/"):
            self._dispatch(lambda: n.on_task_get(self._headers(), self.path.rsplit("/", 1)[-1]))
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self) -> None:
        n = self.node
        routes: dict[str, Callable[[], Json]] = {
            "/a2a/connect": lambda: n.on_connect(self._body()),
            "/a2a/accept": lambda: n.on_accept(self._headers(), self._body()),
            "/a2a/tasks": lambda: n.on_task(self._headers(), self._body()),
        }
        route = routes.get(self.path)
        if route:
            self._dispatch(route)
        else:
            self._send(404, {"error": "not found"})
