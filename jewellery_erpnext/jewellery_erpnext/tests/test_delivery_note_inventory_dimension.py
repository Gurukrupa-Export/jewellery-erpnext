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
		_run(_dn("Material", [row]))
		self.assertEqual((row.inventory_type, row.customer), ("Customer Goods", "X"))

	def test_hybrid_piece_is_regular_stock_without_a_customer(self):
		row = _row(
			item_code="MA04705-001",
			inventory_type="Customer Goods",
			customer="GJCU0009",
		)
		_run(_dn("Hybrid", [row]))
		self.assertEqual(row.inventory_type, "Regular Stock")
		self.assertIsNone(row.customer)

	def test_hybrid_subcontracting_charges_is_customer_goods_with_the_note_customer(
		self,
	):
		row = _row(item_code="Subcontracting Charges", inventory_type="Regular Stock")
		_run(_dn("Hybrid", [row]))
		self.assertEqual(row.inventory_type, "Customer Goods")
		self.assertEqual(row.customer, "GJCU0009")

	def test_hybrid_mixed_rows_each_get_their_own_lane(self):
		piece = _row(item_code="MA04705-001")
		charge = _row(item_code="Subcontracting Charges")
		_run(_dn("Hybrid", [piece, charge]))
		self.assertEqual(
			(piece.inventory_type, piece.customer), ("Regular Stock", None)
		)
		self.assertEqual(
			(charge.inventory_type, charge.customer), ("Customer Goods", "GJCU0009")
		)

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


def _serial_row(idx, serial, item_code="ITEM-1"):
	return frappe._dict(
		idx=idx, item_code=item_code, serial_no=serial, serial_and_batch_bundle=None
	)


def _check(doc, lanes):
	"""Run the submit check with the serials' last inward lanes supplied by the test."""
	with patch.object(dn_module, "last_inward_lanes", return_value=lanes):
		dn_module.validate_serial_lane(doc)


class TestValidateSerialLane(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def test_outwork_with_a_regular_stock_piece_is_refused_naming_the_row(self):
		doc = _dn("Outwork", [_serial_row(1, "S1"), _serial_row(2, "S2")])
		lanes = {
			("ITEM-1", "S1"): ("Customer Goods", "GJCU0009"),
			("ITEM-1", "S2"): ("Regular Stock", None),
		}
		with self.assertRaises(frappe.ValidationError) as ctx:
			_check(doc, lanes)
		message = str(ctx.exception)
		self.assertIn("Row 2", message)
		self.assertIn("S2", message)
		self.assertIn("Regular Stock", message)
		self.assertNotIn("Row 1", message)

	def test_outright_with_a_customer_goods_piece_is_refused(self):
		doc = _dn("Outright", [_serial_row(1, "S1")])
		with self.assertRaises(frappe.ValidationError):
			_check(doc, {("ITEM-1", "S1"): ("Customer Goods", "GJCU0009")})

	def test_matching_lane_passes(self):
		_check(
			_dn("Outwork", [_serial_row(1, "S1")]),
			{("ITEM-1", "S1"): ("Customer Goods", "GJCU0009")},
		)
		_check(
			_dn("Outright", [_serial_row(1, "S1")]),
			{("ITEM-1", "S1"): ("Regular Stock", None)},
		)

	def test_customer_goods_for_another_customer_is_refused(self):
		doc = _dn("Outwork", [_serial_row(1, "S1")])
		with self.assertRaises(frappe.ValidationError):
			_check(doc, {("ITEM-1", "S1"): ("Customer Goods", "OTHER")})

	def test_piece_with_no_recorded_lane_is_left_to_erpnext(self):
		_check(_dn("Outwork", [_serial_row(1, "S1")]), {})
		_check(_dn("Outwork", [_serial_row(1, "S1")]), {("ITEM-1", "S1"): (None, None)})

	def test_other_sales_type_is_not_checked(self):
		_check(
			_dn("Material", [_serial_row(1, "S1")]),
			{("ITEM-1", "S1"): ("Customer Goods", "X")},
		)

	def test_rows_without_a_serial_are_ignored(self):
		row = frappe._dict(
			idx=1, item_code="CHARGE", serial_no=None, serial_and_batch_bundle=None
		)
		_check(_dn("Outwork", [row]), {})

	def test_long_list_is_capped(self):
		rows = [_serial_row(i, f"S{i}") for i in range(1, 13)]
		lanes = {("ITEM-1", f"S{i}"): ("Regular Stock", None) for i in range(1, 13)}
		with self.assertRaises(frappe.ValidationError) as ctx:
			_check(_dn("Outwork", rows), lanes)
		self.assertIn("2 more", str(ctx.exception))

	def test_hybrid_piece_in_stock_as_regular_stock_passes(self):
		doc = _dn("Hybrid", [_serial_row(1, "S1", item_code="MA04705-001")])
		_check(doc, {("MA04705-001", "S1"): ("Regular Stock", None)})

	def test_hybrid_piece_in_stock_as_customer_goods_is_refused(self):
		doc = _dn("Hybrid", [_serial_row(1, "S1", item_code="MA04705-001")])
		with self.assertRaises(frappe.ValidationError) as ctx:
			_check(doc, {("MA04705-001", "S1"): ("Customer Goods", "GJCU0009")})
		self.assertIn("Row 1", str(ctx.exception))
		self.assertIn("Customer Goods (GJCU0009)", str(ctx.exception))
