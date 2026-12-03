import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from imap_tool.credentials import CredentialDecryptError, CredentialStore, credential_id

K1 = b"\x01" * 32
K2 = b"\x02" * 32
RECORD = {"server": "imaps://imap.example.test:993", "username": "alice@example.test", "password": "s3cret-pw"}


@pytest.fixture
def path(tmp_path):
    return str(tmp_path / "credentials.db")


@pytest.fixture
def store(path):
    return CredentialStore(path)


def test_round_trip(store):
    store.put(K1, RECORD)
    assert store.get(K1) == RECORD
    assert isinstance(store.updated_at(K1), int)


def test_other_key_gets_none(store):
    store.put(K1, RECORD)
    assert store.get(K2) is None
    assert store.updated_at(K2) is None


def test_put_replaces(store):
    store.put(K1, RECORD)
    store.put(K1, {**RECORD, "password": "new"})
    assert store.get(K1)["password"] == "new"


def test_credential_id_differs_per_key():
    assert credential_id(K1) != credential_id(K2)
    assert credential_id(K1) == credential_id(K1)


def test_db_bytes_name_no_one(store, path):
    store.put(K1, RECORD)
    raw = Path(path).read_bytes()
    for text in (b"alice", b"s3cret-pw", b"example.test"):
        assert text not in raw


def test_corrupted_ciphertext_raises(store, path):
    store.put(K1, RECORD)
    with closing(sqlite3.connect(path)) as db, db:
        (ct,) = db.execute("SELECT ciphertext FROM credentials").fetchone()
        db.execute("UPDATE credentials SET ciphertext = ?", (bytes([ct[0] ^ 1]) + ct[1:],))
    with pytest.raises(CredentialDecryptError):
        store.get(K1)


def test_delete(store):
    store.put(K1, RECORD)
    assert store.delete(K1) is True
    assert store.delete(K1) is False
    assert store.get(K1) is None
