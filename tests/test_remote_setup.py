import base64
import hashlib
import hmac
import logging
import time
from html import escape
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from imap_tool.credentials import CredentialStore
from imap_tool.mailbox_pool import KEY_UNAVAILABLE
from imap_tool.remote_auth import ImapTokenVerifier
from imap_tool.remote_server import ImapServer, ServeConfig, build_app
from imap_tool import remote_setup
from imap_tool.remote_setup import setup_routes

from .conftest import ALLOWED, AUD, ISS, VECTOR, wrap

ORIGIN = "https://mailbox.example"
CLIENT_ID = f"{ORIGIN}/oauth/client.json"
SERVER = ImapServer("imaps://imap.example.test:993", "imap.example.test", 993, True)
OTHER = ImapServer("imaps://mail.other.test:993", "mail.other.test", 993, True)
K = b"\x07" * 32
CSP = f"default-src 'none'; style-src 'unsafe-inline'; form-action 'self' {ISS}"
PASSWORD = "a>b\"c&d;9FW<'"


def b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


CSRF = b64e(hmac.new(K, b"imap-tool setup csrf v1", hashlib.sha256).digest())


class FakePool:
    def __init__(self):
        self.closed = []

    def close(self, key):
        self.closed.append(key)


def make_cfg(tmp_path, resource_key, resource=AUD):
    return ServeConfig(
        resource=resource,
        issuer=ISS,
        allowed=",".join(ALLOWED),
        resource_key=resource_key,
        credentials_db=str(tmp_path / "credentials.db"),
        servers=[SERVER, OTHER],
        setup_client_id=CLIENT_ID,
    )


@pytest.fixture
def token(make_token):
    def make(**claims):
        return make_token(rk=wrap(K, VECTOR["resource_public_jwk"]), **claims)

    return make


@pytest.fixture
def harness(tmp_path, resource_key, cache, token):
    def build(resource=AUD, base_url=ORIGIN):
        cfg = make_cfg(tmp_path, resource_key, resource)
        h = SimpleNamespace(
            posts=[], logins=[], login_error=None, exchange=None, now=time.time(),
            store=CredentialStore(cfg.credentials_db), pool=FakePool(),
        )
        h.exchange = {"access_token": token(aud=resource), "refresh_token": "r1"}

        def http_post(url, form):
            h.posts.append((url, form))
            if isinstance(h.exchange, Exception):
                raise h.exchange
            return h.exchange

        def try_login(server, username, password):
            h.logins.append((server, username, password))
            if h.login_error:
                raise h.login_error

        verifier = ImapTokenVerifier(resource, ISS, ALLOWED, cache, resource_key)
        routes = setup_routes(
            cfg, verifier, h.store, h.pool, http_post=http_post, try_login=try_login, clock=lambda: h.now
        )
        h.client = TestClient(Starlette(routes=routes), base_url=base_url, follow_redirects=False)
        return h

    return build


@pytest.fixture
def h(harness):
    return harness()


def cookie(tok):
    return {"Cookie": f"setup={tok}"}


def start(h):
    response = h.client.get("/setup")
    return parse_qs(urlparse(response.headers["location"]).query)["state"][0]


def callback(h, state):
    h.client.cookies.clear()
    params = {"code": "c1", "state": state}
    return h.client.get("/setup/callback", params=params, headers={"Cookie": f"setup_state={state}"})


def post(h, tok, path="/setup", **form):
    data = {"csrf": CSRF, "server": SERVER.url, "username": "john@rkroll.com", "password": PASSWORD, **form}
    return h.client.post(path, data={k: v for k, v in data.items() if v is not None}, headers=cookie(tok))


