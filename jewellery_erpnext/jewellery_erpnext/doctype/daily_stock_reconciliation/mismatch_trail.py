# Copyright (c) 2026, Nirali and contributors
# For license information, please see license.txt

"""Why the physical stock of a warehouse differs from ERPNext, as far as the records can tell.

Read only: nothing here writes. For every item that does not match, each source below is asked for
documents that could explain the difference, and every document found becomes one line of evidence
(what happened, when, from / to which warehouse, with whom, entered by whom, for which work order).

Every line has an ``effect``: what it would do to *physical - system* if it is the reason.

    Shop floor movement not posted yet   MOP Logs with is_synced = 0. The gold moved, the stock
                                         ledger follows at the end-of-day sync.
    Stock Entry still in Draft           Handed over, but the entry is not submitted.
    Moved after the system stock was     Ledger entries made after "Fetch Items from Warehouse", or
    taken                                dated after the Reconciliation Date.
    Waiting in transit                   On its way to this department, not received yet.
    Entry cancelled                      The system took the quantity back; did the metal come back?
    Already different last time          The same difference as in the last Daily Stock Reconciliation.
    Opposite difference on another item  Probably weighed or written under the wrong item.
    Found in another warehouse           The opposite difference in another warehouse's daily count.
    Stock corrected                      A Stock Reconciliation changed the system quantity.
    Reserved for a work order            Kept aside, or already handed over without an entry.
    Entry with the same quantity         A posted entry of exactly the difference: did it really happen?
    Recent movement                      The last entries of the item, whatever their quantity.

A record can only point at a reason; it cannot prove where metal is. The texts say "likely" and
"check", and an item no record explains says so.
"""

from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import add_days, cstr, flt, format_datetime, get_datetime, getdate

from jewellery_erpnext.jewellery_erpnext.customization.stock_reconciliation.stock_reonciliation import (
	PRECISION,
	get_pending_transit_legs,
)
from jewellery_erpnext.utils import bulk_map

# Two quantities are "the same" within this (stock quantities have 3 decimals).
SAME_QTY = 0.0015
# How far back to look when an item is in no earlier Daily Stock Reconciliation, and at most.
DEFAULT_DAYS = 7
MAX_DAYS = 31
# Lines kept per item: all that match, then the most recent of the others.
MAX_LINES_PER_ITEM = 20
MAX_RECENT_MOVEMENTS = 5
MAX_LEDGER_ROWS = 5000
# A record that explains less than this share of a difference is not given as its reason.
MIN_PART = 0.1

SAME, PART, RELATED = "Same Quantity", "Part", "Related"

UNPOSTED = "Shop floor movement not posted yet"
DRAFT_ENTRY = "Stock Entry still in Draft"
AFTER_FETCH = "Moved after the system stock was taken"
IN_TRANSIT = "Waiting in transit"
CANCELLED = "Entry cancelled"
EARLIER = "Already different last time"
SWAPPED = "Opposite difference on another item"
ELSEWHERE = "Found in another warehouse"
CORRECTED = "Stock corrected"
RESERVED = "Reserved for a work order"
SAME_QTY_ENTRY = "Entry with the same quantity"
RECENT = "Recent movement"

# The order in which sources are believed when more than one explains a difference.
SOURCE_ORDER = (
	AFTER_FETCH,
	UNPOSTED,
	DRAFT_ENTRY,
	IN_TRANSIT,
	EARLIER,
	CANCELLED,
	SWAPPED,
	ELSEWHERE,
	CORRECTED,
	RESERVED,
	SAME_QTY_ENTRY,
	RECENT,
)
# Sources whose lines are real open movements: several of them may explain a difference together.
# The others are alternatives to each other ("maybe this one, maybe that one") and never added up.
ADDITIVE = (AFTER_FETCH, UNPOSTED, DRAFT_ENTRY, IN_TRANSIT)
# Records that by themselves leave stock and shelf apart: they make a reason "likely", also for a part
# of the difference. The other sources only have the same quantity by the look of it ("possible"); a
# smaller reservation, correction or entry is normal business and says nothing.
LIKELY = (*ADDITIVE, EARLIER, CANCELLED)

# How sure an answer is.
LIKELY_LABEL, POSSIBLE_LABEL = "Likely", "Possible"
PARTLY_LABEL, NOT_EXPLAINED_LABEL = "Partly Explained", "Not Explained"


def _same(a, b):
	return abs(flt(a) - flt(b)) <= SAME_QTY


def _qty(value, uom=None):
	return f"{abs(flt(value)):.{PRECISION}f} {uom or ''}".strip()


