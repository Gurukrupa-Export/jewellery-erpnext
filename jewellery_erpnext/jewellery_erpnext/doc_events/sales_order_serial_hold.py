"""One serial is one piece: keep it on a single open Sales Order.

When a save puts a serial on an order while another draft already holds it, the user may
close that whole draft (with a reason) and carry on; its other serials are released. The reason travels on the document as
``__so_close_reason``, so closing the old order and saving the new one share one
transaction: if the save fails, the old order stays open. A submitted order is never
closed from here.
"""

import frappe
from frappe import _
from frappe.utils import now_datetime

from jewellery_erpnext.jewellery_erpnext.doc_events.serial_reference import (
	clear_serial_reference,
)

CLOSE_ROLE = "Sales Manager"
REASON_KEY = "__so_close_reason"


def check_serial_hold(doc):
	"""Run before the BOMs are built, so a refused save creates none."""
	_guard_closed_order(doc)

	holds = _get_holds(doc)
	if not holds:
		return

	reason = (doc.get(REASON_KEY) or "").strip()
	blocked = [h for h in holds if not h["can_close"]]
	if blocked or not reason:
		frappe.throw(
			"<br>".join(_describe(h) for h in (blocked or holds)),
			title=_("Sales Order already created"),
		)

	for name in sorted({h["sales_order"] for h in holds}):
		_close(
			name, {h["serial_no"] for h in holds if h["sales_order"] == name}, reason
		)
	# A later save of the same object (background BOM job) must not reuse the answer.
	doc.set(REASON_KEY, None)


@frappe.whitelist()
def get_serial_holds(doc):
	"""The orders already holding this unsaved document's serials, for the form's question."""
	doc = frappe.get_doc(frappe.parse_json(doc))
	doc.check_permission("create" if doc.is_new() else "write")
	if not doc.is_new():
		doc.load_doc_before_save()
	return _get_holds(doc)


def _serials(doc):
	return {
		row.serial_no.strip()
		for row in (doc.get("items") if doc else []) or []
		if (row.serial_no or "").strip()
	}


def _get_holds(doc):
	"""Open orders holding a serial that this save adds to ``doc``."""
	if doc.docstatus != 0:
		return []

	# Only newly added serials: drafts that already share one must stay editable.
	before = None if doc.is_new() else doc.get_doc_before_save()
	added = _serials(doc) - _serials(before)
	if not added:
		return []

	so = frappe.qb.DocType("Sales Order")
	item = frappe.qb.DocType("Sales Order Item")
	rows = (
		frappe.qb.from_(item)
		.inner_join(so)
		.on(so.name == item.parent)
		.select(so.name, so.docstatus, so.owner, item.serial_no)
		.distinct()
		.where(item.serial_no.isin(list(added)))
		.where(so.name != (doc.name or ""))
		.where(so.custom_closed == 0)
		# A delivered or closed order no longer holds the piece (it may have come back).
		.where(
			(so.docstatus == 0)
			| (
				(so.docstatus == 1)
				& (so.per_delivered < 100)
				& so.status.notin(["Closed", "Completed"])
			)
		)
		.orderby(so.name)
	).run(as_dict=True)

	is_manager = CLOSE_ROLE in frappe.get_roles()
	serials = _serials(doc)
	# Once per order: an order sharing many serials would otherwise be read once for each.
	left_out = {name: _left_out(name, serials) for name in {r.name for r in rows}}
	return [
		{
			"sales_order": r.name,
			"serial_no": r.serial_no,
			"docstatus": r.docstatus,
			"can_close": r.docstatus == 0
			and (is_manager or r.owner == frappe.session.user),
			"left_out": left_out[r.name],
		}
		for r in rows
	]


def _left_out(sales_order, serials):
	"""What closing ``sales_order`` drops: its rows that the new order does not carry."""
	return [
		(row.serial_no or "").strip() or row.item_code
		for row in frappe.get_all(
			"Sales Order Item",
			filters={"parent": sales_order, "parenttype": "Sales Order"},
			fields=["serial_no", "item_code", "custom_is_subcontracting_charge_row"],
			order_by="idx",
		)
		if not row.custom_is_subcontracting_charge_row
		and (row.serial_no or "").strip() not in serials
	]


def _describe(hold):
	message = _("Serial No {0} is already in Sales Order {1} ({2}).").format(
		frappe.bold(hold["serial_no"]),
		frappe.bold(hold["sales_order"]),
		_("Submitted") if hold["docstatus"] else _("Draft"),
	)
	if hold["docstatus"]:
		return message + " " + _("Cancel or close it first.")
	if not hold["can_close"]:
		return message + " " + _("Only its creator or a Sales Manager can close it.")
	return message + " " + _("Save from the form to close it with a reason.")


def _close(name, serials, reason):
	"""Close a draft, switch off its BOM copies and free every serial on it."""
	from jewellery_erpnext.jewellery_erpnext.doc_events.sales_order import (
		is_bom_job_pending,
	)

	if is_bom_job_pending(name):
		frappe.throw(
			_(
				"BOMs for Sales Order {0} are still being created. Try again shortly."
			).format(name)
		)

	old = frappe.get_doc("Sales Order", name, for_update=True)
	if old.docstatus != 0:
		frappe.throw(_("Sales Order {0} is no longer a draft.").format(name))

	old.db_set(
		{
			"custom_closed": 1,
			"status": "Closed",  # so the status filter and reports do not count it as Draft
			"custom_closed_reason": reason,
			"custom_closed_by": frappe.session.user,
			"custom_closed_on": now_datetime(),
		}
	)
	old.add_comment(
		"Info",
		_("Closed: Serial No {0} moved to a new Sales Order. Reason: {1}").format(
			", ".join(sorted(serials)), frappe.utils.escape_html(reason)
		),
	)
	_deactivate_boms([row.bom for row in old.items if row.bom], name)
	clear_serial_reference(old)


def _deactivate_boms(boms, sales_order):
	"""Switch off the old order's own draft copies; never a serial's BOM or a shared one."""
	for bom in set(boms):
		if (
			frappe.db.get_value("BOM", bom, "docstatus") != 0
			or frappe.db.exists("Serial No", {"custom_bom_no": bom})
			or frappe.db.exists(
				"Sales Order Item", {"bom": bom, "parent": ["!=", sales_order]}
			)
		):
			continue
		frappe.db.set_value("BOM", bom, {"is_active": 0, "is_default": 0})


def _guard_closed_order(doc):
	"""A closed order is history; and only this module may mark one closed."""
	was_closed = not doc.is_new() and frappe.db.get_value(
		"Sales Order", doc.name, "custom_closed"
	)
	if was_closed:
		frappe.throw(
			_("This Sales Order is closed and cannot be changed or submitted.")
		)
	doc.custom_closed = 0
	doc.custom_closed_reason = doc.custom_closed_by = doc.custom_closed_on = None
