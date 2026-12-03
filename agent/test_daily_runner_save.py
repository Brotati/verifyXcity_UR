"""Offline regression tests for the Verify Save locator and timeout handling."""
import json
import tempfile
import unittest
from contextlib import contextmanager, nullcontext, redirect_stdout
from datetime import date
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pymupdf
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, sync_playwright

import daily_runner as runner


class VerifySaveButtonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        playwright = sync_playwright().start()
        cls.addClassCleanup(playwright.stop)
        cls.browser = playwright.chromium.launch(headless=True)
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.page = self.browser.new_page()
        self.addCleanup(self.page.close)
        self.page.route('**/*', lambda route: route.abort())
        self.portal = runner.VerifyPortal.__new__(runner.VerifyPortal)
        self.portal.page = self.page
        self.portal.modal = self.page.get_by_role('dialog')
        self.portal.journal = Mock()

    def test_preflight_finds_the_visible_caption_without_clicking_save(self):
        self.page.set_content('''
            <button>Save</button>
            <div role="dialog">
              <button hidden>Save</button>
              <button>Save draft</button>
              <button id="target" aria-label="Save changes" onclick="window.saveClicked = true"><span>Save</span></button>
            </div>
        ''')
        self.assertEqual(self.portal.modal.get_by_role('button', name='Save', exact=True).count(), 0)
        button = self.portal.ready_selection_save_button()
        self.assertEqual(button.get_attribute('id'), 'target')
        self.assertFalse(self.page.evaluate('Boolean(window.saveClicked)'))

    def test_preflight_refuses_two_visible_save_buttons(self):
        self.page.set_content('''
            <div role="dialog">
              <button onclick="window.saveClicked = true">Save</button>
              <button onclick="window.saveClicked = true">Save</button>
            </div>
        ''')
        with self.assertRaisesRegex(runner.HoldFile, 'not uniquely clickable'):
            self.portal.ready_selection_save_button()
        self.assertFalse(self.page.evaluate('Boolean(window.saveClicked)'))

    def test_trip_details_accept_longer_labels_and_duplicate_markers_but_ignore_hidden_trips(self):
        self.page.set_content('''
            <div role="dialog">
              <button onclick="document.querySelector('section').hidden = false">Trip 42</button>
              <section hidden>
                <h3>Office details — Trip <span>#</span><strong>42</strong></h3>
                <p>Current Trip # 42</p><p hidden>Trip # 7</p>
              </section>
            </div>
        ''')
        self.portal.open_trip('42', detail_timeout=2)

    def test_trip_details_reject_a_wrong_or_ambiguous_visible_trip(self):
        for other_markers in ('<p>Trip # 420</p>', '<p>Trip # 42</p><p>Trip # 7</p>'):
            with self.subTest(other_markers=other_markers):
                self.page.set_content(f'''
                    <div role="dialog">
                      <button onclick="document.querySelector('section').hidden = false">Trip 42</button>
                      <section hidden>{other_markers}</section>
                    </div>
                ''')
                with self.assertRaisesRegex(runner.HoldFile, 'conflicting trip IDs'):
                    self.portal.open_trip('42', detail_timeout=0)

    def test_export_ticks_the_left_checkbox_not_the_highlight_or_attachment_cards(self):
        self.page.set_content('''
            <div role="dialog">
              <aside>
                <div aria-selected="true"><input id="house" type="checkbox" checked><span>House</span><small>Trip 42</small></div>
                <div><input id="office" type="checkbox"><span>Office</span><small>Trip 43</small></div>
                <div><input id="bank" type="checkbox" checked><span>Bank</span><small>Trip 44</small></div>
              </aside>
              <article><input id="attachment" type="checkbox" checked></article>
            </div>
        ''')
        self.portal.set_download_trip('43', [{'id': '42'}, {'id': '43'}, {'id': '44'}])
        self.assertFalse(self.page.locator('#house').is_checked())
        self.assertTrue(self.page.locator('#office').is_checked())
        self.assertFalse(self.page.locator('#bank').is_checked())
        self.assertTrue(self.page.locator('#attachment').is_checked())

    def test_ambiguous_left_checkbox_is_never_guessed(self):
        self.page.set_content('''
            <div role="dialog"><aside><div>
              <small>Trip 42</small><input type="checkbox"><input type="checkbox">
            </div></aside></div>
        ''')
        with self.assertRaisesRegex(runner.HoldFile, 'missing or ambiguous'):
            self.portal.set_download_trip('42', [{'id': '42'}])
        self.assertEqual(self.page.locator('input:checked').count(), 0)

    def test_form_comparison_ignores_reordering_and_attachment_checkboxes(self):
        self.page.set_content('''
            <div role="dialog">
              <input name="answer" value="yes">
              <label for="remarks">Remarks</label><textarea id="remarks">unchanged</textarea>
              <input type="radio" name="verified" value="yes" checked>
              <input type="radio" name="verified" value="no">
              <button type="button" role="switch" aria-label="Flag" aria-checked="true"></button>
              <input type="checkbox" id="attachment">
            </div>
        ''')
        before = runner.form_snapshot(self.portal.modal)
        self.assertIsNotNone(before)
        self.portal.modal.evaluate('''el => {
          el.prepend(...[...el.children].reverse());
          el.querySelector('#attachment').checked = true;
        }''')
        self.assertEqual(runner.form_snapshot(self.portal.modal), before)
        self.portal.modal.locator('input[value="no"]').check()
        self.assertNotEqual(runner.form_snapshot(self.portal.modal), before)
        self.portal.modal.locator('input[type="radio"][value="yes"]').check()
        self.portal.modal.get_by_role('switch').evaluate('el => el.setAttribute("aria-checked", "false")')
        self.assertNotEqual(runner.form_snapshot(self.portal.modal), before)

    def test_form_comparison_ignores_answer_row_ids_that_verify_save_regenerates(self):
        form = '''<div role="dialog">
              <input type="radio" name="type_of_profession-{id}" value="service" {service}>
              <input type="radio" name="type_of_profession-{id}" value="business" {business}>
              <input id="business_service_length-{id}_years" value="5">
            </div>'''
        self.page.set_content(form.format(id=9549761, service='checked', business=''))
        before = runner.form_snapshot(self.portal.modal)
        self.page.set_content(form.format(id=9562003, service='checked', business=''))
        self.assertEqual(runner.form_snapshot(self.portal.modal), before)
        self.page.set_content(form.format(id=9562003, service='', business='checked'))
        self.assertNotEqual(runner.form_snapshot(self.portal.modal), before)

    def test_waits_through_loading_and_intermediate_values_after_reload(self):
        self.page.set_content('''<div role="dialog"><textarea name="remarks">expected</textarea></div>''')
        before = self.portal.stable_form_snapshot(timeout=2)
        self.page.set_content('''
            <div role="dialog" aria-busy="true"><textarea name="remarks">expected</textarea></div>
            <script>
              const dialog = document.querySelector('[role=dialog]');
              const field = dialog.querySelector('textarea');
              setTimeout(() => { field.value = ''; dialog.removeAttribute('aria-busy'); }, 600);
              setTimeout(() => { field.value = 'expected'; }, 1400);
            </script>
        ''')
        self.assertIsNone(runner.form_snapshot(self.portal.modal))
        self.assertEqual(self.portal.stable_form_snapshot(before, timeout=4), before)
        self.assertEqual(self.portal.modal.locator('textarea').input_value(), 'expected')

    def test_real_value_changes_are_reported_without_field_names_or_values(self):
        self.page.set_content('''<div role="dialog"><textarea aria-label="private label">private value</textarea></div>''')
        before = runner.form_snapshot(self.portal.modal)
        self.portal.modal.locator('textarea').fill('different private value')
        with self.assertRaisesRegex(runner.StopDay, r'Protected control group #1 \(textarea\).*different value') as error:
            self.portal.stable_form_snapshot(before, timeout=0)
        self.assertNotIn('private', str(error.exception))

    def test_missing_fields_and_swapped_ambiguous_values_do_not_match(self):
        self.page.set_content('''
            <div role="dialog"><input value="one"><input value="two"><select name="status"><option>OK</option></select></div>
        ''')
        before = runner.form_snapshot(self.portal.modal)
        self.portal.modal.evaluate('el => el.prepend(el.children[1])')
        self.assertNotEqual(runner.form_snapshot(self.portal.modal), before)
        self.portal.modal.evaluate('el => { el.prepend(el.children[1]); el.querySelector("select").remove(); }')
        detail = runner.form_snapshot_difference(before, runner.form_snapshot(self.portal.modal))
        self.assertIn('(select-one) was missing', detail)


class VerifySaveCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.portal = runner.VerifyPortal.__new__(runner.VerifyPortal)
        self.portal.guard_violation = False
        self.portal.save_expectation = None
        self.portal.file_no = 'source-1'
        self.portal.server_version = 1
        self.portal.server = {'id': 'app-1', 'trips': [{'id': 'trip-1', 'is_verified': 1}], 'selected_attachment_ids': []}
        self.portal.open_trip = Mock()
        self.portal.modal = Mock()
        self.portal.cards = Mock(return_value=[({'id': 'doc-1', 'label': 'APPLICANT OFFICE'}, Mock())])
        self.attachment_box = self.portal.cards.return_value[0][1].locator.return_value
        self.attachment_box.is_checked.return_value = True
        self.portal.sidebar_box = Mock()
        self.portal.sidebar_box.return_value.count.return_value = 1
        self.portal.sidebar_box.return_value.is_checked.return_value = False
        self.portal.journal = Mock()
        self.portal.journal.get.return_value = {}
        self.portal.page = Mock()
        self.portal.ready_selection_save_button = Mock()
        self.job = runner.Job('CA-0001', 'Casey Example', 'RRN-001', '2026-11-29', '', [])
        self.mapping = {'trip_id': 'trip-1', 'attachment_ids': ['doc-1'], 'attachment_labels': ['APPLICANT OFFICE']}
        self.trips = [{'id': 'trip-1'}]
        self.field_key = ('textarea', 'name', 'remarks', '')
        self.snapshot = {self.field_key: ['original value']}

    def save(self):
        with patch.object(runner, 'form_snapshot', return_value=self.snapshot):
            self.portal.saved_download(self.job, self.mapping, self.trips, Path('unused'))

    def test_preflight_failure_does_not_record_or_arm_a_save(self):
        self.portal.ready_selection_save_button.side_effect = runner.HoldFile('not clickable')
        with self.assertRaisesRegex(runner.HoldFile, 'not clickable'):
            self.save()
        self.portal.journal.update.assert_not_called()
        self.portal.page.expect_response.assert_not_called()
        self.portal.page.evaluate.assert_not_called()
        self.assertIsNone(self.portal.save_expectation)

    def test_branch_answer_that_differs_from_bank_account_holds_before_save(self):
        # Verify's Save copies the Branch Name answer into the bank account, so a mismatch would be overwritten.
        trip = self.portal.server['trips'][0]
        trip['question_answers'] = {'branch_name': {'answers': {'branch_name': 'Gulshan Branch'}}}
        for branch, held in (('Gulshan', True), ('Gulshan Branch', False)):
            with self.subTest(branch=branch):
                trip['bank_account'] = {'id': 1, 'bank_name': 'Example Bank', 'branch_name': branch, 'task_id': 9}
                self.portal.ready_selection_save_button = Mock(side_effect=runner.HoldFile('preflight reached'))
                with self.assertRaisesRegex(runner.HoldFile, 'Branch Name' if held else 'preflight reached'):
                    self.save()
                self.portal.journal.update.assert_not_called()
                self.portal.page.expect_response.assert_not_called()

    def test_reports_click_and_response_timeouts_separately_and_keeps_attempt_uncertain(self):
        @contextmanager
        def timeout_waiting_for_response():
            yield Mock()
            raise PlaywrightTimeoutError('upstream response details')

        for stage, response, error, reason in (
            ('click', nullcontext(Mock()), PlaywrightTimeoutError('upstream click details'), 'Timed out clicking Verify Save'),
            ('response', timeout_waiting_for_response(), None, 'Verify Save did not return a response'),
        ):
            with self.subTest(stage=stage):
                self.setUp()
                self.portal.page.expect_response.return_value = response
                self.portal.ready_selection_save_button.return_value.click.side_effect = error
                with self.assertRaisesRegex(runner.HoldFile, reason) as failure:
                    self.save()
                self.assertNotIn('upstream', str(failure.exception))
                self.assertTrue(self.portal.journal.update.call_args.kwargs['source_save_uncertain'])
                self.assertIsNone(self.portal.save_expectation)
                self.portal.page.evaluate.assert_called_with('window.__selectionSaveAllowed=false')

    def test_value_change_while_staging_refuses_to_send_save(self):
        changed = {self.field_key: ['changed value']}
        with patch.object(runner, 'form_snapshot', side_effect=[self.snapshot] * 3 + [changed]):
            with self.assertRaisesRegex(runner.HoldFile, 'different value'):
                self.portal.saved_download(self.job, self.mapping, self.trips, Path('unused'))
        self.portal.page.expect_response.assert_not_called()
        self.portal.journal.update.assert_not_called()

    def test_persistent_form_change_blocks_download_even_with_confirmed_server_selection(self):
        def click_save(**kwargs):
            self.portal.save_expectation['used'] = True

        def reopen(job):
            self.portal.server_version += 1
            self.portal.server['selected_attachment_ids'] = ['doc-1']
            return self.trips

        self.portal.ready_selection_save_button.return_value.click.side_effect = click_save
        self.portal.page.expect_response.return_value = nullcontext(SimpleNamespace(value=SimpleNamespace(ok=True)))
        self.portal.open_report = Mock(side_effect=reopen)
        self.portal.download_persisted_selection = Mock()
        wait = self.portal.stable_form_snapshot
        self.portal.stable_form_snapshot = lambda baseline=None: wait(baseline, timeout=1 if baseline is None else 0)
        changed = {self.field_key: ['changed value']}
        with patch.object(runner, 'form_snapshot', side_effect=[self.snapshot] * 4 + [changed]):
            with self.assertRaisesRegex(runner.StopDay, 'different value'):
                self.portal.saved_download(self.job, self.mapping, self.trips, Path('unused'))
        self.portal.ready_selection_save_button.return_value.click.assert_called_once()
        self.portal.download_persisted_selection.assert_not_called()
        self.assertTrue(self.portal.journal.update.call_args.kwargs['source_save_uncertain'])

    def test_recovery_refuses_to_save_if_the_reviewed_form_changed(self):
        reviewed = {self.field_key: ['different reviewed value']}
        self.portal.server['selected_attachment_ids'] = ['doc-1']
        with patch.object(runner, 'form_snapshot', return_value=self.snapshot):
            reviewed_state = self.portal.recovery_form_state('trip-1', form=reviewed)
            with self.assertRaisesRegex(runner.HoldFile, 'changed after operator review'):
                self.portal.saved_download(self.job, self.mapping, self.trips, Path('unused'), reviewed_form=reviewed_state)
        self.attachment_box.set_checked.assert_not_called()
        self.portal.journal.update.assert_not_called()
        self.portal.page.expect_response.assert_not_called()

    def test_attachment_selection_that_does_not_stick_blocks_save(self):
        self.attachment_box.is_checked.return_value = False
        with self.assertRaisesRegex(runner.HoldFile, 'did not keep the intended attachment cards selected'):
            self.save()
        self.portal.journal.update.assert_not_called()
        self.portal.page.expect_response.assert_not_called()

    def test_trip_checkbox_that_stays_checked_blocks_save(self):
        self.portal.sidebar_box.return_value.is_checked.return_value = True
        with self.assertRaisesRegex(runner.HoldFile, 'did not clear the left-hand trip checkboxes'):
            self.save()
        self.portal.page.expect_response.assert_not_called()

    def test_saves_attachments_before_ticking_only_the_export_trip(self):
        for persisted in (['doc-1'], ['doc-1', 'other-doc'], ['other-doc']):
            with self.subTest(persisted=persisted), tempfile.TemporaryDirectory() as tmp:
                self.setUp()
                directory = Path(tmp)
                (directory / 'downloads').mkdir()
                self.trips.append({'id': 'trip-2', 'attachments': [{'id': 'other-doc'}]})
                self.portal.server['selected_attachment_ids'] = ['other-doc']
                order = []
                self.attachment_box.set_checked.side_effect = lambda selected: order.append(('card', selected))
                before_reload = [('card', True), ('trip-1', False), ('trip-2', False), 'save', 'reload', 'verify']
                self.portal.page.expect_response.return_value = nullcontext(SimpleNamespace(value=SimpleNamespace(ok=True)))

                def click_save(**kwargs):
                    order.append('save')
                    self.assertEqual(self.portal.save_expectation['ids'], {'doc-1'})
                    self.portal.save_expectation['used'] = True

                self.portal.ready_selection_save_button.return_value.click.side_effect = click_save
                self.portal.page.reload.side_effect = lambda **kwargs: order.append('reload')

                def reopen(job):
                    self.assertIsNone(self.portal.save_expectation)
                    order.append('verify')
                    self.portal.server_version += 1
                    self.portal.server['selected_attachment_ids'] = persisted
                    return self.trips

                self.portal.open_report = Mock(side_effect=reopen)

                def sidebar(trip_id):
                    box = Mock()
                    box.count.return_value = 1

                    def set_checked(checked, **kwargs):
                        order.append((trip_id, checked))
                        box.is_checked.return_value = checked

                    box.set_checked.side_effect = set_checked
                    return box

                self.portal.sidebar_box.side_effect = sidebar
                self.portal.modal.locator.return_value.filter.return_value.click.side_effect = lambda: order.append('download')

                def download_pdf(path):
                    with pymupdf.open() as doc:
                        doc.new_page().insert_text((50, 50), 'Verification Report\nFile No: source-1\nCasey Example')
                        doc.new_page().insert_text((50, 50), 'Trip trip-1\nAttachment: APPLICANT OFFICE')
                        doc.save(path)

                download = Mock(save_as=download_pdf)
                download.failure.return_value = None
                self.portal.page.expect_download.return_value = nullcontext(SimpleNamespace(value=download))
                with patch.multiple(runner, form_snapshot=Mock(return_value=self.snapshot), expect=Mock(), pdf=pymupdf):
                    if 'doc-1' in persisted:
                        path = self.portal.saved_download(self.job, self.mapping, self.trips, directory)
                        self.assertTrue(path.exists())
                        self.assertFalse(self.portal.journal.update.call_args.kwargs['source_save_uncertain'])
                        self.assertEqual(order, before_reload + [('trip-2', False), ('trip-1', True), 'download'])
                        self.portal.page.expect_download.assert_called_once_with(timeout=300000)
                    else:
                        with self.assertRaisesRegex(runner.HoldFile, 'not confirmed after reload'):
                            self.portal.saved_download(self.job, self.mapping, self.trips, directory)
                        self.assertTrue(self.portal.journal.update.call_args.kwargs['source_save_uncertain'])
                        self.assertEqual(order, before_reload)
                        self.portal.page.expect_download.assert_not_called()


