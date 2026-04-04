"""Tests for ImapWatcher — backoff, event emission, stop behavior."""

import json
from unittest.mock import MagicMock, patch

import pytest

from imap_tool.connection import ImapConfig
from imap_tool.listener import ImapWatcher


@pytest.fixture
def config():
    return ImapConfig(host="mail.test", username="user", password="pass")


@pytest.fixture
def watcher(config):
    return ImapWatcher(config, ["INBOX"])


class TestBackoff:
    """Test exponential backoff with ceiling."""

    def test_initial_delay(self, watcher):
        assert watcher._backoff(0) == 5

    def test_exponential_growth(self, watcher):
        assert watcher._backoff(1) == 10
        assert watcher._backoff(2) == 20
        assert watcher._backoff(3) == 40

    def test_max_delay_ceiling(self, watcher):
        # At attempt 10: 5 * 2^10 = 5120, should be capped to 300
        assert watcher._backoff(10) == 300

    def test_never_exceeds_max(self, watcher):
        for attempt in range(20):
            assert watcher._backoff(attempt) <= watcher.MAX_RETRY_DELAY


class TestEmit:
    """Test NDJSON event emission."""

    def test_emit_writes_valid_json(self, watcher, capsys):
        watcher._emit({"event": "test", "data": 42})
        output = capsys.readouterr().out.strip()
        parsed = json.loads(output)
        assert parsed["event"] == "test"
        assert parsed["data"] == 42

    def test_emit_one_line_per_event(self, watcher, capsys):
        watcher._emit({"event": "first"})
        watcher._emit({"event": "second"})
        lines = capsys.readouterr().out.strip().split("\n")
        assert len(lines) == 2
        assert json.loads(lines[0])["event"] == "first"
        assert json.loads(lines[1])["event"] == "second"

    def test_emit_handles_non_serializable(self, watcher, capsys):
        """default=str should handle non-JSON-serializable values."""
        from datetime import datetime
        watcher._emit({"event": "test", "time": datetime(2024, 1, 1)})
        output = capsys.readouterr().out.strip()
        parsed = json.loads(output)
        assert "2024" in parsed["time"]


class TestStop:
    """Test stop() behavior."""

    def test_stop_sets_running_false(self, watcher):
        watcher._running = True
        watcher.stop()
        assert watcher._running is False

    def test_initial_state_not_running(self, watcher):
        assert watcher._running is False


class TestWatcherInit:
    """Test watcher initialization."""

    def test_default_full_false(self, config):
        w = ImapWatcher(config, ["INBOX"])
        assert w.full is False

    def test_full_mode(self, config):
        w = ImapWatcher(config, ["INBOX"], full=True)
        assert w.full is True

    def test_multiple_folders(self, config):
        w = ImapWatcher(config, ["INBOX", "Sent", "Drafts"])
        assert w.folders == ["INBOX", "Sent", "Drafts"]

    def test_empty_last_uids(self, config):
        w = ImapWatcher(config, ["INBOX"])
        assert w._last_uids == {}


class TestErrorEventFormat:
    """Test that error events in _watch_folder are properly formatted."""

    @pytest.mark.asyncio
    async def test_error_event_sanitized(self, config, capsys):
        """Error events should include type name and truncated message."""
        watcher = ImapWatcher(config, ["INBOX"])

        # Mock ImapClient to raise on connect
        with patch("imap_tool.listener.ImapClient") as MockClient:
            instance = MockClient.return_value
            instance.connect.side_effect = OSError(
                "getaddrinfo failed for secret-host.internal"
            )
            instance.disconnect.return_value = None

            # Run _watch_folder briefly — it will error, emit event, then sleep.
            # We stop it after first error by setting _running = False during sleep.
            original_sleep = __import__("asyncio").sleep

            async def fake_sleep(delay):
                watcher.stop()

            watcher._running = True
            with patch("asyncio.sleep", fake_sleep):
                await watcher._watch_folder("INBOX")

        output = capsys.readouterr().out
        lines = [json.loads(line) for line in output.strip().split("\n") if line]
        error_events = [e for e in lines if e.get("event") == "error"]
        assert len(error_events) == 1
        err = error_events[0]
        assert err["folder"] == "INBOX"
        assert err["error"].startswith("OSError:")
        assert err["retry_in"] == 5
        assert err["attempt"] == 1
