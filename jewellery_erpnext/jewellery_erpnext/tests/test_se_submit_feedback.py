"""
DB-free tests for doc_events.stock_entry_submit_feedback (MAT-STE-130230, 21 Dec 2026).

1. A Stock Entry whose row Material Request is Stopped / Cancelled is refused in
   before_submit, before prelock_bins, with ERPNext's own wording and exception class.
2. A large desk submit sends live progress text; anything else sends nothing, and a failing
   send never breaks the submit.
Run with: bench --site <site> run-tests --module jewellery_erpnext.jewellery_erpnext.tests.test_se_submit_feedback
"""

import json
import unittest
from unittest.mock import patch

import frappe

from jewellery_erpnext import hooks
from jewellery_erpnext.jewellery_erpnext.doc_events import (
	stock_entry_submit_feedback as fb,
)

M = "jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry_submit_feedback"


def _row(item, mr="KGJPL-MR-MT-26-05541", mr_item="mri-1", s_wh="SRC", t_wh="TGT"):
	return frappe._dict(
		item_code=item,
		material_request=mr,
		material_request_item=mr_item,
		s_warehouse=s_wh,
		t_warehouse=t_wh,
	)


def _se(rows, name="MAT-STE-130230"):
	return frappe._dict(doctype="Stock Entry", name=name, items=rows)


class _Request:
	pass


