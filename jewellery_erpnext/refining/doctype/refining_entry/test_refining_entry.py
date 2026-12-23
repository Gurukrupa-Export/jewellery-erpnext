import re
from collections import defaultdict
from unittest.mock import patch

import frappe
from frappe.model.workflow import apply_workflow
from frappe.tests import IntegrationTestCase, UnitTestCase
from frappe.utils import flt, today

from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation.manufacturing_operation import (
	UNUSED_TARGET_TEMPLATES,
	_create_scrap_batch,
	_resolve_unused_loose_item,
	create_scrap_wo_stock_entry,
	get_make_scrap_entry_rows,
)
from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation.test_manufacturing_operation import (
	dir_for_issue,
	dir_for_receive,
	mop_log_creation,
)
from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_work_order.test_manufacturing_work_order import (
	create_pmo,
)
from jewellery_erpnext.jewellery_erpnext.doctype.serial_number_creator.test_serial_number_creator import (
	create_snc,
)
from jewellery_erpnext.patches.rename_refining_scrap_terminology_data import (
	_apply_swap as apply_terminology_swap,
)
from jewellery_erpnext.patches.rename_refining_scrap_terminology_data import (
	_clear_sentinel as clear_swap_sentinel,
)
from jewellery_erpnext.patches.rename_refining_scrap_terminology_data import (
	_set_sentinel as set_swap_sentinel,
)
from jewellery_erpnext.patches.rename_refining_scrap_terminology_data import (
	execute as swap_terminology,
)
from jewellery_erpnext.patches.rename_refining_scrap_terminology_metadata import (
	RENAMED_SELECTS,
)
from jewellery_erpnext.refining.constants import (
	BATCH_TYPE_UNUSED,
	REFINING_TYPE_OPTIONS,
	REFINING_TYPE_SCRAP,
	REFINING_TYPE_SERIAL,
	REFINING_TYPE_UNUSED,
	REFINING_TYPE_WORK_ORDER,
	REFINING_TYPES,
	SOURCE_TYPE_SCRAP,
	SOURCE_TYPE_UNUSED,
)
from jewellery_erpnext.refining.doctype.refinery_price_list.refinery_price_list import (
	build_refinery_price_index,
)
from jewellery_erpnext.refining.doctype.refining_entry.refining_entry import (
	PURE_LOSS_ITEM,
	resolve_refining_defaults,
	split_rounded,
)
from jewellery_erpnext.unused_loose_audit import run_unused_loose_audit

#: Scrap Refining is the operator's weigh-in type: validate_quantities requires a
#: Physical Quantity > 0. Tests that exercise something else (restrictions, the rename
#: patch) still have to supply one.
#:
#: Deliberately far larger than anything the shared test site accumulates in
#: "Waxing Scrap - T": these tests all run against ONE site and every loss_entry() call
#: receipts another 4.38 g that the next Scrap Refining entry auto-fetches, so the system
#: quantity depends on how many tests ran first — i.e. on the alphabetical method order.
#: A fixed, generously large weigh-in keeps difference_quantity positive wherever the test
#: lands. Assert on system_quantity, never on this number.
PLACEHOLDER_PHYSICAL_QTY = 500.0


