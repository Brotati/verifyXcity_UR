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
        if any(not item.get("visual_reviewed") or digest(Path(item["path"])) != item["sha256"] or Path(item["path"]).stat().st_size >= LIMIT for item in items):
            raise HoldFile("Final-file review, size or hash gate failed.")
        fields = self.open_fields(job)  # Recheck live identity, date, MIS and Report links.
        destinations = {f["id"]: f for f in fields}
        for item in items:
            if item["field_id"] not in destinations or destinations[item["field_id"]]["label"] != item["bank_label"]:
                raise HoldFile("Bank destination IDs/labels changed; mapping must be reviewed again.")
        if not confirm(f"Upload {len(items)} reviewed PDFs for {job.serial}? This sends real files; BANK SAVE WILL NOT BE CLICKED."):
            raise HoldFile("Upload declined by the operator.")
        for item in items:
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
                    self.frame.locator(f"[id={json.dumps(item['field_id'])}]").set_input_files(item["path"])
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


def protected_save_matches(payload: dict, expected: dict) -> bool:
    allowed = {"answers", "trip_id", "remarks", "external_remarks", "internal_remarks", "application_id", "bank_accounts", "is_verified", "attachment_ids", "_token"}
    if set(payload) - allowed:
        return False
    account = payload.get("bank_accounts")
    if isinstance(account, dict) and set(account) - set(expected.get("bank_accounts") or {}):
        return False
    return (payload.get("answers") == expected["answers"]
            and source_text(payload.get("remarks")) == expected["remarks"]
            and source_text(payload.get("external_remarks")) == expected["external_remarks"]
            and source_text(payload.get("internal_remarks")) == expected["internal_remarks"]
            and payload.get("is_verified") == expected["is_verified"]
            and protected_bank(payload.get("bank_accounts")) == expected["bank_accounts"])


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


