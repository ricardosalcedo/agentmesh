"""peers.json is shared by the running node and CLI commands: no process may lose another's update."""

import json
import multiprocessing
import os
import socket
from pathlib import Path

from helpers import NodeProc

from agentmesh.config import PeerStore


def _writer(path: str, name: str, count: int, start) -> None:
    start.wait()
    store = PeerStore(Path(path))
    for i in range(count):
        store.put(f"{name}-{i}", {"name": name, "status": "connected"})


def test_concurrent_processes_never_lose_updates(tmp_path):
    path = tmp_path / "peers.json"
    ctx = multiprocessing.get_context("spawn")  # separate processes, like `serve` and `connect`
    start = ctx.Event()
    procs = [ctx.Process(target=_writer, args=(str(path), f"w{n}", 25, start)) for n in range(4)]
    for p in procs:
        p.start()
    start.set()
    for p in procs:
        p.join(60)
        assert p.exitcode == 0
    peers = json.loads(path.read_text())
    assert len(peers) == 100, f"lost {100 - len(peers)} of 100 updates"
    assert all(p["name"] for p in peers.values())


def test_writes_leave_no_temp_files_and_stay_private(tmp_path):
    store = PeerStore(tmp_path / "peers.json")
    store.put("a", {"token_in": "secret"})
    store.block("a")
    store.remove("a")
    left = sorted(p.name for p in tmp_path.iterdir())
    assert left == ["peers.json", "peers.json.lock"]
    for name in left:
        assert os.stat(tmp_path / name).st_mode & 0o077 == 0


def test_test_nodes_move_off_a_taken_port(tmp_path):
    """The test helper's own retry: a port taken before the node starts isn't a failure."""
    with socket.socket() as taken:
        taken.bind(("0.0.0.0", 0))  # noqa: S104 - where test nodes listen
        taken.listen()
        port = taken.getsockname()[1]
        node = NodeProc(tmp_path, "mover", port=port)
        try:
            assert node.port != port
            assert node.card["url"] == node.url
        finally:
            node.stop()
