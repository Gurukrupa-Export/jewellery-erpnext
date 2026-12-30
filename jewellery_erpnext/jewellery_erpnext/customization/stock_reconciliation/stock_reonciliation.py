import json
from decimal import ROUND_DOWN, Decimal

import frappe
from erpnext.stock.doctype.stock_reconciliation.stock_reconciliation import (
	StockReconciliation,
)
from erpnext.stock.doctype.stock_reconciliation.stock_reconciliation import (
	get_items as erpnext_get_items,
)
from frappe import _
from frappe.desk.doctype.notification_log.notification_log import (
	enqueue_create_notification,
)
from frappe.model.workflow import get_workflow_name, get_workflow_state_field
from frappe.utils import add_to_date, cint, cstr, flt, now_datetime, strip_html

from jewellery_erpnext.jewellery_erpnext.customization.utils.metal_utils import (
	get_purity_percentage,
	prefetch_purity_percentages,
)
from jewellery_erpnext.utils import bulk_map

PRECISION = 3

# Stock UOM -> grams. carat / 5 = gram (carat x 0.2). Other UOMs (Nos, ...) have no gram value.
GRAM_FACTORS = {"Gram": 1.0, "Carat": 0.2}

# Pending transit legs listed in the error, at most.
MAX_LISTED_LEGS = 10

# Rows without an Item Code listed in the submit error, at most.
MAX_LISTED_ROWS = 10

# A background submit still in the "submitted" workflow state but in Draft this long after its
# last change can no longer be running (ERPNext queues it with a 4600 s timeout): the hourly
# heal_stuck_submissions puts its workflow state back.
STUCK_SUBMIT_AFTER_HOURS = 2

# Item groups that never get a pure weight. Alloy items are variants of the metal family "M" and
# some carry a Metal Purity, but their pure weight is not wanted.
NO_PURE_WEIGHT_GROUPS = frozenset({"Alloy"})


# kggk_prod has no doc_events/supplier_metal_limit.py (kggk_uat #1655, supplier metal weight
# limit); purity_of is a verbatim copy of its helper. If #1655 is ported, import it from there
# again instead. pure_weight is this module's own (truncated, below).
def purity_of(item_code):
	"""Purity % of a metal / finding item.

	``Attribute Value.purity_percentage`` first (it maps 99.9 -> 100, the app's "24KT is pure"
	convention). Some purities carry 0 there (58.65, 75.15 on kggk-prod), so fall back to the
	Metal Purity attribute value itself, which is the purity number. ``None`` when the item has no
	purity at all (alloys, refining scrap) -- such items do not count.
	"""
	purity = flt(get_purity_percentage(item_code))
	if purity > 0:
		return purity
	value = frappe.db.get_value(
		"Item Variant Attribute",
		{"parent": item_code, "attribute": "Metal Purity"},
		"attribute_value",
	)
	try:
		purity = float(cstr(value).strip())
	except (TypeError, ValueError):
		return None
	return purity if purity > 0 else None


def purity_items(item_codes):
	"""``{item_code: purity %}`` for every item with a metal purity, except Alloy.

	Not ``supplier_metal_limit._metal_items``: that keeps only the ``M``/``ML``/``F``/``FL``
	templates, so metal / finding "Unused/Loose Material" items (91.75 purity, other templates)
	got no pure weight. Items without a Metal Purity (diamonds, gemstones, ...) are left out.

	One query finds the items that have a Metal Purity attribute at all, so ``purity_of`` (whose
	fallback reads that attribute once per item) never runs for diamonds and gemstones."""
	item_codes = sorted({cstr(i).strip() for i in item_codes if cstr(i).strip()})
	if not item_codes:
		return {}
	groups = bulk_map("Item", item_codes, ["item_group"])
	candidates = [
		i
		for i in item_codes
		if (groups.get(i) or {}).get("item_group") not in NO_PURE_WEIGHT_GROUPS
	]
	if not candidates:
		return {}
	candidates = sorted(
		set(
			frappe.get_all(
				"Item Variant Attribute",
				filters={"parent": ["in", candidates], "attribute": "Metal Purity"},
				pluck="parent",
			)
		)
	)
	if not candidates:
		return {}
	prefetch_purity_percentages(candidates)
	out = {}
	for item_code in candidates:
		purity = purity_of(item_code)
		if purity:
			out[item_code] = purity
	return out


def validate_no_group_warehouse_rows(self, method=None):
	"""validate: no row may use a group warehouse. ERPNext only refuses one when the stock ledger
	is written (on submit / Approve), and its form copies the Default Warehouse -- a group one
	after "Fetch Items from Employee Warehouse" -- onto every row added afterwards. Refused on
	save instead, while the rows can still be fixed (in Send For Approval they are locked).
	A work-order reconciliation is submitted as a record, without a ledger: not checked."""
	is_work_order = getattr(self, "is_work_order_reconciliation", None)
	if is_work_order and is_work_order():
		return
	rows = [row for row in self.get("items") or [] if row.get("warehouse")]
	if not rows:
		return
	groups = set(
		frappe.get_all(
			"Warehouse",
			filters={
				"name": ["in", list({row.warehouse for row in rows})],
				"is_group": 1,
			},
			pluck="name",
		)
	)
	bad = [row for row in rows if row.warehouse in groups]
	if not bad:
		return
	listed = "".join(
		"<li>{0}</li>".format(
			_("Row #{0}: {1}").format(row.idx, frappe.bold(row.warehouse))
		)
		for row in bad[:MAX_LISTED_ROWS]
	)
	if len(bad) > MAX_LISTED_ROWS:
		listed += _("<li>... and {0} more</li>").format(len(bad) - MAX_LISTED_ROWS)
	frappe.throw(
		_(
			"A group warehouse can't be used on a row. Choose a warehouse under it (the Default "
			"Warehouse may be a group one: it is copied onto rows added after it is set)."
		)
		+ f"<ul>{listed}</ul>",
		title=_("Group Warehouse on Rows"),
	)


def validate_department(self, method=None):
	if not self.set_warehouse:
		return

	if self.workflow_state not in ["In Progress", "Send for Approval"]:
		return

	department = frappe.db.get_value("Warehoouse", self.set_warehouse, "department")

	if not department:
		frappe.msgprint(_("Department not mentioned in warehouse"))
		return

	if frappe.db.get_all(
		"Manufacturig Operation",
		{"department": department, "department_ir_status": "In-Transit"},
	):
		frappe.throw(
			_(
				"Some Manufacturing Operations are in Transit mode, Complete Transit First then perform the action"
			)
		)


# ------------------------------------------------------------------------------------------------
# Item Group summary, positive / negative difference, pure weight
# ------------------------------------------------------------------------------------------------


PURE_WEIGHT_STEP = Decimal("0.001")


def pure_weight_exact(qty, purity):
	"""qty x purity % / 100, exact: Decimals built from the numbers' shortest text, so 2.035 x
	91.75 is 1.8671125 (a float product can land just under a cut-off and lose 0.001)."""
	return Decimal(repr(flt(qty))) * Decimal(repr(flt(purity))) / 100


def truncate_pure_weight(value):
	"""A pure weight to 3 decimals, cut toward zero, never rounded up: 0.45875 -> 0.458,
	-1.146875 -> -1.146. Pure gold is never shown above what the metal holds."""
	return float(Decimal(value).quantize(PURE_WEIGHT_STEP, rounding=ROUND_DOWN)) or 0.0


def pure_weight(qty, purity):
	"""Pure (24KT) weight of ``qty`` at ``purity`` %, truncated to 3 decimals. A total is the sum
	of the rows' exact values (``pure_weight_exact``), truncated once: summing rows already cut
	(or rounded) drifts it by 0.001 per row."""
	return truncate_pure_weight(pure_weight_exact(qty, purity))


