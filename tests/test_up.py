"""`agentmesh up` / `down`, run against a fake home folder and fake harness CLIs, so no real
config on the machine running the tests is read or changed."""

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from helpers import ROOT, free_port

from agentmesh.harnesses import _app_config_dir

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fake harness CLIs are shell scripts")

FAKE_CLI = """#!/bin/sh
echo "$(basename "$0") $*" >> "{log}"
case "$*" in
  "mcp get agentmesh") [ -f "{root}/$(basename "$0").configured" ] && exit 0 || exit 1 ;;
  "mcp list") [ -f "{root}/$(basename "$0").configured" ] && echo "  agentmesh: /usr/bin/agentmesh mcp"; exit 0 ;;
  "plugin list") exit 0 ;;
  "mcp add"*) touch "{root}/$(basename "$0").configured"; exit 0 ;;
esac
exit 0
"""


class Machine:
    """A pretend machine: its own HOME, node folder and PATH holding fake harness CLIs."""

    def __init__(self, tmp: Path, harness_clis=("claude", "codex", "grok")):
        self.root = tmp
        self.home = tmp / "home"
        self.node = tmp / "node"
        self.bin = tmp / "bin"
        self.log = tmp / "calls.log"
        for d in (self.home, self.bin):
            d.mkdir()
        for name in harness_clis:
            path = self.bin / name
            path.write_text(FAKE_CLI.format(log=self.log, root=tmp))
            path.chmod(0o755)
        self.port = free_port()
        self.env = {
            "HOME": str(self.home),
            "AGENTMESH_HOME": str(self.node),
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "PYTHONPATH": str(ROOT),
            "AGENTMESH_DISABLE_LLM": "1",
        }
        self.cli(
            "init", "--name", "testnode", "--port", str(self.port), "--public-url", f"https://127.0.0.1:{self.port}"
        )
        settings = json.loads((self.node / "node.json").read_text())
        (self.node / "node.json").write_text(json.dumps({**settings, "discovery": False}))

    def cli(self, *args, stdin=None):
        r = subprocess.run(
            [sys.executable, "-m", "agentmesh.cli", *args],
            env=self.env,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        return r.returncode, r.stdout + r.stderr

    def app_dir(self, app):
        """Where the CLI, run with this HOME and no XDG_CONFIG_HOME, looks for an app's settings."""
        if sys.platform == "darwin":
            return self.home / "Library" / "Application Support" / app
        return self.home / ".config" / app

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []


@pytest.fixture
def machine(tmp_path):
    m = Machine(tmp_path)
    yield m
    m.cli("down")


def test_up_starts_the_node_in_the_background_and_down_stops_it(machine):
    code, out = machine.cli("up", "--no-harness")
    assert code == 0, out
    assert "running in the background" in out and "agentmesh invite" in out
    pid = json.loads((machine.node / "node.pid").read_text())["pid"]
    code, out = machine.cli("up", "--no-harness")
    assert "already running" in out
    code, out = machine.cli("down")
    assert out.strip() == "stopped"
    assert not (machine.node / "node.pid").exists()
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)  # the node's process is gone
    assert "no background node" in machine.cli("down")[1]


def test_down_never_signals_a_process_that_is_not_the_node(machine):
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])  # owns a stale pid now
    try:
        (machine.node / "node.pid").write_text(json.dumps({"pid": sleeper.pid}))
        assert "no background node" in machine.cli("down")[1]
        assert sleeper.poll() is None
    finally:
        sleeper.kill()


def test_harnesses_are_added_only_with_consent_keeping_other_settings(machine):
    desktop = machine.app_dir("Claude") / "claude_desktop_config.json"
    desktop.parent.mkdir(parents=True)
    original = {"preferences": {"sidebar": "open"}, "mcpServers": {"other": {"command": "x"}}}
    desktop.write_text(json.dumps(original))
    desktop.chmod(0o644)
    vscode_dir = machine.app_dir("Code") / "User"
    vscode_dir.mkdir(parents=True)

    code, out = machine.cli("up")  # stdin isn't a terminal and there's no --yes: change nothing
    assert code == 0, out
    assert out.count("skipped") == 5
    assert json.loads(desktop.read_text()) == original
    assert not any(" mcp add " in c for c in machine.calls())
    assert not (vscode_dir / "mcp.json").exists()

    code, out = machine.cli("up", "--yes")
    assert code == 0, out
    cfg = json.loads(desktop.read_text())
    assert cfg["preferences"] == original["preferences"] and cfg["mcpServers"]["other"] == {"command": "x"}
    entry = cfg["mcpServers"]["agentmesh"]
    assert entry["args"][-1] == "mcp" and entry["env"] == {"AGENTMESH_HOME": str(machine.node)}
    assert stat.S_IMODE(desktop.stat().st_mode) == 0o644
    assert json.loads((desktop.parent / "claude_desktop_config.json.agentmesh-backup").read_text()) == original
    assert json.loads((vscode_dir / "mcp.json").read_text())["servers"]["agentmesh"]["type"] == "stdio"
    adds = [c for c in machine.calls() if " mcp add " in c]
    assert len(adds) == 3
    claude_add = next(c for c in adds if c.startswith("claude"))
    assert claude_add.startswith("claude mcp add agentmesh -s user -e AGENTMESH_HOME=")
    assert claude_add.endswith("-m agentmesh.cli mcp")

    code, out = machine.cli("up", "--yes")  # nothing left to do: no second entry, no second add
    assert out.count("already set up") == 5
    assert len([c for c in machine.calls() if " mcp add " in c]) == 3


def test_a_config_that_is_not_plain_json_is_left_alone(machine):
    desktop = machine.app_dir("Claude") / "claude_desktop_config.json"
    desktop.parent.mkdir(parents=True)
    text = '{\n  // my comment\n  "mcpServers": {}\n}\n'
    desktop.write_text(text)
    code, out = machine.cli("up", "--yes", "--harness", "claude-desktop")
    assert code == 0, out
    assert "not changed" in out and "by hand" in out
    assert desktop.read_text() == text


def test_answers_at_the_prompt_are_respected(tmp_path):
    m = Machine(tmp_path, harness_clis=("claude",))
    try:
        # A real terminal is needed for the prompt, so drive the function directly.
        code = (
            "import builtins, sys, types\n"
            "sys.stdin.isatty = lambda: True\n"
            "answers = iter(['n'])\n"
            "builtins.input = lambda q: (print(q), next(answers))[1]\n"
            "from agentmesh import cli\n"
            "cli._setup_harnesses(types.SimpleNamespace(harness=None, yes=False))\n"
        )
        r = subprocess.run([sys.executable, "-c", code], env=m.env, capture_output=True, text=True, check=False)
        assert "Add AgentMesh to Claude Code?" in r.stdout, r.stdout + r.stderr
        assert not any(" mcp add " in c for c in m.calls())
    finally:
        m.cli("down")


@pytest.mark.parametrize(
    ("system", "parts"),
    [("darwin", ("Library", "Application Support", "Claude")), ("linux", (".config", "Claude"))],
)
def test_app_config_dir(system, parts, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    assert _app_config_dir("Claude", system) == tmp_path.joinpath(*parts)
