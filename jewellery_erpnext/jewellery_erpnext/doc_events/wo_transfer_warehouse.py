"""Fixed warehouses and cell-process check for a manual "Material Transfer (WORK ORDER)".

Source: the user's department Raw Material warehouse. Target: by the operation's status -- Not
Started goes to the user's department Manufacturing (WO) warehouse, WIP to the operation's
employee's Manufacturing warehouse. For a cell department the user's Employee ``custom_operation``
must equal the operation's ``operation``. The form fills and locks the fields
(public/js/doctype_js/stock_entry.js); this module is the server-side enforcement.

Applies only to a person saving or submitting the entry itself (not auto-created entries, the
Material Request builder, or background jobs), same gate as ``validate_stock_entry_type_permission``.

Diamond / gemstone pcs (``validate_transfer_pcs``): stones that a Make Receive took out of a work
order into the department RM warehouse come back through this manual transfer. When the transfer
brings back no more carats than that Make Receive released, it may not bring back more pcs either,
or the operation gains stones that never existed (MOP-2610-H561JH: 5 pcs released, 6 sent back,
header 70 against a BOM of 69). Extra carats mean fresh stones from department stock, which stay
allowed. The check is per item across its batches, so pcs moved between batches of the same item
are not blocked. A System Manager may save over the cap: an issue can itself carry the wrong count
(MOP-2612-0D3E97: Material Request and issue 1 pc, BOM and packet 2 pcs, corrected on the way back
by MAT-STE-112294), and that correction must stay possible.
"""

import frappe
from frappe import _
from frappe.utils import cint, cstr, flt

from jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry_type import (
	_is_direct_user_save,
)

SE_TYPE = "Material Transfer (WORK ORDER)"
RECEIVE_SE_TYPE = "Material Receive (WORK ORDER)"
# Item code prefixes that carry pcs (same rule as the Make Receive popup's ``is_pcs_item``).
PCS_PREFIXES = ("D", "G")
QTY_TOLERANCE = 0.0005


def _user_employee(user):
	return frappe.db.get_value(
		"Employee",
		{"user_id": user, "status": "Active"},
		["name", "department", "custom_operation"],
		as_dict=True,
	)


def _is_cell_department(department):
	if not department or not frappe.get_meta("Department").has_field(
		"custom_is_cell_department"
	):
		return False
	return bool(
		cint(frappe.db.get_value("Department", department, "custom_is_cell_department"))
	)


def _single_warehouse(label, **filters):
	names = frappe.get_all(
		"Warehouse", filters={**filters, "disabled": 0}, pluck="name", order_by="name"
	)
	if len(names) == 1:
		return names[0]
	if not names:
		frappe.throw(
			_("No {0} is configured. Please contact the administrator.").format(label)
		)
	frappe.throw(
		_("More than one {0} is configured ({1}). Keep a single one.").format(
			label, ", ".join(names)
		)
	)


def _department_warehouse(department, warehouse_type, label):
	names = frappe.get_all(
		"Warehouse",
		filters={
			"department": department,
			"warehouse_type": warehouse_type,
			"disabled": 0,
			"employee": ("in", ("", None)),
		},
		pluck="name",
		order_by="name",
	)
	if len(names) == 1:
		return names[0]
	if not names:
		frappe.throw(
			_("No {0} is configured for department {1}.").format(label, department)
		)
	frappe.throw(
		_("More than one {0} is configured for department {1} ({2}).").format(
			label, department, ", ".join(names)
		)
	)


def _expected_target(mop, department):
	"""Target warehouse for an operation by status; None when the status carries no fixed target."""
	if mop.status == "Not Started":
		return _department_warehouse(department, "Manufacturing", _("WO warehouse"))
	if mop.status == "WIP":
		if not mop.employee:
			if mop.get("subcontractor"):
				frappe.throw(
					_(
						"Manufacturing Operation {0} is with a subcontractor; use the subcontracting transfer."
					).format(mop.name)
				)
			frappe.throw(
				_("Manufacturing Operation {0} is WIP but has no employee.").format(
					mop.name
				)
			)
		return _single_warehouse(
			_("Manufacturing warehouse of employee {0}").format(mop.employee),
			employee=mop.employee,
			warehouse_type="Manufacturing",
		)
	return None


def _is_system_manager(user=None):
	return "System Manager" in frappe.get_roles(user or frappe.session.user)


