"""End to end: real MIME through the production entry points (Phase 2 harness).

Every test writes mail the way Gmail does (Re: subjects, In-Reply-To/References, quoted
history, a signature with an inline logo, attachments), feeds it to `/jobs/gmail-push` or the
backup run `/jobs/gmail`, and checks the Sheet change, the exact reply and the AuditLog /
ProgressLog rows. The replay of 1 Dec 2026 (task G-0008 in production) uses the same headers
and structure with fake people: Staff K is the Manager (Pak Dicki's role), Staff P the Doer.

Tests marked `xfail(strict=True)` describe the behaviour we want and fail on the code that is
live today; each names its bug. When the fix lands the test passes and the marker must go.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from tests.mail_e2e import BOT, Mail, Person, Received, staff, xlsx

K = staff("K", "Group Head, Governance Risk and Compliance")  # the Manager
P = staff("P")  # the Doer
REQUESTER = Person("Data Team", "data.team@bank.example", "Data Management")
ENTRIES = ["push", "backup"]
DONE_1 = "I'm done, here's the file and please ask Staff K for review."
DONE_2 = "I'm done, here's the file, and please ask Staff K for review."
POSITION = "Data Posisi November.xlsx"


def _text(stored) -> str:
    from tests.mail_e2e import _received

    return _received(stored).text


def assigned(mail: Mail, entry: str = "backup") -> Received:
    """1 Dec 2026, as in production: the Manager forwards a request with a PROMPT line at 12:48,
    the YES / NO assignment email goes out at 12:50, the Doer answers YES at 12:56.
    Returns the assignment email as the Doer has it; `mail.accepted` is the Doer's YES."""
    mail.at(datetime(2026, 12, 1, 12, 48))
    original = mail.external(REQUESTER, K, "Permintaan Data Danantara",
                             "Mohon melengkapi template data terlampir.",
                             files=[xlsx("Template Data.xlsx")])  # fmt: skip
    mail.ai.prompt_owner("Staff P")
    mail.forward(K, original, "Prompt: assign to Staff P")
    mail.run(entry)
    mail.at(datetime(2026, 12, 1, 12, 50))
    mail.changes()
    ask = mail.last(P, "reply YES or NO")
    mail.at(datetime(2026, 12, 1, 12, 56))
    mail.accepted = mail.reply(P, ask, "Yes, noted. I'll work on it.")
    mail.run(entry)
    assert mail.task("G-0001").status == "In Progress"
    return ask


# --- the harness behaves like Gmail -------------------------------------------------------------


def test_a_reply_joins_the_thread_a_new_email_with_the_same_subject_does_not(mail):
    ask = assigned(mail)
    sent = next(m for m in mail.api.sent() if "reply YES or NO" in m.subject)
    reply = mail.reply(P, ask, "ok")
    copied = mail.send(P, ask.subject, "ok")  # typed as a new email, subject pasted
    edited = mail.reply(P, ask, "ok", subject="Re: G-0001 data")  # Reply, subject changed
    assert reply.thread_id == sent.thread_id
    assert copied.thread_id != sent.thread_id and edited.thread_id != sent.thread_id


def test_the_production_parser_reads_headers_body_and_files(mail):
    ask = assigned(mail)
    stored = mail.reply(P, ask, DONE_1, files=[xlsx(POSITION)])
    message = mail.gmail.get_message(stored.id)
    assert message.subject == "Re: [GRC] G-0001 – Data request (due 08 Dec 2026) – reply YES or NO"
    assert (message.sender_name, message.sender_email) == ("Staff P", "staff.p@example.com")
    assert message.rfc_message_id == stored.message_id and ask.message_id in message.references
    assert message.body_text.startswith(DONE_1) and "> Please answer this assignment:" in (
        message.body_text
    )  # the quoted history is there, below the reply
    assert [a.filename for a in message.attachments] == ["image001.png", POSITION]


# --- what works on the live code ------------------------------------------------------------------


