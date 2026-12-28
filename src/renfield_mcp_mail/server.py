#!/usr/bin/env python3
"""
renfield-mcp-mail — MCP server for email (IMAP read + SMTP send, Exchange read-only).

Multi-account support via YAML config. Compact search results (~200 bytes/email).
TLS/SSL mandatory — no plaintext connections.

Environment variables:
    MAIL_ACCOUNTS_CONFIG — Path to mail_accounts.yaml (default: /config/mail_accounts.yaml)
"""

import asyncio
import email as email_lib
import email.header
import email.utils
import imaplib
import logging
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime
import base64
from email import encoders
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any, Dict, List, Optional, Tuple

import yaml
from mcp.server.fastmcp import FastMCP

from .ews import EwsMailbox

# MCP stdio servers must NEVER write to stdout — log to stderr only.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("renfield-mcp-mail")


# ---------------------------------------------------------------------------
# Configuration dataclasses
# ---------------------------------------------------------------------------

@dataclass
class IMAPConfig:
    host: str
    port: int = 993
    security: str = "ssl"  # "ssl" or "starttls"


@dataclass
class SMTPConfig:
    host: str
    port: int = 465
    security: str = "ssl"  # "ssl" or "starttls"


@dataclass
class AuthConfig:
    method: str = "password"  # "password" or "oauth2"
    username: Optional[str] = None
    password_env: Optional[str] = None
    # OAuth2 fields
    client_id_env: Optional[str] = None
    client_secret_env: Optional[str] = None
    token_file: Optional[str] = None


@dataclass
class MailAccount:
    name: str
    email_address: str
    provider: str  # "generic", "gmail", "outlook", "ews"
    imap: Optional[IMAPConfig]
    smtp: Optional[SMTPConfig]
    auth: AuthConfig
    ews_url: Optional[str] = None
    read_only: bool = False


# ---------------------------------------------------------------------------
# Module-level state
# ---------------------------------------------------------------------------

_accounts: Dict[str, MailAccount] = {}
_imap_connections: Dict[str, imaplib.IMAP4] = {}
_ews_mailboxes: Dict[str, EwsMailbox] = {}

CONFIG_PATH = os.environ.get("MAIL_ACCOUNTS_CONFIG", "/config/mail_accounts.yaml")


# ---------------------------------------------------------------------------
# YAML config loading
# ---------------------------------------------------------------------------

def _load_config() -> Dict[str, MailAccount]:
    """Load and validate mail_accounts.yaml. Returns dict of name -> MailAccount."""
    path = CONFIG_PATH
    if not os.path.isfile(path):
        logger.warning("Config file not found: %s", path)
        return {}

    with open(path, "r") as f:
        raw = yaml.safe_load(f)

    if not raw or "accounts" not in raw:
        logger.warning("No 'accounts' key in config file")
        return {}

    accounts: Dict[str, MailAccount] = {}
    seen_names: set = set()

    for entry in raw["accounts"]:
        name = entry.get("name", "").strip()
        if not name:
            raise ValueError("Account missing 'name' field")
        if name in seen_names:
            raise ValueError(f"Duplicate account name: '{name}'")
        seen_names.add(name)

        provider = entry.get("provider", "generic")
        read_only = entry.get("read_only", provider == "ews")
        if not isinstance(read_only, bool):
            raise ValueError(f"Account '{name}': read_only must be true or false")
        imap_cfg = smtp_cfg = ews_url = None

        if provider == "ews":
            if not read_only:
                raise ValueError(f"Account '{name}': provider 'ews' is read-only")
            ews_url = entry.get("ews", {}).get("url", "")
            if not ews_url.startswith("https://"):
                raise ValueError(f"Account '{name}': ews.url must start with https://")
            if entry.get("auth", {}).get("method", "password") != "password":
                raise ValueError(f"Account '{name}': provider 'ews' supports password auth only")
        else:
            # IMAP config
            imap_raw = entry.get("imap", {})
            imap_sec = imap_raw.get("security", "ssl")
            if imap_sec not in ("ssl", "starttls"):
                raise ValueError(f"Account '{name}': imap.security must be 'ssl' or 'starttls', got '{imap_sec}'")
            imap_cfg = IMAPConfig(
                host=imap_raw["host"],
                port=imap_raw.get("port", 993),
                security=imap_sec,
            )

            # SMTP config
            smtp_raw = entry.get("smtp", {})
            smtp_sec = smtp_raw.get("security", "ssl")
            if smtp_sec not in ("ssl", "starttls"):
                raise ValueError(f"Account '{name}': smtp.security must be 'ssl' or 'starttls', got '{smtp_sec}'")
            smtp_cfg = SMTPConfig(
                host=smtp_raw["host"],
                port=smtp_raw.get("port", 465),
                security=smtp_sec,
            )

        # Auth config
        auth_raw = entry.get("auth", {})
        method = auth_raw.get("method", "password")
        auth_cfg = AuthConfig(
            method=method,
            username=auth_raw.get("username", entry.get("email", "")),
            password_env=auth_raw.get("password_env"),
            client_id_env=auth_raw.get("client_id_env"),
            client_secret_env=auth_raw.get("client_secret_env"),
            token_file=auth_raw.get("token_file"),
        )

        # Validate password env var exists
        if method == "password" and auth_cfg.password_env:
            if not os.environ.get(auth_cfg.password_env):
                logger.warning("Account '%s': env var '%s' not set", name, auth_cfg.password_env)

        accounts[name] = MailAccount(
            name=name,
            email_address=entry.get("email", ""),
            provider=provider,
            imap=imap_cfg,
            smtp=smtp_cfg,
            auth=auth_cfg,
            ews_url=ews_url,
            read_only=read_only,
        )

    return accounts


