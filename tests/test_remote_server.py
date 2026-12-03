import json
import logging
import threading
import time

import pytest
from starlette.testclient import TestClient

from imap_tool.client import ImapClient
from imap_tool.connection import ImapConfig
from imap_tool.credentials import CredentialStore
from imap_tool.mailbox_pool import KEY_UNAVAILABLE, MailboxPool
from imap_tool.remote_server import ImapServer, ServeConfig, build_app, parse_servers

from .conftest import AUD, ISS, VECTOR, raw_token, wrap

READ_TOOL_NAMES = {
    "list_folders",
    "mailbox_summary",
    "list_emails",
    "read_email",
    "fetch_attachment",
    "search_emails",
}

METADATA_BODY = {
    "resource": AUD,
    "authorization_servers": ["https://auth.example"],
    "scopes_supported": ["mcp"],
    "bearer_methods_supported": ["header"],
}

ACCEPT = "application/json, text/event-stream"


SERVER = ImapServer("imaps://imap.example.test:993", "imap.example.test", 993, True)
KEYS = {"john@rkroll.com": b"\x01" * 32, "alice@example.test": b"\x02" * 32}


@pytest.fixture
def cfg(tmp_path, resource_key):
    return ServeConfig(
        resource=AUD,
        issuer=ISS,
        allowed=",".join(KEYS),
        resource_key=resource_key,
        credentials_db=str(tmp_path / "credentials.db"),
        servers=[SERVER],
        setup_client_id="https://mailbox.example/oauth/client.json",
    )


class FakeClient:
    def __init__(self, username):
        self.username = username
        self.in_list = False

    def list_folders(self):
        assert not self.in_list, "list_folders entered concurrently"
        self.in_list = True
        try:
            time.sleep(0.02)
            return [f"INBOX-{self.username}"]
        finally:
            self.in_list = False

    def disconnect(self):
        pass


@pytest.fixture
def clients():
    return {}


@pytest.fixture
def pool(cfg, clients):
    store = CredentialStore(cfg.credentials_db)
    for sub, key in KEYS.items():
        store.put(key, {"server": SERVER.url, "username": sub, "password": f"secret-pw-{sub}"})

    def connect(config):
        assert config.password == f"secret-pw-{config.username}"
        return clients.setdefault(config.username, FakeClient(config.username))

    return MailboxPool(store, [SERVER], "https://mailbox.example", connect=connect)


@pytest.fixture
def fake(clients):
    return clients.setdefault("john@rkroll.com", FakeClient("john@rkroll.com"))


@pytest.fixture
def user_token(make_token):
    def make(sub="john@rkroll.com"):
        return make_token(sub=sub, rk=wrap(KEYS[sub], VECTOR["resource_public_jwk"]))

    return make


@pytest.fixture
def http(cfg, cache, pool, fake):
    app = build_app(cfg, keys=cache, pool=pool).streamable_http_app()
    with TestClient(app, base_url="https://mailbox.example") as client:
        yield client


def _data(response):
    for line in response.text.splitlines():
        if line.startswith("data:"):
            return json.loads(line[5:].strip())
    raise AssertionError(f"no SSE data in {response.text!r}")


class Mcp:
    def __init__(self, client, token, host=None):
        self.client = client
        self.headers = {"Authorization": f"Bearer {token}", "Accept": ACCEPT}
        if host:
            self.headers["Host"] = host
        self.session = None

    def _post(self, body):
        headers = dict(self.headers)
        if self.session:
            headers["mcp-session-id"] = self.session
        return self.client.post("/mcp", json=body, headers=headers)

    def initialize(self):
        r = self._post({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                       "clientInfo": {"name": "t", "version": "0"}},
        })
        self.session = r.headers.get("mcp-session-id")
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return r

    def call(self, method, params=None, id=2):
        body = {"jsonrpc": "2.0", "id": id, "method": method}
        if params is not None:
            body["params"] = params
        return _data(self._post(body))


def test_tools_list_is_exactly_read_tools(http, make_token):
    m = Mcp(http, make_token())
    m.initialize()
    result = m.call("tools/list")
    assert {t["name"] for t in result["result"]["tools"]} == READ_TOOL_NAMES


def test_write_tool_call_is_unknown(http, make_token):
    m = Mcp(http, make_token())
    m.initialize()
    result = m.call("tools/call", {"name": "move_email", "arguments": {"folder": "INBOX", "uid": 1, "dest": "X"}})
    assert result["result"]["isError"] is True
    assert "move_email" in result["result"]["content"][0]["text"]


