"""WhatsApp bot over the WhatsApp Cloud API (DESIGN section 17, v1.3).

Flow:
1. Meta → `POST /wa/webhook`: the signature is checked, each message is put on the Cloud Tasks
   queue and Meta gets its answer at once (a slow answer makes Meta resend).
2. Cloud Tasks → `POST /tasks/wa-process` (kind `message`): `help`, `my tasks`, a `PROMPT:`, a
   deadline answer, or the message opens or joins the sender's draft. A new draft queues a
   `finalize` task WAIT_SECONDS later, so the sender has time to add a PROMPT or a file.
3. `finalize`: the draft becomes one request (`process_request`, Source `WhatsApp`, Source ID = the
   first message ID); the bot replies with the result and asks the sender to confirm the deadline.
`/jobs/wa-drafts` finalizes drafts whose task never ran (DESIGN D15: never lose a request) and
prunes old rows; `/jobs/wa-reminders` sends the daily reminder template.

"Assign this to …" in a PROMPT is matched against Staff by `route.sender_assignment`: a person
chooses, never the AI, and the task still waits for the manager's approval.

Logs carry outcomes, counts and error types only: never message text or phone numbers.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field, SecretStr

from app import clock, outbox, progress, replies
from app.chat import logged_text, person_tasks_text
from app.commands import Command, parse_command, task_id_in
from app.extract.prompt import assignee, parse_prompt
from app.extract.rules import find_dates
from app.gmail import GmailClient
from app.lifecycle import CommandContext, CommandResult, refusal, run_command
from app.models import (
    Attachment,
    AuditEntry,
    OutgoingEmail,
    RawRequest,
    RouteResult,
    StaffMember,
    TaskResult,
    WaPending,
    wa_number,
)
from app.notify import with_files
from app.pipeline import (
    SERVICE_USER,
    Services,
    decide_prompt,
    me_is,
    process_request,
)
from app.route import (
    NEEDS_REVIEW_FLAG,
    assignment_hold,
    find_person,
    prompt_unsure,
    sender_assignment,
)
from app.sheets import SheetStore

logger = logging.getLogger("grc.whatsapp")

GRAPH_URL = "https://graph.facebook.com"
WAIT_SECONDS = 30  # time to add a PROMPT or a file after forwarding a request
STALE_DRAFT_SECONDS = 120  # wa-drafts finalizes an open draft this old (its task never ran)
STUCK_SECONDS = 600  # a draft "processing" this long is retried
CONFIRM_HOURS = 24  # a deadline question can be answered this long (WhatsApp's reply window)
LATE_PROMPT_MINUTES = 5  # a PROMPT this soon after logging still applies to that task
KEEP_DAYS = 7  # finished rows are pruned after this long
MAX_MEDIA_BYTES = 25 * 1024 * 1024
MAX_TEXT_CHARS = 4096  # WhatsApp's limit for one text message
DEADLINE_FLAG = "Deadline not confirmed by sender (WhatsApp)"
DEFAULT_DUE_FLAG = "No deadline found, default used"

HELP_TEXT = (
    "I log GRC requests into the tracker.\n"
    "• Forward a request (text, PDF or photo). I log it 30 seconds later.\n"
    "• Within those 30 seconds you can send *PROMPT: Assign this to <name>*, add "
    "*reviewer <name>* and *deadline 20 Nov* or *deadline 3 days from now*, or other notes, "
    "e.g. *PROMPT: this is the ATMR report*.\n"
    "• After logging I ask you to confirm the deadline: reply *YES* or the correct date.\n"
    "• *my tasks* – your open tasks. *help* – this message.\n"
    "• Update a task: tap the buttons in a reminder (*Lihat tugas*), or just write it, e.g. "
    "*udah 70%*, *G-0012 selesai* (with the file), *minta mundur ke 20 Nov*, *lagi stuck "
    "nunggu data*, *besok aja ingetin*, *undo*. I show the change first: tap *Ya* to save, "
    "*Ubah* or *Batal*.\n"
    "A PROMPT from the Manager assigns at once; other requests wait for the manager's approval."
)
NOT_REGISTERED_TEXT = (
    "This number isn't registered with the GRC tracker. Ask the GRC manager to add it to the "
    "Staff tab."
)
UNSUPPORTED_TEXT = "I can read text, PDFs, documents and photos. Please send the request as one."
ACK_TEXT = (
    f"Got it. I'll log it in {WAIT_SECONDS} seconds. To assign it or add notes, send "
    "*PROMPT: …* now (e.g. PROMPT: Assign this to Stesya)."
)
NOTHING_TO_CONFIRM_TEXT = "There's no deadline waiting for a YES. Forward a request to log it."

_YES = frozenset(
    {
        "yes",
        "y",
        "ya",
        "iya",
        "ok",
        "oke",
        "okay",
        "betul",
        "benar",
        "correct",
        "confirm",
        "confirmed",
        "sudah benar",
        "yes correct",
        "ya betul",
        "ok betul",
    }
)


# --- Meta Graph API and Cloud Tasks -------------------------------------------------------------


def template_text(value: str) -> str:
    """A template parameter: one line, no tabs, no long runs of spaces, at most 1,000 chars."""
    return re.sub(r"\s+", " ", value).strip()[:1000] or "-"


class WhatsAppError(Exception):
    """A Graph API call failed. Carries the HTTP status only (the body can quote messages)."""

    def __init__(self, status: int):
        super().__init__(f"Graph API status {status}")
        self.status_code = status


class WhatsAppClient(Protocol):
    def send_text(self, to: str, text: str) -> str | None:
        """Send a text; returns the message ID (v1.4: replies to it carry it as context)."""
        ...

    def send_template(
        self,
        to: str,
        name: str,
        language: str,
        params: list[str],
        payloads: Sequence[str] = (),
    ) -> str | None:
        """A template; `payloads` fill its quick-reply buttons in order (returned on a tap)."""
        ...

    def send_buttons(
        self, to: str, body: str, buttons: Sequence[tuple[str, str]], footer: str = ""
    ) -> str | None:
        """Up to 3 reply buttons (id, title); a tap comes back as `interactive.button_reply`."""
        ...

    def send_list(
        self,
        to: str,
        body: str,
        button: str,
        rows: Sequence[tuple[str, str, str]],
        section: str = "",
    ) -> str | None:
        """One list of up to 10 rows (id, title, description); a choice comes back as
        `interactive.list_reply`."""
        ...

    def download_media(self, media_id: str) -> bytes: ...


# Meta's limits (Cloud API, checked 10 Nov 2026): reply buttons max 3, id 256, title 20, body
# 1024, footer 60; lists one button label 20, 10 rows in all, row id 200, title 24,
# description 72, section title 24, body 4096.
MAX_BUTTONS = 3
MAX_LIST_ROWS = 10


def _cut(text: str, limit: int) -> str:
    text = " ".join(text.split()) if limit <= 72 else text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def button_payload(body: str, buttons: Sequence[tuple[str, str]], footer: str = "") -> dict:
    interactive: dict[str, Any] = {
        "type": "button",
        "body": {"text": _cut(body, 1024)},
        "action": {
            "buttons": [
                {"type": "reply", "reply": {"id": key[:256], "title": _cut(title, 20)}}
                for key, title in list(buttons)[:MAX_BUTTONS]
            ]
        },
    }
    if footer:
        interactive["footer"] = {"text": _cut(footer, 60)}
    return {"type": "interactive", "interactive": interactive}


def list_payload(
    body: str, button: str, rows: Sequence[tuple[str, str, str]], section: str = ""
) -> dict:
    items = []
    for key, title, description in list(rows)[:MAX_LIST_ROWS]:
        row = {"id": key[:200], "title": _cut(title, 24)}
        if description:
            row["description"] = _cut(description, 72)
        items.append(row)
    return {
        "type": "interactive",
        "interactive": {
            "type": "list",
            "body": {"text": _cut(body, 4096)},
            "action": {
                "button": _cut(button, 20),
                "sections": [{"title": _cut(section or "Pilih", 24), "rows": items}],
            },
        },
    }


class GraphWhatsApp:
    """WhatsApp Cloud API with a system-user access token (standard library HTTP)."""

    def __init__(
        self,
        phone_number_id: str,
        access_token: SecretStr,
        version: str,
        urlopen: Callable[..., Any] = urllib.request.urlopen,
    ):
        self._phone_number_id = phone_number_id
        self._token = access_token
        self._version = version
        self._urlopen = urlopen

    def _call(self, url: str, payload: dict[str, Any] | None = None) -> bytes:
        headers = {"Authorization": f"Bearer {self._token.get_secret_value()}"}
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(url, data=body, headers=headers)
        try:
            with self._urlopen(request, timeout=20) as response:
                data = response.read(MAX_MEDIA_BYTES + 1)
        except urllib.error.HTTPError as error:
            raise WhatsAppError(error.code) from None
        if len(data) > MAX_MEDIA_BYTES:
            raise ValueError("WhatsApp media over 25 MB")
        return data

    def _send(self, to: str, message: dict[str, Any]) -> str | None:
        url = f"{GRAPH_URL}/{self._version}/{self._phone_number_id}/messages"
        data = self._call(
            url,
            {"messaging_product": "whatsapp", "recipient_type": "individual", "to": to, **message},
        )
        try:
            return str(json.loads(data or b"{}").get("messages", [{}])[0].get("id") or "") or None
        except (ValueError, IndexError, AttributeError):
            return None

    def send_text(self, to: str, text: str) -> str | None:
        return self._send(
            to, {"type": "text", "text": {"preview_url": False, "body": text[:MAX_TEXT_CHARS]}}
        )

    def send_template(
        self,
        to: str,
        name: str,
        language: str,
        params: list[str],
        payloads: Sequence[str] = (),
    ) -> str | None:
        # Template parameters may not hold line breaks, tabs or 4+ spaces in a row (Meta).
        parameters = [{"type": "text", "text": template_text(value)} for value in params]
        components: list[dict[str, Any]] = [{"type": "body", "parameters": parameters}]
        components += [
            {
                "type": "button",
                "sub_type": "quick_reply",
                "index": str(index),
                "parameters": [{"type": "payload", "payload": payload}],
            }
            for index, payload in enumerate(payloads)
        ]
        return self._send(
            to,
            {
                "type": "template",
                "template": {
                    "name": name,
                    "language": {"code": language},
                    "components": components,
                },
            },
        )

    def send_buttons(
        self, to: str, body: str, buttons: Sequence[tuple[str, str]], footer: str = ""
    ) -> str | None:
        return self._send(to, button_payload(body, buttons, footer))

    def send_list(
        self,
        to: str,
        body: str,
        button: str,
        rows: Sequence[tuple[str, str, str]],
        section: str = "",
    ) -> str | None:
        return self._send(to, list_payload(body, button, rows, section))

    def download_media(self, media_id: str) -> bytes:
        info = json.loads(self._call(f"{GRAPH_URL}/{self._version}/{media_id}"))
        return self._call(str(info["url"]))


class TaskQueue(Protocol):
    def enqueue(self, payload: dict[str, Any], delay_seconds: float = 0) -> None: ...


class CloudTasksQueue:
    """Cloud Tasks queue whose tasks POST to `/tasks/wa-process` with the runtime account's
    OIDC token (audience = SERVICE_URL), which `auth.require_task` checks."""

    def __init__(
        self,
        project: str,
        region: str,
        queue: str,
        target_url: str,
        service_account_email: str,
        audience: str,
        credentials: Any = None,
    ):
        self._parent = f"projects/{project}/locations/{region}/queues/{queue}"
        self._target_url = target_url
        self._service_account_email = service_account_email
        self._audience = audience
        self._credentials = credentials
        self._service: Any = None

    def _tasks(self) -> Any:
        if self._service is None:
            import google.auth
            from googleapiclient.discovery import build

            credentials = self._credentials
            if credentials is None:
                scopes = ["https://www.googleapis.com/auth/cloud-platform"]
                credentials, _ = google.auth.default(scopes=scopes)
            self._service = build(
                "cloudtasks", "v2", credentials=credentials, cache_discovery=False
            )
        return self._service.projects().locations().queues().tasks()

    def enqueue(self, payload: dict[str, Any], delay_seconds: float = 0) -> None:
        task: dict[str, Any] = {
            "httpRequest": {
                "httpMethod": "POST",
                "url": self._target_url,
                "headers": {"Content-Type": "application/json"},
                "body": base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii"),
                "oidcToken": {
                    "serviceAccountEmail": self._service_account_email,
                    "audience": self._audience,
                },
            }
        }
        if delay_seconds > 0:
            when = clock.now() + timedelta(seconds=delay_seconds)
            task["scheduleTime"] = when.astimezone(UTC).isoformat().replace("+00:00", "Z")
        self._tasks().create(parent=self._parent, body={"task": task}).execute()


# --- Webhook ------------------------------------------------------------------------------------


class WAMedia(BaseModel):
    id: str
    filename: str
    mime: str


class WAMessage(BaseModel):
    id: str
    sender: str  # digits, as WhatsApp sends them
    received_at: datetime
    kind: Literal["text", "media", "tap", "other"]
    text: str = ""
    media: list[WAMedia] = Field(default_factory=list)
    context_id: str = ""  # v1.4: the bot message this one replies to (WhatsApp "reply")
    # v1.4 part 2: a reply button, list row or template quick-reply tapped (id or payload)
    tap: str = ""
    forwarded: bool = False  # WhatsApp marks forwarded messages (context.forwarded)


def signature_ok(app_secret: str, body: bytes, header: str | None) -> bool:
    """`X-Hub-Signature-256: sha256=<hex HMAC of the raw body with the app secret>`."""
    if not app_secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256="))


def verify_challenge(params: dict[str, str], verify_token: str) -> str | None:
    """Meta's webhook verification: the challenge to echo, or None to refuse."""
    if (
        verify_token
        and params.get("hub.mode") == "subscribe"
        and hmac.compare_digest(params.get("hub.verify_token", ""), verify_token)
    ):
        return params.get("hub.challenge", "")
    return None


