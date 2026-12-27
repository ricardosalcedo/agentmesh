"""Limits on what anyone who can reach a node (no token needed) can make it do."""

import hashlib
import json
import secrets
import socket
import ssl
import time

import pytest

from agentmesh import client, discovery, identity, invites, server
from agentmesh.config import InvalidURLError, PeerStore, check_url, load_settings

TLS = ssl.create_default_context()
TLS.check_hostname = False
TLS.verify_mode = ssl.CERT_NONE


@pytest.fixture
def node(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTMESH_HOME", str(tmp_path))
    started = []

    def make():
        s = load_settings()
        s.host, s.port, s.discovery = "127.0.0.1", 0, False
        n = server.Node(s)
        n.serve(block=False)
        started.append(n)
        return n

    yield make
    for n in started:
        n.shutdown()


def _sock(n):
    return TLS.wrap_socket(socket.create_connection(("127.0.0.1", n.settings.port), timeout=5))


def _raw(n, head: bytes, body: bytes = b"") -> int:
    with _sock(n) as c:
        c.sendall(head + body)
        status = c.recv(200).split(b"\r\n")[0]
    return int(status.split()[1])


def _post(n, path: str, body: dict) -> int:
    raw = json.dumps(body).encode()
    return _raw(n, b"POST %s HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n" % (path.encode(), len(raw)), raw)


def _request(**card_extra) -> dict:
    fp = hashlib.sha256(secrets.token_bytes(16)).hexdigest()
    card = {"id": identity.node_id(fp), "fingerprint": fp, "url": "https://127.0.0.1:1", **card_extra}
    return {"token": "t" * 40, "card": card}


@pytest.mark.parametrize("length", [b"-1", b"abc"])
def test_bad_content_length_is_refused_before_reading(node, length):
    n = node()
    started = time.monotonic()
    assert _raw(n, b"POST /a2a/connect HTTP/1.1\r\nHost: x\r\nContent-Length: " + length + b"\r\n\r\n") == 400
    assert time.monotonic() - started < 2  # answered at once, not after reading until hang-up


def test_large_cards_are_refused_and_others_trimmed(node):
    n = node()
    assert _post(n, "/a2a/connect", _request(pad="x" * (server.MAX_CARD_BYTES + 1))) == 413
    body = _request(name="n" * 500, extra="dropped", skills=[{"id": "s", "description": "d" * 900}, "junk"])
    assert _post(n, "/a2a/connect", body) == 200
    card = PeerStore().get(body["card"]["id"])["card"]
    assert "extra" not in card and len(card["name"]) == 80
    assert card["skills"] == [{"id": "s", "description": "d" * 500, "input": {}}]


def test_pending_requests_per_address_are_capped(node):
    n = node()
    for _ in range(server.MAX_PENDING_PER_SOURCE):
        assert _post(n, "/a2a/connect", _request()) == 200
    assert _post(n, "/a2a/connect", _request()) == 429


def test_an_invite_gets_through_when_pending_is_full(node, monkeypatch):
    monkeypatch.setattr(server, "MAX_PENDING", 2)
    n = node()
    for _ in range(2):
        assert _post(n, "/a2a/connect", _request()) == 200
    assert _post(n, "/a2a/connect", _request()) == 429
    code, _ = invites.InviteStore().create()
    assert _post(n, "/a2a/connect", {**_request(), "invite": code}) == 200
    assert _post(n, "/a2a/connect", {**_request(), "invite": "wrong"}) == 403  # a bad code gets no slot


def test_old_pending_requests_stop_counting(node, monkeypatch):
    monkeypatch.setattr(server, "MAX_PENDING", 1)
    n = node()
    assert _post(n, "/a2a/connect", _request()) == 200
    peer = PeerStore().with_status("pending")[0]
    PeerStore().put(peer["id"], {"requested_at": time.time() - server.PENDING_TTL - 1})
    assert _post(n, "/a2a/connect", _request()) == 200


def test_connect_requests_are_rate_limited_per_address(node):
    n = node()
    codes = [
        _post(n, "/a2a/connect", {**_request(), "invite": "wrong"}) for _ in range(int(server.CONNECT_RATE / 2) + 1)
    ]
    assert codes[:-1] == [403] * (len(codes) - 1) and codes[-1] == 429


def test_connections_are_capped(node, monkeypatch):
    monkeypatch.setattr(server, "MAX_CONNECTIONS", 2)
    n = node()
    held = [_sock(n), _sock(n)]  # idle: each holds a slot until the socket timeout
    try:
        with socket.create_connection(("127.0.0.1", n.settings.port), timeout=5) as extra:
            time.sleep(0.2)
            assert extra.recv(10) == b""  # closed without a handshake
    finally:
        for c in held:
            c.close()
    time.sleep(0.2)
    assert _post(n, "/a2a/connect", _request()) == 200  # slots come back


def test_long_urls_are_refused():
    assert check_url("https://example.com/" + "a" * 100)
    with pytest.raises(InvalidURLError):
        check_url("https://example.com/" + "a" * 600)


def test_client_refuses_huge_responses(node, monkeypatch):
    n = node()
    monkeypatch.setattr(client, "MAX_RESPONSE", 100)
    with pytest.raises(client.MeshError, match="larger than"):
        client.fetch_card(f"https://127.0.0.1:{n.settings.port}", pin=n.settings.fingerprint)


def test_discovery_keeps_only_valid_recent_nodes(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTMESH_HOME", str(tmp_path))
    monkeypatch.setattr(discovery, "MAX_KEPT", 3)
    msg = {"protocol": discovery.PROTOCOL_VERSION, "name": "n", "url": "https://x:1", "fingerprint": ""}
    discovery._record({**msg, "id": "x" * 5000}, "self")
    discovery._record({**msg, "id": ["agent-" + "0" * 20]}, "self")
    for i in range(5):
        discovery._record({**msg, "id": f"agent-{i:020x}"}, "self")
    seen = json.loads((tmp_path / "discovered.json").read_text())
    assert sorted(seen) == [f"agent-{i:020x}" for i in (2, 3, 4)]