def format_pure_weight(value):
	"""The summary's Pure Weight text: 3 decimals (truncated), or "" (no pure weight for the
	group)."""
	return "" if value is None else f"{truncate_pure_weight(value):.{PRECISION}f}"


def build_item_group_summary(rows, purities=None):
	"""Total qty per (Item Group, stock UOM) of the rows that have an item, with its gram value
	and pure weight.

	Returns ``(summary_rows, grand_total_gram)``. Carat is converted at carat x 0.2 (carat / 5);
	UOMs without a gram value (Nos, ...) get 0 and stay out of the grand total. ``pure_weight`` is
	the sum of qty x purity % / 100 over the group's metal and finding rows (``purities``:
	``{item_code: purity %}``), truncated once, as text; it is "" for Alloy and for groups with no
	such rows (a Float column cannot stay empty: Frappe saves None as 0).
	"""
	purities = purities or {}
	totals, pure = {}, {}
	for row in rows:
		if not row.get("item_code"):
			continue
		key = (cstr(row.get("item_group")), cstr(row.get("stock_uom")))
		totals[key] = totals.get(key, 0.0) + flt(row.get("qty"))
		if key[0] not in NO_PURE_WEIGHT_GROUPS and row.item_code in purities:
			# Exact, truncated once per group (format_pure_weight): cutting every row first
			# drifted the total (646 Finding rows: 3117.253 instead of 3397.539 x 91.75% = 3117.242).
			pure[key] = pure.get(key, Decimal(0)) + pure_weight_exact(
				row.get("qty"), purities[row.item_code]
			)

	summary, grand_total = [], 0.0
	for (item_group, uom), qty in sorted(totals.items()):
		factor = GRAM_FACTORS.get(uom)
		in_gram = flt(qty * factor, PRECISION) if factor else 0.0
		grand_total += in_gram
		summary.append(
			{
				"item_group": item_group or None,
				"uom": uom or None,
				"total_qty": flt(qty, PRECISION),
				"total_qty_in_gram": in_gram,
				"pure_weight": format_pure_weight(pure.get((item_group, uom))),
			}
		)
	return summary, flt(grand_total, PRECISION)


def _child_qty_known(row):
	"""Whether a Stock Comparison row's physical quantity is a count: "Get Physical Stock
	Reconciliation" fetched it (``child_qty_fetched``), or it is non-zero (typed in). A row Save
	added from Items before the children's quantities were fetched has 0 there, which means "not
	counted yet"."""
	return bool(cint(row.get("child_qty_fetched")) or flt(row.get("qty")))


def difference_summary(rows):
	"""Set each Stock Comparison row's signed ``diff_qty`` (Physical Stock Reconciliation qty -
	Stock Reconciliation qty: positive = more counted than this reconciliation holds) and return
	``(positive_total, negative_total)``; the negative total is a magnitude. A row not counted yet (``_child_qty_known``) has no difference: it stays out of the
	totals, the pure weight and the Purity-wise Difference, and the site's "Adjust Qty" Server
	Script (which reads ``diff_qty``) does not flag the reconciliation for approval because of
	it."""
	positive = negative = 0.0
	for row in rows:
		diff = (
			flt(flt(row.get("qty")) - flt(row.get("currenty_qty")), PRECISION)
			if _child_qty_known(row)
			else 0.0
		)
		row.diff_qty = diff
		if diff > 0:
			positive += diff
		elif diff < 0:
			negative -= diff
	return flt(positive, PRECISION), flt(negative, PRECISION)


# ------------------------------------------------------------------------------------------------
# Stock Comparison: this reconciliation's side on save, the children's side on the button
# ------------------------------------------------------------------------------------------------

# The purity a metal / finding item is summarised under (22KT, 24KT, ...).
PURITY_ATTRIBUTE = "Metal Touch"


def _comparison_by_work_order(items):
	"""Stock Comparison rows are keyed by Manufacturing Work Order when any Items row has one,
	else by Item Code (the rule of the "Get Physical Stock Reconciliation" button since it began)."""
	return any(row.get("custom_manufacturing_work_order") for row in items)


def _comparison_key(row, by_work_order, work_order_field):
	return cstr(row.get(work_order_field) if by_work_order else row.get("item_code"))


def _saved_state(doc):
	get_before = getattr(doc, "get_doc_before_save", None)
	before = get_before() if get_before else None
	return before.get("workflow_state") if before else None


def _comparison_editable(doc):
	"""A draft whose saved state is not Send For Approval: its comparison may still change. Once
	sent, the comparison stays as it was sent (not rewritten on a save during approval or on
	Approve)."""
	return cint(doc.get("docstatus")) == 0 and _saved_state(doc) != APPROVAL_STATE


def sync_comparison_from_items(doc):
	"""validate: Stock Comparison takes this reconciliation's own quantities from Items (Quantity
	in Stock Reconciliation, its gross weight). New keys get a row; a row whose key left Items
	gets 0, and is dropped when the children counted nothing for it either. The children's side
	(qty, custom_gross_weight) and Qty to Adjust are never touched here.

	Every save while the comparison is editable (``_comparison_editable``: the Draft -> Send For
	Approval save still copies the final Items), whether or not a Physical Stock Reconciliation
	exists yet. A row added here has no physical quantity yet (``child_qty_fetched`` 0), so it shows
	no difference -- and gives the site's "Adjust Qty" Server Script nothing to flag -- until "Get
	Physical Stock Reconciliation" fetches the counted quantities (``difference_summary``)."""
	if not doc.meta.has_field("custom_stock_comparison") or not _comparison_editable(doc):
		return
	items = doc.get("items") or []
	by_work_order = _comparison_by_work_order(items)
	totals = {}
	for row in items:
		key = _comparison_key(row, by_work_order, "custom_manufacturing_work_order")
		if not key:
			continue
		entry = totals.setdefault(
			key,
			{
				"item_code": row.get("item_code"),
				"warehouse": row.get("warehouse"),
				"valuation_rate": row.get("valuation_rate"),
				"custom_manufacturing_work_order": row.get(
					"custom_manufacturing_work_order"
				),
				"qty": 0.0,
				"gross_weight": 0.0,
			},
		)
		entry["qty"] += flt(row.get("qty"))
		entry["gross_weight"] += flt(row.get("custom_gross_weight"))

	kept, seen = [], set()
	for row in doc.get("custom_stock_comparison") or []:
		key = _comparison_key(row, by_work_order, "custom_manufacturing_work_order")
		entry = totals.get(key)
		if entry is None:
			if key and not flt(row.get("qty")) and not flt(row.get("qty_to_adjust")):
				continue  # left Items and the children counted nothing: drop it
			row.currenty_qty = 0.0
			row.gross_weight_in_stock_reconciliation = 0.0
		else:
			seen.add(key)
			row.currenty_qty = flt(entry["qty"], PRECISION)
			row.gross_weight_in_stock_reconciliation = flt(
				entry["gross_weight"], PRECISION
			)
			for field in (
				"item_code",
				"warehouse",
				"valuation_rate",
				"custom_manufacturing_work_order",
			):
				if not row.get(field) and entry.get(field):
					setattr(row, field, entry[field])
		kept.append(row)

	for key, entry in totals.items():
		if key in seen:
			continue
		kept.append(
			{
				"item_code": entry["item_code"],
				"warehouse": entry["warehouse"],
				"valuation_rate": entry["valuation_rate"],
				"custom_manufacturing_work_order": entry[
					"custom_manufacturing_work_order"
				]
				if by_work_order
				else None,
				"currenty_qty": flt(entry["qty"], PRECISION),
				"gross_weight_in_stock_reconciliation": flt(
					entry["gross_weight"], PRECISION
				),
				"qty": 0.0,
				"child_qty_fetched": 0,  # not counted yet: no difference until Get Child
			}
		)

	# Number the rows 1..n in their order. Frappe's append keeps a row's own idx, so without this
	# a dropped row leaves a gap (4, 17, 21, 23) and a new row can reuse a kept row's number.
	renumbered = False
	for idx, row in enumerate(kept, start=1):
		if cint(row.get("idx")) != idx:
			if isinstance(row, dict):
				row["idx"] = idx
			else:
				row.idx = idx
			renumbered = True

	if (
		renumbered
		or len(kept) != len(doc.get("custom_stock_comparison") or [])
		or any(isinstance(row, dict) for row in kept)
	):
		doc.set("custom_stock_comparison", kept)


