# Copyright (c) 2026, Nirali and contributors
# For license information, please see license.txt

"""Chain Manufacturing for Metal Conversions.

A chain conversion hands the source metal to ONE party -- an employee, or a subcontractor
when Is Chain Subcontracting is ticked -- and takes the converted item back into the
issuing department. It runs on the Gemstone Conversion resize workflow
(``patches/add_metal_conversion_workflow.py``)::

    Draft --Issue--> Issue --Receive--> Submitted
                     Issue --Cancel Issue--> Draft          (System Manager)

The party's warehouse is the **work warehouse**: the To Employee's Raw Material
warehouse, or the supplier's. The To Employee is an Artist of the issuing department.

**Issue** (a save, docstatus 0) -- ``run_issue`` from ``MetalConversions.validate``:

* "Material Transfer to Employee" or "Material Transfer to Subcontractor": the
  FIFO-allocated source batches, department RM warehouse -> work warehouse;
* subcontracted only: a draft Purchase Order for the "Semi FG Subcontracting" service,
  left for the buying team to price and submit.

**Receive** (the submit, straight to Submitted) -- ``run_receive`` from
``MetalConversions.on_submit``:

* "Repack-Metal Conversion" inside the work warehouse: Target Qty of the source batches ->
  Target Qty of the Target Item, built with the regular conversion's lane helpers so
  pricing and batch provenance work exactly as for any conversion;
* "Process Loss" for Source Qty - Target Qty (skipped when zero): the remaining source
  batches -> the loss item in the issuing department's Scrap warehouse, through the
  melting-loss builder;
* "Material Transfer": the batch the Repack minted, work warehouse -> the issuing
  department's RM warehouse, as Gemstone Conversion returns a resized stone.

The flow has no Stock Entry Type of its own: the two existing transfer types name who
receives the metal, and the return is a plain transfer.

**Cancel Issue** (a save back to Draft) -- ``run_cancel_issue``: an Issue that has not been
received is undone -- its transfer cancelled, its draft PO deleted -- so a wrong party,
quantity or batch can be corrected and issued again.

The Repack consumes Target Qty of the source, not all of it: consuming Source Qty there
would leave the Process Loss entry nothing to consume. Repack plus Process Loss together
consume exactly the Source Qty that Issue moved. The target is typed in; it may not hold
more fine metal than was issued, nor weigh more than Source Qty.

A supplier may lower the purity with alloy of their own (24KT 99.9 issued, 22KT 91.75
returned), so a subcontracted Receive is bounded by the purity conversion instead of the
weight: Target Qty may be up to Source Qty x source purity / target purity, the figure the
form fills in (``max_target_qty``). The weight rule does not apply to a supplier at all, and
without both purities on the masters the Receive is refused. The Repack then consumes the
source the received fine metal came from, and the Process Loss is the fine shortfall
(``receive_split``).

An employee cannot add alloy of their own, so one making a lower-purity target (24KT 99.9 to
22KT 91.75) is given ours with the metal. The Target Item is not known at Issue -- it is
picked at Receive -- so the employee's Target Metal Touch and Target Metal Purity are chosen
before Issue instead (both mandatory at Issue). The Alloy Qty is the normal conversion's figure
at that purity (Source Qty x sp / tp - Source Qty) and Source Alloy is mandatory
(``_set_employee_alloy``, ``_employee_alloy_issue_errors``). Issue moves the alloy batches with
the source in the same entry. At Receive the Target Item must be of the chosen touch and
purity, it may bring back at most Source Qty + Alloy Qty, the Repack consumes all of that alloy
beside the source fine metal, and the Process Loss is the fine shortfall as for a supplier. A
lower-purity target with no alloy issued is refused at Receive. Same or higher purity keeps
the weight rule, with no alloy.

Receive and Cancel each post several Stock Entries in one transaction, so every naming
counter and then every Bin they touch is locked once, up front, in the canonical order
(``lock_order`` RULE A/B) -- each entry pinning only its own would take a later counter
after earlier Bins.

Chain Manufacturing draws Regular Stock only (``update_source_betch``): the Process Loss
books its scrap as Regular Stock, so customer metal would change hands there.

Every warehouse is resolved here, never picked by the user, and the allocation is frozen
once Issue has moved the stock -- re-allocating against the department warehouse after
that would find nothing there.
"""

import frappe
from erpnext.stock.doctype.batch.batch import get_batch_qty
from frappe import _
from frappe.utils import cint, flt, nowdate

from jewellery_erpnext.customer_subcontracting.cg_format import fmt3
from jewellery_erpnext.jewellery_erpnext.doctype.metal_conversions.doc_events.lanes import (
	apportion,
	build_lanes,
	split_allocations,
	split_conversion,
)
from jewellery_erpnext.jewellery_erpnext.doctype.metal_conversions.doc_events.utils import (
	get_batch_lane_map,
)

ISSUE_TO_EMPLOYEE_SE_TYPE = "Material Transfer to Employee"
ISSUE_TO_SUPPLIER_SE_TYPE = "Material Transfer to Subcontractor"
RETURN_SE_TYPE = "Material Transfer"
CHAIN_SC_PO_ITEM = "Semi FG Subcontracting"
CHAIN_SC_PURCHASE_TYPE = "Subcontracting"

DRAFT_STATE = "Draft"
ISSUE_STATE = "Issue"

RAW_MATERIAL = "Raw Material"
REGULAR_STOCK = "Regular Stock"

# The only designation a chain conversion is handed to (To Employee).
ARTIST = "Artist"

DEPARTMENT_FLAGS = ("custom_is_chain_manufacturing", "custom_is_chain_subcontracting")

# What Issue moved stock for. Changing any of these afterwards would describe metal that
# is not where the document says it is.
FROZEN_AFTER_ISSUE = (
	"employee",
	"department",
	"source_warehouse",
	"source_item",
	"source_qty",
	"is_chain_manufacturing",
	"is_chain_subcontracting",
	"to_employee",
	"to_warehouse",
	"chain_supplier",
	"chain_supplier_warehouse",
	"chain_issue_stock_entry",
	"chain_purchase_order",
	"multiple_metal_converter",
	"is_melting_loss",
	# An employee's alloy went with the metal, sized for the chosen purity; empty for every
	# other chain conversion.
	"chain_metal_touch",
	"chain_metal_purity",
	"source_alloy",
	"source_alloy_qty",
)

# One party converts the metal: these are cleared for the mode not chosen.
EMPLOYEE_FIELDS = (
	"to_employee",
	"to_department",
	"to_warehouse",
	"chain_metal_touch",
	"chain_metal_purity",
)
SUPPLIER_FIELDS = ("chain_supplier", "chain_supplier_warehouse")
# Cleared whenever a document is not a chain conversion.
CHAIN_FIELDS = EMPLOYEE_FIELDS + SUPPLIER_FIELDS


def is_chain(doc):
	"""A Chain Manufacturing conversion, in either mode."""
	return doc.get("is_chain_manufacturing") == "Yes"


def is_subcontracted(doc):
	"""A chain conversion converted by a supplier rather than an employee."""
	return is_chain(doc) and bool(cint(doc.get("is_chain_subcontracting")))


def work_warehouse(doc):
	"""Where Issue sends the metal and Receive converts it."""
	return doc.chain_supplier_warehouse if is_subcontracted(doc) else doc.to_warehouse


def chain_issued(doc):
	return bool(doc.get("chain_issue_stock_entry"))


# ---------------------------------------------------------------------------
# Master lookups
# ---------------------------------------------------------------------------


