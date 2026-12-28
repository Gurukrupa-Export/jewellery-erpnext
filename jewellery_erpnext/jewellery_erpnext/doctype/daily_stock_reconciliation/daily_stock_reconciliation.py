# Copyright (c) 2026, Nirali and contributors
# For license information, please see license.txt

"""Daily Stock Reconciliation: the physical stock of one warehouse checked against ERPNext.

A record only. It is a plain Document (not ERPNext's StockController): it has no stock or
accounting code, so saving, submitting or cancelling it never writes a Stock Ledger Entry, a GL
Entry, a Bin or a valuation.

    Get Warehouse Wise Stock   the system stock, batch-wise (``items``)
    Physical Stock Reconciliation   what was counted, item-wise (its own document)
    Get Physical Recon         brings the counts here and compares them, item-wise
    mismatch_trail             why an item differs: work orders, entries, reservations, MOP Logs

The counts are never created, submitted or cancelled from here: the user chooses an existing Physical
Stock Reconciliation, and submits it by hand, before or after its daily check.

Everything the user reviews is worked out on the server: the system stock is read again when the
rows sent differ from the saved ones, and the physical figures are taken only from the linked
Physical Stock Reconciliations. A counted item above the Company's tolerance needs the Chief of
Production (``validate_approval``); items nobody counted are only shown. That is checked here and not
only by the Workflow, so a missing or edited Workflow cannot skip it.
"""

from decimal import Decimal

import frappe
from frappe import _
from frappe.desk.doctype.notification_log.notification_log import (
	enqueue_create_notification,
)
from frappe.model.document import Document
from frappe.utils import (
	cint,
	cstr,
	escape_html,
	flt,
	get_datetime,
	getdate,
	now_datetime,
	nowdate,
)
from frappe.utils.user import get_users_with_role

from jewellery_erpnext.jewellery_erpnext.customization.stock_reconciliation.stock_reonciliation import (
	GRAM_FACTORS,
	NO_PURE_WEIGHT_GROUPS,
	PRECISION,
	PURITY_ATTRIBUTE,
	build_item_group_summary,
	pure_weight,
	pure_weight_exact,
	purity_items,
	truncate_pure_weight,
)
from jewellery_erpnext.jewellery_erpnext.doctype.daily_stock_reconciliation.mismatch_trail import (
	find_reasons,
)
from jewellery_erpnext.utils import bulk_map

DAILY = "Daily Stock Reconciliation"
PHYSICAL = "Physical Stock Reconciliation"

# Workflow states (patches.create_daily_stock_reconciliation_workflow).
DRAFT = "Draft"
PENDING_CHIEF = "Pending Chief of Production"
SUBMITTED = "Submitted"

CHIEF_ROLE = "Chief of Production"

NOT_COUNTED, MATCHED, WITHIN, EXCESS, SHORTAGE = (
	"Not Counted",
	"Matched",
	"Within Tolerance",
	"Excess",
	"Shortage",
)

# Company tolerance field per item group, in the item's own unit; every other group uses OTHER_TOLERANCE.
# Not Company's Metal / Diamond / Gemstone Tolerance: those are a percentage of the rate
# (quotation.validate_rate). See patches.add_daily_stock_tolerance_fields.
TOLERANCE_FIELDS = {
	"Metal - V": "custom_daily_stock_metal_tolerance",
	"Finding - V": "custom_daily_stock_metal_tolerance",
	"Diamond - V": "custom_daily_stock_diamond_tolerance",
	"Gemstone - V": "custom_daily_stock_gemstone_tolerance",
}
OTHER_TOLERANCE = "custom_daily_stock_other_tolerance"

HEADER_FIELDS = ("company", "posting_date", "warehouse")
APPROVAL_FIELDS = (
	"sent_for_approval_by",
	"sent_for_approval_on",
	"chief_approved_by",
	"chief_approved_on",
)
MAX_MESSAGE_ITEMS = 20


# ------------------------------------------------------------------------------------------------
# System stock
# ------------------------------------------------------------------------------------------------


