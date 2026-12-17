# Copyright (c) 2024, Nirali and contributors
# For license information, please see license.txt

from copy import deepcopy
from decimal import ROUND_HALF_UP, Decimal

import frappe
from erpnext.stock.doctype.batch.batch import get_batch_qty
from frappe import _
from frappe.model.document import Document
from frappe.utils import (
	cint,
	cstr,
	date_diff,
	flt,
	get_first_day,
	get_last_day,
	nowdate,
)

from jewellery_erpnext.jewellery_erpnext.customization.utils.row_ownership import (
	CUSTOMER_INVENTORY_TYPES,
	normalize_ownership,
)
from jewellery_erpnext.jewellery_erpnext.doc_events.serial_no import set_stamping_no
from jewellery_erpnext.jewellery_erpnext.doctype.department_ir.doc_events.product_tolerance import (
	validate_snc_design_tolerance,
)
from jewellery_erpnext.permissions import require_doc_perm


class SerialNumberCreator(Document):
	def validate(self):
		# Runs on draft save AND on submit (_submit -> save), so a document created
		# before this existed repairs itself the next time it is saved or submitted.
		self._render_pending_source_rows()
		split_source_rows_by_reservation(self)

	def before_insert(self):
		validate_not_metal_only(self)
		self._render_fg_details()
		self._compute_total_weight()

	# 	if not self.fg_details:
	# 		self.load_raw_materials()

	def before_submit(self):
		# F6: the finished piece against its design's product tolerance, before any stock moves.
		validate_snc_design_tolerance(self)

	def on_submit(self):
		validate_qty(self)
		calulate_id_wise_sum_up(self)

		# Run straight through — NO synchronous retry. The lock-contention root causes are
		# fixed at source (canonical series + Bin pre-locking in
		# to_prepare_data_for_make_mnf_stock_entry / prelock_bins, and SLE/SRE hash naming),
		# so this cascade no longer self-collides on 1205/1213. The old hand-rolled
		# 3-attempt loop also re-ran partial work (begin() + db_update re-entry) and masked
		# genuine NegativeStock / Validation errors by retrying them — both removed. The only
		# retry kept in the codebase is bounded_retry on idempotent *background* jobs.
		to_prepare_data_for_make_mnf_stock_entry(self)
		update_new_serial_no(self)

	def _render_pending_source_rows(self):
		"""Fill a draft that was created before its material was reserved.

		``_render_fg_details`` runs only in ``before_insert``, and
		``create_snc_from_mwo_submit`` returns the existing document rather than rebuilding
		it -- so a Serial Number Creator auto-created at Work Order submit BEFORE anything
		was reserved would keep both tables empty for good, and ``validate_qty`` would
		refuse every submit. There was no way back.

		Only a draft with BOTH tables empty is touched: that shape is never something an
		operator meant, because clearing one table leaves the other populated. A draft the
		operator has actually edited is left alone.
		"""
		if self.docstatus != 0:
			return
		if self.fg_details or self.source_table:
			return
		if not self.manufacturing_operation:
			return

		self._render_fg_details()
		if self.source_table:
			self._compute_total_weight()

	def on_cancel(self):
		release_tracking_bom_for_finished_goods(self)

	def _render_fg_details(self):
		"""Build source_table (batch-wise) and fg_details (aggregated) from reservations."""
		mop_name = self.manufacturing_operation
		mwo_name = self.manufacturing_work_order

		if not mop_name:
			if mwo_name:
				frappe.throw(
					_(
						"Manufacturing Operation is required to render FG Details for MWO: {0}"
					).format(mwo_name)
				)
			return

		# Only auto-populate if both tables are empty (first save / draft)
		if self.fg_details or self.source_table:
			return

		# Resolve manufacturing qty (number of IDs to split across)
		mnf_qty = _resolve_snc_mnf_qty(self)
		if mnf_qty <= 0:
			return

		# Get batch-wise source rows from the job's Stock Reservation Entries
		source_rows = _get_source_raw_materials(mop_name, self)
		if not source_rows:
			# Surfaced, not thrown: this runs in before_insert, and create_snc_from_mwo_submit
			# creates the document automatically inside the Work Order submit cascade — a
			# throw here would block that submit. validate_qty refuses the SNC's own submit.
			frappe.msgprint(
				_(
					"No reserved material found for {0}. The Source Table is empty because "
					"nothing is currently reserved against this job's work orders."
				).format(
					frappe.bold(
						self.parent_manufacturing_order or self.manufacturing_work_order
					)
				),
				title=_("No Reserved Material"),
				indicator="orange",
			)
			return

		self.set("fg_details", [])
		self.set("source_table", [])

		# -- Source Table: batch-wise rows with full detail --
		for row in source_rows:
			self.append(
				"source_table",
				{
					"row_material": row.get("item_code"),
					"qty": row.get("qty"),
					"uom": row.get("uom"),
					"pcs": row.get("pcs"),
					"batch_no": row.get("batch_no"),
					"inventory_type": row.get("inventory_type"),
					"customer": row.get("customer"),
					"s_warehouse": row.get("s_warehouse"),
					"sub_setting_type": row.get("sub_setting_type"),
					"sed_item": row.get("sed_item"),
				},
			)

		# -- FG Details: aggregated by item_code, split across mnf_qty IDs --
		_append_fg_rows_aggregated(self, source_rows, mnf_qty)

	def _compute_total_weight(self):
		"""Auto-compute total_weight (product weight / gross weight) from fg_details."""
		total = 0
		for row in self.fg_details or []:
			if not row.row_material:
				continue
			first_char = row.row_material[0] if row.row_material else ""
			if first_char in ("D", "G"):
				# Carat items → convert to grams
				total += flt(row.qty) * 0.2
			else:
				total += flt(row.qty)
		self.total_weight = flt(total, 3)

	@frappe.whitelist()
	def get_serial_summary(self):
		# Define the tables
		stock_entry = frappe.qb.DocType("Stock Entry")
		serial_no = frappe.qb.DocType("Serial No")
		bom = frappe.qb.DocType("BOM")

		# Build the query
		data = (
			frappe.qb.from_(stock_entry)
			.left_join(serial_no)
			.on(
				(stock_entry.name == serial_no.purchase_document_no)
				| (stock_entry.name == serial_no.reference_name)
			)
			.left_join(bom)
			.on(serial_no.name == bom.tag_no)
			.select(
				stock_entry.name.as_("stock_entry"),
				serial_no.name.as_("serial_no"),
				bom.name.as_("bom_name"),
				serial_no.purchase_document_no,
				serial_no.reference_name,
			)
			.where(stock_entry.custom_serial_number_creator == self.name)
		).run(as_dict=True)

		return frappe.render_template(
			"jewellery_erpnext/jewellery_erpnext/doctype/serial_number_creator/serial_summery.html",
			{"data": data},
		)

	@frappe.whitelist()
	def get_bom_summary(self):
		if self.design_id_bom:
			bom_data = frappe.get_doc("BOM", self.design_id_bom)
			item_records = []
			for bom_row in bom_data.items:
				item_record = {
					"item_code": bom_row.item_code,
					"qty": bom_row.qty,
					"uom": bom_row.uom,
				}
				item_records.append(item_record)
			return frappe.render_template(
				"jewellery_erpnext/jewellery_erpnext/doctype/serial_number_creator/bom_summery.html",
				{"data": item_records},
			)


# Floating-point slack for carat/gram comparisons (mirror pc_tagging_stock_sync).
TOLERANCE = 0.0001

# The Stock Entry Detail columns a Stock Reservation Entry cannot carry. pcs, the sub
# setting type, the inventory type and the customer all live on the row that moved the
# material; SRE, Batch and Serial and Batch Entry have none of them.
_SED_ATTRIBUTE_FIELDS = [
	"name",
	"item_code",
	"batch_no",
	"pcs",
	"custom_sub_setting_type",
	"inventory_type",
	"customer",
]


def _physical_batch_qty(item_code, batch_no, warehouse):
	"""Physical SBB qty of ``(item, batch)`` in ``warehouse``, ignoring reservations.

	Mirror of ``pc_tagging_stock_sync._physical_batch_qty``. ``ignore_reserved_stock=True``
	is required: the batch we are about to consume is itself reserved by the SRE being
	processed, and the negative-stock validator checks *physical* qty — the default
	(reservation-subtracted) qty would understate the correct warehouse. Returns 0.0
	for non-batch lines / on error so callers never crash.
	"""
	if not batch_no or not warehouse:
		return 0.0
	try:
		return flt(
			get_batch_qty(batch_no, warehouse, item_code, ignore_reserved_stock=True),
			3,
		)
	except Exception:
		return 0.0


def _warehouses_with_physical_batch(item_code, batch_no):
	"""Return ``[(warehouse, qty)]`` for warehouses physically holding the batch.

	Sorted by qty descending. Used only for the fail-fast diagnostic message when no
	candidate warehouse can source the full qty. ``get_batch_qty`` with no warehouse
	returns a list of ``{batch_no, warehouse, qty}`` dicts (negative/zero batches are
	already filtered out by core).
	"""
	if not batch_no:
		return []
	try:
		rows = get_batch_qty(
			batch_no=batch_no, item_code=item_code, ignore_reserved_stock=True
		)
	except Exception:
		rows = None
	out = []
	for r in rows or []:
		if r.get("batch_no") == batch_no:
			q = flt(r.get("qty"), 3)
			if q > TOLERANCE:
				out.append((r.get("warehouse"), q))
	out.sort(key=lambda t: t[1], reverse=True)
	return out


def _free_warehouse_qty(item_code, warehouse):
	"""Unreserved qty of ``item`` in ``warehouse`` — Bin actual minus ALL reservations.

	The negative-stock validator works at this level, not the batch level: a batch can have
	plenty of physical qty in a Bin whose every gram is reserved for other sales orders.
	Returns 0.0 on any error so a lookup failure can never manufacture headroom.
	"""
	from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import (
		get_available_qty_to_reserve,
	)

	if not (item_code and warehouse):
		return 0.0
	try:
		return max(flt(get_available_qty_to_reserve(item_code, warehouse)), 0.0)
	except Exception:
		return 0.0


def _physical_holders_text(item_code, batch_no, limit=5):
	"""``"WH A: 31.189, WH B: 18.729 (+45 more warehouses)"`` — biggest holders first.

	A shared casting batch sits in every WIP warehouse on the floor: the live case listed 47
	of them and buried the two numbers that mattered. The tail is counted, not printed.
	"""
	holders = _warehouses_with_physical_batch(item_code, batch_no)
	if not holders:
		return "none"
	shown = ", ".join(f"{wh}: {qty}" for wh, qty in holders[:limit])
	rest = len(holders) - limit
	return f"{shown} (+{rest} more warehouses)" if rest > 0 else shown


def _pick_source_warehouse(item_code, batch_no, requested_qty, candidates, used=None):
	"""First candidate warehouse whose physical batch qty covers ``requested_qty``.

	Mirror of ``pc_tagging_stock_sync._pick_source_warehouse``. ``candidates`` is an
	ordered, de-duplicated, falsy-stripped list of warehouse names (highest priority
	first). For non-batch lines the first candidate is returned (nothing for the batch
	validator to check). For batch lines, returns the first candidate whose physical
	batch qty + ``TOLERANCE`` >= ``requested_qty``; ``None`` if none qualifies (the
	caller decides how to handle that).

	``used`` is an optional ``{warehouse: qty}`` ledger of what sibling rows of the same
	(item, batch) group have already claimed, subtracted from each candidate's physical
	qty. Two rows of a warehouse-split group would otherwise both resolve to the largest
	reserved warehouse and overdraw it. Left ``None`` the function behaves exactly as it
	did before the ledger existed.
	"""
	if not candidates:
		return None
	if not batch_no:
		return candidates[0]
	for wh in candidates:
		available = flt(_physical_batch_qty(item_code, batch_no, wh) or 0) - flt(
			(used or {}).get(wh, 0)
		)
		if available + TOLERANCE >= requested_qty:
			return wh
	return None


def _warehouse_has_batch_stock(item_code, batch_no, warehouse):
	"""Return True if ``batch_no`` of ``item_code`` physically has stock in ``warehouse``.

	Used when adopting a warehouse from a Stock Reservation Entry / Product
	Certification Receive. Multiple reservations can exist for the same item in
	different warehouses, and a later Stock Entry may have physically moved the
	batch elsewhere. Adopting a warehouse where the batch has no stock causes
	``BatchNegativeStockError`` when the auto-created Manufacture entry is
	submitted. A row without a batch has nothing to validate, so it is allowed.

	``ignore_reserved_stock=True`` is required: the negative-stock validator
	checks *physical* batch qty, while ``get_batch_qty`` subtracts reserved stock
	by default — and the batch we are about to consume is itself reserved by the
	SRE being processed, so the default would report 0 for the correct warehouse.
	"""
	if not batch_no:
		return True
	return (
		flt(get_batch_qty(batch_no, warehouse, item_code, ignore_reserved_stock=True))
		> 0
	)


def _sre_reserves_batch(sre_name, batch_no):
	"""Whether the Stock Reservation Entry reserves ``batch_no``.

	SREs reserve specific (item, batch) lots in their Serial and Batch Entry
	children. A Qty-based SRE has no batch children and matches any batch
	(item-level reservation, the original behaviour).
	"""
	sre_batches = frappe.get_all(
		"Serial and Batch Entry",
		filters={"parent": sre_name, "parenttype": "Stock Reservation Entry"},
		pluck="batch_no",
	)
	return (not sre_batches) or (batch_no in sre_batches)


