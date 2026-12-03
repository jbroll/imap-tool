# Remote MCP Connector Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `imap-tool serve` runs the six read tools over streamable HTTP at `https://mailbox.rkroll.com/mcp`, protected by auth.rkroll.com tokens, deployed on the VPS.

**Architecture:** A token module mirrors `simple-oauth/kit/resource-server.js` in Python (JWKS cache, EdDSA JWT check, user check). A remote server module builds a second `FastMCP` instance that registers the six read functions from `mcp_server.py`, runs them in a worker thread behind one lock, and adds the metadata and user-check routes. deploy.sh `binary_service` runs it behind Apache.

**Tech Stack:** Python 3.13 (VPS) / 3.14 (local venv), `mcp` 1.27 FastMCP + Starlette, PyJWT with cryptography, imapclient, pytest, deploy.sh.

**Spec:** `docs/superpowers/specs/2026-11-30-remote-connector-design.md`

## Global Constraints

- Repo `/home/john/src/imap-tool`, branch `remote-connector`. Land with `land remote-connector`. Never commit to `main`.
- Test gate: `venv/bin/pytest`. No lint gate.
- `pyproject.toml` `mcp` extra becomes `mcp>=1.27` and `pyjwt[crypto]>=2.10`. `dev` gets the same.
- Tokens, the IMAP password, search terms, headers and bodies never appear in logs.
- No test reaches `auth.rkroll.com` or Purelymail. Tests sign with a generated Ed25519 key and stub the JWKS fetch.
- Env vars exactly: `IMAP_HOST`, `IMAP_USERNAME`, `IMAP_PASSWORD`, `MCP_RESOURCE_URL`, `OAUTH_ISSUER`, `ALLOWED_USERS`.
- Listen port 3030 on `127.0.0.1`.
- Delete the spec and this plan in the last commit before landing, after folding what matters into `README.md`, `llm.txt`, `CLAUDE.md` and `docs/install.md`.

## Review Focus

1. `ALLOWED_USERS` with spaces or mixed case (`" John@rkroll.com "`) → matched trimmed and lowercased, as the stub does. Test in Task 1.
2. A token with `aud` as a one-element list `["https://mailbox.rkroll.com/mcp"]` → rejected (spec: `aud` must be a string). Test in Task 1.
3. Two tool calls arriving at once → serialized by the lock, both succeed. Test in Task 2.
4. JWKS endpoint down at startup → server still starts; requests get 401 until it answers. Test in Task 1.
5. `read_email` over HTTP never sets `\Seen`. Test in Task 2.

---

### Task 1: Token verification and user check

**Files:**
- Create: `imap_tool/remote_auth.py`
- Test: `tests/test_remote_auth.py`
- Modify: `pyproject.toml` (extras per Global Constraints)

**Model:** `opus`. Security-critical port of the JS kit.

**Interfaces:**
- Produces:
  - `class JwksCache(issuer: str, fetch: Callable[[str], dict] | None = None)`. `fetch(url)` returns the parsed JWKS JSON. Default uses `httpx.get(url, timeout=5)`. `key(kid: str) -> Ed25519PublicKey` caches 600 s and refetches on unknown `kid` at most once per 30 s. Raises `AuthError` on fetch failure or unknown `kid`.
  - `class AuthError(Exception)`
  - `verify_jwt(token: str, typ: str, *, resource: str, issuer: str, keys: JwksCache, now: float | None = None) -> dict`. Applies the spec's rules except the `sub` allowlist. Clock skew 30 s. Raises `AuthError`.
  - `parse_allowed(value: str) -> frozenset[str]`. Splits on comma, strips, lowercases, drops empties.
  - `class ImapTokenVerifier(TokenVerifier)` from `mcp.server.auth.provider`. `__init__(resource, issuer, allowed: frozenset[str], keys: JwksCache)`. `async verify_token(token) -> AccessToken | None`. Returns `AccessToken(token=token, client_id=claims["client_id"], scopes=claims.get("scope","").split(), expires_at=claims["exp"], resource=resource)` when `typ="at+jwt"` verifies and `sub.lower()` is in `allowed`, otherwise `None`. Runs the blocking JWKS fetch with `anyio.to_thread.run_sync`.
  - `def user_check_endpoint(resource, issuer, allowed, keys) -> Callable[[Request], Awaitable[Response]]`. Starlette handler. GET only (else 405, `Allow: GET`). Verifies with `typ="user-check+jwt"`. Bad or missing token gives 401 with `Cache-Control: no-store`. Valid gives 200 JSON `{"allowed": bool}` with `Cache-Control: no-store`.

