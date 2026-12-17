"""CustomSerialandBatchBundle.check_future_entries_exists: the 16.60.0 OR query as two indexed queries.

ERPNext 16.60.0 checks a serial bundle with one query whose WHERE holds
``serial_no IN (S) OR (warehouse = W AND voucher_type = 'Stock Reconciliation')``. The override runs
the two halves separately under the same common filters and hands every hit (and every other bundle
shape) to the original method, so the message and exception are the original's.

DB-free: the bundle is a bare object, the query builder is a recorder, super() is a mock.
"""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from pypika import Table

from jewellery_erpnext.jewellery_erpnext.customization.serial_and_batch_bundle import (
	serial_and_batch_bundle as sbb,
)

SBE = Table("tabSerial and Batch Entry")
ORIGINAL = "erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle.SerialandBatchBundle.check_future_entries_exists"
ADJUSTMENT = "erpnext.stock.valuation_adjustment.is_adjustment_voucher"


class _Query:
	"""Records the criteria of one frappe.qb query; run() answers from the test's table."""

	def __init__(self, log, answer):
		self.log, self.answer, self.criteria, self.limit_n = log, answer, [], None

	def select(self, *fields):
		return self

	def where(self, criterion):
		self.criteria.append(criterion.get_sql(quote_char="`"))
		return self

	def limit(self, n):
		self.limit_n = n
		return self

	def run(self):
		self.log.append(self)
		return self.answer(self.criteria[-1])


def _bundle(**kwargs):
	doc = object.__new__(sbb.CustomSerialandBatchBundle)
	fields = {
		"name": "SBB-0001",
		"item_code": "RI00210-004",
		"warehouse": "Product Certification WO - KGJPL",
		"posting_datetime": "2026-12-08 10:41:07",
		"voucher_type": "Stock Entry",
		"voucher_no": "MAT-STE-108855",
		"has_serial_no": 1,
		"has_batch_no": 0,
		"flags": frappe._dict(),
		"entries": [
			SimpleNamespace(serial_no="KLHG01", batch_no=None),
			SimpleNamespace(serial_no="KLHG02", batch_no=None),
		],
	}
	fields.update(kwargs)
	doc.__dict__.update(fields)
	return doc


class TestFutureCheckSplit(unittest.TestCase):
	def run_check(
		self,
		doc,
		answer=lambda sql: [],
		fast_path=True,
		adjustment=False,
		serial_index=True,
		**kwargs,
	):
		log = []
		qb = SimpleNamespace(
			DocType=lambda name: SBE, from_=lambda table: _Query(log, answer)
		)
		with (
			patch.object(sbb, "FUTURE_CHECK_FAST_PATH", fast_path),
			patch.object(sbb, "has_serial_no_index", return_value=serial_index),
			patch.object(sbb.frappe, "qb", qb, create=True),
			patch(ORIGINAL) as original,
			patch(ADJUSTMENT, return_value=adjustment) as is_adj,
		):
			result = doc.check_future_entries_exists(**kwargs)
		return result, original, log, is_adj

	def test_nothing_found_returns_without_original(self):
		result, original, log, _ = self.run_check(_bundle())
		self.assertIsNone(result)
		original.assert_not_called()
		self.assertEqual(len(log), 2)
		common = log[0].criteria[0]
		for part in (
			"`parent`<>'SBB-0001'",
			"`item_code`='RI00210-004'",
			"`docstatus`=1",
			"`is_cancelled`=0",
			"`type_of_transaction` IN ('Inward','Outward')",
		):
			self.assertIn(part, common)
		self.assertEqual(log[0].criteria[1], "`posting_datetime`>'2026-12-08 10:41:07'")
		self.assertEqual(log[0].criteria[2], "`serial_no` IN ('KLHG01','KLHG02')")
		self.assertEqual(
			log[1].criteria[2],
			"`warehouse`='Product Certification WO - KGJPL' AND `voucher_type`='Stock Reconciliation'",
		)
		self.assertEqual(log[1].criteria[:2], log[0].criteria[:2])
		self.assertTrue(all(q.limit_n == 1 for q in log))
		self.assertFalse(any(" OR " in c for q in log for c in q.criteria))

	def test_serial_hit_delegates_to_original(self):
		def answer(sql):
			return [("KLHG02",)] if "serial_no" in sql else []

		_, original, log, _ = self.run_check(_bundle(), answer, is_cancelled=True)
		original.assert_called_once_with(is_cancelled=True)
		self.assertEqual(len(log), 1)

	def test_reconciliation_hit_delegates_to_original(self):
		def answer(sql):
			return [("KLHG09",)] if "Stock Reconciliation" in sql else []

		_, original, log, _ = self.run_check(_bundle(), answer)
		original.assert_called_once_with(is_cancelled=False)
		self.assertEqual(len(log), 2)

	def test_adjustment_voucher_returns_like_original(self):
		_, original, log, is_adj = self.run_check(_bundle(), adjustment=True)
		original.assert_not_called()
		self.assertEqual(log, [])
		is_adj.assert_called_once_with("Stock Entry", "MAT-STE-108855")

	def test_other_shapes_go_to_original(self):
		shapes = {
			"guard off": (_bundle(), False),
			"stock reconciliation": (
				_bundle(voucher_type="Stock Reconciliation"),
				True,
			),
			"landed cost": (
				_bundle(flags=frappe._dict(via_landed_cost_voucher=1)),
				True,
			),
			"serial check skipped": (
				_bundle(flags=frappe._dict(ignore_validate_serial_batch=1)),
				True,
			),
			"batch only": (_bundle(has_serial_no=0, has_batch_no=1), True),
			"no serials on rows": (
				_bundle(entries=[SimpleNamespace(serial_no=None, batch_no=None)]),
				True,
			),
		}
		for label, (doc, fast_path) in shapes.items():
			with self.subTest(label):
				_, original, log, _ = self.run_check(doc, fast_path=fast_path)
				original.assert_called_once_with(is_cancelled=False)
				self.assertEqual(log, [])

	def test_site_without_serial_no_index_goes_to_original(self):
		_, original, log, _ = self.run_check(_bundle(), serial_index=False)
		original.assert_called_once_with(is_cancelled=False)
		self.assertEqual(log, [])


