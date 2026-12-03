"""Unattended end-to-end run: greenmail in podman, a local simple-oauth, and `imap-tool serve`."""

import asyncio
import base64
import hashlib
import html
import imaplib
import json
import os
import re
import secrets
import shutil
import smtplib
import socket
import subprocess
import sys
import time
from contextlib import ExitStack
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

import httpx
import jwt
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from imap_tool.credentials import CredentialStore
from imap_tool.resource_key import ResourceKey, b64url_decode, generate_keypair

SIMPLE_OAUTH_DIR = os.environ.get("SIMPLE_OAUTH_DIR")
USERS = {"alice@example.test": "pw-a", "bob@example.test": "pw-b"}

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        not (shutil.which("podman") and shutil.which("node") and SIMPLE_OAUTH_DIR),
        reason="needs podman and node on PATH and SIMPLE_OAUTH_DIR set to a simple-oauth checkout",
    ),
]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(ready, what: str, timeout: float = 60):
    deadline = time.monotonic() + timeout
    while True:
        try:
            result = ready()
            if result:
                return result
        except (OSError, httpx.HTTPError, imaplib.IMAP4.error):
            pass
        if time.monotonic() > deadline:
            raise TimeoutError(f"{what} not ready after {timeout}s")
        time.sleep(0.2)


def start(stack: ExitStack, args: list[str], log: Path, **kwargs) -> subprocess.Popen:
    out = stack.enter_context(log.open("w"))
    proc = subprocess.Popen(args, stdout=out, stderr=subprocess.STDOUT, **kwargs)

    def stop():
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    stack.callback(stop)
    return proc


def http_ready(proc: subprocess.Popen, url: str, log: Path):
    def ready():
        if proc.poll() is not None:
            raise RuntimeError(f"{url} exited: {log.read_text()}")
        return httpx.get(url, timeout=2).status_code < 500

    wait_for(ready, url, 30)


@pytest.fixture
def stack(tmp_path):
    with ExitStack() as stack:
        imap_port, smtp_port, oauth_port, mcp_port = (free_port() for _ in range(4))
        issuer = f"http://127.0.0.1:{oauth_port}"
        base = f"http://127.0.0.1:{mcp_port}"
        resource = f"{base}/mcp"

        # 1. greenmail with alice and bob, one message each
        name = f"imap-tool-e2e-{secrets.token_hex(4)}"
        stack.callback(subprocess.run, ["podman", "rm", "-f", name], capture_output=True)
        users = ",".join(f"{e.split('@')[0]}:{pw}@example.test" for e, pw in USERS.items())
        subprocess.run([
            "podman", "run", "--rm", "-d", "--name", name,
            "-p", f"127.0.0.1:{imap_port}:3143", "-p", f"127.0.0.1:{smtp_port}:3025",
            "-e", "GREENMAIL_OPTS=-Dgreenmail.setup.test.all -Dgreenmail.hostname=0.0.0.0 "
                  f"-Dgreenmail.users={users} -Dgreenmail.users.login=email",
            "docker.io/greenmail/standalone",
        ], check=True, capture_output=True)

        def imap_login():
            with imaplib.IMAP4("127.0.0.1", imap_port, timeout=2) as imap:
                return imap.login("alice@example.test", "pw-a")[0] == "OK"

        wait_for(imap_login, "greenmail")
        with smtplib.SMTP("127.0.0.1", smtp_port, timeout=10) as smtp:
            for email in USERS:
                msg = EmailMessage()
                msg["From"], msg["To"], msg["Subject"] = "seed@example.test", email, f"for {email}"
                msg.set_content("seeded")
                smtp.send_message(msg)

        # 2. simple-oauth with the file mailer and a resource key for imap-tool
        private_jwk, public_jwk = generate_keypair()
        outbox = tmp_path / "outbox.txt"
        config = tmp_path / "simple-oauth.json"
        config.write_text(json.dumps({
            "issuer": issuer, "host": "127.0.0.1", "port": oauth_port, "dbPath": str(tmp_path / "oauth.db"),
            "origins": [base], "scopes": ["mcp"], "trustProxy": False,
            "mail": {"transport": "file", "from": "auth@example.test", "path": str(outbox)},
            "resourceKeys": {resource: public_jwk},
        }))
        oauth_log = tmp_path / "simple-oauth.log"
        oauth = start(stack, ["node", "src/main.ts"], oauth_log, cwd=SIMPLE_OAUTH_DIR, env={
            **os.environ, "SIMPLE_OAUTH_CONFIG": str(config),
            "RESOURCE_KEY_SECRET": base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=").decode(),
            "STORE_SECRET": base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=").decode(),
        })
        http_ready(oauth, f"{issuer}/jwks.json", oauth_log)

        def register(redirect_uri: str) -> str:
            r = httpx.post(f"{issuer}/register", json={"client_name": "e2e", "redirect_uris": [redirect_uri]})
            r.raise_for_status()
            return r.json()["client_id"]

        setup_client = register(f"{base}/setup/callback")
        mcp_redirect = f"http://127.0.0.1:{free_port()}/callback"

        # 3. imap-tool serve against both
        credentials_db = tmp_path / "credentials.db"
        serve_log = tmp_path / "serve.log"
        serve = start(stack, [sys.executable, "-m", "imap_tool", "serve", "--listen-port", str(mcp_port)], serve_log, env={
            **os.environ,
            "MCP_RESOURCE_URL": resource,
            "OAUTH_ISSUER": issuer,
            "ALLOWED_USERS": ",".join(USERS),
            "RESOURCE_KEY_JWK": json.dumps(private_jwk),
            "CREDENTIALS_DB": str(credentials_db),
            "IMAP_SERVERS": f"imap://127.0.0.1:{imap_port}",
            "SETUP_CLIENT_ID": setup_client,
        })
        http_ready(serve, f"{base}/.well-known/oauth-protected-resource", serve_log)

        yield SimpleNamespace(
            issuer=issuer, base=base, resource=resource, outbox=outbox, private_jwk=private_jwk,
            credentials_db=credentials_db, imap_server=f"imap://127.0.0.1:{imap_port}",
            mcp_client=register(mcp_redirect), mcp_redirect=mcp_redirect,
        )


