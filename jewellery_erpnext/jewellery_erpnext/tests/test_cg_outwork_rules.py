# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""Customer Goods Test Case, OUTWORK section (OW01-OW10).

Outwork: the customer supplies the material, so ownership is the reverse of Outright. Every
test calls the real guard (``se_utils.validate_inventory_dimention``, ``snc._row_needs_settlement``,
``snc._mwo_needs_settlement``, ``snc.validate_snc_before_submit``, ``snc.create_snc``,
``ownership_priority``); only site reads are stubbed. Nothing is written.

See ``customer_goods_matrix.md`` for the ID -> guard map and the open gaps (G5, G6).
"""

from contextlib import ExitStack
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import flt

from jewellery_erpnext.customer_subcontracting.sub_utils import snc
from jewellery_erpnext.jewellery_erpnext.customization.stock_entry.doc_events import (
	se_utils,
)
from jewellery_erpnext.jewellery_erpnext.customization.utils import (
	ownership_priority as opri,
)
from jewellery_erpnext.jewellery_erpnext.customization.utils.row_ownership import (
	resolve_batch_ownership,
)
from jewellery_erpnext.jewellery_erpnext.tests import cg_fixtures as fx

OWN = "B-OWN"  # the order customer's own Customer Goods batch
OTHER = "B-OTHER"  # another customer's Customer Goods batch
COMPANY = "B-CO"  # company Regular Stock

BATCHES = {
	OWN: fx.batch(customer=fx.CUSTOMER_A),
	OTHER: fx.batch(customer=fx.CUSTOMER_B),
	COMPANY: fx.batch(),
}


def _template_of(item_code):
	return item_code.split("-")[0]


# Create SNC also refuses unless every work order of the PMO is in the last department
# (snc._throw_unless_all_in_last_department, covered by test_create_snc_last_department).
# The work orders here are mocks with no PMO on the site, so that check is switched off.
_last_department_check = patch.object(snc, "_throw_unless_all_in_last_department")


def setUpModule():
	_last_department_check.start()


def tearDownModule():
	_last_department_check.stop()


class TestOutworkRules(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def setUp(self):
		super().setUp()
		self.stack = ExitStack()
		self.addCleanup(self.stack.close)
		self.enter = self.stack.enter_context
		self.order = fx.outwork_pmo()
		self.work = fx.mwo(self.order)

	# ---- helpers ---------------------------------------------------------------------------

	def _guard(self, rows, order=None, variant_of=None, warn_only=False, **se_fields):
		order = order or self.order
		se = fx.stock_entry(rows, **se_fields)
		with fx.ownership_guard_site(
			order, BATCHES, variant_of=variant_of, warn_only=warn_only
		) as warnings:
			se_utils.validate_inventory_dimention(se)
		return warnings

	def _needs(self, rows):
		with patch.object(snc, "_get_mwo", return_value=self.work), patch.object(
			snc, "_is_customer_gold", return_value=self.order.is_customer_gold
		), patch.object(snc, "_get_receivable_gold_rows", return_value=rows):
			return snc._mwo_needs_settlement(self.work)

	def _submit_fg(self, siblings):
		fg = fx.mwo(self.order, name="MWO-FG-1", for_fg=1)
		with patch.object(snc.frappe, "get_all", return_value=siblings):
			snc.validate_snc_before_submit(fg)

	# ---- OW01-OW10 -------------------------------------------------------------------------

	def test_OW01_customer_only_wo_works(self):
		"""Customer's own metal and diamond on an Outwork order pass, with nothing logged."""
		rows = [
			fx.se_row(fx.GOLD_22KT, OWN, self.order, idx=1),
			fx.se_row(fx.DIAMOND, OWN, self.order, idx=2),
		]
		self.assertEqual(self._guard(rows, warn_only=False), [])
		self.assertFalse(self._needs([fx.receive_row(batch_customer=fx.CUSTOMER_A)]))

	def test_OW02_customer_metal_consumed(self):
		"""The customer's batch is drawn first and stays the customer's on the row."""
		self.assertLess(
			opri.consume_rank(fx.CUSTOMER_GOODS), opri.consume_rank(fx.REGULAR_STOCK)
		)
		row = fx.se_row(fx.GOLD_22KT, OWN, self.order, inventory_type=fx.REGULAR_STOCK)
		self.assertEqual(
			resolve_batch_ownership(row, batch=BATCHES[OWN]),
			(fx.CUSTOMER_GOODS, fx.CUSTOMER_A),
		)
		self.assertEqual(self._guard([row], variant_of="M"), [])

	def test_OW03_company_metal_requires_settlement(self):
		company_gold = fx.receive_row(batch_customer=None, batch_no=COMPANY)
		self.assertTrue(snc._row_needs_settlement(self.work, company_gold, 1))
		self.assertTrue(self._needs([company_gold]))

	def test_OW04_company_diamond_tracked_separately(self):
		"""Customer supplied the gold only: the company diamond passes and stays Regular Stock.

		G6: on an order flagged customer-diamond a company diamond is refused, not tracked.
		"""
		order = fx.outwork_pmo(is_customer_diamond=0)
		row = fx.se_row(fx.DIAMOND, COMPANY, order)
		self.assertEqual(self._guard([row], order=order, variant_of="D"), [])
		self.assertEqual(
			resolve_batch_ownership(row, batch=BATCHES[COMPANY])[0], fx.REGULAR_STOCK
		)
		gold = fx.se_row(fx.GOLD_22KT, OWN, order)
		self.assertEqual(
			resolve_batch_ownership(gold, batch=BATCHES[OWN]),
			(fx.CUSTOMER_GOODS, fx.CUSTOMER_A),
		)
		# Ownership is per row, not per order: the diamond is not settled as gold.
		self.assertFalse(
			snc._row_needs_settlement(
				self.work, fx.receive_row(batch_customer=fx.CUSTOMER_A), 1
			)
		)

	def test_OW05_snc_blocked_without_settlement(self):
		pending = [fx.Doc(name="MWO-WORK-1", snc_requirement="Need", snc_done=0)]
		with self.assertRaises(frappe.ValidationError) as raised:
			self._submit_fg(pending)
		self.assertIn("Gold Settlement Pending", str(raised.exception))
		self.assertIn("MWO-WORK-1", str(raised.exception))

	def test_OW06_settlement_then_snc_ok(self):
		settled = [fx.Doc(name="MWO-WORK-1", snc_requirement="Need", snc_done=1)]
		self._submit_fg(settled)  # does not raise
		done = fx.mwo(self.order, snc_done=1)
		with patch.object(snc, "_get_mwo", return_value=done), patch.object(
			snc, "_mwo_needs_settlement"
		) as live:
			self.assertFalse(snc.validate_button_visibility(done.name))
		live.assert_not_called()

	def test_OW07_both_metals_loss_from_both(self):
		"""Loss beyond the company share is taken from the customer's metal too.

		G5: the code waterfalls (company first, then customer), not a proportional split.
		"""
		rows = [
			{"key": OWN, "qty": 6.0, "inv": fx.CUSTOMER_GOODS},
			{"key": COMPANY, "qty": 2.0, "inv": fx.REGULAR_STOCK},
		]
		alloc, info = opri.tiered_allocate(
			rows,
			3.0,
			rank_of=lambda r: opri.loss_rank(r["inv"]),
			qty_of=lambda r: r["qty"],
			key_of=lambda r: r["key"],
		)
		self.assertEqual(alloc, {COMPANY: 2.0, OWN: 1.0})
		self.assertEqual(flt(sum(alloc.values()), 3), 3.0)
		self.assertTrue(any(opri.is_customer_rank(r) for r in info.ranks_touched))

	def test_OW08_customer_only_settlement_not_mandatory(self):
		own = fx.receive_row(batch_customer=fx.CUSTOMER_A, batch_no=OWN)
		self.assertFalse(snc._row_needs_settlement(self.work, own, 1))
		self.assertFalse(self._needs([own, dict(own, batch_no="B-OWN-2")]))
		self._submit_fg(
			[fx.Doc(name="MWO-WORK-1", snc_requirement="Not Need", snc_done=0)]
		)

	def test_OW09_company_stock_insufficient_blocks(self):
		"""No owner stock anywhere: Create SNC throws before any entry is made."""
		borrowed = fx.receive_row(batch_customer=None, batch_no=COMPANY, qty=10.0)
		booked = []
		mocks = {
			"_get_mwo": lambda *a, **k: self.work,
			"_throw_if_already_settled": lambda *a, **k: None,
			"validate_button_visibility": lambda *a, **k: True,
			"_is_customer_gold": lambda *a, **k: 1,
			"_get_original_material_transfer": lambda *a, **k: fx.Doc(
				company="GEPL", branch="BR"
			),
			"_get_receivable_gold_rows": lambda *a, **k: [borrowed],
			"_item_template": _template_of,
			"_get_snc_source_warehouses": lambda *a, **k: ["Central RM"],
			"_deferred_receive_warehouse": lambda *a, **k: "Central RM",
			"find_owner_rm_warehouse": lambda *a, **k: None,
			"find_owner_batch": lambda *a, **k: None,
			"_claim_from_lenders": lambda *a, **k: None,
			"_owner_store_holdings": lambda *a, **k: {},
			"_other_purity_store_holdings": lambda *a, **k: [],
			"_get_item_purity": lambda *a, **k: 91.75,
			"_elsewhere_notes": lambda *a, **k: [],
			"_prelock_settlement_counters": lambda *a, **k: None,
		}
		for name, effect in mocks.items():
			self.enter(patch.object(snc, name, side_effect=effect))
		for name in (
			"trigger_make_receive",
			"create_repack_metal_conversion",
			"create_material_transfer_work_order",
			"_swap_with_lender",
		):
			self.enter(
				patch.object(
					snc, name, side_effect=lambda *a, n=name, **k: booked.append(n)
				)
			)
		self.enter(patch.object(snc.frappe.db, "set_value"))
		with self.assertRaises(frappe.ValidationError) as raised:
			snc.create_snc(self.work.name)
		self.assertIn(fx.GOLD_22KT, str(raised.exception))
		self.assertEqual(booked, [])

	def test_OW10_customer_diamond_invalid_flow_blocked(self):
		"""A hand-built entry drawing a non-owned diamond on an Outwork order is refused.

		Written against the existing ownership check (no customer-grade guard exists in
		``se_utils`` yet, G1): company stock of a customer-grade item and another customer's
		diamond both throw despite warn-only.
		"""
		for batch_no in (COMPANY, OTHER):
			with self.subTest(batch_no=batch_no):
				row = fx.se_row(fx.CUSTOMER_GRADE_DIAMOND, batch_no, self.order)
				with self.assertRaises(frappe.ValidationError):
					self._guard([row], variant_of="D", warn_only=True)
		row = fx.se_row(fx.CUSTOMER_GRADE_DIAMOND, OWN, self.order)
		self.assertEqual(self._guard([row], variant_of="D", warn_only=True), [])
