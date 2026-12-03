# Architecture

## Modules

```
cli.py ──┬── client.py (ImapClient, wraps IMAPClient) ── connection.py (ImapConfig)
         ├── listener.py (watch: IDLE, NDJSON events)
         ├── mcp_server.py (imap-tool mcp: stdio, every tool)
         └── remote_server.py (imap-tool serve: streamable HTTP, read tools)
                  ├── remote_auth.py (JWT checks, JWKS cache, user check, unwraps rk)
                  ├── remote_setup.py (/setup page: sign-in, store or delete a login)
                  ├── mailbox_pool.py (one IMAP connection per user)
                  ├── credentials.py (logins encrypted under each user's key)
                  └── resource_key.py (X25519 resource key, rk JWE unwrap, keygen)
email_utils.py parses headers, bodies and attachments for all of them.
```

`mcp_server.py` holds one `ImapClient` for the life of the process and reconnects once when a call fails with a connection error. `remote_server.py` does not reimplement any tool. It registers six of the functions in `mcp_server.py` (`list_folders`, `mailbox_summary`, `list_emails`, `read_email`, `fetch_attachment`, `search_emails`) on its own `FastMCP` instance, so results and errors are the same as over stdio.

## Remote request flow

1. Apache terminates TLS for `mailbox.rkroll.com` and proxies to `127.0.0.1:3030`.
2. The MCP SDK's bearer middleware passes the token to `ImapTokenVerifier`. A missing or rejected token gets `401` with a `WWW-Authenticate` header pointing at `/.well-known/oauth-protected-resource/mcp`. A valid token without the `mcp` scope gets `403`.
3. The verifier unwraps the token's `rk` claim to the user's key `K`. The tool runs in a worker thread under that user's lock, on that user's IMAP connection.

simple-oauth at `auth.rkroll.com` calls `GET /.well-known/oauth-user-check/mcp` with a `user-check+jwt` token before it grants a token, and refuses the grant unless the answer is `{"allowed": true}`.

## Per-user mailbox keys

Each signed-in user reads their own mailbox. Their IMAP login is stored encrypted, and the key that decrypts it is never stored on this host.

simple-oauth derives a per-user key `K = HKDF-SHA256(master secret, salt "simple-oauth resource key v1", info aud + "\n" + sub)` when it issues an access token for this resource, encrypts `K` to imap-tool's X25519 public key (JWE, `ECDH-ES` with `A256GCM`), and puts it in the token's `rk` claim. The token's signature covers `rk`. `ImapTokenVerifier` unwraps it with `RESOURCE_KEY_JWK`. A missing `rk`, a foreign `kid` or a failed unwrap leaves `key=None`: the token still verifies, so a key mismatch shows up as a tool error instead of a sign-in loop.

`CREDENTIALS_DB` holds one row per user, `credentials(id, nonce, ciphertext, updated_at)`:

- `id = base64url(HMAC-SHA256(K, "imap-tool credential id v1"))`, so the table names no one and a row can be found only with `K` in hand
- the row's AES-256-GCM key is `HKDF-SHA256(K, salt "imap-tool credential v1")`, over the JSON `{server, username, password}`, with `id` as AAD

A copy of the database, even together with `RESOURCE_KEY_JWK`, decrypts nothing without a user's access token. Root on a host that runs both imap-tool and simple-oauth can read everything, since the master secret is there too. Moving the services to separate hosts closes that without a protocol change. A new resource key pair needs its public half in simple-oauth's `resourceKeys` at the same time, and leaves every row readable, since it only wraps `K` in transit. A new master secret changes every `K`, so every row becomes unreadable and each user enters their login again at `/setup`.

`MailboxPool` keeps one connection per row `id`, each with its own lock, so one user's calls run in order and different users run in parallel. The password is read from the row only to log in. A connection unused for 300 seconds is closed when the next request arrives. There is no timer thread.

### Setup page

