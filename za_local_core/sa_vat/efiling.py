"""VAT201 return laid out field by field as SARS eFiling shows it, and its supporting pack.

The layout, labels and eFiling calculations follow SARS GEN-ELEC-04-G01, *Guide to completing
the Value Added Tax VAT201 Return*, Revision 11, effective 12 May 2025. Where the app does not
prepare a field, the sheet says so instead of showing a nil amount that looks prepared.

Nothing here transmits to SARS. The sheet is for keying the return into eFiling and for the
reviewer to check that every field agrees with the approved working paper.
"""

import csv
import hashlib
import io
import json
import zipfile

import frappe
from frappe import _
from frappe.utils import flt, now_datetime
from frappe.utils.file_manager import save_file

SARS_VAT201_GUIDE = {
	"document": "GEN-ELEC-04-G01",
	"title": "Guide to completing the Value Added Tax VAT201 Return",
	"revision": "11",
	"effective_date": "2025-05-12",
	"url": (
		"https://www.sars.gov.za/wp-content/uploads/Ops/Guides/"
		"GEN-ELEC-04-G01-Guide-for-completing-the-Value-Added-Tax-VAT201-Declaration-External-Guide.pdf"
	),
}

PREPARED = "Prepared"
CALCULATED = "Calculated"
NOT_PREPARED = "Not prepared"

INCLUSIVE = "Consideration incl. VAT"
EXCLUSIVE = "Value excl. VAT"
TAX = "VAT amount"

# eFiling flags an edited Field 4, 4A or 11 that "differs considerably" from its own
# calculation. Rounding per invoice line can move the ledger figure by a few cents, so the
# sheet warns only past this tolerance and shows the exact difference either way.
AUTO_CALCULATION_TOLERANCE = 1.0

# Field each VAT201 transaction classification reports in. Output rows report the
# consideration in the first field and the VAT in the second.
CLASSIFICATION_FIELDS = {
	"Output - A Standard rate (excl capital goods)": ("1", "4"),
	"Output - B Standard rate (only capital goods)": ("1A", "4A"),
	"Output - C Zero Rated (excl goods exported)": ("2", None),
	"Output - D Zero Rated (only goods exported)": ("2A", None),
	"Output - E Exempt": ("3", None),
	"Output - F Change in use and export of second-hand goods": ("10", "11"),
	"Output - G Other and imported services": (None, "12"),
	"Input - A Capital goods and/or services supplied to you (local)": (None, "14"),
	"Input - B Capital goods imported": (None, "14A"),
	"Input - C Other goods supplied to you (excl capital goods)": (None, "15"),
	"Input - D Other goods imported (excl capital goods)": (None, "15A"),
	"Input - E Change in use": (None, "16"),
	"Input - F Bad debts": (None, "17"),
	"Input - G Other": (None, "18"),
}

# Box 18 types kept for returns already captured. The SARS guide places these elsewhere.
LEGACY_BOX_18_TYPES = {
	"Second-hand Goods Notional Input": "15",
	"Imported Services Adjustment": "12",
}


def sars_field_for(classification: str | None) -> str:
	"""The eFiling field a classified row reports in, e.g. ``1 / 4`` or ``15``."""
	value_field, tax_field = CLASSIFICATION_FIELDS.get(classification or "", (None, None))
	return " / ".join(field for field in (value_field, tax_field) if field)


