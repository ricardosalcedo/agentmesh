"""Node identity, settings and the peer store, kept as JSON under AGENTMESH_HOME."""

from __future__ import annotations

import json
import os
import secrets
import socket
import threading
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_PORT = 7777

# Peer states
PENDING = "pending"      # they asked to connect; waiting for our approval
OUTGOING = "outgoing"    # we asked them; waiting for their approval
CONNECTED = "connected"
BLOCKED = "blocked"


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
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def new_token() -> str:
    return secrets.token_urlsafe(32)


def _read(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


def _write(path: Path, data: Any) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
    os.chmod(tmp, 0o600)  # files hold bearer tokens
    tmp.replace(path)


@dataclass
class Settings:
    id: str
    name: str
    host: str = "0.0.0.0"
    port: int = DEFAULT_PORT
    public_url: str = ""
    auto_accept: bool = False          # accept every connection request without asking
    discovery: bool = True             # announce/listen on the LAN via UDP multicast
    agent_command: list[str] = field(default_factory=list)  # e.g. ["claude", "-p"]; empty = agent.ask disabled
    default_allowed_skills: list[str] = field(default_factory=lambda: ["*"])

    @property
    def url(self) -> str:
        return self.public_url or f"http://{lan_ip()}:{self.port}"


def load_settings() -> Settings:
    path = home() / "node.json"
    data = _read(path, None)
    if data is None:
        data = asdict(Settings(id=f"agent-{uuid.uuid4().hex[:12]}", name=socket.gethostname()))
        _write(path, data)
    known = Settings.__dataclass_fields__.keys()
    return Settings(**{k: v for k, v in data.items() if k in known})


def save_settings(settings: Settings) -> None:
    _write(home() / "node.json", asdict(settings))


class PeerStore:
    """Peers keyed by agent id. Each record holds:

    token_in   - secret the peer must present when calling us
    token_out  - secret we present when calling the peer
    allowed    - skills this peer may run on our node ("*" = all public skills)
    """

    _lock = threading.RLock()

    def __init__(self, path: Path | None = None):
        self.path = path or home() / "peers.json"

    def all(self) -> dict[str, dict]:
        with self._lock:
            return _read(self.path, {})

    def get(self, peer_id: str) -> dict | None:
        return self.all().get(peer_id)

    def put(self, peer_id: str, record: dict) -> dict:
        with self._lock:
            peers = self.all()
            merged = {**peers.get(peer_id, {}), **record, "id": peer_id}
            peers[peer_id] = merged
            _write(self.path, peers)
            return merged

    def remove(self, peer_id: str) -> bool:
        with self._lock:
            peers = self.all()
            found = peers.pop(peer_id, None) is not None
            _write(self.path, peers)
            return found

    def connected(self) -> list[dict]:
        return [p for p in self.all().values() if p.get("status") == CONNECTED]
