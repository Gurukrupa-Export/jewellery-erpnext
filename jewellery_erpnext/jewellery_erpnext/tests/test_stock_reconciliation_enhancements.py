# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""Stock Reconciliation enhancements: Item Group summary (with pure weight), positive / negative
difference, pure weight, the pending-transit submit block, multi-item Get Items, the employee
warehouse fetch, the department default and the child reconciliation auto-submit.

Pure-logic: every read the code makes is answered by keyed stubs; nothing touches the database
and nothing is written.
"""

import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.utils import flt

from jewellery_erpnext import hooks
from jewellery_erpnext.jewellery_erpnext.customization.stock_reconciliation import (
	stock_reonciliation as sr,
)

SR_PATH = "jewellery_erpnext.jewellery_erpnext.customization.stock_reconciliation.stock_reonciliation"

# 22KT gold and a finding at the same touch; diamonds / gemstones have no purity.
PURITY = {"M-G-22KT-91.75-Y": 91.75, "F-G-22KT-91.75-Y-CHAIN": 91.75}


def _system_settings(key=None, *args, **kwargs):
	return {"rounding_method": "Banker's Rounding", "time_zone": "Asia/Kolkata"}.get(
		key
	)


def _row(**values):
	return frappe._dict(values)


class _Meta:
	def __init__(self, fields):
		self.fields = set(fields)

	def has_field(self, fieldname):
		return fieldname in self.fields


class _Doc(SimpleNamespace):
	"""Just enough of a Stock Reconciliation for the hooks."""

	def get(self, key, default=None):
		return getattr(self, key, default)

	def set(self, key, value):
		setattr(self, key, [frappe._dict(v) for v in value])


SR_FIELDS = (
	"custom_item_group_summary",
	"custom_grand_total_gram",
	"custom_positive_difference_qty",
	"custom_negative_difference_qty",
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


class TestItemGroupSummary(_Base):
	def test_client_example_in_grams(self):
		rows = [
			_row(item_code="D1", item_group="Diamond - V", stock_uom="Gram", qty=150),
			_row(item_code="G1", item_group="Gemstone - V", stock_uom="Gram", qty=80),
			_row(item_code="M1", item_group="Metal - V", stock_uom="Gram", qty=250),
			_row(item_code="F1", item_group="Finding - V", stock_uom="Gram", qty=120),
		]
		summary, grand_total = sr.build_item_group_summary(rows)
		self.assertEqual(grand_total, 600)
		self.assertEqual(
			{r["item_group"]: r["total_qty"] for r in summary},
			{
				"Diamond - V": 150,
				"Gemstone - V": 80,
				"Metal - V": 250,
				"Finding - V": 120,
			},
		)

	def test_carat_converts_at_one_fifth(self):
		rows = [
			_row(item_code="D1", item_group="Diamond - V", stock_uom="Carat", qty=100),
			_row(item_code="D2", item_group="Diamond - V", stock_uom="Carat", qty=50),
			_row(item_code="M1", item_group="Metal - V", stock_uom="Gram", qty=250),
		]
		summary, grand_total = sr.build_item_group_summary(rows)
		diamond = next(r for r in summary if r["item_group"] == "Diamond - V")
		self.assertEqual(diamond["total_qty"], 150)
		self.assertEqual(diamond["total_qty_in_gram"], 30)  # 150 ct x 0.2
		self.assertEqual(grand_total, 280)

	def test_rows_without_item_and_unconvertible_uoms(self):
		rows = [
			_row(item_code=None, custom_manufacturing_work_order="MWO-1", qty=5),
			_row(
				item_code="T1", item_group="Tools & Accessories", stock_uom="Nos", qty=3
			),
			_row(item_code="M1", item_group="Metal - V", stock_uom="Gram", qty=10),
		]
		summary, grand_total = sr.build_item_group_summary(rows)
		self.assertEqual(len(summary), 2)
		tools = next(r for r in summary if r["uom"] == "Nos")
		self.assertEqual((tools["total_qty"], tools["total_qty_in_gram"]), (3, 0))
		self.assertEqual(grand_total, 10)

	def test_pure_weight_for_metal_and_finding_only(self):
		purities = {"M1": 91.75, "M2": 91.75, "F1": 75, "A1": 100}
		rows = [
			_row(item_code="M1", item_group="Metal - V", stock_uom="Gram", qty=10),
			_row(item_code="M2", item_group="Metal - V", stock_uom="Gram", qty=2),
			_row(item_code="F1", item_group="Finding - V", stock_uom="Gram", qty=4),
			# Alloy items are metal-family variants with a purity, but the group stays empty.
			_row(item_code="A1", item_group="Alloy", stock_uom="Gram", qty=3),
			_row(item_code="D1", item_group="Diamond - V", stock_uom="Carat", qty=5),
		]
		summary, _grand_total = sr.build_item_group_summary(rows, purities)
		self.assertEqual(
			{r["item_group"]: r["pure_weight"] for r in summary},
			{
				"Metal - V": "11.010",  # (10 + 2) g x 91.75 %
				"Finding - V": "3.000",  # 4 g x 75 %
				"Alloy": "",
				"Diamond - V": "",
			},
		)

	def test_unused_loose_material_gets_a_pure_weight(self):
		# MAT-RECO-2026-00010 (gkexport-dummy-v16), third summary row.
		item = "Metal Unused/Loose Material-G-22KT-91.75-Y"
		rows = [
			_row(
				item_code=item,
				item_group="Metal Unused/Loose Material - V",
				stock_uom="Gram",
				qty=3.016,
			)
		]
		summary, _grand_total = sr.build_item_group_summary(rows, {item: 91.75})
		self.assertEqual(summary[0]["pure_weight"], "2.767")  # 3.016 g x 91.75 %

	def test_pure_weight_without_purities(self):
		rows = [_row(item_code="M1", item_group="Metal - V", stock_uom="Gram", qty=10)]
		summary, _grand_total = sr.build_item_group_summary(rows)
		self.assertEqual(summary[0]["pure_weight"], "")


class TestPurityItems(_Base):
	"""Every item with a metal purity gets a pure weight, except Alloy."""

	ITEMS = {
		"M-G-22KT-91.75-Y": ("Metal - V", 91.75),
		"F-G-22KT-91.75-Y-CHAIN": ("Finding - V", 91.75),
		# template "Metal Unused/Loose Material", not M/ML/F/FL
		"Metal Unused/Loose Material-G-22KT-91.75-Y": (
			"Metal Unused/Loose Material - V",
			91.75,
		),
		"Finding Unused/Loose Material-G-22KT-91.75-Y": (
			"Finding Unused/Loose Material - V",
			91.75,
		),
		"M-Genia-221": ("Alloy", 92.5),  # an Alloy with a purity stays out
		"D-NT-RO-4": ("Diamond - V", None),  # no Metal Purity
	}

	def _run(self, codes):
		self.looked_up = []

		def fake_purity_of(item_code):
			self.looked_up.append(item_code)
			return self.ITEMS[item_code][1]

		self.stack.enter_context(
			patch.object(
				sr,
				"bulk_map",
				side_effect=lambda dt, names, fields: {
					n: {"item_group": self.ITEMS[n][0]} for n in names
				},
			)
		)
		self.attribute_lookups = []

		def fake_get_all(doctype, filters=None, **kwargs):
			self.assertEqual(doctype, "Item Variant Attribute")
			self.assertEqual(filters["attribute"], "Metal Purity")
			self.attribute_lookups.append(filters["parent"][1])
			return [n for n in filters["parent"][1] if self.ITEMS[n][1] is not None]

		self.stack.enter_context(
			patch.object(frappe, "get_all", side_effect=fake_get_all)
		)
		self.stack.enter_context(patch.object(sr, "prefetch_purity_percentages"))
		self.stack.enter_context(
			patch.object(sr, "purity_of", side_effect=fake_purity_of)
		)
		return sr.purity_items(codes)

	def test_all_purity_items_but_alloy(self):
		self.assertEqual(
			self._run(list(self.ITEMS)),
			{
				"M-G-22KT-91.75-Y": 91.75,
				"F-G-22KT-91.75-Y-CHAIN": 91.75,
				"Metal Unused/Loose Material-G-22KT-91.75-Y": 91.75,
				"Finding Unused/Loose Material-G-22KT-91.75-Y": 91.75,
			},
		)
		self.assertNotIn("M-Genia-221", self.looked_up)  # Alloy is not even looked up
		# one attribute query for all candidates; an item without a Metal Purity (the
		# diamond) never reaches purity_of, whose fallback costs one query per item
		self.assertEqual(len(self.attribute_lookups), 1)
		self.assertNotIn("D-NT-RO-4", self.looked_up)

	def test_items_without_purity_skip_the_purity_lookup(self):
		self.assertEqual(self._run(["D-NT-RO-4"]), {})
		self.assertEqual(self.looked_up, [])

	def test_no_items(self):
		self.assertEqual(self._run(["", None]), {})


class TestDifferenceSummary(_Base):
	def test_client_example(self):
		# Difference = Stock Reconciliation qty (currenty_qty) - Child Stock Reconciliation qty (qty).
		rows = [
			_row(item_code="Diamond-001", qty=100, currenty_qty=120),
			_row(item_code="Diamond-002", qty=150, currenty_qty=130),
			_row(item_code="Metal-001", qty=50, currenty_qty=70),
		]
		self.assertEqual(sr.difference_summary(rows), (40, 20))
		self.assertEqual([r.diff_qty for r in rows], [20, -20, 20])

	def test_no_difference(self):
		rows = [
			_row(item_code="X", currenty_qty=4.5, qty=4.5),
			_row(qty=0, currenty_qty=0),
		]
		self.assertEqual(sr.difference_summary(rows), (0, 0))


class TestSetReconciliationSummaries(_Base):
	def _doc(self):
		return _Doc(
			meta=_Meta(SR_FIELDS),
			items=[
				_row(
					item_code="M-G-22KT-91.75-Y",
					item_group="Metal - V",
					stock_uom="Gram",
					qty=10,
				),
				_row(item_code="DIA-1", item_group=None, stock_uom=None, qty=25),
			],
			custom_stock_comparison=[
				_row(item_code="M-G-22KT-91.75-Y", qty=12, currenty_qty=10),
				_row(item_code="DIA-1", qty=20, currenty_qty=25),
			],
		)

	def _run(self, doc, existing=("custom_pure_weight", "pure_weight")):
		self.stack.enter_context(
			patch.object(
				sr,
				"purity_items",
				side_effect=lambda codes: {c: PURITY[c] for c in codes if c in PURITY},
			)
		)
		self.stack.enter_context(
			patch.object(sr, "_has_field", side_effect=lambda dt, fn: fn in existing)
		)
		self.stack.enter_context(
			patch.object(
				sr,
				"bulk_map",
				return_value={
					"DIA-1": {"item_group": "Diamond - V", "stock_uom": "Carat"}
				},
			)
		)
		sr.set_reconciliation_summaries(doc)

	def test_values(self):
		doc = self._doc()
		self._run(doc)
		metal, diamond = doc.items
		self.assertEqual(metal.custom_pure_weight, 9.175)  # 10 g x 91.75 %
		self.assertEqual(diamond.custom_pure_weight, 0)
		# the header total is gone: the summary rows carry the pure weight
		self.assertFalse(hasattr(doc, "custom_total_pure_weight"))
		self.assertEqual(diamond.item_group, "Diamond - V")  # filled from Item
		self.assertEqual(doc.custom_grand_total_gram, 15)  # 10 g + 25 ct x 0.2
		self.assertEqual(
			{r.item_group: r.pure_weight for r in doc.custom_item_group_summary},
			{"Metal - V": "9.175", "Diamond - V": ""},
		)
		metal_cmp, diamond_cmp = doc.custom_stock_comparison
		# Stock Reconciliation qty - Child Stock Reconciliation qty: 10 - 12, 25 - 20
		self.assertEqual((metal_cmp.diff_qty, diamond_cmp.diff_qty), (-2, 5))
		self.assertEqual(metal_cmp.pure_weight, -1.835)  # -2 g x 91.75 %
		self.assertEqual(diamond_cmp.pure_weight, 0)
		self.assertEqual(doc.custom_positive_difference_qty, 5)
		self.assertEqual(doc.custom_negative_difference_qty, 2)

	def test_unchanged_save_keeps_the_summary_rows(self):
		doc = self._doc()
		self._run(doc)
		first = doc.custom_item_group_summary
		sr.set_reconciliation_summaries(doc)
		self.assertIs(doc.custom_item_group_summary, first)
		doc.items[0].qty = 11
		sr.set_reconciliation_summaries(doc)
		self.assertIsNot(doc.custom_item_group_summary, first)

	def test_site_without_the_new_fields(self):
		doc = self._doc()
		doc.meta = _Meta(())
		self._run(doc, existing=())
		self.assertNotIn("custom_pure_weight", doc.items[0])
		self.assertFalse(hasattr(doc, "custom_item_group_summary"))
		self.assertFalse(hasattr(doc, "custom_positive_difference_qty"))
		# the signed difference is still set: it is an existing Stock Comparison field
		self.assertEqual(doc.custom_stock_comparison[1].diff_qty, 5)


LEGS = [
	# Central RM -> Waxing Transit, not yet received.
	frappe._dict(
		name="MAT-STE-1",
		item_code="M-G-22KT-91.75-Y",
		qty=12.5,
		s_warehouse="Central RM - KGJPL",
		t_warehouse="Waxing Transit - KGJPL",
		source_department="Central - KGJPL",
		transit_department="Waxing - KGJPL",
	),
]


class TestPendingTransit(_Base):
	def _validate(self, departments_by_warehouse, custom_department=None, legs=LEGS):
		doc = _Doc(
			custom_department=custom_department,
			set_warehouse=None,
			items=[_row(warehouse=w) for w in departments_by_warehouse],
		)
		self.stack.enter_context(
			patch.object(
				sr,
				"bulk_map",
				side_effect=lambda dt, names, fields: {
					n: {"department": departments_by_warehouse.get(n)} for n in names
				},
			)
		)
		self.stack.enter_context(
			patch.object(sr, "get_pending_transit_legs", return_value=legs)
		)
		sr.validate_no_pending_transit(doc)

	def test_blocks_the_sending_department(self):
		with self.assertRaises(frappe.ValidationError) as raised:
			self._validate({"Central RM - KGJPL": "Central - KGJPL"})
		message = str(raised.exception)
		self.assertIn(
			"Stock Reconciliation cannot be submitted because a Transit Stock Entry is pending "
			"receipt for this department.",
			message,
		)
		# what is still in transit, so the message is actionable even without a linked receipt
		self.assertIn(
			"MAT-STE-1: M-G-22KT-91.75-Y - 12.5 in Waxing Transit - KGJPL "
			"(sent by Central - KGJPL, to be received by Waxing - KGJPL)",
			message,
		)

	def test_blocks_the_receiving_department(self):
		with self.assertRaises(frappe.ValidationError):
			self._validate({"Waxing RM - KGJPL": "Waxing - KGJPL"})

	def test_blocks_through_custom_department(self):
		with self.assertRaises(frappe.ValidationError):
			self._validate({}, custom_department="Waxing - KGJPL")

	def test_other_department_passes(self):
		self._validate({"Casting RM - KGJPL": "Casting - KGJPL"})

	def test_passes_once_received(self):
		self._validate({"Central RM - KGJPL": "Central - KGJPL"}, legs=[])

	def test_same_entry_item_and_warehouse_is_one_summed_line(self):
		# MAT-STE-71434 posted one ledger line per batch row (0.009, 0.019, ...).
		legs = [frappe._dict(LEGS[0], qty=q) for q in (0.009, 0.019, 0.972)]
		with self.assertRaises(frappe.ValidationError) as raised:
			self._validate({"Central RM - KGJPL": "Central - KGJPL"}, legs=legs)
		message = str(raised.exception)
		self.assertEqual(message.count("MAT-STE-1:"), 1)
		self.assertIn("M-G-22KT-91.75-Y - 1.0 in Waxing Transit - KGJPL", message)

	def test_both_directions_in_one_message(self):
		legs = [
			LEGS[0],  # Central sent to Waxing, not yet received
			frappe._dict(
				name="MAT-STE-2",
				item_code="F-G-22KT-91.75-Y-CHAIN",
				qty=3,
				s_warehouse="Casting RM - KGJPL",
				t_warehouse="Central Transit - KGJPL",
				source_department="Casting - KGJPL",
				transit_department="Central - KGJPL",
			),  # Casting sent to Central, Central has not received it
		]
		with self.assertRaises(frappe.ValidationError) as raised:
			self._validate({"Central RM - KGJPL": "Central - KGJPL"}, legs=legs)
		message = str(raised.exception)
		self.assertIn(
			"(sent by Central - KGJPL, to be received by Waxing - KGJPL)", message
		)
		self.assertIn(
			"(sent by Casting - KGJPL, to be received by Central - KGJPL)", message
		)

	def test_hook_is_wired_on_save(self):
		events = hooks.doc_events["Stock Reconciliation"]
		validate = events["validate"]
		self.assertIn(f"{SR_PATH}.validate_no_pending_transit", validate)
		# the Department is filled first, so the check knows which department to look at
		self.assertLess(
			validate.index(f"{SR_PATH}.set_department_from_employee"),
			validate.index(f"{SR_PATH}.validate_no_pending_transit"),
		)
		self.assertNotIn(
			f"{SR_PATH}.validate_no_pending_transit", events["before_submit"]
		)
		self.assertIn(f"{SR_PATH}.set_reconciliation_summaries", validate)


class TestGetItemsForReconciliation(_Base):
	ARGS = {
		"warehouse": "Central RM - KGJPL",
		"posting_date": "2026-11-17",
		"posting_time": "10:00:00",
		"company": "KG GK Jewellers Private Limited",
	}

	def _calls(self, **kwargs):
		calls = []

		def fake_get_items(**args):
			self.ignore_empty_stock = args["ignore_empty_stock"]
			calls.append(args.get("item_code"))
			return [
				{
					"item_code": args.get("item_code") or "ALL",
					"warehouse": args["warehouse"],
				}
			]

		self.stack.enter_context(
			patch.object(sr, "erpnext_get_items", side_effect=fake_get_items)
		)
		rows = sr.get_items_for_reconciliation(**self.ARGS, **kwargs)
		return calls, rows

	def test_selected_items_once_each(self):
		calls, rows = self._calls(item_codes='["M1", "F1", "M1"]')
		self.assertEqual(calls, ["M1", "F1"])
		self.assertEqual([r["item_code"] for r in rows], ["M1", "F1"])

	def test_select_all_is_one_call_for_the_warehouse(self):
		calls, _rows = self._calls(item_codes=["M1"], select_all=1)
		self.assertEqual(calls, [None])

	def test_ignore_empty_stock_defaults_on(self):
		self._calls(item_codes=["M1"])
		self.assertEqual(self.ignore_empty_stock, 1)

	def test_ignore_empty_stock_can_be_unticked(self):
		self._calls(item_codes=["M1"], ignore_empty_stock="0")
		self.assertEqual(self.ignore_empty_stock, 0)

	def test_nothing_selected(self):
		with self.assertRaises(frappe.ValidationError):
			self._calls(item_codes="[]")


class TestEmployeeParentWarehouses(_Base):
	"""Employee Raw Material: the department's parent (group) warehouses and their children."""

	def _get_list(self, result):
		self.list_calls = []

		def fake_get_list(doctype, filters=None, **kwargs):
			self.list_calls.append((doctype, filters, kwargs))
			return result

		self.stack.enter_context(
			patch.object(frappe, "get_list", side_effect=fake_get_list)
		)

	def test_parents_are_the_departments_group_warehouses(self):
		self.stack.enter_context(patch.object(sr, "_has_field", return_value=True))
		self._get_list(
			[
				frappe._dict(
					name="Model Filling Raw Material - KGJPL",
					warehouse_name="Model Filling",
				)
			]
		)
		options = sr.get_employee_parent_warehouses(
			"Model Making - KGJPL",
			company="KG GK Jewellers Private Limited",
			txt="Fill",
		)
		self.assertEqual(
			options,
			[
				{
					"value": "Model Filling Raw Material - KGJPL",
					"description": "Model Filling",
				}
			],
		)
		doctype, filters, _kwargs = self.list_calls[0]
		self.assertEqual(doctype, "Warehouse")
		self.assertEqual(
			filters,
			{
				"disabled": 0,
				"is_group": 1,
				"custom_parent_department_warehouse": "Model Making - KGJPL",
				"company": "KG GK Jewellers Private Limited",
				"name": ["like", "%Fill%"],
			},
		)

	def test_no_department_or_field_no_lookup(self):
		self._get_list([])
		self.stack.enter_context(patch.object(sr, "_has_field", return_value=True))
		self.assertEqual(sr.get_employee_parent_warehouses(None), [])
		with patch.object(sr, "_has_field", return_value=False):
			self.assertEqual(
				sr.get_employee_parent_warehouses("Model Making - KGJPL"), []
			)
		self.assertEqual(self.list_calls, [])

	def test_children_are_the_non_group_warehouses_under_the_parents(self):
		self._get_list(["EMP-1 WH", "EMP-2 WH"])
		self.assertEqual(
			sr.child_warehouses('["PARENT-A", "PARENT-B"]'), ["EMP-1 WH", "EMP-2 WH"]
		)
		doctype, filters, kwargs = self.list_calls[0]
		self.assertEqual(doctype, "Warehouse")
		self.assertEqual(
			filters,
			{
				"disabled": 0,
				"is_group": 0,
				"parent_warehouse": ["in", ["PARENT-A", "PARENT-B"]],
			},
		)
		self.assertEqual(kwargs["pluck"], "name")

	def test_no_parents_no_children_lookup(self):
		self._get_list(["EMP-1 WH"])
		self.assertEqual(sr.child_warehouses([]), [])
		self.assertEqual(self.list_calls, [])


