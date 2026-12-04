# Copyright (c) 2026, Nirali and contributors
# See license.txt
"""The one-off repair for customer gold the gain injection booked onto company orders.

Mock-only (every DB read and write is stubbed): proves the bucket decisions, the company-stock
pick, the BOM row selection, idempotency and that a dry run writes nothing.
"""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from jewellery_erpnext.patches import repair_customer_goods_on_company_orders as fix

ALLOY = "M-G-22KT-91.75-Y"
REPAIR_BATCH = "KG2F102-MGL229175Y0-48K6E"
CUSTOMER = "GJCU0009"
RM = "Central RM - KGJPL"
EMP_WH = "Assembly KGJPL - 00718 WH - KGJPL"


def _use(qty=0.09):
	return frappe._dict(
		qty=qty,
		item_code=ALLOY,
		customer=CUSTOMER,
		voucher_type="Customer Repair",
		snc="9ju35jnrca",
		stock_entry="MAT-STE-98715",
	)


def _leak(pmo="PMO-1", batch_no=REPAIR_BATCH, qty=0.09, voucher_type="Customer Repair"):
	return frappe._dict(
		stock_entry="MAT-STE-87768",
		pmo=pmo,
		company="KG GK Jewellers Private Limited",
		batch_no=batch_no,
		item_code=ALLOY,
		qty=qty,
		s_warehouse=EMP_WH,
		customer=CUSTOMER,
		voucher_type=voucher_type,
	)