def form_snapshot(modal: Any) -> list:
    return modal.evaluate("""el=>[...el.querySelectorAll('input:not([type=checkbox]),textarea,select,[role=switch]')].map((e,i)=>({
      index:i,name:e.name||'',type:e.type||e.getAttribute('role')||e.tagName,
      value:e.getAttribute('role')==='switch'?e.getAttribute('aria-checked'):(e.type==='radio'?e.checked:e.value)
    }))""")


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
    add("authorization", r"\bauthori[sz]ation letter\b|\bletter of authority\b|\bwithdrawal letter\b|\bstatement withdrawal\b|ক্ষমতাপত্র|অনুমতিপত্র", 8, True)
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
        self.session_expired = False
        self.page.on("response", self.observe_response)
        self.context.route("**/*", self.guard)

    def api_host(self, host: str | None) -> bool:
        origin = urlparse(self.cfg.verify).hostname
        return host in {origin, "api." + str(origin)}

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
        if self.save_expectation and self.api_host(parsed.hostname) and request.method in {"POST", "PUT", "PATCH"}:
            try:
                payload = request.post_data_json
                if isinstance(payload, dict) and isinstance(payload.get("payload"), dict):
                    payload = payload["payload"]
                expected = self.save_expectation
                valid = (str(payload.get("trip_id")) == expected["trip"]
                         and str(payload.get("application_id")) == expected["application"]
                         and set(map(str, payload.get("attachment_ids", []))) == expected["ids"]
                         and protected_save_matches(payload, expected["protected"])
                         and not expected["used"])
                if valid:
                    expected["used"] = True
                    route.fallback()
                    return
            except Exception:
                pass
        # Block analytics/background POSTs; only a confirmed selection Save may write after login.
        if self.api_host(parsed.hostname):
            self.guard_violation = True
        route.abort("blockedbyclient")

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

    def open_trip(self, trip_id: str) -> None:
        self.modal.get_by_text(f"Trip {trip_id}", exact=True).click()
        expect(self.modal).to_contain_text(re.compile(rf"\bTrip\s*#\s*{re.escape(trip_id)}(?!\d)"))
        self.page.wait_for_timeout(350)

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
        return self.modal.get_by_text(f"Trip {trip_id}", exact=True).locator("xpath=ancestor::*[.//input[@type='checkbox']][1]").locator("input[type=checkbox]").first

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
            if family in {'declaration', 'signature'}:
                candidates = applicant_trips
            else:
                kinds = ({'house', 'residence', 'residential'} if family == 'residence' else
                         {'bank', 'banking'} if family in {'statement', 'authorization'} else {'office', 'business'})
                candidates = [t for t in applicant_trips if kinds.intersection(norm(t['concern']).split())]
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
            if label:
                labeled = [(t, [a for a in t['attachments'] if a['label'].upper() == label]) for t in candidates]
                labeled = [(t, attachments) for t, attachments in labeled if attachments]
                if len(labeled) != 1 or (family == 'signature' and len(labeled[0][1]) != 1):
                    raise HoldFile('Missing/ambiguous source attachment labels for ' + field['label'])
                trip, chosen = labeled[0]
                match_count = len(chosen)
            else:
                if self.ocr is None:
                    raise StopDay('Local OCR must be available for content-based automatic mapping.')
                # Read the actual attachments, including generically labelled cards.
                # The matched report and trip already establish the applicant.
                ocr_cards = [(t, a) for t in candidates for a in t['attachments']]
                if not ocr_cards:
                    raise HoldFile(f"No attachments on the applicant's eligible Verify trips for {field['label']}; OCR did not run.")
                accepted_families = {'loi', 'salary'} if family == 'loi_or_salary' else {family}
                matches = []
                unreadable = 0
                bank_context_blocked = 0
                for candidate_trip, attachment in ocr_cards:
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
                    elif decision.get('content_family') in accepted_families:
                        bank_context_blocked += 1
                if unreadable:
                    self.journal.log('OCR_UNREADABLE', f"{field['label']}: {unreadable} of {len(ocr_cards)} attachment(s) could not be read.")
                if not matches:
                    if bank_context_blocked:
                        raise HoldFile(f"OCR identified {bank_context_blocked} candidate(s) for {field['label']}, but the required bank or account details did not match.")
                    raise HoldFile(f"OCR checked {len(ocr_cards) - unreadable} of {len(ocr_cards)} attachment(s) across the eligible Verify trips but none matched the document type for {field['label']}.")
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
            mapped_family = evidence[0]['family'] if evidence else family
            method = 'local_content_ocr' if evidence else 'exact_trip_attachment_rule'
            mapping = {'field_id': field['id'], 'bank_label': field['label'], 'family': mapped_family,
                       'trip_id': trip['id'], 'attachment_ids': [a['id'] for a in chosen],
                       'attachment_labels': [a['label'] for a in chosen],
                       'standalone': mapped_family in {'loi', 'declaration', 'salary', 'payslip', 'authorization'},
                       'mapping_method': method, 'matching_attachment_count': match_count, 'ocr_evidence': evidence}
            mappings.append(mapping)
            if evidence and match_count > 1:
                self.journal.log('AUTO_PICK', f"{field['label']}: selected attachment {chosen[0]['id']} from {match_count} document-type matches.")
            self.journal.log('AUTO_MAP', f"{field['label']} -> trip {trip['id']}, {len(chosen)} attachment(s), {method}: {mapped_family}")
        return mappings

    def saved_download(self, job: Job, mapping: dict, trips: list[dict], directory: Path) -> Path:
        if self.guard_violation:
            raise StopDay("Unexpected source write was blocked; investigate before saving selections.")
        trip_id = mapping["trip_id"]
        self.open_trip(trip_id)
        if not self.server:
            raise HoldFile("Cannot verify fresh source server state; source Save is disabled for safety.")
        baseline = next((t for t in self.server.get("trips", []) if str(t.get("id")) == trip_id), None)
        if baseline is None:
            raise HoldFile("Cannot snapshot the selected source trip before Save.")
        baseline_semantic = semantic_trip(baseline)
        baseline_ui = form_snapshot(self.modal)
        cards = self.cards()
        current_labels = {a['id']: a['label'] for a, _ in cards}
        all_current_ids = set(current_labels)
        expected_labels = dict(zip(mapping['attachment_ids'], mapping['attachment_labels'], strict=True))
        desired = set(expected_labels)
        if not desired or any(current_labels.get(item) != label for item, label in expected_labels.items()):
            raise HoldFile("Attachments changed after mapping.")
        persisted_ids = self.server.get("selected_attachment_ids") or []
        if not isinstance(persisted_ids, list):
            raise HoldFile("Saved attachment metadata has an unsupported shape; cannot safely Save.")
        unrelated = set(map(str, persisted_ids)) - all_current_ids
        expected_all = unrelated | desired
        for trip in trips:
            self.sidebar_box(trip["id"]).set_checked(trip["id"] == trip_id)
        for attachment, card in cards:
            card.locator("input[type=checkbox]").set_checked(attachment["id"] in desired)
        if form_snapshot(self.modal) != baseline_ui:
            raise HoldFile("Non-attachment form values changed before Save; refusing to submit.")
        record = self.journal.get(job)
        saves = record.setdefault("source_saves", [])
        saves.append({"trip_id": trip_id, "attachment_ids": sorted(desired), "status": "SAVE_ATTEMPT_STARTED"})
        self.journal.update(job, source_saves=saves, source_save_uncertain=True)
        protected = {"answers": baseline_semantic["answers"], "remarks": baseline_semantic["remarks"],
                     "is_verified": baseline_semantic["is_verified"],
                     "bank_accounts": baseline_semantic["bank_account"],
                     "external_remarks": source_text(self.server.get("external_remarks")),
                     "internal_remarks": source_text(self.server.get("internal_remarks"))}
        self.save_expectation = {"trip": trip_id, "application": str(self.server["id"]), "ids": expected_all,
                                 "protected": protected, "used": False}
        previous_version = self.server_version
        self.journal.log("VERIFY_SAVE", f"{job.serial}: saving confirmed attachment selection for trip {trip_id}")
        try:
            self.page.evaluate("window.__selectionSaveAllowed=true")
            with self.page.expect_response(lambda r: self.api_host(urlparse(r.url).hostname) and r.request.method in {"POST", "PUT", "PATCH"}, timeout=60000) as event:
                self.modal.get_by_role("button", name="Save", exact=True).click()
            response = event.value
            if not response.ok or not self.save_expectation["used"]:
                raise HoldFile("Verify Save was not positively acknowledged.")
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                if self.server_version > previous_version and self.server and set(map(str, self.server.get("selected_attachment_ids") or [])) == expected_all:
                    break
                self.page.wait_for_timeout(300)
            else:
                raise HoldFile("Saved attachment IDs were not confirmed in a fresh server response. Do not retry Save blindly.")
            after = next((t for t in self.server.get("trips", []) if str(t.get("id")) == trip_id), None)
            if (after is None or semantic_trip(after) != baseline_semantic
                    or source_text(self.server.get("external_remarks")) != protected["external_remarks"]
                    or source_text(self.server.get("internal_remarks")) != protected["internal_remarks"]):
                raise StopDay("Substantive Verify report data changed after Save; stop and investigate, do not auto-revert.")
            self.open_trip(trip_id)
            if form_snapshot(self.modal) != baseline_ui:
                raise StopDay("Verify form values changed after Save; stop for review.")
            saves[-1]["status"] = "SELECTION_SAVE_VERIFIED"
            self.journal.update(job, source_saves=saves, source_save_uncertain=False)
            self.journal.log("VERIFY_SAVE", f"{job.serial}: selection persisted; protected report values unchanged")
        finally:
            self.save_expectation = None
            self.page.evaluate("window.__selectionSaveAllowed=false")
        if self.guard_violation:
            raise StopDay("Unexpected source write blocked. Review before any further processing.")
        for trip in trips:
            self.sidebar_box(trip["id"]).set_checked(trip["id"] == trip_id)
        for attachment, card in self.cards():
            expect(card.locator("input[type=checkbox]")).to_be_checked(checked=attachment["id"] in desired)
        button = self.modal.get_by_role("button", name=re.compile(r"^Download Selected"))
        expect(button).to_contain_text("(1)")
        folder = Path(tempfile.mkdtemp(prefix="source_", dir=directory / "downloads"))
        path = folder / "verify_generated.pdf"
        self.journal.log("DOWNLOAD", f"{job.serial}: requesting native PDF for trip {trip_id}")
        with self.page.expect_download(timeout=120000) as event:
            button.click()
        download = event.value
        if download.failure():
            raise HoldFile("Verify native download failed; no retry performed.")
        download.save_as(path)
        with pdf.open(path) as document:
            if not document.is_pdf or document.needs_pass or len(document) < 2:
                raise HoldFile("Native PDF lacks attachment pages; refusing topsheet-only output.")
            text = " ".join(page.get_text() for page in document)
            if self.file_no not in text or norm(job.applicant) not in norm(text):
                raise HoldFile("Native PDF applicant/file mismatch or unreadable identity text.")
            headers = sum(page.get_text().lower().count("attachment") for page in list(document)[1:])
            if headers < len(desired) or trip_id not in text:
                raise HoldFile("Native attachment-header/count evidence is incomplete; inspect before proceeding.")
        return path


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
    if any(word in label for word in ("passport", "signature", "applicant photo")):
        return "signature"
    if "residence" in label or "residential" in label:
        return "residence"
    if "business" in label:
        return "business"
    if "office" in label:
        return "office"
    return "unknown"


