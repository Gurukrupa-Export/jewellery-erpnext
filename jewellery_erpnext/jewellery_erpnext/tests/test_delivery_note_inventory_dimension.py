# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""Delivery Note rows take their lane from the Sales Type.

Mocked/pure-logic style (see test_delivery_note_einvoice.py): ``setUpClass`` is a no-op,
fake docs are frappe._dict, and the meta is patched.

Outright -> Regular Stock with no customer, Outwork -> Customer Goods with the Delivery
Note's customer, any other Sales Type untouched, and a user's edit is overwritten.
"""

from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase

from jewellery_erpnext.jewellery_erpnext.doc_events import delivery_note as dn_module

FIELDS = {"inventory_type", "customer", "to_inventory_type", "to_customer"}


def _row(**kwargs):
	row = frappe._dict(doctype="Delivery Note Item", inventory_type=None, customer=None)
	row.update(kwargs)
	row.set = lambda key, value: row.__setitem__(key, value)
	return row


def _dn(sales_type, rows, **kwargs):
	doc = frappe._dict(
		docstatus=0,
		sales_type=sales_type,
		customer="GJCU0009",
		items=rows,
		is_internal_customer=0,
	)
	doc.update(kwargs)
	return doc


def _run(doc):
	meta = MagicMock()
	meta.has_field.side_effect = lambda field: field in FIELDS
	with patch.object(dn_module.frappe, "get_meta", return_value=meta):
		dn_module.set_row_inventory_dimension(doc)


class TestSetRowInventoryDimension(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def test_outright_is_regular_stock_without_customer(self):
		row = _row(inventory_type="Customer Goods", customer="GJCU0009")
		_run(_dn("Outright", [row]))
		self.assertEqual(row.inventory_type, "Regular Stock")
		self.assertIsNone(row.customer)

	def test_outwork_is_customer_goods_with_the_note_customer(self):
		row = _row(inventory_type="Regular Stock")
		_run(_dn("Outwork", [row]))
		self.assertEqual(row.inventory_type, "Customer Goods")
		self.assertEqual(row.customer, "GJCU0009")

	def test_every_row_is_set(self):
		rows = [_row(), _row(inventory_type="Regular Stock")]
		_run(_dn("Outwork", rows))
		self.assertEqual([r.inventory_type for r in rows], ["Customer Goods"] * 2)
		self.assertEqual([r.customer for r in rows], ["GJCU0009"] * 2)

	def test_other_sales_type_is_left_alone(self):
		row = _row(inventory_type="Customer Goods", customer="X")
		_run(_dn("Hybrid", [row]))
		self.assertEqual((row.inventory_type, row.customer), ("Customer Goods", "X"))

	def test_no_sales_type_is_left_alone(self):
		row = _row(inventory_type="Regular Stock")
		_run(_dn(None, [row]))
		self.assertEqual(row.inventory_type, "Regular Stock")

	def test_cancelled_document_is_not_touched(self):
		row = _row(inventory_type="Regular Stock")
		_run(_dn("Outwork", [row], docstatus=2))
		self.assertEqual(row.inventory_type, "Regular Stock")

	def test_internal_transfer_target_lane_follows(self):
		row = _row(target_warehouse="Stores - X")
		_run(_dn("Outwork", [row], is_internal_customer=1))
		self.assertEqual(row.to_inventory_type, "Customer Goods")
		self.assertEqual(row.to_customer, "GJCU0009")

	def test_no_target_lane_without_internal_customer(self):
		row = _row(target_warehouse="Stores - X")
		_run(_dn("Outwork", [row]))
		self.assertNotIn("to_inventory_type", row)
