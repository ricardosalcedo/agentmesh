"""One-time invite links: parsing, the store's rules, and pairing real nodes with them."""

import json
import stat
import time

import pytest

from agentmesh import invites
from agentmesh.invites import InviteError, InviteStore, make_link, parse_link, parse_ttl

FP = "ab" * 32


def peers(node):
    """The node's peers; none yet if it has never recorded one."""
    path = node.home / "peers.json"
    return json.loads(path.read_text()) if path.exists() else {}


def wait_connected(a, b, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if a.peers().get(b.id, {}).get("status") == b.peers().get(a.id, {}).get("status") == "connected":
            return
        time.sleep(0.1)
    raise AssertionError("pairing did not complete")


# ---- links ------------------------------------------------------------------


def test_link_round_trip():
    link = make_link("https://10.0.0.5:7777", FP, "c0de-xyz")
    inv = parse_link(link)
    assert (inv.url, inv.fingerprint, inv.code) == ("https://10.0.0.5:7777", FP, "c0de-xyz")
    assert invites.is_link("  " + link + "\n")


@pytest.mark.parametrize(
    "link",
    [
        "https://10.0.0.5:7777",  # a plain URL is not an invite
        "agentmesh://invite?url=https://10.0.0.5:7777&fp=" + FP,  # no code
        "agentmesh://invite?url=http://10.0.0.5:7777&fp=" + FP + "&code=x",  # not https
        "agentmesh://invite?url=https://10.0.0.5:7777&fp=nothex&code=x",  # bad fingerprint
    ],
)
def test_bad_links_are_refused(link):
    with pytest.raises(InviteError):
        parse_link(link)


@pytest.mark.parametrize(("text", "seconds"), [("15m", 900), ("2h", 7200), ("1d", 86400), ("90", 90)])
def test_parse_ttl(text, seconds):
    assert parse_ttl(text) == seconds


@pytest.mark.parametrize("text", ["10s", "8d", "soon", "-5m", ""])
def test_parse_ttl_refuses_out_of_range(text):
    with pytest.raises(InviteError):
        parse_ttl(text)


# ---- store ------------------------------------------------------------------


def test_code_works_once_and_only_its_hash_is_stored(tmp_path):
    store = InviteStore(tmp_path / "invites.json")
    code, record = store.create(allowed=["echo"])
    raw = (tmp_path / "invites.json").read_text()
    assert code not in raw and record["hash"] in raw
    assert stat.S_IMODE((tmp_path / "invites.json").stat().st_mode) == 0o600
    used = store.redeem(code, "agent-one")
    assert used["allowed"] == ["echo"] and used["used_by"] == "agent-one"
    with pytest.raises(InviteError):
        store.redeem(code, "agent-two")
    assert store.active() == []


def test_unknown_expired_and_revoked_codes_are_refused(tmp_path):
    store = InviteStore(tmp_path / "invites.json")
    with pytest.raises(InviteError):
        store.redeem("never-made", "agent-x")

    expired, rec = store.create(ttl=60)
    data = json.loads((tmp_path / "invites.json").read_text())
    data[rec["id"]]["expires"] = time.time() - 1
    (tmp_path / "invites.json").write_text(json.dumps(data))
    with pytest.raises(InviteError):
        store.redeem(expired, "agent-x")

    revoked, rec = store.create()
    assert store.revoke(rec["id"]) is True
    assert store.revoke(rec["id"]) is False  # already revoked
    with pytest.raises(InviteError):
        store.redeem(revoked, "agent-x")
    assert store.active() == []


# ---- real nodes -------------------------------------------------------------


def _invite(node, *args):
    out = node.cli("invite", *args)
    return next(line for line in out.splitlines() if line.startswith("agentmesh://invite?"))


def test_invite_pairs_without_manual_approval_and_limits_skills(nodes):
    a, b = nodes("alice"), nodes("bob")  # both in manual-accept mode
    link = _invite(a, "--allow", "echo", "--expires", "5m")
    out = b.cli("connect", link)
    assert "invite accepted" in out and "verified" in out
    wait_connected(a, b)
    assert a.peers()[b.id]["allowed"] == ["echo"]
    assert b.peers()[a.id]["verified"] is True
    assert "no unused invites" in a.cli("invites")
    events = [json.loads(line) for line in (a.home / "audit.log").read_text().splitlines()]
    assert any(e.get("event") == "connect_request" and e.get("invite") for e in events)


def test_used_link_is_refused_and_leaves_nothing_behind(nodes):
    a, b, c = nodes("alice"), nodes("bob"), nodes("carol")
    link = _invite(a)
    b.cli("connect", link)
    wait_connected(a, b)
    out = c.cli("connect", link, check=False)
    assert "already used" in out
    assert a.id not in peers(c)  # no half-made pairing on the second user's side
    assert c.id not in peers(a)


def test_link_with_the_wrong_key_is_refused_before_the_code_is_used(nodes):
    a, b = nodes("alice"), nodes("bob")
    link = _invite(a)
    inv = parse_link(link)
    forged = make_link(inv.url, "cd" * 32, inv.code)  # someone else's key, as an interceptor would use
    out = b.cli("connect", forged, check=False)
    assert "fingerprint" in out.lower() or "key" in out.lower()
    assert b.id not in peers(a)
    assert "expires in" in a.cli("invites")  # the real invite is still unused
    b.cli("connect", link)  # and still works
    wait_connected(a, b)


def test_revoked_invite_is_refused(nodes):
    a, b = nodes("alice"), nodes("bob")
    link = _invite(a)
    invite_id = next(line.split()[0] for line in a.cli("invites").splitlines() if "expires in" in line)
    assert "revoked" in a.cli("invites", "--revoke", invite_id)
    out = b.cli("connect", link, check=False)
    assert "revoked" in out
    assert b.id not in peers(a) and a.id not in peers(b)


def test_plain_connect_still_waits_for_approval(nodes):
    a, b = nodes("alice"), nodes("bob")
    b.cli("connect", a.url, "--fingerprint", a.fingerprint)
    time.sleep(0.5)
    assert a.peers()[b.id]["status"] == "pending"
