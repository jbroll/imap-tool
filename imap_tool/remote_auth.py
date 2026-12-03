"""OAuth access-token and user-check verification, ported from simple-oauth/kit/resource-server.js."""

import re
import threading
import time
from functools import partial
from typing import Awaitable, Callable

import anyio.to_thread
import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from mcp.server.auth.provider import AccessToken, TokenVerifier
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .resource_key import ResourceKey

CACHE_SECONDS = 600
REFETCH_SECONDS = 30
CLOCK_SKEW = 30


class AuthError(Exception):
    pass


def _http_fetch(url: str) -> dict:
    response = httpx.get(url, timeout=5)
    response.raise_for_status()
    return response.json()


class JwksCache:
    def __init__(self, issuer: str, fetch: Callable[[str], dict] | None = None):
        self._url = f"{issuer}/jwks.json"
        self._fetch = fetch or _http_fetch
        self._keys: dict | None = None
        self._fetched_at = 0.0
        self._refetched_at = float("-inf")
        self._lock = threading.Lock()

    def _load(self) -> dict:
        try:
            return {jwk["kid"]: jwt.PyJWK(jwk).key for jwk in self._fetch(self._url)["keys"]}
        except Exception as e:
            raise AuthError("jwks fetch failed") from e

    def key(self, kid: str) -> Ed25519PublicKey:
        with self._lock:
            t = time.monotonic()
            if self._keys is None or t - self._fetched_at > CACHE_SECONDS:
                self._keys = self._load()
                self._fetched_at = t
            elif kid not in self._keys and t - self._refetched_at >= REFETCH_SECONDS:
                self._refetched_at = t
                self._keys = self._load()
                self._fetched_at = t
            if kid not in self._keys:
                raise AuthError("unknown kid")
            return self._keys[kid]


def verify_jwt(
    token: str, typ: str, *, resource: str, issuer: str, keys: JwksCache, now: float | None = None
) -> dict:
    try:
        header = jwt.get_unverified_header(token)
        kid = header.get("kid")
        if header.get("alg") != "EdDSA" or header.get("typ") != typ or not isinstance(kid, str):
            raise AuthError("bad header")
        # iss, aud and exp are checked below to match the kit; it ignores iat and nbf.
        claims = jwt.decode(
            token,
            keys.key(kid),
            algorithms=["EdDSA"],
            options={
                "verify_aud": False,
                "verify_exp": False,
                "verify_iss": False,
                "verify_iat": False,
                "verify_nbf": False,
            },
        )
    except jwt.PyJWTError as e:
        raise AuthError("bad token") from e
    if claims.get("iss") != issuer:
        raise AuthError("bad iss")
    aud = claims.get("aud")
    if not isinstance(aud, str) or aud != resource:
        raise AuthError("bad aud")
    exp = claims.get("exp")
    now = time.time() if now is None else now
    if isinstance(exp, bool) or not isinstance(exp, (int, float)) or exp <= now - CLOCK_SKEW:
        raise AuthError("expired")
    return claims


def parse_allowed(value: str) -> frozenset[str]:
    return frozenset(s for s in (part.strip().lower() for part in value.split(",")) if s)


async def _verify(token: str, typ: str, resource: str, issuer: str, keys: JwksCache) -> dict:
    return await anyio.to_thread.run_sync(
        partial(verify_jwt, token, typ, resource=resource, issuer=issuer, keys=keys)
    )


class ImapAccessToken(AccessToken):
    sub: str
    key: bytes | None = Field(default=None, repr=False, exclude=True)


class ImapTokenVerifier(TokenVerifier):
    def __init__(
        self, resource: str, issuer: str, allowed: frozenset[str], keys: JwksCache, resource_key: ResourceKey
    ):
        self.resource = resource
        self.issuer = issuer
        self.allowed = allowed
        self.keys = keys
        self.resource_key = resource_key

    def _unwrap(self, rk: object) -> bytes | None:
        # A token without a usable rk still verifies; the tools then report the key problem.
        try:
            return self.resource_key.unwrap(rk) if isinstance(rk, str) else None
        except ValueError:
            return None

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            claims = await _verify(token, "at+jwt", self.resource, self.issuer, self.keys)
            if claims["sub"].lower() not in self.allowed:
                return None
            return ImapAccessToken(
                sub=claims["sub"],
                token=token,
                client_id=claims["client_id"],
                scopes=claims.get("scope", "").split(),
                expires_at=claims["exp"],
                resource=self.resource,
                key=self._unwrap(claims.get("rk")),
            )
        except (AuthError, KeyError, AttributeError, ValueError):
            return None


def user_check_endpoint(
    resource: str, issuer: str, allowed: frozenset[str], keys: JwksCache
) -> Callable[[Request], Awaitable[Response]]:
    async def endpoint(request: Request) -> Response:
        if request.method != "GET":
            return Response(status_code=405, headers={"Allow": "GET"})
        bearer = re.fullmatch(r"Bearer (\S+)", request.headers.get("authorization", ""), re.IGNORECASE)
        try:
            claims = await _verify(bearer[1] if bearer else "", "user-check+jwt", resource, issuer, keys)
        except AuthError:
            return Response(status_code=401, headers={"Cache-Control": "no-store"})
        is_allowed = isinstance(claims.get("sub"), str) and claims["sub"].lower() in allowed
        return JSONResponse({"allowed": is_allowed}, headers={"Cache-Control": "no-store"})

    return endpoint
