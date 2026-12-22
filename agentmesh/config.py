"""Node identity, settings and the peer store, kept as JSON under AGENTMESH_HOME."""

from __future__ import annotations

import json
import os
import secrets
import socket
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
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


class InvalidURLError(ValueError):
    pass


def check_url(url: str) -> str:
    """Accept only https URLs with a host. Peer URLs come from untrusted input."""
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise InvalidURLError(f"not an https URL: {url!r} (nodes only speak TLS)")
    return url.rstrip("/")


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


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


def write_json(path: Path, data: Any) -> None:
    """Atomic write, owner-only permissions (files may hold bearer tokens)."""
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
    os.chmod(tmp, 0o600)
    tmp.replace(path)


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

    _lock = threading.RLock()

    def __init__(self, path: Path | None = None):
        self.path = path or home() / "peers.json"

    def all(self) -> dict[str, Json]:
        with self._lock:
            peers: dict[str, Json] = read_json(self.path, {})
            return peers

    def get(self, peer_id: str) -> Json | None:
        return self.all().get(peer_id)

    def put(self, peer_id: str, record: Json) -> Json:
        with self._lock:
            peers = self.all()
            merged = {**peers.get(peer_id, {}), **record, "id": peer_id}
            peers[peer_id] = merged
            write_json(self.path, peers)
            return merged

    def block(self, peer_id: str) -> Json:
        """Revoke both tokens and refuse future requests from this peer."""
        with self._lock:
            peers = self.all()
            record = {k: v for k, v in peers.get(peer_id, {}).items() if k not in {"token_in", "token_out"}}
            peers[peer_id] = {**record, "id": peer_id, "status": BLOCKED}
            write_json(self.path, peers)
            return peers[peer_id]

    def remove(self, peer_id: str) -> bool:
        with self._lock:
            peers = self.all()
            found = peers.pop(peer_id, None) is not None
            write_json(self.path, peers)
            return found

    def with_status(self, status: str) -> list[Json]:
        return [p for p in self.all().values() if p.get("status") == status]

    def connected(self) -> list[Json]:
        return self.with_status(CONNECTED)
