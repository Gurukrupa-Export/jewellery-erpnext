# Copyright (c) 2026, Nirali and contributors
# For license information, please see license.txt

"""The Serial Number Creator's FG BOM flags only the customer's share of an item as customer.

MAT-STE-98740 (MOP-2612-XVLE9O, KLHGX62F5515) consumed 0.120 g of GJCU0009's Customer Goods gold
and 7.862 g of company gold of the same item, M-G-22KT-91.75-Y. ``_snc_se_detail_maps`` grouped by
item only and called the whole item "Customer Goods" if any batch was, so the FG BOM got one
7.982 g ``is_customer_item`` gold row and the Sales Order priced all of it at 0.
"""

import inspect
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import frappe

from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation import (
	manufacturing_operation as mop_module,
)
from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation.manufacturing_operation import (
	_snc_fg_data_rows,
)

GOLD = "M-G-22KT-91.75-Y"
DIAMOND = "D-NT-RO-6B"
CG = "Customer Goods"
REG = "Regular Stock"


def _fg(qty, pcs=0, item=GOLD):
	return SimpleNamespace(
		row_material=item, qty=qty, pcs=pcs, uom="Gram", sub_setting_type=None
	)


def _lane(qty, rate, pcs=0):
	return frappe._dict(qty=qty, rate=rate, pcs=pcs)


class _SplitCase(TestCase):
	def setUp(self):
		# flt(x, precision) reads the rounding method from System Settings and swallows any
		# error into 0.0, so a test process without a bound site would round every qty to 0.
		pin = patch.object(
			frappe, "get_system_settings", return_value="Commercial Rounding"
		)
		pin.start()
		self.addCleanup(pin.stop)
		self.assertEqual(frappe.utils.flt(1.0, 3), 1.0)

	def rows(self, fg_row, lanes, rate_map=None):
		return _snc_fg_data_rows(fg_row, lanes, rate_map or {})


class TestMixedConsumptionSplits(_SplitCase):
	def test_customer_and_company_gold_become_two_rows(self):
		"""B1: the MAT-STE-98740 shape."""
		rows = self.rows(
			_fg(7.982),
			{CG: _lane(0.12, 6900.0), REG: _lane(7.862, 7000.0)},
		)
		self.assertEqual(
			[(r["inventory_type"], r["qty"], r["rate"]) for r in rows],
			[(REG, 7.862, 7000.0), (CG, 0.12, 6900.0)],
		)
		for row in rows:
			self.assertEqual(row["item_code"], GOLD)
			self.assertEqual(row["uom"], "Gram")

	def test_each_manufacturing_id_takes_only_its_share(self):
		"""MWO qty 2: one fg_details row per id. Each carries half the customer gold, not all of it."""
		lanes = {CG: _lane(0.12, 0.0), REG: _lane(7.862, 7000.0)}
		rows = [r for d in (_fg(3.991), _fg(3.991)) for r in self.rows(d, lanes)]
		customer = [r["qty"] for r in rows if r["inventory_type"] == CG]
		regular = [r["qty"] for r in rows if r["inventory_type"] == REG]
		self.assertEqual(customer, [0.06, 0.06])
		self.assertAlmostEqual(sum(customer) + sum(regular), 7.982, places=6)

	def test_customer_gold_with_no_rate_is_not_costed_at_the_blend(self):
		"""MAT-STE-98740's customer batch carries rate 0; it must not take the blended 13,559."""
		rows = self.rows(
			_fg(7.982),
			{CG: _lane(0.12, 0.0), REG: _lane(7.862, 13766.28)},
			{GOLD: 13559.32},
		)
		self.assertEqual(
			{r["inventory_type"]: r["rate"] for r in rows}, {REG: 13766.28, CG: 0.0}
		)

	def test_a_lane_with_no_rate_falls_back_to_the_blend(self):
		rows = self.rows(
			_fg(7.982),
			{CG: _lane(0.12, None), REG: _lane(7.862, 7000.0)},
			{GOLD: 6990.0},
		)
		self.assertEqual({r["inventory_type"]: r["rate"] for r in rows}[CG], 6990.0)

	def test_a_row_rate_already_on_the_fg_row_wins(self):
		fg = _fg(7.982)
		fg.rate = 1234.0
		rows = self.rows(fg, {CG: _lane(0.12, 6900.0), REG: _lane(7.862, 7000.0)})
		self.assertEqual({r["rate"] for r in rows}, {1234.0})

	def test_metal_pieces_stay_on_the_company_row(self):
		rows = self.rows(
			_fg(7.982, pcs=1), {CG: _lane(0.12, 0), REG: _lane(7.862, 7000.0)}
		)
		self.assertEqual({r["inventory_type"]: r["pcs"] for r in rows}, {REG: 1, CG: 0})

	def test_stone_pieces_follow_the_entrys_pieces_and_are_conserved(self):
		rows = self.rows(
			_fg(0.3, pcs=10, item=DIAMOND),
			{CG: _lane(0.09, 0.0, pcs=3), REG: _lane(0.21, 0.0, pcs=7)},
		)
		by_lane = {r["inventory_type"]: r for r in rows}
		self.assertEqual(by_lane[CG]["pcs"], 3)
		self.assertEqual(by_lane[REG]["pcs"], 7)
		self.assertEqual(by_lane[CG]["qty"], 0.09)
		self.assertEqual(by_lane[REG]["qty"], 0.21)

	def test_a_customer_share_that_rounds_to_nothing_leaves_one_company_row(self):
		rows = self.rows(_fg(7.982), {CG: _lane(0.0001, 0), REG: _lane(7.9819, 7000.0)})
		self.assertEqual(
			[(r["inventory_type"], r["qty"]) for r in rows], [(REG, 7.982)]
		)


class TestSingleLaneIsUnchanged(_SplitCase):
	def test_only_company_stock_is_one_regular_row(self):
		"""B2."""
		rows = self.rows(_fg(7.982, pcs=1), {REG: _lane(7.982, 7000.0)}, {GOLD: 7000.0})
		self.assertEqual(len(rows), 1)
		self.assertEqual(rows[0]["inventory_type"], REG)
		self.assertEqual(
			(rows[0]["qty"], rows[0]["pcs"], rows[0]["rate"]), (7.982, 1, 7000.0)
		)

	def test_only_customer_goods_is_one_customer_row(self):
		"""B3."""
		rows = self.rows(_fg(6.106), {CG: _lane(6.106, 0.0)}, {GOLD: 0.0})
		self.assertEqual([(r["inventory_type"], r["qty"]) for r in rows], [(CG, 6.106)])

	def test_an_item_the_entry_did_not_consume_keeps_no_inventory_type(self):
		rows = self.rows(_fg(1.0), None)
		self.assertEqual(len(rows), 1)
		self.assertIsNone(rows[0]["inventory_type"])
		self.assertEqual(rows[0]["rate"], 0)


class TestSnCreatorBuildsFromTheSplit(TestCase):
	def test_create_finished_goods_bom_uses_the_lane_split(self):
		"""The SNC branch must build its data rows through ``_snc_fg_data_rows``."""
		source = inspect.getsource(mop_module.create_finished_goods_bom)
		self.assertIn("_snc_fg_data_rows(", source)
		self.assertNotIn("se_inv_map.get(d.row_material)", source)
