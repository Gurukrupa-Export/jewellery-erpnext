"""Batched reserved-batch check for Stock Entry submits.

ERPNext's ``StockController.validate_reserved_batches`` (erpnext/controllers/stock_controller.py,
v16.60.0 lines 1657-1736) runs after every Stock Entry posts its ledger. For each reserved
(batch, warehouse) pair it calls ``get_batch_qty_for_stock`` once, and each call runs
``get_auto_batch_nos`` twice over the batch's whole Serial and Batch Entry history. Heavy metal
entries carry 126-163 such pairs, so the check took 10-13 s of an 11-13 s submit on prod while
the MAT-STE- counter, Bin and Batch locks were held (HS-02).

``validate_reserved_batches`` below is the v16.60.0 body with two changes only:

1. Every pending pair's batch qty comes from ONE ``get_auto_batch_nos`` call (all batches, all
   warehouses, the kwargs ``get_batch_qty_for_stock`` builds), attributed by the returned
   (batch_no, warehouse) row. ``get_available_batches`` filters ``sle.warehouse`` but groups by
   ``sbe.warehouse``; ERPNext keeps the two equal (``SerialandBatchBundle.set_warehouse``). If any
   live history row of these batches has them different, the per-pair calls are used instead.
2. The reserved-rows read adds ``sbe.parenttype = 'Stock Reservation Entry'`` (every SBE row whose
   parent is a Stock Reservation Entry has that parenttype; the filter only lets MariaDB skip the
   bundle rows earlier).

The loop order, precision, the first conflicting pair and the message are unchanged. The check
writes nothing, so the rows a submit writes are the same.

Drift guard: the fast path runs only while the upstream source of every function it mirrors hashes
to the v16.60.0 value and no class between ``CustomStockEntry`` and ``StockController`` overrides
the two methods. Otherwise ERPNext's own method runs unchanged.
"""

import functools
import hashlib
import inspect
import textwrap
from collections import defaultdict

import frappe
from erpnext.controllers import stock_controller
from erpnext.controllers.stock_controller import StockController
from erpnext.stock.doctype.serial_and_batch_bundle import serial_and_batch_bundle as sbb
from erpnext.stock.doctype.stock_entry.stock_entry import StockEntry
from frappe import _
from frappe.utils import flt

# sha256 of the normalised sources below at ERPNext v16.60.0 (identical at v16.61.0 and v16.62.0;
# v16.51.1 / v16.52.0 have no get_batch_qty_for_stock, so the fast path stays off there).
UPSTREAM_SOURCE_HASH = (
	"a301fb732c3492b1d6277a4a454cca8dab92b91de792c61499ba6a60da86d083"
)


def _upstream_functions():
	return (
		StockController.validate_reserved_batches,
		StockController.get_reserved_batches,
		stock_controller.get_batch_qty_for_stock,
		sbb.get_auto_batch_nos,
		sbb.get_available_batches,
		sbb.get_stock_ledgers_batches,
		sbb.get_reserved_batches_for_pos,
		sbb.get_reserved_batches_for_sre,
		sbb.update_available_batches,
		sbb.filter_zero_near_batches,
		sbb.combine_datetime,
	)


def normalised_source(fn):
	src = textwrap.dedent(inspect.getsource(fn))
	return "\n".join(line.rstrip() for line in src.splitlines() if line.strip())


def upstream_source_hash():
	digest = hashlib.sha256()
	for fn in _upstream_functions():
		digest.update(normalised_source(fn).encode())
		digest.update(b"\0")
	return digest.hexdigest()


@functools.cache
def fast_path_enabled():
	"""True only on the ERPNext code this module was copied from."""
	if not hasattr(stock_controller, "get_batch_qty_for_stock"):
		return False
	if (
		StockEntry.validate_reserved_batches
		is not StockController.validate_reserved_batches
	):
		return False
	if StockEntry.get_reserved_batches is not StockController.get_reserved_batches:
		return False
	try:
		return upstream_source_hash() == UPSTREAM_SOURCE_HASH
	except (AttributeError, OSError, TypeError):
		return False


