"""The Gmail API v1 `users()` resource in memory, at the MIME level (end-to-end harness).

Real RFC 822 bytes go in. `messages.get(format="full")` answers in the JSON shape Gmail uses
(payload tree, headers as written, text parts as base64url data, attachments by id), so the
production `GoogleGmailClient` and `parse_message` run unchanged on top of it.

Threading follows Gmail's rules for a mailbox:
- a received message joins a thread when its In-Reply-To or References name a message already
  in that thread AND its subject, without Re:/Fwd: prefixes, is the thread's subject;
- anything else (a new email, a reply whose subject was edited) starts a new thread;
- `messages.send` with a `threadId` joins that thread only if the subject matches; without one
  it starts a new thread. Gmail gives every sent message a Message-ID when it has none.

Only the calls the production client makes are implemented. Nothing here touches the network.
"""

from __future__ import annotations

import base64
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from email import message_from_bytes, policy
from email.header import decode_header, make_header
from email.message import Message
from email.utils import format_datetime, getaddresses
from typing import Any

from app import clock

SYSTEM_LABELS = ("INBOX", "UNREAD", "SENT", "DRAFT", "SPAM", "TRASH", "STARRED", "IMPORTANT")
_PREFIX = re.compile(r"^\s*(?:re|fwd?|fw|aw|tr|wg)\s*:\s*", re.IGNORECASE)


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii")


def decoded(value: str) -> str:
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def thread_subject(subject: str) -> str:
    """The subject Gmail threads on: no Re:/Fwd: prefixes, spaces collapsed, any case."""
    text = decoded(subject)
    while _PREFIX.match(text):
        text = _PREFIX.sub("", text, count=1)
    return " ".join(text.split()).casefold()


def _unfold(value: str) -> str:
    return re.sub(r"\r?\n[ \t]+", " ", str(value)).strip()


@dataclass
class Stored:
    id: str
    thread_id: str
    raw: bytes
    labels: set[str]
    internal_date: int  # ms since the epoch, as Gmail gives it
    parsed: Message = field(repr=False, default=None)  # type: ignore[assignment]

    def header(self, name: str) -> str:
        value = self.parsed.get(name)
        return _unfold(value) if value is not None else ""

    @property
    def subject(self) -> str:
        return decoded(self.header("Subject"))

    @property
    def message_id(self) -> str:
        return self.header("Message-ID")


class _Request:
    def __init__(self, run: Callable[[], Any]):
        self._run = run

    def execute(self) -> Any:
        return self._run()


