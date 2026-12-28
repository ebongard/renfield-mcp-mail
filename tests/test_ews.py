"""Tests for the read-only Exchange provider. All mail content is invented."""

import re
import textwrap
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from renfield_mcp_mail import ews
from renfield_mcp_mail import server as mail

LONG_ID = "AAMk" + "x" * 148


class FakeQuery(list):
    calls = None

    def only(self, *fields):
        self.calls.append(("only", fields))
        return self

    def order_by(self, field):
        self.calls.append(("order_by", field))
        return self


class FakeFolder:
    """Offers only what a read needs; any other attribute raises AttributeError."""

    def __init__(self, name, parent=None, items=(), folder_class="IPF.Note"):
        self.id, self.name, self.parent, self.folder_class = name, name, parent, folder_class
        self._items, self.calls = items, []

    def filter(self, query):
        self.calls.append(("filter", query))
        found = FakeQuery(self._items)
        found.calls = self.calls
        return found


def _item(**kw):
    base = dict(
        id=LONG_ID, changekey="ck", subject="Angebot", is_read=False, has_attachments=True,
        sender=NS(name="Erika Muster", email_address="erika@example.com"),
        datetime_received=datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc),
        to_recipients=[NS(name=None, email_address="me@example.com")], cc_recipients=None,
        text_body="Hallo", attachments=[
            NS(name="a.pdf", size=12, is_inline=False), NS(name="logo.png", size=3, is_inline=True)],
    )
    return NS(**{**base, **kw})


@pytest.fixture
def box(monkeypatch):
    root = FakeFolder("root")
    inbox = FakeFolder("Posteingang", root, [_item()])
    sub = FakeFolder("Projekte", inbox, [_item(subject="Projekt")])
    calendar = FakeFolder("Kalender", root, folder_class="IPF.Appointment")
    root.walk = lambda: [inbox, sub, calendar]
    everything = FakeFolder("AllItems")

    class Root:
        def __truediv__(self, name):
            assert name == "AllItems"
            return everything

    fetched = []

    def fetch(ids, only_fields):
        fetched.append(ids)
        return iter([_item()])

    account = NS(msg_folder_root=root, inbox=inbox, root=Root(), fetch=fetch)
    mailbox = ews.EwsMailbox("me@example.com", "me@example.com", "pw", "https://ex.example.com/EWS")
    monkeypatch.setattr(mailbox, "_account", account)
    mail._accounts = {"work": mail.MailAccount(
        name="work", email_address="me@example.com", provider="ews", imap=None, smtp=None,
        auth=mail.AuthConfig(password_env="PW"), ews_url="https://ex.example.com/EWS", read_only=True)}
    mail._ews_mailboxes = {"work": mailbox}
    yield NS(inbox=inbox, sub=sub, everything=everything, fetched=fetched)
    mail._accounts, mail._ews_mailboxes = {}, {}


@pytest.mark.parametrize("query,expected", [
    ("unseen", "kind:email AND isread:false"),
    ("from:amazon subject:order", 'kind:email AND from:"amazon" AND subject:"order"'),
    ('subject:"zwei Worte" flagged', 'kind:email AND subject:"zwei Worte" AND isflagged:true'),
    ("since:2025-01-01 before:2025-02-01", "kind:email AND received>=2025-01-01 AND received<2025-02-01"),
    ("rechnung OR kind:contacts", 'kind:email AND "rechnung" AND "OR" AND "kind:contacts"'),
    ("", "kind:email"),
])
def test_build_query(query, expected):
    assert ews.build_query(query) == expected


def test_build_query_rejects_bad_date():
    with pytest.raises(ValueError):
        ews.build_query("since:gestern")


async def test_search_then_read_by_short_id(box):
    found = await mail.search_emails("work", "unseen")
    hit = found["results"][0]
    assert found["count"] == 1 and len(hit["id"]) == 12
    assert hit["from"] == "Erika Muster <erika@example.com>" and hit["flags"] == []
    msg = await mail.read_email("work", hit["id"])
    assert box.fetched == [[(LONG_ID, "ck")]]
    assert msg["body"] == "Hallo" and msg["to"] == ["me@example.com"] and msg["cc"] == []
    assert msg["attachments"] == [{"filename": "a.pdf", "size": 12}]