def _line(source, item_code, qty, effect, **values):
	return frappe._dict(
		source=source,
		item_code=item_code,
		qty=abs(flt(qty, PRECISION)),
		effect=flt(effect, PRECISION),
		**values,
	)


# ------------------------------------------------------------------------------------------------
# The verdict: which lines explain a difference, and the sentence shown to the user
# ------------------------------------------------------------------------------------------------


def choose_lines(difference, lines):
	"""``(kept_lines, explained_by, left_out)`` for one item.

	``match`` is set on every line: Same Quantity when its effect alone is the difference, Part when it
	goes the same way and is smaller, else Related. ``explained_by`` is what explains the whole
	difference: the most believed single ``LIKELY`` record, else the open movements when together they
	add up to it, else a single look-alike, else nothing. ``left_out`` counts the lines not kept."""
	rank = {source: i for i, source in enumerate(SOURCE_ORDER)}
	for line in lines:
		if line.effect and _same(line.effect, difference):
			line.match = SAME
		elif (
			line.source in LIKELY
			and line.effect * difference > 0
			and abs(line.effect) < abs(difference)
		):
			line.match = PART
		else:
			line.match = RELATED

	ordered = sorted(lines, key=lambda x: cstr(x.happened_on), reverse=True)
	ordered.sort(key=lambda x: ((SAME, PART, RELATED).index(x.match), rank[x.source]))

	same = [line for line in ordered if line.match == SAME]
	explained_by = [line for line in same if line.source in LIKELY][:1]
	if not explained_by:
		open_moves = [x for x in ordered if x.source in ADDITIVE and x.effect]
		# All of them first, then only those going the way of the difference: a transfer the other way
		# may simply not have reached the shelf yet.
		for moves in (open_moves, [x for x in open_moves if x.effect * difference > 0]):
			if len(moves) > 1 and _same(sum(x.effect for x in moves), difference):
				explained_by = moves
				break
	explained_by = explained_by or same[:1]

	# An open movement the other way (metal on its way in, when metal is missing) explains nothing.
	useful = [
		x
		for x in ordered
		if x in explained_by or not (x.source in ADDITIVE and x.effect * difference < 0)
	]
	first = [x for x in useful if x in explained_by]
	kept = (first + [x for x in useful if x not in explained_by])[
		: max(MAX_LINES_PER_ITEM, len(first))
	]
	return kept, explained_by, len(useful) - len(kept)


def _inside(warehouses):
	"""The counted warehouses as a set; a check covers one, or several employee warehouses."""
	return {warehouses} if isinstance(warehouses, str) else set(warehouses)


def _where(line, warehouse):
	""" "to Karigar 1 (Ravi)" / "from Central" seen from the counted warehouses."""
	inside = _inside(warehouse)
	if line.from_warehouse in inside and line.to_warehouse:
		text = _("to {0}").format(line.to_warehouse)
	elif line.to_warehouse in inside and line.from_warehouse:
		text = _("from {0}").format(line.from_warehouse)
	else:
		return ""
	return f"{text} ({line.with_whom})" if line.with_whom else text


def _document(line):
	parts = []
	if line.voucher_no:
		parts.append(f"{_(line.voucher_type)} {line.voucher_no}")
	if line.work_order:
		parts.append(_("work order {0}").format(line.work_order))
	if line.done_by:
		parts.append(_("entered by {0}").format(line.done_by_name or line.done_by))
	if line.happened_on:
		parts.append(
			_("on {0}").format(format_datetime(line.happened_on, "dd-MM-yyyy HH:mm"))
		)
	return ", ".join(parts)


