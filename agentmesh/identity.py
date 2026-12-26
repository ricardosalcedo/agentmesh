"""Node identity: a long-lived key pair, a self-signed TLS certificate, and its fingerprint.

Trust works like SSH. A node's identity is its public key. The fingerprint is the
SHA-256 of the key (SubjectPublicKeyInfo), so it stays the same if the certificate
is re-issued. The agent id is derived from the fingerprint, so a node cannot claim
an id that belongs to another key.

Connections are TLS 1.3. Certificates are self-signed, so instead of certificate
authorities each side pins the peer's fingerprint: recorded at first contact (or
given up front with `connect --fingerprint`), and required on every later
connection.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import os
import ssl
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

KEY_FILE = "node.key"
CERT_FILE = "node.crt"
ID_HEX_CHARS = 20  # 80 bits of the fingerprint in the agent id; the full fingerprint is always checked
CERT_VALIDITY = _dt.timedelta(days=3650)


class IdentityError(ValueError):
    pass


@dataclass(frozen=True)
class Identity:
    key_path: Path
    cert_path: Path
    fingerprint: str  # 64 lowercase hex chars

    @property
    def id(self) -> str:
        return node_id(self.fingerprint)


def node_id(fingerprint: str) -> str:
    return "agent-" + fingerprint[:ID_HEX_CHARS]


def normalize_fingerprint(text: str) -> str:
    """Accept fingerprints with spaces, colons or any case."""
    fp = "".join(ch for ch in text.lower() if ch in "0123456789abcdef")
    if len(fp) != 64:
        raise IdentityError("a fingerprint is 64 hex characters (spaces and colons are ignored)")
    return fp


def display_fingerprint(fingerprint: str) -> str:
    """Human-friendly form for comparing out loud: 16 groups of 4."""
    return " ".join(fingerprint[i : i + 4] for i in range(0, len(fingerprint), 4)).upper()


def fingerprints_match(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def fingerprint_of_cert(der: bytes) -> str:
    cert = x509.load_der_x509_certificate(der)
    spki = cert.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return hashlib.sha256(spki).hexdigest()


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def _create(key_path: Path, cert_path: Path) -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    spki = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, node_id(hashlib.sha256(spki).hexdigest()))])
    now = _dt.datetime.now(_dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - _dt.timedelta(minutes=5))
        .not_valid_after(now + CERT_VALIDITY)
        .sign(key, hashes.SHA256())
    )
    _write_private(
        key_path,
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()),
    )
    _write_private(cert_path, cert.public_bytes(serialization.Encoding.PEM))


def load_or_create(home: Path) -> Identity:
    key_path, cert_path = home / KEY_FILE, home / CERT_FILE
    if not (key_path.exists() and cert_path.exists()):
        _create(key_path, cert_path)
    cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    return Identity(key_path, cert_path, fingerprint_of_cert(cert.public_bytes(serialization.Encoding.DER)))


def _base_context(purpose: ssl.Purpose) -> ssl.SSLContext:
    ctx = ssl.create_default_context(purpose)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3  # every node is ours: no reason to accept older TLS
    return ctx


def server_context(identity: Identity) -> ssl.SSLContext:
    ctx = _base_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(identity.cert_path, identity.key_path)
    return ctx


def client_context() -> ssl.SSLContext:
    """TLS 1.3 without CA validation: the caller MUST check the peer's key fingerprint.

    Certificates are self-signed, so there is no CA to validate against. Security
    comes from comparing the presented key with the pinned fingerprint instead;
    see `client._request`.
    """
    ctx = _base_context(ssl.Purpose.SERVER_AUTH)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # nosec B501 - replaced by fingerprint pinning
    return ctx


def public_spki(key_path: Path) -> bytes:
    """The DER SubjectPublicKeyInfo of the key in `key_path`; its SHA-256 is the fingerprint."""
    key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    return key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)


def fingerprint_of_spki(spki: bytes) -> str:
    return hashlib.sha256(spki).hexdigest()


def sign(key_path: Path, data: bytes) -> bytes:
    key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise IdentityError("node.key is not an EC key")
    return key.sign(data, ec.ECDSA(hashes.SHA256()))


def verify(spki: bytes, signature: bytes, data: bytes) -> bool:
    try:
        key = serialization.load_der_public_key(spki)
        if not isinstance(key, ec.EllipticCurvePublicKey):
            return False
        key.verify(signature, data, ec.ECDSA(hashes.SHA256()))
    except (ValueError, TypeError, InvalidSignature):
        return False
    return True


def create_at(key_path: Path, cert_path: Path) -> str:
    """Make a new key pair and certificate at these paths; return its fingerprint."""
    _create(key_path, cert_path)
    return fingerprint_of_spki(public_spki(key_path))
