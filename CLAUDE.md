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
└── email_utils.py  # Email parsing: headers, body, attachments, MIME decoding
```

## Design Principles

- **JSON output** — all commands emit JSON to stdout for machine consumption
- **No database** — stateless, operates directly on IMAP
- **Env + flags** — connection config from IMAP_HOST/USERNAME/PASSWORD env vars, overridable with --host/--username/--password flags
- **Non-destructive reads** — all fetches use BODY.PEEK[] to avoid marking as read
- **Event-driven watch** — `watch` command uses IMAP IDLE, emits NDJSON events, auto-reconnects with exponential backoff
