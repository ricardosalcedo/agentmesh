"""End to end: `agentmesh mcp` driven over stdio, as an MCP client (agent harness) would."""

import json
import subprocess
import sys
import time

import pytest
from helpers import NodeProc, pair

TOOL_NAMES = {"mesh_status", "mesh_peers", "mesh_discover", "mesh_ask"}
TRUST_WORDS = ("pair", "approve", "reject", "allow", "connect", "remove", "block")


class McpClient:
    """A long-lived `agentmesh mcp` process spoken to one JSON-RPC line at a time."""

    def __init__(self, node: NodeProc):
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "agentmesh.cli", "mcp"],
            env=node.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.next_id = 0
        init = self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {}})
        self.server = init["result"]
        self.notify("notifications/initialized")

    def send_raw(self, line: str) -> dict:
        assert self.proc.stdin and self.proc.stdout
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()
        return json.loads(self.proc.stdout.readline())

    def notify(self, method: str) -> None:
        assert self.proc.stdin
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method}) + "\n")
        self.proc.stdin.flush()

    def request(self, method: str, params: dict | None = None) -> dict:
        self.next_id += 1
        msg = {"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params or {}}
        reply = self.send_raw(json.dumps(msg))
        assert reply["id"] == self.next_id
        return reply

    def call(self, tool: str, **arguments) -> dict:
        return self.request("tools/call", {"name": tool, "arguments": arguments})["result"]

    def close(self) -> None:
        assert self.proc.stdin
        self.proc.stdin.close()
        self.proc.wait(10)
        assert self.proc.returncode == 0


@pytest.fixture
def mcp(nodes):
    clients = []

    def make(node):
        c = McpClient(node)
        clients.append(c)
        return c

    yield make
    for c in clients:
        c.close()


def test_handshake_and_tool_list(nodes, mcp):
    a = nodes("alice")
    m = mcp(a)
    assert m.server["serverInfo"]["name"] == "agentmesh"
    assert m.server["protocolVersion"] == "2025-06-18"
    assert "secrets" in m.server["instructions"]
    tools = {t["name"]: t for t in m.request("tools/list")["result"]["tools"]}
    assert set(tools) == TOOL_NAMES
    for name, tool in tools.items():
        assert tool["inputSchema"]["type"] == "object"
        assert tool["outputSchema"]["type"] == "object"
        assert tool["annotations"]["readOnlyHint"] is (name != "mesh_ask")
        assert tool["annotations"]["destructiveHint"] is False


def test_unknown_protocol_version_gets_the_newest(nodes, mcp):
    m = mcp(nodes("alice"))
    reply = m.request("initialize", {"protocolVersion": "1999-01-01"})
    assert reply["result"]["protocolVersion"] == "2025-06-18"


def test_trust_decisions_are_not_tools(nodes, mcp):
    """Pairing, approving and permissions stay with the human, via the CLI."""
    m = mcp(nodes("alice"))
    for tool in m.request("tools/list")["result"]["tools"]:
        assert not any(word in tool["name"] for word in TRUST_WORDS), tool["name"]
    reply = m.request("tools/call", {"name": "mesh_approve", "arguments": {"peer": "x"}})
    assert reply["error"]["code"] == -32602


def test_status_reports_identity_and_running(nodes, mcp):
    a = nodes("alice")
    status = mcp(a).call("mesh_status")
    s = status["structuredContent"]
    assert "isError" not in status
    assert json.loads(status["content"][0]["text"]) == s
    assert s["id"] == a.id
    assert s["fingerprint"].replace(" ", "").lower() == a.fingerprint
    assert s["running"] is True
    assert s["peers"]["connected"] == 0
    assert "echo" in s["local_skills"]
    assert s["agent_ask_enabled"] is False


def test_status_when_node_is_stopped(nodes, mcp):
    a = nodes("alice")
    a.stop()
    s = mcp(a).call("mesh_status")["structuredContent"]
    assert s["running"] is False
    assert any("agentmesh serve" in h for h in s["hints"])
    a.start()  # so the fixture can stop it


def test_status_counts_pending_requests(nodes, mcp):
    a, b = nodes("alice"), nodes("bob")
    b.cli("connect", a.url, "--fingerprint", a.fingerprint)
    s = mcp(a).call("mesh_status")["structuredContent"]
    assert s["peers"]["pending"] == 1
    assert any("agentmesh approve" in h for h in s["hints"])


def test_peers_and_ask_end_to_end(nodes, mcp):
    a, b = nodes("alice"), nodes("bob", auto_accept=True)
    pair(a, b)
    m = mcp(a)

    peers = m.call("mesh_peers")["structuredContent"]["peers"]
    assert [p["id"] for p in peers] == [b.id]
    assert peers[0]["verified"] is True
    assert "text.stats" in {s["id"] for s in peers[0]["skills"]}

    res = m.call("mesh_ask", skill="text.stats", input={"text": "Agents talking to agents."})
    assert "isError" not in res
    out = res["structuredContent"]
    assert out["status"] == "completed"
    assert out["peer"] == b.id
    assert out["result"]["words"] == 4
    assert out["task_id"]


def test_ask_failures_are_clear_tool_errors(nodes, mcp):
    a, b = nodes("alice"), nodes("bob", auto_accept=True)
    pair(a, b)
    m = mcp(a)

    missing = m.call("mesh_ask", skill="no.such.skill", input={})
    assert missing["isError"] is True
    assert "no connected peer offers 'no.such.skill'" in missing["content"][0]["text"]

    b.cli("allow", a.id, "echo")  # bob restricts alice to echo
    denied = m.call("mesh_ask", skill="time.now", input={}, peer=b.id)
    assert denied["isError"] is True
    assert "not allowed" in denied["content"][0]["text"]

    unknown_peer = m.call("mesh_ask", skill="echo", input={}, peer="agent-nobody")
    assert unknown_peer["isError"] is True
    assert "unknown peer" in unknown_peer["content"][0]["text"]


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"input": {}}, "`skill` is required"),
        ({"skill": "echo", "input": "text"}, "`input` must be an object"),
        ({"skill": "echo", "input": {}, "wait_seconds": 0}, "`wait_seconds` must be a number"),
        ({"skill": "echo", "input": {}, "peer": 7}, "`peer` must be a string"),
        ({"skill": "echo", "input": {}, "approve": True}, "unexpected argument(s): approve"),
    ],
)
def test_ask_rejects_bad_arguments(nodes, mcp, arguments, message):
    m = mcp(nodes("alice"))
    res = m.request("tools/call", {"name": "mesh_ask", "arguments": arguments})["result"]
    assert res["isError"] is True
    assert message in res["content"][0]["text"]