def build_efiling_fields(doc, rate: float | None = None) -> dict:
	"""Return every VAT201 field in eFiling order with its amount, source and any warning."""
	if rate is None:
		rate = _standard_rate(doc)
	fields = []
	warnings = []

	def add(field, label, amount, basis, source=PREPARED, note=""):
		fields.append(
			{
				"field": field,
				"label": label,
				"amount": None if amount is None else flt(amount, 2),
				"basis": basis,
				"source": source,
				"note": note,
			}
		)

	field_1 = flt(doc.standard_rated_supplies_non_capital, 2)
	field_1a = flt(doc.standard_rated_supplies_capital, 2)
	field_10 = flt(doc.get("change_in_use_supplies"), 2)
	field_4 = flt(doc.standard_rated_output_non_capital, 2)
	field_4a = flt(doc.standard_rated_output_capital, 2)
	field_11 = flt(doc.get("total_change_in_use_output"), 2)
	field_12 = flt(doc.get("total_other_output"), 2)
	field_16 = flt(doc.get("total_change_in_use_input"), 2)
	field_17 = flt(doc.get("total_bad_debts_input"), 2)
	field_18 = flt(doc.get("total_other_input"), 2)

	add(
		"1",
		_("Standard rate (excluding capital goods and/or services and accommodation)"),
		field_1,
		INCLUSIVE,
	)
	add("1A", _("Standard rate (only capital goods and/or services)"), field_1a, INCLUSIVE)
	add("2", _("Zero rate (excluding goods exported)"), doc.zero_rated_supplies_local, INCLUSIVE)
	add(
		"2A",
		_("Zero rate (only exported goods)"),
		doc.zero_rated_supplies_exported,
		INCLUSIVE,
		note=_("eFiling requires the Customs Code when this field is completed.")
		if flt(doc.zero_rated_supplies_exported)
		else "",
	)
	add("3", _("Exempt and non-supplies"), doc.exempt_supplies, INCLUSIVE)
	add("4", _("Output tax on Field 1"), field_4, TAX, note=_auto_note(field_1, field_4, rate, "1", warnings))
	add(
		"4A",
		_("Output tax on Field 1A"),
		field_4a,
		TAX,
		note=_auto_note(field_1a, field_4a, rate, "1A", warnings),
	)

	accommodation_note = _(
		"The app does not separate commercial accommodation. Its sales are reported in Field 1. "
		"A vendor that supplies commercial accommodation must split it into Fields 5 and 7 on eFiling."
	)
	add(
		"5", _("Supply of accommodation exceeding 28 days"), None, EXCLUSIVE, NOT_PREPARED, accommodation_note
	)
	add("6", _("Field 5 x 60%"), None, EXCLUSIVE, CALCULATED, _("Calculated by eFiling."))
	add(
		"7",
		_("Supply of accommodation not exceeding 28 days"),
		None,
		EXCLUSIVE,
		NOT_PREPARED,
		accommodation_note,
	)
	add("8", _("Field 6 + Field 7"), None, EXCLUSIVE, CALCULATED, _("Calculated by eFiling."))
	add("9", _("Output tax on Field 8"), 0, TAX, CALCULATED, _("Nil while Fields 5 and 7 are not prepared."))

	change_in_use_note = _auto_note(field_10, field_11, rate, "10", warnings)
	if flt(doc.get("change_in_use_output")):
		message = _(
			"Field 11 includes a manual change-in-use adjustment of {0} with no consideration in the app. "
			"Enter its VAT-inclusive consideration in Field 10 on eFiling."
		).format(_money(doc.change_in_use_output))
		warnings.append(message)
		change_in_use_note = " ".join(filter(None, (change_in_use_note, message)))
	add("10", _("Change in use and export of second-hand goods"), field_10, INCLUSIVE)
	add("11", _("Output tax on Field 10"), field_11, TAX, note=change_in_use_note)
	add("12", _("Other and imported services"), field_12, TAX)

	field_13 = flt(field_4 + field_4a + field_11 + field_12, 2)
	add("13", _("Total output tax (4 + 4A + 9 + 11 + 12)"), field_13, TAX, CALCULATED)

	add("14", _("Capital goods and/or services supplied to you"), doc.capital_goods_input_local, TAX)
	add(
		"14A",
		_("Capital goods imported by you"),
		doc.capital_goods_input_imported,
		TAX,
		note=_("eFiling requires the Customs Code when this field is completed.")
		if flt(doc.capital_goods_input_imported)
		else "",
	)
	add(
		"15",
		_("Other goods and/or services supplied to you (not capital goods)"),
		doc.other_goods_services_input_local,
		TAX,
	)
	add(
		"15A",
		_("Other goods imported by you (not capital goods)"),
		doc.other_goods_services_input_imported,
		TAX,
		note=_("eFiling requires the Customs Code when this field is completed.")
		if flt(doc.other_goods_services_input_imported)
		else "",
	)
	add("16", _("Change in use"), field_16, TAX)
	add(
		"17",
		_("Bad debts"),
		field_17,
		TAX,
		note=_("Only for vendors registered on the invoice basis.") if field_17 else "",
	)
	box_18_note = ""
	legacy_field = LEGACY_BOX_18_TYPES.get(doc.get("other_input_adjustment_type") or "")
	if legacy_field and flt(doc.get("other_input_adjustment")):
		box_18_note = _(
			"The manual adjustment is typed {0}. The SARS guide reports this in Field {1}, not Field 18. "
			"Confirm the field with the VAT practitioner before keying."
		).format(doc.other_input_adjustment_type, legacy_field)
		warnings.append(box_18_note)
	add("18", _("Other"), field_18, TAX, note=box_18_note)

	field_19 = flt(
		flt(doc.capital_goods_input_local)
		+ flt(doc.capital_goods_input_imported)
		+ flt(doc.other_goods_services_input_local)
		+ flt(doc.other_goods_services_input_imported)
		+ field_16
		+ field_17
		+ field_18,
		2,
	)
	add("19", _("Total input tax (14 + 14A + 15 + 15A + 16 + 17 + 18)"), field_19, TAX, CALCULATED)
	field_20 = flt(field_13 - field_19, 2)
	add(
		"20",
		_("VAT payable / refundable (Field 13 - Field 19)"),
		field_20,
		TAX,
		CALCULATED,
		_("A minus sign means a refund is due.") if field_20 < 0 else "",
	)
	add(
		"21-38",
		_("Diesel refund"),
		doc.get("diesel_refund") if flt(doc.get("diesel_refund")) else None,
		TAX,
		NOT_PREPARED,
		_(
			"The app holds only a total refund. Litres for each section are entered on eFiling, "
			"which calculates Field 38 from Field 20."
		),
	)

	for check_field, expected, actual in (
		("13", field_13, doc.total_output_tax),
		("19", field_19, doc.total_input_tax),
	):
		if abs(flt(expected, 2) - flt(actual, 2)) >= 0.01:
			warnings.append(
				_("Field {0} on the sheet ({1}) does not agree with the return ({2}).").format(
					check_field, _money(expected), _money(actual)
				)
			)

	warnings.extend(_note_netted_returns(doc))
	return {
		"guide": SARS_VAT201_GUIDE,
		"vat_rate": rate,
		"fields": fields,
		"warnings": warnings,
	}


