"""agentmesh command-line interface."""

from __future__ import annotations

import argparse
import json
import shlex
import signal
import sys
import time
from collections.abc import Callable, Sequence
from typing import Any

from . import __version__, agentio, client, daemon, discovery, harnesses, invites, service, skills
from .agentio import emit, peer_json
from .config import OUTGOING, PENDING, Json, PeerStore, home, load_settings, printable, save_settings
from .identity import IdentityError, display_fingerprint, fingerprints_match, node_id, normalize_fingerprint

Command = Callable[[argparse.Namespace], None]
Add = Callable[..., argparse.ArgumentParser]


def _print(data: Any) -> None:
    print(json.dumps(data, indent=2, default=str))


def _fp(fingerprint: str | None) -> str:
    return display_fingerprint(fingerprint) if fingerprint else "(no key: re-pair)"


def _peer_row(p: Json) -> str:
    offered = printable(",".join(s["id"] for s in p.get("card", {}).get("skills", [])), 300)
    verified = " (verified)" if p.get("verified") else ""
    return (
        f"{p['id']:<27} {p.get('status', ''):<10} {printable(p.get('name', ''), 20):<20} "
        f"{printable(p.get('url', ''), 120)}  [{offered}]\n"
        f"    key: {_fp(p.get('fingerprint'))}{verified}"
    )


def _require_peer(store: PeerStore, peer_id: str) -> Json:
    peer = store.get(peer_id)
    if not peer:
        raise client.MeshError(f"unknown peer {peer_id}")
    return peer


def _load_local_skills() -> None:
    """Make the registry reflect this node's config, as `serve` would."""
    skills.AGENT_COMMAND[:] = load_settings().agent_command
    skills.load_plugins(home() / "skills")


def cmd_init(a: argparse.Namespace) -> None:
    s = load_settings()
    for attr in ("name", "port", "public_url", "auto_accept"):
        value = getattr(a, attr)
        if value is not None:
            setattr(s, attr, value)
    if a.agent_command is not None:
        s.agent_command = shlex.split(a.agent_command)
    save_settings(s)
    data = {"id": s.id, "name": s.name, "url": s.url, "port": s.port, "fingerprint": display_fingerprint(s.fingerprint)}
    if emit(a, {**data, "auto_accept": s.auto_accept, "agent_command": s.agent_command}):
        return
    print(f"node {s.id} ({s.name}) at {s.url}")
    print(f"key fingerprint: {display_fingerprint(s.fingerprint)}")
    print("start it with:  agentmesh serve")


def _confirm(question: str, assume_yes: bool) -> bool:
    if assume_yes:
        print(f"{question} yes (--yes)")
        return True
    if not sys.stdin.isatty():
        print(f"{question} skipped: not a terminal (run again with --yes to agree)")
        return False
    return input(f"{question} [y/N] ").strip().lower() in {"y", "yes"}


def _setup_harnesses(a: argparse.Namespace) -> list[Json]:
    """Offer to add AgentMesh to each harness found. With --json nothing is asked: only
    --yes adds anything. Returns what happened to each harness."""
    quiet = bool(getattr(a, "json", False))
    say: Callable[..., None] = (lambda *_: None) if quiet else print
    wanted = {x.strip() for x in a.harness.split(",")} if a.harness else None
    server = harnesses.server_command()
    found = [h for h in harnesses.all_harnesses() if (wanted is None or h.key in wanted) and h.installed()]
    results: list[Json] = []
    if not found:
        say("\nno supported harness found (see docs/INTEGRATIONS.md to add AgentMesh by hand)")
        return results
    say("\nharnesses on this machine:")
    for h in found:
        result: Json = {"harness": h.key, "name": h.name}
        results.append(result)
        if h.configured():
            say(f"  {h.name}: already set up")
            result["result"] = "already_set_up"
            continue
        question = f"  Add AgentMesh to {h.name}? This {h.plan(server)}."
        if not (a.yes if quiet else _confirm(question, a.yes)):
            result.update(result="skipped", plan=h.plan(server), hint="run again with --yes to add it")
            continue
        try:
            h.add(server)
        except harnesses.HarnessError as e:
            say(f"  {h.name}: not changed: {e}")
            result.update(result="failed", error=str(e))
            continue
        say(f"  {h.name}: added" + (f" ({h.note})" if h.note else ""))
        result.update(result="added", **({"note": h.note} if h.note else {}))
    return results


