import base64
import json
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from jwt.algorithms import OKPAlgorithm

from imap_tool.remote_auth import JwksCache

ISS = "https://auth.example"
AUD = "https://mailbox.example/mcp"
ALLOWED = frozenset({"john@rkroll.com"})


def raw_token(header):
    """A token built by hand, for headers PyJWT refuses to encode."""
    def b64(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{b64(header)}.{b64({'iss': ISS, 'aud': AUD, 'sub': 'john@rkroll.com'})}.c2ln"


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
