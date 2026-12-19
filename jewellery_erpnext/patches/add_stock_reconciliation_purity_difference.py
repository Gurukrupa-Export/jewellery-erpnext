"""Stock Reconciliation: positive / negative difference per purity.

* ``custom_purity_difference_summary`` (below ``custom_stock_comparison``): one row per Metal
  Touch (22KT, 24KT, ...), or per Item Group for items without a purity, with the positive and
  negative Stock Comparison difference (child doctype ``Stock Reconciliation Purity Difference``).
* Hides ``custom_positive_difference_qty`` / ``custom_negative_difference_qty``, which the table
  replaces. They are kept (and still computed) so no stored value or report breaks.

Values are computed by ``stock_reonciliation.set_reconciliation_summaries`` on validate. Wired, as
``add_stock_reconciliation_summary_fields``, in this ``post_model_sync`` patch and
``create_test_data.setup_data``. Idempotent.
"""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.custom.doctype.property_setter.property_setter import make_property_setter

REPLACED_TOTALS = ("custom_positive_difference_qty", "custom_negative_difference_qty")


def execute():
	create_custom_fields(
		{
			"Stock Reconciliation": [
				{
					"fieldname": "custom_purity_difference_summary",
					"fieldtype": "Table",
					"label": "Purity-wise Difference",
					"options": "Stock Reconciliation Purity Difference",
					"insert_after": "custom_stock_comparison",
					"read_only": 1,
					"no_copy": 1,
					"module": "Jewellery Erpnext",
				},
			],
		},
		ignore_validate=True,
	)
	for fieldname in REPLACED_TOTALS:
		if frappe.db.exists(
			"Custom Field", {"dt": "Stock Reconciliation", "fieldname": fieldname}
		):
			make_property_setter(
				"Stock Reconciliation",
				fieldname,
				"hidden",
				"1",
				"Check",
				validate_fields_for_doctype=False,
			)
