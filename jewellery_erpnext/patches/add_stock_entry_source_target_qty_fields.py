"""Add source, target and alloy totals to the Stock Entry header.

A Repack consumes on some rows and produces on others. The material totals
(``custom_total_metal_weight`` and the rest) add every row, so 0.090 g in and 0.090 g out
reads 0.180. These keep the sides apart, per material: Total Source Metal Qty / Total Target
Metal Qty, and the same for alloy, diamond, finding and gemstone. Set on every save by
``customization/utils/material_weights.set_source_target_qty``.

Alloy items are variants of ``M`` like the gold they are melted with, so they were counted as
metal. Total Alloy Weight, shown on every purpose, takes them out by their item group.

The seven material totals go on the left, the source and target ones on the right. They need
a section of their own: they used to share one with the Items table, and a column break there
would halve the table. ``field_order_utils`` explains why both the saved form order and the
``insert_after`` chain are written. Each total shows only when it is greater than 0.

Submitted entries are never saved again, so the existing Repacks are filled here, and so are
Total Metal Weight and Total Alloy Weight on existing entries that contain alloy. That runs in
primary-key batches with a commit after each, leaves ``modified`` alone, and writes only rows
whose totals differ, so a second run changes nothing. Ad-hoc entry point::

    bench --site <site> execute jewellery_erpnext.patches.add_stock_entry_source_target_qty_fields.execute
"""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from jewellery_erpnext.jewellery_erpnext.customization.utils.material_weights import (
	ALLOY_ITEM_GROUP,
	SIDE_MATERIALS,
	SIDES,
	SOURCE_TARGET_FIELDS,
	TARGET_FIELDS,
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
ALLOY_FIELD = TARGET_FIELDS["alloy"]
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
	ALLOY_FIELD,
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
	for fieldname, label in ((ALLOY_FIELD, "Total Alloy Weight"), *FIELDS):
		out.append(
			{
				"fieldname": fieldname,
				"fieldtype": "Float",
				"label": label,
				# Placeholder: the real position is written by arrange_totals.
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
	_set_property("custom_total_diamond_weight", "insert_after", ALLOY_FIELD)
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


def _sum_of(material, condition="1 = 1"):
	"""SQL sum of one material's rows, the twin of ``material_weights._bucket``."""
	if material == "alloy":
		rows = "item_code IN %(alloy_items)s"
	else:
		variants = ", ".join(
			f"'{variant}'" for variant, bucket in VARIANT_BUCKETS.items() if bucket == material
		)
		rows = f"item_code NOT IN %(alloy_items)s AND custom_variant_of IN ({variants})"
	return f"ROUND(SUM(IF({condition} AND {rows}, qty, 0)), 3)"


def _side_totals():
	"""``{fieldname: SQL sum}`` over Stock Entry Detail, the twin of ``source_target_qty``."""
	return {
		SOURCE_TARGET_FIELDS[f"{side}_{material}"]: _sum_of(
			material, f"IFNULL({warehouse}, '') <> ''"
		)
		for side, warehouse in SIDES.items()
		for material in SIDE_MATERIALS
	}


def backfill():
	# ("",) keeps the IN list valid on a site with no alloy item.
	alloy_items = tuple(
		frappe.get_all("Item", filters={"item_group": ALLOY_ITEM_GROUP}, pluck="name")
	) or ("",)

	side_totals = _side_totals()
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
		_write_totals(side_totals, names, alloy_items)
		last = names[-1]

	# Total Metal Weight still includes the alloy on these.
	with_alloy = frappe.db.sql_list(
		"""
		SELECT DISTINCT parent FROM `tabStock Entry Detail`
		WHERE item_code IN %(alloy_items)s AND parenttype = 'Stock Entry'
		""",
		{"alloy_items": alloy_items},
	)
	metal_and_alloy = {
		TARGET_FIELDS[material]: _sum_of(material) for material in ("metal", "alloy")
	}
	for start in range(0, len(with_alloy), BATCH):
		_write_totals(metal_and_alloy, with_alloy[start : start + BATCH], alloy_items)


def _write_totals(sums, names, alloy_items):
	"""Set ``sums`` on the entries in ``names`` whose stored totals differ, and commit."""
	selected = ", ".join(f"{expression} AS {field}" for field, expression in sums.items())
	assigned = ", ".join(f"se.{field} = totals.{field}" for field in sums)
	changed = " OR ".join(f"IFNULL(se.{field}, 0) <> totals.{field}" for field in sums)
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
		{"names": tuple(names), "alloy_items": alloy_items},
	)
	frappe.db.commit()
