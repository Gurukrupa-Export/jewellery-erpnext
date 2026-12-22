# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""Create SNC: the owner's metal may come from several batches of ONE warehouse.

GJCU0009 held 22.057 g of 24KT in Central RM as 12.0 g + 10.0 g + 0.057 g; settling 15 g of
22KT needs 13.777 g of 24KT, which no single batch held, so Create SNC threw "No available
stock" although the warehouse had plenty. Every DB read is stubbed: these tests need no data.
"""

from contextlib import ExitStack, nullcontext
from unittest.mock import MagicMock, patch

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
				side_effect=lambda batch_no, warehouse, item_code: (
					consumable.get((batch_no, warehouse), 0)
					- reserved.get((batch_no, warehouse), 0)
				),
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

	def test_one_warehouse_only_refuses_a_split_across_warehouses(self):
		# Create SNC's same-item lookup: the borrowed row is received into ONE warehouse and
		# replaced from that same warehouse, so 8.399 g + 1.649 g in two stores is no match.
		self._two_store_22kt()
		allocated = {}
		self.assertIsNone(
			snc.find_owner_rm_warehouse(
				OWNER,
				GOLD_22,
				10.048,
				warehouses=[RM, POLISH_RM, MODEL_RM],
				allocated=allocated,
				allow_split=True,
				across_warehouses=False,
			)
		)
		self.assertEqual(allocated, {})

	def test_one_warehouse_only_still_splits_batches_inside_one_warehouse(self):
		self._central_rm_split()
		found = snc.find_owner_batch(
			OWNER,
			GOLD_24,
			NEED_24,
			warehouses=[RM],
			allow_split=True,
			across_warehouses=False,
		)
		self.assertEqual(found["warehouse"], RM)
		self.assertEqual(
			found["sources"],
			[{"batch_no": "B04", "qty": 12.0}, {"batch_no": "B05", "qty": 1.777}],
		)

	def test_one_warehouse_only_takes_the_store_that_holds_it_all(self):
		# The reported case: 10 g of a finding, 5 g free in Waxing RM and 5 g in Model
		# Making RM, plus 10 g in a third store. The third store settles it alone.
		self._stock(
			["B1", "B2", "B3"],
			{("B1", RM): 5.0, ("B2", MODEL_RM): 5.0, ("B3", POLISH_RM): 10.0},
		)
		found = snc.find_owner_batch(
			OWNER,
			GOLD_22,
			10.0,
			warehouses=[RM, MODEL_RM, POLISH_RM],
			allow_split=True,
			across_warehouses=False,
		)
		self.assertEqual(
			(found["warehouse"], found["batch_no"], found["qty"]),
			(POLISH_RM, "B3", 10.0),
		)

	def test_cross_warehouse_split_only_when_the_caller_opts_in(self):
		self._two_store_22kt()
		# Settle (cg_settle) keeps the one-batch contract.
		self.assertIsNone(
			snc.find_owner_rm_warehouse(
				OWNER, GOLD_22, 10.048, warehouses=[MODEL_RM, POLISH_RM], allocated={}
			)
		)

	def test_conversion_draws_from_every_batch_across_stores(self):
		# 16 g of 24KT over two stores covers 13.777 g: no single store holds it, so the
		# conversion takes 8 g from one and 5.777 g from the other (each part names its store).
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
		allocated = {}
		found = snc.find_owner_rm_warehouse(
			OWNER,
			GOLD_22,
			13.763,
			search_different_purity=True,
			warehouses=[RM, RM_2],
			allocated=allocated,
			allow_split=True,
		)
		self.assertEqual((found["item_code"], found["qty"]), (GOLD_24, NEED_24))
		self.assertEqual(
			found["sources"],
			[
				{"batch_no": "B1", "warehouse": RM, "qty": 8.0},
				{"batch_no": "B2", "warehouse": RM_2, "qty": 5.777},
			],
		)
		self.assertEqual(allocated, {("B1", RM): 8.0, ("B2", RM_2): 5.777})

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
		self.stack.enter_context(patch.object(snc, "_item_class", return_value="M"))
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

	# ---- conversion across stores: the Repack itself ---------------------------------

	def _build_conversion(self, source_batch, required_item, required_qty, **kwargs):
		entry = _FakeStockEntry()
		real_get_value = frappe.db.get_value

		def get_value(*args, **kw):
			if args and args[0] == "Stock Entry Detail":
				return "TARGET"
			return real_get_value(*args, **kw)

		self.stack.enter_context(patch.object(frappe, "new_doc", return_value=entry))
		self.stack.enter_context(
			patch.object(frappe.db, "get_value", side_effect=get_value)
		)
		self.stack.enter_context(
			patch.object(snc, "_get_item_purity", return_value=91.75)
		)
		self.stack.enter_context(patch.object(snc, "_item_class", return_value="M"))
		self.stack.enter_context(patch.object(snc, "_submit_consuming_stock_entry"))
		self.stack.enter_context(
			patch.object(snc, "snc_settlement_conversion", return_value=nullcontext())
		)
		snc.create_repack_metal_conversion(
			mwo=frappe._dict(
				name="MWO-1",
				manufacturing_order="PMO-1",
				manufacturing_operation="MOP-1",
			),
			original_transfer=frappe._dict(company="Co", branch=None),
			source_batch=source_batch,
			required_item_code=required_item,
			required_pure_qty=0.0,
			required_qty=required_qty,
			**kwargs,
		)
		return entry

	def test_owner_leg_consumes_each_part_in_its_own_store(self):
		entry = self._build_conversion(
			{
				"item_code": GOLD_24,
				"batch_no": "B1",
				"warehouse": RM,
				"qty": NEED_24,
				"sources": [
					{"batch_no": "B1", "warehouse": RM, "qty": 8.0},
					{"batch_no": "B2", "warehouse": RM_2, "qty": 5.777},
				],
			},
			GOLD_22,
			15.0,
			owner_customer=OWNER,
		)
		self.assertEqual(
			[
				(r.batch_no, r.qty, r.s_warehouse)
				for r in entry.items
				if r.get("s_warehouse")
			],
			[("B1", 8.0, RM), ("B2", 5.777, RM_2)],
		)
		produced = [r for r in entry.items if r.get("t_warehouse")]
		self.assertEqual([(r.qty, r.t_warehouse) for r in produced], [(15.0, RM)])

	def test_mirror_leg_puts_the_owner_item_back_into_each_store(self):
		# Regular 22KT received into Store RM is converted back into 24KT: 8 g into RM and
		# 5.777 g into RM_2 -- exactly what the owner leg took from each.
		entry = self._build_conversion(
			{"item_code": GOLD_22, "batch_no": "REG-22", "warehouse": RM, "qty": 15.0},
			GOLD_24,
			NEED_24,
			target_parts=[(RM, 8.0), (RM_2, 5.777)],
		)
		consumed = [r for r in entry.items if r.get("s_warehouse")]
		self.assertEqual(
			[(r.batch_no, r.qty, r.s_warehouse) for r in consumed],
			[("REG-22", 15.0, RM)],
		)
		produced = [r for r in entry.items if r.get("t_warehouse")]
		self.assertEqual(
			[(r.item_code, r.qty, r.t_warehouse) for r in produced],
			[(GOLD_24, 8.0, RM), (GOLD_24, 5.777, RM_2)],
		)
		self.assertAlmostEqual(sum(r.qty for r in produced), NEED_24, places=6)

	# ---- review witness: two rows of one item, the store short, a lender --------------

	def _settle_with_lender(self, lent_qty):
		"""create_snc for an Outwork order (OWNER) whose two rows of GOLD_22 -- A 5 g first,
		then B 1 g -- must be settled while the store holds only 2 g of OWNER's GOLD_22.
		Another work order holds ``lent_qty`` g of it as borrowed gold. The real finders run
		over the stubbed store; the swap is simulated by putting the lent gold into it."""
		consumable = {("S-2G", RM): 2.0}
		self._stock(["S-2G", "LENT"], consumable)
		rows = [
			{
				"item_code": GOLD_22,
				"batch_no": batch,
				"qty": qty,
				"custom_pure_qty": flt(qty * 0.9175, 3),
				"batch_customer": None,
				"s_warehouse": "Central WO",
				"stock_reservation_entry_detail": f"SBE-{batch}",
			}
			for batch, qty in (("REG-A", 5.0), ("REG-B", 1.0))
		]
		lender = frappe._dict(name="MWO-OUTRIGHT")
		lender_row = {
			"item_code": GOLD_22,
			"batch_no": "LENT",
			"qty": lent_qty,
			"batch_customer": OWNER,
			"stock_reservation_entry_detail": "SBE-LENT",
		}

		def swap(lender_doc, takes, warehouse, *args):
			consumable[("LENT", warehouse)] = flt(
				sum(take for _r, take, _k, _row in takes), 3
			)
			return {"lender": lender_doc.name}

		calls = {}
		for name, kwargs in {
			"_get_mwo": {
				"return_value": frappe._dict(
					name="MWO-OUTWORK",
					customer=OWNER,
					company="Co",
					manufacturing_order="PMO-1",
					manufacturing_operation="MOP-1",
				)
			},
			"validate_button_visibility": {"return_value": True},
			"_is_customer_gold": {"return_value": 1},
			"_get_original_material_transfer": {
				"return_value": frappe._dict(company="Co", branch=None)
			},
			"_get_receivable_gold_rows": {"return_value": rows},
			"_item_template": {"return_value": "M"},
			"_get_snc_source_warehouses": {"return_value": [RM]},
			"_get_gold_items_for_purity": {"return_value": []},
			"_owner_lenders": {"return_value": [{"mwo": lender, "rows": [lender_row]}]},
			"_deferred_receive_warehouse": {"return_value": RM},
			"_prelock_settlement_counters": {},
			"trigger_make_receive": {"return_value": {"docname": "MR-1"}},
			"_swap_with_lender": {"side_effect": swap},
			"create_material_transfer_work_order": {"return_value": "MT-1"},
			# The no-stock message reads the DB; its text is tested elsewhere.
			"_no_owner_stock_message": {"return_value": "not available"},
			# Covered by test_create_snc_last_department; the MWO here is a mock.
			"_throw_unless_all_in_last_department": {},
		}.items():
			calls[name] = self.stack.enter_context(patch.object(snc, name, **kwargs))
		self.stack.enter_context(patch.object(frappe.db, "set_value"))
		snc.create_snc("MWO-OUTWORK")
		return calls

	def test_store_share_of_a_deferred_row_is_held_for_it(self):
		calls = self._settle_with_lender(4.0)
		transfer = calls["create_material_transfer_work_order"].call_args[0][2]
		# Row A: its 2 g store share + 3 g lent; row B: the remaining 1 g lent.
		self.assertEqual(
			sorted((r["t_warehouse"], r["batch_no"], r["qty"]) for r in transfer),
			[
				("Central WO", "LENT", 1.0),
				("Central WO", "LENT", 3.0),
				("Central WO", "S-2G", 2.0),
			],
		)
		self.assertAlmostEqual(sum(r["qty"] for r in transfer), 6.0, places=6)

	def test_store_and_lender_short_throws_before_anything_is_booked(self):
		with self.assertRaises(frappe.ValidationError):
			# 2 g in store + 3 g lent cannot cover 5 g + 1 g.
			self._settle_with_lender(3.0)
		self.assertFalse(snc.trigger_make_receive.called)


class TestSNCSplitReceive(IntegrationTestCase):
	"""Create SNC returns borrowed gold to each store warehouse in the qty its replacement was
	drawn from there: 14.900 of customer finding settled by regular gold taken as Model Making
	5.000 + Central 9.900 is received back as Model Making 5.000 + Central 9.900, not 14.900
	into Model Making alone."""

	def setUp(self):
		self.stack = ExitStack()
		self.addCleanup(self.stack.close)
		self.stack.enter_context(
			patch.object(frappe, "get_system_settings", side_effect=_settings)
		)

	@staticmethod
	def _row(qty=14.9):
		return {
			"item_code": "F-G-22KT-91.75-Y",
			"batch_no": "CUST-B1",
			"qty": qty,
			"custom_pure_qty": flt(qty * 0.9175, 3),
			"s_warehouse": "Waxing WO - T",
			"stock_reservation_entry": "SRE-1",
			"stock_reservation_entry_detail": None,
		}

	@staticmethod
	def _split_source():
		return {
			"batch_no": "REG-B1",
			"warehouse": MODEL_RM,
			"qty": 14.9,
			"sources": [
				{"batch_no": "REG-B1", "warehouse": MODEL_RM, "qty": 5.0},
				{"batch_no": "REG-B2", "warehouse": RM, "qty": 9.9},
			],
		}

	def test_split_source_receives_into_each_warehouse(self):
		item = snc._receive_item(self._row(), self._split_source(), False)
		self.assertEqual(item["t_warehouse_parts"], [(MODEL_RM, 5.0), (RM, 9.9)])
		self.assertEqual(item["t_warehouse"], MODEL_RM)

	def test_receive_parts_match_transfer_parts(self):
		row, source = self._row(), self._split_source()
		received = snc._receive_item(row, source, False)["t_warehouse_parts"]
		transferred = [
			(warehouse, qty)
			for _batch, qty, _pure, warehouse in snc._split_pure_qty(
				source["sources"], row["custom_pure_qty"]
			)
		]
		self.assertEqual(received, transferred)

	def test_one_warehouse_split_receives_whole(self):
		source = {
			"batch_no": "REG-B1",
			"warehouse": RM,
			"qty": 14.9,
			"sources": [
				{"batch_no": "REG-B1", "qty": 5.0},
				{"batch_no": "REG-B2", "qty": 9.9},
			],
		}
		item = snc._receive_item(self._row(), source, False)
		self.assertNotIn("t_warehouse_parts", item)
		self.assertEqual(item["t_warehouse"], RM)

	def test_single_batch_receives_whole(self):
		source = {"batch_no": "REG-B1", "warehouse": RM, "qty": 14.9}
		item = snc._receive_item(self._row(), source, False)
		self.assertNotIn("t_warehouse_parts", item)

	def test_conversion_row_receives_whole(self):
		# The conversion's mirror leg already splits the owner's item back per warehouse.
		item = snc._receive_item(self._row(), self._split_source(), True)
		self.assertNotIn("t_warehouse_parts", item)
		self.assertEqual(item["t_warehouse"], MODEL_RM)

	def test_scale_shares_adds_up_exactly(self):
		parts = snc._scale_shares([(MODEL_RM, 5.0), (RM, 9.9)], 14.9)
		self.assertEqual(parts, [(MODEL_RM, 5.0), (RM, 9.9)])
		parts = snc._scale_shares([(MODEL_RM, 5.0), (RM, 9.9)], 14.901)
		self.assertAlmostEqual(sum(q for _w, q in parts), 14.901, places=6)

	def test_request_id_differs_for_split_receive(self):
		mwo = frappe._dict(name="MWO-1")
		whole = [dict(self._row(), t_warehouse=MODEL_RM)]
		split = [snc._receive_item(self._row(), self._split_source(), False)]
		self.assertNotEqual(
			snc._snc_request_id(mwo, MODEL_RM, whole),
			snc._snc_request_id(mwo, MODEL_RM, split),
		)


class TestMakeReceiveWarehouseParts(IntegrationTestCase):
	"""``create_mr_wo_stock_entry`` splits a row's landing by ``t_warehouse_parts``."""

	def setUp(self):
		self.stack = ExitStack()
		self.addCleanup(self.stack.close)
		self.stack.enter_context(
			patch.object(frappe, "get_system_settings", side_effect=_settings)
		)
		from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation import (
			manufacturing_operation,
		)

		self.parts = manufacturing_operation._receive_warehouse_parts

	def test_no_parts_lands_whole_in_target(self):
		self.assertEqual(self.parts({}, 14.9, RM, 0.001), [(RM, 14.9)])

	def test_parts_split_the_landing(self):
		row = {"t_warehouse_parts": [(MODEL_RM, 5.0), (RM, 9.9)]}
		self.assertEqual(
			self.parts(row, 14.9, MODEL_RM, 0.001), [(MODEL_RM, 5.0), (RM, 9.9)]
		)

	def test_parts_accept_dicts(self):
		row = {
			"t_warehouse_parts": [
				{"warehouse": MODEL_RM, "qty": 5.0},
				{"warehouse": RM, "qty": 9.9},
			]
		}
		self.assertEqual(
			self.parts(row, 14.9, MODEL_RM, 0.001), [(MODEL_RM, 5.0), (RM, 9.9)]
		)

	def test_parts_not_adding_up_throw(self):
		row = {"t_warehouse_parts": [(MODEL_RM, 5.0), (RM, 9.0)]}
		with self.assertRaises(frappe.ValidationError):
			self.parts(row, 14.9, MODEL_RM, 0.001)

	def test_part_without_qty_throws(self):
		row = {"t_warehouse_parts": [(MODEL_RM, 14.9), (RM, 0)]}
		with self.assertRaises(frappe.ValidationError):
			self.parts(row, 14.9, MODEL_RM, 0.001)


