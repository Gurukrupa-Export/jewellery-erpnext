import json

import frappe

# Sales Order and Sales Invoice both showed Title alone in its own header column, because a
# column break sat right after `title` at the top of the header. Each fix only edits the
# existing doctype-level field_order Property Setter, does nothing when the layout is already
# right, and is safe to re-run. No other field is moved.


def execute():
	fix_sales_order()
	fix_sales_invoice()


def fix_sales_order():
	"""Title sits at the top of the header, and the column break that follows it in stock
	ERPNext (`column_break_yvzv`) ends up right after it, giving Title a column of its own.
	Two layouts lead there:

	- the break is listed in field_order right after `title` (a Customize Form change moved
	  both to the top of the header), or
	- the break is missing from field_order (the setter predates v16), so Frappe places it
	  after its stock predecessor, `title`.

	Either way, put the break where stock ERPNext has it (between `represents_company` and
	`inter_company_order_reference`). A break already listed anywhere else is left alone."""
	doctype = "Sales Order"
	column_break = "column_break_yvzv"
	header_end = "column_break_7"

	ps, order = _get_field_order(doctype)
	if not order:
		return
	if "title" not in order or header_end not in order:
		return

	if column_break in order:
		break_idx = order.index(column_break)
		if break_idx != order.index("title") + 1 or break_idx > order.index(header_end):
			return
		order.pop(break_idx)

	if "represents_company" in order:
		order.insert(order.index("represents_company") + 1, column_break)
	elif "inter_company_order_reference" in order:
		order.insert(order.index("inter_company_order_reference"), column_break)
	else:
		return

	_save_field_order(doctype, ps, order)


def fix_sales_invoice():
	"""The field_order setter predates v16: it still lists v15's `col_break23` (removed in v16)
	and does not list v16's `column_break_imbx`. Frappe places a field missing from field_order
	after its stock predecessor, `title`, which sits at the top of the header here. Put the
	break where `col_break23` was (between `customer_group` and `is_internal_customer`, as in
	stock ERPNext), which also restores the More Information column split. Acts only while the
	break is missing from field_order."""
	doctype = "Sales Invoice"
	column_break = "column_break_imbx"
	old_column_break = "col_break23"

	ps, order = _get_field_order(doctype)
	if not order or column_break in order:
		return

	if old_column_break in order:
		order[order.index(old_column_break)] = column_break
	elif "is_internal_customer" in order:
		order.insert(order.index("is_internal_customer"), column_break)
	else:
		return

	_save_field_order(doctype, ps, order)


def _get_field_order(doctype):
	ps = frappe.db.get_value(
		"Property Setter",
		{"doc_type": doctype, "property": "field_order", "doctype_or_field": "DocType"},
		["name", "value"],
		as_dict=True,
	)
	if not ps or not ps.value:
		return None, None
	return ps, json.loads(ps.value)


def _save_field_order(doctype, ps, order):
	frappe.db.set_value(
		"Property Setter", ps.name, "value", json.dumps(order), update_modified=False
	)
	frappe.clear_cache(doctype=doctype)
