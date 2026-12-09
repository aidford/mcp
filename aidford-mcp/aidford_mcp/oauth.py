"""Owner-only OAuth 2.1 authorization server for the remote MCP (MCP-108).

The MCP Python SDK serves the protocol endpoints: RFC 8414 and RFC 9728
metadata, RFC 7591 dynamic client registration, the authorization code grant
with PKCE S256, refresh and revocation. This module supplies what the SDK
leaves to the host:

- storage: SQLite in the service state directory; codes and tokens are stored
  only as SHA-256 digests, refresh tokens rotate and a replayed refresh token
  revokes its whole grant (after a short grace for an immediate retry);
- bounds: everything an unauthenticated caller can make the server store
  (registrations, pending authorization requests) is capped in count and size;
- the redirect allowlist: only the Claude and ChatGPT connector callbacks can
  register, so a code can never be sent anywhere else;
- the one decision: who approves a client. Only the owner can, proven by a
  Cloudflare Access assertion on the consent page, plus an explicit click.

No password is handled here and no identity provider is reimplemented.
"""
from __future__ import annotations
import functools
import hashlib
import hmac
import html
import json
import re
import secrets
import sqlite3
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import anyio
from mcp.server.auth.provider import (AccessToken, AuthorizationCode, AuthorizationParams, AuthorizeError,
                                      RefreshToken, RegistrationError, TokenError, construct_redirect_uri)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

SCOPE = "aidford"
CONSENT_PATH = "/oauth/consent"
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 86400
GRANT_TTL = 90 * 86400  # absolute connection lifetime: then the owner approves again
CODE_TTL = 300
REQUEST_TTL = 600
REFRESH_GRACE = 30  # seconds in which a just-rotated refresh token may be retried
REFRESH_RETRIES = 2
MAX_CLIENTS = 50
MAX_CLIENT_NAME = 100
MAX_REDIRECTS = 5
MAX_PENDING = 200
MAX_PENDING_PER_CLIENT = 20
MAX_STATE = 512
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
_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43,128}\Z")
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
# Client metadata that is neither needed nor shown: dropped at registration.
_DROPPED_METADATA = ("client_uri", "logo_uri", "contacts", "tos_uri", "policy_uri", "jwks_uri", "jwks",
                     "software_id", "software_version")


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _client_name(name) -> str | None:
    """Printable, short: the consent page shows it to the owner."""
    if not isinstance(name, str):
        return None
    name = "".join(ch for ch in name if unicodedata.category(ch)[0] != "C").strip()
    return name[:MAX_CLIENT_NAME] or None


def private_file(path) -> None:
    """Owner-only permissions for a SQLite database and its WAL companions."""
    for p in (Path(path), Path(str(path) + "-wal"), Path(str(path) + "-shm")):
        try:
            if p.exists():
                p.chmod(0o600)
        except OSError:
            pass


class RedirectPolicy:
    """Exact redirects, opaque path prefixes, or explicitly enabled Freebuff loopback ports."""

    def __init__(self, entries=None):
        entries = [e.strip() for e in (DEFAULT_REDIRECTS if entries is None else entries) if e.strip()]
        if not entries:
            raise ValueError("at least one OAuth redirect URI is required")
        # RFC 8252 native apps bind an available loopback port at runtime.
        # Only this exact literal IP and callback path may use port matching.
        native = "http://127.0.0.1:*/mcp/oauth/callback"
        self.freebuff_loopback = native in entries
        entries = [entry for entry in entries if entry != native]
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
        if self.freebuff_loopback:
            match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/mcp/oauth/callback", uri)
            if match and 1024 <= int(match[1]) <= 65535:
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
    KEYS_TTL = 600  # the team certificate set is fetched again after this, so a removed key stops working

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
            # No per-key cache (it never expires); the certificate set itself is cached for KEYS_TTL.
            client = jwt.PyJWKClient(team + "/cdn-cgi/access/certs", cache_keys=False, cache_jwk_set=True,
                                     lifespan=self.KEYS_TTL, timeout=10)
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


_TOKEN = """SELECT t.*, g.client_id, g.revoked, g.created AS granted FROM tokens t JOIN grants g ON g.id=t.grant_id
            WHERE t.hash=? AND t.kind=?"""
