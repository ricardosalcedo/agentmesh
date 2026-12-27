"""Node identity, settings and the peer store, kept as JSON under AGENTMESH_HOME."""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlsplit

from .identity import Identity, load_or_create

Json = dict[str, Any]

DEFAULT_PORT = 7777
# A node exists to be reachable by LAN peers; see SECURITY.md for exposure guidance.
ALL_INTERFACES = "0.0.0.0"  # noqa: S104  # nosec B104

# Peer states
PENDING = "pending"  # they asked to connect; waiting for our approval
OUTGOING = "outgoing"  # we asked them; waiting for their approval
CONNECTED = "connected"
BLOCKED = "blocked"


MAX_URL = 512


class InvalidURLError(ValueError):
    pass


def check_url(url: str) -> str:
    """Accept only https URLs with a host. Peer URLs come from untrusted input."""
    if len(url) > MAX_URL:
        raise InvalidURLError(f"URL longer than {MAX_URL} characters")
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise InvalidURLError(f"not an https URL: {url!r} (nodes only speak TLS)")
    return url.rstrip("/")


# C0/C1 control characters, plus the Unicode marks that reorder or hide text.
_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069]")
_CONTROL_BUT_LINES = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069]")


def printable(text: Any, limit: int = 200, *, lines: bool = False) -> str:
    """Text from another machine, safe to print: control characters (terminal escape codes,
    text-reordering marks) become "?", and it is cut to `limit` characters. With `lines`,
    newlines and tabs are kept."""
    return (_CONTROL_BUT_LINES if lines else _CONTROL).sub("?", str(text))[:limit]


def home() -> Path:
    path = Path(os.environ.get("AGENTMESH_HOME", Path.home() / ".agentmesh"))
    path.mkdir(parents=True, exist_ok=True)
    (path / "skills").mkdir(exist_ok=True)
    return path


def lan_ip() -> str:
    """Best-effort guess of this machine's LAN address (no packets are sent)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return str(s.getsockname()[0])
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def new_token() -> str:
    return secrets.token_urlsafe(32)


T = TypeVar("T")
WINDOWS_RETRY_SECONDS = 2.0


def _retrying(action: Callable[[], T]) -> T:
    """Run a file action, retrying briefly on Windows. There a file can't be replaced while
    another process has it open, nor opened while it is being replaced (PermissionError,
    WinError 5 or 32), so a node and the CLI touching peers.json together can collide.
    Elsewhere these errors are real and are raised at once."""
    deadline = time.monotonic() + WINDOWS_RETRY_SECONDS
    delay = 0.01
    while True:
        try:
            return action()
        except PermissionError:
            if str(sys.platform) != "win32" or time.monotonic() > deadline:  # str(): checked at run time
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.2)


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(_retrying(path.read_text))
    except FileNotFoundError:
        return default


def write_json(path: Path, data: Any) -> None:
    """Atomic write, owner-only permissions (files may hold bearer tokens).

    The temp file is unique per writer, so two processes never write into the same one.
    """
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
        os.chmod(tmp, 0o600)
        _retrying(lambda: tmp.replace(path))
    finally:
        tmp.unlink(missing_ok=True)


@contextlib.contextmanager
def file_lock(path: Path) -> Iterator[None]:
    """Exclusive lock across processes (the node and CLI commands share peers.json)."""
    with open(path.with_name(path.name + ".lock"), "a+b") as f:
        os.chmod(f.name, 0o600)
        if sys.platform == "win32":
            import msvcrt

            f.seek(0)
            while True:
                try:
                    msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:  # LK_LOCK gives up after ~10 s; keep waiting
                    continue
            try:
                yield
            finally:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)


@dataclass
class Settings:
    id: str
    name: str
    host: str = ALL_INTERFACES
    port: int = DEFAULT_PORT
    public_url: str = ""
    auto_accept: bool = False  # accept every connection request without asking
    discovery: bool = True  # announce/listen on the LAN via UDP multicast
    agent_command: list[str] = field(default_factory=list)  # e.g. ["claude", "-p"]; empty = agent.ask disabled
    default_allowed_skills: list[str] = field(default_factory=lambda: ["*"])
    rate_limit: int = 120  # tasks per minute each peer may send (0 = no limit)
    max_in_flight: int = 8  # tasks each peer may have queued or running at once (0 = no limit)

    @property
    def url(self) -> str:
        return self.public_url or f"https://{lan_ip()}:{self.port}"

    @property
    def identity(self) -> Identity:
        return load_or_create(home())

    @property
    def fingerprint(self) -> str:
        return self.identity.fingerprint


def load_settings() -> Settings:
    """Load node.json, creating it (and the node's key pair) on first use.

    The id always comes from the key, so a node created before keys existed is
    migrated to its key-derived id here.
    """
    path = home() / "node.json"
    node_id = load_or_create(home()).id
    data = read_json(path, None) or asdict(Settings(id=node_id, name=socket.gethostname()))
    if data.get("id") != node_id or not path.exists():
        data["id"] = node_id
        write_json(path, data)
    known = Settings.__dataclass_fields__.keys()
    return Settings(**{k: v for k, v in data.items() if k in known})


def save_settings(settings: Settings) -> None:
    write_json(home() / "node.json", asdict(settings))


class PeerStore:
    """Peers keyed by agent id. Each record holds:

    token_in   - secret the peer must present when calling us
    token_out  - secret we present when calling the peer
    allowed    - skills this peer may run on our node ("*" = all public skills)
    """

    _lock = threading.RLock()  # threads in this process; file_lock() covers other processes

    def __init__(self, path: Path | None = None):
        self.path = path or home() / "peers.json"

    def all(self) -> dict[str, Json]:
        with self._lock:
            peers: dict[str, Json] = read_json(self.path, {})
            return peers

    def get(self, peer_id: str) -> Json | None:
        return self.all().get(peer_id)

    @contextlib.contextmanager
    def _updating(self) -> Iterator[dict[str, Json]]:
        """Read-modify-write under both locks, so no other thread or process loses an update."""
        with self._lock, file_lock(self.path):
            peers = self.all()
            yield peers
            write_json(self.path, peers)

    def put(self, peer_id: str, record: Json) -> Json:
        with self._updating() as peers:
            merged = {**peers.get(peer_id, {}), **record, "id": peer_id}
            peers[peer_id] = merged
        return merged

    def rename(self, old_id: str, new_id: str, **updates: Any) -> Json:
        """Move a peer's record to a new id (its key was rotated), keeping tokens and permissions."""
        with self._updating() as peers:
            record = peers.pop(old_id, None)
            if record is None:
                raise KeyError(old_id)
            peers[new_id] = {**record, **updates, "id": new_id}
        return peers[new_id]

    def block(self, peer_id: str) -> Json:
        """Revoke both tokens and refuse future requests from this peer."""
        with self._updating() as peers:
            record = {k: v for k, v in peers.get(peer_id, {}).items() if k not in {"token_in", "token_out"}}
            peers[peer_id] = {**record, "id": peer_id, "status": BLOCKED}
        return peers[peer_id]

    def remove(self, peer_id: str) -> bool:
        with self._updating() as peers:
            return peers.pop(peer_id, None) is not None  # the file is written as the block exits

    def with_status(self, status: str) -> list[Json]:
        return [p for p in self.all().values() if p.get("status") == status]

    def connected(self) -> list[Json]:
        return self.with_status(CONNECTED)
