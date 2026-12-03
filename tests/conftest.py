import base64
import json
import os
import time
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.concatkdf import ConcatKDFHash
from jwt.algorithms import OKPAlgorithm

from imap_tool.remote_auth import JwksCache
from imap_tool.resource_key import ResourceKey

ISS = "https://auth.example"
AUD = "https://mailbox.example/mcp"
ALLOWED = frozenset({"john@rkroll.com"})
VECTOR = json.loads((Path(__file__).parent / "fixtures" / "resource-key-vector.json").read_text())


def b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def wrap(plaintext: bytes, public_jwk: dict) -> str:
    """An `rk` JWE built independently of imap_tool.resource_key."""
    eph = X25519PrivateKey.generate()
    z = eph.exchange(X25519PublicKey.from_public_bytes(b64d(public_jwk["x"])))
    header = b64e(json.dumps({
        "alg": "ECDH-ES", "enc": "A256GCM", "kid": public_jwk["kid"],
        "epk": {"kty": "OKP", "crv": "X25519", "x": b64e(eph.public_key().public_bytes_raw())},
    }).encode())
    other = len(b"A256GCM").to_bytes(4, "big") + b"A256GCM" + bytes(8) + (256).to_bytes(4, "big")
    cek = ConcatKDFHash(hashes.SHA256(), 32, other).derive(z)
    iv = os.urandom(12)
    sealed = AESGCM(cek).encrypt(iv, plaintext, header.encode())
    return f"{header}..{b64e(iv)}.{b64e(sealed[:-16])}.{b64e(sealed[-16:])}"


@pytest.fixture
def resource_key():
    return ResourceKey.from_jwk_json(json.dumps(VECTOR["resource_private_jwk"]))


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
