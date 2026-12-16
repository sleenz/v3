"""Typed replies: AI first, rules as fallback, nothing written without confirmation (DESIGN 22 C).

Shared by WhatsApp and email. `understand()` turns one typed message into a proposed command,
a question, a list or help request, a new request (WhatsApp intake), or nothing:
- the task: the message the person replied to (WhatsApp `context.id` or email thread → `_outbox`),
  else a task ID in the text, else the AI's `task_id`, else the person's only open task;
- the AI (`app/extract/reply.py`) reads intent, progress, note and date; when it is off, fails,
  returns invalid JSON or is under 0.6 confident, the section 19 parser decides;
- a change is proposed, never applied: it waits in `_conversations` (step `confirm`, until
  Config `Confirm window (minutes)`, blank = Workday end on the next working day)
  until the person answers Ya / YES. Questions are answered from the Sheet at once.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Literal

from app.commands import Command, parse_command, progress_fraction, task_id_in
from app.extract.ai import AIProvider
from app.extract.clean import mask_text
from app.extract.reply import ReplyReading, TaskLine, read_reply
from app.lifecycle import CHANGES, task_status
from app.models import CONVERSATIONS, AppConfig, Channel, Conversation, StaffMember, Task
from app.sheets import SchemaError, SheetStore

Kind = Literal["change", "ask", "pick", "question", "list", "help", "request", "nothing", "now"]
AT_ONCE_CONFIDENCE = (
    0.70  # from here an AI reading of a reply in a task's thread is applied at once
)
KEEP_EXPIRED = timedelta(days=1)  # an expired question is kept this long for a clear late answer


def confirm_expiry(now: datetime, config: AppConfig) -> datetime:
    """When a question asked now expires: Config `Confirm window (minutes)`, or, blank, at
    Workday end (19:00) on the next working day (holidays skipped)."""
    if config.confirm_window_minutes:
        return now + timedelta(minutes=config.confirm_window_minutes)
    from app.reminders import next_workday

    day = next_workday(now.date(), config.holidays)
    return datetime.combine(day, config.workday_end, tzinfo=now.tzinfo)


YES_WORDS = frozenset(
    {"ya", "yes", "y", "ok", "oke", "okay", "okey", "yep", "yup", "sure", "iya", "betul", "benar",
     "confirm", "setuju"}
)  # fmt: skip
NO_WORDS = frozenset({"batal", "no", "tidak", "cancel", "gak", "nggak", "jangan"})
_HALF = re.compile(r"^(?:udah\s+|sudah\s+)?(?:setengah(?:\s+jalan)?|half(?:\s*way)?)$", re.I)
_HELP = frozenset({"help", "bantuan", "menu", "/help", "tolong"})


@dataclass
class Understanding:
    kind: Kind
    command: Command | None = None
    task_id: str | None = None
    via: Literal["ai", "rules"] = "rules"
    step: str = ""  # for kind "ask": the question to start (blocked_reason, extension_date, …)
    ai_text: str = ""
    guessed: bool = False  # the task is only the person's one open task (nothing named it)
    ai_error: str = ""  # the AI failed on this message (C5 alert)


@dataclass
class Pending:
    """A proposed change waiting for confirmation (stored as JSON in `_conversations.Value`)."""

    name: str
    task_id: str | None
    value: str = ""
    message_id: str = ""  # the message that asked for it (dedupe and ProgressLog)
    media: list[dict[str, str]] = field(default_factory=list)  # WhatsApp files to fetch on Ya
    email_id: str = ""  # the email whose attachments go with it
    thread_id: str = ""  # email: the YES must come in this thread (QA6-C1)
    intake: bool = False  # a new email read as an update: NO logs it as a request (s. 24)
    before: dict[str, str] = field(default_factory=dict)  # the task when asked (section 32)

    def command(self) -> Command:
        return Command(self.name, self.task_id, self.value)  # type: ignore[arg-type]

    def dump(self) -> str:
        return json.dumps(self.__dict__, ensure_ascii=False)

    @classmethod
    def load(cls, text: str) -> Pending:
        return cls(**json.loads(text))


def _pct(task: Task) -> int:
    value = task.progress_value
    return round(value * 100) if value is not None else 0


def snapshot(task: Task | None) -> dict[str, str]:
    """What a YES must still find on the task (section 32): Status, Progress, Doer, Due date."""
    if task is None:
        return {}
    due = f"{task.due_date:%d %b %Y}" if task.due_date else ""
    return {"Status": task.status, "Progress": f"{_pct(task)}%", "Doer": task.doer, "Due date": due}


def changed_since(pending: Pending, task: Task | None) -> str:
    """What changed on the task since the question was asked ("" when nothing did): a YES then
    saves nothing, so a late YES never overwrites someone else's change."""
    if not pending.before or task is None:
        return ""
    now = snapshot(task)
    return "; ".join(
        f"{field_name} {old or '(blank)'} → {now.get(field_name) or '(blank)'}"
        for field_name, old in pending.before.items()
        if now.get(field_name, old) != old
    )


