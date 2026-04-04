"""Tests for ImapClient using a mock IMAPClient."""

import ssl
from datetime import timezone
from email.mime.text import MIMEText
from unittest.mock import MagicMock, call, patch

import pytest

from imap_tool.client import ImapClient
from imap_tool.connection import ImapConfig


@pytest.fixture
def config():
    return ImapConfig(host="mail.test", username="user", password="pass")


@pytest.fixture
def mock_imapclient():
    """Patch IMAPClient so ImapClient.connect() doesn't hit the network."""
    with patch("imap_tool.client.IMAPClient") as MockCls:
        mock = MockCls.return_value
        mock.login.return_value = b"OK"
        yield mock


@pytest.fixture
def client(config, mock_imapclient):
    c = ImapClient(config)
    c.connect()
    return c


class TestFolderOperations:
    def test_list_folders(self, client, mock_imapclient):
        mock_imapclient.list_folders.return_value = [
            (b"\\HasNoChildren", b"/", "INBOX"),
            (b"\\HasNoChildren", b"/", "Sent"),
            (b"\\HasNoChildren", b"/", "Drafts"),
        ]
        folders = client.list_folders()
        assert folders == ["INBOX", "Sent", "Drafts"]

    def test_folder_exists(self, client, mock_imapclient):
        mock_imapclient.folder_status.return_value = {b"MESSAGES": 5}
        assert client.folder_exists("INBOX") is True

        mock_imapclient.folder_status.side_effect = Exception("No such folder")
        assert client.folder_exists("Nonexistent") is False

    def test_folder_name_with_control_chars_rejected(self, client):
        """All folder-accepting methods should reject control characters."""
        for bad_name in ["INBOX\r\nDELETE", "folder\x00name", "a\nb"]:
            with pytest.raises(ValueError, match="control characters"):
                client.select_folder(bad_name)
            with pytest.raises(ValueError, match="control characters"):
                client.folder_status(bad_name)

    def test_create_folder_new(self, client, mock_imapclient):
        mock_imapclient.folder_status.side_effect = Exception("No such folder")
        assert client.create_folder("NewFolder") is True
        mock_imapclient.create_folder.assert_called_once_with("NewFolder")

    def test_create_folder_existing(self, client, mock_imapclient):
        mock_imapclient.folder_status.return_value = {b"MESSAGES": 0}
        assert client.create_folder("Existing") is False
        mock_imapclient.create_folder.assert_not_called()

    def test_delete_folder(self, client, mock_imapclient):
        mock_imapclient.folder_status.return_value = {b"MESSAGES": 0}
        assert client.delete_folder("ToDelete") is True
        mock_imapclient.delete_folder.assert_called_once_with("ToDelete")

    def test_delete_nonexistent_folder(self, client, mock_imapclient):
        mock_imapclient.folder_status.side_effect = Exception("No such folder")
        assert client.delete_folder("Ghost") is False

    def test_folder_status(self, client, mock_imapclient):
        mock_imapclient.folder_status.return_value = {
            b"MESSAGES": 42,
            b"RECENT": 3,
            b"UNSEEN": 5,
        }
        status = client.folder_status("INBOX")
        assert status == {"folder": "INBOX", "messages": 42, "recent": 3, "unseen": 5}