@frappe.whitelist()
def get_child_reconciliation_totals(stock_reconciliation, by_work_order=0):
	"""The physical side of Stock Comparison: the quantities and gross weight every Physical Stock
	Reconciliation of ``stock_reconciliation`` (not cancelled) counted, summed per key (Manufacturing
	Work Order when ``by_work_order``, else Item Code). Totals, so fetching again never
	double-counts."""
	frappe.has_permission(
		"Stock Reconciliation", "read", doc=stock_reconciliation, throw=True
	)
	by_work_order = cint(by_work_order)
	# get_list: only the children the user may read (the old button opened each with
	# frappe.client.get, which checks it).
	children = frappe.get_list(
		CHILD_RECONCILIATION,
		filters={"stock_reconcillation": stock_reconciliation, "docstatus": ["!=", 2]},
		pluck="name",
		order_by="name asc",
	)
	rows = {}
	if children:
		for item in frappe.get_all(
			"Child Stock Reconcilation Item",
			filters={"parenttype": CHILD_RECONCILIATION, "parent": ["in", children]},
			fields=[
				"item_code",
				"manufacturing_work_order",
				"warehouse",
				"valuation_rate",
				"qty",
				"gross_weight",
			],
			order_by="parent asc, idx asc",
		):
			key = _comparison_key(item, by_work_order, "manufacturing_work_order")
			if not key:
				continue
			entry = rows.setdefault(
				key,
				{
					"item_code": item.item_code,
					"manufacturing_work_order": item.manufacturing_work_order,
					"warehouse": item.warehouse,
					"valuation_rate": item.valuation_rate,
					"qty": 0.0,
					"gross_weight": 0.0,
				},
			)
			entry["qty"] += flt(item.qty)
			entry["gross_weight"] += flt(item.gross_weight)
	for entry in rows.values():
		entry["qty"] = flt(entry["qty"], PRECISION)
		entry["gross_weight"] = flt(entry["gross_weight"], PRECISION)
	return {"children": children, "rows": rows}


def purity_difference_summary(rows, purities=None):
	"""Positive / negative Stock Comparison difference per purity: one row per Metal Touch
	(22KT, 24KT, ...) for metal and finding items, one per Item Group for the rest (diamonds,
	gemstones: carat, never mixed with gram). Uses each row's signed ``diff_qty``; the negative
	columns are magnitudes. Purity rows first, then groups, each by name.

	The pure columns are the same differences as pure (24KT) weight: each row's difference x its
	own item's purity %, summed exactly and truncated once (``pure_weight_exact``) -- one Metal
	Touch can hold items of more than one purity (91.75 and 91.6 are both 22KT), so the total is
	never converted with a single purity, and summing rows already rounded put it 0.001 high
	(22KT 1.000 + 1.035 at 91.75: 0.918 + 0.950 = 1.868, but 2.035 x 91.75% = 1.867). A row whose item has no metal purity (``purity_items``: diamonds, gemstones, Alloy)
	adds 0 there. ``purities`` is ``purity_items`` of the rows' items; read here when not given."""
	codes = sorted({cstr(r.get("item_code")) for r in rows if r.get("item_code")})
	if purities is None:
		purities = purity_items(codes)
	touch = {}
	if codes:
		for attr in frappe.get_all(
			"Item Variant Attribute",
			filters={"parent": ["in", codes], "attribute": PURITY_ATTRIBUTE},
			fields=["parent", "attribute_value"],
			order_by=None,
		):
			if cstr(attr.attribute_value).strip():
				touch[attr.parent] = cstr(attr.attribute_value).strip()
	items = bulk_map("Item", codes, ["item_group", "stock_uom"]) if codes else {}
	# Alloy is never counted as metal (as for pure weight): an Alloy item with a Metal Touch stays
	# under its item group, not in that purity's row with the gold.
	for code in list(touch):
		if (items.get(code) or {}).get("item_group") in NO_PURE_WEIGHT_GROUPS:
			del touch[code]

	totals = {}
	for row in rows:
		diff = flt(row.get("diff_qty"), PRECISION)
		if not diff or not row.get("item_code"):
			continue
		details = items.get(row.item_code) or {}
		is_purity = row.item_code in touch
		label = (
			touch.get(row.item_code) or cstr(details.get("item_group")) or _("Other")
		)
		key = (0 if is_purity else 1, label, cstr(details.get("stock_uom")))
		entry = totals.setdefault(key, [0.0, 0.0, Decimal(0), Decimal(0)])
		pure = (
			pure_weight_exact(diff, purities[row.item_code])
			if row.item_code in purities
			else Decimal(0)
		)
		if diff > 0:
			entry[0] += diff
			entry[2] += pure
		else:
			entry[1] -= diff
			entry[3] -= pure
	return [
		{
			"purity": label,
			"uom": uom or None,
			"positive_difference_qty": flt(positive, PRECISION),
			"negative_difference_qty": flt(negative, PRECISION),
			"pure_positive_difference_qty": truncate_pure_weight(pure_positive),
			"pure_negative_difference_qty": truncate_pure_weight(pure_negative),
		}
		for (_kind, label, uom), (
			positive,
			negative,
			pure_positive,
			pure_negative,
		) in sorted(totals.items())
	]


def _purity_summary_key(rows):
	return [
		(
			cstr(row.get("purity")),
			cstr(row.get("uom")),
			flt(row.get("positive_difference_qty"), PRECISION),
			flt(row.get("negative_difference_qty"), PRECISION),
			flt(row.get("pure_positive_difference_qty"), PRECISION),
			flt(row.get("pure_negative_difference_qty"), PRECISION),
		)
		for row in rows
	]


def _has_field(doctype, fieldname):
	return frappe.get_meta(doctype).has_field(fieldname)


def _fill_item_details(rows):
	"""Fill a missing item_group / stock_uom from Item (one read)."""
	missing = [
		r.item_code for r in rows if r.item_code and not (r.item_group and r.stock_uom)
	]
	if not missing:
		return
	items = bulk_map("Item", missing, ["item_group", "stock_uom"])
	for row in rows:
		details = items.get(row.item_code) or {}
		row.item_group = row.item_group or details.get("item_group")
		row.stock_uom = row.stock_uom or details.get("stock_uom")


def _summary_key(rows):
	return [
		(
			cstr(row.get("item_group")),
			cstr(row.get("uom")),
			flt(row.get("total_qty"), PRECISION),
			flt(row.get("total_qty_in_gram"), PRECISION),
			cstr(row.get("pure_weight")),
		)
		for row in rows
	]