@pytest.mark.parametrize("entry", ENTRIES)
def test_manager_prompt_forward_then_the_doers_yes(mail, entry):
    ask = assigned(mail, entry)
    ack = mail.last(K, "Logged as G-0001")
    assert ack.subject == "Re: Fwd: Permintaan Data Danantara"
    assert ack.text.splitlines()[:3] == ["Logged as G-0001: Data request",
                                         "Proposed owner: Staff P", "Due: 08 Dec 2026"]  # fmt: skip
    assert ask.subject == "[GRC] G-0001 – Data request (due 08 Dec 2026) – reply YES or NO"
    assert ask.text.startswith("Please answer this assignment:\nReply YES to start this task")
    assert "Template Data.xlsx" in ask.file_names
    [answer] = mail.answers(mail.accepted)
    assert _text(answer) == (
        "Thanks, G-0001 is yours and In Progress. The files are in the assignment email.\n"
    )
    assert answer.thread_id == mail.accepted.thread_id  # answered in the assignment thread
    assert mail.labels(mail.accepted) == {"GRC/Command"}
    task = mail.task("G-0001")
    assert (task.status, task.acceptance, task.doer) == ("In Progress", "Accepted", "Staff P")
    assert mail.audit("G-0001") == [
        ("Created", "", "", ""),
        ("Assignment emailed", "Doer", "", "Staff P"),
        ("Accepted", "Acceptance", "Asked", "Accepted"),
        ("Accepted", "Status", "Proposed", "In Progress"),
    ]  # the same rows production wrote for G-0008 at 12:48-12:56
    assert mail.progress("G-0001") == [("Acceptance", "Asked", "Accepted", "Email"),
                                       ("Status", "Proposed", "In Progress", "Email")]  # fmt: skip


@pytest.mark.parametrize("entry", ENTRIES)
def test_review_as_the_first_line_works_even_with_gemini_down(mail, entry):
    """The fixed command still works on the live code: the workaround until the fix."""
    ask = assigned(mail, entry)
    mail.at(datetime(2026, 12, 1, 16, 0))
    mail.ai.down()
    command = mail.reply(P, ask, "review G-0001\nHere is the file.", files=[xlsx(POSITION)])
    mail.run(entry)
    [preview] = mail.replies_to(command)
    assert preview.text == (
        "Reply YES to confirm (nothing has changed yet):\n"
        f"  Kirim G-0001 untuk review ke Staff K – Status G-0001: In Progress → In Review "
        f"(file: {POSITION})\n"
        "\nReply NO to cancel. This waits until Wed 02 Dec 19:00.\n"
    )
    assert mail.labels(command) == {"GRC/Command"} and mail.task("G-0001").status == "In Progress"
    mail.later(3)
    yes = mail.reply(P, preview, "YES")
    mail.run(entry)
    [done] = mail.replies_to(yes)
    assert done.text == "G-0001 sent to Staff K for review.\n"
    assert mail.task("G-0001").status == "In Review"
    to_reviewer = mail.last(K, "review requested")
    assert to_reviewer.subject == "[GRC] G-0001 – review requested: Data request"
    assert to_reviewer.file_names == [POSITION]
    assert mail.audit("G-0001")[-2:] == [
        ("Sent for review", "Status", "In Progress", "In Review"),
        ("Sent for review", "Review file", "", f"In the GRC bot mailbox: {POSITION}"),
    ]
    assert mail.progress("G-0001")[-2:] == [
        ("Status", "In Progress", "In Review", "Email"),
        ("Review file", "", f"In the GRC bot mailbox: {POSITION}", "Email"),
    ]


# --- the replay of 1 Dec 2026 ---------------------------------------------------------------


@pytest.mark.parametrize("entry", ENTRIES)
def test_replay_first_reply_in_the_assignment_thread_goes_to_review(mail, entry):
    ask = assigned(mail, entry)
    mail.ai.down()  # as on 1 Dec
    mail.at(datetime(2026, 12, 1, 15, 9))
    first = mail.reply(P, ask, DONE_1, files=[xlsx(POSITION)])
    mail.run(entry)
    previews = mail.replies_to(first)
    assert len(previews) == 1, "the Doer got no answer"
    preview = previews[0].text
    assert "Kirim G-0001 untuk review ke Staff K" in preview
    assert f"In Progress → In Review (file: {POSITION})" in preview and "Reply YES" in preview
    mail.later(2)
    yes = mail.reply(P, previews[0], "YES")
    mail.run(entry)
    assert mail.task("G-0001").status == "In Review"
    assert mail.last(K, "review requested").file_names == [POSITION]  # THAT file, nothing else
    assert [t.id for t in mail.tasks() if t.id.startswith("G-")] == ["G-0001"]
    assert mail.replies_to(yes)[0].text == "G-0001 sent to Staff K for review.\n"


@pytest.mark.parametrize("entry", ENTRIES)
def test_replay_second_message_a_new_email_with_the_task_subject_is_no_new_task(mail, entry):
    assigned(mail, entry)
    mail.ai.down()
    mail.at(datetime(2026, 12, 1, 15, 51))
    second = mail.send(P, "[GRC] G-0001 – Data request (due 08 Dec 2026)", DONE_2,
                       files=[xlsx(POSITION)])  # fmt: skip
    mail.run(entry)
    assert [t.id for t in mail.tasks() if t.id.startswith("G-")] == ["G-0001"], "a new task"
    [preview] = mail.replies_to(second)
    assert "Kirim G-0001 untuk review ke Staff K" in preview.text
    assert f"(file: {POSITION})" in preview.text


