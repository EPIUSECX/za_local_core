import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, flt, getdate, now_datetime

from za_local_core.governance import (
	APPROVAL_ROLES,
	REVIEW_ROLES,
	canonical_sha256,
	stamp_evidence_checksum,
	validate_accountable_actor,
	validate_private_evidence,
)

MIN_EXPLANATION_LENGTH = 30
PAYMENT_VOUCHER_TYPES = ("Journal Entry", "Payment Entry")
# Payments are usually made by the due date; refunds can take months. Suggest vouchers this
# long after the due date, and leave anything later to be linked by name.
PAYMENT_SEARCH_DAYS_AFTER_DUE = 180


class ZAFiling(Document):
	def validate(self) -> None:
		if getdate(self.period_end) < getdate(self.period_start):
			frappe.throw(_("Period End cannot be before Period Start."))
		self.filing_key = "|".join(
			(self.company, self.obligation, str(self.period_start), str(self.period_end))
		)
		self.capability = frappe.db.get_value("ZA Compliance Obligation", self.obligation, "capability")
		stamp_evidence_checksum(self, "working_paper", "working_paper_sha256")
		self.unexplained_difference = flt(self.declared_amount) - flt(self.ledger_amount)
		if self.get("payments") and self.docstatus == 0:
			frappe.throw(_("Link payments after the filing is approved."))
		self.set_payment_totals()

	def before_update_after_submit(self) -> None:
		self.validate_payments()
		self.set_payment_totals()

	def validate_payments(self) -> None:
		"""Every linked payment is a submitted bank voucher of this company, linked once."""
		seen = set()
		for row in self.get("payments") or []:
			key = (row.voucher_type, row.voucher_no)
			if key in seen:
				frappe.throw(_("{0} {1} is linked twice.").format(*key))
			seen.add(key)
			if row.voucher_type not in PAYMENT_VOUCHER_TYPES:
				frappe.throw(_("Link a Journal Entry or a Payment Entry."))
			voucher = frappe.get_doc(row.voucher_type, row.voucher_no)
			if voucher.docstatus != 1:
				frappe.throw(_("{0} {1} is not submitted.").format(*key))
			if voucher.company != self.company:
				frappe.throw(_("{0} {1} belongs to another company.").format(*key))
			if getdate(voucher.posting_date) < getdate(self.period_start):
				frappe.throw(_("{0} {1} is dated before the filing period.").format(*key))
			linked = linked_filing(row.voucher_type, row.voucher_no, exclude=self.name)
			if linked:
				frappe.throw(_("{0} {1} is already linked to filing {2}.").format(*key, linked))
			available = voucher_bank_amount(voucher)
			if not available:
				frappe.throw(_("{0} {1} has no bank or cash amount.").format(*key))
			if row.amount in (None, ""):
				row.amount = available
			row.amount = flt(row.amount, 2)
			if (
				not row.amount
				or (row.amount > 0) != (available > 0)
				or abs(row.amount) > abs(available) + 0.005
			):
				frappe.throw(
					_("Allocate an amount between 0 and {0}, the bank amount of {1} {2}.").format(
						available, *key
					)
				)
			row.posting_date = voucher.posting_date
			if not row.linked_by:
				row.linked_by = frappe.session.user
				row.linked_on = now_datetime()

	def set_payment_totals(self) -> None:
		"""Paid amount, outstanding amount and payment status follow the linked payments."""
		declared = flt(self.declared_amount, 2)
		paid = flt(sum(flt(row.amount) for row in self.get("payments") or []), 2)
		self.paid_amount = paid
		self.outstanding_amount = flt(declared - paid, 2)
		self.payment_status = payment_status(declared, paid)

	@frappe.whitelist(methods=["POST"])
	def add_payment(
		self,
		voucher_type: str,
		voucher_no: str,
		amount: float | None = None,
		reference: str | None = None,
	) -> dict:
		"""Link a submitted bank payment to, or refund from, the authority for this filing."""
		self.check_permission("submit")
		if self.docstatus != 1:
			frappe.throw(_("Approve the filing before linking its payment."))
		if voucher_type not in PAYMENT_VOUCHER_TYPES:
			frappe.throw(_("Link a Journal Entry or a Payment Entry."))
		voucher = frappe.get_doc(voucher_type, voucher_no)
		allocated = voucher_bank_amount(voucher) if amount in (None, "") else flt(amount, 2)
		self.append(
			"payments",
			{
				"voucher_type": voucher_type,
				"voucher_no": voucher_no,
				"amount": allocated,
				"reference": reference or voucher.get("cheque_no") or voucher.get("reference_no"),
			},
		)
		self.save()
		return {"paid_amount": self.paid_amount, "payment_status": self.payment_status}

	@frappe.whitelist(methods=["POST"])
	def remove_payment(self, row_name: str) -> dict:
		"""Unlink a payment that was linked by mistake. The voucher itself is untouched."""
		self.check_permission("submit")
		rows = [row for row in self.get("payments") or [] if row.name != row_name]
		if len(rows) == len(self.get("payments") or []):
			frappe.throw(_("Payment row {0} is not on this filing.").format(row_name))
		self.set("payments", rows)
		self.save()
		return {"paid_amount": self.paid_amount, "payment_status": self.payment_status}

	@frappe.whitelist(methods=["GET"])
	def get_payment_candidates(self) -> list[dict]:
		"""Submitted bank vouchers that look like this filing's payment or refund."""
		self.check_permission("read")
		return find_payment_candidates(self)

	@frappe.whitelist(methods=["POST"])
	def mark_reviewed(self) -> None:
		"""Record an accountable review before a different user approves the filing."""
		if self.docstatus != 0:
			frappe.throw(_("Only a draft filing can be reviewed."))
		if self.status not in {"Draft", "Reviewed"}:
			frappe.throw(_("Filing status must be Draft before review."))
		validate_accountable_actor(
			self,
			"reviewed_by",
			REVIEW_ROLES,
			"review",
			additional_excluded_users=(self.approved_by,),
		)
		self._validate_working_paper()
		self.status = "Reviewed"
		self.reviewed_on = now_datetime()
		self.review_checksum = self._calculate_review_checksum()
		self.save()

	def before_submit(self) -> None:
		if frappe.db.get_value("ZA Compliance Obligation", self.obligation, "docstatus") != 1:
			frappe.throw(_("Compliance Obligation {0} must be approved.").format(self.obligation))
		if self.status != "Reviewed" or not self.reviewed_on or not self.review_checksum:
			frappe.throw(_("The recorded reviewer must complete Mark Reviewed before approval."))
		validate_accountable_actor(
			self,
			"approved_by",
			APPROVAL_ROLES,
			"approve",
			additional_excluded_users=(self.reviewed_by,),
		)
		self._validate_working_paper()
		if self.review_checksum != self._calculate_review_checksum():
			frappe.throw(_("The filing changed after review. Complete Mark Reviewed again before approval."))
		self._validate_difference_explanation()
		if self.capability == "Unsupported":
			frappe.throw(_("Unsupported obligations cannot be approved for filing."))
		self.status = "Approved"
		self.approved_on = now_datetime()

	def on_cancel(self) -> None:
		# Release the unique period key, as VAT201 Return does with its active-period
		# key, so the amended working paper can create its replacement filing.
		self.db_set({"status": "Cancelled", "filing_key": None}, update_modified=False)

	def before_cancel(self) -> None:
		validate_accountable_actor(
			self,
			"approved_by",
			APPROVAL_ROLES,
			"cancel",
			additional_excluded_users=(self.reviewed_by,),
		)

	def _validate_difference_explanation(self) -> None:
		"""GOV-7: a difference needs its own explanation, seen by the reviewer; any note no longer does."""
		if not flt(self.unexplained_difference, 2):
			return
		explanation = " ".join((self.difference_explanation or "").split())
		if len(explanation) < MIN_EXPLANATION_LENGTH:
			frappe.throw(
				_(
					"Explain the reconciliation difference of {0} in Difference Explanation (at least {1} "
					"characters) and have it reviewed before approving this filing."
				).format(
					frappe.format(
						self.unexplained_difference, {"fieldtype": "Currency", "options": "currency"}, self
					),
					MIN_EXPLANATION_LENGTH,
				)
			)

	def _validate_working_paper(self) -> None:
		validate_private_evidence(
			self,
			"working_paper",
			checksum_field="working_paper_sha256",
			required=True,
		)

	def _calculate_review_checksum(self) -> str:
		return canonical_sha256(
			{
				"approved_by": self.approved_by,
				"capability": self.capability,
				"company": self.company,
				"currency": self.currency,
				"declared_amount": flt(self.declared_amount, 9),
				"difference_explanation": (self.difference_explanation or "").strip(),
				"due_date": str(self.due_date),
				"ledger_amount": flt(self.ledger_amount, 9),
				"notes": (self.notes or "").strip(),
				"obligation": self.obligation,
				"period_end": str(self.period_end),
				"period_start": str(self.period_start),
				"reviewed_by": self.reviewed_by,
				"working_paper_sha256": self.working_paper_sha256,
			}
		)


