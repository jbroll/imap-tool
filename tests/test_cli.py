"""Tests for CLI argument parsing and command dispatch."""

import json
import sys
from unittest.mock import patch

import pytest

from imap_tool.cli import _read_password_file, build_parser, main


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
        args = parser.parse_args([
            "flag", "INBOX", "add", "42", "--flags", "\\Seen", "\\Flagged",
        ])
        assert args.folder == "INBOX"
        assert args.uids == [42]
        assert args.action == "add"
        assert args.flags == ["\\Seen", "\\Flagged"]

    def test_flag_parses_batch_uids(self):
        parser = build_parser()
        args = parser.parse_args([
            "flag", "INBOX", "remove", "1", "2", "3", "--flags", "seen",
        ])
        assert args.uids == [1, 2, 3]
        assert args.action == "remove"
        assert args.flags == ["seen"]

    def test_search_structured_flags(self):
        parser = build_parser()
        args = parser.parse_args([
            "search", "INBOX",
            "--from", "alice@example.com",
            "--subject", "invoice",
            "--since", "2026-01-01",
            "--unseen",
        ])
        assert args.from_ == "alice@example.com"
        assert args.subject == "invoice"
        assert args.since == "2026-01-01"
        assert args.unseen is True
        assert args.query is None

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

    def test_connection_error_sanitized(self, capsys, monkeypatch):
        """Connection errors should not leak raw server details."""
        monkeypatch.setenv("IMAP_HOST", "mail.test")
        monkeypatch.setenv("IMAP_USERNAME", "user")
        monkeypatch.setenv("IMAP_PASSWORD", "pass")

        with patch("imap_tool.cli.ImapClient") as MockClient:
            MockClient.return_value.connect.side_effect = OSError(
                "getaddrinfo failed for secret-internal-host.corp.net"
            )
            with pytest.raises(SystemExit):
                sys.argv = ["imap-tool", "folders"]
                main()

        stderr = capsys.readouterr().err
        error = json.loads(stderr)
        # Should NOT contain the internal hostname
        assert "secret-internal-host" not in error["error"]
        assert "IMAP_HOST" in error["error"]

    def test_generic_error_truncated(self, capsys, monkeypatch):
        """Generic errors should include type name and be truncated."""
        monkeypatch.setenv("IMAP_HOST", "mail.test")
        monkeypatch.setenv("IMAP_USERNAME", "user")
        monkeypatch.setenv("IMAP_PASSWORD", "pass")

        with patch("imap_tool.cli.ImapClient") as MockClient:
            instance = MockClient.return_value
            instance.connect.return_value = None
            instance.list_folders.side_effect = RuntimeError("x" * 500)
            instance.disconnect.return_value = None
            with pytest.raises(SystemExit):
                sys.argv = ["imap-tool", "folders"]
                main()

        stderr = capsys.readouterr().err
        error = json.loads(stderr)
        assert error["error"].startswith("RuntimeError:")
        # Message should be truncated to 200 chars
        assert len(error["error"]) < 220


class TestPasswordFile:
    """Test --password-file reading."""

    def test_read_password_from_file(self, tmp_path):
        pw_file = tmp_path / "password.txt"
        pw_file.write_text("my-secret-password\n")
        result = _read_password_file(str(pw_file))
        assert result == "my-secret-password"

    def test_read_password_strips_whitespace(self, tmp_path):
        pw_file = tmp_path / "password.txt"
        pw_file.write_text("  spaced-password  \n")
        result = _read_password_file(str(pw_file))
        assert result == "spaced-password"

    def test_read_password_from_stdin(self, monkeypatch):
        import io
        monkeypatch.setattr("sys.stdin", io.StringIO("stdin-password\n"))
        result = _read_password_file("-")
        assert result == "stdin-password"


def test_keygen_prints_matching_key_pair(capsys, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["imap-tool", "keygen"])
    main()
    private, public = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert private["kid"] == public["kid"] and private["kid"]
    assert private["crv"] == public["crv"] == "X25519"
    assert "d" in private and "d" not in public
    assert {k: v for k, v in private.items() if k != "d"} == public
