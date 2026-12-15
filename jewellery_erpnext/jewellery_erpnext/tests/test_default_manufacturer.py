# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""The Manufacturer fallback on Employee IR / Department IR drafts (customization/utils/default_manufacturer).

DB-free: the user default and the Manufacturer reads are stubbed by key, and every other call goes
to the real function unchanged.
"""

from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase

from jewellery_erpnext.jewellery_erpnext.customization.utils import (
	default_manufacturer as dm,
)
from jewellery_erpnext.jewellery_erpnext.doctype.department_ir import department_ir
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir import employee_ir


class _Doc(SimpleNamespace):
	def get(self, key, default=None):
		return getattr(self, key, default)


class TestDefaultManufacturer(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def _resolve(self, doc, user_default=None, manufacturers=("Labh",)):
		real_exists = frappe.db.exists
		real_get_all = frappe.get_all

		def exists(doctype, *args, **kwargs):
			if doctype == dm.MANUFACTURER:
				return args[0] in manufacturers
			return real_exists(doctype, *args, **kwargs)

		def get_all(doctype, *args, **kwargs):
			if doctype == dm.MANUFACTURER:
				return list(manufacturers)[: kwargs.get("limit") or None]
			return real_get_all(doctype, *args, **kwargs)

		with (
			patch.object(
				frappe.defaults, "get_user_default", return_value=user_default
			),
			patch.object(frappe.db, "exists", side_effect=exists),
			patch.object(frappe, "get_all", side_effect=get_all),
		):
			dm.set_default_manufacturer(doc)
		return doc.manufacturer

	def test_the_users_default_manufacturer_is_used(self):
		doc = _Doc(manufacturer=None, docstatus=0)
		self.assertEqual(
			self._resolve(doc, user_default="Shubh", manufacturers=("Labh", "Shubh")),
			"Shubh",
		)

	def test_the_only_manufacturer_is_used_without_a_user_default(self):
		self.assertEqual(self._resolve(_Doc(manufacturer="", docstatus=0)), "Labh")

	def test_a_user_default_that_no_longer_exists_falls_back_to_the_only_one(self):
		doc = _Doc(manufacturer=None, docstatus=0)
		self.assertEqual(self._resolve(doc, user_default="Gone"), "Labh")

	def test_nothing_is_guessed_between_two_manufacturers(self):
		doc = _Doc(manufacturer=None, docstatus=0)
		self.assertIsNone(self._resolve(doc, manufacturers=("Labh", "Shubh")))

	def test_a_value_already_set_is_kept(self):
		doc = _Doc(manufacturer="Shubh", docstatus=0)
		self.assertEqual(self._resolve(doc, user_default="Labh"), "Shubh")

	def test_a_submitted_document_is_left_alone(self):
		doc = _Doc(manufacturer=None, docstatus=1)
		self.assertIsNone(self._resolve(doc))


class TestDefaultManufacturerForTheForm(IntegrationTestCase):
	"""The form asks the server for the same fallback: its mandatory check runs before any save."""

	@classmethod
	def setUpClass(cls):
		pass

	def test_the_form_gets_the_servers_fallback(self):
		with patch.object(
			dm, "resolve_default_manufacturer", return_value="Labh"
		) as resolve:
			self.assertEqual(dm.get_default_manufacturer(), "Labh")
		resolve.assert_called_once_with()

	def test_the_form_gets_nothing_when_the_server_would_not_guess(self):
		with patch.object(dm, "resolve_default_manufacturer", return_value=None):
			self.assertIsNone(dm.get_default_manufacturer())

	def test_it_is_callable_from_the_form(self):
		self.assertIn(
			dm.get_default_manufacturer,
			frappe.whitelisted,
			"get_default_manufacturer is not whitelisted",
		)


class TestDefaultManufacturerWiring(IntegrationTestCase):
	"""Both doctypes fill it in before_insert -- before Frappe names them from it."""

	@classmethod
	def setUpClass(cls):
		pass

	def _before_insert(self, module, controller):
		doc = _Doc(manufacturer=None, docstatus=0)
		with ExitStack() as stack:
			# Whatever else before_insert runs on this branch (the work-order guard, the
			# Receive pre-locks) needs a real document; only the call order matters here.
			for name in ("current_operation_guard", "prelock_receive_submit"):
				if hasattr(module, name):
					stack.enter_context(patch.object(module, name, MagicMock()))
			fill = stack.enter_context(patch.object(module, "set_default_manufacturer"))
			controller.before_insert(doc)
		fill.assert_called_once_with(doc)

	def test_employee_ir_fills_it_before_insert(self):
		self._before_insert(employee_ir, employee_ir.EmployeeIR)

	def test_department_ir_fills_it_before_insert(self):
		self._before_insert(department_ir, department_ir.DepartmentIR)