def build_supporting_pack(doc) -> dict:
	"""Write a private zip of the evidence SARS asks for when it verifies a VAT201."""
	if doc.docstatus != 1:
		frappe.throw(_("Submit the VAT201 Return before building its supporting pack."))
	efiling = build_efiling_fields(doc)
	files = {
		"efiling_fields.csv": _csv(
			["Field", "Label", "Amount", "Basis", "Source", "Note"],
			[
				[
					row["field"],
					row["label"],
					"" if row["amount"] is None else row["amount"],
					row["basis"],
					row["source"],
					row["note"],
				]
				for row in efiling["fields"]
			],
		),
		"transactions_by_field.csv": _csv(
			[
				"SARS Field",
				"Classification",
				"Status",
				"Voucher Type",
				"Voucher No",
				"Posting Date",
				"Party",
				"Party Name",
				"Party VAT Number",
				"Supplier Invoice No",
				"Return",
				"Consideration",
				"VAT",
				"Non-deductible VAT",
				"GL VAT",
				"Reconciliation Status",
			],
			_transaction_rows(doc),
		),
		"filing_and_payments.csv": _csv(
			["Record", "Reference", "Date", "Amount", "Status"],
			_filing_rows(doc),
		),
	}
	for label, file_url in (
		("working_paper", doc.get("working_paper_file")),
		("adjustment_evidence", doc.get("adjustment_evidence")),
	):
		content, filename = _file_content(file_url)
		if content is not None:
			files[f"{label}/{filename}"] = content

	manifest = {
		"vat201_return": doc.name,
		"company": doc.company,
		"vat_registration_number": doc.vat_registration_number,
		"period": [str(doc.from_date), str(doc.to_date)],
		"generated_on": str(now_datetime()),
		"generated_by": frappe.session.user,
		"sars_guide": SARS_VAT201_GUIDE,
		"warnings": efiling["warnings"],
		"files": {name: hashlib.sha256(content).hexdigest() for name, content in sorted(files.items())},
	}
	files["manifest.json"] = json.dumps(manifest, indent=2, sort_keys=True).encode()
	files["README.txt"] = _readme(doc, efiling).encode()

	buffer = io.BytesIO()
	with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
		for name, content in sorted(files.items()):
			archive.writestr(f"{doc.name}/{name}", content)
	content = buffer.getvalue()
	file_doc = save_file(
		f"{doc.name}-supporting-pack.zip",
		content,
		"VAT201 Return",
		doc.name,
		is_private=1,
	)
	return {
		"file_url": file_doc.file_url,
		"sha256": hashlib.sha256(content).hexdigest(),
		"warnings": efiling["warnings"],
	}


