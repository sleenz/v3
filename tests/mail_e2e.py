"""End-to-end mail harness: real MIME through the production entry points (Phase 2).

People write mail the way Gmail sends it: a display name, Date, Message-ID, "Re:" subjects with
In-Reply-To and References, the quoted history under the reply, a signature with an inline
logo, and attachments. The bot reads it through the production `GoogleGmailClient` over
`FakeGmailApi` (tests/gmail_api_fake.py), driven by the real routes: `/jobs/gmail-push` (Gmail
push), `/jobs/gmail` (the backup run every 10 minutes) and `/jobs/changes` (assignment and
notice emails). Everything the bot sends is delivered to the people it is addressed to, so a
test replies to the very email a person received.

The Sheet is `FakeSheetStore`; the AI is `ScriptedAI` (up or down). Fake people only.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email import encoders, message_from_bytes, policy
from email.header import Header
from email.mime.application import MIMEApplication
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import format_datetime, formataddr, getaddresses
from html import escape
from typing import Any

from fastapi.testclient import TestClient

from app import clock
from app.auth import require_scheduler
from app.gmail import GoogleGmailClient
from app.main import Runtime, app, get_runtime
from app.models import Task
from app.settings import Settings
from tests.fakes import (
    FakeAIProvider,
    FakeChatClient,
    FakeDriveStore,
    FakeSheetsBackend,
    FakeSheetStore,
)
from tests.gmail_api_fake import FakeGmailApi, Stored

BOT = "grc-bot@example.com"
BOT_NAME = "GRC Tracker"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
# A real 1x1 PNG: the kind of logo every signature carries (an inline image, not a file).
LOGO = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


def xlsx(name: str = "data.xlsx", size: int = 6000) -> tuple[str, str, bytes]:
    return name, XLSX_MIME, b"PK\x03\x04" + b"x" * size


def pdf(name: str = "letter.pdf", size: int = 4000) -> tuple[str, str, bytes]:
    return name, "application/pdf", b"%PDF-1.7\n" + b"x" * size


# --- people --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Person:
    name: str
    email: str
    title: str = "Analyst, Governance Risk and Compliance"
    phone: str = "+852 5550 0000"

    @property
    def signature(self) -> str:
        return f"{self.name}\n{self.title}\nP {self.phone} | E {self.email}"

    def signature_html(self, style: str = "gmail") -> str:
        """The signature as a mail client writes it. `gmail`: inside Gmail's signature div, the
        logo above the name. `outlook`: no marker, the logo below the name lines (the sign-off
        "Best regards," is typed in the text). `bare`: no marker, the logo above the name, like
        a pasted signature; nothing tells it from a picture, so it is kept."""
        lines = "<br>".join(escape(line) for line in self.signature.splitlines())
        if style == "outlook":
            cid = f"image001.png@01DC{self.phone[-4:]}.AB12CD34"
            return f'<p>{lines}</p><p><img src="cid:{cid}" width="96" height="24"></p>'
        logo = f'<img src="cid:logo-{self.email}" width="96" height="24"><br>{lines}'
        if style == "gmail":
            return (
                '<div dir="ltr" class="gmail_signature" data-smartmail="gmail_signature">'
                f'<div dir="ltr">{logo}</div></div>'
            )
        return f"<div>{logo}</div>"

    @property
    def logo_cid(self) -> str:
        return f"image001.png@01DC{self.phone[-4:]}.AB12CD34"


def staff(letter: str, title: str = "Analyst, Governance Risk and Compliance") -> Person:
    """Fixture Staff (tests/fixtures/staff.json): `staff("P")` is Staff P."""
    return Person(f"Staff {letter}", f"staff.{letter.lower()}@example.com", title,
                  f"+852 5550 00{ord(letter) - 64:02d}")  # fmt: skip


# --- what a person received ---------------------------------------------------------------------


@dataclass
class Received:
    """An email as it sits in a person's mailbox."""

    message_id: str
    references: str
    subject: str
    sender: str
    to: list[str]
    cc: list[str]
    date: datetime
    text: str
    html: str
    files: list[tuple[str, str, bytes]] = field(default_factory=list)

    @property
    def file_names(self) -> list[str]:
        return [name for name, _, _ in self.files]


