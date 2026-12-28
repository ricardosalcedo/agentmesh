"""`agentmesh mcp --http --oauth`: apps that only sign in with OAuth (ChatGPT, Grok) get a token."""

import base64
import hashlib
import http.client
import json
import threading
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from helpers import is_private

from agentmesh import mcp, mcp_http, mcp_oauth

TOKEN = "k" * 40
WRONG = "n" * 40
PUBLIC = "https://mesh.example.com"
REDIRECT = "https://app.example.net/callback"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()


@pytest.fixture
def oauth_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTMESH_HOME", str(tmp_path))
    monkeypatch.setattr(mcp, "POLICY", mcp.Policy())
    auth = mcp_oauth.OAuthServer(PUBLIC, TOKEN)
    server = mcp_http.make_server("127.0.0.1", 0, TOKEN, mcp_http.parse_skills(None), oauth=auth)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1], auth
    server.shutdown()
    server.server_close()


def request(port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request(method, path, body=body, headers=headers or {})
    resp = conn.getresponse()
    return resp.status, resp.read(), resp


def post_json(port, path, body, token=None):
    headers = {"Content-Type": "application/json"} | ({"Authorization": f"Bearer {token}"} if token else {})
    status, raw, resp = request(port, "POST", path, json.dumps(body).encode(), headers)
    return status, (json.loads(raw) if raw else None), resp


def post_form(port, path, form):
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    return request(port, "POST", path, urlencode(form).encode(), headers)


def register(port, redirect_uris=(REDIRECT,), name="Test app"):
    body = {"redirect_uris": list(redirect_uris), "client_name": name, "token_endpoint_auth_method": "none"}
    return post_json(port, "/register", body)


def auth_params(client_id, **extra):
    return {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        "state": "xyz",
        "resource": PUBLIC + "/mcp",
    } | extra


def approve(port, client_id, owner_token=TOKEN, **extra):
    return post_form(port, "/authorize", auth_params(client_id, **extra) | {"owner_token": owner_token})


def sign_in(port):
    """Register, approve and swap the code: the token response."""
    client_id = register(port)[1]["client_id"]
    status, _, resp = approve(port, client_id)
    assert status == 302
    code = parse_qs(urlsplit(resp.getheader("Location")).query)["code"][0]
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "code_verifier": VERIFIER,
        "resource": PUBLIC + "/mcp",
    }
    status, raw, resp = post_form(port, "/token", form)
    assert status == 200 and resp.getheader("Cache-Control") == "no-store"
    return client_id, code, json.loads(raw)


def ping(port, token):
    return post_json(port, "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, token)


def test_discovery_documents(oauth_endpoint):
    port, _ = oauth_endpoint
    for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
        status, raw, _ = request(port, "GET", path)
        meta = json.loads(raw)
        assert status == 200 and meta["resource"] == PUBLIC + "/mcp" and meta["authorization_servers"] == [PUBLIC]
    meta = json.loads(request(port, "GET", "/.well-known/oauth-authorization-server")[1])
    assert meta["issuer"] == PUBLIC and meta["code_challenge_methods_supported"] == ["S256"]
    assert meta["token_endpoint"] == PUBLIC + "/token" and meta["registration_endpoint"] == PUBLIC + "/register"


def test_401_points_apps_to_the_metadata(oauth_endpoint):
    status, _, resp = ping(oauth_endpoint[0], None)
    challenge = resp.getheader("WWW-Authenticate")
    assert status == 401
    assert challenge == f'Bearer resource_metadata="{PUBLIC}/.well-known/oauth-protected-resource", scope="mesh"'


def test_full_sign_in_then_mcp(oauth_endpoint):
    port, _ = oauth_endpoint
    _, _, tokens = sign_in(port)
    assert tokens["token_type"] == "Bearer"  # noqa: S105 - a token type, not a secret
    assert tokens["expires_in"] == mcp_oauth.ACCESS_TTL
    status, body, _ = ping(port, tokens["access_token"])
    assert status == 200 and body["result"] == {}
    assert ping(port, tokens["refresh_token"])[0] == 401  # a refresh token isn't an access token


def test_the_static_token_still_works(oauth_endpoint):
    assert ping(oauth_endpoint[0], TOKEN)[0] == 200


def test_the_redirect_carries_the_issuer_and_state(oauth_endpoint):
    port, _ = oauth_endpoint
    client_id = register(port)[1]["client_id"]
    status, _, resp = approve(port, client_id)
    location = urlsplit(resp.getheader("Location"))
    query = parse_qs(location.query)
    assert status == 302 and f"{location.scheme}://{location.netloc}{location.path}" == REDIRECT
    assert query["iss"] == [PUBLIC] and query["state"] == ["xyz"]


def test_a_code_works_once(oauth_endpoint):
    port, _ = oauth_endpoint
    client_id, code, _ = sign_in(port)
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "code_verifier": VERIFIER,
    }
    status, raw, _ = post_form(port, "/token", form)
    assert status == 400 and json.loads(raw)["error"] == "invalid_grant"


