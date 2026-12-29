# Copyright (c) 2026, Nirali and contributors
# For license information, please see license.txt

"""The Work Orders side of a Daily Stock Reconciliation: the jobs of a department and their gross weight.

    Department Work Order   jobs waiting in the department (operation Not Started)
    Employee Work Order     jobs being worked on (operation WIP), with the employee or subcontractor

The Manufacturing Operation decides, not the work order: the work order's own status and weight can lag
behind. Jobs in transit between departments are in neither list. Read only: nothing here writes.

A physical figure is ``{work order: {counted, physical_qty, physical_weight}}``, as for items; both
figures are the gross weight in gram.
"""

import frappe
from frappe import _
from frappe.utils import (
	add_to_date,
	cint,
	cstr,
	escape_html,
	flt,
	format_datetime,
	now_datetime,
)

from jewellery_erpnext.jewellery_erpnext.customization.stock_reconciliation.stock_reonciliation import (
	PRECISION,
)
from jewellery_erpnext.jewellery_erpnext.doctype.daily_stock_reconciliation.mismatch_trail import (
	LIKELY_LABEL,
	NOT_EXPLAINED_LABEL,
	POSSIBLE_LABEL,
	in_one_text,
)
from jewellery_erpnext.utils import bulk_map

ITEMS = "Items"
DEPARTMENT_WORK_ORDER = "Department Work Order"
EMPLOYEE_WORK_ORDER = "Employee Work Order"
# The operation status that puts a job in each list.
OPERATION_STATUS = {DEPARTMENT_WORK_ORDER: "Not Started", EMPLOYEE_WORK_ORDER: "WIP"}
IN_TRANSIT = "In-Transit"

NOT_WEIGHED, NOT_IN_LIST = "Not Weighed", "Not in List"

# How far back a movement of the same weight is looked for.
MAX_DAYS = 31

DRAFT_IR = "Employee IR or Department IR still in Draft"
SAME_WEIGHT = "Movement of the same weight"


# ------------------------------------------------------------------------------------------------
# What ERPNext says
# ------------------------------------------------------------------------------------------------


def _operations():
	"""Query of the current operation of every work order that is not cancelled."""
	operation = frappe.qb.DocType("Manufacturing Operation")
	work_order = frappe.qb.DocType("Manufacturing Work Order")
	query = (
		frappe.qb.from_(work_order)
		.join(operation)
		.on(operation.name == work_order.manufacturing_operation)
		.select(
			work_order.name.as_("manufacturing_work_order"),
			work_order.docstatus,
			work_order.item_code,
			operation.name.as_("manufacturing_operation"),
			operation.operation,
			operation.status.as_("operation_status"),
			operation.department,
			operation.department_ir_status,
			operation.employee,
			operation.subcontractor,
			operation.gross_wt.as_("system_weight"),
		)
	)
	return query, operation, work_order


def jobs_of(department, check_type):
	"""The jobs of ``department`` that belong in the list ``check_type``, one row per work order."""
	query, operation, work_order = _operations()
	rows = (
		query.where(
			(operation.department == department)
			& (operation.status == OPERATION_STATUS[check_type])
			& (work_order.docstatus != 2)
		)
		.orderby(work_order.name)
		.run(as_dict=True)
	)
	return _described(row for row in rows if row.department_ir_status != IN_TRANSIT)


def places_of(work_orders):
	"""``{work order: row}``: where ERPNext has each of them now, in any list or none."""
	names = list(work_orders)
	if not names:
		return {}
	query, _operation, work_order = _operations()
	rows = query.where(work_order.name.isin(names)).run(as_dict=True)
	return {row.manufacturing_work_order: row for row in _described(rows)}


def _described(rows):
	rows = list(rows)
	employees = bulk_map(
		"Employee", {row.employee for row in rows if row.employee}, ["employee_name"]
	)
	for row in rows:
		row.system_weight = flt(row.system_weight, PRECISION)
		row.with_whom = (
			(employees.get(row.employee) or {}).get("employee_name")
			or row.employee
			or row.subcontractor
		)
	return rows


