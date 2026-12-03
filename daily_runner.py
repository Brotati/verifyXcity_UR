#!/usr/bin/env python3
"""Supervised Verify -> City Bank DAILY RUNNER. No AI/OCR account is required.

ONE-TIME SETUP (Python 3.10+; desktop/display required):
    python -m pip install playwright PyMuPDF python-dotenv tzdata
    python -m playwright install chromium
    Put private VERIFY_EMAIL, VERIFY_PASS, CITY_ID, CITY_PASS in .env beside this file.

RUN:
    python daily_runner.py                 # Safe startup menu; Enter = inspect only
    python daily_runner.py --mode inspect
    python daily_runner.py --serial CA-0001234  # Work only on the matching My Q request
    python daily_runner.py --mode prepare --limit 1
    python daily_runner.py --mode run --limit 1

Scope is City Bank MY Q, with no Request Date filter. Preparation SAVES
attachment selections in Verify. Run mode additionally uploads approved PDFs immediately.
CITY BANK SAVE/FINAL SUBMISSION IS ALWAYS FORBIDDEN. Local OCR matches document
content on the verified applicant's trips; visual review is mandatory before a bank upload.
Finish all work on the current page, print its results, then ask yes/no before
opening the next page. Only yes/y advances; Enter/no stops. Never blindly retry uploads.

Self-contained: does not import agent/ or any other project Python file.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import html
import json
import os
import re
import sys
import io
import math
import shutil
import subprocess
import unicodedata
import tempfile
import time
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse, unquote_plus
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

VERSION = "1.0.0-supervised"
ROOT = Path(__file__).resolve().parent
LIMIT = 1_000_000
TERMINAL_STATES = {"UPLOADED_NO_BANK_SAVE", "UPLOADED_UNVERIFIED_NO_BANK_SAVE", "SKIPPED_RECEIVED_FULL"}
OFFICE_INCOME_FIELDS = {"salary", "payslip", "loi", "loi_or_salary"}
DOCUMENT_CARD_FAMILIES = {
    'withdraw letter': 'authorization', 'withdrawal letter': 'authorization',
    'authorization letter': 'authorization', 'authorisation letter': 'authorization',
    'salary certificate': 'salary', 'salary certificate original': 'salary',
    'letter of introduction': 'loi', 'letter of introduction loi': 'loi',
    'pay slip': 'payslip', 'payslip': 'payslip',
    'self declaration': 'declaration', 'self income declaration': 'declaration',
}
AUTHORIZATION_LABEL_REVIEW = "verify_label_requires_review"
LEGACY_VERIFY_FORM_STOP = 'Verify form values changed after Save; stop for review.'
VERIFY_SAVE_BLOCKED_BEFORE_SEND = 'Verify Save request was blocked before it was sent; inspect VERIFY_GUARD.'
REVIEWED_TRIP_RECOVERY = 'OPERATOR_REVIEWED_FORM_AND_APPROVED_CORRECTED_TRIP_SAVE'
pdf: Any = None
expect: Any = None


class StopDay(RuntimeError):
    """Session, date-scope, or unsafe-write failure: stop the entire run."""


class HoldFile(RuntimeError):
    """Needs human attention: no more writes for this file."""


class VerifyNotFinished(HoldFile):
    """The matched Verify report cannot be used until its status is Finished."""

    def __init__(self, status: str):
        self.status = status
        super().__init__(f"Verify status is {status!r}; only Finished reports are eligible." if status
                         else "Verify status is blank or unreadable; only Finished reports are eligible.")


class QuitDay(Exception):
    pass


def norm(value: Any) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", str(value or "").casefold()).split())


def requested_serial(value: str) -> str:
    serial = value.strip().upper()
    if not re.fullmatch(r"[A-Z]+-(?:[0-9]{4}-[0-9]{2}-)?[0-9]+", serial):
        raise argparse.ArgumentTypeError("use PREFIX-YYYY-MM-NUMBER or PREFIX-NUMBER")
    return serial


def matches_requested_serial(requested: str, actual: str) -> bool:
    if actual.upper() == requested:
        return True
    if requested.count("-") == 1:
        prefix, suffix = requested.split("-")
        return re.fullmatch(rf"{re.escape(prefix)}-[0-9]{{4}}-[0-9]{{2}}-{re.escape(suffix)}", actual, re.I) is not None
    return False


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(prefix=".checkpoint_", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, indent=2, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)  # Only our own temporary checkpoint, never source evidence.


def prompt(message: str) -> str:
    try:
        answer = input(message + " ").strip()
    except (EOFError, KeyboardInterrupt):
        raise QuitDay("Operator stopped the run; inspect checkpoints before resuming.") from None
    if answer.casefold() in {"q", "quit"}:
        raise QuitDay("Operator stopped the run.")
    return answer


def confirm(message: str) -> bool:
    return prompt(message + " [type YES to confirm; Enter = no; q = stop]") == "YES"


def parse_date(text: str) -> date:
    """Parse bank English dates without relying on the machine locale."""
    value = html.unescape(text or "").strip()
    match = re.search(r"\b(20\d{2})-(\d{1,2})-(\d{1,2})\b", value)
    if match:
        return date(*map(int, match.groups()))
    match = re.search(r"\b(\d{1,2})[- /]([A-Za-z]{3,9})[- /](\d{2,4})\b", value)
    if match:
        day, month, year = match.groups()
        months = {name: i for i, name in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
        number = months.get(month[:3].casefold())
        year_number = int(year) + (2000 if len(year) == 2 else 0)
        if number:
            return date(year_number, number, int(day))
    match = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(20\d{2})", value)
    if match:
        day, month, year = map(int, match.groups())
        return date(year, month, day)
    raise HoldFile("Cannot safely read the bank request date.")


def today_dhaka() -> date:
    try:
        return datetime.now(ZoneInfo("Asia/Dhaka")).date()
    except ZoneInfoNotFoundError:
        raise StopDay("Timezone data missing. Install tzdata; do not use a guessed local date.") from None


def green(color: str) -> bool:
    match = re.fullmatch(r"rgba?\(\s*([\d.]+)[,\s]+([\d.]+)[,\s]+([\d.]+)(?:\s*[,/]\s*([\d.]+))?\s*\)", color or "")
    if not match:
        return False
    r, g, b = map(float, match.group(1, 2, 3))
    alpha = float(match.group(4)) if match.group(4) else 1
    return alpha > 0 and g >= 64 and g > r * 1.2 and g > b * 1.2


def mis_decision(text: str, colors: list[str]) -> str:
    token = re.sub(r"[^a-z0-9]", "", (text or "").casefold())
    if token in {"receivedfull", "receivedfully", "fullyreceived"} and colors and all(map(green, colors)):
        return "SKIPPED_RECEIVED_FULL"
    return "ELIGIBLE" if not (text or "").strip() else "NEEDS_REVIEW"


def dependencies() -> Any:
    global pdf, expect
    try:
        import pymupdf as pdf_module
        from playwright.sync_api import sync_playwright, expect as playwright_expect
    except ImportError:
        raise StopDay("Dependencies missing. Run: python -m pip install playwright PyMuPDF python-dotenv tzdata ; python -m playwright install chromium") from None
    pdf, expect = pdf_module, playwright_expect
    return sync_playwright


@dataclass
class Config:
    verify: str
    bank: str
    verify_email: str
    verify_password: str
    bank_id: str
    bank_password: str
    ocr_languages: str = "eng+ben"
    tesseract_cmd: str = "tesseract"

    @classmethod
    def load(cls) -> "Config":
        try:
            from dotenv import load_dotenv
        except ImportError:
            raise StopDay("Install python-dotenv before live use.") from None
        load_dotenv(ROOT / ".env", override=False, interpolate=False)
        names = ("VERIFY_EMAIL", "VERIFY_PASS", "CITY_ID", "CITY_PASS")
        if any(not os.environ.get(key) for key in names):
            raise StopDay("Missing private credentials. Set VERIFY_EMAIL, VERIFY_PASS, CITY_ID, CITY_PASS in .env or the process environment.")
        verify = os.environ.get("VERIFY_BASE", "https://verify.bmapsbd.com").rstrip("/")
        bank = os.environ.get("CITY_BASE", "https://cityfastagent.citybankplc.com").rstrip("/")
        if any(urlparse(value).scheme != "https" or not urlparse(value).hostname or urlparse(value).path not in {"", "/"}
               or urlparse(value).username or urlparse(value).password or urlparse(value).query or urlparse(value).fragment
               for value in (verify, bank)):
            raise StopDay("Live portal bases must be HTTPS origins, without /reports or /login.")
        if urlparse(verify).hostname == urlparse(bank).hostname:
            raise StopDay("Verify and bank must not share the same configured origin.")
        return cls(verify, bank, *(os.environ[key] for key in names),
                   ocr_languages=os.environ.get("OCR_LANGUAGES", "eng+ben"),
                   tesseract_cmd=os.environ.get("TESSERACT_CMD", "tesseract"))


@dataclass
class Job:
    serial: str
    applicant: str
    rrn: str
    request_date: str
    mis: str
    colors: list[str]

    @property
    def key(self) -> str:
        return hashlib.sha256((self.serial + "|" + self.rrn).encode()).hexdigest()[:20]

    @property
    def suffix(self) -> str:
        result = self.serial.split("-")[-1]
        if not re.fullmatch(r"\d+", result):
            raise HoldFile("Bank serial does not have a numeric suffix.")
        return result


class Journal:
    def __init__(self, directory: Path):
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = directory / "checkpoint.json"
        self.state = self.read_checkpoint(self.path) if self.path.exists() else {"version": VERSION, "jobs": {}}
        # My Q can contain the same request on later run dates. Keep the
        # no-retry guard across dated logs, including logs from date-scoped runs.
        self.blocked_prior: set[str] = set()
        for path in directory.parent.glob("????-??-??/checkpoint.json"):
            if path != self.path:
                self.blocked_prior.update(key for key, record in self.read_checkpoint(path)["jobs"].items()
                                          if self.blocks_resume(record))

    @staticmethod
    def read_checkpoint(path: Path) -> dict:
        try:
            state = json.loads(path.read_text())
        except (OSError, ValueError):
            raise StopDay(f"Cannot read checkpoint {path}; do not bypass prior attempts.") from None
        if (not isinstance(state, dict) or not isinstance(state.get("jobs"), dict)
                or any(not isinstance(record, dict) for record in state["jobs"].values())):
            raise StopDay(f"Invalid checkpoint {path}; do not bypass prior attempts.")
        return state

    def log(self, stage: str, message: str) -> None:
        line = f"[{datetime.now().strftime('%H:%M:%S')}] {stage}: {message}"
        print(line, flush=True)
        with (self.directory / "terminal.log").open("a", encoding="utf-8") as output:
            output.write(line + "\n")

    def get(self, job: Job) -> dict:
        return self.state["jobs"].get(job.key, {})

    @staticmethod
    def blocks_resume(record: dict) -> bool:
        return bool(record.get("uploads") or record.get("source_save_uncertain") or record.get("in_progress")) or record.get("status") in TERMINAL_STATES

    def blocked_resume(self, job: Job) -> bool:
        return job.key in self.blocked_prior or self.blocks_resume(self.get(job))

    def blocked_checkpoint(self, job: Job) -> tuple[Path, dict]:
        matches = []
        for path in self.directory.parent.glob('????-??-??/checkpoint.json'):
            record = self.read_checkpoint(path)['jobs'].get(job.key)
            if record and self.blocks_resume(record):
                matches.append((path, record))
        if len(matches) != 1:
            raise HoldFile('Reconciliation requires exactly one blocked checkpoint for this request.')
        return matches[0]

    def legacy_save_for_reconciliation(self, job: Job) -> tuple[Path, dict]:
        path, record = self.blocked_checkpoint(job)
        identity = record.get('job') or {}
        saves = record.get('source_saves')
        attempt = saves[0] if isinstance(saves, list) and len(saves) == 1 and isinstance(saves[0], dict) else {}
        ids = attempt.get('attachment_ids')
        if (identity.get('serial') != job.serial or identity.get('rrn') != job.rrn
                or identity.get('request_date') != job.request_date or norm(identity.get('applicant')) != norm(job.applicant)
                or record.get('status') != 'FAILED'
                or record.get('reason') != 'TimeoutError: inspect browser/evidence; no automatic retry'
                or record.get('source_save_uncertain') is not True or record.get('in_progress') is not False
                or record.get('uploads') != [] or record.get('bank_save_clicked') is not False or record.get('items') != []
                or record.get('verify_status') != 'Finished' or not record.get('source_file') or record.get('source_save_reconciliation')
                or attempt.get('status') != 'SAVE_ATTEMPT_STARTED' or not attempt.get('trip_id')
                or not isinstance(ids, list) or not ids or not all(isinstance(value, str) and value for value in ids)
                or len(ids) != len(set(ids))):
            raise HoldFile('This checkpoint is not an eligible legacy first Verify Save timeout. It remains blocked.')
        return path, record

    def record_legacy_save_reconciliation(self, job: Job, prior: tuple[Path, dict]) -> None:
        if self.legacy_save_for_reconciliation(job) != prior:
            raise HoldFile('The checkpoint changed during reconciliation; it remains blocked.')
        path, original = prior
        state = self.read_checkpoint(path)
        if state['jobs'].get(job.key) != original:
            raise HoldFile('The checkpoint changed during reconciliation; it remains blocked.')
        record = state['jobs'][job.key]
        record['source_save_reconciliation'] = {
            'kind': 'OPERATOR_CONFIRMED_LEGACY_SAVE_LOCATOR_TIMEOUT',
            'confirmed_at': datetime.now().isoformat(timespec='seconds'),
            'original_attempt': record['source_saves'][0],
            'original_run_directory': record.get('directory'),
            'evidence': 'Old selector absent, replacement actionable, no saved attachment IDs for the trip.',
        }
        record['source_save_uncertain'] = False
        record['updated'] = datetime.now().isoformat(timespec='seconds')
        atomic_json(path, state)
        if path == self.path:
            self.state = state
        self.blocked_prior.discard(job.key)
        self.log('SOURCE_SAVE_RECONCILED', f'{job.serial}: prior attempt retained; operator authorized a fresh run.')

    def saved_selection_for_resume(self, job: Job, *, form_stop: bool = False) -> tuple[Path, dict]:
        path, record = self.blocked_checkpoint(job)
        identity = record.get('job') or {}
        saves = record.get('source_saves')
        attempt = saves[-1] if isinstance(saves, list) and saves and isinstance(saves[-1], dict) else {}
        ids = attempt.get('attachment_ids')
        status, reason = record.get('status'), record.get('reason')
        if form_stop:
            history = record.get('source_save_resume_history') or []
            prior_review = any(isinstance(entry, dict) and entry.get('kind') == REVIEWED_TRIP_RECOVERY
                               and entry.get('original_reason') == LEGACY_VERIFY_FORM_STOP for entry in history)
            eligible_status = ((status == 'STOPPED_SAFETY' and reason == LEGACY_VERIFY_FORM_STOP)
                               or (status == 'SOURCE_SAVE_NEEDS_REVIEW' and reason == VERIFY_SAVE_BLOCKED_BEFORE_SEND
                                   and prior_review))
        else:
            eligible_status = status in {'FAILED', 'SOURCE_SAVE_NEEDS_REVIEW'}
        if (identity.get('serial') != job.serial or identity.get('rrn') != job.rrn
                or identity.get('request_date') != job.request_date or norm(identity.get('applicant')) != norm(job.applicant)
                or not eligible_status
                or record.get('source_save_uncertain') is not True or record.get('in_progress') is not False
                or record.get('uploads') != [] or record.get('bank_save_clicked') is not False or record.get('items') != []
                or record.get('verify_status') != 'Finished' or not record.get('source_file')
                or attempt.get('status') != 'SAVE_ATTEMPT_STARTED' or not attempt.get('trip_id')
                or not isinstance(ids, list) or not ids or not all(isinstance(value, str) and value for value in ids)
                or len(ids) != len(set(ids))):
            raise HoldFile('This checkpoint is not eligible for the requested Verify recovery.')
        if form_stop and any(not isinstance(save, dict) or save.get('status') != 'SAVE_ATTEMPT_STARTED'
                             or save.get('trip_id') != attempt['trip_id']
                             or not isinstance(save.get('attachment_ids'), list)
                             or not all(isinstance(value, str) for value in save['attachment_ids'])
                             or sorted(save['attachment_ids']) != sorted(ids) for save in saves):
            raise HoldFile('The stopped run attempted different Verify selections; manual reconciliation is required.')
        return path, record

    def record_saved_selection_resume(self, job: Job, prior: tuple[Path, dict], *, exact: bool,
                                      form_stop: bool = False) -> None:
        if self.saved_selection_for_resume(job, form_stop=form_stop) != prior or (form_stop and not exact):
            raise HoldFile('The checkpoint changed while verifying the saved selection; it remains blocked.')
        path, original = prior
        state = self.read_checkpoint(path)
        if state['jobs'].get(job.key) != original:
            raise HoldFile('The checkpoint changed while verifying the saved selection; it remains blocked.')
        record = state['jobs'][job.key]
        kind = 'EXACT_SELECTION_OBSERVED_IN_VERIFY' if exact else 'REQUESTED_ATTACHMENTS_PRESENT_WITH_EXTRAS'
        if form_stop:
            kind = REVIEWED_TRIP_RECOVERY
        record.setdefault('source_save_resume_history', []).append({
            'kind': kind,
            'verified_at': datetime.now().isoformat(timespec='seconds'),
            'original_attempt': record['source_saves'][-1], 'original_run_directory': record.get('directory'),
            'original_reason': record.get('reason'),
        })
        if not form_stop:
            record['source_save_uncertain'] = False
        atomic_json(path, state)
        if path == self.path:
            self.state = state
        if form_stop:
            self.log('SOURCE_SAVE_RECOVERY_APPROVED', f'{job.serial}: operator reviewed Verify; original attempt remains in the checkpoint.')
            return
        self.blocked_prior.discard(job.key)
        detail = ('exact saved selection verified; no repeated Save' if exact else
                  'all requested attachments are saved, but extras must be excluded before download')
        self.log('SOURCE_SAVE_RESUMED', f'{job.serial}: {detail}.')

    def update(self, job: Job, **changes: Any) -> dict:
        record = self.state["jobs"].setdefault(job.key, {"job": asdict(job), "uploads": [], "bank_save_clicked": False})
        record.update(changes)
        record["updated"] = datetime.now().isoformat(timespec="seconds")
        atomic_json(self.path, self.state)
        return record

    def summary(self) -> None:
        rows = []
        for key, record in self.state["jobs"].items():
            job = record.get("job", {})
            rows.append({"key": key, "serial": job.get("serial"), "applicant": job.get("applicant"),
                         "rrn": job.get("rrn"), "status": record.get("status"), "reason": record.get("reason", ""),
                         "uploads": len(record.get("uploads", [])), "bank_save_clicked": False})
        atomic_json(self.directory / "summary.json", rows)
        with (self.directory / "summary.csv").open("w", newline="", encoding="utf-8") as output:
            writer = csv.DictWriter(output, fieldnames=["key", "serial", "applicant", "rrn", "status", "reason", "uploads", "bank_save_clicked"])
            writer.writeheader()
            writer.writerows(rows)


# jqx metadata is read in one browser evaluation; never iterate stale row locators.
GRID_SNAPSHOT = r"""() => {
 const grid=document.querySelector('#jqxgrid')||document.querySelector('.jqx-grid');
 if(!grid || !window.jQuery || !window.jQuery.fn.jqxGrid)throw Error('jqx grid API unavailable');
 const jq=window.jQuery(grid), columns=jq.jqxGrid('columns')?.records;
 const canonical=s=>(s||'').replace(/<[^>]*>/g,'').toLowerCase().replace(/[^a-z0-9]/g,'');
 if(!Array.isArray(columns))throw Error('Grid column metadata unavailable');
 const aliases={serial:['fileserialno'],applicant:['applicantname'],rrn:['requestreferenceno','rrn'],
 request_date:['requestdate'],mis:['misreportreceivestatus','misreportreceivedstatus']};
 const indices={};
 for(const [key,names] of Object.entries(aliases)){
   const found=columns.map((c,i)=>({c,i})).filter(x=>names.includes(canonical(x.c.text)));
   if(found.length!==1)throw Error('Missing/ambiguous grid column: '+key);
   indices[key]=found[0].i;
 }
 const info=jq.jqxGrid('getpaginginformation');
 const data=jq.jqxGrid('getdatainformation');
 const count=(value,name)=>{
   if(typeof value==='string'){
     if(!/^\d+$/.test(value.trim()))throw Error('Invalid grid '+name);
     value=Number(value.trim());
   }
   if(!Number.isSafeInteger(value)||value<0)throw Error('Grid '+name+' unavailable');
   return value;
 };
 const total=count(info.rowscount ?? data?.rowscount,'total count');
 const page=count(info.pagenum,'page number'),pages=count(info.pagescount,'page count');
 const pageSize=count(info.pagesize,'page size');
 if(pageSize<1)throw Error('Invalid bank page size');
 let records=jq.jqxGrid('getdisplayrows');
 if(!Array.isArray(records))throw Error('Loaded bank records are unavailable');
 // Server-paged grids expose the current batch; client-paged grids expose all
 // display rows. Neither is limited to the DOM viewport's recycled row nodes.
 if(records.length>pageSize)records=records.slice(page*pageSize,(page+1)*pageSize);
 const expected=Math.min(pageSize,Math.max(0,total-page*pageSize));
 if(records.length!==expected)throw Error('Current page data is incomplete: '+records.length+' of '+expected+' loaded');
 const field=key=>columns[indices[key]].datafield;
 for(const key of ['serial','applicant','rrn','request_date'])if(!field(key))throw Error('Missing bound field: '+key);
 const statusColumn=columns[indices.mis];
 if(typeof statusColumn.cellsrenderer!=='function')throw Error('MIS font renderer unavailable; cannot infer completion');
 const rows=[];
 for(const record of records){
   if(!record)throw Error('Empty bound record');
   const text=key=>String(record[field(key)]??'').trim();
   if(!text('serial'))throw Error('Bound record is missing its file serial');
   const position=count(record.boundindex,'bound row index');
   const resolved=jq.jqxGrid('getrowdata',position);
   if(!resolved||String(resolved[field('serial')]??'').trim()!==text('serial')||String(resolved[field('rrn')]??'').trim()!==text('rrn'))
     throw Error('MIS renderer row identity mismatch');
   // Use the bank's actual read-only MIS renderer, including its inline green
   // font definition, so offscreen rows are not misclassified from raw flags.
   const holder=document.createElement('div');
   holder.innerHTML=statusColumn.cellsrenderer(position);
   const mis=holder.textContent.trim()||String(record.mis_report_receive_status??'').trim();
   const colors=[];const walker=document.createTreeWalker(holder,NodeFilter.SHOW_TEXT);let node;
   while((node=walker.nextNode()))if(node.textContent.trim()){
     let element=node.parentElement,color='';
     while(element&&element!==holder){if(element.style.color){color=element.style.color;break;}element=element.parentElement;}
     colors.push(color); // An unknown/class-only color is held, never assumed green.
   }
   rows.push({serial:text('serial'),applicant:text('applicant'),rrn:text('rrn'),request_date:text('request_date'),mis,colors});
 }
 return {rows,page,pages,total,page_size:pageSize,indices};
}"""


class BankPortal:
    def __init__(self, browser: Any, cfg: Config, journal: Journal):
        self.cfg, self.journal = cfg, journal
        self.context = browser.new_context(accept_downloads=True, service_workers="block", viewport={"width": 1700, "height": 1050})
        self.context.add_init_script("""window.__bankLoginAllowed=location.pathname==='/'||/login/i.test(location.pathname);
        document.addEventListener('click',e=>{if(e.target.closest('#btnSave')){e.preventDefault();e.stopImmediatePropagation();}},true);
        document.addEventListener('submit',e=>{if(!window.__bankLoginAllowed){e.preventDefault();e.stopImmediatePropagation();}},true);""")
        self.page = self.context.new_page()
        self.frame: Any = None
        self.serial_search_term: str | None = None
        self.read_posts: set[str] = set()
        self.upload_id: str | None = None
        self.upload_used = False
        self.guard_violation = False
        self.session_expired = False
        self.record_reads = True
        self.page.on("response", self.observe_session)
        self.page.on("request", self.observe_read)
        self.context.route("**/*", self.initial_guard)

    def observe_session(self, response: Any) -> None:
        if urlparse(response.url).hostname == urlparse(self.cfg.bank).hostname and response.status in {401, 403}:
            self.session_expired = True

    def initial_guard(self, route: Any) -> None:
        request = route.request
        parsed = urlparse(request.url)
        bank_host = urlparse(self.cfg.bank).hostname
        dangerous = re.search(r"(?:^|[/_-])(save|delete|remove|update)(?:$|[/_-])", parsed.path, re.I)
        unauthorized_upload = parsed.path == "/cpv-agency/report_upload" and self.upload_id is None
        if parsed.hostname == bank_host and request.method not in {"GET", "HEAD", "OPTIONS"} and (dangerous or unauthorized_upload):
            self.guard_violation = True
            route.abort("blockedbyclient")
            return
        route.fallback()

    def observe_read(self, request: Any) -> None:
        parsed = urlparse(request.url)
        if (self.record_reads and request.method == "POST" and parsed.hostname == urlparse(self.cfg.bank).hostname
                and parsed.path.startswith("/cpv-agency") and parsed.path != "/cpv-agency/report_upload"
                and not re.search(r"(?:^|[/_-])(save|delete|remove|update)(?:$|[/_-])", parsed.path, re.I)):
            self.read_posts.add(parsed.path)

    def login(self) -> None:
        self.page.goto(self.cfg.bank, wait_until="domcontentloaded", timeout=60000)
        body = self.page.locator("body").inner_text().lower()
        if any(term in body for term in ("request rejected", "access denied", "support id")):
            raise StopDay("Bank access rejected; inspect the displayed message/support ID on the approved network.")
        self.page.locator("input[type=text]").first.fill(self.cfg.bank_id)
        self.page.locator("input[type=password]").fill(self.cfg.bank_password)
        self.page.locator("input[type=submit],button[type=submit]").first.click()
        self.page.locator("#my_queue_btn").wait_for(timeout=90000)
        self.page.evaluate("window.__bankLoginAllowed=false")
        self.page.locator("#my_queue_btn").click()
        self.wait_grid()

    def wait_grid(self, page_number: int | None = None) -> dict:
        last = None
        stable = 0
        reason = "grid is still changing/loading"
        deadline = time.monotonic() + 65
        while time.monotonic() < deadline:
            try:
                current = self.page.evaluate(GRID_SNAPSHOT)
                signature = json.dumps(current, sort_keys=True)
                correct_page = page_number is None or current['page'] == page_number
                rendered = current['total'] == 0 or bool(current['rows'])
                ready = correct_page and rendered
                if not correct_page:
                    reason = f"displayed page {current['page']} differs from expected page {page_number}"
                elif not rendered:
                    reason = "bank reports records but has not rendered request rows"
                else:
                    reason = "grid is still changing/loading"
                if ready and signature == last:
                    stable += 1
                    if stable >= 3:
                        return current
                else:
                    stable = 0
                last = signature
            except Exception as error:
                stable = 0
                reason = str(error).splitlines()[0][:240] or type(error).__name__
            self.page.wait_for_timeout(450)
        raise StopDay('Bank grid did not settle: ' + reason + '. No work may proceed.')

    def goto_queue_page(self, number: int) -> None:
        self.page.evaluate("""n=>{
            const grid=document.querySelector('#jqxgrid')||document.querySelector('.jqx-grid');
            window.jQuery(grid).jqxGrid('gotopage',n);
        }""", number)

    def search_file_serial(self, term: str) -> dict:
        """Run a nonempty, explicitly requested serial lookup on My Q."""
        self.page.locator("#file_serial_no").fill(term)
        token = re.compile(rf"(?<![A-Za-z0-9]){re.escape(term)}(?![A-Za-z0-9])", re.I)

        def matches(response: Any) -> bool:
            request = response.request
            if (urlparse(response.url).hostname != urlparse(self.cfg.bank).hostname
                    or request.resource_type not in {"xhr", "fetch"} or request.method not in {"GET", "POST"}):
                return False
            payload = unquote_plus(request.url + " " + (request.post_data or ""))
            return "file_serial_no" in payload and token.search(payload) is not None

        try:
            with self.page.expect_response(matches, timeout=60000) as event:
                self.page.locator("#grid_search").click()
            if not event.value.ok or event.value.finished():
                raise StopDay("The targeted My Q search returned an error or incomplete response.")
        except StopDay:
            raise
        except Exception:
            raise StopDay("Could not verify the targeted My Q serial search. No request was opened.") from None
        return self.wait_grid(page_number=0)

    def find_requested_job(self, serial: str) -> Job:
        term = serial.split("-")[-1] if serial.count("-") == 1 else serial
        state = self.search_file_serial(term)
        if state["total"] != len(state["rows"]):
            raise StopDay("The targeted My Q search returned more than one page; supply the full file serial.")
        matches = [row for row in state["rows"] if matches_requested_serial(serial, row["serial"])]
        if len(matches) != 1:
            raise StopDay(f"Expected one exact match for {serial} in My Q, found {len(matches)}. No request was opened.")
        job = Job(**matches[0])
        if not job.applicant or not job.rrn:
            raise StopDay("The matched request is missing its applicant or request reference.")
        parse_date(job.request_date)
        self.serial_search_term = term
        self.queue_current_page = 1
        self.queue_total, self.queue_pages = state["total"], state["pages"]
        self.journal.log("TARGET", f"Unique My Q match: {job.serial}")
        return job

    def discover(self, can_continue: Any = None) -> Any:
        """Lazy My Q scan: finish this page's work before asking to open the next."""
        first = self.wait_grid()  # My Q loads its own grid; never submit the Search form.
        self.queue_total, self.queue_pages = first['total'], first['pages']
        self.queue_current_page = 1
        total, pages = self.queue_total, self.queue_pages
        evidence = {'queue': 'My Q', 'request_date_filter_applied': False, 'total': total,
                    'pages': pages, 'visited_pages': [], 'complete': False}
        path = self.journal.directory / 'discovery.json'
        atomic_json(path, evidence)
        if total == 0:
            if first['rows']:
                raise StopDay('Bank reports zero total but shows request rows; stop for review.')
            evidence['complete'] = True
            atomic_json(path, evidence)
            self.journal.log('DISCOVERY', 'No requests returned in My Q.')
            return iter(())
        if not isinstance(pages, int) or pages < 1:
            raise StopDay('Invalid queue page count.')
        if first['page'] != 0:
            self.goto_queue_page(0)

        def read_page(number: int) -> tuple[dict, list[Job]]:
            state = self.wait_grid(page_number=number)
            if state['total'] != total or state['pages'] != pages:
                raise StopDay('Queue totals changed while working. Stop and restart with checkpoints; do not risk missed/duplicate files.')
            jobs = [Job(**raw) for raw in state['rows']]
            for job in jobs:
                if not job.rrn or not job.applicant:
                    raise StopDay('Queue row has an invalid request identity.')
                try:
                    parse_date(job.request_date)  # Dates still help verify identity, not scope.
                except (HoldFile, ValueError):
                    raise StopDay('Queue row has an unreadable Request Date.') from None
            if len({job.key for job in jobs}) != len(jobs):
                raise StopDay('Duplicate requests on one queue page.')
            return state, jobs

        def iterator() -> Any:
            seen: set[str] = set()
            page_keys: list[list[str]] = []
            for number in range(pages):
                self.queue_current_page = number + 1
                _, jobs = read_page(number)
                keys = [job.key for job in jobs]
                if any(key in seen for key in keys):
                    raise StopDay('Repeated request on a later page; no further processing.')
                page_keys.append(keys)
                seen.update(keys)
                record = {'page': number + 1, 'jobs': [asdict(job) for job in jobs], 'work_finished': False}
                evidence['visited_pages'].append(record)
                atomic_json(path, evidence)
                before = {job.key: json.dumps(self.journal.get(job), sort_keys=True) for job in jobs}
                self.journal.log('PAGE_START', f'Page {number + 1}/{pages}: {len(jobs)} files. Next page will require your yes.')
                # The caller performs all inspection/preparation/uploads for each
                # yielded job before requesting another. No eager page scanning.
                for job in jobs:
                    yield job
                counts: dict[str, int] = {}
                for job in jobs:
                    current = self.journal.get(job)
                    status = current.get('status', 'NOT_PROCESSED')
                    if before[job.key] == json.dumps(current, sort_keys=True) and current:
                        status = 'SKIPPED_CHECKPOINT'
                    counts[status] = counts.get(status, 0) + 1
                record.update(work_finished=True, results=counts)
                atomic_json(path, evidence)
                self.journal.summary()
                self.journal.log('PAGE_DONE', f'Page {number + 1}/{pages} finished: ' + ', '.join(f'{status}={count}' for status, count in sorted(counts.items())))
                self.journal.log('PAGE_DONE', 'Held/skipped files are not claimed as successful uploads. City Bank Save was not clicked.')
                if number == pages - 1:
                    if len(seen) != total:
                        raise StopDay('Unique request count differs from bank total after the final page.')
                    evidence['complete'] = True
                    atomic_json(path, evidence)
                    return
                if can_continue is not None and not can_continue():
                    evidence.update(stop_reason='file_limit_reached', stopped_before_page=number + 2)
                    atomic_json(path, evidence)
                    self.journal.log('LIMIT', 'File limit reached; next page not opened.')
                    return
                answer = prompt(f'Page {number + 1} is finished. Go to page {number + 2}/{pages}? [yes/no; Enter=no; q=stop]')
                if answer.casefold() not in {'yes', 'y'}:
                    evidence.update(stop_reason='operator_declined_next_page', stopped_before_page=number + 2)
                    atomic_json(path, evidence)
                    self.journal.log('PAUSED', f'Stopped after page {number + 1}; next page was not opened.')
                    return
                # Recheck the previously visited queue order before advancing.
                self.close_ur()
                for previous in range(number + 1):
                    self.goto_queue_page(previous)
                    _, prior_jobs = read_page(previous)
                    if [job.key for job in prior_jobs] != page_keys[previous]:
                        raise StopDay('Queue order changed while working; stop before opening a new page.')
                self.goto_queue_page(number + 1)
        return iterator()

    def close_ur(self) -> None:
        if self.frame:
            # Dismiss the parent modal through its close icon, never its Save.
            self.page.keyboard.press("Escape")
            if self.page.locator("iframe[name=pmbwidget]").count():
                close = self.page.locator(".jqx-window-close-button:visible, .pmb-close:visible")
                if close.count():
                    close.first.click()
                else:
                    # A fresh queue navigation is read-only; it is not a form submission.
                    self.page.goto(self.cfg.bank + "/cpv-agency", wait_until="domcontentloaded")
                    self.page.locator("#my_queue_btn").wait_for(timeout=60000)
                    self.page.locator("#my_queue_btn").click()
                    page_number = self.queue_current_page - 1
                    if self.serial_search_term:
                        self.wait_grid()
                        self.search_file_serial(self.serial_search_term)
                    elif self.wait_grid()["page"] != page_number:
                        self.goto_queue_page(page_number)
                        self.wait_grid(page_number=page_number)
            self.frame = None

    def current_row(self, job: Job) -> Any:
        self.close_ur()
        page_number = self.queue_current_page - 1
        state = self.wait_grid(page_number=page_number)
        if state["total"] != self.queue_total or state["pages"] != self.queue_pages:
            raise StopDay("My Q totals changed while working; restart with the existing checkpoints.")
        matches = [(i, r) for i, r in enumerate(state["rows"]) if r["serial"] == job.serial and r["rrn"] == job.rrn]
        if len(matches) != 1:
            raise HoldFile("The exact bank serial/RRN is not uniquely present on the current My Q page.")
        offset, current = matches[0]
        if norm(current["applicant"]) != norm(job.applicant) or parse_date(current["request_date"]) != parse_date(job.request_date):
            raise HoldFile("Bank identity/request date changed.")
        decision = mis_decision(current["mis"], current["colors"])
        if decision != "ELIGIBLE":
            raise HoldFile(decision)
        indices = state["indices"]
        serial_cell = self.page.locator(f"[role=gridcell][columnindex='{indices['serial']}']").filter(has_text=re.compile(r"^" + re.escape(job.serial) + r"$"))
        rrn_cell = self.page.locator(f"[role=gridcell][columnindex='{indices['rrn']}']").filter(has_text=re.compile(r"^" + re.escape(job.rrn) + r"$"))
        row = self.page.locator("div[role=row]").filter(has=serial_cell).filter(has=rrn_cell)
        if not row.count():  # jqx recycles offscreen row elements.
            display_index = page_number * state["page_size"] + offset
            try:
                self.page.evaluate("""([page,index])=>{
                    const grid=document.querySelector('#jqxgrid')||document.querySelector('.jqx-grid');
                    const jq=window.jQuery(grid);
                    const currentPage=()=>Number(jq.jqxGrid('getpaginginformation').pagenum);
                    if(currentPage()!==page)throw Error('My Q page changed');
                    jq.jqxGrid('ensurerowvisible',index);
                    if(currentPage()!==page)throw Error('My Q page changed while revealing row');
                }""", [page_number, display_index])
            except Exception:
                raise HoldFile("Could not reveal the exact request on this My Q page; no row was opened.") from None
        expect(row).to_have_count(1)
        return row

    def open_fields(self, job: Job) -> list[dict]:
        row = self.current_row(job)
        action = row.locator("[onclick^='ur(']")
        expect(action).to_have_count(1)
        action.click()
        self.page.locator("iframe[name=pmbwidget]").wait_for(timeout=60000)
        self.frame = self.page.frame(name="pmbwidget")
        self.frame.locator("input[type=file]").first.wait_for(timeout=60000)
        text = self.frame.locator("body").inner_text()
        if job.serial not in text or norm(job.applicant) not in norm(text):
            raise HoldFile("UR applicant/file identity mismatch.")
        self.frame.locator("#btnSave").evaluate("el=>{el.style.pointerEvents='none';el.style.opacity='.4';el.setAttribute('aria-disabled','true');}")
        fields = self.frame.locator("input[type=file]").evaluate_all("""els=>els.map(el=>{
            const row=el.closest('tr'),td=el.closest('td');return {id:el.id,label:row.cells[0].innerText.trim(),
            existing:[...row.querySelectorAll('input[id^=agent_file_url_]')].some(e=>!!e.value)||
                [...td.querySelectorAll('a[href]')].some(e=>e.getClientRects().length)};
        })""")
        if not fields or any(not f["id"] for f in fields) or len({f["id"] for f in fields}) != len(fields):
            raise HoldFile("UR upload fields are missing or lack unique stable IDs.")
        for field in fields:
            identity = re.fullmatch(r"report_upload_(\d+)_\d+", field["id"])
            if not identity or identity.group(1) != "0":
                raise HoldFile("UR contains an unrecognized or additional-person destination. Stop to prevent mixing applicant/co-applicant documents.")
        if any(f["existing"] for f in fields):
            raise HoldFile("Existing Report document found; automatic replacement is prohibited.")
        return fields

    def install_upload_guard(self) -> None:
        self.record_reads = False
        bank_host = urlparse(self.cfg.bank).hostname
        def guard(route: Any) -> None:
            request = route.request
            parsed = urlparse(request.url)
            if request.method in {"GET", "HEAD", "OPTIONS"}:
                route.fallback()
                return
            if parsed.hostname == bank_host and parsed.path in self.read_posts and self.upload_id is None:
                route.fallback()
                return
            marker = (f'name="agent_report"\r\n\r\n{self.upload_id}\r\n').encode() if self.upload_id else b""
            if (request.method == "POST" and parsed.hostname == bank_host and parsed.path == "/cpv-agency/report_upload"
                    and marker and marker in (request.post_data_buffer or b"") and not self.upload_used):
                self.upload_used = True
                route.fallback()
                return
            self.guard_violation = True
            route.abort("blockedbyclient")
        self.context.route("**/*", guard)

    def upload(self, job: Job, items: list[dict], directory: Path) -> None:
        if self.guard_violation:
            raise StopDay("Unexpected bank write was blocked; reconcile before any upload.")
        if not items:
            raise HoldFile("No approved upload package.")
        payloads = []
        for item in items:
            path = Path(item['path'])
            try:
                with path.open('rb') as file:
                    data = file.read(LIMIT)
            except OSError:
                raise HoldFile('An approved final PDF could not be read; no upload attempted.') from None
            if not item.get('visual_reviewed') or len(data) >= LIMIT or hashlib.sha256(data).hexdigest() != item['sha256']:
                raise HoldFile('Final-file review, size or hash gate failed.')
            try:
                check_verify_pdf(data, item, item['source_file'], job.applicant)
            except HoldFile as error:
                raise HoldFile(f"Pre-upload PDF check failed for trip {item['trip_id']}: {error}") from None
            # Send the exact bytes that passed review and the package recheck, even if a path changes later.
            payloads.append({'name': path.name, 'mimeType': 'application/pdf', 'buffer': data})
        self.journal.log('PDF_PACKAGE_CHECK', f'{len(items)} reviewed PDFs rechecked for report page and saved attachments.')
        fields = self.open_fields(job)  # Recheck live identity, date, MIS and Report links.
        destinations = {f["id"]: f for f in fields}
        for item in items:
            if item["field_id"] not in destinations or destinations[item["field_id"]]["label"] != item["bank_label"]:
                raise HoldFile("Bank destination IDs/labels changed; mapping must be reviewed again.")
        if not confirm(f"Upload {len(items)} reviewed and revalidated PDFs for {job.serial}? This sends real files; BANK SAVE WILL NOT BE CLICKED."):
            raise HoldFile("Upload declined by the operator.")
        for item, payload in zip(items, payloads, strict=True):
            if self.guard_violation:
                raise StopDay("Unexpected bank write was blocked; stop before the next upload.")
            entry = {"field_id": item["field_id"], "label": item["bank_label"], "filename": Path(item["path"]).name,
                     "sha256": item["sha256"], "status": "ATTEMPT_STARTED"}
            record = self.journal.get(job)
            attempts = record.setdefault("uploads", [])
            attempts.append(entry)
            self.journal.update(job, uploads=attempts, status="UPLOADING", in_progress=True)
            self.upload_id, self.upload_used = item["field_id"], False
            try:
                with self.page.expect_response(lambda r: urlparse(r.url).path == "/cpv-agency/report_upload" and r.request.method == "POST", timeout=60000) as event:
                    self.frame.locator(f"[id={json.dumps(item['field_id'])}]").set_input_files(payload)
                response = event.value
                self.upload_id = None
                if response.status != 200:
                    raise HoldFile("Upload response is not successful; inspect bank before any retry.")
                data = response.json()
                if str(data.get("status")) != "1":
                    entry["status"] = "REJECTED"
                    raise HoldFile("Bank rejected the upload; no retry performed.")
                href = data.get("file_data", {}).get("CPV_REPORT_FILE_URL")
                link = self.frame.locator(f"[id={json.dumps('file_spn_' + item['field_id'])}]")
                link.wait_for(state="visible", timeout=15000)
                if not href or link.get_attribute("href") != href:
                    raise HoldFile("Visible uploaded link does not match the response.")
                if self.guard_violation:
                    raise StopDay("Unexpected bank write blocked during upload; reconcile before continuing.")
                entry["status"] = "ACCEPTED_VISIBLE_NO_BANK_SAVE"
                url = urljoin(self.cfg.bank, href)
                parsed = urlparse(url)
                allowed = parsed.hostname == urlparse(self.cfg.bank).hostname or (parsed.hostname or "").endswith(".citybankplc.com")
                entry["hash_verified"] = False
                if parsed.scheme == "https" and allowed:
                    # APIRequestContext does not obey browser routes: validate this GET origin explicitly.
                    returned = self.context.request.get(url, timeout=60000)
                    entry["hash_verified"] = returned.ok and hashlib.sha256(returned.body()).hexdigest() == item["sha256"]
                if entry["hash_verified"]:
                    entry["status"] = "HASH_VERIFIED_NO_BANK_SAVE"
                self.journal.update(job, uploads=attempts)
                self.journal.log("UPLOAD", f"{job.serial}: {item['bank_label']} accepted; hash verified={entry['hash_verified']}")
            except Exception:
                self.upload_id = None
                self.journal.update(job, uploads=attempts, status="UNKNOWN_UPLOAD", in_progress=False,
                                    reason="Inspect bank and evidence; automatic retry is prohibited.")
                raise
        verified = all(entry.get("hash_verified") for entry in attempts)
        self.frame.locator("body").screenshot(path=str(directory / "bank_uploaded_NO_SAVE.png"))
        self.journal.update(job, status="UPLOADED_NO_BANK_SAVE" if verified else "UPLOADED_UNVERIFIED_NO_BANK_SAVE", in_progress=False)


