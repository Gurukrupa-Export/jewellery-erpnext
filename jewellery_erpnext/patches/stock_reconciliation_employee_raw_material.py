"""Stock Reconciliation follow-ups:

* "Main Slip" (``custom_main_screen``, a gke_customization fixture field) is labelled
  "Employee Raw Material". A Property Setter, so a later fixture sync of that app keeps the label.
  Child Stock Reconcilation's own ``main_slip`` is renamed in its doctype JSON.
* ``custom_total_pure_weight`` is removed: the pure weight now lives per row of the Item Group
  summary (``Stock Reconciliation Item Group Summary.pure_weight``).

Wired in ``patches.txt`` (post_model_sync) and ``create_test_data.setup_data``. Idempotent: the
Property Setter is upserted and the Custom Field is deleted only while it exists.
"""

import frappe
from frappe.custom.doctype.property_setter.property_setter import make_property_setter

LABEL = "Employee Raw Material"
TOTAL_PURE_WEIGHT = "Stock Reconciliation-custom_total_pure_weight"


def execute():
	if frappe.get_meta("Stock Reconciliation").has_field("custom_main_screen"):
		make_property_setter(
			"Stock Reconciliation",
			"custom_main_screen",
			"label",
			LABEL,
			"Data",
			for_doctype=False,
			validate_fields_for_doctype=False,
		)

	if frappe.db.exists("Custom Field", TOTAL_PURE_WEIGHT):
		frappe.delete_doc(
			"Custom Field", TOTAL_PURE_WEIGHT, ignore_permissions=True, force=True
		)

	frappe.clear_cache(doctype="Stock Reconciliation")
