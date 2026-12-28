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

    def fake_send(_settings, peer, skill, payload, wait, **_kw):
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


# ---------------------------------------------------------------- agent cards


@pytest.fixture
def cards(no_failures, monkeypatch, tmp_path):
    """A store with three connected peers and a fake fetch_card that counts calls."""
    client = no_failures
    store = PeerStore(tmp_path / "peers.json")
    for p in "abc":
        store.put(p, {**_peer(p), "url": f"https://{p}.test:7777", "fingerprint": p * 64})
    fetched = []

    def fake_fetch(url, pin=None, timeout=10):
        fetched.append(url)
        return {"id": url, "skills": [{"id": "echo"}, {"id": "new.skill"}]}

    monkeypatch.setattr(client, "fetch_card", fake_fetch)
    return client, store, fetched


def test_cards_are_cached_between_asks(cards):
    client, store, fetched = cards
    client.refresh_cards(store)
    assert len(fetched) == 3
    client.refresh_cards(store)
    assert len(fetched) == 3  # within CARD_TTL: no network
    client.refresh_cards(store, max_age=0)
    assert len(fetched) == 6


def test_ask_refetches_cards_when_no_cached_card_has_the_skill(cards, monkeypatch):
    client, store, fetched = cards
    client.refresh_cards(store)
    for p in "abc":  # cached cards are old: only echo
        store.put(p, {"card": {"skills": [{"id": "echo"}]}})
    monkeypatch.setattr(client, "send_task", lambda _s, peer, *_a, **_k: {"status": "completed", "peer": peer["id"]})
    assert client.ask(None, store, "new.skill", {})["status"] == "completed"
    assert len(fetched) == 6  # one forced refresh found the new skill


def test_unreachable_peer_keeps_its_card_and_is_not_retried_at_once(cards, monkeypatch):
    client, store, _ = cards

    def down(url, pin=None, timeout=10):
        raise client.MeshError(f"{url}: timed out")

    monkeypatch.setattr(client, "fetch_card", down)
    before = store.get("a")["card"]
    client.refresh_cards(store, max_age=0)
    assert store.get("a")["card"] == before
    assert store.get("a")["card_checked"] > 0


def test_a_silent_peer_costs_seconds_not_minutes(monkeypatch, tmp_path):
    """A peer that accepts TCP but never answers (asleep, firewalled) must fail fast, in parallel."""
    import socket
    import time

    from agentmesh import client

    silent = [socket.socket() for _ in range(3)]
    for s in silent:
        s.bind(("127.0.0.1", 0))
        s.listen()  # never accepted: the TLS handshake hangs
    monkeypatch.setattr(client, "CONNECT_TIMEOUT", 0.5)
    monkeypatch.setattr(client, "CARD_TIMEOUT", 0.5)
    try:
        url = f"https://127.0.0.1:{silent[0].getsockname()[1]}"
        t0 = time.perf_counter()
        with pytest.raises(client.MeshError):
            client.http("POST", url + "/a2a/tasks", {}, pin="a" * 64, timeout=30)
        assert time.perf_counter() - t0 < 2  # the connect timeout applies, not the 30 s read timeout

        store = PeerStore(tmp_path / "peers.json")
        for i, s in enumerate(silent):
            url = f"https://127.0.0.1:{s.getsockname()[1]}"
            store.put(f"p{i}", {**_peer(f"p{i}"), "url": url, "fingerprint": "a" * 64})
        t0 = time.perf_counter()
        client.refresh_cards(store, max_age=0)
        assert time.perf_counter() - t0 < 2  # three silent peers in parallel, not 3 x 10 s
    finally:
        for s in silent:
            s.close()


def test_ask_does_not_hand_refused_input_to_another_peer(no_failures, monkeypatch, tmp_path):
    client = no_failures
    store = PeerStore(tmp_path / "peers.json")
    for p in "ab":
        store.put(p, _peer(p))
    tried = []

    def refuse(_settings, peer, skill, payload, wait, **_kw):
        tried.append(peer["id"])
        return {"id": "t", "status": "failed", "error_code": "bad_input", "error": "missing field", "peer": peer["id"]}

    monkeypatch.setattr(client, "send_task", refuse)
    monkeypatch.setattr(client, "refresh_cards", lambda _peers: None)
    assert client.ask(None, store, "echo", {})["error_code"] == "bad_input"
    assert len(tried) == 1  # another peer would refuse it too, and should not see it
