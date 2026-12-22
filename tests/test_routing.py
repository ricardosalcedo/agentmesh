"""Routing: how `ask` picks among peers that offer a skill."""

import pytest

from agentmesh.config import PeerStore


@pytest.fixture
def no_failures(monkeypatch):
    from agentmesh import client

    monkeypatch.setattr(client, "_failed_at", {})
    return client


def _peer(pid):
    return {"id": pid, "status": "connected", "card": {"skills": [{"id": "echo"}]}}


def test_route_order_spreads_load(no_failures):
    """Callers must not all pick the peer that was paired first."""
    from collections import Counter

    peers = [_peer(p) for p in "abcd"]
    first = Counter(no_failures.route_order(peers)[0]["id"] for _ in range(800))
    assert set(first) == set("abcd")
    assert all(120 < n < 280 for n in first.values()), first  # about 200 each


def test_recently_failed_peer_is_tried_last(no_failures, monkeypatch):
    client = no_failures
    peers = [_peer(p) for p in "abc"]
    client._note("a", ok=False)
    assert all(client.route_order(peers)[-1]["id"] == "a" for _ in range(50))
    monkeypatch.setattr(client.time, "time", lambda: client._failed_at["a"] + client.FAILURE_COOLDOWN + 1)
    assert {client.route_order(peers)[0]["id"] for _ in range(100)} == set("abc")  # cooldown over
    client._note("a", ok=True)
    assert "a" not in client._failed_at


def test_ask_fails_over_and_remembers_the_failure(no_failures, monkeypatch, tmp_path):
    client = no_failures
    store = PeerStore(tmp_path / "peers.json")
    for p in "abc":
        store.put(p, _peer(p))
    tried = []

    def fake_send(_settings, peer, skill, payload, wait):
        tried.append(peer["id"])
        if peer["id"] == "a":
            raise client.MeshError("connection refused")
        return {"id": "t", "status": "completed", "result": payload, "peer": peer["id"]}

    monkeypatch.setattr(client, "send_task", fake_send)
    monkeypatch.setattr(client, "refresh_cards", lambda _peers: None)
    for _ in range(30):
        res = client.ask(None, store, "echo", {"x": 1})
        assert res["status"] == "completed" and res["peer"] != "a"
    assert tried.count("a") == 1  # after failing once, "a" is only a last resort
