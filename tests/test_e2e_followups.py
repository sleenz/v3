"""Follow-up fixes from the routing evidence pack (dd9c634), end to end through the real routes.

Fake people from tests/e2e_world.py. Config `Allowed senders` is set as Pak Dicki's rule asks:
only the GH GRC (Staff K, the Manager here) and two senders outside Staff (a fake VP Finance and
Risk, and a fake VP ICC) may send new requests.
"""

from __future__ import annotations

import pytest

from tests.e2e_world import DAY, REQUESTER, K, P, accepted, at
from tests.mail_e2e import Mail, Person, backend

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
    update = mail.reply(P, ask, "G-0001 60")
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
    update = mail.send(P, "Update", "G-0001 60")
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
    update = mail.reply(ALIAS, ask, "G-0001 60")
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
