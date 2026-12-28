"""Add Total Source Qty / Total Target Qty to the Stock Entry header, for Repack entries.

A Repack consumes on some rows and produces on others. The material totals
(``custom_total_metal_weight`` and the rest) add every row, so 0.090 g in and 0.090 g out
reads 0.180. These two keep the sides apart. Set on every save by
``customization/utils/material_weights.set_source_target_qty``.

The header then carries eight totals, laid out four left and four right. They need a section
of their own: they used to share one with the Items table, and a column break there would
halve the table. ``field_order_utils`` explains why both the saved form order and the
``insert_after`` chain are written.

Submitted entries are never saved again, so the existing Repacks are filled here. That runs
in primary-key batches with a commit after each, leaves ``modified`` alone, and writes only
rows whose totals differ, so a second run changes nothing. Ad-hoc entry point::

    bench --site <site> execute jewellery_erpnext.patches.add_stock_entry_source_target_qty_fields.execute
"""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from jewellery_erpnext.patches.field_order_utils import (
	rewrite_field_order,
	rewrite_insert_after_chain,
)

DOCTYPE = "Stock Entry"
ANCHOR = "custom_total_gemstone_pcs"
FIELDS = (
	("custom_total_source_qty", "Total Source Qty"),
	("custom_total_target_qty", "Total Target Qty"),
)
BATCH = 5000

SECTION = "custom_totals_section"
COLUMN_BREAK = "custom_totals_column_break"
# Keeps the Update Rate and Availability button that follows out of the right column.
END_SECTION = "custom_totals_end_section"

LAYOUT_FIELDS = (
	(SECTION, "Section Break"),
	(COLUMN_BREAK, "Column Break"),
	(END_SECTION, "Section Break"),
)

BLOCK_ANCHOR = "custom_mop_items"
BLOCK = [
	SECTION,
	"custom_total_metal_weight",
	"custom_total_diamond_weight",
	"custom_total_finding_weight",
	"custom_total_gemstone_weight",
	COLUMN_BREAK,
	"custom_total_diamond_pcs",
	"custom_total_gemstone_pcs",
	"custom_total_source_qty",
	"custom_total_target_qty",
	END_SECTION,
]


def _fields():
	"""Chained, not both on ``ANCHOR``: a shared anchor orders differently per site."""
	out = []
	previous = ANCHOR
	for fieldname, label in FIELDS:
		out.append(
			{
				"fieldname": fieldname,
				"fieldtype": "Float",
				"label": label,
				"insert_after": previous,
				"depends_on": 'eval:doc.purpose=="Repack"',
				"read_only": 1,
				"module": "Jewellery Erpnext",
			}
		)
		previous = fieldname
	for fieldname, fieldtype in LAYOUT_FIELDS:
		out.append(
			{
				"fieldname": fieldname,
				"fieldtype": fieldtype,
				# Placeholder: the real position is written by arrange_totals.
				"insert_after": ANCHOR,
				"module": "Jewellery Erpnext",
			}
		)
	return out


def execute():
	create_custom_fields({DOCTYPE: _fields()}, ignore_validate=True)
	arrange_totals()
	frappe.clear_cache(doctype=DOCTYPE)
	backfill()


def arrange_totals():
	rewrite_field_order(DOCTYPE, BLOCK)
	rewrite_insert_after_chain(DOCTYPE, BLOCK, BLOCK_ANCHOR)
	_pin_insert_after("custom_total_metal_weight", SECTION)


def _pin_insert_after(fieldname, value):
	"""gke_customization's fixture resets this anchor on every migrate; the setter outranks it."""
	name = frappe.db.exists(
		"Property Setter",
		{"doc_type": DOCTYPE, "field_name": fieldname, "property": "insert_after"},
	)
	if name:
		frappe.db.set_value("Property Setter", name, "value", value)
		return
	frappe.make_property_setter(
		{
			"doctype": DOCTYPE,
			"fieldname": fieldname,
			"property": "insert_after",
			"value": value,
			"property_type": "Data",
		},
		is_system_generated=False,
		validate_fields_for_doctype=False,
	)


def backfill():
	last = ""
	while True:
		names = frappe.db.sql_list(
			f"""
			SELECT name FROM `tabStock Entry`
			WHERE purpose = 'Repack' AND name > %(last)s
			ORDER BY name
			LIMIT {BATCH}
			""",
			{"last": last},
		)
		if not names:
			break
		frappe.db.sql(
			"""
			UPDATE `tabStock Entry` se
			JOIN (
				SELECT
					parent,
					ROUND(SUM(IF(IFNULL(s_warehouse, '') <> '', qty, 0)), 3) AS source_qty,
					ROUND(SUM(IF(IFNULL(t_warehouse, '') <> '', qty, 0)), 3) AS target_qty
				FROM `tabStock Entry Detail`
				WHERE parent IN %(names)s AND parenttype = 'Stock Entry'
				GROUP BY parent
			) totals ON totals.parent = se.name
			SET
				se.custom_total_source_qty = totals.source_qty,
				se.custom_total_target_qty = totals.target_qty
			WHERE IFNULL(se.custom_total_source_qty, 0) <> totals.source_qty
				OR IFNULL(se.custom_total_target_qty, 0) <> totals.target_qty
			""",
			{"names": tuple(names)},
		)
		frappe.db.commit()
		last = names[-1]
