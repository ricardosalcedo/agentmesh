"""The terminal app, driven headless with Textual's test pilot."""

import asyncio
import time

import pytest

pytest.importorskip("textual")

from textual.widgets import DataTable, RichLog, TabbedContent

from agentmesh import client, daemon, invites, tui
from agentmesh.config import PeerStore, load_settings, printable

FP_BOB = "b" * 64
FP_EVE = "e" * 64
EVIL_NAME = "\x1b[2J[bold red]trusted[/] (verified)"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTMESH_HOME", str(tmp_path))
    monkeypatch.setattr(daemon, "is_running", lambda settings: False)
    load_settings()
    store = PeerStore()
    store.put(
        "agent-bob",
        {
            "name": "bob",
            "status": "connected",
            "fingerprint": FP_BOB,
            "url": "https://10.0.0.2:7777",
            "allowed": ["*"],
            "card": {"skills": [{"id": "text.stats"}]},
        },
    )
    store.put(
        "agent-eve",
        {
            "name": EVIL_NAME,
            "status": "pending",
            "fingerprint": FP_EVE,
            "url": "https://10.0.0.9:7777",
            "source": "10.0.0.9",
            "note": "hi\x1b]0;owned\x07",
            "requested_at": time.time(),
        },
    )
    return tmp_path


def run(scenario):
    async def main():
        app = tui.MeshApp()
        async with app.run_test(size=(160, 45)) as pilot:
            await pilot.pause()
            await scenario(app, pilot)

    asyncio.run(main())


async def command(pilot, line):
    pilot.app.query_one("#command").value = line
    pilot.app.query_one("#command").focus()
    await pilot.press("enter")
    await pilot.pause()


def log_text(app) -> str:
    return "\n".join("".join(seg.text for seg in line) for line in app.query_one("#log", RichLog).lines)


def cells(app, table_id):
    table = app.query_one(f"#{table_id}", DataTable)
    return [[str(c) for c in table.get_row_at(i)] for i in range(table.row_count)]


def test_printable_removes_control_characters():
    assert printable("a\x1b[2Jb\u202ec\nd") == "a?[2Jb?c?d"
    assert printable("line1\nline2\tx", lines=True) == "line1\nline2\tx"
    assert printable("x" * 50, 10) == "x" * 10


def test_tabs_show_peers_and_requests_without_peer_markup(home):
    async def scenario(app, pilot):
        assert [row[0] for row in cells(app, "peers")] == ["bob"]
        (request,) = cells(app, "requests")
        assert request[0] == printable(EVIL_NAME, 30)  # escape code gone, markup shown as typed
        assert "[bold red]" in request[0] and "\x1b" not in request[5]
        assert "Requests (1)" in str(app.query_one("#tabs", TabbedContent).get_tab("tab-requests").label)

    run(scenario)


def test_rejecting_a_request_blocks_it(home):
    async def scenario(app, pilot):
        await command(pilot, "/requests")
        await pilot.press("enter")  # open the highlighted request
        assert isinstance(app.screen, tui.Choice)
        await pilot.click("#reject")
        await pilot.pause()
        assert PeerStore().get("agent-eve")["status"] == "blocked"

    run(scenario)


def test_approving_asks_first_then_calls_the_same_function_as_the_cli(home, monkeypatch):
    called = []
    monkeypatch.setattr(client, "approve", lambda s, peers, pid: called.append(pid) or {"id": pid, "name": "eve"})

    async def scenario(app, pilot):
        await command(pilot, "/approve agent-eve")
        assert isinstance(app.screen, tui.Choice) and not called  # nothing happens before the click
        await pilot.click("#approve")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert called == ["agent-eve"]
        assert "connected to eve" in log_text(app)

    run(scenario)


def test_cancel_changes_nothing(home):
    async def scenario(app, pilot):
        await command(pilot, "/remove bob")
        await pilot.press("escape")
        await pilot.pause()
        assert PeerStore().get("agent-bob")
        assert "cancelled" in log_text(app)

    run(scenario)


def test_allow_sets_a_peers_skills(home):
    async def scenario(app, pilot):
        await command(pilot, "/allow bob echo,text.stats")
        assert PeerStore().get("agent-bob")["allowed"] == ["echo", "text.stats"]
        assert cells(app, "peers")[0][5] == "echo,text.stats"

    run(scenario)


def test_invite_shows_a_link_and_lists_it(home):
    async def scenario(app, pilot):
        await command(pilot, "/invite allow=echo expires=30m note=for-bob")
        assert isinstance(app.screen, tui.ShowLink)
        assert app.screen.link.startswith(invites.PREFIX)
        await pilot.press("escape")
        await pilot.pause()
        ((invite_id, expires, allows, note),) = cells(app, "invites")
        assert allows == "echo" and note == "for-bob" and expires in {"29 min", "30 min"}
        await command(pilot, f"/revoke {invite_id}")
        assert not invites.InviteStore().active()

    run(scenario)


def test_bad_commands_explain_themselves(home):
    async def scenario(app, pilot):
        await command(pilot, "/nope")
        await command(pilot, "/allow")
        await command(pilot, "/invite colour=red")
        text = log_text(app)
        assert "unknown command /nope" in text
        assert "usage: /allow <peer> <skill,skill>" in text
        assert "unknown option colour" in text

    run(scenario)
