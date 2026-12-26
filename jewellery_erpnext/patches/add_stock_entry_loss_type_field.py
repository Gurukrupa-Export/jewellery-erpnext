"""Show the Loss Type and Employee of a Process Loss Stock Entry.

- Adds ``Stock Entry.custom_loss_type`` (Link to Loss Type, read-only). "Book Loss of
  Diamond/Gemstone" on a Manufacturing Operation fills it; it stays hidden while empty, so
  Employee IR loss entries are unaffected.
- Adds "Process Loss" to the ``depends_on`` of ``Stock Entry.employee``. Every Process Loss
  entry already carries the employee; the field was only hidden.

``custom_fields/stock_entry.json`` holds the same definitions for fresh installs, but
``install.provision_schema`` is create-only and never updates the existing ``employee``
field, hence this patch.

Idempotent. Ad-hoc entry point::

    bench --site <site> execute jewellery_erpnext.patches.add_stock_entry_loss_type_field.execute
"""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

EMPLOYEE_FIELD = "Stock Entry-employee"
EMPLOYEE_DEPENDS_ON = (
	'eval:in_list(["Material Receive (WORK ORDER)","Material Transfer to Department",'
	'"Process Loss"], doc.stock_entry_type)'
)


def execute():
	create_custom_fields(
		{
			"Stock Entry": [
				{
					"fieldname": "custom_loss_type",
					"fieldtype": "Link",
					"options": "Loss Type",
					"label": "Loss Type",
					"insert_after": "main_slip",
					"read_only": 1,
					"no_copy": 1,
					"depends_on": "eval:doc.custom_loss_type",
					"description": "Set by Book Loss of Diamond/Gemstone on a Manufacturing Operation.",
				}
			]
		}
	)

	current = frappe.db.get_value("Custom Field", EMPLOYEE_FIELD, "depends_on")
	if current is not None and current != EMPLOYEE_DEPENDS_ON:
		frappe.db.set_value(
			"Custom Field", EMPLOYEE_FIELD, "depends_on", EMPLOYEE_DEPENDS_ON
		)
		frappe.clear_cache(doctype="Stock Entry")
