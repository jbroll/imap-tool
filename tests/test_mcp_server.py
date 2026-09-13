"""Tests for MCP server tool definitions."""

import base64
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def mock_client():
    """Provide a mock ImapClient and patch _get_client to return it."""
    with patch("imap_tool.mcp_server._get_client") as get_client:
        client = MagicMock()
        get_client.return_value = client
        yield client


class TestMcpTools:
    """Test that MCP tool functions call the right client methods."""

    def test_list_folders(self, mock_client):
        from imap_tool.mcp_server import list_folders

        mock_client.list_folders.return_value = ["INBOX", "Sent"]
        mock_client.folder_status.side_effect = [
            {"folder": "INBOX", "messages": 10, "recent": 0, "unseen": 2},
            {"folder": "Sent", "messages": 5, "recent": 0, "unseen": 0},
        ]

        result = list_folders()
        assert len(result) == 2
        assert result[0]["folder"] == "INBOX"
        assert result[1]["folder"] == "Sent"

    def test_list_emails(self, mock_client):
        from imap_tool.mcp_server import list_emails

        mock_client.fetch_headers.return_value = [
            {"uid": 1, "subject": "Hello"},
        ]

        result = list_emails("INBOX", limit=10)
        assert len(result) == 1
        mock_client.fetch_headers.assert_called_once_with(
            "INBOX", limit=10, order="newest",
            unseen=None, since=None, before=None,
        )

    def test_list_emails_unseen_filter(self, mock_client):
        from imap_tool.mcp_server import list_emails

        mock_client.fetch_headers.return_value = []
        list_emails("INBOX", limit=10, unseen_only=True, since="2026-01-01")
        _, kwargs = mock_client.fetch_headers.call_args
        assert kwargs["unseen"] is True
        assert kwargs["since"] == "2026-01-01"

    def test_read_email(self, mock_client):
        from imap_tool.mcp_server import read_email

        mock_client.fetch_email.return_value = {
            "uid": 42, "subject": "Test", "body": "Content",
        }

        result = read_email("INBOX", 42)
        assert result["uid"] == 42
        assert result["body"] == "Content"

    def test_read_email_not_found(self, mock_client):
        from imap_tool.mcp_server import read_email

        mock_client.fetch_email.return_value = None
        result = read_email("INBOX", 999)
        assert "error" in result

    def test_search_emails(self, mock_client):
        from imap_tool.mcp_server import search_emails

        mock_client.search_structured.return_value = [{"uid": 5, "subject": "Match"}]
        result = search_emails("INBOX", query="hello")
        assert len(result) == 1
        mock_client.search_structured.assert_called_once()
        _, kwargs = mock_client.search_structured.call_args
        assert kwargs["text"] == "hello"

    def test_search_emails_structured(self, mock_client):
        from imap_tool.mcp_server import search_emails

        mock_client.search_structured.return_value = []
        search_emails(
            "INBOX",
            from_="alice@example.com",
            subject="invoice",
            since="2026-01-01",
            unseen=True,
            limit=50,
        )
        _, kwargs = mock_client.search_structured.call_args
        assert kwargs["from_"] == "alice@example.com"
        assert kwargs["subject"] == "invoice"
        assert kwargs["since"] == "2026-01-01"
        assert kwargs["unseen"] is True
        assert kwargs["limit"] == 50

    def test_search_emails_empty_returns_empty(self, mock_client):
        """Empty search (no filters) should not dump the whole folder."""
        from imap_tool.mcp_server import search_emails

        result = search_emails("INBOX")
        assert result == []
        mock_client.search_structured.assert_not_called()

    def test_move_email(self, mock_client):
        from imap_tool.mcp_server import move_email

        result = move_email("INBOX", 1, "Archive")
        assert result["ok"] is True
        assert result["action"] == "move"
        mock_client.move_email.assert_called_once_with(1, "INBOX", "Archive")

    def test_copy_email(self, mock_client):
        from imap_tool.mcp_server import copy_email

        result = copy_email("INBOX", 1, "Backup")
        assert result["ok"] is True
        mock_client.copy_email.assert_called_once_with(1, "INBOX", "Backup")

    def test_delete_email(self, mock_client):
        from imap_tool.mcp_server import delete_email

        result = delete_email("INBOX", 42)
        assert result["ok"] is True
        mock_client.delete_email.assert_called_once_with(42, "INBOX")

    def test_flag_email(self, mock_client):
        from imap_tool.mcp_server import flag_email

        mock_client.flag_email.return_value = ["\\Seen", "\\Flagged"]
        result = flag_email("INBOX", 42, "add", ["\\Seen"])
        assert result["ok"] is True
        assert "\\Seen" in result["flags_current"]

    def test_flag_email_invalid_action(self, mock_client):
        from imap_tool.mcp_server import flag_email

        result = flag_email("INBOX", 42, "toggle", ["\\Seen"])
        assert "error" in result
        mock_client.flag_email.assert_not_called()

    def test_list_emails_clamps_limit(self, mock_client):
        from imap_tool.mcp_server import list_emails

        mock_client.fetch_headers.return_value = []
        list_emails("INBOX", limit=-5)
        _, kwargs = mock_client.fetch_headers.call_args
        assert kwargs["limit"] == 1

    def test_list_emails_clamps_limit_high(self, mock_client):
        from imap_tool.mcp_server import list_emails

        mock_client.fetch_headers.return_value = []
        list_emails("INBOX", limit=99999)
        _, kwargs = mock_client.fetch_headers.call_args
        assert kwargs["limit"] == 1000

    def test_create_folder(self, mock_client):
        from imap_tool.mcp_server import create_folder

        mock_client.create_folder.return_value = True
        result = create_folder("NewFolder")
        assert result["created"] is True

    def test_create_folder_existing(self, mock_client):
        from imap_tool.mcp_server import create_folder

        mock_client.create_folder.return_value = False
        result = create_folder("Existing")
        assert result["existed"] is True

    def test_delete_folder(self, mock_client):
        from imap_tool.mcp_server import delete_folder

        mock_client.delete_folder.return_value = True
        result = delete_folder("OldFolder")
        assert result["deleted"] is True

    def test_delete_folder_not_found(self, mock_client):
        from imap_tool.mcp_server import delete_folder

        mock_client.delete_folder.return_value = False
        result = delete_folder("Ghost")
        assert "error" in result