# Source downloads must use persisted selections. No raw-image substitution.
def source_state_candidate(value: Any, file_no: str, trip_ids: set[str]) -> dict | None:
    if isinstance(value, dict):
        trips = value.get("trips")
        if isinstance(trips, list) and value.get("id") is not None:
            ids = {str(t.get("id")) for t in trips if isinstance(t, dict)}
            file_value = value.get("file_no") or value.get("file_number")
            if trip_ids and trip_ids.issubset(ids) and (not file_value or str(file_value) == file_no):
                return value
        for child in value.values():
            found = source_state_candidate(child, file_no, trip_ids)
            if found:
                return found
    elif isinstance(value, list):
        for child in value:
            found = source_state_candidate(child, file_no, trip_ids)
            if found:
                return found
    return None


def source_text(value: Any) -> str:
    if value is None or value == "null":
        return ""
    return re.sub(r"<br\s*/?>", "\n", str(value).replace("\r\n", "\n"), flags=re.I)


def protected_bank(account: Any) -> Any:
    if not account:
        return None
    if not isinstance(account, dict):
        return account
    keys = ("id", "bank_name", "account_number", "account_title", "branch_name", "designation", "officer_phone", "officer_telephone", "task_id")
    return {key: account.get(key) for key in keys}


def protected_save_difference(payload: dict, expected: dict) -> str | None:
    allowed = {'answers', 'trip_id', 'remarks', 'external_remarks', 'internal_remarks', 'application_id',
               'bank_accounts', 'is_verified', 'attachment_ids', '_token'}
    if set(payload) - allowed:
        return 'unexpected outcome fields'
    account = payload.get('bank_accounts')
    if isinstance(account, dict) and set(account) - set(expected.get('bank_accounts') or {}):
        return 'unexpected bank-account fields'
    for key in ('answers', 'remarks', 'external_remarks', 'internal_remarks', 'is_verified', 'bank_accounts'):
        value = payload.get(key)
        if key.endswith('remarks'):
            value = source_text(value)
        elif key == 'bank_accounts':
            sent = value
            value = protected_bank(value)
            # Verify's own Save omits the trip link; treat only an absent task_id as unchanged.
            if isinstance(value, dict) and 'task_id' not in sent and isinstance(expected[key], dict):
                value['task_id'] = expected[key].get('task_id')
        if value != expected[key]:
            if isinstance(value, dict) and isinstance(expected[key], dict):
                return f'protected field did not match: {key} ({"; ".join(semantic_difference(expected[key], value))})'
            return f'protected field did not match: {key}'
    return None


