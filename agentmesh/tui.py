"""The interactive terminal app: `agentmesh tui` (needs `pip install "agentmesh-node[tui]"`).

Tabs for peers, pairing requests and invites, and a command bar with slash commands. It calls
the same functions as the CLI, so files and locking behave the same. Trust decisions
(approve, reject, remove, connect) always ask for confirmation and show the full key.

Text that came from other machines (names, notes, skill lists, results) is shown with
control characters removed and never as Rich markup, so a peer can't restyle or fake the
screen.
"""

from __future__ import annotations

import json
import shlex
import time
from collections.abc import Callable
from typing import Any, ClassVar

from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.suggester import SuggestFromList
from textual.widgets import Button, DataTable, Footer, Input, Label, RichLog, Static, TabbedContent, TabPane

from . import client, daemon, invites
from .config import PENDING, Json, PeerStore, load_settings, printable
from .identity import IdentityError, display_fingerprint, normalize_fingerprint

COMMANDS: dict[str, str] = {
    "/help": "show these commands",
    "/peers": "show the Peers tab",
    "/requests": "show pairing requests",
    "/invites": "show unused invites",
    "/approve <peer>": "approve a pairing request (asks first)",
    "/reject <peer>": "refuse a pairing request and block that key",
    "/remove <peer>": "forget a peer (asks first)",
    "/allow <peer> <skill,skill>": "set the skills a peer may use",
    "/invite [allow=a,b] [expires=15m] [note=text]": "make a one-time invite link",
    "/revoke <invite>": "cancel an unused invite",
    "/connect <link | url> [fingerprint]": "pair with another node (asks first)",
    "/ask <peer> <skill> <text>": "run a skill on a peer and show the result",
    "/quit": "leave",
}
REFRESH_SECONDS = 2.0
STATUS_SECONDS = 5.0


def _t(value: Any, limit: int = 200) -> Text:
    """Peer-supplied text, safe to show: no control characters, no markup."""
    return Text(printable(value, limit))


def _skill_ids(peer: Json) -> str:
    return ",".join(s.get("id", "") for s in peer.get("card", {}).get("skills", []))


class Choice(ModalScreen[str]):
    """A question with buttons; dismisses with the id of the button pressed ("" for cancel)."""

    BINDINGS: ClassVar[list[Any]] = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, title: str, body: Text, buttons: list[tuple[str, str, str]]):
        super().__init__()
        self.title_text, self.body, self.buttons = title, body, buttons

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(self.title_text, id="dialog-title")
            yield Static(self.body, id="dialog-body")
            with Horizontal(id="dialog-buttons"):
                for button_id, label, variant in self.buttons:
                    yield Button(label, id=button_id, variant=variant)  # type: ignore[arg-type]
                yield Button("Cancel", id="cancel")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss("" if event.button.id == "cancel" else str(event.button.id))

    def action_cancel(self) -> None:
        self.dismiss("")


class ShowLink(ModalScreen[None]):
    BINDINGS: ClassVar[list[Any]] = [Binding("escape", "close", "Close")]

    def __init__(self, link: str, summary: str):
        super().__init__()
        self.link, self.summary = link, summary

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label("Invite link", id="dialog-title")
            yield Static(Text(self.link), id="link")
            yield Static(Text(self.summary), id="dialog-body")
            with Horizontal(id="dialog-buttons"):
                yield Button("Copy", id="copy", variant="primary")
                yield Button("Close", id="close")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "copy":
            self.app.copy_to_clipboard(self.link)
            self.notify("copied to the clipboard")
        else:
            self.dismiss(None)

    def action_close(self) -> None:
        self.dismiss(None)