_UNAPPROVED = "id NOT IN (SELECT client_id FROM grants WHERE revoked=0)"


class OwnerOAuthProvider:
    """SDK authorization-server provider; one owner, many approved connections.

    The async SDK hooks run the SQLite work in a worker thread. SDK errors are
    frozen dataclasses: they are raised only after a transaction has closed.
    """

    def __init__(self, state_dir, resource: str, issuer: str, redirects: RedirectPolicy, clock=time.time):
        state = Path(state_dir)
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = state / "oauth.sqlite"
        self.resource = resource.rstrip("/")
        self.consent_url = issuer.rstrip("/") + CONSENT_PATH
        self.redirects = redirects
        self.clock = clock
        c = self._connect()
        try:
            c.execute("PRAGMA journal_mode=WAL")  # persistent in the file; readers then never wait for a writer
        finally:
            c.close()
        with self._tx() as c:
            c.execute("CREATE TABLE IF NOT EXISTS clients(id TEXT PRIMARY KEY, data TEXT NOT NULL, created REAL NOT NULL)")
            c.execute("CREATE TABLE IF NOT EXISTS requests(id TEXT PRIMARY KEY, client_id TEXT NOT NULL, params TEXT NOT NULL, csrf TEXT NOT NULL, expires REAL NOT NULL)")
            c.execute("CREATE TABLE IF NOT EXISTS codes(hash TEXT PRIMARY KEY, client_id TEXT NOT NULL, data TEXT NOT NULL, expires REAL NOT NULL)")
            c.execute("CREATE TABLE IF NOT EXISTS grants(id TEXT PRIMARY KEY, client_id TEXT NOT NULL, created REAL NOT NULL, revoked INTEGER NOT NULL DEFAULT 0)")
            c.execute("CREATE TABLE IF NOT EXISTS tokens(hash TEXT PRIMARY KEY, grant_id TEXT NOT NULL, kind TEXT NOT NULL, expires REAL NOT NULL, rotated INTEGER NOT NULL DEFAULT 0, rotated_at REAL)")
        private_file(self.db)

    def _connect(self):
        c = sqlite3.connect(self.db, timeout=10, isolation_level=None)
        c.row_factory = sqlite3.Row
        return c

    @contextmanager
    def _tx(self):
        """One write transaction. Never raise an SDK error inside it (see the class note)."""
        c = self._connect()
        try:
            c.execute("BEGIN IMMEDIATE")
            yield c
            c.execute("COMMIT")
        except BaseException:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise
        finally:
            c.close()

    def _read(self, sql, args=(), all=False):
        """Plain read: no write lock, so bearer checks never wait for a writer."""
        c = self._connect()
        try:
            cur = c.execute(sql, args)
            return cur.fetchall() if all else cur.fetchone()
        finally:
            c.close()

    @staticmethod
    async def _thread(fn, *args):
        return await anyio.to_thread.run_sync(functools.partial(fn, *args))

    # --- clients -----------------------------------------------------------------------

    async def get_client(self, client_id: str):
        return await self._thread(self._get_client, client_id)

    def _get_client(self, client_id):
        row = self._read("SELECT data FROM clients WHERE id=?", (client_id,))
        return OAuthClientInformationFull.model_validate_json(row["data"]) if row else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        error = await self._thread(self._register, client_info)
        if error:
            raise RegistrationError(*error)

    def _register(self, info: OAuthClientInformationFull):
        uris = list({str(u): u for u in info.redirect_uris or []}.values())
        if not uris or len(uris) > MAX_REDIRECTS or not all(self.redirects.allows(u) for u in uris):
            return "invalid_redirect_uri", f"1 to {MAX_REDIRECTS} approved connector callbacks are required"
        # Store only what the flow needs, bounded; the registration response shows the same.
        info.redirect_uris = uris
        info.client_name = _client_name(info.client_name)
        info.grant_types = ["authorization_code", "refresh_token"]
        info.response_types = ["code"]
        info.scope = SCOPE
        for field in _DROPPED_METADATA:
            setattr(info, field, None)
        now = self.clock()
        full = False
        with self._tx() as c:
            # Registrations that never led to an approved connection expire after a day.
            c.execute(f"DELETE FROM clients WHERE created<? AND {_UNAPPROVED}", (now - 86400,))
            excess = c.execute("SELECT COUNT(*) FROM clients").fetchone()[0] - MAX_CLIENTS + 1
            if excess > 0:
                # At the cap the oldest registrations without an approved connection give way,
                # so unapproved registrations can never lock the owner out.
                victims = [r[0] for r in c.execute(f"SELECT id FROM clients WHERE {_UNAPPROVED} ORDER BY created, rowid LIMIT ?", (excess,))]
                for victim in victims:
                    self._forget_client(c, victim)
                full = len(victims) < excess
            if not full:
                c.execute("INSERT INTO clients VALUES(?,?,?)", (info.client_id, info.model_dump_json(exclude_none=True), now))
        if full:
            return "invalid_client_metadata", "connection limit reached; revoke unused connections on the server"
        return None

    @staticmethod
    def _forget_client(c, client_id):
        c.execute("DELETE FROM clients WHERE id=?", (client_id,))
        c.execute("DELETE FROM requests WHERE client_id=?", (client_id,))
        c.execute("DELETE FROM codes WHERE client_id=?", (client_id,))

    # --- authorization -------------------------------------------------------------------

    def _resource_ok(self, resource) -> bool:
        return resource is None or str(resource).rstrip("/") == self.resource

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if not self._resource_ok(params.resource):
            raise AuthorizeError("invalid_request", "unknown resource")
        if params.scopes and set(params.scopes) - {SCOPE}:
            raise AuthorizeError("invalid_scope", "unknown scope")
        if params.state is not None and len(params.state) > MAX_STATE:
            raise AuthorizeError("invalid_request", f"state longer than {MAX_STATE} characters")
        if not _CHALLENGE.match(params.code_challenge or ""):
            raise AuthorizeError("invalid_request", "code_challenge must be 43 to 128 base64url characters")
        params = params.model_copy(update={"scopes": [SCOPE], "resource": self.resource})
        request_id = await self._thread(self._remember_request, client.client_id, params.model_dump_json())
        return construct_redirect_uri(self.consent_url, request=request_id)

    def _remember_request(self, client_id, params):
        request_id = secrets.token_urlsafe(32)
        now = self.clock()
        with self._tx() as c:
            c.execute("DELETE FROM requests WHERE expires<?", (now,))
            # Pending requests are bounded per client and in total; the oldest give way.
            c.execute("""DELETE FROM requests WHERE id IN (SELECT id FROM requests WHERE client_id=?
                         ORDER BY expires DESC, rowid DESC LIMIT -1 OFFSET ?)""", (client_id, MAX_PENDING_PER_CLIENT - 1))
            c.execute("""DELETE FROM requests WHERE id IN (SELECT id FROM requests
                         ORDER BY expires DESC, rowid DESC LIMIT -1 OFFSET ?)""", (MAX_PENDING - 1,))
            c.execute("INSERT INTO requests VALUES(?,?,?,?,?)", (request_id, client_id, params, secrets.token_urlsafe(32),
                                                                  now + REQUEST_TTL))
        return request_id

    def pending(self, request_id: str):
        """The waiting authorization request with its client, or None when unknown or expired."""
        if not isinstance(request_id, str) or not request_id or len(request_id) > 100:
            return None
        row = self._read("""SELECT r.*, c.data, c.created AS registered FROM requests r JOIN clients c ON c.id=r.client_id
                            WHERE r.id=? AND r.expires>=?""", (request_id, self.clock()))
        if not row:
            return None
        return {"id": row["id"], "csrf": row["csrf"], "params": AuthorizationParams.model_validate_json(row["params"]),
                "client": OAuthClientInformationFull.model_validate_json(row["data"]), "registered": row["registered"],
                "now": self.clock()}

    def decide(self, request_id: str, csrf: str, approve: bool) -> str:
        """Consume the request once and return where the browser goes next."""
        now = self.clock()
        code = params = row = None
        with self._tx() as c:
            row = c.execute("SELECT * FROM requests WHERE id=? AND expires>=?", (request_id, now)).fetchone()
            if row and isinstance(csrf, str) and hmac.compare_digest(row["csrf"], csrf):
                c.execute("DELETE FROM requests WHERE id=?", (request_id,))
                params = AuthorizationParams.model_validate_json(row["params"])
                if approve:
                    code = secrets.token_urlsafe(32)
                    data = AuthorizationCode(code="", scopes=[SCOPE], expires_at=now + CODE_TTL, client_id=row["client_id"],
                                             code_challenge=params.code_challenge, redirect_uri=params.redirect_uri,
                                             redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                                             resource=self.resource, subject="owner")
                    c.execute("INSERT INTO codes VALUES(?,?,?,?)", (_digest(code), row["client_id"], data.model_dump_json(),
                                                                    now + CODE_TTL))
        if params is None:
            raise PermissionError("authorization request expired or invalid")
        if code is None:
            return construct_redirect_uri(str(params.redirect_uri), error="access_denied", state=params.state)
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str):
        return await self._thread(self._load_code, client.client_id, authorization_code)

    def _load_code(self, client_id, code):
        row = self._read("SELECT data, client_id, expires FROM codes WHERE hash=?", (_digest(code),))
        if not row or row["client_id"] != client_id or row["expires"] < self.clock():
            return None
        return AuthorizationCode.model_validate_json(row["data"]).model_copy(update={"code": code})

    async def exchange_authorization_code(self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode) -> OAuthToken:
        token = await self._thread(self._exchange_code, client.client_id, authorization_code.code)
        if token is None:
            raise TokenError("invalid_grant", "authorization code already used")
        return token

    def _exchange_code(self, client_id, code):
        now = self.clock()
        with self._tx() as c:
            # Single use, also under a race between two exchanges of one code.
            if c.execute("DELETE FROM codes WHERE hash=? AND client_id=? AND expires>=?",
                         (_digest(code), client_id, now)).rowcount != 1:
                return None
            grant = secrets.token_urlsafe(16)
            c.execute("INSERT INTO grants(id,client_id,created) VALUES(?,?,?)", (grant, client_id, now))
            return self._issue(c, grant, now)

    def _issue(self, c, grant: str, granted: float) -> OAuthToken:
        now = self.clock()
        end = granted + GRANT_TTL
        # Expired rows carry no information any more, including rotated refresh tokens.
        c.execute("DELETE FROM tokens WHERE expires<?", (now,))
        c.execute("DELETE FROM codes WHERE expires<?", (now,))
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        access_expires, refresh_expires = min(now + ACCESS_TTL, end), min(now + REFRESH_TTL, end)
        c.execute("INSERT INTO tokens(hash,grant_id,kind,expires) VALUES(?,?,?,?)", (_digest(access), grant, "access", access_expires))
        c.execute("INSERT INTO tokens(hash,grant_id,kind,expires) VALUES(?,?,?,?)", (_digest(refresh), grant, "refresh", refresh_expires))
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=max(1, int(access_expires - now)),
                          refresh_token=refresh, scope=SCOPE)

    # --- tokens --------------------------------------------------------------------------

    @staticmethod
    def _retry(row, now) -> bool:
        """A rotated refresh token may come back once or twice within the grace: the client lost the answer."""
        return 0 < row["rotated"] <= REFRESH_RETRIES and row["rotated_at"] is not None and now - row["rotated_at"] <= REFRESH_GRACE

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str):
        return await self._thread(self._load_refresh, client.client_id, refresh_token)

    def _load_refresh(self, client_id, token):
        now = self.clock()
        row = self._read(_TOKEN, (_digest(token), "refresh"))
        if not row or row["revoked"]:
            return None
        if row["rotated"] and not self._retry(row, now):
            # A rotated refresh token came back after the grace: treat it as stolen and end the grant.
            with self._tx() as c:
                self._revoke(c, row["grant_id"])
            return None
        if row["expires"] < now or row["granted"] + GRANT_TTL < now or row["client_id"] != client_id:
            return None
        return StoredRefresh(token=token, client_id=row["client_id"], scopes=[SCOPE], expires_at=int(row["expires"]),
                             resource=self.resource, subject="owner", grant_id=row["grant_id"])

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: StoredRefresh, scopes: list[str]) -> OAuthToken:
        if scopes and set(scopes) - {SCOPE}:
            raise TokenError("invalid_scope", "unknown scope")
        token = await self._thread(self._exchange_refresh, refresh_token.token, refresh_token.grant_id)
        if token is None:
            raise TokenError("invalid_grant", "refresh token already used")
        return token

    def _exchange_refresh(self, token, grant_id):
        now = self.clock()
        with self._tx() as c:
            grant = c.execute("SELECT created FROM grants WHERE id=? AND revoked=0", (grant_id,)).fetchone()
            used = c.execute("""UPDATE tokens SET rotated=rotated+1, rotated_at=COALESCE(rotated_at, ?)
                                WHERE hash=? AND kind='refresh' AND grant_id=? AND expires>=?
                                AND (rotated=0 OR (rotated<=? AND rotated_at>=?))""",
                             (now, _digest(token), grant_id, now, REFRESH_RETRIES, now - REFRESH_GRACE)).rowcount
            if not grant or used != 1 or grant["created"] + GRANT_TTL < now:
                return None
            c.execute("DELETE FROM tokens WHERE grant_id=? AND kind='access'", (grant_id,))
            return self._issue(c, grant_id, grant["created"])

    async def load_access_token(self, token: str):
        return await self._thread(self._load_access, token)

    def _load_access(self, token):
        row = self._read(_TOKEN, (_digest(token), "access"))
        if not row or row["revoked"] or row["expires"] < self.clock():
            return None
        return StoredAccess(token=token, client_id=row["client_id"], scopes=[SCOPE], expires_at=int(row["expires"]),
                            resource=self.resource, subject="owner", grant_id=row["grant_id"])

    async def revoke_token(self, token) -> None:
        await self._thread(self._revoke_one, token.grant_id)

    def _revoke_one(self, grant):
        with self._tx() as c:
            self._revoke(c, grant)

    @staticmethod
    def _revoke(c, grant: str):
        c.execute("UPDATE grants SET revoked=1 WHERE id=?", (grant,))
        c.execute("DELETE FROM tokens WHERE grant_id=? AND rotated=0", (grant,))

    # --- administration (owner on the server) -------------------------------------------

    def grants(self):
        rows = self._read("""SELECT g.id, g.client_id, g.created, g.revoked, c.data FROM grants g
                             LEFT JOIN clients c ON c.id=g.client_id ORDER BY g.created""", all=True)
        out = []
        for r in rows:
            client = json.loads(r["data"]) if r["data"] else {}
            out.append({"grant": r["id"], "client": client.get("client_name") or r["client_id"],
                        "redirect": (client.get("redirect_uris") or [""])[0], "created": int(r["created"]),
                        "expires": int(r["created"] + GRANT_TTL), "revoked": bool(r["revoked"])})
        return out

    def revoke_grant(self, grant: str) -> int:
        with self._tx() as c:
            ids = [r[0] for r in c.execute("SELECT id FROM grants WHERE revoked=0" + ("" if grant == "all" else " AND id=?"),
                                           () if grant == "all" else (grant,))]
            for g in ids:
                self._revoke(c, g)
        return len(ids)