def _received(timestamp: Any) -> datetime:
    try:
        return datetime.fromtimestamp(int(timestamp), clock.TZ)
    except (TypeError, ValueError):
        return clock.now()


def parse_webhook(payload: dict[str, Any], phone_number_id: str) -> list[WAMessage]:
    """The messages in one webhook call for our number. Delivery and read receipts are skipped."""
    messages: list[WAMessage] = []
    for entry in payload.get("entry", []) or []:
        for change in entry.get("changes", []) or []:
            value = change.get("value") or {}
            metadata = value.get("metadata") or {}
            if str(metadata.get("phone_number_id", "")) != phone_number_id:
                continue
            for item in value.get("messages", []) or []:
                kind = item.get("type")
                text = ""
                tap = ""
                media: list[WAMedia] = []
                if kind == "text":
                    text = str((item.get("text") or {}).get("body", ""))
                elif kind == "button":  # a template quick-reply button (its payload)
                    part = item.get("button") or {}
                    tap = str(part.get("payload") or part.get("text") or "")
                    text = str(part.get("text") or "")
                elif kind == "interactive":  # a reply button or a list row
                    part = item.get("interactive") or {}
                    chosen = part.get("button_reply") or part.get("list_reply") or {}
                    tap = str(chosen.get("id") or "")
                    text = str(chosen.get("title") or "")
                elif kind in ("document", "image"):
                    part = item.get(kind) or {}
                    text = str(part.get("caption", ""))
                    mime = str(part.get("mime_type", "application/octet-stream"))
                    default = "photo.jpg" if kind == "image" else "document"
                    name = str(part.get("filename") or default)
                    media.append(WAMedia(id=str(part.get("id", "")), filename=name, mime=mime))
                messages.append(
                    WAMessage(
                        id=str(item.get("id", "")),
                        sender=wa_number(str(item.get("from", ""))),
                        received_at=_received(item.get("timestamp")),
                        kind="text"
                        if kind == "text"
                        else "media"
                        if media
                        else "tap"
                        if tap
                        else "other",
                        text=text,
                        media=media,
                        context_id=str((item.get("context") or {}).get("id", "")),
                        tap=tap,
                        forwarded=bool((item.get("context") or {}).get("forwarded")),
                    )
                )
    return messages


