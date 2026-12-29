"""
DB-free tests for the batched reserved-batch check (customization/stock_entry/reserved_batches.py).
Run with: bench --site <site> run-tests --module jewellery_erpnext.jewellery_erpnext.tests.test_reserved_batch_check
"""
import unittest
from unittest.mock import MagicMock, patch

import erpnext
import frappe
from erpnext.controllers.stock_controller import StockController

from jewellery_erpnext.jewellery_erpnext.customization.stock_entry import (
	reserved_batches as rb,
)

# ERPNext releases whose mirrored sources hash to rb.UPSTREAM_SOURCE_HASH
KNOWN_VERSIONS = {"16.60.0", "16.61.0", "16.62.0"}


def _custom_stock_entry():
	"""Import the controller; outside a site (plain unittest) stub the import-time user default read."""
	if getattr(frappe.local, "site", None):
		from jewellery_erpnext.jewellery_erpnext.customization.stock_entry.stock_entry import (
			CustomStockEntry,
		)
	else:
		with patch.object(frappe.defaults, "get_user_default", return_value=None):
			from jewellery_erpnext.jewellery_erpnext.customization.stock_entry.stock_entry import (
				CustomStockEntry,
			)
	return CustomStockEntry


class ThrowCalled(Exception):
	pass


def _throw(msg, *args, **kwargs):
	raise ThrowCalled(msg)


def _row(batch_no, warehouse, qty):
	return frappe._dict(batch_no=batch_no, warehouse=warehouse, qty=qty)


def _sre(batch_no, warehouse, qty, delivered_qty, voucher_no):
	return frappe._dict(
		batch_no=batch_no,
		warehouse=warehouse,
		qty=qty,
		delivered_qty=delivered_qty,
		voucher_type="Sales Order",
		voucher_no=voucher_no,
	)


# Ledger seen by both readers: (batch_no, warehouse) -> qty after posting.
LEDGER = {
	("B1", "W1"): 5.0,
	("B1", "W2"): 1.25,
	("B2", "W1"): 0.1,
	("B2", "W2"): 7.0,
	("B3", "W2"): 2.0,
}


def fake_get_auto_batch_nos(kwargs):
	"""Stands in for ERPNext: rows grouped by (batch_no, warehouse), filtered by the given lists."""
	batch_nos = (
		kwargs.batch_no if isinstance(kwargs.batch_no, list) else [kwargs.batch_no]
	)
	warehouses = (
		kwargs.warehouse if isinstance(kwargs.warehouse, list) else [kwargs.warehouse]
	)
	return [
		_row(b, w, q)
		for (b, w), q in LEDGER.items()
		if b in batch_nos and w in warehouses
	]


def fake_get_batch_qty_for_stock(
	batch_no=None, warehouse=None, posting_date=None, posting_time=None, **kwargs
):
	"""ERPNext's per-pair reader over the same fake ledger."""
	rows = fake_get_auto_batch_nos(frappe._dict(batch_no=batch_no, warehouse=warehouse))
	return sum(row.qty for row in rows if row.batch_no == batch_no)


def _doc():
	doc = MagicMock()
	doc.doctype = "Stock Entry"
	doc.name = "MAT-STE-TEST"
	doc.posting_date = "2026-12-08"
	doc.posting_time = "10:00:00"
	doc.get = lambda field: {"work_order": "WO-OWN"}.get(field)
	return doc


class _Patched(unittest.TestCase):
	def setUp(self):
		db = MagicMock()
		db.get_single_value.return_value = 1
		self.per_pair = MagicMock(side_effect=fake_get_batch_qty_for_stock)
		self.batched = MagicMock(side_effect=fake_get_auto_batch_nos)
		patches = [
			patch.object(frappe, "db", db, create=True),
			patch.object(frappe, "get_all", MagicMock(return_value=["B1", "B2", "B3"])),
			patch.object(frappe, "get_precision", MagicMock(return_value=3)),
			patch.object(frappe, "get_single_value", MagicMock(return_value="FIFO")),
			patch.object(frappe, "get_system_settings", MagicMock(return_value=None)),
			patch.object(frappe, "throw", _throw),
			patch.object(rb, "_", lambda text: text),
			patch.object(
				rb.stock_controller,
				"get_batch_qty_for_stock",
				self.per_pair,
				create=True,
			),
			patch.object(rb.sbb, "get_auto_batch_nos", self.batched),
			patch.object(rb.sbb, "combine_datetime", lambda d, t: f"{d} {t}"),
		]
		for p in patches:
			p.start()
			self.addCleanup(p.stop)

	def run_check(self, reserved, mismatch=False):
		with patch.object(
			rb, "get_reserved_batches", return_value=reserved
		), patch.object(rb, "has_warehouse_mismatch", return_value=mismatch):
			try:
				rb.validate_reserved_batches(_doc())
				return "ok"
			except ThrowCalled as e:
				return str(e)


