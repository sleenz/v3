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