def selection_save_difference(payload: Any, expected: dict) -> str | None:
    if isinstance(payload, dict) and set(payload) == {'payload'}:
        payload = payload['payload']
    if not isinstance(payload, dict):
        return 'Save request data could not be read safely'
    if expected['used']:
        return 'repeated Save request'
    if str(payload.get('trip_id')) != expected['trip']:
        return 'request trip did not match the intended trip'
    if str(payload.get('application_id')) != expected['application']:
        return 'request report did not match the intended report'
    ids = payload.get('attachment_ids')
    desired = expected['ids']
    if not isinstance(ids, list):
        return f'request did not contain an attachment list; expected {len(desired)} checked cards'
    submitted = set(map(str, ids))
    prior_other = expected.get('other_selected_ids', set())
    # Verify can preserve the entire previously saved selection for other
    # applicant trips. Permit that unchanged set, but no partial set or new IDs.
    if len(ids) != len(submitted) or submitted not in (desired, desired | prior_other):
        extra = submitted - desired
        retained = extra & prior_other
        return ('request attachment selection did not match the checked cards: '
                f'checked {len(desired)}, request entries {len(ids)}, missing {len(desired - submitted)}, '
                f'extra {len(extra)} ({len(retained)} of {len(prior_other)} already saved on other trips), '
                f'duplicates {len(ids) - len(submitted)}')
    return protected_save_difference(payload, expected['protected'])


def verification_value(value: Any) -> int:
    if value not in (0, 1, False, True, "0", "1"):
        raise HoldFile("Verify verification state is not explicit binary metadata; refuse a Save that could change its meaning.")
    return int(value)


def semantic_trip(trip: dict) -> dict:
    """Compare substantive server values, not timestamps/selected attachments."""
    questions = trip.get("question_answers", {})
    if isinstance(questions, dict):
        answers = {str(k): (v.get("answers") or {}) for k, v in questions.items() if isinstance(v, dict)}
    else:
        answers = questions
    return {"answers": answers, "remarks": source_text(trip.get("remarks")), "is_verified": verification_value(trip.get("is_verified")),
            "status": trip.get("status"), "bank_account": protected_bank(trip.get("bank_account")),
            "concern": trip.get("concern"), "type": trip.get("type")}


BANK_BRANCH_CONFLICT = ("The trip's Branch Name answer differs from its bank-account branch; Verify Save would overwrite "
                        "the bank branch. Reconcile it in Verify first; no Save was sent.")


def bank_branch_conflict(trip: dict) -> bool:
    """Verify's Save copies the trip's Branch Name answer into its bank account; true when that would change the branch."""
    answer = ((trip.get("question_answers") or {}).get("branch_name") or {}).get("answers", {}).get("branch_name")
    account = trip.get("bank_account")
    return isinstance(account, dict) and answer is not None and answer != account.get("branch_name")


def change_kind(old: Any, new: Any) -> str:
    if type(old) is not type(new):
        return f"type {type(old).__name__}->{type(new).__name__}"
    if isinstance(old, str):
        if old.split() == new.split():
            return "whitespace-only"
        if old.casefold() == new.casefold():
            return "case-only"
        return f"text changed, length {len(old)}->{len(new)}"
    if isinstance(old, list):
        return f"list changed, length {len(old)}->{len(new)}"
    return "value changed"


def semantic_difference(before: dict, after: dict, prefix: str = "") -> list[str]:
    """Name each differing key path and the kind of change; never the values (they hold report data)."""
    changes = []
    for key in sorted(set(before) | set(after), key=str):
        path = f"{prefix}{key}"
        if key not in after:
            changes.append(f"{path}: removed")
        elif key not in before:
            changes.append(f"{path}: added")
        elif isinstance(before[key], dict) and isinstance(after[key], dict):
            changes += semantic_difference(before[key], after[key], path + ".")
        elif before[key] != after[key]:
            changes.append(f"{path}: {change_kind(before[key], after[key])}")
    return changes


FormSnapshot = dict[tuple[str, str, str, str], list[str | bool | list[str] | None]]


