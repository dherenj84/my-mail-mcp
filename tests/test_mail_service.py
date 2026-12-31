from datetime import date, datetime
from email.message import EmailMessage
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from my_mail_mcp.config import Settings
from my_mail_mcp.mail.service import MailService


@pytest.fixture
def mailbox(monkeypatch):
    service = MailService(
        Settings(
            _env_file=None,
            mail_accounts=[{"username": "test@example.com", "password": "secret"}],
            mcp_auth_token="x" * 32,
        ).accounts()["default"]
    )
    client = MagicMock()
    client.select_folder.return_value = {b"UIDVALIDITY": 5}
    context = MagicMock()
    context.__enter__.return_value = client
    monkeypatch.setattr(service, "connection", lambda: context)
    return service, client


def test_search_pagination_and_encoded_subject(mailbox):
    service, client = mailbox
    client.search.return_value = [1, 3, 2]
    client.fetch.return_value = {
        2: {
            b"ENVELOPE": SimpleNamespace(
                subject=b"=?utf-8?b?Y2Fmw6k=?=",
                from_=[SimpleNamespace(name=b"Ann", mailbox=b"ann", host=b"x.com")],
                date=datetime(2026, 10, 26, 9, 30),
            ),
            b"FLAGS": (),
        }
    }
    result = service.search_messages("INBOX", "invoice", 1, 1)
    assert result["messages"] == [
        {
            "uid": 2,
            "subject": "caf\u00e9",
            "from": "Ann <ann@x.com>",
            "date": "2026-10-26T09:30:00",
            "flags": [],
        }
    ]
    assert result["total"] == 3
    assert result["next_offset"] == 2
    assert result["uid_validity"] == 5
    client.select_folder.assert_called_once_with("INBOX", readonly=True)
    client.search.assert_called_once_with(["TEXT", "invoice"], charset="UTF-8")
    client.fetch.assert_called_once_with([2], ["ENVELOPE", "FLAGS"])


def test_empty_search_does_not_fetch(mailbox):
    service, client = mailbox
    client.search.return_value = []
    result = service.search_messages("INBOX", "", 20, 0)
    assert result["messages"] == []
    assert result["next_offset"] is None
    client.fetch.assert_not_called()


@pytest.mark.parametrize("limit,offset", [(0, 0), (101, 0), (1, -1)])
def test_invalid_pagination(mailbox, limit, offset):
    service, client = mailbox
    with pytest.raises(ValueError):
        service.search_messages("INBOX", "", limit, offset)
    client.select_folder.assert_not_called()


def test_read_uses_peek_and_returns_attachment_metadata(mailbox):
    service, client = mailbox
    message = EmailMessage()
    message["Subject"] = "Hello"
    message.set_content("Body")
    message.add_attachment(
        b"example", maintype="application", subtype="pdf", filename="test.pdf"
    )
    raw = message.as_bytes()
    client.fetch.side_effect = [{7: {b"RFC822.SIZE": len(raw)}}, {7: {b"BODY[]": raw}}]
    result = service.read_message("INBOX", 7, 5)
    assert result["body"].strip() == "Body"
    assert not result["body_truncated"]
    assert result["attachments"] == [
        {
            "attachment_id": "1",
            "filename": "test.pdf",
            "content_type": "application/pdf",
        }
    ]
    assert client.fetch.call_args_list[1].args == ([7], ["BODY.PEEK[]"])
    client.select_folder.assert_called_once_with("INBOX", readonly=True)


def test_read_includes_all_draft_recipients(mailbox):
    service, client = mailbox
    message = EmailMessage()
    message["To"] = "a@example.org"
    message["Cc"] = "c@example.org"
    message["Bcc"] = "b@example.org"
    message.set_content("Body")
    raw = message.as_bytes()
    client.fetch.side_effect = [{7: {b"RFC822.SIZE": len(raw)}}, {7: {b"BODY[]": raw}}]
    result = service.read_message("Drafts", 7, 5)
    assert (result["to"], result["cc"], result["bcc"]) == (
        "a@example.org",
        "c@example.org",
        "b@example.org",
    )


