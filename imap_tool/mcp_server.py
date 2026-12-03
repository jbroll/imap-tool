"""MCP stdio server exposing IMAP operations as tools.

Run with: imap-tool mcp
Or:       python -m imap_tool mcp

The server maintains a persistent IMAP connection across tool calls,
avoiding the per-invocation connection overhead of the CLI.

Tool surface is designed for LLM agents: structured search keys, batch
ops, body truncation, friendly flag aliases, and uniform error shape.
"""

from __future__ import annotations

import base64
import binascii
import logging
from contextvars import ContextVar
from typing import Any, Protocol

from imapclient.exceptions import IMAPClientAbortError
from mcp.server.fastmcp import FastMCP

from .client import ImapClient
from .connection import ImapConfig

logger = logging.getLogger("imap-tool.mcp")

mcp = FastMCP(
    "imap-tool",
    instructions=(
        "IMAP email operations for agents. Typical flow: mailbox_summary or "
        "list_folders -> search_emails with structured filters (from, subject, "
        "since, unseen) -> read_email with max_body_chars to cap context -> "
        "batch move/flag/delete. Dates are ISO 8601 (YYYY-MM-DD). Flags accept "
        "friendly aliases (seen, flagged, answered, draft) or IMAP form "
        "(\\\\Seen). Credentials from IMAP_HOST / IMAP_USERNAME / IMAP_PASSWORD "
        "env vars."
    ),
)

_client: ImapClient | None = None
_config: ImapConfig | None = None


class ClientSource(Protocol):
    def get(self) -> ImapClient: ...

    def reconnect(self) -> ImapClient: ...


# Set per call by the remote server; the stdio server leaves it unset and uses the globals.
client_source: ContextVar[ClientSource | None] = ContextVar("client_source", default=None)


def _get_client() -> ImapClient:
    global _client, _config
    if source := client_source.get():
        return source.get()
    if _config is None:
        _config = ImapConfig.from_env()
        _config.validate()
    if _client is None:
        _client = ImapClient(_config)
        _client.connect()
    return _client


def _reconnect() -> ImapClient:
    global _client
    if source := client_source.get():
        return source.reconnect()
    if _client is not None:
        _client.disconnect()
        _client = None
    return _get_client()


def _with_reconnect(method_name: str, *args, **kwargs):
    client = _get_client()
    fn = getattr(client, method_name)
    try:
        return fn(*args, **kwargs)
    except Exception as e:
        if _is_connection_error(e):
            logger.info("Connection lost, reconnecting...")
            client = _reconnect()
            fn = getattr(client, method_name)
            return fn(*args, **kwargs)
        raise


_CONNECTION_KEYWORDS = ("connect", "socket", "eof", "broken pipe", "reset", "timed out")


def _is_connection_error(e: Exception) -> bool:
    if isinstance(e, (OSError, ConnectionError, IMAPClientAbortError)):
        return True
    msg = str(e).lower()
    return any(w in msg for w in _CONNECTION_KEYWORDS)


def _error(code: str, message: str, **extra: Any) -> dict[str, Any]:
    """Uniform error shape for all tools."""
    result: dict[str, Any] = {"error": message, "code": code}
    result.update(extra)
    return result


# --- Tools ---

@mcp.tool()
def list_folders(
    with_status: bool = False,
    non_empty_only: bool = False,
) -> list[dict[str, Any]]:
    """List IMAP folders.

    Args:
        with_status: If True, include messages/recent/unseen per folder
            (one STATUS call per folder — slower on large accounts).
            If False (default), return just {folder} objects.
        non_empty_only: If True and with_status=True, skip empty folders.

    Returns: [{folder} ...] or [{folder, messages, recent, unseen} ...]
    """
    names = sorted(_with_reconnect("list_folders"))
    if not with_status:
        return [{"folder": n} for n in names]

    results = []
    for name in names:
        try:
            status = _with_reconnect("folder_status", name)
        except Exception:
            continue
        if non_empty_only and status["messages"] == 0:
            continue
        results.append(status)
    return results