def _pmo_mwo_names(doc):
	"""``(pmo, [submitted MWO names])`` for this SNC's Parent Manufacturing Order.

	This is the ONLY scope reservations are ever read from. Stock reserved for a
	different job — even the same item and batch, even in the same warehouse — must
	never be drawn on here. Falls back to the SNC's own MWO when the PMO has no
	submitted work orders.
	"""
	mwo_name = cstr(getattr(doc, "manufacturing_work_order", None) or "").strip()
	pmo = (
		frappe.db.get_value("Manufacturing Work Order", mwo_name, "manufacturing_order")
		if mwo_name
		else None
	)
	from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_work_order.doc_events.refinery_mwo import (
		exclude_refinery_filter,
	)

	# A Refinery Work Order's material is refinery stock, never this serial's.
	names = (
		frappe.get_all(
			"Manufacturing Work Order",
			exclude_refinery_filter({"manufacturing_order": pmo, "docstatus": 1}),
			pluck="name",
		)
		if pmo
		else []
	)
	return pmo, (names or ([mwo_name] if mwo_name else []))


def _active_sres_for(item_code, batch_no, mwo_names, warehouse=None, exclude=None):
	"""``[(sre_dict, remaining_qty)]`` for live reservations of ``(item, batch)``.

	Sorted remaining desc, then warehouse asc — deterministic regardless of DB row order.

	Only ACTIVE reservations are candidates. A fully-delivered SRE (status
	"Delivered"/"Cancelled" or ``delivered_qty >= reserved_qty``) is already consumed:
	its warehouse is stale (the batch was physically moved out), its qty must not be
	summed, and it must never be re-consumed. Remaining qty — not the status label — is
	the authoritative "still active" guard; it also covers the Partially Delivered /
	Partially Used / Closed states the coarse status filter does not catch.

	``remaining`` is BATCH-scoped: a Serial-and-Batch reservation is capped by that
	batch's own undelivered child qty, so an SRE covering three batches cannot lend its
	whole header qty to one of them. A Qty-based SRE has no batch children and reserves
	at item level, so it keeps the header remainder — the original behaviour, mirroring
	``_sre_reserves_batch``.
	"""
	if not mwo_names:
		return []

	filters = {
		"item_code": item_code,
		"docstatus": 1,
		"status": ["not in", ["Cancelled", "Delivered"]],
		"manufacturing_work_order": ["in", mwo_names],
	}
	if warehouse:
		filters["warehouse"] = warehouse

	sres = frappe.get_all(
		"Stock Reservation Entry",
		filters=filters,
		fields=["name", "warehouse", "reserved_qty", "delivered_qty"],
	)
	if exclude:
		sres = [s for s in sres if s["name"] not in exclude]
	if not sres:
		return []

	# One bulk child query for the whole set, instead of a _sre_reserves_batch
	# round-trip per SRE.
	children = {}
	for child in frappe.get_all(
		"Serial and Batch Entry",
		filters={
			"parent": ["in", [s["name"] for s in sres]],
			"parenttype": "Stock Reservation Entry",
		},
		fields=["parent", "batch_no", "qty", "delivered_qty"],
	):
		children.setdefault(child["parent"], []).append(child)

	out = []
	for sre in sres:
		remaining = _sre_remaining_for_batch(sre, children.get(sre["name"]), batch_no)
		if remaining is None:
			continue
		out.append((sre, remaining))

	out.sort(key=lambda t: (-t[1], t[0]["warehouse"] or ""))
	return out


def _sre_remaining_for_batch(sre, kids, batch_no):
	"""What one live reservation still holds for ``batch_no``, or ``None`` when it holds none.

	``kids`` are the SRE's Serial and Batch Entry children (empty for a Qty-based SRE). Shared
	by :func:`_active_sres_for` and :func:`_snc_loss_upper_bounds`, so the bound the C-01
	pre-lock plans from can never drift from the value the loss step compares.
	"""
	header_remaining = flt(sre["reserved_qty"]) - flt(sre["delivered_qty"])
	if kids:
		if batch_no and batch_no not in {k["batch_no"] for k in kids}:
			return None
		scoped = sum(
			flt(k["qty"]) - flt(k["delivered_qty"])
			for k in kids
			if not batch_no or k["batch_no"] == batch_no
		)
		remaining = min(header_remaining, scoped)
	else:
		remaining = header_remaining
	# Round to the site's 3dp stock precision BEFORE the liveness test, so the
	# threshold and the returned value agree. Filtering on the raw remainder and
	# returning the rounded one lets a remainder in (TOLERANCE, 0.0005) come back
	# as 0.0: the caller would see a "live" reservation that contributes no
	# capacity, marking sre_matched True — which consumes the SRE and skips the
	# PC-Receive / Stock-Entry warehouse fallbacks on the strength of nothing.
	# ``_reserved_warehouse_caps`` already rounds-then-filters; match it.
	remaining = flt(remaining, 3)
	if remaining <= TOLERANCE:
		return None
	return remaining


def _snc_loss_upper_bounds(snc, row_groups, mwo_names, pmo):
	"""``{(item, batch): bound}``: at least the reservation total the loss step will compare.

	The loss step (``loss_qty = sre_reserved_qty_total - group_qty``) reads that total either
	from :func:`_active_sres_for` (live SREs, minus those an earlier group consumed) or, when
	none is live, from the latest Product Certification Receive row. This takes the larger of
	the same SRE sum without the ``exclude`` set and the LARGEST such PC row, so it can only be
	higher: exclusion and the transaction's own SRE consumption only lower the loop's figure.

	Plain reads, made before any lock. Under REPEATABLE READ the loop reads the same snapshot,
	so the bound holds; under READ COMMITTED a reservation committed in between can exceed it,
	and the Stock Entry ``before_naming`` guard then takes the Repack counter NOWAIT.
	"""
	items = sorted({item_code for item_code, _batch in row_groups if item_code})
	sre_totals = {}
	if items and mwo_names:
		sres = frappe.get_all(
			"Stock Reservation Entry",
			filters={
				"item_code": ["in", items],
				"docstatus": 1,
				"status": ["not in", ["Cancelled", "Delivered"]],
				"manufacturing_work_order": ["in", mwo_names],
			},
			fields=["name", "item_code", "warehouse", "reserved_qty", "delivered_qty"],
		)
		children = {}
		if sres:
			for child in frappe.get_all(
				"Serial and Batch Entry",
				filters={
					"parent": ["in", [s["name"] for s in sres]],
					"parenttype": "Stock Reservation Entry",
				},
				fields=["parent", "batch_no", "qty", "delivered_qty"],
			):
				children.setdefault(child["parent"], []).append(child)
		for item_code, batch_no in row_groups:
			total = 0.0
			for sre in sres:
				if sre["item_code"] != item_code:
					continue
				remaining = _sre_remaining_for_batch(
					sre, children.get(sre["name"]), batch_no
				)
				if remaining is not None:
					total += remaining
			sre_totals[(item_code, batch_no)] = total

	pc_max = {}
	if items:
		# PRIORITY 2's query (latest row per item) with the largest row instead.
		for r in frappe.db.sql(
			"""
			SELECT se_item.item_code, MAX(se_item.qty) AS qty
			FROM `tabStock Entry` se
			JOIN `tabStock Entry Detail` se_item ON se.name = se_item.parent
			JOIN `tabProduct Certification` pc ON se.product_certification = pc.name
			WHERE pc.type = 'Receive'
			  AND se.docstatus = 1
			  AND EXISTS(
			      SELECT 1 FROM `tabProduct Details` pd
			      WHERE pd.parent = pc.name
			        AND (pd.manufacturing_work_order = %(mwo)s
			             OR pd.parent_manufacturing_order = %(pmo)s)
			  )
			  AND se_item.item_code IN %(items)s
			GROUP BY se_item.item_code
			""",
			{
				"mwo": snc.manufacturing_work_order,
				"pmo": pmo,
				"items": tuple(items),
			},
			as_dict=True,
		):
			pc_max[r["item_code"]] = flt(r["qty"])

	return {
		key: max(flt(sre_totals.get(key)), flt(pc_max.get(key[0])))
		for key in row_groups
	}


def _snc_may_book_loss(snc, row_groups, mwo_names, pmo):
	"""Whether this submit can mint a Repack(Loss) Stock Entry -- the C-01 Repack pre-lock gate.

	True when any ``(item, batch)`` group's upper bound (:func:`_snc_loss_upper_bounds`) exceeds
	what the group consumes. The margin is TOLERANCE, below the 0.0005 a loss needs to survive
	``flt(loss_qty, 3) > 0``, so float noise can only widen the answer. Fails open: a bound that
	cannot be computed plans the Repack counter, exactly as before C-01.
	"""
	if not row_groups:
		return False
	try:
		bounds = _snc_loss_upper_bounds(snc, row_groups, mwo_names, pmo)
	except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
		raise
	except Exception:
		frappe.logger("jewellery_erpnext.lock_order").warning(
			"C-01: SNC %s loss bound failed; planning the Repack counter\n%s"
			% (snc.name, frappe.get_traceback())
		)
		return True
	for key, rows in row_groups.items():
		group_qty = flt(sum(flt(r["qty"]) for r in rows), 3)
		if flt(bounds.get(key)) - group_qty > TOLERANCE:
			return True
	return False


def _reserved_warehouse_caps(item_code, batch_no, mwo_names):
	"""``[(warehouse, cap_qty, [sre_names])]`` — where this job may draw the batch from.

	``cap = min(sum of reserved-remaining in that warehouse, physical batch qty there)``.
	The physical cap stops the allocator promising stock the negative-batch validator
	would reject at submit; the reservation cap stops it eating another job's metal. A
	warehouse that merely HOLDS the batch without a reservation for this PMO never
	appears in the result at all — that exclusion is structural, not a filter.

	Sorted capacity desc, then warehouse asc.
	"""
	per_wh = {}
	for sre, remaining in _active_sres_for(item_code, batch_no, mwo_names):
		wh = sre["warehouse"]
		if not wh:
			continue
		entry = per_wh.setdefault(wh, {"reserved": 0.0, "sres": []})
		entry["reserved"] += remaining
		entry["sres"].append(sre["name"])

	caps = []
	for wh, entry in per_wh.items():
		cap = flt(entry["reserved"], 3)
		if batch_no:
			cap = min(cap, _physical_batch_qty(item_code, batch_no, wh))
		cap = flt(cap, 3)
		if cap > TOLERANCE:
			caps.append((wh, cap, entry["sres"]))

	caps.sort(key=lambda t: (-t[1], t[0]))
	return caps


def _allocate_qty_across_warehouses(total_qty, caps):
	"""Greedy split of ``total_qty`` over ``caps`` → ``[(warehouse, qty)]`` or ``None``.

	``None`` means the reservations cannot cover the full qty. The caller then leaves the
	row alone so the existing single-warehouse resolution — and its fail-fast throw —
	still applies. Splitting a partially-reserved row would either strand the residue on
	an unreserved warehouse (another job's stock) or silently under-consume.

	Never emits a zero/negative row, and the allocations sum to the caller's
	``total_qty`` exactly: the sub-milligram residue between ``total_qty`` and its 3dp
	rounding is folded back into the first allocation, so the per-item totals
	``calulate_id_wise_sum_up`` checks cannot drift.
	"""
	total = flt(total_qty, 3)
	if total <= TOLERANCE or not caps:
		return None

	allocations = []
	need = total
	for wh, cap, _sres in caps:
		if need <= TOLERANCE:
			break
		take = flt(min(flt(cap, 3), need), 3)
		if take <= TOLERANCE:
			continue
		allocations.append([wh, take])
		need = flt(need - take, 3)

	if need > TOLERANCE or not allocations:
		return None

	residue = flt(total_qty) - sum(a[1] for a in allocations)
	if residue:
		allocations[0][1] = allocations[0][1] + residue

	return [(wh, qty) for wh, qty in allocations]


def _allocate_pcs_across_rows(item_code, total_pcs, allocations):
	"""Distribute ``total_pcs`` over split rows, preserving the per-item total.

	Two regimes, matching the D/G-vs-other boundary ``_append_fg_rows_aggregated``
	already draws:

	* Diamond/Gemstone (``D``/``G`` prefix) — fg_details SUMS pcs across rows, and each
	  warehouse holds a distinct set of physical stones, so split proportionally to the
	  allocated weight (integer largest-remainder, total preserved, and no qty-bearing
	  row left at 0 while the count allows).
	* Metal / findings / everything else — fg_details takes ``max()``, so the whole count
	  goes on the largest allocation and the rest get 0. That preserves both the sum and
	  the max, and it is physically honest: a 0.02 g residue in another warehouse is not
	  "a piece".

	Never returns ``None`` for a row: ``Stock Entry Detail.pcs`` is a Data field with
	``default: "1"``, so a ``None`` would silently become 1 and inflate the count.
	"""
	count = len(allocations)
	if count <= 1:
		return [flt(total_pcs)] * count

	total = flt(total_pcs)
	if total <= 0:
		return [0.0] * count

	is_stone = (item_code or "")[:1].upper() in ("D", "G")
	whole = cint(total)
	if not is_stone or whole != total or whole < count:
		# Metal/other, a fractional count, or fewer stones than rows: keep the count
		# whole on the largest allocation rather than inventing fractional stones.
		parts = [0.0] * count
		parts[0] = total
		return parts

	total_qty = sum(flt(qty) for _wh, qty in allocations) or 1
	exact = [whole * flt(qty) / total_qty for _wh, qty in allocations]
	parts = [int(x) for x in exact]
	for idx in sorted(range(count), key=lambda i: -(exact[i] - parts[i]))[
		: whole - sum(parts)
	]:
		parts[idx] += 1

	# A warehouse that physically holds part of the batch holds at least one stone.
	for idx in range(count):
		if parts[idx]:
			continue
		donor = max(range(count), key=lambda i: parts[i])
		if parts[donor] > 1:
			parts[donor] -= 1
			parts[idx] = 1

	return [flt(p) for p in parts]


