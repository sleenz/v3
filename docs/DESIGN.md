# GRC Request Intake and Task Assignment — Build Spec v1.2

Status: final design for the build (v1.2: bot mailbox intake, AI Studio Gemini API key; v1.3:
WhatsApp bot, section 17; v1.4: roles, review lifecycle and commands, section 19). Source of truth
for Claude Code. Sections 15 to 19 record the decisions made while building; where they are more
specific than the text above, they win. Lines changed for them are marked **(v1.1)** to **(v1.4)**.
Business context: see `docs/PRD.docx` (PRD with the TRD as Appendix A).
Owner: Enzo Taslim (builder). Hosting: BRI HK IT (Google Cloud).

---

## 1. What the system does (one paragraph)

The GRC manager forwards requests from BRI Pusat, regulators and auditors to the system, either by
forwarding or sending an email to the GRC bot mailbox (e.g. `grc-bot@<company domain>`) or by pasting
WhatsApp text to a Google Chat bot. A Python
service on Cloud Run reads each request, saves its attachments to a Drive folder, extracts the
deadline, letter number and contacts by fixed rules, optionally asks an AI for an English title,
summary and deliverables, proposes an owner by fixed rules, and writes one row to the `Master` tab of
the GRC Google Sheet with status `Proposed`. When the manager approves (or someone hands the task
off), the doer gets an email with the full original message and file links. Daily digests remind
everyone. Every change is logged.

**The AI never chooses who does the work.** Fixed rules propose; the manager approves.

---

## 2. Final design decisions

| # | Decision |
|---|---|
| D1 | Python 3.12, FastAPI, one container on Cloud Run. `max-instances=1`, `min-instances=0`. All sheet writes go through one in-process lock. |
| D2 | The Google Sheet is the only data store. The service reads and writes columns **by header name**, never by position. |
| D3 | Intake is a **dedicated Google Workspace bot mailbox** (company domain, created by IT; never a personal @gmail.com). The service reads every new email in its inbox using an **OAuth refresh token for that mailbox**, stored in Secret Manager. Scopes: `gmail.modify`, `gmail.send`. No domain-wide delegation. |
| D4 | Acknowledgements, assignment emails and digests are sent from the bot mailbox. The display name comes from Config. |
| D5 | Sheets and Drive use the runtime service account (`grc-tracker-run`). Attachments go to a Shared Drive folder per task: `G-0012 – <title>`. **(v1.2, decision A)** Drive is **off by default**: Config `File storage` = `None` stores no files (see section 16, item 7); `Drive` turns the folders back on. |
| D6 | AI goes through one interface, `AIProvider.extract(text, catalog) -> AIResult`, with two implementations: `GeminiProvider` (the `google-genai` SDK in either **API-key mode**, key from Secret Manager, or **Vertex mode**) and `NullProvider`. Chosen by the Config setting `AI provider` (`Gemini API key` / `Vertex` / `Off`). Version 1 uses API-key mode. |
| D7 | Google Chat app over HTTP to `POST /chat`; synchronous replies; Google-signed token verified on every call. |
| D8 | Edits made by hand in the sheet are audited by a small Apps Script edit trigger (`apps_script/audit.gs`), because only Apps Script sees the editor's identity. The service writes its own actions to AuditLog. |
| D9 | Approvals and handoffs are detected by comparing `Master` with a hidden `_state` tab every 2 minutes (5 until 10 Nov 2026). |
| D10 | Timed jobs: Cloud Scheduler with OIDC tokens → `POST /jobs/*`. |
| D11 | Time zone `Asia/Hong_Kong` everywhere. Dates are stored as real sheet dates. |
| D12 | Original message: up to 45,000 characters in the `Original message` cell (Sheets limit is 50,000); the full text is always saved as `original.txt` in the task folder. |
| D13 | A weekday that does not match its date (e.g. "Rabu 06 November 2026" = Friday) keeps the written date as the deadline and adds a flag. Never silently change a deadline. |
| D14 | Routing can match on **known contacts** (emails or full names) stored per Catalog row, as well as keywords. |
| D15 | Failure never loses a request: an email is only labelled and archived after the row is written; a job retry is always safe (idempotent by `Source ID`). |
| D16 | Only emails from **allowed senders** (Config `Allowed senders`: addresses or `@domain`) become tasks. Others get the label `GRC/Ignored` and no task. **Changed by section 31:** Staff are never ignored; a Staff member who is not an allowed sender is answered, not logged, when they send a new request. |
| D17 | Cloud Run region: `asia-southeast1` (Singapore) while the AI Studio key is used. Hong Kong is not in the Gemini API's available regions; Singapore and Indonesia are. **(v1.2, decided at deploy)** The service runs in **`asia-southeast2` (Jakarta)** as `v2-git`. |
| D18 | The Gemini API terms allow access only from an available region. A Singapore server serving Hong Kong staff is a grey area: **Compliance/IT must confirm before go-live**; the fallback is Vertex mode (Config switch), which Google recommends for unlisted regions. |

---

## 3. Data model (Google Sheet)

Tabs already exist (from `GRC_Tracker_Tabs_v2.xlsx`). The service must not depend on column order.
Missing required columns → the job stops and alerts (section 11).

### Master (one row per task)
Required columns (exact header text):

`ID`, `Type`, `Title`, `Catalog ID`, `Category`, `Division`, `Requester / Regulator`, `Owner`, `Doer`,
`Support`, `Whole team`, `Letter no.`, `Letter code`, `Request reference`, `Start / received`,
`Due date`, `Submitted date`, `Priority`, `Effort`, `Weight` (formula), `Progress`, `Status`,
`Last updated`, `Link`, `Send to`, `Notes`, `Flag`, `Source`, `Routing note`,
**new:** `Original message`, `Files`, `AI summary`, `Deliverables`, `Contacts`, `Source ID`.

- `ID`: `G-0001` upward. The next number is the highest existing `G-` number + 1, computed under the write lock.
- `Status` values: `Proposed`, `Not Started`, `In Progress`, **(v1.4)** `In Review`, `Approved`,
  `Returned`, `On Hold`, `Done`, `Cancelled`. **(v1.4)** New columns at the right: `Needs review`,
  `Reviewer`, `Review notes`, `Reminder profile`, `Review file` (section 19). They are optional:
  without them the service runs, `/health` warns, and a command that needs one names it.
- `Source`: `Email`, `Google Chat`, **(v1.3)** `WhatsApp`, **(v1.4 part 3)**
  `Recurring <Recurring row Name> <yyyy-mm-dd>` (section 20), `Manual`.
- `Source ID`: Gmail message ID, Chat message name, or the recurring key. Used to skip duplicates.
- `Weight`: write the same formula the existing rows use (looks up Effort in Config; blank = Medium).
- `Link`: proof of submission (filled by people). `Files`: the Drive folder URL (filled by the service).
- `Flag`: `; `-separated short notes (e.g. `Weekday mismatch: Rabu = Wed, 06 Nov 2026 is Fri`).

### Staff
`Name`, `Email`, `Main division`, `Role` (Staff/Intern/Manager), `Internship end date`,
`Capacity (1 = full time)`, `Weighted open load` (formula; read its computed value).
**(v1.3)** Optional `WhatsApp`: the person's number in international format (`+852 …`); needed to
use the WhatsApp bot and to get WhatsApp reminders. **(v1.4)** Optional `Title`, `Department`,
`Divisions`, `Reports to`, `Reminder channel`, `WhatsApp opt-in`, `Reminders paused`; `Role` values
`Manager`, `Full time`, `Intern`, `Additional help` (`Staff` reads as `Full time`). Section 19.

### Catalog
`Catalog ID`, `Report type`, `Division`, `Regulator / Institution`, `Recurrence`, `Default owner`,
`Backup`, `Typical due day`, `Due months seen (2026)`, `Match keywords` (comma-separated),
**new:** `Known contacts` (comma-separated emails or full names), `Confirmed by manager?` (Yes/No).
Rows with IDs starting `ADHOC-` have no default owner and are never used by routing rule 1.

### LetterCodes
`Letter code`, `Route to division`.

### Recurring (optional) **(v1.4 part 3)**
`Name`, `Active`, `Title`, `Repeat`, `First due date`, `Title period`, `Create days before`,
`Owner`, `Doer`, `Needs review`, `Reviewer`, `Catalog ID`, `Notes`. `Name`, `Title`, `Repeat`,
`First due date` and `Doer` are required columns; the tab itself is optional. Section 20.

### AuditLog (protected; service and Apps Script only)
`Timestamp`, `User`, `Task ID`, `Action`, `Field`, `Old value`, `New value`, `Reason`.

### Config (Setting → Value)
Existing: `Effort: Small/Medium/Large`, `Support share`, `Overload threshold`, `Stale after (days)`,
`Reminder time`, `Leaving warning (days)`, `Unknown letter code`, `Manager email`,
`Allowed email domain`, `Gmail intake label`, `Gmail done label`, `Recurring lead (days)`,
`Default due (days)`. (`Gmail intake label` is no longer used: the bot reads its whole inbox.)
**New:** `Allowed senders`, `AI provider` (`Gemini API key` / `Vertex` / `Off`), `AI model`, `AI region`, `Sender name`,
`Mask emails for AI` (Yes/No, default No). `AI model` default `gemini-3.8-flash`.
**(v1.2)** `File storage` (`None` default / `Drive`). **(v1.2 item 11)** `AI reads PDFs`
(Yes/No, blank = Yes).
**(v1.1)** `Requester domains` (`domain=Org` pairs, `;`-separated), `Known requesters`
(comma-separated org names), `Builder email` (alert recipient), all optional.

### _state (hidden, service only)
`ID`, `Status`, `Owner`, `Doer`, `Notified doer`, `Notified at`.

### _failures (hidden, service only) **(v1.1)**
`Key`, `Count`, `Last error`, `Last at`. `Key` is a `Source ID` (failure counter, section 11) or
`alert:<kind>` (alert throttle). Needed because the instance scales to zero. **(v1.3)** Also
`wa-reminders:<yyyy-mm-dd>`: the day's WhatsApp reminders went out.

### _wa_pending (hidden, service only) **(v1.3)**
`Key`, `Kind`, `Sender`, `Text`, `Prompt`, `Media`, `Message IDs`, `Task ID`, `Status`,
`Created at`, `Updated at`. Only the WhatsApp bot reads it (section 17); without it, email and Chat
work as before.

---

## 4. Request processing pipeline

Every request (email, chat, recurring) goes through the same function:
`process_request(raw: RawRequest) -> TaskResult`.

```
RawRequest
  source, source_id, received_at, subject, body_text, body_html,
  sender_name, sender_email, attachments[(filename, mime, bytes)], submitted_by
```

1. **Dedupe.** If `source_id` already exists in `Master.Source ID`, return the existing task.
2. **Unwrap forwards** (email only). If the body contains a forwarded block
   (`---------- Forwarded message ---------`, `-----Original Message-----`, `Dari:`/`From:` header
   block), the **forwarded part is the request**, its original `From` is the requester, and the
   manager's text above it is stored in `Notes` as `Manager note: …`. For nested forwards use the
   innermost block.
3. **Clean** (used for matching, titles and AI; the untouched original is stored separately):
   - drop greeting and sign-off lines: `Selamat (pagi|siang|sore|malam)`, `Yth`, `Dengan hormat`,
     `Dear`, `Hi/Halo`, `Terima kasih…`, `Salam`, `Regards`, `Best`, `Thanks`, signature blocks;
   - drop `**` and `*` emphasis marks, collapse whitespace;
   - drop quoted reply chains below the request (`On … wrote:`, `Pada … menulis:`).
4. **Mask** (copy used only for AI): phone numbers → `[phone]`, account numbers (8+ digits) →
   `[account]`, HKID/KTP/passport patterns → `[id]`. Emails are kept unless Config says otherwise.
5. **Extract by rules** (`extract/rules.py`, pure functions, fully unit-tested):
   - `letter_no`, `letter_code`: regex for `B.91.e-EMR/IRM/10/2026` style → code `EMR/IRM`
     (first two unit parts, upper case). Spaces around `.` and `-` are allowed.
   - `due_date`: dates in `06 November 2026`, `6 Nov 2026`, `06/11/2026` (day first), `2026-11-06`,
     with Indonesian and English month names and abbreviations. A date within 60 characters after a
     deadline word (`deadline`, `paling lambat`, `selambat-lambatnya`, `batas waktu`, `tenggat`,
     `sebelum`, `due`, `by`, `no later than`, `pengumpulan pada`) wins; else **(v1.1)** the
     **earliest** date on or after today, flagged `Deadline guessed (no deadline word)`; else none.
     See section 15 for the extra formats and flags.
   - `weekday_check`: if a weekday name (Senin…Minggu, Monday…Sunday) appears right before the due
     date and does not match, add the flag (D13).
   - `contacts`: email addresses and capitalised full names after `a.n.`, `PIC`, `menghubungi`,
     `contact`.
   - `title_rule`: first sentence of the cleaned text, max 90 characters, cut at a word boundary.
6. **Extract by AI** (if `AI provider` ≠ `Off`), see section 6. Merge: rule values win for
   `letter_no` and `letter_code`; for `due_date`, use the rule date if present, else the AI date;
   if both exist and differ, keep the rule date and flag `AI deadline differs: <date>`; the AI title,
   summary and deliverables are used when present.
