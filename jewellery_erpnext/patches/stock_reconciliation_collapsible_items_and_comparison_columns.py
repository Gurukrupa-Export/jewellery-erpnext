"""Stock Reconciliation: Stock Comparison columns in code.

ITEMS SECTION
-------------
This patch used to make ERPNext's whole items section (``sb9``) collapsible. Only the
Items table is meant to collapse, so that moved to
``stock_reconciliation_collapsible_items_table``, which also removes the ``sb9`` Property
Setters this patch wrote on the sites where it already ran.

STOCK COMPARISON COLUMNS
------------------------
The grid order (Item Code, Warehouse, Qty in Stock Reconciliation, Qty in Physical
Reconciliation, Pure Weight, Difference) is set in ``stock_comparison.json``. Two things
on the sites would still override it, so both go:

* the Customize Form ``in_list_view`` Property Setters on ``currenty_qty`` / ``diff_qty``;
* each user's saved "Configure Columns" layout for this one grid
  (``__UserSettings`` -> ``GridView`` -> ``Stock Comparison`` of Stock Reconciliation).
  Other grids and other settings of the user are kept.

Idempotent.
"""

import json

import frappe
from frappe.model.utils.user_settings import clear_user_settings_cache, sync_user_settings

PARENT = "Stock Reconciliation"
GRID = "Stock Comparison"


def execute():
	frappe.db.delete(
		"Property Setter",
		{
			"doc_type": GRID,
			"field_name": ["in", ["currenty_qty", "diff_qty"]],
			"property": ["in", ["in_list_view", "columns"]],
		},
	)

	_reset_saved_grid_columns()

	frappe.clear_cache(doctype=PARENT)
	frappe.clear_cache(doctype=GRID)


def _reset_saved_grid_columns():
	# Settings are written to the cache first; flush them so none is lost or brought back.
	sync_user_settings()

	for user, data in frappe.db.sql(
		"select `user`, `data` from `__UserSettings` where `doctype` = %s", PARENT
	):
		try:
			settings = json.loads(data or "{}")
		except ValueError:
			continue
		grid_view = settings.get("GridView") if isinstance(settings, dict) else None
		if not isinstance(grid_view, dict) or GRID not in grid_view:
			continue

		grid_view.pop(GRID)
		frappe.db.sql(
			"update `__UserSettings` set `data` = %s where `doctype` = %s and `user` = %s",
			(json.dumps(settings), PARENT, user),
		)

	clear_user_settings_cache(PARENT)