def test_client_metadata(h):
    assert h.client.get("/oauth/client.json").json() == {
        "client_id": CLIENT_ID,
        "client_name": "Mailbox setup",
        "redirect_uris": [f"{ORIGIN}/setup/callback"],
        "grant_types": ["authorization_code"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }


def test_setup_without_cookie_redirects_to_authorize(h):
    response = h.client.get("/setup")
    assert response.status_code == 302
    assert response.headers["cache-control"] == "no-store"
    url = urlparse(response.headers["location"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == f"{ISS}/authorize"
    q = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert q.pop("state")
    assert len(q.pop("code_challenge")) == 43
    assert q == {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": f"{ORIGIN}/setup/callback",
        "resource": AUD,
        "scope": "mcp",
        "code_challenge_method": "S256",
        "prompt": "login",
    }


def test_callback_exchanges_code_and_sets_cookie(h, token):
    exp = int(time.time()) + 300
    h.now = exp - 250.5
    tok = token(exp=exp)
    h.exchange = {"access_token": tok, "refresh_token": "r1"}
    authorize = urlparse(h.client.get("/setup").headers["location"])
    q = {k: v[0] for k, v in parse_qs(authorize.query).items()}

    response = h.client.get("/setup/callback", params={"code": "c1", "state": q["state"]})

    assert response.status_code == 302
    assert response.headers["location"] == "/setup"
    assert response.headers["cache-control"] == "no-store"
    [(url, form)] = h.posts
    assert url == f"{ISS}/token"
    verifier = form.pop("code_verifier")
    assert b64e(hashlib.sha256(verifier.encode()).digest()) == q["code_challenge"]
    assert form == {
        "grant_type": "authorization_code",
        "code": "c1",
        "client_id": CLIENT_ID,
        "redirect_uri": f"{ORIGIN}/setup/callback",
    }
    setup_cookie = next(c for c in response.headers.get_list("set-cookie") if c.startswith("setup="))
    parts = setup_cookie.split("; ")
    assert parts[0] == f"setup={tok}"
    assert set(parts[1:]) == {"HttpOnly", "Secure", "SameSite=Strict", "Path=/setup", "Max-Age=250"}
    assert "r1" not in response.text and "r1" not in setup_cookie


def test_callback_state_is_single_use(h):
    state = start(h)
    h.client.get("/setup/callback", params={"code": "c1", "state": state})
    assert h.client.get("/setup/callback", params={"code": "c1", "state": state}).status_code == 400
    assert len(h.posts) == 1


def test_callback_unknown_state_400(h):
    start(h)
    response = h.client.get("/setup/callback", params={"code": "c1", "state": "nope"})
    assert response.status_code == 400
    assert h.posts == []


def test_callback_expired_state_400(h):
    state = start(h)
    h.now += 601
    assert h.client.get("/setup/callback", params={"code": "c1", "state": state}).status_code == 400
    assert h.posts == []


def test_prune_drops_expired_states_and_keeps_fresh_ones(h):
    old = start(h)
    h.now += 300
    fresh = start(h)
    h.now += 301
    start(h)
    assert callback(h, old).status_code == 400
    assert callback(h, fresh).status_code == 302


def test_pending_states_capped_dropping_oldest(h, monkeypatch):
    monkeypatch.setattr(remote_setup, "MAX_PENDING", 3)
    states = [start(h) for _ in range(4)]
    assert callback(h, states[0]).status_code == 400
    assert [callback(h, s).status_code for s in states[1:]] == [302, 302, 302]
    assert len(h.posts) == 3


def test_callback_from_another_browser_400(h):
    state = start(h)
    h.client.cookies.clear()
    assert h.client.get("/setup/callback", params={"code": "c1", "state": state}).status_code == 400
    assert h.posts == []


def test_token_exchange_failure_502(h):
    h.exchange = OSError("connection refused")
    state = start(h)
    response = h.client.get("/setup/callback", params={"code": "c1", "state": state})
    assert response.status_code == 502
    assert "setup=" not in response.headers.get("set-cookie", "")


def test_loopback_http_cookie_not_secure(harness):
    h = harness(resource="http://127.0.0.1:3030/mcp", base_url="http://127.0.0.1:3030")
    state = start(h)
    response = h.client.get("/setup/callback", params={"code": "c1", "state": state})
    assert response.status_code == 302
    assert h.posts[0][1]["redirect_uri"] == "http://127.0.0.1:3030/setup/callback"
    setup_cookie = next(c for c in response.headers.get_list("set-cookie") if c.startswith("setup="))
    assert "Secure" not in setup_cookie


def test_callback_disallowed_sub_403(h, token):
    h.exchange = {"access_token": token(sub="eve@example.com")}
    state = start(h)
    response = h.client.get("/setup/callback", params={"code": "c1", "state": state})
    assert response.status_code == 403
    assert "not allowed" in response.text
    assert "setup=" not in response.headers.get("set-cookie", "")


def test_page_with_cookie(h, token):
    response = h.client.get("/setup", headers=cookie(token()))
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-security-policy"] == CSP
    assert "<script" not in response.text.lower()
    assert "john@rkroll.com" in response.text
    assert f'value="{CSRF}"' in response.text
    assert SERVER.url in response.text and OTHER.url in response.text
    assert "No mailbox login stored" in response.text


@pytest.mark.parametrize("csrf", [None, "", "wrong"])
def test_post_bad_csrf_403(h, token, csrf):
    response = post(h, token(), csrf=csrf)
    assert response.status_code == 403
    assert h.logins == []
    assert h.store.get(K) is None


def test_post_unknown_server_400(h, token):
    response = post(h, token(), server="imaps://evil.example:993")
    assert response.status_code == 400
    assert h.logins == []
    assert h.store.get(K) is None


@pytest.mark.parametrize("error", [Exception("auth failed"), TimeoutError()])
def test_post_login_failure(h, token, caplog, error):
    h.login_error = error
    with caplog.at_level(logging.INFO):
        response = post(h, token())
    assert response.status_code == 200
    assert "login failed" in response.text
    assert h.store.get(K) is None
    assert h.pool.closed == []
    assert "setup=login_failed sub=john@rkroll.com" in caplog.text
    assert PASSWORD not in caplog.text


def test_post_success_stores_and_replaces(h, token, caplog):
    with caplog.at_level(logging.INFO):
        response = post(h, token())
    assert response.status_code == 303
    assert response.headers["location"] == "/setup"
    assert h.logins == [(SERVER, "john@rkroll.com", PASSWORD)]
    assert h.store.get(K) == {"server": SERVER.url, "username": "john@rkroll.com", "password": PASSWORD}
    assert h.pool.closed == [K]
    assert "setup=stored sub=john@rkroll.com" in caplog.text
    assert PASSWORD not in caplog.text

    post(h, token(), server=OTHER.url, username="other", password="pw2")
    assert h.store.get(K) == {"server": OTHER.url, "username": "other", "password": "pw2"}
    assert h.pool.closed == [K, K]
    assert "Login stored, updated" in h.client.get("/setup", headers=cookie(token())).text


def test_cookie_expiring_after_post_redirects_follow_up_to_allowed_form_action(h, token):
    form_csp = h.client.get("/setup", headers=cookie(token())).headers["content-security-policy"]
    response = post(h, token())
    assert response.status_code == 303
    follow_up = h.client.get(response.headers["location"], headers=cookie(token(exp=int(time.time()) - 60)))
    assert follow_up.status_code == 302
    url = urlparse(follow_up.headers["location"])
    assert form_csp.endswith(f"form-action 'self' {url.scheme}://{url.netloc}")


def test_expired_cookie_post_redirects_to_authorize(h, token):
    response = post(h, token(exp=int(time.time()) - 60))
    assert response.status_code == 302
    assert response.headers["location"].startswith(f"{ISS}/authorize?")
    assert h.logins == []
    assert h.store.get(K) is None


def test_delete(h, token, caplog):
    h.store.put(K, {"server": SERVER.url, "username": "u", "password": "p"})
    with caplog.at_level(logging.INFO):
        response = post(h, token(), path="/setup/delete")
    assert response.status_code == 303
    assert h.store.get(K) is None
    assert h.pool.closed == [K]
    assert "setup=deleted sub=john@rkroll.com" in caplog.text


def test_delete_bad_csrf_403(h, token):
    h.store.put(K, {"server": SERVER.url, "username": "u", "password": "p"})
    assert post(h, token(), path="/setup/delete", csrf="wrong").status_code == 403
    assert h.store.get(K) is not None


def test_token_without_key_500(h, make_token):
    response = h.client.get("/setup", headers=cookie(make_token()))
    assert response.status_code == 500
    assert escape(KEY_UNAVAILABLE) in response.text


def test_build_app_mounts_setup(tmp_path, resource_key, cache):
    app = build_app(make_cfg(tmp_path, resource_key), keys=cache, pool=FakePool()).streamable_http_app()
    with TestClient(app, base_url=ORIGIN, follow_redirects=False) as client:
        assert client.get("/oauth/client.json").json()["client_id"] == CLIENT_ID
        assert client.get("/setup").headers["location"].startswith(f"{ISS}/authorize?")