def cmd_up(a: argparse.Namespace) -> None:
    created = not (home() / "node.json").exists()
    s = load_settings()
    if a.name or a.port:
        s.name, s.port = a.name or s.name, a.port or s.port
    save_settings(s)
    already = daemon.is_running(s)
    pid = None if already else daemon.start(s)
    if not a.json:
        print(("created node " if created else "node ") + f"{s.name} ({s.id})")
        if already:
            print(f"already running at {s.url}")
        else:
            print(f"running in the background at {s.url} (pid {pid}, log {daemon.log_file()})")
        print(f"key fingerprint: {display_fingerprint(s.fingerprint)}")
    found = [] if a.no_harness else _setup_harnesses(a)
    data = {"created": created, "id": s.id, "name": s.name, "url": s.url, "already_running": already, "pid": pid}
    data.update(fingerprint=display_fingerprint(s.fingerprint), log=str(daemon.log_file()), harnesses=found)
    if emit(a, {**data, "next": "agentmesh invite --json"}):
        return
    print("\nnext:  agentmesh invite   (a one-time link to pair with someone)")
    print("stop:  agentmesh down")


def cmd_down(a: argparse.Namespace) -> None:
    stopped = daemon.stop(load_settings())
    if emit(a, {"stopped": stopped, "service_installed": service.installed()}):
        return
    if stopped:
        print("stopped")
    elif service.installed():
        print("the node runs as a service, which restarts it: agentmesh service uninstall stops it")
    else:
        print("no background node was running (agentmesh up starts one)")


def cmd_service(a: argparse.Namespace) -> None:
    s = load_settings()
    if a.action == "install":
        took_over = daemon.is_running(s) and daemon.stop(s)
        m = service.install(s, daemon.is_running)
        data = {
            "action": "install",
            "path": str(m.path),
            "manager": m.name,
            "url": s.url,
            "log": str(daemon.log_file()),
        }
        if emit(a, {**data, "took_over_from_up": took_over}):
            return
        if took_over:
            print("stopped the background node from agentmesh up; the service runs it from now on")
        print(f"installed: {m.path}")
        print(f"the node runs at {s.url} and starts again after a reboot or a crash ({m.name})")
        print(f"log: {daemon.log_file()}")
        if m.name == "systemd":
            print("to keep it running while you're logged out: loginctl enable-linger $USER")
    elif a.action == "uninstall":
        removed = service.uninstall()
        if not emit(a, {"action": "uninstall", "removed": removed}):
            print("stopped the node and removed the service" if removed else "no service was installed")
    else:
        is_installed, loaded = service.status()
        running = is_installed and daemon.is_running(s)
        if emit(a, {"action": "status", "installed": is_installed, "loaded": loaded, "running": running, "url": s.url}):
            return
        if not is_installed:
            print("not installed (agentmesh service install)")
            return
        print(f"installed: {service.manager().path}")
        print(f"loaded: {'yes' if loaded else 'no'}; node answering: {'yes at ' + s.url if running else 'no'}")
        if not running:
            print(f"log: {daemon.log_file()}")


def cmd_serve(a: argparse.Namespace) -> None:
    from .server import Node

    s = load_settings()
    if a.port:
        s.port = a.port
    if a.no_discovery:
        s.discovery = False
    node = Node(s)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    print(f"AgentMesh {__version__}: {s.name} ({s.id}) listening on {s.url} (TLS 1.3)")
    print(f"key fingerprint: {display_fingerprint(s.fingerprint)}")
    print(f"skills: {', '.join(sk.id for sk in skills.public_skills())}")
    if node.plugins:
        print(f"plugins: {', '.join(node.plugins)}")
    print("pairing: " + ("auto-accept ON" if s.auto_accept else "manual (agentmesh requests / approve)"))
    # Stop cleanly on Ctrl-C and on SIGTERM (docker stop, systemd, process managers).
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        node.serve()
    except KeyboardInterrupt:
        pass
    finally:
        node.shutdown()


def cmd_card(_: argparse.Namespace) -> None:
    _load_local_skills()
    _print(client.agent_card(load_settings()))


