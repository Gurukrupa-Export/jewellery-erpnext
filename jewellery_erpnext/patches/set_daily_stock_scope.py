"""Daily Stock Reconciliations made before items could be chosen: they covered every item of one
warehouse, and their physical figures came from a Physical Stock Reconciliation.

``post_model_sync``. Writes only those facts, without touching ``modified``; safe to run again.
"""

import frappe

DAILY = "Daily Stock Reconciliation"


def execute():
	daily = frappe.qb.DocType(DAILY)
	item = frappe.qb.DocType("Daily Stock Reconciliation Item")
	compared = frappe.qb.DocType("Daily Stock Comparison")

	# A row without a warehouse is one of the earlier checks; the rows are filled last.
	names = (
		frappe.qb.from_(item)
		.select(item.parent)
		.distinct()
		.where((item.parenttype == DAILY) & item.warehouse.isnull())
		.run(pluck=True)
	)
	if not names:
		return
	counted = (
		frappe.qb.from_(compared)
		.select(compared.parent)
		.distinct()
		.where(compared.parent.isin(names) & (compared.counted == 1))
		.run(pluck=True)
	)
	frappe.qb.update(daily).set(daily.all_items, 1).where(daily.name.isin(names)).run()
	if counted:
		frappe.qb.update(daily).set(
			daily.count_source, "Physical Stock Reconciliation"
		).where(daily.name.isin(counted)).run()
	for name, warehouse in frappe.get_all(
		DAILY,
		filters={"name": ["in", names]},
		fields=["name", "warehouse"],
		as_list=True,
	):
		frappe.qb.update(item).set(item.warehouse, warehouse).where(
			(item.parent == name) & item.warehouse.isnull()
		).run()
