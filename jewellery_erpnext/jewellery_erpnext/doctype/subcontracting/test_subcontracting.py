# Copyright (c) 2024, Nirali and Contributors
# See license.txt

"""Tests for Subcontracting: validate, the submit hook, and its whitelisted methods.

Pure-logic per the suite convention: ``setUpClass`` is neutralized, documents are
``SimpleNamespace`` fakes running the real controller methods, and every DB read is
patched -- no document is created. Stubs answer only the call they own and pass every
other call to the real function unchanged (Frappe reads DocType meta and translations
through the same functions).
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.exceptions import ValidationError
from frappe.tests import IntegrationTestCase

from jewellery_erpnext.jewellery_erpnext.doctype.subcontracting import (
	subcontracting as sub,
)

_PASS = object()
_real_get_value = frappe.get_value
_real_get_cached_value = frappe.get_cached_value


def _real_db(method):
	def run(*args, **kwargs):
		return getattr(type(frappe.local.db), method)(frappe.local.db, *args, **kwargs)

	return run


def _forwarding(real, answer):
	def fake(*args, **kwargs):
		out = answer(*args, **kwargs)
		return real(*args, **kwargs) if out is _PASS else out

	return fake


class _Doc(SimpleNamespace):
	"""Fake Subcontracting running the REAL controller methods."""

	validate = sub.Subcontracting.validate
	on_submit = sub.Subcontracting.on_submit
	set_PMO = sub.Subcontracting.set_PMO
	set_purity_wise_allowed_qty = sub.Subcontracting.set_purity_wise_allowed_qty
	custom_get_item_details = sub.Subcontracting.custom_get_item_details


def _doc(**fields):
	values = {
		"company": "GK",
		"manufacturer": "Shubh",
		"work_order": "MWO-0001",
		"manufacturing_order": None,
		"date": None,
		"finish_item": None,
		"source_table": [],
		"target_table": [],
		"sum_source_table": 10.0,
	}
	values.update(fields)
	doc = _Doc(**values)
	doc.db_set = MagicMock(side_effect=lambda f, v: setattr(doc, f, v))
	return doc


class _Base(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def _start(self, patcher):
		mock = patcher.start()
		self.addCleanup(patcher.stop)
		return mock


class TestValidate(_Base):
	def test_work_order_sets_parent_manufacturing_order_and_date(self):
		self._start(
			patch.object(
				frappe,
				"get_value",
				side_effect=_forwarding(
					_real_get_value,
					lambda *a, **k: "PMO-0001"
					if a[:3]
					== ("Manufacturing Work Order", "MWO-0001", "manufacturing_order")
					else _PASS,
				),
			)
		)
		self._start(patch.object(frappe.utils, "today", return_value="2026-12-01"))
		doc = _doc()
		doc.validate()
		self.assertEqual(
			(doc.manufacturing_order, doc.date), ("PMO-0001", "2026-12-01")
		)

	def test_no_work_order_leaves_fields_alone(self):
		get_value = self._start(patch.object(frappe, "get_value"))
		doc = _doc(work_order=None, manufacturing_order="KEEP", date="2026-01-01")
		doc.validate()
		self.assertEqual((doc.manufacturing_order, doc.date), ("KEEP", "2026-01-01"))
		get_value.assert_not_called()


class TestOnSubmit(_Base):
	def setUp(self):
		super().setUp()
		self.repack = self._start(patch.object(sub, "create_repack_entry"))
		self.db_get_value = self._start(
			patch(
				"frappe.db.get_value",
				side_effect=_forwarding(
					_real_db("get_value"),
					lambda *a, **k: "SERVICE-ITEM"
					if a[:1] == ("Manufacturing Setting",)
					else _PASS,
				),
			)
		)

	def test_blank_finish_item_comes_from_the_manufacturers_setting(self):
		doc = _doc()
		doc.on_submit()
		self.db_get_value.assert_any_call(
			"Manufacturing Setting", {"manufacturer": "Shubh"}, "service_item"
		)
		doc.db_set.assert_called_once_with("finish_item", "SERVICE-ITEM")
		self.repack.assert_called_once_with(doc)

	def test_set_finish_item_is_kept(self):
		doc = _doc(finish_item="MY-ITEM")
		doc.on_submit()
		doc.db_set.assert_not_called()
		self.assertEqual(doc.finish_item, "MY-ITEM")
		self.repack.assert_called_once_with(doc)

	def test_finish_item_is_set_before_the_repack_entry(self):
		order = MagicMock()
		doc = _doc()
		doc.db_set.side_effect = order.db_set
		self.repack.side_effect = order.repack
		doc.on_submit()
		self.assertEqual([c[0] for c in order.mock_calls], ["db_set", "repack"])


class TestPurityWiseAllowedQty(_Base):
	def setUp(self):
		super().setUp()
		self.values = {
			("Manufacturing Work Order", "MWO-0001", "metal_purity"): "75.4",
			("Attribute Value", "91.8", "purity_percentage"): 91.8,
		}
		self.attribute = {"T-22KT": "91.8"}

		def answer(*args, **kwargs):
			if args[:1] == ("Item Variant Attribute",):
				return self.attribute.get(args[1]["parent"])
			if args[:3] in self.values:
				return self.values[args[:3]]
			return _PASS

		self._start(
			patch.object(
				frappe, "get_value", side_effect=_forwarding(_real_get_value, answer)
			)
		)

	def test_qty_converts_source_purity_to_target_purity(self):
		doc = _doc(
			source_table=[SimpleNamespace()],
			target_table=[SimpleNamespace(item_code="T-22KT")],
		)
		self.assertAlmostEqual(doc.set_purity_wise_allowed_qty(), 10.0 * 75.4 / 91.8)

	def test_no_source_rows_returns_nothing(self):
		doc = _doc(target_table=[SimpleNamespace(item_code="T-22KT")])
		self.assertIsNone(doc.set_purity_wise_allowed_qty())

	def test_target_without_metal_purity_attribute_blocks(self):
		doc = _doc(
			source_table=[SimpleNamespace()],
			target_table=[SimpleNamespace(item_code="NO-ATTR")],
		)
		with self.assertRaisesRegex(ValidationError, "Attribute Value Missing"):
			doc.set_purity_wise_allowed_qty()

	def test_zero_target_purity_blocks(self):
		self.values[("Attribute Value", "91.8", "purity_percentage")] = 0
		doc = _doc(
			source_table=[SimpleNamespace()],
			target_table=[SimpleNamespace(item_code="T-22KT")],
		)
		with self.assertRaisesRegex(ValidationError, "Purity Percentage Missing"):
			doc.set_purity_wise_allowed_qty()


class TestCustomGetItemDetails(_Base):
	def setUp(self):
		super().setUp()
		self.item_rows = [
			frappe._dict(
				name="M-G-22KT",
				stock_uom="Gram",
				description="Gold",
				image=None,
				item_name="Gold 22KT",
				item_group="Metal - V",
				has_batch_no=1,
				sample_quantity=0,
				has_serial_no=0,
				allow_alternative_item=0,
				expense_account=None,
				buying_cost_center=None,
			)
		]
		self.sql = self._start(
			patch(
				"frappe.db.sql",
				side_effect=_forwarding(
					_real_db("sql"),
					lambda *a, **k: self.item_rows
					if "`tabItem`" in str(a[0])
					else _PASS,
				),
			)
		)
		self._start(patch.object(sub, "get_item_group_defaults", return_value={}))
		self._start(patch.object(sub, "get_brand_defaults", return_value={}))
		self.cost_center = self._start(
			patch.object(sub, "get_default_cost_center", return_value=None)
		)
		self.uom_details = self._start(
			patch.object(sub, "get_uom_details", return_value={"conversion_factor": 2})
		)
		self.wh_details = self._start(
			patch.object(sub, "get_warehouse_details", return_value={"actual_qty": 7})
		)
		self._start(
			patch.object(
				frappe,
				"get_cached_value",
				side_effect=_forwarding(
					_real_get_cached_value,
					lambda *a, **k: f"GK {a[2]}" if a[:1] == ("Company",) else _PASS,
				),
			)
		)

	def test_returns_item_details_with_company_fallbacks(self):
		ret = _doc().custom_get_item_details('{"item_code": "M-G-22KT", "qty": 3}')
		self.assertEqual(
			{
				k: ret[k]
				for k in ("uom", "stock_uom", "item_name", "qty", "transfer_qty")
			},
			{
				"uom": "Gram",
				"stock_uom": "Gram",
				"item_name": "Gold 22KT",
				"qty": 3,
				"transfer_qty": 3,
			},
		)
		self.assertEqual(ret.cost_center, "GK cost_center")
		self.assertEqual(ret.expense_account, "GK stock_adjustment_account")
		self.uom_details.assert_not_called()
		self.wh_details.assert_not_called()

	def test_uom_and_warehouse_details_only_when_asked(self):
		args = {"item_code": "M-G-22KT", "qty": 3, "uom": "Pcs", "warehouse": "WH"}
		ret = _doc().custom_get_item_details(args, for_update=True)
		self.uom_details.assert_called_once_with("M-G-22KT", "Pcs", 3)
		self.wh_details.assert_called_once_with(args)
		self.assertEqual((ret.conversion_factor, ret.actual_qty), (2, 7))

	def test_inactive_item_blocks(self):
		self.item_rows = []
		with self.assertRaisesRegex(ValidationError, "not active"):
			_doc().custom_get_item_details({"item_code": "OLD-ITEM"})
