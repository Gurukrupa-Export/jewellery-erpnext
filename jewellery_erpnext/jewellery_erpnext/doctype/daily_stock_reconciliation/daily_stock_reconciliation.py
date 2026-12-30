# Copyright (c) 2026, Nirali and contributors
# For license information, please see license.txt

"""Daily Stock Reconciliation: the physical stock of a warehouse checked against ERPNext.

A record only. It is a plain Document (not ERPNext's StockController): it has no stock or
accounting code, so saving, submitting or cancelling it never writes a Stock Ledger Entry, a GL
Entry, a Bin or a valuation.

One check covers items, or the work orders of a department (``check_type``; ``work_orders.py``). What a
department may fetch is set in its master (``department_options``).

    Fetch Items from Warehouse   the system stock, batch-wise (``items``), of all or some items, as on
                                 the Stock Reconciliation
    Stock Comparison             item-wise. The physical side is typed or uploaded here, or comes from
                                 an existing Physical Stock Reconciliation with Get Physical Reconciliation
    Get Work Orders              the department's work orders and their gross weight (``work_orders``),
                                 counted in the same two ways
    mismatch_trail             why an item differs: work orders, entries, reservations, MOP Logs

A count is never created from here: the user chooses an existing Physical Stock Reconciliation. From
then on it follows this check, as a count follows its Stock Reconciliation: it shows the same state, is
fixed while the check waits for approval, and is submitted and cancelled together with it.

Everything the user reviews is worked out on the server: the system stock is read again when the
rows sent differ from the saved ones (they only say which items to check), and once a Physical Stock
Reconciliation is linked, the physical figures are taken only from it. ``approval_required`` says that a
counted item is above tolerance; items nobody counted are only shown. What happens then, and who submits
and approves, is set in the Workflow (``workflow_roles``), not here.
"""

from decimal import Decimal

import frappe
from frappe import _
from frappe.desk.doctype.notification_log.notification_log import (
	enqueue_create_notification,
)
from frappe.model.document import Document
from frappe.model.workflow import set_workflow_state_on_action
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
	CHILD_STATUS_FIELD,
	GRAM_FACTORS,
	NO_PURE_WEIGHT_GROUPS,
	PRECISION,
	PURITY_ATTRIBUTE,
	_as_list,
	build_item_group_summary,
	pure_weight,
	pure_weight_exact,
	purity_items,
	reconciliation_status,
	refuse_pending_transit,
	truncate_pure_weight,
)
from jewellery_erpnext.jewellery_erpnext.doctype.daily_stock_reconciliation import (
	work_orders as wo,
)
from jewellery_erpnext.jewellery_erpnext.doctype.daily_stock_reconciliation import (
	workflow_roles as wr,
)
from jewellery_erpnext.jewellery_erpnext.doctype.daily_stock_reconciliation.mismatch_trail import (
	find_reasons,
	warehouses_of,
)
from jewellery_erpnext.jewellery_erpnext.doctype.physical_stock_reconciliation.physical_stock_reconciliation import (
	check_pieces,
	match_qty_and_weight,
	people_of,
	people_text,
)
from jewellery_erpnext.jewellery_erpnext.stock_recon_window import (
	validate_daily_check_within_window,
)
from jewellery_erpnext.utils import bulk_map

DAILY = "Daily Stock Reconciliation"
PHYSICAL = "Physical Stock Reconciliation"

# Workflow states (patches.create_daily_stock_reconciliation_workflow). A draft check in any other state
# waits for approval, whatever the Workflow calls it.
DRAFT = wr.DRAFT
SUBMITTED = "Submitted"

# ``count_source``: where the physical figures come from.
TYPED = "Stock Comparison"

