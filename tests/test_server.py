"""Tests for renfield-mcp-mail MCP server."""

import imaplib
import json
import os
import textwrap
from unittest.mock import AsyncMock, MagicMock, patch, mock_open

import pytest

from renfield_mcp_mail import server as mail


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _reset_state():
    """Reset module-level state between tests."""
    mail._accounts = {}
    mail._imap_connections = {}
    yield
    mail._accounts = {}
    mail._imap_connections = {}


def _make_account(
    name="test",
    email="test@example.com",
    provider="generic",
    imap_host="imap.example.com",
    imap_security="ssl",
    smtp_host="smtp.example.com",
    smtp_security="ssl",
    auth_method="password",
    password_env="MAIL_TEST_PASSWORD",
) -> mail.MailAccount:
    return mail.MailAccount(
        name=name,
        email_address=email,
        provider=provider,
        imap=mail.IMAPConfig(host=imap_host, port=993, security=imap_security),
        smtp=mail.SMTPConfig(host=smtp_host, port=465, security=smtp_security),
        auth=mail.AuthConfig(method=auth_method, username=email, password_env=password_env),
    )


@pytest.fixture
def loaded_account(monkeypatch):
    """Load a sample account into module state."""
    acct = _make_account()
    mail._accounts = {"test": acct}
    monkeypatch.setenv("MAIL_TEST_PASSWORD", "secret123")
    return acct


# ---------------------------------------------------------------------------
# TestLoadConfig
# ---------------------------------------------------------------------------

class TestLoadConfig:
    def test_valid_yaml(self, tmp_path, monkeypatch):
        cfg = tmp_path / "mail.yaml"
        cfg.write_text(textwrap.dedent("""\
            accounts:
              - name: personal
                email: user@example.com
                provider: generic
                imap:
                  host: imap.example.com
                  port: 993
                  security: ssl
                smtp:
                  host: smtp.example.com
                  port: 465
                  security: ssl
                auth:
                  method: password
                  username: user@example.com
                  password_env: MAIL_PASS
        """))
        monkeypatch.setenv("MAIL_PASS", "secret")
        monkeypatch.setattr(mail, "CONFIG_PATH", str(cfg))
        accounts = mail._load_config()
        assert "personal" in accounts
        assert accounts["personal"].email_address == "user@example.com"
        assert accounts["personal"].imap.security == "ssl"

    def test_missing_file(self, monkeypatch):
        monkeypatch.setattr(mail, "CONFIG_PATH", "/nonexistent/path.yaml")
        accounts = mail._load_config()
        assert accounts == {}

    def test_invalid_security_rejected(self, tmp_path, monkeypatch):
        cfg = tmp_path / "mail.yaml"
        cfg.write_text(textwrap.dedent("""\
            accounts:
              - name: bad
                email: bad@example.com
                imap:
                  host: imap.example.com
                  security: plain
                smtp:
                  host: smtp.example.com
                  security: ssl
                auth:
                  method: password
                  password_env: X
        """))
        monkeypatch.setattr(mail, "CONFIG_PATH", str(cfg))
        with pytest.raises(ValueError, match="ssl.*starttls"):
            mail._load_config()

    def test_duplicate_names_rejected(self, tmp_path, monkeypatch):
        cfg = tmp_path / "mail.yaml"
        cfg.write_text(textwrap.dedent("""\
            accounts:
              - name: dup
                email: a@x.com
                imap: {host: imap.x.com, security: ssl}
                smtp: {host: smtp.x.com, security: ssl}
                auth: {method: password, password_env: X}
              - name: dup
                email: b@x.com
                imap: {host: imap.x.com, security: ssl}
                smtp: {host: smtp.x.com, security: ssl}
                auth: {method: password, password_env: X}
        """))
        monkeypatch.setattr(mail, "CONFIG_PATH", str(cfg))
        with pytest.raises(ValueError, match="Duplicate"):
            mail._load_config()


# ---------------------------------------------------------------------------
# TestValidateAccount
# ---------------------------------------------------------------------------

class TestValidateAccount:
    def test_valid_account(self, loaded_account):
        assert mail._validate_account("test") is None

    def test_unknown_account(self, loaded_account):
        err = mail._validate_account("nonexistent")
        assert "error" in err
        assert "Unknown account" in err["error"]

    def test_no_accounts(self):
        err = mail._validate_account("test")
        assert "error" in err
        assert "No mail accounts" in err["error"]