def _ago(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 120:
        return f"{seconds} seconds ago"
    if seconds < 7200:
        return f"{seconds // 60} minutes ago"
    if seconds < 2 * 86400:
        return f"{seconds // 3600} hours ago"
    return f"{seconds // 86400} days ago"


def consent_page(pending, error: str | None = None) -> str:
    """Minimal page; the owner sees which connector, when it registered and which callback host they approve."""
    style = ("body{font:16px system-ui,sans-serif;max-width:34em;margin:3em auto;padding:0 1em}"
             "button{font-size:1em;padding:.5em 1.2em;margin-right:.5em}code{font-size:1.05em}")
    if error:
        return f"<!doctype html><meta charset=utf-8><title>Aidford MCP</title><style>{style}</style><h1>Aidford MCP</h1><p>{html.escape(error)}</p>"
    client = pending["client"]
    name = client.client_name or "Unnamed client"
    host = urlsplit(str(pending["params"].redirect_uri)).hostname or ""
    registered = pending["registered"]
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(registered))
    return (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'><title>Aidford MCP</title>"
            f"<style>{style}</style><h1>Connect {html.escape(name)}?</h1>"
            f"<p>The connector will be able to read and write your Aidford project memory and cards on your behalf.</p>"
            f"<p>Callback host: <b>{html.escape(host)}</b><br>"
            f"Client ID: <code>{html.escape(client.client_id[:8])}</code><br>"
            f"Registered: <b>{html.escape(when)}</b> ({_ago(pending['now'] - registered)})</p>"
            f"<p>Approve only if you started this connection yourself just now. A connector you add registers "
            f"a moment before this page opens; an older registration or a link you received means someone else started it.</p>"
            f"<form method=post><input type=hidden name=request value='{html.escape(pending['id'], quote=True)}'>"
            f"<input type=hidden name=csrf value='{html.escape(pending['csrf'], quote=True)}'>"
            f"<button name=decision value=approve>Approve</button><button name=decision value=deny>Deny</button></form>")


