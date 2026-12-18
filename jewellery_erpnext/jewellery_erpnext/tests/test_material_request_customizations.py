# Copyright (c) 2026, Nirali and contributors
# For license information, please see license.txt

"""Unit tests for the Material Request customizations: Gemstone validation, MOP SE.

The department-transfer route has its own file,
``test_material_request_department_transfer``.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase

from jewellery_erpnext.jewellery_erpnext.customization.material_request import (
	material_request as mr_custom,
)
from jewellery_erpnext.jewellery_erpnext.customization.material_request.utils import (
	before_validate as mr_before_validate,
)
from jewellery_erpnext.jewellery_erpnext.doc_events import material_request as mr_mod

_MR_EVENTS = "jewellery_erpnext.jewellery_erpnext.doc_events.material_request"
_MR_CUSTOM = "jewellery_erpnext.jewellery_erpnext.customization.material_request.material_request"


class MockMR:
	def __init__(
		self,
		workflow_state="Material Reserved",
		mr_type="Manufacture",
		manufacturer="Manu-A",
	):
		self.workflow_state = workflow_state
		self.material_request_type = mr_type
		self.custom_manufacturer = manufacturer
		self.items = []


class TestValidateGemstoneAlternativeItems(IntegrationTestCase):
	def test_ignores_non_reserved_state(self):
		mr = MockMR(workflow_state="Draft")
		mr_mod.validate_gemstone_alternative_items(mr)  # Should return without error

	def test_ignores_non_manufacture_type(self):
		mr = MockMR(mr_type="Material Transfer")
		mr_mod.validate_gemstone_alternative_items(mr)  # Should return without error

	@patch(f"{_MR_EVENTS}._get_default_gemstone_item", return_value="GEM-DUMMY")
	def test_throws_when_alternative_item_missing(self, mock_get_default):
		mr = MockMR()
		mr.items = [
			SimpleNamespace(item_code="GEM-DUMMY", custom_alternative_item=None)
		]
		with self.assertRaises(frappe.ValidationError) as ctx:
			mr_mod.validate_gemstone_alternative_items(mr)
		self.assertIn(
			"Please select Alternative Item for dummy gemstone item", str(ctx.exception)
		)

	@patch(f"{_MR_EVENTS}._get_default_gemstone_item", return_value="GEM-DUMMY")
	def test_throws_when_alternative_item_same_as_default(self, mock_get_default):
		mr = MockMR()
		mr.items = [
			SimpleNamespace(item_code="GEM-DUMMY", custom_alternative_item="GEM-DUMMY")
		]
		with self.assertRaises(frappe.ValidationError) as ctx:
			mr_mod.validate_gemstone_alternative_items(mr)
		self.assertIn(
			"Alternative Item cannot be dummy gemstone item", str(ctx.exception)
		)

	@patch(f"{_MR_EVENTS}._get_default_gemstone_item", return_value="GEM-DUMMY")
	def test_passes_when_alternative_item_valid(self, mock_get_default):
		mr = MockMR()
		mr.items = [
			SimpleNamespace(item_code="GEM-DUMMY", custom_alternative_item="REAL-GEM-1")
		]
		mr_mod.validate_gemstone_alternative_items(mr)  # Should not throw


class TestMakeMopStockEntry(IntegrationTestCase):
	@patch(f"{_MR_CUSTOM}.frappe.get_doc")
	@patch(f"{_MR_CUSTOM}.frappe.db.get_value")
	@patch(f"{_MR_CUSTOM}.frappe.get_cached_value", return_value=("MWO-1", "MO-1"))
	@patch(f"{_MR_CUSTOM}.mri_warehouse_map", return_value={"MRI-1": "WH-FROM"})
	@patch(f"{_MR_CUSTOM}.frappe.copy_doc")
	def test_creates_mop_stock_entry(
		self, mock_copy, mock_mri_map, mock_cached, mock_get_value, mock_get_doc
	):
		se = MagicMock()
		se.items = [MagicMock(material_request_item="MRI-1")]
		mock_copy.return_value = se

		def _gv(doctype, name, field=None, **kwargs):
			if doctype == "Manufacturing Operation":
				return {
					"department": "Dept A",
					"status": "Pending",
					"employee": None,
					"department_ir_status": None,
				}
			if doctype == "Warehouse":
				return "WH-TARGET"
			return None

		mock_get_value.side_effect = _gv

		mr_dict = {"custom_reserve_se": "SE-OLD", "name": "MR-1"}

		# Mocking the dictionary .get / .db_set on `self` for make_mop_stock_entry
		mr_obj = MagicMock()
		mr_obj.get.side_effect = lambda k: mr_dict.get(k)

		mr_custom.make_mop_stock_entry(mr_obj, mop="MOP-1")

		se.save.assert_called_once()
		se.submit.assert_called_once()
		self.assertEqual(se.stock_entry_type, "Material Transfer (WORK ORDER)")
		self.assertEqual(se.manufacturing_operation, "MOP-1")
		self.assertEqual(se.to_department, "Dept A")
		mr_obj.db_set.assert_called_once_with("custom_mop_se", se.name)

	@patch(f"{_MR_CUSTOM}.frappe.log_error")
	@patch(f"{_MR_CUSTOM}.frappe.get_doc")
	@patch(f"{_MR_CUSTOM}.frappe.db.get_value")
	def test_throws_when_in_transit(self, mock_get_value, mock_get_doc, mock_log_error):
		def _gv(doctype, name, field=None, **kwargs):
			if doctype == "Manufacturing Operation":
				return {"department": "Dept A", "department_ir_status": "In-Transit"}
			return None

		mock_get_value.side_effect = _gv

		mr_obj = MagicMock()
		# Answers per key, not one value for every key: custom_mop_se must come back empty
		# or the idempotency guard returns before the in-transit check is reached.
		mr_obj.get.side_effect = lambda k: {"custom_reserve_se": "SE-OLD"}.get(k)

		with self.assertRaises(frappe.ValidationError) as ctx:
			mr_custom.make_mop_stock_entry(mr_obj, mop="MOP-1")
		self.assertIn("in-transit status", str(ctx.exception))

	@patch(f"{_MR_CUSTOM}.frappe.copy_doc")
	@patch(f"{_MR_CUSTOM}.frappe.get_doc")
	def test_returns_none_when_mop_se_already_stamped(self, mock_get_doc, mock_copy):
		"""before_update_after_submit re-fires on every Update in this state."""
		mr_obj = MagicMock()
		mr_obj.get.side_effect = lambda k: {
			"custom_mop_se": "SE-MOP-1",
			"custom_reserve_se": "SE-OLD",
		}.get(k)

		self.assertIsNone(mr_custom.make_mop_stock_entry(mr_obj, mop="MOP-1"))
		mock_copy.assert_not_called()
		mr_obj.db_set.assert_not_called()


class TestMakeDepartmentMopStockEntry(IntegrationTestCase):
	def test_returns_none_if_no_reserve_se(self):
		mr_obj = MagicMock()
		mr_obj.get.return_value = None
		self.assertIsNone(mr_custom.make_department_mop_stock_entry(mr_obj))

	@patch(f"{_MR_CUSTOM}.frappe.get_doc")
	@patch(f"{_MR_CUSTOM}.frappe.db.get_value")
	def test_throws_if_in_transit(self, mock_get_value, mock_get_doc):
		mr_obj = MagicMock()
		# Answers per key, not one value for every key: custom_mop_se must come back empty
		# or the idempotency guard returns before the in-transit check is reached.
		mr_obj.get.side_effect = lambda k: {"custom_reserve_se": "SE-RESERVE"}.get(k)
		mock_get_value.return_value = {"department_ir_status": "In-Transit"}

		with self.assertRaises(frappe.ValidationError) as ctx:
			mr_custom.make_department_mop_stock_entry(mr_obj, mop="MOP-1")
		self.assertIn("in-transit status", str(ctx.exception))

	@patch(f"{_MR_CUSTOM}.frappe.copy_doc")
	@patch(f"{_MR_CUSTOM}.frappe.get_doc")
	def test_returns_none_when_mop_se_already_stamped(self, mock_get_doc, mock_copy):
		mr_obj = MagicMock()
		mr_obj.get.side_effect = lambda k: {
			"custom_mop_se": "SE-MOP-1",
			"custom_reserve_se": "SE-RESERVE",
		}.get(k)

		self.assertIsNone(
			mr_custom.make_department_mop_stock_entry(mr_obj, mop="MOP-1")
		)
		mock_copy.assert_not_called()
		mr_obj.db_set.assert_not_called()

	@patch(f"{_MR_CUSTOM}.frappe.get_doc")
	@patch(f"{_MR_CUSTOM}.frappe.copy_doc")
	@patch(f"{_MR_CUSTOM}.frappe.db.sql")
	@patch(f"{_MR_CUSTOM}.frappe.db.get_value")
	@patch(f"{_MR_CUSTOM}.frappe.get_cached_value", return_value=("MWO-1", "MO-1"))
	def test_sources_from_the_destination_warehouse_after_a_department_transfer(
		self, mock_cached, mock_get_value, mock_sql, mock_copy, mock_get_doc
	):
		"""The last-Stock-Entry query is not consulted once the move is on the record."""
		se = MagicMock()
		se.items = [MagicMock(material_request_item="MRI-1")]
		mock_copy.return_value = se

		def _gv(doctype, name, field=None, **kwargs):
			if doctype == "Manufacturing Operation":
				return {
					"department": "Dept A",
					"status": "Not Started",
					"employee": None,
					"department_ir_status": None,
				}
			if doctype == "Stock Entry":
				# The department transfer has been received (End Transit), so the
				# material is in custom_destination_warehouse.
				return frappe._dict(add_to_transit=1, per_transferred=100)
			return "WH-DEPT-MFG"

		mock_get_value.side_effect = _gv

		mr_obj = MagicMock()
		mr_obj.name = "MR-1"
		mr_obj.get.side_effect = lambda k: {
			"custom_reserve_se": "SE-RESERVE",
			"custom_department": "DEPT-A",
			"custom_department_transfer_se": "SE-DEPT-1",
			"custom_destination_warehouse": "WH-DEST",
		}.get(k)

		mr_custom.make_department_mop_stock_entry(mr_obj, mop="MOP-1")

		self.assertEqual(se.items[0].s_warehouse, "WH-DEST")
		self.assertEqual(se.items[0].t_warehouse, "WH-DEPT-MFG")
		mock_sql.assert_not_called()

	@patch(
		f"{_MR_CUSTOM}.validate_department_transfer_received",
		side_effect=frappe.ValidationError("still in transit"),
	)
	@patch(f"{_MR_CUSTOM}.frappe.copy_doc")
	@patch(f"{_MR_CUSTOM}.frappe.get_doc")
	@patch(f"{_MR_CUSTOM}.frappe.db.get_value")
	def test_waits_for_the_department_transfer_to_be_received(
		self, mock_get_value, mock_get_doc, mock_copy, mock_guard
	):
		"""A Transfer to Department reaches custom_destination_warehouse only when the
		receiving department ends its transit; nothing is copied before that."""

		def _gv(doctype, name, field=None, **kwargs):
			if doctype == "Manufacturing Operation":
				return {
					"department": "Dept A",
					"status": "Not Started",
					"employee": None,
					"department_ir_status": None,
				}
			return None

		mock_get_value.side_effect = _gv

		mr_obj = MagicMock()
		mr_obj.get.side_effect = lambda k: {
			"custom_reserve_se": "SE-RESERVE",
			"custom_department_transfer_se": "SE-DEPT-1",
			"custom_destination_warehouse": "WH-DEST",
		}.get(k)

		with self.assertRaises(frappe.ValidationError):
			mr_custom.make_department_mop_stock_entry(mr_obj, mop="MOP-1")
		mock_guard.assert_called_once_with(mr_obj)
		mock_copy.assert_not_called()

	@patch(f"{_MR_CUSTOM}.frappe.get_doc")
	@patch(f"{_MR_CUSTOM}.frappe.copy_doc")
	@patch(f"{_MR_CUSTOM}.frappe.db.sql", return_value=[])
	@patch(f"{_MR_CUSTOM}.frappe.db.get_value")
	@patch(f"{_MR_CUSTOM}.frappe.get_cached_value", return_value=("MWO-1", "MO-1"))
	def test_uses_fallback_swarehouse_and_employee_warehouse(
		self, mock_cached, mock_get_value, mock_sql, mock_copy, mock_get_doc
	):
		se = MagicMock()
		se.items = [MagicMock(material_request_item="MRI-1")]
		mock_copy.return_value = se

		def _gv(doctype, name, field=None, **kwargs):
			if doctype == "Manufacturing Operation":
				return {
					"department": "Dept A",
					"status": "WIP",
					"employee": "EMP-1",
					"department_ir_status": None,
				}
			if doctype == "Warehouse" and "employee" in name:
				return "WH-EMP"
			if doctype == "Warehouse":
				return "WH-DEPT-MFG"
			return None

		mock_get_value.side_effect = _gv

		mr_obj = MagicMock()
		mr_obj.name = "MR-1"
		mr_obj.items = [MagicMock(warehouse="WH-FALLBACK")]
		mr_obj.get.side_effect = (
			lambda k: "SE-RESERVE"
			if k == "custom_reserve_se"
			else "DEPT-A"
			if k == "custom_department"
			else None
		)

		mr_custom.make_department_mop_stock_entry(mr_obj, mop="MOP-1")
		self.assertEqual(se.items[0].s_warehouse, "WH-FALLBACK")
		self.assertEqual(se.items[0].t_warehouse, "WH-EMP")
		self.assertEqual(se.to_department, "DEPT-A")


class TestMakeInTransitStockEntry(IntegrationTestCase):
	@patch(f"{_MR_EVENTS}.frappe.db.get_value")
	def test_throws_if_missing_transit_warehouse(self, mock_get_value):
		def _gv(doctype, name, field=None, **kwargs):
			if doctype == "Warehouse" and name == "WH-TO":
				return ("Dept A", "Regular", None)
			if doctype == "Material Request":
				return ("Dept From", "WH-SET")
			return None

		mock_get_value.side_effect = _gv

		with self.assertRaises(frappe.ValidationError) as ctx:
			mr_mod.make_in_transit_stock_entry("MR-1", "WH-TO", "TT-1")
		self.assertIn("Transit warehouse is not mentioned", str(ctx.exception))

	@patch(f"{_MR_EVENTS}.make_stock_entry")
	@patch(f"{_MR_EVENTS}.frappe.db.get_value")
	def test_throws_if_transfer_type_has_no_se_type(self, mock_get_value, mock_mse):
		se = MagicMock()
		mock_mse.return_value = se

		def _gv(doctype, name, field=None, **kwargs):
			if doctype == "Warehouse" and name == "WH-TO":
				return ("Dept A", "Regular", "WH-TRANSIT")
			if doctype == "Material Request":
				return ("Dept From", "WH-SET")
			if doctype == "Warehouse" and name == "Dept From":
				return "Regular"
			if doctype == "Transfer Type":
				return None
			return None

		mock_get_value.side_effect = _gv

		with self.assertRaises(frappe.ValidationError) as ctx:
			mr_mod.make_in_transit_stock_entry("MR-1", "WH-TO", "TT-1")
		self.assertIn("Please specify a Stock Entry Type", str(ctx.exception))

	@patch(f"{_MR_EVENTS}.make_stock_entry")
	@patch(f"{_MR_EVENTS}.frappe.db.get_value")
	def test_handles_customer_goods(self, mock_get_value, mock_mse):
		se = MagicMock()
		se.items = [MagicMock(customer="CUST-1")]
		mock_mse.return_value = se

		def _gv(doctype, name, field=None, **kwargs):
			if doctype == "Warehouse" and name == "WH-TO":
				return ("Dept A", "Regular", "WH-TRANSIT")
			if doctype == "Material Request":
				return ("Dept From", "WH-SET")
			if doctype == "Warehouse" and name == "Dept From":
				return "Regular"
			if doctype == "Transfer Type":
				return "Regular Transfer"
			return None

		mock_get_value.side_effect = _gv

		res = mr_mod.make_in_transit_stock_entry("MR-1", "WH-TO", "TT-1")
		self.assertEqual(res.stock_entry_type, "Customer Goods Transfer")

	@patch(f"{_MR_EVENTS}.make_stock_entry")
	@patch(f"{_MR_EVENTS}.frappe.db.get_value")
	def test_handles_consumables(self, mock_get_value, mock_mse):
		se = MagicMock()
		se.items = [MagicMock(customer=None)]
		mock_mse.return_value = se

		def _gv(doctype, name, field=None, **kwargs):
			if doctype == "Warehouse" and name == "WH-TO":
				return ("Dept A", "Consumables", "WH-TRANSIT")
			if doctype == "Material Request":
				return ("Dept From", "WH-SET")
			if doctype == "Warehouse" and name == "Dept From":
				return "Consumables"
			if doctype == "Transfer Type":
				return "Regular Transfer"
			return None

		mock_get_value.side_effect = _gv

		res = mr_mod.make_in_transit_stock_entry("MR-1", "WH-TO", "TT-1")
		self.assertEqual(res.stock_entry_type, "Consumables Issue to  Department")
		self.assertEqual(res.to_warehouse, "WH-SET")


class TestGetPmoData(IntegrationTestCase):
	@patch(f"{_MR_CUSTOM}.frappe.qb.from_")
	@patch(f"{_MR_CUSTOM}.get_mapped_doc")
	def test_maps_variants(self, mock_mapped_doc, mock_from):
		mock_chain = MagicMock()
		mock_from.return_value = mock_chain
		mock_chain.join.return_value = mock_chain
		mock_chain.on.return_value = mock_chain
		mock_chain.select.return_value = mock_chain
		mock_chain.where.return_value = mock_chain

		mock_chain.run.return_value = [
			frappe._dict(
				{
					"item_code": "ITM-1",
					"qty": 1,
					"uom": "Nos",
					"rate": 100,
					"inventory_type": "Regular",
					"customer": None,
					"conversion_factor": 1,
					"t_warehouse": "T",
					"s_warehouse": "S",
					"batch_no": "B1",
				}
			)
		]

		def side_effect(*args, **kwargs):
			set_missing_values = args[4]
			target = MagicMock()
			target.custom_item_type = "Gemstone"
			set_missing_values(MagicMock(), target)
			return target

		mock_mapped_doc.side_effect = side_effect

		res = mr_custom.get_pmo_data("PMO-1", None)
		res.append.assert_called_once_with(
			"items",
			{
				"warehouse": "T",
				"from_warehouse": "S",
				"item_code": "ITM-1",
				"qty": 1,
				"uom": "Nos",
				"conversion_factor": 1,
				"rate": 100,
				"inventory_type": "Regular",
				"customer": None,
				"batch_no": "B1",
			},
		)


class TestGetItemDetails(IntegrationTestCase):
	@patch(f"{_MR_EVENTS}.nowdate", return_value="2026-01-01")
	@patch(f"{_MR_EVENTS}.frappe.qb.from_")
	def test_throws_if_inactive_or_missing(self, mock_from, mock_nowdate):
		mock_chain = MagicMock()
		mock_from.return_value = mock_chain
		mock_chain.left_join.return_value = mock_chain
		mock_chain.on.return_value = mock_chain
		mock_chain.select.return_value = mock_chain
		mock_chain.where.return_value = mock_chain
		mock_chain.run.return_value = []

		with self.assertRaises(frappe.ValidationError) as ctx:
			mr_mod.get_item_details({"item_code": "INV-1"})
		self.assertIn("inactive or its end-of-life", str(ctx.exception))

	@patch(f"{_MR_EVENTS}.nowdate", return_value="2026-01-01")
	@patch(f"{_MR_EVENTS}.frappe.qb.from_")
	def test_returns_correct_details(self, mock_from, mock_nowdate):
		mock_chain = MagicMock()
		mock_from.return_value = mock_chain
		mock_chain.left_join.return_value = mock_chain
		mock_chain.on.return_value = mock_chain
		mock_chain.select.return_value = mock_chain
		mock_chain.where.return_value = mock_chain
		mock_chain.run.return_value = [
			frappe._dict(
				{
					"stock_uom": "Nos",
					"description": "Desc",
					"image": "img.png",
					"item_name": "Item Name",
					"has_serial_no": 1,
					"has_batch_no": 0,
					"sample_quantity": 2,
					"expense_account": "Exp",
				}
			)
		]

		res = mr_mod.get_item_details({"item_code": "ITM-1", "qty": 10})
		self.assertEqual(res.uom, "Nos")
		self.assertEqual(res.qty, 10)
		self.assertEqual(res.has_serial_no, 1)


_MR_BV = "jewellery_erpnext.jewellery_erpnext.customization.material_request.utils.before_validate"


class TestUpdatePureQty(IntegrationTestCase):
	@patch(
		"jewellery_erpnext.jewellery_erpnext.customization.utils.metal_utils.prefetch_purity_percentages"
	)
	@patch("frappe.db.get_value")
	def test_throws_if_pure_gold_item_missing(self, mock_get_value, mock_prefetch):
		mock_get_value.return_value = None
		mr = MagicMock()
		mr.custom_transfer_type = "Transfer to Reserve"
		mr.custom_manufacturer = "Manu-1"
		mr.items = [
			MagicMock(
				custom_variant_of="M", custom_alternative_item="ITEM-ALLOY", qty=10.0
			)
		]

		from jewellery_erpnext.jewellery_erpnext.customization.material_request.utils import (
			before_validate as mr_before_validate,
		)

		with self.assertRaises(frappe.ValidationError) as ctx:
			mr_before_validate.update_pure_qty(mr)
		self.assertIn("Select Manufacturer in session defaults", str(ctx.exception))


def _totals_row(qty=0.0, pcs=None, variant="D", item_code="ITEM-1"):
	"""One Material Request Item row, as ``update_pure_qty`` reads it.

	``SimpleNamespace`` rather than ``MagicMock``: a MagicMock hands back a truthy mock
	for ``.pcs``, which ``cint`` quietly turns into 0 -- so a broken sum would still pass.
	"""
	return SimpleNamespace(
		custom_variant_of=variant,
		item_code=item_code,
		custom_alternative_item=None,
		qty=qty,
		pcs=pcs,
		custom_pure_qty=None,
	)


def _totals_mr(rows):
	return SimpleNamespace(
		custom_transfer_type="Transfer to Reserve",
		custom_manufacturer="Manu-1",
		items=rows,
		custom_total_quantity=None,
		custom_total_pcs=None,
	)


@patch(_MR_BV + ".prefetch_purity_percentages")
class TestUpdateTotalPcs(IntegrationTestCase):
	"""``custom_total_pcs`` -- the Total Pcs header total.

	Diamond ("D") rows are used throughout except where stated: ``_is_pure_qty_row`` is
	False for them, so the purity branch never runs and these stay pure arithmetic.
	"""

	def test_sums_the_pcs_column(self, _mock_prefetch):
		# The real numbers from KGJPL-MR-MF-26-34263.
		mr = _totals_mr(
			[_totals_row(qty=0.066, pcs="1"), _totals_row(qty=0.640, pcs="32")]
		)

		mr_before_validate.update_pure_qty(mr)

		self.assertEqual(mr.custom_total_pcs, 33)
		self.assertAlmostEqual(mr.custom_total_quantity, 0.706, places=3)

	def test_blank_and_missing_pcs_count_as_zero(self, _mock_prefetch):
		# pcs is nullable on 9,069 of the live rows, and a Data field so it can also be "".
		mr = _totals_mr(
			[
				_totals_row(qty=1.0, pcs="5"),
				_totals_row(qty=2.0, pcs=None),
				_totals_row(qty=3.0, pcs=""),
			]
		)

		mr_before_validate.update_pure_qty(mr)

		self.assertEqual(mr.custom_total_pcs, 5)

	def test_no_items_totals_zero(self, _mock_prefetch):
		mr = _totals_mr([])

		mr_before_validate.update_pure_qty(mr)

		self.assertEqual(mr.custom_total_pcs, 0)

	def test_recomputing_does_not_double(self, _mock_prefetch):
		mr = _totals_mr([_totals_row(qty=1.0, pcs="7")])

		mr_before_validate.update_pure_qty(mr)
		mr_before_validate.update_pure_qty(mr)

		self.assertEqual(mr.custom_total_pcs, 7)

	@patch(_MR_BV + ".get_purity_percentage")
	@patch("frappe.db.get_value")
	def test_counts_a_row_that_total_quantity_skips(
		self, mock_get_value, mock_purity, _mock_prefetch
	):
		"""A purity-less metal row still counts toward Total Pcs.

		``update_pure_qty`` has a ``continue`` for a metal/findings row whose item carries
		no purity percentage, which drops that row out of ``custom_total_quantity``. Total
		Pcs is accumulated before that branch on purpose, so it stays a faithful count of
		the grid. This pins the divergence so neither side drifts unnoticed.
		"""

		# Scoped to this call only, and keyed on the argument, rather than a blanket
		# return_value: a blanket patch of frappe.db.get_value also hijacks meta loading.
		def _get_value(doctype, *args, **kwargs):
			self.assertEqual(doctype, "Manufacturing Setting")
			return "PURE-GOLD"

		mock_get_value.side_effect = _get_value
		# Truthy for the pure item, falsy for the row's own item -> hits the ``continue``.
		mock_purity.side_effect = lambda item: 100.0 if item == "PURE-GOLD" else None

		mr = _totals_mr(
			[_totals_row(qty=5.0, pcs="4", variant="M", item_code="ITEM-ALLOY")]
		)

		mr_before_validate.update_pure_qty(mr)

		self.assertEqual(mr.custom_total_pcs, 4)
		self.assertEqual(mr.custom_total_quantity, 0)


class TestTotalPcsFieldLayout(IntegrationTestCase):
	"""The rendered layout, not just the arithmetic.

	Worth its own test because the layout is provisioned by two different routes -- the
	patch on a migrated site, ``install.after_sync`` on a fresh one -- and an earlier
	revision of this change was correct on a migrated site while landing Total Pcs in the
	Terms tab on a fresh install. Only a meta-level assertion catches that.
	"""

	EXPECTED = [
		"items",
		"custom_total_section",
		"custom_total_quantity",
		"custom_column_break_total_pcs",
		"custom_total_pcs",
		"custom_order_details",
	]

	def test_total_pcs_renders_beside_total_quantity(self):
		meta = frappe.get_meta("Material Request")
		order = [df.fieldname for df in meta.fields]
		start = order.index("items")

		self.assertEqual(order[start : start + len(self.EXPECTED)], self.EXPECTED)

	def test_items_grid_keeps_its_own_section(self):
		# A Column Break sharing items_section would halve the grid: Frappe splits a
		# section's width evenly across its columns, with no exception for Table fields.
		meta = frappe.get_meta("Material Request")
		order = [df.fieldname for df in meta.fields]
		between = order[
			order.index("items_section") + 1 : order.index("custom_total_section")
		]

		self.assertEqual(between, ["items"])

	def test_total_pcs_is_a_read_only_int(self):
		df = frappe.get_meta("Material Request").get_field("custom_total_pcs")

		self.assertIsNotNone(df)
		self.assertEqual(df.fieldtype, "Int")
		self.assertTrue(df.read_only)
		# allow_on_submit stays off: update_pure_qty only runs up to submit.
		self.assertFalse(df.allow_on_submit)


class TestValidateWarehouse(IntegrationTestCase):
	def test_throws_if_set_warehouse_same(self):
		mr = MagicMock(
			material_request_type="Material Transfer",
			set_from_warehouse="WH-1",
			set_warehouse="WH-1",
		)
		from jewellery_erpnext.jewellery_erpnext.customization.material_request.utils import (
			before_validate as mr_before_validate,
		)

		with self.assertRaises(frappe.ValidationError) as ctx:
			mr_before_validate.validate_warehouse(mr)
		self.assertIn("cannot be the same", str(ctx.exception))

	def test_throws_if_row_warehouse_same(self):
		mr = MagicMock(
			material_request_type="Material Transfer",
			set_from_warehouse="WH-1",
			set_warehouse="WH-2",
		)
		mr.items = [MagicMock(from_warehouse="WH-3", warehouse="WH-3")]
		from jewellery_erpnext.jewellery_erpnext.customization.material_request.utils import (
			before_validate as mr_before_validate,
		)

		with self.assertRaises(frappe.ValidationError) as ctx:
			mr_before_validate.validate_warehouse(mr)
		self.assertIn("cannot be the same", str(ctx.exception))

	def test_ignores_non_material_transfer(self):
		mr = MagicMock(
			material_request_type="Manufacture",
			set_from_warehouse="WH-1",
			set_warehouse="WH-1",
		)
		from jewellery_erpnext.jewellery_erpnext.customization.material_request.utils import (
			before_validate as mr_before_validate,
		)

		mr_before_validate.validate_warehouse(mr)  # Should not throw


class TestMakeStockInEntry(IntegrationTestCase):
	@patch(f"{_MR_EVENTS}.get_mapped_doc")
	def test_mapping_configuration(self, mock_get_mapped_doc):
		def mock_get_mapped(*args, **kwargs):
			set_missing_values = args[4]
			target = MagicMock()
			source = MagicMock(_customer="CUST-1")
			set_missing_values(source, target)

			self.assertEqual(target.material_request_type, "Material Transfer")
			self.assertEqual(target.customer, "CUST-1")
			self.assertIsNone(target.custom_reserve_se)

			update_item = args[2]["Stock Entry Detail"]["postprocess"]
			target_row = frappe._dict()
			source_row = frappe._dict(
				parent="MR-1", name="MRI-1", t_warehouse="WH-T", qty=10
			)
			update_item(source_row, target_row, source)

			self.assertEqual(target_row.material_request, "MR-1")
			self.assertEqual(target_row.from_warehouse, "WH-T")
			self.assertEqual(target_row.warehouse, "")

			return target

		mock_get_mapped_doc.side_effect = mock_get_mapped
		mr_mod.make_stock_in_entry("MR-1")


class TestMakeStockEntry(IntegrationTestCase):
	@patch(f"{_MR_EVENTS}.get_mapped_doc")
	@patch(f"{_MR_EVENTS}.frappe.get_value")
	def test_mapping_configuration(self, mock_get_value, mock_get_mapped_doc):
		mock_get_value.return_value = frappe._dict(bom_no="BOM-1", for_quantity=100)

		def mock_get_mapped(*args, **kwargs):
			set_missing_values = args[4]
			update_item = args[2]["Material Request Item"]["postprocess"]

			source = MagicMock(
				material_request_type="Material Transfer",
				inventory_type="Customer Goods",
				job_card="JC-1",
				name="MR-1",
			)
			# frappe._dict, not MagicMock: MagicMock(name=...) names the mock itself
			# rather than setting a `name` attribute, and `name` is the key the
			# batch/serial map is built on.
			source.items = [
				frappe._dict(
					name="MRI-1",
					item_code="ITM-1",
					idx=1,
					batch_no="BATCH-1",
					serial_no="SR-1",
				)
			]

			target = MagicMock()
			# idx deliberately does NOT match the source row's: the mapper's `condition`
			# can drop source rows, which renumbers target idx. Rows are paired by
			# material_request_item (the source row name), so this must still resolve.
			target_row = frappe._dict(
				item_code="ITM-1",
				idx=7,
				conversion_factor=1,
				material_request_item="MRI-1",
			)
			target.items = [target_row]

			set_missing_values(source, target)

			self.assertEqual(target.purpose, "Material Transfer for Manufacture")
			self.assertEqual(target.stock_entry_type, "Customer Goods Transfer")
			self.assertEqual(target_row.batch_no, "BATCH-1")
			self.assertEqual(target_row.serial_no, "SR-1")
			# Stock Entry Detail hides serial_no/batch_no unless this flag is set.
			self.assertEqual(target_row.use_serial_batch_fields, 1)
			self.assertEqual(target.bom_no, "BOM-1")

			source_row = frappe._dict(
				stock_qty=10,
				ordered_qty=5,
				conversion_factor=1,
				warehouse="WH-S",
				from_warehouse="WH-FROM",
			)
			update_item(source_row, target_row, source)

			self.assertEqual(target_row.qty, 5)
			self.assertEqual(target_row.t_warehouse, "WH-S")
			self.assertNotIn("allow_zero_valuation_rate", target_row)

			return target

		mock_get_mapped_doc.side_effect = mock_get_mapped
		mr_mod.make_stock_entry("MR-1")


_GEPL = "Gurukrupa Export Private Limited"


def _reservation_mr(**kwargs):
	"""Minimal Manufacture MR. SimpleNamespace, not MagicMock: the rule branches on
	falsiness of set_warehouse/custom_manufacturer, which a MagicMock would make truthy."""
	doc = {
		"material_request_type": "Manufacture",
		"set_warehouse": None,
		"custom_manufacturer": "Shubh",
		"company": _GEPL,
		"items": [],
	}
	doc.update(kwargs)
	return SimpleNamespace(**doc)


def _reservation_row(variant, warehouse=None, alternative=None):
	return SimpleNamespace(
		custom_variant_of=variant,
		warehouse=warehouse,
		custom_alternative_item=alternative,
	)


@patch("frappe.get_cached_value", return_value=_GEPL)
@patch(
	f"{_MR_BV}.get_variant_warehouse_map",
	return_value={
		"M": "Waxing RSV - GEPL",
		"D": "Diamond Setting RSV - GEPL",
		"G": "Diamond Setting RSV - GEPL",
		"F": "Central RSV - GEPL",
	},
)
class TestSetReservationWarehouse(IntegrationTestCase):
	def test_fills_header_and_empty_rows(self, mock_map, mock_cached):
		mr = _reservation_mr(items=[_reservation_row("M")])
		mr_before_validate.set_reservation_warehouse(mr)

		self.assertEqual(mr.set_warehouse, "Waxing RSV - GEPL")
		self.assertEqual(mr.items[0].warehouse, "Waxing RSV - GEPL")

	def test_distinct_variants_sharing_one_warehouse_still_fill(
		self, mock_map, mock_cached
	):
		# D and G both map to Diamond Setting RSV, so the header can still express it.
		mr = _reservation_mr(items=[_reservation_row("D"), _reservation_row("G")])
		mr_before_validate.set_reservation_warehouse(mr)

		self.assertEqual(mr.set_warehouse, "Diamond Setting RSV - GEPL")

	def test_leaves_rows_that_already_match(self, mock_map, mock_cached):
		mr = _reservation_mr(items=[_reservation_row("M", "Waxing RSV - GEPL")])
		mr_before_validate.set_reservation_warehouse(mr)

		self.assertEqual(mr.set_warehouse, "Waxing RSV - GEPL")

	def test_ignores_non_manufacture_type(self, mock_map, mock_cached):
		mr = _reservation_mr(
			material_request_type="Material Transfer", items=[_reservation_row("M")]
		)
		mr_before_validate.set_reservation_warehouse(mr)

		self.assertIsNone(mr.set_warehouse)

	def test_never_overwrites_an_existing_warehouse(self, mock_map, mock_cached):
		mr = _reservation_mr(
			set_warehouse="RM Procurement - GEPL", items=[_reservation_row("M")]
		)
		mr_before_validate.set_reservation_warehouse(mr)

		self.assertEqual(mr.set_warehouse, "RM Procurement - GEPL")

	def test_ignores_rows_routed_elsewhere(self, mock_map, mock_cached):
		mr = _reservation_mr(items=[_reservation_row("M", "RM Procurement - GEPL")])
		mr_before_validate.set_reservation_warehouse(mr)

		self.assertIsNone(mr.set_warehouse)
		self.assertEqual(mr.items[0].warehouse, "RM Procurement - GEPL")

	def test_ignores_unmapped_variant(self, mock_map, mock_cached):
		# The dummy gemstone item carries variant_of = NULL.
		mr = _reservation_mr(items=[_reservation_row(None)])
		mr_before_validate.set_reservation_warehouse(mr)

		self.assertIsNone(mr.set_warehouse)

	def test_ignores_partially_mappable_request(self, mock_map, mock_cached):
		mr = _reservation_mr(items=[_reservation_row("M"), _reservation_row(None)])
		mr_before_validate.set_reservation_warehouse(mr)

		self.assertIsNone(mr.set_warehouse)
		self.assertIsNone(mr.items[0].warehouse)

	def test_ignores_variants_resolving_to_different_warehouses(
		self, mock_map, mock_cached
	):
		mr = _reservation_mr(items=[_reservation_row("M"), _reservation_row("D")])
		mr_before_validate.set_reservation_warehouse(mr)

		self.assertIsNone(mr.set_warehouse)

	def test_ignores_empty_items(self, mock_map, mock_cached):
		mr = _reservation_mr(items=[])
		mr_before_validate.set_reservation_warehouse(mr)

		self.assertIsNone(mr.set_warehouse)

	def test_ignores_warehouse_of_another_company(self, mock_map, mock_cached):
		mock_cached.return_value = "KG GK Jewellers Private Limited"
		mr = _reservation_mr(items=[_reservation_row("M")])
		mr_before_validate.set_reservation_warehouse(mr)

		self.assertIsNone(mr.set_warehouse)

	@patch("frappe.defaults.get_user_default", return_value=None)
	def test_ignores_missing_manufacturer(self, mock_default, mock_map, mock_cached):
		mock_map.return_value = {}
		mr = _reservation_mr(custom_manufacturer=None, items=[_reservation_row("M")])
		mr_before_validate.set_reservation_warehouse(mr)

		self.assertIsNone(mr.set_warehouse)

	@patch("frappe.defaults.get_user_default", return_value="Shubh")
	def test_falls_back_to_session_default_manufacturer(
		self, mock_default, mock_map, mock_cached
	):
		mr = _reservation_mr(custom_manufacturer=None, items=[_reservation_row("M")])
		mr_before_validate.set_reservation_warehouse(mr)

		self.assertEqual(mr.set_warehouse, "Waxing RSV - GEPL")
		mock_map.assert_called_once_with("Shubh")


def _guard_row(name, item_code="ITEM-A", qty=1, pcs=1, idx=1, **extra):
	return SimpleNamespace(
		name=name, idx=idx, item_code=item_code, qty=qty, pcs=pcs, **extra
	)


def _guard_before(
	workflow_state="Material Reserved",
	company="C1",
	material_request_type="Manufacture",
	items=None,
):
	return SimpleNamespace(
		workflow_state=workflow_state,
		company=company,
		material_request_type=material_request_type,
		items=items or [],
	)


def _guard_mr(
	is_new=False,
	before=None,
	company="C1",
	material_request_type="Manufacture",
	items=None,
	workflow_state="Material Reserved",
):
	"""SimpleNamespace, not MagicMock, for the same reason as ``_reservation_mr``: this
	function branches on ``is_new()``/``get_doc_before_save()`` return values, which a
	MagicMock call would make truthy regardless of what's configured."""
	return SimpleNamespace(
		company=company,
		material_request_type=material_request_type,
		workflow_state=workflow_state,
		items=items or [],
		is_new=lambda: is_new,
		get_doc_before_save=lambda: before,
	)


