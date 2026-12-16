"""Follow-up fixes from the routing evidence pack (dd9c634), end to end through the real routes.

Fake people from tests/e2e_world.py. Config `Allowed senders` is set as Pak Dicki's rule asks:
only the GH GRC (Staff K, the Manager here) and two senders outside Staff (a fake VP Finance and
Risk, and a fake VP ICC) may send new requests.
"""

from __future__ import annotations

import pytest

from tests.e2e_world import DAY, REQUESTER, K, P, accepted, at, set_cells
from tests.mail_e2e import Mail, Person, Received, backend

VP_FINANCE = Person("VP Finance and Risk", "vp.finance@bank.example", "VP Finance and Risk")
VP_ICC = Person("VP ICC", "vp.icc@bank.example", "VP Internal Control")
ALLOWED = "staff.k@example.com, vp.finance@bank.example, vp.icc@bank.example"


def config(data, setting: str, value: str) -> None:
    for row in data.tabs["Config"]:
        if row and row[0] == setting:
            row[1] = value
            return
    data.tabs["Config"].append([setting, value])


@pytest.fixture
def mail(monkeypatch):
    data = backend()
    config(data, "Allowed senders", ALLOWED)
    world = Mail(monkeypatch, data)
    yield world
    world.close()


def g_tasks(mail: Mail) -> list[str]:
    return [t.id for t in mail.tasks() if t.id.startswith("G-")]


# --- 1. Senders ----------------------------------------------------------------------------------


def test_a_staff_member_who_may_not_send_requests_is_still_heard_on_their_task(mail):
    ask = accepted(mail)  # Staff P is in Staff, not an allowed sender
    at(mail, DAY, 14, 0)
    update = mail.reply(P, ask, "60%")
    mail.run("backup")
    assert "Progress G-0001: 0% → 60%" in mail.replies_to(update)[-1].text
    assert "GRC/Ignored" not in mail.labels(update)


def test_a_new_request_from_staff_who_may_not_send_requests_is_answered_not_logged(mail):
    accepted(mail)
    before = g_tasks(mail)
    at(mail, DAY, 14, 0)
    request = mail.send(P, "Permintaan data baru", "Mohon kirim data posisi Desember.")
    mail.run("push")
    assert g_tasks(mail) == before, "a request was logged"
    [answer] = mail.replies_to(request)
    assert answer.text.startswith(
        "Only GH GRC, VP Finance and Risk and VP ICC may send new requests to the GRC tracker, "
        "so this email was not logged."
    )
    assert mail.labels(request) == {"GRC/Reply"}


def test_the_names_in_the_answer_come_from_config(monkeypatch):
    data = backend()
    config(data, "Allowed senders", ALLOWED)
    config(data, "Who may send requests", "the GH GRC and the two VPs")
    mail = Mail(monkeypatch, data)
    try:
        accepted(mail)
        at(mail, DAY, 14, 0)
        request = mail.send(P, "Permintaan", "Mohon kirim data.")
        mail.run("push")
        assert mail.replies_to(request)[-1].text.startswith("Only the GH GRC and the two VPs may")
    finally:
        mail.close()


@pytest.mark.parametrize("sender", [K, VP_FINANCE, VP_ICC], ids=["gh-grc", "vp-finance", "vp-icc"])
def test_an_allowed_sender_logs_a_request(mail, sender):
    at(mail, DAY, 10, 0)
    request = mail.send(sender, "Permintaan data", "Mohon kirim data posisi November.")
    mail.run("push")
    assert g_tasks(mail) == ["G-0001"]
    assert mail.replies_to(request)[-1].text.startswith("Logged as G-0001")


def test_someone_outside_staff_and_not_allowed_is_ignored_as_before(mail):
    at(mail, DAY, 10, 0)
    request = mail.send(REQUESTER, "Permintaan data", "Mohon kirim data posisi November.")
    mail.run("push")
    assert g_tasks(mail) == [] and mail.replies_to(request) == []
    assert "GRC/Ignored" in mail.labels(request)