@frappe.whitelist()
def get_transfer_warehouses(manufacturing_operation=None):
	"""For the form.

	Normal users (with an Employee + department): the locked source and, for the given
	operation, the locked target, both from the user's own department.
	System Managers: values suggested from the operation's own department, left editable.
	"""
	mop = None
	if manufacturing_operation:
		mop = frappe.db.get_value(
			"Manufacturing Operation",
			manufacturing_operation,
			["name", "status", "employee", "subcontractor", "department"],
			as_dict=True,
		)

	if _is_system_manager():
		dept = mop.department if mop else None
		if not dept:
			return {"editable": 1}
		out = {"editable": 1, "source": None, "target": None}
		# Suggestions only: a missing / ambiguous warehouse must not block a System Manager.
		try:
			out["source"] = _department_warehouse(
				dept, "Raw Material", _("Raw Material warehouse")
			)
			out["target"] = _expected_target(mop, dept)
		except frappe.ValidationError:
			frappe.clear_messages()
		return out

	emp = _user_employee(frappe.session.user)
	if not emp or not emp.department:
		return {}
	out = {
		"source": _department_warehouse(
			emp.department, "Raw Material", _("Raw Material warehouse")
		),
		"target": None,
	}
	if mop:
		out["target"] = _expected_target(mop, emp.department)
	return out


def _applies(doc):
	if doc.get("stock_entry_type") != SE_TYPE or not _is_direct_user_save(doc):
		return None
	if _is_system_manager():
		return None
	emp = _user_employee(frappe.session.user)
	return emp if emp and emp.department else None


def _row_mop(doc, row):
	return (
		cstr(row.get("manufacturing_operation")).strip()
		or cstr(doc.get("manufacturing_operation")).strip()
	)


def _mops(doc):
	names = {m for m in (_row_mop(doc, r) for r in doc.get("items") or ()) if m}
	header = cstr(doc.get("manufacturing_operation")).strip()
	if header:
		names.add(header)
	if not names:
		return {}
	rows = frappe.get_all(
		"Manufacturing Operation",
		filters={"name": ("in", list(names))},
		fields=["name", "status", "employee", "operation", "subcontractor"],
	)
	return {r.name: r for r in rows}


def validate_transfer_warehouses(doc, method=None):
	emp = _applies(doc)
	if not emp:
		return

	source = _department_warehouse(
		emp.department, "Raw Material", _("Raw Material warehouse")
	)
	mops = _mops(doc)
	targets = {}

	def target_for(name):
		if name not in targets:
			mop = mops.get(name)
			targets[name] = _expected_target(mop, emp.department) if mop else None
		return targets[name]

	doc.from_warehouse = source
	header_target = target_for(cstr(doc.get("manufacturing_operation")).strip())
	if header_target:
		doc.to_warehouse = header_target

	for row in doc.get("items") or ():
		if not row.get("s_warehouse"):
			row.s_warehouse = source
		elif row.s_warehouse != source:
			frappe.throw(
				_(
					"Row {0}: Source Warehouse must be {1}, the Raw Material warehouse of your department."
				).format(row.idx, source)
			)
		expected = target_for(_row_mop(doc, row))
		if not expected:
			continue
		if not row.get("t_warehouse"):
			row.t_warehouse = expected
		elif row.t_warehouse != expected:
			frappe.throw(
				_(
					"Row {0}: Target Warehouse must be {1} for Manufacturing Operation {2}."
				).format(row.idx, expected, _row_mop(doc, row))
			)


def validate_cell_process(doc, method=None):
	emp = _applies(doc)
	if not emp or not _is_cell_department(emp.department):
		return
	mops = _mops(doc)
	for row in doc.get("items") or ():
		name = _row_mop(doc, row)
		mop = mops.get(name)
		if mop and (not emp.custom_operation or emp.custom_operation != mop.operation):
			frappe.throw(
				_(
					"Your assigned process does not match the current process of the Manufacturing Operation. "
					"You cannot transfer material against this Work Order."
				),
				title=_("Process Mismatch"),
			)


def _pcs(value):
	"""``Stock Entry Detail.pcs`` is a Data field ('5', '', None)."""
	return cint(flt(value))


def _transfer_keys(doc):
	"""Group the entry's pcs rows by (work order, item, source warehouse), all batches together.

	Returns ``{key: {"qty", "pcs", "idx"}}`` with ``idx`` the first row of the group.
	"""
	header_mwo = cstr(doc.get("manufacturing_work_order")).strip()
	out = {}
	for row in doc.get("items") or ():
		item_code = cstr(row.get("item_code"))
		if not item_code or item_code[0] not in PCS_PREFIXES:
			continue
		batch_no = cstr(row.get("batch_no")).strip()
		s_warehouse = cstr(row.get("s_warehouse")).strip()
		mwo = cstr(row.get("custom_manufacturing_work_order")).strip() or header_mwo
		if not (batch_no and s_warehouse and mwo):
			continue
		key = (mwo, item_code, s_warehouse)
		group = out.setdefault(key, {"qty": 0.0, "pcs": 0, "idx": row.get("idx")})
		group["qty"] += flt(row.get("qty"))
		group["pcs"] += _pcs(row.get("pcs"))
	return out


