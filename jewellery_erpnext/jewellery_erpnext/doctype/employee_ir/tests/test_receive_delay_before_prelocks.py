"""
DB-free tests: an Employee Receive the receive-delay rule refuses takes no counter pre-locks.
Run with: bench --site <site> run-tests --module jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.tests.test_receive_delay_before_prelocks
"""
import unittest
from unittest.mock import MagicMock, patch

import frappe

from jewellery_erpnext.jewellery_erpnext.doc_events import (
	current_operation_guard as guard,
)
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir import employee_ir
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events import (
	validation_utils,
)

MESSAGE = "This Employee IR Receive entry cannot be submitted at this stage. Please try again later."
EIR = "jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.employee_ir"


class _Refused(Exception):
	pass


def _receive(docstatus=1, kind="Receive", **flags):
	doc = MagicMock()
	doc.type = kind
	doc.docstatus = docstatus
	doc.flags = frappe._dict(flags)
	return doc


def _fake_throw(message, *args, **kwargs):
	raise _Refused(message)


class TestPrelockReceiveSubmit(unittest.TestCase):
	def _run(self, doc, *, refuses, submitting=True, enforcing=True):
		calls = []
		with (
			patch.object(guard, "enforcing", return_value=enforcing),
			patch(
				f"{EIR}.receive_delay_refuses",
				side_effect=lambda d: calls.append("delay check") or refuses,
			),
			patch(
				f"{EIR}.take_receive_prelocks",
				side_effect=lambda d: calls.append("pre-locks"),
			),
			patch(
				f"{EIR}._validate_received_gross_wt",
				side_effect=lambda d: calls.append("C-06 row check"),
			),
		):
			employee_ir.prelock_receive_submit(doc, submitting=submitting)
		return calls

	def test_refused_receive_takes_no_prelocks(self):
		doc = _receive()
		# C-06 (take_receive_prelocks' first step) still runs, in the same place.
		self.assertEqual(
			self._run(doc, refuses=True), ["delay check", "C-06 row check"]
		)
		self.assertIs(doc.flags[guard.RECEIVE_PRELOCKS_FLAG], False)
		self.assertIs(doc.flags[employee_ir.RECEIVE_DELAY_REFUSED_FLAG], True)

	def test_refused_receive_missing_gross_wt_gets_the_c06_message_first(self):
		doc = _receive()
		with (
			patch.object(guard, "enforcing", return_value=True),
			patch(f"{EIR}.receive_delay_refuses", return_value=True),
			patch(f"{EIR}.take_receive_prelocks") as prelocks,
			patch(
				f"{EIR}._validate_received_gross_wt",
				side_effect=_Refused("Row 1: Received Gross Wt Missing"),
			),
		):
			with self.assertRaises(_Refused) as ctx:
				employee_ir.prelock_receive_submit(doc)
		self.assertEqual(str(ctx.exception), "Row 1: Received Gross Wt Missing")
		prelocks.assert_not_called()

	def test_passing_receive_takes_its_prelocks_after_the_check(self):
		doc = _receive(
			**{employee_ir.RECEIVE_DELAY_REFUSED_FLAG: True}
		)  # previous attempt
		self.assertEqual(self._run(doc, refuses=False), ["delay check", "pre-locks"])
		self.assertIs(doc.flags[employee_ir.RECEIVE_DELAY_REFUSED_FLAG], False)

	def test_ignore_validate_skips_the_check_and_takes_the_prelocks(self):
		# before_submit (and the rule) does not run under ignore_validate.
		doc = _receive(ignore_validate=True)
		self.assertEqual(self._run(doc, refuses=True), ["pre-locks"])
		self.assertIs(doc.flags[employee_ir.RECEIVE_DELAY_REFUSED_FLAG], False)

	def test_no_check_where_no_prelocks_were_taken_before(self):
		for label, doc, kwargs in (
			("issue", _receive(kind="Issue"), {}),
			("draft save", _receive(docstatus=0), {}),
			("cancel / update after submit", _receive(), {"submitting": False}),
			("warn mode", _receive(), {"enforcing": False}),
		):
			with self.subTest(label):
				doc.flags[employee_ir.RECEIVE_DELAY_REFUSED_FLAG] = True
				self.assertEqual(self._run(doc, refuses=True, **kwargs), [])
				self.assertIs(doc.flags[employee_ir.RECEIVE_DELAY_REFUSED_FLAG], False)
				self.assertIs(doc.flags[guard.RECEIVE_PRELOCKS_FLAG], False)


class TestBeforeSubmitRefusal(unittest.TestCase):
	def _before_submit(self, doc, *, wait):
		doc.set_parent_manufacturing_order_count = MagicMock()
		with (
			patch.object(
				validation_utils, "receive_delay_wait_minutes", return_value=wait
			),
			patch.object(validation_utils.frappe, "throw", side_effect=_fake_throw),
			patch.object(validation_utils, "_", side_effect=lambda s: s),
		):
			employee_ir.EmployeeIR.before_submit(doc)

	def test_rule_refuses_with_its_message(self):
		with self.assertRaises(_Refused) as ctx:
			self._before_submit(_receive(), wait=3)
		self.assertEqual(str(ctx.exception), MESSAGE)

	def test_passes_when_not_refused_early(self):
		self._before_submit(_receive(), wait=0)

	def test_refused_early_still_refuses_with_the_same_message(self):
		# Refused before its pre-locks: a check that passes only now (the 5-minute boundary)
		# must not let the submit go on without them.
		doc = _receive(**{employee_ir.RECEIVE_DELAY_REFUSED_FLAG: True})
		with self.assertRaises(_Refused) as ctx:
			self._before_submit(doc, wait=0)
		self.assertEqual(str(ctx.exception), MESSAGE)


class TestReceiveDelayRefuses(unittest.TestCase):
	def setUp(self):
		self._log = patch.object(frappe.local, "message_log", ["earlier"], create=True)
		self._log.start()
		self.addCleanup(self._log.stop)

	def test_answers_from_the_rule(self):
		for wait, expected in ((0, False), (1, True), (7, True)):
			with (
				self.subTest(wait=wait),
				patch.object(
					validation_utils, "receive_delay_wait_minutes", return_value=wait
				),
			):
				self.assertIs(
					validation_utils.receive_delay_refuses(MagicMock()), expected
				)

	def test_error_answers_false_and_leaves_no_message(self):
		def ambiguous(doc):
			frappe.local.message_log.append("Ambiguous Employee Issue")
			raise frappe.ValidationError("Ambiguous Employee Issue")

		with patch.object(
			validation_utils, "receive_delay_wait_minutes", side_effect=ambiguous
		):
			self.assertIs(validation_utils.receive_delay_refuses(MagicMock()), False)
		self.assertEqual(frappe.local.message_log, ["earlier"])

	def test_validate_still_throws_the_same_message(self):
		with (
			patch.object(
				validation_utils, "receive_delay_wait_minutes", return_value=2
			),
			patch.object(validation_utils.frappe, "throw", side_effect=_fake_throw),
			patch.object(validation_utils, "_", side_effect=lambda s: s),
		):
			with self.assertRaises(_Refused) as ctx:
				validation_utils.validate_employee_ir_receive_delay(MagicMock())
		self.assertEqual(str(ctx.exception), MESSAGE)


if __name__ == "__main__":
	unittest.main()