# ------------------------------------------------------------------------------------------------
# What was found
# ------------------------------------------------------------------------------------------------


def _found(weight):
	weight = flt(weight, PRECISION)
	return {"counted": 1, "physical_qty": weight, "physical_weight": weight}


def physical_of(rows):
	"""The figures of a saved Work Orders table."""
	return {
		row.manufacturing_work_order: _found(row.physical_weight)
		for row in rows
		if cint(row.counted)
	}


def typed_work_orders(rows):
	"""The figures scanned, typed or uploaded in the Work Orders table."""
	found, seen = {}, set()
	for row in rows:
		name = cstr(row.get("manufacturing_work_order")).strip()
		if not name:
			continue
		if name in seen:
			frappe.throw(
				_("{0} is in Work Orders twice. Keep one row.").format(
					frappe.bold(escape_html(name))
				),
				title=_("Work Order Repeated"),
			)
		seen.add(name)
		if flt(row.get("physical_weight")) < 0:
			frappe.throw(
				_("{0}: a weight can't be negative.").format(
					frappe.bold(escape_html(name))
				)
			)
		if cint(row.get("counted")) or flt(row.get("physical_weight")):
			found[name] = _found(row.get("physical_weight"))
	return found


def scanned_work_orders(rows):
	"""The figures of Physical Stock Reconciliations. The same work order in two boxes was scanned
	twice: it is one job, so its weight is not added up."""
	found = {}
	for row in rows:
		name, weight = (
			row.get("manufacturing_work_order"),
			flt(row.get("gross_weight"), PRECISION),
		)
		if not name:
			continue
		before = (found.get(name) or {}).get("physical_weight")
		if before and weight and before != weight:
			frappe.throw(
				_(
					"{0} was scanned twice with different weights: {1} g and {2} g. Correct one of them."
				).format(
					frappe.bold(escape_html(name)),
					f"{before:.{PRECISION}f}",
					f"{weight:.{PRECISION}f}",
				),
				title=_("Two Weights"),
			)
		found[name] = _found(before or weight)
	return found


def compare(jobs, physical, tolerance, status_of):
	"""The Work Orders table: every job of the list, and every other work order that was found.
	``status_of(difference, tolerance)`` is the rule of the items."""
	listed = {row["manufacturing_work_order"] for row in jobs}
	others = sorted(set(physical) - listed)
	places = places_of(others)
	unknown = [name for name in others if name not in places]
	if unknown:
		existing = set(
			frappe.get_all(
				"Manufacturing Work Order",
				filters={"name": ["in", unknown]},
				pluck="name",
			)
		)
		if missing := [name for name in unknown if name not in existing]:
			frappe.throw(
				_("No such Manufacturing Work Order: {0}").format(
					escape_html(", ".join(missing[:20]))
				),
				title=_("Work Order Not Found"),
			)
	rows = []
	for job in jobs:
		row = _row(job, physical.get(job["manufacturing_work_order"]), in_list=1)
		if not row.counted:
			row.status = "Not Counted"
		elif row.system_weight and not row.physical_weight:
			row.status = NOT_WEIGHED
		else:
			row.difference_weight = flt(
				row.physical_weight - row.system_weight, PRECISION
			)
			row.status = status_of(row.difference_weight, tolerance)
		rows.append(row)
	for name in others:
		job = {
			**(places.get(name) or {"manufacturing_work_order": name}),
			"system_weight": 0,
		}
		row = _row(job, physical[name], in_list=0)
		row.difference_weight, row.status = row.physical_weight, NOT_IN_LIST
		rows.append(row)
	return rows


JOB_FIELDS = (
	"manufacturing_work_order",
	"item_code",
	"manufacturing_operation",
	"operation",
	"operation_status",
	"employee",
	"with_whom",
	"system_weight",
)


