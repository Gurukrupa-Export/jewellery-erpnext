import hashlib

import frappe
from erpnext.stock.doctype.batch.batch import get_batch_qty
from frappe import _
from frappe.utils import cint, flt, now_datetime

from jewellery_erpnext.customer_subcontracting.cg_format import fmt3
from jewellery_erpnext.customer_subcontracting.hybrid_findings import (
	HYBRID_SALES_TYPE,
	get_batch_ref_customer_map,
	hybrid_settlement_context,
	is_own_hybrid_finding,
	needs_ref_swap,
	ref_owner_batch_names,
)
from jewellery_erpnext.jewellery_erpnext.customization.batch.doc_events.utils import (
	snc_settlement_conversion,
)
from jewellery_erpnext.jewellery_erpnext.customization.utils.metal_utils import (
	get_purity_percentage,
)
from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation.manufacturing_operation import (
	create_mr_wo_stock_entry,
	get_make_receive_entry_rows,
)
from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_work_order.doc_events.refinery_mwo import (
	exclude_refinery_filter,
)

PURITY_PRIORITY = ("24KT", "22KT", "20KT", "18KT")
# Item templates whose borrowed rows SNC settles: Metal and Finding variants...
SETTLEABLE_TEMPLATES = ("M", "F")
FINDING_TEMPLATE = "F"
# ...of gold only (M-G-..., F-G-...). The owner-stock finders source gold purities
# only, so silver, Export Gold, alloy or Lux rows could never be settled.
SETTLEABLE_METAL_TYPE = "G"


@frappe.whitelist()
def validate_button_visibility(mwo):
	mwo = _get_mwo(mwo)
	# Already settled: nothing to do. This also short-circuits the heavier live
	# Make Receive computation below for the common already-done case.
	if cint(getattr(mwo, "snc_done", 0)):
		return False
	return _mwo_needs_settlement(mwo)


def _mwo_needs_settlement(mwo):
	"""Live check: does this MWO's operation currently hold borrowed gold that must
	be settled?

	Reads the same live receivable rows ``create_snc`` actually settles
	(``_get_receivable_gold_rows``), so it is correct no matter how many
	``Material Transfer (WORK ORDER)`` documents have fed the operation. The old
	implementation inspected only the *earliest* transfer, so a later transfer that
	borrowed another customer's gold was never detected and the MWO stayed
	"Not Need".

	Does NOT consult ``snc_done`` -- that gate lives in ``validate_button_visibility``.
	``stamp_snc_requirement`` needs the raw live position so a fresh borrow can
	re-open a previously completed settlement.
	"""
	mwo = _get_mwo(mwo)
	if (
		mwo.docstatus != 1
		or not mwo.manufacturing_order
		or not mwo.manufacturing_operation
	):
		return False
	pmo_is_customer_gold = _is_customer_gold(mwo)
	rows = _get_receivable_gold_rows(mwo)
	hybrid = _hybrid_finding_context(mwo, rows, pmo_is_customer_gold)
	return any(
		_row_needs_settlement(mwo, row, pmo_is_customer_gold, hybrid) for row in rows
	)


def _hybrid_finding_context(mwo, rows, pmo_is_customer_gold):
	"""Context for the listed-finding rules in ``_row_needs_settlement``, or ``None``.

	Built for any Outwork / Hybrid order holding a customer-owned row, customer gold or not:
	the Ref Customer swap (``needs_ref_swap``) applies to both. ``pmo_is_customer_gold`` is kept
	for the callers' signature.
	"""
	return hybrid_settlement_context(
		mwo.manufacturing_order,
		[row.get("item_code") for row in rows if row.get("batch_customer")],
	)


def _is_customer_gold(mwo, for_settlement=True):
	"""Whether the order's own customer's gold counts as owned (not borrowed) for SNC.

	With ``for_settlement`` (where an order's own settlement need is decided): never on a
	Hybrid order, where only the listed findings are the customer's (the
	``is_own_hybrid_finding`` exemption), so customer metal is settled even when the
	order carries Customer Gold = Yes.

	Lender paths pass ``for_settlement=False`` and keep the plain Customer Gold flag, so a
	Hybrid lender's gold keeps its owner when it is lent and returned.
	"""
	pmo = frappe.db.get_value(
		"Parent Manufacturing Order",
		mwo.manufacturing_order,
		["is_customer_gold", "sales_type"],
		as_dict=True,
	)
	if not pmo:
		return 0
	if for_settlement and pmo.sales_type == HYBRID_SALES_TYPE:
		return 0
	return cint(pmo.is_customer_gold)


def _row_needs_settlement(mwo, row, pmo_is_customer_gold, hybrid=None):
	"""Decide whether an original transfer gold row must be settled by SNC.

	A batch received under a "Customer Repair" voucher is never settled by SNC,
	regardless of order type or batch ownership (business rule): repair gold is
	returned as-is, so no owner gold is owed against it.

	An Outwork / Hybrid order's listed finding (``hybrid`` is ``_hybrid_finding_context``) is
	judged by its Ref Customer, not the batch customer -- every KGGK batch belongs to GJCU0009:

	* received for ANOTHER Ref Customer -> settled (``needs_ref_swap``): that end customer's
	  finding goes back to store and the order's own Ref Customer's comes in;
	* the order's own Ref Customer's, or untagged while that fallback is on -> kept
	  (``is_own_hybrid_finding``).

	Subcontracting order: settle whenever the borrowed gold is not the order
	customer's own gold (covers other-customer gold and regular/company gold).
	Regular order: settle only when a customer's gold was borrowed.
	"""
	if row.get("batch_voucher_type") == "Customer Repair":
		return False
	if needs_ref_swap(hybrid, row):
		return True
	if is_own_hybrid_finding(hybrid, row):
		return False
	batch_customer = row.get("batch_customer")
	if pmo_is_customer_gold:
		return batch_customer != mwo.customer
	return bool(batch_customer)


def validate_snc_before_submit(doc, method=None):
	"""Block submit of the finished-goods (for_fg) MWO while any working MWO of the
	same PMO still needs its 'Create SNC' gold settlement done.

	The FG MWO carries no borrowed gold of its own -- the settlement (and the Create
	SNC button) live on the working sibling MWOs. So this fires once, at the FG MWO
	submit, and verifies the siblings, mirroring the per-PMO repack guard.
	"""
	if not cint(getattr(doc, "for_fg", 0)) or not doc.manufacturing_order:
		return

	siblings = frappe.get_all(
		"Manufacturing Work Order",
		filters={
			"manufacturing_order": doc.manufacturing_order,
			"docstatus": 1,
			"for_fg": 0,
			"has_split_mwo": 0,
			"snc_done": 0,
			"name": ["!=", doc.name],
		},
		fields=["name", "snc_requirement", "snc_done"],
	)

	pending = []
	visibility_cache = {}
	for mwo in siblings:
		if cint(mwo.snc_done):
			continue

		# Prefer the stamped field; fall back to live computation for MWOs created
		# before this field started being populated.
		if mwo.snc_requirement:
			needs = mwo.snc_requirement == "Need"
		else:
			needs = visibility_cache.get(mwo.name)
			if needs is None:
				needs = validate_button_visibility(mwo.name)
				visibility_cache[mwo.name] = needs

		if needs:
			pending.append(mwo.name)

	if pending:
		mwo_list = "<br>".join("- <b>{0}</b>".format(name) for name in pending)
		frappe.throw(
			_(
				"Gold Settlement Pending. Please click 'Create SNC' on the following "
				"Manufacturing Work Order(s) before submitting:<br>{0}"
			).format(mwo_list)
		)


def stamp_snc_requirement(doc, method=None):
	"""Stamp a working MWO's ``snc_requirement`` (Need / Not Need) whenever a
	``Material Transfer (WORK ORDER)`` feeding it is submitted, using the live
	held-gold position (the same source ``create_snc`` settles). Skips SNC's own
	settlement transfers.

	A single MWO can be fed by several transfers from different customers, so the
	requirement is recomputed from what the operation holds *now*, not from the
	earliest transfer. When fresh borrowed gold arrives after a prior settlement,
	this also resets ``snc_done`` so the MWO re-enters the Create SNC flow.
	"""
	if doc.stock_entry_type != "Material Transfer (WORK ORDER)" or not doc.get(
		"manufacturing_work_order"
	):
		return
	if (doc.get("custom_request_id") or "").startswith("SNC-"):
		return

	needs = _mwo_needs_settlement(doc.manufacturing_work_order)
	values = {"snc_requirement": "Need" if needs else "Not Need"}
	if needs:
		# A previously completed settlement no longer covers this new borrow.
		values["snc_done"] = 0
	frappe.db.set_value(
		"Manufacturing Work Order", doc.manufacturing_work_order, values
	)


