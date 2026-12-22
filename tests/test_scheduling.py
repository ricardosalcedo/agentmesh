"""Scheduling on a node: slow skills (models, agents) must not hold up quick ones."""

import threading
import time

import pytest

from agentmesh import skills
from agentmesh.config import PeerStore, load_settings
from agentmesh.server import Node

TOKEN = "t" * 40
HEADERS = {"x-agent-id": "agent-peer", "authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def node(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTMESH_HOME", str(tmp_path))
    gate = threading.Event()

    def block(_inp):
        gate.wait(10)
        return {"done": True}

    monkeypatch.setitem(skills.REGISTRY, "test.block", skills.Skill("test.block", "blocks", {}, block, slow=True))
    peers = PeerStore(tmp_path / "peers.json")
    peers.put("agent-peer", {"status": "connected", "token_in": TOKEN, "allowed": ["*"]})
    n = Node(load_settings(), peers, workers=4, slow_workers=2)
    yield n
    gate.set()
    n.shutdown()


def test_quick_skills_do_not_wait_behind_slow_ones(node):
    slow = [node.on_task(HEADERS, {"skill": "test.block", "input": {}}) for _ in range(6)]  # more than all workers
    t0 = time.perf_counter()
    quick = node.on_task(HEADERS, {"skill": "echo", "input": {"ping": 1}, "wait": 5})
    assert quick["status"] == "completed"
    assert quick["result"] == {"ping": 1}
    assert time.perf_counter() - t0 < 1  # not queued behind the six blocked tasks
    assert all(t["status"] in {"queued", "running"} for t in slow)


def test_slow_skills_are_capped_at_the_slow_pool_size(node):
    for _ in range(5):
        node.on_task(HEADERS, {"skill": "test.block", "input": {}})
    time.sleep(0.3)
    running = [t for t in node.tasks.values() if t["status"] == "running"]
    assert len(running) == 2  # the rest wait their turn


def test_agent_and_llm_skills_are_marked_slow():
    assert skills.REGISTRY["agent.ask"].slow
    assert all(s.slow for sid, s in skills.REGISTRY.items() if sid.startswith("llm."))
    assert not any(skills.REGISTRY[s].slow for s in ("echo", "text.stats", "time.now"))
