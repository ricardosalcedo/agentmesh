"""A minimal MCP server (stdio, JSON-RPC 2.0) so a local agent can use the mesh.

Register it with any MCP client, e.g. Claude Code:
    claude mcp add agentmesh -- agentmesh mcp

Pairing (connect/approve) is deliberately NOT exposed: deciding who to trust
stays with the human owner, via the CLI.
"""

from __future__ import annotations

import json
import sys

from . import __version__, client
from .config import Json, PeerStore, load_settings

TOOLS = [
    {
        "name": "mesh_peers",
        "description": "List connected AgentMesh peers and the skills each one offers.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "mesh_ask",
        "description": (
            "Send a task to another agent on the mesh. Picks the first connected peer "
            "that offers the skill unless `peer` is given. The input is sent to that peer."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "skill": {"type": "string", "description": "skill id, e.g. llm.summarize"},
                "input": {"type": "object", "description": "skill input, see mesh_peers"},
                "peer": {"type": "string", "description": "optional peer id"},
            },
            "required": ["skill", "input"],
        },
    },
]


def _call(name: str, args: Json) -> str:
    settings, peers = load_settings(), PeerStore()
    if name == "mesh_peers":
        client.refresh_cards(peers)
        return json.dumps(
            [
                {"id": p["id"], "name": p.get("name"), "skills": p.get("card", {}).get("skills", [])}
                for p in peers.connected()
            ],
            indent=2,
        )
    if name == "mesh_ask":
        res = client.ask(settings, peers, args["skill"], args.get("input") or {}, peer_id=args.get("peer"))
        return json.dumps(res, indent=2)
    raise ValueError(f"unknown tool {name}")


def handle(msg: Json) -> Json | None:
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:  # notification
        return None
    if method == "initialize":
        result: Json = {
            "protocolVersion": msg.get("params", {}).get("protocolVersion", "2025-06-18"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "agentmesh", "version": __version__},
        }
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        p = msg.get("params", {})
        try:
            result = {"content": [{"type": "text", "text": _call(p.get("name"), p.get("arguments") or {})}]}
        except Exception as e:  # report tool failures to the MCP client
            result = {"content": [{"type": "text", "text": f"error: {e}"}], "isError": True}
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def run() -> None:
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            reply = handle(json.loads(line))
        except ValueError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()
