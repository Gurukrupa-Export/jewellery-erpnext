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
	"""Create SNC returns the borrowed gold, Regular or customer's, to the store warehouse it
	was issued from, as ONE Make Receive line per row. When a customer's gold comes back and its
	Regular replacement came from several stores, a store transfer linked to the work order then
	gives each other store the customer's gold in the qty it lent: 14.900 issued from Central RM,
	replaced from Model Making 5.000 + Central 9.900 -> Central 9.900 + Model Making 5.000 back.
	With no issue from a store found, the receive lands as before.

	Two receive lines of one row out of a fully reserved work-order warehouse can be refused
	by ERPNext's reserved-stock check, which reads the balance it stored after the first."""

	ITEM = "F-G-22KT-91.75-Y"

	def setUp(self):
		self.stack = ExitStack()
		self.addCleanup(self.stack.close)
		self.stack.enter_context(
			patch.object(frappe, "get_system_settings", side_effect=_settings)
		)

	@classmethod
	def _row(cls, qty=14.9, customer="CUST-1", batch_no="CUST-B1"):
		return {
			"item_code": cls.ITEM,
			"batch_no": batch_no,
			"qty": qty,
			"custom_pure_qty": flt(qty * 0.9175, 3),
			"s_warehouse": "Waxing WO - T",
			"stock_reservation_entry": "SRE-1",
			"stock_reservation_entry_detail": None,
			"inventory_type": "Customer Goods" if customer else "Regular Stock",
			"batch_customer": customer,
		}

	@classmethod
	def _regular_row(cls, qty=14.9):
		return cls._row(qty, customer=None, batch_no="REG-B9")

	@staticmethod
	def _split_source():
		return {
			"batch_no": "REG-B1",
			"warehouse": MODEL_RM,
			"qty": 14.9,
			"sources": [
				{"batch_no": "REG-B1", "warehouse": MODEL_RM, "qty": 5.0},
				{"batch_no": "REG-B1", "warehouse": RM, "qty": 9.9},
			],
		}

	@classmethod
	def _issued(cls, warehouse, batch_no="CUST-B1"):
		return {(cls.ITEM, batch_no): warehouse}

	# ---- the Make Receive: one line per row, into the issue warehouse ----------------

	def test_split_customer_row_is_received_whole_into_its_issue_warehouse(self):
		item = snc._receive_item(
			self._row(), self._split_source(), False, self._issued(RM)
		)
		self.assertEqual(item["t_warehouse"], RM)
		self.assertEqual(item["qty"], 14.9)
		self.assertNotIn("t_warehouse_parts", item)

	def test_split_row_with_no_issue_found_lands_in_the_first_share_as_before(self):
		# No 'Material Transfer (WORK ORDER)' from a store warehouse: the old landing.
		for issued in (None, {}, self._issued(RM, batch_no="OTHER-BATCH")):
			item = snc._receive_item(self._row(), self._split_source(), False, issued)
			self.assertEqual(item["t_warehouse"], MODEL_RM)

	def test_unsplit_customer_row_returns_to_its_issue_warehouse(self):
		one_warehouse = {
			"batch_no": "REG-B1",
			"warehouse": RM,
			"qty": 14.9,
			"sources": [
				{"batch_no": "REG-B1", "qty": 5.0},
				{"batch_no": "REG-B2", "qty": 9.9},
			],
		}
		single_batch = {"batch_no": "REG-B1", "warehouse": RM, "qty": 14.9}
		for source in (one_warehouse, single_batch):
			self.assertEqual(
				snc._receive_item(self._row(), source, False, self._issued(POLISH_RM)),
				dict(self._row(), t_warehouse=POLISH_RM),
			)
			# No store issue found: its source warehouse, as before.
			self.assertEqual(
				snc._receive_item(self._row(), source, False, {}),
				dict(self._row(), t_warehouse=RM),
			)

	def test_regular_row_returns_to_its_issue_warehouse(self):
		# MWO-KGJPL-RI00913: 14.900 of Regular gold issued from Central RM, replaced by the
		# customer's gold from Central RM 9.900 + Model Making RM 5.000. The Regular gold is
		# received back whole into Central RM (the store transfer then passes shares on).
		row = self._regular_row()
		issued = self._issued(RM, batch_no="REG-B9")
		source = {
			"batch_no": "CUST-B7",
			"warehouse": MODEL_RM,
			"qty": 14.9,
			"sources": [
				{"batch_no": "CUST-B7", "warehouse": MODEL_RM, "qty": 5.0},
				{"batch_no": "CUST-B7", "warehouse": RM, "qty": 9.9},
			],
		}
		single = {"batch_no": "CUST-B7", "warehouse": POLISH_RM, "qty": 14.9}
		for replacement in (source, single):
			self.assertEqual(
				snc._receive_item(row, replacement, False, issued)["t_warehouse"], RM
			)

	def test_regular_row_with_no_issue_found_lands_as_before(self):
		row = self._regular_row()
		self.assertEqual(
			snc._receive_item(row, self._split_source(), False, {})["t_warehouse"],
			MODEL_RM,
		)

	def test_conversion_row_lands_in_its_source_warehouse(self):
		# Its mirror leg consumes the borrowed batch there and splits the owner's item back.
		item = snc._receive_item(
			self._row(), self._split_source(), True, self._issued(RM)
		)
		self.assertEqual(item, dict(self._row(), t_warehouse=MODEL_RM))

	# ---- the store transfer: the gold received back goes on to each store that lent ----

	def test_customer_gold_is_passed_on_to_the_other_store_that_lent(self):
		# MWO-KGJPL-BR04555: customer finding 14.900 issued from Central RM, settled by Regular
		# gold from Model Making RM 5.000 + Central RM 9.900. Received whole into Central RM,
		# then 5.000 of the customer's batch goes on to Model Making RM.
		moves = snc._rebalance_moves(
			[(self._row(), self._split_source(), False)], self._issued(RM)
		)
		self.assertEqual(len(moves), 1)
		move = moves[0]
		self.assertEqual(
			(move["s_warehouse"], move["t_warehouse"], move["qty"]), (RM, MODEL_RM, 5.0)
		)
		# The borrowed (customer's) batch itself, with its ownership -- not the replacement.
		self.assertEqual(move["batch_no"], "CUST-B1")
		self.assertEqual(move["inventory_type"], "Customer Goods")
		self.assertEqual(move["customer"], "CUST-1")
		self.assertEqual(
			move["custom_pure_qty"], flt(flt(14.9 * 0.9175, 3) * 5.0 / 14.9, 3)
		)

	def _ends(self, row, source, issued):
		landing = snc._receive_item(row, source, False, issued)["t_warehouse"]
		ends = {landing: row["qty"]}
		for move in snc._rebalance_moves([(row, source, False)], issued):
			self.assertEqual(move["s_warehouse"], landing)
			ends[move["s_warehouse"]] = flt(ends[move["s_warehouse"]] - move["qty"], 3)
			ends[move["t_warehouse"]] = flt(
				ends.get(move["t_warehouse"], 0) + move["qty"], 3
			)
		return {warehouse: qty for warehouse, qty in ends.items() if qty}

	def test_each_store_gets_back_what_it_lent(self):
		# A customer's gold back (Outright) and Regular gold back (Outwork) alike.
		source = self._split_source()
		for row in (self._row(), self._regular_row()):
			lent = {}
			for _batch, qty, _pure, warehouse in snc._split_pure_qty(
				source["sources"], row["custom_pure_qty"]
			):
				lent[warehouse] = flt(lent.get(warehouse, 0) + qty, 3)
			self.assertEqual(lent, {MODEL_RM: 5.0, RM: 9.9})
			# Issued from a store that lent, from one that lent nothing, or not found.
			for issued in (
				self._issued(RM, batch_no=row["batch_no"]),
				self._issued(POLISH_RM, batch_no=row["batch_no"]),
				{},
			):
				self.assertEqual(self._ends(row, source, issued), lent)

	def test_issue_store_that_lent_nothing_passes_every_share_on(self):
		moves = snc._rebalance_moves(
			[(self._row(), self._split_source(), False)], self._issued(POLISH_RM)
		)
		self.assertEqual(
			[(m["s_warehouse"], m["t_warehouse"], m["qty"]) for m in moves],
			[(POLISH_RM, MODEL_RM, 5.0), (POLISH_RM, RM, 9.9)],
		)

	def test_three_stores_make_two_moves(self):
		source = self._split_source()
		source["sources"] = [
			{"batch_no": "REG-B1", "warehouse": RM, "qty": 8.0},
			{"batch_no": "REG-B2", "warehouse": MODEL_RM, "qty": 4.9},
			{"batch_no": "REG-B3", "warehouse": POLISH_RM, "qty": 2.0},
		]
		moves = snc._rebalance_moves([(self._row(), source, False)], self._issued(RM))
		self.assertEqual(
			[(m["s_warehouse"], m["t_warehouse"], m["qty"]) for m in moves],
			[(RM, MODEL_RM, 4.9), (RM, POLISH_RM, 2.0)],
		)

	def test_regular_gold_back_is_passed_on_to_the_other_store_that_lent(self):
		# Outwork: Regular gold issued from Central RM, replaced by the customer's gold from
		# Central RM 9.900 + Model Making RM 5.000. Received whole into Central RM, then 5.000
		# of the Regular batch goes on to Model Making RM, which gave up 5.000.
		moves = snc._rebalance_moves(
			[(self._regular_row(), self._split_source(), False)],
			self._issued(RM, batch_no="REG-B9"),
		)
		self.assertEqual(
			[
				(m["batch_no"], m["s_warehouse"], m["t_warehouse"], m["qty"])
				for m in moves
			],
			[("REG-B9", RM, MODEL_RM, 5.0)],
		)
		# Moved as Regular gold, with no customer.
		self.assertEqual(
			(moves[0]["inventory_type"], moves[0]["customer"]), ("Regular Stock", None)
		)

	def test_outwork_regular_gold_back_to_three_stores(self):
		# MWO-KGJPL-BR00196 (dummy cloud site): 6.580 of Regular finding issued from Central
		# RM, replaced by GJCU0009's finding from Central RM 1.580 + 1.218, Model Making RM
		# 2.935 and Waxing RM 0.847. Received whole into Central RM; Model Making RM and Waxing
		# RM each get their share of the Regular batch back.
		row = self._row(qty=6.58, customer=None, batch_no="REG-W607C")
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
		issued = self._issued(RM, batch_no="REG-W607C")
		moves = snc._rebalance_moves([(row, source, False)], issued)
		self.assertEqual(
			[(m["s_warehouse"], m["t_warehouse"], m["qty"]) for m in moves],
			[(RM, MODEL_RM, 2.935), (RM, WAXING_RM, 0.847)],
		)
		self.assertEqual(
			self._ends(row, source, issued),
			{RM: 2.798, MODEL_RM: 2.935, WAXING_RM: 0.847},
		)

	def test_one_other_store_that_lent_gets_the_whole_row_back(self):
		# MWO-KGJPL-PE04081-001-2-91.75-Y-01 (dummy cloud site): GJCU0009's 2.500 issued from
		# Central RM, which held no Regular gold of the item, so the replacement came from
		# Model Making RM alone. The customer's gold was received back into Central RM and
		# no store transfer followed: Central RM read 2.500 high, Model Making RM 2.500 low.
		row = self._row(qty=2.5)
		issued = self._issued(RM)
		single_batch = {"batch_no": "REG-JA595", "warehouse": MODEL_RM, "qty": 2.5}
		split_in_one_store = {
			"batch_no": "REG-JA595",
			"warehouse": MODEL_RM,
			"qty": 2.5,
			"sources": [
				{"batch_no": "REG-JA595", "warehouse": MODEL_RM, "qty": 1.5},
				{"batch_no": "REG-JA596", "qty": 1.0},
			],
		}
		for source in (single_batch, split_in_one_store):
			moves = snc._rebalance_moves([(row, source, False)], issued)
			self.assertEqual(
				[
					(m["batch_no"], m["s_warehouse"], m["t_warehouse"], m["qty"])
					for m in moves
				],
				[("CUST-B1", RM, MODEL_RM, 2.5)],
			)
			self.assertEqual(
				(moves[0]["inventory_type"], moves[0]["customer"]),
				("Customer Goods", "CUST-1"),
			)
			self.assertEqual(moves[0]["custom_pure_qty"], 2.294)
			# Each store ends where it physically is: Model Making RM got its 2.500 back.
			self.assertEqual(self._ends(row, source, issued), {MODEL_RM: 2.5})

	def test_outwork_regular_gold_back_to_the_one_other_store_that_lent(self):
		row = self._regular_row(qty=2.5)
		single = {"batch_no": "CUST-B7", "warehouse": MODEL_RM, "qty": 2.5}
		issued = self._issued(RM, batch_no="REG-B9")
		moves = snc._rebalance_moves([(row, single, False)], issued)
		self.assertEqual(
			[(m["batch_no"], m["s_warehouse"], m["t_warehouse"], m["qty"]) for m in moves],
			[("REG-B9", RM, MODEL_RM, 2.5)],
		)
		self.assertEqual(
			(moves[0]["inventory_type"], moves[0]["customer"]), ("Regular Stock", None)
		)

	def test_no_store_transfer_when_received_into_the_one_store_that_lent(self):
		single = {"batch_no": "REG-B1", "warehouse": MODEL_RM, "qty": 14.9}
		# Issued from the store that lent, or no store issue found (it lands there).
		for issued in (self._issued(MODEL_RM), {}):
			self.assertEqual(
				snc._rebalance_moves([(self._row(), single, False)], issued), []
			)

	def test_no_store_transfer_for_a_conversion(self):
		single = {"batch_no": "REG-B1", "warehouse": MODEL_RM, "qty": 14.9}
		self.assertEqual(
			snc._rebalance_moves([(self._row(), single, True)], self._issued(RM)), []
		)
		self.assertEqual(
			snc._rebalance_moves(
				[(self._row(), self._split_source(), True)], self._issued(RM)
			),
			[],
		)

	def test_one_store_transfer_per_owner(self):
		# A customer's gold and Regular gold back in the same settlement: one entry each, as
		# the header carries the owner.
		moves = snc._rebalance_moves(
			[
				(self._row(), self._split_source(), False),
				(self._regular_row(), self._split_source(), False),
			],
			{**self._issued(RM), **self._issued(RM, batch_no="REG-B9")},
		)
		built = []

		class _FakeStockEntry(frappe._dict):
			"""Just what _submit_rebalance_transfer touches; no database."""

			def append(self, table, row):
				row = frappe._dict(row)
				self.setdefault(table, []).append(row)
				return row

			def insert(self, **kwargs):
				pass

		def new_doc(doctype):
			se = _FakeStockEntry(name=f"STE-{len(built) + 1}", flags=frappe._dict())
			built.append(se)
			return se

		with (
			patch.object(snc.frappe, "new_doc", side_effect=new_doc),
			patch.object(snc, "_submit_consuming_stock_entry"),
		):
			names = snc._create_rebalance_transfer(
				frappe._dict(name="MWO-1", company="Test Co"),
				frappe._dict(branch="BR-1"),
				moves,
			)
		self.assertEqual(names, "STE-1, STE-2")
		self.assertEqual(
			sorted((se.inventory_type, se._customer or "") for se in built),
			[("Customer Goods", "CUST-1"), ("Regular Stock", "")],
		)
		for se in built:
			owners = {(row.inventory_type, row.customer or None) for row in se["items"]}
			self.assertEqual(len(owners), 1)

	def test_no_moves_create_no_entry(self):
		with patch.object(snc.frappe, "new_doc") as new_doc:
			self.assertIsNone(snc._create_rebalance_transfer(frappe._dict(), None, []))
		new_doc.assert_not_called()

	def test_store_transfer_is_linked_to_the_work_order(self):
		# A real, unsaved Stock Entry: only insert/submit are kept off the database.
		se = frappe.new_doc("Stock Entry")
		se.insert = lambda **kwargs: None
		se.name = "STE-REBALANCE"
		moves = snc._rebalance_moves(
			[(self._row(), self._split_source(), False)], self._issued(RM)
		)
		with (
			patch.object(snc.frappe, "new_doc", return_value=se),
			patch.object(snc, "_submit_consuming_stock_entry") as submit,
		):
			name = snc._create_rebalance_transfer(
				frappe._dict(name="MWO-1", company="Test Co"),
				frappe._dict(branch="BR-1"),
				moves,
			)
		self.assertEqual(name, "STE-REBALANCE")
		submit.assert_called_once_with(se)
		# Not booked to the order's current operation (set_manufacturing_refs is told so).
		self.assertTrue(se.flags.skip_manufacturing_refs)
		self.assertEqual(se.stock_entry_type, "Material Transfer")
		self.assertEqual((se.add_to_transit, se.auto_created), (0, 1))
		# Linked to the order, so it shows among the order's Stock Entries.
		self.assertEqual(se.manufacturing_work_order, "MWO-1")
		self.assertIn("MWO-1", se.remarks)
		self.assertEqual((se.from_warehouse, se.to_warehouse), (RM, MODEL_RM))
		self.assertEqual(len(se.items), 1)
		line = se.items[0]
		self.assertEqual(
			(
				line.batch_no,
				line.qty,
				line.s_warehouse,
				line.t_warehouse,
				line.customer,
			),
			("CUST-B1", 5.0, RM, MODEL_RM, "CUST-1"),
		)
		# Store-to-store only: no operation is stamped, so no MOP Log / reservation bridge.
		self.assertFalse(se.get("manufacturing_operation"))
		self.assertFalse(line.get("manufacturing_operation"))

	def test_request_id_is_unchanged_for_a_whole_receive(self):
		mwo = frappe._dict(name="MWO-1")
		item = snc._receive_item(
			self._row(), self._split_source(), False, self._issued(RM)
		)
		self.assertEqual(
			snc._snc_request_id(mwo, RM, [item]),
			snc._snc_request_id(mwo, RM, [dict(self._row(), t_warehouse=RM)]),
		)

	# ---- finding the issue warehouse ------------------------------------------------

	def test_issue_warehouse_is_the_first_store_issue_of_the_batch(self):
		issues = [
			# Batch on the row itself, or only in its Serial and Batch Bundle.
			frappe._dict(
				item_code=self.ITEM,
				batch_no=None,
				bundle_batch_no="CUST-B1",
				s_warehouse=RM,
			),
			frappe._dict(
				item_code=self.ITEM,
				batch_no="CUST-B1",
				bundle_batch_no=None,
				s_warehouse=MODEL_RM,
			),
			frappe._dict(
				item_code=self.ITEM,
				batch_no="REG-B9",
				bundle_batch_no="REG-B9",
				s_warehouse=POLISH_RM,
			),
			# Another batch of the same item: ignored.
			frappe._dict(
				item_code=self.ITEM,
				batch_no="OTHER",
				bundle_batch_no=None,
				s_warehouse=MODEL_RM,
			),
		]
		rows = [self._row(), self._regular_row(), self._row(batch_no="NEVER-ISSUED")]
		with patch.object(snc.frappe.db, "sql", return_value=issues) as sql:
			found = snc._issue_warehouses("MWO-1", rows, [RM, MODEL_RM, POLISH_RM])
		self.assertEqual(
			found,
			{(self.ITEM, "CUST-B1"): RM, (self.ITEM, "REG-B9"): POLISH_RM},
		)
		params = sql.call_args[0][1]
		self.assertEqual(params["mwo"], "MWO-1")
		self.assertEqual(params["items"], (self.ITEM,))
		self.assertEqual(params["warehouses"], (RM, MODEL_RM, POLISH_RM))

	def test_issue_lookup_needs_batches_and_store_warehouses(self):
		with patch.object(snc.frappe.db, "sql") as sql:
			self.assertEqual(
				snc._issue_warehouses("MWO-1", [self._row(batch_no=None)], [RM]), {}
			)
			self.assertEqual(snc._issue_warehouses("MWO-1", [self._row()], []), {})
		sql.assert_not_called()

	def test_issue_lookup_query_runs(self):
		# The real query, on a work order with no entries: no issue, so the old landing.
		self.assertEqual(
			snc._issue_warehouses("MWO-DOES-NOT-EXIST", [self._row()], [RM, MODEL_RM]),
			{},
		)
