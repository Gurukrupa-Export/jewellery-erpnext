# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""Department Voucher Viewer: read access narrowed to the viewer's own department.

Runs the real Frappe permission chain (role Custom DocPerm -> has_permission hook ->
permission_query_conditions) for the list (``frappe.get_list``) and for single documents
(``frappe.has_permission``), on vouchers written with ``db_insert`` so no stock is posted.

Example: Casting -> Filing -> Polishing.
"""

import frappe
from frappe.tests import IntegrationTestCase

from jewellery_erpnext.jewellery_erpnext.doc_events import (
	department_voucher_visibility as vis,
)
from jewellery_erpnext.jewellery_erpnext.doctype.department_ir.department_ir import (
	department_receive_query,
)
from jewellery_erpnext.patches import add_department_voucher_viewer_role

CO = "_DVV Co A"
CO_B = "_DVV Co B"
CASTING, FILING, POLISHING, OTHER = (
	"_DVV Casting",
	"_DVV Filing",
	"_DVV Polishing",
	"_DVV Other",
)
PREFIX = "_DVV-"


def _user(key, roles):
	email = f"dvv-{key}@example.com"
	if not frappe.db.exists("User", email):
		frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": key,
				"send_welcome_email": 0,
				"roles": [{"role": r} for r in roles],
			}
		).insert(ignore_permissions=True)
	return email


def _employee(key, user, company, department, status="Active"):
	doc = frappe.new_doc("Employee")
	doc.update(
		{
			"name": f"{PREFIX}EMP-{key}",
			"first_name": key,
			"user_id": user,
			"company": company,
			"department": department,
			"status": status,
		}
	)
	doc.db_insert()


def _insert(doctype, name, **values):
	doc = frappe.new_doc(doctype)
	doc.update({"name": PREFIX + name, "docstatus": 1, **values})
	doc.db_insert()
	return doc.name


class TestDepartmentVoucherVisibility(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		add_department_voucher_viewer_role.execute()
		for dt in vis.DOCTYPES:
			frappe.clear_cache(doctype=dt)

		viewer = [vis.VIEWER_ROLE]
		cls.casting = _user("casting", viewer)
		cls.filing = _user("filing", viewer)
		cls.polishing = _user("polishing", viewer)
		cls.other = _user("other", viewer)
		cls.no_employee = _user("noemp", viewer)
		cls.two_employees = _user("twoemp", viewer)
		cls.left = _user("left", viewer)
		cls.operator = _user("operator", viewer + ["System Manager", "Stock User"])

		_employee("casting", cls.casting, CO, CASTING)
		_employee("filing", cls.filing, CO, FILING)
		_employee("polishing", cls.polishing, CO, POLISHING)
		_employee("other", cls.other, CO, OTHER)
		_employee("two1", cls.two_employees, CO, FILING)
		_employee("two2", cls.two_employees, CO, POLISHING)
		_employee("left", cls.left, CO, FILING, status="Left")

		# The five vouchers of the example.
		cls.issue_cf = _insert(
			"Department IR",
			"ISS-CF",
			type="Issue",
			company=CO,
			current_department=CASTING,
			next_department=FILING,
		)
		# previous_department is editable: a wrong value must not change who can see it.
		cls.receive_cf = _insert(
			"Department IR",
			"REC-CF",
			type="Receive",
			company=CO,
			current_department=FILING,
			previous_department=POLISHING,
			receive_against=cls.issue_cf,
		)
		cls.eir_filing = _insert("Employee IR", "EIR-F", company=CO, department=FILING)
		cls.issue_fp = _insert(
			"Department IR",
			"ISS-FP",
			type="Issue",
			company=CO,
			current_department=FILING,
			next_department=POLISHING,
		)
		cls.se_fp = _insert(
			"Stock Entry",
			"SE-FP",
			company=CO,
			department=FILING,
			to_department=POLISHING,
		)

		# Generated entries: department only through the IR link, or none at all.
		cls.se_from_dir = _insert(
			"Stock Entry", "SE-DIR", company=CO, department_ir=cls.issue_fp
		)
		cls.se_from_eir = _insert(
			"Stock Entry", "SE-EIR", company=CO, employee_ir=cls.eir_filing
		)
		cls.se_blank = _insert("Stock Entry", "SE-BLANK", company=CO)
		cls.se_other_company = _insert(
			"Stock Entry",
			"SE-COB",
			company=CO_B,
			department=FILING,
			to_department=POLISHING,
		)
		cls.has_eod_flag = frappe.get_meta("Stock Entry").has_field(vis.EOD_FLAG)
		if cls.has_eod_flag:
			cls.se_eod = _insert(
				"Stock Entry",
				"SE-EOD",
				company=CO,
				department=FILING,
				to_department=POLISHING,
				**{vis.EOD_FLAG: 1},
			)

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		for dt in vis.DOCTYPES:
			frappe.clear_cache(doctype=dt)
		super().tearDownClass()

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.local.department_voucher_visibility = {}

	# ------------------------------------------------------------------ helpers

	def _sees(self, user, doctype, name):
		"""(list, single document) visibility for ``user``."""
		frappe.set_user(user)
		frappe.local.department_voucher_visibility = {}
		in_list = bool(frappe.get_list(doctype, filters={"name": name}, pluck="name"))
		as_doc = frappe.has_permission(doctype, "read", doc=name, user=user)
		frappe.set_user("Administrator")
		return in_list, bool(as_doc)

	def _assert_visible(self, user, doctype, name, expected):
		in_list, as_doc = self._sees(user, doctype, name)
		self.assertEqual(
			(in_list, as_doc),
			(expected, expected),
			f"{user} on {doctype} {name}: list={in_list} doc={as_doc}, expected {expected}",
		)

	# ------------------------------------------------------------------ the 15 cells

	def test_example_matrix(self):
		rows = [
			("Department IR", self.issue_cf, (True, True, False)),
			("Department IR", self.receive_cf, (True, True, False)),
			("Employee IR", self.eir_filing, (False, True, False)),
			("Department IR", self.issue_fp, (False, True, True)),
			("Stock Entry", self.se_fp, (False, True, True)),
		]
		for doctype, name, expected in rows:
			for user, want in zip(
				(self.casting, self.filing, self.polishing), expected
			):
				with self.subTest(doctype=doctype, name=name, user=user):
					self._assert_visible(user, doctype, name, want)

	# ------------------------------------------------------------------ who gets nothing

	def test_unrelated_department_sees_nothing(self):
		for doctype, name in (
			("Department IR", self.issue_cf),
			("Department IR", self.receive_cf),
			("Employee IR", self.eir_filing),
			("Stock Entry", self.se_fp),
		):
			with self.subTest(name=name):
				self._assert_visible(self.other, doctype, name, False)

	def test_unclear_employee_link_sees_nothing(self):
		for user in (self.no_employee, self.two_employees, self.left):
			with self.subTest(user=user):
				self._assert_visible(user, "Department IR", self.issue_fp, False)
				self._assert_visible(user, "Stock Entry", self.se_fp, False)

	def test_other_company_entry_hidden(self):
		self._assert_visible(self.filing, "Stock Entry", self.se_other_company, False)

	def test_receive_ignores_edited_previous_department(self):
		# previous_department says Polishing; the linked Issue says Casting sent it.
		self._assert_visible(self.polishing, "Department IR", self.receive_cf, False)
		self._assert_visible(self.casting, "Department IR", self.receive_cf, True)

	# ------------------------------------------------------------------ stock entries

	def test_generated_entries_follow_their_ir_link(self):
		self._assert_visible(self.filing, "Stock Entry", self.se_from_dir, True)
		self._assert_visible(self.polishing, "Stock Entry", self.se_from_dir, True)
		self._assert_visible(self.casting, "Stock Entry", self.se_from_dir, False)
		self._assert_visible(self.filing, "Stock Entry", self.se_from_eir, True)
		self._assert_visible(self.polishing, "Stock Entry", self.se_from_eir, False)

	def test_entry_without_department_hidden(self):
		for user in (self.casting, self.filing, self.polishing):
			with self.subTest(user=user):
				self._assert_visible(user, "Stock Entry", self.se_blank, False)

	def test_end_of_day_entry_hidden(self):
		if not self.has_eod_flag:
			self.skipTest(f"{vis.EOD_FLAG} is not on this site")
		for user in (self.filing, self.polishing):
			with self.subTest(user=user):
				self._assert_visible(user, "Stock Entry", self.se_eod, False)

	# ------------------------------------------------------------------ others unchanged

	def test_operator_with_another_role_is_not_narrowed(self):
		for doctype, name in (
			("Department IR", self.issue_cf),
			("Employee IR", self.eir_filing),
			("Stock Entry", self.se_blank),
			("Stock Entry", self.se_other_company),
		):
			with self.subTest(name=name):
				self._assert_visible(self.operator, doctype, name, True)
		self.assertEqual(vis.stock_entry_query_conditions(self.operator), "")

	def test_viewer_is_read_only(self):
		frappe.set_user(self.filing)
		for ptype in ("write", "create", "submit", "cancel", "delete", "share"):
			with self.subTest(ptype=ptype):
				self.assertFalse(
					frappe.has_permission("Department IR", ptype, doc=self.issue_fp)
				)

	def test_hook_returns_bool(self):
		doc = frappe.get_doc("Department IR", self.issue_fp)
		for user in (self.filing, self.other, self.operator):
			frappe.local.department_voucher_visibility = {}
			self.assertIsInstance(vis.has_permission(doc, None, user), bool)

	# ------------------------------------------------------------------ open queries

	def test_receive_picker_empty_for_viewer(self):
		frappe.set_user(self.filing)
		self.assertEqual(
			department_receive_query("Department IR", "", "name", 0, 20, {}), []
		)