class FakeGmailApi:
    """One mailbox (the bot's). `deliver` puts received mail in it; the production client reads
    it through `users()`."""

    def __init__(self, address: str = "grc-bot@example.com"):
        self.address = address
        self.messages: dict[str, Stored] = {}
        self.label_ids: dict[str, str] = {name: name for name in SYSTEM_LABELS}
        self._ids = 0
        self._threads = 0
        self.watched: list[str] = []
        self.fail_modify: set[str] = set()  # message ids whose next label change fails once
        self.fail_send = 0  # the next n sends fail (Gmail refuses or times out)

    # --- mailbox ------------------------------------------------------------------------------

    def _next_id(self) -> str:
        self._ids += 1
        return f"{0x18C0000000 + self._ids:x}"  # hex, like Gmail's ids

    def _new_thread(self) -> str:
        self._threads += 1
        return f"{0x19D0000000 + self._threads:x}"

    def _thread_of(self, parsed: Message) -> str | None:
        """The thread a received message joins under Gmail's rules, or None for a new one."""
        wanted = " ".join(
            _unfold(parsed.get(name, "")) for name in ("In-Reply-To", "References")
        ).split()
        subject = thread_subject(_unfold(parsed.get("Subject", "")))
        for stored in self.messages.values():
            if stored.message_id and stored.message_id in wanted:
                first = self.thread(stored.thread_id)[0]
                if thread_subject(first.header("Subject")) == subject:
                    return stored.thread_id
        return None

    def _store(self, raw: bytes, labels: Iterable[str], thread_id: str | None) -> Stored:
        parsed = message_from_bytes(raw, policy=policy.compat32)
        stored = Stored(
            id=self._next_id(),
            thread_id=thread_id or self._new_thread(),
            raw=raw,
            labels=set(labels),
            internal_date=int(clock.now().timestamp() * 1000) + self._ids,  # keeps the order
            parsed=parsed,
        )
        self.messages[stored.id] = stored
        return stored

    def deliver(self, raw: bytes, labels: Iterable[str] = ("INBOX", "UNREAD")) -> Stored:
        """Mail arriving in the bot mailbox, threaded as Gmail would."""
        parsed = message_from_bytes(raw, policy=policy.compat32)
        return self._store(raw, labels, self._thread_of(parsed))

    def thread(self, thread_id: str) -> list[Stored]:
        return [m for m in self.messages.values() if m.thread_id == thread_id]

    def labels_of(self, message_id: str) -> set[str]:
        names = {label_id: name for name, label_id in self.label_ids.items()}
        return {names.get(label, label) for label in self.messages[message_id].labels}

    def sent(self) -> list[Stored]:
        return [m for m in self.messages.values() if "SENT" in m.labels]

    # --- the API surface the production client uses -------------------------------------------

    def users(self) -> _Users:
        return _Users(self)

    def _send(self, body: dict[str, Any]) -> dict[str, str]:
        if self.fail_send:
            self.fail_send -= 1
            raise ConnectionError("send failed")
        raw = base64.urlsafe_b64decode(body["raw"] + "=" * (-len(body["raw"]) % 4))
        parsed = message_from_bytes(raw, policy=policy.compat32)
        if not parsed.get("Message-ID"):
            raw = f"Message-ID: <sent-{self._ids + 1}@mail.gmail.example>\r\n".encode() + raw
        if not parsed.get("Date"):
            raw = f"Date: {format_datetime(clock.now())}\r\n".encode() + raw
        thread_id = body.get("threadId")
        if thread_id and self.thread(thread_id):
            first = self.thread(thread_id)[0]
            if thread_subject(first.header("Subject")) != thread_subject(
                _unfold(parsed.get("Subject", ""))
            ):
                thread_id = None  # Gmail starts a new thread when the subject differs
        else:
            thread_id = None
        labels = {"SENT"}
        addresses = parsed.get_all("To", []) + parsed.get_all("Cc", [])
        recipients = [a.lower() for _, a in getaddresses(addresses)]
        if self.address in recipients:
            labels |= {"INBOX", "UNREAD"}
        stored = self._store(raw, labels, thread_id)
        return {"id": stored.id, "threadId": stored.thread_id, "labelIds": sorted(stored.labels)}

    def _list(
        self,
        labelIds: list[str] | None = None,
        q: str | None = None,
        maxResults: int = 100,
        **_: Any,
    ) -> dict[str, Any]:
        found = list(self.messages.values())
        if labelIds:
            found = [m for m in found if set(labelIds) <= m.labels]
        for term in re.findall(r'(\w+):(?:"([^"]*)"|(\S+))', q or ""):
            key, quoted, bare = term
            value = quoted or bare
            if key == "subject":
                found = [m for m in found if value.casefold() in m.subject.casefold()]
            elif key == "has" and value == "attachment":
                found = [m for m in found if _has_attachment(m.parsed)]
        found.sort(key=lambda m: m.internal_date, reverse=True)  # newest first, like Gmail
        items = [{"id": m.id, "threadId": m.thread_id} for m in found[:maxResults]]
        return {"messages": items} if items else {"resultSizeEstimate": 0}

    def _get(self, id: str, format: str = "full", **_: Any) -> dict[str, Any]:
        stored = self.messages[id]
        attachments: dict[str, bytes] = {}
        result = {
            "id": stored.id,
            "threadId": stored.thread_id,
            "labelIds": sorted(stored.labels),
            "internalDate": str(stored.internal_date),
            "sizeEstimate": len(stored.raw),
        }
        if format == "raw":
            result["raw"] = b64url(stored.raw)
        elif format in ("full", "metadata"):
            result["payload"] = _payload(stored.parsed, stored.id, "", attachments)
        self._attachments = getattr(self, "_attachments", {})
        self._attachments.update(attachments)
        return result

    def _modify(self, id: str, body: dict[str, Any]) -> dict[str, Any]:
        if id in self.fail_modify:
            self.fail_modify.discard(id)
            raise ConnectionError("label change failed")  # e.g. the instance stopped mid-run
        stored = self.messages[id]
        known = set(self.label_ids.values())
        for label in body.get("addLabelIds", []):
            if label not in known:
                raise KeyError(f"unknown label id {label}")
            stored.labels.add(label)
        for label in body.get("removeLabelIds", []):
            stored.labels.discard(label)
        return {"id": id, "labelIds": sorted(stored.labels)}