class TestEmployeeGetItems(_Base):
	ARGS = {
		"posting_date": "2026-12-11",
		"posting_time": "10:00:00",
		"company": "KG GK Jewellers Private Limited",
	}
	PARENTS = ["Model Filling Raw Material - KGJPL"]
	CHILDREN = ["EMP-1 WH", "EMP-2 WH"]
	# EMP-1 holds M1 only; EMP-2 holds M1 and F1.
	BINS = [("M1", "EMP-1 WH"), ("M1", "EMP-2 WH"), ("F1", "EMP-2 WH")]

	def setUp(self):
		super().setUp()
		self.calls = []
		self.children = list(self.CHILDREN)

		def fake_get_items(**args):
			self.calls.append((args["warehouse"], args.get("item_code")))
			self.ignore_empty_stock = args["ignore_empty_stock"]
			return [
				{
					"item_code": args.get("item_code") or "ALL",
					"warehouse": args["warehouse"],
				}
			]

		def fake_get_all(doctype, filters=None, **kwargs):
			self.assertEqual(doctype, "Bin")
			self.bin_filters = filters
			if kwargs.get("pluck") == "item_code":
				return ["F1", "M1"]
			codes, warehouses = filters["item_code"][1], filters["warehouse"][1]
			return [
				frappe._dict(item_code=i, warehouse=w)
				for i, w in self.BINS
				if i in codes and w in warehouses
			]

		self.stack.enter_context(
			patch.object(sr, "erpnext_get_items", side_effect=fake_get_items)
		)
		self.stack.enter_context(
			patch.object(
				sr, "child_warehouses", side_effect=lambda parents: self.children
			)
		)
		self.stack.enter_context(
			patch.object(frappe, "get_all", side_effect=fake_get_all)
		)

	def _fetch(self, **kwargs):
		return sr.get_items_from_employee_warehouses(
			parent_warehouses=kwargs.pop("parent_warehouses", self.PARENTS),
			**self.ARGS,
			**kwargs,
		)

	def test_select_all_is_item_wise_over_the_children(self):
		# No whole-warehouse get_items: it runs the ~200 s Batch-Wise Balance History report.
		bins = self.stack.enter_context(
			patch.object(sr, "_employee_warehouse_bins", return_value=self.BINS)
		)
		rows = self._fetch(select_all=1)
		bins.assert_called_once_with(self.CHILDREN, 1)
		self.assertEqual(
			self.calls, [("EMP-1 WH", "M1"), ("EMP-2 WH", "M1"), ("EMP-2 WH", "F1")]
		)
		self.assertEqual(
			[r["warehouse"] for r in rows], ["EMP-1 WH", "EMP-2 WH", "EMP-2 WH"]
		)

	def test_select_all_passes_ignore_empty_stock_to_the_bin_lookup(self):
		bins = self.stack.enter_context(
			patch.object(sr, "_employee_warehouse_bins", return_value=[])
		)
		self._fetch(select_all=1, ignore_empty_stock="0")
		bins.assert_called_once_with(self.CHILDREN, 0)

	def test_selected_items_only_where_a_child_holds_them(self):
		self._fetch(item_codes='["M1", "F1", "M1"]', ignore_empty_stock=0)
		self.assertEqual(
			self.calls, [("EMP-1 WH", "M1"), ("EMP-2 WH", "M1"), ("EMP-2 WH", "F1")]
		)
		self.assertEqual(self.ignore_empty_stock, 0)

	def test_no_parent_selected(self):
		with self.assertRaises(frappe.ValidationError):
			self._fetch(parent_warehouses="[]", select_all=1)

	def test_parent_without_children(self):
		self.children = []
		with self.assertRaises(frappe.ValidationError):
			self._fetch(select_all=1)
		self.assertEqual(self.calls, [])

	def test_nothing_selected(self):
		with self.assertRaises(frappe.ValidationError):
			self._fetch(item_codes="[]")

	def test_no_warehouses_no_bin_query(self):
		self.assertEqual(sr._employee_warehouse_bins([], 1), [])

	def _item_list(self, **kwargs):
		self.stack.enter_context(
			patch.object(frappe, "has_permission", return_value=True)
		)
		self.stack.enter_context(patch.object(sr, "bulk_map", return_value={}))
		return sr.get_warehouse_items(txt="1", **kwargs)

	def test_item_list_over_the_children_of_the_parents(self):
		options = self._item_list(parent_warehouses=self.PARENTS)
		self.assertEqual(self.bin_filters["warehouse"], ["in", self.CHILDREN])
		self.assertEqual(self.bin_filters["item_code"], ["like", "%1%"])
		self.assertEqual([o["value"] for o in options], ["F1", "M1"])

	def test_item_list_parents_without_children(self):
		self.children = []
		self.assertEqual(self._item_list(parent_warehouses=self.PARENTS), [])

	def test_master_item_list_is_the_one_warehouse(self):
		self._item_list(warehouse="Model Making RM - KGJPL")
		self.assertEqual(
			self.bin_filters["warehouse"], ["in", ["Model Making RM - KGJPL"]]
		)

	def test_master_fetch_stays_on_its_warehouse(self):
		sr.get_items_for_reconciliation(
			warehouse="Model Making RM - KGJPL", **self.ARGS, select_all=1
		)
		sr.get_items_for_reconciliation(
			warehouse="Model Making RM - KGJPL", **self.ARGS, item_codes=["M1"]
		)
		self.assertEqual(
			self.calls,
			[("Model Making RM - KGJPL", None), ("Model Making RM - KGJPL", "M1")],
		)