def _resolve_password(account: MailAccount) -> str:
    """Resolve password from env var or OAuth2 token."""
    if account.auth.method == "oauth2":
        return _get_oauth2_token(account)
    env_var = account.auth.password_env
    if not env_var:
        raise ValueError(f"Account '{account.name}': no password_env configured")
    password = os.environ.get(env_var, "")
    if not password:
        raise ValueError(f"Account '{account.name}': env var '{env_var}' is empty")
    return password


def _get_oauth2_token(account: MailAccount) -> str:
    """Get or refresh an OAuth2 access token for Gmail or Outlook."""
    if account.provider == "gmail":
        try:
            from google.oauth2.credentials import Credentials
            from google.auth.transport.requests import Request
        except ImportError:
            raise ImportError("Install google-auth: pip install renfield-mcp-mail[oauth]")

        token_file = account.auth.token_file
        if not token_file or not os.path.isfile(token_file):
            raise ValueError(f"Account '{account.name}': token_file not found: {token_file}")

        import json
        with open(token_file, "r") as f:
            token_data = json.load(f)

        creds = Credentials.from_authorized_user_info(token_data)
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            # Persist refreshed token
            with open(token_file, "w") as f:
                json.dump(json.loads(creds.to_json()), f)

        return creds.token

    elif account.provider == "outlook":
        try:
            import msal
        except ImportError:
            raise ImportError("Install msal: pip install renfield-mcp-mail[oauth]")

        client_id = os.environ.get(account.auth.client_id_env or "", "")
        client_secret = os.environ.get(account.auth.client_secret_env or "", "")
        if not client_id or not client_secret:
            raise ValueError(f"Account '{account.name}': OAuth2 client_id/secret env vars not set")

        app = msal.ConfidentialClientApplication(
            client_id,
            authority="https://login.microsoftonline.com/common",
            client_credential=client_secret,
        )
        scopes = ["https://outlook.office365.com/.default"]
        result = app.acquire_token_for_client(scopes=scopes)
        if "access_token" in result:
            return result["access_token"]
        raise ValueError(f"Account '{account.name}': OAuth2 failed: {result.get('error_description', 'unknown')}")

    raise ValueError(f"Account '{account.name}': OAuth2 not supported for provider '{account.provider}'")


# ---------------------------------------------------------------------------
# IMAP connection management
# ---------------------------------------------------------------------------

def _get_imap_connection(account_name: str) -> imaplib.IMAP4:
    """Get or create an IMAP connection. Lazy connect, auto-reconnect on error."""
    if account_name in _imap_connections:
        conn = _imap_connections[account_name]
        try:
            conn.noop()
            return conn
        except Exception:
            logger.info("IMAP connection stale for '%s', reconnecting", account_name)
            try:
                conn.logout()
            except Exception:
                pass
            del _imap_connections[account_name]

    return _imap_reconnect(account_name)


