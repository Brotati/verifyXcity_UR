# Junior runbook: one-file daily runner

## What to hand over

The runnable implementation is **[daily_runner.py](../daily_runner.py)** at the project root. It is self-contained: it does not import `agent/` or another project Python file, and it does not require access to an AI assistant, model API, OCR service, or MCP server.

The junior needs:

1. `daily_runner.py`.
2. A privately supplied `.env` beside it, using the keys in [.env.example](../.env.example).
3. Python 3.10+, the dependencies below, Chromium, a visible desktop browser session, and bank-approved network access.
4. Tesseract with English (`eng`) and Bengali (`ben`) language data for prepare/run modes.
5. Authority to work on the City Bank My Q requests in scope and to make the prompted review decisions.

The runner is designed for **supervised operation**. Run the offline suite before using it, then validate one authorized file on the live portals. A synthetic upload cannot verify the live contracts, credentials, or network.

## 1. One-time setup

From the project root, use the project's virtual environment if it already exists:

```bash
python3 -m venv agent/.venv
./agent/.venv/bin/python -m pip install -r agent/requirements.txt
./agent/.venv/bin/python -m playwright install chromium
```

If handing over only the standalone file outside this repository:

```bash
python -m venv .venv
# macOS/Linux:
./.venv/bin/python -m pip install "playwright>=1.40" "PyMuPDF>=1.28.2" "python-dotenv>=1.0.1" "tzdata>=2024.1"
./.venv/bin/python -m playwright install chromium
```

On Windows use `.venv\Scripts\python.exe` in place of the environment's `bin/python` path. Use a terminal and visible desktop; this live runner is not configured as a headless cron service. Linux may additionally require the administrator-approved Chromium system packages.

For prepare/run and the read-only Verify recovery check, install Tesseract using the platform package manager. Run `tesseract --list-langs` and check for both `eng` and `ben`. If needed, set `TESSERACT_CMD` to the executable path in `.env`. Standard City Bank inspection does not require Tesseract.

Do not silently upgrade a working environment during live processing. After changing the runner or dependency versions, rerun its offline tests.

### Private configuration

The root `.env` is loaded automatically for live modes, independent of the shell's working directory. Existing process environment values take precedence; password interpolation is disabled.

Required keys: `VERIFY_EMAIL`, `VERIFY_PASS`, `CITY_ID`, `CITY_PASS`.

Optional origins: `VERIFY_BASE`, `CITY_BASE`. Origins must be HTTPS without `/reports`, `/login`, embedded credentials or query strings. Standard production origins are already defaults in the script.

`creds.md` is not a runtime fallback for the standalone runner. Use `.env`. Never paste passwords into CLI arguments, tickets, terminal output, or the Python file. The offline tests use synthetic data, not `.env` or real credentials.

## 2. Run offline tests first

From the repository root:

```bash
./agent/.venv/bin/python -m unittest discover -s agent -p 'test_daily_runner*.py'
```

The tests live in the repository, not in the standalone script. If handing off only `daily_runner.py`, run the suite from the same revision before you hand it over, or include the repository so the recipient can retest it.

The suite includes a Chromium test of the actual CLI: exact My Q search → UR field lookup → Verify attachment selection and guarded Save → reload and confirm → native download → local PDF preparation and approval → synthetic bank upload and byte-for-byte verification. Both portals are simulated; no real records are opened and no real files are sent. The test checks that no City Bank Save request was made.

Proceed to supervised live inspection only after the offline suite passes. If it fails, keep the test output and ask the maintainer to investigate before live writes.

## 3. Start with inspection

The single daily command is:

```bash
./agent/.venv/bin/python daily_runner.py
```

The startup menu offers:

| Choice | Mode | What it does |
|---|---|---|
| Enter / 1 | Inspect | Logs into City Bank My Q and reads eligible UR fields. No Verify Save/download or bank upload. |
| 2 | Prepare | After startup authorization, automatically maps and saves the selected attachments in Verify, and prepares local PDFs without per-document prompts. No bank uploads. |
| 3 | Run | Preparation plus PDF review and per-file-approved real bank uploads; **never City Bank Save**. |

For first live validation, replace the example with the full serial of one authorized request:

```bash
./agent/.venv/bin/python daily_runner.py --mode inspect --serial CA-2026-11-0001234
```

The runner opens **City Bank My Q**, not CM Q. It does not set either Request Date field, so the queue can include older requests as well as today's. It prints that scope for confirmation before logging in. It is not a background watcher for new arrivals.

By default, the runner reads the grid that My Q loads automatically. It works through the queue one page at a time and asks before opening the next page. It does not submit the Search form or fill the date calendar; it finds each request by its exact serial and request reference on the current page.

