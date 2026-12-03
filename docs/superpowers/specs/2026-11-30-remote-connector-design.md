# Remote MCP connector: design

## Goal

Claude Duet, a personal assistant app that takes remote MCP connectors by URL
and has no secrets store, gets read and search access to the `john@rkroll.com`
mailbox on Purelymail. Sign-in goes through `https://auth.rkroll.com`
(simple-oauth). The end goal is full mailbox control. This release is
read-only, and a security audit decides when write tools follow.

## Scope / Non-goals

In scope:

- An `imap-tool serve` command that runs the MCP server over streamable HTTP
  with OAuth bearer-token checks and the simple-oauth user check.
- Deployment to the VPS `rkr-blog.rkroll.com` with deploy.sh, at
  `https://mailbox.rkroll.com/mcp`.

Non-goals for this release:

- Write tools (move, copy, delete, flag, mark read/unread, append, create or
  delete folder). They are not registered on the remote server at all.
- Sending mail. It is in `docs/backlog.md`.
- Any change to `imap-tool mcp` (stdio). It keeps every tool.
- Hosting on gpu. The endpoint must be public, and the VPS already holds the
  auth server's signing key, so moving the password home buys nothing.

Anti-goals: the connector must never mark mail read, never log a token, the
password, or message content, and never start with auth disabled.

## Data model

No database. State is the process environment:

| Variable | Value |
|---|---|
| `IMAP_HOST` | `imap.purelymail.com` |
| `IMAP_USERNAME` | `john@rkroll.com` |
| `IMAP_PASSWORD` | a Purelymail app password used only by this connector |
| `MCP_RESOURCE_URL` | `https://mailbox.rkroll.com/mcp` |
| `OAUTH_ISSUER` | `https://auth.rkroll.com` |
| `ALLOWED_USERS` | `john@rkroll.com` (comma-separated list) |

`--host` (default `127.0.0.1`) and `--port` are flags on `serve`.

## Behavior contract

**Tools.** The remote server registers exactly these existing functions from
`imap_tool/mcp_server.py`: `list_folders`, `mailbox_summary`, `list_emails`,
`read_email`, `fetch_attachment`, `search_emails`. `FastMCP.tool()` returns
the undecorated function, so the remote module registers them on its own
`FastMCP` instance with `add_tool`. Behavior and error shapes are those of
the stdio server, including BODY.PEEK reads and reconnect-on-abort.

**Transport.** FastMCP streamable HTTP at path `/mcp`, bound to
`127.0.0.1`, behind the Apache proxy.

**Access tokens.** Every `/mcp` request needs `Authorization: Bearer <jwt>`.
The verifier (a `TokenVerifier` passed to `FastMCP`) accepts the token only
when all of these hold, mirroring `simple-oauth/kit/resource-server.js`:

- header `alg` is `EdDSA` and `typ` is `at+jwt`
- the signature verifies against the key with the header's `kid` from
  `${OAUTH_ISSUER}/jwks.json`
