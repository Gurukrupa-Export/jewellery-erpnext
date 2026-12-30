# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""Stock Reconciliation enhancements: Item Group summary (with pure weight), positive / negative
difference, pure weight, the pending-transit submit block, multi-item Get Items, the employee
warehouse fetch, the department default and the child reconciliation auto-submit.

Pure-logic: every read the code makes is answered by keyed stubs; nothing touches the database
and nothing is written.
"""

import json
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.utils import flt

from jewellery_erpnext import hooks
from jewellery_erpnext.jewellery_erpnext.customization.stock_reconciliation import (
	stock_reonciliation as sr,
)

SR_PATH = "jewellery_erpnext.jewellery_erpnext.customization.stock_reconciliation.stock_reonciliation"

# 22KT gold and a finding at the same touch; diamonds / gemstones have no purity.
PURITY = {"M-G-22KT-91.75-Y": 91.75, "F-G-22KT-91.75-Y-CHAIN": 91.75}


def _system_settings(key=None, *args, **kwargs):
	return {"rounding_method": "Banker's Rounding", "time_zone": "Asia/Kolkata"}.get(
		key
	)


def _row(**values):
	return frappe._dict(values)


class _Meta:
	def __init__(self, fields):
		self.fields = set(fields)

	def has_field(self, fieldname):
		return fieldname in self.fields


class _Doc(SimpleNamespace):
	"""Just enough of a Stock Reconciliation for the hooks."""

	def get(self, key, default=None):
		return getattr(self, key, default)

	def set(self, key, value):
		setattr(self, key, [frappe._dict(v) for v in value])


SR_FIELDS = (
	"custom_item_group_summary",
	"custom_grand_total_gram",
	"custom_positive_difference_qty",
	"custom_negative_difference_qty",
)


class _Base(unittest.TestCase):
	def setUp(self):
		self.stack = ExitStack()
		self.addCleanup(self.stack.close)
		self.stack.enter_context(
			patch.object(frappe, "get_system_settings", side_effect=_system_settings)
		)
		self.assertEqual(
			flt(1.0, 3), 1.0, "flt(x, 3) is zeroing -- the harness cannot fail"
		)


class TestItemGroupSummary(_Base):
	def test_client_example_in_grams(self):
		rows = [
			_row(item_code="D1", item_group="Diamond - V", stock_uom="Gram", qty=150),
			_row(item_code="G1", item_group="Gemstone - V", stock_uom="Gram", qty=80),
			_row(item_code="M1", item_group="Metal - V", stock_uom="Gram", qty=250),
			_row(item_code="F1", item_group="Finding - V", stock_uom="Gram", qty=120),
		]
		summary, grand_total = sr.build_item_group_summary(rows)
		self.assertEqual(grand_total, 600)
		self.assertEqual(
			{r["item_group"]: r["total_qty"] for r in summary},
			{
				"Diamond - V": 150,
				"Gemstone - V": 80,
				"Metal - V": 250,
				"Finding - V": 120,
			},
		)

	def test_carat_converts_at_one_fifth(self):
		rows = [
			_row(item_code="D1", item_group="Diamond - V", stock_uom="Carat", qty=100),
			_row(item_code="D2", item_group="Diamond - V", stock_uom="Carat", qty=50),
			_row(item_code="M1", item_group="Metal - V", stock_uom="Gram", qty=250),
		]
		summary, grand_total = sr.build_item_group_summary(rows)
		diamond = next(r for r in summary if r["item_group"] == "Diamond - V")
		self.assertEqual(diamond["total_qty"], 150)
		self.assertEqual(diamond["total_qty_in_gram"], 30)  # 150 ct x 0.2
		self.assertEqual(grand_total, 280)

	def test_rows_without_item_and_unconvertible_uoms(self):
		rows = [
			_row(item_code=None, custom_manufacturing_work_order="MWO-1", qty=5),
			_row(
				item_code="T1", item_group="Tools & Accessories", stock_uom="Nos", qty=3
			),
			_row(item_code="M1", item_group="Metal - V", stock_uom="Gram", qty=10),
		]
		summary, grand_total = sr.build_item_group_summary(rows)
		self.assertEqual(len(summary), 2)
		tools = next(r for r in summary if r["uom"] == "Nos")
		self.assertEqual((tools["total_qty"], tools["total_qty_in_gram"]), (3, 0))
		self.assertEqual(grand_total, 10)

	def test_pure_weight_for_metal_and_finding_only(self):
		purities = {"M1": 91.75, "M2": 91.75, "F1": 75, "A1": 100}
		rows = [
			_row(item_code="M1", item_group="Metal - V", stock_uom="Gram", qty=10),
			_row(item_code="M2", item_group="Metal - V", stock_uom="Gram", qty=2),
			_row(item_code="F1", item_group="Finding - V", stock_uom="Gram", qty=4),
			# Alloy items are metal-family variants with a purity, but the group stays empty.
			_row(item_code="A1", item_group="Alloy", stock_uom="Gram", qty=3),
			_row(item_code="D1", item_group="Diamond - V", stock_uom="Carat", qty=5),
		]
		summary, _grand_total = sr.build_item_group_summary(rows, purities)
		self.assertEqual(
			{r["item_group"]: r["pure_weight"] for r in summary},
			{
				"Metal - V": "11.010",  # (10 + 2) g x 91.75 %
				"Finding - V": "3.000",  # 4 g x 75 %
				"Alloy": "",
				"Diamond - V": "",
			},
		)

	def test_unused_loose_material_gets_a_pure_weight(self):
		# MAT-RECO-2026-00010 (gkexport-dummy-v16), third summary row.
		item = "Metal Unused/Loose Material-G-22KT-91.75-Y"
		rows = [
			_row(
				item_code=item,
				item_group="Metal Unused/Loose Material - V",
				stock_uom="Gram",
				qty=3.016,
			)
		]
		summary, _grand_total = sr.build_item_group_summary(rows, {item: 91.75})
		self.assertEqual(summary[0]["pure_weight"], "2.767")  # 3.016 g x 91.75 %

	def test_group_pure_weight_is_rounded_once_not_per_row(self):
		# MAT-RECO-2026-00020 (gkexport-dummy-v16): 646 Finding rows, many tiny. Rounding each
		# row (0.003 g x 91.75% = 0.00275 -> 0.003) and summing drifted the group total.
		item = "F-G-22KT-91.75-Y-CHAIN"
		rows = [
			_row(item_code=item, item_group="Finding - V", stock_uom="Gram", qty=0.003)
			for _ in range(645)
		]
		rows.append(
			_row(
				item_code=item, item_group="Finding - V", stock_uom="Gram", qty=3395.604
			)
		)
		summary, _grand_total = sr.build_item_group_summary(rows, {item: 91.75})
		self.assertEqual(summary[0]["total_qty"], 3397.539)
		self.assertEqual(summary[0]["pure_weight"], "3117.242")  # 3397.539 x 91.75%

	def test_tiny_rows_round_once(self):
		item = "F-G-22KT-91.75-Y-CHAIN"
		rows = [
			_row(item_code=item, item_group="Finding - V", stock_uom="Gram", qty=0.003)
			for _ in range(3)
		]
		summary, _grand_total = sr.build_item_group_summary(rows, {item: 91.75})
		self.assertEqual(
			summary[0]["pure_weight"], "0.008"
		)  # 0.009 g x 91.75%, not 3 x 0.003

	def test_pure_weight_without_purities(self):
		rows = [_row(item_code="M1", item_group="Metal - V", stock_uom="Gram", qty=10)]
		summary, _grand_total = sr.build_item_group_summary(rows)
		self.assertEqual(summary[0]["pure_weight"], "")


class TestPurityItems(_Base):
	"""Every item with a metal purity gets a pure weight, except Alloy."""

	ITEMS = {
		"M-G-22KT-91.75-Y": ("Metal - V", 91.75),
		"F-G-22KT-91.75-Y-CHAIN": ("Finding - V", 91.75),
		# template "Metal Unused/Loose Material", not M/ML/F/FL
		"Metal Unused/Loose Material-G-22KT-91.75-Y": (
			"Metal Unused/Loose Material - V",
			91.75,
		),
		"Finding Unused/Loose Material-G-22KT-91.75-Y": (
			"Finding Unused/Loose Material - V",
			91.75,
		),
		"M-Genia-221": ("Alloy", 92.5),  # an Alloy with a purity stays out
		"D-NT-RO-4": ("Diamond - V", None),  # no Metal Purity
	}

	def _run(self, codes):
		self.looked_up = []

		def fake_purity_of(item_code):
			self.looked_up.append(item_code)
			return self.ITEMS[item_code][1]

		self.stack.enter_context(
			patch.object(
				sr,
				"bulk_map",
				side_effect=lambda dt, names, fields: {
					n: {"item_group": self.ITEMS[n][0]} for n in names
				},
			)
		)
		self.attribute_lookups = []

		def fake_get_all(doctype, filters=None, **kwargs):
			self.assertEqual(doctype, "Item Variant Attribute")
			self.assertEqual(filters["attribute"], "Metal Purity")
			self.attribute_lookups.append(filters["parent"][1])
			return [n for n in filters["parent"][1] if self.ITEMS[n][1] is not None]

		self.stack.enter_context(
			patch.object(frappe, "get_all", side_effect=fake_get_all)
		)
		self.stack.enter_context(patch.object(sr, "prefetch_purity_percentages"))
		self.stack.enter_context(
			patch.object(sr, "purity_of", side_effect=fake_purity_of)
		)
		return sr.purity_items(codes)

	def test_all_purity_items_but_alloy(self):
		self.assertEqual(
			self._run(list(self.ITEMS)),
			{
				"M-G-22KT-91.75-Y": 91.75,
				"F-G-22KT-91.75-Y-CHAIN": 91.75,
				"Metal Unused/Loose Material-G-22KT-91.75-Y": 91.75,
				"Finding Unused/Loose Material-G-22KT-91.75-Y": 91.75,
			},
		)
		self.assertNotIn("M-Genia-221", self.looked_up)  # Alloy is not even looked up
		# one attribute query for all candidates; an item without a Metal Purity (the
		# diamond) never reaches purity_of, whose fallback costs one query per item
		self.assertEqual(len(self.attribute_lookups), 1)
		self.assertNotIn("D-NT-RO-4", self.looked_up)

	def test_items_without_purity_skip_the_purity_lookup(self):
		self.assertEqual(self._run(["D-NT-RO-4"]), {})
		self.assertEqual(self.looked_up, [])

	def test_no_items(self):
		self.assertEqual(self._run(["", None]), {})


class TestDifferenceSummary(_Base):
	def test_client_example(self):
		# Difference = Physical Stock Reconciliation qty (qty) - Stock Reconciliation qty
		# (currenty_qty): positive when more was counted than the books hold.
		rows = [
			_row(item_code="Diamond-001", qty=100, currenty_qty=120),
			_row(item_code="Diamond-002", qty=150, currenty_qty=130),
			_row(item_code="Metal-001", qty=50, currenty_qty=70),
		]
		self.assertEqual(sr.difference_summary(rows), (20, 40))
		self.assertEqual([r.diff_qty for r in rows], [-20, 20, -20])

	def test_no_difference(self):
		rows = [
			_row(item_code="X", currenty_qty=4.5, qty=4.5),
			_row(qty=0, currenty_qty=0),
		]
		self.assertEqual(sr.difference_summary(rows), (0, 0))


class TestSetReconciliationSummaries(_Base):
	def _doc(self):
		return _Doc(
			meta=_Meta(SR_FIELDS),
			items=[
				_row(
					item_code="M-G-22KT-91.75-Y",
					item_group="Metal - V",
					stock_uom="Gram",
					qty=10,
				),
				_row(item_code="DIA-1", item_group=None, stock_uom=None, qty=25),
			],
			custom_stock_comparison=[
				_row(item_code="M-G-22KT-91.75-Y", qty=12, currenty_qty=10),
				_row(item_code="DIA-1", qty=20, currenty_qty=25),
			],
		)

	def _run(self, doc, existing=("custom_pure_weight", "pure_weight")):
		self.stack.enter_context(
			patch.object(
				sr,
				"purity_items",
				side_effect=lambda codes: {c: PURITY[c] for c in codes if c in PURITY},
			)
		)
		self.stack.enter_context(
			patch.object(sr, "_has_field", side_effect=lambda dt, fn: fn in existing)
		)
		self.stack.enter_context(
			patch.object(
				sr,
				"bulk_map",
				return_value={
					"DIA-1": {"item_group": "Diamond - V", "stock_uom": "Carat"}
				},
			)
		)
		sr.set_reconciliation_summaries(doc)

	def test_values(self):
		doc = self._doc()
		self._run(doc)
		metal, diamond = doc.items
		self.assertEqual(metal.custom_pure_weight, 9.175)  # 10 g x 91.75 %
		self.assertEqual(diamond.custom_pure_weight, 0)
		# the header total is gone: the summary rows carry the pure weight
		self.assertFalse(hasattr(doc, "custom_total_pure_weight"))
		self.assertEqual(diamond.item_group, "Diamond - V")  # filled from Item
		self.assertEqual(doc.custom_grand_total_gram, 15)  # 10 g + 25 ct x 0.2
		self.assertEqual(
			{r.item_group: r.pure_weight for r in doc.custom_item_group_summary},
			{"Metal - V": "9.175", "Diamond - V": ""},
		)
		metal_cmp, diamond_cmp = doc.custom_stock_comparison
		# Physical Stock Reconciliation qty - Stock Reconciliation qty: 12 - 10, 20 - 25
		self.assertEqual((metal_cmp.diff_qty, diamond_cmp.diff_qty), (2, -5))
		self.assertEqual(metal_cmp.pure_weight, 1.835)  # 2 g x 91.75 %
		self.assertEqual(diamond_cmp.pure_weight, 0)
		self.assertEqual(doc.custom_positive_difference_qty, 2)
		self.assertEqual(doc.custom_negative_difference_qty, 5)

	def test_unchanged_save_keeps_the_summary_rows(self):
		doc = self._doc()
		self._run(doc)
		first = doc.custom_item_group_summary
		sr.set_reconciliation_summaries(doc)
		self.assertIs(doc.custom_item_group_summary, first)
		doc.items[0].qty = 11
		sr.set_reconciliation_summaries(doc)
		self.assertIsNot(doc.custom_item_group_summary, first)

	def test_site_without_the_new_fields(self):
		doc = self._doc()
		doc.meta = _Meta(())
		self._run(doc, existing=())
		self.assertNotIn("custom_pure_weight", doc.items[0])
		self.assertFalse(hasattr(doc, "custom_item_group_summary"))
		self.assertFalse(hasattr(doc, "custom_positive_difference_qty"))
		# the signed difference is still set: it is an existing Stock Comparison field
		self.assertEqual(doc.custom_stock_comparison[1].diff_qty, -5)


LEGS = [
	# Central RM -> Waxing Transit, not yet received.
	frappe._dict(
		name="MAT-STE-1",
		item_code="M-G-22KT-91.75-Y",
		qty=12.5,
		s_warehouse="Central RM - KGJPL",
		t_warehouse="Waxing Transit - KGJPL",
		source_department="Central - KGJPL",
		transit_department="Waxing - KGJPL",
	),
]


class TestPendingTransit(_Base):
	def _validate(
		self,
		departments_by_warehouse,
		custom_department=None,
		legs=LEGS,
		stock=None,
		items=None,
	):
		doc = _Doc(
			custom_department=custom_department,
			set_warehouse=None,
			items=items
			if items is not None
			else [_row(warehouse=w) for w in departments_by_warehouse],
		)
		self.stock_departments = []

		def fake_transit_stock(departments):
			self.stock_departments.append(set(departments))
			return [
				frappe._dict(r) for r in (stock or []) if r["department"] in departments
			]

		self.stack.enter_context(
			patch.object(
				sr, "get_department_transit_stock", side_effect=fake_transit_stock
			)
		)
		self.stack.enter_context(
			patch.object(
				sr,
				"bulk_map",
				side_effect=lambda dt, names, fields: {
					n: {"department": departments_by_warehouse.get(n)} for n in names
				},
			)
		)
		self.stack.enter_context(
			patch.object(sr, "get_pending_transit_legs", return_value=legs)
		)
		sr.validate_no_pending_transit(doc)

	def test_blocks_the_sending_department(self):
		with self.assertRaises(frappe.ValidationError) as raised:
			self._validate({"Central RM - KGJPL": "Central - KGJPL"})
		message = str(raised.exception)
		self.assertIn(
			"Stock Reconciliation cannot be submitted because a Transit Stock Entry is pending "
			"receipt for this department.",
			message,
		)
		# what is still in transit, so the message is actionable even without a linked receipt
		self.assertIn(
			"MAT-STE-1: M-G-22KT-91.75-Y - 12.5 in Waxing Transit - KGJPL "
			"(sent by Central - KGJPL, to be received by Waxing - KGJPL)",
			message,
		)

	def test_blocks_the_receiving_department(self):
		with self.assertRaises(frappe.ValidationError):
			self._validate({"Waxing RM - KGJPL": "Waxing - KGJPL"})

	def test_blocks_through_custom_department(self):
		with self.assertRaises(frappe.ValidationError):
			self._validate({}, custom_department="Waxing - KGJPL")

	def test_other_department_passes(self):
		self._validate({"Casting RM - KGJPL": "Casting - KGJPL"})

	def test_passes_once_received(self):
		self._validate({"Central RM - KGJPL": "Central - KGJPL"}, legs=[])

	def test_same_entry_item_and_warehouse_is_one_summed_line(self):
		# MAT-STE-71434 posted one ledger line per batch row (0.009, 0.019, ...).
		legs = [frappe._dict(LEGS[0], qty=q) for q in (0.009, 0.019, 0.972)]
		with self.assertRaises(frappe.ValidationError) as raised:
			self._validate({"Central RM - KGJPL": "Central - KGJPL"}, legs=legs)
		message = str(raised.exception)
		self.assertEqual(message.count("MAT-STE-1:"), 1)
		self.assertIn("M-G-22KT-91.75-Y - 1.0 in Waxing Transit - KGJPL", message)

	def test_both_directions_in_one_message(self):
		legs = [
			LEGS[0],  # Central sent to Waxing, not yet received
			frappe._dict(
				name="MAT-STE-2",
				item_code="F-G-22KT-91.75-Y-CHAIN",
				qty=3,
				s_warehouse="Casting RM - KGJPL",
				t_warehouse="Central Transit - KGJPL",
				source_department="Casting - KGJPL",
				transit_department="Central - KGJPL",
			),  # Casting sent to Central, Central has not received it
		]
		with self.assertRaises(frappe.ValidationError) as raised:
			self._validate({"Central RM - KGJPL": "Central - KGJPL"}, legs=legs)
		message = str(raised.exception)
		self.assertIn(
			"(sent by Central - KGJPL, to be received by Waxing - KGJPL)", message
		)
		self.assertIn(
			"(sent by Casting - KGJPL, to be received by Central - KGJPL)", message
		)

	# -- rule 2: anything in the department's own transit warehouse -------------------------------

	WAXING_TRANSIT = {
		"item_code": "M-G-22KT-91.75-Y",
		"warehouse": "Waxing Transit - KGJPL",
		"department": "Waxing - KGJPL",
		"actual_qty": 74.04,
	}

	def test_own_transit_stock_refuses_even_if_the_item_is_not_listed(self):
		# Model Making -> Waxing Transit: the Waxing reconciliation lists other items only.
		with self.assertRaises(frappe.ValidationError) as raised:
			self._validate(
				{"Waxing RM - KGJPL": "Waxing - KGJPL"},
				legs=[],
				stock=[self.WAXING_TRANSIT],
				items=[_row(item_code="F-OTHER", warehouse="Waxing RM - KGJPL")],
			)
		self.assertIn(
			"M-G-22KT-91.75-Y - 74.04 in Waxing Transit - KGJPL "
			"(to be received by Waxing - KGJPL)",
			str(raised.exception),
		)

	def test_work_order_reconciliation_without_item_codes_is_refused(self):
		with self.assertRaises(frappe.ValidationError):
			self._validate(
				{},
				custom_department="Waxing - KGJPL",
				legs=[],
				stock=[self.WAXING_TRANSIT],
				items=[_row(custom_manufacturing_work_order="MWO-1", warehouse=None)],
			)

	def test_department_from_a_row_warehouse_counts(self):
		with self.assertRaises(frappe.ValidationError):
			self._validate(
				{"Waxing RM - KGJPL": "Waxing - KGJPL"},
				legs=[],
				stock=[self.WAXING_TRANSIT],
			)
		self.assertIn("Waxing - KGJPL", self.stock_departments[0])

	def test_other_departments_transit_stock_does_not_refuse(self):
		self._validate(
			{"Casting RM - KGJPL": "Casting - KGJPL"},
			legs=[],
			stock=[self.WAXING_TRANSIT],
		)

	def test_stock_explained_by_a_listed_entry_is_not_listed_twice(self):
		# LEGS: MAT-STE-1 put 12.5 of M-G-22KT-91.75-Y into Waxing Transit (sent by Central).
		stock = [dict(self.WAXING_TRANSIT, actual_qty=12.5)]
		with self.assertRaises(frappe.ValidationError) as raised:
			self._validate({"Waxing RM - KGJPL": "Waxing - KGJPL"}, stock=stock)
		message = str(raised.exception)
		self.assertIn("MAT-STE-1:", message)
		self.assertEqual(message.count("M-G-22KT-91.75-Y"), 1)

	def test_remainder_beyond_the_listed_entry_is_listed_once(self):
		stock = [dict(self.WAXING_TRANSIT, actual_qty=20.0)]
		with self.assertRaises(frappe.ValidationError) as raised:
			self._validate({"Waxing RM - KGJPL": "Waxing - KGJPL"}, stock=stock)
		message = str(raised.exception)
		self.assertIn("MAT-STE-1: M-G-22KT-91.75-Y - 12.5", message)
		self.assertIn(
			"M-G-22KT-91.75-Y - 7.5 in Waxing Transit - KGJPL (to be received by Waxing - KGJPL)",
			message,
		)

	def test_nothing_in_transit_saves(self):
		self._validate({"Waxing RM - KGJPL": "Waxing - KGJPL"}, legs=[], stock=[])

	# -- received by Department IR, waiting for the MOP EOD sync to post it -----------------------

	PRE_POLISH_LEG = frappe._dict(
		name="MAT-STE-131548",  # the EOD entry of 21 Dec 19:00
		item_code="M-G-22KT-91.75-Y",
		qty=12.181,
		s_warehouse="Assembly WIP WH 13 - KGJPL",
		t_warehouse="Pre Polish Transit - KGJPL",
		source_department="Assembly - KGJPL",
		transit_department="Pre Polish - KGJPL",
		manufacturing_operation="MOP-RX020K",
	)
	PRE_POLISH_STOCK = {
		"item_code": "M-G-22KT-91.75-Y",
		"warehouse": "Pre Polish Transit - KGJPL",
		"department": "Pre Polish - KGJPL",
		"actual_qty": 12.181,
	}
	# Department-IR Receive at 19:32: Pre Polish Transit -> Pre Polish WO, not yet synced
	RECEIVED_LOG = frappe._dict(
		manufacturing_operation="MOP-RX020K",
		from_warehouse="Pre Polish Transit - KGJPL",
		to_warehouse="Pre Polish WO - KGJPL",
	)

	def _validate_pre_polish(self, mop_logs, stock=None):
		self.mop_log_filters = []

		def fake_get_all(doctype, filters=None, fields=None, **kwargs):
			self.assertEqual(doctype, "MOP Log")
			self.mop_log_filters.append(filters)
			return mop_logs

		self.stack.enter_context(
			patch.object(sr.frappe, "get_all", side_effect=fake_get_all)
		)
		self._validate(
			{"Pre Polish WO - KGJPL": "Pre Polish - KGJPL"},
			legs=[self.PRE_POLISH_LEG],
			stock=[stock or self.PRE_POLISH_STOCK],
		)

	def test_received_and_waiting_for_eod_saves(self):
		self._validate_pre_polish([self.RECEIVED_LOG])
		# only unsynced, live logs out of the leg's own transit warehouse count
		self.assertEqual(
			self.mop_log_filters,
			[
				{
					"manufacturing_operation": ["in", ["MOP-RX020K"]],
					"from_warehouse": ["in", ["Pre Polish Transit - KGJPL"]],
					"is_synced": 0,
					"is_cancelled": 0,
				}
			],
		)

	def test_not_received_yet_refuses(self):
		with self.assertRaises(frappe.ValidationError) as raised:
			self._validate_pre_polish([])
		self.assertIn(
			"MAT-STE-131548: M-G-22KT-91.75-Y - 12.181 in Pre Polish Transit - KGJPL",
			str(raised.exception),
		)

	def test_a_log_that_stays_in_transit_is_not_a_receive(self):
		with self.assertRaises(frappe.ValidationError):
			self._validate_pre_polish(
				[
					frappe._dict(
						self.RECEIVED_LOG, to_warehouse="Pre Polish Transit - KGJPL"
					)
				]
			)

	def test_receive_of_another_operation_does_not_excuse_the_leg(self):
		with self.assertRaises(frappe.ValidationError):
			self._validate_pre_polish(
				[frappe._dict(self.RECEIVED_LOG, manufacturing_operation="MOP-OTHER")]
			)

	def test_transit_stock_beyond_the_received_leg_still_refuses(self):
		stock = dict(self.PRE_POLISH_STOCK, actual_qty=20.0)
		with self.assertRaises(frappe.ValidationError) as raised:
			self._validate_pre_polish([self.RECEIVED_LOG], stock=stock)
		message = str(raised.exception)
		self.assertNotIn("MAT-STE-131548", message)
		self.assertIn(
			"M-G-22KT-91.75-Y - 7.819 in Pre Polish Transit - KGJPL "
			"(to be received by Pre Polish - KGJPL)",
			message,
		)

	def test_legs_without_an_operation_skip_the_mop_log_read(self):
		with patch.object(sr.frappe, "get_all") as get_all:
			self.assertEqual(sr.received_awaiting_eod(LEGS), set())
		get_all.assert_not_called()

	def test_hook_is_wired_on_save(self):
		events = hooks.doc_events["Stock Reconciliation"]
		validate = events["validate"]
		self.assertIn(f"{SR_PATH}.validate_no_pending_transit", validate)
		# the Department is filled first, so the check knows which department to look at
		self.assertLess(
			validate.index(f"{SR_PATH}.set_department_from_employee"),
			validate.index(f"{SR_PATH}.validate_no_pending_transit"),
		)
		self.assertNotIn(
			f"{SR_PATH}.validate_no_pending_transit", events["before_submit"]
		)
		# the narrower own-transit check (items on the reconciliation only) is gone
		self.assertNotIn(f"{SR_PATH}.validate_transit_warehouse_empty", validate)
		self.assertIn(f"{SR_PATH}.set_reconciliation_summaries", validate)


class TestGetItemsForReconciliation(_Base):
	ARGS = {
		"warehouse": "Central RM - KGJPL",
		"posting_date": "2026-11-17",
		"posting_time": "10:00:00",
		"company": "KG GK Jewellers Private Limited",
	}

	def _calls(self, **kwargs):
		calls = []

		def fake_get_items(**args):
			self.ignore_empty_stock = args["ignore_empty_stock"]
			calls.append(args.get("item_code"))
			return [
				{
					"item_code": args.get("item_code") or "ALL",
					"warehouse": args["warehouse"],
				}
			]

		self.stack.enter_context(
			patch.object(sr, "erpnext_get_items", side_effect=fake_get_items)
		)
		rows = sr.get_items_for_reconciliation(**self.ARGS, **kwargs)
		return calls, rows

	def test_selected_items_once_each(self):
		calls, rows = self._calls(item_codes='["M1", "F1", "M1"]')
		self.assertEqual(calls, ["M1", "F1"])
		self.assertEqual([r["item_code"] for r in rows], ["M1", "F1"])

	def test_select_all_is_one_call_for_the_warehouse(self):
		calls, _rows = self._calls(item_codes=["M1"], select_all=1)
		self.assertEqual(calls, [None])

	def test_ignore_empty_stock_defaults_on(self):
		self._calls(item_codes=["M1"])
		self.assertEqual(self.ignore_empty_stock, 1)

	def test_ignore_empty_stock_can_be_unticked(self):
		self._calls(item_codes=["M1"], ignore_empty_stock="0")
		self.assertEqual(self.ignore_empty_stock, 0)

	def test_nothing_selected(self):
		with self.assertRaises(frappe.ValidationError):
			self._calls(item_codes="[]")


class TestEmployeeParentWarehouses(_Base):
	"""Employee Raw Material: the department's parent (group) warehouses and their children."""

	def _get_list(self, result):
		self.list_calls = []

		def fake_get_list(doctype, filters=None, **kwargs):
			self.list_calls.append((doctype, filters, kwargs))
			return result

		self.stack.enter_context(
			patch.object(frappe, "get_list", side_effect=fake_get_list)
		)

	def test_parents_are_the_departments_group_warehouses(self):
		self.stack.enter_context(patch.object(sr, "_has_field", return_value=True))
		self._get_list(
			[
				frappe._dict(
					name="Model Filling Raw Material - KGJPL",
					warehouse_name="Model Filling",
				)
			]
		)
		options = sr.get_employee_parent_warehouses(
			"Model Making - KGJPL",
			company="KG GK Jewellers Private Limited",
			txt="Fill",
		)
		self.assertEqual(
			options,
			[
				{
					"value": "Model Filling Raw Material - KGJPL",
					"description": "Model Filling",
				}
			],
		)
		doctype, filters, _kwargs = self.list_calls[0]
		self.assertEqual(doctype, "Warehouse")
		self.assertEqual(
			filters,
			{
				"disabled": 0,
				"is_group": 1,
				"custom_parent_department_warehouse": "Model Making - KGJPL",
				"company": "KG GK Jewellers Private Limited",
				"name": ["like", "%Fill%"],
			},
		)

	def test_no_department_or_field_no_lookup(self):
		self._get_list([])
		self.stack.enter_context(patch.object(sr, "_has_field", return_value=True))
		self.assertEqual(sr.get_employee_parent_warehouses(None), [])
		with patch.object(sr, "_has_field", return_value=False):
			self.assertEqual(
				sr.get_employee_parent_warehouses("Model Making - KGJPL"), []
			)
		self.assertEqual(self.list_calls, [])

	def test_children_are_the_non_group_warehouses_under_the_parents(self):
		self._get_list(["EMP-1 WH", "EMP-2 WH"])
		self.assertEqual(
			sr.child_warehouses('["PARENT-A", "PARENT-B"]'), ["EMP-1 WH", "EMP-2 WH"]
		)
		doctype, filters, kwargs = self.list_calls[0]
		self.assertEqual(doctype, "Warehouse")
		self.assertEqual(
			filters,
			{
				"disabled": 0,
				"is_group": 0,
				"parent_warehouse": ["in", ["PARENT-A", "PARENT-B"]],
			},
		)
		self.assertEqual(kwargs["pluck"], "name")

	def test_no_parents_no_children_lookup(self):
		self._get_list(["EMP-1 WH"])
		self.assertEqual(sr.child_warehouses([]), [])
		self.assertEqual(self.list_calls, [])


