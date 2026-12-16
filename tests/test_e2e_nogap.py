"""No-gap design (owner, 16 Dec 2026): a reply in a task's thread that Gemini reads with a
confidence of 0.70 or more is applied at once and answered in one line; 0.50 to under 0.70 keeps
the preview and YES; under 0.50 is no reading. Every change can be undone (see test_e2e_undo)."""

from __future__ import annotations

import pytest

from tests.e2e_world import DAY, J, P, accepted, at
from tests.mail_e2e import Mail, xlsx
from tests.test_e2e_stories import team


@pytest.fixture
def mail(monkeypatch):
    world = Mail(monkeypatch, team())
    yield world
    world.close()


def gwen_says(mail, text, confidence, files=(), intent="review", **reading):
    """Gwen (the Doer) replies in the assignment thread; Gemini reads it with `confidence`."""
    ask = accepted(mail)
    at(mail, DAY, 13, 0)
    mail.ai.reads(confidence=confidence, intent=intent, **reading)
    mail.later(1)
    sent = mail.reply(P, ask, text, files=files)
    mail.run("push")
    mail.ai.up()
    return sent


def test_a_confident_reading_sends_the_review_at_once_with_one_line_back(mail):
    sent = gwen_says(mail, "sudah selesai, tolong dicek", 0.9, files=[xlsx("Return Q4.xlsx")])
    [said] = mail.replies_to(sent)
    assert "Reply YES" not in said.text and "sent to Staff J for review" in said.text
    assert "Return Q4.xlsx" in said.text and "UNDO" in said.text
    assert mail.task("G-0001").status == "In Review"
    assert mail.last(J, "review requested").file_names == ["Return Q4.xlsx"]


@pytest.mark.parametrize("confidence, at_once", [(0.70, True), (0.69, False), (0.5, False)])
def test_the_bar_is_070_and_below_it_the_preview_stays(mail, confidence, at_once):
    sent = gwen_says(mail, "sudah selesai, tolong dicek", confidence, files=[xlsx("Return.xlsx")])
    [said] = mail.replies_to(sent)
    assert ("Reply YES" not in said.text) is at_once, said.text
    assert (mail.task("G-0001").status == "In Review") is at_once


def test_under_half_is_no_reading_and_nothing_is_changed(mail):
    sent = gwen_says(mail, "sudah selesai, tolong dicek", 0.4, files=[xlsx("Return.xlsx")])
    assert mail.task("G-0001").status == "In Progress"
    assert not [m for m in mail.inbox(J) if "review requested" in m.subject]
    assert mail.replies_to(sent), "never silence"


def test_a_progress_reading_at_090_is_applied_at_once_and_undone_by_undo(mail):
    sent = gwen_says(mail, "udah 60% nih", 0.9, intent="progress", progress=60)
    [said] = mail.replies_to(sent)
    assert "Reply YES" not in said.text and mail.task("G-0001").progress == "0.6"
    mail.later(1)
    undo = mail.reply(P, said, "UNDO")
    mail.run("push")
    assert mail.task("G-0001").progress in ("", "0", "0.0")
    assert "Undone" in mail.replies_to(undo)[-1].text


# ---- "she sent it for review, then realised it was wrong" --------------------------------------


def sent_for_review(mail, file="v1.xlsx"):
    ask = accepted(mail)
    at(mail, DAY, 14, 0)
    mail.later(1)
    mail.reply(P, ask, "review G-0001", files=[xlsx(file)])
    mail.run("push")
    return ask


def test_a_corrected_file_replaces_the_one_under_review_and_the_reviewer_is_told(mail):
    ask = sent_for_review(mail)
    assert mail.last(J, "review requested").file_names == ["v1.xlsx"]
    mail.later(2)
    fix = mail.reply(P, ask, "review G-0001", files=[xlsx("v2.xlsx")])
    mail.run("push")
    [said] = mail.replies_to(fix)
    assert "the file under review is now v2.xlsx" in said.text and "Reply YES" not in said.text
    assert mail.task("G-0001").status == "In Review"
    corrected = mail.last(J, "review requested")
    assert corrected.file_names == ["v2.xlsx"] and "replaces the one sent before" in corrected.text
    mail.later(2)  # the reviewer answers the corrected email: it works like the first one
    verdict = mail.reply(J, corrected, "approve G-0001")
    mail.run("push")
    assert mail.task("G-0001").status == "Approved", mail.replies_to(verdict)[-1].text


def test_review_again_with_no_file_while_in_review_changes_nothing_and_says_how(mail):
    ask = sent_for_review(mail)
    mail.later(2)
    again = mail.reply(P, ask, "review G-0001")
    mail.run("push")
    text = mail.replies_to(again)[-1].text
    assert "already In Review" in text and "corrected file" in text and "UNDO" in text
    assert [m for m in mail.inbox(J) if "review requested" in m.subject].__len__() == 1


def test_once_the_reviewer_decided_the_file_can_no_longer_be_swapped(mail):
    ask = sent_for_review(mail)
    mail.later(2)
    verdict = mail.reply(J, mail.last(J, "review requested"), "approve G-0001")
    mail.run("push")
    assert mail.task("G-0001").status == "Approved", mail.replies_to(verdict)[-1].text
    mail.later(2)
    late = mail.reply(P, ask, "review G-0001", files=[xlsx("v2.xlsx")])
    mail.run("push")
    assert "can't go to review now" in mail.replies_to(late)[-1].text
    assert mail.task("G-0001").status == "Approved"


def test_plain_words_with_a_new_file_replace_it_at_090_and_preview_at_065(mail):
    ask = sent_for_review(mail)
    mail.ai.reads(confidence=0.65, intent="review")
    mail.later(2)
    soft = mail.reply(P, ask, "ini file yang benar ya", files=[xlsx("v2.xlsx")])
    mail.run("push")
    mail.ai.up()
    text = mail.replies_to(soft)[-1].text
    assert "Reply YES" in text and "Ganti file review G-0001" in text
    assert mail.last(J, "review requested").file_names == ["v1.xlsx"]
    mail.ai.reads(confidence=0.9, intent="review")
    mail.later(2)
    sure = mail.reply(P, ask, "ini file yang benar", files=[xlsx("v3.xlsx")])
    mail.run("push")
    mail.ai.up()
    assert "Reply YES" not in mail.replies_to(sure)[-1].text
    assert mail.last(J, "review requested").file_names == ["v3.xlsx"]


def test_undoing_a_file_swap_puts_the_first_file_back_in_front_of_the_reviewer(mail):
    ask = sent_for_review(mail)
    mail.later(2)
    mail.reply(P, ask, "review G-0001", files=[xlsx("v2.xlsx")])
    mail.run("push")
    mail.later(2)
    undo = mail.reply(P, ask, "UNDO")
    mail.run("push")
    assert "Undone" in mail.replies_to(undo)[-1].text
    assert mail.task("G-0001").status == "In Review"
    assert mail.last(J, "review requested").file_names == ["v1.xlsx"]