def test_no_new_request_offer_to_staff_who_may_not_send_requests(mail):
    accepted(mail)
    at(mail, DAY, 14, 0)
    note = mail.send(P, "Quick question", "About G-0001: the figures on page 3 look different.")
    mail.run("backup")
    hint = mail.replies_to(note)[-1].text
    assert "I couldn't tell what to change on G-0001" in hint and "reply NEW" not in hint
    assert g_tasks(mail) == ["G-0001", "G-0002"]


def test_no_to_a_new_email_update_does_not_log_it_for_staff_who_may_not_send(mail):
    accepted(mail)
    at(mail, DAY, 14, 0)
    mail.ai.reads(intent="progress", task_id="G-0001", progress=60)  # in words, no typed ID
    update = mail.send(P, "Update", "The data request is at 60% now.")
    mail.run("backup")
    preview = mail.replies_to(update)[-1]
    assert "Reply NO to cancel." in preview.text  # no "Reply NO if this is a new request"
    mail.later(2)
    mail.reply(P, preview, "NO")
    mail.run("backup")
    assert g_tasks(mail) == ["G-0001", "G-0002"]


# --- 2. No silence: a lost task, and aliases ---------------------------------------------------


def test_a_reply_in_a_request_thread_whose_row_is_gone_gets_a_hint(mail):
    at(mail, DAY, 10, 0)
    mail.send(K, "Permintaan data", "Mohon kirim data posisi November.")
    mail.run("push")
    ack = mail.last(K, "Logged as G-0001")
    mail.store.load()
    mail.store.update_task("G-0001", {"Source ID": ""})  # the row's link to the email is lost
    mail.later(5)
    reply = mail.reply(K, ack, "Please also add the intern data.")
    mail.run("backup")
    [hint] = mail.replies_to(reply)
    assert hint.text.startswith("I can't find the task for this thread, so nothing changed. "
                                "Include the task ID")  # fmt: skip
    assert mail.labels(reply) == {"GRC/Reply"}


ALIAS = Person("Staff P", "p.home@other.example")


def _with_alias(mail: Mail) -> None:
    staff = mail.backend.tabs["Staff"]
    staff[0].append("Other emails")
    name = staff[0].index("Name")
    for row in staff[1:]:
        row += [""] * (len(staff[0]) - 1 - len(row))
        row.append("p.home@other.example; p.old@other.example" if row[name] == "Staff P" else "")


def test_a_staff_members_other_address_is_the_same_person(mail):
    _with_alias(mail)
    ask = accepted(mail)
    at(mail, DAY, 14, 0)
    update = mail.reply(ALIAS, ask, "60%")
    mail.run("backup")
    assert "GRC/Ignored" not in mail.labels(update)  # not an allowed sender, but in Staff
    assert "Progress G-0001: 0% → 60%" in mail.replies_to(update)[-1].text


def test_unclear_text_from_an_alias_gets_the_hint_not_silence(mail):
    _with_alias(mail)
    ask = accepted(mail)
    at(mail, DAY, 14, 0)
    note = mail.reply(ALIAS, ask, "Hmm, the figures on page 3 look different from last month.")
    mail.run("backup")
    assert "I couldn't tell what to change on G-0001" in mail.replies_to(note)[-1].text


# --- 3. The YES window -------------------------------------------------------------------------

LATE = "That question expired (Wed 02 Dec 19:00), so nothing changed on G-0001. Send it again if "


def _preview(mail: Mail, text: str = "60%", files=()):
    ask = accepted(mail)
    at(mail, DAY, 14, 0)
    sent = mail.reply(P, ask, text, files=files)
    mail.run("backup")
    return mail.replies_to(sent)[-1]


def test_a_configured_window_in_minutes(monkeypatch):
    data = backend()
    config(data, "Confirm window (minutes)", "45")
    mail = Mail(monkeypatch, data)
    try:
        preview = _preview(mail)
        assert "This waits until Tue 01 Dec 14:45." in preview.text
        mail.later(46)
        late = mail.reply(P, preview, "YES")
        mail.run("backup")
        assert mail.replies_to(late)[-1].text.startswith("That question expired (Tue 01 Dec 14:45)")
    finally:
        mail.close()