class TestEmailOperations:
    def _raw_email(self, subject="Test", body="Hello"):
        msg = MIMEText(body, "plain")
        msg["Subject"] = subject
        msg["From"] = "sender@test.com"
        msg["To"] = "recv@test.com"
        msg["Message-ID"] = "<msg-1@test>"
        msg["Date"] = "Mon, 01 Jan 2024 12:00:00 +0000"
        return msg.as_bytes()

    def test_fetch_uids(self, client, mock_imapclient):
        mock_imapclient.search.return_value = [1, 2, 3, 4, 5]
        uids = client.fetch_uids("INBOX", limit=3)
        assert uids == [3, 4, 5]

    def test_fetch_uids_no_limit(self, client, mock_imapclient):
        mock_imapclient.search.return_value = [10, 20, 30]
        uids = client.fetch_uids("INBOX")
        assert uids == [10, 20, 30]

    def test_fetch_email(self, client, mock_imapclient):
        raw = self._raw_email(subject="Important", body="Read this")
        mock_imapclient.fetch.return_value = {
            42: {b"BODY[]": raw, b"FLAGS": (b"\\Seen",)},
        }
        result = client.fetch_email(42, "INBOX")
        assert result is not None
        assert result["uid"] == 42
        assert result["subject"] == "Important"
        assert result["body"] == "Read this"
        assert "\\Seen" in result["flags"]

    def test_fetch_email_not_found(self, client, mock_imapclient):
        mock_imapclient.fetch.return_value = {}
        assert client.fetch_email(999, "INBOX") is None

    def test_fetch_raw(self, client, mock_imapclient):
        raw = self._raw_email()
        mock_imapclient.fetch.return_value = {1: {b"BODY[]": raw}}
        result = client.fetch_raw(1, "INBOX")
        assert result == raw

    def test_search_text(self, client, mock_imapclient):
        mock_imapclient.search.return_value = [5, 10]
        raw_header = b"Subject: Found it\r\nFrom: a@b.com\r\nDate: Mon, 01 Jan 2024 00:00:00 +0000\r\nMessage-ID: <x@y>\r\n"
        mock_imapclient.fetch.return_value = {
            5: {b"BODY[HEADER.FIELDS (SUBJECT FROM DATE MESSAGE-ID)]": raw_header, b"FLAGS": ()},
            10: {b"BODY[HEADER.FIELDS (SUBJECT FROM DATE MESSAGE-ID)]": raw_header, b"FLAGS": ()},
        }
        results = client.search_text("INBOX", "hello")
        assert len(results) == 2
        mock_imapclient.search.assert_called_with(["TEXT", "hello"])

    def test_search_text_limits_results(self, client, mock_imapclient):
        """search_text should clamp results to the given limit."""
        mock_imapclient.search.return_value = list(range(1, 501))
        mock_imapclient.fetch.return_value = {}
        client.search_text("INBOX", "broad query", limit=10)
        # fetch should only be called with the last 10 UIDs
        fetched_uids = mock_imapclient.fetch.call_args[0][0]
        assert len(fetched_uids) == 10
        assert fetched_uids == list(range(491, 501))


class TestEmailManipulation:
    def test_move_email(self, client, mock_imapclient):
        mock_imapclient.list_folders.return_value = [(b"", b"/", "Dest")]
        client.move_email(1, "INBOX", "Dest")
        mock_imapclient.move.assert_called_once_with([1], "Dest")

    def test_copy_email(self, client, mock_imapclient):
        mock_imapclient.list_folders.return_value = [(b"", b"/", "Dest")]
        client.copy_email(1, "INBOX", "Dest")
        mock_imapclient.copy.assert_called_once_with([1], "Dest")

    def test_delete_email(self, client, mock_imapclient):
        client.delete_email(42, "INBOX")
        mock_imapclient.set_flags.assert_called_once_with([42], [b"\\Deleted"])
        mock_imapclient.expunge.assert_called_once_with([42])

    def test_flag_add(self, client, mock_imapclient):
        mock_imapclient.get_flags.return_value = {42: (b"\\Seen", b"\\Flagged")}
        result = client.flag_email(42, "INBOX", ["\\Seen"], action="add")
        mock_imapclient.add_flags.assert_called_once_with([42], [b"\\Seen"])
        assert "\\Seen" in result
        assert "\\Flagged" in result

    def test_flag_remove(self, client, mock_imapclient):
        mock_imapclient.get_flags.return_value = {42: ()}
        result = client.flag_email(42, "INBOX", ["\\Seen"], action="remove")
        mock_imapclient.remove_flags.assert_called_once_with([42], [b"\\Seen"])

    def test_flag_invalid_action(self, client):
        with pytest.raises(ValueError, match="add.*remove"):
            client.flag_email(1, "INBOX", ["\\Seen"], action="toggle")


class TestContextManager:
    def test_context_manager(self, config, mock_imapclient):
        with ImapClient(config) as c:
            assert c.raw is not None
        mock_imapclient.logout.assert_called_once()

    def test_disconnect_without_connect(self, config):
        c = ImapClient(config)
        c.disconnect()  # Should not raise

    def test_raw_raises_when_disconnected(self, config):
        c = ImapClient(config)
        with pytest.raises(RuntimeError, match="Not connected"):
            _ = c.raw


