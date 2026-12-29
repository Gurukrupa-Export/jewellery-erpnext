import hashlib
import inspect

import frappe
from erpnext.stock.doctype.serial_and_batch_bundle import (
	serial_and_batch_bundle as _sbb,
)
from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import (
	get_auto_batch_nos,
	get_qty_based_available_batches,
)
from frappe.utils import flt, nowtime

# ERPNext ``get_auto_batch_nos`` runs ``filter_zero_near_batches`` unless
# ``do_not_check_future_batches`` is set. That filter re-runs ``get_auto_batch_nos``
# (same kwargs plus the batch list, ``posting_datetime`` dropped) and zeroes a batch
# only when the nested result has it at ``qty <= 0``. With ``consider_negative_batches``
# falsy the nested call keeps only ``flt(qty, precision) > 0`` batches, so that test
# can never match and the filter changes nothing -- but its batch-list read costs
# ~1.8 s per call on prod data (HS-03, 15 Dec 2026). ``capped_auto_batch_nos`` therefore skips it, but only while
# the ERPNext source is one of the versions this was verified on (serial_and_batch_bundle.py,
# get_auto_batch_nos + filter_zero_near_batches). Any other source: the full ERPNext path runs.
_VERIFIED_FUTURE_FILTER_SOURCES = frozenset(
	{
		# v16.51.1 and v16.52.0 (kggk_uat copy)
		"0e6b2ed56e5f882b61d64d211c2f590828edb2f1c45a2ff7cbe28cd01bed9784",
		# v16.60.0 (kggk-prod)
		"96f4f90c9ed07413ce605a182cd1149f44860c8dcb4b9a79c56d706c14b189cd",
	}
)


def _normalised_source_hash(*functions):
	"""SHA-256 of the functions' source, ignoring indentation, blank and comment lines."""
	lines = []
	for fn in functions:
		for line in inspect.getsource(fn).splitlines():
			line = line.strip()
			if line and not line.startswith("#"):
				lines.append(line)
	return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def _future_batch_filter_source_hash():
	try:
		return _normalised_source_hash(
			_sbb.get_auto_batch_nos, _sbb.filter_zero_near_batches
		)
	except Exception:
		return None


_SKIP_FUTURE_FILTER_WHEN_POSITIVE_ONLY = (
	_future_batch_filter_source_hash() in _VERIFIED_FUTURE_FILTER_SOURCES
)