def _fetch_pool_rows(keys, exclude=None):
	"""Submitted Make Receive rows into, and WO transfer rows out of, each key's warehouse.

	Joined on the header work order: a Make Receive row carries no row-level work order.
	"""
	if not keys:
		return []
	mwos = sorted({k[0] for k in keys})
	items = sorted({k[1] for k in keys})
	warehouses = sorted({k[2] for k in keys})
	return frappe.db.sql(
		"""
		SELECT se.manufacturing_work_order AS mwo, se.stock_entry_type AS se_type,
			d.item_code, d.batch_no, d.s_warehouse, d.t_warehouse, d.qty,
			CAST(NULLIF(d.pcs, '') AS UNSIGNED) AS pcs
		FROM `tabStock Entry` se
		INNER JOIN `tabStock Entry Detail` d
			ON d.parent = se.name AND d.parenttype = 'Stock Entry'
		WHERE se.docstatus = 1
		  AND se.name != %(exclude)s
		  AND se.manufacturing_work_order IN %(mwos)s
		  AND se.stock_entry_type IN %(se_types)s
		  AND d.item_code IN %(items)s
		  AND (
			(se.stock_entry_type = %(receive)s AND d.t_warehouse IN %(warehouses)s)
			OR (se.stock_entry_type = %(transfer)s AND d.s_warehouse IN %(warehouses)s)
		  )
		""",
		{
			"exclude": exclude or "",
			"mwos": mwos,
			"se_types": (RECEIVE_SE_TYPE, SE_TYPE),
			"items": items,
			"warehouses": warehouses,
			"receive": RECEIVE_SE_TYPE,
			"transfer": SE_TYPE,
		},
		as_dict=True,
	)


def _released_pool(rows):
	"""Net (qty, pcs) still released into each department warehouse per work order and item.

	A Make Receive row into the warehouse adds; a WO transfer row out of it subtracts.
	Returns ``{(mwo, item, warehouse): {"qty", "pcs", "received"}}``, where
	``received`` says whether any Make Receive fed the key at all.
	"""
	pool = {}
	for r in rows:
		if r.get("se_type") == RECEIVE_SE_TYPE:
			key, sign = (r.mwo, r.item_code, r.t_warehouse), 1
		elif r.get("se_type") == SE_TYPE:
			key, sign = (r.mwo, r.item_code, r.s_warehouse), -1
		else:
			continue
		p = pool.setdefault(key, {"qty": 0.0, "pcs": 0, "received": False})
		p["qty"] += sign * flt(r.qty)
		p["pcs"] += sign * _pcs(r.pcs)
		if sign > 0:
			p["received"] = True
	return pool


def find_excess_pcs(transfer_keys, pool):
	"""Groups that bring back no more carats than were released but more pcs.

	Returns a list of ``(key, group, released)`` tuples; empty when the entry is fine.
	"""
	out = []
	for key, group in transfer_keys.items():
		released = pool.get(key)
		if not released or not released["received"]:
			# Never released by a Make Receive: fresh department stock, no cap.
			continue
		rel_qty = max(0.0, flt(released["qty"]))
		rel_pcs = max(0, cint(released["pcs"]))
		if flt(group["qty"]) > rel_qty + QTY_TOLERANCE:
			# More carats than released: fresh stones are joining, pcs may rise too.
			continue
		if cint(group["pcs"]) > rel_pcs:
			out.append((key, group, {"qty": rel_qty, "pcs": rel_pcs}))
	return out


def validate_transfer_pcs(doc, method=None):
	"""A manual WO transfer may not return more stones than Make Receive released."""
	if doc.get("stock_entry_type") != SE_TYPE or not _is_direct_user_save(doc):
		return
	if _is_system_manager():
		# Correcting a wrong issue count (see module docstring) is a supervised action.
		return
	keys = _transfer_keys(doc)
	if not keys:
		return
	pool = _released_pool(_fetch_pool_rows(list(keys), exclude=doc.get("name")))
	excess = find_excess_pcs(keys, pool)
	if not excess:
		return
	(mwo, item_code, _wh), group, released = excess[0]
	frappe.throw(
		_(
			"Row {0}: Make Receive released only {1} pcs ({2} ct) of {3} for {4}; "
			"this entry carries {5} pcs. Enter the pcs that were actually received, or ask a "
			"System Manager to post it if the issue itself carried the wrong count."
		).format(
			group["idx"],
			released["pcs"],
			flt(released["qty"], 3),
			item_code,
			mwo,
			group["pcs"],
		),
		title=_("Pcs exceed Make Receive"),
	)