def test_discover_lists_cached_nodes_as_unverified(nodes, mcp):
    a = nodes("alice")
    m = mcp(a)
    empty = m.call("mesh_discover")["structuredContent"]
    assert empty["nodes"] == []
    assert "agentmesh discover" in empty["note"]

    seen = {"agent-0123456789abcdef0123": {"name": "eve", "url": "https://10.0.0.9:7777", "fingerprint": "ab" * 32}}
    seen["agent-0123456789abcdef0123"]["seen"] = time.time()
    (a.home / "discovered.json").write_text(json.dumps(seen))
    found = m.call("mesh_discover", max_age_seconds=30)["structuredContent"]
    assert found["nodes"][0]["id"] == "agent-0123456789abcdef0123"
    assert found["nodes"][0]["verified"] is False
    assert found["nodes"][0]["claimed_fingerprint"].startswith("ABAB ABAB")
    assert "--fingerprint" in found["note"]

    bad = m.call("mesh_discover", max_age_seconds="soon")
    assert bad["isError"] is True


def test_protocol_errors(nodes, mcp):
    m = mcp(nodes("alice"))
    assert m.send_raw("{not json")["error"]["code"] == -32700
    assert m.send_raw("[1, 2]")["error"]["code"] == -32600
    assert m.request("no/such/method")["error"]["code"] == -32601
    assert m.request("ping")["result"] == {}
    bad_args = m.request("tools/call", {"name": "mesh_status", "arguments": [1]})["result"]
    assert bad_args["isError"] is True