def set_reconciliation_summaries(self, method=None):
	"""validate: Item Group summary (with its pure weight), the rows' pure weight and the signed
	Stock Comparison difference (physical - this reconciliation) with its positive / negative
	totals. Each field is set only when it exists, so code deployed ahead of ``add_stock_reconciliation_summary_fields`` does not break the save.

	Each draft save first takes this reconciliation's own quantities into Stock Comparison from
	Items (``sync_comparison_from_items``); the children's side comes from "Get Physical Stock
	Reconciliation", and a row shows a difference only once that side is known. The positive /
	negative difference is also summarised per purity."""
	items = self.get("items") or []
	sync_comparison_from_items(self)
	comparison = self.get("custom_stock_comparison") or []
	purities = purity_items(
		[r.item_code for r in items] + [r.item_code for r in comparison]
	)

	if _has_field("Stock Reconciliation Item", "custom_pure_weight"):
		for row in items:
			row.custom_pure_weight = (
				pure_weight(row.qty, purities[row.item_code])
				if row.item_code in purities
				else 0.0
			)

	if self.meta.has_field("custom_item_group_summary"):
		_fill_item_details(items)
		summary, grand_total = build_item_group_summary(items, purities)
		if _summary_key(self.get("custom_item_group_summary") or []) != _summary_key(
			summary
		):
			# Rebuilt only when it changed, so an unchanged save keeps the same rows.
			self.set("custom_item_group_summary", summary)
		if self.meta.has_field("custom_grand_total_gram"):
			self.custom_grand_total_gram = grand_total

	positive, negative = difference_summary(comparison)
	if _has_field("Stock Comparison", "pure_weight"):
		for row in comparison:
			row.pure_weight = (
				pure_weight(row.diff_qty, purities[row.item_code])
				if row.item_code in purities
				else 0.0
			)
	if self.meta.has_field("custom_positive_difference_qty"):
		self.custom_positive_difference_qty = positive
		self.custom_negative_difference_qty = negative
	if self.meta.has_field("custom_purity_difference_summary"):
		summary = purity_difference_summary(comparison, purities)
		if _purity_summary_key(
			self.get("custom_purity_difference_summary") or []
		) != _purity_summary_key(summary):
			# Rebuilt only when it changed, so an unchanged save keeps the same rows.
			self.set("custom_purity_difference_summary", summary)


# ------------------------------------------------------------------------------------------------
# Pending transit receipt
# ------------------------------------------------------------------------------------------------


def _reconciliation_departments(doc):
	departments = {doc.get("custom_department")} - {None, ""}
	warehouses = {row.warehouse for row in doc.get("items") or [] if row.warehouse}
	if doc.get("set_warehouse"):
		warehouses.add(doc.set_warehouse)
	for details in bulk_map("Warehouse", warehouses, ["department"]).values():
		if details.get("department"):
			departments.add(details["department"])
	return departments


def get_pending_transit_legs():
	"""Transfers into a Transit warehouse whose stock is still sitting there, with ``qty`` = the
	part of that leg still in transit.

	``per_transferred`` alone cannot say that: ERPNext raises it only from a receipt linked through
	``outgoing_stock_entry``, so a transfer made without Add to Transit stays below 100 forever, and
	an item's transit stock may come from a newer entry than the one listed. So the stock now in
	each (item, transit warehouse) Bin is attributed newest-first to the not-fully-received entries
	that brought it in (window ``newer_qty`` = qty of those newer legs); a leg whose stock has
	already left transit drops out, and the block lifts as soon as the transit stock is moved on.

	Driven from the small side, in this order (``STRAIGHT_JOIN``): Transit warehouses -> their
	Bins holding stock (``Bin.warehouse`` index) -> the incoming ledger entries of that item in that
	warehouse (``item_code, warehouse, ...`` index) -> the Stock Entry row (``voucher_detail_no``,
	primary key) and header (primary key). Joining Stock Entry Detail on ``t_warehouse`` (no
	index) or on ``item_code`` (a gold item has hundreds of thousands of rows) took 9-34 s.
	"""
	return frappe.db.sql(
		"""
		select name, item_code, s_warehouse, t_warehouse, source_department, transit_department,
			manufacturing_operation, least(leg_qty, in_transit - newer_qty) as qty
		from (
			select straight_join se.name, sle.item_code, sed.s_warehouse, sle.warehouse as t_warehouse,
				sed.manufacturing_operation,
				src.department as source_department, tw.department as transit_department,
				bin.actual_qty as in_transit, sle.actual_qty as leg_qty,
				sum(sle.actual_qty) over (
					partition by sle.item_code, sle.warehouse
					order by sle.posting_datetime desc, sle.creation desc
				) - sle.actual_qty as newer_qty
			from `tabWarehouse` tw
			join `tabBin` bin
				on bin.warehouse = tw.name and bin.actual_qty > 0
			join `tabStock Ledger Entry` sle
				on sle.item_code = bin.item_code and sle.warehouse = tw.name
				and sle.actual_qty > 0 and sle.is_cancelled = 0
				and sle.voucher_type = 'Stock Entry'
			join `tabStock Entry` se
				on se.name = sle.voucher_no and se.docstatus = 1
				and ifnull(se.per_transferred, 0) < 100
			join `tabStock Entry Detail` sed
				on sed.name = sle.voucher_detail_no
			left join `tabWarehouse` src on src.name = sed.s_warehouse
			where tw.warehouse_type = 'Transit'
		) legs
		where newer_qty < in_transit
		""",
		as_dict=True,
	)


def blocked_departments(legs, departments):
	"""The legs that touch ``departments`` -- through the source warehouse's department (sending
	side) or the transit warehouse's department (receiving side)."""
	return [
		leg
		for leg in legs
		if leg.get("source_department") in departments
		or leg.get("transit_department") in departments
	]


def received_awaiting_eod(legs):
	"""``{(manufacturing_operation, transit_warehouse)}`` of the legs whose operation was already
	received out of that Transit warehouse, but only as an unsynced MOP Log.

	A Department IR Receive moves stock between warehouses only virtually (MOP Log
	``is_synced = 0``); the next MOP EOD sync posts the Stock Entry. Until then the ledger still
	shows the stock in Transit although the department has it, e.g. the 21 Dec 19:00 EOD put 22
	work orders into Pre Polish Transit, Pre Polish received them at 19:32, and every Pre Polish
	reconciliation was refused until the next evening's EOD. Once the EOD has synced the receive
	the log is no longer unsynced, so stock still sitting in Transit then refuses again.
	"""
	pairs = {
		(leg.get("manufacturing_operation"), leg.get("t_warehouse"))
		for leg in legs
		if leg.get("manufacturing_operation") and leg.get("t_warehouse")
	}
	if not pairs:
		return set()
	rows = frappe.get_all(
		"MOP Log",
		filters={
			"manufacturing_operation": ["in", sorted({mop for mop, _wh in pairs})],
			"from_warehouse": ["in", sorted({wh for _mop, wh in pairs})],
			"is_synced": 0,
			"is_cancelled": 0,
		},
		fields=["manufacturing_operation", "from_warehouse", "to_warehouse"],
	)
	return {
		(row.manufacturing_operation, row.from_warehouse)
		for row in rows
		if row.to_warehouse and row.to_warehouse != row.from_warehouse
	} & pairs


def get_department_transit_stock(departments):
	"""Every item with stock in every enabled Transit warehouse of ``departments``:
	``[{item_code, warehouse, department, actual_qty}]``. Rule: a department cannot be reconciled
	while anything sits in its own transit warehouse, whatever the reconciliation lists."""
	departments = sorted(d for d in departments if d)
	if not departments:
		return []
	bin_ = frappe.qb.DocType("Bin")
	warehouse = frappe.qb.DocType("Warehouse")
	return (
		frappe.qb.from_(bin_)
		.join(warehouse)
		.on(warehouse.name == bin_.warehouse)
		.select(bin_.item_code, bin_.warehouse, warehouse.department, bin_.actual_qty)
		.where(warehouse.warehouse_type == "Transit")
		.where(warehouse.disabled == 0)
		.where(warehouse.department.isin(departments))
		.where(bin_.actual_qty > 0)
		.orderby(bin_.warehouse)
		.orderby(bin_.item_code)
		.run(as_dict=True)
	)


