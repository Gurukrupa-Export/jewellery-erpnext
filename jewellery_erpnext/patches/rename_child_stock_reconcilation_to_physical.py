"""Rename the DocType "Child Stock Reconcilation" to "Physical Stock Reconciliation".

pre_model_sync: the app now ships the doctype as ``physical_stock_reconciliation``. Renamed
before the model sync, so the sync updates the renamed record instead of creating an empty
"Physical Stock Reconciliation" next to the old one (which would make the rename impossible).
``frappe.rename_doc`` renames the table and every reference Frappe knows of: Link / Table options,
link values (Client Script ``dt``, Server Script ``reference_doctype``, Custom DocPerm, Property
Setter, Custom Field ...), dynamic links (Workspace Link), parenttype of its child rows.

It does not change code. The site's DB scripts name the doctype in their code, and would break:
the After Submit Server Script "Stock Reconciliation Before Save" reads it with get_value (a
missing table: every Stock Reconciliation submit fails), the Client Script "Child Stock
Reconcilation" registers its scan and warehouse handlers on it, "Stock Reconciliation Get work
Order" lists it for the work-order comparison. So the old name in the code of Client and Server
Scripts is replaced by the new one, and the visible "Child Reconciliation" wording with "Physical
Reconciliation". Nothing else in those scripts changes, and their names stay. The child tables keep
their names ("Child Stock Reconcilation Item", "Previous Child Stock Reconciliation": the
gke_customization fixtures carry Custom Fields of the Item table), so the replacement leaves them
alone.

Also: the Workspace link label still reading the old name, and the label of the Stock
Reconciliation button ``custom_get_child_stock_reconcilliation`` (a gke_customization fixture
Custom Field, re-synced on every migrate: set with a Property Setter, which applies over it).

Idempotent: renames only while the old doctype exists; the replacements find nothing once done.
"""

import re

import frappe
from frappe.custom.doctype.property_setter.property_setter import make_property_setter

OLD = "Child Stock Reconcilation"
NEW = "Physical Stock Reconciliation"

# The old doctype name, but not the child tables that start with it.
OLD_NAME = re.compile(r"Child Stock Reconcilation(?! Item)")
# What the scripts show users ("Not Available in Child Reconciliation").
OLD_WORDING = re.compile(r"\bChild Reconciliation\b")
NEW_WORDING = "Physical Reconciliation"

SCRIPT_DOCTYPES = ("Client Script", "Server Script")

BUTTON_DOCTYPE = "Stock Reconciliation"
BUTTON_FIELD = "custom_get_child_stock_reconcilliation"
BUTTON_LABEL = "Get Physical Stock Reconciliation"


def execute():
	rename_doctype()
	for doctype, name in rewrite_scripts():
		print(f"{doctype} {name!r}: {OLD!r} -> {NEW!r}")
	rename_workspace_links()
	set_button_label()


def rename_doctype():
	if not frappe.db.exists("DocType", OLD) or frappe.db.exists("DocType", NEW):
		return
	frappe.rename_doc(
		"DocType", OLD, NEW, force=True, show_alert=False, rebuild_search=False
	)


def renamed_script(code):
	"""``code`` with the old doctype name and wording replaced."""
	return OLD_WORDING.sub(NEW_WORDING, OLD_NAME.sub(NEW, code or ""))


def rewrite_scripts():
	"""Replace the old name in the code of every Client / Server Script (enabled or not: a
	disabled one is broken the day it is enabled). Returns the ``(doctype, name)`` changed."""
	changed = []
	for doctype in SCRIPT_DOCTYPES:
		if not frappe.db.table_exists(doctype):
			continue
		for row in frappe.get_all(
			doctype,
			filters={"script": ["like", "%Child%Reconcil%"]},
			fields=["name", "script"],
			order_by="name asc",
		):
			code = renamed_script(row.script)
			if code == row.script:
				continue
			frappe.db.set_value(doctype, row.name, "script", code, update_modified=False)
			changed.append((doctype, row.name))
	return changed  # migrate clears the cache (server_script_map) when it ends


def rename_workspace_links():
	if not frappe.db.table_exists("Workspace Link"):
		return
	frappe.db.set_value(
		"Workspace Link",
		{"link_to": NEW, "label": OLD},
		"label",
		NEW,
		update_modified=False,
	)


def set_button_label():
	if not frappe.get_meta(BUTTON_DOCTYPE).has_field(BUTTON_FIELD):
		return
	make_property_setter(
		BUTTON_DOCTYPE,
		BUTTON_FIELD,
		"label",
		BUTTON_LABEL,
		"Data",
		validate_fields_for_doctype=False,
	)
