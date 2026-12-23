"""
DB-free tests for doc_events.submit_progress (MAT-STE-130230, 21 Dec 2026).

Live progress text for any desk Submit: opened once, only in the desk request that submits
that very document; counts bundles, stock ledger rows and GL entries of every voucher written
in that request; throttled; never raises; wired for every doctype and loaded on the desk.
Run with: bench --site <site> run-tests --module jewellery_erpnext.jewellery_erpnext.tests.test_submit_progress
"""

import json
import os
import unittest
from unittest.mock import patch

import frappe

from jewellery_erpnext import hooks
from jewellery_erpnext.jewellery_erpnext.doc_events import submit_progress as sp

SP = "jewellery_erpnext.jewellery_erpnext.doc_events.submit_progress"


class _Request:
	pass


class _DeskSubmit:
	"""frappe.local as it is inside the desk savedocs request that submits `name`."""

	def __init__(
		self,
		name="MAT-STE-130230",
		doctype="Stock Entry",
		cmd=sp.SAVEDOCS,
		action="Submit",
	):
		self.form = frappe._dict(
			cmd=cmd, action=action, doc=json.dumps({"doctype": doctype, "name": name})
		)

	def __enter__(self):
		self._had_request = hasattr(frappe.local, "request")
		self._old_request = getattr(frappe.local, "request", None)
		self._old_form = getattr(frappe.local, "form_dict", None)
		frappe.local.request = _Request()
		frappe.local.form_dict = self.form
		setattr(frappe.local, sp._CTX, None)
		return self

	def __exit__(self, *exc):
		if self._had_request:
			frappe.local.request = self._old_request
		else:
			del frappe.local.request
		frappe.local.form_dict = self._old_form
		setattr(frappe.local, sp._CTX, None)


def _doc(doctype="Stock Entry", name="MAT-STE-130230", rows=100):
	return frappe._dict(
		doctype=doctype, name=name, items=[frappe._dict(idx=i) for i in range(rows)]
	)


def _rows(doctype, n, voucher_type="Stock Entry", voucher_no="MAT-STE-130230"):
	for _ in range(n):
		sp.on_row(
			frappe._dict(
				doctype=doctype, voucher_type=voucher_type, voucher_no=voucher_no
			)
		)


class _Base(unittest.TestCase):
	def setUp(self):
		setattr(frappe.local, sp._CTX, None)
		p = patch.object(sp.frappe, "publish_realtime")
		self.publish = p.start()
		self.addCleanup(p.stop)
		# Stock Entry totals: 100 serial rows, both sides -> 200 bundles, 200 ledger rows.
		e = patch.object(sp, "_expected", side_effect=self._expected)
		e.start()
		self.addCleanup(e.stop)

	@staticmethod
	def _expected(doc):
		return (
			{"bundles": 200, "ledger": 200}
			if doc.get("doctype") == "Stock Entry"
			else {}
		)

	def messages(self):
		return [c.args[1]["message"] for c in self.publish.call_args_list]


class TestStockEntrySubmit(_Base):
	def test_full_submit_reports_throttled_progress_with_totals(self):
		with _DeskSubmit():
			se = _doc()
			sp.start(se)
			_rows("Serial and Batch Bundle", 200)
			_rows("Stock Ledger Entry", 200)
			_rows("GL Entry", 4)
			sp.finish(se)
		msgs = self.messages()
		self.assertIn("100 rows", msgs[0])
		self.assertIn("serial / batch bundles 1 of 200", msgs[1])
		joined = " | ".join(msgs)
		self.assertIn("serial / batch bundles 200 of 200", joined)
		self.assertIn("stock ledger rows 190 of 200", joined)
		self.assertIn("posting accounts", joined)
		self.assertIn("account entries 1", joined)
		self.assertIn("saving", msgs[-1])
		# 1 start + (1 + 20) bundles + (1 + 19 + finishing) ledger + 1 GL + 1 finish
		self.assertEqual(len(msgs), 45)
		percents = [
			c.args[1]["percent"]
			for c in self.publish.call_args_list
			if c.args[1]["percent"] is not None
		]
		self.assertEqual(percents, sorted(percents))
		self.assertLessEqual(max(percents), 99)
		for c in self.publish.call_args_list:
			self.assertEqual(c.args[0], sp.EVENT)
			self.assertEqual(c.args[1]["doctype"], "Stock Entry")
			self.assertEqual(c.args[1]["name"], "MAT-STE-130230")
			self.assertEqual(c.kwargs["user"], frappe.session.user)
		self.assertIsNone(getattr(frappe.local, sp._CTX))


class TestAnyDoctype(_Base):
	def test_cascade_rows_count_under_the_submitted_document(self):
		# An Employee IR receive submits child Stock Entries in the same request.
		with _DeskSubmit(name="EMP-IR-Labh-2026-97891", doctype="Employee IR"):
			eir = _doc("Employee IR", "EMP-IR-Labh-2026-97891", rows=21)
			sp.start(eir)
			child = _doc("Stock Entry", "MAT-STE-1", rows=40)
			sp.start(child)  # its own before_submit: must not take over
			_rows("Stock Ledger Entry", 30, voucher_no="MAT-STE-1")
			sp.finish(child)  # its own on_submit: must not close the context
			_rows("GL Entry", 10, voucher_type="Journal Entry", voucher_no="ACC-JV-1")
			sp.finish(eir)
		msgs = self.messages()
		self.assertTrue(
			all(
				c.args[1]["name"] == "EMP-IR-Labh-2026-97891"
				for c in self.publish.call_args_list
			)
		)
		self.assertIn("21 rows", msgs[0])
		self.assertIn("stock ledger rows 30", " | ".join(msgs))
		self.assertIn("account entries 10", " | ".join(msgs))
		self.assertNotIn(" of ", " | ".join(msgs[1:]))
		self.assertIn("saving", msgs[-1])
		self.assertTrue(
			all(c.args[1]["percent"] is None for c in self.publish.call_args_list)
		)

	def test_document_without_rows_still_gets_a_start_line(self):
		with _DeskSubmit(name="ACC-SINV-1", doctype="Sales Invoice"):
			si = frappe._dict(doctype="Sales Invoice", name="ACC-SINV-1")
			sp.start(si)
			sp.finish(si)
		self.assertEqual(len(self.messages()), 2)