@frappe.whitelist()
def create_snc(mwo):
	mwo = _get_mwo(mwo)
	_throw_if_already_settled(mwo.name, cint(getattr(mwo, "snc_done", 0)))
	if not validate_button_visibility(mwo.name):
		frappe.throw(
			_("Create SNC is not available for this Manufacturing Work Order.")
		)
	_throw_unless_all_in_last_department(mwo)

	original_transfer = _get_original_material_transfer(mwo.name)
	pmo_is_customer_gold = _is_customer_gold(mwo)
	# The order owner whose gold is brought in to replace the borrowed gold.
	# Subcontracting order -> the order customer; regular order -> Regular Stock.
	owner_customer = mwo.customer if pmo_is_customer_gold else None

	# Settle the gold the operation ACTUALLY holds now (the same live source the
	# Make Receive uses -- loss-adjusted, per current batch), so the replacement
	# transfer mirrors the received rows row-for-row instead of copying the stale
	# earliest Material Transfer.
	receivable_rows = _get_receivable_gold_rows(mwo)
	hybrid = _hybrid_finding_context(mwo, receivable_rows, pmo_is_customer_gold)
	settle_rows = [
		row
		for row in receivable_rows
		if _row_needs_settlement(mwo, row, pmo_is_customer_gold, hybrid)
	]
	if not settle_rows:
		frappe.throw(_("No borrowed metal or finding rows to settle found."))

	created = {"make_receive": None, "conversions": [], "transfers": []}
	# Store/department Raw Material warehouses only: a karigar's or subcontractor's RM
	# warehouse can hold small residues of the same batch, and settling out of it would
	# post against that person's stock.
	source_warehouses = _get_snc_source_warehouses(mwo.company)

	# Pass 1 -- find every row's owner stock BEFORE anything is submitted. The finders
	# take no DB hold, so every hit is reserved in one allocation map for the whole
	# settlement; without it two rows can be handed the same batch and over-draw it.
	# Nothing is minted yet, so no finder can re-discover a conversion's output either.
	# ``allow_split``: when no single batch covers a row, the owner's metal may come from
	# several batches of one warehouse (e.g. 12 g + 1.777 g for 13.777 g) instead of failing.
	allocated = {}
	plan = []
	# Rows the store cannot settle but another work order can: it holds the owner's gold as
	# borrowed stock (an Outright order that ran on this customer's gold). They are settled
	# after the Make Receive by a swap with that order (_swap_with_lender).
	deferred = []
	lender_claims = {}
	lender_cache = {}
	# Rows swapped by Ref Customer take their replacement from the order's own Ref Customer's
	# batches, in that customer's lane even on a Hybrid order (whose owner is Regular Stock).
	row_owner = {}
	for row in settle_rows:
		if needs_ref_swap(hybrid, row):
			owner_batch = _find_ref_owner_batch(
				hybrid, row, mwo.company, source_warehouses, allocated
			)
			if not owner_batch:
				frappe.throw(
					_no_ref_owner_stock_message(hybrid, row, source_warehouses, mwo),
					title=_("Customer finding not available"),
				)
			row_owner[id(row)] = hybrid.customer
			plan.append((row, owner_batch, False))
			continue

		owner_batch = find_owner_batch(
			owner_customer,
			row["item_code"],
			row["qty"],
			company=mwo.company,
			warehouses=source_warehouses,
			allocated=allocated,
			allow_split=True,
		)
		if owner_batch:
			plan.append((row, owner_batch, False))
			continue

		# A finding is replaced only by the owner's SAME finding, moved by transfer: Create
		# SNC never repacks across item groups (metal -> finding or back).
		is_finding = _item_template(row["item_code"]) == FINDING_TEMPLATE
		if not is_finding:
			# Metal converts only from the owner's metal of another purity, same colour
			# (_get_gold_items_for_purity offers M-G- items only).
			source_batch = find_owner_rm_warehouse(
				owner_customer,
				row["item_code"],
				row["custom_pure_qty"],
				search_different_purity=True,
				company=mwo.company,
				warehouses=source_warehouses,
				allocated=allocated,
				allow_split=True,
			)
			if source_batch:
				plan.append((row, source_batch, True))
				continue

		takes = _claim_from_lenders(
			mwo,
			owner_customer,
			row,
			source_warehouses,
			allocated,
			lender_claims,
			lender_cache,
		)
		if takes:
			deferred.append((row, *takes))
			continue

		# Nothing is submitted yet, so the settlement stops here until the owner's stock is
		# inwarded into a store Raw Material warehouse.
		if is_finding:
			title = _("Customer finding not available")
		elif owner_customer:
			title = _("Customer metal not available")
		else:
			title = _("Regular metal not available")
		frappe.throw(
			_no_owner_stock_message(
				owner_customer, row, source_warehouses, company=mwo.company
			),
			title=title,
		)

	# Pass 2 -- ONE Make Receive that lands each borrowed row in a store warehouse (a
	# conversion row in the warehouse its settlement draws from, so the conversions below
	# find the received batch where they look for it). One receive, not one per warehouse: a
	# second receive in the same run would reference a Stock Reservation Entry the first had
	# already cancelled and recreated.
	#
	# Every row is received as ONE line out of the work-order warehouse, never one line per
	# warehouse: the work-order warehouse is normally fully reserved, and ERPNext checks a
	# second outward line of the same item against the balance it stored after the first
	# (rounded to the site's float precision), which can fall just under the other work
	# orders' reservations and refuse the receive. Where each row lands: _receive_warehouse
	# (back to the store warehouse it was issued from). Gold received back whose replacement
	# came from any OTHER store warehouse -- a customer's on an Outright order, Regular on an
	# Outwork one -- is then passed on by _create_rebalance_transfer, so each store gets back
	# exactly what it lent (Central RM 9.900 + Model Making RM 5.000 taken -> Central RM 9.900
	# + Model Making RM 5.000 back; Model Making RM 2.500 alone taken for gold issued from
	# Central RM -> Model Making RM 2.500 back).
	issue_warehouses = _issue_warehouses(
		mwo.name,
		[row for row, _source, convert in plan if not convert],
		source_warehouses,
	)
	receive_items = [
		_receive_item(row, source, convert, issue_warehouses)
		for row, source, convert in plan
	]
	if deferred:
		# The borrowed rows a lender settles land in one store warehouse, where the
		# lender's swap looks for them first.
		deferred_warehouse = (
			plan[0][1]["warehouse"]
			if plan
			else _deferred_receive_warehouse(mwo, source_warehouses)
		)
		receive_items += [
			dict(row, t_warehouse=deferred_warehouse)
			for row, _takes, _holds in deferred
		]
	# C-09a: every naming counter this settlement mints, before the Make Receive cancels its
	# reservations and locks its Bins (nothing is submitted before this point).
	_prelock_settlement_counters(mwo)
	created["make_receive"] = trigger_make_receive(
		mwo, receive_items[0]["t_warehouse"], receive_items=receive_items
	)
	created["rebalance"] = _create_rebalance_transfer(
		mwo, original_transfer, _rebalance_moves(plan, issue_warehouses)
	)
	if deferred:
		created["swaps"] = _settle_deferred_rows(
			mwo,
			owner_customer,
			deferred,
			deferred_warehouse,
			source_warehouses,
			allocated,
			plan,
		)

	transfer_rows = []
	for row, source, convert in plan:
		batch_no = source["batch_no"]
		if convert:
			conversion = create_repack_metal_conversion(
				mwo=mwo,
				original_transfer=original_transfer,
				source_batch=source,
				required_item_code=row["item_code"],
				required_pure_qty=row["custom_pure_qty"],
				required_qty=row["qty"],
				owner_customer=owner_customer,
			)
			created["conversions"].append(conversion["stock_entry"])
			# The owner conversion above is systematic only (no physical movement), so
			# mirror it on the borrowed usage batch in the SAME warehouse: convert it
			# back to the owner's source item, keeping each item physically balanced. When
			# the owner's metal came from several warehouses, the mirror puts the source
			# item back into each of them, in the qty taken there.
			usage_conversion = create_repack_metal_conversion(
				mwo=mwo,
				original_transfer=original_transfer,
				source_batch={
					"item_code": row["item_code"],
					"batch_no": row["batch_no"],
					"qty": row["qty"],
					"warehouse": source["warehouse"],
				},
				required_item_code=source["item_code"],
				required_pure_qty=row["custom_pure_qty"],
				required_qty=source["qty"],
				owner_customer=row.get("batch_customer"),
				target_parts=_warehouse_shares(source),
			)
			created["conversions"].append(usage_conversion["stock_entry"])
			batch_no = conversion["target_batch"]
		# Bring the owner's own metal back to the warehouse this row was received from. A
		# same-item source split over several batches moves one row per batch, each from
		# its own warehouse; a conversion always yields one target batch.
		parts = (
			_split_pure_qty(source["sources"], row["custom_pure_qty"])
			if not convert and source.get("sources")
			else [(batch_no, row["qty"], row["custom_pure_qty"], None)]
		)
		for part_batch, part_qty, part_pure_qty, part_warehouse in parts:
			transfer_rows.append(
				{
					"item_code": row["item_code"],
					"qty": part_qty,
					"custom_pure_qty": part_pure_qty,
					"batch_no": part_batch,
					"s_warehouse": part_warehouse or source["warehouse"],
					"t_warehouse": row["s_warehouse"],
					"owner_customer": row_owner.get(id(row), owner_customer),
				}
			)

	created["transfers"].append(
		create_material_transfer_work_order(
			mwo, original_transfer, transfer_rows, owner_customer
		)
	)

	frappe.db.set_value("Manufacturing Work Order", mwo.name, "snc_done", 1)
	return created


def _throw_if_already_settled(mwo_name, snc_done):
	"""Refuse a duplicate gold settlement (Create SNC) on an MWO already settled."""
	if snc_done:
		frappe.throw(
			_(
				"Gold Settlement is already done for Manufacturing Work Order {0}. "
				"Create SNC cannot be run twice."
			).format(frappe.bold(mwo_name)),
			title=_("Duplicate Settlement"),
		)


def _throw_unless_all_in_last_department(mwo):
	"""Create SNC runs only once every work order of the PMO has reached the last department
	(Tagging), checked before anything is created. Same rule and query as the serial-number
	work order's submit (``ManufacturingWorkOrder.validate_other_work_orders``); the clicked
	work order counts too. The serial-number (FG) work order is left out: it stays in the
	Serial Number department."""
	last_department, pending = _mwos_not_in_last_department(mwo)
	if pending:
		frappe.throw(
			_(
				"Create SNC needs every Manufacturing Work Order of {0} in {1}. "
				"Not there yet:<br>{2}"
			).format(
				frappe.bold(mwo.manufacturing_order),
				frappe.bold(last_department),
				"<br>".join(f"- <b>{name}</b>" for name in pending),
			),
			title=_("Work Orders Not in {0}").format(last_department),
		)


def _mwos_not_in_last_department(mwo):
	"""``(last department, MWOs of the PMO not in it)``: not cancelled, not split; the
	serial-number (FG) work order and refinery work orders are left out."""
	last_department = frappe.db.get_value(
		"Department Operation",
		{"is_last_operation": 1, "manufacturer": mwo.manufacturer},
		"department",
	)
	if not last_department:
		frappe.throw(_("Please set last operation first in Department Operation"))
	pending = frappe.get_all(
		"Manufacturing Work Order",
		filters=exclude_refinery_filter(
			{
				"manufacturing_order": mwo.manufacturing_order,
				"docstatus": ["!=", 2],
				"department": ["!=", last_department],
				"has_split_mwo": 0,
				# The serial-number work order stays in Serial Number, never in Tagging.
				"for_fg": 0,
			}
		),
		pluck="name",
		order_by="name asc",
	)
	return last_department, pending


def _prelock_settlement_counters(mwo):
	"""Take the naming counter of every Stock Entry type ``create_snc`` mints, before the
	Make Receive cancels its reservations and locks its Bins.

	The settlement mints the Make Receive, two Repack-Metal Conversions per converted row,
	one closing Material Transfer (WORK ORDER) and, when a replacement came from a store other
	than the one the gold was received into, the store-to-store Material Transfer(s). Today they all share ``MAT-STE-``,
	which the Make Receive takes first and the later ones re-enter. Once Stock Entry naming
	is sharded per type, each type has its own counter, and the conversion and transfer
	counters would be taken while the Make Receive's Bins are held. Pinning them all here,
	sorted, keeps the canonical order (naming counters, then Bins). Over-covers the
	conversions on a run that needs none, which only holds an idle counter a little longer.
	"""
	from jewellery_erpnext.jewellery_erpnext.lock_order import (
		preallocate_series_for_docs,
		series_stubs,
	)

	preallocate_series_for_docs(
		*series_stubs(
			mwo.company,
			"Material Receive (WORK ORDER)",
			"Repack-Metal Conversion",
			"Material Transfer (WORK ORDER)",
			# _create_rebalance_transfer's store-to-store entries
			"Material Transfer",
		)
	)
	# CM10: a second Create SNC on the same MWO that read it before the first one committed
	# waits on the counters above; re-read the flag with a row lock once they are held, so
	# it stops here instead of settling the same borrowed gold twice.
	_throw_if_already_settled(
		mwo.name,
		cint(
			frappe.db.get_value(
				"Manufacturing Work Order", mwo.name, "snc_done", for_update=True
			)
		),
	)


