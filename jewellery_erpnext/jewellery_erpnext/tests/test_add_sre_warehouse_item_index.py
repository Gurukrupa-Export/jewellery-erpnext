# Copyright (c) 2026, Aerele and contributors
# For license information, please see license.txt

"""Pins the Stock Reservation Entry ``(warehouse, item_code, docstatus)`` index patch.

* THAT a missing index is built online, with the exact ``ALTER TABLE`` text, and a second
  run changes nothing.
* THAT an index with the same name is never rebuilt: left alone when its columns match,
  logged when they do not.
* THAT an index already leading with the same columns, under any name, counts as present,
  and the single-column ERPNext indexes (or an item-leading composite) do not.
* THAT a table missing a column is logged and skipped.
* THAT a fresh install runs it, and ``patches.txt`` registers it once, after
  ``[post_model_sync]``.
* THAT the index leads with ``warehouse``, and the order-sensitive loss lookup
  (``loss_stock_entry._query_batch_and_qty_sres``, no ``ORDER BY``) still filters the
  reservation without ``sre.warehouse``, so this index cannot become its plan. If that query
  gains a warehouse filter, re-check its row order before keeping this index.

DB-free: ``setUpClass`` is neutralised, ``frappe.db`` is a fake schema, and
``frappe.log_error`` is mocked.

Run with:
  bench --site gk run-tests --module jewellery_erpnext.jewellery_erpnext.tests.test_add_sre_warehouse_item_index
"""

import inspect
import os
import re
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from jewellery_erpnext import install
from jewellery_erpnext.patches import add_sre_warehouse_item_index as sre_idx

PATCH = "jewellery_erpnext.patches.add_sre_warehouse_item_index"
TABLE = "tabStock Reservation Entry"
EXPECTED_DDL = (
	"ALTER TABLE `tabStock Reservation Entry` ADD INDEX `sre_warehouse_item_docstatus_idx` "
	"(`warehouse`, `item_code`, `docstatus`), ALGORITHM=INPLACE, LOCK=NONE"
)
ALTER = re.compile(
	r"ALTER TABLE `(?P<table>[^`]+)` ADD INDEX `(?P<index>[^`]+)` \((?P<cols>[^)]+)\), "
	r"ALGORITHM=INPLACE, LOCK=NONE$"
)
# ERPNext 16.60.0 search_index fields on Stock Reservation Entry, as on the prod restore.
ERPNEXT_INDEXES = {
	"PRIMARY": ("name",),
	"creation": ("creation",),
	"item_code": ("item_code",),
	"warehouse": ("warehouse",),
	"voucher_no": ("voucher_no",),
	"voucher_detail_no": ("voucher_detail_no",),
	"project": ("project",),
	"company": ("company",),
	"from_voucher_no": ("from_voucher_no",),
}


class _Schema:
	"""Answers the patch's two ``information_schema`` reads and applies its ``ALTER``."""

	def __init__(self, indexes=None, missing_columns=()):
		self.indexes = {TABLE: dict(ERPNEXT_INDEXES if indexes is None else indexes)}
		self.missing_columns = set(missing_columns)
		self.ddl = []

	def sql(self, query, values=None):
		assert values[0] == TABLE, values
		if "information_schema.statistics" in query:
			return [
				(name, column)
				for name, columns in sorted(self.indexes[TABLE].items())
				for column in columns
			]
		if "information_schema.columns" in query:
			columns = {"name", "creation", "warehouse", "item_code", "docstatus"}
			return [(c,) for c in sorted(columns - self.missing_columns)]
		raise AssertionError(f"unexpected query: {query}")

	def sql_ddl(self, query):
		self.ddl.append(query)
		m = ALTER.match(query)
		assert m, query
		columns = tuple(c.strip(" `") for c in m["cols"].split(","))
		self.indexes[m["table"]][m["index"]] = columns