def _reserved_summary_text(item_code, batch_no, mwo_names):
	"""``"WH A: 3.557, WH B: 0.02 (total 3.577)"`` — what THIS job has reserved."""
	caps = _reserved_warehouse_caps(item_code, batch_no, mwo_names)
	if not caps:
		return "none"
	total = flt(sum(cap for _wh, cap, _sres in caps), 3)
	return ", ".join(f"{wh}: {cap}" for wh, cap, _sres in caps) + f" (total {total})"


def _group_source_pcs(item_code, rows):
	"""Pcs total for an (item, batch) group, mirroring ``_append_fg_rows_aggregated``."""
	values = [flt(row.pcs or 0) for row in rows]
	if not values:
		return 0.0
	if (item_code or "")[:1].upper() in ("D", "G"):
		return flt(sum(values))
	return flt(max(values))


def _same_allocation(rows, allocations):
	"""True when the source rows already match the allocation exactly."""
	if len(rows) != len(allocations):
		return False
	for row, (wh, qty) in zip(rows, allocations):
		if row.s_warehouse != wh or flt(row.qty, 3) != flt(qty, 3):
			return False
	return True


def split_source_rows_by_reservation(doc):
	"""Key ``source_table`` by (item, batch, **warehouse**) instead of (item, batch).

	One (item, batch) can legitimately be reserved for this job across SEVERAL
	warehouses — e.g. 3.557 g of a 22KT batch in Waxing WO plus a 0.02 g remainder in
	Model Making WO. A single row carrying the combined 3.577 g cannot name one source
	warehouse, and ``_pick_source_warehouse`` rightly refuses to draw the whole amount
	from a warehouse holding only part of it. Splitting the row per reserved warehouse
	is the only representation that matches the physical stock.

	``fg_details`` is deliberately untouched: it stays aggregated per item, which is what
	``calulate_id_wise_sum_up`` and the FG BOM expect. Only the source rows change, and
	the split preserves the per-item qty total, so that check still balances.

	Runs from ``validate`` so it applies on a plain draft save — the operator sees the
	split before submitting — AND on submit. ``_save`` persists child rows through
	``update_children()`` before ``on_submit`` fires, so the split rows already carry
	names when ``to_prepare_data_for_make_mnf_stock_entry`` writes back to them.

	Idempotent: the allocation is recomputed from the GROUP total, never from the
	individual rows, and nothing is consumed until submit — so a second pass sees the
	same reservations and physical qtys, produces the same allocation, and writes
	nothing. Convergent too: if the reservations later collapse onto one warehouse the
	group merges back to a single row.
	"""
	if doc.docstatus == 2 or doc.flags.get("ignore_snc_source_split"):
		return
	if not doc.source_table or not doc.manufacturing_work_order:
		return

	_pmo, mwo_names = _pmo_mwo_names(doc)
	if not mwo_names:
		return

	groups = {}
	for row in doc.source_table:
		groups.setdefault((row.row_material, row.batch_no), []).append(row)

	new_rows = []
	changed = False
	for (item_code, batch_no), rows in groups.items():
		if not item_code:
			new_rows.extend(rows)
			continue

		group_qty = flt(sum(flt(row.qty) for row in rows), 3)
		caps = _reserved_warehouse_caps(item_code, batch_no, mwo_names)
		allocations = _allocate_qty_across_warehouses(group_qty, caps)

		# Reservations exist but do not cover the row: the allocator returns None and the
		# rows are left alone, which used to be silent — the operator only found out at
		# submit, from ERPNext's negative-stock error. Say it here, on the draft save, while
		# there is still time to restore the reservation.
		reserved_total = flt(sum(cap for _wh, cap, _sres in caps), 3)
		if caps and group_qty > reserved_total + TOLERANCE:
			frappe.msgprint(
				_(
					"{0} of {1} (batch {2}) is reserved for this job, but the source rows "
					"need {3} — short by {4}. The difference has to come from unreserved "
					"stock, and the submit will fail if none is free in those warehouses."
				).format(
					reserved_total,
					item_code,
					batch_no or "-",
					group_qty,
					flt(group_qty - reserved_total, 3),
				),
				title=_("Reservation Short"),
				indicator="orange",
			)

		if not allocations or _same_allocation(rows, allocations):
			new_rows.extend(rows)
			continue

		changed = True
		pcs_parts = _allocate_pcs_across_rows(
			item_code, _group_source_pcs(item_code, rows), allocations
		)
		template = rows[0]
		for idx, ((wh, qty), pcs) in enumerate(zip(allocations, pcs_parts)):
			if idx < len(rows):
				# Reuse the existing child so its name survives — an UPDATE rather than a
				# delete + re-insert, which keeps db_set write-backs and version history
				# addressing the same rows.
				row = rows[idx]
				row.qty = qty
				row.pcs = pcs
				row.s_warehouse = wh
			else:
				row = {
					"row_material": item_code,
					"batch_no": batch_no,
					"qty": qty,
					"pcs": pcs,
					"s_warehouse": wh,
					"uom": template.uom,
					"inventory_type": template.inventory_type,
					"customer": template.customer,
					"sub_setting_type": template.sub_setting_type,
					"sed_item": template.sed_item,
					"is_customer_item": template.is_customer_item,
					"default_bom_rm": template.default_bom_rm,
					"bom_qty": template.bom_qty,
					"bom_pcs": template.bom_pcs,
				}
			new_rows.append(row)
		# Surplus rows (reservations collapsed onto fewer warehouses) are dropped here.

	if not changed:
		return

	doc.set("source_table", [])
	for row in new_rows:
		doc.append("source_table", row)
	# Re-appended child Documents keep their old idx, so renumber explicitly.
	for idx, row in enumerate(doc.source_table, start=1):
		row.idx = idx