def test_no_token_401_with_resource_metadata(http):
    r = http.post("/mcp", headers={"Accept": ACCEPT}, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401
    assert 'resource_metadata="https://mailbox.example/.well-known/oauth-protected-resource/mcp"' \
        in r.headers["www-authenticate"]


def test_missing_scope_403(http, make_token):
    r = http.post("/mcp", headers={"Authorization": f"Bearer {make_token(scope='other')}", "Accept": ACCEPT},
                  json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 403


def test_disallowed_sub_401(http, make_token):
    r = http.post("/mcp", headers={"Authorization": f"Bearer {make_token(sub='eve@x')}", "Accept": ACCEPT},
                  json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401


def test_non_string_kid_401(http):
    token = raw_token({"alg": "EdDSA", "typ": "at+jwt", "kid": {}})
    r = http.post("/mcp", headers={"Authorization": f"Bearer {token}", "Accept": ACCEPT},
                  json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401


def test_both_metadata_paths(http):
    for path in ("/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-protected-resource"):
        r = http.get(path)
        assert r.status_code == 200
        assert r.json() == METADATA_BODY


def test_user_check_route_mounted(http, make_token):
    r = http.get("/.well-known/oauth-user-check/mcp",
                 headers={"Authorization": f"Bearer {make_token(typ='user-check+jwt')}"})
    assert (r.status_code, r.json()) == (200, {"allowed": True})


def test_public_host_not_421(http, make_token):
    m = Mcp(http, make_token(), host="mailbox.example")
    r = m.initialize()
    assert r.status_code != 421


class RecordingConnection:
    def __init__(self):
        self.fetched = []

    def select_folder(self, folder):
        return {}

    def fetch(self, uids, items):
        self.fetched.extend(items)
        return {uid: {b"BODY[]": MESSAGE, b"FLAGS": ()} for uid in uids}


MESSAGE = b"From: a@example.com\r\nTo: b@example.com\r\nSubject: hi\r\nMessage-ID: <m@x>\r\n\r\nbody\r\n"


def test_read_email_does_not_set_seen(http, user_token, clients):
    conn = RecordingConnection()
    client = ImapClient(ImapConfig())
    client._client = conn
    clients["john@rkroll.com"] = client
    m = Mcp(http, user_token())
    m.initialize()
    result = m.call("tools/call", {"name": "read_email", "arguments": {"folder": "INBOX", "uid": 7}})
    assert result["result"]["isError"] is False
    assert any(item.startswith("BODY.PEEK[") for item in conn.fetched)
    assert not any(item.startswith(("BODY[", "RFC822")) for item in conn.fetched)


def test_imap_failure_is_error_result(http, user_token, fake):
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise OSError("socket closed")

    fake.fetch_email = boom
    m = Mcp(http, user_token())
    m.initialize()
    result = m.call("tools/call", {"name": "read_email", "arguments": {"folder": "INBOX", "uid": 7}})
    assert result["result"]["isError"] is True
    assert result["result"]["content"][0]["text"].startswith("Error executing tool read_email:")
    assert len(calls) == 2


def test_concurrent_calls_serialize(http, user_token):
    results = []

    def worker():
        m = Mcp(http, user_token())
        m.initialize()
        results.append(m.call("tools/call", {"name": "list_folders", "arguments": {}}))

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 2
    for r in results:
        assert r["result"]["isError"] is False


def test_logs_have_no_token_or_password(http, user_token, caplog):
    token = user_token()
    with caplog.at_level(logging.DEBUG):
        m = Mcp(http, token)
        m.initialize()
        m.call("tools/call", {"name": "list_folders", "arguments": {}})
    text = caplog.text
    assert token not in text
    assert "secret-pw" not in text


def test_two_users_reach_their_own_mailbox(http, user_token, caplog):
    with caplog.at_level(logging.INFO, logger="imap-tool.remote"):
        for sub in KEYS:
            m = Mcp(http, user_token(sub))
            m.initialize()
            result = m.call("tools/call", {"name": "list_folders", "arguments": {}})
            assert result["result"]["structuredContent"]["result"] == [{"folder": f"INBOX-{sub}"}]
    lines = [r.getMessage() for r in caplog.records if r.name == "imap-tool.remote"]
    assert lines == [f"tool=list_folders sub={sub}" for sub in KEYS]
    assert "secret-pw" not in caplog.text


def test_token_without_rk_is_key_error(http, make_token):
    m = Mcp(http, make_token())
    m.initialize()
    result = m.call("tools/call", {"name": "list_folders", "arguments": {}})
    assert result["result"]["isError"] is True
    assert result["result"]["content"][0]["text"] == f"Error executing tool list_folders: {KEY_UNAVAILABLE}"


def test_log_line_names_tool_and_sub(http, user_token, caplog):
    with caplog.at_level(logging.INFO, logger="imap-tool.remote"):
        m = Mcp(http, user_token())
        m.initialize()
        m.call("tools/call", {"name": "list_folders", "arguments": {}})
    lines = [r.getMessage() for r in caplog.records if r.name == "imap-tool.remote"]
    assert lines == ["tool=list_folders sub=john@rkroll.com"]


VALID_ENV = {
    "MCP_RESOURCE_URL": AUD,
    "OAUTH_ISSUER": ISS,
    "ALLOWED_USERS": "john@rkroll.com",
    "RESOURCE_KEY_JWK": json.dumps(VECTOR["resource_private_jwk"]),
    "CREDENTIALS_DB": "/tmp/unused.db",
    "IMAP_SERVERS": "imaps://imap.example.com:993",
}


@pytest.fixture
def env(monkeypatch):
    for name in ("IMAP_HOST", "IMAP_USERNAME", "IMAP_PASSWORD", "SETUP_CLIENT_ID"):
        monkeypatch.delenv(name, raising=False)
    for name, value in VALID_ENV.items():
        monkeypatch.setenv(name, value)
    return monkeypatch


def exit_message(env, **values):
    for name, value in values.items():
        env.setenv(name, value)
    with pytest.raises(SystemExit) as exc:
        ServeConfig.from_env()
    return str(exc.value)


def test_serve_env_valid(env):
    cfg = ServeConfig.from_env()
    assert cfg.resource_key.kid == VECTOR["resource_private_jwk"]["kid"]
    assert cfg.servers == [ImapServer("imaps://imap.example.com:993", "imap.example.com", 993, True)]
    assert cfg.credentials_db == "/tmp/unused.db"
    assert cfg.setup_client_id == "https://mailbox.example/oauth/client.json"


def test_serve_setup_client_id_from_env(env):
    env.setenv("SETUP_CLIENT_ID", "client-1")
    assert ServeConfig.from_env().setup_client_id == "client-1"


@pytest.mark.parametrize("missing", list(VALID_ENV))
def test_serve_missing_env_exits(env, missing):
    env.delenv(missing)
    assert exit_message(env) == f"missing environment variable: {missing}"


def test_serve_allowed_users_without_entries_exits(env):
    assert exit_message(env, ALLOWED_USERS=" , ") == "missing environment variable: ALLOWED_USERS"


@pytest.mark.parametrize("jwk", [
    "not json",
    json.dumps(VECTOR["resource_public_jwk"]),
    json.dumps({**VECTOR["resource_private_jwk"], "crv": "Ed25519"}),
])
def test_serve_bad_resource_key_exits(env, jwk):
    message = exit_message(env, RESOURCE_KEY_JWK=jwk)
    assert message == "invalid environment variable: RESOURCE_KEY_JWK"
    assert VECTOR["resource_private_jwk"]["d"] not in message


@pytest.mark.parametrize("servers", [
    "imap://imap.example.com:143",
    "imaps://imap.example.com",
    "https://imap.example.com:993",
    "imaps://u:p@imap.example.com:993",
    "imaps://imap.example.com:993/INBOX",
    "imaps://imap.example.com:99999",
    " , ",
])
def test_serve_bad_imap_servers_exits(env, servers):
    assert exit_message(env, IMAP_SERVERS=servers) == "invalid environment variable: IMAP_SERVERS"


def test_unwritable_credentials_db_exits(cfg, tmp_path, cache):
    cfg.credentials_db = str(tmp_path / "missing" / "credentials.db")
    with pytest.raises(SystemExit) as exc:
        build_app(cfg, keys=cache)
    assert str(exc.value) == "invalid environment variable: CREDENTIALS_DB"


def test_parse_servers_accepts_loopback_plain_imap():
    assert parse_servers("imaps://imap.example.com:993, imap://127.0.0.1:3143,imap://localhost:143") == [
        ImapServer("imaps://imap.example.com:993", "imap.example.com", 993, True),
        ImapServer("imap://127.0.0.1:3143", "127.0.0.1", 3143, False),
        ImapServer("imap://localhost:143", "localhost", 143, False),
    ]