def payment_status(declared: float, paid: float) -> str:
	"""Status of a declared liability (positive) or refund (negative) against what moved."""
	declared, paid = flt(declared, 2), flt(paid, 2)
	if not declared:
		if not paid:
			return "Nil"
		return "Overpaid" if paid > 0 else "Excess Refund"
	if declared > 0:
		if paid <= 0:
			return "Unpaid"
		if paid < declared:
			return "Part Paid"
		return "Paid" if paid == declared else "Overpaid"
	received, due = -paid, -declared
	if received <= 0:
		return "Refund Due"
	if received < due:
		return "Part Refunded"
	return "Refund Received" if received == due else "Excess Refund"


def voucher_bank_amount(voucher) -> float:
	"""Money out of the bank (positive) or into it (negative), in company currency."""
	if voucher.doctype == "Payment Entry":
		if voucher.payment_type == "Pay":
			return flt(voucher.base_paid_amount, 2)
		if voucher.payment_type == "Receive":
			return -flt(voucher.base_received_amount, 2)
		return 0
	bank_accounts = _bank_and_cash_accounts(voucher.company)
	return flt(
		sum(
			flt(row.credit) - flt(row.debit)
			for row in voucher.get("accounts") or []
			if row.account in bank_accounts
		),
		2,
	)