def to_prepare_data_for_make_mnf_stock_entry(self):
	"""Use source_table (batch-wise) for stock entry creation.

	source_table has one row per (item_code, batch_no, s_warehouse) with all batch
	detail needed for the manufacturing stock entry (inventory_type, pcs, etc.). One
	(item, batch) can span several rows when the job's reservation for it is spread over
	more than one warehouse — see ``split_source_rows_by_reservation``. fg_details is
	kept for BOM creation (aggregated item/qty/pcs).
	"""

	# Build row_data from source_table (batch-wise) for stock entry
	row_data = []
	for row in self.source_table:
		# Inventory type / customer must correspond to the batch actually being
		# consumed. source_table carries these from the upstream Stock Entry
		# Detail, which can disagree with the batch (e.g. a Customer Goods batch
		# stamped "Regular Stock"), producing an inventory-type mismatch on the
		# auto-created Manufacture entry. The Batch master is authoritative here,
		# mirroring the batch-selection convention (stock_entry.js) and repack.
		inventory_type = row.inventory_type
		customer = row.customer
		if row.batch_no:
			batch_inventory_type, batch_customer = frappe.db.get_value(
				"Batch", row.batch_no, ["custom_inventory_type", "custom_customer"]
			) or (None, None)
			if batch_inventory_type:
				inventory_type = batch_inventory_type
				# BOTH customer-owned classes, not just Customer Goods.
				#
				# "Customer Stock" is a first-class ownership class -- ``row_ownership.py``
				# defines CUSTOMER_INVENTORY_TYPES as both, and the sibling resolver in
				# ``manufacturing_operation.py`` already accepts both. Testing only
				# "Customer Goods" here threw the customer away for a Customer Stock batch,
				# so metal that belongs to someone was carried into manufacture as unowned.
				customer = (
					batch_customer
					if batch_inventory_type in CUSTOMER_INVENTORY_TYPES
					else None
				)

		row_data.append(
			{
				"item_code": row.row_material,
				"qty": row.qty,
				"uom": row.uom,
				"id": 1,  # single FG item
				"inventory_type": inventory_type,
				"customer": customer,
				"batch_no": row.batch_no,
				"pcs": row.pcs,
				"s_warehouse": row.s_warehouse,
				"sub_setting_type": row.sub_setting_type,
				# 1:1 back-link to the SNC Source Table child. Warehouse write-backs key
				# on this: sibling rows of a warehouse-split group share item AND batch,
				# so an (item, batch) match would overwrite every sibling's warehouse with
				# whichever row was resolved last. create_manufacturing_entry reads the
				# keys it needs individually (it never **-splats the dict), so the extra
				# key is inert downstream.
				"snc_source_row": row.name,
			}
		)

	pmo = frappe.db.get_value(
		"Manufacturing Work Order",
		self.manufacturing_work_order,
		"manufacturing_order",
	)

	from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation.manufacturing_operation import (
		resolve_target_item_code,
	)

	# manufacturing_order alone scopes to the whole Parent Manufacturing Order, which
	# can carry Manufacturing Operations for other items/routes entirely -- narrow
	# (never replace; a repeat/rework run can share the same item across a different,
	# unrelated PMO) by ANDing in this SNC's own target item when it's resolvable.
	mop_filters = {"manufacturing_order": pmo, "docstatus": ["!=", 2]}
	target_item = resolve_target_item_code(self)
	if target_item:
		mop_filters["item_code"] = target_item
	# Refinery Work Order operations are not part of this serial's manufacturing.
	refinery_wos = (
		frappe.get_all(
			"Manufacturing Work Order",
			{"manufacturing_order": pmo, "is_refinery_mwo": 1},
			pluck="name",
		)
		if frappe.get_meta("Manufacturing Work Order").has_field("is_refinery_mwo")
		else []
	)
	if refinery_wos:
		mop_filters["manufacturing_work_order"] = ["not in", refinery_wos]

	operation_data = frappe.get_all(
		"Manufacturing Operation",
		mop_filters,
		["name as manufacturing_operation", "employee", "total_minutes", "operation"],
	)

	if row_data:
		# Canonical lock order for the WHOLE SNC cascade. This one submit mints several
		# Stock Entries — a Repack(Loss) SE per loss row plus the main Manufacture SE in
		# create_manufacturing_entry — each of which would otherwise lock its Bins
		# independently. Two concurrent SNCs drawing on the same WIP stock then interleaved
		# their per-SE Bin locks into 1213 deadlock cycles. Pin the naming counters it can mint
		# first (canonical position 2), then pre-lock every source Bin this cascade draws from, in
		# sorted order, BEFORE the first nested submit, so all concurrent SNCs acquire the
		# shared Bins in the identical sequence. Over-locking a Bin that ends up unused is
		# harmless (released on COMMIT); per-SE prelock_bins still locks each SE's own Bins.
		from jewellery_erpnext.jewellery_erpnext.lock_order import (
			lock_bins,
			preallocate_stock_entry_counters,
		)

		_pmo, all_pmo_mwos = _pmo_mwo_names(self)

		# Group the source rows by (item, batch). One (item, batch) can span several rows
		# when the job's reservation for it is spread over more than one warehouse. Every
		# row of such a group sees the SAME reservations, so reservation consumption and
		# loss must be accounted ONCE per group: per-row accounting would consume the same
		# SREs repeatedly and book a phantom Repack(Loss) for every sibling.
		row_groups = {}
		for row in row_data:
			if not row.get("s_warehouse"):
				continue
			row_groups.setdefault((row["item_code"], row.get("batch_no")), []).append(
				row
			)

		# Pin the naming counter of each nested SE type this cascade can mint, and only
		# those (lock_order RULE F): per-(company x type) Document Naming Rule counter
		# post-reshard, or the tabSeries fallback. The Manufacture SE is always minted
		# (create_manufacturing_entry below); a Repack(Loss) SE only for a group whose
		# reservation total exceeds what it consumes, which _snc_may_book_loss bounds from
		# above before any lock is taken.
		snc_types = ["Manufacture"]
		if _snc_may_book_loss(self, row_groups, all_pmo_mwos, pmo):
			snc_types.append("Repack")
		preallocate_stock_entry_counters(self.company, snc_types, plan_for=self)

		# Pre-lock every Bin this cascade may draw from — each row's own warehouse plus
		# every reserved warehouse a row could still be re-pointed at below.
		group_caps = {}
		lock_targets = [(r["item_code"], r.get("s_warehouse")) for r in row_data]
		for (item_code, batch_no), rows in row_groups.items():
			caps = _reserved_warehouse_caps(item_code, batch_no, all_pmo_mwos)
			group_caps[(item_code, batch_no)] = caps
			lock_targets.extend((item_code, wh) for wh, _cap, _sres in caps)
		lock_bins(lock_targets)

		src_by_name = {r.name: r for r in self.source_table}

		def _write_back_warehouse(row):
			"""Persist the resolved warehouse onto THIS row's source_table child.

			Keyed on the child row name, not (item, batch): sibling rows of a split group
			share item and batch, so an (item, batch) match would overwrite every sibling's
			warehouse with whichever row happened to be resolved last.
			"""
			st_row = src_by_name.get(row.get("snc_source_row"))
			if st_row and st_row.s_warehouse != row["s_warehouse"]:
				st_row.s_warehouse = row["s_warehouse"]
				st_row.db_set("s_warehouse", row["s_warehouse"])

		bins_to_update = set()
		consumed_sres = set()
		for (item_code, batch_no), rows in row_groups.items():
			group_qty = flt(sum(flt(r["qty"]) for r in rows), 3)
			sre_reserved_qty_total = 0.0
			used = {}

			# Reserved LESS than this group needs: stop here with the numbers, instead of
			# building a Stock Entry that ERPNext rejects deep inside update_stock_ledger
			# with "N units ... are reserved for other sales orders". The warehouse
			# resolution below only checks PHYSICAL batch qty, which happily passes when the
			# shortfall is that the job's own reservation went short — a batch shared with
			# other orders has plenty of physical stock, none of it consumable here. Only
			# guards groups that HAVE reservations; a group with none still falls through to
			# the PC Receive / Stock Entry warehouse fallbacks below.
			reserved_caps = group_caps.get((item_code, batch_no)) or []
			reserved_total = flt(sum(cap for _wh, cap, _sres in reserved_caps), 3)
			# What ERPNext will actually let this entry consume: the job's own reservation
			# (released as it is consumed) PLUS whatever is unreserved in those warehouses.
			# Checking the reservation alone would block submits that legitimately draw a
			# small excess from free floor stock — which is how they passed before this
			# guard existed. Only stop when nothing can cover the difference.
			consumable = flt(
				sum(
					flt(cap) + flt(_free_warehouse_qty(item_code, wh))
					for wh, cap, _sres in reserved_caps
				),
				3,
			)
			if reserved_caps and group_qty > consumable + TOLERANCE:
				frappe.throw(
					_(
						"{0} of {1} (batch {2}) is required, but this job has only {3} "
						"reserved — short by {4}, and its warehouses hold no unreserved "
						"stock to make up the difference.<br><br>"
						"<b>Reserved for this job</b> — {5}.<br>"
						"<b>Largest physical holders</b> — {6}.<br><br>"
						"The rest of the stock there is reserved for other sales orders and "
						"cannot be consumed here. Restore the missing reservation — run "
						"<code>heal_reservation_shortfall</code> for this work order, or "
						"deploy the <code>heal_lost_wip_reservations</code> patch — then "
						"submit again."
					).format(
						group_qty,
						item_code,
						batch_no or "-",
						reserved_total,
						flt(group_qty - reserved_total, 3),
						_reserved_summary_text(item_code, batch_no, all_pmo_mwos),
						_physical_holders_text(item_code, batch_no),
					)
				)

			# ── PRIORITY 1: SRE — capture warehouse + consume reservations ──
			# Scoped to the MWOs of this PMO only; stock reserved for another job is
			# never a candidate, however much of the batch it holds.
			active_sres = _active_sres_for(
				item_code, batch_no, all_pmo_mwos, exclude=consumed_sres
			)
			sre_matched = bool(active_sres)

			if sre_matched:
				sre_warehouses = [
					wh for wh, _cap, _sres in group_caps[(item_code, batch_no)]
				]

				# Largest row first, so the biggest requirement claims the warehouse that
				# can actually hold it before a small sibling nibbles at it.
				for row in sorted(rows, key=lambda r: -flt(r["qty"])):
					# Candidate order: the row's OWN warehouse first when it still carries
					# a live reservation — that is the allocation
					# split_source_rows_by_reservation sized this row against — then the
					# remaining reserved warehouses by capacity, then the row's own
					# warehouse as the last-resort fallback. Without the first entry a
					# 0.02 g sibling would resolve to the 3.557 g warehouse: both rows
					# would target it and the Manufacture entry would go negative. For
					# single-row groups the first entry never applies, so resolution is
					# exactly what it was before.
					own = row.get("s_warehouse")
					candidates = []
					if len(rows) > 1 and own in sre_warehouses:
						candidates.append(own)
					for wh in sre_warehouses:
						if wh not in candidates:
							candidates.append(wh)
					if own and own not in candidates:
						candidates.append(own)

					resolved_wh = _pick_source_warehouse(
						item_code, batch_no, flt(row["qty"], 3), candidates, used=used
					)
					if resolved_wh:
						row["s_warehouse"] = resolved_wh
						used[resolved_wh] = flt(
							flt(used.get(resolved_wh, 0)) + flt(row["qty"], 3), 3
						)
					elif batch_no:
						# No candidate physically covers the qty — fail fast with an
						# actionable message instead of a cryptic BatchNegativeStock error
						# on the auto-created Manufacture entry.
						holders_str = _physical_holders_text(item_code, batch_no)
						frappe.throw(
							_(
								"Batch {0} of {1} does not have {2} available in any "
								"reserved/source warehouse.<br><br>"
								"<b>Reserved for this job</b> — {3}.<br>"
								"<b>Largest physical holders</b> — {4}.<br><br>"
								"Stock in a warehouse without a reservation for this job "
								"cannot be consumed here."
							).format(
								batch_no,
								item_code,
								flt(row["qty"], 3),
								_reserved_summary_text(
									item_code, batch_no, all_pmo_mwos
								),
								holders_str,
							)
						)

				# Sum REMAINING qty (not reserved_qty) over the group's active SREs so a
				# partially-delivered reservation does not inflate loss_qty into a phantom
				# Repack(Loss). Summed once for the GROUP — the split rows share these
				# reservations, so per-row summing would multiply the loss by the number of
				# siblings.
				sre_reserved_qty_total = sum(rem for _sre, rem in active_sres)

				# Consume ONLY the active SREs (mark Delivered). A fully-delivered SRE is
				# excluded above and is never re-consumed; consumed_sres additionally stops
				# an item-level (Qty-based) reservation, which matches every batch, from
				# being consumed twice by two different batch groups.
				from jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry import (
					consume_stock_reservation_entry,
				)

				for sre, _rem in active_sres:
					frappe.clear_document_cache("Bin")
					sre_doc = frappe.get_doc("Stock Reservation Entry", sre["name"])
					consume_stock_reservation_entry(sre_doc, update_bin=False)
					consumed_sres.add(sre["name"])
					if sre_doc.item_code and sre_doc.warehouse:
						bins_to_update.add((sre_doc.item_code, sre_doc.warehouse))
					frappe.clear_document_cache("Bin")

				# Persist the corrected source warehouses back to source_table
				for row in rows:
					_write_back_warehouse(row)

			if not sre_matched:
				# ── PRIORITY 2: Product Certification Receive ──
				pc_receive_data = frappe.db.sql(
					"""
					SELECT se_item.t_warehouse, se_item.qty
					FROM `tabStock Entry` se
					JOIN `tabStock Entry Detail` se_item ON se.name = se_item.parent
					JOIN `tabProduct Certification` pc ON se.product_certification = pc.name
					WHERE pc.type = 'Receive'
					  AND se.docstatus = 1
					  AND EXISTS(
					      SELECT 1 FROM `tabProduct Details` pd
					      WHERE pd.parent = pc.name
					        AND (pd.manufacturing_work_order = %(mwo)s
					             OR pd.parent_manufacturing_order = %(pmo)s)
					  )
					  AND se_item.item_code = %(item_code)s
					ORDER BY se.creation DESC LIMIT 1
				""",
					{
						"mwo": self.manufacturing_work_order,
						"pmo": pmo,
						"item_code": item_code,
					},
					as_dict=1,
				)

				if pc_receive_data:
					candidate_wh = pc_receive_data[0].t_warehouse
					# Only use the PC Receive warehouse if the batch actually has stock
					# there. A later SE (e.g. pc_tagging_stock_sync return) may have
					# moved it back to Tagging, creating a different batch_no. Using
					# the stale PC WH in that case causes BatchNegativeStockError.
					batch_qty_at_candidate = (
						flt(get_batch_qty(batch_no, candidate_wh, item_code))
						if batch_no
						else flt(pc_receive_data[0].qty)
					)
					if batch_qty_at_candidate > 0:
						sre_reserved_qty_total = flt(pc_receive_data[0].qty)
						for row in rows:
							row["s_warehouse"] = candidate_wh
							_write_back_warehouse(row)
				else:
					# ── PRIORITY 3: Stock Entry linked to PMO ──
					se_wh = frappe.db.sql(
						"""
						SELECT sed.t_warehouse, sed.s_warehouse
						FROM `tabStock Entry Detail` sed
						JOIN `tabStock Entry` se ON se.name = sed.parent
						WHERE se.manufacturing_order = %s
						  AND sed.item_code = %s
						  AND se.docstatus = 1
						ORDER BY se.creation DESC
						LIMIT 1
					""",
						(self.parent_manufacturing_order, item_code),
						as_dict=True,
					)

					if se_wh:
						fallback_wh = se_wh[0].t_warehouse or se_wh[0].s_warehouse
						if fallback_wh:
							for row in rows:
								row["s_warehouse"] = fallback_wh
								_write_back_warehouse(row)

			# Group-level, so a warehouse split yields the SAME loss the single row would
			# have produced (3.557 + 0.02 consumed against 3.577 reserved -> zero loss).
			loss_qty = flt(sre_reserved_qty_total - group_qty, 3)

			if loss_qty > 0:
				variant_of = frappe.db.get_value("Item", item_code, "variant_of")
				loss_warehouse = None
				variant_loss_details = frappe.db.get_value(
					"Variant Loss Warehouse",
					{
						"parent": self.manufacturer,
						"variant": variant_of or item_code,
					},
					[
						"loss_warehouse",
						"consider_department_warehouse",
						"warehouse_type",
					],
					as_dict=1,
				)

				if variant_loss_details:
					if variant_loss_details.get("loss_warehouse"):
						loss_warehouse = variant_loss_details.get("loss_warehouse")
					elif variant_loss_details.get(
						"consider_department_warehouse"
					) and variant_loss_details.get("warehouse_type"):
						loss_warehouse = frappe.db.get_value(
							"Warehouse",
							{
								"disabled": 0,
								"department": self.department,
								"warehouse_type": variant_loss_details.get(
									"warehouse_type"
								),
							},
						)

				if loss_warehouse:
					# Duplicate guard: skip if a Repack entry already exists for this
					# SNC + item + batch. Keying on item alone would silently swallow a
					# genuine loss on a second batch of the same item and strand the metal
					# in WIP.
					existing_loss_se = frappe.db.sql(
						"""
						SELECT se.name
						FROM `tabStock Entry` se
						JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
						WHERE se.custom_serial_number_creator = %s
						  AND se.stock_entry_type = 'Repack'
						  AND se.docstatus != 2
						  AND sed.item_code = %s
						  AND sed.batch_no <=> %s
						LIMIT 1
						""",
						(self.name, item_code, batch_no),
					)
					if existing_loss_se:
						frappe.msgprint(
							_(
								"Repack (Loss) Stock Entry already exists for {0} (batch {1})"
							).format(item_code, batch_no or "-")
						)
					else:
						# Draw the loss from whatever reserved capacity the group did not
						# consume. A split group can leave residue in more than one
						# warehouse, and Repack cannot take more of a batch out of a
						# warehouse than it physically holds.
						residual = []
						for wh, cap, _sres in group_caps.get((item_code, batch_no), []):
							left = flt(flt(cap, 3) - flt(used.get(wh, 0)), 3)
							if left > TOLERANCE:
								residual.append((wh, left, _sres))
						loss_alloc = _allocate_qty_across_warehouses(
							loss_qty, residual
						) or [(rows[0]["s_warehouse"], loss_qty)]

						se_loss = frappe.new_doc("Stock Entry")
						se_loss.stock_entry_type = "Repack"
						se_loss.purpose = "Repack"
						se_loss.company = self.company
						se_loss.custom_serial_number_creator = self.name
						for loss_wh, loss_row_qty in loss_alloc:
							se_loss.append(
								"items",
								{
									"item_code": item_code,
									"qty": loss_row_qty,
									"s_warehouse": loss_wh,
									"t_warehouse": loss_warehouse,
									"batch_no": batch_no,
									"inventory_type": rows[0].get("inventory_type"),
									"customer": rows[0].get("customer"),
									"use_serial_batch_fields": 1,
								},
							)
						se_loss.insert(ignore_permissions=True)
						se_loss.submit()

			# (perf/lock-hold) Removed a per-row global frappe.clear_cache() here: it
			# wiped the entire cache on every source row, forcing cold re-reads for the
			# rest of the held-lock window. The only per-row staleness that matters (Bin
			# qty after SRE consume) is already handled by the scoped
			# clear_document_cache("Bin") at the consume step above.

		if bins_to_update:
			from erpnext.stock.utils import get_or_make_bin

			bin_names = sorted(
				list(set(get_or_make_bin(item, wh) for item, wh in bins_to_update))
			)
			for bin_name in bin_names:
				bin_doc = frappe.get_cached_doc("Bin", bin_name)
				bin_doc.update_reserved_stock()

		from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation.manufacturing_operation import (
			create_finished_goods_bom,
			create_manufacturing_entry,
		)

		se_name, fg_serial = create_manufacturing_entry(self, row_data, operation_data)

		self.fg_serial_no = fg_serial
		frappe.db.set_value(
			self.doctype,
			self.name,
			"fg_serial_no",
			fg_serial,
			update_modified=False,
		)
		create_finished_goods_bom(self, se_name, operation_data)
		submit_tracking_bom_for_finished_goods(self)

	if pmo:
		from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation.manufacturing_operation import (
			set_values_in_bulk,
		)

		from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_work_order.doc_events.refinery_mwo import (
			exclude_refinery_filter,
		)

		# A Refinery Work Order runs on its own; the serial does not complete it.
		wo_list = frappe.get_all(
			"Manufacturing Work Order",
			exclude_refinery_filter({"manufacturing_order": pmo}),
			pluck="name",
		)
		set_values_in_bulk("Manufacturing Work Order", wo_list, {"status": "Completed"})

		# Mark all relevant virtual logs as synced now that they are physically consumed
		mark_mop_logs_synced(
			[
				d.manufacturing_operation
				for d in operation_data
				if d.manufacturing_operation
			]
		)


