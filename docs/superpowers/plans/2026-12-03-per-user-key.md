# Per-user mailbox keys Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make `imap-tool serve` multi-user, with each person's IMAP login stored encrypted under a key that only arrives inside their access token.

**Architecture:** simple-oauth derives `K = HKDF(master, aud\nsub)` and adds it to access tokens as a JWE (`ECDH-ES`/X25519, `A256GCM`) claim `rk`. imap-tool unwraps `rk` in its token verifier, uses `K` to find and decrypt the user's row in an SQLite credential store, and keeps one IMAP connection per user. A setup page on the resource origin collects the login.

**Tech Stack:** Node 24 + `node:crypto` (simple-oauth), Python 3.13 + `cryptography` + mcp 1.30 FastMCP/Starlette (imap-tool), bash (deploy.sh), podman + greenmail (E2E).

**Spec:** `/home/john/src/imap-tool/docs/superpowers/specs/2026-12-03-per-user-key-design.md`. Read it before any task. Its Data model, Behavior contract and Failure contract are the acceptance criteria. Error texts and labels must match it byte for byte.

## Global Constraints

- Repos and branches: deploy.sh `read-write-paths`, simple-oauth `resource-keys`, imap-tool `per-user-key`. All three already exist and are checked out. Commit only on these branches. Stage files by name, never `git add -A` or `.`.
- Never read, print, source or stage any `secrets.env`.
- Commit trailer: `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Gates: simple-oauth `npm test` (162 passing at start). imap-tool `venv/bin/pytest -q` (206 passing at start, no warnings), `venv/bin/ruff check .` clean. deploy.sh: its `test/` scripts touched by the task.
- simple-oauth: `node:crypto` only, no new dependency, kit stays plain JS with a hand-written `.d.ts`.
- imap-tool: no new dependency. Use `cryptography` (present via `pyjwt[crypto]`) and add `cryptography` explicitly to the `mcp` extra in `pyproject.toml`.
- No password, `K`, or decrypted credential in any log line, exception message, repr, or file other than the encrypted store.
- Docs change in the same commit as the code they describe.
- No deploys. No landing. The controller lands and deploys.

## Review Focus

1. A password containing shell and HTML metacharacters (`a>b"c&d;9FW<'`) survives the form, the store and the IMAP login unchanged. Test in Task 5.
2. The setup cookie expires while the form is open, then the person submits it: redirect to sign-in, nothing stored. Test in Task 5.
3. A stored row names a server that is no longer in `IMAP_SERVERS`: tool fails with `mailbox login failed; update it at <origin>/setup`, no connection attempted. Test in Task 4.
4. The same user calls two tools at once: they serialize on that user's connection, neither fails. Test in Task 4.
5. The IMAP server is unreachable during setup: the 15-second timeout fires, the form shows `login failed`, nothing stored. Test in Task 5 (inject the connect function, don't wait 15 s).

---

### Task 1: deploy.sh `ReadWritePaths` option

**Files:**
- Modify: `/home/john/src/deploy.sh/modules/binary_service/defaults.conf`, `templates/systemd.service`, `README.md`
- Test: `/home/john/src/deploy.sh/test/test-binary-systemd.sh` (new, modeled on `test/test-binary-runit.sh`)

**Model:** `sonnet` — small, but needs to follow the module's template and test conventions.

**Interfaces:**
- Produces: `BINARY_SERVICE_READ_WRITE_PATHS` (space-separated absolute paths, default empty).

- [ ] **Step 1:** Write `test/test-binary-systemd.sh`: render the template through `process_template` with `BINARY_SERVICE_READ_WRITE_PATHS=/var/lib/x/data` and assert the output contains the line `ReadWritePaths=/var/lib/x/data`. Render again with it unset and assert no line starts with `ReadWritePaths=`.
- [ ] **Step 2:** Run it, expect FAIL.
- [ ] **Step 3:** Add `export BINARY_SERVICE_READ_WRITE_PATHS="${BINARY_SERVICE_READ_WRITE_PATHS:-}"` to `defaults.conf`. Emit the `ReadWritePaths=` line after `ProtectHome=` only when the variable is non-empty (do it in `configure.sh` after `process_template` if the template engine can't drop a line). Document the variable in the module README's settings table.
- [ ] **Step 4:** Run the new test and `test/test-binary-runit.sh`, expect PASS.
- [ ] **Step 5:** Commit `Add BINARY_SERVICE_READ_WRITE_PATHS to binary_service`.

### Task 2: simple-oauth resource key derivation, wrap and kit unwrap

**Files:**
- Create: `/home/john/src/simple-oauth/src/resourcekey.ts`, `test/resourcekey.test.ts`, `test/fixtures/resource-key-vector.json`
- Modify: `kit/resource-server.js`, `kit/resource-server.d.ts`

**Model:** `opus` — cryptographic format that a second implementation must match exactly.

**Interfaces:**
- Produces (`src/resourcekey.ts`):
  - `deriveResourceKey(secret: Buffer, aud: string, sub: string): Buffer` (32 bytes; HKDF-SHA256, salt `"simple-oauth resource key v1"`, info `aud + "\n" + sub`)
  - `wrapResourceKey(key: Buffer, publicJwk: Jwk, test?: { ephemeralPrivateJwk: object; iv: Buffer }): string` (JWE compact, spec Data model "The `rk` claim")
- Produces (kit): `unwrapResourceKey(rk: string, privateJwk: object): Buffer`
- Produces (fixture) `test/fixtures/resource-key-vector.json`:
  `{ "secret": b64url, "aud", "sub", "K": b64url, "resource_private_jwk", "resource_public_jwk", "ephemeral_private_jwk", "iv": b64url, "rk" }`. Task 3 copies this file into imap-tool.

- [ ] **Step 1: Failing tests** in `test/resourcekey.test.ts`:
  - `deriveResourceKey` is deterministic and changes when `sub` or `aud` changes
  - wrap → `unwrapResourceKey` round-trips a random 32-byte key
  - header of a wrapped `rk` decodes to `alg: "ECDH-ES"`, `enc: "A256GCM"`, the JWK's `kid`, and an `epk` with `crv: "X25519"`; the encrypted-key segment is `""`
  - the vector: `deriveResourceKey(secret, aud, sub)` equals `K`; `wrapResourceKey(K, public, {ephemeral, iv})` equals `rk`; `unwrapResourceKey(rk, private)` equals `K`
  - `unwrapResourceKey` throws on a `kid` that differs from the private JWK's, on a flipped tag byte, and on a JWE whose plaintext is 31 bytes
- [ ] **Step 2:** Run `npm test`, expect the new tests to FAIL.
- [ ] **Step 3:** Implement. Concat KDF per RFC 7518 §4.6.2: `SHA-256(00000001 || Z || len32("A256GCM") || "A256GCM" || len32(apu="") || len32(apv="") || 00000100)`, where `len32` is a 4-byte big-endian length prefix and the last field is keydatalen 256 as 4 bytes. `Z` from `crypto.diffieHellman`. AAD is the ASCII of the protected-header segment. Generate the fixture once with a throwaway script using fixed keys, write it, and then the test pins it.
- [ ] **Step 4:** `npm test` all PASS.
- [ ] **Step 5:** Commit `Add per-user resource key derivation and JWE wrap`.

### Task 3: simple-oauth config and `rk` in access tokens

**Files:**
- Modify: `/home/john/src/simple-oauth/src/config.ts`, `src/grants.ts`, `src/server.ts` (only where `issueTokens`/`exchangeAuthCode`/`refresh` get their arguments), `config.example.json`, `docs/user-manual.md`, `docs/install.md`, `docs/architecture.md`
- Test: `test/config.test.ts`, `test/grants.test.ts`

**Model:** `sonnet` — wiring with exact validation messages.

**Interfaces:**
- Consumes: Task 2's `deriveResourceKey`, `wrapResourceKey`.
- Produces: `Config.resourceKeys: Record<string, Jwk>` (default `{}`), `Config.resourceKeySecret: Buffer | null`. `issueTokens` adds `rk` when `g.resource in cfg.resourceKeys`.

- [ ] **Step 1: Failing tests:**
  - config: `resourceKeys` absent → `{}`; entry whose origin is not in `origins` → throws naming the entry; JWK without `kty: "OKP"`, `crv: "X25519"`, `x`, or non-empty `kid` → throws naming the entry; non-empty `resourceKeys` with `RESOURCE_KEY_SECRET` unset or decoding to ≠ 32 bytes → throws naming `RESOURCE_KEY_SECRET`
  - grants: exchange for a configured resource returns an access token whose `rk` unwraps (with the matching private JWK) to `deriveResourceKey(secret, resource, email)`; the same after refresh; a token for an unconfigured resource has no `rk`
  - the user-check JWT (`src/usercheck.ts`) never has `rk` (assert on a signed check)
- [ ] **Step 2:** Run, expect FAIL.
- [ ] **Step 3:** Implement. Thread a `{ resourceKeys, resourceKeySecret }` object into `issueTokens` through `exchangeAuthCode` and `refresh`, keeping their existing parameters. Docs: user-manual (`resourceKeys`, `RESOURCE_KEY_SECRET`, the `rk` claim and `unwrapResourceKey`), install (generating the secret with `openssl rand -base64 32 | tr '+/' '-_' | tr -d =`, putting it in `secrets.env`; rotation orphans every stored credential), architecture ("Why resource keys": derived not stored, why JWE, what a database copy does and doesn't expose).
- [ ] **Step 4:** `npm test` all PASS.
- [ ] **Step 5:** Copy `test/fixtures/resource-key-vector.json` to `/home/john/src/imap-tool/tests/fixtures/resource-key-vector.json` (leave it uncommitted in imap-tool; Task 4 commits it). Commit simple-oauth `Add rk claim to access tokens for configured resources`.

### Task 4: imap-tool keys, credential store, per-user connections

**Files:**
- Create: `imap_tool/resource_key.py`, `imap_tool/credentials.py`, `imap_tool/mailbox_pool.py`, `tests/test_resource_key.py`, `tests/test_credentials.py`, `tests/test_mailbox_pool.py`, `tests/fixtures/resource-key-vector.json` (from Task 3)
- Modify: `imap_tool/remote_auth.py`, `imap_tool/remote_server.py`, `imap_tool/mcp_server.py:41-61`, `imap_tool/cli.py` (`keygen`), `pyproject.toml`, `tests/test_remote_auth.py`, `tests/test_remote_server.py`, `tests/conftest.py`

**Model:** `opus` — security-sensitive crypto, concurrency, and a change to the shared tool path.

**Interfaces:**
- Consumes: the fixture from Task 3.
- Produces:
  - `resource_key.py`: `class ResourceKey` with `kid: str`, `@classmethod from_jwk_json(text: str) -> ResourceKey` (ValueError unless an X25519 private JWK with `kid`), `unwrap(rk: str) -> bytes` (ValueError on any failure, including foreign `kid` or a plaintext ≠ 32 bytes); `generate_keypair() -> tuple[dict, dict]` (private JWK, public JWK, same random `kid`).
  - `credentials.py`: `credential_id(key: bytes) -> str`; `class CredentialDecryptError(Exception)`; `class CredentialStore(path: str)` with `get(key) -> dict | None` (raises `CredentialDecryptError`), `put(key, record: dict) -> None`, `delete(key) -> bool`, `updated_at(key) -> int | None`. Formulas, AAD and table exactly as the spec's "Credential store". The record is `{"server": str, "username": str, "password": str}`.
  - `remote_server.py`: `ImapServer(url: str, host: str, port: int, ssl: bool)`, `parse_servers(value: str) -> list[ImapServer]`; `ServeConfig` gains `resource_key: ResourceKey`, `credentials_db: str`, `servers: list[ImapServer]`, `setup_client_id: str`; reads the spec's env table and stops reading `IMAP_HOST`/`IMAP_USERNAME`/`IMAP_PASSWORD`.
  - `remote_auth.py`: `ImapAccessToken.key: bytes | None`; `ImapTokenVerifier(..., resource_key: ResourceKey)`.
  - `mcp_server.py`: `client_source: ContextVar[ClientSource | None]` where `ClientSource` is a Protocol with `get() -> ImapClient` and `reconnect() -> ImapClient`. `_get_client` and `_reconnect` use it when set; otherwise unchanged.
  - `mailbox_pool.py`: `class MailboxPool(store: CredentialStore, servers: list[ImapServer], origin: str, *, idle: float = 300, clock=time.monotonic, connect: Callable[[ImapConfig], ImapClient] | None = None)` with `source(key: bytes | None, sub: str) -> ContextManager[ClientSource]` (holds that user's lock for the duration) and `close(key: bytes) -> None`. Errors are raised as `mcp.server.fastmcp.exceptions.ToolError` with the spec's Failure contract texts.
  - `imap-tool keygen` prints the private JWK JSON, a newline, the public JWK JSON.

- [ ] **Step 1: Failing tests:**
  - resource_key: the fixture's `rk` unwraps with its private JWK to its `K`; foreign `kid`, flipped tag byte → ValueError; `from_jwk_json` rejects an Ed25519 JWK and garbage; `generate_keypair` halves wrap/unwrap together (wrap with a test helper using `cryptography`)
  - verifier: a valid token with the fixture's `rk` → `key == K`; no `rk`, foreign `kid`, bad tag → token still accepted, `key is None`
  - credentials: round trip; another `K` gets `None`; `credential_id` differs per `K`; after `put` of `{"username": "alice@example.test", "password": "s3cret-pw"}` the raw db bytes contain neither string nor `alice`; a corrupted ciphertext raises `CredentialDecryptError`; `delete` returns True then False
  - pool: `key=None` → ToolError `mailbox key unavailable; the server's key configuration does not match the authorization server`; no row → `no mailbox set up for alice@example.test; open https://mailbox.example/setup`; decrypt failure → `stored mailbox login cannot be decrypted; enter it again at https://mailbox.example/setup`; login error → `mailbox login failed; update it at https://mailbox.example/setup`; stored server not in `servers` → the login-failed text and `connect` never called; two keys get two connections; the same key reuses one; two threads on the same key run serially (record overlap); a connection idle for > 300 s (fake clock) is closed when any `source` call arrives; `close(key)` disconnects
  - remote_server: two tokens for two users with fake connects → `list_folders` hits each user's own fake client; log line still `tool=list_folders sub=<sub>` and contains no password
  - ServeConfig: each missing variable exits naming it; `RESOURCE_KEY_JWK` not X25519 → names it; `IMAP_SERVERS` entry `imap://imap.example.com:143` → names `IMAP_SERVERS`; `imap://127.0.0.1:3143` accepted
  - `keygen`: two JSON lines, same `kid`, `crv: "X25519"`, private has `d`, public doesn't
  - stdio regression: existing `tests/test_mcp_server.py` still passes untouched
- [ ] **Step 2:** `venv/bin/pytest -q`, expect FAIL.
- [ ] **Step 3:** Implement. The remote `_wrap` gets the token, enters `pool.source(token.key, token.sub)` inside the worker thread, and sets `client_source` there, so the stdio server's globals are never touched. The pool drops the password from the `ImapConfig` after `connect()`, and the reconnect path re-reads the row with the current request's key.
- [ ] **Step 4:** `venv/bin/pytest -q` and `venv/bin/ruff check .` PASS, no warnings.
- [ ] **Step 5:** Commit `Per-user IMAP connections from encrypted credentials`.

### Task 5: imap-tool setup page

**Files:**
- Create: `imap_tool/remote_setup.py`, `tests/test_remote_setup.py`
- Modify: `imap_tool/remote_server.py` (register routes), `imap_tool/remote_auth.py` only if the verifier needs a sync entry point, `deploy.conf` (`BINARY_SERVICE_READ_WRITE_PATHS="/var/lib/imap-tool/data"`), `README.md`, `llm.txt`, `CLAUDE.md`, `docs/install.md`, `docs/architecture.md`

**Model:** `opus` — OAuth client flow, cookies, CSRF.

**Interfaces:**
- Consumes: `ServeConfig`, `ImapTokenVerifier`, `CredentialStore`, `MailboxPool.close`, `ImapServer`.
- Produces: `setup_routes(cfg: ServeConfig, verifier: ImapTokenVerifier, store: CredentialStore, pool: MailboxPool, *, http_post: Callable[[str, dict], dict] | None = None, try_login: Callable[[ImapServer, str, str], None] | None = None, clock=time.time) -> list[Route]`. `http_post(url, form) -> json` does the token exchange. `try_login` raises on failure, and the default does a real login with `timeout=15` and logs out.

- [ ] **Step 1: Failing tests** (Starlette `TestClient`, fake `http_post` returning a token built with the conftest signer and the fixture's `rk`):
  - `GET /oauth/client.json` → exact metadata from the spec
  - `GET /setup` without cookie → 302 to `<issuer>/authorize` with `client_id`, `redirect_uri=<origin>/setup/callback`, `resource`, `scope=mcp`, `code_challenge_method=S256`, `prompt=login`, `state`
  - callback with unknown or > 600 s old `state` → 400, `http_post` not called; `http_post` raising → 502
  - successful callback → `Set-Cookie: setup=...; HttpOnly; Secure; SameSite=Strict; Path=/setup; Max-Age=<exp-now>` and 302 to `/setup`; with a `http://127.0.0.1` origin, no `Secure`
  - token for a sub not in `ALLOWED_USERS` → 403 `not allowed`
  - `GET /setup` with cookie → 200, shows the sub, `no-store`, the CSP from the spec, no `<script`
  - `POST /setup`: missing or wrong CSRF → 403, nothing stored; server not in the list → 400; `try_login` raising → 200 with `login failed`, nothing stored; success → stored and `pool.close` called; second success replaces the row
  - Review Focus 1: password `a>b"c&d;9FW<'` reaches `try_login` and the store unchanged
  - Review Focus 2: cookie older than its token's `exp` → POST redirects to `/authorize`, nothing stored
  - Review Focus 5: `try_login` raising `TimeoutError` → `login failed`, nothing stored
  - `POST /setup/delete` with CSRF → row gone, `pool.close` called
  - a token with `key=None` → 500 page with the key-unavailable text
  - logs: `setup=stored sub=...`, `setup=deleted sub=...`, `setup=login_failed sub=...`; no password in captured logs
- [ ] **Step 2:** Run, expect FAIL.
- [ ] **Step 3:** Implement. Pending `state` → `(verifier, created)` in a dict pruned on each request. HTML is a module-level template with `html.escape` on every interpolation. Docs: replace architecture.md's "one deployment, one mailbox" section with the per-user key design (key flow, what a database copy exposes, cutover order), rewrite install.md's env table to the spec's and add `keygen` and `/setup`, update README/llm.txt/CLAUDE.md where they describe `serve` env vars.
- [ ] **Step 4:** `venv/bin/pytest -q`, `venv/bin/ruff check .` PASS.
- [ ] **Step 5:** Commit `Setup page for per-user mailbox logins`.

### Task 6: unattended end-to-end test

**Files:**
- Create: `tests/test_e2e.py`, `tests/e2e/` helpers as needed
- Modify: `pyproject.toml` (register marker `e2e`; default `addopts = "-m 'not e2e'"`), `docs/development.md` if it exists, else the testing section of `CLAUDE.md`

**Model:** `opus` — drives three processes and a full OAuth flow headlessly.

**Interfaces:**
- Consumes: everything above. simple-oauth at `$SIMPLE_OAUTH_DIR` (use `/home/john/src/simple-oauth`, branch `resource-keys`), started with `node src/main.ts` and `SIMPLE_OAUTH_CONFIG` pointing at a temp config (file mailer, `resourceKeys` from `generate_keypair`, issuer and origins on `http://127.0.0.1`).

- [ ] **Step 1:** Write the test per the spec's E2E list (8 steps). Skip with a clear reason unless `podman` and `node` are on PATH and `SIMPLE_OAUTH_DIR` is set. Greenmail: `podman run --rm -d -p 127.0.0.1:<port>:3143 -p 127.0.0.1:<smtp>:3025 -e GREENMAIL_OPTS='-Dgreenmail.setup.test.all -Dgreenmail.hostname=0.0.0.0 -Dgreenmail.users=alice:pw-a@example.test,bob:pw-b@example.test -Dgreenmail.users.login=email' docker.io/greenmail/standalone`; seed via SMTP. Sign-in codes come from the file mailer's output. The setup client is registered with `POST /register` and passed as `SETUP_CLIENT_ID`; answer its consent page. The MCP client uses `mcp.client.streamable_http` with the bearer token. Tear down every process and the container in a finalizer.
- [ ] **Step 2:** Run `SIMPLE_OAUTH_DIR=/home/john/src/simple-oauth venv/bin/pytest -m e2e -v` until it passes. Run `venv/bin/pytest -q` and confirm it still skips e2e and stays network-free.
- [ ] **Step 3:** Commit `Unattended end-to-end test for per-user mailboxes`.

### Task 7: final cleanup

**Model:** `haiku` — file deletion.

- [ ] **Step 1:** Fold anything still only in the spec into `docs/architecture.md`, then delete `docs/superpowers/specs/2026-12-03-per-user-key-design.md` and this plan from the imap-tool branch.
- [ ] **Step 2:** `venv/bin/pytest -q` PASS. Commit `Remove per-user key spec and plan`.
