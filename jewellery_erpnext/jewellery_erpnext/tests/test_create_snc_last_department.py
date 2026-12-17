# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""Create SNC runs only once every work order of the PMO is in the last department (Tagging).

DB-free: the Department Operation read, the Manufacturing Work Order list and the refinery
filter are stubbed; every other call goes to the real function unchanged.
"""

from contextlib import ExitStack
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from jewellery_erpnext.customer_subcontracting.sub_utils import snc

TAGGING = "Tagging - KGGK"


class _StopAfterCheck(Exception):
	"""Raised by the first step after the department check: create_snc got past it."""


def _mwo(**fields):
	values = {
		"doctype": "Manufacturing Work Order",
		"name": "MWO-0001",
		"manufacturing_order": "PMO-0001",
		"manufacturer": "KGGK",
		"department": TAGGING,
		"snc_done": 0,
	}
	values.update(fields)
	return frappe._dict(values)


def _wo(name, department, for_fg=0, docstatus=1, has_split_mwo=0):
	return {
		"name": name,
		"manufacturing_order": "PMO-0001",
		"department": department,
		"for_fg": for_fg,
		"docstatus": docstatus,
		"has_split_mwo": has_split_mwo,
		"is_refinery_mwo": 0,
	}


def _matches(row, filters):
	"""Plain ``=`` and ``["!=", value]`` filters, the two the department query uses."""
	for field, condition in filters.items():
		if isinstance(condition, list) and condition[0] == "!=":
			if row[field] == condition[1]:
				return False
		elif row[field] != condition:
			return False
	return True


class TestCreateSncLastDepartment(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def _run(self, call, last_department=TAGGING, not_there=(), work_orders=None):
		"""Run ``call`` with the last department and the list of MWOs outside it stubbed.

		With ``work_orders`` the list query is answered from those rows, applying its own
		filters, instead of returning ``not_there``."""
		self.get_all_calls = []
		real_get_value = frappe.db.get_value
		real_get_all = frappe.get_all

		def get_value(doctype, *args, **kwargs):
			if doctype == "Department Operation":
				return last_department
			return real_get_value(doctype, *args, **kwargs)

		def get_all(doctype, *args, **kwargs):
			if doctype == "Manufacturing Work Order":
				self.get_all_calls.append(kwargs)
				if work_orders is None:
					return list(not_there)
				return [
					row["name"]
					for row in work_orders
					if _matches(row, kwargs["filters"])
				]
			return real_get_all(doctype, *args, **kwargs)

		def exclude_refinery(filters):
			filters["is_refinery_mwo"] = 0
			return filters

		with ExitStack() as stack:
			for p in (
				patch.object(frappe.db, "get_value", side_effect=get_value),
				patch.object(frappe, "get_all", side_effect=get_all),
				patch.object(
					snc, "exclude_refinery_filter", side_effect=exclude_refinery
				),
			):
				stack.enter_context(p)
			return call()

	def _create_snc(self, mwo, **kwargs):
		with (
			patch.object(snc, "validate_button_visibility", return_value=True),
			patch.object(
				snc, "_get_original_material_transfer", side_effect=_StopAfterCheck
			) as after,
		):
			try:
				self._run(lambda: snc.create_snc(mwo), **kwargs)
			except _StopAfterCheck:
				return True
			finally:
				self.after_called = after.called
		return False

	def test_refused_while_a_work_order_is_outside_tagging(self):
		with self.assertRaises(frappe.ValidationError) as caught:
			self._create_snc(_mwo(), not_there=["MWO-0002", "MWO-0003"])
		message = str(caught.exception)
		self.assertIn("MWO-0002", message)
		self.assertIn("MWO-0003", message)
		self.assertIn(TAGGING, message)
		self.assertIn("PMO-0001", message)
		# Refused before anything is read or created.
		self.assertFalse(self.after_called)

	def test_the_clicked_work_order_itself_must_be_in_tagging(self):
		mwo = _mwo(department="Polishing - KGGK")
		with self.assertRaises(frappe.ValidationError) as caught:
			self._create_snc(mwo, not_there=[mwo.name])
		self.assertIn(mwo.name, str(caught.exception))
		self.assertFalse(self.after_called)

	def test_goes_on_when_every_work_order_is_in_tagging(self):
		self.assertTrue(self._create_snc(_mwo(), not_there=[]))

	def test_the_serial_number_work_order_in_serial_number_does_not_block(self):
		work_orders = [
			_wo("MWO-0001", TAGGING),
			_wo("MWO-0002", TAGGING),
			_wo("MWO-0003-FG", "Serial Number - KGGK", for_fg=1),
		]
		self.assertTrue(self._create_snc(_mwo(), work_orders=work_orders))

	def test_only_the_working_order_outside_tagging_is_listed(self):
		work_orders = [
			_wo("MWO-0001", TAGGING),
			_wo("MWO-0002", "Polishing - KGGK"),
			_wo("MWO-0003-FG", "Serial Number - KGGK", for_fg=1),
			_wo("MWO-0004", "Polishing - KGGK", docstatus=2),
			_wo("MWO-0005", "Polishing - KGGK", has_split_mwo=1),
		]
		with self.assertRaises(frappe.ValidationError) as caught:
			self._create_snc(_mwo(), work_orders=work_orders)
		message = str(caught.exception)
		self.assertIn("MWO-0002", message)
		for left_out in ("MWO-0003-FG", "MWO-0004", "MWO-0005"):
			self.assertNotIn(left_out, message)

	def test_no_last_department_set_is_refused(self):
		with self.assertRaises(frappe.ValidationError) as caught:
			self._create_snc(_mwo(), last_department=None)
		self.assertIn("last operation", str(caught.exception))
		self.assertFalse(self.after_called)

	def test_query_leaves_out_the_serial_number_work_order(self):
		# The filter of ManufacturingWorkOrder.validate_other_work_orders (this PMO, not
		# cancelled, not split, outside the last department, refinery left out), plus
		# for_fg = 0: the serial-number work order stays in Serial Number, never in Tagging.
		last, pending = self._run(
			lambda: snc._mwos_not_in_last_department(_mwo()), not_there=["MWO-0002"]
		)
		self.assertEqual((last, pending), (TAGGING, ["MWO-0002"]))
		filters = self.get_all_calls[0]["filters"]
		self.assertEqual(
			filters,
			{
				"manufacturing_order": "PMO-0001",
				"docstatus": ["!=", 2],
				"department": ["!=", TAGGING],
				"has_split_mwo": 0,
				"for_fg": 0,
				"is_refinery_mwo": 0,
			},
		)
		self.assertEqual(self.get_all_calls[0]["pluck"], "name")

	def test_last_department_is_read_for_the_work_orders_manufacturer(self):
		with patch.object(frappe.db, "get_value", return_value=TAGGING) as get_value:
			with patch.object(frappe, "get_all", return_value=[]):
				with patch.object(
					snc, "exclude_refinery_filter", side_effect=lambda f: f
				):
					snc._mwos_not_in_last_department(_mwo(manufacturer="GEPL"))
		get_value.assert_called_once_with(
			"Department Operation",
			{"is_last_operation": 1, "manufacturer": "GEPL"},
			"department",
		)

	def test_an_already_settled_work_order_is_refused_first(self):
		# The duplicate-settlement message wins over the department one.
		with self.assertRaises(frappe.ValidationError) as caught:
			self._create_snc(_mwo(snc_done=1), not_there=["MWO-0002"])
		self.assertIn("Create SNC cannot be run twice", str(caught.exception))
