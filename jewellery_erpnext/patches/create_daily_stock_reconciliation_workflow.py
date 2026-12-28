"""Daily Stock Reconciliation workflow.

    Draft                       -- Submit            --> Submitted      within tolerance, all counted
    Draft                       -- Send For Approval --> Pending Department Head
    Pending Department Head     -- Approve           --> Pending Chief of Production
    Pending Department Head     -- Send Back         --> Draft
    Pending Chief of Production -- Approve           --> Submitted
    Pending Chief of Production -- Send Back         --> Draft
    Submitted                   -- Cancel            --> Cancelled

Nobody approves a check they raised or counted, and a Department Head approves only their own
department: that is checked by the document itself (DailyStockReconciliation.validate_approval),
which also refuses a submit above tolerance without both approvals. So the roles here can be changed
on the Workflow form, but a step cannot be skipped by it.

Created once: an existing workflow is left as it is configured.
"""

import frappe

DOCTYPE = "Daily Stock Reconciliation"
STORE, HEAD, CHIEF = "Stock Manager", "Department Head", "Chief of Production"

# (state, doc_status, allow_edit, style)
STATES = (
	("Draft", "0", STORE, "Primary"),
	("Pending Department Head", "0", HEAD, "Warning"),
	("Pending Chief of Production", "0", CHIEF, "Warning"),
	("Submitted", "1", STORE, "Success"),
	("Cancelled", "2", STORE, "Danger"),
)
# (state, action, next_state, allowed, allow_self_approval, condition)
TRANSITIONS = (
	("Draft", "Submit", "Submitted", STORE, 1, "not doc.approval_required"),
	(
		"Draft",
		"Send For Approval",
		"Pending Department Head",
		STORE,
		1,
		"doc.approval_required",
	),
	(
		"Pending Department Head",
		"Approve",
		"Pending Chief of Production",
		HEAD,
		0,
		None,
	),
	("Pending Department Head", "Send Back", "Draft", HEAD, 1, None),
	("Pending Chief of Production", "Approve", "Submitted", CHIEF, 0, None),
	("Pending Chief of Production", "Send Back", "Draft", CHIEF, 1, None),
	("Submitted", "Cancel", "Cancelled", STORE, 1, None),
)


def execute():
	for role in (HEAD, CHIEF):
		if not frappe.db.exists("Role", role):
			frappe.get_doc(
				{"doctype": "Role", "role_name": role, "desk_access": 1}
			).insert(ignore_permissions=True)
	for state, _doc_status, _allow_edit, style in STATES:
		if not frappe.db.exists("Workflow State", state):
			frappe.get_doc(
				{
					"doctype": "Workflow State",
					"workflow_state_name": state,
					"style": style,
				}
			).insert(ignore_permissions=True)
	for action in sorted({t[1] for t in TRANSITIONS}):
		if not frappe.db.exists("Workflow Action Master", action):
			frappe.get_doc(
				{"doctype": "Workflow Action Master", "workflow_action_name": action}
			).insert(ignore_permissions=True)

	if frappe.db.exists("Workflow", {"document_type": DOCTYPE}):
		return
	frappe.get_doc(
		{
			"doctype": "Workflow",
			"workflow_name": DOCTYPE,
			"document_type": DOCTYPE,
			"workflow_state_field": "workflow_state",
			"is_active": 1,
			"send_email_alert": 0,
			"states": [
				{"state": state, "doc_status": doc_status, "allow_edit": allow_edit}
				for state, doc_status, allow_edit, _style in STATES
			],
			"transitions": [
				{
					"state": state,
					"action": action,
					"next_state": next_state,
					"allowed": allowed,
					"allow_self_approval": self_approval,
					"condition": condition,
				}
				for state, action, next_state, allowed, self_approval, condition in TRANSITIONS
			],
		}
	).insert(ignore_permissions=True)
