"""The G-0016 live issues (16 Dec 2026), replayed end to end through the production routes.

Gwen is the Doer (Staff P here), Pak Dicki the Manager and Reviewer (Staff K / J). Each test
names the live symptom it replays; the fake mailbox keeps real MIME, threads and labels.
"""

from __future__ import annotations

import pytest

from tests.e2e_world import DAY, J, P, accepted, at
from tests.mail_e2e import Mail, Received, xlsx


def world(mail: Mail) -> Received:
    ask = accepted(mail)  # G-0001 In Progress, P is the Doer
    at(mail, DAY, 13, 0)
    return ask


def answers(mail: Mail, stored) -> list[Received]:
    return mail.replies_to(stored)


# --- Item 2: one YES = one result ---------------------------------------------------------------


def test_a_yes_does_not_bring_a_second_preview_when_the_label_change_failed(mail):
    """Live: "Yes!" at 17:12, the same preview again at 17:14, "sent for review" at 17:15."""
    ask = world(mail)
    mail.later(1)
    review = mail.reply(P, ask, "review G-0001", files=[xlsx("Likuiditas Nov.xlsx")])
    mail.api.fail_modify.add(review.id)  # the label change after the preview fails
    mail.run("push")
    preview = answers(mail, review)[-1]
    assert "Reply YES" in preview.text
    mail.later(1)
    mail.reply(P, preview, "Yes!")
    mail.run("backup")
    assert len([a for a in answers(mail, review) if "Reply YES" in a.text]) == 1  # one preview
    assert mail.task("G-0001").status == "In Review"
    assert len([m for m in mail.inbox(J) if "review requested" in m.subject]) == 1


@pytest.mark.parametrize("text", ["Yes!", "yes pls", "ok yes", "ya sudah", "iya", "Okay", "YES."])
def test_these_words_confirm(mail, text):
    ask = world(mail)
    mail.later(1)
    update = mail.reply(P, ask, "70%")
    mail.run("push")
    preview = answers(mail, update)[-1]
    mail.later(1)
    confirmed = mail.reply(P, preview, text)
    mail.run("push")
    assert mail.task("G-0001").progress == "0.7"
    assert len(answers(mail, confirmed)) == 1