class TestRefiningEntry(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		cls.flt_pre = int(frappe.get_single_value("System Settings", "float_precision"))
		cls.branch = frappe.get_value("Branch", {"branch_name": "Test Branch"}, "name")
		return

	def test_scrap_refining_entry(self):
		loss_entry()
		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Scrap Refining"
		re.company = "Test_Company"
		re.department = "Waxing - T"
		re.refining_department = "Refinery - T"
		re.manufacturer = "Shubh"
		re.from_date = today()
		re.to_date = today()
		# Positive weigh-in so the first save clears validate_quantities; the real figure is
		# derived below, once the auto-fetch has populated System Quantity.
		re.physical_quantity = PLACEHOLDER_PHYSICAL_QTY
		re.save()

		# "Waxing Scrap - T" is shared by the whole suite and every loss_entry() receipts
		# another 4.38 g into it, so the fetched system quantity depends on how many tests
		# ran before this one — i.e. on alphabetical method order. Derive the weigh-in from
		# what was actually fetched, keeping the 0.89 g of physical-over-system excess these
		# tests exercise, instead of a fixed 5.27 total that only held while this test ran
		# first and that silently goes NEGATIVE once enough scrap has accumulated.
		re.physical_quantity = flt(re.system_quantity) + 0.89

		re.append(
			"material_items",
			{
				"item_code": "Cap",
				"item_group": "Tools & Accessories",
				"qty": re.physical_quantity - re.system_quantity,
				"source_type": "Scrap",
			},
		)
		re.save()

		self.assertGreater(re.physical_quantity, re.expected_recovery)

		apply_workflow(re, "Send for Verification")
		apply_workflow(re, "Submit")

		re.reload()

		self.assertIsNotNone(re.material_transfer_se)
		self.assertIsNotNone(re.receiving_se)

		se1 = frappe.get_doc("Stock Entry", re.material_transfer_se)
		se2 = frappe.get_doc("Stock Entry", re.receiving_se)

		self.assertEqual(se1.stock_entry_type, "Material Transfer")
		for item in se1.items:
			self.assertEqual(item.s_warehouse, re.warehouse)
			self.assertEqual(item.t_warehouse, re.refining_warehouse)

		# The material table aggregates per ITEM, while the transfer splits per BATCH — one
		# row per loss_entry() receipt still sitting in the scrap warehouse — so the two
		# agree on totals, not row for row. Comparing se1.items[i] to material_items[i]
		# only held while this test ran first and each item had exactly one batch.
		transferred = defaultdict(float)
		for item in se1.items:
			transferred[item.item_code] += flt(item.qty)
		fetched = re.material_items[:2]
		self.assertEqual(len(transferred), len(fetched))
		for row in fetched:
			self.assertEqual(
				flt(transferred[row.item_code], self.flt_pre),
				flt(row.qty, self.flt_pre),
			)

		self.assertEqual(se2.stock_entry_type, "Material Receipt")
		self.assertEqual(se2.items[0].t_warehouse, re.refining_warehouse)
		self.assertEqual(se2.items[0].item_code, re.material_items[2].item_code)
		self.assertEqual(
			se2.items[0].qty, round(re.material_items[2].qty, self.flt_pre)
		)

		dre = frappe.get_doc("Refining Entry", re.receive_materials())
		dre.generate_recovery_table()

		purity_qty = defaultdict(int)
		for row in dre.material_items:
			if "18KT" in row.item_code.split("-"):
				purity_qty["18KT"] += row.qty
			if "22KT" in row.item_code.split("-"):
				purity_qty["22KT"] += row.qty

		for row in dre.gold_recovery_details:
			self.assertEqual(row.input_weight, purity_qty[row.karat])

		dre.start_refining()
		# 3.578 g was the pure content of ONE loss_entry() sweep — i.e. a 100% recovery,
		# zero loss. Once the scrap warehouse accumulates, a fixed figure silently becomes a
		# PARTIAL recovery and the repack's output rows no longer match actual_recovery.
		# Recover the whole pure input so the scenario stays "fully recovered" wherever this
		# test lands in the alphabetical run order; on a site where only one sweep exists
		# this is still exactly 3.578.
		full_recovery = flt(
			sum(flt(row.pure_gold_weight) for row in dre.gold_recovery_details), 3
		)
		dre.distribute_recovered_gold(full_recovery)

		self.assertEqual(dre.actual_recovery, full_recovery)

		dre.verify_recovery()
		dre.complete_refining()

		self.assertIsNotNone(dre.repack_se)

		se3 = frappe.get_doc("Stock Entry", dre.repack_se)
		self.assertEqual(se3.stock_entry_type, "Manufacture")
		self.assertEqual(se3.custom_refining_entry, dre.name)
		# Same per-ITEM table against per-BATCH stock entry as se1 above: the repack issues
		# one row per batch, so the consumption side agrees on totals, not row for row.
		consumed = defaultdict(float)
		for item in se3.items:
			if not item.s_warehouse:
				continue
			self.assertEqual(item.s_warehouse, "Refining RM - T")
			self.assertIsNone(item.t_warehouse)
			consumed[item.item_code] += flt(item.qty)

		self.assertEqual(
			sorted(consumed), sorted(row.item_code for row in dre.material_items)
		)
		for row in dre.material_items:
			self.assertEqual(
				flt(consumed[row.item_code], self.flt_pre),
				flt(row.qty, self.flt_pre),
			)

		self.assertIsNone(se3.items[-1].s_warehouse)
		self.assertEqual(se3.items[-1].t_warehouse, "Refining RM - T")
		self.assertEqual(se3.items[-1].item_code, "M-G-24KT-99.9-Y")
		self.assertEqual(se3.items[-1].qty, dre.actual_recovery)

		dre.transfer_recovered_materials()

		se4 = frappe.get_doc("Stock Entry", dre.transfer_se)
		self.assertEqual(se4.stock_entry_type, "Material Transfer")
		self.assertEqual(se4.custom_refining_entry, dre.name)
		self.assertEqual(se4.items[0].s_warehouse, "Refining RM - T")
		self.assertEqual(se4.items[0].t_warehouse, "Central RM - T")
		self.assertEqual(se4.items[0].item_code, "M-G-24KT-99.9-Y")
		self.assertEqual(se4.items[0].qty, dre.actual_recovery)

	def test_work_order_refining(self):
		mwo = mwo_semi_finished_goods(self)
		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Work Order Refining"
		re.company = "Test_Company"
		re.department = "Waxing - T"
		re.refining_department = "Refinery - T"
		re.manufacturer = "Shubh"
		re.scan_mwo_action(mwo.name)
		re.save()

		apply_workflow(re, "Send for Verification")
		apply_workflow(re, "Submit")
		self.assertEqual(
			frappe.db.get_value(
				"Manufacturing Operation",
				re.mwo_details[0].manufacturing_operation,
				"gross_wt",
			),
			0,
		)

		self.assertIsNotNone(re.material_transfer_se)

		se1 = frappe.get_doc("Stock Entry", re.material_transfer_se)
		self.assertEqual(se1.stock_entry_type, "Material Transfer")
		self.assertEqual(se1.items[0].s_warehouse, "MPM WO - T")
		self.assertEqual(se1.items[0].t_warehouse, re.refining_warehouse)
		self.assertEqual(se1.items[0].item_code, re.material_items[0].item_code)
		self.assertEqual(se1.items[0].qty, re.material_items[0].qty)
		self.assertEqual(se1.items[1].item_code, re.material_items[1].item_code)
		self.assertEqual(se1.items[1].qty, re.material_items[1].qty)

		dre = frappe.get_doc("Refining Entry", re.receive_materials())
		dre.generate_recovery_table()

		purity_qty = defaultdict(int)
		for row in dre.material_items:
			if "18KT" in row.item_code.split("-"):
				purity_qty["18KT"] += row.qty
			if "22KT" in row.item_code.split("-"):
				purity_qty["22KT"] += row.qty

		for row in dre.gold_recovery_details:
			self.assertEqual(row.input_weight, purity_qty[row.karat])

		dre.start_refining()
		dre.distribute_recovered_gold(1.191)
		dre.recovered_diamond[0].recovered_weight = 0.925

		self.assertEqual(dre.actual_recovery, 1.191)

		dre.verify_recovery()
		dre.complete_refining()

		self.assertIsNotNone(dre.repack_se)

		se2 = frappe.get_doc("Stock Entry", dre.repack_se)
		self.assertEqual(se2.stock_entry_type, "Manufacture")
		self.assertEqual(se2.custom_refining_entry, dre.name)
		for i in range(len(dre.material_items)):
			self.assertEqual(se2.items[i].s_warehouse, "Refining RM - T")
			self.assertIsNone(se2.items[i].t_warehouse)
			self.assertEqual(se2.items[i].item_code, dre.material_items[i].item_code)
			self.assertEqual(se2.items[i].qty, dre.material_items[i].qty)

		self.assertIsNone(se2.items[-1].s_warehouse)
		self.assertEqual(se2.items[-1].t_warehouse, "Refining RM - T")
		self.assertEqual(se2.items[-1].item_code, "D-NT-RO-6B-+9-9.5")
		self.assertEqual(se2.items[-1].qty, 0.925)

		self.assertIsNone(se2.items[-2].s_warehouse)
		self.assertEqual(se2.items[-2].t_warehouse, "Refining RM - T")
		self.assertEqual(se2.items[-2].item_code, "M-G-24KT-99.9-Y")
		self.assertEqual(se2.items[-2].qty, dre.actual_recovery)

		dre.transfer_recovered_materials()

		self.assertIsNotNone(dre.transfer_se)

		se3 = frappe.get_doc("Stock Entry", dre.transfer_se)
		self.assertEqual(se3.stock_entry_type, "Material Transfer")
		self.assertEqual(se3.custom_refining_entry, dre.name)
		self.assertEqual(se3.items[0].s_warehouse, "Refining RM - T")
		self.assertEqual(se3.items[0].t_warehouse, "Central RM - T")
		self.assertEqual(se3.items[0].item_code, "M-G-24KT-99.9-Y")
		self.assertEqual(se3.items[0].qty, dre.actual_recovery)
		self.assertEqual(se3.items[1].item_code, "D-NT-RO-6B-+9-9.5")
		self.assertEqual(se3.items[1].qty, 0.925)

	def test_serial_no_refining(self):
		snc = create_snc(self)
		snc.submit()
		sn = frappe.get_doc("Serial No", snc.fg_serial_no)

		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Serial Number Refining"
		re.company = "Test_Company"
		re.department = "Tagging - T"
		re.warehouse = "Tagging FG - T"
		re.refining_department = "Refinery - T"
		re.manufacturer = "Shubh"
		re.scan_serial_no_action(sn.name)
		# The as-built BOM lists only what the piece consumed. It used to carry the finished item
		# itself (the design code, 1 Nos), which this test dropped by popping the last line; that
		# row no longer exists, so every line here is real material. Pinned by content, not
		# position: refining fetches BOM Items without an order, so line order is not a contract.
		bom_lines = {
			row.item_code: row
			for row in re.material_items
			if row.source_type == "BOM Component"
		}
		self.assertEqual(set(bom_lines), {"M-G-22KT-91.6-Y", "D-NT-RO-6B-+9-9.5"})
		self.assertEqual(flt(bom_lines["M-G-22KT-91.6-Y"].qty), 1.3)
		self.assertEqual(
			[
				row.source_type
				for row in re.material_items
				if row.item_code == sn.item_code
			],
			["Serial Number"],
		)
		re.save()

		apply_workflow(re, "Send for Verification")
		apply_workflow(re, "Submit")

		self.assertIsNotNone(re.material_transfer_se)

		se1 = frappe.get_doc("Stock Entry", re.material_transfer_se)
		self.assertEqual(se1.stock_entry_type, "Material Transfer")
		self.assertEqual(se1.items[0].s_warehouse, re.warehouse)
		self.assertEqual(se1.items[0].t_warehouse, re.refining_warehouse)
		self.assertEqual(se1.items[0].item_code, re.material_items[0].item_code)
		self.assertEqual(se1.items[0].qty, re.material_items[0].qty)

		dre = frappe.get_doc("Refining Entry", re.receive_materials())
		dre.generate_recovery_table()

		purity_qty = defaultdict(int)
		for row in dre.material_items:
			if "18KT" in row.item_code.split("-"):
				purity_qty["18KT"] += row.qty
			if "22KT" in row.item_code.split("-"):
				purity_qty["22KT"] += row.qty

		for row in dre.gold_recovery_details:
			self.assertEqual(row.input_weight, purity_qty[row.karat])

		dre.start_refining()
		dre.distribute_recovered_gold(1.191)
		dre.recovered_diamond[0].recovered_weight = 0.925

		self.assertEqual(dre.actual_recovery, 1.191)

		dre.verify_recovery()
		dre.complete_refining()
		self.assertIsNotNone(dre.repack_se)

		se2 = frappe.get_doc("Stock Entry", dre.repack_se)
		self.assertEqual(se2.stock_entry_type, "Manufacture")
		self.assertEqual(se2.custom_refining_entry, dre.name)
		self.assertEqual(se2.items[0].s_warehouse, "Refining RM - T")
		self.assertEqual(se2.items[0].item_code, dre.material_items[0].item_code)
		self.assertEqual(se2.items[0].qty, dre.material_items[0].qty)

		self.assertIsNone(se2.items[-1].s_warehouse)
		self.assertEqual(se2.items[-1].t_warehouse, "Refining RM - T")
		self.assertEqual(se2.items[-1].item_code, "D-NT-RO-6B-+9-9.5")
		self.assertEqual(se2.items[-1].qty, 0.925)

		self.assertIsNone(se2.items[-2].s_warehouse)
		self.assertEqual(se2.items[-2].t_warehouse, "Refining RM - T")
		self.assertEqual(se2.items[-2].item_code, "M-G-24KT-99.9-Y")
		self.assertEqual(se2.items[-2].qty, dre.actual_recovery)

		dre.transfer_recovered_materials()

		self.assertIsNotNone(dre.transfer_se)

		se4 = frappe.get_doc("Stock Entry", dre.transfer_se)
		self.assertEqual(se4.stock_entry_type, "Material Transfer")
		self.assertEqual(se4.custom_refining_entry, dre.name)
		self.assertEqual(se4.items[0].s_warehouse, "Refining RM - T")
		self.assertEqual(se4.items[0].t_warehouse, "Central RM - T")
		self.assertEqual(se4.items[0].item_code, "M-G-24KT-99.9-Y")
		self.assertEqual(se4.items[0].qty, dre.actual_recovery)
		self.assertEqual(se4.items[1].item_code, "D-NT-RO-6B-+9-9.5")
		self.assertEqual(se4.items[1].qty, 0.925)

		self.assertEqual(
			frappe.db.get_value("Serial No", dre.material_items[0].serial_no, "status"),
			"Inactive",
		)

	def test_unused_loose_material_refining(self):
		mwo = mwo_semi_finished_goods(self)
		mwo.reload()
		doc = frappe.get_doc("Manufacturing Operation", mwo.manufacturing_operation)
		rtn = get_make_scrap_entry_rows(doc.name)
		receive_entry = []
		for i in range(len(rtn["rows"])):
			receive_entry.append(
				{
					"idx": i,
					"stock_reservation_entry": rtn["rows"][i][
						"stock_reservation_entry"
					],
					"stock_reservation_entry_detail": rtn["rows"][i][
						"stock_reservation_entry_detail"
					],
					"item_code": rtn["rows"][i]["item_code"],
					"s_warehouse": rtn["rows"][i]["s_warehouse"],
					"qty": rtn["rows"][i]["reserved_qty"],
					# Stones go back with their pcs: a full receive of a D/G batch must
					# carry its whole count (create_mr_wo_stock_entry).
					"pcs": rtn["rows"][i].get("available_to_receive_pcs") or 0,
					"batch_no": rtn["rows"][i]["batch_no"],
				}
			)

		se_data = {
			"manufacturing_work_order": doc.manufacturing_work_order,
			"manufacturing_operation": doc.name,
			"manufacturing_order": doc.manufacturing_order,
			"department": doc.department,
			"receive_items": receive_entry,
		}
		# "Waxing RM - T" is shared by the whole suite, and get_scrap_items_balance() sweeps
		# EVERY Unused/Loose Material batch sitting in it — including the ones other tests
		# minted. Record which batches this entry creates so the refining entry below is
		# built from exactly one MWO's material, whatever else has accumulated.
		before = set(frappe.get_all("Batch", pluck="name"))
		create_scrap_wo_stock_entry(se_data)
		minted = set(frappe.get_all("Batch", pluck="name")) - before

		# The received material is booked onto the DEDICATED unused/loose item, not onto
		# the production code it was issued as. Rows with no mapping (diamonds, gemstones)
		# keep their own code, so assert the absence of M/F rather than the presence of
		# only the targets. The metal target is named per convention — "ML" on this site,
		# "Metal Unused/Loose Material" on one that created the descriptive template —
		# so accept either rather than pinning the suite to one item master.
		minted_templates = {
			frappe.db.get_value("Item", item, "variant_of")
			for item in frappe.get_all(
				"Batch", {"name": ["in", list(minted)]}, pluck="item"
			)
		}
		self.assertTrue(
			minted_templates & set(UNUSED_TARGET_TEMPLATES["metal"]),
			f"no metal unused/loose batch was minted: {minted_templates}",
		)
		self.assertFalse(
			minted_templates & {"M", "F"},
			f"unused/loose batches must not stay on the production item: {minted_templates}",
		)

		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Unused/Loose Material Refining"
		re.company = "Test_Company"
		re.department = "Waxing - T"
		re.warehouse = "Waxing RM - T"
		re.refining_department = "Refinery - T"
		re.manufacturer = "Shubh"
		re.save()

		selected = [
			row for row in re.get_scrap_items_balance() if row.get("batch_no") in minted
		]
		for row in selected:
			re.append(
				"material_items",
				{
					"item_code": row.get("item_code"),
					"item_group": row.get("item_group"),
					"warehouse": row.get("warehouse"),
					"batch_no": row.get("batch_no"),
					"qty": row.get("qty"),
					"uom": row.get("uom"),
					"purity": row.get("purity"),
					"source_type": "Unused/Loose Material",
				},
			)
		re.save()

		apply_workflow(re, "Send for Verification")
		apply_workflow(re, "Submit")

		re.reload()

		se1 = frappe.get_doc("Stock Entry", re.material_transfer_se)
		self.assertEqual(se1.stock_entry_type, "Material Transfer")
		self.assertEqual(se1.items[0].s_warehouse, re.warehouse)
		self.assertEqual(se1.items[0].t_warehouse, re.refining_warehouse)
		self.assertEqual(se1.items[0].item_code, re.material_items[0].item_code)
		self.assertEqual(se1.items[0].qty, re.material_items[0].qty)

		dre = frappe.get_doc("Refining Entry", re.receive_materials())
		dre.generate_recovery_table()

		purity_qty = defaultdict(int)
		for row in dre.material_items:
			if "18KT" in row.item_code.split("-"):
				purity_qty["18KT"] += row.qty
			if "22KT" in row.item_code.split("-"):
				purity_qty["22KT"] += row.qty

		for row in dre.gold_recovery_details:
			self.assertEqual(row.input_weight, purity_qty[row.karat])

		dre.start_refining()
		dre.distribute_recovered_gold(1.191)
		dre.recovered_diamond[0].recovered_weight = 0.925

		self.assertEqual(dre.actual_recovery, 1.191)

		dre.verify_recovery()
		dre.complete_refining()
		self.assertIsNotNone(dre.repack_se)

		se2 = frappe.get_doc("Stock Entry", dre.repack_se)
		self.assertEqual(se2.stock_entry_type, "Manufacture")
		self.assertEqual(se2.custom_refining_entry, dre.name)
		self.assertEqual(se2.items[0].s_warehouse, "Refining RM - T")
		self.assertEqual(se2.items[0].item_code, dre.material_items[0].item_code)
		self.assertEqual(se2.items[0].qty, dre.material_items[0].qty)

		self.assertIsNone(se2.items[-1].s_warehouse)
		self.assertEqual(se2.items[-1].t_warehouse, "Refining RM - T")
		self.assertEqual(se2.items[-1].item_code, "D-NT-RO-6B-+9-9.5")
		self.assertEqual(se2.items[-1].qty, 0.925)

		self.assertIsNone(se2.items[-2].s_warehouse)
		self.assertEqual(se2.items[-2].t_warehouse, "Refining RM - T")
		self.assertEqual(se2.items[-2].item_code, "M-G-24KT-99.9-Y")
		self.assertEqual(se2.items[-2].qty, dre.actual_recovery)

		dre.transfer_recovered_materials()

		self.assertIsNotNone(dre.transfer_se)

		se4 = frappe.get_doc("Stock Entry", dre.transfer_se)
		self.assertEqual(se4.stock_entry_type, "Material Transfer")
		self.assertEqual(se4.custom_refining_entry, dre.name)
		self.assertEqual(se4.items[0].s_warehouse, "Refining RM - T")
		self.assertEqual(se4.items[0].t_warehouse, "Central RM - T")
		self.assertEqual(se4.items[0].item_code, "M-G-24KT-99.9-Y")
		self.assertEqual(se4.items[0].qty, dre.actual_recovery)
		self.assertEqual(se4.items[1].item_code, "D-NT-RO-6B-+9-9.5")
		self.assertEqual(se4.items[1].qty, 0.925)

	def test_unused_loose_material_employee_filter(self):
		"""Employee-wise issuance: Receive Unused/Loose Material stamps the operation's
		employee onto the minted batch (Batch.custom_employee), and Unused/Loose Material
		Refining returns only that employee's batches when an Employee is selected."""
		emp = "HR-EMP-00002"
		mwo = mwo_semi_finished_goods(self)
		mwo.reload()
		doc = frappe.get_doc("Manufacturing Operation", mwo.manufacturing_operation)
		# Attribute the operation (and thus its scrap) to a known employee so the minted
		# Scrap batch is stamped with custom_employee (see _create_scrap_batch).
		doc.db_set("employee", emp)

		rtn = get_make_scrap_entry_rows(doc.name)
		receive_entry = []
		for i in range(len(rtn["rows"])):
			receive_entry.append(
				{
					"idx": i,
					"stock_reservation_entry": rtn["rows"][i][
						"stock_reservation_entry"
					],
					"stock_reservation_entry_detail": rtn["rows"][i][
						"stock_reservation_entry_detail"
					],
					"item_code": rtn["rows"][i]["item_code"],
					"s_warehouse": rtn["rows"][i]["s_warehouse"],
					"qty": rtn["rows"][i]["reserved_qty"],
					# Stones go back with their pcs: a full receive of a D/G batch must
					# carry its whole count (create_mr_wo_stock_entry).
					"pcs": rtn["rows"][i].get("available_to_receive_pcs") or 0,
					"batch_no": rtn["rows"][i]["batch_no"],
				}
			)

		se_data = {
			"manufacturing_work_order": doc.manufacturing_work_order,
			"manufacturing_operation": doc.name,
			"manufacturing_order": doc.manufacturing_order,
			"department": doc.department,
			"receive_items": receive_entry,
		}
		before = set(frappe.get_all("Batch", pluck="name"))
		create_scrap_wo_stock_entry(se_data)
		fresh = set(frappe.get_all("Batch", pluck="name")) - before

		# Part B: the freshly minted Scrap batch(es) carry the operation's employee.
		# Scoped to what THIS receive minted: the warehouse and the employee are shared by
		# the whole suite, so an unscoped query also returns batches left by other tests —
		# and, on a site that is reused rather than rebuilt, by earlier runs.
		minted = fresh & set(
			frappe.get_all(
				"Batch",
				{"custom_batch_type": "Unused/Loose Material", "custom_employee": emp},
				pluck="name",
			)
		)
		self.assertTrue(
			minted, "Receive-Scrap must stamp the operation employee on the Scrap batch"
		)
		# ...and they sit on the unused/loose item, never on the production code.
		self.assertFalse(
			{
				frappe.db.get_value("Item", item, "variant_of")
				for item in frappe.get_all(
					"Batch", {"name": ["in", list(minted)]}, pluck="item"
				)
			}
			& {"M", "F"}
		)

		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Unused/Loose Material Refining"
		re.company = "Test_Company"
		re.department = "Waxing - T"
		re.warehouse = "Waxing RM - T"
		re.refining_department = "Refinery - T"
		re.manufacturer = "Shubh"
		re.save()

		# Part C: selecting the employee returns that employee's scrap batches...
		re.employee = emp
		owned = {r["batch_no"] for r in re.get_scrap_items_balance()}
		self.assertTrue(
			minted <= owned,
			"employee filter must return the selected employee's scrap batches",
		)

		# ...and a different employee (who owns no scrap here) does not see them.
		re.employee = "__NO_SUCH_EMPLOYEE__"
		other = {r["batch_no"] for r in re.get_scrap_items_balance()}
		self.assertFalse(
			minted & other, "a non-owning employee must not see the scrap batches"
		)

	# --- Unused/loose target item resolution (Receive Unused/Loose Material) ---
	#
	# The target is resolved from the TEMPLATE plus the source item's own Metal Purity
	# and Metal Colour, so nothing is pinned to a particular site's item master. Metal
	# and Finding only; anything else keeps its own item code.

	def test_unused_loose_resolver_maps_metal_to_ml(self):
		self.assertEqual(
			_resolve_unused_loose_item("M-G-22KT-91.9-Y"), "ML-G-22KT-91.9-Y"
		)

	def test_unused_loose_resolver_maps_finding_to_fl(self):
		self.assertEqual(
			_resolve_unused_loose_item("F-G-22KT-91.9-Y-CHA-KC-2.50 MM"),
			"FL-G-22KT-91.9-Y-CHA-KC-2.50 MM",
		)

	def test_unused_loose_resolver_ignores_unmapped_templates(self):
		"""Diamonds have no unused/loose counterpart — the row keeps its own item code."""
		diamond = frappe.db.get_value("Item", {"variant_of": "D"}, "name")
		self.assertTrue(diamond, "test data must contain at least one D variant")
		self.assertIsNone(_resolve_unused_loose_item(diamond))

	def _metal_variant(self, item_code, attributes):
		doc = frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": item_code,
				"item_name": item_code,
				"gst_hsn_code": "010121",
				"item_group": "Metal - V",
				"stock_uom": "Gram",
				"is_stock_item": 1,
				"variant_of": "M",
				"variant_based_on": "Item Attribute",
				"attributes": [
					dict(variant_of="M", attribute=a, attribute_value=v)
					for a, v in attributes
				],
			}
		).insert(ignore_permissions=True)
		self.addCleanup(
			frappe.delete_doc, "Item", doc.name, force=1, ignore_permissions=True
		)
		return doc

	def test_unused_loose_resolver_ignores_alloys_with_neither_attribute(self):
		"""An alloy (M-AL, M-Genia-221) carries a Metal Type but neither purity nor colour,
		so there is nothing to match on at all. It must fall through unchanged rather than
		block a receive that works today — 17 such items are live and in active stock use."""
		alloy = self._metal_variant("M-TEST-ALLOY", [("Metal Type", "Gold")])
		self.assertIsNone(_resolve_unused_loose_item(alloy.name))

	def test_unused_loose_resolver_throws_on_a_half_configured_item(self):
		"""Purity set but no colour is not an alloy — it is a half-filled item master, and
		silently keeping the material on its own code hides that. Name what is missing."""
		half = self._metal_variant(
			"M-TEST-NO-COLOUR",
			[("Metal Type", "Gold"), ("Metal Purity", "91.9")],
		)
		with self.assertRaises(frappe.ValidationError) as caught:
			_resolve_unused_loose_item(half.name)
		message = frappe.utils.strip_html(str(caught.exception))
		self.assertIn("M-TEST-NO-COLOUR", message)
		self.assertIn("Metal Colour", message)

	def test_unused_loose_resolver_throws_when_no_target_exists(self):
		frappe.db.set_value("Item", "ML-G-22KT-91.9-Y", "disabled", 1)
		try:
			with self.assertRaises(frappe.ValidationError) as caught:
				_resolve_unused_loose_item("M-G-22KT-91.9-Y")
			message = str(caught.exception)
			self.assertIn("M-G-22KT-91.9-Y", message)
			self.assertIn("91.9", message)
			self.assertIn("Yellow", message)
		finally:
			frappe.db.set_value("Item", "ML-G-22KT-91.9-Y", "disabled", 0)

	def _ml_variant(self, item_code, attributes, has_batch_no=1, template="ML"):
		"""An unused/loose target variant, cleaned up with the test."""
		doc = frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": item_code,
				"item_name": item_code,
				"gst_hsn_code": "010121",
				"item_group": "Metal - V",
				"stock_uom": "Gram",
				"is_stock_item": 1,
				"has_batch_no": has_batch_no,
				"create_new_batch": has_batch_no,
				"variant_of": template,
				"variant_based_on": "Item Attribute",
				"attributes": [
					dict(variant_of=template, attribute=a, attribute_value=v)
					for a, v in attributes
				],
			}
		).insert(ignore_permissions=True)
		self.addCleanup(
			frappe.delete_doc, "Item", doc.name, force=1, ignore_permissions=True
		)
		if not has_batch_no:
			# doc_events/item.before_insert force-sets has_batch_no = 1 for every "- V"
			# item group, so it cannot be turned off through the document API. Write it
			# after insert — the point of the fixture is a target that CANNOT be tagged.
			frappe.db.set_value(
				"Item", doc.name, {"has_batch_no": 0, "create_new_batch": 0}
			)
			doc.reload()
		return doc

	#: The colliding target the tie-break tests share: same purity + colour as
	#: ML-G-22KT-91.9-Y but a DIFFERENT attribute set (no Metal Touch), so ERPNext does not
	#: reject it as a duplicate variant while it still collides on the match key.
	_AMBIGUOUS_ML_ATTRS = (
		("Metal Type", "Gold"),
		("Metal Purity", "91.9"),
		("Metal Colour", "Yellow"),
	)

	def test_unused_loose_resolver_breaks_a_tie_on_the_remaining_attributes(self):
		"""Purity + colour alone can match several variants. When it does, the source's
		OTHER attributes decide — an exact test, never a guess. Here only
		ML-G-22KT-91.9-Y also carries the source's Metal Touch."""
		self._ml_variant("ML-TEST-AMBIGUOUS", self._AMBIGUOUS_ML_ATTRS)
		self.assertEqual(
			_resolve_unused_loose_item("M-G-22KT-91.9-Y"), "ML-G-22KT-91.9-Y"
		)

	def test_unused_loose_resolver_throws_when_there_is_nothing_to_narrow_on(self):
		"""A source carrying ONLY purity and colour has nothing left to break the tie
		with, so the ambiguity is a hard error naming the candidates."""
		self._ml_variant("ML-TEST-AMBIGUOUS", self._AMBIGUOUS_ML_ATTRS)
		bare = self._metal_variant(
			"M-TEST-BARE",
			[("Metal Purity", "91.9"), ("Metal Colour", "Yellow")],
		)
		with self.assertRaises(frappe.ValidationError) as caught:
			_resolve_unused_loose_item(bare.name)
		message = str(caught.exception)
		self.assertIn("ML-G-22KT-91.9-Y", message)
		self.assertIn("ML-TEST-AMBIGUOUS", message)

	def test_unused_loose_resolver_throws_when_narrowing_leaves_nothing(self):
		"""Near matches on purity+colour, none of them the same metal. Naming them is
		what turns "no item" into an actionable "create this one"."""
		self._ml_variant("ML-TEST-AMBIGUOUS", self._AMBIGUOUS_ML_ATTRS)
		odd = self._metal_variant(
			"M-TEST-24KT-919-Y",
			[
				("Metal Type", "Gold"),
				("Metal Touch", "24KT"),
				("Metal Purity", "91.9"),
				("Metal Colour", "Yellow"),
			],
		)
		with self.assertRaises(frappe.ValidationError) as caught:
			_resolve_unused_loose_item(odd.name)
		message = frappe.utils.strip_html(str(caught.exception))
		self.assertIn("Metal Unused/Loose Material", message)
		self.assertIn("ML-G-22KT-91.9-Y", message)

	def test_unused_loose_resolver_never_narrows_a_unique_match(self):
		"""The match key is purity + colour, full stop. A unique match is returned even
		when Metal Touch disagrees — the tie-break only ever runs on a set that would
		otherwise be a hard error, so nothing that resolves today can change. The karat
		mismatch is surfaced by run_unused_loose_audit as an advisory, not here."""
		odd = self._metal_variant(
			"M-TEST-24KT-UNIQUE",
			[
				("Metal Type", "Gold"),
				("Metal Touch", "24KT"),
				("Metal Purity", "91.9"),
				("Metal Colour", "Yellow"),
			],
		)
		self.assertEqual(_resolve_unused_loose_item(odd.name), "ML-G-22KT-91.9-Y")

	def test_unused_loose_resolver_throws_when_the_target_is_not_batch_tracked(self):
		"""A target that cannot carry the Unused/Loose Material batch marker would make
		the material invisible to refining. Block, and say which switch to flip."""
		attrs = [
			("Metal Type", "Gold"),
			("Metal Touch", "24KT"),
			("Metal Purity", "92.0"),
			("Metal Colour", "Yellow"),
		]
		source = self._metal_variant("M-TEST-92-Y", attrs)
		self._ml_variant("ML-TEST-92-Y", attrs, has_batch_no=0)
		with self.assertRaises(frappe.ValidationError) as caught:
			_resolve_unused_loose_item(source.name)
		message = frappe.utils.strip_html(str(caught.exception))
		self.assertIn("ML-TEST-92-Y", message)
		self.assertIn("Has Batch No", message)

	def test_unused_loose_resolver_throws_on_a_uom_mismatch(self):
		"""The repack copies the received qty verbatim, so two different units would
		silently book grams as something else."""
		attrs = [
			("Metal Type", "Gold"),
			("Metal Touch", "24KT"),
			("Metal Purity", "92.0"),
			("Metal Colour", "Pink"),
		]
		source = self._metal_variant("M-TEST-92-P", attrs)
		target = self._ml_variant("ML-TEST-92-P", attrs)
		frappe.db.set_value("Item", target.name, "stock_uom", "Nos")
		with self.assertRaises(frappe.ValidationError) as caught:
			_resolve_unused_loose_item(source.name)
		message = frappe.utils.strip_html(str(caught.exception))
		self.assertIn("ML-TEST-92-P", message)
		self.assertIn("Nos", message)

	def test_unused_loose_message_names_the_family_not_the_template(self):
		"""On this site the templates are literally called ML and FL. The operator knows
		this material as "Metal/Finding Unused/Loose Material", so the message must lead
		with the FAMILY label — deriving it from the template would say "ML item"."""
		orphan = self._metal_variant(
			"M-TEST-NO-TARGET",
			[
				("Metal Type", "Gold"),
				("Metal Touch", "24KT"),
				("Metal Purity", "92.0"),
				("Metal Colour", "Yellow"),
			],
		)
		with self.assertRaises(frappe.ValidationError) as caught:
			_resolve_unused_loose_item(orphan.name)
		message = frappe.utils.strip_html(str(caught.exception))
		self.assertIn("Metal Unused/Loose Material", message)
		self.assertNotIn("ML item is not there", message)

	def test_unused_loose_target_prefers_the_descriptive_template(self):
		"""A site that has created the dedicated "Metal Unused/Loose Material" template
		must book onto it, not onto the legacy ML loss template."""
		template = frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": "Metal Unused/Loose Material",
				"item_name": "Metal Unused/Loose Material",
				"gst_hsn_code": "010121",
				"item_group": "Metal - T",
				"stock_uom": "Gram",
				"is_stock_item": 0,
				"has_variants": 1,
				"variant_based_on": "Item Attribute",
				"attributes": [
					{"attribute": "Metal Type"},
					{"attribute": "Metal Touch"},
					{"attribute": "Metal Purity"},
					{"attribute": "Metal Colour"},
				],
			}
		).insert(ignore_permissions=True)
		self.addCleanup(
			frappe.delete_doc, "Item", template.name, force=1, ignore_permissions=True
		)
		# Deliberately keyed on purity + colour only, exactly as the live sites create
		# them — no Finding/size attributes, so the match is unambiguous.
		self._ml_variant(
			"Metal Unused/Loose Material-G-22KT-91.9-Y",
			[("Metal Purity", "91.9"), ("Metal Colour", "Yellow")],
			template=template.name,
		)
		self.assertEqual(
			_resolve_unused_loose_item("M-G-22KT-91.9-Y"),
			"Metal Unused/Loose Material-G-22KT-91.9-Y",
		)

	def test_unused_loose_never_falls_back_once_the_template_exists(self):
		"""Creating the descriptive template COMMITS the site to it. A purity+colour with
		no variant under it — or whose variant has been disabled — must BLOCK, never
		resolve quietly onto the legacy ML/FL loss item. Silently booking the metal onto
		the old code is exactly what this feature exists to prevent, and it is how a
		disabled item master entry would go unnoticed."""
		template = frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": "Metal Unused/Loose Material",
				"item_name": "Metal Unused/Loose Material",
				"gst_hsn_code": "010121",
				"item_group": "Metal - T",
				"stock_uom": "Gram",
				"is_stock_item": 0,
				"has_variants": 1,
				"variant_based_on": "Item Attribute",
				"attributes": [
					{"attribute": "Metal Purity"},
					{"attribute": "Metal Colour"},
				],
			}
		).insert(ignore_permissions=True)
		self.addCleanup(
			frappe.delete_doc, "Item", template.name, force=1, ignore_permissions=True
		)
		with self.assertRaises(frappe.ValidationError) as caught:
			_resolve_unused_loose_item("M-G-22KT-91.9-Y")
		message = frappe.utils.strip_html(str(caught.exception))
		self.assertIn("Metal Unused/Loose Material", message)
		self.assertNotIn("ML-G-22KT-91.9-Y", message)

	def test_unused_loose_receive_blocks_before_any_stock_moves(self):
		"""The whole point of the pre-flight: an item-master gap makes the action a
		no-op, not a submit-then-unwind that leaves an error-log trail."""
		orphan = self._metal_variant(
			"M-TEST-BLOCKS-EARLY",
			[
				("Metal Type", "Gold"),
				("Metal Touch", "24KT"),
				("Metal Purity", "92.0"),
				("Metal Colour", "Yellow"),
			],
		)
		frappe.db.set_value("Item", orphan.name, "has_batch_no", 1)

		real_get_all = frappe.db.get_all

		def only_sre_lookup_is_faked(doctype, *args, **kwargs):
			"""Stand in for the SRE re-read, leave every other query real."""
			if doctype == "Stock Reservation Entry":
				return [orphan.name]
			return real_get_all(doctype, *args, **kwargs)

		with (
			patch(
				"jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation."
				"manufacturing_operation.create_mr_wo_stock_entry"
			) as receive,
			patch.object(frappe.db, "get_all", side_effect=only_sre_lookup_is_faked),
		):
			with self.assertRaises(frappe.ValidationError):
				create_scrap_wo_stock_entry(
					{
						"manufacturing_operation": "MOP-TEST",
						"receive_items": [
							{"stock_reservation_entry": "SRE-TEST", "qty": 1.0}
						],
					}
				)
			receive.assert_not_called()

	def test_unused_loose_preflight_is_skipped_on_a_replay(self):
		"""A replay (same request_id) must not be gated on the CLIENT's payload.

		create_mr_wo_stock_entry short-circuits to the existing SE without reading
		receive_items at all, and this call exists only to re-run a repack that never
		landed. Validating a stale payload there would reject a retry over SREs the
		receive no longer depends on. The repack still resolves against the SE's actual
		rows, so a genuinely missing target is caught there."""
		orphan = self._metal_variant(
			"M-TEST-REPLAY",
			[
				("Metal Type", "Gold"),
				("Metal Touch", "24KT"),
				("Metal Purity", "92.0"),
				("Metal Colour", "Yellow"),
			],
		)
		frappe.db.set_value("Item", orphan.name, "has_batch_no", 1)
		se_data = {
			"manufacturing_operation": "MOP-REPLAY",
			"receive_items": [{"stock_reservation_entry": "SRE-TEST", "qty": 1.0}],
		}
		with (
			patch(
				"jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation."
				"manufacturing_operation._existing_receive_se",
				return_value="SE-ALREADY-THERE",
			),
			patch(
				"jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation."
				"manufacturing_operation._preflight_unused_loose_targets"
			) as preflight,
			patch(
				"jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation."
				"manufacturing_operation.create_mr_wo_stock_entry",
				return_value={"docname": None},
			),
		):
			create_scrap_wo_stock_entry(se_data, request_id="R-REPLAY")
			preflight.assert_not_called()

	def test_unused_loose_repack_keeps_source_ownership_on_the_consume_row(self):
		"""Consume and produce ownership are resolved separately.

		Stock is deducted along the inventory_type dimension and this Stock Entry is
		auto_created, so update_batches never backfills it — consuming a Customer Goods
		batch under "Regular Stock" would deduct the wrong dimension. Only the PRODUCE
		side downgrades, and only when the target item cannot hold customer goods."""
		from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation.manufacturing_operation import (
			_unused_row_ownership,
		)

		# A real customer is required: normalize_ownership rule 3 downgrades a customer
		# TYPE carrying no customer to Regular Stock, so a bare row would prove nothing.
		customer = frappe.db.get_value("Customer", {"disabled": 0}, "name")
		self.assertTrue(customer, "test data must contain at least one Customer")
		row = frappe._dict(
			item_code="M-G-22KT-91.9-Y",
			batch_no=None,
			inventory_type="Customer Goods",
			customer=customer,
		)
		target = "ML-G-22KT-91.9-Y"
		allowed = frappe.db.get_value(
			"Item", target, "custom_inventory_type_can_be_customer_goods"
		)
		try:
			frappe.db.set_value(
				"Item", target, "custom_inventory_type_can_be_customer_goods", 0
			)
			source, produce = _unused_row_ownership(row, target)
			self.assertEqual(
				source[0],
				"Customer Goods",
				"the consume row must keep the source batch's dimension",
			)
			self.assertEqual(
				produce[0],
				"Regular Stock",
				"the produce row downgrades when the target cannot hold customer goods",
			)

			frappe.db.set_value(
				"Item", target, "custom_inventory_type_can_be_customer_goods", 1
			)
			source, produce = _unused_row_ownership(row, target)
			self.assertEqual(source, produce, "no downgrade when the target allows it")
			self.assertEqual(produce[0], "Customer Goods")
		finally:
			frappe.db.set_value(
				"Item", target, "custom_inventory_type_can_be_customer_goods", allowed
			)

	def test_unused_loose_audit_classifies_the_seeded_item_master(self):
		"""One cheap end-to-end call so an import or SQL break in the audit cannot ship
		unnoticed, and so the deliberate 24KT omission stays asserted."""
		rows = run_unused_loose_audit(family="metal", scope="all", as_dict=True)
		by_item = {row.item_code: row for row in rows}
		self.assertIn("M-G-24KT-99.9-Y", by_item)
		self.assertEqual(by_item["M-G-24KT-99.9-Y"].status, "NO_MATCH")
		# Alloys are out of scope by design and must never appear as a gap.
		self.assertNotIn("M-TEST-ALLOY", by_item)

	def test_scrap_batch_is_not_minted_for_a_non_batch_item(self):
		"""_create_scrap_batch returns None for a non-batch item — the signal the repack
		turns into a throw when the item was a RESOLVED unused/loose target, since such
		material could never be tagged and would vanish from the refining pool."""
		self.assertIsNone(_create_scrap_batch("REF-SVC-001"))

	def test_external_refinery_entry(self):
		gold_receipt("Waxing RM - T", "ML-G-18KT-75.4-P", 5.0)

		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Unused/Loose Material Refining"
		re.is_external = 1
		re.company = "Test_Company"
		re.supplier = "Test_Supplier"
		re.department = "Waxing - T"
		re.warehouse = "Waxing RM - T"
		re.refining_department = "Refinery - T"
		re.append(
			"material_items",
			{
				"item_code": "ML-G-18KT-75.4-P",
				"warehouse": "Waxing RM - T",
				"qty": 5.0,
				"source_type": "Unused/Loose Material",
			},
		)
		re.save()

		# The supplier warehouse is shared across the whole test suite, so earlier
		# tests may have left stock behind.  Snapshot the bin BEFORE the submit so
		# assertions below check the delta, not an absolute qty that depends on
		# execution order.
		supplier_wh = re._get_supplier_warehouse()
		supplier_qty_before = flt(
			frappe.db.get_value(
				"Bin",
				{"item_code": "ML-G-18KT-75.4-P", "warehouse": supplier_wh},
				"actual_qty",
			)
		)

		apply_workflow(re, "Submit")
		re.reload()

		self.assertEqual(re.qty_to_refine, 5.0)
		self.assertIsNotNone(re.supplier_warehouse)

		# A Flat Charge is a per-consignment fee, so the line keeps qty 1 / Nos and the
		# agreed amount in rate. The weight stays visible in custom_gross_wt.
		po = frappe.get_doc("Purchase Order", re.refining_entry_po)
		self.assertEqual(len(po.items), 1)
		self.assertEqual(po.items[0].qty, 1)
		self.assertEqual(po.items[0].uom, "Nos")
		self.assertEqual(po.items[0].rate, 750)
		self.assertEqual(po.items[0].amount, 750)
		self.assertEqual(po.items[0].custom_gross_wt, 5.0)
		# Every line is priced, so the PO is submitted for the refiner to receive against.
		self.assertEqual(po.docstatus, 1)
		self.assertIsNotNone(re.material_transfer_se)

		# Category pricing: a Scrap-type external entry defaults its Pricing Category
		# to Metal Refining Scrap (REF-RMS-001, seeded by seed_refining_masters /
		# seed_refinery_price_list), whose 0-50 g Gross-Weight slab is Flat 750 — one
		# PO line, billed at submit. A PO must exist for EVERY external entry.
		self.assertEqual(re.pricing_item, "REF-RMS-001")
		self.assertIsNotNone(re.refining_entry_po)
		po = frappe.get_doc("Purchase Order", re.refining_entry_po)
		self.assertEqual(len(po.items), 1)
		self.assertEqual(po.items[0].rate, 750)
		self.assertEqual(po.items[0].custom_gross_wt, 5.0)

		se1 = frappe.get_doc("Stock Entry", re.material_transfer_se)
		self.assertEqual(se1.stock_entry_type, "Material Transfer")
		self.assertEqual(se1.items[0].s_warehouse, "Waxing RM - T")
		self.assertEqual(se1.items[0].t_warehouse, re.supplier_warehouse)
		self.assertEqual(se1.items[0].item_code, "ML-G-18KT-75.4-P")
		self.assertEqual(se1.items[0].qty, 5.0)
		self.assertEqual(se1.to_subcontractor, "Test_Supplier")

		supplier_qty_after_send = frappe.db.get_value(
			"Bin",
			{"item_code": "ML-G-18KT-75.4-P", "warehouse": re.supplier_warehouse},
			"actual_qty",
		)
		self.assertEqual(flt(supplier_qty_after_send, self.flt_pre), flt(supplier_qty_before + 5.0, self.flt_pre))

		# Receive: single Manufacture SE, no second Refining Entry. Recovery weight (3.6)
		# is chosen below the item's actual pure content (5.0 * 75.4% = 3.77) so the
		# Recovery Summary reflects a realistic, non-clamped recovery percentage.
		se_name = re.receive_from_supplier(recovery_weight=3.6)
		re.reload()

		self.assertEqual(re.received_weight, 3.6)
		self.assertEqual(re.repack_se, se_name)
		# Unused/Loose Material waits for Central to submit the draft hand-back.
		self.assertEqual(re.status, "Completed")
		hand_back = frappe.get_doc("Stock Entry", re.transfer_se)
		self.assertEqual(hand_back.docstatus, 0)
		self.assertTrue(hand_back.add_to_transit)
		self.assertEqual(
			{row.t_warehouse for row in hand_back.items}, {"Central Transit - T"}
		)
		self.assertEqual(
			{row.s_warehouse for row in hand_back.items}, {"Waxing RM - T"}
		)

		# Recovery Summary and Gold Recovery Details are populated by reusing
		# generate_recovery_table() — the same proportional-by-pure-content
		# distribution the other 4 refining types use — so Gross Pure Weight is the
		# item's actual pure content (5.0g * 75.4%), not its raw gross weight.
		self.assertEqual(re.gross_pure_weight, 3.77)
		self.assertEqual(re.expected_recovery, 3.77)
		self.assertEqual(re.actual_recovery, 3.6)
		self.assertEqual(re.refined_fine_weight, 3.6)
		self.assertEqual(re.refining_loss, 0.17)
		self.assertEqual(re.recovery_percentage, 95.49)

		self.assertEqual(len(re.gold_recovery_details), 1)
		grd = re.gold_recovery_details[0]
		self.assertEqual(grd.purity_percentage, 75.4)
		self.assertEqual(grd.input_weight, 5.0)
		self.assertEqual(grd.pure_gold_weight, 3.77)
		self.assertEqual(grd.recovered_weight, 3.6)

		self.assertEqual(len(re.refined_gold), 1)
		self.assertEqual(re.refined_gold[0].item_code, re.refined_metal_item)
		self.assertEqual(re.refined_gold[0].refining_gold_weight, 3.6)

		repack = frappe.get_doc("Stock Entry", re.repack_se)
		self.assertEqual(repack.stock_entry_type, "Manufacture")
		self.assertEqual(repack.items[0].item_code, "ML-G-18KT-75.4-P")
		self.assertEqual(repack.items[0].qty, 5.0)
		self.assertEqual(repack.items[0].s_warehouse, re.supplier_warehouse)
		self.assertIsNone(repack.items[0].t_warehouse)
		self.assertEqual(repack.items[1].item_code, re.refined_metal_item)
		self.assertEqual(repack.items[1].qty, 3.6)
		self.assertIsNone(repack.items[1].s_warehouse)
		self.assertEqual(repack.items[1].t_warehouse, "Waxing RM - T")

		supplier_qty_after_receive = frappe.db.get_value(
			"Bin",
			{"item_code": "ML-G-18KT-75.4-P", "warehouse": re.supplier_warehouse},
			"actual_qty",
		)
		# The 5 g sent to the supplier warehouse was consumed by the Manufacture SE,
		# so the bin must be back to whatever it was before this test's transfer.
		self.assertEqual(flt(supplier_qty_after_receive, self.flt_pre), flt(supplier_qty_before, self.flt_pre))

		# A second receive attempt against the same entry must be rejected.
		self.assertRaises(
			frappe.ValidationError, re.receive_from_supplier, recovery_weight=1.0
		)

		# Cancelling reverses both the transfer and the repack Stock Entries.
		re.cancel()
		se1.reload()
		repack.reload()
		self.assertEqual(se1.docstatus, 2)
		self.assertEqual(repack.docstatus, 2)
		# ...and the submitted service PO is cancelled with it.
		self.assertEqual(
			frappe.db.get_value("Purchase Order", po.name, "docstatus"), 2
		)

	def test_external_refining_po_one_line_per_price_list(self):
		"""External scrap consignment mixing a metal-loss item (covered by no price list of
		its own) with two priced categories → ONE Purchase Order line per matched Refinery
		Price List. The ML-G row falls back to the entry's Pricing Category (the Dust Item,
		REF-MD-001); REF-UL-001 (Ultra Liquid) and REF-NB-001 (Napkin/Thread/Buff) match on
		their own category item. Weight-based slabs now carry the WEIGHT as qty with a
		per-unit rate, so amount = qty x rate; the Flat band keeps qty 1."""
		# Stage the physical material in the source warehouse so the submit-time transfer
		# to the supplier warehouse has stock to move.
		gold_receipt("Waxing RM - T", "ML-G-18KT-75.4-P", 30.0)
		gold_receipt("Waxing RM - T", "REF-UL-001", 2000.0)
		gold_receipt("Waxing RM - T", "REF-NB-001", 500.0)

		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Scrap Refining"
		re.is_external = 1
		re.company = "Test_Company"
		re.supplier = "Test_Supplier"
		re.manufacturer = "Shubh"
		re.department = "Waxing - T"
		re.warehouse = "Waxing RM - T"
		re.refining_department = "Refinery - T"
		# Physical == the material total, so there is no physical-over-system excess to
		# receipt (create_dust_opening_receipt_se early-returns with no shortfall) and
		# validate_dust_opening_material passes.
		re.physical_quantity = 2530.0
		re.append(
			"material_items",
			{
				"item_code": "ML-G-18KT-75.4-P",
				"warehouse": "Waxing RM - T",
				"qty": 30.0,
				"uom": "Gram",
				"source_type": "Scrap",
			},
		)
		re.append(
			"material_items",
			{
				"item_code": "REF-UL-001",
				"warehouse": "Waxing RM - T",
				"qty": 2000.0,
				"uom": "Litre",
				"source_type": "Consumable",
				"is_consumable": 1,
			},
		)
		re.append(
			"material_items",
			{
				"item_code": "REF-NB-001",
				"warehouse": "Waxing RM - T",
				"qty": 500.0,
				"uom": "Gram",
				"source_type": "Scrap",
			},
		)
		re.save()

		apply_workflow(re, "Submit")
		re.reload()

		# Only the gold alloy is melted; UL/NB are not gold items.
		self.assertEqual(re.qty_to_refine, 30.0)
		self.assertEqual(re.pricing_item, "REF-MD-001")
		self.assertIsNotNone(re.refining_entry_po)

		po = frappe.get_doc("Purchase Order", re.refining_entry_po)
		self.assertEqual(len(po.items), 3)
		self.assertEqual(po.docstatus, 1)

		# Match lines by their price-list back-link (the parent Refinery Price List doc),
		# not by index, since dict-insertion order is an implementation detail.
		lines = {row.custom_refining_price_list: row for row in po.items}

		def price_list_of(item):
			return frappe.db.get_value("Refinery Price List", {"item": item}, "name")

		# Flat Charge → qty 1 / Nos, the agreed 800 in rate, weight in custom_gross_wt.
		md = lines[price_list_of("REF-MD-001")]
		self.assertEqual(md.custom_gross_wt, 30.0)
		self.assertEqual(md.qty, 1)
		self.assertEqual(md.uom, "Nos")
		self.assertEqual(md.rate, 800)
		self.assertEqual(md.amount, 800)

		# Per Kg 1800 → 1.8 per Gram on 500 g = 900, and the qty is the real weight.
		nb = lines[price_list_of("REF-NB-001")]
		self.assertEqual(nb.custom_gross_wt, 500.0)
		self.assertEqual(nb.qty, 500.0)
		self.assertEqual(nb.uom, "Gram")
		self.assertEqual(nb.rate, 1.8)
		self.assertEqual(nb.amount, 900)

		# Per Kg 2000 → 2.0 per Litre on 2000 L = 4000. Litres and grams never share a line.
		ul = lines[price_list_of("REF-UL-001")]
		self.assertEqual(ul.custom_gross_wt, 2000.0)
		self.assertEqual(ul.qty, 2000.0)
		self.assertEqual(ul.uom, "Litre")
		self.assertEqual(ul.rate, 2.0)
		self.assertEqual(ul.amount, 4000)

		# The literal requirement, asserted for every line on the PO.
		for row in po.items:
			self.assertAlmostEqual(row.amount, row.qty * row.rate, places=2)

	def test_external_refining_po_unpriced_category_line(self):
		"""A category whose weight falls outside every slab band gets a rate-0 line for
		manual pricing (no double counting, no dropped line). REF-UL-001's only slab is
		"After burn >1kg" (from 1000 g), so a 20 g Ultra Liquid row matches nothing."""
		gold_receipt("Waxing RM - T", "ML-G-18KT-75.4-P", 30.0)
		gold_receipt("Waxing RM - T", "REF-UL-001", 20.0)

		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Scrap Refining"
		re.is_external = 1
		re.company = "Test_Company"
		re.supplier = "Test_Supplier"
		re.manufacturer = "Shubh"
		re.department = "Waxing - T"
		re.warehouse = "Waxing RM - T"
		re.refining_department = "Refinery - T"
		re.physical_quantity = 50.0
		re.append(
			"material_items",
			{
				"item_code": "ML-G-18KT-75.4-P",
				"warehouse": "Waxing RM - T",
				"qty": 30.0,
				"uom": "Gram",
				"source_type": "Scrap",
			},
		)
		re.append(
			"material_items",
			{
				"item_code": "REF-UL-001",
				"warehouse": "Waxing RM - T",
				"qty": 20.0,
				"uom": "Litre",
				"source_type": "Consumable",
				"is_consumable": 1,
			},
		)
		re.save()

		apply_workflow(re, "Submit")
		re.reload()

		po = frappe.get_doc("Purchase Order", re.refining_entry_po)
		self.assertEqual(len(po.items), 2)
		# A rate-0 line keeps the PO a draft for the buyer to price.
		self.assertEqual(po.docstatus, 0)
		lines = {row.custom_refining_price_list: row for row in po.items}

		md = lines[
			frappe.db.get_value("Refinery Price List", {"item": "REF-MD-001"}, "name")
		]
		self.assertEqual(md.rate, 800)
		# The band-gap line now carries the RESOLVED price list, so the buyer knows which
		# list has the gap, and bills the weight at rate 0.
		ul = lines[
			frappe.db.get_value("Refinery Price List", {"item": "REF-UL-001"}, "name")
		]
		self.assertEqual(ul.custom_gross_wt, 20.0)
		self.assertEqual(ul.qty, 20.0)
		self.assertEqual(ul.uom, "Litre")
		self.assertEqual(ul.rate, 0)

	def test_external_po_consumable_gets_its_own_line(self):
		"""A consumable must NEVER be folded into the material line, even when it matches no
		price list — otherwise its weight silently bills at the material's rate. Mirrors
		production, where consumables carry is_consumable = 0 and are identified only by
		source_type."""
		gold_receipt("Waxing RM - T", "ML-G-18KT-75.4-P", 30.0)
		gold_receipt("Waxing RM - T", "Cap", 3.0)

		re = frappe.new_doc("Refining Entry")
		re.refining_type = REFINING_TYPE_SCRAP
		re.is_external = 1
		re.company = "Test_Company"
		re.supplier = "Test_Supplier"
		re.manufacturer = "Shubh"
		# before_submit_external defaults this from EXTERNAL_PRICING_CATEGORY, and this test
		# calls _external_po_lines() straight after save() without submitting. Set it here,
		# as test_external_po_uses_the_covered_items_mapping does: without it the MATERIAL
		# row has no price list to fall back on and lands in `unpriced` too, so the split
		# this test is about would pass for the wrong reason.
		re.pricing_item = "REF-MD-001"
		re.department = "Waxing - T"
		re.warehouse = "Waxing RM - T"
		re.refining_department = "Refinery - T"
		re.physical_quantity = 33.0
		re.append(
			"material_items",
			{
				"item_code": "ML-G-18KT-75.4-P",
				"warehouse": "Waxing RM - T",
				"qty": 30.0,
				"uom": "Gram",
				"source_type": SOURCE_TYPE_SCRAP,
			},
		)
		re.append(
			"material_items",
			{
				"item_code": "Cap",
				"warehouse": "Waxing RM - T",
				"qty": 3.0,
				"uom": "Gram",
				"source_type": "Consumable",
				"is_consumable": 0,
			},
		)
		re.save()

		lines, unpriced = re._external_po_lines()
		self.assertEqual(len(lines), 2)

		md_list = frappe.db.get_value(
			"Refinery Price List", {"item": "REF-MD-001"}, "name"
		)
		material = [
			line for line in lines if line["custom_refining_price_list"] == md_list
		]
		self.assertEqual(len(material), 1)
		# The consumable's 3 g must NOT be in the material weight.
		self.assertEqual(material[0]["custom_gross_wt"], 30.0)

		consumable = [
			line for line in lines if line["custom_refining_price_list"] != md_list
		]
		self.assertEqual(len(consumable), 1)
		self.assertEqual(consumable[0]["custom_gross_wt"], 3.0)
		self.assertEqual(consumable[0]["rate"], 0)
		self.assertEqual(len(unpriced), 1)

	def test_external_po_consumable_rows_merge_per_item(self):
		"""Two rows of the SAME consumable still merge, at a summed qty."""
		re = frappe.new_doc("Refining Entry")
		re.refining_type = REFINING_TYPE_SCRAP
		re.is_external = 1
		re.company = "Test_Company"
		re.supplier = "Test_Supplier"
		re.manufacturer = "Shubh"
		re.pricing_item = "REF-MD-001"
		for qty in (2.0, 3.0):
			re.append(
				"material_items",
				{
					"item_code": "Cap",
					"qty": qty,
					"uom": "Gram",
					"source_type": "Consumable",
				},
			)
		groups = re._external_po_groups(build_refinery_price_index(re.refining_type))
		self.assertEqual(len(groups), 1)
		self.assertEqual(groups[0]["qty"], 5.0)
		self.assertEqual(groups[0]["consumable"], "Cap")

	def test_external_po_never_mixes_uoms_and_excludes_returned_stones(self):
		"""Grams and carats were being summed into one weight. Two independent fixes: the
		returned-intact rows are not billed at all, and the grouping key includes the UOM so
		they could never share a line even if they were."""
		re = frappe.new_doc("Refining Entry")
		re.refining_type = REFINING_TYPE_SCRAP
		re.is_external = 1
		re.company = "Test_Company"
		re.supplier = "Test_Supplier"
		re.manufacturer = "Shubh"
		re.pricing_item = "REF-MD-001"
		re.append(
			"material_items",
			{
				"item_code": "ML-G-18KT-75.4-P",
				"qty": 30.0,
				"uom": "Gram",
				"source_type": SOURCE_TYPE_SCRAP,
			},
		)
		re.append(
			"material_items",
			{
				"item_code": "DL-NT-RO-4-+00-0",
				"qty": 2.5,
				"uom": "Carat",
				"source_type": SOURCE_TYPE_SCRAP,
			},
		)
		groups = re._external_po_groups(build_refinery_price_index(re.refining_type))
		self.assertEqual(len(groups), 1, "the returned diamond row must not be billed")
		self.assertEqual(groups[0]["qty"], 30.0)
		self.assertEqual(groups[0]["uom"], "Gram")

	def test_external_po_uses_the_covered_items_mapping(self):
		"""A covered-items TEMPLATE row beats the pricing_item fallback and collapses every
		variant of that template onto one line."""
		price_list = frappe.get_doc(
			{
				"doctype": "Refinery Price List",
				"item": "REF-CF-001",
				"refining_type": REFINING_TYPE_SCRAP,
			}
		)
		price_list.append(
			"slabs",
			{
				"from_weight": 0,
				"to_weight": 0,
				"charge_type": "Per Gram",
				"rate": 11,
				"weight_basis": "Gross Weight",
			},
		)
		price_list.append("covered_items", {"item_code": "ML"})
		price_list.insert(ignore_permissions=True)
		self.addCleanup(
			frappe.delete_doc,
			"Refinery Price List",
			price_list.name,
			force=1,
			ignore_permissions=True,
			delete_permanently=True,
		)

		re = frappe.new_doc("Refining Entry")
		re.refining_type = REFINING_TYPE_SCRAP
		re.is_external = 1
		re.company = "Test_Company"
		re.supplier = "Test_Supplier"
		re.manufacturer = "Shubh"
		re.pricing_item = "REF-MD-001"
		for code, qty in (("ML-G-18KT-75.4-P", 30.0), ("ML-G-22KT-91.9-Y", 20.0)):
			re.append(
				"material_items",
				{
					"item_code": code,
					"qty": qty,
					"uom": "Gram",
					"source_type": SOURCE_TYPE_SCRAP,
				},
			)

		lines, unpriced = re._external_po_lines()
		self.assertEqual(unpriced, [])
		self.assertEqual(
			len(lines), 1, "both ML variants collapse onto the template's line"
		)
		self.assertEqual(lines[0]["custom_refining_price_list"], price_list.name)
		self.assertEqual(lines[0]["qty"], 50.0)
		self.assertEqual(lines[0]["rate"], 11)
		self.assertEqual(lines[0]["uom"], "Gram")
		# The line bills the matched price list's OWN item, not the generic REF-SVC-001
		# charge item every line used to carry.
		self.assertEqual(lines[0]["item_code"], "REF-CF-001")

	def test_preview_external_refining_po_matches_the_created_po(self):
		"""The dry-run harness must not drift from the real builder — it is what the change
		was verified with against production data."""
		gold_receipt("Waxing RM - T", "ML-G-18KT-75.4-P", 30.0)

		re = frappe.new_doc("Refining Entry")
		re.refining_type = REFINING_TYPE_SCRAP
		re.is_external = 1
		re.company = "Test_Company"
		re.supplier = "Test_Supplier"
		re.manufacturer = "Shubh"
		re.department = "Waxing - T"
		re.warehouse = "Waxing RM - T"
		re.refining_department = "Refinery - T"
		re.physical_quantity = 30.0
		re.append(
			"material_items",
			{
				"item_code": "ML-G-18KT-75.4-P",
				"warehouse": "Waxing RM - T",
				"qty": 30.0,
				"uom": "Gram",
				"source_type": SOURCE_TYPE_SCRAP,
			},
		)
		re.save()

		apply_workflow(re, "Submit")
		re.reload()

		preview = re.preview_external_refining_po()
		po = frappe.get_doc("Purchase Order", re.refining_entry_po)

		def key(row):
			return (
				row["item_code"] if isinstance(row, dict) else row.item_code,
				flt(row["qty"] if isinstance(row, dict) else row.qty, 3),
				row["uom"] if isinstance(row, dict) else row.uom,
				flt(row["rate"] if isinstance(row, dict) else row.rate, 3),
				row["custom_refining_price_list"]
				if isinstance(row, dict)
				else row.custom_refining_price_list,
				flt(
					row["custom_gross_wt"]
					if isinstance(row, dict)
					else row.custom_gross_wt,
					3,
				),
			)

		self.assertEqual(
			sorted(key(r) for r in preview["lines"]), sorted(key(r) for r in po.items)
		)

	def test_external_refinery_submit_fails_without_supplier(self):
		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Unused/Loose Material Refining"
		re.is_external = 1
		re.company = "Test_Company"
		re.department = "Waxing - T"
		re.warehouse = "Waxing RM - T"
		re.refining_department = "Refinery - T"
		re.append(
			"material_items",
			{
				"item_code": "ML-G-18KT-75.4-P",
				"warehouse": "Waxing RM - T",
				"qty": 1.0,
				"source_type": "Unused/Loose Material",
			},
		)
		re.insert(ignore_mandatory=True)
		self.assertRaises(frappe.ValidationError, re.before_submit)

	def test_validate_configuration(self):
		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Scrap Refining"
		re.multiple_department = 1
		re.multiple_operation = 1
		self.assertRaises(frappe.ValidationError, re.validate)

	def test_validate_physical_quantity_zero(self):
		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Scrap Refining"
		re.physical_quantity = 0
		self.assertRaises(frappe.ValidationError, re.validate)

	def test_validate_physical_quantity_negative(self):
		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Scrap Refining"
		re.physical_quantity = -5.0
		self.assertRaises(frappe.ValidationError, re.validate)

	def test_submit_fails_without_materials(self):
		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Unused/Loose Material Refining"
		re.company = "Test_Company"
		re.department = "Waxing - T"
		re.refining_department = "Refinery - T"
		re.insert(ignore_mandatory=True)
		self.assertRaises(frappe.ValidationError, re.before_submit)

	def test_submit_fails_missing_refining_warehouse(self):
		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Unused/Loose Material Refining"
		re.company = "Test_Company"
		re.department = "Waxing - T"
		re.refining_department = "Invalid_Dept"
		re.refining_warehouse = None
		self.assertRaises(frappe.ValidationError, re.before_submit)

	def test_source_department_mismatch_mwo(self):
		mwo = mwo_semi_finished_goods(self)
		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Work Order Refining"
		re.company = "Test_Company"
		re.department = "Tagging - T"
		re.refining_department = "Refinery - T"
		self.assertRaises(frappe.ValidationError, re.scan_mwo_action, mwo.name)

	def test_invalid_mwo_scan(self):
		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Work Order Refining"
		self.assertRaises(frappe.ValidationError, re.scan_mwo_action, "INVALID_MWO_123")

	def test_invalid_serial_no_scan(self):
		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Serial Number Refining"
		self.assertRaises(
			frappe.ValidationError, re.scan_serial_no_action, "INVALID_SN_123"
		)

	def test_serial_no_not_in_source_warehouse(self):
		snc = create_snc(self)
		snc.submit()
		sn = frappe.get_doc("Serial No", snc.fg_serial_no)

		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Serial Number Refining"
		re.company = "Test_Company"
		re.warehouse = "Wrong Warehouse - T"

		self.assertRaises(frappe.ValidationError, re.scan_serial_no_action, sn.name)

	def test_recovery_exceeds_input_validation(self):
		loss_entry()
		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Scrap Refining"
		re.company = "Test_Company"
		re.department = "Waxing - T"
		re.refining_department = "Refinery - T"
		re.manufacturer = "Shubh"
		re.from_date = today()
		re.to_date = today()
		# Positive weigh-in so the first save clears validate_quantities; the real figure is
		# derived below, once the auto-fetch has populated System Quantity.
		re.physical_quantity = PLACEHOLDER_PHYSICAL_QTY
		re.save()

		# "Waxing Scrap - T" is shared by the whole suite and every loss_entry() receipts
		# another 4.38 g into it, so the fetched system quantity depends on how many tests
		# ran before this one — i.e. on alphabetical method order. Derive the weigh-in from
		# what was actually fetched, keeping the 0.89 g of physical-over-system excess these
		# tests exercise, instead of a fixed 5.27 total that only held while this test ran
		# first and that silently goes NEGATIVE once enough scrap has accumulated.
		re.physical_quantity = flt(re.system_quantity) + 0.89

		re.append(
			"material_items",
			{
				"item_code": "Cap",
				"item_group": "Tools & Accessories",
				"qty": re.physical_quantity - re.system_quantity,
				"source_type": "Scrap",
			},
		)
		re.save()
		apply_workflow(re, "Send for Verification")
		apply_workflow(re, "Submit")

		dre = frappe.get_doc("Refining Entry", re.receive_materials())
		dre.generate_recovery_table()
		dre.start_refining()

		dre.append(
			"refined_gold", {"refining_gold_weight": 9999.0, "pure_weight": 9999.0}
		)
		dre.status = "Recovery Entered"
		self.assertRaises(frappe.ValidationError, dre.validate)

	# --- Work Order source resolution (RFN-MWO-26-00114) ---
	#
	# Work Order Refining takes its required qty from the MOP Log running balance, a
	# VIRTUAL ledger, and then allocates it from PHYSICAL batch stock. When several
	# batches of one item were summed into a single batch-less line pointed at one
	# reservation warehouse, the transfer demanded more than that warehouse held and
	# aborted the submit ("Required: 0.629, Missing: 0.005"). These cover the pieces
	# that keep the two ledgers reconciled.

	def test_mwo_source_warehouse_follows_physical_batch_stock(self):
		"""A batch whose reservation warehouse is empty is sourced from the warehouse
		that physically holds it, not from the (stale) reservation."""
		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Work Order Refining"
		re.company = "Test_Company"
		re.warehouse = "MPM WO - T"

		stock = {("Hammer WIP - T", "BATCH-A"): 0.629}

		def fake_physical_qty(item_code, batch_no, warehouse):
			return stock.get((warehouse, batch_no), 0.0)

		sre_map = {
			# The reservation still names the stale warehouse.
			("MWO-1", "D-NT-RO-6B-+8-8.5", "BATCH-A"): ["Stale WIP - T"],
			("MWO-1", "D-NT-RO-6B-+8-8.5", None): ["Stale WIP - T", "Hammer WIP - T"],
		}

		with patch(
			"jewellery_erpnext.jewellery_erpnext.doctype.mop_settings.mop_eod_sync._eod_physical_batch_qty",
			side_effect=fake_physical_qty,
		):
			resolved = re._resolve_mwo_source_warehouse(
				"MWO-1",
				"D-NT-RO-6B-+8-8.5",
				"BATCH-A",
				0.629,
				sre_map,
				"MPM WO - T",
				"MPM WO - T",
			)

		self.assertEqual(resolved, "Hammer WIP - T")

	def test_mwo_source_warehouse_falls_back_when_nothing_covers(self):
		"""No warehouse covers the qty -> keep the reservation warehouse, so the
		shortfall is reported against the warehouse the reservation actually names."""
		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Work Order Refining"
		re.company = "Test_Company"
		re.warehouse = "MPM WO - T"

		sre_map = {("MWO-1", "D-NT-RO-6B-+8-8.5", "BATCH-A"): ["Hammer WIP - T"]}

		with patch(
			"jewellery_erpnext.jewellery_erpnext.doctype.mop_settings.mop_eod_sync._eod_physical_batch_qty",
			return_value=0.624,
		):
			resolved = re._resolve_mwo_source_warehouse(
				"MWO-1",
				"D-NT-RO-6B-+8-8.5",
				"BATCH-A",
				0.629,
				sre_map,
				None,
				None,
			)

		self.assertEqual(resolved, "Hammer WIP - T")

	def test_sales_order_sre_narrowing(self):
		"""Sales-Order-matched reservations are admitted only for material this entry
		actually moves — a Sales Order is shared across many MWOs."""
		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Work Order Refining"
		wanted_items = {"D-NT-RO-6B-+8-8.5"}
		wanted_batches = {("D-NT-RO-6B-+8-8.5", "BATCH-A")}

		qty_based = frappe._dict(
			item_code="D-NT-RO-6B-+8-8.5", has_batch_no=1, reservation_based_on="Qty"
		)
		batch_based = frappe._dict(
			item_code="D-NT-RO-6B-+8-8.5",
			has_batch_no=1,
			reservation_based_on="Serial and Batch",
		)
		other_item = frappe._dict(
			item_code="M-G-22KT-91.9-Y",
			has_batch_no=1,
			reservation_based_on="Serial and Batch",
		)

		# Qty-based reservation: only the item has to match.
		self.assertTrue(
			re._sre_matches_keys(qty_based, wanted_items, wanted_batches, [])
		)
		# Batch-based: must name a batch we are moving.
		self.assertTrue(
			re._sre_matches_keys(batch_based, wanted_items, wanted_batches, ["BATCH-A"])
		)
		self.assertFalse(
			re._sre_matches_keys(batch_based, wanted_items, wanted_batches, ["BATCH-Z"])
		)
		# A different item is never in scope.
		self.assertFalse(
			re._sre_matches_keys(other_item, wanted_items, wanted_batches, ["BATCH-A"])
		)

	def test_shortfall_message_is_diagnostic(self):
		"""The submit-time throw must name the batch, the numbers and where the stock
		actually is — it surfaces from a background Submission Queue job, where a bare
		item/warehouse message left the operator with nothing to act on."""
		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Work Order Refining"
		re.company = "Test_Company"

		msg = re._batch_shortfall_message(
			item_code="D-NT-RO-6B-+8-8.5",
			warehouse="Hammer WIP - T",
			required_qty=0.629,
			shortfall=0.005,
			allocated_qty=0.624,
			batches=[{"batch_no": "BATCH-A", "qty": 0.624}],
			bin_qty=0.624,
			diagnostics={
				"batch_no": "BATCH-A",
				"manufacturing_work_order": "MWO-1",
				"company": "Test_Company",
			},
		)

		self.assertIn("D-NT-RO-6B-+8-8.5", msg)
		self.assertIn("Hammer WIP - T", msg)
		self.assertIn("BATCH-A", msg)
		self.assertIn("0.629", msg)
		self.assertIn("0.005", msg)
		self.assertIn("MWO-1", msg)

	def test_mwo_sres_survive_an_allocation_failure(self):
		"""Reservations are released only once every transfer row is resolved. Cancelling
		first meant an allocation throw left the stock unreserved with no transfer to
		show for it — the path RFN-MWO-26-00114 took through the Submission Queue."""
		mwo = mwo_semi_finished_goods(self)
		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Work Order Refining"
		re.company = "Test_Company"
		re.department = "Waxing - T"
		re.refining_department = "Refinery - T"
		re.manufacturer = "Shubh"
		re.scan_mwo_action(mwo.name)
		re.save()

		# One unsatisfiable batched row is enough: the real FIFO allocation runs, finds
		# nothing, and throws from inside the row loop.
		re.set(
			"material_items",
			[
				{
					"item_code": "D-NT-RO-6B-+9-9.5",
					"qty": 9999.0,
					"warehouse": "Refining RM - T",
					"source_type": "MWO",
					"manufacturing_work_order": mwo.name,
				}
			],
		)

		with patch.object(type(re), "_cancel_source_mwo_sres", autospec=True) as cancel:
			self.assertRaises(frappe.ValidationError, re.create_material_transfer_se)

		cancel.assert_not_called()

	def test_mwo_material_rows_are_not_merged_across_batches(self):
		"""One material row per MOP balance row. Merging them into a batch-less line
		summed quantities that can live in DIFFERENT warehouses, and the transfer then
		re-FIFO'd the total against whichever single warehouse the merged line got."""
		from jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log import (
			get_current_mop_balance_rows,
		)

		mwo = mwo_semi_finished_goods(self)
		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Work Order Refining"
		re.company = "Test_Company"
		re.department = "Waxing - T"
		re.refining_department = "Refinery - T"
		re.manufacturer = "Shubh"
		re.scan_mwo_action(mwo.name)
		re.save()

		# Same MOP selection build_material_table uses.
		last_mop = (
			frappe.db.get_value(
				"Manufacturing Operation",
				{"manufacturing_work_order": mwo.name, "status": "Not Started"},
				"name",
				order_by="creation desc",
			)
			or re.mwo_details[0].manufacturing_operation
		)
		balance_rows = [
			row
			for row in get_current_mop_balance_rows(
				last_mop,
				include_fields=[
					"item_code",
					"qty_after_transaction_batch_based as qty",
					"batch_no",
				],
			)
			if flt(row.get("qty"), 3) > 0
		]

		self.assertTrue(balance_rows, "fixture produced no MOP balance")
		self.assertEqual(len(re.material_items), len(balance_rows))
		self.assertEqual(
			{(row.item_code, row.batch_no) for row in re.material_items},
			{(row.get("item_code"), row.get("batch_no")) for row in balance_rows},
		)

	# --- External refining: batch reuse, no loss output, no design code ---

	def _external_unused_material_entry(self, qty=5.0):
		"""Submitted external Scrap entry, ready to receive from the supplier."""
		gold_receipt("Waxing RM - T", "ML-G-18KT-75.4-P", qty)
		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Unused/Loose Material Refining"
		re.is_external = 1
		re.company = "Test_Company"
		re.supplier = "Test_Supplier"
		re.department = "Waxing - T"
		re.warehouse = "Waxing RM - T"
		re.refining_department = "Refinery - T"
		re.append(
			"material_items",
			{
				"item_code": "ML-G-18KT-75.4-P",
				"warehouse": "Waxing RM - T",
				"qty": qty,
				"source_type": "Unused/Loose Material",
			},
		)
		re.save()
		apply_workflow(re, "Submit")
		re.reload()
		return re

	def test_recovered_metal_reuses_existing_batch(self):
		"""The refined 24KT belongs in a batch the item already has — one the batch
		selector shows — not in a fresh per-receipt batch."""
		re = self._external_unused_material_entry()

		# Seed an existing batch of the recovered metal item in the receiving warehouse,
		# so there is a candidate even when this test runs on its own.
		gold_receipt("Waxing RM - T", re.refined_metal_item, 1.0)
		existing = set(
			frappe.get_all(
				"Batch", filters={"item": re.refined_metal_item}, pluck="name"
			)
		)
		self.assertTrue(existing, "fixture produced no batch for the recovered metal")

		re.receive_from_supplier(recovery_weight=3.6)
		re.reload()

		repack = frappe.get_doc("Stock Entry", re.repack_se)
		metal_row = next(
			row for row in repack.items if row.item_code == re.refined_metal_item
		)
		# WHICH existing batch wins is FIFO's call (get_batch_qty returns the site's
		# configured pick order), and earlier tests in this suite have already received
		# 24KT into this same warehouse — so pin the requirement itself: the row lands in
		# a batch that already existed, and no new batch is minted for the item.
		self.assertIn(metal_row.batch_no, existing)
		self.assertEqual(
			set(
				frappe.get_all(
					"Batch", filters={"item": re.refined_metal_item}, pluck="name"
				)
			),
			existing,
		)

	def test_recovered_metal_skips_a_customer_owned_batch(self):
		"""Company recovery must never land in a customer's batch — ownership never
		crosses, so a fresh batch is minted instead."""
		re = self._external_unused_material_entry()

		gold_receipt("Waxing RM - T", re.refined_metal_item, 1.0)
		seeded = frappe.db.get_value(
			"Stock Entry Detail",
			{"item_code": re.refined_metal_item, "t_warehouse": "Waxing RM - T"},
			"batch_no",
			order_by="creation desc",
		)
		self.assertTrue(seeded)
		frappe.db.set_value(
			"Batch",
			seeded,
			{
				"custom_inventory_type": "Customer Goods",
				"custom_customer": "Test_Customer",
			},
		)

		re.receive_from_supplier(recovery_weight=3.6)
		re.reload()

		repack = frappe.get_doc("Stock Entry", re.repack_se)
		metal_row = next(
			row for row in repack.items if row.item_code == re.refined_metal_item
		)
		self.assertNotEqual(metal_row.batch_no, seeded)

	def test_external_receive_books_no_loss_item(self):
		"""Send 22KT-equivalent scrap, get 24KT back — and nothing else. The loss is a
		number on the Recovery Summary, never a stock-increasing row."""
		re = self._external_unused_material_entry()
		re.receive_from_supplier(recovery_weight=3.6)
		re.reload()

		self.assertGreater(re.refining_loss, 0)

		repack = frappe.get_doc("Stock Entry", re.repack_se)
		received = [
			row for row in repack.items if row.t_warehouse and not row.s_warehouse
		]
		self.assertTrue(received)
		for row in received:
			self.assertFalse(
				row.item_code.upper().startswith(("ML-", "FL-")),
				f"{row.item_code} is a loss item received into stock",
			)

	def test_loss_guard_survives_a_site_without_the_pure_loss_item(self):
		"""Regression: resolving the loss set through get_dust_item() would, on a site
		with no ML-G-24KT-99.9-Y, fall back to the recovered PURE GOLD item — making the
		guard throw on the legitimate metal row and block every external receive."""
		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Unused/Loose Material Refining"
		re.is_external = 1
		re.company = "Test_Company"
		re.refined_metal_item = "M-G-24KT-99.9-Y"

		se = frappe.new_doc("Stock Entry")
		se.append(
			"items",
			{
				"item_code": "M-G-24KT-99.9-Y",
				"qty": 3.6,
				"t_warehouse": "Waxing RM - T",
			},
		)

		with patch.object(type(re), "get_dust_item", return_value="M-G-24KT-99.9-Y"):
			# Must not raise: the recovered metal is never an offender.
			re._assert_no_loss_output(se)

	def test_external_serial_material_table_excludes_the_design_code(self):
		"""The design code is a PIECE COUNT, not refinable grams. External serial
		refining keeps it out of Material Items entirely — including the self-referential
		BOM row that produced the duplicate."""
		snc = create_snc(self)
		snc.submit()
		sn = frappe.get_doc("Serial No", snc.fg_serial_no)

		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Serial Number Refining"
		re.is_external = 1
		re.company = "Test_Company"
		re.supplier = "Test_Supplier"
		re.department = "Tagging - T"
		re.warehouse = "Tagging FG - T"
		re.refining_department = "Refinery - T"
		re.manufacturer = "Shubh"
		re.scan_serial_no_action(sn.name)

		self.assertTrue(re.material_items, "no BOM components were fetched")
		for row in re.material_items:
			self.assertNotEqual(
				row.item_code,
				sn.item_code,
				"the design code is still in the Material Items table",
			)
			self.assertEqual(row.source_type, "BOM Component")

		# The serial still has to reach the refiner — its movement now comes from
		# serial_no_details instead of the material table.
		movement = re._serial_movement_rows()
		self.assertEqual(len(movement), 1)
		self.assertEqual(movement[0].serial_no, sn.name)
		self.assertEqual(movement[0].item_code, sn.item_code)

	def test_serial_movement_rows_skip_serials_already_in_the_table(self):
		"""An entry submitted BEFORE this change still carries its FG row. Synthesising
		a movement row for it too would transfer/consume the piece twice."""
		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Serial Number Refining"
		re.is_external = 1
		re.company = "Test_Company"
		re.warehouse = "Tagging FG - T"
		re.append(
			"serial_no_details",
			{"serial_number": "SN-LEGACY-1", "item_code": "Test Design", "pcs": 1},
		)

		self.assertEqual(len(re._serial_movement_rows()), 1)

		re.append(
			"material_items",
			{
				"item_code": "Test Design",
				"qty": 1,
				"serial_no": "SN-LEGACY-1",
				"source_type": "Serial Number",
			},
		)
		self.assertEqual(re._serial_movement_rows(), [])

	def test_internal_serial_refining_keeps_the_design_code(self):
		"""Scope guard: only external refining changed."""
		re = frappe.new_doc("Refining Entry")
		re.refining_type = "Serial Number Refining"
		re.company = "Test_Company"
		re.warehouse = "Tagging FG - T"
		re.append(
			"serial_no_details",
			{"serial_number": "SN-LEGACY-1", "item_code": "Test Design", "pcs": 1},
		)
		self.assertEqual(re._serial_movement_rows(), [])

	# --- Renamed vocabulary: every copy of the option list must agree with the DocField,
	# and no stale Property Setter may shadow it. ---

	def test_refining_type_options_are_the_renamed_set(self):
		self.assertEqual(
			frappe.get_meta("Refining Entry").get_field("refining_type").options,
			REFINING_TYPE_OPTIONS,
		)

	def test_source_type_options_are_the_renamed_set(self):
		self.assertEqual(
			frappe.get_meta("Refining Material Line").get_field("source_type").options,
			"\n".join(
				[
					"",
					"MWO",
					"Serial Number",
					SOURCE_TYPE_SCRAP,
					SOURCE_TYPE_UNUSED,
					"Loss Item",
					"Consumable",
					"BOM Component",
				]
			),
		)

	def test_batch_type_options_are_the_renamed_set(self):
		"""Also the regression guard on the external git_action_v16 fixture branch, which
		still ships the pre-rename "\\nScrap" options for this Custom Field."""
		self.assertEqual(
			frappe.get_meta("Batch").get_field("custom_batch_type").options,
			"\n" + BATCH_TYPE_UNUSED,
		)

	def test_no_stale_select_options_property_setter(self):
		for doctype, fieldname in RENAMED_SELECTS:
			self.assertEqual(
				frappe.db.count(
					"Property Setter",
					{
						"doc_type": doctype,
						"field_name": fieldname,
						"property": ["in", ["options", "default"]],
					},
				),
				0,
				f"a Property Setter is shadowing {doctype}.{fieldname}",
			)

	def test_report_filter_options_match_the_doctype(self):
		"""The two query reports duplicate the refining_type option list in JS, where it
		cannot be derived. A drifted copy silently returns zero rows, so pin it here."""
		canonical = frappe.get_meta("Refining Entry").get_field("refining_type").options
		for report in ("weekly_recovery_efficiency", "daily_refining_recovery_report"):
			path = frappe.get_app_path(
				"jewellery_erpnext", "refining", "report", report, f"{report}.js"
			)
			with open(path) as fh:
				source = fh.read()
			found = re.findall(r'options:\s*"((?:[^"\\]|\\.)*)"', source)
			self.assertTrue(found, f"{report}.js declares no options string")
			self.assertIn(
				canonical,
				[opts.encode().decode("unicode_escape") for opts in found],
				f"{report}.js refining_type options have drifted from the DocField",
			)

	def test_terminology_data_patch_swaps_without_collapsing(self):
		"""The swap is the risky part: Dust->Scrap while Scrap->Unused/Loose Material, in
		one statement. Plant the PRE-rename state with raw SQL (save() can no longer accept
		the old literals), run the patch, and assert a 1:1 mapping — then run it again and
		assert the fence held."""
		scrap = frappe.get_doc(
			{
				"doctype": "Refining Entry",
				"company": "Test_Company",
				"refining_type": REFINING_TYPE_SCRAP,
				"posting_date": today(),
				"department": "Waxing - T",
				# ignore_mandatory skips reqd fields, not validate() — and Scrap Refining
				# still has to clear the Physical Quantity guard.
				"physical_quantity": PLACEHOLDER_PHYSICAL_QTY,
			}
		).insert(ignore_mandatory=True)
		unused = frappe.get_doc(
			{
				"doctype": "Refining Entry",
				"company": "Test_Company",
				"refining_type": REFINING_TYPE_UNUSED,
				"posting_date": today(),
				"department": "Waxing - T",
			}
		).insert(ignore_mandatory=True)

		frappe.db.set_value(
			"Refining Entry",
			scrap.name,
			"refining_type",
			"Dust Refining",
			update_modified=False,
		)
		frappe.db.set_value(
			"Refining Entry",
			unused.name,
			"refining_type",
			"Scrap Refining",
			update_modified=False,
		)
		clear_swap_sentinel()
		self.addCleanup(set_swap_sentinel)

		# Driven through _apply_swap, not execute(): this site has already migrated, so
		# post-rename values exist all over the table (every other test makes them) and
		# execute()'s fail-closed pre-flight would — correctly — refuse. Both of its fences
		# are asserted below instead.
		apply_terminology_swap(frappe.db.has_column("Batch", "custom_batch_type"))

		self.assertEqual(
			frappe.db.get_value("Refining Entry", scrap.name, "refining_type"),
			REFINING_TYPE_SCRAP,
		)
		self.assertEqual(
			frappe.db.get_value("Refining Entry", unused.name, "refining_type"),
			REFINING_TYPE_UNUSED,
		)
		self.assertNotEqual(scrap.name, unused.name)

		# Fence 1 — pre-flight: the sentinel is still clear, but the rows above are now
		# post-rename, so execute() must refuse rather than swap them a second time.
		swap_terminology()
		self.assertEqual(
			frappe.db.get_value("Refining Entry", scrap.name, "refining_type"),
			REFINING_TYPE_SCRAP,
		)
		self.assertEqual(
			frappe.db.get_value("Refining Entry", unused.name, "refining_type"),
			REFINING_TYPE_UNUSED,
		)

		# Fence 2 — sentinel: refusing above also SETS it, so the next run short-circuits
		# before the pre-flight even runs.
		swap_terminology()
		self.assertEqual(
			frappe.db.get_value("Refining Entry", scrap.name, "refining_type"),
			REFINING_TYPE_SCRAP,
		)
		self.assertEqual(
			frappe.db.get_value("Refining Entry", unused.name, "refining_type"),
			REFINING_TYPE_UNUSED,
		)

	# --- Variant restrictions (Manufacturing Setting -> Refining Variant Restrictions) ---

	def test_restriction_excludes_variant_from_autofetch(self):
		"""Auto-fetched rows are DROPPED with a notice, not thrown on: the operator never
		chose them. System Quantity must drop in lockstep, or difference_quantity is wrong
		and validate_dust_opening_material throws on a difference they cannot fill."""
		add_variant_restriction(self, "ML", REFINING_TYPE_SCRAP)
		loss_entry()

		re = frappe.new_doc("Refining Entry")
		re.refining_type = REFINING_TYPE_SCRAP
		re.company = "Test_Company"
		re.department = "Waxing - T"
		re.refining_department = "Refinery - T"
		re.manufacturer = "Shubh"
		re.from_date = today()
		re.to_date = today()
		re.physical_quantity = PLACEHOLDER_PHYSICAL_QTY
		re.save()

		self.assertEqual(
			[r.item_code for r in re.material_items if r.item_code.startswith("ML-")],
			[],
		)
		self.assertEqual(
			flt(re.system_quantity, 3),
			flt(sum(flt(r.qty) for r in re.material_items), 3),
			"System Quantity must equal the sum of the surviving rows",
		)

	def test_restriction_scoped_to_its_refining_type(self):
		"""A restriction on another type must not touch this one."""
		add_variant_restriction(self, "ML", REFINING_TYPE_UNUSED)
		loss_entry()

		re = frappe.new_doc("Refining Entry")
		re.refining_type = REFINING_TYPE_SCRAP
		re.company = "Test_Company"
		re.department = "Waxing - T"
		re.refining_department = "Refinery - T"
		re.manufacturer = "Shubh"
		re.from_date = today()
		re.to_date = today()
		re.physical_quantity = PLACEHOLDER_PHYSICAL_QTY
		re.save()

		self.assertTrue(
			[r for r in re.material_items if (r.item_code or "").startswith("ML-")],
			"ML rows must still be fetched when the restriction names a different type",
		)

	def test_blank_refining_type_blocks_every_type(self):
		add_variant_restriction(self, "ML", None)
		re = frappe.new_doc("Refining Entry")
		re.refining_type = REFINING_TYPE_SCRAP
		re.company = "Test_Company"
		re.department = "Waxing - T"
		re.refining_department = "Refinery - T"
		re.manufacturer = "Shubh"
		self.assertEqual(re._restricted_variants(), frozenset({"ML"}))

		re.refining_type = REFINING_TYPE_UNUSED
		re.__dict__.pop("_refining_restriction_cache", None)
		self.assertEqual(re._restricted_variants(), frozenset({"ML"}))

	def test_manual_material_row_of_restricted_variant_throws(self):
		"""Hand-added rows DO throw — the operator chose them, so silence would hide it."""
		add_variant_restriction(self, "ML", REFINING_TYPE_SCRAP)
		re = frappe.new_doc("Refining Entry")
		re.refining_type = REFINING_TYPE_SCRAP
		re.company = "Test_Company"
		re.department = "Waxing - T"
		re.refining_department = "Refinery - T"
		re.manufacturer = "Shubh"
		re.from_date = today()
		re.to_date = today()
		re.append(
			"material_items",
			{
				"item_code": "ML-G-22KT-91.9-Y",
				"qty": 1.0,
				"source_type": SOURCE_TYPE_SCRAP,
			},
		)
		self.assertRaises(frappe.ValidationError, re.save)

	def test_restriction_matches_the_template_item_code_directly(self):
		"""Second match arm: the item IS the restricted template, not a variant of it."""
		add_variant_restriction(self, "ML", REFINING_TYPE_SCRAP)
		re = frappe.new_doc("Refining Entry")
		re.refining_type = REFINING_TYPE_SCRAP
		re.company = "Test_Company"
		re.manufacturer = "Shubh"
		self.assertEqual(
			re._blocked_item_codes(["ML", "ML-G-22KT-91.9-Y"]),
			{"ML", "ML-G-22KT-91.9-Y"},
		)

	def test_pure_loss_item_is_exempt_from_restriction(self):
		"""Restricting ML must not make the mandatory physical-difference row unenterable."""
		add_variant_restriction(self, "ML", REFINING_TYPE_SCRAP)
		re = frappe.new_doc("Refining Entry")
		re.refining_type = REFINING_TYPE_SCRAP
		re.company = "Test_Company"
		re.manufacturer = "Shubh"
		self.assertIn(PURE_LOSS_ITEM, re._restriction_exempt_items())

	def test_restriction_fails_open_without_a_manufacturing_setting(self):
		"""THE critical property: no resolvable setting means no restrictions and refining
		behaves exactly as it did before the feature existed."""
		add_variant_restriction(self, "ML", REFINING_TYPE_SCRAP)
		loss_entry()

		re = frappe.new_doc("Refining Entry")
		re.refining_type = REFINING_TYPE_SCRAP
		re.company = "Test_Company"
		re.department = "Waxing - T"
		re.refining_department = "Refinery - T"
		re.manufacturer = "Shubh"
		re.from_date = today()
		re.to_date = today()
		re.physical_quantity = PLACEHOLDER_PHYSICAL_QTY
		with patch(
			"jewellery_erpnext.refining.doctype.refining_entry.refining_entry.resolve_manufacturing_setting",
			return_value=None,
		):
			re.save()
			self.assertEqual(re._restricted_variants(), frozenset())
		self.assertTrue(
			[r for r in re.material_items if (r.item_code or "").startswith("ML-")],
			"fail-open must fetch the ML rows exactly as an unrestricted site does",
		)

	def test_restriction_applies_to_external_refining_too(self):
		add_variant_restriction(self, "ML", REFINING_TYPE_SCRAP)
		re = frappe.new_doc("Refining Entry")
		re.refining_type = REFINING_TYPE_SCRAP
		re.is_external = 1
		re.company = "Test_Company"
		re.department = "Waxing - T"
		re.manufacturer = "Shubh"
		re.append(
			"material_items",
			{
				"item_code": "ML-G-22KT-91.9-Y",
				"qty": 1.0,
				"source_type": SOURCE_TYPE_SCRAP,
			},
		)
		self.assertRaises(frappe.ValidationError, re.save)

	def test_manufacturing_setting_rejects_unknown_refining_type(self):
		"""Guards against a stale type surviving a future rename via bulk edit / the API."""
		ms = frappe.get_doc("Manufacturing Setting", "Shubh")
		ms.append(
			"refining_variant_restrictions",
			{"variant": "ML", "refining_type": "Dust Refining"},
		)
		self.assertRaises(frappe.ValidationError, ms.save)

	def tearDown(self):
		return super().tearDown()


