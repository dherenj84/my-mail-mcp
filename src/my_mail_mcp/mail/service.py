import logging
import re
import ssl
import sys
import threading
import time
from contextlib import contextmanager
from datetime import date
from email import policy
from email.header import decode_header, make_header
from email.parser import BytesParser

import certifi
from imapclient import IMAPClient

from my_mail_mcp.config import Account

logger = logging.getLogger(__name__)

# Providers cap simultaneous logins per mailbox; extra requests wait for a free slot.
# The cap is per process, not shared across Cloud Run instances.
MAX_CONNECTIONS = 3
CONNECTION_WAIT_SECONDS = 60


class MailService:
    def __init__(
        self,
        settings: Account,
        *,
        attachment_max_bytes: int = 5 * 1024 * 1024,
        attachment_message_max_bytes: int = 10 * 1024 * 1024,
    ):
        self.settings = settings
        self.attachment_max_bytes = attachment_max_bytes
        self.attachment_message_max_bytes = attachment_message_max_bytes
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    @contextmanager
    def connection(self):
        # Each request owns its connection; instances share no mailbox state.
        operation = sys._getframe(2).f_code.co_name
        started = time.perf_counter()
        if not self._slots.acquire(timeout=CONNECTION_WAIT_SECONDS):
            logger.warning("imap account=%s op=%s busy", self.settings.id, operation)
            raise ValueError(
                "Mailbox is busy with too many simultaneous requests; retry shortly"
            )
        try:
            yield from self._session(operation, started)
        finally:
            self._slots.release()

    def _session(self, operation: str, started: float):
        context = ssl.create_default_context()
        context.load_verify_locations(cafile=certifi.where())
        with IMAPClient(
            self.settings.imap_host,
            port=self.settings.imap_port,
            ssl=True,
            ssl_context=context,
            timeout=30,
        ) as client:
            try:
                client.login(
                    self.settings.username,
                    self.settings.password.get_secret_value(),
                )
            except IMAPClient.Error as exc:
                logger.warning(
                    "imap account=%s op=%s login_failed=%s",
                    self.settings.id,
                    operation,
                    type(exc).__name__,
                )
                raise
            connected = time.perf_counter()
            try:
                yield client
            finally:
                done = time.perf_counter()
                logger.info(
                    "imap account=%s op=%s connect_login=%.2fs work=%.2fs",
                    self.settings.id,
                    operation,
                    connected - started,
                    done - connected,
                )

    def list_folders(self) -> list[dict]:
        with self.connection() as client:
            return [
                {
                    "name": name,
                    "flags": [f.decode() for f in flags],
                    "delimiter": delimiter.decode()
                    if isinstance(delimiter, bytes)
                    else delimiter,
                }
                for flags, delimiter, name in client.list_folders()
            ]

    def search_messages(
        self,
        folder: str,
        query: str,
        limit: int,
        offset: int,
        since: str | None = None,
        before: str | None = None,
        from_address: str | None = None,
        unread_only: bool = False,
    ) -> dict:
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError("limit must be 1–100 and offset must be nonnegative")
        criteria = ["TEXT", query] if query else []
        if since:
            criteria += ["SINCE", self._day(since, "since")]
        if before:
            criteria += ["BEFORE", self._day(before, "before")]
        if from_address:
            criteria += ["FROM", from_address]
        if unread_only:
            criteria.append("UNSEEN")
        with self.connection() as client:
            selected = client.select_folder(folder, readonly=True)
            uids = sorted(
                client.search(criteria or ["ALL"], charset="UTF-8"), reverse=True
            )
            page = uids[offset : offset + limit]
            fetched = client.fetch(page, ["ENVELOPE", "FLAGS"]) if page else {}
            return {
                "folder": folder,
                "uid_validity": selected[b"UIDVALIDITY"],
                "total": len(uids),
                "next_offset": offset + limit if offset + limit < len(uids) else None,
                "messages": [
                    {
                        "uid": uid,
                        "subject": self._subject(fetched[uid][b"ENVELOPE"].subject),
                        "from": self._sender(fetched[uid][b"ENVELOPE"].from_),
                        "date": self._date(fetched[uid][b"ENVELOPE"].date),
                        "flags": [f.decode() for f in fetched[uid][b"FLAGS"]],
                    }
                    for uid in page
                    if uid in fetched
                ],
                "unavailable_uids": [uid for uid in page if uid not in fetched],
            }

    @staticmethod
    def _day(value: str, name: str) -> date:
        try:
            return date.fromisoformat(value)
        except ValueError:
            raise ValueError(f"{name} must be a date like 2026-10-26") from None

    @staticmethod
    def _date(value) -> str | None:
        return value.isoformat() if value else None

    @classmethod
    def _sender(cls, addresses) -> str:
        if not addresses:
            return ""
        first = addresses[0]
        mailbox = (first.mailbox or b"").decode("utf-8", "replace")
        host = (first.host or b"").decode("utf-8", "replace")
        name = cls._subject(first.name)
        address = f"{mailbox}@{host}"
        return f"{name} <{address}>" if name else address

    @staticmethod
    def _subject(raw: bytes | None) -> str:
        text = (raw or b"").decode("utf-8", "replace")
        try:
            return str(make_header(decode_header(text)))
        except (LookupError, ValueError):
            # A malformed charset declaration must not break the whole search.
            return text

    def _load_message(
        self, folder: str, uid: int, uid_validity: int, *, attachment: bool = False
    ):
        if uid <= 0:
            raise ValueError("uid must be positive")
        with self.connection() as client:
            selected = client.select_folder(folder, readonly=True)
            if selected[b"UIDVALIDITY"] != uid_validity:
                raise ValueError("Folder identifiers changed; search again")
            sizes = client.fetch([uid], ["RFC822.SIZE"])
            if uid not in sizes:
                raise ValueError("Message not found")
            limit = (
                self.attachment_message_max_bytes if attachment else 10 * 1024 * 1024
            )
            if sizes[uid][b"RFC822.SIZE"] > limit:
                if attachment:
                    raise ValueError("Message exceeds attachment message-size limit")
                raise ValueError("Message exceeds the initial 10 MiB read limit")
            # Partial PEEK bounds transfer even if the reported size is inaccurate.
            query = f"BODY.PEEK[]<0.{limit + 1}>" if attachment else "BODY.PEEK[]"
            raw = client.fetch([uid], [query])
            if attachment and uid in raw and b"BODY[]<0>" in raw[uid]:
                raw[uid][b"BODY[]"] = raw[uid][b"BODY[]<0>"]
            if uid not in raw or b"BODY[]" not in raw[uid]:
                raise ValueError("Message no longer available; search again")
            data = raw[uid][b"BODY[]"]
            if len(data) > limit:
                raise ValueError("Message exceeds size limit")
            return BytesParser(policy=policy.default).parsebytes(data)

    @staticmethod
    def _attachments(message):
        # Opaque, deterministic IDs; filenames are never selectors or paths.
        def leaves(part):
            if part.get_content_type() == "message/rfc822" or not part.is_multipart():
                yield part
            else:
                for child in part.iter_parts():
                    yield from leaves(child)

        def collect(part):
            if part.get_content_disposition() == "attachment" or part.get_filename():
                yield from leaves(part)
                return
            selected = list(part.iter_attachments())
            for child in selected:
                yield from leaves(child)
            if part.is_multipart():
                for child in part.iter_parts():
                    if child not in selected and child.is_multipart():
                        yield from collect(child)

        for index, part in enumerate(collect(message), 1):
            yield str(index), part

    def get_attachment(
        self, folder: str, uid: int, uid_validity: int, attachment_id: str
    ) -> tuple[str | None, str, bytes]:
        if not re.fullmatch(r"[1-9][0-9]*", attachment_id):
            raise ValueError(
                "Invalid attachment_id; use read_message attachment metadata"
            )
        message = self._load_message(folder, uid, uid_validity, attachment=True)
        for identifier, part in self._attachments(message):
            if identifier != attachment_id:
                continue
            encoding = (
                str(part.get("Content-Transfer-Encoding", "7bit")).strip().lower()
            )
            if encoding not in {"7bit", "8bit", "binary", "base64", "quoted-printable"}:
                raise ValueError("Attachment encoding is invalid or unsupported")
            if part.get_content_type() == "message/rfc822":
                if encoding not in {"7bit", "8bit", "binary"}:
                    raise ValueError("Attachment encoding is invalid or unsupported")
                data = part.get_payload(0).as_bytes(policy=policy.default)
            else:
                if encoding == "quoted-printable":
                    payload = part.get_payload()
                    if not isinstance(payload, str) or re.search(
                        r"=(?![0-9A-Fa-f]{2}|[ \t]*\r?\n)", payload
                    ):
                        raise ValueError(
                            "Attachment encoding is invalid or unsupported"
                        )
                data = part.get_payload(decode=True)
            if data is None or part.defects:
                raise ValueError("Attachment encoding is invalid or unsupported")
            if len(data) > self.attachment_max_bytes:
                raise ValueError("Attachment exceeds decoded file-size limit")
            return part.get_filename(), part.get_content_type(), data
        raise ValueError("Attachment not found; read_message again")

    def read_message(self, folder: str, uid: int, uid_validity: int) -> dict:
        message = self._load_message(folder, uid, uid_validity)
        body = message.get_body(preferencelist=("plain", "html"))
        content = body.get_content() if body else ""
        return {
            "uid": uid,
            "folder": folder,
            "uid_validity": uid_validity,
            "subject": str(message.get("Subject", "")),
            "from": str(message.get("From", "")),
            "to": ", ".join(str(value) for value in message.get_all("To", [])),
            "cc": ", ".join(str(value) for value in message.get_all("Cc", [])),
            "bcc": ", ".join(str(value) for value in message.get_all("Bcc", [])),
            "date": str(message.get("Date", "")),
            "body": content[:100000],
            "body_truncated": len(content) > 100000,
            "body_content_type": body.get_content_type() if body else None,
            "attachments": [
                {
                    "attachment_id": identifier,
                    "filename": part.get_filename(),
                    "content_type": part.get_content_type(),
                }
                for identifier, part in self._attachments(message)
            ],
        }