def task_lines(tasks: list[Task]) -> list[TaskLine]:
    return [
        TaskLine(
            id=t.id,
            title=t.title,
            due=t.due_date,
            status=t.status,
            progress=_pct(t),
            needs_review=t.review_needed,
        )
        for t in tasks
    ]


def _from_reading(
    reading: ReplyReading,
    task_id: str | None,
    tasks: dict[str, Task],
    has_files: bool,
    thread_kind: str = "",
    sure_of_task: bool = False,
) -> Understanding:
    intent = reading.intent
    via: Literal["ai"] = "ai"
    if intent in ("list", "help", "request"):
        return Understanding(intent, via=via, ai_text=reading.reply_to_user)
    if intent == "question":
        return Understanding("question", task_id=task_id, via=via)
    if intent == "unknown":
        return Understanding("nothing", task_id=task_id, via=via)
    if task_id is None:
        return Understanding("pick", via=via)
    task = tasks.get(task_id)
    note = (reading.note or "").strip()
    if intent == "progress":
        if reading.progress is None:
            return Understanding("nothing", task_id=task_id, via=via)
        command = Command("progress", task_id, str(reading.progress))
    elif intent == "blocked":
        if not note:
            return Understanding("ask", task_id=task_id, via=via, step="blocked_reason")
        command = Command("blocked", task_id, note)
    elif intent == "extension":
        if reading.requested_date is None:
            return Understanding("ask", task_id=task_id, via=via, step="extension_date")
        command = Command("extension", task_id, reading.requested_date.isoformat())
    elif intent == "done":
        if not has_files and not (task and task.link.strip()):
            return Understanding("ask", task_id=task_id, via=via, step="done_proof")
        command = Command("done", task_id)
    elif intent == "review":
        if not has_files and not (task and task.link.strip()):  # C12: ask for the file first
            return Understanding("ask", task_id=task_id, via=via, step="review_file")
        command = Command("review", task_id)
    elif intent == "submitted":  # section 28: how and when, as typed
        if not readable_submission(note):
            return Understanding("ask", task_id=task_id, via=via, step="submit_how")
        command = Command("submitted", task_id, note)
    elif intent == "snooze":
        when = reading.requested_date.isoformat() if reading.requested_date else ""
        command = Command("snooze", task_id, when)
    elif intent in ("approve", "return"):  # a Reviewer's verdict, or a Manager's decision (C9)
        if thread_kind == "extension_requested":
            command = Command("extension_ok" if intent == "approve" else "extension_no", task_id)
        elif intent == "approve":
            command = Command("approve", task_id)
        else:
            command = Command("return", task_id, note)
    else:  # note
        command = Command("note", task_id, note)
    # a confident reading of a reply that is in the task's own thread (or names its ID) needs no
    # YES: the answer says what changed and UNDO takes it back. A note stays as it was.
    at_once = (
        sure_of_task
        and reading.confidence >= AT_ONCE_CONFIDENCE
        and needs_confirmation(command)
        and command.name != "note"
    )
    return Understanding(
        "now" if at_once else "change", command, task_id, via, ai_text=reading.reply_to_user
    )