@pytest.mark.parametrize(
    "change",
    [
        {"code_verifier": "w" * 64},  # PKCE
        {"redirect_uri": "https://app.example.net/other"},
        {"client_id": "amd_someone_else"},
        {"resource": "https://elsewhere.example.com/mcp"},
    ],
)
def test_the_code_swap_must_match(oauth_endpoint, change):
    port, _ = oauth_endpoint
    client_id = register(port)[1]["client_id"]
    code = parse_qs(urlsplit(approve(port, client_id)[2].getheader("Location")).query)["code"][0]
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "code_verifier": VERIFIER,
    } | change
    status, raw, _ = post_form(port, "/token", form)
    assert status == 400 and json.loads(raw)["error"] in ("invalid_grant", "invalid_target")


def test_refresh_tokens_rotate(oauth_endpoint):
    port, _ = oauth_endpoint
    client_id, _, tokens = sign_in(port)
    form = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client_id}
    status, raw, _ = post_form(port, "/token", form)
    fresh = json.loads(raw)
    assert status == 200 and fresh["refresh_token"] != tokens["refresh_token"]
    assert ping(port, fresh["access_token"])[0] == 200
    assert post_form(port, "/token", form)[0] == 400  # the old one is spent


def test_a_wrong_owner_token_shows_the_page_again(oauth_endpoint):
    port, _ = oauth_endpoint
    client_id = register(port)[1]["client_id"]
    status, raw, resp = approve(port, client_id, owner_token=WRONG)
    assert status == 401 and resp.getheader("Location") is None
    assert b"isn&#x27;t this endpoint&#x27;s token" in raw


def test_wrong_owner_tokens_are_limited(oauth_endpoint):
    port, _ = oauth_endpoint
    client_id = register(port)[1]["client_id"]
    for _ in range(mcp_oauth.MAX_FAILURES):
        assert approve(port, client_id, owner_token=WRONG)[0] == 401
    assert approve(port, client_id)[0] == 429  # even the right one, for a while


def test_bad_requests_are_shown_not_redirected(oauth_endpoint):
    port, _ = oauth_endpoint
    client_id = register(port)[1]["client_id"]
    for params in (
        auth_params(client_id, redirect_uri="https://evil.example.org/cb"),
        auth_params("amd_unknown"),
        auth_params(client_id, code_challenge_method="plain"),
        auth_params(client_id, resource="https://elsewhere.example.com/mcp"),
    ):
        status, _, resp = request(port, "GET", "/authorize?" + urlencode(params))
        assert status == 400 and resp.getheader("Location") is None


def test_the_approval_page_escapes_the_app_name_and_can_t_be_framed(oauth_endpoint):
    port, _ = oauth_endpoint
    client_id = register(port, name='<script>alert("x")</script>')[1]["client_id"]
    status, raw, resp = request(port, "GET", "/authorize?" + urlencode(auth_params(client_id)))
    assert status == 200 and b"<script>" not in raw and b"&lt;script&gt;" in raw
    assert resp.getheader("X-Frame-Options") == "DENY"
    assert "frame-ancestors 'none'" in resp.getheader("Content-Security-Policy")
    assert resp.getheader("Cache-Control") == "no-store"


@pytest.mark.parametrize(
    "uris",
    [
        [],
        ["http://app.example.net/cb"],  # plain http off this machine
        ["https://app.example.net/cb#frag"],
        ["https://app.example.net/cb\r\nSet-Cookie: x=1"],  # would end up in a Location header
        ["javascript:alert(1)"],
        ["https://a.example/1"] * (mcp_oauth.MAX_REDIRECT_URIS + 1),
    ],
)
def test_registration_checks_redirect_uris(oauth_endpoint, uris):
    status, body, _ = register(oauth_endpoint[0], uris)
    assert status == 400 and body["error"] == "invalid_redirect_uri"


def test_registration_is_for_public_clients_only(oauth_endpoint):
    body = {"redirect_uris": [REDIRECT], "token_endpoint_auth_method": "client_secret_basic"}
    assert post_json(oauth_endpoint[0], "/register", body)[0] == 400


