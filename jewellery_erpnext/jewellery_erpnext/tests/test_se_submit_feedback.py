"""
DB-free tests for doc_events.stock_entry_submit_feedback (MAT-STE-130230, 21 Dec 2026).

1. A Stock Entry whose row Material Request is Stopped / Cancelled is refused in
   before_submit, before prelock_bins, with ERPNext's own wording and exception class.
2. expected_counts gives the progress text its totals (the progress itself is generic and
   tested in test_submit_progress).
Run with: bench --site <site> run-tests --module jewellery_erpnext.jewellery_erpnext.tests.test_se_submit_feedback
"""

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


class TestRefuseStoppedMaterialRequest(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		# Load this language's translations now, so their first read does not land in the
		# patched frappe.get_all of a test below.
		fb._("Material Request")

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


SP = "jewellery_erpnext.jewellery_erpnext.doc_events.submit_progress"


class TestHookWiring(unittest.TestCase):
	def test_refusal_runs_before_any_lock(self):
		before_submit = hooks.doc_events["Stock Entry"]["before_submit"]
		refuse = before_submit.index(f"{M}.refuse_stopped_material_request")
		start = before_submit.index(f"{SP}.start")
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


def _big_se(n=100, name="MAT-STE-130230"):
	return _se([_row(f"SER-{i}") for i in range(n)], name=name)


class TestExpectedCounts(unittest.TestCase):
	def test_serial_rows_expect_a_bundle_per_warehouse_side(self):
		with patch.object(
			fb.frappe, "get_all", return_value=[f"SER-{i}" for i in range(100)]
		):
			self.assertEqual(fb.expected_counts(_big_se()), (200, 200))

	def test_non_serial_rows_expect_no_bundles(self):
		with patch.object(fb.frappe, "get_all", return_value=[]):
			self.assertEqual(fb.expected_counts(_big_se()), (0, 200))

	def test_receipt_rows_count_one_side(self):
		rows = [_row(f"SER-{i}", s_wh=None) for i in range(5)]
		with patch.object(fb.frappe, "get_all", return_value=["SER-0", "SER-1"]):
			self.assertEqual(fb.expected_counts(_se(rows)), (2, 5))


if __name__ == "__main__":
	unittest.main()
