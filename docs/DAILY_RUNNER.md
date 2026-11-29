# Junior runbook: one-file daily runner

## What to hand over

The runnable implementation is **[daily_runner.py](../daily_runner.py)** at the project root. It is self-contained: it does not import `agent/` or another project Python file, and it does not require access to an AI assistant, model API, OCR service, or MCP server.

The junior needs:

1. `daily_runner.py`.
2. A privately supplied `.env` beside it, using the keys in [.env.example](../.env.example).
3. Python 3.10+, the dependencies below, Chromium, a visible desktop browser session, and bank-approved network access.
4. Authority to work on the City Bank My Q requests in scope and to make the prompted review decisions.

**Validation status:** the file and offline tests were implemented, but this assistant session could not execute them: shell execution and editor diagnostics were denied by the session's unavailable Auto-mode safety check. No live daily batch was run. The new runner is **for supervised validation, not an asserted production-ready unattended system**.

Prepare/run modes are locked until the junior successfully runs the embedded offline tests for the exact script and installed dependency versions. A passing local fixture still does not prove the live bank/date-widget/Verify contract; first live validation must be limited and supervised.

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

Do not silently upgrade a working environment during live processing. After changing the runner or dependency versions, rerun its offline tests.

### Private configuration

The root `.env` is loaded automatically for live modes, independent of the shell's working directory. Existing process environment values take precedence; password interpolation is disabled.

Required keys: `VERIFY_EMAIL`, `VERIFY_PASS`, `CITY_ID`, `CITY_PASS`.

Optional origins: `VERIFY_BASE`, `CITY_BASE`. Origins must be HTTPS without `/reports`, `/login`, embedded credentials or query strings. Standard production origins are already defaults in the script.

`creds.md` is not a runtime fallback for the standalone runner. Use `.env`. Never paste passwords into CLI arguments, tickets, terminal output, or the Python file. The offline-test mode does not load `.env` or use real credentials.

## 2. Run offline tests first

```bash
./agent/.venv/bin/python daily_runner.py --offline-test
```

Or use `.venv/bin/python` if the file was handed over standalone.

The embedded tests create synthetic bank/source pages and synthetic PDFs. Browser traffic is intercepted and external origins are blocked; APIRequestContext retrievals are replaced with an in-memory reader. No real portal credentials are loaded. The test fixture's binary-safe transfer field is not part of the real bank contract.

The suite covers queue pages/date checks, MIS handling, exact identities, native selection Save/download, unrelated source-data changes, manual LOI mapping/PDF cards, standalone-page selection, PDF compression, size/hash/review gates, existing-document/rejection behavior, checkpoints, and blocked bank Save.

**All tests must finish successfully, with no errors/skips.** Successful results produce a private `runs/daily/runner_selftest.json` receipt bound to this script's SHA-256 and dependency/runtime fingerprint. Failed tests leave write modes locked. Do not edit the receipt or script to bypass the gate. Keep failures and ask the maintainer to resolve them; do not attempt a live write run.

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

Explicit inspection command:

```bash
./agent/.venv/bin/python daily_runner.py --mode inspect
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

Only after offline tests pass and inspection is confirmed:

```bash
# One eligible file only; real Verify selection Saves, no bank uploads:
./agent/.venv/bin/python daily_runner.py --mode prepare --limit 1