To work on just one request, launch `./agent/.venv/bin/python daily_runner.py --serial CA-0001234` (replace the example with the real serial). The runner searches My Q for that serial only and stops if it cannot resolve one exact request. Supply the full serial if the abbreviated form is ambiguous. No Request Date filter is set.

Every returned row must have a serial/name/RRN identity and a readable Request Date. The date helps confirm request identity later; it is not an eligibility filter. Changed totals, repeated pages, or incomplete counts block processing.

### Completion handling

- Green **Received (Full)** text: skipped.
- Blank MIS: eligible for further checks, not automatically authorized to upload.
- Other/unreadable City Bank MIS status: held for review.
- In Prepare and Run, the runner reads the City Bank requirements, then checks the status of the matched Verify report. Only **Finished** reports are opened for document collection. A different, blank or unreadable Verify status is logged as `SKIPPED_VERIFY_NOT_FINISHED`; the runner returns to City Bank and continues with the next request without consuming the file limit.
- An earlier upload attempt, interrupted operation or uncertain source Save in this runner's checkpoint: no automatic retry.

Additional-person/unrecognized UR input layouts are held rather than mixing applicant and co-applicant/guarantor documents. Existing uploaded Report documents are never replaced automatically. DOC source links are not the same as uploaded Report links.

## 4. First supervised preparation and upload

After read-only inspection succeeds, use `run` on the same authorized full serial for the first supervised transfer:

```bash
./agent/.venv/bin/python daily_runner.py --mode run --serial CA-2026-11-0001234
```

Use `--mode prepare` *instead* if you only want local PDFs and no bank upload. Prepare mode still saves attachment selections in Verify. For the first transfer, use `--serial` rather than `--limit 1`; the limit counts eligible processed files and can select a different request after skips.

One startup confirmation covers My Q scope and, if applicable, saving attachment selections in Verify. Run mode requires PDF review and separate approval for actual bank uploads. Type uppercase `YES` only after checking each confirmation. Enter declines; `q` or Ctrl+C stops the run. Keep the browser open and do not edit Verify answers, remarks, verification state or bank details while it is working.

Use the terminal and checkpoint status to confirm the result. `UPLOADED_NO_BANK_SAVE` means the uploaded bytes matched the reviewed PDF. `UPLOADED_UNVERIFIED_NO_BANK_SAVE` means the upload was accepted and visible but its bytes were not independently verified. An authorized `--serial` run that skips or fails to complete the selected operation reports `TARGET_NOT_COMPLETED` and exits with code 2.

### Automatic attachment mapping

- Before preparing any PDFs, the runner checks the full Verify trip list and inventories the attachment cards on every primary-applicant trip. It does not use co-applicant or guarantor attachments. If trip IDs or the available attachment metadata disagree with the inventory, it holds the request.
- The City Bank request and matched Finished Verify report establish the applicant. First match the requested field to the applicant's trip and a clear Verify card label. For example, Business Address with Photo uses the Office trip's `APPLICANT OFFICE` attachments, Residence Address uses the House trip's `APPLICANT RESIDENCE` attachments, and a combined Office Address / Passport-size Photo / Signature field uses every `APPLICANT OFFICE` image plus exactly one `APPLICANT SIGN` card from the same applicant Office trip. The combined PDF must have the Office verification report on page 1, all selected office images, and the signature card; missing or duplicate matches stop preparation. A signature-only field still uses just `APPLICANT SIGN`. OCR classifies contents only when labels do not uniquely identify the requested document, such as a generic `LOI` card. A visible **Payslip** heading can satisfy **Pay Slip** even on a generic card.
- Salary Certificates, Letters of Introduction and Pay Slips come from the applicant's Office or Business trips. The combined **Letter of Introduction (LOI) / Salary Certificate (Original)** field prefers a Salary Certificate if both types are available. Pay Slip and Self Declaration are separate document types.
- When there are multiple matches for an office income field, the runner picks one automatically and logs `AUTO_PICK`. For the same type, it prefers an Office trip to a Business trip, then stronger document evidence; stable IDs break ties. Each requested income field gets a standalone PDF from one attachment, not a merge of duplicate submissions.
- Authorization letters must match the bank and any account number requested; a statement is not a substitute. A single exact Verify card label such as `WITHDRAW LETTER` on the matching bank trip identifies the candidate without OCR. If the label is missing or ambiguous, local OCR must resolve both the document type and the requested bank/account details. Before uploading a label-based candidate, the operator must confirm the PDF is the withdrawal/authorization letter for the correct applicant, bank, and any requested account number. Unresolved fields or trips hold the whole request; no partial uploads are attempted.

### Verify Save behavior

After the complete field plan is mapped, each group uses:

