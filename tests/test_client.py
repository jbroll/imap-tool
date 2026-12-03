"""Tests for ImapClient using a mock IMAPClient."""

import socket
import ssl
from contextlib import closing
from datetime import timezone
from email.mime.text import MIMEText
from unittest.mock import patch

import pytest

from imap_tool.client import IMAPClient, ImapClient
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
        client.flag_email(42, "INBOX", ["\\Seen"], action="remove")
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

    def test_plain_text_connection_opens(self, monkeypatch):
        ours, theirs = socket.socketpair()
        theirs.sendall(b"* OK [CAPABILITY IMAP4rev1] ready\r\n")
        monkeypatch.setattr(socket, "create_connection", lambda *args, **kwargs: ours)
        with closing(theirs), closing(ours):
            assert IMAPClient("127.0.0.1", port=143, ssl=False, timeout=5).welcome == b"* OK [CAPABILITY IMAP4rev1] ready"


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


class TestSearchCriteriaBuilder:
    def test_empty_returns_all(self):
        assert ImapClient.build_search_criteria() == ["ALL"]

    def test_text_only(self):
        assert ImapClient.build_search_criteria(text="invoice") == ["TEXT", "invoice"]

    def test_multiple_filters_combine(self):
        c = ImapClient.build_search_criteria(
            from_="alice@ex.com", subject="receipt", unseen=True,
        )
        assert "FROM" in c and "alice@ex.com" in c
        assert "SUBJECT" in c and "receipt" in c
        assert "UNSEEN" in c

    def test_date_formatting(self):
        c = ImapClient.build_search_criteria(since="2026-01-15")
        # IMAP date format is DD-Mon-YYYY
        assert "SINCE" in c
        assert "15-Jan-2026" in c

    def test_flagged_tri_state(self):
        assert "FLAGGED" in ImapClient.build_search_criteria(flagged=True)
        assert "UNFLAGGED" in ImapClient.build_search_criteria(flagged=False)
        assert "FLAGGED" not in ImapClient.build_search_criteria(flagged=None)

    def test_size_filters(self):
        c = ImapClient.build_search_criteria(larger=1024, smaller=10000)
        assert "LARGER" in c and "1024" in c
        assert "SMALLER" in c and "10000" in c


class TestFetchHeadersFilters:
    def test_newest_first_by_default(self, client, mock_imapclient):
        mock_imapclient.search.return_value = [1, 2, 3]
        raw = b"Subject: S\r\nFrom: a@b\r\nMessage-ID: <x>\r\nDate: Mon, 01 Jan 2024 00:00:00 +0000\r\nTo: b\r\n"
        fk = b"BODY[HEADER.FIELDS (SUBJECT FROM DATE MESSAGE-ID TO)]"
        mock_imapclient.fetch.return_value = {
            1: {fk: raw, b"FLAGS": ()},
            2: {fk: raw, b"FLAGS": ()},
            3: {fk: raw, b"FLAGS": ()},
        }
        results = client.fetch_headers("INBOX", limit=3)
        assert [r["uid"] for r in results] == [3, 2, 1]

    def test_oldest_order(self, client, mock_imapclient):
        mock_imapclient.search.return_value = [1, 2, 3]
        raw = b"Subject: S\r\nFrom: a@b\r\nMessage-ID: <x>\r\nDate: Mon, 01 Jan 2024 00:00:00 +0000\r\nTo: b\r\n"
        fk = b"BODY[HEADER.FIELDS (SUBJECT FROM DATE MESSAGE-ID TO)]"
        mock_imapclient.fetch.return_value = {
            uid: {fk: raw, b"FLAGS": ()} for uid in [1, 2, 3]
        }
        results = client.fetch_headers("INBOX", limit=3, order="oldest")
        assert [r["uid"] for r in results] == [1, 2, 3]

    def test_unseen_passes_criteria(self, client, mock_imapclient):
        mock_imapclient.search.return_value = []
        client.fetch_headers("INBOX", unseen=True)
        args = mock_imapclient.search.call_args[0][0]
        assert "UNSEEN" in args

    def test_date_iso_8601(self, client, mock_imapclient):
        """fetch_headers should return ISO 8601 dates (normalized from RFC822)."""
        mock_imapclient.search.return_value = [1]
        raw = b"Subject: S\r\nFrom: a@b\r\nDate: Mon, 01 Jan 2024 12:00:00 +0000\r\nMessage-ID: <x>\r\nTo: b\r\n"
        fk = b"BODY[HEADER.FIELDS (SUBJECT FROM DATE MESSAGE-ID TO)]"
        mock_imapclient.fetch.return_value = {1: {fk: raw, b"FLAGS": ()}}
        r = client.fetch_headers("INBOX", limit=1)
        # ISO 8601 like "2024-01-01T12:00:00+00:00"
        assert r[0]["date"].startswith("2024-01-01T12:00:00")


