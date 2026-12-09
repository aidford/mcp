"""Remote MCP authorization (MCP-108). Needs only the MCP SDK, not Core."""
import asyncio, base64, hashlib, re, secrets, socket, sqlite3, threading, time
from urllib.parse import parse_qs, urlsplit
import httpx, jwt, pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from aidford_mcp import oauth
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


def build_fixture(tmp_path, callback, *more):
    def build(url):
        mcp = owner_server("Fixture", "fixture", url, tmp_path / "state", identity(), RedirectPolicy([callback, *more]))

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


def connect(url, browser, storage, action=lambda s: s.call_tool("ping", {}), *, callback="http://127.0.0.1:9/callback"):
    from mcp import ClientSession
    from mcp.client.auth import OAuthClientProvider
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared.auth import OAuthClientMetadata
    meta = OAuthClientMetadata(client_name="Fixture client", redirect_uris=[callback],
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
            # An immediate retry (the client lost the answer) is allowed within the grace...
            retry = c.post(srv.url + "/token", data=form)
            assert retry.status_code == 200 and not provider.grants()[0]["revoked"]
            new = retry.json()["access_token"]
            assert c.post(srv.url + "/mcp", json={}, headers={"authorization": "Bearer " + new}).status_code != 401
            # ...a replay after it ends the connection.
            provider.clock = lambda: time.time() + oauth.REFRESH_GRACE + 1
            replay = c.post(srv.url + "/token", data=form)
            assert replay.status_code == 400 and replay.json()["error"] == "invalid_grant"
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


# --- HTTP-level checks of the authorization server -----------------------------------------

CB = "http://127.0.0.1:9/callback"


def owner_headers():
    return {"cf-access-jwt-assertion": assertion()}


def pkce():
    verifier = secrets.token_urlsafe(48)
    return verifier, base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")


def register(c, url, **extra):
    return c.post(url + "/register", json={"redirect_uris": [CB], "token_endpoint_auth_method": "none", **extra})


def authorize(c, url, client_id, challenge, **extra):
    return c.get(url + "/authorize", params={"client_id": client_id, "redirect_uri": CB, "response_type": "code",
                                             "code_challenge": challenge, "code_challenge_method": "S256",
                                             "state": "st", **extra})


def decide(c, location, decision="approve"):
    page = c.get(location, headers=owner_headers())
    assert page.status_code == 200, page.text
    form = dict(re.findall(r"name=(request|csrf) value='([^']+)'", page.text))
    done = c.post(location.split("?")[0], headers=owner_headers(), data={**form, "decision": decision})
    assert done.status_code == 303
    return parse_qs(urlsplit(done.headers["location"]).query)


def new_code(c, url, client_id=None):
    client_id = client_id or register(c, url).json()["client_id"]
    verifier, challenge = pkce()
    r = authorize(c, url, client_id, challenge)
    assert r.status_code == 302, r.text
    return client_id, verifier, decide(c, r.headers["location"])["code"][0]


def exchange(c, url, client_id, code, verifier):
    return c.post(url + "/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": CB,
                                        "client_id": client_id, "code_verifier": verifier})


def refresh(c, url, client_id, token):
    return c.post(url + "/token", data={"grant_type": "refresh_token", "refresh_token": token, "client_id": client_id})


def rows(srv, sql):
    with sqlite3.connect(srv.mcp.oauth.db) as con:
        return con.execute(sql).fetchall()


def bearer(c, url, token):
    return c.post(url + "/mcp", json={}, headers={"authorization": "Bearer " + token}).status_code


def test_registration_is_bounded(tmp_path, monkeypatch):
    with Running(build_fixture(tmp_path, CB, "http://127.0.0.1:9/cb/*")) as srv, httpx.Client(trust_env=False) as c:
        assert register(c, srv.url, client_name="x" * 200_000).status_code == 413
        r = register(c, srv.url, client_name="N‮" + "x" * 10_000, contacts=["someone@example.invalid"],
                     jwks={"keys": []}, client_uri="https://example.invalid/", redirect_uris=[CB] * 20)
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["client_name"] == "N" + "x" * 99 and body["redirect_uris"] == [CB]
        assert not {"contacts", "jwks", "client_uri"} & {k for k, v in body.items() if v}
        assert max(len(d) for (d,) in rows(srv, "SELECT data FROM clients")) < 1000
        five = [f"http://127.0.0.1:9/cb/{i}" for i in range(5)]
        assert register(c, srv.url, redirect_uris=five).status_code == 201
        six = register(c, srv.url, redirect_uris=five + ["http://127.0.0.1:9/cb/5"])
        assert six.status_code == 400 and six.json()["error"] == "invalid_redirect_uri"
        # At the cap, unapproved registrations give way: squatting cannot lock the owner out.
        monkeypatch.setattr(oauth, "MAX_CLIENTS", 3)
        approved, verifier, code = new_code(c, srv.url)
        assert exchange(c, srv.url, approved, code, verifier).status_code == 200
        for _ in range(6):
            assert register(c, srv.url).status_code == 201
        ids = {i for (i,) in rows(srv, "SELECT id FROM clients")}
        assert len(ids) == 3 and approved in ids
        # Only when every slot is an approved connection is a registration refused, cleanly.
        for _ in range(2):
            client_id, verifier, code = new_code(c, srv.url)
            assert exchange(c, srv.url, client_id, code, verifier).status_code == 200
        full = register(c, srv.url)
        assert full.status_code == 400 and full.json()["error"] == "invalid_client_metadata"