def unexplained_transit_stock(stock, legs):
	"""``(item_code, qty, warehouse, department)`` for the transit stock not already explained by
	the listed Stock Entry legs (Bin qty minus those legs' qty for the same item and warehouse)."""
	explained = {}
	for leg in legs:
		key = (cstr(leg.get("item_code")), cstr(leg.get("t_warehouse")))
		explained[key] = explained.get(key, 0.0) + flt(leg.get("qty"))
	lines = []
	for row in stock:
		key = (cstr(row.get("item_code")), cstr(row.get("warehouse")))
		remainder = flt(flt(row.get("actual_qty")) - explained.get(key, 0.0), PRECISION)
		if remainder > 0.001:
			lines.append((key[0], remainder, key[1], cstr(row.get("department"))))
	return sorted(lines, key=lambda line: (line[2], line[0]))


def pending_transit_lines(legs):
	"""``(name, item_code, qty, transit_warehouse, source_department, transit_department)`` per
	Stock Entry, item, transit warehouse and direction, with the legs' ``qty`` summed (a transfer
	posts one ledger line per batch row), sorted."""
	totals = {}
	for leg in legs:
		key = (
			leg.name,
			cstr(leg.get("item_code")),
			cstr(leg.get("t_warehouse")),
			cstr(leg.get("source_department")),
			cstr(leg.get("transit_department")),
		)
		totals[key] = totals.get(key, 0.0) + flt(leg.get("qty"))
	return sorted(
		(name, item_code, flt(qty, PRECISION), warehouse, source, receiver)
		for (name, item_code, warehouse, source, receiver), qty in totals.items()
	)


def validate_no_pending_transit(self, method=None):
	"""validate (Save): refuse while either side of a department transfer is open.

	1. A transfer sent from or to one of this reconciliation's departments and not yet received,
	   e.g. Waxing -> Model Making Transit refuses both Waxing (sender) and Model Making (receiver).
	   A leg whose work order was already received by Department IR and only waits for the MOP
	   EOD sync to post it does not refuse (``received_awaiting_eod``).
	2. Anything in one of these departments' own Transit warehouses, e.g. any stock in Waxing
	   Transit refuses a Waxing reconciliation, whatever items the reconciliation lists (also a
	   work-order reconciliation without Item Codes).

	On validate so the user is told on Save, and so a submit of more than 100 rows fails before
	ERPNext queues it (its pre-queue save runs validate) instead of in the background job."""
	departments = _reconciliation_departments(self)
	if not departments:
		return

	legs = blocked_departments(get_pending_transit_legs(), departments)
	received = received_awaiting_eod(legs)
	blocking = [
		leg
		for leg in legs
		if (leg.get("manufacturing_operation"), leg.get("t_warehouse")) not in received
	]
	# a leg already received (waiting for the EOD) still explains its stock in Transit
	own_stock = unexplained_transit_stock(
		get_department_transit_stock(departments), legs
	)
	if not blocking and not own_stock:
		return

	messages = [
		_("{0}: {1} - {2} in {3} (sent by {4}, to be received by {5})").format(
			name, item_code, qty, warehouse, source or "-", receiver or "-"
		)
		for name, item_code, qty, warehouse, source, receiver in pending_transit_lines(
			blocking
		)
	] + [
		_("{0} - {1} in {2} (to be received by {3})").format(
			item_code, qty, warehouse, receiver
		)
		for item_code, qty, warehouse, receiver in own_stock
	]
	listed = "".join(f"<li>{line}</li>" for line in messages[:MAX_LISTED_LEGS])
	more = (
		_("<li>... and {0} more</li>").format(len(messages) - MAX_LISTED_LEGS)
		if len(messages) > MAX_LISTED_LEGS
		else ""
	)
	frappe.throw(
		_(
			"Stock Reconciliation cannot be submitted because a Transit Stock Entry is pending "
			"receipt for this department. Please complete the pending material receipt before "
			"proceeding with Stock Reconciliation."
		)
		+ f"<ul>{listed}{more}</ul>",
		title=_("Pending Transit Receipt"),
	)


# ------------------------------------------------------------------------------------------------
# Form helpers
# ------------------------------------------------------------------------------------------------


def _as_list(value):
	if not value:
		return []
	if isinstance(value, str):
		value = json.loads(value)
	return [cstr(v).strip() for v in value if cstr(v).strip()]


@frappe.whitelist()
def get_purity_percentages(item_codes):
	"""``{item_code: purity %}`` for the items among ``item_codes`` that get a pure weight
	(``purity_items``), for the form's live values."""
	frappe.has_permission("Item", "read", throw=True)
	return purity_items(_as_list(item_codes))


@frappe.whitelist()
def get_employee_parent_warehouses(department, company=None, txt=None):
	"""Options for "Fetch Items from Employee Warehouse": the department's parent warehouses, i.e.
	enabled group warehouses whose ``custom_parent_department_warehouse`` is ``department``. Only the
	ones the user can read (``get_list``)."""
	if not department or not _has_field(
		"Warehouse", "custom_parent_department_warehouse"
	):
		return []
	filters = {
		"disabled": 0,
		"is_group": 1,
		"custom_parent_department_warehouse": department,
	}
	if company:
		filters["company"] = company
	if txt:
		filters["name"] = ["like", f"%{txt}%"]
	return [
		{"value": row.name, "description": row.warehouse_name or ""}
		for row in frappe.get_list(
			"Warehouse",
			filters=filters,
			fields=["name", "warehouse_name"],
			order_by="name asc",
			limit_page_length=100,
		)
	]


def child_warehouses(parent_warehouses):
	"""The enabled non-group warehouses directly under ``parent_warehouses`` (their
	``parent_warehouse``), in name order. Only the ones the user can read, since ERPNext's
	``get_items`` throws on an unreadable warehouse."""
	parents = _as_list(parent_warehouses)
	if not parents:
		return []
	return frappe.get_list(
		"Warehouse",
		filters={"disabled": 0, "is_group": 0, "parent_warehouse": ["in", parents]},
		pluck="name",
		order_by="name asc",
	)


def _employee_warehouse_bins(warehouses, ignore_empty_stock):
	"""``(item_code, warehouse)`` of the Bins in ``warehouses`` for the items ERPNext's whole-
	warehouse fetch would take (enabled, stock, no variants), in warehouse then item order. With
	``ignore_empty_stock`` only Bins with stock now (``actual_qty``), so a back-dated reconciliation
	can miss an item that held stock on the posting date but is empty today."""
	if not warehouses:
		return []
	bin_ = frappe.qb.DocType("Bin")
	item = frappe.qb.DocType("Item")
	query = (
		frappe.qb.from_(bin_)
		.join(item)
		.on(item.name == bin_.item_code)
		.select(bin_.item_code, bin_.warehouse)
		.where(bin_.warehouse.isin(warehouses))
		.where(item.disabled == 0)
		.where(item.is_stock_item == 1)
		.where(item.has_variants == 0)
		.orderby(bin_.warehouse)
		.orderby(bin_.item_code)
	)
	if cint(ignore_empty_stock):
		query = query.where(bin_.actual_qty != 0)
	return [(row[0], row[1]) for row in query.run()]


@frappe.whitelist()
def get_warehouse_items(warehouse=None, txt=None, parent_warehouses=None):
	"""Options for the Get Items multi-select: items with a Bin in ``warehouse`` or, for the
	employee fetch, in the child warehouses of ``parent_warehouses``."""
	frappe.has_permission("Item", "read", throw=True)
	if parent_warehouses is not None:
		warehouses = child_warehouses(parent_warehouses)
	else:
		frappe.has_permission("Warehouse", "read", doc=warehouse, throw=True)
		warehouses = [warehouse]
	if not warehouses:
		return []
	filters = {"warehouse": ["in", warehouses]}
	if txt:
		filters["item_code"] = ["like", f"%{txt}%"]
	item_codes = frappe.get_all(
		"Bin",
		filters=filters,
		pluck="item_code",
		group_by="item_code",
		order_by="item_code asc",
		limit_page_length=100,
	)
	names = bulk_map("Item", item_codes, ["item_name"])
	return [
		{
			"value": item_code,
			"description": (names.get(item_code) or {}).get("item_name") or "",
		}
		for item_code in item_codes
	]


