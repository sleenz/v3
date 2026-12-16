"""Phase 4: the day-to-day stories, end to end, with Gemini working and failing.

Each story is the mail people really write (English, Indonesian, mixed, short), through the
production routes (tests/mail_e2e.py). With Gemini working, the scripted AI reads each free-text
message the way a working Gemini would (ScriptedAI.reads). With Gemini failing, two things must
hold and are tested separately, so one cannot hide the other:
- the fixed commands still work (review G-0001, G-0001 50, submitted G-0001 ...);
- free text gets an answer naming the task, changes nothing, and is never a new task.

Fake people (tests/fixtures/staff.json; "Reports to" added here):
    Staff K  Manager                  Staff C  Intern, Doer of G-0001 (reports to Staff A)
    Staff A  Owner (C's supervisor)   Staff J  Reviewer of G-0001
    Staff Q  declines G-0002          Staff D  takes G-0002 over
    Staff M  Support on G-0001        Staff P  Doer in the 1 Dec story (no Reviewer: Staff K)

Expected-to-fail tests name their bug (see tests/test_e2e_reply_matrix.py for C1, C3, C9-C11):
    C1  a reply the bot cannot read, in its task's thread, gets no answer
    C4  no rule reads "I'm done ... review" with a file when Gemini is down
    C7  the Manager's own note above a forward ("Please assign this to ...") is ignored
    C9  with Gemini working, a Reviewer's or Manager's reply in a bot thread gets no answer
    C12 "done, please check" without a file is sent for review empty; the bot should ask for it
    C13 a change the sender may not make (Support's review) is previewed, refused only at YES
    C14 an extension to a date that is not later than the due date is previewed, refused at YES
"""

from __future__ import annotations

from datetime import date, datetime

import pytest

from tests.e2e_world import UNDO_NOTE
from tests.gmail_api_fake import Stored
from tests.mail_e2e import Mail, Person, Received, backend, staff, xlsx

K = staff("K", "Group Head, Governance Risk and Compliance")
C = staff("C", "Intern, Governance Risk and Compliance")
A = staff("A", "Senior Analyst")
J = staff("J", "Head of Compliance")
Q = staff("Q")
D = staff("D")
M = staff("M")
P = staff("P")
REGULATOR = Person("OJK Liaison", "liaison@regulator.example", "Supervision")
DAY = date(2026, 12, 1)  # a Tuesday
AIS = ["up", "down"]


def xfail(bug: str) -> pytest.MarkDecorator:
    return pytest.mark.xfail(strict=True, raises=AssertionError, reason=bug)


C1 = "C1 free text the bot cannot read gets no answer"
C4 = "C4 no rule reads 'I'm done ... review' with a file"
C7 = "C7 the Manager's own note above a forward is not read as an assignment"
C9 = "C9 with Gemini working, a Reviewer's or Manager's reply in a bot thread gets no answer"
C12 = "C12 'done, please check' without a file is sent for review empty"
C13 = "C13 Support's review request is previewed, refused only at YES"
C14 = "C14 an extension to a date not after the due date is previewed, refused only at YES"


def team() -> object:
    """The fixture Sheet as production (tests/mail_e2e.backend) with Staff C reporting to A."""
    data = backend()
    head = data.tabs["Staff"][0]
    head.append("Reports to")
    name = head.index("Name")
    for row in data.tabs["Staff"][1:]:
        row += [""] * (len(head) - 1 - len(row))
        row.append("Staff A" if row[name] == "Staff C" else "")
    return data


@pytest.fixture
def mail(monkeypatch):
    world = Mail(monkeypatch, team())
    yield world
    world.close()


# --- steps ---------------------------------------------------------------------------------------


def at(mail: Mail, hour: int, minute: int = 0, day: date = DAY) -> None:
    mail.at(datetime(day.year, day.month, day.day, hour, minute))


