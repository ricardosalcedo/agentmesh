"""End-to-end: real nodes, each in its own process, home directory and port."""

import json
import os
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ZERO_FP = "0" * 64

# Tests talk to nodes directly; certificate pinning is exercised through the CLI.
_UNVERIFIED = ssl.create_default_context()
_UNVERIFIED.check_hostname = False
_UNVERIFIED.verify_mode = ssl.CERT_NONE


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _get(url: str) -> dict:
    with urllib.request.urlopen(url, context=_UNVERIFIED, timeout=5) as resp:
        return json.load(resp)


def _post(url: str, body: dict, headers: dict | None = None) -> int:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers=headers or {})
    try:
        with urllib.request.urlopen(req, context=_UNVERIFIED, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code


class NodeProc:
    def __init__(self, tmp: Path, name: str, auto_accept: bool = False, port: int | None = None):
        self.home = tmp / name
        self.port = port or free_port()
        self.url = f"https://127.0.0.1:{self.port}"
        self.env = {
            **os.environ,
            "AGENTMESH_HOME": str(self.home),
            "PYTHONPATH": str(ROOT),
            "AGENTMESH_DISABLE_LLM": "1",
        }
        flags = ["--auto-accept"] if auto_accept else ["--manual-accept"]
        self.cli("init", "--name", name, "--port", str(self.port), "--public-url", self.url, *flags)
        self.start()

    def start(self) -> None:
        cmd = [sys.executable, "-m", "agentmesh.cli", "serve", "--no-discovery"]
        self.proc = subprocess.Popen(cmd, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        for _ in range(100):
            try:
                self.card = _get(self.url + "/.well-known/agent.json")
                break
            except OSError:
                time.sleep(0.1)
        self.id = self.card["id"]
        self.fingerprint = self.card["fingerprint"]

    def cli(self, *args, check=True) -> str:
        r = subprocess.run(
            [sys.executable, "-m", "agentmesh.cli", *args],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if check and r.returncode != 0:
            raise AssertionError(f"{args}: {r.stdout}{r.stderr}")
        return r.stdout + r.stderr

    def peers(self) -> dict:
        return json.loads((self.home / "peers.json").read_text())

    def stop(self) -> None:
        self.proc.terminate()
        self.proc.wait(5)


@pytest.fixture
def nodes(tmp_path):
    started = []

    def make(name, **kw):
        n = NodeProc(tmp_path, name, **kw)
        started.append(n)
        return n

    yield make
    for n in started:
        n.stop()


def pair(a: NodeProc, b: NodeProc) -> None:
    """Pair a with b (b must auto-accept) and wait until both sides are connected."""
    a.cli("connect", b.url, "--fingerprint", b.fingerprint)
    for _ in range(50):
        if a.peers().get(b.id, {}).get("status") == "connected":
            return
        time.sleep(0.1)
    raise AssertionError("pairing did not complete")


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


def test_mcp_lists_tools(tmp_path):
    env = {**os.environ, "AGENTMESH_HOME": str(tmp_path / "m"), "PYTHONPATH": str(ROOT)}
    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "mesh_peers", "arguments": {}}},
    ]
    out = subprocess.run(  # noqa: PLW1510 - exit code is checked through the replies
        [sys.executable, "-m", "agentmesh.cli", "mcp"],
        env=env,
        text=True,
        input="\n".join(json.dumps(m) for m in msgs) + "\n",
        capture_output=True,
        timeout=20,
    )
    replies = [json.loads(line) for line in out.stdout.splitlines()]
    assert [r["id"] for r in replies] == [1, 2, 3]
    assert {t["name"] for t in replies[1]["result"]["tools"]} == {"mesh_peers", "mesh_ask"}
    assert replies[2]["result"]["content"][0]["text"] == "[]"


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
