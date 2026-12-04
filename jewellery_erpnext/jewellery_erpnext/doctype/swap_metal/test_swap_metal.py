# Copyright (c) 2024, Nirali and Contributors
# See license.txt

"""Tests for Swap Metal: validate (source/target tables, sums), purity conversion, and
the "Repack-Swap Metal" Stock Entry it submits.

Pure-logic per the suite convention: ``setUpClass`` is neutralized, documents are
``SimpleNamespace`` fakes running the real controller methods, and every DB read is
patched -- no document is created. Stubs answer only the call they own and pass every
other call to the real function unchanged.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.exceptions import ValidationError
from frappe.tests import IntegrationTestCase

from jewellery_erpnext.jewellery_erpnext.doctype.swap_metal import swap_metal as sm

MOP_LOG = "jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log"

_PASS = object()
_real_get_doc = frappe.get_doc
_real_get_cached_doc = frappe.get_cached_doc
_real_get_value = frappe.get_value
_real_get_all = frappe.get_all
_real_get_list = frappe.get_list


def _real_db(method):
	def run(*args, **kwargs):
		return getattr(type(frappe.local.db), method)(frappe.local.db, *args, **kwargs)

	return run


def _forwarding(real, answer):
	def fake(*args, **kwargs):
		out = answer(*args, **kwargs)
		return real(*args, **kwargs) if out is _PASS else out

	return fake


class _Row(SimpleNamespace):
	def __init__(self, **fields):
		fields.setdefault("flags", SimpleNamespace(modified=False))
		super().__init__(**fields)


class _Doc(SimpleNamespace):
	"""Fake Swap Metal running the REAL controller methods."""

	validate = sm.SwapMetal.validate
	on_submit = sm.SwapMetal.on_submit
	validate_target_source_table = sm.SwapMetal.validate_target_source_table
	set_source_and_remain_table = sm.SwapMetal.set_source_and_remain_table
	set_sum = sm.SwapMetal.set_sum
	target_qty_calculation = sm.SwapMetal.target_qty_calculation
	make_stock_entry = sm.SwapMetal.make_stock_entry
	get_warehouse = sm.SwapMetal.get_warehouse

	def append(self, table, row):
		obj = _Row(**row) if isinstance(row, dict) else row
		getattr(self, table).append(obj)
		return obj


def _doc(**fields):
	values = {
		"name": "SWAP-0001",
		"company": "GK",
		"employee": "EMP-1",
		"department": "Casting - GK",
		"manufacturer": "Shubh",
		"manufacturing_order": "PMO-1",
		"work_order": "MWO-1",
		"operation": "MOP-1",
		"source_table": [],
		"target_table": [],
		"remain_balance_item": [],
		"sum_source_table": 0,
		"sum_target_table": 0,
		"purity_wise_allowed_qty": 0,
	}
	values.update(fields)
	return _Doc(**values)


def _src(item_code, qty, s_warehouse="EMP-1 MFG - GK", **fields):
	return _Row(
		item_code=item_code,
		qty=qty,
		transfer_qty=qty,
		uom="Gram",
		s_warehouse=s_warehouse,
		batch_no=f"{item_code}-B",
		**fields,
	)


class _Base(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def _start(self, patcher):
		mock = patcher.start()
		self.addCleanup(patcher.stop)
		return mock


class TestValidateOrchestration(_Base):
	def test_validate_rebuilds_sums_then_syncs_the_target_table(self):
		order = MagicMock()
		with patch.object(
			_Doc, "set_source_and_remain_table", order.rebuild
		), patch.object(_Doc, "set_sum", order.sum), patch.object(
			_Doc, "validate_target_source_table", order.sync
		):
			_doc().validate()
		self.assertEqual([c[0] for c in order.mock_calls], ["rebuild", "sum", "sync"])

	def test_submit_makes_the_stock_entry(self):
		with patch.object(_Doc, "make_stock_entry") as make:
			_doc().on_submit()
		make.assert_called_once_with()


class TestSourceAndRemainTable(_Base):
	def setUp(self):
		super().setUp()
		self.flow_index = self._start(
			patch(f"{MOP_LOG}.get_last_mop_index", return_value=3)
		)
		self.logs = [
			frappe._dict(item_code="M-G-22KT", qty=5.0, batch_no="B1"),
			frappe._dict(item_code="D-RND-1", qty=0.2, batch_no="B2"),
			frappe._dict(item_code="F-G-22KT", qty=1.0, batch_no="B3"),
		]
		self.get_all = self._start(
			patch.object(
				frappe,
				"get_all",
				side_effect=_forwarding(
					_real_get_all,
					lambda *a, **k: self.logs if a[:1] == ("MOP Log",) else _PASS,
				),
			)
		)
		variants = {"M-G-22KT": "M", "D-RND-1": "D", "F-G-22KT": "F"}

		def _item(*a, **k):
			return (
				SimpleNamespace(variant_of=variants[a[1]])
				if a[:1] == ("Item",)
				else _PASS
			)

		# The Item is read-only here, so the controller may load it either way; answer both.
		self._start(
			patch.object(
				frappe, "get_doc", side_effect=_forwarding(_real_get_doc, _item)
			)
		)
		self._start(
			patch.object(
				frappe,
				"get_cached_doc",
				side_effect=_forwarding(_real_get_cached_doc, _item),
			)
		)

	def test_metal_and_finding_go_to_source_the_rest_to_remaining_balance(self):
		doc = _doc(source_table=["stale"], remain_balance_item=["stale"])
		doc.set_source_and_remain_table()
		self.assertEqual(
			[(r.item_code, r.idx) for r in doc.source_table],
			[("M-G-22KT", 1), ("F-G-22KT", 2)],
		)
		self.assertEqual(
			[(r.item_code, r.idx) for r in doc.remain_balance_item], [("D-RND-1", 1)]
		)
		row = doc.source_table[0]
		self.assertEqual(
			(
				row.name,
				row.department,
				row.parent_manufacturing_order,
				row.manufacturing_work_order,
				row.manufacturing_operation,
			),
			(None, "Casting - GK", "PMO-1", "MWO-1", "MOP-1"),
		)

	def test_reads_the_latest_flow_of_the_operation(self):
		_doc().set_source_and_remain_table()
		self.flow_index.assert_called_once_with("MOP-1")
		filters = self.get_all.call_args.kwargs["filters"]
		self.assertEqual(
			filters,
			{"manufacturing_operation": "MOP-1", "is_cancelled": 0, "flow_index": 3},
		)

	def test_no_flow_yet_empties_both_tables(self):
		self.flow_index.return_value = None
		doc = _doc(source_table=["stale"], remain_balance_item=["stale"])
		doc.set_source_and_remain_table()
		self.assertEqual((doc.source_table, doc.remain_balance_item), ([], []))
		self.get_all.assert_not_called()


class TestSetSum(_Base):
	def test_sums_both_tables(self):
		doc = _doc(
			source_table=[_src("M1", 2.5), _src("F1", 1.0)],
			target_table=[_src("T1", 3.0)],
			sum_source_table=99,
		)
		doc.set_sum()
		self.assertEqual((doc.sum_source_table, doc.sum_target_table), (3.5, 3.0))

	def test_empty_tables_sum_to_zero(self):
		doc = _doc(sum_source_table=99, sum_target_table=99)
		doc.set_sum()
		self.assertEqual((doc.sum_source_table, doc.sum_target_table), (0, 0))


class TestSyncTargetTable(_Base):
	def setUp(self):
		super().setUp()
		self.batches = {"M-G-22KT": [frappe._dict(name="CUST-BATCH-1")]}

		def _db_value(*args, **kwargs):
			if args[:1] == ("Parent Manufacturing Order",):
				return "CUST-1"
			if args[:1] == ("Warehouse",):
				return "Casting - GK"
			return _PASS

		self._start(
			patch(
				"frappe.db.get_value",
				side_effect=_forwarding(_real_db("get_value"), _db_value),
			)
		)
		self._start(
			patch.object(
				frappe,
				"get_all",
				side_effect=_forwarding(
					_real_get_all,
					lambda *a, **k: [frappe._dict(name="Casting RM - GK")]
					if a[:1] == ("Warehouse",)
					else _PASS,
				),
			)
		)
		self.get_list = self._start(
			patch.object(
				frappe,
				"get_list",
				side_effect=_forwarding(
					_real_get_list,
					lambda *a, **k: self.batches.get(k["filters"]["item"], [])
					if a[:1] == ("Batch",)
					else _PASS,
				),
			)
		)
		self.msgprint = self._start(patch.object(frappe, "msgprint"))

	def test_metal_rows_are_summed_into_one_customer_goods_target_row(self):
		doc = _doc(
			source_table=[
				_src("M-G-22KT", 2.0),
				_src("M-G-22KT", 3.0),
				_src("F-G-22KT", 1.0),
			]
		)
		doc.validate_target_source_table()
		self.assertEqual(len(doc.target_table), 1)
		row = doc.target_table[0]
		self.assertEqual(
			(
				row.item_code,
				row.qty,
				row.transfer_qty,
				row.inventory_type,
				row.s_warehouse,
				row.customer,
			),
			("M-G-22KT", 5.0, 5.0, "Customer Goods", "Casting RM - GK", "CUST-1"),
		)

	def test_existing_target_row_is_updated_in_place(self):
		existing = _Row(
			item_code="M-G-22KT", qty=1.0, customer=None, inventory_type=None
		)
		doc = _doc(source_table=[_src("M-G-22KT", 4.0)], target_table=[existing])
		doc.validate_target_source_table()
		self.assertEqual(doc.target_table, [existing])
		self.assertEqual(
			(existing.qty, existing.customer, existing.inventory_type),
			(4.0, "CUST-1", "Customer Goods"),
		)
		self.assertTrue(existing.flags.modified)

	def test_matching_customer_batch_is_set(self):
		doc = _doc(source_table=[_src("M-G-22KT", 2.0)])
		doc.validate_target_source_table()
		self.assertEqual(doc.target_table[0].batch_no, "CUST-BATCH-1")
		self.assertEqual(
			self.get_list.call_args.kwargs["filters"],
			{
				"item": "M-G-22KT",
				"custom_customer": "CUST-1",
				"custom_inventory_type": "Customer Goods",
			},
		)

	def test_missing_batch_is_reported_not_raised(self):
		self.batches = {}
		doc = _doc(source_table=[_src("M-G-22KT", 2.0)])
		doc.validate_target_source_table()
		self.assertIsNone(getattr(doc.target_table[0], "batch_no", None))
		self.assertIn("No matching Batch", self.msgprint.call_args.args[0])


class TestTargetQtyCalculation(_Base):
	def setUp(self):
		super().setUp()
		self.values = {
			("Manufacturing Work Order", "MWO-1", "metal_purity"): "75.4",
			("Attribute Value", "91.8", "purity_percentage"): 91.8,
		}

		def answer(*args, **kwargs):
			if args[:1] == ("Item Variant Attribute",):
				return {"T-22KT": "91.8"}.get(args[1]["parent"])
			if args[:3] in self.values:
				return self.values[args[:3]]
			return _PASS

		self._start(
			patch.object(
				frappe, "get_value", side_effect=_forwarding(_real_get_value, answer)
			)
		)

	def test_allowed_qty_is_source_converted_to_target_purity(self):
		doc = _doc(sum_source_table=10.0, target_table=[_Row(item_code="T-22KT")])
		qty = doc.target_qty_calculation()
		self.assertAlmostEqual(qty, 10.0 * 75.4 / 91.8)
		self.assertAlmostEqual(doc.purity_wise_allowed_qty, qty)

	def test_no_target_rows_allows_nothing(self):
		doc = _doc(purity_wise_allowed_qty=5)
		doc.target_qty_calculation()
		self.assertEqual(doc.purity_wise_allowed_qty, 0)

	def test_missing_purity_attribute_blocks(self):
		doc = _doc(sum_source_table=10.0, target_table=[_Row(item_code="NO-ATTR")])
		with self.assertRaisesRegex(ValidationError, "Attribute Value Missing"):
			doc.target_qty_calculation()

	def test_zero_target_purity_blocks(self):
		self.values[("Attribute Value", "91.8", "purity_percentage")] = 0
		doc = _doc(sum_source_table=10.0, target_table=[_Row(item_code="T-22KT")])
		with self.assertRaisesRegex(ValidationError, "Purity Percentage Missing"):
			doc.target_qty_calculation()


class _FakeSE:
	def __init__(self, payload):
		self.payload = payload
		self.items = []
		self.saved = self.submitted = False

	def append(self, table, row):
		self.items.append(row)

	def save(self):
		self.saved = True

	def submit(self):
		self.submitted = True


class TestMakeStockEntry(_Base):
	def setUp(self):
		super().setUp()
		self.inventory_type = "Customer Goods"
		self.built = []

		def _get_doc(*args, **kwargs):
			if args and isinstance(args[0], dict):
				se = _FakeSE(args[0])
				self.built.append(se)
				return se
			return _PASS

		self._start(
			patch.object(
				frappe, "get_doc", side_effect=_forwarding(_real_get_doc, _get_doc)
			)
		)
		self._start(
			patch.object(
				frappe,
				"get_value",
				side_effect=_forwarding(
					_real_get_value,
					lambda *a, **k: self.inventory_type
					if a[:1] == ("Manufacturing Setting",)
					else _PASS,
				),
			)
		)
		self._start(
			patch(
				"frappe.db.get_value",
				side_effect=_forwarding(
					_real_db("get_value"),
					lambda *a, **k: "CUST-1"
					if a[:1] == ("Parent Manufacturing Order",)
					else _PASS,
				),
			)
		)

	def _build(self, **fields):
		_doc(
			source_table=[_src("M-G-22KT", 5.0)],
			target_table=[_src("M-G-18KT", 6.0, s_warehouse="EMP-1 RM - GK")],
			**fields,
		).make_stock_entry()
		self.assertEqual(len(self.built), 1)
		return self.built[0]

	def test_missing_inventory_type_setting_blocks(self):
		self.inventory_type = None
		with self.assertRaisesRegex(ValidationError, "Inventory type missing"):
			_doc().make_stock_entry()
		self.assertEqual(self.built, [])

	def test_header_and_links(self):
		se = self._build()
		self.assertEqual(
			{
				k: se.payload[k]
				for k in ("stock_entry_type", "purpose", "company", "auto_created")
			},
			{
				"stock_entry_type": "Repack-Swap Metal",
				"purpose": "Repack",
				"company": "GK",
				"auto_created": 1,
			},
		)
		self.assertEqual(
			(se.custom_swap_metal, se.custom_metal_conversions, se.manufacturing_order),
			("SWAP-0001", None, "PMO-1"),
		)
		self.assertEqual(
			(se.manufacturing_work_order, se.manufacturing_operation),
			("MWO-1", "MOP-1"),
		)
		self.assertTrue(se.saved and se.submitted)

	def test_source_metal_is_consumed_and_received_back_as_the_swap_inventory_type(
		self,
	):
		consume, receive, _t_consume, _t_receive = self._build().items
		self.assertEqual(
			(
				consume["item_code"],
				consume["s_warehouse"],
				consume["batch_no"],
				consume["use_serial_batch_fields"],
			),
			("M-G-22KT", "EMP-1 MFG - GK", "M-G-22KT-B", 1),
		)
		self.assertEqual(
			(
				receive["item_code"],
				receive["s_warehouse"],
				receive["t_warehouse"],
				receive["batch_no"],
			),
			("M-G-22KT", None, "EMP-1 MFG - GK", None),
		)
		self.assertEqual(
			(receive["inventory_type"], receive["customer"]),
			("Customer Goods", "CUST-1"),
		)

	def test_regular_swap_type_does_not_stamp_a_customer(self):
		self.inventory_type = "Regular Stock"
		_consume, receive, *_ = self._build().items
		self.assertEqual(receive["inventory_type"], "Regular Stock")
		self.assertNotIn("customer", receive)

	def test_target_metal_is_consumed_and_received_as_regular_stock(self):
		*_, t_consume, t_receive = self._build().items
		self.assertEqual(
			(t_consume["item_code"], t_consume["s_warehouse"]),
			("M-G-18KT", "EMP-1 RM - GK"),
		)
		self.assertEqual(
			(
				t_receive["s_warehouse"],
				t_receive["t_warehouse"],
				t_receive["inventory_type"],
				t_receive["batch_no"],
			),
			(None, "EMP-1 RM - GK", "Regular Stock", None),
		)


class TestWhitelisted(_Base):
	def test_get_warehouse_returns_employee_and_department_warehouses(self):
		def answer(*args, **kwargs):
			if args[:1] == ("Warehouse",):
				return "EMP WH" if "employee" in args[1] else "DEPT WH"
			return _PASS

		with patch.object(
			frappe, "get_value", side_effect=_forwarding(_real_get_value, answer)
		) as gv:
			self.assertEqual(_doc().get_warehouse(), ["EMP WH", "DEPT WH"])
		self.assertEqual(
			gv.call_args_list[0].args[1],
			{
				"disabled": 0,
				"company": "GK",
				"employee": "EMP-1",
				"warehouse_type": "Manufacturing",
			},
		)

	def test_get_selected_batch_qty(self):
		with patch.object(
			frappe,
			"get_value",
			side_effect=_forwarding(
				_real_get_value,
				lambda *a, **k: 4.5
				if a[:3] == ("Batch", "B-1", "batch_qty")
				else _PASS,
			),
		):
			self.assertEqual(sm.get_selected_batch_qty("B-1"), 4.5)
