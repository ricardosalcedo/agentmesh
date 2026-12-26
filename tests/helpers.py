"""Test helpers: real nodes, each in its own process, home directory and port."""

import json
import os
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from agentmesh.config import read_json

ROOT = Path(__file__).resolve().parents[1]
ZERO_FP = "0" * 64

# Tests talk to nodes directly; certificate pinning is exercised through the CLI.
_UNVERIFIED = ssl.create_default_context()
_UNVERIFIED.check_hostname = False
_UNVERIFIED.verify_mode = ssl.CERT_NONE


def process_alive(pid: int) -> bool:
    """Whether a process still runs. Never os.kill(pid, 0) in a test: on Windows signal 0 is
    CTRL_C_EVENT, which interrupts the whole console, pytest included."""
    sys.path.insert(0, str(ROOT / "tools"))
    from swarm import process_alive as alive

    return bool(alive(pid))


def is_private(path: Path) -> bool:
    """Owner-only on POSIX. Windows has no permission bits (chmod only sets read-only): files
    there are protected by the user profile's ACLs instead, as SECURITY.md says."""
    return sys.platform == "win32" or path.stat().st_mode & 0o077 == 0


STARTUP_TIMEOUT = 30.0  # seconds; GitHub's macOS runners have needed more than 10


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _get(url: str) -> dict:
    with urllib.request.urlopen(url, context=_UNVERIFIED, timeout=5) as resp:
        return json.load(resp)


def _post(url: str, body: dict, headers: dict | None = None) -> int:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers=headers or {})
    try:
        with urllib.request.urlopen(req, context=_UNVERIFIED, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code


class NodeProc:
    def __init__(self, tmp: Path, name: str, auto_accept: bool = False, port: int | None = None):
        self.home = tmp / name
        self.port = port or free_port()
        self.env = {
            **os.environ,
            "AGENTMESH_HOME": str(self.home),
            "PYTHONPATH": str(ROOT),
            "AGENTMESH_DISABLE_LLM": "1",
        }
        self.flags = ["--auto-accept"] if auto_accept else ["--manual-accept"]
        self._init()
        self.start()

    def _init(self) -> None:
        self.url = f"https://127.0.0.1:{self.port}"
        self.cli("init", "--name", self.home.name, "--port", str(self.port), "--public-url", self.url, *self.flags)

    def start(self, timeout: float = STARTUP_TIMEOUT) -> None:
        """Start the node and wait for its card. Slow CI runners can take several seconds; a
        node that exits instead (for example, its port was taken) fails with its own log."""
        for attempt in range(3):
            self.log = self.home / "serve.log"
            cmd = [sys.executable, "-m", "agentmesh.cli", "serve", "--no-discovery"]
            with self.log.open("ab") as log:  # a file, not a pipe: nothing has to drain it
                self.proc = subprocess.Popen(cmd, env=self.env, stdout=subprocess.DEVNULL, stderr=log)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline and self.proc.poll() is None:
                try:
                    self.card = _get(self.url + "/.well-known/agent.json")
                except OSError:
                    time.sleep(0.1)
                    continue
                self.id = self.card["id"]
                self.fingerprint = self.card["fingerprint"]
                return
            output = self.log.read_text(errors="replace")[-2000:]
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait(5)
                raise AssertionError(f"node {self.home.name} did not answer within {timeout:.0f} s:\n{output}")
            first_start = not hasattr(self, "id")  # a restarted node keeps its paired URL
            if first_start and "in use" in output and attempt < 2:  # the port was taken: pick another
                self.port = free_port()
                self._init()
                continue
            raise AssertionError(f"node {self.home.name} exited with code {self.proc.returncode}:\n{output}")

    def cli(self, *args, check=True) -> str:
        r = subprocess.run(
            [sys.executable, "-m", "agentmesh.cli", *args],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if check and r.returncode != 0:
            raise AssertionError(f"{args}: {r.stdout}{r.stderr}")
        return r.stdout + r.stderr

    def peers(self) -> dict:
        # read_json retries while the node is replacing the file, which Windows refuses
        return read_json(self.home / "peers.json", {})

    def stop(self) -> None:
        self.proc.terminate()
        self.proc.wait(5)


def pair(a: NodeProc, b: NodeProc) -> None:
    """Pair a with b (b must auto-accept) and wait until both sides are connected.

    a's side turns connected first: b's auto-approve calls a's /a2a/accept and only then
    records a as connected itself. A test that stops b right after pairing must wait for
    b's side too, or b is killed in between and keeps a as "pending" for good."""
    a.cli("connect", b.url, "--fingerprint", b.fingerprint)
    for _ in range(50):
        a_side = a.peers().get(b.id, {}).get("status")
        b_side = b.peers().get(a.id, {}).get("status")
        if a_side == b_side == "connected":
            return
        time.sleep(0.1)
    raise AssertionError("pairing did not complete")


SLOW_PLUGIN = """
import time
from pathlib import Path
from agentmesh.skills import cancelled, progress, skill

@skill("test.slow", "Counts steps for a while", {"seconds": "number"}, slow=True)
def slow(inp):
    end, n = time.time() + float(inp.get("seconds", 5)), 0
    while time.time() < end:
        if cancelled():
            (Path(__file__).parent / "cancelled.flag").write_text(str(n))
            return {"stopped_at": n}
        n += 1
        progress(f"step {n}")
        time.sleep(0.2)
    return {"steps": n}
"""


def wait_for(path, seconds=10):
    for _ in range(int(seconds * 20)):
        if path.exists():
            return True
        time.sleep(0.05)
    return False