def cmd_fingerprint(a: argparse.Namespace) -> None:
    fp = load_settings().fingerprint
    if emit(a, {"fingerprint": display_fingerprint(fp), "hex": fp}):
        return
    print(display_fingerprint(fp))
    print(
        "Share this with people who want to pair with you, over a channel you trust\n"
        "(in person, a call, a signed message). They pass it to: agentmesh connect <url> --fingerprint ..."
    )


def cmd_discover(a: argparse.Namespace) -> None:
    found = discovery.discovered() if a.cached else discovery.scan(a.seconds, load_settings().id)
    peers = PeerStore().all()
    nodes = [
        {"id": pid, "name": info["name"], "url": info["url"], "claimed_fingerprint": info.get("fingerprint", "")}
        | {"pairing_status": peers.get(pid, {}).get("status"), "verified": False}
        for pid, info in found.items()
    ]
    if emit(a, {"nodes": nodes, "note": "unverified LAN announcements; keys are checked when you connect"}):
        return
    if not found:
        print("no nodes found on the local network")
    for pid, info in found.items():
        state = peers.get(pid, {}).get("status", "-")
        print(f"{pid:<27} {state:<10} {info['name'][:20]:<20} {info['url']}")
        print(f"    claims key: {_fp(info.get('fingerprint'))}")


def _normalized(fingerprint: str) -> str:
    try:
        return normalize_fingerprint(fingerprint)
    except IdentityError as e:
        raise agentio.UsageError(str(e)) from None


def cmd_connect(a: argparse.Namespace) -> None:
    url, fingerprint, code = a.url, a.fingerprint, None
    if fingerprint:
        fingerprint = _normalized(fingerprint)
    if invites.is_link(a.url):
        try:
            inv = invites.parse_link(a.url)
        except invites.InviteError as e:
            raise agentio.UsageError(str(e)) from None
        if fingerprint and not fingerprints_match(_normalized(fingerprint), inv.fingerprint):
            raise client.MeshError("--fingerprint does not match the key in the invite link")
        url, fingerprint, code = inv.url, inv.fingerprint, inv.code
    p = client.request_connection(
        load_settings(), PeerStore(), url, note=a.note or "", fingerprint=fingerprint, invite=code
    )
    data = {"id": p["id"], "name": p.get("name"), "url": url, "fingerprint": display_fingerprint(p["fingerprint"])}
    data.update(invite_accepted=bool(p.get("invite_accepted")), key_verified=bool(fingerprint))
    data["status"] = "pairing" if p.get("invite_accepted") else "waiting_for_approval"
    if emit(a, data):
        return
    if p.get("invite_accepted"):
        print(f"invite accepted by {p['name']} ({p['id']}); pairing completes in a moment")
        print("key verified against the fingerprint in the invite link")
        return
    print(f"requested pairing with {p['name']} ({p['id']}); waiting for them to approve")
    if fingerprint:
        print("key verified against the fingerprint you gave")
    else:
        print(
            f"their key: {display_fingerprint(p['fingerprint'])}\n"
            "not verified: confirm it with the owner (agentmesh fingerprint), or use --fingerprint next time"
        )


def cmd_invite(a: argparse.Namespace) -> None:
    s = load_settings()
    try:
        ttl = invites.parse_ttl(a.expires)
    except invites.InviteError as e:
        raise agentio.UsageError(str(e)) from None
    allowed = [x.strip() for x in a.allow.split(",") if x.strip()] if a.allow is not None else None
    code, record = invites.InviteStore().create(ttl, allowed, a.note or "")
    link = invites.make_link(s.url, s.fingerprint, code)
    data = {"link": link, "id": record["id"], "expires_at": record["expires"], "expires_in_seconds": ttl}
    data.update(allowed=allowed, note=record["note"], url=s.url, lan_only=not s.public_url)
    if emit(a, {**data, "warning": "single use: whoever uses the link first is paired; send it privately"}):
        return
    print(link)
    minutes = round(ttl / 60)
    skills_ = "your default skills" if allowed is None else (", ".join(allowed) or "no skills")
    print(
        f"\nInvite {record['id']}: works once, for {minutes} min, and allows {skills_}."
        "\nSend it privately: whoever uses it first is paired with you without asking."
        "\nThey run:  agentmesh connect '<link>'      Cancel it:  agentmesh invites --revoke " + record["id"]
    )
    if not s.public_url:
        print(f"Note: the link uses {s.url}; peers on other networks need agentmesh init --public-url.")