def _selected_item_codes(item_codes):
	codes = list(dict.fromkeys(_as_list(item_codes)))
	if not codes:
		frappe.throw(_("Select at least one item, or tick Select All Items."))
	return codes


@frappe.whitelist()
def get_items_for_reconciliation(
	warehouse,
	posting_date,
	posting_time,
	company,
	item_codes=None,
	select_all=0,
	ignore_empty_stock=1,
):
	"""ERPNext's ``get_items`` for several items at once: every item of ``warehouse`` when
	``select_all``, else each of ``item_codes``. Permission checks stay ERPNext's."""
	args = {
		"warehouse": warehouse,
		"posting_date": posting_date,
		"posting_time": posting_time,
		"company": company,
		"ignore_empty_stock": cint(ignore_empty_stock),
	}
	if cint(select_all):
		return erpnext_get_items(**args)

	rows = []
	for item_code in _selected_item_codes(item_codes):
		rows.extend(erpnext_get_items(item_code=item_code, **args))
	return rows


@frappe.whitelist()
def get_items_from_employee_warehouses(
	parent_warehouses,
	posting_date,
	posting_time,
	company,
	item_codes=None,
	select_all=0,
	ignore_empty_stock=1,
):
	"""ERPNext's ``get_items`` over every child warehouse of the chosen parent (group) warehouses;
	each row keeps its own child warehouse.

	Always item-wise, for the items each child warehouse holds (has a Bin for): a whole-warehouse
	``get_items`` runs the full Batch-Wise Balance History report (~200 s on a big ledger, whatever
	the warehouse holds) once per warehouse, while an item-wise call is well under a second. For
	selected items, a child that holds none of them adds no row even with Ignore Empty Stock
	unticked."""
	if not _as_list(parent_warehouses):
		frappe.throw(_("Select at least one Parent Warehouse."))
	warehouses = child_warehouses(parent_warehouses)
	if not warehouses:
		frappe.throw(
			_("No employee warehouses are linked to the selected Parent Warehouse(s).")
		)

	args = {
		"posting_date": posting_date,
		"posting_time": posting_time,
		"company": company,
		"ignore_empty_stock": cint(ignore_empty_stock),
	}
	if cint(select_all):
		pairs = _employee_warehouse_bins(warehouses, args["ignore_empty_stock"])
	else:
		codes = _selected_item_codes(item_codes)
		held = {
			(b.item_code, b.warehouse)
			for b in frappe.get_all(
				"Bin",
				filters={"item_code": ["in", codes], "warehouse": ["in", warehouses]},
				fields=["item_code", "warehouse"],
			)
		}
		pairs = [
			(code, wh) for wh in warehouses for code in codes if (code, wh) in held
		]

	rows = []
	for item_code, employee_warehouse in pairs:
		rows.extend(
			erpnext_get_items(warehouse=employee_warehouse, item_code=item_code, **args)
		)
	return rows


# ------------------------------------------------------------------------------------------------
# Department, child reconciliations
# ------------------------------------------------------------------------------------------------


def set_department_from_employee(self, method=None):
	"""validate: fill an empty ``custom_department`` from the current user's Employee. The form
	sets it on a new document; this covers documents made by import or the API."""
	if not self.meta.has_field("custom_department") or self.get("custom_department"):
		return
	department = frappe.db.get_value(
		"Employee",
		{"user_id": frappe.session.user, "status": "Active"},
		"department",
	)
	if department:
		self.custom_department = department


CHILD_RECONCILIATION = "Physical Stock Reconciliation"
CHILD_STATUS_FIELD = "stock_reconciliation_status"
# The Stock Reconciliation workflow state a Physical Stock Reconciliation may be linked in.
DRAFT_STATE = "Draft"
DOCSTATUS_LABELS = {0: "Draft", 1: "Submitted", 2: "Cancelled"}


def reconciliation_status(workflow_state, docstatus):
	"""What a Physical Stock Reconciliation shows as its Stock Reconciliation's status: the workflow
	state, else Draft / Submitted / Cancelled from the docstatus.

	A cancelled document is always "Cancelled": a cancel made in code (doc.cancel(), a script, a
	list-view bulk cancel) skips Frappe's _validate() and so set_workflow_state_on_action, leaving
	workflow_state at "Submitted" with docstatus 2."""
	if cint(docstatus) == 2:
		return DOCSTATUS_LABELS[2]
	return cstr(workflow_state) or DOCSTATUS_LABELS.get(cint(docstatus), "Draft")


# While the Stock Reconciliation waits for approval its rows, and its children's rows, are fixed.
APPROVAL_STATE = "Send For Approval"
# Row fields a user enters, compared by the approval lock. Server-computed ones (pure weight,
# current_*, amounts, the gross weight the "Before Save" Server Script refills) are left out.
LOCKED_ITEM_FIELDS = (
	"item_code",
	"warehouse",
	"qty",
	"valuation_rate",
	"batch_no",
	"serial_no",
	"custom_manufacturing_work_order",
)
LOCKED_CHILD_ITEM_FIELDS = (
	"item_code",
	"manufacturing_work_order",
	"warehouse",
	"qty",
	"gross_weight",
	"valuation_rate",
	"batch_no",
	"serial_no",
)
# Stock Comparison: what the child reconciliations counted and the qty to adjust. diff_qty and
# pure_weight are left out: set_reconciliation_summaries recomputes them on validate.
LOCKED_COMPARISON_FIELDS = (
	"item_code",
	"warehouse",
	"qty",
	"currenty_qty",
	"qty_to_adjust",
	"valuation_rate",
	"batch_no",
	"serial_no",
	"custom_manufacturing_work_order",
	"custom_gross_weight",
	"gross_weight_in_stock_reconciliation",
)
_NUMERIC_ITEM_FIELDS = {
	"qty",
	"valuation_rate",
	"gross_weight",
	"currenty_qty",
	"qty_to_adjust",
	"custom_gross_weight",
	"gross_weight_in_stock_reconciliation",
}
# Tables locked on the Stock Reconciliation, with the label the error names.
LOCKED_RECONCILIATION_TABLES = {
	"items": LOCKED_ITEM_FIELDS,
	"custom_stock_comparison": LOCKED_COMPARISON_FIELDS,
}
LOCKED_CHILD_TABLES = {"items": LOCKED_CHILD_ITEM_FIELDS}
LOCKED_TABLE_LABELS = {"items": "Items", "custom_stock_comparison": "Stock Comparison"}


def items_changed(doc, before, fields, table="items"):
	"""True when ``doc``'s ``table`` rows differ from ``before``'s: a row added or removed, or one
	of ``fields`` changed on a row. A field (or table) the doctype lacks reads empty on both sides."""
	old = {row.name: row for row in before.get(table) or []}
	new = doc.get(table) or []
	if len(new) != len(old) or any(row.get("name") not in old for row in new):
		return True
	for row in new:
		previous = old[row.name]
		for field in fields:
			if field in _NUMERIC_ITEM_FIELDS:
				if flt(row.get(field)) != flt(previous.get(field)):
					return True
			elif cstr(row.get(field)) != cstr(previous.get(field)):
				return True
	return False


def check_items_locked_in_approval(doc, state_field, tables, reconciliation):
	"""Refuse a save that changes the rows of ``tables`` ({table: fields}) on a draft whose (saved)
	state is Send For Approval. Keyed on the state before this save, so the Draft -> Send For
	Approval transition and the Approve submit (docstatus 1) go through; the state restores use
	db_set and are not seen."""
	if cint(doc.docstatus) != 0:
		return
	before = doc.get_doc_before_save()
	if not before or before.get(state_field) != APPROVAL_STATE:
		return
	for table, fields in tables.items():
		if items_changed(doc, before, fields, table):
			frappe.throw(
				_(
					"{0} can't be changed while Stock Reconciliation {1} is in {2}. Approve it first."
				).format(
					_(LOCKED_TABLE_LABELS.get(table, table)),
					frappe.bold(reconciliation),
					_(APPROVAL_STATE),
				),
				title=_("Locked for Approval"),
			)


