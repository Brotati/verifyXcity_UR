"""Offline regressions for the Verify Finished gate and queue continuation."""
import io
import json
import tempfile
import unittest
from contextlib import nullcontext, redirect_stdout
from dataclasses import asdict
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import daily_runner as runner


FIRST = runner.Job("CA-0001", "Casey Example", "RRN-001", "2026-11-29", "", [])
SECOND = runner.Job("CA-0002", "Morgan Example", "RRN-002", "2026-11-28", "", [])


def verify_record(status, start=FIRST.request_date):
    return {"file": "Verify-0001", "applicant": FIRST.applicant, "organization": "City Bank",
            "status": status, "trips": ["1"], "start": start}


def portal_with_results(*records):
    return SimpleNamespace(modal=None, file_no="", server=None, expected_trips=set(),
                           search=Mock(return_value=records), page=Mock(), journal=Mock(),
                           inventory_applicant_trip=Mock(return_value=[]))


class VerifyStatusTests(unittest.TestCase):
    def test_non_finished_status_does_not_open_the_report(self):
        for status in ("Pending", "In Progress", "Not Finished", "Finished (Partial)", " ", None):
            with self.subTest(status=status):
                portal = portal_with_results(verify_record(status))
                with self.assertRaises(runner.VerifyNotFinished):
                    runner.VerifyPortal.open_report(portal, FIRST)
                portal.page.locator.assert_not_called()
                portal.inventory_applicant_trip.assert_not_called()

    def test_matching_date_is_checked_before_accepting_finished(self):
        portal = portal_with_results(verify_record("Finished", "2026-11-28"), verify_record("Pending"))
        with self.assertRaisesRegex(runner.VerifyNotFinished, "Pending"):
            runner.VerifyPortal.open_report(portal, FIRST)
        portal.page.locator.assert_not_called()

    def test_finished_status_opens_the_report(self):
        portal = portal_with_results(verify_record(" Finished "))
        modal = portal.page.get_by_role.return_value
        modal.get_by_text.return_value.all_text_contents.return_value = ["Trip 1"]
        row = portal.page.locator.return_value.filter.return_value.filter.return_value
        with patch.object(runner, "expect", Mock()):
            trips = runner.VerifyPortal.open_report(portal, FIRST)
        row.locator.return_value.click.assert_called_once()
        self.assertEqual([trip["id"] for trip in trips], ["1"])

    def test_finished_report_inventories_all_applicant_trips_and_no_other_people(self):
        record = {**verify_record("Finished"), "trips": ["1", "2", "3"]}
        portal = portal_with_results(record)
        portal.inventory_applicant_trip = Mock(side_effect=lambda trip_id: [{"id": trip_id, "label": "LOI"}])
        modal = portal.page.get_by_role.return_value
        sidebar = Mock()
        sidebar.all_text_contents.return_value = ["Trip 1", "Trip 2", "Trip 3"]
        headers = {}
        for trip_id, concern in (("1", "Applicant's Office"), ("2", "Applicant's Residence"), ("3", "Co-applicant's Office")):
            headers[f"Trip {trip_id}"] = Mock()
            headers[f"Trip {trip_id}"].locator.return_value.inner_text.return_value = concern
        modal.get_by_text.side_effect = lambda text, **_: headers[text] if isinstance(text, str) else sidebar
        with patch.object(runner, "expect", Mock()):
            trips = runner.VerifyPortal.open_report(portal, FIRST)
        self.assertEqual(portal.inventory_applicant_trip.call_args_list, [call("1"), call("2")])
        self.assertEqual(trips[-1]["attachments"], [])

    def test_skip_returns_to_bank_and_does_not_consume_limit(self):
        for mode in ("prepare", "run"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                bank = Mock(queue_current_page=1, queue_pages=1, queue_total=2, guard_violation=False)
                source = Mock(file_no="Verify-0002", guard_violation=False)
                field = {"label": "Salary Certificate"}
                bank.open_fields.return_value = [field]
                source.open_report.side_effect = [runner.VerifyNotFinished("In Progress"), [{"id": "1"}]]
                source.auto_mapping.return_value = [{"bank_label": field["label"], "trip_id": "1"}]
                browser_factory = Mock()

                def queue(can_continue):
                    yield FIRST
                    if can_continue():
                        yield SECOND

                bank.discover.side_effect = queue
                today = date.fromisoformat(FIRST.request_date)
                args = SimpleNamespace(mode=mode, serial=None, limit=1)
                with patch.multiple(runner, ROOT=Path(tmp), today_dhaka=Mock(return_value=today),
                                    Config=Mock(), LocalOCR=Mock(), BankPortal=Mock(return_value=bank),
                                    VerifyPortal=Mock(return_value=source), confirm=Mock(return_value=True),
                                    prepare_pdf=Mock(return_value={})), redirect_stdout(io.StringIO()):
                    self.assertEqual(runner.run_live(args, lambda: nullcontext(browser_factory)), 0)

                self.assertEqual(bank.discover.call_args.args, ())
                self.assertEqual(bank.open_fields.call_args_list, [call(FIRST), call(SECOND)])
                bank.page.bring_to_front.assert_called_once()
                bank.close_ur.assert_called_once()
                source.auto_mapping.assert_called_once()
                self.assertEqual(source.open_report.call_args_list, [call(FIRST), call(SECOND)])
                self.assertEqual(source.auto_mapping.call_args.args[1], [{"id": "1"}])
                source.saved_download.assert_called_once()
                self.assertEqual(source.saved_download.call_args.args[0], SECOND)
                if mode == "run":
                    bank.upload.assert_called_once()
                    self.assertEqual(bank.upload.call_args.args[0], SECOND)
                else:
                    bank.upload.assert_not_called()
                checkpoint = Path(tmp) / "runs" / "daily" / FIRST.request_date / "checkpoint.json"
                records = json.loads(checkpoint.read_text())["jobs"]
                self.assertEqual(records[FIRST.key]["status"], "SKIPPED_VERIFY_NOT_FINISHED")
                self.assertFalse(records[FIRST.key]["in_progress"])
                self.assertEqual(records[SECOND.key]["verify_status"], "Finished")

    def test_explicit_run_reports_failure_instead_of_success_when_target_is_skipped(self):
        bank = Mock(queue_current_page=1, queue_pages=1, queue_total=1, guard_violation=False)
        bank.find_requested_job.return_value = FIRST
        bank.open_fields.return_value = [{'label': 'Salary Certificate'}]
        source = Mock(guard_violation=False)
        source.open_report.side_effect = runner.VerifyNotFinished('In Progress')
        args = SimpleNamespace(mode='run', serial=FIRST.serial, limit=None)
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            with patch.multiple(runner, ROOT=Path(tmp), Config=Mock(), LocalOCR=Mock(),
                                BankPortal=Mock(return_value=bank), VerifyPortal=Mock(return_value=source),
                                confirm=Mock(return_value=True)), redirect_stdout(output):
                self.assertEqual(runner.run_live(args, lambda: nullcontext(Mock())), 2)
        bank.upload.assert_not_called()
        self.assertIn('SKIPPED_VERIFY_NOT_FINISHED', output.getvalue())
        self.assertIn('TARGET_NOT_COMPLETED', output.getvalue())


class VerifyGuardTests(unittest.TestCase):
    def make_portal(self):
        portal = runner.VerifyPortal.__new__(runner.VerifyPortal)
        portal.cfg = runner.Config("https://verify.example.invalid", "https://bank.example.invalid", "", "", "", "")
        portal.journal = Mock()
        portal.authorizing = False
        portal.save_expectation = None
        portal.guard_violation = False
        portal.broadcast_auth_blocked = False
        return portal

    def route(self, method, path, *, payload=None):
        return Mock(request=SimpleNamespace(method=method, url="https://api.verify.example.invalid" + path,
                                            post_data_json=payload))

    def test_channel_auth_is_still_blocked_without_stopping_or_consuming_save(self):
        portal = self.make_portal()
        for save_expected in (None, {"used": False}):
            portal.save_expectation = save_expected
            route = self.route("POST", "/api/broadcasting/auth")
            portal.guard(route)
            route.abort.assert_called_once_with("blockedbyclient")
            route.fallback.assert_not_called()
            self.assertFalse(portal.guard_violation)
            if save_expected:
                self.assertFalse(save_expected["used"])
        portal.journal.log.assert_called_once_with(
            "VERIFY_BACKGROUND", "Blocked Verify channel auth; continuing without live updates."
        )

    def test_channel_auth_exception_is_limited_to_the_exact_post_path(self):
        for method, path in (("POST", "/api/broadcasting/auth/other"), ("PATCH", "/api/broadcasting/auth")):
            with self.subTest(method=method, path=path):
                portal = self.make_portal()
                route = self.route(method, path)
                portal.guard(route)
                route.abort.assert_called_once_with("blockedbyclient")
                route.fallback.assert_not_called()
                self.assertTrue(portal.guard_violation)

    def test_unexpected_post_is_blocked_and_only_safe_details_are_logged(self):
        portal = self.make_portal()
        route = self.route("POST", "/api/v1/report/123456?token=private", payload={"secret": "hidden"})
        portal.guard(route)
        route.abort.assert_called_once_with("blockedbyclient")
        route.fallback.assert_not_called()
        self.assertTrue(portal.guard_violation)
        portal.journal.log.assert_called_once_with(
            "VERIFY_GUARD", "Blocked POST /api/v1/report/<redacted> (outside selection Save)."
        )

    def test_save_rejects_unrelated_ids_wrong_outcome_or_changed_report_fields(self):
        path = '/api/v2/applications/2/outcome'
        payload = {'trip_id': 1, 'application_id': 2, 'attachment_ids': ['3'], 'answers': {}, 'is_verified': 1}
        protected = {'answers': {}, 'remarks': '', 'internal_remarks': '', 'external_remarks': '',
                     'is_verified': 1, 'bank_accounts': None}
        for route_path, changes in ((path, {'attachment_ids': ['3', '4']}), (path, {'remarks': 'changed'}),
                                    (path.replace('/2/', '/4/'), {})):
            with self.subTest(path=route_path, changes=changes):
                portal = self.make_portal()
                portal.save_expectation = {'trip': '1', 'application': '2', 'ids': {'3'}, 'protected': protected, 'used': False}
                route = self.route('POST', route_path, payload=payload | changes)
                portal.guard(route)
                route.fallback.assert_not_called()
                route.abort.assert_called_once_with('blockedbyclient')
                self.assertTrue(portal.guard_violation)
                self.assertFalse(portal.save_expectation['used'])

    def test_save_block_reason_identifies_check_without_exposing_values(self):
        expected = {'answers': {}, 'remarks': '', 'internal_remarks': '', 'external_remarks': '',
                    'is_verified': 1, 'bank_accounts': None}
        payload = {'trip_id': 1, 'application_id': 2, 'attachment_ids': ['3'], 'answers': {}, 'is_verified': 1}
        for change, reason in (({'remarks': 'private note'}, 'protected field did not match: remarks'),
                               ({'private extra key': 'private value'}, 'unexpected outcome fields'),
                               ({'attachment_ids': ['private ID']}, 'request attachment selection did not match the checked cards: '
                                'checked 1, request entries 1, missing 1, extra 1 (0 of 0 already saved on other trips), duplicates 0')):
            with self.subTest(reason=reason):
                portal = self.make_portal()
                portal.save_expectation = {'trip': '1', 'application': '2', 'ids': {'3'}, 'protected': expected, 'used': False}
                route = self.route('POST', '/api/v2/applications/2/outcome', payload=payload | change)
                portal.guard(route)
                route.abort.assert_called_once_with('blockedbyclient')
                route.fallback.assert_not_called()
                portal.journal.log.assert_called_with('VERIFY_SAVE_BLOCK_REASON', reason)
                self.assertNotIn('private', str(portal.journal.log.call_args_list))

    def test_bank_account_block_names_differing_keys_without_values(self):
        account = {'id': 7, 'bank_name': 'private bank', 'account_number': '0123456789', 'task_id': 9}
        expected = {'answers': {}, 'remarks': '', 'internal_remarks': '', 'external_remarks': '',
                    'is_verified': 1, 'bank_accounts': runner.protected_bank(account)}
        payload = {'answers': {}, 'is_verified': 1,
                   'bank_accounts': {'id': '7', 'bank_name': 'private bank', 'account_number': '0123456789'}}
        reason = runner.protected_save_difference(payload, expected)
        self.assertEqual(reason, 'protected field did not match: bank_accounts (id: type int->str)')
        self.assertNotIn('private', reason)
        # Verify's Save omits task_id; only an absent key is tolerated, never a null or different link.
        unchanged = {'id': 7, 'bank_name': 'private bank', 'account_number': '0123456789'}
        self.assertIsNone(runner.protected_save_difference(payload | {'bank_accounts': unchanged}, expected))
        for task_id, kind in ((None, 'type int->NoneType'), (8, 'value changed')):
            with self.subTest(task_id=task_id):
                self.assertEqual(runner.protected_save_difference(payload | {'bank_accounts': unchanged | {'task_id': task_id}}, expected),
                                 f'protected field did not match: bank_accounts (task_id: {kind})')

    def test_unexpected_post_disables_an_otherwise_valid_selection_save(self):
        payload = {"trip_id": 1, "application_id": 2, "attachment_ids": ["3"], "answers": {}, "is_verified": 1}
        protected = {"answers": {}, "remarks": "", "internal_remarks": "", "external_remarks": "",
                     "is_verified": 1, "bank_accounts": None}
        for already_blocked in (False, True):
            with self.subTest(already_blocked=already_blocked):
                portal = self.make_portal()
                if already_blocked:
                    portal.guard(self.route("POST", "/unexpected"))
                portal.save_expectation = {"trip": "1", "application": "2", "ids": {"3"},
                                           "protected": protected, "used": False}
                route = self.route("POST", "/api/v2/applications/2/outcome", payload=payload)
                portal.guard(route)
                if already_blocked:
                    route.abort.assert_called_once_with("blockedbyclient")
                    route.fallback.assert_not_called()
                    self.assertFalse(portal.save_expectation["used"])
                else:
                    route.abort.assert_not_called()
                    route.fallback.assert_called_once_with()
                    self.assertTrue(portal.save_expectation["used"])


class SemanticDifferenceTests(unittest.TestCase):
    def test_names_changed_fields_and_change_kind_without_values(self):
        before = {"answers": {"salary": {"amount": "50000 secret"}, "address": {"yes": "yes"}, "gone": {"x": "1"}},
                  "remarks": "Visited office.\nMet manager.", "is_verified": 1, "status": 5,
                  "bank_account": None, "concern": None, "type": "OFFICE", "external_remarks": "private note"}
        after = {"answers": {"salary": {"amount": "60000 secret"}, "address": {"yes": "Yes"}, "new": {"y": None}},
                 "remarks": "Visited office. Met manager.", "is_verified": 1, "status": 5,
                 "bank_account": None, "concern": None, "type": "OFFICE", "external_remarks": None}
        detail = runner.semantic_difference(before, after)
        for expected in ("answers.salary.amount: text changed, length 12->12", "answers.address.yes: case-only",
                         "answers.gone: removed", "answers.new: added", "remarks: whitespace-only",
                         "external_remarks: type str->NoneType"):
            self.assertIn(expected, detail)
        for private in ("secret", "manager", "private", "Visited"):
            self.assertNotIn(private, detail)
        self.assertEqual(runner.semantic_difference(before, dict(before)), [])


class BankQueueTests(unittest.TestCase):
    def test_login_opens_my_q(self):
        page = Mock()
        my_queue = Mock()
        other = Mock()
        other.inner_text.return_value = ""
        page.locator.side_effect = lambda selector: my_queue if selector == "#my_queue_btn" else other
        cfg = runner.Config("https://verify.example.invalid", "https://bank.example.invalid", "", "", "", "")
        bank = SimpleNamespace(page=page, cfg=cfg, wait_grid=Mock())
        runner.BankPortal.login(bank)
        my_queue.click.assert_called_once_with()
        bank.wait_grid.assert_called_once_with()

    def test_discovery_reads_mixed_dates_and_asks_before_next_page(self):
        third = runner.Job("CA-0003", "Jordan Example", "RRN-003", "2026-11-27", "", [])
        with tempfile.TemporaryDirectory() as tmp:
            pages = [
                {"page": 0, "total": 3, "pages": 2, "rows": [asdict(FIRST), asdict(SECOND)]},
                {"page": 1, "total": 3, "pages": 2, "rows": [asdict(third)]},
            ]
            bank = SimpleNamespace(page=Mock(), journal=Mock(directory=Path(tmp)), close_ur=Mock(),
                                   goto_queue_page=Mock(), wait_grid=Mock(side_effect=lambda page_number=None: pages[page_number or 0]))
            bank.journal.get.return_value = {}
            with patch.object(runner, "prompt", return_value="yes") as prompt:
                jobs = runner.BankPortal.discover(bank)
                self.assertEqual([next(jobs), next(jobs)], [FIRST, SECOND])
                prompt.assert_not_called()
                self.assertEqual(list(jobs), [third])
                prompt.assert_called_once()
            bank.page.locator.assert_not_called()
            self.assertEqual(bank.goto_queue_page.call_args_list, [call(0), call(1)])
            evidence = json.loads((Path(tmp) / "discovery.json").read_text())
            self.assertEqual(evidence["queue"], "My Q")
            self.assertFalse(evidence["request_date_filter_applied"])
            self.assertTrue(evidence["complete"])

    def test_exact_lookup_can_reveal_offscreen_row_without_search(self):
        state = {"page": 1, "total": 12, "pages": 2, "page_size": 10,
                 "indices": {"serial": 6, "rrn": 8}, "rows": [asdict(FIRST), asdict(SECOND)]}
        bank = SimpleNamespace(page=Mock(), close_ur=Mock(), wait_grid=Mock(return_value=state),
                               queue_total=12, queue_pages=2, queue_current_page=2)
        row = bank.page.locator.return_value.filter.return_value.filter.return_value
        row.count.return_value = 0
        with patch.object(runner, "expect", Mock()) as expect:
            self.assertIs(runner.BankPortal.current_row(bank, SECOND), row)
            expect(row).to_have_count.assert_called_once_with(1)
        bank.wait_grid.assert_called_once_with(page_number=1)
        bank.page.evaluate.assert_called_once()
        script, args = bank.page.evaluate.call_args.args
        self.assertIn("ensurerowvisible", script)
        self.assertEqual(args, [1, 11])
        self.assertEqual(bank.page.locator.call_args_list, [
            call("[role=gridcell][columnindex='6']"), call("[role=gridcell][columnindex='8']"), call("div[role=row]"),
        ])

    def test_lookup_holds_a_serial_with_a_different_request_reference(self):
        row = {**asdict(FIRST), "rrn": "different-reference"}
        state = {"page": 0, "total": 1, "pages": 1, "rows": [row]}
        bank = SimpleNamespace(page=Mock(), close_ur=Mock(), wait_grid=Mock(return_value=state),
                               queue_total=1, queue_pages=1, queue_current_page=1)
        with self.assertRaisesRegex(runner.HoldFile, "exact bank serial/RRN"):
            runner.BankPortal.current_row(bank, FIRST)
        bank.page.locator.assert_not_called()
        bank.page.evaluate.assert_not_called()

    def test_abbreviated_target_requires_exact_prefix_and_suffix(self):
        full = {**asdict(SECOND), "serial": "CA-2026-11-0002"}
        other_prefix = {**asdict(SECOND), "serial": "PL-2026-11-0002"}
        longer_suffix = {**asdict(SECOND), "serial": "CA-2026-11-10002"}
        bank = SimpleNamespace(search_file_serial=Mock(return_value={
            "total": 3, "pages": 1, "rows": [full, other_prefix, longer_suffix],
        }), journal=Mock())
        job = runner.BankPortal.find_requested_job(bank, "CA-0002")
        self.assertEqual(job.serial, full["serial"])
        bank.search_file_serial.assert_called_once_with("0002")

    def test_single_file_mode_rejects_ambiguous_or_incomplete_search_results(self):
        rows = [{**asdict(SECOND), "serial": f"CA-2026-{month}-0002"} for month in ("10", "11")]
        for total, msg in ((2, "found 2"), (3, "more than one page")):
            with self.subTest(total=total):
                bank = SimpleNamespace(search_file_serial=Mock(return_value={"total": total, "rows": rows}))
                with self.assertRaisesRegex(runner.StopDay, msg):
                    runner.BankPortal.find_requested_job(bank, "CA-0002")

    def test_targeted_run_does_not_scan_the_general_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            bank = Mock(queue_current_page=1, queue_pages=1, queue_total=1, guard_violation=False)
            bank.find_requested_job.return_value = SECOND
            bank.open_fields.return_value = [{"label": "Salary Certificate"}]
            args = SimpleNamespace(mode="inspect", serial="CA-0002", limit=None)
            with patch.multiple(runner, ROOT=Path(tmp), Config=Mock(), BankPortal=Mock(return_value=bank),
                                confirm=Mock(return_value=True)), redirect_stdout(io.StringIO()):
                self.assertEqual(runner.run_live(args, lambda: nullcontext(Mock())), 0)
            bank.find_requested_job.assert_called_once_with("CA-0002")
            bank.discover.assert_not_called()
            bank.open_fields.assert_called_once_with(SECOND)
            bank.upload.assert_not_called()

    def test_prior_upload_attempt_stays_blocked_across_run_dates(self):
        with tempfile.TemporaryDirectory() as tmp:
            previous = runner.Journal(Path(tmp) / "2026-11-29")
            previous.update(FIRST, status="UNKNOWN_UPLOAD", uploads=[{"status": "ATTEMPT_STARTED"}])
            previous.update(SECOND, status="SKIPPED_VERIFY_NOT_FINISHED", in_progress=False)
            current = runner.Journal(Path(tmp) / "2026-11-30")
            self.assertTrue(current.blocked_resume(FIRST))
            self.assertFalse(current.blocked_resume(SECOND))


if __name__ == "__main__":
    unittest.main()