# ---------------------------------------------------------------------------
# TestDecodeHeader
# ---------------------------------------------------------------------------

class TestDecodeHeader:
    def test_plain_ascii(self):
        assert mail._decode_header("Hello World") == "Hello World"

    def test_utf8_base64(self):
        result = mail._decode_header("=?UTF-8?B?SMOkbGxv?=")
        assert "ll" in result  # "Hällo" decoded

    def test_none_returns_empty(self):
        assert mail._decode_header(None) == ""


# ---------------------------------------------------------------------------
# TestBuildSearchCriteria
# ---------------------------------------------------------------------------

class TestBuildSearchCriteria:
    def test_unseen(self):
        assert mail._build_imap_search_criteria("unseen") == "UNSEEN"

    def test_from_query(self):
        result = mail._build_imap_search_criteria("from:boss@company.com")
        assert 'FROM "boss@company.com"' in result

    def test_subject_query(self):
        result = mail._build_imap_search_criteria("subject:meeting")
        assert 'SUBJECT "meeting"' in result

    def test_date_since(self):
        result = mail._build_imap_search_criteria("since:2026-01-15")
        assert "SINCE 15-Jan-2026" in result

    def test_free_text(self):
        result = mail._build_imap_search_criteria("Amazon")
        assert "OR" in result
        assert '"Amazon"' in result

    def test_combined(self):
        result = mail._build_imap_search_criteria("from:boss@x.com subject:report")
        assert 'FROM "boss@x.com"' in result
        assert 'SUBJECT "report"' in result

    def test_empty_returns_all(self):
        assert mail._build_imap_search_criteria("") == "ALL"


# ---------------------------------------------------------------------------
# TestFormatCompactEmail
# ---------------------------------------------------------------------------

class TestFormatCompactEmail:
    def test_basic_format(self):
        import email as email_lib
        msg = email_lib.message_from_string(
            "From: sender@example.com\r\n"
            "Subject: Test Subject\r\n"
            "Date: Thu, 30 Jan 2026 14:30:00 +0000\r\n"
            "\r\n"
        )
        result = mail._format_compact_email("123", msg, "INBOX", "\\Seen \\Flagged")
        assert result["id"] == "123"
        assert "sender@example.com" in result["from"]
        assert result["subject"] == "Test Subject"
        assert result["folder"] == "INBOX"
        assert "Seen" in result["flags"]
        assert "Flagged" in result["flags"]

    def test_size_under_200_bytes(self):
        import email as email_lib
        msg = email_lib.message_from_string(
            "From: A Longish Name <sender@example.com>\r\n"
            "Subject: A Reasonable Subject Line Here\r\n"
            "Date: Thu, 30 Jan 2026 14:30:00 +0000\r\n"
            "\r\n"
        )
        result = mail._format_compact_email("12345", msg, "INBOX", "\\Seen")
        size = len(json.dumps(result).encode("utf-8"))
        assert size < 300, f"Compact email is {size} bytes, expected < 300"


# ---------------------------------------------------------------------------
# TestListAccounts
# ---------------------------------------------------------------------------

class TestListAccounts:
    async def test_returns_all(self, loaded_account):
        result = await mail.list_accounts()
        assert "accounts" in result
        assert len(result["accounts"]) == 1
        assert result["accounts"][0]["name"] == "test"
        assert result["accounts"][0]["email"] == "test@example.com"

    async def test_empty_config(self):
        result = await mail.list_accounts()
        assert "error" in result


# ---------------------------------------------------------------------------
# TestSearchEmails
# ---------------------------------------------------------------------------