# Commands the reply reader has no intent for: always read by the rules (C9).
RULES_ONLY = frozenset({
    "approve", "return", "extension_ok", "extension_no", "assign", "accept", "decline", "undo",
    "pause", "resume", "mine", "today", "week", "all", "recurring", "files", "status",
})  # fmt: skip


def understand(
    text: str,
    person: StaffMember,
    open_tasks: list[Task],
    linked: str | None,
    ai: AIProvider,
    ai_on: bool,
    mask_emails: bool,
    today: date,
    has_files: bool = False,
    thread_kind: str = "",
) -> Understanding:
    """One typed message → what to do. Never writes anything.

    A fixed command (section 19) with its task ID ("approve G-0012", "review G-0012"), or one the
    AI has no intent for ("approve", "assign G-0012 to …", "approve extension"), is read by the
    rules and never sent to the AI: it works the same with Gemini up or down, and the AI cannot
    read it as something else (C9). Everything else goes to the AI first, the rules as fallback.
    `thread_kind` is the kind of bot email the message answers (`_outbox`), so "ok setuju" to an
    "extension asked" email approves the extension."""
    tasks = {t.id: t for t in open_tasks}
    single = open_tasks[0].id if len(open_tasks) == 1 else None
    named = task_id_in(text)
    known = linked or named  # mapping order: replied-to message, then an ID in the text
    reading = None
    typed = parse_command(text, has_context=(known or single) is not None)
    exact = typed is not None and (typed.task_id is not None or typed.name in RULES_ONLY)
    if ai_on and text.strip() and not exact:
        lines = task_lines(open_tasks)
        reading = read_reply(
            ai, mask_text(text, mask_emails=mask_emails), person.role, lines, linked, today
        )
    if reading is not None:
        named_task = known or reading.task_id
        understood = _from_reading(
            reading, named_task or single, tasks, has_files, thread_kind,
            sure_of_task=known is not None,
        )  # fmt: skip
    else:
        named_task = known
        understood = _by_rules(text, known, single, tasks, has_files)
    understood.guessed = named_task is None and understood.task_id is not None
    if ai_on and text.strip() and not exact and reading is None:  # the reader ran and failed
        from app import ai_health

        understood.ai_error = ai_health.last_error()
    return understood


def readable_submission(text: str) -> bool:
    from app import clock, submission

    return bool(text.strip()) and submission.read(text, clock.now()) is not None


_REVIEW_WORDS = re.compile(
    r"\b(?:review|reviu|direview|di-review|for (?:your )?review|please (?:review|check)|"
    r"minta (?:di)?(?:review|cek|periksa)|tolong (?:di)?(?:review|cek|periksa))\b",
    re.IGNORECASE,
)
_DONE_WORDS = re.compile(
    r"\b(?:i'?m done|i am done|done|finished|completed|selesai|beres|kelar)\b", re.IGNORECASE
)


_QUESTION_START = re.compile(
    r"^\W*(?:what|how|when|apa|kapan|gimana|berapa|status|tugas)\b", re.IGNORECASE
)
_MY_TASKS = re.compile(
    r"\b(?:my tasks?|tasks?|tugas(?:ku| saya| aku)?|kerjaan(?:ku| saya)?|pekerjaan|to-?dos?|"
    r"what do i have|what have i got)\b",
    re.IGNORECASE,
)
_TASK_WORDS = re.compile(
    r"\b(?:deadline|due|review|progress|status|report|laporan|submit|submitted|file)\b", re.I
)
_STOP = frozenset({"the", "a", "an", "of", "for", "and", "to", "in", "on", "with", "data",
                   "dan", "untuk", "ke", "di", "yang"})  # fmt: skip