def compress_pdf(raw: Path, target: Path, dpi: int, quality: int) -> None:
    with pdf.open(raw) as document:
        uses: dict[int, dict] = {}
        for page in document:
            for info in page.get_images(full=True):
                xref = info[0]
                rects = page.get_image_rects(xref)
                if not rects:
                    continue  # Resource-only references must not suppress later placements.
                full = max(r.get_area() for r in rects) > page.rect.get_area() * .55
                resolution = max(dpi, 200) if page.number == 0 else max(dpi, 160) if full else dpi
                q = max(quality, 85) if page.number == 0 else max(quality, 80) if full else quality
                use = uses.setdefault(xref, {"page": page.number, "mask": info[1], "width": 0., "height": 0., "quality": q})
                # A shared image can appear as a thumbnail and a larger scan.
                # Preserve enough pixels for its largest/highest-quality use.
                use["width"] = max(use["width"], max(r.width for r in rects) * resolution / 72)
                use["height"] = max(use["height"], max(r.height for r in rects) * resolution / 72)
                use["quality"] = max(use["quality"], q)
        for xref, use in uses.items():
            pixmap = pdf.Pixmap(document, xref)
            if pixmap.colorspace is None:
                continue
            if pixmap.colorspace.n > 3:
                pixmap = pdf.Pixmap(pdf.csRGB, pixmap)
            if use["mask"]:
                pixmap = pdf.Pixmap(pixmap, pdf.Pixmap(document, use["mask"]))
            scale = min(1, max(use["width"] / pixmap.width, use["height"] / pixmap.height))
            if scale < 1:
                pixmap = pdf.Pixmap(pixmap, max(1, round(pixmap.width * scale)), max(1, round(pixmap.height * scale)), None)
            owner = document[use["page"]]
            if pixmap.alpha:
                owner.replace_image(xref, pixmap=pixmap)
            else:
                owner.replace_image(xref, stream=pixmap.tobytes("jpeg", jpg_quality=use["quality"]))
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
    with pdf.open(raw) as source:
        print(f"Generated source: {raw} ({len(source)} pages)")
        if mapping["standalone"]:
            allowed = {norm(label) for label in mapping['attachment_labels']}
            first_attachment = None
            for index, page in enumerate(source):
                if index == 0:
                    continue
                text = page.get_text()
                headings = re.findall(r'Attachment\s*[-:]\s*([^\r\n]+)', text, re.I)
                detected = {norm(re.split(r'\bAttachment\b', heading, flags=re.I)[0]) for heading in headings}
                if detected - allowed:
                    raise HoldFile('Native export includes unrelated attachment types; standalone extraction held.')
                if detected and mapping['trip_id'] in text:
                    if first_attachment is None:
                        first_attachment = index
                elif first_attachment is not None and 'verification report' in norm(text):
                    raise HoldFile('Unexpected report sheet after attachment pages; no automatic extraction.')
            if first_attachment is None:
                raise HoldFile('Cannot identify generated document pages automatically; no manual page mapping requested.')
            selected = raw.parent / "standalone.pdf"
            with pdf.open() as extracted:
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
        for dpi, quality in ((160, 80), (140, 75), (120, 70), (110, 65), (100, 60)):
            trial = scratch / f"{dpi}_{quality}.pdf"
            compress_pdf(selected, trial, dpi, quality)
            if trial.stat().st_size < LIMIT:
                candidate = trial
                method = f"embedded-image compression {dpi} DPI / quality {quality} (document floors retained)"
                break
    if candidate.stat().st_size >= LIMIT:
        raise HoldFile("PDF cannot meet the size limit at allowed quality; no approved final file created.")
    with pdf.open(candidate) as document:
        if len(document) != count:
            raise HoldFile("Compression changed the number of pages.")
        text = " ".join(p.get_text() for p in document)
        if not mapping["standalone"] and (source_file not in text or norm(job.applicant) not in norm(text)):
            raise HoldFile("Final report identity text is missing.")
        for i, page in enumerate(document, 1):
            page.get_pixmap(matrix=pdf.Matrix(1, 1), alpha=False).save(preview_dir / f"{Path(name).stem}_page_{i}.png")
    # Only validated candidates enter final/; original/rejected files stay separate.
    final.write_bytes(candidate.read_bytes())
    item = {**mapping, "path": str(final), "raw": str(raw), "bytes": final.stat().st_size, "pages": count,
            "sha256": digest(final), "compression": method, "visual_reviewed": False}
    print(f"\nFINAL PDF: {final}\nPreviews: {preview_dir}\nSize: {item['bytes']} bytes; pages: {count}")
    if not require_review:
        print('Prepared locally; this PDF is not approved for bank upload.')
        return item
    if not confirm("Open/review every page. Are identity, all attachments, readability, orientation, and required applicant photo/signature/stamp correct?"):
        raise HoldFile("PDF visual review was declined. No upload authorized.")
    if digest(final) != item["sha256"]:
        raise HoldFile("PDF changed during review; regenerate and reapprove it.")
    item["visual_reviewed"] = True
    return item


