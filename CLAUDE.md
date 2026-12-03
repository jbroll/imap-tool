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
pytest                                                  # unit tests, no network
SIMPLE_OAUTH_DIR=../simple-oauth pytest -m e2e -v       # end-to-end, unattended
```

The `e2e` test starts greenmail in podman (users `alice@example.test` and
`bob@example.test`), a local simple-oauth with the file mailer, and
`imap-tool serve`, all on 127.0.0.1. It signs both users in through the setup
page and an MCP client, and checks each sees only their own mailbox. It needs
`podman`, `node` (24+) and `SIMPLE_OAUTH_DIR`, and is skipped otherwise.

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

## Usage Modes

### CLI (one-shot JSON commands)
```bash
imap-tool folders --status
imap-tool summary
imap-tool emails INBOX --limit 10 --unseen
imap-tool read INBOX 42 --max-body-chars 2000
imap-tool search INBOX "invoice" --from billing@vendor.com --since 2026-01-01
imap-tool move INBOX 42 43 Archive
imap-tool flag INBOX add 42 --flags seen
imap-tool append Drafts reply.eml --flags draft
imap-tool watch INBOX --full
```

`llm.txt` documents the full CLI and MCP surface. Keep it, `README.md`, and this file in sync with `cli.py`, `mcp_server.py` and `remote_server.py`.

### MCP server (persistent connection, tool discovery)
```bash
imap-tool mcp   # stdio server for Claude Desktop / MCP clients
```

### Remote MCP server (OAuth, streamable HTTP, read tools only)
```bash
imap-tool serve --listen-port 3030   # settings from env; see docs/install.md
imap-tool keygen                     # resource key pair for serve and simple-oauth
```

Design decisions are in `docs/architecture.md`.

## Build and Deploy

```bash
make build                        # build/ for deploy.sh binary_service
../deploy.sh/deploy.sh update .   # deploy to https://mailbox.rkroll.com/mcp
```

Secrets are in `secrets.env` (gitignored): never read it, and never load it with a shell `source`.

## Design Principles

- **JSON output** — all CLI commands emit JSON to stdout for machine consumption
- **MCP server** — `imap-tool mcp` exposes the same operations as MCP tools with typed schemas, persistent connection
- **No database** — the CLI and stdio server operate directly on IMAP. Only `serve` keeps a database, of encrypted per-user logins
- **Env + flags** — connection config from IMAP_HOST/USERNAME/PASSWORD env vars, overridable with --host/--username/--password-file flags
- **Non-destructive reads** — all fetches use BODY.PEEK[] to avoid marking as read
- **Event-driven watch** — `watch` command uses IMAP IDLE, emits NDJSON events, auto-reconnects with exponential backoff
