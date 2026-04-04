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

    def test_reconnect_on_connection_error(self, mock_client):
        from imap_tool.mcp_server import list_folders

        # First call raises connection error, second succeeds
        mock_client.list_folders.side_effect = [
            OSError("Connection reset by peer"),
            ["INBOX"],
        ]
        mock_client.folder_status.return_value = {
            "folder": "INBOX", "messages": 0, "recent": 0, "unseen": 0,
        }

        with patch("imap_tool.mcp_server._reconnect") as reconnect:
            reconnect.return_value = mock_client
            result = list_folders()
            assert len(result) == 1
            reconnect.assert_called_once()
