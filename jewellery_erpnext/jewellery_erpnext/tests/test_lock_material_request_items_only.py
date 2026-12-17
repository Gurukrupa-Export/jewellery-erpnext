# Copyright (c) 2026, Nirali and contributors
# For license information, please see license.txt

"""The Material Request lock covers only the Items table past Draft, not the whole form."""

from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase

from jewellery_erpnext.patches import (
	lock_material_request_fields_read_only_after_draft as field_lock,
)
from jewellery_erpnext.patches import lock_material_request_items_only as patch_module


def _workflow(*states):
	doc = MagicMock()
	doc.states = [frappe._dict(state=state, allow_edit=role) for state, role in states]
	return doc


class TestUnlockWorkflowStates(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def _run(self, doc, exists=True):
		def fake_exists(doctype, *args, **kwargs):
			if doctype == "Workflow":
				return exists
			raise AssertionError(f"unexpected frappe.db.exists({doctype!r})")

		def fake_get_doc(doctype, *args, **kwargs):
			if doctype == "Workflow":
				return doc
			raise AssertionError(f"unexpected frappe.get_doc({doctype!r})")

		with (
			patch.object(patch_module.frappe.db, "exists", side_effect=fake_exists),
			patch.object(
				patch_module.frappe, "get_doc", side_effect=fake_get_doc
			) as get_doc,
		):
			return patch_module._unlock_workflow_states(), get_doc

	def test_locked_states_reopen_to_all(self):
		doc = _workflow(
			("Draft", "All"),
			("Material Reserved", "System Manager"),
			("Material Transferred", "System Manager"),
			("Material Transferred to Department", "System Manager"),
		)
		unlocked, _get_doc = self._run(doc)

		self.assertEqual(
			unlocked,
			[
				"Material Reserved",
				"Material Transferred",
				"Material Transferred to Department",
			],
		)
		self.assertEqual({row.allow_edit for row in doc.states}, {"All"})
		doc.save.assert_called_once_with(ignore_permissions=True)

	def test_hold_and_closed_stay_locked(self):
		doc = _workflow(("Hold", "System Manager"), ("Closed", "System Manager"))
		unlocked, _get_doc = self._run(doc)

		self.assertEqual(unlocked, [])
		self.assertEqual({row.allow_edit for row in doc.states}, {"System Manager"})
		doc.save.assert_not_called()

	def test_a_state_given_another_role_is_left_alone(self):
		doc = _workflow(("Material Transferred", "Stock Manager"))
		unlocked, _get_doc = self._run(doc)

		self.assertEqual(unlocked, [])
		self.assertEqual(doc.states[0].allow_edit, "Stock Manager")
		doc.save.assert_not_called()

	def test_already_open_saves_nothing(self):
		doc = _workflow(("Draft", "All"), ("Material Transferred", "All"))
		unlocked, _get_doc = self._run(doc)

		self.assertEqual(unlocked, [])
		doc.save.assert_not_called()

	def test_a_site_without_the_workflow_is_skipped(self):
		doc = _workflow(("Material Transferred", "System Manager"))
		unlocked, get_doc = self._run(doc, exists=False)

		self.assertEqual(unlocked, [])
		get_doc.assert_not_called()
		doc.save.assert_not_called()


class TestItemsTableLock(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def _execute(self, existing):
		"""Run the patch with Property Setters held in ``existing`` ({fieldname: value})."""
		names = {}

		def fake_exists(doctype, filters=None, *args, **kwargs):
			if doctype == "Property Setter":
				fieldname = filters["field_name"]
				if fieldname in existing:
					names[f"ps-{fieldname}"] = fieldname
					return f"ps-{fieldname}"
				return None
			raise AssertionError(f"unexpected frappe.db.exists({doctype!r})")

		def fake_get_value(doctype, name, fieldname, *args, **kwargs):
			if doctype == "Property Setter" and fieldname == "value":
				return existing[names[name]]
			raise AssertionError(f"unexpected frappe.db.get_value({doctype!r})")

		with (
			patch.object(patch_module, "_unlock_workflow_states", return_value=[]),
			patch.object(field_lock.frappe.db, "exists", side_effect=fake_exists),
			patch.object(field_lock.frappe.db, "get_value", side_effect=fake_get_value),
			patch.object(field_lock.frappe.db, "set_value") as set_value,
			patch.object(field_lock.frappe, "make_property_setter") as make_setter,
			patch.object(patch_module.frappe, "clear_cache"),
			patch.object(patch_module.frappe.db, "commit"),
		):
			patch_module.execute()
		return make_setter, set_value

	def test_items_and_scan_barcode_get_the_read_only_expression(self):
		make_setter, set_value = self._execute(existing={})

		created = {
			call.args[0]["fieldname"]: call.args[0]
			for call in make_setter.call_args_list
		}
		self.assertEqual(set(created), {"items", "scan_barcode"})
		for args in created.values():
			self.assertEqual(args["doctype"], "Material Request")
			self.assertEqual(args["property"], "read_only_depends_on")
			self.assertEqual(args["value"], field_lock.MR_EXPRESSION)
		set_value.assert_not_called()

	def test_a_rerun_writes_nothing(self):
		make_setter, set_value = self._execute(
			existing={
				"items": field_lock.MR_EXPRESSION,
				"scan_barcode": field_lock.MR_EXPRESSION,
			}
		)

		make_setter.assert_not_called()
		set_value.assert_not_called()

	def test_a_different_expression_is_corrected(self):
		make_setter, set_value = self._execute(
			existing={"items": "eval:0", "scan_barcode": field_lock.MR_EXPRESSION}
		)

		make_setter.assert_not_called()
		set_value.assert_called_once_with(
			"Property Setter", "ps-items", "value", field_lock.MR_EXPRESSION
		)