class Browser:
    """Cookies by name, sent to every 127.0.0.1 port like a browser does; httpx drops Secure cookies on http."""

    def __init__(self):
        self.cookies: dict[str, str] = {}

    def request(self, method: str, url: str, **kwargs) -> httpx.Response:
        cookie = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        r = httpx.request(method, url, headers={"Cookie": cookie}, timeout=30, **kwargs)
        for header in r.headers.get_list("set-cookie"):
            name, _, value = header.split(";")[0].partition("=")
            self.cookies[name.strip()] = value
        return r

    def follow(self, r: httpx.Response, stop: str = "\0") -> httpx.Response:
        while r.is_redirect and not r.headers["location"].startswith(stop):
            r = self.request("GET", urljoin(str(r.url), r.headers["location"]))
        return r


def field(page: httpx.Response, name: str) -> str:
    match = re.search(rf'name="{name}" value="([^"]*)"', page.text)
    assert match, f"no {name} field in {page.status_code} {page.url}: {page.text[:500]}"
    return html.unescape(match.group(1))


def codes(outbox: Path, email: str) -> list[str]:
    mails = outbox.read_text().split("\n---\n") if outbox.exists() else []
    return [re.search(r"started: (\d{6})", m).group(1) for m in mails if f"To: {email}\n" in m]


def sign_in(browser: Browser, url: str, email: str, outbox: Path, stop: str = "\0") -> httpx.Response:
    """Email sign-in with the code from the file mailer, approving consent if asked."""
    page = browser.follow(browser.request("GET", url))
    issuer = f"{page.url.scheme}://{page.url.netloc.decode()}"
    sent = len(codes(outbox, email))
    form = {"csrf": field(page, "csrf"), "authz": field(page, "authz")}
    assert browser.request("POST", f"{issuer}/login/email", data={**form, "email": email}).status_code == 200
    code = wait_for(lambda: codes(outbox, email)[sent:], f"sign-in mail for {email}", 15)[0]
    page = browser.follow(browser.request("POST", f"{issuer}/login/code", data={**form, "code": code}), stop)
    if 'action="/consent"' in page.text:
        consent = {"csrf": field(page, "csrf"), "authz": field(page, "authz"), "decision": "approve"}
        page = browser.follow(browser.request("POST", f"{issuer}/consent", data=consent), stop)
    return page


