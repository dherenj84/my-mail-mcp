from concurrent.futures import ThreadPoolExecutor
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from threading import Event
from unittest.mock import MagicMock

import pytest
from imapclient.imapclient import DRAFTS

from my_mail_mcp.config import Settings
from my_mail_mcp.mail.sending import MailSender
from my_mail_mcp.mail.service import MailService

DRAFT = (
    b"From: test@example.com\r\nTo: a@example.org\r\nBcc: hidden@example.org\r\n"
    b"Subject: Old\r\nMessage-ID: <d1@example.com>\r\nIn-Reply-To: <p@example.org>\r\n"
    b"\r\nOld body\r\n"
)


def make_sender(monkeypatch, account="default", **extra):
    mail = MailService(
        Settings(
            _env_file=None,
            mail_accounts=[
                {"id": account, "username": "test@example.com", "password": "secret"}
                | extra
            ],
            mcp_auth_token="x" * 32,
        ).accounts()[account]
    )
    client = MagicMock()
    client.select_folder.return_value = {b"UIDVALIDITY": 5, b"READ-WRITE": True}
    client.find_special_folder.side_effect = lambda flag: (
        "Drafts Box" if flag == DRAFTS else None
    )
    client.append.return_value = "[APPENDUID 5 9] Append completed"
    client.has_capability.return_value = True
    client.fetch.side_effect = lambda uids, items: (
        {7: {b"FLAGS": (rb"\Draft",), b"RFC822.SIZE": len(DRAFT)}}
        if "FLAGS" in items
        else {7: {b"BODY[]": DRAFT}}
    )
    context = MagicMock()
    context.__enter__.return_value = client
    monkeypatch.setattr(mail, "connection", lambda: context)
    smtp = MagicMock()
    smtp.__enter__.return_value = smtp
    smtp.send_message.return_value = {}
    monkeypatch.setattr(
        "my_mail_mcp.mail.sending.smtplib.SMTP_SSL", lambda *a, **k: smtp
    )
    return MailSender(mail), smtp, client


@pytest.fixture
def drafts(monkeypatch):
    return make_sender(monkeypatch)


def appended(client):
    args, kwargs = client.append.call_args
    return args[0], BytesParser(policy=policy.default).parsebytes(args[1]), kwargs


def test_create_uses_special_use_folder_and_draft_flag(drafts):
    sending, smtp, client = drafts
    result = sending.create_draft(
        ["a@example.org"], "Hi", "Body", bcc=["b@example.org"]
    )
    folder, message, kwargs = appended(client)
    assert folder == "Drafts Box"
    assert r"\Draft" in kwargs["flags"]
    assert message["To"] == "a@example.org"
    assert message["Bcc"] == "b@example.org"
    assert message["Subject"] == "Hi"
    assert message.get_content().strip() == "Body"
    assert (result["folder"], result["uid"], result["uid_validity"]) == (
        "Drafts Box",
        9,
        5,
    )
    assert result["sent"] is False
    smtp.send_message.assert_not_called()


def test_create_prefers_configured_folder(monkeypatch):
    sending, _, client = make_sender(monkeypatch, drafts_folder="My Drafts")
    sending.create_draft(["a@example.org"], "Hi", "Body")
    assert client.append.call_args.args[0] == "My Drafts"


def test_create_falls_back_to_drafts_and_searches_without_uidplus(drafts):
    sending, _, client = drafts
    client.find_special_folder.side_effect = lambda flag: None
    client.append.return_value = "Append completed"
    client.search.return_value = [12]
    result = sending.create_draft(["a@example.org"], "Hi", "Body")
    assert client.append.call_args.args[0] == "Drafts"
    assert (result["uid"], result["uid_validity"]) == (12, 5)


@pytest.mark.parametrize("to", [[], ["bad"], ["a@b.c\r\nBcc: x@y.z"]])
def test_create_rejects_bad_recipients(drafts, to):
    sending, _, client = drafts
    with pytest.raises(ValueError):
        sending.create_draft(to, "Hi", "Body")
    client.append.assert_not_called()


def test_accounts_are_isolated(monkeypatch):
    first, _, first_client = make_sender(monkeypatch, "one")
    _, _, second_client = make_sender(monkeypatch, "two")
    first.create_draft(["a@example.org"], "Hi", "Body")
    first_client.append.assert_called_once()
    second_client.append.assert_not_called()


def test_update_appends_before_removing_and_preserves_headers(drafts):
    sending, smtp, client = drafts
    calls = []
    client.append.side_effect = lambda *a, **k: (
        calls.append("append") or ("[APPENDUID 5 10] ok")
    )
    client.uid_expunge.side_effect = lambda uids: calls.append("expunge")
    result = sending.update_draft(7, 5, subject="New")
    _, message, kwargs = appended(client)
    assert calls == ["append", "expunge"]
    assert r"\Draft" in kwargs["flags"]
    assert message["Subject"] == "New"
    assert message["To"] == "a@example.org"
    assert message["Bcc"] == "hidden@example.org"
    assert message["Message-ID"] == "<d1@example.com>"
    assert message["In-Reply-To"] == "<p@example.org>"
    assert message.get_content().strip() == "Old body"
    client.uid_expunge.assert_called_once_with([7])
    assert result["uid"] == 10 and result["previous_draft_removed"] is True
    smtp.send_message.assert_not_called()