def _standard_rate(doc) -> float | None:
	if not doc.get("company"):
		return None
	rate = frappe.db.get_value("South Africa VAT Settings", {"company": doc.company}, "standard_vat_rate")
	return flt(rate) or None


def _auto_note(value: float, tax: float, rate: float | None, source_field: str, warnings: list) -> str:
	"""Compare the ledger VAT with eFiling's own tax-fraction calculation."""
	if not rate or not (value or tax):
		return ""
	expected = flt(flt(value) * flt(rate) / (100 + flt(rate)), 2)
	difference = flt(flt(tax) - expected, 2)
	if not difference:
		return ""
	note = _("eFiling calculates {0} from Field {1}; the ledger VAT differs by {2}.").format(
		_money(expected), source_field, _money(difference)
	)
	if abs(difference) > AUTO_CALCULATION_TOLERANCE:
		warnings.append(note)
	return note


def _note_netted_returns(doc) -> list[str]:
	"""Credit and debit notes are netted into the supply and purchase fields; say so."""
	vouchers = {}
	for row in doc.transactions:
		if row.is_cancelled or row.voucher_type not in ("Sales Invoice", "Purchase Invoice"):
			continue
		vouchers.setdefault(row.voucher_type, set()).add(row.voucher_no)
	notes = []
	for doctype, field_text, guide_field, document in (
		("Sales Invoice", _("Fields 1 to 3"), "18", _("credit notes issued")),
		("Purchase Invoice", _("Fields 14 and 15"), "12", _("credit notes received")),
	):
		names = vouchers.get(doctype)
		if not names:
			continue
		count = frappe.db.count(doctype, {"name": ["in", list(names)], "is_return": 1})
		if count:
			notes.append(
				_(
					"{0} {1} are netted into {2}. The SARS guide lists the VAT on {1} under Field {3}. "
					"Confirm the treatment with the VAT practitioner before keying."
				).format(count, document, field_text, guide_field)
			)
	return notes


def _transaction_rows(doc) -> list[list]:
	sales = _party_details("Sales Invoice", doc, "customer", "customer_name", None)
	purchases = _party_details("Purchase Invoice", doc, "supplier", "supplier_name", "bill_no")
	rows = []
	for row in doc.transactions:
		if row.is_cancelled:
			continue
		details = (sales if row.voucher_type == "Sales Invoice" else purchases).get(row.voucher_no, {})
		rows.append(
			[
				sars_field_for(row.classification),
				row.classification or "",
				row.classification_status or "",
				row.voucher_type,
				row.voucher_no,
				str(row.posting_date or ""),
				details.get("party", ""),
				details.get("party_name", ""),
				details.get("tax_id", ""),
				details.get("bill_no", ""),
				"Yes" if details.get("is_return") else "",
				flt(row.incl_tax_amount, 2),
				flt(row.tax_amount, 2),
				flt(row.non_deductible_tax_amount, 2),
				flt(row.gl_tax_amount, 2),
				row.reconciliation_status or "",
			]
		)
	return rows


