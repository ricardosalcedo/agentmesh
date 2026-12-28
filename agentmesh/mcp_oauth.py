"""OAuth 2.1 sign-in for ``agentmesh mcp --http --oauth``.

Apps that only sign in to MCP servers with OAuth, such as ChatGPT on the web, can't send a
fixed bearer token. With ``--oauth`` the endpoint is also its own small authorization server,
as the MCP authorization spec describes:

- **Discovery.** ``/.well-known/oauth-protected-resource`` (RFC 9728) points apps to this
  server, and ``/.well-known/oauth-authorization-server`` (RFC 8414) lists its endpoints.
- **Clients.** Apps register themselves at ``/register`` (RFC 7591), or you register one
  with ``agentmesh mcp --add-oauth-client <redirect URI>`` for apps that ask for a client ID.
  Public clients only: PKCE (S256) instead of a client secret.
- **Approval.** ``/authorize`` shows a page that asks for this endpoint's token, the one
  ``agentmesh mcp --show-token`` prints. Only someone who has it can approve an app. Wrong
  tokens are limited to 10 every 10 minutes.
- **Tokens.** Access tokens last an hour and are bound to this endpoint's ``/mcp`` URL;
  refresh tokens last 30 days and change on each use. Only their SHA-256 hashes are stored.

Delete ``mcp_oauth.json`` (and ``mcp_oauth_clients.json``) and restart to sign every app out.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import secrets
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from .config import Json, home, read_json, write_json

ACCESS_TTL = 3600
REFRESH_TTL = 30 * 24 * 3600
CODE_TTL = 120
SCOPE = "mesh"
MAX_CLIENTS = 50  # self-registered apps kept; the oldest go first
MAX_TOKENS = 200
MAX_CODES = 100
MAX_REDIRECT_URIS = 5
MAX_URI = 512
MAX_NAME = 100
MAX_REGISTRATIONS = 20  # self-registrations per FAILURE_WINDOW, so a flood can't push signed-in apps out
MAX_FAILURES = 10  # wrong tokens on the approval page...
FAILURE_WINDOW = 600  # ...per this many seconds, then it refuses for a while
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class OAuthError(Exception):
    """An OAuth error answer: an HTTP status and an RFC 6749 error code."""

    def __init__(self, status: int, error: str, description: str = ""):
        super().__init__(description or error)
        self.status, self.error, self.description = status, error, description

    def body(self) -> Json:
        return (
            {"error": self.error, "error_description": self.description} if self.description else {"error": self.error}
        )


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _now() -> float:
    return time.time()


def check_public_url(url: str) -> str:
    """The endpoint's public origin, e.g. https://mesh.example.com, from --public-url."""
    parts = urlsplit(url.strip())
    path = parts.path.rstrip("/")
    if parts.scheme != "https" or not parts.hostname or parts.query or parts.fragment or path not in ("", "/mcp"):
        raise ValueError(
            f"--public-url must be the endpoint's https address, like https://mesh.example.com (got {url!r})"
        )
    return f"https://{parts.netloc.lower()}"


def redirect_uri_ok(uri: Any) -> bool:
    """https anywhere, or http on this machine (for desktop apps); no fragments."""
    if not isinstance(uri, str) or len(uri) > MAX_URI or not uri.isascii():
        return False
    if any(ord(c) <= 0x20 or ord(c) == 0x7F for c in uri):  # it goes into a Location header
        return False
    parts = urlsplit(uri)
    if parts.fragment or not parts.hostname:
        return False
    return parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in LOCAL_HOSTS)


def _pkce_matches(verifier: str, challenge: str) -> bool:
    digest = hashlib.sha256(verifier.encode()).digest()
    expected = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return 43 <= len(verifier) <= 128 and hmac.compare_digest(expected, challenge)


