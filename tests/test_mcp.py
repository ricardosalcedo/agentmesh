"""End to end: `agentmesh mcp` driven over stdio, as an MCP client (agent harness) would."""

import json
import subprocess
import sys
import time

import pytest
from helpers import NodeProc, pair, wait_for

TOOL_NAMES = {"mesh_status", "mesh_peers", "mesh_discover", "mesh_ask", "mesh_task", "mesh_cancel"}
WRITES = {"mesh_ask", "mesh_cancel"}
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

    def send(self, msg: dict) -> None:
        assert self.proc.stdin
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def read_until(self, mid: int) -> tuple[dict, list[dict]]:
        """Read lines until the reply to `mid`; return it and the notifications before it."""
        assert self.proc.stdout
        notes = []
        while True:
            msg = json.loads(self.proc.stdout.readline())
            if msg.get("id") == mid:
                return msg, notes
            notes.append(msg)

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
        assert tool["annotations"]["readOnlyHint"] is (name not in WRITES)
        assert tool["annotations"]["destructiveHint"] is (name == "mesh_cancel")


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


def test_bad_skill_input_is_a_tool_error_with_a_code(nodes, mcp):
    a, b = nodes("alice"), nodes("bob", auto_accept=True)
    pair(a, b)
    res = mcp(a).call("mesh_ask", skill="text.stats", input={"txt": "typo"}, peer=b.id)
    assert res["isError"] is True
    out = res["structuredContent"]
    assert (out["status"], out["error_code"]) == ("failed", "bad_input")
    assert "missing field `text`" in out["error"] and "It takes: text (string)" in out["error"]
    assert "failed (bad_input)" in res["content"][0]["text"]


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


# ---------------------------------------------------------------- long tasks: progress and cancel


def test_a_task_still_running_is_not_an_error_and_can_be_followed(slow_peer, mcp):
    a, b, _ = slow_peer
    m = mcp(a)
    res = m.call("mesh_ask", skill="test.slow", input={"seconds": 2}, wait_seconds=1)
    assert "isError" not in res
    out = res["structuredContent"]
    assert out["status"] == "running"
    assert out["progress"].startswith("step ")
    assert "mesh_task" in out["note"]

    m.next_id += 1
    params = {"name": "mesh_task", "arguments": {"peer": b.id, "task_id": out["task_id"], "wait_seconds": 10}}
    m.send(
        {
            "jsonrpc": "2.0",
            "id": m.next_id,
            "method": "tools/call",
            "params": {**params, "_meta": {"progressToken": "t1"}},
        }
    )
    reply, notes = m.read_until(m.next_id)
    done = reply["result"]["structuredContent"]
    assert done["status"] == "completed"
    assert done["result"]["steps"] >= 5
    progress = [n["params"] for n in notes if n.get("method") == "notifications/progress"]
    assert progress, "no progress notifications"
    assert all(p["progressToken"] == "t1" for p in progress)
    assert [p["progress"] for p in progress] == sorted({p["progress"] for p in progress})  # strictly increasing
    assert any("step" in p["message"] for p in progress)


def test_mesh_cancel_stops_the_skill_on_the_peer(slow_peer, mcp):
    a, b, flag = slow_peer
    m = mcp(a)
    out = m.call("mesh_ask", skill="test.slow", input={"seconds": 30}, wait_seconds=1)["structuredContent"]
    res = m.call("mesh_cancel", peer=b.id, task_id=out["task_id"])
    assert "isError" not in res
    assert res["structuredContent"]["status"] == "cancelled"
    assert wait_for(flag), "the skill never saw the cancel"
    later = m.call("mesh_task", peer=b.id, task_id=out["task_id"])
    assert later["isError"] is True  # following a cancelled task reports it
    assert later["structuredContent"]["status"] == "cancelled"


def test_client_cancellation_cancels_the_remote_task(slow_peer, mcp):
    a, _, flag = slow_peer
    m = mcp(a)
    m.next_id += 1
    asked = m.next_id
    m.send(
        {
            "jsonrpc": "2.0",
            "id": asked,
            "method": "tools/call",
            "params": {"name": "mesh_ask", "arguments": {"skill": "test.slow", "input": {"seconds": 30}}},
        }
    )
    time.sleep(1.5)  # the task is running on bob
    m.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": asked, "reason": "user"}})
    assert wait_for(flag), "cancelling the MCP request did not cancel the task on the peer"
    reply = m.request("ping")  # the loop still answers, and the cancelled call sent no reply
    assert reply["result"] == {}


def test_calls_run_concurrently(slow_peer, mcp):
    a, _, _ = slow_peer
    m = mcp(a)
    m.next_id += 1
    slow_id = m.next_id
    m.send(
        {
            "jsonrpc": "2.0",
            "id": slow_id,
            "method": "tools/call",
            "params": {"name": "mesh_ask", "arguments": {"skill": "test.slow", "input": {"seconds": 2}}},
        }
    )
    t0 = time.perf_counter()
    status = m.call("mesh_status")
    assert time.perf_counter() - t0 < 1.5  # not stuck behind the 2-second task
    assert "isError" not in status
    reply, _ = m.read_until(slow_id)
    assert reply["result"]["structuredContent"]["status"] == "completed"