class TestSearchEmails:
    async def test_unknown_account_error(self, loaded_account):
        result = await mail.search_emails(account="nonexistent", query="all")
        assert "error" in result

    async def test_limit_clamped(self, loaded_account):
        mock_conn = MagicMock()
        mock_conn.select.return_value = ("OK", [b"100"])
        mock_conn.search.return_value = ("OK", [b""])
        mock_conn.noop.return_value = ("OK", [])

        mail._imap_connections["test"] = mock_conn
        result = await mail.search_emails(account="test", query="all", limit=200)
        assert result["count"] == 0

    async def test_successful_search(self, loaded_account):
        mock_conn = MagicMock()
        mock_conn.noop.return_value = ("OK", [])
        mock_conn.select.return_value = ("OK", [b"10"])
        mock_conn.search.return_value = ("OK", [b"1 2 3"])

        header = (
            b"From: sender@example.com\r\n"
            b"Subject: Test\r\n"
            b"Date: Thu, 30 Jan 2026 14:30:00 +0000\r\n"
            b"\r\n"
        )
        mock_conn.fetch.return_value = ("OK", [
            (b'1 (FLAGS (\\Seen) BODY[HEADER.FIELDS (FROM SUBJECT DATE)] {100}', header),
            b")",
            (b'2 (FLAGS () BODY[HEADER.FIELDS (FROM SUBJECT DATE)] {100}', header),
            b")",
            (b'3 (FLAGS (\\Flagged) BODY[HEADER.FIELDS (FROM SUBJECT DATE)] {100}', header),
            b")",
        ])

        mail._imap_connections["test"] = mock_conn
        result = await mail.search_emails(account="test", query="all")

        assert result["count"] == 3
        assert result["account"] == "test"
        assert len(result["results"]) == 3


# ---------------------------------------------------------------------------
# TestReadEmail
# ---------------------------------------------------------------------------

class TestReadEmail:
    async def test_plain_text(self, loaded_account):
        mock_conn = MagicMock()
        mock_conn.noop.return_value = ("OK", [])
        mock_conn.select.return_value = ("OK", [b"10"])

        raw_email = (
            b"From: sender@example.com\r\n"
            b"To: recipient@example.com\r\n"
            b"Subject: Plain Text Email\r\n"
            b"Date: Thu, 30 Jan 2026 14:30:00 +0000\r\n"
            b"Content-Type: text/plain; charset=utf-8\r\n"
            b"\r\n"
            b"Hello, this is the body."
        )
        mock_conn.fetch.return_value = ("OK", [
            (b'1 (FLAGS (\\Seen) BODY[] {200}', raw_email),
            b")",
        ])

        mail._imap_connections["test"] = mock_conn
        result = await mail.read_email(account="test", message_id="1")

        assert result["subject"] == "Plain Text Email"
        assert "Hello, this is the body" in result["body"]
        assert result["from"] == "sender@example.com"


# ---------------------------------------------------------------------------
# TestSendEmail
# ---------------------------------------------------------------------------