def get_department_chain_flags(department):
	"""``(is_chain_manufacturing, is_chain_subcontracting)`` of a Department.

	Both False until ``add_metal_conversion_chain_sc`` has created the two fields -- a
	missing column must not break every save of the doctype.
	"""
	if not department:
		return False, False
	meta = frappe.get_meta("Department")
	if not all(meta.has_field(field) for field in DEPARTMENT_FLAGS):
		return False, False
	values = frappe.db.get_value(
		"Department", department, DEPARTMENT_FLAGS, as_dict=True
	)
	if not values:
		return False, False
	return (
		bool(cint(values.custom_is_chain_manufacturing)),
		bool(cint(values.custom_is_chain_subcontracting)),
	)


def get_department_rm_warehouse(department):
	"""The department's Raw Material warehouse -- the filter ``get_detail_tab_value`` uses."""
	if not department:
		return None
	return frappe.db.get_value(
		"Warehouse",
		{"disabled": 0, "department": department, "warehouse_type": RAW_MATERIAL},
		"name",
	)


def get_supplier_rm_warehouse(supplier, company=None):
	"""The subcontractor's Raw Material warehouse (``Warehouse.subcontractor``)."""
	if not supplier:
		return None
	filters = {
		"disabled": 0,
		"is_group": 0,
		"subcontractor": supplier,
		"warehouse_type": RAW_MATERIAL,
	}
	if company:
		filters["company"] = company
	return frappe.db.get_value("Warehouse", filters, "name")


def get_employee_warehouse(employee, company=None):
	"""The employee's own Raw Material warehouse (``Warehouse.employee``), where a chain
	conversion's metal is issued to them."""
	if not employee:
		return None
	filters = {
		"disabled": 0,
		"is_group": 0,
		"employee": employee,
		"warehouse_type": RAW_MATERIAL,
	}
	if company:
		filters["company"] = company
	return frappe.db.get_value("Warehouse", filters, "name")


# ---------------------------------------------------------------------------
# Save-time: field resolution and guards
# ---------------------------------------------------------------------------


def validate_chain(doc):
	"""Resolve every chain field from its masters and hold the chain rules.

	Runs on every save. A non-chain document only gets its department flags refreshed and
	the chain fields cleared.
	"""
	issued = chain_issued(doc) or _issued_before_save(doc)
	if issued:
		_check_issue_frozen(doc)

	if doc.get("is_chain_manufacturing") == "Yes" and not issued and doc.employee:
		# The Department follows the Employee; it is never picked by hand for a chain.
		employee_department = frappe.db.get_value(
			"Employee", doc.employee, "department"
		)
		if not employee_department:
			frappe.throw(
				_("Department is missing against Employee {0}.").format(
					frappe.bold(doc.employee)
				)
			)
		if employee_department != doc.department:
			doc.department = employee_department
			doc.manufacturer = (
				frappe.db.get_value("Department", employee_department, "manufacturer")
				or doc.manufacturer
			)

	manufacturing, subcontracting = get_department_chain_flags(doc.department)
	doc.dept_is_chain_manufacturing = cint(manufacturing)
	doc.dept_is_chain_subcontracting = cint(subcontracting)

	if not is_chain(doc):
		doc.is_chain_manufacturing = "No"
		doc.is_chain_subcontracting = 0
		for field in CHAIN_FIELDS:
			doc.set(field, None)
		doc.chain_process_loss_qty = 0
		return

	# One party converts the metal -- never both. After Issue the mode is frozen, so the
	# other mode's fields are already empty and this changes nothing.
	for field in EMPLOYEE_FIELDS if is_subcontracted(doc) else SUPPLIER_FIELDS:
		doc.set(field, None)

	if not issued:
		_check_eligibility(doc, manufacturing, subcontracting)
		if cint(doc.multiple_metal_converter):
			frappe.throw(
				_(
					"Chain Manufacturing converts a single Source Item. Uncheck Multiple Metal "
					"Converter."
				)
			)
		if cint(doc.get("is_melting_loss")):
			frappe.throw(
				_(
					"Chain Manufacturing books its Process Loss at Receive. Uncheck Is Melting "
					"Loss."
				)
			)
		_set_employee_alloy(doc)
		set_issue_warehouses(doc)
		# After Issue the To Employee's warehouse holds the metal, so it is frozen.
		set_to_warehouse(doc)

	doc.chain_process_loss_qty = (
		receive_split(doc, _precision())[1] if flt(doc.target_qty) else 0
	)


def _check_eligibility(doc, manufacturing, subcontracting):
	if not manufacturing:
		frappe.throw(
			_(
				"Department {0} is not set up for Chain Manufacturing. Set Is Chain "
				"Manufacturing to No, or tick Is Chain Manufacturing on the Department."
			).format(frappe.bold(doc.department))
		)
	if is_subcontracted(doc) and not subcontracting:
		frappe.throw(
			_(
				"Department {0} is not set up for Chain Subcontracting. Untick Is Chain "
				"Subcontracting to give the metal to an employee, or tick Is Chain "
				"Subcontracting on the Department."
			).format(frappe.bold(doc.department))
		)


def set_issue_warehouses(doc):
	"""The department RM warehouse, and the supplier's when subcontracted -- both from
	their masters."""
	department_wh = get_department_rm_warehouse(doc.department)
	if doc.department and not department_wh:
		frappe.throw(
			_(
				"No Raw Material warehouse found for Department {0}. Configure a Warehouse "
				"with Warehouse Type = Raw Material and Department = {0}."
			).format(frappe.bold(doc.department))
		)
	if department_wh:
		doc.source_warehouse = department_wh
		doc.target_warehouse = department_wh

	doc.chain_supplier_warehouse = None
	if doc.chain_supplier:
		doc.chain_supplier_warehouse = get_supplier_rm_warehouse(
			doc.chain_supplier, doc.company
		)
		if not doc.chain_supplier_warehouse:
			frappe.throw(
				_(
					"No Raw Material warehouse found for Supplier {0}. Configure a Warehouse "
					"with Warehouse Type = Raw Material and Subcontractor = {0}."
				).format(frappe.bold(doc.chain_supplier))
			)


def set_to_warehouse(doc):
	"""To Employee -> their own Raw Material warehouse, where Issue hands them the metal.

	The To Employee must be an Artist of the conversion's Department -- the form offers only
	those, and this holds the rule for a REST write or a stale form. Called only before
	Issue, so a conversion already issued is never re-judged. To Department is shown for
	reference only; the warehouse is the employee's.
	"""
	doc.to_department = None
	doc.to_warehouse = None
	if not doc.to_employee:
		return
	department, designation = frappe.db.get_value(
		"Employee", doc.to_employee, ["department", "designation"]
	) or (None, None)
	if designation != ARTIST or department != doc.department:
		frappe.throw(
			_("To Employee {0} must be an {1} of Department {2}.").format(
				frappe.bold(doc.to_employee), ARTIST, frappe.bold(doc.department)
			)
		)
	doc.to_department = department
	doc.to_warehouse = get_employee_warehouse(doc.to_employee, doc.company)
	if not doc.to_warehouse:
		frappe.throw(
			_(
				"No Raw Material warehouse found for To Employee {0}. Configure a Warehouse "
				"with Warehouse Type = Raw Material and Employee = {0}."
			).format(frappe.bold(doc.to_employee))
		)


def _issued_before_save(doc):
	before = doc.get_doc_before_save() if hasattr(doc, "get_doc_before_save") else None
	return bool(before and before.get("chain_issue_stock_entry"))