# What _guarded_item_fields returns for the rows the guard tests build; the real one reads
# the Material Request Item meta (covered by TestGuardedItemFields).
_GUARD_ITEM_FIELDS = {
	"item_code": ("Item Code", "Link"),
	"qty": ("Quantity", "Float"),
	"pcs": ("Pcs", "Data"),
	"warehouse": ("Target Warehouse", "Link"),
	"custom_alternative_item": ("Alternative Item", "Link"),
	"schedule_date": ("Required By", "Date"),
}


class TestGuardNonSystemManagerFieldEdits(IntegrationTestCase):
	"""Server-side backstop for the System-Manager-only edit restriction (F-01 in the
	PR #1236 review): Workflow.allow_edit only disables the desk form client-side, so this
	closes the gap for a direct API/RPC save."""

	def setUp(self):
		super().setUp()
		patcher = patch.object(
			mr_mod, "_guarded_item_fields", return_value=_GUARD_ITEM_FIELDS
		)
		patcher.start()
		self.addCleanup(patcher.stop)

	@patch.object(mr_mod.frappe, "get_roles", return_value=["Stock User"])
	def test_new_document_is_never_guarded(self, mock_roles):
		mr = _guard_mr(is_new=True)
		mr_mod.guard_non_system_manager_field_edits(mr)  # Should not throw

	@patch.object(mr_mod.frappe, "get_roles", return_value=["Stock User"])
	def test_no_before_save_snapshot_is_let_through(self, mock_roles):
		mr = _guard_mr(is_new=False, before=None)
		mr_mod.guard_non_system_manager_field_edits(mr)  # Should not throw

	@patch.object(mr_mod.frappe, "get_roles", return_value=["Stock User"])
	def test_leaving_draft_is_not_guarded(self, mock_roles):
		"""The save that moves a request OUT of Draft is the legitimate transition itself,
		not an edit to guard against."""
		before = _guard_before(
			workflow_state="Draft", items=[_guard_row("row-1", qty=1)]
		)
		mr = _guard_mr(before=before, items=[_guard_row("row-1", qty=99)])
		mr_mod.guard_non_system_manager_field_edits(mr)  # Should not throw

	@patch.object(mr_mod.frappe, "get_roles", return_value=["System Manager"])
	def test_system_manager_is_exempt(self, mock_roles):
		before = _guard_before(items=[_guard_row("row-1", qty=1)])
		mr = _guard_mr(before=before, items=[_guard_row("row-1", qty=99)])
		mr_mod.guard_non_system_manager_field_edits(mr)  # Should not throw

	@patch.object(mr_mod.frappe, "get_roles", return_value=["Stock User"])
	def test_unchanged_fields_pass(self, mock_roles):
		before = _guard_before(items=[_guard_row("row-1", qty=1)])
		mr = _guard_mr(before=before, items=[_guard_row("row-1", qty=1)])
		mr_mod.guard_non_system_manager_field_edits(mr)  # Should not throw

	@patch.object(mr_mod.frappe, "get_roles", return_value=["Stock User"])
	def test_workflow_state_only_change_does_not_throw(self, mock_roles):
		"""A legitimate transition (e.g. Reservation Pending -> Material Reserved) with
		nothing else changed must not be blocked."""
		before = _guard_before(
			workflow_state="Reservation Pending", items=[_guard_row("row-1")]
		)
		mr = _guard_mr(
			before=before,
			items=[_guard_row("row-1")],
			workflow_state="Material Reserved",
		)
		mr_mod.guard_non_system_manager_field_edits(mr)  # Should not throw

	@patch.object(mr_mod.frappe, "get_roles", return_value=["Stock User"])
	def test_warehouse_change_throws(self, mock_roles):
		"""Every item field is locked now, warehouse included. set_reservation_warehouse's
		back-fill no longer reaches the guard: the guard runs ahead of before_validate
		(TestGuardHookOrder), so it only ever sees what the caller sent."""
		before_row = _guard_row("row-1", warehouse=None)
		after_row = _guard_row("row-1", warehouse="WH-1")
		before = _guard_before(items=[before_row])
		mr = _guard_mr(before=before, items=[after_row])
		with self.assertRaises(frappe.PermissionError) as ctx:
			mr_mod.guard_non_system_manager_field_edits(mr)
		self.assertIn("Target Warehouse", str(ctx.exception))

	@patch.object(mr_mod.frappe, "get_roles", return_value=["Stock User"])
	def test_qty_change_throws_for_other_role(self, mock_roles):
		before = _guard_before(items=[_guard_row("row-1", qty=1)])
		mr = _guard_mr(before=before, items=[_guard_row("row-1", qty=99)])
		with self.assertRaises(frappe.PermissionError) as ctx:
			mr_mod.guard_non_system_manager_field_edits(mr)
		self.assertIn("Quantity", str(ctx.exception))

	@patch.object(mr_mod.frappe, "get_roles", return_value=["Stock User"])
	def test_alternative_item_change_throws(self, mock_roles):
		"""KGJPL-MR-MF-26-52676: the Alternative Item was swapped after the reserve entry
		was made, and the transfer job then failed on the reserved batch."""
		before = _guard_before(
			items=[_guard_row("row-1", custom_alternative_item="G-5.00*4.00")]
		)
		mr = _guard_mr(
			before=before,
			items=[_guard_row("row-1", custom_alternative_item="G-5.00*3.00")],
		)
		with self.assertRaises(frappe.PermissionError) as ctx:
			mr_mod.guard_non_system_manager_field_edits(mr)
		self.assertIn("Row #1: Alternative Item", str(ctx.exception))

	@patch.object(mr_mod.frappe, "get_roles", return_value=["Stock User"])
	def test_several_changes_on_one_row_are_listed_together(self, mock_roles):
		before = _guard_before(
			items=[_guard_row("row-1", qty=1, custom_alternative_item="A")]
		)
		mr = _guard_mr(
			before=before,
			items=[_guard_row("row-1", qty=2, custom_alternative_item="B")],
		)
		with self.assertRaises(frappe.PermissionError) as ctx:
			mr_mod.guard_non_system_manager_field_edits(mr)
		self.assertIn("Row #1: Quantity, Alternative Item", str(ctx.exception))

	@patch.object(mr_mod.frappe, "get_roles", return_value=["Stock User"])
	def test_same_value_in_another_representation_passes(self, mock_roles):
		"""The request carries what the client sent, the snapshot what the database
		returned: 0.32 vs "0.320000000", a date vs its ISO string, None vs ""."""
		from datetime import date

		before = _guard_before(
			items=[
				_guard_row(
					"row-1",
					qty=0.32,
					schedule_date=date(2026, 11, 23),
					custom_alternative_item=None,
					warehouse="WH-1",
				)
			]
		)
		mr = _guard_mr(
			before=before,
			items=[
				_guard_row(
					"row-1",
					qty="0.320000000",
					schedule_date="2026-11-23",
					custom_alternative_item="",
					warehouse="WH-1",
				)
			],
		)
		mr_mod.guard_non_system_manager_field_edits(mr)  # Should not throw

	@patch.object(mr_mod.frappe, "get_roles", return_value=["Stock User"])
	def test_field_outside_the_guarded_set_is_ignored(self, mock_roles):
		"""Read-only and exempt fields (custom_pure_qty, custom_scan_alternate_item ...) are
		not in _guarded_item_fields, so a change to them is not an edit."""
		before = _guard_before(items=[_guard_row("row-1", custom_pure_qty=1.0)])
		mr = _guard_mr(before=before, items=[_guard_row("row-1", custom_pure_qty=0.75)])
		mr_mod.guard_non_system_manager_field_edits(mr)  # Should not throw

	@patch.object(mr_mod.frappe, "get_roles", return_value=["System Manager"])
	def test_system_manager_may_change_the_alternative_item(self, mock_roles):
		before = _guard_before(items=[_guard_row("row-1", custom_alternative_item="A")])
		mr = _guard_mr(
			before=before, items=[_guard_row("row-1", custom_alternative_item="B")]
		)
		mr_mod.guard_non_system_manager_field_edits(mr)  # Should not throw

	@patch.object(mr_mod.frappe, "get_roles", return_value=["Stock User"])
	def test_submitted_request_is_guarded_too(self, mock_roles):
		"""Wired on before_update_after_submit as well: Required By is allow_on_submit, so
		Frappe alone would let it through on a submitted request."""
		from datetime import date

		before = _guard_before(
			workflow_state="Material Transferred",
			items=[_guard_row("row-1", schedule_date=date(2026, 11, 23))],
		)
		mr = _guard_mr(
			before=before,
			workflow_state="Material Transferred",
			items=[_guard_row("row-1", schedule_date="2026-11-30")],
		)
		with self.assertRaises(frappe.PermissionError) as ctx:
			mr_mod.guard_non_system_manager_field_edits(mr)
		self.assertIn("Required By", str(ctx.exception))

	@patch.object(mr_mod.frappe, "get_roles", return_value=["Stock User"])
	def test_item_code_change_throws(self, mock_roles):
		before = _guard_before(items=[_guard_row("row-1", item_code="A")])
		mr = _guard_mr(before=before, items=[_guard_row("row-1", item_code="B")])
		with self.assertRaises(frappe.PermissionError):
			mr_mod.guard_non_system_manager_field_edits(mr)

	@patch.object(mr_mod.frappe, "get_roles", return_value=["Stock User"])
	def test_pcs_change_throws(self, mock_roles):
		before = _guard_before(items=[_guard_row("row-1", pcs=1)])
		mr = _guard_mr(before=before, items=[_guard_row("row-1", pcs=5)])
		with self.assertRaises(frappe.PermissionError):
			mr_mod.guard_non_system_manager_field_edits(mr)

	@patch.object(mr_mod.frappe, "get_roles", return_value=["Stock User"])
	def test_company_change_throws(self, mock_roles):
		before = _guard_before(company="C1")
		mr = _guard_mr(before=before, company="C2")
		with self.assertRaises(frappe.PermissionError):
			mr_mod.guard_non_system_manager_field_edits(mr)

	@patch.object(mr_mod.frappe, "get_roles", return_value=["Stock User"])
	def test_material_request_type_change_throws(self, mock_roles):
		before = _guard_before(material_request_type="Manufacture")
		mr = _guard_mr(before=before, material_request_type="Purchase")
		with self.assertRaises(frappe.PermissionError):
			mr_mod.guard_non_system_manager_field_edits(mr)

	@patch.object(mr_mod.frappe, "get_roles", return_value=["Stock User"])
	def test_new_row_throws(self, mock_roles):
		before = _guard_before(items=[_guard_row("row-1")])
		mr = _guard_mr(before=before, items=[_guard_row("row-1"), _guard_row("row-2")])
		with self.assertRaises(frappe.PermissionError) as ctx:
			mr_mod.guard_non_system_manager_field_edits(mr)
		self.assertIn("new item", str(ctx.exception))

	@patch.object(mr_mod.frappe, "get_roles", return_value=["Stock User"])
	def test_deleted_row_throws(self, mock_roles):
		before = _guard_before(items=[_guard_row("row-1"), _guard_row("row-2")])
		mr = _guard_mr(before=before, items=[_guard_row("row-1")])
		with self.assertRaises(frappe.PermissionError) as ctx:
			mr_mod.guard_non_system_manager_field_edits(mr)
		self.assertIn("deleted", str(ctx.exception))


