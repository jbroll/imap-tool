"""IMAP IDLE listener for event-driven email watching."""

import asyncio
import concurrent.futures
import json
import logging
import signal
import threading

from .client import ImapClient
from .connection import ImapConfig

logger = logging.getLogger("imap-tool")


class ImapWatcher:
    """Watch IMAP folders for new emails using IDLE, emitting JSON events to stdout.

    Events are newline-delimited JSON objects (NDJSON), making them easy to
    consume from shell pipelines, agent frameworks, or any line-oriented reader.
    """

    INITIAL_RETRY_DELAY = 5
    MAX_RETRY_DELAY = 300
    BACKOFF_MULTIPLIER = 2

    def __init__(self, config: ImapConfig, folders: list[str], full: bool = False):
        self.config = config
        self.folders = folders
        self.full = full
        self._running = False
        self._last_uids: dict[str, int] = {}
        self._emit_lock = threading.Lock()

    def _emit(self, event: dict) -> None:
        """Write a JSON event to stdout (thread-safe)."""
        line = json.dumps(event, default=str)
        with self._emit_lock:
            print(line, flush=True)

    def _backoff(self, attempt: int) -> float:
        delay = self.INITIAL_RETRY_DELAY * (self.BACKOFF_MULTIPLIER ** attempt)
        return min(delay, self.MAX_RETRY_DELAY)

    async def watch(self) -> None:
        """Start watching all configured folders concurrently."""
        self._running = True
        self._emit({
            "event": "started",
            "folders": self.folders,
        })

        loop = asyncio.get_event_loop()
        tasks = [asyncio.ensure_future(self._watch_folder(f)) for f in self.folders]

        def _handle_signal():
            self.stop()
            for t in tasks:
                t.cancel()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, _handle_signal)
            except NotImplementedError:
                pass  # Windows doesn't support add_signal_handler

        try:
            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            pass
        finally:
            self._emit({"event": "stopped"})

    async def _watch_folder(self, folder: str) -> None:
        attempt = 0

        while self._running:
            client = ImapClient(self.config)
            try:
                await self._idle_loop(client, folder)
                break
            except Exception as e:
                client.disconnect()
                if not self._running:
                    break

                delay = self._backoff(attempt)
                self._emit({
                    "event": "error",
                    "folder": folder,
                    "error": f"{type(e).__name__}: {str(e)[:200]}",
                    "retry_in": delay,
                    "attempt": attempt + 1,
                })
                await asyncio.sleep(delay)
                attempt += 1

    async def _idle_loop(self, client: ImapClient, folder: str) -> None:
        def run():
            client.connect()
            self._emit({
                "event": "connected",
                "folder": folder,
                "host": self.config.host,
            })
            try:
                uids = client.fetch_uids(folder, limit=1)
                self._last_uids[folder] = uids[-1] if uids else 0
                # Select folder once; idle_check reuses the selected state
                client.select_folder(folder)

                while self._running:
                    responses = client.idle_check(timeout=30)
                    for response in responses:
                        if len(response) >= 2 and response[1] == b"EXISTS":
                            new_uids = client.get_new_uids_since(
                                folder, self._last_uids.get(folder, 0)
                            )
                            for uid in new_uids:
                                self._emit_new_email(client, folder, uid)
                                self._last_uids[folder] = uid
            finally:
                client.disconnect()

        loop = asyncio.get_event_loop()
        executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix=f"idle-{folder}",
        )
        try:
            await loop.run_in_executor(executor, run)
        finally:
            executor.shutdown(wait=False)

    def _emit_new_email(self, client: ImapClient, folder: str, uid: int) -> None:
        """Emit a new_email event, optionally with full parsed content."""
        if self.full:
            email_data = client.fetch_email(uid, folder)
            if email_data:
                self._emit({
                    "event": "new_email",
                    **email_data,
                })
                return

        # Headers-only mode (default) — lighter weight
        client.select_folder(folder)
        messages = client.raw.fetch(
            [uid],
            ["BODY.PEEK[HEADER.FIELDS (SUBJECT FROM DATE MESSAGE-ID TO)]"],
        )
        if uid not in messages:
            return

        import email as email_mod
        header_bytes = messages[uid].get(
            b"BODY[HEADER.FIELDS (SUBJECT FROM DATE MESSAGE-ID TO)]", b""
        )
        from .email_utils import decode_mime_header
        msg = email_mod.message_from_bytes(header_bytes)

        self._emit({
            "event": "new_email",
            "uid": uid,
            "folder": folder,
            "message_id": msg.get("Message-ID", ""),
            "subject": decode_mime_header(msg.get("Subject")),
            "from": decode_mime_header(msg.get("From")),
            "to": decode_mime_header(msg.get("To")),
            "date": msg.get("Date", ""),
        })

    def stop(self) -> None:
        self._running = False
