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
WAXING_RM = "Waxing RM - T"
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

	def _settle_with_lender(self, lent_qty, store_warehouse=RM, sources=(RM,)):
		"""create_snc for an Outwork order (OWNER) whose two rows of GOLD_22 -- A 5 g first,
		then B 1 g -- must be settled while the store holds only 2 g of OWNER's GOLD_22 (in
		``store_warehouse``). Another work order holds ``lent_qty`` g of it as borrowed gold.
		The real finders run over the stubbed store; the swap is simulated by putting the
		lent gold into the deferred receive warehouse (RM)."""
		consumable = {("S-2G", store_warehouse): 2.0}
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
			"_get_snc_source_warehouses": {"return_value": list(sources)},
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

	def test_deferred_row_lands_its_store_share_where_that_share_is(self):
		# Review witness (PR #2122 @ 440896f1): row A's 2 g store share sits in Model Making
		# RM, its 3 g lent part comes into Central RM by the swap. Received whole into
		# Central RM, the settlement check refused it (Central RM received 6.0, replacement
		# taken 4.0). Now row A lands Model Making RM 2.0 + Central RM 3.0, row B (all lent)
		# Central RM 1.0, and the closing transfer draws from the same stores.
		calls = self._settle_with_lender(
			4.0, store_warehouse=MODEL_RM, sources=(RM, MODEL_RM)
		)
		receive_items = calls["trigger_make_receive"].call_args.kwargs["receive_items"]
		self.assertEqual(
			[
				(r["batch_no"], r["t_warehouse"], r.get("t_warehouse_parts"))
				for r in receive_items
			],
			[("REG-A", MODEL_RM, [(MODEL_RM, 2.0), (RM, 3.0)]), ("REG-B", RM, None)],
		)
		# Each store gives exactly what it got back: Central RM 4.0 (3.0 + 1.0 lent),
		# Model Making RM 2.0. Which row draws which batch is not fixed (same item, same
		# owner); the totals per store are what the settlement check and the stock rely on.
		transfer = calls["create_material_transfer_work_order"].call_args[0][2]
		drawn = {}
		for r in transfer:
			drawn[r["s_warehouse"]] = flt(drawn.get(r["s_warehouse"], 0) + r["qty"], 3)
		self.assertEqual(drawn, {RM: 4.0, MODEL_RM: 2.0})
		self.assertEqual(
			sorted({r["batch_no"] for r in transfer if r["s_warehouse"] == MODEL_RM}),
			["S-2G"],
		)

	def test_store_and_lender_short_throws_before_anything_is_booked(self):
		with self.assertRaises(frappe.ValidationError):
			# 2 g in store + 3 g lent cannot cover 5 g + 1 g.
			self._settle_with_lender(3.0)
		self.assertFalse(snc.trigger_make_receive.called)


