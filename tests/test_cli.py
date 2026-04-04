"""Tests for CLI argument parsing and command dispatch."""

import json
import sys
from unittest.mock import MagicMock, patch

import pytest

from imap_tool.cli import build_parser, main


class TestParserStructure:
    def test_no_command_shows_help(self, capsys):
        with pytest.raises(SystemExit) as exc:
            sys.argv = ["imap-tool"]
            main()
        assert exc.value.code == 0

    def test_all_commands_present(self):
        parser = build_parser()
        # Parse --help to check all commands are listed
        expected = [
            "folders", "emails", "read", "raw", "search",
            "move", "copy", "delete", "flag",
            "create-folder", "delete-folder", "watch",
        ]
        for cmd in expected:
            # Each command should parse without error when given minimal args
            # (they'll fail at runtime without connection, but parsing should work)
            assert cmd in parser.format_help()

    def test_emails_requires_folder(self):
        parser = build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["emails"])  # Missing required 'folder'

    def test_read_requires_folder_and_uid(self):
        parser = build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["read", "INBOX"])  # Missing 'uid'

    def test_emails_parses_limit(self):
        parser = build_parser()
        args = parser.parse_args(["emails", "INBOX", "--limit", "10"])
        assert args.folder == "INBOX"
        assert args.limit == 10

    def test_flag_parses_action_and_flags(self):
        parser = build_parser()
        args = parser.parse_args(["flag", "INBOX", "42", "add", "\\Seen", "\\Flagged"])
        assert args.folder == "INBOX"
        assert args.uid == 42
        assert args.action == "add"
        assert args.flags == ["\\Seen", "\\Flagged"]

    def test_watch_default_folder(self):
        parser = build_parser()
        args = parser.parse_args(["watch"])
        assert args.folders == ["INBOX"]
        assert args.full is False

    def test_watch_custom_folders(self):
        parser = build_parser()
        args = parser.parse_args(["watch", "INBOX", "Sent", "--full"])
        assert args.folders == ["INBOX", "Sent"]
        assert args.full is True

    def test_connection_args(self):
        parser = build_parser()
        # Connection args go after the subcommand (argparse subparser namespace)
        args = parser.parse_args([
            "folders",
            "--host", "mail.test",
            "--port", "143",
            "--username", "alice",
            "--password-file", "/tmp/pw.txt",
            "--no-ssl",
        ])
        assert args.host == "mail.test"
        assert args.port == 143
        assert args.username == "alice"
        assert args.password_file == "/tmp/pw.txt"
        assert args.ssl is False


class TestErrorOutput:
    """Verify that errors come out as JSON on stderr."""

    def test_missing_credentials_json_error(self, capsys, monkeypatch):
        monkeypatch.delenv("IMAP_HOST", raising=False)
        monkeypatch.delenv("IMAP_USERNAME", raising=False)
        monkeypatch.delenv("IMAP_PASSWORD", raising=False)

        with pytest.raises(SystemExit) as exc:
            sys.argv = ["imap-tool", "folders"]
            main()

        assert exc.value.code == 1
        stderr = capsys.readouterr().err
        error = json.loads(stderr)
        assert "error" in error