class TestDepartmentFromEmployee(_Base):
	def _run(self, doc, department="Model Making - KGJPL"):
		self.lookups = []

		def fake_get_value(doctype, filters=None, fieldname=None, *args, **kwargs):
			self.lookups.append((doctype, filters, fieldname))
			return department

		# The whole frappe.db, not one attribute: the hook only makes this one read.
		with patch.object(frappe, "db", SimpleNamespace(get_value=fake_get_value)):
			sr.set_department_from_employee(doc)

	def test_fills_an_empty_department_from_the_users_employee(self):
		doc = _Doc(meta=_Meta(("custom_department",)), custom_department=None)
		self._run(doc)
		self.assertEqual(doc.custom_department, "Model Making - KGJPL")
		doctype, filters, fieldname = self.lookups[0]
		self.assertEqual((doctype, fieldname), ("Employee", "department"))
		self.assertEqual(filters, {"user_id": frappe.session.user, "status": "Active"})

	def test_keeps_a_department_already_set(self):
		doc = _Doc(
			meta=_Meta(("custom_department",)), custom_department="Waxing - KGJPL"
		)
		self._run(doc)
		self.assertEqual(doc.custom_department, "Waxing - KGJPL")
		self.assertEqual(self.lookups, [])

	def test_user_without_employee_department(self):
		doc = _Doc(meta=_Meta(("custom_department",)), custom_department=None)
		self._run(doc, department=None)
		self.assertIsNone(doc.custom_department)

	def test_site_without_the_field(self):
		doc = _Doc(meta=_Meta(()))
		self._run(doc)
		self.assertFalse(hasattr(doc, "custom_department"))
		self.assertEqual(self.lookups, [])