class TestNothingSent(_Base):
	def _run(self, doc=None):
		doc = doc or _doc()
		sp.start(doc)
		_rows("Serial and Batch Bundle", 30)
		_rows("Stock Ledger Entry", 30)
		sp.finish(doc)

	def test_save_action(self):
		with _DeskSubmit(action="Save"):
			self._run()
		self.publish.assert_not_called()

	def test_other_document_in_the_request(self):
		with _DeskSubmit(name="MAT-STE-999999"):
			self._run()
		self.publish.assert_not_called()

	def test_other_command(self):
		with _DeskSubmit(cmd="frappe.client.submit"):
			self._run()
		self.publish.assert_not_called()

	def test_background_job(self):
		had = hasattr(frappe.local, "request")
		old = getattr(frappe.local, "request", None)
		frappe.local.request = None
		try:
			self._run()
		finally:
			if had:
				frappe.local.request = old
			else:
				del frappe.local.request
		self.publish.assert_not_called()

	def test_context_from_an_earlier_request_is_ignored(self):
		with _DeskSubmit():
			sp.start(_doc())
		self.publish.reset_mock()
		# A later request in the same worker: the old context must not count its rows.
		with _DeskSubmit(action="Save"):
			setattr(
				frappe.local,
				sp._CTX,
				{
					"request": object(),
					"doctype": "Stock Entry",
					"name": "MAT-STE-130230",
					"expected": {},
					"done": {},
				},
			)
			_rows("Stock Ledger Entry", 30)
		self.publish.assert_not_called()

	def test_bad_doc_json(self):
		with _DeskSubmit():
			frappe.local.form_dict.doc = "{not json"
			self._run()
		self.publish.assert_not_called()


class TestNeverBreaksTheSubmit(_Base):
	def test_failing_send(self):
		self.publish.side_effect = RuntimeError("redis down")
		with _DeskSubmit():
			doc = _doc()
			sp.start(doc)
			_rows("Stock Ledger Entry", 25)
			sp.finish(doc)
		self.assertTrue(self.publish.called)

	def test_failing_expected_read_skips_progress(self):
		with (
			_DeskSubmit(),
			patch.object(sp, "_expected", side_effect=RuntimeError("db")),
		):
			doc = _doc()
			sp.start(doc)
			_rows("Stock Ledger Entry", 25)
			sp.finish(doc)
		self.publish.assert_not_called()

	def test_unknown_row_doctype_is_ignored(self):
		with _DeskSubmit():
			sp.start(_doc())
			self.publish.reset_mock()
			sp.on_row(frappe._dict(doctype="Payment Ledger Entry"))
		self.publish.assert_not_called()


class TestStockEntryExpectedTotals(unittest.TestCase):
	def test_stock_entry_uses_its_expected_counts(self):
		with patch(
			"jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry_submit_feedback.expected_counts",
			return_value=(4, 6),
		):
			self.assertEqual(sp._expected(_doc()), {"bundles": 4, "ledger": 6})

	def test_other_doctypes_have_no_totals(self):
		self.assertEqual(sp._expected(_doc("Delivery Note", "DN-1")), {})


def _as_list(value):
	return value if isinstance(value, list) else [value]


class TestWiring(unittest.TestCase):
	def test_every_doctype_starts_and_finishes(self):
		self.assertIn(f"{SP}.start", _as_list(hooks.doc_events["*"]["before_submit"]))
		self.assertIn(f"{SP}.finish", _as_list(hooks.doc_events["*"]["on_submit"]))

	def test_row_counters(self):
		self.assertIn(
			f"{SP}.on_row", hooks.doc_events["Serial and Batch Bundle"]["after_insert"]
		)
		self.assertIn(
			"jewellery_erpnext.jewellery_erpnext.customization.serial_and_batch_bundle.serial_and_batch_bundle.after_insert",
			hooks.doc_events["Serial and Batch Bundle"]["after_insert"],
		)
		self.assertEqual(
			hooks.doc_events["Stock Ledger Entry"]["after_insert"], f"{SP}.on_row"
		)
		self.assertEqual(hooks.doc_events["GL Entry"]["after_insert"], f"{SP}.on_row")

	def test_desk_script_is_loaded_and_present(self):
		path = "/assets/jewellery_erpnext/js/submit_feedback.js"
		self.assertIn(path, hooks.app_include_js)
		self.assertIn(
			"/assets/jewellery_erpnext/js/override/custom_multi_select_dialog.js",
			hooks.app_include_js,
		)
		src = os.path.join(
			os.path.dirname(hooks.__file__), "public", "js", "submit_feedback.js"
		)
		with open(src) as f:
			js = f.read()
		self.assertIn(f'"{sp.EVENT}"', js)
		self.assertIn(f'"{sp.SAVEDOCS}"', js)


if __name__ == "__main__":
	unittest.main()
