frappe.ui.form.on("VAT201 Return", {
	onload(frm) {
		update_submission_period(frm);
		load_company_filing_category(frm);
	},

	refresh(frm) {
		update_submission_period(frm);
		set_form_intro(frm);

		if (frm.doc.docstatus === 1 && frm.doc.status === "Prepared") {
			frm.set_intro(
				__(
					"Direct SARS electronic submission is not supported in this release. Key the return on SARS eFiling from eFiling Fields, then record SARS's response on the filing.",
				),
				"orange",
			);
		}
		if (!frm.doc.__islocal) {
			frm.add_custom_button(__("eFiling Fields"), () => show_efiling_fields(frm));
		}
		if (frm.doc.docstatus === 1) {
			frm.add_custom_button(
				__("Supporting Pack"),
				() => {
					frm.call({
						method: "build_supporting_pack",
						doc: frm.doc,
						type: "POST",
						freeze: true,
						freeze_message: __("Building the supporting pack..."),
					}).then((r) => {
						if (!r.message) return;
						frm.reload_doc();
						window.open(r.message.file_url);
					});
				},
				__("Exports"),
			);
		}
		if (frm.doc.za_filing) {
			frm.add_custom_button(__("Open ZA Filing"), () => {
				frappe.set_route("Form", "ZA Filing", frm.doc.za_filing);
			});
		}

		if (frm.doc.docstatus === 0) {
			frm.add_custom_button(__("Get VAT Transactions"), function () {
				if (frm.is_dirty()) {
					frappe.throw(__("Please save before fetching VAT transactions."));
				}

				frm.call({
					method: "get_vat_transactions",
					doc: frm.doc,
					freeze: true,
					freeze_message: __("Fetching VAT transactions and classifying them for VAT201..."),
					callback(r) {
						const result = r && r.message;
						frm.reload_doc().then(() => {
							if (window.za_local && window.za_local.show_action_feedback) {
								window.za_local.show_action_feedback(result, __("VAT Transactions Fetched"));
							} else if (result) {
								frappe.msgprint({
									title: result.title || __("VAT Transactions Fetched"),
									message: result.message || __("The action completed successfully."),
									indicator: result.indicator || "green",
								});
							}
						});
					},
				});
			});
		}

		if (!frm.doc.__islocal) {
			frm.add_custom_button(__("Open Linked Transactions"), function () {
				route_to_report(frm.doc.name);
			}, __("Exports"));

			frm.add_custom_button(__("Export Summary CSV"), function () {
				call_saved_return(frm, {
					method: "get_summary_rows",
					callback(r) {
						if (!r.message) return;
						const rows = [["Box", "Label", "Amount"]].concat(
							r.message.map((row) => [row.box, row.label, row.amount ?? 0]),
						);
						download_csv(`${frm.doc.name}-vat201-summary.csv`, rows);
					},
				});
			}, __("Exports"));

			frm.add_custom_button(__("Export Linked Transactions CSV"), function () {
				call_saved_return(frm, {
					method: "get_linked_transaction_rows",
					callback(r) {
						if (!r.message) return;
						const rows = [[
							"GL Entry",
							"Voucher Type",
							"Voucher No",
							"Posting Date",
							"Template",
							"Tax Debit",
							"Tax Credit",
							"Tax Amount",
							"Incl Tax Amount",
							"Classification",
							"Status",
							"Issue",
							"Input Treatment",
							"Deduction Percentage",
							"Non-Deductible Tax",
							"Source Base Tax",
							"GL Tax",
							"Reconciliation Difference",
							"Reconciliation Status",
							"Source SHA-256",
							"GL SHA-256",
							"Cancelled",
						]].concat(
							r.message.map((row) => [
								row.gl_entry || "",
								row.voucher_type || "",
								row.voucher_no || "",
								row.posting_date || "",
								row.taxes_and_charges || "",
								row.tax_account_debit || 0,
								row.tax_account_credit || 0,
								row.tax_amount || 0,
								row.incl_tax_amount || 0,
								row.classification || "",
								row.classification_status || "",
								row.classification_issue || "",
								row.input_treatment || "",
								row.deduction_percentage || 0,
								row.non_deductible_tax_amount || 0,
								row.source_base_tax_amount || 0,
								row.gl_tax_amount || 0,
								row.reconciliation_difference || 0,
								row.reconciliation_status || "",
								row.source_snapshot_sha256 || "",
								row.gl_snapshot_sha256 || "",
								row.is_cancelled ? "Yes" : "No",
							]),
						);
						download_csv(`${frm.doc.name}-vat201-linked-transactions.csv`, rows);
					},
				});
			}, __("Exports"));
		}

		if (frm.doc.status) {
			let indicator = "gray";
			if (frm.doc.status === "Prepared") indicator = "blue";
			else if (frm.doc.status === "Submitted") indicator = "orange";
			else if (frm.doc.status === "Accepted") indicator = "green";
			else if (frm.doc.status === "Rejected") indicator = "red";
			frm.page.set_indicator(__(`Status: ${frm.doc.status}`), indicator);
		}
	},

	company(frm) {
		if (frm.doc.company) {
			frappe.db.get_value("Company", frm.doc.company, "za_vat_number", function (r) {
				if (r && r.za_vat_number) {
					frm.set_value("vat_registration_number", r.za_vat_number);
				}
			});
			load_company_filing_category(frm, true);
		}
	},

	from_date(frm) {
		update_submission_period(frm);
	},

	to_date(frm) {
		update_submission_period(frm);
	},
});

