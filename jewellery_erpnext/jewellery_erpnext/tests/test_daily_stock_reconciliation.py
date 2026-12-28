# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""Daily Stock Reconciliation: comparison, tolerance, purity summary, reasons and approval.

Pure-logic: the reads the code makes are answered by stubs; nothing is written.
"""

import unittest
from contextlib import ExitStack
from unittest.mock import patch

import frappe
from frappe.utils import flt

from jewellery_erpnext.jewellery_erpnext.doctype.daily_stock_reconciliation import (
	daily_stock_reconciliation as dsr,
)
from jewellery_erpnext.jewellery_erpnext.doctype.daily_stock_reconciliation import (
	mismatch_trail as mt,
)

METAL, FINDING, DIAMOND = "Metal - V", "Finding - V", "Diamond - V"
ITEMS = {
	"M-22": {"item_name": "Gold 22", "item_group": METAL, "stock_uom": "Gram"},
	"M-18": {"item_name": "Gold 18", "item_group": METAL, "stock_uom": "Gram"},
	"F-22": {"item_name": "Finding 22", "item_group": FINDING, "stock_uom": "Gram"},
	"D-1": {"item_name": "Diamond", "item_group": DIAMOND, "stock_uom": "Carat"},
}
TOLERANCES = {"custom_metal_tolerance": 0.5, "custom_diamond_tolerance": 0.02}
WAREHOUSE, KARIGAR, OTHER = "Final Polish WO - T", "Karigar 1 - T", "Waxing - T"


def _system_settings(key=None, *args, **kwargs):
	return {"rounding_method": "Banker's Rounding", "time_zone": "Asia/Kolkata"}.get(
		key
	)


class _Base(unittest.TestCase):
	def setUp(self):
		self.stack = ExitStack()
		self.addCleanup(self.stack.close)
		self.stack.enter_context(
			patch.object(frappe, "get_system_settings", side_effect=_system_settings)
		)
		self.assertEqual(
			flt(1.0, 3), 1.0, "flt(x, 3) is zeroing -- the harness cannot fail"
		)


def _count(item_code, qty, gross_weight=0, counted=1):
	return frappe._dict(
		item_code=item_code, qty=qty, gross_weight=gross_weight, counted=counted
	)


class TestComparison(_Base):
	def compare(self, system, counts):
		rows = dsr.build_comparison(
			[{"item_code": code, "qty": qty} for code, qty in system],
			dsr.physical_totals(counts, ITEMS),
			ITEMS,
			TOLERANCES,
		)
		return {row.item_code: row for row in rows}

	def test_batches_of_an_item_become_one_row_and_short_is_negative(self):
		row = self.compare([("M-22", 60), ("M-22", 40)], [_count("M-22", 95)])["M-22"]
		self.assertEqual(
			(row.system_qty, row.physical_qty, row.difference_qty), (100, 95, -5)
		)
		self.assertEqual((row.difference_weight, row.status), (-5, dsr.SHORTAGE))

	def test_boxes_counted_apart_are_added(self):
		"""Each box lists every item; the rows a box did not count add nothing."""
		counts = [
			_count("M-22", 60),
			_count("M-18", 0, counted=0),
			_count("M-22", 40),
			_count("M-18", 7),
		]
		rows = self.compare([("M-22", 100), ("M-18", 7)], counts)
		self.assertEqual(
			{code: row.status for code, row in rows.items()},
			{"M-22": dsr.MATCHED, "M-18": dsr.MATCHED},
		)

	def test_not_counted_is_not_a_shortage_but_a_counted_zero_is(self):
		rows = self.compare([("M-22", 100), ("M-18", 7)], [_count("M-18", 0)])
		self.assertEqual(
			(rows["M-22"].status, rows["M-22"].difference_qty), (dsr.NOT_COUNTED, 0)
		)
		self.assertEqual(
			(rows["M-18"].status, rows["M-18"].difference_qty), (dsr.SHORTAGE, -7)
		)

	def test_an_item_erpnext_does_not_have_is_an_excess(self):
		row = self.compare([], [_count("M-18", 3)])["M-18"]
		self.assertEqual(
			(row.system_qty, row.difference_qty, row.status), (0, 3, dsr.EXCESS)
		)

	def test_carat_weight_is_in_gram(self):
		row = self.compare([("D-1", 10)], [_count("D-1", 9)])["D-1"]
		self.assertEqual((row.difference_qty, row.difference_weight), (-1, -0.2))

	def test_a_weight_alone_gives_the_quantity(self):
		row = self.compare([("D-1", 8.4)], [_count("D-1", 0, gross_weight=1.68)])["D-1"]
		self.assertEqual((row.physical_qty, row.status), (8.4, dsr.MATCHED))

	def test_tolerance_is_per_item_group(self):
		self.assertEqual(dsr.tolerance_of(METAL, TOLERANCES), 0.5)
		self.assertEqual(
			dsr.tolerance_of(FINDING, TOLERANCES), 0.5, "findings are metal"
		)
		self.assertEqual(dsr.tolerance_of(DIAMOND, TOLERANCES), 0.02)
		self.assertEqual(
			dsr.tolerance_of("Consumable", TOLERANCES),
			0,
			"not set: nothing is tolerated",
		)

	def test_the_tolerance_itself_is_still_within(self):
		for difference, status in (
			(0, dsr.MATCHED),
			(0.5, dsr.WITHIN),
			(-0.5, dsr.WITHIN),
			(0.501, dsr.EXCESS),
			(-0.501, dsr.SHORTAGE),
		):
			self.assertEqual(dsr.difference_status(difference, 0.5), status, difference)
		self.assertEqual(dsr.difference_status(0.001, 0), dsr.EXCESS)


class TestMessage(_Base):
	def message(self, *rows, not_counted=0):
		doc = frappe._dict(
			stock_comparison=[
				frappe._dict(
					row, stock_uom="Gram", counted=row["status"] != dsr.NOT_COUNTED
				)
				for row in rows
			],
			items_not_counted=not_counted,
		)
		return dsr.DailyStockReconciliation.build_message(doc).split("\n")

	def test_above_tolerance_first_then_within_then_not_counted(self):
		self.assertEqual(
			self.message(
				{
					"item_code": "M-18",
					"difference_qty": 0.2,
					"status": dsr.WITHIN,
					"likely_reason": None,
				},
				{
					"item_code": "M-22",
					"difference_qty": -5,
					"status": dsr.SHORTAGE,
					"likely_reason": "Likely: X.",
				},
				{"item_code": "F-22", "difference_qty": 0, "status": dsr.NOT_COUNTED},
				not_counted=1,
			),
			[
				"M-22: short 5.000 Gram. Likely: X.",
				"M-18: excess 0.200 Gram (within tolerance).",
				"Not counted (1): F-22",
			],
		)

	def test_all_matched(self):
		self.assertEqual(
			self.message(
				{"item_code": "M-22", "difference_qty": 0, "status": dsr.MATCHED}
			),
			["All 1 items match."],
		)


class TestPurityDifference(_Base):
	def test_grouped_by_item_group_and_purity_with_excess_and_shortage_apart(self):
		rows = [
			frappe._dict(
				item_code=code,
				item_group=group,
				stock_uom="Gram",
				difference_qty=difference,
			)
			for code, group, difference in (
				("A", METAL, 2),
				("B", METAL, -5),
				("C", METAL, 1),
				("D", FINDING, -1),
				("E", METAL, 0),
			)
		]
		touch = {"A": "22KT", "B": "22KT", "C": "18KT", "D": "22KT", "E": "22KT"}
		found = {
			(r["item_group"], r["purity"]): (
				r["positive_difference_qty"],
				r["negative_difference_qty"],
			)
			for r in dsr.purity_difference(rows, touch, {})
		}
		self.assertEqual(
			found,
			{
				(METAL, "22KT"): (2, 5),
				(METAL, "18KT"): (1, 0),
				(FINDING, "22KT"): (0, 1),
			},
		)


def _line(source, effect, voucher="V-1", **values):
	return mt._line(
		source,
		"M-22",
		effect,
		effect,
		voucher_type="Stock Entry",
		voucher_no=voucher,
		**values,
	)


class TestReasons(_Base):
	def reason(self, difference, *lines):
		kept, explained_by, left_out = mt.choose_lines(difference, list(lines))
		text = mt.verdict(
			{"stock_uom": "Gram", "difference_qty": difference},
			kept,
			explained_by,
			WAREHOUSE,
		)
		return text, [line.voucher_no for line in kept], left_out

	def test_a_real_open_movement_beats_a_look_alike(self):
		text, kept, _left = self.reason(
			-5,
			_line(mt.SAME_QTY_ENTRY, -5, "LOOK"),
			_line(mt.RESERVED, -5, "SRE"),
			_line(mt.DRAFT_ENTRY, -5, "DRAFT"),
		)
		self.assertTrue(text.startswith("Likely:"), text)
		self.assertIn("DRAFT", text)
		self.assertEqual(kept[0], "DRAFT")

	def test_a_look_alike_is_only_possible(self):
		for source in (mt.SAME_QTY_ENTRY, mt.RESERVED, mt.CORRECTED, mt.ELSEWHERE):
			text, *_rest = self.reason(-5, _line(source, -5))
			self.assertTrue(text.startswith("Possible:"), text)

	def test_open_movements_are_added_up_before_a_look_alike(self):
		text, *_rest = self.reason(
			-5,
			_line(mt.UNPOSTED, -3, "IR"),
			_line(mt.DRAFT_ENTRY, -2, "DRAFT"),
			_line(mt.ELSEWHERE, -5, "LOOK"),
		)
		self.assertIn("2 open movements together make 5.000 Gram: IR, DRAFT", text)

	def test_a_transfer_the_other_way_does_not_hide_what_adds_up(self):
		text, kept, _left = self.reason(
			-5,
			_line(mt.UNPOSTED, -3, "IR"),
			_line(mt.DRAFT_ENTRY, -2, "DRAFT"),
			_line(mt.IN_TRANSIT, 4, "TRANSIT"),
		)
		self.assertIn("together make 5.000 Gram", text)
		self.assertNotIn("TRANSIT", kept)

	def test_alternatives_are_never_added_up(self):
		text, *_rest = self.reason(
			-5, _line(mt.CANCELLED, -3, "A"), _line(mt.CANCELLED, -2, "B")
		)
		self.assertTrue(text.startswith("Partly explained"), text)

	def test_a_smaller_reservation_explains_nothing(self):
		text, *_rest = self.reason(-5, _line(mt.RESERVED, -2), _line(mt.RECENT, 0))
		self.assertTrue(
			text.startswith("No ERPNext record explains 5.000 Gram. Count again."), text
		)

	def test_what_is_not_listed_is_counted(self):
		lines = [
			_line(mt.SAME_QTY_ENTRY, -5, f"V-{i}")
			for i in range(mt.MAX_LINES_PER_ITEM + 4)
		]
		_text, kept, left_out = self.reason(-5, *lines)
		self.assertEqual((len(kept), left_out), (mt.MAX_LINES_PER_ITEM, 4))

	def test_every_source_has_a_sentence(self):
		for source in mt.SOURCE_ORDER:
			for effect in (-5, 5):
				text = mt.explain(_line(source, effect, other="X"), WAREHOUSE, "Gram")
				self.assertNotIn("{", text)
				self.assertIn("5.000 Gram", text)


class TestShopFloorJourneys(_Base):
	"""A MOP Log carries the whole balance forward: only the first and last places matter."""

	def lines(self, *moves):
		logs = [
			frappe._dict(
				manufacturing_work_order="MWO-1",
				item_code="M-22",
				batch_no="B",
				from_warehouse=start,
				to_warehouse=end,
				qty=qty,
				voucher_type="Employee IR",
				voucher_no=f"IR-{i}",
			)
			for i, (start, end, qty) in enumerate(moves)
		]
		return [
			(line.effect, line.voucher_no)
			for line in mt.shop_floor_journeys(logs, WAREHOUSE)
		]

	def test_went_out(self):
		self.assertEqual(self.lines((WAREHOUSE, KARIGAR, 5)), [(-5, "IR-0")])

	def test_a_long_journey_is_counted_once_with_what_left(self):
		self.assertEqual(
			self.lines((WAREHOUSE, KARIGAR, 5), (KARIGAR, OTHER, 4.9)), [(-5, "IR-0")]
		)

	def test_came_in_after_a_loss(self):
		self.assertEqual(
			self.lines((OTHER, KARIGAR, 5), (KARIGAR, WAREHOUSE, 4.9)), [(4.9, "IR-1")]
		)

	def test_out_and_back_or_passing_through_is_no_difference(self):
		self.assertEqual(
			self.lines((WAREHOUSE, KARIGAR, 5), (KARIGAR, WAREHOUSE, 5)), []
		)
		self.assertEqual(self.lines((OTHER, WAREHOUSE, 5), (WAREHOUSE, KARIGAR, 5)), [])


class TestApproval(_Base):
	STORE, CHIEF = "store@example.com", "chief@example.com"

	def move(
		self,
		before,
		after,
		user,
		docstatus=0,
		roles=(),
		**values,
	):
		old = frappe._dict(workflow_state=before)
		doc = frappe.new_doc(dsr.DAILY)
		doc.update(
			{
				"name": "DSR-1",
				"owner": self.STORE,
				"workflow_state": after,
				"docstatus": docstatus,
				"approval_required": 1,
				"explanation": "Checked twice",
				**values,
			}
		)
		with (
			patch.object(doc, "get_doc_before_save", return_value=old),
			patch.object(doc, "check_ready"),
			patch.object(frappe, "session", frappe._dict(user=user)),
			patch.object(frappe, "get_roles", return_value=list(roles)),
			patch.object(frappe, "get_all", return_value=[]),
		):
			doc.validate_approval()
		return doc

	def refused(self, text, *args, **kwargs):
		with self.assertRaises(
			frappe.ValidationError if "role" not in kwargs else kwargs.pop("role")
		) as caught:
			self.move(*args, **kwargs)
		self.assertIn(text, str(caught.exception))

	def test_above_tolerance_cannot_be_submitted_directly(self):
		self.refused(
			"needs the Chief of Production",
			dsr.DRAFT,
			dsr.SUBMITTED,
			self.STORE,
			docstatus=1,
		)

	def test_within_tolerance_is_submitted_without_approval(self):
		self.move(
			dsr.DRAFT, dsr.SUBMITTED, self.STORE, docstatus=1, approval_required=0
		)

	def test_sending_needs_an_explanation(self):
		self.refused(
			"Fill Explanation",
			dsr.DRAFT,
			dsr.PENDING_CHIEF,
			self.STORE,
			explanation=" ",
		)
		doc = self.move(dsr.DRAFT, dsr.PENDING_CHIEF, self.STORE)
		self.assertEqual(doc.sent_for_approval_by, self.STORE)

	def test_the_approval_is_recorded(self):
		doc = self.move(
			dsr.PENDING_CHIEF,
			dsr.SUBMITTED,
			self.CHIEF,
			docstatus=1,
			roles=[dsr.CHIEF_ROLE],
		)
		self.assertEqual(doc.chief_approved_by, self.CHIEF)

	def test_nobody_approves_their_own_check(self):
		self.refused(
			"someone else must approve",
			dsr.PENDING_CHIEF,
			dsr.SUBMITTED,
			self.STORE,
			docstatus=1,
			roles=[dsr.CHIEF_ROLE],
		)

	def test_the_role_is_needed(self):
		self.refused(
			"Only a Chief of Production",
			dsr.PENDING_CHIEF,
			dsr.SUBMITTED,
			self.CHIEF,
			docstatus=1,
			role=frappe.PermissionError,
		)

	def test_send_back_clears_who_sent_it(self):
		doc = self.move(
			dsr.PENDING_CHIEF, dsr.DRAFT, self.CHIEF, sent_for_approval_by=self.STORE
		)
		self.assertIsNone(doc.sent_for_approval_by)

	def test_only_a_counted_item_above_tolerance_needs_it(self):
		for statuses, required in (
			((dsr.MATCHED, dsr.NOT_COUNTED), 0),
			((dsr.WITHIN, dsr.NOT_COUNTED), 0),
			((dsr.SHORTAGE, dsr.NOT_COUNTED), 1),
			((dsr.EXCESS, dsr.MATCHED), 1),
			((dsr.NOT_COUNTED,), 0),
		):
			doc = frappe.new_doc(dsr.DAILY)
			for i, status in enumerate(statuses):
				doc.append(
					"stock_comparison",
					{
						"item_code": f"I-{i}",
						"status": status,
						"counted": status != dsr.NOT_COUNTED,
					},
				)
			with (
				patch.object(dsr, "purity_items", return_value={}),
				patch.object(dsr, "_metal_touch", return_value={}),
			):
				doc.set_summaries()
			self.assertEqual(doc.approval_required, required, statuses)


class TestCountIsSubmittedByHand(_Base):
	def count(self, docstatus, qty=95):
		return frappe.get_doc(
			{
				"doctype": dsr.PHYSICAL,
				"daily_stock_reconciliation": "DSR-1",
				"docstatus": docstatus,
				"items": [{"item_code": "M-22", "qty": qty, "counted": 1}],
			}
		)

	def link(self, count, daily_docstatus, state, old=None):
		with (
			patch.object(
				count, "get_doc_before_save", return_value=old or self.count(0)
			),
			patch.object(
				frappe.db,
				"get_value",
				return_value=frappe._dict(
					docstatus=daily_docstatus, workflow_state=state
				),
			),
		):
			count.validate_daily_link()
			count.before_submit()

	def test_cancelling_the_daily_check_only_frees_it(self):
		doc = frappe.new_doc(dsr.DAILY)
		with (
			patch.object(doc, "physical_documents", return_value=["P-1", "P-2"]),
			patch.object(doc, "add_comment"),
			patch.object(frappe.db, "set_value") as set_value,
			patch.object(frappe, "get_doc") as get_doc,
		):
			doc.on_cancel()
		get_doc.assert_not_called()  # so it can be neither submitted nor cancelled
		self.assertEqual(
			[call.args for call in set_value.call_args_list],
			[
				(dsr.PHYSICAL, name, "daily_stock_reconciliation", None)
				for name in ("P-1", "P-2")
			],
		)

	def test_the_daily_check_never_submits_it(self):
		self.assertFalse(hasattr(dsr.DailyStockReconciliation, "on_submit"))

	def test_only_a_free_count_of_the_same_warehouse_and_date_is_chosen(self):
		good = {
			"doctype": dsr.PHYSICAL,
			"company": "C",
			"set_warehouse": WAREHOUSE,
			"posting_date": "2026-12-28",
			"docstatus": 0,
		}
		check = frappe.new_doc(dsr.DAILY)
		check.update(
			{
				"name": "DSR-1",
				"company": "C",
				"warehouse": WAREHOUSE,
				"posting_date": "2026-12-28",
				"physical_stock_reconciliation": "P-1",
			}
		)
		for change, allowed in (
			({}, True),
			({"docstatus": 1}, True),
			({"daily_stock_reconciliation": "DSR-1"}, True),
			({"docstatus": 2}, False),
			({"daily_stock_reconciliation": "DSR-2"}, False),
			({"stock_reconcillation": "SR-1"}, False),
			({"set_warehouse": OTHER}, False),
			({"posting_date": "2026-12-27"}, False),
		):
			count, real = frappe.get_doc({**good, **change}), frappe.get_doc

			def get_doc(*args, count=count, real=real, **kwargs):
				return count if args == (dsr.PHYSICAL, "P-1") else real(*args, **kwargs)

			with (
				patch.object(count, "check_permission"),
				patch.object(frappe, "get_doc", side_effect=get_doc),
			):
				if allowed:
					check.validate_chosen_count()
				else:
					self.assertRaises(
						frappe.ValidationError, check.validate_chosen_count
					)

	def test_by_hand_before_and_after_the_daily_check(self):
		for docstatus, state in (
			(0, dsr.DRAFT),
			(0, dsr.PENDING_CHIEF),
			(1, dsr.SUBMITTED),
		):
			self.link(self.count(1), docstatus, state)

	def test_submitting_cannot_change_a_count_already_checked(self):
		with self.assertRaises(frappe.ValidationError):
			self.link(self.count(1, qty=100), 1, dsr.SUBMITTED)

	def test_a_draft_count_of_a_submitted_check_is_kept(self):
		count = self.count(0)
		value = frappe._dict(docstatus=1, workflow_state=dsr.SUBMITTED)
		with (
			patch.object(frappe.db, "get_value", return_value=value),
			self.assertRaises(frappe.ValidationError),
		):
			count.on_trash()


class TestRecordOnly(unittest.TestCase):
	def test_the_trail_never_holds_back_the_entry_it_names(self):
		"""A Link to a Stock Entry or a work order would refuse its cancellation (LinkExistsError)."""
		for field in ("voucher_no", "work_order", "batch_no"):
			self.assertEqual(
				frappe.get_meta("Daily Stock Mismatch Trail")
				.get_field(field)
				.fieldtype,
				"Data",
			)

	def test_it_is_a_plain_document(self):
		from erpnext.controllers.stock_controller import StockController

		self.assertFalse(issubclass(dsr.DailyStockReconciliation, StockController))
