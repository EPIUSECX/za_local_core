"""Re-stamp reviewed draft filings after Paid Amount left the review checksum.

Payments are now linked after approval, so the amount paid can no longer be part of what
the reviewer signs. A draft that was reviewed under the old checksum would otherwise be
refused at approval. Only a checksum that still matches the old formula exactly, which
proves nothing else changed since review, is re-stamped; any other draft keeps its stale
checksum and needs Mark Reviewed again.
"""

import frappe
from frappe.utils import flt

from za_local_core.governance import canonical_sha256


def execute() -> None:
	for name in frappe.get_all(
		"ZA Filing",
		filters={"docstatus": 0, "status": "Reviewed", "review_checksum": ["is", "set"]},
		pluck="name",
	):
		filing = frappe.get_doc("ZA Filing", name)
		payload = _review_payload(filing)
		old = canonical_sha256({**payload, "paid_amount": flt(filing.paid_amount, 9)})
		if filing.review_checksum != old:
			continue
		filing.db_set("review_checksum", filing._calculate_review_checksum(), update_modified=False)


def _review_payload(filing) -> dict:
	return {
		"approved_by": filing.approved_by,
		"capability": filing.capability,
		"company": filing.company,
		"currency": filing.currency,
		"declared_amount": flt(filing.declared_amount, 9),
		"difference_explanation": (filing.difference_explanation or "").strip(),
		"due_date": str(filing.due_date),
		"ledger_amount": flt(filing.ledger_amount, 9),
		"notes": (filing.notes or "").strip(),
		"obligation": filing.obligation,
		"period_end": str(filing.period_end),
		"period_start": str(filing.period_start),
		"reviewed_by": filing.reviewed_by,
		"working_paper_sha256": filing.working_paper_sha256,
	}