def _imap_reconnect(account_name: str) -> imaplib.IMAP4:
    """Force-create a new IMAP connection for the account."""
    account = _accounts.get(account_name)
    if not account:
        raise ValueError(f"Unknown account: '{account_name}'")

    cfg = account.imap
    if cfg.security == "ssl":
        conn = imaplib.IMAP4_SSL(cfg.host, cfg.port)
    else:  # starttls
        conn = imaplib.IMAP4(cfg.host, cfg.port)
        conn.starttls()

    password = _resolve_password(account)
    username = account.auth.username or account.email_address

    if account.auth.method == "oauth2":
        # XOAUTH2 SASL mechanism
        auth_string = f"user={username}\x01auth=Bearer {password}\x01\x01"
        conn.authenticate("XOAUTH2", lambda _: auth_string.encode())
    else:
        conn.login(username, password)

    _imap_connections[account_name] = conn
    logger.info("IMAP connected: %s@%s:%d (%s)", username, cfg.host, cfg.port, cfg.security)
    return conn


# ---------------------------------------------------------------------------
# Email parsing helpers
# ---------------------------------------------------------------------------

def _decode_header(raw: Optional[str]) -> str:
    """Decode RFC 2047 encoded email header to unicode string."""
    if not raw:
        return ""
    parts = email_lib.header.decode_header(raw)
    decoded = []
    for data, charset in parts:
        if isinstance(data, bytes):
            decoded.append(data.decode(charset or "utf-8", errors="replace"))
        else:
            decoded.append(data)
    return " ".join(decoded)


def _parse_address(raw: Optional[str]) -> str:
    """Parse 'Display Name <user@example.com>' into compact form."""
    if not raw:
        return ""
    name, addr = email_lib.utils.parseaddr(raw)
    name = _decode_header(name)
    if name:
        return f"{name} <{addr}>"
    return addr


def _parse_address_list(raw: Optional[str]) -> List[str]:
    """Parse comma-separated address list."""
    if not raw:
        return []
    return [_parse_address(addr.strip()) for addr in raw.split(",") if addr.strip()]


def _format_compact_email(msg_num: str, msg: email_lib.message.Message, folder: str, flags_str: str) -> dict:
    """Format a single email into compact response format (~200 bytes)."""
    # Parse flags
    flags = []
    if flags_str:
        flags = re.findall(r"\\(\w+)", flags_str)

    date_str = msg.get("Date", "")
    parsed_date = email_lib.utils.parsedate_to_datetime(date_str) if date_str else None

    return {
        "id": msg_num,
        "from": _parse_address(msg.get("From")),
        "subject": _decode_header(msg.get("Subject")),
        "date": parsed_date.isoformat() if parsed_date else "",
        "folder": folder,
        "flags": flags,
    }


# ---------------------------------------------------------------------------
# IMAP search helpers
# ---------------------------------------------------------------------------

def _build_imap_search_criteria(query: str) -> str:
    """Convert human-friendly query to IMAP SEARCH criteria."""
    criteria_parts: List[str] = []

    # Extract structured parts: from:, subject:, since:, before:
    remaining = query

    for match in re.finditer(r"from:(\S+)", query):
        criteria_parts.append(f'FROM "{match.group(1)}"')
        remaining = remaining.replace(match.group(0), "")

    for match in re.finditer(r"subject:(\S+)", query):
        criteria_parts.append(f'SUBJECT "{match.group(1)}"')
        remaining = remaining.replace(match.group(0), "")

    for match in re.finditer(r"since:(\d{4}-\d{2}-\d{2})", query):
        dt = datetime.strptime(match.group(1), "%Y-%m-%d")
        criteria_parts.append(f'SINCE {dt.strftime("%d-%b-%Y")}')
        remaining = remaining.replace(match.group(0), "")

    for match in re.finditer(r"before:(\d{4}-\d{2}-\d{2})", query):
        dt = datetime.strptime(match.group(1), "%Y-%m-%d")
        criteria_parts.append(f'BEFORE {dt.strftime("%d-%b-%Y")}')
        remaining = remaining.replace(match.group(0), "")

    remaining = remaining.strip()

    # Keywords
    if remaining.lower() in ("unseen", "unread"):
        criteria_parts.append("UNSEEN")
        remaining = ""
    elif remaining.lower() in ("flagged", "starred"):
        criteria_parts.append("FLAGGED")
        remaining = ""
    elif remaining.lower() == "all":
        criteria_parts.append("ALL")
        remaining = ""

    # Free text — search in subject and from
    if remaining:
        # IMAP OR syntax: OR <criteria1> <criteria2>
        criteria_parts.append(f'OR FROM "{remaining}" SUBJECT "{remaining}"')

    if not criteria_parts:
        return "ALL"

    # Multiple criteria are ANDed by default in IMAP
    return " ".join(criteria_parts)


