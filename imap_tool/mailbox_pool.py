"""One IMAP connection per user, opened from their stored login with the key from their token."""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Callable, Iterator

from imapclient.exceptions import LoginError
from mcp.server.fastmcp.exceptions import ToolError

from .client import ImapClient
from .connection import ImapConfig
from .credentials import CredentialDecryptError, CredentialStore, credential_id

if TYPE_CHECKING:
    from .remote_server import ImapServer

KEY_UNAVAILABLE = "mailbox key unavailable; the server's key configuration does not match the authorization server"


def _connect(config: ImapConfig) -> ImapClient:
    client = ImapClient(config)
    client.connect()
    return client


class _Mailbox:
    def __init__(self):
        self.lock = threading.Lock()
        self.client: ImapClient | None = None
        self.used = 0.0

    def disconnect(self) -> None:
        if self.client is not None:
            self.client.disconnect()
            self.client = None


class _Source:
    def __init__(self, pool: MailboxPool, mailbox: _Mailbox, key: bytes, sub: str):
        self._pool, self._mailbox, self._key, self._sub = pool, mailbox, key, sub

    def get(self) -> ImapClient:
        if self._mailbox.client is None:
            self._mailbox.client = self._pool._open(self._key, self._sub)
        return self._mailbox.client

    def reconnect(self) -> ImapClient:
        self._mailbox.disconnect()
        return self.get()


class MailboxPool:
    def __init__(
        self,
        store: CredentialStore,
        servers: list[ImapServer],
        origin: str,
        *,
        idle: float = 300,
        clock: Callable[[], float] = time.monotonic,
        connect: Callable[[ImapConfig], ImapClient] | None = None,
    ):
        self._store = store
        self._servers = {s.url: s for s in servers}
        self._origin = origin
        self._idle = idle
        self._clock = clock
        self._connect = connect or _connect
        self._lock = threading.Lock()
        self._mailboxes: dict[str, _Mailbox] = {}

    def _mailbox(self, key: bytes) -> _Mailbox:
        with self._lock:
            return self._mailboxes.setdefault(credential_id(key), _Mailbox())

    def _close_idle(self) -> None:
        cutoff = self._clock() - self._idle
        with self._lock:
            mailboxes = list(self._mailboxes.values())
        for m in mailboxes:
            if m.client is not None and m.used < cutoff and m.lock.acquire(blocking=False):
                try:
                    m.disconnect()
                finally:
                    m.lock.release()

    def _open(self, key: bytes, sub: str) -> ImapClient:
        setup = f"{self._origin}/setup"
        try:
            record = self._store.get(key)
        except CredentialDecryptError:
            raise ToolError(f"stored mailbox login cannot be decrypted; enter it again at {setup}") from None
        if record is None:
            raise ToolError(f"no mailbox set up for {sub}; open {setup}")
        login_failed = ToolError(f"mailbox login failed; update it at {setup}")
        server = self._servers.get(record["server"])
        if server is None:
            raise login_failed
        config = ImapConfig(
            host=server.host,
            port=server.port,
            username=record["username"],
            password=record.pop("password"),
            use_ssl=server.ssl,
        )
        try:
            client = self._connect(config)
        except LoginError:
            raise login_failed from None
        finally:
            config.password = ""
        return client

    @contextmanager
    def source(self, key: bytes | None, sub: str) -> Iterator[_Source]:
        if key is None:
            raise ToolError(KEY_UNAVAILABLE)
        self._close_idle()
        mailbox = self._mailbox(key)
        with mailbox.lock:
            try:
                yield _Source(self, mailbox, key, sub)
            finally:
                mailbox.used = self._clock()

    def close(self, key: bytes) -> None:
        mailbox = self._mailbox(key)
        with mailbox.lock:
            mailbox.disconnect()
