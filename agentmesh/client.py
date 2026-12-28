"""Outbound calls: pairing with peers and sending them task requests."""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import ssl
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException, HTTPSConnection
from typing import Any
from urllib.parse import urlsplit

from . import PROTOCOL_VERSION, rotation, skills
from .config import (
    CONNECTED,
    OUTGOING,
    PENDING,
    InvalidURLError,
    Json,
    PeerStore,
    Settings,
    check_url,
    file_lock,
    home,
    new_token,
)
from .identity import (
    IdentityError,
    client_context,
    create_at,
    display_fingerprint,
    fingerprint_of_cert,
    fingerprints_match,
    node_id,
    normalize_fingerprint,
)
from .skills import public_skills

MAX_SERVER_WAIT = 25  # seconds a node will hold a task request open
FAILURE_COOLDOWN = 30.0  # seconds a peer that just failed is tried after the others
CONNECT_TIMEOUT = 5.0  # seconds for TCP connect + TLS handshake; a peer that is asleep fails fast
CARD_TTL = 60.0  # seconds a peer's agent card is reused before it is fetched again
CARD_TIMEOUT = 5.0

# When it last failed, per peer id. Lives as long as the process (e.g. `agentmesh mcp`).
_failed_at: dict[str, float] = {}
_failed_lock = threading.Lock()
_shuffle = secrets.SystemRandom().shuffle


class MeshError(RuntimeError):
    pass


class KeyMismatchError(MeshError):
    """The peer presented a different key than the one we pinned: possible interception."""


def _checked(url: str) -> str:
    try:
        return check_url(url)
    except InvalidURLError as e:
        raise MeshError(str(e)) from None


def _error_detail(raw: bytes, default: str) -> str:
    try:
        return str(json.loads(raw).get("error", default))
    except (ValueError, AttributeError):
        return default


def _request(
    method: str, url: str, body: Any, *, pin: str | None, token: str | None, agent_id: str | None, timeout: float
) -> tuple[Any, str]:
    """One JSON request over TLS 1.3. Returns (response, fingerprint the server presented).

    When `pin` is given, the server's key is checked against it right after the TLS
    handshake, before any request bytes (and so any token) are sent.
    """
    parts = urlsplit(_checked(url))
    conn = HTTPSConnection(
        parts.hostname or "", parts.port or 443, timeout=min(timeout, CONNECT_TIMEOUT), context=client_context()
    )
    try:
        conn.connect()  # TCP + TLS handshake, bounded by CONNECT_TIMEOUT
        conn.sock.settimeout(timeout)  # the response may legitimately take longer (long-poll)
        der = conn.sock.getpeercert(binary_form=True) if isinstance(conn.sock, ssl.SSLSocket) else None
        if not der:
            raise MeshError(f"{url}: server presented no certificate")
        observed = fingerprint_of_cert(der)
        if pin is not None and not fingerprints_match(observed, pin):
            raise KeyMismatchError(
                f"{url}: the node's key changed. Expected {display_fingerprint(pin)}, "
                f"got {display_fingerprint(observed)}. Someone may be intercepting the connection; "
                "nothing was sent. If the owner really replaced the key, remove and re-pair the peer."
            )
        headers = {"Content-Type": "application/json", "X-AgentMesh-Protocol": PROTOCOL_VERSION}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if agent_id:
            headers["X-Agent-Id"] = agent_id
        data = None if body is None else json.dumps(body).encode()
        conn.request(method, (parts.path or "/") + (f"?{parts.query}" if parts.query else ""), data, headers)
        resp = conn.getresponse()
        raw = resp.read(MAX_RESPONSE + 1)
        if len(raw) > MAX_RESPONSE:
            raise MeshError(f"{url}: response larger than {MAX_RESPONSE} bytes")
        if resp.status >= 400:
            raise MeshError(f"{url}: {resp.status} {_error_detail(raw, resp.reason)}")
        return json.loads(raw or b"null"), observed
    except (OSError, HTTPException, ValueError) as e:
        raise MeshError(f"{url}: {e}") from None
    finally:
        conn.close()


def http(
    method: str,
    url: str,
    body: Any = None,
    *,
    pin: str,
    token: str | None = None,
    agent_id: str | None = None,
    timeout: float = 30,
) -> Any:
    """JSON request to a node whose key fingerprint we already know. Raises MeshError on any failure."""
    if not pin:
        raise MeshError("refusing to call a node without a pinned key fingerprint")
    return _request(method, url, body, pin=pin, token=token, agent_id=agent_id, timeout=timeout)[0]