def _fetch_email_headers(conn: imaplib.IMAP4, msg_nums: List[str], folder: str) -> List[dict]:
    """Fetch headers + flags for message numbers. Uses BODY.PEEK to avoid marking as read."""
    if not msg_nums:
        return []

    msg_set = ",".join(msg_nums)
    typ, data = conn.fetch(msg_set, "(FLAGS BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
    if typ != "OK":
        return []

    results = []
    i = 0
    while i < len(data):
        item = data[i]
        if isinstance(item, tuple) and len(item) == 2:
            # item[0] = b'123 (FLAGS (\\Seen) BODY[HEADER.FIELDS ...] {456}'
            # item[1] = header bytes
            meta = item[0].decode("utf-8", errors="replace")
            header_bytes = item[1]

            # Extract message number
            msg_num_match = re.match(r"(\d+)", meta)
            msg_num = msg_num_match.group(1) if msg_num_match else "?"

            # Extract flags
            flags_match = re.search(r"FLAGS \(([^)]*)\)", meta)
            flags_str = flags_match.group(1) if flags_match else ""

            msg = email_lib.message_from_bytes(header_bytes)
            results.append(_format_compact_email(msg_num, msg, folder, flags_str))
        i += 1

    return results


def _fetch_full_email(conn: imaplib.IMAP4, msg_num: str) -> dict:
    """Fetch complete email by message number."""
    typ, data = conn.fetch(msg_num, "(FLAGS BODY[])")
    if typ != "OK" or not data or not data[0]:
        return {"error": f"Failed to fetch message {msg_num}"}

    raw_email = data[0][1] if isinstance(data[0], tuple) else data[0]
    meta = data[0][0].decode("utf-8", errors="replace") if isinstance(data[0], tuple) else ""

    flags_match = re.search(r"FLAGS \(([^)]*)\)", meta)
    flags_str = flags_match.group(1) if flags_match else ""
    flags = re.findall(r"\\(\w+)", flags_str)

    msg = email_lib.message_from_bytes(raw_email)

    # Extract body
    body = ""
    attachments = []
    if msg.is_multipart():
        for part in msg.walk():
            ct = part.get_content_type()
            disp = str(part.get("Content-Disposition", ""))
            if "attachment" in disp:
                filename = part.get_filename() or "unnamed"
                size = len(part.get_payload(decode=True) or b"")
                attachments.append({"filename": _decode_header(filename), "size": size})
            elif ct == "text/plain" and not body:
                payload = part.get_payload(decode=True)
                if payload:
                    charset = part.get_content_charset() or "utf-8"
                    body = payload.decode(charset, errors="replace")
            elif ct == "text/html" and not body:
                payload = part.get_payload(decode=True)
                if payload:
                    charset = part.get_content_charset() or "utf-8"
                    html = payload.decode(charset, errors="replace")
                    # Strip HTML tags for plain text
                    body = re.sub(r"<[^>]+>", "", html).strip()
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            body = payload.decode(charset, errors="replace")

    # Truncate body to keep response compact
    max_body = 5000
    if len(body) > max_body:
        body = body[:max_body] + f"\n\n[... truncated, {len(body)} chars total]"

    parsed_date = None
    date_str = msg.get("Date", "")
    if date_str:
        try:
            parsed_date = email_lib.utils.parsedate_to_datetime(date_str)
        except Exception:
            pass

    return {
        "id": msg_num,
        "from": _parse_address(msg.get("From")),
        "to": _parse_address_list(msg.get("To")),
        "cc": _parse_address_list(msg.get("Cc")),
        "subject": _decode_header(msg.get("Subject")),
        "date": parsed_date.isoformat() if parsed_date else "",
        "flags": flags,
        "body": body,
        "attachments": attachments,
    }


# ---------------------------------------------------------------------------
# MCP Server + Tools
# ---------------------------------------------------------------------------

mcp = FastMCP("renfield-mail")


def _validate_account(account: str) -> Optional[dict]:
    """Return error dict if account is invalid, None if valid."""
    if not _accounts:
        return {"error": "No mail accounts configured. Set MAIL_ACCOUNTS_CONFIG env var."}
    if account not in _accounts:
        return {"error": f"Unknown account '{account}'. Available: {list(_accounts.keys())}"}
    return None


def _validate_imap_args(account: str, *texts: str, message_id: Optional[str] = None) -> Optional[dict]:
    """Refuse arguments that could end the IMAP command and start another one.

    imaplib sends arguments verbatim, so a line break in one of them would let a
    caller issue any command, also on a read-only account.
    """
    if _accounts[account].provider == "ews":
        return None
    if message_id is not None and not re.fullmatch(r"[0-9]+", message_id):
        return {"error": "Invalid message id: use an id from search_emails"}
    if any(re.search(r"[\x00-\x1f\x7f]", text) for text in texts):
        return {"error": "Control characters are not allowed in folder or query"}
    return None


def _validate_writable(account: str) -> Optional[dict]:
    """Like _validate_account, but also refuses accounts configured read-only."""
    err = _validate_account(account)
    if err is None and _accounts[account].read_only:
        err = {"error": f"Account '{account}' is read-only"}
    return err


def _get_ews_mailbox(account_name: str) -> EwsMailbox:
    if account_name not in _ews_mailboxes:
        acct = _accounts[account_name]
        _ews_mailboxes[account_name] = EwsMailbox(
            acct.email_address, acct.auth.username or acct.email_address, _resolve_password(acct), acct.ews_url,
        )
    return _ews_mailboxes[account_name]


@mcp.tool()
async def list_accounts() -> dict:
    """List all configured email accounts.

    Returns name, email address, and provider type for each account.
    """
    if not _accounts:
        return {"error": "No mail accounts configured"}
    return {
        "accounts": [
            {"name": a.name, "email": a.email_address, "provider": a.provider, "read_only": a.read_only}
            for a in _accounts.values()
        ]
    }


@mcp.tool()
async def search_emails(
    account: str,
    query: str = "unseen",
    folder: str = "INBOX",
    limit: int = 20,
) -> dict:
    """Search emails in a mailbox. Returns compact results.

    Query supports: from:addr, subject:text, unseen, flagged, since:YYYY-MM-DD,
    before:YYYY-MM-DD, or free text (searches from+subject).

    Args:
        account: Account name from config (e.g. "personal", "work")
        query: Search query (default: "unseen" for unread emails)
        folder: Folder name (default: "INBOX"). Exchange accounts also accept "*" for all folders.
        limit: Max results (default: 20, max: 50)
    """
    err = _validate_account(account) or _validate_imap_args(account, query, folder)
    if err:
        return err
    limit = max(1, min(limit, 50))
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _search_emails_sync, account, query, folder, limit)


