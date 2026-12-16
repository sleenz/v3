"""Everything can be undone within 24 hours (owner, 16 Dec 2026), and the people the first notice
went to are told. Fake people: P = Doer ("Gwen"), J = Reviewer ("Dicki"), K = Manager, A = Owner."""

from __future__ import annotations

import pytest

from tests.e2e_world import DAY, A, J, K, P, accepted, at
from tests.mail_e2e import Mail, xlsx
from tests.test_e2e_stories import team


@pytest.fixture
def mail(monkeypatch):
    world = Mail(monkeypatch, team())
    yield world
    world.close()


def sends(mail, who, original, text, files=(), wait=1):
    mail.later(wait)
    sent = mail.reply(who, original, text, files=files)
    mail.run("push")
    return sent


def in_review(mail):
    ask = accepted(mail)
    at(mail, DAY, 14, 0)
    sends(mail, P, ask, "review G-0001", files=[xlsx("v1.xlsx")])
    return ask


def subjects(mail, person):
    return [m.subject for m in mail.inbox(person)]


def test_undoing_a_review_withdraws_it_and_tells_the_reviewer(mail):
    ask = in_review(mail)
    undo = sends(mail, P, ask, "UNDO")
    assert mail.task("G-0001").status == "In Progress"
    assert "Undone" in mail.replies_to(undo)[-1].text
    withdrawn = mail.last(J, "review withdrawn")
    assert (
        "withdrew G-0001 from review" in withdrawn.text and "nothing to approve" in withdrawn.text
    )


def test_a_reviewer_who_answers_the_withdrawn_review_is_told_it_is_not_in_review(mail):
    ask = in_review(mail)
    request = mail.last(J, "review requested")
    sends(mail, P, ask, "UNDO")
    approve = sends(mail, J, request, "approve G-0001")
    assert "not In Review" in mail.replies_to(approve)[-1].text
    assert mail.task("G-0001").status == "In Progress"


def test_undoing_an_approval_puts_it_back_in_review_and_tells_the_doer(mail):
    in_review(mail)
    request = mail.last(J, "review requested")
    sends(mail, J, request, "approve G-0001", wait=3)
    assert mail.task("G-0001").status == "Approved"
    undo = sends(mail, J, request, "UNDO")
    assert "Undone" in mail.replies_to(undo)[-1].text
    assert mail.task("G-0001").status == "In Review"
    assert "approval withdrawn" in " ".join(subjects(mail, P))


def test_undoing_a_return_restores_review_and_clears_the_notes(mail):
    in_review(mail)
    request = mail.last(J, "review requested")
    sends(mail, J, request, "return G-0001 fix the totals on page 3", wait=3)
    assert mail.task("G-0001").review_notes == "fix the totals on page 3"
    sends(mail, J, request, "UNDO")
    task = mail.task("G-0001")
    assert task.status == "In Review" and task.review_notes == ""
    assert "return withdrawn" in " ".join(subjects(mail, P))


def test_undoing_a_submission_reopens_it_and_tells_the_manager_and_owner(mail):
    in_review(mail)
    request = mail.last(J, "review requested")
    sends(mail, J, request, "approve G-0001", wait=3)
    approved = mail.last(P, "approved")
    sends(mail, P, approved, "submitted G-0001 via email today 13:30", wait=5)
    assert mail.task("G-0001").status == "Done"
    sends(mail, P, approved, "UNDO")
    assert mail.task("G-0001").status == "Approved"
    for person in (K, A):
        assert "submission withdrawn" in " ".join(subjects(mail, person))


def test_undoing_an_extension_approval_restores_the_due_date_and_tells_the_doer(mail):
    ask = accepted(mail)
    at(mail, DAY, 15, 0)
    due = mail.task("G-0001").due_date
    sends(mail, P, ask, "extension G-0001 11 Dec 2026")
    ask_mail = mail.last(K, "extension asked")
    sends(mail, K, ask_mail, "approve extension G-0001", wait=3)
    assert mail.task("G-0001").due_date != due
    sends(mail, K, ask_mail, "UNDO")
    assert mail.task("G-0001").due_date == due
    assert "extension reopened" in " ".join(subjects(mail, P))


def test_an_undo_is_refused_once_the_task_has_moved_on(mail):
    """Dicki approved, Gwen then submitted: his UNDO would put a Done task back in review."""
    in_review(mail)
    request = mail.last(J, "review requested")
    sends(mail, J, request, "approve G-0001", wait=3)
    sends(mail, P, mail.last(P, "approved"), "submitted G-0001 via email today 13:30", wait=5)
    undo = sends(mail, J, request, "UNDO")
    assert "changed after your change" in mail.replies_to(undo)[-1].text
    assert mail.task("G-0001").status == "Done"


def test_an_undo_after_24_hours_has_nothing_to_undo(mail):
    ask = in_review(mail)
    undo = sends(mail, P, ask, "UNDO", wait=25 * 60)
    assert "Nothing of yours to undo" in mail.replies_to(undo)[-1].text
    assert mail.task("G-0001").status == "In Review"
