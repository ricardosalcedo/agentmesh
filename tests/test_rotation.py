"""Signed key rotation: the chain checks on their own, then real nodes following a rotation."""

import base64
import json
import time

import pytest
from helpers import pair

from agentmesh import client, identity, rotation
from agentmesh.config import PeerStore, read_json
from agentmesh.identity import node_id


def _key(tmp_path, name):
    key, cert = tmp_path / f"{name}.key", tmp_path / f"{name}.crt"
    return key, identity.create_at(key, cert)


def _chain(tmp_path, n):
    """Keys k0..kn and the chain k0 -> k1 -> ... -> kn."""
    keys = [_key(tmp_path, f"k{i}") for i in range(n + 1)]
    chain = [rotation.make_statement(keys[i][0], keys[i + 1][1]) for i in range(n)]
    return [fp for _, fp in keys], chain


# ---- the chain ------------------------------------------------------------------------


def test_one_rotation_is_followed(tmp_path):
    fps, chain = _chain(tmp_path, 1)
    assert rotation.follow(chain, fps[0]) == fps[1]


def test_a_peer_follows_from_whichever_key_it_pinned(tmp_path):
    fps, chain = _chain(tmp_path, 3)
    assert rotation.follow(chain, fps[0]) == fps[3]
    assert rotation.follow(chain, fps[2]) == fps[3]


def test_a_resend_changes_nothing(tmp_path):
    fps, chain = _chain(tmp_path, 2)
    assert rotation.follow(chain, fps[2]) == fps[2]


def test_a_chain_from_another_key_is_refused(tmp_path):
    _, chain = _chain(tmp_path, 1)
    _, stranger = _key(tmp_path, "stranger")
    with pytest.raises(rotation.RotationError, match="does not start from the key we pinned"):
        rotation.follow(chain, stranger)


def test_a_forged_signature_is_refused(tmp_path):
    """Someone who only knows our public key can't name our next key."""
    fps, chain = _chain(tmp_path, 1)
    attacker_key, attacker_fp = _key(tmp_path, "attacker")
    forged = {**chain[0], "new_fingerprint": attacker_fp}
    forged["signature"] = base64.b64encode(identity.sign(attacker_key, rotation._signed_bytes(forged))).decode()
    with pytest.raises(rotation.RotationError, match="bad signature"):
        rotation.follow([forged], fps[0])
    tampered = {**chain[0], "new_fingerprint": attacker_fp}  # the real signature, a different key
    with pytest.raises(rotation.RotationError, match="bad signature"):
        rotation.follow([tampered], fps[0])


def test_a_broken_chain_is_refused(tmp_path):
    fps, chain = _chain(tmp_path, 1)
    other_key, _ = _key(tmp_path, "other")
    _, elsewhere = _key(tmp_path, "elsewhere")
    detour = rotation.make_statement(other_key, elsewhere)  # signed, but not by fps[1]
    with pytest.raises(rotation.RotationError, match="broken"):
        rotation.follow([*chain, detour], fps[0])


@pytest.mark.parametrize("chain", [None, [], "x", [{"v": 2}], [{"v": 1, "old_spki": 5}], [{}] * 40])
def test_malformed_chains_are_refused(chain):
    with pytest.raises(rotation.RotationError):
        rotation.follow(chain, "0" * 64)


# ---- nodes ------------------------------------------------------------------------------


def _until(check, seconds=15.0):
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.1)


def _echo(node, peer_id):
    return json.loads(node.cli("ask", "echo", "--peer", peer_id, "--input", '{"hi": 1}'))["result"]


def test_rotation_is_refused_while_the_node_runs(nodes):
    a = nodes("alice")
    out = a.cli("rotate-key", check=False)
    assert "stop the node first" in out
    assert identity.load_or_create(a.home).fingerprint == a.fingerprint


