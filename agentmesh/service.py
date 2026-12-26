"""Run the node as a user service, so it survives closed terminals, logouts and reboots.

`agentmesh service install` registers `agentmesh serve` with the operating system's own
service manager, as the current user (no root, no sudo):

- macOS: a launchd agent in ~/Library/LaunchAgents, loaded into the user's GUI session.
- Linux: a systemd user unit in ~/.config/systemd/user.

The service manager restarts the node if it crashes, but not after a clean stop. Its output
goes to <home>/serve.log, as with `agentmesh up`. `uninstall` stops the node and removes the
file it added; nothing else is changed. Windows is not supported yet.
"""

from __future__ import annotations

import os
import plistlib
import subprocess  # nosec B404
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .client import MeshError
from .config import Settings, home

LABEL = "io.github.ricardosalcedo.agentmesh"
UNIT = "agentmesh.service"
START_TIMEOUT = 20.0

Runner = Callable[[list[str]], subprocess.CompletedProcess[str]]


def _run(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, check=False)  # noqa: S603  # nosec B603 - fixed argv, no shell


@dataclass
class Manager:
    """One platform's service manager: where the service file goes and how to drive it."""

    name: str
    path: Path
    render: Callable[[list[str], dict[str, str], Path], str]
    load: Callable[[], list[list[str]]]
    unload: Callable[[], list[list[str]]]
    loaded: Callable[[], list[str]]


def serve_argv() -> list[str]:
    """The command the service runs: this interpreter, so it uses the same install as this shell."""
    return [sys.executable, "-m", "agentmesh.cli", "serve"]


def _env() -> dict[str, str]:
    env = {"PYTHONUNBUFFERED": "1"}
    if os.environ.get("AGENTMESH_HOME"):
        env["AGENTMESH_HOME"] = str(home())
    return env


def _launchd_plist(argv: list[str], env: dict[str, str], log: Path) -> str:
    return plistlib.dumps(
        {
            "Label": LABEL,
            "ProgramArguments": argv,
            "EnvironmentVariables": env,
            "RunAtLoad": True,
            "KeepAlive": {"SuccessfulExit": False},  # restart after a crash, not after a clean stop
            "ThrottleInterval": 10,
            "StandardOutPath": str(log),
            "StandardErrorPath": str(log),
        }
    ).decode()


def _systemd_quote(arg: str) -> str:
    return '"' + arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def _systemd_unit(argv: list[str], env: dict[str, str], log: Path) -> str:
    envs = "".join(f"Environment={_systemd_quote(f'{k}={v}')}\n" for k, v in sorted(env.items()))
    return f"""[Unit]
Description=AgentMesh node
After=network-online.target
Wants=network-online.target

[Service]
ExecStart={" ".join(_systemd_quote(a) for a in argv)}
{envs}Restart=on-failure
RestartSec=10
StandardOutput=append:{log}
StandardError=append:{log}

[Install]
WantedBy=default.target
"""


def manager(system: str = sys.platform) -> Manager:
    if system == "darwin":
        domain = f"gui/{os.getuid()}"
        path = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
        return Manager(
            "launchd",
            path,
            _launchd_plist,
            load=lambda: [["launchctl", "bootstrap", domain, str(path)]],
            unload=lambda: [["launchctl", "bootout", f"{domain}/{LABEL}"]],
            loaded=lambda: ["launchctl", "print", f"{domain}/{LABEL}"],
        )
    if system.startswith("linux"):
        path = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "systemd" / "user" / UNIT
        ctl = ["systemctl", "--user"]
        return Manager(
            "systemd",
            path,
            _systemd_unit,
            load=lambda: [[*ctl, "daemon-reload"], [*ctl, "enable", "--now", UNIT]],
            unload=lambda: [[*ctl, "disable", "--now", UNIT]],
            loaded=lambda: [*ctl, "is-enabled", UNIT],
        )
    raise MeshError("running as a service isn't supported on this platform yet: use agentmesh up instead")


def installed(system: str = sys.platform) -> bool:
    try:
        return manager(system).path.exists()
    except MeshError:
        return False


def _check(run: Runner, argv: list[str]) -> None:
    r = run(argv)
    if r.returncode != 0:
        raise MeshError(f"{' '.join(argv)} failed: {(r.stderr or r.stdout).strip() or f'exit {r.returncode}'}")


def install(
    settings: Settings,
    is_running: Callable[[Settings], bool],
    run: Runner = _run,
    system: str = sys.platform,
    timeout: float = START_TIMEOUT,
) -> Manager:
    """Write the service file, load it and wait until the node answers with its own key."""
    m = manager(system)
    if m.path.exists():
        raise MeshError(f"already installed ({m.path}); agentmesh service uninstall removes it")
    if is_running(settings):
        raise MeshError("the node is already running: stop it first (agentmesh down)")
    log = home() / "serve.log"
    m.path.parent.mkdir(parents=True, exist_ok=True)
    m.path.write_text(m.render(serve_argv(), _env(), log))
    try:
        for argv in m.load():
            _check(run, argv)
    except MeshError:
        m.path.unlink(missing_ok=True)
        raise
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if is_running(settings):
            return m
        time.sleep(0.3)
    tail = log.read_text(errors="replace")[-1500:] if log.exists() else "(no log yet)"
    raise MeshError(
        f"the service is installed but the node didn't answer within {timeout:.0f} s; the end of {log}:\n{tail}"
    )


def uninstall(run: Runner = _run, system: str = sys.platform) -> bool:
    """Stop the node and remove the service file. Returns False if no service was installed."""
    m = manager(system)
    if not m.path.exists():
        return False
    for argv in m.unload():
        run(argv)  # already stopped or never loaded is fine: the file goes either way
    m.path.unlink()
    if m.name == "systemd":
        run(["systemctl", "--user", "daemon-reload"])
    return True


def status(run: Runner = _run, system: str = sys.platform) -> tuple[bool, bool]:
    """(installed, loaded by the service manager)."""
    m = manager(system)
    if not m.path.exists():
        return False, False
    return True, run(m.loaded()).returncode == 0
