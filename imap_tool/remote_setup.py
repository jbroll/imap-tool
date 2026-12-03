"""Setup page where each signed-in user stores their IMAP login, encrypted under their key K."""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import time
from html import escape
from string import Template
from typing import Callable
from urllib.parse import urlencode, urlparse

import anyio.to_thread
import httpx
from starlette.datastructures import FormData
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from .client import ImapClient
from .connection import ImapConfig
from .credentials import CredentialStore
from .mailbox_pool import KEY_UNAVAILABLE, MailboxPool
from .remote_auth import ImapAccessToken, ImapTokenVerifier
from .remote_server import ImapServer, ServeConfig, _is_loopback, origin
from .resource_key import b64url

logger = logging.getLogger("imap-tool.remote")

STATE_SECONDS = 600
MAX_PENDING = 1000
NO_STORE = {"Cache-Control": "no-store"}

PAGE = Template("""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Mailbox setup</title>
<style>body{font:16px sans-serif;max-width:32em;margin:2em auto;padding:0 1em}
label{display:block;margin:1em 0}input,select{display:block;width:100%}.error{color:#b00}</style>
</head><body><h1>Mailbox setup</h1>
$body
</body></html>
""")

FORM = Template("""<p>Signed in as $sub.</p>
<p>$status</p>
$error
<form method="post" action="/setup">
<input type="hidden" name="csrf" value="$csrf">
<label>Server <select name="server">$servers</select></label>
<label>Username <input name="username" value="$username" required></label>
<label>Password <input type="password" name="password" required></label>
<button>Save</button>
</form>
$delete""")

DELETE = Template("""<form method="post" action="/setup/delete">
<input type="hidden" name="csrf" value="$csrf">
<button>Delete stored login</button>
</form>""")


def _http_post(url: str, form: dict) -> dict:
    response = httpx.post(url, data=form, timeout=10)
    response.raise_for_status()
    return response.json()


def _try_login(server: ImapServer, username: str, password: str) -> None:
    client = ImapClient(ImapConfig(server.host, server.port, username, password, server.ssl, timeout=15))
    try:
        client.connect()
    finally:
        client.disconnect()


def _csrf(key: bytes) -> str:
    return b64url(hmac.new(key, b"imap-tool setup csrf v1", hashlib.sha256).digest())


def _field(form: FormData, name: str) -> str:
    value = form.get(name)
    return value if isinstance(value, str) else ""