def _check_issue_frozen(doc):
	before = doc.get_doc_before_save() if hasattr(doc, "get_doc_before_save") else None
	if not before:
		return

	changed = []
	for field in FROZEN_AFTER_ISSUE:
		old, new = before.get(field), doc.get(field)
		if field in ("source_qty", "source_alloy_qty"):
			same = flt(old, _precision()) == flt(new, _precision())
		elif field in (
			"is_chain_subcontracting",
			"multiple_metal_converter",
			"is_melting_loss",
		):
			same = cint(old) == cint(new)
		else:
			same = (old or None) == (new or None)
		if not same:
			changed.append(_(doc.meta.get_label(field)))

	if _allocation_key(before) != _allocation_key(doc):
		# Server-owned and read-only once issued, so a different table can only come from a
		# client script -- the form's target_item handler used to empty it. Put back the
		# rows the Issue entry moved rather than refuse a save the user did nothing wrong in.
		doc.set(
			"source_batch_details",
			[
				{"batch": row.get("batch"), "qty": row.get("qty")}
				for row in before.get("source_batch_details") or []
			],
		)
	if _alloy_key(before) != _alloy_key(doc):
		# Likewise the alloy batches Issue moved.
		doc.set(
			"alloy_batch_details",
			[
				{"batch": row.get("batch"), "qty": row.get("qty")}
				for row in before.get("alloy_batch_details") or []
			],
		)

	if changed:
		frappe.throw(
			_(
				"{0} cannot be changed after Issue: the metal has already been handed over "
				"in {1}."
			).format(
				", ".join(changed), frappe.bold(before.get("chain_issue_stock_entry"))
			),
			title=_("Already Issued"),
		)


def _allocation_key(doc):
	return [
		(row.get("batch"), flt(row.get("qty"), _precision()))
		for row in _source_rows(doc)
	]


def _alloy_key(doc):
	return [
		(row.get("batch"), flt(row.get("qty"), _precision()))
		for row in _alloy_rows(doc)
	]


def _clear_alloy(doc):
	"""A chain conversion carries no alloy; the API does not clear hidden fields."""
	doc.source_alloy_check = 0
	doc.source_alloy = None
	doc.source_alloy_qty = None
	doc.source_alloy_batch = None
	doc.target_alloy_check = 0
	doc.target_alloy = None
	doc.target_alloy_qty = 0
	doc.alloy_batch_details = []


def _set_employee_alloy(doc):
	"""Before Issue: size the alloy an employee needs, else carry none.

	An employee making a lower purity (the Target Metal Purity) gets our alloy with the metal,
	sized as the normal conversion sizes it. The figure is always recomputed -- never taken
	from the form -- and Source Alloy is left for the user to pick (``update_alloy_betch`` then
	allocates its batches). A Draft saves without it: Issue refuses it
	(``_employee_alloy_issue_errors``). The Target Item and Target Qty wait for Receive. Every
	other chain conversion carries no alloy, as before.
	"""
	precision = _precision()
	alloy_qty = employee_alloy_qty(doc, precision)
	if alloy_qty <= 0:
		_clear_alloy(doc)
		return
	doc.source_alloy_check = 1
	doc.source_alloy_qty = alloy_qty
	doc.target_alloy_check = 0
	doc.target_alloy = None
	doc.target_alloy_qty = 0
	if not doc.get("source_alloy"):
		# No alloy item, so no batches of it: drop any left from an earlier pick.
		doc.alloy_batch_details = []


def after_validate(doc):
	"""Last step of ``validate``: show the allocated batch and run Issue when it is due."""
	if not is_chain(doc):
		return
	if doc.get("workflow_state") == DRAFT_STATE and chain_issued(doc):
		# Back to Draft with an Issue still linked: only the Cancel Issue transition
		# leads here (validate_workflow refuses any other Issue -> Draft change).
		run_cancel_issue(doc)
		return
	rows = _source_rows(doc)
	if not chain_issued(doc):
		doc.batch = rows[0].batch if rows else None
	if doc.get("workflow_state") == ISSUE_STATE and not chain_issued(doc):
		run_issue(doc)


# ---------------------------------------------------------------------------
# Issue
# ---------------------------------------------------------------------------


def run_issue(doc):
	validate_issue(doc)
	doc.chain_issue_stock_entry = make_issue_stock_entry(doc)
	if is_subcontracted(doc):
		doc.chain_purchase_order = make_subcontracting_po(doc)


def run_cancel_issue(doc):
	"""Undo an Issue that has not been received (the Cancel Issue action).

	The Issue transfer is cancelled through its controller, so ERPNext refuses when the
	metal has already moved on from the work warehouse; a draft PO is deleted. The
	document is a Draft again -- its allocation still holds, the metal being back in the
	department -- to be corrected and issued afresh. A submitted PO belongs to the buying
	team and stops it, as it stops a cancel after Receive.
	"""
	po = doc.get("chain_purchase_order")
	po_status = frappe.db.get_value("Purchase Order", po, "docstatus") if po else None
	if po_status == 1:
		frappe.throw(
			_("Cancel Purchase Order {0} before cancelling the Issue.").format(
				frappe.bold(po)
			),
			title=_("Purchase Order Submitted"),
		)

	# Already cancelled by hand is fine: _cancel_stock_entry only cancels a live entry.
	_cancel_stock_entry(doc.chain_issue_stock_entry)
	if po_status == 0:
		# force: this conversion still links the PO until the save in progress is written.
		frappe.delete_doc("Purchase Order", po, force=True, ignore_permissions=True)

	doc.chain_issue_stock_entry = None
	doc.chain_purchase_order = None
	# A target typed in the Issue state described a receipt that will not happen now.
	doc.target_item = None
	doc.target_qty = 0
	doc.chain_process_loss_qty = 0
	# An employee's alloy was sized for that target and came back with the metal.
	_clear_alloy(doc)


def validate_issue(doc):
	"""Spec 11: everything the Issue transfer (and, subcontracted, the PO) needs, reported
	together."""
	if doc.is_new():
		frappe.throw(_("Save the conversion before issuing it."))

	errors = []
	manufacturing, subcontracting = get_department_chain_flags(doc.department)
	precision = _precision()
	subcontracted = is_subcontracted(doc)

	if not doc.employee:
		errors.append(_("Employee is not selected."))
	if not doc.department:
		errors.append(_("The Employee's Department could not be determined."))
	elif not manufacturing:
		errors.append(
			_("Department {0} is not eligible for Chain Manufacturing.").format(
				frappe.bold(doc.department)
			)
		)
	elif subcontracted and not subcontracting:
		errors.append(
			_("Department {0} is not eligible for Chain Subcontracting.").format(
				frappe.bold(doc.department)
			)
		)
	if not is_chain(doc):
		errors.append(_("Is Chain Manufacturing must be Yes."))
	if not doc.source_item:
		errors.append(_("Source Item is not selected."))
	if flt(doc.source_qty, precision) <= 0:
		errors.append(_("Source Qty must be greater than zero."))
	if not doc.source_warehouse:
		errors.append(_("The Employee's Department has no Raw Material warehouse."))
	if subcontracted:
		errors.extend(_supplier_issue_errors(doc, precision))
	else:
		if not doc.to_employee:
			errors.append(_("To Employee is not selected."))
		elif not doc.to_warehouse:
			errors.append(_("The To Employee has no Raw Material warehouse."))
		errors.extend(_chosen_touch_purity_errors(doc))

	rows = _source_rows(doc)
	if not rows:
		errors.append(_("No batch is allocated for the Source Item."))
	elif doc.source_item and doc.source_warehouse:
		allocated = flt(sum(flt(row.qty) for row in rows), precision)
		if abs(allocated - flt(doc.source_qty, precision)) > _qty_unit(precision):
			errors.append(
				_(
					"The allocated batches hold {0}, not the Source Qty {1}. Save again."
				).format(fmt3(allocated), fmt3(doc.source_qty))
			)
		batch_items = dict(
			frappe.get_all(
				"Batch",
				filters={"name": ["in", list({row.batch for row in rows})]},
				fields=["name", "item"],
				as_list=True,
			)
		)
		for row in rows:
			if batch_items.get(row.batch) != doc.source_item:
				errors.append(
					_("Batch {0} does not belong to Source Item {1}.").format(
						frappe.bold(row.batch), frappe.bold(doc.source_item)
					)
				)
				continue
			available = flt(
				get_batch_qty(batch_no=row.batch, warehouse=doc.source_warehouse)
			)
			if flt(row.qty, precision) - available > _qty_unit(precision):
				errors.append(
					_("Batch {0} has only {1} in {2}; {3} is needed.").format(
						frappe.bold(row.batch),
						fmt3(available),
						doc.source_warehouse,
						fmt3(row.qty),
					)
				)

	errors.extend(_employee_alloy_issue_errors(doc, precision))

	if errors:
		frappe.throw("<br>".join(errors), title=_("Cannot Issue"))


