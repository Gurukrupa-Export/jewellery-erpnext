"""
Permission guards on module-level whitelisted endpoints.

Frappe checks permissions for controller methods but not for module-level
``@frappe.whitelist()`` functions or custom link queries. Every such endpoint in this app
calls a ``jewellery_erpnext.permissions`` helper first, using the doctype's own role
permissions. These tests cover the helpers.

Run with:
  bench --site <site> run-tests --module jewellery_erpnext.jewellery_erpnext.tests.test_whitelist_permissions
"""

import frappe
from frappe.tests import IntegrationTestCase

from jewellery_erpnext.permissions import (
	require_doc_perm,
	require_docs_perm,
	require_doctype_perm,
)

NO_ROLE_USER = "wl-perm-norole@example.com"
ROLE_USER = "wl-perm-itemreader@example.com"


def _ensure_user(email, roles=()):
	if not frappe.db.exists("User", email):
		frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": email.split("@")[0],
				"send_welcome_email": 0,
			}
		).insert(ignore_permissions=True)
	user = frappe.get_doc("User", email)
	user.set("roles", [])
	for role in roles:
		user.append("roles", {"role": role})
	user.save(ignore_permissions=True)
	return email


class TestPermissionHelpers(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		_ensure_user(NO_ROLE_USER)
		_ensure_user(ROLE_USER, roles=("Stock User",))

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_unknown_ptype_is_rejected(self):
		with self.assertRaises(ValueError):
			require_doctype_perm("Item", "rd")
		with self.assertRaises(ValueError):
			require_doc_perm("Item", "x", "rd")

	def test_administrator_passes(self):
		require_doctype_perm("Item", "read")
		require_doctype_perm("Item", "select")

	def test_no_role_user_is_refused_at_doctype_level(self):
		frappe.set_user(NO_ROLE_USER)
		with self.assertRaises(frappe.PermissionError):
			require_doctype_perm("Item", "read")

	def test_missing_doc_is_refused_not_reported_missing(self):
		# a user without access to the doctype must not learn whether a name exists
		frappe.set_user(NO_ROLE_USER)
		with self.assertRaises(frappe.PermissionError):
			require_doc_perm("Item", "__wl_perm_missing_item__")

	def test_empty_name_falls_back_to_doctype_check(self):
		frappe.set_user(NO_ROLE_USER)
		with self.assertRaises(frappe.PermissionError):
			require_doc_perm("Item", None)
		frappe.set_user(ROLE_USER)
		require_doc_perm("Item", None)

	def test_role_with_doctype_permission_passes(self):
		frappe.set_user(ROLE_USER)
		require_doctype_perm("Item", "read")
		with self.assertRaises(frappe.PermissionError):
			require_doctype_perm("Item", "delete")

	def test_docs_perm_accepts_list_json_and_single_name(self):
		frappe.set_user(NO_ROLE_USER)
		for names in (["a", "b"], '["a", "b"]', "a"):
			with self.assertRaises(frappe.PermissionError):
				require_docs_perm("Item", names)
		frappe.set_user(ROLE_USER)
		require_docs_perm("Item", [])
		require_docs_perm("Item", "[]")
