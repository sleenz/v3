"""A team and its day for the end-to-end tests: each builder leaves one kind of bot email in a
person's mailbox, produced by the real routes. Fake people from tests/fixtures/staff.json.

    Staff K  Manager            Staff P  Doer of G-0001 and G-0002
    Staff A  Owner              Staff D  Support
    Staff J  Reviewer

1 Dec 2026 (a Tuesday) as in production: at 12:48 the Manager forwards a request with
"Prompt: assign to Staff P" (G-0001); G-0002 ("Quarterly return") is also Staff P's, so a reply
that reaches the wrong task shows.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from tests.gmail_api_fake import Stored
from tests.mail_e2e import Mail, Person, Received, staff, xlsx

K = staff("K", "Group Head, Governance Risk and Compliance")
P = staff("P")
A = staff("A", "Senior Analyst")
D = staff("D")
J = staff("J", "Head of Compliance")
REQUESTER = Person("Data Team", "data.team@bank.example", "Data Management")
ROLES = {"Doer": P, "Support": D, "Owner": A, "Reviewer": J, "Manager": K}
DAY = date(2026, 12, 1)
TOTALS = "the totals are wrong"


def at(mail: Mail, day: date, hour: int, minute: int = 0) -> None:
    mail.at(datetime(day.year, day.month, day.day, hour, minute))


def set_cells(mail: Mail, task_id: str, cells: dict[str, str]) -> None:
    """A change made by hand in the Sheet (as the team does)."""
    mail.store.load()
    mail.store.update_task(task_id, cells)


def requested(mail: Mail) -> Stored:
    """12:48: the Manager's PROMPT forward; G-0001 is Proposed, Acceptance Pending, and the
    Manager has the "Logged as" acknowledgement. Owner, Support and Reviewer are set in the
    Sheet; G-0002 is a second task of the same Doer."""
    at(mail, DAY, 12, 48)
    original = mail.external(REQUESTER, K, "Permintaan Data Danantara",
                             "Mohon melengkapi template data terlampir.",
                             files=[xlsx("Template Data.xlsx")])  # fmt: skip
    mail.ai.prompt_owner("Staff P")
    forward = mail.forward(K, original, "Prompt: assign to Staff P")
    mail.run("backup")
    set_cells(mail, "G-0001", {"Owner": "Staff A", "Support": "Staff D", "Reviewer": "Staff J",
                               "Needs review": "Yes"})  # fmt: skip
    # G-0002: a second request the Manager forwards without a PROMPT; he gives it to the same
    # Doer in the Sheet, so it gets the plain assignment email (no YES / NO question).
    at(mail, DAY, 12, 49)
    second = mail.external(REQUESTER, K, "Laporan triwulanan", "Mohon kirim laporan triwulan.")
    mail.forward(K, second, "FYI, please handle.")
    mail.run("backup")
    set_cells(mail, "G-0002", {"Title": "Quarterly return", "Owner": "Staff A", "Doer": "Staff P",
                               "Status": "Not Started", "Due date": "2026-12-31"})  # fmt: skip
    return forward


def asked(mail: Mail) -> Received:
    """12:50: the YES / NO assignment email of G-0001 (and the plain one of G-0002)."""
    requested(mail)
    at(mail, DAY, 12, 50)
    mail.changes()
    return mail.last(P, "reply YES or NO")


def accepted(mail: Mail) -> Received:
    """12:56: the Doer's YES; G-0001 is In Progress. Returns the YES / NO email."""
    ask = asked(mail)
    at(mail, DAY, 12, 56)
    mail.accepted = mail.reply(P, ask, "Yes, noted. I'll work on it.")
    mail.run("backup")
    assert mail.task("G-0001").status == "In Progress", mail.task("G-0001")
    return ask


def answered(mail: Mail, stored: Stored) -> Received:
    [answer] = mail.replies_to(stored)
    return answer


UNDO_NOTE = "\n\nReply UNDO within 24 hours to reverse it.\n"  # a typed command answer ends so


def confirm(mail: Mail, person: Person, stored: Stored) -> Stored:
    """Reply YES to the bot's "Reply YES to confirm" answer to `stored`. A command typed with its
    task ID is applied at once (G-0016), so its answer has nothing to confirm: no YES is sent."""
    mail.later(2)
    shown = answered(mail, stored)
    if "Reply YES to confirm" not in shown.text:
        return stored
    yes = mail.reply(person, shown, "YES")
    mail.run("backup")
    return yes


