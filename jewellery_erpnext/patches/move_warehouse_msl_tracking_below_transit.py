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
"""

import frappe

from jewellery_erpnext.patches.add_warehouse_msl_tracking_field import (
	execute as ensure_warehouse_msl_tracking_field,
)


def execute():
	ensure_warehouse_msl_tracking_field()
	frappe.clear_cache(doctype="Warehouse")
