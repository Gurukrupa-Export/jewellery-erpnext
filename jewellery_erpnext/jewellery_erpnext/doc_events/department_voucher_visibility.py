"""Department-based read access to manufacturing vouchers.

A user whose ONLY read access to Department IR, Employee IR or Stock Entry comes from the
"Department Voucher Viewer" role sees a voucher when their own department took part in the
movement it records. Everyone else keeps exactly the access they have today.

Frappe permission hooks can only take access away (frappe/permissions.py
``has_controller_permissions``: "Controllers can only deny permission"), so Read is granted
by the viewer role (patch ``add_department_voucher_viewer_role``) and the hooks below narrow
it. The hooks never touch users who get read from any other role, so operators, managers and
the cancel lookups that run as them are unchanged.

The viewer's department comes from their Active Employee record for the voucher's company.
No Employee, two Active Employees in one company, or a blank department gives no access.

Rules (all on the saved voucher, never on the work order's moving current-operation pointer):

* Department IR Issue: ``current_department`` (sender) or ``next_department`` (receiver).
* Department IR Receive: ``current_department`` (receiver), or the sender taken from the
  linked Issue (``receive_against`` -> Issue ``current_department``). The editable
  ``previous_department`` is not trusted.
* Employee IR: ``department``.
* Stock Entry: header ``department`` or ``to_department``, or a ``department_ir`` /
  ``employee_ir`` link the viewer may see. Consolidated end-of-day entries
  (``custom_is_eod_sync_stock_entry``) are never shown to viewers: they carry no department
  and can hold hundreds of work orders.
"""

from collections import defaultdict

import frappe
from frappe.permissions import get_valid_perms

VIEWER_ROLE = "Department Voucher Viewer"
DOCTYPES = ("Department IR", "Employee IR", "Stock Entry")
EOD_FLAG = "custom_is_eod_sync_stock_entry"
DENY_ALL = "1=0"


# ---------------------------------------------------------------------------
# Who is restricted, and with which departments
# ---------------------------------------------------------------------------


def _cache():
	if not hasattr(frappe.local, "department_voucher_visibility"):
		frappe.local.department_voucher_visibility = {}
	return frappe.local.department_voucher_visibility


def is_viewer_only(doctype, user=None):
	"""True when ``user`` reads ``doctype`` only through the viewer role."""
	user = user or frappe.session.user
	if user == "Administrator":
		return False
	key = ("viewer_only", doctype, user)
	cache = _cache()
	if key not in cache:
		roles = frappe.get_roles(user)
		if VIEWER_ROLE not in roles:
			cache[key] = False
		else:
			other_roles = [r for r in roles if r != VIEWER_ROLE]
			cache[key] = not any(
				p.get("read") for p in get_valid_perms(doctype, roles=other_roles)
			)
	return cache[key]


def get_viewer_departments(user=None):
	"""``{company: department}`` from the user's Active Employee records.

	A company is left out when the user has more than one Active Employee in it, or the
	one Employee has no department, so an unclear link never grants access.
	"""
	user = user or frappe.session.user
	key = ("departments", user)
	cache = _cache()
	if key not in cache:
		employees = frappe.get_all(
			"Employee",
			filters={"user_id": user, "status": "Active"},
			fields=["company", "department"],
		)
		per_company = defaultdict(list)
		for emp in employees:
			per_company[emp.company].append(emp.department)
		cache[key] = {
			company: depts[0]
			for company, depts in per_company.items()
			if company and len(depts) == 1 and depts[0]
		}
	return cache[key]


# ---------------------------------------------------------------------------
# Document rules (form, API, print)
# ---------------------------------------------------------------------------


def _viewer_department(doc, user):
	return get_viewer_departments(user).get(doc.get("company"))


def department_ir_visible(doc, user):
	dept = _viewer_department(doc, user)
	if not dept:
		return False
	if doc.get("type") == "Issue":
		return dept in (doc.get("current_department"), doc.get("next_department"))
	if doc.get("current_department") == dept:
		return True
	if doc.get("receive_against"):
		sender = frappe.db.get_value(
			"Department IR", doc.get("receive_against"), "current_department"
		)
		return sender == dept
	return False