def form_snapshot(modal: Any) -> FormSnapshot | None:
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    try:
        fields = modal.evaluate("""el=>{
          const loading = '[aria-busy="true"],.ant-spin-spinning';
          if (el.matches(loading) || [...el.querySelectorAll(loading)].some(e =>
              e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden')) return [];
          return [...el.querySelectorAll('input:not([type=checkbox]),textarea,select,[role=switch]')].map(e=>{
            const type = e.getAttribute('role') === 'switch' ? 'switch' : e.type;
            // Verify names/ids controls question-answerRowId[_part]; Save re-creates answer rows, so drop the row ID.
            const stable = value => (value || '').replace(/-\\d+(?=_|$)/, '');
            const name = stable(e.getAttribute('name'));
            const label = (e.getAttribute('aria-label') || [...(e.labels || [])]
              .map(l => l.textContent).join(' ')).trim().replace(/\\s+/g, ' ');
            const id = /^(:r[\\da-z]+:|_r_[\\da-z]+_)$/i.test(e.id) ? '' : stable(e.id);
            const key = [type, name ? 'name' : label ? 'label' : id ? 'id' : 'anonymous',
              name || label || id, type === 'radio' ? e.value : ''];
            const value = type === 'switch' ? (e.getAttribute('aria-checked') ?? e.checked ?? null)
              : type === 'radio' ? e.checked
              : e.multiple && e.tagName === 'SELECT' ? [...e.selectedOptions].map(o => o.value).sort()
              : e.value;
            return [key, value];
          });
        }""", timeout=1000)
    except PlaywrightTimeoutError:
        return None
    if not fields:
        return None
    snapshot: FormSnapshot = {}
    for key, value in fields:
        # When controls cannot be distinguished, preserve their relative order rather
        # than treating a swap between them as harmless.
        snapshot.setdefault(tuple(key), []).append(value)
    return snapshot


def form_snapshot_difference(before: FormSnapshot, after: FormSnapshot | None) -> str:
    if after is None:
        return 'The trip form was not ready.'
    # Identities (including labels) and values can contain report data. Log only
    # the control type, its group number, and the kind of difference.
    for index, (key, values) in enumerate(before.items(), 1):
        current = after.get(key)
        position = f'Protected control group #{index} ({key[0]})'
        if current is None:
            return f'{position} was missing.'
        if len(current) != len(values):
            return f'{position} had a different number of controls.'
        for occurrence, (old, new) in enumerate(zip(values, current), 1):
            if old != new:
                return f'{position}, control #{occurrence}, had a different value.'
    for index, key in enumerate(after, 1):
        if key not in before:
            return f'Unexpected protected control group #{index} ({key[0]}).'
    return 'The trip form did not stay stable long enough to verify.'