class TestGuardedItemFields(IntegrationTestCase):
	"""_guarded_item_fields: every Material Request Item field a user can type into, from the
	meta, so a custom field added later is locked without a code change."""

	@staticmethod
	def _df(fieldname, fieldtype="Data", read_only=0, label=None):
		return SimpleNamespace(
			fieldname=fieldname, fieldtype=fieldtype, read_only=read_only, label=label
		)

	def test_takes_editable_value_fields_only(self):
		meta = SimpleNamespace(
			fields=[
				self._df("item_code", "Link", label="Item Code"),
				self._df("qty", "Float", label="Quantity"),
				self._df("custom_alternative_item", "Link", label="Alternative Item"),
				# No label: falls back to the fieldname.
				self._df("custom_new_field", "Data"),
				self._df("item_name", "Data", read_only=1),
				self._df("custom_pure_qty", "Float", read_only=1),
				self._df("section_break_1", "Section Break"),
				self._df("column_break_1", "Column Break"),
				self._df("some_table", "Table"),
				self._df("custom_scan_alternate_item", "Data"),
			]
		)
		with patch.object(mr_mod.frappe, "get_meta", return_value=meta) as get_meta:
			fields = mr_mod._guarded_item_fields()

		get_meta.assert_called_once_with("Material Request Item")
		self.assertEqual(
			fields,
			{
				"item_code": ("Item Code", "Link"),
				"qty": ("Quantity", "Float"),
				"custom_alternative_item": ("Alternative Item", "Link"),
				"custom_new_field": ("custom_new_field", "Data"),
			},
		)


