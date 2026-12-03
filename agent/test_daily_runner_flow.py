"""Run the standalone CLI from an exact My Q search to a synthetic bank upload.

Chromium routes every request to these fixtures and cannot resolve outside hosts.
No .env, real credentials, portal traffic or customer data is used.
"""
import base64
import json
import sys
import tempfile
import unittest
from contextlib import contextmanager, redirect_stdout
from datetime import date
from email import policy
from email.parser import BytesParser
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import daily_runner as runner

BANK = 'https://bank.example.invalid'
VERIFY = 'https://verify.example.invalid'
SERIAL = 'CA-2026-11-0000001'
FILE = 'VERIFY-0000001'
APPLICANT = 'Synthetic Test Applicant'
FIELD = 'report_upload_0_1'
LABEL = 'Business Address with Photo'
ATTACHMENT = '801'
DAY = date(2026, 11, 29)

LOGIN = '''<form onsubmit="event.preventDefault(); location.href=this.dataset.next" data-next="{next}">
  <input type="text"><input type="password"><button type="submit">Login</button>
</form>'''

QUEUE = '''
<button id="my_queue_btn">MY Q</button>
<input id="file_serial_no"><button id="grid_search">Search</button>
<div id="jqxgrid"></div>
<script>
  const columns = [
    {text:'File Serial No', datafield:'serial'}, {text:'Applicant Name', datafield:'applicant'},
    {text:'RRN', datafield:'rrn'}, {text:'Request Date', datafield:'request_date'},
    {text:'MIS Report Receive Status', cellsrenderer: () => ''}
  ];
  const found = {serial:'CA-2026-11-0000001', applicant:'Synthetic Test Applicant', rrn:'TEST-RRN',
                 request_date:'2026-11-29', boundindex:0};
  let rows = [];
  window.jQuery = () => ({jqxGrid(action, index) {
    if (action === 'columns') return {records:columns};
    if (action === 'getpaginginformation') return {pagenum:0, pagescount:1, pagesize:10, rowscount:rows.length};
    if (action === 'getdisplayrows') return rows;
    if (action === 'getrowdata') return rows[index];
  }});
  window.jQuery.fn = {jqxGrid:true};
  document.querySelector('#grid_search').onclick = async () => {
    const term = document.querySelector('#file_serial_no').value;
    const response = await fetch('/cpv-agency/myq', {method:'POST', body:new URLSearchParams({file_serial_no:term})});
    rows = (await response.json()).match ? [found] : [];
    document.querySelector('#jqxgrid').innerHTML = rows.length ?
      `<div role="row"><div role="gridcell" columnindex="0">${found.serial}</div>
       <div role="gridcell" columnindex="2">${found.rrn}</div><button onclick="ur()">UR</button></div>` : '';
  };
  function ur() {
    const frame = document.createElement('iframe');
    frame.name = 'pmbwidget'; frame.src = '/cpv-agency/ur'; frame.style = 'width:95%;height:400px';
    document.body.append(frame);
  }
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape') document.querySelector('iframe[name=pmbwidget]')?.remove();
  });
</script>'''

UR = f'''
<h2>{SERIAL}</h2><p>{APPLICANT}</p>
<table><tr><td>{LABEL}</td><td><input type="file" id="{FIELD}" onchange="upload(this)"></td></tr></table>
<button id="btnSave" onclick="fetch('/cpv-agency/save', {{method:'POST'}})">Save</button>
<script>
  async function upload(input) {{
    const data = new FormData();
    data.append('file', input.files[0]);
    data.append('agent_report', input.id);
    // Chromium routes can omit binary multipart bytes; capture the same File for hashing in the fixture.
    const bytes = new Uint8Array(await input.files[0].arrayBuffer());
    data.append('fixture_payload', btoa(String.fromCharCode(...bytes)));
    const response = await fetch('/cpv-agency/report_upload', {{method:'POST', body:data}});
    const result = await response.json();
    if (result.status !== 1) return;
    const link = document.createElement('a');
    link.id = 'file_spn_' + input.id; link.href = result.file_data.CPV_REPORT_FILE_URL;
    link.textContent = 'Uploaded report'; input.after(link);
  }}
</script>'''

