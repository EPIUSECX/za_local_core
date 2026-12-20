# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt, formatdate, getdate, today

from za_local_core.governance import stamp_evidence_checksum, validate_private_evidence
from za_local_core.localisation import is_south_african_company
from za_local_core.sa_vat.efiling import LEGACY_BOX_18_TYPES, build_efiling_fields, build_supporting_pack
from za_local_core.sa_vat.filing import create_filing, record_submission_receipt
from za_local_core.sa_vat.periods import (
	LEGACY_PERIOD_BY_CATEGORY,
	build_active_period_key,
	resolve_filing_category,
	validate_filing_period,
)
from za_local_core.sa_vat.reconciliation import (
	enrich_invoice_rows,
	enrich_journal_row,
	get_unread_vat_ledger_entries,
	set_parent_reconciliation,
	stamp_snapshot,
	verify_live_ledger,
	verify_snapshots,
)
from za_local_core.sa_vat.setup import VAT_RETURN_SETTING_FIELD_MAP, get_input_vat_accounts, get_vat_settings

OUTPUT_STANDARD_NON_CAPITAL = "Output - A Standard rate (excl capital goods)"
OUTPUT_STANDARD_CAPITAL = "Output - B Standard rate (only capital goods)"
OUTPUT_ZERO_LOCAL = "Output - C Zero Rated (excl goods exported)"
OUTPUT_ZERO_EXPORTED = "Output - D Zero Rated (only goods exported)"
OUTPUT_EXEMPT = "Output - E Exempt"
INPUT_CAPITAL_LOCAL = "Input - A Capital goods and/or services supplied to you (local)"
INPUT_CAPITAL_IMPORTED = "Input - B Capital goods imported"
INPUT_OTHER_LOCAL = "Input - C Other goods supplied to you (excl capital goods)"
INPUT_OTHER_IMPORTED = "Input - D Other goods imported (excl capital goods)"
OUTPUT_CHANGE_IN_USE = "Output - F Change in use and export of second-hand goods"
OUTPUT_OTHER = "Output - G Other and imported services"
INPUT_CHANGE_IN_USE = "Input - E Change in use"
INPUT_BAD_DEBTS = "Input - F Bad debts"
INPUT_OTHER = "Input - G Other"
SARS_PAYMENT_RECEIPT = "SARS Payment/Receipt"
CLASSIFIED = "Classified"
NEEDS_REVIEW = "Needs Review"
EXCLUDED = "Excluded"
SALES_STANDARD_CLASSIFICATIONS = {OUTPUT_STANDARD_NON_CAPITAL, OUTPUT_STANDARD_CAPITAL}
PURCHASE_INPUT_CLASSIFICATIONS = {
	INPUT_CAPITAL_LOCAL,
	INPUT_CAPITAL_IMPORTED,
	INPUT_OTHER_LOCAL,
	INPUT_OTHER_IMPORTED,
}


# The vouchers this working paper reads. VAT posted by any other voucher is sent for review.
READ_VOUCHER_TYPES = ("Sales Invoice", "Purchase Invoice", "Journal Entry")

CAPITAL_INPUT_CLASSIFICATIONS = {INPUT_CAPITAL_LOCAL, INPUT_CAPITAL_IMPORTED}
IMPORTED_INPUT_CLASSIFICATIONS = {INPUT_CAPITAL_IMPORTED, INPUT_OTHER_IMPORTED}


def is_output_classification(classification: str | None) -> bool:
	"""Output rows carry VAT on the credit side of the ledger; input rows on the debit side."""
	return (classification or "").startswith("Output - ")


def flag_input_vat_ledger_mismatch(rows, taxes, settings) -> None:
	"""VAT-2: a separate capital or import VAT ledger must agree with the row classification.

	When a company keeps capital-goods or import VAT in its own account, VAT posted to
	that account but classified otherwise (or the reverse) is sent for review instead of
	being reported under the wrong VAT201 field.
	"""
	posted = {tax.account_head for tax in taxes if flt(tax.get("tax_amount"))}
	checks = (
		(
			getattr(settings, "capital_input_vat_account", None),
			CAPITAL_INPUT_CLASSIFICATIONS,
			_("capital goods"),
		),
		(getattr(settings, "import_input_vat_account", None), IMPORTED_INPUT_CLASSIFICATIONS, _("import")),
	)
	for account, classifications, kind in checks:
		if not account:
			continue
		for row in rows:
			if row.get("classification_status") != CLASSIFIED or not flt(row.get("tax_amount")):
				continue
			in_ledger = account in posted
			classified = row.get("classification") in classifications
			if in_ledger == classified:
				continue
			row["classification_status"] = NEEDS_REVIEW
			row["classification_issue"] = (
				_("VAT is posted to the {0} VAT account {1}, but the line is classified {2}.").format(
					kind, account, row.get("classification")
				)
				if in_ledger
				else _(
					"The line is classified {0}, but its VAT is not posted to the {1} VAT account {2}."
				).format(row.get("classification"), kind, account)
			)


