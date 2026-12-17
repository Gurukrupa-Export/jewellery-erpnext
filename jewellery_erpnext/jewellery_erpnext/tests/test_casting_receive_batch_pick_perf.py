"""
DB-free tests for the casting-receive batch pick speed-up (HS-03, 15 Dec 2026).

1. ``_expand_source_rows_for_fifo`` reads the source batch pool once and hands it to
   ``_select_fifo_batches_reservable_at_dest`` instead of the selector re-reading it.
2. ``capped_auto_batch_nos`` skips ERPNext's ``filter_zero_near_batches`` when
   ``consider_negative_batches`` is falsy, guarded by a hash of the ERPNext source.
   The ERPNext behaviour this relies on is pinned below against the real
   ``get_auto_batch_nos`` with its readers stubbed.

Run with: bench --site <site> run-tests --module jewellery_erpnext.jewellery_erpnext.tests.test_casting_receive_batch_pick_perf
"""

import copy
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from erpnext.stock.doctype.serial_and_batch_bundle import serial_and_batch_bundle as sbb

from jewellery_erpnext.jewellery_erpnext.customization.stock import (
	batch_valuation_ledger as bvl,
)
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events import (
	main_slip_inject as msi,
)

_D = frappe._dict

# ---------------------------------------------------------------------------
# 1. One pool read per row
# ---------------------------------------------------------------------------

_POOL = [
	_D(batch_no="B-NEW", qty=4.0, warehouse="WH-Src"),
	_D(batch_no="B-OLD", qty=37.0, warehouse="WH-Src"),
	_D(batch_no="B-ZERO", qty=0.0, warehouse="WH-Src"),
	_D(batch_no="B-MID", qty=0.5, warehouse="WH-Src"),
]
_RANKS = {
	"B-OLD": _D(inventory_type="Regular Stock", customer=None, creation="2026-01-01"),
	"B-MID": _D(inventory_type="Regular Stock", customer=None, creation="2026-02-01"),
	"B-NEW": _D(inventory_type="Regular Stock", customer=None, creation="2026-03-01"),
	"B-ZERO": _D(inventory_type="Regular Stock", customer=None, creation="2026-04-01"),
}


def _se():
	return SimpleNamespace(posting_date="2026-12-08", posting_time="10:00:00")


def _row(qty):
	return {
		"item_code": "M-G-22KT-91.75-Y",
		"s_warehouse": "WH-Src",
		"t_warehouse": "WH-Dest",
		"qty": qty,
		"serial_no": None,
		"batch_no": None,
	}


