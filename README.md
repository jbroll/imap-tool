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

All commands output JSON to stdout, except `raw` and `attachment` (bytes) and `watch` (NDJSON). Use `-p` for pretty-printed output. Errors go to stderr as `{"error": "..."}` with exit status 1. Dates are `YYYY-MM-DD`.

```bash
# List folder names; add per-folder counts with --status
imap-tool folders
imap-tool folders --status --non-empty

# Totals and per-folder counts (non-empty folders unless --all)
imap-tool summary
imap-tool summary --all

# List emails, headers only, newest first (default limit 50)
imap-tool emails INBOX --limit 10
imap-tool emails INBOX --unseen --since 2026-01-01 --before 2026-02-01
imap-tool emails INBOX --order oldest

# Read one email (non-destructive); optionally cap the body or skip attachments
imap-tool read INBOX 42
imap-tool read INBOX 42 --max-body-chars 2000 --no-attachments

# Raw RFC822 bytes, or one attachment's bytes
imap-tool raw INBOX 42 > message.eml
imap-tool attachment INBOX 42 report.pdf > report.pdf

# Search: optional free-text QUERY plus filters, combined with AND (default limit 100)
imap-tool search INBOX "invoice"
imap-tool search INBOX --from billing@vendor.com --subject invoice --since 2026-01-01
imap-tool search INBOX --unseen --flagged --larger 1000000
# also: --to, --before, --unflagged, --answered, --unanswered, --smaller, --limit, --order

# Move, copy, or delete one or more UIDs (move/copy create DEST if needed)
imap-tool move INBOX 42 43 44 Archive
imap-tool copy INBOX 42 Backup
imap-tool delete INBOX 42 43

# Flags: friendly names (seen, read, flagged, starred, answered, replied, draft, deleted)
# or IMAP form (\\Seen); other names are custom keywords
imap-tool flag INBOX add 42 43 --flags seen flagged
imap-tool flag INBOX remove 42 --flags seen

# Append a message to a folder (IMAP APPEND, does not send)
imap-tool append Drafts reply.eml --flags draft
cat reply.eml | imap-tool append Drafts -

# Create/delete folders
imap-tool create-folder Archive/2024
imap-tool delete-folder Archive/2024

# Watch for new emails (IMAP IDLE, outputs NDJSON events)
imap-tool watch INBOX
imap-tool watch INBOX Sent --full
```

`llm.txt` at the repository root is a reference for agents: data shapes, flag names, error codes, and every CLI command and MCP tool with its parameters.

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
| `list_folders` | List folder names; `with_status` adds message/recent/unseen counts |
| `mailbox_summary` | Total messages and unseen across folders, with per-folder counts |
| `list_emails` | List emails in a folder (headers only); filter by `unseen_only`, `since`, `before`; `order` |
| `search_emails` | Structured search: `query`, `from_`, `to`, `subject`, `since`, `before`, `unseen`, `flagged`, `answered`, `larger`, `smaller`; returns `[]` with no filters |
| `read_email` | Read one email by UID; body capped at `max_body_chars` (default 10000, 0 for no limit) |
| `fetch_attachment` | Fetch one attachment by filename, base64-encoded |
| `move_email` / `move_emails` | Move one or many emails to another folder |
| `copy_email` / `copy_emails` | Copy one or many emails to another folder |
| `delete_email` / `delete_emails` | Delete one or many emails (`\Deleted` and expunge) |
| `flag_email` / `flag_emails` | Add or remove flags on one or many emails |
| `mark_read` / `mark_unread` | Add or remove `\Seen` on a list of UIDs |
| `append_email` | Append a base64-encoded RFC822 message to a folder (does not send) |
| `create_folder` | Create an IMAP folder |
| `delete_folder` | Delete an IMAP folder |

Argument and lookup errors are returned as `{"error": "...", "code": "not_found" | "bad_argument", ...}`. IMAP server errors surface as MCP tool errors. If a call fails with a connection error, the server reconnects and retries once.

## Remote connector

`imap-tool serve` runs a read-only MCP server over streamable HTTP with OAuth sign-in through `https://auth.rkroll.com`. It is deployed at `https://mailbox.rkroll.com/mcp`:

```bash
claude mcp add --transport http mailbox https://mailbox.rkroll.com/mcp
```

It registers six tools: `list_folders`, `mailbox_summary`, `list_emails`, `read_email`, `fetch_attachment`, `search_emails`. Write tools are not available remotely. Each signed-in user reads their own mailbox: they enter its login once at `https://mailbox.rkroll.com/setup`, and it is stored encrypted under a key that only their access token carries. Build, configuration and deployment are in [docs/install.md](docs/install.md). Modules, token checks and design decisions are in [docs/architecture.md](docs/architecture.md).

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
├── remote_server.py # `serve`: read-only MCP over streamable HTTP
├── remote_auth.py  # OAuth bearer-token checks, JWKS cache, user-check endpoint
├── remote_setup.py # `/setup` page where each user stores their IMAP login
├── resource_key.py # X25519 resource key, unwraps the per-user key from the token
├── credentials.py  # IMAP logins encrypted under each user's key
├── mailbox_pool.py # one IMAP connection per user for `serve`
└── email_utils.py  # Email parsing: headers, body, attachments, MIME decoding
```

## Dependencies

- [IMAPClient](https://imapclient.readthedocs.io/) — IMAP protocol operations
- [mcp](https://modelcontextprotocol.io/) — MCP server framework, optional (`mcp` extra)