- [ ] **Step 1: Write the failing tests** in `tests/test_remote_auth.py`. A fixture generates an Ed25519 key with `kid="k1"`, a `JwksCache` whose `fetch` returns that JWK and counts calls, and a `make_token(**overrides)` helper using `jwt.encode(..., algorithm="EdDSA", headers={"typ": ..., "kid": ...})`. The defaults are `iss="https://auth.example"`, `aud="https://mailbox.example/mcp"`, `sub="john@rkroll.com"`, `client_id="c1"`, `scope="mcp"`, `exp=now+300`. Tests:
  - `test_valid_access_token_returns_claims`
  - `test_rejects_wrong_alg` (HS256 token) / `test_rejects_user_check_typ_as_access` / `test_rejects_bad_signature` (signed by another key) / `test_rejects_wrong_iss` / `test_rejects_aud_list` / `test_rejects_aud_mismatch` / `test_rejects_expired` (`exp=now-31`) / `test_accepts_within_skew` (`exp=now-29`), each raising `AuthError`
  - `test_unknown_kid_refetches_once_per_30s`: two unknown-kid tokens 1 s apart give a fetch count of exactly 2 (initial plus one refetch)
  - `test_jwks_fetch_failure_raises_auth_error`
  - `test_parse_allowed_trims_and_lowercases`: `parse_allowed(" John@rkroll.com ,,b@x ") == {"john@rkroll.com", "b@x"}`
  - `test_verifier_rejects_sub_not_allowed` / `test_verifier_returns_scopes` (async)
  - user-check via Starlette `TestClient` on a one-route app: allowed sub gives `{"allowed": true}`, other sub gives `{"allowed": false}`, an `at+jwt` token gives 401, no token gives 401, POST gives 405 with `Allow: GET`. Every response asserts `cache-control: no-store` except the 405.

- [ ] **Step 2:** `venv/bin/pip install -e ".[dev]"` then `venv/bin/pytest tests/test_remote_auth.py -q`. Expect import failure.
- [ ] **Step 3:** Implement `imap_tool/remote_auth.py`. Use `jwt.get_unverified_header` for `alg`/`typ`/`kid`, `jwt.PyJWK(jwk).key` to build keys, and `jwt.decode(token, key, algorithms=["EdDSA"], options={"verify_aud": False, "verify_exp": False, "verify_iss": False})`. Then check `iss`, `isinstance(aud, str) and aud == resource`, and `exp` by hand so the rules match the kit exactly.
- [ ] **Step 4:** `venv/bin/pytest -q`. All pass.
- [ ] **Step 5:** Commit `Add token verification and user check for the remote connector`, including the spec and plan files.

### Task 2: Remote server and `serve` command

**Files:**
- Create: `imap_tool/remote_server.py`
- Modify: `imap_tool/cli.py` (add `serve` subcommand)
- Test: `tests/test_remote_server.py`

**Model:** `opus`. Auth wiring, threading and SDK internals.

**Interfaces:**
- Consumes: everything Task 1 produces. From `imap_tool.mcp_server`: `list_folders`, `mailbox_summary`, `list_emails`, `read_email`, `fetch_attachment`, `search_emails` (plain functions), and the module global `_client` used by `_get_client()`.
- Produces:
  - `READ_TOOLS: tuple[Callable, ...]` holds those six.
  - `class ServeConfig` with `from_env() -> ServeConfig`. It raises `SystemExit` with message `missing environment variable: NAME` for the first unset or empty variable in the spec order.
  - `build_app(cfg: ServeConfig, *, keys: JwksCache | None = None, host="127.0.0.1", port=3030) -> FastMCP`
  - `run_remote_server(host: str, port: int) -> None` reads the env, builds the app and runs `transport="streamable-http"`.
  - CLI: `imap-tool serve [--listen-host H] [--listen-port P]`, dest `listen_host`/`listen_port`, defaults `127.0.0.1`/`3030`.