def cmd_invites(a: argparse.Namespace) -> None:
    store = invites.InviteStore()
    if a.revoke:
        revoked = store.revoke(a.revoke)
        if not emit(a, {"id": a.revoke, "revoked": revoked}):
            print(f"revoked {a.revoke}" if revoked else f"no unused invite {a.revoke}")
        return
    active = store.active()
    keys = ("id", "created", "expires", "allowed", "note")
    if emit(a, {"invites": [{k: inv.get(k) for k in keys} for inv in active]}):
        return
    if not active:
        print("no unused invites")
    for inv in active:
        left = max(0, round((inv["expires"] - time.time()) / 60))
        allowed = "defaults" if inv.get("allowed") is None else ",".join(inv["allowed"]) or "(nothing)"
        print(
            f"{inv['id']}  expires in {left} min  allows: {allowed}"
            + (f"  note: {inv['note']}" if inv.get("note") else "")
        )


def cmd_requests(a: argparse.Namespace) -> None:
    pending = PeerStore().with_status(PENDING)
    if emit(a, {"requests": [peer_json(p) for p in pending], "note": "approving is the user's decision"}):
        return
    if not pending:
        print("no pending requests")
    for p in pending:
        print(_peer_row(p) + (f"\n    note: {printable(p['note'], 500)}" if p.get("note") else ""))
    if pending:
        print("\nBefore approving, confirm the key with the owner: names can be faked, keys cannot.")


def cmd_peers(a: argparse.Namespace) -> None:
    peers = PeerStore().all().values()
    if emit(a, {"peers": [peer_json(p) for p in peers]}):
        return
    if not peers:
        print("no peers yet: try  agentmesh discover  then  agentmesh connect <url>")
    for p in peers:
        print(_peer_row(p) + f"    allowed: {','.join(p.get('allowed', ['*']))}")


def cmd_tui(_: argparse.Namespace) -> None:
    try:
        from . import tui
    except ImportError:
        raise client.MeshError('the terminal app needs Textual: pip install "agentmesh-node[tui]"') from None
    tui.run()


def cmd_approve(a: argparse.Namespace) -> None:
    p = client.approve(load_settings(), PeerStore(), a.peer_id)
    if emit(a, peer_json(p)):
        return
    print(f"connected to {p['name']} ({p['id']}), key {display_fingerprint(p['fingerprint'])}")


def cmd_reject(a: argparse.Namespace) -> None:
    store = PeerStore()
    _require_peer(store, a.peer_id)
    store.block(a.peer_id)
    if not emit(a, {"id": a.peer_id, "status": "blocked"}):
        print(f"blocked {a.peer_id}")


def cmd_remove(a: argparse.Namespace) -> None:
    removed = PeerStore().remove(a.peer_id)
    if not emit(a, {"id": a.peer_id, "removed": removed}):
        print("removed" if removed else "unknown peer")


def cmd_allow(a: argparse.Namespace) -> None:
    store = PeerStore()
    _require_peer(store, a.peer_id)
    allowed = [x.strip() for x in a.skills.split(",") if x.strip()]
    store.put(a.peer_id, {"allowed": allowed})
    if emit(a, {"id": a.peer_id, "allowed": allowed}):
        return
    print(f"{a.peer_id} may use: {', '.join(allowed) or '(nothing)'}")


def cmd_skills(a: argparse.Namespace) -> None:
    _load_local_skills()
    local = [{**sk.card(), "enabled": sk.public and sk.available(), "slow": sk.slow} for sk in skills.REGISTRY.values()]
    network = [
        {"peer": p["id"], "name": p.get("name"), "skills": peer_json(p)["skills"]} for p in PeerStore().connected()
    ]
    if emit(a, {"local": local, "network": network}):
        return
    for sk in skills.REGISTRY.values():
        flag = "on " if sk.public and sk.available() else "off"
        print(f"[{flag}] {sk.id:<16} {sk.description}")
    print("\nnetwork skills offered by peers:")
    for p in PeerStore().connected():
        print(f"  {p['id']}: {', '.join(x['id'] for x in p.get('card', {}).get('skills', []))}")


