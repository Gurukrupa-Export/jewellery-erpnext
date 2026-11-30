import json

import frappe

# A site-level Customize Form change moved Sales Order `title` and the column break that
# follows it (`column_break_yvzv`) to the top of the header, so Title sat alone in its own
# column. Keep Title at the top of the first column and put the column break back where
# stock ERPNext has it (between `represents_company` and `inter_company_order_reference`).
#
# Only touches the existing field_order Property Setter, and only when the break still sits
# right after `title` in the header. Safe to re-run.

COLUMN_BREAK = "column_break_yvzv"
HEADER_END = "column_break_7"


def execute():
	ps = frappe.db.get_value(
		"Property Setter",
		{
			"doc_type": "Sales Order",
			"property": "field_order",
			"doctype_or_field": "DocType",
		},
		["name", "value"],
		as_dict=True,
	)
	if not ps or not ps.value:
		return

	order = json.loads(ps.value)
	if "title" not in order or COLUMN_BREAK not in order or HEADER_END not in order:
		return

	title_idx = order.index("title")
	break_idx = order.index(COLUMN_BREAK)
	if break_idx != title_idx + 1 or break_idx > order.index(HEADER_END):
		return

	order.pop(break_idx)

	if "represents_company" in order:
		order.insert(order.index("represents_company") + 1, COLUMN_BREAK)
	elif "inter_company_order_reference" in order:
		order.insert(order.index("inter_company_order_reference"), COLUMN_BREAK)
	else:
		return

	frappe.db.set_value(
		"Property Setter", ps.name, "value", json.dumps(order), update_modified=False
	)
	frappe.clear_cache(doctype="Sales Order")