class TestSingleSourcePoolRead(unittest.TestCase):
	def _run(self, row, dest_reserved, legacy):
		"""Run the expand with stubs; ``legacy`` makes the selector re-read the pool itself."""
		capped = MagicMock(side_effect=lambda kwargs: copy.deepcopy(_POOL))
		real_select = msi._select_fifo_batches_reservable_at_dest

		def select(*args, **kwargs):
			if legacy:
				kwargs.pop("source_batches", None)
			return real_select(*args, **kwargs)

		db = MagicMock()
		db.sql.return_value = [{"batch_no": b, "qty": q} for b, q in dest_reserved]
		with (
			patch.object(msi, "capped_auto_batch_nos", capped),
			patch.object(
				msi, "_select_fifo_batches_reservable_at_dest", side_effect=select
			),
			patch.object(msi, "get_batch_qty", return_value=[]),
			patch.object(msi, "hybrid_requirement", return_value=None),
			patch.object(
				msi,
				"batch_priority_map",
				side_effect=lambda names, *a, **k: {n: _RANKS[n] for n in names},
			),
			patch.object(msi, "_fifo_precision", return_value=3),
			patch.object(msi.frappe, "get_cached_value", return_value=1),
			patch.object(msi.frappe, "db", db),
		):
			out = msi._expand_source_rows_for_fifo(_se(), row)
		return out, capped

	def test_same_rows_as_the_double_read_and_one_read(self):
		cases = [
			(
				_row(0.035),
				[("B-OLD", 3.8)],
			),  # selector skips the over-reserved oldest batch
			(_row(1.2), []),  # selector covers need from FIFO order
			(
				_row(40.0),
				[("B-OLD", 3.8)],
			),  # selector cannot cover -> plain pool fallback
		]
		for row, reserved in cases:
			with self.subTest(qty=row["qty"]):
				fast, fast_capped = self._run(row, reserved, legacy=False)
				slow, slow_capped = self._run(row, reserved, legacy=True)
				self.assertEqual(fast, slow)
				self.assertEqual(fast_capped.call_count, 1)
				self.assertEqual(slow_capped.call_count, 2)
				# The read the selector would have made has exactly the kwargs of the first.
				self.assertEqual(
					slow_capped.call_args_list[0], slow_capped.call_args_list[1]
				)

	def test_selector_never_mutates_the_handed_over_pool(self):
		pool = copy.deepcopy(_POOL)
		before = copy.deepcopy(pool)
		db = MagicMock()
		db.sql.return_value = [{"batch_no": "B-OLD", "qty": 3.8}]
		with (
			patch.object(msi, "capped_auto_batch_nos") as capped,
			patch.object(msi, "get_batch_qty", return_value=[]),
			patch.object(
				msi,
				"batch_priority_map",
				side_effect=lambda names, *a, **k: {n: _RANKS[n] for n in names},
			),
			patch.object(msi.frappe, "db", db),
		):
			out = msi._select_fifo_batches_reservable_at_dest(
				_se(), "I", "WH-Src", "WH-Dest", 1.2, source_batches=pool
			)
		capped.assert_not_called()
		self.assertEqual(pool, before)
		self.assertEqual(
			[(a.batch_no, a.qty) for a in out], [("B-MID", 0.5), ("B-NEW", 0.7)]
		)

	def test_empty_handed_over_pool_is_not_re_read(self):
		with patch.object(msi, "capped_auto_batch_nos") as capped:
			out = msi._select_fifo_batches_reservable_at_dest(
				_se(), "I", "WH-Src", "WH-Dest", 1.0, source_batches=[]
			)
		self.assertIsNone(out)
		capped.assert_not_called()


# ---------------------------------------------------------------------------
# 2. Future-batch filter skip in capped_auto_batch_nos
# ---------------------------------------------------------------------------


def _stub_readers(dated, undated):
	"""Stub ERPNext's readers: the main read returns ``dated``; the filter's nested
	re-read (the only call that passes a ``batch_no`` list) returns ``undated``."""

	def available(kwargs):
		wanted = kwargs.get("batch_no")
		rows = undated if wanted else dated
		return [
			_D(batch_no=b, qty=q, warehouse="WH")
			for b, q in rows
			if not wanted or b in wanted
		]

	return [
		patch.object(sbb, "get_available_batches", side_effect=available),
		patch.object(sbb, "get_stock_ledgers_batches", return_value=_D()),
		patch.object(sbb, "get_reserved_batches_for_pos", return_value=_D()),
		patch.object(sbb, "get_reserved_batches_for_sre", return_value=_D()),
		patch.object(sbb.frappe, "get_precision", return_value=3),
	]


def _auto(dated, undated, **kwargs):
	patches = _stub_readers(dated, undated)
	for p in patches:
		p.start()
	try:
		kw = _D(
			item_code="I",
			warehouse="WH",
			posting_date="2026-12-08",
			posting_time="10:00:00",
			posting_datetime="2026-12-08 10:00:00",
			for_stock_levels=False,
		)
		kw.update(kwargs)
		return [(b.batch_no, b.qty) for b in sbb.get_auto_batch_nos(kw)]
	finally:
		for p in patches:
			p.stop()


# B-FUT is consumed after the posting time (undated balance <= 0): the case the
# filter exists for. B-NEG is negative at the posting time.
_DATED = [("B-A", 5.0), ("B-FUT", 3.0), ("B-NEG", -1.0), ("B-B", 0.0004)]
_UNDATED = [("B-A", 5.0), ("B-FUT", -2.0), ("B-NEG", -1.0), ("B-B", 0.0004)]


