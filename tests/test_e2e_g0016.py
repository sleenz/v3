"""The G-0016 live issues (16 Dec 2026), replayed end to end through the production routes.

Gwen is the Doer (Staff P here), Pak Dicki the Manager and Reviewer (Staff K / J). Each test
names the live symptom it replays; the fake mailbox keeps real MIME, threads and labels.
"""

from __future__ import annotations

import re

import pytest

from tests.e2e_world import DAY, D, J, K, P, accepted, at, in_review
from tests.mail_e2e import Mail, Received, _received, xlsx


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
    review = mail.reply(
        P, ask, "review", files=[xlsx("Likuiditas Nov.xlsx")]
    )  # leans on the thread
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


# --- Item 3: a command typed with its task ID is applied at once ----------------------------------

UNDO = "Reply UNDO within 24 hours to reverse it."


def test_progress_typed_with_its_id_is_applied_at_once_and_undone_by_undo(mail):
    ask = world(mail)
    mail.later(1)
    sent = mail.reply(P, ask, "G-0001 70")
    mail.run("push")
    [said] = answers(mail, sent)
    assert said.text.startswith("G-0001 progress 70%.") and UNDO in said.text
    assert "Reply YES" not in said.text and mail.task("G-0001").progress == "0.7"
    mail.later(1)
    undo = mail.reply(P, said, "UNDO")  # UNDO is itself the answer: no YES either
    mail.run("push")
    assert "Undone on G-0001" in answers(mail, undo)[-1].text
    assert mail.task("G-0001").progress in ("", "0", "0.0")


def test_review_typed_with_its_id_is_sent_at_once_with_its_file(mail):
    ask = world(mail)
    mail.later(1)
    sent = mail.reply(P, ask, "review G-0001", files=[xlsx("Likuiditas Nov.xlsx")])
    mail.run("push")
    [said] = answers(mail, sent)
    assert "(file: Likuiditas Nov.xlsx)" in said.text and UNDO in said.text
    assert mail.task("G-0001").status == "In Review"
    assert mail.last(J, "review requested").file_names == ["Likuiditas Nov.xlsx"]


def test_review_with_no_file_anywhere_is_refused_and_changes_nothing(mail):
    ask = world(mail)
    mail.later(1)
    sent = mail.reply(P, ask, "review G-0001")  # nothing to review
    mail.run("push")
    assert "Attach the file" in answers(mail, sent)[-1].text
    assert mail.task("G-0001").status == "In Progress"
    assert not [m for m in mail.inbox(J) if "review requested" in m.subject]


def test_approve_and_return_apply_at_once_and_say_they_cannot_be_undone(mail):
    ask = world(mail)
    mail.later(1)
    review = mail.reply(P, ask, "review G-0001", files=[xlsx("Likuiditas Nov.xlsx")])
    mail.run("push")
    request = mail.last(J, "review requested")
    mail.later(1)
    verdict = mail.reply(J, request, "return G-0001 fix the totals on page 3")
    mail.run("push")
    [said] = answers(mail, verdict)
    assert "Reply YES" not in said.text and "can't be undone" in said.text
    assert mail.task("G-0001").status == "Returned"
    assert answers(mail, review)  # the Doer's own answer was the "sent for review" one


def test_the_refusal_comes_before_anything_is_applied(mail):
    """C13 / C14: nothing to confirm, nothing changed, the reason at once."""
    ask = world(mail)
    mail.store.update_task("G-0001", {"Support": "Staff D", "Due date": "2026-12-04"})
    mail.later(1)
    support = mail.reply(D, ask, "review G-0001", files=[xlsx("Likuiditas Nov.xlsx")])
    mail.run("push")
    assert "only Staff P can do that" in answers(mail, support)[-1].text
    mail.later(1)
    same_day = mail.reply(P, ask, "extension G-0001 4 Dec 2026")  # the due date itself
    mail.run("push")
    assert "is not later than the due date" in answers(mail, same_day)[-1].text
    assert mail.task("G-0001").status == "In Progress"


def test_plain_words_read_by_the_ai_still_get_a_preview_and_wait_for_yes(mail):
    ask = world(mail)
    mail.ai.reads(intent="progress", progress=60, confidence=0.65)
    mail.later(1)
    sent = mail.reply(P, ask, "udah 60% tinggal formatting")
    mail.run("push")
    assert "Reply YES to confirm" in answers(mail, sent)[-1].text
    assert mail.task("G-0001").progress in ("", "0", "0.0")