def _row(job, found, in_list):
	return frappe._dict(
		{field: job.get(field) for field in JOB_FIELDS},
		in_list=in_list,
		counted=int(bool(found)),
		physical_weight=found["physical_weight"] if found else 0.0,
		difference_weight=0.0,
		likely_reason=None,
	)


# ------------------------------------------------------------------------------------------------
# Why it differs
# ------------------------------------------------------------------------------------------------


def differs(row):
	return bool(flt(row.get("difference_weight"))) or row.get("status") == NOT_IN_LIST


def find_reasons(doc, rows):
	"""``({work order: likely reason}, [trail rows], {work order: answer})`` of the rows that do not match
	or were not found."""
	rows = [row for row in rows if differs(row) or not row.counted]
	names = [row.manufacturing_work_order for row in rows]
	places, drafts = places_of(names), draft_irs(names)
	moves = same_weight_moves(
		{r.manufacturing_work_order: r.difference_weight for r in rows if r.in_list}
	)
	reasons, trail, answers = {}, [], {}
	for row in rows:
		name = row.manufacturing_work_order
		lines = [*drafts.get(name, []), *moves.get(name, [])]
		found = answer(doc, row, places.get(name), lines)
		if found:
			answers[name] = found
			reasons[name] = in_one_text(found)
		for line in lines:
			trail.append(
				{
					**line,
					"item_code": row.item_code,
					"work_order": name,
					"stock_uom": "Gram",
				}
			)
	return reasons, trail, answers


def answer(doc, row, place, lines):
	"""Why one work order differs, in the columns of "Why the Stock Does Not Match" (see
	``mismatch_trail.answer``). None when nobody found it and ERPNext has nothing to say about it."""
	found = []  # (certainty, reason, explanation, what to do)

	def weighs_as_found():
		return bool(place and row.counted) and flt(
			place.system_weight, PRECISION
		) == flt(row.physical_weight, PRECISION)

	if not row.in_list:
		found.append(
			(
				LIKELY_LABEL,
				_("Not in this list"),
				_("ERPNext has it {0}.").format(describe_place(place)),
				_(
					"Ask why it is lying here. If it is right, its Issue or Receive is missing."
				),
			)
		)
	elif left_the_list(doc, row, place):
		found.append(
			(
				LIKELY_LABEL
				if weighs_as_found() or not row.counted
				else POSSIBLE_LABEL,
				_("Moved after the list was taken"),
				_("Moved after the list was taken: now {0}.").format(
					describe_place(place)
				),
				_("Get the work orders again."),
			)
		)
	elif differs(row) and flt(place.system_weight, PRECISION) != flt(
		row.system_weight, PRECISION
	):
		found.append(
			(
				LIKELY_LABEL if weighs_as_found() else POSSIBLE_LABEL,
				_("Weight changed after the list was taken"),
				_(
					"Its ERPNext weight changed after the list was taken: now {0} g, found {1} g."
				).format(
					f"{place.system_weight:.{PRECISION}f}",
					f"{flt(row.physical_weight):.{PRECISION}f}",
				),
				_("Get the work orders again."),
			)
		)
	for line in lines:
		draft = line["source"] == DRAFT_IR
		found.append(
			(
				POSSIBLE_LABEL,
				_(line["source"]),
				line["explanation"],
				_("Submit this document if the job was handed over, or delete it.")
				if draft
				else _("Open the document and check the weight that was entered."),
			)
		)
	if not found:
		if not differs(row):
			return None
		found.append(
			(
				NOT_EXPLAINED_LABEL,
				_("No record found"),
				_("No ERPNext record explains this."),
				_("Weigh it again."),
			)
		)
	return {
		"certainty": found[0][0],
		"reason": ", ".join(dict.fromkeys(f[1] for f in found)),
		"explanation": "\n".join(f[2] for f in found),
		"what_to_do": " ".join(dict.fromkeys(f[3] for f in found)),
	}