def cmd_ask(a: argparse.Namespace) -> None:
    payload = json.loads(a.input) if a.input else {}
    if a.text is not None:
        payload.setdefault("text", a.text)
        payload.setdefault("prompt", a.text)
    settings, peers = load_settings(), PeerStore()
    latest: dict[str, Any] = {}
    t0 = time.time()
    try:
        res = client.ask(settings, peers, a.skill, payload, peer_id=a.peer, wait=a.wait, on_update=_watch(latest))
    except KeyboardInterrupt:
        _cancel_on_interrupt(settings, peers, latest)
        sys.exit(130)
    _finish_task(res, t0)


def cmd_task(a: argparse.Namespace) -> None:
    settings, peers = load_settings(), PeerStore()
    latest: dict[str, Any] = {}
    t0 = time.time()
    try:
        res = client.get_task(settings, peers, a.peer, a.task_id, a.wait, on_update=_watch(latest))
    except KeyboardInterrupt:  # only stop watching: the task keeps running on the peer
        print(f"\nstopped watching; cancel it with: agentmesh cancel {a.peer} {a.task_id}", file=sys.stderr)
        sys.exit(130)
    _finish_task(res, t0)


def cmd_cancel(a: argparse.Namespace) -> None:
    peer = PeerStore().get(a.peer)
    if not peer:
        raise client.MeshError(f"unknown peer {a.peer}")
    _print(client.cancel_task(load_settings(), peer, a.task_id))


def _watch(latest: dict[str, Any]) -> Callable[[dict[str, Any]], None]:
    """Remember the task, and show each status change or progress line on stderr when it is a
    terminal (scripts that capture stderr get only the result and errors)."""
    show = sys.stderr.isatty()

    def on_update(task: dict[str, Any]) -> None:
        latest.update(task)
        if not show:
            return
        line = f"[{task.get('peer')}] {task.get('status')}"
        if task.get("progress"):
            line += f": {task['progress']}"
        print(line, file=sys.stderr, flush=True)

    return on_update


def _cancel_on_interrupt(settings: Any, peers: PeerStore, latest: dict[str, Any]) -> None:
    peer = peers.get(latest.get("peer") or "")
    if not peer or not latest.get("id"):
        print("\ninterrupted before the task was sent", file=sys.stderr)
        return
    try:
        task = client.cancel_task(settings, peer, latest["id"])
        print(f"\ncancelled the task on {peer['id']} ({task.get('status')})", file=sys.stderr)
    except client.MeshError as e:
        print(f"\ncould not cancel the task on {peer['id']}: {e}", file=sys.stderr)


def _finish_task(res: dict[str, Any], t0: float) -> None:
    res["seconds"] = round(time.time() - t0, 2)
    if res["status"] in {"failed", "cancelled"}:
        res["error_code"] = skills.task_error_code(res)  # checked, and set for peers older than error codes
    _print(res)
    if res["status"] in {"queued", "running"}:
        print(
            f"still {res['status']}; follow it with: agentmesh task {res.get('peer')} {res.get('id')} --wait 60",
            file=sys.stderr,
        )
    if res["status"] in {"queued", "running"}:
        sys.exit(agentio.EXIT_CODES["task_running"])
    if res["status"] != "completed":
        sys.exit(agentio.EXIT_CODES["task_failed"])


def cmd_rotate_key(a: argparse.Namespace) -> None:
    s, peers = load_settings(), PeerStore()
    unfinished = peers.with_status(OUTGOING) + peers.with_status(PENDING)
    result = client.rotate_key(s, peers)
    if emit(a, {**result, "new_id": node_id(result["new"]), "unfinished": [p["id"] for p in unfinished]}):
        return
    print(f"old key: {display_fingerprint(result['old'])}")
    print(f"new key: {display_fingerprint(result['new'])}")
    print(f"new id:  {node_id(result['new'])}")
    for peer_id in result["told"]:
        print(f"  told {peer_id}")
    for peer_id, error in result["pending"].items():
        print(f"  not yet: {peer_id} ({error})")
    if result["pending"]:
        print("Peers not reached yet are told when the node runs, or when it next calls them.")
    for p in unfinished:
        print(f"  unfinished pairing with {p['id']} ({p.get('status')}): it will need pairing again")
    print("Start the node again with:  agentmesh serve")


