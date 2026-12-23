"""Give Warehouse's "Default In-Transit Warehouse" back to the Transit section.

``add_warehouse_msl_tracking_field`` added the "MSL Tracking" Section Break with
``insert_after: warehouse_type``. Frappe moves a custom Section Break forward to the
next field of its target's type (``Meta.sort_fields``), which is the Link
``default_in_transit_warehouse``, so the new section opened just before that field:

    Transit | Warehouse Type | (column) | MSL Tracking | Item-wise Tracking | Default In-Transit Warehouse

The section shows only for employee Raw Material warehouses, and a hidden section
hides every field in it. On every Manufacturing / Scrap / Reserve / FG warehouse the
in-transit field disappeared from the form, so a new department's WO warehouse could
not be given one from the UI and Department IR Issue failed with "Please set default
in transit warehouse for department ..." (djvknduuo5, Close Management, gepl-prod).

That patch has already run on live sites, so editing it alone changes nothing there.
This re-runs its (now fixed) definition: ``create_custom_fields`` updates the existing
Custom Field's ``insert_after`` and clears the Warehouse cache. Idempotent, and it
creates the fields on a site that somehow lacks them.

``insert_after`` is not enough where the Warehouse form was saved in Customize Form: the
``field_order`` Property Setter then lists the section, and Frappe places a listed field
by that order and ignores its ``insert_after``. GK live had exactly that (field_order
saved with the section between Warehouse Type and Default In-Transit Warehouse), so the
MSL fields are also moved in field_order, right after the in-transit field.
"""

import json

import frappe

from jewellery_erpnext.patches.add_warehouse_msl_tracking_field import (
	execute as ensure_warehouse_msl_tracking_field,
)

IN_TRANSIT = "default_in_transit_warehouse"
MSL_FIELDS = ("custom_msl_tracking_section", "custom_msl_tracking")


def execute():
	ensure_warehouse_msl_tracking_field()
	move_msl_fields_in_field_order()
	frappe.clear_cache(doctype="Warehouse")


def move_msl_fields_in_field_order():
	ps = frappe.db.get_value(
		"Property Setter",
		{"doc_type": "Warehouse", "property": "field_order"},
		["name", "value"],
		as_dict=True,
	)
	if not ps:
		return

	order = msl_after_in_transit(json.loads(ps.value or "[]"))
	if order is not None:
		frappe.db.set_value("Property Setter", ps.name, "value", json.dumps(order))


def msl_after_in_transit(order):
	"""``order`` with the listed MSL fields right after the in-transit field.

	None when there is nothing to change: the in-transit field or every MSL field is
	missing from the order, or they are already in place.
	"""
	present = [f for f in MSL_FIELDS if f in order]
	if IN_TRANSIT not in order or not present:
		return None

	rest = [f for f in order if f not in MSL_FIELDS]
	at = rest.index(IN_TRANSIT) + 1
	moved = rest[:at] + present + rest[at:]
	return None if moved == order else moved