class TestSNCSplitReceive(IntegrationTestCase):
	"""Create SNC receives the borrowed gold, Regular or customer's, into the store
	warehouse(s) its replacement is drawn from, in the qty drawn from each: the Material
	Receive (WORK ORDER) target is the closing Material Transfer (WORK ORDER) source.

	- One store: MWO-KGJPL-PE04081-001-2-91.75-Y-01, GJCU0009's 2.500 issued from Central RM
	  and replaced from Model Making RM, is received into Model Making RM. It used to land in
	  Central RM, leaving Central RM 2.500 high and Model Making RM 2.500 low.
	- Several stores: Central RM 5.000 + Model Making RM 2.500 taken -> the same received, as
	  one receive row whose landing is split into lines (its reservation settled once).
	- A settlement whose receive would land anywhere else is refused before the closing
	  transfer, and the whole request rolls back."""

	ITEM = "M-G-22KT-91.75-Y"

	def setUp(self):
		self.stack = ExitStack()
		self.addCleanup(self.stack.close)
		self.stack.enter_context(
			patch.object(frappe, "get_system_settings", side_effect=_settings)
		)

	@classmethod
	def _row(cls, qty=7.5, customer="GJCU0009", batch_no="CUST-71-A"):
		return {
			"item_code": cls.ITEM,
			"batch_no": batch_no,
			"qty": qty,
			"custom_pure_qty": flt(qty * 0.9175, 3),
			"s_warehouse": "Central WO - T",
			"stock_reservation_entry": "SRE-1",
			"stock_reservation_entry_detail": None,
			"inventory_type": "Customer Goods" if customer else "Regular Stock",
			"batch_customer": customer,
		}

	@classmethod
	def _regular_row(cls, qty=7.5):
		return cls._row(qty, customer=None, batch_no="REG-B9")

	@staticmethod
	def _single(warehouse, qty=2.5):
		return {"batch_no": "REG-JA595", "warehouse": warehouse, "qty": qty}

	@staticmethod
	def _two_stores():
		# Case 2: Regular gold for settlement from Central RM 5.000 + Model Making RM 2.500.
		return {
			"batch_no": "REG-B1",
			"warehouse": RM,
			"qty": 7.5,
			"sources": [
				{"batch_no": "REG-B1", "warehouse": RM, "qty": 5.0},
				{"batch_no": "REG-B2", "warehouse": MODEL_RM, "qty": 2.5},
			],
		}

	def _transfer_rows(self, row, source):
		"""The closing transfer rows create_snc builds for ``row`` (same-item rows)."""
		parts = (
			snc._split_pure_qty(source["sources"], row["custom_pure_qty"])
			if source.get("sources")
			else [(source["batch_no"], row["qty"], row["custom_pure_qty"], None)]
		)
		return [
			{
				"item_code": row["item_code"],
				"qty": qty,
				"batch_no": batch,
				"s_warehouse": warehouse or source["warehouse"],
				"t_warehouse": row["s_warehouse"],
			}
			for batch, qty, _pure, warehouse in parts
		]

	# ---- the Make Receive lands where the replacement is drawn from -----------------

	def test_one_other_store_receives_the_whole_row(self):
		# PE04081: issued from Central RM, replaced from Model Making RM alone.
		item = snc._receive_item(self._row(2.5), self._single(MODEL_RM), False)
		self.assertEqual((item["t_warehouse"], item["qty"]), (MODEL_RM, 2.5))
		self.assertNotIn("t_warehouse_parts", item)

	def test_same_store_receives_the_whole_row(self):
		# Case 1: Central RM -> Central WO, then Central WO -> Central RM.
		item = snc._receive_item(self._row(2.5), self._single(RM), False)
		self.assertEqual(item["t_warehouse"], RM)
		self.assertNotIn("t_warehouse_parts", item)

	def test_batches_of_one_store_receive_whole_into_it(self):
		source = {
			"batch_no": "REG-B1",
			"warehouse": MODEL_RM,
			"qty": 7.5,
			"sources": [
				{"batch_no": "REG-B1", "qty": 5.0},
				{"batch_no": "REG-B2", "warehouse": MODEL_RM, "qty": 2.5},
			],
		}
		item = snc._receive_item(self._row(), source, False)
		self.assertEqual(item["t_warehouse"], MODEL_RM)
		self.assertNotIn("t_warehouse_parts", item)

	def test_two_stores_receive_one_line_each_in_the_qty_taken(self):
		# Case 2: one receive row, its landing split Central RM 5.000 + Model Making 2.500.
		for row in (self._row(), self._regular_row()):
			item = snc._receive_item(row, self._two_stores(), False)
			self.assertEqual(item["qty"], 7.5)
			self.assertEqual(item["t_warehouse_parts"], [(RM, 5.0), (MODEL_RM, 2.5)])
			self.assertEqual(item["t_warehouse"], RM)

	def test_three_stores_parts_add_up_to_the_row_exactly(self):
		# MWO-KGJPL-BR00196 shape: 6.580 from Model Making 2.935, Central 1.580 + 1.218,
		# Waxing 0.847 -> Model Making 2.935, Central 2.798, Waxing 0.847.
		source = {
			"batch_no": "CUST-100",
			"warehouse": MODEL_RM,
			"qty": 6.58,
			"sources": [
				{"batch_no": "CUST-100", "warehouse": MODEL_RM, "qty": 2.935},
				{"batch_no": "CUST-17", "warehouse": RM, "qty": 1.58},
				{"batch_no": "CUST-100", "warehouse": RM, "qty": 1.218},
				{"batch_no": "CUST-100", "warehouse": WAXING_RM, "qty": 0.847},
			],
		}
		parts = snc._receive_item(self._regular_row(6.58), source, False)[
			"t_warehouse_parts"
		]
		self.assertEqual(parts, [(MODEL_RM, 2.935), (RM, 2.798), (WAXING_RM, 0.847)])
		self.assertEqual(flt(sum(qty for _w, qty in parts), 3), 6.58)

	def test_conversion_row_lands_in_its_source_warehouse(self):
		# Its mirror leg consumes the borrowed batch there and splits the owner's item back.
		item = snc._receive_item(self._row(), self._two_stores(), True)
		self.assertEqual(item, dict(self._row(), t_warehouse=RM))

	# ---- the settlement check: receive targets == replacement sources ---------------

	def test_receive_matches_replacement_for_each_case(self):
		for row, source in (
			(self._row(2.5), self._single(MODEL_RM)),
			(self._row(2.5), self._single(RM)),
			(self._row(), self._two_stores()),
			(self._regular_row(), self._two_stores()),
		):
			item = snc._receive_item(row, source, False)
			snc._assert_receive_matches_replacement(
				"MWO-1", [item], self._transfer_rows(row, source)
			)

	def test_receive_into_another_store_is_refused(self):
		# The PE04081 settlement as it was booked: received into Central RM, replacement
		# taken from Model Making RM.
		row = self._row(2.5)
		item = dict(row, t_warehouse=RM)
		with self.assertRaises(frappe.ValidationError) as caught:
			snc._assert_receive_matches_replacement(
				"MWO-1", [item], self._transfer_rows(row, self._single(MODEL_RM))
			)
		self.assertIn("Model Making RM", str(caught.exception))

	def test_receive_not_split_like_the_replacement_is_refused(self):
		# Case 2 received whole into Central RM: 7.500 vs 5.000 taken there.
		row = self._row()
		item = dict(row, t_warehouse=RM)
		with self.assertRaises(frappe.ValidationError):
			snc._assert_receive_matches_replacement(
				"MWO-1", [item], self._transfer_rows(row, self._two_stores())
			)

	def test_check_compares_item_by_item(self):
		row = self._row(2.5)
		finding = dict(self._row(1.5), item_code="F-G-22KT-91.75-Y-SW", batch_no="F-1")
		items = [
			snc._receive_item(row, self._single(MODEL_RM), False),
			snc._receive_item(finding, self._single(RM, 1.5), False),
		]
		rows = self._transfer_rows(row, self._single(MODEL_RM)) + self._transfer_rows(
			finding, dict(self._single(RM, 1.5), batch_no="F-REG")
		)
		snc._assert_receive_matches_replacement("MWO-1", items, rows)
		# The metal received where the finding's replacement came from: refused.
		items[0] = dict(row, t_warehouse=RM)
		with self.assertRaises(frappe.ValidationError):
			snc._assert_receive_matches_replacement("MWO-1", items, rows)

	def test_check_allows_three_decimal_rounding(self):
		row = self._row(2.5)
		item = dict(row, t_warehouse=MODEL_RM, qty=2.5004)
		snc._assert_receive_matches_replacement(
			"MWO-1", [item], self._transfer_rows(row, self._single(MODEL_RM))
		)

	# ---- idempotency key ------------------------------------------------------------

	def test_request_id_is_unchanged_for_a_whole_receive(self):
		mwo = frappe._dict(name="MWO-1")
		item = snc._receive_item(self._row(2.5), self._single(MODEL_RM), False)
		self.assertEqual(
			snc._snc_request_id(mwo, MODEL_RM, [item]),
			snc._snc_request_id(mwo, MODEL_RM, [dict(self._row(2.5), t_warehouse=MODEL_RM)]),
		)

	def test_request_id_differs_for_a_different_split(self):
		mwo = frappe._dict(name="MWO-1")
		item = snc._receive_item(self._row(), self._two_stores(), False)
		other = dict(item, t_warehouse_parts=[(RM, 2.5), (MODEL_RM, 5.0)])
		whole = dict(self._row(), t_warehouse=RM)
		ids = {snc._snc_request_id(mwo, RM, [x]) for x in (item, other, whole)}
		self.assertEqual(len(ids), 3)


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
		self.assertEqual(self.parts({}, 7.5, RM, 0.001), [(RM, 7.5)])

	def test_parts_split_the_landing(self):
		row = {"t_warehouse_parts": [(RM, 5.0), (MODEL_RM, 2.5)]}
		self.assertEqual(self.parts(row, 7.5, RM, 0.001), [(RM, 5.0), (MODEL_RM, 2.5)])

	def test_parts_accept_dicts(self):
		row = {
			"t_warehouse_parts": [
				{"warehouse": RM, "qty": 5.0},
				{"warehouse": MODEL_RM, "qty": 2.5},
			]
		}
		self.assertEqual(self.parts(row, 7.5, RM, 0.001), [(RM, 5.0), (MODEL_RM, 2.5)])

	def test_parts_not_adding_up_throw(self):
		row = {"t_warehouse_parts": [(RM, 5.0), (MODEL_RM, 2.0)]}
		with self.assertRaises(frappe.ValidationError):
			self.parts(row, 7.5, RM, 0.001)

	def test_part_without_qty_throws(self):
		row = {"t_warehouse_parts": [(RM, 7.5), (MODEL_RM, 0)]}
		with self.assertRaises(frappe.ValidationError):
			self.parts(row, 7.5, RM, 0.001)
