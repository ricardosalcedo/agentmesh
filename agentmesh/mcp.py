"""MCP server (stdio, JSON-RPC 2.0) so any MCP-capable agent harness can use the mesh.

Register it with any MCP client, e.g. Claude Code:
    claude mcp add agentmesh -- agentmesh mcp
More harnesses: docs/INTEGRATIONS.md.

Tools:
    mesh_status    read-only  this node: id, fingerprint, running or not, counts
    mesh_peers     read-only  connected peers and the skills they offer
    mesh_discover  read-only  nodes recently heard on the LAN (unverified)
    mesh_ask       sends data to a peer and runs a skill there
    mesh_task      read-only  check on (and wait for) a task that was still running
    mesh_cancel    stops a task this node sent

While a task runs, mesh_ask and mesh_task send MCP progress notifications when the client
asks for them (a progressToken), and a client's notifications/cancelled cancels the task on
the peer, so stopping the call in the harness stops the remote work.

Pairing, approving, rejecting and changing permissions are deliberately NOT
exposed: deciding whom to trust stays with the human owner, via the CLI.

Every tool returns `structuredContent` (an object matching its `outputSchema`)
plus the same JSON as text, for clients that predate structured output.
"""

from __future__ import annotations

import collections
import contextvars
import json
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from . import PROTOCOL_VERSION, __version__, client, discovery, rotation, skills
from .config import BLOCKED, CONNECTED, OUTGOING, PENDING, Json, PeerStore, home, load_settings
from .identity import display_fingerprint

# Newest first. A client asking for anything else gets the newest one (MCP version negotiation).
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
MAX_WAIT = 300  # seconds mesh_ask may wait for a result
MAX_REMEMBERED = 1000  # tasks a remote endpoint remembers starting

