"""Index ``tabSerial and Batch Entry`` on ``(serial_no, posting_datetime)``.

WHY
---
Every serial Stock Entry row submits a Serial and Batch Bundle, and the bundle runs ERPNext's
``check_future_entries_exists``. For a serial item that check asks for later entries with
``serial_no IN (...) OR (warehouse = W AND voucher_type = 'Stock Reconciliation')``. MariaDB
cannot serve the OR from one index. ``CustomSerialandBatchBundle.check_future_entries_exists``
splits it into two indexed reads, but only on a site where an index starts with ``serial_no``
(``has_serial_no_index``); without one the split read is slower than the original, so the
override keeps the original.

KG GK production has no such index. ERPNext 16.60.0's JSON marks ``serial_no`` as
``search_index``, but the field definition the site synced on 8 Dec 2026 has
``search_index = 0`` and the table has ``serial_no`` only as the second column of
``warehouse_serial_no_posting_datetime_index``. Measured on that copy with ERPNext 16.60.0:
0.61 s per one-serial bundle (Product Certification WO), the per-row cost of a 100-row serial
transfer (MAT-STE-130230, 21 Dec 2026: ledger rows posted at 0.46 s each).

WHY TWO COLUMNS
---------------
Frappe's schema sync counts a field as indexed when any index starts with its column, and
when the field says ``search_index = 0`` it drops a SINGLE-column index on it, whatever the
index is called (``frappe.database.mariadb.schema``: ``get_column_index`` skips indexes with
a second column). A one-column ``serial_no`` index would therefore vanish at the next sync of
this doctype. ``(serial_no, posting_datetime)`` is left alone and also fits the future check
(``serial_no IN (...) AND posting_datetime > X``).

ROW ORDER
---------
An index changes no result set, only the order of rows a query returns without a total
``ORDER BY``. Our reads of this table by serial either order their rows, aggregate, or can
match one row only: ``customer_gold_components._finished_row_of`` (``LIMIT 1``, no
``ORDER BY``) searches the finished rows of the one Stock Entry that produced the serial,
and a serial enters stock from exactly one of them.

Idempotent: skipped when an index with this name, or any index leading with these columns,
exists; logged and skipped when a column is missing. Built online (``ALGORITHM=INPLACE,
LOCK=NONE``), so writes continue while it runs. Also run on a fresh install by
``jewellery_erpnext.install._run_schema_patches``.
"""

import frappe

from jewellery_erpnext.patches.restore_missing_perf_indexes import (
	_indexes,
	_table_has_columns,
)

TABLE = "tabSerial and Batch Entry"
INDEX_NAME = "sbe_serial_no_posting_datetime_idx"
COLUMNS = ("serial_no", "posting_datetime")


def execute():
	existing = _indexes(TABLE)
	if INDEX_NAME in existing:
		if existing[INDEX_NAME] != COLUMNS:
			frappe.log_error(
				title=f"add_sbe_serial_no_index: {INDEX_NAME} differs",
				message=(
					f"`{TABLE}`.`{INDEX_NAME}` exists on {existing[INDEX_NAME]}, expected {COLUMNS}; "
					"left as it is."
				),
			)
		return
	if any(cols[: len(COLUMNS)] == COLUMNS for cols in existing.values()):
		return  # the same columns are already indexed under another name
	if not _table_has_columns(TABLE, COLUMNS):
		frappe.log_error(
			title=f"add_sbe_serial_no_index: skip {INDEX_NAME}",
			message=(
				f"Table `{TABLE}` is missing one or more of {COLUMNS}; "
				"index not added. Re-run after the doctype is fully migrated."
			),
		)
		return
	# Column names are hard-coded literals -- no user input.
	col_list = ", ".join(f"`{c}`" for c in COLUMNS)
	frappe.db.sql_ddl(
		f"ALTER TABLE `{TABLE}` ADD INDEX `{INDEX_NAME}` ({col_list}), ALGORITHM=INPLACE, LOCK=NONE"
	)
