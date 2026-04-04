"""Tests for MCP server tool definitions."""

from unittest.mock import MagicMock, patch

import pytest

from imap_tool.connection import ImapConfig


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
        mock_client.fetch_headers.assert_called_once_with("INBOX", limit=10)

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

        mock_client.search_text.return_value = [{"uid": 5, "subject": "Match"}]
        result = search_emails("INBOX", "hello")
        assert len(result) == 1
        mock_client.search_text.assert_called_once_with("INBOX", "hello")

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
        mock_client.fetch_headers.assert_called_once_with("INBOX", limit=1)

    def test_list_emails_clamps_limit_high(self, mock_client):
        from imap_tool.mcp_server import list_emails

        mock_client.fetch_headers.return_value = []
        list_emails("INBOX", limit=99999)
        mock_client.fetch_headers.assert_called_once_with("INBOX", limit=1000)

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
            new_client.fetch_headers.assert_called_once_with("INBOX", limit=5)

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