NOT_COUNTED, MATCHED, WITHIN, POSITIVE, NEGATIVE = (
	"Not Counted",
	"Matched",
	"Within Tolerance",
	"Positive",
	"Negative",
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
WORK_ORDER_TOLERANCE = "custom_daily_stock_work_order_tolerance"

# What a department may fetch: fields of its master (patches.add_department_daily_stock_options).
FROM_WAREHOUSE = "custom_daily_stock_from_warehouse"
WAREHOUSE_TYPES = {
	"custom_daily_stock_raw_material": "Raw Material",
	"custom_daily_stock_reserve": "Reserve",
	"custom_daily_stock_scrap": "Scrap",
}
FROM_WORK_ORDERS = "custom_daily_stock_work_orders"
WORK_ORDER_TYPES = {
	"custom_daily_stock_department_work_order": wo.DEPARTMENT_WORK_ORDER,
	"custom_daily_stock_employee_work_order": wo.EMPLOYEE_WORK_ORDER,
}
FROM_EMPLOYEES = "custom_daily_stock_from_employees"

HEADER_FIELDS = ("company", "posting_date", "warehouse")
WORK_ORDER_HEADER_FIELDS = ("company", "posting_date", "department", "check_type")
NEEDS_APPROVAL = (POSITIVE, NEGATIVE, wo.NOT_IN_LIST)
APPROVAL_FIELDS = (
	"sent_for_approval_by",
	"sent_for_approval_on",
	"chief_approved_by",
	"chief_approved_on",
)
MAX_MESSAGE_ITEMS = 20
ANSWER_FIELDS = ("certainty", "reason", "explanation", "what_to_do")


# ------------------------------------------------------------------------------------------------
# Who checks what
# ------------------------------------------------------------------------------------------------


@frappe.whitelist()
def department_options(department=None):
	"""What the Department master allows: the warehouse types, the work order types and the employee
	warehouses. Nothing until it is ticked there."""
	fields = [
		FROM_WAREHOUSE,
		*WAREHOUSE_TYPES,
		FROM_WORK_ORDERS,
		*WORK_ORDER_TYPES,
		FROM_EMPLOYEES,
	]
	ticked = (
		frappe.db.get_value("Department", department, fields, as_dict=True)
		if department
		else None
	) or {}

	def allowed(button, types):
		return [
			name
			for field, name in types.items()
			if cint(ticked.get(button)) and cint(ticked.get(field))
		]

	return {
		"warehouse_types": allowed(FROM_WAREHOUSE, WAREHOUSE_TYPES),
		"work_order_types": allowed(FROM_WORK_ORDERS, WORK_ORDER_TYPES),
		"employee_warehouses": cint(ticked.get(FROM_EMPLOYEES)),
	}


@frappe.whitelist()
def my_department():
	"""The department (and its company) in the user's own active Employee record."""
	department = frappe.db.get_value(
		"Employee", {"user_id": frappe.session.user, "status": "Active"}, "department"
	)
	return {
		"department": department,
		"company": frappe.db.get_value("Department", department, "company")
		if department
		else None,
	}


@frappe.whitelist()
def work_order_exists(name):
	"""For the scan field: who counts stock may not be allowed to open work orders."""
	frappe.has_permission(DAILY, "write", throw=True)
	return bool(frappe.db.exists("Manufacturing Work Order", {"name": cstr(name)}))


def chooses_department():
	return "System Manager" in frappe.get_roles()


# ------------------------------------------------------------------------------------------------
# System stock
# ------------------------------------------------------------------------------------------------


def get_system_stock(warehouses, posting_date):
	"""``[{item_code, item_name, item_group, stock_uom, warehouse, batch_no, qty}]`` held by
	``warehouses`` at the end of ``posting_date`` (for today: now), one row per batch, one per item
	without batches.

	The same figures as ERPNext's Stock Reconciliation "Fetch Items from Warehouse", which runs its
	whole Batch-Wise Balance report for that (~200 s on a big ledger). Here the warehouse's own Bins
	lead to the ledger rows of only those items (``item_code, warehouse, posting_datetime`` index):
	under a second for the biggest warehouses."""
	day_end = f"{getdate(posting_date)} 23:59:59"
	if not warehouses:
		return []
	values = {"warehouses": tuple(warehouses), "day_end": day_end}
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
		select item_code, item_name, item_group, stock_uom, warehouse, batch_no, sum(qty) as qty
		from (
			select item.name as item_code, item.item_name, item.item_group, item.stock_uom, bin.warehouse, entry.batch_no, entry.qty
			{items}
			straight_join `tabSerial and Batch Entry` entry on entry.parent = sle.serial_and_batch_bundle
			where bin.warehouse in %(warehouses)s and item.has_batch_no = 1 and ifnull(entry.batch_no, '') != ''
			union all
			select item.name, item.item_name, item.item_group, item.stock_uom, bin.warehouse, sle.batch_no, sle.actual_qty
			{items}
			where bin.warehouse in %(warehouses)s and item.has_batch_no = 1
				and ifnull(sle.batch_no, '') != '' and ifnull(sle.serial_and_batch_bundle, '') = ''
		) moves
		group by item_code, warehouse, batch_no
		""",
		values,
		as_dict=True,
	)
	# An item without batches: the balance after its last ledger row (a Stock Reconciliation row
	# carries the new balance, not the change, so summing the changes would be wrong).
	others = frappe.db.sql(
		f"""
		select item_code, item_name, item_group, stock_uom, warehouse, null as batch_no, qty
		from (
			select item.name as item_code, item.item_name, item.item_group, item.stock_uom, bin.warehouse,
				sle.qty_after_transaction as qty,
				row_number() over (partition by item.name, bin.warehouse order by sle.posting_datetime desc, sle.creation desc) as newest
			{items}
			where bin.warehouse in %(warehouses)s and item.has_batch_no = 0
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
	return sorted(rows, key=_stock_order)


def _stock_order(row):
	return (
		cstr(row.item_group),
		row.item_code,
		cstr(row.warehouse),
		cstr(row.batch_no),
	)


def empty_stock_rows(warehouses, item_codes=None):
	"""One row of quantity 0 per item of ``item_codes`` (else per item with a Bin), so that an item
	ERPNext has nothing of can be counted too. In the warehouse that last held it, else the first."""
	filters = {"warehouse": ["in", warehouses]}
	if item_codes is not None:
		filters["item_code"] = ["in", list(item_codes)]
	held = dict(
		frappe.get_all(
			"Bin",
			filters=filters,
			fields=["item_code", "warehouse"],
			order_by="warehouse desc",
			as_list=True,
		)
	)
	codes = held if item_codes is None else item_codes
	items = bulk_map(
		"Item",
		list(codes),
		[
			"item_name",
			"item_group",
			"stock_uom",
			"disabled",
			"is_stock_item",
			"has_variants",
		],
	)
	rows = []
	for code in codes:
		item = items.get(code) or {}
		usable = (
			cint(item.get("is_stock_item"))
			and not cint(item.get("disabled"))
			and not cint(item.get("has_variants"))
		)
		if not usable and item_codes is None:
			continue
		if not usable:
			frappe.throw(
				_("{0} is not an active stock item, so it can't be checked.").format(
					frappe.bold(escape_html(code))
				),
				title=_("Item Not Found"),
			)
		rows.append(
			frappe._dict(
				item_code=code,
				item_name=item.get("item_name"),
				item_group=item.get("item_group"),
				stock_uom=item.get("stock_uom"),
				warehouse=held.get(code) or warehouses[0],
				batch_no=None,
				qty=0.0,
			)
		)
	return rows


def _stock_key(rows):
	return sorted(
		(
			cstr(r.get("item_code")),
			cstr(r.get("warehouse")),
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


def typed_counts(rows, saved, items):
	"""``physical_totals`` of what was typed or uploaded in Stock Comparison: one row per item. Quantity
	and weight follow the rule of the count's own form. ``saved``: ``{item_code: saved row}``."""
	totals = {}
	for row in rows:
		code = row.get("item_code")
		if not code:
			continue
		name, qty, weight = (
			frappe.bold(escape_html(code)),
			row.get("physical_qty"),
			row.get("physical_weight"),
		)
		if code in totals:
			frappe.throw(
				_("{0} is in Stock Comparison twice. Keep one row per item.").format(
					name
				),
				title=_("Item Repeated"),
			)
		if flt(qty) < 0 or flt(weight) < 0:
			frappe.throw(_("{0}: a counted quantity can't be negative.").format(name))
		factor = GRAM_FACTORS.get((items.get(code) or {}).get("stock_uom"))
		if factor:
			old = saved.get(code) or {}
			qty, weight = match_qty_and_weight(
				name,
				(qty, weight),
				(old.get("physical_qty"), old.get("physical_weight")) if old else None,
				factor,
			)
		elif code in items:
			check_pieces(name, qty, weight, items[code].get("stock_uom"))
		totals[code] = {
			"counted": int(bool(flt(qty) or flt(weight) or cint(row.get("counted")))),
			"physical_qty": flt(qty, PRECISION),
			"physical_weight": flt(flt(qty) * factor if factor else weight, PRECISION),
		}
	return {code: total for code, total in totals.items() if total["counted"]}


def write_on_count(name, values):
	"""The time moves, so a form of the count opened earlier can't save over them; who last changed the
	count stays: this is not counting."""
	frappe.db.set_value(
		PHYSICAL,
		name,
		values,
		modified_by=frappe.db.get_value(PHYSICAL, name, "modified_by"),
	)


def link_count(name, daily):
	"""Write a check's ID on a count, or clear it with the state the count showed."""
	values = {"daily_stock_reconciliation": daily}
	if not daily:
		values[CHILD_STATUS_FIELD] = None
	write_on_count(name, values)


def _physical_of(rows):
	"""``{item_code: totals}`` of the counted rows of a saved Stock Comparison."""
	return {
		row.item_code: {
			"counted": 1,
			"physical_qty": flt(row.physical_qty, PRECISION),
			"physical_weight": flt(row.physical_weight, PRECISION),
		}
		for row in rows
		if cint(row.counted)
	}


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


def summary_rows(rows, answers=None):
	"""What does not match, for reading: above tolerance first, the biggest difference first. A work
	order nobody found is listed when ERPNext says something about it. ``answers``: per item or work order,
	the columns of ``mismatch_trail.answer``."""
	out, answers = [], answers or {}
	for row in rows:
		work_order = row.get("manufacturing_work_order")
		difference = flt(
			row.get("difference_weight" if work_order else "difference_qty")
		)
		if (
			difference
			or row.get("status") == wo.NOT_IN_LIST
			or (work_order and row.get("likely_reason"))
		):
			out.append(
				{
					"subject": work_order or row.item_code,
					"difference": flt(difference, PRECISION),
					"stock_uom": "Gram" if work_order else row.get("stock_uom"),
					"status": row.status,
					# A check saved before the columns existed has only the text.
					**(
						answers.get(work_order or row.item_code)
						or {"explanation": row.get("likely_reason")}
					),
				}
			)
	return sorted(
		out,
		key=lambda r: (r["status"] not in NEEDS_APPROVAL, -abs(r["difference"])),
	)


def saved_answers(old):
	"""The answers of the check as last saved, for a save that changes no difference."""
	return {
		row.subject: {field: row.get(field) for field in ANSWER_FIELDS}
		for row in (old.get("mismatch_summary") if old else None) or []
	}


def tolerance_of(item_group, tolerances):
	return abs(
		flt(
			tolerances.get(TOLERANCE_FIELDS.get(item_group, OTHER_TOLERANCE)), PRECISION
		)
	)


def _shortened(codes):
	more = len(codes) - MAX_MESSAGE_ITEMS
	return ", ".join(codes[:MAX_MESSAGE_ITEMS]) + (
		" " + _("and {0} more").format(more) if more > 0 else ""
	)


def difference_status(difference, tolerance):
	if not flt(difference, PRECISION):
		return MATCHED
	if abs(flt(difference, PRECISION)) <= flt(tolerance, PRECISION):
		return WITHIN
	return POSITIVE if difference > 0 else NEGATIVE


def purity_difference(rows, touch, purities):
	"""The differences per Item Group and purity (Metal Touch: 22KT, 24KT, ...) and UOM, positive
	and negative apart, with their pure (24KT) weight. Items without a purity have an empty one."""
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
	def get_warehouse_wise_stock(
		self, warehouse=None, item_codes=None, select_all=1, ignore_empty_stock=1
	):
		"""Fill the document (not saved yet) with the system stock of ``warehouse``: every item, else
		``item_codes`` besides the items already in the table. Another warehouse starts afresh."""
		self.check_permission("create" if self.is_new() else "write")
		self._check_draft()
		chosen = _as_list(item_codes)
		self.switch_to(wo.ITEMS)
		if warehouse and warehouse != self.warehouse:
			self.warehouse, self.all_items = warehouse, 0
		if not cint(select_all) and not chosen:
			frappe.throw(_("Select at least one item, or tick Select All Items."))
		saved = self._saved() or self.amended_original()
		self.set_department(saved)
		self.validate_header()
		self.check_allowed()
		self.check_no_pending_transit()
		validate_daily_check_within_window(self.department)
		covered = warehouses_of(self.warehouse)
		self.set("items", [row for row in self.items if row.warehouse in covered])
		before = self.item_codes()
		if cint(select_all):
			self.all_items = 1
		self.load_system_stock(
			[*before, *chosen], include_empty=not cint(ignore_empty_stock)
		)
		self.drop_counts_of_another_header(saved)
		self.keep_typed_counts(None if self.header_changed(saved) else saved)
		self.set_summaries()
		now = self.item_codes()
		if not now:
			frappe.msgprint(
				_("No stock in {0} on {1}.").format(
					frappe.bold(self.warehouse),
					frappe.format(self.posting_date, "Date"),
				)
			)
		asked = now if cint(select_all) else chosen
		return {
			"added": len(set(now) - set(before)),
			"already": len(set(asked) & set(before)),
		}

	@frappe.whitelist()
	def get_work_orders(self, check_type):
		"""Fill the document (not saved yet) with the work orders of the department and their gross
		weight. Those of the other type, or items, are replaced; what was counted for this type stays."""
		self.check_permission("create" if self.is_new() else "write")
		self._check_draft()
		if check_type not in wo.OPERATION_STATUS:
			frappe.throw(_("Choose the type of work orders."))
		self.switch_to(check_type)
		saved = self._saved() or self.amended_original()
		self.set_department(saved)
		self.validate_header()
		self.check_allowed()
		self.check_no_pending_transit()
		validate_daily_check_within_window(self.department)
		self.drop_counts_of_another_header(saved)
		self.set(
			"work_orders",
			self.compare_work_orders(
				self.load_jobs(), wo.typed_work_orders(self.work_orders)
			),
		)
		self.set_summaries()
		found = sum(1 for row in self.work_orders if row.in_list)
		if not found:
			frappe.msgprint(
				_("No {0} in {1} now.").format(
					_(check_type), frappe.bold(self.department)
				)
			)
		return {"found": found}

	def is_work_order_check(self):
		return self.get("check_type") in wo.OPERATION_STATUS

	def switch_to(self, check_type):
		"""A check covers one type. What belongs to the other goes."""
		if (self.check_type or wo.ITEMS) == check_type:
			return
		self.check_type = check_type
		self.physical_stock_reconciliation = None
		self.stock_fetched_on = None
		self.clear_other_type()

	def clear_other_type(self):
		if self.is_work_order_check():
			self.warehouse = None
			self.employee_raw_material = self.all_items = self.items_left_out = 0
			for table in ("items", "stock_comparison"):
				self.set(table, [])
		else:
			self.set("work_orders", [])
		self.scan_work_order = None

	def _saved(self):
		"""The document as last saved; None for one never saved (a form gives it a temporary name)."""
		if self.name and frappe.db.exists(DAILY, self.name):
			return frappe.get_doc(DAILY, self.name)

	def amended_original(self):
		"""The cancelled check this new one amends: its figures and the people who counted them."""
		if self.amended_from:
			return frappe.get_doc(DAILY, self.amended_from)

	def keep_typed_counts(self, saved=None):
		"""The comparison rows shown until the save: the new stock beside what was entered so far, read
		as the save reads it. The save works everything out again."""
		items = bulk_map(
			"Item",
			[
				*self.item_codes(),
				*(row.item_code for row in self.stock_comparison if row.item_code),
			],
			["item_name", "item_group", "stock_uom"],
		)
		physical = (
			_physical_of(self.stock_comparison)
			if self.count_source == PHYSICAL
			else typed_counts(
				self.stock_comparison,
				{row.item_code: row for row in saved.stock_comparison} if saved else {},
				items,
			)
		)
		self.set(
			"stock_comparison",
			build_comparison(self.items, physical, items, self.tolerances()),
		)

	def item_codes(self):
		return list(dict.fromkeys(row.item_code for row in self.items if row.item_code))

	# --- lifecycle ------------------------------------------------------------------------------

	def validate(self):
		old = self.get_doc_before_save()
		if old and (self.docstatus == 1 or old.workflow_state not in (None, "", DRAFT)):
			# Waiting for approval, or being submitted: only the state may change.
			self.check_nothing_changed(old)
			if self.docstatus == 1 or self.workflow_state not in (None, "", DRAFT):
				self.check_no_pending_transit()  # Send Back stays possible
			return
		earlier = old or self.amended_original()
		self.set_department(old)
		self.clear_other_type()
		self.validate_header()
		if not earlier or self.header_changed(earlier):
			self.check_allowed()
		self.check_no_pending_transit()
		if self.fetched_or_counted_since(old):
			validate_daily_check_within_window(self.department)
		self.validate_chosen_count()
		for field in APPROVAL_FIELDS:
			self.set(field, None)
		if self.is_work_order_check():
			self.set_work_orders(earlier)
		else:
			self.set_system_stock(old)
			self.set_physical_side(earlier)
		self.set_summaries()

	def before_save(self):
		self.validate_approval()

	def before_submit(self):
		self.take_workflow_step()
		self.check_ready()
		self.validate_approval()  # Frappe does not run before_save on a submit

	def take_workflow_step(self):
		"""Frappe checks the role and the condition of a step only when the state changes, and a submit
		without the buttons of the Workflow (API, import) leaves it as it was. So it changes here, and
		Frappe's check, which runs next, refuses what the Workflow does not allow."""
		if workflow := self.meta.get_workflow():
			set_workflow_state_on_action(self, workflow, "submit")

	def check_ready(self):
		"""Something was fetched and counted, and the figures are what the counts say now."""
		of_work_orders = self.is_work_order_check()
		if not self.get("work_orders" if of_work_orders else "items"):
			frappe.throw(
				_("Click Get Work Orders first.")
				if of_work_orders
				else _("Click Fetch Items from Warehouse first."),
				title=_("Nothing Fetched"),
			)
		if not any(row.counted for row in self.compared()):
			frappe.throw(
				_(
					"Scan the work orders you find, or choose an existing Physical Stock Reconciliation and click Get Physical Reconciliation."
				)
				if of_work_orders
				else _(
					"Enter Physical Qty in Stock Comparison, or choose an existing Physical Stock Reconciliation and click Get Physical Reconciliation."
				),
				title=_("Nothing Counted"),
			)
		self.check_count_is_current()

	def insert(self, *args, **kwargs):
		"""An amended check starts without the count of the cancelled one: that is cancelled too, and
		Frappe refuses a link to it."""
		count = self.amended_from and self.physical_stock_reconciliation
		if count and frappe.db.get_value(PHYSICAL, count, "docstatus") == 2:
			self.physical_stock_reconciliation = None
		return super().insert(*args, **kwargs)

	def on_submit(self):
		"""Submit the draft counts of this check. One that fails stops the submit (same transaction)."""
		self.with_counts(
			0,
			"submit",
			_("Physical Stock Reconciliation {0} could not be submitted: {1}"),
			_("Physical Stock Reconciliation Not Submitted"),
		)

	def on_cancel(self):
		"""Cancel the submitted counts with the check (before Frappe's back-link check); one that fails
		stops the cancel. A count left in Draft by a check submitted before counts followed it is only
		freed. ``counted_by`` keeps who counted, for the check that amends this one."""
		self.keep_count_people()
		self.free_counts(self.physical_documents(docstatus=0))
		self.with_counts(
			1,
			"cancel",
			_("Physical Stock Reconciliation {0} could not be cancelled: {1}"),
			_("Physical Stock Reconciliation Not Cancelled"),
		)

	def with_counts(self, docstatus, action, message, title):
		"""Submit or cancel the counts in ``docstatus``. Who approves may only read them, so the right to
		do it comes from this check."""
		for name in self.physical_documents(docstatus=docstatus):
			count = frappe.get_doc(PHYSICAL, name)
			count.flags.ignore_permissions = True
			try:
				getattr(count, action)()
			except frappe.ValidationError as e:
				frappe.throw(message.format(frappe.bold(name), cstr(e)), title=title)

	def keep_count_people(self):
		if self.physical_documents():
			self.db_set(
				"counted_by",
				people_text([*cstr(self.counted_by).split("\n"), *self.count_people()]),
				update_modified=False,
			)

	def free_counts(self, counts):
		"""Take this check's ID off its counts, whose status stays. The comment keeps which they were."""
		for name in counts:
			link_count(name, None)
		if counts:
			self.add_comment(
				"Info",
				_("Counts of this cancelled check: {0}").format(", ".join(counts)),
			)

	def on_discard(self):
		"""Only a draft is discarded: its counts are free for another check."""
		self.keep_count_people()
		self.free_counts(self.physical_documents())

	def on_update(self):
		self.link_chosen_count()
		self.show_state_on_counts()
		self.notify_approvers()

	def show_state_on_counts(self):
		"""The linked counts show the state of this check (Draft, Send For Approval, ...)."""
		state = reconciliation_status(self.workflow_state, self.docstatus)
		for count in frappe.get_all(
			PHYSICAL,
			filters={"daily_stock_reconciliation": self.name, "docstatus": ["!=", 2]},
			fields=["name", CHILD_STATUS_FIELD],
		):
			if count.get(CHILD_STATUS_FIELD) != state:
				write_on_count(count.name, {CHILD_STATUS_FIELD: state})

	def save_version(self):
		"""Frappe sends the change history to everyone who may open the check, so the fields that need a
		permission level (the reasons) are left out of it."""
		before = self._doc_before_save
		# A new amendment is compared with the cancelled check: clear that one too.
		self._doc_before_save = before or self.amended_original()
		docs = [doc for doc in (self, self._doc_before_save) if doc]
		kept = [
			(row, df, row.get(df.fieldname))
			for doc in docs
			for row in (doc, *doc.stock_comparison, *doc.work_orders)
			for df in row.meta.get_high_permlevel_fields()
			if row.get(df.fieldname)
		]
		try:
			for row, df, _value in kept:
				row.__dict__[df.fieldname] = [] if df.fieldtype == "Table" else None
			super().save_version()
		finally:
			self._doc_before_save = before
			for row, df, value in kept:
				row.__dict__[df.fieldname] = value

	# --- header and system stock ----------------------------------------------------------------

	def _check_draft(self):
		if self.docstatus != 0 or self.workflow_state not in (None, "", DRAFT):
			frappe.throw(
				_("{0} is {1}. It can be changed only in Draft.").format(
					self.name, _(self.workflow_state or SUBMITTED)
				)
			)

	def validate_header(self):
		of_work_orders = self.is_work_order_check()
		for field in (
			"department",
			*(WORK_ORDER_HEADER_FIELDS if of_work_orders else HEADER_FIELDS),
		):
			if not self.get(field):
				frappe.throw(
					_("Select the {0} first.").format(_(self.meta.get_label(field)))
				)
		if getdate(self.posting_date) > getdate(nowdate()):
			frappe.throw(_("Reconciliation Date can't be in the future."))
		if of_work_orders:
			company = frappe.db.get_value("Department", self.department, "company")
			if company and company != self.company:
				frappe.throw(
					_("Department {0} does not belong to {1}.").format(
						frappe.bold(self.department), self.company
					)
				)
			return
		frappe.has_permission("Warehouse", "read", doc=self.warehouse, throw=True)
		warehouse = frappe.db.get_value(
			"Warehouse", self.warehouse, ["is_group", "company"], as_dict=True
		)
		if warehouse.company != self.company:
			frappe.throw(
				_("Warehouse {0} does not belong to {1}.").format(
					frappe.bold(self.warehouse), self.company
				)
			)
		department = self.department_of_warehouse()
		if department and department != self.department:
			frappe.throw(
				_("Warehouse {0} belongs to {1}, not {2}.").format(
					frappe.bold(self.warehouse), department, self.department
				),
				title=_("Different Department"),
			)
		if not warehouse.is_group:
			return
		children = warehouses_of(self.warehouse)
		if not children:
			frappe.throw(
				_("No employee warehouses are under {0}.").format(
					frappe.bold(self.warehouse)
				)
			)
		for child in children:
			frappe.has_permission("Warehouse", "read", doc=child, throw=True)

	def department_of_warehouse(self):
		"""The warehouse's department; a parent of employee warehouses names it in its own field."""
		meta = frappe.get_meta("Warehouse")
		fields = [
			f
			for f in ("department", "custom_parent_department_warehouse")
			if meta.has_field(f)
		]
		if not fields or not self.warehouse:
			return None
		found = (
			frappe.db.get_value("Warehouse", self.warehouse, fields, as_dict=True) or {}
		)
		return next((found[f] for f in fields if found.get(f)), None)

	def set_department(self, old=None):
		"""Chosen by a System Manager; one made without it (import, API) takes the warehouse's. Everybody
		else checks the department of their own Employee record. ``old``: the check as last saved, whose
		department stays whoever saves it."""
		if chooses_department():
			if not self.department:
				self.department = self.department_of_warehouse()
			return
		if old and old.department and old.department == self.department:
			return
		own = my_department()["department"]
		if not own:
			frappe.throw(
				_(
					"Your user has no active Employee record with a department, so you can't make a daily check. Ask HR to set it."
				),
				title=_("Department Missing"),
			)
		if self.department and self.department != own:
			frappe.throw(
				_("You can check only your own department, {0}.").format(
					frappe.bold(own)
				),
				title=_("Different Department"),
			)
		self.department = own

	def check_allowed(self):
		"""The Department master says what may be fetched. The form hides the rest; this refuses it."""
		options = department_options(self.department)
		if self.is_work_order_check():
			what, allowed = (
				_(self.check_type),
				self.check_type in options["work_order_types"],
			)
		else:
			warehouse = frappe.db.get_value(
				"Warehouse",
				self.warehouse,
				["is_group", "warehouse_type"],
				as_dict=True,
			)
			if warehouse.is_group:
				what, allowed = _("Employee Warehouse"), options["employee_warehouses"]
			else:
				what = _("{0} (type {1})").format(
					self.warehouse, _(warehouse.warehouse_type or "None")
				)
				allowed = warehouse.warehouse_type in options["warehouse_types"]
		if not allowed:
			frappe.throw(
				_(
					"{0} is not allowed for {1}. It is allowed in the Department master, section Stock Reconciliation."
				).format(frappe.bold(escape_html(what)), frappe.bold(self.department)),
				title=_("Not Allowed for This Department"),
			)

	def check_no_pending_transit(self):
		"""As on the Stock Reconciliation: neither the sender nor the receiver is checked while material
		between them is not received."""
		refuse_pending_transit(
			{self.department} - {None, ""},
			_(
				"The daily stock check of {0} can't be done now: this material was sent to or from it and is not received yet. Receive it first."
			).format(frappe.bold(self.department)),
		)

	def fetched_or_counted_since(self, old):
		"""This save brings stock or a count, not only a remark or another state."""

		def picture(doc):
			return (
				cstr(doc.department),
				DailyStockReconciliation.header_values(doc),
				_stock_key(doc.items),
				cstr(doc.stock_fetched_on)[:19],
				sorted(
					(
						cstr(r.get("item_code"))
						or cstr(r.get("manufacturing_work_order")),
						flt(r.get("physical_qty"), PRECISION),
						flt(r.get("physical_weight"), PRECISION),
						cint(r.get("counted")),
					)
					for r in [*doc.stock_comparison, *doc.work_orders]
				),
				cstr(doc.physical_stock_reconciliation),
			)

		return (
			not old
			or bool(self.flags.get_physical_recon)
			or picture(self) != picture(old)
		)

	def header_changed(self, old):
		return bool(
			old
		) and self.header_values() != DailyStockReconciliation.header_values(old)

	def header_values(self):
		of_work_orders = self.get("check_type") in wo.OPERATION_STATUS
		return [
			cstr(self.get(f))
			for f in (WORK_ORDER_HEADER_FIELDS if of_work_orders else HEADER_FIELDS)
		]

	def header_key(self):
		return " | ".join(self.header_values())

	def drop_counts_of_another_header(self, saved):
		"""A count belongs to the company, warehouse and date it was entered for (``counted_for``). What
		was entered for others goes; what was entered since the change stays, saved or not. Returns
		what it was entered for, when new figures were among those that went."""
		now = self.header_key()
		entered_for = self.counted_for or (saved or self).header_key()
		self.counted_for = now
		if entered_for != now:
			new = self.figures() != (saved.figures() if saved else [{}, {}])
			self.set("stock_comparison", [])
			self.set("work_orders", [])
			self.count_source = self.counted_by = None
			return entered_for if new else None

	def figures(self):
		return [_physical_of(self.stock_comparison), wo.physical_of(self.work_orders)]

	def load_jobs(self):
		"""The work orders now. ERPNext keeps no operation status of an earlier day."""
		if getdate(self.posting_date) != getdate(nowdate()):
			frappe.throw(
				_(
					"Work orders can be checked only for today: ERPNext does not keep where they were on {0}."
				).format(frappe.format(self.posting_date, "Date")),
				title=_("Only for Today"),
			)
		self.stock_fetched_on = now_datetime()
		return wo.jobs_of(self.department, self.check_type)

	def compare_work_orders(self, jobs, physical):
		return wo.compare(
			jobs,
			physical,
			abs(flt(self.tolerances().get(WORK_ORDER_TOLERANCE), PRECISION)),
			difference_status,
		)

	def load_system_stock(self, item_codes=(), include_empty=False):
		"""Read the ledger: every item with ``all_items``, else ``item_codes``. An item named there that
		ERPNext has nothing of stays, with quantity 0."""
		self.stock_fetched_on = now_datetime()
		warehouses = warehouses_of(self.warehouse)
		stock = get_system_stock(warehouses, self.posting_date)
		held = {row.item_code for row in stock}
		wanted = list(dict.fromkeys(item_codes))
		if self.all_items:
			rows, self.items_left_out = stock, 0
		else:
			rows = [row for row in stock if row.item_code in set(wanted)]
			self.items_left_out = len(held - set(wanted))
		missing = [code for code in wanted if code not in held]
		empty = empty_stock_rows(warehouses, missing) if missing else []
		if include_empty and self.all_items:
			empty += [
				row
				for row in empty_stock_rows(warehouses)
				if row.item_code not in held and row.item_code not in missing
			]
		self.set("items", sorted([*rows, *empty], key=_stock_order))

	def set_system_stock(self, old):
		"""The rows are read from the ledger again whenever they are not the saved ones: a new or
		re-fetched document, a changed header, an uploaded file. The rows only say which items are
		checked; a quantity the browser sent is never stored."""
		codes, moved = self.item_codes(), self.header_changed(old)
		if old and not moved:
			if (
				_stock_key(old.items) == _stock_key(self.items)
				and get_datetime(old.stock_fetched_on)
				== get_datetime(self.stock_fetched_on)
				and cint(old.all_items) == cint(self.all_items)
			):
				self.items_left_out = old.items_left_out
				return
		if not codes:
			self.set("items", [])
			self.stock_fetched_on, self.all_items, self.items_left_out = None, 0, 0
			return
		shown = _stock_key(self.items)
		if self.all_items and moved:
			codes = []  # those of the earlier warehouse or date
		elif self.all_items and self.removed_items(codes):
			self.all_items = 0
		self.load_system_stock(codes)
		if _stock_key(self.items) != shown:
			frappe.msgprint(
				_(
					"System quantities are always read from ERPNext. The latest stock is saved."
				),
				indicator="orange",
				alert=True,
			)

	def removed_items(self, codes):
		"""Items with stock when it was fetched that are not in the table any more: deleted by hand or
		left out of an uploaded file. What came in after the fetch was never there to remove."""
		stock = get_system_stock(warehouses_of(self.warehouse), self.posting_date)
		gone = {row.item_code for row in stock} - set(codes)
		if not gone or not self.stock_fetched_on:
			return gone
		return gone - set(
			frappe.get_all(
				"Stock Ledger Entry",
				filters={
					"item_code": ["in", list(gone)],
					"warehouse": ["in", warehouses_of(self.warehouse)],
					"creation": [">", self.stock_fetched_on],
				},
				pluck="item_code",
			)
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
		of_work_orders = self.is_work_order_check()
		has_items = any(row.item_code for row in count.items)
		has_work_orders = any(
			row.manufacturing_work_order and not row.item_code for row in count.items
		)
		problem = None
		if count.docstatus == 2:
			problem = _("it is cancelled")
		elif count.get("stock_reconcillation"):
			problem = _("it belongs to {0}").format(count.stock_reconcillation)
		elif count.get("daily_stock_reconciliation") not in (None, "", self.name):
			problem = _("it belongs to {0}").format(count.daily_stock_reconciliation)
		elif of_work_orders and (
			count.company != self.company or count.department != self.department
		):
			problem = _("it is not a count of {0}").format(self.department)
		elif of_work_orders and (has_items or not has_work_orders):
			problem = _("it is not a count of work orders")
		elif not of_work_orders and has_work_orders and not has_items:
			problem = _("it is a count of work orders")
		elif not of_work_orders and (
			count.company != self.company
			or (count.set_warehouse or self.warehouse) != self.warehouse
			or not warehouses
			or not warehouses <= {self.warehouse, *warehouses_of(self.warehouse)}
		):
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
		"""Write this check's ID on the chosen count (and take it off the one chosen before)."""
		old = self.get_doc_before_save()
		chosen = self.physical_stock_reconciliation
		before = old.physical_stock_reconciliation if old else None
		if self.header_changed(old):
			self.free_counts_of_old_header()
		elif before and before != chosen:
			link_count(before, None)
		if not chosen or before == chosen:
			return
		count = frappe.get_doc(PHYSICAL, chosen)
		if count.daily_stock_reconciliation != self.name:
			link_count(chosen, self.name)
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
			link_count(name, None)
		if freed:
			frappe.msgprint(
				_(
					"{0} was counted for the earlier company, warehouse or date, so it no longer belongs to this check. Its status is unchanged. Choose a count of {1}."
				).format(
					frappe.bold(", ".join(freed)),
					frappe.bold(self.warehouse or self.department),
				),
				title=_("Choose Another Count"),
				indicator="orange",
			)

	def tick_counted_rows(self, count):
		"""A count made without a daily check has no Counted ticks (the box is hidden there): what it
		lists was counted, and 0 means none was found. A count that has ticks was made for a daily
		check, where a row without one is an item nobody counted. A work order in a count was found."""
		for row in count.items:
			if (
				row.manufacturing_work_order
				and not row.item_code
				and not cint(row.counted)
			):
				row.db_set("counted", 1, update_modified=False)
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
		frappe.msgprint(
			_(
				"{0} has quantity 0 for these items, so they are counted as zero: {1}"
			).format(frappe.bold(count.name), escape_html(_shortened(zero)))
			+ "<br><br>"
			+ (
				_(
					"If one was not counted, untick Counted on its row there, then click Get Physical Reconciliation."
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

	def count_people(self):
		"""Everyone who entered or changed the linked counts."""
		return [
			user
			for count in frappe.get_all(
				PHYSICAL,
				filters={
					"daily_stock_reconciliation": self.name,
					"docstatus": ["!=", 2],
				},
				fields=["owner", "modified_by", "counted_by"],
			)
			for user in people_of(count)
		]

	def counted_now(self):
		"""``{item_code: totals}`` of what the linked Physical Stock Reconciliations say now."""
		names = self.physical_documents()
		if not names:
			return {}
		rows = frappe.get_all(
			"Child Stock Reconcilation Item",
			filters={"parenttype": PHYSICAL, "parent": ["in", names], "counted": 1},
			fields=[
				"item_code",
				"qty",
				"gross_weight",
				"counted",
				"manufacturing_work_order",
			],
		)
		if self.is_work_order_check():
			return wo.scanned_work_orders(rows)
		return physical_totals(
			rows, bulk_map("Item", [r.item_code for r in rows], ["stock_uom"])
		)

	def compared(self):
		"""The table that holds system beside physical."""
		return self.work_orders if self.is_work_order_check() else self.stock_comparison

	def saved_counts(self):
		"""What the comparison says was counted, as last saved."""
		return (
			wo.physical_of(self.work_orders)
			if self.is_work_order_check()
			else _physical_of(self.stock_comparison)
		)

	def entered_counts(self, old):
		"""What the comparison says now: scanned, typed or uploaded."""
		if self.is_work_order_check():
			return wo.typed_work_orders(self.work_orders)
		saved = {row.item_code: row for row in old.stock_comparison} if old else {}
		codes = [row.item_code for row in self.stock_comparison if row.item_code]
		return typed_counts(
			self.stock_comparison, saved, bulk_map("Item", codes, ["stock_uom"])
		)

	def physical_side(self, old):
		"""``{item_code: totals}`` of what was counted. With a Physical Stock Reconciliation linked they
		are read by Get Physical Reconciliation only (``flags.get_physical_recon``) and any other save keeps the
		figures already saved; without one they are what Stock Comparison says."""
		if self.flags.get_physical_recon:
			self.count_source = PHYSICAL
			self.counted_by = people_text(self.count_people())
			return self.counted_now()
		kept = old.saved_counts() if old else {}
		# The count taken off by this save is still linked: link_chosen_count frees it afterwards.
		before = old.physical_stock_reconciliation if old else None
		linked = self.physical_stock_reconciliation or next(
			(
				name
				for name in (self.physical_documents() if old else [])
				if name != before
			),
			None,
		)
		if linked:
			self.count_source = old.count_source if old else None
			self.counted_by = old.counted_by if old else None
			if self.entered_counts(old) != kept:
				frappe.msgprint(
					_(
						"The count comes from {0}, so the figures entered in Stock Comparison were not saved."
					).format(frappe.bold(linked)),
					indicator="orange",
				)
			elif self.count_source == TYPED and kept:
				frappe.msgprint(
					_(
						"Get Physical Reconciliation will replace the figures entered in Stock Comparison with those of the count."
					),
					indicator="orange",
					alert=True,
				)
			return kept
		if old and old.count_source == PHYSICAL and self.count_source == PHYSICAL:
			# The count was taken off: its figures go with it. (A form that fetched afresh has cleared
			# count_source: what it holds was entered there.)
			self.count_source = self.counted_by = None
			if kept and old.name != self.name:
				frappe.msgprint(
					_(
						"The figures of {0} came from a Physical Stock Reconciliation. If it was cancelled too, open it and click Amend. Choose the count here, then click Get Physical Reconciliation."
					).format(frappe.bold(old.name)),
					title=_("Choose the Count Again"),
					indicator="orange",
				)
			return {}
		typed = self.entered_counts(old)
		self.count_source = TYPED if typed else None
		people = cstr(old.counted_by if old else "").split(
			"\n"
		)  # of a cancelled check too
		if typed != kept or (typed and not self.counted_by):  # cleared, entered again
			people.append(frappe.session.user)
		self.counted_by = people_text(people)
		if (
			not self.is_work_order_check()
		):  # there a tick without a weight is Not Weighed
			self.say_what_became_zero(typed, kept)
		return typed

	def say_what_became_zero(self, typed, kept):
		"""A file keeps the old Counted tick when only the figures are cleared."""
		zero = [
			code
			for code, now in typed.items()
			if not now["physical_qty"] and (kept.get(code) or {}).get("physical_qty")
		]
		if zero:
			frappe.msgprint(
				_(
					"These items are counted as zero now: {0}. If one was not counted, untick Counted."
				).format(escape_html(_shortened(zero))),
				title=_("Counted as Zero"),
				indicator="orange",
			)

	def say_counts_dropped(self, entered_for, button):
		frappe.msgprint(
			_(
				"The figures entered here were not saved: they were entered for {0}. Click {1}, then enter them again."
			).format(frappe.bold(escape_html(entered_for)), button),
			title=_("Counts Not Saved"),
			indicator="orange",
		)

	def set_work_orders(self, old):
		"""The Work Orders table: ERPNext's list beside what was found. The list is read again for a new,
		re-fetched or changed check; the rows sent only say what was found. ``old``: as
		``set_physical_side``."""
		if entered_for := self.drop_counts_of_another_header(old):
			self.say_counts_dropped(entered_for, _("Get Work Orders"))
		if self.header_changed(old):
			old = None
		if old and get_datetime(old.stock_fetched_on) == get_datetime(
			self.stock_fetched_on
		):
			jobs = [row.as_dict() for row in old.work_orders if row.in_list]
		elif self.work_orders or self.stock_fetched_on:
			jobs = self.load_jobs()
		else:
			jobs = []
		rows = self.compare_work_orders(jobs, self.physical_side(old))

		def picture(rows):
			return [
				(
					r.manufacturing_work_order,
					r.status,
					flt(r.difference_weight, PRECISION),
				)
				for r in rows
			]

		if (
			old
			and not self.flags.get_physical_recon
			and picture(old.work_orders) == picture(rows)
		):
			reasons = {
				r.manufacturing_work_order: r.likely_reason for r in old.work_orders
			}
			trail = old.mismatch_trail
			self.flags.answers = saved_answers(old)
		elif any(row.counted for row in rows):
			reasons, trail, self.flags.answers = wo.find_reasons(self, rows)
		else:
			reasons, trail = {}, []
		for row in rows:
			row.likely_reason = reasons.get(row.manufacturing_work_order)
		self.set("work_orders", rows)
		self.set("mismatch_trail", trail)

	def set_physical_side(self, old):
		"""Compare the system stock with what was counted. Figures of another warehouse, date or company
		are dropped. An item counted but not chosen is added with its own stock: beside a system
		quantity of 0 it would look like a positive difference. ``old``: the check as last saved, or the cancelled
		one it amends."""
		if entered_for := self.drop_counts_of_another_header(old):
			self.say_counts_dropped(entered_for, _("Fetch Items from Warehouse"))
		if self.header_changed(old):
			old = None
		seen = self.stock_seen_when_counted(old)
		physical = self.physical_side(old)
		chosen = set(self.item_codes())
		added = sorted(set(physical) - chosen)
		if self.items and not self.all_items and added:
			self.load_system_stock([*self.item_codes(), *added])
			frappe.msgprint(
				_(
					"These items were counted, so they are part of this check: {0}. To leave one out, clear its count."
				).format(escape_html(_shortened(added))),
				title=_("Counted Items Added"),
				indicator="orange",
			)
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
		self.warn_stock_changed_after_count(seen, rows)
		amends = old and old.name != self.name  # its trail stays with it
		if (
			self.flags.get_physical_recon
			or amends
			or before
			!= [(r.item_code, r.difference_qty) for r in rows if r.difference_qty]
		):
			reasons, trail, self.flags.answers = find_reasons(self, rows)
			self.set("mismatch_trail", trail)
		else:
			reasons = {
				row.item_code: row.likely_reason
				for row in (old.stock_comparison if old else [])
			}
			self.set("mismatch_trail", old.mismatch_trail if old else [])
			self.flags.answers = saved_answers(old)
		for row in rows:
			row.likely_reason = (
				reasons.get(row.item_code) if row.difference_qty else None
			)
		self.set("stock_comparison", rows)

	def stock_seen_when_counted(self, old):
		"""``{item_code: system quantity}`` beside each count when it was entered: the saved one, or for
		a count entered since, the one on the form."""
		saved = {
			r.item_code: r for r in (old.stock_comparison if old else []) if r.counted
		}
		seen = {code: flt(r.system_qty, PRECISION) for code, r in saved.items()}
		for r in self.stock_comparison:
			entered = flt(r.physical_qty) or flt(r.physical_weight) or cint(r.counted)
			before = saved.get(r.item_code)
			if (
				entered
				and flt(r.system_qty)
				and not (
					before
					and flt(before.physical_qty, PRECISION)
					== flt(r.physical_qty, PRECISION)
				)
			):
				seen[r.item_code] = flt(r.system_qty, PRECISION)
		return seen

	def warn_stock_changed_after_count(self, counted, rows):
		"""The stock was read again: the count is older than the stock it is now compared with.
		``counted``: ``stock_seen_when_counted``."""
		moved = [
			f"{escape_html(r.item_code)}: {counted[r.item_code]:.{PRECISION}f} &rarr; "
			f"{r.system_qty:.{PRECISION}f} {escape_html(r.stock_uom or '')}"
			for r in rows
			if r.counted
			and r.item_code in counted
			and counted[r.item_code] != r.system_qty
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
		"""``{field: tolerance}``: the department's own, else (empty or 0) the Company's."""
		names = {*TOLERANCE_FIELDS.values(), OTHER_TOLERANCE, WORK_ORDER_TOLERANCE}

		def of(doctype, name):
			fields = [f for f in names if frappe.db.has_column(doctype, f)]
			found = (
				name
				and fields
				and frappe.db.get_value(doctype, name, fields, as_dict=True)
			)
			return found or {}

		own, company = of("Department", self.department), of("Company", self.company)
		return {
			field: flt(own.get(field), PRECISION) or flt(company.get(field), PRECISION)
			for field in names
		}

	def check_count_is_current(self):
		"""Refuse to submit figures that are not what the counts say now. Figures entered here have no
		other document to differ from."""
		if self.count_source == TYPED and not self.physical_documents():
			return

		def rounded(counts):
			return {
				code: (
					flt(t["physical_qty"], PRECISION),
					flt(t["physical_weight"], PRECISION),
				)
				for code, t in counts.items()
			}

		if rounded(self.saved_counts()) != rounded(self.counted_now()):
			frappe.throw(
				_(
					"The Physical Stock Reconciliation changed after Get Physical Reconciliation. Bring it back to Draft, click Get Physical Reconciliation and check again."
				),
				title=_("Count Changed"),
			)

	# --- summaries ------------------------------------------------------------------------------

	def set_summaries(self):
		rows = self.compared()
		if self.is_work_order_check():
			for table in ("item_group_summary", "purity_difference"):
				self.set(table, [])
			self.grand_total_gram = flt(
				sum(flt(row.system_weight) for row in rows), PRECISION
			)
		else:
			self.set_item_summaries()

		weights = [flt(r.difference_weight, PRECISION) for r in rows]
		self.excess_weight = flt(sum(w for w in weights if w > 0), PRECISION)
		self.shortage_weight = flt(-sum(w for w in weights if w < 0), PRECISION)
		counting_started = any(r.counted for r in rows)
		self.items_not_counted = sum(1 for r in rows if not r.counted)
		self.approval_required = int(
			counting_started and any(r.status in NEEDS_APPROVAL for r in rows)
		)
		self.mismatch_message = None
		self.set(
			"mismatch_summary",
			summary_rows(rows, self.flags.answers) if counting_started else [],
		)
		if counting_started:
			self.mismatch_message = (
				self.build_work_order_message()
				if self.is_work_order_check()
				else self.build_message()
			)

	def set_item_summaries(self):
		rows = self.stock_comparison
		codes = sorted({r.item_code for r in [*self.items, *rows]})
		purities = purity_items(codes)
		for row in self.items:
			row.pure_weight = (
				pure_weight(row.qty, purities[row.item_code])
				if row.item_code in purities
				else 0.0
			)
		for row in (
			rows
		):  # of the difference, as in the Stock Comparison of a Stock Reconciliation
			row.pure_weight = (
				pure_weight(row.difference_qty, purities[row.item_code])
				if row.item_code in purities
				else 0.0
			)
		summary, self.grand_total_gram = build_item_group_summary(self.items, purities)
		self.set("item_group_summary", summary)
		self.set(
			"purity_difference", purity_difference(rows, _metal_touch(codes), purities)
		)

	def build_work_order_message(self):
		rows = self.work_orders
		wrong = sorted(
			(r for r in rows if wo.differs(r)),
			key=lambda r: (r.status == WITHIN, -abs(flt(r.difference_weight))),
		)
		lines = []
		for row in wrong[:MAX_MESSAGE_ITEMS]:
			weight = f"{abs(flt(row.difference_weight)):.{PRECISION}f} g"
			if row.status == wo.NOT_IN_LIST:
				what = _("found, but not in ERPNext's list ({0})").format(weight)
			else:
				what = f"{_('positive') if row.difference_weight > 0 else _('negative')} {weight}"
				if row.status == WITHIN:
					what += f" ({_('within tolerance')})"
			lines.append(
				f"{row.manufacturing_work_order}: {what}. {row.likely_reason or ''}".strip()
			)
		if len(wrong) > MAX_MESSAGE_ITEMS:
			lines.append(
				_("... and {0} more in Work Orders.").format(
					len(wrong) - MAX_MESSAGE_ITEMS
				)
			)
		for status, label in (
			(wo.NOT_WEIGHED, _("Found but not weighed ({0}): {1}")),
			(NOT_COUNTED, _("Not found ({0}): {1}")),
		):
			names = [r.manufacturing_work_order for r in rows if r.status == status]
			if names:
				lines.append(label.format(len(names), _shortened(names)))
		return "\n".join(lines) or _("All {0} work orders match.").format(len(rows))

	def build_message(self):
		rows = [r for r in self.stock_comparison if flt(r.difference_qty)]
		lines = []
		if cint(self.get("items_left_out")):
			total = len(self.stock_comparison)
			lines.append(
				_(
					"Only {0} of {1} items were chosen. The others were not checked."
				).format(total, total + cint(self.items_left_out))
			)
		if not rows and not self.items_not_counted:
			lines.append(_("All {0} items match.").format(len(self.stock_comparison)))
		for row in sorted(
			rows, key=lambda r: (r.status == WITHIN, -abs(flt(r.difference_qty)))
		)[:MAX_MESSAGE_ITEMS]:
			side = _("positive") if row.difference_qty > 0 else _("negative")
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
						"department",
						"check_type",
						"all_items",
						"items_left_out",
						"count_source",
						"counted_by",
						"counted_for",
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
						cstr(r.manufacturing_work_order),
						flt(r.system_weight, PRECISION),
						flt(r.physical_weight, PRECISION),
						flt(r.difference_weight, PRECISION),
						cint(r.counted),
						cstr(r.status),
						cstr(r.likely_reason),
					)
					for r in doc.work_orders
				],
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
		"""Record who sent and who approved. Whether a step is allowed, and to whom, the Workflow says."""
		old = self.get_doc_before_save()
		before = (old.workflow_state if old else None) or DRAFT
		after = self.workflow_state or DRAFT
		if before == DRAFT and after != DRAFT and self.docstatus == 0:
			self.check_ready()
			# The form shows the field only above tolerance.
			if self.approval_required and not cstr(self.explanation).strip():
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
		elif before != DRAFT and self.docstatus == 1:
			self.chief_approved_by, self.chief_approved_on = (
				frappe.session.user,
				now_datetime(),
			)
		elif before != DRAFT and after == DRAFT:
			for field in APPROVAL_FIELDS:
				self.set(field, None)

	def approvers(self):
		"""The users who may take this check forward from the state it waits in."""
		users = {
			user
			for role in wr.approver_roles(self.workflow_state)
			for user in get_users_with_role(role)
		}
		return sorted(
			user
			for user in users
			if frappe.has_permission(DAILY, "submit", doc=self, user=user)
		)

	def notify_approvers(self):
		"""Tell the approvers (bell notification) that a check waits for them."""
		old = self.get_doc_before_save()
		state = self.workflow_state
		if (
			self.docstatus != 0
			or state in (None, "", DRAFT)
			or (old and old.workflow_state == state)
		):
			return
		approvers = self.approvers()
		if not approvers:
			frappe.msgprint(
				_(
					"Nobody was notified: no user has a role that can approve this. Ask the System Manager to set the role in the Workflow {0}."
				).format(DAILY),
				indicator="orange",
			)
			return
		users = [user for user in approvers if user != frappe.session.user]
		if not users:
			return  # the only one sent it, and may approve it
		enqueue_create_notification(
			users,
			{
				"type": "Alert",
				"document_type": DAILY,
				"document_name": self.name,
				"from_user": frappe.session.user,
				"subject": _(
					"Daily stock check {0} of {1} needs your approval: positive {2} g, negative {3} g"
				).format(
					self.name,
					self.warehouse or f"{self.department} ({_(self.check_type)})",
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
	return {"counts": counts, "counted": any(row.counted for row in doc.compared())}
