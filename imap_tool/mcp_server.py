"""MCP stdio server exposing IMAP operations as tools.

Run with: imap-tool mcp
Or:       python -m imap_tool mcp

The server maintains a persistent IMAP connection across tool calls,
avoiding the per-invocation connection overhead of the CLI.
"""

from __future__ import annotations

import logging
from typing import Any

from mcp.server.fastmcp import FastMCP

from .client import ImapClient
from .connection import ImapConfig

logger = logging.getLogger("imap-tool.mcp")

mcp = FastMCP(
    "imap-tool",
    instructions=(
        "IMAP email operations. Use these tools to list folders, read emails, "
        "search, move/copy/delete emails, manage flags, and watch for new messages. "
        "All operations require IMAP credentials set via environment variables "
        "(IMAP_HOST, IMAP_USERNAME, IMAP_PASSWORD) or passed when starting the server."
    ),
)

# Module-level state for the persistent connection
_client: ImapClient | None = None
_config: ImapConfig | None = None


def _get_client() -> ImapClient:
    """Get or create the persistent IMAP client."""
    global _client, _config
    if _config is None:
        _config = ImapConfig.from_env()
        _config.validate()
    if _client is None:
        _client = ImapClient(_config)
        _client.connect()
    return _client


def _reconnect() -> ImapClient:
    """Force reconnect (e.g. after connection error)."""
    global _client
    if _client is not None:
        _client.disconnect()
        _client = None
    return _get_client()


def _with_reconnect(fn, *args, **kwargs):
    """Execute fn with one automatic reconnect on connection failure."""
    try:
        return fn(*args, **kwargs)
    except Exception as e:
        msg = str(e).lower()
        if any(w in msg for w in ("connect", "socket", "eof", "broken pipe", "reset", "timed out")):
            logger.info("Connection lost, reconnecting...")
            _reconnect()
            return fn(*args, **kwargs)
        raise


# --- Tools ---

@mcp.tool()
def list_folders() -> list[dict[str, Any]]:
    """List all IMAP folders with message counts.

    Returns a list of objects with: folder, messages, recent, unseen.
    """
    client = _get_client()
    folders = _with_reconnect(client.list_folders)
    results = []
    for folder in sorted(folders):
        status = client.folder_status(folder)
        results.append(status)
    return results


@mcp.tool()
def list_emails(folder: str, limit: int = 50) -> list[dict[str, Any]]:
    """List emails in a folder (headers only).

    Args:
        folder: Folder name (e.g. "INBOX")
        limit: Maximum number of emails to return (default 50)

    Returns a list of objects with: uid, message_id, subject, from, to, date, flags.
    """
    client = _get_client()
    return _with_reconnect(client.fetch_headers, folder, limit=limit)


@mcp.tool()
def read_email(folder: str, uid: int) -> dict[str, Any]:
    """Read a single email by UID (full content).

    Args:
        folder: Folder name
        uid: Email UID

    Returns: uid, message_id, subject, from, to, date, body, attachments, flags.
    Non-destructive (does not mark as read).
    """
    client = _get_client()
    result = _with_reconnect(client.fetch_email, uid, folder)
    if result is None:
        return {"error": f"UID {uid} not found in {folder}"}
    return result


@mcp.tool()
def search_emails(folder: str, query: str) -> list[dict[str, Any]]:
    """Search a folder for emails matching a text query.

    Args:
        folder: Folder to search
        query: Text to search for in subject, body, and headers

    Returns matching emails with: uid, message_id, subject, from, date, flags.
    """
    client = _get_client()
    return _with_reconnect(client.search_text, folder, query)


@mcp.tool()
def move_email(folder: str, uid: int, dest: str) -> dict[str, Any]:
    """Move an email to another folder.

    Args:
        folder: Source folder
        uid: Email UID
        dest: Destination folder (created if it doesn't exist)
    """
    client = _get_client()
    _with_reconnect(client.move_email, uid, folder, dest)
    return {"ok": True, "action": "move", "uid": uid, "from": folder, "to": dest}


@mcp.tool()
def copy_email(folder: str, uid: int, dest: str) -> dict[str, Any]:
    """Copy an email to another folder.

    Args:
        folder: Source folder
        uid: Email UID
        dest: Destination folder (created if it doesn't exist)
    """
    client = _get_client()
    _with_reconnect(client.copy_email, uid, folder, dest)
    return {"ok": True, "action": "copy", "uid": uid, "from": folder, "to": dest}


@mcp.tool()
def delete_email(folder: str, uid: int) -> dict[str, Any]:
    """Delete an email by UID (marks as deleted and expunges).

    Args:
        folder: Folder containing the email
        uid: Email UID
    """
    client = _get_client()
    _with_reconnect(client.delete_email, uid, folder)
    return {"ok": True, "action": "delete", "uid": uid, "folder": folder}


@mcp.tool()
def flag_email(folder: str, uid: int, action: str, flags: list[str]) -> dict[str, Any]:
    """Add or remove flags on an email.

    Args:
        folder: Folder containing the email
        uid: Email UID
        action: "add" or "remove"
        flags: List of flags, e.g. ["\\\\Seen", "\\\\Flagged", "\\\\Answered", "\\\\Draft"]

    Returns current flags after the change.
    """
    client = _get_client()
    current = _with_reconnect(client.flag_email, uid, folder, flags, action)
    return {
        "ok": True, "uid": uid, "folder": folder,
        "action": action, "flags_changed": flags, "flags_current": current,
    }


@mcp.tool()
def create_folder(folder: str) -> dict[str, Any]:
    """Create an IMAP folder.

    Args:
        folder: Folder name to create (supports hierarchy like "Parent/Child")

    No-op if the folder already exists.
    """
    client = _get_client()
    created = _with_reconnect(client.create_folder, folder)
    return {"ok": True, "folder": folder, "created": created, "existed": not created}


@mcp.tool()
def delete_folder(folder: str) -> dict[str, Any]:
    """Delete an IMAP folder.

    Args:
        folder: Folder name to delete
    """
    client = _get_client()
    deleted = _with_reconnect(client.delete_folder, folder)
    if not deleted:
        return {"error": f"Folder does not exist: {folder}"}
    return {"ok": True, "folder": folder, "deleted": True}


def run_mcp_server() -> None:
    """Run the MCP server on stdio."""
    mcp.run(transport="stdio")