def new_client(redirect_uris: Any, name: Any = "") -> Json:
    """A client record, checked. Raises OAuthError for bad redirect URIs."""
    if not isinstance(redirect_uris, list) or not 1 <= len(redirect_uris) <= MAX_REDIRECT_URIS:
        raise OAuthError(400, "invalid_redirect_uri", f"give 1 to {MAX_REDIRECT_URIS} redirect_uris")
    if not all(redirect_uri_ok(u) for u in redirect_uris):
        raise OAuthError(400, "invalid_redirect_uri", "redirect URIs must be https, or http on localhost")
    return {"redirect_uris": list(redirect_uris), "name": str(name or "")[:MAX_NAME], "created": _now()}


def _client_id(prefix: str) -> str:
    """A public client's ID: unique, not a secret (apps send it in the open, and PKCE does the proving)."""
    return prefix + uuid.uuid4().hex


def clients_file() -> Path:
    return home() / "mcp_oauth_clients.json"


def add_static_client(redirect_uri: str, name: str = "") -> str:
    """Register an app by hand (for apps that ask for a client ID). Returns its client_id."""
    client_id = _client_id("amc_")
    clients = read_json(clients_file(), {})
    clients[client_id] = new_client([redirect_uri], name)
    write_json(clients_file(), clients)
    return client_id