def _received(stored: Stored) -> Received:
    message = message_from_bytes(stored.raw, policy=policy.default)
    plain = message.get_body(preferencelist=("plain",))
    html = message.get_body(preferencelist=("html",))
    files = [
        (part.get_filename() or "", part.get_content_type(), part.get_payload(decode=True) or b"")
        for part in message.iter_attachments()
    ]
    return Received(
        message_id=str(message.get("Message-ID", "")),
        references=str(message.get("References", "")),
        subject=str(message.get("Subject", "")),
        sender=str(message.get("From", "")),
        to=[a.lower() for _, a in getaddresses([str(v) for v in message.get_all("To", [])])],
        cc=[a.lower() for _, a in getaddresses([str(v) for v in message.get_all("Cc", [])])],
        date=clock.now(),
        text=plain.get_content() if plain is not None else "",
        html=html.get_content() if html is not None else "",
        files=files,
    )


# --- writing mail the way Gmail does --------------------------------------------------------------

_counter = iter(range(1, 1_000_000))


def _header(value: str) -> Any:
    return Header(value, "utf-8") if any(ord(c) > 127 for c in value) else value


def compose(
    sender: Person,
    to: list[str],
    subject: str,
    text: str,
    *,
    cc: tuple[str, ...] = (),
    in_reply_to: str = "",
    references: str = "",
    files: tuple[tuple[str, str, bytes], ...] = (),
    quote_text: str = "",
    quote_html: str = "",
    signature: bool = True,
    signature_style: str = "gmail",
    pasted: tuple[tuple[str, str, bytes], ...] = (),
) -> bytes:
    """One email as Gmail web sends it: multipart/mixed (files) around multipart/related
    (the signature logo and any screenshot pasted into the text) around multipart/alternative
    (plain + HTML). `pasted` images sit in the text above the signature, as inline parts with a
    Content-ID; `files` are regular attachments (Gmail gives those a Content-ID too)."""
    body_text = text.rstrip()
    body_html = '<div dir="ltr">' + "<br>".join(escape(x) for x in text.rstrip().splitlines())
    pasted_ids = [f"ii_m{next(_counter):05d}" for _ in pasted]
    for cid in pasted_ids:
        body_html += f'<br><img src="cid:{cid}" alt="pasted" width="640" height="360"><br>'
    if signature:
        body_text += "\n\n" + sender.signature
        body_html += "<br><br>" + sender.signature_html(signature_style)
    body_html += "</div>"
    if quote_text:
        body_text += "\n\n" + quote_text
        body_html += "<br>" + quote_html
    alternative = MIMEMultipart("alternative")
    alternative.attach(MIMEText(body_text + "\n", "plain", "utf-8"))
    alternative.attach(MIMEText(body_html, "html", "utf-8"))
    top: MIMEMultipart = alternative
    if signature or pasted:
        related = MIMEMultipart("related")
        related.attach(alternative)
        for cid, (name, mime, data) in zip(pasted_ids, pasted, strict=True):
            maintype, _, subtype = mime.partition("/")
            image = MIMEBase(maintype, subtype, name=name)
            image.set_payload(base64.b64encode(data).decode("ascii"))
            image["Content-Transfer-Encoding"] = "base64"
            image["Content-ID"] = f"<{cid}>"
            image["Content-Disposition"] = f'inline; filename="{name}"'
            related.attach(image)
        if signature:
            logo = MIMEBase("image", "png", name="image001.png")
            logo.set_payload(base64.b64encode(LOGO).decode("ascii"))
            logo["Content-Transfer-Encoding"] = "base64"
            cid = sender.logo_cid if signature_style == "outlook" else f"logo-{sender.email}"
            logo["Content-ID"] = f"<{cid}>"
            logo["Content-Disposition"] = 'inline; filename="image001.png"'
            related.attach(logo)
        top = related
    if files:
        mixed = MIMEMultipart("mixed")
        mixed.attach(top)
        for name, mime, data in files:
            maintype, _, subtype = mime.partition("/")
            part = MIMEApplication(data, _subtype=subtype) if maintype == "application" else (
                MIMEBase(maintype, subtype))  # fmt: skip
            if maintype != "application":
                part.set_payload(data)
                encoders.encode_base64(part)  # as every mail client does
            part.add_header("Content-Disposition", "attachment", filename=name)
            attachment_id = f"f_m{next(_counter):05d}"
            part.add_header("X-Attachment-Id", attachment_id)  # as Gmail does ...
            part.add_header("Content-ID", f"<{attachment_id}>")  # ... on every attachment
            mixed.attach(part)
        top = mixed
    top["From"] = formataddr((sender.name, sender.email))
    top["To"] = ", ".join(to)
    if cc:
        top["Cc"] = ", ".join(cc)
    top["Subject"] = _header(subject)
    top["Date"] = format_datetime(clock.now())
    top["Message-ID"] = f"<CAF{next(_counter):06d}+person@mail.gmail.com>"
    if in_reply_to:
        top["In-Reply-To"] = in_reply_to
        top["References"] = f"{references} {in_reply_to}".strip()
    top["MIME-Version"] = "1.0"
    return top.as_bytes()