def explain(line, warehouse, uom=None, documents=True):
	"""One plain sentence: what happened, where, who, when, and why it makes a difference."""
	qty, where, document = _qty(line.qty, uom), _where(line, warehouse), _document(line)
	out = line.effect < 0
	texts = {
		UNPOSTED: _(
			"{qty} moved {where} on the shop floor. ERPNext posts it to stock at the end-of-day sync, so stock does not show it yet."
		),
		DRAFT_ENTRY: _(
			"{qty} moving {where} is entered but not submitted, so stock does not show it."
		),
		AFTER_FETCH: (
			_(
				"{qty} went out {where} after the system stock was taken, so System Stock here still includes it."
			)
			if out
			else _(
				"{qty} came in {where} after the system stock was taken, so System Stock here does not include it."
			)
		),
		IN_TRANSIT: _(
			"{qty} is on its way {where} and not received in ERPNext. It may already be in the warehouse."
		),
		CANCELLED: (
			_(
				"An entry that took {qty} out {where} was cancelled, so ERPNext shows it here again. Check that it really came back."
			)
			if out
			else _(
				"An entry that brought {qty} in {where} was cancelled, so ERPNext no longer shows it here. Check that it was really sent back."
			)
		),
		EARLIER: _(
			"The last daily check already had a difference of {qty}. It was not corrected since."
		),
		SWAPPED: _(
			"Item {other} is different by {qty} the other way. Check whether one was weighed or written as the other."
		),
		ELSEWHERE: _(
			"The daily check of {other} has the same item different by {qty} the other way. Check whether it is lying there."
		),
		CORRECTED: _(
			"A Stock Reconciliation changed the ERPNext quantity by {qty}. Check that the correction was right."
		),
		RESERVED: _(
			"{qty} is reserved for this work order. Check whether it is kept aside or was already handed over."
		),
		SAME_QTY_ENTRY: (
			_(
				"An entry of exactly {qty} came in {where}. Check that it really arrived."
			)
			if out
			else _(
				"An entry of exactly {qty} went out {where}. Check that it really left."
			)
		),
		RECENT: _("{qty} moved {where}."),
	}
	text = " ".join(
		texts[line.source].format(qty=qty, where=where, other=line.other or "").split()
	).replace(" .", ".")
	return f"{text} ({document})" if document and documents else text


def what_to_do(line):
	"""The next step for a person. Nothing here is done by the check itself."""
	short = line.effect < 0
	texts = {
		UNPOSTED: _(
			"Let the end-of-day sync post it, then fetch the stock and compare again."
		),
		DRAFT_ENTRY: _(
			"Did the material really move? Yes: submit this entry. No: delete it. Then fetch the stock again."
		),
		AFTER_FETCH: _("Fetch the stock again and count this item again."),
		IN_TRANSIT: _("If the material has arrived, receive this entry in ERPNext."),
		CANCELLED: (
			_(
				"Look for the material. If it did not come back, the entry has to be made again."
			)
			if short
			else _(
				"Ask why it was cancelled. If the material is still here, the entry has to be made again."
			)
		),
		EARLIER: _("Settle the old difference first: open that check and its reason."),
		SWAPPED: _("Weigh both items again and look at their labels."),
		ELSEWHERE: (
			_("Look for it in {0}.").format(line.other)
			if short
			else _("Ask {0} whether this material is theirs.").format(line.other)
		),
		CORRECTED: _(
			"Open the Stock Reconciliation and check this item's quantity with the person who entered it."
		),
		RESERVED: _(
			"Look at the material kept for this work order. If it was handed over, its entry is missing."
		),
		SAME_QTY_ENTRY: (
			_("Ask the person who entered it whether the material really arrived.")
			if short
			else _("Ask the person who entered it whether the material really left.")
		),
	}
	return texts.get(line.source)


def _numbers(lines):
	return ", ".join(dict.fromkeys(cstr(x.voucher_no) for x in lines if x.voucher_no))


def _open_parts(lines, difference):
	"""The open movements that together explain a part of the difference, or the biggest single record.
	Less than ``MIN_PART`` of it is no reason; the record still shows as evidence."""
	parts = [line for line in lines if line.match == PART]
	moves = [line for line in parts if line.source in ADDITIVE]
	if len(moves) < 2 or abs(sum(x.effect for x in moves)) >= abs(difference):
		moves = sorted(parts, key=lambda x: -abs(x.effect))[:1]
	known = abs(sum(x.effect for x in moves))
	return moves if known >= MIN_PART * abs(difference) else []


