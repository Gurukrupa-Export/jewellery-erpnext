"""Add source and target totals to the Stock Entry header, for Repack entries.

A Repack consumes on some rows and produces on others. The material totals
(``custom_total_metal_weight`` and the rest) add every row, so 0.090 g in and 0.090 g out
reads 0.180. These keep the sides apart, per material: Total Source Metal Qty / Total Target
Metal Qty, and the same for diamond, finding and gemstone. Set on every save by
``customization/utils/material_weights.set_source_target_qty``.

The six material totals go on the left and these eight on the right. They need a section
of their own: they used to share one with the Items table, and a column break there would
halve the table. ``field_order_utils`` explains why both the saved form order and the
``insert_after`` chain are written. Each total shows only when it is greater than 0.

Submitted entries are never saved again, so the existing Repacks are filled here. That runs
in primary-key batches with a commit after each, leaves ``modified`` alone, and writes only
rows whose totals differ, so a second run changes nothing. Ad-hoc entry point::

    bench --site <site> execute jewellery_erpnext.patches.add_stock_entry_source_target_qty_fields.execute
"""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from jewellery_erpnext.jewellery_erpnext.customization.utils.material_weights import (
	SIDE_MATERIALS,
	SIDES,
	SOURCE_TARGET_FIELDS,
	VARIANT_BUCKETS,
)
from jewellery_erpnext.patches.field_order_utils import (
	rewrite_field_order,
	rewrite_insert_after_chain,
)

DOCTYPE = "Stock Entry"
ANCHOR = "custom_total_gemstone_pcs"
FIELDS = tuple(
	(fieldname, f"Total {key.replace('_', ' ').title()} Qty")
	for key, fieldname in SOURCE_TARGET_FIELDS.items()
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
	"custom_total_diamond_pcs",
	"custom_total_gemstone_pcs",
	COLUMN_BREAK,
	*(fieldname for fieldname, _label in FIELDS),
	END_SECTION,
]
REPACK_ONLY = tuple(fieldname for fieldname, _label in FIELDS)
TOTALS = [name for name in BLOCK if name not in dict(LAYOUT_FIELDS)]


def _shown_when(fieldname):
	"""``depends_on``: a total of 0 is hidden; the source and target totals also need a Repack."""
	has_value = f"doc.{fieldname}>0"
	if fieldname in REPACK_ONLY:
		return f'eval:doc.purpose=="Repack" && {has_value}'
	return f"eval:{has_value}"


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
				"depends_on": _shown_when(fieldname),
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
	_set_property("custom_total_metal_weight", "insert_after", SECTION)
	for fieldname in TOTALS:
		_set_property(fieldname, "depends_on", _shown_when(fieldname))


def _set_property(fieldname, prop, value):
	"""A Property Setter, not the Custom Field: gke_customization's fixture owns the weight
	fields and resets them on every migrate, and a setter outranks it."""
	name = frappe.db.exists(
		"Property Setter",
		{"doc_type": DOCTYPE, "field_name": fieldname, "property": prop},
	)
	if name:
		frappe.db.set_value("Property Setter", name, "value", value)
		return
	frappe.make_property_setter(
		{
			"doctype": DOCTYPE,
			"fieldname": fieldname,
			"property": prop,
			"value": value,
			"property_type": "Data",
		},
		is_system_generated=False,
		validate_fields_for_doctype=False,
	)


def _side_totals():
	"""``{fieldname: SQL sum}`` over Stock Entry Detail, the twin of ``source_target_qty``."""
	sums = {}
	for side, warehouse in SIDES.items():
		on_side = f"IFNULL({warehouse}, '') <> ''"
		for material in SIDE_MATERIALS:
			variants = ", ".join(
				f"'{variant}'" for variant, bucket in VARIANT_BUCKETS.items() if bucket == material
			)
			sums[SOURCE_TARGET_FIELDS[f"{side}_{material}"]] = (
				f"ROUND(SUM(IF({on_side} AND custom_variant_of IN ({variants}), qty, 0)), 3)"
			)
	return sums


def backfill():
	sums = _side_totals()
	selected = ", ".join(f"{expression} AS {field}" for field, expression in sums.items())
	assigned = ", ".join(f"se.{field} = totals.{field}" for field in sums)
	changed = " OR ".join(f"IFNULL(se.{field}, 0) <> totals.{field}" for field in sums)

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
			f"""
			UPDATE `tabStock Entry` se
			JOIN (
				SELECT parent, {selected}
				FROM `tabStock Entry Detail`
				WHERE parent IN %(names)s AND parenttype = 'Stock Entry'
				GROUP BY parent
			) totals ON totals.parent = se.name
			SET {assigned}
			WHERE {changed}
			""",
			{"names": tuple(names)},
		)
		frappe.db.commit()
		last = names[-1]