# One eligible file, with automatic mapping, PDF review and real-upload approval prompts:
./agent/.venv/bin/python daily_runner.py --mode run --limit 1
```

`--limit` counts eligible processed files after skips, not every scanned row. Without it, the menu/run processes the discovered eligible requests sequentially.

One startup confirmation covers My Q scope and, if applicable, saving attachment selections in Verify. Prepare mode does not ask for per-document approvals. Run mode still requires PDF review and explicit approval for actual bank uploads. Enter/default declines consent; `q` or Ctrl+C stops the run. Keep the browser open and do not edit Verify answers, remarks, verification state or bank details while it is working.

### Automatic attachment mapping

- Before preparing any PDFs, the runner checks the full Verify trip list and inventories the attachment cards on every primary-applicant trip. It does not use co-applicant or guarantor attachments. If trip IDs or the available attachment metadata disagree with the inventory, it holds the request.
- The City Bank request and matched Finished Verify report establish the applicant. OCR classifies the contents of attachments on the eligible applicant trips; it does not look for the applicant's name inside those attachments. It checks attachments regardless of their card label. For example, a visible **Payslip** heading can satisfy a **Pay Slip** request even on a generic `LOI` or Office card.
- Salary Certificates, Letters of Introduction and Pay Slips come from the applicant's Office or Business trips. The combined **Letter of Introduction (LOI) / Salary Certificate (Original)** field prefers a Salary Certificate if both types are available. Pay Slip and Self Declaration are separate document types.
- When there are multiple matches for an office income field, the runner picks one automatically and logs `AUTO_PICK`. For the same type, it prefers an Office trip to a Business trip, then stronger document evidence; stable IDs break ties. Each requested income field gets a standalone PDF from one attachment, not a merge of duplicate submissions.
- Authorization letters must match the bank and any account number requested; a statement is not a substitute. Unresolved fields or trips hold the whole request. No partial uploads are attempted. Visual PDF review is required before upload.

### Verify Save behavior

After the complete field plan is mapped, each group uses:

**Open/select trip → select intended attachments → controlled Verify Save → fresh persisted-selection verification → Download Selected.**

The source Save guard checks the application/trip/attachment IDs and protected answer/remark/verification/bank values against server state. Non-attachment form values are checked before and after Save. Unknown API/state shapes block rather than guess. If substantive data changes or Save persistence cannot be confirmed, stop for investigation; do not click Save again blindly or auto-revert values.

This is a real source write. Inspect mode does not permit it. City Bank Save is independent and always blocked.

### PDF review

The original native generated PDF is retained. Missing attachment pages/identity evidence blocks the file; raw images are never substituted to fabricate a form.

For standalone documents, the runner identifies attachment pages in the native download and excludes the report cover. It holds output it cannot identify safely. The original is retained.

Every prepared PDF must be below **1,000,000 bytes**, renderable and page-complete, with relevant identity text preserved. Prepare mode writes PDFs and previews without asking for approval, and does not mark them as cleared for upload.

In Run mode, review the exact final PDF for readability, correct orientation, identity, and all required pages and details. Only an explicit YES sets the review flag; a changed hash invalidates approval. No size/hash check proves visual correctness.

### Upload behavior

The runner rechecks current bank identity, Request Date, MIS, destination input IDs/labels and existing Report documents before selecting any file. Duplicate labels can be distinguished by their stable input IDs; ambiguous identity is never inferred.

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
├── runner_selftest.json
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
5. Source/backend/UI contract changes, wrong date scope, invalid page totals and unexpected write-guard violations stop the day rather than silently bypassing checks.
6. Session/MFA/CAPTCHA behavior is not generalized. Unexpected login behavior requires operator intervention; do not loop login attempts.
7. Ctrl+C closes the browser, but it is not rollback. Inspect the checkpoint before restarting.

## Limits and rollout

- This remains a **supervised** workflow. It will pause for mapping, date-widget fallback and PDF review; it is not an unattended cron job.
- No OCR/vision classification is implemented. Human review replaces those content decisions.
- No bank final Save/submission, report replacement, automatic retry, account reconciliation or broad multi-person support is added.
- The source API/state/Save payload and bank grid/search contracts are checked conservatively. A changed contract may block a file until the maintainer adapts and retests it.
- The embedded browser fixtures and self-test receipt cannot prove the live sites behave identically. First real use requires a supervised one-file validation, separately authorized.
- Tests, syntax checks and live operation were **not executed in the current assistant session** due tool permissions. Do not represent this new script as live-verified; run its local tests first and report any failure to the maintainer.
- Existing `agent/` scripts remain historical/diagnostic tools; the junior's entry point is this root-level runner. No Git commit or push is part of this change.

Keep the `.env`, run directories, original PDFs, screenshots, manifests and logs private and out of version control. If handing the single file over outside this repository, provide equivalent ignore rules and approved storage/retention controls.
