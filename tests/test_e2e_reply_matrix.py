"""Phase 3: a reply to any email the bot sends reaches its task, never a new task, never silence.

For each kind of email the bot sends (tests/e2e_world.py: acknowledgement, assignment, YES / NO
question, morning / due-today / last-call reminder, review request, approved, returned,
extension decision, "Reply YES to confirm", hint), a person writes back in each shape:

    thread     Gmail's Reply in the same thread. A bot email whose subject has no task ID
               (acknowledgement, reminders) makes this the "no ID, known thread" case; for the
               others a Reply keeps "[GRC] G-0001" in the subject (editing it out makes Gmail
               start a new thread, which is the next shape).
    subject    a thread the bot does not know (Gmail split it), the task ID only in the subject
    new_email  a new email with its own subject, the task ID only in the text

from the Doer, Support, Owner, Reviewer and Manager. Staff P is the Doer of both G-0001 and
G-0002, so an answer about the wrong task shows. Real MIME through the production routes.

Expected-to-fail cases name their bug; they fail on the live code and pass once it is fixed:
    C1  a reply the bot cannot read, in a task's own thread, is filed in Notes with no answer
    C3  an email about a task that the bot cannot read becomes a new task
    C9  with Gemini working, a Reviewer's or Manager's command in a bot thread is filed in Notes
    C10 an unclear reply to a reminder listing several tasks gets a help text naming none of them
    C11 an update to a task the Doer has not accepted yet is previewed, then refused at YES with
        "waiting for the manager's approval". Decided 15 Dec 2026: the Doer's update accepts the
        task (Acceptance Accepted, In Progress) and the update is saved, on the one YES.
"""

from __future__ import annotations

import pytest

from tests.e2e_world import (
    DAY,
    KINDS,
    ROLES,
    K,
    Kind,
    P,
    accepted,
    answered,
    at,
    confirm,
    set_cells,
)
from tests.gmail_api_fake import Stored
from tests.mail_e2e import Mail, Person, Received

SHAPES = ["thread", "subject", "new_email"]
UNCLEAR = "Hmm, the figures on page 3 look different from last month."
PENDING = ("yes_no_question", "hint")  # G-0001 still waits for the Doer's YES / NO
UNACCEPTED = (*PENDING, "acknowledgement")  # built before the Doer's YES


def write(mail: Mail, shape: str, person: Person, got: Received, task_id: str, text: str) -> Stored:
    mail.later(5)
    if shape == "thread":
        return mail.reply(person, got, text)
    if shape == "subject":
        subject = got.subject if task_id in got.subject else f"{got.subject} {task_id}"
        return mail.send(person, subject if subject.startswith("Re:") else f"Re: {subject}", text)
    return mail.send(person, "Quick question", text)


def state(mail: Mail) -> dict[str, tuple]:
    return {
        t.id: (t.status, t.progress, t.doer, t.due_date, t.review_file, t.acceptance)
        for t in mail.tasks()
        if t.id.startswith("G-")
    }


def xfail(bug: str) -> pytest.MarkDecorator:
    return pytest.mark.xfail(strict=True, raises=AssertionError, reason=bug)


C1 = "C1 a reply the bot cannot read, in its task's thread, is filed in Notes with no answer"
C3 = "C3 an email about a task that the bot cannot read becomes a new task"
C9 = "C9 with Gemini working, a Reviewer's or Manager's command in a bot thread gets no answer"
C11 = "C11 the Doer's update to a task they have not accepted does not accept it"


def _unclear_marks(kind: Kind, shape: str, role: str) -> list:
    if shape != "thread":
        return [xfail(C3)]
    if kind.name in PENDING and role == "Doer":
        return []  # the YES / NO question's own hint
    return [xfail(C1)]


# --- not understood: a hint naming the task, nothing changes -------------------------------------


@pytest.mark.parametrize(
    ("kind", "shape", "role"),
    [
        pytest.param(k, s, r, id=f"{k.name}-{s}-{r}", marks=_unclear_marks(k, s, r))
        for k in KINDS
        for s in SHAPES
        for r in ROLES
    ],
)
def test_a_reply_the_bot_cannot_read_gets_a_hint_naming_its_task(mail, kind, shape, role):
    got = kind.build(mail)
    before = state(mail)
    text = UNCLEAR if shape != "new_email" else f"About {kind.task}: {UNCLEAR}"
    sent = write(mail, shape, ROLES[role], got, kind.task, text)
    mail.run("backup")
    assert set(state(mail)) == set(before), "a new task was logged"
    answers = mail.replies_to(sent)
    assert answers, "no answer at all"
    assert kind.task in answers[-1].text, f"the answer does not name {kind.task}"
    assert state(mail) == before, "something changed"