class TestMakeReceiveSplitEntry(IntegrationTestCase):
	"""The real ``create_mr_wo_stock_entry`` with ``t_warehouse_parts``: ONE reservation row of
	14.900 lands as one Stock Entry line per warehouse (Model Making 5.000 + Central 9.900),
	while the reservation is still settled ONCE for the whole 14.900. Reuses the Make Receive
	harness of ``test_make_receive_entry_mop_cap`` (DB reads, savepoints and the SE stubbed)."""

	# The shared harness's reservation: SRE-T5, held in the work-order warehouse WH-Y.
	SRE = "SRE-T5"
	WO_WAREHOUSE = "WH-Y"
	MO = "jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation.manufacturing_operation"

	@classmethod
	def setUpClass(cls):
		pass

	def _receive(self, req_qty, parts, sre_qty=20.0, mop_qty=20.0):
		"""Run a Make Receive of ``req_qty`` split by ``parts``; returns
		``(stock_entry, items lines, original SRE, replacement SRE)``."""
		from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation import (
			manufacturing_operation as mo_module,
		)
		from jewellery_erpnext.jewellery_erpnext.tests.test_make_receive_entry_mop_cap import (
			_make_get_all_dispatcher,
			_make_get_value_dispatcher,
			_make_mo,
			_mop_log_row,
		)

		original_sre = MagicMock()
		for key, value in {
			"name": self.SRE,
			"voucher_type": "Sales Order",
			"voucher_no": "SO-1",
			"voucher_detail_no": "SOI-1",
			"item_code": "M-X",
			"warehouse": self.WO_WAREHOUSE,
			"voucher_qty": sre_qty,
			"company": "Test Co",
			"stock_uom": "Gram",
			"reservation_based_on": "Qty",
			"manufacturing_work_order": "MWO-1",
			"manufacturing_operation": "MOP-1",
		}.items():
			setattr(original_sre, key, value)

		stock_entry = MagicMock()
		stock_entry.doctype = "Stock Entry"
		stock_entry.name = "STE-SPLIT"

		def _update(values):
			for key, value in values.items():
				setattr(stock_entry, key, value)

		stock_entry.update.side_effect = _update
		replacement_sre = MagicMock()
		replacement_sre.name = "SRE-SPLIT-REPLACEMENT"

		def _doc_values(doctype, name, fields):
			doc = mo_module.frappe.get_doc(doctype, name)
			return frappe._dict({field: getattr(doc, field, None) for field in fields})

		patches = [
			# flt(x, 3) reads the rounding method; with frappe.db.get_value stubbed below it
			# would read garbage and round every part to 0.
			patch.object(frappe, "get_system_settings", side_effect=_settings),
			patch.object(mo_module, "get_doc_values", side_effect=_doc_values),
			patch(f"{self.MO}.frappe.get_doc", side_effect=[_make_mo(), original_sre]),
			patch(f"{self.MO}.frappe.db.get_single_value", return_value=3),
			patch(
				f"{self.MO}.frappe.db.get_value",
				side_effect=_make_get_value_dispatcher(sre_qty=sre_qty),
			),
			patch(
				"frappe.db.get_all",
				side_effect=_make_get_all_dispatcher(
					mop_rows=[_mop_log_row(qty=mop_qty)]
				),
			),
			patch(f"{self.MO}.frappe.db.savepoint"),
			patch(f"{self.MO}.frappe.db.release_savepoint"),
			patch(f"{self.MO}.frappe.db.rollback"),
			patch(
				"erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry.get_available_qty_to_reserve",
				return_value=40.0,
			),
			patch(f"{self.MO}.frappe.get_cached_value", return_value=(0, 0)),
			patch(f"{self.MO}.frappe.flags", new_callable=MagicMock),
			patch(
				f"{self.MO}.frappe.new_doc", side_effect=[stock_entry, replacement_sre]
			),
		]
		for p in patches:
			p.start()
			self.addCleanup(p.stop)

		mo_module.create_mr_wo_stock_entry(
			{
				"manufacturing_operation": "MOP-1",
				"receive_items": [
					{
						"stock_reservation_entry": self.SRE,
						"qty": req_qty,
						"idx": 1,
						"t_warehouse": MODEL_RM,
						"t_warehouse_parts": parts,
					}
				],
			},
			request_id=f"split-{req_qty}-{len(parts)}",
		)
		lines = [
			call.args[1]
			for call in stock_entry.append.call_args_list
			if call.args and call.args[0] == "items"
		]
		return stock_entry, lines, original_sre, replacement_sre

	def test_split_lands_one_line_per_warehouse(self):
		stock_entry, lines, _original, _replacement = self._receive(
			14.9, [(MODEL_RM, 5.0), (RM, 9.9)]
		)
		self.assertEqual(
			[(line["qty"], line["t_warehouse"]) for line in lines],
			[(5.0, MODEL_RM), (9.9, RM)],
		)
		# Every line leaves the reservation's own warehouse, with the same batch.
		self.assertEqual({line["s_warehouse"] for line in lines}, {self.WO_WAREHOUSE})
		self.assertEqual(len({line["batch_no"] for line in lines}), 1)
		# Lines go to two warehouses, so the header target is left blank.
		self.assertIsNone(stock_entry.to_warehouse)

	def test_split_settles_the_reservation_once_for_the_whole_row(self):
		_entry, _lines, original, replacement = self._receive(
			14.9, [(MODEL_RM, 5.0), (RM, 9.9)]
		)
		original.cancel.assert_called_once()
		# 20.000 reserved - 14.900 received = 5.100 still reserved.
		self.assertAlmostEqual(replacement.reserved_qty, 5.1)

	def test_without_parts_the_row_lands_whole(self):
		stock_entry, lines, _original, _replacement = self._receive(14.9, [])
		self.assertEqual(
			[(line["qty"], line["t_warehouse"]) for line in lines], [(14.9, MODEL_RM)]
		)
		self.assertEqual(stock_entry.to_warehouse, MODEL_RM)

	def test_parts_not_adding_up_are_refused(self):
		with self.assertRaisesRegex(frappe.ValidationError, "add up to"):
			self._receive(14.9, [(MODEL_RM, 5.0), (RM, 9.0)])

	def test_part_landing_in_the_source_warehouse_is_refused(self):
		with self.assertRaisesRegex(frappe.ValidationError, "cannot be the same"):
			self._receive(14.9, [(MODEL_RM, 5.0), (self.WO_WAREHOUSE, 9.9)])