class _DeskSubmit:
	"""frappe.local as it is inside the desk savedocs request that submits `name`."""

	def __init__(
		self,
		name="MAT-STE-130230",
		doctype="Stock Entry",
		cmd=fb.SAVEDOCS,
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
		return self

	def __exit__(self, *exc):
		if self._had_request:
			frappe.local.request = self._old_request
		else:
			del frappe.local.request
		frappe.local.form_dict = self._old_form
		setattr(frappe.local, fb._CTX, None)


class TestRefuseStoppedMaterialRequest(unittest.TestCase):
	def test_stopped_request_is_refused_with_erpnext_wording(self):
		with patch.object(
			fb.frappe, "get_all", return_value=["KGJPL-MR-MT-26-05541"]
		) as get_all:
			with self.assertRaises(frappe.InvalidStatusError) as cm:
				fb.refuse_stopped_material_request(_se([_row("A"), _row("B")]))
		self.assertIn("KGJPL-MR-MT-26-05541 is cancelled or stopped", str(cm.exception))
		self.assertIn("Re-open the Material Request", str(cm.exception))
		filters = get_all.call_args.kwargs["filters"]
		self.assertEqual(filters["name"], ["in", ["KGJPL-MR-MT-26-05541"]])
		self.assertEqual(filters["status"], ["in", ["Stopped", "Cancelled"]])

	def test_open_request_passes(self):
		with patch.object(fb.frappe, "get_all", return_value=[]):
			fb.refuse_stopped_material_request(_se([_row("A")]))

	def test_no_linked_request_reads_nothing(self):
		with patch.object(fb.frappe, "get_all") as get_all:
			fb.refuse_stopped_material_request(_se([_row("A", mr=None, mr_item=None)]))
		get_all.assert_not_called()

	def test_row_without_request_item_is_ignored_like_erpnext(self):
		with patch.object(fb.frappe, "get_all") as get_all:
			fb.refuse_stopped_material_request(_se([_row("A", mr_item=None)]))
		get_all.assert_not_called()

	def test_several_requests_are_read_once_and_named(self):
		rows = [_row("A", mr="MR-2"), _row("B", mr="MR-1"), _row("C", mr="MR-2")]
		with patch.object(
			fb.frappe, "get_all", return_value=["MR-1", "MR-2"]
		) as get_all:
			with self.assertRaises(frappe.InvalidStatusError) as cm:
				fb.refuse_stopped_material_request(_se(rows))
		get_all.assert_called_once()
		self.assertEqual(
			get_all.call_args.kwargs["filters"]["name"], ["in", ["MR-1", "MR-2"]]
		)
		self.assertIn("MR-1, MR-2", str(cm.exception))


class TestHookWiring(unittest.TestCase):
	def test_refusal_runs_before_any_lock(self):
		before_submit = hooks.doc_events["Stock Entry"]["before_submit"]
		refuse = before_submit.index(f"{M}.refuse_stopped_material_request")
		start = before_submit.index(f"{M}.start_progress")
		prelock = before_submit.index(
			"jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry.prelock_bins"
		)
		self.assertLess(refuse, start)
		self.assertLess(start, prelock)
		for i, h in enumerate(before_submit[:refuse]):
			self.assertNotIn(
				"lock_",
				h.rsplit(".", 1)[-1],
				f"lock hook {h} at {i} runs before the refusal",
			)

	def test_finish_is_last_on_submit(self):
		self.assertEqual(
			hooks.doc_events["Stock Entry"]["on_submit"][-1], f"{M}.finish_progress"
		)

	def test_row_counters_are_wired(self):
		self.assertIn(
			f"{M}.on_bundle_inserted",
			hooks.doc_events["Serial and Batch Bundle"]["after_insert"],
		)
		self.assertIn(
			"jewellery_erpnext.jewellery_erpnext.customization.serial_and_batch_bundle.serial_and_batch_bundle.after_insert",
			hooks.doc_events["Serial and Batch Bundle"]["after_insert"],
		)
		self.assertEqual(
			hooks.doc_events["Stock Ledger Entry"]["after_insert"],
			f"{M}.on_ledger_row_inserted",
		)


def _big_se(n=100, name="MAT-STE-130230"):
	return _se([_row(f"SER-{i}") for i in range(n)], name=name)


class TestProgress(unittest.TestCase):
	def setUp(self):
		setattr(frappe.local, fb._CTX, None)
		p = patch.object(fb.frappe, "publish_realtime")
		self.publish = p.start()
		self.addCleanup(p.stop)
		g = patch.object(
			fb.frappe,
			"get_all",
			side_effect=lambda *a, **k: [f"SER-{i}" for i in range(100)],
		)
		g.start()
		self.addCleanup(g.stop)

	def _messages(self):
		return [c.args[1]["message"] for c in self.publish.call_args_list]

	def _run_full_submit(self, se):
		fb.start_progress(se)
		for _ in range(200):
			fb.on_bundle_inserted(
				frappe._dict(voucher_type="Stock Entry", voucher_no=se.name)
			)
		for _ in range(200):
			fb.on_ledger_row_inserted(
				frappe._dict(voucher_type="Stock Entry", voucher_no=se.name)
			)
		fb.finish_progress(se)

	def test_large_desk_submit_reports_progress_throttled(self):
		with _DeskSubmit():
			self._run_full_submit(_big_se())
		msgs = self._messages()
		self.assertIn("100 rows", msgs[0])
		self.assertIn("serial / batch bundles 1 of 200", msgs[1])
		self.assertIn("serial / batch bundles 200 of 200", " | ".join(msgs))
		self.assertIn("stock ledger 190 of 200", " | ".join(msgs))
		self.assertIn("posting accounts", msgs[-2])
		self.assertIn("saving", msgs[-1])
		# 1 start + (1 + 20) bundles + (1 + 19) ledger + 1 accounts + 1 finish
		self.assertEqual(len(msgs), 44)
		percents = [c.args[1]["percent"] for c in self.publish.call_args_list]
		self.assertEqual(percents, sorted(percents))
		self.assertLessEqual(max(percents), 99)
		for c in self.publish.call_args_list:
			self.assertEqual(c.args[0], fb.EVENT)
			self.assertEqual(c.args[1]["name"], "MAT-STE-130230")
		self.assertIsNone(getattr(frappe.local, fb._CTX))

	def test_small_entry_sends_nothing(self):
		with _DeskSubmit():
			self._run_full_submit(_big_se(n=fb.MIN_ROWS - 1))
		self.publish.assert_not_called()

	def test_cascade_minted_entry_sends_nothing(self):
		# Inside an Employee IR submit: the request saves the Employee IR, not this entry.
		with _DeskSubmit(name="EMP-IR-Labh-2026-97891", doctype="Employee IR"):
			self._run_full_submit(_big_se())
		self.publish.assert_not_called()

	def test_other_stock_entry_in_same_request_sends_nothing(self):
		with _DeskSubmit(name="MAT-STE-999999"):
			self._run_full_submit(_big_se())
		self.publish.assert_not_called()

	def test_save_action_sends_nothing(self):
		with _DeskSubmit(action="Save"):
			self._run_full_submit(_big_se())
		self.publish.assert_not_called()

	def test_background_job_sends_nothing(self):
		had = hasattr(frappe.local, "request")
		old = getattr(frappe.local, "request", None)
		frappe.local.request = None
		try:
			self._run_full_submit(_big_se())
		finally:
			if had:
				frappe.local.request = old
			else:
				del frappe.local.request
		self.publish.assert_not_called()

	def test_rows_of_other_vouchers_are_not_counted(self):
		with _DeskSubmit():
			se = _big_se()
			fb.start_progress(se)
			self.publish.reset_mock()
			fb.on_bundle_inserted(
				frappe._dict(voucher_type="Stock Entry", voucher_no="MAT-STE-1")
			)
			fb.on_ledger_row_inserted(
				frappe._dict(voucher_type="Purchase Receipt", voucher_no=se.name)
			)
			self.publish.assert_not_called()
			self.assertEqual(getattr(frappe.local, fb._CTX)["bundles_done"], 0)
			self.assertEqual(getattr(frappe.local, fb._CTX)["ledger_done"], 0)

	def test_failing_send_never_breaks_the_submit(self):
		self.publish.side_effect = RuntimeError("redis down")
		with _DeskSubmit():
			self._run_full_submit(_big_se())
		self.assertTrue(self.publish.called)

	def test_failing_count_read_skips_progress(self):
		with _DeskSubmit(), patch.object(
			fb.frappe, "get_all", side_effect=RuntimeError("db")
		):
			self._run_full_submit(_big_se())
		self.publish.assert_not_called()

	def test_non_serial_rows_expect_no_bundles(self):
		with _DeskSubmit(), patch.object(fb.frappe, "get_all", return_value=[]):
			se = _big_se()
			fb.start_progress(se)
			ctx = getattr(frappe.local, fb._CTX)
		self.assertEqual(ctx["bundles"], 0)
		self.assertEqual(ctx["ledger"], 200)


if __name__ == "__main__":
	unittest.main()
