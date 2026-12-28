"""Task progress, long-polling and cancellation on a node (in process)."""

import itertools
import json
import sys
import threading
import time

import pytest
from helpers import process_alive

from agentmesh import skills
from agentmesh.config import PeerStore, load_settings
from agentmesh.server import HTTPError, Node

TOKEN = "t" * 40
HEADERS = {"x-agent-id": "agent-peer", "authorization": f"Bearer {TOKEN}"}
OTHER = {"x-agent-id": "agent-other", "authorization": f"Bearer {'o' * 40}"}


@pytest.fixture
def node(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTMESH_HOME", str(tmp_path))
    gate, step = threading.Event(), threading.Semaphore(0)
    seen = {"stopped": False, "ran": []}

    def block(inp):
        seen["ran"].append(inp.get("n"))
        gate.wait(10)
        return {"done": True}

    def steps(_inp):  # reports one progress line per release of `step`
        for n in range(1, 4):
            step.acquire(timeout=10)
            skills.progress(f"step {n}")
        return {"steps": 3}

    def until_cancelled(_inp):
        while not skills.cancelled():
            time.sleep(0.02)
        seen["stopped"] = True
        return {"late": "result"}

    for sid, fn in (("test.block", block), ("test.steps", steps), ("test.until_cancelled", until_cancelled)):
        monkeypatch.setitem(skills.REGISTRY, sid, skills.Skill(sid, sid, {}, fn, slow=True))
    peers = PeerStore(tmp_path / "peers.json")
    peers.put("agent-peer", {"status": "connected", "token_in": TOKEN, "allowed": ["*"]})
    peers.put("agent-other", {"status": "connected", "token_in": "o" * 40, "allowed": ["*"]})
    n = Node(load_settings(), peers, workers=4, slow_workers=2)
    n.test = {"gate": gate, "step": step, "seen": seen}
    yield n
    gate.set()
    for _ in range(3):
        step.release()
    n.shutdown()


def send(node, skill, **body):
    return node.on_task(HEADERS, {"skill": skill, "input": body.pop("input", {}), **body})


def poll(node, task, *, wait=5, after=None, headers=HEADERS):
    query = {"wait": str(wait)} | ({"after": str(after)} if after is not None else {})
    return node.on_task_get(headers, task["id"], query)


def in_flight(node):
    return node.limiter.in_flight.get("agent-peer", 0)


def test_long_poll_returns_as_soon_as_progress_moves(node):
    task = send(node, "test.steps")
    assert task["progress_seq"] == 0
    seen = []
    for _ in range(3):
        node.test["step"].release()
        t0 = time.perf_counter()
        task = poll(node, task, after=task["progress_seq"])
        assert time.perf_counter() - t0 < 1  # woke on the update, not at the 5 s timeout
        seen.append(task["progress"])
    assert seen == ["step 1", "step 2", "step 3"]
    assert poll(node, task, after=task["progress_seq"])["status"] == "completed"


def test_long_poll_waits_when_nothing_changes(node):
    task = send(node, "test.block")
    t0 = time.perf_counter()
    again = poll(node, task, wait=0.5, after=task["progress_seq"])
    assert 0.4 < time.perf_counter() - t0 < 2
    assert again["status"] in {"queued", "running"}
    assert poll(node, task, wait=0)["id"] == task["id"]  # no wait: answers at once


def test_cancel_a_running_task(node):
    task = send(node, "test.until_cancelled")
    time.sleep(0.2)
    assert node.tasks[task["id"]]["status"] == "running"
    cancelled = node.on_task_cancel(HEADERS, task["id"])
    assert cancelled["status"] == "cancelled"
    assert cancelled["error"] == "cancelled by the caller"
    for _ in range(50):
        if node.test["seen"]["stopped"] and in_flight(node) == 0:
            break
        time.sleep(0.05)
    assert node.test["seen"]["stopped"]  # the skill saw skills.cancelled()
    assert in_flight(node) == 0  # its slot is free again
    final = poll(node, task, wait=0)
    assert final["status"] == "cancelled"
    assert "result" not in final  # a result that arrives after the cancel is dropped


def test_cancel_a_queued_task_frees_its_slot_at_once(node):
    running = [send(node, "test.block", input={"n": n}) for n in (1, 2)]  # fill the slow pool
    queued = send(node, "test.block", input={"n": 3})
    time.sleep(0.2)
    assert node.tasks[queued["id"]]["status"] == "queued"
    assert in_flight(node) == 3
    assert node.on_task_cancel(HEADERS, queued["id"])["status"] == "cancelled"
    assert in_flight(node) == 2
    node.test["gate"].set()
    for task in running:
        assert poll(node, task)["status"] == "completed"
    assert 3 not in node.test["seen"]["ran"]  # the cancelled task never started


def test_cancel_after_the_end_changes_nothing(node):
    task = send(node, "echo", input={"x": 1}, wait=5)
    assert task["status"] == "completed"
    again = node.on_task_cancel(HEADERS, task["id"])
    assert again["status"] == "completed"
    assert again["result"] == {"x": 1}


def test_a_peer_cannot_see_or_cancel_another_peers_task(node):
    task = send(node, "test.block")
    for call in (lambda: node.on_task_cancel(OTHER, task["id"]), lambda: poll(node, task, wait=0, headers=OTHER)):
        with pytest.raises(HTTPError) as e:
            call()
        assert e.value.code == 404
    assert node.tasks[task["id"]]["status"] != "cancelled"


def test_cancel_stops_the_agent_process(node, tmp_path, monkeypatch):
    pid_file = tmp_path / "agent.pid"
    script = f"import os, time; open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
    monkeypatch.setattr(skills, "AGENT_COMMAND", [sys.executable, "-c", script])
    task = send(node, "agent.ask", input={"prompt": "take your time"})
    for _ in range(100):
        if pid_file.exists() and pid_file.read_text():
            break
        time.sleep(0.05)
    pid = int(pid_file.read_text())
    assert poll(node, task, wait=0)["progress"] == "agent started"
    node.on_task_cancel(HEADERS, task["id"])
    for _ in range(100):  # AGENT_POLL is 0.5 s; terminate is immediate
        if not process_alive(pid):
            break
        time.sleep(0.05)
    else:
        pytest.fail("the agent process is still running after cancel")
    for _ in range(50):
        if in_flight(node) == 0:
            break
        time.sleep(0.05)
    assert in_flight(node) == 0


def test_progress_outside_a_node_is_harmless():
    skills.progress("nobody is listening")
    assert skills.cancelled() is False


# ---------------------------------------------------------------- the client, and older peers


def test_client_paces_polling_and_explains_missing_cancel_on_an_older_peer(monkeypatch):
    """A 0.3 peer has no long-poll (no progress_seq) and no cancel endpoint."""
    from agentmesh import client

    calls = []
    states = iter(["running", "running", "completed"])

    def old_peer(_settings, _peer, method, path, _body=None):
        calls.append((method, path, time.perf_counter()))
        if path.endswith("/cancel"):
            raise client.MeshError("https://old.test:7777/a2a/tasks/t1/cancel: 404 not found")
        return {"id": "t1", "status": next(states)}  # no progress_seq: an old node

    monkeypatch.setattr(client, "peer_call", old_peer)
    peer = {"id": "agent-old"}
    task = client.follow_task(None, peer, {"id": "t1", "status": "queued"}, wait=10)
    assert task["status"] == "completed"
    assert all("?" not in path for _, path, _ in calls)  # no query an old node wouldn't know
    gaps = [b[2] - a[2] for a, b in itertools.pairwise(calls)]
    assert all(g >= 0.4 for g in gaps)  # paced, not a busy loop
    with pytest.raises(client.MeshError, match="without cancellation"):
        client.cancel_task(None, peer, "t1")


def _json_in(output: str) -> dict:
    """The JSON object the CLI printed (progress lines go to stderr, around it)."""
    return json.loads(output[output.index("{") : output.rindex("}") + 1])


def test_cli_task_and_cancel(slow_peer):
    from helpers import wait_for

    a, b, flag = slow_peer
    out = a.cli("ask", "test.slow", "--input", '{"seconds": 30}', "--peer", b.id, "--wait", "1", check=False)
    task = _json_in(out)
    assert task["status"] == "running"
    assert f"agentmesh task {b.id} {task['id']}" in out  # tells you how to follow it
    checked = _json_in(a.cli("task", b.id, task["id"], check=False))
    assert checked["status"] == "running"
    assert checked["progress"].startswith("step ")
    cancelled = _json_in(a.cli("cancel", b.id, task["id"]))
    assert cancelled["status"] == "cancelled"
    assert wait_for(flag)


def test_wait_covers_the_whole_exchange(monkeypatch):
    """The first request can be held up to POLL_SLICE; it counts toward `wait`."""
    from agentmesh import client

    def slow_peer(_settings, _peer, method, path, body=None):
        time.sleep(min((body or {}).get("wait", 0), 2.0) if method == "POST" else 0.2)
        return {"id": "t1", "status": "running", "progress_seq": 0}

    monkeypatch.setattr(client, "peer_call", slow_peer)
    t0 = time.perf_counter()
    task = client.send_task(None, {"id": "p", "status": "connected"}, "x", {}, wait=1)
    assert task["status"] == "running"
    assert time.perf_counter() - t0 < 1.5


# ---------------------------------------------------------------- input checks and error codes


def test_bad_input_fails_at_once_without_running_the_skill(node, monkeypatch):
    ran = []
    sk = skills.Skill("test.typed", "typed", {"n": "integer", "note": "string (optional)"}, ran.append)
    monkeypatch.setitem(skills.REGISTRY, sk.id, sk)
    task = send(node, sk.id, input={"note": 3})
    assert task["status"] == "failed" and task["error_code"] == "bad_input"
    assert task["error"] == (
        "bad input for test.typed: missing field `n`; `note` must be string, got integer. "
        "It takes: n (integer), note (string, optional)"
    )
    assert ran == [] and in_flight(node) == 0
    assert poll(node, task, wait=0)["error_code"] == "bad_input"  # the caller can look it up again
    assert send(node, sk.id, input={"n": 1}, wait=5)["status"] == "completed"


def test_failed_tasks_carry_the_skill_s_code(node, monkeypatch):
    def lookup(_inp):
        raise skills.SkillError("not_found", "no such file")

    def crash(_inp):
        raise RuntimeError("boom")

    for sid, fn in (("test.lookup", lookup), ("test.crash", crash)):
        monkeypatch.setitem(skills.REGISTRY, sid, skills.Skill(sid, sid, {}, fn))
    found = send(node, "test.lookup", wait=5)
    assert (found["status"], found["error_code"], found["error"]) == ("failed", "not_found", "SkillError: no such file")
    crashed = send(node, "test.crash", wait=5)
    assert (crashed["error_code"], crashed["error"]) == ("skill_failed", "RuntimeError: boom")


def test_cancelled_tasks_say_so_in_their_code(node):
    task = send(node, "test.block")
    assert node.on_task_cancel(HEADERS, task["id"])["error_code"] == "cancelled"
