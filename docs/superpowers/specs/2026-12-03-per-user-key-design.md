# Per-user mailbox keys: design

## Goal

`imap-tool serve` becomes multi-user. Each person who signs in through
auth.rkroll.com reaches their own IMAP mailbox. Their IMAP credentials are
stored encrypted on the imap-tool host, and the key that decrypts them is
never stored there. auth.rkroll.com derives a per-user key when it issues an
access token and puts it in the token, encrypted to imap-tool. imap-tool can
open a user's credentials only while serving a request that carries that
user's token.

This is encryption at rest. A copy of imap-tool's database, even together
with imap-tool's private key, decrypts nothing. Someone with root on a host
that runs both services can read everything. Splitting the services onto
separate hosts later closes that without a protocol change.

## Scope / Non-goals

In scope:

- simple-oauth: a master secret, per-resource public keys in config, and an
  `rk` claim in access tokens for those resources. The kit gains a function
  to unwrap `rk`.
- imap-tool: an encrypted credential store, per-user IMAP connections, a
  setup page on the resource's origin where people enter their IMAP login,
  and a `keygen` command.
- An end-to-end test that runs unattended on one machine: a local
  simple-oauth with the file mailer, `imap-tool serve`, and a podman IMAP
  server with two test users.

Non-goals:

- Write tools, SMTP send, background or scheduled work. The service stays
  pull-only and read-only.
- Reducing what simple-oauth stores. That is the next project.
- Rotating the master secret. Rotation orphans every stored credential, so
  people re-enter their login. The docs say so. No tooling.
- Moving the services onto separate hosts.
- Any change to `imap-tool mcp` (stdio) or the CLI's IMAP commands.

Anti-goals: an IMAP password, a per-user key, or a decrypted credential is
never logged or written to disk in plaintext. No IMAP password ever travels
through an MCP tool argument. Without a valid key the service fails closed,
so a user never reaches another user's mailbox.

## Data model

### Keys and secrets

| Name | Where | Value |
|---|---|---|
| Master secret | simple-oauth env `RESOURCE_KEY_SECRET` (`secrets.env`) | 32 random bytes, base64url, no padding |
| Resource public key | simple-oauth `config.json` `resourceKeys` | X25519 public JWK with `kid` |
| Resource private key | imap-tool env `RESOURCE_KEY_JWK` (`secrets.env`) | the matching X25519 private JWK, as one-line JSON |
| Per-user key `K` | only in memory, inside a request | 32 bytes |

`resourceKeys` maps a resource URL to a public JWK:

```json
"resourceKeys": {
  "https://mailbox.rkroll.com/mcp": {"kty": "OKP", "crv": "X25519", "x": "...", "kid": "..."}
}
```

### Per-user key derivation (simple-oauth)

`K = HKDF-SHA256(ikm = master secret, salt = "simple-oauth resource key v1", info = aud + "\n" + sub, L = 32)`

`aud` is the token's resource URL exactly as issued. `sub` is the lowercased
email that simple-oauth already puts in the token. The same person and
resource always give the same `K`. Different resources give unrelated keys.

### The `rk` claim

`rk` is a JWE compact serialization (RFC 7516) of the 32 raw bytes of `K`:

- protected header `{"alg": "ECDH-ES", "enc": "A256GCM", "kid": <resource key kid>, "epk": {"kty": "OKP", "crv": "X25519", "x": <ephemeral public key>}}`
- direct key agreement: the encrypted-key part is empty
- content key from the Concat KDF of RFC 7518 §4.6.2, with `AlgorithmID` `"A256GCM"`, empty `apu` and `apv`, and keydatalen 256
- 96-bit random IV
- AAD is the ASCII of the base64url protected header

It's a standard format, so a resource server in any language can unwrap it.
It sits inside the signed access token, so the token's EdDSA signature
protects its integrity, and JWE gives it confidentiality. simple-oauth adds
`rk` to every access token whose `aud` has an entry in `resourceKeys`, both
at code exchange and at refresh. Other resources' tokens are unchanged.

### Credential store (imap-tool)

SQLite file at `CREDENTIALS_DB`, one table:

`credentials(id TEXT PRIMARY KEY, nonce BLOB NOT NULL, ciphertext BLOB NOT NULL, updated_at INTEGER NOT NULL)`

- `id = base64url(HMAC-SHA256(K, "imap-tool credential id v1"))`. The row
  key comes from `K`, so the table names no one, and imap-tool can find a
  user's row only while holding their `K`.
