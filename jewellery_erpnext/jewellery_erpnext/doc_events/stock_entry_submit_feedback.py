"""Stock Entry submit: refuse a stopped Material Request up front, and show live progress.

Why (MAT-STE-130230, kggk-prod, 21 Dec 2026): a 100-row serial Material Transfer
(DEPARTMENT) was submitted 4-5 times while its Material Request was Stopped.

1. ERPNext refuses a Stopped / Cancelled Material Request only in the Stock Entry
   ``on_submit`` doc event ``material_request.update_completed_and_requested_qty``. That runs
   after ``StockEntry.on_submit`` has built every Serial and Batch Bundle, Stock Ledger Entry
   and GL Entry (about 95 s for 100 serial rows), with the Bins and naming counter held.
   Each attempt therefore did all the work, rolled it back and only then said "stopped".
   :func:`refuse_stopped_material_request` runs the same check first in ``before_submit``,
   before any lock: same rule, same message, under a second.
2. During those ~95 s the desk showed only the frozen "Submitting" screen.
   :func:`start_progress`, :func:`on_bundle_inserted` and :func:`on_ledger_row_inserted`
   send ``stock_entry_submit_progress`` realtime messages. The Stock Entry form script writes
   them into that frozen screen's text ("Serial / batch bundles 40 of 200"). The frozen
   screen sits above dialogs (frappe ``#freeze`` z-index 2000), so a progress dialog would be
   hidden behind it.

Progress is sent only for a desk submit (``frappe.desk.form.save.savedocs``, action Submit)
of this same Stock Entry with at least :data:`MIN_ROWS` rows, so the Stock Entries minted
inside an Employee IR / SNC / other cascade send nothing. It never writes to the database
and never raises: a message that cannot be sent is dropped.
"""

import json

import frappe
from frappe import _

EVENT = "stock_entry_submit_progress"
# Below this many rows a submit finishes in a few seconds; no progress text needed.
MIN_ROWS = 20
# Send at most one message per STEP bundles / ledger rows (plus the first and the last).
STEP = 10
SAVEDOCS = "frappe.desk.form.save.savedocs"
_CTX = "jewellery_se_submit_progress"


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
# 2. Live progress for a large desk submit
# ---------------------------------------------------------------------------------------


def _is_desk_submit_of(doc):
	"""True only inside the desk request that submits this very Stock Entry."""
	if not getattr(frappe.local, "request", None):
		return False
	form = frappe.local.form_dict or {}
	if form.get("cmd") != SAVEDOCS or form.get("action") != "Submit":
		return False
	sent = form.get("doc")
	if isinstance(sent, str):
		try:
			sent = json.loads(sent)
		except ValueError:
			return False
	if not isinstance(sent, dict):
		return False
	return sent.get("doctype") == "Stock Entry" and sent.get("name") == doc.name


def _expected_counts(doc):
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


def _ctx():
	return getattr(frappe.local, _CTX, None)


def _send(ctx, text, percent):
	try:
		frappe.publish_realtime(
			EVENT,
			{
				"doctype": "Stock Entry",
				"name": ctx["name"],
				"message": text,
				"percent": percent,
			},
			user=frappe.session.user,
		)
	except Exception:
		# Progress is a courtesy: never let it fail or slow a submit.
		pass


def _percent(ctx):
	total = ctx["bundles"] + ctx["ledger"]
	done = min(ctx["bundles_done"], ctx["bundles"]) + min(
		ctx["ledger_done"], ctx["ledger"]
	)
	return int(done * 95 / total) if total else 0


def start_progress(doc, method=None):
	"""before_submit: remember this submit and say what is about to happen."""
	setattr(frappe.local, _CTX, None)
	rows = doc.get("items") or []
	try:
		if len(rows) < MIN_ROWS or not _is_desk_submit_of(doc):
			return
		bundles, ledger = _expected_counts(doc)
	except Exception:
		return
	ctx = {
		"name": doc.name,
		"bundles": bundles,
		"ledger": ledger,
		"bundles_done": 0,
		"ledger_done": 0,
	}
	setattr(frappe.local, _CTX, ctx)
	_send(
		ctx,
		_("Submitting {0}: {1} rows. Checking stock and locking warehouses…").format(
			doc.name, len(rows)
		),
		0,
	)


def _due(done, total):
	return done == 1 or done % STEP == 0 or done == total


def on_bundle_inserted(bundle, method=None):
	"""Serial and Batch Bundle after_insert: count this submit's bundles."""
	ctx = _ctx()
	if (
		not ctx
		or bundle.get("voucher_type") != "Stock Entry"
		or bundle.get("voucher_no") != ctx["name"]
	):
		return
	ctx["bundles_done"] += 1
	if _due(ctx["bundles_done"], ctx["bundles"]):
		_send(
			ctx,
			_("Submitting {0}: serial / batch bundles {1} of {2}").format(
				ctx["name"], ctx["bundles_done"], ctx["bundles"]
			),
			_percent(ctx),
		)


def on_ledger_row_inserted(sle, method=None):
	"""Stock Ledger Entry after_insert: count this submit's ledger rows."""
	ctx = _ctx()
	if (
		not ctx
		or sle.get("voucher_type") != "Stock Entry"
		or sle.get("voucher_no") != ctx["name"]
	):
		return
	ctx["ledger_done"] += 1
	if ctx["ledger_done"] == ctx["ledger"]:
		_send(
			ctx,
			_("Submitting {0}: posting accounts and finishing…").format(ctx["name"]),
			96,
		)
	elif _due(ctx["ledger_done"], ctx["ledger"]):
		_send(
			ctx,
			_("Submitting {0}: stock ledger {1} of {2}").format(
				ctx["name"], ctx["ledger_done"], ctx["ledger"]
			),
			_percent(ctx),
		)


def finish_progress(doc, method=None):
	"""Last on_submit hook: final message, then forget this submit."""
	ctx = _ctx()
	if ctx and ctx["name"] == doc.name:
		_send(ctx, _("Submitting {0}: saving…").format(doc.name), 99)
	setattr(frappe.local, _CTX, None)
