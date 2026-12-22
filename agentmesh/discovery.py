"""LAN discovery over UDP multicast.

Each node announces {id, name, url} every few seconds and records the
announcements it hears. Discovery only finds nodes; it never grants access.
Announcements are unauthenticated (anyone on the LAN can send one), so the
fingerprint they carry is only a hint: `connect` verifies the real key over TLS.
Pairing still requires an explicit connect + approve.
"""

from __future__ import annotations

import contextlib
import json
import socket
import struct
import threading
import time
from collections.abc import Callable

from . import PROTOCOL_VERSION
from .config import Json, home, read_json, write_json

GROUP = "239.255.77.77"
PORT = 47777
INTERVAL = 5.0


def _listener() -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    sock.bind(("", PORT))
    mreq = struct.pack("4sl", socket.inet_aton(GROUP), socket.INADDR_ANY)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
    return sock


def _record(msg: Json, self_id: str) -> None:
    if msg.get("protocol") != PROTOCOL_VERSION or msg.get("id") == self_id:
        return
    path = home() / "discovered.json"
    seen = read_json(path, {})
    seen[msg["id"]] = {
        "name": str(msg.get("name"))[:80],
        "url": str(msg.get("url"))[:200],
        "fingerprint": str(msg.get("fingerprint", ""))[:64],
        "seen": time.time(),
    }
    write_json(path, seen)


def discovered(max_age: float = 60) -> dict[str, Json]:
    now = time.time()
    seen: dict[str, Json] = read_json(home() / "discovered.json", {})
    return {k: v for k, v in seen.items() if now - v["seen"] < max_age}


def start(card_fn: Callable[[], Json], stop: threading.Event) -> None:
    """Run announce + listen loops in daemon threads until `stop` is set."""

    def announce() -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)  # stay on the local network
        while not stop.is_set():
            card = card_fn()
            msg = {k: card[k] for k in ("id", "name", "url", "fingerprint")} | {"protocol": PROTOCOL_VERSION}
            with contextlib.suppress(OSError):
                sock.sendto(json.dumps(msg).encode(), (GROUP, PORT))
            stop.wait(INTERVAL)

    def listen() -> None:
        try:
            sock = _listener()
        except OSError:
            return
        sock.settimeout(1.0)
        self_id = card_fn()["id"]
        while not stop.is_set():
            try:
                data, _ = sock.recvfrom(4096)
                _record(json.loads(data), self_id)
            except (TimeoutError, ValueError, KeyError):
                continue
            except OSError:
                return

    for fn in (announce, listen):
        threading.Thread(target=fn, daemon=True).start()


def scan(seconds: float = 6.0, self_id: str = "") -> dict[str, Json]:
    """Listen for announcements for a few seconds (works without a running node)."""
    try:
        sock = _listener()
        sock.settimeout(0.5)
        end = time.time() + seconds
        while time.time() < end:
            try:
                data, _ = sock.recvfrom(4096)
                _record(json.loads(data), self_id)
            except (TimeoutError, ValueError, KeyError):
                pass
    except OSError:
        pass
    return discovered()