- The encryption key is `HKDF-SHA256(K, salt = "imap-tool credential v1", info = "", L = 32)`.
- `ciphertext` is AES-256-GCM over the UTF-8 JSON
  `{"server": <IMAP_SERVERS entry>, "username": ..., "password": ...}`, with
  a random 12-byte `nonce` and AAD = `id`.

### imap-tool `serve` environment

| Variable | Value |
|---|---|
| `MCP_RESOURCE_URL` | `https://mailbox.rkroll.com/mcp` |
| `OAUTH_ISSUER` | `https://auth.rkroll.com` |
| `ALLOWED_USERS` | comma-separated emails, as now |
| `RESOURCE_KEY_JWK` | private X25519 JWK JSON |
| `CREDENTIALS_DB` | `/var/lib/imap-tool/data/credentials.db` |
| `IMAP_SERVERS` | comma-separated `imaps://host:port`, e.g. `imaps://imap.purelymail.com:993`. `imap://` (no TLS) is accepted only for loopback hosts. |
| `SETUP_CLIENT_ID` | the setup page's OAuth `client_id`. Default `<origin of MCP_RESOURCE_URL>/oauth/client.json` |

`IMAP_HOST`, `IMAP_USERNAME` and `IMAP_PASSWORD` are no longer read by
`serve`. The deployed `secrets.env` drops them, and the owner enters their
login on the setup page like anyone else.

## Behavior contract

**simple-oauth: config.** `resourceKeys` is optional. Each key must be a
resource whose origin is in `origins`, and each value an X25519 public JWK
with `kty`, `crv` and `x` and a non-empty `kid`. When `resourceKeys` is
non-empty, `RESOURCE_KEY_SECRET` must decode to exactly 32 bytes, or startup
fails naming the variable.

**simple-oauth: tokens.** As in Data model. `issueTokens` in `src/grants.ts`
adds `rk` when `g.resource` is in `resourceKeys`. A new module
`src/resourcekey.ts` holds the derivation and the JWE wrap. The user-check
JWT never carries `rk`.

**Kit.** `kit/resource-server.js` exports
`unwrapResourceKey(rk, privateJwk) -> Buffer`, which is the inverse of the
wrap, with a `.d.ts` entry. It throws on a wrong `alg`/`enc`/`kid`, a bad
tag or a plaintext that isn't 32 bytes. It uses only `node:crypto`.

**imap-tool: token verification.** `ImapAccessToken` gains
`key: bytes | None`. After the existing checks pass, the verifier unwraps
`rk` with `RESOURCE_KEY_JWK`. A missing `rk`, a `kid` that isn't ours, or a
failed unwrap leaves `key = None`. The token still verifies, and the tools
and setup page report the problem (Failure contract), so a server
misconfiguration doesn't send clients into a sign-in loop.

**imap-tool: tools.** The six read tools and their arguments and results are
unchanged. For each call the server:

1. takes `K` from the request's token
2. computes `id`
3. uses the open IMAP connection for `id` if there is one
4. otherwise loads and decrypts the row, logs in, and drops the password
   from memory

Each user's connection has its own lock, so one user's calls are serialized
but different users run in parallel. A connection unused for 300 seconds is
closed the next time any request arrives. There is no background timer. On a
connection error, the server discards the connection and reconnects once
from the stored row with the current request's `K`, as the stdio server
does. The stdio server's module-global client is unchanged. The remote server
supplies the per-request client by a mechanism that leaves `imap-tool mcp`
behaving exactly as now.

**imap-tool: setup page.** It is served on the resource's origin. It runs a
browser OAuth flow against `OAUTH_ISSUER`:

- client `SETUP_CLIENT_ID`
- redirect `<origin>/setup/callback`
- resource `MCP_RESOURCE_URL`, scope `mcp`
- PKCE S256, `prompt=login`

The flow returns a token carrying `rk`.

- `GET /oauth/client.json` serves the client metadata document:
  `client_id` = that URL, `client_name` `"Mailbox setup"`,
  `redirect_uris` [callback], `grant_types` `["authorization_code"]`,
  `response_types` `["code"]`, `token_endpoint_auth_method` `"none"`.
  simple-oauth treats it as first-party, so no consent screen appears.
- `GET /setup` with no valid setup cookie redirects to `/authorize`. The
  `state` and PKCE verifier are kept in process memory for 600 seconds.
