import json

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from jwt.algorithms import OKPAlgorithm

from imap_tool.resource_key import ResourceKey, generate_keypair

from .conftest import VECTOR, b64d, b64e, wrap


def test_vector_unwraps_to_k(resource_key):
    assert resource_key.kid == VECTOR["resource_private_jwk"]["kid"]
    assert resource_key.unwrap(VECTOR["rk"]) == b64d(VECTOR["K"])


def test_foreign_kid_rejected(resource_key):
    other = {**VECTOR["resource_public_jwk"], "kid": "someone-else"}
    with pytest.raises(ValueError):
        resource_key.unwrap(wrap(b"k" * 32, other))


def test_flipped_tag_byte_rejected(resource_key):
    head, tag = VECTOR["rk"].rsplit(".", 1)
    raw = bytearray(b64d(tag))
    raw[0] ^= 1
    with pytest.raises(ValueError):
        resource_key.unwrap(f"{head}.{b64e(bytes(raw))}")


def test_plaintext_not_32_bytes_rejected(resource_key):
    with pytest.raises(ValueError):
        resource_key.unwrap(wrap(b"k" * 31, VECTOR["resource_public_jwk"]))


@pytest.mark.parametrize("rk", ["", "a.b.c", "x" * 40, VECTOR["rk"].replace("..", ".AAAA.", 1)])
def test_garbage_rk_rejected(resource_key, rk):
    with pytest.raises(ValueError):
        resource_key.unwrap(rk)


def test_from_jwk_json_rejects_ed25519():
    jwk = {**OKPAlgorithm.to_jwk(Ed25519PrivateKey.generate(), as_dict=True), "kid": "k"}
    with pytest.raises(ValueError):
        ResourceKey.from_jwk_json(json.dumps(jwk))


@pytest.mark.parametrize("text", [
    "not json",
    "[]",
    json.dumps(VECTOR["resource_public_jwk"]),
    json.dumps({**VECTOR["resource_private_jwk"], "kid": ""}),
    json.dumps({k: v for k, v in VECTOR["resource_private_jwk"].items() if k != "kid"}),
])
def test_from_jwk_json_rejects_garbage(text):
    with pytest.raises(ValueError):
        ResourceKey.from_jwk_json(text)


def test_repr_has_no_private_key(resource_key):
    assert VECTOR["resource_private_jwk"]["d"] not in repr(resource_key)


def test_generate_keypair_halves_match():
    private, public = generate_keypair()
    assert private["kid"] == public["kid"]
    assert "d" not in public
    key = ResourceKey.from_jwk_json(json.dumps(private))
    assert key.unwrap(wrap(b"\x07" * 32, public)) == b"\x07" * 32