def first_line(text: str) -> str:
    return next((line.strip() for line in (text or "").splitlines() if line.strip()), "")


def looks_question(text: str) -> bool:
    """A question by the rules: the first line ends with "?" or starts with what / how / when /
    apa / kapan / gimana / berapa / status / tugas (follow-up: questions are never tasks)."""
    line = first_line(text)
    return bool(line) and (line.endswith("?") or bool(_QUESTION_START.match(line)))


def asks_my_tasks(text: str) -> bool:
    """ "what is my task for today", "tugas saya apa", "what do I have this week"."""
    return bool(_MY_TASKS.search(first_line(text)))


def names_a_task(text: str) -> bool:
    """Mentions something about one task (deadline, review, report ...) without naming it."""
    return bool(_TASK_WORDS.search(first_line(text)))


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.casefold()) if len(w) > 1} - _STOP


def title_matches(text: str, tasks: list[Task]) -> list[Task]:
    """The person's tasks whose title the text names, without Gemini: the most title words in
    the text, at least two (or the whole title when it has one word)."""
    said = _words(text)
    scored = []
    for task in tasks:
        title = _words(task.title)
        hits = len(title & said)
        if title and (hits >= 2 or hits == len(title)):
            scored.append((hits, task))
    if not scored:
        return []
    best = max(hits for hits, _ in scored)
    return [task for hits, task in scored if hits == best]


def _by_phrase(
    text: str, known: str | None, tasks: dict[str, Task], has_files: bool
) -> Understanding | None:
    """Plain words the commands do not cover, for a task already known from its thread or an ID
    (C4): "please review" / "minta review" / "tolong dicek", or "I'm done" / "sudah selesai" with
    a file attached, is the review command (shown before → after, saved on YES). After approval
    the next step is the submission report, so "done" then asks how it was submitted."""
    if known is None:
        return None
    asks_review = bool(_REVIEW_WORDS.search(text))
    if not asks_review and not (has_files and _DONE_WORDS.search(text)):
        return None
    task = tasks.get(known)
    if task is not None and task.status == "Approved" and not asks_review:
        return Understanding("ask", task_id=known, step="submit_how")
    if not has_files and not (task and task.link.strip()):  # C12: ask for the file first
        return Understanding("ask", task_id=known, step="review_file")
    return Understanding("change", Command("review", known), known)


def _by_rules(
    text: str, known: str | None, single: str | None, tasks: dict[str, Task], has_files: bool
) -> Understanding:
    """The deterministic fallback: section 19 commands plus `setengah`, help and list words."""
    plain = " ".join(text.lower().split()).strip(" .!?")
    if plain in _HELP:
        return Understanding("help")
    context = known or single
    command = parse_command(text, has_context=context is not None)
    if command is None and _HALF.match(plain) and context:
        command = Command("progress", None, "50")
    if command is None and known and looks_question(text):  # "how's the review going?"
        return Understanding("question", task_id=known)
    if command is None:
        return _by_phrase(text, known, tasks, has_files) or Understanding("nothing", task_id=known)
    if command.name in ("mine", "today", "week", "all", "recurring", "files", "pause", "resume",
                        "status"):  # fmt: skip
        return Understanding("now", command, command.task_id or known)
    task_id = command.task_id or context
    typed_id = command.task_id is not None
    if command.name == "undo":
        return Understanding("now", Command("undo", command.task_id or known), task_id)
    if task_id is None:
        return Understanding("pick", command)
    command = Command(command.name, task_id, command.value)
    if command.name == "blocked" and not command.value.strip():
        return Understanding("ask", task_id=task_id, step="blocked_reason")
    if command.name == "extension" and not command.value.strip():
        return Understanding("ask", task_id=task_id, step="extension_date")
    if command.name == "submitted" and not readable_submission(command.value):
        return Understanding("ask", task_id=task_id, step="submit_how")  # QA6-B5
    if command.name == "done" and not has_files and not tasks.get(task_id, Task()).link.strip():
        return Understanding("ask", task_id=task_id, step="done_proof")
    return Understanding(
        "now" if applies_at_once(command, typed_id, text) else "change", command, task_id
    )


