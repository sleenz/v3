"""AI extraction behind one interface (DESIGN section 6).

The AI only suggests a title, summary, deliverables, deadline and catalog ID. It never picks the
assignee. `run_ai` adds the guardrails (timeout, one retry, quote check, catalog check) so every
provider gets them, and it never raises: on any failure the pipeline continues on rules.

(v1.2, section 16 item 11) PDF attachments of an email are sent to the AI as they are, next to
the masked text, so it can read the classification, deadline and deliverables from them. PDF
contents are not masked.

Logs carry provider, model, prompt version, latency and success only — never message text.
"""

from __future__ import annotations

import base64
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ValidationError, field_validator

from app.models import DEFAULT_AI_MODEL, AIResult, Attachment, CatalogEntry

logger = logging.getLogger("grc.ai")

PROMPT_PATH = Path(__file__).resolve().parents[2] / "prompts" / "extract_v3.md"
PROMPT_VERSION = "extract_v3"
MAX_INPUT_CHARS = 8_000
TIMEOUT_SECONDS = 20.0
# Reading PDFs takes longer than reading text; the Gmail run's time budget (gmail.py) allows it.
PDF_TIMEOUT_SECONDS = 60.0
MAX_PDFS = 3
# Total per request. The PDFs travel inline as base64 (a third larger), within the API's limit.
MAX_PDF_BYTES = 10 * 1024 * 1024
AI_UNAVAILABLE_FLAG = "AI unavailable"
PDF_DEADLINE_FLAG = "Deadline from attachment - check"
PDFS_SKIPPED_FLAG = "Some PDFs not read by AI (more than 3 files or 10 MB)"

# Four threads: a call that times out stops at its HTTP timeout (GeminiProvider), and until then
# it holds one thread; the next calls must still find a free one (follow-up 4).
_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ai")


class NotConfigured(Exception):
    """The provider cannot be used: no API key, or Vertex mode without project and region."""


class AIProvider(Protocol):
    name: str
    model: str

    def extract(
        self,
        masked_text: str,
        catalog: list[CatalogEntry],
        attachment_names: list[str],
        documents: Sequence[Attachment] = (),
    ) -> AIResult | None: ...

    def read_prompt(self, prompt_text: str, today: date) -> PromptReading | None:
        """Owner, reviewer and deadline from the sender's PROMPT line (DESIGN section 21)."""
        ...

    def read_reply(self, prompt: str) -> Any:
        """A typed reply read with `prompts/reply_v2.md` (section 22): a ReplyReading."""
        ...

    def read_edit(self, prompt: str) -> Any:
        """A Manager's sheet edit read with `prompts/edit_v1.md` (section 29): an EditReading."""
        ...


def is_pdf(attachment: Attachment) -> bool:
    return attachment.mime == "application/pdf" or attachment.filename.lower().endswith(".pdf")


def pdf_documents(attachments: Sequence[Attachment]) -> tuple[list[Attachment], bool]:
    """The PDFs the AI may read, in message order, within MAX_PDFS and MAX_PDF_BYTES; and
    whether any PDF was left out. Attachments without bytes (names only) are not PDFs to read."""
    picked: list[Attachment] = []
    total = 0
    skipped = False
    for attachment in attachments:
        if not attachment.data or not is_pdf(attachment):
            continue
        if len(picked) >= MAX_PDFS or total + attachment.size > MAX_PDF_BYTES:
            skipped = True
            continue
        picked.append(attachment)
        total += attachment.size
    return picked, skipped


# --- Prompt ------------------------------------------------------------------------------------


def catalog_lines(catalog: list[CatalogEntry]) -> str:
    """`ID — report type` per non-ADHOC catalog row (the only IDs the AI may return)."""
    return "\n".join(
        f"{entry.catalog_id} — {entry.report_type}" for entry in catalog if not entry.is_adhoc
    )


