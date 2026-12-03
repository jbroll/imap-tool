"""IMAP client — synchronous operations wrapper around IMAPClient."""

import contextlib
import email
import imaplib
import re
import ssl
from datetime import date, datetime, timezone

from imapclient import IMAPClient as _IMAPClient

from .connection import ImapConfig
from .email_utils import decode_mime_header, extract_date, parse_email


class IMAPClient(_IMAPClient):
    # imapclient 3.1's plain-text connection assigns IMAP4.file, a read-only property since Python 3.14.
    def _create_IMAP4(self):
        if self.ssl or self.stream:
            return super()._create_IMAP4()
        return imaplib.IMAP4(self.host, self.port, getattr(self._timeout, "connect", None))


def _validate_folder(folder: str) -> str:
    """Reject folder names with control characters to prevent IMAP injection."""
    if any(c in folder for c in ('\r', '\n', '\x00')):
        raise ValueError("Invalid folder name: contains control characters")
    return folder


def _parse_iso_date(s: str | date | datetime) -> date:
    """Parse an ISO date (YYYY-MM-DD) or pass through date/datetime objects."""
    if isinstance(s, datetime):
        return s.date()
    if isinstance(s, date):
        return s
    return datetime.strptime(s, "%Y-%m-%d").date()


def _imap_date(d: date) -> str:
    """Format a date for IMAP SEARCH (DD-Mon-YYYY)."""
    return d.strftime("%d-%b-%Y")


_FLAG_ALIASES = {
    "seen": "\\Seen",
    "read": "\\Seen",
    "flagged": "\\Flagged",
    "starred": "\\Flagged",
    "answered": "\\Answered",
    "replied": "\\Answered",
    "draft": "\\Draft",
    "deleted": "\\Deleted",
}


