"""Number every Stock Reconciliation's Stock Comparison rows 1..n again, in their stored order.

Saving a draft dropped the rows whose item left Items without renumbering the rest, so a table
showed No. 4, 17, 21, 23 (MAT-RECO-2026-00064). ``sync_comparison_from_items`` now renumbers on
save; this fixes the rows already stored, in any state (the number is display only). Only rows
whose number changes are written, ``modified`` is untouched, and a second run changes nothing.
"""

import frappe

TABLE = "Stock Comparison"
PARENT = "Stock Reconciliation"
FIELD = "custom_stock_comparison"

RENUMBER = f"""
	update `tab{TABLE}` sc
	join (
		select name,
			row_number() over (partition by parent order by idx, creation, name) as new_idx
		from `tab{TABLE}`
		where parenttype = %(parent)s and parentfield = %(field)s
	) numbered on numbered.name = sc.name
	set sc.idx = numbered.new_idx
	where sc.idx <> numbered.new_idx
"""


def execute():
	if not frappe.db.table_exists(TABLE):
		return
	frappe.db.sql(RENUMBER, {"parent": PARENT, "field": FIELD})