class TestBatchMcpTools:
    def test_move_emails(self, mock_client):
        from imap_tool.mcp_server import move_emails

        mock_client.move_emails.return_value = 3
        result = move_emails("INBOX", [1, 2, 3], "Archive")
        assert result["ok"] is True
        assert result["count"] == 3
        mock_client.move_emails.assert_called_once_with([1, 2, 3], "INBOX", "Archive")

    def test_move_emails_empty(self, mock_client):
        from imap_tool.mcp_server import move_emails

        result = move_emails("INBOX", [], "Archive")
        assert "error" in result
        mock_client.move_emails.assert_not_called()

    def test_delete_emails(self, mock_client):
        from imap_tool.mcp_server import delete_emails

        mock_client.delete_emails.return_value = 2
        result = delete_emails("INBOX", [10, 20])
        assert result["count"] == 2

    def test_flag_emails(self, mock_client):
        from imap_tool.mcp_server import flag_emails

        mock_client.flag_emails.return_value = {1: ["\\Seen"], 2: ["\\Seen"]}
        result = flag_emails("INBOX", [1, 2], "add", ["seen"])
        assert result["ok"] is True
        assert result["flags_current"][1] == ["\\Seen"]

    def test_mark_read_shortcut(self, mock_client):
        from imap_tool.mcp_server import mark_read

        mock_client.flag_emails.return_value = {1: ["\\Seen"]}
        result = mark_read("INBOX", [1])
        assert result["ok"] is True
        args, _ = mock_client.flag_emails.call_args
        assert args[2] == ["\\Seen"]
        assert args[3] == "add"


class TestReadEmailOptions:
    def test_read_email_with_truncation_kwargs(self, mock_client):
        from imap_tool.mcp_server import read_email

        mock_client.fetch_email.return_value = {"uid": 1, "body": "x"}
        read_email("INBOX", 1, max_body_chars=500, include_attachments=False)
        _, kwargs = mock_client.fetch_email.call_args
        assert kwargs["max_body_chars"] == 500
        assert kwargs["include_attachments"] is False

    def test_read_email_zero_means_no_limit(self, mock_client):
        from imap_tool.mcp_server import read_email

        mock_client.fetch_email.return_value = {"uid": 1, "body": "x"}
        read_email("INBOX", 1, max_body_chars=0)
        _, kwargs = mock_client.fetch_email.call_args
        assert kwargs["max_body_chars"] is None