def add_variant_restriction(test, variant, refining_type=None, manufacturer="Shubh"):
	"""Append a (variant, refining_type) restriction to a Manufacturing Setting, and clear
	the table again on teardown — a leaked row would poison every other test in the class,
	several of which refine ML-* material."""
	ms = frappe.get_doc("Manufacturing Setting", manufacturer)
	ms.append(
		"refining_variant_restrictions",
		{"variant": variant, "refining_type": refining_type},
	)
	ms.save()

	def _clear():
		doc = frappe.get_doc("Manufacturing Setting", manufacturer)
		doc.set("refining_variant_restrictions", [])
		doc.save()

	test.addCleanup(_clear)


def loss_entry():
	se = frappe.new_doc("Stock Entry")
	se.company = "Test_Company"
	se.manufacturer = "Shubh"
	se.branch = frappe.db.exists("Branch", {"branch_name": "Test Branch"})
	se.stock_entry_type = "Material Receipt"
	se.append(
		"items",
		{
			"t_warehouse": "Waxing Scrap - T",
			"item_code": "ML-G-18KT-75.4-P",
			"qty": 2.71,
		},
	)
	se.append(
		"items",
		{
			"t_warehouse": "Waxing Scrap - T",
			"item_code": "ML-G-22KT-91.9-Y",
			"qty": 1.67,
		},
	)
	se.save()
	se.submit()


