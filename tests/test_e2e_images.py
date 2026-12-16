"""Images in a request: a signature logo is dropped, every other image is kept (DESIGN section 33).

Live bug G-0014 (16 Dec 2026): the Manager attached a reference image to a PROMPT request and
it was neither listed in `Files` nor sent to the Doer, because the old rule dropped every image
under 100 KB. End to end through the real routes (push and backup run), real MIME as Gmail and
Outlook write it, a fake Gmail and a fake Sheet. Fake people from tests/e2e_world.py.
"""

from __future__ import annotations

import pytest

from app.extract.attachments import MENTIONED_ATTACHMENT_FLAG
from tests.e2e_world import DAY, J, K, P, accepted, at
from tests.mail_e2e import LOGO, Mail, Received, backend
from tests.test_e2e_followups import ALLOWED, config

ENTRIES = ("push", "backup")
PROMPT = "PROMPT: assign this to Staff P, reviewer Staff J, deadline 3 days"


def png(name: str, size: int) -> tuple[str, str, bytes]:
    return name, "image/png", b"\x89PNG\r\n\x1a\n" + b"\x00" * size


@pytest.fixture
def mail(monkeypatch):
    data = backend()
    config(data, "Allowed senders", ALLOWED)
    world = Mail(monkeypatch, data)
    yield world
    world.close()


def request(mail: Mail, text: str, entry: str = "backup", **email) -> tuple[Received, Received]:
    """The Manager's PROMPT request reaches the bot; returns his acknowledgement and the
    Doer's assignment email (G-0001)."""
    at(mail, DAY, 12, 48)
    mail.ai.prompt_owner("Staff P")
    mail.send(K, "Permintaan data", f"{PROMPT}\n\n{text}", **email)
    mail.run(entry)
    at(mail, DAY, 12, 50)
    mail.changes()
    return mail.last(K, "Logged as G-0001"), mail.last(P, "reply YES or NO")


def files_line(ack: Received) -> str:
    return next(line for line in ack.text.splitlines() if line.startswith("Files:"))


# --- the replay of G-0014 -----------------------------------------------------------------------


@pytest.mark.parametrize("entry", ENTRIES)
def test_g_0014_a_reference_image_on_a_prompt_request_reaches_the_doer(mail, entry):
    """Same shape as the live message: the Manager's PROMPT, a reference IMAGE attached (not a
    Drive link), his Gmail signature with a logo. Before the fix: no Files line, no file."""
    image = png("Reference layout.png", 22_000)  # under the old 100 KB limit
    ack, ask = request(mail, "Please follow the layout in the reference image attached.",
                       entry, files=[image])  # fmt: skip
    assert "Reference layout.png" in files_line(ack)
    assert "image001.png" not in ack.text  # his signature logo stays out
    assert ask.file_names == ["Reference layout.png"]
    assert ask.files[0][2] == image[2]
    assert "Files: In the original email in the GRC bot mailbox: Reference layout.png" in ask.text
    task = mail.task("G-0001")
    assert task.doer == "Staff P" and MENTIONED_ATTACHMENT_FLAG not in task.flags
    assert task.files == "In the original email in the GRC bot mailbox: Reference layout.png"
    actions = [row[0] for row in mail.audit("G-0001")]
    assert "Created" in actions and "Assignment emailed" in actions


# --- images that must be kept -------------------------------------------------------------------


@pytest.mark.parametrize("size", [3_000, 40_000, 400_000])
def test_an_attached_screenshot_is_kept_whatever_its_name_or_size(mail, size):
    image = png("image001.png", size)  # even a logo's name: it is a regular attachment
    ack, ask = request(mail, "Please check the attached screenshot.", files=[image])
    assert files_line(ack).endswith("image001.png")
    assert ask.file_names == ["image001.png"] and ask.files[0][2] == image[2]


@pytest.mark.parametrize("style", ["gmail", "outlook", "bare"])
def test_a_screenshot_pasted_above_the_signature_is_kept(mail, style):
    shot = png("image.png", 12_000)  # small, inline, with a Content-ID: still a screenshot
    ack, ask = request(mail, "Here is what I see on the screen:", pasted=(shot,),
                       signature_style=style)  # fmt: skip
    assert "image.png" in files_line(ack) and ask.files[0][2] == shot[2]
    # a "bare" signature has no marker, so its logo stays too (the next test)
    assert ask.file_names == (["image.png", "image001.png"] if style == "bare" else ["image.png"])