class TestGuardHookOrder(IntegrationTestCase):
	"""The guard must see only what the caller sent, so it runs before before_validate (which
	back-fills row warehouses and pure qty), and it is wired on update-after-submit too."""

	GUARD = "jewellery_erpnext.jewellery_erpnext.doc_events.material_request.guard_non_system_manager_field_edits"

	def _hooks(self, event):
		from jewellery_erpnext import hooks

		return hooks.doc_events["Material Request"][event]

	def test_guard_runs_before_before_validate(self):
		hooks = self._hooks("before_validate")
		self.assertIn(self.GUARD, hooks)
		self.assertLess(
			hooks.index(self.GUARD),
			hooks.index(
				"jewellery_erpnext.jewellery_erpnext.doc_events.material_request.before_validate"
			),
		)

	def test_guard_runs_before_the_after_submit_dispatch(self):
		hooks = self._hooks("before_update_after_submit")
		self.assertIn(self.GUARD, hooks)
		self.assertLess(
			hooks.index(self.GUARD),
			hooks.index(
				"jewellery_erpnext.jewellery_erpnext.doc_events.material_request.before_update_after_submit"
			),
		)


@patch("frappe.get_cached_value", return_value=_GEPL)
@patch(
	f"{_MR_BV}.get_variant_warehouse_map",
	return_value={"G": "Diamond Setting RSV - GEPL"},
)
class TestReservationWarehouseFromAlternativeItem(IntegrationTestCase):
	@patch("frappe.db.get_all", return_value=[["STONE-1", "G"]])
	def test_alternative_item_variant_routes_the_dummy_row(
		self, mock_items, mock_map, mock_cached
	):
		mr = _reservation_mr(items=[_reservation_row(None, alternative="STONE-1")])
		mr_before_validate.set_reservation_warehouse(mr)

		self.assertEqual(mr.set_warehouse, "Diamond Setting RSV - GEPL")
		self.assertEqual(mr.items[0].warehouse, "Diamond Setting RSV - GEPL")

	def test_dummy_row_without_alternative_is_left_alone(self, mock_map, mock_cached):
		mr = _reservation_mr(items=[_reservation_row(None)])
		mr_before_validate.set_reservation_warehouse(mr)

		self.assertIsNone(mr.set_warehouse)

	@patch("frappe.db.get_all", return_value=[["STONE-1", None]])
	def test_alternative_without_variant_is_left_alone(
		self, mock_items, mock_map, mock_cached
	):
		mr = _reservation_mr(items=[_reservation_row(None, alternative="STONE-1")])
		mr_before_validate.set_reservation_warehouse(mr)

		self.assertIsNone(mr.set_warehouse)

	@patch("frappe.db.get_all", return_value=[["STONE-1", "G"]])
	def test_target_replaces_an_existing_warehouse(
		self, mock_items, mock_map, mock_cached
	):
		# What the desk form's Alternative Item trigger relies on.
		mr = _reservation_mr(
			set_warehouse="Waxing RSV - GEPL",
			items=[_reservation_row(None, alternative="STONE-1")],
		)

		self.assertEqual(
			mr_before_validate.get_reservation_target(mr), "Diamond Setting RSV - GEPL"
		)