def gold_receipt(warehouse, item_code, qty):
	se = frappe.new_doc("Stock Entry")
	se.company = "Test_Company"
	se.manufacturer = "Shubh"
	se.branch = frappe.db.exists("Branch", {"branch_name": "Test Branch"})
	se.stock_entry_type = "Material Receipt"
	se.append("items", {"t_warehouse": warehouse, "item_code": item_code, "qty": qty})
	se.save()
	se.submit()


def mwo_semi_finished_goods(self):
	pmo = create_pmo(self)
	mwo_list = frappe.get_all(
		"Manufacturing Work Order",
		filters={"manufacturing_order": pmo.name},
		fields=["name", "department", "manufacturing_order"],
	)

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

			dir_for_receive(dir_issue)

	return mwo


class TestRefiningNamingSeries(IntegrationTestCase):
	"""The series letters must track the current type names.

	They used to trail the Dust->Scrap / Scrap->Unused-Loose rename, so the actual scrap
	type minted RFN-DST- ("dust") while SCP- ("scrap") went to unused/loose material.
	"""

	@classmethod
	def setUpClass(cls):
		return

	def _series_for(self, refining_type):
		re = frappe.new_doc("Refining Entry")
		re.refining_type = refining_type
		re.set_naming_series()
		return re.naming_series

	def test_scrap_refining_mints_scp(self):
		self.assertEqual(self._series_for(REFINING_TYPE_SCRAP), "RFN-SCP-.YY.-.#####")

	def test_unused_loose_material_mints_ulm(self):
		self.assertEqual(self._series_for(REFINING_TYPE_UNUSED), "RFN-ULM-.YY.-.#####")

	def test_work_order_and_serial_are_unchanged(self):
		self.assertEqual(
			self._series_for(REFINING_TYPE_WORK_ORDER), "RFN-MWO-.YY.-.#####"
		)
		self.assertEqual(self._series_for(REFINING_TYPE_SERIAL), "RFN-SRN-.YY.-.#####")

	def test_every_minted_series_is_a_valid_option(self):
		options = frappe.get_meta("Refining Entry").get_field("naming_series").options
		allowed = set(options.split("\n"))
		for refining_type in REFINING_TYPES:
			self.assertIn(self._series_for(refining_type), allowed)

	def test_options_are_exactly_the_minted_set(self):
		# The option list and set_naming_series must not drift apart: an option nothing
		# mints is dead, and a minted series that is not an option fails Select validation
		# (which is how RFN-ULM- first broke, shadowed by a stale Property Setter).
		options = frappe.get_meta("Refining Entry").get_field("naming_series").options
		self.assertEqual(
			set(options.split("\n")),
			{self._series_for(t) for t in REFINING_TYPES},
		)

	def test_saving_rewrites_a_retired_series_value(self):
		# 112 live documents are stored on the retired RFN-DST- series, which is no longer an
		# option. They cannot be stranded on it: set_naming_series runs from validate(), so
		# any save re-derives the field from refining_type. The document NAME is immutable
		# and keeps its RFN-DST- prefix -- only the field is corrected.
		re = frappe.new_doc("Refining Entry")
		re.refining_type = REFINING_TYPE_SCRAP
		re.naming_series = "RFN-DST-.YY.-.#####"
		re.set_naming_series()
		self.assertEqual(re.naming_series, "RFN-SCP-.YY.-.#####")

	def test_blank_type_does_not_default_to_a_type_series(self):
		# set_naming_series is a no-op for a blank type, so Frappe falls back to the FIRST
		# option -- which must not be one that reads as a specific refining type.
		options = frappe.get_meta("Refining Entry").get_field("naming_series").options
		self.assertEqual(options.split("\n")[0], "RFN-MWO-.YY.-.#####")


