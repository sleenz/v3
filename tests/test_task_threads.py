"""An email about an existing task is an update, never a new task (DESIGN section 30).

From a live report (1 Dec 2026): the Doer replied in the task's email thread with a file and
"I'm done, here's the file, and please ask Pak Dicki for review". With Gemini failing, the first
reply was silently added to Notes and the second became a new task. Fakes only; made-up people
(Staff P does the task, Staff K is the Manager). Monday 26 Oct 2026, 09:00 Asia/Hong_Kong.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from app import clock
from app.gmail import process_inbox
from app.jobs import run_changes
from app.models import Attachment, Task
from app.pipeline import Services
from app.schedule import run_reminders
from app.whatsapp import WaContext, WAMessage, handle_message
from tests.fakes import (
    FakeAIProvider,
    FakeDriveStore,
    FakeGmailClient,
    FakeQueue,
    FakeSheetsBackend,
    FakeSheetStore,
    FakeWhatsApp,
)

XLSX = Attachment(filename="data.xlsx", mime="application/vnd.ms-excel", data=b"x" * 2000)
DONE = "I'm done, here's the file, and please ask Staff K for review."
P_MAIL, K_MAIL = "staff.p@example.com", "staff.k@example.com"


def world(ai_on: bool = True, ai=None):
    data = FakeSheetsBackend.from_fixtures()
    for row in data.tabs["Config"]:
        if row and row[0] == "Allowed senders":
            row[1] = "@example.com"
        if row and row[0] == "AI provider":
            row[1] = "Gemini API key" if ai_on else "Off"
    store = FakeSheetStore(data)
    store.load()
    ai = ai or FakeAIProvider(error=TimeoutError(), reply=TimeoutError())  # Gemini failing
    services = Services(store=store, drive=FakeDriveStore(), ai=ai)
    gmail = FakeGmailClient()
    run_changes(store, gmail, "")  # baseline
    task, _ = store.append_task(Task.model_validate(
        {"Title": "Data request", "Owner": "Staff P", "Doer": "Staff P", "Status": "Not Started",
         "Source ID": "src-req"}))  # fmt: skip
    store.load()
    run_changes(store, gmail, "")  # the assignment email to Staff P
    [assignment] = [m for m, _ in gmail.sent if "You have been assigned" in m.text]
    return services, gmail, task, assignment


def assignment_thread(services, task_id: str) -> str:
    row = next(r for r in services.store.backend.tabs["_outbox"][1:] if task_id in str(r))
    return str(row[3]).lstrip("'")


def now_task(services, task_id: str) -> Task:
    services.store.load()
    return next(t for t in services.store.tasks() if t.id == task_id)


def new_tasks(services) -> list[str]:
    services.store.load()
    return [t.id for t in services.store.tasks() if t.source_id.startswith("r")]


def send(gmail, services, message_id: str, body: str, **extra):
    extra.setdefault("sender_email", P_MAIL)
    gmail.add(message_id, body_text=body, **extra)
    services.store.load()
    return process_inbox(gmail, services)


def last_reply(gmail) -> str:
    return gmail.replies[-1][1].text


# --- the live case ------------------------------------------------------------------------------


def test_done_and_review_with_a_file_in_the_assignment_thread_proposes_the_review():
    services, gmail, task, assignment = world()
    thread = assignment_thread(services, task.id)
    send(gmail, services, "r1", DONE, thread_id=thread, subject=f"Re: {assignment.subject}",
         attachments=[XLSX])  # fmt: skip
    ask = last_reply(gmail)
    assert f"Kirim {task.id} untuk review ke Staff K" in ask and "(file: data.xlsx)" in ask
    assert "Not Started → In Review" in ask and "Reply YES" in ask
    assert new_tasks(services) == [] and now_task(services, task.id).status == "Not Started"
    send(gmail, services, "r1-yes", "YES", thread_id=thread, subject=f"Re: {assignment.subject}")
    saved = now_task(services, task.id)
    assert saved.status == "In Review" and "data.xlsx" in saved.review_file
    [to_reviewer] = [m for m, _ in gmail.sent if K_MAIL in m.to and "review" in m.subject]
    assert [a.filename for a in to_reviewer.attachments] == ["data.xlsx"]
    assert new_tasks(services) == []


def test_the_task_id_in_the_subject_alone_is_enough():
    services, gmail, task, assignment = world()
    send(gmail, services, "r1", DONE, thread_id="thread-unknown-to-the-bot",
         subject=f"Re: {assignment.subject}", attachments=[XLSX])  # fmt: skip
    assert f"Kirim {task.id} untuk review" in last_reply(gmail)
    assert new_tasks(services) == []


@pytest.mark.parametrize("gemini_works", [True, False])
def test_a_new_email_reusing_the_task_subject_is_the_review(gemini_works):
    """The live shape (screenshot, 1 Dec 2026): not a reply, no "Re:", a new Gmail thread, the
    bot's subject copied word for word, the file attached."""
    reading = {"task_id": None, "intent": "review", "progress": None, "note": None,
               "requested_date": None, "reply_to_user": "", "confidence": 0.9}  # fmt: skip
    ai = FakeAIProvider(reply=reading) if gemini_works else None
    services, gmail, task, assignment = world(ai=ai)
    send(gmail, services, "r1", DONE, thread_id="thread-r1", subject=assignment.subject,
         attachments=[XLSX])  # fmt: skip
    assert f"Kirim {task.id} untuk review ke Staff K" in last_reply(gmail)
    assert new_tasks(services) == []
    yes_subject = f"Re: {assignment.subject}"
    send(gmail, services, "r1-yes", "YES", thread_id="thread-r1", subject=yes_subject)
    assert now_task(services, task.id).status == "In Review" and new_tasks(services) == []


