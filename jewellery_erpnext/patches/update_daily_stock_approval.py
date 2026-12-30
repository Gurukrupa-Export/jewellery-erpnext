"""Daily Stock Reconciliation: its approval works as in the Stock Reconciliation workflow, and the reasons
are shown again to the System Manager.

The state "Pending Chief of Production" is now called "Send For Approval": in the workflow already
created (its roles and conditions stay), in the checks waiting for approval, their Workflow Actions and
their draft counts. An approver may approve a check they made or counted.

The reasons need the permission level 1. A site whose permissions were changed in Role Permissions Manager
uses only those, without that level when they were changed before it existed. The approvers get it from the
Workflow (use_workflow_roles_in_daily_stock). Safe to run again.
"""

import frappe

DOCTYPE = "Daily Stock Reconciliation"
COUNT = "Physical Stock Reconciliation"
REASON_ROLES = ("System Manager",)
OLD, NEW = "Pending Chief of Production", "Send For Approval"


def execute():
	update_workflow()
	rename_saved_states()
	allow_reasons()


def update_workflow():
	for name in frappe.get_all(
		"Workflow", filters={"document_type": DOCTYPE}, pluck="name"
	):
		workflow = frappe.get_doc("Workflow", name)
		approvals = [
			row
			for row in workflow.transitions
			if row.action == "Approve" and not row.allow_self_approval
		]
		for row in approvals:
			row.allow_self_approval = 1
		rows = [(row, "state") for row in (*workflow.states, *workflow.transitions)]
		rows += [(row, "next_state") for row in workflow.transitions]
		rows = [(row, field) for row, field in rows if row.get(field) == OLD]
		for row, field in rows:
			row.set(field, NEW)
		if rows or approvals:
			workflow.flags.ignore_permissions = True
			workflow.save()


def rename_saved_states():
	for doctype, filters in (
		(DOCTYPE, {}),
		("Workflow Action", {"reference_doctype": DOCTYPE}),
	):
		frappe.db.set_value(
			doctype,
			{**filters, "workflow_state": OLD},
			"workflow_state",
			NEW,
			update_modified=False,
		)

	waiting = frappe.get_all(
		DOCTYPE, filters={"workflow_state": NEW, "docstatus": 0}, pluck="name"
	)
	if waiting:
		frappe.db.set_value(
			COUNT,
			{"daily_stock_reconciliation": ["in", waiting], "docstatus": 0},
			"stock_reconciliation_status",
			NEW,
			update_modified=False,
		)


def allow_reasons():
	if not frappe.db.exists("Custom DocPerm", {"parent": DOCTYPE}):
		return  # the permissions of the DocType apply, which have the level
	for role in REASON_ROLES:
		values = {"parent": DOCTYPE, "role": role, "permlevel": 1}
		if not frappe.db.exists("Custom DocPerm", values):
			frappe.get_doc(
				{
					"doctype": "Custom DocPerm",
					"parenttype": "DocType",
					"parentfield": "permissions",
					"read": 1,
					**values,
				}
			).insert(ignore_permissions=True)
	frappe.clear_cache(doctype=DOCTYPE)