def answer(mail: Mail, stored: Stored) -> Received:
    answers = mail.replies_to(stored)
    assert answers, "no answer"
    return answers[-1]


def yes(mail: Mail, person: Person, stored: Stored) -> Received:
    """Reply YES to the bot's answer to `stored`; returns the bot's answer to that YES."""
    mail.later(2)
    confirmed = mail.reply(person, answer(mail, stored), "YES")
    mail.run("push")
    return answer(mail, confirmed)


def says(mail: Mail, person: Person, original: Received, text: str, ai: str, files=(),
         **reading) -> Stored:  # fmt: skip
    """`person` replies `text` to `original`. With Gemini up it reads `reading`."""
    if ai == "up":
        mail.ai.reads(confidence=0.65, **reading)
    mail.later(5)
    sent = mail.reply(person, original, text, files=files)
    mail.run("push")
    if ai == "up":
        mail.ai.up()
    return sent


def snapshot(mail: Mail) -> dict[str, tuple]:
    return {
        t.id: (t.status, t.progress, t.doer, t.owner, t.due_date, t.acceptance, t.review_notes)
        for t in mail.tasks()
        if t.id.startswith("G-")
    }


def gets_a_hint(mail: Mail, person: Person, original: Received, text: str, task: str = "G-0001"):
    """Free text with Gemini down: an answer naming the task; nothing changes; no new task."""
    before = snapshot(mail)
    sent = says(mail, person, original, text, "down")
    assert task in answer(mail, sent).text
    assert snapshot(mail) == before


def gemini(mail: Mail, ai: str) -> None:
    if ai == "down":
        mail.ai.down()


def requested(mail: Mail, ai: str) -> Stored:
    """Story 1's request: the Manager forwards the regulator's email with a PROMPT line."""
    gemini(mail, ai)
    at(mail, 9, 30)
    original = mail.external(REGULATOR, K, "Permintaan data likuiditas",
                             "Mohon kirim data likuiditas posisi November.",
                             files=[xlsx("Template Likuiditas.xlsx")])  # fmt: skip
    if ai == "up":
        mail.ai.prompt_owner("Staff C", reviewer="Staff J", deadline="2026-12-04")
    forward = mail.forward(K, original, "PROMPT: assign this to Staff C, reviewer Staff J, "
                           "deadline 3 days")  # fmt: skip
    mail.run("push")
    return forward


def assigned(mail: Mail, ai: str) -> Received:
    """Story 1 to the assignment email in Staff C's mailbox."""
    requested(mail, ai)
    at(mail, 9, 35)
    mail.changes()
    return mail.last(C, "G-0001")


def accepted(mail: Mail, ai: str) -> Received:
    """Story 2's first half: Staff C answers "siap"."""
    ask = assigned(mail, ai)
    at(mail, 9, 40)
    mail.reply(C, ask, "siap")
    mail.run("push")
    assert mail.task("G-0001").status == "In Progress"
    return ask


def in_review(mail: Mail, ai: str) -> Received:
    """G-0001 sent for review with the fixed command; the Reviewer's email."""
    ask = accepted(mail, ai)
    at(mail, 14, 0)
    sent = says(mail, C, ask, "review G-0001", ai, files=[xlsx("Likuiditas Nov.xlsx")],
                intent="review")  # fmt: skip
    yes(mail, C, sent)
    assert mail.task("G-0001").status == "In Review"
    return mail.last(J, "review requested")


def verdict_by_command(mail: Mail, ai: str, line: str) -> None:
    """The Reviewer's verdict with the fixed command, Gemini down (works on the live code)."""
    review = in_review(mail, ai)
    mail.ai.down()
    at(mail, 15, 0)
    yes(mail, J, says(mail, J, review, line, "down"))


# --- Story 1: the Manager forwards a request with a PROMPT ---------------------------------------


