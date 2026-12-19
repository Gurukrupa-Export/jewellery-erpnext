"""Stock Reconciliation: only the Items table collapses.

ERPNext's ``sb9`` section holds the "Get Physical Stock Reconciliation" button, the Items
table, the Item Group summary and Grand Total (Gram). Only the table is meant to collapse,
so it gets a section of its own::

    sb9                          button, Auto Creation           (always visible)
    custom_items_section         "Items", collapsible -> items
    custom_items_summary_section                     -> Item Group summary, Grand Total

The Items section stays open while the table is empty and collapses once items are in.

WHY THE ``field_order`` PROPERTY SETTER
---------------------------------------
``Meta.sort_fields`` moves a custom Section Break to the END of the section named in its
``insert_after``, so ``insert_after`` alone cannot put one between the button and the
table. Both sections are therefore placed in the ``field_order`` Property Setter (see
``field_order_utils``). The KGGK sites already carry one from Customize Form; where there
is none, one is written from the current field order.

Also removes the ``sb9`` label / collapsible Property Setters that
``stock_reconciliation_collapsible_items_and_comparison_columns`` wrote where it already ran.

Idempotent.
"""

import json

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.custom.doctype.property_setter.property_setter import make_property_setter

from jewellery_erpnext.patches.field_order_utils import rewrite_field_order

PARENT = "Stock Reconciliation"

BLOCK = [
	"custom_get_child_stock_reconcilliation",
	"custom_auto_creation",
	"custom_items_section",
	"items",
	"custom_items_summary_section",
	"custom_item_group_summary",
	"custom_grand_total_gram",
]


def execute():
	frappe.db.delete(
		"Property Setter",
		{
			"doc_type": PARENT,
			"field_name": "sb9",
			"property": ["in", ["label", "collapsible", "collapsible_depends_on"]],
		},
	)

	create_custom_fields(
		{
			PARENT: [
				{
					"fieldname": "custom_items_section",
					"fieldtype": "Section Break",
					"label": "Items",
					"collapsible": 1,
					"collapsible_depends_on": "eval:!(doc.items || []).length",
					"insert_after": "custom_auto_creation",
					"module": "Jewellery Erpnext",
				},
				{
					"fieldname": "custom_items_summary_section",
					"fieldtype": "Section Break",
					"insert_after": "items",
					"module": "Jewellery Erpnext",
				},
			]
		},
		ignore_validate=True,
	)

	frappe.clear_cache(doctype=PARENT)
	meta = frappe.get_meta(PARENT)
	block = [name for name in BLOCK if meta.has_field(name)]

	if not rewrite_field_order(PARENT, block):
		_write_field_order(meta, block)

	frappe.clear_cache(doctype=PARENT)


def _write_field_order(meta, block):
	"""No ``field_order`` Property Setter yet: write one from the current order."""
	order = [df.fieldname for df in meta.fields]
	members = set(block)
	insert_at = min(order.index(name) for name in block if name in order)
	insert_at = sum(1 for name in order[:insert_at] if name not in members)
	remaining = [name for name in order if name not in members]
	make_property_setter(
		PARENT,
		None,
		"field_order",
		json.dumps(remaining[:insert_at] + block + remaining[insert_at:]),
		"Data",
		for_doctype=True,
		validate_fields_for_doctype=False,
	)
