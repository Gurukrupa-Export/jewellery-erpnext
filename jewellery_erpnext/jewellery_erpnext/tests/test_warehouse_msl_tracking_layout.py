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


class TestMoveWarehouseMSLTrackingPatch(UnitTestCase):
	def test_reapplies_the_fixed_definition_and_clears_the_cache(self):
		with (
			patch.object(move_patch, "ensure_warehouse_msl_tracking_field") as ensure,
			patch.object(move_patch.frappe, "clear_cache") as clear_cache,
		):
			move_patch.execute()
		ensure.assert_called_once_with()
		clear_cache.assert_called_once_with(doctype="Warehouse")