@patch("frappe.get_cached_value", return_value=_GEPL)
@patch(
	f"{_MR_BV}.get_variant_warehouse_map",
	return_value={"G": "Diamond Setting RSV - GEPL"},
)
@patch("frappe.db.get_all", return_value=[["STONE-1", "G"]])
class TestValidateAlternativeItemWarehouse(IntegrationTestCase):
	def _mr(self, before_warehouse, warehouse, alternative="STONE-1", is_new=False):
		mr = _reservation_mr(
			set_warehouse=warehouse,
			items=[_reservation_row(None, alternative=alternative)],
		)
		mr.is_new = lambda: is_new
		mr.get_doc_before_save = lambda: SimpleNamespace(set_warehouse=before_warehouse)
		return mr

	def test_throws_on_mismatching_change(self, *mocks):
		mr = self._mr("Diamond Setting RSV - GEPL", "Waxing RSV - GEPL")

		with patch("frappe.get_roles", return_value=["Stock User"]):
			with self.assertRaises(frappe.ValidationError):
				mr_before_validate.validate_alternative_item_warehouse(mr)

	def test_system_manager_may_override(self, *mocks):
		mr = self._mr("Diamond Setting RSV - GEPL", "Waxing RSV - GEPL")

		with patch("frappe.get_roles", return_value=["System Manager"]):
			mr_before_validate.validate_alternative_item_warehouse(mr)

	def test_allows_the_matching_warehouse(self, *mocks):
		mr = self._mr("Waxing RSV - GEPL", "Diamond Setting RSV - GEPL")
		mr_before_validate.validate_alternative_item_warehouse(mr)

	def test_unchanged_warehouse_is_not_checked(self, *mocks):
		mr = self._mr("Waxing RSV - GEPL", "Waxing RSV - GEPL")
		mr_before_validate.validate_alternative_item_warehouse(mr)

	def test_no_alternative_item_is_not_checked(self, *mocks):
		mr = self._mr(
			"Diamond Setting RSV - GEPL", "Waxing RSV - GEPL", alternative=None
		)
		mr_before_validate.validate_alternative_item_warehouse(mr)

	def test_new_request_is_not_checked(self, *mocks):
		mr = self._mr(None, "Waxing RSV - GEPL", is_new=True)
		mr_before_validate.validate_alternative_item_warehouse(mr)