class TestReceiveFromSupplierSignature(IntegrationTestCase):
	"""``Received Quantity (if applicable)`` was write-only and is gone."""

	@classmethod
	def setUpClass(cls):
		return

	def test_received_qty_is_not_a_parameter(self):
		import inspect

		from jewellery_erpnext.refining.doctype.refining_entry.refining_entry import (
			RefiningEntry,
		)

		params = inspect.signature(RefiningEntry.receive_from_supplier).parameters
		self.assertNotIn("received_qty", params)
		self.assertIn("recovery_weight", params)

	def test_dialog_no_longer_asks_for_it(self):
		import pathlib

		js = pathlib.Path(frappe.get_app_path("jewellery_erpnext")) / (
			"refining/doctype/refining_entry/refining_entry.js"
		)
		self.assertNotIn("received_qty", js.read_text())


class TestExternalPoBillableItem(IntegrationTestCase):
	"""The PO line bills the matched Refinery Price List's own item.

	Every line used to go out on the generic REF-SVC-001 charge item, so a Purchase Order
	never said what was actually being refined. No test pinned item_code, which is why it
	went unnoticed.
	"""

	@classmethod
	def setUpClass(cls):
		return

	def _entry(self, pricing_item="REF-MD-001", item_code="ML-G-22KT-91.9-Y"):
		re = frappe.new_doc("Refining Entry")
		re.refining_type = REFINING_TYPE_SCRAP
		re.is_external = 1
		re.company = "Test_Company"
		re.supplier = "Test_Supplier"
		re.manufacturer = "Shubh"
		re.pricing_item = pricing_item
		re.supplier_warehouse = frappe.db.get_value(
			"Warehouse",
			{"company": "Test_Company", "is_group": 0, "disabled": 0},
			"name",
		)
		re.append(
			"material_items",
			{
				"item_code": item_code,
				"qty": 20.0,
				"uom": "Gram",
				"source_type": SOURCE_TYPE_SCRAP,
			},
		)
		return re

	def test_line_uses_the_price_lists_item(self):
		price_list = frappe.get_doc(
			{
				"doctype": "Refinery Price List",
				"item": "REF-RMS-001",
				"refining_type": REFINING_TYPE_SCRAP,
			}
		)
		price_list.append(
			"slabs",
			{
				"from_weight": 0,
				"to_weight": 0,
				"charge_type": "Flat Charge",
				"rate": 750,
				"weight_basis": "Gross Weight",
			},
		)
		price_list.append("covered_items", {"item_code": "ML-G-22KT-91.9-Y"})
		price_list.insert(ignore_permissions=True)
		self.addCleanup(
			frappe.delete_doc,
			"Refinery Price List",
			price_list.name,
			force=1,
			ignore_permissions=True,
			delete_permanently=True,
		)

		lines, _unpriced = self._entry()._external_po_lines()
		self.assertEqual(len(lines), 1)
		self.assertEqual(lines[0]["item_code"], "REF-RMS-001")
		self.assertEqual(lines[0]["rate"], 750)

	def test_stock_item_line_carries_a_warehouse(self):
		# REF-* categories are stock items; ERPNext rejects a stock PO line without one.
		lines, _unpriced = self._entry()._external_po_lines()
		self.assertTrue(
			frappe.db.get_value("Item", lines[0]["item_code"], "is_stock_item"),
			"this test is only meaningful for a stock item",
		)
		self.assertTrue(lines[0].get("warehouse"))

	def test_uncovered_material_still_falls_back_to_the_pricing_item(self):
		# Nothing covers ML-G-18KT-75.4-P directly, so the group falls back to the entry's
		# own pricing category (REF-MD-001) -- and bills under THAT, not the generic charge
		# item. The fallback category has its own price list, so the line is priced, not
		# unpriced; the uncovered-and-unpriceable case is
		# test_external_refining_po_unpriced_category_line.
		lines, unpriced = self._entry(item_code="ML-G-18KT-75.4-P")._external_po_lines()
		self.assertEqual(len(lines), 1)
		self.assertEqual(lines[0]["item_code"], "REF-MD-001")
		self.assertEqual(unpriced, [])
		self.assertTrue(lines[0]["custom_refining_price_list"])

	def test_billable_items_all_have_the_uoms_a_flat_charge_needs(self):
		# A Flat Charge bills 1 Nos, but the categories are seeded with only Gram/Litre.
		from jewellery_erpnext.patches.seed_refining_masters import (
			DUST_ITEMS,
			SERVICE_ITEM,
		)

		for item_code in [SERVICE_ITEM] + [code for code, *_ in DUST_ITEMS]:
			if not frappe.db.exists("Item", item_code):
				continue
			uoms = set(
				frappe.db.get_all(
					"UOM Conversion Detail",
					filters={"parent": item_code},
					pluck="uom",
				)
			)
			self.assertIn("Nos", uoms, f"{item_code} cannot bill a flat charge")
			self.assertIn("Gram", uoms, f"{item_code} cannot bill a per-gram charge")


class TestDustReceiptDifferenceAccount(IntegrationTestCase):
	"""The dust opening receipt never carries a Stock account as its Difference Account.

	ERPNext fills a blank one from the item / item group default expense account, and on
	prod the Refining Scrap default was the scrap warehouse's Stock account -- so every
	Refining Entry with a dust shortfall died in on_submit. DB-free: every read is patched.
	"""

	@classmethod
	def setUpClass(cls):
		return

	def _account_for(self, item_default=None, group_default=None, preset=None):
		from types import SimpleNamespace

		from jewellery_erpnext.refining.doctype.refining_entry.refining_entry import (
			RefiningEntry,
		)

		account_types = {
			"Refining Scrap - T": "Stock",
			"Refining Gain - T": "Income Account",
		}

		def _cached(doctype, name, field):
			if doctype == "Company":
				return "Stock Adjustment - T"
			return account_types.get(name)

		row = SimpleNamespace(item_code="REF-CF-001", expense_account=preset)
		entry = SimpleNamespace(company="Test_Company")
		with (
			patch("frappe.get_cached_value", side_effect=_cached),
			patch(
				"erpnext.stock.doctype.item.item.get_item_defaults",
				return_value={"expense_account": item_default},
			),
			patch(
				"erpnext.setup.doctype.item_group.item_group.get_item_group_defaults",
				return_value={"expense_account": group_default},
			),
		):
			RefiningEntry.set_dust_receipt_difference_account(
				entry, SimpleNamespace(items=[row])
			)
		return row.expense_account

	def test_stock_type_default_falls_back_to_stock_adjustment(self):
		self.assertEqual(
			self._account_for(group_default="Refining Scrap - T"),
			"Stock Adjustment - T",
		)

	def test_usable_configured_account_is_kept(self):
		self.assertEqual(
			self._account_for(item_default="Refining Gain - T"), "Refining Gain - T"
		)

	def test_no_default_uses_stock_adjustment(self):
		self.assertEqual(self._account_for(), "Stock Adjustment - T")

	def test_explicit_account_is_left_alone(self):
		self.assertEqual(
			self._account_for(preset="Refining Gain - T"), "Refining Gain - T"
		)