class TestBatchQtyMap(_Patched):
	def test_one_call_equals_per_pair_calls(self):
		pairs = [
			("B1", "W1"),
			("B1", "W2"),
			("B2", "W1"),
			("B2", "W2"),
			("B3", "W1"),
			("B3", "W2"),
		]
		with patch.object(rb, "has_warehouse_mismatch", return_value=False):
			got = rb.batch_qty_for_pairs(pairs, "2026-12-08", "10:00:00")
		self.assertEqual(self.batched.call_count, 1)
		for b, w in pairs:
			self.assertEqual(got[(b, w)], fake_get_batch_qty_for_stock(b, w))
		kwargs = self.batched.call_args.args[0]
		self.assertEqual(kwargs.batch_no, ["B1", "B2", "B3"])
		self.assertEqual(kwargs.warehouse, ["W1", "W2"])
		self.assertTrue(kwargs.consider_negative_batches)
		self.assertEqual(kwargs.based_on, "FIFO")
		self.assertEqual(kwargs.posting_datetime, "2026-12-08 10:00:00")

	def test_warehouse_mismatch_returns_none(self):
		with patch.object(rb, "has_warehouse_mismatch", return_value=True):
			self.assertIsNone(
				rb.batch_qty_for_pairs([("B1", "W1")], "2026-12-08", "10:00:00")
			)
		self.batched.assert_not_called()


class TestValidateReservedBatches(_Patched):
	def test_pass_uses_one_read(self):
		reserved = [_sre("B1", "W1", 4, 0, "SO-1"), _sre("B2", "W2", 7, 1, "SO-2")]
		self.assertEqual(self.run_check(reserved), "ok")
		self.assertEqual(self.batched.call_count, 1)
		self.per_pair.assert_not_called()

	def test_first_conflict_and_message_match_per_pair_path(self):
		# B1/W1 passes (5 >= 4); B2/W1 is short (0.1 < 0.5, two SOs); B1/W2 short too but comes later
		reserved = [
			_sre("B1", "W1", 4, 0, "SO-1"),
			_sre("B2", "W1", 0.3, 0, "SO-2"),
			_sre("B2", "W1", 0.2, 0, "SO-3"),
			_sre("B1", "W2", 9, 0, "SO-4"),
		]
		fast = self.run_check(reserved)
		slow = self.run_check(reserved, mismatch=True)
		self.assertIn("B2", fast)
		self.assertIn("SO-2", fast)
		self.assertIn("SO-3", fast)
		self.assertIn("W1", fast)
		self.assertNotIn("SO-4", fast)
		self.assertEqual(fast, slow)

	def test_own_work_order_and_delivered_rows_skipped(self):
		reserved = [_sre("B1", "W1", 99, 0, "WO-OWN"), _sre("B3", "W2", 5, 5, "SO-1")]
		self.assertEqual(self.run_check(reserved), "ok")
		self.batched.assert_not_called()
		self.per_pair.assert_not_called()

	def test_mismatch_falls_back_to_per_pair_calls(self):
		reserved = [_sre("B1", "W1", 4, 0, "SO-1"), _sre("B2", "W2", 7, 1, "SO-2")]
		self.assertEqual(self.run_check(reserved, mismatch=True), "ok")
		self.batched.assert_not_called()
		self.assertEqual(self.per_pair.call_count, 2)
		self.assertEqual(
			self.per_pair.call_args_list[0].kwargs,
			{
				"posting_date": "2026-12-08",
				"posting_time": "10:00:00",
				"consider_negative_batches": True,
			},
		)

	def test_reservation_disabled_reads_nothing(self):
		frappe.db.get_single_value.return_value = 0
		with patch.object(rb, "get_reserved_batches") as reserved:
			rb.validate_reserved_batches(_doc())
		reserved.assert_not_called()
		frappe.get_all.assert_not_called()


class TestDriftGuard(unittest.TestCase):
	def tearDown(self):
		rb.fast_path_enabled.cache_clear()

	def test_pinned_hash_matches_known_erpnext(self):
		if erpnext.__version__ not in KNOWN_VERSIONS:
			self.skipTest(
				f"ERPNext {erpnext.__version__}: fast path off, ERPNext's own check runs"
			)
		self.assertEqual(rb.upstream_source_hash(), rb.UPSTREAM_SOURCE_HASH)

	def test_changed_source_disables_fast_path(self):
		rb.fast_path_enabled.cache_clear()
		with patch.object(rb, "upstream_source_hash", return_value="0" * 64):
			self.assertFalse(rb.fast_path_enabled())

	def test_matching_source_enables_fast_path(self):
		rb.fast_path_enabled.cache_clear()
		# create=True: on ERPNext < 16.60 stock_controller has no get_batch_qty_for_stock
		with patch.object(
			rb, "upstream_source_hash", return_value=rb.UPSTREAM_SOURCE_HASH
		), patch.object(
			rb.stock_controller, "get_batch_qty_for_stock", MagicMock(), create=True
		):
			self.assertTrue(rb.fast_path_enabled())

	def test_override_uses_fast_path_when_enabled(self):
		CustomStockEntry = _custom_stock_entry()
		doc = MagicMock()
		with patch.object(rb, "fast_path_enabled", return_value=True), patch.object(
			rb, "validate_reserved_batches"
		) as fast, patch.object(
			StockController, "validate_reserved_batches"
		) as upstream:
			CustomStockEntry.validate_reserved_batches(doc)
		fast.assert_called_once_with(doc)
		upstream.assert_not_called()

	def test_override_calls_erpnext_when_disabled(self):
		CustomStockEntry = _custom_stock_entry()
		doc = CustomStockEntry.__new__(CustomStockEntry)
		with patch.object(rb, "fast_path_enabled", return_value=False), patch.object(
			rb, "validate_reserved_batches"
		) as fast, patch.object(
			StockController, "validate_reserved_batches"
		) as upstream:
			CustomStockEntry.validate_reserved_batches(doc)
		fast.assert_not_called()
		upstream.assert_called_once_with()


if __name__ == "__main__":
	unittest.main()