def cmd_status(a: argparse.Namespace) -> None:
    from .mcp import tool_status

    data = tool_status({})
    if emit(a, data):
        return
    print(f"{data['name']} ({data['id']}) at {data['url']}: {'running' if data['running'] else 'not running'}")
    print(f"key fingerprint: {data['fingerprint']}")
    print("peers: " + ", ".join(f"{n} {state}" for state, n in data["peers"].items() if n))
    print(f"local skills: {', '.join(data['local_skills'])}")
    for hint in data["hints"]:
        print(f"- {hint}")


def cmd_schema(a: argparse.Namespace) -> None:
    print(json.dumps(agentio.schema(a.parser), indent=2, default=str))


def cmd_mcp(a: argparse.Namespace) -> None:
    from . import mcp_http
    from .mcp import run

    try:
        if a.show_token:
            print(mcp_http.load_token(create=False))
        elif a.add_oauth_client:
            print(mcp_http.add_oauth_client(a.add_oauth_client, a.oauth_client_name or ""))
        elif a.http:
            mcp_http.run(a.host, a.port, a.allow_skills, tls=a.tls, oauth=a.oauth, public_url=a.public_url)
        else:
            run()
    except mcp_http.SetupError as e:
        agentio.fail(e, "usage")
    except OSError as e:  # the port is taken, most often
        agentio.fail(f"can't listen on {a.host}:{a.port}: {e.strerror or e}")


def _add_mcp_command(add: Add) -> None:
    p = add("mcp", cmd_mcp, "run as an MCP server (stdio) so your agent can use the mesh", json_output=False)
    p.add_argument(
        "--http",
        action="store_true",
        help="serve over HTTP on this machine, for apps that connect by URL (via a tunnel)",
    )
    p.add_argument("--host", default="127.0.0.1", help="with --http: where to listen (default 127.0.0.1)")
    p.add_argument(
        "--tls", action="store_true", help="with --http: serve TLS with the node's key (needed off loopback)"
    )
    p.add_argument("--port", type=int, default=7780, help="with --http: the port (default 7780)")
    p.add_argument(
        "--allow-skills", help="with --http: skills callers may ask for, comma-separated (default: echo,text.stats)"
    )
    p.add_argument("--show-token", action="store_true", help="print the --http endpoint's bearer token and exit")
    p.add_argument("--oauth", action="store_true", help="with --http: also let apps sign in with OAuth (ChatGPT, Grok)")
    p.add_argument("--public-url", help="with --oauth: the https:// address apps use, e.g. https://mesh.example.com")
    p.add_argument(
        "--add-oauth-client",
        metavar="REDIRECT_URI",
        help="register an app that asks you for a client ID, print the ID and exit",
    )
    p.add_argument("--oauth-client-name", help="with --add-oauth-client: a name shown on the approval page")


def _add_up_commands(add: Add) -> None:
    p = add("up", cmd_up, "set up this node, run it in the background and offer to connect your harnesses")
    p.add_argument("--name")
    p.add_argument("--port", type=int)
    p.add_argument("--yes", action="store_true", help="add AgentMesh to every harness found without asking")
    p.add_argument("--no-harness", action="store_true", help="don't look for harnesses")
    p.add_argument("--harness", help="only these, comma-separated: claude-code, claude-desktop, codex, grok, vscode")
    add("down", cmd_down, "stop the node that agentmesh up started")
    p = add("service", cmd_service, "run the node as a user service that survives reboots (macOS, Linux)")
    p.add_argument("action", choices=["install", "uninstall", "status"])


def _add_invite_commands(add: Add) -> None:
    p = add("invite", cmd_invite, "make a one-time link that pairs a peer with you without a manual approve")
    p.add_argument("--expires", default="15m", help="how long the link works: e.g. 15m (default), 2h, 1d; at most 7d")
    p.add_argument("--allow", help="comma-separated skills the new peer may use (default: your default skills)")
    p.add_argument("--note", help="a reminder for you of who it is for")
    p = add("invites", cmd_invites, "list unused invites, or cancel one")
    p.add_argument("--revoke", metavar="INVITE_ID", help="cancel an unused invite")


