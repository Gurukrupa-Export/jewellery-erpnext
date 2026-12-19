# Copyright (c) 2026, Nirali and contributors
# For license information, please see license.txt

"""The MSL Tracking section must not swallow Warehouse's Default In-Transit Warehouse.

The section is hidden unless the warehouse is an employee Raw Material one, and a hidden
section hides its fields, so wherever Frappe places it decides whether the in-transit
field can be set from the form. Layouts are built by the real ``Meta.sort_fields``.
"""

import json
import os
from unittest.mock import patch

import frappe
from frappe.model.meta import Meta
from frappe.tests import UnitTestCase

from jewellery_erpnext.patches import add_warehouse_msl_tracking_field as msl_patch
from jewellery_erpnext.patches import (
	move_warehouse_msl_tracking_below_transit as move_patch,
)

IN_TRANSIT = "default_in_transit_warehouse"
MSL_SECTION = "custom_msl_tracking_section"
MSL_TABLE = "custom_msl_tracking"

# A Warehouse form rearranged with Customize Form (a ``field_order`` Property Setter),
# as on gepl-prod: Transit holds Warehouse Type | Default In-Transit Warehouse.
CUSTOMIZED_FIELD_ORDER = [
	"warehouse_detail", "disabled", "warehouse_name", "column_break_3", "department",
	"custom_abbr", "custom_manufacturing_operation", "subcontractor", "is_group",
	"parent_warehouse", "is_rejected_warehouse", "column_break_4", "account", "company",
	"employee", "custom_operation", "address_and_contact", "address_html",
	"column_break_10", "contact_html", "warehouse_contact_info", "email_id", "phone_no",
	"mobile_no", "column_break0", "address_line_1", "address_line_2", "city", "state",
	"pin", "transit_section", "warehouse_type", "column_break_qajx", IN_TRANSIT,
	"tree_details", "lft", "rgt", "old_parent", "section_break_29", "custom_branch",
	"cost_center",
]  # fmt: skip


class _Meta:
	sort_fields = Meta.sort_fields
	_update_fields_based_on_order = Meta._update_fields_based_on_order

	def __init__(self, fields, field_order=None):
		self.fields = fields
		self._fields = {df.fieldname: df for df in fields}
		if field_order:
			self.field_order = json.dumps(field_order)


def _msl_custom_fields():
	"""The Custom Field rows the patch writes, captured instead of inserted."""
	with (
		patch.object(msl_patch, "create_custom_fields") as create,
		patch.object(msl_patch.frappe, "logger"),
	):
		msl_patch.execute()
	return [
		frappe._dict(df, is_custom_field=1)
		for df in create.call_args.args[0]["Warehouse"]
	]


def _standard_fields():
	path = os.path.join(
		frappe.get_app_path("erpnext"),
		"stock",
		"doctype",
		"warehouse",
		"warehouse.json",
	)
	with open(path) as f:
		return [frappe._dict(df) for df in json.load(f)["fields"]]


def _layout(custom_fields, field_order=None):
	meta = _Meta(_standard_fields() + custom_fields, field_order)
	meta.sort_fields()
	return [df.fieldname for df in meta.fields], meta._fields


def _section_of(fieldname, order, fields):
	section = None
	for name in order:
		if fields[name].fieldtype == "Section Break":
			section = name
		if name == fieldname:
			return section


class TestWarehouseMSLTrackingLayout(UnitTestCase):
	LAYOUTS = {"standard": None, "customized": CUSTOMIZED_FIELD_ORDER}

	def test_in_transit_field_keeps_its_own_section(self):
		"""Same section as on a form without the MSL fields at all."""
		custom_fields = _msl_custom_fields()
		for label, field_order in self.LAYOUTS.items():
			with self.subTest(layout=label):
				order, fields = _layout(custom_fields, field_order)
				bare_order, bare_fields = _layout([], field_order)
				self.assertEqual(
					_section_of(IN_TRANSIT, order, fields),
					_section_of(IN_TRANSIT, bare_order, bare_fields),
				)

	def test_msl_section_opens_right_after_the_in_transit_field(self):
		custom_fields = _msl_custom_fields()
		for label, field_order in self.LAYOUTS.items():
			with self.subTest(layout=label):
				order, _fields = _layout(custom_fields, field_order)
				at = order.index(IN_TRANSIT)
				self.assertEqual(order[at + 1 : at + 3], [MSL_SECTION, MSL_TABLE])

	def test_customized_layout_keeps_the_field_under_transit(self):
		order, fields = _layout(_msl_custom_fields(), CUSTOMIZED_FIELD_ORDER)
		self.assertEqual(_section_of(IN_TRANSIT, order, fields), "transit_section")

	def test_the_old_insert_after_did_hide_the_field(self):
		"""Guards the test itself: insert_after=warehouse_type reproduces the bug.

		Only on a customized form: in ERPNext's own order a Section Break
		(column_break_3) already separates the two fields.
		"""
		custom_fields = _msl_custom_fields()
		custom_fields[0].insert_after = "warehouse_type"
		order, fields = _layout(custom_fields, CUSTOMIZED_FIELD_ORDER)
		self.assertEqual(_section_of(IN_TRANSIT, order, fields), MSL_SECTION)

	def test_fixture_declares_the_same_position_as_the_patch(self):
		path = os.path.join(
			os.path.dirname(os.path.dirname(__file__)),
			"custom_fields",
			"warehouse.json",
		)
		with open(path) as f:
			fixture = {df["fieldname"]: df for df in json.load(f)["Warehouse"]}
		self.assertEqual(
			fixture[MSL_SECTION]["insert_after"], msl_patch.MSL_SECTION_INSERT_AFTER
		)


