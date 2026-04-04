"""IMAP client — synchronous operations wrapper around IMAPClient."""

import contextlib
import email
import re
import ssl

from imapclient import IMAPClient

from .connection import ImapConfig
from .email_utils import decode_mime_header, parse_email


def _validate_folder(folder: str) -> str:
    """Reject folder names with control characters to prevent IMAP injection."""
    if any(c in folder for c in ('\r', '\n', '\x00')):
        raise ValueError(f"Invalid folder name: contains control characters")
    return folder


class ImapClient:
    """Synchronous IMAP operations client.

    Use as a context manager or call connect()/disconnect() manually.
    """

    def __init__(self, config: ImapConfig):
        self.config = config
        self._client: IMAPClient | None = None

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *exc):
        self.disconnect()

    def connect(self) -> None:
        ssl_context = None
        if self.config.use_ssl:
            ssl_context = ssl.create_default_context()
            ssl_context.minimum_version = ssl.TLSVersion.TLSv1_2
        self._client = IMAPClient(
            self.config.host,
            port=self.config.port,
            ssl=self.config.use_ssl,
            ssl_context=ssl_context,
            timeout=self.config.timeout,
        )
        self._client.login(self.config.username, self.config.password)

    def disconnect(self) -> None:
        if self._client:
            with contextlib.suppress(Exception):
                self._client.logout()
            self._client = None

    @property
    def raw(self) -> IMAPClient:
        """Access the underlying IMAPClient for advanced operations."""
        if self._client is None:
            raise RuntimeError("Not connected")
        return self._client

    # --- Folder operations ---

    def list_folders(self) -> list[str]:
        """List all folders on the server."""
        folders = self.raw.list_folders()
        return [folder[2] for folder in folders]

    def select_folder(self, folder: str) -> dict:
        _validate_folder(folder)
        return self.raw.select_folder(folder)

    def folder_exists(self, folder: str) -> bool:
        _validate_folder(folder)
        try:
            self.raw.folder_status(folder, [b"MESSAGES"])
            return True
        except Exception:
            return False

    def create_folder(self, folder: str) -> bool:
        """Create a folder. Returns True if created, False if it already exists."""
        _validate_folder(folder)
        if self.folder_exists(folder):
            return False
        self.raw.create_folder(folder)
        return True

    def delete_folder(self, folder: str) -> bool:
        """Delete a folder. Returns True if deleted, False if it didn't exist."""
        _validate_folder(folder)
        if not self.folder_exists(folder):
            return False
        self.raw.delete_folder(folder)
        return True

    def ensure_folder(self, folder: str) -> None:
        """Create a folder if it doesn't exist."""
        _validate_folder(folder)
        if not self.folder_exists(folder):
            self.raw.create_folder(folder)

    def folder_status(self, folder: str) -> dict:
        """Get folder status (messages, recent, unseen)."""
        _validate_folder(folder)
        status = self.raw.folder_status(folder, ["MESSAGES", "RECENT", "UNSEEN"])
        return {
            "folder": folder,
            "messages": status.get(b"MESSAGES", 0),
            "recent": status.get(b"RECENT", 0),
            "unseen": status.get(b"UNSEEN", 0),
        }

    # --- Email listing ---

    MAX_FETCH_LIMIT = 1000

    def fetch_uids(self, folder: str, limit: int | None = None) -> list[int]:
        """Fetch UIDs of messages in a folder (most recent last)."""
        self.select_folder(folder)
        uids = self.raw.search(["ALL"])
        if limit and uids:
            uids = uids[-limit:]
        return list(uids)

    def fetch_headers(self, folder: str, limit: int = 50) -> list[dict]:
        """Fetch email headers (subject, from, date, uid) for listing."""
        limit = min(limit, self.MAX_FETCH_LIMIT)
        uids = self.fetch_uids(folder, limit=limit)
        if not uids:
            return []

        messages = self.raw.fetch(
            uids,
            ["BODY.PEEK[HEADER.FIELDS (SUBJECT FROM DATE MESSAGE-ID TO)]", "FLAGS"],
        )

        results = []
        for uid in uids:
            if uid not in messages:
                continue
            data = messages[uid]
            header_bytes = data.get(
                b"BODY[HEADER.FIELDS (SUBJECT FROM DATE MESSAGE-ID TO)]", b""
            )
            flags = data.get(b"FLAGS", ())
            msg = email.message_from_bytes(header_bytes)

            results.append({
                "uid": uid,
                "message_id": msg.get("Message-ID", ""),
                "subject": decode_mime_header(msg.get("Subject")),
                "from": decode_mime_header(msg.get("From")),
                "to": decode_mime_header(msg.get("To")),
                "date": msg.get("Date", ""),
                "flags": [f.decode() if isinstance(f, bytes) else str(f) for f in flags],
            })

        return results

    # --- Email reading ---

    def fetch_email(self, uid: int, folder: str) -> dict | None:
        """Fetch and parse a single email by UID. Uses BODY.PEEK[] (non-destructive)."""
        self.select_folder(folder)
        messages = self.raw.fetch([uid], ["BODY.PEEK[]", "FLAGS"])
        if uid not in messages:
            return None

        raw = messages[uid][b"BODY[]"]
        flags = messages[uid].get(b"FLAGS", ())
        result = parse_email(raw, folder, uid)
        result["flags"] = [f.decode() if isinstance(f, bytes) else str(f) for f in flags]
        return result

    def fetch_raw(self, uid: int, folder: str) -> bytes | None:
        """Fetch raw RFC822 bytes by UID."""
        self.select_folder(folder)
        messages = self.raw.fetch([uid], ["BODY.PEEK[]"])
        if uid not in messages:
            return None
        return messages[uid][b"BODY[]"]

    # --- Search ---

    def search(self, folder: str, criteria: list[str]) -> list[int]:
        """Search a folder with IMAP search criteria. Returns matching UIDs."""
        self.select_folder(folder)
        return list(self.raw.search(criteria))

    def search_text(self, folder: str, query: str, limit: int = 200) -> list[dict]:
        """Search folder for text in subject/body, return matching email headers."""
        limit = min(max(1, limit), self.MAX_FETCH_LIMIT)
        # IMAP TEXT search covers subject, body, and headers
        uids = self.search(folder, ["TEXT", query])
        if not uids:
            return []
        uids = uids[-limit:]

        messages = self.raw.fetch(
            uids,
            ["BODY.PEEK[HEADER.FIELDS (SUBJECT FROM DATE MESSAGE-ID)]", "FLAGS"],
        )

        results = []
        for uid in uids:
            if uid not in messages:
                continue
            data = messages[uid]
            header_bytes = data.get(
                b"BODY[HEADER.FIELDS (SUBJECT FROM DATE MESSAGE-ID)]", b""
            )
            flags = data.get(b"FLAGS", ())
            msg = email.message_from_bytes(header_bytes)

            results.append({
                "uid": uid,
                "message_id": msg.get("Message-ID", ""),
                "subject": decode_mime_header(msg.get("Subject")),
                "from": decode_mime_header(msg.get("From")),
                "date": msg.get("Date", ""),
                "flags": [f.decode() if isinstance(f, bytes) else str(f) for f in flags],
            })

        return results

    # --- Email manipulation ---

    def move_email(self, uid: int, from_folder: str, to_folder: str) -> None:
        """Move an email between folders."""
        self.ensure_folder(to_folder)
        self.select_folder(from_folder)
        self.raw.move([uid], to_folder)

    def copy_email(self, uid: int, from_folder: str, to_folder: str) -> None:
        """Copy an email to another folder."""
        self.ensure_folder(to_folder)
        self.select_folder(from_folder)
        self.raw.copy([uid], to_folder)

    def delete_email(self, uid: int, folder: str) -> None:
        """Mark an email as deleted and expunge."""
        self.select_folder(folder)
        self.raw.set_flags([uid], [b"\\Deleted"])
        self.raw.expunge([uid])

    def flag_email(self, uid: int, folder: str, flags: list[str], action: str = "add") -> list[str]:
        """Add or remove flags on an email.

        Args:
            uid: Email UID
            folder: Folder containing the email
            flags: Flags to add/remove (e.g. ["\\Seen", "\\Flagged"])
            action: "add" or "remove"

        Returns:
            Current flags after the operation.
        """
        self.select_folder(folder)
        flag_bytes = [f.encode() if isinstance(f, str) else f for f in flags]
        if action == "add":
            self.raw.add_flags([uid], flag_bytes)
        elif action == "remove":
            self.raw.remove_flags([uid], flag_bytes)
        else:
            raise ValueError(f"action must be 'add' or 'remove', got {action!r}")

        # Fetch current flags
        result = self.raw.get_flags([uid])
        current = result.get(uid, ())
        return [f.decode() if isinstance(f, bytes) else str(f) for f in current]

    def append_email(
        self,
        folder: str,
        raw_bytes: bytes,
        flags: tuple[str, ...] = (),
        msg_time: float | None = None,
    ) -> int | None:
        """Append a raw email to a folder. Returns UID if UIDPLUS supported."""
        from datetime import datetime, timezone

        dt = datetime.fromtimestamp(msg_time, tz=timezone.utc) if msg_time else None
        result = self.raw.append(folder, raw_bytes, flags=flags, msg_time=dt)

        if isinstance(result, bytes):
            result_str = result.decode("utf-8", errors="replace")
            if "APPENDUID" in result_str:
                match = re.search(r"APPENDUID\s+\d+\s+(\d+)", result_str)
                if match:
                    return int(match.group(1))
        return None

    # --- IDLE support ---

    def get_new_uids_since(self, folder: str, last_uid: int) -> list[int]:
        """Get UIDs of messages newer than last_uid."""
        self.select_folder(folder)
        if last_uid > 0:
            uids = self.raw.search(["UID", f"{last_uid + 1}:*"])
            return [uid for uid in uids if uid > last_uid]
        return list(self.raw.search(["ALL"]))

    def idle_check(self, folder: str, timeout: int = 30) -> list[tuple]:
        """Wait for new messages using IMAP IDLE. Returns responses."""
        self.select_folder(folder)
        self.raw.idle()
        try:
            return self.raw.idle_check(timeout=timeout)
        finally:
            self.raw.idle_done()
