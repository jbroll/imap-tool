import json
import logging
import threading
import time

import pytest
from starlette.testclient import TestClient

from imap_tool import mcp_server
from imap_tool.client import ImapClient
from imap_tool.connection import ImapConfig
from imap_tool.remote_server import ServeConfig, build_app

from .conftest import AUD, ISS, raw_token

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


@pytest.fixture
def cfg():
    return ServeConfig(resource=AUD, issuer=ISS, allowed="john@rkroll.com")


class FakeClient:
    def __init__(self):
        self.in_list = False

    def list_folders(self):
        assert not self.in_list, "list_folders entered concurrently"
        self.in_list = True
        try:
            time.sleep(0.02)
            return ["INBOX"]
        finally:
            self.in_list = False


@pytest.fixture
def fake(monkeypatch):
    client = FakeClient()
    monkeypatch.setattr(mcp_server, "_config", object())
    monkeypatch.setattr(mcp_server, "_client", client)
    return client


@pytest.fixture
def http(cfg, cache, fake):
    app = build_app(cfg, keys=cache).streamable_http_app()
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


def test_read_email_does_not_set_seen(http, make_token, monkeypatch):
    conn = RecordingConnection()
    client = ImapClient(ImapConfig())
    client._client = conn
    monkeypatch.setattr(mcp_server, "_client", client)
    m = Mcp(http, make_token())
    m.initialize()
    result = m.call("tools/call", {"name": "read_email", "arguments": {"folder": "INBOX", "uid": 7}})
    assert result["result"]["isError"] is False
    assert any(item.startswith("BODY.PEEK[") for item in conn.fetched)
    assert not any(item.startswith(("BODY[", "RFC822")) for item in conn.fetched)


def test_imap_failure_is_error_result(http, make_token, fake, monkeypatch):
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise OSError("socket closed")

    fake.fetch_email = boom
    monkeypatch.setattr(mcp_server, "_reconnect", lambda: fake)
    m = Mcp(http, make_token())
    m.initialize()
    result = m.call("tools/call", {"name": "read_email", "arguments": {"folder": "INBOX", "uid": 7}})
    assert result["result"]["isError"] is True
    assert result["result"]["content"][0]["text"].startswith("Error executing tool read_email:")
    assert len(calls) == 2


def test_concurrent_calls_serialize(http, make_token):
    results = []

    def worker():
        m = Mcp(http, make_token())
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


def test_logs_have_no_token_or_password(http, make_token, caplog, monkeypatch):
    monkeypatch.setenv("IMAP_PASSWORD", "super-secret-pw")
    token = make_token()
    with caplog.at_level(logging.INFO):
        m = Mcp(http, token)
        m.initialize()
        m.call("tools/call", {"name": "list_folders", "arguments": {}})
    text = caplog.text
    assert token not in text
    assert "super-secret-pw" not in text


def test_log_line_names_tool_and_sub(http, make_token, caplog):
    with caplog.at_level(logging.INFO, logger="imap-tool.remote"):
        m = Mcp(http, make_token())
        m.initialize()
        m.call("tools/call", {"name": "list_folders", "arguments": {}})
    lines = [r.getMessage() for r in caplog.records if r.name == "imap-tool.remote"]
    assert lines == ["tool=list_folders sub=john@rkroll.com"]


ENV_ORDER = ["IMAP_HOST", "IMAP_USERNAME", "IMAP_PASSWORD", "MCP_RESOURCE_URL", "OAUTH_ISSUER", "ALLOWED_USERS"]


@pytest.mark.parametrize("missing", ENV_ORDER)
def test_serve_missing_env_exits(monkeypatch, missing):
    for name in ENV_ORDER:
        monkeypatch.setenv(name, "v")
    monkeypatch.delenv(missing, raising=False)
    with pytest.raises(SystemExit) as exc:
        ServeConfig.from_env()
    assert str(exc.value) == f"missing environment variable: {missing}"


def test_serve_allowed_users_without_entries_exits(monkeypatch):
    for name in ENV_ORDER:
        monkeypatch.setenv(name, "v")
    monkeypatch.setenv("ALLOWED_USERS", " , ")
    with pytest.raises(SystemExit) as exc:
        ServeConfig.from_env()
    assert str(exc.value) == "missing environment variable: ALLOWED_USERS"