# GK live's saved field_order (Customize Form, 2026-12-18): the section is listed, so
# Frappe uses this order and ignores the section's insert_after.
LIVE_FIELD_ORDER = list(CUSTOMIZED_FIELD_ORDER)
LIVE_FIELD_ORDER.insert(LIVE_FIELD_ORDER.index(IN_TRANSIT), MSL_SECTION)


class TestMoveWarehouseMSLTrackingPatch(UnitTestCase):
	def test_reapplies_the_fixed_definition_and_clears_the_cache(self):
		with (
			patch.object(move_patch, "ensure_warehouse_msl_tracking_field") as ensure,
			patch.object(move_patch, "move_msl_fields_in_field_order") as move,
			patch.object(move_patch.frappe, "clear_cache") as clear_cache,
		):
			move_patch.execute()
		ensure.assert_called_once_with()
		move.assert_called_once_with()
		clear_cache.assert_called_once_with(doctype="Warehouse")

	def test_saved_field_order_overrides_the_fixed_insert_after(self):
		"""Guards the test itself: on GK live's order the fixed insert_after alone still hides it."""
		order, fields = _layout(_msl_custom_fields(), LIVE_FIELD_ORDER)
		self.assertEqual(_section_of(IN_TRANSIT, order, fields), MSL_SECTION)

	def test_moved_field_order_gives_the_field_back_to_transit(self):
		fixed = move_patch.msl_after_in_transit(LIVE_FIELD_ORDER)
		order, fields = _layout(_msl_custom_fields(), fixed)
		self.assertEqual(_section_of(IN_TRANSIT, order, fields), "transit_section")
		at = fixed.index(IN_TRANSIT)
		self.assertEqual(fixed[at + 1], MSL_SECTION)
		self.assertEqual(sorted(fixed), sorted(LIVE_FIELD_ORDER))

	def test_both_msl_fields_follow_the_in_transit_field_in_their_order(self):
		saved = [MSL_TABLE, "warehouse_type", MSL_SECTION, IN_TRANSIT, "tree_details"]
		self.assertEqual(
			move_patch.msl_after_in_transit(saved),
			["warehouse_type", IN_TRANSIT, MSL_SECTION, MSL_TABLE, "tree_details"],
		)

	def test_nothing_to_change(self):
		in_place = ["warehouse_type", IN_TRANSIT, MSL_SECTION, MSL_TABLE, "tree_details"]
		for label, saved in {
			"already in place": in_place,
			"no MSL field listed": CUSTOMIZED_FIELD_ORDER,
			"no in-transit field listed": ["warehouse_type", MSL_SECTION],
			"empty": [],
		}.items():
			with self.subTest(label):
				self.assertIsNone(move_patch.msl_after_in_transit(saved))

	def test_updates_only_the_saved_field_order(self):
		ps = frappe._dict(name="Warehouse-main-field_order", value=json.dumps(LIVE_FIELD_ORDER))
		with (
			patch.object(move_patch.frappe.db, "get_value", return_value=ps),
			patch.object(move_patch.frappe.db, "set_value") as set_value,
		):
			move_patch.move_msl_fields_in_field_order()
		set_value.assert_called_once_with(
			"Property Setter",
			ps.name,
			"value",
			json.dumps(move_patch.msl_after_in_transit(LIVE_FIELD_ORDER)),
		)

	def test_no_saved_field_order_is_left_alone(self):
		with (
			patch.object(move_patch.frappe.db, "get_value", return_value=None),
			patch.object(move_patch.frappe.db, "set_value") as set_value,
		):
			move_patch.move_msl_fields_in_field_order()
		set_value.assert_not_called()
