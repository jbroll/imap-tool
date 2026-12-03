# Architecture

## Modules

```
cli.py ──┬── client.py (ImapClient, wraps IMAPClient) ── connection.py (ImapConfig)
         ├── listener.py (watch: IDLE, NDJSON events)
         ├── mcp_server.py (imap-tool mcp: stdio, every tool)
         └── remote_server.py (imap-tool serve: streamable HTTP, read tools)
                  └── remote_auth.py (JWT checks, JWKS cache, user check)
email_utils.py parses headers, bodies and attachments for all of them.
```

`mcp_server.py` holds one `ImapClient` for the life of the process and reconnects once when a call fails with a connection error. `remote_server.py` does not reimplement any tool. It registers six of the functions in `mcp_server.py` (`list_folders`, `mailbox_summary`, `list_emails`, `read_email`, `fetch_attachment`, `search_emails`) on its own `FastMCP` instance, so results and errors are the same as over stdio.

## Remote request flow

1. Apache terminates TLS for `mailbox.rkroll.com` and proxies to `127.0.0.1:3030`.
2. The MCP SDK's bearer middleware passes the token to `ImapTokenVerifier`. A missing or rejected token gets `401` with a `WWW-Authenticate` header pointing at `/.well-known/oauth-protected-resource/mcp`. A valid token without the `mcp` scope gets `403`.
3. The tool runs in a worker thread under one lock, on the shared IMAP connection.

simple-oauth at `auth.rkroll.com` calls `GET /.well-known/oauth-user-check/mcp` with a `user-check+jwt` token before it grants a token, and refuses the grant unless the answer is `{"allowed": true}`.

## One deployment, one mailbox

Every request uses the single `IMAP_USERNAME` account. `ALLOWED_USERS` only decides who may sign in, so adding another person's address gives them this mailbox, not theirs. Serving several mailboxes would need IMAP credentials stored per token `sub`, a way for each user to enter them, and one connection per user.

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

imapclient is not thread-safe, so one lock serializes every tool call on the shared connection. Tools run in a worker thread rather than on the event loop: a slow IMAP call must not stall simple-oauth's user-check request, which arrives while a sign-in is waiting on it. Token verification also runs in a thread because a JWKS fetch blocks.

## Metadata routes

The SDK serves protected-resource metadata, but it stores the issuer as a pydantic `AnyHttpUrl`, which adds a trailing slash. RFC 8414 compares issuers exactly, so `https://auth.rkroll.com/` would not match the issuer simple-oauth publishes. `remote_server.py` serves its own metadata at `/.well-known/oauth-protected-resource/mcp` and `/.well-known/oauth-protected-resource`, and sorts its custom routes ahead of the SDK's so they win.

## Host and Origin checks

FastMCP checks the `Host` and `Origin` headers against an allowlist to block DNS rebinding. Bound to `127.0.0.1`, its default allows only localhost, and Apache forwards `Host: mailbox.rkroll.com`, so every proxied request would get `421`. The allowlist adds the host of `MCP_RESOURCE_URL` and its `https` origin to the localhost entries.

## Read-only remote server

The remote server registers no write tools. A security audit decides when move, copy, delete, flag and append are exposed remotely. The stdio server keeps every tool.

## Startup and secrets

`serve` exits naming the first missing variable, and treats an `ALLOWED_USERS` with no entries as missing, so it never starts with an empty allowlist. `secrets.env` holds the IMAP password. The service reads it as an environment file, one literal `KEY=value` per line. It is never loaded with a shell `.` or `source`, which would interpret `$`, backticks and quotes in the password.