@mcp.tool()
def mailbox_summary(non_empty_only: bool = True) -> dict[str, Any]:
    """Total messages and unseen counts across all folders.

    Good first-step overview for an agent. Uses one STATUS call per folder.

    Args:
        non_empty_only: If True (default), skip empty folders in the list.

    Returns: {folders: [...], total_messages, total_unseen, folder_count}
    """
    return _with_reconnect("mailbox_summary", non_empty_only=non_empty_only)


@mcp.tool()
def list_emails(
    folder: str,
    limit: int = 50,
    unseen_only: bool = False,
    since: str | None = None,
    before: str | None = None,
    order: str = "newest",
) -> list[dict[str, Any]]:
    """List emails in a folder (headers only), newest first by default.

    Args:
        folder: Folder name (e.g. "INBOX")
        limit: Max emails to return, 1-1000 (default 50)
        unseen_only: Only return unread emails
        since: ISO date (YYYY-MM-DD) — messages on/after this date
        before: ISO date (YYYY-MM-DD) — messages strictly before this date
        order: "newest" (default) or "oldest"

    Returns: [{uid, message_id, subject, from, to, date, flags}, ...]
    Dates are ISO 8601.
    """
    limit = max(1, min(limit, 1000))
    if order not in ("newest", "oldest"):
        return [_error("bad_argument", f"order must be 'newest' or 'oldest', got {order!r}")]
    return _with_reconnect(
        "fetch_headers",
        folder,
        limit=limit,
        order=order,
        unseen=unseen_only or None,
        since=since,
        before=before,
    )


@mcp.tool()
def read_email(
    folder: str,
    uid: int,
    max_body_chars: int = 10000,
    include_attachments: bool = True,
) -> dict[str, Any]:
    """Read a single email by UID (full content). Non-destructive.

    Args:
        folder: Folder name
        uid: Email UID
        max_body_chars: Truncate body at this many characters (default 10000).
            Set to 0 or negative for no truncation. Response includes
            body_truncated + body_full_length when truncated.
        include_attachments: If False, omit attachment metadata (faster,
            smaller payload). Default True.

    Returns: {uid, message_id, subject, from, to, date, body, attachments,
              flags, body_truncated, [body_full_length]}
    """
    cap = max_body_chars if max_body_chars and max_body_chars > 0 else None
    result = _with_reconnect(
        "fetch_email",
        uid,
        folder,
        max_body_chars=cap,
        include_attachments=include_attachments,
    )
    if result is None:
        return _error("not_found", f"UID {uid} not found in {folder}",
                      folder=folder, uid=uid)
    return result


@mcp.tool()
def fetch_attachment(folder: str, uid: int, filename: str) -> dict[str, Any]:
    """Fetch a single attachment's raw bytes (base64-encoded in response).

    Args:
        folder: Folder name
        uid: Email UID
        filename: Attachment filename as shown in read_email's attachments list

    Returns: {filename, content_type, size, content_base64} or {error}
    """
    result = _with_reconnect("fetch_attachment", uid, folder, filename)
    if result is None:
        return _error(
            "not_found",
            f"Attachment {filename!r} not found on UID {uid} in {folder}",
            folder=folder, uid=uid, filename=filename,
        )
    content_bytes = result.pop("content_bytes")
    result["content_base64"] = base64.b64encode(content_bytes).decode("ascii")
    return result


