"""Fill Employee IR Operation.received_gross_wt_with_finding on rows saved before the field existed.

The field is ``received_gross_wt + finding_wt1 + finding_wt2`` (rounded to 3), set on every save by
``employee_ir.doc_events.precision.set_received_gross_wt_with_finding``. Submitted rows are never
saved again, so without this an older Receive shows 0 there. (The Tree Number Summary dialog sums
the parts itself and does not depend on this patch.)

Only rows still at 0 / NULL whose total is not 0 are written, in primary-key batches with a commit
after each, so a ~3M-row production table is never held under one long lock. ``modified`` is
untouched and a second run changes nothing.
"""

import frappe

TABLE = "Employee IR Operation"
FIELD = "received_gross_wt_with_finding"
BATCH = 10000

TOTAL = "ROUND(IFNULL(received_gross_wt, 0) + IFNULL(finding_wt1, 0) + IFNULL(finding_wt2, 0), 3)"


def execute():
	if not frappe.db.has_column(TABLE, FIELD):
		return

	last = ""
	while True:
		names = frappe.db.sql_list(
			f"""
			SELECT name FROM `tab{TABLE}`
			WHERE name > %(last)s
			ORDER BY name
			LIMIT {BATCH}
			""",
			{"last": last},
		)
		if not names:
			break
		frappe.db.sql(
			f"""
			UPDATE `tab{TABLE}`
			SET `{FIELD}` = {TOTAL}
			WHERE name IN %(names)s
			  AND IFNULL(`{FIELD}`, 0) = 0
			  AND {TOTAL} <> 0
			""",
			{"names": tuple(names)},
		)
		frappe.db.commit()
		last = names[-1]