class TestFinishedPieces(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def _finish(
		self,
		dry_run=True,
		billed=(),
		existing=None,
		sources=(("REG-1", 0.09),),
		restore=None,
	):
		snc_row = frappe._dict(
			fg_serial_no="KLHG20J2F1348", fg_bom="BOM-MU06577-003-005"
		)
		patches = {
			"_serial_billed": patch.object(
				fix, "_serial_billed", return_value=list(billed)
			),
			"_existing_restore": patch.object(
				fix, "_existing_restore", return_value=existing
			),
			"_regular_sources": patch.object(
				fix,
				"_regular_sources",
				return_value=None if sources is None else list(sources),
			),
			"_bom_rows_to_flip": patch.object(
				fix, "_bom_rows_to_flip", return_value=[("BOM Metal Detail", "row-1")]
			),
			"_restore": patch.object(
				fix, "_restore", **(restore or {"return_value": "MAT-STE-NEW"})
			),
			"get_value": patch.object(fix.frappe.db, "get_value", return_value=snc_row),
			"set_value": patch.object(fix.frappe.db, "set_value"),
			"commit": patch.object(fix.frappe.db, "commit"),
			"rollback": patch.object(fix.frappe.db, "rollback"),
		}
		mocks = {name: p.start() for name, p in patches.items()}
		for p in patches.values():
			self.addCleanup(p.stop)
		lines = fix._finish("PMO-1", {REPAIR_BATCH: _use()}, RM, {}, dry_run)
		return lines, mocks

	def test_dry_run_plans_the_restore_and_writes_nothing(self):
		lines, mocks = self._finish(dry_run=True)
		self.assertEqual([line["bucket"] for line in lines], ["finished"])
		self.assertTrue(lines[0]["note"].startswith("would restore 0.09 g"))
		mocks["_restore"].assert_not_called()
		mocks["set_value"].assert_not_called()
		mocks["commit"].assert_not_called()

	def test_apply_restores_then_makes_the_bom_row_company(self):
		lines, mocks = self._finish(dry_run=False)
		self.assertEqual(lines[0]["bucket"], "finished")
		self.assertIn("via MAT-STE-NEW", lines[0]["note"])
		mocks["_restore"].assert_called_once()
		mocks["set_value"].assert_called_once_with(
			"BOM Metal Detail", "row-1", "is_customer_item", 0, update_modified=False
		)
		mocks["commit"].assert_called_once()

	def test_billed_piece_is_left_alone(self):
		lines, mocks = self._finish(dry_run=False, billed=["KGGK-SI-26-00100"])
		self.assertEqual(lines[0]["bucket"], "billed")
		self.assertIn("KGGK-SI-26-00100", lines[0]["note"])
		mocks["_regular_sources"].assert_not_called()
		mocks["_restore"].assert_not_called()
		mocks["set_value"].assert_not_called()

	def test_short_of_company_stock_is_reported_not_applied(self):
		lines, mocks = self._finish(dry_run=False, sources=None)
		self.assertEqual(lines[0]["bucket"], "short")
		mocks["_restore"].assert_not_called()
		mocks["set_value"].assert_not_called()

	def test_rerun_after_a_restore_only_finishes_the_bom(self):
		lines, mocks = self._finish(dry_run=False, existing="MAT-STE-OLD")
		self.assertEqual(lines[0]["bucket"], "finished")
		self.assertIn("already restored by MAT-STE-OLD", lines[0]["note"])
		mocks["_regular_sources"].assert_not_called()
		mocks["_restore"].assert_not_called()
		mocks["set_value"].assert_called_once()

	def test_a_failed_unit_rolls_back_alone(self):
		lines, mocks = self._finish(
			dry_run=False, restore={"side_effect": frappe.ValidationError("stock")}
		)
		self.assertEqual(lines[0]["bucket"], "failed")
		mocks["rollback"].assert_called_once()
		mocks["commit"].assert_not_called()
		mocks["set_value"].assert_not_called()


class TestRegularSources(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	META = [
		frappe._dict(
			name="R-NEW",
			creation="2026-11-20",
			custom_inventory_type="Regular Stock",
			custom_customer=None,
			custom_customer_voucher_type=None,
		),
		frappe._dict(
			name="R-OLD",
			creation="2026-10-01",
			custom_inventory_type=None,
			custom_customer=None,
			custom_customer_voucher_type=None,
		),
		frappe._dict(
			name="CG",
			creation="2026-09-01",
			custom_inventory_type="Customer Goods",
			custom_customer=CUSTOMER,
			custom_customer_voucher_type="Customer Subcontracting",
		),
		frappe._dict(
			name="REP",
			creation="2026-09-02",
			custom_inventory_type="Regular Stock",
			custom_customer=None,
			custom_customer_voucher_type="Customer Repair",
		),
	]
	FREE = {"R-NEW": 1.0, "R-OLD": 0.05, "CG": 5.0, "REP": 2.0}

	def _sources(self, need, allocated):
		with patch.object(
			fix,
			"get_batch_qty",
			return_value=[{"batch_no": b, "qty": q} for b, q in self.FREE.items()],
		), patch.object(fix.frappe, "get_all", return_value=self.META), patch.object(
			fix.snc, "_consumable_batch_qty", side_effect=lambda b, i, w: self.FREE[b]
		):
			return fix._regular_sources(ALLOY, RM, need, allocated)

	def test_fifo_over_company_batches_only(self):
		allocated = {}
		self.assertEqual(
			self._sources(0.09, allocated), [("R-OLD", 0.05), ("R-NEW", 0.04)]
		)
		self.assertEqual(allocated, {("R-OLD", RM): 0.05, ("R-NEW", RM): 0.04})

	def test_allocation_is_shared_across_the_run(self):
		allocated = {}
		self._sources(0.09, allocated)
		self.assertEqual(self._sources(0.5, allocated), [("R-NEW", 0.5)])

	def test_short_returns_none_and_claims_nothing(self):
		allocated = {}
		self.assertIsNone(self._sources(1.5, allocated))
		self.assertEqual(allocated, {})


class TestBomRowsToFlip(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def test_only_the_consumed_items_customer_rows(self):
		def get_all(doctype, filters=None, pluck=None):
			self.assertEqual(filters["item_variant"], ALLOY)
			self.assertEqual(filters["is_customer_item"], 1)
			self.assertEqual(filters["parent"], "BOM-1")
			return ["m-1"] if doctype == "BOM Metal Detail" else []

		with patch.object(fix.frappe, "get_all", side_effect=get_all):
			self.assertEqual(
				fix._bom_rows_to_flip("BOM-1", ALLOY), [("BOM Metal Detail", "m-1")]
			)

	def test_no_bom_no_rows(self):
		with patch.object(fix.frappe, "get_all") as get_all:
			self.assertEqual(fix._bom_rows_to_flip(None, ALLOY), [])
		get_all.assert_not_called()


class TestInFlight(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def _in_flight(self, needs, dry_run):
		with patch.object(
			fix.frappe, "get_all", return_value=["MWO-1", "MWO-2"]
		), patch.object(
			fix.snc,
			"_mwo_needs_settlement",
			side_effect=lambda mwo: needs.get(mwo, False),
		), patch.object(fix.frappe.db, "set_value") as set_value, patch.object(
			fix.frappe.db, "commit"
		):
			line = fix._in_flight("PMO-1", [_leak()], dry_run)
		return line, set_value

	def test_need_mwo_is_stamped_for_create_snc(self):
		line, set_value = self._in_flight({"MWO-1": True}, dry_run=False)
		self.assertEqual(line["bucket"], "in_flight")
		self.assertIn("click Create SNC on MWO-1", line["note"])
		set_value.assert_called_once_with(
			"Manufacturing Work Order",
			"MWO-1",
			{"snc_requirement": "Need", "snc_done": 0},
			update_modified=False,
		)

	def test_dry_run_stamps_nothing(self):
		line, set_value = self._in_flight({"MWO-1": True}, dry_run=True)
		self.assertTrue(line["note"].startswith("would click Create SNC"))
		set_value.assert_not_called()

	def test_nothing_detected_points_at_the_snc_fix(self):
		line, set_value = self._in_flight({}, dry_run=False)
		self.assertEqual(line["bucket"], "not_detected")
		set_value.assert_not_called()


class TestReturnMsl(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def test_repair_gold_in_a_karigar_warehouse_goes_back_to_rm(self):
		balances = [
			{"warehouse": EMP_WH, "qty": 2.066},
			{"warehouse": "Final Polish WO - KGJPL", "qty": 0.09},
		]
		with patch.object(fix, "get_batch_qty", return_value=balances), patch.object(
			fix, "_personal_rm_warehouses", return_value={EMP_WH}
		), patch.object(
			fix.snc, "_consumable_batch_qty", return_value=2.066
		), patch.object(fix, "_transfer") as transfer:
			lines = fix._return_msl(
				[
					_leak(),
					_leak(pmo="PMO-2"),
					_leak(batch_no="CG-SUB", voucher_type="Customer Subcontracting"),
				],
				RM,
				dry_run=True,
			)
		self.assertEqual(
			[(line["batch_no"], line["qty"]) for line in lines], [(REPAIR_BATCH, 2.066)]
		)
		self.assertIn(f"{EMP_WH} -> {RM}", lines[0]["note"])
		transfer.assert_not_called()


class TestExecuteRouting(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def test_finished_and_in_flight_orders_are_routed_apart(self):
		leaks = [_leak("PMO-DONE"), _leak("PMO-OPEN")]
		with patch.object(fix, "_find_leaks", return_value=leaks), patch.object(
			fix, "_find_other_customer_leaks", return_value=[]
		), patch.object(fix, "_return_msl", return_value=[]), patch.object(
			fix,
			"_snc_consumption",
			side_effect=lambda pmo, batches: {REPAIR_BATCH: _use()}
			if pmo == "PMO-DONE"
			else {},
		), patch.object(
			fix,
			"_finish",
			return_value=[{"bucket": "finished", "qty": 0.09, "note": "x"}],
		) as finish, patch.object(
			fix,
			"_in_flight",
			return_value={"bucket": "in_flight", "qty": 0.09, "note": "y"},
		) as in_flight, patch.object(fix, "_report"):
			results = fix.execute()
		self.assertEqual(finish.call_args[0][0], "PMO-DONE")
		self.assertEqual(in_flight.call_args[0][0], "PMO-OPEN")
		self.assertEqual(len(results["finished"]), 1)
		self.assertEqual(len(results["in_flight"]), 1)
		self.assertTrue(finish.call_args[0][4])  # dry_run is the default
