"""One-time invite links: pairing without comparing fingerprints by hand.

`agentmesh invite` prints a link holding this node's URL, its key fingerprint and a random
one-time code. `agentmesh connect <link>` pins that fingerprint on first contact (so an
interceptor is refused) and presents the code. If the code is valid, unused and not expired,
the inviting node approves the pairing at once, limited to the skills named in the invite.

Only a hash of each code is stored. A code works once: a leaked link that was already used
is worthless, and an unused one stops working when it expires or is revoked.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import re
import secrets
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from .config import InvalidURLError, Json, check_url, file_lock, home, read_json, write_json
from .identity import IdentityError, normalize_fingerprint

PREFIX = "agentmesh://invite?"
DEFAULT_TTL = 15 * 60
MAX_TTL = 7 * 24 * 3600
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


class InviteError(Exception):
    """An invite link or code that cannot be used."""


@dataclass(frozen=True)
class Invite:
    url: str
    fingerprint: str
    code: str


def make_link(url: str, fingerprint: str, code: str) -> str:
    return PREFIX + urlencode({"url": url, "fp": fingerprint, "code": code})


def is_link(text: str) -> bool:
    return text.strip().startswith(PREFIX)


def parse_link(text: str) -> Invite:
    """Read an invite link, checking every part before anything is contacted."""
    text = text.strip()
    if not is_link(text):
        raise InviteError("not an AgentMesh invite link")
    query = parse_qs(urlsplit(text).query, strict_parsing=False)
    try:
        url, fp, code = (query[k][0] for k in ("url", "fp", "code"))
    except (KeyError, IndexError):
        raise InviteError("invite link is incomplete: it needs url, fp and code") from None
    try:
        return Invite(check_url(url), normalize_fingerprint(fp), code)
    except (InvalidURLError, IdentityError) as e:
        raise InviteError(f"invite link is invalid: {e}") from None


def parse_ttl(text: str) -> int:
    """'15m', '2h', '1d' or a number of seconds; between 1 minute and 7 days."""
    m = re.fullmatch(r"\s*(\d+)\s*([smhd]?)\s*", text)
    if not m:
        raise InviteError(f"bad duration {text!r}: use e.g. 15m, 2h or 1d")
    seconds = int(m.group(1)) * _UNITS[m.group(2) or "s"]
    if not 60 <= seconds <= MAX_TTL:
        raise InviteError("an invite must last between 1 minute and 7 days")
    return seconds


def _digest(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


class InviteStore:
    """Invites keyed by a short id. Each record holds the code's hash, its expiry, the skills
    the invited peer may use (None = the node's defaults), and who used it."""

    _lock = threading.RLock()

    def __init__(self, path: Path | None = None):
        self.path = path or home() / "invites.json"

    def all(self) -> dict[str, Json]:
        with self._lock:
            invites: dict[str, Json] = read_json(self.path, {})
            return invites

    @contextlib.contextmanager
    def _updating(self) -> Iterator[dict[str, Json]]:
        with self._lock, file_lock(self.path):
            invites = self.all()
            yield invites
            now = time.time()  # drop invites that can no longer be used, after a day of history
            for key in [k for k, v in invites.items() if v["expires"] < now - 86400]:
                del invites[key]
            write_json(self.path, invites)

    def create(self, ttl: int = DEFAULT_TTL, allowed: list[str] | None = None, note: str = "") -> tuple[str, Json]:
        """Make a new invite; returns the code (shown once, never stored) and its record."""
        code = secrets.token_urlsafe(24)
        digest = _digest(code)
        now = time.time()
        record: Json = {
            "id": digest[:8],
            "hash": digest,
            "created": now,
            "expires": now + ttl,
            "allowed": allowed,
            "note": note[:200],
            "used_by": None,
        }
        with self._updating() as invites:
            invites[record["id"]] = record
        return code, record

    def redeem(self, code: str, peer_id: str) -> Json:
        """Use a code once. Raises InviteError if it is unknown, used, revoked or expired."""
        digest = _digest(str(code))
        with self._updating() as invites:
            record = next((v for v in invites.values() if hmac.compare_digest(v["hash"], digest)), None)
            if record is None or record.get("used_by") or record.get("revoked") or record["expires"] < time.time():
                raise InviteError("invite is unknown, already used, revoked or expired")
            record.update(used_by=peer_id, used_at=time.time())
            return dict(record)

    def active(self) -> list[Json]:
        now = time.time()
        return [v for v in self.all().values() if not v.get("used_by") and not v.get("revoked") and v["expires"] >= now]

    def revoke(self, invite_id: str) -> bool:
        with self._updating() as invites:
            record = invites.get(invite_id)
            if record is None or record.get("used_by") or record.get("revoked"):
                return False
            record["revoked"] = time.time()
            return True
