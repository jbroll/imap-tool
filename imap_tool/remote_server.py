"""Remote MCP server over streamable HTTP, guarded by OAuth bearer tokens."""

from __future__ import annotations

import functools
import ipaddress
import logging
import os
import sqlite3
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urlparse

import anyio.to_thread
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .credentials import CredentialStore
from .mailbox_pool import MailboxPool
from .mcp_server import (
    client_source,
    fetch_attachment,
    list_emails,
    list_folders,
    mailbox_summary,
    read_email,
    search_emails,
)
from .remote_auth import (
    ImapAccessToken,
    ImapTokenVerifier,
    JwksCache,
    parse_allowed,
    user_check_endpoint,
)
from .resource_key import ResourceKey

logger = logging.getLogger("imap-tool.remote")

READ_TOOLS: tuple[Callable, ...] = (
    list_folders,
    mailbox_summary,
    list_emails,
    read_email,
    fetch_attachment,
    search_emails,
)

REQUIRED_ENV = (
    "MCP_RESOURCE_URL", "OAUTH_ISSUER", "ALLOWED_USERS", "RESOURCE_KEY_JWK", "CREDENTIALS_DB", "IMAP_SERVERS"
)


@dataclass(frozen=True)
class ImapServer:
    url: str
    host: str
    port: int
    ssl: bool


def _is_loopback(host: str) -> bool:
    try:
        return host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def parse_servers(value: str) -> list[ImapServer]:
    servers = []
    for url in filter(None, (part.strip() for part in value.split(","))):
        u = urlparse(url)
        port = u.port  # raises ValueError on a non-numeric or out-of-range port
        if (
            u.scheme not in ("imap", "imaps")
            or not u.hostname
            or not port
            or u.username is not None
            or u.path
            or u.params
            or u.query
            or u.fragment
            or (u.scheme == "imap" and not _is_loopback(u.hostname))
        ):
            raise ValueError(url)
        servers.append(ImapServer(url, u.hostname, port, u.scheme == "imaps"))
    if not servers:
        raise ValueError("no servers")
    return servers


def origin(url: str) -> str:
    u = urlparse(url)
    return f"{u.scheme}://{u.netloc}"


@dataclass
class ServeConfig:
    resource: str
    issuer: str
    allowed: str
    resource_key: ResourceKey
    credentials_db: str
    servers: list[ImapServer]
    setup_client_id: str

    @classmethod
    def from_env(cls) -> "ServeConfig":
        env = {}
        for name in REQUIRED_ENV:
            env[name] = os.environ.get(name, "")
            if not env[name] or (name == "ALLOWED_USERS" and not parse_allowed(env[name])):
                raise SystemExit(f"missing environment variable: {name}")
        try:
            resource_key = ResourceKey.from_jwk_json(env["RESOURCE_KEY_JWK"])
        except ValueError:
            raise SystemExit("invalid environment variable: RESOURCE_KEY_JWK") from None
        try:
            servers = parse_servers(env["IMAP_SERVERS"])
        except ValueError:
            raise SystemExit("invalid environment variable: IMAP_SERVERS") from None
        resource = env["MCP_RESOURCE_URL"]
        return cls(
            resource,
            env["OAUTH_ISSUER"],
            env["ALLOWED_USERS"],
            resource_key,
            env["CREDENTIALS_DB"],
            servers,
            os.environ.get("SETUP_CLIENT_ID") or f"{origin(resource)}/oauth/client.json",
        )


def _wrap(fn: Callable, pool: MailboxPool) -> Callable:
    @functools.wraps(fn)
    async def tool(*args, **kwargs):
        token = get_access_token()
        key, sub = (token.key, token.sub) if isinstance(token, ImapAccessToken) else (None, "-")
        logger.info("tool=%s sub=%s", fn.__name__, sub)

        def run():
            with pool.source(key, sub) as source:
                reset = client_source.set(source)
                try:
                    return fn(*args, **kwargs)
                finally:
                    client_source.reset(reset)

        return await anyio.to_thread.run_sync(run)

    return tool


class _RemoteMCP(FastMCP):
    # Custom routes go first so our metadata, with the issuer verbatim, shadows the SDK's
    # AnyHttpUrl-serialized copy (trailing slash breaks RFC 8414 exact issuer match).
    def streamable_http_app(self) -> Starlette:
        app = super().streamable_http_app()
        app.router.routes.sort(key=lambda r: r not in self._custom_starlette_routes)
        return app


def build_app(
    cfg: ServeConfig,
    *,
    keys: JwksCache | None = None,
    pool: MailboxPool | None = None,
    host: str = "127.0.0.1",
    port: int = 3030,
) -> FastMCP:
    from .remote_setup import setup_routes  # remote_setup imports this module

    keys = keys or JwksCache(cfg.issuer)
    try:
        store = CredentialStore(cfg.credentials_db)
    except sqlite3.Error:
        raise SystemExit("invalid environment variable: CREDENTIALS_DB") from None
    pool = pool or MailboxPool(store, cfg.servers, origin(cfg.resource))
    allowed = parse_allowed(cfg.allowed)
    verifier = ImapTokenVerifier(cfg.resource, cfg.issuer, allowed, keys, cfg.resource_key)
    netloc = urlparse(cfg.resource).netloc

    app = _RemoteMCP(
        "imap-tool",
        host=host,
        port=port,
        streamable_http_path="/mcp",
        token_verifier=verifier,
        auth=AuthSettings(
            issuer_url=cfg.issuer,
            resource_server_url=cfg.resource,
            required_scopes=["mcp"],
            validate_token_resource=False,
        ),
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=["127.0.0.1:*", "localhost:*", netloc],
            allowed_origins=["http://127.0.0.1:*", "http://localhost:*", f"https://{netloc}"],
        ),
    )

    for fn in READ_TOOLS:
        app.add_tool(_wrap(fn, pool))

    body = {
        "resource": cfg.resource,
        "authorization_servers": [cfg.issuer],
        "scopes_supported": ["mcp"],
        "bearer_methods_supported": ["header"],
    }

    async def metadata(request: Request) -> Response:
        return JSONResponse(body)

    for path in ("/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-protected-resource"):
        app.custom_route(path, methods=["GET"])(metadata)
    app.custom_route("/.well-known/oauth-user-check/mcp", methods=["GET", "POST"])(
        user_check_endpoint(cfg.resource, cfg.issuer, allowed, keys)
    )
    app._custom_starlette_routes.extend(setup_routes(cfg, verifier, store, pool))
    return app


def run_remote_server(host: str, port: int) -> None:
    build_app(ServeConfig.from_env(), host=host, port=port).run(transport="streamable-http")