@pytest.mark.parametrize("ai", AIS)
def test_story1_a_prompt_forward_assigns_and_the_doer_gets_the_files(mail, ai):
    forward = requested(mail, ai)
    ack = answer(mail, forward)
    assert ack.subject == "Re: Fwd: Permintaan data likuiditas"
    assert ack.text.splitlines()[1:3] == ["Proposed owner: Staff A", "Due: 04 Dec 2026"]
    assert "Assigned to Staff C" in ack.text
    task = mail.task("G-0001")
    assert (task.doer, task.owner, task.reviewer, task.due_date) == (
        "Staff C", "Staff A", "Staff J", date(2026, 12, 4))  # fmt: skip
    assert (task.status, task.acceptance) == ("Proposed", "Pending")
    at(mail, 9, 35)
    mail.changes()
    email = mail.last(C, "G-0001")
    assert email.subject.endswith("(due 04 Dec 2026) – reply YES or NO")
    assert "Template Likuiditas.xlsx" in email.file_names and email.cc == ["staff.a@example.com"]
    assert ("Assignment emailed", "Doer", "", "Staff C") in mail.audit("G-0001")


@pytest.mark.parametrize("ai", AIS)
def test_story1b_the_managers_note_without_prompt_assigns_too(mail, ai):
    gemini(mail, ai)
    at(mail, 9, 30)
    original = mail.external(REGULATOR, K, "Permintaan data likuiditas",
                             "Mohon kirim data likuiditas posisi November.",
                             files=[xlsx("Template Likuiditas.xlsx")])  # fmt: skip
    if ai == "up":
        mail.ai.prompt_owner("Staff C", reviewer="Staff J", deadline="2026-12-04")
    mail.forward(K, original, "Please assign this to Staff C, reviewer Staff J, deadline 3 days.")
    mail.run("push")
    task = mail.task("G-0001")
    assert (task.doer, task.reviewer, task.due_date) == ("Staff C", "Staff J", date(2026, 12, 4))


def _forward_with_note(mail: Mail, sender: Person, note: str) -> None:
    at(mail, 9, 30)
    original = mail.external(REGULATOR, sender, "Rekomendasi perbaikan tata kelola",
                             "Mohon tindak lanjuti rekomendasi terlampir.",
                             files=[xlsx("Rekomendasi.xlsx")])  # fmt: skip
    mail.forward(sender, original, note)
    mail.run("push")


@pytest.mark.parametrize("ai", AIS)
def test_story1c_the_note_above_the_managers_signature_assigns_not_the_signature(mail, ai):
    """The shape of G-0010 (15 Dec 2026): a note, then the Manager's signature naming him."""
    gemini(mail, ai)
    if ai == "up":
        mail.ai.prompt_owner("Staff C")
    _forward_with_note(mail, K, "Please assign this to Staff C. Check the attachment and pay "
                       "attention to the deadline.")  # fmt: skip
    task = mail.task("G-0001")
    assert (task.doer, task.status, task.acceptance) == ("Staff C", "Proposed", "Pending")
    assert any("note above the forward" in flag for flag in task.flags)


def test_story1c_an_interns_note_assigns_nobody(mail):
    mail.ai.prompt_owner("Staff D")
    _forward_with_note(mail, C, "Please assign this to Staff D.")
    assert mail.task("G-0001").doer != "Staff D"


def test_story1c_a_note_that_asks_no_assignment_is_routed_by_the_rules(mail):
    _forward_with_note(mail, K, "FYI, for your information.")
    task = mail.task("G-0001")
    assert task.acceptance != "Pending"
    assert not any("note above the forward" in flag for flag in task.flags)


# --- Story 2: "siap"; another Doer declines; the Manager reassigns -------------------------------


