"""Find the agent harnesses on this machine and add the AgentMesh MCP server to them.

Each harness is changed only after the user agrees, and only by adding one entry named
`agentmesh`: through the harness's own `mcp add` command where it has one, otherwise by
adding that one key to its JSON config, keeping every other key and the file's permissions.
A harness that already has an `agentmesh` entry, or a config file that isn't plain JSON,
is left alone.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess  # nosec B404
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

NAME = "agentmesh"


@dataclass(frozen=True)
class Server:
    """How a harness should start the AgentMesh MCP server."""

    command: str
    args: list[str]
    env: dict[str, str]

    @property
    def argv(self) -> list[str]:
        return [self.command, *self.args]


def server_command() -> Server:
    """The installed `agentmesh` command, else this interpreter; plus AGENTMESH_HOME if it is set,
    so the harness talks to the same node as this shell."""
    exe = shutil.which("agentmesh")
    command, args = (exe, ["mcp"]) if exe else (sys.executable, ["-m", "agentmesh.cli", "mcp"])
    env = {"AGENTMESH_HOME": os.environ["AGENTMESH_HOME"]} if os.environ.get("AGENTMESH_HOME") else {}
    return Server(command, args, env)


class HarnessError(Exception):
    """A harness could not be set up; nothing was changed."""


@dataclass
class Harness:
    key: str
    name: str
    installed: Callable[[], bool]
    configured: Callable[[], bool]
    plan: Callable[[Server], str]  # what will change, shown before asking
    add: Callable[[Server], None]
    note: str = ""  # shown after a successful add


# ---- harnesses with an `mcp add` command --------------------------------------


def _run(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False)  # noqa: S603  # nosec B603 - argv list, no shell


def _cli_add(argv: list[str]) -> None:
    r = _run(argv)
    if r.returncode != 0:
        raise HarnessError((r.stderr or r.stdout).strip()[-500:] or f"{argv[0]} exited with {r.returncode}")


def _env_flags(flag: str, server: Server) -> list[str]:
    return [x for k, v in server.env.items() for x in (flag, f"{k}={v}")]


def _claude_configured() -> bool:
    if _run(["claude", "mcp", "get", NAME]).returncode == 0:
        return True
    plugins = _run(["claude", "plugin", "list"])  # the AgentMesh plugin already brings the server
    return plugins.returncode == 0 and "agentmesh@" in plugins.stdout


def _claude_argv(server: Server) -> list[str]:
    return ["claude", "mcp", "add", NAME, "-s", "user", *_env_flags("-e", server), "--", *server.argv]  # -e takes many


def _codex_argv(server: Server) -> list[str]:
    return ["codex", "mcp", "add", *_env_flags("--env", server), NAME, "--", *server.argv]


def _grok_argv(server: Server) -> list[str]:
    return ["grok", "mcp", "add", NAME, "-s", "user", *_env_flags("-e", server), "--", *server.argv]


def _grok_configured() -> bool:
    r = _run(["grok", "mcp", "list"])
    # Grok prints one server per line as "  <name>: <command> <args>".
    return r.returncode == 0 and any(line.split(":", 1)[0].strip() == NAME for line in r.stdout.splitlines())


# ---- harnesses configured by a JSON file --------------------------------------


def _app_config_dir(app: str, system: str = sys.platform) -> Path:
    """Where desktop apps keep their settings (`system` is a parameter so tests can pick one)."""
    if system == "darwin":
        return Path.home() / "Library" / "Application Support" / app
    if system == "win32":
        return Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / app
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / app


def _read_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text() or "{}")
    except json.JSONDecodeError:
        raise HarnessError(f"{path} isn't plain JSON (comments?); add the server by hand") from None
    if not isinstance(data, dict):
        raise HarnessError(f"{path} doesn't hold a JSON object; add the server by hand")
    return data


def _add_json_entry(path: Path, section: str, entry: dict[str, Any]) -> None:
    """Add one server under `section`, keeping every other key, the order and the file mode.
    The first time, the original file is copied next to it as <name>.agentmesh-backup."""
    data = _read_config(path)
    servers = data.setdefault(section, {})
    if not isinstance(servers, dict):
        raise HarnessError(f"{path}: {section!r} isn't an object; add the server by hand")
    if NAME in servers:
        return
    servers[NAME] = entry
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = path.with_name(path.name + ".agentmesh-backup")
    if path.exists() and not backup.exists():
        shutil.copy2(path, backup)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2) + "\n")
        os.chmod(tmp, mode)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _json_configured(path: Path, section: str) -> bool:
    try:
        return NAME in (_read_config(path).get(section) or {})
    except HarnessError:
        return False


def _desktop_config() -> Path:
    return _app_config_dir("Claude") / "claude_desktop_config.json"


def _vscode_config() -> Path:
    return _app_config_dir("Code") / "User" / "mcp.json"


def _desktop_installed() -> bool:
    return _desktop_config().parent.is_dir()


def _vscode_installed() -> bool:
    return _vscode_config().parent.is_dir()


def _desktop_entry(server: Server) -> dict[str, Any]:
    return {"command": server.command, "args": server.args, **({"env": server.env} if server.env else {})}


def _vscode_entry(server: Server) -> dict[str, Any]:
    return {"type": "stdio", **_desktop_entry(server)}


def all_harnesses() -> list[Harness]:
    def has(cmd: str) -> Callable[[], bool]:
        return lambda: shutil.which(cmd) is not None

    def show(argv: Callable[[Server], list[str]]) -> Callable[[Server], str]:
        return lambda server: "runs: " + " ".join(argv(server))

    return [
        Harness(
            "claude-code",
            "Claude Code",
            has("claude"),
            _claude_configured,
            show(_claude_argv),
            lambda s: _cli_add(_claude_argv(s)),
        ),
        Harness(
            "claude-desktop",
            "Claude Desktop",
            _desktop_installed,
            lambda: _json_configured(_desktop_config(), "mcpServers"),
            lambda s: f"adds mcpServers.{NAME} to {_desktop_config()}",
            lambda s: _add_json_entry(_desktop_config(), "mcpServers", _desktop_entry(s)),
            note="quit Claude with Cmd-Q (closing the window isn't enough) and reopen it",
        ),
        Harness(
            "codex",
            "Codex and the ChatGPT app for Mac",
            has("codex"),
            lambda: _run(["codex", "mcp", "get", NAME]).returncode == 0,
            show(_codex_argv),
            lambda s: _cli_add(_codex_argv(s)),
            note="restart the ChatGPT app if it is open",
        ),
        Harness(
            "grok",
            "Grok",
            has("grok"),
            _grok_configured,
            show(_grok_argv),
            lambda s: _cli_add(_grok_argv(s)),
            note="Grok can't start MCP servers with --sandbox enabled",
        ),
        Harness(
            "vscode",
            "VS Code (Copilot agent mode)",
            _vscode_installed,
            lambda: _json_configured(_vscode_config(), "servers"),
            lambda s: f"adds servers.{NAME} to {_vscode_config()}",
            lambda s: _add_json_entry(_vscode_config(), "servers", _vscode_entry(s)),
        ),
    ]
