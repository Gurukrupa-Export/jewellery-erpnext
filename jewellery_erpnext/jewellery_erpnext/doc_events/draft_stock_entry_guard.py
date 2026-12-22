"""A draft Stock Entry and a draft Employee IR / Department IR may not hold one job together.

An IR reads what an operation holds and moves the job on; a draft Stock Entry is material somebody
is about to add to, or take from, that same operation. Whichever is saved first must be submitted
or deleted before the other can go on:

* an Employee / Department IR (Issue and Receive, on save and on submit) is refused while a draft
  Stock Entry names one of its operations -- :func:`refuse_while_stock_entry_draft`;
* a Stock Entry, made by hand or by the app, is refused while a draft Employee / Department IR
  holds its work order -- :func:`refuse_while_ir_draft`.

Before this only a hand-made WORK ORDER entry was checked, and only against a draft IR. A draft
transfer never stopped the IR, which finished the operation and left the draft behind: on
kggk-prod on 8 Dec 2026 all eight draft WORK ORDER transfers named an operation already left.

Never counted: entries of the EOD sync. Its drafts name operations of many work orders, and the
"Unresolved" ones cannot be submitted at all, so counting them would freeze those jobs.
"""

import frappe
from frappe import _
from frappe.utils import cint, cstr, escape_html

from jewellery_erpnext.utils import bulk_map

EOD_SOURCE_FIELD = "custom_eod_sync_source"


def outstanding_stock_entry_drafts(mops):
	"""Draft Stock Entries booked to any of ``mops``, oldest first; EOD sync drafts excluded.

	Reads the header operation, which is indexed: every entry booked to one operation carries it
	there (``set_manufacturing_refs``). Stock Entry Detail has no index on its own copy.
	"""
	mops = sorted({m for m in mops or () if m})
	if not mops:
		return []
	not_eod = (
		f"AND IFNULL({EOD_SOURCE_FIELD}, '') = ''"
		if frappe.db.has_column("Stock Entry", EOD_SOURCE_FIELD)
		else ""
	)
	return frappe.db.sql(
		f"""
		SELECT name, stock_entry_type, manufacturing_operation, manufacturing_work_order,
			owner, creation
		FROM `tabStock Entry`
		WHERE manufacturing_operation IN %(mops)s AND docstatus = 0 {not_eod}
		ORDER BY creation, name
		""",
		{"mops": mops},
		as_dict=True,
	)


def stock_entry_draft_message(draft):
	"""Why an IR is refused by ``draft``, a row of :func:`outstanding_stock_entry_drafts`."""
	return _(
		"Operation {0} of work order {1} has a draft Stock Entry {2} ({3}, created {4} by {5}). "
		"Submit {2} first, or delete it if it is not needed, before an Employee IR or Department "
		"IR for this operation."
	).format(
		_b(draft.manufacturing_operation),
		_b(draft.manufacturing_work_order),
		_b(draft.name),
		_b(draft.stock_entry_type),
		frappe.format(draft.creation, {"fieldtype": "Datetime"}),
		_b(draft.owner),
	)


def refuse_while_stock_entry_draft(doc, table):
	"""Employee / Department IR ``before_validate`` (save and submit): throw while a draft Stock
	Entry is booked to an operation in ``table``. This branch has no current-operation guard, which
	carries the rule on the others."""
	drafts = outstanding_stock_entry_drafts(
		row.get("manufacturing_operation") for row in doc.get(table) or []
	)
	if drafts:
		frappe.throw(
			"<br>".join(stock_entry_draft_message(d) for d in drafts),
			title=_("Draft Stock Entry On This Operation"),
		)


def refuse_while_ir_draft(se):
	"""Stock Entry save / submit: throw while a draft Employee / Department IR holds its job."""
	if frappe.flags.in_eod_mop_sync or se.get(EOD_SOURCE_FIELD):
		return
	# Posted by the submit of an IR (loss, injection, tagging transfer): that IR has passed its own
	# checks, and another stale draft must not make it fail half way.
	if cint(se.get("auto_created")) and (
		se.get("employee_ir") or se.get("department_ir")
	):
		return

	drafts = _outstanding_ir_drafts(_work_orders(se))
	if not drafts:
		return
	frappe.throw(
		"<br>".join(
			_(
				"Work order {0} is on draft {1} {2} (created {3} by {4}). Submit {2} first, or "
				"delete it if it is not needed, before this Stock Entry."
			).format(
				_b(d.manufacturing_work_order),
				_(d.doctype),
				_b(d.name),
				frappe.format(d.creation, {"fieldtype": "Datetime"}),
				_b(d.owner),
			)
			for d in drafts
		),
		title=_("Draft IR On This Work Order"),
	)


def _work_orders(se):
	"""The work orders ``se`` is booked to: its header's, and its operations' (header and rows)."""
	mops = {se.get("manufacturing_operation")}
	mops.update(row.get("manufacturing_operation") for row in se.get("items") or [])
	mops.discard(None)
	mops.discard("")
	mwos = {se.get("manufacturing_work_order")}
	if mops:
		mwos.update(
			mop.manufacturing_work_order
			for mop in bulk_map(
				"Manufacturing Operation", list(mops), ["manufacturing_work_order"]
			).values()
		)
	return sorted(m for m in mwos if m)


def _outstanding_ir_drafts(mwos):
	"""Draft Employee IRs and Department IRs with a row on any of ``mwos``."""
	drafts = []
	if not mwos:
		return drafts
	for doctype in ("Department IR", "Employee IR"):
		rows = frappe.db.sql(
			f"""
			SELECT DISTINCT ir.name, ir.owner, ir.creation, o.manufacturing_work_order
			FROM `tab{doctype} Operation` o
			INNER JOIN `tab{doctype}` ir ON ir.name = o.parent
			WHERE o.manufacturing_work_order IN %(mwos)s
				AND o.parenttype = %(doctype)s
				AND ir.docstatus = 0
			ORDER BY ir.creation, ir.name
			""",
			{"mwos": mwos, "doctype": doctype},
			as_dict=True,
		)
		for row in rows:
			row.doctype = doctype
		drafts += rows
	return drafts


def _b(value):
	return frappe.bold(escape_html(cstr(value))) if cstr(value) else _("(blank)")
