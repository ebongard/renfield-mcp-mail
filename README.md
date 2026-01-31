# renfield-mcp-mail

MCP server for email (IMAP/SMTP) with multi-account support and compact LLM-optimized responses.

## Features

- **Multi-account** — Configure multiple mail accounts via YAML
- **IMAP + SMTP** — Full read/write email access
- **Encrypted only** — SSL or STARTTLS mandatory, no plaintext connections
- **OAuth2 support** — Optional Google and Microsoft OAuth2 authentication
- **Compact responses** — ~200 bytes per email in search results, optimized for LLM context windows
- **Attachment metadata** — Filenames and sizes listed, no binary content transferred
- **Connection pooling** — Lazy IMAP connections with automatic reconnect

## Installation

```bash
pip install renfield-mcp-mail
```

With OAuth2 support:

```bash
pip install "renfield-mcp-mail[oauth]"
```

## Configuration

Set `MAIL_ACCOUNTS_CONFIG` to point to your YAML config file (default: `/config/mail_accounts.yaml`).

### Example `mail_accounts.yaml`

```yaml
accounts:
  - name: personal
    email: user@example.com
    provider: generic          # generic | gmail | outlook
    imap:
      host: imap.example.com
      port: 993
      security: ssl            # ssl | starttls (no plain!)
    smtp:
      host: smtp.example.com
      port: 465
      security: ssl
    auth:
      method: password         # password | oauth2
      username: user@example.com
      password_env: MAIL_PERSONAL_PASSWORD   # env var name

  - name: work
    email: user@company.com
    provider: outlook
    imap:
      host: outlook.office365.com
      port: 993
      security: ssl
    smtp:
      host: smtp.office365.com
      port: 587
      security: starttls
    auth:
      method: oauth2
      client_id_env: MAIL_WORK_CLIENT_ID
      client_secret_env: MAIL_WORK_CLIENT_SECRET
      token_file: /data/mail_tokens/work_token.json
```

**Security notes:**
- Passwords are **never** stored in YAML — use `password_env` to reference environment variables
- Only `ssl` and `starttls` are accepted for `security` — the parser rejects anything else

## MCP Tools

| Tool | Description |
|------|-------------|
| `list_accounts` | List configured mail accounts |
| `search_emails` | Search emails by query (from:, subject:, unseen, flagged, since:, before:, free text) |
| `read_email` | Read full email content with body and attachment metadata |
| `send_email` | Send email via SMTP |
| `list_folders` | List IMAP folders for an account |
| `move_email` | Move email to a target folder |
| `delete_email` | Delete email (moves to Trash, falls back to expunge) |
| `mark_email` | Mark email as read/unread/flagged/unflagged |

### Search Query Syntax

- `unseen` — Unread emails
- `flagged` — Flagged/starred emails
- `from:address` — Filter by sender
- `subject:text` — Filter by subject
- `since:YYYY-MM-DD` — Emails since date
- `before:YYYY-MM-DD` — Emails before date
- Free text — Full-text body search

Combine multiple terms: `from:amazon subject:order since:2025-01-01`

## Usage

```bash
# Run as MCP server (stdio transport)
python -m renfield_mcp_mail

# Or via entry point
renfield-mcp-mail
```

## Development

```bash
# Install with dev dependencies
pip install -e ".[dev]"

# Run tests
pytest tests/ -v
```

## License

MIT
