# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""Create SNC: the owner's metal may come from several batches of ONE warehouse.

GJCU0009 held 22.057 g of 24KT in Central RM as 12.0 g + 10.0 g + 0.057 g; settling 15 g of
22KT needs 13.777 g of 24KT, which no single batch held, so Create SNC threw "No available
stock" although the warehouse had plenty. Every DB read is stubbed: these tests need no data.
"""

from contextlib import ExitStack, nullcontext
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import flt

from jewellery_erpnext.customer_subcontracting.sub_utils import snc

OWNER = "CUST-SPLIT"
GOLD_24 = "M-G-24KT-99.9-Y"
GOLD_22 = "M-G-22KT-91.75-Y"
RM = "Central RM - T"
RM_2 = "Tagging RM - T"
MODEL_RM = "Model Making RM - T"
POLISH_RM = "Pre Polish RM - T"
# 15 g of 22KT carries 13.763 g fine; 13.763 / 0.999 = 13.777 g of 24KT.
NEED_24 = 13.777


class _FakeStockEntry:
	"""The slice of a Stock Entry document create_repack_metal_conversion touches."""

	name = "MAT-STE-SPLIT"

	def __init__(self):
		self.items = []
		self.header = {}

	def update(self, values):
		self.header.update(values)

	def append(self, table, values):
		row = frappe._dict(values)
		self.items.append(row)
		return row

	def insert(self, **kwargs):
		pass


def _settings(key=None, *args, **kwargs):
	return {"rounding_method": "Banker's Rounding", "time_zone": "Asia/Kolkata"}.get(
		key
	)


class TestSNCSplitBatches(IntegrationTestCase):
	def setUp(self):
		self.stack = ExitStack()
		self.addCleanup(self.stack.close)
		# flt(x, 3) reads the rounding method; pin it so a cold CI process cannot zero it.
		self.stack.enter_context(
			patch.object(frappe, "get_system_settings", side_effect=_settings)
		)

	def _stock(self, batches, consumable, reserved=None):
		"""Stub the owner's batches, their consumable balance and get_batch_qty.

		``consumable`` maps ``(batch, warehouse)`` to qty; ``reserved`` maps the same key to
		the qty a Stock Reservation Entry holds (get_batch_qty nets it out).
		"""
		reserved = reserved or {}
		self.stack.enter_context(
			patch.object(snc, "_owner_batch_names", return_value=list(batches))
		)
		self.stack.enter_context(
			patch.object(
				snc,
				"_consumable_batch_qty_map",
				side_effect=lambda batch_nos, item_code, warehouses: {
					key: qty
					for key, qty in consumable.items()
					if key[0] in batch_nos and key[1] in warehouses
				},
			)
		)
		self.stack.enter_context(
			patch.object(
				snc,
				"get_batch_qty",
				side_effect=lambda batch_no, warehouse, item_code: consumable.get(
					(batch_no, warehouse), 0
				)
				- reserved.get((batch_no, warehouse), 0),
			)
		)

	def _central_rm_split(self):
		self._stock(
			["B04", "B05", "B61"],
			{("B04", RM): 12.0, ("B05", RM): 10.0, ("B61", RM): 0.057},
		)

	def test_split_covers_the_need_oldest_batch_first(self):
		self._central_rm_split()
		allocated = {}
		found = snc._find_owner_batches_in_one_warehouse(
			OWNER, GOLD_24, NEED_24, warehouses=[RM], allocated=allocated
		)
		self.assertEqual(
			found["sources"],
			[{"batch_no": "B04", "qty": 12.0}, {"batch_no": "B05", "qty": 1.777}],
		)
		self.assertEqual((found["warehouse"], found["batch_no"]), (RM, "B04"))
		self.assertEqual(found["qty"], NEED_24)
		self.assertEqual(allocated, {("B04", RM): 12.0, ("B05", RM): 1.777})

	def test_split_never_mixes_warehouses(self):
		self._stock(["B1", "B2"], {("B1", RM): 8.0, ("B2", RM_2): 8.0})
		self.assertIsNone(
			snc._find_owner_batches_in_one_warehouse(
				OWNER, GOLD_24, NEED_24, warehouses=[RM, RM_2]
			)
		)

	def test_split_takes_the_warehouse_that_holds_enough(self):
		self._stock(
			["B1", "B2", "B3"],
			{("B1", RM): 8.0, ("B2", RM_2): 8.0, ("B3", RM_2): 8.0},
		)
		found = snc._find_owner_batches_in_one_warehouse(
			OWNER, GOLD_24, NEED_24, warehouses=[RM, RM_2]
		)
		self.assertEqual(found["warehouse"], RM_2)
		self.assertEqual(
			found["sources"],
			[{"batch_no": "B2", "qty": 8.0}, {"batch_no": "B3", "qty": 5.777}],
		)

	def test_split_nets_what_earlier_rows_claimed(self):
		self._central_rm_split()
		allocated = {("B04", RM): 5.0}
		found = snc._find_owner_batches_in_one_warehouse(
			OWNER, GOLD_24, NEED_24, warehouses=[RM], allocated=allocated
		)
		self.assertEqual(
			found["sources"],
			[{"batch_no": "B04", "qty": 7.0}, {"batch_no": "B05", "qty": 6.777}],
		)
		self.assertEqual(allocated, {("B04", RM): 12.0, ("B05", RM): 6.777})

	def test_split_does_not_record_claims_without_reserve(self):
		self._central_rm_split()
		allocated = {}
		snc._find_owner_batches_in_one_warehouse(
			OWNER, GOLD_24, NEED_24, warehouses=[RM], allocated=allocated, reserve=False
		)
		self.assertEqual(allocated, {})

	def test_split_respects_stock_reservations(self):
		self._stock(
			["B04", "B05", "B61"],
			{("B04", RM): 12.0, ("B05", RM): 10.0, ("B61", RM): 0.057},
			reserved={("B04", RM): 10.0},
		)
		# Free: 2.0 + 10.0 + 0.057 = 12.057 < 13.777.
		self.assertIsNone(
			snc._find_owner_batches_in_one_warehouse(
				OWNER, GOLD_24, NEED_24, warehouses=[RM]
			)
		)

	def _different_purity(self, allow_split):
		self.stack.enter_context(
			patch.object(
				snc,
				"_get_gold_items_for_purity",
				side_effect=lambda purity, item: [GOLD_24] if purity == "24KT" else [],
			)
		)
		self.stack.enter_context(
			patch.object(
				snc,
				"_get_item_purity",
				side_effect=lambda item: {GOLD_24: 99.9, GOLD_22: 91.75}[item],
			)
		)
		return snc.find_owner_rm_warehouse(
			OWNER,
			GOLD_22,
			13.763,
			search_different_purity=True,
			warehouses=[RM],
			allocated={},
			allow_split=allow_split,
		)

	def test_different_purity_split_only_when_the_caller_opts_in(self):
		self._central_rm_split()
		# Settle (cg_settle) keeps the one-batch contract: it reads batch_no for the full qty.
		self.assertIsNone(self._different_purity(allow_split=False))

	def test_different_purity_split_for_create_snc(self):
		self._central_rm_split()
		found = self._different_purity(allow_split=True)
		self.assertEqual(found["item_code"], GOLD_24)
		self.assertEqual(found["qty"], NEED_24)
		self.assertEqual(
			[part["qty"] for part in found["sources"]],
			[12.0, 1.777],
		)

	def test_single_batch_is_still_preferred_over_a_split(self):
		self._stock(
			["B04", "B05", "BIG"],
			{("B04", RM): 12.0, ("B05", RM): 10.0, ("BIG", RM): 20.0},
		)
		found = self._different_purity(allow_split=True)
		self.assertEqual(found["batch_no"], "BIG")
		self.assertNotIn("sources", found)

	def test_split_pure_qty_adds_up_exactly(self):
		parts = snc._split_pure_qty(
			[{"batch_no": "B1", "qty": 5.39}, {"batch_no": "B2", "qty": 9.61}], 13.763
		)
		self.assertEqual([p[:2] for p in parts], [("B1", 5.39), ("B2", 9.61)])
		self.assertAlmostEqual(sum(p[2] for p in parts), 13.763, places=6)
		self.assertEqual([p[3] for p in parts], [None, None])  # one-warehouse split

	def test_split_pure_qty_carries_each_parts_warehouse(self):
		parts = snc._split_pure_qty(
			[
				{"batch_no": "B15A", "warehouse": MODEL_RM, "qty": 8.399},
				{"batch_no": "B14A", "warehouse": POLISH_RM, "qty": 1.649},
			],
			9.219,
		)
		self.assertEqual(
			[(p[0], p[3]) for p in parts], [("B15A", MODEL_RM), ("B14A", POLISH_RM)]
		)
		self.assertAlmostEqual(sum(p[2] for p in parts), 9.219, places=6)

	# ---- the same item across several warehouses (MWO-KGJPL-EA05130-001-1-91.75-Y-01) ----

	def _two_store_22kt(self, reserved=None, extra=None):
		"""GJCU0009's 10.048 g of 22KT as it sat 5-7 Dec: 8.399 g in Model Making RM and
		1.649 g in Pre Polish RM -- no single warehouse held the need."""
		consumable = {("B15A", MODEL_RM): 8.399, ("B14A", POLISH_RM): 1.649}
		consumable.update(extra or {})
		self._stock(
			list(dict.fromkeys(b for b, _w in consumable)), consumable, reserved
		)

	def test_same_item_split_spans_warehouses_when_none_holds_the_need(self):
		self._two_store_22kt()
		allocated = {}
		found = snc.find_owner_rm_warehouse(
			OWNER,
			GOLD_22,
			10.048,
			warehouses=[RM, POLISH_RM, MODEL_RM],
			allocated=allocated,
			allow_split=True,
		)
		# Largest holding first; every part names its own warehouse.
		self.assertEqual(
			found["sources"],
			[
				{"batch_no": "B15A", "warehouse": MODEL_RM, "qty": 8.399},
				{"batch_no": "B14A", "warehouse": POLISH_RM, "qty": 1.649},
			],
		)
		self.assertEqual(
			(found["warehouse"], found["batch_no"], found["qty"]),
			(MODEL_RM, "B15A", 10.048),
		)
		self.assertEqual(
			allocated, {("B15A", MODEL_RM): 8.399, ("B14A", POLISH_RM): 1.649}
		)

	def test_cross_warehouse_split_only_when_the_caller_opts_in(self):
		self._two_store_22kt()
		# Settle (cg_settle) keeps the one-batch contract.
		self.assertIsNone(
			snc.find_owner_rm_warehouse(
				OWNER, GOLD_22, 10.048, warehouses=[MODEL_RM, POLISH_RM], allocated={}
			)
		)

	def test_cross_warehouse_split_never_feeds_a_conversion(self):
		# 16 g of 24KT over two stores would cover 13.777 g, but a conversion's mirror leg
		# runs in its source warehouse, so the parts of a conversion must sit together.
		self._stock(["B1", "B2"], {("B1", RM): 8.0, ("B2", RM_2): 8.0})
		self.stack.enter_context(
			patch.object(
				snc,
				"_get_gold_items_for_purity",
				side_effect=lambda purity, item: [GOLD_24] if purity == "24KT" else [],
			)
		)
		self.stack.enter_context(
			patch.object(
				snc,
				"_get_item_purity",
				side_effect=lambda item: {GOLD_24: 99.9, GOLD_22: 91.75}[item],
			)
		)
		self.assertIsNone(
			snc.find_owner_rm_warehouse(
				OWNER,
				GOLD_22,
				13.763,
				search_different_purity=True,
				warehouses=[RM, RM_2],
				allocated={},
				allow_split=True,
			)
		)
		# The stock itself is there: only the conversion rule turned it down.
		self.assertIsNotNone(
			snc._find_owner_batches_across_warehouses(
				OWNER, GOLD_24, NEED_24, warehouses=[RM, RM_2]
			)
		)

	def test_cross_warehouse_split_nets_claims_and_reservations(self):
		self._two_store_22kt(
			reserved={("B14A", POLISH_RM): 1.0}, extra={("B9", POLISH_RM): 2.0}
		)
		allocated = {("B15A", MODEL_RM): 1.0}
		found = snc._find_owner_batches_across_warehouses(
			OWNER,
			GOLD_22,
			10.048,
			warehouses=[MODEL_RM, POLISH_RM],
			allocated=allocated,
		)
		self.assertEqual(
			found["sources"],
			[
				{"batch_no": "B15A", "warehouse": MODEL_RM, "qty": 7.399},
				{"batch_no": "B14A", "warehouse": POLISH_RM, "qty": 0.649},
				{"batch_no": "B9", "warehouse": POLISH_RM, "qty": 2.0},
			],
		)
		self.assertEqual(
			allocated,
			{
				("B15A", MODEL_RM): 8.399,
				("B14A", POLISH_RM): 0.649,
				("B9", POLISH_RM): 2.0,
			},
		)

	def test_cross_warehouse_split_returns_none_when_all_stores_fall_short(self):
		self._two_store_22kt(reserved={("B15A", MODEL_RM): 0.5})
		# 8.399 + 1.649 = 10.048 on hand, but 0.5 g of it is reserved.
		self.assertIsNone(
			snc._find_owner_batches_across_warehouses(
				OWNER, GOLD_22, 10.048, warehouses=[MODEL_RM, POLISH_RM], allocated={}
			)
		)

	def test_conversion_consumes_one_row_per_source_batch(self):
		entry = _FakeStockEntry()
		real_get_value = frappe.db.get_value

		def get_value(*args, **kwargs):
			if args and args[0] == "Stock Entry Detail":
				return "TARGET-22"
			return real_get_value(*args, **kwargs)

		self.stack.enter_context(patch.object(frappe, "new_doc", return_value=entry))
		self.stack.enter_context(
			patch.object(frappe.db, "get_value", side_effect=get_value)
		)
		self.stack.enter_context(
			patch.object(snc, "_get_item_purity", return_value=91.75)
		)
		# 24KT -> 22KT is one item group (Metal); the group check reads no DB here.
		self.stack.enter_context(
			patch.object(snc, "_item_group", return_value="Metal - V")
		)
		self.stack.enter_context(patch.object(snc, "_submit_consuming_stock_entry"))
		self.stack.enter_context(
			patch.object(snc, "snc_settlement_conversion", return_value=nullcontext())
		)
		mwo = frappe._dict(
			name="MWO-1",
			manufacturing_order="PMO-1",
			manufacturing_operation="MOP-1",
		)
		original = frappe._dict(company="Co", branch=None)

		result = snc.create_repack_metal_conversion(
			mwo=mwo,
			original_transfer=original,
			source_batch={
				"item_code": GOLD_24,
				"batch_no": "B04",
				"warehouse": RM,
				"qty": NEED_24,
				"sources": [
					{"batch_no": "B04", "qty": 12.0},
					{"batch_no": "B05", "qty": 1.777},
				],
			},
			required_item_code=GOLD_22,
			required_pure_qty=13.763,
			required_qty=15.0,
			owner_customer=OWNER,
		)

		consumed = [
			(row.batch_no, row.qty) for row in entry.items if row.get("s_warehouse")
		]
		produced = [row for row in entry.items if row.get("t_warehouse")]
		self.assertEqual(consumed, [("B04", 12.0), ("B05", 1.777)])
		self.assertEqual(len(produced), 1)
		self.assertEqual((produced[0].item_code, produced[0].qty), (GOLD_22, 15.0))
		lanes = {row.get("custom_conversion_lane") for row in entry.items}
		self.assertEqual(len(lanes), 1)
		self.assertIsNotNone(lanes.pop())
		self.assertEqual(result["target_batch"], "TARGET-22")

	# ---- purity: the master's purity_percentage, 24KT "99.9" = 100 (MAT-STE-74394) ----

	def _purity_lookup(self, percentage, attribute_text):
		"""Stub get_purity_percentage and the attribute-text read behind _get_item_purity."""
		self.stack.enter_context(
			patch.object(snc, "get_purity_percentage", return_value=percentage)
		)
		real_get_value = frappe.db.get_value

		def get_value(*args, **kwargs):
			if args and args[0] == "Item Variant Attribute":
				return attribute_text
			return real_get_value(*args, **kwargs)

		self.stack.enter_context(
			patch.object(frappe.db, "get_value", side_effect=get_value)
		)

	def test_purity_is_the_masters_purity_percentage(self):
		# Attribute Value "99.9" carries purity_percentage 100: the Stock Entry hook stamps a
		# 24KT row's pure qty = qty, and Metal Conversions converts 24KT as fine gold.
		self._purity_lookup(100.0, "99.9")
		self.assertEqual(snc._get_item_purity(GOLD_24), 100.0)

	def test_purity_falls_back_to_the_attribute_text(self):
		self._purity_lookup(None, "91.75")
		self.assertEqual(snc._get_item_purity(GOLD_22), 91.75)

	def test_purity_falls_back_to_the_item_code_last(self):
		self._purity_lookup(None, None)
		self.assertEqual(snc._get_item_purity("M-G-18KT-75.4-P"), 75.4)

	def test_22kt_from_24kt_takes_the_fine_weight(self):
		# MWO-KGJPL-EA01661-001-3-91.75-Y-01: 2.5 g of 22KT is 2.294 g pure, so it takes
		# 2.294 g of the customer's 24KT -- not 2.294 / 0.999 = 2.296 g.
		self._stock(["B16"], {("B16", RM): 15.0})
		self.stack.enter_context(
			patch.object(
				snc,
				"_get_gold_items_for_purity",
				side_effect=lambda purity, item: [GOLD_24] if purity == "24KT" else [],
			)
		)
		self.stack.enter_context(
			patch.object(
				snc,
				"get_purity_percentage",
				side_effect=lambda item: {GOLD_24: 100.0, GOLD_22: 91.75}[item],
			)
		)
		pure = flt(2.5 * snc._get_item_purity(GOLD_22) / 100, 3)
		self.assertEqual(pure, 2.294)
		found = snc.find_owner_rm_warehouse(
			OWNER,
			GOLD_22,
			pure,
			search_different_purity=True,
			warehouses=[RM],
			allocated={},
			allow_split=True,
		)
		self.assertEqual((found["item_code"], found["qty"]), (GOLD_24, 2.294))