def run_live(args: argparse.Namespace, playwright_factory: Any) -> int:
    cfg = Config.load()
    serial = args.serial
    scope = f"City Bank My Q, {serial} only" if serial else "City Bank My Q (no Request Date filter)"
    mode = args.mode
    if mode is None:
        print(f"Scope: {scope}")
        print("1. Inspect only (no Verify Save, downloads or bank uploads) [default]\n2. Prepare PDFs (writes Verify attachment selections)\n3. Prepare + upload reviewed PDFs (never City Bank Save)")
        choice = prompt("Choose 1, 2 or 3; Enter = 1:")
        mode = {"": "inspect", "1": "inspect", "2": "prepare", "3": "run"}.get(choice)
        if mode is None:
            raise StopDay("Invalid startup choice; nothing started.")
    print(f"DAILY RUNNER {VERSION}\nScope: {scope}; mode={mode}\nCITY BANK SAVE IS NEVER PERMITTED. Mapping uses local OCR; no external AI/OCR service.")
    authorization = (f"Confirm {serial} is operator-authorized and this is a bank-approved network" if serial else
                     "Confirm the My Q requests in scope, including older dates, are operator-authorized and this is a bank-approved network")
    if mode != 'inspect':
        authorization += "; authorize saving only the selected attachment choices in Verify"
    if not confirm(authorization + '?'):
        return 0
    journal = Journal(ROOT / "runs" / "daily" / today_dhaka().isoformat())  # Log date only.
    ocr = LocalOCR(cfg, journal) if mode != 'inspect' else None
    with playwright_factory() as p:
        try:
            browser = p.chromium.launch(headless=False)
        except Exception:
            raise StopDay("Chromium could not start. Run python -m playwright install chromium and use a desktop/display session.") from None
        bank = BankPortal(browser, cfg, journal)
        source = None
        jobs = None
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
                if decision == "SKIPPED_RECEIVED_FULL":
                    journal.update(job, status=decision, in_progress=False)
                    journal.log("SKIPPED", "MIS Received (Full), green")
                    continue
                if journal.blocked_resume(job):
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
                processed += 1
                directory = journal.directory / job.key / datetime.now().strftime("%H%M%S_%f")
                for name in ("downloads", "previews", "final"):
                    (directory / name).mkdir(parents=True, exist_ok=True, mode=0o700)
                journal.update(job, status="INSPECTING", directory=str(directory), in_progress=mode != "inspect", reason="",
                               items=[], mappings=[], fields=[], source_file=None, verify_status=None)
                try:
                    fields = bank.open_fields(job)
                    journal.update(job, fields=fields)
                    journal.log("UR", " | ".join(field["label"] for field in fields))
                    if mode == "inspect":
                        journal.update(job, status="INSPECTED", in_progress=False)
                        continue
                    if source is None:
                        source = VerifyPortal(browser, cfg, journal, ocr)
                        source.login()
                    trips = source.open_report(job)
                    journal.update(job, source_file=source.file_no, verify_status="Finished")
                    mappings = source.auto_mapping(fields, trips, directory)
                    journal.update(job, mappings=mappings)
                    if len(mappings) != len(fields):
                        raise HoldFile("Required package mapping is incomplete.")
                    journal.log('MAP', f"{job.serial}: all {len(mappings)} fields mapped automatically")
                    items = []
                    for position, mapping in enumerate(mappings, 1):
                        journal.log("PREPARE", f"{position}/{len(mappings)} {mapping['bank_label']} from trip {mapping['trip_id']}")
                        raw = source.saved_download(job, mapping, trips, directory)
                        item = prepare_pdf(raw, mapping, source.file_no, job, directory, require_review=mode == 'run')
                        items.append(item)
                        journal.update(job, items=items)
                        atomic_json(directory / "manifest.json", journal.get(job))
                    journal.update(job, status="PREPARED", in_progress=False, items=items)
                    if mode == "run":
                        bank.upload(job, items, directory)
                    journal.log("DONE", f"{job.serial}: {journal.get(job)['status']}; City Bank Save not clicked")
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
            return 0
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
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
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