def _party_details(doctype, doc, party_field, name_field, bill_field) -> dict:
	names = {row.voucher_no for row in doc.transactions if row.voucher_type == doctype}
	if not names:
		return {}
	fields = ["name", f"{party_field} as party", f"{name_field} as party_name", "is_return"]
	if bill_field:
		fields.append(f"{bill_field} as bill_no")
	invoices = frappe.get_all(doctype, filters={"name": ["in", list(names)]}, fields=fields)
	party_doctype = "Customer" if party_field == "customer" else "Supplier"
	tax_ids = dict(
		frappe.get_all(
			party_doctype,
			filters={"name": ["in", list({row.party for row in invoices if row.party})]},
			fields=["name", "tax_id"],
			as_list=True,
		)
	)
	return {invoice.name: {**invoice, "tax_id": tax_ids.get(invoice.party) or ""} for invoice in invoices}


def _filing_rows(doc) -> list[list]:
	if not doc.get("za_filing"):
		return []
	filing = frappe.get_doc("ZA Filing", doc.za_filing)
	rows = [
		["ZA Filing", filing.name, str(filing.due_date or ""), flt(filing.declared_amount, 2), filing.status]
	]
	for receipt in frappe.get_all(
		"ZA Submission Receipt",
		filters={"filing": filing.name, "docstatus": 1},
		fields=["name", "authority_reference", "submitted_at", "declared_amount", "response_status"],
	):
		rows.append(
			[
				"SARS response",
				receipt.authority_reference,
				str(receipt.submitted_at or ""),
				flt(receipt.declared_amount, 2),
				receipt.response_status,
			]
		)
	for payment in filing.get("payments") or []:
		rows.append(
			[
				payment.voucher_type,
				payment.voucher_no,
				str(payment.posting_date or ""),
				flt(payment.amount, 2),
				payment.reference or "",
			]
		)
	rows.append(
		["Paid to date", "", "", flt(filing.get("paid_amount"), 2), filing.get("payment_status") or ""]
	)
	return rows


def _file_content(file_url: str | None) -> tuple[bytes | None, str]:
	if not file_url:
		return None, ""
	name = frappe.db.get_value("File", {"file_url": file_url}, "name")
	if not name:
		return None, ""
	file_doc = frappe.get_doc("File", name)
	content = file_doc.get_content()
	if isinstance(content, str):
		content = content.encode()
	return content, file_doc.file_name


def _csv(header: list[str], rows: list[list]) -> bytes:
	buffer = io.StringIO()
	writer = csv.writer(buffer)
	writer.writerow(header)
	writer.writerows(rows)
	return buffer.getvalue().encode("utf-8-sig")


def _readme(doc, efiling: dict) -> str:
	guide = efiling["guide"]
	lines = [
		f"VAT201 supporting pack for {doc.name}",
		f"Company: {doc.company}",
		f"VAT registration number: {doc.vat_registration_number or ''}",
		f"Tax period: {doc.from_date} to {doc.to_date}",
		"",
		"This pack was prepared by za_local_core from the submitted VAT201 working paper.",
		"It is not a SARS submission and does not show that SARS accepted the return.",
		"",
		f"Field layout: SARS {guide['document']} revision {guide['revision']}, effective {guide['effective_date']}.",
		"",
		"Files:",
		"  efiling_fields.csv          every VAT201 field as keyed on eFiling",
		"  transactions_by_field.csv   each voucher, the field it reports in, party and VAT number",
		"  filing_and_payments.csv     approval, SARS response and payments recorded",
		"  working_paper/              the immutable working paper the filing was approved on",
		"  adjustment_evidence/        evidence for manual adjustments, when there are any",
		"  manifest.json               SHA-256 of every file in this pack",
		"",
		"Tax invoices, bills of entry and customs documents are held on each voucher in ERPNext",
		"and are not copied into this pack.",
	]
	if efiling["warnings"]:
		lines += ["", "Check before keying:"] + [f"  - {warning}" for warning in efiling["warnings"]]
	return "\n".join(lines) + "\n"


def _money(value) -> str:
	return f"{flt(value, 2):,.2f}"
