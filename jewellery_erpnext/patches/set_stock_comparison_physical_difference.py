"""Recompute the stored Stock Comparison differences of existing Stock Reconciliations.

The difference is now Physical Stock Reconciliation qty - Stock Reconciliation qty (it was the
other way round), and pure weights are truncated to 3 decimals instead of rounded. Saving does
this for a draft, but one in Send For Approval or submitted is never saved again. For every
reconciliation with Stock Comparison rows, from the quantities as stored (``qty``,
``currenty_qty``, ``child_qty_fetched``):

* each row's ``diff_qty`` and ``pure_weight``;
* the (hidden) positive / negative difference totals;
* the Purity-wise Difference rows (replaced, as ``set_stock_reconciliation_purity_difference``).

Written directly (``update_modified=False``), so no validation, workflow or approval lock runs and
nothing else on the document changes. Idempotent: everything is recomputed from the stored
quantities. The "Adjust Qty" Server Script compares ``abs(diff_qty)``, so the new sign flags the
same reconciliations.
"""

import frappe
from frappe.utils import cstr, flt

from jewellery_erpnext.jewellery_erpnext.customization.stock_reconciliation.stock_reonciliation import (
	PRECISION,
	difference_summary,
	pure_weight,
	purity_difference_summary,
	purity_items,
)

PARENT = "Stock Reconciliation"
COMPARISON = "Stock Comparison"
COMPARISON_FIELD = "custom_stock_comparison"
PURITY_TABLE = "Stock Reconciliation Purity Difference"
PURITY_FIELD = "custom_purity_difference_summary"


def execute():
	if not frappe.db.table_exists(COMPARISON):
		return
	rows_by_parent = {}
	for row in frappe.get_all(
		COMPARISON,
		filters={"parenttype": PARENT, "parentfield": COMPARISON_FIELD},
		fields=[
			"name",
			"parent",
			"item_code",
			"qty",
			"currenty_qty",
			"child_qty_fetched",
			"diff_qty",
			"pure_weight",
		],
		order_by="parent asc, idx asc",
	):
		rows_by_parent.setdefault(row.parent, []).append(row)
	if not rows_by_parent:
		return

	purities = purity_items(
		[row.item_code for rows in rows_by_parent.values() for row in rows]
	)
	parent_meta = frappe.get_meta(PARENT)
	has_totals = parent_meta.has_field("custom_positive_difference_qty")
	has_purity_table = parent_meta.has_field(PURITY_FIELD) and frappe.db.table_exists(
		PURITY_TABLE
	)

	for parent, rows in rows_by_parent.items():
		stored = {row.name: (flt(row.diff_qty), flt(row.pure_weight)) for row in rows}
		positive, negative = difference_summary(rows)  # sets each row's diff_qty
		for row in rows:
			row.pure_weight = (
				pure_weight(row.diff_qty, purities[row.item_code])
				if cstr(row.item_code) in purities
				else 0.0
			)
			if stored[row.name] != (flt(row.diff_qty), flt(row.pure_weight)):
				frappe.db.set_value(
					COMPARISON,
					row.name,
					{"diff_qty": row.diff_qty, "pure_weight": row.pure_weight},
					update_modified=False,
				)
		if has_totals:
			frappe.db.set_value(
				PARENT,
				parent,
				{
					"custom_positive_difference_qty": flt(positive, PRECISION),
					"custom_negative_difference_qty": flt(negative, PRECISION),
				},
				update_modified=False,
			)
		if has_purity_table:
			write_purity_difference(parent, purity_difference_summary(rows, purities))


def write_purity_difference(parent, summary):
	"""Replace ``parent``'s Purity-wise Difference rows with ``summary``."""
	frappe.db.delete(
		PURITY_TABLE, {"parent": parent, "parenttype": PARENT, "parentfield": PURITY_FIELD}
	)
	for idx, values in enumerate(summary, start=1):
		frappe.get_doc(
			{
				"doctype": PURITY_TABLE,
				"parent": parent,
				"parenttype": PARENT,
				"parentfield": PURITY_FIELD,
				"idx": idx,
				**values,
			}
		).db_insert()
