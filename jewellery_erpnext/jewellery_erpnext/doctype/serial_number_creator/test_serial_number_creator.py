# Copyright (c) 2024, Nirali and Contributors
# See license.txt

from decimal import ROUND_HALF_UP, Decimal
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation.manufacturing_operation import (
	_resolve_operation_minutes,
	_snc_se_detail_maps,
	_stone_se_rate,
	resolve_target_item_code,
)
from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation.test_manufacturing_operation import (
	dir_for_issue,
	dir_for_receive,
	mop_log_creation,
	scan_mwo_eir,
)
from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_work_order.test_manufacturing_work_order import (
	create_pmo,
)
from jewellery_erpnext.jewellery_erpnext.doctype.serial_number_creator.serial_number_creator import (
	_active_sres_for,
	_allocate_pcs_across_rows,
	_allocate_qty_across_warehouses,
	_get_source_raw_materials,
	_physical_batch_qty,
	_pick_source_warehouse,
	_reserved_source_rows,
	_reserved_warehouse_caps,
	_sed_attributes_for,
	_sre_reserves_batch,
	_validate_stone_pcs_conserved,
	_warehouse_has_batch_stock,
	calulate_id_wise_sum_up,
	split_source_rows_by_reservation,
	to_prepare_data_for_make_mnf_stock_entry,
	validate_qty,
)

_SNC_MODULE = "jewellery_erpnext.jewellery_erpnext.doctype.serial_number_creator.serial_number_creator"
_MOP_MODULE = "jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation.manufacturing_operation"