# --- What the change says --------------------------------------------------------------------


def _due_text(day: date | None) -> str:
    return f"{day:%d %b %Y}" if day else "belum ada"


def _date_text(value: str) -> str:
    try:
        return f"{date.fromisoformat(value):%d %b %Y}"
    except ValueError:
        return value


def describe(
    command: Command, task: Task | None, files: list[str] | None = None, reviewer: str = ""
) -> str:
    """The change in one line, for "Benar?" / "Reply YES to confirm". With the task known it
    shows what the Sheet holds now and what it becomes (section 24): "Progress G-0012: 40% →
    70%", "Status G-0012: In Progress → On Hold"."""
    tid = command.task_id or "tugas terakhir Anda"
    value = command.value.strip()
    with_files = f" (file: {', '.join(files)})" if files else ""
    status = task.status if task is not None and task.status else ""

    def moved(to: str) -> str:
        if status and status != to:
            return f"Status {tid}: {status} → {to}"
        return f"Status {tid}: {to}"

    if command.name == "progress":
        fraction = progress_fraction(value)  # what YES writes: "0.5" is 50% (QA-B3)
        number = f"{round(fraction * 100)}" if fraction is not None else value.rstrip("%")
        if task is None:
            return f"Progress {tid} → {number}%"
        line = f"Progress {tid}: {_pct(task)}% → {number}%"
        return f"{line} (status → In Progress)" if status == "Not Started" else line
    if command.name == "blocked":
        return f"{moved('On Hold')} (terhambat): {value}"
    if command.name == "extension":
        before = f"due {_due_text(task.due_date)} → " if task is not None else "mundur ke "
        return f"Minta {tid} {before}{_date_text(value)} (manager yang memutuskan)"
    if command.name == "review":
        to = f" ke {reviewer}" if reviewer else ""  # who gets it, before the YES
        if status == "In Review":  # a corrected file for a review already sent
            return f"Ganti file review {tid}{to} (masih In Review){with_files}"
        return f"Kirim {tid} untuk review{to} – {moved('In Review')}{with_files}"
    if command.name == "done":
        return f"{tid} selesai – {moved('Done')}{with_files}"
    if command.name == "sheet_edit":  # section 29: the cells, before → after
        from app import sheet_edit

        return "Ubah sheet:\n" + sheet_edit.preview(sheet_edit.load(value))
    if command.name == "submitted":
        from app import clock, submission

        sent = submission.read(value, clock.now())
        how = f"{sent.method}, {sent.at:%d %b %Y %H:%M}" if sent else value
        return f"{tid} sudah dikirim ({how}) – {moved('Done')}{with_files}"
    if command.name == "snooze":
        return f"Tanpa pengingat {tid} sampai {value or 'hari kerja berikutnya'}"
    if command.name == "note":
        return f"Catatan di {tid}: {value}"
    if command.name == "undo":
        return f"Batalkan perubahan terakhir Anda di {tid}"
    if command.name == "approve":
        return f"Approve {tid} – {moved('Approved')}"
    if command.name == "return":
        return f"Kembalikan {tid} – {moved('Returned')}: {value}"
    if command.name == "assign":
        if task is not None and task.doer.strip():
            return f"Serahkan {tid}: doer {task.doer} → {value}"
        return f"Serahkan {tid} ke {value}"
    if command.name == "extension_ok":
        if task is not None:
            return f"Setujui perpanjangan {tid} (due sekarang {_due_text(task.due_date)})"
        return f"Setujui perpanjangan {tid}"
    if command.name == "extension_no":
        return f"Tolak perpanjangan {tid}"
    return f"{command.name} {tid} {value}".strip()


