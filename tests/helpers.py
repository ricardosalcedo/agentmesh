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

ROOT = Path(__file__).resolve().parents[1]
ZERO_FP = "0" * 64

# Tests talk to nodes directly; certificate pinning is exercised through the CLI.
_UNVERIFIED = ssl.create_default_context()
_UNVERIFIED.check_hostname = False
_UNVERIFIED.verify_mode = ssl.CERT_NONE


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
        self.url = f"https://127.0.0.1:{self.port}"
        self.env = {
            **os.environ,
            "AGENTMESH_HOME": str(self.home),
            "PYTHONPATH": str(ROOT),
            "AGENTMESH_DISABLE_LLM": "1",
        }
        flags = ["--auto-accept"] if auto_accept else ["--manual-accept"]
        self.cli("init", "--name", name, "--port", str(self.port), "--public-url", self.url, *flags)
        self.start()

    def start(self) -> None:
        cmd = [sys.executable, "-m", "agentmesh.cli", "serve", "--no-discovery"]
        self.proc = subprocess.Popen(cmd, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        for _ in range(100):
            try:
                self.card = _get(self.url + "/.well-known/agent.json")
                break
            except OSError:
                time.sleep(0.1)
        self.id = self.card["id"]
        self.fingerprint = self.card["fingerprint"]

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
        return json.loads((self.home / "peers.json").read_text())

    def stop(self) -> None:
        self.proc.terminate()
        self.proc.wait(5)


def pair(a: NodeProc, b: NodeProc) -> None:
    """Pair a with b (b must auto-accept) and wait until both sides are connected."""
    a.cli("connect", b.url, "--fingerprint", b.fingerprint)
    for _ in range(50):
        if a.peers().get(b.id, {}).get("status") == "connected":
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