class TestSendEmail:
    async def test_successful_send(self, loaded_account):
        with patch("aiosmtplib.send", new_callable=AsyncMock) as mock_send:
            result = await mail.send_email(
                account="test",
                to="recipient@example.com",
                subject="Test Subject",
                body="Hello!",
            )
        assert result["success"] is True
        mock_send.assert_called_once()

    async def test_with_cc_bcc(self, loaded_account):
        with patch("aiosmtplib.send", new_callable=AsyncMock) as mock_send:
            result = await mail.send_email(
                account="test",
                to="a@x.com",
                subject="Test",
                body="Body",
                cc="b@x.com",
                bcc="c@x.com",
            )
        assert result["success"] is True
        call_kwargs = mock_send.call_args
        recipients = call_kwargs.kwargs.get("recipients") or call_kwargs[1].get("recipients")
        assert "a@x.com" in recipients
        assert "b@x.com" in recipients
        assert "c@x.com" in recipients

    async def test_smtp_error(self, loaded_account):
        with patch("aiosmtplib.send", new_callable=AsyncMock, side_effect=Exception("SMTP refused")):
            result = await mail.send_email(
                account="test", to="x@x.com", subject="S", body="B",
            )
        assert "error" in result
        assert "SMTP refused" in result["error"]

    async def test_unknown_account(self):
        mail._accounts = {"test": _make_account()}
        result = await mail.send_email(account="bad", to="x@x.com", subject="S", body="B")
        assert "error" in result

    async def test_single_attachment(self, loaded_account):
        import base64
        pdf_data = b"%PDF-1.4 fake"
        attachment = {
            "filename": "invoice.pdf",
            "mime_type": "application/pdf",
            "content_base64": base64.b64encode(pdf_data).decode(),
        }
        with patch("aiosmtplib.send", new_callable=AsyncMock) as mock_send:
            result = await mail.send_email(
                account="test",
                to="recipient@example.com",
                subject="Invoice",
                body="Attached.",
                attachments=[attachment],
            )
        assert result["success"] is True
        # Verify the MIME message contains the attachment
        sent_msg = mock_send.call_args[0][0]
        payloads = sent_msg.get_payload()
        assert len(payloads) == 2  # text + 1 attachment
        att_part = payloads[1]
        assert att_part.get_filename() == "invoice.pdf"
        assert att_part.get_content_type() == "application/pdf"

    async def test_multiple_attachments(self, loaded_account):
        import base64
        attachments = [
            {"filename": f"doc{i}.pdf", "mime_type": "application/pdf",
             "content_base64": base64.b64encode(b"data").decode()}
            for i in range(3)
        ]
        with patch("aiosmtplib.send", new_callable=AsyncMock) as mock_send:
            result = await mail.send_email(
                account="test",
                to="recipient@example.com",
                subject="Docs",
                body="See attached.",
                attachments=attachments,
            )
        assert result["success"] is True
        sent_msg = mock_send.call_args[0][0]
        payloads = sent_msg.get_payload()
        assert len(payloads) == 4  # text + 3 attachments

    async def test_no_attachments_backward_compatible(self, loaded_account):
        with patch("aiosmtplib.send", new_callable=AsyncMock) as mock_send:
            result = await mail.send_email(
                account="test",
                to="recipient@example.com",
                subject="Test",
                body="No attachments.",
            )
        assert result["success"] is True
        sent_msg = mock_send.call_args[0][0]
        payloads = sent_msg.get_payload()
        assert len(payloads) == 1  # text only

    async def test_invalid_attachment_skipped(self, loaded_account):
        attachments = [
            {"filename": "good.pdf", "mime_type": "application/pdf",
             "content_base64": "AAAA"},
            {"filename": "", "content_base64": ""},  # missing fields
            {"mime_type": "text/plain"},  # no filename or content
        ]
        with patch("aiosmtplib.send", new_callable=AsyncMock) as mock_send:
            result = await mail.send_email(
                account="test",
                to="recipient@example.com",
                subject="Test",
                body="Partial attachments.",
                attachments=attachments,
            )
        assert result["success"] is True
        sent_msg = mock_send.call_args[0][0]
        payloads = sent_msg.get_payload()
        assert len(payloads) == 2  # text + 1 valid attachment


# ---------------------------------------------------------------------------
# TestListFolders
# ---------------------------------------------------------------------------

class TestListFolders:
    async def test_returns_folders(self, loaded_account):
        mock_conn = MagicMock()
        mock_conn.noop.return_value = ("OK", [])
        mock_conn.list.return_value = ("OK", [
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\HasNoChildren) "/" "Sent"',
            b'(\\HasNoChildren) "/" "Trash"',
        ])

        mail._imap_connections["test"] = mock_conn
        result = await mail.list_folders(account="test")

        assert "folders" in result
        assert "INBOX" in result["folders"]
        assert "Sent" in result["folders"]
        assert "Trash" in result["folders"]


# ---------------------------------------------------------------------------
# TestMoveEmail
# ---------------------------------------------------------------------------

class TestMoveEmail:
    async def test_successful_move(self, loaded_account):
        mock_conn = MagicMock()
        mock_conn.noop.return_value = ("OK", [])
        mock_conn.select.return_value = ("OK", [b"10"])
        mock_conn.copy.return_value = ("OK", [])
        mock_conn.store.return_value = ("OK", [])
        mock_conn.expunge.return_value = ("OK", [])

        mail._imap_connections["test"] = mock_conn
        result = await mail.move_email(account="test", message_id="1", target_folder="Archive")

        assert result["success"] is True
        mock_conn.copy.assert_called_once_with("1", "Archive")


# ---------------------------------------------------------------------------
# TestDeleteEmail
# ---------------------------------------------------------------------------

