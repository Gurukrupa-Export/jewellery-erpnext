"""
Provision the `custom_is_demo_customer` Check field on Customer.

Some customers order demo pieces: every price and value on their documents must be 0, missing
price masters must not block the flow, and the finished piece must be received into stock at 0
(see customization/utils/demo_customer.py for every place that reads it). It defaults to 0, so
every existing customer keeps the current behaviour. permlevel 1 keeps it to roles that hold
level-1 write on Customer.
"""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields


def execute():
	custom_fields = {
		"Customer": [
			{
				"fieldname": "custom_is_demo_customer",
				"fieldtype": "Check",
				"label": "Demo Customer – Zero Value",
				"description": "Demo pieces only. All prices and values on this customer's "
				"Quotations, Sales Orders, BOMs, Delivery Notes and Sales Invoices are 0, missing "
				"price masters do not block, and the finished piece is received into stock at 0.",
				"default": "0",
				"permlevel": 1,
				"insert_after": "custom_making_rates_based_on_custom_code",
			}
		]
	}

	create_custom_fields(custom_fields, ignore_validate=True)
	frappe.logger().info(
		"add_customer_demo_customer_field: custom_is_demo_customer created/updated on Customer"
	)