def build_prompt(
    masked_text: str,
    catalog: list[CatalogEntry],
    attachment_names: list[str],
    documents: Sequence[Attachment] = (),
) -> str:
    template = PROMPT_PATH.read_text(encoding="utf-8")
    sent = {document.filename for document in documents}
    attachments = (
        "\n".join(
            f"- {name} (attached in full)" if name in sent else f"- {name} (name only)"
            for name in attachment_names
        )
        or "(none)"
    )
    return (
        template.replace("{{catalog}}", catalog_lines(catalog))
        .replace("{{attachments}}", attachments)
        .replace("{{text}}", masked_text[:MAX_INPUT_CHARS])
    )


def _inline_refs(schema: dict[str, Any]) -> dict[str, Any]:
    """Replace `$ref`s with their `$defs`, so the API sees one self-contained schema."""
    defs = schema.get("$defs", {})

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                return walk(defs[node["$ref"].rsplit("/", 1)[-1]])
            return {key: walk(value) for key, value in node.items() if key != "$defs"}
        if isinstance(node, list):
            return [walk(item) for item in node]
        return node

    return walk(schema)


# The answer's JSON Schema, derived from AIResult (DESIGN section 6). The API does not enforce
# maxLength, so AIResult's validators trim; model_validate_json checks everything else.
RESPONSE_SCHEMA: dict[str, Any] = _inline_refs(AIResult.model_json_schema())


# --- Providers ---------------------------------------------------------------------------------


class NullProvider:
    """`AI provider = Off`."""

    name = "Off"
    model = ""

    def extract(
        self,
        masked_text: str,
        catalog: list[CatalogEntry],
        attachment_names: list[str],
        documents: Sequence[Attachment] = (),
    ) -> AIResult | None:
        return None

    def read_prompt(self, prompt_text: str, today: date) -> PromptReading | None:
        return None

    def read_reply(self, prompt: str) -> Any:
        return None

    def read_edit(self, prompt: str) -> Any:
        return None


def _reply_timeout() -> float:
    from app.extract.reply import TIMEOUT_SECONDS as REPLY_TIMEOUT

    return REPLY_TIMEOUT


def _edit_timeout() -> float:
    from app.sheet_edit import TIMEOUT_SECONDS as EDIT_TIMEOUT

    return EDIT_TIMEOUT