class TestSerialNumberCreator(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def setUp(self):
		self.doc = frappe.new_doc("Serial Number Creator")
		self.doc.type = "Manufacturing"
		self.doc.company = "Test_Company"
		self.branch = frappe.get_value("Branch", {"branch_name": "Test Branch"}, "name")
		return super().setUp()

	def test_serial_number_creator(self):
		snc = create_snc(self)
		snc.submit()
		se = frappe.get_doc("Stock Entry", {"custom_serial_number_creator": snc.name})
		self.assertEqual(snc.name, se.custom_serial_number_creator)
		self.assertEqual("Manufacture", se.stock_entry_type)
		for idx in range(len(snc.source_table)):
			src = snc.source_table[idx]
			sed = se.items[idx]
			self.assertEqual(src.s_warehouse, sed.s_warehouse)
			self.assertEqual(src.row_material, sed.item_code)
			self.assertEqual(src.qty, sed.qty)
			self.assertEqual(src.batch_no, sed.batch_no)

		sn = frappe.get_doc("Serial No", snc.fg_serial_no)
		self.assertEqual(sn.name, snc.fg_serial_no)
		self.assertEqual(sn.custom_bom_no, snc.fg_bom)
		self.assertEqual(sn.reference_name, se.name)

	def test_validate_qty_valid_quantity(self):
		self.doc.append(
			"fg_details", {"row_material": "ITEM-001", "qty": 5.5, "uom": "kg"}
		)

		try:
			validate_qty(self.doc)
		except frappe.exceptions.ValidationError:
			self.fail("validate_qty() raised ValidationError with valid quantity")

	def test_calculate_id_wise_sum_up_multiple_fg_rows(self):
		self.doc.append(
			"fg_details", {"row_material": "ITEM-001", "id": 1, "qty": 2.5, "uom": "kg"}
		)
		self.doc.append(
			"fg_details", {"row_material": "ITEM-001", "id": 2, "qty": 2.5, "uom": "kg"}
		)

		self.doc.append(
			"source_table", {"row_material": "ITEM-001", "qty": 5.0, "uom": "kg"}
		)

		try:
			calulate_id_wise_sum_up(self.doc)
		except frappe.exceptions.ValidationError:
			self.fail("calulate_id_wise_sum_up() raised error with correct sum")

	def test_calculate_id_wise_sum_up_mismatch(self):
		self.doc.append(
			"fg_details", {"row_material": "ITEM-001", "id": 1, "qty": 2.5, "uom": "kg"}
		)

		self.doc.append(
			"source_table", {"row_material": "ITEM-001", "qty": 3.5, "uom": "kg"}
		)

		with self.assertRaises(frappe.exceptions.ValidationError):
			calulate_id_wise_sum_up(self.doc)

	def test_calculate_id_wise_sum_decimal_precision(self):
		self.doc.append(
			"fg_details",
			{"row_material": "ITEM-001", "id": 1, "qty": 2.5555, "uom": "kg"},
		)

		rounded_qty = float(
			Decimal(str(2.5555)).quantize(Decimal("0.000"), rounding=ROUND_HALF_UP)
		)

		self.doc.append(
			"source_table",
			{"row_material": "ITEM-001", "qty": rounded_qty, "uom": "kg"},
		)

		try:
			calulate_id_wise_sum_up(self.doc)
		except frappe.exceptions.ValidationError:
			self.fail("calulate_id_wise_sum_up() raised error with rounded quantities")

	def test_get_bom_summary_with_fg_bom(self):
		self.doc.fg_bom = (
			"BOM-TEST-001" if frappe.db.exists("BOM", "BOM-TEST-001") else None
		)

		if self.doc.fg_bom:
			summary = self.doc.get_bom_summary()
			self.assertIsNotNone(summary)
			self.assertIn("item_code", summary or "")

	def test_get_bom_summary_with_design_id_bom(self):
		self.doc.fg_bom = None
		self.doc.design_id_bom = (
			"BOM-TEST-001" if frappe.db.exists("BOM", "BOM-TEST-001") else None
		)

		if self.doc.design_id_bom:
			summary = self.doc.get_bom_summary()
			self.assertIsNotNone(summary)

	def test_get_serial_summary_structure(self):
		try:
			if self.doc.fg_serial_no:
				result = self.doc.get_serial_summary()
				self.assertIsNotNone(result)
		except Exception:
			pass

	def test_fg_details_row_structure(self):
		self.doc.append(
			"fg_details",
			{
				"row_material": "ITEM-001",
				"id": 1,
				"batch_no": "BATCH-001",
				"qty": 5.5,
				"uom": "kg",
				"gross_wt": 5.5,
				"inventory_type": "Stock",
				"pcs": 1,
			},
		)

		row = self.doc.fg_details[0]
		self.assertEqual(row.row_material, "ITEM-001")
		self.assertEqual(row.id, 1)
		self.assertEqual(row.batch_no, "BATCH-001")
		self.assertEqual(row.qty, 5.5)
		self.assertEqual(row.uom, "kg")

	def test_source_table_row_structure(self):
		self.doc.append(
			"source_table",
			{"row_material": "ITEM-001", "qty": 10.0, "uom": "kg", "pcs": 2},
		)

		row = self.doc.source_table[0]
		self.assertEqual(row.row_material, "ITEM-001")
		self.assertEqual(row.qty, 10.0)
		self.assertEqual(row.uom, "kg")
		self.assertEqual(row.pcs, 2)

	def test_serial_no_creator_document_fields(self):
		self.doc.type = "Manufacturing"
		self.doc.manufacturing_work_order = "MWO-001"
		self.doc.parent_manufacturing_order = "PMO-001"
		self.doc.company = "Test Company"

		self.assertEqual(self.doc.type, "Manufacturing")
		self.assertEqual(self.doc.manufacturing_work_order, "MWO-001")
		self.assertEqual(self.doc.parent_manufacturing_order, "PMO-001")

	def test_empty_fg_details(self):
		self.assertEqual(len(self.doc.fg_details), 0)

		try:
			validate_qty(self.doc)
		except frappe.exceptions.ValidationError:
			self.fail("validate_qty() should not fail with empty fg_details")

	def test_validate_qty_empty_source_table_with_work_order(self):
		self.doc.manufacturing_work_order = "MWO-001"
		self.assertEqual(len(self.doc.source_table), 0)

		with self.assertRaises(frappe.exceptions.ValidationError):
			validate_qty(self.doc)

	def test_validate_qty_with_work_order_and_source_table(self):
		self.doc.manufacturing_work_order = "MWO-001"
		self.doc.append(
			"source_table", {"row_material": "ITEM-001", "qty": 5.0, "uom": "kg"}
		)
		self.doc.append(
			"fg_details", {"row_material": "ITEM-001", "qty": 5.0, "uom": "kg"}
		)

		try:
			validate_qty(self.doc)
		except frappe.exceptions.ValidationError:
			self.fail(
				"validate_qty() should not fail with valid source_table and fg_details"
			)

	def test_decimal_quantity_handling(self):
		quantities = [0.5, 1.25, 2.333, 5.9999]

		for qty in quantities:
			test_doc = frappe.new_doc("Serial Number Creator")
			test_doc.append(
				"fg_details", {"row_material": f"ITEM-{qty}", "qty": qty, "uom": "kg"}
			)

			self.assertEqual(test_doc.fg_details[0].qty, qty)

	def tearDown(self):
		return super().tearDown()


def create_snc(self):
	pmo = create_pmo(self)
	mwo_list = frappe.get_all(
		"Manufacturing Work Order",
		filters={"manufacturing_order": pmo.name},
		fields=["name", "department", "manufacturing_order"],
	)
	serial_no_mwo = None
	mr_list = frappe.get_all(
		"Material Request",
		filters={
			"manufacturing_order": mwo_list[0].manufacturing_order,
			"docstatus": 0,
		},
		pluck="name",
	)
	for row in mwo_list:
		if row.department == "Manufacturing Plan & Management - T":
			mwo = frappe.get_doc("Manufacturing Work Order", row.name)
			mwo.submit()
			mo_man = frappe.get_last_doc(
				"Manufacturing Operation",
				filters={"manufacturing_work_order": mwo.name},
			)

			if mr_list:
				mop_log_creation(mr_list[0], mo_man)
				mop_log_creation(mr_list[1], mo_man)

			dir_issue = dir_for_issue(
				"Manufacturing Plan & Management - T", "Waxing - T", mo_man
			)
			mo_man.reload()

			mo_wax = frappe.get_last_doc("Manufacturing Operation")

			dir_for_receive(dir_issue)

			eir_issue = frappe.new_doc("Employee IR")
			eir_issue.company = "Test_Company"
			eir_issue.department = "Waxing - T"
			eir_issue.operation = "Wax Pull Out"
			eir_issue.employee = "HR-EMP-00002"
			eir_issue.manufacturer = "Shubh"
			eir_issue.scan_mwo = mo_wax.manufacturing_work_order
			scan_mwo_eir(eir_issue)
			eir_issue.save()
			eir_issue.submit()

			eir_receive = frappe.new_doc("Employee IR")
			eir_receive.company = "Test_Company"
			eir_receive.department = "Waxing - T"
			eir_receive.type = "Receive"
			eir_receive.operation = "Wax Pull out"
			eir_receive.employee = "HR-EMP-00002"
			eir_receive.manufacturer = "Shubh"
			eir_receive.scan_mwo = mo_wax.manufacturing_work_order
			scan_mwo_eir(eir_receive)
			eir_receive.save()
			eir_receive.employee_ir_operations[
				0
			].received_gross_wt = eir_receive.employee_ir_operations[0].gross_wt
			eir_receive.submit()

			mo_wax.reload()

			mo_wax1 = frappe.get_last_doc("Manufacturing Operation")

			dir_issue = dir_for_issue("Waxing - T", "Tagging - T", mo_wax1)
			mo_wax1.reload()

			mo_tag = frappe.get_last_doc("Manufacturing Operation")
			dir_for_receive(dir_issue)
			mo_tag.reload()

		elif row.department == "Serial Number - T":
			serial_no_mwo = row

	mwo_serial_no = frappe.get_doc("Manufacturing Work Order", serial_no_mwo.name)
	mwo_serial_no.submit()

	return frappe.get_last_doc("Serial Number Creator")


class TestWarehouseHasBatchStockGuard(IntegrationTestCase):
	"""Regression for BatchNegativeStockError on Serial Number Creator submit.

	When an item has several active Stock Reservation Entries in different
	warehouses (e.g. 0.005 in Model Making WO and 5.203 in Waxing WO), the SRE
	warehouse-capture loop must NOT adopt a warehouse where the batch has no
	stock — otherwise the auto-created Manufacture Stock Entry consumes the batch
	from the wrong warehouse and submit fails with BatchNegativeStockError.

	These tests exercise the guard in isolation (no fixtures required).
	"""

	@classmethod
	def setUpClass(cls):
		pass

	@patch(f"{_SNC_MODULE}.get_batch_qty")
	def test_skips_warehouse_without_batch_stock(self, mock_get_batch_qty):
		mock_get_batch_qty.return_value = 0.0
		self.assertFalse(
			_warehouse_has_batch_stock(
				"M-G-18KT-75.4-Y", "KG2F054-MGL18754Y0-F874H", "Model Making WO - KGJPL"
			)
		)
		# Must query *physical* stock (ignore_reserved_stock=True): the batch being
		# consumed is itself reserved, and the negative-stock validator checks
		# physical qty, so reserved stock must not be subtracted here.
		mock_get_batch_qty.assert_called_once_with(
			"KG2F054-MGL18754Y0-F874H",
			"Model Making WO - KGJPL",
			"M-G-18KT-75.4-Y",
			ignore_reserved_stock=True,
		)

	@patch(f"{_SNC_MODULE}.get_batch_qty")
	def test_keeps_warehouse_with_batch_stock(self, mock_get_batch_qty):
		mock_get_batch_qty.return_value = 5.203
		self.assertTrue(
			_warehouse_has_batch_stock(
				"M-G-18KT-75.4-Y", "KG2F054-MGL18754Y0-F874H", "Waxing WO - KGJPL"
			)
		)

	@patch(f"{_SNC_MODULE}.get_batch_qty")
	def test_no_batch_is_allowed_without_querying_stock(self, mock_get_batch_qty):
		# A row without a batch has nothing to validate; do not query stock.
		self.assertTrue(
			_warehouse_has_batch_stock("M-G-18KT-75.4-Y", None, "Waxing WO - KGJPL")
		)
		mock_get_batch_qty.assert_not_called()


class TestSREReservesBatch(IntegrationTestCase):
	"""Each SRE reserves a specific batch; PRIORITY 1 must only adopt/cancel the
	SRE that reserves the current row's batch. Without this, the first batch row
	swallows every SRE for the item and later batch rows fall back to a stale
	warehouse -> BatchNegativeStockError (the -0.005 KG2F061 case).
	"""

	@classmethod
	def setUpClass(cls):
		pass

	@patch(f"{_SNC_MODULE}.frappe.get_all")
	def test_matches_when_batch_in_sre_children(self, mock_get_all):
		mock_get_all.return_value = ["KG2F061-MGL18754Y0-24H0B"]
		self.assertTrue(
			_sre_reserves_batch("MAT-SRE-2026-79547", "KG2F061-MGL18754Y0-24H0B")
		)

	@patch(f"{_SNC_MODULE}.frappe.get_all")
	def test_does_not_match_other_batch(self, mock_get_all):
		# SRE 79554 reserves KG2F054, so it must NOT match the KG2F061 row.
		mock_get_all.return_value = ["KG2F054-MGL18754Y0-F874H"]
		self.assertFalse(
			_sre_reserves_batch("MAT-SRE-2026-79554", "KG2F061-MGL18754Y0-24H0B")
		)

	@patch(f"{_SNC_MODULE}.frappe.get_all")
	def test_qty_based_sre_matches_any_batch(self, mock_get_all):
		# Qty-based SRE has no Serial and Batch Entry children -> item-level match.
		mock_get_all.return_value = []
		self.assertTrue(_sre_reserves_batch("MAT-SRE-QTY", "KG2F061-MGL18754Y0-24H0B"))


class TestPhysicalBatchQty(IntegrationTestCase):
	"""``_physical_batch_qty`` must query PHYSICAL stock (ignore_reserved_stock=True),
	round to 3, and never crash on non-batch lines or backend errors.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	@patch(f"{_SNC_MODULE}.get_batch_qty")
	def test_queries_physical_stock_rounded(self, mock_get_batch_qty):
		mock_get_batch_qty.return_value = 0.7040004
		self.assertEqual(
			_physical_batch_qty(
				"D-NT-RO-6B-+7-7.5",
				"GE2D075-DNTROX6G00G05-16",
				"Diamond Setting WO - GEPL",
			),
			0.704,
		)
		mock_get_batch_qty.assert_called_once_with(
			"GE2D075-DNTROX6G00G05-16",
			"Diamond Setting WO - GEPL",
			"D-NT-RO-6B-+7-7.5",
			ignore_reserved_stock=True,
		)

	@patch(f"{_SNC_MODULE}.get_batch_qty")
	def test_non_batch_returns_zero_without_query(self, mock_get_batch_qty):
		self.assertEqual(_physical_batch_qty("D-NT-RO-6B-+7-7.5", None, "WH-A"), 0.0)
		mock_get_batch_qty.assert_not_called()

	@patch(f"{_SNC_MODULE}.get_batch_qty", side_effect=Exception("boom"))
	def test_backend_error_returns_zero(self, _mock):
		self.assertEqual(_physical_batch_qty("D-NT-RO-6B-+7-7.5", "B1", "WH-A"), 0.0)


class TestPickSourceWarehouse(IntegrationTestCase):
	"""``_pick_source_warehouse`` returns the first candidate that physically covers
	the full requested qty. This is the guard that stops Serial Number Creator from
	adopting a stale reservation warehouse holding only partial stock.

	Live bug reproduced by ``test_falls_through_when_first_warehouse_partial``: batch
	GE2D075-DNTROX6G00G05-16 had 0.704 in "Diamond Setting WO - GEPL" (a Delivered
	SRE) but the full 0.72 in "Tagging WO - GEPL" (the live reservation). Picking the
	0.704 warehouse drove the Manufacture entry to -0.016.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	def test_empty_candidates_returns_none(self):
		self.assertIsNone(
			_pick_source_warehouse(
				"D-NT-RO-6B-+7-7.5", "GE2D075-DNTROX6G00G05-16", 0.72, []
			)
		)

	@patch(f"{_SNC_MODULE}._physical_batch_qty")
	def test_non_batch_returns_first_candidate(self, mock_phys):
		wh = _pick_source_warehouse("M-G-22KT-91.9-Y", None, 5.0, ["WH-A", "WH-B"])
		self.assertEqual(wh, "WH-A")
		mock_phys.assert_not_called()

	@patch(f"{_SNC_MODULE}._physical_batch_qty")
	def test_first_covering_candidate_chosen(self, mock_phys):
		# Original source_table warehouse covers the full qty -> healthy path, the
		# SRE warehouse is never even checked.
		mock_phys.return_value = 0.72
		wh = _pick_source_warehouse(
			"D-NT-RO-6B-+7-7.5",
			"GE2D075-DNTROX6G00G05-16",
			0.72,
			["Tagging WO - GEPL", "Diamond Setting WO - GEPL"],
		)
		self.assertEqual(wh, "Tagging WO - GEPL")
		mock_phys.assert_called_once()

	@patch(f"{_SNC_MODULE}._physical_batch_qty")
	def test_falls_through_when_first_warehouse_partial(self, mock_phys):
		physical = {
			"Diamond Setting WO - GEPL": 0.704,
			"Tagging WO - GEPL": 0.72,
		}
		mock_phys.side_effect = lambda item, batch, wh: physical[wh]
		wh = _pick_source_warehouse(
			"D-NT-RO-6B-+7-7.5",
			"GE2D075-DNTROX6G00G05-16",
			0.72,
			["Diamond Setting WO - GEPL", "Tagging WO - GEPL"],
		)
		self.assertEqual(wh, "Tagging WO - GEPL")

	@patch(f"{_SNC_MODULE}._physical_batch_qty", return_value=0.5)
	def test_none_when_no_candidate_covers(self, _mock):
		self.assertIsNone(
			_pick_source_warehouse(
				"D-NT-RO-6B-+7-7.5",
				"GE2D075-DNTROX6G00G05-16",
				0.72,
				["Diamond Setting WO - GEPL", "Tagging WO - GEPL"],
			)
		)

	@patch(f"{_SNC_MODULE}._physical_batch_qty", return_value=0.7199)
	def test_within_tolerance_accepted(self, _mock):
		# 0.7199 + TOLERANCE (0.0001) >= 0.72 -> accepted.
		wh = _pick_source_warehouse(
			"D-NT-RO-6B-+7-7.5",
			"GE2D075-DNTROX6G00G05-16",
			0.72,
			["Tagging WO - GEPL"],
		)
		self.assertEqual(wh, "Tagging WO - GEPL")


class TestSNCSeDetailMaps(IntegrationTestCase):
	"""``_snc_se_detail_maps`` re-derives per-item rate and inventory type from the
	Manufacture SE, so the SNC-created FG BOM can set ``is_customer_item`` (the
	aggregated fg_details rows don't carry inventory_type). Regression: without the
	inventory-type map, is_customer_item was always 0 on SNC-created BOMs even though
	the Manufacture SE showed the material as Customer Goods.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	@patch(f"{_MOP_MODULE}.frappe.db.sql")
	def test_customer_goods_and_rate_maps(self, mock_sql):
		# One row per (item, lane). MySQL IFNULL(inventory_type = 'Customer Goods', 0) yields 1/0.
		mock_sql.return_value = [
			frappe._dict(
				item_code="D-CG", is_customer_goods=1, qty=1.0, pcs=4, amount=0.0
			),
			frappe._dict(
				item_code="M-REG", is_customer_goods=0, qty=2.0, pcs=0, amount=9000.0
			),
			frappe._dict(
				item_code="M-MIX", is_customer_goods=1, qty=0.12, pcs=0, amount=0.0
			),
			frappe._dict(
				item_code="M-MIX",
				is_customer_goods=0,
				qty=7.862,
				pcs=0,
				amount=7.862 * 7000,
			),
		]
		rate_map, inv_map, lane_map = _snc_se_detail_maps("MAT-STE-TEST")

		self.assertEqual(rate_map["D-CG"], 0.0)
		self.assertEqual(rate_map["M-REG"], 4500.0)
		self.assertAlmostEqual(rate_map["M-MIX"], 7.862 * 7000 / 7.982)
		# Any Customer-Goods batch -> "Customer Goods"; otherwise "Regular Stock".
		self.assertEqual(inv_map["D-CG"], "Customer Goods")
		self.assertEqual(inv_map["M-REG"], "Regular Stock")
		self.assertEqual(inv_map["M-MIX"], "Customer Goods")
		# ...but the lanes stay apart, so the FG BOM can flag only the customer's share.
		self.assertEqual(lane_map["M-MIX"]["Customer Goods"].qty, 0.12)
		self.assertEqual(lane_map["M-MIX"]["Regular Stock"].qty, 7.862)
		self.assertAlmostEqual(lane_map["M-MIX"]["Regular Stock"].rate, 7000.0)
		self.assertEqual(lane_map["D-CG"]["Customer Goods"].pcs, 4)

	@patch(f"{_MOP_MODULE}.frappe.db.sql")
	def test_only_consumed_rows_are_read(self, mock_sql):
		"""F27: the produce rows -- the finished piece, or scrap booked back as the same metal item
		-- must not be averaged into a consumed item's rate or ownership."""
		mock_sql.return_value = []
		_snc_se_detail_maps("MAT-STE-TEST")
		query = " ".join(mock_sql.call_args.args[0].split())
		self.assertIn("IFNULL(s_warehouse, '') != ''", query)
		self.assertIn("is_finished_item = 0", query)
		self.assertIn("GROUP BY item_code, is_customer_goods", query)

	@patch(f"{_MOP_MODULE}.frappe.db.sql")
	def test_empty_se_returns_empty_maps(self, mock_sql):
		mock_sql.return_value = []
		rate_map, inv_map, lane_map = _snc_se_detail_maps("MAT-STE-EMPTY")
		self.assertEqual(rate_map, {})
		self.assertEqual(inv_map, {})
		self.assertEqual(lane_map, {})


class TestResolveTargetItemCode(IntegrationTestCase):
	"""``resolve_target_item_code`` is the single source of truth for which item a
	Serial Number Creator's FG BOM/operations are for -- used both to scope the
	Manufacturing Operation query in ``to_prepare_data_for_make_mnf_stock_entry`` and
	to pick ``bom_doc`` in ``create_finished_goods_bom``, so the two can never
	silently disagree about which item they mean. Regression: before this existed,
	the Manufacturing Operation query was scoped to the whole Parent Manufacturing
	Order only, pulling in operations for unrelated items/routes.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	@patch(f"{_MOP_MODULE}.frappe.db.get_value")
	def test_uses_new_item_when_set(self, mock_get_value):
		doc = frappe._dict(new_item="ITEM-A", design_id_bom="BOM-X")
		self.assertEqual(resolve_target_item_code(doc), "ITEM-A")
		mock_get_value.assert_not_called()

	@patch(f"{_MOP_MODULE}.frappe.db.get_value")
	def test_falls_back_to_design_bom_item_when_no_new_item(self, mock_get_value):
		mock_get_value.return_value = "ITEM-B"
		doc = frappe._dict(new_item=None, design_id_bom="BOM-X")
		self.assertEqual(resolve_target_item_code(doc), "ITEM-B")
		mock_get_value.assert_called_once_with("BOM", "BOM-X", "item")

	def test_returns_none_when_neither_set(self):
		doc = frappe._dict(new_item=None, design_id_bom=None)
		self.assertIsNone(resolve_target_item_code(doc))


class TestResolveOperationMinutes(IntegrationTestCase):
	"""``_resolve_operation_minutes`` tolerates a stale/zero ``total_minutes`` header
	on a Manufacturing Operation by refetching it, then falling back to summing its
	Time Log child rows. Regression: ``create_finished_goods_bom`` used to trust the
	header value as-is, so a stale/zero header meant every row in the new BOM's
	Operations table showed the flat 0.01 fallback instead of the real time.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	@patch(f"{_MOP_MODULE}.frappe.db.get_value")
	def test_returns_header_value_when_nonzero(self, mock_get_value):
		self.assertEqual(_resolve_operation_minutes("MOP-1", 45), 45)
		mock_get_value.assert_not_called()

	@patch(f"{_MOP_MODULE}.frappe.db.sql")
	@patch(f"{_MOP_MODULE}.frappe.db.get_value")
	def test_refetches_header_when_zero_then_uses_it(self, mock_get_value, mock_sql):
		mock_get_value.return_value = 30
		self.assertEqual(_resolve_operation_minutes("MOP-1", 0), 30)
		mock_sql.assert_not_called()

	@patch(f"{_MOP_MODULE}.frappe.db.sql")
	@patch(f"{_MOP_MODULE}.frappe.db.get_value")
	def test_falls_back_to_time_log_sum_when_header_still_zero(
		self, mock_get_value, mock_sql
	):
		mock_get_value.return_value = 0
		mock_sql.return_value = [[52.5]]
		self.assertEqual(_resolve_operation_minutes("MOP-1", 0), 52.5)

	@patch(f"{_MOP_MODULE}.frappe.db.sql")
	@patch(f"{_MOP_MODULE}.frappe.db.get_value")
	def test_returns_zero_when_nothing_found(self, mock_get_value, mock_sql):
		mock_get_value.return_value = None
		mock_sql.return_value = [[0]]
		self.assertEqual(_resolve_operation_minutes("MOP-1", 0), 0)

	@patch(f"{_MOP_MODULE}.frappe.db.get_value")
	def test_returns_zero_without_query_when_no_mop_name(self, mock_get_value):
		self.assertEqual(_resolve_operation_minutes(None, 0), 0)
		mock_get_value.assert_not_called()


class TestToPrepareDataOperationScoping(IntegrationTestCase):
	"""``to_prepare_data_for_make_mnf_stock_entry``'s Manufacturing Operation query used
	to scope only by manufacturing_order (the whole Parent Manufacturing Order),
	pulling in operations for unrelated items/routes under the same PMO. Regression:
	confirmed on a live record where this pulled in 16 Manufacturing Operations across
	unrelated departments instead of just the ones for the item actually being
	finished. With an empty source_table, row_data stays empty and the function
	returns right after building operation_data, so this exercises the real filter
	construction without needing the rest of the (heavy, locking/Bin-touching) function.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	@staticmethod
	def _mock_get_all(mop_calls):
		# The function also fetches wo_list ("Manufacturing Work Order") after building
		# operation_data, to mark those work orders Completed -- give it a nonexistent
		# name (harmless no-op update on the real, unmocked set_values_in_bulk) rather
		# than [] (an empty SQL "IN ()" clause is invalid and unrelated to what's under
		# test here).
		def _inner(doctype, *args, **kwargs):
			if doctype == "Manufacturing Operation":
				mop_calls.append(args[0] if args else kwargs.get("filters"))
				return []
			if doctype == "Manufacturing Work Order":
				return ["MWO-NONEXISTENT"]
			return []

		return _inner

	@patch(f"{_SNC_MODULE}.frappe.get_all")
	@patch(f"{_SNC_MODULE}.frappe.db.get_value")
	def test_filters_by_item_code_when_resolvable(self, mock_get_value, mock_get_all):
		mock_get_value.return_value = (
			"PMO-1"  # Manufacturing Work Order -> manufacturing_order
		)
		mop_calls = []
		mock_get_all.side_effect = self._mock_get_all(mop_calls)
		doc = frappe._dict(
			source_table=[],
			manufacturing_work_order="MWO-1",
			new_item="ITEM-A",
			design_id_bom="BOM-X",
		)

		to_prepare_data_for_make_mnf_stock_entry(doc)

		self.assertEqual(len(mop_calls), 1)
		filters = mop_calls[0]
		self.assertEqual(filters.get("manufacturing_order"), "PMO-1")
		self.assertEqual(filters.get("item_code"), "ITEM-A")

	@patch(f"{_SNC_MODULE}.frappe.get_all")
	@patch(f"{_SNC_MODULE}.frappe.db.get_value")
	def test_falls_back_to_pmo_only_when_item_unresolvable(
		self, mock_get_value, mock_get_all
	):
		mock_get_value.return_value = "PMO-1"
		mop_calls = []
		mock_get_all.side_effect = self._mock_get_all(mop_calls)
		doc = frappe._dict(
			source_table=[],
			manufacturing_work_order="MWO-1",
			new_item=None,
			design_id_bom=None,
		)

		to_prepare_data_for_make_mnf_stock_entry(doc)

		self.assertEqual(len(mop_calls), 1)
		filters = mop_calls[0]
		self.assertEqual(filters.get("manufacturing_order"), "PMO-1")
		self.assertNotIn("item_code", filters)


class TestStoneSeRate(IntegrationTestCase):
	"""``_stone_se_rate`` fills diamond/gemstone se_rate from the Item's maintained
	valuation_rate when the qty-weighted consumed rate is 0. Regression: diamond/
	gemstone se_rate was blank whenever the Manufacture SE basic_rate was 0 (the
	common case, since custom_metal_rate is metal-only).
	"""

	@classmethod
	def setUpClass(cls):
		pass

	def test_consumed_rate_wins_when_present(self):
		self.assertEqual(_stone_se_rate(4500.0, 1.0), 4500.0)

	def test_falls_back_to_valuation_when_rate_zero(self):
		self.assertEqual(_stone_se_rate(0.0, 25.5), 25.5)

	def test_falls_back_when_rate_none(self):
		self.assertEqual(_stone_se_rate(None, 25.5), 25.5)

	def test_zero_when_neither_available(self):
		self.assertEqual(_stone_se_rate(0.0, 0.0), 0.0)
		self.assertEqual(_stone_se_rate(None, None), 0.0)


# ── Warehouse-split source rows ────────────────────────────────────────────────
#
# Live case behind the whole group: SNC 7e4huirltd, batch None2F074-MGL22919Y0-01VO7
# of M-G-22KT-91.9-Y. The job reserved 3.557 in "Waxing WO - KGJPL" and 0.02 in
# "Model Making WO - KGJPL" — 3.577 total, exactly the source row qty — but the single
# source row demanded all 3.577 from one warehouse and submit threw. The same batch also
# sits in four other warehouses (Casting MSL WH 1: 6.35, Model Making RM: 5.0, Assembly
# MSL WH 14: 4.98, Waxing RM: 1.763) reserved for OTHER jobs, which must never be drawn on.

_LIVE_BATCH = "None2F074-MGL22919Y0-01VO7"
_LIVE_ITEM = "M-G-22KT-91.9-Y"
_WAXING = "Waxing WO - KGJPL"
_MODEL_MAKING = "Model Making WO - KGJPL"


class TestAllocateQtyAcrossWarehouses(IntegrationTestCase):
	"""Greedy split of a row qty over the warehouses this job has reserved."""

	@classmethod
	def setUpClass(cls):
		pass

	def test_live_case_splits_across_two_warehouses(self):
		caps = [(_WAXING, 3.557, ["a"]), (_MODEL_MAKING, 0.02, ["b"])]
		allocs = _allocate_qty_across_warehouses(3.577, caps)
		self.assertEqual(allocs, [(_WAXING, 3.557), (_MODEL_MAKING, 0.02)])
		self.assertEqual(sum(q for _wh, q in allocs), 3.577)

	def test_single_warehouse_covering_returns_one_row(self):
		caps = [("Diamond Setting WO - KGJPL", 0.29, ["c"])]
		self.assertEqual(
			_allocate_qty_across_warehouses(0.29, caps),
			[("Diamond Setting WO - KGJPL", 0.29)],
		)

	def test_partial_coverage_returns_none(self):
		# Reserved 3.5 but 3.577 needed: refuse to split rather than strand the
		# remainder on a warehouse with no reservation for this job.
		caps = [(_WAXING, 3.48, ["a"]), (_MODEL_MAKING, 0.02, ["b"])]
		self.assertIsNone(_allocate_qty_across_warehouses(3.577, caps))

	def test_no_caps_or_zero_qty_returns_none(self):
		self.assertIsNone(_allocate_qty_across_warehouses(3.577, []))
		self.assertIsNone(_allocate_qty_across_warehouses(0, [(_WAXING, 5.0, ["a"])]))

	def test_surplus_capacity_is_truncated(self):
		# 5.0 reserved, only 0.02 needed -> take 0.02 and stop; the second warehouse is
		# never reached, so its reservation is left alone.
		caps = [(_WAXING, 5.0, ["a"]), (_MODEL_MAKING, 1.0, ["b"])]
		self.assertEqual(_allocate_qty_across_warehouses(0.02, caps), [(_WAXING, 0.02)])

	def test_sum_is_exact_for_sub_milligram_qty(self):
		# calulate_id_wise_sum_up compares per-item totals; the split must not drift.
		caps = [(_WAXING, 3.557, ["a"]), (_MODEL_MAKING, 0.05, ["b"])]
		allocs = _allocate_qty_across_warehouses(3.5771, caps)
		self.assertEqual(sum(q for _wh, q in allocs), 3.5771)

	def test_zero_capacity_warehouse_never_emitted(self):
		caps = [(_WAXING, 3.577, ["a"]), (_MODEL_MAKING, 0.00005, ["b"])]
		self.assertEqual(
			_allocate_qty_across_warehouses(3.577, caps), [(_WAXING, 3.577)]
		)


class TestAllocatePcsAcrossRows(IntegrationTestCase):
	"""Pcs must survive the split: fg_details SUMs pcs for D/G items and takes max()
	for metal, so the distribution has to preserve whichever the item uses.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	def test_metal_keeps_whole_count_on_largest_row(self):
		parts = _allocate_pcs_across_rows(
			_LIVE_ITEM, 2, [(_WAXING, 3.557), (_MODEL_MAKING, 0.02)]
		)
		self.assertEqual(parts, [2.0, 0.0])
		self.assertEqual(sum(parts), 2)  # SUM preserved
		self.assertEqual(max(parts), 2)  # MAX preserved

	def test_diamond_splits_pcs_and_preserves_total(self):
		parts = _allocate_pcs_across_rows(
			"D-NT-RO-6B-+1.5-2", 8, [("WH-A", 0.2), ("WH-B", 0.09)]
		)
		self.assertEqual(sum(parts), 8)
		self.assertTrue(all(p >= 1 for p in parts))

	def test_diamond_with_fewer_stones_than_rows_keeps_count_whole(self):
		parts = _allocate_pcs_across_rows(
			"D-NT-RO-6B-+1.5-2", 1, [("WH-A", 0.2), ("WH-B", 0.09)]
		)
		self.assertEqual(parts, [1.0, 0.0])

	def test_fractional_count_is_not_split_into_fractional_stones(self):
		parts = _allocate_pcs_across_rows(
			"D-NT-RO-6B-+1.5-2", 2.5, [("WH-A", 0.2), ("WH-B", 0.09)]
		)
		self.assertEqual(parts, [2.5, 0.0])

	def test_zero_pcs_and_single_row(self):
		self.assertEqual(
			_allocate_pcs_across_rows(_LIVE_ITEM, 0, [("WH-A", 1), ("WH-B", 1)]),
			[0.0, 0.0],
		)
		self.assertEqual(_allocate_pcs_across_rows(_LIVE_ITEM, 2, [("WH-A", 1)]), [2.0])

	def test_never_returns_none_for_a_row(self):
		# Stock Entry Detail.pcs is a Data field with default "1" — a None would
		# silently become 1 and inflate the count.
		for parts in (
			_allocate_pcs_across_rows(_LIVE_ITEM, 2, [("A", 1), ("B", 1)]),
			_allocate_pcs_across_rows("D-X", 3, [("A", 1), ("B", 1)]),
			_allocate_pcs_across_rows(_LIVE_ITEM, None, [("A", 1), ("B", 1)]),
		):
			self.assertTrue(all(p is not None for p in parts))


class TestActiveSresFor(IntegrationTestCase):
	"""Which reservations count as live, and how much of one belongs to a batch."""

	@classmethod
	def setUpClass(cls):
		pass

	@staticmethod
	def _mock_get_all(sres, children):
		def _inner(doctype, **kwargs):
			if doctype == "Stock Reservation Entry":
				return sres
			return children

		return _inner

	@patch(f"{_SNC_MODULE}.frappe.get_all")
	def test_batch_scoped_remaining_from_children(self, mock_get_all):
		# Header reserves 5.0 across two batches; only 3.557 of it is this batch's.
		mock_get_all.side_effect = self._mock_get_all(
			[
				{
					"name": "sre1",
					"warehouse": _WAXING,
					"reserved_qty": 5.0,
					"delivered_qty": 0.0,
				}
			],
			[
				{
					"parent": "sre1",
					"batch_no": _LIVE_BATCH,
					"qty": 3.557,
					"delivered_qty": 0.0,
				},
				{
					"parent": "sre1",
					"batch_no": "OTHER-BATCH",
					"qty": 1.443,
					"delivered_qty": 0.0,
				},
			],
		)
		out = _active_sres_for(_LIVE_ITEM, _LIVE_BATCH, ["MWO-1"])
		self.assertEqual([rem for _sre, rem in out], [3.557])

	@patch(f"{_SNC_MODULE}.frappe.get_all")
	def test_sre_on_another_batch_is_skipped(self, mock_get_all):
		mock_get_all.side_effect = self._mock_get_all(
			[
				{
					"name": "sre1",
					"warehouse": _WAXING,
					"reserved_qty": 5.0,
					"delivered_qty": 0.0,
				}
			],
			[
				{
					"parent": "sre1",
					"batch_no": "OTHER-BATCH",
					"qty": 5.0,
					"delivered_qty": 0.0,
				}
			],
		)
		self.assertEqual(_active_sres_for(_LIVE_ITEM, _LIVE_BATCH, ["MWO-1"]), [])

	@patch(f"{_SNC_MODULE}.frappe.get_all")
	def test_fully_delivered_child_is_skipped(self, mock_get_all):
		mock_get_all.side_effect = self._mock_get_all(
			[
				{
					"name": "sre1",
					"warehouse": _WAXING,
					"reserved_qty": 3.557,
					"delivered_qty": 0.0,
				}
			],
			[
				{
					"parent": "sre1",
					"batch_no": _LIVE_BATCH,
					"qty": 3.557,
					"delivered_qty": 3.557,
				}
			],
		)
		self.assertEqual(_active_sres_for(_LIVE_ITEM, _LIVE_BATCH, ["MWO-1"]), [])

	@patch(f"{_SNC_MODULE}.frappe.get_all")
	def test_remainder_rounding_to_zero_is_not_live(self, mock_get_all):
		# A remainder inside (TOLERANCE, 0.0005) rounds to 0.000 at the site's 3dp stock
		# precision. Returning it would make sre_matched True on a reservation with no
		# capacity: the SRE would be consumed and the PC-Receive / Stock-Entry warehouse
		# fallbacks skipped for nothing. Unreachable while the qty columns are
		# decimal(21,3), but the threshold must not depend on that.
		mock_get_all.side_effect = self._mock_get_all(
			[
				{
					"name": "sre1",
					"warehouse": _WAXING,
					"reserved_qty": 3.5,
					"delivered_qty": 3.4997,
				}
			],
			[],
		)
		self.assertEqual(_active_sres_for(_LIVE_ITEM, _LIVE_BATCH, ["MWO-1"]), [])

	@patch(f"{_SNC_MODULE}.frappe.get_all")
	def test_smallest_real_remainder_is_live(self, mock_get_all):
		# The smallest remainder the schema can actually produce (0.001) must survive.
		mock_get_all.side_effect = self._mock_get_all(
			[
				{
					"name": "sre1",
					"warehouse": _WAXING,
					"reserved_qty": 3.5,
					"delivered_qty": 3.499,
				}
			],
			[],
		)
		out = _active_sres_for(_LIVE_ITEM, _LIVE_BATCH, ["MWO-1"])
		self.assertEqual([rem for _sre, rem in out], [0.001])

	@patch(f"{_SNC_MODULE}.frappe.get_all")
	def test_qty_based_sre_uses_header_remaining(self, mock_get_all):
		mock_get_all.side_effect = self._mock_get_all(
			[
				{
					"name": "sre1",
					"warehouse": _WAXING,
					"reserved_qty": 4.0,
					"delivered_qty": 1.0,
				}
			],
			[],
		)
		out = _active_sres_for(_LIVE_ITEM, _LIVE_BATCH, ["MWO-1"])
		self.assertEqual([rem for _sre, rem in out], [3.0])

	@patch(f"{_SNC_MODULE}.frappe.get_all")
	def test_excluded_sre_is_dropped(self, mock_get_all):
		mock_get_all.side_effect = self._mock_get_all(
			[
				{
					"name": "sre1",
					"warehouse": _WAXING,
					"reserved_qty": 3.0,
					"delivered_qty": 0.0,
				}
			],
			[],
		)
		self.assertEqual(
			_active_sres_for(_LIVE_ITEM, _LIVE_BATCH, ["MWO-1"], exclude={"sre1"}), []
		)

	def test_no_mwos_returns_empty(self):
		self.assertEqual(_active_sres_for(_LIVE_ITEM, _LIVE_BATCH, []), [])


class TestReservedWarehouseCaps(IntegrationTestCase):
	"""Capacity is ``min(reserved-remaining, physical)`` per warehouse, and ONLY for
	warehouses this job actually holds a reservation in.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	@patch(f"{_SNC_MODULE}._physical_batch_qty")
	@patch(f"{_SNC_MODULE}._active_sres_for")
	def test_live_case_two_warehouses(self, mock_sres, mock_phys):
		mock_sres.return_value = [
			({"name": "a", "warehouse": _WAXING}, 3.557),
			({"name": "b", "warehouse": _MODEL_MAKING}, 0.02),
		]
		physical = {_WAXING: 3.557, _MODEL_MAKING: 0.02}
		mock_phys.side_effect = lambda item, batch, wh: physical[wh]
		self.assertEqual(
			_reserved_warehouse_caps(_LIVE_ITEM, _LIVE_BATCH, ["MWO-1"]),
			[(_WAXING, 3.557, ["a"]), (_MODEL_MAKING, 0.02, ["b"])],
		)

	@patch(f"{_SNC_MODULE}._physical_batch_qty")
	@patch(f"{_SNC_MODULE}._active_sres_for")
	def test_warehouse_holding_the_batch_without_a_reservation_is_excluded(
		self, mock_sres, mock_phys
	):
		# Casting MSL WH 1 physically holds 6.35 of the batch but belongs to another
		# job. It has no SRE for this PMO, so it can never become a candidate.
		mock_sres.return_value = [({"name": "a", "warehouse": _WAXING}, 3.557)]
		mock_phys.return_value = 3.557
		caps = _reserved_warehouse_caps(_LIVE_ITEM, _LIVE_BATCH, ["MWO-1"])
		self.assertEqual([wh for wh, _cap, _sres in caps], [_WAXING])

	@patch(f"{_SNC_MODULE}._physical_batch_qty", return_value=1.0)
	@patch(f"{_SNC_MODULE}._active_sres_for")
	def test_physical_stock_caps_an_over_reservation(self, mock_sres, _mock_phys):
		# Reserved 5.0 but only 1.0 physically left there: never promise the 5.0.
		mock_sres.return_value = [({"name": "a", "warehouse": _WAXING}, 5.0)]
		self.assertEqual(
			_reserved_warehouse_caps(_LIVE_ITEM, _LIVE_BATCH, ["MWO-1"]),
			[(_WAXING, 1.0, ["a"])],
		)

	@patch(f"{_SNC_MODULE}._physical_batch_qty", return_value=0.0)
	@patch(f"{_SNC_MODULE}._active_sres_for")
	def test_stale_reservation_with_no_physical_stock_is_dropped(
		self, mock_sres, _mock_phys
	):
		mock_sres.return_value = [({"name": "a", "warehouse": _WAXING}, 3.557)]
		self.assertEqual(
			_reserved_warehouse_caps(_LIVE_ITEM, _LIVE_BATCH, ["MWO-1"]), []
		)

	@patch(f"{_SNC_MODULE}._physical_batch_qty", return_value=10.0)
	@patch(f"{_SNC_MODULE}._active_sres_for")
	def test_two_reservations_in_one_warehouse_merge(self, mock_sres, _mock_phys):
		mock_sres.return_value = [
			({"name": "a", "warehouse": _WAXING}, 2.0),
			({"name": "b", "warehouse": _WAXING}, 1.5),
		]
		self.assertEqual(
			_reserved_warehouse_caps(_LIVE_ITEM, _LIVE_BATCH, ["MWO-1"]),
			[(_WAXING, 3.5, ["a", "b"])],
		)


class TestPickSourceWarehouseUsedLedger(IntegrationTestCase):
	"""The ``used`` ledger stops two rows of a split group both claiming the warehouse
	that only has enough for one of them.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	@patch(f"{_SNC_MODULE}._physical_batch_qty", return_value=3.557)
	def test_no_ledger_behaves_as_before(self, _mock):
		self.assertEqual(
			_pick_source_warehouse(_LIVE_ITEM, _LIVE_BATCH, 0.02, [_WAXING]), _WAXING
		)

	@patch(f"{_SNC_MODULE}._physical_batch_qty")
	def test_exhausted_warehouse_is_skipped(self, mock_phys):
		physical = {_WAXING: 3.557, _MODEL_MAKING: 0.02}
		mock_phys.side_effect = lambda item, batch, wh: physical[wh]
		# The 3.557 row already took all of Waxing; the 0.02 sibling must fall through.
		wh = _pick_source_warehouse(
			_LIVE_ITEM,
			_LIVE_BATCH,
			0.02,
			[_WAXING, _MODEL_MAKING],
			used={_WAXING: 3.557},
		)
		self.assertEqual(wh, _MODEL_MAKING)


class TestSplitSourceRowsByReservation(IntegrationTestCase):
	"""``source_table`` is keyed by (item, batch, warehouse); ``fg_details`` stays
	item-wise. The split preserves the per-item qty total, so calulate_id_wise_sum_up
	keeps balancing.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	def _snc(self, rows):
		doc = frappe.new_doc("Serial Number Creator")
		doc.manufacturing_work_order = "MWO-TEST-001"
		for row in rows:
			doc.append("source_table", row)
		return doc

	def _live_doc(self):
		return self._snc(
			[
				{
					"row_material": "D-NT-RO-6B-+1.5-2",
					"qty": 0.29,
					"pcs": 8,
					"uom": "Carat",
					"batch_no": "None2F073-DNTROX6A05B00-W04B5",
					"s_warehouse": "Diamond Setting WO - KGJPL",
				},
				{
					"row_material": _LIVE_ITEM,
					"qty": 3.577,
					"pcs": 2,
					"uom": "Gram",
					"batch_no": _LIVE_BATCH,
					"s_warehouse": _WAXING,
				},
			]
		)

	@staticmethod
	def _caps_for_live_case(item_code, batch_no, _mwos):
		if item_code == _LIVE_ITEM:
			return [(_WAXING, 3.557, ["a"]), (_MODEL_MAKING, 0.02, ["b"])]
		return [("Diamond Setting WO - KGJPL", 0.29, ["c"])]

	@patch(f"{_SNC_MODULE}._pmo_mwo_names", return_value=("PMO-1", ["MWO-TEST-001"]))
	@patch(f"{_SNC_MODULE}._reserved_warehouse_caps")
	def test_splits_metal_row_and_leaves_diamond_alone(self, mock_caps, _mock_mwos):
		mock_caps.side_effect = self._caps_for_live_case
		doc = self._live_doc()
		split_source_rows_by_reservation(doc)

		self.assertEqual(len(doc.source_table), 3)
		metal = [r for r in doc.source_table if r.row_material == _LIVE_ITEM]
		self.assertEqual(
			[(r.s_warehouse, r.qty) for r in metal],
			[(_WAXING, 3.557), (_MODEL_MAKING, 0.02)],
		)
		# Per-item totals unchanged -> calulate_id_wise_sum_up still balances.
		self.assertEqual(sum(r.qty for r in metal), 3.577)
		# Metal pcs stays whole on the larger row (fg_details takes max()).
		self.assertEqual([r.pcs for r in metal], [2.0, 0.0])
		# Non-warehouse detail is carried onto the new row.
		self.assertEqual([r.uom for r in metal], ["Gram", "Gram"])
		# The diamond row, which one warehouse fully covers, is untouched.
		diamond = [r for r in doc.source_table if r.row_material != _LIVE_ITEM]
		self.assertEqual(len(diamond), 1)
		self.assertEqual(diamond[0].qty, 0.29)
		self.assertEqual([r.idx for r in doc.source_table], [1, 2, 3])

	@patch(f"{_SNC_MODULE}._pmo_mwo_names", return_value=("PMO-1", ["MWO-TEST-001"]))
	@patch(f"{_SNC_MODULE}._reserved_warehouse_caps")
	def test_second_pass_is_a_no_op(self, mock_caps, _mock_mwos):
		mock_caps.side_effect = self._caps_for_live_case
		doc = self._live_doc()
		split_source_rows_by_reservation(doc)
		before = [
			(r.row_material, r.s_warehouse, r.qty, r.pcs) for r in doc.source_table
		]
		split_source_rows_by_reservation(doc)
		after = [
			(r.row_material, r.s_warehouse, r.qty, r.pcs) for r in doc.source_table
		]
		self.assertEqual(before, after)

	@patch(f"{_SNC_MODULE}._pmo_mwo_names", return_value=("PMO-1", ["MWO-TEST-001"]))
	@patch(f"{_SNC_MODULE}._reserved_warehouse_caps", return_value=[])
	def test_no_reservation_leaves_rows_untouched(self, _mock_caps, _mock_mwos):
		doc = self._live_doc()
		split_source_rows_by_reservation(doc)
		self.assertEqual(len(doc.source_table), 2)
		self.assertEqual(doc.source_table[1].s_warehouse, _WAXING)

	@patch(f"{_SNC_MODULE}._pmo_mwo_names", return_value=("PMO-1", ["MWO-TEST-001"]))
	@patch(f"{_SNC_MODULE}._reserved_warehouse_caps")
	def test_shortfall_leaves_rows_untouched(self, mock_caps, _mock_mwos):
		# Only 3.5 reserved for a 3.577 row -> no split; submit fails fast with the
		# reserved-vs-physical message instead of silently under-consuming.
		mock_caps.return_value = [(_WAXING, 3.48, ["a"]), (_MODEL_MAKING, 0.02, ["b"])]
		doc = self._snc(
			[
				{
					"row_material": _LIVE_ITEM,
					"qty": 3.577,
					"pcs": 2,
					"batch_no": _LIVE_BATCH,
					"s_warehouse": _WAXING,
				}
			]
		)
		split_source_rows_by_reservation(doc)
		self.assertEqual(len(doc.source_table), 1)
		self.assertEqual(doc.source_table[0].qty, 3.577)

	@patch(f"{_SNC_MODULE}._pmo_mwo_names", return_value=("PMO-1", ["MWO-TEST-001"]))
	@patch(f"{_SNC_MODULE}._reserved_warehouse_caps")
	def test_shortfall_warns_on_the_draft_save(self, mock_caps, _mock_mwos):
		# The silent no-op above is what let the 0.01 g gap reach submit unannounced.
		mock_caps.return_value = [(_WAXING, 3.48, ["a"]), (_MODEL_MAKING, 0.02, ["b"])]
		doc = self._snc(
			[
				{
					"row_material": _LIVE_ITEM,
					"qty": 3.577,
					"pcs": 2,
					"batch_no": _LIVE_BATCH,
					"s_warehouse": _WAXING,
				}
			]
		)
		frappe.local.message_log = []
		split_source_rows_by_reservation(doc)
		messages = " ".join(str(m) for m in frappe.local.message_log)
		self.assertIn("short by", messages)
		self.assertIn("0.077", messages)

	@patch(f"{_SNC_MODULE}._pmo_mwo_names", return_value=("PMO-1", ["MWO-TEST-001"]))
	@patch(
		f"{_SNC_MODULE}._reserved_warehouse_caps",
		return_value=[(_WAXING, 3.577, ["a"])],
	)
	def test_no_warning_when_reservations_cover_the_rows(self, _mock_caps, _mock_mwos):
		doc = self._snc(
			[
				{
					"row_material": _LIVE_ITEM,
					"qty": 3.577,
					"pcs": 2,
					"batch_no": _LIVE_BATCH,
					"s_warehouse": _WAXING,
				}
			]
		)
		frappe.local.message_log = []
		split_source_rows_by_reservation(doc)
		self.assertNotIn("short by", " ".join(str(m) for m in frappe.local.message_log))

	@patch(f"{_SNC_MODULE}._pmo_mwo_names", return_value=("PMO-1", ["MWO-TEST-001"]))
	@patch(f"{_SNC_MODULE}._reserved_warehouse_caps")
	def test_collapses_back_when_reservations_merge(self, mock_caps, _mock_mwos):
		# A draft split earlier; the reservations have since consolidated onto one
		# warehouse, so the group must merge back to a single row.
		mock_caps.return_value = [(_WAXING, 5.0, ["a"])]
		doc = self._snc(
			[
				{
					"row_material": _LIVE_ITEM,
					"qty": 3.557,
					"pcs": 2,
					"batch_no": _LIVE_BATCH,
					"s_warehouse": _WAXING,
				},
				{
					"row_material": _LIVE_ITEM,
					"qty": 0.02,
					"pcs": 0,
					"batch_no": _LIVE_BATCH,
					"s_warehouse": _MODEL_MAKING,
				},
			]
		)
		split_source_rows_by_reservation(doc)
		self.assertEqual(len(doc.source_table), 1)
		self.assertEqual(doc.source_table[0].s_warehouse, _WAXING)
		self.assertEqual(doc.source_table[0].qty, 3.577)

	@patch(f"{_SNC_MODULE}._pmo_mwo_names", return_value=("PMO-1", ["MWO-TEST-001"]))
	@patch(f"{_SNC_MODULE}._reserved_warehouse_caps")
	def test_corrects_a_stale_single_warehouse(self, mock_caps, _mock_mwos):
		mock_caps.return_value = [(_MODEL_MAKING, 3.577, ["a"])]
		doc = self._snc(
			[
				{
					"row_material": _LIVE_ITEM,
					"qty": 3.577,
					"pcs": 2,
					"batch_no": _LIVE_BATCH,
					"s_warehouse": _WAXING,
				}
			]
		)
		split_source_rows_by_reservation(doc)
		self.assertEqual(len(doc.source_table), 1)
		self.assertEqual(doc.source_table[0].s_warehouse, _MODEL_MAKING)

	@patch(f"{_SNC_MODULE}._reserved_warehouse_caps")
	def test_skipped_without_a_work_order(self, mock_caps):
		doc = frappe.new_doc("Serial Number Creator")
		doc.append(
			"source_table",
			{"row_material": _LIVE_ITEM, "qty": 3.577, "batch_no": _LIVE_BATCH},
		)
		split_source_rows_by_reservation(doc)
		mock_caps.assert_not_called()


_LOCK_MODULE = "jewellery_erpnext.jewellery_erpnext.lock_order"


class _ReachedPriorityOne(Exception):
	"""Marker: execution got past the reservation guard into warehouse resolution."""


class TestSubmitReservationShortfallGuard(IntegrationTestCase):
	"""A group needing more than this job has reserved must stop at submit, with the
	numbers — not reach the Stock Entry and come back as ERPNext's NegativeStockError.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	def _doc(self, qty):
		doc = frappe.new_doc("Serial Number Creator")
		doc.manufacturing_work_order = "MWO-TEST-001"
		doc.append(
			"source_table",
			{
				"row_material": _LIVE_ITEM,
				"qty": qty,
				"pcs": 2,
				"uom": "Gram",
				"batch_no": _LIVE_BATCH,
				"s_warehouse": _WAXING,
			},
		)
		return doc

	@patch(f"{_LOCK_MODULE}.lock_bins")
	@patch(f"{_LOCK_MODULE}.preallocate_series_for_docs")
	@patch(f"{_LOCK_MODULE}.series_stubs", return_value=[])
	# Hermetic: the C-01 Repack pre-lock gate reads reservations of its own.
	@patch(f"{_SNC_MODULE}._snc_may_book_loss", return_value=False)
	@patch(f"{_SNC_MODULE}._pmo_mwo_names", return_value=("PMO-1", ["MWO-TEST-001"]))
	@patch(
		f"{_SNC_MODULE}._warehouses_with_physical_batch",
		return_value=[(_WAXING, 31.189)],
	)
	@patch(f"{_SNC_MODULE}._free_warehouse_qty", return_value=0.0)
	@patch(
		f"{_SNC_MODULE}._reserved_warehouse_caps",
		return_value=[(_WAXING, 3.176, ["a"])],
	)
	def test_throws_when_reserved_is_short(
		self, _caps, _free, _phys, _mwos, _loss_gate, _stubs, _pre, _lock
	):
		# The live case: 3.186 needed, 3.176 reserved, every other gram in the warehouse
		# reserved for OTHER sales orders (free = 0). Physical batch qty is plentiful, so
		# the warehouse resolution downstream would happily pass.
		with self.assertRaises(frappe.ValidationError) as ctx:
			to_prepare_data_for_make_mnf_stock_entry(self._doc(3.186))
		message = str(ctx.exception)
		self.assertIn("short by", message)
		self.assertIn("0.01", message)

	@patch(f"{_LOCK_MODULE}.lock_bins")
	@patch(f"{_LOCK_MODULE}.preallocate_series_for_docs")
	@patch(f"{_LOCK_MODULE}.series_stubs", return_value=[])
	# Hermetic: the C-01 Repack pre-lock gate reads reservations of its own.
	@patch(f"{_SNC_MODULE}._snc_may_book_loss", return_value=False)
	@patch(f"{_SNC_MODULE}._pmo_mwo_names", return_value=("PMO-1", ["MWO-TEST-001"]))
	@patch(f"{_SNC_MODULE}._free_warehouse_qty", return_value=5.0)
	@patch(
		f"{_SNC_MODULE}._reserved_warehouse_caps",
		return_value=[(_WAXING, 3.176, ["a"])],
	)
	def test_no_throw_when_free_stock_covers_the_excess(
		self, _caps, _free, _mwos, _loss_gate, _stubs, _pre, _lock
	):
		# Reservation is short, but the warehouse holds unreserved stock — that is how
		# these submits passed before the guard existed, so it must not start blocking them.
		with patch(f"{_SNC_MODULE}._active_sres_for", side_effect=_ReachedPriorityOne):
			with self.assertRaises(_ReachedPriorityOne):
				to_prepare_data_for_make_mnf_stock_entry(self._doc(3.186))

	@patch(f"{_LOCK_MODULE}.lock_bins")
	@patch(f"{_LOCK_MODULE}.preallocate_series_for_docs")
	@patch(f"{_LOCK_MODULE}.series_stubs", return_value=[])
	# Hermetic: the C-01 Repack pre-lock gate reads reservations of its own.
	@patch(f"{_SNC_MODULE}._snc_may_book_loss", return_value=False)
	@patch(f"{_SNC_MODULE}._pmo_mwo_names", return_value=("PMO-1", ["MWO-TEST-001"]))
	@patch(f"{_SNC_MODULE}._reserved_warehouse_caps", return_value=[])
	def test_group_without_reservations_is_not_guarded(
		self, _caps, _mwos, _loss_gate, _stubs, _pre, _lock
	):
		# No reservation at all still falls through to the PC Receive / Stock Entry
		# warehouse fallbacks — the guard must not hijack that path. Reaching
		# _active_sres_for (PRIORITY 1) is the proof it was not thrown out before.
		with patch(f"{_SNC_MODULE}._active_sres_for", side_effect=_ReachedPriorityOne):
			with self.assertRaises(_ReachedPriorityOne):
				to_prepare_data_for_make_mnf_stock_entry(self._doc(3.186))

	@patch(f"{_LOCK_MODULE}.lock_bins")
	@patch(f"{_LOCK_MODULE}.preallocate_series_for_docs")
	@patch(f"{_LOCK_MODULE}.series_stubs", return_value=[])
	# Hermetic: the C-01 Repack pre-lock gate reads reservations of its own.
	@patch(f"{_SNC_MODULE}._snc_may_book_loss", return_value=False)
	@patch(f"{_SNC_MODULE}._pmo_mwo_names", return_value=("PMO-1", ["MWO-TEST-001"]))
	@patch(
		f"{_SNC_MODULE}._reserved_warehouse_caps",
		return_value=[(_WAXING, 3.186, ["a"])],
	)
	def test_fully_reserved_group_passes_the_guard(
		self, _caps, _mwos, _loss_gate, _stubs, _pre, _lock
	):
		with patch(f"{_SNC_MODULE}._active_sres_for", side_effect=_ReachedPriorityOne):
			with self.assertRaises(_ReachedPriorityOne):
				to_prepare_data_for_make_mnf_stock_entry(self._doc(3.186))


class TestAsBuiltBomIsNotTheDefault(IntegrationTestCase):
	"""F21: an as-built FG BOM describes one piece and must not become the item's default BOM."""

	@classmethod
	def setUpClass(cls):
		pass

	def test_copy_doc_hands_a_new_bom_is_default_1(self):
		"""Why the helper is needed: is_default is no_copy with default 1 on BOM."""
		field = frappe.get_meta("BOM").get_field("is_default")
		self.assertEqual((field.no_copy, str(field.default)), (1, "1"))

	def test_the_as_built_bom_is_not_marked_default(self):
		from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation.manufacturing_operation import (
			_keep_as_built_bom_off_default,
		)

		bom = frappe._dict(is_default=1)
		_keep_as_built_bom_off_default(bom)
		self.assertEqual(bom.is_default, 0)


class TestSourceRowOwnership(IntegrationTestCase):
	"""F23: an SNC source row takes its owner from the batch, whatever voucher wrote the balance."""

	@classmethod
	def setUpClass(cls):
		pass

	def _owner(self, batch, *fallback):
		from jewellery_erpnext.jewellery_erpnext.doctype.serial_number_creator import (
			serial_number_creator as snc,
		)

		with patch.object(snc.frappe.db, "get_value", return_value=batch):
			return snc._source_row_ownership("B-1", *fallback)

	def test_a_customer_batch_names_its_customer(self):
		batch = frappe._dict(
			custom_inventory_type="Customer Goods", custom_customer="GJCU0009"
		)
		self.assertEqual(self._owner(batch), ("Customer Goods", "GJCU0009"))

	def test_the_batch_wins_over_a_stale_stock_entry_row(self):
		batch = frappe._dict(
			custom_inventory_type="Regular Stock", custom_customer=None
		)
		self.assertEqual(
			self._owner(batch, "Customer Goods", "GJCU0009"), ("Regular Stock", None)
		)

	def test_a_batch_with_no_lane_keeps_the_stock_entry_row(self):
		batch = frappe._dict(custom_inventory_type=None, custom_customer=None)
		self.assertEqual(
			self._owner(batch, "Customer Goods", "GJCU0009"),
			("Customer Goods", "GJCU0009"),
		)


class TestTrackingBomStaysThePlan(IntegrationTestCase):
	"""F7: SNC submit submits the Tracking BOM but never relabels it or points it at the FG BOM.

	The Tracking BOM is the planned composition, shared by every sibling PMO of a plan row; the as-built
	BOM is the SNC's own ``fg_bom``.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	def _run(self, docstatus, reference=("Sales Order", "SO-1")):
		from jewellery_erpnext.jewellery_erpnext.doctype.serial_number_creator import (
			serial_number_creator as snc,
		)

		tracking_bom = frappe._dict(
			docstatus=docstatus,
			bom_type="Sales Order",
			reference_doctype=reference[0],
			reference_docname=reference[1],
			flags=frappe._dict(),
		)
		tracking_bom.submit = lambda: tracking_bom.update(docstatus=1)
		doc = frappe._dict(
			fg_bom="BOM-PIECE-001",
			manufacturing_work_order="MWO-1",
			parent_manufacturing_order="PMO-1",
		)
		with (
			patch.object(snc.frappe.db, "get_value", return_value="TB-1"),
			patch.object(snc.frappe, "get_doc", return_value=tracking_bom),
			patch.object(snc.frappe.db, "set_value") as set_value,
		):
			snc.submit_tracking_bom_for_finished_goods(doc)
		return tracking_bom, set_value

	def test_a_draft_tracking_bom_is_submitted_unchanged(self):
		tracking_bom, set_value = self._run(docstatus=0)
		self.assertEqual(tracking_bom.docstatus, 1)
		self.assertEqual(
			(
				tracking_bom.bom_type,
				tracking_bom.reference_doctype,
				tracking_bom.reference_docname,
			),
			("Sales Order", "Sales Order", "SO-1"),
		)
		set_value.assert_not_called()

	def test_a_submitted_tracking_bom_is_not_written(self):
		tracking_bom, set_value = self._run(docstatus=1)
		set_value.assert_not_called()
		self.assertEqual(tracking_bom.reference_docname, "SO-1")

	def test_the_last_inserted_work_order_is_not_pinned(self):
		"""MWO.after_insert's pointer would block deleting or cancelling that sibling for good."""
		tracking_bom, set_value = self._run(
			docstatus=0, reference=("Manufacturing Work Order", "MWO-SIBLING-C")
		)
		self.assertEqual(tracking_bom.docstatus, 1)
		self.assertIsNone(tracking_bom.reference_doctype)
		self.assertIsNone(tracking_bom.reference_docname)
		self.assertEqual(tracking_bom.bom_type, "Sales Order")
		set_value.assert_not_called()


class TestTrackingBomLookupAndRelease(IntegrationTestCase):
	"""The helpers kggk_uat's PMO cancel-all shares with SNC submit and cancel.

	A merge once dropped ``_linked_tracking_bom`` while submit, cancel and cancel-all still called it,
	so every SNC submit raised NameError. These pin all three callers to the one lookup.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	def _snc(self):
		from jewellery_erpnext.jewellery_erpnext.doctype.serial_number_creator import (
			serial_number_creator as snc,
		)

		return snc

	def _values(self, values):
		"""A frappe.db.get_value stand-in keyed on (doctype, name); anything else is None."""

		def get_value(doctype, name=None, fieldname=None, *args, **kwargs):
			return values.get((doctype, name))

		return get_value

	def test_the_work_orders_tracking_bom_wins(self):
		snc = self._snc()
		doc = frappe._dict(
			manufacturing_work_order="MWO-1", parent_manufacturing_order="PMO-1"
		)
		values = {
			("Manufacturing Work Order", "MWO-1"): "TB-MWO",
			("Parent Manufacturing Order", "PMO-1"): "TB-PMO",
		}
		with patch.object(snc.frappe.db, "get_value", side_effect=self._values(values)):
			self.assertEqual(snc._linked_tracking_bom(doc), "TB-MWO")

	def test_the_parent_orders_tracking_bom_is_the_fallback(self):
		snc = self._snc()
		doc = frappe._dict(
			manufacturing_work_order="MWO-1", parent_manufacturing_order="PMO-1"
		)
		values = {("Parent Manufacturing Order", "PMO-1"): "TB-PMO"}
		with patch.object(snc.frappe.db, "get_value", side_effect=self._values(values)):
			self.assertEqual(snc._linked_tracking_bom(doc), "TB-PMO")

	def _release(self, reference, fg_bom="BOM-PIECE-001"):
		snc = self._snc()
		doc = frappe._dict(
			fg_bom=fg_bom,
			manufacturing_work_order="MWO-1",
			parent_manufacturing_order="PMO-1",
		)

		def get_value(doctype, name=None, fieldname=None, *args, **kwargs):
			if doctype == "Manufacturing Work Order":
				return "TB-1"
			if doctype == "Tracking Bom":
				return frappe._dict(
					reference_doctype=reference[0], reference_docname=reference[1]
				)
			return None

		with (
			patch.object(snc.frappe.db, "get_value", side_effect=get_value),
			patch.object(snc.frappe.db, "set_value") as set_value,
		):
			snc.release_tracking_bom_for_finished_goods(doc)
		return set_value

	def test_cancel_clears_a_pre_f7_pointer_at_this_fg_bom(self):
		set_value = self._release(("BOM", "BOM-PIECE-001"))
		set_value.assert_called_once_with(
			"Tracking Bom",
			"TB-1",
			{"reference_doctype": None, "reference_docname": None},
			update_modified=True,
		)

	def test_cancel_leaves_a_pointer_that_moved_on(self):
		set_value = self._release(("BOM", "BOM-OTHER-PIECE"))
		set_value.assert_not_called()

	def test_cancel_without_an_fg_bom_does_nothing(self):
		set_value = self._release(("BOM", "BOM-PIECE-001"), fg_bom=None)
		set_value.assert_not_called()

	def test_pmo_cancel_all_resolves_the_sncs_tracking_bom(self):
		"""cancel_all imports _linked_tracking_bom from this module; the plan must see the release."""
		from jewellery_erpnext.jewellery_erpnext.doctype.parent_manufacturing_order.doc_events import (
			cancel_all,
		)

		snc = self._snc()
		row = frappe._dict(
			fg_bom="BOM-PIECE-001",
			manufacturing_work_order="MWO-1",
			parent_manufacturing_order="PMO-1",
		)

		def get_value(doctype, name=None, fieldname=None, *args, **kwargs):
			if doctype == "Serial Number Creator":
				return row
			if doctype == "Manufacturing Work Order":
				return "TB-1"
			return None

		with patch.object(snc.frappe.db, "get_value", side_effect=get_value):
			released = cancel_all._released_by_plan(
				[("Serial Number Creator", "SNC-1")]
			)

		self.assertEqual(
			released,
			{
				(("BOM", "BOM-PIECE-001"), ("Tracking Bom", "TB-1")): (
					"Serial Number Creator",
					"SNC-1",
				)
			},
		)


# ── Reservation-sourced raw materials ──────────────────────────────────────────
#
# Serial Number Creator used to read its rows from MOP Log. That is an append-only
# ledger of everything that ever flowed through an operation, so it kept material that
# had since been handed off, written off as loss, or zeroed by refining — measured on
# production, 50% of operations carried more items in MOP Log than were actually
# reserved, and 93% carried a different quantity (``qty_after_transaction_batch_based``
# is an MWO-wide running sum stamped onto one operation, which the old code then read
# MOP-scoped). Reservations are now the source for the row set, quantity, batch and
# warehouse; the Batch master supplies inventory type; and the Stock Entry Detail
# supplies pcs and sub setting type, which no reservation carries.

_D_ITEM = "D-NT-RO-6B-+7-7.5"
_D_BATCH = "KG2F081-DNTROX6G00G05-7P57M"


def _sre(name, item, warehouse, reserved, delivered=0.0, sed=None):
	return {
		"name": name,
		"item_code": item,
		"warehouse": warehouse,
		"reserved_qty": reserved,
		"delivered_qty": delivered,
		"from_voucher_no": "SE-1" if sed else None,
		"from_voucher_detail_no": sed,
	}


def _sb(parent, batch, qty, delivered=0.0):
	return {"parent": parent, "batch_no": batch, "qty": qty, "delivered_qty": delivered}


class TestReservedSourceRows(IntegrationTestCase):
	"""The row set, quantity, batch and warehouse come from live reservations only."""

	@classmethod
	def setUpClass(cls):
		pass

	@staticmethod
	def _mock(sres, children):
		def _inner(doctype, **kwargs):
			if doctype == "Stock Reservation Entry":
				return sres
			return children

		return _inner

	@patch(f"{_SNC_MODULE}.frappe.get_all")
	def test_one_row_per_item_batch_warehouse(self, mock_get_all):
		mock_get_all.side_effect = self._mock(
			[_sre("sre1", _LIVE_ITEM, _WAXING, 3.557)],
			[_sb("sre1", _LIVE_BATCH, 3.557)],
		)
		rows = _reserved_source_rows(["MWO-1"])
		self.assertEqual(len(rows), 1)
		self.assertEqual(rows[0]["item_code"], _LIVE_ITEM)
		self.assertEqual(rows[0]["batch_no"], _LIVE_BATCH)
		self.assertEqual(rows[0]["qty"], 3.557)
		self.assertEqual(rows[0]["warehouse"], _WAXING)

	@patch(f"{_SNC_MODULE}.frappe.get_all")
	def test_quantity_is_reserved_minus_delivered(self, mock_get_all):
		mock_get_all.side_effect = self._mock(
			[_sre("sre1", _LIVE_ITEM, _WAXING, 5.0, delivered=1.5)],
			[_sb("sre1", _LIVE_BATCH, 5.0, delivered=1.5)],
		)
		self.assertEqual(_reserved_source_rows(["MWO-1"])[0]["qty"], 3.5)

	@patch(f"{_SNC_MODULE}.frappe.get_all")
	def test_fully_delivered_reservation_contributes_nothing(self, mock_get_all):
		# The "extra rows" symptom: a consumed reservation is not material any more.
		mock_get_all.side_effect = self._mock(
			[_sre("sre1", _LIVE_ITEM, _WAXING, 5.0, delivered=5.0)],
			[_sb("sre1", _LIVE_BATCH, 5.0, delivered=5.0)],
		)
		self.assertEqual(_reserved_source_rows(["MWO-1"]), [])

	@patch(f"{_SNC_MODULE}.frappe.get_all")
	def test_one_batch_across_two_warehouses_stays_two_rows(self, mock_get_all):
		# split_source_rows_by_reservation exists to represent exactly this; the fetch
		# must not collapse it.
		mock_get_all.side_effect = self._mock(
			[
				_sre("sre1", _LIVE_ITEM, _WAXING, 3.557),
				_sre("sre2", _LIVE_ITEM, _MODEL_MAKING, 0.02),
			],
			[_sb("sre1", _LIVE_BATCH, 3.557), _sb("sre2", _LIVE_BATCH, 0.02)],
		)
		rows = _reserved_source_rows(["MWO-1"])
		self.assertEqual(len(rows), 2)
		self.assertEqual(
			sorted(r["warehouse"] for r in rows), sorted([_MODEL_MAKING, _WAXING])
		)

	@patch(f"{_SNC_MODULE}.frappe.get_all")
	def test_two_reservations_same_batch_and_warehouse_are_summed(self, mock_get_all):
		mock_get_all.side_effect = self._mock(
			[
				_sre("sre1", _LIVE_ITEM, _WAXING, 1.0),
				_sre("sre2", _LIVE_ITEM, _WAXING, 2.5),
			],
			[_sb("sre1", _LIVE_BATCH, 1.0), _sb("sre2", _LIVE_BATCH, 2.5)],
		)
		rows = _reserved_source_rows(["MWO-1"])
		self.assertEqual(len(rows), 1)
		self.assertEqual(rows[0]["qty"], 3.5)
		self.assertEqual(sorted(rows[0]["sres"]), ["sre1", "sre2"])

	@patch(f"{_SNC_MODULE}.frappe.get_all")
	def test_qty_based_reservation_yields_a_batchless_row(self, mock_get_all):
		# No Serial and Batch children: reserves at item level, keeps the header remainder.
		mock_get_all.side_effect = self._mock(
			[_sre("sre1", _LIVE_ITEM, _WAXING, 4.0)], []
		)
		rows = _reserved_source_rows(["MWO-1"])
		self.assertEqual(len(rows), 1)
		self.assertIsNone(rows[0]["batch_no"])
		self.assertEqual(rows[0]["qty"], 4.0)

	@patch(f"{_SNC_MODULE}.frappe.get_all")
	def test_child_cannot_lend_more_than_the_header_holds(self, mock_get_all):
		mock_get_all.side_effect = self._mock(
			[_sre("sre1", _LIVE_ITEM, _WAXING, 2.0)],
			[_sb("sre1", _LIVE_BATCH, 9.0)],
		)
		self.assertEqual(_reserved_source_rows(["MWO-1"])[0]["qty"], 2.0)

	@patch(f"{_SNC_MODULE}.frappe.get_all")
	def test_reservation_with_no_warehouse_is_skipped(self, mock_get_all):
		mock_get_all.side_effect = self._mock(
			[_sre("sre1", _LIVE_ITEM, None, 3.0)], [_sb("sre1", _LIVE_BATCH, 3.0)]
		)
		self.assertEqual(_reserved_source_rows(["MWO-1"]), [])

	# A remainder that rounds away at 3dp is not capacity.
	@patch(f"{_SNC_MODULE}.frappe.get_all")
	def test_sub_precision_remainder_is_not_a_row(self, mock_get_all):
		mock_get_all.side_effect = self._mock(
			[_sre("sre1", _LIVE_ITEM, _WAXING, 5.00004, delivered=5.0)],
			[_sb("sre1", _LIVE_BATCH, 5.00004, delivered=5.0)],
		)
		self.assertEqual(_reserved_source_rows(["MWO-1"]), [])

	def test_no_work_orders_means_no_rows(self):
		self.assertEqual(_reserved_source_rows([]), [])


class TestSedAttributes(IntegrationTestCase):
	"""pcs / sub setting type / inventory type come from the Stock Entry Detail."""

	@classmethod
	def setUpClass(cls):
		pass

	@patch(f"{_SNC_MODULE}.frappe.get_all")
	def test_linked_sed_is_used_without_a_fallback_scan(self, mock_get_all):
		rows = [
			{
				"item_code": _D_ITEM,
				"batch_no": _D_BATCH,
				"warehouse": _WAXING,
				"qty": 1.421,
				"sres": ["sre1"],
				"seds": ["sed1"],
			}
		]
		seen = []

		def _inner(doctype, **kwargs):
			seen.append(doctype)
			if doctype == "Stock Entry Detail":
				return [
					frappe._dict(
						name="sed1",
						item_code=_D_ITEM,
						batch_no=_D_BATCH,
						pcs=96,
						custom_sub_setting_type="Prong",
						inventory_type="Regular Stock",
						customer=None,
					)
				]
			return []

		mock_get_all.side_effect = _inner
		attrs = _sed_attributes_for(rows, ["MWO-1"])
		self.assertEqual(attrs[(_D_ITEM, _D_BATCH, _WAXING)]["pcs"], 96)
		self.assertEqual(
			attrs[(_D_ITEM, _D_BATCH, _WAXING)]["sub_setting_type"], "Prong"
		)
		# The (operation, item, batch) fallback must not run when the link resolved.
		self.assertNotIn("Manufacturing Operation", seen)

	@patch(f"{_SNC_MODULE}.frappe.get_all")
	def test_falls_back_to_operation_item_batch_when_unlinked(self, mock_get_all):
		# Every reservation created before from_voucher_detail_no existed lands here.
		rows = [
			{
				"item_code": _D_ITEM,
				"batch_no": _D_BATCH,
				"warehouse": _WAXING,
				"qty": 1.421,
				"sres": ["sre1"],
				"seds": [],
			}
		]

		def _inner(doctype, **kwargs):
			if doctype == "Manufacturing Operation":
				return ["MOP-1"]
			if doctype == "Stock Entry Detail":
				return [
					frappe._dict(
						name="sed9",
						item_code=_D_ITEM,
						batch_no=_D_BATCH,
						pcs=48,
						custom_sub_setting_type=None,
						inventory_type="Regular Stock",
						customer=None,
					)
				]
			return []

		mock_get_all.side_effect = _inner
		attrs = _sed_attributes_for(rows, ["MWO-1"])
		self.assertEqual(attrs[(_D_ITEM, _D_BATCH, _WAXING)]["pcs"], 48)
		self.assertEqual(attrs[(_D_ITEM, _D_BATCH, _WAXING)]["sed_item"], "sed9")

	@patch(f"{_SNC_MODULE}.frappe.get_all")
	def test_pcs_is_summed_across_several_stock_entries(self, mock_get_all):
		# One item+batch can be issued to a job over more than one Stock Entry.
		rows = [
			{
				"item_code": _D_ITEM,
				"batch_no": _D_BATCH,
				"warehouse": _WAXING,
				"qty": 2.0,
				"sres": ["sre1", "sre2"],
				"seds": ["sed1", "sed2"],
			}
		]

		def _inner(doctype, **kwargs):
			if doctype == "Stock Entry Detail":
				return [
					frappe._dict(
						name="sed1",
						item_code=_D_ITEM,
						batch_no=_D_BATCH,
						pcs=40,
						custom_sub_setting_type="Prong",
						inventory_type="Regular Stock",
						customer=None,
					),
					frappe._dict(
						name="sed2",
						item_code=_D_ITEM,
						batch_no=_D_BATCH,
						pcs=8,
						custom_sub_setting_type="Prong",
						inventory_type="Regular Stock",
						customer=None,
					),
				]
			return []

		mock_get_all.side_effect = _inner
		self.assertEqual(
			_sed_attributes_for(rows, ["MWO-1"])[(_D_ITEM, _D_BATCH, _WAXING)]["pcs"],
			48,
		)

	def test_no_rows_needs_no_query(self):
		self.assertEqual(_sed_attributes_for([], ["MWO-1"]), {})


class TestGetSourceRawMaterials(IntegrationTestCase):
	"""The composed fetch: reservations + Batch master + Stock Entry Detail."""

	@classmethod
	def setUpClass(cls):
		pass

	@staticmethod
	def _patched(rows, attrs, batches):
		"""Patch the three sources the fetch composes."""
		return (
			patch(f"{_SNC_MODULE}._pmo_mwo_names", return_value=("PMO-1", ["MWO-1"])),
			patch(f"{_SNC_MODULE}._reserved_source_rows", return_value=rows),
			patch(f"{_SNC_MODULE}._sed_attributes_for", return_value=attrs),
			patch(f"{_SNC_MODULE}.frappe.get_all", return_value=batches),
			patch(f"{_SNC_MODULE}.frappe.db.get_value", return_value="Gram"),
		)

	def _run(self, rows, attrs, batches=()):
		patches = self._patched(rows, attrs, list(batches))
		for p in patches:
			p.start()
		try:
			return _get_source_raw_materials(None, frappe._dict())
		finally:
			for p in patches:
				p.stop()

	@staticmethod
	def _row(item, batch, qty=1.0, warehouse=_WAXING):
		return {
			"item_code": item,
			"batch_no": batch,
			"warehouse": warehouse,
			"qty": qty,
			"sres": ["sre1"],
			"seds": ["sed1"],
		}

	@staticmethod
	def _attr(pcs=0.0, sst=None, inv=None, customer=None):
		return {
			"pcs": pcs,
			"sub_setting_type": sst,
			"inventory_type": inv,
			"customer": customer,
			"sed_item": "sed1",
		}

	def test_pcs_carries_for_diamond_items(self):
		out = self._run(
			[self._row(_D_ITEM, _D_BATCH)],
			{(_D_ITEM, _D_BATCH, _WAXING): self._attr(pcs=96.0)},
		)
		self.assertEqual(out[0]["pcs"], 96.0)

	def test_pcs_is_dropped_for_metal_items(self):
		# The Stock Entry Detail transfer branch has no D/G gate, so a metal row can carry
		# a stray pcs. Counting it would invent a piece count for a weight-tracked item.
		out = self._run(
			[self._row(_LIVE_ITEM, _LIVE_BATCH)],
			{(_LIVE_ITEM, _LIVE_BATCH, _WAXING): self._attr(pcs=1.0)},
		)
		self.assertEqual(out[0]["pcs"], 0.0)

	def test_batch_master_overrides_the_stock_entry_inventory_type(self):
		# A Customer Goods batch can be stamped "Regular Stock" on the entry that moved it;
		# the batch is authoritative, as it already is at submit.
		out = self._run(
			[self._row(_LIVE_ITEM, _LIVE_BATCH)],
			{(_LIVE_ITEM, _LIVE_BATCH, _WAXING): self._attr(inv="Regular Stock")},
			batches=[
				frappe._dict(
					name=_LIVE_BATCH,
					custom_inventory_type="Customer Goods",
					custom_customer="CUST-1",
				)
			],
		)
		self.assertEqual(out[0]["inventory_type"], "Customer Goods")
		self.assertEqual(out[0]["customer"], "CUST-1")

	def test_customer_is_cleared_for_a_regular_stock_batch(self):
		out = self._run(
			[self._row(_LIVE_ITEM, _LIVE_BATCH)],
			{
				(_LIVE_ITEM, _LIVE_BATCH, _WAXING): self._attr(
					inv="Customer Goods", customer="CUST-1"
				)
			},
			batches=[
				frappe._dict(
					name=_LIVE_BATCH,
					custom_inventory_type="Regular Stock",
					custom_customer="CUST-1",
				)
			],
		)
		self.assertEqual(out[0]["inventory_type"], "Regular Stock")
		self.assertIsNone(out[0]["customer"])

	def test_batch_without_an_inventory_type_keeps_the_stock_entry_value(self):
		out = self._run(
			[self._row(_LIVE_ITEM, _LIVE_BATCH)],
			{
				(_LIVE_ITEM, _LIVE_BATCH, _WAXING): self._attr(
					inv="Customer Goods", customer="CUST-1"
				)
			},
			batches=[
				frappe._dict(
					name=_LIVE_BATCH, custom_inventory_type=None, custom_customer=None
				)
			],
		)
		self.assertEqual(out[0]["inventory_type"], "Customer Goods")

	def test_warehouse_and_qty_come_straight_from_the_reservation(self):
		out = self._run(
			[self._row(_LIVE_ITEM, _LIVE_BATCH, qty=3.557, warehouse=_MODEL_MAKING)],
			{(_LIVE_ITEM, _LIVE_BATCH, _WAXING): self._attr()},
		)
		self.assertEqual(out[0]["s_warehouse"], _MODEL_MAKING)
		self.assertEqual(out[0]["qty"], 3.557)

	def test_no_reservation_yields_no_rows(self):
		self.assertEqual(self._run([], {}), [])


class TestSedAttributesGranularity(IntegrationTestCase):
	"""pcs must be resolved per reservation row, not per (item, batch).

	One batch is routinely reserved for the same job in two warehouses -- the case
	``split_source_rows_by_reservation`` exists for -- and those are two source rows with
	two different stone counts. Keying attributes on (item, batch) alone gave each
	warehouse row the batch's WHOLE count, and ``_append_fg_rows_aggregated`` sums pcs
	across rows for D/G items, so 40 + 8 became 48 on both rows and 96 in the finished
	goods. pcs is a physical stone count, so that is a real over-declaration.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	@staticmethod
	def _row(warehouse, qty, seds, sres=None):
		return {
			"item_code": _D_ITEM,
			"batch_no": _D_BATCH,
			"warehouse": warehouse,
			"qty": qty,
			"sres": sres or ["sre-%s" % warehouse],
			"seds": seds,
		}

	def test_one_batch_two_warehouses_keeps_each_warehouses_own_pcs(self):
		rows = [
			self._row(_WAXING, 0.600, ["sedA"]),
			self._row(_MODEL_MAKING, 0.200, ["sedB"]),
		]

		def _inner(doctype, **kwargs):
			if doctype == "Stock Entry Detail":
				return [
					frappe._dict(
						name="sedA",
						item_code=_D_ITEM,
						batch_no=_D_BATCH,
						pcs=40,
						custom_sub_setting_type=None,
						inventory_type="Regular Stock",
						customer=None,
					),
					frappe._dict(
						name="sedB",
						item_code=_D_ITEM,
						batch_no=_D_BATCH,
						pcs=8,
						custom_sub_setting_type=None,
						inventory_type="Regular Stock",
						customer=None,
					),
				]
			return []

		with patch(f"{_SNC_MODULE}.frappe.get_all", side_effect=_inner):
			attrs = _sed_attributes_for(rows, ["MWO-1"])

		self.assertEqual(attrs[(_D_ITEM, _D_BATCH, _WAXING)]["pcs"], 40)
		self.assertEqual(attrs[(_D_ITEM, _D_BATCH, _MODEL_MAKING)]["pcs"], 8)
		# The whole point: the batch total is counted once, not once per warehouse.
		self.assertEqual(sum(a["pcs"] for a in attrs.values()), 48)

	def test_legacy_rows_do_not_multiply_history(self):
		# 48 stones that passed through three operations must not read as 144. A
		# reservation is created from exactly one movement, so a row takes at most as
		# many movements as it has reservations.
		rows = [self._row(_WAXING, 0.800, [])]

		def _inner(doctype, **kwargs):
			if doctype == "Manufacturing Operation":
				return ["MOP-1", "MOP-2", "MOP-3"]
			if doctype == "Stock Entry Detail":
				return [
					frappe._dict(
						name="sed%d" % i,
						item_code=_D_ITEM,
						batch_no=_D_BATCH,
						pcs=48,
						custom_sub_setting_type=None,
						inventory_type="Regular Stock",
						customer=None,
					)
					for i in range(3)
				]
			return []

		with patch(f"{_SNC_MODULE}.frappe.get_all", side_effect=_inner):
			attrs = _sed_attributes_for(rows, ["MWO-1"])

		self.assertEqual(attrs[(_D_ITEM, _D_BATCH, _WAXING)]["pcs"], 48)

	def test_legacy_movements_are_never_given_to_two_rows(self):
		# Two unlinked reservations of one batch in two warehouses consume distinct
		# movements; neither may claim the other's.
		rows = [
			self._row(_WAXING, 0.600, []),
			self._row(_MODEL_MAKING, 0.200, []),
		]

		def _inner(doctype, **kwargs):
			if doctype == "Manufacturing Operation":
				return ["MOP-1"]
			if doctype == "Stock Entry Detail":
				return [
					frappe._dict(
						name="sedA",
						item_code=_D_ITEM,
						batch_no=_D_BATCH,
						pcs=40,
						custom_sub_setting_type=None,
						inventory_type="Regular Stock",
						customer=None,
					),
					frappe._dict(
						name="sedB",
						item_code=_D_ITEM,
						batch_no=_D_BATCH,
						pcs=8,
						custom_sub_setting_type=None,
						inventory_type="Regular Stock",
						customer=None,
					),
				]
			return []

		with patch(f"{_SNC_MODULE}.frappe.get_all", side_effect=_inner):
			attrs = _sed_attributes_for(rows, ["MWO-1"])

		self.assertEqual(sum(a["pcs"] for a in attrs.values()), 48)

	def test_merged_reservations_in_one_warehouse_take_both_movements(self):
		# Two reservations that collapse into ONE source row are backed by two movements,
		# and summing them is correct -- that is not the duplication case.
		rows = [self._row(_WAXING, 0.800, [], sres=["sre1", "sre2"])]

		def _inner(doctype, **kwargs):
			if doctype == "Manufacturing Operation":
				return ["MOP-1"]
			if doctype == "Stock Entry Detail":
				return [
					frappe._dict(
						name="sedA",
						item_code=_D_ITEM,
						batch_no=_D_BATCH,
						pcs=40,
						custom_sub_setting_type=None,
						inventory_type="Regular Stock",
						customer=None,
					),
					frappe._dict(
						name="sedB",
						item_code=_D_ITEM,
						batch_no=_D_BATCH,
						pcs=8,
						custom_sub_setting_type=None,
						inventory_type="Regular Stock",
						customer=None,
					),
				]
			return []

		with patch(f"{_SNC_MODULE}.frappe.get_all", side_effect=_inner):
			attrs = _sed_attributes_for(rows, ["MWO-1"])

		self.assertEqual(attrs[(_D_ITEM, _D_BATCH, _WAXING)]["pcs"], 48)


class TestReservedRowsHeaderBudget(IntegrationTestCase):
	"""A reservation may never lend out more than its header still holds."""

	@classmethod
	def setUpClass(cls):
		pass

	@patch(f"{_SNC_MODULE}.frappe.get_all")
	def test_children_share_one_header_budget(self, mock_get_all):
		# Drifted SRE: header says 2 remain, but two children claim 2 each. Capping each
		# child independently produced 4 -- more metal than the reservation owns.
		def _inner(doctype, **kwargs):
			if doctype == "Stock Reservation Entry":
				return [_sre("sre1", _LIVE_ITEM, _WAXING, 2.0)]
			return [
				_sb("sre1", "BATCH-A", 2.0),
				_sb("sre1", "BATCH-B", 2.0),
			]

		mock_get_all.side_effect = _inner
		rows = _reserved_source_rows(["MWO-1"])
		self.assertEqual(sum(r["qty"] for r in rows), 2.0)


class TestStonePcsConserved(IntegrationTestCase):
	"""Diamond and gemstone counts must survive the trip from source to finished goods.

	Weight was already reconciled per item; pcs was not. For D/G items pcs is a count of
	physical stones, so a bug that inflates it -- as keying attributes on (item, batch)
	while rows are keyed on (item, batch, warehouse) did -- declares stones that do not
	exist, and the weight check sees nothing wrong.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	@staticmethod
	def _doc(source, fg):
		return frappe._dict(
			source_table=[frappe._dict(r) for r in source],
			fg_details=[frappe._dict(r) for r in fg],
		)

	def test_matching_counts_pass(self):
		doc = self._doc(
			[
				{"row_material": _D_ITEM, "pcs": 40},
				{"row_material": _D_ITEM, "pcs": 8},
			],
			[{"row_material": _D_ITEM, "pcs": 48}],
		)
		_validate_stone_pcs_conserved(doc)

	def test_finished_goods_declaring_more_than_the_source_is_refused(self):
		doc = self._doc(
			[{"row_material": _D_ITEM, "pcs": 48}],
			[{"row_material": _D_ITEM, "pcs": 96}],
		)
		with self.assertRaises(frappe.exceptions.ValidationError) as cm:
			_validate_stone_pcs_conserved(doc)
		msg = frappe.utils.strip_html(str(cm.exception))
		self.assertIn(_D_ITEM, msg)
		self.assertIn("96", msg)

	def test_finished_goods_declaring_fewer_than_the_source_is_refused(self):
		doc = self._doc(
			[{"row_material": _D_ITEM, "pcs": 48}],
			[{"row_material": _D_ITEM, "pcs": 24}],
		)
		with self.assertRaises(frappe.exceptions.ValidationError):
			_validate_stone_pcs_conserved(doc)

	def test_it_does_not_catch_an_inflated_SOURCE(self):
		# Worth pinning, so nobody mistakes this guard for protection it does not give.
		# When the source table itself over-counts -- the warehouse-split duplication,
		# where one batch's whole count was handed to each warehouse row -- the finished
		# goods are derived from that same inflated source, so the two agree and this
		# invariant sees nothing. Source-side attribution is what prevents that; see
		# TestSedAttributesGranularity.
		doc = self._doc(
			[
				{"row_material": _D_ITEM, "pcs": 48},
				{"row_material": _D_ITEM, "pcs": 48},
			],
			[{"row_material": _D_ITEM, "pcs": 96}],
		)
		_validate_stone_pcs_conserved(doc)

	def test_counts_split_across_manufacturing_ids_still_sum(self):
		doc = self._doc(
			[{"row_material": _D_ITEM, "pcs": 48}],
			[
				{"row_material": _D_ITEM, "pcs": 24},
				{"row_material": _D_ITEM, "pcs": 24},
			],
		)
		_validate_stone_pcs_conserved(doc)

	def test_metal_pcs_is_not_conserved(self):
		# A metal row's pcs means "one physical piece", not a count to reconcile.
		doc = self._doc(
			[
				{"row_material": _LIVE_ITEM, "pcs": 1},
				{"row_material": _LIVE_ITEM, "pcs": 1},
			],
			[{"row_material": _LIVE_ITEM, "pcs": 1}],
		)
		_validate_stone_pcs_conserved(doc)

	def test_gemstones_are_covered_too(self):
		doc = self._doc(
			[{"row_material": "G-RUBY-3MM", "pcs": 4}],
			[{"row_material": "G-RUBY-3MM", "pcs": 8}],
		)
		with self.assertRaises(frappe.exceptions.ValidationError):
			_validate_stone_pcs_conserved(doc)

	def test_item_missing_from_the_source_is_left_to_the_weight_check(self):
		doc = self._doc([], [{"row_material": _D_ITEM, "pcs": 12}])
		_validate_stone_pcs_conserved(doc)

	def test_zero_counts_on_both_sides_pass(self):
		doc = self._doc(
			[{"row_material": _D_ITEM, "pcs": 0}],
			[{"row_material": _D_ITEM, "pcs": 0}],
		)
		_validate_stone_pcs_conserved(doc)


class TestMixedProvenanceAndRemainingStones(IntegrationTestCase):
	"""C3: an unlinked reservation in a group that also holds a linked one still gets its own
	fallback share. F2: a reservation rebuilt smaller by a partial receive or a loss keeps its
	original link, so the stones still held are reconciled against what this job's receive and
	loss entries took out -- never derived from weight, and refused when it cannot be worked out.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	@staticmethod
	def _sed(name, pcs, qty, item=_D_ITEM, batch=_D_BATCH):
		return frappe._dict(
			name=name,
			item_code=item,
			batch_no=batch,
			pcs=pcs,
			qty=qty,
			transfer_qty=qty,
			creation="2026-10-01 10:00:00",
			custom_sub_setting_type=None,
			inventory_type=None,
			customer=None,
		)

	@staticmethod
	def _row(parts, warehouse=_WAXING, item=_D_ITEM, batch=_D_BATCH):
		return {
			"item_code": item,
			"batch_no": batch,
			"warehouse": warehouse,
			"qty": sum(p["qty"] for p in parts),
			"sres": [p["sre"] for p in parts],
			"seds": [p["sed"] for p in parts if p["sed"]],
			"parts": parts,
		}

	def _attrs(self, rows, linked=(), history=(), consumed=None):
		linked = {s.name: s for s in linked}

		def get_all(doctype, filters=None, fields=None, pluck=None, **kwargs):
			if doctype == "Stock Entry Detail" and "name" in (filters or {}):
				return [linked[n] for n in filters["name"][1] if n in linked]
			if doctype == "Manufacturing Operation":
				return ["MOP-1"]
			if doctype == "Stock Entry Detail":
				return list(history)
			return []

		with (
			patch(f"{_SNC_MODULE}.frappe.get_all", side_effect=get_all),
			patch(
				f"{_SNC_MODULE}._consuming_rows", return_value=list(consumed or [])
			) as consuming,
		):
			attrs = _sed_attributes_for(rows, ["MWO-1"])
		return attrs, consuming

	def _pcs(self, attrs, warehouse=_WAXING):
		return attrs[(_D_ITEM, _D_BATCH, warehouse)]["pcs"]

	# ------------------------------------------------------------------ C3
	def test_a_linked_and_an_unlinked_reservation_count_both(self):
		rows = [
			self._row(
				[
					{"sre": "s1", "sed": "sedA", "qty": 0.6},
					{"sre": "s2", "sed": None, "qty": 0.2},
				]
			)
		]
		attrs, _c = self._attrs(
			rows,
			linked=[self._sed("sedA", 40, 0.6)],
			history=[self._sed("sedOld", 8, 0.2)],
		)
		self.assertEqual(self._pcs(attrs), 48)

	def test_a_link_to_a_missing_row_falls_back_like_an_unlinked_one(self):
		rows = [
			self._row(
				[
					{"sre": "s1", "sed": "sedA", "qty": 0.6},
					{"sre": "s2", "sed": "sedGone", "qty": 0.2},
				]
			)
		]
		attrs, _c = self._attrs(
			rows,
			linked=[self._sed("sedA", 40, 0.6)],
			history=[self._sed("sedOld", 8, 0.2)],
		)
		self.assertEqual(self._pcs(attrs), 48)

	def test_an_all_linked_group_takes_no_fallback(self):
		rows = [self._row([{"sre": "s1", "sed": "sedA", "qty": 0.6}])]
		attrs, _c = self._attrs(
			rows,
			linked=[self._sed("sedA", 40, 0.6)],
			history=[self._sed("sedOld", 8, 0.2)],
		)
		self.assertEqual(self._pcs(attrs), 40)

	# ------------------------------------------------------------------ F2
	def test_nothing_taken_out_keeps_the_linked_count(self):
		rows = [self._row([{"sre": "s1", "sed": "sedA", "qty": 2.0}])]
		attrs, consuming = self._attrs(rows, linked=[self._sed("sedA", 2, 2.0)])
		self.assertEqual(self._pcs(attrs), 2)
		consuming.assert_not_called()

	def test_a_partial_receive_leaves_only_the_remaining_stones(self):
		"""Dhinesh's case: 2 ct / 2 stones in, 1 ct / 1 stone received, 1 ct still reserved."""
		rows = [self._row([{"sre": "s2", "sed": "sedA", "qty": 1.0}])]
		attrs, _c = self._attrs(
			rows,
			linked=[self._sed("sedA", 2, 2.0)],
			consumed=[frappe._dict(qty=1.0, transfer_qty=1.0, pcs="1")],
		)
		self.assertEqual(self._pcs(attrs), 1)

	def test_a_loss_and_a_receive_are_both_subtracted(self):
		rows = [self._row([{"sre": "s3", "sed": "sedA", "qty": 0.5}])]
		attrs, _c = self._attrs(
			rows,
			linked=[self._sed("sedA", 10, 2.0)],
			consumed=[
				frappe._dict(qty=1.0, transfer_qty=1.0, pcs="5"),
				frappe._dict(qty=0.5, transfer_qty=0.5, pcs="3"),
			],
		)
		self.assertEqual(self._pcs(attrs), 2)

	def test_entries_that_do_not_explain_the_difference_are_refused(self):
		rows = [self._row([{"sre": "s2", "sed": "sedA", "qty": 1.0}])]
		with self.assertRaises(frappe.ValidationError) as ctx:
			self._attrs(
				rows,
				linked=[self._sed("sedA", 2, 2.0)],
				consumed=[frappe._dict(qty=0.4, transfer_qty=0.4, pcs="1")],
			)
		self.assertIn(_D_ITEM, str(ctx.exception))

	def test_a_consuming_row_without_pieces_is_refused(self):
		rows = [self._row([{"sre": "s2", "sed": "sedA", "qty": 1.0}])]
		with self.assertRaises(frappe.ValidationError):
			self._attrs(
				rows,
				linked=[self._sed("sedA", 2, 2.0)],
				consumed=[frappe._dict(qty=1.0, transfer_qty=1.0, pcs="")],
			)

	def test_a_partly_consumed_batch_split_over_warehouses_is_refused(self):
		rows = [
			self._row([{"sre": "s1", "sed": "sedA", "qty": 0.5}], warehouse=_WAXING),
			self._row(
				[{"sre": "s2", "sed": "sedA", "qty": 0.5}], warehouse=_MODEL_MAKING
			),
		]
		with self.assertRaises(frappe.ValidationError):
			self._attrs(rows, linked=[self._sed("sedA", 4, 2.0)])

	def test_metal_is_never_reconciled(self):
		metal = "M-G-22KT-91.9-Y"
		rows = [
			self._row(
				[{"sre": "s1", "sed": "sedM", "qty": 1.0}], item=metal, batch="MB-1"
			)
		]
		attrs, consuming = self._attrs(
			rows, linked=[self._sed("sedM", 0, 3.0, item=metal, batch="MB-1")]
		)
		consuming.assert_not_called()
		self.assertIn((metal, "MB-1", _WAXING), attrs)


class TestSncWithoutSourceRows(IntegrationTestCase):
	"""An SNC inserted before anything was reserved against its job renders no rows.

	It is filled on the next draft save, and a submit with no source rows stops at
	validate_qty instead of making a Manufacture entry that consumes nothing.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	def _doc(self, docstatus=0):
		doc = frappe.new_doc("Serial Number Creator")
		doc.manufacturing_work_order = "MWO-TEST-001"
		doc.manufacturing_operation = "MOP-TEST-001"
		doc.docstatus = docstatus
		return doc

	def test_submit_without_source_rows_is_refused(self):
		with patch(
			f"{_SNC_MODULE}.to_prepare_data_for_make_mnf_stock_entry"
		) as cascade:
			with self.assertRaisesRegex(
				frappe.ValidationError, "No reserved material found"
			):
				self._doc(docstatus=1).on_submit()
		cascade.assert_not_called()

	@patch(f"{_SNC_MODULE}.split_source_rows_by_reservation")
	@patch(f"{_SNC_MODULE}.SerialNumberCreator._compute_total_weight")
	@patch(f"{_SNC_MODULE}.SerialNumberCreator._render_fg_details")
	def test_an_empty_draft_is_rendered_on_save(self, render, weight, _split):
		self._doc().validate()

		render.assert_called_once()
		# Nothing is reserved yet, so nothing came back to weigh.
		weight.assert_not_called()

	@patch(f"{_SNC_MODULE}.split_source_rows_by_reservation")
	@patch(f"{_SNC_MODULE}.SerialNumberCreator._render_fg_details")
	def test_a_submit_does_not_render(self, render, _split):
		self._doc(docstatus=1).validate()

		render.assert_not_called()

	@patch(f"{_SNC_MODULE}.split_source_rows_by_reservation")
	@patch(f"{_SNC_MODULE}.SerialNumberCreator._render_fg_details")
	def test_a_draft_with_rows_is_not_rendered_again(self, render, _split):
		doc = self._doc()
		doc.append("source_table", {"row_material": _LIVE_ITEM, "qty": 1})
		doc.validate()

		render.assert_not_called()
