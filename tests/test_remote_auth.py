import time

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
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

from .conftest import ALLOWED, AUD, ISS, VECTOR, b64d, b64e, jwk, raw_token, wrap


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


def test_jwks_outage_recovers_on_next_verify(make_token, key):
    answers = [OSError("down"), {"keys": [jwk(key, "k1")]}]

    def fetch(url):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    cache = JwksCache(ISS, fetch)
    with pytest.raises(AuthError):
        verify(make_token(), cache)
    assert verify(make_token(), cache)["sub"] == "john@rkroll.com"


@pytest.mark.parametrize("header", [
    {"alg": "EdDSA", "typ": "at+jwt", "kid": ["x"]},
    {"alg": "EdDSA", "typ": "at+jwt", "kid": {}},
    {"alg": "EdDSA", "typ": "at+jwt"},
])
def test_rejects_non_string_or_missing_kid(cache, header):
    with pytest.raises(AuthError):
        verify(raw_token(header), cache)


def test_parse_allowed_trims_and_lowercases():
    assert parse_allowed(" John@rkroll.com ,,b@x ") == {"john@rkroll.com", "b@x"}


@pytest.mark.asyncio
async def test_verifier_rejects_sub_not_allowed(make_token, cache, resource_key):
    verifier = ImapTokenVerifier(AUD, ISS, ALLOWED, cache, resource_key)
    assert await verifier.verify_token(make_token(sub="eve@x")) is None


@pytest.mark.asyncio
async def test_verifier_rejects_bad_token(make_token, cache, resource_key):
    verifier = ImapTokenVerifier(AUD, ISS, ALLOWED, cache, resource_key)
    assert await verifier.verify_token(make_token(iss="https://evil.example")) is None


@pytest.mark.asyncio
async def test_verifier_returns_scopes(make_token, cache, resource_key):
    verifier = ImapTokenVerifier(AUD, ISS, ALLOWED, cache, resource_key)
    token = make_token(sub="John@RKRoll.com", scope="mcp extra")
    access = await verifier.verify_token(token)
    assert access.token == token
    assert access.sub == "John@RKRoll.com"
    assert access.client_id == "c1"
    assert access.scopes == ["mcp", "extra"]
    assert access.resource == AUD
    assert isinstance(access.expires_at, int)


@pytest.mark.asyncio
async def test_verifier_unwraps_rk(make_token, cache, resource_key):
    verifier = ImapTokenVerifier(AUD, ISS, ALLOWED, cache, resource_key)
    access = await verifier.verify_token(make_token(rk=VECTOR["rk"]))
    assert access.key == b64d(VECTOR["K"])
    assert VECTOR["K"] not in repr(access) and "key" not in access.model_dump()


def _flip_tag(rk):
    head, tag = rk.rsplit(".", 1)
    raw = bytearray(b64d(tag))
    raw[0] ^= 1
    return f"{head}.{b64e(bytes(raw))}"


@pytest.mark.asyncio
@pytest.mark.parametrize("claims", [
    {},
    {"rk": wrap(b"k" * 32, {**VECTOR["resource_public_jwk"], "kid": "other"})},
    {"rk": _flip_tag(VECTOR["rk"])},
    {"rk": 42},
])
async def test_verifier_accepts_token_without_usable_rk(make_token, cache, resource_key, claims):
    verifier = ImapTokenVerifier(AUD, ISS, ALLOWED, cache, resource_key)
    access = await verifier.verify_token(make_token(**claims))
    assert access is not None and access.key is None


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


def test_user_check_non_string_kid_is_401(client):
    r = check(client, raw_token({"alg": "EdDSA", "typ": "user-check+jwt", "kid": {}}))
    assert r.status_code == 401


def test_user_check_post_is_405(client, make_token):
    r = client.post("/check", headers={"Authorization": f"Bearer {make_token(typ='user-check+jwt')}"})
    assert r.status_code == 405
    assert r.headers["allow"] == "GET"
