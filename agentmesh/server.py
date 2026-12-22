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
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from . import PROTOCOL_VERSION, __version__
from . import discovery, skills
from .client import MeshError, agent_card, approve
from .config import BLOCKED, CONNECTED, OUTGOING, PENDING, PeerStore, Settings, home

MAX_BODY = 1_000_000
MAX_PENDING = 50
MAX_TASKS_KEPT = 500


class HTTPError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


class Node:
    def __init__(self, settings: Settings, peers: PeerStore | None = None, workers: int = 4):
        self.settings = settings
        self.peers = peers or PeerStore()
        self.tasks: dict[str, dict] = {}
        self.tasks_lock = threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=workers)
        self.stop_event = threading.Event()
        self.httpd: ThreadingHTTPServer | None = None
        skills.AGENT_COMMAND[:] = settings.agent_command
        self.plugins = skills.load_plugins(home() / "skills")

    # ---- lifecycle -------------------------------------------------------

    def serve(self, block: bool = True) -> None:
        node = self

        class Handler(_Handler):
            pass
        Handler.node = node

        self.httpd = ThreadingHTTPServer((self.settings.host, self.settings.port), Handler)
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
        with open(home() / "audit.log", "a") as f:
            f.write(line + "\n")

    # ---- auth ------------------------------------------------------------

    def authenticate(self, headers, *, status: str = CONNECTED) -> dict:
        peer_id = headers.get("X-Agent-Id", "")
        auth = headers.get("Authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else ""
        peer = self.peers.get(peer_id) if peer_id else None
        if not peer or not token or not hmac.compare_digest(token, peer.get("token_in", "")):
            raise HTTPError(401, "unknown peer or bad token")
        if peer.get("status") != status:
            raise HTTPError(403, f"peer is {peer.get('status')}")
        return peer

    # ---- handlers --------------------------------------------------------

    def on_connect(self, body: dict) -> dict:
        card, token = body.get("card") or {}, body.get("token")
        peer_id, url = card.get("id"), card.get("url")
        if not (isinstance(peer_id, str) and isinstance(url, str) and isinstance(token, str) and len(token) >= 32):
            raise HTTPError(400, "card.id, card.url and a token are required")
        existing = self.peers.get(peer_id)
        if existing and existing.get("status") == BLOCKED:
            raise HTTPError(403, "blocked")
        if existing and existing.get("status") == CONNECTED:
            raise HTTPError(409, "already connected; the owner must remove the old pairing first")
        if sum(p.get("status") == PENDING for p in self.peers.all().values()) >= MAX_PENDING:
            raise HTTPError(429, "too many pending requests")
        self.peers.put(peer_id, {
            "name": str(card.get("name", peer_id))[:80], "url": url.rstrip("/"), "card": card,
            "status": PENDING, "token_out": token, "note": str(body.get("note", ""))[:500],
            "requested_at": time.time(), "allowed": list(self.settings.default_allowed_skills),
        })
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

    def on_accept(self, headers, body: dict) -> dict:
        peer = self.authenticate(headers, status=OUTGOING)
        token = body.get("token")
        if not isinstance(token, str) or len(token) < 32:
            raise HTTPError(400, "token required")
        self.peers.put(peer["id"], {"status": CONNECTED, "token_out": token,
                                    "card": body.get("card", peer.get("card")), "connected_at": time.time()})
        self.audit("connected", peer=peer["id"])
        return {"status": CONNECTED}

    def on_task(self, headers, body: dict) -> dict:
        peer = self.authenticate(headers)
        skill_id = body.get("skill")
        sk = skills.REGISTRY.get(skill_id)
        if not sk or not sk.public or not sk.available():
            raise HTTPError(404, f"no such skill: {skill_id}")
        allowed = peer.get("allowed", ["*"])
        if "*" not in allowed and skill_id not in allowed:
            raise HTTPError(403, f"peer not allowed to use {skill_id}")
        payload = body.get("input") or {}
        if not isinstance(payload, dict):
            raise HTTPError(400, "input must be an object")

        task = {"id": uuid.uuid4().hex, "skill": skill_id, "status": "queued",
                "peer": peer["id"], "created": time.time()}
        done = threading.Event()
        with self.tasks_lock:
            self.tasks[task["id"]] = task
            if len(self.tasks) > MAX_TASKS_KEPT:
                for old in sorted(self.tasks, key=lambda k: self.tasks[k]["created"])[:100]:
                    self.tasks.pop(old)
        self.audit("task", peer=peer["id"], skill=skill_id, task=task["id"])

        def run():
            task["status"] = "running"
            try:
                task["result"] = sk.handler(payload)
                task["status"] = "completed"
            except Exception as e:  # report skill failures to the caller
                task["error"] = f"{type(e).__name__}: {e}"
                task["status"] = "failed"
            task["finished"] = time.time()
            done.set()

        self.pool.submit(run)
        done.wait(timeout=max(0.0, min(float(body.get("wait", 0) or 0), 25.0)))
        return self._public(task)

    def on_task_get(self, headers, task_id: str) -> dict:
        peer = self.authenticate(headers)
        task = self.tasks.get(task_id)
        if not task or task["peer"] != peer["id"]:
            raise HTTPError(404, "no such task")
        return self._public(task)

    @staticmethod
    def _public(task: dict) -> dict:
        return {k: task[k] for k in ("id", "skill", "status", "result", "error") if k in task}


class _Handler(BaseHTTPRequestHandler):
    node: Node
    server_version = f"AgentMesh/{__version__}"

    def log_message(self, fmt, *args):  # keep stdout quiet; we have the audit log
        pass

    def _send(self, code: int, data: Any) -> None:
        raw = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-AgentMesh-Protocol", PROTOCOL_VERSION)
        self.end_headers()
        self.wfile.write(raw)

    def _body(self) -> dict:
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

    def _dispatch(self, fn) -> None:
        try:
            self._send(200, fn())
        except HTTPError as e:
            self._send(e.code, {"error": str(e)})
        except Exception as e:
            self._send(500, {"error": f"internal error: {type(e).__name__}"})

    def do_GET(self):
        n = self.node
        if self.path == "/.well-known/agent.json":
            self._dispatch(lambda: agent_card(n.settings))
        elif self.path.startswith("/a2a/tasks/"):
            self._dispatch(lambda: n.on_task_get(self.headers, self.path.rsplit("/", 1)[-1]))
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        n = self.node
        routes = {
            "/a2a/connect": lambda: n.on_connect(self._body()),
            "/a2a/accept": lambda: n.on_accept(self.headers, self._body()),
            "/a2a/tasks": lambda: n.on_task(self.headers, self._body()),
        }
        if self.path in routes:
            self._dispatch(routes[self.path])
        else:
            self._send(404, {"error": "not found"})