def setup_routes(
    cfg: ServeConfig,
    verifier: ImapTokenVerifier,
    store: CredentialStore,
    pool: MailboxPool,
    *,
    http_post: Callable[[str, dict], dict] | None = None,
    try_login: Callable[[ImapServer, str, str], None] | None = None,
    clock: Callable[[], float] = time.time,
) -> list[Route]:
    http_post = http_post or _http_post
    try_login = try_login or _try_login
    base = origin(cfg.resource)
    callback_url = f"{base}/setup/callback"
    resource = urlparse(cfg.resource)
    secure = not (resource.scheme == "http" and _is_loopback(resource.hostname or ""))
    servers = {s.url: s for s in cfg.servers}
    # Browsers apply form-action to the redirects after a post, which end at the issuer once the cookie expires.
    csp = f"default-src 'none'; style-src 'unsafe-inline'; form-action 'self' {origin(cfg.issuer)}"
    pending: dict[str, tuple[str, float]] = {}  # state -> (PKCE verifier, created), oldest first

    def html(body: str, status: int = 200) -> HTMLResponse:
        return HTMLResponse(PAGE.substitute(body=body), status, headers={**NO_STORE, "Content-Security-Policy": csp})

    def message(text: str, status: int) -> HTMLResponse:
        return html(f"<p>{escape(text)}</p>", status)

    def prune() -> None:
        cutoff = clock() - STATE_SECONDS
        while pending:
            oldest = next(iter(pending))
            if pending[oldest][1] >= cutoff:
                return
            del pending[oldest]

    def authorize() -> Response:
        prune()
        if len(pending) >= MAX_PENDING:
            del pending[next(iter(pending))]
        state, verifier_code = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        pending[state] = (verifier_code, clock())
        query = urlencode({
            "response_type": "code",
            "client_id": cfg.setup_client_id,
            "redirect_uri": callback_url,
            "code_challenge": b64url(hashlib.sha256(verifier_code.encode()).digest()),
            "code_challenge_method": "S256",
            "resource": cfg.resource,
            "scope": "mcp",
            "state": state,
            "prompt": "login",
        })
        response = RedirectResponse(f"{cfg.issuer}/authorize?{query}", 302, headers=NO_STORE)
        # Binds state to this browser, so a callback link from someone else's sign-in is refused.
        response.set_cookie(
            "setup_state", state, max_age=STATE_SECONDS, path="/setup", secure=secure, httponly=True, samesite="lax"
        )
        return response

    async def signed_in(request: Request) -> ImapAccessToken | Response:
        cookie = request.cookies.get("setup")
        token = await verifier.verify_token(cookie) if cookie else None
        if not isinstance(token, ImapAccessToken):
            return authorize()
        if token.key is None:
            return message(KEY_UNAVAILABLE, 500)
        return token

    async def posted(request: Request) -> tuple[ImapAccessToken, FormData] | Response:
        token = await signed_in(request)
        if isinstance(token, Response):
            return token
        form = await request.form()
        if not hmac.compare_digest(_field(form, "csrf").encode(), _csrf(token.key).encode()):
            return message("form expired; reload the page", 403)
        return token, form

    async def render(token: ImapAccessToken, username: str, error: str = "") -> Response:
        updated = await anyio.to_thread.run_sync(store.updated_at, token.key)
        csrf = escape(_csrf(token.key))
        return html(FORM.substitute(
            sub=escape(token.sub),
            status=escape(
                "No mailbox login stored." if updated is None
                else time.strftime("Login stored, updated %Y-%m-%d %H:%M UTC.", time.gmtime(updated))
            ),
            error=f'<p class="error">{escape(error)}</p>' if error else "",
            csrf=csrf,
            servers="".join(f"<option>{escape(url)}</option>" for url in servers),
            username=escape(username),
            delete="" if updated is None else DELETE.substitute(csrf=csrf),
        ))

    async def client_metadata(request: Request) -> Response:
        return JSONResponse({
            "client_id": f"{base}/oauth/client.json",
            "client_name": "Mailbox setup",
            "redirect_uris": [callback_url],
            "grant_types": ["authorization_code"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        })

    async def callback(request: Request) -> Response:
        prune()
        state = request.query_params.get("state", "")
        entry = pending.pop(state, None)
        code = request.query_params.get("code")
        if entry is None or not code or request.cookies.get("setup_state") != state:
            return message("sign-in expired or was not started here; open /setup again", 400)
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": cfg.setup_client_id,
            "redirect_uri": callback_url,
            "code_verifier": entry[0],
        }
        try:
            access = (await anyio.to_thread.run_sync(http_post, f"{cfg.issuer}/token", form))["access_token"]
        except Exception:
            return message("token exchange failed", 502)
        token = await verifier.verify_token(access) if isinstance(access, str) else None
        if not isinstance(token, ImapAccessToken):
            return message("not allowed", 403)
        response = RedirectResponse("/setup", 302, headers=NO_STORE)
        response.set_cookie(
            "setup", access, max_age=int(token.expires_at - clock()), path="/setup",
            secure=secure, httponly=True, samesite="Strict",
        )
        return response

    async def page(request: Request) -> Response:
        token = await signed_in(request)
        return token if isinstance(token, Response) else await render(token, token.sub)

    async def save(request: Request) -> Response:
        result = await posted(request)
        if isinstance(result, Response):
            return result
        token, form = result
        server = servers.get(_field(form, "server"))
        if server is None:
            return message("unknown server", 400)
        username, password = _field(form, "username"), _field(form, "password")
        try:
            await anyio.to_thread.run_sync(try_login, server, username, password)
        except Exception:
            logger.info("setup=login_failed sub=%s", token.sub)
            return await render(token, username, "login failed")

        def put() -> None:
            store.put(token.key, {"server": server.url, "username": username, "password": password})
            pool.close(token.key)

        await anyio.to_thread.run_sync(put)
        logger.info("setup=stored sub=%s", token.sub)
        return RedirectResponse("/setup", 303, headers=NO_STORE)

    async def delete(request: Request) -> Response:
        result = await posted(request)
        if isinstance(result, Response):
            return result
        token, _ = result

        def remove() -> None:
            store.delete(token.key)
            pool.close(token.key)

        await anyio.to_thread.run_sync(remove)
        logger.info("setup=deleted sub=%s", token.sub)
        return RedirectResponse("/setup", 303, headers=NO_STORE)

    return [
        Route("/oauth/client.json", client_metadata, methods=["GET"]),
        Route("/setup", page, methods=["GET"]),
        Route("/setup", save, methods=["POST"]),
        Route("/setup/callback", callback, methods=["GET"]),
        Route("/setup/delete", delete, methods=["POST"]),
    ]