def linked_filing(voucher_type: str, voucher_no: str, exclude: str | None = None) -> str | None:
	"""The active filing a voucher is already linked to, if any."""
	rows = frappe.get_all(
		"ZA Filing Payment",
		filters={"voucher_type": voucher_type, "voucher_no": voucher_no, "parenttype": "ZA Filing"},
		pluck="parent",
	)
	for parent in rows:
		if parent == exclude:
			continue
		if frappe.db.get_value("ZA Filing", parent, "docstatus") != 2:
			return parent
	return None


def find_payment_candidates(filing) -> list[dict]:
	"""Bank vouchers dated from the period start to well after the due date.

	A voucher qualifies when it touches one of the filing's liability accounts, supplied by
	apps through the ``za_filing_payment_accounts`` hook, or when its bank amount equals the
	amount still outstanding.
	"""
	accounts = set()
	for method in frappe.get_hooks("za_filing_payment_accounts"):
		accounts.update(frappe.get_attr(method)(filing) or [])
	accounts.discard(None)
	outstanding = flt(filing.outstanding_amount, 2)
	start = filing.period_start
	end = add_days(filing.due_date or filing.period_end, PAYMENT_SEARCH_DAYS_AFTER_DUE)
	bank_accounts = _bank_and_cash_accounts(filing.company)
	candidates = []

	journals = frappe.get_all(
		"Journal Entry",
		filters={"company": filing.company, "docstatus": 1, "posting_date": ["between", [start, end]]},
		fields=["name", "posting_date", "cheque_no", "user_remark"],
		order_by="posting_date asc",
	)
	for journal in journals:
		rows = frappe.get_all(
			"Journal Entry Account",
			filters={"parent": journal.name, "parenttype": "Journal Entry"},
			fields=["account", "debit", "credit"],
		)
		amount = flt(sum(flt(row.credit) - flt(row.debit) for row in rows if row.account in bank_accounts), 2)
		if not amount:
			continue
		touches = bool(accounts & {row.account for row in rows})
		if touches or (outstanding and amount == outstanding):
			candidates.append(
				_candidate("Journal Entry", journal, amount, journal.cheque_no, journal.user_remark, touches)
			)

	entries = frappe.get_all(
		"Payment Entry",
		filters={
			"company": filing.company,
			"docstatus": 1,
			"payment_type": ["in", ["Pay", "Receive"]],
			"posting_date": ["between", [start, end]],
		},
		fields=[
			"name",
			"posting_date",
			"payment_type",
			"base_paid_amount",
			"base_received_amount",
			"paid_from",
			"paid_to",
			"reference_no",
			"remarks",
		],
		order_by="posting_date asc",
	)
	for entry in entries:
		amount = (
			flt(entry.base_paid_amount, 2)
			if entry.payment_type == "Pay"
			else -flt(entry.base_received_amount, 2)
		)
		touches = bool(accounts & {entry.paid_from, entry.paid_to})
		if touches or (outstanding and amount == outstanding):
			candidates.append(
				_candidate("Payment Entry", entry, amount, entry.reference_no, entry.remarks, touches)
			)

	return [row for row in candidates if not linked_filing(row["voucher_type"], row["voucher_no"])]


def _candidate(voucher_type, row, amount, reference, remark, touches) -> dict:
	return {
		"voucher_type": voucher_type,
		"voucher_no": row.name,
		"posting_date": str(row.posting_date),
		"amount": amount,
		"reference": reference or "",
		"remark": (remark or "")[:140],
		"match": _("Liability account") if touches else _("Amount equals outstanding"),
	}


def _bank_and_cash_accounts(company: str) -> set[str]:
	return set(
		frappe.get_all(
			"Account",
			filters={"company": company, "account_type": ["in", ["Bank", "Cash"]]},
			pluck="name",
		)
	)