def test_review_phrase_with_a_file_and_the_ai_off_uses_the_rules():
    services, gmail, task, _ = world(ai_on=False)
    send(gmail, services, "r1", "sudah selesai, tolong review ya", subject=f"{task.id} file",
         attachments=[XLSX])  # fmt: skip
    assert f"Kirim {task.id} untuk review" in last_reply(gmail)
    assert new_tasks(services) == []


def test_a_prompt_line_in_a_reply_to_the_task_email_is_still_about_the_task():
    """The Doer writes PROMPT: by habit and Gmail split the thread: still G-xxxx's review."""
    services, gmail, task, assignment = world()
    send(gmail, services, "r1", "PROMPT: I'm finished, please send this to Staff K for review",
         thread_id="thread-unknown-to-the-bot", subject=f"Re: {assignment.subject}",
         attachments=[XLSX])  # fmt: skip
    assert f"Kirim {task.id} untuk review ke Staff K" in last_reply(gmail)
    assert new_tasks(services) == []


def test_the_ai_reads_the_reply_first_when_gemini_works():
    reading = {"task_id": None, "intent": "review", "progress": None, "note": None,
               "requested_date": None, "reply_to_user": "", "confidence": 0.9}  # fmt: skip
    ai = FakeAIProvider(reply=reading)
    services, gmail, task, assignment = world(ai=ai)
    thread = assignment_thread(services, task.id)
    send(gmail, services, "r1", "ini sudah siap, tolong teruskan ke atasan ya", thread_id=thread,
         subject=f"Re: {assignment.subject}")  # fmt: skip
    assert ai.reply_calls  # no rule knows these words (and no file): only the AI's reading can
    assert f"Kirim {task.id} untuk review" in last_reply(gmail)
    assert not any(k.startswith("ai:") for k in services.store.failures())


def test_an_outsider_replying_to_the_task_email_is_noted_not_logged():
    services, gmail, task, assignment = world()
    send(gmail, services, "r1", "Thanks, noted", sender_email="partner@example.com",
         thread_id="thread-unknown-to-the-bot", subject=f"Re: {assignment.subject}")  # fmt: skip
    assert new_tasks(services) == [] and "Thanks, noted" in now_task(services, task.id).notes


# --- not understood: a hint, never a new task --------------------------------------------------


def test_unknown_text_in_a_task_thread_gets_a_hint_and_changes_nothing():
    services, gmail, task, assignment = world()
    thread = assignment_thread(services, task.id)
    run = send(gmail, services, "r1", "hmm, about the numbers on page 3", thread_id=thread,
               subject=f"Re: {assignment.subject}")  # fmt: skip
    hint = last_reply(gmail)
    assert f"I couldn't tell what to change on {task.id}" in hint and f"review {task.id}" in hint
    assert "reply NEW" not in hint  # a reply in the task's own thread is never a new request
    saved = now_task(services, task.id)
    assert saved.status == "Not Started" and "about the numbers on page 3" in saved.notes
    assert new_tasks(services) == [] and run.created == 0


def test_a_file_without_words_in_a_task_thread_offers_the_review():
    services, gmail, task, assignment = world()
    thread = assignment_thread(services, task.id)
    send(gmail, services, "r1", "see attached", thread_id=thread,
         subject=f"Re: {assignment.subject}", attachments=[XLSX])  # fmt: skip
    ask = last_reply(gmail)
    assert "I read this as: send it for review" in ask and "Reply YES" in ask


