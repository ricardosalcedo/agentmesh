"""AgentMesh swarm simulation: many real nodes, simulated agents, checked invariants.

Starts N real nodes on localhost (each its own process, key, home and port), pairs them
over a random graph with verified fingerprints, and gives each node a simulated agent
that drives it through the MCP server (`agentmesh mcp`), the way an agent harness would.

It costs nothing to run: LLM skills are disabled and agent.ask runs tools/sim_agent.py,
a local stub with random latency and crashes. Nodes bind 127.0.0.1 and LAN discovery is
off, so nothing leaves the machine. Nodes, tasks and wall-clock time are capped.

Scenarios, in order, and what must hold (anything else is reported as a bug):
  steady        every agent sends tasks it picked from what its peers offer: every
                completed result is correct, nothing hangs
  churn         two nodes stop mid-traffic: callers fail over or get a clear error
  permissions   owners restrict a peer to `echo`: agent.ask is denied, echo still works
  interception  an impostor with a new key answers at a node's address: every caller
                refuses ("key changed") and the impostor receives no task
  flood         one peer fires 60 tasks at a node at once: it is rate-limited, while a
                polite neighbour of that node keeps getting answers
  cancel        a peer starts long agent.ask runs, gets "running" back, and cancels them:
                each is reported cancelled, the agent process on the other node is
                stopped, and that node's agent slots are free for the next task

Usage:
    python tools/swarm.py [--nodes 16] [--tasks 25] [--seed 7] [--out report.json]
Exit status 1 if any invariant broke. CI runs it on every pull request (ci.yml, `swarm`).
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import random
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
WORDS = [
    "agents",
    "mesh",
    "peers",
    "trust",
    "keys",
    "tasks",
    "skills",
    "route",
    "verify",
    "answer",
    "summary",
    "result",
    "network",
    "local",
    "remote",
]
MAX_NODES, MAX_TASKS = 40, 200
BUG_OUTCOMES = {
    "WRONG_RESULT",
    "PERMISSION_BUG",
    "INTERCEPTION_BUG",
    "FAIRNESS_BUG",
    "RATE_LIMIT_BUG",
    "CANCEL_BUG",
    "ROTATION_BUG",
    "hung",
}


def is_bug(outcome: str) -> bool:
    """A broken invariant. Any outcome named *_BUG counts, so a new scenario can't be missed."""
    return outcome in BUG_OUTCOMES or outcome.endswith("_BUG")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# ---------------------------------------------------------------- nodes


class Node:
    """A real node: `agentmesh init` + `agentmesh serve`, in its own home directory."""

    def __init__(self, root: Path, name: str, *, agent: bool, plugin: bool, port: int | None = None):
        self.name = name
        self.home = root / name
        self.port = port or free_port()
        self.url = f"https://127.0.0.1:{self.port}"
        self.env = {
            **os.environ,
            "AGENTMESH_HOME": str(self.home),
            "PYTHONPATH": str(REPO),
            "AGENTMESH_DISABLE_LLM": "1",  # never call a model API
            "AGENTMESH_AGENT_TIMEOUT": "20",
            "SIM_AGENT_FAIL_RATE": os.environ.get("SIM_AGENT_FAIL_RATE", "0.1"),
            "SIM_AGENT_PID_DIR": str(self.home),
        }
        args = ["init", "--name", name, "--port", str(self.port), "--public-url", self.url, "--auto-accept"]
        if agent:
            args += ["--agent-command", f"{shlex.quote(sys.executable)} {shlex.quote(str(HERE / 'sim_agent.py'))}"]
        self.cli(*args)
        cfg = json.loads((self.home / "node.json").read_text())
        cfg["host"] = "127.0.0.1"  # loopback only
        (self.home / "node.json").write_text(json.dumps(cfg))
        if plugin:
            shutil.copy(REPO / "examples" / "upper.py", self.home / "skills" / "upper.py")
        self.proc: subprocess.Popen[bytes] | None = None
        self.id = self.fingerprint = ""
        self.start()

    def cli(self, *args: str) -> str:
        r = subprocess.run(  # noqa: S603 - our own CLI, fixed arguments
            [sys.executable, "-m", "agentmesh.cli", *args],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if r.returncode:
            raise RuntimeError(f"{self.name} {args[0]}: {r.stdout}{r.stderr}")
        return r.stdout + r.stderr

    def start(self) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "agentmesh.cli", "serve", "--no-discovery"],
            env=self.env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        card = json.loads(self.cli("card"))
        self.id, self.fingerprint = card["id"], card["fingerprint"]
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=1):
                    return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError(f"{self.name} did not start")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def peer_status(self, other: Node) -> str | None:
        try:
            status = json.loads((self.home / "peers.json").read_text()).get(other.id, {}).get("status")
        except FileNotFoundError:
            return None
        return str(status) if status else None