**Open the trip → select its matching attachment cards → click Verify Save → confirm the saved selection after reload → tick only that trip on the left → click Download Selected (1).** A highlighted trip row is not a tick. The runner clears any old sidebar ticks before Save, then confirms and logs `VERIFY_EXPORT_TRIP` only after ticking the intended trip for download. Large native PDFs have up to five minutes to start downloading.

The source Save guard allows only the matching Verify outcome endpoint with the active trip's exact attachment IDs, not earlier export selections from other trips. After reload, the saved download selection must contain exactly the new set, optionally retaining the earlier selection for other applicant trips in full. Unknown or non-applicant selections block before Save. The guard checks protected answers, remarks, verification and bank values; non-attachment form values are checked before and after Save. Before recording an attempt, the runner checks that the modal contains exactly one clickable `Save` button without clicking it. After an attempt begins, a click or response timeout leaves the attempt uncertain. If substantive data changes or Save persistence cannot be confirmed, stop for investigation; do not click Save again blindly or auto-revert values.

The form comparison waits for a stable snapshot before staging and for that same snapshot after reload. It matches identifiable controls by field identity rather than display order. An unverified form holds the file before Save or stops the run after Save, before any download. Mismatch diagnostics report the control type and position, not field names or values. This check does not unblock an existing `STOPPED_SAFETY` checkpoint.

This is a real source write. Inspect mode does not permit it. City Bank Save is independent and always blocked. The runner does not subscribe to Verify live updates: its background `POST /api/broadcasting/auth` is blocked without stopping preparation. Other unexpected Verify write requests still stop the run.

### PDF review

The original native generated PDF is retained. Immediately after each download, and again after preparing the final PDF, the runner checks that page 1 is the Verify **Verification Report** with the correct applicant and file number. It checks the report section for Bank, Office/Business, and House/Residence trips, and checks that the following attachment headings match the trip, saved labels, and counts. A missing or mismatched report page or attachment holds the request; raw images are never substituted to fabricate a report.

For standalone documents (LOI, salary certificate, payslip, declaration, authorization letter), the runner keeps that same Barikoi-generated report as page 1, followed only by the mapped attachment pages.

Every prepared PDF must be below **1,000,000 bytes**, renderable and page-complete, with relevant identity text preserved. The runner automatically tries lossless optimization first, then compresses embedded images when the result is still at or over the limit. Bank statement PDFs have additional scan settings for long exports; the report cover, text, and attachment count are retained. The runner stops at its quality floor: if no candidate fits, it keeps the original download and does not produce an upload candidate. Prepare mode writes PDFs and previews without asking for approval and does not mark them as cleared for upload.

In Run mode, review the exact final PDF for readability, correct orientation, identity, and all required pages and details. Only an explicit YES sets the review flag; a changed hash invalidates approval. No size/hash check proves visual correctness.

### Upload behavior

Before the first upload, the runner reopens **every** final PDF and rechecks its report page, saved attachments, review flag, size, and hash. One failure blocks the entire package before any file is sent. The runner uploads the exact bytes that passed this check. It also rechecks current bank identity, Request Date, MIS, destination input IDs/labels and existing Report documents before selecting any file. Duplicate labels can be distinguished by their stable input IDs; ambiguous identity is never inferred.

Each attempt is checkpointed before file selection. File selection sends a real upload. Visible acceptance/link checks are followed by a bank-origin GET/hash check where supported. The status distinguishes verified uploads from accepted-but-unverified uploads.

**City Bank Save, Submit, removal and replacement are not performed.** An uploaded file can remain on the bank server even without Save. Uploaded is not equivalent to saved-form persistence, Received Full or final submission.

## 5. Terminal updates and evidence

Typical stages include:

```text
DISCOVERY: page 1/3, ... requests collected
FILE: [2/15] <full serial> | <applicant>
SKIPPED: MIS Received (Full), green
UR: <exact requested fields>
PREPARE: 1/4 <field> from trip <id>
UPLOAD: <field> accepted; hash verified=True/False
DONE: UPLOADED_NO_BANK_SAVE
NEEDS_REVIEW / SOURCE_SAVE_NEEDS_REVIEW / UNKNOWN_UPLOAD / FAILED
SUMMARY: <summary.csv> ; <checkpoint.json>
```

Private outputs:

```text
runs/daily/
└── YYYY-MM-DD/
    ├── terminal.log
    ├── discovery.json
    ├── checkpoint.json
    ├── summary.json
    ├── summary.csv
    └── <request-key>/<run-time>/
        ├── manifest.json
        ├── downloads/       # isolated native originals / intermediate candidates
        ├── previews/
        ├── final/           # only size/content-validated candidates
        └── bank_uploaded_NO_SAVE.png
```

The folder date is the day the runner started (Asia/Dhaka), not a Request Date filter. Request checkpoints use full serial plus bank request reference, not just applicant name. The runner checks earlier dated checkpoints for prior attempts and terminal states. A checkpoint is not proof of real bank completion; inspect actual statuses and bank evidence.

