# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""A casting draw out of the employee's shared MSL warehouse takes its OWN tree's metal first.

Every tree for one operator issues into the same MSL warehouse. The casting gain draw
(``Material Transfer (WORK ORDER)``, ``main_slip_inject``) is stamped with the tree it casts, but its
batches came from customer-first FIFO over the whole warehouse. So a Regular Stock tree's draw took
another tree's customer batch and left its own company metal behind, and the customer tree's
Receive later had nothing of its ownership left: "short by 1.8 ... Only 0.0 ... (nothing) ... the
warehouse also holds metal under a different ownership" (GEPL-TR-26-00360 on gepl-prod; on the KGGK
copy KGJPL-TR-26-00437's GJCU0009 metal was drawn by trees 00439, 00453 and 00455).

These tests pin the rule: the tree's own batches (each only up to what the tree still owes on it),
then other batches of the tree's owner, never more of an owner than the tree issued, and never
another owner's metal; a draw the tree cannot cover is refused. Ordering alone let a tree that issued
0.375 g of a customer's gold draw more of it from the same batch (KGJPL-TR-26-00439 / -00513 on the
KGGK dummy, GEPL-TR-26-00591 on gepl-prod). They also pin the gate (only a consuming, tree-stamped
draw out of that tree's own MSL is steered), that the destination reservable check still applies,
and that an untagged draw keeps customer-first FIFO.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase

from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events import (
	main_slip_inject as msi,
)
from jewellery_erpnext.jewellery_erpnext.doctype.tree_number.doc_events import (
	tree_stock_entry as tes,
)

TREE = "GEPL-TR-26-00360"
MSL = "Casting MSL WH 1 - GEPL"
DEPT_WO = "Casting WO - GEPL"
METAL = "M-G-18KT-75.4-Y"

REGULAR = ("Regular Stock", None)
CUST_A = ("Customer Goods", "CUST-A")
CUST_B = ("Customer Goods", "CUST-B")

# Oldest first: plain consume-order FIFO takes the customer batches before the company ones.
BATCHES = {
	"CG-B-1": (CUST_B, "2026-10-01 00:00:00"),
	"CG-A-1": (CUST_A, "2026-10-02 00:00:00"),
	"CG-A-2": (CUST_A, "2026-10-03 00:00:00"),
	"REG-1": (REGULAR, "2026-10-04 00:00:00"),
	"REG-OWN": (REGULAR, "2026-10-05 00:00:00"),
	"CG-NOCUST": (("Customer Goods", None), "2026-10-06 00:00:00"),
}


def _ranks(names, with_no_wastage=False):
	"""``batch_priority_map`` over ``BATCHES``: the shape the real one returns."""
	out = {}
	for name in names:
		if name not in BATCHES:
			continue
		(inv, cust), creation = BATCHES[name]
		out[name] = frappe._dict(
			inventory_type=inv, customer=cust, creation=creation, no_wastage=False
		)
	return out


def _pool(*pairs):
	return [frappe._dict(batch_no=b, qty=q) for b, q in pairs]


def _claim(own=None, tiers=(REGULAR,), tier_owed=None):
	"""A ``tree_draw_claim`` result. ``own`` is ``{batch: owed}``; ``tier_owed`` defaults to ``own``
	summed per owner, so a tier with no own batch left must be given explicitly."""
	own = dict(own or {})
	if tier_owed is None:
		tier_owed = {}
		for batch_no, qty in own.items():
			tier = BATCHES[batch_no][0]
			tier_owed[tier] = tier_owed.get(tier, 0.0) + qty
	return frappe._dict(tree=TREE, own=own, tiers=set(tiers), tier_owed=dict(tier_owed))


def _draw_row(qty, t_wh=DEPT_WO):
	return {
		"item_code": METAL,
		"s_warehouse": MSL,
		"t_warehouse": t_wh,
		"qty": qty,
		"serial_no": None,
		"batch_no": None,
	}


def _msl_row(batch_no, qty, into_msl=True):
	return frappe._dict(
		batch_no=batch_no,
		qty=qty,
		t_warehouse=MSL if into_msl else DEPT_WO,
		s_warehouse=None if into_msl else MSL,
	)


class _FakeSE(SimpleNamespace):
	"""Just enough Stock Entry for the FIFO dispatcher (``se.items`` must be the row list)."""

	def get(self, key, default=None):
		return getattr(self, key, default)

	def set(self, key, value):
		setattr(self, key, value)

	def append(self, key, value):
		getattr(self, key).append(value)


def _casting_draw(qty, tree=TREE):
	return _FakeSE(
		stock_entry_type=msi.MATERIAL_TRANSFER_STOCK_ENTRY_TYPE,
		custom_tree_number=tree,
		posting_date="2026-11-30",
		posting_time="10:00:00",
		items=[_draw_row(qty)],
		flags=frappe._dict(),
	)


class TestTreeDrawClaim(IntegrationTestCase):
	"""``tree_stock_entry.tree_draw_claim``: own batches still owed + every tier ever issued."""

	def _claim(self, rows):
		with patch.object(
			tes, "_tree_msl_rows", return_value=rows
		) as mock_rows, patch.object(tes, "batch_priority_map", side_effect=_ranks):
			out = tes.tree_draw_claim(TREE, METAL, MSL)
		mock_rows.assert_called_once_with(TREE, METAL, MSL)
		return out

	def test_own_is_the_positive_net_and_tiers_include_fully_drawn_batches(self):
		claim = self._claim(
			[
				_msl_row("CG-A-1", 5.0),
				_msl_row("CG-A-1", 5.0, into_msl=False),  # fully drawn back out
				_msl_row("REG-OWN", 3.0),
				_msl_row("REG-OWN", 1.0, into_msl=False),
			]
		)
		self.assertEqual(claim.own, {"REG-OWN": 2.0})
		# CG-A-1 is netted to zero but still says the tree holds CUST-A metal.
		self.assertEqual(claim.tiers, {CUST_A, REGULAR})
		# ...yet nothing more of CUST-A may be drawn: only the owed Regular Stock is left.
		self.assertEqual(claim.tier_owed, {REGULAR: 2.0})

	def test_tier_owed_is_the_issued_split_less_what_was_drawn(self):
		# The reported shape: 0.375 of a customer's gold + 1.25 company gold, 0.1 g of the
		# customer's already drawn by an earlier work order of the same tree.
		claim = self._claim(
			[
				_msl_row("CG-A-1", 0.375),
				_msl_row("REG-OWN", 1.25),
				_msl_row("CG-A-1", 0.1, into_msl=False),
			]
		)
		self.assertAlmostEqual(claim.tier_owed[CUST_A], 0.275, places=6)
		self.assertAlmostEqual(claim.tier_owed[REGULAR], 1.25, places=6)
		self.assertEqual(claim.tree, TREE)

	def test_customer_goods_without_customer_counts_as_regular_stock(self):
		claim = self._claim([_msl_row("CG-NOCUST", 2.0)])
		self.assertEqual(claim.tiers, {REGULAR})

	def test_none_when_the_tree_issued_nothing_of_the_item_there(self):
		self.assertIsNone(self._claim([]))
		# Rows that only ever left MSL name no issued ownership either.
		self.assertIsNone(self._claim([_msl_row("REG-1", 1.0, into_msl=False)]))


class TestTreeDrawClaimGate(IntegrationTestCase):
	"""``main_slip_inject._tree_draw_claim``: which draws are steered at all."""

	def _gate(self, se, s_wh=MSL, mode=None, tree_msl=MSL):
		real_get_value = frappe.db.get_value

		def get_value(doctype, *args, **kwargs):
			if doctype == "Tree Number":
				return tree_msl
			return real_get_value(doctype, *args, **kwargs)

		with patch.object(
			msi.frappe.db, "get_value", side_effect=get_value
		) as mock_get_value, patch.object(
			tes, "tree_draw_claim", return_value="CLAIM"
		) as mock_claim:
			out = msi._tree_draw_claim(se, METAL, s_wh, mode)
		return out, mock_get_value, mock_claim

	def test_consuming_draw_from_the_trees_own_msl_is_steered(self):
		out, _gv, mock_claim = self._gate(_casting_draw(1.0))
		self.assertEqual(out, "CLAIM")
		mock_claim.assert_called_once_with(TREE, METAL, MSL)

	def test_untagged_entry_is_left_alone_without_a_query(self):
		for se in (_casting_draw(1.0, tree=None), SimpleNamespace(posting_date="x")):
			out, mock_get_value, mock_claim = self._gate(se)
			self.assertIsNone(out)
			mock_claim.assert_not_called()
			self.assertFalse(
				any(
					c.args[:1] == ("Tree Number",)
					for c in mock_get_value.call_args_list
				)
			)

	def test_non_string_tree_value_is_ignored(self):
		out, _gv, mock_claim = self._gate(_casting_draw(1.0, tree=MagicMock()))
		self.assertIsNone(out)
		mock_claim.assert_not_called()

	def test_loss_write_off_is_not_steered(self):
		out, _gv, mock_claim = self._gate(_casting_draw(1.0), mode="loss")
		self.assertIsNone(out)
		mock_claim.assert_not_called()

	def test_draw_from_another_warehouse_is_not_steered(self):
		# The tree's Issue leg draws from the department RM warehouse, not its MSL.
		out, _gv, mock_claim = self._gate(_casting_draw(1.0), s_wh="Waxing RM - GEPL")
		self.assertIsNone(out)
		mock_claim.assert_not_called()

	def test_tree_whose_msl_differs_is_not_steered(self):
		out, _gv, mock_claim = self._gate(
			_casting_draw(1.0), tree_msl="Other MSL - GEPL"
		)
		self.assertIsNone(out)
		mock_claim.assert_not_called()


class TestCastingDrawTakesTreeMetalFirst(IntegrationTestCase):
	"""``_expand_source_rows_for_fifo`` with a claim: own -> owner's -> the old order."""

	def _expand(self, pool, need, claim):
		with patch.object(
			msi, "capped_auto_batch_nos", return_value=pool
		), patch.object(
			msi, "_select_fifo_batches_reservable_at_dest", return_value=None
		), patch.object(msi, "_tree_draw_claim", return_value=claim), patch.object(
			msi, "batch_priority_map", side_effect=_ranks
		), patch.object(msi.frappe, "get_cached_value", return_value=1):
			return msi._expand_source_rows_for_fifo(
				_casting_draw(need), _draw_row(need)
			)

	def test_regular_stock_tree_draws_its_own_batch_not_another_trees_customer_metal(
		self,
	):
		out = self._expand(
			_pool(("CG-B-1", 5.0), ("REG-1", 5.0), ("REG-OWN", 5.0)),
			2.0,
			_claim(own={"REG-OWN": 5.0}, tiers={REGULAR}),
		)
		self.assertEqual([(r["batch_no"], r["qty"]) for r in out], [("REG-OWN", 2.0)])
		self.assertEqual(out[0]["inventory_type"], "Regular Stock")
		self.assertNotIn("customer", out[0])

	def test_own_batch_gone_falls_to_same_owner_before_anyone_else(self):
		out = self._expand(
			_pool(("CG-B-1", 5.0), ("REG-1", 5.0)),
			2.0,
			_claim(own={"REG-OWN": 2.0}, tiers={REGULAR}),
		)
		self.assertEqual([r["batch_no"] for r in out], ["REG-1"])

	def test_customer_tree_takes_its_own_customers_metal_not_another_customers(self):
		out = self._expand(
			_pool(("CG-B-1", 5.0), ("CG-A-2", 5.0), ("REG-1", 5.0)),
			1.5,
			_claim(own={}, tiers={CUST_A}, tier_owed={CUST_A: 1.5}),
		)
		self.assertEqual([(r["batch_no"], r["qty"]) for r in out], [("CG-A-2", 1.5)])
		self.assertEqual(out[0]["inventory_type"], "Customer Goods")
		self.assertEqual(out[0]["customer"], "CUST-A")

	def test_need_beyond_what_the_tree_issued_is_refused_not_drawn_from_others(self):
		# The tree owes 1 g of Regular Stock. Before, the 2 g it could not cover came from
		# whatever else sat in the shared warehouse; now the draw is refused.
		with self.assertRaises(frappe.ValidationError) as ctx:
			self._expand(
				_pool(("REG-1", 5.0), ("CG-B-1", 5.0), ("REG-OWN", 1.0)),
				3.0,
				_claim(own={"REG-OWN": 1.0}, tiers={REGULAR}),
			)
		self.assertIn(TREE, str(ctx.exception))
		self.assertIn("Regular Stock", str(ctx.exception))

	def _picked(self, out):
		return [(r["batch_no"], round(r["qty"], 6)) for r in out]

	def test_reported_case_takes_exactly_the_issued_split(self):
		# Tree issued CUST-A 0.375 (batch CG-A-1) + Regular 1.25 (REG-OWN). The MSL holds 3 g of
		# CG-A-1 and 5 g of CG-A-2 for other jobs. Receiving 1.625 g takes 0.375 + 1.25, nothing more.
		out = self._expand(
			_pool(("CG-A-1", 3.0), ("CG-A-2", 5.0), ("REG-1", 5.0), ("REG-OWN", 1.25)),
			1.625,
			_claim(own={"CG-A-1": 0.375, "REG-OWN": 1.25}, tiers={CUST_A, REGULAR}),
		)
		self.assertEqual(self._picked(out), [("CG-A-1", 0.375), ("REG-OWN", 1.25)])
		self.assertEqual(out[0]["customer"], "CUST-A")
		self.assertEqual(out[1]["inventory_type"], "Regular Stock")

	def test_partial_receive_takes_customer_gold_first_but_never_more_than_issued(self):
		out = self._expand(
			_pool(("CG-A-1", 3.0), ("REG-OWN", 1.25)),
			1.0,
			_claim(own={"CG-A-1": 0.375, "REG-OWN": 1.25}, tiers={CUST_A, REGULAR}),
		)
		self.assertEqual(self._picked(out), [("CG-A-1", 0.375), ("REG-OWN", 0.625)])

	def test_own_batch_used_up_elsewhere_is_replaced_by_the_same_owner_within_its_cap(
		self,
	):
		# Only 0.1 of CG-A-1 is left; CG-A-2 (same customer) stands in for the other 0.275 only.
		out = self._expand(
			_pool(("CG-B-1", 5.0), ("CG-A-1", 0.1), ("CG-A-2", 5.0), ("REG-OWN", 1.25)),
			1.625,
			_claim(own={"CG-A-1": 0.375, "REG-OWN": 1.25}, tiers={CUST_A, REGULAR}),
		)
		self.assertEqual(
			self._picked(out),
			[("CG-A-1", 0.1), ("REG-OWN", 1.25), ("CG-A-2", 0.275)],
		)

	def test_another_customers_metal_is_never_used(self):
		with self.assertRaises(frappe.ValidationError) as ctx:
			self._expand(
				_pool(("CG-B-1", 5.0), ("CG-A-1", 0.2)),
				0.375,
				_claim(own={"CG-A-1": 0.375}, tiers={CUST_A}),
			)
		self.assertIn("CUST-A", str(ctx.exception))

	def test_rows_of_one_entry_share_the_claim(self):
		# Two rows of the same item in one entry: together they still take only 0.375 of CUST-A.
		se = _casting_draw(1.0)
		se.items = [_draw_row(1.0), _draw_row(0.625)]
		pool = _pool(("CG-A-1", 3.0), ("REG-OWN", 1.25))
		claim = _claim(own={"CG-A-1": 0.375, "REG-OWN": 1.25}, tiers={CUST_A, REGULAR})
		with patch.object(
			msi, "capped_auto_batch_nos", return_value=pool
		), patch.object(
			msi, "_select_fifo_batches_reservable_at_dest", return_value=None
		), patch.object(msi, "_tree_draw_claim", return_value=claim), patch.object(
			msi, "batch_priority_map", side_effect=_ranks
		), patch.object(msi.frappe, "get_cached_value", return_value=1):
			msi._apply_fifo_to_transfer_stock_entry(se, "consume")
		got = {}
		for r in se.items:
			got[r["batch_no"]] = round(got.get(r["batch_no"], 0.0) + r["qty"], 6)
		self.assertEqual(got, {"CG-A-1": 0.375, "REG-OWN": 1.25})

	def test_each_own_batch_gives_back_only_what_the_tree_issued_of_it(self):
		# The tree issued 0.1 of CG-A-1 and 0.275 of CG-A-2 (same customer). Plenty of both sits in
		# the MSL; each batch is drawn back by its own issued qty, not the owner's whole claim.
		out = self._expand(
			_pool(("CG-A-1", 3.0), ("CG-A-2", 5.0)),
			0.375,
			_claim(own={"CG-A-1": 0.1, "CG-A-2": 0.275}, tiers={CUST_A}),
		)
		self.assertEqual(self._picked(out), [("CG-A-1", 0.1), ("CG-A-2", 0.275)])

	def test_stand_in_taken_by_an_earlier_row_counts_against_the_owners_claim(self):
		# An earlier row of this entry already drew 0.2 of CG-A-2 for this tree. Of the 0.375
		# owed to CUST-A only 0.175 is left, even though CG-A-1 itself is still owed 0.375.
		se = _casting_draw(0.375)
		se.flags.tree_claim_taken = {METAL: {"CG-A-2": 0.2}}
		claim = _claim(own={"CG-A-1": 0.375}, tiers={CUST_A})
		with patch.object(
			msi, "capped_auto_batch_nos", return_value=_pool(("CG-A-1", 3.0))
		), patch.object(
			msi, "_select_fifo_batches_reservable_at_dest", return_value=None
		), patch.object(msi, "_tree_draw_claim", return_value=claim), patch.object(
			msi, "batch_priority_map", side_effect=_ranks
		), patch.object(msi.frappe, "get_cached_value", return_value=1):
			with self.assertRaises(frappe.ValidationError):
				msi._expand_source_rows_for_fifo(se, _draw_row(0.375))
			out = msi._expand_source_rows_for_fifo(se, _draw_row(0.175))
		self.assertEqual(self._picked(out), [("CG-A-1", 0.175)])

	def test_without_a_claim_the_old_customer_first_order_is_unchanged(self):
		out = self._expand(_pool(("REG-1", 5.0), ("CG-B-1", 5.0)), 1.0, None)
		self.assertEqual([r["batch_no"] for r in out], ["CG-B-1"])

	def test_shortfall_still_throws_the_existing_message(self):
		with self.assertRaises(frappe.ValidationError):
			self._expand(_pool(("REG-OWN", 0.5)), 1.0, _claim(own={"REG-OWN": 1.0}))


class TestReservableSelectionHonoursTheClaim(IntegrationTestCase):
	"""``_select_fifo_batches_reservable_at_dest`` ranks by the claim and still skips over-reserved."""

	def _select(self, pool, need, claim, over_reserved=()):
		real_sql = frappe.db.sql

		def sql(query, *args, **kwargs):
			# Only the destination-reservation read is faked; every other query (precision,
			# meta) reaches the real database, or flt() would silently read 0.
			if "Stock Reservation Entry" in str(query):
				return [{"batch_no": b, "qty": 9.0} for b in over_reserved]
			return real_sql(query, *args, **kwargs)

		with patch.object(
			msi, "capped_auto_batch_nos", return_value=pool
		), patch.object(msi, "batch_priority_map", side_effect=_ranks), patch.object(
			msi, "get_batch_qty", return_value=[]
		), patch.object(msi.frappe.db, "sql", side_effect=sql):
			return msi._select_fifo_batches_reservable_at_dest(
				_casting_draw(need), METAL, MSL, DEPT_WO, need, claim=claim
			)

	def test_own_batch_is_selected_ahead_of_older_customer_metal(self):
		out = self._select(
			_pool(("CG-B-1", 5.0), ("REG-OWN", 5.0)),
			2.0,
			_claim(own={"REG-OWN": 5.0}),
		)
		self.assertEqual([(a.batch_no, a.qty) for a in out], [("REG-OWN", 2.0)])

	def test_reservable_pick_is_capped_at_what_the_tree_owes(self):
		# REG-OWN holds 5 g but the tree owes only 1.25 of it: the selector cannot cover 2 g, so
		# it returns None and the capped main path decides (and refuses).
		out = self._select(
			_pool(("CG-B-1", 5.0), ("REG-OWN", 5.0)),
			2.0,
			_claim(own={"REG-OWN": 1.25}),
		)
		self.assertIsNone(out)

	def test_over_reserved_own_batch_is_skipped_for_the_same_owner_not_the_customer(
		self,
	):
		out = self._select(
			_pool(("CG-B-1", 5.0), ("REG-OWN", 5.0), ("REG-1", 5.0)),
			2.0,
			_claim(own={"REG-OWN": 2.0}),
			over_reserved={"REG-OWN"},
		)
		self.assertEqual([a.batch_no for a in out], ["REG-1"])

	def test_without_a_claim_the_old_order_is_unchanged(self):
		out = self._select(_pool(("REG-OWN", 5.0), ("CG-B-1", 5.0)), 2.0, None)
		self.assertEqual([a.batch_no for a in out], ["CG-B-1"])


class TestCastingDrawEndToEnd(IntegrationTestCase):
	"""``_apply_fifo_batches_to_stock_entry`` on a tree-stamped casting draw: the real gate, the
	real claim and the real ordering, with only the ledger reads stubbed."""

	def _apply(self, se, msl_rows, pool):
		real_get_value = frappe.db.get_value

		def get_value(doctype, *args, **kwargs):
			if doctype == "Tree Number":
				return MSL
			return real_get_value(doctype, *args, **kwargs)

		with patch.object(
			msi, "capped_auto_batch_nos", return_value=pool
		), patch.object(
			msi, "_select_fifo_batches_reservable_at_dest", return_value=None
		), patch.object(msi, "batch_priority_map", side_effect=_ranks), patch.object(
			tes, "batch_priority_map", side_effect=_ranks
		), patch.object(tes, "_tree_msl_rows", return_value=msl_rows), patch.object(
			msi.frappe.db, "get_value", side_effect=get_value
		), patch.object(msi.frappe, "get_cached_value", return_value=1):
			msi._apply_fifo_batches_to_stock_entry(se)
		return [(r["batch_no"], r["qty"]) for r in se.items]

	def test_regular_tree_leaves_the_customer_trees_metal_in_the_msl(self):
		# The KGJPL-TR-26-00453 shape: a Regular Stock tree casting beside a customer's metal.
		picked = self._apply(
			_casting_draw(0.138),
			[_msl_row("REG-OWN", 2.0)],
			_pool(("CG-A-1", 3.0), ("REG-OWN", 2.0)),
		)
		self.assertEqual(picked, [("REG-OWN", 0.138)])

	def test_untagged_draw_keeps_customer_first(self):
		picked = self._apply(
			_casting_draw(0.138, tree=None),
			[_msl_row("REG-OWN", 2.0)],
			_pool(("CG-A-1", 3.0), ("REG-OWN", 2.0)),
		)
		self.assertEqual(picked, [("CG-A-1", 0.138)])

	def test_kgjpl_00439_shape_draws_the_issued_split(self):
		# KGJPL-TR-26-00439 issued 0.461 customer + 1.539 Regular; its receive drew 1.5 g, all of it
		# another three customer batches. Now: 0.461 of its own customer batch, the rest Regular.
		picked = self._apply(
			_casting_draw(1.5),
			[_msl_row("CG-A-1", 0.461), _msl_row("REG-OWN", 1.539)],
			_pool(("CG-A-2", 0.92), ("CG-A-1", 2.0), ("REG-OWN", 1.539)),
		)
		self.assertEqual(
			[(b, round(q, 6)) for b, q in picked],
			[("CG-A-1", 0.461), ("REG-OWN", 1.039)],
		)

	def test_customer_gold_already_drawn_by_an_earlier_order_is_not_drawn_again(self):
		picked = self._apply(
			_casting_draw(1.0),
			[
				_msl_row("CG-A-1", 0.375),
				_msl_row("REG-OWN", 1.25),
				_msl_row("CG-A-1", 0.375, into_msl=False),
			],
			_pool(("CG-A-1", 3.0), ("REG-OWN", 1.25)),
		)
		self.assertEqual(picked, [("REG-OWN", 1.0)])


class TestTreeReceiveFallbackCappedPerOwner(IntegrationTestCase):
	"""``tree_stock_entry._tree_fallback_batches``: a stand-in never adds to an owner's claim."""

	def _fallback(self, owed, offered, pool, limit):
		tree = frappe._dict(name=TREE)
		se = frappe._dict(posting_date="2026-11-30", posting_time="10:00:00")
		with patch.object(tes, "_tree_netted_owed", return_value=owed), patch.object(
			tes, "capped_auto_batch_nos", return_value=pool
		), patch.object(tes, "batch_priority_map", side_effect=_ranks), patch.object(
			tes, "_ensure_posting_datetime"
		):
			return tes._tree_fallback_batches(
				se, tree, METAL, MSL, offered=offered, limit=limit
			)

	def test_customer_stand_in_is_capped_at_what_the_tree_still_owes_of_that_customer(
		self,
	):
		# Tree owes 0.375 of CUST-A, its own CG-A-1 offers 0.2: CG-A-2 may stand in for 0.175 only,
		# even though the caller asks for 1.0 more.
		out = self._fallback(
			{"CG-A-1": 0.375, "REG-OWN": 1.25},
			{"CG-A-1": 0.2, "REG-OWN": 1.25},
			_pool(("CG-A-1", 0.2), ("CG-A-2", 5.0), ("REG-OWN", 1.25)),
			1.0,
		)
		self.assertEqual([(b, round(q, 6)) for b, q in out], [("CG-A-2", 0.175)])

	def test_regular_stand_in_is_capped_too(self):
		out = self._fallback(
			{"REG-OWN": 1.25},
			{},
			_pool(("REG-1", 5.0)),
			3.0,
		)
		self.assertEqual([(b, round(q, 6)) for b, q in out], [("REG-1", 1.25)])
