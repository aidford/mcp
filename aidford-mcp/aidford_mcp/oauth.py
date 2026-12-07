"""Owner-only OAuth 2.1 authorization server for the remote MCP (MCP-108).

The MCP Python SDK serves the protocol endpoints: RFC 8414 and RFC 9728
metadata, RFC 7591 dynamic client registration, the authorization code grant
with PKCE S256, refresh and revocation. This module supplies what the SDK
leaves to the host:

- storage: SQLite in the service state directory; codes and tokens are stored
  only as SHA-256 digests, refresh tokens rotate and a replayed refresh token
  revokes its whole grant;
- the redirect allowlist: only the Claude and ChatGPT connector callbacks can
  register, so a code can never be sent anywhere else;
- the one decision: who approves a client. Only the owner can, proven by a
  Cloudflare Access assertion on the consent page, plus an explicit click.

No password is handled here and no identity provider is reimplemented.
"""
from __future__ import annotations
import hashlib
import hmac
import html
import json
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from mcp.server.auth.provider import (AccessToken, AuthorizationCode, AuthorizationParams, AuthorizeError,
                                      RefreshToken, RegistrationError, TokenError, construct_redirect_uri)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

SCOPE = "aidford"
CONSENT_PATH = "/oauth/consent"
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 86400
CODE_TTL = 300
REQUEST_TTL = 600
MAX_CLIENTS = 50
# Hosted Claude apps (web, desktop, mobile) and ChatGPT. ChatGPT uses the
# per-connector callback unless the server advertises RFC 9207 issuer
# identification, which this server does not.
DEFAULT_REDIRECTS = (
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
    "https://chatgpt.com/connector_platform_oauth_redirect",
    "https://chatgpt.com/connector/oauth/*",
)
_CALLBACK_ID = re.compile(r"[A-Za-z0-9_-]{1,200}\Z")
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class RedirectPolicy:
    """Exact redirect URIs, or a prefix ending in '*' followed by one opaque path segment."""

    def __init__(self, entries=None):
        entries = [e.strip() for e in (DEFAULT_REDIRECTS if entries is None else entries) if e.strip()]
        if not entries:
            raise ValueError("at least one OAuth redirect URI is required")
        for entry in entries:
            u = urlsplit(entry.rstrip("*"))
            secure = u.scheme == "https" or (u.scheme == "http" and u.hostname in _LOOPBACK)
            if not secure or not u.hostname or u.fragment or u.query or u.username or u.password or "*" in entry[:-1]:
                raise ValueError("OAuth redirect URIs must be https (http only on loopback), without query or fragment")
        self.exact = frozenset(e for e in entries if not e.endswith("*"))
        self.prefixes = tuple(e[:-1] for e in entries if e.endswith("*"))

    def allows(self, uri) -> bool:
        uri = str(uri)
        if uri in self.exact:
            return True
        return any(uri.startswith(p) and _CALLBACK_ID.match(uri[len(p):]) for p in self.prefixes)


class AccessIdentity:
    """Owner proof from Cloudflare Access on the consent path.

    Access signs a JWT for every request it lets through and sends it in the
    Cf-Access-Jwt-Assertion header. The signature (team certificate set),
    issuer, audience tag, expiry and the owner's e-mail are all checked here,
    so a missing or misconfigured Access application fails closed.
    """

    HEADER = "cf-access-jwt-assertion"

    def __init__(self, team_url: str, audience: str, owners, key_resolver=None):
        team = (team_url or "").strip().rstrip("/")
        u = urlsplit(team)
        if u.scheme != "https" or not u.hostname or u.path or u.query:
            raise ValueError("AIDFORD_MCP_ACCESS_TEAM must be the https Access team domain")
        self.issuer = team
        self.audience = (audience or "").strip()
        self.owners = frozenset(e.strip().casefold() for e in owners if e and e.strip())
        if not self.audience or not self.owners:
            raise ValueError("Access audience and owner e-mail are required")
        if key_resolver is None:
            import jwt
            client = jwt.PyJWKClient(team + "/cdn-cgi/access/certs", cache_keys=True, lifespan=3600, timeout=10)
            key_resolver = lambda token: client.get_signing_key_from_jwt(token).key
        self._key = key_resolver

    def owner(self, headers) -> bool:
        token = headers.get(self.HEADER)
        if not token:
            return False
        import jwt
        try:
            claims = jwt.decode(token, self._key(token), algorithms=["RS256"], audience=self.audience,
                                issuer=self.issuer, leeway=30, options={"require": ["exp", "iat", "aud", "iss"]})
        except Exception:
            return False
        return str(claims.get("email", "")).casefold() in self.owners

    def keys_reachable(self) -> bool:
        import jwt
        try:
            jwt.PyJWKClient(self.issuer + "/cdn-cgi/access/certs", timeout=10).get_signing_keys()
            return True
        except Exception:
            return False