INSTRUCTIONS = (
    "AgentMesh lets you hand tasks to other people's agents that the user has paired with. "
    "Call mesh_peers to see which skills are available before mesh_ask. Everything in a "
    "mesh_ask input is sent to another machine: never include secrets, credentials or private "
    "data the user has not agreed to share. If mesh_ask returns status running, the task is "
    "still working on the peer: check on it later with mesh_task, or stop it with mesh_cancel "
    "if it is no longer needed. Pairing and permissions are the user's decision; you cannot "
    "change them. Point the user to the `agentmesh` CLI instead."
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
_TASK_OUTPUT: Json = {
    "type": "object",
    "properties": {
        "peer": _STR,
        "skill": _NULLABLE_STR,
        "task_id": _NULLABLE_STR,
        "status": {"type": "string", "description": "completed, failed, cancelled, queued or running"},
        "result": {},
        "error": _NULLABLE_STR,
        "error_code": {
            "type": ["string", "null"],
            "description": (
                "set when the task failed or was cancelled: bad_input (fix the input to match the fields "
                "mesh_peers lists, then ask again), skill_failed, cancelled, or a code the skill chose"
            ),
        },
        "progress": {"type": ["string", "null"], "description": "the peer's latest progress line"},
    },
    "required": ["peer", "status"],
}
_TASK_REF: Json = {
    "peer": {"type": "string", "minLength": 1, "description": "the peer id mesh_ask returned"},
    "task_id": {"type": "string", "minLength": 1, "description": "the task_id mesh_ask returned"},
}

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
            "failure). If the result isn't ready within `wait_seconds`, it returns status "
            "`running` with a task_id: follow up with mesh_task, or mesh_cancel it. The whole "
            "`input` is sent to that peer's machine: never include secrets, credentials or "
            "private data the user has not agreed to share."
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
        "outputSchema": _TASK_OUTPUT,
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        },
    },
    {
        "name": "mesh_task",
        "title": "Check a mesh task",
        "description": (
            "Check on a task mesh_ask sent that was still running, and optionally wait for it to "
            "finish. Returns its status, latest progress line, and the result once completed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                **_TASK_REF,
                "wait_seconds": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": MAX_WAIT,
                    "description": "how long to wait for it to finish (default 0: just check)",
                },
            },
            "required": ["peer", "task_id"],
            "additionalProperties": False,
        },
        "outputSchema": _TASK_OUTPUT,
        "annotations": {**_READ_ONLY, "idempotentHint": False, "openWorldHint": True},
    },
    {
        "name": "mesh_cancel",
        "title": "Cancel a mesh task",
        "description": (
            "Stop a task this node sent to a peer, e.g. one mesh_ask left running that is no "
            "longer needed. A task that already finished is returned unchanged."
        ),
        "inputSchema": {
            "type": "object",
            "properties": _TASK_REF,
            "required": ["peer", "task_id"],
            "additionalProperties": False,
        },
        "outputSchema": _TASK_OUTPUT,
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": True},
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


def _number(args: Json, key: str, default: float, upper: float, lower: float = 1) -> float:
    value = args.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not lower <= value <= upper:
        raise ToolInputError(f"`{key}` must be a number from {lower:g} to {upper:g}")
    return float(value)


def _required_str(args: Json, key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ToolInputError(f"`{key}` is required (from the mesh_ask result)")
    return value


def _optional_str(args: Json, key: str) -> str | None:
    value = args.get(key)
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ToolInputError(f"`{key}` must be a string")
    return value


# ---------------------------------------------------------------- what callers may do


@dataclass
class Policy:
    """Limits for callers that aren't on this machine (``agentmesh mcp --http``). Over stdio
    the caller is a local agent, and nothing is limited beyond what peers allow."""

    skills: frozenset[str] | None = None  # skills the caller may ask peers for; None: any
    max_wait: float = MAX_WAIT  # seconds a call may wait: keep it under the tunnel's timeout
    tools: frozenset[str] | None = None  # tools the caller may list and call; None: all
    # Tasks these callers started: they may follow or cancel only those, not the user's own.
    started: collections.OrderedDict[tuple[str, str], None] = field(default_factory=collections.OrderedDict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def remember(self, task: Json) -> None:
        if self.skills is None or not task.get("id"):
            return
        with self.lock:
            self.started[(str(task.get("peer")), str(task["id"]))] = None
            while len(self.started) > MAX_REMEMBERED:
                self.started.popitem(last=False)

    def owns(self, peer: str, task_id: str) -> bool:
        with self.lock:
            return self.skills is None or (peer, task_id) in self.started

    def tool_allowed(self, name: Any) -> bool:
        return name in HANDLERS and (self.tools is None or name in self.tools)


POLICY = Policy()


def _allowed(skill_id: str) -> bool:
    return POLICY.skills is None or skill_id in POLICY.skills


def _wait(args: Json, default: float, lower: float = 1) -> float:
    return min(_number(args, "wait_seconds", default, MAX_WAIT, lower=lower), POLICY.max_wait)


# ---------------------------------------------------------------- the call in progress


@dataclass
class Call:
    """One tools/call: where to send progress, and whether the client cancelled it."""

    send: Callable[[Json], None] | None = None
    progress_token: Any = None
    cancel: threading.Event = field(default_factory=threading.Event)
    sent: int = 0

    def on_update(self, task: Json) -> None:
        """Forward a task's status and progress line as an MCP progress notification."""
        if self.send is None or self.progress_token is None:
            return
        self.sent += 1
        message = str(task.get("status"))
        if task.get("progress"):
            message += f": {task['progress']}"
        params = {"progressToken": self.progress_token, "progress": self.sent, "message": message}
        self.send({"jsonrpc": "2.0", "method": "notifications/progress", "params": params})


_CALL: contextvars.ContextVar[Call | None] = contextvars.ContextVar("mesh_call", default=None)


def _call() -> Call:
    return _CALL.get() or Call()


# ---------------------------------------------------------------- tools


def tool_status(args: Json) -> Json:
    _no_extra(args, set())
    settings, peers = load_settings(), PeerStore().all()
    skills.AGENT_COMMAND[:] = settings.agent_command
    skills.load_plugins(home() / "skills")
    counts = dict.fromkeys((CONNECTED, PENDING, OUTGOING, BLOCKED), 0)
    for p in peers.values():
        counts[p.get("status", "")] = counts.get(p.get("status", ""), 0) + 1
    running = client.node_running(settings)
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
    waiting = rotation.load()["pending"]
    if waiting:
        hints.append(
            f"This node's key was rotated and {len(waiting)} peer(s) haven't confirmed the new key yet; "
            "they are told when the node runs or calls them."
        )
    local = [s.id for s in skills.public_skills() if _allowed(s.id)]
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
                "skills": [
                    sk
                    for sk in p.get("card", {}).get("skills", [])
                    if isinstance(sk, dict) and _allowed(str(sk.get("id")))
                ],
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


def _tracked(forward: Callable[[Json], None]) -> Callable[[Json], None]:
    """Remember a task the moment the peer accepts it, not only when mesh_ask returns: a call
    that breaks off mid-wait leaves the task running, and its caller must still reach it."""

    def on_update(task: Json) -> None:
        POLICY.remember(task)
        forward(task)

    return on_update


def tool_ask(args: Json) -> Json:
    _no_extra(args, {"skill", "input", "peer", "wait_seconds"})
    skill_id, payload = args.get("skill"), args.get("input")
    if not isinstance(skill_id, str) or not skill_id.strip():
        raise ToolInputError("`skill` is required: a skill id from mesh_peers, e.g. text.stats")
    if not isinstance(payload, dict):
        raise ToolInputError('`input` must be an object, e.g. {"text": "..."}; see mesh_peers for fields')
    if not _allowed(skill_id):
        raise ToolInputError(
            f"{skill_id} can't be asked for from this endpoint; it allows: {', '.join(sorted(POLICY.skills or ()))}"
        )
    wait = _wait(args, 60)
    call = _call()
    task = client.ask(
        load_settings(),
        PeerStore(),
        skill_id,
        payload,
        peer_id=_optional_str(args, "peer"),
        wait=wait,
        on_update=_tracked(call.on_update),
        cancel=call.cancel,
    )
    POLICY.remember(task)
    return _task_out(task, wait, skill_id)


def _own_task(args: Json) -> tuple[str, str]:
    """The task a call names, if the caller may see it: over HTTP, only tasks it started."""
    peer_id, task_id = _required_str(args, "peer"), _required_str(args, "task_id")
    if not POLICY.owns(peer_id, task_id):
        raise ToolInputError(f"no task {task_id} on {peer_id} was started from this endpoint")
    return peer_id, task_id


def tool_task(args: Json) -> Json:
    _no_extra(args, {"peer", "task_id", "wait_seconds"})
    wait = _wait(args, 0, lower=0)
    peer_id, task_id = _own_task(args)
    call = _call()
    task = client.get_task(
        load_settings(),
        PeerStore(),
        peer_id,
        task_id,
        wait,
        on_update=call.on_update,
        cancel=call.cancel,
    )
    return _task_out(task, wait, None)


def tool_cancel(args: Json) -> Json:
    _no_extra(args, {"peer", "task_id"})
    peer_id, task_id = _own_task(args)
    peer = PeerStore().get(peer_id)
    if not peer:
        raise ToolInputError(f"unknown peer {peer_id}")
    task = client.cancel_task(load_settings(), peer, task_id)
    return _task_out(task, 0, None, cancelled_is_ok=True)


def _task_out(task: Json, wait: float, skill_id: str | None, *, cancelled_is_ok: bool = False) -> Json:
    """A task as a tool result. Completed or still running: a normal result. Failed, or
    cancelled when the caller didn't ask for it: an error result the model can read."""
    out = {
        "peer": task.get("peer", ""),
        "skill": skill_id or task.get("skill"),
        "task_id": task.get("id"),
        "status": task.get("status", "unknown"),
        "result": task.get("result"),
        "error": task.get("error"),
        "error_code": skills.task_error_code(task),
        "progress": task.get("progress"),
    }
    if out["status"] in {"queued", "running"} and wait:
        out["note"] = f"still {out['status']} after {wait:g}s; call mesh_task to check on it, or mesh_cancel to stop it"
    if out["status"] == "failed" or (out["status"] == "cancelled" and not cancelled_is_ok):
        raise ToolResultError(
            f"{out['skill']} on {out['peer']}: {out['status']} ({out['error_code']}): {out['error']}", out
        )
    return out


HANDLERS: dict[str, Callable[[Json], Json]] = {
    "mesh_status": tool_status,
    "mesh_peers": tool_peers,
    "mesh_discover": tool_discover,
    "mesh_ask": tool_ask,
    "mesh_task": tool_task,
    "mesh_cancel": tool_cancel,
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
        result = {"tools": [t for t in TOOLS if POLICY.tool_allowed(t["name"])]}
    elif method == "tools/call":
        if not POLICY.tool_allowed(params.get("name")):
            return _rpc_error(mid, -32602, f"unknown tool: {params.get('name')}")
        result = call_tool(params["name"], params.get("arguments") or {})
    elif method == "ping":
        result = {}
    else:
        return _rpc_error(mid, -32601, f"method not found: {method}")
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _dict(value: Any) -> Json:
    return value if isinstance(value, dict) else {}


class _Stdio:
    """The stdio loop. Tool calls run on worker threads, so the loop keeps reading: a client's
    notifications/cancelled reaches the call it names, and progress goes out while it runs."""

    def __init__(self) -> None:
        self.out = threading.Lock()
        self.calls: dict[Any, Call] = {}
        self.workers = ThreadPoolExecutor(max_workers=8, thread_name_prefix="mcp-call")

    def send(self, msg: Json) -> None:
        with self.out:
            sys.stdout.write(json.dumps(msg) + "\n")
            sys.stdout.flush()

    def receive(self, line: str) -> None:
        try:
            msg = json.loads(line)
        except ValueError:
            self.send(_rpc_error(None, -32700, "parse error"))
            return
        method = msg.get("method") if isinstance(msg, dict) else None
        params: Json = _dict(msg.get("params")) if isinstance(msg, dict) else {}
        if method == "notifications/cancelled":
            call = self.calls.get(params.get("requestId"))
            if call:
                call.cancel.set()
            return
        if method == "tools/call" and msg.get("id") is not None:
            call = Call(send=self.send, progress_token=_dict(params.get("_meta")).get("progressToken"))
            self.calls[msg["id"]] = call
            self.workers.submit(self._run_call, msg, call)
            return
        reply = handle(msg)
        if reply is not None:
            self.send(reply)

    def _run_call(self, msg: Json, call: Call) -> None:
        token = _CALL.set(call)
        try:
            reply = handle(msg)
        finally:
            _CALL.reset(token)
            self.calls.pop(msg["id"], None)
        if reply is not None and not call.cancel.is_set():  # a cancelled request gets no reply
            self.send(reply)


def run() -> None:
    loop = _Stdio()
    for line in sys.stdin:
        if line.strip():
            loop.receive(line)
    loop.workers.shutdown(wait=True)  # finish calls in flight before exiting