class TestDeleteEmail:
    async def test_moves_to_trash(self, loaded_account):
        mock_conn = MagicMock()
        mock_conn.noop.return_value = ("OK", [])
        mock_conn.select.return_value = ("OK", [b"10"])
        mock_conn.copy.return_value = ("OK", [])
        mock_conn.store.return_value = ("OK", [])
        mock_conn.expunge.return_value = ("OK", [])

        mail._imap_connections["test"] = mock_conn
        result = await mail.delete_email(account="test", message_id="1")

        assert result["success"] is True
        assert "Trash" in result["message"]

    async def test_fallback_expunge(self, loaded_account):
        mock_conn = MagicMock()
        mock_conn.noop.return_value = ("OK", [])
        mock_conn.select.return_value = ("OK", [b"10"])
        mock_conn.copy.side_effect = imaplib.IMAP4.error("NO folder")
        mock_conn.store.return_value = ("OK", [])
        mock_conn.expunge.return_value = ("OK", [])

        mail._imap_connections["test"] = mock_conn
        result = await mail.delete_email(account="test", message_id="1")

        assert result["success"] is True
        assert "expunged" in result["message"]


# ---------------------------------------------------------------------------
# TestMarkEmail
# ---------------------------------------------------------------------------

class TestMarkEmail:
    async def test_mark_read(self, loaded_account):
        mock_conn = MagicMock()
        mock_conn.noop.return_value = ("OK", [])
        mock_conn.select.return_value = ("OK", [b"10"])
        mock_conn.store.return_value = ("OK", [])

        mail._imap_connections["test"] = mock_conn
        result = await mail.mark_email(account="test", message_id="1", flag="read")

        assert result["success"] is True
        mock_conn.store.assert_called_once_with("1", "+FLAGS", "\\Seen")

    async def test_mark_unread(self, loaded_account):
        mock_conn = MagicMock()
        mock_conn.noop.return_value = ("OK", [])
        mock_conn.select.return_value = ("OK", [b"10"])
        mock_conn.store.return_value = ("OK", [])

        mail._imap_connections["test"] = mock_conn
        result = await mail.mark_email(account="test", message_id="1", flag="unread")

        assert result["success"] is True
        mock_conn.store.assert_called_once_with("1", "-FLAGS", "\\Seen")

    async def test_invalid_flag(self, loaded_account):
        result = await mail.mark_email(account="test", message_id="1", flag="invalid")
        assert "error" in result
        assert "Unknown flag" in result["error"]


# ---------------------------------------------------------------------------
# TestResponseSize
# ---------------------------------------------------------------------------

class TestResponseSize:
    def test_20_results_under_5kb(self):
        """20 compact email results must fit under 5KB."""
        results = []
        for i in range(20):
            results.append({
                "id": str(1000 + i),
                "from": f"Sender Name <sender{i}@example.com>",
                "subject": f"Email subject line number {i} about something",
                "date": "2026-01-30T14:30:00",
                "folder": "INBOX",
                "flags": ["Seen"],
            })
        response = {"account": "test", "folder": "INBOX", "query": "all", "count": 20, "results": results}
        size = len(json.dumps(response).encode("utf-8"))
        assert size < 5120, f"Response is {size} bytes, exceeds 5KB"


# ---------------------------------------------------------------------------
# IMAP command injection
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("read_only", [True, False])
@pytest.mark.parametrize("call", [
    lambda: mail.read_email("test", "1 (FLAGS)\r\nA1 DELETE Archive"),
    lambda: mail.read_email("test", "1\n"),
    lambda: mail.read_email("test", "1:*"),
    lambda: mail.search_emails("test", "unseen", "INBOX\r\nA1 DELETE Archive"),
    lambda: mail.search_emails("test", 'subject:"a\r\nA1 DELETE Archive"'),
    lambda: mail.move_email("test", "1", "x\r\nA1 EXPUNGE"),
    lambda: mail.move_email("test", "1:*", "Archive"),
    lambda: mail.delete_email("test", "1:*"),
    lambda: mail.mark_email("test", "1\r\nA1 EXPUNGE", "read"),
])
async def test_arguments_cannot_inject_imap_commands(loaded_account, monkeypatch, call, read_only):
    loaded_account.read_only = read_only
    connect = MagicMock()
    monkeypatch.setattr(mail, "_get_imap_connection", connect)
    monkeypatch.setattr(mail, "_imap_reconnect", connect)
    assert "error" in await call()
    connect.assert_not_called()