class GeminiProvider:
    """Gemini through the google-genai SDK (2.33): API-key mode or Vertex mode (DESIGN D6).

    Uses the SDK's documented structured-output call, `client.interactions.create(...,
    response_format={"type": "text", "mime_type": "application/json", "schema": ...})`, and
    reads `interaction.output_text`. The SDK's own retries are switched off: `run_ai` owns the
    timeout-and-one-retry policy, and each kind of call gets a client whose HTTP timeout equals
    its own limit. Requests are not stored on Google's side (`store=False`).
    """

    def __init__(
        self,
        mode: Literal["api_key", "vertex"],
        model: str,
        *,
        api_key: Callable[[], str] | None = None,
        project: str = "",
        region: str = "",
        client_factory: Callable[[], Any] | None = None,
    ):
        self.mode = mode
        self.name = "Gemini API key" if mode == "api_key" else "Vertex"
        self.model = model or DEFAULT_AI_MODEL
        self._api_key = api_key
        self._project = project
        self._region = region
        self._client_factory = client_factory
        self._clients: dict[float, Any] = {}
        self._lock = threading.Lock()

    def _get_client(self, timeout: float) -> Any:
        """A client whose HTTP timeout equals the caller's timeout for this kind of call, so a
        call that times out stops instead of holding one of the AI threads (follow-up 4)."""
        with self._lock:
            if timeout not in self._clients:
                self._clients[timeout] = (
                    self._client_factory() if self._client_factory else self._build_client(timeout)
                )
            return self._clients[timeout]

    def _build_client(self, timeout: float) -> Any:
        from google import genai
        from google.genai import types

        http_options = types.HttpOptions(
            timeout=int(timeout * 1000),  # milliseconds, equal to the caller's timeout
            retry_options=types.HttpRetryOptions(attempts=1),
        )
        if self.mode == "vertex":
            if not self._project or not self._region:
                raise NotConfigured("Vertex mode needs GCP_PROJECT and Config 'AI region'")
            return genai.Client(
                vertexai=True,
                project=self._project,
                location=self._region,
                http_options=http_options,
            )
        key = self._api_key() if self._api_key else ""
        if not key:
            raise NotConfigured("no Gemini API key")
        return genai.Client(api_key=key, http_options=http_options)

    def extract(
        self,
        masked_text: str,
        catalog: list[CatalogEntry],
        attachment_names: list[str],
        documents: Sequence[Attachment] = (),
    ) -> AIResult | None:
        prompt = build_prompt(masked_text, catalog, attachment_names, documents)
        content: str | list[dict[str, str]] = prompt
        if documents:
            content = [
                {"type": "text", "text": prompt},
                *(
                    {
                        "type": "document",
                        "mime_type": "application/pdf",
                        "data": base64.b64encode(document.data).decode("ascii"),
                    }
                    for document in documents
                ),
            ]
        limit = PDF_TIMEOUT_SECONDS if documents else TIMEOUT_SECONDS
        interaction = self._get_client(limit).interactions.create(
            model=self.model,
            input=content,
            response_format={
                "type": "text",
                "mime_type": "application/json",
                "schema": RESPONSE_SCHEMA,
            },
            generation_config={"temperature": 0},
            store=False,
        )
        text = getattr(interaction, "output_text", None)
        if not text:
            return None
        return AIResult.model_validate_json(text)

    def read_prompt(self, prompt_text: str, today: date) -> PromptReading | None:
        """Only the sender's PROMPT line goes in: no request text, no PDF (DESIGN section 21)."""
        interaction = self._get_client(TIMEOUT_SECONDS).interactions.create(
            model=self.model,
            input=prompt_reading_prompt(prompt_text, today),
            response_format={
                "type": "text",
                "mime_type": "application/json",
                "schema": PROMPT_READING_SCHEMA,
            },
            generation_config={"temperature": 0},
            store=False,
        )
        text = getattr(interaction, "output_text", None)
        if not text:
            return None
        return PromptReading.model_validate_json(text)

    def read_reply(self, prompt: str) -> Any:
        """A typed reply (section 22): only the masked message, the person's open tasks and
        today's date go in; strict JSON comes back."""
        from app.extract.reply import REPLY_SCHEMA, ReplyReading

        interaction = self._get_client(_reply_timeout()).interactions.create(
            model=self.model,
            input=prompt,
            response_format={
                "type": "text",
                "mime_type": "application/json",
                "schema": REPLY_SCHEMA,
            },
            generation_config={"temperature": 0},
            store=False,
        )
        text = getattr(interaction, "output_text", None)
        if not text:
            return None
        return ReplyReading.model_validate_json(text)

    def read_edit(self, prompt: str) -> Any:
        """A Manager's sheet edit (section 29): the masked message, the sheet's column and row
        names and today's date go in; strict JSON comes back."""
        from app.sheet_edit import EDIT_SCHEMA, EditReading

        interaction = self._get_client(_edit_timeout()).interactions.create(
            model=self.model,
            input=prompt,
            response_format={
                "type": "text",
                "mime_type": "application/json",
                "schema": EDIT_SCHEMA,
            },
            generation_config={"temperature": 0},
            store=False,
        )
        text = getattr(interaction, "output_text", None)
        return EditReading.model_validate_json(text) if text else None


# --- Reading the sender's PROMPT line (DESIGN section 21) --------------------------------------

PROMPT_READING_INSTRUCTIONS = """\
A member of a GRC team typed the instruction below to a task tracker. Read it and return:
- owner: the person they want to do the task, copied exactly as written (keep any typo), or null;
- reviewer: the person who should review the work, copied exactly as written, or null;
- deadline: the date the work is due as YYYY-MM-DD, or null if no deadline is given.
Today is {today}. Work out relative deadlines from today:
- "N days from now", "in N days", "N hari lagi": today plus N calendar days; if that is a
  Saturday or Sunday, use the Friday before.
- "tomorrow" / "besok": the next day (a weekend day moves to the Friday before).
- "this friday" / "jumat ini": the coming Friday, today included. "friday" alone: the next
  Friday after today. "next friday" / "jumat depan" / "friday next week": the Friday of next
  week (the week starts on Monday).
- A date written out (20 Nov, 20/11/2026): that date, day first.
Never invent a name or a date. The instruction may mix English and Indonesian.

Instruction: {text}"""
PROMPT_READING_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "owner": {"type": ["string", "null"]},
        "reviewer": {"type": ["string", "null"]},
        "deadline": {"type": ["string", "null"], "description": "YYYY-MM-DD"},
    },
    "required": ["owner", "reviewer", "deadline"],
}
MAX_PROMPT_CHARS = 1000