def answer(item, lines, explained_by, warehouse, documents=False):
	"""Why one item differs, in the columns of "Why the Stock Does Not Match":

	    certainty     Likely / Possible / Partly Explained / Not Explained
	    reason        what happened, in a few words
	    explanation   the whole sentence, one line per record
	    what_to_do    the next step

	The page shows document, person and time as evidence below it; ``documents`` puts them in the text.
	"""
	uom, difference = item.get("stock_uom"), flt(item.get("difference_qty"))
	within = item.get("status") == "Within Tolerance"
	if explained_by:
		first = explained_by[0]
		likely = first.source in LIKELY
		out = {
			"certainty": LIKELY_LABEL if likely else POSSIBLE_LABEL,
			"reason": ", ".join(dict.fromkeys(_(x.source) for x in explained_by)),
			"explanation": "\n".join(
				explain(x, warehouse, uom, documents) for x in explained_by
			),
			"what_to_do": " ".join(
				dict.fromkeys(filter(None, (what_to_do(x) for x in explained_by)))
			),
		}
		if len(explained_by) > 1:
			out["explanation"] = (
				_("{0} open movements together make {1}:").format(
					len(explained_by), _qty(difference, uom)
				)
				+ "\n"
				+ out["explanation"]
			)
		# Another record that fits as well: say so, or the first one looks like the only one.
		others = _numbers(
			x
			for x in lines
			if x not in explained_by
			and x.match == SAME
			and (x.source in LIKELY) == likely
			and x.voucher_no != first.voucher_no
		)
		if others and len(explained_by) == 1:
			out["explanation"] += "\n" + _("The same quantity is also in: {0}.").format(
				others
			)
		return out

	parts = _open_parts(lines, difference)
	if parts:
		known = abs(sum(x.effect for x in parts))
		return {
			"certainty": PARTLY_LABEL,
			"reason": ", ".join(dict.fromkeys(_(x.source) for x in parts)),
			"explanation": "\n".join(
				[
					_(
						"{0} of {1} is explained. No record was found for the other {2}."
					).format(
						_qty(known, uom),
						_qty(difference, uom),
						_qty(abs(difference) - known, uom),
					),
					*(explain(x, warehouse, uom, documents) for x in parts),
				]
			),
			"what_to_do": " ".join(
				dict.fromkeys(
					[
						*filter(None, (what_to_do(x) for x in parts)),
						_("Count the item again for the rest."),
					]
				)
			),
		}

	last = next(
		(
			x
			for x in sorted(lines, key=lambda x: cstr(x.happened_on), reverse=True)
			if x.source == RECENT
		),
		None,
	)
	text = _("No ERPNext record explains {0}.").format(_qty(difference, uom))
	if last:
		text += "\n" + _("Last movement: {0}").format(
			explain(last, warehouse, uom, documents)
		)
	if within:
		todo = _("Nothing to do: it is within the tolerance.")
	elif last:
		todo = _(
			"Count again. If it is still different, ask the person who entered the last movement."
		)
	else:
		todo = _("Count again. Check that the right item was weighed.")
	return {
		"certainty": NOT_EXPLAINED_LABEL,
		"reason": _("No record found"),
		"explanation": text,
		"what_to_do": todo,
	}


def in_one_text(found):
	"""The Likely Reason of a row: the answer as running text, also for notifications."""
	explanation = cstr(found.get("explanation")).replace("\n", " ")
	if found.get("certainty") in (None, NOT_EXPLAINED_LABEL):
		return " ".join(filter(None, (explanation, found.get("what_to_do"))))
	return f"{_(found['certainty'])}: {explanation}"


def verdict(item, lines, explained_by, warehouse):
	"""The Likely Reason of one item."""
	return in_one_text(answer(item, lines, explained_by, warehouse, documents=True))


# ------------------------------------------------------------------------------------------------
# The sources. Each returns lines for the given items; ``ctx`` is the count being explained.
# ------------------------------------------------------------------------------------------------


def unposted_moves(ctx):
	"""MOP Logs not posted to stock yet."""
	log = frappe.qb.DocType("MOP Log")
	rows = (
		frappe.qb.from_(log)
		.select(
			log.item_code,
			log.batch_no,
			log.manufacturing_work_order,
			log.from_warehouse,
			log.to_warehouse,
			log.qty_after_transaction_batch_based.as_("qty"),
			log.voucher_type,
			log.voucher_no,
			log.owner,
			log.creation,
		)
		.where(
			(log.is_synced == 0)
			& (log.is_cancelled == 0)
			& log.item_code.isin(ctx.codes)
		)
		.orderby(log.creation)
		.orderby(log.name)
		.run(as_dict=True)
	)
	return shop_floor_journeys(rows, ctx.warehouses)


def shop_floor_journeys(logs, warehouse):
	"""Lines for the work orders whose metal left or reached ``warehouse`` (one, or several counted
	together: a move between them is no difference). ``logs`` oldest first.

	Each log carries the work order's whole balance forward, so the logs of one (work order, item,
	batch) are one journey: it left where the first log starts and is where the last log ends. Passing
	through, or out and back, is no difference."""
	inside = _inside(warehouse)
	journeys = defaultdict(list)
	for log in logs:
		journeys[(log.manufacturing_work_order, log.item_code, log.batch_no)].append(
			log
		)

	lines = []
	for (work_order, item_code, batch_no), steps in journeys.items():
		first, last = steps[0], steps[-1]
		start, end = first.from_warehouse, last.to_warehouse
		left = start in inside
		if left == (end in inside):
			continue
		# What left is the first balance; what arrived is the last one (after any loss on the way).
		qty = flt(first.qty if left else last.qty)
		if qty <= 0:
			continue
		at = first if left else last
		lines.append(
			_line(
				UNPOSTED,
				item_code,
				qty,
				-qty if left else qty,
				from_warehouse=start,
				to_warehouse=end,
				voucher_type=at.voucher_type,
				voucher_no=at.voucher_no,
				work_order=work_order,
				batch_no=batch_no,
				done_by=at.owner,
				happened_on=at.creation,
			)
		)
	return lines