def _quote(original: Received) -> tuple[str, str]:
    """Gmail's quoted history: "On <date>, <sender> wrote:" and every line with "> "."""
    when = f"{original.date:%a, %-d %b %Y at %H:%M}"
    attribution = f"On {when}, {original.sender} wrote:"
    quoted = "\n".join("> " + line if line else ">" for line in original.text.splitlines())
    html = (
        f'<div class="gmail_quote"><div dir="ltr" class="gmail_attr">{escape(attribution)}<br>'
        f'</div><blockquote class="gmail_quote" style="margin:0px 0px 0px 0.8ex;'
        f'border-left:1px solid rgb(204,204,204);padding-left:1ex">'
        f"{original.html or escape(original.text)}</blockquote></div>"
    )
    return f"{attribution}\n{quoted}", html


# --- the scripted AI ------------------------------------------------------------------------------

AI_RESULT = {
    "title_en": "Data request",
    "summary_en": "The requester asks for a completed data template.",
    "deliverables": ["Completed data template"],
    "deadline": None,
    "deadline_quote": None,
    "requester_org": None,
    "contacts": [],
    "catalog_id": "NONE",
    "language": "en",
}
UNKNOWN = {"task_id": None, "intent": "unknown", "progress": None, "note": None,
           "requested_date": None, "reply_to_user": "", "confidence": 0.65}  # fmt: skip


# The reply reader's intents (prompts/reply_v2.md) for the commands it has one for. Reviewer and
# Manager commands (approve, return, approve/reject extension, assign) and accept / decline
# have no intent: a working Gemini can only answer `unknown` for them.
INTENT_OF = {
    "progress": "progress", "review": "review", "done": "done", "blocked": "blocked",
    "extension": "extension", "snooze": "snooze", "note": "note", "submitted": "submitted",
    "status": "question", "mine": "list", "today": "list", "week": "list", "all": "list",
}  # fmt: skip
AUTO = "auto"


class ScriptedAI(FakeAIProvider):
    """Gemini as a test needs it.

    By default (`auto`) it reads like a working Gemini: a first line that is a command it has an
    intent for comes back as that intent, sure (0.9); anything else as `unknown`. `reads(...)`
    fixes the next readings; `down()` makes every call fail, as on 1 Dec 2026."""

    def __init__(self) -> None:
        super().__init__(result=AI_RESULT, reply=AUTO)

    def down(self, error: Exception | None = None) -> None:
        failure = error or TimeoutError()
        self.error, self.reply, self.edit = failure, failure, failure

    def up(self) -> None:
        self.error, self.reply, self.edit = None, AUTO, None

    def reads(self, **reading: Any) -> None:
        self.error = None
        self.reply = {**UNKNOWN, **reading}

    def prompt_owner(self, owner: str, **reading: Any) -> None:
        from app.extract.ai import PromptReading

        self.reading = PromptReading.model_validate({"owner": owner, **reading})

    def read_reply(self, prompt: str) -> Any:
        if self.reply != AUTO:
            return super().read_reply(prompt)
        from app.commands import parse_command
        from app.extract.reply import ReplyReading

        self.reply_calls.append(prompt)
        message = prompt.split("\nMessage:\n", 1)[-1]
        first = next((line for line in message.splitlines() if line.strip()), "")
        command = parse_command(first.strip(), has_context=True)
        reading = dict(UNKNOWN)
        if command is not None and command.name in INTENT_OF:
            reading.update(intent=INTENT_OF[command.name], task_id=command.task_id)
            if command.name == "progress" and command.value.isdigit():
                reading["progress"] = int(command.value)
            elif command.name in ("blocked", "submitted", "note") and command.value:
                reading["note"] = command.value
            elif command.name == "extension" and command.value:
                reading["requested_date"] = _iso_date(command.value)
        return ReplyReading.model_validate(reading)