# ---- Lenders: another work order holding the owner's gold as borrowed stock ----------
#
# An Outwork order (customer C) ran on regular gold while an Outright order ran on C's gold,
# which now sits in the Outright order's WO warehouse. Both owe a settlement; between them it
# is a swap. Create SNC on the Outwork order takes C's gold back from the Outright order (a
# Make Receive of only C's rows there) and gives that order its own owner's gold instead --
# regular gold, first the very batch the Outwork order just returned -- by a Material
# Transfer (WORK ORDER). Only the SAME item is taken this way: a conversion's mirror leg must
# run where its owner leg runs, which a lender's stock cannot promise.


def _deferred_receive_warehouse(mwo, warehouses):
	"""Store warehouse the borrowed rows settled by a lender are received into: the Raw
	Material warehouse of the operation's department when SNC may draw from it, else the
	first SNC source warehouse."""
	department = frappe.db.get_value(
		"Manufacturing Operation", mwo.manufacturing_operation, "department"
	)
	if department:
		department_rm = frappe.db.get_value(
			"Warehouse",
			{"warehouse_type": "Raw Material", "department": department, "disabled": 0},
			"name",
		)
		if department_rm in warehouses:
			return department_rm
	if not warehouses:
		frappe.throw(_("No store Raw Material warehouse found for Create SNC."))
	return warehouses[0]


def _active_sre_holders(batch_nos, item_code):
	"""``[{mwo, warehouse, batch_no, qty}]`` -- the work orders whose active Stock
	Reservation Entries still hold ``batch_nos`` of ``item_code``: the gold their operations
	hold in WO warehouses (what ``get_make_receive_entry_rows`` reads)."""
	holders = []
	for start in range(0, len(batch_nos or []), 500):
		chunk = batch_nos[start : start + 500]
		placeholders = ", ".join(["%s"] * len(chunk))
		holders += frappe.db.sql(
			f"""
			select sre.manufacturing_work_order as mwo, sre.warehouse, sbe.batch_no,
				sum(sbe.qty - ifnull(sbe.delivered_qty, 0)) as qty
			from `tabStock Reservation Entry` sre
			join `tabSerial and Batch Entry` sbe
				on sbe.parent = sre.name and sbe.parenttype = 'Stock Reservation Entry'
			where sre.docstatus = 1
				and sre.status not in ('Cancelled', 'Delivered')
				and sre.item_code = %s
				and sbe.batch_no in ({placeholders})
			group by sre.manufacturing_work_order, sre.warehouse, sbe.batch_no
			having qty > 0
			""",
			(item_code, *chunk),
			as_dict=True,
		)
	return holders


def _owner_lenders(mwo, owner_customer, item_code, cache=None):
	"""Work orders other than ``mwo`` that hold ``owner_customer``'s ``item_code`` as
	BORROWED gold, oldest first: ``[{"mwo": doc, "rows": [receivable rows]}]``.

	A row is lendable when it is the owner's batch of exactly this item and the holding work
	order must itself settle it (``_row_needs_settlement``) -- an Outright order, or another
	customer's Outwork order. The customer's gold in the customer's own order is in use, not
	borrowed, so it is never taken. Already-settled work orders are skipped.
	"""
	if not owner_customer:
		# Regular gold is not looked for in work orders: every Outwork order that ran on
		# regular gold would be a candidate.
		return []
	key = (owner_customer, item_code)
	if cache is not None and key in cache:
		return cache[key]

	batches = _owner_batch_names(owner_customer, item_code)
	batch_set = set(batches)
	names = {
		holder.mwo
		for holder in _active_sre_holders(batches, item_code)
		if holder.mwo and holder.mwo != mwo.name
	}
	lenders = []
	if names:
		candidates = frappe.get_all(
			"Manufacturing Work Order",
			filters={"name": ["in", sorted(names)], "docstatus": 1, "snc_done": 0},
			pluck="name",
			order_by="creation asc",
		)
		for name in candidates:
			lender = _get_mwo(name)
			if not lender.manufacturing_operation:
				continue
			# A Finished operation refuses a Make Receive (create_mr_wo_stock_entry), which
			# would only fail after this order's own receive.
			if (
				frappe.db.get_value(
					"Manufacturing Operation", lender.manufacturing_operation, "status"
				)
				== "Finished"
			):
				continue
			rows = _get_receivable_gold_rows(lender)
			is_customer_gold = _is_customer_gold(lender, for_settlement=False)
			hybrid = _hybrid_finding_context(lender, rows, is_customer_gold)
			lendable = [
				row
				for row in rows
				if row["item_code"] == item_code
				and row.get("batch_customer") == owner_customer
				and row.get("batch_no") in batch_set
				and _row_needs_settlement(lender, row, is_customer_gold, hybrid)
				# Another Ref Customer's finding is settled by Ref Customer on its own order;
				# lending it out as plain customer stock would hand it to a third order.
				and not needs_ref_swap(hybrid, row)
			]
			if lendable:
				lenders.append({"mwo": lender, "rows": lendable})
	if cache is not None:
		cache[key] = lenders
	return lenders


def _claim_from_lenders(
	mwo, owner_customer, row, warehouses, allocated, lender_claims, lender_cache=None
):
	"""Plan ``row`` against lenders when the store holds too little of the owner's SAME item.

	Every batch the owner has free in the store counts first -- free as the finders count
	it: the consumable balance, capped by ``get_batch_qty`` (which nets Stock Reservation
	Entries), less what ``allocated`` already claims. Lenders cover only the rest, oldest work
	order first.

	Returns ``(takes, holds)`` or ``None`` when the store and the lenders together fall short:
	``takes`` = ``[(lender_doc, lender_row, qty, key)]``, recorded in ``lender_claims`` so two
	rows never take the same lent qty; ``holds`` = ``[((batch_no, warehouse), qty)]``, the
	store share, added to ``allocated`` so no later row of the run takes it before
	``_settle_deferred_rows`` releases it for this row. Books nothing.
	"""
	if not owner_customer:
		return None
	item_code = row["item_code"]
	need = flt(row["qty"], 3)
	batches = _owner_batch_names(owner_customer, item_code)
	store = (
		_consumable_batch_qty_map(batches, item_code, warehouses)
		if batches and warehouses
		else {}
	)
	free_by_key = {}
	for key, qty in store.items():
		taken = flt((allocated or {}).get(key, 0), 3)
		if flt(qty, 3) - taken <= 0:
			continue
		reservable = flt(
			get_batch_qty(batch_no=key[0], warehouse=key[1], item_code=item_code), 3
		)
		free = flt(min(flt(qty, 3), reservable) - taken, 3)
		if free > 0:
			free_by_key[key] = free
	store_free = flt(sum(free_by_key.values()), 3)
	short = flt(need - store_free, 3)
	if short <= 0:
		# The store holds enough, yet the finders refused it (reserved, or claimed by an
		# earlier row): a lender would not change that.
		return None

	takes = []
	for lender in _owner_lenders(mwo, owner_customer, item_code, lender_cache):
		for lender_row in lender["rows"]:
			key = (
				lender["mwo"].name,
				lender_row.get("stock_reservation_entry_detail")
				or lender_row.get("stock_reservation_entry"),
				lender_row.get("batch_no"),
			)
			free = flt(flt(lender_row["qty"], 3) - flt(lender_claims.get(key, 0), 3), 3)
			if free <= 0:
				continue
			take = flt(min(free, short), 3)
			takes.append((lender["mwo"], lender_row, take, key))
			short = flt(short - take, 3)
			if short <= 0:
				break
		if short <= 0:
			break
	if short > 0:
		return None
	for _lender, _lender_row, take, key in takes:
		lender_claims[key] = flt(lender_claims.get(key, 0) + take, 3)
	# The whole store share goes to this row (lenders cover only what it lacks): hold it.
	holds = list(free_by_key.items())
	if allocated is not None:
		for key, qty in holds:
			allocated[key] = flt(allocated.get(key, 0) + qty, 3)
	return takes, holds


def _settle_deferred_rows(
	mwo, owner_customer, deferred, warehouse, source_warehouses, allocated, plan
):
	"""Swap with every lender the deferred rows claimed, then find those rows' owner stock --
	now in the store -- and add them to ``plan`` as plain transfers. Returns
	``[{"lender", "make_receive", "transfer"}]``."""
	by_lender = {}
	for row, takes, _holds in deferred:
		for lender, lender_row, take, key in takes:
			entry = by_lender.setdefault(lender.name, {"mwo": lender, "takes": []})
			entry["takes"].append((lender_row, take, key, row))

	swaps = []
	replacement_allocated = {}
	for entry in by_lender.values():
		swaps.append(
			_swap_with_lender(
				entry["mwo"],
				entry["takes"],
				warehouse,
				source_warehouses,
				replacement_allocated,
				owner_customer,
			)
		)

	for row, _takes, holds in deferred:
		# Release this row's store share just before its own lookup: every batch it counted
		# on (the store share plus the lent gold now in the store) is then free for it alone,
		# while the other deferred rows' shares stay held until their turn.
		for key, qty in holds:
			allocated[key] = flt(flt(allocated.get(key, 0)) - qty, 3)
		found = find_owner_batch(
			owner_customer,
			row["item_code"],
			row["qty"],
			company=mwo.company,
			warehouses=source_warehouses,
			allocated=allocated,
			allow_split=True,
		)
		if not found:
			frappe.throw(
				_no_owner_stock_message(
					owner_customer, row, source_warehouses, company=mwo.company
				),
				title=_("Customer finding not available")
				if _item_template(row["item_code"]) == FINDING_TEMPLATE
				else _("Customer metal not available"),
			)
		plan.append((row, found, False))
	return swaps


