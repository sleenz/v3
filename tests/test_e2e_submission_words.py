"""G-0016 item 5: "Submitted g-0016 via whatsapps" and "Already submitted via whatsapp" in the
task's thread (task Approved) are read as submitted, WhatsApp, now, in any case and with the
loose spellings people type. Through the production routes, Gemini working and failing."""

from __future__ import annotations

import pytest

from app import submission
from tests.mail_e2e import Mail
from tests.test_e2e_stories import A, C, K, answer, approved, at, says, team, yes

WHEN = "Tue 01 Dec 2026 16:0"  # the bot's clock: 16:00 plus the few minutes `says` lets pass


@pytest.fixture
def mail(monkeypatch):
    world = Mail(monkeypatch, team())
    yield world
    world.close()


def _done_by_whatsapp(mail) -> None:
    task = mail.task("G-0001")
    assert task.status == "Done"
    for person in (K, A):
        notice = mail.last(person, "submitted")
        assert "How: WhatsApp" in notice.text and f"When: {WHEN}" in notice.text


@pytest.mark.parametrize("ai", ["up", "down"])
@pytest.mark.parametrize(
    "text",
    [
        "Already submitted via whatsapp",
        "udah submit via watsap",
        "I've submitted it via WhatsApps",
        "sudah dikirim via wa",
    ],
)
def test_a_plain_phrase_in_the_thread_is_a_whatsapp_submission_now(mail, ai, text):
    email = approved(mail, ai)
    at(mail, 16, 0)
    sent = says(mail, C, email, text, ai, intent="submitted", note=text)
    shown = answer(mail, sent).text
    assert "Approved → Done" in shown or "Reply YES" in shown, shown
    yes(mail, C, sent)
    _done_by_whatsapp(mail)


@pytest.mark.parametrize("text", ["Submitted g-0001 via whatsapps", "SUBMITTED G-0001 WA",
                                  "submitted g-0001 watsap"])  # fmt: skip
def test_the_task_id_may_be_in_any_case_and_the_method_loosely_spelled(mail, text):
    email = approved(mail, "down")
    at(mail, 16, 0)
    sent = says(mail, C, email, text, "down")
    assert (
        "submitted by WhatsApp" in answer(mail, sent).text or mail.task("G-0001").status == "Done"
    )
    _done_by_whatsapp(mail)


@pytest.mark.parametrize("ai", ["up", "down"])
def test_no_method_at_all_asks_how_and_when_and_changes_nothing(mail, ai):
    email = approved(mail, ai)
    at(mail, 16, 0)
    sent = says(mail, C, email, "sudah submitted", ai, intent="submitted", note="")
    assert "how" in answer(mail, sent).text.lower()
    assert mail.task("G-0001").status == "Approved"


@pytest.mark.parametrize("word", ["wa", "whatsapp", "whatsapps", "watsap", "email", "e-mail",
                                  "hardcopy", "hard copy", "portal", "fax"])  # fmt: skip
def test_every_method_word_is_read(word):
    from app import clock

    assert submission.read(f"via {word}", clock.now()) is not None
