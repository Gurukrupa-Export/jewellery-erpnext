"""Fields that record a draft Sales Order closed in favour of a newer one.

ERPNext can neither close nor cancel a draft, so the app keeps its own mark (see
doc_events/sales_order_serial_hold.py). Idempotent; can be run ad-hoc::

    bench --site <site> execute jewellery_erpnext.patches.add_sales_order_close_fields.execute
"""

from frappe.custom.doctype.custom_field.custom_field import create_custom_fields


def execute():
	common = {"module": "Jewellery Erpnext", "read_only": 1, "no_copy": 1}
	shown_when_closed = {"depends_on": "eval:doc.custom_closed", **common}

	create_custom_fields(
		{
			"Sales Order": [
				{
					"fieldname": "custom_closed",
					"fieldtype": "Check",
					"label": "Closed",
					"insert_after": "order_type",
					"in_standard_filter": 1,
					**shown_when_closed,
				},
				{
					"fieldname": "custom_closed_reason",
					"fieldtype": "Small Text",
					"label": "Closed Reason",
					"insert_after": "custom_closed",
					**shown_when_closed,
				},
				{
					"fieldname": "custom_closed_by",
					"fieldtype": "Link",
					"options": "User",
					"label": "Closed By",
					"insert_after": "custom_closed_reason",
					**shown_when_closed,
				},
				{
					"fieldname": "custom_closed_on",
					"fieldtype": "Datetime",
					"label": "Closed On",
					"insert_after": "custom_closed_by",
					**shown_when_closed,
				},
			]
		},
		ignore_validate=True,
	)
