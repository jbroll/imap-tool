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
    """List folders, optionally with per-folder counts."""
    client = _get_client(args)
    try:
        names = sorted(client.list_folders())
        if not args.with_status:
            _output([{"folder": n} for n in names], args.pretty)
            return
        results = []
        for folder in names:
            try:
                status = client.folder_status(folder)
            except Exception:
                continue
            if args.non_empty and status["messages"] == 0:
                continue
            results.append(status)
        _output(results, args.pretty)
    finally:
        client.disconnect()


def cmd_emails(args) -> None:
    """List emails in a folder (headers only)."""
    client = _get_client(args)
    try:
        results = client.fetch_headers(
            args.folder,
            limit=args.limit,
            order=args.order,
            unseen=args.unseen or None,
            since=args.since,
            before=args.before,
        )
        _output(results, args.pretty)
    finally:
        client.disconnect()


def cmd_read(args) -> None:
    """Read a single email by UID."""
    client = _get_client(args)
    try:
        cap = args.max_body_chars if args.max_body_chars > 0 else None
        result = client.fetch_email(
            args.uid, args.folder,
            max_body_chars=cap,
            include_attachments=not args.no_attachments,
        )
        if result is None:
            _error(f"UID {args.uid} not found in {args.folder}")
            return
        _output(result, args.pretty)
    finally:
        client.disconnect()


def cmd_search(args) -> None:
    """Structured IMAP search (from/to/subject/since/...)."""
    client = _get_client(args)
    try:
        results = client.search_structured(
            args.folder,
            limit=args.limit,
            order=args.order,
            text=args.query,
            from_=args.from_,
            to=args.to,
            subject=args.subject,
            since=args.since,
            before=args.before,
            unseen=args.unseen or None,
            flagged=args.flagged,
            answered=args.answered,
            larger=args.larger,
            smaller=args.smaller,
        )
        _output(results, args.pretty)
    finally:
        client.disconnect()


def cmd_summary(args) -> None:
    """Mailbox summary (totals + per-folder counts)."""
    client = _get_client(args)
    try:
        _output(client.mailbox_summary(non_empty_only=args.non_empty_only), args.pretty)
    finally:
        client.disconnect()


def cmd_flag(args) -> None:
    """Add or remove flags on one or more emails."""
    client = _get_client(args)
    try:
        if len(args.uids) == 1:
            current = client.flag_email(args.uids[0], args.folder, args.flags, args.action)
            _output({"ok": True, "uid": args.uids[0], "folder": args.folder,
                     "action": args.action, "flags_changed": args.flags,
                     "flags_current": current}, args.pretty)
        else:
            current = client.flag_emails(args.uids, args.folder, args.flags, args.action)
            _output({"ok": True, "folder": args.folder, "action": args.action,
                     "flags_changed": args.flags, "flags_current": current}, args.pretty)
    finally:
        client.disconnect()


def cmd_move(args) -> None:
    """Move one or more emails to another folder."""
    client = _get_client(args)
    try:
        if len(args.uids) == 1:
            client.move_email(args.uids[0], args.folder, args.dest)
        else:
            client.move_emails(args.uids, args.folder, args.dest)
        _output({"ok": True, "action": "move", "uids": args.uids,
                 "from": args.folder, "to": args.dest}, args.pretty)
    finally:
        client.disconnect()


def cmd_copy(args) -> None:
    """Copy one or more emails to another folder."""
    client = _get_client(args)
    try:
        if len(args.uids) == 1:
            client.copy_email(args.uids[0], args.folder, args.dest)
        else:
            client.copy_emails(args.uids, args.folder, args.dest)
        _output({"ok": True, "action": "copy", "uids": args.uids,
                 "from": args.folder, "to": args.dest}, args.pretty)
    finally:
        client.disconnect()


def cmd_delete(args) -> None:
    """Delete one or more emails."""
    client = _get_client(args)
    try:
        if len(args.uids) == 1:
            client.delete_email(args.uids[0], args.folder)
        else:
            client.delete_emails(args.uids, args.folder)
        _output({"ok": True, "action": "delete", "uids": args.uids,
                 "folder": args.folder}, args.pretty)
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


def cmd_fetch_attachment(args) -> None:
    """Fetch an attachment's raw bytes to stdout."""
    client = _get_client(args)
    try:
        result = client.fetch_attachment(args.uid, args.folder, args.filename)
        if result is None:
            _error(f"Attachment {args.filename!r} not found on UID {args.uid} in {args.folder}")
            return
        sys.stdout.buffer.write(result["content_bytes"])
    finally:
        client.disconnect()