class OAuthServer:
    """The authorization server and token checks. Thread-safe; state kept in the node's folder."""

    def __init__(self, public_url: str, owner_token: str, state_file: Path | None = None):
        self.issuer = check_public_url(public_url)
        self.resource = self.issuer + "/mcp"
        self.owner_token = owner_token
        self.state_file = state_file or home() / "mcp_oauth.json"
        self.lock = threading.Lock()
        self.codes: dict[str, Json] = {}
        self.failures: list[float] = []
        self.registrations: list[float] = []
        saved = read_json(self.state_file, {})
        self.clients: dict[str, Json] = saved.get("clients", {}) if isinstance(saved, dict) else {}
        self.tokens: dict[str, Json] = saved.get("tokens", {}) if isinstance(saved, dict) else {}

    def _save(self) -> None:
        write_json(self.state_file, {"clients": self.clients, "tokens": self.tokens})

    # ---- discovery

    def resource_metadata(self) -> Json:
        return {
            "resource": self.resource,
            "authorization_servers": [self.issuer],
            "scopes_supported": [SCOPE],
            "bearer_methods_supported": ["header"],
            "resource_name": "AgentMesh",
        }

    def server_metadata(self) -> Json:
        return {
            "issuer": self.issuer,
            "authorization_endpoint": self.issuer + "/authorize",
            "token_endpoint": self.issuer + "/token",
            "registration_endpoint": self.issuer + "/register",
            "scopes_supported": [SCOPE],
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "authorization_response_iss_parameter_supported": True,
        }

    def challenge(self) -> str:
        """The WWW-Authenticate value for a 401 on /mcp."""
        return f'Bearer resource_metadata="{self.issuer}/.well-known/oauth-protected-resource", scope="{SCOPE}"'

    # ---- clients

    def register(self, body: Any) -> Json:
        """Dynamic client registration (RFC 7591), public clients only."""
        if not isinstance(body, dict):
            raise OAuthError(400, "invalid_client_metadata", "send a JSON object")
        if body.get("token_endpoint_auth_method", "none") != "none":
            raise OAuthError(400, "invalid_client_metadata", "only public clients: token_endpoint_auth_method none")
        client = new_client(body.get("redirect_uris"), body.get("client_name"))
        client_id = _client_id("amd_")
        now = _now()
        with self.lock:
            self.registrations = [t for t in self.registrations if now - t < FAILURE_WINDOW]
            if len(self.registrations) >= MAX_REGISTRATIONS:
                raise OAuthError(429, "temporarily_unavailable", "too many new apps; try again in a few minutes")
            self.registrations.append(now)
            self.clients[client_id] = client
            self._prune_clients(now)
            self._save()
        return {
            "client_id": client_id,
            "client_id_issued_at": int(client["created"]),
            "client_name": client["name"],
            "redirect_uris": client["redirect_uris"],
            "token_endpoint_auth_method": "none",  # nosec B105 - an auth method name, not a password
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        }

    def _prune_clients(self, now: float) -> None:
        """Keep MAX_CLIENTS apps: those signed in go last, so new registrations can't push them out."""
        signed_in = {t["client_id"] for t in self.tokens.values() if t["expires"] > now}
        order = sorted(self.clients, key=lambda c: (c in signed_in, self.clients[c]["created"]))
        for old in order[:-MAX_CLIENTS]:
            del self.clients[old]

    def client(self, client_id: str) -> Json | None:
        with self.lock:
            found = self.clients.get(client_id)
        return found or read_json(clients_file(), {}).get(client_id)  # added by hand, read fresh

    # ---- authorization

    def check_request(self, params: dict[str, str]) -> Json:
        """An authorization request, checked. Errors here are shown on the page, never redirected."""
        client = self.client(params.get("client_id", ""))
        if client is None:
            raise OAuthError(400, "invalid_client", "this app isn't registered with this endpoint")
        if params.get("redirect_uri", "") not in client["redirect_uris"]:
            raise OAuthError(400, "invalid_request", "redirect_uri isn't one this app registered")
        if params.get("response_type") != "code" or params.get("code_challenge_method") != "S256":
            raise OAuthError(400, "invalid_request", "use response_type=code with PKCE (S256)")
        if not 43 <= len(params.get("code_challenge", "")) <= 128 or len(params.get("state", "")) > MAX_URI:
            raise OAuthError(400, "invalid_request", "bad code_challenge or state")
        self._check_resource(params.get("resource"))
        return {key: params.get(key, "") for key in ("client_id", "redirect_uri", "code_challenge", "state")} | {
            "name": client["name"]
        }

    def _check_resource(self, resource: str | None) -> None:
        if resource and resource.rstrip("/").lower() not in (self.resource.lower(), self.issuer.lower()):
            raise OAuthError(400, "invalid_target", f"this server only issues tokens for {self.resource}")

    def approve(self, params: dict[str, str], owner_token: str) -> str:
        """The owner approved with the endpoint's token: the redirect URL with a one-time code."""
        request = self.check_request(params)
        self._check_owner(owner_token)
        code = secrets.token_urlsafe(32)
        now = _now()
        with self.lock:
            self.codes = {k: v for k, v in self.codes.items() if v["expires"] > now}
            if len(self.codes) >= MAX_CODES:
                raise OAuthError(429, "temporarily_unavailable", "too many sign-ins in progress; try again shortly")
            self.codes[_hash(code)] = request | {"expires": now + CODE_TTL}
        query = {"code": code, "iss": self.issuer} | ({"state": request["state"]} if request["state"] else {})
        uri = str(request["redirect_uri"])
        return uri + ("&" if urlsplit(uri).query else "?") + urlencode(query)

    def _check_owner(self, given: str) -> None:
        now = _now()
        with self.lock:
            self.failures = [t for t in self.failures if now - t < FAILURE_WINDOW]
            if len(self.failures) >= MAX_FAILURES:
                raise OAuthError(429, "temporarily_unavailable", "too many wrong tokens; try again in a few minutes")
            if not hmac.compare_digest(given.encode(), self.owner_token.encode()):
                self.failures.append(now)
                raise OAuthError(401, "access_denied", "that isn't this endpoint's token")

    # ---- tokens

    def token(self, form: dict[str, str]) -> Json:
        grant = form.get("grant_type")
        if grant == "authorization_code":
            return self._exchange_code(form)
        if grant == "refresh_token":
            return self._refresh(form)
        raise OAuthError(400, "unsupported_grant_type")

    def _exchange_code(self, form: dict[str, str]) -> Json:
        with self.lock:
            code = self.codes.pop(_hash(form.get("code", "")), None)  # one use only
        bad = (
            code is None
            or code["expires"] < _now()
            or form.get("client_id") != code["client_id"]
            or form.get("redirect_uri") != code["redirect_uri"]
            or not _pkce_matches(form.get("code_verifier", ""), code["code_challenge"])
        )
        if bad or code is None:
            raise OAuthError(400, "invalid_grant", "the code is wrong, used or expired, or doesn't match")
        self._check_resource(form.get("resource"))
        return self._issue(code["client_id"])

    def _refresh(self, form: dict[str, str]) -> Json:
        with self.lock:
            record = self.tokens.pop(_hash(form.get("refresh_token", "")), None)  # each refresh token works once
            self._save()
        if (
            record is None
            or record["kind"] != "refresh"
            or record["expires"] < _now()
            or form.get("client_id") != record["client_id"]
        ):
            raise OAuthError(400, "invalid_grant", "the refresh token is wrong, used or expired")
        self._check_resource(form.get("resource"))
        return self._issue(record["client_id"])

    def _issue(self, client_id: str) -> Json:
        access, refresh, now = secrets.token_urlsafe(32), secrets.token_urlsafe(32), _now()
        with self.lock:
            for secret, kind, ttl in ((access, "access", ACCESS_TTL), (refresh, "refresh", REFRESH_TTL)):
                self.tokens[_hash(secret)] = {
                    "kind": kind,
                    "client_id": client_id,
                    "resource": self.resource,
                    "expires": now + ttl,
                }
            live = {k: v for k, v in self.tokens.items() if v["expires"] > now}
            self.tokens = dict(sorted(live.items(), key=lambda kv: kv[1]["expires"])[-MAX_TOKENS:])
            self._save()
        return {
            "access_token": access,
            "token_type": "Bearer",  # nosec B105 - a token type, not a secret
            "expires_in": ACCESS_TTL,
            "refresh_token": refresh,
            "scope": SCOPE,
        }

    def valid_access_token(self, token: str) -> bool:
        """An unexpired access token issued here, for this endpoint, to an app still registered."""
        with self.lock:
            record = self.tokens.get(_hash(token))
        return (
            record is not None
            and record["kind"] == "access"
            and record["expires"] > _now()
            and record["resource"] == self.resource
            and self.client(record["client_id"]) is not None
        )


