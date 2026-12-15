"""Phase 5: confirmation safety, end to end (real MIME through the production routes).

A typed change waits for YES in the thread where the bot asked (DESIGN section 22; QA6-C1).
- YES confirms only the change it was asked about; two pending changes, two YESes, each its own.
- YES twice, YES in another thread, YES after 30 minutes, NO / Batal: nothing changes.
- The same message read twice (the label change failed, so the next run reads it again; the
  push and the 10-minute backup run both read the inbox): one change only.

Team from tests/e2e_world.py: Staff P is the Doer of G-0001 (In Progress) and G-0002
(Not Started); Staff A is their Owner; Staff J reviews G-0001.

Expected-to-fail tests name their bug:
    C17 one open question per person: a second preview replaces the first without a word, and
        the YES to the first gets no answer and changes nothing
    C18 a YES with nothing waiting in that thread gets no answer; as a new email it is logged
        as a new task
    C19 an update read twice (its label change failed) gets the preview twice
"""

from __future__ import annotations

import pytest

from tests.e2e_world import DAY, A, J, P, accepted, at
from tests.gmail_api_fake import Stored
from tests.mail_e2e import Mail, Person, Received, xlsx

C17 = "C17 a second pending change replaces the first; the first YES gets no answer"
C18 = "C18 a YES with nothing waiting gets no answer, or becomes a new task"
C19 = "C19 an update read twice gets the preview twice"
ENTRIES = [("push", "backup"), ("backup", "push")]


def xfail(bug: str) -> pytest.MarkDecorator:
    return pytest.mark.xfail(strict=True, raises=AssertionError, reason=bug)


def world(mail: Mail) -> tuple[Received, Received]:
    """G-0001 accepted; both assignment emails in Staff P's mailbox; 13:00."""
    ask = accepted(mail)
    second = mail.last(P, "G-0002 – Quarterly return")
    at(mail, DAY, 13, 0)
    return ask, second


def write(mail: Mail, person: Person, original: Received, text: str, entry: str = "backup",
          files=()) -> Stored:  # fmt: skip
    mail.later(1)
    sent = mail.reply(person, original, text, files=files)
    mail.run(entry)
    return sent


def answer(mail: Mail, stored: Stored) -> Received:
    answers = mail.replies_to(stored)
    assert answers, "no answer"
    return answers[-1]


def state(mail: Mail) -> dict[str, tuple[str, str]]:
    return {t.id: (t.status, t.progress) for t in mail.tasks() if t.id.startswith("G-")}


def progress_rows(mail: Mail) -> list[tuple]:
    return [r for task in ("G-0001", "G-0002") for r in mail.progress(task) if r[0] == "Progress"]


# --- YES confirms only what it was asked about ----------------------------------------------------


def test_yes_confirms_only_the_change_it_was_asked_about(mail):
    ask, _ = world(mail)
    preview = answer(mail, write(mail, P, ask, "70%"))
    assert "Progress G-0001: 0% → 70%" in preview.text
    done = answer(mail, write(mail, P, preview, "YES"))
    assert done.text == "G-0001 progress 70%.\n"
    assert state(mail) == {"G-0001": ("In Progress", "0.7"), "G-0002": ("Not Started", "")}


def test_two_people_two_pending_changes_each_yes_is_their_own(mail):
    ask, second = world(mail)
    from_doer = answer(mail, write(mail, P, second, "40%"))
    from_owner = answer(mail, write(mail, A, ask, "80%"))
    assert "G-0002" in from_doer.text and "G-0001" in from_owner.text
    write(mail, P, from_doer, "YES")
    assert state(mail) == {"G-0001": ("In Progress", ""), "G-0002": ("In Progress", "0.4")}
    write(mail, A, from_owner, "ya")
    assert state(mail) == {"G-0001": ("In Progress", "0.8"), "G-0002": ("In Progress", "0.4")}


@pytest.mark.parametrize("order", ["first_then_second", "second_then_first"])
def test_two_pending_changes_on_two_tasks_each_yes_goes_to_its_own(mail, order):
    ask, second = world(mail)
    first_preview = answer(mail, write(mail, P, ask, "70%"))
    second_preview = answer(mail, write(mail, P, second, "40%"))
    previews = [first_preview, second_preview]
    if order == "second_then_first":
        previews.reverse()
    for preview in previews:
        yes = write(mail, P, preview, "YES")
        assert answer(mail, yes).text.endswith("%.\n"), "the YES did not save its change"
    assert state(mail) == {"G-0001": ("In Progress", "0.7"), "G-0002": ("In Progress", "0.4")}


# --- YES twice, in another thread, too late; NO ---------------------------------------------------


def test_yes_twice_changes_nothing_the_second_time(mail):
    ask, _ = world(mail)
    preview = answer(mail, write(mail, P, ask, "70%"))
    done = answer(mail, write(mail, P, preview, "YES"))
    again = write(mail, P, preview, "YES")  # again, to the question
    write(mail, P, done, "YES")  # again, to the answer
    assert answer(mail, again).text.startswith("Nothing is waiting for your YES or NO")
    assert state(mail)["G-0001"] == ("In Progress", "0.7")
    assert len(progress_rows(mail)) == 1
    assert [t.id for t in mail.tasks() if t.id.startswith("G-")] == ["G-0001", "G-0002"]