class TestDustShortfallFloatResidue(IntegrationTestCase):
	"""Float residue is never a dust shortfall.

	Three-decimal FIFO allocations still add up in binary floating point, so a row met in
	full can sum a hair short (0.022 + 0.006 = 0.027999999999999997). That ~1e-18 used to
	be booked as a shortfall and receipted as a row that rounds to zero, failing the whole
	submit with "Qty in Stock UOM can not be zero" (RFN-SCP-26-00023). DB-free: every
	read is patched and the Stock Entry is a recording fake.
	"""

	@classmethod
	def setUpClass(cls):
		return

	def _stock_entry(self):
		from types import SimpleNamespace
		from unittest.mock import MagicMock

		se = SimpleNamespace(name="MAT-STE-TEST", items=[])
		se.append = lambda table, row: se.items.append(frappe._dict(row))
		se.insert = MagicMock()
		se.submit = MagicMock()
		return se

	def _entry(self, **attrs):
		from types import SimpleNamespace
		from unittest.mock import MagicMock

		return SimpleNamespace(
			**{
				"name": "RFN-SCP-TEST",
				"company": "Test_Company",
				"refining_type": REFINING_TYPE_SCRAP,
				"is_external": 0,
				"warehouse": "Pre Polish Scrap - T",
				"refining_warehouse": "Refining RM - T",
				"supplier": "Refinery Supplier - T",
				"manufacturer": "Shubh",
				"db_set": MagicMock(),
				**attrs,
			}
		)

	def _transfer(self, qty, allocations):
		"""Run create_material_transfer_se for one batched row whose FIFO allocation
		returns ``allocations``; return (_dust_shortfalls, the transfer Stock Entry)."""
		from jewellery_erpnext.refining.doctype.refining_entry.refining_entry import (
			RefiningEntry,
		)

		entry = self._entry(
			material_items=[
				frappe._dict(item_code="FL-TEST", qty=qty, uom="Gram", purity="91.75")
			],
			_serial_movement_rows=lambda: [],
			allocate_fifo_batches=lambda *args, **kwargs: [
				{"batch_no": f"BATCH-{i}", "qty": q} for i, q in enumerate(allocations)
			],
			_stamp_batch_ownership=lambda se: None,
		)
		# kggk_uat: the transfer's pre-lock also asks whether consolidate_refinery_batches will
		# run (the real gate, on this stand-in).
		entry._consolidates_batches = lambda target_warehouse: (
			RefiningEntry._consolidates_batches(entry, target_warehouse)
		)
		real_get_value = frappe.db.get_value

		def _get_value(doctype, *args, **kwargs):
			if doctype == "Item" and args[1:2] == ("has_batch_no",):
				return 1
			return real_get_value(doctype, *args, **kwargs)

		se = self._stock_entry()
		with (
			patch("frappe.new_doc", return_value=se),
			patch.object(frappe.db, "get_value", side_effect=_get_value),
			# The naming-counter pre-lock (tests/test_multi_counter_prelock.py) would
			# otherwise build its stubs from the patched new_doc and lock tabSeries.
			patch(
				"jewellery_erpnext.jewellery_erpnext.lock_order.preallocate_series_for_docs"
			),
			patch("jewellery_erpnext.jewellery_erpnext.lock_order.series_stubs"),
		):
			RefiningEntry.create_material_transfer_se(entry)
		return entry._dust_shortfalls, se

	def test_two_batch_residue_is_not_a_shortfall(self):
		# RFN-SCP-26-00023 row 18.
		shortfalls, se = self._transfer(0.028, [0.022, 0.006])
		self.assertEqual(shortfalls, [])
		self.assertEqual([row.qty for row in se.items], [0.022, 0.006])

	def test_seven_batch_residue_is_not_a_shortfall(self):
		# RFN-SCP-26-00023 row 35.
		shortfalls, _se = self._transfer(
			0.058, [0.006, 0.009, 0.009, 0.016, 0.005, 0.008, 0.005]
		)
		self.assertEqual(shortfalls, [])

	def test_real_shortfall_is_kept_and_rounded(self):
		# Unrounded, 0.030 - (0.022 + 0.006) is 0.0020000000000000018.
		shortfalls, _se = self._transfer(0.030, [0.022, 0.006])
		self.assertEqual([sf["qty"] for sf in shortfalls], [0.002])

	def test_receipt_skips_float_residue_rows(self):
		from jewellery_erpnext.refining.doctype.refining_entry.refining_entry import (
			RefiningEntry,
		)

		# The exact shortfalls RFN-SCP-26-00023's traceback carried into the receipt.
		entry = self._entry(
			_dust_shortfalls=[
				{
					"item_code": "FL-TEST-A",
					"qty": 3.469446951953614e-18,
					"uom": "Gram",
					"purity": "91.75",
				},
				{
					"item_code": "FL-TEST-B",
					"qty": 6.938893903907228e-18,
					"uom": "Gram",
					"purity": "91.75",
				},
				{
					"item_code": "REF-CF-001",
					"qty": 29258.5,
					"uom": "Gram",
					"purity": None,
				},
			],
			get_dust_opening_batch=lambda item_code: "DUST-BATCH",
			set_dust_receipt_difference_account=lambda se: None,
		)
		se = self._stock_entry()
		with patch("frappe.new_doc", return_value=se):
			RefiningEntry.create_dust_opening_receipt_se(
				entry, target_warehouse="Refinery WIP - T"
			)
		self.assertEqual(
			[(row.item_code, row.qty) for row in se.items], [("REF-CF-001", 29258.5)]
		)
		se.insert.assert_called_once()


class TestSubmitWriteBudget(IntegrationTestCase):
	"""A refining submit raises frappe's 200k writes-per-transaction cap before it builds
	its Stock Entries: RFN-SCP-26-00022's 12,298-line transfer crossed it and was reverted
	(TooManyWritesError). DB-free: the Stock Entry builders are stubs.
	"""

	@classmethod
	def setUpClass(cls):
		return

	def _cap_seen_by(self, **attrs):
		from types import SimpleNamespace

		from jewellery_erpnext.refining.doctype.refining_entry.refining_entry import (
			RefiningEntry,
		)

		seen = []

		def record(*args, **kwargs):
			seen.append(frappe.db.MAX_WRITES_PER_TRANSACTION)

		entry = SimpleNamespace(
			parent_refining_entry=None,
			on_submit_external=record,
			create_material_transfer_se=record,
			consolidate_refinery_batches=lambda *args, **kwargs: None,
			refining_warehouse=None,
			**attrs,
		)
		with patch.object(frappe.db, "MAX_WRITES_PER_TRANSACTION", 200_000):
			RefiningEntry.on_submit(entry)
		return seen

	def test_external_submit_runs_with_the_raised_cap(self):
		self.assertEqual(self._cap_seen_by(is_external=1), [800_000])

	def test_internal_submit_runs_with_the_raised_cap(self):
		self.assertEqual(
			self._cap_seen_by(is_external=0, refining_type=REFINING_TYPE_WORK_ORDER),
			[800_000],
		)


class TestSupplierReceiptDifferenceAccount(IntegrationTestCase):
	"""Receive from Supplier picks its Difference Account the same way the dust receipt does.

	Its Manufacture Stock Entry left the account blank, so ERPNext took the refining items'
	default -- the Refining Scrap warehouse's Stock account -- and rejected the receipt.
	The account choice itself is covered by TestDustReceiptDifferenceAccount; this pins the
	wiring. DB-free.
	"""

	@classmethod
	def setUpClass(cls):
		return

	def test_the_difference_account_is_set_before_the_entry_is_inserted(self):
		import inspect

		from jewellery_erpnext.refining.doctype.refining_entry.refining_entry import (
			RefiningEntry,
		)

		source = inspect.getsource(RefiningEntry.receive_from_supplier)
		guard = source.find("self.set_dust_receipt_difference_account(se)")
		insert = source.find("se.insert(")

		self.assertNotEqual(guard, -1, "receive_from_supplier no longer sets the Difference Account")
		self.assertLess(guard, insert, "the Difference Account must be set before se.insert()")


class TestSerialPurityFromOwnBom(IntegrationTestCase):
	"""A scanned serial's purity comes from its OWN as-built BOM (custom_bom_no).

	FG design items carry no Metal Purity attribute, and the item-level fallback reads the
	design's newest active BOM -- on prod a different piece's BOM with a blank purity -- so
	scanning such a serial threw "Metal Purity is mandatory". DB-free: every read is patched.
	"""

	@classmethod
	def setUpClass(cls):
		return

	def _purity(
		self, serial_bom="BOM-SN", header=None, detail=None, item=None, bom_no=None
	):
		from types import SimpleNamespace

		from jewellery_erpnext.refining.doctype.refining_entry.refining_entry import (
			RefiningEntry,
		)

		header = header or {}
		detail = detail or {}

		def _get_value(doctype, filters=None, fieldname=None, **kwargs):
			if doctype == "Serial No":
				return serial_bom
			if doctype == "BOM" and isinstance(filters, dict):
				# the design item's newest active BOM
				return "BOM-NEWEST"
			if doctype == "BOM":
				return header.get(filters)
			if doctype == "BOM Metal Detail":
				return detail.get(filters["parent"])

		entry = SimpleNamespace(get_item_purity=lambda item_code: item)
		with patch.object(frappe.db, "get_value", side_effect=_get_value):
			return RefiningEntry.get_serial_purity(entry, "SN-1", "FG-ITEM", bom_no)

	def test_serial_bom_wins_over_the_newest_active_bom(self):
		self.assertEqual(
			self._purity(header={"BOM-SN": "91.75", "BOM-NEWEST": None}), "91.75"
		)

	def test_blank_bom_header_reads_the_metal_detail(self):
		self.assertEqual(self._purity(detail={"BOM-SN": "92.0"}), "92.0")

	def test_metal_detail_wins_over_a_stale_header(self):
		"""The header keeps the order's 91.9 while the metal used (and its manufacturing
		order) is 91.75 -- 21 active serial BOMs on a prod copy."""
		self.assertEqual(
			self._purity(header={"BOM-SN": "91.9"}, detail={"BOM-SN": "91.75"}), "91.75"
		)

	def test_bom_without_purity_falls_back_to_the_item(self):
		self.assertEqual(self._purity(item="91.9"), "91.9")

	def test_serial_without_its_own_bom_uses_the_active_bom(self):
		self.assertEqual(
			self._purity(serial_bom=None, header={"BOM-NEWEST": "75.4"}), "75.4"
		)

	def test_passed_bom_is_used_as_is(self):
		self.assertEqual(
			self._purity(
				bom_no="BOM-PASSED", header={"BOM-PASSED": "91.75", "BOM-SN": "58.5"}
			),
			"91.75",
		)


class TestSerialMaterialRows(IntegrationTestCase):
	"""Material Items built for a scanned serial. The serial and BOM reads are patched.

	* A serial BOM that lists its own design item must not add it again as a BOM Component:
	  internal refining showed the design code twice, and that self row -- a piece count
	  with no purity -- was the only BOM Component on such BOMs, zeroing the Recovery Summary.
	* The serial row is a scan-time snapshot of its BOM (weights, purity and pure weight
	  together), so a rebuild keeps a saved purity and reads the BOM only for a blank one.
	"""

	@classmethod
	def setUpClass(cls):
		return

	DESIGN_ONLY_BOM = [
		frappe._dict(item_code="FG-DESIGN", qty=1, stock_qty=1, uom="Nos", stock_uom="Nos")
	]

	def test_missing_bom_component_variants_are_resolved_from_detail_attributes(self):
		from jewellery_erpnext.refining.doctype.refining_entry import (
			refining_entry as re_module,
		)

		diamond_code = "D-NT-RO-6B-+11.5-12"
		detail = frappe._dict(
			item="D",
			item_variant=None,
			quantity=1.08,
			diamond_type="Natural",
			stone_shape="Round",
			diamond_grade="6B",
			diamond_sieve_size="+11.5-12",
			sieve_size_range="+11-14",
			stock_uom="Nos",
		)
		template_attributes = [
			frappe._dict(attribute=attribute)
			for attribute in (
				"Diamond Type",
				"Stone Shape",
				"Diamond Grade",
				"Diamond Sieve Size",
				"Diamond Sieve Size Range",
			)
		]
		variant_attributes = [
			frappe._dict(parent=diamond_code, attribute=attribute, attribute_value=value)
			for attribute, value in (
				("Diamond Type", "Natural"),
				("Stone Shape", "Round"),
				("Diamond Grade", "6B"),
				("Diamond Sieve Size", "+11.5-12"),
			)
		]
		re = frappe.new_doc("Refining Entry")

		def get_all(doctype, filters=None, **kwargs):
			if doctype == "BOM Diamond Detail":
				return [detail]
			if doctype == "Item Variant Attribute":
				if filters.get("parent") == "D":
					return template_attributes
				return variant_attributes
			return []

		with (
			patch.object(re_module.frappe, "get_all", side_effect=get_all),
			patch.object(
				re_module,
				"get_item_codes_by_attributes",
				return_value=[diamond_code],
			) as get_item_codes,
			# CI's test data has no D-NT-RO-6B-+11.5-12; the stock UOM is not what this pins.
			patch.object(re_module.frappe.db, "get_value", return_value="Carat"),
		):
			rows = re._get_missing_bom_component_items("BOM-1", [])

		self.assertEqual(len(rows), 1)
		self.assertEqual(rows[0].item_code, diamond_code)
		self.assertEqual(rows[0].qty, 1.08)
		self.assertEqual(rows[0].stock_qty, 1.08)
		self.assertEqual(rows[0].uom, "Carat")
		get_item_codes.assert_called_once_with(
			{
				"Diamond Type": "Natural",
				"Stone Shape": "Round",
				"Diamond Grade": "6B",
				"Diamond Sieve Size": "+11.5-12",
			},
			"D",
		)

	def test_an_unmatched_bom_component_is_left_out_with_a_warning(self):
		"""Outside the scan (recovery classification of an entry already submitted) a row that
		matches no item must not be guessed into stock, and must not vanish silently either."""
		from jewellery_erpnext.refining.doctype.refining_entry import (
			refining_entry as re_module,
		)

		gem = frappe._dict(
			item="G",
			item_variant=None,
			quantity=0.24,
			gemstone_type="Ruby",
			stone_shape="Round",
			gemstone_size="2.20 MM",
		)
		seen_filters = []

		def get_all(doctype, filters=None, **kwargs):
			if doctype.startswith("BOM "):
				seen_filters.append(filters)
			return [gem] if doctype == "BOM Gemstone Detail" else []

		re = frappe.new_doc("Refining Entry")
		with (
			patch.object(re_module.frappe, "get_all", side_effect=get_all),
			patch.object(re, "_resolve_bom_component_variant", return_value=None),
			patch.object(re_module.frappe, "msgprint") as msgprint,
		):
			rows = re._get_missing_bom_component_items("BOM-1", [])
			re._get_missing_bom_component_items("BOM-1", [])

		self.assertEqual(rows, [])
		msgprint.assert_called_once()
		self.assertIn("BOM-1", msgprint.call_args[0][0])
		self.assertIn("Ruby / Round / 2.20 MM", msgprint.call_args[0][0])
		self.assertTrue(all(f.get("parenttype") == "BOM" for f in seen_filters))

	def _missing_with(self, details, resolved=None, **kwargs):
		"""``_get_missing_bom_component_items`` over ``{detail_table: [rows]}``, resolving each
		row through ``resolved`` (row -> item code or None)."""
		from jewellery_erpnext.refining.doctype.refining_entry import (
			refining_entry as re_module,
		)

		re = frappe.new_doc("Refining Entry")
		with (
			patch.object(
				re_module.frappe,
				"get_all",
				side_effect=lambda doctype, **kw: details.get(doctype, []),
			),
			patch.object(
				re,
				"_resolve_bom_component_variant",
				side_effect=resolved or (lambda detail: None),
			),
			patch.object(re_module.frappe.db, "get_value", return_value="Carat"),
			patch.object(re_module.frappe, "msgprint") as msgprint,
		):
			return re._get_missing_bom_component_items("BOM-1", [], **kwargs), msgprint

	def test_a_stone_with_no_item_stops_the_scan(self):
		"""BOM-BA00122-001-002: a 4.50 MM Ruby no item carries. Received intact into stock,
		it needs an item -- the scan stops and names it rather than leaving it out."""
		ruby = frappe._dict(
			quantity=1.06,
			gemstone_type="Ruby",
			stone_shape="Round",
			gemstone_size="4.50 MM",
		)
		with self.assertRaises(frappe.ValidationError) as caught:
			self._missing_with(
				{"BOM Gemstone Detail": [ruby]}, block_unmatched_stones=True
			)
		self.assertIn("BOM-1", str(caught.exception))
		self.assertIn("Ruby / Round / 4.50 MM", str(caught.exception))

	def test_a_metal_row_with_no_item_only_warns_on_the_scan(self):
		"""Metal is melted, not received back as itself, and the serial's own weights cover
		it, so an unmatched metal row keeps the warning even where stones stop the scan."""
		metal = frappe._dict(
			quantity=23.8,
			metal_type="Gold",
			metal_touch="22KT",
			metal_purity="92.0",
			metal_colour="Yellow",
		)
		emerald = frappe._dict(quantity=0.81, gemstone_type="Emerald")
		rows, msgprint = self._missing_with(
			{"BOM Metal Detail": [metal], "BOM Gemstone Detail": [emerald]},
			resolved=lambda d: "G-EMERALD" if d.gemstone_type else None,
			block_unmatched_stones=True,
		)
		self.assertEqual([(r.item_code, r.qty) for r in rows], [("G-EMERALD", 0.81)])
		msgprint.assert_called_once()
		self.assertIn("Gold / 22KT / 92.0 / Yellow", msgprint.call_args[0][0])

	def _resolve_with(self, detail, template_attributes, items):
		"""``_resolve_bom_component_variant`` against ``items`` ({code: {attribute: value}})."""
		from jewellery_erpnext.refining.doctype.refining_entry import (
			refining_entry as re_module,
		)

		def get_all(doctype, filters=None, **kwargs):
			if filters.get("parent") == detail.item:
				return [frappe._dict(attribute=a) for a in template_attributes]
			return [
				frappe._dict(parent=code, attribute=a, attribute_value=v)
				for code, attrs in items.items()
				for a, v in attrs.items()
			]

		re = frappe.new_doc("Refining Entry")
		with (
			patch.object(re_module.frappe, "get_all", side_effect=get_all),
			patch.object(
				re_module, "get_item_codes_by_attributes", return_value=list(items)
			),
		):
			return re._resolve_bom_component_variant(detail)

	GEM_ATTRIBUTES = ("Gemstone Type", "Stone Shape", "Gemstone Grade", "Gemstone PR")
	EMERALD_ROW = frappe._dict(
		item="G", item_variant=None, gemstone_type="Emerald", stone_shape="Round"
	)

	def test_a_stone_row_without_grade_and_pr_finds_its_one_item(self):
		"""BOM-BA00122-001-002's Emerald leaves Grade and PR blank; its item carries both."""
		item = {
			"Gemstone Type": "Emerald",
			"Stone Shape": "Round",
			"Gemstone Grade": "Real Non-Treated",
			"Gemstone PR": "1500",
		}
		self.assertEqual(
			self._resolve_with(self.EMERALD_ROW, self.GEM_ATTRIBUTES, {"G-ED": item}),
			"G-ED",
		)

	def test_two_items_that_fill_the_blanks_differently_are_a_guess(self):
		items = {
			code: {
				"Gemstone Type": "Emerald",
				"Stone Shape": "Round",
				"Gemstone PR": pr,
			}
			for code, pr in (("G-ED-1500", "1500"), ("G-ED-2500", "2500"))
		}
		self.assertIsNone(
			self._resolve_with(self.EMERALD_ROW, self.GEM_ATTRIBUTES, items)
		)

	def test_an_item_with_exactly_the_rows_attributes_wins(self):
		items = {
			"G-ED": {"Gemstone Type": "Emerald", "Stone Shape": "Round"},
			"G-ED-1500": {
				"Gemstone Type": "Emerald",
				"Stone Shape": "Round",
				"Gemstone PR": "1500",
			},
		}
		self.assertEqual(
			self._resolve_with(self.EMERALD_ROW, self.GEM_ATTRIBUTES, items), "G-ED"
		)

	def test_the_serial_scan_asks_for_stones_to_be_matched(self):
		from jewellery_erpnext.refining.doctype.refining_entry.refining_entry import (
			RefiningEntry,
		)

		with patch.object(
			RefiningEntry, "_get_missing_bom_component_items", return_value=[]
		) as missing:
			self._build(is_external=0)
		self.assertTrue(missing.call_args.kwargs.get("block_unmatched_stones"))

	def test_bom_component_details_cover_all_standard_material_tables(self):
		from jewellery_erpnext.refining.doctype.refining_entry import (
			refining_entry as re_module,
		)

		components = {
			"BOM Metal Detail": [
				frappe._dict(
					item_variant="M-G-22KT-91.75-Y",
					quantity=8.5,
					stock_uom="Gram",
				)
			],
			"BOM Diamond Detail": [
				frappe._dict(
					item_variant="D-NT-RO-6B-+11.5-12",
					quantity=1.08,
					stock_uom="Carat",
				)
			],
			"BOM Gemstone Detail": [
				frappe._dict(
					item_variant="G-RUBY-OVAL",
					quantity=0.6,
					stock_uom="Carat",
				)
			],
			"BOM Finding Detail": [
				frappe._dict(
					item_variant="F-G-22KT-91.75-Y",
					quantity=0.35,
					stock_uom="Gram",
				)
			],
			"BOM Other Detail": [
				frappe._dict(item_code="OTHER-COMP", quantity=0.2)
			],
		}
		re = frappe.new_doc("Refining Entry")

		def stock_uom(doctype, item_code, fieldname):
			return {
				"M-G-22KT-91.75-Y": "Gram",
				"D-NT-RO-6B-+11.5-12": "Carat",
				"G-RUBY-OVAL": "Carat",
				"F-G-22KT-91.75-Y": "Gram",
				"OTHER-COMP": "Nos",
			}.get(item_code)

		with (
			patch.object(
				re_module.frappe,
				"get_all",
				side_effect=lambda doctype, **kwargs: components.get(doctype, []),
			),
			patch.object(re_module.frappe.db, "get_value", side_effect=stock_uom),
		):
			rows = re._get_missing_bom_component_items("BOM-1", [])

		self.assertEqual(
			{row.item_code: (row.qty, row.uom) for row in rows},
			{
				"M-G-22KT-91.75-Y": (8.5, "Gram"),
				"D-NT-RO-6B-+11.5-12": (1.08, "Carat"),
				"G-RUBY-OVAL": (0.6, "Carat"),
				"F-G-22KT-91.75-Y": (0.35, "Gram"),
				"OTHER-COMP": (0.2, "Nos"),
			},
		)

	def _build(
		self,
		is_external=0,
		metal_purity="91.75",
		bom_items=None,
		serials=("SN-1",),
		metal_item="M-G-22KT-91.75-Y",
	):
		from jewellery_erpnext.refining.doctype.refining_entry import (
			refining_entry as re_module,
		)
		from jewellery_erpnext.refining.doctype.refining_entry.refining_entry import (
			RefiningEntry,
		)

		re = frappe.new_doc("Refining Entry")
		re.refining_type = REFINING_TYPE_SERIAL
		re.is_external = is_external
		re.warehouse = "Tagging FG - T"
		for serial in serials:
			re.append(
				"serial_no_details",
				{
					"serial_number": serial,
					"item_code": "FG-DESIGN",
					"metal_purity": metal_purity,
					"metal_weight": 23.848,
					"pcs": 1,
				},
			)
		if bom_items is None:
			bom_items = [
				frappe._dict(
					item_code="FG-DESIGN", qty=1, stock_qty=1, uom="Nos", stock_uom="Nos"
				),
				frappe._dict(
					item_code="ML-G-22KT",
					qty=23.848,
					stock_qty=23.848,
					uom="Gram",
					stock_uom="Gram",
				),
			]
		bom_header = frappe._dict(
			metal_type="Gold", metal_touch="22KT", metal_purity="91.75", metal_colour="Yellow"
		)

		real_get_value = frappe.db.get_value
		real_get_all = frappe.db.get_all

		def _get_value(doctype, *args, **kwargs):
			if doctype == "Serial No":
				return "BOM-SN"
			if doctype == "Item":
				return "Test Group"
			if doctype == "BOM":
				return bom_header
			return real_get_value(doctype, *args, **kwargs)

		def _get_all(doctype, *args, **kwargs):
			if doctype == "BOM Item":
				return bom_items
			return real_get_all(doctype, *args, **kwargs)

		with (
			patch.object(frappe.db, "get_value", side_effect=_get_value),
			patch.object(frappe.db, "get_all", side_effect=_get_all),
			patch.object(RefiningEntry, "get_item_purity", return_value="91.75"),
			patch.object(
				RefiningEntry, "get_serial_purity", return_value="91.75"
			) as serial_purity,
			patch.object(RefiningEntry, "_drop_restricted_material_rows"),
			patch.object(
				RefiningEntry,
				"is_gold_item",
				side_effect=lambda code: code.startswith(("M-", "ML-")),
			),
			patch.object(RefiningEntry, "_is_returned_intact", return_value=False),
			patch.object(re_module, "get_item_from_attribute", return_value=metal_item),
		):
			re.build_material_table()
		return re, serial_purity

	def _material_rows(self, is_external):
		re, _ = self._build(is_external=is_external)
		return [(row.item_code, row.source_type) for row in re.material_items]

	def test_internal_lists_the_design_code_once(self):
		self.assertEqual(
			self._material_rows(is_external=0),
			[("FG-DESIGN", "Serial Number"), ("ML-G-22KT", "BOM Component")],
		)

	def test_external_leaves_the_design_code_out(self):
		self.assertEqual(
			self._material_rows(is_external=1), [("ML-G-22KT", "BOM Component")]
		)

	def test_saved_purity_is_kept_on_rebuild(self):
		"""A draft scanned at 75.4 stays 75.4 even if its BOM now says 91.75: the row's
		pure weight was computed from that purity. Re-scan the serial to refresh it."""
		re, serial_purity = self._build(metal_purity="75.4")
		self.assertEqual(re.material_items[0].purity, "75.4")
		serial_purity.assert_not_called()

	def test_blank_purity_is_read_from_the_serial_bom(self):
		re, serial_purity = self._build(metal_purity=None)
		self.assertEqual(re.material_items[0].purity, "91.75")
		serial_purity.assert_called_once_with("SN-1", "FG-DESIGN", "BOM-SN")

	def test_external_design_only_bom_sends_the_serials_metal(self):
		"""RFN-SRN-26-00002: BOM-BA01328-001-101 is one line, the design code. Externally that
		left no gold row, so submit stopped at "No gold weight to send for external refining"."""
		re, _ = self._build(is_external=1, bom_items=self.DESIGN_ONLY_BOM)
		self.assertEqual(
			[(row.item_code, row.qty, row.source_type) for row in re.material_items],
			[("M-G-22KT-91.75-Y", 23.848, "BOM Component")],
		)

	def test_external_bom_with_its_gold_line_gets_no_second_row(self):
		"""The stand-in is only for a BOM with no gold line, so no weight is counted twice."""
		re, _ = self._build(is_external=1)
		self.assertEqual(
			[(row.item_code, row.qty) for row in re.material_items], [("ML-G-22KT", 23.848)]
		)

	def test_internal_design_only_bom_is_unchanged(self):
		"""Internal already falls back to the serial's own weights for recovery."""
		re, _ = self._build(is_external=0, bom_items=self.DESIGN_ONLY_BOM)
		self.assertEqual(
			[(row.item_code, row.source_type) for row in re.material_items],
			[("FG-DESIGN", "Serial Number")],
		)

	def test_two_serials_of_one_metal_make_one_line(self):
		re, _ = self._build(
			is_external=1, bom_items=self.DESIGN_ONLY_BOM, serials=("SN-1", "SN-2")
		)
		self.assertEqual(
			[(row.item_code, flt(row.qty, 3)) for row in re.material_items],
			[("M-G-22KT-91.75-Y", 47.696)],
		)

	def test_no_metal_item_for_the_header_adds_nothing(self):
		re, _ = self._build(is_external=1, bom_items=self.DESIGN_ONLY_BOM, metal_item=None)
		self.assertEqual(list(re.material_items), [])