- `GET /setup/callback` checks `state`, exchanges the code at
  `<issuer>/token`, discards the refresh token, verifies the access token,
  and sets cookie `setup` to it with `HttpOnly; Secure; SameSite=Strict;
  Path=/setup` and `Max-Age` = seconds until `exp`. It then redirects to
  `/setup`. `Secure` is left off only when the origin is loopback http.
- `GET /setup` with a valid cookie shows:
  - the signed-in email
  - whether a credential is stored, and its `updated_at`
  - a form with the server (a select over `IMAP_SERVERS`, fixed when
    there's one entry), the username (prefilled with `sub`), the password,
    and a CSRF field `HMAC-SHA256(K, "imap-tool setup csrf v1")`
  - a delete button
- `POST /setup` checks the cookie and the CSRF value, then logs in to IMAP
  with the submitted values, with a 15-second timeout. On success it
  encrypts and stores the row, replacing any old one, and closes any open
  connection for `id`. On failure it stores nothing and shows the form with
  the error.
- `POST /setup/delete` checks the cookie and CSRF value, deletes the row and
  closes any connection.
- Every setup response sets `Cache-Control: no-store`. The HTML sets a CSP
  of `default-src 'none'; style-src 'unsafe-inline'; form-action 'self'`.
  The page uses no JavaScript.

**imap-tool: `keygen`.** `imap-tool keygen` prints two lines: the private
JWK JSON for `RESOURCE_KEY_JWK`, and the public JWK JSON for simple-oauth's
`resourceKeys`. Both carry the same random `kid`.

**Logs.** As now, a tool call logs `tool=<name> sub=<sub>`. Setup logs
`setup=<stored|deleted|login_failed> sub=<sub>`. Nothing else from a
request.

## Failure contract

| Condition | Result |
|---|---|
| simple-oauth: `resourceKeys` set, `RESOURCE_KEY_SECRET` missing or not 32 bytes | startup fails, message names the variable |
| simple-oauth: `resourceKeys` entry with origin not in `origins`, or a bad JWK | startup fails, message names the entry |
| token has no `rk`, foreign `kid`, or `rk` fails to unwrap | token accepted with `key=None`. Tools fail with `isError` text `mailbox key unavailable; the server's key configuration does not match the authorization server`. The setup page shows the same text, status 500. |
| `K` present, no stored row | tool `isError` text `no mailbox set up for <sub>; open <origin>/setup` |
| stored row fails to decrypt | tool `isError` text `stored mailbox login cannot be decrypted; enter it again at <origin>/setup` |
| IMAP login fails with stored credentials | tool `isError` text `mailbox login failed; update it at <origin>/setup` |
| setup: no or expired cookie | redirect to `/authorize` |
| setup: `state` unknown or expired at callback | 400 page, no token exchange |
| setup: token exchange fails | 502 page |
| setup: `sub` not in `ALLOWED_USERS` | the token never verifies, so 403 page `not allowed` |
| setup: CSRF value wrong or missing | 403, nothing stored |
| setup: server value not in `IMAP_SERVERS` | 400, nothing stored |
| setup: IMAP login test fails or times out | 200 form with error `login failed`, nothing stored |
| `serve` env: any variable in the table missing, `RESOURCE_KEY_JWK` not an X25519 private JWK, an `IMAP_SERVERS` entry malformed or `imap://` to a non-loopback host | non-zero exit naming the variable |

## Binding constraints

- simple-oauth: Node 24, `node:sqlite`, no build step, `nodemailer` the only
  runtime dependency. All crypto uses `node:crypto` (X25519 `diffieHellman`,
  `hkdfSync`, `aes-256-gcm`). Gate: `npm test`, 162 passing at 9eda03b/d63b69e.
  Sizes: `src/grants.ts` 141 lines, `src/config.ts` 55, `src/keys.ts` 62,
  `kit/resource-server.js` 114. The kit stays plain JS with a hand-written
  `.d.ts` (architecture.md "Why the kit is plain JavaScript").
- simple-oauth client metadata documents must be `https` and resolve to
  public addresses (`src/clients.ts:126-131`), so a local test cannot use
  one. The E2E test registers the setup client through `POST /register`
  with a loopback redirect and passes its id as `SETUP_CLIENT_ID`. It
  answers the consent page that appears for registered clients.
- imap-tool: Python 3.13 on the VPS, local venv 3.14, `mcp>=1.30,<2`,
  `pyjwt[crypto]>=2.10`. Use the `cryptography` package already present
  through `pyjwt[crypto]` for X25519, HKDF, AES-GCM and the Concat KDF
  hash, and declare `cryptography` in the `mcp` extra. No new dependency.
  Gate: `venv/bin/pytest -q`, 206 passing at 72e4978, with no warnings.
  Sizes: `remote_server.py` 144, `remote_auth.py` 149, `mcp_server.py` 463,
  `cli.py` 585.
- Interop: one fixed test vector (master secret, `aud`, `sub`, resource key
  pair, ephemeral key, IV) is checked in both repos, so the Node wrap and
  the Python unwrap provably agree.
- E2E: podman is at `/usr/bin/podman`. The IMAP server is the
  `docker.io/greenmail/standalone` image with two users
  (`alice@example.test`, `bob@example.test`) on plain IMAP, loopback only.
  The E2E test is marked and skipped unless `podman` and `node` exist and
  `SIMPLE_OAUTH_DIR` points at a simple-oauth checkout. The default
  `pytest` run stays network-free.
- Deploy: deploy.sh `binary_service` as now. `secrets.env` gains
  `RESOURCE_KEY_JWK`, `CREDENTIALS_DB` and `IMAP_SERVERS`, and loses
  `IMAP_HOST`, `IMAP_USERNAME` and `IMAP_PASSWORD`. simple-oauth's deployed
  `secrets.env` gains `RESOURCE_KEY_SECRET`, and `deploy/config.json`
  gains `resourceKeys`.
- The VPS runs systemd, and imap-tool's unit has `ProtectSystem=strict`, so
  `/var` is read-only to the service. deploy.sh's `binary_service` gains an
  optional `BINARY_SERVICE_READ_WRITE_PATHS` that renders a
  `ReadWritePaths=` line (absent when unset). imap-tool sets it to
  `/var/lib/imap-tool/data`, the mode-700 service-owned directory the module
  already creates. (Design call: keeps the strict sandbox.)
- Cutover order: simple-oauth deploys first. The old imap-tool ignores the
  extra `rk` claim, so the live mailbox keeps working. imap-tool deploys
  second, and the owner then enters their login at `/setup`. Both deploys
  wait for the owner's go-ahead, since the second depends on the first.
  (Design call: no fallback to env credentials.)
- Docs change with the code. In imap-tool: README.md, llm.txt, CLAUDE.md,
  docs/install.md and docs/architecture.md, replacing the "one deployment,
  one mailbox" section. In simple-oauth: docs/user-manual.md,
  docs/install.md, docs/architecture.md (a "Why resource keys" section) and
  the kit's `.d.ts`.

## Testing

simple-oauth (`npm test`):
- the derivation is deterministic, and differs per `sub` and per `aud`
- wrap then `unwrapResourceKey` round-trips
- the shared test vector produces the expected `rk` plaintext
- unwrap rejects a wrong `kid`, a tampered tag and a non-32-byte plaintext
- a token for a configured resource carries `rk`, at exchange and at refresh
- a token for an unconfigured resource has no `rk`
- the user-check JWT has no `rk`
- the config errors in the Failure contract

imap-tool unit (`pytest`):
- the shared test vector unwraps to the expected `K`
- the verifier sets `key`, and sets `key=None` for a missing `rk`, a foreign `kid` and a bad tag
- the credential round trip, and a different `K` can't read a row
- `id` differs per `K`
- the database file contains neither the username nor the password nor the `sub`
- each tool-error row in the Failure contract
- two users' calls run on separate connections and both succeed
- the idle connection closes after 300 s on the next request
- setup: a redirect with no cookie, a state mismatch, CSRF missing or wrong, a server not in the list, a failed login stores nothing, a successful login stores and replaces, delete
- setup: cookie attributes, `no-store` and the CSP
- `keygen` output parses and the two halves match
- each `serve` env error

E2E (marked, unattended):
1. Start greenmail via podman with alice and bob, and seed one distinct message in each INBOX.
2. Start a local simple-oauth with the file mailer and `resourceKeys`.
3. Start `imap-tool serve` against both.
4. For each user, script the setup page sign-in (the code read from the outbox) and store their login.
5. Script an MCP client sign-in for each user.
6. Check that `list_emails` returns only that user's seeded message.
7. Delete alice's row and check that her next call gets the `no mailbox` error.
8. Check that a copy of `credentials.db` plus `RESOURCE_KEY_JWK` decrypts nothing without a token.