class TestSerialNoIndexProbe(unittest.TestCase):
	def probe(self, rows, site="kggk-prod.localhost"):
		db = SimpleNamespace(sql=MagicMock(return_value=rows))
		with (
			patch.dict(sbb._SERIAL_NO_INDEX, clear=True),
			patch.object(sbb.frappe, "db", db, create=True),
			patch.object(sbb.frappe, "local", SimpleNamespace(site=site), create=True),
		):
			first, second = sbb.has_serial_no_index(), sbb.has_serial_no_index()
		return first, second, db.sql

	def test_index_present_is_probed_once(self):
		first, second, sql = self.probe([("tabSerial and Batch Entry", 1, "serial_no")])
		self.assertTrue(first)
		self.assertTrue(second)
		sql.assert_called_once()
		self.assertIn("Column_name = 'serial_no'", sql.call_args.args[0])

	def test_index_missing(self):
		first, _, _ = self.probe(())
		self.assertFalse(first)


class TestDriftGuard(unittest.TestCase):
	def test_guard_matches_loaded_erpnext(self):
		from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import (
			SerialandBatchBundle,
		)

		loaded = sbb._method_source_hash(
			SerialandBatchBundle.check_future_entries_exists
		)
		self.assertEqual(
			sbb.FUTURE_CHECK_FAST_PATH, loaded in sbb.FUTURE_CHECK_SOURCE_HASHES
		)

	def test_changed_body_is_rejected(self):
		def check_future_entries_exists(self, is_cancelled=False):
			return None

		self.assertNotIn(
			sbb._method_source_hash(check_future_entries_exists),
			sbb.FUTURE_CHECK_SOURCE_HASHES,
		)

	def test_hash_ignores_blank_lines_and_trailing_spaces(self):
		sources = {
			"a": "def f():\n\tx = 1\n\treturn x\n",
			"b": "def f():  \n\tx = 1\n\n\treturn x\n",
			"c": "def f():\n\tx = 2\n\treturn x\n",
		}
		with patch.object(
			sbb.inspect, "getsource", side_effect=lambda key: sources[key]
		):
			self.assertEqual(sbb._method_source_hash("a"), sbb._method_source_hash("b"))
			self.assertNotEqual(
				sbb._method_source_hash("a"), sbb._method_source_hash("c")
			)
