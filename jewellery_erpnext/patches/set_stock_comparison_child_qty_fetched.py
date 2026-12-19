"""Mark the existing Stock Comparison rows of Stock Reconciliations as "child quantity fetched".

A row Save adds from Items before "Get Child Stock Reconcilliation" has no child quantity yet and
shows no difference until that button fetches it (``stock_reonciliation._child_qty_known``). Every
row stored before this patch came from that button (or the DB Client Script it replaced), which
always wrote both sides, so their differences stay exactly as stored. Runs before
``set_stock_reconciliation_purity_difference``, which builds the Purity-wise Difference from these
rows. Idempotent.
"""

import frappe

TABLE = "Stock Comparison"
FIELD = "child_qty_fetched"


def execute():
	if not frappe.db.table_exists(TABLE) or not frappe.db.has_column(TABLE, FIELD):
		return
	frappe.db.set_value(
		TABLE,
		{"parenttype": "Stock Reconciliation", FIELD: 0},
		FIELD,
		1,
		update_modified=False,
	)
