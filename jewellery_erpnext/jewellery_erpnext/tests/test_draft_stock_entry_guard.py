# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""A draft Stock Entry stops an Employee IR / Department IR on its operation, on save and on
submit. The other direction is test_stock_entry.TestValidateIr."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from jewellery_erpnext.jewellery_erpnext.doc_events import (
	draft_stock_entry_guard as guard,
)
from jewellery_erpnext.jewellery_erpnext.doctype.department_ir import department_ir
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir import employee_ir

DRAFT = {
	"name": "MAT-STE-1",
	"stock_entry_type": "Material Transfer (WORK ORDER)",
	"manufacturing_operation": "MOP-1",
	"manufacturing_work_order": "MWO-1",
	"owner": "maker@example.com",
	"creation": None,
}


class TestDraftStockEntryStopsAnIR(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def _doc(self, doctype, docstatus):
		table = {
			"Employee IR": "employee_ir_operations",
			"Department IR": "department_ir_operation",
		}[doctype]
		doc = frappe.new_doc(doctype)
		doc.docstatus = docstatus
		doc.append(table, {"manufacturing_operation": "MOP-1"})
		doc.append(table, {"manufacturing_operation": None})
		return doc

	def test_both_irs_are_refused_on_save_and_on_submit(self):
		for doctype in ("Employee IR", "Department IR"):
			for docstatus in (0, 1):
				with (
					self.subTest(doctype=doctype, docstatus=docstatus),
					patch.object(
						guard,
						"outstanding_stock_entry_drafts",
						side_effect=lambda mops: [frappe._dict(DRAFT)]
						if "MOP-1" in list(mops)
						else [],
					),
					self.assertRaises(frappe.ValidationError) as ctx,
				):
					self._doc(doctype, docstatus).before_validate()
				for text in ("MAT-STE-1", "MOP-1", "MWO-1", "maker@example.com"):
					self.assertIn(text, str(ctx.exception))

	def test_a_submit_with_no_draft_goes_on(self):
		with (
			patch.object(guard, "outstanding_stock_entry_drafts", return_value=[]),
			patch.object(department_ir, "validate_mwo"),
			patch.object(employee_ir, "validate_duplication_and_gr_wt"),
		):
			for doctype in ("Employee IR", "Department IR"):
				self._doc(doctype, 1).before_validate()

	def _read(self, mops, has_eod_field=True):
		with (
			patch.object(guard.frappe.db, "has_column", return_value=has_eod_field),
			patch.object(guard.frappe.db, "sql", return_value=[]) as sql,
		):
			guard.outstanding_stock_entry_drafts(mops)
		return sql

	def test_the_read_takes_drafts_only_and_leaves_eod_entries_out(self):
		sql = self._read(["MOP-2", None, "MOP-1", "MOP-2"])
		query, values = sql.call_args[0]
		self.assertEqual(values, {"mops": ["MOP-1", "MOP-2"]})
		self.assertIn("docstatus = 0", query)
		self.assertIn("IFNULL(custom_eod_sync_source, '') = ''", query)

	def test_a_site_without_the_eod_field_and_an_empty_document(self):
		query, _values = self._read(["MOP-1"], has_eod_field=False).call_args[0]
		self.assertNotIn("custom_eod_sync_source", query)
		self._read([None, ""]).assert_not_called()
