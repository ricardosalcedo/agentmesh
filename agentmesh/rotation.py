"""Signed key rotation.

A node's identity is its key, and its id is derived from the key's fingerprint, so a new
key means a new id. Rotation lets peers follow that change without re-pairing:

1. `agentmesh rotate-key` (with the node stopped) makes a new key. The old key signs a
   statement, "my next key has fingerprint F", which is appended to `rotation.json` as a
   chain. The old key is then gone: only the new one is on disk.
2. Each connected peer is told, over the usual pinned and authenticated request
   (`POST /a2a/rotate`). The peer checks the chain against the key it pinned, then moves
   its record to the new id, keeping tokens and permissions.
3. Peers that were offline are told when the node next starts, every few minutes while it
   runs, or before it calls them. If such a peer calls first, its client sees a different
   key, fetches the chain from `/.well-known/agentmesh-rotation`, and re-pins only if the
   chain is signed by the key it pinned and ends at the key the node now presents.

A statement is only as safe as the old key: whoever holds it could also rotate. Rotation
replaces a key you still control; it does not recover a stolen one.
"""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path
from typing import Any

from . import identity
from .config import Json, home, read_json, write_json

ROTATION_FILE = "rotation.json"
MAX_CHAIN = 32
RESEND_EVERY = 300.0  # seconds between attempts to tell peers that haven't confirmed yet


class RotationError(ValueError):
    pass


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _unb64(text: Any) -> bytes:
    if not isinstance(text, str):
        raise RotationError("malformed rotation statement")
    try:
        return base64.b64decode(text, validate=True)
    except ValueError:
        raise RotationError("malformed rotation statement") from None


def _signed_bytes(stmt: Json) -> bytes:
    fields = {k: stmt[k] for k in ("v", "old_spki", "new_fingerprint", "issued")}
    return json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()


def make_statement(old_key: Path, new_fingerprint: str) -> Json:
    stmt: Json = {
        "v": 1,
        "old_spki": _b64(identity.public_spki(old_key)),
        "new_fingerprint": new_fingerprint,
        "issued": int(time.time()),
    }
    stmt["signature"] = _b64(identity.sign(old_key, _signed_bytes(stmt)))
    return stmt


def _link(stmt: Any) -> tuple[str, str]:
    """(old fingerprint, new fingerprint) of one statement, after checking its signature."""
    if not isinstance(stmt, dict) or stmt.get("v") != 1:
        raise RotationError("malformed rotation statement")
    spki = _unb64(stmt.get("old_spki"))
    try:
        new = identity.normalize_fingerprint(str(stmt.get("new_fingerprint", "")))
        signed = _signed_bytes(stmt)
    except (KeyError, identity.IdentityError):
        raise RotationError("malformed rotation statement") from None
    if not identity.verify(spki, _unb64(stmt.get("signature")), signed):
        raise RotationError("a rotation statement has a bad signature")
    return identity.fingerprint_of_spki(spki), new


def follow(chain: Any, pinned: str) -> str:
    """The fingerprint a peer that pinned `pinned` should move to. Every statement's
    signature is checked, and from `pinned` on each must be signed by the key before it.
    Raises RotationError otherwise."""
    if not isinstance(chain, list) or not chain or len(chain) > MAX_CHAIN:
        raise RotationError("a rotation chain is a list of 1 to 32 statements")
    links = [_link(stmt) for stmt in chain]
    if identity.fingerprints_match(links[-1][1], pinned):
        return pinned  # already followed (a resend): nothing to do
    starts = [n for n, (old, _) in enumerate(links) if identity.fingerprints_match(old, pinned)]
    if not starts:
        raise RotationError("the rotation chain does not start from the key we pinned")
    current = pinned
    for old, new in links[starts[0] :]:
        if not identity.fingerprints_match(old, current):
            raise RotationError("the rotation chain is broken")
        current = new
    return current


# ---- this node's own rotation record --------------------------------------------------


def _path(base: Path | None = None) -> Path:
    return (base or home()) / ROTATION_FILE


def load(base: Path | None = None) -> Json:
    """{"chain": [statements], "pending": {peer_id: fingerprint that peer still pins}}."""
    data: Json = read_json(_path(base), {})
    return {"chain": list(data.get("chain", [])), "pending": dict(data.get("pending", {}))}


def save(record: Json, base: Path | None = None) -> None:
    write_json(_path(base), record)


def public(base: Path | None = None) -> Json | None:
    chain = load(base)["chain"]
    return {"chain": chain} if chain else None