def test_the_default_window_skips_the_weekend(mail):
    from datetime import date

    accepted(mail)
    at(mail, date(2026, 12, 4), 16, 0)  # Friday
    ask = mail.last(P, "reply YES or NO")
    sent = mail.reply(P, ask, "60%")
    mail.run("backup")
    assert "This waits until Mon 07 Dec 19:00." in mail.replies_to(sent)[-1].text


def test_a_late_yes_gets_the_same_answer_every_time(mail):
    from datetime import date

    preview = _preview(mail)
    answers = []
    for minute in (5, 40):
        at(mail, date(2026, 12, 2), 19, minute)
        late = mail.reply(P, preview, "YES")
        mail.run("backup")
        answers.append(mail.replies_to(late)[-1].text)
    assert answers[0] == answers[1] and answers[0].startswith(LATE)


def test_someone_elses_new_question_does_not_change_the_late_answer(mail):
    from datetime import date

    preview = _preview(mail)
    at(mail, date(2026, 12, 2), 19, 5)
    second = mail.last(P, "G-0002 – Quarterly return")
    other = mail.reply(P, second, "10%")  # a preview in another thread meanwhile
    mail.run("backup")
    assert "Reply YES" in mail.replies_to(other)[-1].text
    late = mail.reply(P, preview, "YES")
    mail.run("backup")
    assert mail.replies_to(late)[-1].text.startswith(LATE)


def test_an_expired_review_keeps_its_file_and_review_sends_it_again(mail):
    from datetime import date

    from tests.e2e_world import J
    from tests.mail_e2e import xlsx

    preview = _preview(mail, "review", files=[xlsx("Data.xlsx")])
    at(mail, date(2026, 12, 2), 19, 5)
    late = mail.reply(P, preview, "YES")
    mail.run("backup")
    text = mail.replies_to(late)[-1].text
    assert text.startswith(LATE) and "Reply review G-0001 to send the same file again." in text
    at(mail, date(2026, 12, 3), 10, 0)  # next morning, in working hours, within the kept day
    again = mail.reply(P, mail.replies_to(late)[-1], "review G-0001")  # no file attached
    mail.run("backup")
    redo = mail.replies_to(again)[-1]  # typed with its ID: sent at once, with the kept file
    assert "(file: Data.xlsx)" in redo.text and "Reply YES" not in redo.text
    assert mail.task("G-0001").status == "In Review"
    assert mail.last(J, "review requested").file_names == ["Data.xlsx"]


# --- 4. A Gemini call that hangs does not block the next one -----------------------------------


def test_a_hanging_gemini_call_does_not_block_the_next_reply(mail, monkeypatch):
    """The first reply's reading hangs (both tries time out and keep their threads busy, as an
    HTTP call can); the second reply in the same inbox run still gets Gemini's reading."""
    import threading

    from app.extract import reply as reply_module
    from app.extract.reply import ReplyReading

    monkeypatch.setattr(reply_module.read_reply, "__defaults__", (0.3, 2))  # 0.3 s, two tries
    release = threading.Event()
    ai = mail.ai

    def read_reply(prompt: str):
        ai.reply_calls.append(prompt)
        if "page 3" in prompt:
            release.wait(5)  # hangs until the test ends
            raise TimeoutError
        return ReplyReading.model_validate(
            {"intent": "progress", "progress": 50, "note": "tinggal formatting", "confidence": 0.65}
        )

    ai.read_reply = read_reply
    try:
        ask = accepted(mail)
        at(mail, DAY, 14, 0)
        stuck = mail.reply(P, ask, "Hmm, the figures on page 3 look different from last month.")
        update = mail.reply(P, ask, "udah 50% tinggal formatting")
        mail.run("backup")
        assert "I couldn't tell what to change on G-0001" in mail.replies_to(stuck)[-1].text
        assert "Progress G-0001: 0% → 50%" in mail.replies_to(update)[-1].text
    finally:
        release.set()


# --- 5. _outbox: read once per inbox run, pruned daily -----------------------------------------