MOP_LOG_SYNC_CHUNK = 500


def mark_mop_logs_synced(mop_names):
	"""Set ``is_synced = 1`` on the open MOP Logs of ``mop_names``, locking only those rows.

	The names come from a plain (non-locking) read, and the UPDATE is keyed on ``name``. An
	UPDATE filtered on ``manufacturing_operation`` instead has no index to use on production
	(``mop_balance_idx`` is missing there), so MariaDB range-scans ``mop_eod_sync_idx`` over
	every unsynced, uncancelled MOP Log and next-key locks all of it until this submit
	commits. Every new MOP Log is inserted into that range (``is_synced = 0``), so any
	concurrent Employee IR / Department IR insert waited on it, and an Issue that had already
	inserted a log deadlocked (20 Nov 2026: EMP-IR-Labh-2026-65488 and -65664, 1213 at the
	MOP Log INSERT, each a few seconds into a Serial Number Creator submit).

	The read sees this transaction's snapshot plus its own writes: exactly the logs this
	submit built its entries from, so only those are marked synced.
	"""
	mop_names = sorted({m for m in mop_names or [] if m})
	if not mop_names:
		return 0

	names = frappe.get_all(
		"MOP Log",
		filters={
			"manufacturing_operation": ["in", mop_names],
			"is_cancelled": 0,
			"is_synced": 0,
		},
		pluck="name",
		order_by="name asc",
	)
	for start in range(0, len(names), MOP_LOG_SYNC_CHUNK):
		chunk = names[start : start + MOP_LOG_SYNC_CHUNK]
		frappe.db.sql(
			"""
			UPDATE `tabMOP Log`
			SET is_synced = 1
			WHERE name IN %s
			  AND is_cancelled = 0
			  AND is_synced = 0
			""",
			(tuple(chunk),),
		)
	return len(names)


def get_shift(employee, start_date, end_date):
	Attendance = frappe.qb.DocType("Attendance")

	shift = (
		frappe.qb.from_(Attendance)
		.select(Attendance.shift)
		.distinct()
		.where(
			(Attendance.employee == employee)
			& (Attendance.attendance_date.between(start_date, end_date))
			& (Attendance.shift.notnull())
		)
	).run(pluck=True)

	if shift:
		return shift[0]

	return ""


def get_hourly_rate(employee):
	hourly_rate = 0
	start_date, end_date = get_first_day(nowdate()), get_last_day(nowdate())
	shift = get_shift(employee, start_date, end_date)
	shift_hours = (
		frappe.utils.flt(frappe.db.get_value("Shift Type", shift, "shift_hours")) or 10
	)

	base = frappe.db.get_value("Employee", employee, "ctc")

	holidays = get_holidays_for_employee(employee, start_date, end_date)
	working_days = date_diff(end_date, start_date) + 1

	working_days -= len(holidays)

	total_working_days = working_days
	target_working_hours = frappe.utils.flt(shift_hours * total_working_days)

	if target_working_hours:
		hourly_rate = frappe.utils.flt(base / target_working_hours)

	return hourly_rate


def get_holidays_for_employee(employee, start_date, end_date):
	from erpnext.setup.doctype.employee.employee import get_holiday_list_for_employee
	from hrms.utils.holiday_list import get_holiday_dates_between

	HOLIDAYS_BETWEEN_DATES = "holidays_between_dates"

	holiday_list = get_holiday_list_for_employee(employee)
	key = f"{holiday_list}:{start_date}:{end_date}"
	holiday_dates = frappe.cache().hget(HOLIDAYS_BETWEEN_DATES, key)

	if not holiday_dates:
		holiday_dates = get_holiday_dates_between(holiday_list, start_date, end_date)
		frappe.cache().hset(HOLIDAYS_BETWEEN_DATES, key, holiday_dates)

	return holiday_dates


def validate_not_metal_only(doc):
	"""Prevent SNC submission when only metal items exist in source_table.

	A finished jewellery piece must contain additional materials (diamond,
	gemstone, finding, etc.) beyond just metal. This validation ensures
	incomplete compositions are caught before stock entries are created.
	"""
	has_metal = False
	has_non_metal = False
	for row in doc.source_table:
		if not row.row_material:
			continue
		qty = flt(row.qty)
		if qty <= 0:
			continue
		item_group = frappe.db.get_value("Item", row.row_material, "item_group") or ""
		if "Metal" in item_group:
			has_metal = True
		else:
			has_non_metal = True

	if has_metal and not has_non_metal:
		frappe.throw(
			_(
				"Submission not allowed. Only metal details are available. "
				"Additional manufacturing details (diamond, gemstone, finding) "
				"are required before submission."
			)
		)


def validate_qty(self):
	# An empty source table means no live reservation was found for this job. Under the
	# old MOP Log fetch that could not happen — the ledger always returned something, even
	# material that had since been handed off — so nothing guarded against it. Reservations
	# are the truth now, and submitting an empty document would create a Manufacture entry
	# that consumes nothing.
	job = self.parent_manufacturing_order or self.manufacturing_work_order
	if not self.source_table and job:
		frappe.throw(
			_(
				"No reserved material found for {0}. Nothing is reserved against this "
				"job's work orders, so there is nothing to manufacture from."
			).format(frappe.bold(job)),
			title=_("No Reserved Material"),
		)

	for row in self.source_table:
		if row.qty <= 0:
			frappe.throw(_("Source Table Quantity Zero or Negative Not Allowed"))
	for row in self.fg_details:
		if row.qty == 0:
			frappe.throw(_("FG Details Table Quantity Zero Not Allowed"))


@frappe.whitelist()
def get_operation_details(
	mwo,
	pmo,
	docname=None,
	company=None,
	mnf=None,
	dpt=None,
	for_fg=None,
	design_id_bom=None,
):
	# The MOP form's Finish button; shop-floor roles holding MOP write may lack Serial Number
	# Creator create, which is why the save below ignores permissions.
	require_doc_perm("Manufacturing Operation", docname, "write")
	exist_snc_doc = frappe.get_all(
		"Serial Number Creator",
		filters={"manufacturing_operation": docname, "docstatus": ["!=", 2]},
		fields=["name"],
	)
	if exist_snc_doc:
		frappe.throw(f"Document Already Created...! {exist_snc_doc[0]['name']}")
	snc_doc = frappe.new_doc("Serial Number Creator")
	snc_doc.type = "Manufacturing"
	snc_doc.manufacturing_work_order = mwo
	snc_doc.manufacturing_operation = docname
	snc_doc.parent_manufacturing_order = pmo
	snc_doc.company = company
	snc_doc.manufacturer = mnf
	snc_doc.department = dpt
	snc_doc.for_fg = for_fg
	snc_doc.design_id_bom = design_id_bom

	snc_doc.save(ignore_permissions=True)

	frappe.msgprint(
		f"<b>Serial Number Creator</b> Document Created...! <b>Doc NO:</b> {snc_doc.name}"
	)
	return snc_doc.name


def create_snc_from_mwo_submit(mwo_name: str) -> str:
	"""Automatically create SNC when a Work Order is submitted for the Serial No department."""
	mwo = frappe.get_doc("Manufacturing Work Order", mwo_name)
	if not cint(getattr(mwo, "for_fg", 0)):
		return ""

	# Check if SNC already exists for this MWO
	mop_name = cstr(getattr(mwo, "manufacturing_operation", None) or "").strip()
	if not mop_name:
		return ""

	exist_snc = frappe.db.get_value(
		"Serial Number Creator",
		{"manufacturing_work_order": mwo_name, "docstatus": ["!=", 2]},
		"name",
	)
	if exist_snc:
		return exist_snc

	# Pre-flight gate, read from the same source the document itself will use. It used to
	# read MOP Log, which applies a different skip rule (qty <= 0 AND pcs <= 0) than
	# _get_source_raw_materials did (qty <= 0 alone) — so a job whose only non-metal line
	# was a pcs-only row passed this gate and then produced a metal-only source table,
	# failing later in validate_not_metal_only with a different message.
	_pmo, mwo_names = _pmo_mwo_names(frappe._dict(manufacturing_work_order=mwo_name))
	reserved_rows = _reserved_source_rows(mwo_names)

	if reserved_rows:
		has_metal = False
		has_non_metal = False
		for item_code in {r["item_code"] for r in reserved_rows}:
			item_group = frappe.db.get_value("Item", item_code, "item_group") or ""
			if "Metal" in item_group:
				has_metal = True
			else:
				has_non_metal = True

		if has_metal and not has_non_metal:
			frappe.throw(
				_(
					"Only metal details available. Cannot create SNC because metal definitely combines with any of other items like diamond, gemstone, finding."
				)
			)

	pmo = frappe.db.get_value(
		"Manufacturing Work Order", mwo_name, "manufacturing_order"
	)
	snc = frappe.new_doc("Serial Number Creator")
	snc.type = "Manufacturing"
	snc.manufacturing_operation = mop_name
	snc.manufacturing_work_order = mwo_name
	snc.parent_manufacturing_order = pmo
	snc.company = mwo.company
	snc.manufacturer = mwo.manufacturer
	snc.department = mwo.department
	snc.for_fg = mwo.for_fg
	snc.design_id_bom = mwo.master_bom
	snc.total_weight = 0

	snc.flags.ignore_mandatory = True
	snc.insert(ignore_permissions=True)

	return snc.name


def calulate_id_wise_sum_up(self):
	"""Validate that fg_details totals per item match source_table totals per item.

	fg_details has aggregated qty per item_code (no batch split).
	source_table has batch-wise qty per (item_code, batch_no).
	The sum of qty per item_code in both tables must match.
	"""
	# Sum qty per item in fg_details
	fg_qty_sum = {}
	for row in self.fg_details:
		if row.row_material:
			key = row.row_material
			if key not in fg_qty_sum:
				fg_qty_sum[key] = float(Decimal("0.000"))
			fg_qty_sum[key] += float(
				Decimal(str(row.qty)).quantize(Decimal("0.000"), rounding=ROUND_HALF_UP)
			)
	fg_qty_sum = {key: round(float(value), 3) for key, value in fg_qty_sum.items()}

	# Sum qty per item in source_table (batch-wise rows aggregated by item)
	source_data = frappe._dict()
	for row in self.source_table:
		source_data.setdefault(row.get("row_material"), 0)
		source_data[row.row_material] += row.qty

	for row_material, qty_sum in fg_qty_sum.items():
		src_qty = flt(source_data.get(row_material), 3)
		if src_qty and flt(qty_sum, 3) != src_qty:
			frappe.throw(
				f"Row Material in FG Details <b>{row_material}</b> does not match </br></br>"
				f"FG Details SUM: <b>{round(qty_sum, 3)}</b></br>"
				f"Source Table SUM: <b>{src_qty}</b>"
			)

	_validate_stone_pcs_conserved(self)


def _validate_stone_pcs_conserved(self):
	"""Every stone that leaves the source table must arrive in the finished goods.

	Weight is reconciled above, but pcs was not, and for diamond and gemstone items pcs is
	a physical accountability figure -- a count of stones -- not descriptive metadata. The
	two tables are built by different code (``source_table`` per reservation,
	``fg_details`` aggregated per item and split across the manufacturing ids), so nothing
	structurally guaranteed they agreed.

	What this does NOT catch, deliberately stated: an inflated SOURCE. The finished goods
	are derived from the source table, so when the source itself over-counts -- as it did
	when Stock Entry Detail attributes were keyed on (item, batch) while source rows were
	keyed on (item, batch, warehouse) -- both sides agree and this passes. Correct
	attribution at the source is what prevents that; this guards the step after it.

	Metal and findings are excluded: their rows can carry an incidental pcs that means
	"one physical piece", not a count to conserve.
	"""

	def _stone_pcs(rows):
		totals = {}
		for row in rows:
			item_code = row.get("row_material")
			if not item_code or item_code[:1].upper() not in ("D", "G"):
				continue
			totals[item_code] = totals.get(item_code, 0.0) + flt(row.get("pcs"))
		return totals

	source_pcs = _stone_pcs(self.source_table)
	fg_pcs = _stone_pcs(self.fg_details)

	for item_code, fg_total in fg_pcs.items():
		src_total = source_pcs.get(item_code)
		# An item absent from the source table is already caught by the weight check.
		if src_total is None:
			continue
		if flt(fg_total, 3) != flt(src_total, 3):
			frappe.throw(
				_(
					"Stone count for {0} does not match. FG Details has {1} pcs but the "
					"Source Table has {2} pcs. A diamond or gemstone count must be "
					"conserved between the two tables."
				).format(frappe.bold(item_code), flt(fg_total, 3), flt(src_total, 3)),
				title=_("Stone Count Mismatch"),
			)


def _save_refetches(doc, fieldname):
	"""True when doc.save() overwrites `fieldname` from its fetch_from link.

	Mirrors frappe's link validation: the value is fetched only when the source link holds a
	value, and a fetch_if_empty field keeps a value that is already set.
	"""
	df = doc.meta.get_field(fieldname)
	if not df or not df.fetch_from or df.fetch_if_empty:
		return False
	return bool(doc.get(df.fetch_from.split(".", 1)[0]))