def validate_reserved_batches(self):
	"""ERPNext v16.60.0 StockController.validate_reserved_batches, batched batch-qty read."""
	if not frappe.db.get_single_value("Stock Settings", "enable_stock_reservation"):
		return

	if self.doctype not in [
		"Delivery Note",
		"Sales Invoice",
		"Stock Entry",
		"Stock Reconciliation",
	]:
		return

	batches = frappe.get_all(
		"Serial and Batch Entry",
		filters={
			"voucher_type": self.doctype,
			"voucher_no": self.name,
			"docstatus": 1,
			"batch_no": ("is", "set"),
			"qty": ("<", 0),
		},
		pluck="batch_no",
	)

	if not batches:
		return

	reference_fields = {
		"Sales Invoice": ["sales_order"],
		"Delivery Note": ["against_sales_order"],
		"Stock Entry": ["work_order", "subcontracting_inward_order"],
	}.get(self.doctype, [])

	items = self.items
	if self.doctype == "Stock Entry":
		items = [self]

	own_vouchers = {
		item.get(field)
		for item in items
		for field in reference_fields
		if item.get(field)
	}

	outstanding_qty = defaultdict(float)
	reservations = defaultdict(list)
	for row in get_reserved_batches(batches):
		if row.voucher_no in own_vouchers:
			continue

		key = (row.batch_no, row.warehouse)
		outstanding = flt(row.qty) - flt(row.delivered_qty)
		outstanding_qty[key] += outstanding
		if outstanding > 0:
			reservations[key].append(row)

	precision = frappe.get_precision("Serial and Batch Entry", "qty")

	# changed: one read for every pending pair instead of one get_batch_qty_for_stock per pair
	pending = [
		key
		for key, reserved_qty in outstanding_qty.items()
		if flt(reserved_qty, precision) > 0 and key[0] and key[1]
	]
	batch_qty_map = (
		batch_qty_for_pairs(pending, self.posting_date, self.posting_time)
		if pending
		else {}
	)

	for (batch_no, warehouse), reserved_qty in outstanding_qty.items():
		if flt(reserved_qty, precision) <= 0:
			continue

		if batch_qty_map is not None and (batch_no, warehouse) in batch_qty_map:
			batch_qty = batch_qty_map[(batch_no, warehouse)]
		else:
			batch_qty = stock_controller.get_batch_qty_for_stock(
				batch_no,
				warehouse,
				posting_date=self.posting_date,
				posting_time=self.posting_time,
				consider_negative_batches=True,
			)

		if flt(batch_qty, precision) >= flt(reserved_qty, precision):
			continue

		vouchers = ", ".join(
			f"{frappe.bold(voucher_type)} {frappe.bold(voucher_no)}"
			for voucher_type, voucher_no in dict.fromkeys(
				(row.voucher_type, row.voucher_no)
				for row in reservations[(batch_no, warehouse)]
			)
		)
		frappe.throw(
			_(
				"The batch {0} is reserved for {1} in the warehouse {2} and the remaining quantity is not enough to cover the reservations. So, cannot proceed with the {3} {4}."
			).format(
				frappe.bold(batch_no),
				vouchers,
				frappe.bold(warehouse),
				frappe.bold(self.doctype),
				frappe.bold(self.name),
			),
			title=_("Reserved Batch Conflict"),
		)


def get_reserved_batches(batches):
	"""StockController.get_reserved_batches (v16.60.0) plus the sbe.parenttype filter."""
	doctype = frappe.qb.DocType("Stock Reservation Entry")
	child_doc = frappe.qb.DocType("Serial and Batch Entry")

	return (
		frappe.qb.from_(doctype)
		.join(child_doc)
		.on(doctype.name == child_doc.parent)
		.select(
			child_doc.batch_no,
			child_doc.qty,
			child_doc.delivered_qty,
			doctype.voucher_type,
			doctype.voucher_no,
			doctype.warehouse,
		)
		.where(
			(doctype.docstatus == 1)
			& (child_doc.parenttype == "Stock Reservation Entry")
			& (child_doc.batch_no.isin(batches))
		)
	).run(as_dict=True)


def has_warehouse_mismatch(batch_nos):
	"""Any live ledger row of these batches whose SBE warehouse differs from its SLE warehouse."""
	placeholders = ", ".join(["%s"] * len(batch_nos))
	return bool(
		frappe.db.sql(
			f"""SELECT 1 FROM `tabSerial and Batch Entry` sbe
			JOIN `tabStock Ledger Entry` sle ON sle.serial_and_batch_bundle = sbe.parent
			WHERE sbe.batch_no IN ({placeholders}) AND sle.is_cancelled = 0
			AND NOT (sbe.warehouse <=> sle.warehouse)
			LIMIT 1""",
			tuple(batch_nos),
		)
	)


def batch_qty_for_pairs(pairs, posting_date, posting_time):
	"""{(batch_no, warehouse): qty}, each equal to get_batch_qty_for_stock(batch_no, warehouse, ...).

	Returns None (caller uses the per-pair calls) when the SBE/SLE warehouse guard trips.
	"""
	batch_nos = sorted({batch_no for batch_no, _warehouse in pairs})
	warehouses = sorted({warehouse for _batch_no, warehouse in pairs})
	if has_warehouse_mismatch(batch_nos):
		return None

	# the kwargs get_batch_qty_for_stock builds, with lists instead of one batch and warehouse
	kwargs = frappe._dict(consider_negative_batches=True)
	kwargs.update(
		batch_no=batch_nos,
		warehouse=warehouses,
		based_on=frappe.get_single_value(
			"Stock Settings", "pick_serial_and_batch_based_on"
		),
	)
	if not kwargs.posting_datetime and posting_date:
		kwargs.posting_datetime = sbb.combine_datetime(posting_date, posting_time)

	qty = {}
	for row in sbb.get_auto_batch_nos(kwargs):
		key = (row.batch_no, row.warehouse)
		qty[key] = qty.get(key, 0) + row.qty

	return {pair: qty.get(pair, 0) for pair in pairs}