def _has_attachment(parsed: Message) -> bool:
    return any(part.get_filename() for part in parsed.walk() if not part.is_multipart())


def _payload(part: Message, message_id: str, part_id: str, attachments: dict[str, bytes]) -> dict:
    headers = [{"name": name, "value": _unfold(value)} for name, value in part.items()]
    node: dict[str, Any] = {
        "partId": part_id,
        "mimeType": part.get_content_type(),
        "filename": decoded(part.get_filename() or ""),
        "headers": headers,
    }
    if part.is_multipart():
        node["body"] = {"size": 0}
        node["parts"] = [
            _payload(child, message_id, f"{part_id}.{i}" if part_id else str(i), attachments)
            for i, child in enumerate(part.get_payload())
        ]
        return node
    data = part.get_payload(decode=True) or b""
    if node["filename"]:
        attachment_id = f"att-{message_id}-{part_id or '0'}"
        attachments[attachment_id] = data
        node["body"] = {"size": len(data), "attachmentId": attachment_id}
    else:
        node["body"] = {"size": len(data), "data": b64url(data)}
    return node


class _Users:
    def __init__(self, api: FakeGmailApi):
        self._api = api

    def getProfile(self, userId: str) -> _Request:
        return _Request(lambda: {"emailAddress": self._api.address})

    def labels(self) -> _Labels:
        return _Labels(self._api)

    def messages(self) -> _Messages:
        return _Messages(self._api)

    def threads(self) -> _Threads:
        return _Threads(self._api)

    def watch(self, userId: str, body: dict[str, Any]) -> _Request:
        self._api.watched.append(body["topicName"])
        expires = int(clock.now().timestamp() * 1000) + 7 * 24 * 3600 * 1000
        return _Request(lambda: {"historyId": "1", "expiration": str(expires)})


class _Labels:
    def __init__(self, api: FakeGmailApi):
        self._api = api

    def list(self, userId: str) -> _Request:
        return _Request(
            lambda: {"labels": [{"id": i, "name": n} for n, i in self._api.label_ids.items()]}
        )

    def create(self, userId: str, body: dict[str, Any]) -> _Request:
        def run() -> dict[str, str]:
            name = body["name"]
            if name not in self._api.label_ids:
                self._api.label_ids[name] = f"Label_{len(self._api.label_ids)}"
            return {"id": self._api.label_ids[name], "name": name}

        return _Request(run)


class _Messages:
    def __init__(self, api: FakeGmailApi):
        self._api = api

    def list(self, userId: str, **params: Any) -> _Request:
        return _Request(lambda: self._api._list(**params))

    def get(self, userId: str, id: str, format: str = "full") -> _Request:
        return _Request(lambda: self._api._get(id, format))

    def modify(self, userId: str, id: str, body: dict[str, Any]) -> _Request:
        return _Request(lambda: self._api._modify(id, body))

    def send(self, userId: str, body: dict[str, Any]) -> _Request:
        return _Request(lambda: self._api._send(body))

    def insert(self, userId: str, body: dict[str, Any]) -> _Request:
        def run() -> dict[str, str]:
            raw = base64.urlsafe_b64decode(body["raw"] + "=" * (-len(body["raw"]) % 4))
            stored = self._api._store(raw, body.get("labelIds", []), None)
            return {"id": stored.id, "threadId": stored.thread_id}

        return _Request(run)

    def attachments(self) -> _Attachments:
        return _Attachments(self._api)


class _Attachments:
    def __init__(self, api: FakeGmailApi):
        self._api = api

    def get(self, userId: str, messageId: str, id: str) -> _Request:
        def run() -> dict[str, Any]:
            if not hasattr(self._api, "_attachments") or id not in self._api._attachments:
                self._api._get(messageId)
            data = self._api._attachments[id]
            return {"size": len(data), "data": b64url(data)}

        return _Request(run)


class _Threads:
    def __init__(self, api: FakeGmailApi):
        self._api = api

    def get(self, userId: str, id: str, format: str = "minimal") -> _Request:
        def run() -> dict[str, Any]:
            messages = self._api.thread(id)
            if not messages:
                raise KeyError(f"no thread {id}")
            return {
                "id": id,
                "messages": [
                    {"id": m.id, "threadId": m.thread_id, "labelIds": sorted(m.labels)}
                    for m in messages
                ],
            }

        return _Request(run)