7. **Missing deadline:** today + `Default due (days)`, flag `No deadline found, default used`.
8. **Store files.** Create the task folder; save `original.txt` and every attachment; put the folder
   URL in `Files`. (A file over 25 MB: skip it and flag.) **(v1.2)** Only when `File storage` =
   `Drive`; with `None` this step stores nothing (section 16, item 7).
9. **Route** (section 5) → `Owner`, `Doer` (= Owner), `Division`, `Catalog ID`, `Routing note`.
10. **Write** the row (status `Proposed`, `Last updated` = now, `Weight` formula), then AuditLog
    `Created` with the routing note as the reason.
11. **Acknowledge.** Chat: reply (section 8). Email: reply to the sender in the same thread with the
    task ID, title, proposed owner, due date and flags; then label `GRC/Logged`, mark read and archive,
    all **after** step 10. **(v1.2)** The reply also carries the Files link; "the sender" is whoever
    emailed the bot (for a forward, the forwarder). See section 16.

---

## 5. Routing rules (`route.py`, pure function, fully unit-tested)

Inputs: cleaned text, contacts, letter code, due date, Catalog, Staff, LetterCodes, Config,
optional `ai_catalog_id`. Output: `RouteResult(owner, division, catalog_id, rule, note)`.

A person is **available** if: role is not Manager; and if they have an internship end date, it is
on or after both today and the due date. **Load ratio** = Weighted open load ÷ Capacity.

1. **Rule 1 — known report.** Score each non-ADHOC Catalog row: + length of every keyword found as a
   whole word (case-insensitive, hyphens and underscores treated as spaces), + 100 for every known
   contact found (email exact, or full name). Highest score > 0 wins. If its default owner is
   available and load ratio ≤ `Overload threshold` → that owner.
   Note: `Rule 1: catalog "<Report type>" (<matched words>) → default owner`.
2. **Rule 2 — backup.** Same Catalog row, but the owner is unavailable or overloaded, and the backup
   is available → backup. Note says why.
3. **Rule 3 — division.** Division from the Catalog row (if matched) else from LetterCodes by
   letter code. Pick the available person in that division with the lowest load ratio (tie: name A–Z).
4. **Rule 4 — AI suggestion.** Only if rules 1–3 found nothing and `ai_catalog_id` is a real
   non-ADHOC Catalog ID: apply rules 1–2 to that row. Note starts `Rule 4 (AI suggested): …`.
5. **Rule 5 — needs review.** No owner. Division if known. Flag `Needs review: no owner`.

---

## 6. AI extraction (`extract/ai.py`)

Interface:
```python
class AIProvider(Protocol):
    name: str

    def extract(
        self, masked_text: str, catalog: list[CatalogEntry], attachment_names: list[str]
    ) -> AIResult | None: ...
```
`AIResult` (pydantic, strict): `title_en` (≤ 90 chars), `summary_en` (≤ 2 sentences),
`deliverables: list[str]`, `deadline: date | None`, `deadline_quote: str | None`,
`requester_org: str | None`, `contacts: list[{name, email}]`, `catalog_id: str` (an ID from the list
or `NONE`), `language: "id" | "en" | "mixed"`.

