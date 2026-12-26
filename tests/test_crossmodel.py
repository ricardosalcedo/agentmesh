"""The cross-model proof tool, run with stub agents: three nodes, six directions, no models."""

import json
import subprocess
import sys

from helpers import ROOT

TOOL = ROOT / "tools" / "crossmodel" / "crossmodel.py"


def run(tmp_path, *args):
    return subprocess.run(
        [sys.executable, str(TOOL), "--dir", str(tmp_path), *args],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


def test_stub_nodes_pass_every_direction(tmp_path):
    try:
        up = run(tmp_path, "up", "--stub")
        assert up.returncode == 0, up.stdout + up.stderr
        prove = run(tmp_path, "prove", "--wait", "30")
        assert prove.returncode == 0, prove.stdout + prove.stderr
        rows = json.loads((tmp_path / "report.json").read_text())["rows"]
        assert len(rows) == 6
        assert all(r["code_returned"] and r["audited"] for r in rows)
        assert {(r["from"], r["to"]) for r in rows} == {
            (a, b) for a in ("claude", "codex", "grok") for b in ("claude", "codex", "grok") if a != b
        }
    finally:
        run(tmp_path, "down")
    for name in ("claude", "codex", "grok"):
        assert not (tmp_path / name / "serve.pid").exists()


def test_a_missing_agent_cli_fails_with_a_clear_message(tmp_path):
    logged = ROOT / "tools" / "crossmodel" / "logged.py"
    r = subprocess.run(
        [sys.executable, str(logged), "x", "--", "definitely-not-an-agent-cli"],
        input="hi",
        capture_output=True,
        text=True,
        check=False,
        env={"AGENTMESH_HOME": str(tmp_path), "PATH": ""},
    )
    assert r.returncode == 127
    assert "not installed" in r.stderr
