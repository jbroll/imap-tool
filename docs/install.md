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

`serve` takes all settings from the environment and exits naming the first variable that is missing or invalid. A `CREDENTIALS_DB` whose directory is missing or not writable counts as invalid.

| Variable | Value |
|---|---|
| `MCP_RESOURCE_URL` | `https://mailbox.rkroll.com/mcp` |
| `OAUTH_ISSUER` | `https://auth.rkroll.com` |
| `ALLOWED_USERS` | comma-separated emails allowed to sign in |
| `RESOURCE_KEY_JWK` | private X25519 JWK JSON, from `imap-tool keygen` |
| `CREDENTIALS_DB` | `/var/lib/imap-tool/data/credentials.db` |
| `IMAP_SERVERS` | comma-separated `imaps://host:port`, e.g. `imaps://imap.purelymail.com:993`. `imap://` (no TLS) is accepted only for loopback hosts. |
| `SETUP_CLIENT_ID` | the setup page's OAuth `client_id`. Default `<origin of MCP_RESOURCE_URL>/oauth/client.json` |

`serve` does not read `IMAP_HOST`, `IMAP_USERNAME` or `IMAP_PASSWORD`. Each allowed user enters their own IMAP login on the setup page, and reads only that mailbox.

`--listen-host` (default `127.0.0.1`) and `--listen-port` (default 3030) set the listen address.

### Resource key

`imap-tool keygen` prints two lines of JSON with the same random `kid`. The first, the private JWK, is `RESOURCE_KEY_JWK` in `secrets.env`. The second, the public JWK, goes in simple-oauth's `deploy/config.json` under `resourceKeys`, keyed by `https://mailbox.rkroll.com/mcp`. simple-oauth then adds the user's key to every access token for this resource. A new key pair must reach both places at the same time: the private half in `RESOURCE_KEY_JWK` and the public half in `resourceKeys`. Stored logins stay readable, because the key pair only protects the user's key in transit. A new `RESOURCE_KEY_SECRET` in simple-oauth changes every user's key, so every stored login becomes unreadable and each user enters theirs again at `/setup`.

### Setup page

`https://mailbox.rkroll.com/setup` signs the user in through `OAUTH_ISSUER`, then shows a form for the IMAP server (one of `IMAP_SERVERS`), username and password. Saving tests the login with a 15-second timeout and stores it only if it works. The page also deletes a stored login. simple-oauth fetches the client document from `/oauth/client.json` and treats it as first-party, so no consent screen appears. A client registered through `SETUP_CLIENT_ID` gets the consent screen.

### secrets.env

Put the variables in `secrets.env` in the repo root, one `KEY=value` per line. It is gitignored. deploy.sh copies it to `/etc/imap-tool.env` (root-owned, mode 600), and the service loads it as an environment file under runit and systemd.

The deployed service reads each line literally and strips one pair of matching quotes. Never load the file with a shell `.` or `source`: `$`, backticks and quotes in a value would be interpreted. To run the server locally with the same values:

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
2. simple-oauth: `https://mailbox.rkroll.com` in `origins` and the public resource key in `resourceKeys` in `simple-oauth/deploy/config.json`, and `RESOURCE_KEY_SECRET` in its `secrets.env`, deployed to auth.rkroll.com. simple-oauth refuses a resource whose origin is not listed.
3. Port 3030 free in `/var/lib/deploy.sh/ports/` on the VPS.

### Deploy

From the repo root:

```bash
../deploy.sh/deploy.sh init .     # first deploy: Let's Encrypt, Apache, service
../deploy.sh/deploy.sh update .   # code or secrets.env changes
```

`deploy.conf` sets the host, the Apache proxy rule `/:3030:/`, and the service (`serve --listen-port 3030`, restart on failure, strict systemd protection, runs as the `imap-tool` user). Strict protection makes `/var` read-only, so `BINARY_SERVICE_READ_WRITE_PATHS` opens `/var/lib/imap-tool/data` for `CREDENTIALS_DB`.

### Cutover

1. Deploy simple-oauth with `resourceKeys`. The running imap-tool ignores the extra token claim, so it keeps working until imap-tool is deployed.
2. Wait at least 15 minutes, so the existing connector's access token has expired and been refreshed by the new simple-oauth, then call `mailbox_summary` through the connector. It must still answer.
3. Remove `IMAP_HOST`, `IMAP_USERNAME` and `IMAP_PASSWORD` from `secrets.env`. `serve` no longer reads them, but deploy.sh copies the whole file to `/etc/imap-tool.env`, so the plaintext password would stay on the VPS.
4. Deploy imap-tool.
5. On the VPS itself, fetch the setup client document. It must print the JSON metadata document:

   ```bash
   curl -s https://mailbox.rkroll.com/oauth/client.json
   ```

   simple-oauth fetches it from there, and refuses a host that resolves to a loopback or private address. If the fetch fails, register a client instead:

   ```bash
   curl -s https://auth.rkroll.com/register -H 'Content-Type: application/json' \
     -d '{"client_name":"Mailbox setup","redirect_uris":["https://mailbox.rkroll.com/setup/callback"]}'
   ```

   Set `SETUP_CLIENT_ID` in `secrets.env` to the `client_id` it returns and deploy imap-tool again. With a registered client, simple-oauth shows a consent page at the first sign-in.

6. Each user, the owner included, enters their login at `/setup`.

### Smoke checks

An unauthenticated request returns 401 with a `WWW-Authenticate` header whose `resource_metadata` points at the protected-resource document:

```bash
curl -si https://mailbox.rkroll.com/mcp -X POST
```

The protected-resource metadata lists `https://auth.rkroll.com` in `authorization_servers`:

```bash
curl -s https://mailbox.rkroll.com/.well-known/oauth-protected-resource/mcp
```

Open `https://mailbox.rkroll.com/setup`, sign in and save your IMAP login. Then add the connector and call `mailbox_summary`:

```bash
claude mcp add --transport http mailbox https://mailbox.rkroll.com/mcp
```

### Upgrade

Run `make build`, then `deploy.sh update .`.
