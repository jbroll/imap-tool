import sqlite3
import threading
import time
from contextlib import closing

import pytest
from imapclient.exceptions import LoginError
from mcp.server.fastmcp.exceptions import ToolError

from imap_tool.credentials import CredentialStore
from imap_tool.mailbox_pool import MailboxPool
from imap_tool.remote_server import ImapServer

ORIGIN = "https://mailbox.example"
SERVER = ImapServer("imaps://imap.example.test:993", "imap.example.test", 993, True)
K1 = b"\x01" * 32
K2 = b"\x02" * 32


class Fake:
    def __init__(self, config):
        self.config = config
        self.username = config.username
        self.connected = True

    def disconnect(self):
        self.connected = False


@pytest.fixture
def store(tmp_path):
    s = CredentialStore(str(tmp_path / "c.db"))
    s.put(K1, {"server": SERVER.url, "username": "alice@example.test", "password": "pw-a"})
    s.put(K2, {"server": SERVER.url, "username": "bob@example.test", "password": "pw-b"})
    return s


@pytest.fixture
def connects():
    return []


@pytest.fixture
def clock():
    return [1000.0]


@pytest.fixture
def pool(store, connects, clock):
    def connect(config):
        assert config.password
        client = Fake(config)
        connects.append(client)
        return client

    return MailboxPool(store, [SERVER], ORIGIN, clock=lambda: clock[0], connect=connect)


def get(pool, key, sub="alice@example.test"):
    with pool.source(key, sub) as src:
        return src.get()


def error(pool, key, sub="alice@example.test"):
    with pytest.raises(ToolError) as exc:
        get(pool, key, sub)
    return str(exc.value)


def test_no_key(pool):
    assert error(pool, None) == \
        "mailbox key unavailable; the server's key configuration does not match the authorization server"


def test_no_row(pool):
    assert error(pool, b"\x03" * 32) == "no mailbox set up for alice@example.test; open https://mailbox.example/setup"


def test_decrypt_failure(pool, store, tmp_path):
    with closing(sqlite3.connect(str(tmp_path / "c.db"))) as db, db:
        db.execute("UPDATE credentials SET ciphertext = zeroblob(40)")
    assert error(pool, K1) == "stored mailbox login cannot be decrypted; enter it again at https://mailbox.example/setup"


def test_login_failure(store):
    def connect(config):
        raise LoginError("bad pw")

    pool = MailboxPool(store, [SERVER], ORIGIN, connect=connect)
    assert error(pool, K1) == "mailbox login failed; update it at https://mailbox.example/setup"


def test_unknown_server_never_connects(store, connects):
    pool = MailboxPool(store, [ImapServer("imaps://other.test:993", "other.test", 993, True)], ORIGIN,
                       connect=lambda c: connects.append(c))
    assert error(pool, K1) == "mailbox login failed; update it at https://mailbox.example/setup"
    assert connects == []


def test_password_dropped_after_connect(pool):
    client = get(pool, K1)
    assert client.config.password == ""
    assert (client.config.host, client.config.port, client.config.use_ssl) == ("imap.example.test", 993, True)


def test_two_keys_two_connections_same_key_reuses(pool, connects):
    a, b, a2 = get(pool, K1), get(pool, K2), get(pool, K1)
    assert (a.username, b.username) == ("alice@example.test", "bob@example.test")
    assert a2 is a
    assert len(connects) == 2


def test_reconnect_rereads_row(pool, connects):
    with pool.source(K1, "alice@example.test") as src:
        first = src.get()
        second = src.reconnect()
    assert not first.connected
    assert second is not first and second.username == "alice@example.test"
    assert len(connects) == 2


def test_same_key_serial_other_key_parallel(pool):
    spans = []

    def work(key):
        with pool.source(key, "x") as src:
            src.get()
            start = time.monotonic()
            time.sleep(0.05)
            spans.append((key, start, time.monotonic()))

    threads = [threading.Thread(target=work, args=(k,)) for k in (K1, K1, K2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    (s1, e1), (s2, e2) = [(s, e) for k, s, e in spans if k == K1]
    assert e1 <= s2 or e2 <= s1
    (s3, e3) = next((s, e) for k, s, e in spans if k == K2)
    assert any(s3 < e and s < e3 for _, s, e in spans if _ == K1)


def test_idle_connection_closed_on_next_request(pool, clock, connects):
    a = get(pool, K1)
    clock[0] += 300
    get(pool, K2)
    assert a.connected
    clock[0] += 1
    get(pool, K2)
    assert not a.connected
    assert get(pool, K1) is not a


def test_close_disconnects(pool):
    a = get(pool, K1)
    pool.close(K1)
    assert not a.connected
    assert get(pool, K1) is not a