def _search_emails_sync(account: str, query: str, folder: str, limit: int) -> dict:
    """Synchronous search (IMAP or Exchange)."""
    if _accounts[account].provider == "ews":
        try:
            results = _get_ews_mailbox(account).search(query, folder, limit)
            return {"account": account, "folder": folder, "query": query, "count": len(results), "results": results}
        except Exception as e:
            return {"error": f"Search failed: {e}"}
    try:
        conn = _get_imap_connection(account)
        conn.select(folder, readonly=True)
        criteria = _build_imap_search_criteria(query)
        typ, data = conn.search(None, criteria)
        if typ != "OK":
            return {"error": f"IMAP search failed: {typ}"}

        msg_nums = data[0].split() if data[0] else []
        # Most recent first, apply limit
        msg_nums = msg_nums[-limit:][::-1]

        if not msg_nums:
            return {"account": account, "folder": folder, "query": query, "count": 0, "results": []}

        results = _fetch_email_headers(conn, [n.decode() for n in msg_nums], folder)
        return {
            "account": account,
            "folder": folder,
            "query": query,
            "count": len(results),
            "results": results,
        }
    except (imaplib.IMAP4.error, OSError) as e:
        try:
            conn = _imap_reconnect(account)
            conn.select(folder, readonly=True)
            criteria = _build_imap_search_criteria(query)
            typ, data = conn.search(None, criteria)
            if typ != "OK":
                return {"error": f"IMAP search failed after reconnect: {typ}"}
            msg_nums = data[0].split() if data[0] else []
            msg_nums = msg_nums[-limit:][::-1]
            if not msg_nums:
                return {"account": account, "folder": folder, "query": query, "count": 0, "results": []}
            results = _fetch_email_headers(conn, [n.decode() for n in msg_nums], folder)
            return {"account": account, "folder": folder, "query": query, "count": len(results), "results": results}
        except Exception as retry_err:
            return {"error": f"IMAP error: {retry_err}"}
    except Exception as e:
        return {"error": f"Search failed: {e}"}