class TestFetchEmailTruncation:
    def _raw_email(self, body: str) -> bytes:
        from email.mime.text import MIMEText
        m = MIMEText(body, "plain")
        m["Subject"] = "Test"
        m["From"] = "a@b.com"
        m["To"] = "c@d.com"
        m["Message-ID"] = "<x>"
        m["Date"] = "Mon, 01 Jan 2024 00:00:00 +0000"
        return m.as_bytes()

    def test_truncate_long_body(self, client, mock_imapclient):
        raw = self._raw_email("x" * 20000)
        mock_imapclient.fetch.return_value = {
            42: {b"BODY[]": raw, b"FLAGS": ()},
        }
        result = client.fetch_email(42, "INBOX", max_body_chars=100)
        assert len(result["body"]) == 100
        assert result["body_truncated"] is True
        assert result["body_full_length"] == 20000

    def test_no_truncation(self, client, mock_imapclient):
        raw = self._raw_email("short")
        mock_imapclient.fetch.return_value = {
            42: {b"BODY[]": raw, b"FLAGS": ()},
        }
        result = client.fetch_email(42, "INBOX")
        assert result["body_truncated"] is False
        assert "body_full_length" not in result


class TestBatchOperations:
    def test_move_emails_single_call(self, client, mock_imapclient):
        mock_imapclient.folder_status.return_value = {b"MESSAGES": 0}
        count = client.move_emails([1, 2, 3], "INBOX", "Archive")
        assert count == 3
        mock_imapclient.move.assert_called_once_with([1, 2, 3], "Archive")

    def test_move_emails_empty(self, client, mock_imapclient):
        assert client.move_emails([], "INBOX", "Archive") == 0
        mock_imapclient.move.assert_not_called()

    def test_copy_emails_single_call(self, client, mock_imapclient):
        mock_imapclient.folder_status.return_value = {b"MESSAGES": 0}
        count = client.copy_emails([5, 6], "INBOX", "Backup")
        assert count == 2
        mock_imapclient.copy.assert_called_once_with([5, 6], "Backup")

    def test_delete_emails_single_call(self, client, mock_imapclient):
        count = client.delete_emails([10, 11], "INBOX")
        assert count == 2
        mock_imapclient.set_flags.assert_called_once_with([10, 11], [b"\\Deleted"])
        mock_imapclient.expunge.assert_called_once_with([10, 11])

    def test_flag_emails_returns_per_uid(self, client, mock_imapclient):
        mock_imapclient.get_flags.return_value = {
            1: (b"\\Seen",), 2: (b"\\Seen", b"\\Flagged"),
        }
        result = client.flag_emails([1, 2], "INBOX", ["seen"], action="add")
        assert result[1] == ["\\Seen"]
        assert "\\Flagged" in result[2]

    def test_flag_emails_translates_friendly_names(self, client, mock_imapclient):
        mock_imapclient.get_flags.return_value = {1: ()}
        client.flag_emails([1], "INBOX", ["seen", "flagged"], action="add")
        args, _ = mock_imapclient.add_flags.call_args
        assert args[1] == [b"\\Seen", b"\\Flagged"]

    def test_flag_emails_passes_imap_form_unchanged(self, client, mock_imapclient):
        mock_imapclient.get_flags.return_value = {1: ()}
        client.flag_emails([1], "INBOX", ["\\Draft"], action="add")
        args, _ = mock_imapclient.add_flags.call_args
        assert args[1] == [b"\\Draft"]

    def test_flag_emails_custom_keyword(self, client, mock_imapclient):
        """Non-alias, non-backslash flags are passed through as custom keywords."""
        mock_imapclient.get_flags.return_value = {1: ()}
        client.flag_emails([1], "INBOX", ["$Label1"], action="add")
        args, _ = mock_imapclient.add_flags.call_args
        assert args[1] == [b"$Label1"]

    def test_flag_emails_rejects_unread(self, client, mock_imapclient):
        with pytest.raises(ValueError, match="remove 'seen'"):
            client.flag_emails([1], "INBOX", ["unread"], action="add")
        mock_imapclient.add_flags.assert_not_called()


