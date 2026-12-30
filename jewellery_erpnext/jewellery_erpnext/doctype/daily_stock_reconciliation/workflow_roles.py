# Copyright (c) 2026, Nirali and contributors
# For license information, please see license.txt

"""Who does what in a Daily Stock Reconciliation comes from its Workflow, never from a role named in code.

The user sets the roles on the Workflow form. The roles that take a waiting check forward (Approve) are
the approvers: they are notified, and see the reasons and the checks of every department. Saving the
Workflow gives each of its roles the rights its steps need (``sync_rights``), on the check and on the
Physical Stock Reconciliation it is counted with; a step taken away from a role takes its rights on the
check away.

Automatic roles ("All", "Desk User") may be used on a step but get nothing here: everybody has them.
"""

import frappe
from frappe import _
from frappe.model.workflow import get_workflow_name
from frappe.permissions import AUTOMATIC_ROLES, setup_custom_perms
from frappe.utils import cint

DAILY = "Daily Stock Reconciliation"
COUNT = "Physical Stock Reconciliation"
DRAFT = "Draft"  # the only state in which a check can be changed
ADMIN = "System Manager"  # sets the Workflow up, and never loses a right by it

OPEN = {"read", "report", "print", "export"}
MAKE = {"read", "write", "create", "amend"}
# Frappe accepts Cancel only together with Submit, and both only with Write.
RIGHTS_TO_REACH = {
	0: {"write"},
	1: {"write", "submit"},
	2: {"write", "submit", "cancel"},
}
REASONS_LEVEL = 1


def approver_roles(state=None):
	"""The roles that take a check waiting for approval forward; with ``state``, those waiting there."""
	name = get_workflow_name(DAILY)
	if not name:
		return set()
	return approvers_in(frappe.get_cached_doc("Workflow", name), state)


def approvers_in(workflow, state=None):
	drafts = {row.state for row in workflow.states if not cint(row.doc_status)}
	return {
		row.allowed
		for row in workflow.transitions
		if row.state in drafts - {DRAFT}
		and row.next_state != DRAFT  # sending it back is not approving
		and state in (None, row.state)
	} - {None, "", *AUTOMATIC_ROLES}


def rights_needed(workflow):
	"""``{(role, doctype, permission level): {rights}}`` for the steps of ``workflow``."""
	needed = {}

	def need(role, rights, doctype=DAILY, level=0):
		if role and role not in AUTOMATIC_ROLES:
			needed.setdefault((role, doctype, level), set()).update(rights)

	doc_status = {row.state: cint(row.doc_status) for row in workflow.states}
	makers = {row.allow_edit for row in workflow.states if row.state == DRAFT}
	for row in workflow.transitions:
		need(row.allowed, OPEN | RIGHTS_TO_REACH[doc_status[row.next_state]])
		if row.state == DRAFT:
			makers.add(row.allowed)
	for role in makers:
		need(role, OPEN | MAKE)
		need(role, MAKE, COUNT)
	for role in approvers_in(workflow):
		need(role, {"read"}, level=REASONS_LEVEL)
		need(role, {"read"}, COUNT)
	return needed


def on_workflow_update(workflow, method=None):
	"""``on_update`` hook of Workflow."""
	if workflow.document_type == DAILY and cint(workflow.is_active):
		sync_rights(workflow, workflow.get_doc_before_save())


def sync_rights(workflow, before=None):
	"""Give the roles what their steps need. What only the steps of ``before`` needed is taken away from
	the check. Every other right, and all rights on the count (a Stock Reconciliation uses it too), stay."""
	needed = rights_needed(workflow)
	given, taken = set(), set()
	for (role, doctype, level), rights in needed.items():
		if set_rights(doctype, role, level, give=rights):
			given.add(role)
	for (role, doctype, level), rights in (
		rights_needed(before) if before else {}
	).items():
		if role == ADMIN or doctype != DAILY:
			continue
		lost = rights - needed.get((role, doctype, level), set())
		if lost and set_rights(doctype, role, level, take=lost):
			taken.add(role)
	if frappe.flags.in_migrate or frappe.flags.in_patch:
		return
	for roles, message in (
		(given, _("Rights on Daily Stock Reconciliation given to: {0}")),
		(taken, _("Rights on Daily Stock Reconciliation taken from: {0}")),
	):
		if roles:
			frappe.msgprint(message.format(", ".join(sorted(roles))), alert=True)


def set_rights(doctype, role, level=0, give=(), take=()):
	"""Change one row of Role Permissions Manager; True when something changed. Without Read the row has
	no use, so it goes. The permissions of the DocType are copied there only when they are not enough."""
	key = {"parent": doctype, "role": role, "permlevel": level, "if_owner": 0}
	table = (
		"Custom DocPerm"
		if frappe.db.exists("Custom DocPerm", {"parent": doctype})
		else "DocPerm"
	)
	row = frappe.db.get_value(table, key, "*", as_dict=True) or {}
	changes = {
		**{right: 1 for right in give if not cint(row.get(right))},
		**{right: 0 for right in take if cint(row.get(right))},
	}
	if not changes:
		return False
	setup_custom_perms(doctype)
	name = frappe.db.get_value("Custom DocPerm", key)
	if name and "read" in take:
		frappe.delete_doc("Custom DocPerm", name, ignore_permissions=True, force=True)
	else:
		if name:
			permission = frappe.get_doc("Custom DocPerm", name)
		else:
			permission = frappe.new_doc("Custom DocPerm")
			permission.update(
				{
					**key,
					"parenttype": "DocType",
					"parentfield": "permissions",
					"read": 0,
					"export": 0,  # Frappe ticks these two on a new row
				}
			)
		permission.update(changes)
		permission.save(ignore_permissions=True)
	frappe.clear_cache(doctype=doctype)
	return True