def _fetched_value(doc, fieldname):
	"""The value doc.save() fetches into `fieldname` through its fetch_from link."""
	link_fieldname, source_fieldname = doc.meta.get_field(fieldname).fetch_from.split(
		".", 1
	)
	link_doctype = doc.meta.get_field(link_fieldname).options
	return frappe.db.get_value(link_doctype, doc.get(link_fieldname), source_fieldname)


def update_new_serial_no(self):
	new_sn_doc = frappe.get_doc("Serial No", self.fg_serial_no)
	customer = frappe.db.get_value(
		"Parent Manufacturing Order", self.parent_manufacturing_order, "customer"
	)
	# ERPNext 16.52 (frappe/erpnext#60162) refuses a save() that changes a Serial No's
	# customer; only the stock ledger may, and it writes the column directly. The customer is
	# written the same way, so the save below sees it unchanged.
	if _save_refetches(new_sn_doc, "customer"):
		# A site that fetches the customer from the serial's linked BOM (GEPL: a Property Setter
		# with fetch_from custom_bom_no.customer) has the save put the BOM's customer back over
		# whatever is set, so the BOM's customer is what the serial ends up with, as it always
		# did. Write that value, empty or not: the FG BOM carries the order's customer on GEPL,
		# and leaving the column empty made the fetch itself the refused change.
		bom_customer = _fetched_value(new_sn_doc, "customer")
		if new_sn_doc.customer != bom_customer:
			new_sn_doc.db_set("customer", bom_customer, update_modified=False)
	elif customer and new_sn_doc.customer != customer:
		# No fetch (or no BOM linked yet, so nothing to fetch from): stamp the order's customer.
		new_sn_doc.db_set("customer", customer, update_modified=False)
	existing_huid = []
	existing_certification = []

	for row in new_sn_doc.huid:
		if row.huid and row.huid not in existing_huid:
			existing_huid.append(row.huid)

		if row.certification_no and row.certification_no not in existing_certification:
			existing_certification.append(row.certification_no)

	pmo_data = frappe.db.get_all(
		"HUID Detail",
		{"parent": self.parent_manufacturing_order},
		["huid", "date", "certification_no", "certification_date"],
	)

	item_to_add = []
	for row in pmo_data:
		if row.huid and row.huid not in existing_huid:
			duplicate_row = deepcopy(row)
			duplicate_row["name"] = None
			item_to_add.append(duplicate_row)

	for row in item_to_add:
		new_sn_doc.append(
			"huid",
			{
				"huid": row.huid,
				"date": row.date,
				"certification_no": row.certification_no,
				"certification_date": row.certification_date,
			},
		)
	# THE ONLY PLACE a stamping number is ever minted. It goes onto physical metal and
	# means "the SNC produced this piece", so it is claimed here rather than from a
	# `before_save` hook on Serial No -- which stamped every Job Card tag, every Product
	# Certification write-back and every desk edit as well. set_stamping_no is idempotent,
	# so a re-run over an already-stamped piece keeps its number and burns none.
	#
	# Minting LAST satisfies lock_order RULE C: update_new_serial_no is the final call in
	# on_submit, so the terminal `tabSeries` counter is taken after every Bin lock this
	# cascade needs and is released on the commit that immediately follows.
	set_stamping_no(new_sn_doc)
	new_sn_doc.save()

	if self.serial_no and self.fg_details and self.fg_details[0].serial_no:
		serial_doc = frappe.get_doc("Serial No", self.fg_details[0].serial_no)
		previos_sr = frappe.db.get_value(
			"Serial No",
			self.serial_no,
			[
				"purchase_document_no",
				"item_code",
				"custom_repair_type",
				"custom_product_type",
			],
			as_dict=1,
		)

		huid_details = ""
		certificate_details = ""
		for row in frappe.db.get_all("HUID Detail", {"parent": self.serial_no}, ["*"]):
			if row.huid:
				huid_details += """
								{0} - {1}""".format(row.huid, row.date)
			if row.certification_no:
				certificate_details += """
								{0} - {1}""".format(
					row.certification_no, row.certification_date
				)

		for row in frappe.db.get_all(
			"Serial No Table", {"parent": self.serial_no}, ["*"]
		):
			temp_row = deepcopy(row)
			temp_row["name"] = None
			serial_doc.append("custom_serial_no_table", temp_row)

		serial_doc.append(
			"custom_serial_no_table",
			{
				"serial_no": self.serial_no,
				"item_code": previos_sr.item_code,
				"purchase_document_no": previos_sr.purchase_document_no,
				"pmo": self.parent_manufacturing_order,
				"mwo": self.manufacturing_work_order,
				"bom": self.design_id_bom,
				"huid_details": huid_details,
				"certification_details": certificate_details,
				"repair_type": previos_sr.get("repair_type"),
				"product_type": previos_sr.get("product_type"),
			},
		)
		serial_doc.save()


def _linked_tracking_bom(doc):
	"""The Tracking BOM of the SNC's work order, else of its Parent Manufacturing Order."""
	tracking_bom_name = frappe.db.get_value(
		"Manufacturing Work Order", doc.manufacturing_work_order, "custom_tracking_bom"
	)
	if not tracking_bom_name and doc.get("parent_manufacturing_order"):
		tracking_bom_name = frappe.db.get_value(
			"Parent Manufacturing Order",
			doc.parent_manufacturing_order,
			"custom_tracking_bom",
		)
	return tracking_bom_name


def release_tracking_bom_for_finished_goods(doc):
	"""On cancel, clear a Tracking BOM pointer at this SNC's FG BOM.

	Since F7 an SNC no longer writes that pointer (see submit_tracking_bom_for_finished_goods), but SNCs
	submitted before it did, and a Tracking BOM left pointing at the FG BOM blocks cancelling that BOM.
	The Tracking BOM is per item and shared by every order of it, so it stays submitted; only the
	pointer is cleared, and only while it still points at this SNC's FG BOM (a later SNC may have moved
	it on).
	"""
	tracking_bom_name = doc.get("fg_bom") and _linked_tracking_bom(doc)
	if not tracking_bom_name:
		return

	reference = frappe.db.get_value(
		"Tracking Bom",
		tracking_bom_name,
		["reference_doctype", "reference_docname"],
		as_dict=True,
	)
	if (
		reference
		and reference.reference_doctype == "BOM"
		and reference.reference_docname == doc.fg_bom
	):
		frappe.db.set_value(
			"Tracking Bom",
			tracking_bom_name,
			{"reference_doctype": None, "reference_docname": None},
			update_modified=True,
		)


def submit_tracking_bom_for_finished_goods(doc):
	"""Submit the linked Tracking BOM when the SNC creates the FG BOM -- and change nothing else on it.

	The Tracking BOM stays the PLANNED composition. The as-built BOM is ``doc.fg_bom``, already linked
	from the SNC, from ``Serial No.custom_bom_no`` and from the BOM's own ``custom_creation_docname``.

	This used to relabel it "Finished Goods" and point ``reference_docname`` at the FG BOM without
	rebuilding its tables (F7): a record that claimed to be the finished piece but held the plan
	(KLHGX62F1119: 4.169 g / 1.570 g finding / 0.486 ct against the piece's 5.5192 / 0 / 0.396). Nothing
	read the label or the pointer. One Tracking BOM serves every sibling PMO of a Manufacturing Plan
	row, so one pointer could never name each piece's BOM. Rebuilding the tables would have been worse:
	a later sibling PMO reads them for its tolerance bands, Material Requests and finding work orders.
	And the pointer blocked cancelling the FG BOM, through Frappe's back-link check.

	One pointer IS cleared: a draft whose reference is a Manufacturing Work Order. Every MWO's
	``after_insert`` writes itself there, so it names whichever sibling work order was inserted last,
	and once the Tracking BOM is submitted that dynamic link would stop anyone deleting or cancelling
	that work order for good. The old re-point used to lift it as a side effect; nothing reads it.
	"""
	if not doc.get("fg_bom"):
		return

	tracking_bom_name = _linked_tracking_bom(doc)
	if not tracking_bom_name:
		return

	tracking_bom = frappe.get_doc("Tracking Bom", tracking_bom_name)
	if tracking_bom.docstatus == 0:
		if tracking_bom.reference_doctype == "Manufacturing Work Order":
			tracking_bom.reference_doctype = None
			tracking_bom.reference_docname = None
		tracking_bom.flags.ignore_permissions = True
		tracking_bom.submit()


# def _resolve_mwo_qty(mwo):
# 	# MWO.qty is the number of pieces / manufacturing qty used for SNC ID splits.
# 	return getattr(mwo, "qty", None)


# def _resolve_snc_mnf_qty(snc_doc):
# 	# Prefer MWO qty if possible
# 	mwo_name = cstr(getattr(snc_doc, "manufacturing_work_order", None) or "").strip()
# 	if mwo_name:
# 		qty = frappe.db.get_value("Manufacturing Work Order", mwo_name, "qty")
# 		if qty is not None:
# 			return qty

# 	ids = {cstr(r.get("id")) for r in (snc_doc.get("fg_details") or []) if r.get("id")}
# 	return len(ids) or 1


# def _resolve_snc_mop(snc_doc):
# 	# Prefer explicit field if present, else derive from MWO
# 	mop_name = cstr(getattr(snc_doc, "manufacturing_operation", None) or "").strip()
# 	if mop_name:
# 		return mop_name
# 	mwo_name = cstr(getattr(snc_doc, "manufacturing_work_order", None) or "").strip()
# 	if not mwo_name:
# 		return ""
# 	return cstr(
# 		frappe.db.get_value(
# 			"Manufacturing Work Order", mwo_name, "manufacturing_operation"
# 		)
# 		or ""
# 	).strip()


# def _get_mop_is_sync(mop_name: str) -> int:
# 	"""Check if there are any non-cancelled logs for this MOP that are marked as 'is_synced'."""
# 	if not mop_name:
# 		return 0
# 	return (
# 		1
# 		if frappe.db.exists(
# 			"MOP Log",
# 			{"manufacturing_operation": mop_name, "is_synced": 1, "is_cancelled": 0},
# 		)
# 		else 0
# 	)


def _source_row_ownership(batch_no, inventory_type=None, customer=None, batch=None):
	"""``(inventory_type, customer)`` for an SNC source row: the batch's own lane first (F23).

	Ownership used to come only from a Stock Entry Detail, so a MOP Log balance row written by
	any other voucher showed none -- blank on all 5,196 SNC source rows on kg-gk. The batch is
	the physical truth, the same rule ``update_batches`` applies (F5). A batch that records no
	lane falls back to what the Stock Entry Detail said.

	``batch`` is the already-read Batch (``custom_inventory_type`` / ``custom_customer``) when
	the caller loaded many at once; it is read here otherwise.
	"""
	if batch_no:
		if batch is None:
			batch = frappe.db.get_value(
				"Batch",
				batch_no,
				["custom_inventory_type", "custom_customer"],
				as_dict=True,
			)
		if batch and batch.get("custom_inventory_type"):
			return normalize_ownership(
				batch.get("custom_inventory_type"),
				batch.get("custom_customer"),
				batch_no=batch_no,
			)
	return inventory_type, customer


def _reserved_source_rows(mwo_names):
	"""``[(item_code, batch_no, warehouse, qty, sre_names)]`` still reserved for this job.

	The row set, the quantities, the batches and the warehouses of a Serial Number Creator
	all come from here. Stock Reservation Entry is the authority for every one of them:
	a reservation is what the job actually holds, whereas MOP Log — the previous source —
	is an append-only ledger of everything that ever flowed through an operation.

	Two consequences of that difference are exactly the reported bugs. MOP Log keeps rows
	for material that has since been handed off, written off as loss or zeroed by refining,
	so items appear that are no longer the job's (measured on production: 50% of operations
	carry more items in MOP Log than in reservations). And
	``qty_after_transaction_batch_based`` is an MWO-wide running sum stamped onto a single
	operation — ``get_mwo_balance_rows`` says so outright, *"A per-MOP balance does not
	exist in this field"* — while the old code read it MOP-scoped, so the quantity differed
	from the reservation on 93% of operations.

	Scoped MWO-wide across the PMO, never by ``Stock Reservation Entry.manufacturing_operation``.
	That field is a one-shot ``Data`` stamp written when the reservation was created and never
	re-written as work hands off; on production it matches the SNC's own operation for 1 job
	in 578. ``_pmo_mwo_names`` is the scope every other reservation consumer in this app uses.

	Grouped per ``(item, batch, warehouse)`` because one item+batch can legitimately be
	reserved across several warehouses for the same job — the case
	``split_source_rows_by_reservation`` exists to represent.
	"""
	if not mwo_names:
		return []

	sres = frappe.get_all(
		"Stock Reservation Entry",
		filters={
			"docstatus": 1,
			"status": ["not in", ["Cancelled", "Delivered"]],
			"manufacturing_work_order": ["in", mwo_names],
		},
		fields=[
			"name",
			"item_code",
			"warehouse",
			"reserved_qty",
			"delivered_qty",
			"from_voucher_no",
			"from_voucher_detail_no",
		],
	)
	if not sres:
		return []

	children = {}
	for child in frappe.get_all(
		"Serial and Batch Entry",
		filters={
			"parent": ["in", [s["name"] for s in sres]],
			"parenttype": "Stock Reservation Entry",
		},
		fields=["parent", "batch_no", "qty", "delivered_qty"],
	):
		children.setdefault(child["parent"], []).append(child)

	# (item, batch, warehouse) -> {qty, sres, seds}
	grouped = {}
	for sre in sres:
		if not sre["warehouse"]:
			continue
		header_remaining = flt(sre["reserved_qty"]) - flt(sre["delivered_qty"])
		kids = children.get(sre["name"])
		# A Qty-based reservation has no batch children and reserves at item level; it
		# keeps the header remainder and yields a batch-less row, exactly as
		# ``_active_sres_for`` treats it.
		pairs = (
			[(k["batch_no"], flt(k["qty"]) - flt(k["delivered_qty"])) for k in kids]
			if kids
			else [(None, header_remaining)]
		)
		# One shared budget across all of this reservation's children, not a per-child
		# min(). Capping each child independently lets an SRE whose children have drifted
		# out of step with its header lend out MORE than the header holds -- a header with
		# 2 remaining and two children of 2 each yielded 4. The app cancels and rebuilds
		# reservations in several places, so that drift is reachable, and a reader must
		# never turn it into extra material.
		budget = max(header_remaining, 0.0)
		for batch_no, child_remaining in pairs:
			qty = flt(min(budget, child_remaining), 3)
			if qty <= TOLERANCE:
				continue
			budget -= qty
			key = (sre["item_code"], batch_no, sre["warehouse"])
			entry = grouped.setdefault(
				key, {"qty": 0.0, "sres": [], "seds": [], "parts": []}
			)
			entry["qty"] += qty
			entry["sres"].append(sre["name"])
			if sre["from_voucher_detail_no"]:
				entry["seds"].append(sre["from_voucher_detail_no"])
			# Each reservation keeps its own link and quantity (C3, F2): a group can hold a
			# linked and an unlinked reservation side by side, and the remaining stone count
			# is reconciled against what each reservation still holds.
			entry["parts"].append(
				{
					"sre": sre["name"],
					"sed": sre["from_voucher_detail_no"] or None,
					"qty": qty,
				}
			)

	out = []
	for (item_code, batch_no, warehouse), entry in grouped.items():
		qty = flt(entry["qty"], 3)
		if qty <= TOLERANCE:
			continue
		out.append(
			{
				"item_code": item_code,
				"batch_no": batch_no,
				"warehouse": warehouse,
				"qty": qty,
				"sres": entry["sres"],
				"seds": entry["seds"],
				"parts": entry["parts"],
			}
		)

	# Deterministic regardless of DB row order.
	out.sort(key=lambda r: (r["item_code"], r["batch_no"] or "", r["warehouse"]))
	return out


