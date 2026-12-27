"""Run the node in the background: `agentmesh up` starts it, `agentmesh down` stops it.

The node runs as an ordinary `agentmesh serve` process of the current user, detached from the
terminal, with its output in <home>/serve.log and its pid in <home>/node.pid. Whether it is
running is checked by asking it for its agent card over TLS, pinned to this node's own key:
a stale pid file, or another program on the port, never counts as the node.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess  # nosec B404
import sys
import time
from pathlib import Path
from typing import Any

from .client import MeshError, fetch_card
from .config import ALL_INTERFACES, Settings, home

START_TIMEOUT = 20.0


def _pid_file() -> Path:
    return home() / "node.pid"


def log_file() -> Path:
    return home() / "serve.log"


def local_url(settings: Settings) -> str:
    host = settings.host if settings.host not in {ALL_INTERFACES, "", "::"} else "127.0.0.1"
    return f"https://{host}:{settings.port}"


def is_running(settings: Settings) -> bool:
    """True if this node (its own key) answers on its port."""
    try:
        card = fetch_card(local_url(settings), pin=settings.fingerprint, timeout=2)
    except (MeshError, OSError):
        return False
    return bool(card.get("id") == settings.id)


def _read_pid() -> int | None:
    try:
        return int(json.loads(_pid_file().read_text())["pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def start(settings: Settings, timeout: float = START_TIMEOUT) -> int:
    """Start `agentmesh serve` in the background and wait until it answers. Returns its pid."""
    if is_running(settings):
        raise MeshError("the node is already running")
    cmd = [sys.executable, "-m", "agentmesh.cli", "serve"]
    kwargs: dict[str, Any] = {"start_new_session": True}
    if sys.platform == "win32":  # pragma: no cover - Windows only
        kwargs = {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
    with log_file().open("ab") as log:
        proc = subprocess.Popen(  # noqa: S603  # nosec B603 - our own interpreter and module, no shell
            cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=log, **kwargs
        )
    _pid_file().write_text(json.dumps({"pid": proc.pid, "port": settings.port, "started": time.time()}))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if is_running(settings):
            return proc.pid
        if proc.poll() is not None:
            break
        time.sleep(0.2)
    if proc.poll() is None:
        proc.terminate()
    _pid_file().unlink(missing_ok=True)
    tail = log_file().read_text(errors="replace")[-1500:]
    raise MeshError(f"the node did not start; the end of {log_file()}:\n{tail}")


def _is_our_serve(pid: int) -> bool:
    """Check the pid really is an `agentmesh serve` before signalling it: a pid in a stale
    file may since belong to another program."""
    if os.name == "nt":  # pragma: no cover - no ps; the running check above has to do
        return True
    r = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True, check=False)  # noqa: S603,S607  # nosec B603 B607 - fixed argv, ps from PATH
    return "agentmesh.cli serve" in r.stdout


def stop(settings: Settings, timeout: float = 10.0) -> bool:
    """Stop the background node started by `start`. Returns False if none was running."""
    pid = _read_pid()
    if pid is None or not is_running(settings) or not _is_our_serve(pid):
        _pid_file().unlink(missing_ok=True)
        return False
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and (is_running(settings) or _exists(pid)):
        time.sleep(0.1)  # the port closes before the process has finished shutting down
    _pid_file().unlink(missing_ok=True)
    return True


def _exists(pid: int) -> bool:
    if os.name == "nt":  # pragma: no cover - os.kill(pid, 0) would send Ctrl-C there
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