@mcp.tool()
def search_emails(
    folder: str,
    query: str | None = None,
    from_: str | None = None,
    to: str | None = None,
    subject: str | None = None,
    since: str | None = None,
    before: str | None = None,
    unseen: bool = False,
    flagged: bool | None = None,
    answered: bool | None = None,
    larger: int | None = None,
    smaller: int | None = None,
    limit: int = 100,
    order: str = "newest",
) -> list[dict[str, Any]]:
    """Structured IMAP search. All filters combine with AND.

    Args:
        folder: Folder to search
        query: Free-text search in subject/body/headers (IMAP TEXT)
        from_: Substring match against From header
        to: Substring match against To header
        subject: Substring match against Subject
        since: ISO date (YYYY-MM-DD) — messages on/after
        before: ISO date (YYYY-MM-DD) — messages strictly before
        unseen: Only unread messages
        flagged: True=starred only, False=unstarred only, None=either
        answered: True=replied only, False=unreplied only, None=either
        larger: Only messages larger than N bytes
        smaller: Only messages smaller than N bytes
        limit: Max results, 1-1000 (default 100)
        order: "newest" (default) or "oldest"

    Returns: [{uid, message_id, subject, from, to, date, flags}, ...]
    Returns [] when no filters are given (use list_emails for unfiltered listing).
    """
    limit = max(1, min(limit, 1000))
    if order not in ("newest", "oldest"):
        return [_error("bad_argument", f"order must be 'newest' or 'oldest', got {order!r}")]
    # Reject fully-empty searches so agents don't accidentally dump a folder.
    if not any([
        query, from_, to, subject, since, before,
        unseen, flagged is not None, answered is not None,
        larger is not None, smaller is not None,
    ]):
        return []
    return _with_reconnect(
        "search_structured",
        folder,
        limit=limit,
        order=order,
        text=query,
        from_=from_,
        to=to,
        subject=subject,
        since=since,
        before=before,
        unseen=unseen or None,
        flagged=flagged,
        answered=answered,
        larger=larger,
        smaller=smaller,
    )


@mcp.tool()
def move_email(folder: str, uid: int, dest: str) -> dict[str, Any]:
    """Move a single email to another folder. See move_emails for batch."""
    _with_reconnect("move_email", uid, folder, dest)
    return {"ok": True, "action": "move", "uid": uid, "from": folder, "to": dest}


@mcp.tool()
def move_emails(folder: str, uids: list[int], dest: str) -> dict[str, Any]:
    """Move multiple emails to another folder in one IMAP operation.

    Args:
        folder: Source folder
        uids: List of email UIDs
        dest: Destination folder (created if it doesn't exist)
    """
    if not uids:
        return _error("bad_argument", "uids must be non-empty")
    count = _with_reconnect("move_emails", uids, folder, dest)
    return {"ok": True, "action": "move", "count": count,
            "uids": uids, "from": folder, "to": dest}


@mcp.tool()
def copy_email(folder: str, uid: int, dest: str) -> dict[str, Any]:
    """Copy a single email to another folder. See copy_emails for batch."""
    _with_reconnect("copy_email", uid, folder, dest)
    return {"ok": True, "action": "copy", "uid": uid, "from": folder, "to": dest}


@mcp.tool()
def copy_emails(folder: str, uids: list[int], dest: str) -> dict[str, Any]:
    """Copy multiple emails to another folder in one IMAP operation."""
    if not uids:
        return _error("bad_argument", "uids must be non-empty")
    count = _with_reconnect("copy_emails", uids, folder, dest)
    return {"ok": True, "action": "copy", "count": count,
            "uids": uids, "from": folder, "to": dest}


@mcp.tool()
def delete_email(folder: str, uid: int) -> dict[str, Any]:
    """Delete a single email (marks \\Deleted and expunges). See delete_emails for batch."""
    _with_reconnect("delete_email", uid, folder)
    return {"ok": True, "action": "delete", "uid": uid, "folder": folder}


@mcp.tool()
def delete_emails(folder: str, uids: list[int]) -> dict[str, Any]:
    """Delete multiple emails in one IMAP operation (marks \\Deleted and expunges)."""
    if not uids:
        return _error("bad_argument", "uids must be non-empty")
    count = _with_reconnect("delete_emails", uids, folder)
    return {"ok": True, "action": "delete", "count": count,
            "uids": uids, "folder": folder}


