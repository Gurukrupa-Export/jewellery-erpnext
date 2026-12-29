"""Daily Stock Reconciliation: fill the new Pure Weight of the Stock Comparison rows already saved.

A draft gets it on its next save, but a submitted check is never saved again. Safe to run again.
"""

import frappe

from jewellery_erpnext.jewellery_erpnext.customization.stock_reconciliation.stock_reonciliation import (
	pure_weight,
	purity_items,
)

DOCTYPE = "Daily Stock Comparison"


def execute():
	rows = frappe.get_all(
		DOCTYPE,
		filters={"difference_qty": ["!=", 0], "pure_weight": 0},
		fields=["name", "item_code", "difference_qty"],
	)
	purities = purity_items({row.item_code for row in rows})
	for row in rows:
		if row.item_code in purities:
			frappe.db.set_value(
				DOCTYPE,
				row.name,
				"pure_weight",
				pure_weight(row.difference_qty, purities[row.item_code]),
				update_modified=False,
			)
