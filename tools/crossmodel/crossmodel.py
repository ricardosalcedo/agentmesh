"""Prove that Claude, Codex (OpenAI) and Grok (xAI) talk to each other over AgentMesh.

    python3 tools/crossmodel/crossmodel.py up        # three nodes on this machine, paired
    python3 tools/crossmodel/crossmodel.py prove     # every direction, with a random code
    python3 tools/crossmodel/crossmodel.py down      # stop the nodes

Add --stub to `up` for a free dry run with no model behind any node, or --grok-api to answer
Grok tasks through xAI's API (XAI_API_KEY, XAI_MODEL) when the `grok` CLI isn't installed.

Each node offers one model as `agent.ask`. `prove` sends a random code from every node to
every other node and asks its model to repeat it. A direction passes only if the code comes
back AND the receiving node's audit log recorded the task from the sender's pinned key.
Each answer is also logged on the receiving node (agent-answers.jsonl), with the model name
and response id xAI returned when --grok-api is used.

The nodes are this machine's own: they bind 127.0.0.1, discovery is off, and they accept
pairing from each other automatically (--auto-accept), after `up` checks each fingerprint.
Your own ~/.agentmesh is never touched.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
PY = shlex.quote(sys.executable)
LOGGED = f"{PY} {shlex.quote(str(HERE / 'logged.py'))}"
AGENTS = {
    "claude": f"{LOGGED} claude -- claude -p --tools '' --strict-mcp-config --no-session-persistence",
    "codex": f"{LOGGED} codex -- codex exec --sandbox read-only --skip-git-repo-check -",
    "grok": (
        f"{LOGGED} grok -- grok --prompt-file /dev/stdin --no-memory --no-subagents --disable-web-search "
        "--max-turns 1 --sandbox enabled --permission-mode dontAsk --output-format plain --verbatim"
    ),
}
GROK_API = f"{PY} {shlex.quote(str(HERE / 'grok_agent.py'))}"  # with --grok-api: xAI's API, no CLI
NEEDS = {
    "claude": "the `claude` CLI, signed in",
    "codex": "the `codex` CLI, signed in",
    "grok": "the `grok` CLI, signed in",
}
PROMPT = "This is an AgentMesh connectivity test. Reply with exactly this code and nothing else: {code}"


def env(home: Path) -> dict[str, str]:
    path = os.environ.get("PYTHONPATH", "")
    return {**os.environ, "AGENTMESH_HOME": str(home), "PYTHONPATH": f"{REPO}{os.pathsep}{path}" if path else str(REPO)}


def cli(home: Path, *args: str, timeout: float = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - our own CLI, fixed arguments
        [sys.executable, "-m", "agentmesh.cli", *args],
        env=env(home),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


def card(home: Path) -> dict[str, Any]:
    r = cli(home, "card")
    if r.returncode:
        raise SystemExit(f"{home.name}: {r.stderr or r.stdout}")
    data: dict[str, Any] = json.loads(r.stdout)
    return data


def peer_status(home: Path, peer_id: str) -> str | None:
    try:
        return json.loads((home / "peers.json").read_text()).get(peer_id, {}).get("status")
    except FileNotFoundError:
        return None


def init(home: Path, name: str, command: str) -> None:
    port = free_port()
    url = f"https://127.0.0.1:{port}"
    args = [
        "init",
        "--name",
        name,
        "--port",
        str(port),
        "--public-url",
        url,
        "--auto-accept",
        "--agent-command",
        command,
    ]
    r = cli(home, *args)
    if r.returncode:
        raise SystemExit(f"{name}: {r.stderr or r.stdout}")
    cfg = json.loads((home / "node.json").read_text())
    cfg["host"] = "127.0.0.1"  # loopback only
    (home / "node.json").write_text(json.dumps(cfg, indent=2))


def start(home: Path) -> None:
    pidfile = home / "serve.pid"
    if pidfile.exists() and _alive(int(pidfile.read_text())):
        return
    with open(home / "serve.log", "ab") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "agentmesh.cli", "serve", "--no-discovery"],
            env=env(home),
            cwd=home,  # agents run here, not in your project
            stdout=log,
            stderr=log,
            start_new_session=True,  # keeps running after this command exits
        )
    pidfile.write_text(str(proc.pid))
    port = json.loads((home / "node.json").read_text())["port"]
    deadline = time.time() + 30
    while time.time() < deadline:
        if proc.poll() is not None:
            raise SystemExit(f"{home.name} exited: {(home / 'serve.log').read_text()[-1000:]}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return
        except OSError:
            time.sleep(0.1)
    raise SystemExit(f"{home.name} did not start; see {home / 'serve.log'}")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def homes(root: Path) -> dict[str, Path]:
    return {name: root / name for name in AGENTS}


def missing_requirements(grok_api: bool) -> list[str]:
    clis = ("claude", "codex") if grok_api else ("claude", "codex", "grok")
    gaps = [f"{name}: `{name}` CLI not found on PATH" for name in clis if not shutil.which(name)]
    if grok_api:
        gaps += [f"grok: {var} not set" for var in ("XAI_API_KEY", "XAI_MODEL") if not os.environ.get(var)]
    return gaps


def agent_command(name: str, a: argparse.Namespace) -> str:
    if a.stub:
        return f"{LOGGED} {name}"
    if name == "grok" and a.grok_api:
        return GROK_API
    return AGENTS[name]


def needs(name: str, a: argparse.Namespace) -> str:
    if a.stub:
        return "nothing (stub)"
    return "XAI_API_KEY, XAI_MODEL" if name == "grok" and a.grok_api else NEEDS[name]


def pair(nodes: dict[str, Path], cards: dict[str, dict[str, Any]]) -> list[tuple[str, str]]:
    """Connect every pair, checking fingerprints; wait until both sides are connected."""
    names = list(nodes)
    for i, x in enumerate(names):
        for y in names[i + 1 :]:
            if peer_status(nodes[x], cards[y]["id"]) == "connected":
                continue
            r = cli(nodes[x], "connect", cards[y]["url"], "--fingerprint", cards[y]["fingerprint"])
            if r.returncode:
                raise SystemExit(f"{x} -> {y}: {r.stderr or r.stdout}")
    pairs = [(x, y) for x in names for y in names if x != y]
    deadline = time.time() + 30
    while time.time() < deadline and any(peer_status(nodes[x], cards[y]["id"]) != "connected" for x, y in pairs):
        time.sleep(0.2)
    return pairs


def cmd_up(a: argparse.Namespace) -> None:
    root = Path(a.dir).expanduser()
    nodes = homes(root)
    if not a.stub:
        for gap in missing_requirements(a.grok_api):
            print(f"warning: {gap}; that node's directions will fail", file=sys.stderr)
    for name, home in nodes.items():
        if not (home / "node.json").exists():
            init(home, name, agent_command(name, a))
        start(home)
    cards = {name: card(home) for name, home in nodes.items()}
    names = list(nodes)
    pairs = pair(nodes, cards)
    for name in names:
        print(f"{name:7} {cards[name]['id']}  {cards[name]['url']}  needs: {needs(name, a)}")
    missing = [(x, y) for x, y in pairs if peer_status(nodes[x], cards[y]["id"]) != "connected"]
    if missing:
        raise SystemExit(f"pairing not finished: {missing}")
    print(f"3 nodes up and paired, fingerprints checked. Next: python3 {Path(__file__).name} --dir {a.dir} prove")


def received(home: Path, sender_id: str, since: float) -> bool:
    try:
        lines = (home / "audit.log").read_text().splitlines()
    except FileNotFoundError:
        return False
    for line in lines:
        e = json.loads(line)
        if e.get("event") == "task" and e.get("peer") == sender_id and e.get("ts", 0) >= since:
            return True
    return False


def answer_log(home: Path, code: str) -> dict[str, Any]:
    try:
        lines = (home / "agent-answers.jsonl").read_text().splitlines()
    except FileNotFoundError:
        return {}
    hits = [json.loads(line) for line in lines if code in line]
    return hits[-1] if hits else {}


def cmd_prove(a: argparse.Namespace) -> None:
    nodes = homes(Path(a.dir).expanduser())
    cards = {name: card(home) for name, home in nodes.items()}
    rows = []
    for sender, s_home in nodes.items():
        for receiver, r_home in nodes.items():
            if sender == receiver:
                continue
            code = f"am-{secrets.token_hex(4)}"
            t0 = time.time() - 1
            r = cli(s_home, "ask", "agent.ask", PROMPT.format(code=code), "--peer", cards[receiver]["id"],
                    "--wait", str(a.wait), timeout=a.wait + 30)  # fmt: skip
            try:
                res = json.loads(r.stdout)
            except json.JSONDecodeError:
                res = {"status": "error", "error": (r.stderr or r.stdout).strip()[-300:]}
            answer = str((res.get("result") or {}).get("answer", ""))
            logged = answer_log(r_home, code)
            row = {
                "from": sender,
                "to": receiver,
                "code": code,
                "status": res.get("status"),
                "code_returned": code in answer,
                "audited": received(r_home, cards[sender]["id"], t0),
                "answer": answer[:120] or (str(res.get("error", "")).strip().splitlines() or [""])[-1][:300],
                "seconds": res.get("seconds"),
                "provider_model": logged.get("model"),
                "provider_response_id": logged.get("response_id"),
            }
            row["ok"] = bool(row["code_returned"] and row["audited"])
            rows.append(row)
            mark = "PASS" if row["ok"] else "FAIL"
            extra = f"  model={row['provider_model']}" if row["provider_model"] else ""
            print(
                f"{mark}  {sender:6} -> {receiver:6}  {row['status']}  {row['seconds']}s  {row['answer'][:60]!r}{extra}"
            )
    report = Path(a.dir).expanduser() / "report.json"
    report.write_text(json.dumps({"ts": time.time(), "rows": rows}, indent=2))
    passed = sum(r["ok"] for r in rows)
    print(f"{passed}/{len(rows)} directions passed; report: {report}")
    if passed != len(rows):
        sys.exit(1)


def cmd_down(a: argparse.Namespace) -> None:
    for name, home in homes(Path(a.dir).expanduser()).items():
        pidfile = home / "serve.pid"
        if pidfile.exists():
            pid = int(pidfile.read_text())
            if _alive(pid):
                os.kill(pid, signal.SIGTERM)
                print(f"stopped {name} ({pid})")
            pidfile.unlink()


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", default="~/.agentmesh-crossmodel", help="where the three nodes live")
    sub = ap.add_subparsers(dest="cmd", required=True)
    up = sub.add_parser("up", help="create, start and pair the three nodes")
    up.add_argument("--stub", action="store_true", help="no models: each node echoes the prompt (free)")
    up.add_argument("--grok-api", action="store_true", help="answer Grok tasks via xAI's API, not the grok CLI")
    up.set_defaults(fn=cmd_up)
    prove = sub.add_parser("prove", help="send a random code in every direction")
    prove.add_argument("--wait", type=int, default=240, help="seconds to wait for each answer")
    prove.set_defaults(fn=cmd_prove)
    sub.add_parser("down", help="stop the nodes").set_defaults(fn=cmd_down)
    a = ap.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
