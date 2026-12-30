"""Who sees which Daily and Physical Stock Reconciliations.

A user sees those of the department in their own active Employee record: in the list, in link fields,
in reports and when opening one. A System Manager and who approves in the Workflow of the Daily Stock
Reconciliation (the checks of every department) see all. One without a department is seen by who made it.

Frappe permission hooks can only take access away, so the role permissions stay as they are. Code that
reads with ``frappe.get_all`` or ``ignore_permissions`` is not affected.
"""

import frappe

from jewellery_erpnext.jewellery_erpnext.doctype.daily_stock_reconciliation.workflow_roles import (
	approver_roles,
)


def sees_all(user):
	if user == "Administrator":
		return True
	roles = set(frappe.get_roles(user))
	return "System Manager" in roles or bool(roles & approver_roles())


def department_of(user):
	return frappe.db.get_value(
		"Employee", {"user_id": user, "status": "Active"}, "department"
	)


def query_conditions(user=None, doctype=None):
	"""``permission_query_conditions`` hook of both documents."""
	user = user or frappe.session.user
	if sees_all(user):
		return ""
	table = f"`tab{doctype}`"
	conditions = [
		f"(ifnull({table}.department, '') = '' and {table}.owner = {frappe.db.escape(user)})"
	]
	if department := department_of(user):
		conditions.append(f"{table}.department = {frappe.db.escape(department)}")
	return f"({' or '.join(conditions)})"


def has_permission(doc, ptype=None, user=None, debug=False):
	"""``has_permission`` hook of both documents. The saved department decides, not the one a form
	sent. A document not saved yet is left to its own validation, which explains the refusal."""
	user = user or frappe.session.user
	if sees_all(user):
		return True
	saved = doc.get("name") and frappe.db.get_value(
		doc.doctype, doc.name, ["department", "owner"], as_dict=True
	)
	if not saved:
		return True
	if not saved.department:
		return saved.owner == user
	return saved.department == department_of(user)