Settings for `build_app`:
- `FastMCP("imap-tool", host=..., port=..., streamable_http_path="/mcp", token_verifier=ImapTokenVerifier(...), auth=AuthSettings(issuer_url=cfg.issuer, resource_server_url=cfg.resource, required_scopes=["mcp"]), transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=["127.0.0.1:*", "localhost:*", urlparse(cfg.resource).netloc], allowed_origins=[...same with https://...]))`
- Each read tool is registered through `add_tool` as an `async` wrapper (`functools.wraps(fn)`) that calls `anyio.to_thread.run_sync` on `fn` under one module-level `threading.Lock`.
- Use the SDK's metadata route at `/.well-known/oauth-protected-resource/mcp` if 1.27 serves it, and add a `custom_route` only for whichever of the two spec paths it does not serve. Both return the spec's JSON.
- `custom_route("/.well-known/oauth-user-check/mcp", methods=["GET","POST"])` goes to Task 1's handler. Listing POST lets the handler return 405 itself.
- Log line per tool call: `tool=<name> sub=<sub>` via `get_access_token()` from `mcp.server.auth.middleware.auth_context`. Nothing else from the request.

- [ ] **Step 1: Write the failing tests** in `tests/test_remote_server.py`. Reuse Task 1's key fixture (move it to `tests/conftest.py`). Use `build_app(cfg, keys=stub).streamable_http_app()` under Starlette `TestClient` with `base_url="https://mailbox.example"`. Monkeypatch `imap_tool.mcp_server._client` with a fake whose `fetch_email` records whether it was asked to set `\Seen`, and whose `list_folders` returns `["INBOX"]`. Send JSON-RPC `initialize`, then calls, with headers `Accept: application/json, text/event-stream`. Tests:
  - `test_tools_list_is_exactly_read_tools` checks the set of names equals the six.
  - `test_write_tool_call_is_unknown` covers `move_email`.
  - `test_no_token_401_with_resource_metadata` asserts `WWW-Authenticate` contains `resource_metadata="https://mailbox.example/.well-known/oauth-protected-resource/mcp"`.
  - `test_missing_scope_403`
  - `test_disallowed_sub_401`
  - `test_both_metadata_paths` asserts JSON equality with the spec's body for both paths.
  - `test_user_check_route_mounted` checks that allowed gives `{"allowed": true}`.
  - `test_public_host_not_421` sends `Host: mailbox.example`.
  - `test_read_email_does_not_set_seen`
  - `test_imap_failure_is_error_result`: the fake raises `OSError` twice, and the result has `isError` true with text starting `Error executing tool read_email:`.
  - `test_concurrent_calls_serialize`: two threads call `list_folders`, the fake asserts it is never entered twice at once, and both succeed.
  - `test_logs_have_no_token_or_password` uses `caplog` over a full call and asserts the token string and `IMAP_PASSWORD` value are absent.
  - `test_serve_missing_env_exits[NAME]` is parametrized over the six variables and expects `SystemExit` with `missing environment variable: NAME`.
- [ ] **Step 2:** `venv/bin/pytest tests/test_remote_server.py -q`. Expect failure.
- [ ] **Step 3:** Implement `remote_server.py` and the `serve` subparser and dispatch in `cli.py`, following the existing `mcp` subcommand's pattern.
- [ ] **Step 4:** `venv/bin/pytest -q`. All pass.
- [ ] **Step 5:** Local smoke test. Start `IMAP_HOST=x IMAP_USERNAME=x IMAP_PASSWORD=x MCP_RESOURCE_URL=http://127.0.0.1:3030/mcp OAUTH_ISSUER=https://auth.rkroll.com ALLOWED_USERS=john@rkroll.com venv/bin/imap-tool serve` under Bash `run_in_background`, then `curl -si http://127.0.0.1:3030/mcp -X POST`. Expect 401 with `WWW-Authenticate`. Stop the server.
- [ ] **Step 6:** Commit `Add imap-tool serve: remote MCP over HTTP with OAuth`.

### Task 3: Build, deploy config and docs