class VerifySaveReconciliationTests(unittest.TestCase):
    today = date(2026, 11, 29)
    job = runner.Job('CA-2026-11-0001', 'Casey Example', 'RRN-001', today.isoformat(), '', [])
    trip = {'id': 'trip-1', 'concern': "Applicant's Office", 'attachments': [{'id': 'doc-1', 'label': 'APPLICANT OFFICE'}]}
    mapping = {'trip_id': 'trip-1', 'bank_label': 'Business Address',
               'attachment_ids': ['doc-1'], 'attachment_labels': ['APPLICANT OFFICE']}

    def legacy(self, root, **overrides):
        journal = runner.Journal(root)
        failed = dict(status='FAILED', reason='TimeoutError: inspect browser/evidence; no automatic retry',
                      in_progress=False, source_save_uncertain=True, source_file='source-1', verify_status='Finished',
                      items=[], mappings=[self.mapping],
                      source_saves=[dict(status='SAVE_ATTEMPT_STARTED', trip_id='trip-1', attachment_ids=['doc-1'])])
        journal.update(self.job, **(failed | overrides))
        return journal

    def test_form_stop_recovery_rejects_an_upload_attempt_or_a_different_safety_stop(self):
        for overrides in ({'uploads': [{'status': 'ATTEMPT_STARTED'}]},
                          {'reason': 'Substantive Verify report data changed after Save; stop and investigate, do not auto-revert.'}):
            with self.subTest(overrides=overrides), tempfile.TemporaryDirectory() as tmp:
                state = dict(status='STOPPED_SAFETY', reason=runner.LEGACY_VERIFY_FORM_STOP) | overrides
                journal = self.legacy(Path(tmp) / self.today.isoformat(), **state)
                original = journal.path.read_bytes()
                with self.assertRaisesRegex(runner.HoldFile, 'not eligible'):
                    journal.saved_selection_for_resume(self.job, form_stop=True)
                self.assertEqual(journal.path.read_bytes(), original)

    def test_form_stop_recovery_can_recheck_only_a_proven_unsent_followup_to_the_review(self):
        review = {'kind': runner.REVIEWED_TRIP_RECOVERY, 'original_reason': runner.LEGACY_VERIFY_FORM_STOP}
        with tempfile.TemporaryDirectory() as tmp:
            journal = self.legacy(Path(tmp) / self.today.isoformat(), status='SOURCE_SAVE_NEEDS_REVIEW',
                                  reason=runner.VERIFY_SAVE_BLOCKED_BEFORE_SEND)
            with self.assertRaisesRegex(runner.HoldFile, 'not eligible'):
                journal.saved_selection_for_resume(self.job, form_stop=True)
            journal.update(self.job, source_save_resume_history=[review])
            self.assertTrue(journal.saved_selection_for_resume(self.job, form_stop=True)[1]['source_save_uncertain'])
            journal.update(self.job, reason='Verify Save did not return a response; reconcile the selection before retrying.')
            with self.assertRaisesRegex(runner.HoldFile, 'not eligible'):
                journal.saved_selection_for_resume(self.job, form_stop=True)

    def test_declining_review_keeps_the_original_hold_and_does_not_write_to_either_portal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'runs' / 'daily' / self.today.isoformat()
            journal = self.legacy(root, status='STOPPED_SAFETY', reason=runner.LEGACY_VERIFY_FORM_STOP)
            original = journal.path.read_bytes()
            bank = Mock(queue_current_page=1, queue_pages=1, queue_total=1, guard_violation=False)
            bank.find_requested_job.return_value = self.job
            bank.open_fields.return_value = [{'label': 'Business Address'}]
            source = Mock(guard_violation=False)
            source.open_report.return_value = [self.trip]
            source.auto_mapping.return_value = [self.mapping]
            source.verify_saved_resume.return_value = True
            args = SimpleNamespace(mode='run', serial=self.job.serial, limit=None, recover_verify_form_stop=True)
            with patch.multiple(runner, ROOT=Path(tmp), today_dhaka=Mock(return_value=self.today), Config=Mock(),
                                LocalOCR=Mock(), BankPortal=Mock(return_value=bank), VerifyPortal=Mock(return_value=source),
                                confirm=Mock(side_effect=[True, False])), redirect_stdout(StringIO()):
                with self.assertRaisesRegex(runner.HoldFile, 'recovery was not approved'):
                    runner.run_live(args, lambda: nullcontext(Mock()))
            self.assertEqual(journal.path.read_bytes(), original)
            source.saved_download.assert_not_called()
            source.download_persisted_selection.assert_not_called()
            bank.upload.assert_not_called()

    def test_read_only_recovery_check_never_writes_and_retains_safe_error_details(self):
        for failure in (False, True):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / 'runs' / 'daily' / self.today.isoformat()
                journal = self.legacy(root, status='STOPPED_SAFETY', reason=runner.LEGACY_VERIFY_FORM_STOP)
                original = journal.path.read_bytes()
                bank = Mock(queue_current_page=1, queue_pages=1, queue_total=1, guard_violation=False)
                bank.find_requested_job.return_value = self.job
                bank.open_fields.return_value = [{'label': 'Business Address'}]
                source = Mock(guard_violation=False)
                source.open_report.return_value = [self.trip]
                if failure:
                    source.open_report.side_effect = AssertionError('private locator output')
                source.auto_mapping.return_value = [self.mapping]
                source.verify_saved_resume.return_value = True
                args = SimpleNamespace(mode='inspect', serial=self.job.serial, limit=None, recover_verify_form_stop=True)
                authorized = Mock(return_value=True)
                with patch.multiple(runner, ROOT=Path(tmp), today_dhaka=Mock(return_value=self.today), Config=Mock(),
                                    LocalOCR=Mock(), BankPortal=Mock(return_value=bank), VerifyPortal=Mock(return_value=source),
                                    confirm=authorized), redirect_stdout(StringIO()):
                    if failure:
                        with self.assertRaisesRegex(runner.HoldFile, 'opening the Verify report.*AssertionError'):
                            runner.run_live(args, lambda: nullcontext(Mock()))
                    else:
                        self.assertEqual(runner.run_live(args, lambda: nullcontext(Mock())), 0)
                    authorized.assert_called_once()
                self.assertEqual(journal.path.read_bytes(), original)
                source.saved_download.assert_not_called()
                source.download_persisted_selection.assert_not_called()
                bank.upload.assert_not_called()
                log = (root / 'terminal.log').read_text()
                self.assertIn('RESUME_ERROR' if failure else 'RECOVERY_CHECK_OK', log)
                self.assertNotIn('private locator output', log)

    def test_existing_upload_or_newer_save_failure_does_not_qualify(self):
        for overrides in ({'uploads': [{'status': 'ATTEMPT_STARTED'}]}, {'status': 'SOURCE_SAVE_NEEDS_REVIEW'},
                          {'in_progress': True}, {'items': [{'path': 'prior.pdf'}]}):
            with self.subTest(overrides=overrides), tempfile.TemporaryDirectory() as tmp:
                journal = self.legacy(Path(tmp) / self.today.isoformat(), **overrides)
                original = journal.path.read_bytes()
                with self.assertRaisesRegex(runner.HoldFile, 'remains blocked'):
                    journal.legacy_save_for_reconciliation(self.job)
                self.assertEqual(journal.path.read_bytes(), original)
                self.assertTrue(journal.blocked_resume(self.job))

    def test_live_check_requires_same_trip_with_no_persisted_selection_and_old_locator_absent(self):
        for selected, old_count in (([], 0), (['doc-1'], 0), ([], 1), (None, 0)):
            with self.subTest(selected=selected, old_count=old_count), tempfile.TemporaryDirectory() as tmp:
                journal = self.legacy(Path(tmp) / self.today.isoformat())
                port = Mock(guard_violation=False, file_no='source-1', server={'selected_attachment_ids': selected})
                port.cards.return_value = [(self.trip['attachments'][0], Mock())]
                port.modal.get_by_role.return_value.count.return_value = old_count
                if selected == [] and old_count == 0:
                    runner.VerifyPortal.check_legacy_save_reconciliation(port, journal.get(self.job), [self.trip])
                    port.ready_selection_save_button.assert_called_once_with()
                else:
                    with self.assertRaisesRegex(runner.HoldFile, 'no retry authorized'):
                        runner.VerifyPortal.check_legacy_save_reconciliation(port, journal.get(self.job), [self.trip])
                    port.ready_selection_save_button.assert_not_called()
                port.page.evaluate.assert_not_called()

    def test_supervised_recovery_preserves_original_attempt_and_does_not_continue_without_consent(self):
        for authorized in (False, True):
            with self.subTest(authorized=authorized), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / 'runs' / 'daily' / self.today.isoformat()
                journal = self.legacy(root)
                original = journal.get(self.job)['source_saves']
                bank = Mock(queue_current_page=1, queue_pages=1, queue_total=1, guard_violation=False)
                bank.find_requested_job.return_value = self.job
                bank.open_fields.return_value = [{'label': 'Business Address'}]
                source = Mock(file_no='source-1', guard_violation=False)
                source.open_report.return_value = [self.trip]
                source.auto_mapping.return_value = [self.mapping]
                source.saved_download.return_value = Path('synthetic.pdf')
                args = SimpleNamespace(mode='prepare', serial=self.job.serial, limit=1, reconcile_source_save=True)
                with patch.multiple(runner, ROOT=Path(tmp), today_dhaka=Mock(return_value=self.today), Config=Mock(),
                                    LocalOCR=Mock(), BankPortal=Mock(return_value=bank), VerifyPortal=Mock(return_value=source),
                                    confirm=Mock(side_effect=[True, authorized]), prepare_pdf=Mock(return_value={})), redirect_stdout(StringIO()):
                    self.assertEqual(runner.run_live(args, lambda: nullcontext(Mock())), 0)
                record = runner.Journal(root).get(self.job)
                self.assertEqual(record['source_saves'], original)
                if authorized:
                    self.assertEqual(record['status'], 'PREPARED')
                    self.assertEqual(record['source_save_reconciliation']['original_attempt'], original[0])
                    self.assertFalse(record['source_save_uncertain'])
                    self.assertEqual(source.check_legacy_save_reconciliation.call_count, 2)
                    source.saved_download.assert_called_once()
                else:
                    self.assertTrue(record['source_save_uncertain'])
                    self.assertNotIn('source_save_reconciliation', record)
                    source.saved_download.assert_not_called()
                bank.upload.assert_not_called()

    def test_resume_distinguishes_exact_selection_extras_and_incomplete_selection(self):
        trip = self.trip | {'attachments': self.trip['attachments'] + [{'id': 'doc-2', 'label': 'APPLICANT SIGN'}]}
        for persisted, exact in ((['doc-1'], True), (['doc-1', 'doc-2'], False), ([], None), (['doc-1', 'unknown'], None)):
            with self.subTest(persisted=persisted), tempfile.TemporaryDirectory() as tmp:
                journal = self.legacy(Path(tmp) / self.today.isoformat(), status='SOURCE_SAVE_NEEDS_REVIEW')
                port = Mock(guard_violation=False, file_no='source-1', server_version=1,
                            server={'selected_attachment_ids': persisted})
                port.cards.return_value = [(card, Mock()) for card in trip['attachments']]
                if exact is None:
                    with self.assertRaisesRegex(runner.HoldFile, 'complete known saved selection'):
                        runner.VerifyPortal.verify_saved_resume(port, journal.get(self.job), self.mapping, [trip])
                else:
                    self.assertIs(runner.VerifyPortal.verify_saved_resume(port, journal.get(self.job), self.mapping, [trip]), exact)
                port.ready_selection_save_button.assert_not_called()

    def test_resume_downloads_first_document_directly_and_keeps_bank_approval_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'runs' / 'daily' / self.today.isoformat()
            journal = self.legacy(root, status='SOURCE_SAVE_NEEDS_REVIEW')
            original = journal.get(self.job)['source_saves']
            bank = Mock(queue_current_page=1, queue_pages=1, queue_total=1, guard_violation=False)
            bank.find_requested_job.return_value = self.job
            bank.open_fields.return_value = [{'label': 'Business Address'}, {'label': 'Residence Address'}]
            source = Mock(file_no='source-1', guard_violation=False)
            source.verify_saved_resume.return_value = True
            second = {'trip_id': 'trip-2', 'bank_label': 'Residence Address'}
            source.open_report.return_value = [self.trip]
            source.auto_mapping.return_value = [self.mapping, second]
            source.download_persisted_selection.return_value = Path('already-saved.pdf')
            source.saved_download.return_value = Path('other.pdf')
            args = SimpleNamespace(mode='run', serial=self.job.serial, limit=1, resume_saved_selection=True, confirm_authorized=True)
            confirm = Mock()
            prepare = Mock(return_value={})
            with patch.multiple(runner, ROOT=Path(tmp), today_dhaka=Mock(return_value=self.today), Config=Mock(),
                                LocalOCR=Mock(), BankPortal=Mock(return_value=bank), VerifyPortal=Mock(return_value=source),
                                confirm=confirm, prepare_pdf=prepare), redirect_stdout(StringIO()):
                self.assertEqual(runner.run_live(args, lambda: nullcontext(Mock())), 0)
            record = runner.Journal(root).get(self.job)
            self.assertEqual(record['source_save_resume_history'][0]['original_attempt'], original[0])
            self.assertFalse(record['source_save_uncertain'])
            confirm.assert_not_called()
            self.assertEqual(source.download_persisted_selection.call_args.args[1], self.mapping)
            self.assertEqual(source.saved_download.call_args.args[1], second)
            self.assertTrue(all(call.kwargs['require_review'] for call in prepare.call_args_list))
            bank.upload.assert_called_once()


