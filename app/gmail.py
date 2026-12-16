"""Gmail intake from the dedicated bot mailbox (DESIGN D3, D4, D15, D16; section 4 step 11).

The bot reads every unread message in its inbox:
- an auto-reply, or a sender not in Config `Allowed senders` → label `GRC/Ignored`, marked read;
- a reply in a thread that already produced a task → its text is added to that task's Notes,
  label `GRC/Reply`, marked read and archived (so "thanks, noted" never becomes a task);
- anything else → `process_request`; after the row is written the sender gets a reply in the
  same thread, then the message is labelled `GRC/Logged`, marked read and archived.
A failing message stays unread in the inbox and is retried; after 3 failures it gets
`GRC/Failed` and is marked read (mark it unread to retry by hand).
"""

from __future__ import annotations

import base64
import logging
import re
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import formataddr, parseaddr
from html import escape as html_escape
from typing import Any, Protocol

from pydantic import BaseModel, Field

from app import clock, outbox, sheets
from app.extract.attachments import signature_logos
from app.extract.clean import strip_noise
from app.models import (
    AppConfig,
    Attachment,
    AuditEntry,
    FailureRow,
    OutgoingEmail,
    RawRequest,
    Task,
)
from app.notify import acknowledgement_email, with_files
from app.pipeline import SERVICE_USER, Services, process_request
from app.settings import Settings
from app.sheets import SchemaError

__all__ = ["GmailAuthError", "GmailClient", "GmailMessage", "OutgoingEmail", "process_inbox"]


def _log_counts(run: BaseModel) -> dict[str, object]:
    """Run counts as log fields; prefixed because names like `created` are reserved by logging."""
    return {f"n_{key}": value for key, value in run.model_dump().items()}


logger = logging.getLogger("grc.gmail")

SCOPES = (
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.send",
)
LOGGED_LABEL = "GRC/Logged"
FILES_LABEL = "GRC/Files"  # v1.4: files kept for tasks (proofs, review files, WhatsApp media)
FILES_SUBJECT = "[GRC files]"
IGNORED_LABEL = "GRC/Ignored"
REPLY_LABEL = "GRC/Reply"
COMMAND_LABEL = "GRC/Command"  # v1.4: a reply whose first line was a task command
_TASK_SUBJECT = re.compile(r"\[GRC\]\s+(G-\d+)\b")
FAILED_LABEL = "GRC/Failed"
UNREAD, INBOX = "UNREAD", "INBOX"  # Gmail system labels
MAX_FAILURES = 3
MESSAGES_PER_RUN = 20
# Stop starting new messages after this long, so a run with slow AI calls on PDFs (up to two
# 60-second tries) still ends inside Cloud Run's and Scheduler's 300-second limit. The rest stay
# unread for the next run.
RUN_BUDGET_SECONDS = 150.0
REPLY_NOTE_CHARS = 500
_AUTO_SENDERS = ("mailer-daemon@", "postmaster@", "no-reply@", "noreply@", "do-not-reply@")


class GmailAuthError(Exception):
    """The refresh token was rejected; the Gmail job stops and messages stay unread."""


class GmailMessage(BaseModel):
    id: str
    thread_id: str
    subject: str = ""
    sender_name: str = ""
    sender_email: str = ""
    received_at: datetime
    body_text: str = ""
    body_html: str = ""
    attachments: list[Attachment] = Field(default_factory=list)
    rfc_message_id: str = ""  # the Message-ID header, for In-Reply-To
    references: str = ""
    automatic: bool = False  # auto-reply, bounce or bulk mail


class SentMail(BaseModel):
    """What Gmail returns for a sent message: its id and thread (kept in `_outbox`)."""

    id: str = ""
    thread_id: str = ""


class GmailClient(Protocol):
    def address(self) -> str:
        """The bot mailbox's own address."""
        ...

    def unread_inbox(self, limit: int) -> list[str]:
        """IDs of unread inbox messages, oldest first."""
        ...

    def get_message(self, message_id: str) -> GmailMessage: ...

    def logged_message_ids(self, thread_id: str) -> list[str]:
        """IDs of messages in the thread that carry the `GRC/Logged` label."""
        ...

    def modify(self, message_id: str, add: list[str], remove: list[str]) -> None:
        """Change a message's labels by name (`UNREAD`, `INBOX` are Gmail's own)."""
        ...

    def reply(
        self, original: GmailMessage, email: OutgoingEmail, sender_name: str
    ) -> SentMail | None:
        """Send `email` as a reply in `original`'s thread."""
        ...

    def send(self, email: OutgoingEmail, sender_name: str) -> SentMail | None: ...

    def store_files(self, task_id: str, attachments: list[Attachment]) -> None:
        """Keep files for a task in the bot mailbox (v1.4 F2): a message labelled `GRC/Files`,
        subject `[GRC files] <task ID>`, never sent and not in the inbox."""
        ...

    def task_files(self, task_id: str, source_id: str = "") -> list[Attachment]:
        """Every file the bot mailbox holds for a task (v1.4 F3): the original email
        (`source_id`), messages whose subject names the task, and the stored copies."""
        ...

    def watch(self, topic: str) -> datetime | None:
        """Ask Gmail to publish a note to the Pub/Sub `topic` whenever the Inbox changes
        (DESIGN section 20). Lasts 7 days; returns when it expires."""
        ...


# --- Parsing (pure) ----------------------------------------------------------------------------


