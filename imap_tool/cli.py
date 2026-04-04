"""CLI entry point for imap-tool."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from .client import ImapClient
from .connection import ImapConfig
from .listener import ImapWatcher


def _output(data, pretty: bool = False) -> None:
    """Write JSON to stdout."""
    if pretty:
        print(json.dumps(data, indent=2, default=str))
    else:
        print(json.dumps(data, default=str))


def _error(message: str) -> None:
    """Write a JSON error to stderr and exit."""
    print(json.dumps({"error": message}), file=sys.stderr)
    sys.exit(1)


def _read_password_file(path: str) -> str:
    """Read password from a file path, or stdin if path is '-'."""
    if path == "-":
        return sys.stdin.readline().rstrip("\n")
    with open(path) as f:
        return f.read().strip()


def _get_config(args) -> ImapConfig:
    """Build ImapConfig from CLI args + environment."""
    password = None
    password_file = getattr(args, "password_file", None)
    if password_file:
        password = _read_password_file(password_file)
    config = ImapConfig.from_env(
        host=getattr(args, "host", None),
        port=getattr(args, "port", None),
        username=getattr(args, "username", None),
        password=password,
        use_ssl=getattr(args, "ssl", None),
    )
    config.validate()
    if not config.use_ssl:
        print("WARNING: SSL disabled — credentials will be sent in cleartext",
              file=sys.stderr)
    return config


def _get_client(args) -> ImapClient:
    """Build and connect an ImapClient from CLI args."""
    config = _get_config(args)
    client = ImapClient(config)
    client.connect()
    return client


# --- Command handlers ---

def cmd_folders(args) -> None:
    """List all folders with message counts."""
    client = _get_client(args)
    try:
        folders = client.list_folders()
        results = []
        for folder in sorted(folders):
            status = client.folder_status(folder)
            results.append(status)
        _output(results, args.pretty)
    finally:
        client.disconnect()


def cmd_emails(args) -> None:
    """List emails in a folder (headers only)."""
    client = _get_client(args)
    try:
        results = client.fetch_headers(args.folder, limit=args.limit)
        _output(results, args.pretty)
    finally:
        client.disconnect()


def cmd_read(args) -> None:
    """Read a single email by UID."""
    client = _get_client(args)
    try:
        result = client.fetch_email(args.uid, args.folder)
        if result is None:
            _error(f"UID {args.uid} not found in {args.folder}")
            return
        _output(result, args.pretty)
    finally:
        client.disconnect()


def cmd_search(args) -> None:
    """Search a folder for emails matching a text query."""
    client = _get_client(args)
    try:
        results = client.search_text(args.folder, args.query)
        _output(results, args.pretty)
    finally:
        client.disconnect()


def cmd_move(args) -> None:
    """Move an email to another folder."""
    client = _get_client(args)
    try:
        client.move_email(args.uid, args.folder, args.dest)
        _output({"ok": True, "action": "move", "uid": args.uid,
                 "from": args.folder, "to": args.dest}, args.pretty)
    finally:
        client.disconnect()


def cmd_copy(args) -> None:
    """Copy an email to another folder."""
    client = _get_client(args)
    try:
        client.copy_email(args.uid, args.folder, args.dest)
        _output({"ok": True, "action": "copy", "uid": args.uid,
                 "from": args.folder, "to": args.dest}, args.pretty)
    finally:
        client.disconnect()


def cmd_delete(args) -> None:
    """Delete an email by UID."""
    client = _get_client(args)
    try:
        client.delete_email(args.uid, args.folder)
        _output({"ok": True, "action": "delete", "uid": args.uid,
                 "folder": args.folder}, args.pretty)
    finally:
        client.disconnect()


def cmd_flag(args) -> None:
    """Add or remove flags on an email."""
    client = _get_client(args)
    try:
        current = client.flag_email(args.uid, args.folder, args.flags, args.action)
        _output({"ok": True, "uid": args.uid, "folder": args.folder,
                 "action": args.action, "flags_changed": args.flags,
                 "flags_current": current}, args.pretty)
    finally:
        client.disconnect()


def cmd_create_folder(args) -> None:
    """Create a folder."""
    client = _get_client(args)
    try:
        created = client.create_folder(args.folder)
        _output({"ok": True, "folder": args.folder,
                 "created": created, "existed": not created}, args.pretty)
    finally:
        client.disconnect()


def cmd_delete_folder(args) -> None:
    """Delete a folder."""
    client = _get_client(args)
    try:
        deleted = client.delete_folder(args.folder)
        if not deleted:
            _error(f"Folder does not exist: {args.folder}")
            return
        _output({"ok": True, "folder": args.folder, "deleted": True}, args.pretty)
    finally:
        client.disconnect()


def cmd_watch(args) -> None:
    """Watch folders for new emails using IMAP IDLE, emitting NDJSON events."""
    config = _get_config(args)
    folders = args.folders if args.folders else ["INBOX"]
    watcher = ImapWatcher(config, folders, full=args.full)

    try:
        asyncio.run(watcher.watch())
    except KeyboardInterrupt:
        pass  # Signal handler in watcher.watch() handles graceful shutdown


def cmd_raw(args) -> None:
    """Fetch raw RFC822 email bytes (for piping/saving)."""
    client = _get_client(args)
    try:
        raw = client.fetch_raw(args.uid, args.folder)
        if raw is None:
            _error(f"UID {args.uid} not found in {args.folder}")
            return
        sys.stdout.buffer.write(raw)
    finally:
        client.disconnect()


# --- CLI structure ---

EPILOG = """\
environment variables:
  IMAP_HOST       IMAP server hostname
  IMAP_PORT       IMAP server port (default: 993)
  IMAP_USERNAME   IMAP login username
  IMAP_PASSWORD   IMAP login password (or use --password-file)
  IMAP_SSL        Use SSL (default: true, set to false/0/no to disable)