def _chosen_touch_purity_errors(doc):
	"""An employee's Target Metal Touch and Purity, mandatory at Issue: the Target Item is
	picked only at Receive, so they are what tells whether alloy must go with the metal."""
	touch, purity = doc.get("chain_metal_touch"), doc.get("chain_metal_purity")
	if not (touch and purity):
		return [
			_(
				"Target Metal Touch and Target Metal Purity are mandatory: they decide the "
				"alloy issued to the employee with the metal."
			)
		]
	errors = []
	purity_touch = frappe.db.get_value("Attribute Value", purity, "metal_touch")
	if purity_touch and purity_touch != touch:
		errors.append(
			_("Target Metal Purity {0} belongs to Metal Touch {1}, not {2}.").format(
				frappe.bold(purity), frappe.bold(purity_touch), frappe.bold(touch)
			)
		)
	if not _purity_percentage(purity):
		errors.append(
			_(
				"Purity Percentage is missing on Target Metal Purity {0}, so the alloy it "
				"needs cannot be calculated."
			).format(frappe.bold(purity))
		)
	return errors


def _employee_alloy_issue_errors(doc, precision):
	"""An employee making a lower purity must be given the alloy with the metal: the Source
	Alloy, its Alloy Qty (the normal conversion's figure) and batches holding it."""
	purities = employee_alloy_purities(doc)
	if not purities:
		return []
	needed = employee_alloy_qty(doc, precision)
	if needed <= 0:
		return []
	if not doc.get("source_alloy"):
		return [
			_(
				"Source Alloy is mandatory: converting {0} {1} ({2}%) to {3} {4} ({5}%) needs {6} "
				"of alloy, issued to the employee with the metal."
			).format(
				flt(doc.source_qty, precision),
				doc.source_item,
				purities[0],
				doc.chain_metal_touch,
				doc.chain_metal_purity,
				purities[1],
				needed,
			)
		]

	errors = []
	alloy_qty = flt(doc.get("source_alloy_qty"), precision)
	if abs(alloy_qty - needed) > _qty_unit(precision):
		errors.append(
			_("Alloy Qty {0} is not the {1} that {2} of {3} needs. Save again.").format(
				fmt3(alloy_qty), fmt3(needed), fmt3(doc.source_qty), doc.source_item
			)
		)
	rows = _alloy_rows(doc)
	allocated = flt(sum(flt(row.qty) for row in rows), precision)
	if abs(allocated - alloy_qty) > _qty_unit(precision):
		errors.append(
			_(
				"The allocated batches of {0} hold {1}, not the Alloy Qty {2}. Save again."
			).format(doc.source_alloy, fmt3(allocated), fmt3(alloy_qty))
		)
	if not rows or not doc.source_warehouse:
		return errors

	batch_items = dict(
		frappe.get_all(
			"Batch",
			filters={"name": ["in", list({row.batch for row in rows})]},
			fields=["name", "item"],
			as_list=True,
		)
	)
	for row in rows:
		if batch_items.get(row.batch) != doc.source_alloy:
			errors.append(
				_("Batch {0} does not belong to Source Alloy {1}.").format(
					frappe.bold(row.batch), frappe.bold(doc.source_alloy)
				)
			)
			continue
		available = flt(
			get_batch_qty(batch_no=row.batch, warehouse=doc.source_warehouse)
		)
		if flt(row.qty, precision) - available > _qty_unit(precision):
			errors.append(
				_("Batch {0} has only {1} in {2}; {3} is needed.").format(
					frappe.bold(row.batch),
					fmt3(available),
					doc.source_warehouse,
					fmt3(row.qty),
				)
			)
	return errors


def _supplier_issue_errors(doc, precision):
	"""What a subcontracted Issue needs beyond the transfer: the supplier and its PO item."""
	errors = []
	if not doc.chain_supplier:
		errors.append(_("Supplier is not selected."))
	elif not doc.chain_supplier_warehouse:
		errors.append(_("The Supplier has no Raw Material warehouse."))
	po_uom, whole_number = _po_item_uom()
	if not po_uom:
		errors.append(
			_(
				"Item {0}, which the Purchase Order is raised for, does not exist."
			).format(frappe.bold(CHAIN_SC_PO_ITEM))
		)
	elif whole_number and not float(flt(doc.source_qty, precision)).is_integer():
		# PurchaseOrder.validate refuses a fraction in a whole-number UOM -- after the
		# Issue transfer was already booked, so the whole Issue would roll back there.
		errors.append(
			_(
				"Item {0} is in {1}, a whole-number UOM, so Source Qty {2} cannot go on "
				"its Purchase Order. Set the item's Stock UOM to Gram."
			).format(
				frappe.bold(CHAIN_SC_PO_ITEM),
				frappe.bold(po_uom),
				fmt3(doc.source_qty),
			)
		)
	return errors


def make_issue_stock_entry(doc):
	"""Department RM -> the work warehouse, one row per allocated batch.

	The entry type and its header name who receives the metal.
	"""
	rows = _sorted_allocations(
		doc.source_item, doc.source_warehouse, _source_allocations(doc)
	)
	if is_subcontracted(doc):
		se_type = ISSUE_TO_SUPPLIER_SE_TYPE
		header = {"subcontractor": doc.chain_supplier}
	else:
		se_type = ISSUE_TO_EMPLOYEE_SE_TYPE
		header = {"to_employee": doc.to_employee}
	extra_items = []
	if issued_alloy_qty(doc):
		# The alloy a lower-purity target needs goes to the employee with the metal.
		extra_items.append(
			(
				doc.source_alloy,
				_sorted_allocations(
					doc.source_alloy, doc.source_warehouse, _alloy_allocations(doc)
				),
			)
		)
	return _make_transfer(
		doc,
		se_type=se_type,
		header=header,
		item_code=doc.source_item,
		rows=rows,
		from_wh=doc.source_warehouse,
		to_wh=work_warehouse(doc),
		extra_items=extra_items,
	)


def make_subcontracting_po(doc):
	"""A draft PO for the subcontractor's service, priced and submitted by buying.

	The shape of Gemstone Conversion's ``create_fg_subcontracting_po``, with dates that
	cannot precede today (a back-dated conversion would fail ERPNext's Required By check)
	and the "Subcontracting" purchase type, which gives it the job-work GST template
	(``doc_events.purchase_order.set_gst_details``).
	"""
	today = nowdate()
	po = frappe.new_doc("Purchase Order")
	po.supplier = doc.chain_supplier
	po.company = doc.company
	po.transaction_date = today
	po.schedule_date = today
	po.purchase_type = CHAIN_SC_PURCHASE_TYPE
	po.branch = doc.branch
	po.custom_branch = doc.branch
	po.custom_metal_conversion = doc.name

	company_address = _linked_address("Company", doc.company)
	supplier_address = _linked_address("Supplier", doc.chain_supplier)
	if company_address:
		# Purchase Order has no company_address (Gemstone's assignment is a no-op);
		# billing_address is the field set_gst_details reads.
		po.billing_address = company_address
	if supplier_address:
		po.supplier_address = supplier_address

	po.append(
		"items",
		{
			"item_code": CHAIN_SC_PO_ITEM,
			"qty": flt(doc.source_qty, _precision()),
			# Billed per gram issued, in the item's own stock UOM: a purchase UOM would
			# need a conversion row and could be a whole-number one.
			"uom": _po_item_uom()[0],
			"conversion_factor": 1,
			"schedule_date": today,
		},
	)
	# System-generated: the operator issuing metal need not hold buying rights.
	po.flags.ignore_permissions = True
	po.save()
	return po.name