@unittest.skipUnless(
	bvl._SKIP_FUTURE_FILTER_WHEN_POSITIVE_ONLY,
	"ERPNext get_auto_batch_nos / filter_zero_near_batches source is not a verified version",
)
class TestErpnextFutureFilterIsNoOpWithoutNegatives(unittest.TestCase):
	"""Pins the ERPNext behaviour the skip relies on, on the verified source only."""

	def test_skipping_the_filter_changes_nothing_when_negatives_are_not_considered(
		self,
	):
		for consider in (False, None, 0):
			with self.subTest(consider_negative_batches=consider):
				full = _auto(_DATED, _UNDATED, consider_negative_batches=consider)
				skipped = _auto(
					_DATED,
					_UNDATED,
					consider_negative_batches=consider,
					do_not_check_future_batches=1,
				)
				self.assertEqual(full, skipped)

	def test_with_qty_too(self):
		full = _auto(_DATED, _UNDATED, qty=6.0)
		skipped = _auto(_DATED, _UNDATED, qty=6.0, do_not_check_future_batches=1)
		self.assertEqual(full, skipped)

	def test_the_filter_does_act_when_negatives_are_considered(self):
		# So the skip must stay gated on consider_negative_batches being falsy.
		full = _auto(_DATED, _UNDATED, consider_negative_batches=1)
		skipped = _auto(
			_DATED, _UNDATED, consider_negative_batches=1, do_not_check_future_batches=1
		)
		self.assertNotEqual(full, skipped)
		self.assertIn(("B-FUT", 0), full)
		self.assertIn(("B-FUT", 3.0), skipped)


class TestCappedAutoBatchNosFutureFilterGuard(unittest.TestCase):
	def _call(self, guard, **kwargs):
		with (
			patch.object(bvl, "_SKIP_FUTURE_FILTER_WHEN_POSITIVE_ONLY", guard),
			patch.object(bvl, "get_auto_batch_nos", return_value=[]) as auto,
		):
			bvl.capped_auto_batch_nos(_D(item_code="I", warehouse="WH", **kwargs))
		return auto.call_args[0][0]

	def test_guard_on_skips_filter_for_positive_only_reads(self):
		for kwargs in (
			{},
			{"consider_negative_batches": False},
			{"consider_negative_batches": 0},
		):
			with self.subTest(**kwargs):
				self.assertEqual(
					self._call(True, **kwargs).do_not_check_future_batches, 1
				)

	def test_guard_on_keeps_filter_when_negatives_are_considered(self):
		sent = self._call(True, consider_negative_batches=1)
		self.assertFalse(sent.get("do_not_check_future_batches"))

	def test_guard_off_sends_the_kwargs_unchanged(self):
		sent = self._call(False, consider_negative_batches=False)
		self.assertNotIn("do_not_check_future_batches", sent)

	def test_caller_kwargs_are_not_mutated(self):
		kwargs = _D(item_code="I", warehouse="WH", consider_negative_batches=False)
		with (
			patch.object(bvl, "_SKIP_FUTURE_FILTER_WHEN_POSITIVE_ONLY", True),
			patch.object(bvl, "get_auto_batch_nos", return_value=[]),
		):
			bvl.capped_auto_batch_nos(kwargs)
		self.assertNotIn("do_not_check_future_batches", kwargs)

	def test_guard_matches_the_source_hash(self):
		self.assertEqual(
			bvl._SKIP_FUTURE_FILTER_WHEN_POSITIVE_ONLY,
			bvl._future_batch_filter_source_hash()
			in bvl._VERIFIED_FUTURE_FILTER_SOURCES,
		)

	def test_any_source_change_turns_the_guard_off(self):
		def changed(fn):
			def wrapper(*a, **k):
				return fn(*a, **k)

			return wrapper

		with patch.object(
			sbb, "filter_zero_near_batches", changed(sbb.filter_zero_near_batches)
		):
			self.assertNotIn(
				bvl._future_batch_filter_source_hash(),
				bvl._VERIFIED_FUTURE_FILTER_SOURCES,
			)

	def test_unreadable_source_turns_the_guard_off(self):
		with patch.object(bvl.inspect, "getsource", side_effect=OSError):
			self.assertIsNone(bvl._future_batch_filter_source_hash())


if __name__ == "__main__":
	unittest.main()