def _outbox_reads(mail: Mail) -> int:
    """Reads of the whole _outbox tab (appending reads only its header row, '_outbox'!1:1)."""
    return sum(
        1 for kind, ranges in mail.backend.calls if kind == "get" and "'_outbox'" in (ranges or ())
    )


def test_one_inbox_run_reads_outbox_once(mail):
    ask = accepted(mail)
    second = mail.last(P, "G-0002 – Quarterly return")
    at(mail, DAY, 14, 0)
    mail.reply(P, ask, "60%")
    mail.reply(P, second, "30%")
    mail.reply(P, ask, "Hmm, the figures on page 3 look different from last month.")
    before = _outbox_reads(mail)
    mail.run("backup")
    assert _outbox_reads(mail) - before == 1


def test_a_row_recorded_in_the_run_is_seen_by_the_run():
    from app import outbox
    from tests.fakes import FakeSheetsBackend, FakeSheetStore

    store = FakeSheetStore(FakeSheetsBackend.from_fixtures())
    store.load()
    with outbox.one_read():
        assert outbox.by_thread(store, "t-1") == []
        outbox.record(store, "Email", "m-1", "Staff P", ["G-0001"], "reply", "t-1")
        assert [r.message_id for r in outbox.by_thread(store, "t-1")] == ["m-1"]


def test_the_daily_job_keeps_ninety_days_of_outbox(mail):
    from datetime import timedelta

    from app import clock, outbox

    mail.store.load()
    now = clock.now()
    outbox.record(mail.store, "Email", "old", "Staff P", ["G-0001"], "reply", "t-old",
                  now=now - timedelta(days=91))  # fmt: skip
    outbox.record(mail.store, "Email", "recent", "Staff P", ["G-0001"], "reply", "t-new",
                  now=now - timedelta(days=89))  # fmt: skip
    response = mail.http.post("/jobs/recurring")
    assert response.status_code == 200 and response.json()["outbox_pruned"] >= 1
    kept = [r["Message ID"] for r in mail.outbox()]
    assert "recent" in kept and "old" not in kept


# --- 6. The WhatsApp "files" email carries the task tag ----------------------------------------


def _files_email_from_whatsapp(mail: Mail):
    """Staff P taps "Lihat file" on WhatsApp; the bot emails the files (wa_ui._finish)."""
    from app import clock
    from app.whatsapp import WaContext, WAMessage, handle_message
    from tests.fakes import FakeQueue, FakeWhatsApp

    accepted(mail)
    staff = mail.backend.tabs["Staff"]
    staff[0].append("WhatsApp opt-in")
    for row in staff[1:]:
        row += [""] * (len(staff[0]) - 1 - len(row))
        row.append("Yes")
    mail.store.load()
    at(mail, DAY, 14, 0)
    ctx = WaContext(services=mail.runtime.services(), wa=FakeWhatsApp(), queue=FakeQueue(),
                    gmail=mail.gmail)  # fmt: skip
    tap = WAMessage(id="wamid.1", sender="85255500016", received_at=clock.now(), kind="tap",
                    tap="files:G-0001")  # fmt: skip
    before = len(mail.inbox(P))
    handle_message(tap, ctx)
    mail._deliver_outgoing()
    [email] = mail.inbox(P)[before:]  # exactly the email the tap sent
    return email


@pytest.fixture
def open_mail(monkeypatch):
    """Config as the test fixtures: everyone @example.com may send requests (Staff P too)."""
    world = Mail(monkeypatch)
    yield world
    world.close()


def test_the_whatsapp_files_email_carries_the_task_tag(open_mail):
    mail = open_mail
    from app.gmail import _TASK_SUBJECT

    email = _files_email_from_whatsapp(mail)
    assert email.subject == "[GRC] G-0001 – files"
    assert _TASK_SUBJECT.search(email.subject).group(1) == "G-0001"
    assert "Template Data.xlsx" in email.file_names


def test_a_reply_to_the_whatsapp_files_email_is_about_its_task(open_mail):
    mail = open_mail
    email = _files_email_from_whatsapp(mail)
    mail.later(5)
    note = mail.reply(P, email, "Hmm, the figures on page 3 look different from last month.")
    mail.run("backup")
    hint = mail.replies_to(note)[-1].text
    assert "I couldn't tell what to change on G-0001" in hint
    assert "reply NEW" not in hint  # a reply to the task's own email, not a new email