@pytest.mark.parametrize("ai", AIS)
def test_story2_accept_decline_and_reassign(mail, ai):
    ask = assigned(mail, ai)
    at(mail, 9, 40)
    siap = mail.reply(C, ask, "siap")
    mail.run("push")
    assert answer(mail, siap).text == (
        "Thanks, G-0001 is yours and In Progress. The files are in the assignment email.\n"
    )
    assert (mail.task("G-0001").status, mail.task("G-0001").acceptance) == (
        "In Progress", "Accepted")  # fmt: skip
    at(mail, 10, 0)
    original = mail.external(REGULATOR, K, "Laporan SLIK", "Mohon kirim laporan SLIK.",
                             files=[xlsx("SLIK.xlsx")])  # fmt: skip
    if ai == "up":
        mail.ai.prompt_owner("Staff Q")
    mail.forward(K, original, "PROMPT: assign this to Staff Q")
    mail.run("push")
    mail.changes()
    at(mail, 10, 10)
    no = mail.reply(Q, mail.last(Q, "G-0002"), "No, I'm on leave until next week.")
    mail.run("push")
    assert answer(mail, no).text == "Declined G-0002. The manager is told and will reassign it.\n"
    assert mail.task("G-0002").acceptance == "Declined"
    declined = mail.last(K, "declined")
    assert declined.subject.startswith("[GRC] G-0002 – declined") and "on leave" in declined.text
    at(mail, 10, 20)
    reassign = says(mail, K, declined, "assign G-0002 to Staff D", "down" if ai == "down" else "up")
    assert answer(mail, reassign).text == (  # typed with its ID: applied at once
        "G-0002 goes to Staff D; they get the files and are asked YES or NO." + UNDO_NOTE
    )
    assert mail.task("G-0002").doer == "Staff D"
    at(mail, 10, 25)
    mail.changes()  # the change job (every few minutes) sends Staff D the files and question
    email = mail.last(D, "G-0002")
    assert email.subject.endswith("reply YES or NO") and "SLIK.xlsx" in email.file_names


# --- Story 3: "udah 50% tinggal formatting" -------------------------------------------------------


def test_story3_progress_in_plain_words(mail):
    ask = accepted(mail, "up")
    sent = says(mail, C, ask, "udah 50% tinggal formatting", "up", intent="progress",
                progress=50, note="tinggal formatting")  # fmt: skip
    assert "Progress G-0001: 0% → 50%" in answer(mail, sent).text
    assert mail.task("G-0001").progress == ""  # not before YES
    assert yes(mail, C, sent).text == "G-0001 progress 50%.\n"
    assert mail.task("G-0001").progress == "0.5"
    assert mail.progress("G-0001")[-1] == ("Progress", "", "0.5", "Email")


def test_story3_with_gemini_down_the_fixed_command_works(mail):
    ask = accepted(mail, "down")
    sent = says(mail, C, ask, "G-0001 50", "down")  # typed with its ID: applied at once
    assert answer(mail, sent).text == "G-0001 progress 50%." + UNDO_NOTE
    assert mail.task("G-0001").progress == "0.5"


def test_story3_with_gemini_down_plain_words_get_a_hint(mail):
    gets_a_hint(mail, C, accepted(mail, "down"), "udah 50% tinggal formatting")


# --- Story 4: "stuck nunggu data finance" ---------------------------------------------------------


@pytest.mark.parametrize("ai", AIS)
def test_story4_stuck_puts_it_on_hold_and_tells_owner_and_manager(mail, ai):
    ask = accepted(mail, ai)
    sent = says(mail, C, ask, "stuck nunggu data finance", ai, intent="blocked",
                note="nunggu data finance")  # fmt: skip
    assert "Status G-0001: In Progress → On Hold (terhambat): nunggu data finance" in (
        answer(mail, sent).text
    )
    assert yes(mail, C, sent).text == (
        "G-0001 is On Hold: nunggu data finance. The owner and the manager are told.\n"
    )
    assert mail.task("G-0001").status == "On Hold"
    for person in (A, K):
        notice = mail.last(person, "blocked")
        assert notice.subject.startswith("[GRC] G-0001 – blocked")
        assert "Reason: nunggu data finance" in notice.text