def employee_ir_visible(doc, user):
	dept = _viewer_department(doc, user)
	return bool(dept) and doc.get("department") == dept


def stock_entry_visible(doc, user):
	if doc.get(EOD_FLAG):
		return False
	dept = _viewer_department(doc, user)
	if not dept:
		return False
	if dept in (doc.get("department"), doc.get("to_department")):
		return True
	if doc.get("department_ir"):
		dir_doc = frappe.db.get_value(
			"Department IR",
			doc.get("department_ir"),
			[
				"company",
				"type",
				"current_department",
				"next_department",
				"receive_against",
			],
			as_dict=True,
		)
		if dir_doc and dir_doc.company == doc.get("company"):
			if department_ir_visible(dir_doc, user):
				return True
	if doc.get("employee_ir"):
		eir = frappe.db.get_value(
			"Employee IR",
			doc.get("employee_ir"),
			["company", "department"],
			as_dict=True,
		)
		if eir and eir.company == doc.get("company") and eir.department == dept:
			return True
	return False


RULES = {
	"Department IR": department_ir_visible,
	"Employee IR": employee_ir_visible,
	"Stock Entry": stock_entry_visible,
}


def has_permission(doc, ptype=None, user=None, debug=False):
	"""``has_permission`` hook for the three vouchers. Always returns a bool."""
	user = user or frappe.session.user
	if not is_viewer_only(doc.doctype, user):
		return True
	return bool(RULES[doc.doctype](doc, user))


# ---------------------------------------------------------------------------
# List conditions (list view, report view, get_list, link search)
# ---------------------------------------------------------------------------


def _or(parts):
	parts = [p for p in parts if p]
	return "(" + " OR ".join(parts) + ")" if parts else DENY_ALL


def _department_ir_condition(alias, company, dept):
	c, d = frappe.db.escape(company), frappe.db.escape(dept)
	return (
		f"({alias}.company = {c} AND ("
		f"({alias}.type = 'Issue' AND ({alias}.current_department = {d} OR {alias}.next_department = {d}))"
		f" OR ({alias}.type = 'Receive' AND ({alias}.current_department = {d}"
		f" OR {alias}.receive_against IN (SELECT iss.name FROM `tabDepartment IR` iss"
		f" WHERE iss.type = 'Issue' AND iss.current_department = {d})))))"
	)


def _employee_ir_condition(alias, company, dept):
	c, d = frappe.db.escape(company), frappe.db.escape(dept)
	return f"({alias}.company = {c} AND {alias}.department = {d})"


def _stock_entry_condition(company, dept):
	c, d = frappe.db.escape(company), frappe.db.escape(dept)
	se = "`tabStock Entry`"
	dir_rule = _department_ir_condition("vis_dir", company, dept)
	eir_rule = _employee_ir_condition("vis_eir", company, dept)
	eod = ""
	if frappe.get_meta("Stock Entry").has_field(EOD_FLAG):
		eod = f"IFNULL({se}.{EOD_FLAG}, 0) = 0 AND "
	return (
		f"({eod}{se}.company = {c} AND ("
		f"{se}.department = {d} OR {se}.to_department = {d}"
		f" OR {se}.department_ir IN (SELECT vis_dir.name FROM `tabDepartment IR` vis_dir WHERE {dir_rule})"
		f" OR {se}.employee_ir IN (SELECT vis_eir.name FROM `tabEmployee IR` vis_eir WHERE {eir_rule})))"
	)


def _conditions(doctype, user, build):
	user = user or frappe.session.user
	if not is_viewer_only(doctype, user):
		return ""
	return _or(
		build(company, dept) for company, dept in get_viewer_departments(user).items()
	)


def department_ir_query_conditions(user=None, doctype=None):
	return _conditions(
		"Department IR",
		user,
		lambda company, dept: _department_ir_condition(
			"`tabDepartment IR`", company, dept
		),
	)


def employee_ir_query_conditions(user=None, doctype=None):
	return _conditions(
		"Employee IR",
		user,
		lambda company, dept: _employee_ir_condition("`tabEmployee IR`", company, dept),
	)


def stock_entry_query_conditions(user=None, doctype=None):
	return _conditions("Stock Entry", user, _stock_entry_condition)