def _swap_with_lender(
	lender, takes, warehouse, source_warehouses, replacement_allocated, owner_customer
):
	"""Take the claimed rows of ``owner_customer``'s gold out of ``lender`` into
	``warehouse`` (a Make Receive of only those rows), and give ``lender`` its own owner's
	gold of the same item and qty back into the WO warehouse each row came from (a Material
	Transfer (WORK ORDER)). For an Outright lender that is regular gold, first the borrowed
	regular batches the caller just received into ``warehouse``.

	The lender is marked settled when nothing else is left to settle on it; otherwise it
	keeps "Need" for its own Create SNC. A failure is re-thrown naming the lender, and the
	whole request rolls back.
	"""
	lender_owner = (
		lender.customer if _is_customer_gold(lender, for_settlement=False) else None
	)

	merged = {}
	preferred = {}
	for lender_row, take, key, row in takes:
		merged.setdefault(key, [lender_row, 0.0])
		merged[key][1] = flt(merged[key][1] + take, 3)
		# The caller's own borrowed batch of the lender's owner: the gold this swap returns.
		if row.get("batch_customer") == lender_owner and row.get("batch_no"):
			preferred.setdefault(row["item_code"], []).append(row["batch_no"])

	receive_items = [
		dict(
			lender_row,
			qty=qty,
			custom_pure_qty=flt(
				qty * _get_item_purity(lender_row["item_code"]) / 100, 3
			),
			t_warehouse=warehouse,
		)
		for lender_row, qty in merged.values()
	]
	try:
		receive = trigger_make_receive(lender, warehouse, receive_items=receive_items)
		transfer_rows = []
		for item in receive_items:
			replacement = None
			if preferred.get(item["item_code"]):
				replacement = find_owner_rm_warehouse(
					lender_owner,
					item["item_code"],
					item["qty"],
					warehouses=[warehouse],
					allocated=replacement_allocated,
					batch_nos=preferred[item["item_code"]],
					allow_split=True,
				)
			if not replacement:
				replacement = find_owner_rm_warehouse(
					lender_owner,
					item["item_code"],
					item["qty"],
					warehouses=source_warehouses,
					allocated=replacement_allocated,
					allow_split=True,
				)
			if not replacement:
				frappe.throw(
					_no_owner_stock_message(lender_owner, item, source_warehouses)
				)
			parts = (
				_split_pure_qty(replacement["sources"], item["custom_pure_qty"])
				if replacement.get("sources")
				else [
					(
						replacement["batch_no"],
						item["qty"],
						item["custom_pure_qty"],
						None,
					)
				]
			)
			for part_batch, part_qty, part_pure_qty, part_warehouse in parts:
				transfer_rows.append(
					{
						"item_code": item["item_code"],
						"qty": part_qty,
						"custom_pure_qty": part_pure_qty,
						"batch_no": part_batch,
						"s_warehouse": part_warehouse or replacement["warehouse"],
						"t_warehouse": item["s_warehouse"],
					}
				)
		transfer = create_material_transfer_work_order(
			lender,
			_get_original_material_transfer(lender.name),
			transfer_rows,
			lender_owner,
		)
	except frappe.ValidationError as e:
		_drop_last_message()
		frappe.throw(
			_(
				"{0}'s gold for this order is held by {1}, which ran on it. Giving {1} its "
				"own gold back failed: {2}"
			).format(_owner_label(owner_customer), frappe.bold(lender.name), str(e)),
			title=_("Could not take the gold back from {0}").format(lender.name),
		)

	if not _mwo_needs_settlement(lender):
		frappe.db.set_value(
			"Manufacturing Work Order",
			lender.name,
			{"snc_requirement": "Not Need", "snc_done": 1},
		)
	return {
		"lender": lender.name,
		"make_receive": (receive or {}).get("docname")
		if isinstance(receive, dict)
		else receive,
		"transfer": transfer,
	}


def _drop_last_message():
	"""Drop the message a caught ``frappe.throw`` queued, so only the re-thrown one shows."""
	if getattr(frappe.local, "message_log", None):
		frappe.local.message_log.pop()


def _owner_label(owner_customer):
	return "Customer {0}".format(owner_customer) if owner_customer else "Regular Stock"


def _owner_store_holdings(owner_customer, item_code, warehouses):
	"""``{warehouse: qty}`` the owner holds of ``item_code`` in ``warehouses`` (consumable
	balance; warehouses holding nothing left out; largest first), for the no-stock message.
	Reservations are not netted: it says what is there, not what is free."""
	if not warehouses:
		return {}
	batches = _owner_batch_names(owner_customer, item_code)
	if not batches:
		return {}
	totals = {}
	for (_batch_no, warehouse), qty in _consumable_batch_qty_map(
		batches, item_code, warehouses
	).items():
		totals[warehouse] = flt(totals.get(warehouse, 0) + flt(qty), 3)
	held = [(warehouse, qty) for warehouse, qty in totals.items() if qty > 0]
	held.sort(key=lambda holding: -holding[1])
	return dict(held)


def _other_purity_store_holdings(owner_customer, item_code, warehouses):
	"""``[(item, purity, {warehouse: qty})]`` -- the owner's metal of the same colour and
	another purity in ``warehouses``: what a conversion could draw from."""
	required_label = _get_purity_label(item_code)
	found = []
	for purity_label in PURITY_PRIORITY:
		if purity_label == required_label:
			continue
		for candidate in _get_gold_items_for_purity(purity_label, item_code):
			holdings = _owner_store_holdings(owner_customer, candidate, warehouses)
			if holdings:
				found.append((candidate, _get_item_purity(candidate), holdings))
	return found


def _format_holdings(holdings, unit=""):
	return ", ".join(
		"{0}: {1}{2}".format(warehouse, fmt3(qty), unit)
		for warehouse, qty in holdings.items()
	)


def _other_purity_notes(owner_customer, row, warehouses):
	"""Message sentences on the owner's other-purity metal: each holding with what it is worth
	in the required item. Returns ``(notes, covered)``, ``covered`` when the holdings of one
	item add up to enough -- a conversion draws from every warehouse, so then something else
	(a reservation) blocked it."""
	required_purity = _get_item_purity(row["item_code"])
	if not required_purity:
		return [], False
	need = flt(row["qty"], 3)
	lines, covered = [], False
	for candidate, purity, holdings in _other_purity_store_holdings(
		owner_customer, row["item_code"], warehouses
	):
		if not purity:
			continue
		ratio = flt(purity) / flt(required_purity)
		for warehouse, qty in holdings.items():
			lines.append(
				_("{0} g of {1} in {2} (= {3} g of {4})").format(
					fmt3(qty),
					frappe.bold(candidate),
					warehouse,
					fmt3(flt(qty * ratio, 3)),
					row["item_code"],
				)
			)
		if flt(sum(holdings.values()) * ratio, 3) >= need:
			covered = True

	notes = []
	if lines:
		notes.append(
			_("Other purities of {0} in store Raw Material warehouses: {1}.").format(
				_owner_label(owner_customer), "; ".join(lines)
			)
		)
	return notes, covered


def _batch_balances_everywhere(batch_nos, item_code, company):
	"""``{(batch_no, warehouse): qty}`` over EVERY warehouse of ``company`` (WO, karigar,
	subcontractor, store) -- the same consumable balance as ``_consumable_batch_qty_map``."""
	result = {}
	now_dt = now_datetime()
	for start in range(0, len(batch_nos or []), 500):
		chunk = batch_nos[start : start + 500]
		placeholders = ", ".join(["%s"] * len(chunk))
		rows = frappe.db.sql(
			f"""
			select sbe.batch_no, sbe.warehouse, coalesce(sum(sbe.qty), 0) as qty
			from `tabSerial and Batch Entry` sbe
			join `tabWarehouse` wh on wh.name = sbe.warehouse
			where sbe.batch_no in ({placeholders}) and sbe.item_code = %s
				and wh.company = %s and sbe.docstatus = 1
				and sbe.type_of_transaction in ('Inward', 'Outward')
				and sbe.posting_datetime <= %s
			group by sbe.batch_no, sbe.warehouse
			""",
			(*chunk, item_code, company, now_dt),
			as_dict=True,
		)
		for row in rows:
			result[(row.batch_no, row.warehouse)] = flt(row.qty, 3)
	return result


def _owner_holdings_elsewhere(owner_customer, item_codes, store_warehouses, company):
	"""``[(item_code, warehouse, qty, [work orders])]`` -- the owner's stock of ``item_codes``
	outside the store Raw Material warehouses, with the work orders whose reservations hold
	it there (WO warehouses)."""
	store = set(store_warehouses or [])
	found = []
	for item_code in item_codes:
		batches = _owner_batch_names(owner_customer, item_code)
		if not batches:
			continue
		totals = {}
		for (_batch_no, warehouse), qty in _batch_balances_everywhere(
			batches, item_code, company
		).items():
			if warehouse not in store:
				totals[warehouse] = flt(totals.get(warehouse, 0) + qty, 3)
		held = {warehouse: qty for warehouse, qty in totals.items() if qty > 0}
		if not held:
			continue
		holders = {}
		for holder in _active_sre_holders(batches, item_code):
			if holder.warehouse in held and holder.mwo:
				holders.setdefault(holder.warehouse, set()).add(holder.mwo)
		for warehouse, qty in sorted(held.items(), key=lambda h: -h[1]):
			found.append(
				(item_code, warehouse, qty, sorted(holders.get(warehouse, ())))
			)
	return found


def _elsewhere_notes(owner_customer, row, warehouses, company, is_finding):
	"""Message sentences on the owner's same item (and, for metal, same-colour other
	purities) in every other warehouse of the company -- WO/WIP, karigar, subcontractor --
	with the work order holding it."""
	item_codes = [row["item_code"]]
	if not is_finding:
		required_label = _get_purity_label(row["item_code"])
		for purity_label in PURITY_PRIORITY:
			if purity_label != required_label:
				item_codes += _get_gold_items_for_purity(purity_label, row["item_code"])
	unit = "" if is_finding else " g"
	lines, held_by_orders = [], False
	for item_code, warehouse, qty, orders in _owner_holdings_elsewhere(
		owner_customer, item_codes, warehouses, company
	):
		line = "{0}: {1}{2}".format(warehouse, fmt3(qty), unit)
		if item_code != row["item_code"]:
			line += " " + _("of {0}").format(frappe.bold(item_code))
		if orders:
			held_by_orders = True
			# One batch can sit under many work orders' reservations: name a few.
			names = ", ".join(orders[:3])
			if len(orders) > 3:
				names += " " + _("and {0} more").format(len(orders) - 3)
			line += " " + _("(held by {0})").format(names)
		lines.append(line)
	if not lines:
		return [
			_("{0} holds no {1} in any other warehouse either.").format(
				_owner_label(owner_customer), frappe.bold(row["item_code"])
			)
		]
	notes = [
		_("Elsewhere, outside the store Raw Material warehouses: {0}.").format(
			"; ".join(lines)
		)
	]
	if held_by_orders:
		notes.append(
			_(
				"Gold in another work order is taken back only when that order ran on it as "
				"borrowed gold, it is the same item, and its own gold can be given back to it; "
				"otherwise receive it from that work order first."
			)
		)
	return notes


def _no_owner_stock_message(owner_customer, row, warehouses=None, company=None):
	"""Why Create SNC cannot settle ``row``: what it needs, what the owner holds in each store
	Raw Material warehouse (and, for metal, of other purities), and -- given ``company``, for a
	customer -- in every other warehouse, with the work order holding it; and what to do.
	``warehouses`` are SNC's source warehouses; without them no stock is looked up."""
	owner = _owner_label(owner_customer)
	item = frappe.bold(row["item_code"])
	need = flt(row["qty"], 3)
	is_finding = _item_template(row["item_code"]) == FINDING_TEMPLATE
	unit = "" if is_finding else " g"

	available, notes, reserved = "", [], False
	if warehouses is not None:
		holdings = _owner_store_holdings(owner_customer, row["item_code"], warehouses)
		total = flt(sum(holdings.values()), 3)
		label = (
			_("available")
			if is_finding
			else _("available in store Raw Material warehouses")
		)
		available = " ({0}: {1}{2}".format(label, fmt3(total), unit)
		if holdings:
			available += "; " + _format_holdings(holdings, unit)
		available += ")"
		# The same item is drawn from as many warehouses as it takes, so enough of it on
		# hand that still did not settle is reserved, or claimed by another row of this run.
		reserved = total >= need
		if not is_finding:
			purity_notes, covered = _other_purity_notes(owner_customer, row, warehouses)
			notes.extend(purity_notes)
			reserved = reserved or covered
	if reserved:
		notes.append(
			_(
				"Part of it is held by a Stock Reservation Entry or by another row of this "
				"settlement."
			)
		)
	if warehouses is not None and company and owner_customer:
		notes.extend(
			_elsewhere_notes(owner_customer, row, warehouses, company, is_finding)
		)

	if is_finding:
		message = _(
			"{0} has no {1} free in a store Raw Material warehouse to settle {2}"
		).format(owner, item, fmt3(need))
		rule = _(
			"A finding is replaced only by the same finding of {0}; Create SNC does not "
			"repack metal into a finding. Inward the finding into a store Raw Material "
			"warehouse, then click Create SNC again."
		).format(owner)
	else:
		message = _("No available stock for {0} to settle {1} g of {2}").format(
			owner, fmt3(need), item
		)
		rule = _(
			"Metal is replaced by the metal of {0} of the same colour (another purity is "
			"converted within metal); findings are never repacked into metal. Inward the "
			"metal into a store Raw Material warehouse, then click Create SNC again."
		).format(owner)
	return " ".join([message + available + "."] + notes + [rule])