class TestEmployeeGetItems(_Base):
	ARGS = {
		"posting_date": "2026-12-11",
		"posting_time": "10:00:00",
		"company": "KG GK Jewellers Private Limited",
	}
	PARENTS = ["Model Filling Raw Material - KGJPL"]
	CHILDREN = ["EMP-1 WH", "EMP-2 WH"]
	# EMP-1 holds M1 only; EMP-2 holds M1 and F1.
	BINS = [("M1", "EMP-1 WH"), ("M1", "EMP-2 WH"), ("F1", "EMP-2 WH")]

	def setUp(self):
		super().setUp()
		self.calls = []
		self.children = list(self.CHILDREN)

		def fake_get_items(**args):
			self.calls.append((args["warehouse"], args.get("item_code")))
			self.ignore_empty_stock = args["ignore_empty_stock"]
			return [
				{
					"item_code": args.get("item_code") or "ALL",
					"warehouse": args["warehouse"],
				}
			]

		def fake_get_all(doctype, filters=None, **kwargs):
			self.assertEqual(doctype, "Bin")
			self.bin_filters = filters
			if kwargs.get("pluck") == "item_code":
				return ["F1", "M1"]
			codes, warehouses = filters["item_code"][1], filters["warehouse"][1]
			return [
				frappe._dict(item_code=i, warehouse=w)
				for i, w in self.BINS
				if i in codes and w in warehouses
			]

		self.stack.enter_context(
			patch.object(sr, "erpnext_get_items", side_effect=fake_get_items)
		)
		self.stack.enter_context(
			patch.object(
				sr, "child_warehouses", side_effect=lambda parents: self.children
			)
		)
		self.stack.enter_context(
			patch.object(frappe, "get_all", side_effect=fake_get_all)
		)

	def _fetch(self, **kwargs):
		return sr.get_items_from_employee_warehouses(
			parent_warehouses=kwargs.pop("parent_warehouses", self.PARENTS),
			**self.ARGS,
			**kwargs,
		)

	def test_select_all_is_item_wise_over_the_children(self):
		# No whole-warehouse get_items: it runs the ~200 s Batch-Wise Balance History report.
		bins = self.stack.enter_context(
			patch.object(sr, "_employee_warehouse_bins", return_value=self.BINS)
		)
		rows = self._fetch(select_all=1)
		bins.assert_called_once_with(self.CHILDREN, 1)
		self.assertEqual(
			self.calls, [("EMP-1 WH", "M1"), ("EMP-2 WH", "M1"), ("EMP-2 WH", "F1")]
		)
		self.assertEqual(
			[r["warehouse"] for r in rows], ["EMP-1 WH", "EMP-2 WH", "EMP-2 WH"]
		)

	def test_select_all_passes_ignore_empty_stock_to_the_bin_lookup(self):
		bins = self.stack.enter_context(
			patch.object(sr, "_employee_warehouse_bins", return_value=[])
		)
		self._fetch(select_all=1, ignore_empty_stock="0")
		bins.assert_called_once_with(self.CHILDREN, 0)

	def test_selected_items_only_where_a_child_holds_them(self):
		self._fetch(item_codes='["M1", "F1", "M1"]', ignore_empty_stock=0)
		self.assertEqual(
			self.calls, [("EMP-1 WH", "M1"), ("EMP-2 WH", "M1"), ("EMP-2 WH", "F1")]
		)
		self.assertEqual(self.ignore_empty_stock, 0)

	def test_no_parent_selected(self):
		with self.assertRaises(frappe.ValidationError):
			self._fetch(parent_warehouses="[]", select_all=1)

	def test_parent_without_children(self):
		self.children = []
		with self.assertRaises(frappe.ValidationError):
			self._fetch(select_all=1)
		self.assertEqual(self.calls, [])

	def test_nothing_selected(self):
		with self.assertRaises(frappe.ValidationError):
			self._fetch(item_codes="[]")

	def test_no_warehouses_no_bin_query(self):
		self.assertEqual(sr._employee_warehouse_bins([], 1), [])

	def _item_list(self, **kwargs):
		self.stack.enter_context(
			patch.object(frappe, "has_permission", return_value=True)
		)
		self.stack.enter_context(patch.object(sr, "bulk_map", return_value={}))
		return sr.get_warehouse_items(txt="1", **kwargs)

	def test_item_list_over_the_children_of_the_parents(self):
		options = self._item_list(parent_warehouses=self.PARENTS)
		self.assertEqual(self.bin_filters["warehouse"], ["in", self.CHILDREN])
		self.assertEqual(self.bin_filters["item_code"], ["like", "%1%"])
		self.assertEqual([o["value"] for o in options], ["F1", "M1"])

	def test_item_list_parents_without_children(self):
		self.children = []
		self.assertEqual(self._item_list(parent_warehouses=self.PARENTS), [])

	def test_master_item_list_is_the_one_warehouse(self):
		self._item_list(warehouse="Model Making RM - KGJPL")
		self.assertEqual(
			self.bin_filters["warehouse"], ["in", ["Model Making RM - KGJPL"]]
		)

	def test_master_fetch_stays_on_its_warehouse(self):
		sr.get_items_for_reconciliation(
			warehouse="Model Making RM - KGJPL", **self.ARGS, select_all=1
		)
		sr.get_items_for_reconciliation(
			warehouse="Model Making RM - KGJPL", **self.ARGS, item_codes=["M1"]
		)
		self.assertEqual(
			self.calls,
			[("Model Making RM - KGJPL", None), ("Model Making RM - KGJPL", "M1")],
		)