# --- 1b. Full-time staff keep their PROMPT forwards (decided 15 Dec 2026) ----------------------


def _forward_from(mail: Mail, sender: Person, note: str) -> None:
    at(mail, DAY, 10, 0)
    original = mail.external(REQUESTER, sender, "Permintaan data", "Mohon kirim data November.")
    mail.forward(sender, original, note)
    mail.run("push")


def test_full_time_staff_may_assign_by_prompt_forward_without_being_an_allowed_sender(mail):
    mail.ai.prompt_owner("Staff P")
    _forward_from(mail, P, "PROMPT: assign this to Staff P")  # Staff P: full time, not allowed
    task = mail.task("G-0001")
    assert task.doer == "Staff P"  # assigning yourself: no YES / NO to yourself (section 27)


def test_full_time_staff_note_asking_for_an_assignment_counts_too(mail):
    mail.ai.prompt_owner("Staff P")
    _forward_from(mail, P, "Please assign this to Staff P.")
    assert mail.task("G-0001").doer == "Staff P"


def test_full_time_staff_forward_without_an_assignment_is_refused(mail):
    _forward_from(mail, P, "FYI, please handle.")
    assert g_tasks(mail) == []
    assert mail.inbox(P)[-1].text.startswith("Only GH GRC, VP Finance and Risk and VP ICC may")


def test_an_interns_prompt_forward_is_refused(mail):
    intern = Person("Staff B", "staff.b@example.com")  # an intern in the fixtures
    mail.ai.prompt_owner("Staff B")
    _forward_from(mail, intern, "PROMPT: assign this to Staff B")
    assert g_tasks(mail) == []
    assert mail.inbox(intern)[-1].text.startswith("Only GH GRC")


# --- 7. Questions are never tasks (DESIGN section 32) --------------------------------------------

INTERN = Person("Staff B", "staff.b@example.com")  # Role Intern in the fixtures
UP_DOWN = pytest.mark.parametrize("gemini", ["up", "down"])


def _two_tasks(mail: Mail, gemini: str) -> None:
    """Staff P has G-0001 (Data request) and G-0002 (Q3 financial report), both open."""
    accepted(mail)
    set_cells(mail, "G-0002", {"Title": "Q3 financial report", "Status": "In Progress"})
    at(mail, DAY, 14, 0)
    if gemini == "down":
        mail.ai.down()


def _ask(mail: Mail, sender: Person, text: str, subject: str = "Question") -> Received:
    before = g_tasks(mail)
    question = mail.send(sender, subject, text)
    mail.run("push")
    assert g_tasks(mail) == before, "a question was logged as a task"
    [answer] = mail.replies_to(question)
    return answer


@UP_DOWN
@pytest.mark.parametrize("text", ["what is my task for today?", "tugas saya apa?",
                                  "What do I have this week"])  # fmt: skip
def test_what_are_my_tasks_lists_all_open_tasks(mail, gemini, text):
    _two_tasks(mail, gemini)
    if gemini == "up":
        mail.ai.reads(intent="list")
    answer = _ask(mail, P, text)
    assert answer.text.startswith("Staff P, your open tasks (2):"), answer.text
    assert "G-0001 – Data request" in answer.text
    assert "G-0002 – Q3 financial report" in answer.text


def test_open_tasks_are_sorted_with_overdue_and_due_today_marked_first(mail):
    _two_tasks(mail, "down")
    set_cells(mail, "G-0001", {"Due date": "2026-12-09"})
    set_cells(mail, "G-0002", {"Due date": "2026-12-01"})
    answer = _ask(mail, P, "tugas saya apa?")
    lines = answer.text.splitlines()
    assert lines[1].startswith("• DUE TODAY – G-0002 – Q3 financial report (due 01 Dec")
    assert lines[2].startswith("• G-0001 – Data request (due 09 Dec")
    set_cells(mail, "G-0002", {"Due date": "2026-11-30"})
    answer = _ask(mail, P, "what is my task?")
    assert answer.text.splitlines()[1].startswith("• OVERDUE – G-0002")