def _add_pairing_commands(add: Add) -> None:
    p = add("discover", cmd_discover, "find nodes on the local network")
    p.add_argument("--seconds", type=float, default=6)
    p.add_argument("--cached", action="store_true", help="show what the running node has heard")

    _add_invite_commands(add)

    p = add("connect", cmd_connect, "ask a node to pair with you, by URL or invite link")
    p.add_argument("url", help="the node's https URL, or an agentmesh://invite link")
    p.add_argument("--note", help="message shown to the other owner")
    p.add_argument("--fingerprint", help="the key fingerprint the other owner gave you; refuses to pair on mismatch")


def _parser() -> argparse.ArgumentParser:
    ap = agentio.Parser(
        prog="agentmesh",
        description="Peer-to-peer agent-to-agent task exchange. Agents: add --json, and see agentmesh schema.",
    )
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    json_flag = agentio.Parser(add_help=False)
    json_flag.add_argument("--json", action="store_true", help="print one JSON object (for agents and scripts)")

    def add(name: str, fn: Command, help_: str, *, json_output: bool = True) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_, parents=[json_flag] if json_output else [])
        p.set_defaults(fn=fn, json=False)
        return p

    _add_up_commands(add)
    p = add("init", cmd_init, "create or update this node's identity and settings")
    p.add_argument("--name")
    p.add_argument("--port", type=int)
    p.add_argument("--public-url", help="https URL peers should use, if not https://<lan-ip>:<port>")
    p.add_argument("--auto-accept", dest="auto_accept", action="store_true", default=None)
    p.add_argument("--manual-accept", dest="auto_accept", action="store_false")
    p.add_argument(
        "--agent-command",
        help='expose your local agent as the agent.ask skill, e.g. "claude -p" ("" to disable)',
    )

    add("status", cmd_status, "this node's identity, whether it runs, peer counts and hints")
    add("schema", cmd_schema, "describe every command, skill and MCP tool as JSON (for agents)")
    p = add("serve", cmd_serve, "run the node", json_output=False)
    p.add_argument("--port", type=int)
    p.add_argument("--no-discovery", action="store_true")

    add("tui", cmd_tui, "open the interactive terminal app (peers, requests, invites, commands)", json_output=False)
    add("card", cmd_card, "print this node's agent card")
    add("fingerprint", cmd_fingerprint, "print this node's key fingerprint, to share with peers")

    _add_pairing_commands(add)

    add("rotate-key", cmd_rotate_key, "replace this node's key; peers follow it without re-pairing")
    add("requests", cmd_requests, "list pairing requests waiting for you")
    add("peers", cmd_peers, "list all peers")

    for name, fn, help_ in (
        ("approve", cmd_approve, "approve a pairing request"),
        ("reject", cmd_reject, "reject and block a peer"),
        ("remove", cmd_remove, "forget a peer"),
    ):
        add(name, fn, help_).add_argument("peer_id")

    p = add("allow", cmd_allow, "limit which of your skills a peer may use")
    p.add_argument("peer_id")
    p.add_argument("skills", help='comma-separated skill ids, or "*"')

    add("skills", cmd_skills, "list local and network skills")

    p = add("ask", cmd_ask, "send a task to the mesh")
    p.add_argument("skill")
    p.add_argument("text", nargs="?", help="shorthand: sets input.text and input.prompt")
    p.add_argument("--input", help="JSON object passed to the skill")
    p.add_argument("--peer", help="send to this peer id instead of auto-routing")
    p.add_argument("--wait", type=float, default=120, help="seconds to wait; Ctrl-C cancels the task")

    p = add("task", cmd_task, "check on a task sent earlier, optionally waiting for it")
    p.add_argument("peer")
    p.add_argument("task_id")
    p.add_argument("--wait", type=float, default=0, help="seconds to wait for it to finish")

    p = add("cancel", cmd_cancel, "cancel a task sent to a peer")
    p.add_argument("peer")
    p.add_argument("task_id")

    _add_mcp_command(add)
    return ap


def main(argv: Sequence[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    agentio.JSON_MODE = "--json" in args
    parser = _parser()
    a = parser.parse_args(args)
    a.parser = parser
    try:
        a.fn(a)
    except json.JSONDecodeError as e:
        agentio.fail(agentio.UsageError(f"--input is not valid JSON: {e}"))
    except (client.MeshError, invites.InviteError, IdentityError) as e:
        agentio.fail(e)


if __name__ == "__main__":
    main()