class TestDepartmentFromEmployee(_Base):
	def _run(self, doc, department="Model Making - KGJPL"):
		self.lookups = []

		def fake_get_value(doctype, filters=None, fieldname=None, *args, **kwargs):
			self.lookups.append((doctype, filters, fieldname))
			return department

		# The whole frappe.db, not one attribute: the hook only makes this one read.
		with patch.object(frappe, "db", SimpleNamespace(get_value=fake_get_value)):
			sr.set_department_from_employee(doc)

	def test_fills_an_empty_department_from_the_users_employee(self):
		doc = _Doc(meta=_Meta(("custom_department",)), custom_department=None)
		self._run(doc)
		self.assertEqual(doc.custom_department, "Model Making - KGJPL")
		doctype, filters, fieldname = self.lookups[0]
		self.assertEqual((doctype, fieldname), ("Employee", "department"))
		self.assertEqual(filters, {"user_id": frappe.session.user, "status": "Active"})

	def test_keeps_a_department_already_set(self):
		doc = _Doc(
			meta=_Meta(("custom_department",)), custom_department="Waxing - KGJPL"
		)
		self._run(doc)
		self.assertEqual(doc.custom_department, "Waxing - KGJPL")
		self.assertEqual(self.lookups, [])

	def test_user_without_employee_department(self):
		doc = _Doc(meta=_Meta(("custom_department",)), custom_department=None)
		self._run(doc, department=None)
		self.assertIsNone(doc.custom_department)

	def test_site_without_the_field(self):
		doc = _Doc(meta=_Meta(()))
		self._run(doc)
		self.assertFalse(hasattr(doc, "custom_department"))
		self.assertEqual(self.lookups, [])


class _Child(SimpleNamespace):
	def submit(self):
		if self.fail:
			frappe.throw("Item M1 has no warehouse")
		self.submitted.append(self.name)


class TestSubmitChildReconciliations(_Base):
	def _run(self, drafts, failing=()):
		self.submitted, self.filters = [], None
		children = {}

		def fake_get_all(doctype, filters=None, **kwargs):
			self.assertEqual(doctype, "Physical Stock Reconciliation")
			self.filters = filters
			return list(drafts)

		def fake_get_doc(doctype, name):
			children[name] = _Child(
				name=name,
				fail=name in failing,
				submitted=self.submitted,
				flags=frappe._dict(),
			)
			return children[name]

		with ExitStack() as stack:
			stack.enter_context(
				patch.object(frappe, "get_all", side_effect=fake_get_all)
			)
			stack.enter_context(
				patch.object(frappe, "get_doc", side_effect=fake_get_doc)
			)
			sr.submit_child_reconciliations(_Doc(name="MAT-RECO-2026-00008"))
		return children

	def test_submits_every_draft_child(self):
		children = self._run(["CHILD-1", "CHILD-2"])
		self.assertEqual(self.submitted, ["CHILD-1", "CHILD-2"])
		self.assertEqual(
			self.filters,
			{"stock_reconcillation": "MAT-RECO-2026-00008", "docstatus": 0},
		)
		self.assertTrue(all(c.flags.ignore_permissions for c in children.values()))

	def test_no_draft_children(self):
		self._run([])
		self.assertEqual(self.submitted, [])

	def test_a_failing_child_stops_the_submit_and_names_itself(self):
		with self.assertRaises(frappe.ValidationError) as raised:
			self._run(["CHILD-1", "CHILD-2"], failing={"CHILD-1"})
		self.assertIn("CHILD-1", str(raised.exception))
		self.assertIn("Item M1 has no warehouse", str(raised.exception))
		self.assertEqual(self.submitted, [])

	def test_hooks_are_wired(self):
		events = hooks.doc_events["Stock Reconciliation"]
		self.assertEqual(events["on_submit"], f"{SR_PATH}.submit_child_reconciliations")
		self.assertIn(f"{SR_PATH}.set_department_from_employee", events["validate"])


class TestWorkOrderRowsWithoutItemCode(_Base):
	"""A Manufacturing Work Order row may stay without Item Code while the document is a draft."""

	def _reco(self, rows, docstatus=0):
		reco = sr.CustomStockReconciliation.__new__(sr.CustomStockReconciliation)
		reco.__dict__.update(
			doctype="Stock Reconciliation",
			items=[_row(idx=i, **row) for i, row in enumerate(rows, start=1)],
			docstatus=docstatus,
		)
		self.erpnext_calls = []
		for method in ("validate", "on_submit"):
			self.stack.enter_context(
				patch.object(
					sr.StockReconciliation,
					method,
					lambda _self, method=method: self.erpnext_calls.append(method),
				)
			)
		return reco

	def test_draft_with_work_order_rows_saves(self):
		reco = self._reco(
			[
				{"custom_manufacturing_work_order": "MWO-1"},
				{"custom_manufacturing_work_order": "MWO-2"},
			]
		)
		reco.validate()
		self.assertEqual(
			self.erpnext_calls, []
		)  # draft work-order flow skips ERPNext's checks

	def test_normal_row_without_item_code_is_refused(self):
		reco = self._reco([{"item_code": "M1", "warehouse": "W"}, {"warehouse": "W"}])
		with self.assertRaises(frappe.ValidationError) as raised:
			reco.validate()
		self.assertIn("Row #2", str(raised.exception))
		self.assertEqual(self.erpnext_calls, [])

	def test_mixed_document_still_needs_item_code_on_normal_rows(self):
		reco = self._reco(
			[{"custom_manufacturing_work_order": "MWO-1"}, {"warehouse": "W"}]
		)
		with self.assertRaises(frappe.ValidationError):
			reco.validate()

	def test_normal_rows_run_erpnext_validate(self):
		self._reco([{"item_code": "M1", "warehouse": "W"}]).validate()
		self.assertEqual(self.erpnext_calls, ["validate"])

	def test_work_order_reconciliation_submits_as_a_record(self):
		# MAT-RECO-2026-00023: only work-order rows, no Item Code -- nothing to post.
		reco = self._reco([{"custom_manufacturing_work_order": "MWO-1"}], docstatus=1)
		reco.on_submit()
		self.assertEqual(self.erpnext_calls, [])  # no stock ledger / GL

	def test_mixed_submit_without_item_code_is_refused(self):
		reco = self._reco(
			[
				{"custom_manufacturing_work_order": "MWO-1"},
				{"custom_manufacturing_work_order": "MWO-2", "item_code": "M1"},
			],
			docstatus=1,
		)
		with self.assertRaises(frappe.ValidationError):
			reco.on_submit()
		self.assertEqual(self.erpnext_calls, [])

	def test_patch_relaxes_item_code_only_for_work_order_rows(self):
		from jewellery_erpnext.patches import (
			stock_reconciliation_item_code_optional_for_work_orders as item_code_patch,
		)

		setters = []
		self.stack.enter_context(
			patch.object(
				frappe,
				"get_meta",
				return_value=_Meta(("custom_manufacturing_work_order",)),
			)
		)
		self.stack.enter_context(patch.object(frappe, "clear_cache"))
		self.stack.enter_context(
			patch.object(
				item_code_patch,
				"make_property_setter",
				side_effect=lambda *args, **kwargs: setters.append(args[:5]),
			)
		)
		item_code_patch.execute()
		self.assertEqual(
			setters,
			[
				("Stock Reconciliation Item", "item_code", "reqd", "0", "Check"),
				(
					"Stock Reconciliation Item",
					"item_code",
					"mandatory_depends_on",
					"eval:!doc.custom_manufacturing_work_order",
					"Code",
				),
			],
		)

	def test_patch_skips_a_site_without_the_work_order_field(self):
		from jewellery_erpnext.patches import (
			stock_reconciliation_item_code_optional_for_work_orders as item_code_patch,
		)

		self.stack.enter_context(
			patch.object(frappe, "get_meta", return_value=_Meta(()))
		)
		setter = self.stack.enter_context(
			patch.object(item_code_patch, "make_property_setter")
		)
		item_code_patch.execute()
		setter.assert_not_called()