def validate_items_locked_in_approval(self, method=None):
	"""before_validate: the Items and Stock Comparison rows of a Stock Reconciliation in Send For
	Approval can't change (before ERPNext's validate drops unchanged rows, so the rows compared
	are the ones sent)."""
	check_items_locked_in_approval(
		self, "workflow_state", LOCKED_RECONCILIATION_TABLES, self.name
	)


def set_child_reconciliation_status(name, status):
	"""Write ``status`` on every Physical Stock Reconciliation of Stock Reconciliation ``name``. Their
	modified / modified_by move too, so "Last Edited" shows when the parent's state moved them."""
	if not name or not _has_field(CHILD_RECONCILIATION, CHILD_STATUS_FIELD):
		return
	frappe.db.set_value(
		CHILD_RECONCILIATION,
		{"stock_reconcillation": name},
		CHILD_STATUS_FIELD,
		status,
	)


def sync_child_reconciliation_status(self, method=None):
	"""on_update / on_update_after_submit: the children show this reconciliation's status
	(Draft, Send For Approval, Submitted, ...)."""
	set_child_reconciliation_status(
		self.name, reconciliation_status(self.get("workflow_state"), self.docstatus)
	)


def cancel_child_reconciliations(self, method=None):
	"""on_cancel: cancel the submitted Physical Stock Reconciliations of this Stock Reconciliation and
	show them its Cancelled status (drafts keep docstatus 0). Runs before Frappe's back-link check,
	so the submitted children do not block the cancel. A child that fails stops the cancel."""
	for name in frappe.get_all(
		CHILD_RECONCILIATION,
		filters={"stock_reconcillation": self.name, "docstatus": 1},
		pluck="name",
		order_by="name asc",
	):
		child = frappe.get_doc(CHILD_RECONCILIATION, name)
		child.flags.ignore_permissions = True
		try:
			child.cancel()
		except frappe.ValidationError as e:
			frappe.throw(
				_("Physical Stock Reconciliation {0} could not be cancelled: {1}").format(
					frappe.bold(name), cstr(e)
				),
				title=_("Physical Stock Reconciliation Not Cancelled"),
			)
	sync_child_reconciliation_status(self)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def draft_stock_reconciliation_query(
	doctype, txt, searchfield, start, page_len, filters
):
	"""Link options for Physical Stock Reconciliation.stock_reconcillation: the Stock Reconciliations
	in Draft, of the child's department when it has one (``filters.department``)."""
	filters = frappe._dict(filters or {})
	conditions = {"docstatus": 0}
	if _has_field("Stock Reconciliation", "workflow_state"):
		conditions["workflow_state"] = DRAFT_STATE
	if filters.get("department") and _has_field(
		"Stock Reconciliation", "custom_department"
	):
		conditions["custom_department"] = filters.department
	return frappe.get_list(
		"Stock Reconciliation",
		filters=conditions,
		or_filters={"name": ["like", f"%{txt}%"]} if txt else None,
		fields=["name", "posting_date"],
		order_by="modified desc",
		start=start,
		page_length=page_len,
		as_list=True,
	)


def submit_child_reconciliations(self, method=None):
	"""on_submit: submit every draft Physical Stock Reconciliation of this Stock Reconciliation. A
	child that fails stops the submit (same transaction), so nothing is left half-submitted."""
	for name in frappe.get_all(
		CHILD_RECONCILIATION,
		filters={"stock_reconcillation": self.name, "docstatus": 0},
		pluck="name",
		order_by="name asc",
	):
		child = frappe.get_doc(CHILD_RECONCILIATION, name)
		child.flags.ignore_permissions = True
		try:
			child.submit()
		except frappe.ValidationError as e:
			frappe.throw(
				_("Physical Stock Reconciliation {0} could not be submitted: {1}").format(
					frappe.bold(name), cstr(e)
				),
				title=_("Physical Stock Reconciliation Not Submitted"),
			)


# ------------------------------------------------------------------------------------------------
# Failed background submit: workflow state, notification, hourly self-heal
# ------------------------------------------------------------------------------------------------


def _failure_message():
	entry = frappe.message_log[-1] if frappe.message_log else None
	if isinstance(entry, str):
		try:
			entry = json.loads(entry)
		except ValueError:
			return entry
	if isinstance(entry, dict) and entry.get("message"):
		return cstr(entry.get("message"))
	return "<pre><code>" + frappe.get_traceback() + "</code></pre>"


def _workflow(doctype):
	name = get_workflow_name(doctype)
	if not name:
		return None, None
	return frappe.get_cached_doc("Workflow", name), get_workflow_state_field(name)


def fallback_workflow_state(workflow, current):
	"""A draft (doc_status 0) state that leads into ``current``, preferring one other than the
	workflow's first state (e.g. "Send For Approval" before "Draft"); else the first draft state."""
	draft_states = [s.state for s in workflow.states if cint(s.doc_status) == 0]
	if not draft_states:
		return None
	sources = []
	for transition in workflow.transitions:
		if (
			transition.next_state == current
			and transition.state in draft_states
			and transition.state not in sources
		):
			sources.append(transition.state)
	sources.sort(key=lambda state: state == draft_states[0])
	return sources[0] if sources else draft_states[0]


def previous_workflow_state(doctype, name, field, current, workflow):
	"""The value ``field`` had before it moved to ``current`` (latest Version that changed it),
	else ``fallback_workflow_state``."""
	for data in frappe.get_all(
		"Version",
		filters={"ref_doctype": doctype, "docname": name},
		pluck="data",
		order_by="creation desc",
		limit_page_length=20,
	):
		try:
			changed = json.loads(data or "{}").get("changed") or []
		except ValueError:
			continue
		for change in changed:
			if len(change) != 3:
				continue
			fieldname, old, new = change
			if fieldname == field and new == current and old and old != current:
				return old
	return fallback_workflow_state(workflow, current)


def restore_workflow_state(doctype, name):
	"""Put a draft document's workflow state back from a submitted state to the one before it.
	Returns ``(field, restored_state)``, or None when there is no workflow or nothing to do."""
	workflow, field = _workflow(doctype)
	if not workflow or not field:
		return None
	current = frappe.db.get_value(doctype, name, field)
	submitted_states = {s.state for s in workflow.states if cint(s.doc_status) == 1}
	if current not in submitted_states:
		return None
	previous = previous_workflow_state(doctype, name, field, current, workflow)
	if not previous or previous == current:
		return None
	frappe.db.set_value(doctype, name, field, previous, update_modified=False)
	if doctype == "Stock Reconciliation":
		# its children must not keep showing the false "Submitted"
		set_child_reconciliation_status(name, previous)
	return field, previous


def notify_submit_failure(doctype, name, user, message):
	"""Tell ``user`` (the approver) at once and in the bell: the background submit failed."""
	if not user or user == "Guest":
		return
	text = strip_html(cstr(message)).strip()[:300]
	subject = _("{0} {1} was not submitted: {2}").format(doctype, name, text)
	try:
		frappe.publish_realtime(
			"msgprint",
			{"message": subject, "title": _("Submit Failed"), "indicator": "red"},
			user=user,
		)
	except Exception:
		frappe.log_error(title=f"{doctype} {name}: failure popup not sent")
	try:
		enqueue_create_notification(
			user,
			{
				"type": "Alert",
				"document_type": doctype,
				"document_name": name,
				"subject": subject,
				"email_content": cstr(message),
			},
		)
	except Exception:
		frappe.log_error(title=f"{doctype} {name}: failure notification not sent")


