# Copyright (c) 2026, Aerele and contributors
# For license information, please see license.txt

"""Pins the Serial and Batch Entry ``(serial_no, posting_datetime)`` index patch.

* THAT a missing index is built online, with the exact ``ALTER TABLE`` text, and a second
  run changes nothing.
* THAT an index with the same name is never rebuilt: left alone when its columns match,
  logged when they do not.
* THAT an index already leading with the same columns, under any name, counts as present,
  and ERPNext's ``warehouse_serial_no_posting_datetime_index`` (serial_no second) does not.
* THAT a table missing a column is logged and skipped.
* THAT the index leads with ``serial_no``, so ``has_serial_no_index`` (the FX-05 switch)
  sees it, and has a second column, so Frappe's schema sync does not drop it while the
  field says ``search_index = 0`` (it drops single-column indexes only).
* THAT a fresh install runs it, and ``patches.txt`` registers it once, after
  ``[post_model_sync]`` and before ``ensure_read_path_indexes``.

DB-free: ``setUpClass`` is neutralised, ``frappe.db`` is a fake schema, and
``frappe.log_error`` is mocked.

Run with:
  bench --site gk run-tests --module jewellery_erpnext.jewellery_erpnext.tests.test_add_sbe_serial_no_index
"""

import os
import re
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from jewellery_erpnext import install
from jewellery_erpnext.patches import add_sbe_serial_no_index as sbe_idx

PATCH = "jewellery_erpnext.patches.add_sbe_serial_no_index"
TABLE = "tabSerial and Batch Entry"
EXPECTED_DDL = (
	"ALTER TABLE `tabSerial and Batch Entry` ADD INDEX `sbe_serial_no_posting_datetime_idx` "
	"(`serial_no`, `posting_datetime`), ALGORITHM=INPLACE, LOCK=NONE"
)
ALTER = re.compile(
	r"ALTER TABLE `(?P<table>[^`]+)` ADD INDEX `(?P<index>[^`]+)` \((?P<cols>[^)]+)\), "
	r"ALGORITHM=INPLACE, LOCK=NONE$"
)
# Indexes on the KG GK production restore of 8 Dec 2026 (ERPNext 16.60.0 installed).
PROD_INDEXES = {
	"PRIMARY": ("name",),
	"batch_no": ("batch_no",),
	"voucher_detail_no": ("voucher_detail_no",),
	"parent": ("parent",),
	"warehouse_batch_no_posting_datetime_index": (
		"warehouse",
		"batch_no",
		"posting_datetime",
	),
	"inventory_type_index": ("inventory_type",),
	"warehouse_serial_no_posting_datetime_index": (
		"warehouse",
		"serial_no",
		"posting_datetime",
	),
	"sbe_voucher_no_idx": ("voucher_no",),
}


class _Schema:
	"""Answers the patch's two ``information_schema`` reads and applies its ``ALTER``."""

	def __init__(self, indexes=None, missing_columns=()):
		self.indexes = {TABLE: dict(PROD_INDEXES if indexes is None else indexes)}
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
			columns = {"name", "serial_no", "batch_no", "warehouse", "posting_datetime"}
			return [(c,) for c in sorted(columns - self.missing_columns)]
		raise AssertionError(f"unexpected query: {query}")

	def sql_ddl(self, query):
		self.ddl.append(query)
		m = ALTER.match(query)
		assert m, query
		columns = tuple(c.strip(" `") for c in m["cols"].split(","))
		self.indexes[m["table"]][m["index"]] = columns


