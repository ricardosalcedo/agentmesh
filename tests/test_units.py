"""Fast in-process unit tests (no network)."""

import pytest
from helpers import is_private

from agentmesh import skills
from agentmesh.config import InvalidURLError, PeerStore, check_url


@pytest.mark.parametrize("url", ["https://10.0.0.2:7777", "https://mesh.example.com/", "https://[::1]:443"])
def test_check_url_accepts_https(url):
    assert check_url(url) == url.rstrip("/")


@pytest.mark.parametrize(
    "url", ["http://10.0.0.2:7777", "file:///etc/passwd", "gopher://x", "", "https://", "localhost:7777"]
)
def test_check_url_rejects_everything_else(url):
    with pytest.raises(InvalidURLError):
        check_url(url)


def test_text_stats():
    out = skills.REGISTRY["text.stats"].handler({"text": "Agents help agents. Agents learn!"})
    assert out["words"] == 5
    assert out["sentences"] == 2
    assert out["keywords"][0] == "agents"


def test_llm_skills_format_their_instructions(monkeypatch):
    calls = []
    monkeypatch.setattr(skills, "_claude", lambda prompt, system: calls.append((prompt, system)) or "ok")
    assert skills.REGISTRY["llm.summarize"].handler({"text": "long"}) == {"summary": "ok"}
    assert skills.REGISTRY["llm.translate"].handler({"text": "hola", "to": "English"}) == {"text": "ok"}
    assert "3-5 bullet points" in calls[0][1]  # default style applied
    assert "into English" in calls[1][1]


def test_agent_ask_is_off_without_a_command():
    skills.AGENT_COMMAND[:] = []
    assert "agent.ask" not in {s.id for s in skills.public_skills()}


def test_peer_store_block_and_remove(tmp_path):
    store = PeerStore(tmp_path / "peers.json")
    store.put("p1", {"status": "connected", "token_in": "a", "token_out": "b"})
    assert [p["id"] for p in store.connected()] == ["p1"]
    blocked = store.block("p1")
    assert blocked["status"] == "blocked"
    assert "token_in" not in blocked
    assert store.remove("p1")
    assert not store.remove("p1")
    assert is_private(tmp_path / "peers.json")  # owner-only permissions


def test_discovery_records_peers_and_ignores_self_and_strangers(tmp_path, monkeypatch):
    import time

    from agentmesh import PROTOCOL_VERSION, discovery

    monkeypatch.setenv("AGENTMESH_HOME", str(tmp_path))
    a, b, c = (f"agent-{ch * 20}" for ch in "abc")  # ids have the real form: "agent-" + 20 hex
    ann = {"protocol": PROTOCOL_VERSION, "id": b, "name": "bob", "url": "https://10.0.0.2:7777"}
    discovery._record(ann, self_id=a)
    discovery._record({**ann, "id": a}, self_id=a)  # our own announcement
    discovery._record({**ann, "id": c, "protocol": "other/1"}, self_id=a)  # wrong protocol
    assert set(discovery.discovered()) == {b}
    monkeypatch.setattr(time, "time", lambda: 10**12)  # far future: entry has expired
    assert discovery.discovered() == {}


def test_identity_is_stable_and_private(tmp_path):
    from agentmesh import identity

    first = identity.load_or_create(tmp_path)
    again = identity.load_or_create(tmp_path)
    assert first.fingerprint == again.fingerprint
    assert len(first.fingerprint) == 64
    assert first.id == "agent-" + first.fingerprint[:20]
    assert is_private(tmp_path / "node.key")


def test_fingerprint_formatting_round_trips():
    from agentmesh import identity

    fp = "0123456789abcdef" * 4
    shown = identity.display_fingerprint(fp)
    assert shown.startswith("0123 4567 89AB CDEF")
    assert identity.normalize_fingerprint(shown) == fp
    assert identity.normalize_fingerprint(fp.upper().replace("0", "0:")) == fp
    with pytest.raises(identity.IdentityError):
        identity.normalize_fingerprint("abc")


def test_tls_contexts_require_tls_1_3(tmp_path):
    import ssl

    from agentmesh import identity

    ident = identity.load_or_create(tmp_path)
    assert identity.server_context(ident).minimum_version == ssl.TLSVersion.TLSv1_3
    assert identity.client_context().minimum_version == ssl.TLSVersion.TLSv1_3


def test_http_refuses_unpinned_calls():
    from agentmesh import client

    with pytest.raises(client.MeshError, match="pinned"):
        client.http("GET", "https://127.0.0.1:1/", pin="")


def test_node_start_does_no_reverse_dns_lookup(monkeypatch):
    """HTTPServer resolves its bind address by default, which can stall startup for minutes."""
    import socket

    from agentmesh.server import _TLSServer

    def no_dns(*_):
        raise AssertionError("reverse DNS lookup at startup")

    monkeypatch.setattr(socket, "getfqdn", no_dns)
    server = _TLSServer(("127.0.0.1", 0), object)
    try:
        assert server.server_name == "127.0.0.1"
        assert server.server_port > 0
    finally:
        server.server_close()