def _po_item_uom():
	"""``(stock_uom, must_be_whole_number)`` of the PO service item; ``(None, 0)`` if missing.

	ERPNext ships "Nos" as whole-number, which is why ``add_metal_conversion_chain_sc``
	creates the item in Gram; a site that has it in a whole-number UOM is told so at Issue.
	"""
	uom = frappe.db.get_value("Item", CHAIN_SC_PO_ITEM, "stock_uom")
	if not uom:
		return None, 0
	return uom, cint(frappe.db.get_value("UOM", uom, "must_be_whole_number"))


def _linked_address(link_doctype, link_name):
	return frappe.db.get_value(
		"Dynamic Link",
		{"link_doctype": link_doctype, "link_name": link_name, "parenttype": "Address"},
		"parent",
	)


# ---------------------------------------------------------------------------
# Receive
# ---------------------------------------------------------------------------


def validate_receive(doc):
	"""Spec 16, from ``before_submit``: a chain conversion is submitted only by Receive.

	Receive lands on Submitted -- the state a plain submit lands on too -- so the state
	cannot tell the two apart. What only Receive has is a completed Issue: the Issue state's
	sole submitting transition is Receive, and without an Issue there is nothing to receive.

	The Purchase Order is deliberately not read: buying prices and submits it on its own
	(spec 13) and spec 16 lists no PO check. So Receive neither waits for the PO or its
	invoice nor adds the job-work charge to the received item -- unlike Gemstone
	Conversion's subcontracted Resize (``get_subcontracting_pi_amount``). Decision recorded
	on PR #1433. An employee conversion has no PO at all.
	"""
	if not chain_issued(doc):
		frappe.throw(
			_(
				"A Chain Manufacturing conversion is submitted by its Receive action, after "
				"Issue."
			),
			title=_("Cannot Submit"),
		)

	errors = []
	precision = _precision()
	source_qty = flt(doc.source_qty, precision)
	target_qty = flt(doc.target_qty, precision)

	if (
		frappe.db.get_value("Stock Entry", doc.chain_issue_stock_entry, "docstatus")
		!= 1
	):
		errors.append(
			_("Issue Stock Entry {0} is not submitted.").format(
				frappe.bold(doc.chain_issue_stock_entry)
			)
		)
	if source_qty <= 0:
		errors.append(_("Source Qty is not available."))
	if not doc.target_item:
		errors.append(_("Target Item is not selected."))
	else:
		errors.extend(_chosen_target_mismatch(doc))
	if target_qty <= 0:
		errors.append(_("Target Qty must be greater than zero."))
	else:
		cap_error = _target_cap_error(doc, source_qty, target_qty, precision)
		if cap_error:
			errors.append(cap_error)
		else:
			errors.extend(_fine_metal_errors(doc, source_qty, target_qty, precision))
	work_wh = work_warehouse(doc)
	if not work_wh:
		errors.append(
			_("The Supplier has no Raw Material warehouse.")
			if is_subcontracted(doc)
			else _("The To Employee has no Raw Material warehouse.")
		)
	if not doc.source_warehouse:
		errors.append(
			_(
				"The Employee's Department has no Raw Material warehouse to receive the "
				"converted item into."
			)
		)

	if work_wh:
		for row in _source_rows(doc):
			available = flt(get_batch_qty(batch_no=row.batch, warehouse=work_wh))
			if flt(row.qty, precision) - available > _qty_unit(precision):
				errors.append(
					_("Batch {0} has only {1} of {2} in {3}; {4} was issued.").format(
						frappe.bold(row.batch),
						fmt3(available),
						doc.source_item,
						work_wh,
						fmt3(row.qty),
					)
				)
		if issued_alloy_qty(doc):
			for row in _alloy_rows(doc):
				available = flt(get_batch_qty(batch_no=row.batch, warehouse=work_wh))
				if flt(row.qty, precision) - available > _qty_unit(precision):
					errors.append(
						_(
							"Batch {0} has only {1} of {2} in {3}; {4} was issued."
						).format(
							frappe.bold(row.batch),
							fmt3(available),
							doc.source_alloy,
							work_wh,
							fmt3(row.qty),
						)
					)

	if errors:
		frappe.throw("<br>".join(errors), title=_("Cannot Receive"))


def _chosen_target_mismatch(doc):
	"""An employee's Target Item must be of the touch and purity the metal (and its alloy) was
	issued for. A target whose masters carry neither attribute is not checked."""
	if is_subcontracted(doc) or not (
		doc.get("chain_metal_touch") or doc.get("chain_metal_purity")
	):
		return []
	attributes = dict(
		frappe.get_all(
			"Item Variant Attribute",
			filters={
				"parent": doc.target_item,
				"attribute": ["in", ["Metal Touch", "Metal Purity"]],
			},
			fields=["attribute", "attribute_value"],
			as_list=True,
		)
	)
	target_touch = attributes.get("Metal Touch")
	target_purity = attributes.get("Metal Purity")
	mismatched = (
		target_touch
		and doc.get("chain_metal_touch")
		and target_touch != doc.chain_metal_touch
	) or (
		target_purity
		and doc.get("chain_metal_purity")
		and target_purity != doc.chain_metal_purity
	)
	if not mismatched:
		return []
	return [
		_(
			"Target Item {0} is {1} {2}, but the metal was issued to make {3} {4}. Choose a "
			"{3} {4} item."
		).format(
			frappe.bold(doc.target_item),
			target_touch or "",
			target_purity or "",
			doc.get("chain_metal_touch") or "",
			doc.get("chain_metal_purity") or "",
		)
	]


def _fine_metal_errors(doc, source_qty, target_qty, precision):
	"""A supplier cannot add gold: the target may not hold more fine metal than was issued.

	Fine metal is qty x Metal Purity. Skipped when either item has no purity on its masters
	-- the target is typed in, so this is the only physical bound there is. Whether the
	loss itself needs a limit or an approval is a business rule not yet set.
	"""
	if not doc.target_item:
		return []
	source_purity = _metal_purity(doc.source_item)
	target_purity = _metal_purity(doc.target_item)
	if not (source_purity and target_purity):
		return []
	issued_fine = flt(source_qty * source_purity / 100, precision)
	received_fine = flt(target_qty * target_purity / 100, precision)
	if received_fine - issued_fine <= _qty_unit(precision):
		return []
	return [
		_(
			"The target holds {0} of fine metal ({1} at {2}%) but only {3} was issued "
			"({4} at {5}%). Check the Target Item and Target Qty."
		).format(
			fmt3(received_fine),
			fmt3(target_qty),
			fmt3(target_purity),
			fmt3(issued_fine),
			fmt3(source_qty),
			fmt3(source_purity),
		)
	]


def _metal_purity(item_code):
	"""An item's Metal Purity in percent, or None when its masters carry none.

	The lookup ``metal_conversions.get_metal_purity_percentage`` makes, without its throw:
	a chain target need not be a metal variant.
	"""
	if not item_code:
		return None
	value = frappe.db.get_value(
		"Item Variant Attribute",
		{"parent": item_code, "attribute": "Metal Purity"},
		"attribute_value",
	)
	return _purity_percentage(value)


def _purity_percentage(attribute_value):
	"""A Metal Purity attribute value's Purity Percentage, or None when it has none."""
	if not attribute_value:
		return None
	return (
		flt(
			frappe.db.get_value("Attribute Value", attribute_value, "purity_percentage")
		)
		or None
	)


