"""Remote MCP server over streamable HTTP, guarded by OAuth bearer tokens."""

from __future__ import annotations

import functools
import logging
import os
import threading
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

from .mcp_server import (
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

logger = logging.getLogger("imap-tool.remote")

READ_TOOLS: tuple[Callable, ...] = (
    list_folders,
    mailbox_summary,
    list_emails,
    read_email,
    fetch_attachment,
    search_emails,
)

ENV_VARS = ("IMAP_HOST", "IMAP_USERNAME", "IMAP_PASSWORD", "MCP_RESOURCE_URL", "OAUTH_ISSUER", "ALLOWED_USERS")

# imapclient is not thread-safe; serialize every tool call on one connection.
_lock = threading.Lock()


@dataclass
class ServeConfig:
    resource: str
    issuer: str
    allowed: str

    @classmethod
    def from_env(cls) -> "ServeConfig":
        values = {}
        for name in ENV_VARS:
            value = os.environ.get(name, "")
            if not value or (name == "ALLOWED_USERS" and not parse_allowed(value)):
                raise SystemExit(f"missing environment variable: {name}")
            values[name] = value
        return cls(values["MCP_RESOURCE_URL"], values["OAUTH_ISSUER"], values["ALLOWED_USERS"])


def _wrap(fn: Callable) -> Callable:
    @functools.wraps(fn)
    async def tool(*args, **kwargs):
        token = get_access_token()
        logger.info("tool=%s sub=%s", fn.__name__, token.sub if isinstance(token, ImapAccessToken) else "-")

        def run():
            with _lock:
                return fn(*args, **kwargs)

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
    cfg: ServeConfig, *, keys: JwksCache | None = None, host: str = "127.0.0.1", port: int = 3030
) -> FastMCP:
    keys = keys or JwksCache(cfg.issuer)
    allowed = parse_allowed(cfg.allowed)
    netloc = urlparse(cfg.resource).netloc

    app = _RemoteMCP(
        "imap-tool",
        host=host,
        port=port,
        streamable_http_path="/mcp",
        token_verifier=ImapTokenVerifier(cfg.resource, cfg.issuer, allowed, keys),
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
        app.add_tool(_wrap(fn))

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
    return app


def run_remote_server(host: str, port: int) -> None:
    build_app(ServeConfig.from_env(), host=host, port=port).run(transport="streamable-http")