class StoredAccess(AccessToken):
    grant_id: str


class StoredRefresh(RefreshToken):
    grant_id: str


class OwnerOAuthProvider:
    """SDK authorization-server provider; one owner, many approved connections."""

    def __init__(self, state_dir, resource: str, issuer: str, redirects: RedirectPolicy, clock=time.time):
        self.db = Path(state_dir) / "oauth.sqlite"
        self.db.parent.mkdir(parents=True, exist_ok=True)
        self.resource = resource.rstrip("/")
        self.consent_url = issuer.rstrip("/") + CONSENT_PATH
        self.redirects = redirects
        self.clock = clock
        with self._tx() as c:
            c.execute("CREATE TABLE IF NOT EXISTS clients(id TEXT PRIMARY KEY, data TEXT NOT NULL, created REAL NOT NULL)")
            c.execute("CREATE TABLE IF NOT EXISTS requests(id TEXT PRIMARY KEY, client_id TEXT NOT NULL, params TEXT NOT NULL, csrf TEXT NOT NULL, expires REAL NOT NULL)")
            c.execute("CREATE TABLE IF NOT EXISTS codes(hash TEXT PRIMARY KEY, client_id TEXT NOT NULL, data TEXT NOT NULL, expires REAL NOT NULL)")
            c.execute("CREATE TABLE IF NOT EXISTS grants(id TEXT PRIMARY KEY, client_id TEXT NOT NULL, created REAL NOT NULL, revoked INTEGER NOT NULL DEFAULT 0)")
            c.execute("CREATE TABLE IF NOT EXISTS tokens(hash TEXT PRIMARY KEY, grant_id TEXT NOT NULL, kind TEXT NOT NULL, expires REAL NOT NULL, rotated INTEGER NOT NULL DEFAULT 0)")
        try:
            self.db.chmod(0o600)
        except OSError:
            pass

    @contextmanager
    def _tx(self):
        c = sqlite3.connect(self.db, timeout=10)
        c.row_factory = sqlite3.Row
        try:
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("BEGIN IMMEDIATE")
            yield c
            c.commit()
        except BaseException:
            c.rollback()
            raise
        finally:
            c.close()

    # --- clients -----------------------------------------------------------------------

    async def get_client(self, client_id: str):
        with self._tx() as c:
            row = c.execute("SELECT data FROM clients WHERE id=?", (client_id,)).fetchone()
        return OAuthClientInformationFull.model_validate_json(row["data"]) if row else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not client_info.redirect_uris or not all(self.redirects.allows(u) for u in client_info.redirect_uris):
            raise RegistrationError("invalid_redirect_uri", "redirect URI is not an approved connector callback")
        now = self.clock()
        with self._tx() as c:
            # Registrations that never led to an approved connection expire after a day.
            c.execute("DELETE FROM clients WHERE created<? AND id NOT IN (SELECT client_id FROM grants WHERE revoked=0)", (now - 86400,))
            if c.execute("SELECT COUNT(*) FROM clients").fetchone()[0] >= MAX_CLIENTS:
                raise RegistrationError("invalid_client_metadata", "registration limit reached; revoke unused connections")
            c.execute("INSERT INTO clients VALUES(?,?,?)", (client_info.client_id, client_info.model_dump_json(), now))

    # --- authorization -------------------------------------------------------------------

    def _resource_ok(self, resource) -> bool:
        return resource is None or str(resource).rstrip("/") == self.resource

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if not self._resource_ok(params.resource):
            raise AuthorizeError("invalid_request", "unknown resource")
        if params.scopes and set(params.scopes) - {SCOPE}:
            raise AuthorizeError("invalid_scope", "unknown scope")
        request_id = secrets.token_urlsafe(32)
        now = self.clock()
        with self._tx() as c:
            c.execute("DELETE FROM requests WHERE expires<?", (now,))
            c.execute("INSERT INTO requests VALUES(?,?,?,?,?)", (request_id, client.client_id, params.model_dump_json(),
                                                                  secrets.token_urlsafe(32), now + REQUEST_TTL))
        return construct_redirect_uri(self.consent_url, request=request_id)

    def pending(self, request_id: str):
        """The waiting authorization request with its client, or None when unknown or expired."""
        if not isinstance(request_id, str) or not request_id:
            return None
        with self._tx() as c:
            row = c.execute("SELECT * FROM requests WHERE id=? AND expires>=?", (request_id, self.clock())).fetchone()
            client = row and c.execute("SELECT data FROM clients WHERE id=?", (row["client_id"],)).fetchone()
        if not row or not client:
            return None
        return {"id": row["id"], "csrf": row["csrf"], "params": AuthorizationParams.model_validate_json(row["params"]),
                "client": OAuthClientInformationFull.model_validate_json(client["data"])}

    def decide(self, request_id: str, csrf: str, approve: bool) -> str:
        """Consume the request once and return where the browser goes next."""
        now = self.clock()
        with self._tx() as c:
            row = c.execute("SELECT * FROM requests WHERE id=? AND expires>=?", (request_id, now)).fetchone()
            if not row or not isinstance(csrf, str) or not hmac.compare_digest(row["csrf"], csrf):
                raise PermissionError("authorization request expired or invalid")
            c.execute("DELETE FROM requests WHERE id=?", (request_id,))
            params = AuthorizationParams.model_validate_json(row["params"])
            if not approve:
                return construct_redirect_uri(str(params.redirect_uri), error="access_denied", state=params.state)
            code = secrets.token_urlsafe(32)
            data = AuthorizationCode(code="", scopes=[SCOPE], expires_at=now + CODE_TTL, client_id=row["client_id"],
                                     code_challenge=params.code_challenge, redirect_uri=params.redirect_uri,
                                     redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                                     resource=self.resource, subject="owner")
            c.execute("INSERT INTO codes VALUES(?,?,?,?)", (_digest(code), row["client_id"], data.model_dump_json(), now + CODE_TTL))
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str):
        with self._tx() as c:
            row = c.execute("SELECT data,client_id FROM codes WHERE hash=?", (_digest(authorization_code),)).fetchone()
        if not row or row["client_id"] != client.client_id:
            return None
        return AuthorizationCode.model_validate_json(row["data"]).model_copy(update={"code": authorization_code})

    async def exchange_authorization_code(self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode) -> OAuthToken:
        with self._tx() as c:
            # Single use, also under a race between two exchanges of one code.
            if c.execute("DELETE FROM codes WHERE hash=? AND client_id=?", (_digest(authorization_code.code), client.client_id)).rowcount != 1:
                raise TokenError("invalid_grant", "authorization code already used")
            grant = secrets.token_urlsafe(16)
            c.execute("INSERT INTO grants(id,client_id,created) VALUES(?,?,?)", (grant, client.client_id, self.clock()))
            return self._issue(c, grant)

    def _issue(self, c, grant: str) -> OAuthToken:
        now = self.clock()
        # Expired rows carry no information any more, including rotated refresh tokens.
        c.execute("DELETE FROM tokens WHERE expires<?", (now,))
        c.execute("DELETE FROM codes WHERE expires<?", (now,))
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        c.execute("INSERT INTO tokens(hash,grant_id,kind,expires) VALUES(?,?,?,?)", (_digest(access), grant, "access", now + ACCESS_TTL))
        c.execute("INSERT INTO tokens(hash,grant_id,kind,expires) VALUES(?,?,?,?)", (_digest(refresh), grant, "refresh", now + REFRESH_TTL))
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=ACCESS_TTL, refresh_token=refresh, scope=SCOPE)

    # --- tokens --------------------------------------------------------------------------

    def _token(self, c, token: str, kind: str):
        return c.execute("""SELECT t.*, g.client_id, g.revoked FROM tokens t JOIN grants g ON g.id=t.grant_id
                            WHERE t.hash=? AND t.kind=?""", (_digest(token), kind)).fetchone()

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str):
        with self._tx() as c:
            row = self._token(c, refresh_token, "refresh")
            if row and row["rotated"] and not row["revoked"]:
                # A rotated refresh token came back: treat it as stolen and end the grant.
                self._revoke(c, row["grant_id"])
                return None
        if not row or row["revoked"] or row["rotated"] or row["expires"] < self.clock() or row["client_id"] != client.client_id:
            return None
        return StoredRefresh(token=refresh_token, client_id=row["client_id"], scopes=[SCOPE], expires_at=int(row["expires"]),
                             resource=self.resource, subject="owner", grant_id=row["grant_id"])

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: StoredRefresh, scopes: list[str]) -> OAuthToken:
        if scopes and set(scopes) - {SCOPE}:
            raise TokenError("invalid_scope", "unknown scope")
        with self._tx() as c:
            if c.execute("UPDATE tokens SET rotated=1 WHERE hash=? AND kind='refresh' AND rotated=0",
                         (_digest(refresh_token.token),)).rowcount != 1:
                raise TokenError("invalid_grant", "refresh token already used")
            c.execute("DELETE FROM tokens WHERE grant_id=? AND kind='access'", (refresh_token.grant_id,))
            return self._issue(c, refresh_token.grant_id)

    async def load_access_token(self, token: str):
        with self._tx() as c:
            row = self._token(c, token, "access")
        if not row or row["revoked"] or row["expires"] < self.clock():
            return None
        return StoredAccess(token=token, client_id=row["client_id"], scopes=[SCOPE], expires_at=int(row["expires"]),
                            resource=self.resource, subject="owner", grant_id=row["grant_id"])

    async def revoke_token(self, token) -> None:
        with self._tx() as c:
            self._revoke(c, token.grant_id)

    @staticmethod
    def _revoke(c, grant: str):
        c.execute("UPDATE grants SET revoked=1 WHERE id=?", (grant,))
        c.execute("DELETE FROM tokens WHERE grant_id=? AND rotated=0", (grant,))

    # --- administration (owner on the server) -------------------------------------------

    def grants(self):
        with self._tx() as c:
            rows = c.execute("""SELECT g.id, g.client_id, g.created, g.revoked, c.data FROM grants g
                                LEFT JOIN clients c ON c.id=g.client_id ORDER BY g.created""").fetchall()
        out = []
        for r in rows:
            client = json.loads(r["data"]) if r["data"] else {}
            out.append({"grant": r["id"], "client": client.get("client_name") or r["client_id"],
                        "redirect": (client.get("redirect_uris") or [""])[0], "created": int(r["created"]),
                        "revoked": bool(r["revoked"])})
        return out

    def revoke_grant(self, grant: str) -> int:
        with self._tx() as c:
            ids = [r[0] for r in c.execute("SELECT id FROM grants WHERE revoked=0" + ("" if grant == "all" else " AND id=?"),
                                           () if grant == "all" else (grant,))]
            for g in ids:
                self._revoke(c, g)
        return len(ids)