def chosen_target_purity(doc):
	"""The purity an employee makes, in percent: the Target Metal Purity chosen before Issue."""
	return _purity_percentage(doc.get("chain_metal_purity"))


def subcontracted_purities(doc):
	"""``(source_purity, target_purity)`` of a subcontracted chain conversion, else None.

	None too when either item has no purity on its masters: there is then no conversion to
	bound the target by, and Receive refuses it (``_target_cap_error``).
	"""
	if not (
		is_subcontracted(doc) and doc.get("source_item") and doc.get("target_item")
	):
		return None
	source_purity = _metal_purity(doc.source_item)
	target_purity = _metal_purity(doc.target_item)
	if not (source_purity and target_purity):
		return None
	return source_purity, target_purity


def employee_alloy_purities(doc):
	"""``(source_purity, target_purity)`` when an employee needs alloy from us, else None.

	An employee handed 24KT 99.9 to make 22KT 91.75 cannot add alloy of their own (a supplier
	can), so the alloy the normal conversion would consume goes with the metal at Issue. The
	target purity is the Target Metal Purity chosen before Issue; only a document issued
	without one (before that field existed) falls back to its Target Item's, so its Receive is
	refused rather than let through without alloy. None for a supplier, for a purity the same
	or higher, and when a purity is unknown -- those keep the weight rule.
	"""
	if not (is_chain(doc) and not is_subcontracted(doc)):
		return None
	if not doc.get("source_item"):
		return None
	source_purity = _metal_purity(doc.source_item)
	if doc.get("chain_metal_purity"):
		target_purity = chosen_target_purity(doc)
	elif chain_issued(doc):
		target_purity = _metal_purity(doc.get("target_item"))
	else:
		# Draft: the Target Item is picked at Receive; the purity decides.
		return None
	if source_purity and target_purity and target_purity < source_purity:
		return source_purity, target_purity
	return None


def employee_alloy_qty(doc, precision):
	"""The alloy an employee conversion needs: the normal conversion's figure
	(``MetalConversions.calculate_metal_conversion``), Source Qty x sp / tp - Source Qty,
	at posting precision. Zero when no alloy is needed."""
	purities = employee_alloy_purities(doc)
	if not purities:
		return 0.0
	source_qty = flt(doc.source_qty, precision)
	source_purity, target_purity = purities
	return flt(source_qty * source_purity / target_purity - source_qty, precision)


def issued_alloy_qty(doc):
	"""The alloy that went to the employee with the metal (0 when none did)."""
	if not (is_chain(doc) and not is_subcontracted(doc) and doc.get("source_alloy")):
		return 0.0
	return max(flt(doc.get("source_alloy_qty")), 0.0)


def _alloy_rows(doc):
	return [
		row
		for row in (doc.get("alloy_batch_details") or [])
		if row.get("batch") and flt(row.get("qty")) > 0
	]


def _alloy_allocations(doc):
	return [
		{"batch": row.get("batch"), "qty": flt(row.get("qty"))}
		for row in _alloy_rows(doc)
	]


def _alloy_added_by_supplier(doc):
	"""The purities when the supplier lowers the purity -- adds alloy of their own -- else None.

	24KT 99.9 issued, 22KT 91.75 returned: the supplier's alloy makes the target heavier than
	the source, so Target Qty may exceed Source Qty, up to what the purities convert it to.
	"""
	purities = subcontracted_purities(doc)
	if purities and purities[1] < purities[0]:
		return purities
	return None


def max_target_qty(doc, source_qty):
	"""The most a Receive may bring back: what ``source_qty`` converts to at the purities.

	The figure the regular conversion fills (``calculate_metal_conversion``), for a
	subcontracted conversion whose items carry purity. For an employee, the weight issued:
	the source plus the alloy that went with it.
	"""
	purities = subcontracted_purities(doc)
	if not purities:
		return flt(source_qty) + issued_alloy_qty(doc)
	source_purity, target_purity = purities
	return flt(source_qty) * source_purity / target_purity


def receive_split(doc, precision):
	"""``(consume_qty, loss_qty)``: the source the Repack consumes and the Process Loss.

	When the supplier added alloy, the Repack consumes the source metal the received fine
	metal came from (Target Qty x target purity / source purity) and the loss is the fine
	shortfall, in grams of the source item -- zero when the full conversion came back. The
	same holds for an employee given our alloy with the metal: the Repack consumes all of that
	alloy beside the source, so only source metal is lost.
	Otherwise the Repack consumes Target Qty and the loss is the weight not returned.
	"""
	source_qty = flt(doc.source_qty, precision)
	target_qty = flt(doc.target_qty, precision)
	# Alloy Qty, not issued_alloy_qty: a Draft shows its loss before Source Alloy is picked.
	purities = _alloy_added_by_supplier(doc) or (
		flt(doc.get("source_alloy_qty")) > 0 and employee_alloy_purities(doc)
	)
	if purities:
		source_purity, target_purity = purities
		consume_qty = min(
			source_qty, flt(target_qty * target_purity / source_purity, precision)
		)
	else:
		consume_qty = target_qty
	return consume_qty, flt(source_qty - consume_qty, precision)


def _target_cap_error(doc, source_qty, target_qty, precision):
	"""Why Target Qty is more than may come back, else None (one posting unit of slack).

	An employee returns at most the weight issued. A supplier may add alloy, so the weight
	is no bound: they return at most what the purities convert the source to, and without
	both purities that figure cannot be worked out, so Receive is refused.
	"""
	if not is_subcontracted(doc):
		return _employee_cap_error(doc, source_qty, target_qty, precision)

	purities = subcontracted_purities(doc)
	if not purities:
		missing = [
			item
			for item in (doc.get("source_item"), doc.get("target_item"))
			if item and not _metal_purity(item)
		]
		return _(
			"Metal Purity is missing on {0}, so the Target Qty it converts to cannot be "
			"calculated. Set the Purity Percentage on its Metal Purity attribute value."
		).format(", ".join(frappe.bold(item) for item in missing) or _("the items"))

	cap = max_target_qty(doc, source_qty)
	if target_qty - cap <= _qty_unit(precision):
		return None
	return _(
		"Target Qty {0} cannot be greater than {1}, what {2} of {3} ({4}%) converts to "
		"as {5} ({6}%)."
	).format(
		fmt3(target_qty),
		fmt3(cap),
		fmt3(source_qty),
		doc.source_item,
		fmt3(purities[0]),
		doc.target_item,
		fmt3(purities[1]),
	)


def _employee_cap_error(doc, source_qty, target_qty, precision):
	"""An employee returns at most what they were given: the source, plus the alloy that went
	with it when the purity made is lower -- an alloy they cannot do without."""
	alloy_qty = issued_alloy_qty(doc)
	purities = employee_alloy_purities(doc)
	if purities and not alloy_qty:
		return _(
			"Converting {0} ({1}%) to {2} ({3}%) needs {4} of alloy, which was not issued with "
			"the metal. Cancel Issue, set the Target Metal Touch, Target Metal Purity and "
			"Source Alloy, then Issue again."
		).format(
			doc.source_item,
			fmt3(purities[0]),
			doc.get("chain_metal_purity") or doc.target_item,
			fmt3(purities[1]),
			fmt3(employee_alloy_qty(doc, precision)),
		)
	if not alloy_qty:
		if target_qty - flt(source_qty) <= _qty_unit(precision):
			return None
		return _("Target Qty {0} cannot be greater than Source Qty {1}.").format(
			fmt3(target_qty), fmt3(source_qty)
		)
	cap = flt(flt(source_qty) + alloy_qty, precision)
	if target_qty - cap <= _qty_unit(precision):
		return None
	return _(
		"Target Qty {0} cannot be greater than {1}: the {2} of {3} and {4} of {5} issued to {6}."
	).format(
		fmt3(target_qty),
		fmt3(cap),
		fmt3(source_qty),
		doc.source_item,
		fmt3(alloy_qty),
		doc.source_alloy,
		doc.to_employee,
	)