# --- Story 5: "minta mundur ke Senin"; the Manager agrees -----------------------------------------


def test_story5_extension_in_plain_words_and_the_managers_ok(mail):
    ask = accepted(mail, "up")
    sent = says(mail, C, ask, "minta mundur ke Senin", "up", intent="extension",
                requested_date="2026-12-07")  # fmt: skip
    assert "Minta G-0001 due 04 Dec 2026 → 07 Dec 2026" in answer(mail, sent).text
    assert "Asked the manager to move G-0001 to Mon 07 Dec 2026" in yes(mail, C, sent).text
    at(mail, 11, 30)
    ok = says(mail, K, mail.last(K, "extension asked"), "ok setuju", "up", intent="approve")
    yes(mail, K, ok)
    assert mail.task("G-0001").due_date == date(2026, 12, 7)
    assert mail.last(C, "extension approved").subject.startswith("[GRC] G-0001 – extension")


def test_story5_with_gemini_down_the_fixed_commands_work(mail):
    ask = accepted(mail, "down")
    yes(mail, C, says(mail, C, ask, "extension G-0001 7 Dec 2026", "down"))
    at(mail, 11, 30)
    yes(mail, K, says(mail, K, mail.last(K, "extension asked"), "approve extension G-0001", "down"))
    assert mail.task("G-0001").due_date == date(2026, 12, 7)
    assert "was approved" in mail.last(C, "extension approved").text


def test_story5_with_gemini_down_plain_words_get_a_hint(mail):
    gets_a_hint(mail, C, accepted(mail, "down"), "minta mundur ke Senin")


def test_story5_asking_for_the_due_date_itself_is_answered_at_once(mail):
    ask = accepted(mail, "up")  # due Friday 04 Dec 2026
    sent = says(mail, C, ask, "minta mundur ke Jumat", "up", intent="extension",
                requested_date="2026-12-04")  # fmt: skip
    text = answer(mail, sent).text
    assert "not later than the due date" in text and "Reply YES" not in text


# --- Story 6: THE CINDY STORY (1 Dec 2026) --------------------------------------------------------


def cindy(mail: Mail, ai: str) -> Received:
    """G-0008 as in production: the Manager's PROMPT to Staff P (no Reviewer, so the Manager
    reviews), Staff P accepts."""
    at(mail, 12, 48)
    original = mail.external(REGULATOR, K, "Permintaan Data Danantara", "Mohon lengkapi template.",
                             files=[xlsx("Template Data.xlsx")])  # fmt: skip
    mail.ai.prompt_owner("Staff P")
    mail.forward(K, original, "Prompt: assign to Staff P")
    mail.run("backup")
    at(mail, 12, 50)
    mail.changes()
    ask = mail.last(P, "reply YES or NO")
    at(mail, 12, 56)
    mail.reply(P, ask, "Yes, noted.")
    mail.run("backup")
    gemini(mail, ai)
    return ask


DONE = "I'm done, here's the file, please ask Staff K for review"
POSITION = "Data Posisi November.xlsx"


def _sent_for_review(mail: Mail, sent: Stored, at_once: bool = False) -> None:
    sent_for_review = f"G-0001 sent to Staff K for review (file: {POSITION})."
    if at_once:  # "review G-0001" typed with its ID
        assert answer(mail, sent).text == sent_for_review + UNDO_NOTE
    else:  # plain words: before -> after, then YES
        preview = answer(mail, sent).text
        assert "Kirim G-0001 untuk review" in preview and f"(file: {POSITION})" in preview
        assert yes(mail, P, sent).text == sent_for_review + "\n"
    assert mail.task("G-0001").status == "In Review"
    assert mail.last(K, "review requested").file_names == [POSITION]  # THAT file, nothing else
    assert [t.id for t in mail.tasks() if t.id.startswith("G-")] == ["G-0001"]