async def test_unknown_id_is_not_sent_to_the_server(box):
    assert "Run search_emails again" in (await mail.read_email("work", "5"))["error"]
    assert box.fetched == []


async def test_long_body_is_truncated(box, monkeypatch):
    monkeypatch.setattr(mail._ews_mailboxes["work"]._account, "fetch",
                        lambda ids, only_fields: iter([_item(text_body="x" * 9000)]))
    hit = (await mail.search_emails("work", ""))["results"][0]
    body = (await mail.read_email("work", hit["id"]))["body"]
    assert body.startswith("x" * ews.MAX_BODY + "\n") and "9000 chars total" in body


async def test_folders(box):
    assert (await mail.list_folders("work"))["folders"] == ["Posteingang", "Posteingang/Projekte"]
    assert (await mail.search_emails("work", "", "posteingang/projekte"))["results"][0]["subject"] == "Projekt"
    assert (await mail.search_emails("work", "", "*"))["count"] == 0 and box.everything.calls
    assert "Unknown folder" in (await mail.search_emails("work", "", "Nirgendwo"))["error"]


@pytest.mark.parametrize("provider", ["ews", "generic"])
async def test_read_only_account_refuses_every_write(box, monkeypatch, provider):
    mail._accounts["work"].provider = provider
    touched = []
    monkeypatch.setattr(mail, "_get_imap_connection", lambda a: touched.append(a))
    monkeypatch.setattr(mail, "_resolve_password", lambda a: touched.append(a))
    for result in (
        await mail.send_email("work", "x@example.com", "s", "b"),
        await mail.move_email("work", "1", "Archiv"),
        await mail.delete_email("work", "1"),
        await mail.mark_email("work", "1", "read"),
    ):
        assert result == {"error": "Account 'work' is read-only"}
    assert touched == []


async def test_every_tool_is_either_reading_or_guarded():
    """A new tool must be classified here before it can ship."""
    names = {t.name for t in await mail.mcp.list_tools()}
    assert names == {"list_accounts", "search_emails", "read_email", "list_folders",
                     "send_email", "move_email", "delete_email", "mark_email"}


def test_ews_module_has_no_write_call():
    source = Path(ews.__file__).read_text()
    assert not re.search(r"\.(save|send\w*|reply\w*|forward|delete|soft_delete|move(?!_to_end\()\w*|copy|archive|"
                         r"bulk_\w+|update_\w+|empty|wipe|refresh|create\w*)\(", source)


def _load(tmp_path, monkeypatch, extra=""):
    cfg = tmp_path / "mail.yaml"
    cfg.write_text(textwrap.dedent("""\
        accounts:
          - name: work
            email: me@example.com
            provider: ews
            ews: {url: https://ex.example.com/EWS/Exchange.asmx}
            auth: {method: password, password_env: PW}
        """) + extra)
    monkeypatch.setenv("PW", "x")
    monkeypatch.setattr(mail, "CONFIG_PATH", str(cfg))
    return mail._load_config()


def test_config_needs_no_imap_or_smtp_and_is_read_only(tmp_path, monkeypatch):
    acct = _load(tmp_path, monkeypatch)["work"]
    assert acct.read_only and acct.imap is None and acct.smtp is None


@pytest.mark.parametrize("extra", ["    read_only: false\n", "    read_only: 'yes'\n",
                                   "    ews: {url: http://ex.example.com}\n"])
def test_config_rejects_writable_or_plaintext(tmp_path, monkeypatch, extra):
    with pytest.raises(ValueError):
        _load(tmp_path, monkeypatch, extra)


async def test_exchangelib_datetime_is_accepted(box):
    """EWSDateTime refuses a plain datetime.timezone; the result must still be ISO text."""
    from exchangelib import UTC, EWSDateTime

    box.inbox._items = [_item(datetime_received=EWSDateTime(2026, 1, 2, 3, 4, tzinfo=UTC))]
    assert (await mail.search_emails("work", ""))["results"][0]["date"] == "2026-01-02T03:04:00+00:00"