def run_receive(doc):
	"""Repack -> Process Loss (when there is one) -> return to the issuing department."""
	precision = _precision()
	target_qty = flt(doc.target_qty, precision)
	consume_qty, loss_qty = receive_split(doc, precision)

	repack_rows, loss_rows = split_allocations(
		_source_allocations(doc), [consume_qty, max(loss_qty, 0)], precision
	)
	_check_covered(repack_rows, consume_qty, precision)
	_check_covered(loss_rows, max(loss_qty, 0), precision)

	# Before the first entry: each builder below still pins its own counter and Bins, which
	# are then re-entrant no-ops.
	_lock_receive(doc, loss_qty)

	repack = make_repack_stock_entry(doc, repack_rows, target_qty)
	# stock_entry too, so reports reading the conversion's own entry keep working.
	doc.db_set({"stock_entry": repack, "chain_repack_stock_entry": repack})

	if loss_qty > 0:
		from jewellery_erpnext.jewellery_erpnext.doctype.metal_conversions.doc_events.melting_loss import (
			make_process_loss_entry,
		)

		loss = make_process_loss_entry(
			doc,
			rows=loss_rows,
			loss_qty=loss_qty,
			source_wh=work_warehouse(doc),
		)
		doc.db_set("chain_loss_stock_entry", loss)

	transfer = make_final_transfer(doc, repack, target_qty)
	doc.db_set("chain_transfer_stock_entry", transfer)


def _lock_receive(doc, loss_qty):
	"""Every counter, then every Bin, the Receive cascade will touch -- once, up front.

	Receive mints up to three Stock Entry types. Pinned one entry at a time, the Process
	Loss and return counters were taken after the Repack's Bins: with per-type counters
	(``shard_stock_entry_naming_by_type``), a Receive holding a work-warehouse Bin and
	waiting for a counter could cycle with a transfer holding that counter and waiting for
	the Bin. ``preallocate_series_for_docs`` and ``lock_bins`` both sort what they are given.
	"""
	from jewellery_erpnext.jewellery_erpnext.doctype.metal_conversions.metal_conversions import (
		CONVERSION_SE_TYPE,
	)
	from jewellery_erpnext.jewellery_erpnext.lock_order import (
		lock_bins,
		preallocate_series_for_docs,
		series_stubs,
	)

	work_wh = work_warehouse(doc)
	types = [CONVERSION_SE_TYPE, RETURN_SE_TYPE]
	pairs = [
		(doc.source_item, work_wh),
		(doc.target_item, work_wh),
		(doc.target_item, doc.source_warehouse),
	]
	if issued_alloy_qty(doc):
		pairs.append((doc.source_alloy, work_wh))
	if loss_qty > 0:
		from jewellery_erpnext.jewellery_erpnext.doctype.gemstone_conversion.gemstone_conversion import (
			get_scrap_warehouse,
		)
		from jewellery_erpnext.jewellery_erpnext.doctype.metal_conversions.doc_events.melting_loss import (
			MELTING_LOSS_SE_TYPE,
			_resolve_loss_item,
		)

		types.append(MELTING_LOSS_SE_TYPE)
		pairs.append((_resolve_loss_item(doc), get_scrap_warehouse(doc.department)))

	preallocate_series_for_docs(*series_stubs(doc.company, *types))
	lock_bins(pairs)


def make_repack_stock_entry(doc, rows, target_qty):
	"""Source batches -> Target Item, both inside the work warehouse.

	Built from the regular conversion's lane helpers, so the entry is a
	"Repack-Metal Conversion" like any other: lane-tagged rows, priced by the lane pricer.
	"""
	from jewellery_erpnext.jewellery_erpnext.doctype.metal_conversions.metal_conversions import (
		CONVERSION_SE_TYPE,
		_append_lane_rows,
		_check_lane_owners,
		_conversion_header,
		lane_tag,
	)
	from jewellery_erpnext.jewellery_erpnext.lock_order import (
		lock_bins,
		preallocate_series_for_docs,
	)

	precision = _precision()
	work_wh = work_warehouse(doc)

	lanes = build_lanes(rows, get_batch_lane_map([row["batch"] for row in rows]))
	if not lanes:
		frappe.throw(_("No source batches are allocated for this document."))
	_check_lane_owners(lanes)
	split_conversion(lanes, target_qty, precision)

	# An employee's alloy went with the metal at Issue and is consumed here in full, each
	# lane taking its share by source qty, as the regular conversion shares it out.
	alloy_item, lane_alloy_rows = None, [[] for _ in lanes]
	alloy_qty = issued_alloy_qty(doc)
	if alloy_qty:
		alloy_item = doc.source_alloy
		needs = apportion(alloy_qty, [lane["source_qty"] for lane in lanes], precision)
		lane_alloy_rows = split_allocations(_alloy_allocations(doc), needs, precision)
		handed = flt(
			sum(flt(r["qty"]) for rows_ in lane_alloy_rows for r in rows_), precision
		)
		if abs(handed - flt(alloy_qty, precision)) > _qty_unit(precision):
			frappe.throw(
				_(
					"The issued alloy batches cover {0} of {1}, but {2} was issued. The Alloy "
					"Batch Details no longer match the Alloy Qty."
				).format(fmt3(handed), alloy_item, fmt3(alloy_qty))
			)

	_series_stub = frappe.new_doc("Stock Entry")
	_series_stub.company = doc.company
	_series_stub.stock_entry_type = CONVERSION_SE_TYPE
	preallocate_series_for_docs(_series_stub)
	pairs = [(doc.source_item, work_wh), (doc.target_item, work_wh)]
	if alloy_item:
		pairs.append((alloy_item, work_wh))
	lock_bins(pairs)

	se = frappe.get_doc(_conversion_header(doc, lanes))
	common = {
		"department": doc.department,
		"employee": doc.employee,
		"manufacturer": doc.manufacturer,
	}
	booked = 0.0
	for idx, lane in enumerate(lanes):
		booked = flt(
			booked
			+ _append_lane_rows(
				se,
				lane,
				lane_tag(lane["inventory_type"], lane["customer"], lane.get("batch")),
				common,
				source_item=doc.source_item,
				source_wh=work_wh,
				alloy_item=alloy_item,
				alloy_rows=lane_alloy_rows[idx],
				target_item=doc.target_item,
				target_wh=work_wh,
				precision=precision,
			),
			precision,
		)
	if abs(booked - target_qty) > _qty_unit(precision):
		frappe.throw(
			_("Target Qty {0} does not match the {1} booked in the Repack.").format(
				fmt3(target_qty), fmt3(booked)
			)
		)

	se.save()
	se.submit()
	return se.name


def make_final_transfer(doc, repack, target_qty):
	"""Work warehouse -> the issuing department's RM warehouse, carrying the batch the
	Repack minted (Gemstone Conversion's ``make_target_item_transfer_stock_entry``)."""
	precision = _precision()
	work_wh = work_warehouse(doc)
	rows = _produced_batches(repack, doc.target_item, work_wh)
	if not rows:
		rows = [{"batch": None, "qty": target_qty}]
	booked = flt(sum(flt(row["qty"]) for row in rows), precision)
	if abs(booked - target_qty) > _qty_unit(precision):
		frappe.throw(
			_("The Repack produced {0} of {1}, not the Target Qty {2}.").format(
				fmt3(booked), doc.target_item, fmt3(target_qty)
			)
		)
	return _make_transfer(
		doc,
		se_type=RETURN_SE_TYPE,
		item_code=doc.target_item,
		rows=_sorted_allocations(doc.target_item, work_wh, rows),
		from_wh=work_wh,
		to_wh=doc.source_warehouse,
	)