**Files:**
- Create: `Makefile`, `deploy.conf`, `docs/install.md`
- Modify: `.gitignore` (add `.env.production`, `build/`), `README.md`, `CLAUDE.md`, `llm.txt`

**Model:** `sonnet`. Config and docs from known patterns.

- [ ] **Step 1:** `Makefile` target `build`, modeled on `/home/john/src/mailmap/Makefile`. Run `rm -rf build`, `mkdir -p build/lib`, then `uv pip install --target build/lib --python-version 3.13 --python-platform x86_64-unknown-linux-gnu ".[mcp]"` (this installs the package itself, so no `cp`), and `rm -f build/lib/.lock`. Write a `build/imap-tool` wrapper that sets `PYTHONPATH` to `$(dirname $(readlink -f $0))/../lib/imap-tool` and runs `exec python3 -m imap_tool "$@"`. Verify with `make build`, then `PYTHONPATH=build/lib python3 -m imap_tool --help` lists `serve`.
- [ ] **Step 2:** Write `deploy.conf`: `DEPLOY_TYPES="letsencrypt apache binary_service"`, `APP_NAME="imap-tool"`, `APP_USER="imap-tool"`, `APP_GROUP="imap-tool"`, `DOMAIN_NAME="mailbox.rkroll.com"`, `REMOTE_HOST="rkr-blog.rkroll.com"`, `REMOTE_USER="john"`, `LETSENCRYPT_EMAIL="john@rkroll.com"`, `APACHE_MODE="proxy"`, `APACHE_PROXY_RULES="/:3030:/"`, `BINARY_SERVICE_BINARY_NAME="imap-tool"`, `BINARY_SERVICE_PORT="3030"`, `BINARY_SERVICE_BINARY_ARGS="serve --listen-port 3030"`, `BINARY_SERVICE_RESTART_POLICY="on-failure"`, and the strict defaults for protect settings. Add a header comment naming `.env.production` and its six keys with no values.
- [ ] **Step 3:** Docs. In `README.md`, add a "Remote connector" section with the URL, `claude mcp add --transport http mailbox https://mailbox.rkroll.com/mcp`, the six tools and a link to `docs/install.md`. In `llm.txt`, add the `serve` command and the read-only remote tool list. In `CLAUDE.md`, add the new modules to the structure and `imap-tool serve` to usage modes. In `docs/install.md`, cover the env vars, `.env.production`, the simple-oauth `origins` entry, DNS, `deploy.sh init .` and `update .`, and the smoke checks from Task 5.
- [ ] **Step 4:** `venv/bin/pytest -q` passes. Commit `Add build, deploy config and docs for the remote connector`.

### Task 4: simple-oauth origin (inline, controller)

- [ ] In `/home/john/src/simple-oauth`, branch `mailbox-origin`, add `"https://mailbox.rkroll.com"` to `origins` in `deploy/config.json`, run `npm test`, commit `Allow mailbox.rkroll.com as a resource origin`, then `land mailbox-origin`.
- [ ] `../deploy.sh/deploy.sh update .` from simple-oauth. Verify `curl -s https://auth.rkroll.com/.well-known/oauth-authorization-server` returns 200.

### Task 5: Deploy and verify (inline, controller, with user)

Requires: the DNS A record `mailbox.rkroll.com → 72.62.80.9` (user), and `.env.production` in imap-tool holding a Purelymail app password (user writes the password line; controller never reads it back).

- [ ] `getent hosts mailbox.rkroll.com` gives `72.62.80.9`.
- [ ] `../deploy.sh/deploy.sh init .` from imap-tool.
- [ ] `curl -si https://mailbox.rkroll.com/mcp -X POST` gives 401 with `resource_metadata` pointing at `https://mailbox.rkroll.com/.well-known/oauth-protected-resource/mcp`.
- [ ] `curl -s https://mailbox.rkroll.com/.well-known/oauth-protected-resource/mcp` returns the spec JSON with `authorization_servers: ["https://auth.rkroll.com"]`.
- [ ] User runs `claude mcp add --transport http mailbox https://mailbox.rkroll.com/mcp`, signs in by email, and a `mailbox_summary` call returns counts.
- [ ] Final commit deletes the spec and plan. Then `land remote-connector`.