class TestApprovalFailureKeepsPreviousState(_Base):
	"""Approve (workflow -> submit): a failure leaves the parent and its children as they were."""

	WORK_ORDER_ROWS = [
		{"custom_manufacturing_work_order": "MWO-1", "warehouse": "W"},
		{"custom_manufacturing_work_order": "MWO-2", "warehouse": "W"},
	]
	# stock rows plus work-order rows without Item Code: posts stock, so every row needs one
	MIXED_ROWS = WORK_ORDER_ROWS + [{"item_code": "M1", "warehouse": "W"}]
	VERSIONS = [
		json.dumps({"changed": [["workflow_state", "Send For Approval", "Submitted"]]}),
		json.dumps({"changed": [["workflow_state", "Draft", "Send For Approval"]]}),
	]

	def _reco(self, rows, docstatus=0):
		reco = sr.CustomStockReconciliation.__new__(sr.CustomStockReconciliation)
		reco.__dict__.update(
			doctype="Stock Reconciliation",
			name="MAT-RECO-2026-00016",
			items=[_row(idx=i, **row) for i, row in enumerate(rows, start=1)],
			docstatus=docstatus,
			flags=frappe._dict(),
			workflow_state="Submitted",
		)
		self.erpnext_calls = []
		for method in ("validate", "submit", "_submit", "on_submit", "on_cancel"):
			self.stack.enter_context(
				patch.object(
					sr.StockReconciliation,
					method,
					lambda _self, method=method: self.erpnext_calls.append(method),
				)
			)
		return reco

	def test_approve_mixed_without_item_codes_fails_before_anything_is_queued(self):
		reco = self._reco(self.MIXED_ROWS)
		with self.assertRaises(frappe.ValidationError) as raised:
			reco.submit()
		self.assertIn("Row #1 (MWO-1)", str(raised.exception))
		self.assertIn("Row #2 (MWO-2)", str(raised.exception))
		self.assertEqual(
			self.erpnext_calls, []
		)  # ERPNext's submit (save + queue) never ran

	def test_approve_with_item_codes_goes_on(self):
		self._reco([{"item_code": "M1", "warehouse": "W"}]).submit()
		self.assertEqual(self.erpnext_calls, ["submit"])

	def test_submit_validate_gives_a_clear_error_not_a_type_error(self):
		reco = self._reco(self.MIXED_ROWS, docstatus=1)
		with self.assertRaises(frappe.ValidationError):
			reco.validate()
		self.assertEqual(
			self.erpnext_calls, []
		)  # ERPNext's validate_items_exist never ran

	def test_many_missing_rows_are_capped(self):
		rows = [{"custom_manufacturing_work_order": f"MWO-{i}"} for i in range(1, 117)]
		rows.append({"item_code": "M1", "warehouse": "W"})
		with self.assertRaises(frappe.ValidationError) as raised:
			self._reco(rows).submit()
		self.assertIn("... and 106 more", str(raised.exception))

	# -- work-order reconciliation: approved and submitted as a record --------------------------

	def test_is_work_order_reconciliation(self):
		self.assertTrue(self._reco(self.WORK_ORDER_ROWS).is_work_order_reconciliation())
		self.assertFalse(self._reco(self.MIXED_ROWS).is_work_order_reconciliation())
		self.assertFalse(
			self._reco(
				[{"custom_manufacturing_work_order": "MWO-1", "item_code": "M1"}]
			).is_work_order_reconciliation()
		)
		self.assertFalse(
			self._reco([{"warehouse": "W"}]).is_work_order_reconciliation()
		)
		self.assertFalse(self._reco([]).is_work_order_reconciliation())

	def test_approve_work_order_reconciliation_without_item_codes(self):
		# 37 work-order rows, no Item Code (MAT-RECO-2026-00023): approval goes on.
		rows = [
			{
				"custom_manufacturing_work_order": f"MWO-{i}",
				"warehouse": "Pre Polish WO",
			}
			for i in range(1, 38)
		]
		self._reco(rows).submit()
		self.assertEqual(self.erpnext_calls, ["submit"])

	def test_work_order_reconciliation_skips_stock_validate_posting_and_cancel(self):
		reco = self._reco(self.WORK_ORDER_ROWS, docstatus=1)
		reco.validate()
		reco.on_submit()
		reco.on_cancel()
		self.assertEqual(self.erpnext_calls, [])

	def test_normal_reconciliation_posts_and_cancels_through_erpnext(self):
		reco = self._reco([{"item_code": "M1", "warehouse": "W"}], docstatus=1)
		reco.on_submit()
		reco.on_cancel()
		self.assertEqual(self.erpnext_calls, ["on_submit", "on_cancel"])

	# -- the ERPNext background submit is marked; nothing else is -------------------------------

	def test_queued_submit_is_marked_other_actions_are_not(self):
		reco = self._reco([{"item_code": "M1"}])
		calls = []
		with patch.object(
			sr.StockReconciliation,
			"queue_action",
			lambda _self, action, **kwargs: calls.append((action, kwargs)),
		):
			reco.queue_action("submit", timeout=4600)
			reco.queue_action("cancel")
		self.assertEqual(
			calls,
			[("submit", {"timeout": 4600, "restore_on_failure": 1}), ("cancel", {})],
		)

	def _failing(self, reco, error=None):
		def failing_submit(_self):
			raise error or frappe.ValidationError("Items None do not exist")

		self.stack.enter_context(
			patch.object(sr.StockReconciliation, "_submit", failing_submit)
		)

	def test_unmarked_submit_still_raises(self):
		# This request (100 rows or fewer) and Frappe's Submission Queue call _submit() unmarked.
		reco = self._reco([{"item_code": "M1"}])
		self._failing(reco)
		with self.assertRaises(frappe.ValidationError):
			reco._submit()

	# -- the marked background submit fails -----------------------------------------------------

	def _background_failure(
		self, workflow=True, versions=None, set_value_error=None, current="Submitted"
	):
		reco = self._reco(self.WORK_ORDER_ROWS)
		self._failing(reco)
		self.db_calls, self.comments, self.popups, self.notifications, self.logged = (
			[],
			[],
			[],
			[],
			[],
		)

		def set_value(*args, **kwargs):
			if set_value_error:
				raise set_value_error
			self.db_calls.append(("set_value", args, kwargs))

		self.stack.enter_context(
			patch.object(
				frappe,
				"db",
				SimpleNamespace(
					rollback=lambda *a, **k: self.db_calls.append("rollback"),
					commit=lambda *a, **k: self.db_calls.append("commit"),
					get_value=lambda *a, **k: current,
					set_value=set_value,
				),
			)
		)
		self._workflow(workflow)
		self.stack.enter_context(
			patch.object(
				frappe,
				"get_all",
				return_value=self.VERSIONS if versions is None else versions,
			)
		)
		self.stack.enter_context(
			patch.object(
				frappe,
				"publish_realtime",
				side_effect=lambda event, data, user=None: self.popups.append(
					(event, user, data)
				),
			)
		)
		self.stack.enter_context(
			patch.object(
				sr,
				"enqueue_create_notification",
				side_effect=lambda users, doc: self.notifications.append((users, doc)),
			)
		)
		self.stack.enter_context(
			patch.object(
				frappe,
				"log_error",
				side_effect=lambda *a, **k: self.logged.append(k.get("title")),
			)
		)
		reco.add_comment = lambda comment_type, text: self.comments.append(text)
		# the restored state is also shown on its Child Stock Reconcilations
		self.stack.enter_context(patch.object(sr, "_has_field", return_value=True))
		with patch.object(
			frappe, "session", frappe._dict(user="approver@gkexport.com")
		):
			reco._submit(
				restore_on_failure=1
			)  # execute_action -> _submit(**kwargs): no raise
		return reco

	def _workflow(self, workflow=True):
		wf = SimpleNamespace(
			states=[
				SimpleNamespace(state="Draft", doc_status="0"),
				SimpleNamespace(state="Send For Approval", doc_status="0"),
				SimpleNamespace(state="Submitted", doc_status="1"),
				SimpleNamespace(state="Cancelled", doc_status="2"),
			],
			transitions=[
				SimpleNamespace(state="Draft", next_state="Submitted"),
				SimpleNamespace(state="Draft", next_state="Send For Approval"),
				SimpleNamespace(state="Send For Approval", next_state="Submitted"),
				SimpleNamespace(state="Submitted", next_state="Cancelled"),
			],
		)
		self.stack.enter_context(
			patch.object(
				sr,
				"get_workflow_name",
				return_value="Stock Reconciliation" if workflow else None,
			)
		)
		self.stack.enter_context(
			patch.object(sr, "get_workflow_state_field", return_value="workflow_state")
		)
		self.stack.enter_context(
			patch.object(frappe, "get_cached_doc", return_value=wf)
		)
		return wf

	def _restored(self):
		return [
			c for c in self.db_calls if isinstance(c, tuple) and c[0] == "set_value"
		]

	def test_background_failure_restores_comments_and_notifies(self):
		reco = self._background_failure()
		self.assertEqual(self.db_calls[0], "rollback")
		restored = self._restored()
		self.assertEqual(
			restored[0][1],
			(
				"Stock Reconciliation",
				"MAT-RECO-2026-00016",
				"workflow_state",
				"Send For Approval",
			),
		)
		self.assertEqual(restored[0][2], {"update_modified": False})
		self.assertEqual(reco.workflow_state, "Send For Approval")
		self.assertNotIn(
			"commit", self.db_calls
		)  # the job runner commits, not this code
		self.assertTrue(self.comments[0].startswith("Action Failed"))
		# the approver hears about it at once and in the bell
		self.assertEqual(self.popups[0][:2], ("msgprint", "approver@gkexport.com"))
		self.assertIn(
			"MAT-RECO-2026-00016 was not submitted", self.popups[0][2]["message"]
		)
		users, notification = self.notifications[0]
		self.assertEqual(users, "approver@gkexport.com")
		self.assertEqual(notification["document_name"], "MAT-RECO-2026-00016")

	def test_no_matching_version_falls_back_to_the_approval_state(self):
		self._background_failure(
			versions=[json.dumps({"changed": [["posting_time", "a", "b"]]})]
		)
		self.assertEqual(self._restored()[0][1][3], "Send For Approval")

	def test_restore_failing_still_comments_and_notifies(self):
		self._background_failure(set_value_error=RuntimeError("gone away"))
		self.assertEqual(self._restored(), [])
		self.assertEqual(len(self.comments), 1)
		self.assertEqual(len(self.notifications), 1)
		self.assertTrue(
			any("workflow state not restored" in (t or "") for t in self.logged)
		)

	def test_without_workflow_only_comments_and_notifies(self):
		self._background_failure(workflow=False)
		self.assertEqual(self.db_calls, ["rollback"])
		self.assertEqual(len(self.comments), 1)
		self.assertEqual(len(self.notifications), 1)

	def test_state_not_submitted_is_left_alone(self):
		self._background_failure(current="Send For Approval")
		self.assertEqual(self._restored(), [])

	# -- fallback state ---------------------------------------------------------------------------

	def test_fallback_prefers_the_approval_state_over_the_first_state(self):
		wf = self._workflow()
		self.assertEqual(
			sr.fallback_workflow_state(wf, "Submitted"), "Send For Approval"
		)
		wf.transitions = [SimpleNamespace(state="Draft", next_state="Submitted")]
		self.assertEqual(sr.fallback_workflow_state(wf, "Submitted"), "Draft")
		wf.transitions = []
		self.assertEqual(sr.fallback_workflow_state(wf, "Submitted"), "Draft")

	# -- hourly self-heal (worker killed: no code ran) ------------------------------------------

	def _heal(self, stuck, workflow=True):
		self._workflow(workflow)
		self.queries, self.inserted, self.notifications, self.restores = [], [], [], []

		def fake_get_all(doctype, filters=None, **kwargs):
			self.queries.append((doctype, filters))
			return [frappe._dict(r) for r in stuck]

		class _Comment(dict):
			def insert(inner, ignore_permissions=False):
				self.inserted.append(dict(inner))

		self.stack.enter_context(
			patch.object(frappe, "get_all", side_effect=fake_get_all)
		)
		self.stack.enter_context(
			patch.object(frappe, "get_doc", side_effect=lambda d: _Comment(d))
		)
		self.stack.enter_context(
			patch.object(
				sr,
				"restore_workflow_state",
				side_effect=lambda dt, name: self.restores.append(name)
				or ("workflow_state", "Send For Approval"),
			)
		)
		self.stack.enter_context(
			patch.object(
				sr,
				"notify_submit_failure",
				side_effect=lambda dt, name, user, msg: self.notifications.append(
					(name, user)
				),
			)
		)
		sr.heal_stuck_submissions()

	def test_heal_picks_only_old_draft_documents_labelled_submitted(self):
		self._heal(
			[{"name": "MAT-RECO-2026-00016", "modified_by": "mansi_d@gkexport.com"}]
		)
		doctype, filters = self.queries[0]
		self.assertEqual(doctype, "Stock Reconciliation")
		self.assertEqual(filters["docstatus"], 0)
		self.assertEqual(filters["workflow_state"], ["in", ["Submitted"]])
		self.assertEqual(filters["modified"][0], "<")
		self.assertEqual(self.restores, ["MAT-RECO-2026-00016"])
		self.assertIn("Send For Approval", self.inserted[0]["content"])
		self.assertEqual(
			self.notifications, [("MAT-RECO-2026-00016", "mansi_d@gkexport.com")]
		)

	def test_heal_without_workflow_does_nothing(self):
		self._heal([{"name": "X", "modified_by": "u"}], workflow=False)
		self.assertEqual(self.queries, [])
		self.assertEqual(self.restores, [])

	def test_heal_is_scheduled_hourly(self):
		self.assertIn(
			f"{SR_PATH}.heal_stuck_submissions", hooks.scheduler_events["hourly"]
		)


class TestChildItemCodeMandatory(_Base):
	"""Physical Stock Reconciliation: Item Code on every row without a work order (as on the parent)."""

	def _child(self, rows, previous=0):
		from jewellery_erpnext.jewellery_erpnext.doctype.physical_stock_reconciliation.physical_stock_reconciliation import (
			PhysicalStockReconciliation,
		)

		child = PhysicalStockReconciliation.__new__(PhysicalStockReconciliation)
		child.__dict__.update(
			doctype="Physical Stock Reconciliation",
			previous_child_stock_reconciliation=previous,
			items=[_row(idx=i, **row) for i, row in enumerate(rows, start=1)],
		)
		return child

	def test_normal_row_without_item_code_is_refused(self):
		# MAT-CRECO-2026-00014 (gkexport-dummy-v16): row 2 had no Item Code and no work order.
		child = self._child(
			[
				{"item_code": "M-G-22KT-91.75-Y", "qty": 3.148},
				{"item_code": "", "qty": 0.02},
			]
		)
		with self.assertRaises(frappe.ValidationError) as raised:
			child.validate_item_codes()
		self.assertIn("Row #2", str(raised.exception))

	def test_work_order_row_without_item_code_is_allowed(self):
		self._child(
			[{"manufacturing_work_order": "MWO-1", "qty": 1}]
		).validate_item_codes()

	def test_previous_child_reconciliation_is_exempt(self):
		self._child([{"item_code": None, "qty": 1}], previous=1).validate_item_codes()

	def test_form_rule_reads_the_parent_flag_and_the_row_work_order(self):
		import os

		path = os.path.join(
			os.path.dirname(sr.__file__),
			"..",
			"..",
			"doctype",
			"child_stock_reconcilation_item",
			"child_stock_reconcilation_item.json",
		)
		with open(path) as f:
			fields = {d["fieldname"]: d for d in json.load(f)["fields"]}
		self.assertEqual(
			fields["item_code"]["mandatory_depends_on"],
			"eval:!(parent && parent.previous_child_stock_reconciliation) && !doc.manufacturing_work_order",
		)
		self.assertEqual(
			fields["warehouse"]["mandatory_depends_on"],
			# Employee Raw Material (main_slip) children count by parent warehouse: no row warehouse
			"eval:!(parent && (parent.previous_child_stock_reconciliation || parent.main_slip))",
		)


class TestChildReconciliationFollowsParent(_Base):
	"""Physical Stock Reconciliation: linked only to a Draft reconciliation of its department; shows
	(and, on cancel, takes) its Stock Reconciliation's status."""

	def _child_module(self):
		from jewellery_erpnext.jewellery_erpnext.doctype.physical_stock_reconciliation import (
			physical_stock_reconciliation as ch,
		)

		return ch

	def _child(
		self, parent, department="Casting - GEPL", docstatus=0, new=True, changed=True
	):
		ch = self._child_module()
		child = ch.PhysicalStockReconciliation.__new__(ch.PhysicalStockReconciliation)
		child.__dict__.update(
			doctype="Physical Stock Reconciliation",
			stock_reconcillation="MAT-RECO-1",
			department=department,
			docstatus=docstatus,
			items=[],
		)
		child.is_new = lambda: new
		child.has_value_changed = lambda field: changed
		self.stack.enter_context(patch.object(ch, "_has_field", return_value=True))
		self.stack.enter_context(
			patch.object(
				frappe, "db", SimpleNamespace(get_value=lambda *a, **k: parent)
			)
		)
		return child

	@staticmethod
	def _parent(workflow_state="Draft", docstatus=0, department="Casting - GEPL"):
		return frappe._dict(
			workflow_state=workflow_state,
			docstatus=docstatus,
			custom_department=department,
		)

	# -- 1a: Draft, same department -------------------------------------------------------------

	def test_a_draft_of_the_same_department_is_accepted(self):
		child = self._child(self._parent())
		child.validate_stock_reconciliation_link()
		child.set_stock_reconciliation_status()
		self.assertEqual(child.stock_reconciliation_status, "Draft")

	def test_a_reconciliation_waiting_for_approval_is_refused(self):
		with self.assertRaises(frappe.ValidationError) as raised:
			self._child(
				self._parent("Send For Approval")
			).validate_stock_reconciliation_link()
		self.assertIn("Send For Approval", str(raised.exception))

	def test_a_submitted_reconciliation_is_refused(self):
		with self.assertRaises(frappe.ValidationError):
			self._child(
				self._parent("Submitted", 1)
			).validate_stock_reconciliation_link()

	def test_another_departments_reconciliation_is_refused(self):
		with self.assertRaises(frappe.ValidationError) as raised:
			self._child(
				self._parent(department="Waxing - GEPL")
			).validate_stock_reconciliation_link()
		self.assertIn("Waxing - GEPL", str(raised.exception))

	def test_an_unchanged_link_and_a_child_being_submitted_are_not_rechecked(self):
		parent = self._parent("Submitted", 1)
		self._child(
			parent, new=False, changed=False
		).validate_stock_reconciliation_link()
		self._child(parent, docstatus=1).validate_stock_reconciliation_link()

	def test_the_dropdown_offers_only_draft_reconciliations_of_the_department(self):
		calls = []
		self.stack.enter_context(patch.object(sr, "_has_field", return_value=True))
		self.stack.enter_context(
			patch.object(
				frappe,
				"get_list",
				side_effect=lambda dt, **kw: calls.append((dt, kw)) or [],
			)
		)
		# the search-input decorator checks the DocType exists
		self.stack.enter_context(
			patch.object(frappe, "db", SimpleNamespace(exists=lambda *a, **k: True))
		)
		sr.draft_stock_reconciliation_query(
			"Stock Reconciliation",
			"RECO",
			"name",
			0,
			20,
			{"department": "Casting - GEPL"},
		)
		doctype, kwargs = calls[0]
		self.assertEqual(doctype, "Stock Reconciliation")
		self.assertEqual(
			kwargs["filters"],
			{
				"docstatus": 0,
				"workflow_state": "Draft",
				"custom_department": "Casting - GEPL",
			},
		)
		self.assertEqual(kwargs["or_filters"], {"name": ["like", "%RECO%"]})

	# -- 1b: the status follows the parent --------------------------------------------------------

	def test_status_is_the_workflow_state_else_the_docstatus(self):
		self.assertEqual(
			sr.reconciliation_status("Send For Approval", 0), "Send For Approval"
		)
		self.assertEqual(sr.reconciliation_status(None, 0), "Draft")
		self.assertEqual(sr.reconciliation_status("", 1), "Submitted")
		self.assertEqual(sr.reconciliation_status(None, 2), "Cancelled")

	def test_a_cancel_made_in_code_shows_cancelled(self):
		# doc.cancel() skips _validate(), so workflow_state stays "Submitted" with docstatus 2
		self.assertEqual(sr.reconciliation_status("Submitted", 2), "Cancelled")
		self._capture_set_value()
		self.stack.enter_context(patch.object(frappe, "get_all", return_value=[]))
		sr.cancel_child_reconciliations(
			_Doc(name="MAT-RECO-1", workflow_state="Submitted", docstatus=2)
		)
		self.assertEqual(self.writes[0][0][3], "Cancelled")

	def _capture_set_value(self):
		self.writes = []
		self.stack.enter_context(patch.object(sr, "_has_field", return_value=True))
		self.stack.enter_context(
			patch.object(
				frappe,
				"db",
				SimpleNamespace(set_value=lambda *a, **k: self.writes.append((a, k))),
			)
		)

	def test_every_save_pushes_the_status_to_the_children(self):
		self._capture_set_value()
		sr.sync_child_reconciliation_status(
			_Doc(name="MAT-RECO-1", workflow_state="Send For Approval", docstatus=0)
		)
		self.assertEqual(
			self.writes,
			[
				(
					(
						"Physical Stock Reconciliation",
						{"stock_reconcillation": "MAT-RECO-1"},
						"stock_reconciliation_status",
						"Send For Approval",
					),
					{},  # modified moves too: the child's "Last Edited" follows the parent
				)
			],
		)

	def test_cancel_cancels_the_submitted_children_and_shows_cancelled(self):
		self._capture_set_value()
		cancelled, queried = [], []

		class _ChildDoc(SimpleNamespace):
			def cancel(inner):
				cancelled.append(inner.name)

		def fake_get_all(doctype, filters=None, **kwargs):
			queried.append(filters)
			return ["CHILD-1"]

		self.stack.enter_context(
			patch.object(frappe, "get_all", side_effect=fake_get_all)
		)
		self.stack.enter_context(
			patch.object(
				frappe,
				"get_doc",
				side_effect=lambda dt, name: _ChildDoc(name=name, flags=frappe._dict()),
			)
		)
		sr.cancel_child_reconciliations(
			_Doc(name="MAT-RECO-1", workflow_state="Cancelled", docstatus=2)
		)
		self.assertEqual(
			queried, [{"stock_reconcillation": "MAT-RECO-1", "docstatus": 1}]
		)
		self.assertEqual(cancelled, ["CHILD-1"])
		self.assertEqual(self.writes[0][0][3], "Cancelled")

	def test_restoring_the_parents_state_restores_the_childrens(self):
		self.writes = []
		self.stack.enter_context(patch.object(sr, "_has_field", return_value=True))
		wf = SimpleNamespace(
			states=[
				SimpleNamespace(state="Draft", doc_status="0"),
				SimpleNamespace(state="Send For Approval", doc_status="0"),
				SimpleNamespace(state="Submitted", doc_status="1"),
			],
			transitions=[
				SimpleNamespace(state="Send For Approval", next_state="Submitted")
			],
		)
		self.stack.enter_context(
			patch.object(sr, "_workflow", return_value=(wf, "workflow_state"))
		)
		self.stack.enter_context(patch.object(frappe, "get_all", return_value=[]))
		self.stack.enter_context(
			patch.object(
				frappe,
				"db",
				SimpleNamespace(
					get_value=lambda *a, **k: "Submitted",
					set_value=lambda *a, **k: self.writes.append(a),
				),
			)
		)
		sr.restore_workflow_state("Stock Reconciliation", "MAT-RECO-1")
		self.assertEqual(
			[w[0] for w in self.writes],
			["Stock Reconciliation", "Physical Stock Reconciliation"],
		)
		self.assertEqual(self.writes[1][3], "Send For Approval")

	def test_hooks_are_wired(self):
		events = hooks.doc_events["Stock Reconciliation"]
		self.assertIn(f"{SR_PATH}.cancel_child_reconciliations", events["on_cancel"])
		self.assertIn(
			"jewellery_erpnext.customer_subcontracting.customer_gold_fulfilment.reverse_revaluation",
			events["on_cancel"],
		)
		self.assertEqual(
			events["on_update"], f"{SR_PATH}.sync_child_reconciliation_status"
		)
		self.assertEqual(
			events["on_update_after_submit"],
			f"{SR_PATH}.sync_child_reconciliation_status",
		)

	def test_backfill_patch_is_one_update(self):
		from jewellery_erpnext.patches import (
			set_child_stock_reconcilation_status as backfill,
		)

		sql = []
		self.stack.enter_context(
			patch.object(
				frappe,
				"db",
				SimpleNamespace(
					has_column=lambda *a: True, sql=lambda q, *a, **k: sql.append(q)
				),
			)
		)
		backfill.execute()
		self.assertEqual(len(sql), 1)
		self.assertIn("stock_reconciliation_status", sql[0])
		self.assertIn("nullif(s.workflow_state, '')", sql[0])