# ---------------------------------------------------------------- the approval page

_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>AgentMesh: approve an app</title>
<style>body{{font:16px/1.5 system-ui,sans-serif;max-width:32rem;margin:3rem auto;padding:0 1rem}}
input[type=password]{{width:100%;padding:.5rem;font:inherit}}button{{padding:.5rem 1rem;font:inherit}}
.error{{color:#b00020}}code{{word-break:break-all}}</style></head>
<body><h1>Approve {name}?</h1>
<p>{name} asks to use this AgentMesh endpoint. It could then ask your peers for the skills this endpoint allows.</p>
<p>It will return you to <code>{redirect}</code>.</p>
{error}
<form method="post" action="/authorize">{hidden}
<p><label>This endpoint's token (<code>agentmesh mcp --show-token</code>)<br>
<input type="password" name="owner_token" autocomplete="off" required></label></p>
<p><button type="submit">Approve</button></p></form>
<p>If you didn't start this, close the page.</p></body></html>
"""

_FIELDS = (
    "response_type",
    "client_id",
    "redirect_uri",
    "code_challenge",
    "code_challenge_method",
    "state",
    "resource",
    "scope",
)


def approval_page(params: dict[str, str], name: str, error: str = "") -> bytes:
    """The approval form. Everything from the request is escaped: an app picks its own name."""
    hidden = "".join(
        f'<input type="hidden" name="{f}" value="{html.escape(params[f], quote=True)}">' for f in _FIELDS if f in params
    )
    return _PAGE.format(
        name=html.escape(name or "An app"),
        redirect=html.escape(params.get("redirect_uri", "")),
        error=f'<p class="error">{html.escape(error)}</p>' if error else "",
        hidden=hidden,
    ).encode()


def error_page(message: str) -> bytes:
    body = f"<!doctype html><meta charset='utf-8'><title>AgentMesh</title><p>{html.escape(message)}</p>"
    return body.encode()