- Prompt lives in `prompts/extract_v3.md` **(v1.3: adds the WhatsApp sender's instructions)**; the
  version string is logged with each call.
- Input: masked cleaned text (max 8,000 characters), Catalog IDs with report names, attachment file
  names. **(v1.2 item 11)** An email's PDF attachments are also sent, unmasked, when Config `AI
  reads PDFs` is on (the default). Other file types: names only.
- `GeminiProvider`: `google-genai` SDK (`pip install -U google-genai`). Use the call style documented
  for the installed SDK version: current docs use `client.interactions.create(model=…, input=…,
  response_format={"type": "text", "mime_type": "application/json", "schema":
  AIResult.model_json_schema()})` and read `interaction.output_text`. Model from Config `AI model`,
  default `gemini-3.8-flash` (stable). API-key mode (Google AI Studio key) reads `GEMINI_API_KEY`:
  **(v1.3, section 18)** injected by Cloud Run from Secret Manager in production, from `.env`
  locally; Vertex mode uses the
  runtime service account and `AI region`. Switching mode is a Config change, not a code change.
- The Gemini API does **not** enforce `maxLength` and similar schema limits: always validate the
  response with `AIResult.model_validate_json()` and enforce lengths in pydantic.
- Guardrails: drop `deadline` unless `deadline_quote` appears word-for-word in the original text;
  `catalog_id` must exist; 20-second timeout, one retry, then return `None` (the pipeline continues
  on rules and flags `AI unavailable`).
- Log provider, model, prompt version, latency, success. **Never log message text.**

---

## 7. Jobs and endpoints

| Endpoint | Caller | Schedule (HKT) | What it does |
|---|---|---|---|
| `POST /jobs/gmail` | Scheduler | every 10 min | Up to 20 unread inbox messages: allowed sender → `process_request`; other sender → label `GRC/Ignored` |
| `POST /jobs/gmail-push` **(v1.4)** | Pub/Sub push | on new mail | Answer 204 at once, then the same inbox run (section 20). Never overlaps another run |
| `POST /jobs/gmail-watch` **(v1.4)** | Scheduler | daily 06:23 | Renew Gmail's push to the topic (it lapses after 7 days) |
| `POST /jobs/changes` | Scheduler | every 2 min, 08:00–19:58 (emails only in working hours, section 22) | Compare Master with `_state`; send assignment emails (section 8); update `_state` |
| `POST /jobs/recurring` | Scheduler | daily 07:00 | **(v1.4 part 3)** Create each Recurring tab row's task once per deadline, `Create days before` it (section 20) |
| `POST /jobs/reminders` **(v1.4 part 2)** | Scheduler | weekdays every 15 min, 09:00–19:45 | Reminder schedule and queued notices (section 22) |
| `POST /jobs/digest` | — | replaced | Sends nothing since section 22 (kept so an old Scheduler job is harmless) |
| `POST /chat` | Google Chat | on event | Section 8 |
| `GET/POST /wa/webhook` **(v1.3)** | Meta | on event | Verification handshake; signed messages → Cloud Tasks queue `wa-process` (section 17) |
| `POST /tasks/wa-process` **(v1.3)** | Cloud Tasks | on event | One WhatsApp message, or the logging of a draft 30 s later |
| `POST /jobs/wa-drafts` **(v1.3)** | Scheduler | every 10 min | Log drafts whose Cloud Task never ran; prune old rows |
| `POST /jobs/wa-reminders` **(v1.3)** | — | replaced | Sends nothing since section 22 |
| `GET /healthz` | anyone | — | 200 OK, no data |
| `GET /health` **(v1.2)** | anyone | — | Same as `/healthz`; use this one on Cloud Run, which reserves some paths ending in "z" |

Recurring rules: **(v1.4 part 3)** the Recurring tab (section 20) replaces the Catalog-based
recurrence; Catalog `Recurrence`, `Typical due day`, `Due months seen (2026)` and `Confirmed by
manager?` no longer create tasks (`Confirmed by manager?` still breaks routing ties).

Change detection (`/jobs/changes`): an assignment email is sent when (a) Status moves from `Proposed`
to any open status and the doer has not been notified for this task, or (b) `Doer` changes on an
open task. Record `Notified doer` and `Notified at` in `_state` so each assignment emails once.
**(v1.1)** Implemented as one rule with retry and a silent first run (section 15, item 9).

---

## 8. Notifications and Chat

**Assignment email** (to the Doer, cc the Owner if different): subject
`[GRC] G-0012 – <title> (due 06 Nov 2026)`; body: title, due date, flags, division, owner, routing
note, AI summary and deliverables (if any), the Files link, the sheet link, then the **full original
message** under a divider. Plain text plus simple HTML.

**(Replaced by the reminder schedule, section 22; kept for reference.)**
**Personal digest** (09:00, only if non-empty): overdue, due within 7 days, In Progress with
`Last updated` older than `Stale after (days)`. Proposed tasks are excluded.
**Manager digest:** awaiting approval, all overdue, people over the load threshold, interns leaving
within `Leaving warning (days)` who are still default owners in the Catalog, count of
`AI unavailable` flags in the last 24 h.

**Chat bot:**
- Only users whose email ends with `@<Allowed email domain>`.
- `help` → usage. `my tasks` → the sender's open tasks (match by Staff email).
- Anything else → `process_request`; reply with ID, title, proposed owner, due date, flags, Files link,
  and "Waiting for manager approval". If the message has attachments, try to download them with
  the Chat API into the task folder; on failure, ask the user to drop files in the Files link.
- Must answer within 25 seconds: if processing exceeds that, reply "Logged as G-xxxx, details by
  email" and finish in the background. **(v1.1)** The ID does not exist until the row is written,
  so the quick reply says the ID follows by email (section 15, item 12).

---

## 9. Security

- Verify on every request: Scheduler OIDC token (audience = service URL, email = scheduler SA);
  Chat bearer token (Google-signed for Chat, audience = project number). **(v1.3)** Cloud Tasks
  OIDC token on `/tasks/*` (audience = service URL, email = runtime SA); Meta's
  `X-Hub-Signature-256` (HMAC of the body with the app secret) on `/wa/webhook`. Reject
  everything else.
- Secrets only from Secret Manager (Gmail refresh token, OAuth client secret, Gemini API key;
  **(v1.3)** WhatsApp access token and app secret), injected by Cloud Run as environment variables
  (section 18).
  Nothing secret in code, the sheet, env files committed to git, or logs.
- Least privilege: runtime SA (Sheets via sharing, Drive Shared Drive, Vertex, Secret accessor);
  scheduler SA (`run.invoker` only).
- Logs: task IDs, counts, timings and error types only. No message bodies, names, emails or phone
  numbers.

---

## 10. Repository layout

```
grc-tracker/
├── CLAUDE.md
├── docs/DESIGN.md            # this file
├── docs/PRD.docx
├── app/
│   ├── main.py               # FastAPI routes
│   ├── settings.py           # env vars (IDs only)
│   ├── clock.py              # (v1.1) Asia/Hong_Kong now/today, freezable in tests
│   ├── models.py             # RawRequest, Task, CatalogEntry, StaffMember, RouteResult, AIResult
│   ├── sheets.py             # SheetStore: header-based read/write, write lock, batch calls
│   ├── drive.py              # task folders, file upload
│   ├── gmail.py              # bot inbox poll, message parse, reply, send
│   ├── chat.py               # event handling, replies, attachment download
│   ├── pipeline.py           # process_request
│   ├── extract/clean.py      # unwrap forwards, clean, mask
│   ├── extract/rules.py      # dates, weekday, letter code, contacts, title
│   ├── extract/ai.py         # AIProvider + implementations
│   ├── route.py              # routing rules
│   ├── jobs.py               # changes, recurring, digests
│   ├── notify.py             # email templates
│   ├── auth.py               # token verification
│   ├── logs.py, alerts.py    # (v1.1) JSON logs, alert emails
├── prompts/extract_v3.md
├── apps_script/audit.gs
├── scripts/mint_gmail_token.py   # one-time OAuth consent for the bot mailbox
├── scripts/smoke_gemini.py       # (v1.2) one live Gemini call, run by hand
├── tests/
│   ├── fixtures/             # sample messages (masked/fake), catalog.json, staff.json
│   ├── fakes.py              # FakeSheetStore, FakeDrive, FakeGmail, FakeAI
│   └── test_*.py
├── Dockerfile
├── cloudbuild.yaml
├── requirements.txt
└── README.md                 # local run, env vars, IT setup checklist, deploy
```

Environment variables: **(v1.3, section 18)** all listed in `app/settings.py` and documented in
`.env.example`; non-secret production values in `deploy/env.prod.yaml`, secrets in
`deploy/secrets.txt`. `TZ=Asia/Hong_Kong`.

---

## 11. Errors and monitoring

- Missing tab or column → stop the job, log `schema_error`, email the builder and manager (at most
  once per hour per error).
- Gmail auth failure → stop the Gmail job, alert within 1 hour; labels stay for retry.
- Any exception inside one request → log, add nothing to the sheet, leave the label, continue with
  the next request. After 3 failures for the same `source_id`, add the label `GRC/Failed` and alert.
  **(v1.2)** "Leave the label" = the email stays unread in the inbox; after 3 failures it gets
  `GRC/Failed` and is marked read (mark it unread to retry). Counts and the alert throttle live in
  `_failures`.
- Sheets quota errors (429) → exponential backoff, max 3 tries. Read each tab once per job run.

---

## 12. Acceptance tests (must pass before deploy)

Fixture `tests/fixtures/manpower_planning.txt` (the 26 Oct 2026 request, phones and email masked),
forwarded by the manager with the note "Tolong dicek ya". With AI `Off`:
- requester org is BRI (from the forwarded sender, via Config `Requester domains` **(v1.1)**),
  manager note goes to `Notes`;
- title is **not** the greeting;
- due date 2026-11-06 with flag containing `Weekday mismatch`;
- Catalog `HR-DATA`, division HR, via Rule 1 known contact `Hana Setyaningsih` **(v1.1: fake name;
  CLAUDE.md forbids real names in the repo)**;
- `Original message` contains the full untouched text; two attachments saved.

With a fake AI returning a valid result: title contains "Manpower Planning", deliverables list has 2
items. With a fake AI returning a deadline whose quote is not in the text: AI deadline dropped.

Also required: email from a sender not in `Allowed senders` → labelled `GRC/Ignored`, no row;
acknowledgement reply goes to the sender's thread; letter `B.91.e-EMR/IRM/10/2026` with no known report → Rule 3 Policy and Risk;
"Tolong cek printer" → Rule 5; duplicate `source_id` → no second row; intern ending before the
deadline is never proposed; Done-without-proof is the Apps Script's job (not the service's).

---

## 13. Out of scope for v1

Web dashboard, automatic assignment without approval, migrating 2026 history,
reading attachment contents (except email PDFs, section 16 item 11), multi-mailbox intake, reading Pak Dicki's personal inbox.

## 14. Open items (build around them, do not block)

| Item | How the code handles it now |
|---|---|
| Gemini key | Paid tier confirmed. Key belongs to BRI Indo's project: Compliance OK on intra-group data flow needed; ask for a project-specific key if possible |
| Bot mailbox address and licence | IT creates it; address goes in Config and the OAuth consent |
| Mask emails for AI? | Config switch `Mask emails for AI` (default No) |
| Retention period | Not enforced in v1 |
| Weekday/date conflict policy | Keep written date + flag (D13) |

## 15. Decisions carried over from v1.1 (approved during the build)

1. **Runtime:** Google API clients are created per thread (httplib2 is not thread-safe); Cloud Run
   keeps CPU allocated so Chat background completion runs; the Chat endpoint needs unauthenticated
   ingress with tokens checked in the app (org-policy exception if Domain Restricted Sharing is on).
2. **OAuth:** the consent screen is *Internal* (a Testing app's refresh tokens expire in 7 days).
3. **`_failures` tab** for failure counts and the once-per-hour alert throttle (section 3).
4. **Requester org:** sender domain looked up in Config `Requester domains` (sub-domains match
   their parent), else the first `Known requesters` name found in the text; fills
   `Requester / Regulator`.
5. **Drive:** the folder carries the `Source ID` as an app property; a retry reuses it and skips
   files already uploaded. It is created as `Pending – <title>` and renamed `G-0012 – <title>`
   after the row is written (the ID does not exist at step 8). Scope `drive.file`.
6. **Rule 1:** each keyword and each known contact counts once; ties go to the manager-confirmed
   row, then Catalog ID A–Z. A recurring request carries its Catalog ID and uses that row directly
   (no AI call). An unknown letter code adds `<Unknown letter code>: unknown letter code <code>`.
   A blank `Role` is Staff; a Catalog name not in Staff is unavailable.
7. **Dates:** also `November 6, 2026`, two-digit years, and dates without a year (this year, or next
   if passed; flag `Deadline year assumed`); deadline word `before` added; several deadline-word
   dates → earliest upcoming (all past → latest, flag `Deadline already passed`); no deadline word
   → earliest upcoming, flag `Deadline guessed (no deadline word)`.
8. **Cleaning:** a greeting removes only its own clause; a sign-off line (≤ 60 chars, no digits)
   drops the rest of the message only when ≤ 12 non-blank lines follow. Rules run on a light clean
   (emphasis, quoted replies, whitespace); titles, routing and AI use the full clean. A letter's
   `Perihal:`/`Hal:`/`Subject:` line is the rule title; letter header lines are skipped; titles are
   capped at 90 characters everywhere, including the subject fallback.
9. **Change detection:** one rule — an open task whose `Doer` differs from `Notified doer` gets the
   email. Failed sends (Gmail error, or no email in Staff, which flags the task once) are retried
   next run; `_state` is saved after each send. The first run (empty `_state`) only records state;
   later rows added by hand are treated as coming from `Proposed`.
10. **Sheets:** every text value is written as text (leading `'`), so content never becomes a
    formula; the `Weight` formula is copied from the last data row; the schema check reports every
    missing tab, column and setting at once.
11. **AI:** an over-long title is trimmed to 90 characters and the summary to two sentences rather
    than rejecting the result; the deadline quote check ignores line breaks, repeated spaces, case
    and `*`.
12. **Chat:** waits 20 s; a slower request gets "Received – … You'll get the task ID and details by
    email" and the worker emails the full reply. A blank `Allowed email domain` rejects everyone.
13. **Pipeline:** `Contacts` lists the forwarded sender first, and it counts as a known contact; a
    failure to write AuditLog or rename the folder after the row exists is logged, not raised.
14. **Digests:** personal = tasks where the person is the Doer; empty digests (manager included)
    are not sent; the "last 24 h" AI count uses `Start / received` ≥ yesterday.
15. **Errors and logs:** `/jobs/*` answers 500 with `schema_error` or `gmail_auth_error`; alert
    emails go to `Manager email` and `Builder email` at most once an hour per kind; Gmail auth
    failures rely on a log-based Cloud Monitoring alert. Logs are JSON with a whitelist of fields
    (numbers, IDs, error types). Token rejections are a bare 401; unset settings reject everything.
16. **Apps Script (D8):** an edit trigger can only undo: Status = Done without `Submitted date` and
    `Link` is set back to its previous value (`In Progress` after a multi-cell paste) and logged
    `Blocked`; multi-cell edits are audited cell by cell.
17. **Tests** use fake names and `example.*` domains only.

## 16. Decisions made for v1.2 (approved before implementation)

1. **Inbox handling, in order:** auto-replies (`Auto-Submitted`, `X-Autoreply`, `Precedence:
   bulk/junk/list`, mailer-daemon/no-reply senders) and the bot's own messages → `GRC/Ignored`,
   marked read. Sender not in `Allowed senders` → `GRC/Ignored`, marked read, kept in the inbox.
   A message in a thread that already has a `GRC/Logged` message → its text, quoted chain
   removed (≤ 500 characters), is appended to that task's `Notes`, AuditLog `Reply noted`, label `GRC/Reply`, read,
   archived; no new task. Anything else → `process_request`.
2. **`Allowed senders`:** comma/semicolon/line separated; an entry is an exact address or
   `@domain` (exact domain, not sub-domains). Empty = nobody (every email is ignored).
3. **After the row is written:** reply in the thread (`Re: <subject>`, `In-Reply-To`/`References`
   set), then `GRC/Logged`, mark read, archive. If the reply fails it is logged and the email is
   still archived (no repeat replies). If the label change fails, the next run finds the row by
   `Source ID`, replies "Already logged as …" and archives.
4. **Up to 20 unread inbox messages per run**, oldest first; failures as section 11 (v1.2 note).
5. **GeminiProvider (google-genai 2.33.0):** `client.interactions.create(model, input,
   response_format={"type": "text", "mime_type": "application/json", "schema": …},
   generation_config={"temperature": 0}, store=False)`, reading `output_text`. The schema is
   `AIResult.model_json_schema()` with `$defs` inlined. The SDK's own retries are off
   (`HttpRetryOptions(attempts=1)`); our 20 s timeout and one retry apply, except that 4xx errors
   other than 408/429 (bad key, location not supported) are not retried. Any failure → `AI
   unavailable`, rules only.
6. **Gemini key:** **(v1.3: superseded by section 18, the key is the env var `GEMINI_API_KEY`
   in both places)** `GEMINI_API_KEY` (local `.env`) wins over Secret Manager `GEMINI_KEY_SECRET`;
   never printed or logged. A missing key, or Vertex mode without project and `AI region`, is
   "not configured" → `AI unavailable`.
7. **No file storage (decision A, `File storage` = `None`, the default):** no Drive calls at all.
   `Files` holds the attachment names and where they are: "In the original email in the GRC bot
   mailbox: a.pdf, b.xlsx" for email (the bot keeps the archived email), "Not stored: …" for Chat
   (the task is flagged `Chat attachments not stored …`, and the Chat bot does not download them).
   An original over 45,000 characters is cut in the cell and flagged `… full text only in the
   original email` (no `original.txt`). Emails show `Files: none` when there are no attachments.
   `SHARED_DRIVE_FOLDER_ID` is only needed for `Drive`.
8. **Gmail auth errors** carry Google's reason code (e.g. `invalid_grant`), never a token.
9. **Deploy:** Cloud Run service `v2-git` in `asia-southeast2` (Jakarta), deployed by the Cloud
   Build trigger on `main` using `cloudbuild.yaml` (tests first; a build without `_SHEET_ID`
   stops). The data-residency side of Jakarta is part of the D18 Compliance check.
10. **Health check:** `GET /health` (same as `/healthz`, which Cloud Run may intercept).
11. **The AI reads email PDFs (approved by the project owner, 3 Nov 2026).** Replaces "never file
    contents" (section 6) and takes "reading attachment contents" out of section 13 for PDFs.
    - Up to 3 PDFs per email, 10 MB in total, are sent to Gemini as documents next to the masked
      text (`extract_v2` prompt), so it can read the report type, deadline and deliverables. PDFs
      over the limit are not sent and the task is flagged `Some PDFs not read by AI …`. Chat
      attachments are never sent (the Chat bot does not download them). Other file types: names
      only.
    - **PDF contents are not masked.** Names, phone numbers and staff data in a PDF reach Google
      as they are. This belongs to the D18 Compliance check. Config `AI reads PDFs` = No turns it
      off without a code change.
    - Deadline: the email's deadline wins over a PDF's. A deadline whose quote is not in the email
      text (so it came from a PDF the service cannot search) is kept only if the AI gives a quote,
      and the task is flagged `Deadline from attachment - check`.
    - Calls with PDFs get a 60 s timeout (text only stays 20 s; one retry either way). A Gmail
      run starts no new message after 150 s, so it ends inside the 300 s Cloud Run and Scheduler
      limits; the rest stay unread for the next run.

## 17. Decisions made for v1.3: WhatsApp bot (approved by the project owner, 3 Nov 2026)

Replaces "WhatsApp bot" in section 13 (PRD Phase 2: "WhatsApp intake without pasting"). Uses the
WhatsApp Cloud API with a number and app that BRI registers in Meta Business Manager.

1. **Intake:** staff send or forward a request (text, PDF, document or photo) to the bot's number.
   `POST /wa/webhook` checks Meta's signature, puts each message on the Cloud Tasks queue
   `wa-process` and answers at once (Meta resends slow answers). Delivery and read receipts are
   ignored. Other message types get "I can read text, PDFs, documents and photos".
2. **Who may use it:** numbers in the Staff `WhatsApp` column. Anyone else gets one reply ("This
   number isn't registered …") and nothing is stored. Phone numbers are never logged.
3. **Commands:** `help`, `my tasks` (as the Chat bot).
4. **One message starts a request, then 30 seconds to add to it.** The first message opens a draft
   (`_wa_pending`) and queues its logging 30 s later; the bot answers "Got it. I'll log it in 30
   seconds …". Within the window, more text, files and PROMPTs from the same sender join the
   draft (a forward of several messages arrives as several messages; Cloud Tasks does not keep
   their order, so a PROMPT that arrives first waits for the request). A draft older than 60 s
   takes no new messages.
5. **PROMPT:** a message starting `PROMPT:` (any case; also as a file's caption).
   - "assign (this) to <name>" (also `kasih ke`, `tugaskan ke`, `give it to`) proposes that
     person as Owner and Doer, matched against Staff by rules (`route.sender_assignment`): full
     name, else a unique first name, else a unique start of a name. A person chose, not the AI;
     Status stays `Proposed` for the manager's approval. The routing note keeps what the rules
     would have proposed. An unknown or ambiguous name keeps the rules' owner and flags
     `PROMPT: "<name>" not found in Staff`; an intern leaving before the deadline is flagged.
   - The whole PROMPT goes to the AI as "Sender's instructions" (classification, title,
     deadline) and to `Notes` as `Sender's PROMPT: …`. Rules read only the forwarded request.
   - A PROMPT within 5 minutes after its request was logged applies to that task while it is
     still `Proposed` (AuditLog `PROMPT applied`).
   - Section 21 adds `reviewer <name>` and a deadline to the PROMPT, and the PROMPT in email.
6. **Logging:** the draft becomes one `process_request` (Source `WhatsApp`, Source ID = the first
   message ID, which dedupes retries). PDFs are downloaded from Meta and read by the AI (item
   11); other files are names only unless `File storage` = Drive. `Files` reads "In the WhatsApp
   chat with the bot: …". The reply is the Chat bot's (ID, title, proposed owner, due, flags,
   "Waiting for manager approval").
7. **Deadline confirmation:** the reply asks "Deadline: <date>. Reply YES if correct, or send the
   correct date". The row is written first and flagged `Deadline not confirmed by sender
   (WhatsApp)`. YES (also ya, ok, betul, benar, correct) clears the flag; a short message that is
   mostly a date (at most 3 other words) sets `Due date`; both write AuditLog. Only the sender's
   newest question counts, for 24 hours (WhatsApp's reply window); a message during an open
   draft belongs to the draft.
8. **Never lose a request (D15):** a failed logging returns the draft to `open` and the Cloud Task
   retries; `/jobs/wa-drafts` (every 10 min) logs open drafts older than 2 minutes and retries
   ones stuck for 10 minutes, and prunes finished rows after 7 days. If the queue is down, the
   webhook answers 500 so Meta resends.
9. **Reminders** *(replaced by section 22; kept for reference)*: weekdays at the first
   `/jobs/wa-reminders` run after Config `Reminder time`,
   each Staff member with a `WhatsApp` number and something overdue, due within 7 days or stale
   gets the template `grc_daily_reminder` (language `en`), parameters: name, overdue count,
   due-soon count, stale count, sheet link. Templates are required outside the 24-hour window;
   BRI submits the template in Meta. The email digest stays.
10. **Settings:** `WA_PHONE_NUMBER_ID`, `WA_WABA_ID`, `WA_GRAPH_VERSION`, `WA_VERIFY_TOKEN`,
    `WA_TASKS_QUEUE` (default `wa-process`), `RUNTIME_SA_EMAIL`; secrets `WA_ACCESS_TOKEN` and
    `WA_APP_SECRET` as env vars filled by Cloud Run from Secret Manager. Without them the bot is
    off and its endpoints answer 404 or "skipped".
11. **Compliance:** WhatsApp messages pass through Meta, and PDF contents reach Gemini unmasked
    (item 11 of section 16). Both belong to the D18 Compliance check.

## 18. One-command deploy (v1.3, approved by the project owner, 3 Nov 2026)

1. **Names stay as deployed:** service `v2-git`, region `asia-southeast2` (Jakarta), runtime
   account `grc-tracker-run`, scheduler account `grc-tracker-scheduler`, Artifact Registry
   `cloud-run-source-deploy`, Cloud Tasks queue `wa-process`. They are defined once, in
   `deploy/config.sh`; `cloudbuild.yaml` repeats three of them and a test checks they agree.
2. **Settings:** one `pydantic-settings` class (`app/settings.py`) reads every variable from the
   environment. Secrets are `SecretStr`.
3. **Secrets are environment variables** that Cloud Run fills from Secret Manager
   (`--set-secrets`, mapping in `deploy/secrets.txt`): `GMAIL_REFRESH_TOKEN`,
   `OAUTH_CLIENT_SECRET` (the client JSON), `GEMINI_API_KEY`, `WA_ACCESS_TOKEN`, `WA_APP_SECRET`.
   The code reads them the same way locally (`.env`). This replaces reading secrets by name at
   runtime (`GMAIL_TOKEN_SECRET`, `GEMINI_KEY_SECRET`). A new secret version needs a redeploy.
4. **Non-secret production values** are `deploy/env.prod.yaml` (git-ignored), stored whole as the
   secret `grc-env-prod`. `deploy/deploy.sh` and the merge-to-main build both deploy from it, so
   they are identical; values changed by hand in the console are replaced by the next deploy.
5. **Scripts:** `deploy/setup_gcp.sh` (one-time, idempotent), `deploy/setup_secrets.sh` (values
   from a file or a hidden prompt; never echoed, never arguments, never on disk),
   `deploy/deploy.sh` (tests, build, deploy, prints the URLs), `deploy/setup_scheduler.sh` (creates
   or updates all jobs). `cloudbuild.yaml` runs the tests, builds and calls `deploy/deploy.sh
   --image`. Secrets without a version (e.g. WhatsApp before Meta is set up) are left out.
6. **Startup check:** at boot the service checks every required variable (WhatsApp ones only if
   any is set; `GEMINI_API_KEY` if Config `AI provider` = Gemini API key; `SHARED_DRIVE_FOLDER_ID`
   with `File storage` = Drive) and the sheet's tabs, columns and settings. Missing names are
   logged (names only) and `/health` and `/healthz` answer 503 with the lists; sheet problems are
   re-checked at most once a minute, so fixing the sheet needs no redeploy.
7. **Not done:** `TEST_MODE` (no such mode exists in the code).

## 19. Roles, review lifecycle and commands (v1.4, part 1 of 3; approved 4 Nov 2026)

Part 2 (reminder engine, channels, WhatsApp templates) follows; part 3 is section 20. Until part 2,
the event notices below go by email, and the daily digest and WhatsApp reminder stay as they are.

**Roles and authority (R1–R11).** One Staff row per person; real names live only in the Sheet.
- `Divisions` (`;`-separated) replaces `Main division` (still read when `Divisions` is blank).
  Division names must match Catalog `Division` and LetterCodes `Route to division` exactly;
  `/health` lists divisions nobody covers as warnings (still 200).
- `Additional help` and `Manager` are never proposed by routing; they can be assigned by hand.
- An intern whose `Reports to` is a full-time person: when routing (rules 1–4), a PROMPT or a
  Recurring row picks the intern, **Doer = intern, Owner = supervisor**. An intern who reports to
  the Manager is Owner and Doer. Rule 3 still takes the least-loaded available person; internship
  end dates still apply.
- **Reviewer** of a task: its `Reviewer` column, else the Doer's full-time supervisor, else the
  first Manager in Staff. The Manager may approve or return any task.
- Manager-only commands: `semua`/`all`, `recurring`, `pause`, `resume`.

**Lifecycle.** Open statuses: Not Started, In Progress, In Review, Approved, Returned, On Hold.
- `review` (from Not Started, In Progress, Returned) → In Review; `approve` / `return <notes>`
  (reviewer or Manager, only from In Review) → Approved / Returned with `Review notes`.
- Done needs `Submitted date` and `Link`; a task with `Needs review` = Yes must be Approved first.
  The Apps Script enforces both for Sheet edits, and undoes Approved/Returned set by anyone but
  the reviewer or a Manager (`installValidation()` adds the dropdowns).
- Every change by command is written to AuditLog with `Command via WhatsApp` / `Command via
  Email`; Sheet edits keep the Apps Script audit. Commands record the new status in `_state`, so
  the change job does not announce it again; Sheet edits to In Review / Approved / Returned are
  announced by the change job.

**Commands** (one parser, `app/commands.py`; WhatsApp messages and the first line of an email
reply from a Staff address). A verb that acts on a task needs the task ID, unless the message
replies to a bot message about one task (WhatsApp reply, or an email whose subject has
`[GRC] G-xxxx` / the intake thread); so a forwarded request that starts with "review" is still a
request. Indonesian and English synonyms.
- `progress G-0012 50` → Progress 0.5, Not Started → In Progress.
- `review G-0012` (+ file) → files kept, `Review file` set, In Review, reviewer emailed the file
  with `approve` / `return` instructions.
- `done G-0012` (+ proof) → proof kept, `Link` = "In the GRC bot mailbox: …", `Submitted date` =
  today, Done. Without a file: allowed only if `Link` is already filled.
- `files G-0012` → the task's files: email attachments up to 20 MB in total (the rest by name);
  on WhatsApp the files go to the person's email.
- `tugas` / `today` (`hari ini`) / `week` (`minggu ini`) → the person's open tasks (as Doer or
  Owner); `semua` → all open tasks by Doer; `recurring` → the Recurring tab's rows (section 20).
- `approve G-0012`, `return G-0012 <notes>` → reviewer or Manager only.
- `pause <name>` / `resume <name>` → Staff `Reminders paused` = Yes / blank; paused people get no
  notices (assignment emails included; they wait until `resume`).
- **Delegation:** `assign G-0012 to <name>` (`kasih … ke …`, `tugaskan … ke …`), `assign that to
  <name>` in reply to a bot message about that task (on WhatsApp, also the newest single-task bot
  message within 24 h), `assign G-0012 to me`. The Owner or Doer may hand it only to someone who
  reports to them (or back to themselves); the Manager to anyone (Owner/Doer by the role rule).
  Only after approval (not Proposed). The new Doer gets the assignment email at once.
- A wrong role, an unknown task or a missing value: a clear reply and nothing changed.

**Files (F1–F4): no Drive.** `File storage` stays `None`. Files live in the bot mailbox: email
attachments in their emails; WhatsApp files (intake and commands) are downloaded on arrival and
kept as a never-sent message labelled `GRC/Files`, subject `[GRC files] <task ID>`
(`messages.insert`, not in the inbox). `Files`, `Link` and `Review file` hold the names and
"In the GRC bot mailbox". Assignment, review and `files` messages attach the task's files up to
20 MB in total; WhatsApp sends no files in part 1. Small inline images (< 100 KB) in email replies
are signatures, not proof.

## 20. Recurring tab and instant email (v1.4 part 3; approved 9 Nov 2026)

**Recurring tab (decisions D1–D3; carries accepted decisions 2, 13, 15, 16 and R9).** One row per
repeating task (section 3). The daily `/jobs/recurring` (07:00):
- **Deadlines.** The first is `First due date`; the next ones follow `Repeat` (`Weekly`,
  `Monthly`, `Quarterly`, `Semester`, `Annual`; Indonesian words such as `Triwulan`, `Bulanan`
  accepted) on the same day of the month, capped at a shorter month's last day. A first deadline
  on a month's last day stays on month ends. **D2:** a deadline on a Saturday or Sunday is written
  as the Friday before (no holiday list until part 2); the period key keeps the scheduled date.
- **When.** Each deadline's task is created `Create days before` it (blank: Config `Recurring
  lead (days)`), and never after the deadline has passed: a `First due date` in the past only
  starts the series. A missed run catches up on the next day while the deadline is still ahead.
- **Once.** `Source ID` = `Recurring <Name> <scheduled deadline yyyy-mm-dd>`, so a row is never
  created twice for a deadline. Renaming a row starts a new series.
- **The task.** `Title` with `{Q}` `{S}` `{M}` `{MMM}` `{YYYY}` filled in for the period:
  `Title period` `Previous` (default) is the period before the deadline (a 15 Oct deadline is the
  Q3 report), `Same` the deadline's own. Status **`Not Started`** (setting up the row is the
  approval, decision 2), so the change job sends the Doer the assignment email on its next run.
  Owner and Doer as written; a blank Owner follows the Doer's `Reports to` (R4/R5, R9). `Needs
  review`, `Reviewer` and `Notes` are copied; `Catalog ID` fills `Division` and `Requester`
  (otherwise `Division` is the Doer's first division). Routing and the AI are never used.
- **Skipped rows (decision 15).** Unknown `Repeat`, an empty or unreadable `First due date`, an
  empty `Title`, an empty Doer, an Owner or Doer not in Staff, or a blank Owner whose Doer reports
  to nobody: the row is skipped, the others go on. The manager digest lists them under "Recurring
  rows skipped", the Manager command `recurring` lists every row with its next deadline and the
  problems, and `/health` shows only a count (it is public and its warnings are logged; the
  problems can name people). An intern leaving before the deadline is flagged, not replaced; a
  Manager or Additional help may be the Doer of a recurring row.
- **D3, reminders.** Until the part 2 reminder engine, "remind me 7 days before" is `Create days
  before` = 7: the assignment email then, and the 09:00 digest lists the task every weekday while
  it is due within 7 days.

**Instant email (D4).** Gmail's push notifications through Pub/Sub:
- `deploy/setup_gcp.sh` creates the topic `grc-gmail-push` and gives
  `gmail-api-push@system.gserviceaccount.com` Publisher on it. An organisation enforcing *Domain
  restricted sharing* can refuse that grant: the script warns, and email is read every 10
  minutes until IT adds an exception.
- `deploy/setup_scheduler.sh` creates the push subscription (endpoint `/jobs/gmail-push`, OIDC
  token of `grc-tracker-scheduler`, audience `SERVICE_URL`, so the app checks it like a Scheduler
  call), the daily `grc-gmail-watch` job, and runs that job once. `GMAIL_PUSH_TOPIC` (full topic
  path, written by `deploy/make_env.sh`) turns it on; blank = off.
- `/jobs/gmail-push` answers 204 at once (Pub/Sub would resend a slow answer) and runs the inbox
  right after. The notification body (mailbox address, history ID) is not read. A push with
  nothing unread skips the sheet read; most pushes are the bot's own label changes.
- Inbox runs never overlap: a push or Scheduler call that finds a run in progress returns at
  once and makes that run read the inbox once more. A failed push-triggered run is logged; the
  mail stays unread for the next run (D15).
- **The 10-minute `/jobs/gmail` stays** as the safety net for a lost push or a lapsed watch.

## 21. PROMPT overrides: reviewer, deadline and email (approved 9 Nov 2026)

Extends section 17.5. The parsing is in `app/extract/prompt.py` (pure, fixed rules; the AI never
reads a PROMPT for who or when).

1. **Where a PROMPT comes from.** Only text the sender typed:
   - WhatsApp: a message (or file caption) starting `PROMPT:`, as before;
   - email: **every line** starting `PROMPT:` (or `PROMPT inject`), in the text above a forward
     or anywhere in a new email, **and only when the sender's address is in the Staff tab**.
     The colon is required in email, so a sentence such as "Prompt action is required" is not a
     PROMPT. The lines are taken out of the request; each PROMPT is one line (amended 9 Nov
     2026, after live tests: the first-paragraph rule missed PROMPTs typed below the request).
     Otherwise the row is flagged `PROMPT ignored: sender is not in Staff` and nothing changes.
   - `PROMPT inject:` is accepted as `PROMPT:`.
   - Text inside a forwarded message or a PDF is never a PROMPT, so a document cannot choose who
     does the work or when.
2. **Owner:** `assign (this) to <name>` as in 17.5. The name now ends at the next instruction
   (`with`, `reviewer`, `deadline`, `due`, `by`, `in`, `dengan`, a comma …), so "assign this to
   Staff P with reviewer Staff D" proposes Staff P. `ask <name> to …` (also `minta <name>
   untuk`, `suruh <name> buat`) also names the owner: the shortest text before `to`. A phrase
   like "ask the bank to confirm" names nobody in Staff, so it is flagged and the rules' owner
   stays. The routing note says `(WhatsApp PROMPT)` or `(Email PROMPT)`.
   **Amended 10 Nov 2026 (owner's approval): the AI reads the PROMPT first, the rules are the
   fallback and the check** (`pipeline.decide_prompt`):
   - One Gemini call per PROMPT gets today's date and **only the PROMPT line** (masked, at most
     1,000 characters; never the request text or a PDF) and returns `owner`, `reviewer`,
     `deadline`. Names not written in the line are dropped; so is a deadline in the past or more
     than a year away. Anything the AI supplied flags the task `PROMPT read by AI - check`.
   - Owner and reviewer: the AI's name, matched to Staff by rules (exact, then a small typo:
     difflib ratio ≥ 0.8 to a full or first name with one clear best, flagged `PROMPT: owner
     "<typed>" read as <name>`). If it matches nobody, the rules decide: the name in
     `assign to X` / `ask X to` / `assign X to …` / `tugaskan X untuk …`, else a Staff member
     named anywhere in a PROMPT with an assign word (`assign`, `ask`, `minta`, `kasih`,
     `tugaskan`, `suruh`), not counting the reviewer. When the AI and the rules name different
     people, the AI's is used and flagged `PROMPT: owner unclear (rules read <name>) - check`.
   - Deadline: when the rules also read a date, **the rules' date wins** and a different AI date
     is flagged `PROMPT: deadline unclear (AI read <date>) - check`; otherwise the AI's date.
   - With the AI off, failing or timing out, the rules alone decide (as before), so a request is
     never lost (D15). Nothing found is flagged `PROMPT: "<name>" not found in Staff` or
     `PROMPT: couldn't read who to assign`.
3. **Reviewer:** `reviewer <name>` (also `with reviewer`, `reviewer is`, `reviewed by`,
   `direview oleh`), matched against Staff like the owner. A match fills `Reviewer` and sets
   `Needs review` = `Yes`. An unknown name is flagged `PROMPT: reviewer "<name>" not found in
   Staff`; a reviewer who is also the Doer is flagged.
4. **Deadline:** beats the message, the PDF and the AI, and their deadline flags are dropped.
   - Counted: `deadline 3 days from now`, `in 3 days`, `3 hari lagi`, `dalam 2 minggu`,
     `tomorrow`/`besok`. Calendar days from the day the request is logged; a Saturday or Sunday
     moves to the Friday before (as D2).
   - Typed: a date within 20 characters after `deadline`, `due`, `by`, `before`, `sebelum`,
     `tenggat` or `paling lambat`, kept as typed. A date in the past is flagged `PROMPT deadline
     already passed`.
   - Weekday, after one of those words: `this friday` / `jumat ini` = the coming Friday, today
     included; `friday` alone = the next Friday after today; `next friday` / `jumat depan` /
     `friday next week` = the Friday of next week. English and Indonesian day names; `Minggu`
     is not read as Sunday (it also means "week"). Kept as typed, even on a weekend.
   - On WhatsApp the "Reply YES" deadline question is not asked (the sender just said it), and a
     late PROMPT (17.5) with a deadline closes an open question.
5. **Approval is unchanged:** the task stays `Proposed` until the Manager approves it, whoever
   sent the PROMPT.
6. A late WhatsApp PROMPT (within 5 minutes, task still `Proposed`) applies all three overrides,
   with one AuditLog `PROMPT applied` row per field changed.
7. Not covered: a PROMPT in an email reply to an already-logged thread is added to Notes like any
   reply; use the `assign … to …` command there.

## 22. Reminder schedule and replies (v1.4 part 2; approved by the project owner, 10 Nov 2026)

Replaces section 8's 09:00 digests and section 17's daily WhatsApp reminder. Built in three
parts: **A** (schedule, outbox, notice queue, templates: built), **B** (WhatsApp buttons and
lists, `_conversations`, ProgressLog, blocked, extension, snooze, undo, permissions) and **C**
(typed replies read by the LLM first, the rules as fallback). Decisions 1–9 of the 10 Nov plan
were accepted as recommended; they are folded in below.

**Schedule (part A, `app/reminders.py` pure, `app/schedule.py` the run).** Asia/Hong_Kong,
working days only: Monday–Friday, not a Config `Holidays` date.
- Config (all optional, defaults shown): `Workday start` 10:00, `Workday end` 19:00,
  `Reminder time morning` 10:00, `Reminder time manager` 10:15, `Reminder time due today` 14:00,
  `Reminder time last call` 16:30, `Max reminders per day` 3, `Holidays` (dates separated by
  `;`), `Remind days before due` 7, 3, 1. `Stale after (days)` stays. `Reminder time` is retired.
- Cloud Scheduler `grc-reminders` calls `POST /jobs/reminders` every 15 minutes on weekdays; the
  app decides. Each slot is processed once per working day (a `slot:<name>` row with Person `*`
  in `_reminders_sent`), at the first run at or after its time and before `Workday end`.
- **Morning:** one message per person combining every rule that fired for them: due in N days
  (N in `Remind days before due`) and overdue (to the Doer), not updated for `Stale after
  (days)` (Not Started, In Progress or Returned, by `Last updated`, else `Start / received`; to
  the Doer), waiting for review (In Review; to the reviewer, section 19).
- **Manager (10:15):** the team summary to every Manager in Staff (none: Config `Manager
  email`): overdue, due today, waiting for review, awaiting approval (Proposed), blocked (On
  Hold), plus section 8's manager extras (load threshold, interns leaving, AI unavailable,
  Recurring rows skipped).
- **Due today (14:00):** tasks due today that are not Done, to the Doer and the Owner.
  **Last call (16:30):** the same, plus every Manager.
- **Cap:** at most `Max reminders per day` reminder messages per person per day; the manager
  summary and event notices do not count (decision 6). Triggers over the cap, or whose send
  failed, are kept in `_reminders_sent` without `Sent at` and merged into the person's next
  scheduled message (the next working day's morning when none is left that day); a deferred
  rule is relabelled to how things stand then (yesterday's "due today" is overdue).
- **Never twice:** rule + task + person is sent at most once per date (`_reminders_sent`:
  `Date`, `Rule`, `Task ID`, `Person`, `Channel`, `Sent at`; rows kept 21 days).
- `Reminders paused` = Yes: nothing is sent and nothing kept.
- Proposed and Done tasks are never reminded (Proposed appears in the manager summary).

**Channels.** Staff `Reminder channel` (`Email` / `WhatsApp`); blank = WhatsApp when the person
has a `WhatsApp` number and `WhatsApp opt-in` is filled (not `No`), else email. WhatsApp
reminders are templates (they work outside the 24-hour window), each with one quick-reply
button **Lihat tugas** whose payload is `view:<slot>:<yyyy-mm-dd>` (part B handles the tap). A
failed WhatsApp send falls back to email; an email reminder lists the tasks by rule and how to
reply. Templates (`whatsapp_templates/*.json`, category Utility, language `id`): `grc_pagi`,
`grc_jatuh_tempo`, `grc_ringkasan_manager`. Template parameters are one line (no line breaks).

**Event notices outside working hours (`app/events.py`).** Assigned, review requested,
approved, returned (part B adds blocked and extension) go out at once between `Workday start`
and `Workday end` on a working day. At any other time they wait in `_event_queue` (`Queued at`,
`Kind`, `Task ID`, `Note`) and `/jobs/reminders` sends them at the next Workday start, by email
and WhatsApp alike (decision 7). Assignment emails from `/jobs/changes` simply stay pending
until a run inside working hours. If the queue tab is missing the notice is sent at once (D15).

**Outbox (`app/outbox.py`).** Every message the bot sends (reminders, notices, assignment
emails, command replies, WhatsApp replies) is a `_outbox` row: `Sent at`, `Channel`, `Message
ID` (WhatsApp wamid or Gmail message id), `Thread ID` (Gmail), `Person`, `Task IDs`, `Kind`;
rows older than 60 days may be pruned. A Staff email reply in a thread whose bot messages name
exactly one task acts on that task (commands need no ID); a reply in a bot thread that is not a
command is added to that task's Notes, or answered with how to update. **It is never logged as a
new request.** The hidden tabs come from the Apps Script `installServiceTabs()`; `/health`
warns while one is missing.

**Part B (built 10 Nov 2026; `app/wa_ui.py`, `app/progress.py`).** Staging note: until part C,
plain typed WhatsApp text that is not a command and does not reply to a bot message stays
intake (as in section 17); decision 1 completes with part C's `request` intent. Taps,
questions and commands typed in reply to a card or notice (`context.id` → `_outbox`) are
updates. Every action is a section 19 command (`blocked`, `extend`, `approve extension`,
`reject extension`, `snooze`, `undo`, `G-0012 70`, and `70%` in reply to a message about one
task), so email replies get them too. Extension and snooze dates accept `20 Nov`, `20/11/2026`,
`2026-11-20` and the section 21 forms (`this friday`, `in 3 days`). An overdue task cannot be
snoozed (never past the due date). Notices on WhatsApp: `assigned` and `in_review` still go by
email too (they carry the files); approved, returned, blocked and extension notices go by
WhatsApp instead of email to WhatsApp-channel people. Specified: The tap on **Lihat tugas** opens the 24-hour window: up to 5
task cards (earliest due first; the rest as a list), each "<ID> – <title>, due <date> (<n>
days), progress <p>%, <status>" with [Update progres] [Kirim review | Selesai] [Lainnya].
Update progres → list 25/50/75/90/100% → saved. Lainnya → list: Selesai (asks for proof),
Terhambat (asks the reason), Minta perpanjangan (asks the date), Ingatkan besok, Lihat file.
Reviewer: [Approve] [Return]; Manager: [Setuju] [Tolak] for extensions. Multi-step answers use
hidden `_conversations` (Person, Channel, Pending action, Task ID, Value, Started at, Expires at;
30 minutes, then the bot says so and stops). `_wa_window` keeps each person's last inbound time:
notices inside the window are interactive messages, outside it the template `grc_update_tugas`.
Reply mapping order: button id (e.g. `progress:G-0012:50`), `context.id` → `_outbox`, Gmail
thread → `_outbox`, a task ID in the text, the LLM's task (part C), the person's only open task;
else a list of their open tasks (at most 10, earliest due first). Button and list taps are
parsed by code only, never sent to the AI, and save directly (decision 2).
Typed WhatsApp text (decision 1): a forwarded message, a message starting `PROMPT` and a file
not replying to anything are intake (section 17); any other text from someone with open tasks
is a reply. Updates: progress sets Progress and Last updated (Not Started → In Progress);
blocked → On Hold with the reason (Notes), Owner and Manager notified; extension → the Manager
decides, the due date changes only on Setuju; review and done use section 19 (Done keeps its
`Link`-already-filled exception, decision 4); snooze skips that task's reminders for that
person until a date (at most 2 working days, never past the due date; hidden `_snooze`); undo
reverses the person's last change on that task within 24 hours from ProgressLog (field values
only; notices already sent stay sent; not for approve/return, decision 9). Every change: a
**ProgressLog** row (Timestamp, Task ID, Person, Channel, Field, Old value, New value, Note,
Message ID) and AuditLog. Permissions: Doer, Owner, Manager may update, block, snooze, send for
review, mark done and ask for an extension; reviewer or Manager approve or return; Manager only
approves extensions; delegation stays as section 19 (decision 3). Unknown senders are refused;
incoming messages are deduped by message id.

**Part C (built 10 Nov 2026; `app/extract/reply.py`, `app/replies.py`).** As built:
- WhatsApp, after confirmations, open questions, `help`, PROMPT, the deadline YES and an open
  30-second draft: typed text (and a file whose caption names a task or that replies to a bot
  message) from someone with open tasks, or replying to a bot message, goes to
  `replies.understand`. The AI's `request`, a forwarded message, a file not about a task and
  text from someone with no open tasks are intake. With the AI off or unsure and the rules
  finding nothing, plain text stays intake unless it replied to a bot message (then: "not
  understood" with examples).
- Email: replies in a thread the bot started (`_outbox`) go to `replies.understand`; other
  first-line commands (section 19) still parse by rule. A YES / NO (`yes, thanks` counts; a
  line with "but" does not) to a pending change is checked first; anything else drops it.
- A pending change is a `_conversations` row (step `confirm`, Value = JSON: command, task,
  value, original message id, WhatsApp media ids or the email id for attachments, fetched again
  on Ya). One per person; a new typed change replaces it. Reads (task lists, files, questions)
  run at once; changes in `lifecycle.CHANGES` always wait. A missing reason, date or proof
  starts the matching question instead. New command `note G-0012 <text>` (intent `note`).
- The AI's reply wording is never sent as fact: questions are answered from the Sheet, and the
  change shown for confirmation is built by code (`replies.describe`).
Specified: Typed text (WhatsApp and email replies) goes to the LLM first
(`prompts/reply_v1.md`, versioned, at least 10 Indonesian/English examples) with the masked
text, the person's role, their open tasks (ID, title, due date, status, progress, needs review),
the task already linked by context or thread, and today's date. Output, validated with pydantic:
`task_id` (one of the given tasks or null), `intent` (progress, blocked, extension, review, done,
snooze, note, question, list, help, request, unknown), `progress` 0–100 or null, `note`,
`requested_date`, `reply_to_user` (short, in the user's language), `confidence` 0–1. The rules
(section 19 commands plus `70%`, `G-0012 70`, `setengah`, `snooze`/`besok aja`, `undo`, `help`)
take over when the AI is Off, fails or times out (8 s, one retry), returns invalid JSON or
confidence < 0.6; if they find nothing, the bot sends the task list or help. No typed change is
written without confirmation (WhatsApp [Ya] [Ubah] [Batal]; email "Reply YES to confirm");
questions are answered from the sheet at once. Logged per call: provider, model, prompt
version, latency, confidence, fallback; never the text.


## 23. Accepting an assignment (16 Nov 2026; withdrawn 17 Nov 2026, replaced by section 26)

The Yes/No acceptance step was removed before go-live at the owner's request: the Manager always
assigns by PROMPT, so a second confirmation is not wanted. There is no `Acceptance` column and no
`grc_tugas_baru` template. A PROMPT assignment now starts the task at once (section 26).

## 24. Updates by any email, status, before → after (v1.5 phase 2; approved 16 Nov 2026)

- **A new email can be an update.** Before this, only replies in a bot thread were read as
  updates. Now a new email (not a reply) from a Staff member can be one too.
  - It is read the same way: the AI first, the rules as the fallback.
  - It counts as an update only when it is about one task:
    - a task ID that exists, in the subject or the body; or
    - with the AI on and no ID typed: the AI names one of the sender's own open tasks. The
      person's "only open task" guess does not count here.
  - It is never read as an update when it is forwarded mail (a `Fwd:` subject, a header
    block or a "Forwarded message" line) or has a PROMPT line.
  - It is not an update when it names two or more different tasks.
  - A new email whose first line is a command (`G-0012 60`, `review G-0012 …`) follows the
    same rules: forwards and PROMPTs stay requests, and NO logs it as a request.
  - Without a task ID, it is also never read as an update when it has attachments, the
    sender has no open tasks, or the AI is off.
  - If the AI says `request` or `unknown`, or the rules find nothing, the email is logged as a
    request exactly as before. **Changed by section 30:** an email that names an existing task
    is never logged on its own; it gets a hint, and "NEW" in reply logs it.
  - Questions such as "When is G-0012 due?" are answered from the Sheet.
- **Nothing is lost (D15).** A change from a new email waits for YES like any typed change.
  - The confirmation adds: "Reply NO if this is a new request instead: it is then logged as
    one".
  - NO logs the original email as a request: row first, then acknowledgement and label.
    "No, this is a new request" counts as NO.
  - The question is removed only after its answer has been acted on, so a failure is retried
    with the question still open.
  - A YES or NO after the 30 minutes gets "that question expired, nothing changed". A late NO
    to a new email still logs it as a request.
  - Until YES or NO, the original email stays in the inbox, read.
  - With the AI on, every new email from a Staff member with open tasks costs one extra reply
    read. Its text is masked as in section 22.
- **`status G-0012`.** Also `how is G-0012`, `gimana G-0012`, `cek status G-0012`, or
  `status` alone in reply to a message about one task. It works on WhatsApp and by email,
  for any Staff member and any status.
  - The answer comes from the Sheet: due date and days left, status, progress, Doer and
    reviewer.
  - When they apply, it adds: waiting for acceptance or manager approval, the last "Blocked …"
    note, the review notes, the flags and the last update.
  - "kapan deadline G-0012?" (an AI `question`) gets the same text.
- **Before → after.** The confirmation line shows what the Sheet holds now and what it
  becomes:
  - `Progress G-0012: 40% → 70%`; with `(status → In Progress)` added when the task is Not
    Started.
  - `Status G-0012: In Progress → On Hold (terhambat): …`
  - `Minta G-0012 due 20 Nov 2026 → 27 Nov 2026`
  - `Serahkan G-0012: doer Staff A → Staff P`
  - The same pattern for review, done, approve and return.

## 25. Tasks with several people: one Doer plus Support (v1.5 phase 3; approved 16 Nov 2026)

A task keeps one Doer, who is accountable. Everyone else helping is listed in the existing
Master column `Support`, `; `-separated (a `,` is read too). The Sheet's existing formulas
(`Weighted open load`, `Support share`) are unchanged.

- **Setting it.**
  - A PROMPT whose names are joined by *and / dan / & / , / sama / serta*: "assign this to Cia
    and Enzo". The first name is the Doer and the others are Support. This is read by rules
    only; the AI may still pick the owner.
  - Each name is matched on its own, with the usual small typo allowed (and flagged). If the
    first name can't be read (unknown, or a first name two people share), the owner is flagged
    as not found. The next person is never moved up to Doer.
  - *with*, *plus* and *bersama* do not join names ("with Staff D as reviewer" is a reviewer).
    Polite words after a comma ("Staff D, thanks") are not names.
  - Names joined by *or / atau* are alternatives: nothing goes to Support, and the rules
    flag the owner as unclear, as before.
  - The reviewer, the Owner and the Doer are never Support.
  - The Manager's `assign G-0012 to Cia and Enzo` sets the Owner and Doer (R4/R5) and replaces
    Support. One name leaves Support as it is.
  - Only the Manager can assign several people. On a task waiting for acceptance (section 23),
    the reassign does the same.
- **Telling them.**
  - The assignment email goes to the Doer, cc the Owner and Support, with the same files. It
    lists Doer, Support and who does what.
  - Only the Doer is asked to accept.
- **Reminders.** Support gets the due-today and last-call reminders. The morning message
  (days before due, overdue, stale) stays the Doer's.
- **What Support can do.**
  - Supporters can update progress, add notes and mark the task blocked, by email, WhatsApp
    or typed text.
  - Review, done, extension and snooze are for the Doer, the Owner and the Manager. Support
    gets "only <Doer> can do that".
  - The supported task shows in their `tugas` list marked `support`. Its WhatsApp card has
    only **Update progres** and **Lainnya**.
  - `status` lists the supporters.

## 26. A PROMPT assignment starts the task; who may assign (approved 17 Nov 2026)

Replaces section 23 and changes section 21's "the task still waits for the manager's approval"
for PROMPTs from people who may assign.

- **Who may assign.** Only the Manager and full-time staff (Role `Full time`; the old `Staff`
  reads as full time).
  - The Manager may assign anyone.
  - Full-time staff may assign themselves or someone who reports to them (`Reports to`), as in
    v1.4 A2.
  - Interns and additional help cannot assign. Their PROMPT is ignored: the request is logged
    and routed by the rules, flagged `PROMPT ignored: only a Manager or full-time staff can
    assign work`. Their `assign G-… to …` is refused with the same reason.
- **A PROMPT that may assign starts the task.** Status `Not Started` straight away; the change
  job emails the Doer the assignment with the original files (cc the Owner and Support) on its
  next run, within 2 minutes in working hours (section 22 hours still apply). The sender's reply
  says "Assigned to X; started".
- **It waits for the Manager instead** (Status `Proposed`, flagged `PROMPT: waiting for the
  manager (…)`) when:
  - full-time staff name someone who does not report to them;
  - the AI and the rules disagree on the owner (`PROMPT: owner unclear … - check`);
  - the person's internship has ended or ends before the due date;
  - no owner could be read (unknown name, names joined by "or").
  "is a manager" and "is additional help" do not hold a PROMPT: they only stop the routing
  rules from proposing those people (R3).
- **No PROMPT** (rules-only routing): unchanged, the task waits for the Manager's approval.
- A late WhatsApp PROMPT (section 21.6) follows the same rules; from someone who may not assign
  it is added to Notes only.

## 27. YES / NO with the files (approved 17 Nov 2026)

Brings back the Doer's answer of section 23, but after they have the files. Section 26 still
decides who may assign and when a PROMPT waits for the Manager.

- **Logging.** A PROMPT assignment that may start (section 26) is written `Proposed` with Master
  `Acceptance` = `Pending`. Naming yourself needs no answer (`Not Started`, `Accepted`). Without
  the `Acceptance` column the task simply starts (`Not Started`), as in section 26.
- **The email.** The change job (working hours) sends the Doer the usual assignment email:
  original message, files attached, cc Owner and Support. It starts with "Reply YES to start
  this task (Status becomes In Progress). Reply NO and the reason if you cannot take it" and
  its subject ends "– reply YES or NO". Acceptance becomes `Asked`; the email is recorded in
  `_outbox` as kind `accept_ask`. On WhatsApp the Doer also gets [Terima] [Tolak] (template
  `grc_tugas_baru` outside the 24-hour window).
- **YES** (a YES in the thread, Terima, a typed "ya" in reply on WhatsApp, `accept G-…`):
  Status `In Progress`, Acceptance `Accepted`. Nothing else is sent.
- **NO + reason** (also Tolak, then the reason; `decline G-… <reason>`): stays `Proposed`,
  Acceptance `Declined`, flagged `Declined by <name>: <reason>`; every Manager is told with the
  hint `assign G-… to <name>`, which sets `Pending` again, so the new person gets the email.
- Only the Doer answers. An unclear reply in the thread gets a hint. The morning message lists
  unanswered assignments first; the manager summary has "Waiting for acceptance".
- If the files cannot be fetched from the bot mailbox, the email is held (Acceptance stays
  `Pending`) and the next run tries again: nobody is asked without the files.
- If the Manager starts the task in the Sheet himself (Status out of Proposed), the question is
  cleared (Acceptance blank); a later YES gets "not waiting for your answer".
- "assign this to me", "kasih ke saya" in a PROMPT mean the sender (only right after an
  assignment word, so "saya minta deadline Jumat" stays as it is).

## 28. Review loop reminders and submission reports (approved 17 Nov 2026)

- **Approved → submit.** Every morning until the task is Done, the Doer's morning message lists
  it as "Approved: submit it, then reply: submitted G-… <how>". The approval notice says the same.
- **Returned → revise.** Every morning until it is back In Review, the Doer's morning message
  lists it as "Returned with feedback: revise and send review G-… again"; the return notice
  carries the review notes and `status G-…` shows them. Returned no longer also counts as stale.
- The manager summary adds "Approved, not submitted yet" and "Returned for changes"; "Awaiting
  approval" no longer counts tasks waiting for the Doer's YES (they are under "Waiting for
  acceptance"). The WhatsApp summary keeps its five numbers.
- **Submission report** (`submitted G-0012 hardcopy to OJK today 15:30`, "sudah dikirim …",
  "terkirim …", a Gemini `submitted` reading of plain words, or **Sudah dikirim** on the
  WhatsApp card, which asks how and when):
  - The method is read by rules from the words (Hardcopy, Email, WhatsApp, Portal, Fax; the
    first one named wins); the date and time from "today", "kemarin", "24/10", "2026-10-24",
    "23 Okt", "15:30", "jam 3" (1-6 o'clock without "pagi" is the afternoon). A date without a
    year more than 60 days ahead is last year's. No time means now. No method, an impossible
    date, a future time or a later word ("besok", "nanti"): the bot asks "How and when was it
    submitted?" and changes nothing (no YES question). The moment read is kept with the
    question, so YES writes what was shown.
  - It writes Status `Done`, `Submitted date`, and the optional Master columns `Submission
    method` and `Submitted at`, and adds "Submitted <when> by <name>: <as typed>" to Notes. A
    file or link with it is kept as proof (optional). A typed or emailed report waits for YES
    like any typed change; the answer to the WhatsApp **Sudah dikirim** question saves at once,
    like every button flow (section 22).
  - A task that needs review must be Approved first. Support cannot submit (the Doer's).
  - Every Manager, and the Owner when not the Doer, is told by email or WhatsApp: how, when,
    the details and the due date.
- The typed `done` command (proof file required) still works.

## 29. The Manager changes the sheet by prompt (approved 17 Nov 2026)

The owner asked for an interactive bot: Pak Dicki can have it write in the sheet. Scope chosen:
Master, Staff and Config, always shown first and applied on YES.

- **Who and how.** Only Staff with Role `Manager`, by a new email, a reply, or WhatsApp text.
  Forwarded mail and a PROMPT line are never edits (they are requests).
  - Fixed form, one change per line: `edit G-0012 Priority = High`,
    `edit staff Staff A Reports to = Staff K`, `edit config Reminder time morning = 09:30`.
  - Otherwise, with the AI on, plain words ("ubah deadline G-0012 jadi 5 Des", "Staff A lapor ke
    Staff K", "reminder pagi jam 9:30") go to Gemini (`prompts/edit_v1.md`) with the masked
    message, the tab column names, the Staff names, the Config settings and today's date. It
    answers `is_edit` and the cells; not an edit or under 0.6 confident: handled as before.
    With the AI on, every Manager message that is not a command costs one such call.
- **Checks (code, not the AI).** The row must exist (task ID in Master, a Staff name, a Config
  setting; a new setting is added as a row) and the column must be in the tab's header. Never
  written: Master `ID`, `Weight`, `Source ID`, `Original message`, `Files`, `Last updated`;
  Staff `Name`, `Staff ID`, `Weighted open load`. Dates, Progress and Status are read by rules;
  Owner / Doer / Reviewer / Support must match Staff names (section 21 rules). "-" clears a
  cell. At most 20 changes per message (the rest are listed as left out). What fails is
  listed with the reason. Every new value is also checked against the model the sheet is
  loaded with (the task row, the Staff row, the whole Config): a value the service could not
  read back ("Workday start = banana", "Role = Boss") is refused, as it would stop every job.
  A command (`approve G-…`, `status G-…`) is never sent to the edit reader. The Manager's own
  Staff `Email` and `Role` are never changed by prompt (one typo would remove his rights).
- **Confirmation.** "Reply YES to confirm" with one line per cell, `G-0012 · Due date:
  2026-11-20 → 2026-12-05` (WhatsApp: [Ya] [Ubah] [Batal]). The question goes to the Manager's
  own inbox or phone, and an email YES counts only in the thread that asked, so a forged
  sender's YES elsewhere confirms nothing. The changes are checked again on YES. An edit Gemini
  read from a new email whose changes all fail is handled as a request.
  An edit Gemini read from a new email adds "Reply NO if this is a new request instead" (NO
  logs it, D15); the fixed form's NO only cancels.
- **Record.** Every cell goes to AuditLog (`Prompt edit (Master|Staff|Config)`, old and new
  value). Master changes also go to ProgressLog and update `Last updated`, so `undo` works for
  them; Staff and Config changes are undone by another edit.

## 30. Replies always reach their task (live report 1 Dec 2026; approved 15 Dec 2026)

**What happened (G-0008).** The Doer replied in the task's thread with a file: "I'm done, here's
the file, and please ask Pak Dicki for review". Gemini gave no answer. At 15:09 the reply matched
the bot's thread, was not understood and was added to Notes with no answer (the file unused). At
15:51 she sent it again as a new email with the task's subject; it was not understood and, as
section 24 then allowed, logged as a new task (G-0009). End-to-end tests replay both
(`tests/test_e2e_mail.py`); bug IDs below are those of the test files.

- **Which task.** In this order: the bot's own thread (`_outbox`); the request's own thread
  (`GRC/Logged`); `[GRC] G-0008` in the subject (every bot email carries it, so a reply whose
  thread Gmail split still counts); exactly one existing task ID in the subject or the text
  (quoted mail left out). An email naming several tasks gets "send one message per task".
- **Never a new task (C3).** A Staff member's email that names an existing task is an update:
  understood → the usual flow; not understood → a hint. It is never logged as a request on its
  own. These stay requests: forwards and mail with a `PROMPT:` line, unless they reply to the
  task's `[GRC]` email; and a new email from someone outside Staff. A new email (not a reply)
  that names a task can still be a request: the hint offers "reply NEW", and NEW logs it (D15).
- **Never silent (C1, C18, C20).** A message about a task that is not understood goes to the
  task's Notes and the sender gets a hint naming the task and its one-line commands. The only
  exceptions: acknowledgements ("ok thanks", "noted", "terima kasih"), which are only noted;
  people outside Staff, whose replies are noted without an automatic answer. A YES or NO with no
  question open in its thread gets "Nothing is waiting for your YES or NO in this email" and
  the tasks still waiting elsewhere; it is never logged. An answer the bot could not send leaves
  `_failures` row `reply:<message id>`.
- **Notes hold words, not signatures (M2).** The noted text ends at the signature ("--", the
  sender's own name, or a contact line such as "P +852 …").
- **Fixed commands do not depend on the AI (C9).** A command with its task ID (`approve
  G-0012`, `review G-0012`, `G-0012 70`), or one the reply reader has no intent for (approve,
  return, approve / reject extension, assign, accept, decline, lists, undo), is read by the
  rules and never sent to Gemini; it works the same with Gemini up or down. The reader
  (`prompts/reply_v3.md`) adds `approve` and `return` for plain words ("ok approved",
  "revisi, totalnya salah"); in reply to an "extension asked" email they approve or reject the
  extension.
- **Rules for plain words (C4).** With Gemini down: "review", "please review", "minta review",
  "tolong review / cek / periksa", "for review" — or "I'm done", "done", "selesai", "beres",
  "kelar" with a file — on a known task is the review. A file from the Doer or Owner whose words
  are still not understood is offered as the review ("I read this as: send it for review with
  the attached file"). The review preview names who gets it ("Kirim G-0008 untuk review ke
  Staff K"): the reviewer is the task's Reviewer column (section 19), never a name in the text.
- **A review needs its file (C12).** A review asked for in plain words with no file attached and
  no Link on the task gets "Which file should the reviewer check?" and nothing is sent. The fixed
  command `review G-0012` without a file still goes (the reviewer may have it already).
- **The Doer's update accepts (C11).** An update from the Doer (progress, review, done, blocked,
  extension, note, submitted, snooze) on a task still waiting for their YES / NO (section 27)
  shows "Your YES also accepts G-0012"; on that one YES the task becomes Accepted and In
  Progress, then the update is saved.
- **One open question per email thread (C17).** Each YES confirms the change asked in its own
  thread; each question expires after 30 minutes; NO drops only that thread's question. On
  WhatsApp, which has no threads, one open question per person as before. An email YES logs its
  own message id next to the update's (as WhatsApp does), and a message whose change is already
  saved is not handled again (a YES read twice after a failed label change).
- **The Manager's note assigns (C7; extends section 21).** When a Manager or full-time staff
  member forwards a request without a `PROMPT:` line and the first paragraph of their own note
  asks for an assignment ("Please assign this to Selina, reviewer Stesya, deadline 3 days"), that
  paragraph is their PROMPT: the AI reads that paragraph only, names are matched to Staff by the
  rules, and the task is flagged "Assigned from the sender's note above the forward (no PROMPT:)
  - check". The signature below is never read. An intern's note assigns nobody.
- **Signature logos are not files (M1).** Images under 100 KB (signature logos) are left out of a
  logged request's Files and of the files the bot sends with an assignment or a review.
- **Gemini failures are visible (C5).** Every failed Gemini call (reading a request, a reply or a
  Manager's sheet edit: an error, a timeout or an empty answer) adds one to `_failures` row
  `ai:<yyyy-mm-dd>` with the last error. When there were any since yesterday, the Manager's 10:15
  email summary starts with "ALERT: Gemini (AI) is failing": the count, the last error and what it
  usually means (NotConfigured: no key; 404: Config `AI model` wrong; 403: key or location; 400:
  location not supported; 429: quota; Timeout; EmptyAnswer), and that IT should run
  `scripts/smoke_gemini.py`. The WhatsApp summary template keeps its five numbers.
- **Known and not fixed (P2, tests marked xfail):** C10 an unclear reply to a reminder listing
  several tasks gets the general help text; C13 Support's review and C14 an extension to the due
  date itself are previewed and refused only at YES; C19 an update read twice gets its preview
  twice. WhatsApp keeps its own handling of messages naming a task (not part of this change).

## 31. Follow-ups from the routing evidence (15 Dec 2026)

From the evidence pack of the main email path (dd9c634). One commit per item, each with
end-to-end tests (`tests/test_e2e_followups.py`).

- **Who may send requests (D16).** Pak Dicki's rule: only the GH GRC, the VP Finance and Risk
  and the VP ICC send new requests. Config `Allowed senders` lists their addresses (an entry is
  an exact address or `@domain`; comma, semicolon or line separated). Staff (the Staff tab,
  `Email` or `Other emails`) are **never ignored**: replies, commands and updates always count. A
  new request from a Staff member who is not an allowed sender is not logged; they get "Only
  <Config `Who may send requests`> may send new requests to the GRC tracker, so this email was
  not logged. Ask one of them to forward it …". The same holds for "reply NEW" and "NO, this is a
  new request", and such a sender is never offered them. Anyone else not allowed is ignored
  (GRC/Ignored), as before. A Manager or full-time staff member keeps their PROMPT forwards
  (decided 15 Dec 2026): a new request from them is logged when it assigns the work (a PROMPT
  line, or their own note above a forward asking for an assignment), and section 26 decides
  whom they may assign. Interns never assign, so their PROMPT forwards are answered, not logged.
- **No silence.** A reply in a request's own thread whose row is not found (deleted, or its
  Source ID changed by hand) gets "I can't find the task for this thread, so nothing changed.
  Include the task ID …". Optional Staff column `Other emails` (comma-separated): a person's
  other addresses are the same person everywhere an address is matched to Staff.
- **The YES window.** Config `Confirm window (minutes)`; blank (the default) = until Workday end
  (19:00) on the next working day, holidays skipped. Previews say "This waits until <day time>".
  An expired question is kept for one more day for everyone (`propose()` never drops another
  person's expired row sooner), so a late YES always gets "That question expired (<when>), so
  nothing changed on G-xxxx. Send it again if you still want it", a second late YES the same.
  An expired review keeps its file: the answer adds "Reply review G-xxxx to send the same file
  again", and `review G-xxxx` with no attachment within that day sends that file.
- **Gemini calls.** Each kind of call has a client whose HTTP timeout equals its own limit (reply
  8 s, request and PROMPT 20 s, PDFs 60 s, sheet edits 10 s), so a call that times out stops at
  the HTTP level; the AI pool has 4 threads. One hanging call no longer blocks the next reply.
- **`_outbox`.** One inbox run reads it once (rows it records are added to that copy); appending
  to a service tab reads only its header row; the daily `/jobs/recurring` run (07:00) keeps 90
  days and reports `outbox_pruned`.
- **WhatsApp files email.** Its subject is "[GRC] G-xxxx – files", so a reply to it is about
  that task.


## 32. Questions are never tasks; a late YES never overwrites (15 Dec 2026)

Asked by the owner on 15 Dec 2026. End-to-end tests in `tests/test_e2e_followups.py`
(sections 7-10), each with Gemini up and down.

- **A question from Staff is answered, never logged.** A new email (not a reply) from anyone in
  Staff (interns included) is a question when Gemini reads it as `list`, `question` or `help`
  (or as about a task without saying which), or when its first line ends with "?" or starts with
  what / how / when / apa / kapan / gimana / berapa / status / tugas. Then:
  - about their tasks ("what is my task for today?", "tugas saya apa?", "what do I have this
    week"): **every open task** of theirs, sorted by due date, overdue and due today marked first
    ("OVERDUE –", "DUE TODAY –"). `hari ini` / `today` still shows due today or overdue, and
    adds "Other open tasks:" below;
  - about one task, by ID or title (Gemini matches the title; without Gemini, the titles of the
    person's own open tasks, at least two title words or the whole one-word title): its status;
  - which task is unclear ("how's the report going?"): "Which task? Reply with its ID." and their
    open tasks;
  - what they want is unclear: the help text and their open tasks. An allowed sender (D16) gets
    "Is this a new request? Reply NEW to log it." instead, and NEW logs the email (section 30).
- **An allowed sender's question is not logged at once.** The same NEW question goes to an
  allowed sender outside Staff (the VPs) whose new email looks like a question; NEW logs it,
  NO answers "OK, nothing was logged.". A plain request from them is logged at once, as before.
- **Gemini down: a title without an ID is never a request on its own.** A new email from Staff
  that names one of their open tasks by title but no ID, and that Gemini did not read (down,
  unsure, or `AI provider` Off), gets "Which task? Reply with its ID." and their open tasks. To an
  allowed sender it adds "If this email is a new request, reply NEW and it is logged as one.", so
  a real request that mentions a task title ("prepare the Q3 financial report format for Q4") is
  not lost (D15). The same answer when Gemini reads an update but cannot tell which task.
- **A late YES never overwrites.** A preview keeps the task's Status, Progress, Doer and Due date
  (`_conversations` Pending `before`). If any of them changed before the YES (email) or Ya
  (WhatsApp), nothing is saved: "G-xxxx changed after you were asked (Progress 40% → 80%), so
  nothing was saved. Send it again if you still want it." (WhatsApp: "… sudah berubah sejak
  ditanyakan (…), jadi tidak ada yang disimpan. Kirim lagi kalau masih perlu."). This covers a
  task cancelled, done, reassigned, put on hold or updated by someone else after the preview.
  Previews saved before this change have no `before` and are checked as before.
- **Known limits.** The question words are a fixed list; a question without "?" that starts
  otherwise ("Mau tanya soal laporan Q3") is a question only when Gemini reads it so. Title
  matching without Gemini only knows the person's own open tasks: the Manager asking about
  someone else's task by title without Gemini gets the help text or the NEW question, not its
  status (`status G-xxxx` always works).

## 33. Images in a request: only a clear signature logo is dropped (live bug G-0014, 16 Dec 2026)

G-0014: the Manager attached a reference image to a PROMPT request. It was not in `Files` and
not sent to the Doer. Cause: M1 (section 30) dropped every image under 100 KB, with no check
that it was inline or in a signature, so a small screenshot was taken for a logo. Code:
`app/extract/attachments.py` (pure), used by `_real_files` in `app/gmail.py`.

- **An image is dropped only when all of these hold:** (1) under 30 KB; (2) inline: the email's
  HTML shows it (`<img src="cid:…">` with its Content-ID) and it was not sent as a regular
  attachment (Content-Disposition `attachment`); (3) every place the HTML shows it is a
  signature block (Gmail `gmail_signature`, Outlook `Signature`, or below a sign-off line such
  as "Best regards," / "Terima kasih," / "--", or below a line that is the sender's own name,
  within about 800 characters) or an earlier message quoted in a reply; (4) for the weaker
  "below a sign-off or name" evidence only: the sender's own text does not point at an image
  ("gambar", "screenshot", "image", "foto", "picture").
- **Kept, always:** a regular attachment (whatever its name or size, even `image001.png`); an
  image pasted into the text above the signature; an image the HTML does not show; any image
  in the text of a forwarded request; anything the rule cannot place. When in doubt, keep.
  Gmail gives every attachment a Content-ID, so a Content-ID alone never means "inline".
- **Where it applies:** the request's files (`Files` cell, the acknowledgement), the files sent
  with the assignment email and by `files G-xxxx`, a review file, and an update's attachment
  check. `parse_message` also keeps an image part that has no filename (some clients).
- **Deviation from the wording of the request, decided here:** "see attached" / "lihat
  lampiran" / "terlampir" do NOT rescue an image that sits in an explicit signature block. They
  point at the attached files, which are kept anyway; if they rescued the sender's logo, almost
  every sender (everyone has a logo) would always have "a file", and the flag below could
  never fire. Image words (gambar, screenshot, image, foto) rescue an image only when its
  place is the weaker "below a sign-off" one.
- **"Mentioned attachment not found" (flag).** When a request email's text (the sender's note,
  the forwarded text, a PROMPT) says something is attached (attached, attachment, enclosed,
  lampiran, terlampir, dilampirkan, melampirkan) and no file was kept, the task gets this flag.
  The Manager's acknowledgement adds "Heads-up: the email says something is attached, but no
  file came through. Check the original email and ask the sender for the file." and the Doer's
  assignment email adds the same as "Note:". Not flagged: a confidentiality footer ("any
  attachment(s) … confidential"), and text that links to a shared file (Drive, Docs,
  SharePoint, OneDrive, Dropbox, WeTransfer). Email only.
- **Limits.** A logo pasted into a signature with no signature block, no sign-off and no name
  line (logo above the name) cannot be told from a picture and stays a file (one extra file;
  tested). Outlook's reply-history header is not recognised, so a logo in such a quote is
  dropped only when it also sits under a sign-off. The rule was tested on Gmail-web and
  Outlook-style HTML built by the test harness, not on the mail apps' real output.
- **Fixing an old task.** `files G-xxxx` re-reads the original email in the bot mailbox (not
  the `Files` cell), so once this is deployed it returns the image for a task logged before.
  The `Files` cell is not editable by prompt (section 29); it is changed by hand in the Sheet.

## 34. A refused change is answered at once; small reading fixes (16 Dec 2026)

Found in the Phase 4/5 stories (PR #12 report) and fixed here. No change to who may assign.

- **C13, C14: no preview for a change that would be refused.** `lifecycle.refusal(command, task,
  actor, staff, today)` returns why the actor cannot send a task command ("" when nothing stops
  it): the task is not active, the actor is not a party (Support may only send progress, note and
  blocked), the new date is not later than the due date, the task
  cannot go to review, there is no reviewer, or `done`/`submitted` need a review first. It runs
  **before the preview** on email and WhatsApp (the person gets the reason, nothing to confirm)
  and **again at the YES** inside `run_command` (the state may have changed since). Same words
  both times.
- **C19: a message read twice gets one preview.** If the email that asked an open question is read
  again (its label change had failed), `_email_confirmation` only labels it again. Before this it
  counted as "anything else", dropped the question and sent a second preview.
- **C10: no example task in a multi-task thread.** An unclear reply in a thread that names several
  tasks (e.g. the morning reminder) gets "Which task? Reply with its ID." and the person's open
  tasks, not the help text with the example `G-0012`.
- **C16: punctuation after the verb.** `revisi, totalnya salah` is the same command as
  `revisi totalnya salah` (`, ; :` are ignored after the verb). Bare commands with extra words
  (`approve, thanks`) are still not commands.

## 35. Speed, one YES, typed commands at once, real examples (live report G-0016, 16 Dec 2026)

Reported on 16 Dec: replies took about 2 minutes, a review preview came twice after "Yes!",
`return G-0016 <…>` kept its brackets, and "Submitted g-0016 via whatsapps" / "Already submitted
via whatsapp" were not read. Production logs were not available to this work, so the causes below
are from the code and from replays on the test harness, and say how sure they are.

**1. Speed.**
- *Measured here.* One preview message cost 19 Sheet API calls and the YES 28 (8 of each were
  `sheet_titles`, "does this tab exist?"). `SheetStore._has_tab` now remembers that a tab exists
  for 60 s (a missing tab is never remembered, so a tab added later is seen at once): 12 and 19
  calls. About 3 s saved per message [Guessing: from call counts, not timed live].
- *Not confirmed.* The probable cause of two minutes is a push arriving while an earlier run
  (e.g. Gemini reading a PDF, up to 60 s × 2 tries) holds the one-run lock (`INBOX_RUNS`): the
  push then waits for it [Likely]. Cold start (min-instances 0) and Pub/Sub delay are [Guessing].
  The backup run (every 10 minutes) cannot explain 2 minutes by itself.
- *Logs added* (no message text, names or addresses): `message_timeline` (`duration_ms`,
  `sheet_calls`, `age_s` = how old the mail was when processing began), `gmail_run_start`
  (`job_is_push`, `push_wait_ms`, `process_age_s`), `gmail_push_deferred` (a push found the run
  lock busy), `sheets_backoff` (`status`, `attempt`, `wait_s`). Pull these for the G-0016
  messages: a large `age_s` with a small `duration_ms` means the wait was before our code (push or
  cold start); a large `duration_ms` with `ai_reply_call` latency means Gemini.
- *Not changed:* `deploy.sh` still has `--min-instances 0`. See the cost note in the PR.

**2. One YES, one result.** "Yes!" was already read as YES. The second preview came from the
review message being read twice (its label change failed or lagged); the C19 check (section 34)
stops that, and the replay `test_a_yes_does_not_bring_a_second_preview…` reproduces the live order
on the code before it. Whether the live revision had C19 is unconfirmed. `okay, okey, yep, yup,
sure` were added to `YES_WORDS` (`yes pls`, `ok yes`, `ya sudah`, `iya` were already read).

**3. A typed command is applied at once (replaces "preview + YES" for these).**
- Applies when the rules read a fixed command **with its task ID typed** (`review G-0016`,
  `approve G-0016`, `return G-0016 notes`, `submitted G-0016 …`, `G-0016 70`, `blocked G-0016 …`,
  `extension G-0016 date`, `approve extension G-0016`, `assign G-0016 to Name`, …). The answer
  says what changed. Plain words read by the AI, and commands without an ID, still get the
  before → after preview and YES.
- *Guards:* a command line longer than 400 characters stays a preview; a verb that takes free text
  (`blocked`, `return`, `note`…) followed by more than four words of value stays a preview, and so
  does a NEW email whose body has sentence-like content below the command line (otherwise a
  request that happens to start with "Review G-0001 again with the new circular…" would be
  executed instead of logged, and the NO → request path of section 30 would be lost).
- *All permission and state checks run before anything is applied* (`lifecycle.refusal`, section
  34) and a refusal is the whole answer: C13 and C14 are closed by this. `review` with no file
  anywhere (this message, the open question, a link) is refused: "Attach the file to review
  G-0016…".
- *UNDO.* The reply ends "Reply UNDO within 24 hours to reverse it." **Deviation from the request,
  confirmed by the owner on 16 Dec 2026, **reversed later the same day by section 36 (everything is undoable)**:** `approve`, `return` and the extension decisions already tell other
  people (the Doer, the Manager) and are `NO_UNDO` since decision 9, so their reply says "This
  can't be undone (the people it concerns were already told)." instead of promising an UNDO that
  would refuse.
- Same on WhatsApp (`wa_ui` / `whatsapp._run_now`).

**4. Placeholders.** `commands.unwrap` removes one pair of surrounding `< >` from a command's value
(`return G-0016 <tolong update …>` → notes `tolong update …`) and treats a template word alone
(`<reason>`, `<how and when>`, `<what to change>`, `<alasan>`, `<nama>` …) as no value. No bot email
shows a placeholder any more: `return G-0016 fix the totals on page 3`, `submitted G-0016 via email
today 15:00`, `blocked G-0016 waiting for finance data`, `assign G-0016 to Budi` (a fake name; the
text is the same for everyone). Test: `test_no_email_the_bot_sends_shows_a_template_placeholder`.

**5. Submission wording.** Task IDs were already case-insensitive. Lead-in words (`already`, `udah`,
`sudah`, `I've`, `just`, `ok`, `ya`…) are skipped, **only when a submission verb follows**
(`submitted`, `submit`, `dikirim`, `terkirim`), so no other command changes meaning. In an
Approved task's thread, with no ID, "Already submitted via whatsapp" is a preview "Approved → Done:
submitted by WhatsApp, <email's time>" and YES saves it. Method words: `whatsapp(s), whatsap, watsap,
watsapp, wasap, wa, w/a, wapp`; `email(s), e-mail, e mail, mail, gmail`; `hardcopy, hard copy,
hard-copy`; `portal`; `fax`. No date or time means the email's time. Only a text with no method at
all asks "how and when".

**Limits.** The AI's reading of these phrases is covered by a scripted reader; real Gemini is
unchecked until LIVE_TEST G1–G12 are run. A method not in the list (e.g. "telegram") is not
guessed: the bot asks.

## 36. No gap: confident readings apply at once; everything is undoable (owner, 16 Dec 2026)

Decided after the G-0016 replay: the Doer should not have to say YES to send a file for review, the
reviewer should not have to say YES to approve, and a mistake must be fixable. This changes
section 22 C (every AI reading waited for YES) and reverses decision 9 and section 35's
"approve, return and extension decisions can't be undone".

- **Confidence bands** (`replies.AT_ONCE_CONFIDENCE = 0.70`, `extract/reply.MIN_CONFIDENCE =
  0.50`). Gemini's reading of a reply is: **0.70 or more** → applied at once and answered in one
  line ending "Reply UNDO within 24 hours to reverse it."; **0.50 to under 0.70** → the
  before → after preview and YES, as before; **under 0.50** → no reading (rules fallback, then a
  hint), as before at 0.60. The floor was 0.60.
- **Only for a reply in the task's own thread, or one that names its task ID.** A new email that
  merely sounds like an update still waits for YES / NO (it may be a request, D15). A `note` is
  never applied at once. Permission and state checks run before anything is applied (section 34).
- **UNDO reverses any change, within 24 hours, by the person who made it** — review, approve,
  return, submission, extension decision included (`progress.NO_UNDO` is only "Undo": an undo is
  not undone). The people the first notice went to get a withdrawal notice:

  | Undone | Told | Subject |
  |---|---|---|
  | Sent for review | the reviewer | `review withdrawn` |
  | Review file replaced | the reviewer (the earlier file, again) | `review requested` |
  | Approved / Returned | the Doer | `approval withdrawn` / `return withdrawn` |
  | Submitted | Manager and Owner | `submission withdrawn` |
  | Extension approved / rejected | the Doer | `extension reopened` |

  WhatsApp has the same notices (`wa_ui._notice`). Review notices never wait for the next
  Workday start (`IMMEDIATE_EVENTS`): a stale file could be reviewed meanwhile.
- **An UNDO is refused when the task moved on** — `Status`, `Due date` or `Doer` no longer as the
  change left them ("G-0001 changed after your change (Status is now Done)"). Example: the
  reviewer approved, the Doer submitted, the reviewer's UNDO would put a Done task back in review.
  The Doer's own UNDO of the submission comes first, then the reviewer's.
- **Correcting a review already sent.** `review G-0001` + a new file while the task is still In
  Review replaces `Review file` and sends the reviewer the corrected file ("It replaces the one
  sent before"), with the same subject as the request so Gmail shows one conversation
  [Guessing: grouping by subject, not by message headers; not tried on real Gmail]; his
  approve / return on that email works like the first. With no file it says how. Once the
  reviewer has approved or returned, the file can't be swapped ("can't go to review now"); if he
  returned it, the Doer fixes it and sends it again. Withdrawing instead: `UNDO`.
- **Limits.** The 0.70 bar is a number chosen by the owner, not measured: real Gemini's
  confidence for these phrases is unchecked until LIVE_TEST H1–H12. A wrongly-read approve or
  return now reaches people before anyone checks it; UNDO and its withdrawal notice are the
  remedy, and by then the Doer may have acted on the first notice.

## 37. A helper column on Master (live report, 16 Dec 2026)

A numbered helper column (`Row`, 2..1000, at `Master!AR`) lets a Sheets canvas bind to a fixed
range. Before this change every row with a number in AR counted as used, so the next task was
written to row 1001 (`SheetStore.append_task` appends after the last row with any non-blank cell,
not at the first empty row and not by ID). Now `append_task` calls
`TabData.last_row_number(HELPER_COLUMNS, headed_only=True)`: only columns that have a header and
are not named `Row` count, so the helper (named `Row`, or with no header at all) is ignored. A row
typed by hand without an ID but with data in a real column still counts, so the bot never writes
over it. The bot never writes into AR either: the new row is written from A to the last data column only, so nothing depends on the Sheets API skipping empty cells.
Limits: a helper column with any other header name still counts (add it to `HELPER_COLUMNS`); the
canvas range is fixed, so the 1000th task row is not shown. Reads were never affected: `tasks()`
keeps only rows with an ID.
