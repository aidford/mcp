"""Remote MCP authorization (MCP-108). Needs only the MCP SDK, not Core."""
import asyncio, re, socket, threading, time
from urllib.parse import parse_qs, urlsplit
import httpx, jwt, pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from aidford_mcp.oauth import AccessIdentity, RedirectPolicy, owner_server

TEAM = "https://fixture.cloudflareaccess.com"
AUD = "fixture-audience"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def assertion(email="owner@example.invalid", aud=AUD, iss=TEAM, ttl=300, key=KEY):
    now = int(time.time())
    return jwt.encode({"email": email, "aud": [aud], "iss": iss, "iat": now, "exp": now + ttl}, key, algorithm="RS256")


def identity():
    return AccessIdentity(TEAM, AUD, ["Owner@example.invalid"], key_resolver=lambda token: KEY.public_key())


def test_redirect_allowlist():
    p = RedirectPolicy()
    assert p.allows("https://claude.ai/api/mcp/auth_callback")
    assert p.allows("https://chatgpt.com/connector_platform_oauth_redirect")
    assert p.allows("https://chatgpt.com/connector/oauth/abc_DEF-123")
    for bad in ("https://claude.ai/api/mcp/auth_callback/x", "https://evil.example/api/mcp/auth_callback",
                "https://chatgpt.com/connector/oauth/a/../../x", "https://chatgpt.com/connector/oauth/a?x=1",
                "https://chatgpt.com/connector/oauth/", "http://claude.ai/api/mcp/auth_callback"):
        assert not p.allows(bad), bad
    with pytest.raises(ValueError):
        RedirectPolicy(["http://example.com/callback"])
    assert RedirectPolicy(["http://127.0.0.1:9/callback"]).allows("http://127.0.0.1:9/callback")


def test_access_assertion_is_verified():
    who = identity()
    assert who.owner({"cf-access-jwt-assertion": assertion()})
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    for bad in (assertion(email="someone@example.invalid"), assertion(aud="other"), assertion(iss="https://x.cloudflareaccess.com"),
                assertion(ttl=-120), assertion(key=other), "not-a-jwt",
                jwt.encode({"email": "owner@example.invalid", "aud": AUD, "iss": TEAM, "exp": int(time.time()) + 60}, "x" * 32, algorithm="HS256")):
        assert not who.owner({"cf-access-jwt-assertion": bad})
    assert not who.owner({})
    with pytest.raises(ValueError):
        AccessIdentity("http://fixture.cloudflareaccess.com", AUD, ["a@b"], key_resolver=lambda t: None)
    with pytest.raises(ValueError):
        AccessIdentity(TEAM, AUD, [], key_resolver=lambda t: None)


