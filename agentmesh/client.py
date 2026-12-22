"""Outbound calls: pairing with peers and sending them task requests."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any

from . import PROTOCOL_VERSION
from .config import CONNECTED, OUTGOING, PENDING, PeerStore, Settings, new_token
from .skills import public_skills


class MeshError(RuntimeError):
    pass


def http(method: str, url: str, body: Any = None, token: str | None = None,
         agent_id: str | None = None, timeout: float = 30) -> Any:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("X-AgentMesh-Protocol", PROTOCOL_VERSION)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if agent_id:
        req.add_header("X-Agent-Id", agent_id)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read()).get("error", e.reason)
        except Exception:
            detail = e.reason
        raise MeshError(f"{url}: {e.code} {detail}") from None
    except urllib.error.URLError as e:
        raise MeshError(f"{url}: {e.reason}") from None


def agent_card(settings: Settings) -> dict:
    return {
        "protocol": PROTOCOL_VERSION,
        "id": settings.id,
        "name": settings.name,
        "url": settings.url,
        "skills": [s.card() for s in public_skills()],
    }


def fetch_card(url: str) -> dict:
    return http("GET", url.rstrip("/") + "/.well-known/agent.json", timeout=10)


# ---- pairing ---------------------------------------------------------------

def request_connection(settings: Settings, peers: PeerStore, url: str, note: str = "") -> dict:
    """Ask the node at `url` to pair with us. They must approve (unless auto_accept)."""
    url = url.rstrip("/")
    card = fetch_card(url)
    if card["id"] == settings.id:
        raise MeshError("that is this node")
    token_in = new_token()  # what they will present when calling us
    peers.put(card["id"], {"name": card["name"], "url": url, "card": card, "status": OUTGOING,
                           "token_in": token_in, "allowed": list(settings.default_allowed_skills)})
    http("POST", url + "/a2a/connect", {"card": agent_card(settings), "token": token_in, "note": note})
    return peers.get(card["id"])


def approve(settings: Settings, peers: PeerStore, peer_id: str) -> dict:
    """Approve a pending request: mint our token for them and hand it over."""
    peer = peers.get(peer_id)
    if not peer or peer.get("status") != PENDING:
        raise MeshError(f"no pending request from {peer_id}")
    token_in = new_token()
    http("POST", peer["url"] + "/a2a/accept",
         {"card": agent_card(settings), "token": token_in},
         token=peer["token_out"], agent_id=settings.id)
    return peers.put(peer_id, {"status": CONNECTED, "token_in": token_in, "connected_at": time.time()})


# ---- tasks -----------------------------------------------------------------

def send_task(settings: Settings, peer: dict, skill_id: str, payload: dict, wait: float = 60) -> dict:
    """Send a task and wait (polling) up to `wait` seconds for the result."""
    if peer.get("status") != CONNECTED:
        raise MeshError(f"peer {peer['id']} is {peer.get('status')}, not connected")
    auth = dict(token=peer["token_out"], agent_id=settings.id)
    task = http("POST", peer["url"] + "/a2a/tasks",
                {"skill": skill_id, "input": payload, "wait": min(wait, 25)}, **auth)
    deadline = time.time() + wait
    while task["status"] in ("queued", "running") and time.time() < deadline:
        time.sleep(0.5)
        task = http("GET", f"{peer['url']}/a2a/tasks/{task['id']}", **auth)
    task["peer"] = peer["id"]
    return task


def peers_with_skill(peers: PeerStore, skill_id: str) -> list[dict]:
    return [p for p in peers.connected()
            if any(s["id"] == skill_id for s in p.get("card", {}).get("skills", []))]


def ask(settings: Settings, peers: PeerStore, skill_id: str, payload: dict,
        peer_id: str | None = None, wait: float = 60) -> dict:
    """Route a task to a specific peer, or to the first connected peer offering the skill."""
    if peer_id:
        peer = peers.get(peer_id)
        if not peer:
            raise MeshError(f"unknown peer {peer_id}")
        candidates = [peer]
    else:
        refresh_cards(peers)
        candidates = peers_with_skill(peers, skill_id)
        if not candidates:
            raise MeshError(f"no connected peer offers '{skill_id}'")
    errors = []
    for peer in candidates:
        try:
            result = send_task(settings, peer, skill_id, payload, wait)
            if result["status"] == "completed" or peer_id:
                return result
            errors.append(f"{peer['id']}: {result.get('error')}")
        except MeshError as e:
            errors.append(str(e))
    raise MeshError("all candidates failed: " + "; ".join(errors))


def refresh_cards(peers: PeerStore) -> None:
    """Re-read connected peers' agent cards so we know their current skills."""
    for peer in peers.connected():
        try:
            peers.put(peer["id"], {"card": fetch_card(peer["url"]), "last_seen": time.time()})
        except MeshError:
            pass