class _Child(SimpleNamespace):
	def submit(self):
		if self.fail:
			frappe.throw("Item M1 has no warehouse")
		self.submitted.append(self.name)


class TestSubmitChildReconciliations(_Base):
	def _run(self, drafts, failing=()):
		self.submitted, self.filters = [], None
		children = {}

		def fake_get_all(doctype, filters=None, **kwargs):
			self.assertEqual(doctype, "Child Stock Reconcilation")
			self.filters = filters
			return list(drafts)

		def fake_get_doc(doctype, name):
			children[name] = _Child(
				name=name,
				fail=name in failing,
				submitted=self.submitted,
				flags=frappe._dict(),
			)
			return children[name]

		with ExitStack() as stack:
			stack.enter_context(
				patch.object(frappe, "get_all", side_effect=fake_get_all)
			)
			stack.enter_context(
				patch.object(frappe, "get_doc", side_effect=fake_get_doc)
			)
			sr.submit_child_reconciliations(_Doc(name="MAT-RECO-2026-00008"))
		return children

	def test_submits_every_draft_child(self):
		children = self._run(["CHILD-1", "CHILD-2"])
		self.assertEqual(self.submitted, ["CHILD-1", "CHILD-2"])
		self.assertEqual(
			self.filters,
			{"stock_reconcillation": "MAT-RECO-2026-00008", "docstatus": 0},
		)
		self.assertTrue(all(c.flags.ignore_permissions for c in children.values()))

	def test_no_draft_children(self):
		self._run([])
		self.assertEqual(self.submitted, [])

	def test_a_failing_child_stops_the_submit_and_names_itself(self):
		with self.assertRaises(frappe.ValidationError) as raised:
			self._run(["CHILD-1", "CHILD-2"], failing={"CHILD-1"})
		self.assertIn("CHILD-1", str(raised.exception))
		self.assertIn("Item M1 has no warehouse", str(raised.exception))
		self.assertEqual(self.submitted, [])

	def test_hooks_are_wired(self):
		events = hooks.doc_events["Stock Reconciliation"]
		self.assertEqual(events["on_submit"], f"{SR_PATH}.submit_child_reconciliations")
		self.assertIn(f"{SR_PATH}.set_department_from_employee", events["validate"])


