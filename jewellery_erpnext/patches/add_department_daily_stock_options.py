"""What each department may fetch in a Daily Stock Reconciliation: which buttons, and which types in them.

Nothing is ticked at first, so a department can't start a daily check until it is set up here
(``daily_stock_reconciliation.department_options``).

Wired in two idempotent places per the app convention (``after_migrate`` is disabled): this
``post_model_sync`` patch and ``create_test_data.setup_data``.
"""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

FROM_WAREHOUSE = "custom_daily_stock_from_warehouse"
WORK_ORDERS = "custom_daily_stock_work_orders"


def _check(fieldname, label, insert_after, button=None, **values):
	field = {
		"fieldname": fieldname,
		"fieldtype": "Check",
		"label": label,
		"default": "0",
		"insert_after": insert_after,
		"module": "Jewellery Erpnext",
		**values,
	}
	if button:
		field["depends_on"] = f"eval:doc.{button}"
	return field


FIELDS = [
	{
		"fieldname": "custom_daily_stock_section",
		"fieldtype": "Section Break",
		"label": "Daily Stock Reconciliation",
		"insert_after": "custom_department_ir_work_order_limit",
		"description": "What this department may fetch in its Daily Stock Reconciliation. A button shows only when it, and at least one type under it, is ticked.",
		"module": "Jewellery Erpnext",
	},
	_check(FROM_WAREHOUSE, "Fetch Items from Warehouse", "custom_daily_stock_section"),
	_check(
		"custom_daily_stock_raw_material",
		"Raw Material Warehouses",
		FROM_WAREHOUSE,
		FROM_WAREHOUSE,
	),
	_check(
		"custom_daily_stock_reserve",
		"Reserve Warehouses",
		"custom_daily_stock_raw_material",
		FROM_WAREHOUSE,
	),
	_check(
		"custom_daily_stock_scrap",
		"Scrap Warehouses",
		"custom_daily_stock_reserve",
		FROM_WAREHOUSE,
	),
	{
		"fieldname": "custom_daily_stock_work_order_column",
		"fieldtype": "Column Break",
		"insert_after": "custom_daily_stock_scrap",
		"module": "Jewellery Erpnext",
	},
	_check(WORK_ORDERS, "Get Work Orders", "custom_daily_stock_work_order_column"),
	_check(
		"custom_daily_stock_department_work_order",
		"Department Work Order",
		WORK_ORDERS,
		WORK_ORDERS,
	),
	_check(
		"custom_daily_stock_employee_work_order",
		"Employee Work Order",
		"custom_daily_stock_department_work_order",
		WORK_ORDERS,
	),
	{
		"fieldname": "custom_daily_stock_employee_column",
		"fieldtype": "Column Break",
		"insert_after": "custom_daily_stock_employee_work_order",
		"module": "Jewellery Erpnext",
	},
	_check(
		"custom_daily_stock_from_employees",
		"Fetch Items from Employee Warehouse",
		"custom_daily_stock_employee_column",
		description="Shows the Employee Raw Material tick on the daily check; the button shows when that is ticked.",
	),
]


def execute():
	create_custom_fields({"Department": FIELDS}, ignore_validate=True)
	frappe.clear_cache(doctype="Department")