def answer(task: Task | None, staff: list[StaffMember], today: date) -> str:
    """A question about a task, answered from the Sheet (no AI wording, no confirmation)."""
    if task is None:
        return "Tugas yang mana? Kirim ID-nya, mis. status G-0012 atau kapan deadline G-0012?"
    return task_status(task, staff, today)


AT_ONCE_MAX_CHARS = 400  # a longer message is prose that starts with a command word
_NO_VALUE_VERBS = frozenset({"review", "done", "approve", "accept", "decline", "files", "status"})


_SIGN_OFF_LINE = re.compile(
    r"^(?:--\s*|regards|best|kind regards|best regards|thanks|thank you|terima kasih|salam|"
    r"hormat saya|sent from my)\b",
    re.IGNORECASE,
)


def only_the_command(text: str) -> bool:
    """Nothing after the command line reads like a sentence (D15): a new email that says more
    may be a request. A sign-off and the signature below it, or a name / title / phone block,
    do not count; a line of three words or more ending in . ! ? does."""
    lines = []
    for line in text.splitlines():
        if _SIGN_OFF_LINE.match(line.strip()):
            break
        if line.strip():
            lines.append(line.strip())
    return not any(len(line.split()) >= 3 and line[-1] in ".!?" for line in lines[1:])


def applies_at_once(command: Command, typed_id: bool, text: str = "") -> bool:
    """A fixed command typed with its task ID ("review G-0016", "G-0016 70", "return G-0016 …")
    is applied at once, and so is UNDO (G-0016 live issue 3): the person wrote exactly what to
    do, so a YES only slows them down. Plain words read by the AI, and commands that lean on the
    thread for their task, still show before → after and wait for YES. So does a long message
    that merely starts with a command word ("Review G-0001 again with the new circular and send
    it by Friday"): that may be a request, and NO logs it as one."""
    if not needs_confirmation(command):
        return False
    if command.name == "undo":
        return True
    if not typed_id or len(text.strip()) > AT_ONCE_MAX_CHARS:
        return False
    return not (command.name in _NO_VALUE_VERBS and len(command.value.split()) > 4)


def needs_confirmation(command: Command) -> bool:
    """Typed changes wait for Ya / YES; accepting or declining an assignment is itself the
    answer (section 23)."""
    return command.name in CHANGES and command.name not in ("accept", "decline")


# --- Pending confirmations -------------------------------------------------------------------


def _rows(store: SheetStore) -> list[Conversation]:
    try:
        return store.service_rows(CONVERSATIONS, Conversation)
    except SchemaError:
        return []


def propose(
    store: SheetStore, person: str, channel: Channel, pending: Pending, now: datetime
) -> bool:
    """Keep the change until Ya/YES. False: no tab to keep it. One open question per email
    thread (C17: a second change asked in another thread keeps the first open, and each YES
    confirms its own); on WhatsApp, one per person.
    A submission keeps the moment it was read as, so YES writes what was shown (QA6-B6)."""
    if pending.name == "submitted":
        from app import submission

        pending.value = submission.freeze(pending.value, now)
    # Expired questions stay a day, everyone's, so a late YES gets "expired" (not "nothing waits").
    keep_after = now - KEEP_EXPIRED
    rows = [
        r for r in _rows(store) if r.expires_at > keep_after and not _replaced(r, person, pending)
    ]
    rows.append(
        Conversation(
            person=person,
            channel=channel,
            pending_action="confirm",
            task_id=pending.task_id or "-",
            value=pending.dump(),
            started_at=now,
            expires_at=confirm_expiry(now, store.config()),
        )
    )
    try:
        store.rewrite_service(CONVERSATIONS, rows)
    except SchemaError:
        return False
    return True