def consent_endpoint(provider: OwnerOAuthProvider, identity: AccessIdentity, device_consent=None):
    """The only owner-facing page. Put a Cloudflare Access application on exactly this path.

    With ?device=<id> it approves a device enrollment instead (device_relay.py), after the same owner check.
    """
    from starlette.responses import HTMLResponse, RedirectResponse
    headers = {"Cache-Control": "no-store", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
               "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"}
    expired = "This connection request expired. Start again from the connector."

    async def consent(request):
        if not await anyio.to_thread.run_sync(identity.owner, request.headers):
            return HTMLResponse(consent_page(None, "Owner sign-in through Cloudflare Access is required."), 403, headers)
        if device_consent is not None and "device" in request.query_params:
            return await device_consent(request)
        if request.method == "GET":
            pending = await anyio.to_thread.run_sync(provider.pending, request.query_params.get("request", ""))
            if pending is None:
                return HTMLResponse(consent_page(None, expired), 400, headers)
            return HTMLResponse(consent_page(pending), 200, headers)
        form = await request.form()
        decide = functools.partial(provider.decide, str(form.get("request", "")), str(form.get("csrf", "")),
                                   form.get("decision") == "approve")
        try:
            target = await anyio.to_thread.run_sync(decide)
        except PermissionError:
            return HTMLResponse(consent_page(None, expired), 400, headers)
        return RedirectResponse(target, 303, {"Cache-Control": "no-store"})

    return consent


