"""Stock Reconciliation Item: Item Code is not mandatory on a Manufacturing Work Order row.

"Get Work Orders" fills Items with work-order rows that have no Item Code, and ERPNext's
``item_code`` is ``reqd``. That blocked every save twice: the form's mandatory check, then the
server's ``Document._validate_mandatory`` (it runs before any ``validate`` hook, so
``CustomStockReconciliation.validate``'s "allow a draft without item_code" was never reached).

* ``reqd`` -> 0: the server's generic check no longer blocks; ``CustomStockReconciliation.validate``
  still refuses a row with neither an Item Code nor a work order, and ``on_submit`` refuses a
  submit without Item Codes.
* ``mandatory_depends_on`` -> ``eval:!doc.custom_manufacturing_work_order``: the form still asks
  for Item Code on every row without a work order.

Wired in ``patches.txt`` (post_model_sync) and ``create_test_data.setup_data``. Idempotent:
``make_property_setter`` replaces an existing setter. A site without the gke_customization field
``custom_manufacturing_work_order`` is left as is.
"""

import frappe
from frappe.custom.doctype.property_setter.property_setter import make_property_setter

DOCTYPE = "Stock Reconciliation Item"
PROPERTIES = (
	("reqd", "0", "Check"),
	("mandatory_depends_on", "eval:!doc.custom_manufacturing_work_order", "Code"),
)


def execute():
	if not frappe.get_meta(DOCTYPE).has_field("custom_manufacturing_work_order"):
		return
	for prop, value, property_type in PROPERTIES:
		make_property_setter(
			DOCTYPE,
			"item_code",
			prop,
			value,
			property_type,
			for_doctype=False,
			validate_fields_for_doctype=False,
		)
	frappe.clear_cache(doctype="Stock Reconciliation")