def consent_page(pending, error: str | None = None) -> str:
    """Minimal page; the owner sees which connector and which callback host they approve."""
    style = "body{font:16px system-ui,sans-serif;max-width:34em;margin:3em auto;padding:0 1em}button{font-size:1em;padding:.5em 1.2em;margin-right:.5em}"
    if error:
        return f"<!doctype html><meta charset=utf-8><title>Aidford MCP</title><style>{style}</style><h1>Aidford MCP</h1><p>{html.escape(error)}</p>"
    client = pending["client"]
    name = client.client_name or "Unnamed client"
    host = urlsplit(str(pending["params"].redirect_uri)).hostname or ""
    return (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'><title>Aidford MCP</title>"
            f"<style>{style}</style><h1>Connect {html.escape(name)}?</h1>"
            f"<p>The connector will be able to read and write your Aidford project memory and cards on your behalf.</p>"
            f"<p>Callback host: <b>{html.escape(host)}</b></p>"
            f"<p>Approve only if you started this connection yourself just now.</p>"
            f"<form method=post><input type=hidden name=request value='{html.escape(pending['id'], quote=True)}'>"
            f"<input type=hidden name=csrf value='{html.escape(pending['csrf'], quote=True)}'>"
            f"<button name=decision value=approve>Approve</button><button name=decision value=deny>Deny</button></form>")


