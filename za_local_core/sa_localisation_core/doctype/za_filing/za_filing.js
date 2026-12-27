frappe.ui.form.on("ZA Filing", {
	refresh(frm) {
		if (
			frm.doc.docstatus === 0 &&
			["Draft", "Reviewed"].includes(frm.doc.status) &&
			frm.doc.reviewed_by === frappe.session.user
		) {
			const label = frm.doc.status === "Reviewed" ? __("Re-Mark Reviewed") : __("Mark Reviewed");
			frm.add_custom_button(label, () => {
				frm.call("mark_reviewed").then(() => frm.reload_doc());
			});
		}
		if (frm.doc.docstatus === 1 && frappe.model.can_submit("ZA Filing")) {
			frm.add_custom_button(__("Link Payment"), () => link_payment(frm));
		}
	},
});

function link_payment(frm) {
	// Not frm.call with `doc`: on a GET request that puts the whole filing in the URL, which
	// web servers refuse (HTTP 414) once it is long. Send its name; the server loads it.
	frappe
		.call({
			method: "run_doc_method",
			type: "GET",
			args: { dt: frm.doc.doctype, dn: frm.doc.name, method: "get_payment_candidates" },
		})
		.then((r) => {
		const candidates = r.message || [];
		const linked = frm.doc.payments || [];
		const dialog = new frappe.ui.Dialog({
			title: __("Link Payment"),
			size: "large",
			fields: [
				{
					fieldtype: "HTML",
					fieldname: "summary",
					options: `<p class="text-muted">${__("Declared {0}, paid {1}, outstanding {2}.", [
						format_currency(frm.doc.declared_amount, frm.doc.currency),
						format_currency(frm.doc.paid_amount, frm.doc.currency),
						format_currency(frm.doc.outstanding_amount, frm.doc.currency),
					])}</p>`,
				},
				{ fieldtype: "HTML", fieldname: "candidates" },
				{ fieldtype: "Section Break", label: __("Or link a voucher by name") },
				{
					fieldtype: "Select",
					fieldname: "voucher_type",
					label: __("Voucher Type"),
					options: ["Journal Entry", "Payment Entry"],
					default: "Journal Entry",
				},
				{
					fieldtype: "Dynamic Link",
					fieldname: "voucher_no",
					label: __("Voucher"),
					options: "voucher_type",
					get_query: () => ({ filters: { company: frm.doc.company, docstatus: 1 } }),
				},
				{ fieldtype: "Column Break" },
				{
					fieldtype: "Currency",
					fieldname: "amount",
					label: __("Amount to Allocate"),
					description: __("Leave empty to allocate the voucher's full bank amount."),
				},
				{ fieldtype: "Data", fieldname: "reference", label: __("Payment Reference") },
				{ fieldtype: "Section Break", label: __("Linked payments") },
				{ fieldtype: "HTML", fieldname: "linked" },
			],
			primary_action_label: __("Link Voucher"),
			primary_action(values) {
				if (!values.voucher_no) {
					frappe.throw(__("Choose a voucher, or link one of the suggestions above."));
				}
				add_payment(frm, dialog, values);
			},
		});

		const candidate_html = candidates.length
			? `<table class="table table-bordered table-sm">
				<thead><tr><th>${__("Voucher")}</th><th>${__("Date")}</th><th class="text-right">${__(
					"Amount",
				)}</th><th>${__("Reference")}</th><th>${__("Why suggested")}</th><th></th></tr></thead>
				<tbody>${candidates
					.map(
						(row, index) => `<tr>
						<td>${frappe.utils.escape_html(row.voucher_type)} ${frappe.utils.escape_html(row.voucher_no)}</td>
						<td>${frappe.datetime.str_to_user(row.posting_date)}</td>
						<td class="text-right">${format_currency(row.amount, frm.doc.currency)}</td>
						<td>${frappe.utils.escape_html(row.reference || "")}</td>
						<td>${frappe.utils.escape_html(row.match)}</td>
						<td><button class="btn btn-xs btn-default" data-candidate="${index}">${__("Link")}</button></td>
					</tr>`,
					)
					.join("")}</tbody></table>`
			: `<p class="text-muted">${__(
					"No unlinked bank voucher matches this filing. Link one by name below.",
				)}</p>`;
		dialog.fields_dict.candidates.$wrapper.html(candidate_html);
		dialog.fields_dict.candidates.$wrapper.on("click", "[data-candidate]", (event) => {
			const row = candidates[cint($(event.currentTarget).attr("data-candidate"))];
			add_payment(frm, dialog, {
				voucher_type: row.voucher_type,
				voucher_no: row.voucher_no,
				reference: row.reference,
			});
		});

		const linked_html = linked.length
			? `<table class="table table-bordered table-sm"><tbody>${linked
					.map(
						(row) => `<tr>
						<td>${frappe.utils.escape_html(row.voucher_type)} ${frappe.utils.escape_html(row.voucher_no)}</td>
						<td class="text-right">${format_currency(row.amount, frm.doc.currency)}</td>
						<td><button class="btn btn-xs btn-default" data-unlink="${row.name}">${__("Unlink")}</button></td>
					</tr>`,
					)
					.join("")}</tbody></table>`
			: `<p class="text-muted">${__("No payment linked yet.")}</p>`;
		dialog.fields_dict.linked.$wrapper.html(linked_html);
		dialog.fields_dict.linked.$wrapper.on("click", "[data-unlink]", (event) => {
			const row_name = $(event.currentTarget).attr("data-unlink");
			frappe.confirm(__("Unlink this payment from the filing? The voucher itself is not changed."), () => {
				frm.call({ method: "remove_payment", doc: frm.doc, args: { row_name }, type: "POST" }).then(
					() => {
						dialog.hide();
						frm.reload_doc();
					},
				);
			});
		});
		dialog.show();
	});
}

function add_payment(frm, dialog, values) {
	frm.call({
		method: "add_payment",
		doc: frm.doc,
		type: "POST",
		args: {
			voucher_type: values.voucher_type,
			voucher_no: values.voucher_no,
			amount: values.amount || null,
			reference: values.reference || null,
		},
		freeze: true,
	}).then(() => {
		dialog.hide();
		frm.reload_doc();
	});
}
