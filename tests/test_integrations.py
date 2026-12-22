"""The harness integrations (Agent Skill, Claude Code plugin, MCP registry) stay valid and in sync."""

import json
import re

from helpers import ROOT

from agentmesh import __version__

SKILL = ROOT / "skills" / "agentmesh" / "SKILL.md"
PLUGIN = ROOT / "plugins" / "agentmesh"
SPEC_FIELDS = {"name", "description", "license", "compatibility", "metadata", "allowed-tools"}


def _json(path):
    return json.loads(path.read_text())


def _frontmatter(path) -> dict[str, str]:
    text = path.read_text()
    assert text.startswith("---\n"), path
    block = text.split("---\n", 2)[1]
    return {m[1]: m[2].strip() for m in re.finditer(r"^([a-z-]+):(.*)$", block, re.M)}


def test_versions_match_the_package():
    pyproject = (ROOT / "pyproject.toml").read_text()  # tomllib needs Python 3.11
    project = {k: re.search(rf'^{k} = "(.*)"$', pyproject, re.M)[1] for k in ("name", "version")}
    server = _json(ROOT / "server.json")
    market = _json(ROOT / ".claude-plugin" / "marketplace.json")
    mcp_args = _json(PLUGIN / ".mcp.json")["mcpServers"]["agentmesh"]["args"]
    assert project["version"] == __version__
    assert server["version"] == server["packages"][0]["version"] == __version__
    assert server["packages"][0]["identifier"] == project["name"]
    assert _json(PLUGIN / ".claude-plugin" / "plugin.json")["version"] == __version__
    assert market["plugins"][0]["version"] == __version__
    assert f"{project['name']}=={__version__}" in mcp_args  # the plugin pins the package it was tested with
    assert f'version: "{__version__}"' in SKILL.read_text()


def test_registry_name_is_claimed_in_the_readme():
    """The MCP registry checks PyPI ownership through this line in the package description."""
    name = _json(ROOT / "server.json")["name"]
    assert f"mcp-name: {name}" in (ROOT / "README.md").read_text()
    assert len(_json(ROOT / "server.json")["description"]) <= 100


def test_skill_follows_the_agent_skills_spec():
    fm = _frontmatter(SKILL)
    assert set(fm) <= SPEC_FIELDS  # top-level keys only; metadata children are indented
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", fm["name"])
    assert fm["name"] == SKILL.parent.name
    assert 1 <= len(fm["description"]) <= 1024
    assert len(fm["compatibility"]) <= 500


def test_plugin_bundles_the_same_skill():
    """Plugins can't reference files outside their directory, so the skill is copied; keep the copies equal."""
    assert (PLUGIN / "skills" / "agentmesh" / "SKILL.md").read_text() == SKILL.read_text()


def test_plugin_commands_never_run_trust_decisions():
    for command in (PLUGIN / "commands").glob("*.md"):
        fm = _frontmatter(command)
        assert fm["description"]
        assert "Bash" not in fm.get("allowed-tools", "")
    pair = (PLUGIN / "commands" / "mesh-pair.md").read_text()
    assert "must NOT run" in pair
    assert _frontmatter(PLUGIN / "commands" / "mesh-pair.md")["disable-model-invocation"] == "true"