def _alive_windows(pid: int) -> bool:
    import ctypes

    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def process_alive(pid: int) -> bool:
    """Whether a process is still running, on every platform (tests use it too)."""
    if sys.platform == "win32":  # on Windows os.kill(pid, 0) sends Ctrl-C (CTRL_C_EVENT is 0): ask the kernel
        return _alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# ---------------------------------------------------------------- simulated agents (MCP clients)


class Agent:
    """One simulated agent harness, talking to its node's `agentmesh mcp` over stdio."""

    def __init__(self, node: Node):
        self.node = node
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "agentmesh.cli", "mcp"],
            env=node.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        self.lines: queue.Queue[str] = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self.next_id = 0
        self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "swarm"}})

    def _read(self) -> None:
        if self.proc.stdout:
            for line in self.proc.stdout:
                self.lines.put(line)

    def rpc(self, method: str, params: dict[str, Any], timeout: float = 90) -> dict[str, Any]:
        if not self.proc.stdin:
            raise RuntimeError("MCP server stdin closed")
        self.next_id += 1
        msg = {"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params}
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()
        reply: dict[str, Any] = json.loads(self.lines.get(timeout=timeout))
        return reply

    def tool(self, name: str, **args: object) -> dict[str, Any]:
        result: dict[str, Any] = self.rpc("tools/call", {"name": name, "arguments": args})["result"]
        return result

    def ask(self, skill: str, payload: dict[str, Any], **kw: object) -> tuple[bool, str, dict[str, Any]]:
        """mesh_ask; returns (ok, text, structuredContent)."""
        res = self.tool("mesh_ask", skill=skill, input=payload, **kw)
        return not res.get("isError"), res["content"][0]["text"], res.get("structuredContent") or {}

    def close(self) -> None:
        if self.proc.stdin:
            self.proc.stdin.close()
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            self.proc.kill()


# ---------------------------------------------------------------- tasks and their expected results


def sentence(rng: random.Random) -> str:
    return " ".join(rng.choice(WORDS) for _ in range(rng.randint(3, 12))) + "."


def make_task(rng: random.Random, offered: set[str]) -> tuple[str, dict[str, Any], Callable[[Any], bool]]:
    """Pick a skill some peer offers; return (skill, input, check for the result)."""
    weights = {"text.stats": 4, "echo": 3, "agent.ask": 3, "text.upper": 2, "time.now": 1}
    choices = [s for s in weights if s in offered]
    if rng.random() < 0.04 or not choices:  # an agent occasionally asks for something nobody has
        return "translate.klingon", {"text": "qapla"}, lambda _r: True
    skill = rng.choices(choices, [weights[s] for s in choices])[0]
    text = sentence(rng)
    if skill == "text.stats":
        words = len(re.findall(r"[A-Za-z0-9']+", text.lower()))
        return skill, {"text": text}, lambda r: isinstance(r, dict) and r.get("words") == words
    if skill == "echo":
        payload = {"msg": text, "n": rng.randint(0, 999)}
        return skill, payload, lambda r: r == payload
    if skill == "agent.ask":
        answer = f"sim-agent: {len(text.split())} words; reversed: {' '.join(reversed(text.split()))}"
        return skill, {"prompt": text}, lambda r: isinstance(r, dict) and r.get("answer") == answer
    if skill == "text.upper":
        return skill, {"text": text}, lambda r: r == {"text": text.upper()}
    return skill, {}, lambda r: isinstance(r, dict) and "utc" in r


def classify(ok: bool, text: str, out: dict[str, Any], check: Callable[[Any], bool]) -> str:
    if ok:
        return "ok" if check(out.get("result")) else "WRONG_RESULT"
    for needle, outcome in (
        ("no connected peer offers", "no_provider"),
        ("not allowed", "denied"),
        ("key changed", "key_mismatch"),
        ("rate limit", "rate_limited"),
        ("in flight", "rate_limited"),
    ):
        if needle in text:
            return outcome
    return "skill_failed" if out.get("status") == "failed" else "error"


# ---------------------------------------------------------------- the swarm


@dataclass
class Config:
    nodes: int = 16
    tasks: int = 25
    degree: int = 4
    seed: int = 7
    max_seconds: int = 600


@dataclass
class Swarm:
    cfg: Config
    root: Path = field(default_factory=lambda: Path(tempfile.mkdtemp(prefix="agentmesh-swarm-")))
    nodes: list[Node] = field(default_factory=list)
    agents: list[Agent] = field(default_factory=list)
    edges: set[tuple[int, int]] = field(default_factory=set)
    rows: list[dict[str, Any]] = field(default_factory=list)
    events: list[str] = field(default_factory=list)
    stop: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    t0: float = field(default_factory=time.time)
    restricted: set[tuple[int, int]] = field(default_factory=set)  # (provider, caller) limited to echo

    def __post_init__(self) -> None:
        self.rng = random.Random(self.cfg.seed)  # noqa: S311 - simulation, not security

    def log(self, msg: str) -> None:
        self.events.append(f"{time.time() - self.t0:6.1f}s {msg}")
        print(self.events[-1], flush=True)

    def record(self, **row: Any) -> None:
        with self.lock:
            self.rows.append(row)

    def neighbours(self, i: int) -> list[int]:
        return sorted({b for a, b in self.edges if a == i} | {a for a, b in self.edges if b == i})

    # -- setup

    def build(self) -> None:
        n = self.cfg.nodes
        for i in range(n):  # half the nodes run a (simulated) agent, a third carry a plugin skill
            self.nodes.append(Node(self.root, f"n{i:02d}", agent=i % 2 == 0, plugin=i % 3 == 0))
        self.edges = {(i, (i + 1) % n) for i in range(n)}  # a ring keeps the graph connected
        while len(self.edges) < n * self.cfg.degree // 2:
            a, b = self.rng.sample(range(n), 2)
            if (b, a) not in self.edges:
                self.edges.add((a, b))
        for a, b in sorted(self.edges):
            self.nodes[a].cli("connect", self.nodes[b].url, "--fingerprint", self.nodes[b].fingerprint)
        deadline = time.time() + 30
        while any(self._unpaired()) and time.time() < deadline:
            time.sleep(0.2)
        if any(self._unpaired()):
            raise RuntimeError("pairing did not complete")
        self.agents = [Agent(node) for node in self.nodes]
        self.log(f"{n} nodes, {len(self.edges)} links paired with verified fingerprints")

    def _unpaired(self) -> list[tuple[int, int]]:
        nodes = self.nodes
        return [
            (a, b)
            for a, b in self.edges
            if nodes[a].peer_status(nodes[b]) != "connected" or nodes[b].peer_status(nodes[a]) != "connected"
        ]

    # -- load

    def drive(self, agent: Agent, count: int, seed: int, phase: str) -> None:
        rng = random.Random(seed)  # noqa: S311 - simulation, not security
        peers = agent.tool("mesh_peers")["structuredContent"]["peers"]
        offered = {s["id"] for p in peers for s in p["skills"]}
        for _ in range(count):
            if self.stop.is_set():
                return
            skill, payload, check = make_task(rng, offered)
            started = time.perf_counter()
            try:
                ok, text, out = agent.ask(skill, payload, wait_seconds=20)
            except queue.Empty:
                self.record(phase=phase, skill=skill, outcome="hung", ms=None)
                continue
            outcome = classify(ok, text, out, check)
            self.record(
                phase=phase,
                skill=skill,
                outcome=outcome,
                ms=(time.perf_counter() - started) * 1000,
                peer=out.get("peer"),
                detail=None if outcome == "ok" else text[:200],
            )
            time.sleep(rng.uniform(0, 0.05))

    def load(self, phase: str, agents: list[Agent], count: int, during: Callable[[], None] | None = None) -> None:
        threads = [
            threading.Thread(target=self.drive, args=(a, count, self.cfg.seed * 1000 + i, phase), daemon=True)
            for i, a in enumerate(agents)
        ]
        for t in threads:
            t.start()
        if during:
            during()
        for t in threads:
            t.join()
        self.log(f"{phase}: {sum(1 for r in self.rows if r['phase'] == phase)} tasks")

    # -- scenarios

    def steady(self) -> None:
        self.load("steady", self.agents, self.cfg.tasks)

    def churn(self) -> None:
        down = self.rng.sample(range(1, self.cfg.nodes), 2)

        def stop_some() -> None:
            time.sleep(0.3)
            for i in down:
                self.nodes[i].stop()
            self.log(f"churn: stopped {[self.nodes[i].name for i in down]} mid-traffic")

        live = [a for i, a in enumerate(self.agents) if i not in down]
        self.load("churn", live, max(10, self.cfg.tasks), during=stop_some)
        for i in down:
            self.nodes[i].start()

    def permissions(self) -> None:
        providers: set[int] = set()
        for a, b in sorted(self.edges):
            if a % 2 or a in providers:  # only nodes running agent.ask, one restriction each
                continue
            providers.add(a)
            provider, caller = self.nodes[a], self.agents[b]
            provider.cli("allow", caller.node.id, "echo")
            self.restricted.add((a, b))
            ok, text, _ = caller.ask("agent.ask", {"prompt": "may I?"}, peer=provider.id, wait_seconds=10)
            self.record(
                phase="permissions", skill="agent.ask", outcome="ok" if "not allowed" in text else "PERMISSION_BUG"
            )
            ok, text, _ = caller.ask("echo", {"ping": 1}, peer=provider.id, wait_seconds=10)
            self.record(phase="permissions", skill="echo", outcome="ok" if ok else "PERMISSION_BUG", detail=text[:200])
        self.log(f"permissions: {len(providers)} owners restricted a peer to echo")

    def interception(self) -> None:
        victim = self.nodes[1]
        callers = self.neighbours(1)
        victim.stop()
        impostor = Node(self.root, "impostor", agent=False, plugin=False, port=victim.port)
        for c in callers:
            _, text, _ = self.agents[c].ask("echo", {"secret": "x"}, peer=victim.id)
            outcome = "ok" if "key changed" in text else "INTERCEPTION_BUG"
            self.record(phase="interception", skill="echo", outcome=outcome, detail=text[:200])
        audit = impostor.home / "audit.log"
        received = audit.exists() and '"task' in audit.read_text()  # pinning aborts before any request
        self.record(phase="interception", skill="-", outcome="INTERCEPTION_BUG" if received else "ok")
        impostor.stop()
        victim.start()
        self.log(f"interception: {len(callers)} callers refused the impostor; it received a task: {received}")

    def fresh(self, i: int) -> Node:
        """Restart node i, so every peer starts with a full rate-limit budget there (limits are
        in memory). Without this, a peer's own traffic in earlier phases can use its budget up."""
        self.nodes[i].stop()
        self.nodes[i].start()
        return self.nodes[i]

    def flood(self) -> None:
        target = self.fresh(0)
        flooder_i, polite_i = self.neighbours(0)[:2]
        flooders = [Agent(self.nodes[flooder_i]) for _ in range(6)]  # one MCP pipe each, in parallel
        self.agents.extend(flooders)
        results: list[str] = []

        def burst(ag: Agent) -> None:
            for _ in range(10):
                ok, text, _ = ag.ask("echo", {"spam": 1}, peer=target.id, wait_seconds=5)
                results.append("ok" if ok else "rate_limited" if "429" in text else "error")

        threads = [threading.Thread(target=burst, args=(f,)) for f in flooders]
        for t in threads:
            t.start()
        polite_errors = []
        for _ in range(10):
            ok, text, _ = self.agents[polite_i].ask("echo", {"hi": 1}, peer=target.id, wait_seconds=5)
            if not ok:
                polite_errors.append(text[:300])
        polite = 10 - len(polite_errors)
        for t in threads:
            t.join()
        counts = Counter(results)
        self.record(phase="flood", skill="echo", outcome="ok" if counts["rate_limited"] else "RATE_LIMIT_BUG")
        self.record(phase="flood", skill="echo", outcome="ok" if polite == 10 else "FAIRNESS_BUG", detail=polite_errors)
        self.log(f"flood: 60 tasks from one peer: {dict(counts)}; a polite neighbour got {polite}/10")

    def cancel(self) -> None:
        target = self.fresh(2)  # even: runs the (stub) agent
        caller = self.agents[next(i for i in self.neighbours(2) if (2, i) not in self.restricted)]
        started = []
        for _ in range(2):  # fill the target's slow pool (2 workers) with long agent runs
            _, text, out = caller.ask("agent.ask", {"prompt": "sleep:60 long job"}, peer=target.id, wait_seconds=1)
            started.append(out)
            if out.get("status") != "running":
                self.log(f"cancel: expected a running task, got: {text[:200]}")
        time.sleep(0.5)
        pids = [int(p.read_text()) for p in target.home.glob("*.pid")]
        for out in started:
            res = caller.tool("mesh_cancel", peer=target.id, task_id=out.get("task_id") or "-")
            status = (res.get("structuredContent") or {}).get("status")
            self.record(
                phase="cancel",
                skill="agent.ask",
                outcome="ok" if status == "cancelled" else "CANCEL_BUG",
                detail=f"running then {status}",
            )
        time.sleep(1.5)  # the node checks for cancellation every 0.5 s, then stops the agent
        alive = [pid for pid in pids if process_alive(pid)]
        self.record(
            phase="cancel",
            skill="agent.ask",
            outcome="CANCEL_BUG" if alive or len(pids) != 2 else "ok",
            detail=f"agent processes started {len(pids)}, still alive {len(alive)}",
        )
        t0 = time.perf_counter()  # the slots are free again: a quick task isn't stuck behind 60 s runs
        ok, _, out = caller.ask("agent.ask", {"prompt": "sleep:0.1 quick"}, peer=target.id, wait_seconds=10)
        took = time.perf_counter() - t0
        self.record(
            phase="cancel",
            skill="agent.ask",
            outcome="ok" if ok and took < 5 else "CANCEL_BUG",
            detail=f"next agent task {out.get('status')} in {took:.1f}s",
        )
        self.log(
            f"cancel: 2 long agent runs cancelled, {len(alive)} of {len(pids)} agent processes still alive, "
            f"next task {out.get('status')} in {took:.1f}s"
        )

    def rotation(self) -> None:
        """Rotate one node's key while one of its peers is offline. Every peer must follow the
        signed rotation without re-pairing, keep its permissions, and talk to the new key."""
        rot = max(
            range(len(self.nodes)), key=lambda i: (any(p == i for _, p in self.restricted), len(self.neighbours(i)))
        )
        node, around = self.nodes[rot], self.neighbours(rot)
        offline = around[-1]
        online = around[:-1]
        old_id = node.id
        self.nodes[offline].stop()
        node.stop()
        out = node.cli("rotate-key")
        node.start()  # picks up the new id from `agentmesh card`

        def check(ok: bool, detail: str) -> None:
            self.record(phase="rotation", skill="-", outcome="ok" if ok else "ROTATION_BUG", detail=detail)

        told = {line.split()[1] for line in out.splitlines() if line.strip().startswith("told ")}
        check(node.id != old_id, f"id {old_id} -> {node.id}")
        check(told == {self.nodes[i].id for i in online}, f"told {len(told)} of {len(online)} online peers")
        check(self.nodes[offline].id not in told, "the offline peer was not counted as told")
        for i in online:  # online peers re-pinned at once, under the new id only
            peers = json.loads((self.nodes[i].home / "peers.json").read_text())
            check(peers.get(node.id, {}).get("status") == "connected" and old_id not in peers, f"{i} re-pinned")
            ok, text, _ = self.agents[i].ask("echo", {"after": "rotation"}, peer=node.id)
            check(ok, f"{i} -> rotated node: {text[:200]}")
            ok, text, _ = self.agents[rot].ask("echo", {"from": "new key"}, peer=self.nodes[i].id)
            check(ok, f"rotated node -> {i}: {text[:200]}")
            if (i, rot) in self.restricted:  # a permission set on the old id still holds
                _, text, _ = self.agents[rot].ask("agent.ask", {"prompt": "hi"}, peer=self.nodes[i].id)
                check("not allowed" in text, f"{i} still restricts the rotated node: {text[:200]}")
        self.nodes[offline].start()  # it calls first, by the id it pinned before the rotation
        ok, text, _ = self.agents[offline].ask("echo", {"late": 1}, peer=old_id)
        check(ok, f"offline peer {offline} followed the chain: {text[:200]}")
        ok, text, _ = self.agents[rot].ask("echo", {"late": 2}, peer=self.nodes[offline].id)
        check(ok, f"rotated node -> late peer: {text[:200]}")
        pending = json.loads((node.home / "rotation.json").read_text()).get("pending", {})
        check(not pending, f"still pending: {sorted(pending)}")
        bugs = sum(1 for r in self.rows if r["phase"] == "rotation" and r["outcome"] != "ok")
        self.log(f"rotation: {len(online)} online peers told at once, 1 offline peer followed later; {bugs} bugs")

    # -- run and report

    def run(self) -> dict[str, Any]:
        watchdog = threading.Timer(self.cfg.max_seconds, self.stop.set)
        watchdog.daemon = True
        watchdog.start()
        try:
            self.build()
            scenarios = (
                self.steady,
                self.churn,
                self.permissions,
                self.interception,
                self.flood,
                self.cancel,
                self.rotation,
            )
            for scenario in scenarios:
                if not self.stop.is_set():
                    scenario()
            return self.report()
        finally:
            watchdog.cancel()
            for ag in self.agents:
                ag.close()
            for node in self.nodes:
                node.stop()
            shutil.rmtree(self.root, ignore_errors=True)

    def report(self) -> dict[str, Any]:
        names = {nd.id: nd.name for nd in self.nodes}
        phases: dict[str, Any] = {}
        for phase in dict.fromkeys(r["phase"] for r in self.rows):
            rows = [r for r in self.rows if r["phase"] == phase]
            lat = sorted(r["ms"] for r in rows if r["outcome"] == "ok" and r.get("ms") is not None)
            phases[phase] = {
                "tasks": len(rows),
                "outcomes": dict(Counter(r["outcome"] for r in rows).most_common()),
                "latency_ms": {q: round(lat[int(f * (len(lat) - 1))]) for q, f in (("p50", 0.5), ("p95", 0.95))}
                if lat
                else {},
                "served_by": dict(Counter(names.get(r["peer"], r["peer"]) for r in rows if r.get("peer"))),
            }
        bugs = [r for r in self.rows if is_bug(r["outcome"])]
        return {
            "config": vars(self.cfg),
            "wall_seconds": round(time.time() - self.t0, 1),
            "api_cost_usd": 0,
            "hit_time_cap": self.stop.is_set(),
            "phases": phases,
            "bugs": bugs[:20],
            "events": self.events,
            "failures": [r for r in self.rows if r["outcome"] not in {"ok", "no_provider"}][:30],
        }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--nodes", type=int, default=16)
    ap.add_argument("--tasks", type=int, default=25, help="tasks per agent in the steady phase")
    ap.add_argument("--degree", type=int, default=4, help="average links per node")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--max-seconds", type=int, default=600)
    ap.add_argument("--out", type=Path, default=Path("swarm-report.json"))
    a = ap.parse_args(argv)
    cfg = Config(max(4, min(a.nodes, MAX_NODES)), min(a.tasks, MAX_TASKS), a.degree, a.seed, a.max_seconds)
    report = Swarm(cfg).run()
    a.out.write_text(json.dumps(report, indent=2, default=str))
    for phase, v in report["phases"].items():
        print(f"{phase:13} {v['tasks']:4} tasks  {v['outcomes']}  {v['latency_ms']}")
    print(f"bugs: {len(report['bugs'])}  time cap hit: {report['hit_time_cap']}  report: {a.out}")
    return 1 if report["bugs"] or report["hit_time_cap"] else 0


if __name__ == "__main__":
    sys.exit(main())