def get_system_stock(warehouse, posting_date):
	"""``[{item_code, item_name, item_group, stock_uom, batch_no, qty}]`` held by ``warehouse`` at the
	end of ``posting_date`` (for today: now), one row per batch, one per item without batches.

	The same figures as ERPNext's Stock Reconciliation "Fetch Items from Warehouse", which runs its
	whole Batch-Wise Balance report for that (~200 s on a big ledger). Here the warehouse's own Bins
	lead to the ledger rows of only those items (``item_code, warehouse, posting_datetime`` index):
	under a second for the biggest warehouses."""
	day_end = f"{getdate(posting_date)} 23:59:59"
	values = {"warehouse": warehouse, "day_end": day_end}
	items = """
		from `tabBin` bin
		straight_join `tabItem` item
			on item.name = bin.item_code and item.disabled = 0 and item.is_stock_item = 1 and item.has_variants = 0
		straight_join `tabStock Ledger Entry` sle
			on sle.item_code = bin.item_code and sle.warehouse = bin.warehouse
			and sle.posting_datetime <= %(day_end)s and sle.is_cancelled = 0
	"""
	batches = frappe.db.sql(
		f"""
		select item_code, item_name, item_group, stock_uom, batch_no, sum(qty) as qty
		from (
			select item.name as item_code, item.item_name, item.item_group, item.stock_uom, entry.batch_no, entry.qty
			{items}
			straight_join `tabSerial and Batch Entry` entry on entry.parent = sle.serial_and_batch_bundle
			where bin.warehouse = %(warehouse)s and item.has_batch_no = 1 and ifnull(entry.batch_no, '') != ''
			union all
			select item.name, item.item_name, item.item_group, item.stock_uom, sle.batch_no, sle.actual_qty
			{items}
			where bin.warehouse = %(warehouse)s and item.has_batch_no = 1
				and ifnull(sle.batch_no, '') != '' and ifnull(sle.serial_and_batch_bundle, '') = ''
		) moves
		group by item_code, batch_no
		""",
		values,
		as_dict=True,
	)
	# An item without batches: the balance after its last ledger row (a Stock Reconciliation row
	# carries the new balance, not the change, so summing the changes would be wrong).
	others = frappe.db.sql(
		f"""
		select item_code, item_name, item_group, stock_uom, null as batch_no, qty
		from (
			select item.name as item_code, item.item_name, item.item_group, item.stock_uom,
				sle.qty_after_transaction as qty,
				row_number() over (partition by item.name order by sle.posting_datetime desc, sle.creation desc) as newest
			{items}
			where bin.warehouse = %(warehouse)s and item.has_batch_no = 0
		) balances
		where newest = 1
		""",
		values,
		as_dict=True,
	)
	rows = []
	for row in batches + others:
		row.qty = flt(row.qty, PRECISION)
		if row.qty:
			rows.append(row)
	return sorted(
		rows, key=lambda r: (cstr(r.item_group), r.item_code, cstr(r.batch_no))
	)


def _stock_key(rows):
	return sorted(
		(
			cstr(r.get("item_code")),
			cstr(r.get("batch_no")),
			flt(r.get("qty"), PRECISION),
		)
		for r in rows
	)


# ------------------------------------------------------------------------------------------------
# Comparison
# ------------------------------------------------------------------------------------------------


def physical_totals(rows, items):
	"""``{item_code: {counted, physical_qty, physical_weight}}`` over the rows of every Physical Stock
	Reconciliation. Rows nobody counted add nothing, so several documents (boxes) that each list
	every item add up right. ``items``: ``{item_code: {stock_uom}}``.

	The status, the tolerance and the approval use the quantity, so the weight of a gram or carat item
	is always the quantity's own; a typed weight counts only while the row has no quantity."""
	totals = {}
	for row in rows:
		if not row.get("item_code") or not cint(row.get("counted")):
			continue
		factor = GRAM_FACTORS.get((items.get(row.item_code) or {}).get("stock_uom"), 0)
		entry = totals.setdefault(
			row.item_code, {"counted": 1, "physical_qty": 0.0, "physical_weight": 0.0}
		)
		weight = flt(row.get("gross_weight"))
		qty = flt(row.get("qty")) or (weight / factor if factor else 0)
		entry["physical_qty"] += qty
		entry["physical_weight"] += qty * factor if factor else weight
	return totals