All commands output JSON to stdout (except 'raw' which outputs bytes).
The 'watch' command outputs newline-delimited JSON (NDJSON) events.
"""


def _add_connection_args(parser: argparse.ArgumentParser) -> None:
    """Add IMAP connection flags to a parser."""
    conn = parser.add_argument_group("connection")
    conn.add_argument("--host", help="IMAP server hostname (or IMAP_HOST)")
    conn.add_argument("--port", type=int, help="IMAP server port (or IMAP_PORT)")
    conn.add_argument("--username", help="IMAP username (or IMAP_USERNAME)")
    conn.add_argument("--password-file",
                       help="File containing IMAP password (use - for stdin)")
    conn.add_argument("--no-ssl", dest="ssl", action="store_false", default=None,
                       help="Disable SSL")
    parser.add_argument("--pretty", "-p", action="store_true",
                        help="Pretty-print JSON output")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="imap-tool",
        description="IMAP command-line tool for agents and automation",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_connection_args(parser)
    sub = parser.add_subparsers(dest="command", help="command")

    # folders
    p = sub.add_parser("folders",
        help="List all folders with message counts",
        description="List all IMAP folders. Returns: [{folder, messages, recent, unseen}, ...]")
    _add_connection_args(p)

    # emails
    p = sub.add_parser("emails",
        help="List emails in a folder (headers only)",
        description="List emails in FOLDER. Returns: [{uid, message_id, subject, from, to, date, flags}, ...]")
    p.add_argument("folder", help="Folder name (e.g. INBOX)")
    p.add_argument("--limit", "-n", type=int, default=50, help="Max emails (default: 50)")
    _add_connection_args(p)

    # read
    p = sub.add_parser("read",
        help="Read a single email (full content)",
        description="Fetch and parse email by UID. Returns: {uid, message_id, subject, from, to, date, body, attachments, flags}")
    p.add_argument("folder", help="Folder name")
    p.add_argument("uid", type=int, help="Email UID")
    _add_connection_args(p)

    # raw
    p = sub.add_parser("raw",
        help="Fetch raw RFC822 email bytes",
        description="Output raw email bytes to stdout (for piping to file or another tool)")
    p.add_argument("folder", help="Folder name")
    p.add_argument("uid", type=int, help="Email UID")
    _add_connection_args(p)

    # search
    p = sub.add_parser("search",
        help="Search emails by text query",
        description="Search FOLDER for QUERY in subject/body/headers (IMAP TEXT search). Returns: [{uid, message_id, subject, from, date, flags}, ...]")
    p.add_argument("folder", help="Folder to search")
    p.add_argument("query", help="Search text")
    _add_connection_args(p)

    # move
    p = sub.add_parser("move",
        help="Move an email to another folder",
        description="Move email by UID from FOLDER to DEST. Creates DEST if needed.")
    p.add_argument("folder", help="Source folder")
    p.add_argument("uid", type=int, help="Email UID")
    p.add_argument("dest", help="Destination folder")
    _add_connection_args(p)

    # copy
    p = sub.add_parser("copy",
        help="Copy an email to another folder",
        description="Copy email by UID from FOLDER to DEST. Creates DEST if needed.")
    p.add_argument("folder", help="Source folder")
    p.add_argument("uid", type=int, help="Email UID")
    p.add_argument("dest", help="Destination folder")
    _add_connection_args(p)

    # delete
    p = sub.add_parser("delete",
        help="Delete an email by UID",
        description="Mark email as \\Deleted and expunge it from FOLDER.")
    p.add_argument("folder", help="Folder name")
    p.add_argument("uid", type=int, help="Email UID")
    _add_connection_args(p)

    # flag
    p = sub.add_parser("flag",
        help="Add or remove flags on an email",
        description="Modify flags on email by UID. Standard flags: \\Seen, \\Flagged, \\Answered, \\Draft. Returns current flags after change.")
    p.add_argument("folder", help="Folder name")
    p.add_argument("uid", type=int, help="Email UID")
    p.add_argument("action", choices=["add", "remove"], help="Add or remove flags")
    p.add_argument("flags", nargs="+", help="Flags (e.g. \\\\Seen \\\\Flagged)")
    _add_connection_args(p)

    # create-folder
    p = sub.add_parser("create-folder",
        help="Create a folder",
        description="Create FOLDER on the IMAP server. No-op if it already exists.")
    p.add_argument("folder", help="Folder name to create")
    _add_connection_args(p)

    # delete-folder
    p = sub.add_parser("delete-folder",
        help="Delete a folder",
        description="Delete FOLDER from the IMAP server.")
    p.add_argument("folder", help="Folder name to delete")
    _add_connection_args(p)

    # mcp
    p = sub.add_parser("mcp",
        help="Run as MCP stdio server (persistent connection, tool discovery)",
        description="""\