@mcp.tool()
async def read_email(account: str, message_id: str) -> dict:
    """Read the full content of a specific email.

    Args:
        account: Account name from config
        message_id: Email message ID (from search results)
    """
    err = _validate_account(account) or _validate_imap_args(account, message_id=message_id)
    if err:
        return err
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _read_email_sync, account, message_id)


def _read_email_sync(account: str, message_id: str) -> dict:
    """Synchronous full email fetch."""
    try:
        if _accounts[account].provider == "ews":
            return _get_ews_mailbox(account).read(message_id)
        conn = _get_imap_connection(account)
        conn.select("INBOX", readonly=True)
        return _fetch_full_email(conn, message_id)
    except Exception as e:
        return {"error": f"Failed to read email: {e}"}


@mcp.tool()
async def send_email(
    account: str,
    to: str,
    subject: str,
    body: str,
    cc: str = "",
    bcc: str = "",
    attachments: list[dict] | None = None,
) -> dict:
    """Send an email via SMTP, optionally with file attachments.

    Args:
        account: Account name from config
        to: Recipient email address(es), comma-separated
        subject: Email subject
        body: Email body (plain text)
        cc: CC recipients, comma-separated (optional)
        bcc: BCC recipients, comma-separated (optional)
        attachments: List of attachment dicts, each with keys:
            filename (str), mime_type (str), content_base64 (str).
            Use output from paperless download_document or similar tools.
    """
    err = _validate_writable(account)
    if err:
        return err

    acct = _accounts[account]
    try:
        password = _resolve_password(acct)
    except Exception as e:
        return {"error": str(e)}

    msg = MIMEMultipart()
    msg["From"] = acct.email_address
    msg["To"] = to
    msg["Subject"] = subject
    if cc:
        msg["Cc"] = cc
    msg.attach(MIMEText(body, "plain", "utf-8"))

    # Attach files (base64-encoded content from other MCP tools)
    for att in attachments or []:
        fname = att.get("filename")
        content_b64 = att.get("content_base64")
        if not fname or not content_b64:
            logger.warning("Skipping attachment with missing filename or content_base64")
            continue
        mime = att.get("mime_type", "application/octet-stream")
        maintype, _, subtype = mime.partition("/")
        part = MIMEBase(maintype, subtype or "octet-stream")
        part.set_payload(base64.b64decode(content_b64))
        encoders.encode_base64(part)
        part.add_header("Content-Disposition", "attachment", filename=fname)
        msg.attach(part)

    recipients = [addr.strip() for addr in to.split(",") if addr.strip()]
    if cc:
        recipients += [addr.strip() for addr in cc.split(",") if addr.strip()]
    if bcc:
        recipients += [addr.strip() for addr in bcc.split(",") if addr.strip()]

    import aiosmtplib

    smtp_kwargs: Dict[str, Any] = {
        "hostname": acct.smtp.host,
        "port": acct.smtp.port,
        "username": acct.auth.username or acct.email_address,
        "password": password,
    }

    if acct.smtp.security == "ssl":
        smtp_kwargs["use_tls"] = True
    elif acct.smtp.security == "starttls":
        smtp_kwargs["start_tls"] = True

    try:
        await aiosmtplib.send(msg, recipients=recipients, **smtp_kwargs)
        return {"success": True, "message": f"Email sent to {to}"}
    except Exception as e:
        return {"error": f"Failed to send email: {e}"}


@mcp.tool()
async def list_folders(account: str) -> dict:
    """List all IMAP folders/mailboxes for an account.

    Args:
        account: Account name from config
    """
    err = _validate_account(account)
    if err:
        return err
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _list_folders_sync, account)


def _list_folders_sync(account: str) -> dict:
    """Synchronous folder list (IMAP or Exchange)."""
    try:
        if _accounts[account].provider == "ews":
            return {"account": account, "folders": _get_ews_mailbox(account).list_folders()}
        conn = _get_imap_connection(account)
        typ, data = conn.list()
        if typ != "OK":
            return {"error": f"IMAP LIST failed: {typ}"}
        folders = []
        for item in data:
            if isinstance(item, bytes):
                decoded = item.decode("utf-8", errors="replace")
                # Parse: (\\HasNoChildren) "/" "INBOX"
                match = re.search(r'"([^"]*)"$|(\S+)$', decoded)
                if match:
                    folder_name = match.group(1) or match.group(2)
                    folders.append(folder_name)
        return {"account": account, "folders": folders}
    except Exception as e:
        return {"error": f"Failed to list folders: {e}"}