def _produced_batches(stock_entry, item_code, warehouse):
	"""``[{batch, qty}]`` the entry put into ``warehouse``, read from its bundles."""
	out = []
	for row in frappe.get_all(
		"Stock Entry Detail",
		filters={
			"parent": stock_entry,
			"item_code": item_code,
			"t_warehouse": warehouse,
		},
		fields=["transfer_qty", "batch_no", "serial_and_batch_bundle"],
		order_by="idx",
	):
		if row.serial_and_batch_bundle:
			entries = frappe.get_all(
				"Serial and Batch Entry",
				filters={"parent": row.serial_and_batch_bundle},
				fields=["batch_no", "qty"],
				order_by="idx",
			)
			if entries:
				out.extend(
					{"batch": entry.batch_no, "qty": abs(flt(entry.qty))}
					for entry in entries
					if entry.batch_no
				)
				continue
		out.append({"batch": row.batch_no, "qty": flt(row.transfer_qty)})
	return out


def _make_transfer(
	doc, *, se_type, item_code, rows, from_wh, to_wh, header=None, extra_items=None
):
	"""A Material Transfer of ``rows`` of one item, typed ``se_type``; ``header`` adds
	fields such as who receives it (``to_employee`` / ``subcontractor``). ``extra_items`` --
	``[(item_code, rows)]`` -- moves more items the same way in the same entry (an employee's
	alloy at Issue)."""
	from jewellery_erpnext.jewellery_erpnext.lock_order import (
		lock_bins,
		preallocate_series_for_docs,
	)

	precision = _precision()
	moves = [(item_code, rows)] + list(extra_items or [])
	_series_stub = frappe.new_doc("Stock Entry")
	_series_stub.company = doc.company
	_series_stub.stock_entry_type = se_type
	preallocate_series_for_docs(_series_stub)
	lock_bins([(code, wh) for code, _rows in moves for wh in (from_wh, to_wh)])

	se = frappe.get_doc(
		{
			"doctype": "Stock Entry",
			"stock_entry_type": se_type,
			"purpose": "Material Transfer",
			"company": doc.company,
			"branch": doc.branch,
			"department": doc.department,
			"manufacturer": doc.manufacturer,
			"custom_metal_conversion_reference": doc.name,
			"inventory_type": REGULAR_STOCK,
			"auto_created": 1,
			**(header or {}),
		}
	)
	for move_item, move_rows in moves:
		for row in move_rows:
			item = {
				"item_code": move_item,
				"qty": flt(row["qty"], precision),
				"s_warehouse": from_wh,
				"t_warehouse": to_wh,
				"inventory_type": REGULAR_STOCK,
				"department": doc.department,
				"employee": doc.employee,
				"manufacturer": doc.manufacturer,
			}
			if row.get("batch"):
				item.update({"batch_no": row["batch"], "use_serial_batch_fields": 1})
			se.append("items", item)

	se.save()
	se.submit()
	return se.name


def _check_covered(rows, need, precision):
	handed = flt(sum(flt(row["qty"]) for row in rows), precision)
	if abs(handed - flt(need, precision)) > _qty_unit(precision):
		frappe.throw(
			_(
				"The issued batches cover {0}, but {1} is needed. The Source Batch Details no "
				"longer match the Source Qty."
			).format(fmt3(handed), fmt3(need))
		)


# ---------------------------------------------------------------------------
# Cancel / delete
# ---------------------------------------------------------------------------


def cancel_chain(doc):
	"""Reverse a received chain conversion, last entry first.

	The final transfer consumes what the Repack made, so it goes first; the Repack and the
	Process Loss are found by the same back-reference the regular conversion's cancel uses;
	the Issue transfer goes last. A submitted Purchase Order belongs to the buying team and
	stops the whole cancel; a draft one is deleted.
	"""
	from jewellery_erpnext.jewellery_erpnext.doctype.metal_conversions.doc_events.melting_loss import (
		cancel_melting_loss_stock_entries,
	)
	from jewellery_erpnext.jewellery_erpnext.doctype.metal_conversions.metal_conversions import (
		cancel_conversion_stock_entries,
	)

	po = doc.get("chain_purchase_order")
	po_status = frappe.db.get_value("Purchase Order", po, "docstatus") if po else None
	if po_status == 1:
		frappe.throw(
			_("Cancel Purchase Order {0} before cancelling this conversion.").format(
				frappe.bold(po)
			),
			title=_("Purchase Order Submitted"),
		)

	_lock_chain_entries(doc)
	_cancel_stock_entry(doc.get("chain_transfer_stock_entry"))
	cancel_melting_loss_stock_entries(doc)
	cancel_conversion_stock_entries(doc)
	_cancel_stock_entry(doc.get("chain_issue_stock_entry"))

	if po_status == 0:
		frappe.delete_doc("Purchase Order", po, ignore_permissions=True)
		doc.db_set("chain_purchase_order", None)


def _lock_chain_entries(doc):
	"""Every Bin the cancel cascade will touch, sorted, before the first entry is cancelled.

	Each entry's own cancel orders only its own Bins, so across the four the sequence was
	unsorted: a Cancel holding the work-warehouse Bin and reaching for the department Bin
	could cycle with an Issue of the same item going the other way. Cancel mints no names,
	so there is no counter to pin.
	"""
	from jewellery_erpnext.jewellery_erpnext.lock_order import lock_bins

	entries = frappe.get_all(
		"Stock Entry",
		filters={"custom_metal_conversion_reference": doc.name, "docstatus": 1},
		pluck="name",
	)
	if not entries:
		return
	rows = frappe.get_all(
		"Stock Entry Detail",
		filters={"parent": ["in", entries]},
		fields=["item_code", "s_warehouse", "t_warehouse"],
	)
	lock_bins(
		[
			(row.item_code, warehouse)
			for row in rows
			for warehouse in (row.s_warehouse, row.t_warehouse)
			if warehouse
		]
	)


def _cancel_stock_entry(name):
	if name and frappe.db.get_value("Stock Entry", name, "docstatus") == 1:
		frappe.get_doc("Stock Entry", name).cancel()


def guard_trash(doc):
	"""Refuse to delete a conversion while its Issue keeps metal with the employee or
	supplier.

	A cancelled conversion, and one whose Issue entry is no longer submitted, may go.
	"""
	if doc.docstatus == 2 or not chain_issued(doc):
		return
	if (
		frappe.db.get_value("Stock Entry", doc.chain_issue_stock_entry, "docstatus")
		!= 1
	):
		return
	frappe.throw(
		_(
			"This conversion has issued metal in {0}. Receive it, or ask a System Manager "
			"to use Cancel Issue, before deleting it."
		).format(frappe.bold(doc.chain_issue_stock_entry)),
		title=_("Already Issued"),
	)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _source_rows(doc):
	return [
		row
		for row in (doc.get("source_batch_details") or [])
		if row.get("batch") and flt(row.get("qty")) > 0
	]


def _source_allocations(doc):
	return [{"batch": row.batch, "qty": flt(row.qty)} for row in _source_rows(doc)]


def _sorted_allocations(item_code, warehouse, rows):
	from jewellery_erpnext.jewellery_erpnext.lock_order import stock_lock_key

	return sorted(
		rows, key=lambda row: stock_lock_key(item_code, warehouse, row.get("batch"))
	)


def _precision():
	from jewellery_erpnext.jewellery_erpnext.doctype.metal_conversions.metal_conversions import (
		_qty_precision,
	)

	return _qty_precision()


def _qty_unit(precision):
	from jewellery_erpnext.jewellery_erpnext.doctype.metal_conversions.metal_conversions import (
		_qty_unit as unit,
	)

	return unit(precision)