Run imap-tool as a Model Context Protocol (MCP) server on stdin/stdout.

Exposes all IMAP operations as MCP tools with typed schemas for agent
tool discovery. Maintains a persistent IMAP connection across calls.

Configure in Claude Desktop or any MCP client:
  {"command": "imap-tool", "args": ["mcp"]}

Requires IMAP_HOST, IMAP_USERNAME, IMAP_PASSWORD environment variables.""")

    # watch
    p = sub.add_parser("watch",
        help="Watch folders for new emails (IMAP IDLE, outputs NDJSON events)",
        description="""\
Monitor folders using IMAP IDLE for real-time email arrival.
Outputs newline-delimited JSON events to stdout:

  {"event": "started", "folders": ["INBOX"]}
  {"event": "connected", "folder": "INBOX", "host": "..."}
  {"event": "new_email", "uid": 123, "folder": "INBOX", "subject": "...", "from": "..."}
  {"event": "error", "folder": "INBOX", "error": "...", "retry_in": 5}
  {"event": "stopped"}

With --full, new_email events include the complete parsed email body and attachments.
Auto-reconnects with exponential backoff on connection failures.""")
    p.add_argument("folders", nargs="*", default=["INBOX"],
                   help="Folders to watch (default: INBOX)")
    p.add_argument("--full", action="store_true",
                   help="Include full email body in new_email events (default: headers only)")
    _add_connection_args(p)

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(0)

    # MCP server runs separately — no connection args needed at parse time
    if args.command == "mcp":
        from .mcp_server import run_mcp_server
        run_mcp_server()
        return

    commands = {
        "folders": cmd_folders,
        "emails": cmd_emails,
        "read": cmd_read,
        "raw": cmd_raw,
        "search": cmd_search,
        "move": cmd_move,
        "copy": cmd_copy,
        "delete": cmd_delete,
        "flag": cmd_flag,
        "create-folder": cmd_create_folder,
        "delete-folder": cmd_delete_folder,
        "watch": cmd_watch,
    }

    handler = commands.get(args.command)
    if handler is None:
        parser.print_help()
        sys.exit(1)

    try:
        handler(args)
    except KeyboardInterrupt:
        sys.exit(130)
    except ValueError as e:
        _error(str(e))
    except Exception as e:
        msg = str(e)
        msg_lower = msg.lower()
        if "LOGIN" in msg or "authentication" in msg_lower:
            _error("IMAP login failed — check IMAP_USERNAME and IMAP_PASSWORD")
        elif isinstance(e, (OSError, ConnectionError)) or \
                any(w in msg_lower for w in ("connect", "socket", "getaddrinfo", "timed out")):
            _error("Connection failed — check IMAP_HOST and network")
        else:
            _error(f"{type(e).__name__}: {msg[:200]}")