def test_story6_done_with_the_file_goes_to_review(mail):
    ask = cindy(mail, "up")
    at(mail, 15, 9)
    _sent_for_review(mail, says(mail, P, ask, DONE, "up", files=[xlsx(POSITION)],
                                intent="review"))  # fmt: skip


def test_story6_with_gemini_down_the_fixed_command_works(mail):
    ask = cindy(mail, "down")
    at(mail, 15, 9)
    _sent_for_review(mail, says(mail, P, ask, "review G-0001", "down", files=[xlsx(POSITION)]),
                     at_once=True)  # fmt: skip


def test_story6_with_gemini_down_the_plain_words_still_go_to_review(mail):
    ask = cindy(mail, "down")
    at(mail, 15, 9)
    _sent_for_review(mail, says(mail, P, ask, DONE, "down", files=[xlsx(POSITION)]))


# --- Story 7: "sudah selesai, tolong dicek" without the file --------------------------------------


@pytest.mark.parametrize("ai", AIS)
def test_story7_done_without_the_file_asks_for_it(mail, ai):
    ask = cindy(mail, ai)
    at(mail, 15, 9)
    before = snapshot(mail)
    sent = says(mail, P, ask, "sudah selesai, tolong dicek", ai, intent="review")
    text = answer(mail, sent).text
    assert "G-0001" in text and "file" in text.lower() and "Reply YES" not in text
    assert snapshot(mail) == before
    assert not [m for m in mail.inbox(K) if "review requested" in m.subject]


# --- Story 8: the Reviewer approves, or returns with notes ----------------------------------------


def test_story8_ok_approved_and_the_doer_is_told_to_submit(mail):
    review = in_review(mail, "up")
    at(mail, 15, 0)
    sent = says(mail, J, review, "ok approved", "up", intent="approve")
    assert "In Review → Approved" in answer(mail, sent).text
    yes(mail, J, sent)
    assert mail.task("G-0001").status == "Approved"
    assert "submitted G-0001" in mail.last(C, "approved").text


def test_story8_revisi_returns_it_with_notes(mail):
    review = in_review(mail, "up")
    at(mail, 15, 0)
    sent = says(mail, J, review, "revisi, totalnya salah", "up", intent="return",
                note="totalnya salah")  # fmt: skip
    assert "In Review → Returned" in answer(mail, sent).text
    yes(mail, J, sent)
    task = mail.task("G-0001")
    assert (task.status, task.review_notes) == ("Returned", "totalnya salah")


def _returned_and_reminded(mail: Mail) -> None:
    task = mail.task("G-0001")
    assert (task.status, task.review_notes) == ("Returned", "totalnya salah")
    returned = mail.last(C, "returned for changes")
    assert "Review notes: totalnya salah" in returned.text
    assert "review G-0001 (attach the new file)" in returned.text
    at(mail, 10, 5, date(2026, 12, 2))  # the next morning
    assert mail.http.post("/jobs/reminders").status_code == 200
    mail._deliver_outgoing()
    morning = mail.last(C, "Your tasks")
    assert any("G-0001" in line for line in morning.text.splitlines())


def test_story8_with_gemini_down_approve_works(mail):
    verdict_by_command(mail, "down", "approve G-0001")
    assert mail.task("G-0001").status == "Approved"
    assert "submitted G-0001" in mail.last(C, "approved").text


def test_story8_with_gemini_down_return_works_and_the_doer_is_reminded(mail):
    verdict_by_command(mail, "down", "return G-0001 totalnya salah")
    _returned_and_reminded(mail)


def test_story8_with_gemini_down_ok_approved_gets_a_hint(mail):
    review = in_review(mail, "down")
    at(mail, 15, 0)
    gets_a_hint(mail, J, review, "ok approved")


def test_story8_with_gemini_down_a_comma_after_the_verb_still_returns_it(mail):
    """C16: "revisi, totalnya salah" is the command "revisi totalnya salah"."""
    verdict_by_command(mail, "down", "revisi, totalnya salah")
    _returned_and_reminded(mail)