def test_yes_in_another_tasks_thread_changes_nothing(mail):
    ask, second = world(mail)
    write(mail, P, ask, "70%")
    before = state(mail)
    write(mail, P, second, "YES")  # the question was asked in G-0001's thread
    assert state(mail) == before and progress_rows(mail) == []
    assert [t.id for t in mail.tasks() if t.id.startswith("G-")] == ["G-0001", "G-0002"]


def test_yes_in_another_thread_is_answered(mail):
    ask, second = world(mail)
    write(mail, P, ask, "70%")
    stray = write(mail, P, second, "YES")
    assert "G-0001" in answer(mail, stray).text  # e.g. reply YES in G-0001's thread


def test_yes_as_a_new_email_is_not_a_new_task(mail):
    ask, _ = world(mail)
    write(mail, P, ask, "70%")
    before = state(mail)
    mail.later(1)
    stray = mail.send(P, "Re: progress", "YES")
    mail.run("backup")
    assert state(mail) == before, "a new task was logged"
    assert "G-0001" in answer(mail, stray).text


def test_yes_after_the_window_changes_nothing(mail):
    """Config "Confirm window (minutes)" blank (as production): the question asked on Tuesday
    13:01 waits until Workday end on the next working day, Wednesday 19:00."""
    from datetime import datetime

    ask, _ = world(mail)
    preview = answer(mail, write(mail, P, ask, "70%"))
    assert "This waits until Wed 02 Dec 19:00." in preview.text
    mail.at(datetime(2026, 12, 2, 19, 5))
    late = answer(mail, write(mail, P, preview, "YES"))
    assert late.text == (
        "That question expired (Wed 02 Dec 19:00), so nothing changed on G-0001. Send it again if "
        "you still want it.\n"
    )
    assert state(mail)["G-0001"] == ("In Progress", "") and progress_rows(mail) == []


def test_a_yes_after_thirty_one_minutes_now_counts(mail):
    ask, _ = world(mail)
    preview = answer(mail, write(mail, P, ask, "70%"))
    mail.later(31)
    write(mail, P, preview, "YES")
    assert state(mail)["G-0001"] == ("In Progress", "0.7")


@pytest.mark.parametrize("word", ["NO", "no", "Batal", "batal.", "tidak", "cancel", "no thanks"])
def test_no_or_batal_cancels_and_changes_nothing(mail, word):
    ask, _ = world(mail)
    preview = answer(mail, write(mail, P, ask, "70%"))
    cancelled = answer(mail, write(mail, P, preview, word))
    assert cancelled.text == "Cancelled. Nothing changed.\n"
    write(mail, P, preview, "YES")  # a YES after the NO does not bring it back
    assert state(mail)["G-0001"] == ("In Progress", "") and progress_rows(mail) == []


# --- the same message read twice ---------------------------------------------------------------


@pytest.mark.parametrize(("first", "again"), ENTRIES)
def test_a_yes_read_twice_changes_once(mail, first, again):
    """The YES is applied, then its label change fails, so it is still unread: the next run
    (push or the backup run) reads it again."""
    ask, _ = world(mail)
    preview = answer(mail, write(mail, P, ask, "70%"))
    mail.later(1)
    yes = mail.reply(P, preview, "YES")
    mail.api.fail_modify.add(yes.id)
    mail.run(first)
    assert {"INBOX", "UNREAD"} <= mail.labels(yes)  # left for the next run
    mail.run(again)
    assert state(mail)["G-0001"] == ("In Progress", "0.7")
    assert len(progress_rows(mail)) == 1
    assert [r for r in mail.audit("G-0001") if r[1] == "Progress"] == [
        ("Progress", "Progress", "", "0.7")
    ]
    assert len(mail.replies_to(yes)) == 1  # one "saved" answer, not two


@pytest.mark.parametrize(("first", "again"), ENTRIES)
def test_a_review_yes_read_twice_sends_the_reviewer_one_email(mail, first, again):
    ask, _ = world(mail)
    preview = answer(mail, write(mail, P, ask, "review G-0001", files=[xlsx("Data.xlsx")]))
    mail.later(1)
    yes = mail.reply(P, preview, "YES")
    mail.api.fail_modify.add(yes.id)
    mail.run(first)
    mail.run(again)
    assert mail.task("G-0001").status == "In Review"
    assert len([m for m in mail.inbox(J) if "review requested" in m.subject]) == 1
    assert [r[0] for r in mail.audit("G-0001")].count("Sent for review") == 2  # Status, file


@pytest.mark.parametrize(("first", "again"), ENTRIES)
def test_an_update_read_twice_changes_once(mail, first, again):
    ask, _ = world(mail)
    mail.later(1)
    update = mail.reply(P, ask, "70%")
    mail.api.fail_modify.add(update.id)
    mail.run(first)
    mail.run(again)
    write(mail, P, answer(mail, update), "YES")
    assert state(mail)["G-0001"] == ("In Progress", "0.7") and len(progress_rows(mail)) == 1


@xfail(C19)
def test_an_update_read_twice_gets_one_preview(mail):
    ask, _ = world(mail)
    mail.later(1)
    update = mail.reply(P, ask, "70%")
    mail.api.fail_modify.add(update.id)
    mail.run("push")
    mail.run("backup")
    assert len(mail.replies_to(update)) == 1