class TestExternalReceiveValuation(IntegrationTestCase):
	"""MAT-STE-63010 / MAT-STE-63014: the receipt from the refiner took its rows in at rate 0.

	The rows carried allow_zero_valuation_rate, which ERPNext 16.36+ applies as "zero the rate
	once the row holds one", so the rate costed from the consumed piece was wiped on the next
	costing pass: a 464,888.31 piece went out and 21 g of gold came in at 0. A returned diamond
	now comes back at its own rate and the gold takes the rest. The entry is built by
	receive_from_supplier itself (stopped at insert) and costed by ERPNext's set_basic_rate as
	often as validate and submit run it. DB-free apart from metadata.
	"""

	@classmethod
	def setUpClass(cls):
		return

	PIECE_VALUE = 464888.31

	STONE_QTY = 2.24

	def _receipt(self, stone_rate=0.0):
		from jewellery_erpnext.refining.doctype.refining_entry import (
			refining_entry as re_module,
		)
		from jewellery_erpnext.refining.doctype.refining_entry.refining_entry import (
			RefiningEntry,
		)

		re = frappe.new_doc("Refining Entry")
		re.refining_type = REFINING_TYPE_SERIAL
		re.is_external = 1
		re.docstatus = 1
		re.supplier_warehouse = "Refiner WIP - T"
		re.refined_metal_item = "M-G-24KT-99.9-Y"
		re.append(
			"material_items",
			{
				"item_code": "D-STONE",
				"qty": self.STONE_QTY,
				"uom": "Carat",
				"source_type": "BOM Component",
			},
		)
		piece = frappe._dict(item_code="FG-DESIGN", qty=1, uom="Nos", serial_no="SN-1")
		captured = {}
		real_new_doc = frappe.new_doc

		def new_doc(doctype, *args, **kwargs):
			doc = real_new_doc(doctype, *args, **kwargs)
			if doctype == "Stock Entry":
				captured["se"] = doc
			return doc

		class _Built(Exception):
			pass

		with (
			patch.object(re_module.frappe, "new_doc", side_effect=new_doc),
			patch.object(
				RefiningEntry,
				"_get_source_dept_rm_warehouse",
				return_value="Central RM - T",
			),
			patch.object(RefiningEntry, "_serial_movement_rows", return_value=[piece]),
			patch.object(RefiningEntry, "_stamp_batch_ownership"),
			patch.object(
				RefiningEntry, "_recovered_output_customer", return_value=None
			),
			patch.object(RefiningEntry, "_receive_target_batch", return_value=None),
			patch.object(
				RefiningEntry, "_returned_stone_rate", return_value=stone_rate
			),
			patch.object(
				RefiningEntry,
				"_is_returned_intact",
				side_effect=lambda code: code == "D-STONE",
			),
			patch.object(RefiningEntry, "_assert_no_loss_output"),
			patch.object(RefiningEntry, "set_dust_receipt_difference_account"),
			# The naming-counter pre-lock before the receipt's insert
			# (tests/test_multi_counter_prelock.py) would otherwise build its stubs from the
			# patched new_doc and lock tabSeries.
			patch(
				"jewellery_erpnext.jewellery_erpnext.lock_order.preallocate_series_for_docs"
			),
			patch("jewellery_erpnext.jewellery_erpnext.lock_order.series_stubs"),
			patch("frappe.model.document.Document.insert", side_effect=_Built),
		):
			with self.assertRaises(_Built):
				re.receive_from_supplier(recovery_weight=21.0)

		se = captured["se"]
		for row in se.items:
			row.conversion_factor = 1
			row.transfer_qty = row.qty
		return se, {row.item_code: row for row in se.items}

	def test_refined_metal_is_not_flagged_zero_valuation(self):
		_se, rows = self._receipt()
		self.assertEqual(rows["M-G-24KT-99.9-Y"].is_finished_item, 1)
		self.assertFalse(rows["M-G-24KT-99.9-Y"].allow_zero_valuation_rate)

	def _cost(self, se, passes):
		with patch.object(
			se, "set_rate_for_outgoing_items", return_value=self.PIECE_VALUE
		):
			for _ in range(passes):
				se.set_basic_rate(
					reset_outgoing_rate=False, raise_error_if_no_rate=False
				)

	def test_a_returned_stone_keeps_its_rate_and_the_metal_takes_the_rest(self):
		"""MAT-STE-63014 took D-NT-RO-6B-+11.5-12 back at 0; its purchase rate is 46,415."""
		for passes in (1, 2, 3):
			se, rows = self._receipt(stone_rate=46415)
			self._cost(se, passes)
			self.assertEqual(flt(rows["D-STONE"].basic_rate), 46415, msg=passes)
			self.assertAlmostEqual(
				flt(rows["M-G-24KT-99.9-Y"].basic_rate),
				(self.PIECE_VALUE - self.STONE_QTY * 46415) / 21.0,
				places=2,
				msg=passes,
			)

	def test_a_stone_with_no_known_rate_comes_in_at_zero(self):
		for passes in (1, 2, 3):
			se, rows = self._receipt(stone_rate=0)
			self._cost(se, passes)
			self.assertEqual(flt(rows["D-STONE"].basic_rate), 0, msg=passes)
			self.assertTrue(rows["D-STONE"].allow_zero_valuation_rate)
			self.assertAlmostEqual(
				flt(rows["M-G-24KT-99.9-Y"].basic_rate),
				self.PIECE_VALUE / 21.0,
				places=2,
				msg=passes,
			)

	def _stone_rate(self, batch_rate=0, last_purchase_rate=0, latest_batch_rate=None):
		from jewellery_erpnext.refining.doctype.refining_entry import (
			refining_entry as re_module,
		)

		real_get_value, real_get_all = frappe.db.get_value, frappe.get_all

		# Pass every other read through: on a fresh site get_meta("Batch") reads the DB itself.
		def get_value(doctype, *args, **kwargs):
			if doctype == "Batch":
				return batch_rate
			if doctype == "Item":
				return last_purchase_rate
			return real_get_value(doctype, *args, **kwargs)

		def get_all(doctype, *args, **kwargs):
			if doctype == "Batch":
				return (
					[frappe._dict(custom_metal_rate=latest_batch_rate)]
					if latest_batch_rate
					else []
				)
			return real_get_all(doctype, *args, **kwargs)

		re = frappe.new_doc("Refining Entry")
		with (
			patch.object(re_module.frappe.db, "get_value", side_effect=get_value),
			patch.object(re_module.frappe, "get_all", side_effect=get_all),
			patch.object(
				re_module.frappe,
				"get_meta",
				return_value=frappe._dict(has_field=lambda f: True),
			),
		):
			return re._returned_stone_rate("D-STONE", "BATCH-1")

	def test_stone_rate_prefers_the_batch_it_returns_into(self):
		self.assertEqual(self._stone_rate(46550, 46415, 41607), 46550)

	def test_stone_rate_falls_back_to_the_last_purchase_rate(self):
		"""The batch MAT-STE-63008 minted at 0 (KG2F102-DNTROX6K05L00-1C3N1)."""
		self.assertEqual(self._stone_rate(0, 46415, 41607), 46415)

	def test_stone_rate_falls_back_to_the_newest_batch_rate(self):
		self.assertEqual(self._stone_rate(0, 0, 41607), 41607)

	def test_stone_rate_is_zero_when_nothing_is_known(self):
		self.assertEqual(self._stone_rate(0, 0, None), 0)


class TestRefineryFlow(IntegrationTestCase):
	"""Auto-fetched refining fields, the department Refinery Flow, the one consolidated batch
	per item sent for refining, and the draft hand-back of the refined material to Central."""

	@classmethod
	def setUpClass(cls):
		return

	def _set_department(self, **values):
		"""Set Department fields on Waxing - T for this test only."""
		before = frappe.db.get_value(
			"Department", "Waxing - T", list(values), as_dict=True
		)
		frappe.db.set_value("Department", "Waxing - T", values)
		self.addCleanup(frappe.db.set_value, "Department", "Waxing - T", before)

	def _scrap_entry(self):
		"""An external Scrap entry: everything this class covers is external refining's."""
		re = frappe.new_doc("Refining Entry")
		re.refining_type = REFINING_TYPE_SCRAP
		re.is_external = 1
		re.supplier = "Test_Supplier"
		re.company = "Test_Company"
		re.department = "Waxing - T"
		re.refining_department = "Refinery - T"
		re.manufacturer = "Shubh"
		re.physical_quantity = PLACEHOLDER_PHYSICAL_QTY
		return re

	def test_external_only_company_ticks_external_refining(self):
		re = frappe.new_doc("Refining Entry")
		re.company = "KG GK Jewellers Private Limited"
		re.set_external_from_company()
		self.assertEqual(re.is_external, 1)

		other = frappe.new_doc("Refining Entry")
		other.company = "Test_Company"
		other.set_external_from_company()
		self.assertFalse(other.is_external)

	def test_source_warehouse_follows_the_refining_type(self):
		expected = {
			REFINING_TYPE_SCRAP: "Waxing Scrap - T",
			REFINING_TYPE_SERIAL: "Waxing RM - T",
			REFINING_TYPE_UNUSED: "Waxing RM - T",
			REFINING_TYPE_WORK_ORDER: "Waxing WO - T",
		}
		for refining_type, warehouse in expected.items():
			defaults = resolve_refining_defaults(
				department="Waxing - T", refining_type=refining_type
			)
			self.assertEqual(defaults["warehouse"], warehouse, refining_type)

	def test_refinery_department_is_the_companys_refinery(self):
		re = frappe.new_doc("Refining Entry")
		re.is_external = 1
		re.refining_type = REFINING_TYPE_UNUSED
		re.company = "Test_Company"
		re.department = "Waxing - T"
		re.set_refining_defaults()
		self.assertEqual(re.refining_department, "Refinery - T")
		self.assertEqual(re.warehouse, "Waxing RM - T")

	def test_a_warehouse_of_another_department_is_refused(self):
		re = frappe.new_doc("Refining Entry")
		re.is_external = 1
		re.refining_type = REFINING_TYPE_SERIAL
		re.company = "Test_Company"
		re.department = "Waxing - T"
		re.warehouse = "Tagging FG - T"
		self.assertRaises(frappe.ValidationError, re.set_refining_defaults)

	def test_refinery_flow_sends_all_the_scrap(self):
		loss_entry()
		self._set_department(custom_enable_refinery_flow=1)
		re = self._scrap_entry()
		re.multiple_operation = 1
		re.save()

		self.assertTrue(re.refinery_flow)
		self.assertFalse(re.multiple_operation)
		self.assertTrue(re.material_items)
		# The whole Scrap warehouse was fetched, so it passes...
		re.validate_refinery_flow()
		# ...and anything short of it is refused.
		re.material_items[0].qty = flt(re.material_items[0].qty) - 0.5
		self.assertRaises(frappe.ValidationError, re.validate_refinery_flow)

	def test_scrap_is_consolidated_into_one_batch_per_item_at_the_weighted_rate(self):
		from erpnext.stock.doctype.batch.batch import get_batch_qty

		loss_entry()
		loss_entry()
		re = self._scrap_entry()
		re.save()
		re.physical_quantity = re.system_quantity
		re.save()

		# Distinct Batch Rates on every scrap batch about to be sent.
		for i, item_code in enumerate(
			sorted({row.item_code for row in re.material_items})
		):
			for j, row in enumerate(
				get_batch_qty(warehouse="Waxing Scrap - T", item_code=item_code) or []
			):
				frappe.db.set_value(
					"Batch", row.batch_no, "custom_metal_rate", 1000 + 100 * i + 250 * j
				)

		apply_workflow(re, "Send for Verification")
		apply_workflow(re, "Submit")
		re.reload()

		rows = [r for r in re.batch_tracking if r.tracking_type == "Consolidation"]
		self.assertTrue(rows)
		self.assertEqual(
			len({r.source_batch for r in rows}), len(rows), "a source batch twice"
		)
		for output_batch in {r.output_batch for r in rows}:
			sources = [r for r in rows if r.output_batch == output_batch]
			self.assertEqual(len({r.source_item for r in sources}), 1)
			total = sum(flt(r.source_qty) for r in sources)
			expected_rate = (
				sum(
					flt(
						frappe.db.get_value(
							"Batch", r.source_batch, "custom_metal_rate"
						)
					)
					* flt(r.source_qty)
					for r in sources
				)
				/ total
			)
			batch = frappe.db.get_value(
				"Batch",
				output_batch,
				["custom_metal_rate", "custom_refining_entry"],
				as_dict=True,
			)
			self.assertAlmostEqual(
				flt(batch.custom_metal_rate), expected_rate, places=2
			)
			self.assertEqual(batch.custom_refining_entry, re.name)
			self.assertEqual(
				flt(
					get_batch_qty(
						batch_no=output_batch,
						warehouse=re.supplier_warehouse,
						item_code=sources[0].source_item,
					),
					3,
				),
				flt(total, 3),
			)
			repack = frappe.get_doc("Stock Entry", sources[0].stock_entry_out)
			self.assertEqual(repack.stock_entry_type, "Repack")
			self.assertEqual(repack.docstatus, 1)

	def test_external_receipt_draws_the_consolidated_batch_and_books_its_loss(self):
		re = TestRefiningEntry._external_unused_material_entry(self)
		outputs = {
			r.output_batch
			for r in re.batch_tracking
			if r.tracking_type == "Consolidation"
		}
		self.assertTrue(outputs)

		re.receive_from_supplier(recovery_weight=3.6)
		re.reload()
		repack = frappe.get_doc("Stock Entry", re.repack_se)
		consumed = {
			row.batch_no
			for row in repack.items
			if row.s_warehouse and row.item_code == "ML-G-18KT-75.4-P"
		}
		self.assertTrue(outputs <= consumed)

		self.assertGreater(flt(re.refining_loss), 0)
		booked = sum(
			flt(frappe.db.get_value("Batch", batch, "custom_refining_loss"))
			for batch in outputs
		)
		# Exactly, at the stored precision: shares are split so they add up to the parent.
		self.assertEqual(flt(booked, 3), flt(re.refining_loss, 3))

	def test_hand_back_draft_follows_central(self):
		re = TestRefiningEntry._external_unused_material_entry(self)
		re.receive_from_supplier(recovery_weight=3.6)
		re.reload()
		first = re.transfer_se

		# Central rejects the draft by deleting it: the entry lets go and can make another.
		# (Deleting the newest entry reverts the naming series, so the new draft may reuse
		# the deleted one's name.)
		frappe.delete_doc("Stock Entry", first)
		self.assertFalse(frappe.db.get_value("Refining Entry", re.name, "transfer_se"))
		re.reload()
		second = re.create_central_transfer()
		self.assertEqual(
			frappe.db.get_value("Refining Entry", re.name, "transfer_se"), second
		)

		draft = frappe.get_doc("Stock Entry", second)
		draft.submit()
		self.assertEqual(
			frappe.db.get_value("Refining Entry", re.name, "status"), "Transferred"
		)
		# Central can cancel its receipt even though the submitted entry links it; the entry
		# goes back to Completed, free to hand back again.
		draft.cancel()
		self.assertEqual(
			frappe.db.get_value(
				"Refining Entry", re.name, ["status", "transfer_se"], as_dict=True
			),
			{"status": "Completed", "transfer_se": None},
		)

	def test_one_items_excess_cannot_stand_in_for_another(self):
		"""Review GK-JPR1586-ALL-SCRAP-GRAIN-001: the all-scrap check is per item. Moving one
		item's quantity onto another keeps the entry total equal to the warehouse total but
		leaves the first item behind, so it is refused."""
		loss_entry()
		self._set_department(custom_enable_refinery_flow=1)
		re = self._scrap_entry()
		re.save()
		rows = {row.item_code: row for row in re.material_items}
		self.assertIn("ML-G-18KT-75.4-P", rows)
		self.assertIn("ML-G-22KT-91.9-Y", rows)

		# The whole warehouse, plus an item it does not hold (a physical opening) and a row
		# from another warehouse: neither is part of the requirement, so it still passes.
		re.append(
			"material_items",
			{"item_code": "Cap", "qty": 1.0, "source_type": "Scrap"},
		)
		re.append(
			"material_items",
			{
				"item_code": "ML-G-22KT-91.9-Y",
				"qty": 1.0,
				"source_type": "Scrap",
				"warehouse": "Waxing RM - T",
			},
		)
		re.validate_refinery_flow()

		# Same total, item by item wrong: 22KT's quantity moved onto the 18KT row.
		moved = flt(rows["ML-G-22KT-91.9-Y"].qty)
		rows["ML-G-18KT-75.4-P"].qty = flt(rows["ML-G-18KT-75.4-P"].qty) + moved
		rows["ML-G-22KT-91.9-Y"].qty = 0
		with self.assertRaisesRegex(frappe.ValidationError, "ML-G-22KT-91.9-Y"):
			re.validate_refinery_flow()

	def test_internal_refining_keeps_its_old_behaviour(self):
		"""The Refinery Flow, consolidation and the fetched defaults are external refining's.
		An internal Scrap entry from a Refinery Flow department keeps its filters, may send part
		of the scrap, and its Source Warehouse is not re-fetched."""
		loss_entry()
		self._set_department(custom_enable_refinery_flow=1)
		re = self._scrap_entry()
		re.is_external = 0
		re.supplier = None
		re.date_from = today()
		re.date_to = today()
		re.save()

		self.assertFalse(re.is_external)
		self.assertEqual(str(re.date_from), today())  # the flow would have cleared it
		self.assertTrue(re.material_items)
		re.material_items[0].qty = flt(re.material_items[0].qty) - 0.5
		re.validate_refinery_flow()  # no all-scrap rule for internal refining
		self.assertEqual(re.warehouse, "Waxing Scrap - T")

	def test_split_rounded_adds_up_to_its_total(self):
		"""Review GK-JPR1586-LOSS-ROUNDING-002: 0.002 split three ways is not 3 x 0.001."""
		self.assertEqual(
			split_rounded(0.002, {"a": 1, "b": 1, "c": 1}),
			{"a": 0.001, "b": 0.001, "c": 0.0},
		)
		shares = split_rounded(0.17, {"a": 0.628, "b": 7.75, "c": 29.068, "d": 42.639})
		self.assertEqual(flt(sum(shares.values()), 3), 0.17)
		self.assertTrue(all(v >= 0 for v in shares.values()))
		self.assertEqual(split_rounded(0, {"a": 1}), {"a": 0.0})
		self.assertEqual(split_rounded(1.0, {"a": 0, "b": 0}), {"a": 0.0, "b": 0.0})

	def test_stored_loss_shares_add_up_at_both_levels(self):
		"""0.002 g over three equal consolidated batches, each of three equal sources: the
		batch shares add up to 0.002 and each batch's source shares to that batch's share."""
		from jewellery_erpnext.refining.doctype.refining_entry import (
			refining_entry as re_module,
		)

		re = frappe.new_doc("Refining Entry")
		re.refining_type = REFINING_TYPE_SCRAP
		re.refining_loss = 0.002
		re.append(
			"material_items",
			{"item_code": "ML-G-18KT-75.4-P", "qty": 9.0, "purity": "75.4"},
		)
		re.append(
			"gold_recovery_details",
			{"purity_percentage": 75.4, "loss_weight": 0.002},
		)
		for batch in ("CB-1", "CB-2", "CB-3"):
			for i in range(3):
				re.append(
					"batch_tracking",
					{
						"name": f"{batch}-{i}",
						"tracking_type": "Consolidation",
						"source_batch": f"{batch}-SRC-{i}",
						"source_qty": 1.0,
						"output_batch": batch,
						"output_item": "ML-G-18KT-75.4-P",
						"output_qty": 3.0,
					},
				)

		batch_loss = {}
		row_loss = {}
		real_get_value = frappe.db.get_value

		def get_value(doctype, *args, **kwargs):
			if doctype == "Attribute Value":
				return 75.4
			return real_get_value(doctype, *args, **kwargs)

		def set_value(doctype, name, field, value, *args, **kwargs):
			self.assertEqual((doctype, field), ("Batch", "custom_refining_loss"))
			batch_loss[name] = value

		def db_set(row, field, value, *args, **kwargs):
			row_loss[row.name] = (row.output_batch, value)

		with (
			patch.object(re_module.frappe.db, "get_value", side_effect=get_value),
			patch.object(re_module.frappe.db, "set_value", side_effect=set_value),
			patch(
				"frappe.model.document.Document.db_set",
				autospec=True,
				side_effect=db_set,
			),
		):
			re._record_loss_on_consolidated_batches()

		self.assertEqual(flt(sum(batch_loss.values()), 3), 0.002)
		for batch, loss in batch_loss.items():
			sources = [v for b, v in row_loss.values() if b == batch]
			self.assertEqual(len(sources), 3)
			self.assertEqual(flt(sum(sources), 3), flt(loss, 3))
			self.assertTrue(all(v >= 0 for v in sources))


