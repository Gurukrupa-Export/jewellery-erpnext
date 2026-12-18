"""Child Stock Reconcilation.stock_reconciliation_status: fill it for existing children from their
Stock Reconciliation (its workflow state, else Draft / Submitted / Cancelled from its docstatus).
New and changed ones are kept in step by stock_reonciliation.sync_child_reconciliation_status.

Wired in ``patches.txt`` (post_model_sync, after the doctype sync adds the column) and
``create_test_data.setup_data``. Idempotent: one UPDATE from the current parent values.
"""

import frappe


def execute():
	if not frappe.db.has_column(
		"Child Stock Reconcilation", "stock_reconciliation_status"
	):
		return
	workflow_state = (
		"nullif(s.workflow_state, '')"
		if frappe.db.has_column("Stock Reconciliation", "workflow_state")
		else "null"
	)
	frappe.db.sql(
		f"""
		update `tabChild Stock Reconcilation` c
		join `tabStock Reconciliation` s on s.name = c.stock_reconcillation
		set c.stock_reconciliation_status = coalesce(
			{workflow_state},
			case s.docstatus when 1 then 'Submitted' when 2 then 'Cancelled' else 'Draft' end
		)
		"""
	)
