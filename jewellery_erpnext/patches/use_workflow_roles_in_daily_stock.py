"""Daily Stock Reconciliation: its roles come from the Workflow only.

"Stock Manager" and "Chief of Production" were fixed in the first version. Where the Workflow still has
them, System Manager takes their steps until the site puts its own roles there; steps already given to
another role stay. The two roles lose their rights on the check, and Chief of Production on the count
(Stock Manager keeps that one: it counted for a Stock Reconciliation before). Then every role in the
Workflow gets the rights its steps need. The Role itself is not deleted.

Run once by migrate: afterwards the site may use any role on the Workflow form, these two as well.
"""

import frappe

from jewellery_erpnext.jewellery_erpnext.doctype.daily_stock_reconciliation.workflow_roles import (
	ADMIN,
	COUNT,
	DAILY,
	sync_rights,
)

STORE, CHIEF = "Stock Manager", "Chief of Production"


def execute():
	remove_old_rights()
	for name in frappe.get_all(
		"Workflow", filters={"document_type": DAILY}, pluck="name"
	):
		workflow = frappe.get_doc("Workflow", name)
		if replace_old_roles(workflow):
			workflow.flags.ignore_permissions = True
			workflow.save()
		if workflow.is_active:
			sync_rights(workflow)


def remove_old_rights():
	"""Only a site changed in Role Permissions Manager has rows of its own; elsewhere the DocType rules."""
	for doctype, roles in ((DAILY, (STORE, CHIEF)), (COUNT, (CHIEF,))):
		for name in frappe.get_all(
			"Custom DocPerm",
			filters={"parent": doctype, "role": ["in", roles]},
			pluck="name",
		):
			frappe.delete_doc(
				"Custom DocPerm", name, ignore_permissions=True, force=True
			)
		frappe.clear_cache(doctype=doctype)


def replace_old_roles(workflow):
	old = [
		(row, field)
		for rows, field in (
			(workflow.states, "allow_edit"),
			(workflow.transitions, "allowed"),
		)
		for row in rows
		if row.get(field) in (STORE, CHIEF)
	]
	for row, field in old:
		row.set(field, ADMIN)
	return bool(old)