def test_read_includes_repeated_recipient_headers(mailbox):
    service, client = mailbox
    raw = (
        b"To: a@example.org\r\nTo: second@example.org\r\n"
        b"Bcc: first@example.org\r\nBcc: second@example.org\r\n\r\nBody"
    )
    client.fetch.side_effect = [{7: {b"RFC822.SIZE": len(raw)}}, {7: {b"BODY[]": raw}}]
    result = service.read_message("Drafts", 7, 5)
    assert result["to"] == "a@example.org, second@example.org"
    assert result["bcc"] == "first@example.org, second@example.org"


def test_oversize_message_rejected_before_body_download(mailbox):
    service, client = mailbox
    client.fetch.return_value = {7: {b"RFC822.SIZE": 11 * 1024 * 1024}}
    with pytest.raises(ValueError, match="10 MiB"):
        service.read_message("INBOX", 7, 5)
    client.fetch.assert_called_once_with([7], ["RFC822.SIZE"])


def test_message_removed_between_fetches(mailbox):
    service, client = mailbox
    client.fetch.side_effect = [{7: {b"RFC822.SIZE": 123}}, {}]
    with pytest.raises(ValueError, match="no longer available"):
        service.read_message("INBOX", 7, 5)


def test_validation_errors_do_not_disclose_input():
    with pytest.raises(ValueError) as error:
        Settings(
            _env_file=None,
            mail_accounts=[
                {"username": "test@example.com", "password": "private-password"}
            ],
            mcp_auth_token="short-secret",
        )
    assert "short-secret" not in str(error.value)
    assert "private-password" not in str(error.value)


def test_search_handles_disappearing_message(mailbox):
    service, client = mailbox
    client.search.return_value = [7]
    client.fetch.return_value = {}
    result = service.search_messages("INBOX", "", 20, 0)
    assert result["total"] == 1
    assert result["messages"] == []
    assert result["unavailable_uids"] == [7]


def test_subject_decodes_raw_utf8():
    assert MailService._subject("caf\u00e9".encode()) == "caf\u00e9"


def test_unknown_subject_charset_does_not_break_search():
    assert MailService._subject(b"=?unknown-charset?b?SGVsbG8=?=")


@pytest.mark.parametrize(
    "field,value",
    [
        ("password", "PLACEHOLDER-REPLACE-WITH-YAHOO-APP-PASSWORD"),
        ("password", "replace-with-yahoo-app-password"),
        ("password", "   "),
        ("mcp_auth_token", "PLACEHOLDER-REPLACE-WITH-A-SECURE-RANDOM-MCP-TOKEN"),
        ("mcp_auth_token", "replace-with-a-long-random-secret"),
        ("username", "placeholder@example.invalid"),
        ("username", "   "),
    ],
)
def test_placeholder_credentials_fail_closed(field, value):
    account = {"username": "test@example.com", "password": "secret"}
    data = {"mail_accounts": [account], "mcp_auth_token": "x" * 32}
    if field == "mcp_auth_token":
        data[field] = value
    else:
        account[field] = value
    with pytest.raises(ValueError):
        Settings(_env_file=None, **data)


def test_search_filters_build_one_imap_query(mailbox):
    service, client = mailbox
    client.search.return_value = []
    service.search_messages(
        "INBOX", "invoice", 20, 0, "2026-10-26", "2026-10-27", "ann@x.com", True
    )
    client.search.assert_called_once_with(
        [
            "TEXT",
            "invoice",
            "SINCE",
            date(2026, 10, 26),
            "BEFORE",
            date(2026, 10, 27),
            "FROM",
            "ann@x.com",
            "UNSEEN",
        ],
        charset="UTF-8",
    )


def test_date_only_filter_and_missing_sender(mailbox):
    service, client = mailbox
    client.search.return_value = [4]
    client.fetch.return_value = {
        4: {
            b"ENVELOPE": SimpleNamespace(subject=b"Hi", from_=None, date=None),
            b"FLAGS": (),
        }
    }
    result = service.search_messages("INBOX", "", 20, 0, since="2026-10-26")
    client.search.assert_called_once_with(
        ["SINCE", date(2026, 10, 26)], charset="UTF-8"
    )
    assert result["messages"][0]["from"] == ""
    assert result["messages"][0]["date"] is None


@pytest.mark.parametrize("field", ["since", "before"])
def test_invalid_date_rejected_before_connecting(mailbox, field):
    service, client = mailbox
    with pytest.raises(ValueError, match=field):
        service.search_messages("INBOX", "", 20, 0, **{field: "yesterday"})
    client.select_folder.assert_not_called()