# --- understood: the change goes to the right one of the Doer's two tasks -------------------------


def _understood_marks(kind: Kind, shape: str) -> list:
    return [xfail(C11)] if kind.name in UNACCEPTED else []


@pytest.mark.parametrize("ai", ["up", "down"])
@pytest.mark.parametrize(
    ("kind", "shape"),
    [
        pytest.param(k, s, id=f"{k.name}-{s}", marks=_understood_marks(k, s))
        for k in KINDS
        for s in SHAPES
    ],
)
def test_an_update_in_any_shape_reaches_its_task(mail, kind, shape, ai):
    got = kind.build(mail)
    if ai == "down":
        mail.ai.down()
    other = "G-0002" if kind.task == "G-0001" else "G-0001"
    before = state(mail)
    text = f"{kind.task} 70" if shape == "new_email" else "70%"
    sent = write(mail, shape, P, got, kind.task, text)
    mail.run("backup")
    [answer] = mail.replies_to(sent)
    assert state(mail) == before  # nothing before YES
    assert f"Progress {kind.task}: 0% → 70%" in answer.text and other not in answer.text
    confirm(mail, P, sent)
    after = state(mail)
    assert after[kind.task][1] == "0.7" and after[other] == before[other]
    if kind.name in UNACCEPTED:  # the Doer's update is their YES to the assignment (C11)
        assert (after[kind.task][0], after[kind.task][5]) == ("In Progress", "Accepted")


# --- C9: the Reviewer's and the Manager's commands in their own thread ----------------------------


def _review_email(mail: Mail) -> Received:
    return next(k for k in KINDS if k.name == "review_request").build(mail)


@pytest.mark.parametrize("ai", [pytest.param("up", marks=xfail(C9)), "down"])
@pytest.mark.parametrize(
    ("line", "preview"),
    [
        ("approve G-0001", "Status G-0001: In Review → Approved"),
        ("return G-0001 the totals are wrong", "Status G-0001: In Review → Returned"),
    ],
)
def test_the_reviewers_verdict_in_the_review_thread(mail, ai, line, preview):
    review = _review_email(mail)
    if ai == "down":
        mail.ai.down()
    sent = mail.reply(ROLES["Reviewer"], review, line)
    mail.run("backup")
    answers = mail.replies_to(sent)
    assert answers, "no answer"
    assert preview in answers[0].text and "Reply YES" in answers[0].text


@pytest.mark.parametrize("ai", [pytest.param("up", marks=xfail(C9)), "down"])
def test_the_managers_extension_decision_in_its_thread(mail, ai):
    ask = accepted(mail)
    at(mail, DAY, 15, 0)
    asked_for = mail.reply(P, ask, "extension G-0001 11 Dec 2026")
    mail.run("backup")
    confirm(mail, P, asked_for)
    request = mail.last(K, "extension asked")
    if ai == "down":
        mail.ai.down()
    sent = mail.reply(K, request, "approve extension G-0001")
    mail.run("backup")
    answers = mail.replies_to(sent)
    assert answers, "no answer"
    assert "Reply YES" in answers[0].text and "G-0001" in answers[0].text


# --- a reminder that lists two tasks ----------------------------------------------------------


def _two_task_reminder(mail: Mail) -> Received:
    from datetime import date

    accepted(mail)
    set_cells(mail, "G-0001", {"Due date": "2026-12-03"})
    set_cells(mail, "G-0002", {"Due date": "2026-12-03", "Status": "In Progress"})
    at(mail, date(2026, 12, 2), 10, 5)
    assert mail.http.post("/jobs/reminders").status_code == 200
    mail._deliver_outgoing()
    return mail.last(P, "Your tasks")


def test_a_number_in_reply_to_a_two_task_reminder_asks_which_task(mail):
    reminder = _two_task_reminder(mail)
    before = state(mail)
    sent = mail.reply(P, reminder, "70%")
    mail.run("backup")
    assert answered(mail, sent).text == (
        "Which task? Reply with its ID.\n"
        "• G-0001 – Data request (due 03 Dec)\n"
        "• G-0002 – Quarterly return (due 03 Dec)\n"
    )
    assert state(mail) == before


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="C10 help names no task")
def test_unclear_reply_to_a_two_task_reminder_names_both_tasks(mail):
    reminder = _two_task_reminder(mail)
    sent = mail.reply(P, reminder, UNCLEAR)
    mail.run("backup")
    text = answered(mail, sent).text
    assert "G-0001" in text and "G-0002" in text and "G-0012" not in text