def test_hari_ini_shows_due_today_and_adds_the_other_open_tasks(mail):
    _two_tasks(mail, "down")
    set_cells(mail, "G-0001", {"Due date": "2026-12-01"})
    set_cells(mail, "G-0002", {"Due date": "2026-12-09"})
    answer = _ask(mail, P, "tugas hari ini")
    head, other = answer.text.split("\n\nOther open tasks:\n")
    assert head.startswith("Due today or overdue") and "G-0001" in head and "G-0002" not in head
    assert other.startswith("• G-0002 – Q3 financial report")


@UP_DOWN
def test_a_question_about_one_task_by_title_gets_its_status(mail, gemini):
    _two_tasks(mail, gemini)
    if gemini == "up":
        mail.ai.reads(intent="question", task_id="G-0002")
    answer = _ask(mail, P, "how's the Q3 report?")
    assert answer.text.startswith("G-0002 – Q3 financial report:"), answer.text
    assert "status In Progress" in answer.text


@UP_DOWN
def test_a_question_whose_task_is_unclear_asks_which_task(mail, gemini):
    _two_tasks(mail, gemini)
    answer = _ask(mail, P, "how's the report going?")
    assert answer.text.startswith("Which task? Reply with its ID.\n\nStaff P, your open tasks")
    assert "G-0001" in answer.text and "G-0002" in answer.text


@UP_DOWN
def test_an_unclear_question_from_staff_gets_the_help_text_and_their_tasks(mail, gemini):
    _two_tasks(mail, gemini)
    answer = _ask(mail, P, "what time is the meeting?")
    assert answer.text.startswith("To update a task, reply with the first line:")  # help
    assert "Staff P, your open tasks (2):" in answer.text


@UP_DOWN
def test_an_interns_question_is_answered_not_refused(mail, gemini):
    _two_tasks(mail, gemini)
    set_cells(mail, "G-0002", {"Doer": "Staff B"})
    answer = _ask(mail, INTERN, "tugas saya apa?")
    assert not answer.text.startswith("Only "), answer.text
    assert answer.text.startswith("Staff B, your open tasks (1):")
    assert "G-0002 – Q3 financial report" in answer.text


def test_an_interns_request_is_still_refused(mail):
    _two_tasks(mail, "up")
    before = g_tasks(mail)
    request = mail.send(INTERN, "Data", "Mohon kirim data posisi Desember.")
    mail.run("push")
    assert g_tasks(mail) == before
    assert mail.replies_to(request)[-1].text.startswith("Only GH GRC")


# --- 8. An allowed sender's question is not logged at once (section 32) --------------------------


@UP_DOWN
def test_the_managers_unclear_question_asks_whether_it_is_a_new_request(mail, gemini):
    _two_tasks(mail, gemini)
    before = g_tasks(mail)
    question = mail.send(K, "Rapat", "Kapan rapat komite berikutnya?")
    mail.run("push")
    assert g_tasks(mail) == before
    [offer] = mail.replies_to(question)
    assert offer.text.strip() == "Is this a new request? Reply NEW to log it."
    new = mail.reply(K, offer, "NEW")
    mail.run("push")
    assert len(g_tasks(mail)) == len(before) + 1
    assert mail.replies_to(new)[-1].text.startswith("Logged your email as a new request: G-")


def test_the_managers_question_about_his_tasks_is_answered(mail):
    _two_tasks(mail, "down")
    set_cells(mail, "G-0002", {"Doer": "Staff K"})
    answer = _ask(mail, K, "tugas saya apa?")
    assert answer.text.startswith("Staff K, your open tasks (1):")


def test_the_managers_plain_request_is_still_logged_at_once(mail):
    _two_tasks(mail, "down")
    before = g_tasks(mail)
    mail.send(K, "Permintaan data", "Mohon siapkan data posisi Desember.")
    mail.run("push")
    assert len(g_tasks(mail)) == len(before) + 1


