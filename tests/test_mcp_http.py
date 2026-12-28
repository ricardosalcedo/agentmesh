"""`agentmesh mcp --http`: the MCP tools over HTTP, behind a token, for callers on other machines."""

import http.client
import json
import os
import threading

import pytest

from agentmesh import client, mcp, mcp_http
from agentmesh.config import PeerStore

TOKEN = "k" * 40


@pytest.fixture
def endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTMESH_HOME", str(tmp_path))
    monkeypatch.setattr(mcp, "POLICY", mcp.Policy())
    server = mcp_http.make_server("127.0.0.1", 0, TOKEN, mcp_http.parse_skills(None))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


def post(port, body, *, token=TOKEN, path="/mcp", method="POST"):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    headers = {"Content-Type": "application/json"} | ({"Authorization": f"Bearer {token}"} if token else {})
    conn.request(method, path, body=data if method == "POST" else None, headers=headers)
    resp = conn.getresponse()
    raw = resp.read()
    return resp.status, (json.loads(raw) if raw else None), resp


def rpc(port, method, params=None, mid=1):
    return post(port, {"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}})


def test_initialize_and_list_tools(endpoint):
    status, body, resp = rpc(endpoint, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
    assert status == 200 and resp.getheader("Content-Type") == "application/json"
    assert body["result"]["serverInfo"]["name"] == "agentmesh"
    names = {t["name"] for t in rpc(endpoint, "tools/list")[1]["result"]["tools"]}
    assert names == {"mesh_status", "mesh_peers", "mesh_discover", "mesh_ask", "mesh_task", "mesh_cancel"}


@pytest.mark.parametrize("token", [None, "", "wrong" * 10, TOKEN + "x"])
def test_requests_without_the_token_are_refused(endpoint, token):
    status, body, resp = post(endpoint, {"jsonrpc": "2.0", "id": 1, "method": "ping"}, token=token)
    assert status == 401 and resp.getheader("WWW-Authenticate") == "Bearer"
    assert "result" not in body


def test_only_post_to_the_mcp_path(endpoint):
    assert post(endpoint, {}, path="/other")[0] == 404
    status, _, resp = post(endpoint, b"", method="GET")
    assert status == 405 and resp.getheader("Allow") == "POST"


@pytest.mark.parametrize(
    ("body", "status"),
    [
        (b"{not json", 400),
        (b"[]", 400),  # no batches
        (json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode(), 202),
        (json.dumps({"jsonrpc": "2.0", "id": 9, "result": {}}).encode(), 202),  # a client's response
    ],
)
def test_bodies_that_get_no_tool_result(endpoint, body, status):
    assert post(endpoint, body)[0] == status


def test_body_size_is_capped(endpoint):
    assert post(endpoint, b"x" * (mcp_http.MAX_BODY + 1))[0] == 413


def test_mesh_ask_is_limited_to_the_allowed_skills(endpoint):
    status, body, _ = rpc(
        endpoint, "tools/call", {"name": "mesh_ask", "arguments": {"skill": "agent.ask", "input": {}}}
    )
    result = body["result"]
    assert status == 200 and result["isError"] is True
    assert (
        "agent.ask can't be asked for from this endpoint; it allows: echo, text.stats" in result["content"][0]["text"]
    )


def test_mesh_peers_only_shows_the_allowed_skills(endpoint, tmp_path, monkeypatch):
    monkeypatch.setattr(client, "refresh_cards", lambda *_a, **_k: None)
    card = {"skills": [{"id": "echo"}, {"id": "agent.ask"}, {"id": "text.stats"}, "junk"]}
    PeerStore(tmp_path / "peers.json").put("agent-bob", {"status": "connected", "card": card})
    result = rpc(endpoint, "tools/call", {"name": "mesh_peers", "arguments": {}})[1]["result"]
    [peer] = result["structuredContent"]["peers"]
    assert [s["id"] for s in peer["skills"]] == ["echo", "text.stats"]


def test_waits_stay_under_the_tunnel_timeout(endpoint, monkeypatch):
    seen = {}

    def fake_ask(*_a, wait, **_k):
        seen["wait"] = wait
        return {"peer": "agent-bob", "id": "t1", "status": "completed", "result": {}}

    monkeypatch.setattr(client, "ask", fake_ask)
    args = {"skill": "echo", "input": {}, "wait_seconds": 300}
    assert "isError" not in rpc(endpoint, "tools/call", {"name": "mesh_ask", "arguments": args})[1]["result"]
    assert seen["wait"] == mcp_http.MAX_WAIT


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.20", "::", "example.com"])  # noqa: S104 - refused, never bound
def test_only_loopback_addresses(host):
    with pytest.raises(mcp_http.SetupError, match="isn't a loopback address"):
        mcp_http.check_host(host)


def test_loopback_addresses_are_fine():
    for host in ("127.0.0.1", "::1", "localhost"):
        assert mcp_http.check_host(host) == host


def test_token_is_made_once_and_kept_private(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTMESH_HOME", str(tmp_path))
    monkeypatch.delenv("AGENTMESH_MCP_TOKEN", raising=False)
    with pytest.raises(mcp_http.SetupError, match="no token yet"):
        mcp_http.load_token(create=False)
    token = mcp_http.load_token()
    assert len(token) >= mcp_http.MIN_TOKEN
    assert mcp_http.load_token() == token == mcp_http.load_token(create=False)
    if os.name == "posix":
        assert mcp_http.token_file().stat().st_mode & 0o777 == 0o600


def test_token_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTMESH_HOME", str(tmp_path))
    monkeypatch.setenv("AGENTMESH_MCP_TOKEN", "e" * 32)
    assert mcp_http.load_token() == "e" * 32
    assert not mcp_http.token_file().exists()
    monkeypatch.setenv("AGENTMESH_MCP_TOKEN", "short")
    with pytest.raises(mcp_http.SetupError, match="at least 32"):
        mcp_http.load_token()


def test_allow_skills():
    assert mcp_http.parse_skills(None) == {"echo", "text.stats"}
    assert mcp_http.parse_skills(" echo , llm.ask ,") == {"echo", "llm.ask"}
    with pytest.raises(mcp_http.SetupError):
        mcp_http.parse_skills(" , ")


def test_stdio_has_no_limits():
    assert mcp.Policy().skills is None and mcp.Policy().max_wait == mcp.MAX_WAIT