def consent_endpoint(provider: OwnerOAuthProvider, identity: AccessIdentity):
    """The only owner-facing page. Put a Cloudflare Access application on exactly this path."""
    import anyio
    from starlette.responses import HTMLResponse, RedirectResponse
    headers = {"Cache-Control": "no-store", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
               "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"}

    async def consent(request):
        if not await anyio.to_thread.run_sync(identity.owner, request.headers):
            return HTMLResponse(consent_page(None, "Owner sign-in through Cloudflare Access is required."), 403, headers)
        if request.method == "GET":
            pending = provider.pending(request.query_params.get("request", ""))
            if pending is None:
                return HTMLResponse(consent_page(None, "This connection request expired. Start again from the connector."), 400, headers)
            return HTMLResponse(consent_page(pending), 200, headers)
        form = await request.form()
        try:
            target = provider.decide(str(form.get("request", "")), str(form.get("csrf", "")), form.get("decision") == "approve")
        except PermissionError:
            return HTMLResponse(consent_page(None, "This connection request expired. Start again from the connector."), 400, headers)
        return RedirectResponse(target, 303, {"Cache-Control": "no-store"})

    return consent


def owner_server(name: str, instructions: str, public_url: str, state_dir, identity: AccessIdentity, redirects=None):
    """FastMCP protected by this authorization server, at <public_url>/mcp.

    Also serves the consent page, RFC 9728 metadata at the bare well-known path
    (some clients probe it first) and an unauthenticated /health.
    """
    from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
    from mcp.server.fastmcp import FastMCP
    from mcp.server.transport_security import TransportSecuritySettings
    from mcp.shared.auth import ProtectedResourceMetadata
    from starlette.responses import JSONResponse

    public_url = public_url.rstrip("/")
    resource = public_url + "/mcp"
    provider = OwnerOAuthProvider(state_dir, resource, public_url, redirects or RedirectPolicy())
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True, allowed_hosts=[urlsplit(public_url).netloc],
        allowed_origins=[public_url, "https://claude.ai", "https://claude.com", "https://chatgpt.com"])
    mcp = FastMCP(name, instructions=instructions, auth_server_provider=provider, transport_security=security,
                  auth=AuthSettings(issuer_url=public_url, resource_server_url=resource, validate_token_resource=True,
                                    required_scopes=[SCOPE], revocation_options=RevocationOptions(enabled=True),
                                    client_registration_options=ClientRegistrationOptions(
                                        enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE])))
    prm = ProtectedResourceMetadata(resource=resource, authorization_servers=[public_url], scopes_supported=[SCOPE])

    @mcp.custom_route("/.well-known/oauth-protected-resource", methods=["GET"])
    async def protected_resource(request):
        return JSONResponse(prm.model_dump(mode="json", exclude_none=True), headers={"Cache-Control": "public, max-age=3600"})

    @mcp.custom_route("/health", methods=["GET"])
    async def health(request):
        return JSONResponse({"status": "ok"})

    mcp.custom_route(CONSENT_PATH, methods=["GET", "POST"])(consent_endpoint(provider, identity))
    mcp.oauth = provider
    return mcp