def _iso_date(value: str) -> str | None:
    from datetime import datetime as moment

    for pattern in ("%Y-%m-%d", "%d %b %Y", "%d %B %Y"):
        try:
            return moment.strptime(value.strip(), pattern).date().isoformat()
        except ValueError:
            continue
    return None


# --- the world ------------------------------------------------------------------------------------


def backend() -> FakeSheetsBackend:
    """The fixture Sheet set up as production is: section 27 Acceptance column, files kept in
    the bot mailbox, the team's domain allowed, Gemini on."""
    data = FakeSheetsBackend.from_fixtures()
    data.tabs["Master"][0].append("Acceptance")
    for row in data.tabs["Master"][1:]:
        row.append("")
    settings = {
        "File storage": "None",
        "Allowed senders": "@example.com",
        "AI provider": "Gemini API key",
        "Sender name": BOT_NAME,
        "Confirm window (minutes)": "",
    }  # fmt: skip  (blank, as production: next day 19:00)
    for row in data.tabs["Config"]:
        if row and row[0] in settings:
            row[1] = settings[row[0]]
    return data


class _Client(GoogleGmailClient):
    """The production Gmail client, talking to `FakeGmailApi` instead of Google."""

    def __init__(self, api: FakeGmailApi):
        super().__init__(credentials=None)
        self._api = api

    def _users(self) -> Any:
        return self._api.users()


