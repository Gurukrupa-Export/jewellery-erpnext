"""Stock Entry submit: refuse a stopped Material Request before any work is done.

Why (MAT-STE-130230, kggk-prod, 21 Dec 2026): a 100-row serial Material Transfer
(DEPARTMENT) was submitted 4-5 times while its Material Request was Stopped.

ERPNext refuses a Stopped / Cancelled Material Request only in the Stock Entry ``on_submit``
doc event ``material_request.update_completed_and_requested_qty``. That runs after
``StockEntry.on_submit`` has built every Serial and Batch Bundle, Stock Ledger Entry and
GL Entry (about 95 s for 100 serial rows), with the Bins and naming counter held. Each
attempt therefore did all the work, rolled it back and only then said "stopped".
:func:`refuse_stopped_material_request` runs the same check first in ``before_submit``,
before any lock: same rule, same message, under a second.

The live progress text shown during a long submit is generic, for every doctype:
see ``doc_events/submit_progress.py``. :func:`expected_counts` gives it the Stock Entry's
expected row totals, so its text can say "40 of 200".
"""

import frappe
from frappe import _

# ---------------------------------------------------------------------------------------
# 1. Stopped / Cancelled Material Request, checked before any work
# ---------------------------------------------------------------------------------------


def refuse_stopped_material_request(doc, method=None):
	"""Refuse the submit at once when a row's Material Request is Stopped or Cancelled.

	Same rule as ERPNext's ``update_completed_and_requested_qty`` (only rows that link both a
	``material_request`` and its ``material_request_item``; the header reference field is not
	part of that rule), same
	exception class and wording, plus what to do next. ERPNext's own check still runs later
	and stays the final word, e.g. if the request is stopped while this submit is running.
	"""
	names = sorted(
		{
			row.material_request
			for row in doc.get("items") or []
			if row.get("material_request") and row.get("material_request_item")
		}
	)
	if not names:
		return

	blocked = frappe.get_all(
		"Material Request",
		filters={"name": ["in", names], "status": ["in", ["Stopped", "Cancelled"]]},
		pluck="name",
		order_by="name asc",
	)
	if not blocked:
		return

	frappe.throw(
		_("{0} {1} is cancelled or stopped").format(
			_("Material Request"), ", ".join(blocked)
		)
		+ "<br>"
		+ _(
			"Nothing was changed. Re-open the Material Request, then submit this entry again."
		),
		frappe.InvalidStatusError,
		title=_("Material Request Stopped"),
	)


# ---------------------------------------------------------------------------------------
# 2. Expected rows, for the progress text
# ---------------------------------------------------------------------------------------


def expected_counts(doc):
	"""(serial/batch bundles, stock ledger rows) this submit is expected to write."""
	rows = doc.get("items") or []
	ledger = sum(
		(1 if r.get("s_warehouse") else 0) + (1 if r.get("t_warehouse") else 0)
		for r in rows
	)
	codes = sorted({r.item_code for r in rows if r.get("item_code")})
	tracked = set()
	if codes:
		tracked = set(
			frappe.get_all(
				"Item",
				filters={"name": ["in", codes]},
				or_filters={"has_serial_no": 1, "has_batch_no": 1},
				pluck="name",
			)
		)
	bundles = sum(
		(1 if r.get("s_warehouse") else 0) + (1 if r.get("t_warehouse") else 0)
		for r in rows
		if r.get("item_code") in tracked
	)
	return bundles, ledger