class TestChildSubmittedWithItsParent(_Base):
	"""The child's own state follows the parent: it cannot be submitted ahead of it, and stays
	editable while the parent waits for approval."""

	_child = TestChildReconciliationFollowsParent._child
	_child_module = TestChildReconciliationFollowsParent._child_module
	_parent = staticmethod(TestChildReconciliationFollowsParent._parent)

	def test_submit_while_the_parent_is_draft_is_refused(self):
		with self.assertRaises(frappe.ValidationError) as raised:
			self._child(self._parent("Draft")).before_submit()
		self.assertIn("(Draft)", str(raised.exception))

	def test_submit_while_the_parent_waits_for_approval_is_refused(self):
		with self.assertRaises(frappe.ValidationError) as raised:
			self._child(self._parent("Send For Approval")).before_submit()
		self.assertIn("(Send For Approval)", str(raised.exception))

	def test_submit_with_the_parent_goes_through(self):
		# submit_child_reconciliations: the parent is already docstatus 1 in the same transaction
		self._child(self._parent("Submitted", 1)).before_submit()

	def test_a_child_without_a_reconciliation_is_not_held(self):
		child = self._child(self._parent("Draft"))
		child.stock_reconcillation = None
		child.before_submit()

	def test_editing_while_waiting_for_approval_keeps_the_state(self):
		child = self._child(self._parent("Send For Approval"), new=False, changed=False)
		child.validate_stock_reconciliation_link()  # the link did not change: not re-checked
		child.set_stock_reconciliation_status()
		self.assertEqual(child.stock_reconciliation_status, "Send For Approval")


def _locked_rows(**overrides):
	"""Two Stock Reconciliation rows; ``overrides`` change the second one."""
	rows = [
		_row(
			name="r1",
			item_code="M-G-22KT-91.75-Y",
			warehouse="W1",
			qty=10.0,
			valuation_rate=5.0,
		),
		_row(name="r2", item_code="D-1", warehouse="W1", qty=2.0, valuation_rate=7.0),
	]
	rows[1].update(overrides)
	return rows


class TestItemsChanged(_Base):
	"""items_changed: only rows added / removed and the user-entered fields count."""

	def _changed(self, new_rows):
		return sr.items_changed(
			_Doc(items=new_rows), _Doc(items=_locked_rows()), sr.LOCKED_ITEM_FIELDS
		)

	def test_the_same_rows_are_unchanged(self):
		self.assertFalse(self._changed(_locked_rows()))

	def test_a_qty_change_counts(self):
		self.assertTrue(self._changed(_locked_rows(qty=3.0)))

	def test_an_item_change_counts(self):
		self.assertTrue(self._changed(_locked_rows(item_code="D-2")))

	def test_an_added_row_counts(self):
		self.assertTrue(
			self._changed(_locked_rows() + [_row(name="r3", item_code="D-3", qty=1.0)])
		)

	def test_a_new_row_replacing_one_counts(self):
		rows = _locked_rows()
		rows[1] = _row(**dict(rows[1], name="new-row-1"))
		self.assertTrue(self._changed(rows))

	def test_a_removed_row_counts(self):
		self.assertTrue(self._changed(_locked_rows()[:1]))

	def test_a_server_computed_field_does_not_count(self):
		self.assertFalse(
			self._changed(_locked_rows(custom_pure_weight=1.835, current_qty=9.0))
		)

	def test_the_same_number_written_differently_is_unchanged(self):
		self.assertFalse(self._changed(_locked_rows(qty="2", valuation_rate=7)))


class TestStockReconciliationItemsLockedInApproval(_Base):
	"""Stock Reconciliation: rows are fixed while it is in Send For Approval."""

	@staticmethod
	def _doc(rows, before_state="Send For Approval", docstatus=0, before=True):
		saved = _Doc(
			name="MAT-RECO-1", workflow_state=before_state, items=_locked_rows()
		)
		doc = _Doc(
			name="MAT-RECO-1",
			workflow_state=before_state,
			docstatus=docstatus,
			items=rows,
		)
		doc.get_doc_before_save = lambda: saved if before else None
		return doc

	def test_a_row_change_in_approval_is_refused(self):
		with self.assertRaises(frappe.ValidationError) as raised:
			sr.validate_items_locked_in_approval(self._doc(_locked_rows(qty=3.0)))
		self.assertIn("Send For Approval", str(raised.exception))
		self.assertIn("MAT-RECO-1", str(raised.exception))

	def test_a_header_only_save_in_approval_goes_through(self):
		doc = self._doc(_locked_rows())
		doc.remarks = "checked"
		sr.validate_items_locked_in_approval(doc)

	def test_the_send_for_approval_transition_goes_through(self):
		# Draft -> Send For Approval: the saved state is still Draft
		doc = self._doc(_locked_rows(qty=3.0), before_state="Draft")
		doc.workflow_state = "Send For Approval"
		sr.validate_items_locked_in_approval(doc)

	def test_approve_goes_through(self):
		sr.validate_items_locked_in_approval(
			self._doc(_locked_rows(qty=3.0), docstatus=1)
		)

	def test_a_draft_stays_editable(self):
		sr.validate_items_locked_in_approval(
			self._doc(_locked_rows(qty=3.0), before_state="Draft")
		)

	def test_a_new_document_goes_through(self):
		sr.validate_items_locked_in_approval(
			self._doc(_locked_rows(qty=3.0), before=False)
		)

	def test_the_hook_runs_before_validate(self):
		events = hooks.doc_events["Stock Reconciliation"]
		before_validate = events["before_validate"]
		if isinstance(before_validate, str):
			before_validate = [before_validate]
		self.assertIn(f"{SR_PATH}.validate_items_locked_in_approval", before_validate)
		# the existing entries are still there
		self.assertIn(f"{SR_PATH}.set_reconciliation_summaries", events["validate"])
		self.assertEqual(events["on_submit"], f"{SR_PATH}.submit_child_reconciliations")
		self.assertIn(f"{SR_PATH}.cancel_child_reconciliations", events["on_cancel"])


class TestChildItemsLockedInApproval(_Base):
	"""Physical Stock Reconciliation: rows are fixed while its Stock Reconciliation is in Send For
	Approval (the status the child showed before the save)."""

	def _child(self, rows, before_status="Send For Approval", docstatus=0, before=True):
		from jewellery_erpnext.jewellery_erpnext.doctype.physical_stock_reconciliation import (
			physical_stock_reconciliation as ch,
		)

		def child_rows(new):
			return [
				_row(
					name=r.name,
					item_code=r.item_code,
					warehouse=r.warehouse,
					qty=r.qty,
					manufacturing_work_order=r.get("manufacturing_work_order"),
					gross_weight=r.get("gross_weight"),
				)
				for r in new
			]

		saved = _Doc(
			stock_reconciliation_status=before_status, items=child_rows(_locked_rows())
		)
		child = ch.PhysicalStockReconciliation.__new__(ch.PhysicalStockReconciliation)
		child.__dict__.update(
			doctype="Physical Stock Reconciliation",
			name="MAT-RECO-2",
			stock_reconcillation="MAT-RECO-1",
			stock_reconciliation_status=before_status,
			docstatus=docstatus,
			items=child_rows(rows),
		)
		child.get_doc_before_save = lambda: saved if before else None
		return child

	def test_a_row_change_in_approval_is_refused(self):
		with self.assertRaises(frappe.ValidationError) as raised:
			self._child(_locked_rows(qty=3.0)).before_validate()
		self.assertIn("MAT-RECO-1", str(raised.exception))

	def test_a_work_order_change_in_approval_is_refused(self):
		with self.assertRaises(frappe.ValidationError):
			self._child(
				_locked_rows(manufacturing_work_order="MWO-1")
			).before_validate()

	def test_an_added_row_in_approval_is_refused(self):
		with self.assertRaises(frappe.ValidationError):
			self._child(
				_locked_rows() + [_row(name="r3", item_code="D-3", qty=1.0)]
			).before_validate()

	def test_a_header_only_save_in_approval_goes_through(self):
		child = self._child(_locked_rows())
		child.remarks = "box 4"
		child.before_validate()

	def test_a_draft_stays_editable(self):
		self._child(_locked_rows(qty=3.0), before_status="Draft").before_validate()

	def test_the_submit_with_its_parent_goes_through(self):
		self._child(_locked_rows(qty=3.0), docstatus=1).before_validate()

	def test_a_new_child_goes_through(self):
		self._child(_locked_rows(qty=3.0), before=False).before_validate()


def _comparison_rows(**overrides):
	"""Two Stock Comparison rows; ``overrides`` change the second one."""
	rows = [
		_row(
			name="c1",
			item_code="M-G-22KT-91.75-Y",
			qty=10.0,
			currenty_qty=9.5,
			diff_qty=0.5,
		),
		_row(
			name="c2",
			item_code="D-1",
			qty=2.0,
			currenty_qty=2.0,
			diff_qty=0.0,
			qty_to_adjust=0,
		),
	]
	rows[1].update(overrides)
	return rows


class TestStockComparisonLockedInApproval(_Base):
	"""Stock Reconciliation: the Stock Comparison rows are fixed in Send For Approval, as Items."""

	def _changed(self, new_rows):
		return sr.items_changed(
			_Doc(custom_stock_comparison=new_rows),
			_Doc(custom_stock_comparison=_comparison_rows()),
			sr.LOCKED_COMPARISON_FIELDS,
			"custom_stock_comparison",
		)

	@staticmethod
	def _doc(comparison, items=None, before_state="Send For Approval", docstatus=0):
		saved = _Doc(
			workflow_state=before_state,
			items=_locked_rows(),
			custom_stock_comparison=_comparison_rows(),
		)
		doc = _Doc(
			name="MAT-RECO-1",
			workflow_state=before_state,
			docstatus=docstatus,
			items=items if items is not None else _locked_rows(),
			custom_stock_comparison=comparison,
		)
		doc.get_doc_before_save = lambda: saved
		return doc

	def test_the_same_comparison_is_unchanged(self):
		self.assertFalse(self._changed(_comparison_rows()))

	def test_a_qty_to_adjust_change_counts(self):
		self.assertTrue(self._changed(_comparison_rows(qty_to_adjust=0.25)))

	def test_a_counted_qty_change_counts(self):
		self.assertTrue(self._changed(_comparison_rows(currenty_qty=1.5)))

	def test_an_added_comparison_row_counts(self):
		self.assertTrue(
			self._changed(_comparison_rows() + [_row(name="c3", item_code="D-3")])
		)

	def test_recomputed_difference_and_pure_weight_do_not_count(self):
		self.assertFalse(
			self._changed(_comparison_rows(diff_qty=-3.0, pure_weight=1.2))
		)

	def test_a_comparison_change_in_approval_is_refused(self):
		with self.assertRaises(frappe.ValidationError) as raised:
			sr.validate_items_locked_in_approval(
				self._doc(_comparison_rows(qty_to_adjust=1))
			)
		self.assertIn("Stock Comparison", str(raised.exception))
		self.assertIn("MAT-RECO-1", str(raised.exception))

	def test_an_items_change_in_approval_still_names_items(self):
		with self.assertRaises(frappe.ValidationError) as raised:
			sr.validate_items_locked_in_approval(
				self._doc(_comparison_rows(), items=_locked_rows(qty=3.0))
			)
		self.assertIn("Items can't be changed", str(raised.exception))

	def test_both_tables_stay_editable_in_draft(self):
		sr.validate_items_locked_in_approval(
			self._doc(
				_comparison_rows(qty_to_adjust=1),
				items=_locked_rows(qty=3.0),
				before_state="Draft",
			)
		)

	def test_approve_goes_through(self):
		sr.validate_items_locked_in_approval(
			self._doc(_comparison_rows(qty_to_adjust=1), docstatus=1)
		)

	def test_the_child_locks_only_its_items(self):
		self.assertEqual(list(sr.LOCKED_CHILD_TABLES), ["items"])
		self.assertEqual(
			list(sr.LOCKED_RECONCILIATION_TABLES), ["items", "custom_stock_comparison"]
		)


class TestNoGroupWarehouseRows(_Base):
	"""A group warehouse on a row (e.g. the Default Warehouse from the employee fetch, copied onto
	a row added later) is refused on save, not left to fail on Approve."""

	GROUPS = {"Casting Employee - KGJPL"}

	def setUp(self):
		super().setUp()
		self.queries = []
		real_get_all = frappe.get_all

		def get_all(doctype, *args, **kwargs):
			if doctype != "Warehouse":
				return real_get_all(doctype, *args, **kwargs)
			self.queries.append(kwargs["filters"])
			names = kwargs["filters"]["name"][1]
			return [name for name in names if name in self.GROUPS]

		self.stack.enter_context(patch.object(frappe, "get_all", side_effect=get_all))

	@staticmethod
	def _doc(*warehouses, work_order=False):
		doc = _Doc(
			items=[
				_row(idx=i, item_code=f"M-{i}", warehouse=wh)
				for i, wh in enumerate(warehouses, start=1)
			]
		)
		doc.is_work_order_reconciliation = lambda: work_order
		return doc

	def test_a_group_warehouse_row_is_refused(self):
		with self.assertRaises(frappe.ValidationError) as raised:
			sr.validate_no_group_warehouse_rows(
				self._doc("Casting RM - KGJPL", "Casting Employee - KGJPL")
			)
		message = str(raised.exception)
		self.assertIn("Row #2", message)
		self.assertIn("Casting Employee - KGJPL", message)
		self.assertNotIn("Row #1", message)

	def test_leaf_warehouses_go_through(self):
		sr.validate_no_group_warehouse_rows(
			self._doc("Casting RM - KGJPL", "Waxing RM - KGJPL")
		)
		self.assertEqual(len(self.queries), 1)  # one read for all rows

	def test_rows_without_a_warehouse_are_not_queried(self):
		sr.validate_no_group_warehouse_rows(self._doc(None, ""))
		self.assertEqual(self.queries, [])

	def test_a_work_order_reconciliation_is_not_checked(self):
		sr.validate_no_group_warehouse_rows(
			self._doc("Casting Employee - KGJPL", work_order=True)
		)
		self.assertEqual(self.queries, [])

	def test_the_hook_runs_on_validate(self):
		validate = hooks.doc_events["Stock Reconciliation"]["validate"]
		self.assertIn(f"{SR_PATH}.validate_no_group_warehouse_rows", validate)
		self.assertLess(
			validate.index(f"{SR_PATH}.validate_department"),
			validate.index(f"{SR_PATH}.validate_no_group_warehouse_rows"),
		)


