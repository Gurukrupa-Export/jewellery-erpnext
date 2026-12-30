# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""Daily Stock Reconciliation: comparison, tolerance, purity summary, reasons and approval.

Pure-logic: the reads the code makes are answered by stubs. Only TestSystemStock writes: a few ledger
rows of its own, taken back at the end of each test.
"""

import unittest
from contextlib import ExitStack
from unittest.mock import patch

import frappe
from frappe.model.document import Document
from frappe.utils import flt

from jewellery_erpnext.jewellery_erpnext.doc_events import (
	reconciliation_visibility as visibility,
)
from jewellery_erpnext.jewellery_erpnext.doctype.daily_stock_reconciliation import (
	daily_stock_reconciliation as dsr,
)
from jewellery_erpnext.jewellery_erpnext.doctype.daily_stock_reconciliation import (
	mismatch_trail as mt,
)
from jewellery_erpnext.jewellery_erpnext.doctype.daily_stock_reconciliation import (
	work_orders as wo,
)
from jewellery_erpnext.jewellery_erpnext.doctype.daily_stock_reconciliation import (
	workflow_roles as wr,
)
from jewellery_erpnext.jewellery_erpnext.doctype.physical_stock_reconciliation import (
	physical_stock_reconciliation as psr,
)
from jewellery_erpnext.patches import (
	create_daily_stock_reconciliation_workflow,
	rename_daily_stock_statuses,
	set_daily_stock_pure_weight,
	update_daily_stock_approval,
	use_workflow_roles_in_daily_stock,
)
from jewellery_erpnext.patches.add_daily_stock_tolerance_fields import (
	FIELDS as TOLERANCE_CUSTOM_FIELDS,
)
from jewellery_erpnext.patches.add_department_daily_stock_options import (
	FIELDS as DEPARTMENT_CUSTOM_FIELDS,
)
from jewellery_erpnext.patches.add_department_daily_stock_options import (
	TOLERANCES as DEPARTMENT_TOLERANCE_FIELDS,
)

METAL, FINDING, DIAMOND = "Metal - V", "Finding - V", "Diamond - V"
ITEMS = {
	"M-22": {"item_name": "Gold 22", "item_group": METAL, "stock_uom": "Gram"},
	"M-18": {"item_name": "Gold 18", "item_group": METAL, "stock_uom": "Gram"},
	"F-22": {"item_name": "Finding 22", "item_group": FINDING, "stock_uom": "Gram"},
	"D-1": {"item_name": "Diamond", "item_group": DIAMOND, "stock_uom": "Carat"},
}
TOLERANCES = {
	"custom_daily_stock_metal_tolerance": 0.5,
	"custom_daily_stock_diamond_tolerance": 0.02,
}
WAREHOUSE, KARIGAR, OTHER = "Final Polish WO - T", "Karigar 1 - T", "Waxing - T"
WAITING = "Send For Approval"
MAKER, HEAD, ADMIN = "Waxing Executive - T", "Production Head - T", "System Manager"


def _workflow(steps=None, states=None, **values):
	"""A Workflow with the site's own roles: ``steps`` are (state, action, next state, role)."""
	doc = frappe.new_doc("Workflow")
	doc.update({"name": "W", "document_type": dsr.DAILY, "is_active": 1, **values})
	for state, doc_status, role in states or (
		("Draft", "0", MAKER),
		(WAITING, "0", HEAD),
		("Submitted", "1", MAKER),
		("Cancelled", "2", MAKER),
	):
		doc.append(
			"states", {"state": state, "doc_status": doc_status, "allow_edit": role}
		)
	for state, action, next_state, role in steps or (
		("Draft", "Submit", "Submitted", MAKER),
		("Draft", "Send For Approval", WAITING, MAKER),
		(WAITING, "Approve", "Submitted", HEAD),
		(WAITING, "Send Back", "Draft", HEAD),
		("Submitted", "Cancel", "Cancelled", MAKER),
	):
		doc.append(
			"transitions",
			{
				"state": state,
				"action": action,
				"next_state": next_state,
				"allowed": role,
			},
		)
	return doc


def _system_settings(key=None, *args, **kwargs):
	return {"rounding_method": "Banker's Rounding", "time_zone": "Asia/Kolkata"}.get(
		key
	)