def agent_card(settings: Settings) -> Json:
    return {
        "protocol": PROTOCOL_VERSION,
        "id": settings.id,
        "name": settings.name,
        "url": settings.url,
        "fingerprint": settings.fingerprint,
        "skills": [s.card() for s in public_skills()],
    }


MAX_RESPONSE = 8_000_000  # bytes; a peer's answer is read no further than this
MAX_SKILLS = 100
_CARD_FIELDS = {"protocol": 40, "id": 80, "name": 80, "url": 512, "fingerprint": 128}


def clean_card(card: Any) -> Json:
    """Keep only the agent-card fields AgentMesh uses, each cut to a sane size. Cards come
    from other machines and are stored in peers.json and shown to models and people."""
    if not isinstance(card, dict):
        return {}
    out: Json = {k: str(card[k])[:limit] for k, limit in _CARD_FIELDS.items() if card.get(k) is not None}
    skills = card.get("skills")
    out["skills"] = [
        {
            "id": s["id"][:100],
            "description": str(s.get("description", ""))[:500],
            "input": s["input"] if isinstance(s.get("input"), dict) and len(json.dumps(s["input"])) <= 2000 else {},
        }
        for s in (skills if isinstance(skills, list) else [])[:MAX_SKILLS]
        if isinstance(s, dict) and isinstance(s.get("id"), str)
    ]
    return out


def fetch_card(url: str, pin: str | None = None, timeout: float = 10) -> Json:
    """Fetch and verify a node's agent card.

    With `pin=None` this is trust-on-first-use: whatever key the node presents is
    returned in the card for the caller to record. Either way the card must match
    the TLS key: its fingerprint field, and the id derived from it.
    """
    card, observed = _request(
        "GET", url.rstrip("/") + "/.well-known/agent.json", None, pin=pin, token=None, agent_id=None, timeout=timeout
    )
    if not isinstance(card, dict):
        raise MeshError(f"{url}: not an agent card")
    if card.get("fingerprint") != observed or card.get("id") != node_id(observed):
        raise MeshError(f"{url}: agent card does not match the node's TLS key")
    return clean_card(card)


def peer_call(settings: Settings, peer: Json, method: str, path: str, body: Any = None) -> Any:
    """Authenticated request to a paired peer, pinned to its key.

    Key rotation is handled on both sides: if we rotated and this peer hasn't been told
    yet, it is told first; if the peer rotated, its signed rotation chain is checked and
    followed instead of failing with a key mismatch."""
    if not peer.get("fingerprint"):
        raise MeshError(f"peer {peer['id']} has no pinned key (paired before v0.2): remove it and pair again")
    if peer["id"] in rotation.load()["pending"]:
        with contextlib.suppress(MeshError):
            push_rotation(settings, PeerStore(), only=peer["id"])

    def call() -> Any:
        return http(
            method, peer["url"] + path, body, pin=peer["fingerprint"], token=peer["token_out"], agent_id=settings.id
        )

    try:
        return call()
    except KeyMismatchError:
        if not follow_rotation(peer):
            raise
    return call()  # pinned to the key the peer rotated to


# ---- key rotation -----------------------------------------------------------


def node_running(settings: Settings) -> bool:
    """True if this node answers on its port with its own key."""
    for url in (f"https://127.0.0.1:{settings.port}", settings.url):
        try:
            card = fetch_card(url, pin=settings.fingerprint)
        except MeshError:
            continue
        if card.get("id") == settings.id:
            return True
    return False


def rotate_key(settings: Settings, peers: PeerStore) -> Json:
    """Replace this node's key with a new one that peers can follow without re-pairing.

    The node must be stopped: it loads its TLS key once at start. Returns
    {"old", "new", "told", "pending"} with fingerprints and peer ids."""
    if node_running(settings):
        raise MeshError("stop the node first (it serves its key until it restarts), then run rotate-key again")
    old = settings.identity
    base = home()
    new_key, new_cert = base / "node.key.new", base / "node.crt.new"
    new_fp = create_at(new_key, new_cert)
    with file_lock(base / rotation.ROTATION_FILE):
        record = rotation.load(base)
        record["chain"].append(rotation.make_statement(old.key_path, new_fp))
        for p in peers.connected():
            record["pending"].setdefault(p["id"], old.fingerprint)  # what each peer pins now
        rotation.save(record, base)  # the signed statement is on disk before the old key goes
    os.replace(new_key, old.key_path)
    os.replace(new_cert, old.cert_path)
    result = push_rotation(settings, peers)
    return {"old": old.fingerprint, "new": new_fp, **result}