# --- PROMPT ---------------------------------------------------------------------------------------


# parse_prompt and assignee live in app.extract.prompt (shared with email, section 21).


# --- Processing -----------------------------------------------------------------------------------


@dataclass
class WaContext:
    services: Services
    wa: WhatsAppClient
    queue: TaskQueue
    gmail: GmailClient | None = None  # v1.4: files kept in the bot mailbox, commands
    sheet_url: str = ""

    @property
    def store(self) -> SheetStore:
        return self.services.store


def _reply(ctx: WaContext, to: str, text: str, task_id: str = "") -> None:
    """Send a text. Messages about one task are remembered (v1.4), so a WhatsApp reply to them,
    or "assign that to …", knows the task."""
    try:
        message_id = ctx.wa.send_text(to, text)
    except Exception as error:  # the state change already happened; a resend would repeat it
        logger.error("wa_reply_failed", extra={"error_type": type(error).__name__})
        return
    if not message_id:
        return
    person = _person(ctx.store, to)
    outbox.record(ctx.store, "WhatsApp", message_id, person.name if person else "", [task_id],
                  "reply")  # fmt: skip
    now = clock.now()
    sent = WaPending(
        key=message_id,
        kind="sent",
        sender=to,
        task_id=task_id,
        status="done",
        created_at=now,
        updated_at=now,
    )
    try:
        ctx.store.edit_wa_pending(lambda rows: rows.append(sent))
    except Exception as error:
        logger.warning("wa_sent_not_recorded", extra={"error_type": type(error).__name__})


def _context_task(ctx: WaContext, message: WAMessage, implicit: bool) -> str | None:
    """The task of the bot message replied to; with `implicit`, else the task of the newest
    message the bot sent this person (if it was about one task, within 24 hours)."""
    rows = [r for r in ctx.store.wa_pending() if r.kind == "sent"]
    if message.context_id:
        replied = next((r for r in rows if r.key == message.context_id), None)
        if replied is not None:
            return replied.task_id or None
        sent = outbox.by_message(ctx.store, message.context_id)  # section 22: cards, notices
        return sent.tasks[0] if sent is not None and len(sent.tasks) == 1 else None
    if not implicit:
        return None
    since = clock.now() - timedelta(hours=CONFIRM_HOURS)
    mine = [r for r in rows if r.sender == message.sender and (r.created_at or since) >= since]
    newest = max(mine, key=lambda r: r.created_at or since, default=None)
    return (newest.task_id or None) if newest else None


def _download(ctx: WaContext, media: list[WAMedia]) -> tuple[list[Attachment], list[str]]:
    """Every file now: Meta's media links expire (v1.4 decision F2)."""
    files: list[Attachment] = []
    failed: list[str] = []
    for item in media:
        try:
            data = ctx.wa.download_media(item.id)
        except Exception as error:
            logger.warning("wa_media_failed", extra={"error_type": type(error).__name__})
            failed.append(item.filename)
            continue
        files.append(Attachment(filename=item.filename, mime=item.mime, data=data))
    return files, failed


def _email_files(ctx: WaContext, person: StaffMember, result: CommandResult) -> str:
    """WhatsApp does not carry files unless Config says so (decision F3): email them instead."""
    if not person.email.strip() or ctx.gmail is None:
        return "\nI have no email address for you to send the files to."
    subject = f"[GRC] {result.task_id} – files"
    text = result.reply
    email = OutgoingEmail(to=[person.email.strip()], subject=subject, text=text, html=text)
    try:
        ctx.gmail.send(with_files(email, result.attachments), ctx.store.config().sender_name)
    except Exception as error:
        logger.error("wa_files_email_failed", extra={"error_type": type(error).__name__})
        return "\nI could not email the files; try again later."
    return "\nThe files are in your email."


def _person(store: SheetStore, sender: str) -> StaffMember | None:
    return next((p for p in store.staff() if sender and p.wa_id == sender), None)


def _ids(row: WaPending) -> list[str]:
    return [part for part in row.message_ids.split(",") if part]