def draft_stock_entries(ctx):
	"""Stock Entries in Draft that touch the warehouse, except the end-of-day sync's own drafts
	(their quantities are the MOP Logs of ``unposted_moves``)."""
	se, row = frappe.qb.DocType("Stock Entry"), frappe.qb.DocType("Stock Entry Detail")
	query = (
		frappe.qb.from_(se)
		.join(row)
		.on(row.parent == se.name)
		.select(
			row.item_code,
			row.batch_no,
			row.s_warehouse,
			row.t_warehouse,
			row.transfer_qty,
			se.name,
			se.owner,
			se.creation,
		)
		.where((se.docstatus == 0) & row.item_code.isin(ctx.codes))
		.where(
			row.s_warehouse.isin(ctx.warehouses) | row.t_warehouse.isin(ctx.warehouses)
		)
	)
	if frappe.db.has_column("Stock Entry", "custom_is_eod_sync_stock_entry"):
		query = query.where(se.custom_is_eod_sync_stock_entry == 0)
	if frappe.db.has_column("Stock Entry Detail", "custom_manufacturing_work_order"):
		query = query.select(row.custom_manufacturing_work_order.as_("work_order"))
	return [
		_line(
			DRAFT_ENTRY,
			r.item_code,
			r.transfer_qty,
			-r.transfer_qty if r.s_warehouse in ctx.warehouses else r.transfer_qty,
			from_warehouse=r.s_warehouse,
			to_warehouse=r.t_warehouse,
			voucher_type="Stock Entry",
			voucher_no=r.name,
			work_order=r.get("work_order"),
			batch_no=r.batch_no,
			done_by=r.owner,
			happened_on=r.creation,
		)
		for r in query.run(as_dict=True)
		if (r.s_warehouse in ctx.warehouses) != (r.t_warehouse in ctx.warehouses)
		and flt(r.transfer_qty)
	]


def _ledger(ctx, *conditions):
	"""The stock ledger of the items in the warehouse, one row per document, newest first."""
	sle = frappe.qb.DocType("Stock Ledger Entry")
	query = (
		frappe.qb.from_(sle)
		.select(
			sle.item_code,
			sle.warehouse,
			sle.voucher_type,
			sle.voucher_no,
			sle.voucher_detail_no,
			sle.actual_qty,
			sle.posting_datetime,
			sle.creation,
			sle.modified,
			sle.owner,
			sle.modified_by,
		)
		.where(sle.item_code.isin(ctx.codes) & sle.warehouse.isin(ctx.warehouses))
		.orderby(sle.creation, order=frappe.qb.desc)
		.limit(MAX_LEDGER_ROWS)
	)
	for condition in conditions:
		query = query.where(condition(sle))
	return query.run(as_dict=True)


def _by_document(rows):
	documents = {}
	for row in rows:
		key = (row.item_code, row.voucher_type, row.voucher_no)
		if key in documents:
			documents[key].actual_qty += flt(row.actual_qty)
		else:
			documents[key] = frappe._dict(row, actual_qty=flt(row.actual_qty))
	return [d for d in documents.values() if abs(d.actual_qty) > SAME_QTY]


def _stock_entry_rows(ledger_rows):
	"""{voucher_detail_no: where / work order} of the Stock Entry rows behind ledger rows."""
	fields = ["s_warehouse", "t_warehouse"]
	if frappe.db.has_column("Stock Entry Detail", "custom_manufacturing_work_order"):
		fields.append("custom_manufacturing_work_order")
	return bulk_map(
		"Stock Entry Detail",
		[r.voucher_detail_no for r in ledger_rows if r.voucher_type == "Stock Entry"],
		fields,
	)


def _ledger_line(source, row, effect, details, **values):
	detail = details.get(row.voucher_detail_no) or {}
	return _line(
		source,
		row.item_code,
		row.actual_qty,
		effect,
		from_warehouse=detail.get("s_warehouse"),
		to_warehouse=detail.get("t_warehouse"),
		voucher_type=row.voucher_type,
		voucher_no=row.voucher_no,
		work_order=detail.get("custom_manufacturing_work_order"),
		**{"done_by": row.owner, "happened_on": row.posting_datetime, **values},
	)


