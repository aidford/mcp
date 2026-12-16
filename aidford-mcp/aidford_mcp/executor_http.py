"""Isolated stateless MCP surface for reviewed external task packets.

Never mount the owner MCP under this path or accept its bearer credentials
here. The caller's grant is checked again for each operation.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import anyio
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette

PATH = "/executor/mcp"
SCOPE = "aidford-executor"


def build_executor_server(grants, public_url):
    resource = public_url.rstrip("/") + PATH

    class Verifier:
        async def verify_token(self, token):
            try:
                scope = await anyio.to_thread.run_sync(grants.scope, token)
            except (PermissionError, KeyError, ValueError):
                return None
            return AccessToken(token=token, client_id=scope["executor"],
                               scopes=[SCOPE], resource=resource,
                               expires_at=int(scope["expires"]))

    server = FastMCP(
        "Aidford Executor",
        instructions=("Only the owner-reviewed task assigned to this grant is available. "
                      "Use the four tools to get the task, read its files, test a draft "
                      "and submit the same passing draft. Do not send other data."),
        token_verifier=Verifier(),
        auth=AuthSettings(issuer_url=public_url, resource_server_url=resource,
                          required_scopes=[SCOPE], validate_token_resource=True),
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[urlsplit(public_url).netloc],
            allowed_origins=[public_url]),
        streamable_http_path=PATH, stateless_http=True, json_response=True,
    )

    def token():
        current = get_access_token()
        if current is None or current.scopes != [SCOPE]:
            raise PermissionError("Executor authorization required")
        return current.token

    @server.tool()
    async def aidford_get_task() -> dict:
        """Get only the owner-reviewed task and its approved file paths."""
        return await anyio.to_thread.run_sync(grants.task, token())

    @server.tool()
    async def aidford_read_file(path: str) -> str:
        """Read a file from the approved immutable task packet."""
        return await anyio.to_thread.run_sync(grants.read, token(), path)

    @server.tool()
    async def aidford_try_edits(answer: str) -> dict:
        """Queue or read the test result for this exact draft and job."""
        return await anyio.to_thread.run_sync(grants.trial, token(), answer)

    @server.tool()
    async def aidford_submit_edits(answer: str) -> dict:
        """Submit the exact draft that passed the factory tests."""
        return await anyio.to_thread.run_sync(grants.submit, token(), answer)

    return server


def combine(owner, executor, owner_app=None):
    """Dispatch only the exact executor path to its own tool registry.

    Both SDK managers share the service lifespan but never sessions, auth,
    tools or routes. No proxying into owner tools is possible here.
    """
    if owner_app is None:
        owner_app = owner.streamable_http_app()
    executor_app = executor.streamable_http_app()

    @asynccontextmanager
    async def lifespan(app):
        async with owner.session_manager.run(), executor.session_manager.run():
            yield

    lifecycle = Starlette(lifespan=lifespan)

    async def app(scope, receive, send):
        target = (lifecycle if scope["type"] == "lifespan" else
                  executor_app if scope["type"] == "http" and scope.get("path") == PATH else
                  owner_app)
        await target(scope, receive, send)

    return app