@mcp.tool()
def flag_email(
    folder: str, uid: int, action: str, flags: list[str]
) -> dict[str, Any]:
    """Add or remove flags on an email.

    Args:
        folder: Folder containing the email
        uid: Email UID
        action: "add" or "remove"
        flags: Flag names. Accepts friendly aliases (seen, flagged, answered,
            draft, starred, replied) or IMAP form (\\\\Seen, \\\\Flagged).

    Returns current flags after the change.
    """
    if action not in ("add", "remove"):
        return _error("bad_argument", f"action must be 'add' or 'remove', got {action!r}")
    current = _with_reconnect("flag_email", uid, folder, flags, action)
    return {"ok": True, "uid": uid, "folder": folder,
            "action": action, "flags_changed": flags, "flags_current": current}


@mcp.tool()
def flag_emails(
    folder: str, uids: list[int], action: str, flags: list[str]
) -> dict[str, Any]:
    """Add or remove flags on multiple emails in one IMAP operation.

    Same flag format as flag_email. Returns {uid: current_flags} mapping.
    """
    if action not in ("add", "remove"):
        return _error("bad_argument", f"action must be 'add' or 'remove', got {action!r}")
    if not uids:
        return _error("bad_argument", "uids must be non-empty")
    current = _with_reconnect("flag_emails", uids, folder, flags, action)
    return {"ok": True, "folder": folder, "action": action,
            "flags_changed": flags, "flags_current": current}


@mcp.tool()
def mark_read(folder: str, uids: list[int]) -> dict[str, Any]:
    """Shortcut: mark one or more emails as read (\\Seen)."""
    return flag_emails(folder, uids, "add", ["\\Seen"])


@mcp.tool()
def mark_unread(folder: str, uids: list[int]) -> dict[str, Any]:
    """Shortcut: mark one or more emails as unread (remove \\Seen)."""
    return flag_emails(folder, uids, "remove", ["\\Seen"])


@mcp.tool()
def append_email(
    folder: str,
    raw_base64: str,
    flags: list[str] | None = None,
) -> dict[str, Any]:
    """Append a raw RFC822 email (base64-encoded) to a folder. For drafts or copies.

    IMAP APPEND — this tool does NOT send mail (IMAP has no send; use SMTP).
    Common use: save an agent-composed reply to the Drafts folder.

    Args:
        folder: Target folder (must exist; use create_folder first if needed)
        raw_base64: Base64-encoded RFC822 message bytes
        flags: Optional flags to set on the appended message (e.g. ["\\\\Draft"])

    Returns: {ok, folder, uid} (uid is null if server doesn't support UIDPLUS)
    """
    try:
        raw_bytes = base64.b64decode(raw_base64, validate=True)
    except (ValueError, binascii.Error) as e:
        return _error("bad_argument", f"raw_base64 is not valid base64: {e}")
    flag_tuple = tuple(flags) if flags else ()
    uid = _with_reconnect("append_email", folder, raw_bytes, flag_tuple)
    return {"ok": True, "folder": folder, "uid": uid}


@mcp.tool()
def create_folder(folder: str) -> dict[str, Any]:
    """Create an IMAP folder. Supports hierarchy (e.g. "Parent/Child").

    No-op if the folder already exists.
    """
    created = _with_reconnect("create_folder", folder)
    return {"ok": True, "folder": folder, "created": created, "existed": not created}


@mcp.tool()
def delete_folder(folder: str) -> dict[str, Any]:
    """Delete an IMAP folder."""
    deleted = _with_reconnect("delete_folder", folder)
    if not deleted:
        return _error("not_found", f"Folder does not exist: {folder}", folder=folder)
    return {"ok": True, "folder": folder, "deleted": True}


def run_mcp_server() -> None:
    """Run the MCP server on stdio."""
    try:
        mcp.run(transport="stdio")
    finally:
        if _client is not None:
            _client.disconnect()
