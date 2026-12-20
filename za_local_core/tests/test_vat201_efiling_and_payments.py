"""VAT201 fields 10 to 18, the eFiling field sheet, and payments linked to a ZA Filing."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from za_local_core.governance import canonical_sha256
from za_local_core.patches.v1_7 import drop_paid_amount_from_review_checksum
from za_local_core.sa_localisation_core.doctype.za_filing.za_filing import (
	payment_status,
	voucher_bank_amount,
)
from za_local_core.sa_vat.doctype.vat201_return.vat201_return import (
	CLASSIFIED,
	INPUT_BAD_DEBTS,
	INPUT_CHANGE_IN_USE,
	INPUT_OTHER,
	INPUT_OTHER_LOCAL,
	OUTPUT_CHANGE_IN_USE,
	OUTPUT_OTHER,
	OUTPUT_STANDARD_NON_CAPITAL,
	VAT201Return,
)
from za_local_core.sa_vat.efiling import CLASSIFICATION_FIELDS, build_efiling_fields, sars_field_for
from za_local_core.sa_vat.reconciliation import enrich_journal_row
from za_local_core.sa_vat.setup import CLASSIFICATION_OPTIONS

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
SARS_FIELD_ORDER = [
	"1", "1A", "2", "2A", "3", "4", "4A", "5", "6", "7", "8", "9", "10", "11", "12", "13",
	"14", "14A", "15", "15A", "16", "17", "18", "19", "20", "21-38",
]  # fmt: skip


def _row(classification, tax, incl=0):
	return frappe._dict(
		classification=classification,
		classification_status=CLASSIFIED,
		tax_amount=tax,
		incl_tax_amount=incl,
		is_cancelled=0,
	)


def _return(rows, **values):
	doc = frappe.new_doc("VAT201 Return")
	doc.transactions = rows
	for fieldname in (
		"change_in_use_output",
		"bad_debts_output",
		"other_output",
		"change_in_use_input",
		"bad_debts_input",
		"other_input_adjustment",
		"diesel_refund",
	):
		doc.set(fieldname, values.get(fieldname, 0))
	doc.other_input_adjustment_type = values.get("other_input_adjustment_type")
	VAT201Return.calculate_totals(doc)
	return doc


class TestVAT201AdjustmentFields(UnitTestCase):
	def test_classified_journals_fill_fields_10_to_18(self):
		doc = _return(
			[
				_row(OUTPUT_STANDARD_NON_CAPITAL, 150, 1150),
				_row(OUTPUT_CHANGE_IN_USE, 30, 230),
				_row(OUTPUT_OTHER, 12),
				_row(INPUT_OTHER_LOCAL, 60),
				_row(INPUT_CHANGE_IN_USE, 9),
				_row(INPUT_BAD_DEBTS, 6),
				_row(INPUT_OTHER, 3),
			],
			change_in_use_output=1,
			other_output=2,
			bad_debts_input=4,
			other_input_adjustment=5,
			other_input_adjustment_type="Credit Notes Issued",
		)
		self.assertEqual(230, doc.change_in_use_supplies)
		self.assertEqual(31, doc.total_change_in_use_output)
		self.assertEqual(14, doc.total_other_output)
		self.assertEqual(9, doc.total_change_in_use_input)
		self.assertEqual(10, doc.total_bad_debts_input)
		self.assertEqual(8, doc.total_other_input)
		self.assertEqual(150 + 31 + 14, doc.total_output_tax)
		self.assertEqual(60 + 9 + 10 + 8, doc.total_input_tax)
		self.assertEqual(195 - 87, doc.vat_payable)

	def test_manual_adjustments_alone_keep_their_old_totals(self):
		doc = _return(
			[],
			change_in_use_output=100,
			other_input_adjustment=25,
			other_input_adjustment_type="Other Approved Input Adjustment",
		)
		self.assertEqual(100, doc.total_output_tax)
		self.assertEqual(25, doc.total_input_tax)
		self.assertEqual(75, doc.vat_payable)

	def test_journal_output_vat_is_positive_like_invoice_output_vat(self):
		entry = frappe._dict(
			name="GLE-1", debit=0, credit=15, account="VAT Out", company="_T", modified="2026-07-01"
		)
		with patch("frappe.get_cached_value", return_value="ZAR"):
			output = {"classification": OUTPUT_CHANGE_IN_USE}
			enrich_journal_row(output, entry)
			payment = {"classification": "SARS Payment/Receipt"}
			enrich_journal_row(payment, entry)
		self.assertEqual(15, output["gl_tax_amount"])
		self.assertEqual(15, output["source_base_tax_amount"])
		self.assertEqual(-15, payment["gl_tax_amount"])

	def test_every_classification_option_reports_in_a_sars_field(self):
		options = {option for option in CLASSIFICATION_OPTIONS.split("\n") if option}
		transaction = json.loads(
			(
				PACKAGE_ROOT / "sa_vat/doctype/vat201_return_transaction/vat201_return_transaction.json"
			).read_text()
		)
		select = next(f for f in transaction["fields"] if f["fieldname"] == "classification")
		self.assertEqual(options, {option for option in select["options"].split("\n") if option})
		self.assertEqual(options - {"SARS Payment/Receipt"}, set(CLASSIFICATION_FIELDS))
		self.assertEqual("10 / 11", sars_field_for(OUTPUT_CHANGE_IN_USE))
		self.assertEqual("18", sars_field_for(INPUT_OTHER))


class TestVAT201EfilingFields(UnitTestCase):
	def test_sheet_lists_every_sars_field_in_form_order(self):
		doc = _return([_row(OUTPUT_STANDARD_NON_CAPITAL, 150, 1150), _row(INPUT_OTHER_LOCAL, 60)])
		sheet = build_efiling_fields(doc, rate=15)
		self.assertEqual(SARS_FIELD_ORDER, [row["field"] for row in sheet["fields"]])
		fields = {row["field"]: row for row in sheet["fields"]}
		self.assertEqual(150, fields["13"]["amount"])
		self.assertEqual(60, fields["19"]["amount"])
		self.assertEqual(90, fields["20"]["amount"])
		self.assertIsNone(fields["5"]["amount"])
		self.assertEqual("Not prepared", fields["7"]["source"])
		self.assertEqual("", fields["4"]["note"])
		self.assertEqual([], sheet["warnings"])

	def test_refund_shows_a_minus_sign_in_field_20(self):
		doc = _return([_row(INPUT_OTHER_LOCAL, 60)])
		field_20 = next(row for row in build_efiling_fields(doc, rate=15)["fields"] if row["field"] == "20")
		self.assertEqual(-60, field_20["amount"])
		self.assertIn("refund", field_20["note"])

	def test_ledger_vat_far_from_efiling_calculation_is_warned(self):
		doc = _return([_row(OUTPUT_STANDARD_NON_CAPITAL, 160, 1150)])
		sheet = build_efiling_fields(doc, rate=15)
		field_4 = next(row for row in sheet["fields"] if row["field"] == "4")
		self.assertIn("150.00", field_4["note"])
		self.assertEqual(1, len(sheet["warnings"]))

	def test_cents_of_rounding_are_noted_but_not_warned(self):
		doc = _return([_row(OUTPUT_STANDARD_NON_CAPITAL, 150.02, 1150)])
		sheet = build_efiling_fields(doc, rate=15)
		self.assertTrue(next(row for row in sheet["fields"] if row["field"] == "4")["note"])
		self.assertEqual([], sheet["warnings"])

	def test_legacy_box_18_types_point_to_the_sars_field(self):
		for adjustment_type, field in (
			("Second-hand Goods Notional Input", "15"),
			("Imported Services Adjustment", "12"),
		):
			with self.subTest(adjustment_type=adjustment_type):
				doc = _return([], other_input_adjustment=10, other_input_adjustment_type=adjustment_type)
				sheet = build_efiling_fields(doc, rate=15)
				self.assertIn(f"Field {field}", " ".join(sheet["warnings"]))

	def test_manual_change_in_use_output_asks_for_its_consideration(self):
		doc = _return([], change_in_use_output=15)
		sheet = build_efiling_fields(doc, rate=15)
		self.assertIn("Field 10", " ".join(sheet["warnings"]))

	def test_summary_csv_rows_follow_the_sheet(self):
		doc = _return([_row(OUTPUT_STANDARD_NON_CAPITAL, 150, 1150)])
		with (
			patch("za_local_core.sa_vat.efiling._standard_rate", return_value=15),
			patch.object(VAT201Return, "check_permission"),
		):
			rows = VAT201Return.get_summary_rows(doc)
		self.assertEqual(SARS_FIELD_ORDER, [row["box"] for row in rows])


class TestZAFilingPayments(UnitTestCase):
	def test_payment_status_for_liabilities_and_refunds(self):
		cases = (
			(0, 0, "Nil"),
			(0, 10, "Overpaid"),
			(100, 0, "Unpaid"),
			(100, 40, "Part Paid"),
			(100, 100, "Paid"),
			(100, 120, "Overpaid"),
			(-100, 0, "Refund Due"),
			(-100, -40, "Part Refunded"),
			(-100, -100, "Refund Received"),
			(-100, -130, "Excess Refund"),
		)
		for declared, paid, expected in cases:
			with self.subTest(declared=declared, paid=paid):
				self.assertEqual(expected, payment_status(declared, paid))

	def test_bank_amount_is_positive_when_paid_and_negative_when_received(self):
		pay = frappe._dict(doctype="Payment Entry", payment_type="Pay", base_paid_amount=90)
		receive = frappe._dict(doctype="Payment Entry", payment_type="Receive", base_received_amount=40)
		self.assertEqual(90, voucher_bank_amount(pay))
		self.assertEqual(-40, voucher_bank_amount(receive))
		journal = frappe._dict(
			doctype="Journal Entry",
			company="_T",
			accounts=[
				frappe._dict(account="Bank", debit=0, credit=90),
				frappe._dict(account="VAT Control", debit=90, credit=0),
			],
		)
		with patch("frappe.get_all", return_value=["Bank"]):
			self.assertEqual(90, voucher_bank_amount(journal))

	def test_review_checksum_ignores_the_amount_paid(self):
		filing = frappe.new_doc("ZA Filing")
		filing.update(
			{
				"company": "_T",
				"obligation": "_T-VAT201",
				"period_start": "2026-07-01",
				"period_end": "2026-07-31",
				"declared_amount": 90,
				"paid_amount": 0,
			}
		)
		before = filing._calculate_review_checksum()
		filing.paid_amount = 90
		self.assertEqual(before, filing._calculate_review_checksum())

	def test_patch_restamps_only_a_review_that_still_matches(self):
		filing = frappe.new_doc("ZA Filing")
		filing.update(
			{
				"name": "ZA-FIL-T",
				"company": "_T",
				"obligation": "_T-VAT201",
				"period_start": "2026-07-01",
				"period_end": "2026-07-31",
				"declared_amount": 90,
				"paid_amount": 0,
			}
		)
		payload = drop_paid_amount_from_review_checksum._review_payload(filing)
		filing.review_checksum = canonical_sha256({**payload, "paid_amount": 0.0})
		stale = frappe.new_doc("ZA Filing")
		stale.update({**filing.as_dict(), "name": "ZA-FIL-S", "review_checksum": "changed-since-review"})
		written = {}

		def db_set(doc):
			return lambda field, value, **kwargs: written.__setitem__(doc.name, value)

		filing.db_set = db_set(filing)
		stale.db_set = db_set(stale)
		with (
			patch("frappe.get_all", return_value=["ZA-FIL-T", "ZA-FIL-S"]),
			patch(
				"frappe.get_doc",
				side_effect=lambda _doctype, name: {"ZA-FIL-T": filing, "ZA-FIL-S": stale}[name],
			),
		):
			drop_paid_amount_from_review_checksum.execute()
		self.assertEqual({"ZA-FIL-T": filing._calculate_review_checksum()}, written)

	def test_payments_table_is_read_only_and_survives_approval(self):
		filing = json.loads(
			(PACKAGE_ROOT / "sa_localisation_core/doctype/za_filing/za_filing.json").read_text()
		)
		fields = {f["fieldname"]: f for f in filing["fields"]}
		for fieldname in ("payments", "paid_amount", "outstanding_amount", "payment_status"):
			with self.subTest(fieldname=fieldname):
				self.assertEqual(1, fields[fieldname].get("allow_on_submit"))
				self.assertEqual(1, fields[fieldname].get("read_only"))
				self.assertEqual(1, fields[fieldname].get("no_copy"))


class TestPaymentEndpoints(UnitTestCase):
	def test_payment_changes_need_submit_permission(self):
		from za_local_core.sa_localisation_core.doctype.za_filing.za_filing import ZAFiling

		filing = SimpleNamespace(
			check_permission=lambda permtype: (_ for _ in ()).throw(frappe.PermissionError(permtype))
		)
		for call in (
			lambda: ZAFiling.add_payment(filing, "Journal Entry", "JV-1"),
			lambda: ZAFiling.remove_payment(filing, "row"),
		):
			with self.assertRaises(frappe.PermissionError) as raised:
				call()
			self.assertEqual("submit", str(raised.exception))


class TestNoStoredSARSCredentials(UnitTestCase):
	def test_vat_settings_hold_no_sars_login(self):
		settings = json.loads(
			(
				PACKAGE_ROOT / "sa_vat/doctype/south_africa_vat_settings/south_africa_vat_settings.json"
			).read_text()
		)
		self.assertEqual([], [f["fieldname"] for f in settings["fields"] if f["fieldtype"] == "Password"])
		self.assertEqual([], [f["fieldname"] for f in settings["fields"] if "efiling" in f["fieldname"]])

	def test_patch_clears_saved_passwords_and_drops_the_columns(self):
		from za_local_core.patches.v1_7 import remove_sars_efiling_credentials as cleanup

		with (
			patch("frappe.db.delete") as delete,
			patch("frappe.db.has_column", return_value=True),
			patch("frappe.db.sql_ddl") as ddl,
			patch("frappe.clear_cache"),
		):
			cleanup.execute()
		delete.assert_called_once_with(
			"__Auth", {"doctype": cleanup.DOCTYPE, "fieldname": ["in", cleanup.FIELDS]}
		)
		self.assertEqual(2, ddl.call_count)
		self.assertIn("drop column `sars_efiling_password`", ddl.call_args_list[1].args[0])
