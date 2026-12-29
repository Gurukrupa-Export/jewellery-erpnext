"""Daily Stock Reconciliation: the statuses Excess and Shortage are now called Positive and Negative.

Renames them in the result tables of the checks already saved. The texts written then stay. Safe to run
again.
"""

import frappe

TABLES = (
	"Daily Stock Comparison",
	"Daily Stock Work Order",
	"Daily Stock Mismatch Summary",
)
NAMES = {"Excess": "Positive", "Shortage": "Negative"}


def execute():
	for doctype in TABLES:
		for old, new in NAMES.items():
			frappe.db.set_value(
				doctype, {"status": old}, "status", new, update_modified=False
			)