`remote_setup.py` serves `/setup` on the resource's origin. It runs a browser OAuth flow against `OAUTH_ISSUER` (client `SETUP_CLIENT_ID`, PKCE S256, `prompt=login`, resource `MCP_RESOURCE_URL`) to get an access token carrying `rk`. The callback checks `state`, which lives in process memory for 600 seconds and is also bound to the browser by a `setup_state` cookie, exchanges the code, verifies the token and keeps it as the `setup` cookie (`HttpOnly; Secure; SameSite=Strict; Path=/setup`, expiring with the token). The refresh token is dropped.

The form carries a CSRF value `HMAC-SHA256(K, "imap-tool setup csrf v1")`. Saving tests the login with a 15-second timeout, then stores the row and closes that user's open connection. Every response is `no-store`, and the HTML has the CSP `default-src 'none'; style-src 'unsafe-inline'; form-action 'self'` and no JavaScript. Setup logs only `setup=<stored|deleted|login_failed> sub=<sub>`.

### Cutover

simple-oauth deploys first with `resourceKeys`. The old imap-tool ignores the extra `rk` claim, so the live connector keeps working. imap-tool deploys second, and then every user, the owner included, enters their login at `/setup`. There is no fallback to env credentials.

## Token rules

The checks in `remote_auth.py` are a port of `simple-oauth/kit/resource-server.js`, the reference resource server for tokens from `auth.rkroll.com`, so this server accepts exactly what the kit accepts. A token passes only when:

- the header has `alg` `EdDSA`, the expected `typ` (`at+jwt` for access, `user-check+jwt` for the user check) and a string `kid`
- the signature verifies against that `kid` in `${OAUTH_ISSUER}/jwks.json`
- `iss` equals `OAUTH_ISSUER`
- `aud` is a string equal to `MCP_RESOURCE_URL`
- `exp` is a number later than now minus 30 seconds
- `sub`, compared without case, is in `ALLOWED_USERS` (for the user check, membership sets `allowed` instead of rejecting)

Like the kit, it ignores `iat` and `nbf`. `AuthSettings` sets `validate_token_resource=False` because the verifier already checks `aud`.

JWKS keys are cached for 600 seconds. An unknown `kid` triggers a refetch at most once per 30 seconds. A failed fetch rejects the request with `401`, keeps no new keys, and the next request tries again.

## Concurrency

imapclient is not thread-safe, so each user's lock serializes that user's calls on their connection. Tools run in a worker thread rather than on the event loop: a slow IMAP call must not stall simple-oauth's user-check request, which arrives while a sign-in is waiting on it. Token verification also runs in a thread because a JWKS fetch blocks.

## Metadata routes

The SDK serves protected-resource metadata, but it stores the issuer as a pydantic `AnyHttpUrl`, which adds a trailing slash. RFC 8414 compares issuers exactly, so `https://auth.rkroll.com/` would not match the issuer simple-oauth publishes. `remote_server.py` serves its own metadata at `/.well-known/oauth-protected-resource/mcp` and `/.well-known/oauth-protected-resource`, and sorts its custom routes ahead of the SDK's so they win.

## Host and Origin checks

FastMCP checks the `Host` and `Origin` headers against an allowlist to block DNS rebinding. Bound to `127.0.0.1`, its default allows only localhost, and Apache forwards `Host: mailbox.rkroll.com`, so every proxied request would get `421`. The allowlist adds the host of `MCP_RESOURCE_URL` and its `https` origin to the localhost entries.

## Read-only remote server

The remote server registers no write tools. A security audit decides when move, copy, delete, flag and append are exposed remotely. The stdio server keeps every tool.

## Startup and secrets

`serve` exits naming the first missing or invalid variable, and treats an `ALLOWED_USERS` with no entries as missing, so it never starts with an empty allowlist. `secrets.env` holds `RESOURCE_KEY_JWK`. The service reads it as an environment file, one literal `KEY=value` per line. It is never loaded with a shell `.` or `source`, which would interpret `$`, backticks and quotes in a value.
