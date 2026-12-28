"""`agentmesh mcp --http`: the MCP tools over HTTP, behind a token, for callers on other machines."""

import http.client
import json
import os
import socket
import ssl
import threading
import time

import pytest

from agentmesh import client, mcp, mcp_http
from agentmesh.config import PeerStore, load_settings
from agentmesh.identity import fingerprint_of_cert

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
    assert names == {"mesh_status", "mesh_peers", "mesh_ask", "mesh_task", "mesh_cancel"}  # no LAN discovery


def test_mesh_discover_is_not_offered(endpoint):
    body = rpc(endpoint, "tools/call", {"name": "mesh_discover", "arguments": {}})[1]
    assert body["error"]["message"] == "unknown tool: mesh_discover"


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
    # Only announce the size: the server answers from the header without reading the body, so
    # sending a real 1 MB body races its reply (the client can hit a closed socket).
    conn = http.client.HTTPConnection("127.0.0.1", endpoint, timeout=10)
    conn.putrequest("POST", "/mcp")
    conn.putheader("Authorization", f"Bearer {TOKEN}")
    conn.putheader("Content-Length", str(mcp_http.MAX_BODY + 1))
    conn.endheaders()
    assert conn.getresponse().status == 413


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


def test_callers_follow_and_cancel_only_their_own_tasks(endpoint, monkeypatch):
    task = {"peer": "agent-bob", "id": "mine", "skill": "echo", "status": "running"}
    monkeypatch.setattr(client, "ask", lambda *_a, **_k: dict(task))
    monkeypatch.setattr(client, "get_task", lambda *_a, **_k: dict(task, status="completed", result={}))
    rpc(endpoint, "tools/call", {"name": "mesh_ask", "arguments": {"skill": "echo", "input": {}}})

    def follow(task_id):
        args = {"peer": "agent-bob", "task_id": task_id}
        return rpc(endpoint, "tools/call", {"name": "mesh_task", "arguments": args})[1]["result"]

    assert follow("mine")["structuredContent"]["status"] == "completed"
    other = follow("the-users-own")  # e.g. an agent.ask the user started over stdio
    assert other["isError"] is True
    assert "no task the-users-own on agent-bob was started from this endpoint" in other["content"][0]["text"]
    args = {"peer": "agent-bob", "task_id": "the-users-own"}
    cancel = rpc(endpoint, "tools/call", {"name": "mesh_cancel", "arguments": args})[1]["result"]
    assert cancel["isError"] is True and "started from this endpoint" in cancel["content"][0]["text"]


def test_remembered_tasks_are_bounded():
    policy = mcp.Policy(skills=frozenset({"echo"}))
    for n in range(mcp.MAX_REMEMBERED + 5):
        policy.remember({"peer": "p", "id": str(n)})
    assert len(policy.started) == mcp.MAX_REMEMBERED
    assert not policy.owns("p", "0") and policy.owns("p", str(mcp.MAX_REMEMBERED + 4))


def test_slow_clients_and_connection_floods_are_bounded(endpoint):
    assert mcp_http.Handler.timeout == mcp_http.SOCKET_TIMEOUT
    assert mcp_http._Server.max_connections == mcp_http.MAX_CONNECTIONS


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.20", "::", "example.com"])  # noqa: S104 - refused, never bound
def test_only_loopback_addresses(host):
    with pytest.raises(mcp_http.SetupError, match="isn't a loopback address"):
        mcp_http.check_host(host)


def test_loopback_addresses_are_fine():
    for host in ("127.0.0.1", "::1", "localhost"):
        assert mcp_http.check_host(host) == host


def test_other_addresses_need_tls():
    assert mcp_http.check_host("0.0.0.0", tls=True) == "0.0.0.0"  # noqa: S104 - checked, never bound


def test_health_check_needs_no_token(endpoint):
    status, body, _ = post(endpoint, b"", path="/healthz", method="GET", token=None)
    assert (status, body) == (200, {"ok": True})


def test_tls_mode_serves_the_node_s_key(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTMESH_HOME", str(tmp_path))
    monkeypatch.setattr(mcp, "POLICY", mcp.Policy())
    server = mcp_http.make_server("127.0.0.1", 0, TOKEN, mcp_http.parse_skills(None), tls=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        ctx = ssl.create_default_context()
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE  # self-signed, as a load balancer sees it
        conn = http.client.HTTPSConnection("127.0.0.1", port, timeout=10, context=ctx)
        conn.connect()
        assert fingerprint_of_cert(conn.sock.getpeercert(binary_form=True)) == load_settings().fingerprint
        assert conn.sock.version() == "TLSv1.3"
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"})
        conn.request("POST", "/mcp", body=body, headers={"Authorization": f"Bearer {TOKEN}"})
        assert json.loads(conn.getresponse().read())["result"] == {}
    finally:
        server.shutdown()
        server.server_close()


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
    policy = mcp.Policy()
    assert policy.skills is None and policy.tools is None and policy.max_wait == mcp.MAX_WAIT
    assert policy.owns("any-peer", "any-task") and policy.tool_allowed("mesh_discover")


def test_a_client_that_trickles_its_request_is_cut_off(endpoint, monkeypatch):
    monkeypatch.setattr(mcp_http, "REQUEST_DEADLINE", 1.0)
    with socket.create_connection(("127.0.0.1", endpoint), timeout=5) as slow:
        slow.sendall(b"POST /mcp HTTP/1.1\r\n")
        started, closed = time.monotonic(), False
        while time.monotonic() - started < 5:
            try:
                slow.sendall(b"X")  # one header byte at a time, each well inside the socket timeout
            except OSError:
                closed = True
                break
            time.sleep(0.2)
        assert closed and time.monotonic() - started < 3
    assert post(endpoint, b"", path="/healthz", method="GET", token=None)[0] == 200  # the slot came back


def test_the_deadline_doesnt_cut_a_long_tool_call(endpoint, monkeypatch):
    monkeypatch.setattr(mcp_http, "REQUEST_DEADLINE", 0.5)

    def slow_ask(*_a, **_k):
        time.sleep(1.5)  # waiting on a peer, after the request was read
        return {"peer": "agent-bob", "id": "t1", "status": "completed", "result": {"ok": 1}}

    monkeypatch.setattr(client, "ask", slow_ask)
    args = {"skill": "echo", "input": {}}
    result = rpc(endpoint, "tools/call", {"name": "mesh_ask", "arguments": args})[1]["result"]
    assert result["structuredContent"]["result"] == {"ok": 1}


def test_a_task_is_tracked_even_when_mesh_ask_breaks_off(endpoint, monkeypatch):
    task = {"peer": "agent-bob", "id": "accepted", "skill": "echo", "status": "running"}

    def accepted_then_lost(*_a, on_update, **_k):
        on_update(dict(task))  # the peer took the task...
        raise client.MeshError("connection lost")  # ...and then the wait broke off

    monkeypatch.setattr(client, "ask", accepted_then_lost)
    monkeypatch.setattr(client, "get_task", lambda *_a, **_k: dict(task))
    failed = rpc(endpoint, "tools/call", {"name": "mesh_ask", "arguments": {"skill": "echo", "input": {}}})
    assert failed[1]["result"]["isError"] is True
    args = {"peer": "agent-bob", "task_id": "accepted"}
    followed = rpc(endpoint, "tools/call", {"name": "mesh_task", "arguments": args})[1]["result"]
    assert followed["structuredContent"]["status"] == "running"  # the caller can still reach it