def test_a_signature_logo_without_any_marker_is_kept_when_in_doubt(mail):
    """A pasted signature with the logo above the name and no sign-off, no signature block:
    nothing tells it from a picture, so it stays (the cost: one extra file)."""
    _, ask = request(mail, "Mohon siapkan data posisi Desember.", signature_style="bare")
    assert ask.file_names == ["image001.png"] and ask.files[0][2] == LOGO


@pytest.mark.parametrize("word", ["gambar", "screenshot", "image"])
def test_an_image_the_text_points_at_below_the_sign_off_is_kept(mail, word):
    """Outlook-style: sign-off, name, then a pasted picture the sender talks about."""
    text = f"Lihat {word} di bawah ini.\n\nTerima kasih,"
    _, ask = request(mail, text, signature_style="outlook")
    assert ask.file_names == ["image001.png"]


# --- signature logos that must be dropped -------------------------------------------------------


@pytest.mark.parametrize("entry", ENTRIES)
def test_a_gmail_signature_logo_is_not_a_file(mail, entry):
    ack, ask = request(mail, "Mohon siapkan data posisi Desember.", entry)
    assert files_line(ack) == "Files: none"
    assert ask.file_names == [] and "Files: -" in ask.text
    assert mail.task("G-0001").files == ""
    assert MENTIONED_ATTACHMENT_FLAG not in mail.task("G-0001").flags


def test_an_outlook_signature_logo_below_the_sign_off_is_not_a_file(mail):
    ack, ask = request(mail, "Mohon siapkan data posisi Desember.\n\nBest regards,",
                       signature_style="outlook")  # fmt: skip
    assert files_line(ack) == "Files: none" and ask.file_names == []


def test_a_logo_below_the_senders_name_is_not_a_file_even_without_a_sign_off(mail):
    """The Manager's own mails (G-0008): "Prompt: assign to …", then his name block, no
    "Regards"; the name line starts the signature."""
    ack, ask = request(mail, "Mohon siapkan data posisi Desember.", signature_style="outlook")
    assert files_line(ack) == "Files: none" and ask.file_names == []


def test_a_gmail_signature_logo_plus_an_attached_png_keeps_only_the_png(mail):
    """Both are called image001.png; the attached one is the file."""
    attached = png("image001.png", 9_000)
    _, ask = request(mail, "Please see the attached image.", files=[attached])
    assert ask.file_names == ["image001.png"]
    assert ask.files[0][2] == attached[2] != LOGO


# --- the same rule for review files and the Doer's replies --------------------------------------


def test_a_small_image_sent_for_review_is_the_review_file(mail):
    ask = accepted(mail)
    at(mail, DAY, 14, 0)
    shot = png("check.png", 6_000)
    sent = mail.reply(P, ask, "review G-0001\nThe screenshot is attached.", files=[shot])
    mail.run("backup")
    reply = mail.replies_to(sent)[-1].text  # typed with its ID: sent at once, the file named
    assert "(file: check.png)" in reply and "Reply YES" not in reply
    assert mail.task("G-0001").status == "In Review"
    review = mail.last(J, "review requested")
    assert review.file_names == ["check.png"] and review.files[0][2] == shot[2]


# --- getting the image to the Doer afterwards (G-0014) --------------------------------------------


def test_files_command_sends_the_original_image_even_when_the_files_cell_is_empty(mail):
    """After the fix, `files G-0001` re-reads the original email in the bot mailbox, so a task
    logged while the old rule dropped the image (an empty `Files` cell) still gets it."""
    from tests.e2e_world import set_cells

    image = png("Reference layout.png", 22_000)
    request(mail, "Please follow the layout in the reference image attached.", files=[image])
    set_cells(mail, "G-0001", {"Files": ""})  # as G-0014 was logged
    at(mail, DAY, 13, 0)
    asked = mail.send(P, "Files", "files G-0001")
    mail.run("backup")
    [answer] = mail.replies_to(asked)
    assert answer.text.startswith("Files for G-0001: Reference layout.png")
    assert answer.file_names == ["Reference layout.png"] and answer.files[0][2] == image[2]
    assert mail.task("G-0001").files == ""  # nothing in the Sheet changed