class BatchValuationLedger:
	"""
	Repository for batch valuation data in Serial and Batch Bundles.
	- Fetches and stores historical batch data for efficient reuse.
	- Supports in-flight updates during stock transactions.
	"""

	def __init__(self):
		self._ledger_data = None

	def initialize(
		self,
		sles: list,
		creation=None,
		exclude_voucher_no: str = "",
		exclude_voucher_detail_nos: set = None,
	):
		"""Initialize ledger with historical batch data for given SLEs."""
		self._ledger_data = self.get_historical_batch_ledger_data(
			sles, creation, exclude_voucher_no, exclude_voucher_detail_nos
		)

	def get_historical_batch_ledger_data(
		self,
		sles: list,
		creation: str = None,
		exclude_voucher_no: str = "",
		exclude_voucher_detail_nos: set = None,
	):
		"""Fetch historical batch data for outward SLEs with precise exclusion and temporal logic."""
		outward_sles = [sle for sle in sles if flt(sle.get("actual_qty", 0)) < 0]
		if not outward_sles:
			return {}

		serial_bundle_ids = set()
		batch_nos = set()
		warehouses = set()
		item_codes = set()

		for sle in outward_sles:
			warehouses.add(sle["warehouse"])
			item_codes.add(sle["item_code"])

			if sle.get("serial_and_batch_bundle"):
				serial_bundle_ids.add(sle["serial_and_batch_bundle"])
			elif sle.get("batch_no"):
				batch_nos.add(sle["batch_no"])

		if serial_bundle_ids:
			bundle_batches = frappe.get_all(
				"Serial and Batch Entry",
				filters={"parent": ["in", list(serial_bundle_ids)]},
				fields=["batch_no"],
			)
			batch_nos.update(b.batch_no for b in bundle_batches if b.batch_no)

		if not batch_nos:
			return {}

		batchwise_batches = frappe.get_all(
			"Batch",
			filters={"name": ["in", list(batch_nos)], "use_batchwise_valuation": 1},
			fields=["name"],
		)
		batchwise_batch_nos = [b.name for b in batchwise_batches]

		if not batchwise_batch_nos:
			return {}

		params = {
			"batch_nos": tuple(batchwise_batch_nos),
			"warehouses": tuple(warehouses),
			"item_codes": tuple(item_codes),
			"exclude_voucher_no": exclude_voucher_no,
		}

		if exclude_voucher_detail_nos:
			params["exclude_voucher_detail_nos"] = tuple(exclude_voucher_detail_nos)
			voucher_exclusion_clause = (
				"AND sb.voucher_detail_no NOT IN %(exclude_voucher_detail_nos)s"
			)
		else:
			voucher_exclusion_clause = "AND sb.voucher_no <> %(exclude_voucher_no)s"

		timestamp_conditions = []
		if outward_sles[0].get("posting_date"):
			params["posting_date"] = outward_sles[0]["posting_date"]
			posting_time = outward_sles[0].get("posting_time") or nowtime()
			params["posting_time"] = posting_time

			timestamp_conditions.append("sb.posting_date < %(posting_date)s")
			timestamp_conditions.append(
				"(sb.posting_date = %(posting_date)s AND sb.posting_time < %(posting_time)s)"
			)

			if creation:
				params["creation"] = creation
				timestamp_conditions.append(
					"(sb.posting_date = %(posting_date)s AND sb.posting_time = %(posting_time)s AND sb.creation < %(creation)s)"
				)

		final_timestamp_filter = (
			f"AND ({' OR '.join(timestamp_conditions)})" if timestamp_conditions else ""
		)

		sql = f"""
			SELECT
				sb.warehouse,
				sb.item_code,
				sbe.batch_no,
				SUM(sbe.stock_value_difference) AS incoming_rate,
				SUM(sbe.qty) AS qty
			FROM `tabSerial and Batch Bundle` sb
			INNER JOIN `tabSerial and Batch Entry` sbe ON sb.name = sbe.parent
			WHERE
				sbe.batch_no IN %(batch_nos)s
				AND sb.warehouse IN %(warehouses)s
				AND sb.item_code IN %(item_codes)s
				AND sb.docstatus = 1
				AND sb.is_cancelled = 0
				AND sb.type_of_transaction IN ('Inward', 'Outward')
				AND sb.voucher_type <> 'Pick List'
				{voucher_exclusion_clause}
				{final_timestamp_filter}
			GROUP BY sb.warehouse, sb.item_code, sbe.batch_no
		"""

		results = frappe.db.sql(sql, params, as_dict=True)

		return {
			(row.warehouse, row.item_code, row.batch_no): {
				"incoming_rate": flt(row.incoming_rate),
				"qty": flt(row.qty),
			}
			for row in results
		}

	def update(self, sle, bundle_entries):
		"""Update ledger with in-flight bundle data from current SLE."""
		if not self._ledger_data or not bundle_entries:
			return

		for entry in bundle_entries:
			key = (sle.warehouse, sle.item_code, entry.batch_no)
			self._ledger_data[key] = {
				"incoming_rate": flt(
					self._ledger_data.get(key, {}).get("incoming_rate", 0.0)
				)
				+ flt(entry.stock_value_difference),
				"qty": flt(self._ledger_data.get(key, {}).get("qty", 0.0))
				+ flt(entry.qty),
			}

	def get_batch_data(self, warehouse, item_code, batch_no):
		"""Retrieve batch data for a specific warehouse, item, and batch."""
		if not self._ledger_data:
			return None
		return self._ledger_data.get((warehouse, item_code, batch_no))

	def clear(self):
		"""Reset ledger data."""
		self._ledger_data = None