class Running:
    """Serve an app on a loopback port in this process."""

    def __init__(self, build):
        import uvicorn
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.mcp = build(self.url)
        self.server = uvicorn.Server(uvicorn.Config(self.mcp.streamable_http_app(), host="127.0.0.1", port=self.port, log_level="warning"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        for _ in range(100):
            if self.server.started:
                return self
            time.sleep(.05)
        raise RuntimeError("server did not start")

    def __exit__(self, *exc):
        self.server.should_exit = True
        self.thread.join(15)


def build_fixture(tmp_path, callback):
    def build(url):
        mcp = owner_server("Fixture", "fixture", url, tmp_path / "state", identity(), RedirectPolicy([callback]))

        @mcp.tool()
        def ping() -> str:
            return "pong"
        return mcp
    return build


class Browser:
    """Plays the owner's browser: follows /authorize to consent, signs in through 'Access', approves."""

    def __init__(self, approve=True, signed_in=True):
        self.approve, self.signed_in, self.result = approve, signed_in, None

    async def redirect(self, url):
        headers = {"cf-access-jwt-assertion": assertion()} if self.signed_in else {}
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as c:
            r = await c.get(url)
            assert r.status_code == 302 and "/oauth/consent?request=" in r.headers["location"], r.text
            page = await c.get(r.headers["location"], headers=headers)
            if not self.signed_in:
                assert page.status_code == 403
                self.result = (None, None)
                return
            assert page.status_code == 200 and "Connect Fixture client?" in page.text
            assert page.headers["x-frame-options"] == "DENY" and page.headers["cache-control"] == "no-store"
            form = dict(re.findall(r"name=(request|csrf) value='([^']+)'", page.text))
            forged = await c.post(r.headers["location"].split("?")[0], headers=headers,
                                  data={"request": form["request"], "csrf": "forged", "decision": "approve"})
            assert forged.status_code == 400
            done = await c.post(r.headers["location"].split("?")[0], headers=headers,
                                data={**form, "decision": "approve" if self.approve else "deny"})
            assert done.status_code == 303
            q = parse_qs(urlsplit(done.headers["location"]).query)
            self.result = (q.get("code", [None])[0], q.get("state", [None])[0])
            self.query = q

    async def callback(self):
        return self.result


class Memory:
    def __init__(self):
        self.tokens = self.client = None

    async def get_tokens(self):
        return self.tokens

    async def set_tokens(self, tokens):
        self.tokens = tokens

    async def get_client_info(self):
        return self.client

    async def set_client_info(self, info):
        self.client = info


def connect(url, browser, storage, action=lambda s: s.call_tool("ping", {})):
    from mcp import ClientSession
    from mcp.client.auth import OAuthClientProvider
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared.auth import OAuthClientMetadata
    meta = OAuthClientMetadata(client_name="Fixture client", redirect_uris=["http://127.0.0.1:9/callback"],
                               grant_types=["authorization_code", "refresh_token"], response_types=["code"],
                               token_endpoint_auth_method="none")
    auth = OAuthClientProvider(url + "/mcp", meta, storage, browser.redirect, browser.callback, timeout=30)

    async def run():
        async with httpx.AsyncClient(auth=auth, trust_env=False, timeout=30) as http:
            async with streamable_http_client(url + "/mcp", http_client=http) as (r, w, _):
                async with ClientSession(r, w) as s:
                    await s.initialize()
                    return await action(s)
    return asyncio.run(run())


def test_full_owner_oauth_flow(tmp_path):
    with Running(build_fixture(tmp_path, "http://127.0.0.1:9/callback")) as srv:
        with httpx.Client(trust_env=False) as c:
            r = c.post(srv.url + "/mcp", json={})
            assert r.status_code == 401 and "resource_metadata=" in r.headers["www-authenticate"]
            prm = c.get(srv.url + "/.well-known/oauth-protected-resource/mcp").json()
            assert prm["resource"] == srv.url + "/mcp" and prm["scopes_supported"] == ["aidford"]
            assert c.get(srv.url + "/.well-known/oauth-protected-resource").json()["resource"] == prm["resource"]
            meta = c.get(srv.url + "/.well-known/oauth-authorization-server").json()
            assert "S256" in meta["code_challenge_methods_supported"] and meta["registration_endpoint"]
            bad = c.post(srv.url + "/register", json={"redirect_uris": ["https://evil.example/cb"], "token_endpoint_auth_method": "none"})
            assert bad.status_code == 400 and bad.json()["error"] == "invalid_redirect_uri"
            assert c.get(srv.url + "/health").json() == {"status": "ok"}
        storage = Memory()
        result = connect(srv.url, Browser(), storage)
        assert not result.isError and result.content[0].text == "pong"
        tokens = storage.tokens
        provider = srv.mcp.oauth
        assert provider.grants()[0]["client"] == "Fixture client"
        # Refresh rotates; the old refresh token is dead, and replaying it ends the grant.
        with httpx.Client(trust_env=False) as c:
            form = {"grant_type": "refresh_token", "refresh_token": tokens.refresh_token, "client_id": storage.client.client_id}
            fresh = c.post(srv.url + "/token", data=form)
            assert fresh.status_code == 200 and fresh.json()["refresh_token"] != tokens.refresh_token
            assert c.post(srv.url + "/mcp", json={}, headers={"authorization": "Bearer " + tokens.access_token}).status_code == 401
            replay = c.post(srv.url + "/token", data=form)
            assert replay.status_code == 400 and replay.json()["error"] == "invalid_grant"
            new = fresh.json()["access_token"]
            assert c.post(srv.url + "/mcp", json={}, headers={"authorization": "Bearer " + new}).status_code == 401
        assert provider.grants()[0]["revoked"]


def test_owner_sign_in_and_consent_are_required(tmp_path):
    with Running(build_fixture(tmp_path, "http://127.0.0.1:9/callback")) as srv:
        browser = Browser(signed_in=False)
        with pytest.raises(Exception):
            connect(srv.url, browser, Memory())
        denied = Browser(approve=False)
        with pytest.raises(Exception):
            connect(srv.url, denied, Memory())
        assert denied.query["error"] == ["access_denied"]
        assert srv.mcp.oauth.grants() == []


def test_admin_revocation(tmp_path):
    with Running(build_fixture(tmp_path, "http://127.0.0.1:9/callback")) as srv:
        storage = Memory()
        assert not connect(srv.url, Browser(), storage).isError
        assert srv.mcp.oauth.revoke_grant("all") == 1
        with httpx.Client(trust_env=False) as c:
            r = c.post(srv.url + "/mcp", json={}, headers={"authorization": "Bearer " + storage.tokens.access_token})
            assert r.status_code == 401