class Mail:
    """The bot mailbox, the people's mailboxes, the Sheet and the routes."""

    def __init__(self, monkeypatch: Any, data: FakeSheetsBackend | None = None):
        self.api = FakeGmailApi(BOT)
        self.gmail = _Client(self.api)
        self.backend = data or backend()
        self.store = FakeSheetStore(self.backend)
        self.ai = ScriptedAI()
        monkeypatch.setattr("app.main.provider_from_config", lambda *args, **kwargs: self.ai)
        self.runtime = Runtime(
            settings=Settings(sheet_id="sheet-e2e", gcp_project="proj"),
            store=self.store,
            drive=FakeDriveStore(),
            gmail=self.gmail,
            chat=FakeChatClient(),
        )
        app.dependency_overrides[get_runtime] = lambda: self.runtime
        app.dependency_overrides[require_scheduler] = lambda: None
        self.http = TestClient(app)
        self.mailboxes: dict[str, list[Received]] = {}
        self._delivered: set[str] = set()
        self.changes()  # the first change run only records the starting point

    def close(self) -> None:
        app.dependency_overrides.clear()

    # --- time ---

    def at(self, moment: datetime) -> None:
        clock.set_frozen(moment)

    def later(self, minutes: int) -> None:
        clock.set_frozen(clock.now() + timedelta(minutes=minutes))

    # --- the routes production uses ---

    def run(self, entry: str = "push") -> dict[str, Any] | None:
        """Read the inbox the way production does: "push" (Gmail push) or "backup" (the
        10-minute Cloud Scheduler run)."""
        if entry == "push":
            note = base64.b64encode(b'{"emailAddress": "grc-bot@example.com", "historyId": 1}')
            response = self.http.post("/jobs/gmail-push", json={"message": {"data": note.decode()}})
            assert response.status_code == 204, response.text
            body = None
        else:
            response = self.http.post("/jobs/gmail")
            assert response.status_code == 200, response.text
            body = response.json()
        self._deliver_outgoing()
        return body

    def changes(self) -> dict[str, Any]:
        response = self.http.post("/jobs/changes")
        assert response.status_code == 200, response.text
        self._deliver_outgoing()
        return response.json()

    def _deliver_outgoing(self) -> None:
        for stored in self.api.sent():
            if stored.id in self._delivered:
                continue
            self._delivered.add(stored.id)
            received = _received(stored)
            for address in {*received.to, *received.cc} - {BOT}:
                self.mailboxes.setdefault(address, []).append(received)

    # --- people write ---

    def send(self, sender: Person, subject: str, text: str, *, files=(), cc=(),
             **style) -> Stored:  # fmt: skip
        """A new email to the bot (no In-Reply-To): its own thread. `style`: `signature_style`
        and `pasted` (see `compose`)."""
        raw = compose(sender, [BOT], subject, text, files=tuple(files), cc=tuple(cc), **style)
        return self.api.deliver(raw)

    def reply(self, sender: Person, original: Received, text: str, *, files=(),
              subject: str | None = None, reply_all: bool = False, **style) -> Stored:  # fmt: skip
        """Gmail's Reply: "Re:" subject, In-Reply-To/References, the quoted history below."""
        quote_text, quote_html = _quote(original)
        new_subject = subject or (
            original.subject if original.subject.lower().startswith("re:")
            else f"Re: {original.subject}"
        )  # fmt: skip
        cc = tuple(a for a in [*original.to, *original.cc] if a not in (BOT, sender.email))
        raw = compose(sender, [BOT], new_subject, text, files=tuple(files),
                      cc=cc if reply_all else (), in_reply_to=original.message_id,
                      references=original.references, quote_text=quote_text,
                      quote_html=quote_html, **style)  # fmt: skip
        return self.api.deliver(raw)

    def forward(self, sender: Person, original: Stored, note: str) -> Stored:
        """Gmail's Forward of a request that reached `sender`: the note on top, the original
        message below "---------- Forwarded message ---------", its files attached."""
        source = message_from_bytes(original.raw, policy=policy.default)
        plain = source.get_body(preferencelist=("plain",))
        files = tuple(
            (p.get_filename() or "", p.get_content_type(), p.get_payload(decode=True) or b"")
            for p in source.iter_attachments()
            if not (p.get("Content-Disposition") or "").startswith("inline")
        )
        block = (
            "---------- Forwarded message ---------\n"
            f"From: {source['From']}\nDate: {source['Date']}\nSubject: {source['Subject']}\n"
            f"To: {source['To']}\n\n{plain.get_content() if plain is not None else ''}"
        )
        html = f'<div class="gmail_quote">{escape(block)}</div>'
        raw = compose(sender, [BOT], f"Fwd: {source['Subject']}", note, files=files,
                      quote_text=block, quote_html=html)  # fmt: skip
        return self.api.deliver(raw)

    def external(self, sender: Person, to: Person, subject: str, text: str, files=()) -> Stored:
        """A request as it reached a staff member from outside (not in the bot mailbox)."""
        raw = compose(sender, [to.email], subject, text, files=tuple(files))
        return Stored(id="ext", thread_id="ext", raw=raw, labels=set(), internal_date=0,
                      parsed=message_from_bytes(raw, policy=policy.compat32))  # fmt: skip

    # --- what people got ---

    def inbox(self, person: Person) -> list[Received]:
        return list(self.mailboxes.get(person.email, []))

    def last(self, person: Person, containing: str = "") -> Received:
        found = [m for m in self.inbox(person) if containing in m.subject or containing in m.text]
        assert found, f"{person.name} got no email containing {containing!r}"
        return found[-1]

    def answers(self, stored: Stored) -> list[Stored]:
        """The bot's emails in answer to one message (In-Reply-To = its Message-ID)."""
        return [m for m in self.api.sent() if m.header("In-Reply-To") == stored.message_id]

    def replies_to(self, stored: Stored) -> list[Received]:
        """The bot's answers to one message, as the person reads them."""
        return [_received(m) for m in self.answers(stored)]

    def labels(self, stored: Stored) -> set[str]:
        return self.api.labels_of(stored.id)

    # --- the Sheet ---

    def tasks(self) -> list[Task]:
        self.store.load()
        return [t for t in self.store.tasks() if t.id]

    def task(self, task_id: str) -> Task:
        return next(t for t in self.tasks() if t.id == task_id)

    def _rows(self, tab: str) -> list[dict[str, str]]:
        rows = self.backend.tabs.get(tab, [])
        if not rows:
            return []
        head = rows[0]
        return [
            {h: str(v).lstrip("'") for h, v in zip(head, row, strict=False)} for row in rows[1:]
        ]

    def audit(self, task_id: str) -> list[tuple[str, str, str, str]]:
        """AuditLog rows of a task as (Action, Field, Old value, New value)."""
        return [(r["Action"], r.get("Field", ""), r.get("Old value", ""), r.get("New value", ""))
                for r in self._rows("AuditLog") if r.get("Task ID") == task_id]  # fmt: skip

    def progress(self, task_id: str) -> list[tuple[str, str, str, str]]:
        """ProgressLog rows of a task as (Field, Old value, New value, Channel)."""
        return [(r["Field"], r.get("Old value", ""), r.get("New value", ""), r.get("Channel", ""))
                for r in self._rows("ProgressLog") if r.get("Task ID") == task_id]  # fmt: skip

    def outbox(self) -> list[dict[str, str]]:
        return self._rows("_outbox")

    def failures(self) -> list[dict[str, str]]:
        return self._rows("_failures")
