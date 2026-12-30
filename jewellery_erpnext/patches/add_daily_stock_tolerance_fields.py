"""Company tolerances of the Daily Stock Reconciliation, in the item's own unit (gram, carat).

They have their own fields because Company's Metal / Diamond / Gemstone Tolerance are a percentage of
the rate: the BOM dialogs of the sales and purchase documents read them (``quotation.validate_rate``).
Their values are therefore not copied here. Empty (0) means every difference needs approval.

Wired in two idempotent places per the app convention (``after_migrate`` is disabled): this
``post_model_sync`` patch and ``create_test_data.setup_data``.
"""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields


def _tolerance(fieldname, label, insert_after):
	return {
		"fieldname": fieldname,
		"fieldtype": "Float",
		"label": label,
		"insert_after": insert_after,
		"precision": "3",
		"non_negative": 1,
		"module": "Jewellery Erpnext",
	}


FIELDS = [
	{
		"fieldname": "custom_daily_stock_tolerance_section",
		"fieldtype": "Section Break",
		"label": "Daily Stock Reconciliation Tolerance",
		# Beside the rate Tolerance section, not after it: there Frappe would move it into the next tab.
		"insert_after": "custom_freeze_entries",
		"description": (
			"The biggest difference per item, or per work order, that needs no approval in a Daily Stock Reconciliation. "
			"0 means every difference needs approval. This is a quantity, not the rate percentage of the Tolerance section."
		),
		"module": "Jewellery Erpnext",
	},
	_tolerance(
		"custom_daily_stock_metal_tolerance",
		"Metal and Finding (Gram)",
		"custom_daily_stock_tolerance_section",
	),
	_tolerance(
		"custom_daily_stock_gemstone_tolerance",
		"Gemstone (Carat)",
		"custom_daily_stock_metal_tolerance",
	),
	{
		"fieldname": "custom_daily_stock_tolerance_column",
		"fieldtype": "Column Break",
		"insert_after": "custom_daily_stock_gemstone_tolerance",
		"module": "Jewellery Erpnext",
	},
	_tolerance(
		"custom_daily_stock_diamond_tolerance",
		"Diamond (Carat)",
		"custom_daily_stock_tolerance_column",
	),
	_tolerance(
		"custom_daily_stock_other_tolerance",
		"Other Items (in the item's UOM)",
		"custom_daily_stock_diamond_tolerance",
	),
	_tolerance(
		"custom_daily_stock_work_order_tolerance",
		"Work Order Gross Weight (Gram)",
		"custom_daily_stock_other_tolerance",
	),
]


def execute():
	create_custom_fields({"Company": FIELDS}, ignore_validate=True)
	frappe.clear_cache(doctype="Company")