def _receive_item(row, source, convert, issue_warehouses=None):
	"""The Make Receive item for one settled row: ONE line, into
	:func:`_receive_warehouse`."""
	return dict(
		row, t_warehouse=_receive_warehouse(row, source, convert, issue_warehouses)
	)


def _receive_warehouse(row, source, convert, issue_warehouses=None):
	"""The store warehouse one settled row is received back into.

	- A conversion row: its source warehouse, as always (its mirror leg consumes the borrowed
	  batch there and puts the owner's item back into each warehouse itself).
	- A same-item row (Regular or customer gold): the store warehouse it was issued to the
	  work order from (:func:`_issue_warehouses`), so it goes back where it came from; the
	  replacement's first warehouse, as before, when no issue from a store warehouse is
	  found (e.g. the gold reached the order through a karigar's warehouse).
	"""
	if convert:
		return source["warehouse"]
	issued_from = (issue_warehouses or {}).get(_issue_key(row))
	return issued_from or source["warehouse"]


def _issue_key(row):
	return (row.get("item_code"), row.get("batch_no"))


def _issue_warehouses(mwo_name, rows, warehouses):
	"""``{(item_code, batch_no): warehouse}``: the store warehouse each row's batch was FIRST
	issued to the work order from, by a submitted 'Material Transfer (WORK ORDER)' whose
	source is one of ``warehouses``. Rows with no such issue are left out (the caller then
	keeps the old landing). The batch is read off the row or its Serial and Batch Bundle."""
	keys = {_issue_key(row) for row in rows if row.get("batch_no")}
	if not keys or not warehouses:
		return {}
	issues = frappe.db.sql(
		"""
		select sed.item_code, sed.batch_no, sbe.batch_no as bundle_batch_no,
			sed.s_warehouse
		from `tabStock Entry Detail` sed
		inner join `tabStock Entry` se on se.name = sed.parent
		left join `tabSerial and Batch Entry` sbe
			on sbe.parent = sed.serial_and_batch_bundle
		where se.docstatus = 1
			and se.stock_entry_type = 'Material Transfer (WORK ORDER)'
			and se.manufacturing_work_order = %(mwo)s
			and sed.item_code in %(items)s
			and sed.s_warehouse in %(warehouses)s
		order by se.posting_date, se.posting_time, se.creation, sed.idx
		""",
		{
			"mwo": mwo_name,
			"items": tuple(sorted({key[0] for key in keys})),
			"warehouses": tuple(warehouses),
		},
		as_dict=True,
	)
	found = {}
	for issue in issues:
		for batch_no in (issue.batch_no, issue.bundle_batch_no):
			key = (issue.item_code, batch_no)
			if batch_no and key in keys:
				found.setdefault(key, issue.s_warehouse)
	return found


def _rebalance_moves(plan, issue_warehouses=None):
	"""Store-to-store moves that return the gold received back to each store its replacement
	came from, in exactly the qty that store gave up.

	A borrowed row whose replacement was drawn from several store warehouses is received whole
	into one of them (:func:`_receive_warehouse`); each OTHER warehouse then gets the received
	batch in the qty it lent, so its stock in the system matches what is physically there.
	Whoever owns the gold coming back:

	* Outright: a customer's 14.900 received into Central RM -> 5.000 of it on to Model Making
	  RM, which lent 5.000 of Regular gold;
	* Outwork: 6.580 of Regular received into Central RM -> 2.935 on to Model Making RM and
	  0.847 on to Waxing RM, which lent the customer's gold (MWO-KGJPL-BR00196).

	A replacement drawn from ONE store warehouse counts as a single share of the whole qty:
	when the row was received into its issue warehouse and that is not the store that lent,
	all of it goes on to the lender (MWO-KGJPL-PE04081-001-2-91.75-Y-01: GJCU0009's 2.500
	issued from Central RM, replaced by Regular gold from Model Making RM alone, received back
	into Central RM -> 2.500 of the customer's batch on to Model Making RM). Without this move
	Central RM read 2.500 high and Model Making RM 2.500 low, though nothing moved physically.

	Nothing moves for a conversion row (its mirror leg already gives each warehouse back its
	share) or a row received into the one store that lent."""
	moves = []
	for row, source, convert in plan:
		if convert:
			continue
		total_qty = flt(row["qty"], 3)
		shares = _warehouse_shares(source) or [(source["warehouse"], total_qty)]
		landing = _receive_warehouse(row, source, convert, issue_warehouses)
		customer = row.get("batch_customer") or None
		inventory_type = row.get("inventory_type") or (
			"Customer Goods" if customer else "Regular Stock"
		)
		for warehouse, qty in _scale_shares(shares, total_qty):
			if warehouse == landing or qty <= 0:
				continue
			moves.append(
				{
					"item_code": row["item_code"],
					"batch_no": row["batch_no"],
					"qty": qty,
					"custom_pure_qty": flt(
						flt(row.get("custom_pure_qty")) * qty / total_qty, 3
					)
					if total_qty
					else 0.0,
					"s_warehouse": landing,
					"t_warehouse": warehouse,
					"inventory_type": inventory_type,
					"customer": customer,
				}
			)
	return moves


def _create_rebalance_transfer(mwo, original_transfer, moves):
	"""Submit the store-to-store 'Material Transfer' for ``moves``, linked to the work order:
	ONE per owner (a customer's gold and Regular gold never share a header, which carries the
	owner). Returns the entry name, several joined by ", ", or ``None`` when there are none.

	Store Raw Material warehouses carry no work-order reservation, so unlike a second Make
	Receive line out of the work-order warehouse this cannot trip the reserved-stock check. The
	header ``manufacturing_work_order`` links it to the order (it shows among the order's Stock
	Entries); no operation is stamped, as the gold never re-enters the operation, and a plain
	'Material Transfer' is not a type MOP Settings reserves stock for."""
	if not moves:
		return None
	by_owner = {}
	for move in moves:
		by_owner.setdefault((move["inventory_type"], move["customer"]), []).append(move)
	names = [
		_submit_rebalance_transfer(mwo, original_transfer, owner_moves)
		for owner_moves in by_owner.values()
	]
	return ", ".join(names)


def _submit_rebalance_transfer(mwo, original_transfer, moves):
	"""One store-to-store 'Material Transfer' for ``moves`` of a single owner."""
	se = frappe.new_doc("Stock Entry")
	se.update(
		{
			# The plain base type: add_to_transit = 0, a direct one-shot move. ``auto_created``
			# keeps CustomStockEntry.update_batches from re-picking the batch by FIFO.
			"stock_entry_type": "Material Transfer",
			"purpose": "Material Transfer",
			"add_to_transit": 0,
			"auto_created": 1,
			"manufacturing_work_order": mwo.name,
			"inventory_type": moves[0]["inventory_type"],
			"_customer": moves[0]["customer"],
			"company": mwo.company,
			"branch": original_transfer.branch,
			"from_warehouse": moves[0]["s_warehouse"]
			if len({move["s_warehouse"] for move in moves}) == 1
			else None,
			"to_warehouse": moves[0]["t_warehouse"]
			if len({move["t_warehouse"] for move in moves}) == 1
			else None,
			"remarks": _(
				"Create SNC of {0}: the gold received back returned to each store warehouse "
				"in the qty taken from there."
			).format(mwo.name),
		}
	)
	for move in moves:
		_append_item(se, dict(move))
	# Linked to the order, but not booked to its current operation (set_manufacturing_refs
	# would fill it from the work order's pointer).
	se.flags.skip_manufacturing_refs = True
	se.insert(ignore_permissions=True)
	_submit_consuming_stock_entry(se)
	return se.name


def _scale_shares(shares, total_qty):
	"""``shares`` (``[(warehouse, qty)]``) made to add up to ``total_qty`` exactly: the last
	share takes the rounding remainder. Same-item shares already add up to the row qty; this
	only guards the 3-decimal rounding."""
	total_qty = flt(total_qty, 3)
	parts = []
	left = total_qty
	for index, (warehouse, qty) in enumerate(shares):
		qty = left if index == len(shares) - 1 else min(flt(qty, 3), left)
		left = flt(left - qty, 3)
		parts.append((warehouse, flt(qty, 3)))
	return parts


def _warehouse_shares(source):
	"""``[(warehouse, qty)]`` the owner's source was consumed from, in source order, when its
	parts span SEVERAL warehouses; else ``None`` (the mirror leg's single output then goes to
	the source warehouse, as always). Each warehouse gets back exactly what it gave up."""
	shares = {}
	for part in source.get("sources") or []:
		warehouse = part.get("warehouse") or source["warehouse"]
		shares[warehouse] = flt(shares.get(warehouse, 0) + flt(part["qty"], 3), 3)
	return list(shares.items()) if len(shares) > 1 else None


def _split_pure_qty(sources, total_pure_qty):
	"""``[(batch_no, qty, pure_qty, warehouse)]`` for a split source, pure qty shared pro
	rata by weight. ``warehouse`` is the part's own (a split across warehouses), else None.

	The last part takes the remainder so the parts add up to ``total_pure_qty`` exactly.
	"""
	total_qty = flt(sum(flt(part["qty"], 3) for part in sources), 3)
	parts = []
	pure_left = flt(total_pure_qty, 3)
	for index, part in enumerate(sources):
		qty = flt(part["qty"], 3)
		if index == len(sources) - 1:
			pure = pure_left
		else:
			pure = flt(flt(total_pure_qty) * qty / total_qty, 3) if total_qty else 0.0
			pure_left = flt(pure_left - pure, 3)
		parts.append((part["batch_no"], qty, pure, part.get("warehouse")))
	return parts


def _find_ref_owner_batch(context, row, company, warehouses, allocated):
	"""The order's own Ref Customer's batch of ``row``'s finding to swap in, or ``None``.

	Searched like any owner stock (one batch, then several in one warehouse, then across
	warehouses), but only among ``context.customer``'s batches received for
	``context.ref_customer``. No lender is asked: another work order's stock is not this Ref
	Customer's to give.
	"""
	batch_nos = ref_owner_batch_names(
		context.customer, row["item_code"], context.ref_customer
	)
	if not batch_nos:
		return None
	return find_owner_rm_warehouse(
		context.customer,
		row["item_code"],
		row["qty"],
		company=company,
		warehouses=warehouses,
		allocated=allocated,
		batch_nos=batch_nos,
		allow_split=True,
	)