def left_the_list(doc, row, place):
	return not (
		place
		and place.docstatus != 2
		and place.manufacturing_operation == row.manufacturing_operation
		and place.department == doc.department
		and place.operation_status == OPERATION_STATUS[doc.check_type]
		and place.department_ir_status != IN_TRANSIT
		and cstr(place.employee) == cstr(row.employee)
	)


def describe_place(place):
	if not place:
		return _("without a current operation")
	if place.docstatus == 2:
		return _("as cancelled")
	text = _("in {0}, {1}").format(
		place.department or _("no department"),
		_("In-Transit")
		if place.department_ir_status == IN_TRANSIT
		else _(place.operation_status or ""),
	)
	return (
		text + " " + _("with {0}").format(place.with_whom) if place.with_whom else text
	)


def _person(user):
	return frappe.get_cached_value("User", user, "full_name") or user


def draft_irs(work_orders):
	"""``{work order: [lines]}`` of the Employee IRs and Department IRs handed over but not submitted."""
	found = {}
	if not work_orders:
		return found
	for doctype in ("Employee IR", "Department IR"):
		ir, row = (
			frappe.qb.DocType(doctype),
			frappe.qb.DocType(f"{doctype} Operation"),
		)
		for draft in (
			frappe.qb.from_(ir)
			.join(row)
			.on(row.parent == ir.name)
			.select(
				row.manufacturing_work_order,
				row.gross_wt,
				ir.name,
				ir.type,
				ir.owner,
				ir.creation,
			)
			.where((ir.docstatus == 0) & row.manufacturing_work_order.isin(work_orders))
			.orderby(ir.creation)
			.run(as_dict=True)
		):
			found.setdefault(draft.manufacturing_work_order, []).append(
				{
					"source": DRAFT_IR,
					"match": "Related",
					"qty": flt(draft.gross_wt, PRECISION),
					"voucher_type": doctype,
					"voucher_no": draft.name,
					"done_by": draft.owner,
					"happened_on": draft.creation,
					"explanation": _(
						"{0} {1} ({2}) is still in Draft: made by {3} on {4}, {5} g."
					).format(
						_(doctype),
						draft.name,
						_(draft.type or ""),
						_person(draft.owner),
						format_datetime(draft.creation, "dd-MM-yyyy HH:mm"),
						f"{flt(draft.gross_wt):.{PRECISION}f}",
					),
				}
			)
	return found


def same_weight_moves(differences):
	"""``{work order: [line]}``: the last movement of exactly the difference, for work orders of the list."""
	differences = {
		name: abs(flt(difference, PRECISION))
		for name, difference in differences.items()
		if flt(difference, PRECISION)
	}
	if not differences:
		return {}
	found = {}
	for log in frappe.get_all(
		"MOP Log",
		filters={
			"manufacturing_work_order": ["in", list(differences)],
			"is_cancelled": 0,
			"creation": [">", add_to_date(now_datetime(), days=-MAX_DAYS)],
		},
		fields=[
			"manufacturing_work_order",
			"qty_change",
			"voucher_type",
			"voucher_no",
			"batch_no",
			"from_warehouse",
			"to_warehouse",
			"owner",
			"creation",
		],
		order_by="creation asc",
	):
		name, moved = (
			log.manufacturing_work_order,
			abs(flt(log.qty_change, PRECISION)),
		)
		if moved != differences[name]:
			continue
		found[name] = [
			{
				"source": SAME_WEIGHT,
				"match": "Same Quantity",
				"qty": moved,
				"voucher_type": log.voucher_type,
				"voucher_no": log.voucher_no,
				"batch_no": log.batch_no,
				"from_warehouse": log.from_warehouse,
				"to_warehouse": log.to_warehouse,
				"done_by": log.owner,
				"happened_on": log.creation,
				"explanation": _(
					"{0} {1} moved exactly {2} g: entered by {3} on {4}."
				).format(
					_(log.voucher_type or ""),
					log.voucher_no,
					f"{moved:.{PRECISION}f}",
					_person(log.owner),
					format_datetime(log.creation, "dd-MM-yyyy HH:mm"),
				),
			}
		]
	return found
