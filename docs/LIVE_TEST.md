# Live test: the bot mailbox end to end

Run after any mailbox, token or deploy change. Everything here is done in Gmail, the sheet and
the Cloud console; no terminal. All test text below is fake.

**Before you start**
- Config `Allowed senders` includes the test sender (e.g. `@brifins.com`), and does **not** include
  the address in test 4.
- Send every test **to the bot mailbox**, from a person's account (never from the bot itself).
- Do not open the test emails in the bot's Gmail before the run: the bot only takes unread mail.
- To run now instead of waiting up to 10 minutes: Cloud console > Cloud Scheduler > `grc-gmail` >
  ⋮ > **Force run**.

| # | Send this | Expected within 10 min |
|---|-----------|------------------------|
| 1 | Subject `Permintaan data Manpower Planning`. Body: `Mohon dikirimkan Form MPP dan PPT Joint Planning Session paling lambat Jumat 13 November 2026. Terima kasih.` | New `Proposed` row in Master: English title, due date 2026-11-13, proposed owner filled. The sender gets an acknowledgement reply in the thread. The email gets `GRC/Logged`, is read and archived. |
| 2 | Reply to the acknowledgement from test 1: `Mohon tambahkan juga data intern.` | **No** new row. The test 1 row's `Notes` gets the reply text (without the signature). A sender who is in Staff gets a hint naming the task (DESIGN section 30); someone outside Staff gets no answer. The reply gets `GRC/Reply`. |
| 3 | Forward any email that has a PDF attached, with the note `Tolong dicek ya` above the forward. | New `Proposed` row. `Files` reads `In the original email in the GRC bot mailbox: <file name>`. `Notes` holds `Tolong dicek ya`. |
| 3b | Body only `Mohon ditindaklanjuti, detail terlampir.` with a typed PDF letter attached that states a deadline (e.g. `paling lambat 20 November 2026`). | New `Proposed` row whose title, deliverables and due date come from the PDF, flagged `Deadline from attachment - check`. (Config `AI reads PDFs` blank or `Yes`.) |
| 4 | From an address **not** in `Allowed senders` (e.g. a personal Gmail), any request. | No row, no reply. The email is marked read and labelled `GRC/Ignored`. |
| 5 | Subject `Tolong cek printer`, body `Printer lantai 3 rusak, tolong dicek.` | New `Proposed` row routed by Rule 5 (no catalog match). |
| 6 | In the sheet, set the test 1 row's `Status` to `Not Started` (with a Doer filled in). | Within 2 minutes (between 10:00 and 19:00 HK time on a working day; otherwise at the next Workday start) the Doer gets the assignment email. |

**When a test fails:** Cloud console > Logging > Logs Explorer, query

```
resource.type="cloud_run_revision" AND resource.labels.service_name="v2-git" AND (jsonPayload.message="gmail_run" OR jsonPayload.message="message_ignored" OR severity>=WARNING)
```

| Log line | Meaning |
|----------|---------|
| `message_ignored` reason `sender_not_allowed` | Add the sender or its `@domain` to Config `Allowed senders`. |
| `message_ignored` reason `sent_by_bot_mailbox` | The test was sent from the bot itself; send from a person. |
| `no_allowed_senders` | Config has no `Allowed senders` row, or it is spelled differently. |
| `gmail_auth_error` reason `RefreshError: invalid_grant` | The stored token is wrong or revoked; mint a new one. |
| `schema_problem` | The sheet is missing the tab or column named in `reason`. |

**Clean up:** delete the test rows from Master (or set them to `Cancelled`) when done.

## WhatsApp bot (DESIGN section 17)

Send from a phone whose number is in the Staff `WhatsApp` column, to the bot's number.