def test_update_append_failure_keeps_old_draft(drafts):
    sending, _, client = drafts
    client.append.side_effect = OSError("boom")
    with pytest.raises(OSError):
        sending.update_draft(7, 5, body="New")
    client.add_flags.assert_not_called()
    client.uid_expunge.assert_not_called()


def test_update_removal_failure_still_reports_new_draft(drafts):
    sending, _, client = drafts
    client.uid_expunge.side_effect = OSError("boom")
    result = sending.update_draft(7, 5, body="New")
    assert result["previous_draft_removed"] is False and result["uid"] == 9


def test_update_without_uidplus_does_not_expunge(drafts):
    sending, _, client = drafts
    client.has_capability.return_value = False
    result = sending.update_draft(7, 5, body="New")
    client.uid_expunge.assert_not_called()
    assert result["previous_draft_removed"] is False


def test_update_rejects_stale_uid_validity(drafts):
    sending, _, client = drafts
    with pytest.raises(ValueError, match="Folder identifiers changed"):
        sending.update_draft(7, 6, body="New")
    client.append.assert_not_called()


@pytest.mark.parametrize("operation", ["update", "send"])
def test_yahoo_special_use_drafts_can_lack_draft_flag(drafts, operation):
    sending, smtp, client = drafts
    client.fetch.side_effect = lambda uids, items: (
        {7: {b"FLAGS": (rb"\Seen",), b"RFC822.SIZE": len(DRAFT)}}
        if "FLAGS" in items
        else {7: {b"BODY[]": DRAFT}}
    )
    if operation == "update":
        result = sending.update_draft(7, 5, subject="New")
        assert result["sent"] is False
        smtp.send_message.assert_not_called()
    else:
        result = sending.send_draft(7, 5)
        assert result["sent"] is True
        smtp.send_message.assert_called_once()
    client.uid_expunge.assert_called_once_with([7])


@pytest.mark.parametrize("operation", ["update", "send"])
@pytest.mark.parametrize(
    "case", ["other_provider", "custom_folder", "deleted", "deleted_draft"]
)
def test_rejects_untrusted_or_deleted_unflagged_messages(monkeypatch, operation, case):
    settings = {}
    if case == "other_provider":
        settings["imap_host"] = "imap.example.org"
    elif case == "custom_folder":
        settings["drafts_folder"] = "Other"
    sending, smtp, client = make_sender(monkeypatch, **settings)
    if case == "deleted_draft":
        flags = (rb"\Draft", rb"\Deleted")
    elif case == "deleted":
        flags = (rb"\Seen", rb"\Deleted")
    else:
        flags = (rb"\Seen",)
    client.fetch.side_effect = lambda uids, items: {
        7: {b"FLAGS": flags, b"RFC822.SIZE": len(DRAFT)}
    }
    with pytest.raises(ValueError):
        if operation == "update":
            sending.update_draft(7, 5, body="New")
        else:
            sending.send_draft(7, 5)
    client.append.assert_not_called()
    client.uid_expunge.assert_not_called()
    smtp.send_message.assert_not_called()


def test_send_draft_sends_then_removes_it(drafts):
    sending, smtp, client = drafts
    result = sending.send_draft(7, 5)
    message = smtp.send_message.call_args.args[0]
    assert smtp.send_message.call_args.kwargs["to_addrs"] == [
        "a@example.org",
        "hidden@example.org",
    ]
    assert message["Bcc"] is None
    assert message["From"] == "test@example.com"
    client.uid_expunge.assert_called_once_with([7])
    assert result["sent"] and result["draft_removed"] is True


def test_send_draft_removes_internal_append_marker(drafts):
    sending, smtp, client = drafts
    message = BytesParser(policy=policy.default).parsebytes(DRAFT)
    message["X-My-Mail-MCP-Append-ID"] = "test-marker"
    use_original(client, message)
    sending.send_draft(7, 5)
    assert smtp.send_message.call_args.args[0]["X-My-Mail-MCP-Append-ID"] is None


def test_send_failure_keeps_draft(drafts):
    sending, smtp, client = drafts
    smtp.send_message.side_effect = OSError("boom")
    with pytest.raises(OSError):
        sending.send_draft(7, 5)
    client.uid_expunge.assert_not_called()
    client.add_flags.assert_not_called()


def test_send_succeeds_even_if_draft_removal_fails(drafts):
    sending, _, client = drafts
    client.uid_expunge.side_effect = OSError("boom")
    result = sending.send_draft(7, 5)
    assert result["sent"] is True and result["draft_removed"] is False


def test_send_rejects_stale_without_sending(drafts):
    sending, smtp, _ = drafts
    with pytest.raises(ValueError, match="Folder identifiers changed"):
        sending.send_draft(7, 6)
    smtp.send_message.assert_not_called()