def _no_ref_owner_stock_message(context, row, warehouses, mwo):
	"""Why Create SNC cannot swap ``row`` by Ref Customer, and what to do."""
	ref_label = context.ref_customer or _("no Ref Customer")
	batch_nos = ref_owner_batch_names(
		context.customer, row["item_code"], context.ref_customer
	)
	available = 0.0
	if batch_nos and warehouses:
		available = flt(
			sum(
				_consumable_batch_qty_map(
					batch_nos, row["item_code"], warehouses
				).values()
			),
			3,
		)
	return _(
		"Create SNC cannot swap {0} on {1}: batch {2} was received for Ref Customer {3}, so it "
		"must be replaced by a batch received for the order's Ref Customer {4}. Needed {5}; "
		"available in store Raw Material warehouses {6}. Receive the finding with a "
		"<b>Customer Goods Received</b> entry that names Ref Customer {4}, then Create SNC "
		"again."
	).format(
		frappe.bold(row["item_code"]),
		frappe.bold(mwo.name),
		frappe.bold(row.get("batch_no") or "-"),
		frappe.bold(row.get("batch_ref_customer") or "-"),
		frappe.bold(ref_label),
		fmt3(row["qty"]),
		fmt3(available),
	)


def find_owner_batch(
	owner_customer,
	item_code,
	required_qty,
	company=None,
	warehouses=None,
	allocated=None,
	reserve=True,
	allow_split=False,
):
	return find_owner_rm_warehouse(
		owner_customer,
		item_code,
		required_qty,
		company=company,
		warehouses=warehouses,
		allocated=allocated,
		reserve=reserve,
		allow_split=allow_split,
	)


def find_owner_rm_warehouse(
	owner_customer,
	item_code,
	required_qty_or_pure_qty,
	search_different_purity=False,
	company=None,
	warehouses=None,
	allocated=None,
	reserve=True,
	batch_nos=None,
	allow_split=False,
):
	"""Locate a batch of ``owner_customer``'s metal big enough for the requirement.

	``warehouses`` narrows the search (defaults to every Raw Material warehouse in the
	company); ``allocated`` is a caller-owned ``{(batch_no, warehouse): qty}`` map that
	makes a multi-row run self-consistent -- see :func:`_find_available_owner_batch`.
	``reserve`` decides whether a hit is *recorded* in that map or merely read against.
	``batch_nos`` restricts the candidates to those batches (None = any of the owner's).

	``allow_split`` -- when no single batch covers the requirement, fall back to several
	batches of ONE warehouse (:func:`_find_owner_batches_in_one_warehouse`); the result then
	carries ``sources``. Only a caller that consumes every ``sources`` row may pass it: the
	default keeps the one-batch contract, where ``batch_no`` alone supplies the full ``qty``.
	Every single-batch candidate is tried before any split, so a lookup that succeeds today
	returns exactly what it did.

	Last, a split may span several warehouses (:func:`_find_owner_batches_across_warehouses`;
	each source names its own ``warehouse``): every batch that holds the need is used, 3 g + 1 g
	for 4 g wherever they sit. A same-item row moves each part by transfer; a conversion
	consumes each part in its own warehouse and its mirror leg puts the owner's item back into
	each of them (``target_parts`` of :func:`create_repack_metal_conversion`).
	"""
	finders = [_find_available_owner_batch]
	if allow_split:
		finders.append(_find_owner_batches_in_one_warehouse)
		finders.append(_find_owner_batches_across_warehouses)

	if not search_different_purity:
		candidates = [(item_code, flt(required_qty_or_pure_qty, 3))]
	else:
		candidates = []
		required_purity = _get_purity_label(item_code)
		for purity in PURITY_PRIORITY:
			if purity == required_purity:
				continue
			for candidate_item in _get_gold_items_for_purity(purity, item_code):
				source_purity = _get_item_purity(candidate_item)
				if not source_purity:
					continue
				candidates.append(
					(
						candidate_item,
						flt(flt(required_qty_or_pure_qty) / (source_purity / 100), 3),
					)
				)

	for finder in finders:
		for candidate_item, source_qty in candidates:
			batch = finder(
				owner_customer,
				candidate_item,
				source_qty,
				company,
				warehouses=warehouses,
				allocated=allocated,
				reserve=reserve,
				batch_nos=batch_nos,
			)
			if batch:
				batch["qty"] = source_qty
				return batch
	return None


def _item_class(item_code):
	"""The metal-vs-finding class of an item: its template (``Item.variant_of``), e.g. 'M' or
	'F'. Not ``item_group``: purities of one metal must always convert into each other."""
	return frappe.db.get_value("Item", item_code, "variant_of", cache=True)


def _assert_same_item_class(source_item_code, target_item_code):
	"""Create SNC repacks only within one class (metal of one purity into another, e.g. 24KT
	into 22KT). Metal is never repacked into a finding, nor a finding into metal."""
	source_class = _item_class(source_item_code)
	target_class = _item_class(target_item_code)
	if source_class != target_class:
		frappe.throw(
			_(
				"Create SNC repacks only metal into metal or a finding into the same finding: "
				"{0} ({1}) cannot be repacked into {2} ({3})."
			).format(
				frappe.bold(source_item_code),
				source_class or _("no template"),
				frappe.bold(target_item_code),
				target_class or _("no template"),
			),
			title=_("Repack across metal and finding not allowed"),
		)


def create_repack_metal_conversion(
	mwo,
	original_transfer,
	source_batch,
	required_item_code,
	required_pure_qty,
	required_qty,
	owner_customer=None,
	target_parts=None,
):
	"""Repack ``source_batch`` into ``required_item_code`` (one metal/finding class, see
	``_assert_same_item_class``).

	Each ``sources`` part is consumed from its own ``warehouse`` (default: the source's).
	The output goes to the source warehouse -- or, with ``target_parts`` =
	``[(warehouse, qty)]``, one output row per warehouse: SNC's mirror leg puts the owner's
	item back into every warehouse its owner leg consumed from.
	"""
	_assert_same_item_class(source_batch["item_code"], required_item_code)
	required_purity = _get_item_purity(required_item_code)
	if not required_purity:
		frappe.throw(
			_("Could not determine purity for item {0}.").format(required_item_code)
		)

	# Produce exactly the weight the caller needs: the owner leg the borrowed row's qty
	# (so the transfer never comes up 0.001 g short), the mirror leg the owner metal
	# spent (so the two legs are an exact weight swap). Re-deriving it from the 3-decimal
	# pure qty drifts by 0.001 g in about 4% of different-purity conversions.
	target_qty = flt(required_qty, 3)
	if target_qty <= 0:
		target_qty = flt(flt(required_pure_qty) / (required_purity / 100), 3)

	from jewellery_erpnext.jewellery_erpnext.doctype.metal_conversions.metal_conversions import (
		lane_tag,
	)

	inventory_type = _owner_inventory_type(owner_customer)
	# A customer's metal converts in the customer's lane, stamped as Settle
	# (``cg_settle._convert_multi``) stamps it. Without it the custody dispatcher could not
	# tell this Repack was a conversion: both rows wrote no Conversion events and were logged
	# as unclassified one-sided movements (MAT-STE-19254). One source row and one output share
	# the lane, so the output's child batch keeps its name. Company metal writes no custody
	# event with or without a lane, so the Regular Stock leg is left untagged.
	lane = (
		{"custom_conversion_lane": lane_tag(inventory_type, owner_customer)}
		if owner_customer
		else {}
	)
	se = frappe.new_doc("Stock Entry")
	se.update(
		{
			"stock_entry_type": "Repack-Metal Conversion",
			"purpose": "Repack",
			"company": original_transfer.company,
			"branch": original_transfer.branch,
			"manufacturing_order": mwo.manufacturing_order,
			"manufacturing_work_order": mwo.name,
			"manufacturing_operation": mwo.manufacturing_operation,
			"from_warehouse": source_batch["warehouse"],
			"to_warehouse": source_batch["warehouse"],
			"inventory_type": inventory_type,
			"_customer": owner_customer,
			"auto_created": 1,
		}
	)
	# A source split over several batches (``sources``) consumes each batch on its own row,
	# in its own warehouse, as Settle's ``_convert_multi`` does; the output is minted from the
	# first source batch of the lane, so the target batch below is found the same way.
	for part in source_batch.get("sources") or [source_batch]:
		_append_item(
			se,
			{
				"item_code": source_batch["item_code"],
				"qty": flt(part["qty"], 3),
				"batch_no": part["batch_no"],
				"s_warehouse": part.get("warehouse") or source_batch["warehouse"],
				"inventory_type": inventory_type,
				"customer": owner_customer,
				**lane,
			},
		)
	for warehouse, qty in target_parts or [(source_batch["warehouse"], target_qty)]:
		_append_item(
			se,
			{
				"item_code": required_item_code,
				"qty": flt(qty, 3),
				"t_warehouse": warehouse,
				"inventory_type": inventory_type,
				"customer": owner_customer,
				**lane,
			},
		)
	se.insert(ignore_permissions=True)
	# The batch this conversion mints for a customer is exempt from the Customer Goods
	# item-flag guard only while THIS entry is being submitted by SNC (server-only marker;
	# the entry's own fields can be posted by any client).
	with snc_settlement_conversion(se.name):
		_submit_consuming_stock_entry(se)

	target_batch = frappe.db.get_value(
		"Stock Entry Detail",
		{
			"parent": se.name,
			"item_code": required_item_code,
			"t_warehouse": source_batch["warehouse"],
		},
		"batch_no",
	)
	if not target_batch:
		frappe.throw(
			_("Repack-Metal Conversion {0} did not create a target batch.").format(
				se.name
			)
		)

	return {
		"stock_entry": se.name,
		"target_batch": target_batch,
		"warehouse": source_batch["warehouse"],
	}


def create_material_transfer_work_order(
	mwo, original_transfer, rows, owner_customer=None
):
	"""Build ONE 'Material Transfer (WORK ORDER)' that mirrors the Make Receive:
	one row per received borrowed-gold row, each bringing the owner's replacement
	gold back into the warehouse that borrowed gold was received from.

	A row may name its own ``owner_customer`` (a Ref Customer swap on a Hybrid order brings the
	customer's finding while the order's other rows bring Regular Stock); otherwise the
	header's owner applies."""
	inventory_type = _owner_inventory_type(owner_customer)
	se = frappe.new_doc("Stock Entry")
	se.update(
		{
			"stock_entry_type": "Material Transfer (WORK ORDER)",
			"purpose": "Material Transfer",
			"company": original_transfer.company,
			"branch": original_transfer.branch,
			"manufacturing_order": mwo.manufacturing_order,
			"manufacturing_work_order": mwo.name,
			"manufacturing_operation": mwo.manufacturing_operation,
			"from_warehouse": rows[0]["s_warehouse"],
			"to_warehouse": rows[0]["t_warehouse"],
			"inventory_type": inventory_type,
			"_customer": owner_customer,
		}
	)
	for row in rows:
		row_owner = row.get("owner_customer", owner_customer)
		_append_item(
			se,
			{
				"item_code": row["item_code"],
				"qty": row["qty"],
				"custom_pure_qty": row["custom_pure_qty"],
				"batch_no": row["batch_no"],
				"s_warehouse": row["s_warehouse"],
				"t_warehouse": row["t_warehouse"],
				"inventory_type": _owner_inventory_type(row_owner),
				"customer": row_owner,
				"custom_manufacturing_work_order": mwo.name,
				"custom_parent_manufacturing_order": mwo.manufacturing_order,
				"manufacturing_operation": mwo.manufacturing_operation,
			},
		)
	# Each row puts back what the Make Receive just drew from that warehouse, which can be a
	# karigar's holding a stale reservation (MAT-STE-72278 -> 72279), so the operation need not be
	# issued to them. See validate_work_order_transfer_destination.
	se.flags.restores_withdrawn_stock = True
	se.insert(ignore_permissions=True)
	_submit_consuming_stock_entry(se)
	return se.name