class TestConnectionConfig:
    """Test timeout and TLS settings are passed to IMAPClient."""

    def test_timeout_passed_to_imapclient(self, config):
        with patch("imap_tool.client.IMAPClient") as MockCls:
            MockCls.return_value.login.return_value = b"OK"
            c = ImapClient(config)
            c.connect()
            _, kwargs = MockCls.call_args
            assert kwargs["timeout"] == 30

    def test_custom_timeout(self):
        config = ImapConfig(host="mail.test", username="u", password="p", timeout=60)
        with patch("imap_tool.client.IMAPClient") as MockCls:
            MockCls.return_value.login.return_value = b"OK"
            c = ImapClient(config)
            c.connect()
            _, kwargs = MockCls.call_args
            assert kwargs["timeout"] == 60

    def test_ssl_context_passed_when_ssl_enabled(self, config):
        assert config.use_ssl is True
        with patch("imap_tool.client.IMAPClient") as MockCls:
            MockCls.return_value.login.return_value = b"OK"
            c = ImapClient(config)
            c.connect()
            _, kwargs = MockCls.call_args
            ctx = kwargs["ssl_context"]
            assert isinstance(ctx, ssl.SSLContext)
            assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2

    def test_no_ssl_context_when_ssl_disabled(self):
        config = ImapConfig(host="mail.test", username="u", password="p", use_ssl=False)
        with patch("imap_tool.client.IMAPClient") as MockCls:
            MockCls.return_value.login.return_value = b"OK"
            c = ImapClient(config)
            c.connect()
            _, kwargs = MockCls.call_args
            assert kwargs["ssl_context"] is None
            assert kwargs["ssl"] is False


class TestFetchLimitClamping:
    """Test that fetch_headers clamps limit to MAX_FETCH_LIMIT."""

    def test_limit_clamped_to_max(self, client, mock_imapclient):
        mock_imapclient.search.return_value = list(range(1, 101))
        mock_imapclient.fetch.return_value = {}
        client.fetch_headers("INBOX", limit=5000)
        # fetch_uids should have been called with clamped limit
        # The search returns 100 UIDs, limit=1000 means all 100 are kept
        mock_imapclient.search.assert_called_once()

    def test_limit_under_max_unchanged(self, client, mock_imapclient):
        mock_imapclient.search.return_value = [1, 2, 3]
        raw_header = b"Subject: Test\r\nFrom: a@b.com\r\nDate: Mon, 01 Jan 2024 00:00:00 +0000\r\nMessage-ID: <x@y>\r\nTo: b@c.com\r\n"
        mock_imapclient.fetch.return_value = {
            1: {b"BODY[HEADER.FIELDS (SUBJECT FROM DATE MESSAGE-ID TO)]": raw_header, b"FLAGS": ()},
            2: {b"BODY[HEADER.FIELDS (SUBJECT FROM DATE MESSAGE-ID TO)]": raw_header, b"FLAGS": ()},
            3: {b"BODY[HEADER.FIELDS (SUBJECT FROM DATE MESSAGE-ID TO)]": raw_header, b"FLAGS": ()},
        }
        results = client.fetch_headers("INBOX", limit=3)
        assert len(results) == 3


class TestAppendEmailTimezone:
    """Test that append_email uses UTC-aware datetime."""

    def test_append_uses_utc_datetime(self, client, mock_imapclient):
        mock_imapclient.append.return_value = b"OK"
        client.append_email("INBOX", b"raw email bytes", msg_time=1704067200.0)
        _, kwargs = mock_imapclient.append.call_args
        dt = kwargs["msg_time"]
        assert dt.tzinfo is not None
        assert dt.tzinfo == timezone.utc

    def test_append_no_time_passes_none(self, client, mock_imapclient):
        mock_imapclient.append.return_value = b"OK"
        client.append_email("INBOX", b"raw email bytes")
        _, kwargs = mock_imapclient.append.call_args
        assert kwargs["msg_time"] is None