class VAT201Return(Document):
	def before_insert(self):
		if not self.amended_from:
			return
		self.status = "Draft"
		self.submission_reference = None
		self.transactions = []
		for fieldname in (
			"snapshot_generated_on",
			"source_vat_total",
			"gl_vat_total",
			"reconciliation_difference",
			"reconciliation_status",
			"live_ledger_sha256",
			"source_snapshot_sha256",
			"gl_snapshot_sha256",
			"working_paper_file",
			"working_paper_sha256",
			"za_filing",
		):
			self.set(fieldname, None)

	def validate(self):
		self.validate_company_scope()
		self.validate_dates()
		self.ensure_period_dates()
		self.set_filing_category()
		self.validate_filing_period()
		self.set_active_period_key()
		self.prevent_duplicate_open_return()
		self.set_submission_period()
		self.set_vat_registration_number()
		stamp_evidence_checksum(self, "adjustment_evidence", "adjustment_evidence_sha256")
		self.validate_manual_adjustments()
		self.calculate_totals()
		self.set_review_summary()
		set_parent_reconciliation(self)

	def validate_dates(self):
		if getdate(self.submission_date) > getdate(today()):
			frappe.throw(_("Submission Date cannot be in the future."))
		if self.from_date and self.to_date and getdate(self.from_date) > getdate(self.to_date):
			frappe.throw(_("From Date cannot be after To Date."))

	def prevent_duplicate_open_return(self):
		if not (self.company and self.from_date and self.to_date):
			return

		existing = frappe.get_all(
			"VAT201 Return",
			filters={
				"company": self.company,
				"from_date": self.from_date,
				"to_date": self.to_date,
				"docstatus": ["!=", 2],
				"name": ["!=", self.name or ""],
			},
			fields=["name", "status", "docstatus"],
			limit=1,
		)
		if existing:
			frappe.throw(
				_(
					"VAT201 Return {0} already exists for company {1} and period {2} to {3}. Cancel or amend the existing working paper before creating another."
				).format(existing[0].name, self.company, self.from_date, self.to_date)
			)

	def set_filing_category(self):
		legacy_period = self.tax_period
		if not self.filing_category and self.company:
			settings = frappe.db.get_value(
				"South Africa VAT Settings",
				{"company": self.company},
				["vat_filing_category", "vat_filing_frequency"],
				as_dict=True,
			)
			if settings:
				self.filing_category = settings.vat_filing_category
				legacy_period = legacy_period or settings.vat_filing_frequency

		self.filing_category = resolve_filing_category(
			self.filing_category,
			legacy_period,
			self.from_date,
			self.to_date,
		)
		self.tax_period = LEGACY_PERIOD_BY_CATEGORY[self.filing_category]

	def validate_filing_period(self):
		validate_filing_period(self.filing_category, self.from_date, self.to_date)

	def set_active_period_key(self):
		if self.docstatus == 2:
			self.active_period_key = None
			return
		self.active_period_key = build_active_period_key(self.company, self.from_date, self.to_date)

	def ensure_period_dates(self):
		if not hasattr(self, "from_date"):
			self.from_date = None
		if not hasattr(self, "to_date"):
			self.to_date = None

	def set_submission_period(self):
		if self.from_date and self.to_date:
			self.submission_period = (
				f"{formatdate(getdate(self.from_date))} to {formatdate(getdate(self.to_date))}"
			)
		else:
			self.submission_period = None

	def validate_company_scope(self):
		"""A VAT201 belongs only to a South African company with a VAT registration number."""
		if not self.company:
			return
		if not is_south_african_company(self.company):
			frappe.throw(_("VAT201 Returns apply only to companies with Country set to South Africa."))
		if not frappe.db.get_value("Company", self.company, "za_vat_number"):
			frappe.throw(
				_(
					"Company {0} has no VAT Registration Number; VAT201 Returns apply only to VAT vendors."
				).format(self.company)
			)

	def set_vat_registration_number(self):
		if self.company:
			self.vat_registration_number = frappe.db.get_value("Company", self.company, "za_vat_number") or ""

	def validate_manual_adjustments(self):
		if flt(self.other_input_adjustment) < 0:
			frappe.throw(_("Box 18 Other Input Tax Adjustment cannot be negative."))
		manual_adjustment = any(
			flt(value)
			for value in (
				self.change_in_use_input,
				self.bad_debts_input,
				self.other_input_adjustment,
				self.change_in_use_output,
				self.bad_debts_output,
				self.other_output,
			)
		)
		if flt(self.other_input_adjustment) and not self.other_input_adjustment_type:
			frappe.throw(_("Select the Box 18 Adjustment Type."))
		legacy_field = LEGACY_BOX_18_TYPES.get(self.other_input_adjustment_type or "")
		if legacy_field and flt(self.other_input_adjustment) and self.docstatus == 0:
			frappe.msgprint(
				_(
					"The SARS VAT201 guide reports {0} in Field {1}, not Field 18. Confirm the field with "
					"the VAT practitioner, or post the adjustment through a classified journal."
				).format(self.other_input_adjustment_type, legacy_field),
				indicator="orange",
				alert=True,
			)
		validate_private_evidence(
			self,
			"adjustment_evidence",
			checksum_field="adjustment_evidence_sha256",
			required=manual_adjustment,
		)

	def calculate_totals(self):
		transactions = [
			row
			for row in self.transactions
			if not row.is_cancelled and row.classification and row.classification_status == CLASSIFIED
		]

		self.standard_rated_supplies_non_capital = sum(
			flt(row.incl_tax_amount)
			for row in transactions
			if row.classification == OUTPUT_STANDARD_NON_CAPITAL
		)
		self.standard_rated_supplies_capital = sum(
			flt(row.incl_tax_amount) for row in transactions if row.classification == OUTPUT_STANDARD_CAPITAL
		)
		self.zero_rated_supplies_local = sum(
			flt(row.incl_tax_amount) for row in transactions if row.classification == OUTPUT_ZERO_LOCAL
		)
		self.zero_rated_supplies_exported = sum(
			flt(row.incl_tax_amount) for row in transactions if row.classification == OUTPUT_ZERO_EXPORTED
		)
		self.standard_rated_output_non_capital = sum(
			flt(row.tax_amount) for row in transactions if row.classification == OUTPUT_STANDARD_NON_CAPITAL
		)
		self.standard_rated_output_capital = sum(
			flt(row.tax_amount) for row in transactions if row.classification == OUTPUT_STANDARD_CAPITAL
		)
		self.capital_goods_input_local = sum(
			flt(row.tax_amount) for row in transactions if row.classification == INPUT_CAPITAL_LOCAL
		)
		self.capital_goods_input_imported = sum(
			flt(row.tax_amount) for row in transactions if row.classification == INPUT_CAPITAL_IMPORTED
		)
		self.other_goods_services_input_local = sum(
			flt(row.tax_amount) for row in transactions if row.classification == INPUT_OTHER_LOCAL
		)
		self.other_goods_services_input_imported = sum(
			flt(row.tax_amount) for row in transactions if row.classification == INPUT_OTHER_IMPORTED
		)
		self.exempt_supplies = sum(
			flt(row.incl_tax_amount) for row in transactions if row.classification == OUTPUT_EXEMPT
		)

		def tax_for(classification):
			return sum(flt(row.tax_amount) for row in transactions if row.classification == classification)

		# Fields 10 to 12 and 16 to 18: classified journals plus any evidenced manual adjustment.
		self.change_in_use_supplies = sum(
			flt(row.incl_tax_amount) for row in transactions if row.classification == OUTPUT_CHANGE_IN_USE
		)
		self.total_change_in_use_output = tax_for(OUTPUT_CHANGE_IN_USE) + flt(self.change_in_use_output)
		self.total_other_output = tax_for(OUTPUT_OTHER) + flt(self.bad_debts_output) + flt(self.other_output)
		self.total_change_in_use_input = tax_for(INPUT_CHANGE_IN_USE) + flt(self.change_in_use_input)
		self.total_bad_debts_input = tax_for(INPUT_BAD_DEBTS) + flt(self.bad_debts_input)
		self.total_other_input = tax_for(INPUT_OTHER) + flt(self.get("other_input_adjustment"))

		self.standard_rated_supplies = flt(self.standard_rated_supplies_non_capital) + flt(
			self.standard_rated_supplies_capital
		)
		self.zero_rated_supplies = flt(self.zero_rated_supplies_local) + flt(
			self.zero_rated_supplies_exported
		)
		self.total_supplies = (
			flt(self.standard_rated_supplies) + flt(self.zero_rated_supplies) + flt(self.exempt_supplies)
		)
		self.standard_rated_output = flt(self.standard_rated_output_non_capital) + flt(
			self.standard_rated_output_capital
		)
		self.capital_goods_input = flt(self.capital_goods_input_local) + flt(
			self.capital_goods_input_imported
		)
		self.other_goods_services_input = flt(self.other_goods_services_input_local) + flt(
			self.other_goods_services_input_imported
		)

		self.total_output_tax = (
			flt(self.standard_rated_output)
			+ flt(self.total_change_in_use_output)
			+ flt(self.total_other_output)
		)
		self.total_input_tax = (
			flt(self.capital_goods_input)
			+ flt(self.other_goods_services_input)
			+ flt(self.total_change_in_use_input)
			+ flt(self.total_bad_debts_input)
			+ flt(self.total_other_input)
		)
		if self.total_output_tax > self.total_input_tax:
			self.vat_payable = self.total_output_tax - self.total_input_tax
			self.vat_refundable = 0
		else:
			self.vat_refundable = self.total_input_tax - self.total_output_tax
			self.vat_payable = 0

		if self.vat_payable > 0:
			self.total_amount_payable = self.vat_payable - flt(self.diesel_refund)
			if self.total_amount_payable < 0:
				self.vat_refundable = abs(self.total_amount_payable)
				self.total_amount_payable = 0
		else:
			self.total_amount_payable = 0
			self.vat_refundable = self.vat_refundable + flt(self.diesel_refund)

	def set_review_summary(self):
		review_rows = [
			row
			for row in self.transactions
			if not row.is_cancelled and getattr(row, "classification_status", None) == NEEDS_REVIEW
		]
		self.unresolved_transaction_count = len(review_rows)
		self.unresolved_issues_summary = "\n".join(
			f"{row.voucher_type} {row.voucher_no}: {row.classification_issue}"
			for row in review_rows[:10]
			if row.classification_issue
		)

	def before_submit(self):
		review_rows = [
			row
			for row in self.transactions
			if not row.is_cancelled and getattr(row, "classification_status", None) == NEEDS_REVIEW
		]
		if review_rows:
			frappe.throw(
				_("Please resolve the remaining {0} VAT201 review items before submitting.").format(
					len(review_rows)
				)
			)
		settings = get_vat_settings(self.company)
		verify_snapshots(self)
		verify_live_ledger(self, settings)
		if not self.filing_due_date or not self.filing_reviewer or not self.filing_approver:
			frappe.throw(_("Filing Due Date, Independent Filing Reviewer and Filing Approver are required."))

	def on_submit(self):
		settings = get_vat_settings(self.company)
		updates = {}
		if self.status == "Draft":
			updates["status"] = "Prepared"
		if not self.submission_reference:
			updates["submission_reference"] = f"VAT201-{self.name}-{frappe.utils.random_string(8)}"
		if updates:
			self.db_set(updates, update_modified=False)
		create_filing(self, settings)

	def before_cancel(self):
		if not self.za_filing:
			return
		# The VAT201 return owns the Link to ZA Filing. Frappe therefore prevents
		# cancelling the filing while this return is still submitted. Cancel any
		# external receipt first, then cancel the return, and finally cancel the
		# filing with its recorded approver. This preserves every audit link and
		# avoids a circular cancellation dependency.
		active_receipt = frappe.db.get_value(
			"ZA Submission Receipt",
			{"filing": self.za_filing, "docstatus": 1},
			"name",
		)
		if active_receipt:
			frappe.throw(
				_("Cancel the linked submission receipt {0} before cancelling this VAT201 return.").format(
					active_receipt
				)
			)

	def on_cancel(self):
		# A cancelled return must release the database-enforced active-period key
		# so Frappe's normal Amend workflow can create its replacement.
		self.db_set("active_period_key", None, update_modified=False)

	@frappe.whitelist(methods=["POST"])
	def record_submission_receipt(
		self,
		authority_reference: str,
		response_status: str,
		evidence_file: str,
		sha256_checksum: str,
		submitted_by: str,
		submitted_at: str | None = None,
		notes: str | None = None,
	):
		self.check_permission("read")
		if self.docstatus != 1:
			frappe.throw(_("Only a submitted VAT201 return can record SARS submission evidence."))
		receipt = record_submission_receipt(
			self,
			authority_reference=authority_reference,
			response_status=response_status,
			evidence_file=evidence_file,
			sha256_checksum=sha256_checksum,
			submitted_by=submitted_by,
			submitted_at=submitted_at,
			notes=notes,
		)
		return receipt

	@frappe.whitelist(methods=["GET"])
	def submit_to_sars(self):
		self.check_permission("read")
		frappe.throw(
			_(
				"Direct SARS electronic submission is not supported in this release. Export your VAT201 working papers and complete filing manually through SARS eFiling."
			)
		)

	@frappe.whitelist(methods=["GET"])
	def get_summary_rows(self):
		self.check_permission("read")
		return [
			{"box": row["field"], "label": row["label"], "amount": row["amount"]}
			for row in build_efiling_fields(self)["fields"]
		]

	@frappe.whitelist(methods=["GET"])
	def get_efiling_fields(self):
		"""Every VAT201 field in eFiling order, for keying the return and checking it."""
		self.check_permission("read")
		return build_efiling_fields(self)

	@frappe.whitelist(methods=["POST"])
	def build_supporting_pack(self):
		"""Zip the evidence SARS asks for when it verifies this return."""
		self.check_permission("read")
		return build_supporting_pack(self)

	@frappe.whitelist(methods=["GET"])
	def get_linked_transaction_rows(self):
		self.check_permission("read")
		rows = []
		for row in self.transactions:
			rows.append(
				{
					"gl_entry": row.gl_entry,
					"voucher_type": row.voucher_type,
					"voucher_no": row.voucher_no,
					"posting_date": row.posting_date,
					"taxes_and_charges": row.taxes_and_charges,
					"tax_account_debit": row.tax_account_debit,
					"tax_account_credit": row.tax_account_credit,
					"tax_amount": row.tax_amount,
					"incl_tax_amount": row.incl_tax_amount,
					"classification": row.classification,
					"classification_status": row.classification_status,
					"classification_issue": row.classification_issue,
					"input_treatment": row.input_treatment,
					"deduction_percentage": row.deduction_percentage,
					"non_deductible_tax_amount": row.non_deductible_tax_amount,
					"source_base_tax_amount": row.source_base_tax_amount,
					"gl_tax_amount": row.gl_tax_amount,
					"reconciliation_difference": row.reconciliation_difference,
					"reconciliation_status": row.reconciliation_status,
					"source_snapshot_sha256": row.source_snapshot_sha256,
					"gl_snapshot_sha256": row.gl_snapshot_sha256,
					"is_cancelled": row.is_cancelled,
				}
			)
		return rows

	@frappe.whitelist(methods=["POST"])
	def get_vat_transactions(self):
		self.check_permission("write")
		if not self.company or not self.from_date or not self.to_date:
			frappe.throw(_("Company, From Date, and To Date are required."))
		if self.docstatus != 0 or self.status != "Draft":
			frappe.throw(_("Only draft VAT201 working papers can refresh linked transactions."))

		settings = get_vat_settings(self.company)
		if not settings.output_vat_account or not settings.input_vat_account:
			frappe.throw(
				_("VAT accounts are not configured in South Africa VAT Settings for company {0}.").format(
					self.company
				)
			)

		rows = []
		rows.extend(self.get_sales_invoice_rows(settings))
		rows.extend(self.get_purchase_invoice_rows(settings))
		rows.extend(self.get_journal_entry_rows(settings))
		rows.extend(self.get_unread_ledger_rows(settings))

		self.transactions = []
		for row in rows:
			self.append("transactions", row)

		self.calculate_totals()
		self.set_review_summary()
		self.set_submission_period()
		stamp_snapshot(self, settings)
		unclassified_count = len(
			[
				row
				for row in rows
				if row.get("classification_status") == NEEDS_REVIEW and not row.get("is_cancelled")
			]
		)
		self.save()
		return self.get_vat_transactions_feedback(len(rows), unclassified_count)

	def get_vat_transactions_feedback(self, transaction_count, unclassified_count):
		warnings = []
		if unclassified_count:
			warnings.append(
				_("{0} linked VAT transactions still need practitioner review.").format(unclassified_count)
			)

		return {
			"title": _("VAT Transactions Fetched"),
			"indicator": "orange" if warnings else "green",
			"message": _("VAT transactions were fetched and classified for this VAT201 working paper."),
			"details": [
				{"label": _("Company"), "value": self.company},
				{"label": _("Period"), "value": self.submission_period},
				{"label": _("Linked Transactions"), "value": transaction_count},
				{"label": _("Needs Review"), "value": unclassified_count},
				{"label": _("VAT Payable"), "value": self.vat_payable},
				{"label": _("VAT Refundable"), "value": self.vat_refundable},
			],
			"warnings": warnings,
			"next_steps": [
				_("Review any transactions marked Needs Review."),
				_("Open the linked transactions report to inspect the VAT evidence."),
				_("Export the VAT201 summary and linked transactions when the working paper is ready."),
			],
			"transaction_count": transaction_count,
			"unclassified_count": unclassified_count,
		}

	def get_sales_invoice_rows(self, settings):
		rows = []
		invoices = frappe.get_all(
			"Sales Invoice",
			filters={
				"company": self.company,
				"docstatus": 1,
				"posting_date": ["between", [self.from_date, self.to_date]],
			},
			fields=[
				"name",
				"posting_date",
				"taxes_and_charges",
				"base_net_total",
				"is_return",
				"currency",
				"conversion_rate",
				"modified",
			],
		)
		for invoice in invoices:
			sign = self.get_invoice_sign(invoice)
			default_classification = self.get_template_classification(
				settings, invoice.taxes_and_charges, "Sales Invoice"
			)
			item_groups = self.get_invoice_item_groups(
				invoice.name,
				"Sales Invoice Item",
				self.classify_sales_item_category,
				default_classification,
				sign,
			)
			taxes = frappe.get_all(
				"Sales Taxes and Charges",
				filters={"parent": invoice.name, "account_head": settings.output_vat_account},
				fields=[
					"name",
					"rate",
					"tax_amount as source_tax_amount",
					"base_tax_amount as tax_amount",
					"base_tax_amount",
					"total",
				],
				order_by="idx asc",
			)
			invoice_rows = self.build_sales_invoice_rows(
				invoice=invoice,
				item_groups=item_groups,
				taxes=taxes,
				default_classification=default_classification,
				sign=sign,
			)
			enrich_invoice_rows(invoice_rows, invoice, taxes, settings.output_vat_account, "Sales Invoice")
			rows.extend(invoice_rows)
		return rows

	def get_purchase_invoice_rows(self, settings):
		rows = []
		invoices = frappe.get_all(
			"Purchase Invoice",
			filters={
				"company": self.company,
				"docstatus": 1,
				"posting_date": ["between", [self.from_date, self.to_date]],
			},
			fields=[
				"name",
				"posting_date",
				"taxes_and_charges",
				"base_net_total",
				"is_return",
				"currency",
				"conversion_rate",
				"modified",
			],
		)
		for invoice in invoices:
			sign = self.get_invoice_sign(invoice)
			default_classification = self.get_template_classification(
				settings, invoice.taxes_and_charges, "Purchase Invoice"
			)
			item_groups = self.get_invoice_item_groups(
				invoice.name,
				"Purchase Invoice Item",
				self.classify_purchase_item_category,
				default_classification,
				sign,
			)
			input_accounts = get_input_vat_accounts(settings)
			taxes = frappe.get_all(
				"Purchase Taxes and Charges",
				filters={"parent": invoice.name, "account_head": ["in", input_accounts]},
				fields=[
					"name",
					"account_head",
					"rate",
					"tax_amount as source_tax_amount",
					"base_tax_amount as tax_amount",
					"base_tax_amount",
					"base_total as total",
				],
				order_by="idx asc",
			)
			invoice_rows = self.build_purchase_invoice_rows(
				invoice=invoice,
				item_groups=item_groups,
				taxes=taxes,
				default_classification=default_classification,
				sign=sign,
			)
			# Call through the current controller class so tests and long-lived workers
			# cannot dispatch to a stale pre-migrate controller instance.
			VAT201Return.apply_purchase_input_treatment(self, invoice, invoice_rows)
			flag_input_vat_ledger_mismatch(invoice_rows, taxes, settings)
			posted_accounts = sorted({tax.account_head for tax in taxes}) or [settings.input_vat_account]
			enrich_invoice_rows(invoice_rows, invoice, taxes, posted_accounts, "Purchase Invoice")
			rows.extend(invoice_rows)
		return rows

	def get_tracked_tax_accounts(self, settings) -> set[str]:
		vat_account_rows = getattr(settings, "vat_accounts", None) or getattr(settings, "tax_accounts", [])
		tax_accounts = {row.account for row in vat_account_rows if row.account}
		tax_accounts.update(get_input_vat_accounts(settings))
		tax_accounts.discard(None)
		return tax_accounts

	def get_unread_ledger_rows(self, settings):
		"""VAT posted by a voucher this working paper does not read is sent for review.

		The totals come from invoices and journals. VAT that a Payment Entry or another
		voucher posts to a tracked VAT account would otherwise stay in the ledger, outside
		the return, while the working paper still reads Reconciled.
		"""
		tax_accounts = self.get_tracked_tax_accounts(settings)
		tax_accounts.add(getattr(settings, "output_vat_account", None))
		tax_accounts.discard(None)
		rows = []
		for entry in get_unread_vat_ledger_entries(
			self.company, self.from_date, self.to_date, tax_accounts, READ_VOUCHER_TYPES
		):
			tax_amount = flt(entry.debit) or -flt(entry.credit)
			transaction = self.make_transaction_row(
				voucher_type=entry.voucher_type,
				voucher_no=entry.voucher_no,
				posting_date=entry.posting_date,
				gl_entry=entry.name,
				tax_account_debit=flt(entry.debit),
				tax_account_credit=flt(entry.credit),
				tax_amount=tax_amount,
				incl_tax_amount=tax_amount,
				classification_status=NEEDS_REVIEW,
				classification_issue=_(
					"VAT posted to {0} by a {1} is not read into the VAT201 working paper. Post this VAT through a Sales Invoice, a Purchase Invoice or a Journal Entry, or reverse it."
				).format(entry.account, _(entry.voucher_type)),
				classification_debugging=f"Unread voucher type {entry.voucher_type}",
			)
			enrich_journal_row(transaction, entry)
			rows.append(transaction)
		return rows

	def get_journal_entry_rows(self, settings):
		rows = []
		tax_accounts = self.get_tracked_tax_accounts(settings)
		classified_accounts = set(
			frappe.get_all(
				"Account",
				filters={"company": self.company},
				or_filters=[
					["custom_vat_return_debit_classification", "not in", ["", None]],
					["custom_vat_return_credit_classification", "not in", ["", None]],
				],
				pluck="name",
			)
		)
		gl_rows = frappe.get_all(
			"GL Entry",
			filters={
				"company": self.company,
				"voucher_type": "Journal Entry",
				"posting_date": ["between", [self.from_date, self.to_date]],
				"account": ["in", list(tax_accounts | classified_accounts)],
				# A cancelled journal and its reversal net to nil and never enter the
				# return. Linking them would also fail: the row's voucher link points
				# at a cancelled document, which Frappe refuses on save.
				"is_cancelled": 0,
			},
			fields=[
				"name",
				"voucher_no",
				"posting_date",
				"account",
				"debit",
				"credit",
				"is_cancelled",
				"modified",
				"company",
			],
			order_by="posting_date asc, creation asc",
		)

		by_voucher = {}
		for row in gl_rows:
			by_voucher.setdefault(row.voucher_no, []).append(row)

		for voucher_no, voucher_rows in by_voucher.items():
			jea_rows = frappe.get_all(
				"Journal Entry Account",
				filters={"parent": voucher_no},
				fields=[
					"account",
					"debit_in_account_currency as debit",
					"credit_in_account_currency as credit",
					"idx",
				],
				order_by="idx asc",
			)
			tax_entries = [row for row in voucher_rows if row.account in tax_accounts]
			if tax_entries:
				available_non_tax = [row for row in jea_rows if row.account not in tax_accounts]
				for entry in tax_entries:
					classification = None
					debug = []
					tax_amount = flt(entry.debit) or -flt(entry.credit)
					tax_side = "debit" if flt(entry.debit) > 0 else "credit"
					candidate = self.find_matching_non_tax_leg(available_non_tax, tax_side)
					if candidate:
						available_non_tax.remove(candidate)
						classification = self.get_account_classification(candidate.account, tax_side)
						debug.append(f"Matched non-tax leg {candidate.account}")
						incl_tax_amount = (
							flt(candidate.debit) if tax_side == "debit" else -flt(candidate.credit)
						) + tax_amount
					else:
						incl_tax_amount = tax_amount
						if self.is_sars_settlement_entry(jea_rows, tax_accounts):
							classification = SARS_PAYMENT_RECEIPT
							debug.append("Matched bank/cash settlement pattern")

					if is_output_classification(classification):
						# Output VAT is a credit: report it, and its consideration, as positive.
						tax_amount, incl_tax_amount = -tax_amount, -incl_tax_amount
					transaction = self.make_transaction_row(
						voucher_type="Journal Entry",
						voucher_no=voucher_no,
						posting_date=entry.posting_date,
						gl_entry=entry.name,
						tax_account_debit=flt(entry.debit),
						tax_account_credit=flt(entry.credit),
						tax_amount=tax_amount,
						incl_tax_amount=incl_tax_amount,
						classification=classification,
						classification_status=CLASSIFIED if classification else NEEDS_REVIEW,
						classification_issue=None
						if classification
						else _("No valid non-tax classification pair matched this VAT journal leg."),
						classification_debugging="\n".join(debug),
						is_cancelled=entry.is_cancelled,
					)
					enrich_journal_row(transaction, entry)
					rows.append(transaction)
			else:
				for entry in voucher_rows:
					side = "debit" if flt(entry.debit) > 0 else "credit"
					classification = self.get_account_classification(entry.account, side)
					if not classification:
						continue
					transaction = self.make_transaction_row(
						voucher_type="Journal Entry",
						voucher_no=voucher_no,
						posting_date=entry.posting_date,
						gl_entry=entry.name,
						tax_account_debit=flt(entry.debit),
						tax_account_credit=flt(entry.credit),
						tax_amount=0,
						incl_tax_amount=(flt(entry.debit) - flt(entry.credit))
						* (-1 if is_output_classification(classification) else 1),
						classification=classification,
						classification_status=CLASSIFIED,
						classification_debugging=f"Classified directly from account {entry.account}",
						is_cancelled=entry.is_cancelled,
					)
					enrich_journal_row(transaction, entry)
					rows.append(transaction)

		return rows

	def find_matching_non_tax_leg(self, rows, tax_side):
		candidates = []
		for row in rows:
			if tax_side == "debit" and flt(row.debit) > 0:
				if self.get_account_classification(row.account, "debit"):
					candidates.append(row)
			elif tax_side == "credit" and flt(row.credit) > 0:
				if self.get_account_classification(row.account, "credit"):
					candidates.append(row)
		candidates.sort(key=lambda row: flt(row.debit or row.credit), reverse=True)
		return candidates[0] if candidates else None

	def is_sars_settlement_entry(self, rows, tax_accounts):
		non_tax_rows = [row for row in rows if row.account not in tax_accounts]
		if len(non_tax_rows) != 1:
			return False
		account_type = frappe.get_cached_value("Account", non_tax_rows[0].account, "account_type")
		return account_type in {"Bank", "Cash"}

	def get_account_classification(self, account, side):
		fieldname = (
			"custom_vat_return_debit_classification"
			if side == "debit"
			else "custom_vat_return_credit_classification"
		)
		return frappe.db.get_value("Account", account, fieldname)

	def get_template_classification(self, settings, template, reference_doctype):
		# An invoice without a template must not match a mapping field that is still empty.
		if not template:
			return None
		for entry in VAT_RETURN_SETTING_FIELD_MAP:
			if entry["reference_doctype"] != reference_doctype:
				continue
			if getattr(settings, entry["field_name"], None) == template:
				return entry["classification"]
		return None

	def get_invoice_item_groups(self, parent, item_doctype, classifier, default_classification, sign):
		item_groups = {}
		for item in frappe.get_all(
			item_doctype,
			filters={"parent": parent},
			fields=["base_net_amount", "custom_sa_vat_category"],
		):
			classification = classifier(item.custom_sa_vat_category) or default_classification
			if not classification:
				continue
			item_groups.setdefault(classification, 0)
			item_groups[classification] += flt(item.base_net_amount) * sign
		return item_groups

	def get_invoice_sign(self, invoice):
		# ERPNext normally stores return totals as negative values. Older/imported
		# returns can be positive, so only apply a corrective sign in that case.
		return -1 if cint(invoice.is_return) and flt(invoice.base_net_total) > 0 else 1

	def build_sales_invoice_rows(self, invoice, item_groups, taxes, default_classification, sign):
		rows = []
		total_tax = sum(flt(tax.tax_amount) for tax in taxes) * sign
		total_amount = flt(invoice.base_net_total) * sign
		total_consideration = total_amount + total_tax

		if taxes:
			if item_groups:
				invalid_item_classes = [
					classification
					for classification in item_groups
					if classification not in SALES_STANDARD_CLASSIFICATIONS
					and classification not in {OUTPUT_ZERO_LOCAL, OUTPUT_ZERO_EXPORTED, OUTPUT_EXEMPT}
				]
				if invalid_item_classes:
					return [
						self.make_transaction_row(
							voucher_type="Sales Invoice",
							voucher_no=invoice.name,
							posting_date=invoice.posting_date,
							taxes_and_charges=invoice.taxes_and_charges,
							tax_amount=total_tax,
							incl_tax_amount=total_consideration,
							classification_status=NEEDS_REVIEW,
							classification_issue=_(
								"Invoice item VAT categories produced unsupported sales classifications."
							),
							classification_debugging=", ".join(invalid_item_classes),
						)
					]

				standard_groups = {
					classification: amount
					for classification, amount in item_groups.items()
					if classification in SALES_STANDARD_CLASSIFICATIONS
				}
				zero_or_exempt_groups = {
					classification: amount
					for classification, amount in item_groups.items()
					if classification in {OUTPUT_ZERO_LOCAL, OUTPUT_ZERO_EXPORTED, OUTPUT_EXEMPT}
				}

				if total_tax and not standard_groups:
					return [
						self.make_transaction_row(
							voucher_type="Sales Invoice",
							voucher_no=invoice.name,
							posting_date=invoice.posting_date,
							taxes_and_charges=invoice.taxes_and_charges,
							tax_amount=total_tax,
							incl_tax_amount=total_consideration,
							classification_status=NEEDS_REVIEW,
							classification_issue=_(
								"Posted sales VAT exists, but no standard-rated classification could be derived from mappings or item categories."
							),
							classification_debugging=f"Template: {invoice.taxes_and_charges}",
						)
					]

				rows.extend(
					self.allocate_tax_by_group(invoice, standard_groups, total_tax, invoice.taxes_and_charges)
				)
				for classification, amount in zero_or_exempt_groups.items():
					rows.append(
						self.make_transaction_row(
							voucher_type="Sales Invoice",
							voucher_no=invoice.name,
							posting_date=invoice.posting_date,
							taxes_and_charges=invoice.taxes_and_charges,
							tax_amount=0,
							incl_tax_amount=amount,
							classification=classification,
							classification_status=CLASSIFIED,
							classification_debugging="Classified from item VAT category with zero posted VAT.",
						)
					)
				return rows

			if default_classification:
				return [
					self.make_transaction_row(
						voucher_type="Sales Invoice",
						voucher_no=invoice.name,
						posting_date=invoice.posting_date,
						taxes_and_charges=invoice.taxes_and_charges,
						tax_amount=total_tax,
						incl_tax_amount=total_consideration,
						classification=default_classification,
						classification_status=CLASSIFIED,
						classification_debugging=f"Classified from sales tax template {invoice.taxes_and_charges}",
					)
				]

			return [
				self.make_transaction_row(
					voucher_type="Sales Invoice",
					voucher_no=invoice.name,
					posting_date=invoice.posting_date,
					taxes_and_charges=invoice.taxes_and_charges,
					tax_amount=total_tax,
					incl_tax_amount=total_consideration,
					classification_status=NEEDS_REVIEW,
					classification_issue=_(
						"Posted sales VAT exists, but no explicit VAT201 mapping or supported item VAT category was found."
					),
				)
			]

		if item_groups:
			return [
				self.make_transaction_row(
					voucher_type="Sales Invoice",
					voucher_no=invoice.name,
					posting_date=invoice.posting_date,
					taxes_and_charges=invoice.taxes_and_charges,
					tax_amount=0,
					incl_tax_amount=amount,
					classification=classification,
					classification_status=CLASSIFIED,
					classification_debugging="Classified from zero/exempt item VAT category with no posted VAT.",
				)
				for classification, amount in item_groups.items()
				if classification in {OUTPUT_ZERO_LOCAL, OUTPUT_ZERO_EXPORTED, OUTPUT_EXEMPT}
			] or [
				self.make_transaction_row(
					voucher_type="Sales Invoice",
					voucher_no=invoice.name,
					posting_date=invoice.posting_date,
					taxes_and_charges=invoice.taxes_and_charges,
					tax_amount=0,
					incl_tax_amount=total_amount,
					classification_status=NEEDS_REVIEW,
					classification_issue=_(
						"Item VAT categories exist, but the invoice has no posted VAT rows and no zero-rated/exempt classification could be derived confidently."
					),
				)
			]

		if default_classification in {OUTPUT_ZERO_LOCAL, OUTPUT_ZERO_EXPORTED, OUTPUT_EXEMPT}:
			return [
				self.make_transaction_row(
					voucher_type="Sales Invoice",
					voucher_no=invoice.name,
					posting_date=invoice.posting_date,
					taxes_and_charges=invoice.taxes_and_charges,
					tax_amount=0,
					incl_tax_amount=total_amount,
					classification=default_classification,
					classification_status=CLASSIFIED,
					classification_debugging=f"Classified from explicit zero/exempt sales template {invoice.taxes_and_charges}",
				)
			]

		if default_classification in SALES_STANDARD_CLASSIFICATIONS:
			return [
				self.make_transaction_row(
					voucher_type="Sales Invoice",
					voucher_no=invoice.name,
					posting_date=invoice.posting_date,
					taxes_and_charges=invoice.taxes_and_charges,
					tax_amount=0,
					incl_tax_amount=total_amount,
					classification_status=NEEDS_REVIEW,
					classification_issue=_(
						"Sales template maps to a standard-rated VAT201 box, but no posted VAT rows were found on the invoice."
					),
				)
			]

		return []

	def build_purchase_invoice_rows(self, invoice, item_groups, taxes, default_classification, sign):
		total_tax = sum(flt(tax.tax_amount) for tax in taxes) * sign
		total_amount = flt(invoice.base_net_total) * sign
		total_consideration = total_amount + total_tax

		if taxes:
			if item_groups:
				input_groups = {
					classification: amount
					for classification, amount in item_groups.items()
					if classification in PURCHASE_INPUT_CLASSIFICATIONS
				}
				unsupported_groups = {
					classification: amount
					for classification, amount in item_groups.items()
					if classification not in PURCHASE_INPUT_CLASSIFICATIONS
				}
				if total_tax and not input_groups:
					return [
						self.make_transaction_row(
							voucher_type="Purchase Invoice",
							voucher_no=invoice.name,
							posting_date=invoice.posting_date,
							taxes_and_charges=invoice.taxes_and_charges,
							tax_amount=total_tax,
							incl_tax_amount=total_consideration,
							classification_status=NEEDS_REVIEW,
							classification_issue=_(
								"Posted purchase VAT exists, but no deductible input classification could be derived from mappings or item categories."
							),
							classification_debugging=f"Template: {invoice.taxes_and_charges}",
						)
					]

				rows = self.allocate_tax_by_group(
					invoice, input_groups, total_tax, invoice.taxes_and_charges, is_purchase=True
				)
				for classification, amount in unsupported_groups.items():
					rows.append(
						self.make_transaction_row(
							voucher_type="Purchase Invoice",
							voucher_no=invoice.name,
							posting_date=invoice.posting_date,
							taxes_and_charges=invoice.taxes_and_charges,
							tax_amount=0,
							incl_tax_amount=amount,
							classification_status=EXCLUDED,
							classification_issue=_(
								"Purchase line is zero-rated/exempt or otherwise non-deductible and is excluded from VAT201 input tax totals."
							),
							classification_debugging=f"Excluded item category classification: {classification}",
						)
					)
				return rows

			if default_classification in PURCHASE_INPUT_CLASSIFICATIONS:
				return [
					self.make_transaction_row(
						voucher_type="Purchase Invoice",
						voucher_no=invoice.name,
						posting_date=invoice.posting_date,
						taxes_and_charges=invoice.taxes_and_charges,
						tax_amount=total_tax,
						incl_tax_amount=total_consideration,
						classification=default_classification,
						classification_status=CLASSIFIED,
						classification_debugging=f"Classified from purchase tax template {invoice.taxes_and_charges}",
					)
				]

			return [
				self.make_transaction_row(
					voucher_type="Purchase Invoice",
					voucher_no=invoice.name,
					posting_date=invoice.posting_date,
					taxes_and_charges=invoice.taxes_and_charges,
					tax_amount=total_tax,
					incl_tax_amount=total_consideration,
					classification_status=NEEDS_REVIEW,
					classification_issue=_(
						"Posted purchase VAT exists, but no explicit deductible VAT201 mapping was found."
					),
				)
			]

		if item_groups:
			return [
				self.make_transaction_row(
					voucher_type="Purchase Invoice",
					voucher_no=invoice.name,
					posting_date=invoice.posting_date,
					taxes_and_charges=invoice.taxes_and_charges,
					tax_amount=0,
					incl_tax_amount=amount,
					classification_status=EXCLUDED,
					classification_issue=_(
						"Purchase line carries no posted deductible VAT and is excluded from VAT201 input totals."
					),
					classification_debugging=f"Excluded item category classification: {classification}",
				)
				for classification, amount in item_groups.items()
			]

		if default_classification in PURCHASE_INPUT_CLASSIFICATIONS:
			return [
				self.make_transaction_row(
					voucher_type="Purchase Invoice",
					voucher_no=invoice.name,
					posting_date=invoice.posting_date,
					taxes_and_charges=invoice.taxes_and_charges,
					tax_amount=0,
					incl_tax_amount=total_amount,
					classification_status=NEEDS_REVIEW,
					classification_issue=_(
						"Purchase template maps to a deductible VAT201 box, but no posted VAT rows were found on the invoice."
					),
				)
			]

		return []

	def allocate_tax_by_group(self, invoice, groups, total_tax, template, is_purchase=False):
		rows = []
		if not groups:
			return rows
		total_group_amount = sum(flt(amount) for amount in groups.values())
		allocated_tax = 0
		group_items = list(groups.items())
		for idx, (classification, amount) in enumerate(group_items, start=1):
			if idx == len(group_items):
				tax_amount = total_tax - allocated_tax
			else:
				tax_amount = flt(total_tax * (flt(amount) / total_group_amount)) if total_group_amount else 0
				allocated_tax += tax_amount
			rows.append(
				self.make_transaction_row(
					voucher_type="Purchase Invoice" if is_purchase else "Sales Invoice",
					voucher_no=invoice.name,
					posting_date=invoice.posting_date,
					taxes_and_charges=template,
					tax_account_debit=abs(tax_amount)
					if (is_purchase and tax_amount > 0) or (not is_purchase and tax_amount < 0)
					else 0,
					tax_account_credit=abs(tax_amount)
					if (is_purchase and tax_amount < 0) or (not is_purchase and tax_amount > 0)
					else 0,
					tax_amount=tax_amount,
					incl_tax_amount=amount + tax_amount,
					classification=classification,
					classification_status=CLASSIFIED,
					classification_debugging="Allocated from posted tax evidence across mapped invoice item groups.",
				)
			)
		return rows

	def apply_purchase_input_treatment(self, invoice, rows):
		"""Apply only input treatments that can be proved from the current invoice model."""
		items = frappe.get_all(
			"Purchase Invoice Item",
			filters={"parent": invoice.name},
			fields=[
				"base_net_amount",
				"custom_sa_vat_category",
				"za_vat_input_treatment",
				"za_vat_deduction_percentage",
				"za_vat_treatment_evidence",
			],
		)
		treatments = {
			(
				(item.za_vat_input_treatment or "Fully Deductible").strip(),
				flt(item.za_vat_deduction_percentage or 100),
				(item.za_vat_treatment_evidence or "").strip(),
			)
			for item in items
			if flt(item.base_net_amount)
			and self.classify_purchase_item_category(item.custom_sa_vat_category)
			in PURCHASE_INPUT_CLASSIFICATIONS
		}
		if not treatments:
			return
		if len(treatments) != 1:
			for row in rows:
				if row.get("classification") in PURCHASE_INPUT_CLASSIFICATIONS:
					row["classification_status"] = NEEDS_REVIEW
					row["classification_issue"] = _(
						"Mixed input treatments require line-level VAT evidence and practitioner allocation."
					)
			return

		treatment, percentage, evidence = treatments.pop()
		for row in rows:
			if row.get("classification") not in PURCHASE_INPUT_CLASSIFICATIONS:
				continue
			gross_tax = flt(row.get("tax_amount"), 2)
			row["gross_tax_amount"] = gross_tax
			row["input_treatment"] = treatment
			row["treatment_evidence_reference"] = evidence
			if treatment == "Fully Deductible":
				row["deduction_percentage"] = 100
				continue
			if treatment == "Blocked":
				row["deduction_percentage"] = 0
				row["tax_amount"] = 0
				row["tax_account_debit"] = 0
				row["tax_account_credit"] = 0
				row["non_deductible_tax_amount"] = gross_tax
				row["classification_status"] = EXCLUDED if evidence else NEEDS_REVIEW
				row["classification_issue"] = (
					_("Blocked input VAT excluded under evidence reference {0}.").format(evidence)
					if evidence
					else _("Blocked input VAT requires a practitioner-approved rationale reference.")
				)
				continue
			if treatment == "Apportioned":
				if not 0 < percentage < 100 or not evidence:
					row["classification_status"] = NEEDS_REVIEW
					row["classification_issue"] = _(
						"Apportioned input VAT requires a percentage between 0 and 100 and an approved method reference."
					)
					continue
				deductible = flt(gross_tax * percentage / 100, 2)
				row["deduction_percentage"] = percentage
				row["tax_amount"] = deductible
				row["tax_account_debit"] = abs(deductible) if deductible > 0 else 0
				row["tax_account_credit"] = abs(deductible) if deductible < 0 else 0
				row["non_deductible_tax_amount"] = flt(gross_tax - deductible, 2)
				row["classification_debugging"] = _(
					"Input VAT apportioned at {0}% under evidence reference {1}."
				).format(percentage, evidence)
				continue
			row["classification_status"] = NEEDS_REVIEW
			row["classification_issue"] = _(
				"{0} requires practitioner-controlled VAT201 treatment. Use an approved Box 18 adjustment where legally applicable."
			).format(treatment)

	def make_transaction_row(
		self,
		voucher_type,
		voucher_no,
		posting_date,
		taxes_and_charges="",
		gl_entry=None,
		tax_account_debit=0,
		tax_account_credit=0,
		tax_amount=0,
		incl_tax_amount=0,
		classification=None,
		classification_status=CLASSIFIED,
		classification_issue=None,
		classification_debugging="",
		is_cancelled=0,
		gross_tax_amount=None,
		input_treatment=None,
		deduction_percentage=100,
		treatment_evidence_reference=None,
		non_deductible_tax_amount=0,
	):
		return {
			"gl_entry": gl_entry,
			"voucher_type": voucher_type,
			"voucher_no": voucher_no,
			"posting_date": posting_date,
			"taxes_and_charges": taxes_and_charges,
			"tax_account_debit": flt(tax_account_debit),
			"tax_account_credit": flt(tax_account_credit),
			"tax_amount": flt(tax_amount),
			"incl_tax_amount": flt(incl_tax_amount),
			"classification": classification,
			"classification_status": classification_status,
			"classification_issue": classification_issue,
			"is_cancelled": is_cancelled,
			"classification_debugging": classification_debugging,
			"gross_tax_amount": flt(gross_tax_amount if gross_tax_amount is not None else tax_amount),
			"input_treatment": input_treatment,
			"deduction_percentage": flt(deduction_percentage),
			"treatment_evidence_reference": treatment_evidence_reference,
			"non_deductible_tax_amount": flt(non_deductible_tax_amount),
		}

	def classify_sales_invoice_without_tax(self, invoice):
		categories = set(
			value
			for value in frappe.get_all(
				"Sales Invoice Item",
				filters={"parent": invoice.name},
				pluck="custom_sa_vat_category",
			)
			if value
		)
		if "Exempt" in categories:
			return OUTPUT_EXEMPT
		if "Export Zero Rated" in categories:
			return OUTPUT_ZERO_EXPORTED
		if "Zero Rated" in categories:
			return OUTPUT_ZERO_LOCAL
		return None

	def classify_sales_item_category(self, category):
		return {
			"Export Zero Rated": OUTPUT_ZERO_EXPORTED,
			"Zero Rated": OUTPUT_ZERO_LOCAL,
			"Exempt": OUTPUT_EXEMPT,
			"Capital Goods": OUTPUT_STANDARD_CAPITAL,
			"Standard Rated": OUTPUT_STANDARD_NON_CAPITAL,
		}.get(category)

	def classify_purchase_invoice_without_tax(self, invoice):
		categories = set(
			value
			for value in frappe.get_all(
				"Purchase Invoice Item",
				filters={"parent": invoice.name},
				pluck="custom_sa_vat_category",
			)
			if value
		)
		if "Imported Capital Goods" in categories:
			return INPUT_CAPITAL_IMPORTED
		if "Capital Goods" in categories:
			return INPUT_CAPITAL_LOCAL
		if "Imported Other Goods" in categories:
			return INPUT_OTHER_IMPORTED
		if categories:
			return INPUT_OTHER_LOCAL
		return None

	def classify_purchase_item_category(self, category):
		return {
			"Capital Goods": INPUT_CAPITAL_LOCAL,
			"Imported Capital Goods": INPUT_CAPITAL_IMPORTED,
			"Imported Other Goods": INPUT_OTHER_IMPORTED,
			"Standard Rated": INPUT_OTHER_LOCAL,
		}.get(category)