class VerifySaveBatchTests(unittest.TestCase):
    def test_a_save_preflight_hold_does_not_stop_the_next_file(self):
        today = date(2026, 11, 29)
        first = runner.Job('CA-0001', 'Casey Example', 'RRN-001', today.isoformat(), '', [])
        second = runner.Job('CA-0002', 'Jordan Example', 'RRN-002', today.isoformat(), '', [])
        bank = Mock(queue_current_page=1, queue_pages=1, queue_total=2)
        bank.discover.return_value = iter((first, second))
        bank.open_fields.return_value = [{'label': 'Business Address'}]
        source = Mock(file_no='synthetic-source', guard_violation=False)
        source.open_report.return_value = [{'id': 'trip-1'}]
        source.auto_mapping.return_value = [{'bank_label': 'Business Address', 'trip_id': 'trip-1'}]
        source.saved_download.side_effect = [runner.HoldFile('Verify Save button was not uniquely clickable'), Path('synthetic.pdf')]
        args = SimpleNamespace(mode='prepare', serial=None, limit=None)
        with tempfile.TemporaryDirectory() as tmp:
            with patch.multiple(runner, ROOT=Path(tmp), today_dhaka=Mock(return_value=today), Config=Mock(),
                                LocalOCR=Mock(), BankPortal=Mock(return_value=bank), VerifyPortal=Mock(return_value=source),
                                confirm=Mock(return_value=True), prepare_pdf=Mock(return_value={})), redirect_stdout(StringIO()):
                self.assertEqual(runner.run_live(args, lambda: nullcontext(Mock())), 0)
            checkpoint = Path(tmp) / 'runs' / 'daily' / today.isoformat() / 'checkpoint.json'
            records = json.loads(checkpoint.read_text())['jobs']
        self.assertEqual([call.args[0] for call in source.saved_download.call_args_list], [first, second])
        self.assertEqual(records[first.key]['status'], 'NEEDS_REVIEW')
        self.assertFalse(runner.Journal.blocks_resume(records[first.key]))
        self.assertEqual(records[second.key]['status'], 'PREPARED')
        bank.upload.assert_not_called()


if __name__ == '__main__':
    unittest.main()
