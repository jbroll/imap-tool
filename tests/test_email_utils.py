"""Tests for email parsing utilities."""

import email
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from imap_tool.email_utils import (
    _MAX_PARSE_SIZE,
    _parse_csv_summary,
    _parse_json_summary,
    decode_mime_header,
    extract_attachments,
    extract_body,
    extract_date,
    parse_email,
)


# --- Header decoding ---

class TestDecodeMimeHeader:
    def test_plain_ascii(self):
        assert decode_mime_header("Hello World") == "Hello World"

    def test_none_returns_empty(self):
        assert decode_mime_header(None) == ""

    def test_utf8_encoded(self):
        # RFC 2047 encoded header
        encoded = "=?utf-8?B?SGVsbG8gV29ybGQ=?="
        assert decode_mime_header(encoded) == "Hello World"

    def test_iso_8859_encoded(self):
        encoded = "=?iso-8859-1?Q?caf=E9?="
        assert decode_mime_header(encoded) == "caf\xe9"

    def test_mixed_encoded_and_plain(self):
        encoded = "Re: =?utf-8?B?SGVsbG8=?= there"
        result = decode_mime_header(encoded)
        assert "Hello" in result
        assert "Re:" in result

    def test_unknown_charset_falls_back_to_utf8(self):
        # Bogus charset should not crash, should fall back to utf-8
        encoded = "=?x-unknown?Q?Hello?="
        result = decode_mime_header(encoded)
        assert "Hello" in result


# --- Body extraction ---

class TestExtractBody:
    def test_plain_text_message(self):
        msg = MIMEText("Hello, this is the body.", "plain")
        assert extract_body(msg) == "Hello, this is the body."

    def test_html_message(self):
        msg = MIMEText("<p>HTML body</p>", "html")
        body = extract_body(msg)
        assert "HTML body" in body

    def test_multipart_prefers_plain(self):
        msg = MIMEMultipart("alternative")
        msg.attach(MIMEText("Plain version", "plain"))
        msg.attach(MIMEText("<p>HTML version</p>", "html"))
        assert extract_body(msg) == "Plain version"

    def test_multipart_falls_back_to_html(self):
        msg = MIMEMultipart("alternative")
        msg.attach(MIMEText("<p>Only HTML</p>", "html"))
        body = extract_body(msg)
        assert "Only HTML" in body

    def test_empty_message(self):
        msg = email.message_from_string("")
        assert extract_body(msg) == ""


# --- Date extraction ---

class TestExtractDate:
    def test_standard_date(self):
        msg = email.message_from_string("Date: Mon, 01 Jan 2024 12:00:00 +0000\n\nBody")
        result = extract_date(msg)
        assert result is not None
        assert "2024-01-01" in result

    def test_missing_date(self):
        msg = email.message_from_string("Subject: no date\n\nBody")
        assert extract_date(msg) is None

    def test_malformed_date_returned_as_string(self):
        msg = email.message_from_string("Date: not-a-real-date\n\nBody")
        result = extract_date(msg)
        assert result == "not-a-real-date"


# --- Attachment extraction ---

class TestExtractAttachments:
    def test_no_attachments(self):
        msg = MIMEText("Just a body", "plain")
        assert extract_attachments(msg) == []

    def test_text_attachment(self):
        msg = MIMEMultipart()
        msg.attach(MIMEText("Body text", "plain"))
        att = MIMEText("Attachment content", "plain")
        att.add_header("Content-Disposition", "attachment", filename="notes.txt")
        msg.attach(att)

        attachments = extract_attachments(msg)
        assert len(attachments) == 1
        assert attachments[0]["filename"] == "notes.txt"
        assert attachments[0]["text_content"] is not None

    def test_calendar_attachment(self):
        msg = MIMEMultipart()
        msg.attach(MIMEText("Meeting invite", "plain"))
        cal = MIMEText(
            "BEGIN:VCALENDAR\nBEGIN:VEVENT\nSUMMARY:Team Standup\nLOCATION:Room 42\nEND:VEVENT\nEND:VCALENDAR",
            "calendar",
        )
        msg.attach(cal)

        attachments = extract_attachments(msg)
        assert len(attachments) == 1
        assert "calendar.ics" in attachments[0]["filename"]
        assert "Team Standup" in (attachments[0]["text_content"] or "")


# --- Full email parsing ---

class TestParseEmail:
    def _make_raw(self, subject="Test", from_addr="alice@example.com",
                  to_addr="bob@example.com", body="Hello"):
        msg = MIMEText(body, "plain")
        msg["Subject"] = subject
        msg["From"] = from_addr
        msg["To"] = to_addr
        msg["Message-ID"] = "<test-123@example.com>"
        msg["Date"] = "Mon, 01 Jan 2024 12:00:00 +0000"
        return msg.as_bytes()

    def test_basic_parse(self):
        raw = self._make_raw()
        result = parse_email(raw, "INBOX", 42)

        assert result["uid"] == 42
        assert result["folder"] == "INBOX"
        assert result["subject"] == "Test"
        assert result["from"] == "alice@example.com"
        assert result["to"] == "bob@example.com"
        assert result["message_id"] == "<test-123@example.com>"
        assert result["body"] == "Hello"
        assert result["attachments"] == []
        assert "2024-01-01" in result["date"]

    def test_missing_message_id_gets_synthetic(self):
        msg = MIMEText("body", "plain")
        msg["Subject"] = "No ID"
        raw = msg.as_bytes()
        result = parse_email(raw, "INBOX", 99)
        assert result["message_id"] == "<uid-99@local>"

    def test_unicode_subject(self):
        raw = self._make_raw(subject="=?utf-8?B?SGVsbG8gV29ybGQ=?=")
        result = parse_email(raw, "INBOX", 1)
        assert result["subject"] == "Hello World"


class TestAttachmentParserBounds:
    """Test that attachment parsers truncate input before parsing."""

    def test_json_summary_truncates_large_input(self):
        # Create JSON larger than _MAX_PARSE_SIZE
        large_json = '{"key": "' + "x" * (_MAX_PARSE_SIZE + 1000) + '"}'
        # Should not raise, and should produce some output
        result = _parse_json_summary(large_json)
        assert isinstance(result, str)
        assert len(result) > 0

    def test_csv_summary_truncates_large_input(self):
        # Create CSV larger than _MAX_PARSE_SIZE
        header = "col1,col2,col3\n"
        row = "a" * 100 + "," + "b" * 100 + "," + "c" * 100 + "\n"
        large_csv = header + row * (_MAX_PARSE_SIZE // len(row) + 100)
        assert len(large_csv) > _MAX_PARSE_SIZE
        result = _parse_csv_summary(large_csv)
        assert isinstance(result, str)
        assert "col1" in result

    def test_json_summary_normal_input(self):
        result = _parse_json_summary('{"name": "test", "count": 42}')
        assert "name" in result
        assert "test" in result

    def test_csv_summary_normal_input(self):
        result = _parse_csv_summary("name,age\nAlice,30\nBob,25\n")
        assert "name" in result
        assert "Rows: 2" in result