def test_a_new_email_that_starts_with_a_command_word_but_says_more_is_not_applied(mail):
    world(mail)
    mail.later(1)
    body = "G-0001 70\n\nAlso please log the new circular from the regulator as a request."
    sent = mail.send(P, "Weekly note", body)
    mail.run("push")
    assert "Reply YES to confirm" in answers(mail, sent)[-1].text  # NO would log it (D15)
    assert mail.task("G-0001").progress in ("", "0", "0.0")


# ---- item 4: no bot email shows a template placeholder -----------------------------------------

TEMPLATE_BRACKETS = re.compile(
    r"<(?:reason|how and when|what to change|what to fix|notes?|name|alasan|cara dan waktu|nama)>"
)


def test_a_command_typed_with_its_template_brackets_is_read_without_them():
    from app.commands import parse_command

    typed = parse_command("return G-0016 <tolong update tanggalnya ke 2027>")
    assert typed is not None and typed.value == "tolong update tanggalnya ke 2027"
    for text in ("return G-0016 <what to change>", "blocked G-0016 <reason>"):
        blank = parse_command(text)
        assert blank is not None and blank.value == ""
    assigned = parse_command("assign G-0016 to <Budi>")
    assert assigned is not None and assigned.value == "Budi"


def test_no_email_the_bot_sends_shows_a_template_placeholder(mail):
    in_review(mail)  # acceptance, assignment and the review request are all sent by now
    sent = [_received(m) for m in mail.api.sent()]
    assert any("return G-0001 fix the totals on page 3" in m.text for m in sent)
    assert not [m.subject for m in sent if TEMPLATE_BRACKETS.search(m.text)]


# ---- the G-0016 thread, replayed end to end (fake names, same shape as 16 Dec) ----------------


def test_the_g0016_thread_review_return_review_approve_and_submit_by_whatsapp(mail):
    """Gwen (P) sends G-0001 for review with "Yes!", the reviewer returns it with the template's
    brackets still around the notes, she sends it again, it is approved, and she says in plain
    words that she already submitted it by WhatsApp."""
    ask = world(mail)
    mail.later(1)
    first = mail.reply(P, ask, "review", files=[xlsx("Likuiditas Nov.xlsx")])
    mail.run("push")
    preview = answers(mail, first)[-1]
    assert "Reply YES" in preview.text
    mail.later(1)
    yes = mail.reply(P, preview, "Yes!")
    mail.run("push")
    assert "sent to" in answers(mail, yes)[-1].text and mail.task("G-0001").status == "In Review"
    assert (
        len(mail.inbox(J))
        and len([m for m in mail.inbox(J) if "review requested" in m.subject]) == 1
    )

    mail.later(3)
    request = mail.last(J, "review requested")
    returned = mail.reply(J, request, "return G-0001 <tolong update tanggalnya ke 2027>")
    mail.run("push")
    assert "Reply YES" not in answers(mail, returned)[-1].text
    task = mail.task("G-0001")
    assert task.status == "Returned"
    assert task.review_notes == "tolong update tanggalnya ke 2027"

    mail.later(10)
    again = mail.reply(
        P, mail.last(P, "returned"), "review G-0001", files=[xlsx("Likuiditas Nov v2.xlsx")]
    )
    mail.run("push")
    assert mail.task("G-0001").status == "In Review", answers(mail, again)[-1].text
    mail.later(3)
    ok = mail.reply(J, mail.last(J, "review requested"), "approve G-0001")
    mail.run("push")
    assert mail.task("G-0001").status == "Approved"

    mail.later(5)
    said = mail.reply(P, mail.last(P, "approved"), "Already submitted via whatsapp")
    mail.run("push")
    shown = answers(mail, said)[-1].text
    assert "WhatsApp" in shown and "Reply YES" in shown
    mail.later(1)
    mail.reply(P, answers(mail, said)[-1], "yes pls")
    mail.run("push")
    task = mail.task("G-0001")
    assert task.status == "Done"
    assert "How: WhatsApp" in mail.last(K, "submitted").text, ok