class TestAddSbeSerialNoIndex(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def setUp(self):
		super().setUp()
		patcher = patch.object(sbe_idx.frappe, "log_error")
		self.log_error = patcher.start()
		self.addCleanup(patcher.stop)

	def _run(self, schema, runs=1):
		with patch.object(sbe_idx.frappe, "db", schema):
			for _ in range(runs):
				sbe_idx.execute()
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
				{**PROD_INDEXES, sbe_idx.INDEX_NAME: ("serial_no", "posting_datetime")}
			)
		)

		self.assertEqual(schema.ddl, [])
		self.log_error.assert_not_called()

	def test_same_name_other_columns_is_logged_not_rebuilt(self):
		schema = self._run(
			_Schema({**PROD_INDEXES, sbe_idx.INDEX_NAME: ("serial_no",)})
		)

		self.assertEqual(schema.ddl, [])
		self.assertEqual(schema.indexes[TABLE][sbe_idx.INDEX_NAME], ("serial_no",))
		self.log_error.assert_called_once()
		self.assertIn("differs", self.log_error.call_args.kwargs["title"])

	def test_an_index_leading_with_the_same_columns_counts_as_present(self):
		schema = self._run(
			_Schema(
				{
					**PROD_INDEXES,
					"sn_pd_name": ("serial_no", "posting_datetime", "name"),
				}
			)
		)

		self.assertEqual(schema.ddl, [])
		self.log_error.assert_not_called()

	def test_serial_no_second_or_alone_does_not_count(self):
		# ERPNext's warehouse-led composite is already in PROD_INDEXES; a single-column
		# serial_no index can be dropped by Frappe's sync, so it does not count either.
		schema = self._run(_Schema({**PROD_INDEXES, "serial_no": ("serial_no",)}))

		self.assertEqual(schema.ddl, [EXPECTED_DDL])

	def test_a_missing_column_is_logged_and_skipped(self):
		schema = self._run(_Schema(missing_columns=("posting_datetime",)))

		self.assertEqual(schema.ddl, [])
		self.log_error.assert_called_once()
		self.assertIn("skip", self.log_error.call_args.kwargs["title"])

	def test_leads_with_serial_no_and_has_a_second_column(self):
		# serial_no first: has_serial_no_index() checks Seq_in_index = 1 AND Column_name = 'serial_no'.
		# A second column: Frappe's get_column_index() skips multi-column indexes, so a sync of a
		# search_index = 0 field never drops this one.
		self.assertEqual(sbe_idx.COLUMNS[0], "serial_no")
		self.assertGreater(len(sbe_idx.COLUMNS), 1)

	def test_the_future_check_switch_reads_a_serial_no_led_index(self):
		from jewellery_erpnext.jewellery_erpnext.customization.serial_and_batch_bundle import (
			serial_and_batch_bundle as sbb,
		)

		with patch.object(
			sbb.frappe.db, "sql", return_value=[("row",)]
		) as sql, patch.dict(sbb._SERIAL_NO_INDEX, {}, clear=True):
			self.assertTrue(sbb.has_serial_no_index())

		query = sql.call_args.args[0]
		self.assertIn("Seq_in_index = 1", query)
		self.assertIn("Column_name = 'serial_no'", query)

	def test_a_fresh_install_runs_it(self):
		with patch(
			"jewellery_erpnext.patches.add_customer_gold_rate_snapshot_fields.execute"
		), patch("jewellery_erpnext.patches.add_batch_component_field.execute"), patch(
			"jewellery_erpnext.patches.restore_missing_perf_indexes.execute"
		), patch(
			"jewellery_erpnext.patches.add_sre_warehouse_item_index.execute"
		), patch.object(sbe_idx, "execute") as execute:
			install._run_schema_patches()

		execute.assert_called_once_with()

	def test_registered_once_after_post_model_sync_before_read_path_indexes(self):
		path = os.path.join(frappe.get_app_path("jewellery_erpnext"), "patches.txt")
		with open(path) as f:
			lines = [line.split("#", 1)[0].strip() for line in f]

		self.assertEqual(lines.count(PATCH), 1)
		self.assertGreater(lines.index(PATCH), lines.index("[post_model_sync]"))
		self.assertLess(
			lines.index(PATCH),
			lines.index("jewellery_erpnext.patches.ensure_read_path_indexes"),
		)