def test_a_new_email_naming_the_task_can_still_be_logged_with_new():
    services, gmail, task, _ = world()
    send(gmail, services, "r1", f"For {task.id}: the regulator also wants the Q4 figures",
         subject="Q4 figures")  # fmt: skip
    assert "reply NEW" in last_reply(gmail) and new_tasks(services) == []
    send(gmail, services, "r2", "NEW", thread_id="thread-r1", subject="Re: Q4 figures")
    services.store.load()
    assert [t.source_id for t in services.store.tasks() if t.source_id.startswith("r")] == ["r1"]
    assert "Logged your email as a new request" in last_reply(gmail)


# --- no silent drops ---------------------------------------------------------------------------


def test_a_message_that_errors_leaves_a_failures_row_and_stays_unread(monkeypatch):
    services, gmail, _, assignment = world()
    import app.gmail as gmail_module

    def boom(*args, **kwargs):
        raise RuntimeError("sheet hiccup")

    monkeypatch.setattr(gmail_module, "_task_message", boom)
    send(gmail, services, "r1", "anything", thread_id="t-x", subject=f"Re: {assignment.subject}")
    row = services.store.failures()["r1"]
    assert (row.count, row.last_error) == (1, "RuntimeError")
    assert "UNREAD" in gmail.labels("r1")  # retried by the next run


def test_a_reply_that_cannot_be_sent_leaves_a_failures_row():
    services, gmail, task, assignment = world()
    thread = assignment_thread(services, task.id)

    def refuse(*args, **kwargs):
        raise OSError("send refused")

    gmail.reply = refuse  # type: ignore[method-assign]
    send(gmail, services, "r1", "hmm", thread_id=thread, subject=f"Re: {assignment.subject}")
    assert services.store.failures()["reply:r1"].last_error == "OSError"


# --- outsiders ---------------------------------------------------------------------------------


def test_someone_outside_staff_naming_a_task_in_a_new_email_is_still_a_request():
    services, gmail, task, _ = world()
    send(gmail, services, "r1", f"Following up on {task.id}: please also send the Q4 data",
         sender_email="partner@example.com", subject="Follow-up")  # fmt: skip
    assert len(new_tasks(services)) == 1


# --- the Manager is told when Gemini fails ------------------------------------------------------


def test_gemini_failures_head_the_managers_summary():
    services, gmail, task, assignment = world()
    thread = assignment_thread(services, task.id)
    send(gmail, services, "r1", "hmm", thread_id=thread, subject=f"Re: {assignment.subject}")
    services.store.load()
    assert services.store.failures()["ai:2026-10-26"].count >= 1
    run_reminders(services.store, gmail, None, "",
                  now=datetime(2026, 10, 26, 10, 15, tzinfo=clock.TZ))  # fmt: skip
    [summary] = [m for m, _ in gmail.sent if K_MAIL in m.to and "Team summary" in m.subject]
    first_section = summary.text.split("\n\n")[1]  # after the intro line
    assert first_section.startswith("ALERT: Gemini (AI) is failing")
    assert "TimeoutError" in summary.text or "Timeout" in summary.text


def test_no_alert_when_gemini_works():
    ai = FakeAIProvider(reply={"task_id": None, "intent": "unknown", "progress": None,
                               "note": None, "requested_date": None, "reply_to_user": "",
                               "confidence": 0.9})  # fmt: skip
    services, gmail, task, assignment = world(ai=ai)
    thread = assignment_thread(services, task.id)
    send(gmail, services, "r1", "hmm", thread_id=thread, subject=f"Re: {assignment.subject}")
    assert not any(k.startswith("ai:") for k in services.store.failures())


# --- WhatsApp ----------------------------------------------------------------------------------


@pytest.mark.parametrize("ai_on", [True, False])
def test_whatsapp_text_naming_a_task_gets_a_hint_not_a_new_request(ai_on):
    services, gmail, task, _ = world(ai_on=ai_on)
    for row in services.store.backend.tabs["Staff"]:
        row.append("WhatsApp opt-in" if row and row[0] == "Staff ID" else "Yes")
    services.store.load()
    ctx = WaContext(services=services, wa=FakeWhatsApp(), queue=FakeQueue(), gmail=gmail)
    text = f"{task.id} hmm soal angka"
    message = WAMessage(id="w1", sender="85255500016", received_at=clock.now(), kind="text",
                        text=text)  # fmt: skip
    outcome = handle_message(message, ctx)
    assert outcome == "reply_not_understood"
    assert not [r for r in services.store.wa_pending() if r.kind == "draft"]  # no request draft