def test_localhost_redirects_are_fine_for_desktop_apps(oauth_endpoint):
    assert register(oauth_endpoint[0], ["http://127.0.0.1:33418/callback"])[0] == 201


def test_registered_apps_are_bounded_and_signed_in_ones_stay(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTMESH_HOME", str(tmp_path))
    monkeypatch.setattr(mcp_oauth, "MAX_REGISTRATIONS", 1000)
    auth = mcp_oauth.OAuthServer(PUBLIC, TOKEN)
    first = auth.register({"redirect_uris": [REDIRECT]})["client_id"]
    access = auth._issue(first)["access_token"]
    ids = [auth.register({"redirect_uris": [REDIRECT]})["client_id"] for _ in range(mcp_oauth.MAX_CLIENTS + 5)]
    assert len(auth.clients) == mcp_oauth.MAX_CLIENTS and ids[-1] in auth.clients
    assert first in auth.clients and auth.valid_access_token(access)  # the oldest, but signed in


def test_registrations_are_limited(oauth_endpoint):
    port, _ = oauth_endpoint
    for _ in range(mcp_oauth.MAX_REGISTRATIONS):
        assert register(port)[0] == 201
    status, body, _ = register(port)
    assert status == 429 and body["error"] == "temporarily_unavailable"


def test_a_client_added_by_hand(oauth_endpoint):
    port, _ = oauth_endpoint
    client_id = mcp_http.add_oauth_client(REDIRECT, "Grok")
    assert client_id.startswith("amc_")
    status, raw, _ = request(port, "GET", "/authorize?" + urlencode(auth_params(client_id)))
    assert status == 200 and b"Approve Grok?" in raw
    with pytest.raises(mcp_http.SetupError):
        mcp_http.add_oauth_client("http://app.example.net/cb")


def test_removing_an_app_signs_it_out(oauth_endpoint):
    port, auth = oauth_endpoint
    client_id, _, tokens = sign_in(port)
    with auth.lock:
        del auth.clients[client_id]
    assert ping(port, tokens["access_token"])[0] == 401


def test_tokens_survive_a_restart_and_only_hashes_are_kept(oauth_endpoint, tmp_path):
    port, _ = oauth_endpoint
    _, _, tokens = sign_in(port)
    saved = (tmp_path / "mcp_oauth.json").read_text()
    assert tokens["access_token"] not in saved and tokens["refresh_token"] not in saved
    assert is_private(tmp_path / "mcp_oauth.json")
    assert mcp_oauth.OAuthServer(PUBLIC, TOKEN).valid_access_token(tokens["access_token"])
    assert not mcp_oauth.OAuthServer("https://other.example.com", TOKEN).valid_access_token(tokens["access_token"])


def test_oauth_is_off_unless_asked(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTMESH_HOME", str(tmp_path))
    monkeypatch.setattr(mcp, "POLICY", mcp.Policy())
    server = mcp_http.make_server("127.0.0.1", 0, TOKEN, mcp_http.parse_skills(None))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        assert request(port, "GET", "/.well-known/oauth-authorization-server")[0] == 405
        assert register(port)[0] == 404
        assert ping(port, None)[2].getheader("WWW-Authenticate") == "Bearer"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    "url",
    ["http://mesh.example.com", "https://mesh.example.com/other", "https://mesh.example.com?x=1", "mesh.example.com"],
)
def test_the_public_url_must_be_https(url, monkeypatch):
    monkeypatch.delenv("AGENTMESH_MCP_PUBLIC_URL", raising=False)
    with pytest.raises(mcp_http.SetupError):
        mcp_http.make_oauth(url, TOKEN)


def test_oauth_needs_a_public_url(monkeypatch):
    monkeypatch.delenv("AGENTMESH_MCP_PUBLIC_URL", raising=False)
    with pytest.raises(mcp_http.SetupError, match="--public-url"):
        mcp_http.make_oauth(None, TOKEN)


def test_the_public_url_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTMESH_HOME", str(tmp_path))
    monkeypatch.setenv("AGENTMESH_MCP_PUBLIC_URL", "https://Mesh.Example.com/mcp")
    assert mcp_http.make_oauth(None, TOKEN).resource == "https://mesh.example.com/mcp"


def test_oauth_bodies_are_small(oauth_endpoint):
    conn = http.client.HTTPConnection("127.0.0.1", oauth_endpoint[0], timeout=10)
    conn.putrequest("POST", "/token")
    conn.putheader("Content-Length", str(mcp_http.MAX_FORM + 1))
    conn.endheaders()
    assert conn.getresponse().status == 413
