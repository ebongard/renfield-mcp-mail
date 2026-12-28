"""Read-only Exchange (EWS) mailbox access.

Exchange credentials always allow writing, so the restriction lives here: this
module only ever issues FindFolder, FindItem and GetItem. It has no code path
that sends, moves, deletes or flags an item, and GetItem does not change the
read state.
"""

import hashlib
import re
import threading
from collections import OrderedDict
from datetime import datetime
from typing import Any, Dict, List

ALL_FOLDERS = "*"
MAX_BODY = 5000
_MAX_IDS = 5000
_HEADER_FIELDS = ("subject", "sender", "datetime_received", "is_read", "has_attachments")
_READ_FIELDS = (
    "subject", "sender", "to_recipients", "cc_recipients", "datetime_received",
    "is_read", "text_body", "attachments",
)


def build_query(query: str) -> str:
    """Translate the connector's query syntax into an Exchange (AQS) query string."""
    terms = ["kind:email"]
    for token in re.findall(r'\w+:"[^"]*"|"[^"]*"|\S+', query):
        key, sep, value = token.partition(":")
        key, value = key.lower(), value.strip('"')
        if token.lower() == "unseen":
            terms.append("isread:false")
        elif token.lower() == "flagged":
            terms.append("isflagged:true")
        elif sep and key in ("from", "subject"):
            if value:
                terms.append(f'{key}:"{value}"')
        elif sep and key in ("since", "before"):
            day = datetime.strptime(value, "%Y-%m-%d").date().isoformat()
            terms.append(f"received{'>=' if key == 'since' else '<'}{day}")
        elif word := token.replace('"', "").strip():
            terms.append(f'"{word}"')
    return " AND ".join(terms)


def _address(mailbox: Any) -> str:
    if mailbox is None:
        return ""
    name, address = mailbox.name or "", mailbox.email_address or ""
    return f"{name} <{address}>" if name and name != address else address or name


class EwsMailbox:
    """One Exchange mailbox, opened lazily."""

    def __init__(self, email_address: str, username: str, password: str, url: str):
        if not url.startswith("https://"):
            raise ValueError("ews.url must start with https://")
        self._email, self._username, self._password, self._url = email_address, username, password, url
        self._account: Any = None
        self._lock = threading.Lock()
        # Exchange ids are ~150 characters; a language model garbles them. Hand
        # out short ids and resolve them here.
        self._ids: "OrderedDict[str, tuple]" = OrderedDict()

    def _get_account(self) -> Any:
        with self._lock:
            if self._account is None:
                from exchangelib import DELEGATE, NTLM, Account, Configuration, Credentials

                self._account = Account(
                    self._email,
                    autodiscover=False,
                    access_type=DELEGATE,
                    config=Configuration(
                        service_endpoint=self._url,
                        credentials=Credentials(self._username, self._password),
                        auth_type=NTLM,
                    ),
                )
            return self._account

    def _short_id(self, item: Any) -> str:
        short = hashlib.sha256(item.id.encode()).hexdigest()[:12]
        with self._lock:
            self._ids[short] = (item.id, item.changekey)
            self._ids.move_to_end(short)
            while len(self._ids) > _MAX_IDS:
                self._ids.popitem(last=False)
        return short

    def _mail_folders(self) -> Dict[str, Any]:
        root = self._get_account().msg_folder_root
        folders = {}
        for folder in root.walk():
            if not (folder.folder_class or "IPF.Note").startswith("IPF.Note"):
                continue
            parts, node = [], folder
            while node is not None and node.id != root.id:
                parts.insert(0, node.name)
                node = node.parent
            folders["/".join(parts)] = folder
        return folders

    def _folder(self, name: str) -> Any:
        account = self._get_account()
        if name.upper() == "INBOX":
            return account.inbox
        if name == ALL_FOLDERS:
            return account.root / "AllItems"
        by_path = {path.lower(): folder for path, folder in self._mail_folders().items()}
        folder = by_path.get(name.strip("/").lower())
        if folder is None:
            raise ValueError(f"Unknown folder '{name}'. Use list_folders.")
        return folder

    def list_folders(self) -> List[str]:
        return list(self._mail_folders())

    def search(self, query: str, folder: str, limit: int) -> List[dict]:
        found = self._folder(folder).filter(build_query(query)).only(*_HEADER_FIELDS)
        results = []
        for item in found.order_by("-datetime_received")[:limit]:
            if isinstance(item, Exception):
                raise item
            received = getattr(item, "datetime_received", None)
            results.append({
                "id": self._short_id(item),
                "from": _address(getattr(item, "sender", None)),
                "subject": item.subject or "",
                "date": received.isoformat() if received else "",
                "flags": ["Seen"] if getattr(item, "is_read", False) else [],
                "has_attachments": bool(item.has_attachments),
                "folder": folder,
            })
        return results

    def read(self, message_id: str) -> dict:
        with self._lock:
            ids = self._ids.get(message_id)
        if ids is None:
            raise ValueError("Unknown message id. Run search_emails again and use an id from its results.")
        item = next(iter(self._get_account().fetch(ids=[ids], only_fields=_READ_FIELDS)))
        if isinstance(item, Exception):
            raise item
        body = item.text_body or ""
        if len(body) > MAX_BODY:
            body = body[:MAX_BODY] + f"\n\n[... truncated, {len(body)} chars total]"
        received = getattr(item, "datetime_received", None)
        return {
            "id": message_id,
            "from": _address(getattr(item, "sender", None)),
            "to": [_address(m) for m in getattr(item, "to_recipients", None) or []],
            "cc": [_address(m) for m in getattr(item, "cc_recipients", None) or []],
            "subject": item.subject or "",
            "date": received.isoformat() if received else "",
            "flags": ["Seen"] if getattr(item, "is_read", False) else [],
            "body": body,
            "attachments": [
                {"filename": a.name or "unnamed", "size": a.size or 0}
                for a in item.attachments or [] if not a.is_inline
            ],
        }