def use_original(client, message):
    raw = message.as_bytes()
    client.fetch.side_effect = lambda uids, items: (
        {7: {b"FLAGS": (rb"\Draft",), b"RFC822.SIZE": len(raw)}}
        if "FLAGS" in items
        else {7: {b"BODY[]": raw}}
    )


@pytest.mark.parametrize("kind", ["single", "nested"])
def test_update_rejects_single_or_nested_attachments(drafts, kind):
    sending, _, client = drafts
    message = EmailMessage()
    message["To"] = "a@example.org"
    if kind == "single":
        message.set_content("attached")
        message.add_header("Content-Disposition", "attachment", filename="note.txt")
    else:
        message.set_content("plain")
        message.add_alternative('<img src="cid:logo">', subtype="html")
        message.get_payload()[1].add_related(
            b"logo", maintype="image", subtype="png", cid="logo"
        )
    use_original(client, message)
    with pytest.raises(ValueError, match="attachments"):
        sending.update_draft(7, 5, subject="New")
    client.append.assert_not_called()
    client.uid_expunge.assert_not_called()


def test_update_rejects_html_if_body_is_omitted(drafts):
    sending, _, client = drafts
    message = EmailMessage()
    message["To"] = "a@example.org"
    message.set_content("plain")
    message.add_alternative("<b>Important</b>", subtype="html")
    use_original(client, message)
    with pytest.raises(ValueError, match="HTML"):
        sending.update_draft(7, 5, subject="New")
    client.append.assert_not_called()


def test_update_preserves_omitted_recipient_headers_and_reply_to(drafts):
    sending, _, client = drafts
    message = EmailMessage()
    message["To"] = "Alice Example <a@example.org>"
    message["Cc"] = "Carol Example <c@example.org>"
    message["Bcc"] = "Bob Example <b@example.org>"
    message["Reply-To"] = "Replies <reply@example.org>"
    message.set_content("Body")
    use_original(client, message)
    sending.update_draft(7, 5, subject="New")
    _, replacement, _ = appended(client)
    for name in ("To", "Cc", "Bcc", "Reply-To"):
        assert str(replacement[name]) == str(message[name])


def test_update_preserves_original_if_folder_identifiers_change_after_append(drafts):
    sending, _, client = drafts
    client.select_folder.side_effect = [
        {b"UIDVALIDITY": 5, b"READ-WRITE": True},
        {b"UIDVALIDITY": 6, b"READ-WRITE": True},
    ]
    result = sending.update_draft(7, 5, subject="New")
    assert result["previous_draft_removed"] is False
    client.add_flags.assert_not_called()
    client.uid_expunge.assert_not_called()


def test_update_without_appenduid_finds_replacement_by_unique_marker(drafts):
    sending, _, client = drafts
    client.append.return_value = "Append completed"
    client.search.return_value = [9]
    result = sending.update_draft(7, 5, subject="New")
    _, replacement, _ = appended(client)
    search = client.search.call_args.args[0]
    assert search[0:2] == ["HEADER", "X-My-Mail-MCP-Append-ID"]
    assert search[2] == replacement["X-My-Mail-MCP-Append-ID"]
    assert replacement["Message-ID"] == "<d1@example.com>"
    assert (result["uid"], result["uid_validity"]) == (9, 5)


@pytest.mark.parametrize("hits", [[], [7, 9]])
def test_unidentified_replacement_does_not_remove_original(drafts, hits):
    sending, _, client = drafts
    client.append.return_value = "Append completed"
    client.search.return_value = hits
    with pytest.raises(ValueError, match="saved.*identif"):
        sending.update_draft(7, 5, subject="New")
    client.add_flags.assert_not_called()
    client.uid_expunge.assert_not_called()


def test_partial_draft_send_reports_refusals_and_keeps_draft(drafts):
    sending, smtp, client = drafts
    smtp.send_message.return_value = {"hidden@example.org": (550, b"refused")}
    result = sending.send_draft(7, 5)
    assert result["sent"] is True
    assert result["accepted_recipients"] == ["a@example.org"]
    assert result["refused_recipients"] == ["hidden@example.org"]
    assert result["draft_removed"] is False
    client.uid_expunge.assert_not_called()
    client.add_flags.assert_not_called()


@pytest.mark.parametrize("second_operation", ["send", "update"])
def test_concurrent_draft_operations_are_rejected(monkeypatch, second_operation):
    sending, smtp, _ = make_sender(monkeypatch)
    other = MailSender(sending.mail)
    entered, finish = Event(), Event()
    real_load = sending._load_draft

    def blocked_load(*args, **kwargs):
        entered.set()
        assert finish.wait(5)
        return real_load(*args, **kwargs)

    monkeypatch.setattr(sending, "_load_draft", blocked_load)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(sending.send_draft, 7, 5)
        try:
            assert entered.wait(5)
            with pytest.raises(ValueError, match="in progress"):
                if second_operation == "send":
                    other.send_draft(7, 5)
                else:
                    other.update_draft(7, 5, subject="New")
        finally:
            finish.set()
        future.result(timeout=5)
    smtp.send_message.assert_called_once()