REPORTS = '''
<input placeholder="Search files"><button>Search</button><table></table><section></section>
<script>
  const table = document.querySelector('table');
  const report = document.querySelector('section');
  const fields = `<input name="answer" value="yes"><textarea name="remarks">Unchanged</textarea>`;
  document.querySelector('button').onclick = async () => {
    const query = document.querySelector('input').value;
    const response = await fetch('/api/reports?search=' + encodeURIComponent(query));
    if (!(await response.json()).match) return;
    table.innerHTML = `<tr><td></td><td>Synthetic Test Applicant</td><td>VERIFY-0000001</td>
      <td>Finished</td><td></td><td>City Bank</td><td>42</td><td>2026-11-29</td><td></td>
      <td><button onclick="openReport()"><svg data-icon="file-text" width="15" height="15"></svg>Open</button></td></tr>`;
  };
  async function openReport() {
    const state = await (await fetch('/api/applications/7')).json();
    const persisted = state.selected_attachment_ids.includes('801');
    const cards = state.trips[0].attachments.map(({id, label}) =>
      `<div class="ant-col"><input type="checkbox" value="${id}" ${state.selected_attachment_ids.includes(id) ? 'checked' : ''}><p>${label}</p></div>`
    ).join('');
    report.innerHTML = `<div role="dialog" aria-label="Verify report">
      <h2>VERIFY-0000001</h2><button class="ant-modal-close" onclick="report.replaceChildren()">Close</button>
      <div><p>Applicant's Office</p><div><button onclick="showTrip()">Trip 42</button>
        <input type="checkbox" data-trip="42" onchange="toggleDownload(this)"></div></div>
      <article></article><button onclick="saveSelection()">Save</button>
      <button id="download" hidden onclick="downloadReport()">Download Selected (1)</button>
    </div>`;
    window.showTrip = () => {
      report.querySelector('article').innerHTML = '<h3>Office details — Trip # 42</h3><p>Current Trip # 42</p>' + fields + cards;
      if (persisted) { const field = report.querySelector('textarea'); field.parentElement.prepend(field); }
    };
  }
  function toggleDownload(box) { document.querySelector('#download').hidden = !box.checked; }
  function saveSelection() {
    const ids = [...report.querySelectorAll('.ant-col input:checked')].map(input => input.value);
    const trips = [...report.querySelectorAll('[data-trip]:checked')].map(input => input.dataset.trip);
    // The test-only header verifies that Save precedes the sidebar download tick.
    return fetch('/api/v2/applications/7/outcome', {method:'POST',
      headers:{'Content-Type':'application/json', 'X-Fixture-Ticked-Trips':trips.join(',')},
      body:JSON.stringify({application_id:7, trip_id:42, attachment_ids:ids, answers:{}, is_verified:1})});
  }
  async function downloadReport() {
    // Fetch through the fixture route before starting a local browser download.
    const trips = [...report.querySelectorAll('[data-trip]:checked')].map(input => input.dataset.trip);
    const response = await fetch('/export.pdf', {headers:{'X-Fixture-Ticked-Trips':trips.join(',')}});
    if (!response.ok) return;
    const a = document.createElement('a'); a.href = URL.createObjectURL(await response.blob());
    a.download = 'synthetic.pdf'; a.click();
  }
</script>'''


