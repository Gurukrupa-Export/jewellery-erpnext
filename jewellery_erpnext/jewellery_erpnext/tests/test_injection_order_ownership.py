# Copyright (c) 2026, Nirali and contributors
# See license.txt
"""The Employee IR gain injection draws only what the work order's order may use.

``main_slip_inject`` mints the extra returned metal out of the karigar's MSL warehouse, which
holds company stock and any customer's goods alike. Its ranking (``CONSUME_PRIORITY``) puts
customer goods first without knowing whose job it is, so an Outright order drew GJCU0009's repair
gold (KG2F102-MGL229175Y0-48K6E) in 21 injections. ``_order_batch_gate`` now decides per order:
a company order never takes a customer's goods, a customer order never another customer's.

Mock-only: every DB read is stubbed, so the suite runs siteless as well as under bench.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase

from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events import (
	main_slip_inject as msi,
)

ALLOY = "M-G-22KT-91.75-Y"
PURE = "M-G-24KT-99.9-Y"
MSL = "Assembly KGJPL - 00718 WH - KGJPL"
CUSTOMER = "GJCU0009"
OTHER = "MHCU0024"


class _Doc(SimpleNamespace):
	def get(self, key, default=None):
		return getattr(self, key, default)


class _Thrown(Exception):
	pass


def _raise(message, *args, **kwargs):
	raise _Thrown(message)


def _pmo(is_customer_gold, customer=CUSTOMER, name="PMO-1"):
	return frappe._dict(
		name=name,
		is_customer_gold=is_customer_gold,
		is_customer_diamond=0,
		is_customer_gemstone=0,
		is_customer_material=0,
		customer=customer,
	)


def _gate(is_customer_gold, customer=CUSTOMER):
	with patch.object(
		msi.frappe.db, "get_value", return_value=_pmo(is_customer_gold, customer)
	):
		return msi._order_batch_gate("PMO-1", "M")


def _meta(inventory_type, customer=None, creation="2026-11-01"):
	return frappe._dict(
		inventory_type=inventory_type,
		customer=customer,
		creation=creation,
		no_wastage=False,
	)


def _batch(batch_no, qty):
	return frappe._dict(batch_no=batch_no, qty=qty)


RANKS = {
	"B-CG": _meta("Customer Goods", CUSTOMER, "2026-10-14"),
	"B-OTHER": _meta("Customer Goods", OTHER, "2026-10-15"),
	"B-REG": _meta("Regular Stock", None, "2026-11-01"),
}


class TestOrderBatchGate(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def test_company_order_refuses_every_customers_goods(self):
		allowed = _gate(0)
		self.assertFalse(allowed("Customer Goods", CUSTOMER))
		self.assertFalse(allowed("Customer Goods", OTHER))
		self.assertFalse(allowed("Customer Stock", CUSTOMER))
		self.assertFalse(allowed.customer_order)
		self.assertEqual(allowed.pmo, "PMO-1")

	def test_company_order_takes_company_stock(self):
		allowed = _gate(0)
		self.assertTrue(allowed("Regular Stock", None))
		self.assertTrue(allowed("Pure Metal", None))
		self.assertTrue(allowed(None, None))
		# A customer type with no customer is booked as Regular Stock (normalize_ownership).
		self.assertTrue(allowed("Customer Goods", None))

	def test_customer_order_takes_only_its_own_customers_goods(self):
		allowed = _gate(1)
		self.assertTrue(allowed.customer_order)
		self.assertTrue(allowed("Customer Goods", CUSTOMER))
		self.assertFalse(allowed("Customer Goods", OTHER))
		self.assertTrue(allowed("Regular Stock", None))

	def test_no_order_means_no_restriction(self):
		with patch.object(msi.frappe.db, "get_value") as get_value:
			self.assertIsNone(msi._order_batch_gate(None))
		get_value.assert_not_called()
		with patch.object(msi.frappe.db, "get_value", return_value=None):
			self.assertIsNone(msi._order_batch_gate("PMO-GONE"))

	def test_batch_allowed_treats_unknown_batch_as_company_stock(self):
		allowed = _gate(0)
		self.assertTrue(msi._batch_allowed(allowed, None))
		self.assertTrue(msi._batch_allowed(None, RANKS["B-CG"]))
		self.assertFalse(msi._batch_allowed(allowed, RANKS["B-CG"]))


class TestExpandSourceRowsForFifo(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def _expand(self, pool, gate, row=None, hybrid=None, reservable=None):
		se = _Doc(
			manufacturing_order="PMO-1",
			posting_date="2026-11-24",
			posting_time="08:50:48",
		)
		row = row or {"item_code": ALLOY, "qty": 0.09, "s_warehouse": MSL}
		with patch.object(
			msi, "capped_auto_batch_nos", return_value=[_batch(b, q) for b, q in pool]
		), patch.object(msi, "hybrid_requirement", return_value=hybrid), patch.object(
			msi, "_order_batch_gate", return_value=gate
		) as order_gate, patch.object(
			msi, "_item_variant_of", return_value="M"
		), patch.object(
			msi,
			"batch_priority_map",
			side_effect=lambda names: {n: RANKS[n] for n in names},
		), patch.object(
			msi, "_select_fifo_batches_reservable_at_dest", return_value=reservable
		) as reservable_pick, patch.object(
			msi, "_fifo_precision", return_value=3
		), patch.object(msi.frappe, "get_cached_value", return_value=1), patch.object(
			msi.frappe, "throw", side_effect=_raise
		):
			out = msi._expand_source_rows_for_fifo(se, row)
		return out, order_gate, reservable_pick

	def test_company_order_skips_the_customer_batch_and_takes_regular(self):
		# The prod case: the customer batch is older AND ranked first, yet the company
		# order must take the Regular Stock batch.
		out, _, _ = self._expand([("B-CG", 5.746), ("B-REG", 57.469)], _gate(0))
		self.assertEqual([(r["batch_no"], r["qty"]) for r in out], [("B-REG", 0.09)])
		self.assertEqual(out[0]["inventory_type"], "Regular Stock")
		self.assertFalse(out[0].get("customer"))

	def test_company_order_with_only_customer_goods_throws_for_the_order(self):
		with self.assertRaises(_Thrown) as raised:
			self._expand([("B-CG", 5.746)], _gate(0))
		message = str(raised.exception)
		self.assertIn("company order", message)
		self.assertIn("PMO-1", message)
		self.assertIn("5.746", message)  # what was left out

	def test_company_order_short_after_exclusion_throws_for_the_order(self):
		with self.assertRaises(_Thrown) as raised:
			self._expand(
				[("B-CG", 5.746), ("B-REG", 0.05)],
				_gate(0),
				row={"item_code": ALLOY, "qty": 0.09, "s_warehouse": MSL},
			)
		self.assertIn("company order", str(raised.exception))

	def test_customer_order_draws_its_own_customer_first(self):
		out, _, _ = self._expand([("B-CG", 5.746), ("B-REG", 57.469)], _gate(1))
		self.assertEqual([(r["batch_no"], r["qty"]) for r in out], [("B-CG", 0.09)])
		self.assertEqual(out[0]["customer"], CUSTOMER)

	def test_customer_order_never_draws_another_customers_goods(self):
		out, _, _ = self._expand([("B-OTHER", 5.0), ("B-REG", 1.0)], _gate(1))
		self.assertEqual([r["batch_no"] for r in out], ["B-REG"])

	def test_no_order_keeps_the_old_ranking(self):
		out, _, _ = self._expand([("B-CG", 5.746), ("B-REG", 57.469)], None)
		self.assertEqual([r["batch_no"] for r in out], ["B-CG"])

	def test_hybrid_rows_keep_their_own_rule_and_skip_the_order_gate(self):
		requirement = MagicMock()
		with patch.object(
			msi, "get_batch_ownership_map", return_value={}
		), patch.object(msi, "batch_is_eligible", return_value=True):
			out, order_gate, _ = self._expand(
				[("B-CG", 5.746), ("B-REG", 57.469)], _gate(0), hybrid=requirement
			)
		order_gate.assert_not_called()
		self.assertEqual([r["batch_no"] for r in out], ["B-CG"])

	def test_reservable_pick_receives_the_order_gate(self):
		gate = _gate(0)
		row = {
			"item_code": ALLOY,
			"qty": 0.09,
			"s_warehouse": MSL,
			"t_warehouse": "Model Making WO",
		}
		_, _, reservable_pick = self._expand([("B-REG", 1.0)], gate, row=row)
		self.assertIs(reservable_pick.call_args.kwargs["allowed"], gate)


class TestReservablePickHonoursGate(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def _pick(self, pool, allowed):
		se = _Doc(posting_date="2026-11-24", posting_time="08:50:48")
		with patch.object(
			msi, "capped_auto_batch_nos", return_value=[_batch(b, q) for b, q in pool]
		), patch.object(
			msi,
			"batch_priority_map",
			side_effect=lambda names: {n: RANKS[n] for n in names},
		), patch.object(msi, "get_batch_qty", return_value=[]), patch.object(
			msi.frappe.db, "sql", return_value=[]
		):
			return msi._select_fifo_batches_reservable_at_dest(
				se, ALLOY, MSL, "Model Making WO", 0.09, allowed=allowed
			)

	def test_company_gate_allocates_only_regular(self):
		picked = self._pick([("B-CG", 5.746), ("B-REG", 1.0)], _gate(0))
		self.assertEqual([(p.batch_no, p.qty) for p in picked], [("B-REG", 0.09)])

	def test_company_gate_with_only_customer_goods_returns_none(self):
		self.assertIsNone(self._pick([("B-CG", 5.746)], _gate(0)))

	def test_without_gate_customer_goods_first_as_before(self):
		picked = self._pick([("B-CG", 5.746), ("B-REG", 1.0)], None)
		self.assertEqual([p.batch_no for p in picked], ["B-CG"])


class TestFallbackSegmentsCountOnlyEligibleAlloy(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def test_eligible_qty_leaves_out_customer_batches(self):
		with patch.object(
			msi,
			"capped_auto_batch_nos",
			return_value=[_batch("B-CG", 5.746), _batch("B-REG", 0.02)],
		), patch.object(
			msi,
			"batch_priority_map",
			side_effect=lambda names: {n: RANKS[n] for n in names},
		):
			self.assertEqual(msi._eligible_batch_qty(ALLOY, MSL, _gate(0)), 0.02)

	def test_no_gate_reads_the_bin_as_before(self):
		with patch.object(
			msi, "_get_bin_qty", return_value=5.766
		) as bin_qty, patch.object(msi, "capped_auto_batch_nos") as batches:
			self.assertEqual(msi._eligible_batch_qty(ALLOY, MSL, None), 5.766)
		bin_qty.assert_called_once_with(ALLOY, MSL)
		batches.assert_not_called()

	def test_company_order_with_only_customer_alloy_falls_through_to_pure_repack(self):
		eir = _Doc(subcontracting="No", employee="KGJPL - 00718")
		mwo = frappe._dict(
			metal_type="Gold",
			metal_touch="22KT",
			metal_purity="91.75",
			metal_colour="Yellow",
		)
		gate = _gate(0)

		def cached_value(doctype, name, fields=None, *args, **kwargs):
			if (
				doctype == "Manufacturing Work Order"
				and fields == "manufacturing_order"
			):
				return "PMO-1"
			return mwo

		with patch.object(
			msi, "_resolve_source_warehouse_raw_material", return_value=MSL
		), patch.object(
			msi.frappe, "get_cached_value", side_effect=cached_value
		), patch.object(
			msi, "get_item_from_attribute", return_value=ALLOY
		), patch.object(
			msi, "_pure_metal_item_for_mwo", return_value=PURE
		), patch.object(
			msi, "_order_batch_gate", return_value=gate
		) as order_gate, patch.object(
			msi, "_eligible_batch_qty", return_value=0.0
		) as eligible, patch.object(
			msi,
			"_purity_get",
			side_effect=lambda item, cache: 99.9 if item == PURE else 91.75,
		):
			segments = msi._resolve_fallback_inject_segments(
				eir, "MWO-1", 0.09, "Model Making WO"
			)

		order_gate.assert_called_once_with("PMO-1", "M")
		self.assertIs(eligible.call_args[0][2], gate)
		self.assertEqual([s["mode"] for s in segments], ["purity"])
		self.assertEqual(segments[0]["target_item"], ALLOY)
		self.assertEqual(segments[0]["produce_qty"], 0.09)


class TestMainSlipPathSkipsDisallowedBatches(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def _inject(self, pool, gate):
		eir = _Doc(
			name="EIR-1", subcontracting="No", main_slip="MS-1", flags=frappe._dict()
		)
		row = _Doc(name="ROW-1", manufacturing_operation="MOP-1")
		built = MagicMock(return_value=MagicMock(name="se"))
		with patch.object(
			msi, "_resolve_source_warehouse_raw_material", return_value=MSL
		), patch.object(msi, "_main_slip_pool", return_value=pool), patch.object(
			msi, "_injection_work_order", return_value="MWO-1"
		), patch.object(
			msi, "_order_of_work_order", return_value="PMO-1"
		), patch.object(msi, "_order_batch_gate", return_value=gate), patch.object(
			msi, "_build_material_transfer_se", built
		), patch.object(msi, "_apply_fifo_batches_to_stock_entry"), patch.object(
			msi, "_persist_main_slip_consumption"
		), patch.object(msi.frappe, "throw", side_effect=_raise):
			msi._inject_via_main_slip_batches(
				eir, row, [{"item_code": ALLOY, "qty": 0.09}], "Model Making WO"
			)
		return built

	def _slip_row(self, batch_no, qty, owner):
		return {
			"name": f"MSD-{batch_no}",
			"batch_no": batch_no,
			"item_code": ALLOY,
			"available_qty": qty,
			"_owner_meta": owner,
		}

	def test_company_order_skips_the_customer_batch(self):
		pool = [
			self._slip_row("B-CG", 5.746, ("Customer Goods", CUSTOMER)),
			self._slip_row("B-REG", 3.0, ("Regular Stock", None)),
		]
		built = self._inject(pool, _gate(0))
		built.assert_called_once()
		self.assertEqual(built.call_args.kwargs["batch_no"], "B-REG")
		# The skipped batch is untouched for the next row's order.
		self.assertEqual(pool[0]["available_qty"], 5.746)

	def test_company_order_with_only_customer_batches_says_what_was_left_out(self):
		pool = [self._slip_row("B-CG", 5.746, ("Customer Goods", CUSTOMER))]
		with self.assertRaises(_Thrown) as raised:
			self._inject(pool, _gate(0))
		self.assertIn("5.746", str(raised.exception))
		self.assertIn("PMO-1", str(raised.exception))