MAX_OAUTH_BODY = 16 * 1024
OAUTH_PATHS = frozenset(("/register", "/authorize", "/token", "/revoke", CONSENT_PATH))
_TOO_LARGE = b'{"error":"invalid_request","error_description":"request body too large"}'


def limit_oauth_bodies(app, limit=MAX_OAUTH_BODY):
    """ASGI wrapper: OAuth and consent POST bodies are read up to a small limit before the SDK parses them.

    The SDK would otherwise parse (and echo back, for state) a body of any size.
    """
    async def wrapped(scope, receive, send):
        if scope["type"] != "http" or scope.get("method") != "POST" or scope.get("path") not in OAUTH_PATHS:
            return await app(scope, receive, send)
        body, size, more = b"", 0, True
        while more:
            message = await receive()
            if message["type"] != "http.request":
                return
            chunk = message.get("body", b"")
            size += len(chunk)
            if size <= limit:
                body += chunk
            more = message.get("more_body", False)
        if size > limit:
            # The rest was read and dropped, so the client gets a clean answer instead of a reset.
            await send({"type": "http.response.start", "status": 413,
                        "headers": [(b"content-type", b"application/json"), (b"cache-control", b"no-store")]})
            await send({"type": "http.response.body", "body": _TOO_LARGE})
            return
        replayed = False

        async def replay():
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": body, "more_body": False}
        await app(scope, replay, send)
    return wrapped


def owner_server(name: str, instructions: str, public_url: str, state_dir, identity: AccessIdentity, redirects=None,
                 device_consent=None):
    """FastMCP protected by this authorization server, at <public_url>/mcp.

    Also serves the consent page, RFC 9728 metadata at the bare well-known path
    (some clients probe it first) and an unauthenticated /health. device_consent
    handles device enrollment approvals on the consent path (device_relay.py).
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

    mcp.custom_route(CONSENT_PATH, methods=["GET", "POST"])(consent_endpoint(provider, identity, device_consent))
    mcp.oauth = provider
    # Every caller builds the ASGI app through this method; wrap it once here.
    plain_app = mcp.streamable_http_app
    mcp.streamable_http_app = lambda: limit_oauth_bodies(plain_app())
    return mcp