def push_rotation(settings: Settings, peers: PeerStore, only: str | None = None) -> Json:
    """Tell peers that still pin an old key of ours about the rotation chain.
    Returns {"told": [peer ids], "pending": {peer id: error}}."""
    base = home()
    record = rotation.load(base)
    told: list[str] = []
    failed: dict[str, str] = {}
    for peer_id, known in record["pending"].items():
        if only and peer_id != only:
            continue
        peer = peers.get(peer_id)
        if not peer or peer.get("status") != CONNECTED:
            told.append(peer_id)  # removed or blocked since: nobody left to tell
            continue
        body = {"chain": record["chain"]}
        args = {"pin": peer["fingerprint"], "token": peer.get("token_out")}
        try:
            try:
                http("POST", peer["url"] + "/a2a/rotate", body, agent_id=node_id(known), **args)
            except MeshError as e:
                if " 401 " not in str(e):
                    raise
                # The peer may have followed the chain itself already and know our new id.
                http("POST", peer["url"] + "/a2a/rotate", body, agent_id=settings.id, **args)
        except MeshError as e:
            failed[peer_id] = str(e)
            continue
        told.append(peer_id)
    if told:
        with file_lock(base / rotation.ROTATION_FILE):
            latest = rotation.load(base)
            for peer_id in told:
                latest["pending"].pop(peer_id, None)
            rotation.save(latest, base)
    return {"told": told, "pending": failed}


def follow_rotation(peer: Json) -> bool:
    """The peer presented a different key. If it publishes a rotation chain signed by the
    key we pinned and ending at the key it presents now, re-pin it (updating `peer` in
    place and in the store) and return True. Anything else: False, and the caller reports
    the mismatch."""
    try:
        published, observed = _request(
            "GET",
            peer["url"] + "/.well-known/agentmesh-rotation",
            None,
            pin=None,
            token=None,
            agent_id=None,
            timeout=CARD_TIMEOUT,
        )
        new_fp = rotation.follow(published.get("chain") if isinstance(published, dict) else None, peer["fingerprint"])
    except (MeshError, rotation.RotationError):
        return False
    if not fingerprints_match(new_fp, observed) or fingerprints_match(new_fp, peer["fingerprint"]):
        return False
    new_id = node_id(new_fp)
    card = {**peer.get("card", {}), "id": new_id, "fingerprint": new_fp}
    store = PeerStore()
    try:
        store.rename(peer["id"], new_id, fingerprint=new_fp, card=card)
    except KeyError:
        # Gone from the store: the peer's own rotation notice (pushed to our node) may have
        # moved the record a moment ago. That is the same move, already done.
        moved = store.get(new_id)
        if not moved or not fingerprints_match(moved.get("fingerprint", ""), new_fp):
            return False
    with _failed_lock:
        _failed_at.pop(peer["id"], None)
    peer.update(id=new_id, fingerprint=new_fp, card=card)
    return True


# ---- pairing ---------------------------------------------------------------


def request_connection(
    settings: Settings,
    peers: PeerStore,
    url: str,
    *,
    note: str = "",
    fingerprint: str | None = None,
    invite: str | None = None,
) -> Json:
    """Ask the node at `url` to pair with us. They must approve, unless they auto-accept or
    `invite` is a valid one-time code from them (see invites.py).

    Pass the `fingerprint` the other owner gave you to rule out interception on first
    contact; without it, the key seen now is trusted and pinned (like SSH).
    """
    url = _checked(url)
    try:
        expected = normalize_fingerprint(fingerprint) if fingerprint else None
    except IdentityError as e:
        raise MeshError(str(e)) from None
    card = fetch_card(url, pin=expected)
    if card["id"] == settings.id:
        raise MeshError("that is this node")
    token_in = new_token()  # what they will present when calling us
    known_before = peers.get(card["id"]) is not None
    peers.put(
        card["id"],
        {
            "name": card["name"],
            "url": url,
            "card": card,
            "fingerprint": card["fingerprint"],
            "verified": expected is not None,
            "status": OUTGOING,
            "token_in": token_in,
            "allowed": list(settings.default_allowed_skills),
        },
    )
    connect_body: Json = {"card": agent_card(settings), "token": token_in, "note": note}
    if invite:
        connect_body["invite"] = invite
    try:
        reply = http("POST", url + "/a2a/connect", connect_body, pin=card["fingerprint"])
    except MeshError:
        if invite and not known_before:  # refused: keep no half-made pairing behind
            peers.remove(card["id"])
        raise
    record = peers.get(card["id"]) or {}
    if isinstance(reply, dict) and reply.get("invite_accepted"):
        record = {**record, "invite_accepted": True}
    return record


