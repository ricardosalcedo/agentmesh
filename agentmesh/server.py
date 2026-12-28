"""The node: an HTTP server that exposes this agent's skills to approved peers.

Routes
  GET  /.well-known/agent.json   public agent card (id, name, url, skills)
  POST /a2a/connect              ask to pair (unauthenticated; lands as "pending")
  POST /a2a/accept               the other side approved us (auth: our token)
  POST /a2a/tasks                run a skill           (auth: peer token)
  GET  /a2a/tasks/<id>           poll a task; ?wait=S&after=N holds the request until the
                                 task's progress passes N or it ends (auth: peer token)
  POST /a2a/tasks/<id>/cancel    cancel a task         (auth: peer token)
  POST /a2a/rotate               the peer rotated its key: follow its signed chain (auth: peer token)
  GET  /.well-known/agentmesh-rotation   this node's rotation chain, if it ever rotated (public)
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
from urllib.parse import parse_qs, urlsplit

from . import PROTOCOL_VERSION, __version__, discovery, identity, invites, rotation, skills
from .client import DONE, MAX_SERVER_WAIT, MeshError, agent_card, approve, clean_card, push_rotation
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
MAX_PENDING_PER_SOURCE = 10  # pending requests from one IP address
PENDING_TTL = 24 * 3600  # older unanswered requests no longer count toward the caps
MAX_CARD_BYTES = 16_000  # an agent card in a connect request, as JSON
CONNECT_RATE = 60  # connect requests per minute from one IP address (bursts of 30)
MAX_CONNECTIONS = 128  # connections handled at once; more are closed straight away
MAX_TASKS_KEPT = 500
MIN_TOKEN_LEN = 32
SOCKET_TIMEOUT = 30  # seconds; also bounds slow TLS handshakes (slowloris)
TASK_FIELDS = ("id", "skill", "status", "result", "error", "error_code", "progress", "progress_seq")
MAX_PROGRESS = 200  # characters of a progress line sent to the caller


class HTTPError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


class BoundedHTTPServer(ThreadingHTTPServer):
    """A threaded HTTP server with a cap on connections handled at once (the node's, and the
    MCP HTTP endpoint's). Connections over the cap are closed straight away."""

    max_connections: int | None = None  # None: MAX_CONNECTIONS, read when the server starts

    def __init__(self, *args: Any, **kwargs: Any):
        self.slots = threading.BoundedSemaphore(self.max_connections or MAX_CONNECTIONS)
        super().__init__(*args, **kwargs)

    def process_request(self, request: Any, client_address: Any) -> None:
        """One thread per connection, but never more than the cap at once."""
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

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


class _TLSServer(BoundedHTTPServer):
    """The node's server (TLS is set up on its socket by Node.serve)."""


def _require_token(body: Json) -> str:
    token = body.get("token")
    if not isinstance(token, str) or len(token) < MIN_TOKEN_LEN:
        raise HTTPError(400, f"a token of at least {MIN_TOKEN_LEN} characters is required")
    return token


class PeerLimiter:
    """Per-peer fairness: a token bucket (`rate` tasks per minute, bursts up to `rate / 6`)
    and a cap on tasks queued or running at once. 0 turns either check off."""

    def __init__(self, rate: int, max_in_flight: int, burst: float | None = None):
        self.rate, self.max_in_flight = rate, max_in_flight
        self.burst = burst or max(1.0, rate / 6)
        self.lock = threading.Lock()
        self.tokens: dict[str, tuple[float, float]] = {}  # peer -> (tokens, at)
        self.in_flight: dict[str, int] = {}

    def acquire(self, peer_id: str) -> None:
        """Count one task for this peer, or raise 429 saying which limit was hit."""
        with self.lock:
            if self.max_in_flight and self.in_flight.get(peer_id, 0) >= self.max_in_flight:
                raise HTTPError(429, f"too many tasks in flight (max {self.max_in_flight}); wait for results")
            if self.rate:
                now = time.monotonic()
                tokens, at = self.tokens.get(peer_id, (self.burst, now))
                tokens = min(self.burst, tokens + (now - at) * self.rate / 60)
                if tokens < 1:
                    raise HTTPError(429, f"rate limit: {self.rate} tasks per minute")
                self.tokens[peer_id] = (tokens - 1, now)
            self.in_flight[peer_id] = self.in_flight.get(peer_id, 0) + 1

    def release(self, peer_id: str) -> None:
        with self.lock:
            self.in_flight[peer_id] = max(0, self.in_flight.get(peer_id, 0) - 1)

    def rename(self, old_id: str, new_id: str) -> None:
        """A peer rotated its key: its budget and its tasks in flight move with it."""
        with self.lock:
            if old_id in self.tokens:
                self.tokens[new_id] = self.tokens.pop(old_id)
            if old_id in self.in_flight:
                self.in_flight[new_id] = self.in_flight.pop(old_id)


class Node:
    def __init__(self, settings: Settings, peers: PeerStore | None = None, workers: int = 4, slow_workers: int = 2):
        self.settings = settings
        self.peers = peers or PeerStore()
        self.tasks: dict[str, Json] = {}
        self.tasks_lock = threading.Lock()
        self.task_changed = threading.Condition(self.tasks_lock)  # progress or status moved
        # Two pools, so quick skills never queue behind a model or agent call that takes seconds.
        # The slow pool's size also caps how many agent/LLM runs peers can start at once.
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="skill")
        self.slow_pool = ThreadPoolExecutor(max_workers=slow_workers, thread_name_prefix="slow-skill")
        self.limiter = PeerLimiter(settings.rate_limit, settings.max_in_flight)
        self.connect_limiter = PeerLimiter(CONNECT_RATE, 0, burst=CONNECT_RATE / 2)  # keyed by IP
        self.stop_event = threading.Event()
        self.httpd: _TLSServer | None = None
        skills.AGENT_COMMAND[:] = settings.agent_command
        self.plugins = skills.load_plugins(home() / "skills")

    # ---- lifecycle -------------------------------------------------------

    def serve(self, *, block: bool = True) -> None:
        handler = type("BoundHandler", (_Handler,), {"node": self})
        try:
            self.httpd = _TLSServer((self.settings.host, self.settings.port), handler)
        except OSError as e:  # in use; Windows also reports a port held by another program as "forbidden"
            raise MeshError(
                f"can't listen on {self.settings.host}:{self.settings.port}: the port is in use or not allowed"
                f" ({e.strerror or e}); pick another with agentmesh init --port"
            ) from None
        # TLS only. The handshake runs on each connection's own thread (on first read),
        # so a slow or hostile client cannot stall the accept loop.
        tls = identity.server_context(self.settings.identity)
        self.httpd.socket = tls.wrap_socket(self.httpd.socket, server_side=True, do_handshake_on_connect=False)
        self.settings.port = self.httpd.server_address[1]  # resolves port 0 in tests
        if self.settings.discovery:
            discovery.start(lambda: agent_card(self.settings), self.stop_event)
        if rotation.load()["pending"]:
            threading.Thread(target=self._tell_peers_about_rotation, daemon=True).start()
        if block:
            self.httpd.serve_forever()
        else:
            threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def _tell_peers_about_rotation(self) -> None:
        """Our key was rotated and some peers haven't confirmed: tell them now and then
        every few minutes, until all have (peer_call also tells one just before calling it)."""
        while not self.stop_event.is_set():
            try:
                result = push_rotation(self.settings, self.peers)
            except Exception as e:  # keep trying; a bad moment must not kill the thread
                self.audit("rotate_push_error", error=type(e).__name__)
            else:
                for peer_id in result["told"]:
                    self.audit("rotate_told", peer=peer_id)
                if not result["pending"]:
                    return
            self.stop_event.wait(rotation.RESEND_EVERY)

    def shutdown(self) -> None:
        self.stop_event.set()
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
        for pool in (self.pool, self.slow_pool):
            pool.shutdown(wait=False, cancel_futures=True)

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

    def on_connect(self, body: Json, source: str = "") -> Json:
        """A pairing request. Anyone can send one, so everything is bounded: requests per
        minute and pending requests per IP address, pending requests overall (a request with
        an invite code skips those two, and a bad code is refused), and the card's size."""
        self._limit_connects(source)
        card = body.get("card") or {}
        if not isinstance(card, dict):
            raise HTTPError(400, "card must be an object")
        if len(json.dumps(card)) > MAX_CARD_BYTES:
            raise HTTPError(413, f"agent card too large (max {MAX_CARD_BYTES} bytes)")
        card = clean_card(card)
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
        if not body.get("invite"):
            self._check_pending_caps(source)
        invite = self._redeem_invite(body, peer_id, url)  # last, so a refused request never uses a code
        allowed = list(
            self.settings.default_allowed_skills
            if invite is None or invite.get("allowed") is None
            else invite["allowed"]
        )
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
                "source": source,
                "allowed": allowed,
                **({"invite": invite["id"]} if invite else {}),
            },
        )
        self.audit("connect_request", peer=peer_id, url=url, **({"invite": invite["id"]} if invite else {}))
        if invite or self.settings.auto_accept:
            threading.Thread(target=self._auto_approve, args=(peer_id,), daemon=True).start()
        return {"status": PENDING, "id": self.settings.id, "invite_accepted": invite is not None}

    def _limit_connects(self, source: str) -> None:
        if not source:
            return
        try:
            self.connect_limiter.acquire(source)
        except HTTPError:
            raise HTTPError(429, "too many connect requests from this address; try again in a minute") from None
        self.connect_limiter.release(source)  # only the rate counts here, not requests in flight

    def _check_pending_caps(self, source: str) -> None:
        recent = [
            p for p in self.peers.with_status(PENDING) if time.time() - float(p.get("requested_at", 0)) < PENDING_TTL
        ]
        if len(recent) >= MAX_PENDING:
            raise HTTPError(429, "too many pending requests")
        if source and sum(p.get("source") == source for p in recent) >= MAX_PENDING_PER_SOURCE:
            raise HTTPError(429, "too many pending requests from this address")

    def _redeem_invite(self, body: Json, peer_id: str, url: str) -> Json | None:
        """Use up the one-time invite code in a connect request, if it carries one."""
        if not body.get("invite"):
            return None
        try:
            return invites.InviteStore().redeem(str(body["invite"]), peer_id)
        except invites.InviteError as e:
            self.audit("invite_refused", peer=peer_id, url=url)
            raise HTTPError(403, str(e)) from None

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
        card = clean_card(body.get("card") or {})
        if card.get("fingerprint") != peer.get("fingerprint"):
            raise HTTPError(400, "card does not match the key pinned for this peer")
        self.peers.put(peer["id"], {"status": CONNECTED, "token_out": token, "card": card, "connected_at": time.time()})
        self.audit("connected", peer=peer["id"])
        return {"status": CONNECTED}

    def on_rotate(self, headers: Mapping[str, str], body: Json) -> Json:
        """A peer replaced its key. Follow its chain from the key we pinned, after checking
        every signature, and move its record (tokens and permissions too) to the new id."""
        peer = self.authenticate(headers)
        try:
            new_fp = rotation.follow(body.get("chain"), peer["fingerprint"])
        except rotation.RotationError as e:
            raise HTTPError(400, str(e)) from None
        if identity.fingerprints_match(new_fp, peer["fingerprint"]):
            return {"id": peer["id"], "fingerprint": new_fp}
        old_id, new_id = peer["id"], identity.node_id(new_fp)
        card = {**peer.get("card", {}), "id": new_id, "fingerprint": new_fp}
        self.peers.rename(old_id, new_id, fingerprint=new_fp, card=card)
        with self.tasks_lock:
            for task in self.tasks.values():
                if task.get("peer") == old_id:
                    task["peer"] = new_id  # its unfinished tasks stay its own
        self.limiter.rename(old_id, new_id)
        self.audit("rotate", peer=old_id, new_id=new_id)
        return {"id": new_id, "fingerprint": new_fp}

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

        self.limiter.acquire(peer["id"])
        task: Json = {"id": uuid.uuid4().hex, "skill": sk.id, "status": "queued", "peer": peer["id"]}
        task.update(created=time.time(), progress_seq=0, cancel=threading.Event())
        problems = skills.check_input(sk.input_schema, payload)
        if problems:  # fail before anything runs, and say what to fix
            self.limiter.release(peer["id"])
            return self._reject(task, sk, problems)
        self._store_task(task)
        self.audit("task", peer=peer["id"], skill=sk.id, task=task["id"])
        control = _TaskControl(self, task)

        def run() -> None:
            try:
                if self._start(task):
                    try:
                        outcome: Json = {"result": skills.run_with(control, sk.handler, payload), "status": "completed"}
                    except Exception as e:  # a skill's failure is reported to the caller, not raised
                        outcome = {"error": f"{type(e).__name__}: {e}", "status": "failed"}
                        outcome["error_code"] = skills.error_code(e)
                    self._finish(task, outcome)
            finally:
                self.limiter.release(peer["id"])

        task["future"] = (self.slow_pool if sk.slow else self.pool).submit(run)
        return self._wait(task, _seconds(body.get("wait")), after=None)

    def _reject(self, task: Json, sk: skills.Skill, problems: list[str]) -> Json:
        """A task whose input doesn't fit the skill's declared fields: failed at once, never run."""
        task.update(status="failed", error_code=skills.BAD_INPUT, finished=time.time())
        takes = skills.describe_fields(sk.input_schema)
        task["error"] = f"bad input for {sk.id}: {'; '.join(problems)}. It takes: {takes}"
        self._store_task(task)
        self.audit("task_rejected", peer=task["peer"], skill=sk.id, task=task["id"])
        return _public(task)

    def on_task_get(self, headers: Mapping[str, str], task_id: str, query: Mapping[str, str]) -> Json:
        task = self._own_task(headers, task_id)
        after = _int(query.get("after"))
        return self._wait(task, _seconds(query.get("wait")), after=after)

    def on_task_cancel(self, headers: Mapping[str, str], task_id: str) -> Json:
        """Stop a task. Queued: it never runs. Running: the skill is told (skills.cancelled())
        and its result is discarded; agent.ask stops the agent process."""
        task = self._own_task(headers, task_id)
        if task["status"] in DONE:
            return _public(task)
        with self.task_changed:  # atomic with _start(): the task is either running or never will be
            task["cancel"].set()
            task.update(status="cancelled", error="cancelled by the caller", finished=time.time())
            task["error_code"] = skills.CANCELLED
            self.task_changed.notify_all()
        if task["future"].cancel():  # never started: run() won't run, so free its slot here
            self.limiter.release(task["peer"])
        self.audit("cancel", peer=task["peer"], task=task_id)
        return _public(task)

    def _own_task(self, headers: Mapping[str, str], task_id: str) -> Json:
        peer = self.authenticate(headers)
        task = self.tasks.get(task_id)
        if not task or task["peer"] != peer["id"]:
            raise HTTPError(404, "no such task")
        return task

    def _start(self, task: Json) -> bool:
        """Mark the task running, unless it was cancelled first (atomic with on_task_cancel)."""
        with self.task_changed:
            if task["cancel"].is_set():
                return False
            task["status"] = "running"
            self.task_changed.notify_all()
            return True

    def _finish(self, task: Json, outcome: Json) -> None:
        """Record the result, unless the task was cancelled meanwhile (it stays "cancelled")."""
        with self.task_changed:
            if not task["cancel"].is_set():
                task.update(outcome, finished=time.time())
                self.task_changed.notify_all()

    def _update(self, task: Json, **fields: Any) -> None:
        with self.task_changed:
            task.update(fields)
            self.task_changed.notify_all()

    def _wait(self, task: Json, seconds: float, *, after: int | None) -> Json:
        """Hold the request until the task ends, or (with `after`) reports newer progress."""

        def moved() -> bool:
            return task["status"] in DONE or (after is not None and task["progress_seq"] > after)

        with self.task_changed:
            self.task_changed.wait_for(moved, timeout=seconds)
            return _public(task)


