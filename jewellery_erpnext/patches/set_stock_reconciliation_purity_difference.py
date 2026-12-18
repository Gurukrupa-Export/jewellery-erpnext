"""Backfill the Purity-wise Difference table on existing Stock Reconciliations.

``set_reconciliation_summaries`` builds the table on save, so a reconciliation saved before
``add_stock_reconciliation_purity_difference`` showed none -- and one in Send For Approval or
submitted is never saved again. This builds it for every reconciliation that has Stock Comparison
rows, from the rows as stored (difference = Quantity in Stock Reconciliation - Quantity in Child
Reconciliation, as on save). The summary rows are written directly, so no validation, workflow or
lock runs and nothing else on the document changes. Idempotent: each reconciliation's rows are
replaced.

Registered twice in patches.txt: the 2026-12-18 line re-runs it to fill Pure Positive / Negative
Qty on rows the first run wrote before those columns existed.
"""

import frappe

from jewellery_erpnext.jewellery_erpnext.customization.stock_reconciliation.stock_reonciliation import (
	difference_summary,
	purity_difference_summary,
)

PARENT = "Stock Reconciliation"
TABLE = "Stock Reconciliation Purity Difference"
FIELD = "custom_purity_difference_summary"


def execute():
	if not frappe.db.table_exists(TABLE) or not frappe.get_meta(PARENT).has_field(
		FIELD
	):
		return
	rows_by_parent = {}
	for row in frappe.get_all(
		"Stock Comparison",
		filters={"parenttype": PARENT, "parentfield": "custom_stock_comparison"},
		fields=["parent", "item_code", "qty", "currenty_qty", "child_qty_fetched"],
		order_by="parent asc, idx asc",
	):
		rows_by_parent.setdefault(row.parent, []).append(row)

	for parent, rows in rows_by_parent.items():
		difference_summary(rows)  # signed diff_qty, in memory only
		frappe.db.delete(
			TABLE, {"parent": parent, "parenttype": PARENT, "parentfield": FIELD}
		)
		for idx, values in enumerate(purity_difference_summary(rows), start=1):
			frappe.get_doc(
				{
					"doctype": TABLE,
					"parent": parent,
					"parenttype": PARENT,
					"parentfield": FIELD,
					"idx": idx,
					**values,
				}
			).db_insert()