function load_company_filing_category(frm, force = false) {
	if (!frm.doc.company || (!force && frm.doc.filing_category)) return;
	frappe.db.get_value(
		"South Africa VAT Settings",
		{ company: frm.doc.company },
		"vat_filing_category",
		function (r) {
			if (r && r.vat_filing_category) {
				frm.set_value("filing_category", r.vat_filing_category);
			}
		},
	);
}

function set_form_intro(frm) {
	const rows = frm.doc.transactions || [];
	const unresolved = rows.filter(
		(entry) => entry.classification_status === "Needs Review" && !entry.is_cancelled,
	);
	if (unresolved.length > 0) {
		frm.set_intro(__("{0} linked transactions still need practitioner review.", [unresolved.length]), "orange");
	} else if (rows.length > 0) {
		frm.set_intro(__("Linked VAT transactions are ready for review and export."), "green");
	}
}

function route_to_report(docname) {
	frappe.route_options = { vat_return: docname };
	frappe.set_route("query-report", "VAT 201 Linked Transactions");
}

function update_submission_period(frm) {
	if (frm.doc.from_date && frm.doc.to_date) {
		const fromLabel = frappe.datetime.str_to_user(frm.doc.from_date);
		const toLabel = frappe.datetime.str_to_user(frm.doc.to_date);
		frm.set_value("submission_period", `${fromLabel} to ${toLabel}`);
	} else {
		frm.set_value("submission_period", null);
	}
}

// frm.call with `doc` on a GET request puts the whole return, with every linked transaction, in
// the URL, which web servers refuse (HTTP 414). Send its name and let the server load it.
function call_saved_return(frm, { method, callback }) {
	if (frm.is_dirty()) {
		frappe.throw(__("Please save the return first."));
	}
	return frappe.call({
		method: "run_doc_method",
		type: "GET",
		args: { dt: frm.doc.doctype, dn: frm.doc.name, method },
		callback,
	});
}

function download_csv(filename, rows) {
	const csv = rows
		.map((row) =>
			row
				.map((value) => `"${String(value ?? "").replace(/"/g, '""')}"`)
				.join(","),
		)
		.join("\n");
	const blob = new Blob([csv], { type: "text/csv;charset=utf-8;" });
	const url = URL.createObjectURL(blob);
	const link = document.createElement("a");
	link.href = url;
	link.download = filename;
	link.click();
	URL.revokeObjectURL(url);
}

function show_efiling_fields(frm) {
	call_saved_return(frm, { method: "get_efiling_fields" }).then((r) => {
		const data = r.message;
		if (!data) return;
		const money = (value) =>
			value === null || value === undefined ? "" : format_currency(value, "ZAR");
		const warnings = data.warnings.length
			? `<div class="alert alert-warning"><b>${__("Check before keying")}</b><ul>${data.warnings
					.map((warning) => `<li>${frappe.utils.escape_html(warning)}</li>`)
					.join("")}</ul></div>`
			: "";
		const rows = data.fields
			.map(
				(row) => `<tr class="${row.source === "Not prepared" ? "text-muted" : ""}">
					<td><b>${frappe.utils.escape_html(row.field)}</b></td>
					<td>${frappe.utils.escape_html(row.label)}<div class="small text-muted">${frappe.utils.escape_html(
						row.basis,
					)}</div></td>
					<td class="text-right">${money(row.amount)}</td>
					<td>${frappe.utils.escape_html(row.source)}${
						row.note ? `<div class="small text-muted">${frappe.utils.escape_html(row.note)}</div>` : ""
					}</td>
				</tr>`,
			)
			.join("");
		const guide = data.guide;
		const dialog = new frappe.ui.Dialog({
			title: __("VAT201 eFiling Fields"),
			size: "extra-large",
			fields: [{ fieldtype: "HTML", fieldname: "sheet" }],
			primary_action_label: __("Download CSV"),
			primary_action() {
				download_csv(
					`${frm.doc.name}-efiling-fields.csv`,
					[["Field", "Label", "Amount", "Basis", "Source", "Note"]].concat(
						data.fields.map((row) => [row.field, row.label, row.amount ?? "", row.basis, row.source, row.note]),
					),
				);
			},
		});
		dialog.fields_dict.sheet.$wrapper.html(`
			${warnings}
			<table class="table table-bordered table-sm">
				<thead><tr><th>${__("Field")}</th><th>${__("Label")}</th><th class="text-right">${__(
					"Amount",
				)}</th><th>${__("Source")}</th></tr></thead>
				<tbody>${rows}</tbody>
			</table>
			<p class="small text-muted">${__("Layout from SARS {0} revision {1}, effective {2}.", [
				guide.document,
				guide.revision,
				frappe.datetime.str_to_user(guide.effective_date),
			])}</p>`);
		dialog.show();
	});
}