def test_pending_requests_are_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(oauth, "MAX_PENDING_PER_CLIENT", 3)
    monkeypatch.setattr(oauth, "MAX_PENDING", 5)
    with Running(build_fixture(tmp_path, CB)) as srv, httpx.Client(trust_env=False) as c:
        a, b = (register(c, srv.url).json()["client_id"] for _ in range(2))
        _, challenge = pkce()
        first = [authorize(c, srv.url, a, challenge).headers["location"] for _ in range(5)]
        assert len(rows(srv, "SELECT id FROM requests")) == 3
        assert c.get(first[0], headers=owner_headers()).status_code == 400
        assert c.get(first[-1], headers=owner_headers()).status_code == 200
        for _ in range(3):
            authorize(c, srv.url, b, challenge)
        assert len(rows(srv, "SELECT id FROM requests")) == 5
        # Oversized or malformed input is refused before anything is stored.
        for bad in ({"state": "s" * 513}, {"code_challenge": "x" * 42}, {"code_challenge": "x" * 129},
                    {"code_challenge": "!" * 43}, {"resource": "https://other.example.invalid/mcp"}):
            r = authorize(c, srv.url, a, challenge, **bad)
            assert r.status_code == 302 and r.headers["location"].startswith(CB), bad
            assert parse_qs(urlsplit(r.headers["location"]).query)["error"] == ["invalid_request"], bad
        form = {"client_id": a, "redirect_uri": CB, "response_type": "code", "code_challenge": challenge}
        long = c.post(srv.url + "/authorize", data={**form, "state": "S" * 600})
        assert long.status_code == 302 and "error=invalid_request" in long.headers["location"]
        assert c.post(srv.url + "/authorize", data={**form, "state": "S" * 300_000}).status_code == 413
        assert len(rows(srv, "SELECT id FROM requests")) == 5
        assert max(len(p) for (p,) in rows(srv, "SELECT params FROM requests")) < 1000
        # A redirect URI the client did not register is refused at /authorize, without a redirect.
        wrong = authorize(c, srv.url, a, challenge, redirect_uri="http://127.0.0.1:9/other")
        assert wrong.status_code == 400 and wrong.json()["error"] == "invalid_request"


def test_code_is_single_use_short_lived_and_pkce_bound(tmp_path):
    with Running(build_fixture(tmp_path, CB)) as srv, httpx.Client(trust_env=False) as c:
        client_id, verifier, code = new_code(c, srv.url)
        bad = exchange(c, srv.url, client_id, code, pkce()[0])
        assert bad.status_code == 400 and bad.json()["error"] == "invalid_grant"
        assert exchange(c, srv.url, client_id, code, verifier).status_code == 200
        replay = exchange(c, srv.url, client_id, code, verifier)
        assert replay.status_code == 400 and replay.json()["error"] == "invalid_grant"
        client_id, verifier, code = new_code(c, srv.url, client_id)
        srv.mcp.oauth.clock = lambda: time.time() + oauth.CODE_TTL + 1
        late = exchange(c, srv.url, client_id, code, verifier)
        assert late.status_code == 400 and late.json()["error"] == "invalid_grant"