@UP_DOWN
def test_a_vps_question_asks_whether_it_is_a_new_request_and_new_logs_it(mail, gemini):
    _two_tasks(mail, gemini)
    before = g_tasks(mail)
    question = mail.send(VP_FINANCE, "Laporan Q3", "Apa status laporan Q3?")
    mail.run("push")
    assert g_tasks(mail) == before
    [offer] = mail.replies_to(question)
    assert offer.text.strip() == "Is this a new request? Reply NEW to log it."
    no = mail.reply(VP_FINANCE, offer, "no")
    mail.run("push")
    assert g_tasks(mail) == before
    assert mail.replies_to(no)[-1].text.strip() == "OK, nothing was logged."
    question = mail.send(VP_FINANCE, "Laporan Q3", "Kapan laporan Q3 dikirim?")
    mail.run("push")
    [offer] = mail.replies_to(question)
    mail.reply(VP_FINANCE, offer, "NEW")
    mail.run("push")
    assert len(g_tasks(mail)) == len(before) + 1


def test_a_vps_plain_request_is_still_logged_at_once(mail):
    _two_tasks(mail, "up")
    before = g_tasks(mail)
    mail.send(VP_ICC, "Data request", "Please send the December position data.")
    mail.run("push")
    assert len(g_tasks(mail)) == len(before) + 1


# --- 9. Gemini down: a task title without an ID is never a request (section 32) ------------------


def test_gemini_down_a_title_without_an_id_asks_which_task(mail):
    _two_tasks(mail, "down")
    answer = _ask(mail, P, "Q3 financial report udah 70%, tinggal formatting")
    assert answer.text.startswith("Which task? Reply with its ID.\n\nStaff P, your open tasks")
    assert "reply NEW" not in answer.text  # Staff P may not send requests
    assert mail.task("G-0002").progress_value is None  # unchanged


def test_gemini_down_a_title_without_an_id_offers_new_to_an_allowed_sender(open_mail):
    mail = open_mail  # everyone @example.com may send requests
    _two_tasks(mail, "down")
    before = g_tasks(mail)
    sent = mail.send(P, "Q4", "Please prepare the Q3 financial report format for Q4 as well")
    mail.run("push")
    assert g_tasks(mail) == before
    [answer] = mail.replies_to(sent)
    assert answer.text.startswith("Which task? Reply with its ID.")
    assert answer.text.strip().endswith(
        "If this email is a new request, reply NEW and it is logged as one."
    )
    mail.reply(P, answer, "NEW")
    mail.run("push")
    assert len(g_tasks(mail)) == len(before) + 1


# --- 10. A YES to a preview the task has moved past changes nothing (section 32) -----------------

STALE = {
    "cancelled": ({"Status": "Cancelled"}, "Status In Progress → Cancelled"),
    "done": ({"Status": "Done"}, "Status In Progress → Done"),
    "reassigned": ({"Doer": "Staff A"}, "Doer Staff P → Staff A"),
    "on hold": ({"Status": "On Hold"}, "Status In Progress → On Hold"),
    "progress": ({"Progress": "0.8"}, "Progress 40% → 80%"),
}


@pytest.mark.parametrize("case", list(STALE))
def test_a_yes_after_the_task_changed_is_refused_and_changes_nothing(mail, case):
    ask = accepted(mail)
    set_cells(mail, "G-0001", {"Progress": "0.4"})
    at(mail, DAY, 14, 0)
    update = mail.reply(P, ask, "70%")
    mail.run("push")
    [preview] = mail.replies_to(update)
    assert "Progress G-0001: 40% → 70%" in preview.text
    cells, what = STALE[case]
    set_cells(mail, "G-0001", cells)  # by hand in the Sheet, or by someone else's YES
    before = mail.task("G-0001")
    at(mail, DAY, 14, 5)
    yes = mail.reply(P, preview, "YES")
    mail.run("push")
    [answer] = mail.replies_to(yes)
    assert answer.text.strip() == (
        f"G-0001 changed after you were asked ({what}), so nothing was saved. "
        "Send it again if you still want it."
    )
    assert mail.task("G-0001") == before
    assert [r for r in mail.progress("G-0001") if "70" in r[2]] == []