class TestSyncComparisonFromItems(_Base):
	"""On save, Stock Comparison takes this reconciliation's own quantities from Items; the
	children's side (qty) is kept."""

	@staticmethod
	def _doc(items, comparison, fields=("custom_stock_comparison",)):
		return _Doc(meta=_Meta(fields), items=items, custom_stock_comparison=comparison)

	@staticmethod
	def _by_item(doc):
		return {
			r.item_code or r.custom_manufacturing_work_order: r
			for r in doc.custom_stock_comparison
		}

	def test_items_fill_this_side_and_keep_the_childrens(self):
		doc = self._doc(
			[
				_row(
					item_code="A",
					warehouse="W1",
					qty=4,
					valuation_rate=5,
					custom_gross_weight="1.5",
				),
				_row(
					item_code="A",
					warehouse="W2",
					qty=6,
					valuation_rate=5,
					custom_gross_weight="0.5",
				),
				_row(item_code="B", warehouse="W1", qty=5, valuation_rate=7),
			],
			[_row(item_code="A", qty=8.0, currenty_qty=0.0, qty_to_adjust=0)],
		)
		sr.sync_comparison_from_items(doc)
		rows = self._by_item(doc)
		self.assertEqual(rows["A"].currenty_qty, 10.0)  # 4 + 6 from Items
		self.assertEqual(rows["A"].qty, 8.0)  # the children's count is untouched
		self.assertEqual(rows["A"].gross_weight_in_stock_reconciliation, 2.0)
		self.assertEqual(
			rows["A"].warehouse, "W1"
		)  # empty field filled from the first row
		self.assertEqual(rows["B"].currenty_qty, 5.0)  # new key: a new row
		self.assertEqual(rows["B"].qty, 0.0)

	def test_a_row_that_left_items_is_dropped_unless_counted(self):
		doc = self._doc(
			[_row(item_code="A", qty=1)],
			[
				_row(item_code="A", qty=1.0, currenty_qty=1.0),
				_row(item_code="GONE", qty=0.0, currenty_qty=3.0),
				_row(item_code="COUNTED", qty=2.0, currenty_qty=3.0),
				_row(
					item_code="ADJUSTED", qty=0.0, currenty_qty=3.0, qty_to_adjust=1.0
				),
			],
		)
		sr.sync_comparison_from_items(doc)
		rows = self._by_item(doc)
		self.assertNotIn("GONE", rows)
		self.assertEqual(rows["COUNTED"].currenty_qty, 0.0)
		self.assertEqual(rows["COUNTED"].qty, 2.0)
		self.assertEqual(rows["ADJUSTED"].currenty_qty, 0.0)

	def test_keyed_by_work_order_when_items_have_one(self):
		doc = self._doc(
			[
				_row(item_code=None, custom_manufacturing_work_order="MWO-1", qty=1),
				_row(item_code=None, custom_manufacturing_work_order="MWO-2", qty=1),
			],
			[
				_row(
					item_code=None,
					custom_manufacturing_work_order="MWO-1",
					qty=1.0,
					currenty_qty=0.0,
				)
			],
		)
		sr.sync_comparison_from_items(doc)
		rows = {
			r.custom_manufacturing_work_order: r for r in doc.custom_stock_comparison
		}
		self.assertEqual(set(rows), {"MWO-1", "MWO-2"})
		self.assertEqual(rows["MWO-1"].currenty_qty, 1.0)
		self.assertEqual(rows["MWO-2"].qty, 0.0)

	def test_without_the_table_nothing_happens(self):
		doc = self._doc([_row(item_code="A", qty=1)], [], fields=())
		sr.sync_comparison_from_items(doc)
		self.assertEqual(doc.custom_stock_comparison, [])

	def _sent(self, saved_state, docstatus=0):
		doc = self._doc(
			[_row(item_code="A", qty=5)],
			[
				_row(item_code="A", qty=1.0, currenty_qty=9.0),
				_row(item_code="OLD", qty=0.0, currenty_qty=4.0),
			],
		)
		doc.docstatus = docstatus
		doc.workflow_state = "Send For Approval"
		doc.get_doc_before_save = lambda: _Doc(workflow_state=saved_state)
		sr.sync_comparison_from_items(doc)
		return self._by_item(doc)

	def test_not_rewritten_once_sent_for_approval(self):
		rows = self._sent("Send For Approval")
		self.assertEqual(rows["A"].currenty_qty, 9.0)  # as it was sent
		self.assertIn("OLD", rows)

	def test_the_send_for_approval_save_still_copies_items(self):
		rows = self._sent("Draft")
		self.assertEqual(rows["A"].currenty_qty, 5.0)
		self.assertNotIn("OLD", rows)

	def test_not_rewritten_on_approve(self):
		rows = self._sent("Send For Approval", docstatus=1)
		self.assertEqual(rows["A"].currenty_qty, 9.0)

	def test_rows_are_numbered_one_to_n_in_their_order(self):
		# MAT-RECO-2026-00064: the kept rows showed No. 4, 17, 21, 23 after a drop
		doc = self._doc(
			[
				_row(item_code="A", qty=1),
				_row(item_code="B", qty=1),
				_row(item_code="C", qty=1),
				_row(item_code="D", qty=1),
				_row(item_code="NEW", qty=1),
			],
			[
				_row(idx=1, item_code="GONE", qty=0.0, currenty_qty=3.0),
				_row(idx=4, item_code="A", qty=1.0),
				_row(idx=17, item_code="B", qty=1.0),
				_row(idx=21, item_code="C", qty=1.0),
				_row(idx=23, item_code="D", qty=1.0),
			],
		)
		sr.sync_comparison_from_items(doc)
		self.assertEqual(
			[(r.idx, r.item_code) for r in doc.custom_stock_comparison],
			[(1, "A"), (2, "B"), (3, "C"), (4, "D"), (5, "NEW")],
		)

	def test_a_numbered_table_is_left_as_it_is(self):
		# saved rows (not dicts, like a Document's children)
		rows = [_Doc(idx=1, item_code="A", qty=1.0), _Doc(idx=2, item_code="B", qty=2.0)]
		doc = self._doc([_row(item_code="A", qty=1), _row(item_code="B", qty=2)], rows)
		doc.set = lambda *args: self.fail("an unchanged table is not set again")
		sr.sync_comparison_from_items(doc)
		self.assertIs(doc.custom_stock_comparison, rows)
		self.assertEqual([r.idx for r in rows], [1, 2])


class TestRenumberStockComparisonPatch(_Base):
	"""Stored Stock Comparison rows get 1..n again, in their stored order."""

	def test_renumbers_only_stock_reconciliation_comparison_rows(self):
		from jewellery_erpnext.patches import renumber_stock_comparison_rows as patch_

		calls = []
		self.stack.enter_context(
			patch.object(
				patch_.frappe,
				"db",
				SimpleNamespace(
					table_exists=lambda table: True,
					sql=lambda query, values=None: calls.append((query, values)),
				),
			)
		)
		patch_.execute()
		((query, values),) = calls
		self.assertEqual(
			values, {"parent": "Stock Reconciliation", "field": "custom_stock_comparison"}
		)
		self.assertIn("update `tabStock Comparison` sc", query)
		self.assertIn("partition by parent order by idx, creation, name", query)
		self.assertIn("where sc.idx <> numbered.new_idx", query)  # only changed rows
		self.assertNotIn("modified", query)

	def test_skipped_without_the_table(self):
		from jewellery_erpnext.patches import renumber_stock_comparison_rows as patch_

		self.stack.enter_context(
			patch.object(
				patch_.frappe,
				"db",
				SimpleNamespace(
					table_exists=lambda table: False,
					sql=lambda *a, **k: self.fail("no table, no query"),
				),
			)
		)
		patch_.execute()

	def test_registered_before_the_last_patch(self):
		post = _app_file("patches.txt").split("[post_model_sync]", 1)[1].splitlines()
		names = [line.split(" ", 1)[0] for line in post if line.strip()]
		self.assertIn("jewellery_erpnext.patches.renumber_stock_comparison_rows", names)
		self.assertEqual(names[-1], "jewellery_erpnext.patches.ensure_read_path_indexes")


class _KeyedGetAll:
	"""frappe.get_all stub answering only the given doctypes; everything else (translations)
	goes to the real one."""

	def __init__(self, answers):
		self.answers, self.calls, self.real = answers, [], frappe.get_all

	def __call__(self, doctype, *args, **kwargs):
		if doctype not in self.answers:
			return self.real(doctype, *args, **kwargs)
		self.calls.append((doctype, kwargs))
		return self.answers[doctype](kwargs)


class TestChildReconciliationTotals(_Base):
	"""Get Child Stock Reconcilliation: what every (not cancelled) child counted, as totals."""

	CHILD_ROWS = [
		_row(
			item_code="A",
			manufacturing_work_order="MWO-1",
			warehouse="W",
			valuation_rate=5,
			qty=2.0,
			gross_weight=1.0,
		),
		_row(
			item_code="A",
			manufacturing_work_order="MWO-2",
			warehouse="W",
			valuation_rate=5,
			qty=3.0,
			gross_weight=0.5,
		),
		_row(
			item_code="C",
			manufacturing_work_order="MWO-3",
			warehouse="W",
			valuation_rate=9,
			qty=1.25,
			gross_weight=0,
		),
		_row(
			item_code=None,
			manufacturing_work_order=None,
			warehouse="W",
			valuation_rate=0,
			qty=9.0,
			gross_weight=0,
		),
	]

	def _run(self, by_work_order=0, children=("MAT-CRECO-1", "MAT-CRECO-2")):
		stub = _KeyedGetAll(
			{
				sr.CHILD_RECONCILIATION: lambda kw: list(children),
				"Child Stock Reconcilation Item": lambda kw: [
					frappe._dict(r) for r in self.CHILD_ROWS
				],
			}
		)
		self.stack.enter_context(patch.object(frappe, "get_all", side_effect=stub))
		# children through get_list (permission-checked), their rows through get_all
		self.stack.enter_context(patch.object(frappe, "get_list", side_effect=stub))
		self.stack.enter_context(
			patch.object(frappe, "has_permission", return_value=True)
		)
		return sr.get_child_reconciliation_totals("MAT-RECO-1", by_work_order), stub

	def test_summed_per_item_across_children(self):
		out, stub = self._run()
		self.assertEqual(out["children"], ["MAT-CRECO-1", "MAT-CRECO-2"])
		self.assertEqual(out["rows"]["A"]["qty"], 5.0)
		self.assertEqual(out["rows"]["A"]["gross_weight"], 1.5)
		self.assertEqual(out["rows"]["C"]["qty"], 1.25)
		self.assertNotIn("", out["rows"])  # a row without a key is skipped
		children_filters = stub.calls[0][1]["filters"]
		self.assertEqual(
			children_filters["docstatus"], ["!=", 2]
		)  # cancelled ones left out
		self.assertEqual(children_filters["stock_reconcillation"], "MAT-RECO-1")

	def test_keyed_by_work_order(self):
		out, _stub = self._run(by_work_order=1)
		self.assertEqual(set(out["rows"]), {"MWO-1", "MWO-2", "MWO-3"})
		self.assertEqual(out["rows"]["MWO-2"]["qty"], 3.0)

	def test_no_children_reads_no_rows(self):
		out, stub = self._run(children=())
		self.assertEqual(out, {"children": [], "rows": {}})
		self.assertEqual([c[0] for c in stub.calls], [sr.CHILD_RECONCILIATION])


class TestPurityDifferenceSummary(_Base):
	"""Positive / negative difference per purity (Metal Touch), per item group without one."""

	def _run(self, rows):
		touch = [
			_row(parent="M-22", attribute_value="22KT"),
			_row(parent="F-22", attribute_value="22KT"),
			_row(parent="M-24", attribute_value="24KT"),
		]
		self.stack.enter_context(
			patch.object(
				frappe,
				"get_all",
				side_effect=_KeyedGetAll({"Item Variant Attribute": lambda kw: touch}),
			)
		)
		self.stack.enter_context(
			patch.object(
				sr,
				"bulk_map",
				return_value={
					"M-22": {"item_group": "Metal - V", "stock_uom": "Gram"},
					"F-22": {"item_group": "Finding - V", "stock_uom": "Gram"},
					"M-24": {"item_group": "Metal - V", "stock_uom": "Gram"},
					"D-1": {"item_group": "Diamond - V", "stock_uom": "Carat"},
					"D-2": {"item_group": "Diamond - V", "stock_uom": "Carat"},
				},
			)
		)
		self.stack.enter_context(patch.object(sr, "purity_items", return_value={}))
		return sr.purity_difference_summary(rows)

	def test_split_by_purity_and_sign(self):
		summary = self._run(
			[
				_row(item_code="M-22", diff_qty=2.0),
				_row(item_code="F-22", diff_qty=-0.5),
				_row(item_code="F-22", diff_qty=1.25),
				_row(item_code="M-24", diff_qty=-3.0),
				_row(item_code="D-1", diff_qty=0.4),
				_row(item_code="D-2", diff_qty=-0.1),
				_row(item_code="M-24", diff_qty=0),  # no difference: ignored
			]
		)
		self.assertEqual(
			[
				(
					r["purity"],
					r["uom"],
					r["positive_difference_qty"],
					r["negative_difference_qty"],
				)
				for r in summary
			],
			[
				("22KT", "Gram", 3.25, 0.5),  # metal and finding of one purity together
				("24KT", "Gram", 0.0, 3.0),
				(
					"Diamond - V",
					"Carat",
					0.4,
					0.1,
				),  # no purity: by item group, never mixed with gram
			],
		)

	def test_no_differences_no_rows(self):
		self.assertEqual(self._run([_row(item_code="M-22", diff_qty=0)]), [])


class TestPurityDifferenceWiring(_Base):
	def test_set_on_save_when_the_field_exists(self):
		doc = _Doc(
			meta=_Meta(("custom_purity_difference_summary",)),
			items=[],
			custom_stock_comparison=[_row(item_code="M-22", qty=3.0, currenty_qty=1.0)],
		)
		summary = [
			{
				"purity": "22KT",
				"uom": "Gram",
				"positive_difference_qty": 2.0,
				"negative_difference_qty": 0.0,
			}
		]
		self.stack.enter_context(patch.object(sr, "purity_items", return_value={}))
		self.stack.enter_context(patch.object(sr, "_has_field", return_value=False))
		self.stack.enter_context(
			patch.object(sr, "purity_difference_summary", return_value=summary)
		)
		sr.set_reconciliation_summaries(doc)
		self.assertEqual(doc.custom_purity_difference_summary[0].purity, "22KT")
		self.assertEqual(doc.custom_stock_comparison[0].diff_qty, 2.0)

	def test_patch_is_registered(self):
		import os

		root = os.path.join(os.path.dirname(hooks.__file__))
		with open(os.path.join(root, "patches.txt")) as f:
			patches = f.read()
		post = patches.split("[post_model_sync]", 1)[1]
		self.assertIn(
			"jewellery_erpnext.patches.add_stock_reconciliation_purity_difference", post
		)
		with open(os.path.join(root, "create_test_data.py")) as f:
			self.assertIn("add_stock_reconciliation_purity_difference", f.read())


class TestComparisonWithoutChildren(_Base):
	def test_no_child_yet_rows_filled_without_a_difference(self):
		doc = _Doc(
			meta=_Meta(("custom_stock_comparison", "custom_apply_workflow")),
			name="MAT-RECO-1",
			items=[_row(item_code="A", qty=5), _row(item_code="B", qty=2)],
			custom_stock_comparison=[],
			custom_apply_workflow=0,
		)
		self.stack.enter_context(patch.object(sr, "purity_items", return_value={}))
		self.stack.enter_context(patch.object(sr, "_has_field", return_value=False))
		# no Physical Stock Reconciliation is looked up: the siteless db stub fails on any query
		sr.set_reconciliation_summaries(doc)
		rows = {r.item_code: r for r in doc.custom_stock_comparison}
		self.assertEqual(
			{k: r.currenty_qty for k, r in rows.items()}, {"A": 5.0, "B": 2.0}
		)
		self.assertEqual(
			[r.diff_qty for r in rows.values()], [0.0, 0.0]
		)  # not counted yet
		self.assertEqual(doc.custom_apply_workflow, 0)