def _workflow_for_all():
	"""As the Workflow of the Stock Reconciliation: "All" on every step."""
	return _workflow(
		steps=(
			("Draft", "Submit", "Submitted", "All"),
			("Draft", "Send For Approval", WAITING, "All"),
			(WAITING, "Approve", "Submitted", "All"),
			("Submitted", "Cancel", "Cancelled", "All"),
		),
		states=(
			("Draft", "0", "All"),
			(WAITING, "0", "All"),
			("Submitted", "1", "All"),
			("Cancelled", "2", "All"),
		),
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
		self.assertEqual((row.difference_weight, row.status), (-5, dsr.NEGATIVE))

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
			(rows["M-18"].status, rows["M-18"].difference_qty), (dsr.NEGATIVE, -7)
		)

	def test_an_item_erpnext_does_not_have_is_an_excess(self):
		row = self.compare([], [_count("M-18", 3)])["M-18"]
		self.assertEqual(
			(row.system_qty, row.difference_qty, row.status), (0, 3, dsr.POSITIVE)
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

	def test_the_rate_tolerance_of_sales_documents_is_never_used(self):
		"""quotation.validate_rate reads these as a percentage of the rate: 5 (%) is not 5 gram."""
		used = {
			*dsr.TOLERANCE_FIELDS.values(),
			dsr.OTHER_TOLERANCE,
			dsr.WORK_ORDER_TOLERANCE,
		}
		rate_fields = {
			f"custom_{kind}_tolerance" for kind in ("metal", "diamond", "gemstone")
		}
		self.assertFalse(used & rate_fields)
		self.assertEqual(
			dsr.tolerance_of(METAL, dict.fromkeys(rate_fields, 5)),
			0,
			"a rate tolerance excuses no shortage",
		)
		self.assertLessEqual(
			used, {field["fieldname"] for field in TOLERANCE_CUSTOM_FIELDS}
		)

	def test_weight_never_disagrees_with_the_quantity(self):
		row = self.compare([("M-22", 95)], [_count("M-22", 95, gross_weight=90)])[
			"M-22"
		]
		self.assertEqual((row.status, row.difference_weight), (dsr.MATCHED, 0))

	def test_the_tolerance_itself_is_still_within(self):
		for difference, status in (
			(0, dsr.MATCHED),
			(0.5, dsr.WITHIN),
			(-0.5, dsr.WITHIN),
			(0.501, dsr.POSITIVE),
			(-0.501, dsr.NEGATIVE),
		):
			self.assertEqual(dsr.difference_status(difference, 0.5), status, difference)
		self.assertEqual(dsr.difference_status(0.001, 0), dsr.POSITIVE)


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
					"status": dsr.NEGATIVE,
					"likely_reason": "Likely: X.",
				},
				{"item_code": "F-22", "difference_qty": 0, "status": dsr.NOT_COUNTED},
				not_counted=1,
			),
			[
				"M-22: negative 5.000 Gram. Likely: X.",
				"M-18: positive 0.200 Gram (within tolerance).",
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
		self.assertIn("2 open movements together make 5.000 Gram:", text)
		self.assertIn("Stock Entry IR", text)
		self.assertIn("Stock Entry DRAFT", text)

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
		self.assertTrue(
			text.startswith("Partly Explained: 3.000 Gram of 5.000 Gram"), text
		)

	def test_a_smaller_reservation_explains_nothing(self):
		text, *_rest = self.reason(-5, _line(mt.RESERVED, -2), _line(mt.RECENT, 0))
		self.assertTrue(text.startswith("No ERPNext record explains 5.000 Gram."), text)

	def answer(self, difference, *lines, **item):
		kept, explained_by, _left = mt.choose_lines(difference, list(lines))
		return mt.answer(
			{"stock_uom": "Gram", "difference_qty": difference, **item},
			kept,
			explained_by,
			WAREHOUSE,
		)

	def test_an_answer_has_its_parts(self):
		found = self.answer(-5, _line(mt.DRAFT_ENTRY, -5, "DRAFT"))
		self.assertEqual(
			(found["certainty"], found["reason"]), (mt.LIKELY_LABEL, mt.DRAFT_ENTRY)
		)
		self.assertIn("submit this entry", found["what_to_do"])
		self.assertNotIn("DRAFT", found["explanation"])  # shown as evidence

	def test_every_source_but_a_plain_movement_says_what_to_do(self):
		for source in mt.SOURCE_ORDER:
			for effect in (-5, 5):
				text = mt.what_to_do(_line(source, effect, other="X"))
				self.assertEqual(bool(text), source != mt.RECENT, source)

	def test_another_record_that_fits_as_well_is_named(self):
		found = self.answer(
			-5, _line(mt.DRAFT_ENTRY, -5, "D-1"), _line(mt.DRAFT_ENTRY, -5, "D-2")
		)
		self.assertRegex(found["explanation"], r"same quantity is also in: D-[12]\.")
		found = self.answer(
			-5, _line(mt.DRAFT_ENTRY, -5, "D-1"), _line(mt.SAME_QTY_ENTRY, -5, "LOOK")
		)
		self.assertNotIn("LOOK", found["explanation"])

	def test_a_part_says_what_is_left(self):
		found = self.answer(
			-7, _line(mt.UNPOSTED, -3, "IR"), _line(mt.DRAFT_ENTRY, -2, "DRAFT")
		)
		self.assertEqual(found["certainty"], mt.PARTLY_LABEL)
		self.assertIn("5.000 Gram of 7.000 Gram is explained", found["explanation"])
		self.assertIn("the other 2.000 Gram", found["explanation"])

	def test_a_tiny_part_is_not_the_reason(self):
		found = self.answer(-50, _line(mt.EARLIER, -0.005))
		self.assertEqual(found["certainty"], mt.NOT_EXPLAINED_LABEL)
		found = self.answer(-50, _line(mt.EARLIER, -6), _line(mt.CANCELLED, -20))
		self.assertEqual(found["reason"], mt.CANCELLED)

	def test_no_record_is_said_plainly(self):
		found = self.answer(-5, _line(mt.RECENT, 0))
		self.assertEqual(found["certainty"], mt.NOT_EXPLAINED_LABEL)
		self.assertIn("Count again", found["what_to_do"])
		self.assertIn("Last movement", found["explanation"])
		within = self.answer(-5, status=dsr.WITHIN)
		self.assertIn("within the tolerance", within["what_to_do"])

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
	STORE, APPROVER = "store@example.com", "head@example.com"

	def move(
		self,
		before,
		after,
		user,
		docstatus=0,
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
			patch.object(
				frappe, "get_roles", side_effect=AssertionError("the Workflow decides")
			),
		):
			doc.validate_approval()
		return doc

	def refused(self, text, *args, **kwargs):
		with self.assertRaises(frappe.ValidationError) as caught:
			self.move(*args, **kwargs)
		self.assertIn(text, str(caught.exception))

	def test_the_workflow_alone_decides_when_an_approval_is_needed(self):
		for required in (0, 1):
			doc = self.move(
				dsr.DRAFT,
				dsr.SUBMITTED,
				self.STORE,
				docstatus=1,
				approval_required=required,
			)
			self.assertIsNone(doc.chief_approved_by)
		conditions = {
			(state, action): condition
			for state, action, *_, condition in create_daily_stock_reconciliation_workflow.TRANSITIONS
		}
		self.assertEqual(conditions[(dsr.DRAFT, "Submit")], "not doc.approval_required")
		self.assertEqual(
			conditions[(dsr.DRAFT, "Send For Approval")], "doc.approval_required"
		)

	def test_a_submit_without_the_buttons_is_a_step_too(self):
		"""Frappe checks role and condition only when the state changes."""
		from frappe.model import workflow as core

		def submit(before, state, allowed):
			"""``allowed``: what the Workflow offers this user in the state ``before``."""
			doc = frappe.new_doc(dsr.DAILY)
			doc.update({"name": "DSR-1", "workflow_state": state, "docstatus": 1})
			doc._doc_before_save = frappe._dict(workflow_state=before)
			with (
				patch.object(type(doc.meta), "get_workflow", return_value="W"),
				patch.object(core.frappe, "get_doc", return_value=_workflow()),
				patch.object(core, "get_workflow", return_value=_workflow()),
				patch.object(core, "get_transitions", return_value=allowed),
				patch.object(doc, "check_ready"),
				patch.object(doc, "validate_approval"),
			):
				doc.before_submit()
				core.validate_workflow(doc)  # what Frappe runs next
			return doc.workflow_state

		step = [frappe._dict(next_state=dsr.SUBMITTED)]
		for before in (dsr.DRAFT, WAITING):
			for state in (dsr.DRAFT, WAITING, dsr.SUBMITTED):
				self.assertEqual(submit(before, state, step), dsr.SUBMITTED)
				self.assertRaises(
					core.WorkflowPermissionError, submit, before, state, []
				)

	def test_sending_needs_an_explanation(self):
		self.refused(
			"Fill Explanation",
			dsr.DRAFT,
			WAITING,
			self.STORE,
			explanation=" ",
		)
		doc = self.move(dsr.DRAFT, WAITING, self.STORE)
		self.assertEqual(doc.sent_for_approval_by, self.STORE)

	def test_nothing_to_explain_when_the_site_sends_every_check(self):
		"""The form shows the field only above tolerance."""
		doc = self.move(
			dsr.DRAFT, WAITING, self.STORE, explanation="", approval_required=0
		)
		self.assertEqual(doc.sent_for_approval_by, self.STORE)

	def test_the_approval_is_recorded(self):
		"""Of whoever the Workflow let through, also one who counted, from any state it calls waiting."""
		for state in (WAITING, "Waiting For The Head"):
			for user in (self.APPROVER, self.STORE):
				doc = self.move(
					state,
					dsr.SUBMITTED,
					user,
					docstatus=1,
					counted_by=self.STORE,
					sent_for_approval_by=self.STORE,
				)
				self.assertEqual(doc.chief_approved_by, user)
				self.assertEqual(doc.sent_for_approval_by, self.STORE)

	def test_a_waiting_state_may_have_any_name(self):
		self.refused(
			"Fill Explanation",
			dsr.DRAFT,
			"Waiting For The Head",
			self.STORE,
			explanation="",
		)
		doc = self.move(dsr.DRAFT, "Waiting For The Head", self.STORE)
		self.assertEqual(doc.sent_for_approval_by, self.STORE)

	def notified(self, before, after, users, may=lambda user: True, workflow=None):
		"""Who gets the bell, and the message shown instead."""
		doc = frappe.new_doc(dsr.DAILY)
		doc.update({"name": "DSR-1", "workflow_state": after, "warehouse": WAREHOUSE})
		with (
			patch.object(
				doc,
				"get_doc_before_save",
				return_value=frappe._dict(workflow_state=before),
			),
			patch.object(wr, "get_workflow_name", return_value="W"),
			patch.object(
				frappe, "get_cached_doc", return_value=workflow or _workflow()
			),
			patch.object(
				dsr, "get_users_with_role", side_effect=lambda role: users.get(role, [])
			),
			patch.object(
				frappe,
				"has_permission",
				side_effect=lambda dt, ptype, doc, user: ptype == "submit"
				and may(user),
			),
			patch.object(frappe, "session", frappe._dict(user=self.STORE)),
			patch.object(dsr, "enqueue_create_notification") as send,
			patch.object(frappe, "msgprint") as message,
		):
			doc.notify_approvers()
		return (
			send.call_args.args[0] if send.called else [],
			message.call_args.args[0] if message.called else "",
		)

	def test_the_approvers_of_the_workflow_are_told(self):
		users = {HEAD: [self.APPROVER, "off@example.com"], MAKER: ["other@example.com"]}
		self.assertEqual(
			self.notified(
				dsr.DRAFT, WAITING, users, may=lambda user: user != "off@example.com"
			),
			([self.APPROVER], ""),
		)
		self.assertEqual(self.notified(WAITING, WAITING, users), ([], ""), "once")
		self.assertEqual(self.notified(WAITING, dsr.DRAFT, users), ([], ""))
		to, message = self.notified(dsr.DRAFT, WAITING, {})
		self.assertEqual(to, [])
		self.assertIn("set the role in the Workflow", message)
		self.assertEqual(
			self.notified(dsr.DRAFT, WAITING, {HEAD: [self.STORE]}),
			([], ""),
			"the sender is the approver",
		)

	def test_each_step_of_a_longer_approval_tells_its_own_role(self):
		workflow = _workflow(
			states=(
				("Draft", "0", MAKER),
				("Waiting 1", "0", HEAD),
				("Waiting 2", "0", ADMIN),
				("Submitted", "1", MAKER),
			),
			steps=(
				("Draft", "Send", "Waiting 1", MAKER),
				("Waiting 1", "Approve", "Waiting 2", HEAD),
				("Waiting 2", "Approve", "Submitted", ADMIN),
			),
		)
		users = {HEAD: ["one@example.com"], ADMIN: ["two@example.com"]}
		for before, after, to in (
			(dsr.DRAFT, "Waiting 1", "one@example.com"),
			("Waiting 1", "Waiting 2", "two@example.com"),
		):
			self.assertEqual(
				self.notified(before, after, users, workflow=workflow), ([to], "")
			)

	def test_send_back_clears_who_sent_it(self):
		doc = self.move(
			WAITING, dsr.DRAFT, self.APPROVER, sent_for_approval_by=self.STORE
		)
		self.assertIsNone(doc.sent_for_approval_by)

	def test_only_a_counted_item_above_tolerance_needs_it(self):
		for statuses, required in (
			((dsr.MATCHED, dsr.NOT_COUNTED), 0),
			((dsr.WITHIN, dsr.NOT_COUNTED), 0),
			((dsr.NEGATIVE, dsr.NOT_COUNTED), 1),
			((dsr.POSITIVE, dsr.MATCHED), 1),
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


class TestRowPureWeight(_Base):
	"""Each row of the Stock Comparison shows the pure gold of its difference, cut to 3 decimals."""

	PURITIES = {"M-22": 91.75}

	def test_of_the_difference(self):
		doc = frappe.new_doc(dsr.DAILY)
		for item_code, difference in (("M-22", -2.035), ("D-1", 3), ("M-22", 0)):
			doc.append(
				"stock_comparison",
				{
					"item_code": item_code,
					"difference_qty": difference,
					"pure_weight": 9,
				},
			)
		with (
			patch.object(dsr, "purity_items", return_value=self.PURITIES),
			patch.object(dsr, "_metal_touch", return_value={}),
		):
			doc.set_item_summaries()
		self.assertEqual([r.pure_weight for r in doc.stock_comparison], [-1.867, 0, 0])

	def test_rows_already_saved_are_filled(self):
		patch_module = set_daily_stock_pure_weight
		rows = [
			frappe._dict(name="r1", item_code="M-22", difference_qty=-2.035),
			frappe._dict(name="r2", item_code="D-1", difference_qty=3),
		]
		with (
			patch.object(frappe, "get_all", return_value=rows),
			patch.object(patch_module, "purity_items", return_value=self.PURITIES),
			patch.object(frappe.db, "set_value") as set_value,
		):
			patch_module.execute()
		self.assertEqual(
			[c.args[1:] for c in set_value.call_args_list],
			[("r1", "pure_weight", -1.867)],
		)


class TestCountFollowsItsDailyCheck(_Base):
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

	def follow(self, action, counts, fails=None):
		"""What ``on_<action>`` of the check does to its ``counts`` ({name: docstatus}): ``(done, freed)``."""
		doc, done = frappe.new_doc(dsr.DAILY), []

		class Count:
			def __init__(self, name):
				self.name, self.flags = name, frappe._dict()

			def run(self, what):
				assert self.flags.ignore_permissions  # an approver may only read counts
				if self.name == fails:
					frappe.throw("Row 1 is wrong")
				done.append((self.name, what))

			def submit(self):
				self.run("submit")

			def cancel(self):
				self.run("cancel")

		def linked(docstatus=None):
			return [n for n, d in counts.items() if docstatus is None or d == docstatus]

		with (
			patch.object(doc, "physical_documents", side_effect=linked),
			patch.object(doc, "count_people", return_value=[]),
			patch.object(doc, "db_set"),
			patch.object(doc, "add_comment"),
			patch.object(dsr, "link_count") as link,
			patch.object(
				frappe, "get_doc", side_effect=lambda _doctype, name: Count(name)
			),
		):
			getattr(doc, f"on_{action}")()
		return done, [call.args for call in link.call_args_list]

	def test_submitted_with_the_daily_check(self):
		for counts, done in (
			({}, []),
			({"P-1": 0}, [("P-1", "submit")]),
			({"P-1": 0, "P-2": 0, "P-3": 1}, [("P-1", "submit"), ("P-2", "submit")]),
		):
			self.assertEqual(self.follow("submit", counts), (done, []))

	def test_one_count_that_fails_stops_the_daily_check(self):
		for action, docstatus in (("submit", 0), ("cancel", 1)):
			with self.assertRaisesRegex(frappe.ValidationError, "P-2.*Row 1 is wrong"):
				self.follow(action, {"P-1": docstatus, "P-2": docstatus}, fails="P-2")

	def test_cancelled_with_the_daily_check(self):
		"""A draft left by a check submitted before counts followed it is only freed."""
		self.assertEqual(
			self.follow("cancel", {"P-1": 1, "P-2": 0}),
			([("P-1", "cancel")], [("P-2", None)]),
		)

	def test_discarding_a_draft_check_only_frees_it(self):
		self.assertEqual(
			self.follow("discard", {"P-1": 1, "P-2": 0}),
			([], [("P-1", None), ("P-2", None)]),
		)

	def test_it_shows_the_state_of_the_daily_check(self):
		for docstatus, state, shown in (
			(0, dsr.DRAFT, dsr.DRAFT),
			(0, WAITING, WAITING),
			(1, dsr.SUBMITTED, dsr.SUBMITTED),
		):
			check = frappe.new_doc(dsr.DAILY)
			check.update(
				{"name": "DSR-1", "docstatus": docstatus, "workflow_state": state}
			)
			counts = [
				frappe._dict({"name": "P-1", psr.CHILD_STATUS_FIELD: "Other"}),
				frappe._dict({"name": "P-2", psr.CHILD_STATUS_FIELD: shown}),
			]
			with (
				patch.object(frappe, "get_all", return_value=counts),
				patch.object(dsr, "write_on_count") as write,
			):
				check.show_state_on_counts()
			write.assert_called_once_with("P-1", {psr.CHILD_STATUS_FIELD: shown})
			count = self.count(docstatus)
			value = frappe._dict(docstatus=docstatus, workflow_state=state)
			with patch.object(frappe.db, "get_value", return_value=value):
				count.set_stock_reconciliation_status()
			self.assertEqual(count.get(psr.CHILD_STATUS_FIELD), shown)

	def test_a_cancelled_count_shows_it(self):
		count = self.count(1)
		count.set(psr.CHILD_STATUS_FIELD, dsr.SUBMITTED)
		count.counted_by = "counter@example.com"
		with patch.object(count, "check_daily_in_draft"):
			count.before_cancel()
		self.assertEqual(count.get(psr.CHILD_STATUS_FIELD), "Cancelled")

	def test_a_freed_count_shows_no_state(self):
		for daily, values in (
			("DSR-1", {"daily_stock_reconciliation": "DSR-1"}),
			(None, {"daily_stock_reconciliation": None, psr.CHILD_STATUS_FIELD: None}),
		):
			with patch.object(dsr, "write_on_count") as write:
				dsr.link_count("P-1", daily)
			write.assert_called_once_with("P-1", values)

	def test_an_older_count_of_another_department_is_submitted(self):
		"""The check compared it already: its header can't stop the check now."""
		daily = frappe._dict(department="Casting", check_type="Items", company="C")
		for docstatus in (0, 1):
			count = self.count(docstatus)
			count.department = "Setting"
			with patch.object(frappe.db, "get_value", return_value=daily):
				if docstatus:
					count.set_daily_header()
					self.assertEqual(count.department, "Setting")
				else:
					self.assertRaises(frappe.ValidationError, count.set_daily_header)

	def amended(self, doc, get_value):
		"""``doc`` as it reaches Frappe's insert."""
		with (
			patch.object(frappe.db, "get_value", side_effect=get_value),
			patch.object(Document, "insert"),
		):
			doc.insert()
		return doc

	def test_an_amended_count_goes_to_the_amended_check(self):
		for docstatus, draft, daily in (
			(2, "DSR-1-1", "DSR-1-1"),
			(2, None, None),
			(1, "DSR-1-1", "DSR-1"),
		):

			def get_value(_doctype, name, *args, docstatus=docstatus, draft=draft):
				if name == "DSR-1":
					return docstatus
				self.assertEqual(
					(name["amended_from"], name["docstatus"]), ("DSR-1", 0)
				)
				return draft

			count = self.count(0)
			count.amended_from = "P-1"
			self.amended(count, get_value)
			self.assertEqual(count.daily_stock_reconciliation, daily)

	def test_an_amended_check_drops_the_cancelled_count(self):
		for docstatus, amended_from, kept in (
			(2, "DSR-1", None),
			(1, "DSR-1", "P-1"),
			(2, None, "P-1"),  # not amended: Frappe refuses the link
		):
			check = frappe.new_doc(dsr.DAILY)
			check.update(
				{"amended_from": amended_from, "physical_stock_reconciliation": "P-1"}
			)
			self.amended(check, lambda *args, docstatus=docstatus: docstatus)
			self.assertEqual(check.physical_stock_reconciliation, kept)

	def test_statuses_already_saved_are_renamed(self):
		with patch.object(frappe.db, "set_value") as set_value:
			rename_daily_stock_statuses.execute()
		self.assertEqual(
			{
				(c.args[0], c.args[1]["status"], c.args[3])
				for c in set_value.call_args_list
			},
			{
				(table, old, new)
				for table in (
					"Daily Stock Comparison",
					"Daily Stock Work Order",
					"Daily Stock Mismatch Summary",
				)
				for old, new in (("Excess", dsr.POSITIVE), ("Shortage", dsr.NEGATIVE))
			},
		)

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

	def test_the_state_has_the_name_stock_reconciliation_uses(self):
		new = update_daily_stock_approval
		self.assertEqual(new.NEW, WAITING)
		steps = {
			(state, action, to)
			for state, action, to, *_ in create_daily_stock_reconciliation_workflow.TRANSITIONS
		}
		self.assertIn((dsr.DRAFT, "Submit", dsr.SUBMITTED), steps)
		self.assertIn((dsr.DRAFT, "Send For Approval", WAITING), steps)
		self.assertIn((WAITING, "Approve", dsr.SUBMITTED), steps)
		workflow = frappe._dict(
			states=[frappe._dict(state=new.OLD), frappe._dict(state="Draft")],
			transitions=[
				frappe._dict(state="Draft", next_state=new.OLD, allowed="Mine"),
				frappe._dict(state=new.OLD, next_state="Submitted", action="Approve"),
			],
			flags=frappe._dict(),
		)
		for row in (*workflow.states, *workflow.transitions):
			row.set = row.__setitem__
		saves = []
		workflow.save = lambda: saves.append(1)
		for _run in range(2):
			with (
				patch.object(frappe, "get_all", return_value=["W"]),
				patch.object(frappe, "get_doc", return_value=workflow),
				patch.object(frappe.db, "set_value") as set_value,
			):
				new.update_workflow()
				new.rename_saved_states()
		self.assertEqual(len(saves), 1)  # nothing left to rename the second time
		self.assertEqual([r.state for r in workflow.states], [new.NEW, "Draft"])
		self.assertEqual(
			[(r.state, r.next_state) for r in workflow.transitions],
			[("Draft", new.NEW), (new.NEW, "Submitted")],
		)
		self.assertEqual(workflow.transitions[0].allowed, "Mine")
		self.assertEqual(
			[row.allow_self_approval for row in workflow.transitions], [None, 1]
		)
		self.assertEqual(
			[(c.args[0], c.args[3]) for c in set_value.call_args_list],
			[
				(dsr.DAILY, new.NEW),
				("Workflow Action", new.NEW),
				(dsr.PHYSICAL, new.NEW),
			],
		)

	def test_reasons_are_shown_on_a_site_with_its_own_permissions(self):
		for present, added in (
			((), []),
			((0,), ["System Manager"]),
			((0, 1), []),
		):

			def exists(_doctype, filters, present=present):
				return filters.get("permlevel", 0) in present

			with (
				patch.object(frappe.db, "exists", side_effect=exists),
				patch.object(frappe, "get_doc") as get_doc,
				patch.object(frappe, "clear_cache"),
			):
				update_daily_stock_approval.allow_reasons()
			rows = [call.args[0] for call in get_doc.call_args_list]
			self.assertEqual([row["role"] for row in rows], added)
			for row in rows:
				self.assertEqual((row["permlevel"], row["read"]), (1, 1))
				self.assertNotIn("write", row)

	def test_never_submitted_ahead_of_its_daily_check(self):
		for state in (dsr.DRAFT, WAITING):
			with self.assertRaisesRegex(frappe.ValidationError, "submitted together"):
				self.link(self.count(1), 0, state)
		self.link(self.count(1), 1, dsr.SUBMITTED)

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


class TestCounting(_Base):
	"""PhysicalStockReconciliation.set_daily_counts: what was typed becomes the counted quantity."""

	def save(self, saved=None, item="M-22", **typed):
		def document(values):
			return frappe.get_doc(
				{
					"doctype": dsr.PHYSICAL,
					"daily_stock_reconciliation": "DSR-1",
					"items": [{"name": "row-1", "item_code": item, **values}],
				}
			)

		doc = document({**(saved or {}), **typed})
		with (
			patch.object(
				doc,
				"get_doc_before_save",
				return_value=document(saved) if saved else None,
			),
			patch.object(psr, "bulk_map", return_value=ITEMS),
		):
			doc.set_daily_counts()
		row = doc.items[0]
		return flt(row.qty), flt(row.gross_weight), row.counted

	def test_a_weight_alone_gives_the_quantity(self):
		self.assertEqual(self.save(gross_weight=95), (95, 95, 1))
		self.assertEqual(self.save(item="D-1", gross_weight=1.68), (8.4, 1.68, 1))

	def test_a_corrected_weight_reaches_the_quantity(self):
		saved = {"qty": 95, "gross_weight": 95, "counted": 1}
		self.assertEqual(self.save(saved, gross_weight=90), (90, 90, 1))
		self.assertEqual(self.save(saved, gross_weight=100), (100, 100, 1))
		saved = {"qty": 10, "gross_weight": 2, "counted": 1}
		self.assertEqual(self.save(saved, "D-1", gross_weight=1.8), (9, 1.8, 1))

	def test_a_corrected_quantity_reaches_the_weight(self):
		saved = {"qty": 95, "gross_weight": 95, "counted": 1}
		self.assertEqual(self.save(saved, qty=94), (94, 94, 1))

	def test_a_cleared_quantity_is_never_guessed(self):
		"""Beside the old weight it may mean not counted or none found, so it is refused."""
		saved = {"qty": 95, "gross_weight": 95, "counted": 1}
		with self.assertRaises(frappe.ValidationError) as caught:
			self.save(saved, qty=0)
		self.assertIn("Clear the weight too", str(caught.exception))
		self.assertEqual(self.save(saved, qty=0, gross_weight=0), (0, 0, 1), "ticked")
		self.assertEqual(self.save(saved, qty=0, gross_weight=0, counted=0), (0, 0, 0))
		self.assertEqual(self.save(saved, qty=0, gross_weight=90), (90, 90, 1))

	def test_everyone_who_changed_a_quantity_is_kept(self):
		def count(qty=95, **values):
			doc = frappe.get_doc(
				{"doctype": dsr.PHYSICAL, "items": [{"item_code": "M-22", "qty": qty}]}
			)
			return doc.update({"owner": "a", "modified_by": "b", **values})

		def people(new, old, user="c", original=None):
			with (
				patch.object(new, "get_doc_before_save", return_value=old),
				patch.object(frappe, "session", frappe._dict(user=user)),
				patch.object(frappe, "get_doc", return_value=original),
			):
				new.set_counted_by()
			return new.counted_by

		self.assertEqual(people(count(), None), "c", "a new one")
		self.assertEqual(
			people(count(90), count()), "a\nb\nc", "saved before the field"
		)
		self.assertEqual(people(count(90), count(counted_by="d")), "a\nd\nc")
		forged = count(counted_by="x")
		self.assertEqual(people(forged, count(counted_by="d")), "a\nd", "no change")
		ticked = count()
		ticked.items[0].counted = 1
		self.assertEqual(people(ticked, count(counted_by="d")), "a\nd", "only linked")
		cancelled = count()
		with (
			patch.object(cancelled, "check_daily_in_draft"),
			patch.object(frappe.db, "get_value", return_value=count()),
		):
			cancelled.before_cancel()
		self.assertEqual(cancelled.counted_by, "a\nb", "before the cancel replaces b")
		amended = count(amended_from="P-0")
		self.assertEqual(
			people(amended, None, original=count(counted_by="d")), "a\nd\nc"
		)

	def test_rows_keep_the_employee_warehouse_they_were_counted_in(self):
		doc = frappe.get_doc(
			{
				"doctype": dsr.PHYSICAL,
				"daily_stock_reconciliation": "DSR-1",
				"items": [{"warehouse": w} for w in (KARIGAR, OTHER, None)],
			}
		)
		daily = frappe._dict(company="C", warehouse="Parent - T")
		with (
			patch.object(frappe.db, "get_value", return_value=daily),
			patch.object(mt, "warehouses_of", return_value=[KARIGAR]),
		):
			doc.set_daily_header()
		self.assertEqual(
			[row.warehouse for row in doc.items], [KARIGAR, "Parent - T", "Parent - T"]
		)

	def test_both_typed_and_different_is_refused(self):
		saved = {"qty": 95, "gross_weight": 95, "counted": 1}
		for before in (None, saved):
			with self.assertRaises(frappe.ValidationError) as caught:
				self.save(before, qty=80, gross_weight=70)
			self.assertIn("Row #1", str(caught.exception))
		self.assertEqual(self.save(saved, qty=80, gross_weight=80), (80, 80, 1))

	def test_an_item_in_pieces_keeps_its_weight(self):
		with patch.dict(ITEMS, {"P-1": {"stock_uom": "Nos"}}):
			self.assertEqual(self.save(item="P-1", qty=3, gross_weight=7), (3, 7, 1))
			self.assertRaises(
				frappe.ValidationError, self.save, item="P-1", gross_weight=7
			)

	def test_counted_is_ticked_by_a_figure_or_by_hand(self):
		self.assertEqual(self.save(), (0, 0, 0))
		self.assertEqual(self.save(qty=5), (5, 0, 1))
		self.assertEqual(self.save(counted=1), (0, 0, 1), "really zero")

	def test_a_negative_count_is_refused(self):
		self.assertRaises(frappe.ValidationError, self.save, qty=-1)


class TestChosenCount(_Base):
	"""DailyStockReconciliation.link_chosen_count and what the count's own form does."""

	def daily(self, **values):
		doc = frappe.new_doc(dsr.DAILY)
		doc.update(
			{
				"name": "DSR-1",
				"company": "C",
				"warehouse": WAREHOUSE,
				"posting_date": "2026-12-28",
				**values,
			}
		)
		return doc

	def choose(self, rows, docstatus=0, old=None, linked=(), chosen="P-1", **values):
		"""``({item_code: counted}, freed counts, messages)`` after the save that chooses P-1."""
		check = self.daily(physical_stock_reconciliation=chosen, **values)
		count = frappe.get_doc(
			{"doctype": dsr.PHYSICAL, "name": "P-1", "docstatus": docstatus}
		)
		for item_code, qty, counted in rows:
			count.append(
				"items", {"item_code": item_code, "qty": qty, "counted": counted}
			)
		for doc in (count, *count.items):
			doc.db_set = lambda field, value, doc=doc, **kwargs: doc.set(field, value)
		with (
			patch.object(check, "get_doc_before_save", return_value=old),
			patch.object(check, "physical_documents", return_value=list(linked)),
			patch.object(frappe, "get_doc", return_value=count),
			patch.object(frappe.db, "get_value", return_value="counter@example.com"),
			patch.object(frappe.db, "set_value") as set_value,
			patch.object(frappe, "msgprint") as msgprint,
		):
			check.link_chosen_count()
		calls = set_value.call_args_list
		links = [(c.args[1], c.args[2]["daily_stock_reconciliation"]) for c in calls]
		self.linked_to = next((daily for _name, daily in links if daily), None)
		for call in calls:
			self.assertEqual(call.kwargs, {"modified_by": "counter@example.com"})
		return (
			{row.item_code: row.counted for row in count.items},
			[name for name, daily in links if not daily],
			" ".join(call.args[0] for call in msgprint.call_args_list),
		)

	def test_zero_in_an_earlier_count_is_counted(self):
		"""100 g in the system and 0 in the count is a negative difference, not an item nobody counted."""
		for docstatus, advice in ((0, "untick Counted"), (1, "choose another count")):
			ticks, _freed, message = self.choose(
				[("M-22", 0, 0), ("M-18", 50, 0)], docstatus
			)
			self.assertEqual(ticks, {"M-22": 1, "M-18": 1})
			self.assertEqual(self.linked_to, "DSR-1")
			self.assertIn("M-22", message)
			self.assertNotIn("M-18", message)
			self.assertIn(advice, message)

	def test_a_count_with_ticks_keeps_what_was_not_counted(self):
		ticks, _freed, message = self.choose([("M-22", 0, 0), ("M-18", 50, 1)])
		self.assertEqual((ticks, message), ({"M-22": 0, "M-18": 1}, ""))

	def test_an_item_found_on_another_row_is_not_named_as_zero(self):
		_ticks, _freed, message = self.choose([("M-22", 0, 0), ("M-22", 5, 0)])
		self.assertEqual(message, "")

	def test_the_count_chosen_before_is_freed(self):
		old = self.daily(physical_stock_reconciliation="P-0")
		self.assertEqual(self.choose([("M-22", 5, 0)], old=old)[1], ["P-0"])
		old = self.daily(physical_stock_reconciliation="P-1")
		self.assertEqual(self.choose([("M-22", 5, 0)], old=old)[1], [])

	def test_another_warehouse_frees_every_count(self):
		"""Also the one linked from its own form, which this check does not name."""
		old = self.daily(warehouse=OTHER)
		_ticks, freed, message = self.choose(
			[], old=old, linked=["P-7", "P-8"], chosen=None
		)
		self.assertEqual(freed, ["P-7", "P-8"])
		self.assertIn("P-7, P-8", message)

	def test_a_count_released_on_its_own_form_is_forgotten(self):
		def count(daily):
			return frappe.get_doc(
				{
					"doctype": dsr.PHYSICAL,
					"name": "P-1",
					"daily_stock_reconciliation": daily,
				}
			)

		for now, named, forgotten in (
			(None, "P-1", True),
			("DSR-2", "P-1", True),
			(None, "P-9", False),
			("DSR-1", "P-1", False),
		):
			doc = count(now)
			with (
				patch.object(doc, "get_doc_before_save", return_value=count("DSR-1")),
				patch.object(frappe.db, "get_value", return_value=named),
				patch.object(frappe.db, "set_value") as set_value,
			):
				doc.on_update()
			self.assertEqual(
				[call.args for call in set_value.call_args_list],
				[(dsr.DAILY, "DSR-1", "physical_stock_reconciliation", None)]
				if forgotten
				else [],
				(now, named),
			)


class TestFiguresStayTrue(_Base):
	"""The figures of a daily check are those of its own count and stock, until it is submitted."""

	def daily(self, warehouse=WAREHOUSE, system=100, physical=95, **values):
		doc = frappe.new_doc(dsr.DAILY)
		doc.update(
			{
				"name": "DSR-1",
				"company": "C",
				"warehouse": warehouse,
				"posting_date": "2026-12-28",
				**values,
			}
		)
		doc.append("items", {"item_code": "M-22", "qty": system})
		if physical is not None:
			doc.append(
				"stock_comparison",
				{
					"item_code": "M-22",
					"system_qty": system,
					"counted": 1,
					"physical_qty": physical,
					"physical_weight": physical,
					"difference_qty": physical - system,
					"status": dsr.NEGATIVE,
					"likely_reason": "Likely: moved",
				},
			)
		return doc

	def compare(self, new, old):
		with (
			patch.object(dsr, "bulk_map", return_value=ITEMS),
			patch.object(dsr, "find_reasons", return_value=({}, [], {})),
			patch.object(new, "tolerances", return_value={}),
			patch.object(frappe, "msgprint") as msgprint,
		):
			new.set_physical_side(old)
		return new.stock_comparison[0], [
			call.args[0] for call in msgprint.call_args_list
		]

	def test_a_save_keeps_the_counted_figures(self):
		row, messages = self.compare(self.daily(), self.daily())
		self.assertEqual(
			(row.physical_qty, row.status, row.likely_reason),
			(95, dsr.NEGATIVE, "Likely: moved"),
		)
		self.assertEqual(messages, [])

	def test_another_warehouse_drops_the_counted_figures(self):
		row, messages = self.compare(
			self.daily(warehouse=OTHER, system=40), self.daily()
		)
		self.assertEqual(
			(row.system_qty, row.counted, row.status), (40, 0, dsr.NOT_COUNTED)
		)
		self.assertEqual(messages, [])

	def test_stock_fetched_after_the_count_is_said(self):
		row, messages = self.compare(self.daily(system=40), self.daily())
		self.assertEqual(row.difference_qty, 55)
		self.assertIn("M-22: 100.000 &rarr; 40.000 Gram", messages[0])

	def test_a_count_changed_after_get_physical_recon_is_refused(self):
		doc = self.daily()
		for now, allowed in ((95, True), (90, False), (None, False)):
			counts = (
				{}
				if now is None
				else {
					"M-22": {"counted": 1, "physical_qty": now, "physical_weight": now}
				}
			)
			with patch.object(doc, "counted_now", return_value=counts):
				if allowed:
					doc.check_ready()
				else:
					self.assertRaises(frappe.ValidationError, doc.check_ready)

	def test_nothing_changes_while_it_waits_or_on_submit(self):
		for state, docstatus in ((WAITING, 0), (dsr.SUBMITTED, 1)):
			for change in (
				{},
				{"physical": 100},
				{"system": 95},
				{"warehouse": OTHER},
				{"explanation": "Other"},
				{"physical_stock_reconciliation": "P-2"},
			):
				old = self.daily(workflow_state=WAITING)
				new = self.daily(
					**{"workflow_state": state, "docstatus": docstatus, **change}
				)
				with patch.object(new, "get_doc_before_save", return_value=old):
					if change:
						self.assertRaises(frappe.ValidationError, new.validate)
					else:
						new.validate()


class TestCountedHere(_Base):
	"""Physical figures typed or uploaded in Stock Comparison, without a Physical Stock Reconciliation."""

	USER = "store@example.com"

	def check(self, rows, system=None, **values):
		doc = frappe.new_doc(dsr.DAILY)
		doc.update(
			{
				"name": "DSR-1",
				"company": "C",
				"warehouse": WAREHOUSE,
				"posting_date": "2026-12-28",
				"all_items": 1,
				**values,
			}
		)
		for code, qty in (system or {"M-22": 100, "D-1": 10}).items():
			doc.append("items", {"item_code": code, "qty": qty, "warehouse": WAREHOUSE})
		for row in rows:
			doc.append("stock_comparison", row)
		return doc

	def save(self, new, old=None, linked=(), user=USER, stock=None):
		def load(codes):
			new.set("items", stock)
			self.loaded = codes

		with (
			patch.object(dsr, "bulk_map", return_value=ITEMS),
			patch.object(dsr, "find_reasons", return_value=({}, [], {})),
			patch.object(new, "tolerances", return_value={}),
			patch.object(new, "physical_documents", return_value=list(linked)),
			patch.object(new, "load_system_stock", side_effect=load),
			patch.object(frappe, "session", frappe._dict(user=user)),
			patch.object(frappe, "msgprint") as msgprint,
		):
			new.set_physical_side(old)
		self.messages = " ".join(call.args[0] for call in msgprint.call_args_list)
		return {row.item_code: row for row in new.stock_comparison}

	def test_empty_is_not_counted_and_a_ticked_zero_is(self):
		new = self.check(
			[
				{"item_code": "M-22", "physical_qty": 0, "counted": 1},
				{"item_code": "D-1", "physical_qty": 0},
			]
		)
		rows = self.save(new)
		self.assertEqual(
			(rows["M-22"].status, rows["M-22"].difference_qty), (dsr.NEGATIVE, -100)
		)
		self.assertEqual(rows["D-1"].status, dsr.NOT_COUNTED)
		self.assertEqual((new.count_source, new.counted_by), (dsr.TYPED, self.USER))

	def test_only_the_physical_figures_of_the_file_are_used(self):
		rows = self.save(
			self.check(
				[
					{
						"item_code": "M-22",
						"physical_qty": 95,
						"system_qty": 95,
						"difference_qty": 0,
						"status": dsr.MATCHED,
						"tolerance": 50,
					}
				]
			)
		)
		row = rows["M-22"]
		self.assertEqual(
			(row.system_qty, row.difference_qty, row.tolerance, row.status),
			(100, -5, 0, dsr.NEGATIVE),
		)

	def test_a_weight_gives_the_quantity_and_a_corrected_one_reaches_it(self):
		old = self.check([{"item_code": "D-1", "physical_weight": 2}])
		self.assertEqual(self.save(old)["D-1"].physical_qty, 10)
		new = self.check(
			[{"item_code": "D-1", "physical_qty": 10, "physical_weight": 1.8}]
		)
		self.assertEqual(self.save(new, old)["D-1"].physical_qty, 9)

	def test_a_wrong_file_is_refused(self):
		for rows, text in (
			([{"item_code": "M-22", "physical_qty": 5}] * 2, "twice"),
			([{"item_code": "M-22", "physical_qty": -5}], "negative"),
			(
				[{"item_code": "M-22", "physical_qty": 5, "physical_weight": 9}],
				"Correct one of them",
			),
		):
			with self.assertRaises(frappe.ValidationError) as caught:
				self.save(self.check([dict(row) for row in rows]))
			self.assertIn(text, str(caught.exception))

	def test_everyone_who_entered_a_figure_is_kept(self):
		old = self.check([{"item_code": "M-22", "physical_qty": 95}])
		self.save(old)
		both = f"{self.USER}\nother@example.com"
		for sent, people in ((self.USER, self.USER), (None, both)):
			row = {"item_code": "M-22", "physical_qty": 95}
			same = self.check([row], counted_by=sent)
			self.save(same, old, user="other@example.com")
			# A save without a change; then: cleared by a new fetch and the same figure entered.
			self.assertEqual(same.counted_by, people)
		new = self.check([{"item_code": "M-22", "physical_qty": 96}])
		self.save(new, old, user="other@example.com")
		self.assertEqual(new.counted_by, f"{self.USER}\nother@example.com")

	def amend(self, source, counted_by, **values):
		"""``(new check, its row)``: the form's Amend copies every field, also the no_copy ones."""
		row = {
			"item_code": "M-22",
			"physical_qty": 95,
			"physical_weight": 95,
			"counted": 1,
		}
		original = self.check(
			[row], name="DSR-0", count_source=source, counted_by=counted_by
		)
		new = self.check(
			[row],
			amended_from="DSR-0",
			count_source=source,
			counted_by="forged",
			counted_for=original.header_key(),
			**values,
		)
		with (
			patch.object(new, "get_doc_before_save", return_value=None),
			patch.object(new, "set_department"),
			patch.object(new, "validate_header"),
			patch.object(new, "check_allowed"),
			patch.object(new, "validate_chosen_count"),
			patch.object(new, "set_system_stock"),
			patch.object(new, "set_summaries"),
			patch.object(frappe, "get_doc", return_value=original),
		):
			real = new.set_physical_side
			with patch.object(
				new,
				"set_physical_side",
				side_effect=lambda old: self.save_as(new, real, old),
			):
				new.validate()
		return new, next(r for r in new.stock_comparison if r.item_code == "M-22")

	def save_as(self, new, action, old):
		with patch.object(new, "set_physical_side", action):
			self.save(new, old, user="other@example.com")

	def test_an_amended_check_remembers_who_counted(self):
		new, row = self.amend(dsr.TYPED, self.USER)
		self.assertEqual((row.physical_qty, new.counted_by), (95, self.USER))

	def test_an_amended_check_never_takes_a_count_for_typed(self):
		new, row = self.amend(dsr.PHYSICAL, self.USER)
		self.assertEqual((row.status, new.count_source), (dsr.NOT_COUNTED, None))
		self.assertIn("Choose the count here", self.messages)
		new, row = self.amend(
			dsr.PHYSICAL, self.USER, physical_stock_reconciliation="P-1"
		)
		self.assertEqual(
			(row.physical_qty, new.count_source, new.counted_by),
			(95, dsr.PHYSICAL, self.USER),
		)

	def test_cancelling_keeps_who_counted(self):
		doc = self.check([])
		people = [frappe._dict(owner="a", counted_by="b")]
		with (
			patch.object(doc, "physical_documents", return_value=["P-1"]),
			patch.object(frappe, "get_all", return_value=people),
			patch.object(dsr, "link_count") as link,
			patch.object(doc, "db_set") as db_set,
			patch.object(doc, "add_comment"),
		):
			doc.on_discard()  # what on_cancel does, which Frappe does not run for a draft
		self.assertEqual(db_set.call_args.args, ("counted_by", "a\nb"))
		link.assert_called_once_with("P-1", None)

	def test_counts_entered_for_the_new_warehouse_stay(self):
		"""Fetched for another warehouse on the form, counted, then saved."""
		row = {"item_code": "M-22", "physical_qty": 95, "counted": 1}
		old = self.check([dict(row, physical_qty=60)], warehouse=OTHER, counted_by="a")
		new = self.check([row])
		new.counted_for = new.header_key()
		self.assertEqual(self.save(new, old)["M-22"].physical_qty, 95)
		self.assertEqual(new.counted_by, self.USER, "the others counted elsewhere")
		new = self.check([row], counted_for=old.header_key())
		self.assertEqual(self.save(new, old)["M-22"].status, dsr.NOT_COUNTED)
		self.assertIn("were not saved", self.messages)

	def test_stock_that_moved_before_the_first_save_is_said(self):
		row = {"item_code": "M-22", "physical_qty": 100, "counted": 1}
		self.save(self.check([dict(row, system_qty=100)], system={"M-22": 80}))
		self.assertIn("M-22: 100.000 &rarr; 80.000 Gram", self.messages)
		self.save(self.check([dict(row, system_qty=80)], system={"M-22": 80}))
		self.assertEqual(self.messages, "")

	def test_beside_a_count_nothing_can_be_typed(self):
		old = self.check([{"item_code": "M-22", "physical_qty": 95}])
		self.save(old)
		old.count_source = dsr.PHYSICAL
		for chosen in ("P-1", None):  # chosen here, or linked from its own form
			new = self.check(
				[{"item_code": "M-22", "physical_qty": 100}],
				physical_stock_reconciliation=chosen,
			)
			rows = self.save(new, old, linked=["P-1"])
			self.assertEqual(rows["M-22"].physical_qty, 95)
			self.assertIn("were not saved", self.messages)

	def test_the_figures_of_a_count_go_with_it(self):
		old = self.check(
			[{"item_code": "M-22", "physical_qty": 95}],
			physical_stock_reconciliation="P-1",
		)
		old.stock_comparison[0].counted, old.count_source = 1, dsr.PHYSICAL
		row = {"item_code": "M-22", "physical_qty": 95, "counted": 1}
		new = self.check([row], count_source=dsr.PHYSICAL)
		rows = self.save(new, old, linked=["P-1"])
		self.assertEqual(rows["M-22"].status, dsr.NOT_COUNTED)
		self.assertIsNone(new.count_source)
		new = self.check([row], count_source=None)  # fetched afresh, then entered here
		self.assertEqual(self.save(new, old, linked=["P-1"])["M-22"].physical_qty, 95)
		self.assertEqual((new.count_source, new.counted_by), (dsr.TYPED, self.USER))

	def test_a_weight_alone_does_not_count_pieces(self):
		row = {"item_code": "P-1", "physical_weight": 7, "counted": 1}
		with patch.dict(ITEMS, {"P-1": {"stock_uom": "Nos"}}):
			with self.assertRaises(frappe.ValidationError) as caught:
				self.save(self.check([row]))
			self.assertIn("weight alone is not enough", str(caught.exception))
			rows = self.save(self.check([dict(row, physical_qty=3)]))
		self.assertEqual(
			(rows["P-1"].physical_qty, rows["P-1"].physical_weight), (3, 7)
		)

	def test_a_count_that_becomes_zero_is_said(self):
		"""A file keeps the old tick when only its figures are cleared."""
		old = self.check([{"item_code": "M-22", "physical_qty": 95}])
		self.save(old)
		zero = {"item_code": "M-22", "physical_qty": 0, "counted": 1}
		self.save(self.check([zero]), old)
		self.assertIn("counted as zero now: M-22", self.messages)

	def test_counted_but_not_chosen_is_compared_with_its_own_stock(self):
		new = self.check(
			[
				{"item_code": "M-22", "physical_qty": 100},
				{"item_code": "D-1", "physical_qty": 9},
			],
			system={"M-22": 100},
			all_items=0,
		)
		stock = [{"item_code": "M-22", "qty": 100}, {"item_code": "D-1", "qty": 10}]
		rows = self.save(new, stock=stock)
		self.assertEqual(self.loaded, ["M-22", "D-1"])
		self.assertEqual(
			(rows["D-1"].status, rows["D-1"].difference_qty), (dsr.NEGATIVE, -1)
		)
		self.assertIn("D-1", self.messages)

	def test_a_typed_count_needs_no_other_document_to_be_submitted(self):
		doc = self.check([{"item_code": "M-22", "physical_qty": 95, "counted": 1}])
		with (
			patch.object(doc, "physical_documents", return_value=[]),
			patch.object(doc, "counted_now", return_value={}),
		):
			doc.count_source = dsr.TYPED
			doc.check_ready()
			doc.count_source = dsr.PHYSICAL
			self.assertRaises(frappe.ValidationError, doc.check_ready)


class TestChosenItems(_Base):
	"""Which items a check covers. Their quantities always come from the ledger."""

	STOCK = {"M-22": 100, "M-18": 7, "D-1": 10}

	def check(self, codes, **values):
		doc = frappe.new_doc(dsr.DAILY)
		doc.update(
			{
				"name": "DSR-1",
				"company": "C",
				"department": "Dept",
				"warehouse": WAREHOUSE,
				"posting_date": "2026-12-28",
				"stock_fetched_on": "2026-12-28 10:00:00",
				**values,
			}
		)
		for code in codes:
			doc.append("items", {"item_code": code, "qty": 1, "warehouse": WAREHOUSE})
		return doc

	def run_with(self, action, came_in=()):
		stock = [
			frappe._dict(
				ITEMS[code], item_code=code, warehouse=WAREHOUSE, batch_no="B", qty=qty
			)
			for code, qty in self.STOCK.items()
		]
		with (
			patch.object(dsr, "warehouses_of", return_value=[WAREHOUSE]),
			patch.object(dsr, "get_system_stock", return_value=stock),
			patch.object(frappe, "get_all", return_value=list(came_in)),
			patch.object(dsr, "bulk_map", return_value=ITEMS),
			patch.object(frappe, "msgprint"),
		):
			return action()

	def quantities(self, doc):
		return {row.item_code: row.qty for row in doc.items}

	def test_the_file_says_which_items_never_how_much(self):
		doc = self.check(["M-22", "D-1"])
		self.run_with(lambda: doc.set_system_stock(None))
		self.assertEqual(self.quantities(doc), {"M-22": 100, "D-1": 10})
		self.assertEqual(doc.items_left_out, 1)

	def test_an_item_taken_out_of_all_items(self):
		doc = self.check(["M-22", "D-1"], all_items=1)
		self.run_with(lambda: doc.set_system_stock(None))
		self.assertEqual((doc.all_items, doc.items_left_out), (0, 1))
		self.assertNotIn("M-18", self.quantities(doc))

	def test_stock_that_came_in_after_the_fetch_was_not_taken_out(self):
		doc = self.check(["M-22", "D-1"], all_items=1)
		self.run_with(lambda: doc.set_system_stock(None), came_in=["M-18"])
		self.assertEqual((doc.all_items, doc.items_left_out), (1, 0))
		self.assertIn("M-18", self.quantities(doc))

	def fetch(self, doc, **args):
		def action():
			with (
				patch.object(doc, "check_permission"),
				patch.object(doc, "set_department"),
				patch.object(doc, "validate_header"),
				patch.object(doc, "check_allowed"),
				patch.object(doc, "_saved", return_value=None),
				patch.object(doc, "tolerances", return_value={}),
				patch.object(doc, "set_summaries"),
			):
				return doc.get_warehouse_wise_stock(**args)

		return self.run_with(action)

	def test_fetching_again_adds_only_what_is_missing(self):
		doc = self.check(["M-22"])
		found = self.fetch(doc, item_codes=["M-22", "D-1"], select_all=0)
		self.assertEqual(found, {"added": 1, "already": 1})
		self.assertEqual(self.quantities(doc), {"M-22": 100, "D-1": 10})
		self.assertEqual(self.fetch(doc), {"added": 1, "already": 2})
		self.assertEqual((doc.all_items, doc.items_left_out), (1, 0))

	def test_another_warehouse_or_date_clears_what_was_counted(self):
		"""Also on a check never saved: the old count beside the new stock could look Matched."""
		for change in ({"warehouse": OTHER}, {"posting_date": "2026-12-27"}):
			doc = self.check([])
			self.fetch(doc)
			for row in doc.stock_comparison:
				row.physical_qty = row.system_qty
			self.fetch(doc)
			self.assertEqual({r.status for r in doc.stock_comparison}, {dsr.MATCHED})
			doc.posting_date = change.get("posting_date", doc.posting_date)
			self.fetch(doc, warehouse=change.get("warehouse"))
			self.assertEqual(
				{r.status for r in doc.stock_comparison}, {dsr.NOT_COUNTED}, change
			)

	def test_department_is_asked_only_in_draft(self):
		"""A check that waits without one could be neither approved nor sent back."""
		field = frappe.get_meta(dsr.DAILY).get_field("department")
		self.assertFalse(field.reqd)
		doc = self.check(["M-22"], department=None)
		with patch.object(doc, "department_of_warehouse", return_value=None):
			self.assertRaises(frappe.ValidationError, doc.validate_header)

	def test_nothing_chosen_is_refused(self):
		with self.assertRaises(frappe.ValidationError):
			self.fetch(self.check([]), select_all=0)

	def test_the_message_says_what_was_not_checked(self):
		doc = self.check([], items_left_out=98)
		doc.append("stock_comparison", {"item_code": "M-22", "counted": 1})
		self.assertEqual(
			doc.build_message().split("\n")[0],
			"Only 1 of 99 items were chosen. The others were not checked.",
		)


class TestSeveralWarehouses(_Base):
	"""Employee warehouses under one parent are counted together."""

	def test_a_move_between_them_is_no_difference(self):
		logs = [
			frappe._dict(
				manufacturing_work_order="MWO-1",
				item_code="M-22",
				from_warehouse=KARIGAR,
				to_warehouse=OTHER,
				qty=5,
			)
		]
		self.assertEqual(mt.shop_floor_journeys(logs, {KARIGAR, OTHER}), [])
		self.assertEqual(len(mt.shop_floor_journeys(logs, {KARIGAR})), 1)

	def test_both_sides_of_a_draft_between_them(self):
		self.assertEqual(
			mt._where(
				_line(mt.DRAFT_ENTRY, -5, from_warehouse=KARIGAR, to_warehouse=OTHER),
				{WAREHOUSE, KARIGAR},
			),
			f"to {OTHER}",
		)


class TestSystemStock(unittest.TestCase):
	"""get_system_stock on ledger rows of its own, taken back after the test."""

	BATCHED, PLAIN, DISABLED = "_DSR Batched", "_DSR Plain", "_DSR Disabled"
	STORE, ELSEWHERE = "_DSR Store - T", "_DSR Elsewhere - T"

	def setUp(self):
		frappe.db.savepoint("dsr_system_stock")
		self.addCleanup(frappe.db.rollback, save_point="dsr_system_stock")
		self.entries = 0

	def insert(self, doctype, **values):
		self.entries += 1
		values = {"name": f"_DSR-{self.entries}", **values}
		frappe.db.bulk_insert(doctype, list(values), [list(values.values())])
		return values["name"]

	def ledger(self, item, at, warehouse=STORE, bundle=(), **values):
		parent = f"_DSR-SBB-{self.entries}" if bundle else None
		for batch, qty in bundle:
			self.insert(
				"Serial and Batch Entry", parent=parent, batch_no=batch, qty=qty
			)
		self.insert(
			"Stock Ledger Entry",
			item_code=item,
			warehouse=warehouse,
			posting_datetime=at,
			serial_and_batch_bundle=parent,
			**{"is_cancelled": 0, **values},
		)

	def test_the_balance_of_the_warehouse_at_the_end_of_the_day(self):
		for item, batched, disabled in (
			(self.BATCHED, 1, 0),
			(self.PLAIN, 0, 0),
			(self.DISABLED, 0, 1),
		):
			self.insert(
				"Item",
				name=item,
				item_name=item,
				item_group=METAL,
				stock_uom="Gram",
				is_stock_item=1,
				has_batch_no=batched,
				disabled=disabled,
			)
			self.insert("Bin", item_code=item, warehouse=self.STORE)
		first, day, later = (
			"2026-12-27 10:00:00",
			"2026-12-28 23:00:00",
			"2026-12-29 09:00:00",
		)
		self.ledger(self.BATCHED, first, bundle=[("B-1", 60), ("B-2", 5)])
		self.ledger(self.BATCHED, day, bundle=[("B-1", -20.5), ("B-2", -5)])
		self.ledger(self.BATCHED, day, batch_no="B-3", actual_qty=7)
		self.ledger(self.BATCHED, day, bundle=[("B-1", 900)], is_cancelled=1)
		self.ledger(self.BATCHED, later, bundle=[("B-1", 900)])
		self.ledger(self.BATCHED, day, warehouse=self.ELSEWHERE, bundle=[("B-1", 900)])
		self.ledger(self.PLAIN, first, actual_qty=12, qty_after_transaction=12)
		self.ledger(self.PLAIN, day, actual_qty=0, qty_after_transaction=9)
		self.ledger(self.PLAIN, later, actual_qty=1, qty_after_transaction=10)
		self.ledger(self.DISABLED, day, actual_qty=3, qty_after_transaction=3)
		self.insert("Bin", item_code=self.PLAIN, warehouse=self.ELSEWHERE)
		self.ledger(
			self.PLAIN, day, self.ELSEWHERE, actual_qty=4, qty_after_transaction=4
		)

		self.assertEqual(
			[
				(row.item_code, row.batch_no, row.qty)
				for row in dsr.get_system_stock([self.STORE], "2026-12-28")
			],
			[
				(self.BATCHED, "B-1", 39.5),
				(self.BATCHED, "B-3", 7),
				(self.PLAIN, None, 9),
			],
		)
		both = dsr.get_system_stock([self.STORE, self.ELSEWHERE], "2026-12-28")
		self.assertEqual(
			[(row.warehouse, row.qty) for row in both if row.item_code == self.PLAIN],
			[(self.ELSEWHERE, 4), (self.STORE, 9)],
		)


class TestDepartment(_Base):
	"""Whose department a check is of, and what that department may fetch."""

	def set_department(self, department=None, own="Own", roles=(), old=None):
		doc = frappe.new_doc(dsr.DAILY)
		doc.department = department
		with (
			patch.object(frappe, "get_roles", return_value=list(roles)),
			patch.object(
				dsr, "my_department", return_value={"department": own, "company": "C"}
			),
			patch.object(doc, "department_of_warehouse", return_value="Of Warehouse"),
		):
			doc.set_department(old)
		return doc.department

	def test_a_user_checks_only_the_department_of_the_employee_record(self):
		self.assertEqual(self.set_department(), "Own")
		self.assertEqual(self.set_department("Own"), "Own")
		self.assertRaises(frappe.ValidationError, self.set_department, "Other")
		self.assertRaises(frappe.ValidationError, self.set_department, own=None)

	def test_a_system_manager_chooses(self):
		roles = ["System Manager"]
		self.assertEqual(self.set_department("Other", roles=roles, own=None), "Other")
		self.assertEqual(self.set_department(roles=roles), "Of Warehouse")

	def test_someone_else_may_save_a_check_but_not_move_it(self):
		old = frappe._dict(department="Other")
		self.assertEqual(self.set_department("Other", old=old), "Other")
		self.assertRaises(frappe.ValidationError, self.set_department, "Third", old=old)

	def options(self, *ticked):
		fields = [f["fieldname"] for f in DEPARTMENT_CUSTOM_FIELDS]
		self.assertLessEqual(set(ticked), set(fields))
		with patch.object(
			frappe.db, "get_value", return_value=frappe._dict.fromkeys(ticked, 1)
		) as get_value:
			found = dsr.department_options("Dept")
		self.assertLessEqual(set(get_value.call_args.args[2]), set(fields))
		return found

	def test_nothing_is_allowed_until_it_is_ticked(self):
		nothing = {
			"warehouse_types": [],
			"work_order_types": [],
			"employee_warehouses": 0,
		}
		self.assertEqual(self.options(), nothing)
		self.assertEqual(dsr.department_options(None), nothing)
		for field in DEPARTMENT_CUSTOM_FIELDS:
			if field["fieldtype"] == "Check":
				self.assertEqual(field["default"], "0", field["fieldname"])
		self.assertEqual(
			self.options("custom_daily_stock_raw_material", dsr.FROM_WORK_ORDERS),
			nothing,
			"a type without its button, a button without a type",
		)

	def test_only_the_ticked_types_are_offered(self):
		found = self.options(
			dsr.FROM_WAREHOUSE,
			"custom_daily_stock_raw_material",
			"custom_daily_stock_scrap",
			dsr.FROM_WORK_ORDERS,
			"custom_daily_stock_department_work_order",
		)
		self.assertEqual(
			(found["warehouse_types"], found["work_order_types"]),
			(["Raw Material", "Scrap"], [wo.DEPARTMENT_WORK_ORDER]),
		)

	def test_the_server_refuses_what_the_form_hides(self):
		options = {
			"warehouse_types": ["Raw Material"],
			"work_order_types": [wo.DEPARTMENT_WORK_ORDER],
			"employee_warehouses": 0,
		}
		group = {"is_group": 1, "warehouse_type": None}
		for check_type, warehouse, more, allowed in (
			(wo.ITEMS, {"is_group": 0, "warehouse_type": "Raw Material"}, {}, True),
			(wo.ITEMS, {"is_group": 0, "warehouse_type": "Scrap"}, {}, False),
			(wo.ITEMS, {"is_group": 0, "warehouse_type": None}, {}, False),
			(wo.ITEMS, group, {}, False),
			(wo.ITEMS, group, {"employee_warehouses": 1}, True),
			(wo.DEPARTMENT_WORK_ORDER, None, {}, True),
			(wo.EMPLOYEE_WORK_ORDER, None, {}, False),
		):
			doc = frappe.new_doc(dsr.DAILY)
			doc.update(
				{"department": "D", "warehouse": WAREHOUSE, "check_type": check_type}
			)
			with (
				patch.object(
					dsr, "department_options", return_value={**options, **more}
				),
				patch.object(
					frappe.db, "get_value", return_value=frappe._dict(warehouse or {})
				),
			):
				if allowed:
					doc.check_allowed()
				else:
					self.assertRaises(frappe.ValidationError, doc.check_allowed)


def _job(name, weight=10, **values):
	return frappe._dict(
		{
			"manufacturing_work_order": name,
			"docstatus": 1,
			"item_code": "RI-1",
			"manufacturing_operation": f"MOP-{name}",
			"operation": "Polish",
			"operation_status": "Not Started",
			"department": "Dept",
			"department_ir_status": "Received",
			"employee": None,
			"with_whom": None,
			"system_weight": weight,
			**values,
		}
	)


class TestWorkOrders(_Base):
	"""Department Work Order / Employee Work Order: no warehouse, compared by gross weight."""

	TODAY = "2026-12-29"
	FETCHED = "2026-12-29 10:00:00"

	def check(self, *found, **values):
		doc = frappe.new_doc(dsr.DAILY)
		doc.update(
			{
				"name": "DSR-1",
				"company": "C",
				"department": "Dept",
				"check_type": wo.DEPARTMENT_WORK_ORDER,
				"posting_date": self.TODAY,
				"stock_fetched_on": self.FETCHED,
				**values,
			}
		)
		for name, weight, counted in found:
			doc.append(
				"work_orders",
				{
					"manufacturing_work_order": name,
					"physical_weight": weight,
					"counted": counted,
				},
			)
		return doc

	def save(
		self,
		doc,
		jobs,
		old=None,
		places=None,
		drafts=None,
		moves=None,
		linked=(),
		known=(),
	):
		with (
			patch.object(dsr, "nowdate", return_value=self.TODAY),
			patch.object(dsr, "now_datetime", return_value="2026-12-29 11:00:00"),
			patch.object(wo, "jobs_of", return_value=jobs) as self.read,
			patch.object(wo, "places_of", return_value=places or {}),
			patch.object(wo, "draft_irs", return_value=drafts or {}),
			patch.object(wo, "same_weight_moves", return_value=moves or {}),
			patch.object(frappe, "get_all", return_value=list(known)),
			patch.object(
				doc, "tolerances", return_value={dsr.WORK_ORDER_TOLERANCE: 0.05}
			),
			patch.object(doc, "physical_documents", return_value=list(linked)),
			patch.object(frappe, "msgprint") as msgprint,
		):
			doc.set_work_orders(old)
			doc.set_summaries()
		self.messages = " ".join(call.args[0] for call in msgprint.call_args_list)
		return {row.manufacturing_work_order: row for row in doc.work_orders}

	def test_every_case(self):
		jobs = [
			_job(name, weight)
			for name, weight in (
				("SAME", 10),
				("NEAR", 10),
				("LESS", 10),
				("MORE", 10),
				("LOST", 10),
				("TICK", 10),
				("WAX", 0),
			)
		]
		doc = self.check(
			("SAME", 10, 1),
			("NEAR", 9.95, 1),
			("LESS", 9, 1),
			("MORE", 10.051, 0),
			("LOST", 0, 0),
			("TICK", 0, 1),
			("WAX", 0, 1),
			("EXTRA", 4, 1),
		)
		rows = self.save(doc, jobs, places={"EXTRA": _job("EXTRA", 4)})
		self.assertEqual(
			{name: (row.status, row.difference_weight) for name, row in rows.items()},
			{
				"SAME": (dsr.MATCHED, 0),
				"NEAR": (dsr.WITHIN, -0.05),
				"LESS": (dsr.NEGATIVE, -1),
				"MORE": (dsr.POSITIVE, 0.051),
				"LOST": (dsr.NOT_COUNTED, 0),
				"TICK": (wo.NOT_WEIGHED, 0),
				"WAX": (dsr.MATCHED, 0),
				"EXTRA": (wo.NOT_IN_LIST, 4),
			},
		)
		self.assertEqual(
			(doc.approval_required, doc.items_not_counted, doc.shortage_weight),
			(1, 1, 1.05),
		)
		message = doc.mismatch_message
		self.assertIn("LESS: negative 1.000 g", message)
		self.assertIn("EXTRA: found, but not in ERPNext's list (4.000 g)", message)
		self.assertIn("Found but not weighed (1): TICK", message)
		self.assertIn("Not found (1): LOST", message)

	def test_which_cases_need_the_chief(self):
		for found, place, needed in (
			(("A", 10, 1), None, 0),
			(("A", 9.96, 1), None, 0),
			(("A", 0, 1), None, 0),
			(("A", 9, 1), None, 1),
			(("B", 0, 1), _job("B", 0), 1),
		):
			doc = self.check(found)
			self.save(doc, [_job("A"), _job("C")], places={"B": place} if place else {})
			self.assertEqual(doc.approval_required, needed, found)

	def test_the_list_never_comes_from_the_browser(self):
		doc = self.check(("A", 10, 1))
		doc.work_orders[0].update({"system_weight": 10, "in_list": 1})
		rows = self.save(doc, [_job("A", 12), _job("B")])
		self.assertEqual(
			(rows["A"].system_weight, rows["A"].difference_weight), (12, -2)
		)
		self.assertEqual(
			rows["B"].status, dsr.NOT_COUNTED, "a row left out of a file comes back"
		)

	def test_a_save_keeps_the_list_until_it_is_fetched_again(self):
		old = self.check()
		self.save(old, [_job("A", 10)])
		old.stock_fetched_on = self.FETCHED
		new = self.check(("A", 10, 1))
		rows = self.save(new, [_job("A", 12)], old=old)
		self.assertEqual((rows["A"].system_weight, rows["A"].status), (10, dsr.MATCHED))
		self.read.assert_not_called()
		new = self.check(("A", 10, 1), stock_fetched_on="2026-12-29 10:30:00")
		rows = self.save(new, [_job("A", 12)], old=old)
		self.assertEqual(rows["A"].system_weight, 12)

	def test_only_today(self):
		doc = self.check(("A", 10, 1), posting_date="2026-12-28")
		self.assertRaises(frappe.ValidationError, self.save, doc, [_job("A")])

	def test_a_wrong_table_is_refused(self):
		for rows in (
			[("A", 1, 1), ("A", 2, 1)],
			[("A", -1, 1)],
			[("NO SUCH", 1, 1)],
		):
			doc = self.check(*rows)
			self.assertRaises(frappe.ValidationError, self.save, doc, [_job("A")])

	def test_another_department_or_type_drops_what_was_found(self):
		for change in (
			{"department": "Other"},
			{"check_type": wo.EMPLOYEE_WORK_ORDER},
		):
			old = self.check()
			old.append(
				"work_orders",
				{"manufacturing_work_order": "A", "counted": 1, "physical_weight": 10},
			)
			new = self.check(("A", 9, 1), counted_for=old.header_key(), **change)
			rows = self.save(new, [_job("A")], old=old)
			self.assertEqual(rows["A"].status, dsr.NOT_COUNTED, change)
			self.assertIn("were not saved", self.messages)

	def test_changing_the_type_clears_the_other_side(self):
		doc = self.check(("A", 10, 1), check_type=wo.ITEMS, warehouse=WAREHOUSE)
		doc.append("items", {"item_code": "M-22", "qty": 1})
		doc.switch_to(wo.EMPLOYEE_WORK_ORDER)
		self.assertEqual(
			(doc.items, doc.warehouse, doc.stock_fetched_on), ([], None, None)
		)
		doc.warehouse = WAREHOUSE
		doc.append("work_orders", {"manufacturing_work_order": "A"})
		doc.switch_to(wo.ITEMS)
		self.assertEqual((doc.work_orders, doc.check_type), ([], wo.ITEMS))

	def test_the_key_of_an_items_check_stays_as_it_was(self):
		"""``counted_for`` of the drafts in use holds it: another text would drop their counts."""
		for check_type in (None, wo.ITEMS):
			doc = self.check(check_type=check_type, warehouse=WAREHOUSE)
			self.assertEqual(doc.header_key(), f"C | {self.TODAY} | {WAREHOUSE}")

	def test_get_work_orders_keeps_what_was_scanned(self):
		doc = self.check(("A", 9, 1))
		with (
			patch.object(doc, "check_permission"),
			patch.object(doc, "_saved", return_value=None),
			patch.object(doc, "set_department"),
			patch.object(doc, "validate_header"),
			patch.object(doc, "check_allowed") as allowed,
			patch.object(doc, "tolerances", return_value={}),
			patch.object(dsr, "nowdate", return_value=self.TODAY),
			patch.object(wo, "jobs_of", return_value=[_job("A"), _job("B")]),
			patch.object(wo, "places_of", return_value={}),
		):
			self.assertRaises(frappe.ValidationError, doc.get_work_orders, "Items")
			self.assertEqual(
				doc.get_work_orders(wo.DEPARTMENT_WORK_ORDER), {"found": 2}
			)
			allowed.assert_called_once()
			self.assertEqual(
				[row.status for row in doc.work_orders], [dsr.NEGATIVE, dsr.NOT_COUNTED]
			)
			doc.get_work_orders(wo.EMPLOYEE_WORK_ORDER)
		self.assertEqual({row.counted for row in doc.work_orders}, {0})

	# --- a Physical Stock Reconciliation made by scanning -----------------------------------------

	def test_a_scan_in_two_boxes_is_one_job(self):
		def scan(name, weight):
			return {"manufacturing_work_order": name, "gross_weight": weight}

		found = wo.scanned_work_orders(
			[
				scan("A", 10),
				scan("A", 0),
				scan("A", 10),
				scan("B", 0),
				{"item_code": "X"},
			]
		)
		self.assertEqual(
			{name: row["physical_weight"] for name, row in found.items()},
			{"A": 10, "B": 0},
		)
		with self.assertRaises(frappe.ValidationError):
			wo.scanned_work_orders([scan("A", 10), scan("A", 12)])

	def test_only_a_count_of_the_same_kind_can_be_chosen(self):
		job = {"manufacturing_work_order": "A"}
		item = {"item_code": "M-22", "warehouse": WAREHOUSE}
		for check_type, department, row, date, allowed in (
			(wo.DEPARTMENT_WORK_ORDER, "Dept", job, self.TODAY, True),
			(wo.DEPARTMENT_WORK_ORDER, "Other", job, self.TODAY, False),
			(wo.DEPARTMENT_WORK_ORDER, "Dept", item, self.TODAY, False),
			(wo.DEPARTMENT_WORK_ORDER, "Dept", job, "2026-12-28", False),
			(wo.ITEMS, "Dept", item, self.TODAY, True),
			(wo.ITEMS, "Dept", {**job, "warehouse": WAREHOUSE}, self.TODAY, False),
		):
			doc = self.check(
				check_type=check_type,
				warehouse=WAREHOUSE if check_type == wo.ITEMS else None,
				physical_stock_reconciliation="P-1",
			)
			count = frappe.get_doc(
				{
					"doctype": dsr.PHYSICAL,
					"company": "C",
					"department": department,
					"posting_date": date,
					"items": [row],
				}
			)
			with (
				patch.object(frappe, "get_doc", return_value=count),
				patch.object(count, "check_permission"),
				patch.object(dsr, "warehouses_of", return_value=[WAREHOUSE]),
			):
				if allowed:
					doc.validate_chosen_count()
				else:
					self.assertRaises(frappe.ValidationError, doc.validate_chosen_count)

	def test_what_the_count_scanned_was_found(self):
		count = frappe.get_doc(
			{
				"doctype": dsr.PHYSICAL,
				"daily_stock_reconciliation": "DSR-1",
				"items": [{"manufacturing_work_order": "A"}],
			}
		)
		daily = frappe._dict(
			company="C",
			department="Dept",
			posting_date=self.TODAY,
			check_type=wo.EMPLOYEE_WORK_ORDER,
		)
		with patch.object(frappe.db, "get_value", return_value=daily):
			count.set_daily_header()
		count.set_daily_counts()
		self.assertEqual((count.department, count.items[0].counted), ("Dept", 1))
		count.append("items", {"item_code": "M-22"})
		self.assertRaises(frappe.ValidationError, count.set_daily_counts)

	def test_changing_a_scan_is_counting(self):
		rows = [
			frappe._dict(items=[frappe._dict(manufacturing_work_order=name, qty=0)])
			for name in ("A", "B")
		]
		self.assertNotEqual(*(psr._quantities(doc) for doc in rows))
		self.assertNotEqual(*(psr._counted_rows(doc) for doc in rows))

	# --- reasons and approval ---------------------------------------------------------------------

	def reason(self, found, place, **sources):
		doc = self.check(found)
		rows = self.save(doc, [_job("A")], places={found[0]: place}, **sources)
		self.trail = doc.mismatch_trail
		return rows[found[0]].likely_reason

	def test_the_reason_says_where_the_job_is_now(self):
		wip = {
			"operation_status": "WIP",
			"department": "Setting",
			"with_whom": "Karigar 1",
		}
		self.assertEqual(
			self.reason(("B", 4, 1), _job("B", 4, **wip)),
			"Likely: ERPNext has it in Setting, WIP with Karigar 1.",
		)
		self.assertIn(
			"as cancelled", self.reason(("B", 4, 1), _job("B", 4, docstatus=2))
		)
		self.assertIn("without a current operation", self.reason(("A", 9, 1), None))
		self.assertIn(
			"Moved after the list was taken: now in Dept, In-Transit",
			self.reason(("A", 9, 1), _job("A", department_ir_status="In-Transit")),
		)
		self.assertIn("now 9.000 g", self.reason(("A", 9, 1), _job("A", 9)))
		self.assertIn("Weigh it again", self.reason(("A", 9, 1), _job("A")))
		self.assertIsNone(self.reason(("A", 10, 1), _job("A")))

	def test_a_changed_weight_is_sure_only_when_it_is_the_weight_found(self):
		for now, certainty in ((9, mt.LIKELY_LABEL), (8, mt.POSSIBLE_LABEL)):
			doc = self.check(("A", 9, 1))
			self.save(doc, [_job("A")], places={"A": _job("A", now)})
			self.assertEqual(doc.mismatch_summary[0].certainty, certainty)

	def test_a_job_nobody_found_that_moved_says_so(self):
		doc = self.check(("B", 10, 1), ("A", 0, 0))
		rows = self.save(
			doc,
			[_job("A"), _job("B")],
			places={"A": _job("A", operation_status="WIP"), "B": _job("B")},
		)
		self.assertIn("Moved after", rows["A"].likely_reason)

	def test_the_documents_behind_it_are_listed(self):
		line = {
			"source": wo.DRAFT_IR,
			"voucher_type": "Employee IR",
			"voucher_no": "IR-1",
			"explanation": "Employee IR IR-1 (Issue) is still in Draft.",
		}
		text = self.reason(("A", 9, 1), _job("A"), drafts={"A": [line]})
		self.assertEqual(text, "Possible: " + line["explanation"])
		self.assertEqual(
			[(row.work_order, row.voucher_no) for row in self.trail], [("A", "IR-1")]
		)

	def test_nothing_changes_while_it_waits(self):
		for change in (
			{"found": ("A", 10, 1)},
			{"check_type": wo.EMPLOYEE_WORK_ORDER},
			{},
		):
			old = self.check(("A", 9, 1), workflow_state=WAITING)
			new = self.check(
				change.pop("found", ("A", 9, 1)),
				**{"workflow_state": WAITING, **change},
			)
			same = new.work_orders[0].physical_weight == 9 and not change
			with patch.object(new, "get_doc_before_save", return_value=old):
				if same:
					new.validate()
				else:
					self.assertRaises(frappe.ValidationError, new.validate)

	def test_a_check_with_nothing_found_can_not_be_submitted(self):
		self.assertRaises(frappe.ValidationError, self.check().check_ready)
		self.assertRaises(frappe.ValidationError, self.check(("A", 0, 0)).check_ready)
		doc = self.check(("A", 0, 1), count_source=dsr.TYPED)
		with patch.object(doc, "physical_documents", return_value=[]):
			doc.check_ready()


class TestJobsOfADepartment(unittest.TestCase):
	"""Rows of its own, taken back at the end."""

	DEPARTMENT = "_Test Daily Jobs"

	def setUp(self):
		frappe.db.savepoint("daily_jobs")
		self.addCleanup(lambda: frappe.db.rollback(save_point="daily_jobs"))

	def job(
		self, name, status, transit="", weight=5, docstatus=1, current=True, **values
	):
		for doctype, fields in (
			(
				"Manufacturing Operation",
				{
					"name": f"_T-MOP-{name}",
					"status": status,
					"department": self.DEPARTMENT,
					"department_ir_status": transit,
					"gross_wt": weight,
					"manufacturing_work_order": f"_T-{name}",
					**values,
				},
			),
			(
				"Manufacturing Work Order",
				{
					"name": f"_T-{name}",
					"docstatus": docstatus,
					"gross_wt": 99,
					"manufacturing_operation": f"_T-MOP-{name}"
					if current
					else "_T-NEXT",
				},
			),
		):
			table = frappe.qb.DocType(doctype)
			frappe.qb.into(table).columns(*fields).insert(*fields.values()).run()

	def found(self, check_type):
		return {
			row.manufacturing_work_order: row.system_weight
			for row in wo.jobs_of(self.DEPARTMENT, check_type)
		}

	def test_the_operation_decides(self):
		self.job("WAITS", "Not Started")
		self.job("CAME", "Not Started", "Received", 6)
		self.job("NULL", "Not Started", None, 7)
		self.job("TRANSIT", "Not Started", "In-Transit")
		self.job("CANCELLED", "Not Started", docstatus=2)
		self.job("OLD", "Not Started", current=False)
		self.job("ELSEWHERE", "Not Started", department="_Other")
		self.job("WIP", "WIP", weight=8, subcontractor="_Sub")
		self.job("DONE", "Finished")
		self.assertEqual(
			self.found(wo.DEPARTMENT_WORK_ORDER),
			{"_T-WAITS": 5, "_T-CAME": 6, "_T-NULL": 7},
		)
		self.assertEqual(self.found(wo.EMPLOYEE_WORK_ORDER), {"_T-WIP": 8})
		self.assertEqual(wo.places_of(["_T-WIP"])["_T-WIP"].with_whom, "_Sub")

	def test_the_reads_for_the_reasons_run(self):
		self.assertEqual(wo.draft_irs(["_T-NONE"]), {})
		self.assertEqual(wo.same_weight_moves({"_T-NONE": 1.0}), {})
		self.assertEqual(wo.same_weight_moves({"_T-NONE": 0}), {})
		self.assertEqual(wo.places_of([]), {})


class TestToleranceOfADepartment(_Base):
	FIELD = "custom_daily_stock_metal_tolerance"

	def tolerance(self, own, company):
		doc = frappe.new_doc(dsr.DAILY)
		doc.update({"department": "Dept", "company": "C"})
		values = {"Department": own, "Company": company}
		with (
			patch.object(frappe.db, "has_column", return_value=True),
			patch.object(
				frappe.db,
				"get_value",
				side_effect=lambda dt, name, fields, as_dict: frappe._dict(
					{self.FIELD: values[dt]}
				),
			),
		):
			return doc.tolerances()

	def test_its_own_else_the_companys(self):
		for own, company, used in (
			(0.2, 0.5, 0.2),
			(0.9, 0.5, 0.9),
			(0, 0.5, 0.5),
			(None, 0.5, 0.5),
			(None, None, 0),
		):
			self.assertEqual(self.tolerance(own, company)[self.FIELD], used)
		self.assertEqual(self.tolerance(0.2, 0.5)[dsr.OTHER_TOLERANCE], 0)

	def test_the_department_has_every_tolerance_of_the_company(self):
		self.assertEqual(
			[f["fieldname"] for f in DEPARTMENT_TOLERANCE_FIELDS],
			[f["fieldname"] for f in TOLERANCE_CUSTOM_FIELDS],
		)
		self.assertEqual(
			TOLERANCE_CUSTOM_FIELDS[0]["insert_after"],
			"custom_freeze_entries",
			"the Company's fields are not changed by the Department's",
		)


class TestTransitAndWindow(_Base):
	"""When a daily check can be fetched, saved and submitted."""

	def check(self, state=dsr.DRAFT, docstatus=0, physical=95, **values):
		doc = frappe.new_doc(dsr.DAILY)
		doc.update(
			{
				"name": "DSR-1",
				"company": "C",
				"department": "Dept",
				"warehouse": WAREHOUSE,
				"posting_date": "2026-12-28",
				"workflow_state": state,
				"docstatus": docstatus,
				**values,
			}
		)
		doc.append("items", {"item_code": "M-22", "qty": 100})
		doc.append(
			"stock_comparison",
			{"item_code": "M-22", "physical_qty": physical, "counted": 1},
		)
		return doc

	def validate(self, new, old, pending=False, closed=False):
		steps = (
			"set_department",
			"validate_header",
			"check_allowed",
			"validate_chosen_count",
			"set_system_stock",
			"set_physical_side",
			"set_summaries",
		)

		def refuse(*args):
			raise frappe.ValidationError

		with ExitStack() as stack:
			for step in steps:
				stack.enter_context(patch.object(new, step))
			stack.enter_context(
				patch.object(new, "get_doc_before_save", return_value=old)
			)
			stack.enter_context(
				patch.object(
					dsr,
					"refuse_pending_transit",
					side_effect=refuse if pending else None,
				)
			)
			stack.enter_context(
				patch.object(
					dsr,
					"validate_daily_check_within_window",
					side_effect=refuse if closed else None,
				)
			)
			new.validate()

	def test_material_in_transit(self):
		pending, submitted = WAITING, dsr.SUBMITTED
		for before, after, docstatus, refused in (
			(None, dsr.DRAFT, 0, True),
			(dsr.DRAFT, dsr.DRAFT, 0, True),
			(dsr.DRAFT, pending, 0, True),
			(dsr.DRAFT, submitted, 1, True),
			(pending, submitted, 1, True),
			(pending, dsr.DRAFT, 0, False),
		):
			old = before and self.check(before)
			new = self.check(after, docstatus)
			with self.subTest(before=before, after=after):
				if refused:
					self.assertRaises(
						frappe.ValidationError, self.validate, new, old, pending=True
					)
				else:
					self.validate(new, old, pending=True)
				self.validate(self.check(after, docstatus), old)

	def test_both_sides_of_the_transfer_are_asked_about(self):
		with patch.object(dsr, "refuse_pending_transit") as refuse:
			self.check().check_no_pending_transit()
		self.assertEqual(refuse.call_args.args[0], {"Dept"})
		self.assertIn("daily stock check of", refuse.call_args.args[1])

	def test_outside_the_time_only_counting_is_refused(self):
		old = self.check()
		for new, saved, refused in (
			(self.check(), None, True),
			(self.check(physical=90), old, True),
			(self.check(stock_fetched_on="2026-12-28 11:00:00"), old, True),
			(self.check(physical_stock_reconciliation="P-1"), old, True),
			(self.check(explanation="Checked twice"), old, False),
			(self.check(WAITING), old, False),
			(self.check(dsr.SUBMITTED, 1), old, False),
			(
				self.check(dsr.SUBMITTED, 1),
				self.check(WAITING),
				False,
			),
		):
			if refused:
				self.assertRaises(
					frappe.ValidationError, self.validate, new, saved, closed=True
				)
			else:
				self.validate(new, saved, closed=True)
		recon = self.check()
		recon.flags.get_physical_recon = True
		self.assertRaises(
			frappe.ValidationError, self.validate, recon, old, closed=True
		)

	def test_fetching_asks_both(self):
		for method, args in (
			("get_warehouse_wise_stock", {"warehouse": WAREHOUSE}),
			("get_work_orders", {"check_type": wo.DEPARTMENT_WORK_ORDER}),
		):
			for guard in (
				"refuse_pending_transit",
				"validate_daily_check_within_window",
			):
				doc = self.check()
				with (
					patch.object(doc, "check_permission"),
					patch.object(doc, "_saved", return_value=None),
					patch.object(doc, "set_department"),
					patch.object(doc, "validate_header"),
					patch.object(doc, "check_allowed"),
					patch.object(dsr, "refuse_pending_transit"),
					patch.object(dsr, "validate_daily_check_within_window"),
					patch.object(dsr, guard, side_effect=frappe.ValidationError),
					patch.object(doc, "load_system_stock") as load,
					patch.object(doc, "load_jobs") as jobs,
				):
					self.assertRaises(
						frappe.ValidationError, getattr(doc, method), **args
					)
				load.assert_not_called()
				jobs.assert_not_called()


class TestDepartmentOfACount(_Base):
	"""PhysicalStockReconciliation: the user's own department, and only its daily checks."""

	def count(self, department=None, daily=None, docstatus=0):
		return frappe.get_doc(
			{
				"doctype": dsr.PHYSICAL,
				"name": "P-1",
				"department": department,
				"daily_stock_reconciliation": daily,
				"docstatus": docstatus,
			}
		)

	def department(self, department=None, own="Own", roles=(), saved=None, **values):
		doc = self.count(department, **values)
		with (
			patch.object(doc, "is_new", return_value=saved is None),
			patch.object(frappe, "session", frappe._dict(user="store@example.com")),
			patch.object(frappe, "get_roles", return_value=list(roles)),
			patch.object(dsr, "my_department", return_value={"department": own}),
			patch.object(frappe.db, "get_value", return_value=saved),
		):
			doc.set_department()
		return doc.department

	def test_a_user_counts_only_for_the_own_department(self):
		self.assertEqual(self.department(), "Own")
		self.assertEqual(self.department("Own"), "Own")
		self.assertRaises(frappe.ValidationError, self.department, "Other")
		self.assertRaises(frappe.ValidationError, self.department, own=None)
		self.assertRaises(frappe.ValidationError, self.department, "Own", own=None)

	def test_who_may_have_another(self):
		self.assertEqual(self.department("Other", roles=["System Manager"]), "Other")
		self.assertEqual(self.department("Other", saved="Other"), "Other")
		self.assertRaises(
			frappe.ValidationError, self.department, "Third", saved="Other"
		)
		self.assertEqual(
			self.department("Other", docstatus=1), "Other", "submitted with its parent"
		)

	def header(self, department, of="Final Polish"):
		doc = self.count(department, daily="DSR-1")
		daily = frappe._dict(
			company="C", warehouse=WAREHOUSE, department=of, posting_date="2026-12-29"
		)
		with (
			patch.object(frappe.db, "get_value", return_value=daily),
			patch.object(mt, "warehouses_of", return_value=[WAREHOUSE]),
		):
			doc.set_daily_header()
		return doc

	def test_a_daily_check_of_another_department_is_refused(self):
		self.assertEqual(self.header("Final Polish").set_warehouse, WAREHOUSE)
		self.assertEqual(self.header(None).department, "Final Polish")
		with self.assertRaises(frappe.ValidationError) as caught:
			self.header("Waxing")
		self.assertIn("Final Polish", str(caught.exception))

	def test_choosing_a_daily_check_adds_no_items(self):
		doc = self.count("Final Polish", daily="DSR-1")
		doc.append("items", {"item_code": "M-22", "qty": 5})
		daily = frappe.new_doc(dsr.DAILY)
		daily.append("items", {"item_code": "M-18"})
		with (
			patch.object(frappe, "get_doc", return_value=daily),
			patch.object(daily, "check_permission"),
			patch.object(doc, "set_daily_header"),
		):
			doc.fetch_daily_stock_header()
		self.assertEqual([row.item_code for row in doc.items], ["M-22"])


class TestChangeHistory(_Base):
	"""Frappe sends the history to everybody who may open the check: the reasons stay out of it."""

	def check(self, name, reason, **values):
		doc = frappe.new_doc(dsr.DAILY)
		doc.update({"name": name, "mismatch_message": reason, **values})
		doc.append("stock_comparison", {"item_code": "M-22", "likely_reason": reason})
		doc.append("mismatch_trail", {"item_code": "M-22", "source": reason})
		return doc

	def test_no_reasons_in_it(self):
		saved, cancelled = self.check("D-1", "Old"), self.check("D-0", "Cancelled")
		for before, compared in ((saved, saved), (None, cancelled)):
			doc = self.check("D-1", "New", amended_from="D-0")
			doc._doc_before_save = before
			seen = []

			def base(doc, seen=seen):
				for each in (doc, doc._doc_before_save):
					seen.append(
						(
							each.name,
							each.mismatch_message,
							each.stock_comparison[0].likely_reason,
							len(each.mismatch_trail),
						)
					)

			with (
				patch.object(Document, "save_version", autospec=True, side_effect=base),
				patch.object(doc, "amended_original", return_value=cancelled),
			):
				doc.save_version()
			self.assertEqual(
				seen, [("D-1", None, None, 0), (compared.name, None, None, 0)]
			)
			self.assertIs(doc._doc_before_save, before)
			for each, reason in ((doc, "New"), (compared, compared.mismatch_message)):
				self.assertIn(reason, ("New", "Old", "Cancelled"))
				self.assertEqual(each.stock_comparison[0].likely_reason, reason)
				self.assertEqual(len(each.mismatch_trail), 1)


class TestWhoSeesWhat(_Base):
	USER = "store@example.com"

	def as_user(self, function, *args, roles=(MAKER,), own="Dept", saved=None):
		with (
			patch.object(wr, "get_workflow_name", return_value="W"),
			patch.object(frappe, "get_cached_doc", return_value=_workflow()),
			patch.object(frappe, "get_roles", return_value=list(roles)),
			patch.object(visibility, "department_of", return_value=own),
			patch.object(frappe.db, "get_value", return_value=saved),
		):
			return function(*args)

	def test_the_list(self):
		for doctype in (dsr.DAILY, dsr.PHYSICAL):
			own = self.as_user(visibility.query_conditions, self.USER, doctype)
			self.assertIn(f"`tab{doctype}`.department = 'Dept'", own)
			none = self.as_user(
				visibility.query_conditions, self.USER, doctype, own=None
			)
			self.assertNotIn("department = 'Dept'", none)
			self.assertIn(f"owner = '{self.USER}'", none, "never empty: that is all")
			for role in (ADMIN, HEAD):
				self.assertEqual(
					self.as_user(
						visibility.query_conditions, self.USER, doctype, roles=[role]
					),
					"",
				)

	def test_one_document(self):
		doc = frappe.new_doc(dsr.DAILY)
		doc.update({"name": "DSR-1", "department": "Dept"})

		def sees(department, owner="x", **who):
			saved = department is not False and frappe._dict(
				department=department, owner=owner
			)
			return self.as_user(
				visibility.has_permission, doc, "read", self.USER, saved=saved, **who
			)

		self.assertTrue(sees("Dept"))
		self.assertFalse(sees("Other"), "the saved department, not the one sent")
		self.assertFalse(sees("Other", own=None))
		self.assertFalse(sees(None))
		self.assertTrue(sees(None, owner=self.USER))
		self.assertTrue(sees(False), "not saved yet")
		self.assertTrue(sees("Other", roles=[HEAD]))

	def test_both_documents_are_wired(self):
		from jewellery_erpnext import hooks

		for doctype in (dsr.DAILY, dsr.PHYSICAL):
			for hook, function in (
				(hooks.permission_query_conditions, visibility.query_conditions),
				(hooks.has_permission, visibility.has_permission),
			):
				self.assertIs(frappe.get_attr(hook[doctype]), function)

	def test_the_reasons_need_a_permission_level(self):
		daily = frappe.get_meta(dsr.DAILY)
		hidden = [
			*(
				daily.get_field(field)
				for field in (
					"mismatch_section",
					"mismatch_view",
					"mismatch_summary",
					"mismatch_message",
					"mismatch_trail",
				)
			),
			*(
				frappe.get_meta(table).get_field("likely_reason")
				for table in ("Daily Stock Comparison", "Daily Stock Work Order")
			),
		]
		# Also inside the two tables: a report reads their fields without the table field.
		for table in ("Daily Stock Mismatch Summary", "Daily Stock Mismatch Trail"):
			hidden += [
				df
				for df in frappe.get_meta(table).fields
				if df.fieldtype not in frappe.model.no_value_fields
			]
		self.assertEqual({df.permlevel for df in hidden}, {1})
		self.assertEqual(
			{
				row["role"]
				for row in frappe.get_file_json(
					frappe.get_app_path(
						"jewellery_erpnext",
						"jewellery_erpnext",
						"doctype",
						"daily_stock_reconciliation",
						"daily_stock_reconciliation.json",
					)
				)["permissions"]
				if row.get("permlevel") == 1
			},
			{ADMIN},
			"the approvers get it from the Workflow",
		)


class TestRolesComeFromTheWorkflow(unittest.TestCase):
	"""``workflow_roles``: the rights are kept in a dict here, as (doctype, role, level) -> rights."""

	def sync(self, workflow, before=None, rights=None):
		rights = {} if rights is None else rights

		def set_rights(doctype, role, level=0, give=(), take=()):
			had = rights.get((doctype, role, level), set())
			now = set() if "read" in take else (had | set(give)) - set(take)
			rights[(doctype, role, level)] = now
			return now != had

		with (
			patch.object(wr, "set_rights", side_effect=set_rights),
			patch.object(frappe, "msgprint"),
		):
			wr.sync_rights(workflow, before)
		return {key: value for key, value in rights.items() if value}

	def test_who_approves(self):
		def approvers(workflow, state=None, name="W"):
			with (
				patch.object(wr, "get_workflow_name", return_value=name),
				patch.object(frappe, "get_cached_doc", return_value=workflow),
			):
				return wr.approver_roles(state)

		self.assertEqual(approvers(_workflow()), {HEAD})
		self.assertEqual(approvers(_workflow(), WAITING), {HEAD})
		self.assertEqual(approvers(_workflow(), "Draft"), set())
		self.assertEqual(approvers(_workflow(), name=""), set(), "switched off")
		self.assertEqual(
			approvers(_workflow_for_all()), set(), "everybody has this role"
		)
		sends_back = _workflow(
			steps=(
				(WAITING, "Approve", "Submitted", HEAD),
				(WAITING, "Send Back", "Draft", MAKER),
			)
		)
		self.assertEqual(approvers(sends_back), {HEAD}, "sending back is not approving")

	def test_each_role_gets_what_its_steps_need(self):
		rights = self.sync(_workflow())
		self.assertEqual(
			rights[(dsr.DAILY, MAKER, 0)],
			{*wr.OPEN, "write", "create", "amend", "submit", "cancel"},
		)
		self.assertEqual(rights[(dsr.DAILY, HEAD, 0)], {*wr.OPEN, "write", "submit"})
		self.assertEqual(rights[(dsr.DAILY, HEAD, 1)], {"read"}, "the reasons")
		self.assertNotIn((dsr.DAILY, MAKER, 1), rights)
		self.assertEqual(
			rights[(dsr.PHYSICAL, MAKER, 0)], {"read", "write", "create", "amend"}
		)
		self.assertEqual(rights[(dsr.PHYSICAL, HEAD, 0)], {"read"})
		self.assertEqual(
			self.sync(_workflow_for_all()), {}, "automatic roles get nothing"
		)

	def test_a_role_that_only_cancels_gets_what_frappe_asks_for(self):
		only = _workflow(
			steps=(
				("Draft", "Submit", "Submitted", MAKER),
				("Submitted", "Cancel", "Cancelled", HEAD),
			)
		)
		self.assertEqual(
			self.sync(only)[(dsr.DAILY, HEAD, 0)],
			{*wr.OPEN, "write", "submit", "cancel"},
		)

	def test_a_step_taken_away_takes_its_rights(self):
		viewer = {(dsr.DAILY, "Viewer", 0): {"read"}}
		rights = {key: set(value) for key, value in viewer.items()}
		self.sync(_workflow(), rights=rights)
		rights[(dsr.DAILY, MAKER, 0)].add("share")  # given by hand
		other = "Manufacturing Head - T"
		now = _workflow(
			steps=(
				("Draft", "Submit", "Submitted", MAKER),
				("Draft", "Send For Approval", WAITING, MAKER),
				(WAITING, "Approve", "Submitted", other),
				("Submitted", "Cancel", "Cancelled", ADMIN),
			)
		)
		after = self.sync(now, before=_workflow(), rights=rights)
		for level in (0, 1):
			self.assertNotIn((dsr.DAILY, HEAD, level), after)
			self.assertIn((dsr.DAILY, other, level), after)
		self.assertNotIn("cancel", after[(dsr.DAILY, MAKER, 0)])
		self.assertIn("share", after[(dsr.DAILY, MAKER, 0)])
		self.assertEqual(after[(dsr.DAILY, "Viewer", 0)], {"read"})
		self.assertEqual(
			after[(dsr.PHYSICAL, HEAD, 0)], {"read"}, "a Stock Reconciliation uses it"
		)

	def test_the_administrator_keeps_every_right(self):
		started = _workflow(
			steps=[
				(state, action, to, role)
				for state, action, to, role, *_ in create_daily_stock_reconciliation_workflow.TRANSITIONS
			],
			states=[
				row[:3] for row in create_daily_stock_reconciliation_workflow.STATES
			],
		)
		rights = {}
		self.sync(started, rights=rights)
		had = {key: set(value) for key, value in rights.items()}
		self.assertEqual({role for _doctype, role, _level in had}, {ADMIN})
		after = self.sync(_workflow(), before=started, rights=rights)
		for key, value in had.items():
			self.assertEqual(after[key], value)

	def test_only_the_workflow_of_this_document(self):
		for values, runs in (
			({}, 1),
			({"is_active": 0}, 0),
			({"document_type": "Stock Reconciliation"}, 0),
		):
			workflow = _workflow(**values)
			with (
				patch.object(wr, "sync_rights") as sync,
				patch.object(workflow, "get_doc_before_save", return_value="old"),
			):
				wr.on_workflow_update(workflow)
			self.assertEqual(sync.call_count, runs, values)
			if runs:
				sync.assert_called_once_with(workflow, "old")

	def test_it_is_wired(self):
		from jewellery_erpnext import hooks

		self.assertIs(
			frappe.get_attr(hooks.doc_events["Workflow"]["on_update"]),
			wr.on_workflow_update,
		)

	def row(self, custom=None, standard=None, **kwargs):
		"""``set_rights`` on a site whose rows are ``custom`` (None: only the DocType's, ``standard``)."""
		tables = {"Custom DocPerm": custom, "DocPerm": standard}
		saved = []

		def copy(_doctype):
			if tables["Custom DocPerm"] is None:
				tables["Custom DocPerm"] = standard

		def get_value(table, _key, fields=None, as_dict=False):
			found = tables[table]
			return (frappe._dict(found) if as_dict else found and "ROW") or None

		doc = frappe.new_doc("Custom DocPerm")

		def get_doc(*_args):
			doc.update(tables["Custom DocPerm"])
			return doc

		with (
			patch.object(
				frappe.db, "exists", side_effect=lambda *a: custom is not None
			),
			patch.object(frappe.db, "get_value", side_effect=get_value),
			patch.object(frappe, "get_doc", side_effect=get_doc),
			patch.object(frappe, "new_doc", return_value=doc),
			patch.object(wr, "setup_custom_perms", side_effect=copy) as setup,
			patch.object(frappe, "delete_doc") as delete,
			patch.object(frappe, "clear_cache"),
			patch.object(
				Document,
				"save",
				autospec=True,
				side_effect=lambda doc, **kw: saved.append(doc),
			),
		):
			changed = wr.set_rights(dsr.DAILY, MAKER, **kwargs)
		return changed, setup.called, delete.called, saved[0] if saved else None

	def test_one_row_of_role_permissions(self):
		# Enough already: the DocType's own permissions are not copied.
		self.assertEqual(
			self.row(standard={"read": 1, "write": 1}, give={"read"}),
			(False, False, False, None),
		)
		changed, copied, _deleted, row = self.row(
			custom={}, give={"read", "write"}, level=0
		)
		self.assertTrue(changed and copied)
		self.assertEqual(
			(row.role, row.parent, row.read, row.write), (MAKER, dsr.DAILY, 1, 1)
		)
		for right in ("submit", "cancel", "export", "delete", "share"):
			self.assertFalse(row.get(right), right)
		row = self.row(custom={"read": 1, "submit": 1, "share": 1}, take={"submit"})[3]
		self.assertEqual((row.read, row.submit, row.share), (1, 0, 1))
		self.assertTrue(self.row(custom={"read": 1}, take={"read"})[2], "row deleted")

	def test_the_patch_replaces_only_the_two_old_roles(self):
		new = use_workflow_roles_in_daily_stock
		workflow = _workflow(
			states=(
				("Draft", "0", new.STORE),
				(WAITING, "0", new.CHIEF),
				("Submitted", "1", MAKER),
				("Cancelled", "2", MAKER),
			),
			steps=(
				("Draft", "Submit", "Submitted", new.STORE),
				("Draft", "Send For Approval", WAITING, MAKER),
				(WAITING, "Approve", "Submitted", new.CHIEF),
			),
		)
		self.assertTrue(new.replace_old_roles(workflow))
		self.assertEqual(
			[row.allow_edit for row in workflow.states], [ADMIN, ADMIN, MAKER, MAKER]
		)
		self.assertEqual(
			[row.allowed for row in workflow.transitions], [ADMIN, MAKER, ADMIN]
		)
		self.assertFalse(new.replace_old_roles(workflow), "nothing left to replace")

	def test_no_role_is_named_in_the_code(self):
		"""Only System Manager, who sets the Workflow up."""
		import inspect

		for module in (dsr, wo, mt, psr, wr, visibility):
			source = inspect.getsource(module)
			for role in ("Chief of Production", "Stock Manager"):
				self.assertNotIn(role, source, module.__name__)
		for row in (
			*create_daily_stock_reconciliation_workflow.STATES,
			*create_daily_stock_reconciliation_workflow.TRANSITIONS,
		):
			self.assertIn(ADMIN, row)


class TestSummaryTable(_Base):
	def test_above_tolerance_first_then_the_biggest(self):
		def row(code, difference, status, **values):
			return frappe._dict(
				item_code=code, difference_qty=difference, status=status, **values
			)

		rows = dsr.summary_rows(
			[
				row("A", 0, dsr.MATCHED),
				row("B", 0.4, dsr.WITHIN),
				row("C", -2, dsr.NEGATIVE, likely_reason="Moved"),
				row("D", 5, dsr.POSITIVE),
				row("E", 0, dsr.NOT_COUNTED),
			]
		)
		self.assertEqual([r["subject"] for r in rows], ["D", "C", "B"])
		self.assertEqual((rows[1]["difference"], rows[1]["explanation"]), (-2, "Moved"))

	def test_work_orders(self):
		def row(name, difference, status, reason=None):
			return frappe._dict(
				item_code="RI-1",
				manufacturing_work_order=name,
				difference_weight=difference,
				status=status,
				likely_reason=reason,
			)

		rows = dsr.summary_rows(
			[
				row("W-1", 0, dsr.NOT_COUNTED),
				row("W-2", 0, dsr.NOT_COUNTED, "Moved after the list was taken"),
				row("W-3", 0, wo.NOT_IN_LIST),
				row("W-4", -1, dsr.NEGATIVE),
			]
		)
		self.assertEqual([r["subject"] for r in rows], ["W-4", "W-3", "W-2"])
		self.assertEqual(rows[0]["stock_uom"], "Gram")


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
		for field in ("manufacturing_work_order", "manufacturing_operation"):
			self.assertEqual(
				frappe.get_meta("Daily Stock Work Order").get_field(field).fieldtype,
				"Data",
			)

	def test_the_tables_have_pages(self):
		"""Frappe draws the page buttons for a table longer than one page."""
		for table in (
			"items",
			"stock_comparison",
			"purity_difference",
			"mismatch_trail",
			"mismatch_summary",
			"work_orders",
		):
			doctype = frappe.get_meta(dsr.DAILY).get_field(table).options
			self.assertEqual(frappe.get_meta(doctype).grid_page_length, 50, doctype)

	def test_it_is_a_plain_document(self):
		from erpnext.controllers.stock_controller import StockController

		self.assertFalse(issubclass(dsr.DailyStockReconciliation, StockController))
