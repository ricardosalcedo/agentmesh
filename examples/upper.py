"""Example plugin. Copy into ~/.agentmesh/skills/ and restart `agentmesh serve`."""

from agentmesh.skills import skill


@skill("text.upper", "Upper-case a string.", {"text": "string"})
def upper(inp: dict) -> dict:
    return {"text": str(inp.get("text", "")).upper()}
