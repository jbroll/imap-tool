"""IMAP logins encrypted at rest under each user's key K, which is never stored here."""

import hashlib
import hmac
import json
import os
import sqlite3
import time
from contextlib import closing

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .resource_key import b64url


class CredentialDecryptError(Exception):
    pass


def credential_id(key: bytes) -> str:
    return b64url(hmac.new(key, b"imap-tool credential id v1", hashlib.sha256).digest())


def _aead(key: bytes) -> AESGCM:
    return AESGCM(HKDF(hashes.SHA256(), 32, salt=b"imap-tool credential v1", info=b"").derive(key))


class CredentialStore:
    def __init__(self, path: str):
        self._path = path
        with self._db() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS credentials(id TEXT PRIMARY KEY, nonce BLOB NOT NULL,"
                " ciphertext BLOB NOT NULL, updated_at INTEGER NOT NULL)"
            )

    def _db(self) -> closing[sqlite3.Connection]:
        return closing(sqlite3.connect(self._path, isolation_level=None))

    def get(self, key: bytes) -> dict | None:
        row_id = credential_id(key)
        with self._db() as db:
            row = db.execute("SELECT nonce, ciphertext FROM credentials WHERE id = ?", (row_id,)).fetchone()
        if row is None:
            return None
        try:
            return json.loads(_aead(key).decrypt(row[0], row[1], row_id.encode()))
        except Exception:
            raise CredentialDecryptError("stored credential cannot be decrypted") from None

    def put(self, key: bytes, record: dict) -> None:
        row_id = credential_id(key)
        nonce = os.urandom(12)
        ciphertext = _aead(key).encrypt(nonce, json.dumps(record).encode(), row_id.encode())
        with self._db() as db:
            db.execute(
                "INSERT OR REPLACE INTO credentials VALUES (?, ?, ?, ?)", (row_id, nonce, ciphertext, int(time.time()))
            )

    def delete(self, key: bytes) -> bool:
        with self._db() as db:
            return db.execute("DELETE FROM credentials WHERE id = ?", (credential_id(key),)).rowcount > 0

    def updated_at(self, key: bytes) -> int | None:
        with self._db() as db:
            row = db.execute("SELECT updated_at FROM credentials WHERE id = ?", (credential_id(key),)).fetchone()
        return row[0] if row else None