def test_racing_exchanges_fail_cleanly(tmp_path):
    with Running(build_fixture(tmp_path, CB)) as srv, httpx.Client(trust_env=False) as c:
        client_id, verifier, code = new_code(c, srv.url)
        provider = srv.mcp.oauth

        async def race():
            client = await provider.get_client(client_id)
            loaded = [await provider.load_authorization_code(client, code) for _ in range(2)]
            first = await provider.exchange_authorization_code(client, loaded[0])
            with pytest.raises(oauth.TokenError) as lost:
                await provider.exchange_authorization_code(client, loaded[1])
            assert lost.value.error == "invalid_grant"
            stored = await provider.load_refresh_token(client, first.refresh_token)
            for _ in range(1 + oauth.REFRESH_RETRIES):
                await provider.exchange_refresh_token(client, stored, [])
            with pytest.raises(oauth.TokenError):
                await provider.exchange_refresh_token(client, stored, [])
        asyncio.run(race())
        # The same over HTTP, truly concurrent: one exchange wins, the other gets a clean 400.
        client_id, verifier, code = new_code(c, srv.url, client_id)
        barrier, statuses = threading.Barrier(4), []

        def post():
            with httpx.Client(trust_env=False) as own:
                barrier.wait()
                statuses.append(exchange(own, srv.url, client_id, code, verifier).status_code)
        threads = [threading.Thread(target=post) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        assert sorted(statuses) == [200, 400, 400, 400]


def test_connection_lifetime_and_revocation(tmp_path):
    with Running(build_fixture(tmp_path, CB)) as srv, httpx.Client(trust_env=False) as c:
        provider = srv.mcp.oauth
        client_id, verifier, code = new_code(c, srv.url)
        tokens = exchange(c, srv.url, client_id, code, verifier).json()
        assert bearer(c, srv.url, tokens["access_token"]) != 401
        provider.clock = lambda: time.time() + oauth.GRANT_TTL + 1
        assert refresh(c, srv.url, client_id, tokens["refresh_token"]).json()["error"] == "invalid_grant"
        provider.clock = time.time
        client_id, verifier, code = new_code(c, srv.url, client_id)
        tokens = exchange(c, srv.url, client_id, code, verifier).json()
        r = c.post(srv.url + "/revoke", data={"token": tokens["access_token"], "client_id": client_id,
                                                  "client_secret": ""})
        assert r.status_code == 200
        assert bearer(c, srv.url, tokens["access_token"]) == 401
        assert refresh(c, srv.url, client_id, tokens["refresh_token"]).status_code == 400


def test_consent_page_checks(tmp_path):
    with Running(build_fixture(tmp_path, CB)) as srv, httpx.Client(trust_env=False) as c:
        client_id = register(c, srv.url, client_name="Fixture client").json()["client_id"]
        _, challenge = pkce()
        location = authorize(c, srv.url, client_id, challenge).headers["location"]
        page = c.get(location, headers=owner_headers())
        assert client_id[:8] in page.text and "Registered:" in page.text and "seconds ago" in page.text
        form = dict(re.findall(r"name=(request|csrf) value='([^']+)'", page.text))
        # Without the Access assertion a consent POST is refused and the request stays untouched.
        bare = c.post(location.split("?")[0], data={**form, "decision": "approve"})
        assert bare.status_code == 403 and "code=" not in bare.headers.get("location", "")
        assert c.get(location, headers=owner_headers()).status_code == 200
        # An expired request can be neither shown nor approved.
        srv.mcp.oauth.clock = lambda: time.time() + oauth.REQUEST_TTL + 1
        assert c.get(location, headers=owner_headers()).status_code == 400
        late = c.post(location.split("?")[0], headers=owner_headers(), data={**form, "decision": "approve"})
        assert late.status_code == 400


def test_freebuff_loopback_redirect_policy():
    rule = "http://127.0.0.1:*/mcp/oauth/callback"
    policy = RedirectPolicy([rule, *oauth.DEFAULT_REDIRECTS])
    for port in (1024, 18533, 49152, 65535):
        url = f"http://127.0.0.1:{port}/mcp/oauth/callback"
        assert policy.allows(url)
        assert not RedirectPolicy().allows(url)
    assert policy.allows("https://claude.ai/api/mcp/auth_callback")
    for url in (
        "http://127.0.0.1:0/mcp/oauth/callback",
        "http://127.0.0.1:80/mcp/oauth/callback",
        "http://127.0.0.1:65536/mcp/oauth/callback",
        "http://127.0.0.1:01234/mcp/oauth/callback",
        "http://localhost:54321/mcp/oauth/callback",
        "http://127.0.0.2:54321/mcp/oauth/callback",
        "http://127.0.0.1:54321/mcp/oauth/callback/other",
        "http://127.0.0.1:54321/mcp/oauth/callback?x=1",
        "http://127.0.0.1:54321/mcp/oauth/callback#x",
        "http://127.0.0.1:54321@evil.invalid/mcp/oauth/callback",
        "https://127.0.0.1:54321/mcp/oauth/callback",
        "http://127.0.0.1:54321/other",
    ):
        assert not policy.allows(url), url
    assert not policy.allows(rule)


def test_freebuff_loopback_full_oauth(tmp_path):
    rule = "http://127.0.0.1:*/mcp/oauth/callback"
    callback = "http://127.0.0.1:54321/mcp/oauth/callback"
    with Running(build_fixture(tmp_path, rule)) as srv:
        store = Memory()
        result = connect(srv.url, Browser(), store, callback=callback)
        assert not result.isError and result.content[0].text == "pong"
        assert list(map(str, store.client.redirect_uris)) == [callback]
        assert srv.mcp.oauth.revoke_grant("all") == 1
        with httpx.Client(trust_env=False) as c:
            assert c.post(srv.url + "/mcp", json={}, headers={
                "authorization": "Bearer " + store.tokens.access_token}).status_code == 401