def _seen(rows: list[WaPending], message_id: str) -> bool:
    return any(message_id in _ids(row) for row in rows)


def _add_id(row: WaPending, message_id: str) -> None:
    row.message_ids = ",".join([*_ids(row), message_id])


def _open_draft(rows: list[WaPending], sender: str, now: datetime) -> WaPending | None:
    """The sender's draft still in its window. An older open draft (its logging failed and waits
    for a retry) takes no new messages, so an unrelated request never joins it."""
    since = now - timedelta(seconds=2 * WAIT_SECONDS)
    return next(
        (
            r
            for r in rows
            if r.kind == "draft"
            and r.sender == sender
            and r.status == "open"
            and (r.created_at is None or r.created_at >= since)
        ),
        None,
    )


def _open_confirm(rows: list[WaPending], sender: str, now: datetime) -> WaPending | None:
    since = now - timedelta(hours=CONFIRM_HOURS)
    candidates = [
        r
        for r in rows
        if r.kind == "confirm"
        and r.sender == sender
        and r.status == "open"
        and r.created_at is not None
        and r.created_at >= since
    ]
    return max(candidates, key=lambda r: r.created_at or now, default=None)


def handle_task(payload: dict[str, Any], ctx: WaContext) -> str:
    """One Cloud Tasks call. Returns an outcome code for the log."""
    kind = payload.get("kind")
    if kind == "message":
        return handle_message(WAMessage.model_validate(payload.get("message") or {}), ctx)
    if kind == "finalize":
        return finalize(str(payload.get("key", "")), ctx)
    return "unknown_kind"


def handle_message(message: WAMessage, ctx: WaContext, now: datetime | None = None) -> str:
    now = now or clock.now()
    store = ctx.store
    person = _person(store, message.sender)
    if person is None:
        _reply(ctx, message.sender, NOT_REGISTERED_TEXT)
        return "not_registered"
    from app import wa_ui  # section 22: buttons, lists and short questions

    wa_ui.touch_window(store, person.name, now)
    if message.kind in ("text", "media") and progress.already_processed(store, message.id):
        # the same answer delivered again (QA6-B10); taps have their own "Already done."
        logger.info("wa_duplicate", extra={"kind": message.kind})
        return "duplicate"
    if message.kind == "tap":
        if ctx.gmail is None:
            _reply(ctx, message.sender, "Tombol belum bisa dipakai. Coba lagi nanti.")
            return "tap_unavailable"
        if message.tap.startswith("cf:"):  # Ya / Ubah / Batal on a proposed change
            return _confirm_answer(message.tap.removeprefix("cf:"), person, ctx, now, message.id)
        return wa_ui.handle_tap(message, person, ctx, now)
    if message.kind in ("text", "media") and ctx.gmail is not None:
        if replies.pending_confirm(store, person.name, "WhatsApp", now) is not None:
            typed = message.text.strip()
            if replies.is_yes(typed) and not message.media:
                return _confirm_answer("yes", person, ctx, now, message.id)
            if replies.is_no(typed) and not message.media:
                return _confirm_answer("no", person, ctx, now, message.id)
            replies.drop_confirm(store, person.name)  # anything else replaces it ("Ubah")
        convo, gone = wa_ui.take_conversation(store, person.name, now)
        if convo is not None:
            files, _ = _download(ctx, message.media)
            return wa_ui.handle_answer(message, person, ctx, convo, files)
        if gone is not None:
            wa_ui.expired(ctx, person, gone)  # then the message is handled as usual
    text = message.text.strip()
    if message.kind == "text":
        command = text.lower().strip(" .!?")
        if command in {"help", "/help", "menu"}:
            _reply(ctx, message.sender, HELP_TEXT)
            return "help"
        if command in {"my tasks", "my task", "/mytasks", "tugas saya"}:
            _reply(ctx, message.sender, person_tasks_text(ctx.services, person))
            return "my_tasks"
        prompt = parse_prompt(text)
        if prompt is not None:
            return _handle_prompt(message, prompt, ctx, now)
        if person.role == "Manager" and not message.forwarded and ctx.gmail is not None:
            edited = _manager_edit(message, person, ctx, now)  # section 29
            if edited is not None:
                return edited
        # section 27 before the deadline YES: "ya" replying to the assignment accepts (QA-A5)
        answered = _acceptance_answer(message, person, ctx) if message.context_id else None
        if answered is None:
            answered = _deadline_answer(message, text, ctx, now)
        if answered is not None:
            return answered
    if message.kind == "other":
        _reply(ctx, message.sender, UNSUPPORTED_TEXT)
        return "unsupported"
    if message.kind in ("text", "media") and ctx.gmail is not None:
        handled = _handle_reply(message, person, ctx, now)
        if handled is not None:
            return handled
    return _add_to_draft(message, ctx, now)


# --- Typed replies (DESIGN section 22, part C) ---------------------------------------------------

CONFIRM_BUTTONS = [("cf:yes", "Ya"), ("cf:edit", "Ubah"), ("cf:no", "Batal")]


def _manager_edit(
    message: WAMessage, person: StaffMember, ctx: WaContext, now: datetime
) -> str | None:
    """The Manager changes Master, Staff or Config by prompt (DESIGN section 29): rules or AI,
    checked by code, shown before → after with [Ya] [Ubah] [Batal]. None: not an edit."""
    from app import sheet_edit
    from app.extract.clean import mask_text

    store = ctx.store
    text = message.text.strip()
    if not text or _open_draft(store.wa_pending(), message.sender, now) is not None:
        return None  # inside a request's 30-second window: it joins the draft
    if parse_command(text, has_context=bool(message.context_id)) is not None:
        return None  # a command, not an edit (QA6-C9)
    changes = sheet_edit.by_rules(text)
    config = store.config()
    if changes is None and config.ai_provider != "Off":
        masked = mask_text(text, mask_emails=config.mask_emails_for_ai)
        reading = sheet_edit.by_ai(ctx.services.ai, masked, store, now.date())
        if reading is not None and reading.is_edit:
            changes = reading.changes
    if not changes:
        return None
    good, problems = sheet_edit.check(changes, store, now.date(), person.name)
    if not good:
        _reply(ctx, message.sender, "Tidak bisa diubah: " + "; ".join(problems) + ".")
        return "edit_refused"
    pending = replies.Pending("sheet_edit", None, sheet_edit.dump(good), message.id)
    if not replies.propose(store, person.name, "WhatsApp", pending, now):
        _reply(ctx, message.sender, "Belum bisa menyimpan konfirmasi (tab _conversations "
               "belum ada). Tidak ada yang diubah.")  # fmt: skip
        return "reply_no_confirm_tab"
    body = "Ubah sheet:\n" + sheet_edit.preview(good)
    if problems:
        body += "\nTidak diubah: " + "; ".join(problems)
    try:
        message_id = ctx.wa.send_buttons(message.sender, body[:1000] + "\nBenar?", CONFIRM_BUTTONS)
        outbox.record(store, "WhatsApp", message_id, person.name, [""], "confirm")
    except Exception as error:
        logger.error("wa_confirm_failed", extra={"error_type": type(error).__name__})
    return "edit_proposed"


