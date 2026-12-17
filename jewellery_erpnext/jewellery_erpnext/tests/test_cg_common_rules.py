# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""Customer Goods Test Case, COMMON section (CM01-CM10; the PDF has no CM09).

One test per PDF ID, named after it. Each calls the real guard with fake documents from
``cg_fixtures`` (site reads stubbed, nothing written); the guard itself is never mocked.
Where the code does not yet meet the PDF the test is marked ``expectedFailure`` and the gap
is listed in ``customer_goods_matrix.md``.
"""

import unittest
from contextlib import ExitStack
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import flt

from jewellery_erpnext.customer_subcontracting.sub_utils import snc
from jewellery_erpnext.jewellery_erpnext import lock_order
from jewellery_erpnext.jewellery_erpnext.customization.stock_entry.doc_events import (
	se_utils,
)
from jewellery_erpnext.jewellery_erpnext.customization.utils import (
	ownership_priority as opri,
)
from jewellery_erpnext.jewellery_erpnext.customization.utils import (
	row_ownership,
)
from jewellery_erpnext.jewellery_erpnext.tests import cg_fixtures as fx

PREC = 3


def _guard(order, rows, batches, warn_only=False, allow_substitution=0, **se_fields):
	"""Run ``se_utils.validate_inventory_dimention``; return the logged (let-through) warnings."""
	with fx.ownership_guard_site(
		order, batches, allow_substitution=allow_substitution, warn_only=warn_only
	) as warnings:
		se_utils.validate_inventory_dimention(fx.stock_entry(rows, **se_fields))
	return warnings


# Create SNC also refuses unless every work order of the PMO is in the last department
# (snc._throw_unless_all_in_last_department, covered by test_create_snc_last_department).
# The work orders here are mocks with no PMO on the site, so that check is switched off.
_last_department_check = patch.object(snc, "_throw_unless_all_in_last_department")


def setUpModule():
	_last_department_check.start()


def tearDownModule():
	_last_department_check.stop()


class _SncCase(IntegrationTestCase):
	"""Drives the real ``snc.create_snc`` with every DB/entry-minting collaborator stubbed."""

	@classmethod
	def setUpClass(cls):
		pass

	def _create_snc(
		self, mwo, received, owner_batch, real_prelock=False, db_snc_done=0
	):
		patches = self.patches = {}
		original_transfer = fx.Doc(company=mwo.company, branch="BR", to_warehouse="WO")
		targets = {
			"_get_snc_source_warehouses": ["Central RM"],
			"_get_mwo": mwo,
			"_is_customer_gold": 1,
			"_get_original_material_transfer": original_transfer,
			"_get_receivable_gold_rows": received,
			"find_owner_batch": owner_batch,
			"find_owner_rm_warehouse": None,
			"_claim_from_lenders": None,
			"_item_template": "M",
			"_no_owner_stock_message": "owner stock short",
			"trigger_make_receive": {"docname": "MR-1"},
			"create_material_transfer_work_order": "MT-1",
		}
		real_get_value = frappe.db.get_value

		def get_value(doctype, *args, **kwargs):
			if doctype == "Manufacturing Work Order" and kwargs.get("for_update"):
				return db_snc_done
			return real_get_value(doctype, *args, **kwargs)

		with ExitStack() as stack:
			for name, value in targets.items():
				patches[name] = stack.enter_context(
					patch.object(snc, name, return_value=value)
				)
			if real_prelock:
				patches["preallocate"] = stack.enter_context(
					patch.object(lock_order, "preallocate_series_for_docs")
				)
				stack.enter_context(
					patch.object(lock_order, "series_stubs", return_value=[])
				)
				stack.enter_context(
					patch.object(snc.frappe.db, "get_value", side_effect=get_value)
				)
			else:
				stack.enter_context(patch.object(snc, "_prelock_settlement_counters"))
			patches["set_value"] = stack.enter_context(
				patch.object(snc.frappe.db, "set_value")
			)
			# validate_button_visibility is the real gate; only its live receivable read
			# (_mwo_needs_settlement) is stubbed.
			stack.enter_context(
				patch.object(snc, "_mwo_needs_settlement", return_value=True)
			)
			created = snc.create_snc(mwo)
		return created, patches


def _outwork_mwo(**fields):
	return fx.mwo(fx.outwork_pmo(), **fields)


OWNER_BATCH = {"batch_no": "GJCU-BATCH", "warehouse": "Central RM"}


class TestCommonCustomerGoodsRules(_SncCase):
	# ---- CM01 other customer's material ----------------------------------------------------

	def test_CM01_other_customer_material_blocked(self):
		"""A hand-built entry drawing customer B's diamond on customer A's order is refused,
		whatever the staged warn-only rollout says."""
		order = fx.outwork_pmo()
		rows = [fx.se_row(fx.DIAMOND, "B-OTHER", order)]
		with self.assertRaises(frappe.ValidationError) as raised:
			_guard(order, rows, {"B-OTHER": fx.batch(fx.CUSTOMER_B)}, warn_only=True)
		self.assertIn(fx.CUSTOMER_B, str(raised.exception))

	def test_CM01_other_customer_metal_blocked_when_enforced(self):
		order = fx.outwork_pmo()
		rows = [fx.se_row(fx.GOLD_22KT, "B-OTHER", order)]
		with self.assertRaises(frappe.ValidationError):
			_guard(order, rows, {"B-OTHER": fx.batch(fx.CUSTOMER_B)}, warn_only=False)

	@unittest.expectedFailure
	def test_CM01_other_customer_metal_blocked_as_shipped(self):
		"""GAP G3: with WARN_ONLY_PMO_ROW_OWNERSHIP as shipped (True) customer B's metal on
		customer A's order is only logged. Flip the flag after the ownership audit."""
		order = fx.outwork_pmo()
		rows = [fx.se_row(fx.GOLD_22KT, "B-OTHER", order)]
		with self.assertRaises(frappe.ValidationError):
			_guard(
				order,
				rows,
				{"B-OTHER": fx.batch(fx.CUSTOMER_B)},
				warn_only=se_utils.WARN_ONLY_PMO_ROW_OWNERSHIP,
			)

	# ---- CM02 source invalid for the sales type --------------------------------------------

	def test_CM02_invalid_source_for_sales_type_blocked(self):
		# Outright (company diamond): a customer-owned diamond batch is refused ...
		outright = fx.outright_pmo()
		with self.assertRaises(frappe.ValidationError):
			_guard(
				outright,
				[fx.se_row(fx.DIAMOND, "B-CUST", outright)],
				{"B-CUST": fx.batch(fx.CUSTOMER_A)},
				warn_only=True,
			)
		# ... and Outwork (customer diamond): a company diamond is refused, even with the
		# manufacturer's allowance on.
		outwork = fx.outwork_pmo()
		with self.assertRaises(frappe.ValidationError):
			_guard(
				outwork,
				[fx.se_row(fx.DIAMOND, "B-CO", outwork)],
				{"B-CO": fx.batch()},
				warn_only=True,
				allow_substitution=1,
			)
		# The valid source for each passes.
		self.assertEqual(
			_guard(
				outright,
				[fx.se_row(fx.DIAMOND, "B-CO", outright)],
				{"B-CO": fx.batch()},
			),
			[],
		)
		self.assertEqual(
			_guard(
				outwork,
				[fx.se_row(fx.DIAMOND, "B-CUST", outwork)],
				{"B-CUST": fx.batch(fx.CUSTOMER_A)},
			),
			[],
		)

	@unittest.expectedFailure
	def test_CM02_invalid_metal_source_blocked_as_shipped(self):
		"""GAP G3: company metal on an Outwork (customer gold) order is only logged while
		WARN_ONLY_PMO_ROW_OWNERSHIP is True."""
		order = fx.outwork_pmo()
		with self.assertRaises(frappe.ValidationError):
			_guard(
				order,
				[fx.se_row(fx.GOLD_22KT, "B-CO", order)],
				{"B-CO": fx.batch()},
				warn_only=se_utils.WARN_ONLY_PMO_ROW_OWNERSHIP,
			)

	# ---- CM03 settlement pending -> SNC blocked --------------------------------------------

	def test_CM03_settlement_pending_blocks_snc(self):
		fg = fx.mwo(fx.outright_pmo(), name="MWO-FG-1", for_fg=1)
		pending = [fx.Doc(name="MWO-WORK-1", snc_requirement="Need", snc_done=0)]
		with patch.object(snc.frappe, "get_all", return_value=pending):
			with self.assertRaises(frappe.ValidationError) as raised:
				snc.validate_snc_before_submit(fg)
		self.assertIn("Gold Settlement Pending", str(raised.exception))
		self.assertIn("MWO-WORK-1", str(raised.exception))
		# Settled sibling: the FG MWO submits.
		settled = [fx.Doc(name="MWO-WORK-1", snc_requirement="Need", snc_done=1)]
		with patch.object(snc.frappe, "get_all", return_value=settled):
			snc.validate_snc_before_submit(fg)

	# ---- CM04 settlement qty insufficient -> SNC blocked -----------------------------------

	def test_CM04_settlement_qty_insufficient_blocks(self):
		received = [fx.receive_row(fx.GOLD_22KT, 5.0, batch_customer=None)]
		with self.assertRaises(frappe.ValidationError) as raised:
			self._create_snc(_outwork_mwo(), received, None)
		self.assertIn("owner stock short", str(raised.exception))
		# Stopped in pass 1: nothing received, transferred or marked done.
		self.patches["trigger_make_receive"].assert_not_called()
		self.patches["create_material_transfer_work_order"].assert_not_called()
		self.patches["set_value"].assert_not_called()

	# ---- CM05 over-consumption across work orders -----------------------------------------

	def test_CM05_over_consumption_across_wos_prevented(self):
		"""Two settlements share one allocation ledger: a batch with 3 g free cannot be handed
		out for 2 g twice. Across separate runs the same role is played by the Bin/SRE free
		quantity (_consumable_batch_qty_map), see GAP G8."""
		allocated = {}

		def find(required):
			with patch.object(
				snc.frappe, "get_all", return_value=["BATCH-1"]
			), patch.object(
				snc, "_get_raw_material_warehouses", return_value=["Central RM"]
			), patch.object(
				snc,
				"_consumable_batch_qty_map",
				return_value={("BATCH-1", "Central RM"): 3.0},
			), patch.object(snc, "get_batch_qty", return_value=3.0):
				return snc._find_available_owner_batch(
					fx.CUSTOMER_A,
					fx.GOLD_22KT,
					required,
					company="KG",
					allocated=allocated,
				)

		self.assertEqual(find(2.0)["batch_no"], "BATCH-1")
		self.assertIsNone(find(2.0))
		self.assertEqual(find(1.0)["batch_no"], "BATCH-1")

	# ---- CM06 mixed stock tracked per owner -----------------------------------------------

	def test_CM06_mixed_stock_tracked_per_owner(self):
		customer_row = fx.se_row(fx.GOLD_22KT, "B-CUST", inventory_type="Regular Stock")
		company_row = fx.se_row(
			fx.GOLD_22KT,
			"B-CO",
			inventory_type="Customer Goods",
			customer=fx.CUSTOMER_A,
		)
		# The batch wins over the row's own (stale) claim, per row.
		self.assertEqual(
			row_ownership.resolve_batch_ownership(
				customer_row, batch=fx.batch(fx.CUSTOMER_A)
			),
			("Customer Goods", fx.CUSTOMER_A),
		)
		self.assertEqual(
			row_ownership.resolve_batch_ownership(company_row, batch=fx.batch()),
			("Regular Stock", None),
		)

	# ---- CM07 loss allocated per ownership ------------------------------------------------

	def test_CM07_loss_allocated_per_ownership(self):
		class _SE:
			def __init__(self, rows):
				self.items = [dict(r) for r in rows]

			def set(self, _field, value):
				self.items = list(value)

			def append(self, _field, row):
				self.items.append(row)
				return row

		def consume(batch_no, qty, inv, customer=None):
			return {
				"item_code": fx.GOLD_22KT,
				"batch_no": batch_no,
				"qty": qty,
				"s_warehouse": "MSL",
				"t_warehouse": None,
				"inventory_type": inv,
				"customer": customer,
			}

		se = _SE(
			[
				consume("B-CG", 3.0, "Customer Goods", fx.CUSTOMER_A),
				consume("B-RS", 1.0, "Regular Stock"),
				{
					"item_code": "M-G-ML",
					"qty": 4.0,
					"s_warehouse": None,
					"t_warehouse": "SCRAP",
				},
			]
		)
		opri.stamp_produce_rows_from_consumes(se, precision=PREC)
		produce = {
			(r["inventory_type"], r.get("customer")): flt(r["qty"], PREC)
			for r in se.items
			if not r.get("s_warehouse")
		}
		self.assertEqual(
			produce,
			{("Customer Goods", fx.CUSTOMER_A): 3.0, ("Regular Stock", None): 1.0},
		)

	# ---- CM08 SNC after settlement holds settled material details --------------------------

	def test_CM08_snc_holds_settled_details(self):
		received = [
			fx.receive_row(fx.GOLD_22KT, 1.0, batch_customer=None, batch_no="B-REG"),
			fx.receive_row(
				fx.GOLD_22KT, 2.35, batch_customer=fx.CUSTOMER_B, batch_no="B-OTHER"
			),
		]
		_created, patches = self._create_snc(_outwork_mwo(), received, OWNER_BATCH)
		rows = patches["create_material_transfer_work_order"].call_args[0][2]
		self.assertEqual([r["qty"] for r in rows], [1.0, 2.35])
		self.assertTrue(all(r["batch_no"] == "GJCU-BATCH" for r in rows))
		self.assertEqual(
			patches["create_material_transfer_work_order"].call_args[0][3],
			fx.CUSTOMER_A,
		)
		patches["set_value"].assert_called_once_with(
			"Manufacturing Work Order", "MWO-WORK-1", "snc_done", 1
		)

	# ---- CM10 duplicate settlement ---------------------------------------------------------

	def test_CM10_duplicate_settlement_rejected(self):
		received = [fx.receive_row(fx.GOLD_22KT, 1.0)]
		with self.assertRaises(frappe.ValidationError) as raised:
			self._create_snc(_outwork_mwo(snc_done=1), received, OWNER_BATCH)
		self.assertIn("Gold Settlement is already done", str(raised.exception))
		self.patches["trigger_make_receive"].assert_not_called()

	def test_CM10_concurrent_duplicate_rejected_under_prelock(self):
		"""The MWO object was read before a parallel Create SNC committed; once the counters
		are held the locked re-read sees snc_done and stops before the Make Receive."""
		received = [fx.receive_row(fx.GOLD_22KT, 1.0)]
		with self.assertRaises(frappe.ValidationError) as raised:
			self._create_snc(
				_outwork_mwo(), received, OWNER_BATCH, real_prelock=True, db_snc_done=1
			)
		self.assertIn("Gold Settlement is already done", str(raised.exception))
		self.patches["preallocate"].assert_called_once()
		self.patches["trigger_make_receive"].assert_not_called()
		self.patches["set_value"].assert_not_called()

	def test_CM10_first_settlement_still_runs_under_prelock(self):
		received = [fx.receive_row(fx.GOLD_22KT, 1.0)]
		_created, patches = self._create_snc(
			_outwork_mwo(), received, OWNER_BATCH, real_prelock=True, db_snc_done=0
		)
		patches["preallocate"].assert_called_once()
		patches["trigger_make_receive"].assert_called_once()
		patches["set_value"].assert_called_once_with(
			"Manufacturing Work Order", "MWO-WORK-1", "snc_done", 1
		)