def cmd_append(args) -> None:
    """Append raw RFC822 bytes (from file or stdin) to a folder."""
    client = _get_client(args)
    try:
        if args.file == "-":
            raw = sys.stdin.buffer.read()
        else:
            with open(args.file, "rb") as f:
                raw = f.read()
        uid = client.append_email(args.folder, raw, tuple(args.flags or ()))
        _output({"ok": True, "folder": args.folder, "uid": uid}, args.pretty)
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
        help="List folders (optionally with message counts)",
        description="List all IMAP folders. Use --status to include messages/recent/unseen.")
    p.add_argument("--status", dest="with_status", action="store_true",
                   help="Include per-folder counts (one STATUS call per folder)")
    p.add_argument("--non-empty", action="store_true",
                   help="With --status, skip empty folders")
    _add_connection_args(p)

    # summary
    p = sub.add_parser("summary",
        help="Mailbox summary (totals + per-folder counts)",
        description="Aggregate folder status across the mailbox.")
    p.add_argument("--all", dest="non_empty_only", action="store_false",
                   help="Include empty folders (default: non-empty only)")
    p.set_defaults(non_empty_only=True)
    _add_connection_args(p)

    # emails
    p = sub.add_parser("emails",
        help="List emails in a folder (headers only)",
        description="List emails in FOLDER. Returns: [{uid, message_id, subject, from, to, date, flags}, ...]")
    p.add_argument("folder", help="Folder name (e.g. INBOX)")
    p.add_argument("--limit", "-n", type=int, default=50, help="Max emails (default: 50)")
    p.add_argument("--unseen", action="store_true", help="Only unread messages")
    p.add_argument("--since", help="ISO date (YYYY-MM-DD) — messages on/after")
    p.add_argument("--before", help="ISO date (YYYY-MM-DD) — messages strictly before")
    p.add_argument("--order", choices=["newest", "oldest"], default="newest",
                   help="Sort order (default: newest first)")
    _add_connection_args(p)

    # read
    p = sub.add_parser("read",
        help="Read a single email (full content)",
        description="Fetch and parse email by UID. Non-destructive.")
    p.add_argument("folder", help="Folder name")
    p.add_argument("uid", type=int, help="Email UID")
    p.add_argument("--max-body-chars", type=int, default=0,
                   help="Truncate body to N chars (default: 0 = no limit)")
    p.add_argument("--no-attachments", action="store_true",
                   help="Omit attachment metadata from result")
    _add_connection_args(p)

    # raw
    p = sub.add_parser("raw",
        help="Fetch raw RFC822 email bytes",
        description="Output raw email bytes to stdout (for piping to file or another tool)")
    p.add_argument("folder", help="Folder name")
    p.add_argument("uid", type=int, help="Email UID")
    _add_connection_args(p)

    # attachment
    p = sub.add_parser("attachment",
        help="Fetch a single attachment's raw bytes",
        description="Output attachment bytes to stdout (pipe to a file).")
    p.add_argument("folder", help="Folder name")
    p.add_argument("uid", type=int, help="Email UID")
    p.add_argument("filename", help="Attachment filename")
    _add_connection_args(p)

    # search (structured)
    p = sub.add_parser("search",
        help="Structured IMAP search (from/to/subject/since/...)",
        description="All filters combine with AND. Dates are ISO 8601 (YYYY-MM-DD).")
    p.add_argument("folder", help="Folder to search")
    p.add_argument("query", nargs="?", default=None,
                   help="Free-text search (IMAP TEXT)")
    p.add_argument("--from", dest="from_", help="FROM header substring")
    p.add_argument("--to", help="TO header substring")
    p.add_argument("--subject", help="SUBJECT substring")
    p.add_argument("--since", help="ISO date (YYYY-MM-DD) — messages on/after")
    p.add_argument("--before", help="ISO date (YYYY-MM-DD) — messages strictly before")
    p.add_argument("--unseen", action="store_true", help="Only unread")
    p.add_argument("--flagged", dest="flagged", action="store_const", const=True,
                   default=None, help="Only flagged/starred")
    p.add_argument("--unflagged", dest="flagged", action="store_const", const=False,
                   help="Only unflagged")
    p.add_argument("--answered", dest="answered", action="store_const", const=True,
                   default=None, help="Only answered/replied")
    p.add_argument("--unanswered", dest="answered", action="store_const", const=False,
                   help="Only unanswered")
    p.add_argument("--larger", type=int, help="Size larger than N bytes")
    p.add_argument("--smaller", type=int, help="Size smaller than N bytes")
    p.add_argument("--limit", "-n", type=int, default=100, help="Max results (default: 100)")
    p.add_argument("--order", choices=["newest", "oldest"], default="newest")
    _add_connection_args(p)

    # move / copy
    for name, action_desc in [
        ("move", "Move email(s) to another folder. Creates DEST if needed."),
        ("copy", "Copy email(s) to another folder. Creates DEST if needed."),
    ]:
        p = sub.add_parser(name,
            help=f"{name.capitalize()} email(s) to another folder",
            description=action_desc)
        p.add_argument("folder", help="Source folder")
        p.add_argument("uids", type=int, nargs="+", help="Email UID(s)")
        p.add_argument("dest", help="Destination folder")
        _add_connection_args(p)

    p = sub.add_parser("delete",
        help="Delete email(s) by UID",
        description="Mark email(s) as \\Deleted and expunge from FOLDER.")
    p.add_argument("folder", help="Folder name")
    p.add_argument("uids", type=int, nargs="+", help="Email UID(s)")
    _add_connection_args(p)

    # flag
    p = sub.add_parser("flag",
        help="Add or remove flags on email(s)",
        description="Flags accept friendly aliases (seen, flagged, answered, draft) or IMAP form (\\Seen).")
    p.add_argument("folder", help="Folder name")
    p.add_argument("action", choices=["add", "remove"], help="Add or remove flags")
    p.add_argument("uids", type=int, nargs="+", help="Email UID(s)")
    p.add_argument("--flags", nargs="+", required=True,
                   help="Flag names (e.g. seen flagged, or \\\\Seen \\\\Flagged)")
    _add_connection_args(p)

    # append
    p = sub.add_parser("append",
        help="Append a raw RFC822 email to a folder (APPEND — not send)",
        description="Append a message to FOLDER (e.g. save an agent-composed draft).")
    p.add_argument("folder", help="Target folder")
    p.add_argument("file", help="RFC822 file path, or - for stdin")
    p.add_argument("--flags", nargs="*", default=[],
                   help="Flags to set on the appended message (e.g. \\\\Draft)")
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

    # serve
    p = sub.add_parser("serve",
        help="Run the remote MCP server over OAuth-protected streamable HTTP",
        description="""\
Run the read-only MCP tools over streamable HTTP at /mcp, behind OAuth bearer
tokens issued by OAUTH_ISSUER and restricted to ALLOWED_USERS.

Each user's IMAP login is stored encrypted in CREDENTIALS_DB under a key that
arrives, encrypted to RESOURCE_KEY_JWK, inside their access token.

Requires MCP_RESOURCE_URL, OAUTH_ISSUER, ALLOWED_USERS, RESOURCE_KEY_JWK,
CREDENTIALS_DB and IMAP_SERVERS (comma-separated imaps://host:port; imap://
only for loopback hosts). SETUP_CLIENT_ID defaults to
<origin of MCP_RESOURCE_URL>/oauth/client.json.""")
    p.add_argument("--listen-host", dest="listen_host", default="127.0.0.1",
                   help="Address to bind (default: 127.0.0.1)")
    p.add_argument("--listen-port", dest="listen_port", type=int, default=3030,
                   help="Port to bind (default: 3030)")

    # keygen
    sub.add_parser("keygen",
        help="Generate the X25519 resource key pair for serve",
        description="""\
Print a new X25519 key pair as two lines of JSON: the private JWK for serve's
RESOURCE_KEY_JWK, then the public JWK for simple-oauth's resourceKeys. Both
carry the same random kid.""")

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

    if args.command == "keygen":
        from .resource_key import generate_keypair
        for jwk in generate_keypair():
            print(json.dumps(jwk))
        return

    if args.command == "serve":
        from .remote_server import run_remote_server
        run_remote_server(args.listen_host, args.listen_port)
        return

    commands = {
        "folders": cmd_folders,
        "summary": cmd_summary,
        "emails": cmd_emails,
        "read": cmd_read,
        "raw": cmd_raw,
        "attachment": cmd_fetch_attachment,
        "search": cmd_search,
        "move": cmd_move,
        "copy": cmd_copy,
        "delete": cmd_delete,
        "flag": cmd_flag,
        "append": cmd_append,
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
