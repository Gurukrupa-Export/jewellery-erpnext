"""Live progress text for any desk Submit, so a long submit never looks stuck.

Why (MAT-STE-130230, kggk-prod, 21 Dec 2026): a 100-row serial Stock Entry took about 97 s
to submit, and earlier tries ran about 95 s each before failing. All that time the desk
showed only a dark "Submitting" screen, so users thought the system had hung and clicked
again. Any large voucher does the same: Employee IR / Department IR receives with their
child Stock Entries, Serial Number Creator, Delivery Note, Sales Invoice.

How:

* :func:`start` (``before_submit`` of every doctype, plus early in Stock Entry's own list)
  opens one progress context for the request, only in the desk request that submits that
  very document (``frappe.desk.form.save.savedocs``, action Submit). It is opened once per
  request, so documents created and submitted inside it (an Employee IR's Stock Entries,
  a Main Slip's MOP Logs) do not start their own.
* :func:`on_row` (``after_insert`` of Serial and Batch Bundle, Stock Ledger Entry and
  GL Entry) counts every such row written during that request, whichever voucher it
  belongs to, and sends at most one message per :data:`STEP` rows of a kind.
* :func:`finish` (``on_submit`` of every doctype; frappe runs ``"*"`` hooks after the
  doctype's own) sends the last line for the document that opened the context.

The desk script ``public/js/submit_feedback.js`` writes these messages into the frozen
"Submitting" screen next to a running timer. Nothing here writes to the database or raises:
a message that cannot be sent is dropped.
"""

import json

import frappe
from frappe import _

EVENT = "jewellery_submit_progress"
# At most one message per STEP rows of one kind (plus the first and, when known, the last).
STEP = 10
SAVEDOCS = "frappe.desk.form.save.savedocs"
_CTX = "jewellery_submit_progress"

KIND = {
	"Serial and Batch Bundle": "bundles",
	"Stock Ledger Entry": "ledger",
	"GL Entry": "gl",
}


def _labels():
	return {
		"bundles": _("serial / batch bundles"),
		"ledger": _("stock ledger rows"),
		"gl": _("account entries"),
	}


# ---------------------------------------------------------------------------------------
# Request context
# ---------------------------------------------------------------------------------------


def _request():
	return getattr(frappe.local, "request", None)


def _ctx():
	"""This request's context, or None. A context left by another request is ignored."""
	ctx = getattr(frappe.local, _CTX, None)
	if ctx and ctx.get("request") is _request():
		return ctx
	return None


def _is_desk_submit_of(doc):
	"""True only inside the desk request that submits this very document."""
	if not _request():
		return False
	form = getattr(frappe.local, "form_dict", None) or {}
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
	return sent.get("doctype") == doc.get("doctype") and sent.get("name") == doc.get(
		"name"
	)


def _expected(doc):
	"""{kind: rows} this submit is known to write, where that can be told up front."""
	if doc.get("doctype") == "Stock Entry":
		from jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry_submit_feedback import (
			expected_counts,
		)

		bundles, ledger = expected_counts(doc)
		return {"bundles": bundles, "ledger": ledger}
	return {}


def _send(ctx, text, percent=None):
	if percent is not None:
		# Never let the shown percentage go back (an account entry after "finishing").
		percent = ctx["percent"] = max(percent, ctx.get("percent") or 0)
	try:
		frappe.publish_realtime(
			EVENT,
			{
				"doctype": ctx["doctype"],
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
	total = sum(ctx["expected"].values())
	if not total:
		return None
	done = sum(min(ctx["done"].get(k, 0), n) for k, n in ctx["expected"].items())
	return int(done * 95 / total)


# ---------------------------------------------------------------------------------------
# Hooks
# ---------------------------------------------------------------------------------------


def start(doc, method=None):
	"""before_submit: open the progress context for a desk submit of this document."""
	try:
		if _ctx() or not _is_desk_submit_of(doc):
			return
		expected = _expected(doc)
	except Exception:
		return
	ctx = {
		"request": _request(),
		"doctype": doc.get("doctype"),
		"name": doc.get("name"),
		"expected": {k: n for k, n in expected.items() if n},
		"done": {},
	}
	setattr(frappe.local, _CTX, ctx)
	rows = len(doc.get("items") or [])
	if rows:
		text = _("Submitting {0}: {1} rows. Checking stock and locking…").format(
			doc.get("name"), rows
		)
	else:
		text = _("Submitting {0}: checking…").format(doc.get("name"))
	_send(ctx, text, 0 if ctx["expected"] else None)


def on_row(row, method=None):
	"""after_insert of a bundle, stock ledger row or GL entry: count it, maybe report."""
	ctx = _ctx()
	if not ctx:
		return
	kind = KIND.get(row.get("doctype"))
	if not kind:
		return
	done = ctx["done"][kind] = ctx["done"].get(kind, 0) + 1
	total = ctx["expected"].get(kind)
	if kind == "ledger" and total and done == total:
		_send(
			ctx,
			_("Submitting {0}: posting accounts and finishing…").format(ctx["name"]),
			96,
		)
		return
	if not (done == 1 or done % STEP == 0 or done == total):
		return
	label = _labels()[kind]
	if total:
		text = _("Submitting {0}: {1} {2} of {3}").format(
			ctx["name"], label, done, total
		)
	else:
		text = _("Submitting {0}: {1} {2}").format(ctx["name"], label, done)
	_send(ctx, text, _percent(ctx))


def finish(doc, method=None):
	"""on_submit, after the doctype's own hooks: last line, then close the context."""
	ctx = _ctx()
	if (
		not ctx
		or ctx["doctype"] != doc.get("doctype")
		or ctx["name"] != doc.get("name")
	):
		return
	_send(
		ctx,
		_("Submitting {0}: saving…").format(doc.get("name")),
		99 if ctx["expected"] else None,
	)
	setattr(frappe.local, _CTX, None)