def test_a_signature_logo_is_not_a_task_file(mail):
    ask = assigned(mail)
    ack = mail.last(K, "Logged as G-0001")
    files_line = next(line for line in ack.text.splitlines() if line.startswith("Files:"))
    assert "image001.png" not in files_line
    assert ask.file_names == ["Template Data.xlsx"]


def test_nothing_is_sent_to_the_bot_mailbox_itself(mail):
    assigned(mail)
    assert all(BOT not in m.header("To") for m in mail.api.sent())


@pytest.mark.parametrize("entry", ENTRIES)
def test_a_prompt_line_in_a_reply_to_the_task_email_is_no_new_task(mail, entry):
    """The Doer writes PROMPT: out of habit and Gmail split the thread (C3)."""
    ask = assigned(mail, entry)
    mail.ai.down()
    mail.at(datetime(2026, 12, 1, 15, 9))
    sent = mail.reply(P, ask, "PROMPT: I'm finished, please send this to Staff K for review",
                      subject=ask.subject.replace(" – reply YES or NO", ""))  # fmt: skip
    assert sent.thread_id != mail.accepted.thread_id  # Gmail started a new thread
    mail.run(entry)
    assert [t.id for t in mail.tasks() if t.id.startswith("G-")] == ["G-0001"]
    assert "G-0001" in mail.replies_to(sent)[-1].text


def test_a_noted_reply_keeps_the_words_not_the_signature(mail):
    """M2: the Notes line has what the person wrote, not their signature's phone number."""
    ask = assigned(mail)
    mail.at(datetime(2026, 12, 1, 15, 0))
    sent = mail.reply(P, ask, "Hmm, the figures on page 3 look different from last month.")
    mail.run("backup")
    assert mail.replies_to(sent)  # the hint (C1)
    line = mail.task("G-0001").notes.splitlines()[-1]
    assert line.endswith("Hmm, the figures on page 3 look different from last month.")
    assert "5550" not in line and P.title not in line


def _morning_summary(mail: Mail) -> Received:
    mail.at(datetime(2026, 12, 2, 10, 15))  # Wednesday, the Manager's summary slot
    assert mail.http.post("/jobs/reminders").status_code == 200
    mail._deliver_outgoing()
    return mail.last(K, "summary")


@pytest.mark.parametrize(
    ("failure", "shown"),
    [(TimeoutError(), "Timeout"), (None, "EmptyAnswer")],
    ids=["timeout", "empty"],
)
def test_gemini_failures_head_the_managers_summary(mail, failure, shown):
    """C5: on 1 Dec nobody was told that Gemini was failing."""
    ask = assigned(mail)
    if failure is not None:
        mail.ai.down(failure)
    else:  # Gemini answers, but with nothing
        mail.ai.result, mail.ai.reply = None, None
    mail.at(datetime(2026, 12, 1, 15, 9))
    mail.reply(P, ask, "Hmm, the figures on page 3 look different from last month.")
    mail.send(K, "Permintaan data baru", "Mohon kirim data posisi Desember.")
    mail.run("backup")
    summary = _morning_summary(mail)
    first = summary.text.split("\n\n")[1]
    assert first.startswith("ALERT: Gemini (AI) is failing")
    assert "failed since yesterday; last error: " in summary.text and shown in summary.text


def test_no_gemini_alert_when_it_works(mail):
    ask = assigned(mail)
    mail.at(datetime(2026, 12, 1, 15, 9))
    mail.reply(P, ask, "Hmm, the figures on page 3 look different from last month.")
    mail.run("backup")
    assert "ALERT: Gemini" not in _morning_summary(mail).text
    assert not [r for r in mail.failures() if r["Key"].startswith("ai:")]


def test_an_answer_that_cannot_be_sent_leaves_a_failures_row(mail):
    """C20: never a silent drop. The hint could not go, so `_failures` holds it."""
    ask = assigned(mail)
    mail.at(datetime(2026, 12, 1, 15, 0))
    sent = mail.reply(P, ask, "Hmm, the figures on page 3 look different from last month.")
    mail.api.fail_send = 1
    mail.run("backup")
    assert mail.replies_to(sent) == []
    [row] = [r for r in mail.failures() if r["Key"] == f"reply:{sent.id}"]
    assert row["Last error"] == "ConnectionError"