def _thread(row: Conversation) -> str:
    try:
        return Pending.load(row.value).thread_id
    except Exception:  # an unreadable row belongs to no thread
        return ""


def _replaced(row: Conversation, person: str, pending: Pending) -> bool:
    """A new question replaces the person's open ones, except email questions asked in other
    threads (C17)."""
    if row.person.casefold() != person.casefold():
        return False
    if pending.thread_id and row.channel == "Email" and row.pending_action == "confirm":
        return _thread(row) == pending.thread_id
    return True


def _mine(row: Conversation, person: str, channel: Channel | None, thread_id: str | None) -> bool:
    return (
        row.person.casefold() == person.casefold()
        and (channel is None or row.channel == channel)
        and row.pending_action == "confirm"
        and (thread_id is None or _thread(row) == thread_id)
    )


def pending_confirm(
    store: SheetStore,
    person: str,
    channel: Channel,
    now: datetime,
    thread_id: str | None = None,
) -> Conversation | None:
    """The person's open confirmation on this channel; with `thread_id`, the one asked in that
    email thread (C17)."""
    return next(
        (r for r in _rows(store) if _mine(r, person, channel, thread_id) and r.expires_at > now),
        None,
    )


def expired_confirm(
    store: SheetStore,
    person: str,
    channel: Channel,
    now: datetime,
    thread_id: str | None = None,
) -> Conversation | None:
    """The person's confirmation on this channel (in that thread) that ran out in the last day
    (QA-B2)."""
    return next(
        (
            r
            for r in _rows(store)
            if _mine(r, person, channel, thread_id)
            and now - timedelta(days=1) < r.expires_at <= now
        ),
        None,
    )


def expired_review(store: SheetStore, person: str, task_id: str, now: datetime) -> Pending | None:
    """The person's review of `task_id` that expired in the last day with a file attached: its
    file is sent again with a new `review G-xxxx` (follow-up 3)."""
    for row in _rows(store):
        if not (_mine(row, person, "Email", None) and now - KEEP_EXPIRED < row.expires_at <= now):
            continue
        pending = Pending.load(row.value)
        if pending.name == "review" and pending.task_id == task_id and pending.email_id:
            return pending
    return None


def open_confirms(
    store: SheetStore, person: str, channel: Channel, now: datetime
) -> list[Conversation]:
    """Every question still waiting for this person's YES on this channel (any thread)."""
    return [r for r in _rows(store) if _mine(r, person, channel, None) and r.expires_at > now]


def drop_confirm(store: SheetStore, person: str, thread_id: str | None = None) -> None:
    """Drop the person's open question(s); with `thread_id`, only the one in that thread."""
    rows = _rows(store)
    keep = [r for r in rows if not _mine(r, person, None, thread_id)]
    if len(keep) != len(rows):
        store.rewrite_service(CONVERSATIONS, keep)


def _short_answer(text: str, words: frozenset[str]) -> bool:
    """`ya`, `Yes.`, `yes, thanks`, `ok sip`: the first word is the answer, and the line is short
    (at most 4 words), so "ok, but the date is wrong" is not a yes."""
    tokens = re.findall(r"[a-z]+", text.lower())
    plain = " ".join(tokens)
    return (
        bool(tokens)
        and (plain in words or (tokens[0] in words and len(tokens) <= 4))
        and ("but" not in tokens and "tapi" not in tokens)
    )


def is_yes(text: str) -> bool:
    return _short_answer(text, YES_WORDS)


_NEW_REQUEST_NO = re.compile(
    r"^\W*(?:no|tidak|bukan|nggak|gak)\b.{0,40}\b(?:new request|request baru|permintaan baru)\b",
    re.IGNORECASE,
)


def is_no(text: str) -> bool:
    """`no`, `Batal.`, and the confirmation's own words "No, this is a new request" (QA-B5)."""
    return _short_answer(text, NO_WORDS) or bool(_NEW_REQUEST_NO.match(text.strip()))