class PromptReading(BaseModel):
    owner: str | None = None
    reviewer: str | None = None
    deadline: date | None = None

    @field_validator("owner", "reviewer", mode="before")
    @classmethod
    def _blank(cls, value: object) -> object:
        return value.strip() or None if isinstance(value, str) else value

    @field_validator("deadline", mode="before")
    @classmethod
    def _date_or_none(cls, value: object) -> object:
        if isinstance(value, str):
            try:
                return date.fromisoformat(value.strip())
            except ValueError:
                return None
        return value


def prompt_reading_prompt(prompt_text: str, today: date) -> str:
    return PROMPT_READING_INSTRUCTIONS.format(
        today=f"{today:%A %Y-%m-%d}", text=prompt_text[:MAX_PROMPT_CHARS]
    )


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", text.casefold()).strip()


def read_prompt(
    provider: AIProvider, prompt_text: str, today: date, timeout: float = TIMEOUT_SECONDS
) -> PromptReading | None:
    """What the AI reads in the PROMPT line, or None (no AI, or the call failed). Names not
    written in the line are dropped, and so is a deadline in the past or over a year away:
    the AI reads, it never invents. Never raises; logs no text."""
    reader = getattr(provider, "read_prompt", None)
    if isinstance(provider, NullProvider) or reader is None:
        return None
    started = time.monotonic()
    error_type = ""
    reading: PromptReading | None = None
    try:
        reading = _executor.submit(reader, prompt_text[:MAX_PROMPT_CHARS], today).result(
            timeout=timeout
        )
    except NotConfigured:
        error_type = "NotConfigured"
    except FutureTimeout:
        error_type = "Timeout"
    except ValidationError:
        error_type = "InvalidResponse"
    except Exception as error:  # any SDK/network error: the rules read the PROMPT instead
        error_type = type(error).__name__
    dropped = 0
    if reading is not None:
        line = _plain(prompt_text)
        updates: dict[str, Any] = {}
        for field_name in ("owner", "reviewer"):
            name = getattr(reading, field_name)
            if name and _plain(name) not in line:
                updates[field_name] = None
                dropped += 1
        due = reading.deadline
        if due is not None and not (today <= due <= today + timedelta(days=366)):
            updates["deadline"] = None
            dropped += 1
        reading = reading.model_copy(update=updates)
    logger.info(
        "ai_prompt_call",
        extra={
            "provider": provider.name,
            "model": provider.model,
            "latency_ms": round((time.monotonic() - started) * 1000),
            "success": reading is not None,
            "error_type": error_type,
            "dropped": dropped,
        },
    )
    return reading


def gemini_api_key(secret_name: str, project: str) -> Callable[[], str]:
    """Key loader for scripts: GEMINI_API_KEY (local .env) first, else Secret Manager by name.
    The service itself gets the key from its settings. Never logged."""

    def load() -> str:
        local = os.environ.get("GEMINI_API_KEY", "").strip()
        if local:
            return local
        if not secret_name:
            raise NotConfigured("GEMINI_KEY_SECRET is not set")
        from app.settings import read_secret

        return read_secret(secret_name, project).strip()

    return load


def provider_from_config(
    provider: str, model: str, region: str, project: str, api_key: str = ""
) -> AIProvider:
    """Config `AI provider` → provider. Switching mode is a Config change, not a code change.
    `api_key` is GEMINI_API_KEY from the settings (injected from Secret Manager on Cloud Run)."""
    if provider == "Gemini API key":
        return GeminiProvider("api_key", model, api_key=lambda: api_key)
    if provider == "Vertex":
        return GeminiProvider("vertex", model, project=project, region=region)
    return NullProvider()


