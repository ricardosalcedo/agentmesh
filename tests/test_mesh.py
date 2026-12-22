"""End-to-end: two nodes, each in its own process and home directory."""

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class NodeProc:
    def __init__(self, tmp: Path, name: str, auto_accept: bool = False):
        self.home = tmp / name
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.env = {**os.environ, "AGENTMESH_HOME": str(self.home), "PYTHONPATH": str(ROOT),
                    "AGENTMESH_DISABLE_LLM": "1"}
        flags = ["--auto-accept"] if auto_accept else ["--manual-accept"]
        self.cli("init", "--name", name, "--port", str(self.port), "--public-url", self.url, *flags)
        self.proc = subprocess.Popen([sys.executable, "-m", "agentmesh.cli", "serve", "--no-discovery"],
                                     env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        for _ in range(50):
            try:
                urllib.request.urlopen(self.url + "/.well-known/agent.json", timeout=1)
                break
            except OSError:
                time.sleep(0.1)
        self.id = json.loads(self.cli("card"))["id"]

    def cli(self, *args, check=True) -> str:
        r = subprocess.run([sys.executable, "-m", "agentmesh.cli", *args], env=self.env,
                           capture_output=True, text=True, timeout=60)
        if check and r.returncode != 0:
            raise AssertionError(f"{args}: {r.stdout}{r.stderr}")
        return r.stdout + r.stderr

    def stop(self):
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


def test_card_is_public(nodes):
    a = nodes("alice")
    card = json.load(urllib.request.urlopen(a.url + "/.well-known/agent.json"))
    assert card["name"] == "alice"
    ids = {s["id"] for s in card["skills"]}
    assert {"echo", "text.stats", "time.now"} <= ids
    assert "llm.summarize" not in ids  # disabled in tests
    assert "agent.ask" not in ids      # off unless agent_command is set


def test_manual_pairing_and_task(nodes):
    a, b = nodes("alice"), nodes("bob")

    a.cli("connect", b.url, "--note", "hi bob")
    assert a.id in b.cli("requests")

    # not paired yet: tasks are refused
    out = a.cli("ask", "echo", "--peer", b.id, "--input", '{"x":1}', check=False)
    assert "outgoing, not connected" in out

    b.cli("approve", a.id)
    assert "connected" in a.cli("peers")

    res = json.loads(a.cli("ask", "text.stats", "Agents talking to agents. Agents help agents."))
    assert res["status"] == "completed" and res["peer"] == b.id
    assert res["result"]["words"] == 7 and "agents" in res["result"]["keywords"]

    # works the other way too
    res = json.loads(b.cli("ask", "echo", "--input", '{"hello": "alice"}'))
    assert res["result"] == {"hello": "alice"}


def test_auto_accept(nodes):
    a, b = nodes("alice"), nodes("bob", auto_accept=True)
    a.cli("connect", b.url)
    for _ in range(30):
        if "connected" in a.cli("peers"):
            break
        time.sleep(0.1)
    assert json.loads(a.cli("ask", "time.now"))["status"] == "completed"


def test_permissions_and_blocking(nodes):
    a, b = nodes("alice"), nodes("bob", auto_accept=True)
    a.cli("connect", b.url)
    time.sleep(1)
    b.cli("allow", a.id, "echo")
    assert "not allowed" in a.cli("ask", "time.now", "--peer", b.id, check=False)
    assert json.loads(a.cli("ask", "echo", "--input", "{}"))["status"] == "completed"

    b.cli("reject", a.id)
    assert "error" in a.cli("ask", "echo", "--peer", b.id, "--input", "{}", check=False)


def test_bad_token_rejected(nodes):
    b = nodes("bob")
    req = urllib.request.Request(b.url + "/a2a/tasks", data=b'{"skill":"echo"}', method="POST",
                                 headers={"X-Agent-Id": "nobody", "Authorization": "Bearer nope"})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req)
    assert e.value.code == 401


def test_plugin_skill(nodes, tmp_path):
    plugin_dir = tmp_path / "bob" / "skills"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "upper.py").write_text((ROOT / "examples" / "upper.py").read_text())
    a, b = nodes("alice"), nodes("bob", auto_accept=True)
    a.cli("connect", b.url)
    time.sleep(1)
    res = json.loads(a.cli("ask", "text.upper", "shout"))
    assert res["result"] == {"text": "SHOUT"}


def test_mcp_lists_tools(tmp_path):
    env = {**os.environ, "AGENTMESH_HOME": str(tmp_path / "m"), "PYTHONPATH": str(ROOT)}
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "mesh_peers", "arguments": {}}}]
    out = subprocess.run([sys.executable, "-m", "agentmesh.cli", "mcp"], env=env, text=True,
                         input="\n".join(json.dumps(m) for m in msgs) + "\n", capture_output=True, timeout=20)
    replies = [json.loads(l) for l in out.stdout.splitlines()]
    assert [r["id"] for r in replies] == [1, 2, 3]
    assert {t["name"] for t in replies[1]["result"]["tools"]} == {"mesh_peers", "mesh_ask"}
    assert replies[2]["result"]["content"][0]["text"] == "[]"