def moved_after_fetch(ctx):
	"""Entered after the system stock was fetched, or dated after the Reconciliation Date: the count
	saw it, the fetched figure did not."""
	if not ctx.fetched_on:
		return []
	day_end = get_datetime(f"{getdate(ctx.posting_date)} 23:59:59")
	rows = _by_document(
		_ledger(
			ctx,
			lambda s: (s.creation > ctx.fetched_on) | (s.posting_datetime > day_end),
			lambda s: s.is_cancelled == 0,
		)
	)
	details = _stock_entry_rows(rows)
	return [
		_ledger_line(AFTER_FETCH, r, r.actual_qty, details, happened_on=r.creation)
		for r in rows
	]


def waiting_in_transit(ctx):
	# Transit goes to the department's own warehouse, never straight to its employees.
	if not ctx.department or ctx.warehouse not in ctx.stock_warehouses:
		return []
	legs = defaultdict(float)
	for leg in get_pending_transit_legs():
		if leg.item_code in ctx.codes and leg.transit_department == ctx.department:
			legs[(leg.item_code, leg.name, leg.s_warehouse)] += flt(leg.qty)
	entries = bulk_map("Stock Entry", [key[1] for key in legs], ["owner", "creation"])
	return [
		_line(
			IN_TRANSIT,
			item_code,
			qty,
			qty,
			from_warehouse=source,
			to_warehouse=ctx.warehouse,
			voucher_type="Stock Entry",
			voucher_no=name,
			done_by=(entries.get(name) or {}).get("owner"),
			happened_on=(entries.get(name) or {}).get("creation"),
		)
		for (item_code, name, source), qty in legs.items()
		if qty > SAME_QTY
	]


def cancelled_entries(ctx):
	"""Documents cancelled since the last check. A cancelled document has two ledger rows, the
	original and its reversal: the original (created first) says which way it had moved."""
	rows = _ledger(
		ctx, lambda s: s.is_cancelled == 1, lambda s: s.modified >= ctx.since
	)
	originals = {}
	for row in rows:  # newest first: the last one kept per row is the original
		if row.modified < ctx.since_of[row.item_code]:
			continue
		originals[
			(row.voucher_no, row.voucher_detail_no, row.item_code, row.warehouse)
		] = row
	documents = _by_document(originals.values())
	details = _stock_entry_rows(documents)
	return [
		_ledger_line(
			CANCELLED,
			r,
			r.actual_qty,
			details,
			done_by=r.modified_by,
			happened_on=r.modified,
		)
		for r in documents
	]


def posted_entries(ctx):
	"""The posted documents since the last check: corrections, documents of exactly the difference,
	and the most recent movements of each item."""
	day_end = get_datetime(f"{getdate(ctx.posting_date)} 23:59:59")
	rows = _by_document(
		_ledger(
			ctx,
			lambda s: s.is_cancelled == 0,
			lambda s: s.posting_datetime >= ctx.since,
			lambda s: s.posting_datetime <= day_end,
			lambda s: (
				s.creation <= (ctx.fetched_on or day_end)
			),  # later ones: moved_after_fetch
		)
	)
	details = _stock_entry_rows(rows)
	lines, recent = [], defaultdict(int)
	for row in rows:
		if row.posting_datetime < ctx.since_of[row.item_code]:
			continue
		effect = -row.actual_qty
		if row.voucher_type == "Stock Reconciliation":
			lines.append(_ledger_line(CORRECTED, row, effect, details))
		elif _same(effect, ctx.differences[row.item_code]):
			lines.append(_ledger_line(SAME_QTY_ENTRY, row, effect, details))
		elif recent[row.item_code] < MAX_RECENT_MOVEMENTS:
			recent[row.item_code] += 1
			lines.append(_ledger_line(RECENT, row, 0, details))
	return lines