class TestFetchAttachmentTool:
    def test_fetch_attachment_returns_base64(self, mock_client):
        from imap_tool.mcp_server import fetch_attachment

        mock_client.fetch_attachment.return_value = {
            "filename": "f.bin",
            "content_type": "application/octet-stream",
            "size": 4,
            "content_bytes": b"data",
        }
        result = fetch_attachment("INBOX", 1, "f.bin")
        assert "content_base64" in result
        assert "content_bytes" not in result
        assert base64.b64decode(result["content_base64"]) == b"data"

    def test_fetch_attachment_not_found(self, mock_client):
        from imap_tool.mcp_server import fetch_attachment

        mock_client.fetch_attachment.return_value = None
        result = fetch_attachment("INBOX", 1, "missing")
        assert "error" in result
        assert result["code"] == "not_found"


class TestAppendEmailTool:
    def test_append_email(self, mock_client):
        from imap_tool.mcp_server import append_email

        mock_client.append_email.return_value = 42
        raw_b64 = base64.b64encode(b"From: a\r\n\r\nbody").decode()
        result = append_email("Drafts", raw_b64, flags=["\\Draft"])
        assert result["ok"] is True
        assert result["uid"] == 42
        # Verify bytes were decoded
        args, _ = mock_client.append_email.call_args
        assert args[1] == b"From: a\r\n\r\nbody"
        assert args[2] == ("\\Draft",)

    def test_append_email_bad_base64(self, mock_client):
        from imap_tool.mcp_server import append_email

        result = append_email("Drafts", "not-valid-base64!!!")
        assert "error" in result
        assert result["code"] == "bad_argument"
        mock_client.append_email.assert_not_called()


class TestMailboxSummaryTool:
    def test_mailbox_summary(self, mock_client):
        from imap_tool.mcp_server import mailbox_summary

        mock_client.mailbox_summary.return_value = {
            "folders": [{"folder": "INBOX", "messages": 5, "recent": 0, "unseen": 2}],
            "total_messages": 5,
            "total_unseen": 2,
            "folder_count": 1,
        }
        result = mailbox_summary()
        assert result["total_unseen"] == 2


class TestListFoldersOptions:
    def test_list_folders_names_only_by_default(self, mock_client):
        from imap_tool.mcp_server import list_folders

        mock_client.list_folders.return_value = ["INBOX", "Sent"]
        result = list_folders()
        assert result == [{"folder": "INBOX"}, {"folder": "Sent"}]
        mock_client.folder_status.assert_not_called()

    def test_list_folders_with_status(self, mock_client):
        from imap_tool.mcp_server import list_folders

        mock_client.list_folders.return_value = ["INBOX"]
        mock_client.folder_status.return_value = {
            "folder": "INBOX", "messages": 10, "recent": 0, "unseen": 3,
        }
        result = list_folders(with_status=True)
        assert result[0]["messages"] == 10


class TestReconnection:
    """Test auto-reconnect on connection errors."""

    def test_reconnect_on_connection_error(self):
        """Verify reconnect creates a new client and retries on that client."""
        from imap_tool.mcp_server import list_emails

        old_client = MagicMock()
        old_client.fetch_headers.side_effect = OSError("Connection reset by peer")

        new_client = MagicMock()
        new_client.fetch_headers.return_value = [{"uid": 1, "subject": "Hello"}]

        with patch("imap_tool.mcp_server._get_client") as get_client, \
             patch("imap_tool.mcp_server._reconnect") as reconnect:
            get_client.return_value = old_client
            reconnect.return_value = new_client

            result = list_emails("INBOX", limit=5)
            assert len(result) == 1
            reconnect.assert_called_once()
            # The retry must call the NEW client, not the old one
            new_client.fetch_headers.assert_called_once()
            _, kwargs = new_client.fetch_headers.call_args
            assert kwargs["limit"] == 5

    def test_non_connection_error_not_retried(self, mock_client):
        from imap_tool.mcp_server import read_email

        mock_client.fetch_email.side_effect = ValueError("bad uid")

        with pytest.raises(ValueError, match="bad uid"):
            read_email("INBOX", 42)

    def test_reconnect_on_imapclient_abort_error(self):
        """IMAPClientAbortError should trigger reconnect."""
        from imapclient.exceptions import IMAPClientAbortError

        from imap_tool.mcp_server import list_emails

        old_client = MagicMock()
        old_client.fetch_headers.side_effect = IMAPClientAbortError(
            "command FETCH illegal in state LOGOUT"
        )

        new_client = MagicMock()
        new_client.fetch_headers.return_value = [{"uid": 1, "subject": "Recovered"}]

        with patch("imap_tool.mcp_server._get_client") as get_client, \
             patch("imap_tool.mcp_server._reconnect") as reconnect:
            get_client.return_value = old_client
            reconnect.return_value = new_client

            result = list_emails("INBOX", limit=5)
            assert len(result) == 1
            reconnect.assert_called_once()