class MeshApp(App[None]):
    TITLE = "AgentMesh"
    CSS = """
    #node { height: 2; padding: 0 1; background: $panel; }
    TabbedContent { height: 1fr; }
    #peer-detail { height: auto; padding: 0 1; color: $text-muted; }
    #log { height: 8; border-top: solid $panel; }
    #command { dock: bottom; }
    Choice, ShowLink { align: center middle; }
    #dialog { width: 100; height: auto; padding: 1 2; border: thick $primary; background: $surface; }
    #dialog-title { text-style: bold; margin-bottom: 1; }
    #dialog-body, #link { margin-bottom: 1; }
    #link { color: $accent; }
    #dialog-buttons { height: auto; }
    #dialog-buttons Button { margin-right: 1; }
    """
    BINDINGS: ClassVar[list[Any]] = [
        Binding("ctrl+q", "quit", "Quit"),
        Binding("slash", "command", "Command"),
        Binding("f1", "help", "Help"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.settings = load_settings()
        self.running: bool | None = None
        self._shown: dict[str, str] = {}  # table id -> rows last drawn, to redraw only on change

    # ---- layout -----------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Static(id="node")
        with TabbedContent(id="tabs"):
            with TabPane("Peers", id="tab-peers"):
                yield DataTable(id="peers", cursor_type="row", zebra_stripes=True)
                yield Static(id="peer-detail")
            with TabPane("Requests", id="tab-requests"):
                yield DataTable(id="requests", cursor_type="row", zebra_stripes=True)
            with TabPane("Invites", id="tab-invites"):
                yield DataTable(id="invites", cursor_type="row", zebra_stripes=True)
        yield RichLog(id="log", wrap=True, markup=False)
        yield Input(
            placeholder="/help for commands · Enter on a row acts on it",
            id="command",
            suggester=SuggestFromList([c.split()[0] for c in COMMANDS], case_sensitive=False),
        )
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#peers", DataTable).add_columns("name", "id", "status", "key", "offers", "allowed")
        self.query_one("#requests", DataTable).add_columns("name", "id", "from", "requested", "key", "note")
        self.query_one("#invites", DataTable).add_columns("invite", "expires in", "allows", "note")
        self.refresh_data()
        self._draw_header()
        self.check_status()
        self.set_interval(REFRESH_SECONDS, self.refresh_data)
        self.set_interval(STATUS_SECONDS, self.check_status)
        self.say("Welcome. Type /help for commands; Enter on a request opens it.")

    # ---- data ---------------------------------------------------------------

    def check_status(self) -> None:
        def probe() -> None:
            running = daemon.is_running(self.settings)
            self.call_from_thread(self._set_running, running)

        self.run_worker(probe, thread=True, exclusive=True, group="status")

    def _set_running(self, running: bool) -> None:
        self.running = running
        self._draw_header()

    def _draw_header(self) -> None:
        s = self.settings
        state = {None: ("checking…", "yellow"), True: ("running", "green"), False: ("not running", "red")}
        label, color = state[self.running]
        header = Text.assemble(
            (f"{printable(s.name, 60)}", "bold"),
            f"  {s.id}  ",
            (f"● {label}", color),
            f"  {s.url}\n",
            ("key ", "dim"),
            display_fingerprint(s.fingerprint),
        )
        if self.running is False:
            header.append("   start it with: agentmesh up", style="dim")
        self.query_one("#node", Static).update(header)

    def refresh_data(self) -> None:
        peers = PeerStore().all()
        now = time.time()
        self._fill(
            "peers",
            [
                (
                    p["id"],
                    [
                        _t(p.get("name", ""), 30),
                        Text(p["id"]),
                        Text(p.get("status", "")),
                        Text("verified" if p.get("verified") else "pinned" if p.get("fingerprint") else "none"),
                        _t(_skill_ids(p), 60),
                        _t(",".join(p.get("allowed", ["*"])), 40),
                    ],
                )
                for p in peers.values()
                if p.get("status") != PENDING
            ],
        )
        self._fill(
            "requests",
            [
                (
                    p["id"],
                    [
                        _t(p.get("name", ""), 30),
                        Text(p["id"]),
                        _t(p.get("source", "") or p.get("url", ""), 40),
                        Text(f"{max(0, round((now - float(p.get('requested_at', now))) / 60))} min ago"),
                        Text(display_fingerprint(p.get("fingerprint", ""))[:19] + " …"),
                        _t(p.get("note", ""), 40),
                    ],
                )
                for p in peers.values()
                if p.get("status") == PENDING
            ],
        )
        self._fill(
            "invites",
            [
                (
                    inv["id"],
                    [
                        Text(inv["id"]),
                        Text(f"{max(0, round((inv['expires'] - now) / 60))} min"),
                        _t("your defaults" if inv.get("allowed") is None else ",".join(inv["allowed"]) or "nothing"),
                        _t(inv.get("note", ""), 40),
                    ],
                )
                for inv in invites.InviteStore().active()
            ],
        )
        pending = sum(p.get("status") == PENDING for p in peers.values())
        self.query_one("#tabs", TabbedContent).get_tab("tab-requests").label = (
            f"Requests ({pending})" if pending else "Requests"
        )

    def _fill(self, table_id: str, rows: list[tuple[str, list[Text]]]) -> None:
        snapshot = json.dumps([(key, [c.plain for c in cells]) for key, cells in rows])
        if self._shown.get(table_id) == snapshot:
            return
        self._shown[table_id] = snapshot
        table = self.query_one(f"#{table_id}", DataTable)
        row = table.cursor_row
        table.clear()
        for key, cells in rows:
            table.add_row(*cells, key=key)
        if rows:
            table.move_cursor(row=min(row, len(rows) - 1))
        if table_id == "peers":
            self._show_peer_detail()

    # ---- output -------------------------------------------------------------

    def say(self, message: str | Text, style: str = "") -> None:
        text = message if isinstance(message, Text) else Text(message, style=style)
        self.query_one("#log", RichLog).write(text)

    def fail(self, message: str) -> None:
        self.say(f"error: {message}", "red")

    def in_background(self, label: str, job: Callable[[], str]) -> None:
        """Run a network action off the UI thread and log what it returns."""

        def run() -> None:
            try:
                result = job()
            except (client.MeshError, invites.InviteError, IdentityError) as e:
                self.call_from_thread(self.fail, str(e))
            else:
                self.call_from_thread(self.say, result, "green")
            self.call_from_thread(self.refresh_data)

        self.say(f"{label}…", "dim")
        self.run_worker(run, thread=True)

    # ---- rows ---------------------------------------------------------------

    @on(DataTable.RowHighlighted, "#peers")
    def _peer_highlighted(self) -> None:
        self._show_peer_detail()

    def _show_peer_detail(self) -> None:
        peer = self._current("peers")
        detail = self.query_one("#peer-detail", Static)
        if not peer:
            detail.update(Text("No peers yet: /invite makes a link to send someone, /connect uses theirs."))
            return
        detail.update(
            Text.assemble(
                _t(peer.get("name", ""), 60),
                f"  {peer.get('url', '')}\n",
                f"key {display_fingerprint(peer.get('fingerprint', ''))}\n",
                "allowed here: ",
                _t(",".join(peer.get("allowed", ["*"])), 200),
                "   change with /allow <peer> <skills>",
            )
        )

    def _current(self, table_id: str) -> Json | None:
        table = self.query_one(f"#{table_id}", DataTable)
        if not table.row_count:
            return None
        key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        if table_id == "invites":
            return next((i for i in invites.InviteStore().active() if i["id"] == key), None)
        return PeerStore().get(str(key))

    @on(DataTable.RowSelected, "#requests")
    def _request_selected(self) -> None:
        peer = self._current("requests")
        if peer:
            self.review_request(peer)

    @on(DataTable.RowSelected, "#invites")
    def _invite_selected(self) -> None:
        inv = self._current("invites")
        if inv:
            self.confirm(
                f"Revoke invite {inv['id']}?",
                Text("Its link stops working at once. This can't be undone."),
                [("yes", "Revoke", "error")],
                lambda _: self.say(self.revoke(inv["id"]), "green"),
            )

    # ---- confirmations ------------------------------------------------------

    def confirm(self, title: str, body: Text, buttons: list[tuple[str, str, str]], then: Callable[[str], None]) -> None:
        def done(choice: str | None) -> None:
            if choice:
                then(choice)
            else:
                self.say("cancelled", "dim")

        self.push_screen(Choice(title, body, buttons), done)

    def review_request(self, peer: Json) -> None:
        body = Text.assemble(
            ("name  ", "dim"),
            _t(peer.get("name", ""), 80),
            ("   (anyone can choose any name)\n", "dim"),
            ("id    ", "dim"),
            peer["id"],
            "\n",
            ("from  ", "dim"),
            _t(peer.get("source", "") or "unknown", 60),
            ("   url ", "dim"),
            _t(peer.get("url", ""), 120),
            "\n",
            ("key   ", "dim"),
            (display_fingerprint(peer.get("fingerprint", "")), "bold"),
            "\n",
            ("note  ", "dim"),
            _t(peer.get("note", "") or "-", 500),
            "\n\n",
            ("Confirm this key with its owner (agentmesh fingerprint on their side) before you approve.", "yellow"),
        )

        def act(choice: str) -> None:
            if choice == "approve":
                self.in_background(f"approving {peer['id']}", lambda: self.approve(peer["id"]))
            else:
                self.say(self.reject(peer["id"]), "green")

        self.confirm(
            "Pairing request", body, [("approve", "Approve", "success"), ("reject", "Reject and block", "error")], act
        )

    # ---- actions (same functions as the CLI) --------------------------------

    def approve(self, peer_id: str) -> str:
        p = client.approve(self.settings, PeerStore(), peer_id)
        return f"connected to {printable(p.get('name', ''), 60)} ({p['id']})"

    def reject(self, peer_id: str) -> str:
        PeerStore().block(peer_id)
        return f"blocked {peer_id}"

    def revoke(self, invite_id: str) -> str:
        return f"revoked {invite_id}" if invites.InviteStore().revoke(invite_id) else f"no unused invite {invite_id}"

    def find_peer(self, ref: str) -> Json:
        """A peer by id, or by name when only one has it."""
        peers = PeerStore().all()
        if ref in peers:
            return peers[ref]
        named = [p for p in peers.values() if p.get("name") == ref]
        if len(named) == 1:
            return named[0]
        raise client.MeshError(f"no single peer called {ref!r}: use its id (see the Peers tab)")

    # ---- command bar ----------------------------------------------------------

    def action_command(self) -> None:
        box = self.query_one("#command", Input)
        box.value = "/"
        box.cursor_position = 1
        box.focus()

    def action_help(self) -> None:
        self.run_command("/help")

    @on(Input.Submitted, "#command")
    def _submitted(self, event: Input.Submitted) -> None:
        line = event.value.strip()
        event.input.value = ""
        if line:
            self.say(Text("> " + line, style="bold"))
            self.run_command(line)

    def run_command(self, line: str) -> None:
        try:
            words = shlex.split(line)
        except ValueError as e:
            self.fail(str(e))
            return
        name, args = words[0].lower(), words[1:]
        handler = getattr(self, f"cmd_{name.lstrip('/').replace('-', '_')}", None)
        if not name.startswith("/") or handler is None:
            self.fail(f"unknown command {name}; /help lists them")
            return
        try:
            handler(args)
        except (client.MeshError, invites.InviteError, IdentityError) as e:
            self.fail(str(e))
        except (IndexError, ValueError):
            usage = next((c for c in COMMANDS if c.split()[0] == name), name)
            self.fail(f"usage: {usage}")

    def cmd_help(self, _: list[str]) -> None:
        for usage, what in COMMANDS.items():
            self.say(Text.assemble((f"{usage:<48}", "bold"), what))

    def cmd_quit(self, _: list[str]) -> None:
        self.exit()

    def _tab(self, tab: str) -> None:
        self.query_one("#tabs", TabbedContent).active = tab
        self.query_one(f"#{tab.removeprefix('tab-')}", DataTable).focus()

    def cmd_peers(self, _: list[str]) -> None:
        self._tab("tab-peers")

    def cmd_requests(self, _: list[str]) -> None:
        self._tab("tab-requests")

    def cmd_invites(self, _: list[str]) -> None:
        self._tab("tab-invites")

    def cmd_approve(self, args: list[str]) -> None:
        peer = self.find_peer(args[0])
        if peer.get("status") != PENDING:
            raise client.MeshError(f"{peer['id']} has no pending request")
        self.review_request(peer)

    def cmd_reject(self, args: list[str]) -> None:
        self.say(self.reject(self.find_peer(args[0])["id"]), "green")
        self.refresh_data()

    def cmd_remove(self, args: list[str]) -> None:
        peer = self.find_peer(args[0])

        def remove(_: str) -> None:
            PeerStore().remove(peer["id"])
            self.say(f"removed {peer['id']}", "green")
            self.refresh_data()

        self.confirm(
            f"Remove {printable(peer.get('name', ''), 60)}?",
            Text("Its tokens are deleted on this side; pairing again needs a new request or invite."),
            [("yes", "Remove", "error")],
            remove,
        )

    def cmd_allow(self, args: list[str]) -> None:
        peer = self.find_peer(args[0])
        allowed = [x.strip() for x in args[1].split(",") if x.strip()] if len(args) > 1 else []
        if len(args) < 2:
            raise ValueError
        PeerStore().put(peer["id"], {"allowed": allowed})
        self.say(f"{peer['id']} may use: {', '.join(allowed) or '(nothing)'}", "green")
        self.refresh_data()

    def cmd_invite(self, args: list[str]) -> None:
        opts = dict(a.split("=", 1) for a in args)
        unknown = set(opts) - {"allow", "expires", "note"}
        if unknown:
            raise client.MeshError(f"unknown option {', '.join(sorted(unknown))}: use allow=, expires= or note=")
        ttl = invites.parse_ttl(opts.get("expires", "15m"))
        allowed = [x.strip() for x in opts["allow"].split(",") if x.strip()] if "allow" in opts else None
        code, _ = invites.InviteStore().create(ttl, allowed, opts.get("note", ""))
        link = invites.make_link(self.settings.url, self.settings.fingerprint, code)
        what = "your default skills" if allowed is None else (", ".join(allowed) or "no skills")
        summary = (
            f"Works once, for {round(ttl / 60)} min, and allows {what}. Send it privately: whoever uses it first "
            "is paired with you without asking. They run: agentmesh connect '<link>'"
        )
        self.refresh_data()
        self.push_screen(ShowLink(link, summary))

    def cmd_revoke(self, args: list[str]) -> None:
        self.say(self.revoke(args[0]), "green")
        self.refresh_data()

    def cmd_connect(self, args: list[str]) -> None:
        target = args[0]
        fingerprint = normalize_fingerprint(args[1]) if len(args) > 1 else None
        code = None
        if invites.is_link(target):
            inv = invites.parse_link(target)
            target, fingerprint, code = inv.url, inv.fingerprint, inv.code
        url = target
        key = (
            Text(display_fingerprint(fingerprint), style="bold")
            if fingerprint
            else Text(
                "not given: the first key that answers is trusted. Use an invite link or a fingerprint.", "yellow"
            )
        )
        body = Text.assemble(("url  ", "dim"), url, "\n", ("key  ", "dim"), key)

        def go(_: str) -> None:
            def job() -> str:
                p = client.request_connection(self.settings, PeerStore(), url, fingerprint=fingerprint, invite=code)
                name = printable(p.get("name", ""), 60)
                if p.get("invite_accepted"):
                    return f"invite accepted by {name} ({p['id']}); pairing completes in a moment"
                return f"requested pairing with {name} ({p['id']}); waiting for them to approve"

            self.in_background(f"connecting to {url}", job)

        self.confirm("Pair with this node?", body, [("yes", "Connect", "primary")], go)

    def cmd_ask(self, args: list[str]) -> None:
        peer, skill_id, text = self.find_peer(args[0]), args[1], " ".join(args[2:])

        def job() -> str:
            task = client.ask(self.settings, PeerStore(), skill_id, {"text": text, "prompt": text}, peer_id=peer["id"])
            if task.get("status") == "completed":
                result = task.get("result")
                return printable(result if isinstance(result, str) else json.dumps(result, indent=2), 4000, lines=True)
            return f"{task.get('status')}: {printable(task.get('error') or task.get('progress') or '', 500)}"

        self.in_background(f"asking {peer['id']} to run {skill_id}", job)


def run() -> None:
    MeshApp().run()
