"""Remove the unused SARS eFiling username and password from South Africa VAT Settings.

Nothing in the suite ever read them: the section was hidden and marked as a placeholder.
A stored SARS eFiling login is a risk with no use, so any saved password is deleted from
Frappe's encrypted password store and the leftover columns are dropped. Frappe keeps a
removed field's column, so the username would otherwise stay in the table.
"""

import frappe

DOCTYPE = "South Africa VAT Settings"
FIELDS = ("sars_efiling_username", "sars_efiling_password")


def execute() -> None:
	frappe.db.delete("__Auth", {"doctype": DOCTYPE, "fieldname": ["in", FIELDS]})
	for fieldname in FIELDS:
		if frappe.db.has_column(DOCTYPE, fieldname):
			frappe.db.sql_ddl(f"alter table `tab{DOCTYPE}` drop column `{fieldname}`")
	frappe.clear_cache(doctype=DOCTYPE)
