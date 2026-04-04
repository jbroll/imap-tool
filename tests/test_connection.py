"""Tests for ImapConfig construction and validation."""

import os

import pytest

from imap_tool.connection import ImapConfig


class TestImapConfigFromEnv:
    def test_defaults(self, monkeypatch):
        monkeypatch.delenv("IMAP_HOST", raising=False)
        monkeypatch.delenv("IMAP_PORT", raising=False)
        monkeypatch.delenv("IMAP_USERNAME", raising=False)
        monkeypatch.delenv("IMAP_PASSWORD", raising=False)
        monkeypatch.delenv("IMAP_SSL", raising=False)

        config = ImapConfig.from_env()
        assert config.host == ""
        assert config.port == 993
        assert config.username == ""
        assert config.password == ""
        assert config.use_ssl is True

    def test_from_env_vars(self, monkeypatch):
        monkeypatch.setenv("IMAP_HOST", "mail.example.com")
        monkeypatch.setenv("IMAP_PORT", "143")
        monkeypatch.setenv("IMAP_USERNAME", "alice")
        monkeypatch.setenv("IMAP_PASSWORD", "s3cret")
        monkeypatch.setenv("IMAP_SSL", "false")

        config = ImapConfig.from_env()
        assert config.host == "mail.example.com"
        assert config.port == 143
        assert config.username == "alice"
        assert config.password == "s3cret"
        assert config.use_ssl is False

    def test_cli_overrides_take_precedence(self, monkeypatch):
        monkeypatch.setenv("IMAP_HOST", "env-host")
        monkeypatch.setenv("IMAP_USERNAME", "env-user")

        config = ImapConfig.from_env(host="cli-host", username=None)
        assert config.host == "cli-host"
        assert config.username == "env-user"

    def test_ssl_disabled_variants(self, monkeypatch):
        for val in ("false", "0", "no", "False", "NO"):
            monkeypatch.setenv("IMAP_SSL", val)
            config = ImapConfig.from_env()
            assert config.use_ssl is False, f"IMAP_SSL={val} should disable SSL"

    def test_ssl_enabled_by_default(self, monkeypatch):
        monkeypatch.delenv("IMAP_SSL", raising=False)
        config = ImapConfig.from_env()
        assert config.use_ssl is True


class TestImapConfigValidation:
    def test_missing_host(self):
        config = ImapConfig(host="", username="user", password="pass")
        with pytest.raises(ValueError, match="host required"):
            config.validate()

    def test_missing_username(self):
        config = ImapConfig(host="mail.example.com", username="", password="pass")
        with pytest.raises(ValueError, match="username required"):
            config.validate()

    def test_missing_password(self):
        config = ImapConfig(host="mail.example.com", username="user", password="")
        with pytest.raises(ValueError, match="password required"):
            config.validate()

    def test_valid_config(self):
        config = ImapConfig(host="mail.example.com", username="user", password="pass")
        config.validate()  # Should not raise