def build_comparison(system_rows, physical, items, tolerances):
	"""One row per item, whatever its number of batches: every item in the system stock and every
	item counted. An item nobody counted has no difference (it is "Not Counted", not missing)."""
	system = {}
	for row in system_rows:
		system[row.get("item_code")] = system.get(row.get("item_code"), 0.0) + flt(
			row.get("qty")
		)

	out = []
	for item_code in sorted(
		{*system, *physical},
		key=lambda c: (cstr((items.get(c) or {}).get("item_group")), c),
	):
		details, counted = items.get(item_code) or {}, physical.get(item_code)
		uom = details.get("stock_uom")
		factor = GRAM_FACTORS.get(uom, 0)
		system_qty = flt(system.get(item_code), PRECISION)
		row = frappe._dict(
			item_code=item_code,
			item_name=details.get("item_name"),
			item_group=details.get("item_group"),
			stock_uom=uom,
			system_qty=system_qty,
			system_weight=flt(system_qty * factor, PRECISION),
			tolerance=tolerance_of(details.get("item_group"), tolerances),
			counted=0,
			physical_qty=0.0,
			physical_weight=0.0,
			difference_qty=0.0,
			difference_weight=0.0,
			status=NOT_COUNTED,
			likely_reason=None,
		)
		if counted:
			row.counted = 1
			row.physical_qty = flt(counted["physical_qty"], PRECISION)
			row.physical_weight = flt(counted["physical_weight"], PRECISION)
			row.difference_qty = flt(row.physical_qty - system_qty, PRECISION)
			row.difference_weight = (
				flt(row.physical_weight - row.system_weight, PRECISION)
				if factor
				else 0.0
			)
			row.status = difference_status(row.difference_qty, row.tolerance)
		out.append(row)
	return out


def tolerance_of(item_group, tolerances):
	return abs(
		flt(
			tolerances.get(TOLERANCE_FIELDS.get(item_group, OTHER_TOLERANCE)), PRECISION
		)
	)


def difference_status(difference, tolerance):
	if not flt(difference, PRECISION):
		return MATCHED
	if abs(flt(difference, PRECISION)) <= flt(tolerance, PRECISION):
		return WITHIN
	return EXCESS if difference > 0 else SHORTAGE


def purity_difference(rows, touch, purities):
	"""The differences per Item Group and purity (Metal Touch: 22KT, 24KT, ...) and UOM, excess and
	shortage apart, with their pure (24KT) weight. Items without a purity have an empty one."""
	totals = {}
	for row in rows:
		difference = flt(row.get("difference_qty"), PRECISION)
		if not difference:
			continue
		group = cstr(row.get("item_group"))
		purity = "" if group in NO_PURE_WEIGHT_GROUPS else touch.get(row.item_code, "")
		entry = totals.setdefault(
			(group, purity, cstr(row.get("stock_uom"))),
			[0.0, 0.0, Decimal(0), Decimal(0)],
		)
		pure = (
			pure_weight_exact(difference, purities[row.item_code])
			if row.item_code in purities
			else Decimal(0)
		)
		side = 0 if difference > 0 else 1
		entry[side] += abs(difference)
		entry[side + 2] += abs(pure)
	return [
		{
			"item_group": group or None,
			"purity": purity,
			"uom": uom or None,
			"positive_difference_qty": flt(over, PRECISION),
			"negative_difference_qty": flt(short, PRECISION),
			"pure_positive_difference_qty": truncate_pure_weight(pure_over),
			"pure_negative_difference_qty": truncate_pure_weight(pure_short),
		}
		for (group, purity, uom), (over, short, pure_over, pure_short) in sorted(
			totals.items()
		)
	]


def _metal_touch(item_codes):
	if not item_codes:
		return {}
	return {
		row.parent: cstr(row.attribute_value).strip()
		for row in frappe.get_all(
			"Item Variant Attribute",
			filters={"parent": ["in", item_codes], "attribute": PURITY_ATTRIBUTE},
			fields=["parent", "attribute_value"],
			order_by=None,
		)
	}


# ------------------------------------------------------------------------------------------------
# The document
# ------------------------------------------------------------------------------------------------


