"""A request that says "see attached" but arrives without a file is flagged (DESIGN section 33).

Live bug G-0014 (16 Dec 2026): a request's file was lost without anyone being told. End to end
through the real routes; the helpers are those of tests/test_e2e_images.py.
"""

from __future__ import annotations

import pytest

from app.extract.attachments import MENTIONED_ATTACHMENT_FLAG
from tests.mail_e2e import Mail, backend
from tests.test_e2e_followups import ALLOWED, config
from tests.test_e2e_images import png, request

NOTE = "the email says something is attached, but no file came through"


@pytest.fixture
def mail(monkeypatch):
    data = backend()
    config(data, "Allowed senders", ALLOWED)
    world = Mail(monkeypatch, data)
    yield world
    world.close()


@pytest.mark.parametrize("text", ["Please see the attached template.", "Format terlampir ya.",
                                  "Lihat lampiran untuk detailnya."])  # fmt: skip
def test_a_mentioned_attachment_that_is_missing_is_flagged_and_said_so(mail, text):
    ack, ask = request(mail, text)  # only his signature logo came with it: no file kept
    assert MENTIONED_ATTACHMENT_FLAG in mail.task("G-0001").flags
    assert (
        f"Flags: {MENTIONED_ATTACHMENT_FLAG}" in ack.text or MENTIONED_ATTACHMENT_FLAG in ack.text
    )
    assert f"Heads-up: {NOTE}" in ack.text
    assert f"Note: {NOTE}" in ask.text and MENTIONED_ATTACHMENT_FLAG in ask.text
    assert ask.file_names == [] and "Files: -" in ask.text


def test_a_mentioned_attachment_that_arrived_is_not_flagged(mail):
    ack, ask = request(mail, "Please see the attached template.", files=[png("tpl.png", 5_000)])
    assert MENTIONED_ATTACHMENT_FLAG not in mail.task("G-0001").flags
    assert "Heads-up" not in ack.text and "Note:" not in ask.text


def test_a_confidentiality_footer_or_a_shared_link_is_not_a_missing_attachment(mail):
    footer = (
        "Mohon siapkan data posisi Desember.\n\n"
        "Any person receiving this email and any attachment(s) contained, shall treat the "
        "information as confidential."
    )
    request(mail, footer)
    assert MENTIONED_ATTACHMENT_FLAG not in mail.task("G-0001").flags


def test_a_shared_file_link_instead_of_a_file_is_not_flagged(mail):
    request(mail, "Template terlampir: https://drive.google.com/file/d/abc123/view")
    assert MENTIONED_ATTACHMENT_FLAG not in mail.task("G-0001").flags