def in_review(mail: Mail) -> Received:
    """14:00: the Doer sends G-0001 for review with the file; the Reviewer's email."""
    ask = accepted(mail)
    at(mail, DAY, 14, 0)
    sent = mail.reply(P, ask, "review G-0001\nThe file is attached.", files=[xlsx("Data.xlsx")])
    mail.run("backup")
    confirm(mail, P, sent)
    assert mail.task("G-0001").status == "In Review", mail.task("G-0001")
    return mail.last(J, "review requested")


def by_rules(mail: Mail, person: Person, original: Received, line: str) -> Stored:
    """A Reviewer's or Manager's command, sent while Gemini is down: before the C9 fix such a
    command in a bot thread gets no answer on the live code (bug C9), so builders that need the
    step to happen take it through the rules."""
    mail.ai.down()
    sent = mail.reply(person, original, line)
    mail.run("backup")
    confirm(mail, person, sent)
    mail.ai.up()
    return sent


def verdict(mail: Mail, line: str, status: str, subject: str) -> Received:
    review = in_review(mail)
    at(mail, DAY, 15, 0)
    by_rules(mail, J, review, line)
    assert mail.task("G-0001").status == status, mail.task("G-0001")
    return mail.last(P, subject)


def extension_decided(mail: Mail) -> Received:
    """The Doer asks for more time; the Manager approves; the Doer's email."""
    ask = accepted(mail)
    at(mail, DAY, 15, 0)
    sent = mail.reply(P, ask, "extension G-0001 11 Dec 2026")
    mail.run("backup")
    confirm(mail, P, sent)
    request = mail.last(K, "extension asked")
    at(mail, DAY, 15, 30)
    by_rules(mail, K, request, "approve extension G-0001")
    return mail.last(P, "extension approved")


def confirmation(mail: Mail) -> Received:
    """The bot's "Reply YES to confirm" after the Doer's progress update."""
    ask = accepted(mail)
    at(mail, DAY, 15, 0)
    sent = mail.reply(P, ask, "70%")  # no task ID: the thread says which task, so it waits
    mail.run("backup")
    preview = answered(mail, sent)
    assert "Reply YES" in preview.text, preview.text
    return preview


def hint(mail: Mail) -> Received:
    """The bot's hint after an answer it could not read (here: to the YES / NO question)."""
    ask = asked(mail)
    at(mail, DAY, 12, 55)
    sent = mail.reply(P, ask, "Let me check my schedule first.")
    mail.run("backup")
    answer = answered(mail, sent)
    assert "couldn't tell" in answer.text, answer.text
    return answer


def reminder(mail: Mail, hour: int, minute: int, due: date, subject: str) -> Received:
    accepted(mail)
    set_cells(mail, "G-0001", {"Due date": due.isoformat()})
    day = date(2026, 12, 2)  # Wednesday
    at(mail, day, hour, minute)
    response = mail.http.post("/jobs/reminders")
    assert response.status_code == 200, response.text
    mail._deliver_outgoing()
    return mail.last(P, subject)


@dataclass(frozen=True)
class Kind:
    """One kind of email the bot sends: how to get it, whose task it is about, and who has it."""

    name: str
    build: object  # (Mail) -> Received
    task: str = "G-0001"


KINDS = [
    Kind("acknowledgement", lambda m: _ack(m)),
    Kind("assignment", lambda m: (asked(m), m.last(P, "G-0002 – Quarterly return"))[1], "G-0002"),
    Kind("yes_no_question", asked),
    Kind("morning_reminder", lambda m: reminder(m, 10, 5, date(2026, 12, 3), "Your tasks")),
    Kind("due_today", lambda m: reminder(m, 14, 5, date(2026, 12, 2), "Due today")),
    Kind("last_call", lambda m: reminder(m, 16, 35, date(2026, 12, 2), "Last call")),
    Kind("review_request", in_review),
    Kind("approved", lambda m: verdict(m, "approve G-0001", "Approved", "approved")),
    Kind("returned", lambda m: verdict(m, f"return G-0001 {TOTALS}", "Returned", "returned")),
    Kind("extension_decision", extension_decided),
    Kind("confirmation", confirmation),
    Kind("hint", hint),
]


def _ack(mail: Mail) -> Received:
    requested(mail)
    return mail.last(K, "Logged as G-0001")
