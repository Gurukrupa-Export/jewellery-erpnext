"""Department: everything about its stock reconciliations in one place, under the heading Stock
Reconciliation: the time window (``add_department_stock_recon_window_fields``), what it may fetch in a
Daily Stock Reconciliation, and its own tolerances.

A tolerance left at 0 is the Company's (``DailyStockReconciliation.tolerances``). Nothing is ticked at first, so a department can't start a daily check until it is set up here
(``daily_stock_reconciliation.department_options``).

Wired in two idempotent places per the app convention (``after_migrate`` is disabled): this
``post_model_sync`` patch and ``create_test_data.setup_data``.
"""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from jewellery_erpnext.patches.add_daily_stock_tolerance_fields import (
	FIELDS as COMPANY_TOLERANCES,
)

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
		"label": "",
		"description": "What this department may fetch in its Daily Stock Reconciliation. A button shows only when it, and at least one type under it, is ticked.",
		"insert_after": "custom_stock_reconciliation_to_time",
		"module": "Jewellery Erpnext",
	},
	_check(
		FROM_WAREHOUSE,
		"Fetch Items from Warehouse",
		"custom_daily_stock_section",
		description="",
	),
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

LAST_OPTION = FIELDS[-1]["fieldname"]
TOLERANCES = [dict(field) for field in COMPANY_TOLERANCES]
TOLERANCES[0].update(
	insert_after=LAST_OPTION,
	description=(
		"The biggest difference per item, or per work order, that needs no approval in this department. "
		"0 means the tolerance of the Company is used."
	),
)

HEADING = "custom_stock_reconciliation_window_section"
# Sections that followed the time window: they come after the fields added here.
NEXT_SECTIONS = (
	"custom_wo_receive_limit_section",
	"custom_chain_manufacturing_section",
)


def _set(fieldname, **values):
	if name := frappe.db.get_value(
		"Custom Field", {"dt": "Department", "fieldname": fieldname}
	):
		frappe.db.set_value("Custom Field", name, values)


def execute():
	create_custom_fields({"Department": [*FIELDS, *TOLERANCES]}, ignore_validate=True)
	_set(HEADING, label="Stock Reconciliation")
	_set(
		"custom_stock_reconciliation_from_time",
		description=(
			"Start of the daily time in which this department is reconciled. Until To Time, stock is "
			"neither sent to nor received from another department; work inside the department goes on. "
			"Empty, or 00:00 in both: no restriction."
		),
	)
	for section in NEXT_SECTIONS:
		_set(section, insert_after=TOLERANCES[-1]["fieldname"])
	frappe.clear_cache(doctype="Department")
