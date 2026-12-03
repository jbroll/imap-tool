import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from jwt.algorithms import OKPAlgorithm
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from imap_tool import remote_auth
from imap_tool.remote_auth import (
    AuthError,
    ImapTokenVerifier,
    JwksCache,
    parse_allowed,
    user_check_endpoint,
    verify_jwt,
)

ISS = "https://auth.example"
AUD = "https://mailbox.example/mcp"
ALLOWED = frozenset({"john@rkroll.com"})


def jwk(private, kid):
    return {**OKPAlgorithm.to_jwk(private.public_key(), as_dict=True), "kid": kid}


@pytest.fixture
def key():
    return Ed25519PrivateKey.generate()


@pytest.fixture
def fetches():
    return []


@pytest.fixture
def cache(key, fetches):
    def fetch(url):
        fetches.append(url)
        return {"keys": [jwk(key, "k1")]}

    return JwksCache(ISS, fetch)


@pytest.fixture
def make_token(key):
    def make(typ="at+jwt", kid="k1", signer=None, algorithm="EdDSA", **overrides):
        claims = {
            "iss": ISS,
            "aud": AUD,
            "sub": "john@rkroll.com",
            "client_id": "c1",
            "scope": "mcp",
            "exp": int(time.time()) + 300,
            **overrides,
        }
        return jwt.encode(claims, signer or key, algorithm=algorithm, headers={"typ": typ, "kid": kid})

    return make


def verify(token, cache, typ="at+jwt", now=None):
    return verify_jwt(token, typ, resource=AUD, issuer=ISS, keys=cache, now=now)


def test_valid_access_token_returns_claims(make_token, cache, fetches):
    claims = verify(make_token(), cache)
    assert claims["sub"] == "john@rkroll.com"
    assert fetches == [f"{ISS}/jwks.json"]


def test_rejects_wrong_alg(make_token, cache):
    with pytest.raises(AuthError):
        verify(make_token(signer="secret" * 8, algorithm="HS256"), cache)


def test_rejects_user_check_typ_as_access(make_token, cache):
    with pytest.raises(AuthError):
        verify(make_token(typ="user-check+jwt"), cache)


def test_rejects_bad_signature(make_token, cache):
    with pytest.raises(AuthError):
        verify(make_token(signer=Ed25519PrivateKey.generate()), cache)


def test_rejects_wrong_iss(make_token, cache):
    with pytest.raises(AuthError):
        verify(make_token(iss="https://evil.example"), cache)


def test_rejects_aud_list(make_token, cache):
    with pytest.raises(AuthError):
        verify(make_token(aud=[AUD]), cache)


def test_rejects_aud_mismatch(make_token, cache):
    with pytest.raises(AuthError):
        verify(make_token(aud="https://other.example/mcp"), cache)


def test_rejects_expired(make_token, cache):
    now = time.time()
    with pytest.raises(AuthError):
        verify(make_token(exp=int(now) - 31), cache, now=int(now))


def test_accepts_within_skew(make_token, cache):
    now = int(time.time())
    assert verify(make_token(exp=now - 29), cache, now=now)["exp"] == now - 29


def test_unknown_kid_refetches_once_per_30s(make_token, cache, fetches, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(remote_auth.time, "monotonic", lambda: clock[0])
    for step in (0, 1, 1):
        clock[0] += step
        with pytest.raises(AuthError):
            verify(make_token(kid="k2"), cache)
    assert len(fetches) == 2
    clock[0] += 30
    with pytest.raises(AuthError):
        verify(make_token(kid="k2"), cache)
    assert len(fetches) == 3


def test_jwks_cached_for_600s(make_token, cache, fetches, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(remote_auth.time, "monotonic", lambda: clock[0])
    verify(make_token(), cache)
    clock[0] += 600
    verify(make_token(), cache)
    assert len(fetches) == 1
    clock[0] += 1
    verify(make_token(), cache)
    assert len(fetches) == 2


def test_jwks_fetch_failure_raises_auth_error(make_token):
    def fetch(url):
        raise OSError("down")

    with pytest.raises(AuthError):
        verify(make_token(), JwksCache(ISS, fetch))


def test_parse_allowed_trims_and_lowercases():
    assert parse_allowed(" John@rkroll.com ,,b@x ") == {"john@rkroll.com", "b@x"}


@pytest.mark.asyncio
async def test_verifier_rejects_sub_not_allowed(make_token, cache):
    verifier = ImapTokenVerifier(AUD, ISS, ALLOWED, cache)
    assert await verifier.verify_token(make_token(sub="eve@x")) is None


@pytest.mark.asyncio
async def test_verifier_rejects_bad_token(make_token, cache):
    verifier = ImapTokenVerifier(AUD, ISS, ALLOWED, cache)
    assert await verifier.verify_token(make_token(iss="https://evil.example")) is None


@pytest.mark.asyncio
async def test_verifier_returns_scopes(make_token, cache):
    verifier = ImapTokenVerifier(AUD, ISS, ALLOWED, cache)
    token = make_token(sub="John@RKRoll.com", scope="mcp extra")
    access = await verifier.verify_token(token)
    assert access.token == token
    assert access.client_id == "c1"
    assert access.scopes == ["mcp", "extra"]
    assert access.resource == AUD
    assert isinstance(access.expires_at, int)


@pytest.fixture
def client(cache):
    handler = user_check_endpoint(AUD, ISS, ALLOWED, cache)
    app = Starlette(routes=[Route("/check", handler, methods=["GET", "POST"])])
    return TestClient(app)


def check(client, token):
    return client.get("/check", headers={"Authorization": f"Bearer {token}"})


def test_user_check_allowed(client, make_token):
    r = check(client, make_token(typ="user-check+jwt"))
    assert (r.status_code, r.json()) == (200, {"allowed": True})
    assert r.headers["cache-control"] == "no-store"


def test_user_check_not_allowed(client, make_token):
    r = check(client, make_token(typ="user-check+jwt", sub="eve@x"))
    assert (r.status_code, r.json()) == (200, {"allowed": False})
    assert r.headers["cache-control"] == "no-store"


def test_user_check_rejects_access_token(client, make_token):
    r = check(client, make_token())
    assert r.status_code == 401
    assert r.headers["cache-control"] == "no-store"


def test_user_check_rejects_missing_token(client):
    r = client.get("/check")
    assert r.status_code == 401
    assert r.headers["cache-control"] == "no-store"


def test_user_check_post_is_405(client, make_token):
    r = client.post("/check", headers={"Authorization": f"Bearer {make_token(typ='user-check+jwt')}"})
    assert r.status_code == 405
    assert r.headers["allow"] == "GET"
