"""
DB-free tests for the Stock Entry submit's shared-series pre-lock skip (prelock_bins).

An already-named Material Transfer (DEPARTMENT) / (WORK ORDER) entry no longer pins the shared
MAT-STE- tabSeries row on submit; every other case keeps the pre-lock, and the Bin locks are
always taken.
Run with: bench --site <site> run-tests --module jewellery_erpnext.jewellery_erpnext.tests.test_se_series_prelock_skip
"""

import unittest
from unittest.mock import MagicMock, patch

import frappe

from jewellery_erpnext.jewellery_erpnext import lock_order

# doc_events.stock_entry reads a user default at import time; stub it so the module imports
# without a site (a no-op when bench has already imported it).
with patch("frappe.defaults.get_user_default", return_value=None):
	from jewellery_erpnext.jewellery_erpnext.doc_events import stock_entry as se_events

DEPT = "Material Transfer (DEPARTMENT)"
WORK_ORDER = "Material Transfer (WORK ORDER)"


def _se(stock_entry_type, name="MAT-STE-104685"):
	return frappe._dict(
		doctype="Stock Entry",
		name=name,
		stock_entry_type=stock_entry_type,
		naming_series="MAT-STE-.YYYY.-",
		items=[
			frappe._dict(item_code="I-2", s_warehouse="WH-2", t_warehouse="WH-1"),
			frappe._dict(item_code="I-1", s_warehouse="WH-1", t_warehouse="WH-2"),
		],
	)


def _run_prelock(se):
	with patch.object(se_events.frappe, "conf", frappe._dict()), patch.object(
		se_events, "preallocate_series_for_docs"
	) as prealloc, patch.object(se_events, "lock_bins_for_rows") as lock_bins:
		se_events.prelock_bins(se, method=None)
	lock_bins.assert_called_once_with(se.items, "s_warehouse", "t_warehouse")
	return prealloc


class TestSeriesPrelockSkip(unittest.TestCase):
	def test_allowlist_is_exactly_the_traced_types(self):
		self.assertEqual(
			se_events.SKIP_SERIES_PRELOCK_FOR_NAMED_TYPES, frozenset({DEPT, WORK_ORDER})
		)

	def test_named_department_transfer_skips_series_prelock(self):
		_run_prelock(_se(DEPT)).assert_not_called()

	def test_named_work_order_transfer_skips_series_prelock(self):
		_run_prelock(_se(WORK_ORDER)).assert_not_called()

	def test_other_named_types_keep_series_prelock(self):
		for setype in (
			"Material Transfer to Department",
			"Material Transfer",
			"Manufacture",
			"Repack",
			"Material Issue",
			None,
		):
			with self.subTest(stock_entry_type=setype):
				se = _se(setype)
				_run_prelock(se).assert_called_once_with(se)

	def test_unnamed_allowlisted_entry_keeps_series_prelock(self):
		for name in (None, "", "new-stock-entry-abc123"):
			with self.subTest(name=name):
				se = _se(DEPT, name=name)
				_run_prelock(se).assert_called_once_with(se)

	def test_cancel_path_unchanged(self):
		se = _se(DEPT)
		with patch.object(
			se_events, "preallocate_series_for_docs"
		) as prealloc, patch.object(se_events, "lock_bins_for_rows") as lock_bins:
			se_events.prelock_bins_on_cancel(se, method=None)
		prealloc.assert_not_called()
		lock_bins.assert_called_once_with(se.items, "s_warehouse", "t_warehouse")


class TestSeriesStatementsIssued(unittest.TestCase):
	"""Through the real preallocate_series_for_docs / preallocate_series: the only statement the
	skip removes is the tabSeries FOR UPDATE on the shared row (no Document Naming Rule)."""

	def _series_sql(self, se):
		db = MagicMock()
		with patch.object(se_events.frappe, "conf", frappe._dict()), patch.object(
			lock_order.frappe, "flags", frappe._dict()
		), patch.object(lock_order.frappe, "db", db), patch.object(
			lock_order, "document_naming_rule_for_doc", return_value=None
		), patch.object(
			lock_order, "series_prefix_for_doc", return_value="MAT-STE-"
		), patch.object(se_events, "lock_bins_for_rows") as lock_bins:
			se_events.prelock_bins(se, method=None)
		lock_bins.assert_called_once()
		return [c.args for c in db.sql.call_args_list if "tabSeries" in str(c.args[0])]

	def test_named_department_transfer_issues_no_series_statement(self):
		self.assertEqual(self._series_sql(_se(DEPT)), [])

	def test_other_type_still_locks_the_shared_row(self):
		stmts = self._series_sql(_se("Material Transfer to Department"))
		self.assertEqual(len(stmts), 1)
		self.assertIn("FOR UPDATE", stmts[0][0])
		self.assertEqual(stmts[0][1], ("MAT-STE-",))


if __name__ == "__main__":
	unittest.main()