## 6. Failure/restart rules

1. After any upload attempt or uncertain source Save, **stop that file and reconcile manually**. No automatic retries, resume-upload, deletion or rollback are implemented.
2. A rerun skips such requests instead of uploading duplicates, even if MIS is still blank because Bank Save was not performed.
3. Never delete/edit a checkpoint, reset attempts or create a new request identity just to force a retry.
4. If a request is only mapped/inspected and no uncertain writes exist, a new authorized run can prepare it again. Existing prior artifacts remain under the earlier run directory.
5. Source/backend/UI contract changes, wrong date scope, invalid page totals and unexpected write-guard violations stop the day rather than silently bypassing checks. On a Verify guard stop, look for `VERIFY_GUARD` in `terminal.log`: it records the first blocked method, redacted path and whether a selection Save was armed, without logging headers, query strings or payloads.
6. Session/MFA/CAPTCHA behavior is not generalized. Unexpected login behavior requires operator intervention; do not loop login attempts.
7. Ctrl+C closes the browser, but it is not rollback. Inspect the checkpoint before restarting.

### Supervised recovery for the old Save-button timeout

Use this only after reviewing a legacy first Verify Save timeout caused by the old Save locator. Do not have another runner or operator editing the request during reconciliation.

```bash
./agent/.venv/bin/python daily_runner.py --mode run --serial CA-2026-11-0001234 --reconcile-source-save
```

This option requires a full serial. It rejects prior uploads, multiple blocked attempts, newer Save failures, and changed or unreadable live state. It reopens the matching Verify report, checks that the original trip has no saved attachment selections, and reproduces the old locator failure while testing the corrected button without clicking it. Only explicit operator confirmation records the reconciliation; the original attempt and run artifacts are preserved. The new run still asks for PDF review and approval before any bank upload. Do not use this option to resolve an ambiguous bank upload or a Save that may have persisted.

If Verify already shows every requested attachment saved for the first requested field, use `--resume-saved-selection` with the full serial and `--mode prepare` or `--mode run`. For an exact selection the runner proceeds directly to **Download Selected** without another Save. If known extra attachments are selected on the same trip, it saves only the requested selection before downloading. It will not resume after any bank upload attempt or if a requested attachment is missing or a saved ID is unknown. `--confirm-authorized` explicitly confirms operator authority and approved network for this one-file recovery in place of the startup prompt; it does not skip PDF review or bank upload approval.

### Supervised recovery for the old post-Save form stop

Use this only for the checkpoint message **“Verify form values changed after Save; stop for review”** or a reviewed recovery whose subsequent Save was blocked before it was sent. Replace the example with the affected full serial:

```bash
./agent/.venv/bin/python daily_runner.py --mode run --serial CA-2026-11-0001234 --recover-verify-form-stop
```

To diagnose the hold without saving or uploading, use the same command with `--mode inspect`. It checks the report, saved selection, and mappings without modifying the checkpoint. Add `--probe-verify-export` in inspect mode to test whether ticking the left-hand box reveals **Download Selected (1)** and to capture the browser's Verify Save request while blocking it from reaching the server. No PDF is downloaded or uploaded in this probe. Look for `VERIFY_CHECKBOX_PROBE`, `VERIFY_SAVE_PROBE`, `RESUME_HELD`, or `RESUME_ERROR` in the private `terminal.log`.

The runner requires no prior City Bank uploads and the exact saved attachment selection on the original Verify trip. In `prepare` or `run` mode, it opens that trip for operator review. Only if the report values are correct, type `YES` to permit saving the same attachments. The runner rechecks the reviewed form and keeps the original attempt history. Only after Verify confirms the Save does it tick the left-hand trip checkbox and download. In run mode it asks for PDF review and separate upload approval, then stops without clicking City Bank Save. This option does not bypass substantive report changes, unexpected writes or prior upload attempts.

## Limits and rollout

- This remains a **supervised** workflow. Ambiguous or unsupported mappings are held, and the operator must review all PDFs before bank upload.
- OCR runs locally with Tesseract. It does not replace PDF or destination review.
- No bank final Save/submission, report replacement, automatic retry, account reconciliation or broad multi-person support is provided.
- The Verify Save and bank grid/search contracts are checked conservatively. If a live portal changes, the runner may hold a file until the maintainer adapts and retests it.
- The offline browser fixtures do not establish live portal compatibility. Validate one authorized request before attempting a batch.
- The supported live entry point is `daily_runner.py` at the repository root; the older live utilities in `agent/` are not substitutes.

Keep the `.env`, run directories, original PDFs, screenshots, manifests and logs private and out of version control. If handing the single file over outside this repository, provide equivalent ignore rules and approved storage/retention controls.