- `iss` equals `OAUTH_ISSUER`
- `aud` is a string equal to `MCP_RESOURCE_URL`
- `exp` is a number later than now minus 30 seconds
- `sub` (the user's email, set by simple-oauth `src/grants.ts:39`) is in
  `ALLOWED_USERS`

The verifier returns the token's scopes; `AuthSettings(required_scopes=["mcp"])`
enforces the scope, which gives the `403` in the Failure contract.

JWKS caching follows the kit: keys cached 10 minutes, an unknown `kid`
triggers a refetch at most once per 30 seconds.

**Protected resource metadata.** Served at both
`/.well-known/oauth-protected-resource/mcp` and
`/.well-known/oauth-protected-resource`:
`{"resource": MCP_RESOURCE_URL, "authorization_servers": [OAUTH_ISSUER],
"scopes_supported": ["mcp"], "bearer_methods_supported": ["header"]}`.

**User check.** `GET /.well-known/oauth-user-check/mcp` with a bearer JWT
whose `typ` is `user-check+jwt`, checked with the same rules as an access
token except `typ` and `scope`. A valid JWT gets `200`,
`Cache-Control: no-store`, body `{"allowed": true|false}` by membership of
`sub` in `ALLOWED_USERS`.

**IMAP connection.** One connection, shared by all calls. Tools run in a
worker thread behind one lock: imapclient is not thread-safe, and a tool
blocking the event loop would stall simple-oauth's user-check request.

**CLI.** `serve`'s `--host`/`--port` are the listen address. They are stored
under different argparse names from the root parser's IMAP `--host`/`--port`,
and `serve` takes the IMAP settings only from the environment.

**Startup.** `imap-tool serve` exits non-zero with a message naming the
missing variable when any variable in the Data model is unset or empty.

## Failure contract

| Condition | Result |
|---|---|
| `/mcp` without a token, or a token failing any rule above | `401`, `WWW-Authenticate: Bearer resource_metadata="https://mailbox.rkroll.com/.well-known/oauth-protected-resource/mcp"` |
| token valid but `scope` lacks `mcp` | `403 insufficient_scope` (SDK default) |
| JWKS fetch fails | the request gets `401`; no cached keys are invented |
| user check: missing or bad JWT | `401`, `Cache-Control: no-store` |
| user check: method other than GET | `405`, `Allow: GET` |
| a write tool name in `tools/call` | the SDK's unknown-tool error |
| IMAP login or network failure inside a tool | same as stdio: one reconnect attempt, then FastMCP's `isError` result `Error executing tool <name>: <exception text>` (my call: parity over new error codes) |
| missing configuration at startup | non-zero exit, no listener |

Logs record method, status, tool name and `sub`. Never the bearer token, the
password, search terms, or message headers or bodies.

## Binding constraints

- `mcp` 1.27.0 is installed in the venv. Its `FastMCP` takes
  `token_verifier`, `auth=AuthSettings(...)` and `custom_route`
  (`mcp/server/fastmcp/server.py:154,174,705`). Raise the `mcp` extra in
  `pyproject.toml` from `>=1.0` to `>=1.27`.
- With `host="127.0.0.1"`, FastMCP turns on Host-header checking that allows
  only localhost (`server.py:178-181`). Behind Apache the Host is
  `mailbox.rkroll.com`, so pass `TransportSecuritySettings` that allows it,
  or every request gets `421`.
- PyJWT 2.12.1 and cryptography 46.0.6 come with `mcp`. Declare
  `pyjwt[crypto]` in the `mcp` extra rather than depending on that.
- simple-oauth accepts a resource only when its origin is listed in
  `origins` (commit 02bd08b replaced the `rkroll.com` suffix rule). Add
  `https://mailbox.rkroll.com` to `simple-oauth/deploy/config.json`, land it,
  and redeploy auth.rkroll.com. It refuses the grant unless the user check
  answers `allowed: true`.
- Current sizes: `mcp_server.py` 463 lines, `cli.py` 566, `client.py` 539. No
  line cap, lint config or git hook is enforced. The gate is `pytest`.
- deploy.sh `binary_service` takes a prebuilt `build/<name>` plus
  `build/lib/` from `make`. `~/src/mailmap/Makefile` is the pattern: it uses
  `uv pip install --target build/lib` for the deploy host's Python version.
  The VPS runs Python 3.13.5 (measured 2026-12-03), so the build pins 3.13.
  imap-tool has no `uv.lock`, so the build cannot use `uv export --frozen`,
  and the existing setuptools `build/` directory is cleared first.
  `.env.production` goes in `.gitignore`.
- deploy.sh copies `.env.production` to `/etc/<APP_NAME>.env`, owned by
  root:root (`modules/binary_service/install.sh:79-82`). The service runs as
  its own system user, not `www-data` or `john`.
- The port must be absent from the VPS registry `/var/lib/deploy.sh/ports/`
  (one file per port). Taken on 2026-12-03: 3000–3006, 3010–3012, 3020,
  8080, 8883. The service uses 3030, set as `BINARY_SERVICE_PORT` so
  binary_service claims it.
- `mailbox.rkroll.com` needs a DNS A record for the VPS before the
  letsencrypt step. The hostname is my call.
- Docs change in the same commit as the code: `README.md`, `CLAUDE.md` and
  `llm.txt` (CLAUDE.md:47 requires them in sync), plus `docs/install.md` for
  the deploy. `/home/john/Install/services.md` gets the new service.

## Testing

- valid token → `tools/list` returns exactly the six read tools
- write tool name → unknown-tool error
- each verifier rule: wrong `alg`, `typ` `user-check+jwt`, bad signature,
  wrong `iss`, `aud` as a list, `aud` mismatch, expired, `sub` not allowed
  → `401`
- missing `mcp` scope → `403`
- IMAP failure after reconnect → `isError` result, same text as stdio
- no token → `401` with the `WWW-Authenticate` value above
- unknown `kid` → one JWKS refetch; second unknown `kid` within 30 s → no
  refetch
- both protected-resource metadata paths → the JSON above
- user check: allowed `sub`, disallowed `sub`, `at+jwt` presented, missing
  token, POST
- request with `Host: mailbox.rkroll.com` → not `421`
- each missing variable → non-zero exit naming it
- `read_email` through the HTTP server leaves `\Seen` unset (fake IMAP client)
- tokens and password absent from captured logs

Tests sign JWTs with a generated Ed25519 key and serve the JWKS from a stub;
no test reaches `auth.rkroll.com` or Purelymail.

## Left to the builder

The module name and split, the port, the systemd hardening settings
`binary_service` supports, and whether the bare-path metadata route comes
from the SDK or a `custom_route`.