class TestAddSreWarehouseItemIndex(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def setUp(self):
		super().setUp()
		patcher = patch.object(sre_idx.frappe, "log_error")
		self.log_error = patcher.start()
		self.addCleanup(patcher.stop)

	def _run(self, schema, runs=1):
		with patch.object(sre_idx.frappe, "db", schema):
			for _ in range(runs):
				sre_idx.execute()
		return schema

	def test_builds_the_index_online(self):
		schema = self._run(_Schema())

		self.assertEqual(schema.ddl, [EXPECTED_DDL])
		self.log_error.assert_not_called()

	def test_a_second_run_changes_nothing(self):
		schema = self._run(_Schema(), runs=2)

		self.assertEqual(schema.ddl, [EXPECTED_DDL])
		self.log_error.assert_not_called()

	def test_same_name_same_columns_is_left_alone(self):
		schema = self._run(
			_Schema(
				{
					**ERPNEXT_INDEXES,
					sre_idx.INDEX_NAME: ("warehouse", "item_code", "docstatus"),
				}
			)
		)

		self.assertEqual(schema.ddl, [])
		self.log_error.assert_not_called()

	def test_same_name_other_columns_is_logged_not_rebuilt(self):
		schema = self._run(
			_Schema({**ERPNEXT_INDEXES, sre_idx.INDEX_NAME: ("warehouse",)})
		)

		self.assertEqual(schema.ddl, [])
		self.assertEqual(schema.indexes[TABLE][sre_idx.INDEX_NAME], ("warehouse",))
		self.log_error.assert_called_once()
		self.assertIn("differs", self.log_error.call_args.kwargs["title"])

	def test_an_index_leading_with_the_same_columns_counts_as_present(self):
		schema = self._run(
			_Schema(
				{
					**ERPNEXT_INDEXES,
					"wh_item_ds_name": ("warehouse", "item_code", "docstatus", "name"),
				}
			)
		)

		self.assertEqual(schema.ddl, [])
		self.log_error.assert_not_called()

	def test_item_leading_or_shorter_indexes_do_not_count(self):
		schema = self._run(
			_Schema(
				{
					**ERPNEXT_INDEXES,
					"item_wh_ds": ("item_code", "warehouse", "docstatus"),
					"wh_item": ("warehouse", "item_code"),
				}
			)
		)

		self.assertEqual(schema.ddl, [EXPECTED_DDL])

	def test_a_missing_column_is_logged_and_skipped(self):
		schema = self._run(_Schema(missing_columns=("docstatus",)))

		self.assertEqual(schema.ddl, [])
		self.log_error.assert_called_once()
		self.assertIn("skip", self.log_error.call_args.kwargs["title"])

	def test_index_leads_with_warehouse(self):
		self.assertEqual(sre_idx.COLUMNS, ("warehouse", "item_code", "docstatus"))

	def test_loss_lookup_cannot_use_the_index(self):
		"""The loss lookup has no ORDER BY; it must not filter ``sre.warehouse``."""
		from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events import (
			loss_stock_entry,
		)

		src = inspect.getsource(loss_stock_entry._query_batch_and_qty_sres)
		sql = src.split('"""', 3)[3] if src.count('"""') >= 4 else src
		where = re.findall(r"WHERE(.*?)\"\"\"", sql, flags=re.S)
		self.assertTrue(where, "the loss lookup SQL was not found")
		self.assertNotRegex(where[0], r"sre\.warehouse")
		self.assertNotRegex(where[0], r"ORDER BY")
		self.assertIn("sre.item_code = %s", where[0])

	def test_a_fresh_install_runs_it(self):
		with patch(
			"jewellery_erpnext.patches.add_customer_gold_rate_snapshot_fields.execute"
		), patch("jewellery_erpnext.patches.add_batch_component_field.execute"), patch(
			"jewellery_erpnext.patches.restore_missing_perf_indexes.execute"
		), patch(
			"jewellery_erpnext.patches.add_sbe_serial_no_index.execute"
		), patch.object(sre_idx, "execute") as execute:
			install._run_schema_patches()

		execute.assert_called_once_with()

	def test_registered_once_after_post_model_sync(self):
		path = os.path.join(frappe.get_app_path("jewellery_erpnext"), "patches.txt")
		with open(path) as f:
			lines = [line.split("#", 1)[0].strip() for line in f]

		self.assertEqual(lines.count(PATCH), 1)
		self.assertGreater(lines.index(PATCH), lines.index("[post_model_sync]"))