def heal_stuck_submissions():
	"""hourly: a Stock Reconciliation still in Draft while its workflow says submitted, and
	unchanged for STUCK_SUBMIT_AFTER_HOURS, is a background submit that never finished (worker
	killed, out of memory, restart): no code ran to put its state back. Restore it, comment and
	notify whoever last changed it."""
	doctype = "Stock Reconciliation"
	workflow, field = _workflow(doctype)
	if not workflow or not field:
		return
	submitted_states = [s.state for s in workflow.states if cint(s.doc_status) == 1]
	if not submitted_states:
		return
	stuck = frappe.get_all(
		doctype,
		filters={
			"docstatus": 0,
			field: ["in", submitted_states],
			"modified": [
				"<",
				add_to_date(now_datetime(), hours=-STUCK_SUBMIT_AFTER_HOURS),
			],
		},
		fields=["name", "modified_by"],
	)
	for row in stuck:
		try:
			restored = restore_workflow_state(doctype, row.name)
			if not restored:
				continue
			message = _(
				"The background submit did not complete, so the status was put back to {0}. "
				"Approve again."
			).format(restored[1])
			frappe.get_doc(
				{
					"doctype": "Comment",
					"comment_type": "Comment",
					"reference_doctype": doctype,
					"reference_name": row.name,
					"content": _("Action Failed") + "<br><br>" + message,
				}
			).insert(ignore_permissions=True)
			notify_submit_failure(doctype, row.name, row.modified_by, message)
		except Exception:
			frappe.log_error(title=f"{doctype} {row.name}: stuck submit not healed")


class CustomStockReconciliation(StockReconciliation):
	def has_custom_mwo(self):
		"""Return True if any row has custom_manufacturing_work_order checked.

		Read via ``.get()`` (not raw attribute access): ``custom_manufacturing_work_order``
		is a gke_customization fixture field on Stock Reconciliation Item and is absent
		on sites where that fixture hasn't been synced, where ``row.custom_manufacturing_work_order``
		raises AttributeError and aborts every Stock Reconciliation save. ``.get()``
		returns None when the field is missing, so the flow degrades to standard ERPNext
		validation.
		"""
		for row in self.items:
			if row.get("custom_manufacturing_work_order"):
				return True
		return False

	def is_work_order_reconciliation(self):
		"""Every row is a Manufacturing Work Order count and none has an Item Code ("Get Work
		Orders"). Such a reconciliation is approved and submitted as a record: there is no stock
		to post (no item, qty or rate), and ERPNext cannot post a row without an Item Code."""
		rows = self.get("items") or []
		return bool(rows) and all(
			row.get("custom_manufacturing_work_order") and not row.get("item_code")
			for row in rows
		)

	def validate(self):
		# Item Code is not reqd on Stock Reconciliation Item (patch
		# stock_reconciliation_item_code_optional_for_work_orders) so a work-order row can be
		# saved without one; every other row still needs it.
		self.validate_item_code_or_work_order()

		# If condition is not met, run standard ERPNext validate
		if not self.has_custom_mwo():
			return super().validate()

		# If condition is met, allow saving draft without item_code; a work-order
		# reconciliation is never stock-validated (nothing to post), submitted or not.
		if self.docstatus == 0 or self.is_work_order_reconciliation():
			return

		# If not draft, run standard validations. A clear error first: ERPNext's
		# validate_items_exist crashes (TypeError) on a row without Item Code.
		self.validate_item_codes_for_submit()
		return super().validate()

	def validate_item_codes_for_submit(self):
		"""Every row needs an Item Code to submit, except in a work-order reconciliation (submitted
		as a record). A mixed document posts stock, and ERPNext cannot post a row without one."""
		if self.is_work_order_reconciliation():
			return
		missing = [row for row in self.get("items") or [] if not row.get("item_code")]
		if not missing:
			return
		listed = "".join(
			"<li>{0}</li>".format(
				_("Row #{0} ({1})").format(
					row.idx, row.get("custom_manufacturing_work_order")
				)
				if row.get("custom_manufacturing_work_order")
				else _("Row #{0}").format(row.idx)
			)
			for row in missing[:MAX_LISTED_ROWS]
		)
		if len(missing) > MAX_LISTED_ROWS:
			listed += _("<li>... and {0} more</li>").format(
				len(missing) - MAX_LISTED_ROWS
			)
		frappe.throw(
			_("Item Code is required on every row to submit this Stock Reconciliation.")
			+ f"<ul>{listed}</ul>",
			title=_("Missing Item Code"),
		)

	def submit(self):
		"""Checked before ERPNext queues a submit of more than 100 rows: a failure here fails the
		approval itself, so the whole request rolls back (workflow state, parent and children stay
		as they were) instead of a background job failing after the workflow said "Submitted"."""
		self.validate_item_codes_for_submit()
		return super().submit()

	def queue_action(self, action, **kwargs):
		"""ERPNext queues a submit of more than 100 rows here. Mark that job so its ``_submit`` (run
		by ``execute_action(**kwargs)``) handles a failure itself; every other caller of
		``_submit`` (this request, Frappe's Submission Queue) keeps raising as usual."""
		if action == "submit":
			kwargs["restore_on_failure"] = 1
		return super().queue_action(action, **kwargs)

	def _submit(self, restore_on_failure=0):
		if not cint(restore_on_failure):
			return super()._submit()
		try:
			return super()._submit()
		except Exception:
			# Not re-raised: execute_action would roll the restored state back again. The job
			# ends normally and the job runner commits.
			self.handle_background_submit_failure()

	def handle_background_submit_failure(self):
		"""Undo the failed submit, put the workflow state back, leave the "Action Failed" comment
		and tell the approver. Each step is guarded so one failing does not skip the others."""
		message = _failure_message()
		try:
			frappe.db.rollback()
		except Exception:
			frappe.log_error(
				title=f"Stock Reconciliation {self.name}: rollback after failed submit"
			)
		try:
			restored = restore_workflow_state(self.doctype, self.name)
			if restored:
				setattr(self, restored[0], restored[1])
		except Exception:
			frappe.log_error(
				title=f"Stock Reconciliation {self.name}: workflow state not restored"
			)
		try:
			self.add_comment("Comment", _("Action Failed") + "<br><br>" + message)
		except Exception:
			frappe.log_error(
				title=f"Stock Reconciliation {self.name}: failure comment not added"
			)
		notify_submit_failure(self.doctype, self.name, frappe.session.user, message)

	def restore_previous_workflow_state(self):
		restored = restore_workflow_state(self.doctype, self.name)
		if restored:
			setattr(self, restored[0], restored[1])
		return restored

	def validate_item_code_or_work_order(self):
		for row in self.get("items") or []:
			if not row.get("item_code") and not row.get(
				"custom_manufacturing_work_order"
			):
				frappe.throw(
					_("Row #{0}: Item Code is required.").format(row.idx),
					title=_("Missing Item Code"),
				)

	def on_submit(self):
		# Work-order reconciliation: a record only -- no stock ledger / GL. The on_submit
		# doc_events (child reconciliations) still run.
		if self.is_work_order_reconciliation():
			return

		# If condition is not met, run standard ERPNext submit
		if not self.has_custom_mwo():
			return super().on_submit()

		# If condition is met, block submit if item_code missing
		for row in self.items:
			if not row.item_code:
				frappe.throw(
					_("You cannot submit Stock Reconciliation without Item Code.")
				)

		return super().on_submit()

	def on_cancel(self):
		# Nothing was posted for a work-order reconciliation; the on_cancel doc_events still run.
		if self.is_work_order_reconciliation():
			return
		return super().on_cancel()

	def remove_items_with_no_change(self):
		# disable validation
		return
