"""Index ``tabStock Reservation Entry`` on ``(warehouse, item_code, docstatus)``.

WHY
---
ERPNext reads the reservations of one item in one warehouse on every reservation a Stock
Entry makes and on every stock posting:

* ``stock_reservation_entry.get_available_qty_to_reserve`` -- ``SUM(...) ... FOR UPDATE``
  where ``docstatus = 1 AND item_code = %s AND warehouse = %s`` (ERPNext 16.60.0, :857-873),
  run twice per reservation by the Employee IR Receive's Stock Entries;
* ``stock_ledger`` reserved stock -- the same filter plus ``creation <=`` (:746);
* ``get_sre_reserved_qty_for_item_and_warehouse`` (Bin) and
  ``get_sre_reserved_batch_nos_details``.

ERPNext indexes ``item_code`` and ``warehouse`` only one column each, so MariaDB intersects
the two (``index_merge``): 0.3 s per call on the prod restore, 39 s of a 57-row casting
receive, and the ``FOR UPDATE`` locks every reservation of the item in every warehouse and
every reservation of any item in the warehouse until the receive commits. With this index the
read is a ``ref`` on three constants (0.002 s) and locks only that item's rows in that
warehouse.

WHY WAREHOUSE FIRST
-------------------
An index changes no result set; it can only change the order of rows a query returns without
a total ``ORDER BY``. ``employee_ir.doc_events.loss_stock_entry._query_batch_and_qty_sres``
picks which reservation a loss is booked against from such a query (no ``ORDER BY``) and
filters ``item_code`` without ``warehouse`` -- the reason ``restore_missing_perf_indexes``
kept SRE indexes out. An index that leads with ``warehouse`` cannot serve that query (and
does not cover it), so its plan and row order stay as they are. Every other read of this
table that filters on ``warehouse`` either has a total ``ORDER BY`` (Frappe's ``get_all`` /
``get_value`` default to ``creation``, unique on this table), aggregates, groups (MariaDB
sorts ``GROUP BY`` output) or is consumed as a set; with all three columns equal the index
returns rows in primary-key order, as the single-column indexes and their intersection do.

Idempotent: skipped when an index with the same name or the same leading columns exists,
logged and skipped when a column is missing. Built online (``ALGORITHM=INPLACE,
LOCK=NONE``), so writes continue while it runs. Also run on a fresh install by
``jewellery_erpnext.install._run_schema_patches``.
"""

import frappe

from jewellery_erpnext.patches.restore_missing_perf_indexes import (
	_indexes,
	_table_has_columns,
)

TABLE = "tabStock Reservation Entry"
INDEX_NAME = "sre_warehouse_item_docstatus_idx"
COLUMNS = ("warehouse", "item_code", "docstatus")


def execute():
	existing = _indexes(TABLE)
	if INDEX_NAME in existing:
		if existing[INDEX_NAME] != COLUMNS:
			frappe.log_error(
				title=f"add_sre_warehouse_item_index: {INDEX_NAME} differs",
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
			title=f"add_sre_warehouse_item_index: skip {INDEX_NAME}",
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