def approve(settings: Settings, peers: PeerStore, peer_id: str) -> Json:
    """Approve a pending request: mint our token for them and hand it over."""
    peer = peers.get(peer_id)
    if not peer or peer.get("status") != PENDING:
        raise MeshError(f"no pending request from {peer_id}")
    token_in = new_token()
    peer_call(settings, peer, "POST", "/a2a/accept", {"card": agent_card(settings), "token": token_in})
    return peers.put(peer_id, {"status": CONNECTED, "token_in": token_in, "connected_at": time.time()})


# ---- tasks -----------------------------------------------------------------


POLL_SLICE = 2.0  # seconds each long-poll may wait; also bounds how fast a cancel takes effect
DONE = frozenset({"completed", "failed", "cancelled"})
OnUpdate = Callable[[Json], None]


def send_task(
    settings: Settings,
    peer: Json,
    skill_id: str,
    payload: Json,
    wait: float = 60,
    *,
    on_update: OnUpdate | None = None,
    cancel: threading.Event | None = None,
) -> Json:
    """Send a task and follow it for up to `wait` seconds (see follow_task)."""
    if peer.get("status") != CONNECTED:
        raise MeshError(f"peer {peer['id']} is {peer.get('status')}, not connected")
    started = time.monotonic()  # `wait` covers the whole exchange, the first request included
    body = {"skill": skill_id, "input": payload, "wait": min(wait, POLL_SLICE)}
    task: Json = peer_call(settings, peer, "POST", "/a2a/tasks", body)
    remaining = wait - (time.monotonic() - started)
    return follow_task(settings, peer, task, remaining, on_update=on_update, cancel=cancel)


def follow_task(
    settings: Settings,
    peer: Json,
    task: Json,
    wait: float,
    *,
    on_update: OnUpdate | None = None,
    cancel: threading.Event | None = None,
) -> Json:
    """Long-poll a task until it ends or `wait` seconds pass, calling `on_update` with each new
    status or progress line. Setting `cancel` cancels the task on the peer (within POLL_SLICE)."""
    deadline = time.monotonic() + wait
    last: tuple[Any, Any] = (None, None)
    while True:
        task["peer"] = peer["id"]
        if on_update and (task.get("status"), task.get("progress_seq")) != last:
            last = (task.get("status"), task.get("progress_seq"))
            on_update(task)
        remaining = deadline - time.monotonic()
        if task.get("status") in DONE or remaining <= 0:
            return task
        if cancel is not None and cancel.is_set():
            task = cancel_task(settings, peer, task["id"])
            continue
        path = f"/a2a/tasks/{task['id']}"
        if "progress_seq" in task:  # 0.4+: the peer holds the request until something changes
            path += f"?wait={min(POLL_SLICE, remaining):.1f}&after={task['progress_seq']}"
        else:  # an older peer answers at once: pace the polling
            time.sleep(min(0.5, remaining))
        task = peer_call(settings, peer, "GET", path)


def cancel_task(settings: Settings, peer: Json, task_id: str) -> Json:
    """Cancel a task on a peer. Returns the task (status "cancelled", or how it already ended)."""
    try:
        task: Json = peer_call(settings, peer, "POST", f"/a2a/tasks/{task_id}/cancel")
    except MeshError as e:
        if "404 not found" in str(e):
            raise MeshError(f"{peer['id']} runs an AgentMesh version without cancellation (before 0.4)") from None
        raise
    task["peer"] = peer["id"]
    return task


def get_task(
    settings: Settings,
    peers: PeerStore,
    peer_id: str,
    task_id: str,
    wait: float = 0,
    *,
    on_update: OnUpdate | None = None,
    cancel: threading.Event | None = None,
) -> Json:
    """Check on a task sent earlier, following it for up to `wait` seconds."""
    peer = peers.get(peer_id)
    if not peer:
        raise MeshError(f"unknown peer {peer_id}")
    started = time.monotonic()
    task: Json = peer_call(settings, peer, "GET", f"/a2a/tasks/{task_id}")
    return follow_task(settings, peer, task, wait - (time.monotonic() - started), on_update=on_update, cancel=cancel)


