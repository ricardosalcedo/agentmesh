"""agentmesh command-line interface."""

from __future__ import annotations

import argparse
import json
import shlex
import sys
import time

from . import __version__, client, discovery, skills
from .config import BLOCKED, PENDING, PeerStore, load_settings, save_settings


def _print(data) -> None:
    print(json.dumps(data, indent=2, default=str))


def _peer_row(p: dict) -> str:
    skills_ = ",".join(s["id"] for s in p.get("card", {}).get("skills", []))
    return f"{p['id']:<20} {p.get('status', ''):<10} {p.get('name', '')[:20]:<20} {p.get('url', '')}  [{skills_}]"


def cmd_init(a):
    s = load_settings()
    if a.name:
        s.name = a.name
    if a.port:
        s.port = a.port
    if a.public_url is not None:
        s.public_url = a.public_url
    if a.auto_accept is not None:
        s.auto_accept = a.auto_accept
    if a.agent_command is not None:
        s.agent_command = shlex.split(a.agent_command)
    save_settings(s)
    print(f"node {s.id} ({s.name}) at {s.url}")
    print("start it with:  agentmesh serve")


def cmd_serve(a):
    from .server import Node
    s = load_settings()
    if a.port:
        s.port = a.port
    if a.no_discovery:
        s.discovery = False
    node = Node(s)
    offered = ", ".join(sk.id for sk in skills.public_skills())
    sys.stdout.reconfigure(line_buffering=True)
    print(f"AgentMesh {__version__}: {s.name} ({s.id}) listening on {s.url}")
    print(f"skills: {offered}")
    if node.plugins:
        print(f"plugins: {', '.join(node.plugins)}")
    print("pairing: " + ("auto-accept ON" if s.auto_accept else "manual (agentmesh requests / approve)"))
    try:
        node.serve()
    except KeyboardInterrupt:
        node.shutdown()


def cmd_card(a):
    _print(client.agent_card(load_settings()))


def cmd_discover(a):
    s = load_settings()
    found = discovery.discovered() if a.cached else discovery.scan(a.seconds, s.id)
    peers = PeerStore().all()
    if not found:
        print("no nodes found on the local network")
    for pid, info in found.items():
        state = peers.get(pid, {}).get("status", "-")
        print(f"{pid:<20} {state:<10} {info['name'][:20]:<20} {info['url']}")


def cmd_connect(a):
    p = client.request_connection(load_settings(), PeerStore(), a.url, a.note or "")
    print(f"requested pairing with {p['name']} ({p['id']}); waiting for them to approve")


def cmd_requests(a):
    pend = [p for p in PeerStore().all().values() if p.get("status") == PENDING]
    if not pend:
        print("no pending requests")
    for p in pend:
        print(_peer_row(p) + (f'\n    note: {p["note"]}' if p.get("note") else ""))


def cmd_peers(a):
    peers = PeerStore().all().values()
    if not peers:
        print("no peers yet: try  agentmesh discover  then  agentmesh connect <url>")
    for p in peers:
        print(_peer_row(p) + f"    allowed: {','.join(p.get('allowed', ['*']))}")


def cmd_approve(a):
    p = client.approve(load_settings(), PeerStore(), a.peer_id)
    print(f"connected to {p['name']} ({p['id']})")


def cmd_reject(a):
    store = PeerStore()
    if not store.get(a.peer_id):
        sys.exit(f"unknown peer {a.peer_id}")
    store.put(a.peer_id, {"status": BLOCKED, "token_in": "", "token_out": ""})
    print(f"blocked {a.peer_id}")


def cmd_remove(a):
    print("removed" if PeerStore().remove(a.peer_id) else "unknown peer")


def cmd_allow(a):
    store = PeerStore()
    if not store.get(a.peer_id):
        sys.exit(f"unknown peer {a.peer_id}")
    allowed = [x.strip() for x in a.skills.split(",") if x.strip()]
    store.put(a.peer_id, {"allowed": allowed})
    print(f"{a.peer_id} may use: {', '.join(allowed) or '(nothing)'}")