class TestNotCountedYet(_Base):
	"""Save fills this reconciliation's side from Items; a row whose child quantity has not been
	fetched yet shows no difference, so the site's "Adjust Qty" script (it reads diff_qty, and
	never clears custom_apply_workflow) does not flag it."""

	def setUp(self):
		super().setUp()
		self.stack.enter_context(patch.object(sr, "purity_items", return_value={}))
		self.stack.enter_context(patch.object(sr, "_has_field", return_value=False))

	@staticmethod
	def _doc(comparison, apply_workflow=0, items=None):
		return _Doc(
			meta=_Meta(("custom_stock_comparison", "custom_apply_workflow")),
			name="MAT-RECO-1",
			items=items if items is not None else [_row(item_code="A", qty=5)],
			custom_stock_comparison=comparison,
			custom_apply_workflow=apply_workflow,
		)

	@staticmethod
	def _adjust_qty(doc):
		"""The site's "Adjust Qty" Server Script, with its tolerance of 0 on kggk."""
		for row in doc.custom_stock_comparison:
			if abs(flt(row.diff_qty)) > 0:
				doc.custom_apply_workflow = 1

	def test_save_before_get_child_fills_this_side_without_a_difference(self):
		doc = self._doc([])
		sr.set_reconciliation_summaries(doc)
		self._adjust_qty(doc)
		(row,) = doc.custom_stock_comparison
		self.assertEqual(row.currenty_qty, 5.0)  # requirement: filled on Save
		self.assertEqual(row.qty, 0.0)
		self.assertFalse(row.child_qty_fetched)
		self.assertEqual(row.diff_qty, 0.0)  # not counted yet
		self.assertEqual(doc.custom_apply_workflow, 0)  # direct Submit still possible

	def test_fetched_zero_is_a_real_difference(self):
		# Get Physical found nothing for A: missing in the physical count (0 - 5)
		doc = self._doc([_row(item_code="A", qty=0.0, currenty_qty=0.0, child_qty_fetched=1)])
		sr.set_reconciliation_summaries(doc)
		self._adjust_qty(doc)
		self.assertEqual(doc.custom_stock_comparison[0].diff_qty, -5.0)
		self.assertEqual(doc.custom_apply_workflow, 1)

	def test_a_typed_child_quantity_counts(self):
		doc = self._doc([_row(item_code="A", qty=3.0, currenty_qty=5.0)])
		sr.set_reconciliation_summaries(doc)
		self.assertEqual(doc.custom_stock_comparison[0].diff_qty, -2.0)  # 3 counted, 5 held

	def test_new_item_after_get_child_is_not_counted_yet(self):
		doc = self._doc(
			[_row(item_code="A", qty=5.0, currenty_qty=5.0, child_qty_fetched=1)],
			items=[_row(item_code="A", qty=5), _row(item_code="B", qty=2)],
		)
		sr.set_reconciliation_summaries(doc)
		rows = {r.item_code: r for r in doc.custom_stock_comparison}
		self.assertEqual(rows["B"].currenty_qty, 2.0)
		self.assertEqual((rows["A"].diff_qty, rows["B"].diff_qty), (0.0, 0.0))

	def test_a_flag_already_set_is_kept(self):
		# matching counts after an earlier difference: still goes through approval, as before
		doc = self._doc(
			[_row(item_code="A", qty=5.0, currenty_qty=2.0, child_qty_fetched=1)],
			apply_workflow=1,
		)
		sr.set_reconciliation_summaries(doc)  # the whole validate summary step
		self.assertEqual(
			doc.custom_stock_comparison[0].diff_qty, 0.0
		)  # counts match now
		self.assertEqual(doc.custom_apply_workflow, 1)

	def test_not_counted_yet_rows_stay_out_of_the_totals(self):
		rows = [
			_row(item_code="A", qty=0.0, currenty_qty=7.0),  # not counted yet
			_row(item_code="B", qty=0.0, currenty_qty=3.0, child_qty_fetched=1),
		]
		self.assertEqual(sr.difference_summary(rows), (0.0, 3.0))


class TestChildQtyFetchedWiring(_Base):
	def test_field_on_stock_comparison(self):
		import os

		path = os.path.join(
			os.path.dirname(hooks.__file__),
			"jewellery_erpnext",
			"doctype",
			"stock_comparison",
			"stock_comparison.json",
		)
		with open(path) as f:
			meta = json.load(f)
		field = next(f for f in meta["fields"] if f["fieldname"] == "child_qty_fetched")
		self.assertEqual((field["fieldtype"], field["hidden"]), ("Check", 1))
		self.assertIn("child_qty_fetched", meta["field_order"])

	def test_patch_runs_before_the_purity_backfill(self):
		import os

		with open(os.path.join(os.path.dirname(hooks.__file__), "patches.txt")) as f:
			post = f.read().split("[post_model_sync]", 1)[1]
		marker = post.index(
			"jewellery_erpnext.patches.set_stock_comparison_child_qty_fetched"
		)
		backfill = post.index(
			"jewellery_erpnext.patches.set_stock_reconciliation_purity_difference"
		)
		self.assertLess(marker, backfill)

	def test_patch_marks_existing_rows(self):
		from jewellery_erpnext.patches import (
			set_stock_comparison_child_qty_fetched as patch_,
		)

		calls = []
		self.stack.enter_context(
			patch.object(
				frappe,
				"db",
				SimpleNamespace(
					table_exists=lambda name: True,
					has_column=lambda dt, col: True,
					set_value=lambda *a, **kw: calls.append((a, kw)),
				),
			)
		)
		patch_.execute()
		((args, kwargs),) = calls
		self.assertEqual(args[0], "Stock Comparison")
		self.assertEqual(
			args[1], {"parenttype": "Stock Reconciliation", "child_qty_fetched": 0}
		)
		self.assertEqual(args[2:], ("child_qty_fetched", 1))
		self.assertFalse(kwargs["update_modified"])


class TestAlloyNeverUnderAMetalPurity(_Base):
	def test_alloy_with_a_metal_touch_stays_under_alloy(self):
		touch = [
			_row(parent="AL-18", attribute_value="18KT"),
			_row(parent="G-18", attribute_value="18KT"),
		]
		self.stack.enter_context(
			patch.object(
				frappe,
				"get_all",
				side_effect=_KeyedGetAll({"Item Variant Attribute": lambda kw: touch}),
			)
		)
		self.stack.enter_context(
			patch.object(
				sr,
				"bulk_map",
				return_value={
					"AL-18": {"item_group": "Alloy", "stock_uom": "Gram"},
					"G-18": {"item_group": "Metal - V", "stock_uom": "Gram"},
				},
			)
		)
		summary = sr.purity_difference_summary(
			[_row(item_code="AL-18", diff_qty=1.0), _row(item_code="G-18", diff_qty=2.0)],
			{"G-18": 75.0},  # purity_items never lists Alloy
		)
		self.assertEqual(
			[
				(r["purity"], r["positive_difference_qty"], r["pure_positive_difference_qty"])
				for r in summary
			],
			[("18KT", 2.0, 1.5), ("Alloy", 1.0, 0.0)],
		)


class TestPurityDifferenceBackfill(_Base):
	"""Existing reconciliations (any state) get the Purity-wise Difference from their stored rows."""

	def test_built_from_stored_rows_without_saving(self):
		from jewellery_erpnext.patches import (
			set_stock_reconciliation_purity_difference as backfill,
		)

		inserted, deleted = [], []
		rows = [
			_row(parent="MAT-RECO-1", item_code="M-22", qty=8.0, currenty_qty=10.0),
			_row(parent="MAT-RECO-1", item_code="F-22", qty=3.0, currenty_qty=2.5),
			_row(parent="MAT-RECO-2", item_code="M-22", qty=1.0, currenty_qty=1.0),
		]

		class _Inserted(SimpleNamespace):
			def db_insert(self):
				inserted.append(vars(self))

		self.stack.enter_context(
			patch.object(
				frappe,
				"db",
				SimpleNamespace(
					table_exists=lambda name: True,
					delete=lambda dt, filters: deleted.append(filters["parent"]),
				),
			)
		)
		self.stack.enter_context(
			patch.object(frappe, "get_meta", return_value=_Meta((backfill.FIELD,)))
		)
		self.stack.enter_context(
			patch.object(
				frappe,
				"get_all",
				side_effect=_KeyedGetAll(
					{"Stock Comparison": lambda kw: [frappe._dict(r) for r in rows]}
				),
			)
		)
		self.stack.enter_context(
			patch.object(frappe, "get_doc", side_effect=lambda d: _Inserted(**d))
		)
		self.stack.enter_context(
			patch.object(
				backfill,
				"purity_difference_summary",
				side_effect=lambda rs: [
					{
						"purity": "22KT",
						"uom": "Gram",
						"positive_difference_qty": sum(
							r.diff_qty for r in rs if r.diff_qty > 0
						),
						"negative_difference_qty": -sum(
							r.diff_qty for r in rs if r.diff_qty < 0
						),
					}
				],
			)
		)
		backfill.execute()
		self.assertEqual(deleted, ["MAT-RECO-1", "MAT-RECO-2"])  # replaced: re-runnable
		first = inserted[0]
		self.assertEqual(
			(first["parent"], first["parentfield"], first["idx"]),
			("MAT-RECO-1", backfill.FIELD, 1),
		)
		# physical - Stock Reconciliation: M-22 8 - 10, F-22 3 - 2.5
		self.assertEqual(
			(first["positive_difference_qty"], first["negative_difference_qty"]),
			(0.5, 2.0),
		)


class TestPurePurityDifference(_Base):
	"""Pure Positive / Negative Qty: each row's difference x its own item's purity %, summed
	exactly per purity and truncated once (24KT pure weight). 22KT +2.650 at 91.75 % -> 2.431."""

	ITEMS = {
		"M-22": {"item_group": "Metal - V", "stock_uom": "Gram"},
		"M-22-916": {"item_group": "Metal - V", "stock_uom": "Gram"},
		"F-22": {"item_group": "Finding - V", "stock_uom": "Gram"},
		"M-24": {"item_group": "Metal - V", "stock_uom": "Gram"},
		"D-1": {"item_group": "Diamond - V", "stock_uom": "Carat"},
	}
	TOUCH = {"M-22": "22KT", "M-22-916": "22KT", "F-22": "22KT", "M-24": "24KT"}
	PURITIES = {"M-22": 91.75, "M-22-916": 91.6, "F-22": 91.75, "M-24": 99.5}

	def setUp(self):
		super().setUp()
		touch = [_row(parent=k, attribute_value=v) for k, v in self.TOUCH.items()]
		self.stack.enter_context(
			patch.object(
				frappe,
				"get_all",
				side_effect=_KeyedGetAll({"Item Variant Attribute": lambda kw: touch}),
			)
		)
		self.stack.enter_context(patch.object(sr, "bulk_map", return_value=self.ITEMS))

	def _by_purity(self, rows, purities=None):
		summary = sr.purity_difference_summary(
			rows, self.PURITIES if purities is None else purities
		)
		return {
			r["purity"]: (
				r["positive_difference_qty"],
				r["pure_positive_difference_qty"],
				r["negative_difference_qty"],
				r["pure_negative_difference_qty"],
			)
			for r in summary
		}

	def test_22kt_positive_as_pure(self):
		self.assertEqual(
			self._by_purity([_row(item_code="M-22", diff_qty=2.65)])["22KT"],
			(2.65, 2.431, 0.0, 0.0),
		)

	def test_negative_is_a_pure_magnitude(self):
		self.assertEqual(
			self._by_purity([_row(item_code="M-24", diff_qty=-3.0)])["24KT"],
			(0.0, 0.0, 3.0, 2.985),
		)

	def test_each_row_uses_its_own_purity(self):
		# 91.75 and 91.6 are both 22KT: 0.9175 + 0.916 = 1.8335 -> 1.833, not 2.0 x 91.75 %
		# (1.835)
		got = self._by_purity(
			[_row(item_code="M-22", diff_qty=1.0), _row(item_code="M-22-916", diff_qty=1.0)]
		)["22KT"]
		self.assertEqual(got[:2], (2.0, 1.833))

	def test_positive_and_negative_kept_apart(self):
		got = self._by_purity(
			[
				_row(item_code="M-22", diff_qty=2.65),
				_row(item_code="F-22", diff_qty=-1.0),
			]
		)["22KT"]
		self.assertEqual(got, (2.65, 2.431, 1.0, 0.917))  # 0.9175 truncated

	def test_a_touch_total_is_truncated_once(self):
		# MAT-RECO-2026-00058: 22KT 2.035 at 91.75 % is 1.8671125 -> 1.867. Rows rounded first
		# gave 0.918 + 0.950 = 1.868.
		got = self._by_purity(
			[_row(item_code="M-22", diff_qty=1.0), _row(item_code="F-22", diff_qty=1.035)]
		)["22KT"]
		self.assertEqual(got[:2], (2.035, 1.867))
		got = self._by_purity(
			[_row(item_code="M-22", diff_qty=-1.0), _row(item_code="F-22", diff_qty=-1.035)]
		)["22KT"]
		self.assertEqual(got[2:], (2.035, 1.867))

	def test_no_metal_purity_has_no_pure_weight(self):
		self.assertEqual(
			self._by_purity([_row(item_code="D-1", diff_qty=0.4)])["Diamond - V"],
			(0.4, 0.0, 0.0, 0.0),
		)

	def test_purities_read_when_not_given(self):
		# the backfill patch calls it with the rows only
		with patch.object(sr, "purity_items", return_value=self.PURITIES) as read:
			summary = sr.purity_difference_summary([_row(item_code="M-22", diff_qty=2.65)])
		read.assert_called_once_with(["M-22"])
		self.assertEqual(summary[0]["pure_positive_difference_qty"], 2.431)

	def test_purities_given_are_not_read_again(self):
		with patch.object(sr, "purity_items") as read:
			sr.purity_difference_summary([_row(item_code="M-22", diff_qty=2.65)], self.PURITIES)
		read.assert_not_called()


class TestPurePurityDifferenceWiring(_Base):
	def test_save_passes_the_purities_it_read(self):
		doc = _Doc(
			meta=_Meta(("custom_purity_difference_summary",)),
			items=[],
			custom_stock_comparison=[
				_row(item_code="M-22", qty=1.0, currenty_qty=3.65, child_qty_fetched=1)
			],
		)
		purities = {"M-22": 91.75}
		self.stack.enter_context(patch.object(sr, "purity_items", return_value=purities))
		self.stack.enter_context(patch.object(sr, "_has_field", return_value=False))
		with patch.object(sr, "purity_difference_summary", return_value=[]) as build:
			sr.set_reconciliation_summaries(doc)
		self.assertIs(build.call_args.args[1], purities)

	def test_a_pure_change_alone_rebuilds_the_table(self):
		row = {
			"purity": "22KT",
			"uom": "Gram",
			"positive_difference_qty": 2.65,
			"negative_difference_qty": 0.0,
			"pure_positive_difference_qty": 2.431,
			"pure_negative_difference_qty": 0.0,
		}
		stored = dict(row, pure_positive_difference_qty=0.0)  # saved before the columns existed
		self.assertNotEqual(sr._purity_summary_key([stored]), sr._purity_summary_key([row]))

	def test_doctype_has_both_fields(self):
		import os

		path = os.path.join(
			os.path.dirname(hooks.__file__),
			"jewellery_erpnext",
			"doctype",
			"stock_reconciliation_purity_difference",
			"stock_reconciliation_purity_difference.json",
		)
		with open(path) as f:
			doctype = json.load(f)
		fields = {d["fieldname"]: d for d in doctype["fields"]}
		for fieldname in ("pure_positive_difference_qty", "pure_negative_difference_qty"):
			self.assertEqual(fields[fieldname]["fieldtype"], "Float")
			self.assertIn(fieldname, doctype["field_order"])
		self.assertLessEqual(
			sum(d.get("columns", 0) for d in doctype["fields"] if d.get("in_list_view")), 10
		)

	def test_backfill_runs_again_for_existing_rows(self):
		import os

		with open(os.path.join(os.path.dirname(hooks.__file__), "patches.txt")) as f:
			post = f.read().split("[post_model_sync]", 1)[1].splitlines()
		backfill = "jewellery_erpnext.patches.set_stock_reconciliation_purity_difference"
		runs = [i for i, line in enumerate(post) if line.split(" ", 1)[0] == backfill]
		# a second line (new comment) re-runs it; still after the child_qty_fetched marker
		self.assertEqual(len(runs), 2)
		marker = next(
			i for i, line in enumerate(post) if "set_stock_comparison_child_qty_fetched" in line
		)
		self.assertLess(marker, runs[1])
		self.assertIn("Pure Positive / Negative Qty", post[runs[1]])



def _app_file(*parts):
	import os

	with open(os.path.join(os.path.dirname(hooks.__file__), *parts)) as f:
		return f.read()