def reservations(ctx):
	"""Stock still reserved in the warehouse, one line per work order (or sales order)."""
	sre = frappe.qb.DocType("Stock Reservation Entry")
	query = (
		frappe.qb.from_(sre)
		.select(
			sre.item_code,
			sre.name,
			sre.warehouse,
			sre.reserved_qty,
			sre.delivered_qty,
			sre.owner,
			sre.creation,
		)
		.where(
			(sre.docstatus == 1)
			& sre.warehouse.isin(ctx.warehouses)
			& sre.item_code.isin(ctx.codes)
		)
		.where(sre.status.notin(["Delivered", "Cancelled", "Closed"]))
		.orderby(sre.creation, order=frappe.qb.desc)
	)
	for field in ("consumed_qty", "transferred_qty"):
		if frappe.db.has_column("Stock Reservation Entry", field):
			query = query.select(sre[field])
	if frappe.db.has_column("Stock Reservation Entry", "manufacturing_work_order"):
		query = query.select(sre.manufacturing_work_order.as_("work_order"))
	totals = {}
	for r in query.run(as_dict=True):
		left = flt(r.reserved_qty) - max(
			flt(r.delivered_qty),
			flt(r.get("consumed_qty")),
			flt(r.get("transferred_qty")),
		)
		if left <= SAME_QTY:
			continue
		line = totals.setdefault(
			(r.item_code, r.get("work_order") or r.name),
			_line(
				RESERVED,
				r.item_code,
				0,
				0,
				from_warehouse=r.warehouse,
				voucher_type="Stock Reservation Entry",
				voucher_no=r.name,
				work_order=r.get("work_order"),
				done_by=r.owner,
				happened_on=r.creation,
			),
		)
		line.qty = flt(line.qty + left, PRECISION)
		line.effect = -line.qty
	return list(totals.values())


def earlier_check(ctx):
	"""The item's difference in the last submitted daily check that counted it."""
	return [
		_line(
			EARLIER,
			item_code,
			last.difference_qty,
			last.difference_qty,
			voucher_type="Daily Stock Reconciliation",
			voucher_no=last.name,
			done_by=last.owner,
			happened_on=last.creation,
		)
		for item_code, last in ctx.last_checks.items()
		if flt(last.difference_qty)
	]


def swapped_items(ctx):
	"""Two items of this count with the same difference, one short and one over, in one UOM."""
	lines = []
	for item_code, difference in ctx.differences.items():
		for other, other_difference in ctx.differences.items():
			if (
				other != item_code
				and _same(difference, -other_difference)
				and ctx.uoms.get(other) == ctx.uoms.get(item_code)
			):
				lines.append(
					_line(SWAPPED, item_code, difference, difference, other=other)
				)
	return lines


def found_elsewhere(ctx):
	"""The opposite difference of the item in another warehouse's daily check around that day."""
	daily, row = (
		frappe.qb.DocType("Daily Stock Reconciliation"),
		frappe.qb.DocType("Daily Stock Comparison"),
	)
	rows = (
		frappe.qb.from_(daily)
		.join(row)
		.on(row.parent == daily.name)
		.select(
			row.item_code,
			row.difference_qty,
			daily.name,
			daily.warehouse,
			daily.owner,
			daily.creation,
		)
		.where(
			(daily.docstatus < 2)
			& (daily.company == ctx.company)
			& daily.warehouse.notin(ctx.warehouses)
		)
		.where(
			(daily.posting_date >= add_days(ctx.posting_date, -1))
			& (daily.posting_date <= add_days(ctx.posting_date, 1))
		)
		.where((row.counted == 1) & row.item_code.isin(ctx.codes))
		.run(as_dict=True)
	)
	return [
		_line(
			ELSEWHERE,
			r.item_code,
			r.difference_qty,
			-r.difference_qty,
			other=r.warehouse,
			voucher_type="Daily Stock Reconciliation",
			voucher_no=r.name,
			done_by=r.owner,
			happened_on=r.creation,
		)
		for r in rows
		if _same(r.difference_qty, -ctx.differences[r.item_code])
	]


SOURCES = (
	unposted_moves,
	draft_stock_entries,
	moved_after_fetch,
	waiting_in_transit,
	cancelled_entries,
	earlier_check,
	swapped_items,
	found_elsewhere,
	posted_entries,
	reservations,
)


def _add_people(lines):
	"""With whom (the employee / supplier of the other warehouse) and the full name of the user."""
	fields = [
		f for f in ("employee", "subcontractor") if frappe.db.has_column("Warehouse", f)
	]
	warehouses = {w for x in lines for w in (x.from_warehouse, x.to_warehouse) if w}
	owners = bulk_map("Warehouse", warehouses, fields) if fields and warehouses else {}
	employees = bulk_map(
		"Employee",
		{(o or {}).get("employee") for o in owners.values()},
		["employee_name"],
	)
	users = bulk_map("User", {x.done_by for x in lines}, ["full_name"])
	for line in lines:
		names = []
		for warehouse in dict.fromkeys((line.from_warehouse, line.to_warehouse)):
			owner = owners.get(warehouse) or {}
			employee = owner.get("employee")
			name = (
				(employees.get(employee) or {}).get("employee_name")
				or employee
				or owner.get("subcontractor")
			)
			if name:
				names.append(name)
		line.with_whom = ", ".join(names) or None
		line.done_by_name = (users.get(line.done_by) or {}).get("full_name")