def _get_receivable_gold_rows(mwo, target_warehouse=None):
	"""Metal and Finding (``SETTLEABLE_TEMPLATES``) rows the operation ACTUALLY holds now,
	from the same live Make Receive source (loss-adjusted SRE remaining), shaped like
	``create_mr_wo_stock_entry`` receive_items plus the ``batch_customer`` /
	``custom_pure_qty`` / ``s_warehouse`` the settlement transfer needs.

	The Make Receive rows carry neither ``inventory_type``/``customer`` nor
	``custom_pure_qty``: ownership is read off the Batch master and pure qty is
	recomputed from item purity. The ``target_warehouse`` only labels the receive
	destination -- it does not affect which rows or quantities are returned.
	"""
	if not mwo.manufacturing_operation:
		frappe.throw(_("Manufacturing Operation is required to trigger Make Receive."))

	if not target_warehouse:
		rm_warehouses = _get_raw_material_warehouses(mwo.company)
		target_warehouse = rm_warehouses[0] if rm_warehouses else None

	rows = (
		get_make_receive_entry_rows(
			mwo.manufacturing_operation, target_warehouse=target_warehouse
		).get("rows")
		or []
	)
	receive_items = []
	for row in rows:
		item_code = row.get("item_code") or ""
		# SNC settles gold Metal and Finding rows only, never diamond/gemstone.
		if not _is_settleable_item(item_code):
			continue
		qty = flt(row.get("available_to_receive_qty"), 3)
		if qty <= 0:
			continue
		batch_no = row.get("batch_no")
		inventory_type = batch_customer = batch_voucher_type = None
		if batch_no:
			inventory_type, batch_customer, batch_voucher_type = frappe.db.get_value(
				"Batch",
				batch_no,
				[
					"custom_inventory_type",
					"custom_customer",
					"custom_customer_voucher_type",
				],
			) or (None, None, None)
		receive_items.append(
			{
				"stock_reservation_entry": row.get("stock_reservation_entry"),
				"stock_reservation_entry_detail": row.get(
					"stock_reservation_entry_detail"
				),
				"item_code": item_code,
				"batch_no": batch_no,
				"qty": qty,
				"pcs": cint(row.get("available_to_receive_pcs") or 0),
				"inventory_type": inventory_type,
				"customer": batch_customer,
				"batch_customer": batch_customer,
				"batch_voucher_type": batch_voucher_type,
				"custom_pure_qty": flt(qty * _get_item_purity(item_code) / 100, 3),
				"s_warehouse": row.get("s_warehouse"),
			}
		)
	# The end customer each batch was received for, for the Hybrid exemption in
	# _row_needs_settlement. One read for all rows; nothing when no row has a batch.
	ref_customers = get_batch_ref_customer_map(
		[item["batch_no"] for item in receive_items]
	)
	for item in receive_items:
		item["batch_ref_customer"] = ref_customers.get(item["batch_no"])
	return receive_items


def trigger_make_receive(mwo, target_warehouse, receive_items=None):
	if not mwo.manufacturing_operation:
		frappe.throw(_("Manufacturing Operation is required to trigger Make Receive."))

	if receive_items is None:
		receive_items = _get_receivable_gold_rows(mwo, target_warehouse)
	if not receive_items:
		frappe.throw(_("No Make Receive rows are available for SNC."))

	result = create_mr_wo_stock_entry(
		{
			"manufacturing_operation": mwo.manufacturing_operation,
			"receive_items": receive_items,
		},
		request_id=_snc_request_id(mwo, target_warehouse, receive_items),
		target_warehouse=target_warehouse,
	)
	# A replayed request returns the earlier receive without receiving anything, and
	# the conversions/transfer that follow would then act on stock that never moved.
	if isinstance(result, dict) and result.get("idempotent"):
		frappe.throw(
			_(
				"These borrowed rows were already received by {0}. Reload the "
				"Manufacturing Work Order and try again."
			).format(result.get("docname"))
		)
	return result


def _snc_request_id(mwo, target_warehouse, receive_items):
	"""Idempotency key for the SNC Make Receive: the work order plus exactly what is
	being received. Keyed on the work order and warehouse alone, a settlement that
	re-opens on the same operation would replay the earlier receive."""
	rows = sorted(
		f"{row.get('stock_reservation_entry')}:{row.get('stock_reservation_entry_detail')}"
		f":{row.get('batch_no')}:{row.get('t_warehouse') or target_warehouse}"
		f":{flt(row.get('qty'), 3)}"
		for row in receive_items
	)
	key = f"{mwo.name}|{'|'.join(rows)}"
	return "SNC-" + hashlib.md5(key.encode()).hexdigest()[:10]


def _get_mwo(mwo):
	if isinstance(mwo, str):
		return frappe.get_doc("Manufacturing Work Order", mwo)
	return mwo


def _get_original_material_transfer(mwo_name):
	name = frappe.db.get_value(
		"Stock Entry",
		{
			"stock_entry_type": "Material Transfer (WORK ORDER)",
			"manufacturing_work_order": mwo_name,
			"docstatus": 1,
		},
		"name",
		order_by="creation asc",
	)
	return frappe.get_doc("Stock Entry", name) if name else None


def _owner_inventory_type(owner_customer):
	return "Customer Goods" if owner_customer else "Regular Stock"


def _find_available_owner_batch(
	owner_customer,
	item_code,
	required_qty,
	company=None,
	warehouses=None,
	allocated=None,
	reserve=True,
	batch_nos=None,
):
	"""Find one (batch, warehouse) holding at least ``required_qty`` of the owner's metal.

	``batch_nos`` -- when given, only those batches are candidates (an empty collection
	finds nothing). Settle passes a Material Request batch's lineage here so another
	receipt's metal can never settle it.

	``allocated`` -- when the caller passes a ``{(batch_no, warehouse): qty}`` dict, the
	running claim is subtracted from BOTH availability checks. The finder takes no
	database hold, so without that map a loop over several rows can be handed the SAME
	batch twice and over-draw it at submit ("need X have Y").

	``reserve`` -- whether a hit is recorded in the map, and it depends on WHEN the
	caller's consumer submits:

	* ``True`` (default) for stock consumed by a Stock Entry built later in the run --
	  nothing has reduced the ledger yet, so the claim must be held in the map.
	* ``False`` when the caller submits its consuming entry IMMEDIATELY after the find.
	  The ledger is already reduced before the next lookup, so also reserving would
	  double-count the same quantity.

	Stock that a run *creates* (e.g. a conversion's output batch) is never returned by a
	finder, so it can only be claimed by the caller writing to the map directly.
	"""
	batches = _owner_batch_names(owner_customer, item_code, batch_nos)
	if warehouses is None:
		warehouses = _get_raw_material_warehouses(company)
	if not batches or not warehouses:
		return None

	required = flt(required_qty, 3)
	# One grouped query for the batch-wise consumable balance the submit-time
	# negative-stock check (erpnext BatchNoValuation) enforces. get_batch_qty also
	# counts the legacy SLE.batch_no ledger and future-dated rows the validator
	# ignores, so a warehouse can look available here yet go negative on transfer.
	consumable = _consumable_batch_qty_map(batches, item_code, warehouses)

	for batch_no in batches:
		for warehouse in warehouses:
			# Net out whatever earlier rows of this same run already claimed here.
			taken = (
				flt(allocated.get((batch_no, warehouse), 0), 3) if allocated else 0.0
			)
			if flt(consumable.get((batch_no, warehouse), 0), 3) - taken < required:
				continue
			# Consumable stock exists here; confirm it is not fully reserved
			# (get_batch_qty nets Stock Reservation Entries) before committing.
			available_qty = flt(
				get_batch_qty(
					batch_no=batch_no, warehouse=warehouse, item_code=item_code
				),
				3,
			)
			if available_qty - taken < required:
				continue
			if allocated is not None and reserve:
				allocated[(batch_no, warehouse)] = taken + required
			return {
				"batch_no": batch_no,
				"item_code": item_code,
				"warehouse": warehouse,
				"available_qty": flt(consumable[(batch_no, warehouse)] - taken, 3),
				"qty": required,
			}
	return None


def _owner_batch_names(owner_customer, item_code, batch_nos=None):
	"""The owner's enabled batches of ``item_code``, oldest first.

	A customer owns the batches stamped with it; ``None`` means Regular Stock. ``batch_nos``
	restricts the result to those names (an empty collection finds nothing).
	"""
	if owner_customer:
		batch_filters = {
			"item": item_code,
			"custom_customer": owner_customer,
			"disabled": 0,
		}
	else:
		batch_filters = {
			"item": item_code,
			"custom_inventory_type": "Regular Stock",
			"disabled": 0,
		}
	if batch_nos is not None:
		if not batch_nos:
			return []
		batch_filters["name"] = ["in", list(batch_nos)]
	return frappe.get_all(
		"Batch", filters=batch_filters, pluck="name", order_by="creation asc"
	)


