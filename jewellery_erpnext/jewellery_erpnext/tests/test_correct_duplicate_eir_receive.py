# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""The duplicate-Receive correction script: orphan next operations and per-item checks.

Shaped on EMP-IR-Labh-2026-81755, a stale draft Receive submitted on 8 Dec after 81756 had
received the same two operations. Its submit minted MOP-2612-REL7KZ and MOP-2612-2C5ILH,
both "Not Started" with no work order pointing at them, and it booked metal AND screw loss
(0.037 g M + 0.013 g F-...-SW on MOP-2612-WUX3KG). Pure; for CI.
"""

import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import frappe

from jewellery_erpnext.patches import correct_duplicate_employee_ir_receive as fix

_FIX = "jewellery_erpnext.patches.correct_duplicate_employee_ir_receive"
_LOCK = "jewellery_erpnext.jewellery_erpnext.lock_order"
_MOP_LOG = "jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log"

DUP = "EMP-IR-Labh-2026-81755"
ROWS = [
	SimpleNamespace(manufacturing_operation="MOP-2612-WUX3KG"),
	SimpleNamespace(manufacturing_operation="MOP-2612-AJAB4S"),
]
NEXT = {
	"MOP-2612-WUX3KG": frappe._dict(
		name="MOP-2612-REL7KZ",
		status="Not Started",
		manufacturing_work_order="MWO-KGJPL-EA00925-005-192-91.75-Y-01",
	),
	"MOP-2612-AJAB4S": frappe._dict(
		name="MOP-2612-2C5ILH",
		status="Not Started",
		manufacturing_work_order="MWO-KGJPL-EA00948-004-7-91.75-Y-01",
	),
}
POINTERS = {
	"MWO-KGJPL-EA00925-005-192-91.75-Y-01": "MOP-2612-Y0FXBQ",
	"MWO-KGJPL-EA00948-004-7-91.75-Y-01": "MOP-2612-WN8KW2",
}


def _get_value(next_ops=NEXT, pointers=POINTERS, made_from=None):
	made_from = made_from or {}

	def get_value(doctype, filters, fieldname=None, as_dict=False, **kwargs):
		if doctype == "Manufacturing Operation" and "employee_ir" in filters:
			assert filters["employee_ir"] == DUP
			return next_ops.get(filters["previous_mop"])
		if doctype == "Manufacturing Operation" and "previous_mop" in filters:
			return made_from.get(filters["previous_mop"])
		if doctype == "Manufacturing Work Order":
			return pointers.get(filters)
		raise AssertionError(f"unexpected get_value {doctype} {filters}")

	return get_value


class TestPlanOrphans(unittest.TestCase):
	def _plan(self, **kw):
		dup = SimpleNamespace(name=DUP, employee_ir_operations=ROWS)
		with patch.object(frappe.db, "get_value", side_effect=_get_value(**kw)):
			return fix._plan_orphans(dup)

	def test_both_minted_operations_are_orphans(self):
		self.assertEqual(self._plan(), ["MOP-2612-REL7KZ", "MOP-2612-2C5ILH"])

	def test_refuses_when_a_minted_operation_is_not_found(self):
		# F2 of the review: a silent skip would leave the orphan and pass the final check.
		with self.assertRaisesRegex(fix.Refused, "no next operation minted by"):
			self._plan(next_ops={})

	def test_refuses_an_operation_work_went_on_from(self):
		# EMP-IR-Labh-2026-75366: the duplicate's next operation was used and Finished.
		used = dict(NEXT)
		used["MOP-2612-WUX3KG"] = frappe._dict(
			NEXT["MOP-2612-WUX3KG"], status="Finished"
		)
		with self.assertRaisesRegex(fix.Refused, "REL7KZ .* is Finished"):
			self._plan(next_ops=used)

	def test_refuses_when_the_work_order_points_at_it(self):
		pointers = dict(POINTERS)
		pointers["MWO-KGJPL-EA00925-005-192-91.75-Y-01"] = "MOP-2612-REL7KZ"
		with self.assertRaisesRegex(fix.Refused, "still points at MOP-2612-REL7KZ"):
			self._plan(pointers=pointers)

	def test_refuses_when_another_operation_was_made_from_it(self):
		with self.assertRaisesRegex(fix.Refused, "MOP-X was made from MOP-2612-2C5ILH"):
			self._plan(made_from={"MOP-2612-2C5ILH": "MOP-X"})


class TestDeleteOrphans(unittest.TestCase):
	CARRIED = frappe._dict(
		name="log-post",
		voucher_type="Manufacturing Operation",
		voucher_no="MOP-2612-WUX3KG",
		qty_change=0,
		pcs_change=0,
	)

	def _delete(self, logs):
		plan = frappe._dict(orphans=["MOP-2612-REL7KZ"], loss_ses=["MAT-STE-109319"])
		with ExitStack() as stack:
			stack.enter_context(
				patch.object(frappe.db, "get_value", return_value="MOP-2612-WUX3KG")
			)
			stack.enter_context(patch.object(frappe, "get_all", return_value=logs))
			set_value = stack.enter_context(patch.object(frappe.db, "set_value"))
			clear = stack.enter_context(patch(f"{_LOCK}.update_by_primary_key"))
			delete = stack.enter_context(patch.object(frappe, "delete_doc"))
			fix._delete_orphans(plan)
		return set_value, clear, delete

	def test_deletes_after_clearing_cancelled_department_rows(self):
		set_value, clear, delete = self._delete([])
		set_value.assert_not_called()
		clear.assert_any_call(
			"Department IR Operation",
			{"docstatus": 2, "manufacturing_operation": "MOP-2612-REL7KZ"},
			"manufacturing_operation",
			None,
		)
		self.assertIn(
			("Stock Entry", "manufacturing_operation"),
			{(c.args[0], c.args[2]) for c in clear.call_args_list},
		)
		delete.assert_called_once_with(
			"Manufacturing Operation", "MOP-2612-REL7KZ", ignore_permissions=1
		)

	def test_carried_balance_rows_are_cancelled_then_deleted(self):
		# MOP-2612-REL7KZ / 2C5ILH carry the post from their previous operation, unchanged.
		set_value, clear, delete = self._delete([self.CARRIED])
		set_value.assert_called_once_with("MOP Log", "log-post", "is_cancelled", 1)
		delete.assert_called_once()

	def test_refuses_while_other_live_mop_log_rows_remain(self):
		moved = frappe._dict(self.CARRIED, name="log-move", qty_change=-0.01)
		elsewhere = frappe._dict(self.CARRIED, name="log-other", voucher_no="MOP-X")
		for logs in ([moved], [elsewhere], [self.CARRIED, moved]):
			with self.subTest(logs=[x.name for x in logs]):
				with self.assertRaisesRegex(fix.Refused, "still has 1 live MOP Log"):
					self._delete(logs)


class TestPerItemCheck(unittest.TestCase):
	"""The metal-only check failed a correct fix once the duplicate also charged a finding."""

	M, SW = "M-G-22KT-91.75-Y", "F-G-22KT-91.75-Y-SW-PSS-7.00 MM"

	def _check(self, in_serial, in_bom, serial_gross=4.04, new_diamonds=None):
		piece = frappe._dict(
			pmo="PMO-KGJPL-EA00925-005-0192",
			fg_mop="MOP-2612-5HV9W1",
			new_bom="BOM-NEW",
			old_bom="BOM-EA00925-005-550",
			repack="MAT-STE-R",
			reseeded=[],
			serial=frappe._dict(name="KLHGX62F6244"),
			add=[
				frappe._dict(item_code=self.M, qty=0.037),
				frappe._dict(item_code=self.SW, qty=0.013),
			],
			loss_batches=[],
		)
		serial = frappe._dict(
			status="Active",
			warehouse="Tagging FG - KGJPL",
			custom_stamping_no="2F10541",
			custom_bom_no="BOM-NEW",
			custom_gross_wt=serial_gross,
		)
		before = {
			piece.pmo: frappe._dict(
				serial=frappe._dict(
					serial, custom_bom_no=piece.old_bom, custom_gross_wt=3.9898
				),
				serial_value=1.0,
				wip={},
				loss={},
				mop_gross=4.04,
			)
		}
		after = {
			piece.pmo: frappe._dict(
				serial=serial, serial_value=2.0, wip={}, loss={}, mop_gross=4.04
			)
		}
		balance = [
			{"item_code": self.M, "qty_after_transaction_batch_based": 2.38},
			{"item_code": self.SW, "qty_after_transaction_batch_based": 0.954},
			{"item_code": "F-POST", "qty_after_transaction_batch_based": 0.604},
		]
		bom = frappe._dict(
			metal_weight=2.38, gross_weight=4.04, tag_no="KLHGX62F6244", is_active=1
		)
		plan = frappe._dict(pieces=[piece], orphans=[])
		real_get_value = frappe.db.get_value
		diamonds = {"D-NT-RO-6B-+4.5-5": 0.169, "D-NT-RO-6B-+6.5-7": 0.34}

		def bom_rows(bom, items):
			if items is not None:
				return in_bom
			if bom == piece.old_bom:
				return {**diamonds, self.M: 2.343, self.SW: 0.941}
			return {**(new_diamonds or diamonds), **in_bom}

		def get_value(doctype, *args, **kwargs):
			# Only the BOM read is faked: flt(x, precision) reads System Settings through
			# get_value and turns any error into 0.
			if doctype == "BOM":
				return bom
			return real_get_value(doctype, *args, **kwargs)

		with ExitStack() as stack:
			for p in (
				patch(f"{_MOP_LOG}.get_current_mop_balance_rows", return_value=balance),
				patch.object(frappe.db, "get_value", side_effect=get_value),
				patch.object(frappe.db, "exists", return_value=False),
				patch(f"{_FIX}._in_serial_by_item", return_value=in_serial),
				patch(f"{_FIX}._bom_qty_by_item", side_effect=bom_rows),
				patch("builtins.print"),
			):
				stack.enter_context(p)
			return fix._check(plan, before, after)

	def test_metal_and_screw_both_restored_passes(self):
		both = {self.M: 2.38, self.SW: 0.954}
		self.assertTrue(self._check(both, both))

	def test_screw_left_short_fails(self):
		# The 8 Dec duplicate's screw: 0.941 in the serial against 0.954 on the operation.
		self.assertFalse(
			self._check({self.M: 2.38, self.SW: 0.941}, {self.M: 2.38, self.SW: 0.954})
		)

	def test_serial_gross_left_stale_fails(self):
		# KLHGX62F6244: the serial form kept 3.99 after its BOM was repointed.
		both = {self.M: 2.38, self.SW: 0.954}
		self.assertFalse(self._check(both, both, serial_gross=3.9898))

	def test_diamond_row_changed_fails(self):
		both = {self.M: 2.38, self.SW: 0.954}
		changed = {"D-NT-RO-6B-+4.5-5": 0.17, "D-NT-RO-6B-+6.5-7": 0.34}
		self.assertFalse(self._check(both, both, new_diamonds=changed))

	def test_new_bom_short_fails(self):
		self.assertFalse(
			self._check({self.M: 2.38, self.SW: 0.954}, {self.M: 2.343, self.SW: 0.954})
		)


class TestConsoleEntry(unittest.TestCase):
	"""``run`` is how a System Manager starts the script from System Console on Frappe Cloud."""

	def _run(self, **kw):
		def fake_execute(**kwargs):
			print("Duplicate X: plan")
			self.called = kwargs
			return True

		with ExitStack() as stack:
			only = stack.enter_context(patch.object(frappe, "only_for"))
			stack.enter_context(patch(f"{_FIX}.execute", side_effect=fake_execute))
			result = fix.run(**kw)
		only.assert_called_once_with("System Manager")
		return result

	def test_dry_run_by_default_and_returns_the_report(self):
		result = self._run(duplicate=DUP, original="EMP-IR-Labh-2026-81756")
		self.assertEqual(
			self.called,
			{"duplicate": DUP, "original": "EMP-IR-Labh-2026-81756", "dry_run": True},
		)
		self.assertEqual(result, "Duplicate X: plan\nRESULT: OK")

	def test_string_zero_applies(self):
		self._run(duplicate=DUP, original="EMP-IR-Labh-2026-81756", dry_run="0")
		self.assertIs(self.called["dry_run"], False)

	def test_execute_refuses_without_a_pair(self):
		# No default pair any more: the old defaults named the 17 Nov case (F1).
		with ExitStack() as stack:
			stack.enter_context(patch.object(frappe.db, "rollback"))
			stack.enter_context(patch("builtins.print"))
			plan = stack.enter_context(patch(f"{_FIX}._plan"))
			self.assertFalse(fix.execute())
		plan.assert_not_called()

	def test_both_receives_are_required(self):
		with self.assertRaises(frappe.ValidationError):
			self._run(duplicate=DUP, original="")

	def test_refused_for_other_roles(self):
		with patch.object(frappe, "only_for", side_effect=frappe.PermissionError):
			with self.assertRaises(frappe.PermissionError):
				fix.run(duplicate=DUP, original="EMP-IR-Labh-2026-81756")


class TestClearCancelledLossLinks(unittest.TestCase):
	"""MAT-STE-109319's header names the orphan MOP-2612-2C5ILH; only that cancelled entry is cleared."""

	def test_clears_only_the_duplicate_cancelled_entries(self):
		calls = []
		fix._clear_cancelled_loss_links(
			["MAT-STE-109319"],
			"MOP-2612-2C5ILH",
			lambda dt, filters, field, value: calls.append((dt, filters, field, value)),
		)
		self.assertTrue(calls)
		for dt, filters, field, value in calls:
			self.assertIn(dt, ("Stock Entry", "Stock Entry Detail"))
			self.assertEqual(filters["docstatus"], 2)
			self.assertEqual(filters[field], "MOP-2612-2C5ILH")
			key = "name" if dt == "Stock Entry" else "parent"
			self.assertEqual(filters[key], ["in", ["MAT-STE-109319"]])
			self.assertIsNone(value)
		self.assertIn(
			("Stock Entry", "manufacturing_operation"), {(c[0], c[2]) for c in calls}
		)