def peers_with_skill(peers: PeerStore, skill_id: str) -> list[Json]:
    return [p for p in peers.connected() if any(s["id"] == skill_id for s in p.get("card", {}).get("skills", []))]


def ask(
    settings: Settings,
    peers: PeerStore,
    skill_id: str,
    payload: Json,
    *,
    peer_id: str | None = None,
    wait: float = 60,
    on_update: OnUpdate | None = None,
    cancel: threading.Event | None = None,
) -> Json:
    """Route a task to a specific peer, or to the first connected peer offering the skill.

    A task still running when `wait` ends is returned as is (status "queued" or "running"),
    so the caller can follow it later with get_task or stop it with cancel_task."""
    if peer_id:
        peer = peers.get(peer_id)
        if not peer:
            raise MeshError(f"unknown peer {peer_id}")
        candidates = [peer]
    else:
        refresh_cards(peers)
        candidates = peers_with_skill(peers, skill_id)
        if not candidates:  # maybe a peer added the skill since we cached its card
            refresh_cards(peers, max_age=0)
            candidates = peers_with_skill(peers, skill_id)
        if not candidates:
            raise MeshError(f"no connected peer offers '{skill_id}'")
    errors = []
    for peer in route_order(candidates):
        try:
            result = send_task(settings, peer, skill_id, payload, wait, on_update=on_update, cancel=cancel)
        except MeshError as e:
            _note(peer["id"], ok=False)
            errors.append(str(e))
            continue
        _note(peer["id"], ok=result["status"] != "failed")
        if _final(result, peer_id, cancel):
            return result
        errors.append(f"{peer['id']}: {result.get('error')}")
    raise MeshError("all candidates failed: " + "; ".join(errors))


def _final(result: Json, peer_id: str | None, cancel: threading.Event | None) -> bool:
    """Whether a task's answer ends ask(). Completed, cancelled or still running: there is no
    reason to try another peer. Nor when the input was refused (bad_input): another peer would
    refuse it too, and should not receive it."""
    if result["status"] != "failed" or peer_id or (cancel is not None and cancel.is_set()):
        return True
    return result.get("error_code") == skills.BAD_INPUT


def route_order(candidates: list[Json]) -> list[Json]:
    """Spread load: a random order, with peers that failed in the last FAILURE_COOLDOWN seconds last.

    Without this, every caller tries peers in the order they were paired, so the oldest
    peer offering a skill gets nearly all of the work.
    """
    order = list(candidates)
    _shuffle(order)
    now = time.time()
    with _failed_lock:
        recent = {pid for pid, at in _failed_at.items() if now - at < FAILURE_COOLDOWN}
    order.sort(key=lambda p: p["id"] in recent)  # stable sort keeps the shuffle within each group
    return order


def _note(peer_id: str, *, ok: bool) -> None:
    with _failed_lock:
        if ok:
            _failed_at.pop(peer_id, None)
        else:
            _failed_at[peer_id] = time.time()


def refresh_cards(peers: PeerStore, max_age: float = CARD_TTL) -> None:
    """Re-read connected peers' agent cards, so we know their current skills.

    Only cards older than `max_age` seconds are fetched, all at once, each bounded by
    CARD_TIMEOUT. A peer that doesn't answer keeps its last card and is not asked
    again until `max_age` passes; routing then fails over past it.
    """
    now = time.time()
    stale = [
        p
        for p in peers.connected()
        if p.get("fingerprint")  # paired before keys existed; peer_call explains how to fix it
        and now - float(p.get("card_checked", 0)) >= max_age
    ]
    if not stale:
        return
    with ThreadPoolExecutor(max_workers=min(8, len(stale))) as pool:
        list(pool.map(lambda p: _refresh_card(peers, p), stale))


def _refresh_card(peers: PeerStore, peer: Json) -> None:
    update: Json = {"card_checked": time.time()}
    with contextlib.suppress(MeshError):
        try:
            update["card"] = fetch_card(peer["url"], pin=peer["fingerprint"], timeout=CARD_TIMEOUT)
        except KeyMismatchError:
            if not follow_rotation(peer):  # re-pins `peer` (and its id) when the rotation checks out
                raise
            update["card"] = fetch_card(peer["url"], pin=peer["fingerprint"], timeout=CARD_TIMEOUT)
        update["last_seen"] = update["card_checked"]
    peers.put(peer["id"], update)