def warehouses_of(warehouse):
	"""The warehouses a check covers: the warehouse itself or, for a parent of employee warehouses,
	the enabled ones under it (as ``child_warehouses`` of the Stock Reconciliation, but the same for
	every user, so that a save by someone else never drops one)."""
	if not frappe.get_cached_value("Warehouse", warehouse, "is_group"):
		return [warehouse]
	return frappe.get_all(
		"Warehouse",
		filters={"disabled": 0, "is_group": 0, "parent_warehouse": warehouse},
		pluck="name",
		order_by="name asc",
	)


def last_daily_checks(doc, item_codes):
	"""``{item_code: check}``: the last submitted Daily Stock Reconciliation of the warehouse up to that
	day that counted the item, with its difference. Per item, because a check may cover only some."""
	daily, row = (
		frappe.qb.DocType("Daily Stock Reconciliation"),
		frappe.qb.DocType("Daily Stock Comparison"),
	)
	checks = (
		frappe.qb.from_(daily)
		.join(row)
		.on(row.parent == daily.name)
		.select(
			row.item_code,
			row.difference_qty,
			daily.name,
			daily.owner,
			daily.creation,
			daily.stock_fetched_on,
		)
		.where((daily.warehouse == doc.warehouse) & (daily.docstatus == 1))
		.where(daily.posting_date <= doc.posting_date)
		.where(
			(daily.name != cstr(doc.name))
			& (row.counted == 1)
			& row.item_code.isin(item_codes)
		)
		.orderby(daily.posting_date)
		.orderby(daily.creation)
		.run(as_dict=True)
	)
	return {
		check.item_code: check for check in checks
	}  # oldest first: the last one stays


def find_reasons(doc, items):
	"""``({item_code: likely reason}, [trail rows], {item_code: answer})`` for the comparison rows
	``items`` of a Daily Stock Reconciliation that do not match."""
	items = [row for row in items if flt(row.get("difference_qty"))]
	if not items:
		return {}, [], {}
	codes = [row.item_code for row in items]
	last_checks = last_daily_checks(doc, codes)
	default = get_datetime(add_days(getdate(doc.posting_date), -DEFAULT_DAYS))
	oldest = get_datetime(add_days(getdate(doc.posting_date), -MAX_DAYS))
	since_of = {
		code: max(
			get_datetime(
				last_checks[code].stock_fetched_on or last_checks[code].creation
			),
			oldest,
		)
		if code in last_checks
		else default
		for code in codes
	}
	stock_warehouses = warehouses_of(doc.warehouse)
	warehouses = {doc.warehouse, *stock_warehouses}
	ctx = frappe._dict(
		company=doc.company,
		warehouse=doc.warehouse,
		department=doc.get("department"),
		posting_date=doc.posting_date,
		fetched_on=doc.get("stock_fetched_on"),
		warehouses=warehouses,
		stock_warehouses=stock_warehouses,
		since=min(since_of.values()),
		since_of=since_of,
		last_checks=last_checks,
		codes=codes,
		uoms={row.item_code: row.get("stock_uom") for row in items},
		differences={row.item_code: flt(row.get("difference_qty")) for row in items},
	)
	lines = [line for source in SOURCES for line in source(ctx)]
	_add_people(lines)

	by_item = defaultdict(list)
	for line in lines:
		by_item[line.item_code].append(line)
	reasons, trail, answers = {}, [], {}
	for row in items:
		kept, explained_by, left_out = choose_lines(
			flt(row.get("difference_qty")), by_item[row.item_code]
		)
		found = answers[row.item_code] = answer(row, kept, explained_by, warehouses)
		reasons[row.item_code] = verdict(row, kept, explained_by, warehouses)
		if left_out:
			more = _(
				"{0} more records are not listed; see View > Stock Ledger."
			).format(left_out)
			found["explanation"] += "\n" + more
			reasons[row.item_code] += " " + more
		for line in kept:
			trail.append(
				{
					**{
						k: line.get(k)
						for k in (
							"item_code",
							"source",
							"match",
							"qty",
							"happened_on",
							"from_warehouse",
							"to_warehouse",
							"with_whom",
							"done_by",
							"voucher_type",
							"voucher_no",
							"work_order",
							"batch_no",
						)
					},
					"stock_uom": row.get("stock_uom"),
					"explanation": explain(line, warehouses, row.get("stock_uom")),
				}
			)
	return reasons, trail, answers
