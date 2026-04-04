# CLAUDE.md

## Quick Start

```bash
source venv/bin/activate
pip install -e ".[dev]"

export IMAP_HOST="imap.example.com"
export IMAP_USERNAME="user@example.com"
export IMAP_PASSWORD="secret"
```

## Testing

```bash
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

## Usage Modes

### CLI (one-shot JSON commands)
```bash
imap-tool folders
imap-tool emails INBOX --limit 10
imap-tool read INBOX 42
imap-tool search INBOX "invoice"
imap-tool move INBOX 42 Archive
imap-tool watch INBOX --full
```

### MCP server (persistent connection, tool discovery)
```bash
imap-tool mcp   # stdio server for Claude Desktop / MCP clients
```

## Design Principles

- **JSON output** — all CLI commands emit JSON to stdout for machine consumption
- **MCP server** — `imap-tool mcp` exposes the same operations as MCP tools with typed schemas, persistent connection
- **No database** — stateless, operates directly on IMAP
- **Env + flags** — connection config from IMAP_HOST/USERNAME/PASSWORD env vars, overridable with --host/--username/--password-file flags
- **Non-destructive reads** — all fetches use BODY.PEEK[] to avoid marking as read
- **Event-driven watch** — `watch` command uses IMAP IDLE, emits NDJSON events, auto-reconnects with exponential backoff