def _find_owner_batches_in_one_warehouse(
	owner_customer,
	item_code,
	required_qty,
	company=None,
	warehouses=None,
	allocated=None,
	reserve=True,
	batch_nos=None,
):
	"""Cover ``required_qty`` from SEVERAL of the owner's batches held in ONE warehouse.

	The fallback for :func:`_find_available_owner_batch` when no single batch is big
	enough -- a customer's 13.777 g of 24KT held as 12 g + 10 g in Central RM. Batches are
	drawn oldest first, each up to its free qty: the consumable balance and
	``get_batch_qty`` (which nets Stock Reservation Entries), whichever is lower, less what
	``allocated`` already claims. One warehouse only: SNC lands the Make Receive and runs
	its conversion in the source warehouse, so the parts must sit together.

	Returns the :func:`_find_available_owner_batch` shape plus ``sources`` --
	``[{"batch_no", "qty"}]`` adding up to ``required_qty`` -- with ``batch_no`` the first
	source, or ``None``. ``allocated`` / ``reserve`` / ``batch_nos`` behave as there; every
	source is recorded in ``allocated`` when ``reserve`` is set.
	"""
	required = flt(required_qty, 3)
	if required <= 0:
		return None
	batches = _owner_batch_names(owner_customer, item_code, batch_nos)
	if warehouses is None:
		warehouses = _get_raw_material_warehouses(company)
	if not batches or not warehouses:
		return None

	consumable = _consumable_batch_qty_map(batches, item_code, warehouses)

	def claimed(batch_no, warehouse):
		return flt(allocated.get((batch_no, warehouse), 0), 3) if allocated else 0.0

	for warehouse in warehouses:
		# Cheap screen on the consumable balance before any per-batch get_batch_qty call.
		if (
			flt(
				sum(
					max(
						flt(consumable.get((batch_no, warehouse), 0), 3)
						- claimed(batch_no, warehouse),
						0,
					)
					for batch_no in batches
				),
				3,
			)
			< required
		):
			continue

		sources = []
		remaining = required
		for batch_no in batches:
			taken = claimed(batch_no, warehouse)
			free = flt(consumable.get((batch_no, warehouse), 0), 3) - taken
			if free <= 0:
				continue
			reservable = (
				flt(
					get_batch_qty(
						batch_no=batch_no, warehouse=warehouse, item_code=item_code
					),
					3,
				)
				- taken
			)
			free = flt(min(free, reservable), 3)
			if free <= 0:
				continue
			take = flt(min(free, remaining), 3)
			sources.append({"batch_no": batch_no, "qty": take})
			remaining = flt(remaining - take, 3)
			if remaining <= 0:
				break
		if remaining > 0:
			continue

		if allocated is not None and reserve:
			for part in sources:
				key = (part["batch_no"], warehouse)
				allocated[key] = flt(claimed(*key) + part["qty"], 3)
		return {
			"batch_no": sources[0]["batch_no"],
			"item_code": item_code,
			"warehouse": warehouse,
			"available_qty": flt(sum(part["qty"] for part in sources), 3),
			"qty": required,
			"sources": sources,
		}
	return None


def _find_owner_batches_across_warehouses(
	owner_customer,
	item_code,
	required_qty,
	company=None,
	warehouses=None,
	allocated=None,
	reserve=True,
	batch_nos=None,
):
	"""Cover ``required_qty`` of the SAME item from the owner's batches in SEVERAL warehouses.

	The last fallback, after one batch and one warehouse have failed: GJCU0009 held 10.048 g
	of 22KT as 8.399 g in Model Making RM + 1.649 g in Pre Polish RM
	(MWO-KGJPL-EA05130-001-1-91.75-Y-01), and Create SNC threw although the store held it all.
	Each part is moved (or, for a conversion, consumed) in its own warehouse, so they need not
	sit together (see :func:`find_owner_rm_warehouse`).

	Warehouses are drawn largest free holding first (ties keep ``warehouses`` order), and
	within one warehouse the batches oldest first, each up to its free qty as in
	:func:`_find_owner_batches_in_one_warehouse`. Returns that shape -- ``warehouse`` and
	``batch_no`` are the first source's -- with every ``sources`` part also naming its
	``warehouse``; or ``None``.
	"""
	required = flt(required_qty, 3)
	if required <= 0:
		return None
	batches = _owner_batch_names(owner_customer, item_code, batch_nos)
	if warehouses is None:
		warehouses = _get_raw_material_warehouses(company)
	if not batches or not warehouses:
		return None

	consumable = _consumable_batch_qty_map(batches, item_code, warehouses)

	def claimed(batch_no, warehouse):
		return flt(allocated.get((batch_no, warehouse), 0), 3) if allocated else 0.0

	free_by_warehouse = {
		warehouse: flt(
			sum(
				max(
					flt(consumable.get((batch_no, warehouse), 0), 3)
					- claimed(batch_no, warehouse),
					0,
				)
				for batch_no in batches
			),
			3,
		)
		for warehouse in warehouses
	}
	# Cheap screen on the consumable balance before any per-batch get_batch_qty call.
	if flt(sum(free_by_warehouse.values()), 3) < required:
		return None
	ordered = sorted(
		(warehouse for warehouse in warehouses if free_by_warehouse[warehouse] > 0),
		key=lambda warehouse: -free_by_warehouse[warehouse],
	)

	sources = []
	remaining = required
	for warehouse in ordered:
		for batch_no in batches:
			taken = claimed(batch_no, warehouse)
			free = flt(consumable.get((batch_no, warehouse), 0), 3) - taken
			if free <= 0:
				continue
			reservable = (
				flt(
					get_batch_qty(
						batch_no=batch_no, warehouse=warehouse, item_code=item_code
					),
					3,
				)
				- taken
			)
			free = flt(min(free, reservable), 3)
			if free <= 0:
				continue
			take = flt(min(free, remaining), 3)
			sources.append({"batch_no": batch_no, "warehouse": warehouse, "qty": take})
			remaining = flt(remaining - take, 3)
			if remaining <= 0:
				break
		if remaining <= 0:
			break
	if remaining > 0:
		return None

	if allocated is not None and reserve:
		for part in sources:
			key = (part["batch_no"], part["warehouse"])
			allocated[key] = flt(claimed(*key) + part["qty"], 3)
	return {
		"batch_no": sources[0]["batch_no"],
		"item_code": item_code,
		"warehouse": sources[0]["warehouse"],
		"available_qty": flt(sum(part["qty"] for part in sources), 3),
		"qty": required,
		"sources": sources,
	}


def _consumable_batch_qty(batch_no, item_code, warehouse):
	"""Consumable balance for one (batch, warehouse); see _consumable_batch_qty_map."""
	return _consumable_batch_qty_map([batch_no], item_code, [warehouse]).get(
		(batch_no, warehouse), 0.0
	)


def _consumable_batch_qty_map(batch_nos, item_code, warehouses):
	"""Map {(batch_no, warehouse): qty} of the balance the submit-time negative-stock
	check enforces: submitted Serial and Batch Entry rows up to now only -- no legacy
	SLE.batch_no ledger, no future-dated rows. Mirrors get_batch_stock_before_date."""
	result = {}
	if not batch_nos or not warehouses:
		return result
	now_dt = now_datetime()
	wh_ph = ", ".join(["%s"] * len(warehouses))
	for start in range(0, len(batch_nos), 500):
		chunk = batch_nos[start : start + 500]
		b_ph = ", ".join(["%s"] * len(chunk))
		rows = frappe.db.sql(
			f"""
			select batch_no, warehouse, coalesce(sum(qty), 0) as qty
			from `tabSerial and Batch Entry`
			where batch_no in ({b_ph}) and item_code = %s
				and warehouse in ({wh_ph}) and docstatus = 1
				and type_of_transaction in ('Inward', 'Outward')
				and posting_datetime <= %s
			group by batch_no, warehouse
			""",
			(*chunk, item_code, *warehouses, now_dt),
			as_dict=True,
		)
		for row in rows:
			result[(row.batch_no, row.warehouse)] = flt(row.qty, 3)
	return result


def _submit_consuming_stock_entry(se):
	"""Submit an SNC Stock Entry after asserting every outward line has the consumable
	batch balance the submit-time check enforces, so residual edge cases fail with a
	clear message and full rollback instead of a deep BatchNegativeStockError."""
	needed = {}
	for item in se.items:
		if not item.get("s_warehouse") or not item.get("batch_no"):
			continue
		key = (item.item_code, item.batch_no, item.s_warehouse)
		# Rounded as it adds up: 0.1 + 0.2 is 0.30000000000000004, which a balance of 0.3
		# would fail ("need 0.300, have 0.300").
		needed[key] = flt(flt(needed.get(key, 0)) + flt(item.qty, 3), 3)
	for (item_code, batch_no, warehouse), qty in needed.items():
		available = _consumable_batch_qty(batch_no, item_code, warehouse)
		if available < qty:
			frappe.throw(
				_(
					"Not enough stock of batch {0} ({1}) in {2}: need {3}, have {4}."
				).format(batch_no, item_code, warehouse, fmt3(qty), fmt3(available))
			)
	se.submit()


def _get_raw_material_warehouses(company=None):
	filters = {"warehouse_type": "Raw Material", "disabled": 0}
	if company:
		# Scope to the SNC's company; otherwise a batch found in another company's
		# Raw Material warehouse would build a Stock Entry stamped with this company
		# and fail validate_warehouse_company at submit.
		filters["company"] = company
	return frappe.get_all(
		"Warehouse",
		filters=filters,
		pluck="name",
	)


def _get_snc_source_warehouses(company=None):
	"""Raw Material warehouses SNC may draw the owner's stock from: the store and
	department ones only. A karigar's (employee) or subcontractor's RM warehouse can
	hold small legacy residues of the same batch; settling out of it would post
	against that person's stock."""
	filters = {
		"warehouse_type": "Raw Material",
		"disabled": 0,
		"employee": ["is", "not set"],
		"subcontractor": ["is", "not set"],
	}
	if company:
		filters["company"] = company
	return frappe.get_all("Warehouse", filters=filters, pluck="name")


def _get_gold_items_for_purity(purity, required_item_code):
	colour = (required_item_code or "").split("-")[-1]
	filters = {"disabled": 0}
	if colour:
		filters["name"] = ["like", "%-{0}".format(colour)]

	items = frappe.get_all("Item", filters=filters, pluck="name")
	return [
		item
		for item in items
		if item.startswith("M-G-") and _get_purity_label(item) == purity
	]


def _is_settleable_item(item_code):
	parts = (item_code or "").split("-")
	return (
		len(parts) > 1
		and parts[1] == SETTLEABLE_METAL_TYPE
		and _item_template(item_code) in SETTLEABLE_TEMPLATES
	)


def _item_template(item_code):
	# One column, not frappe.get_cached_value -- that loads the whole Item doc (see
	# _get_item_purity), and this runs per receivable row on every MWO form refresh.
	if not item_code:
		return None
	return frappe.db.get_value("Item", item_code, "variant_of", cache=True)


def _get_item_purity(item_code):
	"""Metal purity % that pure weight is computed with.

	The Metal Purity attribute value's ``purity_percentage`` -- the figure the Stock Entry
	hook stamps ``custom_pure_qty`` with and Metal Conversions converts by. 24KT's value
	"99.9" carries 100 there: 24KT is fine gold. Reading the attribute TEXT instead gave
	99.9, so 2.5 g of 22KT (pure 2.294) took 2.294 / 0.999 = 2.296 g of 24KT (MAT-STE-74394)
	and the two legs no longer balanced in pure weight.
	"""
	purity = get_purity_percentage(item_code) if item_code else None
	if purity:
		return flt(purity)

	# No purity_percentage on the attribute value: fall back to its text (one column, not
	# the whole Item document), then to the item code.
	attribute_value = frappe.db.get_value(
		"Item Variant Attribute",
		{"parent": item_code, "attribute": "Metal Purity"},
		"attribute_value",
	)
	if attribute_value is not None:
		try:
			return flt(attribute_value)
		except (TypeError, ValueError):
			pass

	# Purity is the 4th segment of both M-G-22KT-91.75-Y and F-G-22KT-91.75-Y-BA-...
	try:
		return flt((item_code or "").split("-")[3])
	except (TypeError, ValueError, IndexError):
		return 0


def _get_purity_label(item_code):
	parts = (item_code or "").split("-")
	return parts[2] if len(parts) > 2 else None


def _append_item(se, values):
	row = se.append("items", {})
	row.update(values)
	row.use_serial_batch_fields = 1
	row.allow_zero_valuation_rate = 1
	if not row.get("pcs"):
		row.pcs = 1
	return row
