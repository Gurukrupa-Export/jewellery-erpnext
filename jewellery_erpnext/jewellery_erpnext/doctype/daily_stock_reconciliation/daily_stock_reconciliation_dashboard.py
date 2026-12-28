from frappe import _


def get_data():
	return {
		"fieldname": "daily_stock_reconciliation",
		"transactions": [
			{"label": _("Count"), "items": ["Physical Stock Reconciliation"]},
		],
	}