def _decode_header_value(value: str) -> str:
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def _b64(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _charset(part: dict[str, Any]) -> str:
    for header in part.get("headers", []):
        if header.get("name", "").lower() == "content-type":
            for param in header.get("value", "").split(";")[1:]:
                key, _, value = param.strip().partition("=")
                if key.lower() == "charset" and value:
                    return value.strip('"')
    return "utf-8"


def _text(part: dict[str, Any]) -> str:
    data = part.get("body", {}).get("data")
    if not data:
        return ""
    raw = _b64(data)
    try:
        return raw.decode(_charset(part), errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def is_automatic(headers: dict[str, str], sender_email: str) -> bool:
    """Auto-replies, bounces and bulk mail (RFC 3834 and common vendor headers)."""
    if headers.get("auto-submitted", "no").strip().lower() not in ("", "no"):
        return True
    if any(name in headers for name in ("x-autoreply", "x-autorespond", "x-auto-response")):
        return True
    if headers.get("precedence", "").strip().lower() in ("bulk", "junk", "list", "auto_reply"):
        return True
    return sender_email.startswith(_AUTO_SENDERS)


def parse_message(
    message: dict[str, Any], fetch_attachment: Callable[[str, str], bytes]
) -> GmailMessage:
    """Gmail API `messages.get(format=full)` JSON -> GmailMessage.

    The first text/plain and text/html parts are the body; every part with a filename is an
    attachment (inline images included). `fetch_attachment(message_id, attachment_id)` loads
    attachment bytes that are not inline in the JSON.
    """
    payload = message.get("payload", {})
    headers = {h["name"].lower(): h["value"] for h in payload.get("headers", [])}
    name, address = parseaddr(_decode_header_value(headers.get("from", "")))
    text = html = ""
    attachments: list[Attachment] = []

    def walk(part: dict[str, Any]) -> None:
        nonlocal text, html
        mime = part.get("mimeType", "")
        filename = part.get("filename") or ""
        body = part.get("body", {})
        part_headers = {h["name"].lower(): h["value"] for h in part.get("headers", []) or []}
        content_id = part_headers.get("content-id", "").strip().strip("<>").strip()
        has_data = bool(body.get("attachmentId") or body.get("data"))
        if not filename and mime.startswith("image/") and has_data:
            # an inline image some clients send without a name: still a file (D15)
            filename = f"image-{len(attachments) + 1}.{mime.partition('/')[2] or 'png'}"
        if filename:
            if body.get("attachmentId"):
                data = fetch_attachment(message["id"], body["attachmentId"])
            else:
                data = _b64(body.get("data", ""))
            disposition = part_headers.get("content-disposition", "").split(";")[0].strip().lower()
            attachments.append(
                Attachment(
                    filename=filename,
                    mime=mime,
                    data=data,
                    content_id=content_id,
                    disposition=disposition,
                )
            )
        elif mime == "text/plain" and not text:
            text = _text(part)
        elif mime == "text/html" and not html:
            html = _text(part)
        for child in part.get("parts", []) or []:
            walk(child)

    walk(payload)
    received = datetime.fromtimestamp(int(message.get("internalDate", "0")) / 1000, tz=clock.TZ)
    return GmailMessage(
        id=message["id"],
        thread_id=message.get("threadId", ""),
        subject=_decode_header_value(headers.get("subject", "")),
        sender_name=name,
        sender_email=address.lower(),
        received_at=received,
        body_text=text,
        body_html=html,
        attachments=attachments,
        rfc_message_id=headers.get("message-id", ""),
        references=headers.get("references", ""),
        automatic=is_automatic(headers, address.lower()),
    )


def build_mime(
    email: OutgoingEmail,
    sender: str,
    sender_name: str,
    in_reply_to: str = "",
    references: str = "",
) -> str:
    """Base64url `raw` for messages.send: plain text plus an HTML alternative."""
    message = EmailMessage()
    message["From"] = formataddr((sender_name, sender))
    message["To"] = ", ".join(email.to)
    if email.cc:
        message["Cc"] = ", ".join(email.cc)
    message["Subject"] = email.subject
    if in_reply_to:
        message["In-Reply-To"] = in_reply_to
        message["References"] = f"{references} {in_reply_to}".strip()
    message.set_content(email.text)
    message.add_alternative(email.html, subtype="html")
    for attachment in email.attachments:
        maintype, _, subtype = (attachment.mime or "application/octet-stream").partition("/")
        message.add_attachment(
            attachment.data,
            maintype=maintype or "application",
            subtype=subtype or "octet-stream",
            filename=attachment.filename,
        )
    return base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")


# --- Real client -------------------------------------------------------------------------------


def _sent(response: Any) -> SentMail | None:
    if not isinstance(response, dict):
        return None
    return SentMail(id=str(response.get("id", "")), thread_id=str(response.get("threadId", "")))


class GoogleGmailClient:
    """Gmail API v1 as the bot mailbox ("me"), one client per thread."""

    def __init__(self, credentials: Any):
        self._credentials = credentials
        self._local = threading.local()
        self._label_ids: dict[str, str] = {}
        self._address: str | None = None

    @classmethod
    def from_settings(cls, settings: Settings) -> GoogleGmailClient:
        """GMAIL_REFRESH_TOKEN and the OAuth client JSON, both injected from Secret Manager."""
        from google.oauth2.credentials import Credentials

        client = settings.oauth_client()
        credentials = Credentials(
            token=None,
            refresh_token=settings.gmail_refresh_token.get_secret_value().strip(),
            client_id=client["client_id"],
            client_secret=client["client_secret"],
            token_uri=client.get("token_uri", "https://oauth2.googleapis.com/token"),
            scopes=list(SCOPES),
        )
        return cls(credentials)

    def _users(self) -> Any:
        if not hasattr(self._local, "service"):
            from googleapiclient.discovery import build

            self._local.service = build(
                "gmail", "v1", credentials=self._credentials, cache_discovery=False
            )
        return self._local.service.users()

    def _execute(self, request: Any) -> Any:
        from google.auth.exceptions import RefreshError

        try:
            return request.execute()
        except RefreshError as error:
            # Google's reason code (e.g. "invalid_grant", "unauthorized_client"); never a token.
            reason = str(error.args[0] if error.args else error).split(":")[0][:60]
            raise GmailAuthError(f"RefreshError: {reason}") from None

    def _label_id(self, name: str, create: bool) -> str | None:
        if name in (UNREAD, INBOX):
            return name
        if name not in self._label_ids:
            labels = self._execute(self._users().labels().list(userId="me")).get("labels", [])
            self._label_ids.update({label["name"]: label["id"] for label in labels})
        if name not in self._label_ids and create:
            created = self._execute(self._users().labels().create(userId="me", body={"name": name}))
            self._label_ids[name] = created["id"]
        return self._label_ids.get(name)

    def address(self) -> str:
        if self._address is None:
            profile = self._execute(self._users().getProfile(userId="me"))
            self._address = profile["emailAddress"].lower()
        return self._address

    def unread_inbox(self, limit: int) -> list[str]:
        response = self._execute(
            self._users().messages().list(userId="me", labelIds=[INBOX, UNREAD], maxResults=limit)
        )
        return [item["id"] for item in reversed(response.get("messages", []))]

    def get_message(self, message_id: str) -> GmailMessage:
        full = self._execute(
            self._users().messages().get(userId="me", id=message_id, format="full")
        )
        return parse_message(full, self._attachment)

    def _attachment(self, message_id: str, attachment_id: str) -> bytes:
        response = self._execute(
            self._users()
            .messages()
            .attachments()
            .get(userId="me", messageId=message_id, id=attachment_id)
        )
        return _b64(response["data"])

    def logged_message_ids(self, thread_id: str) -> list[str]:
        logged = self._label_id(LOGGED_LABEL, create=False)
        if logged is None:
            return []
        thread = self._execute(
            self._users().threads().get(userId="me", id=thread_id, format="minimal")
        )
        return [m["id"] for m in thread.get("messages", []) if logged in m.get("labelIds", [])]

    def modify(self, message_id: str, add: list[str], remove: list[str]) -> None:
        body = {
            "addLabelIds": [self._label_id(name, create=True) for name in add],
            "removeLabelIds": [i for i in (self._label_id(n, create=False) for n in remove) if i],
        }
        self._execute(self._users().messages().modify(userId="me", id=message_id, body=body))

    def reply(
        self, original: GmailMessage, email: OutgoingEmail, sender_name: str
    ) -> SentMail | None:
        raw = build_mime(
            email, self.address(), sender_name, original.rfc_message_id, original.references
        )
        body = {"raw": raw, "threadId": original.thread_id}
        return _sent(self._execute(self._users().messages().send(userId="me", body=body)))

    def send(self, email: OutgoingEmail, sender_name: str) -> SentMail | None:
        raw = build_mime(email, self.address(), sender_name)
        return _sent(self._execute(self._users().messages().send(userId="me", body={"raw": raw})))

    def store_files(self, task_id: str, attachments: list[Attachment]) -> None:
        if not attachments:
            return
        names = ", ".join(a.filename for a in attachments)
        email = OutgoingEmail(
            to=[self.address()],
            subject=f"{FILES_SUBJECT} {task_id}",
            text=f"Files kept for {task_id}: {names}",
            html=f"<p>Files kept for {task_id}.</p>",
            attachments=attachments,
        )
        raw = build_mime(email, self.address(), "GRC tracker")
        label = self._label_id(FILES_LABEL, create=True)
        self._execute(
            self._users().messages().insert(userId="me", body={"raw": raw, "labelIds": [label]})
        )

    def watch(self, topic: str) -> datetime | None:
        body = {"topicName": topic, "labelIds": [INBOX], "labelFilterBehavior": "include"}
        response = self._execute(self._users().watch(userId="me", body=body))
        expiration = response.get("expiration")
        if not expiration:
            return None
        return datetime.fromtimestamp(int(expiration) / 1000, tz=clock.TZ)

    def task_files(self, task_id: str, source_id: str = "") -> list[Attachment]:
        query = f'subject:"{task_id}" has:attachment'
        found = self._execute(
            self._users()
            .messages()
            .list(userId="me", q=query, maxResults=50, includeSpamTrash=False)
        ).get("messages", [])
        ids = [source_id] if source_id and not source_id.startswith(("wamid", "Recurring")) else []
        ids += [item["id"] for item in found if item["id"] not in ids]
        files: list[Attachment] = []
        seen: set[tuple[str, int]] = set()
        for message_id in ids:
            try:
                message = self.get_message(message_id)
            except GmailAuthError:
                raise
            except Exception as error:  # e.g. the original was deleted by hand
                logger.warning("task_file_missing", extra={"error_type": type(error).__name__})
                continue
            for attachment in _real_files(message):  # not a signature logo (section 33)
                key = (attachment.filename, attachment.size)
                if key not in seen:
                    seen.add(key)
                    files.append(attachment)
        return files


# --- The /jobs/gmail run -----------------------------------------------------------------------


class InboxRun(BaseModel):
    messages: int = 0
    created: int = 0
    duplicates: int = 0
    ignored: int = 0
    replies: int = 0
    failed: int = 0
    gave_up: int = 0
    ack_failed: int = 0
    commands: int = 0  # v1.4


def _record_failure(services: Services, key: str, error: Exception) -> int:
    """Count a failure in `_failures`; returns the new count (best effort)."""
    previous = services.store.failures().get(key)
    count = (previous.count if previous else 0) + 1
    try:
        services.store.upsert_failure(
            FailureRow(key=key, count=count, last_error=type(error).__name__, last_at=clock.now())
        )
    except Exception as write_error:
        logger.error("failure_count_not_saved", extra={"error_type": type(write_error).__name__})
    return count


def _unsent(store: Any, message: GmailMessage, error: Exception) -> None:
    """An answer that could not be sent is never a silent drop (C20): `_failures` row
    `reply:<message id>` with the error type, for the alert and for a person to follow up."""
    logger.error("command_reply_failed", extra={"error_type": type(error).__name__})
    try:
        row = FailureRow(
            key=f"reply:{message.id}", count=1, last_error=type(error).__name__, last_at=clock.now()
        )
        store.upsert_failure(row)
    except Exception as write_error:
        logger.error("failure_count_not_saved", extra={"error_type": type(write_error).__name__})


def _modify(gmail: GmailClient, message_id: str, add: list[str], remove: list[str]) -> None:
    """Label change that never stops the run; a failure is retried by the next run."""
    try:
        gmail.modify(message_id, add, remove)
    except GmailAuthError:
        raise
    except Exception as error:
        logger.error("label_change_failed", extra={"error_type": type(error).__name__})


def _note_reply(services: Services, message: GmailMessage, logged_ids: list[str]) -> None:
    """Add a reply's text to the Notes of the task its thread produced."""
    task = next((t for t in (services.store.task_by_source_id(i) for i in logged_ids) if t), None)
    if task is not None:
        _note_task(services, message, task)


_ACK_WORDS = frozenset({
    "ok", "oke", "okay", "okey", "okk", "thanks", "thank", "you", "thx", "ty", "tq", "noted",
    "terima", "kasih", "makasih", "trims", "sip", "siap", "baik", "received", "diterima", "pak",
    "bu", "all", "ya", "well", "much", "very", "a", "lot", "dear", "team",
})  # fmt: skip


def is_acknowledgement(text: str) -> bool:
    """ "ok thanks", "Noted.", "terima kasih pak": nothing to do and nothing to answer (C1)."""
    first = next((line for line in (text or "").splitlines() if line.strip()), "")
    words = re.findall(r"[a-z]+", first.lower())
    return bool(words) and len(words) <= 6 and all(w in _ACK_WORDS for w in words)


NO_TASK_HINT = (
    "I can't find the task for this thread, so nothing changed. Include the task ID "
    "(e.g. G-0012) in your reply, or reply with one line such as: status G-0012"
)


def task_hint(task_id: str) -> str:
    """The answer to a message about a task that neither the AI nor the rules understood."""
    return "\n".join([
        f"I couldn't tell what to change on {task_id}, so nothing changed (your message is in "
        "its notes). Reply with one line, for example:",
        f"  review {task_id}   (attach the file)",
        f"  {task_id} 70   (progress)",
        f"  blocked {task_id} waiting for finance data",
        f"  submitted {task_id} via email today 15:00",
        f"  status {task_id}",
    ])  # fmt: skip


def _already_applied(services: Services, message_id: str) -> bool:
    from app import progress

    try:
        return progress.already_processed(services.store, message_id)
    except Exception:  # an unreadable ProgressLog must not stop the run; handle the message
        return False


def _offer_review(
    gmail: GmailClient,
    services: Services,
    message: GmailMessage,
    person: Any,
    task: Task,
    intake: bool,
) -> bool:
    """A file from the task's Doer or Owner that the words did not explain (C4): "I read this as:
    send it for review", shown before → after with the reviewer and saved on YES."""
    from app.commands import Command
    from app.lifecycle import REVIEWABLE

    names = {task.doer.strip().casefold(), task.owner.strip().casefold()} - {""}
    if not _real_files(message) or task.status not in REVIEWABLE:
        return False
    if person.name.casefold() not in names:
        return False
    meant = "I read this as: send it for review with the attached file."
    _propose_by_email(gmail, services.store, message, person, Command("review", task.id),
                      intake=intake, extra=meant)  # fmt: skip
    logger.info("review_offered", extra={"task_id": task.id})
    return True


def _hint_or_note(
    gmail: GmailClient, services: Services, message: GmailMessage, task: Task, label: str
) -> None:
    """A message in a task's thread that was not understood (C1): its text goes to the task's
    Notes; a Staff member gets a hint naming the task, unless it only says thanks. Someone
    outside the team gets no automatic answer."""
    person = _staff_sender(services.store, message)
    if person is not None and _offer_review(gmail, services, message, person, task, False):
        _modify(gmail, message.id, [COMMAND_LABEL], [UNREAD, INBOX])
        return
    _note_task(services, message, task)
    text = strip_noise(message.body_text) or message.body_text
    if person is not None and not is_acknowledgement(text):
        _thread_reply(gmail, services.store, message, task_hint(task.id), person.name, task.id,
                      "reply")  # fmt: skip
        logger.info("task_hint", extra={"task_id": task.id})
    _modify(gmail, message.id, [label], [UNREAD, INBOX])


_CONTACT_LINE = re.compile(r"^\s*(?:[PTME]|Tel|Phone|HP|Mobile|Email)\s*[:.]?\s*[+(\d]", re.I)


def without_signature(text: str, names: set[str]) -> str:
    """The text above the sender's signature (M2): it ends at "--", at a line that is just the
    sender's own name, or at a contact line ("P +852 …", "Tel: …"), so Notes never hold a
    phone number from a signature."""
    wanted = {n.strip().casefold() for n in names if n and n.strip()}
    kept: list[str] = []
    for line in (text or "").splitlines():
        plain = line.strip()
        if plain in ("--", "-- ") or plain.casefold() in wanted or _CONTACT_LINE.match(plain):
            break
        kept.append(line)
    return "\n".join(kept).strip()


def _note_task(services: Services, message: GmailMessage, task: Task) -> None:
    """Add a message's text to a task's Notes, with an AuditLog row."""
    # Light clean only: drop the quoted chain but keep short replies such as "Terima kasih, noted".
    staff = _staff_sender(services.store, message)
    names = {message.sender_name, staff.name if staff else ""}
    words = without_signature(strip_noise(message.body_text), names)
    text = " ".join(words.split()) or "(no text)"
    if len(text) > REPLY_NOTE_CHARS:
        text = text[: REPLY_NOTE_CHARS - 1] + "…"
    line = f"Reply from {message.sender_email} on {message.received_at:%d %b %Y %H:%M}: {text}"
    notes = f"{task.notes}\n{line}" if task.notes else line
    services.store.update_task(task.id, {"Notes": notes})
    try:
        services.store.append_audit(
            [
                AuditEntry(
                    timestamp=clock.now(),
                    user=SERVICE_USER,
                    task_id=task.id,
                    action="Reply noted",
                    field="Notes",
                    reason="Email reply in the task's thread",
                )
            ]
        )
    except Exception as error:
        logger.error(
            "audit_write_failed", extra={"task_id": task.id, "error_type": type(error).__name__}
        )


REMINDER_HELP = (
    "To update a task, reply with the first line:\n"
    "  progress G-0012 50\n"
    "  review G-0012 (attach the file for review)\n"
    "  done G-0012 (attach the proof)\n"
    "  tugas (your open tasks)"
)


def _staff_sender(store: Any, message: GmailMessage) -> Any:
    return next((p for p in store.staff() if p.has_email(message.sender_email)), None)


def _real_files(message: GmailMessage) -> list[Attachment]:
    """Attachments that are files: everything except a signature logo (DESIGN section 33).
    An image is dropped only when clearly a logo; any doubt keeps it."""
    found = signature_logos(
        message.attachments,
        message.body_html,
        message.subject,
        message.body_text,
        message.sender_name,
    )
    logos = {id(a) for a in found}
    return [a for a in message.attachments if a.data and id(a) not in logos]


def _thread_reply(
    gmail: GmailClient,
    store: Any,
    message: GmailMessage,
    text: str,
    person: str,
    task_id: str,
    kind: str,
    attachments: list[Attachment] | None = None,
) -> None:
    subject = (
        message.subject if message.subject.lower().startswith("re:") else (f"Re: {message.subject}")
    )
    reply = OutgoingEmail(
        to=[message.sender_email],
        subject=subject,
        text=text,
        html=f"<pre>{html_escape(text)}</pre>",
    )
    try:
        sent = gmail.reply(
            message, with_files(reply, attachments or []), store.config().sender_name
        )
        if sent is not None:
            outbox.record(store, "Email", sent.id, person, [task_id], kind, sent.thread_id)
    except GmailAuthError:
        raise
    except Exception as error:
        _unsent(store, message, error)


def _command_files(
    gmail: GmailClient, store: Any, person: Any, message: GmailMessage, command: Any
) -> list[Attachment]:
    """The files a command is sent with: the message's own, or for `review G-xxxx` typed with no
    file, the file of that person's question that expired ("reply review G-xxxx to send the same
    file again")."""
    files = _real_files(message)
    if command.name == "review" and not files and command.task_id:
        from app import replies

        earlier = replies.expired_review(store, person.name, command.task_id, clock.now())
        if earlier is not None:
            try:
                files = _real_files(gmail.get_message(earlier.email_id))
            except GmailAuthError:
                raise
            except Exception as error:
                logger.error("expired_file_missing", extra={"error_type": type(error).__name__})
    return files


def _propose_by_email(
    gmail: GmailClient,
    store: Any,
    message: GmailMessage,
    person: Any,
    command: Any,
    intake: bool = False,
    extra: str = "",
) -> None:
    """A typed change waits for YES (DESIGN section 22, decision 2): nothing is written now.
    `intake`: the message was a new email, not a reply (section 24); NO then logs it."""
    from app import replies

    files = _real_files(message)
    email_id = message.id if files else ""
    now = clock.now()
    if command.name == "review" and not files and command.task_id:
        # "reply review G-xxxx to send the same file again" after the question expired
        earlier = replies.expired_review(store, person.name, command.task_id, now)
        if earlier is not None:
            try:
                files = _real_files(gmail.get_message(earlier.email_id))
                email_id = earlier.email_id if files else ""
            except GmailAuthError:
                raise
            except Exception as error:
                logger.error("expired_file_missing", extra={"error_type": type(error).__name__})
    intake = intake and store.config().sender_allowed(message.sender_email)  # D16
    task = next((t for t in store.tasks() if t.id == command.task_id), None)
    if task is not None:  # C13/C14: a change that would be refused is answered now, no preview
        from app.lifecycle import refusal

        problem = refusal(command, task, person, store.staff(), clock.today())
        if problem:
            _thread_reply(gmail, store, message, problem, person.name, task.id, "reply")
            return
    pending = replies.Pending(command.name, command.task_id, command.value, message.id,
                              email_id=email_id, intake=intake, thread_id=message.thread_id,
                              before=replies.snapshot(task))  # fmt: skip
    reviewer = ""
    if command.name == "review" and task is not None:
        from app.route import default_reviewer

        found = default_reviewer(task.reviewer, task.doer, store.staff())
        reviewer = found.name if found is not None else ""
    summary = replies.describe(command, task, [f.filename for f in files], reviewer)
    from app.lifecycle import accepts_first

    if accepts_first(command, task, person.name):  # C11: the YES also accepts the task
        assert task is not None
        summary += f"\nYour YES also accepts {task.id} (Status {task.status} → In Progress)."
    if replies.propose(store, person.name, "Email", pending, now):
        until = replies.confirm_expiry(now, store.config())
        cancel = (
            "Reply NO if this is a new request instead: it is then logged as one."
            if intake
            else "Reply NO to cancel."
        )
        summary = summary.replace("\n", "\n  ")
        note = f"{extra}\n\n" if extra else ""
        text = (f"Reply YES to confirm (nothing has changed yet):\n  {summary}\n\n"
                f"{note}{cancel} This waits until {until:%a %d %b %H:%M}.")  # fmt: skip
    else:
        text = "I can't hold this for your confirmation (the sheet has no _conversations tab "
        text += "yet). Nothing changed; ask the manager to run installServiceTabs()."
    _thread_reply(gmail, store, message, text, person.name, command.task_id or "", "confirm")


def _question_open_here(store: Any, person: Any, message: GmailMessage) -> bool:
    """This person has a change waiting for YES that was asked in this thread."""
    from app import replies

    now = clock.now()
    return replies.pending_confirm(store, person.name, "Email", now, message.thread_id) is not None


def _acceptance_reply(
    gmail: GmailClient, services: Services, message: GmailMessage, sheet_url: str
) -> bool:
    """YES / NO in the thread of a "please accept" email (DESIGN section 23). False: not such a
    reply, or not a yes/no (then it is handled as any other reply)."""
    from app import acceptance
    from app.commands import Command
    from app.lifecycle import CommandContext, run_command

    store = services.store
    task_id = acceptance.thread_task(store, message.thread_id)
    person = _staff_sender(store, message) if task_id else None
    if person is None:
        return False
    task = next((t for t in store.tasks() if t.id == task_id), None)
    if task is None or not acceptance.pending(task):
        return False
    if _question_open_here(store, person, message):
        return False  # a YES to the update shown in this thread, which also accepts (C11)
    answer = acceptance.answer_in(strip_noise(message.body_text) or message.body_text)
    is_doer = person.name.casefold() == task.doer.strip().casefold()
    if answer is None and is_doer and _understood_email(gmail, services, message, person,
                                                        task_id, sheet_url):  # fmt: skip
        return True  # an update ("70%", "review" + file): its YES also accepts the task (C11)
    if answer is None and is_doer:
        hint = (f"I couldn't tell if that is a yes or a no. Reply YES to accept {task_id}, or "
                "NO and the reason if you cannot take it.")  # fmt: skip
        _thread_reply(gmail, store, message, hint, person.name, task_id or "", "reply")
        _modify(gmail, message.id, [REPLY_LABEL], [UNREAD, INBOX])
        return True
    if answer is None:
        return False
    name, reason = answer
    result = run_command(
        Command(name, task_id, reason),  # type: ignore[arg-type]
        CommandContext(store=store, gmail=gmail, actor=person, channel="Email",
                       sheet_url=sheet_url, context_task_id=task_id, message_id=message.id),
    )  # fmt: skip
    _thread_reply(gmail, store, message, result.reply, person.name, task_id or "", "command")
    _modify(gmail, message.id, [COMMAND_LABEL], [UNREAD, INBOX])
    logger.info("acceptance_answer", extra={"task_id": task_id, "kind": name})
    return True


def _email_confirmation(
    gmail: GmailClient, services: Services, message: GmailMessage, sheet_url: str
) -> bool:
    """YES or NO to the change this person was asked to confirm. False: no open question, or
    the message is something else (the question is then dropped and the message handled)."""
    from app import replies
    from app.lifecycle import CommandContext, run_command

    store = services.store
    person = _staff_sender(store, message)
    first = next((line for line in strip_noise(message.body_text).splitlines() if line.strip()), "")
    if person is None:  # outside Staff: only "Is this a new request? Reply NEW"
        return _outsider_new(gmail, services, message, first)
    convo = replies.pending_confirm(store, person.name, "Email", clock.now(), message.thread_id)
    if convo is None:  # nothing asked in this thread (C17: other threads keep their own)
        return _late_answer(gmail, services, message, person, first) or _stray_answer(
            gmail, services, message, person, first
        )
    pending = replies.Pending.load(convo.value)
    if pending.message_id == message.id:
        # C19: this very message asked the question and was read again (its label change had
        # failed). Its preview is already out: label it, do not drop the question or ask twice.
        _modify(gmail, message.id, [COMMAND_LABEL], [UNREAD, INBOX])
        return True
    if pending.thread_id and message.thread_id != pending.thread_id:
        return False  # an answer counts only in the thread that asked (a forged sender: QA6-C1)
    if pending.name == NEW_REQUEST_PENDING:  # "reply NEW and it is logged as one" (C3)
        if NEW_REQUEST.match(first):
            result = _log_request(gmail, services, gmail.get_message(pending.message_id))
            answer = (f"Logged your email as a new request: {result.task_id}." if result
                      else request_refusal(store.config()))  # fmt: skip
        elif replies.is_no(first):
            answer = "OK, nothing was logged."
        else:
            replies.drop_confirm(store, person.name, message.thread_id)
            return False
        replies.drop_confirm(store, person.name, message.thread_id)
        _thread_reply(gmail, store, message, answer, person.name, "", "command")
        _modify(gmail, message.id, [COMMAND_LABEL], [UNREAD, INBOX])
        return True
    if not (replies.is_no(first) or replies.is_yes(first)):
        replies.drop_confirm(store, person.name, message.thread_id)  # anything else drops it
        return False
    # The question is dropped only once its answer has been acted on, so a failure here is
    # retried with the question still open (D15, QA-B4).
    if replies.is_no(first) and pending.intake:
        original = gmail.get_message(pending.message_id)
        result = _log_request(gmail, services, original)
        text = f"Nothing changed on {pending.task_id}. " + (
            f"Logged your email as a new request: {result.task_id}."
            if result
            else request_refusal(store.config())
        )
        _thread_reply(gmail, store, message, text, person.name,
                      (result.task_id if result else "") or "", "command")  # fmt: skip
    elif replies.is_no(first):
        _thread_reply(gmail, store, message, "Cancelled. Nothing changed.", person.name,
                      pending.task_id or "", "command")  # fmt: skip
    elif replies.is_yes(first) and (
        moved := replies.changed_since(
            pending, next((t for t in store.tasks() if t.id == pending.task_id), None)
        )
    ):  # the task changed after the question: a late YES never overwrites it (section 32)
        _thread_reply(gmail, store, message,
                      f"{pending.task_id} changed after you were asked ({moved}), so nothing "
                      "was saved. Send it again if you still want it.",
                      person.name, pending.task_id or "", "command")  # fmt: skip
        if pending.intake:
            _modify(gmail, pending.message_id, [], [INBOX])
        logger.info("stale_yes", extra={"task_id": pending.task_id})
    elif replies.is_yes(first):
        files: list[Attachment] = []
        if pending.email_id:
            try:
                files = _real_files(gmail.get_message(pending.email_id))
            except GmailAuthError:
                raise
            except Exception as error:
                logger.error("confirm_files_failed", extra={"error_type": type(error).__name__})
        result = run_command(
            pending.command(),
            CommandContext(
                store=store,
                gmail=gmail,
                actor=person,
                channel="Email",
                sheet_url=sheet_url,
                files=files,
                context_task_id=pending.task_id,
                message_id=f"{pending.message_id} {message.id}".strip(),
            ),
        )  # fmt: skip  (both ids, as on WhatsApp (QA-B7): a YES read twice is caught too)
        _thread_reply(gmail, store, message, result.reply, person.name, result.task_id or "",
                      "command", result.attachments)  # fmt: skip
        if pending.intake:  # the new email that asked for it was left in the inbox
            _modify(gmail, pending.message_id, [], [INBOX])
        logger.info(
            "email_confirmed", extra={"kind": pending.name, "n_changed": int(result.changed)}
        )
    replies.drop_confirm(store, person.name, message.thread_id)
    _modify(gmail, message.id, [COMMAND_LABEL], [UNREAD, INBOX])
    return True


def _outsider_new(
    gmail: GmailClient, services: Services, message: GmailMessage, first: str
) -> bool:
    """An allowed sender outside Staff answers "Is this a new request? Reply NEW"."""
    from app import replies

    store = services.store
    key = message.sender_email
    convo = replies.pending_confirm(store, key, "Email", clock.now(), message.thread_id)
    if convo is None or replies.Pending.load(convo.value).name != NEW_REQUEST_PENDING:
        return False
    pending = replies.Pending.load(convo.value)
    if NEW_REQUEST.match(first):
        result = _log_request(gmail, services, gmail.get_message(pending.message_id))
        answer = (f"Logged your email as a new request: {result.task_id}." if result
                  else request_refusal(store.config()))  # fmt: skip
    elif replies.is_no(first):
        answer = "OK, nothing was logged."
    else:
        return False
    replies.drop_confirm(store, key, message.thread_id)
    _thread_reply(gmail, store, message, answer, key, "", "command")
    _modify(gmail, message.id, [COMMAND_LABEL], [UNREAD, INBOX])
    return True


def _late_answer(
    gmail: GmailClient, services: Services, message: GmailMessage, person: Any, first: str
) -> bool:
    """YES / NO to a question that expired (QA-B2): always the same clear answer, for a day after
    it expired (the question is kept, so a second late YES gets it too). A review keeps its file:
    "review G-xxxx" sends the same file again. A late NO to a new email read as an update still
    logs that email as a request (D15)."""
    from app import replies

    store = services.store
    old = replies.expired_confirm(store, person.name, "Email", clock.now(), message.thread_id)
    if old is None or not (replies.is_yes(first) or replies.is_no(first)):
        return False
    pending = replies.Pending.load(old.value)
    task = pending.task_id or "it"
    if replies.is_no(first) and pending.intake:
        result = _log_request(gmail, services, gmail.get_message(pending.message_id))
        text = f"Nothing changed on {pending.task_id}. "
        text += (f"Logged your email as a new request: {result.task_id}." if result
                 else request_refusal(store.config()))  # fmt: skip
        replies.drop_confirm(store, person.name, message.thread_id)
    else:
        text = (f"That question expired ({old.expires_at:%a %d %b %H:%M}), so nothing changed on "
                f"{task}. Send it again if you still want it.")  # fmt: skip
        if pending.name == "review" and pending.email_id and pending.task_id:
            text += f" Reply review {pending.task_id} to send the same file again."
        if pending.intake:
            _modify(gmail, pending.message_id, [], [INBOX])
    _thread_reply(gmail, store, message, text, person.name, pending.task_id or "", "command")
    _modify(gmail, message.id, [COMMAND_LABEL], [UNREAD, INBOX])
    logger.info("email_confirm_late", extra={"kind": pending.name})
    return True


_NOT_AN_ANSWER = frozenset({"ok", "oke", "okay", "okey"})  # alone, "ok" only acknowledges


def _stray_answer(
    gmail: GmailClient, services: Services, message: GmailMessage, person: Any, first: str
) -> bool:
    """A YES or NO with no question open in its thread (C18): never a new task and never
    silent. It says so, and names the questions still open in other threads. False: not a
    plain YES / NO ("ok thanks" is an acknowledgement, handled as one)."""
    from app import replies

    words = re.findall(r"[a-z]+", first.lower())
    if not words or words[0] in _NOT_AN_ANSWER:
        return False
    if not (replies.is_yes(first) or replies.is_no(first)):
        return False
    store = services.store
    waiting = replies.open_confirms(store, person.name, "Email", clock.now())
    ids = list(dict.fromkeys(r.task_id for r in waiting if r.task_id and r.task_id != "-"))
    text = "Nothing is waiting for your YES or NO in this email, so nothing changed."
    if ids:
        text += (f" Still waiting for your YES: {', '.join(ids)}. Reply YES to the email where "
                 "I asked.")  # fmt: skip
    _thread_reply(gmail, store, message, text, person.name, ids[0] if ids else "", "command")
    _modify(gmail, message.id, [COMMAND_LABEL], [UNREAD, INBOX])
    logger.info("stray_answer", extra={"waiting": len(ids)})
    return True


ASK_BY_EMAIL = {
    "blocked_reason": (
        "What is blocking {task}? Reply, for example: blocked {task} waiting for finance data"
    ),
    "extension_date": "Which new date for {task}? Reply: extend {task} 20 Nov",
    "done_proof": "Attach the proof and reply: done {task}",
    "review_file": "Which file should the reviewer check? Reply with the file attached, e.g. "
    "review {task}. Nothing was sent yet. (If the reviewer already has it, reply review {task} "
    "without a file.)",
    "submit_how": "How and when was {task} submitted? Reply: submitted {task} hardcopy to OJK "
    "today 15:30 (or by email, WhatsApp, portal)",
}


def _outbox_reply(
    gmail: GmailClient, services: Services, message: GmailMessage, sheet_url: str = ""
) -> bool:
    """A reply in a thread the bot started (reminder, notice): read by the AI first, the rules
    as fallback (DESIGN section 22, part C); a change waits for YES. Nothing understood: added
    to the Notes of its one task, or answered with how to update. False: not such a thread."""

    store = services.store
    if not outbox.by_thread(store, message.thread_id):
        return False
    task_id = outbox.thread_task(store, message.thread_id)
    person = _staff_sender(store, message)
    kind = next((row.kind for row in outbox.by_thread(store, message.thread_id)), "")
    if person is not None and _understood_email(gmail, services, message, person, task_id,
                                                sheet_url, thread_kind=kind):  # fmt: skip
        return True
    task = next((t for t in store.tasks() if t.id == task_id), None) if task_id else None
    if task is not None:  # never silent (C1)
        _hint_or_note(gmail, services, message, task, REPLY_LABEL)
        return True
    _modify(gmail, message.id, [REPLY_LABEL], [UNREAD, INBOX])
    # C10: a thread that names several tasks gets their names, not the example task of the help
    answer = REMINDER_HELP
    if person is not None:
        answer = which_task(person, store.tasks(), clock.today())
    _thread_reply(gmail, store, message, answer, person.name if person else "",
                  task_id or "", "reply")  # fmt: skip
    return True


def _understood_email(
    gmail: GmailClient,
    services: Services,
    message: GmailMessage,
    person: Any,
    task_id: str | None,
    sheet_url: str,
    new_email: bool = False,
    thread_kind: str = "",
    seen: list[Any] | None = None,
) -> bool:
    """Read a Staff member's email as an update (AI first, rules as fallback, section 22 C) and
    act on it: a change waits for YES, a read is answered at once. False: nothing understood,
    or (for a new email, section 24) not clearly about one of the tasks, so it stays intake."""
    from app import replies
    from app.lifecycle import CommandContext, run_command
    from app.wa_ui import my_tasks

    store = services.store
    text = strip_noise(message.body_text) or message.body_text
    all_tasks = [t for t in store.tasks() if t.id]
    staff = store.staff()
    mine = my_tasks(person, all_tasks, staff)
    config = store.config()
    today = clock.today()
    understood = replies.understand(
        text, person, mine, task_id, services.ai, config.ai_provider != "Off",
        config.mask_emails_for_ai, today, has_files=bool(_real_files(message)),
        thread_kind=thread_kind,
    )  # fmt: skip
    if understood.ai_error:  # C5: counted for the Manager's 10:15 summary
        from app import ai_health

        ai_health.record(store, understood.ai_error)
    if seen is not None:
        seen.append(understood)
    kind, command = understood.kind, understood.command
    if kind in ("nothing", "request"):
        return False
    if new_email and task_id is None:
        # no task ID typed: only the AI's reading counts; a change or a question about one task
        # must name one of the person's own tasks; "my tasks?", "which one?" and "help" are
        # questions about their tasks, never requests
        if understood.via != "ai":
            return False
        if kind in ("change", "ask", "question"):
            if understood.guessed or understood.task_id not in {t.id for t in mine}:
                return False
        elif kind not in ("list", "help"):
            return False  # "pick" (which task?) is answered by _question_email, with NEW
    keep = [] if new_email else [INBOX]  # a new email stays in the inbox until YES / NO
    if (
        kind == "now"
        and new_email
        and command is not None
        and command.name != "undo"
        and replies.needs_confirmation(command)
        and not replies.only_the_command(strip_noise(message.body_text))
    ):
        # a NEW email whose first line is a command but says more may be a request (D15): it
        # keeps the YES / NO step, and NO logs it
        kind = "change"
    if kind == "change" and command is not None and replies.needs_confirmation(command):
        _propose_by_email(gmail, store, message, person, command, intake=new_email)
        _modify(gmail, message.id, [COMMAND_LABEL], [UNREAD, *keep])
        logger.info("email_update_proposed", extra={"kind": command.name, "new": new_email})
        return True
    if kind in ("change", "now") and command is not None:
        result = run_command(command, CommandContext(
            store=store, gmail=gmail, actor=person, channel="Email", sheet_url=sheet_url,
            files=_command_files(gmail, store, person, message, command),
            context_task_id=command.task_id or task_id, message_id=message.id,
            at_once=kind == "now" and replies.needs_confirmation(command)))  # fmt: skip
        _thread_reply(gmail, store, message, result.reply, person.name,
                      result.task_id or "", "command", result.attachments)  # fmt: skip
        _modify(gmail, message.id, [COMMAND_LABEL], [UNREAD, INBOX])
        return True
    answer = ""
    if kind == "question":
        task = next((t for t in all_tasks if t.id == understood.task_id), None)
        answer = replies.answer(task, staff, today)
    elif kind == "list":
        from app.lifecycle import task_overview

        answer = task_overview(person, all_tasks, today)
    elif kind == "pick":
        answer = which_task(person, all_tasks, today)
    elif kind == "ask":
        answer = ASK_BY_EMAIL.get(understood.step, REMINDER_HELP).format(
            task=understood.task_id or "G-0012"
        )
    elif kind == "help":
        from app.lifecycle import task_overview

        answer = REMINDER_HELP + "\n\n" + task_overview(person, all_tasks, today)
    if not answer:
        return False
    _thread_reply(gmail, store, message, answer, person.name, understood.task_id or "",
                  "reply")  # fmt: skip
    _modify(gmail, message.id, [REPLY_LABEL], [UNREAD, INBOX])
    return True


_FORWARD_SUBJECT = re.compile(r"^\s*(?:fwd?|fw|tr|wg)\s*:", re.IGNORECASE)


def _manager_edit(
    gmail: GmailClient, services: Services, message: GmailMessage, logged: list[str]
) -> bool:
    """A Manager's email asking to change cells in Master, Staff or Config (DESIGN section 29):
    the fixed form `edit G-0012 Priority = High`, else the AI's reading. The changes are shown
    before → after and applied on YES. False: not an edit (it is handled as before)."""
    from app import sheet_edit
    from app.commands import Command
    from app.extract.clean import mask_text

    store = services.store
    person = _staff_sender(store, message)
    if person is None or person.role != "Manager" or not _may_be_update(message):
        return False
    text = strip_noise(message.body_text) or message.body_text
    from app.commands import parse_command

    if parse_command(text, has_context=True) is not None:
        return False  # a command, not an edit; never sent to the edit reader (QA6-C9)
    today = clock.today()
    changes = sheet_edit.by_rules(text)
    config = store.config()
    by_ai = False
    if changes is None and config.ai_provider != "Off":
        masked = mask_text(text, mask_emails=config.mask_emails_for_ai)
        reading = sheet_edit.by_ai(services.ai, masked, store, today)
        if reading is not None and reading.is_edit:
            changes, by_ai = reading.changes, True
    if not changes:
        return False
    good, problems = sheet_edit.check(changes, store, today, person.name)
    new_email = not logged and not outbox.by_thread(store, message.thread_id)
    if not good and by_ai and new_email:
        return False  # read by the AI, nothing valid: handled as a request (D15, QA6-C10)
    if not good:
        why = "I could not change that: " + "; ".join(problems) + "."
        _thread_reply(gmail, store, message, why, person.name, "", "reply")
        _modify(gmail, message.id, [REPLY_LABEL], [UNREAD] if new_email else [UNREAD, INBOX])
        return True
    extra = ("Not changed: " + "; ".join(problems)) if problems else ""
    _propose_by_email(gmail, store, message, person,
                      Command("sheet_edit", None, sheet_edit.dump(good)),  # type: ignore[arg-type]
                      intake=new_email and by_ai, extra=extra)  # fmt: skip
    _modify(gmail, message.id, [COMMAND_LABEL], [UNREAD] if new_email else [UNREAD, INBOX])
    logger.info("prompt_edit_proposed", extra={"n_changes": len(good)})
    return True


NEW_REQUEST_PENDING = "new_request"
NEW_REQUEST = re.compile(r"^\W*(?:new|new request|baru|request baru|permintaan baru)\b", re.I)


def _task_of(store: Any, message: GmailMessage) -> tuple[str | None, list[str], bool]:
    """The existing task an email names (C3): `[GRC] G-0008` in the subject (every bot email
    carries it, so a reply whose thread Gmail split still counts), else exactly one existing
    task ID in the subject or the text (quoted mail left out). Returns (task, every existing
    task ID named, whether the subject tag named it)."""
    from app.commands import task_ids_in

    known = {t.id for t in store.tasks() if t.id}
    tagged = _TASK_SUBJECT.search(message.subject or "")
    if tagged and tagged.group(1) in known:
        return tagged.group(1), [tagged.group(1)], True
    text = f"{message.subject or ''}\n{strip_noise(message.body_text) or ''}"
    named = [i for i in task_ids_in(text) if i in known]
    return (named[0] if len(named) == 1 else None), named, False


def _task_message(
    gmail: GmailClient, services: Services, message: GmailMessage, sheet_url: str
) -> bool:
    """An email that names an existing task (C3, DESIGN section 30) is an update to it, never a
    new request: understood, it is handled as any update; not understood, it gets the hint and
    its text goes to the task's Notes. A new email (not a reply to the task) can still be a new
    request: "reply NEW" logs it. False, so it stays a request: it names no existing task; it is
    forwarded or has a PROMPT line and is not a reply to the task's `[GRC]` email; or it is a
    new email from someone outside the team."""
    from app import replies

    store = services.store
    task_id, named, tagged = _task_of(store, message)
    if not named:
        return False
    if not tagged and not _may_be_update(message):
        return False
    person = _staff_sender(store, message)
    task = next((t for t in store.tasks() if t.id == task_id), None) if task_id else None
    if person is None:
        if not tagged or task is None:
            return False  # someone outside the team cannot update a task: a new request
        _note_task(services, message, task)  # outside the team, replying to the task's email
        _modify(gmail, message.id, [REPLY_LABEL], [UNREAD, INBOX])
        return True
    if task is None:
        hint = (f"This email names {', '.join(named)}. Nothing changed. Send one message per "
                f"task, e.g. status {named[0]}, or reply in that task's email thread.")  # fmt: skip
        _thread_reply(gmail, store, message, hint, person.name, "", "reply")
        _modify(gmail, message.id, [REPLY_LABEL], [UNREAD, INBOX])
        return True
    if _understood_email(gmail, services, message, person, task.id, sheet_url,
                         new_email=not tagged):  # fmt: skip
        return True
    if _offer_review(gmail, services, message, person, task, intake=not tagged):
        _modify(gmail, message.id, [COMMAND_LABEL], [UNREAD] if not tagged else [UNREAD, INBOX])
        return True
    _note_task(services, message, task)
    text = task_hint(task.id)
    offer = replies.Pending(NEW_REQUEST_PENDING, None, "", message.id, thread_id=message.thread_id)
    may_request = store.config().sender_allowed(message.sender_email)  # D16
    if not tagged and may_request and replies.propose(store, person.name, "Email", offer,
                                                      clock.now()):  # fmt: skip
        text += "\n\nIf this email is a new request, reply NEW and it is logged as one."
    _thread_reply(gmail, store, message, text, person.name, task.id, "reply")
    _modify(gmail, message.id, [REPLY_LABEL], [UNREAD] if not tagged else [UNREAD, INBOX])
    logger.info("task_message_hint", extra={"task_id": task.id})
    return True


def _may_be_update(message: GmailMessage) -> bool:
    """False for mail that is always a request: forwarded, or with a PROMPT line (s. 24)."""
    from app.extract import prompt as sender_prompt
    from app.extract.clean import looks_forwarded

    if _FORWARD_SUBJECT.match(message.subject or "") or looks_forwarded(message.body_text):
        return False
    found, _ = sender_prompt.split_prompt_lines(message.body_text or "")
    return not found


def _staff_update(
    gmail: GmailClient, services: Services, message: GmailMessage, sheet_url: str
) -> bool:
    """A new email (not a reply) from a Staff member with open tasks, about one of them
    (DESIGN section 24): "G-0012 is at 70%, waiting for finance", or with the AI on, "the
    stress test report is half done". False: a request, so it is logged as before.

    Never read as an update: forwarded mail, a PROMPT line, attachments without a task ID, or
    without a task ID: attachments, a person with no open tasks, or the AI off."""
    from app.commands import task_ids_in
    from app.wa_ui import my_tasks

    store = services.store
    person = _staff_sender(store, message)
    if person is None:
        return False
    if not _may_be_update(message):
        return False
    all_tasks = [t for t in store.tasks() if t.id]
    known = {t.id for t in all_tasks}
    text = f"{message.subject or ''}\n{strip_noise(message.body_text) or ''}"
    named = [i for i in task_ids_in(text) if i in known]
    if len(named) > 1:  # about two tasks, not one (QA-B6): a request, as before
        return False
    task_id = named[0] if named else None
    if task_id is None and (
        _real_files(message)
        or store.config().ai_provider == "Off"
        or not my_tasks(person, all_tasks, store.staff())
    ):
        return _question_email(gmail, services, message, person, None)
    seen: list[Any] = []
    if _understood_email(gmail, services, message, person, task_id, sheet_url, new_email=True,
                         seen=seen):  # fmt: skip
        return True
    return _question_email(gmail, services, message, person, seen[0] if seen else None)


def which_task(person: Any, all_tasks: list[Task], today: Any) -> str:
    from app.lifecycle import task_overview

    return "Which task? Reply with its ID.\n\n" + task_overview(person, all_tasks, today)


def _offer_new_request(gmail: GmailClient, store: Any, message: GmailMessage, key: str,
                       lead: str = "") -> bool:  # fmt: skip
    """ "Is this a new request? Reply NEW to log it" (the NEW flow, section 30). The email stays
    in the inbox until then; nothing is logged now."""
    from app import replies

    offer = replies.Pending(NEW_REQUEST_PENDING, None, "", message.id, thread_id=message.thread_id)
    if not replies.propose(store, key, "Email", offer, clock.now()):
        return False
    text = (lead + "\n\n" if lead else "") + "Is this a new request? Reply NEW to log it."
    _thread_reply(gmail, store, message, text, key, "", "reply")
    _modify(gmail, message.id, [REPLY_LABEL], [UNREAD])
    logger.info("new_request_offered")
    return True


def _question_email(
    gmail: GmailClient, services: Services, message: GmailMessage, person: Any, understood: Any
) -> bool:
    """A new email from Staff that is not an update. Questions are never tasks: about their
    tasks → every open task; about one task (named by title) → its status; unclear which task
    → "Which task?"; unclear what they want → the help text (an allowed sender is asked
    instead whether it is a new request: NEW logs it). Without Gemini's reading, an email that
    names one of their task titles is never a new request: "Which task?". False: a request."""
    from app import replies
    from app.lifecycle import _mine, task_overview

    store = services.store
    text = strip_noise(message.body_text) or message.body_text or ""
    first = replies.first_line(text) or message.subject or ""
    today = clock.today()
    all_tasks = [t for t in store.tasks() if t.id]
    mine = _mine(all_tasks, person)
    read_by_ai = understood is not None and understood.via == "ai"
    asked = replies.looks_question(first) or (
        understood is not None and understood.kind in ("list", "question", "ask", "pick", "help")
    )
    titles = replies.title_matches(f"{message.subject}\n{first}", mine)
    picked = read_by_ai and understood.kind == "pick"  # Gemini: about a task, not which one
    if picked or (not asked and titles and not read_by_ai):
        # about one of their tasks, but which one is unclear (by Gemini, or without Gemini a
        # title and no ID): never a request on its own. It may still be one ("prepare the ATMR
        # report for Q4"): an allowed sender can reply NEW to log it, so none is lost (D15)
        answer = which_task(person, all_tasks, today)
        offer = replies.Pending(NEW_REQUEST_PENDING, None, "", message.id,
                                thread_id=message.thread_id)  # fmt: skip
        if store.config().sender_allowed(message.sender_email) and replies.propose(
            store, person.name, "Email", offer, clock.now()
        ):
            answer += "\n\nIf this email is a new request, reply NEW and it is logged as one."
        _thread_reply(gmail, store, message, answer, person.name, "", "reply")
        _modify(gmail, message.id, [REPLY_LABEL], [UNREAD])
        logger.info("which_task_asked", extra={"n_matches": len(titles), "by_ai": read_by_ai})
        return True
    if not asked:
        return False
    if len(titles) == 1:
        answer = replies.answer(titles[0], store.staff(), today)
    elif titles or (replies.names_a_task(first) and not replies.asks_my_tasks(first)):
        answer = which_task(person, all_tasks, today)
    elif replies.asks_my_tasks(first):
        answer = task_overview(person, all_tasks, today)
    elif store.config().sender_allowed(message.sender_email):
        return _offer_new_request(gmail, store, message, person.name)
    else:
        answer = REMINDER_HELP + "\n\n" + task_overview(person, all_tasks, today)
    _thread_reply(gmail, store, message, answer, person.name, "", "reply")
    _modify(gmail, message.id, [REPLY_LABEL], [UNREAD, INBOX])
    logger.info("question_answered", extra={"by_ai": read_by_ai})
    return True


def _raw_request(message: GmailMessage) -> RawRequest:
    return RawRequest(
        source="Email",
        source_id=message.id,
        received_at=message.received_at,
        subject=message.subject,
        body_text=message.body_text,
        body_html=message.body_html,
        sender_name=message.sender_name,
        sender_email=message.sender_email,
        attachments=_real_files(message),  # a signature logo is not a task file (M1)
        submitted_by=message.sender_email,
    )


def _log_request(gmail: GmailClient, services: Services, message: GmailMessage) -> Any:
    """Log an email as a request after the person said it is not an update (section 24):
    the row first, then the acknowledgement and the label (D15). None: the sender may not send
    new requests (D16); nothing is logged."""
    if not services.store.config().sender_allowed(message.sender_email):
        _modify(gmail, message.id, [], [UNREAD, INBOX])
        return None
    result = process_request(_raw_request(message), services)
    try:
        gmail.reply(message, acknowledgement_email(result, message),
                    services.store.config().sender_name)  # fmt: skip
    except GmailAuthError:
        raise
    except Exception as error:
        logger.error("ack_failed", extra={"task_id": result.task_id,
                                          "error_type": type(error).__name__})  # fmt: skip
    _modify(gmail, message.id, [LOGGED_LABEL], [COMMAND_LABEL, UNREAD, INBOX])
    return result


def _ignore_reason(
    message: GmailMessage, bot: str, config: AppConfig, staff: frozenset[str] = frozenset()
) -> str:
    """Why a message becomes GRC/Ignored (a fixed code, never an address), or "" to process it.
    Staff are never ignored: their replies, commands and updates always count; whether they may
    send a new request is decided later (`request_refusal`)."""
    if message.automatic:
        return "automatic"
    if message.sender_email == bot:
        return "sent_by_bot_mailbox"
    if message.sender_email in staff:
        return ""
    if not config.sender_allowed(message.sender_email):
        return "sender_not_allowed"
    return ""


def staff_addresses(store: Any) -> frozenset[str]:
    """Every address that belongs to someone in Staff."""
    return frozenset(address for p in store.staff() for address in p.emails)


def replies_looks_question(message: GmailMessage) -> bool:
    from app import replies

    text = strip_noise(message.body_text) or message.body_text or ""
    return replies.looks_question(replies.first_line(text) or message.subject or "")


def _may_log_request(store: Any, config: AppConfig, message: GmailMessage) -> bool:
    """An allowed sender (D16), or a Manager or full-time staff member whose email assigns the
    work: a PROMPT line, or their own note above a forward that asks for an assignment (decided
    15 Dec 2026: full-time staff keep their PROMPT forwards). Interns never assign."""
    if config.sender_allowed(message.sender_email):
        return True
    person = _staff_sender(store, message)
    if person is None or not person.can_assign:
        return False
    from app.extract import prompt as sender_prompt
    from app.extract.clean import unwrap_forward

    unwrapped = unwrap_forward(message.body_text or "", message.sender_name, message.sender_email)
    typed = (unwrapped.manager_note or "") if unwrapped.forwarded else (message.body_text or "")
    found, _ = sender_prompt.split_prompt_lines(typed)
    if found:
        return True
    return unwrapped.forwarded and bool(sender_prompt.note_as_prompt(unwrapped.manager_note or ""))


def request_refusal(config: AppConfig) -> str:
    """The answer to a Staff member who is not an allowed sender and sent a new request."""
    return (
        f"Only {config.request_senders} may send new requests to the GRC tracker, so this email "
        "was not logged. Ask one of them to forward it to this mailbox. If it is about an existing "
        "task, reply in that task's email or put its ID (e.g. G-0012) in the subject."
    )


def _email_command(
    gmail: GmailClient,
    services: Services,
    message: GmailMessage,
    logged: list[str],
    sheet_url: str,
) -> bool:
    """A task command in the first line of a Staff member's reply (DESIGN section 19): run it,
    answer in the thread, then label `GRC/Command`, read and archive. False: not a command."""
    from app.commands import parse_command
    from app.lifecycle import CommandContext, run_command

    store = services.store
    person = _staff_sender(store, message)
    if person is None:
        return False
    found = _TASK_SUBJECT.search(message.subject or "")
    context = found.group(1) if found else None
    if context is None and logged:
        task = next((t for t in (store.task_by_source_id(i) for i in logged) if t), None)
        context = task.id if task else None
    if context is None:  # a reply to a reminder or notice about one task (section 22)
        context = outbox.thread_task(store, message.thread_id)
    text = strip_noise(message.body_text) or message.body_text
    new_email = context is None  # not a reply to anything the bot knows (section 24)
    if new_email and not _may_be_update(message):
        return False  # forwarded mail or a PROMPT line is always a request (QA-B1)
    command = parse_command(text, has_context=context is not None)
    if command is None:
        return False
    from app import replies
    from app.commands import Command
    from app.lifecycle import CHANGES

    if command.name == "submitted" and not replies.readable_submission(command.value):
        task_id = command.task_id or context or "G-0012"  # no method or time: ask (QA6-B5)
        _thread_reply(gmail, store, message, ASK_BY_EMAIL["submit_how"].format(task=task_id),
                      person.name, task_id, "reply")  # fmt: skip
        _modify(gmail, message.id, [REPLY_LABEL], [UNREAD, INBOX])
        return True
    at_once = replies.applies_at_once(command, command.task_id is not None, text) and not (
        new_email and not replies.only_the_command(text)  # may be a request (D15)
    )
    if command.name in CHANGES and command.name not in ("accept", "decline") and not at_once:
        # a change in plain words waits for YES (section 22, decision 2); accept/decline is the
        # answer; a command typed with its task ID is applied at once (G-0016).
        # From a new email, NO logs it as a request and it stays in the inbox until answered.
        task_id = command.task_id or context
        _propose_by_email(gmail, store, message, person,
                          Command(command.name, task_id, command.value),
                          intake=new_email)  # fmt: skip
        _modify(gmail, message.id, [COMMAND_LABEL], [UNREAD] if new_email else [UNREAD, INBOX])
        logger.info("email_command", extra={"kind": command.name, "n_changed": 0})
        return True
    files = _command_files(gmail, store, person, message, command)
    result = run_command(
        command,
        CommandContext(
            store=store,
            gmail=gmail,
            actor=person,
            channel="Email",
            sheet_url=sheet_url,
            files=files,
            at_once=at_once,
            context_task_id=context,
        ),
    )
    subject = (
        message.subject if message.subject.lower().startswith("re:") else (f"Re: {message.subject}")
    )
    reply = OutgoingEmail(
        to=[message.sender_email],
        subject=subject,
        text=result.reply,
        html=f"<pre>{html_escape(result.reply)}</pre>",
    )
    try:
        sent = gmail.reply(
            message, with_files(reply, result.attachments), store.config().sender_name
        )
        if sent is not None:
            outbox.record(store, "Email", sent.id, person.name, [context or ""], "command",
                          sent.thread_id)  # fmt: skip
    except GmailAuthError:
        raise
    except Exception as error:
        _unsent(store, message, error)
    _modify(gmail, message.id, [COMMAND_LABEL], [UNREAD, INBOX])
    logger.info("email_command", extra={"kind": command.name, "n_changed": int(result.changed)})
    return True


class OneRunAtATime:
    """Inbox runs never overlap (a push and the 10-minute job could arrive together). A call
    that finds a run in progress returns None at once and makes that run go round once more,
    so mail that arrived during it is not left for the next run."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._again = threading.Event()

    def run[Result](self, work: Callable[[], Result]) -> Result | None:
        result: Result | None = None
        while True:
            if not self._lock.acquire(blocking=False):
                self._again.set()
                return result
            try:
                self._again.clear()
                result = work()
            finally:
                self._lock.release()
            if not self._again.is_set():
                return result


INBOX_RUNS = OneRunAtATime()


def process_inbox(
    gmail: GmailClient,
    services: Services,
    limit: int = MESSAGES_PER_RUN,
    budget_seconds: float = RUN_BUDGET_SECONDS,
    monotonic: Callable[[], float] = time.monotonic,
    sheet_url: str = "",
) -> InboxRun:
    """Handle up to `limit` unread inbox messages, starting no new one after `budget_seconds`.
    Stops on schema or Gmail auth errors, leaving the remaining messages unread for the next run."""
    started = monotonic()
    config = services.store.config()
    if not config.allowed_senders:
        # D16: an empty list allows nobody, so every message is ignored. Say so plainly.
        logger.warning("no_allowed_senders")
    bot = gmail.address()
    staff = staff_addresses(services.store)
    run = InboxRun()
    with outbox.one_read():  # _outbox read once per run (follow-up 5)
        _each_message(gmail, services, limit, budget_seconds, monotonic, sheet_url, config,
                      bot, staff, started, run)  # fmt: skip
    logger.info("gmail_run", extra=_log_counts(run))
    return run


def _age_seconds(message: GmailMessage) -> float | None:
    """How long the message had been in the mailbox when it was picked up (None if unknown)."""
    try:
        return (clock.now() - message.received_at).total_seconds()
    except TypeError:  # a message without a time zone: the log line only loses its age
        return None


class _Timeline:
    """What one message cost: its age when picked up, the time and Sheets calls it took."""

    age_s: float | None = None


@contextmanager
def _timeline() -> Iterator[_Timeline]:
    """Log one `message_timeline` line per message (numbers only): age when picked up, duration,
    Sheets API calls. A large `age_s` with a small `duration_ms` means the wait was before the run
    (push late, cold start, the 10-minute job); a large `duration_ms` is the run itself."""
    timeline = _Timeline()
    started, calls = time.monotonic(), sheets.api_call_count()
    try:
        yield timeline
    finally:
        extra: dict[str, float | int] = {
            "duration_ms": round((time.monotonic() - started) * 1000),
            "sheet_calls": sheets.api_call_count() - calls,
        }
        if timeline.age_s is not None:
            extra["age_s"] = round(timeline.age_s, 1)
        logger.info("message_timeline", extra=extra)


def _each_message(
    gmail: GmailClient,
    services: Services,
    limit: int,
    budget_seconds: float,
    monotonic: Callable[[], float],
    sheet_url: str,
    config: AppConfig,
    bot: str,
    staff: frozenset[str],
    started: float,
    run: InboxRun,
) -> None:
    for message_id in gmail.unread_inbox(limit):
        if monotonic() - started > budget_seconds:
            logger.info("run_budget_reached", extra={"budget_seconds": budget_seconds})
            break
        run.messages += 1
        with _timeline() as timeline:
            try:
                message = gmail.get_message(message_id)
                timeline.age_s = _age_seconds(message)
                reason = _ignore_reason(message, bot, config, staff)
                if reason:
                    _modify(gmail, message.id, [IGNORED_LABEL], [UNREAD])
                    run.ignored += 1
                    logger.info("message_ignored", extra={"reason": reason})
                    continue
                logged = [i for i in gmail.logged_message_ids(message.thread_id) if i != message.id]
                fresh = services.store.task_by_source_id(message.id) is None
                if fresh and _already_applied(services, message.id):
                    # Read again after its label change failed: its change is saved, nothing to
                    # answer (a second answer to a YES would only confuse).
                    _modify(gmail, message.id, [COMMAND_LABEL], [UNREAD, INBOX])
                    logger.info("message_already_applied")
                    run.commands += 1
                    continue
                if fresh and _acceptance_reply(gmail, services, message, sheet_url):
                    run.commands += 1  # YES / NO to "please accept" (section 23)
                    continue
                if fresh and _email_confirmation(gmail, services, message, sheet_url):
                    run.commands += 1  # YES / NO to a proposed change (section 22)
                    continue
                if fresh and _manager_edit(gmail, services, message, logged):
                    run.commands += 1  # the Manager changes the sheet by prompt (section 29)
                    continue
                if fresh and not logged and _outbox_reply(gmail, services, message, sheet_url):
                    run.replies += 1  # a reply to a reminder or notice: AI first (section 22)
                    continue
                if fresh and _email_command(gmail, services, message, logged, sheet_url):
                    run.commands += 1
                    continue
                if fresh and not logged and _task_message(gmail, services, message, sheet_url):
                    run.replies += 1  # names an existing task: never a new one (C3)
                    continue
                if fresh and not logged and _staff_update(gmail, services, message, sheet_url):
                    run.commands += 1  # a new email about an open task (section 24)
                    continue
                if logged and services.store.task_by_source_id(message.id) is None:
                    found = map(services.store.task_by_source_id, logged)
                    task = next((t for t in found if t), None)
                    if task is not None:  # a reply in the request's own thread (C1)
                        _hint_or_note(gmail, services, message, task, REPLY_LABEL)
                    else:  # its row is gone or its Source ID was changed: never silent
                        _thread_reply(gmail, services.store, message, NO_TASK_HINT, "", "", "reply")
                        _modify(gmail, message.id, [REPLY_LABEL], [UNREAD, INBOX])
                        logger.info("thread_task_missing")
                    run.replies += 1
                    continue

                if (
                    fresh
                    and _staff_sender(services.store, message) is None
                    and _may_be_update(message)
                    and replies_looks_question(message)
                    and _offer_new_request(gmail, services.store, message, message.sender_email)
                ):
                    run.replies += 1  # a question from an allowed sender: logged only on NEW
                    continue
                if fresh and not _may_log_request(services.store, config, message):
                    # In Staff but not an allowed sender: answered, never logged (D16)
                    _thread_reply(gmail, services.store, message, request_refusal(config), "", "",
                                  "reply")  # fmt: skip
                    _modify(gmail, message.id, [REPLY_LABEL], [UNREAD, INBOX])
                    logger.info("request_refused")
                    run.replies += 1
                    continue
                result = process_request(_raw_request(message), services)
            except (GmailAuthError, SchemaError):
                raise
            except Exception as error:
                run.failed += 1
                count = _record_failure(services, message_id, error)
                logger.warning(
                    "request_failed", extra={"error_type": type(error).__name__, "failures": count}
                )
                if count >= MAX_FAILURES:
                    # Stop retrying it; it stays in the inbox for a person (alert, section 11).
                    _modify(gmail, message_id, [FAILED_LABEL], [UNREAD])
                    run.gave_up += 1
                    logger.error("request_gave_up", extra={"failures": count})
                continue
            # Only now, with the row written: acknowledge in the thread, then label, read, archive
            # (D15). If the label change fails, the next run finds the row by Source ID.
            try:
                gmail.reply(message, acknowledgement_email(result, message), config.sender_name)
            except GmailAuthError:
                raise
            except Exception as error:
                run.ack_failed += 1
                logger.error(
                    "ack_failed",
                    extra={"task_id": result.task_id, "error_type": type(error).__name__},
                )
            _modify(gmail, message.id, [LOGGED_LABEL], [UNREAD, INBOX])
            if result.created:
                run.created += 1
            else:
                run.duplicates += 1