class TestMwoMaterialStockValidation(IntegrationTestCase):
	"""Submit stops with one clear message when Work Order material has moved away from
	the warehouses in Material Items (RFN-MWO-26-00008: the EOD sync moved it to Central
	WO after the draft was saved). DB-free: Bin and batch lookups are patched."""

	@classmethod
	def setUpClass(cls):
		return

	def _entry(self, **extra):
		entry = frappe.new_doc("Refining Entry")
		entry.refining_type = REFINING_TYPE_WORK_ORDER
		entry.warehouse = "Central WO - T"
		for warehouse, batch_no, qty in (
			("Final Polish WIP - T", "BATCH-A", 8.888),
			("Central WO - T", "BATCH-B", 5.772),
		):
			entry.append(
				"material_items",
				{
					"item_code": "M-G-22KT-91.75-Y",
					"batch_no": batch_no,
					"warehouse": warehouse,
					"qty": qty,
					"source_type": "MWO",
				},
			)
		entry.update(extra)
		return entry

	def _validate(self, entry, bins):
		def bin_qty(doctype, filters, field, *args, **kwargs):
			return bins.get((filters["item_code"], filters["warehouse"]), 0.0)

		batch_rows = [frappe._dict(warehouse="Central WO - T", qty=8.888)]
		with (
			patch.object(frappe.db, "get_value", side_effect=bin_qty),
			patch(
				"erpnext.stock.doctype.batch.batch.get_batch_qty", return_value=batch_rows
			),
		):
			entry.validate_mwo_material_stock()

	def test_moved_material_is_reported_with_its_new_warehouse(self):
		bins = {("M-G-22KT-91.75-Y", "Central WO - T"): 20.0}

		with self.assertRaises(frappe.ValidationError) as ctx:
			self._validate(self._entry(), bins)

		message = str(ctx.exception)
		self.assertIn("Final Polish WIP - T", message)
		self.assertIn("BATCH-A: Central WO - T (8.888)", message)

	def test_stock_in_place_passes(self):
		bins = {
			("M-G-22KT-91.75-Y", "Final Polish WIP - T"): 8.888,
			("M-G-22KT-91.75-Y", "Central WO - T"): 5.772,
		}
		self._validate(self._entry(), bins)

	def test_processing_duplicate_is_skipped(self):
		self._validate(self._entry(parent_refining_entry="RFN-MWO-1"), {})


class TestBulkBatchOwnershipLookups(UnitTestCase):
	"""The bulk ownership helpers used on submit must answer exactly what the per-batch
	methods they replaced would, batch for batch: a refining transfer filters thousands of
	batches, so it reads them in one query instead of one or two per batch."""

	BATCHES = {
		"B-OWN": ("Regular Stock", None),
		"B-CG": ("Customer Goods", "C-OK"),
		"B-CS": ("Customer Stock", "C-BLOCK"),
		"B-REG-CUST": ("Regular Stock", "C-OK"),
		"B-NOINV-BLOCK": (None, "C-BLOCK"),
	}
	CUSTOMERS = {"C-OK": 0, "C-BLOCK": 1}

	def _fakes(self):
		batches, customers = self.BATCHES, self.CUSTOMERS

		def get_value(doctype, name=None, fieldname=None, *args, **kwargs):
			if doctype == "Batch":
				if name not in batches:
					return None
				inv, cust = batches[name]
				if fieldname == "custom_customer":
					return cust
				return (inv, cust)
			if doctype == "Customer":
				return customers.get(name)
			raise AssertionError(f"unexpected get_value({doctype})")

		def bulk_map(doctype, names, fields):
			names = {n for n in names if n}
			if doctype == "Batch":
				return {
					n: frappe._dict(
						name=n,
						custom_inventory_type=batches[n][0],
						custom_customer=batches[n][1],
					)
					for n in names
					if n in batches
				}
			if doctype == "Customer":
				return {
					n: frappe._dict(name=n, custom_block_refining=customers[n])
					for n in names
					if n in customers
				}
			raise AssertionError(f"unexpected bulk_map({doctype})")

		return get_value, bulk_map

	def test_bulk_helpers_match_per_batch_methods(self):
		from jewellery_erpnext.refining.doctype.refining_entry import (
			refining_entry as re_module,
		)

		get_value, bulk_map = self._fakes()
		re = frappe.new_doc("Refining Entry")
		batch_nos = [*self.BATCHES, "B-MISSING", None]
		with (
			patch.object(re_module.frappe.db, "get_value", side_effect=get_value),
			patch.object(re_module, "bulk_map", side_effect=bulk_map),
		):
			per_batch_blocked = {
				b for b in batch_nos if re._is_blocked_customer_batch(b)
			}
			per_batch_owners = {
				b: re._batch_customer_owner(b)[1]
				for b in batch_nos
				if re._batch_is_customer_owned(b)
			}
			self.assertEqual(re._blocked_customer_batches(batch_nos), per_batch_blocked)
			self.assertEqual(re._customer_owners(batch_nos), per_batch_owners)

		self.assertEqual(per_batch_blocked, {"B-CS", "B-NOINV-BLOCK"})
		self.assertEqual(per_batch_owners, {"B-CG": "C-OK", "B-CS": "C-BLOCK"})


class TestWorkOrderMaterialOwnedGuard(IntegrationTestCase):
	"""RFN-MWO-26-00008: a Work Order batch row must be the scanned MWOs' own stock.

	The material table groups rows across MWOs and resolved its source warehouse from
	GROSS batch stock, so the 5.014 ct row at Central WO was really four MWOs' demand while
	-03's 1.071 ct still sat in Hammer WIP WH 28 (its EOD transfer was held).
	"""

	ITEM = "D-NT-RO-6B-+7-7.5"
	BATCH = "KG2F093-DNTROX6G00G05-216XA"
	CENTRAL = "Central WO - KGJPL"
	HAMMER = "Hammer WIP WH 28 - KGJPL"
	MWO = "MWO-KGJPL-MU02087-002-4-91.75-Y-0{0}"

	@classmethod
	def setUpClass(cls):
		pass

	def _entry(self, rows, refining_type="Work Order Refining"):
		re = frappe.new_doc("Refining Entry")
		re.refining_type = refining_type
		re.warehouse = self.CENTRAL
		for n in (3, 4, 5, 6):
			re.append("mwo_details", {"manufacturing_work_order": self.MWO.format(n)})
		for row in rows:
			re.append(
				"material_items",
				{
					"item_code": self.ITEM,
					"batch_no": self.BATCH,
					"source_type": "MWO",
					**row,
				},
			)
		return re

	def _check(self, re, owned, physical, unsynced=None):
		module = type(re).__module__
		with patch.object(
			type(re), "_owned_batch_reservations", return_value=owned
		), patch(
			f"{module}._unsynced_mop_log_counts", return_value=unsynced or {}
		), patch(
			"erpnext.stock.doctype.batch.batch.get_batch_qty",
			side_effect=lambda batch_no, warehouse, item_code, **kw: physical.get(
				warehouse, 0.0
			),
		):
			re._validate_work_order_material_owned()

	def _incident_owned(self, minus_03_at=None):
		owned = {
			self.CENTRAL: {
				self.MWO.format(4): 1.298,
				self.MWO.format(5): 1.311,
				self.MWO.format(6): 1.334,
			}
		}
		owned.setdefault(minus_03_at or self.CENTRAL, {})[self.MWO.format(3)] = 1.071
		return {(self.ITEM, self.BATCH): owned}

	def test_incident_row_is_refused_naming_the_pending_mwo(self):
		re = self._entry([{"qty": 5.014, "warehouse": self.CENTRAL}])
		with self.assertRaises(frappe.ValidationError) as ctx:
			self._check(
				re, self._incident_owned(minus_03_at=self.HAMMER), {self.CENTRAL: 3.943}
			)
		msg = str(ctx.exception)
		for part in ("5.014", "3.943", self.MWO.format(3), self.HAMMER, "EOD"):
			self.assertIn(part, msg)

	def test_pending_share_points_at_eod(self):
		re = self._entry([{"qty": 5.014, "warehouse": self.CENTRAL}])
		with self.assertRaises(frappe.ValidationError) as ctx:
			self._check(
				re,
				self._incident_owned(minus_03_at=self.HAMMER),
				{self.CENTRAL: 3.943},
				unsynced={self.MWO.format(3): 4},
			)
		self.assertIn("EOD pending: 4 unsynced MOP Logs", str(ctx.exception))

	def test_share_skipped_by_an_earlier_eod_is_not_sent_to_eod(self):
		# Logs all synced: a selective EOD finds nothing to move, so the message must say
		# the transfer needs a repair instead of "run EOD".
		re = self._entry([{"qty": 5.014, "warehouse": self.CENTRAL}])
		with self.assertRaises(frappe.ValidationError) as ctx:
			self._check(
				re, self._incident_owned(minus_03_at=self.HAMMER), {self.CENTRAL: 3.943}
			)
		msg = str(ctx.exception)
		self.assertIn("MOP Logs all synced: an earlier EOD skipped this transfer", msg)
		self.assertNotIn("EOD pending:", msg)

	def test_sub_precision_residue_is_not_a_shortfall(self):
		re = self._entry([{"qty": 5.0144, "warehouse": self.CENTRAL}])
		self._check(re, self._incident_owned(), {self.CENTRAL: 5.014})

	def test_after_eod_the_same_row_passes(self):
		re = self._entry([{"qty": 5.014, "warehouse": self.CENTRAL}])
		self._check(re, self._incident_owned(), {self.CENTRAL: 5.014})

	def test_stale_warehouse_after_eod_asks_for_a_refetch(self):
		re = self._entry([{"qty": 1.071, "warehouse": self.HAMMER}])
		with self.assertRaises(frappe.ValidationError) as ctx:
			self._check(re, self._incident_owned(), {self.CENTRAL: 5.014})
		self.assertIn("re-fetch", str(ctx.exception))

	def test_rows_sharing_a_batch_are_checked_as_one_total(self):
		re = self._entry(
			[
				{"qty": 3.0, "warehouse": self.CENTRAL},
				{"qty": 2.014, "warehouse": self.CENTRAL},
			]
		)
		with self.assertRaises(frappe.ValidationError) as ctx:
			self._check(
				re, self._incident_owned(minus_03_at=self.HAMMER), {self.CENTRAL: 9.0}
			)
		self.assertIn("Row 1, 2", str(ctx.exception))

	def test_physical_stock_caps_the_reservation(self):
		re = self._entry([{"qty": 5.014, "warehouse": self.CENTRAL}])
		with self.assertRaises(frappe.ValidationError):
			self._check(re, self._incident_owned(), {self.CENTRAL: 4.382 - 0.439})

	def test_batch_no_scanned_mwo_reserves_is_left_to_existing_checks(self):
		re = self._entry([{"qty": 5.014, "warehouse": self.CENTRAL}])
		self._check(re, {}, {})

	def test_other_refining_types_are_untouched(self):
		re = self._entry([{"qty": 5.014, "warehouse": self.CENTRAL}], "Scrap Refining")
		with patch.object(type(re), "_owned_batch_reservations") as owned:
			re._validate_work_order_material_owned()
		owned.assert_not_called()

	def test_refused_before_any_reservation_is_released(self):
		re = self._entry([{"qty": 5.014, "warehouse": self.CENTRAL}])
		with patch.object(
			type(re),
			"_owned_batch_reservations",
			return_value=self._incident_owned(self.HAMMER),
		), patch(
			"erpnext.stock.doctype.batch.batch.get_batch_qty", return_value=3.943
		), patch(
			f"{type(re).__module__}._unsynced_mop_log_counts", return_value={}
		), patch.object(
			type(re), "_cancel_source_mwo_sres", autospec=True
		) as cancel, patch("frappe.new_doc", wraps=frappe.new_doc) as new_doc:
			self.assertRaises(frappe.ValidationError, re.create_material_transfer_se)
		cancel.assert_not_called()
		self.assertNotIn("Stock Entry", [c.args[0] for c in new_doc.call_args_list])

	def test_owned_reservations_cap_by_child_and_header(self):
		re = self._entry([])
		sres = [
			(
				self.MWO.format(3),
				frappe._dict(
					name="S1",
					item_code=self.ITEM,
					warehouse=self.HAMMER,
					has_batch_no=1,
					reservation_based_on="Serial and Batch",
				),
			),
			(
				self.MWO.format(4),
				frappe._dict(
					name="S2",
					item_code=self.ITEM,
					warehouse=self.CENTRAL,
					has_batch_no=1,
					reservation_based_on="Serial and Batch",
				),
			),
			(
				self.MWO.format(5),
				frappe._dict(
					name="S3",
					item_code=self.ITEM,
					warehouse=self.CENTRAL,
					has_batch_no=1,
					reservation_based_on="Qty",
				),
			),
		]

		def fake_get_all(doctype, **kwargs):
			if doctype == "Stock Reservation Entry":
				return [
					frappe._dict(name="S1", reserved_qty=1.071, delivered_qty=0),
					frappe._dict(name="S2", reserved_qty=1.298, delivered_qty=0.298),
				]
			return [
				frappe._dict(
					parent="S1", batch_no=self.BATCH, qty=1.071, delivered_qty=0
				),
				frappe._dict(
					parent="S2", batch_no=self.BATCH, qty=1.298, delivered_qty=0
				),
			]

		module = type(re).__module__
		with patch.object(type(re), "_source_mwo_sre_rows", return_value=sres), patch(
			f"{module}.frappe.get_all", side_effect=fake_get_all
		):
			owned = re._owned_batch_reservations({(self.ITEM, self.BATCH)})
		self.assertEqual(
			owned,
			{
				(self.ITEM, self.BATCH): {
					self.HAMMER: {self.MWO.format(3): 1.071},
					self.CENTRAL: {self.MWO.format(4): 1.0},
				}
			},
		)


class TestTransferBundling(IntegrationTestCase):
	"""A refining transfer moves one row per lane (item, warehouses, UOM, owner) with a
	bundle of the lane's batches, instead of one row per batch (RFN-SCP-26-00024: 5,917
	rows, 12-14 minutes to submit). DB-free: the bundle builder and the reads are patched."""

	MODULE = "jewellery_erpnext.refining.doctype.refining_entry.refining_entry"

	@classmethod
	def setUpClass(cls):
		return

	def _row(self, batch_no, qty, item_code="ML-TEST", customer=None, **extra):
		return {
			"item_code": item_code,
			"qty": qty,
			"uom": "Gram",
			"s_warehouse": "Scrap - T",
			"t_warehouse": "Refinery - T",
			"batch_no": batch_no,
			"use_serial_batch_fields": 1,
			"inventory_type": "Customer Goods" if customer else "Regular Stock",
			"customer": customer,
			**extra,
		}

	def _fold(self, rows, stock_uom="Gram"):
		from jewellery_erpnext.refining.doctype.refining_entry.refining_entry import (
			bundle_batch_rows,
		)

		se = frappe.new_doc("Stock Entry")
		se.company = "Test_Company"
		for row in rows:
			se.append("items", row)
		built = []

		class FakeCreation:
			def __init__(self, args):
				self.args = args

			def make_serial_and_batch_bundle(self, batch_nos=None):
				built.append((self.args, dict(batch_nos)))
				return frappe._dict(name=f"SABB-{len(built)}")

		with patch(
			f"{self.MODULE}.bulk_map",
			side_effect=lambda doctype, names, fields: {
				n: frappe._dict(stock_uom=stock_uom) for n in names
			},
		), patch("erpnext.stock.serial_batch_bundle.SerialBatchCreation", FakeCreation):
			folded = bundle_batch_rows(se)
		return se, built, folded

	def test_folds_each_lane_into_one_bundled_row(self):
		se, built, folded = self._fold(
			[
				self._row("B1", 0.5),
				self._row("B2", 0.25),
				self._row("B1", 0.1),
				self._row("C1-B3", 1.0, customer="CUST-1"),
				self._row("C1-B4", 2.0, customer="CUST-1"),
			]
		)
		self.assertEqual(folded, 5)
		self.assertEqual(
			[
				(r.batch_no, r.qty, r.customer, r.serial_and_batch_bundle)
				for r in se.items
			],
			[(None, 0.85, None, "SABB-1"), (None, 3.0, "CUST-1", "SABB-2")],
		)
		self.assertTrue(all(r.use_serial_batch_fields == 0 for r in se.items))
		# A batch drawn twice is listed once with both draws; owners never share a bundle.
		self.assertEqual(
			[b for _a, b in built],
			[{"B1": 0.6, "B2": 0.25}, {"C1-B3": 1.0, "C1-B4": 2.0}],
		)
		self.assertEqual(
			[
				(a["warehouse"], a["qty"], a["type_of_transaction"], a["do_not_submit"])
				for a, _b in built
			],
			[("Scrap - T", 0.85, "Outward", True), ("Scrap - T", 3.0, "Outward", True)],
		)

	def test_keeps_rows_that_cannot_or_need_not_be_folded(self):
		se, built, folded = self._fold(
			[
				self._row("ONLY", 1.5, item_code="ML-ONE"),
				self._row(None, 2.0, item_code="NO-BATCH"),
				self._row("SB", 1.0, item_code="FG-SERIAL", serial_no="SN-1"),
				self._row("X1", 0.2),
				self._row("X2", 0.3),
			]
		)
		self.assertEqual(folded, 2)
		self.assertEqual(len(built), 1)
		self.assertEqual(
			[(r.item_code, r.batch_no, r.qty) for r in se.items],
			[
				("ML-ONE", "ONLY", 1.5),
				("NO-BATCH", None, 2.0),
				("FG-SERIAL", "SB", 1.0),
				("ML-TEST", None, 0.5),
			],
		)

	def test_leaves_rows_not_in_stock_uom_alone(self):
		se, built, folded = self._fold(
			[self._row("B1", 0.5), self._row("B2", 0.25)], stock_uom="Kg"
		)
		self.assertEqual((folded, built), (0, []))
		self.assertEqual([r.batch_no for r in se.items], ["B1", "B2"])

	def test_landed_lines_expand_a_folded_row_per_batch(self):
		from jewellery_erpnext.refining.doctype.refining_entry.refining_entry import (
			landed_batch_lines,
		)

		rows = [
			frappe._dict(
				item_code="ML-OLD",
				batch_no="OLD-1",
				qty=1.0,
				serial_no=None,
				serial_and_batch_bundle="SABB-OLD",
				conversion_factor=1,
			),
			frappe._dict(
				item_code="ML-TEST",
				batch_no=None,
				qty=0.85,
				serial_no=None,
				serial_and_batch_bundle="SABB-1",
				conversion_factor=1,
			),
			frappe._dict(
				item_code="FG",
				batch_no=None,
				qty=1,
				serial_no="SN-1",
				serial_and_batch_bundle="SABB-SN",
				conversion_factor=1,
			),
		]
		entries = [
			frappe._dict(parent="SABB-1", batch_no="B1", qty=-0.6),
			frappe._dict(parent="SABB-1", batch_no="B2", qty=-0.25),
		]
		calls = []

		def fake_get_all(doctype, **kwargs):
			calls.append((doctype, kwargs["filters"]))
			return rows if doctype == "Stock Entry Detail" else entries

		with patch(f"{self.MODULE}.frappe.get_all", side_effect=fake_get_all):
			lines = landed_batch_lines(
				"MAT-STE-T",
				"Refinery - T",
				["item_code", "batch_no", "qty", "serial_no"],
			)
		self.assertEqual(
			[(d.item_code, d.batch_no, d.qty) for d in lines],
			[
				("ML-OLD", "OLD-1", 1.0),
				("ML-TEST", "B1", 0.6),
				("ML-TEST", "B2", 0.25),
				("FG", None, 1),
			],
		)
		# Only the folded row's bundle is read, in one query.
		self.assertEqual(
			calls[1],
			(
				"Serial and Batch Entry",
				{"parent": ["in", ["SABB-1"]], "batch_no": ["is", "set"]},
			),
		)