class TestTruncatedPureWeight(_Base):
	"""Pure weight is cut to 3 decimals, never rounded up (it was 0.001 high: 0.5 g at 91.75 % is
	0.45875, shown as 0.459)."""

	def test_cut_not_rounded(self):
		cases = [
			((0.5, 91.75), 0.458),  # 0.45875
			((5, 91.75), 4.587),  # 4.5875
			((1.188, 91.75), 1.089),  # 1.08999
			((2.035, 91.75), 1.867),  # 1.8671125
			((2.65, 91.75), 2.431),  # 2.431375
			((-1.25, 91.75), -1.146),  # toward zero: -1.146875
			((-3.0, 99.5), -2.985),
		]
		for (qty, purity), expected in cases:
			with self.subTest(qty=qty, purity=purity):
				self.assertEqual(sr.pure_weight(qty, purity), expected)

	def test_exact_values_are_not_cut_below(self):
		# a float product lands just under: 1.835 x 100 / 100 = 1.8349999...
		self.assertEqual(sr.pure_weight(1.835, 100), 1.835)
		self.assertEqual(sr.pure_weight(10, 91.75), 9.175)
		self.assertEqual(sr.pure_weight(0.07, 91.6), 0.064)  # 0.06412

	def test_no_negative_zero(self):
		self.assertEqual(str(sr.pure_weight(-0.0004, 91.75)), "0.0")

	def test_item_group_total_is_truncated_once(self):
		rows = [
			_row(item_code=code, item_group="Metal - V", stock_uom="Gram", qty=qty)
			for code, qty in (("M-22", 1.0), ("F-22", 1.035))
		]
		summary, _total = sr.build_item_group_summary(rows, {"M-22": 91.75, "F-22": 91.75})
		self.assertEqual(summary[0]["pure_weight"], "1.867")  # not 0.918 + 0.950

	def test_comparison_and_items_use_the_truncated_weight(self):
		doc = _Doc(
			meta=_Meta(()),
			items=[_row(item_code="M-22", qty=0.5)],
			custom_stock_comparison=[
				_row(item_code="M-22", qty=1.0, currenty_qty=0.5, child_qty_fetched=1)
			],
		)
		self.stack.enter_context(
			patch.object(sr, "purity_items", return_value={"M-22": 91.75})
		)
		self.stack.enter_context(patch.object(sr, "_has_field", return_value=True))
		sr.set_reconciliation_summaries(doc)
		self.assertEqual(doc.items[0].custom_pure_weight, 0.458)
		self.assertEqual(doc.custom_stock_comparison[0].pure_weight, 0.458)

	def test_physical_reconciliation_rows_too(self):
		from jewellery_erpnext.jewellery_erpnext.doctype.physical_stock_reconciliation import (
			physical_stock_reconciliation as ph,
		)

		doc = SimpleNamespace(items=[_row(item_code="M-22", qty=0.5)])
		with patch.object(ph, "purity_items", return_value={"M-22": 91.75}):
			ph.PhysicalStockReconciliation.set_pure_weight(doc)
		self.assertEqual(doc.items[0].pure_weight, 0.458)

	def test_form_scripts_truncate(self):
		form = _app_file("public", "js", "doctype_js", "stock_reconciliation.js")
		self.assertIn("Math.trunc(units / 1e6) / 1e3", form)
		self.assertNotIn("flt((flt(qty) * flt(purity)) / 100, SR_PRECISION)", form)
		physical = _app_file(
			"jewellery_erpnext",
			"doctype",
			"physical_stock_reconciliation",
			"physical_stock_reconciliation.js",
		)
		self.assertIn("Math.trunc(units / 1e6) / 1e3", physical)


class TestPhysicalMinusStockReconciliation(_Base):
	"""The difference is Physical Stock Reconciliation qty - Stock Reconciliation qty; positive
	shows green, negative red."""

	def test_more_counted_is_positive(self):
		rows = [
			_row(item_code="A", qty=12.0, currenty_qty=10.0, child_qty_fetched=1),
			_row(item_code="B", qty=4.0, currenty_qty=7.0, child_qty_fetched=1),
		]
		self.assertEqual(sr.difference_summary(rows), (2.0, 3.0))
		self.assertEqual([r.diff_qty for r in rows], [2.0, -3.0])

	def test_form_uses_the_same_sign_and_colours(self):
		form = _app_file("public", "js", "doctype_js", "stock_reconciliation.js")
		self.assertIn("flt(flt(row.qty) - flt(row.currenty_qty), SR_PRECISION)", form)
		self.assertIn('if (sign === "positive" && v > 0) cls = "text-success";', form)
		self.assertIn('else if (sign === "negative" && v > 0) cls = "text-danger";', form)
		self.assertIn(
			'cls = v > 0 ? "text-success" : v < 0 ? "text-danger" : "";', form
		)


class TestWorkOrderComparisonOnlyForWorkOrders(_Base):
	def test_form_toggles_the_mwo_comparison(self):
		form = _app_file("public", "js", "doctype_js", "stock_reconciliation.js")
		refresh = form[form.index("\trefresh(frm) {") :]
		refresh = refresh[: refresh.index("\n\t},")]
		self.assertIn("sr_toggle_mwo_comparison(frm);", refresh)
		self.assertIn("custom_manufacturing_work_order: sr_toggle_mwo_comparison", form)
		toggle = form[form.index("function sr_toggle_mwo_comparison") :]
		toggle = toggle[: toggle.index("\n}\n")]
		self.assertIn("row.custom_manufacturing_work_order", toggle)
		self.assertIn('frm.toggle_display("custom_mwo", by_work_order)', toggle)


class TestPhysicalStockReconciliationRename(_Base):
	"""Child Stock Reconcilation is now Physical Stock Reconciliation (the doctype, its button and
	the Stock Comparison labels); its child tables and every fieldname keep their names."""

	def test_doctype_ships_under_the_new_name(self):
		import os

		doctype_dir = os.path.join(os.path.dirname(hooks.__file__), "jewellery_erpnext", "doctype")
		self.assertFalse(os.path.exists(os.path.join(doctype_dir, "child_stock_reconcilation")))
		meta = json.loads(
			_app_file(
				"jewellery_erpnext",
				"doctype",
				"physical_stock_reconciliation",
				"physical_stock_reconciliation.json",
			)
		)
		self.assertEqual(meta["name"], "Physical Stock Reconciliation")
		fields = {f["fieldname"]: f for f in meta["fields"]}
		self.assertEqual(fields["amended_from"]["options"], "Physical Stock Reconciliation")
		self.assertEqual(fields["items"]["options"], "Child Stock Reconcilation Item")
		self.assertNotIn("Child", json.dumps([f.get("label") for f in meta["fields"]]))
		self.assertEqual(sr.CHILD_RECONCILIATION, "Physical Stock Reconciliation")
		previous = json.loads(
			_app_file(
				"jewellery_erpnext",
				"doctype",
				"previous_child_stock_reconciliation",
				"previous_child_stock_reconciliation.json",
			)
		)
		self.assertEqual(
			previous["fields"][1]["options"], "Physical Stock Reconciliation"
		)

	def test_comparison_and_button_labels(self):
		meta = json.loads(
			_app_file("jewellery_erpnext", "doctype", "stock_comparison", "stock_comparison.json")
		)
		labels = {f["fieldname"]: f.get("label") for f in meta["fields"]}
		self.assertEqual(labels["qty"], "Quantity in Physical Reconciliation")
		self.assertEqual(labels["custom_gross_weight"], "Gross Weight in Physical Reconciliation")
		self.assertEqual(labels["child_qty_fetched"], "Physical Quantity Fetched")
		self.assertNotIn("Child", json.dumps(labels))
		from jewellery_erpnext.patches import rename_child_stock_reconcilation_to_physical as rn

		# the fieldname stays; the label comes from a Property Setter (the gke_customization
		# fixture re-syncs the Custom Field's old label) and the app's own Custom Field JSON
		self.assertEqual(rn.BUTTON_FIELD, "custom_get_child_stock_reconcilliation")
		self.assertEqual(rn.BUTTON_LABEL, "Get Physical Stock Reconciliation")
		custom = json.loads(_app_file("jewellery_erpnext", "custom_fields", "stock_reconciliation.json"))
		button = next(
			f for f in custom["Stock Reconciliation"] if f["fieldname"] == rn.BUTTON_FIELD
		)
		self.assertEqual(button["label"], rn.BUTTON_LABEL)
		form = _app_file("public", "js", "doctype_js", "stock_reconciliation.js")
		self.assertNotIn("Child Stock Reconcilation", form)
		self.assertIn('__("Physical Quantities Fetched")', form)

	def test_patches_registered_around_the_model_sync(self):
		patches = _app_file("patches.txt")
		pre, post = patches.split("[post_model_sync]", 1)
		self.assertIn("jewellery_erpnext.patches.rename_child_stock_reconcilation_to_physical", pre)
		post = post.splitlines()
		difference = next(
			i
			for i, line in enumerate(post)
			if line.startswith("jewellery_erpnext.patches.set_stock_comparison_physical_difference")
		)
		purity = [
			i
			for i, line in enumerate(post)
			if line.startswith("jewellery_erpnext.patches.set_stock_reconciliation_purity_difference")
		]
		self.assertGreater(difference, max(purity))


class TestRenamePatch(_Base):
	def setUp(self):
		super().setUp()
		from jewellery_erpnext.patches import rename_child_stock_reconcilation_to_physical as rn

		self.rn = rn

	def test_script_code_keeps_the_child_tables(self):
		code = (
			"frappe.ui.form.on('Child Stock Reconcilation', {});\n"
			"frappe.ui.form.on('Child Stock Reconcilation Item', {});\n"
			'frappe.db.get_value("Child Stock Reconcilation", {"x": 1});\n'
			"`tabChild Stock Reconcilation`.owner\n"
			"<th>Not Available in Child Reconciliation</th>\n"
			"// Map from Child Stock Reconciliation\n"
		)
		self.assertEqual(
			self.rn.renamed_script(code),
			"frappe.ui.form.on('Physical Stock Reconciliation', {});\n"
			"frappe.ui.form.on('Child Stock Reconcilation Item', {});\n"
			'frappe.db.get_value("Physical Stock Reconciliation", {"x": 1});\n'
			"`tabPhysical Stock Reconciliation`.owner\n"
			"<th>Not Available in Physical Reconciliation</th>\n"
			"// Map from Child Stock Reconciliation\n",
		)
		once = self.rn.renamed_script(code)
		self.assertEqual(self.rn.renamed_script(once), once)  # re-runnable

	def test_rewrites_only_the_scripts_that_change(self):
		scripts = {
			"Client Script": [
				_row(name="Child Stock Reconcilation", script="frappe.ui.form.on('Child Stock Reconcilation', {})"),
				_row(name="Item only", script="frappe.ui.form.on('Child Stock Reconcilation Item', {})"),
			],
			"Server Script": [
				_row(name="Stock Reconciliation Before Save", script='frappe.get_doc("Child Stock Reconcilation", n)'),
			],
		}
		written = []
		self.stack.enter_context(
			patch.object(
				frappe,
				"db",
				SimpleNamespace(
					table_exists=lambda name: True,
					set_value=lambda *a, **kw: written.append((a, kw)),
				),
			)
		)
		self.stack.enter_context(
			patch.object(
				frappe,
				"get_all",
				side_effect=_KeyedGetAll(
					{dt: (lambda rows: lambda kw: rows)(rows) for dt, rows in scripts.items()}
				),
			)
		)
		changed = self.rn.rewrite_scripts()
		self.assertEqual(
			changed,
			[
				("Client Script", "Child Stock Reconcilation"),
				("Server Script", "Stock Reconciliation Before Save"),
			],
		)
		self.assertEqual(
			[a for a, _kw in written],
			[
				("Client Script", "Child Stock Reconcilation", "script", "frappe.ui.form.on('Physical Stock Reconciliation', {})"),
				("Server Script", "Stock Reconciliation Before Save", "script", 'frappe.get_doc("Physical Stock Reconciliation", n)'),
			],
		)
		self.assertTrue(all(kw == {"update_modified": False} for _a, kw in written))

	def test_renames_only_while_the_old_doctype_exists(self):
		for exists, renamed in (
			({"Child Stock Reconcilation"}, True),
			({"Physical Stock Reconciliation"}, False),  # already done
			({"Child Stock Reconcilation", "Physical Stock Reconciliation"}, False),
		):
			with self.subTest(exists=exists), ExitStack() as stack:
				stack.enter_context(
					patch.object(
						frappe,
						"db",
						SimpleNamespace(exists=lambda dt, name, exists=exists: name in exists),
					)
				)
				rename = stack.enter_context(patch.object(frappe, "rename_doc"))
				self.rn.rename_doctype()
				self.assertEqual(rename.called, renamed)
				if renamed:
					self.assertEqual(
						rename.call_args.args,
						("DocType", "Child Stock Reconcilation", "Physical Stock Reconciliation"),
					)
					self.assertTrue(rename.call_args.kwargs["force"])


class TestRenamePatchLabels(_Base):
	def test_workspace_link_and_button_label(self):
		from jewellery_erpnext.patches import rename_child_stock_reconcilation_to_physical as rn

		written = []
		self.stack.enter_context(
			patch.object(
				frappe,
				"db",
				SimpleNamespace(
					table_exists=lambda name: True,
					set_value=lambda *a, **kw: written.append((a, kw)),
				),
			)
		)
		self.stack.enter_context(
			patch.object(frappe, "get_meta", return_value=_Meta((rn.BUTTON_FIELD,)))
		)
		made = self.stack.enter_context(patch.object(rn, "make_property_setter"))
		rn.rename_workspace_links()
		rn.set_button_label()
		self.assertEqual(
			written,
			[
				(
					(
						"Workspace Link",
						{"link_to": "Physical Stock Reconciliation", "label": "Child Stock Reconcilation"},
						"label",
						"Physical Stock Reconciliation",
					),
					{"update_modified": False},
				)
			],
		)
		self.assertEqual(
			made.call_args.args,
			(
				"Stock Reconciliation",
				"custom_get_child_stock_reconcilliation",
				"label",
				"Get Physical Stock Reconciliation",
				"Data",
			),
		)


class TestPhysicalDifferencePatch(_Base):
	"""Existing reconciliations: stored differences recomputed as physical - Stock
	Reconciliation, pure weight truncated, totals and Purity-wise Difference rebuilt."""

	def test_recomputes_stored_rows(self):
		from jewellery_erpnext.patches import set_stock_comparison_physical_difference as fix

		rows = [
			# stored with the old sign and a rounded pure weight
			_row(name="r1", parent="MAT-RECO-1", item_code="M-22", qty=0.5, currenty_qty=0.0,
				child_qty_fetched=1, diff_qty=-0.5, pure_weight=-0.459),
			_row(name="r2", parent="MAT-RECO-1", item_code="D-1", qty=2.0, currenty_qty=5.0,
				child_qty_fetched=1, diff_qty=3.0, pure_weight=0.0),
			# not counted yet: stays 0, unchanged, not written
			_row(name="r3", parent="MAT-RECO-2", item_code="M-22", qty=0.0, currenty_qty=4.0,
				child_qty_fetched=0, diff_qty=0.0, pure_weight=0.0),
		]
		written, deleted, inserted = [], [], []

		class _Inserted(SimpleNamespace):
			def db_insert(self):
				inserted.append(vars(self))

		self.stack.enter_context(
			patch.object(
				frappe,
				"db",
				SimpleNamespace(
					table_exists=lambda name: True,
					set_value=lambda *a, **kw: written.append((a, kw)),
					delete=lambda dt, filters: deleted.append(filters["parent"]),
				),
			)
		)
		self.stack.enter_context(
			patch.object(
				frappe,
				"get_meta",
				return_value=_Meta(("custom_positive_difference_qty", fix.PURITY_FIELD)),
			)
		)
		self.stack.enter_context(
			patch.object(
				frappe,
				"get_all",
				side_effect=_KeyedGetAll({"Stock Comparison": lambda kw: [frappe._dict(r) for r in rows]}),
			)
		)
		self.stack.enter_context(
			patch.object(frappe, "get_doc", side_effect=lambda d: _Inserted(**d))
		)
		self.stack.enter_context(
			patch.object(fix, "purity_items", return_value={"M-22": 91.75})
		)
		summaries = []
		self.stack.enter_context(
			patch.object(
				fix,
				"purity_difference_summary",
				side_effect=lambda rs, purities: summaries.append(
					[(r.item_code, r.diff_qty) for r in rs]
				)
				or [{"purity": "22KT", "uom": "Gram"}],
			)
		)
		fix.execute()
		self.assertEqual(
			[a for a, _kw in written if a[0] == "Stock Comparison"],
			[
				("Stock Comparison", "r1", {"diff_qty": 0.5, "pure_weight": 0.458}),
				("Stock Comparison", "r2", {"diff_qty": -3.0, "pure_weight": 0.0}),
			],
		)
		totals = {a[1]: a[2] for a, _kw in written if a[0] == "Stock Reconciliation"}
		self.assertEqual(
			totals["MAT-RECO-1"],
			{"custom_positive_difference_qty": 0.5, "custom_negative_difference_qty": 3.0},
		)
		self.assertTrue(all(kw == {"update_modified": False} for _a, kw in written))
		self.assertEqual(summaries[0], [("M-22", 0.5), ("D-1", -3.0)])
		self.assertEqual(deleted, ["MAT-RECO-1", "MAT-RECO-2"])
		self.assertEqual(
			[(r["parent"], r["parentfield"], r["idx"]) for r in inserted],
			[("MAT-RECO-1", fix.PURITY_FIELD, 1), ("MAT-RECO-2", fix.PURITY_FIELD, 1)],
		)

	def test_nothing_to_do_without_the_table(self):
		from jewellery_erpnext.patches import set_stock_comparison_physical_difference as fix

		self.stack.enter_context(
			patch.object(frappe, "db", SimpleNamespace(table_exists=lambda name: False))
		)
		fix.execute()  # the fail-loud stub would raise on any other call
