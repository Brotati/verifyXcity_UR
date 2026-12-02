"""Offline regression tests for bank-field and Verify attachment mapping."""
import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pymupdf
from daily_runner import (
    AUTHORIZATION_LABEL_REVIEW, HoldFile, VerifyPortal, classify_document, decide_ocr_readings, field_family, prepare_pdf,
)


COMBINED_FIELD = "Letter of Introduction (LOI) / Salary Certificate (Original)"
WITHDRAWAL_FIELD = "Bank Statement withdrawal (Authorization Letter)\n(Example Bank PLC)"
WITHDRAWAL_TEXT = "Withdraw Letter\nI hereby authorize you to collect it from Example Bank.\nAccount 1234567890"
LOI = "Letter of Introduction\nWe hereby introduce Casey Example, who is employed by Example Company."
SALARY = "Salary Certificate\nThis is to certify that Casey Example is employed by Example Company."
PAYSLIP = "Pay Slip\nCasey Example\nBasic Pay\nGross Pay\nNet Pay"
DECLARATION = "Self Income Declaration\nI hereby declare my monthly income.\nCasey Example"


class DailyRunnerMappingTests(unittest.TestCase):
    def make_portal(self, *attachments):
        return self.make_trip_portal(("office-1", "Applicant's Office", attachments))

    def make_trip_portal(self, *trip_specs):
        trips, server_trips, texts = [], [], {}
        for trip_id, concern, attachments in trip_specs:
            cards, metadata = [], []
            for label, text in attachments:
                item_id = str(len(texts))
                texts[item_id] = text
                cards.append({"id": item_id, "label": label})
                metadata.append({"id": item_id, "url": f"https://verify.example.invalid/{item_id}"})
            trips.append({"id": trip_id, "concern": concern, "attachments": cards})
            server_trips.append({"id": trip_id, "attachments": metadata})
        ocr = Mock()
        ocr.read.side_effect = lambda *args, **context: decide_ocr_readings(
            [(texts[args[3][-1]], 90, ["auto"])], **context
        )[0]
        return SimpleNamespace(
            server={"trips": server_trips},
            trips=trips,
            file_no="synthetic-source",
            context=None,
            open_trip=Mock(),
            cards=Mock(return_value=[]),
            ocr=ocr,
            journal=Mock(),
        )

    def map_field(self, portal, label=COMBINED_FIELD):
        fields = [{"id": "synthetic-field", "label": label}]
        return VerifyPortal.auto_mapping(portal, fields, portal.trips, Path("unused"))[0]

    def test_combined_field_is_distinct_from_salary_only(self):
        self.assertEqual(field_family(COMBINED_FIELD), "loi_or_salary")
        self.assertEqual(field_family("LOI / Salary Certificate"), "loi_or_salary")
        self.assertEqual(field_family("Salary Certificate (Original)"), "salary")

    def test_letter_of_introduction_maps_to_the_combined_field(self):
        portal = self.make_portal(("Letter of Introduction (LOI)", LOI), ("LOI", PAYSLIP))
        mapping = self.map_field(portal)
        self.assertEqual(mapping["family"], "loi")
        self.assertEqual(mapping["attachment_ids"], ["0"])
        self.assertTrue(mapping["standalone"])
        portal.ocr.read.assert_not_called()

    def test_salary_certificate_still_maps_to_the_combined_field(self):
        mapping = self.map_field(self.make_portal(("Salary Certificate (Original)", SALARY)))
        self.assertEqual(mapping["family"], "salary")
        self.assertTrue(mapping["standalone"])

    def test_duplicate_salary_and_pay_slip_produce_one_mapping_each(self):
        portal = self.make_portal(("LOI", SALARY), ("LOI", SALARY), ("LOI", PAYSLIP), ("LOI", PAYSLIP))
        salary = self.map_field(portal)
        payslip = self.map_field(portal, "Pay Slip")
        self.assertEqual(salary["attachment_ids"], ["0"])
        self.assertEqual(payslip["attachment_ids"], ["2"])
        self.assertTrue(salary["standalone"] and payslip["standalone"])
        self.assertEqual(salary["matching_attachment_count"], 2)
        self.assertEqual(payslip["matching_attachment_count"], 2)

    def test_combined_field_prefers_salary_certificate_over_loi(self):
        portal = self.make_portal(("LOI", LOI), ("Salary Certificate", SALARY))
        mapping = self.map_field(portal)
        self.assertEqual(mapping["attachment_ids"], ["1"])
        self.assertEqual(mapping["family"], "salary")

    def test_unrelated_duplicate_declarations_remain_held(self):
        portal = self.make_portal(("LOI", DECLARATION), ("LOI", DECLARATION))
        with self.assertRaisesRegex(HoldFile, "2 matching attachments"):
            self.map_field(portal, "Self Income Declaration")

    def test_loi_label_does_not_turn_other_documents_into_a_match(self):
        for text in (PAYSLIP, DECLARATION, "Please attach a copy of the Letter of Introduction."):
            with self.subTest(text=text.splitlines()[0]):
                portal = self.make_portal(("LOI", text))
                with self.assertRaisesRegex(HoldFile, "none matched the document type"):
                    self.map_field(portal)

    def test_no_attachments_reports_that_ocr_did_not_run(self):
        portal = self.make_portal()
        with self.assertRaisesRegex(HoldFile, "OCR did not run"):
            self.map_field(portal)
        portal.ocr.read.assert_not_called()

    def test_payslip_with_a_generic_label_and_no_name_matches_by_contents(self):
        portal = self.make_portal(("APPLICANT OFFICE", "Payslip"), ("LOI", "Salary Certificate"))
        mapping = self.map_field(portal, "Pay Slip")
        self.assertEqual(mapping["attachment_ids"], ["0"])
        self.assertEqual(mapping["family"], "payslip")
        self.assertEqual(portal.ocr.read.call_count, 2)
        self.assertTrue(all(len(call.args) == 4 for call in portal.ocr.read.call_args_list))

    def test_an_unreadable_attachment_does_not_hide_a_readable_matching_document(self):
        portal = self.make_portal(("Unknown", ""), ("APPLICANT OFFICE", "Payslip"))
        portal.ocr.read.side_effect = [HoldFile("Cannot read file"), classify_document("Pay Slip", 85)]
        self.assertEqual(self.map_field(portal, "Pay Slip")["attachment_ids"], ["1"])

    def test_loi_only_field_matches_an_actual_letter_of_introduction(self):
        portal = self.make_portal(("LOI", "Self Income Declaration"), ("LOI", "Letter of Introduction"))
        self.assertEqual(self.map_field(portal, "LOI")["attachment_ids"], ["1"])

    def test_salary_only_still_rejects_a_letter_of_introduction(self):
        portal = self.make_portal(("LOI", LOI))
        with self.assertRaisesRegex(HoldFile, "none matched"):
            self.map_field(portal, "Salary Certificate (Original)")

    def test_low_quality_loi_text_is_not_accepted(self):
        self.assertEqual(classify_document(LOI, 59)["family"], "unknown")

    def test_salary_candidates_come_only_from_applicant_office_and_business_trips(self):
        portal = self.make_trip_portal(
            ("office-1", "Applicant's Office", [("LOI - Payslip", PAYSLIP)]),
            ("office-2", "Applicant's Business", [("LOI - Salary Certificate", SALARY)]),
            ("office-3", "Co-applicant's Office", [("Salary Certificate", SALARY)]),
            ("trip-4", "Applicant's Residence", [("Salary Certificate", SALARY)]),
        )
        mapping = self.map_field(portal)
        self.assertEqual(mapping["trip_id"], "office-2")
        self.assertEqual(mapping["attachment_ids"], ["1"])
        self.assertEqual([c.args[3][1] for c in portal.ocr.read.call_args_list], ["office-1", "office-2"])

    def test_same_type_on_two_trips_prefers_the_applicant_office(self):
        portal = self.make_trip_portal(
            ("office-1", "Applicant's Business", [("Salary Certificate", SALARY)]),
            ("office-2", "Applicant's Office", [("Salary Certificate", SALARY)]),
        )
        self.assertEqual(self.map_field(portal)["trip_id"], "office-2")

    def test_incomplete_trip_inventory_blocks_before_ocr(self):
        portal = self.make_portal(("LOI", SALARY))
        portal.trips[0]["attachments"] = []
        with self.assertRaisesRegex(HoldFile, "missing from the checked inventory"):
            self.map_field(portal)
        portal.ocr.read.assert_not_called()

    def test_clear_title_is_enough_but_an_incidental_mention_is_not(self):
        self.assertEqual(classify_document("Salary Certi ficate", 85)["family"], "salary")
        self.assertEqual(classify_document("Pay\nSlip", 85)["family"], "payslip")
        self.assertEqual(classify_document("Please provide your latest payslip to HR.", 85)["family"], "unknown")

    def test_second_ocr_pass_can_recover_the_document_type_without_a_name(self):
        result, _ = decide_ocr_readings([
            ("Designation: Engineer", 85, ["auto"]),
            ("Salary Certificate", 82, ["sparse"]),
        ])
        self.assertEqual(result["family"], "salary")
        self.assertEqual(result["methods"], ["sparse"])

    def test_salary_classification_does_not_depend_on_a_printed_name(self):
        for text in ("Salary Certificate\nCasey Examp1e", "Salary Certificate"):
            with self.subTest(text=text):
                result, _ = decide_ocr_readings([(text, 85, ["auto"])])
                self.assertEqual(result["family"], "salary")

    def test_authorization_still_checks_requested_bank_and_account(self):
        text = "Authorization Letter\nI hereby authorize you to collect my bank statement from Example Bank.\nAccount 1234567890"
        readings = [(text, 90, ["auto"])]
        matched, _ = decide_ocr_readings(readings, account="1234567890", bank_name="Example Bank PLC")
        wrong_account, _ = decide_ocr_readings(readings, account="1234567891", bank_name="Example Bank PLC")
        self.assertEqual(matched["family"], "authorization")
        self.assertEqual(wrong_account["family"], "unknown")
        self.assertEqual(wrong_account["content_family"], "authorization")

    def make_bank_portal(self, *attachments):
        portal = self.make_trip_portal(("bank-1", "Applicant's Bank Verification", attachments))
        portal.server["trips"][0]["bank_account"] = {"bank_name": "Example Bank PLC", "account_number": "1234567890"}
        return portal

    def test_withdraw_letter_card_is_a_review_candidate_without_ocr(self):
        portal = self.make_bank_portal(("WITHDRAW LETTER", "Unreadable heading"), ("BANK STATEMENT", ""))
        mapping = self.map_field(portal, WITHDRAWAL_FIELD)
        self.assertEqual(mapping["attachment_ids"], ["0"])
        self.assertEqual(mapping["trip_id"], "bank-1")
        self.assertEqual(mapping["family"], "authorization")
        self.assertEqual(mapping["mapping_method"], AUTHORIZATION_LABEL_REVIEW)
        self.assertEqual(mapping["ocr_evidence"], [])
        self.assertTrue(mapping["standalone"])
        portal.ocr.read.assert_not_called()

    def test_duplicate_withdrawal_labels_are_disambiguated_with_ocr(self):
        portal = self.make_bank_portal(("WITHDRAW LETTER", WITHDRAWAL_TEXT), ("WITHDRAW LETTER", PAYSLIP))
        mapping = self.map_field(portal, WITHDRAWAL_FIELD)
        self.assertEqual(mapping["attachment_ids"], ["0"])
        self.assertEqual(mapping["mapping_method"], "local_content_ocr")
        self.assertEqual(portal.ocr.read.call_count, 2)

    def test_withdrawal_matching_does_not_skip_bank_trip_checks_or_accept_unresolved_ocr(self):
        for attachments, field, reason in (
            ([("BANK STATEMENT", "")], WITHDRAWAL_FIELD, "none matched the document type"),
            ([("WITHDRAW LETTER", ""), ("WITHDRAWAL LETTER", "")], WITHDRAWAL_FIELD, "none matched the document type"),
            ([("LOI", WITHDRAWAL_TEXT.replace("1234567890", "1234567891"))],
             WITHDRAWAL_FIELD + " (1234567890)", "required bank or account details did not match"),
            ([("WITHDRAW LETTER", "")], WITHDRAWAL_FIELD.replace("Example Bank", "Another Bank"),
             "No unique source trip/bank/account match"),
            ([("WITHDRAW LETTER", "")], WITHDRAWAL_FIELD + " (1234567891)", "No unique source trip/bank/account match"),
        ):
            with self.subTest(field=field, failure=reason):
                with self.assertRaisesRegex(HoldFile, reason):
                    self.map_field(self.make_bank_portal(*attachments), field)

    def test_standard_bank_package_selects_exact_labels_on_the_matching_trips_without_ocr(self):
        portal = self.make_trip_portal(
            ('office-1', "Applicant's Office Visit", [('APPLICANT OFFICE', ''), ('APPLICANT SIGN', ''), ('APPLICANT OFFICE', '')]),
            ('house-2', "Applicant's House Visit", [('APPLICANT RESIDENCE', ''), ('APPLICANT SIGN', '')]),
            ('bank-3', "Applicant's Bank Verification", [('WITHDRAW LETTER', ''), ('BANK STATEMENT', '')]),
        )
        portal.server['trips'][2]['bank_account'] = {'bank_name': 'Example Bank PLC', 'account_number': '1234567890'}
        fields = [{'id': str(i), 'label': label} for i, label in enumerate((
            'Business Address with Photo', 'Residence Address', 'Office Address/Passport Size Lab Print Photo/Signature', WITHDRAWAL_FIELD,
        ))]
        mappings = VerifyPortal.auto_mapping(portal, fields, portal.trips, Path('unused'))
        self.assertEqual([(m['trip_id'], m['attachment_ids']) for m in mappings], [
            ('office-1', ['0', '2']), ('house-2', ['3']), ('office-1', ['1']), ('bank-3', ['5']),
        ])
        portal.ocr.read.assert_not_called()

    def test_branch_conflict_on_a_mapped_bank_trip_holds_the_whole_request_before_any_save(self):
        portal = self.make_trip_portal(
            ('office-1', "Applicant's Office Visit", [('APPLICANT OFFICE', '')]),
            ('bank-3', "Applicant's Bank Verification", [('BANK STATEMENT', '')]),
        )
        bank = portal.server['trips'][1]
        bank['bank_account'] = {'bank_name': 'Example Bank PLC', 'branch_name': 'Gulshan'}
        bank['question_answers'] = {'branch_name': {'answers': {'branch_name': 'Gulshan Branch'}}}
        fields = [{'id': '0', 'label': 'Business Address with Photo'}, {'id': '1', 'label': 'Bank Statement (Example Bank PLC)'}]
        with self.assertRaisesRegex(HoldFile, 'Branch Name'):
            VerifyPortal.auto_mapping(portal, fields, portal.trips, Path('unused'))
        bank['bank_account']['branch_name'] = 'Gulshan Branch'
        self.assertEqual(len(VerifyPortal.auto_mapping(portal, fields, portal.trips, Path('unused'))), 2)

    def test_conflicting_document_types_remain_held(self):
        result, _ = decide_ocr_readings([(SALARY, 85, ["auto"]), (PAYSLIP, 82, ["sparse"])])
        self.assertEqual(result["family"], "unknown")
        self.assertEqual(result["content_family"], "unknown")
        self.assertIn("conflicting document types", result["reason"])