# --- Guardrails --------------------------------------------------------------------------------


@dataclass
class AIOutcome:
    result: AIResult | None
    flags: list[str] = field(default_factory=list)
    error: str = ""  # the last failure ("Timeout", "ClientError 404", "EmptyAnswer"): C5 alert


def _normalise_quote(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("*", "")).strip().casefold()


def quote_in_text(quote: str | None, text: str) -> bool:
    """The quote check ignores whitespace, line breaks, `*` emphasis and case, so a deadline that
    wraps over two lines in the email still counts as word-for-word."""
    return bool((quote or "").strip()) and _normalise_quote(quote or "") in _normalise_quote(text)


def apply_guardrails(
    result: AIResult,
    original_text: str,
    catalog: list[CatalogEntry],
    documents_sent: bool = False,
) -> AIResult:
    """Drop a deadline whose quote is not in the original text; unknown catalog IDs → NONE.

    When PDFs were sent, a quote that is not in the email may come from a PDF, which the service
    cannot search: the deadline is kept if it has a quote, and `run_ai` flags it for a check.
    """
    updates: dict[str, Any] = {}
    quote = result.deadline_quote or ""
    in_email = quote_in_text(quote, original_text)
    if result.deadline is not None and not in_email and not (documents_sent and quote.strip()):
        updates["deadline"] = None
    known = {entry.catalog_id for entry in catalog if not entry.is_adhoc}
    if result.catalog_id not in known:
        updates["catalog_id"] = "NONE"
    return result.model_copy(update=updates) if updates else result


def _status_code(error: Exception) -> int:
    for attribute in ("status_code", "code"):
        value = getattr(error, attribute, None)
        if isinstance(value, int):
            return value
    return 0


def _permanent(status: int) -> bool:
    """4xx (bad key, location not supported, bad request) will not succeed on a retry."""
    return 400 <= status < 500 and status not in (408, 429)


def run_ai(
    provider: AIProvider,
    masked_text: str,
    original_text: str,
    catalog: list[CatalogEntry],
    attachment_names: list[str],
    timeout: float | None = None,
    tries: int = 2,
    documents: Sequence[Attachment] = (),
) -> AIOutcome:
    """Call the provider with a timeout and one retry; never raises."""
    if isinstance(provider, NullProvider):
        return AIOutcome(None)
    if timeout is None:
        timeout = PDF_TIMEOUT_SECONDS if documents else TIMEOUT_SECONDS
    for attempt in range(1, tries + 1):
        started = time.monotonic()
        error_type = ""
        status = 0
        result: AIResult | None = None
        try:
            future = _executor.submit(
                provider.extract,
                masked_text[:MAX_INPUT_CHARS],
                catalog,
                attachment_names,
                documents,
            )
            result = future.result(timeout=timeout)
        except NotConfigured:
            error_type = "NotConfigured"
        except FutureTimeout:
            error_type = "Timeout"
        except ValidationError:
            error_type = "InvalidResponse"
        except Exception as error:  # any SDK/network error: the pipeline carries on with rules
            error_type = type(error).__name__
            status = _status_code(error)
        latency_ms = round((time.monotonic() - started) * 1000)
        success = result is not None
        logger.info(
            "ai_call",
            extra={
                "provider": provider.name,
                "model": provider.model,
                "prompt_version": PROMPT_VERSION,
                "latency_ms": latency_ms,
                "success": success,
                "attempt": attempt,
                "error_type": error_type,
                "status": status,
                "documents": len(documents),
            },
        )
        if success and result is not None:
            checked = apply_guardrails(result, original_text, catalog, bool(documents))
            flags = []
            if checked.deadline is not None and not quote_in_text(
                checked.deadline_quote, original_text
            ):
                flags.append(PDF_DEADLINE_FLAG)
            return AIOutcome(checked, flags)
        if error_type == "NotConfigured" or _permanent(status):
            break
    error = f"{error_type} {status}" if status else (error_type or "EmptyAnswer")
    return AIOutcome(None, [AI_UNAVAILABLE_FLAG], error)
