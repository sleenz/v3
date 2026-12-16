"""The signature-logo rule (app/extract/attachments.py, DESIGN section 33), without any email.

An image is dropped only when it is small, inline, shown by the HTML, and only in a signature
or a quoted earlier message. Everything else is kept: when in doubt, keep.
"""

from __future__ import annotations

import pytest

from app.extract.attachments import LOGO_MAX_BYTES, mentions_attachment, signature_logos
from app.models import Attachment


def image(cid: str = "logo1", *, size: int = 5_000, disposition: str = "inline", mime="image/png"):
    return Attachment(filename="image001.png", mime=mime, data=b"x" * size, content_id=cid,
                      disposition=disposition)  # fmt: skip


def dropped(html: str, *attachments: Attachment, **kwargs) -> bool:
    found = signature_logos(list(attachments), html, **kwargs)
    return found == list(attachments)


GMAIL_SIGNATURE = (
    '<div dir="ltr">Please prepare the report.<br>'
    '<div class="gmail_signature" data-smartmail="gmail_signature"><div dir="ltr">'
    '<img src="cid:logo1"><br>Dicki A. Ghaniy<br>Group Head</div></div></div>'
)


# --- what is dropped ----------------------------------------------------------------------------


def test_a_small_inline_logo_in_gmails_signature_block_is_dropped():
    assert dropped(GMAIL_SIGNATURE, image())


def test_outlooks_signature_block_and_a_content_id_with_angle_brackets_and_case():
    html = '<p>Hi</p><div id="Signature"><img src="cid:Image001.PNG@01DC.AB"></div>'
    assert dropped(html, image("<image001.png@01dc.ab>"))


@pytest.mark.parametrize("sign_off", ["Best regards,", "Terima kasih,", "Thanks", "Salam", "--"])
def test_a_logo_below_a_sign_off_line_is_dropped(sign_off):
    html = f"<p>Please prepare the report.</p><p>{sign_off}</p><p>Dicki<br>Group Head</p>" \
           '<p><img src="cid:logo1"></p>'  # fmt: skip
    assert dropped(html, image())


def test_a_logo_below_the_senders_own_name_is_dropped_even_without_a_sign_off():
    html = '<p>Prompt: assign to Cindy</p><p>Dicki A. Ghaniy<br>Group Head</p><img src="cid:logo1">'
    assert dropped(html, image(), sender_name="Dicki A. Ghaniy")
    assert not dropped(html, image())  # no name to go by: in doubt, kept
    assert not dropped(html, image(), sender_name="Someone Else")


def test_a_logo_in_a_quoted_earlier_message_is_dropped():
    html = (
        "<p>Noted.</p>"
        '<div class="gmail_quote"><blockquote class="gmail_quote"><p>Original</p>'
        '<img src="cid:logo1"></blockquote></div>'
    )
    assert dropped(html, image(), subject="Re: Data request")
    outlook = '<p>Noted.</p><blockquote><img src="cid:logo1"></blockquote>'
    assert dropped(outlook, image())


def test_only_a_sign_off_inside_a_forward_counts_inside_it():
    forwarded = (
        "<p>Prompt: assign to Cindy</p>"
        '<div class="gmail_quote"><p>---------- Forwarded message ---------</p>'
        '<p>Please see the diagram.</p><img src="cid:logo1"><p>Best regards,</p><p>X</p></div>'
    )
    # the picture sits in the forwarded request's text, above its sign-off: kept
    assert not dropped(forwarded, image(), subject="Fwd: Data request")
    below = forwarded.replace(
        '<img src="cid:logo1"><p>Best regards,</p><p>X</p>',
        '<p>Best regards,</p><p>X</p><img src="cid:logo1">',
    )
    assert dropped(below, image(), subject="Fwd: Data request")


def test_a_sign_off_above_a_forward_does_not_carry_into_the_forwarded_text():
    html = (
        "<p>Thanks,</p>"
        '<div class="gmail_quote"><p>---------- Forwarded message ---------</p>'
        '<p>Here is the screen:</p><img src="cid:logo1"></div>'
    )
    assert not dropped(html, image(), subject="Fwd: Report")


# --- what is kept: when in doubt ----------------------------------------------------------------


def test_the_size_limit_is_30_kb():
    assert dropped(GMAIL_SIGNATURE, image(size=LOGO_MAX_BYTES - 1))
    assert not dropped(GMAIL_SIGNATURE, image(size=LOGO_MAX_BYTES))


def test_a_regular_attachment_is_kept_whatever_its_name_size_or_content_id():
    # Gmail gives every attachment a Content-ID (<f_...>); the HTML never shows it
    attachment = image("f_abc123", disposition="attachment")
    assert not dropped(GMAIL_SIGNATURE, attachment)
    # even a Content-ID the HTML does show: sent as an attachment, so a file
    assert not dropped(GMAIL_SIGNATURE, image("logo1", disposition="attachment"))


@pytest.mark.parametrize("cid", ["", "other"])
def test_an_image_the_html_does_not_show_is_kept(cid):
    assert not dropped(GMAIL_SIGNATURE, image(cid))


def test_a_non_image_with_a_content_id_is_kept():
    assert not dropped(GMAIL_SIGNATURE, image(mime="application/pdf"))


def test_a_screenshot_pasted_into_the_text_is_kept_even_when_small():
    html = '<div>Look at this:<br><img src="cid:logo1"><br>Best regards,<br>Dicki</div>'
    assert not dropped(html, image(size=2_000))


def test_an_image_shown_twice_is_kept_when_one_place_is_the_text():
    html = '<p>See <img src="cid:logo1"></p><p>Best regards,</p><img src="cid:logo1">'
    assert not dropped(html, image())


@pytest.mark.parametrize("word", ["gambar", "screenshot", "image", "foto", "picture"])
def test_text_that_points_at_an_image_rescues_one_that_only_sits_below_a_sign_off(word):
    html = f'<p>Lihat {word} di bawah.</p><p>Terima kasih,</p><img src="cid:logo1">'
    assert not dropped(html, image())


def test_an_explicit_signature_block_is_a_logo_whatever_the_text_says():
    """ "See attached" points at the attached files, not at the sender's logo: dropping the
    logo is what lets "Mentioned attachment not found" fire when the file is missing."""
    html = GMAIL_SIGNATURE.replace("Please prepare the report.", "See attached image, screenshot.")
    assert dropped(html, image())
    below = '<p>Please see the attached.</p><p>Thanks,</p><img src="cid:logo1">'
    assert dropped(below, image())


def test_no_html_and_broken_html_keep_everything():
    assert signature_logos([image()], "") == []
    assert signature_logos([image()], "<div><img src='cid:logo1'") == []
    assert signature_logos([], GMAIL_SIGNATURE) == []


# --- the text mentions an attachment ------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["Please see the attached template.", "Format terlampir ya.", "Lihat lampiran.",
     "I have attached the file", "Dokumen dilampirkan untuk review", "Enclosed is the form."],
)  # fmt: skip
def test_text_that_mentions_an_attachment(text):
    assert mentions_attachment(text)


@pytest.mark.parametrize(
    "text",
    [
        "Mohon kirim data posisi Desember.",
        "Any person receiving this email and any attachment(s) contained, shall treat the "
        "information as confidential.",
        "Template terlampir: https://drive.google.com/file/d/abc/view",
        "See the attached: https://company.sharepoint.com/sites/grc/file.xlsx",
        "",
    ],
)
def test_text_that_does_not(text):
    assert not mentions_attachment(text)
