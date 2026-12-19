"""Stock Reconciliation: collapsible Items section, fixed Stock Comparison columns.

ITEMS SECTION
-------------
A Stock Reconciliation can carry thousands of item rows, and the Stock Comparison sits
below them. ``sb9`` (the ERPNext section holding ``items``, the "Get Physical Stock
Reconciliation" button and the Item Group summary) becomes a collapsible "Items" section,
like the sections of the Parent Manufacturing Order form. It stays open while the table is
empty, so the button is in reach on a new document, and is collapsed once items are in.

``sb9`` is an ERPNext field, so this is Property Setters, not a JSON change. A new custom
Section Break around ``items`` is not an option: ``Meta.sort_fields`` moves a custom Section
Break to the END of the section named in ``insert_after``.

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
from frappe.custom.doctype.property_setter.property_setter import make_property_setter
from frappe.model.utils.user_settings import clear_user_settings_cache, sync_user_settings

PARENT = "Stock Reconciliation"
GRID = "Stock Comparison"

ITEMS_SECTION = {
	"label": ("Items", "Data"),
	"collapsible": ("1", "Check"),
	"collapsible_depends_on": ("eval:!(doc.items || []).length", "Code"),
}


def execute():
	if not frappe.get_meta(PARENT).has_field("sb9"):
		return

	for prop, (value, property_type) in ITEMS_SECTION.items():
		make_property_setter(
			PARENT,
			"sb9",
			prop,
			value,
			property_type,
			validate_fields_for_doctype=False,
		)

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
