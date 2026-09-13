# imap-tool

Standalone IMAP command-line tool for agents and automation. All commands output JSON. Also runs as an MCP server for AI agent tool discovery.

## Install

Requires Python 3.11+.

```bash
python -m venv venv
source venv/bin/activate
pip install -e .          # CLI only
pip install -e ".[mcp]"   # CLI and MCP server
```

## Configuration

Set IMAP credentials via environment variables:

```bash
export IMAP_HOST="imap.example.com"
export IMAP_USERNAME="user@example.com"
export IMAP_PASSWORD="secret"
```

All connection settings can be overridden with CLI flags (`--host`, `--username`, `--password-file`, `--port`, `--no-ssl`).

| Variable | Default | Description |
|---|---|---|
| `IMAP_HOST` | — | IMAP server hostname |
| `IMAP_PORT` | 993 | IMAP server port |
| `IMAP_USERNAME` | — | Login username |
| `IMAP_PASSWORD` | — | Login password (or use `--password-file`) |
| `IMAP_SSL` | true | Use SSL (set to `false`/`0`/`no` to disable) |

The `--password-file` flag reads a password from a file (or `-` for stdin), avoiding exposure in the process table or shell history. SSL connections enforce TLS 1.2 minimum. A 30-second connection timeout is applied by default.

## CLI Usage

All commands output JSON to stdout. Use `-p` for pretty-printed output.

```bash
# List folders with message counts
imap-tool folders

# List emails in a folder (headers only, default limit 50)
imap-tool emails INBOX --limit 10

# Read a single email by UID (full content, non-destructive)
imap-tool read INBOX 42

# Fetch raw RFC822 bytes (for piping to file or another tool)
imap-tool raw INBOX 42 > message.eml

# Search emails by text (subject, body, headers)
imap-tool search INBOX "invoice"

# Move/copy emails between folders
imap-tool move INBOX 42 Archive
imap-tool copy INBOX 42 Backup

# Delete an email
imap-tool delete INBOX 42

# Manage flags
imap-tool flag INBOX 42 add \\Seen \\Flagged
imap-tool flag INBOX 42 remove \\Seen

# Create/delete folders
imap-tool create-folder Archive/2024
imap-tool delete-folder Archive/2024

# Watch for new emails (IMAP IDLE, outputs NDJSON events)
imap-tool watch INBOX
imap-tool watch INBOX Sent --full
```

## MCP Server

Run as a Model Context Protocol server over stdio for AI agent integration. Requires the `mcp` extra (`pip install -e ".[mcp]"`):

```bash
imap-tool mcp
```

Maintains a persistent IMAP connection across tool calls. Exposes all operations as MCP tools with typed schemas.

### Claude Desktop configuration

```json
{
  "mcpServers": {
    "imap": {
      "command": "imap-tool",
      "args": ["mcp"],
      "env": {
        "IMAP_HOST": "imap.example.com",
        "IMAP_USERNAME": "user@example.com",
        "IMAP_PASSWORD": "secret"
      }
    }
  }
}
```

### MCP Tools

| Tool | Description |
|---|---|
| `list_folders` | List all folders with message counts |
| `list_emails` | List emails in a folder (headers only) |
| `read_email` | Read a single email by UID (full content) |
| `search_emails` | Search folder by text query |
| `move_email` | Move email to another folder |
| `copy_email` | Copy email to another folder |
| `delete_email` | Delete email by UID |
| `flag_email` | Add or remove flags on an email |
| `create_folder` | Create an IMAP folder |
| `delete_folder` | Delete an IMAP folder |

## Watch Mode

The `watch` command uses IMAP IDLE for real-time email monitoring, outputting NDJSON events:

```json
{"event": "started", "folders": ["INBOX"]}
{"event": "connected", "folder": "INBOX", "host": "imap.example.com"}
{"event": "new_email", "uid": 123, "folder": "INBOX", "subject": "...", "from": "..."}
{"event": "error", "folder": "INBOX", "error": "...", "retry_in": 5}
{"event": "stopped"}
```

With `--full`, `new_email` events include the complete parsed body and attachments. Auto-reconnects with exponential backoff on connection failures.

## Design

- **JSON output** — machine-readable output on all commands
- **Non-destructive reads** — all fetches use `BODY.PEEK[]` to avoid marking as read
- **Stateless** — no local database, operates directly on IMAP
- **MCP integration** — persistent connection, typed tool schemas, auto-reconnect

## Development

```bash
pip install -e ".[dev]"
pytest
```

## Project Structure

```
imap_tool/
├── cli.py          # argparse CLI, JSON output, command dispatch
├── client.py       # ImapClient — sync IMAP operations via IMAPClient
├── connection.py   # ImapConfig from env vars / CLI flags
├── listener.py     # ImapWatcher — IDLE-based folder monitoring, NDJSON events
├── mcp_server.py   # MCP stdio server wrapping ImapClient as tools
└── email_utils.py  # Email parsing: headers, body, attachments, MIME decoding
```

## Dependencies

- [IMAPClient](https://imapclient.readthedocs.io/) — IMAP protocol operations
- [mcp](https://modelcontextprotocol.io/) — MCP server framework, optional (`mcp` extra)
