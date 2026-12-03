# Install and deploy

## Local install

Python 3.11 or newer.

```bash
python -m venv venv
source venv/bin/activate
pip install -e ".[mcp]"   # CLI and MCP servers
pip install -e ".[dev]"   # adds pytest
```

The CLI and the stdio MCP server read `IMAP_HOST`, `IMAP_USERNAME`, `IMAP_PASSWORD`, `IMAP_PORT` (default 993) and `IMAP_SSL` (default true). See the README.

## Remote connector

`imap-tool serve` runs a read-only MCP server over streamable HTTP at `/mcp`, bound to `127.0.0.1:3030`. Apache terminates TLS and proxies `https://mailbox.rkroll.com/mcp` to it. Sign-in goes through `https://auth.rkroll.com` (simple-oauth). Only the six read tools are registered. [architecture.md](architecture.md) covers the token checks and design.

### Configuration

`serve` takes all settings from the environment and exits with the name of the first missing variable.

| Variable | Value |
|---|---|
| `IMAP_HOST` | IMAP server, for example `imap.purelymail.com` |
| `IMAP_USERNAME` | mailbox login |
| `IMAP_PASSWORD` | an app password used only by this connector |
| `MCP_RESOURCE_URL` | `https://mailbox.rkroll.com/mcp` |
| `OAUTH_ISSUER` | `https://auth.rkroll.com` |
| `ALLOWED_USERS` | comma-separated emails allowed to sign in |

Every allowed user reads the one `IMAP_USERNAME` mailbox: adding someone's address gives them this mailbox, not theirs.

`--listen-host` (default `127.0.0.1`) and `--listen-port` (default 3030) set the listen address.

### secrets.env

Put the six variables in `secrets.env` in the repo root, one `KEY=value` per line. It is gitignored. deploy.sh copies it to `/etc/imap-tool.env` (root-owned, mode 600), and the service loads it as an environment file under runit and systemd.

The deployed service reads each line literally and strips one pair of matching quotes. Never load the file with a shell `.` or `source`: `$`, backticks and quotes in a password would be interpreted. To run the server locally with the same values:

```bash
python3 -c 'import os,sys; os.environ.update(l.rstrip("\n").split("=",1) for l in open("secrets.env") if "=" in l and l[0]!="#"); os.execvp("venv/bin/imap-tool",["imap-tool","serve"])'
```

This does not strip quotes, so leave the values unquoted for local runs. For a local run set `MCP_RESOURCE_URL` to the URL clients will use.

### Build

```bash
make build
```

Installs the package and its dependencies for Python 3.13 on x86_64 Linux into `build/lib`, matching the VPS, and writes the `build/imap-tool` wrapper. Override with `make build VPS_PYTHON=3.12` if the VPS Python changes. `secrets.env` is not copied into `build/`.

### Prerequisites

1. DNS: an A record for `mailbox.rkroll.com` pointing at `rkr-blog.rkroll.com`, in place before the letsencrypt step.
2. simple-oauth: `https://mailbox.rkroll.com` in `origins` in `simple-oauth/deploy/config.json`, deployed to auth.rkroll.com. simple-oauth refuses a resource whose origin is not listed.
3. Port 3030 free in `/var/lib/deploy.sh/ports/` on the VPS.

### Deploy

From the repo root:

```bash
../deploy.sh/deploy.sh init .     # first deploy: Let's Encrypt, Apache, service
../deploy.sh/deploy.sh update .   # code or secrets.env changes
```

`deploy.conf` sets the host, the Apache proxy rule `/:3030:/`, and the service (`serve --listen-port 3030`, restart on failure, strict systemd protection, runs as the `imap-tool` user).

### Smoke checks

An unauthenticated request returns 401 with a `WWW-Authenticate` header whose `resource_metadata` points at the protected-resource document:

```bash
curl -si https://mailbox.rkroll.com/mcp -X POST
```

The protected-resource metadata lists `https://auth.rkroll.com` in `authorization_servers`:

```bash
curl -s https://mailbox.rkroll.com/.well-known/oauth-protected-resource/mcp
```

Then add the connector and call `mailbox_summary`:

```bash
claude mcp add --transport http mailbox https://mailbox.rkroll.com/mcp
```

### Upgrade

Run `make build`, then `deploy.sh update .`.
