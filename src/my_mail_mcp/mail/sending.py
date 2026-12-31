"""Outgoing mail: send, reply and forward over SMTP, with a copy saved to Sent."""

import logging
import re
import smtplib
import ssl
import threading
import time
import uuid
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import formatdate, getaddresses, make_msgid, parseaddr
from functools import wraps

import certifi
from imapclient.imapclient import DRAFTS, SENT

from my_mail_mcp.mail.service import MailService

logger = logging.getLogger(__name__)

MAX_RECIPIENTS = 20
MAX_BODY_CHARS = 200_000
MAX_ORIGINAL_BYTES = 10 * 1024 * 1024

_draft_operations_lock = threading.Lock()
_draft_operations_in_progress = set()


def _exclusive_draft_operation(function):
    @wraps(function)
    def invoke(self, uid, uid_validity, *args, **kwargs):
        if type(uid) is not int or uid <= 0:
            raise ValueError("uid must be positive")
        if type(uid_validity) is not int or uid_validity <= 0:
            raise ValueError("uid_validity must be positive")
        settings = self.mail.settings
        key = (
            settings.imap_host.casefold(),
            settings.imap_port,
            settings.username,
            uid_validity,
            uid,
        )
        with _draft_operations_lock:
            if key in _draft_operations_in_progress:
                raise ValueError("A draft operation is already in progress")
            _draft_operations_in_progress.add(key)
        try:
            return function(self, uid, uid_validity, *args, **kwargs)
        finally:
            with _draft_operations_lock:
                _draft_operations_in_progress.remove(key)

    return invoke


