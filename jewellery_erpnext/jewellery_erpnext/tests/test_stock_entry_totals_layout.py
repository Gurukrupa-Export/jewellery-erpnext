# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""Stock Entry header totals in their own section: the seven material totals on the left, the
ten source and target ones on the right, and each hidden while it is 0.

The order is resolved by frappe's own ``Meta.sort_fields`` over the shipped Stock Entry
fields, on a site with a saved form order (Customize Form) and on one without. No DB.
"""

import json
import os
from types import MethodType, SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import erpnext
import frappe
from frappe.model.meta import Meta

from jewellery_erpnext.patches import add_stock_entry_source_target_qty_fields as mod
from jewellery_erpnext.patches import field_order_utils

LEFT = [
	"custom_total_metal_weight",
	"custom_total_alloy_weight",
	"custom_total_diamond_weight",
	"custom_total_finding_weight",
	"custom_total_gemstone_weight",
	"custom_total_diamond_pcs",
	"custom_total_gemstone_pcs",
]
LABELS = {
	"custom_total_alloy_weight": "Total Alloy Weight",
	"custom_total_source_metal_qty": "Total Source Metal Qty",
	"custom_total_target_metal_qty": "Total Target Metal Qty",
	"custom_total_source_alloy_qty": "Total Source Alloy Qty",
	"custom_total_target_alloy_qty": "Total Target Alloy Qty",
	"custom_total_source_diamond_qty": "Total Source Diamond Qty",
	"custom_total_target_diamond_qty": "Total Target Diamond Qty",
	"custom_total_source_finding_qty": "Total Source Finding Qty",
	"custom_total_target_finding_qty": "Total Target Finding Qty",
	"custom_total_source_gemstone_qty": "Total Source Gemstone Qty",
	"custom_total_target_gemstone_qty": "Total Target Gemstone Qty",
}
RIGHT = [name for name in LABELS if name not in LEFT]
LAYOUT = dict(mod.LAYOUT_FIELDS)


def _standard_fields():
	path = os.path.join(
		os.path.dirname(erpnext.__file__), "stock/doctype/stock_entry/stock_entry.json"
	)
	with open(path) as f:
		doctype = json.load(f)
	by_name = {d["fieldname"]: d for d in doctype["fields"]}
	return [frappe._dict(by_name[name]) for name in doctype["field_order"]]


def _custom_fields():
	"""Custom fields as the patch leaves them, listed worst case: breaks last."""

	def custom(fieldname, fieldtype, insert_after):
		return frappe._dict(
			fieldname=fieldname,
			fieldtype=fieldtype,
			insert_after=insert_after,
			is_custom_field=1,
		)

	block = [
		custom(name, LAYOUT.get(name, "Float"), previous)
		for previous, name in zip([mod.BLOCK_ANCHOR, *mod.BLOCK], mod.BLOCK)
	]
	block.sort(key=lambda d: d.fieldname in LAYOUT)
	return [custom(mod.BLOCK_ANCHOR, "Table", "items"), *block]


def _resolve(saved_order=None):
	fields = _standard_fields() + _custom_fields()
	meta = SimpleNamespace(
		fields=fields,
		_fields={d.fieldname: d for d in fields},
		field_order=json.dumps(saved_order) if saved_order else [],
	)
	meta._update_fields_based_on_order = MethodType(
		Meta._update_fields_based_on_order, meta
	)
	Meta.sort_fields(meta)
	return [d.fieldname for d in meta.fields]


class TestStockEntryTotalsLayout(TestCase):
	def _saved_order(self):
		"""The order of a customized site, after the patch's own rewrite."""
		before = [d.fieldname for d in _standard_fields()]
		at = before.index("items") + 1
		before[at:at] = [mod.BLOCK_ANCHOR, *LEFT]
		setter = frappe._dict(name="ps", value=json.dumps(before))
		with patch.object(field_order_utils, "frappe") as fake:
			fake.db.get_value.return_value = setter
			self.assertTrue(field_order_utils.rewrite_field_order(mod.DOCTYPE, mod.BLOCK))
			return json.loads(fake.db.set_value.call_args.args[3])

	def assertLayout(self, order):
		start = order.index(mod.SECTION)
		middle = order.index(mod.COLUMN_BREAK)
		end = order.index(mod.END_SECTION)
		self.assertEqual(order[start + 1 : middle], LEFT)
		self.assertEqual(order[middle + 1 : end], RIGHT)
		# Items keeps the full width of its own section; the button stays out of the block.
		self.assertEqual(order[start - 2 : start], ["items", mod.BLOCK_ANCHOR])
		self.assertEqual(order[end + 1], "get_stock_and_rate")

	def test_site_with_a_saved_form_order(self):
		self.assertLayout(_resolve(self._saved_order()))

	def test_site_without_a_saved_form_order(self):
		self.assertLayout(_resolve())

	def test_labels(self):
		labels = {d["fieldname"]: d["label"] for d in mod._fields() if d.get("label")}
		self.assertEqual(labels, LABELS)

	def _arrange(self, existing=None):
		"""Run arrange_totals with no DB; returns the fake frappe it wrote to."""
		with (
			patch.object(mod, "frappe") as fake,
			patch.object(mod, "rewrite_field_order"),
			patch.object(mod, "rewrite_insert_after_chain"),
		):
			fake.db.exists.return_value = existing
			mod.arrange_totals()
		return fake

	def test_a_total_shows_only_above_zero(self):
		setters = [c.args[0] for c in self._arrange().make_property_setter.call_args_list]
		shown_when = {
			d["fieldname"]: d["value"] for d in setters if d["property"] == "depends_on"
		}
		expected = {name: f"eval:doc.{name}>0" for name in LEFT}
		for name in RIGHT:
			expected[name] = f'eval:doc.purpose=="Repack" && doc.{name}>0'
		self.assertEqual(shown_when, expected)

	def test_positions_the_weight_fixture_would_reset_are_pinned(self):
		"""gke_customization's fixture puts metal after the MOP items and diamond after metal on
		every migrate; only a Property Setter keeps the section start and alloy between."""
		setters = [c.args[0] for c in self._arrange().make_property_setter.call_args_list]
		self.assertEqual(
			{d["fieldname"]: d["value"] for d in setters if d["property"] == "insert_after"},
			{
				"custom_total_metal_weight": mod.SECTION,
				"custom_total_diamond_weight": "custom_total_alloy_weight",
			},
		)

	def test_second_run_updates_the_same_setters(self):
		fake = self._arrange(existing="ps")
		fake.make_property_setter.assert_not_called()
		self.assertEqual(fake.db.set_value.call_count, len(LEFT + RIGHT) + 2)
