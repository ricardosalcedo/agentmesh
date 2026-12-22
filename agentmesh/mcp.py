"""MCP server (stdio, JSON-RPC 2.0) so any MCP-capable agent harness can use the mesh.

Register it with any MCP client, e.g. Claude Code:
    claude mcp add agentmesh -- agentmesh mcp
More harnesses: docs/INTEGRATIONS.md.

Tools:
    mesh_status    read-only  this node: id, fingerprint, running or not, counts
    mesh_peers     read-only  connected peers and the skills they offer
    mesh_discover  read-only  nodes recently heard on the LAN (unverified)
    mesh_ask       sends data to a peer and runs a skill there

Pairing, approving, rejecting and changing permissions are deliberately NOT
exposed: deciding whom to trust stays with the human owner, via the CLI.

Every tool returns `structuredContent` (an object matching its `outputSchema`)
plus the same JSON as text, for clients that predate structured output.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable
from typing import Any

from . import PROTOCOL_VERSION, __version__, client, discovery, skills
from .config import BLOCKED, CONNECTED, OUTGOING, PENDING, Json, PeerStore, home, load_settings
from .identity import display_fingerprint

# Newest first. A client asking for anything else gets the newest one (MCP version negotiation).
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
MAX_WAIT = 300  # seconds mesh_ask may wait for a result

INSTRUCTIONS = (
    "AgentMesh lets you hand tasks to other people's agents that the user has paired with. "
    "Call mesh_peers to see which skills are available before mesh_ask. Everything in a "
    "mesh_ask input is sent to another machine: never include secrets, credentials or private "
    "data the user has not agreed to share. Pairing and permissions are the user's decision; "
    "you cannot change them. Point the user to the `agentmesh` CLI instead."
)

# ---------------------------------------------------------------- schemas

_STR: Json = {"type": "string"}
_NULLABLE_STR: Json = {"type": ["string", "null"]}
_SKILL_CARD: Json = {
    "type": "object",
    "properties": {"id": _STR, "description": _STR, "input": {"type": "object"}},
    "required": ["id"],
}
_EMPTY_INPUT: Json = {"type": "object", "properties": {}, "additionalProperties": False}
_READ_ONLY: Json = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True}

TOOLS: list[Json] = [
    {
        "name": "mesh_status",
        "title": "Mesh status",
        "description": (
            "This node's identity and health: id, name, URL, key fingerprint, whether the node is "
            "running, and counts of peers by state. Use it first if other mesh tools fail."
        ),
        "inputSchema": _EMPTY_INPUT,
        "outputSchema": {
            "type": "object",
            "properties": {
                "id": _STR,
                "name": _STR,
                "url": _STR,
                "fingerprint": _STR,
                "running": {"type": "boolean"},
                "version": _STR,
                "protocol": _STR,
                "local_skills": {"type": "array", "items": _STR},
                "agent_ask_enabled": {"type": "boolean"},
                "peers": {"type": "object", "additionalProperties": {"type": "integer"}},
                "discovered": {"type": "integer"},
                "hints": {"type": "array", "items": _STR},
            },
            "required": ["id", "fingerprint", "running", "peers"],
        },
        "annotations": {**_READ_ONLY, "openWorldHint": False},
    },
    {
        "name": "mesh_peers",
        "title": "List mesh peers",
        "description": (
            "List the connected AgentMesh peers the user has paired with, and the skills each one "
            "offers (id, description, input fields). Call this before mesh_ask to pick a skill."
        ),
        "inputSchema": _EMPTY_INPUT,
        "outputSchema": {
            "type": "object",
            "properties": {
                "peers": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": _STR,
                            "name": _NULLABLE_STR,
                            "url": _NULLABLE_STR,
                            "verified": {"type": "boolean"},
                            "skills": {"type": "array", "items": _SKILL_CARD},
                        },
                        "required": ["id", "skills"],
                    },
                }
            },
            "required": ["peers"],
        },
        "annotations": {**_READ_ONLY, "openWorldHint": True},
    },
    {
        "name": "mesh_discover",
        "title": "Nodes seen on the LAN",
        "description": (
            "Nodes this machine recently heard announcing themselves on the local network. "
            "UNVERIFIED: anyone on the LAN can announce any name or fingerprint. Discovery grants "
            "nothing; to pair, the user runs `agentmesh connect <url> --fingerprint <key>` after "
            "checking the key with the other owner."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "max_age_seconds": {
                    "type": "number",
                    "minimum": 1,
                    "maximum": 3600,
                    "description": "only nodes heard within this many seconds (default 60)",
                }
            },
            "additionalProperties": False,
        },
        "outputSchema": {
            "type": "object",
            "properties": {
                "nodes": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": _STR,
                            "name": _STR,
                            "url": _STR,
                            "claimed_fingerprint": _STR,
                            "verified": {"type": "boolean", "const": False},
                            "pairing_status": _NULLABLE_STR,
                            "seconds_ago": {"type": "number"},
                        },
                        "required": ["id", "url", "verified"],
                    },
                },
                "note": _STR,
            },
            "required": ["nodes", "note"],
        },
        "annotations": {**_READ_ONLY, "openWorldHint": False},
    },
    {
        "name": "mesh_ask",
        "title": "Ask a mesh peer",
        "description": (
            "Send a task to another agent on the mesh and wait for the result. Without `peer`, it "
            "goes to the first connected peer offering the skill (falling back to the next on "
            "failure). The whole `input` is sent to that peer's machine: never include secrets, "
            "credentials or private data the user has not agreed to share."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "skill": {"type": "string", "minLength": 1, "description": "skill id, e.g. llm.summarize"},
                "input": {"type": "object", "description": "skill input; field names are listed by mesh_peers"},
                "peer": {"type": "string", "description": "optional peer id from mesh_peers"},
                "wait_seconds": {
                    "type": "number",
                    "minimum": 1,
                    "maximum": MAX_WAIT,
                    "description": "how long to wait for the result (default 60)",
                },
            },
            "required": ["skill", "input"],
            "additionalProperties": False,
        },
        "outputSchema": {
            "type": "object",
            "properties": {
                "peer": _STR,
                "skill": _STR,
                "task_id": _NULLABLE_STR,
                "status": {"type": "string", "description": "completed, failed, queued or running"},
                "result": {},
                "error": _NULLABLE_STR,
            },
            "required": ["peer", "skill", "status"],
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        },
    },
]


class ToolInputError(ValueError):
    """The caller passed arguments the tool cannot use."""


class ToolResultError(RuntimeError):
    """The tool ran but the outcome is a failure; carries the structured result."""

    def __init__(self, message: str, structured: Json):
        super().__init__(message)
        self.structured = structured


# ---------------------------------------------------------------- argument checks


def _no_extra(args: Json, allowed: set[str]) -> None:
    extra = sorted(set(args) - allowed)
    if extra:
        raise ToolInputError(f"unexpected argument(s): {', '.join(extra)}")


def _number(args: Json, key: str, default: float, upper: float) -> float:
    value = args.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 1 <= value <= upper:
        raise ToolInputError(f"`{key}` must be a number from 1 to {upper:g}")
    return float(value)


def _optional_str(args: Json, key: str) -> str | None:
    value = args.get(key)
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ToolInputError(f"`{key}` must be a string")
    return value


# ---------------------------------------------------------------- tools


def _node_running(settings: Any) -> bool:
    """True if this node answers on its port with its own key."""
    for url in (f"https://127.0.0.1:{settings.port}", settings.url):
        try:
            card = client.fetch_card(url, pin=settings.fingerprint)
        except client.MeshError:
            continue
        if card.get("id") == settings.id:
            return True
    return False


def tool_status(args: Json) -> Json:
    _no_extra(args, set())
    settings, peers = load_settings(), PeerStore().all()
    skills.AGENT_COMMAND[:] = settings.agent_command
    skills.load_plugins(home() / "skills")
    counts = dict.fromkeys((CONNECTED, PENDING, OUTGOING, BLOCKED), 0)
    for p in peers.values():
        counts[p.get("status", "")] = counts.get(p.get("status", ""), 0) + 1
    running = _node_running(settings)
    hints = []
    if not running:
        hints.append("The node is not running: the user can start it with `agentmesh serve`.")
    if counts[PENDING]:
        hints.append(
            f"{counts[PENDING]} pairing request(s) wait for the user: `agentmesh requests`, "
            "then verify the fingerprint with the other owner before `agentmesh approve <id>`."
        )
    if not counts[CONNECTED]:
        hints.append("No connected peers yet; pairing is done by the user with the CLI (see /mesh-pair).")
    local = [s.id for s in skills.public_skills()]
    return {
        "id": settings.id,
        "name": settings.name,
        "url": settings.url,
        "fingerprint": display_fingerprint(settings.fingerprint),
        "running": running,
        "version": __version__,
        "protocol": PROTOCOL_VERSION,
        "local_skills": local,
        "agent_ask_enabled": "agent.ask" in local,
        "peers": counts,
        "discovered": len(discovery.discovered()),
        "hints": hints,
    }


def tool_peers(args: Json) -> Json:
    _no_extra(args, set())
    store = PeerStore()
    client.refresh_cards(store)
    return {
        "peers": [
            {
                "id": p["id"],
                "name": p.get("name"),
                "url": p.get("url"),
                "verified": bool(p.get("verified")),
                "skills": p.get("card", {}).get("skills", []),
            }
            for p in store.connected()
        ]
    }


def tool_discover(args: Json) -> Json:
    _no_extra(args, {"max_age_seconds"})
    max_age = _number(args, "max_age_seconds", 60, 3600)
    now, known = time.time(), PeerStore().all()
    nodes = [
        {
            "id": node_id,
            "name": info.get("name", ""),
            "url": info.get("url", ""),
            "claimed_fingerprint": display_fingerprint(info["fingerprint"]) if info.get("fingerprint") else "",
            "verified": False,
            "pairing_status": known.get(node_id, {}).get("status"),
            "seconds_ago": round(now - info.get("seen", now), 1),
        }
        for node_id, info in discovery.discovered(max_age).items()
    ]
    note = (
        "Unverified LAN announcements. Pairing is the user's decision: they confirm the fingerprint "
        "with the other owner, then run `agentmesh connect <url> --fingerprint <key>`."
    )
    if not nodes:
        note = "No nodes heard recently. The cache fills while `agentmesh serve` runs or after `agentmesh discover`."
    return {"nodes": nodes, "note": note}


def tool_ask(args: Json) -> Json:
    _no_extra(args, {"skill", "input", "peer", "wait_seconds"})
    skill_id, payload = args.get("skill"), args.get("input")
    if not isinstance(skill_id, str) or not skill_id.strip():
        raise ToolInputError("`skill` is required: a skill id from mesh_peers, e.g. text.stats")
    if not isinstance(payload, dict):
        raise ToolInputError('`input` must be an object, e.g. {"text": "..."}; see mesh_peers for fields')
    wait = _number(args, "wait_seconds", 60, MAX_WAIT)
    task = client.ask(load_settings(), PeerStore(), skill_id, payload, peer_id=_optional_str(args, "peer"), wait=wait)
    out = {
        "peer": task.get("peer", ""),
        "skill": skill_id,
        "task_id": task.get("id"),
        "status": task.get("status", "unknown"),
        "result": task.get("result"),
        "error": task.get("error"),
    }
    if out["status"] in {"queued", "running"}:
        out["error"] = f"no result within {wait:g}s; the task is still {out['status']} on {out['peer']}"
    if out["status"] != "completed":
        raise ToolResultError(f"{skill_id} on {out['peer']}: {out['status']}: {out['error']}", out)
    return out


HANDLERS: dict[str, Callable[[Json], Json]] = {
    "mesh_status": tool_status,
    "mesh_peers": tool_peers,
    "mesh_discover": tool_discover,
    "mesh_ask": tool_ask,
}


# ---------------------------------------------------------------- JSON-RPC


def _tool_result(structured: Json, *, error: str | None = None) -> Json:
    text = json.dumps(structured, indent=2, default=str)
    if error:
        text = f"error: {error}\n{text}"
    result: Json = {"content": [{"type": "text", "text": text}], "structuredContent": structured}
    if error:
        result["isError"] = True
    return result


def _error_result(message: str) -> Json:
    return {"content": [{"type": "text", "text": f"error: {message}"}], "isError": True}


def call_tool(name: Any, args: Any) -> Json:
    """Run a tool. Tool failures are results with isError, so the model can read and react."""
    if not isinstance(args, dict):
        return _error_result("`arguments` must be an object")
    try:
        return _tool_result(HANDLERS[name](args))
    except ToolResultError as e:
        return _tool_result(e.structured, error=str(e))
    except (ToolInputError, client.MeshError) as e:
        return _error_result(str(e))
    except Exception as e:  # a bug must not kill the server; report it to the client
        return _error_result(f"internal error ({type(e).__name__}): {e}")


def _initialize(params: Json) -> Json:
    requested = params.get("protocolVersion")
    return {
        "protocolVersion": requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": "agentmesh", "title": "AgentMesh", "version": __version__},
        "instructions": INSTRUCTIONS,
    }


def _rpc_error(mid: Any, code: int, message: str) -> Json:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def handle(msg: Any) -> Json | None:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return _rpc_error(msg.get("id") if isinstance(msg, dict) else None, -32600, "invalid request")
    method, mid = msg["method"], msg.get("id")
    if mid is None:  # notification: no reply
        return None
    params = msg.get("params") or {}
    if not isinstance(params, dict):
        return _rpc_error(mid, -32602, "params must be an object")
    if method == "initialize":
        result = _initialize(params)
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        if params.get("name") not in HANDLERS:
            return _rpc_error(mid, -32602, f"unknown tool: {params.get('name')}")
        result = call_tool(params["name"], params.get("arguments") or {})
    elif method == "ping":
        result = {}
    else:
        return _rpc_error(mid, -32601, f"method not found: {method}")
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def run() -> None:
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            reply: Json | None = _rpc_error(None, -32700, "parse error")
        else:
            reply = handle(msg)
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()