class _TaskControl(skills.TaskControl):
    def __init__(self, node: Node, task: Json):
        self.node, self.task = node, task

    def progress(self, message: str) -> None:
        if self.task["status"] not in DONE:
            seq = self.task["progress_seq"] + 1
            self.node._update(self.task, progress=message[:MAX_PROGRESS], progress_seq=seq)

    def cancelled(self) -> bool:
        return bool(self.task["cancel"].is_set())


def _seconds(value: Any) -> float:
    try:
        return max(0.0, min(float(value or 0), MAX_SERVER_WAIT))
    except (TypeError, ValueError):
        return 0.0


def _int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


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
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise HTTPError(400, "bad Content-Length") from None
        if length < 0:  # read(-1) would read until the client hangs up, with no limit
            raise HTTPError(400, "bad Content-Length")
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
        url = urlsplit(self.path)
        parts = url.path.split("/")  # "", "a2a", "tasks", "<id>"
        if url.path == "/.well-known/agent.json":
            self._dispatch(lambda: agent_card(n.settings))
        elif url.path == "/.well-known/agentmesh-rotation":
            chain = rotation.public()
            if chain:
                self._send(200, chain)
            else:
                self._send(404, {"error": "this node never rotated its key"})
        elif len(parts) == 4 and parts[1:3] == ["a2a", "tasks"]:
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            self._dispatch(lambda: n.on_task_get(self._headers(), parts[3], query))
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self) -> None:
        n = self.node
        routes: dict[str, Callable[[], Json]] = {
            "/a2a/connect": lambda: n.on_connect(self._body(), str(self.client_address[0])),
            "/a2a/accept": lambda: n.on_accept(self._headers(), self._body()),
            "/a2a/tasks": lambda: n.on_task(self._headers(), self._body()),
            "/a2a/rotate": lambda: n.on_rotate(self._headers(), self._body()),
        }
        parts = self.path.split("/")  # "", "a2a", "tasks", "<id>", "cancel"
        route = routes.get(self.path)
        if route:
            self._dispatch(route)
        elif len(parts) == 5 and parts[1:3] == ["a2a", "tasks"] and parts[4] == "cancel":
            self._dispatch(lambda: n.on_task_cancel(self._headers(), parts[3]))
        else:
            self._send(404, {"error": "not found"})