def _fold_sed_rows(seds):
	"""Collapse the Stock Entry Detail rows behind ONE reservation row into its attributes.

	``pcs`` sums, because a single reservation row can legitimately be backed by more than
	one Stock Entry Detail — two reservations of the same batch in the same warehouse merge
	into one source row, and each was created from its own movement.

	The descriptive fields take the first row (newest first). A genuine disagreement is
	logged rather than silently resolved: two movements of the same batch into the same
	warehouse should not carry different sub setting types, and if they do that is data to
	look at, not a coin toss.
	"""
	folded = {
		"pcs": 0.0,
		"sub_setting_type": None,
		"inventory_type": None,
		"customer": None,
		"sed_item": None,
	}
	for sed in seds:
		folded["pcs"] += flt(sed.pcs)
		if folded["sed_item"] is None:
			folded["sed_item"] = sed.name
			folded["sub_setting_type"] = sed.custom_sub_setting_type
			folded["inventory_type"] = sed.inventory_type
			folded["customer"] = sed.customer
		elif (
			sed.custom_sub_setting_type
			and folded["sub_setting_type"]
			and sed.custom_sub_setting_type != folded["sub_setting_type"]
		):
			frappe.logger().warning(
				"serial_number_creator: conflicting sub setting type for %s / %s -- "
				"kept %s, ignored %s"
				% (
					sed.item_code,
					sed.batch_no,
					folded["sub_setting_type"],
					sed.custom_sub_setting_type,
				)
			)
	return folded


def _sed_attributes_for(rows, mwo_names):
	"""``{(item_code, batch_no, warehouse): {...}}`` — the Stock Entry Detail attributes a
	reservation cannot carry, resolved PER RESERVATION ROW.

	``pcs``, ``custom_sub_setting_type``, ``inventory_type`` and ``customer`` live on the
	Stock Entry Detail row that moved the material; a Stock Reservation Entry has none of
	them, and neither does the Batch or the Serial and Batch Entry.

	KEYED LIKE THE ROWS, deliberately. One batch can be reserved for the same job in two
	warehouses -- that is the case ``split_source_rows_by_reservation`` exists for -- and
	those are two source rows carrying two different piece counts. Keying the attributes on
	``(item, batch)`` alone handed the batch's WHOLE piece count to each warehouse row, and
	``_append_fg_rows_aggregated`` then sums pcs across rows for D/G items: 40 pcs in one
	warehouse and 8 in another became 48 on both rows and 96 in the finished goods. pcs is
	a physical stone count, so that is a real over-declaration, not a display quirk.

	Resolution is by the ``from_voucher_detail_no`` link stamped at reservation time, using
	each row's OWN reservations. Rows created before that link existed fall back to matching
	the Stock Entry Detail on ``(operation of one of this job's work orders, item, batch)``
	-- but BOUNDED: a reservation is created from exactly one Stock Entry row, so a row
	takes at most as many movements as it has reservations, newest first, and each movement
	is handed to at most one row. An unbounded sum over the job's history would count the
	same physical stones once per operation they passed through: 48 stones moved through
	three operations would read as 144.
	"""
	if not rows:
		return {}

	parts_by_row = {_row_key(row): _row_parts(row) for row in rows}
	linked_names = {
		part["sed"] for parts in parts_by_row.values() for part in parts if part["sed"]
	}
	by_name = {}
	if linked_names:
		for sed in frappe.get_all(
			"Stock Entry Detail",
			filters={"name": ["in", list(linked_names)]},
			fields=_SED_ATTRIBUTE_FIELDS + ["qty", "transfer_qty", "creation"],
		):
			by_name[sed.name] = sed

	# A reservation is unlinked when it has no link OR its link resolves to nothing (a deleted
	# or unreadable row). Every unlinked reservation gets its own fallback share -- also when
	# another reservation in the same group IS linked (C3: 40 linked + 8 unlinked stones read
	# as 40 when the group's one link stopped the fallback).
	unlinked_count = {
		key: sum(1 for part in parts if part["sed"] not in by_name)
		for key, parts in parts_by_row.items()
	}

	# Candidate movements for unlinked reservations, newest first per (item, batch).
	unlinked = [row for row in rows if unlinked_count[_row_key(row)]]
	pool = {}
	if unlinked:
		operations = frappe.get_all(
			"Manufacturing Operation",
			filters={"manufacturing_work_order": ["in", mwo_names]},
			pluck="name",
		)
		if operations:
			for sed in frappe.get_all(
				"Stock Entry Detail",
				filters={
					"docstatus": 1,
					"manufacturing_operation": ["in", operations],
					"item_code": ["in", sorted({r["item_code"] for r in unlinked})],
					"batch_no": ["in", sorted({r["batch_no"] or "" for r in unlinked})],
				},
				fields=_SED_ATTRIBUTE_FIELDS,
				order_by="creation desc",
			):
				pool.setdefault((sed.item_code, sed.batch_no), []).append(sed)
		frappe.logger().info(
			"serial_number_creator: %s reserved row(s) had a reservation without a usable "
			"from_voucher_detail_no; resolved Stock Entry Detail attributes by (operation, "
			"item, batch), bounded to one movement per reservation" % len(unlinked)
		)

	linked_pcs = _linked_remaining_pcs(rows, parts_by_row, by_name, mwo_names)

	# How far into each (item, batch) candidate list we have already consumed, so no
	# movement is attributed to two warehouse rows.
	taken = {}
	attrs = {}
	for row in rows:
		key = _row_key(row)
		linked = _distinct_linked_seds(parts_by_row[key], by_name)
		fallback = []
		if unlinked_count[key]:
			pool_key = (row["item_code"], row["batch_no"])
			candidates = pool.get(pool_key, [])
			start = taken.get(pool_key, 0)
			fallback = candidates[start : start + unlinked_count[key]]
			taken[pool_key] = start + len(fallback)
		folded = _fold_sed_rows(linked + fallback)
		if key in linked_pcs:
			folded["pcs"] = linked_pcs[key] + sum(flt(sed.pcs) for sed in fallback)
		attrs[key] = folded
	return attrs


def _row_key(row):
	return (row["item_code"], row["batch_no"], row["warehouse"])


def _row_parts(row):
	"""The reservations behind one source row: ``[{sre, sed, qty}]``.

	Rows built by ``_reserved_source_rows`` carry them. A row given only ``sres`` / ``seds``
	is read as one part per reservation, linked in order, with the row's quantity on the
	linked share.
	"""
	if row.get("parts") is not None:
		return row["parts"]
	sres = row.get("sres") or [None]
	seds = list(row.get("seds") or [])
	parts = [
		{"sre": sre, "sed": seds[i] if i < len(seds) else None, "qty": 0.0}
		for i, sre in enumerate(sres)
	]
	# More links than reservations (one reservation backed by several rows): keep them all.
	for sed in seds[len(sres) :]:
		parts.append({"sre": None, "sed": sed, "qty": 0.0})
	linked = [part for part in parts if part["sed"]]
	for part in linked:
		part["qty"] = flt(row.get("qty")) / len(linked)
	return parts


def _distinct_linked_seds(parts, by_name):
	seen, out = set(), []
	for part in parts:
		name = part["sed"]
		if name in by_name and name not in seen:
			seen.add(name)
			out.append(by_name[name])
	return out


# Entries that take stones OUT of a job's reservations while the reservation is rebuilt with
# its original link: a partial Make Receive (manufacturing_operation._build_replacement_sre)
# and an Employee IR Process Loss (loss_stock_entry._reduce_sre).
_RESERVATION_CONSUMING_SE_TYPES = ("Material Receive (WORK ORDER)", "Process Loss")
_PCS_QTY_TOLERANCE = 0.001


def _is_stone(item_code):
	return (item_code or "")[:1].upper() in ("D", "G")


def _linked_remaining_pcs(rows, parts_by_row, by_name, mwo_names):
	"""``{row key: stones}`` still held by each row's LINKED reservations (F2).

	A reservation keeps its original Stock Entry Detail link when a partial Make Receive or a
	Process Loss rebuilds it smaller, so that row's ``pcs`` is the count that went IN, not the
	count left: 2 ct / 2 stones in, 1 ct / 1 stone received, the rebuilt reservation holds 1 ct
	and the link still says 2. Per diamond / gemstone batch:

	* nothing taken out (the linked rows' quantity equals what the reservations hold): the
	  linked rows' own ``pcs``, as before;
	* something taken out: the stones on this job's submitted Make Receive and Process Loss rows
	  for the batch are subtracted, provided those rows account for exactly the quantity
	  missing and every one of them records its stones.

	Anything else -- a difference the job's entries do not explain, a consuming row with no
	pcs, or one batch spread over several warehouse rows after part of it was taken out -- is
	refused with a message rather than guessed. Stones are counted, never derived from weight.
	"""
	by_batch = {}
	for row in rows:
		if not _is_stone(row["item_code"]):
			continue
		key = _row_key(row)
		if _distinct_linked_seds(parts_by_row[key], by_name):
			by_batch.setdefault((row["item_code"], row["batch_no"]), []).append(row)

	out = {}
	for (item_code, batch_no), batch_rows in by_batch.items():
		seds = {}
		remaining = 0.0
		for row in batch_rows:
			key = _row_key(row)
			for part in parts_by_row[key]:
				if part["sed"] in by_name:
					seds[part["sed"]] = by_name[part["sed"]]
					remaining += flt(part["qty"])
		moved_in = sum(
			flt(sed.get("transfer_qty") or sed.get("qty")) for sed in seds.values()
		)
		taken_out = flt(moved_in - remaining, 3)

		if taken_out <= _PCS_QTY_TOLERANCE:
			for row in batch_rows:
				key = _row_key(row)
				out[key] = sum(
					flt(sed.pcs)
					for sed in _distinct_linked_seds(parts_by_row[key], by_name)
				)
			continue

		if len(batch_rows) > 1:
			frappe.throw(
				_(
					"Cannot work out how many stones of {0} (batch {1}) remain: part of the batch "
					"was received or lost and the rest is reserved in {2} warehouses. Check the "
					"job's reservations for this batch."
				).format(item_code, batch_no or "-", len(batch_rows)),
				title=_("Stone Count Unclear"),
			)

		consumed = _consuming_rows(item_code, batch_no, mwo_names, seds.values())
		consumed_qty = sum(flt(r.get("transfer_qty") or r.get("qty")) for r in consumed)
		missing_pcs = [r for r in consumed if not flt(r.get("pcs"))]
		if abs(consumed_qty - taken_out) > _PCS_QTY_TOLERANCE or missing_pcs:
			frappe.throw(
				_(
					"Cannot work out how many stones of {0} (batch {1}) remain: {2} was moved in "
					"and {3} is still reserved, but this job's receive and loss entries account for "
					"{4}{5}. Check those entries before creating the Serial Number."
				).format(
					item_code,
					batch_no or "-",
					flt(moved_in, 3),
					flt(remaining, 3),
					flt(consumed_qty, 3),
					_(" and {0} of them record no pieces").format(len(missing_pcs))
					if missing_pcs
					else "",
				),
				title=_("Stone Count Unclear"),
			)
		stones_in = sum(flt(sed.pcs) for sed in seds.values())
		stones_out = sum(flt(r.get("pcs")) for r in consumed)
		out[_row_key(batch_rows[0])] = max(stones_in - stones_out, 0.0)
	return out


