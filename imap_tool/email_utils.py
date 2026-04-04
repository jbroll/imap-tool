"""Email parsing utilities — body extraction, attachment parsing, header decoding."""

import csv
import email
import email.message
import io
import json
import re
from email.header import decode_header
from email.utils import parsedate_to_datetime


def _safe_decode(data: bytes, charset: str | None) -> str:
    """Decode bytes with a charset, falling back to utf-8 on unknown encodings."""
    try:
        return data.decode(charset or "utf-8", errors="replace")
    except (LookupError, TypeError):
        return data.decode("utf-8", errors="replace")


def decode_mime_header(header: str | None) -> str:
    """Decode a MIME-encoded email header (RFC 2047)."""
    if header is None:
        return ""
    decoded_parts = decode_header(header)
    result = []
    for part, charset in decoded_parts:
        if isinstance(part, bytes):
            result.append(_safe_decode(part, charset))
        else:
            result.append(part)
    return "".join(result)


def extract_body(msg: email.message.Message) -> str:
    """Extract plain text body from email message."""
    if msg.is_multipart():
        for part in msg.walk():
            content_type = part.get_content_type()
            if content_type == "text/plain":
                disposition = part.get("Content-Disposition", "")
                if "attachment" in disposition:
                    continue
                payload = part.get_payload(decode=True)
                if isinstance(payload, bytes):
                    return _safe_decode(payload, part.get_content_charset())
        for part in msg.walk():
            content_type = part.get_content_type()
            if content_type == "text/html":
                disposition = part.get("Content-Disposition", "")
                if "attachment" in disposition:
                    continue
                payload = part.get_payload(decode=True)
                if isinstance(payload, bytes):
                    return _safe_decode(payload, part.get_content_charset())
    else:
        payload = msg.get_payload(decode=True)
        if isinstance(payload, bytes):
            return _safe_decode(payload, msg.get_content_charset())
    return ""


def extract_date(msg: email.message.Message) -> str | None:
    """Extract and normalize the Date header to ISO 8601."""
    date_str = msg.get("Date")
    if not date_str:
        return None
    try:
        dt = parsedate_to_datetime(date_str)
        return dt.isoformat()
    except Exception:
        return date_str


def extract_attachments(msg: email.message.Message) -> list[dict[str, str | None]]:
    """Extract attachment metadata and text content from email."""
    attachments: list[dict[str, str | None]] = []

    if not msg.is_multipart():
        return attachments

    for part in msg.walk():
        content_type = part.get_content_type()
        disposition = part.get("Content-Disposition", "")
        filename = part.get_filename()

        # Skip main body parts
        if (
            not filename
            and "attachment" not in disposition
            and content_type in ("text/plain", "text/html")
        ):
            continue

        if not filename:
            name_param = part.get_param("name")
            if isinstance(name_param, str):
                filename = name_param
            elif isinstance(name_param, tuple):
                filename = name_param[2]

        if not filename and content_type == "text/calendar":
            filename = "calendar.ics"

        if not filename:
            continue

        attachment_info: dict[str, str | None] = {
            "filename": filename,
            "content_type": content_type,
            "text_content": None,
        }

        parseable_types = (
            "text/calendar", "application/ics",
            "text/plain", "text/x-vcard", "text/vcard",
            "text/csv", "application/json",
            "text/xml", "application/xml",
        )
        if content_type in parseable_types:
            try:
                payload = part.get_payload(decode=True)
                if isinstance(payload, bytes):
                    text = _safe_decode(payload, part.get_content_charset())
                    if content_type in ("text/calendar", "application/ics"):
                        text = _parse_ics_summary(text)
                    elif content_type == "text/csv":
                        text = _parse_csv_summary(text)
                    elif content_type == "application/json":
                        text = _parse_json_summary(text)
                    elif content_type in ("text/xml", "application/xml"):
                        text = _parse_xml_summary(text)
                    attachment_info["text_content"] = text[:500]
            except Exception:
                pass

        attachments.append(attachment_info)

    return attachments