def _acceptance_answer(message: WAMessage, person: StaffMember, ctx: WaContext) -> str | None:
    """Section 27: "ya" / "tidak bisa, cuti" typed in reply to the Doer's assignment message."""
    from app import acceptance

    if message.media:
        return None
    linked = _context_task(ctx, message, implicit=False)
    task = next((t for t in ctx.store.tasks() if t.id == linked), None) if linked else None
    if task is None or not acceptance.pending(task):
        return None
    answer = acceptance.answer_in(message.text.strip())
    if answer is None or task.doer.strip().casefold() != person.name.casefold():
        return None
    return _run_now(message, person, ctx, Command(answer[0], task.id, answer[1]))


def _handle_reply(
    message: WAMessage, person: StaffMember, ctx: WaContext, now: datetime
) -> str | None:
    """A typed update, question or command: AI first, rules as fallback, changes confirmed.
    None: the message is intake (a forwarded message, a file not replying to anything, text
    from someone with no open tasks, the AI's `request`, or nothing understood that was not a
    reply to a bot message)."""
    from app import wa_ui

    store = ctx.store
    text = message.text.strip()
    if message.forwarded or not text:
        return None
    if _open_draft(store.wa_pending(), message.sender, now) is not None:
        return None  # inside a request's 30-second window: it joins the draft
    linked = _context_task(ctx, message, implicit=False) if message.context_id else None
    replied_to_bot = bool(message.context_id) and (
        linked is not None or outbox.by_message(store, message.context_id) is not None
    )
    if message.media and not (linked or replied_to_bot or task_id_in(text)):
        return None  # a file with a caption, not about a task: a new request
    all_tasks = [t for t in store.tasks() if t.id]
    staff = store.staff()
    mine = wa_ui.my_tasks(person, all_tasks, staff)
    if not mine and not replied_to_bot and parse_command(text) is None:
        return None
    config = store.config()
    understood = replies.understand(
        text, person, mine, linked, ctx.services.ai, config.ai_provider != "Off",
        config.mask_emails_for_ai, now.date(), has_files=bool(message.media),
    )  # fmt: skip
    if understood.ai_error:  # C5: counted for the Manager's 10:15 summary
        from app import ai_health

        ai_health.record(ctx.services.store, understood.ai_error)
    command = understood.command
    if understood.kind == "pick" and command is not None and command.name == "assign":
        implicit = _context_task(ctx, message, implicit=True)  # "assign that to Cia" (A1)
        if implicit:
            command = Command("assign", implicit, command.value)
            understood = replies.Understanding("change", command, implicit, understood.via)
    kind = understood.kind
    if kind == "request":
        return None
    if kind == "nothing":
        if not replied_to_bot:
            return None
        _reply(ctx, message.sender, "Maaf, saya belum paham. " + REPLY_HELP, linked or "")
        return "reply_not_understood"
    if kind == "help":
        _reply(ctx, message.sender, HELP_TEXT)
        return "help"
    if kind == "list":
        wa_ui.send_task_list(ctx, person, mine, now.date(), "Tugas Anda (pilih satu):")
        return "reply_list"
    if kind == "pick":
        wa_ui.send_task_list(ctx, person, mine, now.date(),
                             "Tugas yang mana? Pilih, lalu kirim lagi.")  # fmt: skip
        return "reply_pick"
    if kind == "question":
        task = next((t for t in all_tasks if t.id == understood.task_id), None)
        _reply(
            ctx, message.sender, replies.answer(task, staff, now.date()), task.id if task else ""
        )
        return "reply_question"
    if kind == "ask":
        task_id = understood.task_id or ""
        if wa_ui.start_conversation(store, person.name, understood.step, task_id, now):  # type: ignore[arg-type]
            _reply(ctx, message.sender, wa_ui.QUESTIONS[understood.step].format(task=task_id),
                   task_id)  # fmt: skip
            return f"reply_ask_{understood.step}"
        return None
    assert command is not None
    if kind == "now" or not replies.needs_confirmation(command):
        return _run_now(message, person, ctx, command, at_once=kind == "now"
                        and replies.needs_confirmation(command))  # fmt: skip
    task = next((t for t in all_tasks if t.id == command.task_id), None)
    if task is not None:  # C13/C14: a change that would be refused is answered now, no preview
        problem = refusal(command, task, person, staff, now.date())
        if problem:
            _reply(ctx, message.sender, problem, task.id)
            return "reply_refused"
    names = [m.filename for m in message.media]
    pending = replies.Pending(
        command.name, command.task_id, command.value, message.id,
        [m.model_dump() for m in message.media], before=replies.snapshot(task),
    )  # fmt: skip
    if not replies.propose(store, person.name, "WhatsApp", pending, now):
        _reply(ctx, message.sender, "Belum bisa menyimpan konfirmasi (tab _conversations "
               "belum ada). Tidak ada yang diubah.")  # fmt: skip
        return "reply_no_confirm_tab"
    body = f"{replies.describe(command, task, names)}\nBenar?"
    try:
        message_id = ctx.wa.send_buttons(message.sender, body, CONFIRM_BUTTONS)
        outbox.record(store, "WhatsApp", message_id, person.name, [command.task_id or ""],
                      "confirm")  # fmt: skip
    except Exception as error:
        logger.error("wa_confirm_failed", extra={"error_type": type(error).__name__})
    return f"confirm_{command.name}"


def _run_now(
    message: WAMessage,
    person: StaffMember,
    ctx: WaContext,
    command: Command,
    at_once: bool = False,
) -> str:
    files, failed = _download(ctx, message.media)
    result = run_command(
        command,
        CommandContext(store=ctx.store, gmail=ctx.gmail, actor=person, channel="WhatsApp",
                       sheet_url=ctx.sheet_url, files=files, context_task_id=command.task_id,
                       message_id=message.id, wa=ctx.wa,  # type: ignore[arg-type]
                       at_once=at_once),
    )  # fmt: skip
    reply = result.reply
    if failed:
        reply += "\nI could not download: " + ", ".join(failed) + ". Please send it again."
    if result.attachments:
        reply += _email_files(ctx, person, result)
    _reply(ctx, message.sender, reply, result.task_id or "")
    return f"command_{command.name}"


