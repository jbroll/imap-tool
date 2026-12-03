"""The resource key pair and the unwrap of the `rk` token claim (JWE, ECDH-ES + A256GCM over X25519)."""

import base64
import json
import secrets

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.concatkdf import ConcatKDFHash

# RFC 7518 §4.6.2 OtherInfo: AlgorithmID "A256GCM", empty apu and apv, keydatalen 256.
_OTHER_INFO = (7).to_bytes(4) + b"A256GCM" + bytes(8) + (256).to_bytes(4)


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class ResourceKey:
    def __init__(self, private: X25519PrivateKey, kid: str):
        self._private = private
        self.kid = kid

    def __repr__(self) -> str:
        return f"ResourceKey(kid={self.kid!r})"

    @classmethod
    def from_jwk_json(cls, text: str) -> "ResourceKey":
        try:
            jwk = json.loads(text)
            if (jwk["kty"], jwk["crv"]) != ("OKP", "X25519") or not isinstance(jwk["kid"], str) or not jwk["kid"]:
                raise ValueError
            private = X25519PrivateKey.from_private_bytes(b64url_decode(jwk["d"]))
            if b64url(private.public_key().public_bytes_raw()) != jwk["x"]:
                raise ValueError
        except Exception:
            raise ValueError("not an X25519 private JWK with kid") from None
        return cls(private, jwk["kid"])

    def unwrap(self, rk: str) -> bytes:
        try:
            protected, encrypted_key, iv, ciphertext, tag = rk.split(".")
            header = json.loads(b64url_decode(protected))
            epk = header["epk"]
            if (
                encrypted_key
                or (header["alg"], header["enc"], header["kid"]) != ("ECDH-ES", "A256GCM", self.kid)
                or (epk["kty"], epk["crv"]) != ("OKP", "X25519")
            ):
                raise ValueError
            z = self._private.exchange(X25519PublicKey.from_public_bytes(b64url_decode(epk["x"])))
            cek = ConcatKDFHash(hashes.SHA256(), 32, _OTHER_INFO).derive(z)
            key = AESGCM(cek).decrypt(
                b64url_decode(iv), b64url_decode(ciphertext) + b64url_decode(tag), protected.encode("ascii")
            )
        except Exception:
            raise ValueError("rk does not unwrap") from None
        if len(key) != 32:
            raise ValueError("rk does not unwrap")
        return key


def generate_keypair() -> tuple[dict, dict]:
    private = X25519PrivateKey.generate()
    public = {
        "kty": "OKP",
        "crv": "X25519",
        "x": b64url(private.public_key().public_bytes_raw()),
        "kid": b64url(secrets.token_bytes(8)),
    }
    return {**public, "d": b64url(private.private_bytes_raw())}, public