def parse_email(raw: bytes, folder: str, uid: int) -> dict:
    """Parse raw email bytes into a structured dict."""
    msg = email.message_from_bytes(raw)
    message_id = msg.get("Message-ID", f"<uid-{uid}@local>")
    subject = decode_mime_header(msg.get("Subject"))
    from_addr = decode_mime_header(msg.get("From"))
    to_addr = decode_mime_header(msg.get("To"))
    date = extract_date(msg)
    body = extract_body(msg)
    attachments = extract_attachments(msg)

    return {
        "message_id": message_id,
        "uid": uid,
        "folder": folder,
        "subject": subject,
        "from": from_addr,
        "to": to_addr,
        "date": date,
        "body": body,
        "attachments": attachments if attachments else [],
    }


# --- Attachment content parsers ---

def _parse_ics_summary(ics_text: str) -> str:
    lines = []
    for line in ics_text.split("\n"):
        line = line.strip()
        for prefix in ("SUMMARY:", "LOCATION:", "DTSTART", "ORGANIZER", "CATEGORIES:"):
            if line.upper().startswith(prefix):
                value = line.split(":", 1)[-1].strip()
                if value:
                    lines.append(f"{prefix.rstrip(':')}: {value}")
                break
    return "\n".join(lines) if lines else "Calendar event"


_MAX_PARSE_SIZE = 65536  # 64KB — limit input before parsing attachments


def _parse_csv_summary(csv_text: str, max_rows: int = 3) -> str:
    try:
        reader = csv.reader(io.StringIO(csv_text[:_MAX_PARSE_SIZE]))
        rows = list(reader)
        if not rows:
            return "Empty CSV"
        headers = rows[0]
        parts = [f"Columns: {', '.join(headers[:10])}"]
        data_rows = rows[1 : max_rows + 1]
        if data_rows:
            parts.append(f"Rows: {len(rows) - 1}")
            for i, row in enumerate(data_rows, 1):
                cells = [str(c)[:30] for c in row[:5]]
                parts.append(f"  Row {i}: {', '.join(cells)}")
        return "\n".join(parts)
    except Exception:
        lines = csv_text.strip().split("\n")[:4]
        return "\n".join(line[:100] for line in lines)


def _parse_json_summary(json_text: str, max_keys: int = 10) -> str:
    try:
        data = json.loads(json_text[:_MAX_PARSE_SIZE])

        def summarize(obj: object, depth: int = 0) -> str:
            if depth > 2:
                return "..."
            if isinstance(obj, dict):
                keys = list(obj.keys())[:max_keys]
                parts = []
                for k in keys:
                    v = obj[k]
                    if isinstance(v, (dict, list)):
                        parts.append(f"{k}: {summarize(v, depth + 1)}")
                    else:
                        parts.append(f"{k}: {str(v)[:50]}")
                if len(obj) > max_keys:
                    parts.append(f"... +{len(obj) - max_keys} more")
                return "{" + ", ".join(parts) + "}"
            elif isinstance(obj, list):
                if not obj:
                    return "[]"
                return f"[{len(obj)} items: {summarize(obj[0], depth + 1)}]"
            else:
                return str(obj)[:50]

        return summarize(data)
    except Exception:
        lines = json_text.strip().split("\n")[:5]
        return "\n".join(line[:100] for line in lines)


def _parse_xml_summary(xml_text: str) -> str:
    try:
        root_match = re.search(r"<(\w+)[>\s]", xml_text)
        root = root_match.group(1) if root_match else "unknown"
        sample = xml_text[:2000]
        elements = re.findall(r"<(\w+)[>\s/]", sample)
        unique_elements: list[str] = []
        seen: set[str] = set()
        for el in elements:
            if el not in seen and el.lower() not in ("xml", "?xml"):
                unique_elements.append(el)
                seen.add(el)
                if len(unique_elements) >= 10:
                    break
        parts = [f"Root: <{root}>", f"Elements: {', '.join(unique_elements)}"]
        return "\n".join(parts)
    except Exception:
        lines = xml_text.strip().split("\n")[:5]
        return "\n".join(line[:100] for line in lines)
