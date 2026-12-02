# Verify → City Bank document-transfer tools

Supervised Python/Playwright tooling for preparing verification PDFs in Barikoi Verify and uploading them to the correct City Bank CityFast UR fields.

## Start here

Use **[daily_runner.py](daily_runner.py)**, the supported standalone entry point. The [daily runbook](docs/DAILY_RUNNER.md) covers installation, private `.env` setup, local Tesseract OCR, PDF review, and recovery.

After setup, run the offline suite from the repository root:

```bash
./agent/.venv/bin/python -m unittest discover -s agent -p 'test_daily_runner*.py'
```

The suite simulates both portals. It does not establish live portal compatibility. Before processing a batch, start with read-only inspection and validate one explicitly authorized request under supervision.

## Before using either portal

- Work only on authorized requests from a bank-approved network. The runner uses City Bank **My Q** without a Request Date filter; use the full `--serial` to target one request.
- Prepare and Run save attachment selections in Verify before native PDF download. Inspect does not Save. Green **Received (Full)** files are skipped, and unclear statuses or mappings are held for review.
- **Selecting a City Bank UR file uploads it immediately.** Run requires PDF review and separate upload approval, and never clicks City Bank Save or Submit. Do not retry an uncertain upload or Verify Save without reconciling it first.
- Keep credentials, customer PDFs, screenshots, and run evidence private and out of version control.

## Reference

- [Operating and mapping rules](verify-citybank-upload-agent-prompt.md): source identity, document mappings, and write boundaries.
- [Legacy tooling and hybrid tests](docs/HYBRID_TESTING.md): maintenance reference for the older `agent/` helpers and what their historical tests verified. These helpers are not the daily workflow.