def store_login(stack, email: str) -> Browser:
    browser = Browser()
    page = sign_in(browser, f"{stack.base}/setup", email, stack.outbox)
    assert page.status_code == 200 and f"Signed in as {email}" in page.text, page.text
    form = {"csrf": field(page, "csrf"), "server": stack.imap_server, "username": email, "password": USERS[email]}
    page = browser.follow(browser.request("POST", f"{stack.base}/setup", data=form))
    assert "Login stored" in page.text, page.text
    return browser


def mcp_token(stack, email: str) -> str:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    query = urlencode({
        "response_type": "code", "client_id": stack.mcp_client, "redirect_uri": stack.mcp_redirect,
        "code_challenge": challenge.decode(), "code_challenge_method": "S256",
        "resource": stack.resource, "scope": "mcp", "state": "s",
    })
    back = sign_in(Browser(), f"{stack.issuer}/authorize?{query}", email, stack.outbox, stop=stack.mcp_redirect)
    code = parse_qs(urlparse(back.headers["location"]).query)["code"][0]
    r = httpx.post(f"{stack.issuer}/token", data={
        "grant_type": "authorization_code", "code": code, "client_id": stack.mcp_client,
        "redirect_uri": stack.mcp_redirect, "code_verifier": verifier,
    })
    r.raise_for_status()
    return r.json()["access_token"]


async def list_inbox(resource: str, token: str):
    client = create_mcp_http_client(headers={"Authorization": f"Bearer {token}"})
    async with client, streamable_http_client(resource, http_client=client) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            return await session.call_tool("list_emails", {"folder": "INBOX"})


def subjects(result) -> list[str]:
    assert not result.isError, result.content
    return [m["subject"] for m in result.structuredContent["result"]]


def test_two_users_reach_only_their_own_mailbox(stack):
    # 4. each user stores their login through the setup page
    setup = {email: store_login(stack, email) for email in USERS}

    # 5-6. each user's MCP client sees only their own seeded message
    tokens = {email: mcp_token(stack, email) for email in USERS}
    for email, token in tokens.items():
        assert subjects(asyncio.run(list_inbox(stack.resource, token))) == [f"for {email}"]

    # 7. alice deletes her login, and her next call names the setup page
    alice = "alice@example.test"
    page = setup[alice].follow(setup[alice].request("GET", f"{stack.base}/setup"))
    page = setup[alice].follow(
        setup[alice].request("POST", f"{stack.base}/setup/delete", data={"csrf": field(page, "csrf")})
    )
    assert "No mailbox login stored" in page.text
    result = asyncio.run(list_inbox(stack.resource, tokens[alice]))
    assert result.isError
    assert result.content[0].text.endswith(f": no mailbox set up for {alice}; open {stack.base}/setup")
    assert subjects(asyncio.run(list_inbox(stack.resource, tokens["bob@example.test"]))) == ["for bob@example.test"]

    # 8. a copy of the database plus the resource private key decrypts nothing without a token
    copy = stack.credentials_db.with_name("copy.db")
    shutil.copy(stack.credentials_db, copy)
    raw = copy.read_bytes()
    for secret in (b"alice", b"bob", b"example.test", b"pw-a", b"pw-b", b"127.0.0.1"):
        assert secret not in raw
    stolen = CredentialStore(str(copy))
    for key_material in (b64url_decode(stack.private_jwk["d"]), b64url_decode(stack.private_jwk["x"])):
        assert stolen.get(key_material) is None
    rk = jwt.decode(tokens["bob@example.test"], options={"verify_signature": False})["rk"]
    bob_key = ResourceKey.from_jwk_json(json.dumps(stack.private_jwk)).unwrap(rk)
    assert stolen.get(bob_key)["password"] == "pw-b"