def _consuming_rows(item_code, batch_no, mwo_names, seds):
	"""Submitted Make Receive / Process Loss rows that took this batch out of the job, after the
	earliest linked movement brought it in."""
	since = min(
		(sed.get("creation") for sed in seds if sed.get("creation")), default=None
	)
	sed = frappe.qb.DocType("Stock Entry Detail")
	se = frappe.qb.DocType("Stock Entry")
	query = (
		frappe.qb.from_(sed)
		.join(se)
		.on(se.name == sed.parent)
		.select(sed.name, sed.qty, sed.transfer_qty, sed.pcs)
		.where(
			(se.docstatus == 1)
			& (se.stock_entry_type.isin(list(_RESERVATION_CONSUMING_SE_TYPES)))
			& (se.manufacturing_work_order.isin(list(mwo_names)))
			& (sed.item_code == item_code)
			& (sed.s_warehouse.isnotnull())
			& (sed.s_warehouse != "")
		)
	)
	query = (
		query.where(sed.batch_no == batch_no)
		if batch_no
		else query.where(sed.batch_no.isnull() | (sed.batch_no == ""))
	)
	if since:
		query = query.where(sed.creation >= since)
	return query.run(as_dict=True)


def _get_source_raw_materials(mop_name, snc_doc):
	"""Batch-wise source raw materials for a Serial Number Creator.

	Composed from three sources, each authoritative for what it owns:

	* **Stock Reservation Entry** — the row set, quantity, batch and warehouse
	  (``_reserved_source_rows``). This replaced MOP Log, which reported extra items on
	  50% of operations and a different quantity on 93% of them.
	* **Batch master** — ``inventory_type`` / ``customer``. Already the app's convention:
	  ``to_prepare_data_for_make_mnf_stock_entry`` and Make Receive Entry both override the
	  Stock Entry Detail's value with the batch's, because a Customer Goods batch can be
	  stamped "Regular Stock" on the entry that moved it. Applying it here as well makes the
	  grid agree with the Manufacture entry it produces.
	* **Stock Entry Detail** — ``pcs`` and ``sub_setting_type``, which no reservation carries.

	Returns a list of dicts with: item_code, batch_no, qty, uom, pcs, inventory_type,
	customer, s_warehouse, sub_setting_type, sed_item.
	"""
	_pmo, mwo_names = _pmo_mwo_names(snc_doc)
	rows = _reserved_source_rows(mwo_names)
	if not rows:
		return []

	attrs = _sed_attributes_for(rows, mwo_names)
	batches = {r["batch_no"] for r in rows if r["batch_no"]}
	batch_master = (
		{
			b.name: b
			for b in frappe.get_all(
				"Batch",
				filters={"name": ["in", list(batches)]},
				fields=["name", "custom_inventory_type", "custom_customer"],
			)
		}
		if batches
		else {}
	)

	out = []
	for row in rows:
		item_code = row["item_code"]
		batch_no = row["batch_no"]
		attr = attrs.get((item_code, batch_no, row["warehouse"]), {})

		# Batch lane first, normalised (F23); the Stock Entry Detail only when the batch
		# records none. The batches were read above in one query.
		inventory_type, customer = _source_row_ownership(
			batch_no,
			attr.get("inventory_type"),
			attr.get("customer"),
			batch=batch_master.get(batch_no) or frappe._dict(),
		)

		# pcs counts physical stones, so it is meaningful only for diamond (D) and
		# gemstone (G) items. Metal and finding rows can carry a stray pcs on the Stock
		# Entry Detail — the transfer branch of the MOP Log writer has no D/G gate — and
		# summing it would invent a piece count for a weight-tracked item.
		pcs = (
			flt(attr.get("pcs")) if (item_code or "")[:1].upper() in ("D", "G") else 0.0
		)

		out.append(
			{
				"item_code": item_code,
				"batch_no": batch_no,
				"qty": row["qty"],
				"uom": frappe.db.get_value("Item", item_code, "stock_uom")
				if item_code
				else None,
				"pcs": pcs,
				"inventory_type": inventory_type,
				"customer": customer,
				"sub_setting_type": attr.get("sub_setting_type"),
				"sed_item": attr.get("sed_item"),
				"s_warehouse": row["warehouse"],
			}
		)
	return out


def _resolve_snc_mnf_qty(snc_doc):
	"""Resolve the manufacturing quantity for SNC ID splits.

	Prefers MWO qty if available, otherwise defaults to 1.
	"""
	mwo_name = cstr(getattr(snc_doc, "manufacturing_work_order", None) or "").strip()
	if mwo_name:
		qty = frappe.db.get_value("Manufacturing Work Order", mwo_name, "qty")
		if qty is not None:
			return int(flt(qty)) or 1
	return 1


def _append_fg_rows_aggregated(snc_doc, source_rows, mnf_qty: int):
	"""Append fg_details rows aggregated by item_code (no batch splitting).

	Each unique item_code gets one row per mnf_id with qty/pcs split evenly.
	The last ID gets the remainder to avoid rounding errors.
	"""
	# Aggregate by item_code
	item_agg = {}
	for row in source_rows:
		key = row.get("item_code")
		if key not in item_agg:
			item_agg[key] = {
				"qty": 0,
				"pcs": 0,
				"uom": row.get("uom"),
				"sub_setting_type": row.get("sub_setting_type"),
			}
		item_agg[key]["qty"] += flt(row.get("qty") or 0)

		# Diamond/Gemstone items (prefix D or G): each batch is a distinct physical
		# stone, so pcs should be summed across batches.
		# Metal and all other items: multiple batches are weight splits of the SAME
		# physical piece, so use max() to avoid double-counting the pcs.
		first_char = (key or "")[0].upper() if key else ""
		if first_char in ("D", "G"):
			item_agg[key]["pcs"] += flt(row.get("pcs") or 0)
		else:
			item_agg[key]["pcs"] = max(item_agg[key]["pcs"], flt(row.get("pcs") or 0))

	# Split across mnf_qty IDs
	for mnf_id in range(1, int(mnf_qty) + 1):
		for item_code, agg in item_agg.items():
			total_qty = flt(agg["qty"])
			total_pcs = flt(agg["pcs"])

			_qty = flt(total_qty / mnf_qty, 3)
			_pcs = flt(total_pcs / mnf_qty, 3)

			if mnf_id == mnf_qty:
				# Last ID gets remainder
				already_allocated_qty = flt(_qty * (mnf_qty - 1), 3)
				already_allocated_pcs = flt(_pcs * (mnf_qty - 1), 3)
				_qty = flt(total_qty - already_allocated_qty, 3)
				_pcs = flt(total_pcs - already_allocated_pcs, 3)

			snc_doc.append(
				"fg_details",
				{
					"row_material": item_code,
					"id": mnf_id,
					"qty": _qty,
					"uom": agg["uom"],
					"pcs": _pcs,
					"sub_setting_type": agg.get("sub_setting_type"),
				},
			)


def get_correct_source_warehouse(
	item_code, batch_no=None, sales_order=None, mwo=None, mop=None
):
	"""Priority-based warehouse resolution from SREs."""

	# Priority 1: SRE for Sales Order (Submitted)
	if sales_order:
		if batch_no:
			wh = frappe.db.sql(
				"""
				SELECT sre.warehouse
				FROM `tabSerial and Batch Entry` sbe
				JOIN `tabStock Reservation Entry` sre ON sre.name = sbe.parent
				WHERE sbe.parenttype = 'Stock Reservation Entry'
				  AND sbe.batch_no = %s
				  AND sre.item_code = %s
				  AND sre.voucher_no = %s
				  AND sre.docstatus = 1
				LIMIT 1
			""",
				(batch_no, item_code, sales_order),
			)
			if wh:
				return wh[0][0], "SRE"

		wh = frappe.db.get_value(
			"Stock Reservation Entry",
			{"item_code": item_code, "voucher_no": sales_order, "docstatus": 1},
			"warehouse",
		)
		if wh:
			return wh, "SRE"

	# Priority 2: Other specific links (MWO, MOP) (Submitted)
	for field, val in [
		("manufacturing_work_order", mwo),
		("manufacturing_operation", mop),
	]:
		if not val:
			continue
		if batch_no:
			wh = frappe.db.sql(
				f"""
				SELECT sre.warehouse
				FROM `tabSerial and Batch Entry` sbe
				JOIN `tabStock Reservation Entry` sre ON sre.name = sbe.parent
				WHERE sbe.parenttype = 'Stock Reservation Entry'
				  AND sbe.batch_no = %s
				  AND sre.item_code = %s
				  AND sre.{field} = %s
				  AND sre.docstatus = 1
				LIMIT 1
			""",
				(batch_no, item_code, val),
			)
			if wh:
				return wh[0][0], "SRE"

		wh = frappe.db.get_value(
			"Stock Reservation Entry",
			{"item_code": item_code, field: val, "docstatus": 1},
			"warehouse",
		)
		if wh:
			return wh, "SRE"

	# Priority 2.5: Product Certification Receive warehouse
	# When PC happens before SNC, SREs are cancelled during PC Issue and
	# stock is moved to a WIP warehouse, then back to the department
	# warehouse via PC Receive. The PC Receive t_warehouse is the
	# definitive location of the stock after certification.
	if mwo:
		pmo_for_pc = frappe.db.get_value(
			"Manufacturing Work Order", mwo, "manufacturing_order"
		)
		if pmo_for_pc:
			pc_wh = frappe.db.sql(
				"""
				SELECT se_item.t_warehouse
				FROM `tabStock Entry` se
				JOIN `tabStock Entry Detail` se_item ON se.name = se_item.parent
				JOIN `tabProduct Certification` pc ON se.product_certification = pc.name
				WHERE pc.type = 'Receive'
				  AND se.docstatus = 1
				  AND EXISTS(
				      SELECT 1 FROM `tabProduct Details` pd
				      WHERE pd.parent = pc.name
				        AND (pd.manufacturing_work_order = %s
				             OR pd.parent_manufacturing_order = %s)
				  )
				  AND se_item.item_code = %s
				ORDER BY se.creation DESC LIMIT 1
				""",
				(mwo, pmo_for_pc, item_code),
			)
			if pc_wh:
				return pc_wh[0][0], "PC_RECEIVE"

	# Priority 3: Cancelled SRE trace (Recently released stock)
	if sales_order:
		if batch_no:
			wh = frappe.db.sql(
				"""
				SELECT sre.warehouse
				FROM `tabSerial and Batch Entry` sbe
				JOIN `tabStock Reservation Entry` sre ON sre.name = sbe.parent
				WHERE sbe.parenttype = 'Stock Reservation Entry'
				  AND sbe.batch_no = %s
				  AND sre.item_code = %s
				  AND sre.voucher_no = %s
				  AND sre.docstatus = 2
				LIMIT 1
			""",
				(batch_no, item_code, sales_order),
			)
			if wh:
				return wh[0][0], "SRE"

		wh = frappe.db.get_value(
			"Stock Reservation Entry",
			{"item_code": item_code, "voucher_no": sales_order, "docstatus": 2},
			"warehouse",
		)
		if wh:
			return wh, "SRE"

	# Priority 4: Latest Stock Movement (Fallback if no reservation exists)
	sle_wh = frappe.db.sql(
		"""SELECT warehouse FROM `tabStock Ledger Entry`
		WHERE item_code=%s AND (batch_no=%s OR %s IS NULL) AND is_cancelled=0
		ORDER BY posting_date DESC, posting_time DESC, creation DESC LIMIT 1""",
		(item_code, batch_no, batch_no),
	)
	if sle_wh:
		return sle_wh[0][0], "SLE"

	return None, None


def resolve_and_validate(
	item_code, qty, batch_no=None, sales_order=None, mwo=None, mop=None
):
	"""Combined resolution + stock validation with auto-recovery."""
	wh, source_type = get_correct_source_warehouse(
		item_code, batch_no, sales_order, mwo, mop
	)

	if not wh:
		return None

	# If resolved via SRE or PC Receive, we trust it as the source warehouse
	if source_type in ("SRE", "PC_RECEIVE"):
		return wh

	def get_available_qty(w):
		bin_data = frappe.db.get_value(
			"Bin",
			{"item_code": item_code, "warehouse": w},
			["actual_qty", "reserved_stock"],
			as_dict=1,
		)
		if not bin_data:
			return 0

		return flt(bin_data.actual_qty) - flt(bin_data.reserved_stock)

	if get_available_qty(wh) >= flt(qty):
		return wh

	# Search for any warehouse that has enough AVAILABLE stock of this BATCH
	if batch_no:
		alt_batch = frappe.db.sql(
			"""
			SELECT warehouse, SUM(actual_qty) as total_qty
			FROM `tabStock Ledger Entry`
			WHERE item_code = %s AND batch_no = %s AND is_cancelled = 0
			GROUP BY warehouse
			HAVING total_qty >= %s
			ORDER BY total_qty DESC
			LIMIT 1
		""",
			(item_code, batch_no, qty),
			as_dict=True,
		)
		if alt_batch:
			return alt_batch[0].warehouse

	# Fallback to any warehouse with available ITEM stock
	alt = frappe.db.sql(
		"""SELECT warehouse FROM `tabBin`
		WHERE item_code=%s AND (actual_qty - reserved_stock) >= %s
		ORDER BY (actual_qty - reserved_stock) DESC LIMIT 1""",
		(item_code, qty),
	)
	if alt:
		return alt[0][0]

	return wh  # Fallback to original even if short
