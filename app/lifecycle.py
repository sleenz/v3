"""Task lifecycle with review, run by commands (DESIGN section 19, v1.4).

`run_command` is the one place a command changes a task, whichever channel it came from
(WhatsApp or an email reply), so both give the same result. Every change is written to AuditLog
with the channel; a wrong role or an unknown task changes nothing and says why.

Events (review requested, approved, returned, (re)assigned) go out at once by email to the
people concerned (`notify`); `_state` is updated with the new status so the 5-minute change job
does not announce the same change a second time.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from html import escape
from typing import Any, Literal

from app import clock, outbox, progress, recurring
from app.commands import Command, is_me, progress_fraction
from app.events import queue_event, should_wait
from app.gmail import GmailAuthError, GmailClient
from app.models import (
    OPEN_STATUSES,
    Attachment,
    AuditEntry,
    OutgoingEmail,
    StaffMember,
    StateRow,
    Task,
)
from app.notify import with_files
from app.route import (
    default_reviewer,
    delegation_problem,
    find_person,
    managers,
    match_staff_name,
    owner_and_doer,
    split_team,
)
from app.sheets import SchemaError, SheetStore

logger = logging.getLogger("grc.lifecycle")

Channel = Literal["WhatsApp", "Email"]
REVIEWABLE = frozenset({"Not Started", "In Progress", "Returned"})
# In Review is accepted for `review` too: a corrected file replaces the one under review
# (nobody has decided yet), and the reviewer is told.
NOT_ACTIVE = frozenset({"Proposed", "Done", "Cancelled"})
EVENT_STATUSES = {"In Review": "in_review", "Approved": "approved", "Returned": "returned"}


@dataclass
class CommandContext:
    store: SheetStore
    gmail: GmailClient
    actor: StaffMember
    channel: Channel
    sheet_url: str = ""
    files: list[Attachment] = field(default_factory=list)  # sent with the command
    context_task_id: str | None = None  # the task of the message replied to
    now: datetime | None = None
    message_id: str = ""  # the incoming message (dedupe and ProgressLog, section 22)
    wa: Any = None  # WhatsAppClient: notices also go on WhatsApp (section 22)
    at_once: bool = False  # applied with no YES (a typed command): the reply says how to undo


@dataclass
class CommandResult:
    reply: str
    task_id: str | None = None  # the one task the reply is about (for "that" later)
    attachments: list[Attachment] = field(default_factory=list)  # files to send back
    changed: bool = False


def files_label(attachments: list[Attachment]) -> str:
    names = ", ".join(a.filename for a in attachments)
    return f"In the GRC bot mailbox: {names}" if names else ""


def _is_party(person: StaffMember, task: Task) -> bool:
    names = (task.owner.strip().casefold(), task.doer.strip().casefold())
    return person.role == "Manager" or person.name.casefold() in names


def _supports(person: StaffMember, task: Task) -> bool:
    """Named in `Support` (section 25)."""
    return person.name.casefold() in {name.casefold() for name in task.supporters}


SUPPORT_CAN = frozenset({"progress", "note", "blocked"})  # section 25: the rest is the Doer's
PARTY_COMMANDS = frozenset(
    {"blocked", "extension", "snooze", "note", "progress", "review", "done", "submitted"}
)  # fmt: skip  (the Owner's, Doer's or Support's)


def _inactive_reply(task: Task) -> str:
    why = "is waiting for the manager's approval" if task.status == "Proposed" else (
        f"is {task.status}")  # fmt: skip
    return f"{task.id} {why}. Nothing changed."


def refusal(
    command: Command, task: Task | None, actor: StaffMember, staff: list[StaffMember], today: date
) -> str:
    """Why `actor` cannot send `command` for `task` ("" when nothing stops it): the checks that
    refuse before anything is written. They run before the preview is shown AND again at the
    YES, so nobody is asked to confirm a change that is then refused (DESIGN section 34)."""
    if command.name not in PARTY_COMMANDS or task is None:
        return ""
    if accepts_first(command, task, actor.name):  # the update is their YES: judged as accepted
        task = task.model_copy(update={"status": "In Progress", "acceptance": "Accepted"})
    if task.status in NOT_ACTIVE:
        return _inactive_reply(task)
    if not _is_party(actor, task):
        if _supports(actor, task) and command.name not in SUPPORT_CAN:
            return (
                f"You support {task.id}; only {task.doer or 'the Doer'} can do that. You can "
                "update progress, add a note or mark it blocked. Nothing changed."
            )
        if not _supports(actor, task):
            return f"You are not the Owner or Doer of {task.id}. Nothing changed."
    if command.name == "extension":
        wanted = requested_date(command.value, today)
        if wanted is None:
            return f"Which new date? e.g. extend {task.id} 20 Nov. Nothing changed."
        if wanted <= max(task.due_date or today, today):
            return f"{wanted:%d %b %Y} is not later than the due date. Nothing changed."
    if command.name == "review":
        if task.status not in REVIEWABLE and task.status != "In Review":
            return f"{task.id} is {task.status}; it can't go to review now."
        if default_reviewer(task.reviewer, task.doer, staff) is None:
            return "There is no reviewer (no Manager in Staff). Nothing changed."
    if command.name in ("done", "submitted") and task.review_needed and task.status != "Approved":
        return f"{task.id} needs review first: send review {task.id} with the file."
    return ""


def _audit(
    store: SheetStore,
    ctx: CommandContext,
    task_id: str,
    action: str,
    changes: dict[str, Any],
    before: Task,
) -> None:
    now = ctx.now or clock.now()
    entries = [
        AuditEntry(
            timestamp=now,
            user=ctx.actor.email or ctx.actor.name,
            task_id=task_id,
            action=action,
            field=header,
            old_value=str(before.model_dump(by_alias=True).get(header) or ""),
            new_value=str(value if value is not None else ""),
            reason=f"Command via {ctx.channel}",
        )
        for header, value in changes.items()
        if header != "Last updated"
    ]
    try:
        store.append_audit(entries)
    except Exception as error:
        logger.error(
            "audit_write_failed", extra={"task_id": task_id, "error_type": type(error).__name__}
        )


def _record_state(store: SheetStore, task: Task) -> None:
    """Tell the change job this status is already announced (no second event)."""
    try:
        state = store.state()
        previous = state.get(task.id)
        state[task.id] = StateRow(
            id=task.id,
            status=task.status,
            owner=task.owner,
            doer=task.doer,
            notified_doer=previous.notified_doer if previous else "",
            notified_at=previous.notified_at if previous else None,
        )
        store.write_state(list(state.values()))
    except Exception as error:
        logger.error(
            "state_write_failed", extra={"task_id": task.id, "error_type": type(error).__name__}
        )


def _apply(
    ctx: CommandContext,
    task: Task,
    action: str,
    changes: dict[str, Any],
    event: str = "",
    note: str = "",
) -> Task:
    store = ctx.store
    now = ctx.now or clock.now()
    changes = {**changes, "Last updated": now}
    store.update_task(task.id, changes)
    _audit(store, ctx, task.id, action, changes, task)
    progress.log_changes(store, task, changes, ctx.actor.name, ctx.channel, ctx.message_id,
                         f"{action}: {note}" if note else action, now)  # fmt: skip
    updated = Task.model_validate({**task.model_dump(by_alias=True), **changes})
    if event:
        notify(event, updated, store, ctx.gmail, ctx.sheet_url, ctx.files, note=note, wa=ctx.wa)
        _record_state(store, updated)
    return updated


# --- Notifications (email; DESIGN section 19 moves them to the reminder engine in PR 2) --------


def _email_of(name: str, staff: list[StaffMember]) -> str:
    person = find_person(name, staff)
    return person.email.strip() if person and not person.paused else ""


def _send(
    store: SheetStore,
    gmail: GmailClient,
    to: str,
    subject: str,
    lines: list[str],
    files: list[Attachment] | None = None,
    person: str = "",
    task_id: str = "",
    kind: str = "",
) -> bool:
    if not to:
        return False
    text = "\n".join(lines)
    email = OutgoingEmail(to=[to], subject=subject, text=text, html=f"<pre>{escape(text)}</pre>")
    try:
        sent = gmail.send(with_files(email, files or []), store.config().sender_name)
        if sent is not None:
            outbox.record(store, "Email", sent.id, person, [task_id], kind, sent.thread_id)
        return True
    except GmailAuthError:
        raise
    except Exception as error:
        logger.error("event_email_failed", extra={"error_type": type(error).__name__})
        return False


def _subject(task: Task, what: str) -> str:
    return f"[GRC] {task.id} – {what}: {task.title}"


def _review_files(task: Task, gmail: GmailClient, sent: list[Attachment]) -> list[Attachment]:
    names = task.review_file.removeprefix("In the GRC bot mailbox:").strip()
    wanted = {name.strip() for name in names.split(",") if name.strip()}
    if sent:
        return sent
    if not wanted:
        return []
    return [f for f in gmail.task_files(task.id, task.source_id) if f.filename in wanted]


# A stale file could be reviewed in the meantime: these never wait for the next Workday start.
IMMEDIATE_EVENTS = frozenset({"review_replaced", "review_withdrawn"})


def notify(
    event: str,
    task: Task,
    store: SheetStore,
    gmail: GmailClient,
    sheet_url: str = "",
    files: list[Attachment] | None = None,
    queue_when_closed: bool = True,
    note: str = "",
    wa: Any = None,
) -> None:
    """Tell the people an event concerns. Paused people (Staff `Reminders paused`) get nothing.
    Outside working hours the notice waits in `_event_queue` for the next Workday start
    (DESIGN section 22); `/jobs/reminders` sends it then with `queue_when_closed=False`.
    Email always goes for `assigned` and `in_review` (they carry the files); the other notices
    go by WhatsApp instead of email to people whose channel is WhatsApp, when `wa` is given."""
    waits = queue_when_closed and event not in IMMEDIATE_EVENTS and should_wait(store)
    if waits and queue_event(store, event, task.id, note):
        return
    staff = store.staff()
    if wa is not None:
        try:
            from app.wa_ui import notify_whatsapp

            notify_whatsapp(event, task, store, wa, note)
        except Exception as error:  # a WhatsApp problem never stops the email
            kind = type(error).__name__
            logger.error("wa_notice_failed", extra={"task_id": task.id, "error_type": kind})

    def email_of(name: str) -> str:
        if wa is not None and event not in ("assigned", "in_review"):
            from app.reminders import channel_for

            person = find_person(name, staff)
            if person is not None and person.wa_id and channel_for(person) == "WhatsApp":
                return ""  # told on WhatsApp
        return _email_of(name, staff)

    due = f"{task.due_date:%a %d %b %Y}" if task.due_date else "not set"
    link = f"Sheet: {sheet_url}" if sheet_url else ""
    if event == "in_review":
        reviewer = default_reviewer(task.reviewer, task.doer, staff)
        if reviewer is None:
            return
        lines = [
            f"{task.doer or 'The doer'} sent {task.id} for review: {task.title}",
            f"Due: {due}",
            "",
            "Reply to this email with the first line:",
            f"  approve {task.id}",
            f"  return {task.id} fix the totals on page 3",
            "",
            link,
        ]
        _send(
            store,
            gmail,
            _email_of(reviewer.name, staff),
            _subject(task, "review requested"),
            lines,
            _review_files(task, gmail, files or []),
            person=reviewer.name,
            task_id=task.id,
            kind="in_review",
        )
    elif event in ("approved", "returned"):
        verdict = "approved" if event == "approved" else "returned for changes"
        lines = [f"{task.id} was {verdict}: {task.title}", f"Due: {due}"]
        if event == "returned" and task.review_notes:
            lines += ["", f"Review notes: {task.review_notes}"]
        if event == "approved":
            next_line = (
                f"When you have submitted it, reply, for example: submitted {task.id} via email "
                f"today 15:00 or submitted {task.id} hardcopy to OJK today 15:30 "
                "(a file as proof is optional)."
            )
        else:
            next_line = f"Revise it, then reply: review {task.id} (attach the new file)."
        lines += ["", next_line, link]
        _send(
            store,
            gmail,
            email_of(task.doer),
            _subject(task, verdict),
            lines,
            person=task.doer,
            task_id=task.id,
            kind=event,
        )
    elif event == "review_replaced":
        reviewer = default_reviewer(task.reviewer, task.doer, staff)
        if reviewer is None:
            return
        lines = [
            f"{task.doer or 'The doer'} sent a corrected file for {task.id}: {task.title}",
            "It replaces the one sent before. Please review this one.",
            f"Due: {due}",
            "",
            "Reply to this email with the first line:",
            f"  approve {task.id}",
            f"  return {task.id} fix the totals on page 3",
            "",
            link,
        ]
        _send(
            store,
            gmail,
            _email_of(reviewer.name, staff),
            _subject(task, "review requested"),  # the same subject: one conversation in Gmail
            lines,
            _review_files(task, gmail, files or []),
            person=reviewer.name,
            task_id=task.id,
            kind="in_review",
        )
    elif event == "review_withdrawn":
        reviewer = default_reviewer(task.reviewer, task.doer, staff)
        if reviewer is None:
            return
        lines = [
            f"{task.doer or 'The doer'} withdrew {task.id} from review: {task.title}",
            "Please wait for the new one; nothing to approve or return now.",
            "",
            link,
        ]
        _send(store, gmail, _email_of(reviewer.name, staff), _subject(task, "review withdrawn"),
              lines, person=reviewer.name, task_id=task.id, kind=event)  # fmt: skip
    elif event in ("approval_withdrawn", "return_withdrawn"):
        what = "approval" if event == "approval_withdrawn" else "return"
        lines = [
            f"The {what} of {task.id} was withdrawn: {task.title}",
            f"It is back In Review (Status: {task.status}). Wait for the reviewer's next answer.",
            "",
            link,
        ]
        _send(store, gmail, email_of(task.doer), _subject(task, f"{what} withdrawn"), lines,
              person=task.doer, task_id=task.id, kind=event)  # fmt: skip
    elif event == "submission_withdrawn":
        lines = [
            f"{task.doer or 'The Doer'} withdrew the submission of {task.id}: {task.title}",
            f"It is {task.status} again; ignore the earlier 'submitted' notice.",
            "",
            link,
        ]
        people = {p.name.casefold(): p for p in managers(staff)}
        owner = find_person(task.owner, staff)
        if owner is not None and owner.name.casefold() != task.doer.strip().casefold():
            people.setdefault(owner.name.casefold(), owner)
        for person in people.values():
            _send(store, gmail, email_of(person.name), _subject(task, "submission withdrawn"),
                  lines, person=person.name, task_id=task.id, kind=event)  # fmt: skip
    elif event == "extension_reopened":
        lines = [
            f"The manager's decision on the extension for {task.id} was withdrawn: {task.title}",
            f"Due: {due}. The manager will decide again; you will be told.",
            "",
            link,
        ]
        _send(store, gmail, email_of(task.doer), _subject(task, "extension reopened"), lines,
              person=task.doer, task_id=task.id, kind=event)  # fmt: skip
    elif event == "blocked":
        lines = [f"{task.doer or 'The doer'} marked {task.id} as blocked: {task.title}",
                 f"Reason: {note or '(none given)'}", f"Due: {due}", "", link]  # fmt: skip
        people = [find_person(task.owner, staff), *managers(staff)]
        for name in dict.fromkeys(p.name for p in people if p is not None):
            _send(store, gmail, email_of(name), _subject(task, "blocked"), lines,
                  person=name, task_id=task.id, kind=event)  # fmt: skip
    elif event == "extension_requested":
        lines = [
            f"An extension is asked for {task.id}: {task.title}",
            f"Due now: {due}. Asked for: {note.split('|')[0]}.",
            "",
            "Reply to this email with the first line:",
            f"  approve extension {task.id}",
            f"  reject extension {task.id}",
            "",
            link,
        ]
        for manager in managers(staff):
            _send(store, gmail, email_of(manager.name), _subject(task, "extension asked"),
                  lines, person=manager.name, task_id=task.id, kind=event)  # fmt: skip
    elif event == "declined":
        lines = [
            f"{task.doer or 'The assignee'} declined {task.id}: {task.title}",
            f"Reason: {note or 'none given'}",
            f"Due: {due}",
            "",
            "To hand it to someone else, reply with the first line:",
            f"  assign {task.id} to Budi",
            "(they are asked to accept it), or change Doer and Status in the sheet.",
            "",
            link,
        ]
        for manager in managers(staff):
            _send(store, gmail, email_of(manager.name), _subject(task, "declined"), lines,
                  person=manager.name, task_id=task.id, kind=event)  # fmt: skip
    elif event == "submitted":
        method, when, details = [*note.split("|", 2), "", "", ""][:3]
        lines = [
            f"{task.doer or 'The Doer'} submitted {task.id}: {task.title}",
            f"How: {method or '-'}",
            f"When: {when or '-'}",
            f"Details: {details or '-'}",
            f"Due was: {due}",
            "",
            link,
        ]
        people = {p.name.casefold(): p for p in managers(staff)}
        owner = find_person(task.owner, staff)
        if owner is not None and owner.name.casefold() != task.doer.strip().casefold():
            people.setdefault(owner.name.casefold(), owner)
        for person in people.values():
            _send(store, gmail, email_of(person.name), _subject(task, "submitted"), lines,
                  person=person.name, task_id=task.id, kind=event)  # fmt: skip
    elif event in ("extension_approved", "extension_rejected"):
        verdict = "approved" if event == "extension_approved" else "rejected"
        lines = [f"The extension for {task.id} was {verdict}: {task.title}", f"Due: {due}", link]
        _send(store, gmail, email_of(task.doer), _subject(task, f"extension {verdict}"), lines,
              person=task.doer, task_id=task.id, kind=event)  # fmt: skip
    elif event == "assigned":
        from app.jobs import send_assignment

        try:
            send_assignment(store, gmail, task, sheet_url)
        except GmailAuthError:
            raise
        except Exception as error:
            logger.error(
                "assignment_send_failed",
                extra={"task_id": task.id, "error_type": type(error).__name__},
            )


# --- Lists ------------------------------------------------------------------------------------


def _line(task: Task, person: StaffMember | None = None) -> str:
    due = f"due {task.due_date:%d %b}" if task.due_date else "no due date"
    role = ", support" if person is not None and _supports(person, task) else ""
    return f"• {task.id} – {task.title} ({due}, {task.status}{role})"


def _mine(tasks: list[Task], person: StaffMember) -> list[Task]:
    """Open tasks the person owns, does or supports (section 25)."""
    name = person.name.casefold()
    return [
        t
        for t in tasks
        if t.status in OPEN_STATUSES
        and (name in (t.doer.casefold(), t.owner.casefold()) or _supports(person, t))
    ]


def _sorted(tasks: list[Task]) -> list[Task]:
    return sorted(tasks, key=lambda t: (t.due_date is None, t.due_date or date.max, t.id))


def recurring_reply(store: SheetStore, today: date) -> str:
    """The `recurring` command (v1.4 decision 13): every row with its next deadline, and the
    rows that cannot be used."""
    from app.jobs import recurring_problems

    rules, _ = store.recurring()
    lines = []
    for rule in rules:
        repeat = recurring.repeat_of(rule.repeat)
        if not rule.is_active:
            lines.append(f"• {rule.name}: paused (Active = No)")
            continue
        if repeat is None or rule.first_due is None:
            continue  # listed below as a problem
        nxt = recurring.next_occurrence(rule.first_due, repeat, today)
        if nxt is None:
            continue
        title = recurring.title_for(rule.title, repeat, nxt.nominal, rule.title_period)
        lines.append(f"• {rule.name} ({repeat}): next {title}, due {nxt.due:%a %d %b %Y}, "
                     f"Doer {rule.doer.strip()}")  # fmt: skip
    problems = recurring_problems(store, today)
    if not lines and not problems:
        return "The Recurring tab has no rows."
    parts = ["Recurring tasks:", *lines] if lines else []
    if problems:
        parts += ["", "Not used until fixed:", *(f"• {p}" for p in problems)]
    return "\n".join(parts).strip()


def _marked_line(task: Task, person: StaffMember | None, today: date) -> str:
    mark = ""
    if task.due_date is not None and task.due_date < today:
        mark = "OVERDUE – "
    elif task.due_date == today:
        mark = "DUE TODAY – "
    return _line(task, person).replace("• ", f"• {mark}", 1)


def task_overview(person: StaffMember, tasks: list[Task], today: date, focus_today: bool = False
                  ) -> str:  # fmt: skip
    """Every open task of the person, by due date, overdue and due today marked first. With
    `focus_today` ("hari ini"): due today or overdue first, then "Other open tasks"."""
    mine = _sorted(_mine([t for t in tasks if t.id], person))
    if not focus_today:
        if not mine:
            return f"{person.name}, you have no open tasks."
        lines = [_marked_line(t, person, today) for t in mine]
        return "\n".join([f"{person.name}, your open tasks ({len(mine)}):", *lines])
    now = [t for t in mine if t.due_date is not None and t.due_date <= today]
    rest = [t for t in mine if t not in now]
    text = _list_reply("Due today or overdue", now, person)
    if rest:
        text += "\n\nOther open tasks:\n" + "\n".join(_line(t, person) for t in rest)
    return text


def _list_reply(title: str, tasks: list[Task], person: StaffMember | None = None) -> str:
    if not tasks:
        return f"{title}: nothing."
    lines = (_line(t, person) for t in _sorted(tasks))
    return "\n".join([f"{title} ({len(tasks)}):", *lines])


# --- Commands ---------------------------------------------------------------------------------


CHANGES = frozenset({"progress", "review", "done", "approve", "return", "assign", "blocked",
                     "extension", "extension_ok", "extension_no", "snooze", "undo",
                     "note", "accept", "decline", "submitted", "sheet_edit"})  # fmt: skip
ANSWERS = frozenset({"accept", "decline"})  # the answer is the confirmation (section 23)


def run_command(command: Command, ctx: CommandContext) -> CommandResult:
    """Apply one command for `ctx.actor`; never raises for a user mistake. A sheet without a
    column the command needs (e.g. `Review file`) gets a reply naming it, nothing else.
    A message already applied (same message id in ProgressLog) changes nothing again."""
    if command.name in CHANGES and progress.already_processed(ctx.store, ctx.message_id):
        logger.info("command_duplicate", extra={"kind": command.name})
        return CommandResult("Already done.", command.task_id)
    try:
        accepted = _accept_first(command, ctx)
        result = _run(command, ctx)
        if accepted:
            result = replace(result, reply=f"{accepted} {result.reply}", changed=True)
        if ctx.at_once and result.changed and command.name in CHANGES and command.name != "undo":
            result = replace(result, reply=f"{result.reply.rstrip()}\n\n{_undo_line(result, ctx)}")
        return result
    except SchemaError as error:
        if not all("has no column" in problem for problem in error.problems):
            raise
        logger.warning("command_needs_column", extra={"kind": command.name})
        return CommandResult(
            "The sheet is missing a column this needs ("
            + "; ".join(error.problems)
            + "). Ask the manager to add it. Nothing changed."
        )


# The Doer's own updates that also accept a task still waiting for their YES / NO (C11).
AUTO_ACCEPT = frozenset({"progress", "review", "done", "blocked", "extension", "note",
                         "submitted", "snooze"})  # fmt: skip


def accepts_first(command: Command, task: Task | None, actor_name: str) -> bool:
    """True when this update by `actor_name` also accepts `task` (decided 15 Dec 2026, C11)."""
    return (
        command.name in AUTO_ACCEPT
        and task is not None
        and task.awaiting_acceptance
        and actor_name.casefold() == task.doer.strip().casefold()
    )


def _accept_first(command: Command, ctx: CommandContext) -> str:
    """The Doer sent an update for a task they have not answered yet: the update is their YES
    (Acceptance Accepted, In Progress), written before the update itself. "" otherwise."""
    task_id = command.task_id or ctx.context_task_id
    task = next((t for t in ctx.store.tasks() if t.id == task_id), None) if task_id else None
    if not accepts_first(command, task, ctx.actor.name):
        return ""
    assert task is not None
    _apply(ctx, task, "Accepted", {"Acceptance": "Accepted", "Status": "In Progress"})
    return f"{task.id} is accepted and In Progress."


def _run(command: Command, ctx: CommandContext) -> CommandResult:
    store = ctx.store
    actor = ctx.actor
    now = ctx.now or clock.now()
    today = now.date()
    tasks = [t for t in store.tasks() if t.id]
    staff = store.staff()
    is_manager = actor.role == "Manager"

    if command.name == "sheet_edit":  # section 29, on the Manager's YES
        return _sheet_edit(command, ctx, now)

    if command.name in ("mine", "today", "week"):
        mine = _mine(tasks, actor)
        if command.name == "today":  # due today or overdue, then the other open tasks
            return CommandResult(task_overview(actor, tasks, today, focus_today=True))
        if command.name == "week":
            mine = [t for t in mine if t.due_date and t.due_date <= today + timedelta(days=7)]
            return CommandResult(_list_reply("Due within 7 days", mine, actor))
        return CommandResult(task_overview(actor, tasks, today))

    if command.name in ("all", "recurring", "pause", "resume"):
        if not is_manager:
            return CommandResult("Only the manager can use that command. Nothing changed.")
        if command.name == "all":
            open_tasks = [t for t in tasks if t.status in OPEN_STATUSES]
            by_doer: dict[str, list[Task]] = {}
            for task in open_tasks:
                by_doer.setdefault(task.doer or "(no doer)", []).append(task)
            if not by_doer:
                return CommandResult("No open tasks.")
            parts = [_list_reply(name, items) for name, items in sorted(by_doer.items())]
            return CommandResult("\n\n".join(parts))
        if command.name == "recurring":
            return CommandResult(recurring_reply(store, today))
        person = match_staff_name(command.value, staff)
        if person is None:
            return CommandResult(f'I can\'t find "{command.value}" in Staff. Nothing changed.')
        paused = command.name == "pause"
        try:
            store.update_staff(person.name, {"Reminders paused": "Yes" if paused else ""})
        except Exception:
            return CommandResult('Staff has no "Reminders paused" column yet. Nothing changed.')
        state = "paused" if paused else "resumed"
        return CommandResult(f"Reminders for {person.name} are {state}.", changed=True)

    if command.name == "undo":
        return _undo(command.task_id or ctx.context_task_id, ctx)

    task_id = command.task_id or ctx.context_task_id
    if task_id is None:
        example = {"assign": f"assign G-0012 to {command.value or 'Cia'}"}.get(
            command.name, f"{command.name} G-0012"
        )
        return CommandResult(f"Which task? Send the ID, e.g. {example}. Nothing changed.")
    task = next((t for t in tasks if t.id == task_id), None)
    if task is None:
        return CommandResult(f"I can't find {task_id}. Nothing changed.")

    if command.name == "status":  # section 24: a read, any Staff member, any status
        return CommandResult(task_status(task, staff, today), task.id)

    if command.name in ANSWERS:
        return _answer_assignment(command, task, ctx)

    if (
        command.name == "assign"
        and task.status == "Proposed"
        and (task.awaiting_acceptance or task.acceptance.strip().lower() == "declined")
    ):
        return _reassign_for_acceptance(command, task, ctx, staff)

    if command.name == "files":
        reviewer = default_reviewer(task.reviewer, task.doer, staff)
        allowed = _is_party(actor, task) or (reviewer and reviewer.name == actor.name)
        if not allowed:
            return CommandResult(f"You are not on {task.id}. Nothing sent.", task.id)
        files = ctx.gmail.task_files(task.id, task.source_id)
        if not files:
            return CommandResult(f"{task.id} has no files in the bot mailbox.", task.id)
        names = ", ".join(f.filename for f in files)
        return CommandResult(f"Files for {task.id}: {names}", task.id, attachments=files)

    if task.status in NOT_ACTIVE and command.name != "files":
        return CommandResult(_inactive_reply(task), task.id)

    if command.name == "approve" or command.name == "return":
        reviewer = default_reviewer(task.reviewer, task.doer, staff)
        if not is_manager and (reviewer is None or reviewer.name != actor.name):
            who = reviewer.name if reviewer else "the manager"
            return CommandResult(
                f"Only {who} (the reviewer) can do that. Nothing changed.", task.id
            )
        if task.status != "In Review":
            return CommandResult(
                f"{task.id} is {task.status}, not In Review. Nothing changed.", task.id
            )
        if command.name == "approve":
            _apply(ctx, task, "Approved", {"Status": "Approved"}, "approved")
            return CommandResult(f"{task.id} approved. {task.doer} is told.", task.id, changed=True)
        if not command.value.strip():
            return CommandResult(
                f"Add what to change, for example: return {task.id} fix the totals on page 3. "
                "Nothing changed.",
                task.id,
            )
        _apply(
            ctx,
            task,
            "Returned",
            {"Status": "Returned", "Review notes": command.value.strip()},
            "returned",
        )
        return CommandResult(
            f"{task.id} returned to {task.doer} with your notes.", task.id, changed=True
        )

    if command.name == "assign":
        return _assign(command, task, ctx, staff)

    if command.name in ("extension_ok", "extension_no"):
        return _decide_extension(command, task, ctx, today)

    problem = refusal(command, task, actor, staff, today)  # also checked before the preview
    if problem:
        return CommandResult(problem, task.id)

    if command.name == "blocked":
        reason = command.value.strip()
        if not reason:
            return CommandResult(
                f"What is blocking it? For example: blocked {task.id} waiting for finance data.",
                task.id,
            )
        stamp = f"Blocked {now:%d %b %Y} by {actor.name}: {reason}"
        notes = f"{task.notes}\n{stamp}" if task.notes else stamp
        _apply(ctx, task, "Blocked", {"Status": "On Hold", "Notes": notes}, "blocked", reason)
        return CommandResult(
            f"{task.id} is On Hold: {reason}. The owner and the manager are told.",
            task.id,
            changed=True,
        )

    if command.name == "extension":
        wanted = requested_date(command.value, today)
        assert wanted is not None  # refusal() above answered a date that is missing or too early
        progress.log_note(ctx.store, task.id, actor.name, ctx.channel, ctx.message_id,
                          progress.EXTENSION_FIELD, _day(task.due_date), wanted.isoformat(),
                          "Extension requested", now)  # fmt: skip
        asked = f"{wanted:%a %d %b %Y}|{wanted.isoformat()}|{actor.name}"
        notify("extension_requested", task, store, ctx.gmail, ctx.sheet_url, note=asked, wa=ctx.wa)
        return CommandResult(
            f"Asked the manager to move {task.id} to {wanted:%a %d %b %Y}. "
            "The due date changes only when the manager agrees.",
            task.id,
            changed=True,
        )

    if command.name == "snooze":
        return _snooze(command, task, ctx, today)

    if command.name == "note":
        text = command.value.strip()
        if not text:
            return CommandResult(f"What should I note on {task.id}?", task.id)
        stamp = f"Note {now:%d %b %Y} by {actor.name}: {text}"
        _apply(ctx, task, "Note", {"Notes": f"{task.notes}\n{stamp}" if task.notes else stamp})
        return CommandResult(f"Noted on {task.id}.", task.id, changed=True)

    if command.name == "progress":
        fraction = progress_fraction(command.value)
        if fraction is None:
            return CommandResult(
                "Progress is a number from 0 to 100, e.g. progress G-0012 50.", task.id
            )
        changes: dict[str, Any] = {"Progress": fraction}
        if task.status == "Not Started":
            changes["Status"] = "In Progress"
        _apply(ctx, task, "Progress", changes)
        return CommandResult(f"{task.id} progress {round(fraction * 100)}%.", task.id, changed=True)

    if command.name == "review":
        reviewer = default_reviewer(task.reviewer, task.doer, staff)
        assert reviewer is not None  # refusal() above answered a missing reviewer
        if task.status == "In Review":
            return _replace_review_file(task, ctx, reviewer.name)
        if not ctx.files and not task.review_file.strip() and not task.link.strip():
            # a review with nothing to review (it is applied at once now: say so, change nothing)
            return CommandResult(
                f"Attach the file to review {task.id}, e.g. reply with the file and "
                f'"review {task.id}". Nothing changed.',
                task.id,
            )
        changes = {"Status": "In Review"}
        if ctx.files:
            ctx.gmail.store_files(task.id, ctx.files)
            changes["Review file"] = files_label(ctx.files)
        _apply(ctx, task, "Sent for review", changes, "in_review")
        names = ", ".join(f.filename for f in ctx.files) or task.review_file.removeprefix(
            "In the GRC bot mailbox:").strip()  # fmt: skip
        shown = f" (file: {names})" if names else ""
        return CommandResult(
            f"{task.id} sent to {reviewer.name} for review{shown}.", task.id, changed=True
        )

    if command.name == "done":
        if not ctx.files and not task.link.strip():
            return CommandResult(
                f"Send the proof file with done {task.id}. Nothing changed.", task.id
            )
        changes = {"Status": "Done", "Submitted date": today}
        if ctx.files:
            ctx.gmail.store_files(task.id, ctx.files)
            changes["Link"] = files_label(ctx.files)
        _apply(ctx, task, "Done", changes)
        return CommandResult(f"{task.id} is Done. Thank you.", task.id, changed=True)

    if command.name == "submitted":
        return _submitted(command, task, ctx, now)

    return CommandResult("I didn't understand that command. Send help.")


def _sheet_edit(command: Command, ctx: CommandContext, now: datetime) -> CommandResult:
    """Apply the Manager's checked cell changes (DESIGN section 29). They are checked again, as
    the sheet may have changed since the preview."""
    from app import sheet_edit

    if ctx.actor.role != "Manager":
        return CommandResult("Only the manager can change the sheet by prompt. Nothing changed.")
    changes = sheet_edit.load(command.value)
    good, problems = sheet_edit.check(changes, ctx.store, now.date(), ctx.actor.name)
    if not good:
        return CommandResult("Nothing changed: " + "; ".join(problems))
    written = sheet_edit.apply(good, ctx.store, ctx.actor.name, now, ctx.message_id,
                               audit_user=ctx.actor.email or ctx.actor.name,
                               channel=ctx.channel)  # fmt: skip
    reply = "Changed:\n" + "\n".join(written)
    if problems:
        reply += "\nNot changed: " + "; ".join(problems)
    return CommandResult(reply, good[0].key if good[0].tab == "Master" else None, changed=True)


def _submitted(command: Command, task: Task, ctx: CommandContext, now: datetime) -> CommandResult:
    """The Doer reports how and when the task went to its requester (DESIGN section 28): Status
    Done, the method and time written, a file or link kept as proof (optional), Managers told."""
    from app import submission

    sent = submission.read(command.value, now)
    if sent is None:
        return CommandResult(
            f"How and when was {task.id} submitted? e.g. submitted {task.id} hardcopy to OJK "
            "today 15:30 (or by email, WhatsApp, portal). Nothing changed.",
            task.id,
        )
    header = ctx.store.master_header()
    stamp = f"Submitted {sent.at:%d %b %Y %H:%M} by {ctx.actor.name}: {sent.details}"
    changes: dict[str, Any] = {
        "Status": "Done",
        "Submitted date": sent.at.date(),
        "Notes": f"{task.notes}\n{stamp}" if task.notes else stamp,
    }
    if "Submission method" in header:
        changes["Submission method"] = sent.method
    if "Submitted at" in header:
        changes["Submitted at"] = sent.at
    if ctx.files:
        ctx.gmail.store_files(task.id, ctx.files)
        changes["Link"] = files_label(ctx.files)
    note = f"{sent.method}|{sent.at:%a %d %b %Y %H:%M}|{sent.details}"
    _apply(ctx, task, "Submitted", changes, "submitted", note)
    return CommandResult(
        f"{task.id} is Done: submitted by {sent.method.lower()} on {sent.at:%a %d %b %Y %H:%M}. "
        "The manager is told. Thank you.",
        task.id,
        changed=True,
    )


def task_status(task: Task, staff: list[StaffMember], today: date) -> str:
    """One task's state from the Sheet (`status G-0012`, "kapan deadline G-0012?"): no AI
    wording, no change."""
    if task.due_date is not None:
        left = (task.due_date - today).days
        when = (
            f"{-left} hari terlambat"
            if left < 0
            else "hari ini"
            if left == 0
            else f"{left} hari lagi"
        )
        due = f"due {task.due_date:%a %d %b %Y} ({when})"
    else:
        due = "belum ada due date"
    value = task.progress_value
    pct = round(value * 100) if value is not None else 0
    reviewer = default_reviewer(task.reviewer, task.doer, staff) if task.review_needed else None
    review = f", reviewer {reviewer.name}" if reviewer is not None else ""
    support = f", support {', '.join(task.supporters)}" if task.supporters else ""
    lines = [
        f"{task.id} – {task.title}: {due}, status {task.status}, progress {pct}%"
        f", doer {task.doer or '-'}{support}{review}."
    ]
    if task.awaiting_acceptance:
        lines.append(f"Waiting for {task.doer or 'the Doer'} to accept.")
    elif task.status == "Proposed":
        lines.append("Waiting for the manager's approval.")
    if task.status == "On Hold":
        blocked = [n for n in task.notes.splitlines() if n.startswith("Blocked ")]
        if blocked:
            lines.append(blocked[-1])
    if task.status == "Returned" and task.review_notes.strip():
        lines.append(f"Review notes: {task.review_notes.strip()}")
    if task.flags:
        lines.append(f"Flag: {'; '.join(task.flags)}")
    if task.last_updated is not None:
        lines.append(f"Last updated {task.last_updated:%d %b %Y %H:%M}.")
    return "\n".join(lines)


def _answer_assignment(command: Command, task: Task, ctx: CommandContext) -> CommandResult:
    """The Doer answers a PROMPT assignment (DESIGN section 27). They already have the files.
    Accept: Status In Progress, nothing else is sent. Decline: the task stays Proposed for the
    Manager, flagged with the reason."""
    actor = ctx.actor
    if not task.awaiting_acceptance:  # also a task closed in the Sheet meanwhile (QA-A2)
        return CommandResult(f"{task.id} is not waiting for your answer.", task.id)
    if actor.name.casefold() != task.doer.strip().casefold():
        return CommandResult(f"Only {task.doer or 'the Doer'} can answer for {task.id}.", task.id)
    if command.name == "accept":
        _apply(ctx, task, "Accepted", {"Acceptance": "Accepted", "Status": "In Progress"})
        return CommandResult(
            f"Thanks, {task.id} is yours and In Progress. The files are in the assignment email.",
            task.id,
            changed=True,
        )
    reason = command.value.strip() or "no reason given"
    flag = f"Declined by {actor.name}: {reason}"
    flags = "; ".join(dict.fromkeys([*task.flags, flag]))
    _apply(ctx, task, "Declined", {"Acceptance": "Declined", "Flag": flags}, "declined", reason)
    return CommandResult(
        f"Declined {task.id}. The manager is told and will reassign it.", task.id, changed=True
    )


def _reassign_for_acceptance(
    command: Command, task: Task, ctx: CommandContext, staff: list[StaffMember]
) -> CommandResult:
    """The Manager hands a declined (or unanswered) task to someone else: they are asked."""
    actor = ctx.actor
    if actor.role != "Manager":
        return CommandResult(f"{task.id} waits for the manager. Nothing changed.", task.id)
    target, helpers, problem = _team(command.value, actor, staff)
    if target is None:
        return CommandResult(f"{problem} Nothing changed.", task.id)
    owner, doer = owner_and_doer(target, staff)
    flags = "; ".join(f for f in task.flags if not f.startswith("Declined by"))
    changes: dict[str, Any] = {"Owner": owner, "Doer": doer, "Flag": flags}
    if helpers is not None:
        skip = (owner, doer, task.reviewer.strip())  # never the reviewer (QA-C4)
        changes["Support"] = "; ".join(h for h in helpers if h not in skip)
    if doer.casefold() == actor.name.casefold():
        changes.update({"Acceptance": "Accepted", "Status": "Not Started"})
        _apply(ctx, task, "Delegated", changes)
        return CommandResult(f"{task.id} is now yours and started.", task.id, changed=True)
    changes["Acceptance"] = "Pending"
    _apply(ctx, task, "Delegated", changes)
    return CommandResult(
        f"{task.id} goes to {doer}; they get the files and are asked YES or NO.",
        task.id,
        changed=True,
    )


def _day(value: date | None) -> str:
    return value.isoformat() if value else ""


def requested_date(text: str, today: date) -> date | None:
    """A date the person typed: "20 Nov", "20/11/2026", "2026-11-20", "this friday", "in 3 days"."""
    from app.extract.prompt import deadline
    from app.extract.rules import find_dates

    text = text.strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        pass
    hits = find_dates(text, today)
    if hits:
        return hits[0].value
    found, _ = deadline(f"deadline {text}", today)
    return found


def _replace_review_file(task: Task, ctx: CommandContext, reviewer: str) -> CommandResult:
    """`review G-xxxx` + a new file while the task is still In Review: the file under review is
    replaced and the reviewer is told, in the same conversation. No file: say what to do."""
    if not ctx.files:
        return CommandResult(
            f"{task.id} is already In Review"
            + (
                f" ({task.review_file.removeprefix('In the GRC bot mailbox:').strip()})"
                if task.review_file
                else ""
            )
            + f". To replace the file, send review {task.id} with the corrected file; "
            "to take it back, reply UNDO. Nothing changed.",
            task.id,
        )
    ctx.gmail.store_files(task.id, ctx.files)
    _apply(ctx, task, "Review file replaced", {"Review file": files_label(ctx.files)},
           "review_replaced")  # fmt: skip
    names = ", ".join(f.filename for f in ctx.files)
    return CommandResult(
        f"{task.id}: the file under review is now {names}. {reviewer} is told it replaces "
        "the earlier one.",
        task.id,
        changed=True,
    )


def _decide_extension(
    command: Command, task: Task, ctx: CommandContext, today: date
) -> CommandResult:
    """Manager only: the due date changes only on approval (DESIGN section 22)."""
    if ctx.actor.role != "Manager":
        return CommandResult("Only the manager can decide an extension. Nothing changed.", task.id)
    asked = progress.last_extension(ctx.store, task.id)
    wanted = requested_date(command.value, today) if command.value else None
    if wanted is None and asked is not None:
        wanted = progress.typed("Due date", asked.new_value)
    if not isinstance(wanted, date):
        return CommandResult(f"No extension was asked for {task.id}. Nothing changed.", task.id)
    if command.name == "extension_ok":
        _apply(ctx, task, "Extension approved", {"Due date": wanted}, "extension_approved",
               f"{_day(task.due_date)} -> {wanted.isoformat()}")  # fmt: skip
        return CommandResult(
            f"{task.id} is now due {wanted:%a %d %b %Y}. {task.doer} is told.",
            task.id,
            changed=True,
        )
    progress.log_note(ctx.store, task.id, ctx.actor.name, ctx.channel, ctx.message_id,
                      progress.EXTENSION_FIELD, wanted.isoformat(), _day(task.due_date),
                      "Extension rejected", ctx.now)  # fmt: skip
    notify("extension_rejected", task, ctx.store, ctx.gmail, ctx.sheet_url, wa=ctx.wa)
    return CommandResult(
        f"Extension for {task.id} rejected; still due {task.due_date:%a %d %b %Y}."
        if task.due_date
        else f"Extension for {task.id} rejected.",
        task.id,
        changed=True,
    )


def _snooze(command: Command, task: Task, ctx: CommandContext, today: date) -> CommandResult:
    """No reminders about the task for this person until a date: at most 2 working days ahead,
    never past the due date (DESIGN section 22)."""
    from app.reminders import next_workday

    holidays = ctx.store.config().holidays
    latest = next_workday(next_workday(today, holidays), holidays)
    until = requested_date(command.value, today) if command.value else None
    until = until or next_workday(today, holidays)
    note = ""
    if until > latest:
        until, note = latest, " (at most 2 working days)"
    if task.due_date is not None and until > task.due_date:
        until, note = task.due_date, " (not past the due date)"
    if until <= today:
        why = "overdue" if task.due_date and task.due_date < today else "due today"
        return CommandResult(f"{task.id} is {why}; it can't be snoozed.", task.id)
    progress.set_snooze(ctx.store, task.id, ctx.actor.name, until, ctx.now)
    progress.log_note(ctx.store, task.id, ctx.actor.name, ctx.channel, ctx.message_id,
                      progress.SNOOZE_FIELD, "", until.isoformat(), "Snoozed", ctx.now)  # fmt: skip
    return CommandResult(
        f"No reminders about {task.id} until {until:%a %d %b}{note}.", task.id, changed=True
    )


UNDO_LINE = "Reply UNDO within 24 hours to reverse it."


def _undo_line(result: CommandResult, ctx: CommandContext) -> str:
    """What to tell the person after a change applied with no YES: how to take it back."""
    group = progress.last_change(ctx.store, ctx.actor.name, result.task_id, ctx.now or clock.now())
    return UNDO_LINE if progress.undoable(group) else ""


# What an undone change tells the people the first notice went to (owner, 16 Dec 2026).
UNDO_EVENTS = {
    "Sent for review": "review_withdrawn",
    "Review file replaced": "review_replaced",
    "Approved": "approval_withdrawn",
    "Returned": "return_withdrawn",
    "Submitted": "submission_withdrawn",
    "Extension approved": "extension_reopened",
    "Extension rejected": "extension_reopened",
}
_GUARDED = ("Status", "Due date", "Doer")  # must still be as the change left them


def _undo(task_id: str | None, ctx: CommandContext) -> CommandResult:
    """Reverse the person's last change (on `task_id`, or their last on any task) within 24
    hours, and tell the people the change was told to. Refused when the task has moved on
    since (e.g. an approval after the Doer already submitted)."""
    store = ctx.store
    group = progress.last_change(store, ctx.actor.name, task_id, ctx.now)
    if not group:
        return CommandResult("Nothing of yours to undo in the last 24 hours.", task_id)
    target = group[0].task_id
    if not progress.undoable(group):
        return CommandResult(f"Your last change on {target} can't be undone.", target)
    task = next((t for t in store.tasks() if t.id == target), None)
    if task is None:
        return CommandResult(f"I can't find {target}. Nothing changed.", target)
    now_values = task.model_dump(by_alias=True)
    for row in group:
        if row.field in _GUARDED and progress.text_of(now_values.get(row.field)) != row.new_value:
            return CommandResult(
                f"{target} changed after your change ({row.field} is now "
                f"{progress.text_of(now_values.get(row.field)) or '(blank)'}), so I can't undo it. "
                "Nothing changed.",
                target,
            )
    changes: dict[str, Any] = {}
    for row in group:
        if row.field == progress.SNOOZE_FIELD:
            progress.clear_snooze(store, target, ctx.actor.name)
        elif row.field == progress.EXTENSION_FIELD:
            continue  # a request: the manager simply does not approve it
        else:
            changes[row.field] = progress.typed(row.field, row.old_value)
    action = next((a for a in UNDO_EVENTS if group[0].note.startswith(a)), "")
    event = UNDO_EVENTS.get(action, "")
    said = "rejected" if action == "Extension rejected" else "approved"
    if changes:
        _apply(ctx, task, "Undo", changes, event, said if event == "extension_reopened" else "")
    else:
        progress.log_note(store, target, ctx.actor.name, ctx.channel, ctx.message_id,
                          group[0].field, group[0].new_value, "", "Undo", ctx.now)  # fmt: skip
        if event:
            notify(event, task, store, ctx.gmail, ctx.sheet_url, note=said, wa=ctx.wa)
    fields = ", ".join(row.field for row in group)
    told = " The people it was told to are told." if event else ""
    return CommandResult(f"Undone on {target}: {fields}.{told}", target, changed=True)


def _assign(
    command: Command, task: Task, ctx: CommandContext, staff: list[StaffMember]
) -> CommandResult:
    actor = ctx.actor
    if len(_names(command.value)) > 1:  # "assign G-0012 to cia and enzo" (section 25)
        return _assign_team(command, task, ctx, staff)
    target = actor if is_me(command.value) else match_staff_name(command.value, staff)
    if target is None:
        return CommandResult(f'I can\'t find "{command.value}" in Staff. Nothing changed.', task.id)
    problem = delegation_problem(actor, task.owner, task.doer, target, staff)
    if problem:
        return CommandResult(f"You can't reassign {task.id}: {problem}. Nothing changed.", task.id)
    if target.name.casefold() == task.doer.casefold():
        return CommandResult(f"{target.name} is already the Doer of {task.id}.", task.id)
    changes: dict[str, Any] = {"Doer": target.name}
    if actor.role == "Manager" and target.name != actor.name:
        owner, doer = owner_and_doer(target, staff)
        changes = {"Owner": owner, "Doer": doer}
    _apply(ctx, task, "Delegated", changes, "assigned")
    return CommandResult(
        f"{task.id} is now with {changes['Doer']}. They are told.", task.id, changed=True
    )


def _names(value: str) -> list[str]:
    """`cia and enzo` → two names; `Staff D, thanks` → one (section 25)."""
    return split_team(value.replace(";", ",")) or [value.strip()]


def _team(
    value: str, actor: StaffMember, staff: list[StaffMember]
) -> tuple[StaffMember | None, list[str] | None, str]:
    """`cia and enzo` → (Cia, [Enzo], ""): the first is the Doer, the rest Support. One name →
    (person, None, ""): Support is left as it is. Unknown name → (None, None, why)."""
    names = _names(value)
    people: list[StaffMember] = []
    for name in names:
        person = actor if is_me(name) else match_staff_name(name, staff)
        if person is None:
            return None, None, f'I can\'t find "{name}" in Staff.'
        if person not in people:
            people.append(person)
    helpers = [p.name for p in people[1:]] if len(names) > 1 else None
    return people[0], helpers, ""


def _assign_team(
    command: Command, task: Task, ctx: CommandContext, staff: list[StaffMember]
) -> CommandResult:
    """The Manager sets the Doer and Support in one go (section 25)."""
    actor = ctx.actor
    if actor.role != "Manager":
        return CommandResult(
            "Only the manager can give a task to several people. Nothing changed.", task.id
        )
    target, helpers, problem = _team(command.value, actor, staff)
    if target is None:
        return CommandResult(f"{problem} Nothing changed.", task.id)
    owner, doer = owner_and_doer(target, staff)
    support = [h for h in helpers or [] if h not in (owner, doer, task.reviewer.strip())]
    changes: dict[str, Any] = {"Owner": owner, "Doer": doer, "Support": "; ".join(support)}
    _apply(ctx, task, "Delegated", changes, "assigned")
    helping = f", with {', '.join(support)} supporting" if support else ""
    return CommandResult(
        f"{task.id} is now with {doer}{helping}. They are told.", task.id, changed=True
    )


def reviewer_for(task: Task, staff: list[StaffMember]) -> StaffMember | None:
    return default_reviewer(task.reviewer, task.doer, staff)


__all__ = ["CommandContext", "CommandResult", "managers", "reviewer_for", "run_command"]