class DailyStockReconciliation(Document):
	# --- buttons --------------------------------------------------------------------------------

	@frappe.whitelist()
	def get_warehouse_wise_stock(self):
		"""Fill the document (not saved yet) with the warehouse's system stock."""
		self.check_permission("create" if self.is_new() else "write")
		self._check_draft()
		self.validate_header()
		self.set_department()
		self.load_system_stock()
		self.set_summaries()
		if not self.items:
			frappe.msgprint(
				_("No stock in {0} on {1}.").format(
					frappe.bold(self.warehouse),
					frappe.format(self.posting_date, "Date"),
				)
			)

	# --- lifecycle ------------------------------------------------------------------------------

	def validate(self):
		old = self.get_doc_before_save()
		if old and (self.docstatus == 1 or old.workflow_state not in (None, "", DRAFT)):
			# Waiting for approval, or being submitted: only the state may change.
			self.check_nothing_changed(old)
			return
		self.validate_header()
		self.set_department()
		self.validate_chosen_count()
		for field in APPROVAL_FIELDS:
			self.set(field, None)
		self.set_system_stock(old)
		self.set_physical_side(old)
		self.set_summaries()

	def before_save(self):
		self.validate_approval()

	def before_submit(self):
		self.check_ready()
		self.validate_approval()  # Frappe does not run before_save on a submit

	def check_ready(self):
		"""Something was fetched and counted, and the figures are what the counts say now."""
		if not self.items:
			frappe.throw(
				_("Click Get Warehouse Wise Stock first."), title=_("No Stock Fetched")
			)
		if not any(row.counted for row in self.stock_comparison):
			frappe.throw(
				_(
					"Choose an existing Physical Stock Reconciliation, then click Get Physical Recon."
				),
				title=_("Nothing Counted"),
			)
		self.check_count_is_current()

	def on_cancel(self):
		"""The counts keep their status. They are only freed (before Frappe's back-link check), so that
		a new daily check can use them; the comment keeps which ones belonged here."""
		counts = self.physical_documents()
		for name in counts:
			frappe.db.set_value(PHYSICAL, name, "daily_stock_reconciliation", None)
		if counts:
			self.add_comment(
				"Info",
				_("Counts of this cancelled check: {0}").format(", ".join(counts)),
			)

	def on_update(self):
		self.link_chosen_count()
		self.notify_approvers()

	# --- header and system stock ----------------------------------------------------------------

	def _check_draft(self):
		if self.docstatus != 0 or self.workflow_state not in (None, "", DRAFT):
			frappe.throw(
				_("{0} is {1}. It can be changed only in Draft.").format(
					self.name, _(self.workflow_state or SUBMITTED)
				)
			)

	def validate_header(self):
		for field in HEADER_FIELDS:
			if not self.get(field):
				frappe.throw(
					_("Select the {0} first.").format(_(self.meta.get_label(field)))
				)
		if getdate(self.posting_date) > getdate(nowdate()):
			frappe.throw(_("Reconciliation Date can't be in the future."))
		frappe.has_permission("Warehouse", "read", doc=self.warehouse, throw=True)
		warehouse = frappe.db.get_value(
			"Warehouse", self.warehouse, ["is_group", "company"], as_dict=True
		)
		if warehouse.is_group:
			frappe.throw(
				_("{0} is a group. Choose a warehouse under it.").format(
					frappe.bold(self.warehouse)
				)
			)
		if warehouse.company != self.company:
			frappe.throw(
				_("Warehouse {0} does not belong to {1}.").format(
					frappe.bold(self.warehouse), self.company
				)
			)

	def set_department(self):
		if frappe.get_meta("Warehouse").has_field("department"):
			self.department = frappe.db.get_value(
				"Warehouse", self.warehouse, "department"
			)

	def header_changed(self, old):
		return bool(old) and any(
			cstr(old.get(f)) != cstr(self.get(f)) for f in HEADER_FIELDS
		)

	def load_system_stock(self):
		self.stock_fetched_on = now_datetime()
		self.set("items", get_system_stock(self.warehouse, self.posting_date))

	def set_system_stock(self, old):
		"""The rows are read from the ledger again whenever they are not the saved ones: a new or
		re-fetched document, or a changed header. What the browser sent is never stored."""
		if (
			old
			and not self.header_changed(old)
			and _stock_key(old.items) == _stock_key(self.items)
			and get_datetime(old.stock_fetched_on)
			== get_datetime(self.stock_fetched_on)
		):
			return
		if not self.items:
			self.stock_fetched_on = None
			return
		shown = _stock_key(self.items)
		self.load_system_stock()
		if _stock_key(self.items) != shown:
			frappe.msgprint(
				_("Stock moved since it was fetched. The latest stock is saved."),
				indicator="orange",
				alert=True,
			)

	# --- physical side --------------------------------------------------------------------------

	def validate_chosen_count(self):
		"""The count chosen here exists already; it must be of this warehouse and date, and free."""
		name = self.physical_stock_reconciliation
		if not name:
			return
		count = frappe.get_doc(PHYSICAL, name)
		count.check_permission("read")
		warehouses = {count.set_warehouse, *(row.warehouse for row in count.items)} - {
			None,
			"",
		}
		problem = None
		if count.docstatus == 2:
			problem = _("it is cancelled")
		elif count.get("stock_reconcillation"):
			problem = _("it belongs to {0}").format(count.stock_reconcillation)
		elif count.get("daily_stock_reconciliation") not in (None, "", self.name):
			problem = _("it belongs to {0}").format(count.daily_stock_reconciliation)
		elif count.company != self.company or warehouses != {self.warehouse}:
			problem = _("it is not a count of {0}").format(self.warehouse)
		elif getdate(count.posting_date) != getdate(self.posting_date):
			problem = _("its date is {0}").format(
				frappe.format(count.posting_date, "Date")
			)
		if problem:
			frappe.throw(
				_("{0} can't be used: {1}.").format(frappe.bold(name), problem),
				title=_("Choose Another Count"),
			)

	def link_chosen_count(self):
		"""Write this check's ID on the chosen count (and take it off the one chosen before). The count
		itself is never created, saved or submitted from here."""
		old = self.get_doc_before_save()
		chosen = self.physical_stock_reconciliation
		before = old.physical_stock_reconciliation if old else None
		if self.header_changed(old):
			self.free_counts_of_old_header()
		elif before and before != chosen:
			frappe.db.set_value(PHYSICAL, before, "daily_stock_reconciliation", None)
		if not chosen or before == chosen:
			return
		count = frappe.get_doc(PHYSICAL, chosen)
		if count.daily_stock_reconciliation != self.name:
			count.db_set("daily_stock_reconciliation", self.name)
		self.tick_counted_rows(count)

	def free_counts_of_old_header(self):
		"""The counts linked so far are of another warehouse, date or company. One linked from its own
		form is not named on this check, so all of them are looked up."""
		freed = [
			name
			for name in self.physical_documents()
			if name != self.physical_stock_reconciliation
		]
		for name in freed:
			frappe.db.set_value(PHYSICAL, name, "daily_stock_reconciliation", None)
		if freed:
			frappe.msgprint(
				_(
					"{0} was counted for the earlier company, warehouse or date, so it no longer belongs to this check. Its status is unchanged. Choose a count of {1}."
				).format(frappe.bold(", ".join(freed)), frappe.bold(self.warehouse)),
				title=_("Choose Another Count"),
				indicator="orange",
			)

	def tick_counted_rows(self, count):
		"""A count made without a daily check has no Counted ticks (the box is hidden there): what it
		lists was counted, and 0 means none was found. A count that has ticks was made for a daily
		check, where a row without one is an item nobody counted."""
		rows = [row for row in count.items if row.item_code]
		has_ticks = any(cint(row.counted) for row in rows)
		found = {row.item_code for row in rows if flt(row.qty) or flt(row.gross_weight)}
		zero = []
		for row in rows:
			filled = flt(row.qty) or flt(row.gross_weight)
			if cint(row.counted) or (has_ticks and not filled):
				continue
			row.db_set("counted", 1, update_modified=False)
			if row.item_code not in found and row.item_code not in zero:
				zero.append(row.item_code)
		if not zero:
			return
		more = len(zero) - MAX_MESSAGE_ITEMS
		names = ", ".join(zero[:MAX_MESSAGE_ITEMS]) + (
			" " + _("and {0} more").format(more) if more > 0 else ""
		)
		frappe.msgprint(
			_(
				"{0} has quantity 0 for these items, so they are counted as zero: {1}"
			).format(frappe.bold(count.name), escape_html(names))
			+ "<br><br>"
			+ (
				_(
					"If one was not counted, untick Counted on its row there, then click Get Physical Recon."
				)
				if count.docstatus == 0
				else _("If one was not counted, choose another count.")
			),
			title=_("Counted as Zero"),
			indicator="orange",
		)

	def physical_documents(self, docstatus=None):
		filters = {"daily_stock_reconciliation": self.name}
		filters["docstatus"] = ["!=", 2] if docstatus is None else docstatus
		return frappe.get_all(
			PHYSICAL, filters=filters, pluck="name", order_by="name asc"
		)

	def counted_now(self):
		"""``{item_code: totals}`` of what the linked Physical Stock Reconciliations say now."""
		names = self.physical_documents()
		if not names:
			return {}
		rows = frappe.get_all(
			"Child Stock Reconcilation Item",
			filters={"parenttype": PHYSICAL, "parent": ["in", names], "counted": 1},
			fields=["item_code", "qty", "gross_weight", "counted"],
		)
		return physical_totals(
			rows, bulk_map("Item", [r.item_code for r in rows], ["stock_uom"])
		)

	def set_physical_side(self, old):
		"""Compare the system stock with the counts. The counts are read by Get Physical Recon only
		(``flags.get_physical_recon``); any other save keeps the figures already saved, unless they are
		those of another warehouse, date or company."""
		if self.header_changed(old):
			old = None
		if self.flags.get_physical_recon:
			physical = self.counted_now()
		else:
			physical = {
				row.item_code: {
					"counted": 1,
					"physical_qty": row.physical_qty,
					"physical_weight": row.physical_weight,
				}
				for row in (old.stock_comparison if old else [])
				if row.counted
			}
		items = bulk_map(
			"Item",
			[r.item_code for r in self.items] + list(physical),
			["item_name", "item_group", "stock_uom"],
		)
		before = [
			(r.item_code, flt(r.difference_qty, PRECISION))
			for r in (old.stock_comparison if old else [])
			if r.difference_qty
		]
		rows = build_comparison(self.items, physical, items, self.tolerances())
		self.warn_stock_changed_after_count(old, rows)
		if self.flags.get_physical_recon or before != [
			(r.item_code, r.difference_qty) for r in rows if r.difference_qty
		]:
			reasons, trail = find_reasons(self, rows)
			self.set("mismatch_trail", trail)
		else:
			reasons = {
				row.item_code: row.likely_reason
				for row in (old.stock_comparison if old else [])
			}
			self.set("mismatch_trail", old.mismatch_trail if old else [])
		for row in rows:
			row.likely_reason = (
				reasons.get(row.item_code) if row.difference_qty else None
			)
		self.set("stock_comparison", rows)

	def warn_stock_changed_after_count(self, old, rows):
		"""The stock was fetched again: the count is older than the stock it is now compared with."""
		counted = {
			r.item_code: flt(r.system_qty, PRECISION)
			for r in (old.stock_comparison if old else [])
			if r.counted
		}
		moved = [
			f"{escape_html(r.item_code)}: {counted[r.item_code]:.{PRECISION}f} &rarr; "
			f"{r.system_qty:.{PRECISION}f} {escape_html(r.stock_uom or '')}"
			for r in rows
			if r.item_code in counted and counted[r.item_code] != r.system_qty
		]
		if not moved:
			return
		if len(moved) > MAX_MESSAGE_ITEMS:
			moved[MAX_MESSAGE_ITEMS:] = [
				_("... and {0} more items in Stock Comparison.").format(
					len(moved) - MAX_MESSAGE_ITEMS
				)
			]
		frappe.msgprint(
			_(
				"The system stock of these items changed after they were counted. Count them again, or check what moved."
			)
			+ "<br><br>"
			+ "<br>".join(moved),
			title=_("Stock Changed After the Count"),
			indicator="orange",
		)

	def tolerances(self):
		fields = [
			f
			for f in {*TOLERANCE_FIELDS.values(), OTHER_TOLERANCE}
			if frappe.db.has_column("Company", f)
		]
		return (
			frappe.db.get_value("Company", self.company, fields, as_dict=True)
			if fields
			else None
		) or {}

	def check_count_is_current(self):
		"""Refuse to submit figures that are not what the counts say now."""
		saved = {
			r.item_code: (
				flt(r.physical_qty, PRECISION),
				flt(r.physical_weight, PRECISION),
			)
			for r in self.stock_comparison
			if r.counted
		}
		now = {
			code: (
				flt(t["physical_qty"], PRECISION),
				flt(t["physical_weight"], PRECISION),
			)
			for code, t in self.counted_now().items()
		}
		if saved != now:
			frappe.throw(
				_(
					"The Physical Stock Reconciliation changed after Get Physical Recon. Bring it back to Draft, click Get Physical Recon and check again."
				),
				title=_("Count Changed"),
			)

	# --- summaries ------------------------------------------------------------------------------

	def set_summaries(self):
		rows = self.stock_comparison
		codes = sorted({r.item_code for r in [*self.items, *rows]})
		purities = purity_items(codes)
		for row in self.items:
			row.pure_weight = (
				pure_weight(row.qty, purities[row.item_code])
				if row.item_code in purities
				else 0.0
			)
		summary, self.grand_total_gram = build_item_group_summary(self.items, purities)
		self.set("item_group_summary", summary)
		self.set(
			"purity_difference", purity_difference(rows, _metal_touch(codes), purities)
		)

		weights = [flt(r.difference_weight, PRECISION) for r in rows]
		self.excess_weight = flt(sum(w for w in weights if w > 0), PRECISION)
		self.shortage_weight = flt(-sum(w for w in weights if w < 0), PRECISION)
		counting_started = any(r.counted for r in rows)
		self.items_not_counted = sum(1 for r in rows if not r.counted)
		self.approval_required = int(
			counting_started and any(r.status in (EXCESS, SHORTAGE) for r in rows)
		)
		self.mismatch_message = self.build_message() if counting_started else None

	def build_message(self):
		rows = [r for r in self.stock_comparison if flt(r.difference_qty)]
		if not rows and not self.items_not_counted:
			return _("All {0} items match.").format(len(self.stock_comparison))
		lines = []
		for row in sorted(
			rows, key=lambda r: (r.status == WITHIN, -abs(flt(r.difference_qty)))
		)[:MAX_MESSAGE_ITEMS]:
			side = _("excess") if row.difference_qty > 0 else _("short")
			quantity = (
				f"{abs(row.difference_qty):.{PRECISION}f} {row.stock_uom or ''}".strip()
			)
			within = f" ({_('within tolerance')})" if row.status == WITHIN else ""
			lines.append(
				f"{row.item_code}: {side} {quantity}{within}. {row.likely_reason or ''}".strip()
			)
		if len(rows) > MAX_MESSAGE_ITEMS:
			lines.append(
				_("... and {0} more items in Stock Comparison.").format(
					len(rows) - MAX_MESSAGE_ITEMS
				)
			)
		if self.items_not_counted:
			names = [r.item_code for r in self.stock_comparison if not r.counted]
			more = len(names) - MAX_MESSAGE_ITEMS
			lines.append(
				_("Not counted ({0}): {1}").format(
					len(names), ", ".join(names[:MAX_MESSAGE_ITEMS])
				)
				+ (" " + _("and {0} more").format(more) if more > 0 else "")
			)
		return "\n".join(lines)

	# --- approval -------------------------------------------------------------------------------

	def check_nothing_changed(self, old):
		"""While it waits for approval, and on submit, the document is what was sent."""

		def picture(doc):
			return (
				[
					cstr(doc.get(f))
					for f in (
						*HEADER_FIELDS,
						*APPROVAL_FIELDS,
						"physical_stock_reconciliation",
						"explanation",
						"mismatch_message",
					)
				],
				_stock_key(doc.items),
				sorted(
					(
						r.item_code,
						flt(r.system_qty, PRECISION),
						flt(r.physical_qty, PRECISION),
						flt(r.difference_qty, PRECISION),
						cint(r.counted),
						cstr(r.status),
						cstr(r.likely_reason),
					)
					for r in doc.stock_comparison
				),
				[
					(
						cstr(r.item_code),
						cstr(r.source),
						cstr(r.voucher_no),
						flt(r.qty, PRECISION),
					)
					for r in doc.mismatch_trail
				],
				cint(doc.approval_required),
			)

		if picture(self) != picture(old):
			frappe.throw(
				_(
					"{0} is {1}: its figures can't be changed. Use Send Back to return it to Draft."
				).format(frappe.bold(self.name), _(old.workflow_state or DRAFT)),
				title=_("Locked for Approval"),
			)

	def validate_approval(self):
		"""Record who sent and who approved, and refuse a submit that skipped the approval."""
		old = self.get_doc_before_save()
		before = (old.workflow_state if old else None) or DRAFT
		after = self.workflow_state or DRAFT
		if before == DRAFT and after == PENDING_CHIEF:
			self.check_ready()
			if not self.approval_required:
				frappe.throw(
					_(
						"No counted item is above tolerance. Submit it, no approval is needed."
					)
				)
			if not cstr(self.explanation).strip():
				frappe.throw(
					_(
						"Fill Explanation for Approval: what was checked and what you think happened."
					),
					title=_("Explanation Missing"),
				)
			self.sent_for_approval_by, self.sent_for_approval_on = (
				frappe.session.user,
				now_datetime(),
			)
		elif before == PENDING_CHIEF and self.docstatus == 1:
			self.check_approver()
			self.chief_approved_by, self.chief_approved_on = (
				frappe.session.user,
				now_datetime(),
			)
		elif before != DRAFT and after == DRAFT:
			for field in APPROVAL_FIELDS:
				self.set(field, None)

		if (
			self.docstatus == 1
			and self.approval_required
			and not self.chief_approved_by
		):
			frappe.throw(
				_(
					"The difference is above tolerance, so it needs the {0}. Use Send For Approval."
				).format(_(CHIEF_ROLE)),
				title=_("Approval Required"),
			)

	def check_approver(self):
		"""The approver is a Chief of Production who did not raise or count this check."""
		user = frappe.session.user
		if user == "Administrator":
			return
		if CHIEF_ROLE not in frappe.get_roles(user):
			frappe.throw(
				_("Only a {0} can approve this.").format(_(CHIEF_ROLE)),
				frappe.PermissionError,
			)
		counted_by = frappe.get_all(
			PHYSICAL,
			filters={"daily_stock_reconciliation": self.name, "docstatus": ["!=", 2]},
			fields=["owner", "modified_by"],
		)
		if user in {
			self.owner,
			self.sent_for_approval_by,
			*(u for c in counted_by for u in (c.owner, c.modified_by)),
		}:
			frappe.throw(
				_("You counted or raised this check, so someone else must approve it."),
				title=_("Own Check"),
			)

	def notify_approvers(self):
		"""Tell the Chief of Production (bell notification) that a check waits for approval."""
		old = self.get_doc_before_save()
		state = self.workflow_state
		if (
			self.docstatus != 0
			or state != PENDING_CHIEF
			or (old and old.workflow_state == state)
		):
			return
		users = [u for u in get_users_with_role(CHIEF_ROLE) if u != frappe.session.user]
		if not users:
			frappe.msgprint(
				_(
					"No user has the role {0}, so nobody was notified. Ask the System Manager to give it."
				).format(_(CHIEF_ROLE)),
				indicator="orange",
			)
			return
		enqueue_create_notification(
			users,
			{
				"type": "Alert",
				"document_type": DAILY,
				"document_name": self.name,
				"from_user": frappe.session.user,
				"subject": _(
					"Daily stock check {0} of {1} needs your approval: excess {2} g, shortage {3} g"
				).format(
					self.name,
					self.warehouse,
					f"{flt(self.excess_weight):.3f}",
					f"{flt(self.shortage_weight):.3f}",
				),
				"email_content": "<br>".join(
					escape_html(line)
					for line in cstr(self.mismatch_message).split("\n")
				),
			},
		)


@frappe.whitelist()
def get_physical_recon(name):
	"""Bring the counts of the linked Physical Stock Reconciliations into Stock Comparison, find the
	reason of every difference, and save."""
	doc = frappe.get_doc(DAILY, name)
	doc.check_permission("write")
	doc._check_draft()
	counts = doc.physical_documents()
	if not counts:
		frappe.throw(
			_("Choose an existing Physical Stock Reconciliation first."),
			title=_("Nothing Counted"),
		)
	doc.flags.get_physical_recon = True
	doc.save()
	return {
		"counts": counts,
		"counted": any(row.counted for row in doc.stock_comparison),
		"message": doc.mismatch_message,
		"approval_required": doc.approval_required,
		"not_counted": doc.items_not_counted,
	}
