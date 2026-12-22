"""End-to-end: real nodes, each in its own process, home directory and port."""

import json
import socket
import ssl
import urllib.error
import urllib.request

import pytest
from helpers import ROOT, ZERO_FP, NodeProc, _post, pair

# ---------------------------------------------------------------- behaviour


def test_card_is_public_and_bound_to_the_key(nodes):
    a = nodes("alice")
    assert a.card["name"] == "alice"
    assert a.card["id"] == "agent-" + a.card["fingerprint"][:20]
    ids = {s["id"] for s in a.card["skills"]}
    assert {"echo", "text.stats", "time.now"} <= ids
    assert "llm.summarize" not in ids  # disabled in tests
    assert "agent.ask" not in ids  # off unless agent_command is set


def test_manual_pairing_and_task(nodes):
    a, b = nodes("alice"), nodes("bob")

    out = a.cli("connect", b.url, "--note", "hi bob")
    assert "not verified" in out  # trust on first use is flagged
    requests = b.cli("requests")
    assert a.id in requests
    assert "confirm the key" in requests

    # not paired yet: tasks are refused
    out = a.cli("ask", "echo", "--peer", b.id, "--input", '{"x":1}', check=False)
    assert "outgoing, not connected" in out

    b.cli("approve", a.id)
    assert "connected" in a.cli("peers")

    res = json.loads(a.cli("ask", "text.stats", "Agents talking to agents. Agents help agents."))
    assert res["status"] == "completed"
    assert res["peer"] == b.id
    assert res["result"]["words"] == 7
    assert "agents" in res["result"]["keywords"]

    # works the other way too
    res = json.loads(b.cli("ask", "echo", "--input", '{"hello": "alice"}'))
    assert res["result"] == {"hello": "alice"}


def test_auto_accept(nodes):
    a, b = nodes("alice"), nodes("bob", auto_accept=True)
    pair(a, b)
    assert a.peers()[b.id]["verified"] is True
    assert json.loads(a.cli("ask", "time.now"))["status"] == "completed"


def test_permissions_and_blocking(nodes):
    a, b = nodes("alice"), nodes("bob", auto_accept=True)
    pair(a, b)
    b.cli("allow", a.id, "echo")
    assert "not allowed" in a.cli("ask", "time.now", "--peer", b.id, check=False)
    assert json.loads(a.cli("ask", "echo", "--input", "{}"))["status"] == "completed"

    b.cli("reject", a.id)
    assert "error" in a.cli("ask", "echo", "--peer", b.id, "--input", "{}", check=False)


def test_plugin_skill(nodes, tmp_path):
    plugin_dir = tmp_path / "bob" / "skills"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "upper.py").write_text((ROOT / "examples" / "upper.py").read_text())
    a, b = nodes("alice"), nodes("bob", auto_accept=True)
    pair(a, b)
    res = json.loads(a.cli("ask", "text.upper", "shout"))
    assert res["result"] == {"text": "SHOUT"}


# ---------------------------------------------------------------- transport security


def test_node_refuses_plain_http(nodes):
    b = nodes("bob")
    with pytest.raises((urllib.error.URLError, ConnectionError, OSError)):
        urllib.request.urlopen(f"http://127.0.0.1:{b.port}/.well-known/agent.json", timeout=5)


def test_node_requires_tls_1_3(nodes):
    b = nodes("bob")
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    # Offer exactly TLS 1.2 (never 1.0/1.1): the node must refuse anything below 1.3.
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    with pytest.raises(ssl.SSLError), socket.create_connection(("127.0.0.1", b.port), timeout=5) as raw:
        ctx.wrap_socket(raw)


def test_cli_refuses_http_urls(nodes):
    a, b = nodes("alice"), nodes("bob")
    out = a.cli("connect", f"http://127.0.0.1:{b.port}", check=False)
    assert "not an https URL" in out


def test_wrong_fingerprint_refuses_to_pair(nodes):
    a, b = nodes("alice"), nodes("bob")
    out = a.cli("connect", b.url, "--fingerprint", ZERO_FP, check=False)
    assert "key changed" in out
    assert "nothing was sent" in out
    assert a.id not in b.cli("requests")  # the request never reached bob


def test_fingerprint_accepts_any_formatting(nodes):
    a, b = nodes("alice"), nodes("bob")
    spaced = b.cli("fingerprint").splitlines()[0]  # "ABCD 1234 ..."
    assert "key verified" in a.cli("connect", b.url, "--fingerprint", spaced)


def test_key_change_after_pairing_is_detected(nodes, tmp_path):
    """Simulates interception: a different key answers at a paired peer's address."""
    a, b = nodes("alice"), nodes("bob", auto_accept=True)
    pair(a, b)
    b.stop()
    impostor = NodeProc(tmp_path, "impostor", auto_accept=True, port=b.port)  # same address, new key
    try:
        out = a.cli("ask", "echo", "--peer", b.id, "--input", "{}", check=False)
        assert "key changed" in out
        assert "intercepting" in out
        audit = impostor.home / "audit.log"
        assert not audit.exists() or "task" not in audit.read_text()  # the token was never sent
    finally:
        impostor.stop()


@pytest.mark.parametrize(
    "bad_url", ["http://127.0.0.1:1", "file:///etc/passwd", "ftp://example.com", "https://", "javascript:alert(1)"]
)
def test_connect_rejects_bad_urls(nodes, bad_url):
    b = nodes("bob")
    fp = "a" * 64
    card = {"id": "agent-" + fp[:20], "name": "evil", "url": bad_url, "fingerprint": fp}
    assert _post(b.url + "/a2a/connect", {"card": card, "token": "x" * 40}) == 400
    assert "evil" not in b.cli("requests")


def test_connect_rejects_id_not_derived_from_key(nodes):
    b = nodes("bob")
    victim = nodes("alice")  # impersonation attempt: claim alice's id with another key
    card = {"id": victim.id, "name": "alice", "url": "https://127.0.0.1:1", "fingerprint": "b" * 64}
    assert _post(b.url + "/a2a/connect", {"card": card, "token": "x" * 40}) == 400


def test_connect_rejects_short_token(nodes):
    b = nodes("bob")
    fp = "c" * 64
    card = {"id": "agent-" + fp[:20], "name": "x", "url": "https://127.0.0.1:1", "fingerprint": fp}
    assert _post(b.url + "/a2a/connect", {"card": card, "token": "short"}) == 400


def test_bad_token_rejected(nodes):
    b = nodes("bob")
    headers = {"X-Agent-Id": "nobody", "Authorization": "Bearer nope"}
    assert _post(b.url + "/a2a/tasks", {"skill": "echo"}, headers) == 401


def test_header_names_are_case_insensitive(nodes):
    a, b = nodes("alice"), nodes("bob", auto_accept=True)
    pair(a, b)
    token = a.peers()[b.id]["token_out"]
    headers = {"x-agent-id": a.id, "authorization": f"Bearer {token}"}
    assert _post(b.url + "/a2a/tasks", {"skill": "echo", "input": {}}, headers) == 200


def test_reject_revokes_tokens(nodes):
    a, b = nodes("alice"), nodes("bob", auto_accept=True)
    pair(a, b)
    b.cli("reject", a.id)
    record = b.peers()[a.id]
    assert record["status"] == "blocked"
    assert "token_in" not in record
    assert "token_out" not in record


def test_key_files_are_private(nodes):
    a = nodes("alice")
    for name in ("node.key", "peers.json", "node.json"):
        path = a.home / name
        if path.exists():
            assert path.stat().st_mode & 0o077 == 0, name