@mcp.tool()
async def move_email(account: str, message_id: str, target_folder: str) -> dict:
    """Move an email to a different folder.

    Args:
        account: Account name from config
        message_id: Email message ID
        target_folder: Target IMAP folder name
    """
    err = _validate_writable(account) or _validate_imap_args(account, target_folder, message_id=message_id)
    if err:
        return err
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _move_email_sync, account, message_id, target_folder)


def _move_email_sync(account: str, message_id: str, target_folder: str) -> dict:
    """IMAP COPY + delete original."""
    try:
        conn = _get_imap_connection(account)
        conn.select("INBOX")
        typ, _ = conn.copy(message_id, target_folder)
        if typ != "OK":
            return {"error": f"IMAP COPY to '{target_folder}' failed"}
        conn.store(message_id, "+FLAGS", "\\Deleted")
        conn.expunge()
        return {"success": True, "message": f"Email moved to {target_folder}"}
    except Exception as e:
        return {"error": f"Failed to move email: {e}"}


@mcp.tool()
async def delete_email(account: str, message_id: str) -> dict:
    """Delete an email (move to Trash).

    Args:
        account: Account name from config
        message_id: Email message ID
    """
    err = _validate_writable(account) or _validate_imap_args(account, message_id=message_id)
    if err:
        return err
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _delete_email_sync, account, message_id)


def _delete_email_sync(account: str, message_id: str) -> dict:
    """Move to Trash folder, or flag as Deleted if no Trash exists."""
    try:
        conn = _get_imap_connection(account)
        conn.select("INBOX")
        # Try common trash folder names
        for trash in ("Trash", "[Gmail]/Trash", "[Gmail]/Papierkorb", "Deleted Items", "Deleted"):
            try:
                typ, _ = conn.copy(message_id, trash)
                if typ == "OK":
                    conn.store(message_id, "+FLAGS", "\\Deleted")
                    conn.expunge()
                    return {"success": True, "message": f"Email moved to {trash}"}
            except imaplib.IMAP4.error:
                continue
        # Fallback: flag as deleted + expunge
        conn.store(message_id, "+FLAGS", "\\Deleted")
        conn.expunge()
        return {"success": True, "message": "Email deleted (flagged + expunged)"}
    except Exception as e:
        return {"error": f"Failed to delete email: {e}"}


@mcp.tool()
async def mark_email(account: str, message_id: str, flag: str) -> dict:
    """Mark an email with a flag.

    Args:
        account: Account name from config
        message_id: Email message ID
        flag: One of: read, unread, flagged, unflagged
    """
    err = _validate_writable(account) or _validate_imap_args(account, message_id=message_id)
    if err:
        return err

    flag_map = {
        "read": ("+FLAGS", "\\Seen"),
        "unread": ("-FLAGS", "\\Seen"),
        "flagged": ("+FLAGS", "\\Flagged"),
        "unflagged": ("-FLAGS", "\\Flagged"),
    }
    if flag not in flag_map:
        return {"error": f"Unknown flag '{flag}'. Use: read, unread, flagged, unflagged"}

    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _mark_email_sync, account, message_id, flag_map[flag])


def _mark_email_sync(account: str, message_id: str, flag_op: Tuple[str, str]) -> dict:
    """Apply IMAP STORE flag operation."""
    try:
        conn = _get_imap_connection(account)
        conn.select("INBOX")
        op, flag_value = flag_op
        typ, _ = conn.store(message_id, op, flag_value)
        if typ != "OK":
            return {"error": f"IMAP STORE failed: {typ}"}
        return {"success": True, "message": f"Email marked: {op} {flag_value}"}
    except Exception as e:
        return {"error": f"Failed to mark email: {e}"}


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    """Entry point for console script and python -m."""
    global _accounts
    _accounts = _load_config()
    if _accounts:
        logger.info("Loaded %d mail account(s): %s", len(_accounts), list(_accounts.keys()))
    else:
        logger.warning("No mail accounts loaded (MAIL_ACCOUNTS_CONFIG=%s)", CONFIG_PATH)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
