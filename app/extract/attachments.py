"""Which images of an email are a signature logo and not a file (DESIGN section 33).

Pure: no network, no Google clients. When in doubt an image is a file and is kept: sending a
logo along is a nuisance, losing the sender's reference image loses the request (D15).

An image is dropped only when ALL of these hold:
  1. it is small (under `LOGO_MAX_BYTES`);
  2. it is inline: the email's HTML shows it (`<img src="cid:...">` with its Content-ID) and it
     was not sent as a regular attachment (Content-Disposition: attachment);
  3. every place the HTML shows it is in a signature or a quoted earlier message:
       - strong: inside Gmail's `gmail_signature`, Outlook's `Signature`, or a quoted reply;
       - weak: below a sign-off line ("Best regards,", "Terima kasih,", "--") or below the
         sender's own name line, within a few lines;
  4. for a weak place only: the sender's own text does not point at an image ("gambar",
     "screenshot", "image", "foto"). Attachment words ("see attached", "terlampir") do not
     rescue a logo: they point at the attached files, which are kept anyway, and rescuing it
     would hide a missing attachment behind the sender's logo.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import TYPE_CHECKING
from urllib.parse import unquote

from app.extract.clean import looks_forwarded

if TYPE_CHECKING:
    from app.models import Attachment

LOGO_MAX_BYTES = 30 * 1024
MENTIONED_ATTACHMENT_FLAG = "Mentioned attachment not found"

# Text after a sign-off line still belongs to the signature up to this many characters (name,
# title, phone, address); beyond it the image is probably not part of the signature.
_SIGNATURE_MAX_CHARS = 800

_MENTIONS_FILE = re.compile(
    r"\b(?:attach(?:ed|ment|ments|ing)?|enclosed|lampiran|terlampir|dilampirkan|melampirkan"
    r"|dilampirkan)\b",
    re.IGNORECASE,
)
_POINTS_AT_IMAGE = re.compile(
    r"\b(?:gambar|image|images|picture|pictures|screenshot|screenshots|foto|tangkapan\s+layar)\b",
    re.IGNORECASE,
)
# A confidentiality footer talks about "any attachment(s)" without attaching anything.
_DISCLAIMER = re.compile(
    r"confidential|disclaimer|intended\s+recipient|virus|rahasia|dilarang|penerima\s+yang\s+dituju",
    re.IGNORECASE,
)
_FILE_LINK = re.compile(
    r"https?://[^\s<>\"']*(?:drive\.google|docs\.google|sharepoint|onedrive|1drv\.ms|dropbox"
    r"|wetransfer|we\.tl)",
    re.IGNORECASE,
)
_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")

_SIGN_OFFS = frozenset(
    {
        "best regards", "kind regards", "warm regards", "with best regards", "regards",
        "best wishes", "best", "sincerely", "yours sincerely", "yours faithfully", "cheers",
        "thanks", "thank you", "many thanks", "thanks and regards", "thanks regards",
        "thanks & regards", "thx", "rgds", "salam", "salam hormat", "salam hangat",
        "hormat kami", "hormat saya", "terima kasih", "terimakasih", "makasih", "trims",
        "wassalam",
    }
)  # fmt: skip
_FORWARD_LINE = re.compile(
    r"forwarded message|original message|begin forwarded|pesan\s+(?:yang\s+)?(?:diteruskan|asli)",
    re.IGNORECASE,
)
_FORWARD_SUBJECT = re.compile(r"^\s*(?:fwd?|tr|forward)\s*:", re.IGNORECASE)

_VOID = frozenset({"br", "img", "hr", "meta", "link", "input", "col", "area", "base", "wbr",
                   "source", "param", "track", "embed"})  # fmt: skip
_BLOCK = frozenset({"p", "div", "tr", "li", "ul", "ol", "table", "h1", "h2", "h3", "h4", "h5",
                    "h6", "blockquote", "br", "hr", "pre", "section", "td"})  # fmt: skip
_QUOTE_CLASSES = ("gmail_quote", "yahoo_quoted", "protonmail_quote")
_SIGNATURE_CLASSES = ("gmail_signature", "moz-signature")


# --- text rules ---------------------------------------------------------------------------------


def _sentences(text: str) -> list[str]:
    return [part.strip() for part in _SENTENCE.split(text or "") if part.strip()]


def _says(pattern: re.Pattern[str], text: str) -> bool:
    return any(
        pattern.search(sentence) and not _DISCLAIMER.search(sentence)
        for sentence in _sentences(text)
    )


def mentions_attachment(text: str) -> bool:
    """The text says something is attached ("see attached", "terlampir", "lampiran"): not a
    confidentiality footer, and not when the text links to a shared file instead."""
    return _says(_MENTIONS_FILE, text) and not _FILE_LINK.search(text or "")


def points_at_image(text: str) -> bool:
    return _says(_POINTS_AT_IMAGE, text)


def _words(text: str) -> list[str]:
    return re.sub(r"[^\w\s]", " ", (text or "").lower()).split()


def _is_sign_off(line: str, sender_name: str = "") -> bool:
    """A sign-off ("Best regards,", "Terima kasih", "--"), or the sender's own name on a line of
    its own: the signature block starts there, even when the sender typed no sign-off."""
    if line.strip() == "--":
        return True
    normal = re.sub(r"[^\w\s&]", "", line.lower()).strip()
    if normal in _SIGN_OFFS and len(line) <= 40:
        return True
    name = _words(sender_name)
    said = _words(line)
    return len(name) >= 2 and set(name) <= set(said) and len(said) <= len(name) + 3


# --- the HTML ------------------------------------------------------------------------------------


def _cid(value: str) -> str:
    return unquote((value or "").strip().strip("<>")).strip().lower()


class _Scan(HTMLParser):
    """Walks the HTML in order and notes, for each `cid:` image, where it sits."""

    def __init__(self, forwarded: bool, sender_name: str) -> None:
        super().__init__(convert_charrefs=True)
        self.forwarded = forwarded
        self.sender_name = sender_name
        # cid -> where the HTML shows it: 0 in the text, 1 weak signature, 2 signature or quote
        self.places: dict[str, list[int]] = {}
        self.own_text: list[str] = []  # the sender's own words, above any sign-off
        self._stack: list[tuple[str, bool, bool]] = []  # tag, opened a signature, opened a quote
        self._signature = 0
        self._quote = 0
        self._tail_quote = False  # Outlook: everything after the reply header is the quote
        self._line = ""
        self._signed_off = False
        self._since_sign_off = 0

    # structure
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {name: value or "" for name, value in attrs}
        if tag in _BLOCK:
            self._end_line()
        if tag == "img":
            self._image(attributes.get("src", ""))
            return
        if tag in _VOID:
            return
        classes = attributes.get("class", "").lower().split()
        element_id = attributes.get("id", "").lower()
        signature = (
            any(c in classes for c in _SIGNATURE_CLASSES)
            or attributes.get("data-smartmail", "").lower() == "gmail_signature"
            or element_id.endswith("signature")
        )
        quote = tag == "blockquote" or any(c in classes for c in _QUOTE_CLASSES)
        if element_id == "divrplyfwdmsg":
            self._tail_quote = True
        self._stack.append((tag, signature, quote))
        self._signature += signature
        self._quote += quote

    def handle_endtag(self, tag: str) -> None:
        if tag in _VOID:
            return
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index][0] == tag:
                for _, signature, quote in self._stack[index:]:
                    self._signature -= signature
                    self._quote -= quote
                del self._stack[index:]
                break
        if tag in _BLOCK:
            self._end_line()

    def handle_data(self, data: str) -> None:
        self._line += data

    def close(self) -> None:
        super().close()
        self._end_line()

    # what a line and an image mean
    def _quoted(self) -> bool:
        return (self._quote > 0 or self._tail_quote) and not self.forwarded

    def _end_line(self) -> None:
        line = " ".join(self._line.split())
        self._line = ""
        if not line or self._quoted():
            return
        if _FORWARD_LINE.search(line) and len(line) <= 100:
            self._signed_off, self._since_sign_off = False, 0  # a new message begins
        if self._signature:
            return
        if _is_sign_off(line, self.sender_name):
            self._signed_off, self._since_sign_off = True, 0
        elif self._signed_off:
            self._since_sign_off += len(line)
        else:
            self.own_text.append(line)

    def _image(self, source: str) -> None:
        self._end_line()
        if not source.lower().startswith("cid:"):
            return
        if self._signature > 0 or self._quoted():
            place = 2
        elif self._signed_off and self._since_sign_off <= _SIGNATURE_MAX_CHARS:
            place = 1
        else:
            place = 0
        self.places.setdefault(_cid(source[4:]), []).append(place)


def signature_logos(
    attachments: list[Attachment],
    html: str,
    subject: str = "",
    text: str = "",
    sender_name: str = "",
) -> list[Attachment]:
    """The attachments that are a signature logo (see the module docstring); [] when in doubt."""
    if not html or not any(a.mime.startswith("image/") for a in attachments):
        return []
    forwarded = bool(_FORWARD_SUBJECT.match(subject or "")) or looks_forwarded(text)
    scan = _Scan(forwarded, sender_name)
    try:
        scan.feed(html)
        scan.close()
    except Exception:  # malformed HTML: keep every image
        return []
    rescued = points_at_image("\n".join(scan.own_text))
    logos = []
    for attachment in attachments:
        if (
            attachment.mime.startswith("image/")
            and attachment.size < LOGO_MAX_BYTES
            and attachment.content_id
            and not attachment.disposition.startswith("attachment")
        ):
            lowest = min(scan.places.get(_cid(attachment.content_id)) or [0])  # 0: not in the HTML
            if lowest == 2 or (lowest == 1 and not rescued):
                logos.append(attachment)
    return logos