def cmd_skills(a):
    s = load_settings()
    skills.AGENT_COMMAND[:] = s.agent_command
    from .config import home
    skills.load_plugins(home() / "skills")
    for sk in skills.REGISTRY.values():
        flag = "on " if sk.public and sk.available() else "off"
        print(f"[{flag}] {sk.id:<16} {sk.description}")
    print("\nnetwork skills offered by peers:")
    for p in PeerStore().connected():
        print(f"  {p['id']}: {', '.join(x['id'] for x in p.get('card', {}).get('skills', []))}")


def cmd_ask(a):
    payload = json.loads(a.input) if a.input else {}
    if a.text is not None:
        payload.setdefault("text", a.text)
        payload.setdefault("prompt", a.text)
    t0 = time.time()
    res = client.ask(load_settings(), PeerStore(), a.skill, payload, a.peer, a.wait)
    res["seconds"] = round(time.time() - t0, 2)
    _print(res)
    if res["status"] != "completed":
        sys.exit(1)


def cmd_mcp(a):
    from .mcp import run
    run()


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(prog="agentmesh", description="Peer-to-peer agent-to-agent task exchange.")
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="create or update this node's identity and settings")
    p.add_argument("--name")
    p.add_argument("--port", type=int)
    p.add_argument("--public-url", help="URL peers should use, if not http://<lan-ip>:<port>")
    p.add_argument("--auto-accept", dest="auto_accept", action="store_true", default=None)
    p.add_argument("--manual-accept", dest="auto_accept", action="store_false")
    p.add_argument("--agent-command", help='expose your local agent as the agent.ask skill, e.g. "claude -p" ("" to disable)')
    p.set_defaults(fn=cmd_init)

    p = sub.add_parser("serve", help="run the node")
    p.add_argument("--port", type=int)
    p.add_argument("--no-discovery", action="store_true")
    p.set_defaults(fn=cmd_serve)

    sub.add_parser("card", help="print this node's agent card").set_defaults(fn=cmd_card)

    p = sub.add_parser("discover", help="find nodes on the local network")
    p.add_argument("--seconds", type=float, default=6)
    p.add_argument("--cached", action="store_true", help="show what the running node has heard")
    p.set_defaults(fn=cmd_discover)

    p = sub.add_parser("connect", help="ask a node to pair with you")
    p.add_argument("url")
    p.add_argument("--note", help="message shown to the other owner")
    p.set_defaults(fn=cmd_connect)

    sub.add_parser("requests", help="list pairing requests waiting for you").set_defaults(fn=cmd_requests)
    sub.add_parser("peers", help="list all peers").set_defaults(fn=cmd_peers)

    for name, fn, hlp in (("approve", cmd_approve, "approve a pairing request"),
                          ("reject", cmd_reject, "reject and block a peer"),
                          ("remove", cmd_remove, "forget a peer")):
        p = sub.add_parser(name, help=hlp)
        p.add_argument("peer_id")
        p.set_defaults(fn=fn)

    p = sub.add_parser("allow", help="limit which of your skills a peer may use")
    p.add_argument("peer_id")
    p.add_argument("skills", help='comma-separated skill ids, or "*"')
    p.set_defaults(fn=cmd_allow)

    sub.add_parser("skills", help="list local and network skills").set_defaults(fn=cmd_skills)

    p = sub.add_parser("ask", help="send a task to the mesh")
    p.add_argument("skill")
    p.add_argument("text", nargs="?", help="shorthand: sets input.text and input.prompt")
    p.add_argument("--input", help="JSON object passed to the skill")
    p.add_argument("--peer", help="send to this peer id instead of auto-routing")
    p.add_argument("--wait", type=float, default=120)
    p.set_defaults(fn=cmd_ask)

    sub.add_parser("mcp", help="run as an MCP server (stdio) so your agent can use the mesh").set_defaults(fn=cmd_mcp)

    a = ap.parse_args(argv)
    try:
        a.fn(a)
    except client.MeshError as e:
        sys.exit(f"error: {e}")


if __name__ == "__main__":
    main()
