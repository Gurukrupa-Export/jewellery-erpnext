"""Ensure ``Company.custom_calculate_pure_gold_qty`` exists (default on).

Unticking it lets a non-manufacturing company save metal Stock Entries without a
Manufacturing Setting Pure Gold Item. Existing companies get the column default 1,
so nothing changes until someone unticks it.
"""
import frappe

FIELD = {
	"fieldname": "custom_calculate_pure_gold_qty",
	"label": "Calculate Pure Gold Qty",
	"fieldtype": "Check",
	"default": "1",
	"insert_after": "default_holiday_list",
	"description": (
		"Untick for companies that do not manufacture. Metal rows in Stock Entry then "
		"skip the Manufacturing Setting Pure Gold Item lookup and Pure Qty is left blank."
	),
	"module": "Jewellery Erpnext",
}


def execute():
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	if frappe.db.has_column("Company", FIELD["fieldname"]):
		return

	create_custom_fields({"Company": [FIELD]}, ignore_validate=True)
	frappe.db.commit()
	frappe.logger().info(
		"add_company_calculate_pure_gold_qty_field: created Company.custom_calculate_pure_gold_qty"
	)