class PDFPreparationTests(unittest.TestCase):
    def test_label_fallback_requires_targeted_visual_review_for_upload(self):
        mapping = {"field_id": "withdrawal", "bank_label": WITHDRAWAL_FIELD, "family": "authorization",
                   "trip_id": "123", "standalone": True, "attachment_labels": ["WITHDRAW LETTER"],
                   "mapping_method": AUTHORIZATION_LABEL_REVIEW}
        job = SimpleNamespace(suffix="0002", applicant="Casey Example")
        for require_review, approved in ((False, False), (True, False), (True, True)):
            with self.subTest(require_review=require_review, approved=approved), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                for name in ("downloads", "final", "previews"):
                    (folder / name).mkdir()
                raw = folder / "downloads" / "native.pdf"
                with pymupdf.open() as doc:
                    doc.new_page().insert_text((50, 50), "Verification Report source-100 Casey Example")
                    doc.new_page().insert_text((50, 50), "Trip 123\nAttachment: WITHDRAW LETTER")
                    doc.save(raw)
                approval = Mock(return_value=approved)
                with patch.multiple("daily_runner", pdf=pymupdf, confirm=approval), redirect_stdout(io.StringIO()):
                    if require_review and not approved:
                        with self.assertRaisesRegex(HoldFile, "No upload authorized"):
                            prepare_pdf(raw, mapping, "source-100", job, folder)
                    else:
                        item = prepare_pdf(raw, mapping, "source-100", job, folder, require_review=require_review)
                        self.assertEqual(item["pages"], 2)
                        self.assertIs(item["visual_reviewed"], approved)
                if require_review:
                    approval.assert_called_once()
                    prompt = approval.call_args.args[0]
                    self.assertIn("withdrawal/authorization letter", prompt)
                    self.assertIn("bank, and any requested account number", prompt)
                    self.assertIn(WITHDRAWAL_FIELD, prompt)
                else:
                    approval.assert_not_called()

    def test_prepare_writes_separate_pdfs_without_approving_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for name in ("downloads", "final", "previews"):
                (folder / name).mkdir()
            approval = Mock(return_value=True)
            job = SimpleNamespace(suffix="0002", applicant="Casey Example")
            items = []
            with patch.multiple("daily_runner", pdf=pymupdf, confirm=approval), redirect_stdout(io.StringIO()):
                for field_id, (family, text) in enumerate((("salary", SALARY), ("payslip", PAYSLIP))):
                    origin = folder / "downloads" / family
                    origin.mkdir()
                    raw = origin / "native.pdf"
                    with pymupdf.open() as doc:
                        doc.new_page().insert_text((50, 50), "Verification Report source-100 Casey Example")
                        doc.new_page().insert_text((50, 50), f"Trip 123\nAttachment: LOI\n{text}")
                        doc.save(raw)
                    mapping = {"field_id": str(field_id), "family": family, "trip_id": "123",
                               "standalone": True, "attachment_labels": ["LOI"]}
                    items.append(prepare_pdf(raw, mapping, "source-100", job, folder, require_review=False))
            approval.assert_not_called()
            self.assertEqual(len(list((folder / "final").glob("*.pdf"))), 2)
            for item in items:
                self.assertFalse(item["visual_reviewed"])
                # The Verify report page stays first, followed only by the requested attachment.
                self.assertEqual(item["pages"], 2)
                with pymupdf.open(item["path"]) as final:
                    self.assertIn("Verification Report", final[0].get_text())
                    self.assertIn("Attachment: LOI", final[1].get_text())

    def test_standalone_accepts_verify_applicant_heading_but_not_other_people_or_types(self):
        mapping = {"field_id": "1", "family": "loi", "trip_id": "123", "standalone": True, "attachment_labels": ["LOI"]}
        job = SimpleNamespace(suffix="0002", applicant="Casey Example")
        for heading, held in (("Applicant LOI", False), ("Co-Applicant LOI", True), ("Applicant Office", True)):
            with self.subTest(heading=heading), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                for name in ("downloads", "final", "previews"):
                    (folder / name).mkdir()
                raw = folder / "downloads" / "native.pdf"
                with pymupdf.open() as doc:
                    doc.new_page().insert_text((50, 50), "Verification Report source-100 Casey Example")
                    doc.new_page().insert_text((50, 50), f"Trip 123\nAttachment - {heading}")
                    doc.save(raw)
                with patch.multiple("daily_runner", pdf=pymupdf), redirect_stdout(io.StringIO()):
                    if held:
                        with self.assertRaisesRegex(HoldFile, "unrelated attachment types"):
                            prepare_pdf(raw, mapping, "source-100", job, folder, require_review=False)
                    else:
                        self.assertEqual(prepare_pdf(raw, mapping, "source-100", job, folder, require_review=False)["pages"], 2)

    def test_upload_preparation_still_requires_pdf_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for name in ("downloads", "final", "previews"):
                (folder / name).mkdir()
            raw = folder / "downloads" / "native.pdf"
            with pymupdf.open() as doc:
                doc.new_page().insert_text((50, 50), "Verification Report source-100 Casey Example")
                doc.save(raw)
            approval = Mock(return_value=False)
            job = SimpleNamespace(suffix="0002", applicant="Casey Example")
            mapping = {"field_id": "1", "family": "office", "trip_id": "123", "standalone": False}
            with patch.multiple("daily_runner", pdf=pymupdf, confirm=approval), redirect_stdout(io.StringIO()):
                with self.assertRaisesRegex(HoldFile, "visual review was declined"):
                    prepare_pdf(raw, mapping, "source-100", job, folder, require_review=True)
            approval.assert_called_once()


if __name__ == "__main__":
    unittest.main()