def _confirm_answer(
    answer: str, person: StaffMember, ctx: WaContext, now: datetime, answer_id: str = ""
) -> str:
    """Ya: apply the proposed change; Ubah: drop it and ask for the right one; Batal: drop it.
    `answer_id`: the Ya message itself; one delivered again confirms nothing new (QA-B7)."""
    store = ctx.store
    if answer_id and progress.already_processed(store, answer_id):
        logger.info("confirm_duplicate", extra={"kind": answer})
        return "confirm_duplicate"
    convo = replies.pending_confirm(store, person.name, "WhatsApp", now)
    if convo is None:
        _reply(ctx, person.wa_id, "Tidak ada perubahan yang menunggu (sudah kedaluwarsa?).")
        return "confirm_none"
    replies.drop_confirm(store, person.name)
    pending = replies.Pending.load(convo.value)
    if answer == "no":
        _reply(ctx, person.wa_id, "Dibatalkan. Tidak ada yang diubah.", pending.task_id or "")
        return "confirm_cancelled"
    if answer == "edit":
        _reply(ctx, person.wa_id, "Ketik perubahan yang benar.", pending.task_id or "")
        return "confirm_edit"
    task = next((t for t in store.tasks() if t.id == pending.task_id), None)
    if moved := replies.changed_since(pending, task):  # a late Ya never overwrites (s. 32)
        text = (f"{pending.task_id} sudah berubah sejak ditanyakan ({moved}), jadi tidak ada "
                "yang disimpan. Kirim lagi kalau masih perlu.")  # fmt: skip
        _reply(ctx, person.wa_id, text, pending.task_id or "")
        return "confirm_stale"
    media = [WAMedia.model_validate(item) for item in pending.media]
    files, failed = _download(ctx, media)
    result = run_command(
        pending.command(),
        CommandContext(store=store, gmail=ctx.gmail, actor=person, channel="WhatsApp",  # type: ignore[arg-type]
                       sheet_url=ctx.sheet_url, files=files, context_task_id=pending.task_id,
                       message_id=f"{pending.message_id} {answer_id}".strip(), wa=ctx.wa),
    )  # fmt: skip
    reply = result.reply
    if failed:
        reply += "\nI could not download: " + ", ".join(failed) + ". Please send it again."
    if result.attachments:
        reply += _email_files(ctx, person, result)
    _reply(ctx, person.wa_id, reply, result.task_id or "")
    return f"confirmed_{pending.name}"


REPLY_HELP = (
    "Contoh: *70%*, *G-0012 selesai* (dengan file), *minta mundur ke 20 Nov*, "
    "*lagi stuck nunggu data*, *besok aja ingetin*, atau ketuk *Lihat tugas*."
)


def _add_to_draft(message: WAMessage, ctx: WaContext, now: datetime) -> str:
    text = message.text.strip()
    prompt = parse_prompt(text) or ""  # a file whose caption is a PROMPT
    if prompt:
        text = ""

    def edit(rows: list[WaPending]) -> tuple[str, str | None]:
        if _seen(rows, message.id):
            return "duplicate", None
        media = [item.model_dump() for item in message.media]
        draft = _open_draft(rows, message.sender, now)
        if draft is not None:
            draft.text = "\n\n".join(part for part in (draft.text, text) if part)
            draft.prompt = "\n".join(part for part in (draft.prompt, prompt) if part)
            draft.media = json.dumps([*json.loads(draft.media or "[]"), *media])
            _add_id(draft, message.id)
            draft.updated_at = now
            return "draft_joined", None
        rows.append(
            WaPending(
                key=message.id,
                kind="draft",
                sender=message.sender,
                text=text,
                prompt=prompt,
                media=json.dumps(media),
                message_ids=message.id,
                status="open",
                created_at=now,
                updated_at=now,
            )
        )
        return "draft_opened", message.id

    outcome, key = ctx.store.edit_wa_pending(edit)
    if key is not None:
        _schedule_finalize(ctx, key)
        _reply(ctx, message.sender, ACK_TEXT)
    return outcome


def _schedule_finalize(ctx: WaContext, key: str) -> None:
    try:
        ctx.queue.enqueue({"kind": "finalize", "key": key}, delay_seconds=WAIT_SECONDS)
    except Exception as error:  # /jobs/wa-drafts logs the draft within minutes (D15)
        logger.error("wa_finalize_enqueue_failed", extra={"error_type": type(error).__name__})


def _handle_prompt(message: WAMessage, prompt: str, ctx: WaContext, now: datetime) -> str:
    def edit(rows: list[WaPending]) -> tuple[str, str]:
        if _seen(rows, message.id):
            return "duplicate", ""
        draft = _open_draft(rows, message.sender, now)
        if draft is not None:
            draft.prompt = "\n".join(part for part in (draft.prompt, prompt) if part)
            _add_id(draft, message.id)
            draft.updated_at = now
            return "prompt", ""
        recent = _open_confirm(rows, message.sender, now)
        if (
            recent
            and recent.created_at
            and recent.created_at >= now - timedelta(minutes=LATE_PROMPT_MINUTES)
        ):
            _add_id(recent, message.id)
            return "late_prompt", recent.task_id
        # The request may still be on its way (Cloud Tasks does not keep order): wait for it.
        rows.append(
            WaPending(
                key=message.id,
                kind="draft",
                sender=message.sender,
                prompt=prompt,
                media="[]",
                message_ids=message.id,
                status="open",
                created_at=now,
                updated_at=now,
            )
        )
        return "prompt_first", message.id

    outcome, value = ctx.store.edit_wa_pending(edit)
    if outcome == "prompt":
        _reply(ctx, message.sender, "PROMPT noted. I'll apply it when I log your request.")
    elif outcome == "prompt_first":
        _schedule_finalize(ctx, value)
        _reply(
            ctx,
            message.sender,
            f"PROMPT noted. Forward the request now; I'll log both in {WAIT_SECONDS} seconds.",
        )
    elif outcome == "late_prompt":
        _reply(ctx, message.sender, _apply_late_prompt(value, prompt, ctx, now, message.sender))
    return outcome


