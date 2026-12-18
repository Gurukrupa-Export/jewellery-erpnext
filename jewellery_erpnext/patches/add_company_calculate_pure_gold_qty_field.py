"""Company "Calculate Pure Gold Qty" (``custom_calculate_pure_gold_qty``), ticked by default.

Unticking it lets a company that does not manufacture save metal Stock Entries and Material
Requests without a Manufacturing Setting Pure Gold Item (``metal_utils.skip_pure_gold_calculation``).
The column default is 1, so every existing company stays ticked and nothing changes until
someone unticks it. Idempotent.
"""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

FIELD = {
	"fieldname": "custom_calculate_pure_gold_qty",
	"label": "Calculate Pure Gold Qty",
	"fieldtype": "Check",
	"default": "1",
	"insert_after": "default_holiday_list",
	"description": (
		"Untick for a company that does not manufacture. Metal rows in its Stock Entries "
		"and Material Requests then skip the Manufacturing Setting Pure Gold Item lookup, "
		"and Pure Qty is left blank."
	),
	"module": "Jewellery Erpnext",
}


def execute():
	if frappe.db.has_column("Company", FIELD["fieldname"]):
		return

	create_custom_fields({"Company": [FIELD]}, ignore_validate=True)
