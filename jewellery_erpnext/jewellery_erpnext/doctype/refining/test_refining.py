# Copyright (c) 2023, Nirali and Contributors
# See license.txt

"""Tests for Refining: validate (weights, loss, allocation), dust receive routing, the
refining Stock Entry it submits, and the dust allocation helpers.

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
from frappe.utils import flt

from jewellery_erpnext.jewellery_erpnext.doctype.refining import refining as rf

_PASS = object()
_real_get_doc = frappe.get_doc
_real_new_doc = frappe.new_doc
_real_get_system_settings = frappe.get_system_settings


def _real_db(method):
	def run(*args, **kwargs):
		return getattr(type(frappe.local.db), method)(frappe.local.db, *args, **kwargs)

	return run


def _forwarding(real, answer):
	def fake(*args, **kwargs):
		out = answer(*args, **kwargs)
		return real(*args, **kwargs) if out is _PASS else out

	return fake


def _system_settings(key=None, *args, **kwargs):
	if key == "rounding_method":
		return "Banker's Rounding"
	if key == "time_zone":
		return "Asia/Kolkata"
	return _real_get_system_settings(key, *args, **kwargs)


class _Doc(SimpleNamespace):
	"""Fake Refining running the REAL controller methods."""

	validate = rf.Refining.validate
	on_submit = rf.Refining.on_submit
	set_gross_pure_weight = rf.Refining.set_gross_pure_weight
	set_fine_weight = rf.Refining.set_fine_weight
	create_dust_receive_entry = rf.Refining.create_dust_receive_entry


def _doc(**fields):
	values = {
		"name": "REF-0001",
		"company": "GK",
		"refining_type": "Parent Manufacturing Order",
		"refining_department": "Refining - GK",
		"refining_warehouse": "Refining WH - GK",
		"department": "Casting - GK",
		"employee": None,
		"multiple_department": 0,
		"multiple_operation": 0,
		"manufacturing_work_order": [],
		"refining_serial_no_detail": [],
		"refined_gold": [],
		"recovered_diamond": [],
		"recovered_gemstone": [],
		"refining_department_detail": [],
		"refining_operation_detail": [],
		"dust_received": 0,
		"stock_entry": None,
		"metal_purity": "91.8",
		"fine_weight": 10.0,
		"date_from": "2026-11-01",
		"date_to": "2026-11-30",
	}
	values.update(fields)
	return _Doc(**values)


R = SimpleNamespace


class _FakeSE:
	def __init__(self, payload):
		self.payload = payload
		self.items = []
		self.name = "SE-REF-0001"
		self.saved = self.submitted = False

	def append(self, table, row):
		self.items.append(row)

	def save(self):
		self.saved = True

	def submit(self):
		self.submitted = True


class _Base(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def setUp(self):
		super().setUp()
		self._start(
			patch.object(frappe, "get_system_settings", side_effect=_system_settings)
		)
		self.assertEqual(flt(1.0, 3), 1.0, "rounding settings not pinned")

	def _start(self, patcher):
		mock = patcher.start()
		self.addCleanup(patcher.stop)
		return mock


# ---------------------------------------------------------------------------
# validate
# ---------------------------------------------------------------------------


class TestValidate(_Base):
	def test_pmo_weights_and_loss(self):
		doc = _doc(
			manufacturing_work_order=[
				R(metal_weight=6.0),
				R(metal_weight=None),
				R(metal_weight=4.0),
			],
			refined_gold=[R(pure_weight=7.5), R(pure_weight=2.0)],
		)
		doc.validate()
		self.assertEqual(
			(doc.gross_pure_weight, doc.refined_fine_weight, doc.refining_loss),
			(10.0, 9.5, 0.5),
		)

	def test_serial_number_gross_weight_comes_from_serial_rows(self):
		doc = _doc(
			refining_type="Serial Number",
			refining_serial_no_detail=[R(pure_weight=3.0), R(pure_weight=1.5)],
			manufacturing_work_order=[R(metal_weight=99)],
		)
		doc.validate()
		self.assertEqual(doc.gross_pure_weight, 4.5)

	def test_other_types_have_no_gross_pure_weight(self):
		doc = _doc(
			refining_type="Re-Refining Material",
			manufacturing_work_order=[R(metal_weight=5)],
		)
		doc.validate()
		self.assertEqual(doc.gross_pure_weight, 0)

	def test_refining_department_is_required(self):
		with self.assertRaisesRegex(ValidationError, "Refining Department"):
			_doc(refining_department=None).validate()

	def test_recovery_cannot_be_both_multi_department_and_multi_operation(self):
		with self.assertRaisesRegex(ValidationError, "any one"):
			_doc(
				refining_type="Recovery Material",
				multiple_department=1,
				multiple_operation=1,
			).validate()

	def test_recovery_department_ratios_must_total_100(self):
		doc = _doc(
			refining_type="Recovery Material",
			multiple_department=1,
			refining_department_detail=[R(ratio=60), R(ratio=30)],
		)
		with self.assertRaisesRegex(ValidationError, "Ratio Should be 100%"):
			doc.validate()
		doc.refining_department_detail.append(R(ratio=10))
		doc.validate()

	def test_recovery_operation_ratios_must_total_100(self):
		doc = _doc(
			refining_type="Recovery Material",
			multiple_operation=1,
			refining_operation_detail=[R(ratio=None), R(ratio=50)],
		)
		with self.assertRaisesRegex(ValidationError, "Ratio Should be 100%"):
			doc.validate()

	def test_submit_creates_the_refining_entry(self):
		with patch.object(rf, "create_refining_entry") as create:
			doc = _doc()
			doc.on_submit()
		create.assert_called_once_with(doc)


# ---------------------------------------------------------------------------
# create_dust_receive_entry routing
# ---------------------------------------------------------------------------


class TestDustReceiveRouting(_Base):
	def setUp(self):
		super().setUp()
		self.order = MagicMock()
		self.order.receipt.return_value = "MR-SE"
		self._start(
			patch.object(rf, "dust_receipt_entry", side_effect=self.order.receipt)
		)
		self._start(
			patch.object(
				rf, "test_create_transfer_entry", side_effect=self.order.transfer
			)
		)

	def _calls(self):
		return [(c[0], c.args[1:]) for c in self.order.mock_calls]

	def test_single_department(self):
		self.assertEqual(_doc().create_dust_receive_entry(), 1)
		self.assertEqual(
			self._calls(),
			[
				("receipt", ("single",)),
				("transfer", ("refining_department_detail", "MR-SE")),
			],
		)

	def test_single_employee(self):
		_doc(department=None, employee="EMP-1").create_dust_receive_entry()
		self.assertEqual(self._calls()[0], ("receipt", ("single",)))

	def test_single_needs_department_or_employee(self):
		with self.assertRaisesRegex(ValidationError, "Department or Employee"):
			_doc(department=None).create_dust_receive_entry()
		self.assertEqual(self.order.mock_calls, [])

	def test_multi_department(self):
		_doc(
			multiple_department=1, refining_department_detail=[R()]
		).create_dust_receive_entry()
		self.assertEqual(
			self._calls(),
			[
				("receipt", ("refining_department_detail",)),
				("transfer", ("refining_department_detail", "MR-SE")),
			],
		)

	def test_multi_department_needs_rows(self):
		with self.assertRaisesRegex(ValidationError, "Department Detail Is Empty"):
			_doc(multiple_department=1).create_dust_receive_entry()

	def test_multi_operation(self):
		_doc(multiple_operation=1).create_dust_receive_entry()
		self.assertEqual(
			self._calls(),
			[
				("receipt", ("refining_operation_detail",)),
				("transfer", ("refining_operation_detail", "MR-SE")),
			],
		)


# ---------------------------------------------------------------------------
# create_refining_entry
# ---------------------------------------------------------------------------


class TestCreateRefiningEntry(_Base):
	def setUp(self):
		super().setUp()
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
			patch(
				"frappe.db.get_value",
				side_effect=_forwarding(
					_real_db("get_value"),
					lambda *a, **k: "Refining WH - GK"
					if a[:1] == ("Warehouse",)
					else _PASS,
				),
			)
		)
		self.stock = {
			"MOP-1": [
				frappe._dict(
					item_code="M-G-22KT",
					qty=5.0,
					uom="Gram",
					batch_no="B1",
					serial_no=None,
				)
			]
		}
		self._start(
			patch.object(
				rf,
				"get_stock_entries_against_mfg_operation",
				side_effect=lambda mop: self.stock.get(mop, []),
			)
		)
		self._start(patch.object(frappe, "msgprint"))

	def _se(self):
		self.assertEqual(len(self.built), 1)
		return self.built[0]

	def test_pmo_consumes_operation_stock_and_produces_recovered_items(self):
		doc = _doc(
			manufacturing_work_order=[R(manufacturing_operation="MOP-1")],
			refined_gold=[R(item_code="M-G-24KT", refining_gold_weight=4.6)],
			recovered_diamond=[R(item="D-RND", weight=0.2, pcs=4)],
		)
		rf.create_refining_entry(doc)
		se = self._se()
		self.assertEqual(
			{
				k: se.payload[k]
				for k in ("stock_entry_type", "custom_refining", "auto_created")
			},
			{
				"stock_entry_type": "Repack",
				"custom_refining": "REF-0001",
				"auto_created": 1,
			},
		)
		consume, diamond, metal = se.items
		self.assertEqual(
			(
				consume["item_code"],
				consume["qty"],
				consume["batch_no"],
				consume["s_warehouse"],
			),
			("M-G-22KT", 5.0, "B1", "Refining WH - GK"),
		)
		self.assertEqual(
			(diamond["item_code"], diamond["qty"], diamond["pcs"]), ("D-RND", 0.2, 4)
		)
		self.assertEqual(
			(metal["item_code"], metal["qty"], metal["t_warehouse"]),
			("M-G-24KT", 4.6, "Refining WH - GK"),
		)
		self.assertTrue(se.saved and se.submitted)
		self.assertEqual(doc.stock_entry, "SE-REF-0001")

	def test_pmo_operation_without_stock_blocks(self):
		doc = _doc(manufacturing_work_order=[R(manufacturing_operation="MOP-EMPTY")])
		with self.assertRaisesRegex(ValidationError, "No stock entry against"):
			rf.create_refining_entry(doc)

	def test_nothing_recovered_blocks(self):
		doc = _doc(manufacturing_work_order=[R(manufacturing_operation="MOP-1")])
		with self.assertRaisesRegex(ValidationError, "at Least 1 item"):
			rf.create_refining_entry(doc)
		self.assertFalse(self.built[0].saved)

	def test_serial_numbers_are_consumed_one_each(self):
		doc = _doc(
			refining_type="Serial Number",
			refining_serial_no_detail=[
				R(item_code="RING-1", gross_weight=5.5, serial_number="SN-1")
			],
			refined_gold=[R(item_code="M-G-24KT", refining_gold_weight=3.0)],
		)
		rf.create_refining_entry(doc)
		serial = self._se().items[0]
		self.assertEqual(
			(
				serial["item_code"],
				serial["qty"],
				serial["serial_no"],
				serial["gross_weight"],
			),
			("RING-1", 1, "SN-1", 5.5),
		)

	def test_recovery_material_needs_dust_received(self):
		with self.assertRaisesRegex(ValidationError, "Dust Not Received"):
			rf.create_refining_entry(_doc(refining_type="Recovery Material"))

	def test_recovery_material_copies_the_transfer_entry(self):
		with patch.object(rf, "copy_enter_stock_row") as copy_rows:
			doc = _doc(
				refining_type="Recovery Material",
				dust_received=1,
				stock_entry="SE-TRF-1",
			)
			rf.create_refining_entry(doc)
		copy_rows.assert_called_once_with(doc, self._se(), "SE-TRF-1")

	def test_re_refining_moves_dust_to_refined_item(self):
		with patch.object(rf, "enter_stock_row") as enter_rows:
			doc = _doc(refining_type="Re-Refining Material")
			rf.create_refining_entry(doc)
		enter_rows.assert_called_once_with(doc, self._se())


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


class TestHelpers(_Base):
	def test_check_allocation(self):
		rf.check_allocation(_doc(), [R(ratio=25), R(ratio=75)])
		with self.assertRaises(ValidationError):
			rf.check_allocation(_doc(), [R(ratio=25)])

	def test_over_allocation_blocks(self):
		with self.assertRaisesRegex(ValidationError, "Ratio Should be 100%"):
			rf.check_allocation(_doc(), [R(ratio=60), R(ratio=50)])

	def test_enter_stock_row_consumes_dust_and_produces_refined_metal(self):
		se = _FakeSE({})
		rf.enter_stock_row(
			_doc(
				refined_gold=[
					R(
						item_code="M-G-24KT",
						dust_item="DUST",
						dust_weight=12.0,
						refining_gold_weight=9.0,
					)
				]
			),
			se,
		)
		dust, metal = se.items
		self.assertEqual(
			(dust["item_code"], dust["qty"], dust["s_warehouse"]),
			("DUST", 12.0, "Refining WH - GK"),
		)
		self.assertEqual(
			(metal["item_code"], metal["qty"], metal["t_warehouse"]),
			("M-G-24KT", 9.0, "Refining WH - GK"),
		)

	def test_enter_stock_row_needs_both_items(self):
		with self.assertRaisesRegex(ValidationError, "add item code"):
			rf.enter_stock_row(
				_doc(refined_gold=[R(item_code=None, dust_item="DUST")]), _FakeSE({})
			)

	def test_department_dust_is_split_by_ratio(self):
		se = _FakeSE({})
		with patch(
			"frappe.db.get_value",
			side_effect=_forwarding(
				_real_db("get_value"),
				lambda *a, **k: "Casting WH" if a[:1] == ("Warehouse",) else _PASS,
			),
		):
			rf.allocate_dust_department_wise(
				_doc(refined_gold=[R(dust_item="DUST", dust_weight=20.0)]),
				R(department="Casting - GK", ratio=25),
				se,
				"mr",
			)
		self.assertEqual(
			se.items,
			[
				{
					"item_code": "DUST",
					"qty": 5.0,
					"inventory_type": "Regular Stock",
					"t_warehouse": "Casting WH",
				}
			],
		)

	def test_employee_dust_is_split_by_net_weight(self):
		ops = [
			frappe._dict(employee="EMP-1", net_wt=3.0),
			frappe._dict(employee="EMP-2", net_wt=1.0),
		]
		se = _FakeSE({})
		with patch("frappe.db.get_list", return_value=ops), patch(
			"frappe.db.get_value",
			side_effect=_forwarding(
				_real_db("get_value"),
				lambda *a, **k: f"{a[1]['employee']} WH"
				if a[:1] == ("Warehouse",)
				else _PASS,
			),
		):
			rf.allocate_dust_employee_wise_operations(
				_doc(refined_gold=[R(dust_item="DUST", dust_weight=10.0)]),
				R(operation="Filing", ratio=50),
				se,
				"mr",
			)
		self.assertEqual(
			[(r["t_warehouse"], r["qty"]) for r in se.items],
			[("EMP-1 WH", 3.75), ("EMP-2 WH", 1.25)],
		)

	def test_no_operations_in_period_blocks(self):
		with patch("frappe.db.get_list", return_value=[]):
			with self.assertRaisesRegex(ValidationError, "No operations found"):
				rf.allocate_dust_employee_wise_operations(
					_doc(), R(operation="Filing", ratio=100), _FakeSE({}), "mr"
				)

	def test_employee_without_warehouse_blocks(self):
		with patch(
			"frappe.db.get_list",
			return_value=[frappe._dict(employee="EMP-9", net_wt=1.0)],
		), patch(
			"frappe.db.get_value",
			side_effect=_forwarding(
				_real_db("get_value"),
				lambda *a, **k: None if a[:1] == ("Warehouse",) else _PASS,
			),
		):
			with self.assertRaisesRegex(ValidationError, "EMP-9"):
				rf.allocate_dust_employee_wise_operations(
					_doc(refined_gold=[R(dust_item="DUST", dust_weight=1.0)]),
					R(operation="Filing", ratio=100),
					_FakeSE({}),
					"mr",
				)

	def test_item_based_on_purity_guards(self):
		with self.assertRaisesRegex(ValidationError, "Metal Purity"):
			rf.get_item_based_on_purity(_doc(metal_purity=None))
		with self.assertRaisesRegex(ValidationError, "Greater Than 0"):
			rf.get_item_based_on_purity(_doc(fine_weight=0))

	def test_item_based_on_purity_falls_back_and_persists(self):
		with patch(
			"frappe.db.get_value",
			side_effect=_forwarding(
				_real_db("get_value"),
				lambda *a, **k: "22KT" if a[:1] == ("Attribute Value",) else _PASS,
			),
		), patch.object(
			rf, "_get_item_from_attribute", return_value=None
		) as lookup, patch(
			"frappe.db.set_value",
			side_effect=_forwarding(
				_real_db("set_value"),
				lambda *a, **k: None if a[:1] == ("Refining",) else _PASS,
			),
		) as set_value:
			self.assertEqual(rf.get_item_based_on_purity(_doc()), "Refined Gold - Test")
		lookup.assert_called_once_with("Gold", "22KT", "91.8", "Yellow")
		set_value.assert_called_once_with(
			"Refining", "REF-0001", "recovered_item", "Refined Gold - Test"
		)

	def test_get_manufacturing_operations_appends_the_operation(self):
		target = MagicMock()
		with patch(
			"frappe.db.get_value",
			side_effect=_forwarding(
				_real_db("get_value"),
				lambda *a, **k: {
					"metal_type": "Gold",
					"manufacturing_order": "PMO-1",
					"gross_wt": 5,
					"manufacturing_work_order": "MWO-1",
				}
				if a[:1] == ("Manufacturing Operation",)
				else _PASS,
			),
		), patch.object(
			frappe,
			"get_doc",
			side_effect=_forwarding(
				_real_get_doc,
				lambda *a, **k: target if a and isinstance(a[0], dict) else _PASS,
			),
		):
			self.assertIs(
				rf.get_manufacturing_operations("MOP-1", '{"doctype": "Refining"}'),
				target,
			)
		target.append.assert_called_once_with(
			"manufacturing_work_order",
			{
				"manufacturing_operation": "MOP-1",
				"manufacturing_work_order": "MWO-1",
				"metal_type": "Gold",
				"parent_manufacturing_work_order": "PMO-1",
			},
		)