class MailSender:
    def __init__(self, mail: MailService):
        self.mail = mail

    @staticmethod
    def _addresses(value: list[str] | None, field: str) -> list[str]:
        result = []
        for _, address in getaddresses(value or [], strict=True):
            if (
                not address
                or address.count("@") != 1
                or any(c in address for c in " <>,;")
            ):
                raise ValueError(f"Invalid address in {field}")
            result.append(address)
        return result

    def _original(self, folder: str, uid: int, uid_validity: int) -> EmailMessage:
        if uid <= 0:
            raise ValueError("uid must be positive")
        with self.mail.connection() as client:
            selected = client.select_folder(folder, readonly=True)
            if selected[b"UIDVALIDITY"] != uid_validity:
                raise ValueError("Folder identifiers changed; search again")
            sizes = client.fetch([uid], ["RFC822.SIZE"])
            if uid not in sizes:
                raise ValueError("Message not found")
            if sizes[uid][b"RFC822.SIZE"] > MAX_ORIGINAL_BYTES:
                raise ValueError("Original message exceeds the 10 MiB limit")
            raw = client.fetch([uid], ["BODY.PEEK[]"])
            if uid not in raw or b"BODY[]" not in raw[uid]:
                raise ValueError("Message no longer available; search again")
            return BytesParser(policy=policy.default).parsebytes(raw[uid][b"BODY[]"])

    @staticmethod
    def _text(message: EmailMessage) -> str:
        body = message.get_body(preferencelist=("plain", "html"))
        return body.get_content() if body else ""

    @staticmethod
    def _quote(text: str) -> str:
        return "\n".join("> " + line for line in text.splitlines())

    def _build(
        self,
        to: list[str],
        cc: list[str],
        bcc: list[str],
        subject: str,
        body: str,
    ) -> EmailMessage:
        if not to:
            raise ValueError("At least one recipient is required in to")
        if len(to) + len(cc) + len(bcc) > MAX_RECIPIENTS:
            raise ValueError(f"At most {MAX_RECIPIENTS} recipients are allowed")
        if len(body) > MAX_BODY_CHARS:
            raise ValueError("Body is too long")
        sender = self.mail.settings.username
        message = EmailMessage(policy=policy.SMTP)
        try:
            message["From"] = sender
            message["To"] = ", ".join(to)
            if cc:
                message["Cc"] = ", ".join(cc)
            message["Subject"] = subject
        except ValueError:
            raise ValueError("Headers must not contain line breaks") from None
        message["Date"] = formatdate(localtime=True)
        message["Message-ID"] = make_msgid(domain=sender.rpartition("@")[2] or None)
        message.set_content(body)
        return message

    def _deliver(self, message: EmailMessage, recipients: list[str]) -> dict:
        settings = self.mail.settings
        recipients = list(dict.fromkeys(recipients))
        context = ssl.create_default_context()
        context.load_verify_locations(cafile=certifi.where())
        started = time.perf_counter()
        if settings.smtp_starttls:
            smtp = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=30)
        else:
            smtp = smtplib.SMTP_SSL(
                settings.smtp_host,
                settings.smtp_port,
                timeout=30,
                context=context,
            )
        with smtp:
            if settings.smtp_starttls:
                smtp.starttls(context=context)
            smtp.login(settings.username, settings.password.get_secret_value())
            refused = smtp.send_message(
                message, from_addr=settings.username, to_addrs=recipients
            )
        logger.info(
            "smtp account=%s send=%.2fs recipients=%d",
            settings.id,
            time.perf_counter() - started,
            len(recipients),
        )
        result = {
            "sent": True,
            "message_id": message["Message-ID"],
            "to": message["To"],
            "cc": message.get("Cc"),
            "subject": message["Subject"],
            "saved_to_sent": self._save_copy(message),
        }
        if refused:
            result.update(
                {
                    "delivery_status": "partial",
                    "accepted_recipients": [
                        address for address in recipients if address not in refused
                    ],
                    "refused_recipients": list(refused),
                    "warning": "Some recipients were refused. Do not resend to accepted recipients.",
                }
            )
        return result

    def _save_copy(self, message: EmailMessage) -> bool:
        if not self.mail.settings.save_sent_copy:
            # Providers such as Gmail file sent mail themselves; appending would duplicate it.
            return False
        # The message is already delivered; a failed copy must not look like a failed send.
        try:
            with self.mail.connection() as client:
                folder = (
                    self.mail.settings.sent_folder
                    or client.find_special_folder(SENT)
                    or "Sent"
                )
                client.append(folder, message.as_bytes(), flags=[r"\Seen"])
            return True
        except Exception:
            logger.exception("Sent message could not be saved to the Sent folder")
            return False

    def send_message(
        self,
        to: list[str],
        subject: str,
        body: str,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
    ) -> dict:
        to_list = self._addresses(to, "to")
        cc_list = self._addresses(cc, "cc")
        bcc_list = self._addresses(bcc, "bcc")
        message = self._build(to_list, cc_list, bcc_list, subject, body)
        return self._deliver(message, to_list + cc_list + bcc_list)

    def reply_message(
        self,
        folder: str,
        uid: int,
        uid_validity: int,
        body: str,
        reply_all: bool = False,
        cc: list[str] | None = None,
    ) -> dict:
        original = self._original(folder, uid, uid_validity)
        me = self.mail.settings.username.casefold()
        reply_to = original.get_all("Reply-To") or original.get_all("From") or []
        to_list = self._addresses([str(v) for v in reply_to], "original sender")
        cc_list = self._addresses(cc, "cc")
        if reply_all:
            others = [
                str(v) for v in original.get_all("To", []) + original.get_all("Cc", [])
            ]
            for address in self._addresses(others, "original recipients"):
                if address.casefold() != me and address not in to_list + cc_list:
                    cc_list.append(address)
        to_list = [a for a in to_list if a.casefold() != me] or to_list
        subject = str(original.get("Subject", ""))
        if not subject.lower().startswith("re:"):
            subject = f"Re: {subject}"
        sender = parseaddr(str(original.get("From", "")))[1] or "the sender"
        quoted = self._quote(self._text(original))
        full_body = (
            f"{body}\n\nOn {original.get('Date', '')}, {sender} wrote:\n{quoted}\n"
        )
        message = self._build(to_list, cc_list, [], subject, full_body)
        parent_id = original.get("Message-ID")
        if parent_id:
            message["In-Reply-To"] = str(parent_id)
            message["References"] = " ".join(
                filter(
                    None, [str(original.get("References", "")).strip(), str(parent_id)]
                )
            )
        return self._deliver(message, to_list + cc_list)

    def forward_message(
        self,
        folder: str,
        uid: int,
        uid_validity: int,
        to: list[str],
        body: str = "",
        cc: list[str] | None = None,
    ) -> dict:
        to_list = self._addresses(to, "to")
        cc_list = self._addresses(cc, "cc")
        original = self._original(folder, uid, uid_validity)
        subject = str(original.get("Subject", ""))
        if not subject.lower().startswith(("fwd:", "fw:")):
            subject = f"Fwd: {subject}"
        attachments = [
            part.get_filename() or "unnamed" for part in original.iter_attachments()
        ]
        header = "\n".join(
            f"{name}: {original.get(name, '')}"
            for name in ("From", "Date", "Subject", "To")
        )
        note = (
            f"\n[Attachments not forwarded: {', '.join(attachments)}]"
            if attachments
            else ""
        )
        full_body = (
            f"{body}\n\n---------- Forwarded message ----------\n{header}\n\n"
            f"{self._text(original)}{note}\n"
        )
        message = self._build(to_list, cc_list, [], subject, full_body)
        result = self._deliver(message, to_list + cc_list)
        result["attachments_omitted"] = attachments
        return result

    def _drafts_folder(self, client) -> str:
        return (
            self.mail.settings.drafts_folder
            or client.find_special_folder(DRAFTS)
            or "Drafts"
        )

    def _append_draft(self, client, folder: str, message: EmailMessage) -> dict:
        marker = uuid.uuid4().hex
        del message["X-My-Mail-MCP-Append-ID"]
        message["X-My-Mail-MCP-Append-ID"] = marker
        response = client.append(
            folder, message.as_bytes(), flags=[r"\Draft", r"\Seen"]
        )
        if isinstance(response, bytes):
            response = response.decode(errors="replace")
        found = re.search(r"APPENDUID (\d+) (\d+)", str(response))
        uid = uid_validity = None
        if found:
            uid_validity, uid = int(found.group(1)), int(found.group(2))
        else:
            # The Message-ID may be shared with the draft being replaced.
            selected = client.select_folder(folder, readonly=True)
            hits = client.search(["HEADER", "X-My-Mail-MCP-Append-ID", marker])
            if len(hits) == 1:
                uid, uid_validity = hits[0], selected[b"UIDVALIDITY"]
            else:
                raise ValueError(
                    "Draft was saved but could not be identified; check Drafts before retrying"
                )
        return {
            "folder": folder,
            "uid": uid,
            "uid_validity": uid_validity,
            "message_id": message["Message-ID"],
            "to": message["To"],
            "cc": message.get("Cc"),
            "bcc": message.get("Bcc"),
            "subject": message["Subject"],
        }

    def _load_draft(
        self, client, uid: int, uid_validity: int, readonly: bool
    ) -> tuple[str, EmailMessage]:
        if type(uid) is not int or uid <= 0:
            raise ValueError("uid must be positive")
        folder = self._drafts_folder(client)
        selected = client.select_folder(folder, readonly=readonly)
        if selected[b"UIDVALIDITY"] != uid_validity:
            raise ValueError(
                "Folder identifiers changed; search the Drafts folder again"
            )
        if not readonly and selected.get(b"READ-WRITE") is False:
            raise ValueError("Drafts folder is read-only")
        info = client.fetch([uid], ["FLAGS", "RFC822.SIZE"])
        if uid not in info:
            raise ValueError("Draft not found; search the Drafts folder again")
        flags = {bytes(f).lower() for f in info[uid][b"FLAGS"]}
        if rb"\deleted" in flags:
            raise ValueError("Draft is marked for deletion")
        # Yahoo may omit \Draft even for messages in its special-use Drafts folder.
        if rb"\draft" not in flags and (
            self.mail.settings.imap_host.casefold() != "imap.mail.yahoo.com"
            or client.find_special_folder(DRAFTS) != folder
        ):
            raise ValueError("Message is not a draft")
        if info[uid][b"RFC822.SIZE"] > MAX_ORIGINAL_BYTES:
            raise ValueError("Draft exceeds the 10 MiB limit")
        raw = client.fetch([uid], ["BODY.PEEK[]"])
        if uid not in raw or b"BODY[]" not in raw[uid]:
            raise ValueError("Draft no longer available; search again")
        message = BytesParser(policy=policy.SMTP, _class=EmailMessage).parsebytes(
            raw[uid][b"BODY[]"]
        )
        return folder, message

    @staticmethod
    def _remove_draft(client, uid: int) -> bool:
        # Only UID EXPUNGE is safe; an unscoped EXPUNGE would delete unrelated mail.
        client.add_flags([uid], [r"\Deleted"], silent=True)
        if not client.has_capability("UIDPLUS"):
            return False
        client.uid_expunge([uid])
        return True

    def create_draft(
        self,
        to: list[str],
        subject: str,
        body: str,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
    ) -> dict:
        to_list = self._addresses(to, "to")
        cc_list = self._addresses(cc, "cc")
        bcc_list = self._addresses(bcc, "bcc")
        message = self._build(to_list, cc_list, bcc_list, subject, body)
        if bcc_list:
            message["Bcc"] = ", ".join(bcc_list)
        with self.mail.connection() as client:
            result = self._append_draft(client, self._drafts_folder(client), message)
        return {"operation": "create_draft", "sent": False, **result}

    @_exclusive_draft_operation
    def update_draft(
        self,
        uid: int,
        uid_validity: int,
        to: list[str] | None = None,
        subject: str | None = None,
        body: str | None = None,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
    ) -> dict:
        """Replace a draft; omitted fields keep their value, an empty list clears cc/bcc."""
        to_list = None if to is None else self._addresses(to, "to")
        cc_list = None if cc is None else self._addresses(cc, "cc")
        bcc_list = None if bcc is None else self._addresses(bcc, "bcc")
        with self.mail.connection() as client:
            folder, old = self._load_draft(client, uid, uid_validity, readonly=False)
            if next(self.mail._attachments(old), None) is not None:
                raise ValueError(
                    "Drafts with attachments must be edited in the mailbox itself"
                )
            if body is None:
                if any(part.get_content_type() == "text/html" for part in old.walk()):
                    raise ValueError(
                        "Draft contains HTML; provide a replacement body or edit it in the mailbox"
                    )
                if old.is_multipart():
                    raise ValueError(
                        "Draft has non-plain content; provide a replacement body or edit it in the mailbox"
                    )
                plain = old.get_body(preferencelist=("plain",))
                if plain is None:
                    raise ValueError("Draft has no plain-text body; provide body")
                body = plain.get_content()

            def current(name: str) -> list[str]:
                return self._addresses([str(v) for v in old.get_all(name, [])], name)

            message = self._build(
                current("To") if to_list is None else to_list,
                current("Cc") if cc_list is None else cc_list,
                current("Bcc") if bcc_list is None else bcc_list,
                str(old.get("Subject", "")) if subject is None else subject,
                body,
            )
            bcc_final = current("Bcc") if bcc_list is None else bcc_list
            if bcc_final:
                message["Bcc"] = ", ".join(bcc_final)
            for name, value in (("To", to), ("Cc", cc), ("Bcc", bcc)):
                if value is None:
                    del message[name]
                    originals = old.get_all(name, [])
                    if originals:
                        message[name] = ", ".join(str(item) for item in originals)
            if old.get("Reply-To"):
                message["Reply-To"] = str(old["Reply-To"])
            for name in ("Message-ID", "In-Reply-To", "References"):
                if old.get(name):
                    del message[name]
                    message[name] = str(old[name])
            # Append first: if it fails the original draft is untouched.
            result = self._append_draft(client, folder, message)
            removed = False
            try:
                selected = client.select_folder(folder, readonly=False)
                if selected[b"UIDVALIDITY"] == uid_validity:
                    removed = self._remove_draft(client, uid)
            except Exception:
                logger.exception("Previous draft could not be removed")
        return {
            "operation": "update_draft",
            "sent": False,
            "previous_draft_removed": removed,
            **result,
        }

    @_exclusive_draft_operation
    def send_draft(self, uid: int, uid_validity: int) -> dict:
        with self.mail.connection() as client:
            folder, message = self._load_draft(client, uid, uid_validity, readonly=True)
        recipients = []
        for name in ("To", "Cc", "Bcc"):
            recipients += self._addresses(
                [str(v) for v in message.get_all(name, [])], name
            )
        if not message.get_all("To"):
            raise ValueError("Draft needs at least one recipient in To")
        if len(recipients) > MAX_RECIPIENTS:
            raise ValueError(f"At most {MAX_RECIPIENTS} recipients are allowed")
        sender = self.mail.settings.username
        for name in ("Bcc", "From", "Date", "X-My-Mail-MCP-Append-ID"):
            del message[name]
        message["From"] = sender
        message["Date"] = formatdate(localtime=True)
        if not message.get("Message-ID"):
            message["Message-ID"] = make_msgid(domain=sender.rpartition("@")[2] or None)
        # Any exception here may mean the message was delivered, so the draft is kept.
        result = self._deliver(message, recipients)
        removed = False
        if result.get("refused_recipients"):
            return {**result, "draft_removed": False}
        try:
            with self.mail.connection() as client:
                selected = client.select_folder(folder, readonly=False)
                if selected[b"UIDVALIDITY"] == uid_validity:
                    removed = self._remove_draft(client, uid)
        except Exception:
            logger.exception("Sent draft could not be removed from Drafts")
        return {**result, "draft_removed": removed}
