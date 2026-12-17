"""Create the Department Voucher Viewer role with Read on the three manufacturing vouchers.

``frappe.permissions.add_permission`` first copies a DocType's standard permissions into
Custom DocPerm when it has none, so every existing role keeps its rights. The role gets Read
only: no write, create, submit, cancel, print, email, export, report or share.
The has_permission and permission_query_conditions hooks then narrow that Read to the
viewer's own department (doc_events/department_voucher_visibility.py).
"""

import frappe
from frappe.permissions import add_permission

from jewellery_erpnext.jewellery_erpnext.doc_events.department_voucher_visibility import (
	DOCTYPES,
	VIEWER_ROLE,
)


def execute():
	if not frappe.db.exists("Role", VIEWER_ROLE):
		frappe.get_doc(
			{"doctype": "Role", "role_name": VIEWER_ROLE, "desk_access": 1}
		).insert(ignore_permissions=True)

	for doctype in DOCTYPES:
		if not frappe.db.exists(
			"Custom DocPerm", {"parent": doctype, "role": VIEWER_ROLE, "permlevel": 0}
		):
			add_permission(doctype, VIEWER_ROLE, 0, "read")