@patch(_MR_BV + ".prefetch_purity_percentages")
class TestCompanyPureGoldSwitch(IntegrationTestCase):
	"""Company "Calculate Pure Gold Qty" unticked: metal rows skip the Pure Gold Item."""

	@patch("frappe.db.get_value", return_value=None)
	def test_unticked_saves_metal_rows_and_keeps_totals(
		self, mock_get_value, _prefetch
	):
		mr = _totals_mr(
			[
				_totals_row(qty=1.008, pcs="1", variant="M", item_code="M-G-24KT"),
				_totals_row(qty=0.5, pcs="2"),
			]
		)
		mr.company = "HALLMARK-CO"
		mr.items[0].custom_pure_qty = 3  # a client-supplied value must not survive
		with patch.object(
			mr_before_validate, "skip_pure_gold_calculation", return_value=True
		) as skip:
			mr_before_validate.update_pure_qty(mr)
		skip.assert_called_once_with("HALLMARK-CO")
		mock_get_value.assert_not_called()  # no Manufacturing Setting lookup
		self.assertEqual(mr.items[0].custom_pure_qty, 0)
		self.assertAlmostEqual(mr.custom_total_quantity, 1.508, places=3)
		self.assertEqual(mr.custom_total_pcs, 3)

	@patch("frappe.db.get_value", return_value=None)
	def test_ticked_still_needs_the_pure_gold_item(self, _get_value, _prefetch):
		mr = _totals_mr([_totals_row(qty=1.008, variant="M", item_code="M-G-24KT")])
		mr.company = "HALLMARK-CO"
		with patch.object(
			mr_before_validate, "skip_pure_gold_calculation", return_value=False
		), self.assertRaises(frappe.ValidationError) as ctx:
			mr_before_validate.update_pure_qty(mr)
		self.assertIn("Select Manufacturer", str(ctx.exception))

	def test_unticked_prefetches_nothing(self, mock_prefetch):
		mr = _totals_mr([_totals_row(qty=1.0, variant="M", item_code="M-G-24KT")])
		mr.company = "HALLMARK-CO"
		with patch.object(
			mr_before_validate, "skip_pure_gold_calculation", return_value=True
		):
			mr_before_validate.update_pure_qty(mr)
		self.assertEqual(list(mock_prefetch.call_args[0][0]), [])