def test_connected_peers_follow_a_rotation(nodes):
    a, b = nodes("alice"), nodes("bob", auto_accept=True)
    pair(a, b)
    b.cli("allow", a.id, "echo")  # a permission to carry over
    old_id = a.id
    a.stop()
    out = a.cli("rotate-key")
    assert f"told {b.id}" in out
    a.start()
    assert a.id != old_id
    peers = b.peers()
    assert old_id not in peers
    assert peers[a.id]["fingerprint"] == a.fingerprint
    assert peers[a.id]["allowed"] == ["echo"]
    assert peers[a.id]["status"] == "connected"
    assert _echo(a, b.id) == {"hi": 1}  # a calls b under its new id
    assert _echo(b, a.id) == {"hi": 1}  # b calls a, pinned to the new key
    assert not read_json(a.home / "rotation.json", {})["pending"]


def test_an_offline_peer_is_told_when_the_node_starts(nodes):
    a, b = nodes("alice"), nodes("bob", auto_accept=True)
    pair(a, b)
    a.stop()
    b.stop()
    out = a.cli("rotate-key")
    assert f"not yet: {b.id}" in out
    b.start()
    a.start()
    _until(lambda: a.id in b.peers())
    assert _echo(b, a.id) == {"hi": 1}


def test_a_peer_that_calls_first_follows_the_signed_chain(nodes):
    """b missed the rotation and calls a before a tells it: b checks a's published chain
    instead of reporting an interception."""
    a, b = nodes("alice"), nodes("bob", auto_accept=True)
    pair(a, b)
    old_id = a.id
    a.stop()
    b.stop()
    a.cli("rotate-key")
    record = read_json(a.home / "rotation.json", {})
    (a.home / "rotation.json").write_text(json.dumps({**record, "pending": {}}))  # a won't tell b
    a.start()
    b.start()
    assert _echo(b, old_id) == {"hi": 1}  # b only knows the old id
    peers = b.peers()
    assert old_id not in peers
    assert peers[a.id]["fingerprint"] == a.fingerprint
    assert _echo(a, b.id) == {"hi": 1}  # and b accepts a under its new id


def test_a_replaced_key_without_a_valid_chain_is_still_refused(nodes, tmp_path):
    """The interception case stays an error: a new key whose 'rotation' isn't signed by
    the key b pinned."""
    a, b = nodes("alice"), nodes("bob", auto_accept=True)
    pair(a, b)
    old_id = a.id
    a.stop()
    real_spki = identity.public_spki(a.home / "node.key")
    (a.home / "node.key").unlink()
    (a.home / "node.crt").unlink()
    impostor_fp = identity.create_at(a.home / "node.key", a.home / "node.crt")
    signer, _ = _key(tmp_path, "signer")
    fake = {"v": 1, "old_spki": base64.b64encode(real_spki).decode(), "new_fingerprint": impostor_fp, "issued": 0}
    fake["signature"] = base64.b64encode(identity.sign(signer, rotation._signed_bytes(fake))).decode()
    (a.home / "rotation.json").write_text(json.dumps({"chain": [fake], "pending": {}}))
    a.start()
    out = b.cli("ask", "echo", "--peer", old_id, "--input", "{}", check=False)
    assert "key changed" in out
    assert b.peers()[old_id]["fingerprint"] != impostor_fp


def test_following_a_rotation_already_applied_by_the_peers_notice(tmp_path, monkeypatch):
    """The rotated node's notice and our own call can both move the record at once; the
    call that finds it already moved to the right key must not report a key mismatch."""
    monkeypatch.setenv("AGENTMESH_HOME", str(tmp_path))
    old_fp, new_fp = "aa" * 32, "bb" * 32
    old_id, new_id = node_id(old_fp), node_id(new_fp)
    PeerStore().put(new_id, {"fingerprint": new_fp, "url": "https://127.0.0.1:1", "status": "connected"})
    monkeypatch.setattr(client, "_request", lambda *a, **k: ({"chain": ["signed"]}, new_fp))
    monkeypatch.setattr(client.rotation, "follow", lambda chain, pinned: new_fp)
    peer = {"id": old_id, "fingerprint": old_fp, "url": "https://127.0.0.1:1"}
    assert client.follow_rotation(peer) is True
    assert peer["id"] == new_id and peer["fingerprint"] == new_fp

    PeerStore().put(new_id, {"fingerprint": "cc" * 32})  # moved, but to some other key: refuse
    assert client.follow_rotation({"id": old_id, "fingerprint": old_fp, "url": "https://127.0.0.1:1"}) is False