class DailyRunnerFlowTests(unittest.TestCase):
    def test_exact_search_to_verified_office_package_upload_with_no_bank_save(self):
        self.run_flow(recover_form=False, office_package=True)

    def test_supervised_recovery_from_legacy_form_stop_to_verified_upload(self):
        self.run_flow(recover_form=True)

    def test_diagnostic_checks_the_left_checkbox_and_blocks_an_otherwise_valid_save(self):
        self.run_flow(recover_form=True, probe_export=True)

    def test_missing_verify_report_page_blocks_city_bank_upload(self):
        self.run_flow(recover_form=False, missing_cover=True)

    def run_flow(self, *, recover_form, probe_export=False, missing_cover=False, office_package=False):
        playwright_factory = runner.dependencies()
        selected = [ATTACHMENT] if recover_form else []
        expected_cards = {ATTACHMENT: 'APPLICANT OFFICE'}
        field_page = UR
        if office_package:
            expected_cards.update({'802': 'APPLICANT OFFICE', '803': 'APPLICANT SIGN'})
            field_page = UR.replace(LABEL, 'Office Address/Passport Size Lab Print Photo/Signature')
        available_cards = dict(expected_cards)
        if office_package:
            available_cards['804'] = 'LOI'
        traffic = []
        unexpected = []
        uploads = []
        with runner.pdf.open() as doc:
            if not missing_cover:
                doc.new_page().insert_text((50, 50), f'Verification Report\nFile No: {FILE}\n'
                                           f'APPLICANT EMPLOYMENT OR BUSINESS DETAILS\n{APPLICANT}')
            for label in expected_cards.values():
                page = doc.new_page()
                page.insert_text((50, 50), f'Application ID :{FILE} - 42\nAttachment - {label}')
                if office_package and label == 'APPLICANT OFFICE':
                    pixels = runner.pdf.Pixmap(runner.pdf.csRGB, runner.pdf.IRect(0, 0, 22, 22), False)
                    pixels.clear_with(100)
                    page.insert_image(runner.pdf.Rect(50, 100, 250, 300), pixmap=pixels)
            source_pdf = doc.tobytes()

        def fixture(route):
            request = route.request
            parsed = urlparse(request.url)
            method, host, path = request.method, parsed.hostname, parsed.path
            traffic.append((method, host, path))
            if host == urlparse(BANK).hostname:
                pages = {'/': LOGIN.replace('{next}', '/cpv-agency'), '/cpv-agency': QUEUE, '/cpv-agency/ur': field_page}
                if method == 'GET' and path in pages:
                    return route.fulfill(content_type='text/html', body=pages[path])
                if method == 'POST' and path == '/cpv-agency/myq':
                    terms = parse_qs(request.post_data or '').get('file_serial_no')
                    return route.fulfill(json={'match': terms == [SERIAL]})
                if method == 'POST' and path == '/cpv-agency/report_upload':
                    multipart = BytesParser(policy=policy.default).parsebytes(
                        f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode() + request.post_data_buffer)
                    parts = {p.get_param('name', header='content-disposition'): p.get_payload(decode=True)
                             for p in multipart.iter_parts()}
                    uploads.append((parts['agent_report'].decode(), base64.b64decode(parts['fixture_payload'])))
                    return route.fulfill(json={'status': 1, 'file_data': {'CPV_REPORT_FILE_URL': BANK + '/receipt.pdf'}})
            if host == urlparse(VERIFY).hostname:
                pages = {'/login': LOGIN.replace('{next}', '/dashboard'), '/dashboard': '<h1>Dashboard</h1>', '/reports': REPORTS}
                if method == 'GET' and path in pages:
                    return route.fulfill(content_type='text/html', body=pages[path])
                if method == 'GET' and path == '/api/reports':
                    return route.fulfill(json={'match': parse_qs(parsed.query).get('search') == ['0000001']})
                if method == 'GET' and path == '/api/applications/7':
                    cards = [{'id': id_, 'label': label} for id_, label in available_cards.items()]
                    return route.fulfill(json={'id': 7, 'file_no': FILE, 'selected_attachment_ids': selected,
                                               'trips': [{'id': 42, 'is_verified': 1, 'attachments': cards}]})
                if method == 'POST' and path == '/api/v2/applications/7/outcome':
                    if request.headers.get('x-fixture-ticked-trips') != '':
                        return route.fulfill(status=409, json={'error': 'Save the attachments before ticking a trip'})
                    selected[:] = request.post_data_json['attachment_ids']
                    return route.fulfill(json={'status': 1})
                if method == 'GET' and path == '/export.pdf':
                    if selected != list(expected_cards) or request.headers.get('x-fixture-ticked-trips') != '42':
                        return route.fulfill(status=409, json={'error': 'Download requires the saved attachments and exact trip tick'})
                    return route.fulfill(content_type='application/pdf', body=source_pdf)
            unexpected.append((method, host, path))
            route.abort()

        def get_uploaded(url, **kwargs):
            if url != BANK + '/receipt.pdf' or not uploads:
                unexpected.append(('GET', url))
                raise AssertionError('Unexpected uploaded-file verification URL')
            return SimpleNamespace(ok=True, body=lambda: uploads[-1][1])

        @contextmanager
        def offline_browser():
            with playwright_factory() as playwright:
                launch = playwright.chromium.launch

                def isolated_launch(**kwargs):
                    browser = launch(headless=True, args=['--host-resolver-rules=MAP * ~NOTFOUND', '--disable-background-networking'])
                    new_context = browser.new_context

                    def isolated_context(**options):
                        context = new_context(**options)
                        context.route('**/*', fixture)
                        context.request.get = get_uploaded
                        return context

                    browser.new_context = isolated_context
                    return browser

                playwright.chromium.launch = isolated_launch
                yield playwright

        cfg = runner.Config(VERIFY, BANK, 'synthetic', 'synthetic', 'synthetic', 'synthetic')
        with tempfile.TemporaryDirectory() as tmp:
            output = StringIO()
            checkpoint = Path(tmp) / 'runs' / 'daily' / DAY.isoformat() / 'checkpoint.json'
            args = ['daily_runner.py', '--mode', 'inspect' if probe_export else 'run', '--serial', SERIAL]
            approvals = ['YES', 'YES', 'YES']
            if recover_form:
                args.append('--recover-verify-form-stop')
                approvals.append('YES')
                job = runner.Job(SERIAL, APPLICANT, 'TEST-RRN', DAY.isoformat(), '', [])
                runner.Journal(checkpoint.parent).update(
                    job, status='STOPPED_SAFETY', reason=runner.LEGACY_VERIFY_FORM_STOP, in_progress=False,
                    source_save_uncertain=True, source_file=FILE, verify_status='Finished', items=[],
                    source_saves=[{'status': 'SAVE_ATTEMPT_STARTED', 'trip_id': '42', 'attachment_ids': [ATTACHMENT]}] * 3)
            if probe_export:
                args.append('--probe-verify-export')
                approvals = ['YES']
                original = checkpoint.read_bytes()
            with (patch.object(sys, 'argv', args), patch.object(runner, 'ROOT', Path(tmp)),
                  patch.object(runner, 'today_dhaka', return_value=DAY),
                  patch.object(runner.Config, 'load', return_value=cfg), patch.object(runner, 'LocalOCR'),
                  patch.object(runner, 'dependencies', return_value=offline_browser),
                  patch('builtins.input', side_effect=approvals) as operator, redirect_stdout(output)):
                code = runner.main()
            self.assertTrue(checkpoint.is_file(), output.getvalue())
            record, = json.loads(checkpoint.read_text())['jobs'].values()
            evidence = f'{output.getvalue()}\n{record.get("reason")}\n{traffic}'
            if missing_cover:
                self.assertEqual(code, 2, evidence)
                self.assertEqual(record['status'], 'NEEDS_REVIEW', evidence)
                self.assertIn('Page 1 must be the Verify Verification Report', record['reason'])
                self.assertEqual(record['items'], [])
                self.assertIn(('GET', urlparse(VERIFY).hostname, '/export.pdf'), traffic)
                self.assertNotIn(('POST', urlparse(BANK).hostname, '/cpv-agency/report_upload'), traffic)
                self.assertEqual(uploads, [])
                self.assertEqual(unexpected, [])
                return
            self.assertEqual(code, 0, evidence)
            if probe_export:
                self.assertIn('VERIFY_CHECKBOX_PROBE: The exact left-hand box was checked and Download Selected (1) appeared', output.getvalue())
                self.assertIn('VERIFY_SAVE_PROBE: Intercepted without sending: the attachment IDs and protected fields matched', output.getvalue())
                self.assertEqual(checkpoint.read_bytes(), original)
                self.assertEqual([path for method, _, path in traffic if method != 'GET'], ['/cpv-agency/myq'])
                self.assertNotIn(('GET', urlparse(VERIFY).hostname, '/export.pdf'), traffic)
                self.assertEqual(uploads, [])
                self.assertEqual(unexpected, [])
                return
            self.assertEqual(record['status'], 'UPLOADED_NO_BANK_SAVE', evidence)
            self.assertEqual(record['source_saves'][-1]['status'], 'SELECTION_SAVE_VERIFIED')
            self.assertFalse(record['source_save_uncertain'])
            if recover_form:
                self.assertIn('Review the open Verify trip', operator.call_args_list[1].args[0])
                self.assertEqual([s['status'] for s in record['source_saves'][:-1]], ['SAVE_ATTEMPT_STARTED'] * 3)
                self.assertEqual(record['source_save_resume_history'][0]['original_reason'], runner.LEGACY_VERIFY_FORM_STOP)
            self.assertEqual(record['uploads'][0]['status'], 'HASH_VERIFIED_NO_BANK_SAVE')
            self.assertFalse(record['bank_save_clicked'])
            self.assertEqual(uploads, [(FIELD, Path(record['items'][0]['path']).read_bytes())])
            self.assertEqual(record['items'][0]['attachment_labels'], list(expected_cards.values()))
        self.assertEqual(selected, list(expected_cards))
        self.assertEqual([path for method, _, path in traffic if method != 'GET'], [
            '/cpv-agency/myq', '/api/v2/applications/7/outcome', '/cpv-agency/report_upload',
        ])
        self.assertEqual(unexpected, [])


if __name__ == '__main__':
    unittest.main()