def _apply_late_prompt(
    task_id: str, prompt: str, ctx: WaContext, now: datetime, sender: str = ""
) -> str:
    """A PROMPT that arrived just after its request was logged: apply it to that task. As for
    any PROMPT (section 26), only a Manager or full-time staff assigns, and then it starts."""
    store = ctx.store
    store.load()
    task = next((t for t in store.tasks() if t.id == task_id), None)
    if task is None:
        return "I couldn't find the task to apply that PROMPT to."
    if task.status != "Proposed":
        return f"{task_id} is already approved; ask the GRC manager to change it."
    notes = "\n".join(part for part in (task.notes, f"Sender's PROMPT: {prompt}") if part)
    changes: dict[str, Any] = {"Notes": notes, "Last updated": now}
    person = _person(store, sender) if sender else None
    if person is None or not person.can_assign:
        store.update_task(task_id, changes)
        _audit(store, task_id, "PROMPT added", "Notes", "", "Sender's PROMPT added")
        return (f"Added your PROMPT to {task_id} as a note: only a Manager or full-time staff "
                "can assign work. Still waiting for manager approval.")  # fmt: skip
    replies: list[str] = []
    audits: list[tuple[str, str, str]] = []
    flags = list(task.flags)
    sender_person = _person(store, sender) if sender else None
    prompt = me_is(prompt, sender_person)  # "assign this to me" (section 26)
    decision = decide_prompt(prompt, now.date(), store.staff(), ctx.services.ai)
    name = decision.owner
    flags += [f for f in decision.flags if "not found" not in f and "couldn't read" not in f]
    if not name and any("not found" in f or "couldn't read" in f for f in decision.flags):
        replies.append("I couldn't tell who to assign it to, so the owner is unchanged.")
    if decision.reviewer is None and any("reviewer" in f for f in decision.flags):
        replies.append("I couldn't find the reviewer in the Staff tab.")
    if name:
        current = RouteResult(
            owner=task.owner or None,
            division=task.division or None,
            catalog_id=task.catalog_id or None,
            rule=5,
            note=task.routing_note,
        )
        due = decision.due or task.due_date
        routed = sender_assignment(current, name, store.staff(), now.date(), due)
        flags = [f for f in flags if f != NEEDS_REVIEW_FLAG] + routed.flags
        changes.update(
            {
                "Owner": routed.owner,
                "Doer": routed.doer or routed.owner,
                "Division": routed.division or task.division,
                "Routing note": routed.note,
            }
        )
        replies.append(f"owner is now {routed.owner}")
        audits.append(("Owner", task.owner, str(routed.owner)))
        doer = routed.doer or routed.owner or ""
        hold = assignment_hold(person, find_person(doer, store.staff()))
        if hold is None and not prompt_unsure(flags):
            # sections 26-27: as for any PROMPT; the change job emails the files (QA6-A3)
            if "Acceptance" in store.master_header() and doer.casefold() != person.name.casefold():
                changes["Acceptance"] = "Pending"
                audits.append(("Acceptance", task.acceptance, "Pending"))
            else:
                changes["Status"] = "Not Started"
                if "Acceptance" in store.master_header():
                    changes["Acceptance"] = "Accepted"
                audits.append(("Status", task.status, "Not Started"))
    if decision.reviewer:
        changes.update({"Reviewer": decision.reviewer, "Needs review": "Yes"})
        replies.append(f"reviewer is {decision.reviewer}")
        audits.append(("Reviewer", task.reviewer, decision.reviewer))
    if decision.due is not None:
        flags = [f for f in flags if f not in (DEADLINE_FLAG, DEFAULT_DUE_FLAG)]
        changes["Due date"] = decision.due
        replies.append(f"due {_day(decision.due)}")
        audits.append(("Due date", _day(task.due_date), _day(decision.due)))
        store.edit_wa_pending(lambda rows: _close_question(rows, task_id, now))
    changes["Flag"] = "; ".join(dict.fromkeys(flags))
    store.update_task(task_id, changes)
    for field, old, new in audits or [("Notes", "", "Sender's PROMPT added")]:
        _audit(store, task_id, "PROMPT applied", field, old, new)
    done = [part for part in replies if not part.startswith("I couldn't")]
    problems = [part for part in replies if part.startswith("I couldn't")]
    reply = f"Updated {task_id}: " + ", ".join(done) + "." if done else ""
    reply = reply or f"Added your PROMPT to {task_id} as a note."
    if changes.get("Acceptance") == "Pending":
        doer = changes.get("Doer") or task.doer
        tail = f"{doer} gets the assignment email with the files and is asked YES or NO."
    elif changes.get("Status") == "Not Started":
        doer = changes.get("Doer") or task.doer
        tail = f"Started: {doer} gets the assignment email with the files within a few minutes."
    else:
        tail = "Still waiting for manager approval."
    return " ".join([reply, *problems, tail])


def _close_question(rows: list[WaPending], task_id: str, now: datetime) -> None:
    """The sender set the deadline in a PROMPT: the "Reply YES" question no longer applies."""
    for row in rows:
        if row.kind == "confirm" and row.task_id == task_id and row.status == "open":
            row.status = "done"
            row.updated_at = now


def _deadline_answer(message: WAMessage, text: str, ctx: WaContext, now: datetime) -> str | None:
    """YES or a date in reply to the deadline question; None if the message is something else."""
    if len(text) > 60:
        return None
    is_yes = text.lower().strip(" .!?") in _YES
    hits = [] if is_yes else find_dates(text, now.date())
    if hits:
        # Mostly a date ("20/11/2026", "no, Jumat 20 Nov"): not a new request that has a date in it.
        first = min(hits, key=lambda hit: hit.start)
        rest = (text[: first.start] + " " + text[first.end :]).split()
        if len(rest) > 3:
            hits = []
    if not is_yes and not hits:
        return None

    def edit(rows: list[WaPending]) -> str | None:
        confirm = _open_confirm(rows, message.sender, now)
        # During a 30-second window the message belongs to the draft, not to an older question.
        if confirm is None or _seen(rows, message.id) or _open_draft(rows, message.sender, now):
            return None
        confirm.status = "done"
        confirm.updated_at = now
        _add_id(confirm, message.id)
        return confirm.task_id

    task_id = ctx.store.edit_wa_pending(edit)
    if task_id is None:
        has_draft = _open_draft(ctx.store.wa_pending(), message.sender, now) is not None
        if is_yes and not has_draft:
            _reply(ctx, message.sender, NOTHING_TO_CONFIRM_TEXT)
            return "nothing_to_confirm"
        return None  # part of the open draft, or a date with no question open: a request
    store = ctx.store
    store.load()
    task = next((t for t in store.tasks() if t.id == task_id), None)
    if task is None:
        return "confirm_task_missing"
    flags = "; ".join(f for f in task.flags if f not in (DEADLINE_FLAG, DEFAULT_DUE_FLAG))
    if is_yes:
        store.update_task(task_id, {"Flag": flags, "Last updated": now})
        _audit(store, task_id, "Deadline confirmed", "Due date", "", _day(task.due_date))
        _reply(ctx, message.sender, f"Thanks. {task_id} due {_day(task.due_date)} confirmed.")
        return "confirmed"
    new_due = min(hits, key=lambda hit: hit.start).value
    store.update_task(task_id, {"Due date": new_due, "Flag": flags, "Last updated": now})
    _audit(store, task_id, "Deadline corrected", "Due date", _day(task.due_date), _day(new_due))
    _reply(ctx, message.sender, f"Updated {task_id}: due {_day(new_due)}.")
    return "date_changed"


def _day(value: Any) -> str:
    return f"{value:%a %d %b %Y}" if value else "not set"