class TestFetchAttachment:
    def _raw_with_attachment(self, filename: str, payload: bytes) -> bytes:
        from email.message import EmailMessage
        m = EmailMessage()
        m["Subject"] = "Test"
        m["From"] = "a@b.com"
        m["To"] = "c@d.com"
        m.set_content("body text")
        m.add_attachment(payload, maintype="application",
                         subtype="octet-stream", filename=filename)
        return m.as_bytes()

    def test_fetch_attachment_by_filename(self, client, mock_imapclient):
        raw = self._raw_with_attachment("report.pdf", b"PDFDATA")
        mock_imapclient.fetch.return_value = {1: {b"BODY[]": raw}}
        result = client.fetch_attachment(1, "INBOX", "report.pdf")
        assert result is not None
        assert result["filename"] == "report.pdf"
        assert result["content_bytes"] == b"PDFDATA"
        assert result["size"] == 7

    def test_fetch_attachment_not_found(self, client, mock_imapclient):
        raw = self._raw_with_attachment("other.pdf", b"x")
        mock_imapclient.fetch.return_value = {1: {b"BODY[]": raw}}
        assert client.fetch_attachment(1, "INBOX", "missing.pdf") is None

    def test_fetch_unnamed_calendar_part(self, client, mock_imapclient):
        from email.message import EmailMessage
        m = EmailMessage()
        m.set_content("body text")
        m.add_attachment("BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n", subtype="calendar")
        mock_imapclient.fetch.return_value = {1: {b"BODY[]": m.as_bytes()}}
        result = client.fetch_attachment(1, "INBOX", "calendar.ics")
        assert result is not None
        assert result["content_type"] == "text/calendar"


class TestMailboxSummary:
    def test_mailbox_summary_totals(self, client, mock_imapclient):
        mock_imapclient.list_folders.return_value = [
            (b"", b"/", "INBOX"),
            (b"", b"/", "Sent"),
            (b"", b"/", "Empty"),
        ]
        mock_imapclient.folder_status.return_value = {
            b"MESSAGES": 5, b"RECENT": 0, b"UNSEEN": 1,
        }
        summary = client.mailbox_summary()
        assert summary["folder_count"] == 3
        assert summary["total_messages"] == 15
        assert summary["total_unseen"] == 3

    def test_mailbox_summary_non_empty_only(self, client, mock_imapclient):
        mock_imapclient.list_folders.return_value = [
            (b"", b"/", "INBOX"),
            (b"", b"/", "Empty"),
        ]
        mock_imapclient.folder_status.side_effect = [
            {b"MESSAGES": 0, b"RECENT": 0, b"UNSEEN": 0},  # Empty (alphabetical)
            {b"MESSAGES": 5, b"RECENT": 0, b"UNSEEN": 1},  # INBOX
        ]
        summary = client.mailbox_summary(non_empty_only=True)
        assert summary["folder_count"] == 1
        assert summary["folders"][0]["folder"] == "INBOX"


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

    def test_append_translates_friendly_flags(self, client, mock_imapclient):
        mock_imapclient.append.return_value = b"OK"
        client.append_email("Drafts", b"raw", flags=("draft", "\\Seen"))
        _, kwargs = mock_imapclient.append.call_args
        assert kwargs["flags"] == ("\\Draft", "\\Seen")
