# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""The reconciliation time of a Department: what it blocks, and when it is open. No database."""

import unittest
from datetime import time, timedelta
from types import SimpleNamespace as Doc
from unittest.mock import patch

import frappe

from jewellery_erpnext.jewellery_erpnext import stock_recon_window as window

WAREHOUSES = {
	"Polish RM": ("Polish", "Raw Material"),
	"Polish WO": ("Polish", "Manufacturing"),
	"Polish Transit": ("Polish", "Transit"),
	"Waxing RM": ("Waxing", "Raw Material"),
	"Supplier": (None, None),
}


def _entry(*moves, **values):
	rows = [Doc(s_warehouse=source, t_warehouse=target) for source, target in moves]
	return Doc(doctype="Stock Entry", items=rows, **values)


class TestWhatIsBlocked(unittest.TestCase):
	def crossed(self, doc):
		def get_all(doctype, filters, fields):
			return [
				frappe._dict(name=n, department=d, warehouse_type=t)
				for n, (d, t) in WAREHOUSES.items()
				if n in filters["name"][1]
			]

		with patch.object(frappe.db, "get_all", side_effect=get_all):
			return window._departments_crossed(doc)

	def test_work_inside_the_department_goes_on(self):
		for doc in (
			Doc(doctype="Employee IR", department="Polish"),
			_entry(("Polish RM", "Polish WO")),
			_entry(("Polish RM", None), (None, "Polish WO")),
			_entry(("Polish RM", None)),
			_entry(("Polish WO", "Supplier")),
			_entry(("Polish WO", "Waxing RM"), employee_ir="EIR-1"),
			Doc(
				doctype="MOP Log", from_warehouse="Polish RM", to_warehouse="Polish WO"
			),
			Doc(
				doctype="MOP Log",
				voucher_type="Employee IR",
				from_warehouse="Polish RM",
				to_warehouse="Waxing RM",
			),
			_entry(),
		):
			self.assertEqual(self.crossed(doc), set(), doc)

	def test_another_department_is_blocked_for_both(self):
		both = {"Polish", "Waxing"}
		for doc in (
			_entry(("Polish RM", "Waxing RM")),
			_entry(("Waxing RM", "Polish Transit")),
			_entry(("Polish RM", "Polish WO"), ("Waxing RM", "Polish RM")),
			_entry(("Polish RM", None), (None, "Waxing RM")),
			Doc(
				doctype="MOP Log", from_warehouse="Polish RM", to_warehouse="Waxing RM"
			),
			Doc(
				doctype="Department IR",
				current_department="Polish",
				next_department="Waxing",
			),
		):
			self.assertEqual(self.crossed(doc), both, doc)

	def test_a_consolidated_entry_of_two_departments_crosses_nothing(self):
		rows = (("Polish RM", "Polish WO"), ("Waxing RM", "Waxing RM"))
		self.assertEqual(self.crossed(_entry(*rows)), set())

	def test_receiving_from_the_own_transit_is_receiving(self):
		doc = _entry(("Polish Transit", "Polish RM"))
		self.assertEqual(self.crossed(doc), {"Polish"})

	def test_the_message_names_only_the_open_department(self):
		status = {"Polish": "open", "Waxing": "closed"}
		with (
			patch.object(window, "_enabled", return_value=True),
			patch.object(window, "_departments_crossed", return_value=set(status)),
			patch.object(window, "_department_window_status", side_effect=status.get),
			self.assertRaises(frappe.ValidationError) as caught,
		):
			window.validate_stock_movement_allowed(Doc())
		self.assertIn("Polish", str(caught.exception))
		self.assertNotIn("Waxing", str(caught.exception))


class TestWhenItIsOpen(unittest.TestCase):
	def status(self, start, end, now=time(3)):
		row = frappe._dict({window._FROM_FIELD: start, window._TO_FIELD: end})
		with patch.object(frappe.db, "get_value", return_value=row):
			return window._department_window_status("Polish", now)

	def test_no_time_is_no_restriction(self):
		zero = timedelta(0)
		for start, end in ((None, None), (zero, None), (None, zero), (zero, zero)):
			self.assertEqual(self.status(start, end), "no_window", (start, end))

	def test_midnight_is_a_time(self):
		until_six = timedelta(0), timedelta(hours=6)
		self.assertEqual(self.status(*until_six), "open")
		self.assertEqual(self.status(*until_six, now=time(7)), "closed")
		from_ten = timedelta(hours=22), timedelta(0)
		self.assertEqual(self.status(*from_ten, now=time(23)), "open")
		self.assertEqual(self.status(*from_ten), "closed")

	def test_a_daily_check_only_while_it_is_open(self):
		for enabled, status, refused in (
			(True, "closed", True),
			(True, "open", False),
			(True, "no_window", False),
			(False, "closed", False),
		):
			with (
				patch.object(window, "_enabled", return_value=enabled),
				patch.object(window, "_department_window_status", return_value=status),
			):
				if refused:
					self.assertRaises(
						frappe.ValidationError,
						window.validate_daily_check_within_window,
						"Polish",
					)
				else:
					window.validate_daily_check_within_window("Polish")