def ocr_normalize(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold()
    return " ".join(re.sub(r"[^\w\sঀ-৿]", " ", value).split())


def classify_document(text: str, quality: float) -> dict:
    """Conservative local rules, not a calibrated AI probability. Conflicts hold."""
    body = ocr_normalize(text)
    heading_lines = [ocr_normalize(line) for line in text.splitlines()[:20]]
    heading = " ".join(heading_lines)[:1200]
    title_lines = heading_lines + [f"{a} {b}".strip() for a, b in zip(heading_lines, heading_lines[1:])]
    scores = {kind: 0 for kind in ("declaration", "salary", "payslip", "authorization", "statement", "loi")}
    evidence = {kind: [] for kind in scores}
    title_hits: set[str] = set()
    explicit_titles: set[str] = set()

    def add(kind: str, pattern: str, points: int, title=False) -> None:
        if re.search(pattern, heading if title else body, re.I):
            scores[kind] += points
            evidence[kind].append(pattern)
            if title:
                title_hits.add(kind)
                if kind in {'payslip', 'salary', 'loi', 'declaration'} and any(
                    re.fullmatch(rf'(?:{pattern})(?: original| (?:for|month|period) .+)?', line, re.I) for line in title_lines
                ):
                    explicit_titles.add(kind)
    add("payslip", r"\bpay\s*slip\b|\bsalary slip\b|\bpayroll statement\b|\bpay statement\b|বেতন স্লিপ|বেতনের বিবরণী", 8, True)
    for pattern in (r"\bgross (?:pay|salary)\b", r"\bnet (?:pay|salary)\b", r"\bdeductions?\b", r"\bearnings\b", r"\bpay (?:period|month)\b", r"\bbasic (?:pay|salary)\b", r"মোট বেতন", r"নিট বেতন", r"কর্তন", r"মূল বেতন"):
        add("payslip", pattern, 2)
    add("salary", r"\bsalary certi\s*ficat(?:e|ion)\b|\bcertificate of salary\b|বেতন সনদ|বেতনের সনদ", 8, True)
    add("salary", r"\bthis is to certify\b|\bcertify that\b|প্রত্যয়ন", 3)
    add("salary", r"\bmonthly salary\b|\bgross salary\b|\bsalary of\b|\bemployed\b|\bworking as\b|মাসিক বেতন", 2)
    if "salary" in title_hits:
        add("salary", r"\b(?:employee (?:id|no|number)|designation|date of joining|job title|employment period)\b|পদবী|যোগদানের তারিখ", 2)
        add("salary", r"\b(?:(?:basic|net|total|gross monthly) salary|salary (?:breakdown|structure)|remuneration)\b|বেতন কাঠামো", 2)
    add("loi", r"\bletter of introduction\b", 8, True)
    if "loi" in title_hits:
        add("loi", r"\b(?:hereby|pleased to|would like to|wish to) introduce\b", 3)
        add("loi", r"\b(?:employee|employed|employment|working as)\b", 2)
    add("declaration", r"\b(?:self|income|self income) declaration\b|\bdeclaration of my income\b|\bdeclaration of (?:my )?(?:personal|other|self)(?: [a-z]+){0,3} income\b|আয়ের ঘোষণা|আয় ঘোষণা|আয় ঘোষণা|স্বঘোষণা", 8, True)
    add("declaration", r"\bi (?:hereby )?declare\b|\bmy (?:monthly |personal |other )?income\b|আমি ঘোষণা|আমার আয়|আমার আয়", 4)
    add("declaration", r"\bmonthly income\b|\bpersonal income\b|\bother income\b|মাসিক আয়|মাসিক আয়", 2)
    add("authorization", r"\bauthori[sz]ation letter\b|\bletter of authority\b|\bwithdraw(?:al)? letter\b|\bstatement withdrawal\b|ক্ষমতাপত্র|অনুমতিপত্র", 8, True)
    add("authorization", r"\bauthori[sz]e\b.{0,100}\b(?:collect|obtain|withdraw|statement)\b|\bpermission\b.{0,80}\b(?:collect|obtain|statement)\b|সংগ্রহ(?: করার|ের)? অনুমতি", 5)
    add("authorization", r"\bbank statement\b|\baccount statement\b|ব্যাংক বিবরণী|ব্যাংক স্টেটমেন্ট", 2)
    add("statement", r"\bbank statement\b|\baccount statement\b|\bstatement of account\b|\btransaction statement\b|হিসাব বিবরণী|ব্যাংক স্টেটমেন্ট", 8, True)
    for pattern in (r"\bopening balance\b", r"\bclosing balance\b", r"\bdebit\b", r"\bcredit\b", r"\btransaction date\b", r"\bdeposit\b", r"প্রারম্ভিক স্থিতি", r"সমাপনী স্থিতি", r"ডেবিট", r"ক্রেডিট", r"জমা"):
        add("statement", pattern, 2)
    ranked = sorted(scores, key=lambda kind: scores[kind], reverse=True)
    winner, second = ranked[:2]
    reason = 'weak, low-quality or conflicting content'
    if quality >= 60 and len(explicit_titles) == 1:
        winner = next(iter(explicit_titles))
        reason = 'explicit document heading'
    elif quality >= 60 and not explicit_titles and scores[winner] >= 10 and scores[winner] - scores[second] >= 4:
        reason = 'unique content evidence'
    else:
        winner = 'unknown'
    return {"family": winner, "scores": scores, "word_confidence": round(quality, 1),
            "evidence": evidence.get(winner, []), "reason": reason}


def ocr_phrase_present(value: str, normalized_text: str) -> bool:
    # Allow OCR to split or join words, not to omit or replace any letters.
    letters = "".join(ocr_normalize(value).split())
    if len(letters) < 5:
        return False
    pattern = r"\s*".join(map(re.escape, letters))
    return re.search(rf"(?<![\wঀ-৿]){pattern}(?![\wঀ-৿])", normalized_text) is not None


def decide_ocr_readings(readings: list[tuple[str, float, list[str]]], *,
                        account: str = "", bank_name: str = "") -> tuple[dict, str]:
    """Identify document content. Applicant ownership comes from the matched Verify report/trip."""
    expected_account = re.sub(r"\D", "", account)
    bank_key = ' '.join(word for word in norm(bank_name).split() if word not in {'plc', 'limited', 'ltd'})
    assessments = []
    for text, quality, methods in readings:
        decision = classify_document(text, quality)
        numbers = {re.sub(r"\D", "", value) for value in re.findall(r"\d[\d \-]{6,}\d", text)} if expected_account else set()
        account_matches = not expected_account or (quality >= 60 and expected_account in numbers)
        bank_matches = not bank_name or (quality >= 60 and ocr_phrase_present(bank_key, ocr_normalize(text)))
        decision.update(bank_context_matches=account_matches and bank_matches, methods=methods)
        assessments.append((decision, text))

    typed = [(d, text) for d, text in assessments if d['family'] != 'unknown']
    bank_context_matches = any(d['bank_context_matches'] for d, _ in assessments)
    families = {d['family'] for d, _ in typed}
    best, text = max(typed or assessments, key=lambda entry: entry[0]['word_confidence'])
    result = dict(best)
    result['content_family'] = next(iter(families)) if len(families) == 1 else 'unknown'
    if len(families) > 1:
        result.update(family='unknown', reason='conflicting document types across OCR readings')
    elif families and not bank_context_matches:
        result.update(family='unknown', reason='required bank or account details not readable in the document')
    result['bank_context_matches'] = bank_context_matches
    result['ocr_passes'] = [d for d, _ in assessments]
    return result, text


class LocalOCR:
    """Tesseract runs locally; document contents are never sent to an OCR API."""
    def __init__(self, cfg: Config, journal: Journal):
        self.cfg, self.journal = cfg, journal
        binary = shutil.which(cfg.tesseract_cmd)
        if not binary:
            raise StopDay("Local OCR requires Tesseract. Install Tesseract plus English/Bengali language data, or set TESSERACT_CMD to its executable path. No OCR files were sent externally.")
        self.binary = binary
        languages = cfg.ocr_languages.split("+")
        if not languages or any(not re.fullmatch(r"[A-Za-z0-9_]+", name) for name in languages):
            raise StopDay("OCR_LANGUAGES must contain installed language codes, for example eng+ben.")
        try:
            check = subprocess.run([self.binary, "--list-langs"], capture_output=True, text=True,
                                   encoding="utf-8", errors="replace", timeout=15, cwd=str(ROOT))
        except (OSError, subprocess.SubprocessError):
            raise StopDay("Tesseract language inspection failed. Check the local installation.") from None
        available = {line.strip() for line in check.stdout.splitlines() if re.fullmatch(r"[A-Za-z0-9_]+", line.strip())}
        if check.returncode or not set(languages).issubset(available):
            raise StopDay("Requested OCR languages are missing. Install their traineddata files; English=eng, Bengali=ben. Do not silently substitute a different language.")
        self.cache: dict[tuple, dict] = {}

    def allowed_asset(self, value: str) -> bool:
        parsed = urlparse(value)
        host = (parsed.hostname or "").lower()
        source = (urlparse(self.cfg.verify).hostname or "").lower()
        if parsed.scheme != "https" or parsed.username or parsed.password or not host:
            return False
        if host == urlparse(self.cfg.bank).hostname or host == "citybankplc.com" or host.endswith(".citybankplc.com"):
            return False
        return (host in {source, "api." + source} or host.endswith(".bmapsbd.com")
                or host.endswith(".barikoimaps.dev") or host.endswith(".barikoimaps.com")
                or (host.startswith("barikoi-verify.") and host.endswith(".amazonaws.com")))

    def read_document(self, document: Any, folder: Path, attachment_id: Any, profile: str,
                      language: str, psm: int, dpi: int, use_native: bool, deadline: float) -> tuple[str, float, list[str]]:
        texts, weights, methods = [], [], []
        for number, page in enumerate(document, 1):
            if use_native:
                native = page.get_text(sort=True).strip()
                if len(ocr_normalize(native).split()) >= 20 and native.count('�') < 3:
                    texts.append(native)
                    weights.append((100., len(native)))
                    methods.append('native_pdf_text')
                    continue
            if time.monotonic() >= deadline:
                raise HoldFile('Local OCR time limit reached.')
            scale = min(dpi / 72, math.sqrt(8_000_000 / max(1, page.rect.get_area())))
            image = folder / f'{profile}_page_{number}.png'
            page.get_pixmap(matrix=pdf.Matrix(scale, scale), colorspace=pdf.csGRAY, alpha=False).save(image)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise HoldFile('Local OCR time limit reached.')
            self.journal.log('OCR', f'attachment {attachment_id} page {number}/{len(document)} ({profile}, local only)')
            try:
                result = subprocess.run([self.binary, str(image), 'stdout', '-l', language, '--psm', str(psm), 'tsv'],
                                        capture_output=True, text=True, encoding='utf-8', errors='replace',
                                        timeout=min(60, remaining), cwd=str(ROOT))
            except (OSError, subprocess.SubprocessError):
                raise HoldFile('Local OCR failed or timed out.') from None
            if result.returncode:
                raise HoldFile('Tesseract could not read a source document.')
            lines: dict[tuple, list[str]] = {}
            for word in csv.DictReader(io.StringIO(result.stdout), delimiter='\t', quoting=csv.QUOTE_NONE):
                value = (word.get('text') or '').strip()
                try:
                    confidence = float(word.get('conf', '-1'))
                except ValueError:
                    continue
                if not value or not 0 <= confidence <= 100:
                    continue
                line = tuple(word.get(k, '') for k in ('page_num', 'block_num', 'par_num', 'line_num'))
                lines.setdefault(line, []).append(value)
                weights.append((confidence, len(value)))
            texts.append('\n'.join(' '.join(words) for words in lines.values()))
            methods.append(profile)
        quality = sum(value * weight for value, weight in weights) / max(1, sum(weight for _, weight in weights))
        return '\n\n'.join(texts), quality, methods

    def fetch_asset(self, context: Any, url: str) -> bytes:
        for _ in range(3):
            if not self.allowed_asset(url):
                raise HoldFile("Attachment OCR URL is not an approved source asset origin; mapping held.")
            response = context.request.get(url, timeout=60000, max_redirects=0)
            if response.status in {301, 302, 303, 307, 308}:
                location = response.headers.get("location")
                if not location:
                    raise HoldFile("Source asset redirect has no destination.")
                url = urljoin(url, location)
                response.dispose()
                continue
            if response.status in {401, 403}:
                response.dispose()
                raise StopDay("Source document access was denied; refresh source access before further OCR, do not retry automatically.")
            if not response.ok:
                response.dispose()
                raise HoldFile("Source document could not be retrieved for automatic mapping.")
            content = response.body()
            response.dispose()
            break
        else:
            raise HoldFile("Source document has too many redirects.")
        if not content or len(content) > 25_000_000:
            raise HoldFile("Source asset is empty or exceeds the local OCR size limit.")
        return content

    def read(self, context: Any, url: str, directory: Path, key: tuple, *, account: str = "", bank_name: str = "") -> dict:
        cache_key = (*key, account, bank_name)
        if cache_key in self.cache:
            return self.cache[cache_key]
        content = self.fetch_asset(context, url)
        folder = Path(tempfile.mkdtemp(prefix="ocr_", dir=directory / "downloads"))
        (folder / "original_asset").write_bytes(content)
        languages = self.cfg.ocr_languages
        profiles = [('auto', languages, 3, 210, True), ('sparse', languages, 11, 265, False)]
        if 'eng' in languages.split('+'):
            profiles.append(('english_block', 'eng', 6, 265, False))
        readings = []
        failed_profiles = []
        deadline = time.monotonic() + 180
        try:
            document = pdf.open(stream=content)
        except (pdf.FileDataError, ValueError):
            raise HoldFile('Verify attachment is not a readable PDF or image.') from None
        with document:
            if document.needs_pass or not 1 <= len(document) <= 8:
                raise HoldFile("Protected/empty document or more than eight OCR pages; automatic mapping held.")
            for profile, language, psm, dpi, use_native in profiles:
                try:
                    reading = self.read_document(document, folder, key[-1], profile, language, psm, dpi, use_native, deadline)
                except HoldFile as error:
                    failed_profiles.append({'profile': profile, 'reason': str(error)})
                    continue
                readings.append(reading)
                if profile == 'auto' and decide_ocr_readings(readings, account=account, bank_name=bank_name)[0]['family'] != 'unknown':
                    break  # A good initial reading does not need extra scans.
        if not readings:
            raise HoldFile("All local OCR reading modes failed; no attachment was selected.")
        decision, text = decide_ocr_readings(readings, account=account, bank_name=bank_name)
        decision.update(evidence_directory=str(folder), asset_sha256=hashlib.sha256(content).hexdigest(),
                        failed_ocr_profiles=failed_profiles)
        # Financial text stays in the private run directory; never print it.
        (folder / "recognized_text.txt").write_text(text, encoding="utf-8")
        atomic_json(folder / "classification.json", decision)
        self.cache[cache_key] = decision
        return decision


def ocr_asset_url(metadata: dict, card: Any = None) -> str | None:
    url = metadata.get('url') or metadata.get('file_url')
    if not url and card is not None and card.locator('img').count() == 1:
        url = card.locator('img').get_attribute('src')
    return url if isinstance(url, str) and url else None


def applicant_trip(concern: str) -> bool:
    text = norm(concern)
    if text.startswith('applicant s '):
        return re.match(r'^applicant s (?:co ?applicant|joint applicant|guarantor|spouse)\b', text) is None
    return bool(re.match(r'^applicant (?:office|business|house|residence|residential|bank)\b', text))


class VerifyPortal:
    def __init__(self, browser: Any, cfg: Config, journal: Journal, ocr: LocalOCR | None = None):
        self.cfg, self.journal, self.ocr = cfg, journal, ocr
        self.context = browser.new_context(accept_downloads=True, service_workers="block", viewport={"width": 1700, "height": 1050})
        self.context.add_init_script("""window.__selectionSaveAllowed=false;
        document.addEventListener('click',e=>{const b=e.target.closest('button');if(b&&b.textContent.trim()==='Save'&&!window.__selectionSaveAllowed){e.preventDefault();e.stopImmediatePropagation();}},true);""")
        self.page = self.context.new_page()
        self.modal: Any = None
        self.file_no = ""
        self.expected_trips: set[str] = set()
        self.server: dict | None = None
        self.server_version = 0
        self.authorizing = True
        self.save_expectation: dict | None = None
        self.guard_violation = False
        self.broadcast_auth_blocked = False
        self.session_expired = False
        self.page.on("response", self.observe_response)
        self.context.route("**/*", self.guard)

    def api_host(self, host: str | None) -> bool:
        origin = urlparse(self.cfg.verify).hostname
        return host in {origin, "api." + str(origin)}

    def is_selection_save_request(self, request: Any, application_id: str) -> bool:
        parsed = urlparse(request.url)
        return (request.method == 'POST' and parsed.scheme == 'https' and self.api_host(parsed.hostname)
                and parsed.path == f'/api/v2/applications/{application_id}/outcome' and not parsed.query)

    def guard(self, route: Any) -> None:
        request = route.request
        parsed = urlparse(request.url)
        if parsed.hostname == urlparse(self.cfg.bank).hostname or (parsed.hostname or "").endswith(".citybankplc.com"):
            route.abort("blockedbyclient")
            return
        if request.method in {"GET", "HEAD", "OPTIONS"}:
            route.fallback()
            return
        if self.authorizing and self.api_host(parsed.hostname):
            route.fallback()
            return
        # Verify subscribes to live updates through this channel-auth endpoint.
        # The runner doesn't subscribe: drop the exact request, never forward it.
        if (request.method == 'POST' and parsed.scheme == 'https' and self.api_host(parsed.hostname)
                and parsed.path == '/api/broadcasting/auth'):
            route.abort('blockedbyclient')
            if not self.broadcast_auth_blocked:
                self.broadcast_auth_blocked = True
                self.journal.log('VERIFY_BACKGROUND', 'Blocked Verify channel auth; continuing without live updates.')
            return
        expected = self.save_expectation
        mismatch = None
        if expected and not self.guard_violation and self.is_selection_save_request(request, expected['application']):
            try:
                mismatch = selection_save_difference(request.post_data_json, expected)
            except Exception:
                mismatch = 'Save request data could not be read safely'
            if mismatch is None:
                expected['used'] = True
                route.fallback()
                return
        # Block unapproved writes. Log only the first unexpected Verify request,
        # without the query, headers, body, or ID-like path segments.
        first_violation = self.api_host(parsed.hostname) and not self.guard_violation
        if first_violation:
            self.guard_violation = True
        route.abort("blockedbyclient")
        if first_violation:
            path = '/'.join(part if not part or re.fullmatch(r'[A-Za-z_-]{1,28}|v[0-9]{1,2}', part) else '<redacted>'
                            for part in parsed.path.split('/'))
            phase = 'during selection Save' if self.save_expectation else 'outside selection Save'
            self.journal.log('VERIFY_GUARD', f'Blocked {request.method} {path or "/"} ({phase}).')
            if mismatch:
                self.journal.log('VERIFY_SAVE_BLOCK_REASON', mismatch)

    def observe_response(self, response: Any) -> None:
        if not self.authorizing and self.api_host(urlparse(response.url).hostname) and response.status in {401, 403}:
            self.session_expired = True
        if not self.file_no or not self.expected_trips or response.request.method != "GET" or not self.api_host(urlparse(response.url).hostname):
            return
        if "json" not in response.headers.get("content-type", ""):
            return
        try:
            state = source_state_candidate(response.json(), self.file_no, self.expected_trips)
            if state:
                self.server = state
                self.server_version += 1
        except Exception:
            pass

    def login(self) -> None:
        self.page.goto(self.cfg.verify + "/login", wait_until="domcontentloaded", timeout=60000)
        self.page.get_by_role("button", name="Login", exact=True).wait_for(timeout=60000)
        self.page.wait_for_timeout(2000)  # React event hydration, not merely visible markup.
        email = self.page.locator("input[type=text]").first
        email.fill("")
        email.press_sequentially(self.cfg.verify_email, delay=25)
        email.press("Tab")
        self.page.locator("input[type=password]").fill(self.cfg.verify_password)
        self.page.locator("button[type=submit]").click()
        self.page.wait_for_url("**/dashboard", wait_until="domcontentloaded", timeout=60000)
        self.authorizing = False
        self.page.goto(self.cfg.verify + "/reports", wait_until="domcontentloaded", timeout=60000)
        self.page.locator("input[placeholder*='Search files' i]").wait_for(timeout=60000)

    def search(self, query: str) -> list[dict]:
        self.page.locator("input[placeholder*='Search files' i]").fill(query)
        # Require a real search response when possible; do not infer identity from an old table.
        def relevant(response: Any) -> bool:
            request = response.request
            if not self.api_host(urlparse(response.url).hostname) or request.resource_type not in {"xhr", "fetch"}:
                return False
            payload = unquote_plus(request.url) + " " + (request.post_data or "")
            return query.casefold() in payload.casefold()
        with self.page.expect_response(relevant, timeout=60000) as event:
            self.page.get_by_role("button", name="Search", exact=True).click()
        if not event.value.ok:
            raise HoldFile("Verify search returned an error; do not select an old result.")
        if event.value.finished():
            raise HoldFile("Verify search response was incomplete; no old result may be used.")
        self.page.wait_for_timeout(650)
        return self.page.locator("table tr").evaluate_all("""rows=>rows.flatMap(row=>{
            const c=[...row.querySelectorAll(':scope>td')],t=i=>c[i]?.innerText.trim()||'';
            if(c.length<10||!t(2))return[];
            return [{applicant:t(1),file:t(2),organization:t(5),status:t(3),trips:t(6).match(/\\d+/g)||[],start:t(7),end:t(9)}];
        })""")

    def open_report(self, job: Job) -> list[dict]:
        if self.modal and self.modal.count() and self.modal.is_visible():
            self.modal.locator(".ant-modal-close").click()
        self.file_no, self.server = "", None
        self.journal.log('VERIFY_REPORT', 'Searching for the matching Verify report.')
        records = self.search(job.suffix)
        records = [r for r in records if r["file"].split("-")[-1] == job.suffix and norm(r["applicant"]) == norm(job.applicant) and "city bank" in norm(r["organization"])]
        if not records:
            records = self.search(job.applicant)
            records = [r for r in records if r["file"].split("-")[-1] == job.suffix and norm(r["applicant"]) == norm(job.applicant) and "city bank" in norm(r["organization"])]
        if not records:
            raise HoldFile("No matching Verify applicant/file/organization.")
        chosen = records[0]
        if len(records) > 1:
            same_request_day = []
            for record in records:
                try:
                    if parse_date(record['start']) == parse_date(job.request_date):
                        same_request_day.append(record)
                except (HoldFile, ValueError):
                    pass
            if len(same_request_day) != 1:
                raise HoldFile('Multiple source report versions without a unique request-date match; held automatically, not guessed.')
            chosen = same_request_day[0]
        status = (chosen.get("status") or "").strip()
        if status.casefold() != "finished":
            raise VerifyNotFinished(status)
        if not chosen["trips"]:
            raise HoldFile("Source report has no trip IDs.")
        self.file_no = chosen["file"]
        self.expected_trips = set(chosen["trips"])
        self.journal.log('VERIFY_REPORT', 'Matched a Finished Verify report; opening its trip dialog.')
        row = self.page.locator("table tr").filter(has=self.page.get_by_text(self.file_no, exact=True)).filter(
            has=self.page.get_by_text(chosen["trips"][0], exact=True))
        expect(row).to_have_count(1)
        row.locator("button:has(svg[data-icon='file-text'])").click()
        self.modal = self.page.get_by_role("dialog")
        self.modal.wait_for(timeout=60000)
        expect(self.modal).to_contain_text(self.file_no)
        self.page.wait_for_timeout(1000)
        trip_labels = self.modal.get_by_text(re.compile(r"^Trip \d+$")).all_text_contents()
        ids = [text.strip().removeprefix('Trip ') for text in trip_labels]
        if not ids or len(ids) != len(set(ids)) or set(ids) != self.expected_trips:
            raise HoldFile("Source sidebar trip IDs differ from the chosen report; the complete trip list could not be verified.")
        self.journal.log('VERIFY_REPORT', f'Confirmed the report dialog and its {len(ids)} sidebar trip(s).')
        trips = []
        for trip_id in ids:
            label = self.modal.get_by_text(f"Trip {trip_id}", exact=True)
            concern = label.locator("xpath=../..").inner_text().strip()
            # Retain the full sidebar for selection controls, but do not open
            # other people's trips or use their attachments for this applicant.
            attachments = self.inventory_applicant_trip(trip_id) if applicant_trip(concern) else []
            trips.append({"id": trip_id, "concern": concern, "attachments": attachments})
        return trips

    def inventory_applicant_trip(self, trip_id: str) -> list[dict]:
        self.open_trip(trip_id)
        previous = None
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            cards = [attachment for attachment, _ in self.cards()]
            server_trip = next((t for t in (self.server or {}).get('trips', [])
                                if str(t.get('id')) == trip_id), {})
            metadata = server_trip.get('attachments') or []
            expected = {str(a['id']) for a in metadata if isinstance(a, dict) and a.get('id') is not None}
            if cards == previous and expected.issubset({a['id'] for a in cards}):
                self.journal.log('VERIFY_TRIP', f'Applicant trip {trip_id}: {len(cards)} attachment card(s) checked')
                return cards
            previous = cards
            self.page.wait_for_timeout(350)
        raise HoldFile(f'Could not verify all attachment cards for applicant trip {trip_id}; PDF preparation held.')

    def open_trip(self, trip_id: str, *, detail_timeout: float = 15) -> None:
        from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError

        try:
            self.modal.get_by_text(f"Trip {trip_id}", exact=True).click(timeout=15000)
        except PlaywrightError:
            raise HoldFile(f'Could not open Verify sidebar trip {trip_id}.') from None
        # The detail marker can be embedded in a longer label or repeated. Use
        # rendered text (unlike textContent, it keeps visible line breaks and
        # excludes hidden panels). Require one distinct ID, not one DOM node.
        deadline = time.monotonic() + detail_timeout
        ready = False
        while True:
            try:
                visible = self.modal.inner_text(timeout=750)
            except PlaywrightTimeoutError:
                visible = ''
            ids = set(re.findall(r'\bTrip\s*#\s*([0-9]+)', visible, re.I))
            matches = ids == {trip_id}
            if matches and ready:
                return
            ready = matches
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self.page.wait_for_timeout(min(350, remaining * 1000))
        detail = 'conflicting trip IDs were visible' if ids - {trip_id} else 'its detail ID did not settle on screen'
        raise HoldFile(f'Could not confirm Verify trip {trip_id}: {detail}.')

    def stable_form_snapshot(self, baseline: FormSnapshot | None = None, *, timeout: float = 10) -> FormSnapshot:
        """Require three consecutive ready samples; after reload, wait for the baseline."""
        deadline = time.monotonic() + timeout
        previous = None
        consecutive = 0
        while True:
            snapshot = form_snapshot(self.modal)
            if snapshot is not None and (baseline is None or snapshot == baseline):
                consecutive = consecutive + 1 if snapshot == previous else 1
                if consecutive == 3:
                    return snapshot
            else:
                consecutive = 0
            previous = snapshot
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self.page.wait_for_timeout(min(250, remaining * 1000))
        if baseline is None:
            raise HoldFile('Verify trip form did not stabilize before Save; no Save was sent.')
        detail = form_snapshot_difference(baseline, snapshot)
        raise StopDay(f'Verify form could not be verified after Save; stop for review. {detail}')

    def cards(self) -> list[tuple[dict, Any]]:
        # Image and PDF cards both contain a checkbox and a final text label.
        cards = self.modal.locator(".ant-col").filter(has=self.page.locator("input[type=checkbox]"))
        result = []
        seen = set()
        for card in cards.all():
            boxes = card.locator("input[type=checkbox]")
            if boxes.count() != 1:
                continue
            box = boxes.first
            value = box.get_attribute("value")
            if not value or value == "on" or value in seen:
                continue
            lines = card.inner_text().strip().splitlines()
            label = lines[-1].strip() if lines else ''
            if not label or "Trip " in label:
                continue
            seen.add(value)
            result.append(({"id": value, "label": label}, card))
        return result

    def sidebar_box(self, trip_id: str) -> Any:
        label = self.modal.get_by_text(f"Trip {trip_id}", exact=True)
        row = label.locator("xpath=ancestor::*[.//input[@type='checkbox']][1]")
        return row.locator('input[type=checkbox]')

    def set_download_trip(self, trip_id: str | None, trips: list[dict]) -> None:
        from playwright.sync_api import Error as PlaywrightError

        ids = [trip['id'] for trip in trips]
        if not ids or len(set(ids)) != len(ids) or (trip_id is not None and trip_id not in ids):
            raise HoldFile('The Verify sidebar trips could not be uniquely identified.')
        boxes = {id_: self.sidebar_box(id_) for id_ in ids}
        if any(box.count() != 1 for box in boxes.values()):
            raise HoldFile('A left-hand Verify trip checkbox is missing or ambiguous; no checkbox was changed.')
        try:
            for id_, box in boxes.items():
                if id_ != trip_id:
                    box.set_checked(False, timeout=10000)
            if trip_id is not None:
                boxes[trip_id].set_checked(True, timeout=10000)
            if any(box.is_checked(timeout=2000) != (id_ == trip_id) for id_, box in boxes.items()):
                if trip_id is None:
                    raise HoldFile('Verify did not clear the left-hand trip checkboxes; no Save was sent.')
                raise HoldFile('Verify did not keep only the intended left-hand trip checkbox checked.')
        except PlaywrightError:
            raise HoldFile('Could not confirm the left-hand Verify trip checkbox state.') from None
        if trip_id is not None:
            self.journal.log('VERIFY_EXPORT_TRIP', f'Only the left-hand checkbox for trip {trip_id} is checked.')

    def auto_mapping(self, fields: list[dict], trips: list[dict], directory: Path) -> list[dict]:
        """Map checked applicant trips without operator document-selection prompts."""
        if not self.server:
            raise HoldFile("Source metadata is unavailable for automatic mapping.")
        mappings = []
        server_trips = {str(t.get('id')): t for t in self.server.get('trips', [])}
        applicant_trips = [t for t in trips if applicant_trip(t['concern'])]
        if not applicant_trips:
            raise HoldFile('No trips could be identified as belonging to the applicant.')
        metadata = {}
        for trip in applicant_trips:
            server_cards = server_trips.get(trip['id'], {}).get('attachments') or []
            by_id = {str(a['id']): a for a in server_cards if isinstance(a, dict) and a.get('id') is not None}
            if set(by_id) - {a['id'] for a in trip['attachments']}:
                raise HoldFile(f"Applicant trip {trip['id']} has attachments missing from the checked inventory.")
            metadata[trip['id']] = by_id

        bank_core = lambda value: ' '.join(w for w in norm(value).split() if w not in {'plc', 'limited', 'ltd'})
        for field in fields:
            family = field_family(field['label'])
            if family == 'unknown':
                raise HoldFile('Unknown bank field; no automatic mapping rule: ' + field['label'])
            if family == 'declaration' or (family == 'signature' and 'office' not in norm(field['label']).split()):
                candidates = applicant_trips
            else:
                kinds = ({'house', 'residence', 'residential'} if family == 'residence' else
                         {'bank', 'banking'} if family in {'statement', 'authorization'} else {'office', 'business'})
                candidates = [t for t in applicant_trips if kinds.intersection(norm(t['concern']).split())]
            bank_hints: list[str] = []
            account_hints: set[str] = set()
            if family in {'statement', 'authorization'}:
                bank_hints = [bank_core(part) for part in re.findall(r'\(([^()]*)\)', field['label']) if 'bank' in norm(part)]
                account_hints = {re.sub(r'\D', '', n) for n in re.findall(r'\d[\d \-]{6,}\d', field['label'])}
                filtered = []
                for trip in candidates:
                    account = server_trips.get(trip['id'], {}).get('bank_account') or {}
                    name = bank_core(account.get('bank_name', ''))
                    number = re.sub(r'\D', '', str(account.get('account_number') or ''))
                    if bank_hints and (len(name) < 6 or not any(name in hint or hint in name for hint in bank_hints)):
                        continue
                    if account_hints and number not in account_hints:
                        continue
                    filtered.append(trip)
                candidates = filtered
                if len(candidates) != 1:
                    raise HoldFile('No unique source trip/bank/account match for ' + field['label'] + '; mapping held automatically.')
            label = {'residence': 'APPLICANT RESIDENCE', 'business': 'APPLICANT OFFICE',
                     'office': 'APPLICANT OFFICE', 'signature': 'APPLICANT SIGN', 'statement': 'BANK STATEMENT'}.get(family)
            evidence = []
            method = 'exact_trip_attachment_rule'
            mapped_family = family
            accepted_families = {'loi', 'salary'} if family == 'loi_or_salary' else {family}
            candidate_cards = [(t, a) for t in candidates for a in t['attachments']]
            exact_cards = []
            if not label:
                for candidate_trip, card in candidate_cards:
                    card_family = DOCUMENT_CARD_FAMILIES.get(norm(card['label']))
                    if card_family in accepted_families and card['id'] in metadata[candidate_trip['id']]:
                        exact_cards.append((candidate_trip, card, card_family))
            if family == 'office_photo_signature':
                packages = []
                for candidate in candidates:
                    cards = [a for a in candidate['attachments'] if norm(a['label']) in {'applicant office', 'applicant sign'}]
                    counts = Counter(norm(a['label']) for a in cards)
                    if counts['applicant office'] and counts['applicant sign'] == 1:
                        packages.append((candidate, cards))
                if len(packages) != 1:
                    raise HoldFile('Expected one applicant office trip with office images and exactly one APPLICANT SIGN card for ' + field['label'])
                trip, chosen = packages[0]
                match_count = len(chosen)
            elif label:
                labeled = [(t, [a for a in t['attachments'] if a['label'].upper() == label]) for t in candidates]
                labeled = [(t, attachments) for t, attachments in labeled if attachments]
                if len(labeled) != 1 or (family == 'signature' and len(labeled[0][1]) != 1):
                    raise HoldFile('Missing/ambiguous source attachment labels for ' + field['label'])
                trip, chosen = labeled[0]
                match_count = len(chosen)
            elif len(exact_cards) == 1:
                trip, attachment, mapped_family = exact_cards[0]
                chosen = [attachment]
                match_count = 1
                if mapped_family == 'authorization':
                    method = AUTHORIZATION_LABEL_REVIEW
            else:
                if not candidate_cards:
                    raise HoldFile(f"No attachments on the applicant's eligible Verify trips for {field['label']}; OCR did not run.")
                if self.ocr is None:
                    raise StopDay('Local OCR must be available when attachment labels do not uniquely identify a document.')
                # Generic labels (including bare LOI) and duplicate matching labels need content evidence.
                method = 'local_content_ocr'
                matches = []
                unreadable = 0
                bank_context_blocked = 0
                for candidate_trip, attachment in candidate_cards:
                    trip_id = candidate_trip['id']
                    source = metadata[trip_id].get(attachment['id'], {})
                    url = ocr_asset_url(source)
                    if not url:
                        self.open_trip(trip_id)
                        cards = [card for entry, card in self.cards() if entry == attachment]
                        if len(cards) == 1:
                            url = ocr_asset_url(source, cards[0])
                    if not url:
                        unreadable += 1
                        continue
                    bank_account = (server_trips.get(trip_id, {}).get('bank_account') or {}) if family == 'authorization' else {}
                    try:
                        decision = self.ocr.read(self.context, url, directory, (self.file_no, trip_id, attachment['id']),
                                                 account=str(bank_account.get('account_number') or '') if account_hints else '',
                                                 bank_name=str(bank_account.get('bank_name') or ''))
                    except HoldFile:
                        unreadable += 1
                        continue
                    if decision['family'] in accepted_families:
                        matches.append((candidate_trip, attachment, decision))
                    elif family == 'authorization' and decision.get('content_family') in accepted_families:
                        bank_context_blocked += 1
                if unreadable:
                    self.journal.log('OCR_UNREADABLE', f"{field['label']}: {unreadable} of {len(candidate_cards)} attachment(s) could not be read.")
                if not matches:
                    if bank_context_blocked:
                        raise HoldFile(f"OCR identified {bank_context_blocked} candidate(s) for {field['label']}, but the required bank or account details did not match.")
                    raise HoldFile(f"OCR checked {len(candidate_cards) - unreadable} of {len(candidate_cards)} attachment(s) across the eligible Verify trips but none matched the document type for {field['label']}.")
                match_count = len(matches)
                if match_count > 1:
                    if family not in OFFICE_INCOME_FIELDS:
                        raise HoldFile(f"OCR found {match_count} matching attachments for {field['label']}; held rather than choosing one or merging them.")
                    # For a combined field prefer a certificate to an LOI. For
                    # the same type prefer Office to Business, then clearer OCR.
                    # Stable IDs break ties without making claims about dates.
                    matches.sort(key=lambda match: (
                        match[2]['family'] != 'salary',
                        'office' not in norm(match[0]['concern']).split(),
                        match[2].get('reason') != 'explicit document heading',
                        -match[2].get('scores', {}).get(match[2]['family'], 0),
                        -match[2].get('word_confidence', 0),
                        str(match[0]['id']), str(match[1]['id']),
                    ))
                trip, attachment, decision = matches[0]
                chosen = [attachment]
                evidence = [{'attachment_id': attachment['id'], **decision}]
                mapped_family = decision['family']
            mapping = {'field_id': field['id'], 'bank_label': field['label'], 'family': mapped_family,
                       'trip_id': trip['id'], 'report_kind': trip_report_kind(trip['concern']),
                       'attachment_ids': [a['id'] for a in chosen],
                       'attachment_labels': [a['label'] for a in chosen],
                       'standalone': mapped_family in {'loi', 'declaration', 'salary', 'payslip', 'authorization'},
                       'mapping_method': method, 'matching_attachment_count': match_count, 'ocr_evidence': evidence}
            mappings.append(mapping)
            if evidence and match_count > 1:
                self.journal.log('AUTO_PICK', f"{field['label']}: selected attachment {chosen[0]['id']} from {match_count} document-type matches.")
            self.journal.log('AUTO_MAP', f"{field['label']} -> trip {trip['id']}, {len(chosen)} attachment(s), {method}: {mapped_family}")
        # Hold the whole request before the first Save rather than partway through it.
        if any(bank_branch_conflict(server_trips.get(m['trip_id'], {})) for m in mappings):
            raise HoldFile(BANK_BRANCH_CONFLICT)
        return mappings

    def ready_selection_save_button(self) -> Any:
        from playwright.sync_api import Error as PlaywrightError

        # Verify's accessibility name can differ from the visible Save caption.
        button = self.modal.locator('button:visible').filter(has_text=re.compile(r'^\s*Save\s*$'))
        try:
            button.click(trial=True, timeout=10000)
        except PlaywrightError:
            raise HoldFile('Verify Save button was not uniquely clickable; no selection Save was sent.') from None
        return button

    def check_legacy_save_reconciliation(self, record: dict, trips: list[dict]) -> None:
        if self.guard_violation or self.file_no != record['source_file'] or not self.server:
            raise HoldFile('The original Verify report could not be safely reverified; no retry authorized.')
        attempt = record['source_saves'][0]
        trip_id = attempt['trip_id']
        trip = next((t for t in trips if t['id'] == trip_id and applicant_trip(t['concern'])), None)
        matches = [m for m in record.get('mappings', []) if m.get('trip_id') == trip_id
                   and sorted(m.get('attachment_ids', [])) == sorted(attempt['attachment_ids'])]
        if not trip or len(matches) != 1 or len(matches[0].get('attachment_labels', [])) != len(attempt['attachment_ids']):
            raise HoldFile('The original applicant trip or attachment mapping could not be verified; no retry authorized.')
        self.open_trip(trip_id)
        cards = {entry['id']: entry['label'] for entry, _ in self.cards()}
        expected = dict(zip(matches[0]['attachment_ids'], matches[0]['attachment_labels'], strict=True))
        if cards != {card['id']: card['label'] for card in trip['attachments']} or any(cards.get(k) != v for k, v in expected.items()):
            raise HoldFile('The original Verify attachment inventory changed; no retry authorized.')
        persisted = self.server.get('selected_attachment_ids')
        if not isinstance(persisted, list) or set(map(str, persisted)).intersection(cards):
            raise HoldFile('Verify saved selection is unreadable or contains attachments from the attempted trip; no retry authorized.')
        if self.modal.get_by_role('button', name='Save', exact=True).count() != 0:
            raise HoldFile('The old Save locator failure could not be reproduced; no retry authorized.')
        self.ready_selection_save_button()  # Playwright trial only; the write guard remains closed.
        if self.guard_violation:
            raise HoldFile('An unexpected Verify request was blocked during reconciliation; no retry authorized.')

    def verify_saved_resume(self, record: dict, mapping: dict, trips: list[dict]) -> bool:
        attempt = record['source_saves'][-1]
        trip_id = mapping['trip_id']
        desired = set(mapping['attachment_ids'])
        if (self.guard_violation or self.file_no != record['source_file'] or not self.server or not self.server_version
                or trip_id != attempt['trip_id'] or desired != set(attempt['attachment_ids'])):
            raise HoldFile('The current Verify report or requested attachments do not match the blocked Save.')
        trip = next((t for t in trips if t['id'] == trip_id and applicant_trip(t['concern'])), None)
        if not trip:
            raise HoldFile('The saved selection does not belong to the requested applicant trip.')
        self.open_trip(trip_id)
        cards = {entry['id']: entry['label'] for entry, _ in self.cards()}
        expected = dict(zip(mapping['attachment_ids'], mapping['attachment_labels'], strict=True))
        persisted = self.server.get('selected_attachment_ids')
        applicant_ids = {a['id'] for t in trips for a in t['attachments']}
        selected = set(map(str, persisted)) if isinstance(persisted, list) else set()
        if (self.guard_violation or any(cards.get(k) != v for k, v in expected.items())
                or not desired or not desired.issubset(selected) or not selected.issubset(applicant_ids)):
            raise HoldFile('Verify does not show a complete known saved selection for this trip; no download or new Save attempted.')
        return selected.intersection(cards) == desired

    def recovery_form_state(self, trip_id: str, *, form: FormSnapshot | None = None) -> tuple:
        form = self.stable_form_snapshot() if form is None else form
        server = self.server or {}
        trip = next((t for t in server.get('trips', []) if str(t.get('id')) == trip_id), None)
        selection = server.get('selected_attachment_ids')
        if self.guard_violation or trip is None or server.get('id') is None or not isinstance(selection, list):
            raise HoldFile('The Verify form or saved selection could not be checked for recovery.')
        return (self.file_no, str(server['id']), semantic_trip(trip), form, frozenset(map(str, selection)),
                source_text(server.get('external_remarks')), source_text(server.get('internal_remarks')))

    def probe_save_request(self, button: Any, expected: dict) -> None:
        """Run the browser's Save handler, but intercept every write before it is sent."""
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        if self.authorizing or self.guard_violation or self.save_expectation is not None:
            raise HoldFile('Verify is not in a safe state for a blocked Save probe.')
        observed = []

        def capture(route: Any) -> None:
            request = route.request
            if request.method in {'GET', 'HEAD', 'OPTIONS'}:
                route.fallback()
                return
            if self.is_selection_save_request(request, expected['application']):
                try:
                    observed.append(selection_save_difference(request.post_data_json, expected))
                except Exception:
                    observed.append('Save request data could not be read safely')
            route.abort('blockedbyclient')

        # This route takes precedence over the normal guard. The normal guard
        # remains closed as a second check because no live Save is armed.
        self.context.route('**/*', capture)
        try:
            self.page.evaluate('window.__selectionSaveAllowed=true')
            try:
                with self.page.expect_event('requestfailed', predicate=lambda r: self.is_selection_save_request(
                        r, expected['application']), timeout=15000):
                    button.click(timeout=10000)
            except PlaywrightTimeoutError:
                raise HoldFile('No matching Verify Save request was captured; no write was sent.') from None
        finally:
            try:
                self.page.evaluate('window.__selectionSaveAllowed=false')
            finally:
                self.context.unroute('**/*', capture)
        if not observed:
            raise HoldFile('No Verify Save data was captured; no write was sent.')
        detail = observed[0] or 'the attachment IDs and protected fields matched'
        self.journal.log('VERIFY_SAVE_PROBE', f'Intercepted without sending: {detail}.')

    def saved_download(self, job: Job, mapping: dict, trips: list[dict], directory: Path, *,
                       reviewed_form: tuple | None = None, probe: bool = False) -> Path | None:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        if self.guard_violation:
            raise StopDay("Unexpected source write was blocked; investigate before saving selections.")
        trip_id = mapping["trip_id"]
        self.open_trip(trip_id)
        if not self.server:
            raise HoldFile("Cannot verify fresh source server state; source Save is disabled for safety.")
        baseline = next((t for t in self.server.get("trips", []) if str(t.get("id")) == trip_id), None)
        if baseline is None:
            raise HoldFile("Cannot snapshot the selected source trip before Save.")
        if bank_branch_conflict(baseline):
            raise HoldFile(BANK_BRANCH_CONFLICT)
        baseline_semantic = semantic_trip(baseline)
        baseline_ui = self.stable_form_snapshot()
        if reviewed_form is not None and self.recovery_form_state(trip_id, form=baseline_ui) != reviewed_form:
            raise HoldFile('Verify changed after operator review; no recovery Save was sent.')
        cards = self.cards()
        current_labels = {a['id']: a['label'] for a, _ in cards}
        all_current_ids = set(current_labels)
        expected_labels = dict(zip(mapping['attachment_ids'], mapping['attachment_labels'], strict=True))
        desired = set(expected_labels)
        if not desired or any(current_labels.get(item) != label for item, label in expected_labels.items()):
            raise HoldFile("Attachments changed after mapping.")
        persisted_ids = self.server.get('selected_attachment_ids')
        if persisted_ids is None:
            persisted_ids = []
        if not isinstance(persisted_ids, list):
            raise HoldFile('Saved attachment metadata has an unsupported shape; cannot safely Save.')
        unrelated = set(map(str, persisted_ids)) - all_current_ids
        applicant_attachment_ids = {a['id'] for t in trips for a in t.get('attachments', [])}
        if not unrelated.issubset(applicant_attachment_ids):
            raise HoldFile('Existing download selections include unknown or non-applicant attachments; cannot safely Save.')
        application_id = str(self.server['id'])
        source_file = self.file_no
        protected = {"answers": baseline_semantic["answers"], "remarks": baseline_semantic["remarks"],
                     "is_verified": baseline_semantic["is_verified"],
                     "bank_accounts": baseline_semantic["bank_account"],
                     "external_remarks": source_text(self.server.get("external_remarks")),
                     "internal_remarks": source_text(self.server.get("internal_remarks"))}
        # Save only the attachment cards. Clear any export tick left by an
        # earlier PDF; the next trip is ticked only after its Save is verified.
        for attachment, card in cards:
            card.locator("input[type=checkbox]").set_checked(attachment["id"] in desired)
        self.set_download_trip(None, trips)
        staged_cards = self.cards()
        if ({a['id']: a['label'] for a, _ in staged_cards} != current_labels
                or any(card.locator('input[type=checkbox]').is_checked() != (a['id'] in desired)
                       for a, card in staged_cards)):
            raise HoldFile('Verify did not keep the intended attachment cards selected; no Save was sent.')
        staged_ui = form_snapshot(self.modal)
        if staged_ui != baseline_ui:
            detail = form_snapshot_difference(baseline_ui, staged_ui)
            raise HoldFile(f'Non-attachment form values could not be verified before Save; refusing to submit. {detail}')
        save_button = self.ready_selection_save_button()
        if self.guard_violation:
            raise StopDay("Unexpected source write was blocked during preparation; no Save was sent.")
        expectation = {'trip': trip_id, 'application': application_id, 'ids': desired,
                       'protected': protected, 'other_selected_ids': unrelated, 'used': False}
        if probe:
            self.probe_save_request(save_button, expectation)
            return None
        record = self.journal.get(job)
        saves = record.setdefault("source_saves", [])
        saves.append({"trip_id": trip_id, "attachment_ids": sorted(desired), "status": "SAVE_ATTEMPT_STARTED"})
        self.journal.update(job, source_saves=saves, source_save_uncertain=True)
        self.save_expectation = expectation
        previous_version = self.server_version
        self.journal.log("VERIFY_SAVE", f"{job.serial}: saving confirmed attachment selection for trip {trip_id}")
        try:
            self.page.evaluate("window.__selectionSaveAllowed=true")
            try:
                with self.page.expect_response(lambda r: self.is_selection_save_request(r.request, application_id), timeout=60000) as event:
                    try:
                        save_button.click(timeout=10000)
                    except PlaywrightTimeoutError:
                        raise HoldFile('Timed out clicking Verify Save after preflight; reconcile the selection before retrying.') from None
                    if self.guard_violation and not self.save_expectation['used']:
                        raise HoldFile(VERIFY_SAVE_BLOCKED_BEFORE_SEND)
            except PlaywrightTimeoutError:
                if self.guard_violation and not self.save_expectation['used']:
                    raise HoldFile(VERIFY_SAVE_BLOCKED_BEFORE_SEND) from None
                raise HoldFile('Verify Save did not return a response; reconcile the selection before retrying.') from None
            if not event.value.ok or not self.save_expectation['used']:
                raise HoldFile('Verify Save was not positively acknowledged.')
        finally:
            self.save_expectation = None
            self.page.evaluate('window.__selectionSaveAllowed=false')
        if self.guard_violation:
            raise StopDay('Unexpected source write blocked. Review before any further processing.')

        self.page.reload(wait_until='domcontentloaded', timeout=60000)
        fresh_trips = self.open_report(job)
        if (self.server_version <= previous_version or not self.server or self.file_no != source_file
                or str(self.server.get('id')) != application_id or {t['id'] for t in fresh_trips} != {t['id'] for t in trips}):
            raise HoldFile('The original Verify report could not be verified after reload; no download attempted.')
        persisted = self.server.get('selected_attachment_ids')
        # The selection may replace the earlier export set, or leave other trips'
        # selections in place. No new unrelated IDs or partial unrelated changes are allowed.
        if not isinstance(persisted, list) or set(map(str, persisted)) not in (desired, unrelated | desired):
            raise HoldFile('Saved attachment IDs were not confirmed after reload. Do not retry Save blindly.')
        after = next((t for t in self.server.get('trips', []) if str(t.get('id')) == trip_id), None)
        if (after is None or semantic_trip(after) != baseline_semantic
                or source_text(self.server.get('external_remarks')) != protected['external_remarks']
                or source_text(self.server.get('internal_remarks')) != protected['internal_remarks']):
            if after is None:
                changed = [f'trip {trip_id}: missing after reload']
            else:
                remarks = lambda source: {key: source_text(source.get(key)) for key in ('external_remarks', 'internal_remarks')}
                changed = semantic_difference({**baseline_semantic, **{k: protected[k] for k in ('external_remarks', 'internal_remarks')}},
                                              {**semantic_trip(after), **remarks(self.server)})
            self.journal.update(job, source_changed_fields=changed)
            self.journal.log('VERIFY_CHANGED_FIELDS', f'trip {trip_id}: ' + '; '.join(changed))
            raise StopDay('Substantive Verify report data changed after Save; stop and investigate, do not auto-revert.')
        self.open_trip(trip_id)
        self.stable_form_snapshot(baseline_ui)
        if self.guard_violation:
            raise StopDay('Unexpected source write blocked during reload. No download attempted.')
        saves[-1]['status'] = 'SELECTION_SAVE_VERIFIED'
        self.journal.update(job, source_saves=saves, source_save_uncertain=False)
        self.journal.log('VERIFY_SAVE', f'{job.serial}: selection persisted; protected report values unchanged')
        return self.download_persisted_selection(job, mapping, fresh_trips, directory)

    def selected_download_button(self) -> Any:
        return self.modal.locator('button:visible').filter(has_text=re.compile(r'^\s*Download Selected\s*\(1\)\s*$'))

    def probe_export_checkbox(self, trip_id: str, trips: list[dict]) -> None:
        self.set_download_trip(trip_id, trips)
        if self.guard_violation:
            raise StopDay('An unexpected write was blocked during the checkbox check.')
        try:
            expect(self.selected_download_button()).to_have_count(1)
        except AssertionError:
            raise HoldFile('The left-hand checkbox was checked, but Download Selected (1) did not appear.') from None
        self.journal.log('VERIFY_CHECKBOX_PROBE', 'The exact left-hand box was checked and Download Selected (1) appeared. No download requested.')

    def download_persisted_selection(self, job: Job, mapping: dict, trips: list[dict], directory: Path) -> Path:
        trip_id = mapping['trip_id']
        expected_labels = dict(zip(mapping['attachment_ids'], mapping['attachment_labels'], strict=True))
        desired = set(expected_labels)
        # This is the first point at which the export trip may be ticked.
        self.set_download_trip(trip_id, trips)
        download_cards = self.cards()
        download_labels = {attachment['id']: attachment['label'] for attachment, _ in download_cards}
        if any(download_labels.get(item) != label for item, label in expected_labels.items()):
            raise HoldFile('The selected attachment cards could not be verified after ticking the trip; no download attempted.')
        for attachment, card in download_cards:
            expect(card.locator('input[type=checkbox]')).to_be_checked(checked=attachment['id'] in desired)
        if self.guard_violation:
            raise StopDay('Unexpected source write blocked while selecting the download trip.')
        button = self.selected_download_button()
        expect(button).to_have_count(1)
        folder = Path(tempfile.mkdtemp(prefix="source_", dir=directory / "downloads"))
        path = folder / "verify_generated.pdf"
        self.journal.log("DOWNLOAD", f"{job.serial}: requesting native PDF for trip {trip_id}")
        with self.page.expect_download(timeout=300000) as event:
            button.click()
        download = event.value
        if download.failure():
            raise HoldFile("Verify native download failed; no retry performed.")
        download.save_as(path)
        check_verify_pdf(path, mapping, self.file_no, job.applicant)
        self.journal.log('VERIFY_PDF_CHECK', f'Trip {trip_id}: report page and saved attachment headings verified.')
        return path


# Cover sections are different for the same applicant and file, depending on the trip.
VERIFY_REPORT_SECTIONS = {
    'bank': {'bank statement verification'},
    'office': {'applicant employment or business details', 'office verification', 'office address verification',
               'business verification', 'business address verification'},
    'residence': {'applicant personal details', 'house verification', 'residence verification',
                  'residence address verification', 'residential address verification'},
}
VERIFY_ATTACHMENT = re.compile(r'^[ \t]*Attachment[ \t]*[-:][ \t]*([^\r\n]+)', re.I | re.M)
VERIFY_APPLICATION_TRIP = re.compile(r'^[ \t]*Application ID[ \t]*:[ \t]*(.+?)[ \t]+-[ \t]+(\S+)[ \t]*$', re.I | re.M)
VERIFY_TRIP = re.compile(r'^[ \t]*Trip[ \t]+#?[ \t]*(\S+)[ \t]*$', re.I | re.M)


def trip_report_kind(concern: str) -> str | None:
    words = set(norm(concern).split())
    for kind, terms in (('bank', {'bank', 'banking'}), ('office', {'office', 'business'}),
                        ('residence', {'house', 'residence', 'residential'})):
        if words & terms:
            return kind
    return None


def check_verify_pdf(source: Path | bytes, mapping: dict, source_file: str, applicant: str) -> int:
    """Require the Verify topsheet and the selected trip's saved cards; return first attachment page index."""
    office_package = (mapping.get('family') == 'office_photo_signature'
                      or field_family(mapping.get('bank_label') or '') == 'office_photo_signature')
    try:
        document = pdf.open(stream=source, filetype='pdf') if isinstance(source, bytes) else pdf.open(source)
        with document:
            if not document.is_pdf or document.needs_pass or not len(document):
                raise HoldFile('Verify PDF is empty, protected, or not a PDF.')
            pages = [unicodedata.normalize('NFKC', page.get_text()) for page in document]
            image_counts = [len(page.get_image_info()) for page in document] if office_package else []
    except HoldFile:
        raise
    except (OSError, RuntimeError, ValueError):
        raise HoldFile('Verify PDF could not be opened or read.') from None

    title = 'verification report'
    cover = pages[0]
    cover_lines = set(map(norm, cover.splitlines()))
    if title not in cover_lines or VERIFY_ATTACHMENT.search(cover):
        raise HoldFile('Page 1 must be the Verify Verification Report, not an attachment or an empty page.')
    file_no = unicodedata.normalize('NFKC', source_file)
    name = norm(unicodedata.normalize('NFKC', applicant))
    if not file_no or not name or not re.search(rf'(?<![\w-]){re.escape(file_no)}(?![\w-])', cover, re.I) or f' {name} ' not in f' {norm(cover)} ':
        raise HoldFile('Page 1 of the Verify PDF does not identify the expected applicant and file.')
    expected_kind = 'office' if office_package else mapping.get('report_kind')
    cover_kinds = {kind for kind, headings in VERIFY_REPORT_SECTIONS.items() if headings & cover_lines}
    if expected_kind and cover_kinds != {expected_kind}:
        raise HoldFile(f'Page 1 does not show the expected {expected_kind} verification section.')

    trip_id = mapping['trip_id']

    def trip_markers(text: str) -> list[bool]:
        return ([app_id.casefold() == file_no.casefold() and ref == trip_id
                 for app_id, ref in VERIFY_APPLICATION_TRIP.findall(text)]
                + [ref == trip_id for ref in VERIFY_TRIP.findall(text)])

    if not all(trip_markers(cover)):
        raise HoldFile('Page 1 of the Verify PDF refers to a different file or trip.')

    def card_label(value: str) -> str:
        # Verify can render a card such as LOI as "Applicant LOI" in the PDF.
        return norm(value).removeprefix('applicant ')

    expected_labels = Counter(map(card_label, mapping['attachment_labels']))
    if office_package and (set(expected_labels) != {'office', 'sign'} or expected_labels['sign'] != 1):
        raise HoldFile('The office package must include the selected APPLICANT OFFICE images and exactly one APPLICANT SIGN card.')
    found = Counter()
    first_attachment = None
    for index, text in enumerate(pages[1:], 1):
        if any(norm(line) == title for line in text.splitlines()):
            raise HoldFile('Verify PDF contains another report page after page 1.')
        headings = VERIFY_ATTACHMENT.findall(text)
        if not headings:
            continue  # Multi-page attachments can have unheaded continuation pages.
        markers = trip_markers(text)
        if not markers or not all(markers):
            raise HoldFile('Verify attachment pages do not identify the expected file and trip.')
        page_labels = Counter(map(card_label, headings))
        if set(page_labels) - expected_labels.keys():
            raise HoldFile('Verify PDF includes unrelated attachment types.')
        if office_package and image_counts[index] < page_labels['office']:
            raise HoldFile('Verify PDF is missing displayed APPLICANT OFFICE images.')
        found.update(page_labels)
        if first_attachment is None:
            first_attachment = index
    if first_attachment is None or found != expected_labels:
        raise HoldFile('Verify PDF does not contain the saved attachment headings and counts.')
    return first_attachment


def field_family(label: str) -> str:
    label = norm(label)
    if any(word in label for word in ("authorization", "authorisation", "withdrawal", "withdraw letter")):
        return "authorization"
    if "bank statement" in label:
        return "statement"
    if "pay slip" in label or "payslip" in label:
        return "payslip"
    if "salary certificate" in label:
        if "letter of introduction" in label or "loi" in label.split():
            return "loi_or_salary"
        return "salary"
    if label in {"loi", "letter of introduction"}:
        return "loi"
    if "declaration" in label:
        return "declaration"
    if 'office address' in label and {'passport', 'signature'}.intersection(label.split()):
        return 'office_photo_signature'
    if any(word in label for word in ("passport", "signature", "applicant photo")):
        return "signature"
    if "residence" in label or "residential" in label:
        return "residence"
    if "business" in label:
        return "business"
    if "office" in label:
        return "office"
    return "unknown"


def pdf_image_placements(document: Any) -> dict:
    """Measure displayed images once so compression trials need not decode unused resources."""
    uses = {}
    digests = {}
    for page in document:
        boxes = {}
        for info in page.get_image_info(hashes=True):
            boxes.setdefault(info["digest"], []).append(pdf.Rect(info["bbox"]))
        for xref, mask, *_ in page.get_images(full=True):
            if xref not in digests:
                digests[xref] = pdf.Pixmap(document, xref).digest
            for rect in boxes.get(digests[xref], ()):
                kind = 'cover' if page.number == 0 else 'scan' if rect.get_area() > page.rect.get_area() * .55 else 'other'
                _, _, sizes = uses.setdefault(xref, (page.number, mask, {}))
                width, height = sizes.get(kind, (0., 0.))
                sizes[kind] = (max(width, rect.width), max(height, rect.height))
    return uses


def compress_pdf(raw: Path, target: Path, dpi: int, quality: int, *,
                 placements: dict | None = None, statement: bool = False) -> None:
    with pdf.open(raw) as document:
        if placements is None:
            placements = pdf_image_placements(document)
        for xref, (owner, mask, sizes) in placements.items():
            width = height = 0.
            jpeg_quality = quality
            # A shared image may need the cover or larger scan settings as well as a thumbnail size.
            for kind, (w, h) in sizes.items():
                floor_dpi, floor_quality = (200, 85) if kind == 'cover' else (160, 80) if kind == 'scan' and not statement else (0, 0)
                resolution = max(dpi, floor_dpi) / 72
                width, height = max(width, w * resolution), max(height, h * resolution)
                jpeg_quality = max(jpeg_quality, floor_quality)
            pixmap = pdf.Pixmap(document, xref)
            if pixmap.colorspace is None:
                continue
            if pixmap.colorspace.n > 3:
                pixmap = pdf.Pixmap(pdf.csRGB, pixmap)
            if mask:
                pixmap = pdf.Pixmap(pixmap, pdf.Pixmap(document, mask))
            scale = min(1, max(width / pixmap.width, height / pixmap.height))
            if scale < 1:
                pixmap = pdf.Pixmap(pixmap, max(1, round(pixmap.width * scale)), max(1, round(pixmap.height * scale)), None)
            page = document[owner]
            if pixmap.alpha:
                page.replace_image(xref, pixmap=pixmap)
            else:
                page.replace_image(xref, stream=pixmap.tobytes("jpeg", jpg_quality=jpeg_quality))
        document.save(target, garbage=4, clean=True, deflate=True, use_objstms=1)


def page_ranges(answer: str, total: int) -> list[int]:
    result = []
    for token in answer.split(","):
        token = token.strip()
        if re.fullmatch(r"\d+-\d+", token):
            start, end = map(int, token.split("-"))
            if start > end:
                raise HoldFile("Invalid page range.")
            result.extend(range(start - 1, end))
        elif token.isdigit():
            result.append(int(token) - 1)
        else:
            raise HoldFile("Enter explicit page numbers/ranges, e.g. 2-3,5.")
    if not result or len(set(result)) != len(result) or any(i < 0 or i >= total for i in result):
        raise HoldFile("Empty, repeated or out-of-bounds document pages.")
    return result


def prepare_pdf(raw: Path, mapping: dict, source_file: str, job: Job, directory: Path, *, require_review: bool = True) -> dict:
    preview_dir = directory / "previews"
    selected = raw
    first_attachment = check_verify_pdf(raw, mapping, source_file, job.applicant)
    with pdf.open(raw) as source:
        print(f"Generated source: {raw} ({len(source)} pages)")
        if mapping["standalone"]:
            selected = raw.parent / "standalone.pdf"
            with pdf.open() as extracted:
                # Keep Verify's generated report page for the trip, then only the requested attachment pages.
                extracted.insert_pdf(source, from_page=0, to_page=0)
                extracted.insert_pdf(source, from_page=first_attachment)
                extracted.ez_save(selected)
    name = re.sub(r"[^A-Za-z0-9_-]", "_", f"{job.suffix}_{mapping['family']}_trip{mapping['trip_id']}_{mapping['field_id']}") + ".pdf"
    final = directory / "final" / name
    scratch = Path(tempfile.mkdtemp(prefix="candidate_", dir=directory / "downloads"))
    candidate = scratch / "optimized.pdf"
    with pdf.open(selected) as original:
        count = len(original)
        original.ez_save(candidate)
    method = "lossless optimization"
    if candidate.stat().st_size >= LIMIT:
        print(f"PDF is {candidate.stat().st_size:,} bytes after lossless optimization; compressing automatically.", flush=True)
        statement = mapping.get('family') == 'statement' and mapping.get('report_kind') == 'bank'
        profiles = (((160, 80), (150, 65), (140, 55), (135, 48), (135, 45)) if statement
                    else ((160, 80), (140, 75), (120, 70), (110, 65), (100, 60)))
        with pdf.open(selected) as document:
            placements = pdf_image_placements(document)
        for dpi, quality in profiles:
            trial = scratch / f"{dpi}_{quality}.pdf"
            compress_pdf(selected, trial, dpi, quality, placements=placements, statement=statement)
            if trial.stat().st_size < LIMIT:
                candidate = trial
                profile = "bank-statement scan compression" if statement else "embedded-image compression"
                method = f"{profile} {dpi} DPI / quality {quality} (report cover settings retained)"
                break
    if candidate.stat().st_size >= LIMIT:
        raise HoldFile("PDF cannot meet the size limit at allowed quality; no approved final file created.")
    check_verify_pdf(candidate, mapping, source_file, job.applicant)
    with pdf.open(candidate) as document:
        if len(document) != count:
            raise HoldFile("Compression changed the number of pages.")
        for i, page in enumerate(document, 1):
            page.get_pixmap(matrix=pdf.Matrix(1, 1), alpha=False).save(preview_dir / f"{Path(name).stem}_page_{i}.png")
    # Only validated candidates enter final/; original/rejected files stay separate.
    final.write_bytes(candidate.read_bytes())
    item = {**mapping, "source_file": source_file, "path": str(final), "raw": str(raw),
            "bytes": final.stat().st_size, "pages": count, "sha256": digest(final),
            "compression": method, "visual_reviewed": False}
    print(f"\nFINAL PDF: {final}\nPreviews: {preview_dir}\nSize: {item['bytes']} bytes; pages: {count}")
    label_review = mapping.get('mapping_method') == AUTHORIZATION_LABEL_REVIEW
    if label_review:
        print('Matched the Verify card label; confirm the document type and bank details in the PDF.')
    if not require_review:
        print('Prepared locally; this PDF is not approved for bank upload.')
        return item
    if label_review:
        review = ('Open and review every page. Confirm page 1 is the Verify report for this trip, followed by a readable, '
                  'complete withdrawal/authorization letter '
                  f'for the correct applicant, bank, and any requested account number in this field: {mapping["bank_label"]}. '
                  'Are the orientation and any required signatures/stamps also correct?')
    else:
        review = ('Open and review every page. Is page 1 the Verify report for this trip, followed by all saved attachments? '
                  'Are the identity, readability, orientation, and required applicant photo/signature/stamp correct?')
    if not confirm(review):
        raise HoldFile("PDF visual review was declined. No upload authorized.")
    if digest(final) != item["sha256"]:
        raise HoldFile("PDF changed during review; regenerate and reapprove it.")
    item["visual_reviewed"] = True
    return item


def run_live(args: argparse.Namespace, playwright_factory: Any) -> int:
    cfg = Config.load()
    serial = args.serial
    reconcile = getattr(args, 'reconcile_source_save', False)
    resume_saved = getattr(args, 'resume_saved_selection', False)
    recover_form = getattr(args, 'recover_verify_form_stop', False)
    recovering = reconcile or resume_saved or recover_form
    scope = f"City Bank My Q, {serial} only" if serial else "City Bank My Q (no Request Date filter)"
    mode = args.mode
    if mode is None:
        print(f"Scope: {scope}")
        print("1. Inspect only (no Verify Save, downloads or bank uploads) [default]\n2. Prepare PDFs (writes Verify attachment selections)\n3. Prepare + upload reviewed PDFs (never City Bank Save)")
        choice = prompt("Choose 1, 2 or 3; Enter = 1:")
        mode = {"": "inspect", "1": "inspect", "2": "prepare", "3": "run"}.get(choice)
        if mode is None:
            raise StopDay("Invalid startup choice; nothing started.")
    inspect_recovery = recover_form and mode == 'inspect'
    probe_export = inspect_recovery and getattr(args, 'probe_verify_export', False)
    print(f"DAILY RUNNER {VERSION}\nScope: {scope}; mode={mode}\nCITY BANK SAVE IS NEVER PERMITTED. Mapping uses local OCR; no external AI/OCR service.")
    authorization = (f"Confirm {serial} is operator-authorized and this is a bank-approved network" if serial else
                     "Confirm the My Q requests in scope, including older dates, are operator-authorized and this is a bank-approved network")
    if mode != 'inspect':
        authorization += "; authorize saving only the selected attachment choices in Verify"
    elif probe_export:
        authorization += '; authorize testing the Verify checkbox and intercepting a Save request without sending it (no download or upload)'
    elif inspect_recovery:
        authorization += '; authorize a read-only City Bank and Verify check (no Save or upload)'
    if not (resume_saved and getattr(args, 'confirm_authorized', False)) and not confirm(authorization + '?'):
        return 0
    journal = Journal(ROOT / "runs" / "daily" / today_dhaka().isoformat())  # Log date only.
    if inspect_recovery:
        journal.log('RECOVERY_CHECK_BEGIN', f'{serial}: starting read-only verification.')
    ocr = LocalOCR(cfg, journal) if mode != 'inspect' or inspect_recovery else None
    with playwright_factory() as p:
        try:
            browser = p.chromium.launch(headless=False)
        except Exception:
            raise StopDay("Chromium could not start. Run python -m playwright install chromium and use a desktop/display session.") from None
        bank = BankPortal(browser, cfg, journal)
        source = None
        jobs = None
        target_completed = False
        try:
            bank.login()
            processed = 0
            if serial:
                jobs = iter((bank.find_requested_job(serial),))
            else:
                jobs = bank.discover(can_continue=lambda: args.limit is None or processed < args.limit)
            bank.install_upload_guard()
            for index, job in enumerate(jobs, 1):
                journal.log("FILE", f"[page {bank.queue_current_page}/{bank.queue_pages}; file {index}/{bank.queue_total}] {job.serial} | {job.applicant}")
                decision = mis_decision(job.mis, job.colors)
                if recovering and decision != 'ELIGIBLE':
                    raise HoldFile('City Bank does not currently show this request as eligible. The checkpoint remains blocked.')
                if decision == "SKIPPED_RECEIVED_FULL":
                    journal.update(job, status=decision, in_progress=False)
                    journal.log("SKIPPED", "MIS Received (Full), green")
                    continue
                if not recovering and journal.blocked_resume(job):
                    reason = "Existing upload/source attempt or completed checkpoint: reconcile manually; no automatic retry"
                    if not journal.get(job):
                        journal.update(job, status="SKIPPED_CHECKPOINT", reason=reason, in_progress=False)
                    journal.log("SKIPPED", reason)
                    continue
                if decision != "ELIGIBLE":
                    journal.update(job, status="NEEDS_REVIEW", reason="Unclear/nonblank MIS status", in_progress=False)
                    continue
                if args.limit and processed >= args.limit:
                    journal.log("LIMIT", "Requested file limit reached; remaining files untouched")
                    break
                fields = trips = mappings = None
                download_existing = False
                reviewed_form = None
                if reconcile:
                    prior = journal.legacy_save_for_reconciliation(job)
                    fields = bank.open_fields(job)
                    source = VerifyPortal(browser, cfg, journal, ocr)
                    source.login()
                    trips = source.open_report(job)
                    source.check_legacy_save_reconciliation(prior[1], trips)
                    journal.log('RECONCILE_CHECK', 'No attachments are saved on the attempted Verify trip. Old selector absent; corrected selector is actionable.')
                    if not confirm('Confirm you reviewed this failed Save and authorize a fresh supervised attempt for this file?'):
                        journal.log('RECONCILE_DECLINED', 'Original checkpoint preserved. No new Save or upload attempted.')
                        return 0
                    trips = source.open_report(job)  # Reconfirm fresh server state after waiting for the operator.
                    source.check_legacy_save_reconciliation(prior[1], trips)
                    journal.record_legacy_save_reconciliation(job, prior)
                processed += 1
                directory = journal.directory / job.key / datetime.now().strftime("%H%M%S_%f")
                for name in ("downloads", "previews", "final"):
                    (directory / name).mkdir(parents=True, exist_ok=True, mode=0o700)
                if resume_saved or recover_form:
                    step = 'checking the previous checkpoint'
                    try:
                        prior = journal.saved_selection_for_resume(job, form_stop=recover_form)
                        step = 'opening the City Bank upload fields'
                        fields = bank.open_fields(job)
                        step = 'signing in to Verify'
                        source = VerifyPortal(browser, cfg, journal, ocr)
                        source.login()
                        step = 'opening the Verify report and reading its attachment cards'
                        trips = source.open_report(job)
                        step = 'matching attachments to the City Bank fields'
                        mappings = source.auto_mapping(fields, trips, directory)
                        if not mappings or len(mappings) != len(fields):
                            raise HoldFile('The current package is incomplete; the checkpoint was not changed.')
                        first_mapping = mappings[0]
                        step = 'checking the saved Verify selection on the intended trip'
                        exact = source.verify_saved_resume(prior[1], first_mapping, trips)
                        if recover_form:
                            if not exact:
                                raise HoldFile('Recovery requires exactly the previously attempted selection on the Verify trip.')
                            if bank.guard_violation:
                                raise StopDay('An unexpected City Bank write was blocked during recovery.')
                            step = 'checking that the Verify form has finished loading'
                            reviewed_form = source.recovery_form_state(first_mapping['trip_id'])
                            if probe_export:
                                step = 'checking the left-hand checkbox against the already saved selection'
                                try:
                                    source.probe_export_checkbox(first_mapping['trip_id'], trips)
                                except HoldFile as error:
                                    journal.log('VERIFY_CHECKBOX_PROBE', str(error))
                                step = 'restoring the Verify report for a blocked Save probe'
                                trips = source.open_report(job)
                                if not source.verify_saved_resume(prior[1], first_mapping, trips):
                                    raise HoldFile('The saved selection changed; no Save request was probed.')
                                step = 'capturing the Save request without sending it'
                                source.saved_download(job, first_mapping, trips, directory, reviewed_form=reviewed_form, probe=True)
                                journal.log('RECOVERY_CHECK_OK', 'Diagnostic finished. No Save was sent, and no PDF was downloaded or uploaded.')
                                return 0
                            if inspect_recovery:
                                journal.log('RECOVERY_CHECK_OK', 'The report, saved selection, and all bank mappings matched. No Save or upload attempted.')
                                return 0
                            step = 'waiting for the operator to review the Verify trip'
                            source.page.bring_to_front()
                            journal.log('RECOVERY_REVIEW_READY', 'Verify is open for review. The download checkbox is ticked only after Save.')
                            if not confirm('Review the open Verify trip. Are the report answers, remarks, verification status '
                                           'and any bank details correct, and do you approve saving the same attachments?'):
                                raise HoldFile('Verify recovery was not approved; no Save or upload attempted.')
                            step = 'rechecking Verify after operator review'
                            trips = source.open_report(job)
                            if not source.verify_saved_resume(prior[1], first_mapping, trips):
                                raise HoldFile('The saved selection changed after review; no recovery Save was sent.')
                        else:
                            download_existing = exact
                        step = 'recording approved recovery'
                        journal.record_saved_selection_resume(job, prior, exact=exact, form_stop=recover_form)
                    except (HoldFile, StopDay) as error:
                        journal.log('RESUME_HELD', f'While {step}: {error}')
                        raise
                    except (KeyboardInterrupt, QuitDay):
                        journal.log('RESUME_INTERRUPTED', f'Stopped while {step}. No recovery Save or upload attempted.')
                        raise
                    except Exception as error:
                        reason = f'Recovery stopped while {step} ({type(error).__name__}). No recovery Save or upload attempted.'
                        journal.log('RESUME_ERROR', reason)
                        raise HoldFile(reason) from None
                journal.update(job, status="INSPECTING", directory=str(directory), in_progress=mode != "inspect", reason="",
                               items=[], mappings=[], fields=[], source_file=None, verify_status=None)
                try:
                    if fields is None:
                        fields = bank.open_fields(job)
                    journal.update(job, fields=fields)
                    journal.log("UR", " | ".join(field["label"] for field in fields))
                    if mode == "inspect":
                        journal.update(job, status="INSPECTED", in_progress=False)
                        target_completed = True
                        continue
                    if source is None:
                        source = VerifyPortal(browser, cfg, journal, ocr)
                        source.login()
                    if trips is None:
                        trips = source.open_report(job)
                    journal.update(job, source_file=source.file_no, verify_status="Finished")
                    if source.guard_violation:
                        raise StopDay("Unexpected source write was blocked during report inspection; no Save was sent.")
                    if mappings is None:
                        mappings = source.auto_mapping(fields, trips, directory)
                    journal.update(job, mappings=mappings)
                    if len(mappings) != len(fields):
                        raise HoldFile("Required package mapping is incomplete.")
                    journal.log('MAP', f"{job.serial}: all {len(mappings)} fields mapped automatically")
                    items = []
                    for position, mapping in enumerate(mappings, 1):
                        journal.log("PREPARE", f"{position}/{len(mappings)} {mapping['bank_label']} from trip {mapping['trip_id']}")
                        if download_existing and position == 1:
                            raw = source.download_persisted_selection(job, mapping, trips, directory)
                        elif recover_form and position == 1:
                            raw = source.saved_download(job, mapping, trips, directory, reviewed_form=reviewed_form)
                        else:
                            raw = source.saved_download(job, mapping, trips, directory)
                        if raw is None:
                            raise StopDay('No Verify PDF was produced; no upload attempted.')
                        item = prepare_pdf(raw, mapping, source.file_no, job, directory, require_review=mode == 'run')
                        items.append(item)
                        journal.update(job, items=items)
                        atomic_json(directory / "manifest.json", journal.get(job))
                    journal.update(job, status="PREPARED", in_progress=False, items=items)
                    if mode == "run":
                        bank.upload(job, items, directory)
                    journal.log("DONE", f"{job.serial}: {journal.get(job)['status']}; City Bank Save not clicked")
                    target_completed = True
                except VerifyNotFinished as error:
                    processed -= 1  # An unfinished Verify report does not consume --limit.
                    status = "SKIPPED_VERIFY_NOT_FINISHED"
                    journal.update(job, status=status, verify_status=error.status, reason=str(error), in_progress=False)
                    journal.log(status, f"{error} Returning to the City Bank queue.")
                    bank.page.bring_to_front()
                    bank.close_ur()
                except HoldFile as error:
                    record = journal.get(job)
                    attempts = record.get("uploads", [])
                    uncertain = record.get("source_save_uncertain", False)
                    status = "UNKNOWN_UPLOAD" if attempts else "SOURCE_SAVE_NEEDS_REVIEW" if uncertain else "NEEDS_REVIEW"
                    journal.update(job, status=status, reason=str(error), in_progress=False)
                    journal.log(status, str(error))
                except QuitDay:
                    journal.update(job, status="INTERRUPTED_REVIEW_CHECKPOINT", reason="Operator stopped", in_progress=False)
                    raise
                except StopDay as error:
                    journal.update(job, status="STOPPED_SAFETY", reason=str(error), in_progress=False)
                    journal.log("STOPPED_SAFETY", str(error))
                    raise
                except Exception as error:
                    # Keep exception type only: arbitrary upstream messages may contain tokens/URLs.
                    record = journal.get(job)
                    status = "UNKNOWN_UPLOAD" if record.get("uploads") else "FAILED"
                    journal.update(job, status=status, reason=f"{type(error).__name__}: inspect browser/evidence; no automatic retry", in_progress=False)
                    journal.log(status, "Operation failed; inspect browser/checkpoint. No retry performed.")
                    if bank.guard_violation or (source and source.guard_violation):
                        raise StopDay("A write guard blocked an unexpected operation.") from None
                finally:
                    atomic_json(directory / "manifest.json", journal.get(job))
                    journal.summary()
            journal.summary()
            counts: dict[str, int] = {}
            for record in journal.state['jobs'].values():
                state = record.get('status', 'UNKNOWN')
                counts[state] = counts.get(state, 0) + 1
            journal.log("SUMMARY", ", ".join(f"{state}={count}" for state, count in sorted(counts.items())) or "No requests")
            journal.log("SUMMARY", f"Results: {journal.directory / 'summary.csv'} ; checkpoint: {journal.path}")
            if serial and not target_completed:
                journal.log('TARGET_NOT_COMPLETED', f'{serial}: requested {mode} did not complete; see the status above.')
                return 2
            return 0
        except (KeyboardInterrupt, QuitDay):
            if inspect_recovery:
                journal.log('RECOVERY_CHECK_INTERRUPTED', 'Read-only verification was interrupted.')
            raise
        except Exception as error:
            if inspect_recovery:
                detail = str(error) if isinstance(error, (HoldFile, StopDay)) else type(error).__name__
                journal.log('RECOVERY_CHECK_FAILED', detail)
            raise
        finally:
            close_jobs = getattr(jobs, 'close', None)
            if callable(close_jobs):
                close_jobs()  # Closing an unfinished page iterator never advances it.
            journal.summary()
            browser.close()



def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mode", choices=("inspect", "prepare", "run"))
    parser.add_argument("--serial", type=requested_serial, help="Only process this full or abbreviated My Q file serial")
    parser.add_argument("--limit", type=int, help="Maximum eligible files to process after skips")
    recovery = parser.add_mutually_exclusive_group()
    recovery.add_argument('--reconcile-source-save', action='store_true',
                          help='Recheck an eligible legacy first Verify Save timeout before a supervised single-file attempt')
    recovery.add_argument('--resume-saved-selection', action='store_true',
                          help='Download an exact existing Verify selection without repeating the prior Save')
    recovery.add_argument('--recover-verify-form-stop', action='store_true',
                          help='Check an old Verify form stop in inspect mode, or review and approve correction in prepare/run mode')
    parser.add_argument('--probe-verify-export', action='store_true',
                        help='With inspect mode and --recover-verify-form-stop, test the export checkbox and block the browser Save request')
    parser.add_argument('--confirm-authorized', action='store_true',
                        help='With --resume-saved-selection, assert operator authority and approved network without the startup prompt')
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    if args.reconcile_source_save or args.resume_saved_selection or args.recover_verify_form_stop:
        modes = ('inspect', 'prepare', 'run') if args.recover_verify_form_stop else ('prepare', 'run')
        if not args.serial or args.serial.count('-') != 3 or args.mode not in modes:
            parser.error('Recovery requires a full --serial and explicit --mode ' + ' or '.join(modes))
    if args.probe_verify_export and (args.mode != 'inspect' or not args.recover_verify_form_stop):
        parser.error('--probe-verify-export requires --mode inspect and --recover-verify-form-stop')
    if args.confirm_authorized and not args.resume_saved_selection:
        parser.error('--confirm-authorized is only supported with --resume-saved-selection')
    try:
        factory = dependencies()
        return run_live(args, factory)
    except (QuitDay, KeyboardInterrupt):
        print("Stopped. No automatic retries; inspect daily checkpoints before resuming.", flush=True)
        return 130
    except (StopDay, HoldFile) as error:
        print("STOPPED:", str(error), flush=True)
        return 2
    except Exception as error:
        print(f"STOPPED: {type(error).__name__}. Inspect configuration/browser; credentials are intentionally not printed.", flush=True)
        return 2


if __name__ == "__main__":
    sys.exit(main())