def _audit(store: SheetStore, task_id: str, action: str, field: str, old: str, new: str) -> None:
    try:
        store.append_audit(
            [
                AuditEntry(
                    timestamp=clock.now(),
                    user=SERVICE_USER,
                    task_id=task_id,
                    action=action,
                    field=field,
                    old_value=old,
                    new_value=new,
                    reason="Sender on WhatsApp",
                )
            ]
        )
    except Exception as error:
        logger.error(
            "audit_write_failed", extra={"task_id": task_id, "error_type": type(error).__name__}
        )


def finalize(key: str, ctx: WaContext, now: datetime | None = None) -> str:
    """Turn the draft `key` into one request. Raises on failure, so Cloud Tasks retries."""
    now = now or clock.now()
    store = ctx.store

    def claim(rows: list[WaPending]) -> WaPending | None:
        draft = next((r for r in rows if r.key == key and r.kind == "draft"), None)
        if draft is None or draft.status == "done":
            return None
        stuck_since = now - timedelta(seconds=STUCK_SECONDS)
        if draft.status == "processing" and (draft.updated_at or now) > stuck_since:
            return None
        draft.status = "processing"
        draft.updated_at = now
        return draft.model_copy()

    draft = store.edit_wa_pending(claim)
    if draft is None:
        return "skipped"
    try:
        result = _log_draft(draft, ctx, now)
    except Exception:
        # Back to open: the Cloud Tasks retry or /jobs/wa-drafts logs it later (D15).
        store.edit_wa_pending(lambda rows: _set_status(rows, key, "open", now))
        raise
    store.edit_wa_pending(lambda rows: _set_status(rows, key, "done", now, result))
    return "logged" if result else "prompt_only"


def _set_status(
    rows: list[WaPending],
    key: str,
    status: Literal["open", "done"],
    now: datetime,
    task_id: str = "",
) -> None:
    for row in rows:
        if row.key == key and row.kind == "draft":
            row.status = status
            row.updated_at = now
            row.task_id = task_id or row.task_id


def _log_draft(draft: WaPending, ctx: WaContext, now: datetime) -> str:
    """process_request for a claimed draft; returns the task ID ("" for a PROMPT alone)."""
    store = ctx.store
    store.load()
    media = [WAMedia.model_validate(item) for item in json.loads(draft.media or "[]")]
    if not draft.text.strip() and not media:
        _reply(
            ctx,
            draft.sender,
            "I got a PROMPT but no request. Forward the request, then the "
            "PROMPT within 30 seconds.",
        )
        return ""
    person = _person(store, draft.sender)
    attachments, failed = _download(ctx, media)
    raw = RawRequest(
        source="WhatsApp",
        source_id=draft.key,
        received_at=draft.created_at or now,
        body_text=draft.text,
        sender_name=person.name if person else "",
        sender_email=person.email if person else "",
        attachments=attachments,
        submitted_by=(person.email or person.name) if person else "WhatsApp",
        assign_to=assignee(draft.prompt),
        sender_note=draft.prompt,
    )
    result = process_request(raw, ctx.services)
    # A deadline typed in the PROMPT is the sender's own: no "Reply YES" question (section 21).
    ask = result.created and not result.due_from_prompt
    if ask:
        flags = "; ".join(dict.fromkeys([*result.flags, DEADLINE_FLAG]))
        store.update_task(result.task_id, {"Flag": flags})
    if result.created:  # files are kept whether or not the deadline is asked (QA-A6)
        stored = [a for a in attachments if a.data]
        if stored and ctx.gmail is not None:  # kept in the bot mailbox (v1.4 decision F2)
            try:
                ctx.gmail.store_files(result.task_id, stored)
            except Exception as error:
                logger.error(
                    "wa_files_not_kept",
                    extra={"task_id": result.task_id, "error_type": type(error).__name__},
                )
    _reply(ctx, draft.sender, _logged_reply(result, failed, ask), result.task_id)
    if ask:
        store.edit_wa_pending(lambda rows: _ask_deadline(rows, draft.sender, result.task_id, now))
    return result.task_id


def _logged_reply(result: TaskResult, failed: list[str], ask: bool = True) -> str:
    due = _day(result.due_date)
    if not result.created:
        question = ""
    elif not ask:
        question = f"\n\nDeadline: {due}, as in your PROMPT."
    elif DEFAULT_DUE_FLAG in result.flags:
        question = (
            f"\n\nNo deadline found, so I set {due}. Reply *YES* to keep it, or send the "
            "correct date (e.g. 20/11/2026)."
        )
    else:
        question = (
            f"\n\nDeadline: {due}. Reply *YES* if correct, or send the correct date "
            "(e.g. 20/11/2026)."
        )
    text = logged_text(result, failed).replace(
        "Please drop the file(s) in the Files link above.", "Please email the file(s) to the bot."
    )
    return text + question


def _ask_deadline(rows: list[WaPending], sender: str, task_id: str, now: datetime) -> None:
    for row in rows:  # only the newest question per sender is answerable
        if row.kind == "confirm" and row.sender == sender and row.status == "open":
            row.status = "done"
            row.updated_at = now
    rows.append(
        WaPending(
            key=f"confirm:{task_id}",
            kind="confirm",
            sender=sender,
            task_id=task_id,
            status="open",
            created_at=now,
            updated_at=now,
        )
    )


# --- Jobs -----------------------------------------------------------------------------------------


class WaDraftsRun(BaseModel):  # counts only
    finalized: int = 0
    failed: int = 0
    pruned: int = 0


def run_wa_drafts(ctx: WaContext, now: datetime | None = None) -> WaDraftsRun:
    """Safety net (D15): log drafts whose finalize task never ran; prune finished rows."""
    now = now or clock.now()
    run = WaDraftsRun()
    stale = now - timedelta(seconds=STALE_DRAFT_SECONDS)
    stuck = now - timedelta(seconds=STUCK_SECONDS)
    for row in ctx.store.wa_pending():
        if row.kind != "draft":
            continue
        overdue = (row.status == "open" and (row.created_at or now) <= stale) or (
            row.status == "processing" and (row.updated_at or now) <= stuck
        )
        if not overdue:
            continue
        try:
            if finalize(row.key, ctx, now) != "skipped":
                run.finalized += 1
        except Exception as error:
            run.failed += 1
            logger.error("wa_draft_failed", extra={"error_type": type(error).__name__})

    keep_after = now - timedelta(days=KEEP_DAYS)
    expired = now - timedelta(hours=CONFIRM_HOURS)

    def prune(rows: list[WaPending]) -> int:
        before = len(rows)
        rows[:] = [
            r
            for r in rows
            if not (r.status == "done" and (r.updated_at or now) < keep_after)
            and not (r.kind == "confirm" and r.status == "open" and (r.created_at or now) < expired)
        ]
        return before - len(rows)

    run.pruned = ctx.store.edit_wa_pending(prune)
    logger.info("wa_drafts_run", extra={f"n_{k}": v for k, v in run.model_dump().items()})
    return run
