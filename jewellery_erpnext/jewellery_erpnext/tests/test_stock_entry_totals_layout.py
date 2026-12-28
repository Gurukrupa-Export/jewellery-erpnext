# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""Stock Entry header totals: four on the left, four on the right, in their own section.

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
	"custom_total_diamond_weight",
	"custom_total_finding_weight",
	"custom_total_gemstone_weight",
]
RIGHT = [
	"custom_total_diamond_pcs",
	"custom_total_gemstone_pcs",
	"custom_total_source_qty",
	"custom_total_target_qty",
]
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
		before[at:at] = [mod.BLOCK_ANCHOR, *LEFT, *RIGHT[:2]]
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

	def test_new_totals_show_on_repack_only(self):
		fields = {d["fieldname"]: d for d in mod._fields()}
		for fieldname in RIGHT[2:]:
			self.assertEqual(fields[fieldname]["depends_on"], 'eval:doc.purpose=="Repack"')