| # | Send this | Expected |
|---|-----------|----------|
| W1 | `help` | The help text, mentioning PROMPT. |
| W2 | Forward a request with a deadline (e.g. test 1's text). | At once: "Got it. I'll log it in 30 seconds …". About 30 s later: "Logged as G-…", proposed owner, and "Deadline: … Reply YES if correct". The row is `Proposed`, Source `WhatsApp`, flagged `Deadline not confirmed by sender (WhatsApp)`. |
| W3 | Reply `YES`. | "… confirmed"; the flag is gone; AuditLog `Deadline confirmed`. |
| W4 | Forward another request, then within 30 s `PROMPT: Assign this to <a Staff first name>`. | The new row's Owner and Doer are that person; Routing note starts `Assigned by sender (WhatsApp PROMPT)`; Notes has the PROMPT. Status is still `Proposed`. |
| W5 | Reply to the deadline question with a different date, e.g. `27/11/2026`. | "Updated G-…: due Fri 27 Nov 2026"; `Due date` changed; AuditLog `Deadline corrected`. |
| W6 | Send a PDF letter with no text. | Logged 30 s later; title and deadline read from the PDF; `Files` reads `In the GRC bot mailbox: <file>`. |
| W7 | From a number not in Staff, send anything. | One reply: "This number isn't registered …"; no row. |
| W8 | WhatsApp reminders are now part of the reminder schedule: see M7 below. | — |
| W9 | Forward a request, then within 30 s `PROMPT inject: assign this to <Staff first name> with reviewer <another Staff first name> deadline 3 days from now`. | Owner/Doer = the first person, `Reviewer` = the second, `Needs review` = Yes, `Due date` = 3 calendar days on (weekend → Friday). The reply says "as in your PROMPT" and asks no YES question. Status `Proposed`. |
| W10 | As a Staff member, email the bot a forward with the same PROMPT line as the first paragraph, and a new subject. | Same result as W9; Routing note starts `Assigned by sender (Email PROMPT)`. From an address not in Staff: no change, flag `PROMPT ignored: sender is not in Staff`. |

## Roles, review and commands (DESIGN section 19)

Set up Staff roles first (README §1b). Use a test task that is approved (`Not Started`).

| # | Do this | Expected |
|---|---------|----------|
| C1 | As the task's Owner (a full-timer with an intern), reply to the bot's message about the task with `assign that to <intern first name>`. | "G-… is now with <intern>". The intern gets the assignment email with the files; Doer changed, Owner unchanged; AuditLog `Delegated`, reason `Command via WhatsApp`. |
| C2 | As someone else, `assign G-… to <intern>`. | Refused ("does not report to you"); nothing changes. |
| C3 | As the intern, send a PDF captioned `review G-…`. | Status `In Review`, `Review file` names the PDF; the supervisor gets an email with the PDF and `approve` / `return` lines. |
| C4 | As the supervisor, reply to that email with `return G-… fix table 3`. | Status `Returned`, `Review notes` set; the intern gets an email with the notes. |
| C5 | Intern sends `review G-…` again; supervisor replies `approve`. Intern sends the proof captioned `done G-…`. | `Approved`, then `Done` with `Link` = "In the GRC bot mailbox: <proof>" and `Submitted date` today. |
| C6 | In the Sheet, a non-reviewer sets Status to `Approved`. | Undone; AuditLog `Blocked`. |
| C7 | `files G-…` on WhatsApp. | Reply lists the files; they arrive by email. |
| C8 | Manager: `pause <name>`, then assign them a task. | No email until `resume <name>`. |


## Instant email and the Recurring tab (DESIGN section 20)

| # | Do this | Expected |
|---|---------|----------|
| P1 | After `deploy/setup_scheduler.sh`, read the log for `gmail_watch`. | One `gmail_watch` line (not `gmail_watch_failed`). |
| P2 | Send the bot a new request (test 1's text, new subject). Do **not** run the Gmail job. | Within about a minute: the `Proposed` row and the reply in the thread. |
| P3 | Send two requests a few seconds apart. | Both logged once each; no duplicate rows. |
| R1 | Recurring row: `R test` · `Yes` · `Test Q{Q} {YYYY}` · `Quarterly` · a deadline **5 days from today** · *(blank)* · `7` · a full-timer · the same person. Then Cloud Scheduler > `grc-recurring` > **Force run**. | A `Not Started` row titled for the previous quarter, Source `Recurring R test <date>`. Within 2 minutes (10:00–19:00 on a working day) the Doer gets the assignment email. |
| R2 | Force run `grc-recurring` again. | No second row. |
| R3 | Change the deadline to a Saturday 5 days away; rename the row `R test 2`; force run. | The row's `Due date` is the Friday before; its Original message says "moved from Sat …". |
| R4 | Set the row's Doer to a name not in Staff; as the manager send `recurring`. | The reply lists the row under "Not used until fixed"; `/health` warns `Recurring: 1 row(s) cannot be used`. |
| R5 | Clean up: set the test rows' `Active` to `No` and cancel the test tasks. | — |


## Reminder schedule (DESIGN section 22, part A)

Use a test task you own, on a working day. Cloud Scheduler > `grc-reminders` > **Force run**
runs the job at once; it still only sends what is due at that time.

| # | Do this | Expected |
|---|---------|----------|
| M1 | Run `installServiceTabs()` in Apps Script; open `/health`. | No `missing tab _outbox / _reminders_sent / _event_queue` warnings. |
| M2 | A test task due **3 days from today**, Status `In Progress`, you as Doer. Force run after 10:00. | One email "[GRC] Your tasks" listing it under "Due in 3 days"; `_reminders_sent` has its row and `slot:morning`; `_outbox` has the email with its Thread ID. Force run again: nothing new. |
| M3 | As a Manager in Staff, force run after 10:15. | One "[GRC] Team summary" email; once only. |
| M4 | Set the test task's `Due date` to today. Force run after 14:00, then after 16:30. | 14:00: "Due today, not done yet" to the Doer and Owner. 16:30: "Last call" to them and the Manager. |
| M5 | Reply to the M2 email with "ok noted". | Labelled `GRC/Reply`, no new task; the bot answers with how to update. |
| M6 | After 19:00 (or at a weekend), approve a `Proposed` test task. | No assignment email yet; the next working day after 10:00 it arrives. Send `review G-…` on a test task at night: the reviewer's email arrives after 10:00 the next working day (`_event_queue` empties). |
| M7 | WhatsApp only (templates approved): fill your `WhatsApp opt-in`, force run after 10:00 with a due task. | The `grc_pagi` template with a **Lihat tugas** button (tapping it does nothing until part B). |


## WhatsApp buttons and updates (DESIGN section 22, part B)

Needs WhatsApp live, the five templates approved, `installServiceTabs()` run again, and your
Staff row with `WhatsApp` and `WhatsApp opt-in`. Use a test task where you are the Doer.

| # | Do this | Expected |
|---|---------|----------|
| N1 | Tap **Lihat tugas** in the morning template (or send `hi` and use `view` from a card). | One card per open task (at most 5, earliest due first), each "G-… – title, due …, progress …%, status" with Update progres / Selesai (or Kirim review) / Lainnya. |
| N2 | Update progres → 50%. | Progress 50 %, Status In Progress; one ProgressLog row per field with Channel WhatsApp and the message id. |
| N3 | Lainnya → Terhambat → type a reason. | Status On Hold, the reason in Notes; the Owner and the manager are told. |
| N4 | Lainnya → Minta perpanjangan → type `20 Nov`. As the manager, tap **Setuju**. | Due date changes only after Setuju; ProgressLog has "Extension requested" and "Extension approved". Repeat with **Tolak**: due date unchanged. |
| N5 | Lainnya → Ingatkan besok. Force run `grc-reminders`. | Reply "No reminders about G-… until <next working day>"; no reminder about that task for you today. |
| N6 | Send `undo`. | The last change (e.g. the snooze or the progress) is reversed; a second `undo` after 24 h says there is nothing to undo. |
| N7 | Selesai → send the proof PDF. | Status Done, Link names the PDF, Submitted date today. |
| N8 | Tap Terhambat, wait 31 minutes, then type something. | "Waktu menjawab … sudah habis"; nothing changed. |
| N9 | Email: reply to any bot email with `blocked G-… waiting for data`. | Same result as N3, ProgressLog Channel Email. |


## Typed replies read by Gemini (DESIGN section 22, part C)

Config `AI provider` = `Gemini API key`. Use a test task you own (O1–O6 on WhatsApp, O7 by email).

| # | Do this | Expected |
|---|---------|----------|
| O1 | Reply to a task card: "udah 70% tinggal nunggu data finance". | "Progress G-…: <now>% → 70% Benar?" with Ya / Ubah / Batal. Nothing changes until **Ya**; then Progress 70 %. Log line `ai_reply_call` with `prompt_version` reply_v1, a confidence and `fallback` false (no text). |
| O2 | "minta mundur ke 20 Nov", then **Batal**. | Nothing changes; no ProgressLog row. |
| O3 | "kapan deadline G-…?" | The due date, status and progress straight from the sheet; no buttons. |
| O4 | With two open tasks: "udah setengah jalan" (not a reply to anything). | A list "Tugas yang mana?" of your tasks. |
| O5 | Paste a new request text (not a reply, not forwarded). | Logged as a new request 30 s later (Gemini said `request`). |
| O6 | Set `AI provider` to `Off`; send `G-… 40`. | Still "Progress G-…: <now>% → 40% Benar?" (the rules took over). Set it back. |
| O7 | Reply to a reminder email: "still stuck, waiting for finance". Then reply `YES`. | First an email "Reply YES to confirm … Status G-…: In Progress → On Hold (terhambat)"; after YES, Status On Hold. |

## Assignments by PROMPT (DESIGN section 26)

You need the Manager (M), a full-time staff member (F), an intern who reports to F (I) and
another staff member (S). All by email; S1-S2 also work on WhatsApp.

| # | Do this | Expected |
|---|---------|----------|
| S1 | From M, email a request with `PROMPT: assign this to <S>` and a PDF. | The reply says S "is asked YES or NO". The row is Proposed, Acceptance Pending. Within 2 minutes (working hours) S gets the assignment email with the PDF and the original, ending "Reply YES to start". Acceptance becomes Asked. |
| S1b | S replies `Yes` in that thread. | Status In Progress, Acceptance Accepted. No second email. |
| S1c | Repeat S1 with another request; S replies "No, cuti". | Stays Proposed, flagged "Declined by <S>: cuti"; M gets an email with the reason and the `assign` hint. |
| S2 | From M: `PROMPT: assign this to <S> or <F>`. | Row Proposed, flagged; nobody is emailed until M approves in the sheet. |
| S3 | From F: `PROMPT: assign this to <I>`. | Not Started; I gets the email, F is cc. |
| S4 | From F: `PROMPT: assign this to <S>`. | Proposed, flagged "PROMPT: waiting for the manager (<S> does not report to <F>)". |
| S5 | From I: `PROMPT: assign this to <S>`. | Proposed, flagged "PROMPT ignored: only a Manager or full-time staff can assign work". |
| S6 | From I: `assign G-… to <S>` on a task I does. | "only a Manager or full-time staff can assign work". Nothing changes. |

## Review loop and submissions (DESIGN section 28)

| # | Do this | Expected |
|---|---------|----------|
| R1 | On a task In Review, the reviewer replies `approve G-…`. | The Doer's email says "When you have submitted it, reply: submitted G-… <how and when>". The next morning message lists it under "Approved: submit it". |
| R2 | The Doer replies `submitted G-… hardcopy to OJK today 15:30`, then `YES`. | Status Done, Submission method Hardcopy, Submitted at today 15:30, a Notes line; the manager gets "G-… submitted" with how and when. |
| R3 | On another task, the reviewer replies `return G-… fix the totals`. | The Doer gets the notes; each morning the task is listed under "Returned with feedback" until `review G-…` is sent again. |
| R4 | On WhatsApp, tap **Sudah dikirim** on an approved task and type "via email jam 2". | Done, Email, today 14:00. |

## Manager edits by prompt (DESIGN section 29)

From the Manager's mailbox (E1-E3) and WhatsApp (E4). E2-E4 need `AI provider` = Gemini.

| # | Do this | Expected |
|---|---------|----------|
| E1 | Email the bot `edit G-x Priority = High`, then reply `YES`. | First "Reply YES to confirm: G-x · Priority: … → High"; after YES, Priority High and an AuditLog row "Prompt edit (Master)". |
| E2 | Email "ubah deadline G-x jadi 5 Des dan Staff A lapor ke Staff K", then `YES`. | Both changes listed before → after, then written. |
| E3 | Email "reminder pagi jam 9:30 aja", then `YES`. | Config `Reminder time morning` = 09:30. |
| E4 | On WhatsApp: "G-x di-hold dulu", tap **Ya**. | Status On Hold. |
| E5 | From a staff (non-manager) mailbox: `edit G-x Priority = Low`. | Not an edit; nothing changes. |

## Updates by any email and status (DESIGN section 24)

Use a test task you are the Doer of (call it G-x). U3 and U4 need `AI provider` = Gemini.

| # | Do this | Expected |
|---|---------|----------|
| U1 | Send a **new** email to the bot (not a reply): `status G-x`. | The reply has the due date and days left, status, progress and Doer. Nothing changes. |
| U2 | New email: `G-x 60`. | "Reply YES to confirm: Progress G-x: <now>% → 60%". After **YES**, Progress is 60 %. |
| U3 | New email, no ID: "the <task title> is almost done, 90%". | The same confirmation for 90 %, with "Reply NO if this is a new request instead". Your email stays in the inbox until you answer. |
| U4 | Repeat U3, then reply **NO**. | "Logged your email as a new request: G-…": a new row, and G-x is unchanged. |
| U5 | Forward any email to the bot with "G-x" in it. | Logged as a new request, never read as an update. |
| U6 | On WhatsApp: `how is G-x?` | The same status text as U1. |

## Several people on one task (DESIGN section 25)

You need the Manager (M) and two staff members (S1, S2).

| # | Do this | Expected |
|---|---------|----------|
| T1 | From M, email a request with `PROMPT: assign this to <S1> and <S2>` and a PDF. | The row has Doer S1 and Support S2, Not Started. |
| T2 | Wait up to 2 minutes. | The assignment email goes to S1, cc S2, with the PDF. It lists Doer, Support and who does what. |
| T3 | From S2, reply in that thread `G-… 40`, then `YES`. | Progress is 40 %. |
| T4 | From S2: `done G-…` with a file. | "only <S1> can do that". Nothing changes. |
| T5 | From M: `assign G-… to <S2> and <S1>`, then `YES`. | Doer S2, Support S1. |
| T6 | On the due date, at 14:00. | The due-today reminder reaches S1 and S2. |

## Day-to-day stories (DESIGN section 30)

The twelve stories the end-to-end tests run (`tests/test_e2e_stories.py`), as a checklist for the
real mailbox. Use the **DEV sheet** and test accounts. People are named by role: **Manager**,
**Doer**, **Doer 2**, **Third** (takes over a declined task), **Reviewer**, **Support**. Every
reply below is a Gmail **Reply** to the email named (keep the subject), unless it says "new
email". Wait for the push (seconds) or force-run `grc-gmail`; for emails sent by the change job
(assignments) wait up to 2 minutes or force-run `grc-changes`. Between 10:00 and 19:00 HK on a
working day.

**With Gemini off.** Repeat the stories on the DEV sheet with Config `AI provider` = `Off`.
Plain-word replies must then get a hint naming the task (never silence, never a new task), and
the fixed command in brackets must work.

| # | Who, from which account | Sends | Expected reply | Expected Sheet change | Pass / Fail |
|---|---|---|---|---|---|
| 1 | Manager, own account | Forward any request with a file to the bot, first line `PROMPT: assign this to <Doer>, reviewer <Reviewer>, deadline 3 days` | "Logged as G-xxxx …", "Assigned to <Doer> …". Then the Doer gets "[GRC] G-xxxx – … – reply YES or NO" with the request's file (no signature logo), the Doer's supervisor in Cc | New row: Doer, Reviewer, Due = today + 3 days, Status `Proposed`, Acceptance `Pending` → `Asked` | |
| 1b | Manager | The same, but the first line is plain words: `Please assign this to <Doer>, reviewer <Reviewer>, deadline 3 days.` | As 1 | As 1, flagged "Assigned from the sender's note above the forward (no PROMPT:) - check" | |
| 2 | Doer; Doer 2; Manager | Doer replies `siap` to the YES / NO email. Manager assigns a second request to Doer 2 (as 1); Doer 2 replies `No, I'm on leave until next week.` Manager replies `assign G-yyyy to <Third>` to the "declined" email, then `YES` | Doer: "Thanks, G-xxxx is yours and In Progress…". Doer 2: "Declined G-yyyy. The manager is told…". Manager gets "[GRC] G-yyyy – declined …" with the reason; after his YES: "G-yyyy goes to <Third>…"; Third gets the YES / NO email with the file | G-xxxx `In Progress`, Acceptance `Accepted`. G-yyyy Acceptance `Declined`, then Doer `<Third>`, Acceptance `Asked` | |
| 3 | Doer | Reply to the assignment: `udah 50% tinggal formatting`, then `YES` [Gemini off: `G-xxxx 50`] | "Reply YES to confirm… Progress G-xxxx: 0% → 50%", then "G-xxxx progress 50%." | Progress 50% only after YES; ProgressLog and AuditLog rows | |
| 4 | Doer | `stuck nunggu data finance`, then `YES` | Preview "… In Progress → On Hold (terhambat): nunggu data finance"; then "G-xxxx is On Hold … The owner and the manager are told." Owner and Manager get "[GRC] G-xxxx – blocked …" with the reason | Status `On Hold` | |
| 5 | Doer; Manager | Doer: `minta mundur ke Senin` (a date after the due date), `YES`. Manager replies `ok setuju` to "[GRC] G-xxxx – extension asked …", then `YES` [Gemini off: `extension G-xxxx 7 Dec 2026`; `approve extension G-xxxx`] | Doer: "Asked the manager to move G-xxxx to …". Manager: a preview, then the change. Doer gets "[GRC] G-xxxx – extension approved …" | Due date changes only after the Manager's YES | |
| 6 | Doer | Reply to the assignment, attach a file: `I'm done, here's the file, please ask <Manager> for review`, then `YES` [Gemini off: the same words must still work] | "Kirim G-xxxx untuk review ke <Reviewer> – Status … → In Review (file: <name>)", then "G-xxxx sent to <Reviewer> for review." The Reviewer gets "[GRC] G-xxxx – review requested …" with **that file only** | Status `In Review`, `Review file` = the file. **No new task** | |
| 7 | Doer | Reply `sudah selesai, tolong dicek` with **no** file | "Which file should the reviewer check? Reply with the file attached…". Nothing to the Reviewer | No change | |
| 8 | Reviewer | Reply to "review requested": `ok approved`, then `YES` [Gemini off: `approve G-xxxx`]. Second run: `revisi, totalnya salah`, then `YES` [Gemini off: `return G-xxxx totalnya salah`] | Approve: preview "In Review → Approved"; the Doer gets "[GRC] G-xxxx – approved …" with "submitted G-xxxx <how and when>". Return: the Doer gets "returned for changes" with "Review notes: totalnya salah"; next morning's reminder lists G-xxxx | `Approved`; or `Returned` with Review notes | |
| 9 | Doer | Reply to the "approved" email: `udah dikirim ke OJK tadi jam 3 via email`, then `YES` [Gemini off: `submitted G-xxxx email ke OJK hari ini 15:00`] | "G-xxxx is Done: submitted by email on … 15:00 …". Manager and Owner get "[GRC] G-xxxx – submitted …" with How and When | Status `Done` | |
| 10 | Support (set in `Support`) | New email `G-xxxx 60`, then `YES`; then new email `review G-xxxx` with a file | Progress: preview, then "G-xxxx progress 60%." Review: "…only <Doer> can do that…" (today this comes after a preview and YES: known P2, C13) | Progress 60%; status unchanged | |
| 11 | Doer and Owner | Reply `ok thanks` / `noted` to the assignment | No answer | Notes gets the words; nothing else; no new task | |
| 12 | Doer | Reply to a **Done** task's old assignment email: `Can we revise the November numbers?` | A hint naming the task: "I couldn't tell what to change on G-xxxx…" | No change; no new task | |

**Also check:** a `YES` sent as a new email, or in another task's thread, gets "Nothing is waiting
for your YES or NO in this email…" and logs nothing. With two previews open in two threads, each
`YES` saves its own. After a day with Gemini failing, the Manager's 10:15 summary starts with
"ALERT: Gemini (AI) is failing".

## Follow-ups (DESIGN section 31)

**Before:** set Config `Allowed senders` to the three addresses that may send requests (GH GRC,
VP Finance and Risk, VP ICC) and, if you like, `Who may send requests` to their titles. Leave
`Confirm window (minutes)` blank.

| # | Who, from which account | Sends | Expected | Pass / Fail |
|---|---|---|---|---|
| F1 | A Staff member who is **not** in Allowed senders | Reply `G-xxxx 50` to their assignment email | The progress preview, as usual (not ignored) | |
| F2 | The same person | A new email with a request | "Only GH GRC, VP Finance and Risk and VP ICC may send new requests…"; **no** new row | |
| F3 | VP Finance and Risk (or VP ICC) | A new email with a request | "Logged as G-xxxx …", a new `Proposed` row | |
| F4 | A personal address **not** in Staff and not allowed | A request | No reply, no row, label `GRC/Ignored` | |
| F5 | A Staff member from another address listed in their Staff `Other emails` | Reply `G-xxxx 50` to their assignment | The progress preview: treated as the same person | |
| F6 | Anyone in Staff | Reply to any update with `G-xxxx 60` | The preview ends "This waits until <next working day> 19:00." | |
| F7 | The same person, after that time (next day, after 19:00) | Reply `YES` to that preview, twice | Both times: "That question expired (…), so nothing changed on G-xxxx. Send it again if you still want it." | |
| F8 | Doer | `review G-xxxx` with a file; let the preview expire; then reply `review G-xxxx` with **no** file and `YES` | The late answer says "Reply review G-xxxx to send the same file again"; the new preview shows "(file: <the same file>)"; the reviewer gets it | |
| F9 | Doer with WhatsApp | Tap "Lihat file" on a task in WhatsApp | The email's subject is "[GRC] G-xxxx – files"; replying to it with unclear text gets the hint naming G-xxxx (no "reply NEW") | |
| F10 | — (Cloud console) | Force-run `grc-recurring` | Its answer has `outbox_pruned`; `_outbox` keeps only rows from the last 90 days | |


## Questions by email (DESIGN section 32)

Each check twice: with Config `AI provider` = `Gemini API key` (**up**), then `Off` (**down**). Use
a Doer with two open tasks, one titled like "Q3 financial report". Every check sends a **new
email** to the bot (not a reply), and every one must leave **no new row** in Master.

| # | Who, from which account | Sends (new email) | Expected reply, Gemini up | Expected reply, Gemini down | Pass up | Pass down |
|---|---|---|---|---|---|---|
| Q1 | Doer (not in Allowed senders) | `what is my task for today?` | "<Name>, your open tasks (2):" then both tasks, overdue / due today marked first | the same | | |
| Q2 | Doer | `tugas saya apa?` | the same list | the same | | |
| Q3 | Doer | `how's the Q3 report?` | "G-xxxx – Q3 financial report: due …, status …, progress …" | the same | | |
| Q4 | Doer | `tugas hari ini` | "Due today or overdue: …" and, below, "Other open tasks:" | the same | | |
| Q5 | Doer | `how's the report going?` | "Which task? Reply with its ID." and their open tasks | the same | | |
| Q6 | Intern with an open task | `tugas saya apa?` | their open tasks (**not** "Only … may send new requests") | the same | | |
| Q7 | Manager (an allowed sender) | `Kapan rapat komite berikutnya?`, then reply `NEW` | "Is this a new request? Reply NEW to log it.", then "Logged your email as a new request: G-xxxx." (the only check that adds a row) | the same | | |
| Q8 | VP Finance and Risk (or VP ICC) | `Apa status laporan Q3?`, then reply `no` | "Is this a new request? Reply NEW to log it.", then "OK, nothing was logged." | the same | | |
| Q9 | Doer | `Q3 financial report udah 70%` (no ID) | the 70% preview for that task, or "Which task?" if Gemini is unsure | "Which task? Reply with its ID." and their tasks; progress unchanged | | |
| Q10 | Doer | Reply `G-xxxx 40` to the assignment email; before answering YES, set that task's Progress to 80% in the Sheet; then reply `YES` | "G-xxxx changed after you were asked (Progress …% → 80%), so nothing was saved. Send it again if you still want it."; Progress stays 80% | the same | | |

## Images in requests (DESIGN section 33)

Send each from the account named, as a **new email to the bot**, on the DEV sheet. "Image" means a
small screenshot (under 30 KB, e.g. a cropped PNG) unless stated. Check the Manager's
acknowledgement ("Files:" line), the Doer's assignment email, and the Master row (`Files`, `Flags`).
Try the logo checks from each mail app your team really uses (Gmail web, Outlook, phone).

| # | Who, from which account | Sends | Expected | Pass / Fail |
|---|---|---|---|---|
| I1 | Manager | `PROMPT: assign this to <Doer>…` and **attach** a small PNG screenshot (paperclip) | Acknowledgement "Files: In the original email in the GRC bot mailbox: <name>.png"; the Doer's assignment email has that PNG attached and its name on the Files line; Master `Files` lists it | |
| I2 | Manager | The same, but **paste** the screenshot into the text (Ctrl+V) above the signature | The same as I1: the pasted image is a file | |
| I3 | Manager (signature with a logo) | A PROMPT request with **no** image | "Files: none"; the Doer's email has no `image001.png`; Master `Files` empty; no `Mentioned attachment not found` flag | |
| I4 | Manager (signature with a logo) | A PROMPT request with one attached PNG (any name, even `image001.png`) | Only the attached PNG is listed and sent, not the logo | |
| I5 | Manager | A request that says "see attached" / "terlampir" / "lihat lampiran" but with **no** file | Flag `Mentioned attachment not found` in Master; the acknowledgement says "Heads-up: the email says something is attached, but no file came through…"; the Doer's email says "Note: …" | |
| I6 | Manager | The same words **with** the file attached | No flag, no Heads-up, no Note | |
| I7 | Manager (or anyone with a BRI footer "any attachment(s) … confidential") | A request with no attachment and only that footer | No flag | |
| I8 | Doer | `files G-xxxx` for a task whose request had an image | A reply "Files for G-xxxx: <name>.png" with the image attached | |
| I9 | Doer | Reply `review G-xxxx` with a small screenshot as the file; then `YES` | The preview names the screenshot; after YES the reviewer's email carries it | |
| I10 | Manager | Reply to a bot email (quoted history below, each person's signature logo in it) | Nothing from the quoted history becomes a task file | |

**Known limit:** a signature whose logo sits above the name, pasted with no signature block and no
sign-off, still arrives as one extra file. If you see `image001.png` on the Files line, send the
email's "Show original" headers (Content-Type, Content-Disposition, Content-ID of that part; no body).

## Refused changes and small reading fixes (DESIGN section 34)

Run on the DEV sheet; Gemini up unless stated.

| # | Who, from which account | Sends | Expected | Pass / Fail |
|---|---|---|---|---|
| R1 | Support member of a task | `review G-xxxx` with a file | At once: "You support G-xxxx; only <Doer> can do that." No "Reply YES"; status unchanged | |
| R2 | Doer, task due Friday | `extend G-xxxx` to that same Friday | At once: "<date> is not later than the due date. Nothing changed." No "Reply YES" | |
| R3 | Doer | A change, then (before YES) the Manager cancels the task; then `YES` | "Nothing changed" with the reason; the task stays cancelled | |
| R4 | Doer | Reply to the morning reminder (it lists two tasks) with text the bot can't read, e.g. `ok noted` | "Which task? Reply with its ID." and both tasks; no `G-0012` example | |
| R5 | Reviewer, Gemini down (ask IT to switch the key off) | `revisi, totalnya salah` in the review thread, then `YES` | A preview, then "returned" with notes "totalnya salah" | |
| R6 | Doer | `70%` in a task thread; if the mail app shows a delivery error or the bot was restarted at that moment, check the thread | One preview only, never two | |

## Speed, one YES, typed commands at once (DESIGN section 35)

Run on the DEV sheet. **Note for the older rows above:** a command typed with its task ID (the
`[Gemini off: …]` forms) is now applied at once; no `YES` is needed, and the reply ends "Reply UNDO
within 24 hours to reverse it." (`approve`, `return` and extension decisions say "This can't be
undone" instead). Plain words and commands without an ID still get the preview and `YES`.

| # | Who, from which account | Sends | Expected | Pass / Fail |
|---|---|---|---|---|
| G1 | Doer | Reply to the assignment: `G-xxxx 60` | At once "G-xxxx progress 60%." + "Reply UNDO within 24 hours to reverse it." No "Reply YES". Progress 60% in Master | |
| G2 | Doer | Then `UNDO` | Progress back to the old value; ProgressLog has both rows | |
| G3 | Doer | Reply with the file: `review G-xxxx` | At once "G-xxxx sent to <Reviewer> for review (file: <name>)." The reviewer's email carries that file. No "Reply YES" | |
| G4 | Doer | Reply with **no** file: `review G-xxxx` | "Attach the file to review G-xxxx…". Status unchanged | |
| G5 | Doer, Gemini up | Reply with the file: `sudah selesai, tolong dicek`, then `Yes!` | One preview, then one "sent for review". Never a second preview. Also try `yes pls`, `ok yes`, `ya sudah`, `iya` | |
| G6 | Reviewer | Reply to "review requested": `return G-xxxx <tolong update tanggalnya ke 2027>` | At once; "can't be undone". Review notes = `tolong update tanggalnya ke 2027` (no `<` `>`). The Doer is told | |
| G7 | Reviewer | `approve G-xxxx` | At once; Status Approved; the Doer's email says `submitted G-xxxx via email today 15:00` as the example, with no `<…>` anywhere | |
| G8 | Doer, task Approved | Reply in its thread: `Already submitted via whatsapp` (try Gemini on and off) | Preview "Approved → Done: submitted by WhatsApp on <now>", then `YES`: Done; Manager and Owner told "How: WhatsApp" | |
| G9 | Doer, task Approved | New email `Submitted g-xxxx via whatsapps` (lower-case ID) | At once Done, WhatsApp, now | |
| G10 | Doer, task Approved | `sudah submitted` (no method) | "How and when?" with the example; status unchanged | |
| G11 | Support member | `review G-xxxx` with a file | At once: "…only <Doer> can do that." Nothing to confirm; status unchanged | |
| G12 | Anyone from the team | Reply to any bot email and read it end to end | No `<reason>`, `<how and when>`, `<what to change>` or `<name>` anywhere | |
| G13 | The person who watches the logs | Send one of the above and open Logs Explorer | One `message_timeline` line per message with `age_s`, `duration_ms`, `sheet_calls`; one `gmail_run_start` with `job_is_push` true. If `age_s` is large and `duration_ms` is small, the wait was before our code (push or cold start) | |

Timing target: the answer arrives within 30 seconds of sending. Write down the send and answer
times for G1, G3 and G8 and report them; this is the only way to see whether the target is met.

## No gap: at once, undo, corrected file (DESIGN section 36)

Run on the DEV sheet with real Gemini. Note the confidence in the log line `ai_reply_call` for each
row: from 0.70 the answer has no "Reply YES"; 0.50 to under 0.70 shows the preview.

| # | Who, from which account | Sends | Expected | Pass / Fail |
|---|---|---|---|---|
| H1 | Doer | Reply to the assignment with the file: `sudah selesai, tolong dicek` | One answer "G-xxxx sent to <Reviewer> for review (file: …). Reply UNDO within 24 hours to reverse it." No YES. The reviewer has the email with the file | |
| H2 | Doer, right after H1 | Reply with the corrected file: `eh salah, ini file yang benar` | "the file under review is now <new file>. <Reviewer> is told it replaces the earlier one." Reviewer gets "sent a corrected file … replaces the one sent before" with the new file; status still In Review | |
| H3 | Doer | `review G-xxxx` with no file, while In Review | "already In Review … To replace the file, send review G-xxxx with the corrected file; to take it back, reply UNDO." Nothing changes | |
| H4 | Reviewer | Reply to the corrected email: `ok approved` | "G-xxxx approved. <Doer> is told. Reply UNDO within 24 hours…" Doer gets the approved email | |
| H5 | Reviewer | `UNDO` | Status back In Review; Doer gets "approval withdrawn" | |
| H6 | Reviewer | `return G-xxxx <tolong update tanggalnya ke 2027>`, then `UNDO` | Notes `tolong update tanggalnya ke 2027` (no `<>`); after UNDO, status In Review, notes empty, Doer gets "return withdrawn" | |
| H7 | Doer, task Approved | Reply in its thread: `Already submitted via whatsapp` | Done at once (WhatsApp, now); Manager and Owner told; "Reply UNDO…" | |
| H8 | Doer | `UNDO` | Back to Approved; Manager and Owner get "submission withdrawn" | |
| H9 | Reviewer, after the Doer submitted | `UNDO` of his earlier approval | "G-xxxx changed after your change (Status is now Done), so I can't undo it." Nothing changes | |
| H10 | Doer | `UNDO` after a review, then the reviewer replies `approve G-xxxx` to the old request | Reviewer got "review withdrawn"; his approve answers "G-xxxx is In Progress, not In Review" | |
| H11 | Doer | A vague reply with the file, e.g. `kayaknya udah ya mungkin` (expect 0.5–0.7) | The preview "Reply YES to confirm", no change before YES | |
| H12 | Anyone | `UNDO` 25 hours after a change | "Nothing of yours to undo in the last 24 hours." | |

Write down the confidence Gemini gave for H1, H2, H4, H7 and H11. If a clear phrase comes in under
0.70, tell me: the bar is then too high (or the prompt too cautious), and this table shows it.

## Helper column on Master (DESIGN section 37)

On the DEV sheet only: put numbers 2..1000 in `Master!AR` (header `Row`).

| # | Who | Does | Expected | Pass / Fail |
|---|---|---|---|---|
| J1 | Anyone allowed | Send a new request | The new task is on the row right after the last task, **not** row 1001; `AR` is untouched on that row | |
| J2 | Anyone allowed | Send a second request | The row after that; Weight formula filled; IDs run on | |
| J3 | Manager | Type a Title by hand in the next free row (no ID), then send a request | The request goes to the row **below** the hand-typed one, which is unchanged | |