class TestWorkOrderRowsWithoutItemCode(_Base):
	"""A Manufacturing Work Order row may stay without Item Code while the document is a draft."""

	def _reco(self, rows, docstatus=0):
		reco = sr.CustomStockReconciliation.__new__(sr.CustomStockReconciliation)
		reco.__dict__.update(
			doctype="Stock Reconciliation",
			items=[_row(idx=i, **row) for i, row in enumerate(rows, start=1)],
			docstatus=docstatus,
		)
		self.erpnext_calls = []
		for method in ("validate", "on_submit"):
			self.stack.enter_context(
				patch.object(
					sr.StockReconciliation,
					method,
					lambda _self, method=method: self.erpnext_calls.append(method),
				)
			)
		return reco

	def test_draft_with_work_order_rows_saves(self):
		reco = self._reco(
			[
				{"custom_manufacturing_work_order": "MWO-1"},
				{"custom_manufacturing_work_order": "MWO-2"},
			]
		)
		reco.validate()
		self.assertEqual(
			self.erpnext_calls, []
		)  # draft work-order flow skips ERPNext's checks

	def test_normal_row_without_item_code_is_refused(self):
		reco = self._reco([{"item_code": "M1", "warehouse": "W"}, {"warehouse": "W"}])
		with self.assertRaises(frappe.ValidationError) as raised:
			reco.validate()
		self.assertIn("Row #2", str(raised.exception))
		self.assertEqual(self.erpnext_calls, [])

	def test_mixed_document_still_needs_item_code_on_normal_rows(self):
		reco = self._reco(
			[{"custom_manufacturing_work_order": "MWO-1"}, {"warehouse": "W"}]
		)
		with self.assertRaises(frappe.ValidationError):
			reco.validate()

	def test_normal_rows_run_erpnext_validate(self):
		self._reco([{"item_code": "M1", "warehouse": "W"}]).validate()
		self.assertEqual(self.erpnext_calls, ["validate"])

	def test_submit_without_item_code_is_refused(self):
		reco = self._reco([{"custom_manufacturing_work_order": "MWO-1"}], docstatus=1)
		with self.assertRaises(frappe.ValidationError):
			reco.on_submit()
		self.assertEqual(self.erpnext_calls, [])

	def test_patch_relaxes_item_code_only_for_work_order_rows(self):
		from jewellery_erpnext.patches import (
			stock_reconciliation_item_code_optional_for_work_orders as item_code_patch,
		)

		setters = []
		self.stack.enter_context(
			patch.object(
				frappe,
				"get_meta",
				return_value=_Meta(("custom_manufacturing_work_order",)),
			)
		)
		self.stack.enter_context(patch.object(frappe, "clear_cache"))
		self.stack.enter_context(
			patch.object(
				item_code_patch,
				"make_property_setter",
				side_effect=lambda *args, **kwargs: setters.append(args[:5]),
			)
		)
		item_code_patch.execute()
		self.assertEqual(
			setters,
			[
				("Stock Reconciliation Item", "item_code", "reqd", "0", "Check"),
				(
					"Stock Reconciliation Item",
					"item_code",
					"mandatory_depends_on",
					"eval:!doc.custom_manufacturing_work_order",
					"Code",
				),
			],
		)

	def test_patch_skips_a_site_without_the_work_order_field(self):
		from jewellery_erpnext.patches import (
			stock_reconciliation_item_code_optional_for_work_orders as item_code_patch,
		)

		self.stack.enter_context(
			patch.object(frappe, "get_meta", return_value=_Meta(()))
		)
		setter = self.stack.enter_context(
			patch.object(item_code_patch, "make_property_setter")
		)
		item_code_patch.execute()
		setter.assert_not_called()