def _normalize_flag_names(flags: list[str]) -> list[str]:
    """Translate friendly flag names to IMAP form. Leaves \\Flags and custom keywords alone."""
    out: list[str] = []
    for f in flags:
        if not isinstance(f, str) or not f:
            continue
        if f.startswith("\\"):
            out.append(f)
        elif f.lower() == "unread":
            # Adding an "unread" keyword would silently do nothing useful.
            raise ValueError("'unread' is not a flag; remove 'seen' instead")
        else:
            out.append(_FLAG_ALIASES.get(f.lower(), f))
    return out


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
            self.raw.folder_status(folder, ["MESSAGES"])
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

    def mailbox_summary(self, non_empty_only: bool = False) -> dict:
        """Summarize all folders: totals + per-folder counts.

        One STATUS call per folder. Returns:
          {"folders": [{folder, messages, recent, unseen}, ...],
           "total_messages": N, "total_unseen": M, "folder_count": K}
        """
        names = sorted(self.list_folders())
        entries = []
        total_messages = 0
        total_unseen = 0
        for name in names:
            try:
                s = self.folder_status(name)
            except Exception:
                continue
            if non_empty_only and s["messages"] == 0:
                continue
            entries.append(s)
            total_messages += s["messages"]
            total_unseen += s["unseen"]
        return {
            "folders": entries,
            "total_messages": total_messages,
            "total_unseen": total_unseen,
            "folder_count": len(entries),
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

    @staticmethod
    def build_search_criteria(
        text: str | None = None,
        from_: str | None = None,
        to: str | None = None,
        cc: str | None = None,
        subject: str | None = None,
        since: str | date | None = None,
        before: str | date | None = None,
        unseen: bool | None = None,
        seen: bool | None = None,
        flagged: bool | None = None,
        answered: bool | None = None,
        larger: int | None = None,
        smaller: int | None = None,
    ) -> list:
        """Build an IMAP SEARCH criteria list from named params.

        All params combine with implicit AND. Returns ["ALL"] if no params given.
        Dates accept ISO 8601 (YYYY-MM-DD) or date/datetime objects.
        """
        c: list = []
        if text:
            c += ["TEXT", text]
        if from_:
            c += ["FROM", from_]
        if to:
            c += ["TO", to]
        if cc:
            c += ["CC", cc]
        if subject:
            c += ["SUBJECT", subject]
        if since:
            c += ["SINCE", _imap_date(_parse_iso_date(since))]
        if before:
            c += ["BEFORE", _imap_date(_parse_iso_date(before))]
        if unseen:
            c += ["UNSEEN"]
        if seen:
            c += ["SEEN"]
        if flagged is True:
            c += ["FLAGGED"]
        elif flagged is False:
            c += ["UNFLAGGED"]
        if answered is True:
            c += ["ANSWERED"]
        elif answered is False:
            c += ["UNANSWERED"]
        if larger is not None:
            c += ["LARGER", str(larger)]
        if smaller is not None:
            c += ["SMALLER", str(smaller)]
        return c or ["ALL"]

    def fetch_headers(
        self,
        folder: str,
        limit: int = 50,
        order: str = "newest",
        **search_kwargs,
    ) -> list[dict]:
        """Fetch email headers for listing.

        Accepts the same filter kwargs as build_search_criteria (unseen, since,
        before, from_, to, subject, ...). order="newest" (default) returns most
        recent first; "oldest" preserves IMAP UID order.
        """
        if order not in ("newest", "oldest"):
            raise ValueError(f"order must be 'newest' or 'oldest', got {order!r}")
        limit = min(max(1, limit), self.MAX_FETCH_LIMIT)

        self.select_folder(folder)
        criteria = self.build_search_criteria(**search_kwargs)
        uids = list(self.raw.search(criteria))
        if not uids:
            return []
        # IMAP returns UIDs in ascending order; take the newest-by-UID tail.
        uids = uids[-limit:]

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
                "date": extract_date(msg) or "",
                "flags": [f.decode() if isinstance(f, bytes) else str(f) for f in flags],
            })

        if order == "newest":
            results.reverse()
        return results

    # --- Email reading ---

    def fetch_email(
        self,
        uid: int,
        folder: str,
        max_body_chars: int | None = None,
        include_attachments: bool = True,
    ) -> dict | None:
        """Fetch and parse a single email by UID. Uses BODY.PEEK[] (non-destructive).

        Args:
            uid: Email UID
            folder: Folder containing the email
            max_body_chars: Truncate body to this many characters (None = no limit)
            include_attachments: If False, omit attachment list from result
        """
        self.select_folder(folder)
        messages = self.raw.fetch([uid], ["BODY.PEEK[]", "FLAGS"])
        if uid not in messages:
            return None

        raw = messages[uid][b"BODY[]"]
        flags = messages[uid].get(b"FLAGS", ())
        result = parse_email(raw, folder, uid)
        result["flags"] = [f.decode() if isinstance(f, bytes) else str(f) for f in flags]

        body = result.get("body") or ""
        if max_body_chars is not None and len(body) > max_body_chars:
            result["body"] = body[:max_body_chars]
            result["body_truncated"] = True
            result["body_full_length"] = len(body)
        else:
            result["body_truncated"] = False

        if not include_attachments:
            result["attachments"] = []

        return result

    def fetch_raw(self, uid: int, folder: str) -> bytes | None:
        """Fetch raw RFC822 bytes by UID."""
        self.select_folder(folder)
        messages = self.raw.fetch([uid], ["BODY.PEEK[]"])
        if uid not in messages:
            return None
        return messages[uid][b"BODY[]"]

    def fetch_attachment(
        self, uid: int, folder: str, filename: str
    ) -> dict | None:
        """Fetch a single attachment's raw bytes by filename.

        Returns a dict with filename, content_type, size, content_bytes (raw),
        or None if not found. For MCP consumption, callers should base64-encode
        content_bytes before transport.
        """
        raw = self.fetch_raw(uid, folder)
        if raw is None:
            return None
        msg = email.message_from_bytes(raw)
        if not msg.is_multipart():
            return None
        for part in msg.walk():
            part_filename = part.get_filename()
            # Mirror the name extract_attachments gives unnamed calendar parts.
            if not part_filename and part.get_content_type() == "text/calendar":
                part_filename = "calendar.ics"
            if not part_filename:
                continue
            if part_filename == filename or decode_mime_header(part_filename) == filename:
                payload = part.get_payload(decode=True)
                if not isinstance(payload, bytes):
                    return None
                return {
                    "filename": decode_mime_header(part_filename),
                    "content_type": part.get_content_type(),
                    "size": len(payload),
                    "content_bytes": payload,
                }
        return None

    # --- Search ---

    def search(self, folder: str, criteria: list[str]) -> list[int]:
        """Search a folder with IMAP search criteria. Returns matching UIDs."""
        self.select_folder(folder)
        return list(self.raw.search(criteria))

    def search_text(self, folder: str, query: str, limit: int = 200) -> list[dict]:
        """Search folder for text in subject/body/headers (IMAP TEXT search)."""
        return self.fetch_headers(folder, limit=limit, text=query)

    def search_structured(
        self,
        folder: str,
        limit: int = 200,
        order: str = "newest",
        **search_kwargs,
    ) -> list[dict]:
        """Structured IMAP search. Accepts build_search_criteria kwargs."""
        return self.fetch_headers(
            folder, limit=limit, order=order, **search_kwargs,
        )

    # --- Email manipulation ---

    def move_email(self, uid: int, from_folder: str, to_folder: str) -> None:
        """Move an email between folders."""
        self.move_emails([uid], from_folder, to_folder)

    def copy_email(self, uid: int, from_folder: str, to_folder: str) -> None:
        """Copy an email to another folder."""
        self.copy_emails([uid], from_folder, to_folder)

    def delete_email(self, uid: int, folder: str) -> None:
        """Mark an email as deleted and expunge."""
        self.delete_emails([uid], folder)

    def move_emails(self, uids: list[int], from_folder: str, to_folder: str) -> int:
        """Move multiple emails in one IMAP UID MOVE. Returns count moved."""
        if not uids:
            return 0
        self.ensure_folder(to_folder)
        self.select_folder(from_folder)
        self.raw.move(uids, to_folder)
        return len(uids)

    def copy_emails(self, uids: list[int], from_folder: str, to_folder: str) -> int:
        """Copy multiple emails in one IMAP UID COPY. Returns count copied."""
        if not uids:
            return 0
        self.ensure_folder(to_folder)
        self.select_folder(from_folder)
        self.raw.copy(uids, to_folder)
        return len(uids)

    def delete_emails(self, uids: list[int], folder: str) -> int:
        """Mark multiple emails as deleted and expunge them."""
        if not uids:
            return 0
        self.select_folder(folder)
        self.raw.set_flags(uids, [b"\\Deleted"])
        self.raw.expunge(uids)
        return len(uids)

    def flag_email(
        self, uid: int, folder: str, flags: list[str], action: str = "add"
    ) -> list[str]:
        """Add or remove flags on a single email. Returns current flags after change."""
        result = self.flag_emails([uid], folder, flags, action=action)
        return result.get(uid, [])

    def flag_emails(
        self,
        uids: list[int],
        folder: str,
        flags: list[str],
        action: str = "add",
    ) -> dict[int, list[str]]:
        """Add or remove flags on multiple emails.

        Args:
            uids: Email UIDs
            folder: Folder containing the emails
            flags: Flags to add/remove. Accepts IMAP form (\\Seen) or friendly
                form (seen, flagged, answered, draft).
            action: "add" or "remove"

        Returns:
            Dict mapping each UID to its current flags after the operation.
        """
        if action not in ("add", "remove"):
            raise ValueError(f"action must be 'add' or 'remove', got {action!r}")
        if not uids:
            return {}

        self.select_folder(folder)
        normalized = _normalize_flag_names(flags)
        flag_bytes = [f.encode() for f in normalized]

        if action == "add":
            self.raw.add_flags(uids, flag_bytes)
        else:
            self.raw.remove_flags(uids, flag_bytes)

        # Fetch current flags for all affected UIDs
        current = self.raw.get_flags(uids)
        return {
            uid: [f.decode() if isinstance(f, bytes) else str(f) for f in current.get(uid, ())]
            for uid in uids
        }

    def append_email(
        self,
        folder: str,
        raw_bytes: bytes,
        flags: tuple[str, ...] = (),
        msg_time: float | None = None,
    ) -> int | None:
        """Append a raw email to a folder. Returns UID if UIDPLUS supported."""
        _validate_folder(folder)
        dt = datetime.fromtimestamp(msg_time, tz=timezone.utc) if msg_time else None
        normalized = tuple(_normalize_flag_names(list(flags)))
        result = self.raw.append(folder, raw_bytes, flags=normalized, msg_time=dt)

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

    def idle_check(self, timeout: int = 30) -> list[tuple]:
        """Wait for new messages using IMAP IDLE. Caller must select folder first."""
        self.raw.idle()
        try:
            return self.raw.idle_check(timeout=timeout)
        finally:
            self.raw.idle_done()