# --- Story 9: "udah dikirim ke OJK tadi jam 3 via email" -----------------------------------------


def approved(mail: Mail, ai: str) -> Received:
    verdict_by_command(mail, ai, "approve G-0001")
    if ai == "up":
        mail.ai.up()
    return mail.last(C, "approved")


def _done_and_told(mail: Mail) -> None:
    assert mail.task("G-0001").status == "Done"
    for person in (K, A):
        notice = mail.last(person, "submitted")
        assert notice.subject.startswith("[GRC] G-0001 – submitted")
        assert "How: Email" in notice.text and "When: Tue 01 Dec 2026 15:00" in notice.text


def test_story9_submitted_in_plain_words(mail):
    email = approved(mail, "up")
    at(mail, 16, 0)
    sent = says(mail, C, email, "udah dikirim ke OJK tadi jam 3 via email", "up",
                intent="submitted", note="ke OJK tadi jam 3 via email")  # fmt: skip
    assert "Approved → Done" in answer(mail, sent).text
    assert yes(mail, C, sent).text.startswith("G-0001 is Done: submitted by email on Tue 01 Dec")
    _done_and_told(mail)


def test_story9_with_gemini_down_the_fixed_command_works(mail):
    email = approved(mail, "down")
    at(mail, 16, 0)
    yes(mail, C, says(mail, C, email, "submitted G-0001 email ke OJK hari ini 15:00", "down"))
    _done_and_told(mail)


def test_story9_with_gemini_down_plain_words_get_a_hint(mail):
    email = approved(mail, "down")
    at(mail, 16, 0)
    gets_a_hint(mail, C, email, "udah dikirim ke OJK tadi jam 3 via email")


# --- Story 10: Support updates progress, may not send for review ---------------------------------


@pytest.mark.parametrize("ai", AIS)
def test_story10_support_may_update_progress(mail, ai):
    accepted(mail, ai)
    mail.store.update_task("G-0001", {"Support": "Staff M"})
    at(mail, 11, 0)
    sent = mail.send(M, "G-0001", "G-0001 60")
    mail.run("push")
    assert answer(mail, sent).text == "G-0001 progress 60%." + UNDO_NOTE  # typed with its ID
    assert mail.task("G-0001").progress == "0.6"


@pytest.mark.parametrize("ai", AIS)
def test_story10_support_cannot_send_for_review(mail, ai):
    accepted(mail, ai)
    mail.store.update_task("G-0001", {"Support": "Staff M"})
    at(mail, 12, 0)
    sent = mail.send(M, "G-0001", "review G-0001", files=[xlsx("draft.xlsx")])
    mail.run("push")
    text = answer(mail, sent).text
    assert "only Staff C can do that" in text and "Reply YES" not in text
    assert mail.task("G-0001").status == "In Progress"


# --- Story 11: "ok thanks", "noted" ---------------------------------------------------------------


@pytest.mark.parametrize("ai", AIS)
def test_story11_thanks_and_noted_change_nothing(mail, ai):
    ask = accepted(mail, ai)
    before = snapshot(mail)
    for person, text in ((C, "ok thanks"), (A, "noted")):
        says(mail, person, ask, text, ai)
    assert snapshot(mail) == before  # no change, no new task


# --- Story 12: a reply in the old thread of a Done task -------------------------------------------


@pytest.mark.parametrize("ai", AIS)
def test_story12_a_reply_in_a_done_tasks_old_thread_gets_a_hint(mail, ai):
    ask = accepted(mail, ai)
    mail.store.update_task("G-0001", {"Status": "Done", "Progress": "1"})
    at(mail, 11, 0, date(2026, 12, 14))
    before = snapshot(mail)
    sent = says(mail, C, ask, "Can we revise the November numbers?", ai)
    assert "G-0001" in answer(mail, sent).text
    assert snapshot(mail) == before