def get_authoritative_batch_qty(item_code, warehouse, batch_nos):
	"""Per-batch balance from the SAME source ERPNext's submit-time negative-batch guard
	uses (``BatchNoValuation.get_batch_stock_before_date``): ``SUM(qty)`` over submitted
	``Serial and Batch Entry`` rows.

	Unlike ``erpnext ... get_available_batches`` (which INNER JOINs ``Stock Ledger Entry``
	and so silently ignores an ORPHANED bundle that has no SLE), this counts every
	``docstatus = 1`` bundle entry, so an orphan Outward bundle correctly lowers the
	balance. Returns ``{batch_no: qty}``; batches with no submitted entries are absent
	(callers treat a missing batch as 0)."""
	if not item_code or not warehouse or not batch_nos:
		return {}
	rows = frappe.db.sql(
		"""
		SELECT batch_no, SUM(qty) AS qty
		FROM `tabSerial and Batch Entry`
		WHERE docstatus = 1
		  AND item_code = %(item_code)s
		  AND warehouse = %(warehouse)s
		  AND batch_no IN %(batch_nos)s
		  AND type_of_transaction IN ('Inward', 'Outward')
		  AND voucher_type != 'Pick List'
		GROUP BY batch_no
		""",
		{
			"item_code": item_code,
			"warehouse": warehouse,
			"batch_nos": tuple(batch_nos),
		},
		as_dict=True,
	)
	return {r.batch_no: flt(r.qty) for r in rows}


def capped_auto_batch_nos(kwargs):
	"""Drop-in for erpnext ``get_auto_batch_nos`` that never offers more of a batch than
	its authoritative ``Serial and Batch Entry`` balance.

	``qty`` is intentionally stripped before the availability query so a phantom
	(orphan-inflated) batch cannot FIFO-truncate real batches out of the result; each
	batch is then capped at ``min(reported, authoritative)``, batches whose authoritative
	balance is <= 0 are dropped, and finally ``get_auto_batch_nos``' own qty-based FIFO
	truncation is re-applied. For clean data ``authoritative == reported`` for every
	batch, so the output equals ``get_auto_batch_nos(kwargs)`` (no behaviour change)."""
	if not isinstance(kwargs, dict):
		kwargs = frappe._dict(kwargs)
	requested_qty = flt(kwargs.get("qty"))

	base_kwargs = frappe._dict(kwargs)
	base_kwargs.pop(
		"qty", None
	)  # fetch ALL batches; don't let phantom stock truncate real ones
	if _SKIP_FUTURE_FILTER_WHEN_POSITIVE_ONLY and not base_kwargs.get(
		"consider_negative_batches"
	):
		# No-op filter for positive-only results; see _VERIFIED_FUTURE_FILTER_SOURCES.
		base_kwargs.do_not_check_future_batches = 1
	batches = get_auto_batch_nos(base_kwargs) or []

	item_code = kwargs.get("item_code")
	warehouse = kwargs.get("warehouse")
	# Only cap for a single (item, warehouse); degenerate inputs fall back to the raw result.
	if batches and item_code and warehouse and not isinstance(warehouse, (list, tuple)):
		auth = get_authoritative_batch_qty(
			item_code, warehouse, [b.batch_no for b in batches]
		)
		cleaned = []
		for b in batches:
			cap = flt(auth.get(b.batch_no, 0.0))
			if cap <= 0:
				continue  # phantom / fully-consumed batch — skip
			if flt(b.qty) > cap:
				b.qty = cap
			if flt(b.qty) <= 0:
				continue
			cleaned.append(b)
		batches = cleaned

	if requested_qty:
		return get_qty_based_available_batches(batches, requested_qty)
	return batches
