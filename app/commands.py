"""Task commands (DESIGN section 19, v1.4): one parser for WhatsApp messages and email replies.

Pure: text in, `Command` out. A message is a command only when it matches a command fully, so a
forwarded request that happens to start with "review" or "cek" is still logged as a request:
verbs that act on a task need a task ID, unless the message replies to a message about one
task (`has_context`), and then only a short one-line message counts.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

CommandName = Literal[
    "progress", "review", "done", "files", "mine", "today", "week",
    "approve", "return", "all", "recurring", "pause", "resume", "assign",
    # v1.4 part 2 (DESIGN section 22)
    "blocked", "extension", "extension_ok", "extension_no", "snooze", "undo",
    "note",  # part C: information added to Notes
    "accept", "decline",  # section 23: the assignee answers a Manager's assignment
    "status",  # section 24: one task's state, read from the Sheet
    "submitted",  # section 28: how and when it was submitted to the requester
    "sheet_edit",  # section 29: the Manager's cell changes (JSON), applied on YES
]  # fmt: skip

_TASK_ID = re.compile(r"\bG-?(\d{1,5})\b", re.IGNORECASE)
_LISTS: dict[str, CommandName] = {
    "tugas": "mine", "tugas saya": "mine", "tasks": "mine", "my tasks": "mine", "my task": "mine",
    "today": "today", "hari ini": "today", "tugas hari ini": "today",
    "week": "week", "this week": "week", "minggu ini": "week", "tugas minggu ini": "week",
    "semua": "all", "all": "all", "all tasks": "all", "semua tugas": "all",
    "recurring": "recurring", "rutin": "recurring", "laporan rutin": "recurring",
}  # fmt: skip
_TASK_VERBS: dict[str, CommandName] = {
    "progress": "progress", "progres": "progress", "kemajuan": "progress", "update": "progress",
    "review": "review", "cek": "review", "periksa": "review", "kirim review": "review",
    "done": "done", "selesai": "done", "beres": "done", "finish": "done", "finished": "done",
    "files": "files", "file": "files", "berkas": "files", "lampiran": "files",
    "approve": "approve", "approved": "approve", "setuju": "approve", "setujui": "approve",
    "acc": "approve",
    "return": "return", "kembalikan": "return", "revisi": "return", "tolak": "return",
    # v1.4 part 2 (two-word verbs are matched before one-word ones)
    "blocked": "blocked", "block": "blocked", "stuck": "blocked", "terhambat": "blocked",
    "hambatan": "blocked",
    "extend": "extension", "extension": "extension", "perpanjang": "extension",
    "perpanjangan": "extension", "mundur": "extension", "minta perpanjangan": "extension",
    "approve extension": "extension_ok", "setuju perpanjangan": "extension_ok",
    "reject extension": "extension_no", "tolak perpanjangan": "extension_no",
    "snooze": "snooze", "tunda": "snooze", "ingatkan besok": "snooze", "besok aja": "snooze",
    "undo": "undo", "batalkan": "undo",
    "note": "note", "catatan": "note",
    "accept": "accept", "terima": "accept", "terima tugas": "accept",
    "decline": "decline", "tolak tugas": "decline",
    "submitted": "submitted", "submit": "submitted", "submited": "submitted",
    "sudah submit": "submitted",
    "sudah dikirim": "submitted", "dikirim": "submitted", "terkirim": "submitted",
    "sudah kirim": "submitted",
    "status": "status", "how is": "status", "how's": "status", "gimana": "status",
    "bagaimana": "status", "cek status": "status", "status tugas": "status",
}  # fmt: skip
_PERSON_VERBS: dict[str, CommandName] = {
    "pause": "pause", "jeda": "pause", "stop": "pause",
    "resume": "resume", "lanjut": "resume", "lanjutkan": "resume",
}  # fmt: skip
_ASSIGN = re.compile(
    r"^(?:assign|delegate|kasih(?:kan)?|tugaskan|serahkan)\s+"
    r"(?:(?P<id>G-?\d{1,5})\s+|(?:that|this|it|ini|itu)\s+)?"
    r"(?:to|ke|kepada)\s+(?P<name>.+?)\s*[.!]?$",
    re.IGNORECASE,
)
_ID_AND_NUMBER = re.compile(r"^(G-?\d{1,5})\s+(\d{1,3}(?:[.,]\d+)?)\s*%?$", re.IGNORECASE)
_PERCENT = re.compile(r"^(\d{1,3}(?:[.,]\d+)?)\s*%$")
_ME = frozenset({"me", "myself", "saya", "aku", "gue", "gw"})
_MAX_CONTEXT_CHARS = 200  # a reply without a task ID is a command only if it is this short


@dataclass(frozen=True)
class Command:
    name: CommandName
    task_id: str | None = None
    value: str = ""  # progress number, return notes, or the person named


_TEMPLATE_WORDS = frozenset(
    {
        "what to change",
        "what to fix",
        "reason",
        "how and when",
        "how",
        "notes",
        "note",
        "name",
        "new date",
        "date",
        "alasan",
        "cara dan waktu",
        "nama",
        "tanggal",
        "catatan",
    }
)  # fmt: skip  (the words older bot emails put in < >; copied as they are, they say nothing)


def unwrap(text: str) -> str:
    """ "<tolong update tanggalnya ke 2027>" → "tolong update tanggalnya ke 2027": people keep the
    brackets of the template they copied. The template's own words ("<reason>") are no answer:
    they come back empty, so the bot asks for the real one."""
    value = text.strip()
    if value.startswith("<"):
        value = value[1:]
    if value.endswith(">"):
        value = value[:-1]
    value = value.strip()
    if value.casefold() in _TEMPLATE_WORDS and text.strip() != value:
        return ""
    return value


def task_id_in(text: str) -> str | None:
    """The first task ID in `text`, as stored (G-0012); "g12" and "G-12" count too."""
    match = _TASK_ID.search(text or "")
    return f"G-{int(match.group(1)):04d}" if match else None


def task_ids_in(text: str) -> list[str]:
    """Every task ID in `text`, in order, without repeats."""
    found = (f"G-{int(m.group(1)):04d}" for m in _TASK_ID.finditer(text or ""))
    return list(dict.fromkeys(found))


def is_me(name: str) -> bool:
    return name.strip().casefold() in _ME


def _first_line(text: str) -> str:
    return next((line.strip() for line in (text or "").splitlines() if line.strip()), "")


_SUBMITTED_OPENERS = ("submitted", "submit", "submited", "dikirim", "terkirim")
_LEAD_IN = re.compile(
    r"^(?:(?:i|we|saya|kami)(?:'ve|'m| have| am)?|already|just|udah|sudah|telah|tadi|"
    r"ok(?:ay)?|siap|ya|yes)[\s,]+",
    re.I,
)


def _without_lead_in(line: str) -> str:
    """ "Already submitted via whatsapp" → "submitted via whatsapp": a few lead-in words are
    dropped, and only when a submission verb follows, so no other command changes."""
    core = line
    while _LEAD_IN.match(core):
        core = _LEAD_IN.sub("", core, count=1)
    first = core.split(" ", 1)[0].strip(",;:").casefold() if core else ""
    return core if core != line and first in _SUBMITTED_OPENERS else line


def parse_command(text: str, has_context: bool = False) -> Command | None:
    """The command in the first line of `text`, or None when it is not one."""
    line = _without_lead_in(_first_line(text))
    if not line:
        return None
    plain = re.sub(r"\s+", " ", line.casefold()).strip(" .!?")
    if plain in _LISTS:
        return Command(_LISTS[plain])

    assign = _ASSIGN.match(line)
    if assign:
        named = assign.group("id")
        if named is None and not has_context:
            return Command("assign", None, unwrap(assign.group("name")))  # "which task?"
        return Command("assign", task_id_in(named) if named else None, unwrap(assign.group("name")))

    pair = _ID_AND_NUMBER.match(line.strip(" .!"))  # "G-0012 70" (v1.4 part 2)
    if pair:
        return Command("progress", task_id_in(pair.group(1)), pair.group(2).replace(",", "."))
    percent = _PERCENT.match(line.strip(" .!"))  # "70%" in reply to a message about one task
    if percent and has_context:
        return Command("progress", None, percent.group(1).replace(",", "."))

    words = [w.strip(",;:") for w in plain.split(" ")]  # C16: "revisi, totalnya salah"
    for size in (2, 1):  # two-word verbs first ("kirim review")
        verb = " ".join(words[:size])
        rest_words = line.split()[size:]
        if verb in _PERSON_VERBS and rest_words:
            return Command(_PERSON_VERBS[verb], value=unwrap(" ".join(rest_words)))
        if verb not in _TASK_VERBS:
            continue
        name = _TASK_VERBS[verb]
        rest = " ".join(rest_words)
        found = task_id_in(rest_words[0]) if rest_words else None
        if found:
            rest = " ".join(rest_words[1:])
        elif name == "undo" and not rest:
            return Command("undo")  # the person's last change, on any task
        elif not has_context or len(line) > _MAX_CONTEXT_CHARS:
            return None
        rest = unwrap(rest)
        if name == "progress":
            number = re.fullmatch(r"(\d{1,3}(?:[.,]\d+)?)\s*%?", rest.strip())
            if not number:
                return None
            return Command("progress", found, number.group(1).replace(",", "."))
        bare_only = ("approve", "files", "done", "review", "accept", "status")
        if name in bare_only and rest and not found:
            return None  # "cek laporan ini dulu", "terima kasih": not bare commands
        if name == "accept" and rest.strip():
            return None  # "terima G-0012 kasih": accept is the ID alone
        return Command(name, found, rest)
    return None


def progress_fraction(value: str) -> float | None:
    """ "50" → 0.5; "0.5" → 0.5 (a decimal up to 1 is already a fraction); None if out of range."""
    try:
        number = float(value)
    except ValueError:
        return None
    fraction = number if ("." in value and number <= 1) else number / 100
    return fraction if 0 <= fraction <= 1 else None
