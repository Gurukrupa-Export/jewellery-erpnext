# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""Tests for the Stock Entry lifecycle doc-event hooks and the CustomStockEntry override.

Pure-logic (one exception, named below): every DB access is patched, docs are
SimpleNamespace fakes. Covers the wired, previously-untested hook entry-points:

* doc_events/stock_entry.py: before_validate orchestration, validate_ir, validate_mop_is_current,
  validate_material_request_warehouses, validate_main_slip_warehouse,
  validate_duplicate_batches, before_submit, onsubmit dispatch, on_cancel,
  on_update_after_submit, prelock_bins / prelock_bins_on_cancel
* customization/stock_entry/stock_entry.py: CustomStockEntry.update_batches,
  validate_with_material_request, and the before_validate guard chain
* se_utils / inventory_utils guards invoked by that chain
* customer_subcontracting.batch_rename.create_parent_batches (SE before_submit)

Work order <-> operation link integrity (doc_events/mwo_mop_link.py): the
validate_mwo_mop_consistency hook and the creates_mwo_reservation gate it shares with
onsubmit, set_manufacturing_refs' pointer guard, and the Employee IR injection entries
(main_slip_inject) booked to the operation's owner. TestMwoMopLinkAgainstRealRows is the
one DB-backed class: real rows written with db_insert, nothing saved through a controller.

Already covered elsewhere (see plan): validate_pcs, get_fifo_batches, validate_items,
sync_mop_log_for_stock_entry, stock_reservation_entry_for_mwo, set_basic_rate,
validate_sample_goods_not_consumed, create_child_batches, create_subcontracting_log.
"""

from contextlib import ExitStack
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import cstr

from jewellery_erpnext import hooks as app_hooks
from jewellery_erpnext.customer_subcontracting import batch_rename
from jewellery_erpnext.customer_subcontracting.doctype.subcontracting_settings import (
	subcontracting_settings as cg_settings,
)
from jewellery_erpnext.jewellery_erpnext.customization.stock_entry import (
	stock_entry as cse_mod,
)
from jewellery_erpnext.jewellery_erpnext.customization.stock_entry.doc_events import (
	inventory_utils as iu,
)
from jewellery_erpnext.jewellery_erpnext.customization.stock_entry.doc_events import (
	se_utils,
)
from jewellery_erpnext.jewellery_erpnext.doc_events import mwo_mop_link
from jewellery_erpnext.jewellery_erpnext.doc_events import stock_entry as se_events
from jewellery_erpnext.jewellery_erpnext.doc_events.mwo_mop_link import MWOMOPLinkError
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events import (
	main_slip_inject as msi,
)

from . import customer_gold_purity_fixtures as cg_purity


class _Doc(SimpleNamespace):
	"""SimpleNamespace with Frappe-style ``.get()``."""

	def get(self, key, default=None):
		return getattr(self, key, default)


class _Row(_Doc):
	"""Stock Entry Detail row.

	A plain object (NOT ``frappe._dict``) on purpose: the ``row.__dict__``-clone path in
	CustomStockEntry.update_batches iterates instance attrs, which a dict subclass breaks.
	"""


def _bare_cse(**attrs):
	"""Bypass ``Document.__init__`` — only exercise the override branch logic.

	Same pattern as ``_bare_sre`` in test_stock_reservation_entry_mwo.py.
	"""
	obj = cse_mod.CustomStockEntry.__new__(cse_mod.CustomStockEntry)
	obj.appended = []
	for k, v in attrs.items():
		setattr(obj, k, v)
	obj.get = lambda key, default=None: getattr(obj, key, default)
	obj.append = lambda field, row: obj.appended.append(row)
	obj.db_update = MagicMock()
	return obj


def _mr_row(
	material_request="MR-1",
	material_request_item="MRI-1",
	s_warehouse=None,
	t_warehouse=None,
	idx=1,
):
	return _Row(
		material_request=material_request,
		material_request_item=material_request_item,
		s_warehouse=s_warehouse,
		t_warehouse=t_warehouse,
		idx=idx,
	)


def _capture_throw(callable_fn, *args, **kwargs):
	"""Run callable_fn with ``frappe.throw`` patched to raise RuntimeError.

	Returns ``(raised: bool, throw_mock)`` so tests can inspect ``throw.call_args[0][0]``.
	"""
	with patch.object(se_events.frappe, "throw", side_effect=RuntimeError) as throw:
		raised = False
		try:
			callable_fn(*args, **kwargs)
		except RuntimeError:
			raised = True
	return raised, throw


def _run_mapped(fn, source, target):
	"""Run a get_mapped_doc-based mapper under a capturing mock.

	The production mappers call ``frappe.get_mapped_doc(...)``, which drives the
	per-doctype ``map_dict`` / ``postprocess`` closures. This fakes that call,
	records the closures it receives, and invokes ``postprocess(source, tgt_doc)``
	the way the mapper does. Returns ``(result, {"map_dict": ..., "postprocess": ...})``.
	"""
	mapped_kwargs = {}

	def _gmd(src_doctype, src_name, map_dict, tgt_doc, postprocess):
		mapped_kwargs["map_dict"] = map_dict
		mapped_kwargs["postprocess"] = postprocess
		postprocess(source, tgt_doc)
		return tgt_doc

	with patch.object(se_events, "get_mapped_doc", side_effect=_gmd):
		res = fn("SE-1", target)
	return res, mapped_kwargs


def _query_mock(side_effect=None):
	"""A chained qb query mock: every builder method returns the query itself.

	``frappe.qb.from_(...)`` chains select/where/join/groupby calls that each
	return the query object. ``run()`` yields the row sets — pass ``side_effect``
	to return a different set per call, or set ``mock.run.return_value`` after.
	"""
	query = MagicMock()
	query.left_join.return_value = query
	query.inner_join.return_value = query
	query.on.return_value = query
	query.select.return_value = query
	query.where.return_value = query
	query.groupby.return_value = query
	query.as_.return_value = query
	if side_effect is not None:
		query.run.side_effect = side_effect
	return query


class _StockEntryTestCase(IntegrationTestCase):
	"""House-pattern base: no DB fixtures; setUpClass is a deliberate no-op."""

	@classmethod
	def setUpClass(cls):
		pass


# -------------------------------------------------------------------------- validate_ir
class TestValidateIr(_StockEntryTestCase):
	def _run(self, se, dept_rows=(), emp_rows=()):
		def _get_all(doctype, **kwargs):
			if doctype == "Department IR Operation":
				return list(dept_rows)
			if doctype == "Employee IR Operation":
				return list(emp_rows)
			return []

		with patch.object(se_events.frappe, "get_all", side_effect=_get_all) as get_all:
			raised, throw = _capture_throw(se_events.validate_ir, se)
		return get_all, throw, raised

	def _se(self, **extra):
		defaults = {
			"auto_created": 0,
			"stock_entry_type": "Material Transfer (WORK ORDER)",
			"manufacturing_work_order": "MWO-1",
		}
		defaults.update(extra)
		return _Doc(**defaults)

	def test_draft_department_ir_throws(self):
		get_all, throw, raised = self._run(self._se(), dept_rows=[{"parent": "IR-1"}])
		self.assertTrue(raised)
		msg = throw.call_args[0][0]
		self.assertIn("MWO-1", msg)
		self.assertIn("IR-1", msg)

	def test_draft_employee_ir_throws(self):
		get_all, throw, raised = self._run(self._se(), emp_rows=[{"parent": "IR-2"}])
		self.assertTrue(raised)
		msg = throw.call_args[0][0]
		self.assertIn("MWO-1", msg)
		self.assertIn("IR-2", msg)

	def test_no_draft_rows_passes(self):
		get_all, throw, raised = self._run(self._se())
		self.assertFalse(raised)
		# both Department and Employee lookups were issued
		self.assertEqual(get_all.call_count, 2)

	def test_queries_only_draft_ir(self):
		# Non-draft IRs are excluded by the query filter, not inspected post-hoc:
		# both lookups must carry docstatus=0.
		get_all, _throw, raised = self._run(self._se())
		self.assertFalse(raised)
		self.assertEqual(get_all.call_count, 2)
		for call in get_all.call_args_list:
			self.assertEqual(call.kwargs["filters"]["docstatus"], 0)

	def test_throws_on_any_returned_row_trusts_filter(self):
		# The hook never re-inspects docstatus: draft-exclusion is entirely the
		# query filter's job (asserted in test_queries_only_draft_ir). A row that
		# slips past the filter blocks regardless of its docstatus.
		_get_all, throw, raised = self._run(
			self._se(), dept_rows=[{"parent": "IR-1", "docstatus": 1}]
		)
		self.assertTrue(raised)
		self.assertIn("IR-1", throw.call_args[0][0])

	def test_auto_created_skips_queries(self):
		get_all, _throw, raised = self._run(self._se(auto_created=1))
		self.assertFalse(raised)
		get_all.assert_not_called()

	def test_non_work_order_type_skips_queries(self):
		get_all, _throw, raised = self._run(self._se(stock_entry_type="Material Issue"))
		self.assertFalse(raised)
		get_all.assert_not_called()

	def test_missing_work_order_skips_queries(self):
		get_all, _throw, raised = self._run(self._se(manufacturing_work_order=None))
		self.assertFalse(raised)
		get_all.assert_not_called()


# -------------------------------------------------------------- validate_mop_is_current
class TestValidateMopIsCurrent(_StockEntryTestCase):
	def _run(self, se, mops=None, mwos=None):
		maps = {
			"Manufacturing Operation": mops or {},
			"Manufacturing Work Order": mwos or {},
		}
		with patch.object(
			se_events,
			"bulk_map",
			side_effect=lambda doctype, names, fields: maps[doctype],
		) as bulk_map:
			raised, throw = _capture_throw(se_events.validate_mop_is_current, se)
		return bulk_map, throw, raised

	def _se(self, *mops, **extra):
		rows = [_Row(idx=i, manufacturing_operation=m) for i, m in enumerate(mops, 1)]
		return _Doc(auto_created=extra.get("auto_created", 0), items=rows)

	def _mop(self, status="WIP", mwo="MWO-1"):
		return frappe._dict(status=status, manufacturing_work_order=mwo)

	def _mwo(self, current):
		return {"MWO-1": frappe._dict(manufacturing_operation=current)}

	def test_current_active_mop_passes(self):
		_bm, _throw, raised = self._run(
			self._se("MOP-2"), mops={"MOP-2": self._mop()}, mwos=self._mwo("MOP-2")
		)
		self.assertFalse(raised)

	def test_superseded_mop_throws_naming_current(self):
		# MAT-STE-48359: the receive finished MOP-1 and repointed the MWO at MOP-2
		# before the draft Stock Entry against MOP-1 was submitted.
		_bm, throw, raised = self._run(
			self._se("MOP-1"),
			mops={"MOP-1": self._mop(status="Finished")},
			mwos=self._mwo("MOP-2"),
		)
		self.assertTrue(raised)
		msg = throw.call_args[0][0]
		self.assertIn("MOP-1", msg)
		self.assertIn("MOP-2", msg)
		self.assertIn("MWO-1", msg)

	def test_superseded_but_not_finished_throws(self):
		# A forked twin MOP the MWO no longer points at is just as stranded.
		_bm, throw, raised = self._run(
			self._se("MOP-1"), mops={"MOP-1": self._mop()}, mwos=self._mwo("MOP-2")
		)
		self.assertTrue(raised)
		self.assertIn("MOP-2", throw.call_args[0][0])

	def test_finished_current_mop_throws(self):
		_bm, throw, raised = self._run(
			self._se("MOP-2"),
			mops={"MOP-2": self._mop(status="Finished")},
			mwos=self._mwo("MOP-2"),
		)
		self.assertTrue(raised)
		msg = throw.call_args[0][0]
		self.assertIn("MOP-2", msg)
		self.assertIn("Finished", msg)

	def test_finished_mop_without_pointer_throws(self):
		_bm, _throw, raised = self._run(
			self._se("MOP-1"), mops={"MOP-1": self._mop(status="Finished")}
		)
		self.assertTrue(raised)

	def test_active_mop_without_pointer_passes(self):
		_bm, _throw, raised = self._run(self._se("MOP-1"), mops={"MOP-1": self._mop()})
		self.assertFalse(raised)

	def test_throw_names_offending_row(self):
		_bm, throw, raised = self._run(
			self._se("MOP-2", "MOP-1"),
			mops={"MOP-2": self._mop(), "MOP-1": self._mop(status="Finished")},
			mwos=self._mwo("MOP-2"),
		)
		self.assertTrue(raised)
		self.assertIn("Row #2", throw.call_args[0][0])

	def test_unknown_mop_skipped(self):
		_bm, _throw, raised = self._run(self._se("MOP-X"))
		self.assertFalse(raised)

	def test_auto_created_skips_queries(self):
		bulk_map, _throw, raised = self._run(self._se("MOP-1", auto_created=1))
		self.assertFalse(raised)
		bulk_map.assert_not_called()

	def test_rows_without_mop_skip_queries(self):
		bulk_map, _throw, raised = self._run(self._se(None))
		self.assertFalse(raised)
		bulk_map.assert_not_called()


# ------------------------------------------------- validate_material_request_warehouses
class TestValidateMaterialRequestWarehouses(_StockEntryTestCase):
	def _run(
		self,
		se,
		mr_item_map,
		mr_type_map,
		transit_map=None,
	):
		transit_map = transit_map or {}

		def _bulk_map(doctype, names, fields):
			if doctype == "Material Request Item":
				return mr_item_map
			if doctype == "Material Request":
				return mr_type_map
			if doctype == "Warehouse":
				return transit_map
			raise AssertionError(f"unexpected bulk_map doctype {doctype}")

		with patch.object(se_events, "bulk_map", side_effect=_bulk_map) as bulk_map:
			raised, throw = _capture_throw(
				se_events.validate_material_request_warehouses, se, method=None
			)
		return bulk_map, throw, raised

	def _se(self, items=None, reference="MR-1"):
		return _Doc(custom_material_request_reference=reference, items=items or [])

	def test_no_mr_reference_short_circuits(self):
		se = self._se(reference=None, items=[_mr_row()])
		with patch.object(se_events, "bulk_map") as bulk_map:
			se_events.validate_material_request_warehouses(se, method=None)
		bulk_map.assert_not_called()

	def test_no_mr_rows_short_circuits(self):
		se = self._se(items=[_Row(material_request=None, material_request_item=None)])
		with patch.object(se_events, "bulk_map") as bulk_map:
			se_events.validate_material_request_warehouses(se, method=None)
		bulk_map.assert_not_called()

	def test_missing_mr_item_throws(self):
		se = self._se(items=[_mr_row()])
		_bm, throw, raised = self._run(se, {}, {})
		self.assertTrue(raised)
		self.assertIn("MRI-1", throw.call_args[0][0])

	def test_mr_item_from_other_request_throws(self):
		se = self._se(items=[_mr_row()])
		mr_item_map = {
			"MRI-1": frappe._dict(
				parent="MR-2", warehouse="WH-1", from_warehouse="WH-0"
			)
		}
		_bm, throw, raised = self._run(
			se,
			mr_item_map,
			{"MR-1": frappe._dict(material_request_type="Material Issue")},
		)
		self.assertTrue(raised)
		self.assertIn("MR-2", throw.call_args[0][0])

	def test_material_issue_source_mismatch_throws(self):
		se = self._se(items=[_mr_row(s_warehouse="WH-WRONG")])
		mr_item_map = {
			"MRI-1": frappe._dict(parent="MR-1", warehouse="WH-1", from_warehouse=None)
		}
		_bm, throw, raised = self._run(
			se,
			mr_item_map,
			{"MR-1": frappe._dict(material_request_type="Material Issue")},
		)
		self.assertTrue(raised)
		msg = throw.call_args[0][0]
		self.assertIn("Source Warehouse", msg)
		self.assertIn("WH-1", msg)
		self.assertIn("WH-WRONG", msg)

	def test_material_issue_matching_source_with_blank_target_passes(self):
		se = self._se(items=[_mr_row(s_warehouse="WH-1", t_warehouse=None)])
		mr_item_map = {
			"MRI-1": frappe._dict(parent="MR-1", warehouse="WH-1", from_warehouse=None)
		}
		_bm, throw, raised = self._run(
			se,
			mr_item_map,
			{"MR-1": frappe._dict(material_request_type="Material Issue")},
		)
		self.assertFalse(raised)

	def test_customer_provided_target_mismatch_throws(self):
		se = self._se(items=[_mr_row(s_warehouse=None, t_warehouse="WH-WRONG")])
		mr_item_map = {
			"MRI-1": frappe._dict(parent="MR-1", warehouse="WH-1", from_warehouse=None)
		}
		_bm, throw, raised = self._run(
			se,
			mr_item_map,
			{"MR-1": frappe._dict(material_request_type="Customer Provided")},
		)
		self.assertTrue(raised)
		self.assertIn("Target Warehouse", throw.call_args[0][0])

	def test_material_transfer_matching_passes(self):
		se = self._se(items=[_mr_row(s_warehouse="WH-0", t_warehouse="WH-1")])
		mr_item_map = {
			"MRI-1": frappe._dict(
				parent="MR-1", warehouse="WH-1", from_warehouse="WH-0"
			)
		}
		_bm, throw, raised = self._run(
			se,
			mr_item_map,
			{"MR-1": frappe._dict(material_request_type="Material Transfer")},
		)
		self.assertFalse(raised)

	def test_transit_warehouse_target_allowed(self):
		se = self._se(items=[_mr_row(s_warehouse="WH-0", t_warehouse="WH-T")])
		mr_item_map = {
			"MRI-1": frappe._dict(
				parent="MR-1", warehouse="WH-1", from_warehouse="WH-0"
			)
		}
		transit_map = {"WH-1": frappe._dict(default_in_transit_warehouse="WH-T")}
		_bm, throw, raised = self._run(
			se,
			mr_item_map,
			{"MR-1": frappe._dict(material_request_type="Material Transfer")},
			transit_map,
		)
		self.assertFalse(raised)

	def test_material_transfer_target_mismatch_throws(self):
		se = self._se(items=[_mr_row(s_warehouse="WH-0", t_warehouse="WH-WRONG")])
		mr_item_map = {
			"MRI-1": frappe._dict(
				parent="MR-1", warehouse="WH-1", from_warehouse="WH-0"
			)
		}
		_bm, throw, raised = self._run(
			se,
			mr_item_map,
			{"MR-1": frappe._dict(material_request_type="Material Transfer")},
		)
		self.assertTrue(raised)
		self.assertIn("Target Warehouse", throw.call_args[0][0])

	def test_throw_warehouse_mismatch_message_format(self):
		row = _mr_row(s_warehouse="WH-WRONG")
		row.material_request = "MR-9"
		raised, throw = _capture_throw(
			se_events._throw_warehouse_mismatch,
			row,
			"Source Warehouse",
			"WH-1",
			"WH-WRONG",
		)
		self.assertTrue(raised)
		msg = throw.call_args[0][0]
		self.assertIn("Row #1", msg)
		self.assertIn("Source Warehouse", msg)
		self.assertIn("WH-1", msg)
		self.assertIn("MR-9", msg)
		self.assertIn("WH-WRONG", msg)


# ------------------------------------------------------------- validate_main_slip_warehouse
class TestValidateMainSlipWarehouse(_StockEntryTestCase):
	def test_matching_main_slip_source_passes(self):
		doc = _Doc(
			auto_created=0,
			items=[_Row(main_slip="MSL-1", to_main_slip=None, s_warehouse="WH-1")],
		)
		with patch.object(se_events.frappe.db, "get_value", return_value="WH-1") as gv:
			se_events.validate_main_slip_warehouse(doc)
		# auto_created=0 reads warehouse, then raw_material_warehouse
		self.assertEqual(gv.call_count, 2)

	def test_auto_created_reads_plain_warehouse(self):
		doc = _Doc(
			auto_created=1,
			items=[_Row(main_slip="MSL-1", to_main_slip=None, s_warehouse="WH-1")],
		)
		with patch.object(se_events.frappe.db, "get_value", return_value="WH-1") as gv:
			se_events.validate_main_slip_warehouse(doc)
		gv.assert_called_once_with("Main Slip", "MSL-1", "warehouse")

	def test_main_slip_source_mismatch_throws(self):
		doc = _Doc(
			auto_created=0,
			items=[_Row(main_slip="MSL-1", to_main_slip=None, s_warehouse="WH-WRONG")],
		)
		with patch.object(se_events.frappe.db, "get_value", return_value="WH-1"):
			raised, throw = _capture_throw(se_events.validate_main_slip_warehouse, doc)
		self.assertTrue(raised)
		self.assertIn("MSL-1", throw.call_args[0][0])

	def test_to_main_slip_target_mismatch_throws(self):
		doc = _Doc(
			auto_created=0,
			items=[_Row(main_slip=None, to_main_slip="MSL-2", t_warehouse="WH-WRONG")],
		)
		with patch.object(se_events.frappe.db, "get_value", return_value="WH-2"):
			raised, throw = _capture_throw(se_events.validate_main_slip_warehouse, doc)
		self.assertTrue(raised)
		self.assertIn("MSL-2", throw.call_args[0][0])

	def test_row_without_main_slip_skipped(self):
		# Single-row case only: it cannot distinguish the source's ``return``
		# from a ``continue`` (both skip the only row).
		doc = _Doc(
			auto_created=0,
			items=[_Row(main_slip=None, to_main_slip=None, s_warehouse="WH-1")],
		)
		with patch.object(se_events.frappe.db, "get_value") as gv:
			se_events.validate_main_slip_warehouse(doc)
		gv.assert_not_called()

	def test_main_slip_without_warehouse_throws_for_source(self):
		# Main Slip carries no raw_material_warehouse; a source row with a
		# warehouse still mismatches (WH-1 != None) and must throw.
		doc = _Doc(
			auto_created=0,
			items=[_Row(main_slip="MSL-1", to_main_slip=None, s_warehouse="WH-1")],
		)
		with patch.object(se_events.frappe.db, "get_value", return_value=None):
			raised, throw = _capture_throw(se_events.validate_main_slip_warehouse, doc)
		self.assertTrue(raised)
		self.assertIn("MSL-1", throw.call_args[0][0])

	def test_main_slip_without_warehouse_passes_when_row_blank(self):
		doc = _Doc(
			auto_created=0,
			items=[_Row(main_slip="MSL-1", to_main_slip=None, s_warehouse=None)],
		)
		with patch.object(se_events.frappe.db, "get_value", return_value=None):
			raised, throw = _capture_throw(se_events.validate_main_slip_warehouse, doc)
		self.assertFalse(raised)

	def test_auto_created_without_warehouse_throws_for_target(self):
		doc = _Doc(
			auto_created=1,
			items=[_Row(main_slip=None, to_main_slip="MSL-2", t_warehouse="WH-2")],
		)
		with patch.object(se_events.frappe.db, "get_value", return_value=None):
			raised, throw = _capture_throw(se_events.validate_main_slip_warehouse, doc)
		self.assertTrue(raised)
		self.assertIn("MSL-2", throw.call_args[0][0])


# ------------------------------------------------------------ validate_duplicate_batches
class TestValidateDuplicateBatches(_StockEntryTestCase):
	def _entry(self, batch_no="B-1"):
		return _Doc(
			idx=1,
			item_code="M-G-18KT",
			batch_no=batch_no,
			manufacturing_operation="MOP-1",
		)

	def test_allowed_batch_passes_and_caches(self):
		batch_data = {}
		with patch.object(
			se_events.frappe, "get_all", return_value=["B-1", "B-2"]
		) as get_all:
			se_events.validate_duplicate_batches(self._entry(), batch_data)
		get_all.assert_called_once()
		self.assertEqual(batch_data, {("MOP-1", "M-G-18KT"): ["B-1", "B-2"]})

	def test_disallowed_batch_throws_with_allowed_list(self):
		batch_data = {}
		with patch.object(se_events.frappe, "get_all", return_value=["B-1"]):
			raised, throw = _capture_throw(
				se_events.validate_duplicate_batches,
				self._entry(batch_no="B-X"),
				batch_data,
			)
		self.assertTrue(raised)
		msg = throw.call_args[0][0]
		self.assertIn("B-X", msg)
		self.assertIn("MOP-1", msg)
		self.assertIn("B-1", msg)

	def test_cached_data_not_re_queried(self):
		batch_data = {("MOP-1", "M-G-18KT"): ["B-1"]}
		with patch.object(se_events.frappe, "get_all") as get_all:
			se_events.validate_duplicate_batches(self._entry(), batch_data)
		get_all.assert_not_called()


# ------------------------------------------------------------------------- before_submit
class TestBeforeSubmit(_StockEntryTestCase):
	def test_sets_posting_time_for_non_manufacture(self):
		se = _Doc(stock_entry_type="Material Transfer")
		with patch.object(
			se_events.frappe.utils, "nowtime", return_value="12:00:00.000000"
		):
			se_events.before_submit(se, method=None)
		self.assertEqual(se.posting_time, "12:00:00.000000")

	def test_keeps_posting_time_for_manufacture(self):
		se = _Doc(stock_entry_type="Manufacture", posting_time="10:00:00.000000")
		with patch.object(
			se_events.frappe.utils, "nowtime", return_value="12:00:00.000000"
		):
			se_events.before_submit(se, method=None)
		self.assertEqual(se.posting_time, "10:00:00.000000")


# ------------------------------------------------------------------ onsubmit dispatch
class TestOnSubmitDispatch(_StockEntryTestCase):
	def _patched(self, se, pc=None, configured=(), get_value_return=None):
		return (
			patch.object(se_events, "validate_items"),
			patch.object(
				se_events.frappe.db,
				"get_value",
				return_value=get_value_return,
			),
			patch.object(
				se_events.frappe.db,
				"get_all",
				return_value=list(configured),
			),
			patch.object(se_events, "stock_reservation_entry_for_mwo"),
			patch.object(se_events, "sync_mop_log_for_stock_entry"),
		)

	def test_product_certification_receive_skips_reservation(self):
		for service in ["Fire Assy Service", "XRF Services"]:
			se = _Doc(
				stock_entry_type="Material Issue",
				product_certification="PC-1",
				items=[],
			)
			ctx = self._patched(
				se,
				get_value_return=frappe._dict(service_type=service, type="Receive"),
			)
			with ctx[0], ctx[1], ctx[2] as get_all, ctx[3] as reserve, ctx[4] as sync:
				se_events.onsubmit(se, method=None)
			reserve.assert_not_called()
			sync.assert_not_called()
			get_all.assert_not_called()

	def test_product_certification_issue_proceeds(self):
		se = _Doc(
			stock_entry_type="Material Transfer",
			product_certification="PC-1",
			items=[],
		)
		ctx = self._patched(
			se,
			configured=["Material Transfer"],
			get_value_return=frappe._dict(service_type="XRF Services", type="Issue"),
		)
		with ctx[0], ctx[1], ctx[2], ctx[3] as reserve, ctx[4] as sync:
			se_events.onsubmit(se, method=None)
		reserve.assert_called_once_with(se)
		sync.assert_called_once_with(se)

	def test_configured_type_reserves(self):
		se = _Doc(
			stock_entry_type="Material Transfer", product_certification=None, items=[]
		)
		ctx = self._patched(se, configured=["Material Issue", "Material Transfer"])
		with ctx[0], ctx[1], ctx[2], ctx[3] as reserve, ctx[4] as sync:
			se_events.onsubmit(se, method=None)
		reserve.assert_called_once_with(se)
		sync.assert_called_once_with(se)

	def test_repack_without_mwo_skips(self):
		se = _Doc(
			stock_entry_type="Repack",
			product_certification=None,
			manufacturing_order=None,
			manufacturing_work_order=None,
			items=[],
		)
		ctx = self._patched(se, configured=["Repack"])
		with ctx[0], ctx[1], ctx[2], ctx[3] as reserve, ctx[4] as sync:
			se_events.onsubmit(se, method=None)
		reserve.assert_not_called()
		sync.assert_not_called()

	def test_type_not_in_config_skips(self):
		se = _Doc(
			stock_entry_type="Material Issue", product_certification=None, items=[]
		)
		ctx = self._patched(se, configured=["Material Transfer"])
		with ctx[0], ctx[1], ctx[2], ctx[3] as reserve, ctx[4] as sync:
			se_events.onsubmit(se, method=None)
		reserve.assert_not_called()
		sync.assert_not_called()


# ----------------------------------------------------------------------------- on_cancel
class TestOnCancel(_StockEntryTestCase):
	def test_calls_sync_cancelled_and_update_operation(self):
		se = _Doc(name="SE-1", items=[])
		with patch.object(
			se_events, "update_manufacturing_operation"
		) as upd, patch.object(se_events, "sync_mop_log_for_stock_entry") as sync:
			se_events.on_cancel(se, method=None)
		upd.assert_called_once_with(se, True)
		sync.assert_called_once_with(se, is_cancelled=True)


# ------------------------------------------------------------ on_update_after_submit
class TestOnUpdateAfterSubmit(_StockEntryTestCase):
	def test_submits_draft_subcontracting(self):
		se = _Doc(subcontracting="SUB-1")
		subcontracting_doc = MagicMock()
		with patch.object(
			se_events.frappe.db, "get_value", return_value=0
		), patch.object(
			se_events.frappe, "get_doc", return_value=subcontracting_doc
		) as get_doc:
			se_events.on_update_after_submit(se, method=None)
		get_doc.assert_called_once_with("Subcontracting", "SUB-1")
		subcontracting_doc.submit.assert_called_once_with()

	def test_no_submit_when_already_submitted(self):
		se = _Doc(subcontracting="SUB-1")
		with patch.object(
			se_events.frappe.db, "get_value", return_value=1
		), patch.object(se_events.frappe, "get_doc") as get_doc:
			se_events.on_update_after_submit(se, method=None)
		get_doc.assert_not_called()

	def test_no_submit_when_subcontracting_missing(self):
		# Ghost/deleted Subcontracting row: get_value returns None, which must not
		# match the docstatus==0 guard, so get_doc is never reached.
		se = _Doc(subcontracting="SUB-GHOST")
		with patch.object(
			se_events.frappe.db, "get_value", return_value=None
		), patch.object(se_events.frappe, "get_doc") as get_doc:
			se_events.on_update_after_submit(se, method=None)
		get_doc.assert_not_called()

	def test_no_subcontracting_noop(self):
		se = _Doc(subcontracting=None)
		with patch.object(se_events.frappe.db, "get_value") as gv, patch.object(
			se_events.frappe, "get_doc"
		) as get_doc:
			se_events.on_update_after_submit(se, method=None)
		gv.assert_not_called()
		get_doc.assert_not_called()


# -------------------------------------------------------------------- prelock_bins
class TestPrelockBins(_StockEntryTestCase):
	def _make_se(self):
		return _Doc(
			items=[
				_Row(item_code="I-1", s_warehouse="WH-1", t_warehouse="WH-2"),
				_Row(item_code="I-2", s_warehouse="WH-2", t_warehouse="WH-1"),
			]
		)

	def test_prelock_bins_preallocates_and_locks(self):
		se = self._make_se()
		with patch.object(
			se_events.frappe, "conf", frappe._dict(serialize_stock_submit_by_item=False)
		), patch.object(se_events, "lock_items") as lock_items, patch.object(
			se_events, "preallocate_series_for_docs"
		) as prealloc, patch.object(se_events, "lock_bins_for_rows") as lock_bins:
			se_events.prelock_bins(se, method=None)
		prealloc.assert_called_once_with(se)
		lock_bins.assert_called_once_with(se.items, "s_warehouse", "t_warehouse")
		lock_items.assert_not_called()

	def test_prelock_bins_serialize_by_item(self):
		se = self._make_se()
		with patch.object(
			se_events.frappe, "conf", frappe._dict(serialize_stock_submit_by_item=True)
		), patch.object(se_events, "lock_items") as lock_items, patch.object(
			se_events, "preallocate_series_for_docs"
		), patch.object(se_events, "lock_bins_for_rows"):
			se_events.prelock_bins(se, method=None)
		lock_items.assert_called_once_with(["I-1", "I-2"])

	def test_prelock_bins_on_cancel_only_locks(self):
		se = self._make_se()
		with patch.object(
			se_events, "preallocate_series_for_docs"
		) as prealloc, patch.object(se_events, "lock_bins_for_rows") as lock_bins:
			se_events.prelock_bins_on_cancel(se, method=None)
		prealloc.assert_not_called()
		lock_bins.assert_called_once_with(se.items, "s_warehouse", "t_warehouse")


# ----------------------------------------------------------------- before_validate
class TestBeforeValidate(_StockEntryTestCase):
	def setUp(self):
		"""Pin the Customer Gold flag OFF for this class.

		These cases patch ``frappe.db.get_value`` wholesale to steer the
		pure-quantity branch, and that patch is not selective.
		``_pure_qty_excluded_types`` calls ``is_customer_gold_enabled()``, which
		is the route by which the wholesale patch can reach code these tests are
		not about.

		THE ROUTE, corrected -- an earlier revision of this docstring got it wrong
		------------------------------------------------------------------------
		It said the flag "reads a Single through the SAME patched accessor" and so
		comes back truthy. That is not what happens, and the difference matters
		because it is one level deeper than stated::

		    is_customer_gold_enabled()
		      -> frappe.db.get_single_value(...)          database.py:878
		           -> frappe.qb.get_query("Singles")      :903  NOT patched -- query builder,
		                                                       not get_value, so the flag's own
		                                                       value is read correctly
		           -> frappe.get_meta(doctype)            :914  <- the contamination enters HERE
		                -> Document.load_from_db()
		                     -> frappe.db.get_value("DocType", ...)   PATCHED

		So the poisoned read is the **metadata** lookup, not the Singles lookup,
		and the symptom was::

		    AssertionError: 'Pure Gold Item' not found in
		                    'DocType Subcontracting Settings not found'

		WHY THAT NO LONGER REPRODUCES, and why the pin stays anyway
		----------------------------------------------------------
		Measured 2026-09-14: with this pin removed, ``TestBeforeValidate`` passes
		on both ``gk`` and ``cg-integration.test``, and so does the whole 208-test
		module. The failure was fixed at its source -- ``is_customer_gold_enabled``
		now catches ``frappe.DoesNotExistError`` as well as ``InvalidColumnName``
		and fails closed (see its own docstring), which swallows exactly this.

		The pin is kept regardless, and deliberately: without it these 14 tests
		would depend on a ``try/except`` in production code to mask a contaminated
		mock. Narrowing that except clause -- a reasonable future change -- would
		then break tests that have nothing to do with customer gold, and the
		breakage would look like a customer-gold regression. The pin states the
		intent locally instead. It is the narrow dependency boundary C03 asks for,
		not a workaround for a live bug.

		These cases are about pure-quantity arithmetic against the legacy
		exclusion list. The flag-ON branch has its own coverage in
		``TestPureQtyExcludedTypes`` below.
		"""
		patcher = patch.object(
			cg_settings, "is_customer_gold_enabled", return_value=False
		)
		patcher.start()
		self.addCleanup(patcher.stop)

	def _make_se(self, items, **extra):
		defaults = {
			"auto_created": 0,
			"docstatus": 0,
			"stock_entry_type": "Material Receipt",
			"purpose": "Material Receipt",
			"company": "GE",
			"main_slip": None,
			"to_main_slip": None,
			"manufacturing_order": None,
			"manufacturer": None,
			"items": items,
		}
		defaults.update(extra)
		se = _Doc(**defaults)
		se.update_batches = MagicMock()
		return se

	def _row(self, **extra):
		"""Build a row AND register the Item variant_of it implies.

		``before_validate`` no longer trusts ``row.custom_variant_of`` -- it re-derives it
		from the Item, because the posted value survives the submit transition unchecked
		(see the comment on ``item_map`` in ``doc_events/stock_entry.py``). So a test that
		says "this is an M row" now has to say it about the ITEM, which is what
		``_patched_pipeline``'s ``bulk_map`` stand-in reads. Registering it here keeps every
		case reading exactly as before.
		"""
		defaults = {
			"item_code": "M-G-18KT",
			"s_warehouse": None,
			"t_warehouse": "WH-1",
			"batch_no": None,
			"serial_no": None,
			"custom_variant_of": None,
			"manufacturing_operation": None,
			"inventory_type": None,
			"qty": 5,
		}
		defaults.update(extra)
		if not hasattr(self, "_variant_by_item"):
			self._variant_by_item = {}
		self._variant_by_item[defaults["item_code"]] = defaults.get("custom_variant_of")
		return _Row(**defaults)

	def _item_map(self, doctype, item_codes, fields):
		"""Stand-in for ``bulk_map("Item", codes, ["has_batch_no", "variant_of"])``."""
		registry = getattr(self, "_variant_by_item", {})
		return {
			code: {"has_batch_no": 0, "variant_of": registry.get(code)}
			for code in item_codes
		}

	def _patched_pipeline(self, **overrides):
		patches = {
			"validate_ir": patch.object(se_events, "validate_ir"),
			"validate_loss_ownership_carried": patch.object(
				se_events, "validate_loss_ownership_carried"
			),
			"validate_pcs": patch.object(se_events, "validate_pcs"),
			"get_receive_work_order_batch": patch.object(
				se_events, "get_receive_work_order_batch"
			),
			"validate_metal_properties": patch.object(
				se_events, "validate_metal_properties"
			),
			"allow_zero_valuation": patch.object(se_events, "allow_zero_valuation"),
			"validate_mop_is_current": patch.object(
				se_events, "validate_mop_is_current"
			),
			"bulk_map": patch.object(se_events, "bulk_map", side_effect=self._item_map),
			# flt() with a precision calls rounded() -> frappe.get_system_settings(
			# "rounding_method"), a real DB/cache read. Only the scaled-purity branch
			# of before_validate reaches it (flt((item_purity * qty) /
			# pure_item_purity, 3)); the equal-purity branch assigns row.qty directly
			# and never calls flt. On CI's disposable test_site that lookup raised, and
			# flt swallowed the exception into 0.0 (test_pure_qty_scaled_purity:
			# 0.0 != 6.0). Pin a valid method so the round is deterministic -- every
			# valid method yields the same result for the assertion.
			"get_system_settings": patch.object(
				se_events.frappe,
				"get_system_settings",
				return_value="Banker's Rounding (legacy)",
			),
		}
		patches.update(overrides)
		return patches

	def test_draft_runs_pipeline_and_defaults_inventory_type(self):
		row = self._row()
		se = self._make_se([row])
		ctx = self._patched_pipeline()
		with ctx["validate_ir"], ctx["validate_loss_ownership_carried"], ctx[
			"validate_pcs"
		] as validate_pcs, ctx["get_receive_work_order_batch"] as get_receive, ctx[
			"validate_metal_properties"
		] as vmp, ctx["allow_zero_valuation"] as azv, ctx["bulk_map"]:
			se_events.before_validate(se, method=None)
		se.update_batches.assert_called_once()
		validate_pcs.assert_called_once_with(se)
		get_receive.assert_not_called()
		vmp.assert_not_called()
		azv.assert_called_once_with(se)
		self.assertEqual(row.inventory_type, "Regular Stock")

	def test_batch_tracked_source_without_batch_throws(self):
		row = self._row(s_warehouse="WH-1")
		se = self._make_se([row])
		item_map = {"M-G-18KT": frappe._dict(has_batch_no=1)}
		ctx = self._patched_pipeline(
			bulk_map=patch.object(se_events, "bulk_map", return_value=item_map)
		)
		with ctx["validate_ir"], ctx["validate_loss_ownership_carried"], ctx[
			"validate_pcs"
		], ctx["allow_zero_valuation"], ctx["bulk_map"]:
			raised, throw = _capture_throw(se_events.before_validate, se, method=None)
		self.assertTrue(raised)
		msg = throw.call_args[0][0]
		self.assertIn("M-G-18KT", msg)
		self.assertIn("WH-1", msg)

	def test_department_in_transit_throws(self):
		row = self._row(manufacturing_operation="MOP-1")
		se = self._make_se([row])
		ctx = self._patched_pipeline()
		with ctx["validate_ir"], ctx["validate_loss_ownership_carried"], ctx[
			"validate_pcs"
		], ctx["allow_zero_valuation"], ctx["validate_mop_is_current"], ctx[
			"bulk_map"
		], patch.object(
			se_events.frappe.db, "get_value", return_value="In-Transit"
		) as gv:
			raised, throw = _capture_throw(se_events.before_validate, se, method=None)
		self.assertTrue(raised)
		gv.assert_called_once_with(
			"Manufacturing Operation", "MOP-1", "department_ir_status"
		)
		self.assertIn("MOP-1", throw.call_args[0][0])

	def test_material_receipt_work_order_calls_get_receive_batch(self):
		row = self._row()
		se = self._make_se(
			[row],
			stock_entry_type="Material Receive (WORK ORDER)",
			purpose="Material Receipt",
		)
		ctx = self._patched_pipeline()
		with ctx["validate_ir"], ctx["validate_loss_ownership_carried"], ctx[
			"validate_pcs"
		], ctx["get_receive_work_order_batch"] as get_receive, ctx[
			"allow_zero_valuation"
		] as azv, ctx["bulk_map"]:
			se_events.before_validate(se, method=None)
		get_receive.assert_called_once_with(se)
		azv.assert_called_once_with(se)

	def test_material_transfer_purpose_routes_to_metal_properties(self):
		row = self._row()
		se = self._make_se(
			[row], stock_entry_type="Material Transfer", purpose="Material Transfer"
		)
		ctx = self._patched_pipeline()
		with ctx["validate_ir"], ctx["validate_loss_ownership_carried"], ctx[
			"validate_pcs"
		], ctx["validate_metal_properties"] as vmp, ctx[
			"allow_zero_valuation"
		] as azv, ctx["bulk_map"]:
			se_events.before_validate(se, method=None)
		vmp.assert_called_once_with(se)
		azv.assert_not_called()

	def _pure_se(self, row):
		return self._make_se(
			[row], stock_entry_type="Material Transfer", purpose="Material Transfer"
		)

	def test_pure_qty_equal_purity(self):
		row = self._row(custom_variant_of="M", qty=8)
		se = self._pure_se(row)
		purity = {"PURE-ITEM": 1.0, "M-G-18KT": 1.0}
		ctx = self._patched_pipeline(
			get_value=patch.object(
				se_events.frappe.db, "get_value", return_value="PURE-ITEM"
			),
			get_purity_percentage=patch.object(
				se_events,
				"get_purity_percentage",
				side_effect=lambda code: purity[code],
			),
			MANUFACTURER=patch.object(se_events, "MANUFACTURER", None),
		)
		with ctx["validate_ir"], ctx["validate_loss_ownership_carried"], ctx[
			"validate_pcs"
		], ctx["validate_metal_properties"], ctx["bulk_map"], ctx["get_value"], ctx[
			"get_purity_percentage"
		], ctx["MANUFACTURER"]:
			se_events.before_validate(se, method=None)
		self.assertEqual(row.custom_pure_qty, 8)

	def test_pure_qty_scaled_purity(self):
		row = self._row(custom_variant_of="M", qty=8)
		se = self._pure_se(row)
		purity = {"PURE-ITEM": 1.0, "M-G-18KT": 0.75}
		ctx = self._patched_pipeline(
			get_value=patch.object(
				se_events.frappe.db, "get_value", return_value="PURE-ITEM"
			),
			get_purity_percentage=patch.object(
				se_events,
				"get_purity_percentage",
				side_effect=lambda code: purity[code],
			),
			MANUFACTURER=patch.object(se_events, "MANUFACTURER", None),
		)
		with ctx["validate_ir"], ctx["validate_loss_ownership_carried"], ctx[
			"validate_pcs"
		], ctx["validate_metal_properties"], ctx["bulk_map"], ctx["get_value"], ctx[
			"get_purity_percentage"
		], ctx["get_system_settings"], ctx["MANUFACTURER"]:
			se_events.before_validate(se, method=None)
		self.assertEqual(row.custom_pure_qty, 6.0)

	def test_pure_item_company_fallback_when_single_setting(self):
		row = self._row(custom_variant_of="M", qty=8)
		se = self._pure_se(row)
		ctx = self._patched_pipeline(
			get_value=patch.object(se_events.frappe.db, "get_value", return_value=None),
			get_all=patch.object(
				se_events.frappe,
				"get_all",
				return_value=[
					frappe._dict(
						name="S-1", manufacturer=None, pure_gold_item="PURE-ITEM"
					)
				],
			),
			get_purity_percentage=patch.object(
				se_events, "get_purity_percentage", return_value=1.0
			),
			MANUFACTURER=patch.object(se_events, "MANUFACTURER", None),
		)
		with ctx["validate_ir"], ctx["validate_loss_ownership_carried"], ctx[
			"validate_pcs"
		], ctx["validate_metal_properties"], ctx["bulk_map"], ctx["get_value"], ctx[
			"get_all"
		] as get_all, ctx["get_purity_percentage"], ctx["MANUFACTURER"]:
			se_events.before_validate(se, method=None)
		get_all.assert_called_once()
		self.assertEqual(row.custom_pure_qty, 8)

	def test_missing_pure_item_setting_throws(self):
		row = self._row(custom_variant_of="M", qty=8)
		se = self._pure_se(row)
		ctx = self._patched_pipeline(
			get_value=patch.object(se_events.frappe.db, "get_value", return_value=None),
			get_all=patch.object(se_events.frappe, "get_all", return_value=[]),
			MANUFACTURER=patch.object(se_events, "MANUFACTURER", None),
		)
		with ctx["validate_ir"], ctx["validate_loss_ownership_carried"], ctx[
			"validate_pcs"
		], ctx["validate_metal_properties"], ctx["bulk_map"], ctx["get_value"], ctx[
			"get_all"
		], ctx["MANUFACTURER"]:
			raised, throw = _capture_throw(se_events.before_validate, se, method=None)
		self.assertTrue(raised)
		self.assertIn("Pure Gold Item", throw.call_args[0][0])

	# ---- Company "Calculate Pure Gold Qty" (metal_utils.skip_pure_gold_calculation)

	def _no_pure_item(self, skip):
		"""Pipeline where the Pure Gold Item lookup finds nothing (it throws if reached)."""
		return self._patched_pipeline(
			get_value=patch.object(se_events.frappe.db, "get_value", return_value=None),
			get_all=patch.object(se_events.frappe, "get_all", return_value=[]),
			MANUFACTURER=patch.object(se_events, "MANUFACTURER", None),
			skip=patch.object(
				se_events, "skip_pure_gold_calculation", return_value=skip
			),
		)

	def test_unticked_company_saves_metal_row_without_pure_gold_item(self):
		row = self._row(custom_variant_of="M", qty=1.008, custom_pure_qty=3)
		se = self._make_se([row], company="HALLMARK-CO")
		ctx = self._no_pure_item(skip=True)
		with ctx["validate_ir"], ctx["validate_loss_ownership_carried"], ctx[
			"validate_pcs"
		], ctx["allow_zero_valuation"], ctx["bulk_map"], ctx["get_value"], ctx[
			"get_all"
		] as get_all, ctx["MANUFACTURER"], ctx["skip"] as skip:
			se_events.before_validate(se, method=None)
		skip.assert_called_once_with("HALLMARK-CO")
		get_all.assert_not_called()  # no Manufacturing Setting lookup at all
		# Blank, and a client-supplied value does not survive.
		self.assertEqual(row.custom_pure_qty, 0)
		# The rest of the row loop still runs.
		self.assertEqual(row.inventory_type, "Regular Stock")

	def test_ticked_company_still_needs_the_pure_gold_item(self):
		row = self._row(custom_variant_of="M", qty=1.008)
		se = self._make_se([row], company="HALLMARK-CO")
		ctx = self._no_pure_item(skip=False)
		with ctx["validate_ir"], ctx["validate_loss_ownership_carried"], ctx[
			"validate_pcs"
		], ctx["allow_zero_valuation"], ctx["bulk_map"], ctx["get_value"], ctx[
			"get_all"
		], ctx["MANUFACTURER"], ctx["skip"]:
			raised, throw = _capture_throw(se_events.before_validate, se, method=None)
		self.assertTrue(raised)
		self.assertIn("Pure Gold Item", throw.call_args[0][0])

	def test_unticked_company_leaves_non_metal_rows_alone(self):
		row = self._row(
			item_code="D-1", custom_variant_of="D", qty=2, custom_pure_qty=None
		)
		se = self._make_se([row], company="HALLMARK-CO")
		ctx = self._no_pure_item(skip=True)
		with ctx["validate_ir"], ctx["validate_loss_ownership_carried"], ctx[
			"validate_pcs"
		], ctx["allow_zero_valuation"], ctx["bulk_map"], ctx["get_value"], ctx[
			"get_all"
		], ctx["MANUFACTURER"], ctx["skip"]:
			se_events.before_validate(se, method=None)
		self.assertIsNone(row.custom_pure_qty)

	def test_pure_qty_zero(self):
		row = self._row(custom_variant_of="M", qty=0)
		se = self._pure_se(row)
		purity = {"PURE-ITEM": 1.0, "M-G-18KT": 1.0}
		ctx = self._patched_pipeline(
			get_value=patch.object(
				se_events.frappe.db, "get_value", return_value="PURE-ITEM"
			),
			get_purity_percentage=patch.object(
				se_events,
				"get_purity_percentage",
				side_effect=lambda code: purity[code],
			),
			MANUFACTURER=patch.object(se_events, "MANUFACTURER", None),
		)
		with ctx["validate_ir"], ctx["validate_loss_ownership_carried"], ctx[
			"validate_pcs"
		], ctx["validate_metal_properties"], ctx["bulk_map"], ctx["get_value"], ctx[
			"get_purity_percentage"
		], ctx["MANUFACTURER"]:
			se_events.before_validate(se, method=None)
		self.assertEqual(row.custom_pure_qty, 0)

	def test_item_without_purity_skipped(self):
		row = self._row(custom_variant_of="M", qty=8)
		se = self._pure_se(row)
		ctx = self._patched_pipeline(
			get_value=patch.object(
				se_events.frappe.db, "get_value", return_value="PURE-ITEM"
			),
			get_purity_percentage=patch.object(
				se_events,
				"get_purity_percentage",
				side_effect=lambda code: {"PURE-ITEM": 1.0}.get(code),
			),
			MANUFACTURER=patch.object(se_events, "MANUFACTURER", None),
		)
		with ctx["validate_ir"], ctx["validate_loss_ownership_carried"], ctx[
			"validate_pcs"
		], ctx["validate_metal_properties"], ctx["bulk_map"], ctx["get_value"], ctx[
			"get_purity_percentage"
		], ctx["MANUFACTURER"]:
			se_events.before_validate(se, method=None)
		# item_purity is None -> the computation is skipped, but the field is ZEROED, not
		# left alone. DELIBERATE CHANGE: previously it kept whatever arrived, which meant a
		# client-supplied custom_pure_qty survived intact whenever purity could not be
		# resolved. Zero is the honest answer for "no purity, so no derived quantity".
		self.assertEqual(row.custom_pure_qty, 0)

	def test_forged_pure_qty_is_zeroed_when_purity_is_unresolvable(self):
		"""The reason the case above changed: a supplied value must not survive."""
		row = self._row(custom_variant_of="M", qty=8, custom_pure_qty=9999)
		se = self._pure_se(row)
		ctx = self._patched_pipeline(
			get_value=patch.object(
				se_events.frappe.db, "get_value", return_value="PURE-ITEM"
			),
			get_purity_percentage=patch.object(
				se_events,
				"get_purity_percentage",
				side_effect=lambda code: {"PURE-ITEM": 1.0}.get(code),
			),
			MANUFACTURER=patch.object(se_events, "MANUFACTURER", None),
		)
		with ctx["validate_ir"], ctx["validate_loss_ownership_carried"], ctx[
			"validate_pcs"
		], ctx["validate_metal_properties"], ctx["bulk_map"], ctx["get_value"], ctx[
			"get_purity_percentage"
		], ctx["MANUFACTURER"]:
			se_events.before_validate(se, method=None)
		self.assertEqual(row.custom_pure_qty, 0)

	def test_row_variant_of_is_rederived_from_the_item(self):
		"""C07: the posted ``custom_variant_of`` is not trusted as the gate.

		The row claims ``D``; the Item says ``M``. The Item wins, so the pure-quantity
		block still runs and a forged quantity cannot be smuggled past it.
		"""
		row = self._row(custom_variant_of="M", qty=8, custom_pure_qty=9999)
		row.custom_variant_of = "D"  # as a crafted submit payload would
		se = self._pure_se(row)
		purity = {"PURE-ITEM": 1.0, "M-G-18KT": 1.0}
		ctx = self._patched_pipeline(
			get_value=patch.object(
				se_events.frappe.db, "get_value", return_value="PURE-ITEM"
			),
			get_purity_percentage=patch.object(
				se_events,
				"get_purity_percentage",
				side_effect=lambda code: purity[code],
			),
			MANUFACTURER=patch.object(se_events, "MANUFACTURER", None),
		)
		with ctx["validate_ir"], ctx["validate_loss_ownership_carried"], ctx[
			"validate_pcs"
		], ctx["validate_metal_properties"], ctx["bulk_map"], ctx["get_value"], ctx[
			"get_purity_percentage"
		], ctx["MANUFACTURER"]:
			se_events.before_validate(se, method=None)
		self.assertEqual(row.custom_variant_of, "M")
		self.assertEqual(row.custom_pure_qty, 8)

	def test_no_company_no_pure_item_setting_throws(self):
		row = self._row(custom_variant_of="M", qty=8)
		se = self._make_se(
			[row],
			company=None,
			stock_entry_type="Material Transfer",
			purpose="Material Transfer",
		)
		ctx = self._patched_pipeline(
			get_value=patch.object(se_events.frappe.db, "get_value", return_value=None),
			get_all=patch.object(se_events.frappe, "get_all", return_value=[]),
			MANUFACTURER=patch.object(se_events, "MANUFACTURER", None),
		)
		with ctx["validate_ir"], ctx["validate_loss_ownership_carried"], ctx[
			"validate_pcs"
		], ctx["validate_metal_properties"], ctx["bulk_map"], ctx["get_value"], ctx[
			"get_all"
		], ctx["MANUFACTURER"]:
			raised, throw = _capture_throw(se_events.before_validate, se, method=None)
		self.assertTrue(raised)
		self.assertIn("Set Pure Gold Item", throw.call_args[0][0])


# ------------------------------------------------- CustomStockEntry.update_batches
class TestCustomStockEntryUpdateBatches(_StockEntryTestCase):
	def _run(
		self,
		items,
		item_map,
		dept_map=None,
		batch_map=None,
		fifo_result=None,
		attribute_rows=(),
		sieve_weight=None,
	):
		dept_map = dept_map or {}
		batch_map = batch_map or {}
		cse = _bare_cse(
			auto_created=0, name=None, items=list(items), source_warehouse=None
		)
		fifo_calls = []

		def _bulk_map(doctype, names, fields):
			if doctype == "Item":
				return {n: frappe._dict(item_map.get(n, {})) for n in names}
			if doctype == "Department":
				return {n: frappe._dict(dept_map.get(n, {})) for n in names}
			return {n: frappe._dict(batch_map.get(n, {})) for n in names}

		def _fifo(se, row, consumed, item_map=None):
			# ``item_map`` is the prefetched Item map update_batches hands over so the
			# allocator can resolve ``variant_of`` without the fetched custom_variant_of,
			# which is still empty in before_validate. Recorded so the assertion below can
			# pin that it is actually passed.
			fifo_calls.append((row, dict(consumed), item_map))
			return list(fifo_result or [])

		def _get_all(doctype, *args, **kwargs):
			if doctype == "Item Variant Attribute":
				return [frappe._dict(r) for r in attribute_rows]
			return []

		with patch.object(cse_mod, "bulk_map", side_effect=_bulk_map), patch.object(
			cse_mod, "get_fifo_batches", side_effect=_fifo
		), patch.object(cse_mod.frappe, "get_all", side_effect=_get_all), patch.object(
			cse_mod.frappe.db, "get_value", return_value=sieve_weight
		), patch.object(
			cse_mod.frappe, "throw", side_effect=RuntimeError
		) as throw, patch.object(cse_mod.frappe.db, "exists", return_value=False):
			cse.update_batches()

		return cse, cse.appended, fifo_calls, throw

	def _row(self, **extra):
		defaults = {
			"item_code": "M-G-18KT",
			"s_warehouse": None,
			"t_warehouse": None,
			"batch_no": None,
			"qty": 5,
			"department": None,
			"inventory_type": None,
			"customer": None,
			"pcs": 0,
		}
		defaults.update(extra)
		return _Row(**defaults)

	def test_non_batch_row_passthrough(self):
		item = "M-G-18KT"
		row = self._row(item_code=item)
		item_map = {item: {"variant_of": "M", "has_batch_no": 0}}
		cse, appended, fifo_calls, throw = self._run([row], item_map)
		self.assertEqual(fifo_calls, [])
		throw.assert_not_called()
		self.assertEqual(len(appended), 1)
		self.assertEqual(appended[0].item_code, item)
		self.assertEqual(appended[0].qty, 5)

	def test_filled_batch_row_kept_and_consumption_recorded(self):
		item = "M-G-18KT"
		row1 = self._row(item_code=item, s_warehouse="WH-1", batch_no="B-1", qty=5)
		row2 = self._row(item_code=item, s_warehouse="WH-1", batch_no=None, qty=3)
		item_map = {item: {"variant_of": "M", "has_batch_no": 1}}
		batch_map = {
			"B-1": {
				"custom_inventory_type": "Customer Goods",
				"custom_customer": "CUST-1",
			}
		}
		cse, appended, fifo_calls, throw = self._run(
			[row1, row2], item_map, batch_map=batch_map
		)
		self.assertEqual(len(fifo_calls), 1)
		fifo_row, consumed_at_call, item_map_at_call = fifo_calls[0]
		self.assertEqual(fifo_row.item_code, item)
		# The allocator needs the Item map to resolve this row's ``variant_of``: the fetched
		# ``custom_variant_of`` is still empty in before_validate, and without the letter the
		# Customer Goods lane never applies.
		self.assertEqual(
			(item_map_at_call.get(item) or {}).get("variant_of"),
			"M",
			msg="update_batches must hand the prefetched Item map to get_fifo_batches",
		)
		# row1's consumption is visible to row2's FIFO allocation -> B-1 cannot double-book
		self.assertEqual(consumed_at_call, {("WH-1", "B-1"): 5.0})
		self.assertEqual(len(appended), 1)
		self.assertEqual(appended[0].batch_no, "B-1")
		self.assertEqual(appended[0].inventory_type, "Customer Goods")
		self.assertEqual(appended[0].customer, "CUST-1")
		throw.assert_not_called()

	def test_empty_batch_row_triggers_fifo(self):
		item = "M-G-18KT"
		row = self._row(item_code=item, s_warehouse="WH-1")
		item_map = {item: {"variant_of": "M", "has_batch_no": 1}}
		cse, appended, fifo_calls, throw = self._run([row], item_map)
		self.assertEqual(len(fifo_calls), 1)
		self.assertEqual(fifo_calls[0][0].item_code, item)
		# fifo returned no rows -> nothing to rebuild
		self.assertEqual(appended, [])
		throw.assert_not_called()

	def test_target_only_batch_row_cloned(self):
		item = "M-G-18KT"
		row = self._row(item_code=item, t_warehouse="WH-T")
		item_map = {item: {"variant_of": "M", "has_batch_no": 1}}
		cse, appended, fifo_calls, throw = self._run([row], item_map)
		self.assertEqual(fifo_calls, [])
		self.assertEqual(len(appended), 1)
		self.assertEqual(appended[0].t_warehouse, "WH-T")
		self.assertEqual(appended[0].batch_no, None)

	def test_dg_item_in_dg_blocked_department_throws(self):
		item = "D-1"
		row = self._row(
			item_code=item, s_warehouse="WH-1", batch_no="B-1", department="DEPT-DG"
		)
		item_map = {item: {"variant_of": "D", "has_batch_no": 1}}
		dept_map = {"DEPT-DG": {"custom_can_not_make_dg_entry": 1}}

		def _bulk_map(doctype, names, fields):
			if doctype == "Item":
				return {n: frappe._dict(item_map.get(n, {})) for n in names}
			if doctype == "Department":
				return {n: frappe._dict(dept_map.get(n, {})) for n in names}
			return {}

		cse = _bare_cse(auto_created=0, name=None, items=[row], source_warehouse=None)
		with patch.object(cse_mod, "bulk_map", side_effect=_bulk_map), patch.object(
			cse_mod.frappe, "throw", side_effect=RuntimeError
		) as throw:
			with self.assertRaises(RuntimeError):
				cse.update_batches()
		msg = throw.call_args[0][0]
		self.assertIn("D-1", msg)
		self.assertIn("DEPT-DG", msg)

	def test_diamond_pcs_computed_and_batch_backfill(self):
		item = "D-1"
		row = self._row(item_code=item, s_warehouse="WH-1", batch_no="B-DIA", qty=10)
		item_map = {item: {"variant_of": "D", "has_batch_no": 1}}
		batch_map = {
			"B-DIA": {
				"custom_inventory_type": "Customer Goods",
				"custom_customer": "CUST-1",
			}
		}
		attribute_rows = [
			{"parent": item, "attribute": "Diamond Grade", "attribute_value": "AG"},
			{
				"parent": item,
				"attribute": "Diamond Sieve Size",
				"attribute_value": "0.30",
			},
		]
		cse, appended, fifo_calls, throw = self._run(
			[row],
			item_map,
			batch_map=batch_map,
			attribute_rows=attribute_rows,
			sieve_weight=2.0,
		)
		self.assertEqual(len(appended), 1)
		self.assertEqual(appended[0].pcs, 5)  # int(10 / 2.0)
		self.assertEqual(appended[0].inventory_type, "Customer Goods")
		self.assertEqual(appended[0].customer, "CUST-1")
		throw.assert_not_called()


# --------------------------------------------- CustomStockEntry.validate_with_material_request
class TestCustomStockEntryValidateWithMaterialRequest(_StockEntryTestCase):
	def _cse(
		self,
		purpose="Material Transfer",
		outgoing_stock_entry=None,
		add_to_transit=False,
		items=None,
	):
		return _bare_cse(
			purpose=purpose,
			outgoing_stock_entry=outgoing_stock_entry,
			add_to_transit=add_to_transit,
			items=items or [],
		)

	def _mr_item_row(self, item_code="M-G-18KT"):
		return _Row(
			item_code=item_code,
			material_request="MR-1",
			material_request_item="MRI-1",
			idx=1,
			ste_detail=None,
		)

	def test_matching_item_passes(self):
		cse = self._cse(items=[self._mr_item_row()])
		with patch.object(cse_mod.frappe, "get_value", return_value=None), patch.object(
			cse_mod.frappe.db,
			"get_value",
			return_value=frappe._dict(
				item_code="M-G-18KT",
				custom_alternative_item=None,
				warehouse="WH-1",
				idx=1,
			),
		), patch.object(cse_mod.frappe, "throw") as throw:
			cse.validate_with_material_request()
		throw.assert_not_called()

	def test_alternative_item_matches(self):
		cse = self._cse(items=[self._mr_item_row(item_code="ALT-1")])
		with patch.object(cse_mod.frappe, "get_value", return_value=None), patch.object(
			cse_mod.frappe.db,
			"get_value",
			return_value=frappe._dict(
				item_code="M-G-18KT",
				custom_alternative_item="ALT-1",
				warehouse="WH-1",
				idx=1,
			),
		), patch.object(cse_mod.frappe, "throw") as throw:
			cse.validate_with_material_request()
		throw.assert_not_called()

	def test_mismatched_item_raises_mapping_mismatch(self):
		cse = self._cse(items=[self._mr_item_row(item_code="M-OTHER")])
		with patch.object(cse_mod.frappe, "get_value", return_value=None), patch.object(
			cse_mod.frappe.db,
			"get_value",
			return_value=frappe._dict(
				item_code="M-G-18KT",
				custom_alternative_item=None,
				warehouse="WH-1",
				idx=1,
			),
		), patch.object(
			cse_mod.frappe, "throw", side_effect=frappe.MappingMismatchError
		) as throw:
			with self.assertRaises(frappe.MappingMismatchError):
				cse.validate_with_material_request()
		self.assertIn("Item for row", throw.call_args[0][0])

	def test_material_transfer_with_outgoing_se_resolves_parent_mr(self):
		row = self._mr_item_row()
		row.ste_detail = "SED-9"
		cse = self._cse(outgoing_stock_entry="SE-OUT", items=[row])

		def _get_value(doctype, *args, **kwargs):
			if doctype == "Stock Entry Detail":
				return frappe._dict(
					material_request="MR-PARENT", material_request_item="MRI-PARENT"
				)
			return None

		with patch.object(
			cse_mod.frappe, "get_value", side_effect=_get_value
		), patch.object(
			cse_mod.frappe.db,
			"get_value",
			return_value=frappe._dict(
				item_code="M-G-18KT",
				custom_alternative_item=None,
				warehouse="WH-1",
				idx=1,
			),
		) as db_get_value, patch.object(cse_mod.frappe, "throw") as throw:
			cse.validate_with_material_request()
		throw.assert_not_called()
		# the Material Request Item lookup used the parent SE detail's MR fields
		filters = db_get_value.call_args[0][1]
		self.assertEqual(filters["name"], "MRI-PARENT")
		self.assertEqual(filters["parent"], "MR-PARENT")

	def test_add_to_transit_continues(self):
		cse = self._cse(add_to_transit=True, items=[self._mr_item_row()])
		with patch.object(cse_mod.frappe, "get_value", return_value=None), patch.object(
			cse_mod.frappe.db,
			"get_value",
			return_value=frappe._dict(
				item_code="M-G-18KT",
				custom_alternative_item=None,
				warehouse="WH-1",
				idx=1,
			),
		), patch.object(cse_mod.frappe, "throw") as throw:
			cse.validate_with_material_request()
		throw.assert_not_called()


# --------------------------------------------------- customization before_validate chain
class TestCustomizationBeforeValidate(_StockEntryTestCase):
	def test_freeze_time_throws_before_guards(self):
		se = _Doc()
		with patch.object(
			cse_mod, "in_configured_timeslot", return_value=False
		), patch.object(cse_mod, "validate_customer_voucher") as vcv, patch.object(
			cse_mod.frappe, "throw", side_effect=RuntimeError
		) as throw:
			with self.assertRaises(RuntimeError):
				cse_mod.before_validate(se, method=None)
		vcv.assert_not_called()
		self.assertIn("freeze time", throw.call_args[0][0])

	def test_happy_path_calls_all_guards_in_order(self):
		se = _Doc()
		calls = []

		def _record(name):
			def wrapper(*args, **kwargs):
				calls.append(name)

			return wrapper

		with patch.object(
			cse_mod, "in_configured_timeslot", return_value=True
		), patch.object(
			cse_mod,
			"normalize_add_to_transit",
			side_effect=_record("normalize_add_to_transit"),
		), patch.object(
			cse_mod,
			"set_manufacturing_refs",
			side_effect=_record("set_manufacturing_refs"),
		), patch.object(
			cse_mod,
			"validate_customer_voucher",
			side_effect=_record("validate_customer_voucher"),
		), patch.object(
			cse_mod,
			"validate_sample_goods_not_consumed",
			side_effect=_record("validate_sample_goods_not_consumed"),
		), patch.object(
			cse_mod, "set_employee", side_effect=_record("set_employee")
		), patch.object(
			cse_mod, "set_gross_wt", side_effect=_record("set_gross_wt")
		), patch.object(
			cse_mod, "set_fg_bom_weights", side_effect=_record("set_fg_bom_weights")
		), patch.object(
			cse_mod, "set_jwelex_tag_no", side_effect=_record("set_jwelex_tag_no")
		), patch.object(
			cse_mod, "validate_warehouse", side_effect=_record("validate_warehouse")
		):
			cse_mod.before_validate(se, method=None)
		self.assertEqual(
			calls,
			[
				# Clears Add to Transit on receipt legs and flagged one-shot moves before
				# StockEntry.validate rejects it for a non-Transit target.
				"normalize_add_to_transit",
				# Must stay ahead of set_employee, which reads
				# self.manufacturing_operation to resolve to_employee.
				"set_manufacturing_refs",
				"validate_customer_voucher",
				"validate_sample_goods_not_consumed",
				"set_employee",
				"set_gross_wt",
				"set_fg_bom_weights",
				"set_jwelex_tag_no",
				"validate_warehouse",
			],
		)


# ------------------------------------------------------- normalize_add_to_transit
class TestNormalizeAddToTransit(_StockEntryTestCase):
	"""ERPNext v16.36.0 rejects Add to Transit into a non-Transit warehouse, and the
	flag is fetched back from a transit Stock Entry Type whenever it is 0 -- so the
	before_validate hook is where entries that are not in transit get it cleared."""

	def _run(self, se, stock_entries=None, non_transit=()):
		"""Run the helper with only ``Stock Entry`` reads answered from ``stock_entries``.

		Every other ``frappe.db.get_value`` call falls through to the real one, so meta
		loading is untouched. ``non_transit`` names the entries with a row that landed
		outside a Transit warehouse. Returns the list of Stock Entry names that were read.
		"""
		stock_entries = stock_entries or {}
		real_get_value = frappe.db.get_value
		reads = []

		def _get_value(doctype, filters=None, fieldname="name", *args, **kwargs):
			if doctype != "Stock Entry":
				return real_get_value(doctype, filters, fieldname, *args, **kwargs)
			reads.append(filters)
			row = stock_entries.get(filters)
			if row is None:
				return None
			if isinstance(fieldname, (list, tuple)):
				return frappe._dict({f: row.get(f) for f in fieldname})
			return row.get(fieldname)

		with patch.object(
			cse_mod.frappe.db, "get_value", side_effect=_get_value
		), patch.object(
			cse_mod,
			"has_non_transit_target",
			side_effect=lambda name: name in non_transit,
		):
			cse_mod.normalize_add_to_transit(se)
		return reads

	def _run_expecting_throw(self, se, stock_entries=None, non_transit=()):
		with patch.object(cse_mod.frappe, "throw", side_effect=RuntimeError) as throw:
			with self.assertRaises(RuntimeError):
				self._run(se, stock_entries, non_transit)
		return throw.call_args[0][0]

	# --- receipt legs ----------------------------------------------------

	def test_receipt_leg_is_not_in_transit(self):
		"""End Transit keeps the DEPARTMENT/CGT type, whose 1 the fetch writes back."""
		se = _Doc(
			purpose="Material Transfer", add_to_transit=1, outgoing_stock_entry="SE-OUT"
		)
		self._run(se, {"SE-OUT": {"add_to_transit": 1, "outgoing_stock_entry": None}})
		self.assertEqual(se.add_to_transit, 0)

	def test_receipt_of_a_receipt_throws(self):
		msg = self._run_expecting_throw(
			_Doc(
				purpose="Material Transfer",
				add_to_transit=1,
				outgoing_stock_entry="SE-IN",
			),
			{"SE-IN": {"add_to_transit": 1, "outgoing_stock_entry": "SE-OUT"}},
		)
		self.assertIn("SE-IN", msg)
		self.assertIn("cannot be received", msg)

	def test_receipt_of_a_direct_transfer_throws(self):
		msg = self._run_expecting_throw(
			_Doc(
				purpose="Material Transfer",
				add_to_transit=1,
				outgoing_stock_entry="SE-DIRECT",
			),
			{"SE-DIRECT": {"add_to_transit": 0, "outgoing_stock_entry": None}},
		)
		self.assertIn("SE-DIRECT", msg)

	def test_receipt_of_a_flagged_entry_that_never_reached_transit_throws(self):
		"""Older reserve entries carry add_to_transit = 1 but moved stock into Reserve/RM
		warehouses; the flag alone does not make them receivable."""
		msg = self._run_expecting_throw(
			_Doc(
				purpose="Material Transfer",
				add_to_transit=1,
				outgoing_stock_entry="SE-RESERVE",
			),
			{"SE-RESERVE": {"add_to_transit": 1, "outgoing_stock_entry": None}},
			non_transit={"SE-RESERVE"},
		)
		self.assertIn("SE-RESERVE", msg)

	def test_customer_goods_issue_is_not_checked_as_a_transit_receipt(self):
		"""Customer Goods Received > Issue links the Received entry the same way; a
		Material Issue never ends a transit, so its source is not held to that rule."""
		se = _Doc(
			purpose="Material Issue",
			add_to_transit=1,
			outgoing_stock_entry="SE-CG-RECEIVED",
		)
		reads = self._run(se)
		self.assertEqual(se.add_to_transit, 0)
		self.assertEqual(reads, [])

	def test_receipt_of_a_missing_entry_throws(self):
		msg = self._run_expecting_throw(
			_Doc(
				purpose="Material Transfer",
				add_to_transit=1,
				outgoing_stock_entry="SE-GONE",
			)
		)
		self.assertIn("SE-GONE", msg)

	# --- sending legs ----------------------------------------------------

	def test_flagged_one_shot_move_is_not_in_transit(self):
		se = _Doc(add_to_transit=1, flags=frappe._dict(no_transit=True))
		reads = self._run(se)
		self.assertEqual(se.add_to_transit, 0)
		self.assertEqual(reads, [])

	def test_real_transit_leg_keeps_add_to_transit(self):
		"""MR > Material Transfer (In Transit) and manual DEPARTMENT entries go to a
		Transit warehouse and must stay in transit."""
		se = _Doc(add_to_transit=1, flags=frappe._dict())
		reads = self._run(se)
		self.assertEqual(se.add_to_transit, 1)
		self.assertEqual(reads, [])

	def test_doc_without_flags_is_left_alone(self):
		se = _Doc(add_to_transit=1)
		self._run(se)
		self.assertEqual(se.add_to_transit, 1)

	# --- amendments ------------------------------------------------------

	def test_amendment_of_a_one_shot_move_stays_out_of_transit(self):
		"""Amending keeps the stored 0, which the fetch then turns back into 1."""
		se = _Doc(
			add_to_transit=1,
			amended_from="SE-DEPT-1",
			stock_entry_type="Material Transfer (DEPARTMENT)",
		)
		self._run(
			se,
			{
				"SE-DEPT-1": {
					"add_to_transit": 0,
					"stock_entry_type": "Material Transfer (DEPARTMENT)",
				}
			},
		)
		self.assertEqual(se.add_to_transit, 0)

	def test_amendment_of_a_transit_leg_stays_in_transit(self):
		se = _Doc(
			add_to_transit=1,
			amended_from="SE-OUT-1",
			stock_entry_type="Material Transfer (DEPARTMENT)",
		)
		self._run(
			se,
			{
				"SE-OUT-1": {
					"add_to_transit": 1,
					"stock_entry_type": "Material Transfer (DEPARTMENT)",
				}
			},
		)
		self.assertEqual(se.add_to_transit, 1)

	def test_amendment_into_another_type_follows_the_new_type(self):
		"""Changing the type on an amendment is a new decision; the original's 0 does
		not carry over."""
		se = _Doc(
			add_to_transit=1,
			amended_from="SE-DIRECT-1",
			stock_entry_type="Material Transfer (DEPARTMENT)",
		)
		self._run(
			se,
			{
				"SE-DIRECT-1": {
					"add_to_transit": 0,
					"stock_entry_type": "Material Transfer to Department",
				}
			},
		)
		self.assertEqual(se.add_to_transit, 1)

	def test_amendment_already_at_zero_reads_nothing(self):
		se = _Doc(add_to_transit=0, amended_from="SE-DEPT-1")
		reads = self._run(se)
		self.assertEqual(se.add_to_transit, 0)
		self.assertEqual(reads, [])


# --------------------------------------------------------- set_manufacturing_refs
class TestSetManufacturingRefs(_StockEntryTestCase):
	"""Server-side backstop for the browser fill on stock_entry.js.

	The client handler is a single un-awaited fetch with no error handler; when its
	response carries no message it raises inside the promise and leaves both header
	fields unwritten. This guard re-derives them from the MWO on save.
	"""

	# as_dict=True yields a frappe._dict; the guard uses attribute access. A submitted work
	# order whose pointer is one of its own operations -- the only pointer that is copied.
	MWO = frappe._dict(
		manufacturing_order="PMO-1", manufacturing_operation="MOP-1", docstatus=1
	)

	def _run(self, se, mwo=None, pointer_owner="MWO-1"):
		"""``get_value`` answers both reads: the work order, and its pointer's owner (``owner_of``)."""

		def _get_value(doctype, name, *args, **kwargs):
			if doctype == "Manufacturing Work Order":
				return mwo
			if doctype == "Manufacturing Operation":
				return pointer_owner
			raise AssertionError(doctype)

		with patch.object(cse_mod.frappe.db, "get_value", side_effect=_get_value) as gv:
			cse_mod.set_manufacturing_refs(se)
		return gv

	def test_fills_both_when_blank(self):
		se = _Doc(
			manufacturing_work_order="MWO-1",
			manufacturing_order=None,
			manufacturing_operation=None,
		)
		self._run(se, self.MWO)
		self.assertEqual(se.manufacturing_order, "PMO-1")
		self.assertEqual(se.manufacturing_operation, "MOP-1")

	def test_fills_operation_when_only_pmo_present(self):
		"""The reported symptom: PMO landed, operation did not."""
		se = _Doc(
			manufacturing_work_order="MWO-1",
			manufacturing_order="PMO-1",
			manufacturing_operation="",
		)
		self._run(se, self.MWO)
		self.assertEqual(se.manufacturing_operation, "MOP-1")
		self.assertEqual(se.manufacturing_order, "PMO-1")

	def test_never_overwrites_an_explicit_operation(self):
		"""MWO.manufacturing_operation is a moving pointer — a deliberate older
		operation must survive."""
		se = _Doc(
			manufacturing_work_order="MWO-1",
			manufacturing_order="PMO-1",
			manufacturing_operation="MOP-EARLIER",
		)
		gv = self._run(se, self.MWO)
		self.assertEqual(se.manufacturing_operation, "MOP-EARLIER")
		gv.assert_not_called()

	def test_noop_without_mwo(self):
		se = _Doc(
			manufacturing_work_order=None,
			manufacturing_order=None,
			manufacturing_operation=None,
		)
		gv = self._run(se)
		gv.assert_not_called()
		self.assertIsNone(se.manufacturing_operation)

	def test_unknown_mwo_does_not_raise(self):
		se = _Doc(
			manufacturing_work_order="MWO-GONE",
			manufacturing_order=None,
			manufacturing_operation=None,
		)
		self._run(se, None)
		self.assertIsNone(se.manufacturing_operation)

	def test_missing_custom_fields_are_a_noop(self):
		"""A doc built without the Custom Fields must not raise AttributeError."""
		se = _Doc()
		gv = self._run(se)
		gv.assert_not_called()

	def test_draft_mwo_leaves_operation_blank(self):
		"""MWO.manufacturing_operation is stamped in on_submit, so a draft MWO
		legitimately has none — fill the PMO, leave the operation alone."""
		se = _Doc(
			manufacturing_work_order="MWO-DRAFT",
			manufacturing_order=None,
			manufacturing_operation=None,
		)
		self._run(
			se, frappe._dict(manufacturing_order="PMO-1", manufacturing_operation=None)
		)
		self.assertEqual(se.manufacturing_order, "PMO-1")
		self.assertIsNone(se.manufacturing_operation)

	def test_draft_mwo_pointer_is_not_copied(self):
		"""A draft split child carries its PARENT's pointer (the field was copied by the split).
		Only on_submit stamps a work order's own pointer, so a draft's is never trusted."""
		se = _Doc(
			manufacturing_work_order="MWO-1-CHILD",
			manufacturing_order=None,
			manufacturing_operation=None,
		)
		gv = self._run(
			se,
			frappe._dict(
				manufacturing_order="PMO-1",
				manufacturing_operation="MOP-OF-PARENT",
				docstatus=0,
			),
		)
		self.assertEqual(se.manufacturing_order, "PMO-1")
		self.assertIsNone(se.manufacturing_operation)
		# Rejected on docstatus alone -- no owner lookup.
		self.assertEqual(gv.call_count, 1)

	def test_pointer_to_a_sibling_operation_is_not_copied(self):
		"""A submitted work order left pointing at a sibling's operation (a receive whose row
		paired the two wrongly moved the wrong pointer): copying it would book this entry to the
		sibling's operation, which validate_mwo_mop_consistency then refuses."""
		se = _Doc(
			manufacturing_work_order="MWO-1",
			manufacturing_order=None,
			manufacturing_operation=None,
		)
		self._run(se, self.MWO, pointer_owner="MWO-SIBLING")
		self.assertEqual(se.manufacturing_order, "PMO-1")
		self.assertIsNone(se.manufacturing_operation)

	def test_pointer_to_a_missing_operation_is_not_copied(self):
		se = _Doc(
			manufacturing_work_order="MWO-1",
			manufacturing_order="PMO-1",
			manufacturing_operation=None,
		)
		self._run(se, self.MWO, pointer_owner=None)
		self.assertIsNone(se.manufacturing_operation)

	def test_owner_match_is_case_insensitive(self):
		"""Names compare the way MariaDB does."""
		se = _Doc(
			manufacturing_work_order="mwo-1",
			manufacturing_order=None,
			manufacturing_operation=None,
		)
		self._run(se, self.MWO, pointer_owner="MWO-1")
		self.assertEqual(se.manufacturing_operation, "MOP-1")


# ------------------------------------------------------------------- se_utils guards
class TestSeUtilsGuards(_StockEntryTestCase):
	def test_set_employee_only_for_work_order_material_transfer(self):
		se = _Doc(stock_entry_type="Material Transfer")
		with patch.object(se_utils.frappe.db, "get_value") as gv:
			se_utils.set_employee(se)
		gv.assert_not_called()

	def test_set_employee_wip_sets_to_employee(self):
		se = _Doc(
			stock_entry_type="Material Transfer (WORK ORDER)",
			manufacturing_operation="MOP-1",
		)
		with patch.object(
			se_utils.frappe.db,
			"get_value",
			return_value=frappe._dict(status="WIP", employee="EMP-1"),
		):
			se_utils.set_employee(se)
		self.assertEqual(se.to_employee, "EMP-1")

	def test_set_employee_non_wip_skips(self):
		se = _Doc(
			stock_entry_type="Material Transfer (WORK ORDER)",
			manufacturing_operation="MOP-1",
		)
		with patch.object(
			se_utils.frappe.db,
			"get_value",
			return_value=frappe._dict(status="Completed", employee="EMP-1"),
		):
			se_utils.set_employee(se)
		self.assertFalse(hasattr(se, "to_employee"))

	def test_set_gross_wt_from_serial_no(self):
		row = _Row(serial_no="S-1", gross_weight=None)
		se = _Doc(items=[row])
		with patch.object(se_utils.frappe.db, "get_value", return_value=3.5) as gv:
			se_utils.set_gross_wt(se)
		gv.assert_called_once_with("Serial No", "S-1", "custom_gross_wt")
		self.assertEqual(row.gross_weight, 3.5)

	def test_set_gross_wt_keeps_the_builders_weight_when_the_serial_has_none(self):
		"""F22: a finished piece's serial is weighed after the entry is built, so it reads
		nothing yet. The builder's weight must survive instead of being blanked."""
		row = _Row(serial_no="KLHGX62F1119", gross_weight=5.5192)
		se = _Doc(items=[row])
		with patch.object(se_utils.frappe.db, "get_value", return_value=None):
			se_utils.set_gross_wt(se)
		self.assertEqual(row.gross_weight, 5.5192)

	def test_set_gross_wt_ignores_non_serialized_rows(self):
		row = _Row(serial_no=None, gross_weight=None)
		se = _Doc(items=[row])
		with patch.object(se_utils.frappe.db, "get_value") as gv:
			se_utils.set_gross_wt(se)
		gv.assert_not_called()

	@staticmethod
	def _tag_map(**tags):
		"""``bulk_map`` shape: {serial: _dict(custom_jwelex_tag_no=...)}."""
		return {s: frappe._dict(custom_jwelex_tag_no=t) for s, t in tags.items()}

	def test_set_jwelex_tag_no_from_serial_no(self):
		row = _Row(serial_no="S-1", custom_jwelex_tag_no=None)
		se = _Doc(items=[row])
		with patch.object(
			se_utils, "bulk_map", return_value=self._tag_map(**{"S-1": "GXU56855"})
		) as bm:
			se_utils.set_jwelex_tag_no(se)
		bm.assert_called_once_with("Serial No", ["S-1"], ["custom_jwelex_tag_no"])
		self.assertEqual(row.custom_jwelex_tag_no, "GXU56855")

	def test_set_jwelex_tag_no_joins_all_serials(self):
		"""A row carries one serial per qty; the tag field mirrors that list."""
		row = _Row(serial_no="S-1\nS-2\nS-3", custom_jwelex_tag_no=None)
		se = _Doc(items=[row])
		tags = self._tag_map(**{"S-1": "T-1", "S-2": "T-2", "S-3": "T-3"})
		with patch.object(se_utils, "bulk_map", return_value=tags):
			se_utils.set_jwelex_tag_no(se)
		self.assertEqual(row.custom_jwelex_tag_no, "T-1\nT-2\nT-3")

	def test_set_jwelex_tag_no_keeps_blank_line_for_untagged_serial(self):
		"""Line N must stay the tag of serial N, so a gap is preserved."""
		row = _Row(serial_no="S-1\nS-2\nS-3", custom_jwelex_tag_no=None)
		se = _Doc(items=[row])
		tags = self._tag_map(**{"S-1": "T-1", "S-2": None, "S-3": "T-3"})
		with patch.object(se_utils, "bulk_map", return_value=tags):
			se_utils.set_jwelex_tag_no(se)
		self.assertEqual(row.custom_jwelex_tag_no, "T-1\n\nT-3")

	def test_set_jwelex_tag_no_handles_crlf_and_trailing_newline(self):
		row = _Row(serial_no="S-1\r\nS-2\n", custom_jwelex_tag_no=None)
		se = _Doc(items=[row])
		tags = self._tag_map(**{"S-1": "T-1", "S-2": "T-2"})
		with patch.object(se_utils, "bulk_map", return_value=tags) as bm:
			se_utils.set_jwelex_tag_no(se)
		bm.assert_called_once_with(
			"Serial No", ["S-1", "S-2"], ["custom_jwelex_tag_no"]
		)
		self.assertEqual(row.custom_jwelex_tag_no, "T-1\nT-2")

	def test_set_jwelex_tag_no_prefetches_once_for_all_rows(self):
		"""Guards the N+1: one query per document, not per serial."""
		rows = [
			_Row(serial_no="S-1\nS-2", custom_jwelex_tag_no=None),
			_Row(serial_no="S-3", custom_jwelex_tag_no=None),
		]
		se = _Doc(items=rows)
		tags = self._tag_map(**{"S-1": "T-1", "S-2": "T-2", "S-3": "T-3"})
		with patch.object(se_utils, "bulk_map", return_value=tags) as bm:
			se_utils.set_jwelex_tag_no(se)
		bm.assert_called_once_with(
			"Serial No", ["S-1", "S-2", "S-3"], ["custom_jwelex_tag_no"]
		)
		self.assertEqual(rows[0].custom_jwelex_tag_no, "T-1\nT-2")
		self.assertEqual(rows[1].custom_jwelex_tag_no, "T-3")

	def test_set_jwelex_tag_no_ignores_non_serialized_rows(self):
		row = _Row(serial_no=None, custom_jwelex_tag_no="STALE")
		se = _Doc(items=[row])
		with patch.object(se_utils, "bulk_map", return_value={}) as bm:
			se_utils.set_jwelex_tag_no(se)
		bm.assert_called_once_with("Serial No", [], ["custom_jwelex_tag_no"])
		self.assertEqual(row.custom_jwelex_tag_no, "STALE")

	def test_set_jwelex_tag_no_clears_when_no_serial_has_a_tag(self):
		"""Empty, not a run of blank lines."""
		row = _Row(serial_no="S-1\nS-2", custom_jwelex_tag_no="STALE")
		se = _Doc(items=[row])
		with patch.object(se_utils, "bulk_map", return_value={}):
			se_utils.set_jwelex_tag_no(se)
		self.assertIsNone(row.custom_jwelex_tag_no)

	def test_get_jwelex_tag_no_matches_the_stamper(self):
		"""The whitelisted client endpoint shares the resolver."""
		tags = self._tag_map(**{"S-1": "T-1", "S-2": None, "S-3": "T-3"})
		with patch.object(se_utils, "bulk_map", return_value=tags):
			self.assertEqual(se_utils.get_jwelex_tag_no("S-1\nS-2\nS-3"), "T-1\n\nT-3")
			self.assertIsNone(se_utils.get_jwelex_tag_no(""))

	def test_validate_warehouse_same_from_to_throws(self):
		se = _Doc(
			stock_entry_type="Material Transfer (WORK ORDER)",
			from_warehouse="WH-1",
			to_warehouse="WH-1",
		)
		raised, throw = _capture_throw(se_utils.validate_warehouse, se)
		self.assertTrue(raised)
		self.assertIn("source warehouse", throw.call_args[0][0])

	def test_validate_warehouse_other_type_noop(self):
		se = _Doc(
			stock_entry_type="Material Transfer",
			from_warehouse="WH-1",
			to_warehouse="WH-1",
		)
		with patch.object(se_utils.frappe, "throw") as throw:
			se_utils.validate_warehouse(se)
		throw.assert_not_called()


# ------------------------------------------------------------ inventory_utils guards
class TestInventoryUtilsGuards(_StockEntryTestCase):
	def test_customer_voucher_none_noop(self):
		se = _Doc(customer_voucher_type=None, items=[_Row(item_code="I-1")])
		with patch.object(iu.frappe.db, "get_value") as gv:
			iu.validate_customer_voucher(se)
		gv.assert_not_called()

	def test_subcontracting_serialized_item_throws(self):
		se = _Doc(
			customer_voucher_type="Customer Subcontracting",
			items=[_Row(item_code="I-1")],
		)
		with patch.object(iu.frappe.db, "get_value", return_value=1):
			raised, throw = _capture_throw(iu.validate_customer_voucher, se)
		self.assertTrue(raised)
		self.assertIn("Serialized", throw.call_args[0][0])

	def test_subcontracting_non_serialized_passes(self):
		se = _Doc(
			customer_voucher_type="Customer Subcontracting",
			items=[_Row(item_code="I-1")],
		)
		with patch.object(iu.frappe.db, "get_value", return_value=0):
			raised, throw = _capture_throw(iu.validate_customer_voucher, se)
		self.assertFalse(raised)

	def test_repair_batch_item_throws(self):
		se = _Doc(
			customer_voucher_type="Customer Repair", items=[_Row(item_code="I-1")]
		)
		with patch.object(iu.frappe.db, "get_value", return_value=1):
			raised, throw = _capture_throw(iu.validate_customer_voucher, se)
		self.assertTrue(raised)
		self.assertIn("Batch", throw.call_args[0][0])

	def test_sample_goods_manufacturing_warehouse_throws(self):
		se = _Doc(
			customer_voucher_type="Customer Sample Goods",
			items=[
				_Row(
					item_code="I-1",
					t_warehouse="WH-MFG",
					manufacturing_operation="MOP-1",
				)
			],
		)
		with patch.object(iu.frappe.db, "get_value", return_value="Manufacturing"):
			raised, throw = _capture_throw(iu.validate_customer_voucher, se)
		self.assertTrue(raised)
		self.assertIn("Manufacturing Type warehouse", throw.call_args[0][0])

	def test_timeslot_no_freeze(self):
		se = _Doc(company="GE")
		company_doc = frappe._dict(custom_freeze_entries=0)
		with patch.object(iu.frappe, "get_cached_doc", return_value=company_doc):
			self.assertTrue(iu.in_configured_timeslot(se))

	def test_timeslot_role_exempt(self):
		se = _Doc(company="GE")
		company_doc = frappe._dict(
			custom_freeze_entries=1,
			custom_ignore_freeze_for_role="Accounts Manager",
		)
		with patch.object(
			iu.frappe, "get_cached_doc", return_value=company_doc
		), patch.object(iu.frappe, "get_roles", return_value=["Accounts Manager"]):
			self.assertTrue(iu.in_configured_timeslot(se))

	def test_timeslot_monthly_not_end_of_month(self):
		se = _Doc(company="GE")
		company_doc = frappe._dict(
			custom_freeze_entries=1,
			custom_ignore_freeze_for_role=None,
			custom_freeze_type="Monthly",
			custom_end_of_month=1,
		)
		with patch.object(
			iu.frappe, "get_cached_doc", return_value=company_doc
		), patch.object(iu, "is_last_day_of_the_month", return_value=False):
			self.assertTrue(iu.in_configured_timeslot(se))


# ----------------------------------------------------- batch_rename.create_parent_batches
class TestCreateParentBatches(_StockEntryTestCase):
	def _run(self, doc, serial="01", receipt_type=None, flagged=(), non_batch=()):
		"""``receipt_type`` stands in for ``get_customer_gold_receipt_type()``: the configured
		Stock Entry Type while the Customer Gold flow is on, ``None`` while it is off.
		``flagged`` is the item codes whose Item master has "Inventory Type Can be Customer
		Goods" ticked. ``non_batch`` is the flagged codes whose Item has no batches
		(``has_batch_no`` off); every other flagged code is batch controlled.

		All three are pinned rather than left to the site. Unpatched they read Subcontracting
		Settings and ``tabItem``, which is both a real query inside a suite whose contract is
		"every DB access is patched" and a result that changes with site data. The default --
		flow off, nothing flagged -- is the state of every site but kg-gk, so the legacy cases
		below assert legacy behaviour deterministically.

		The eligibility helper is a recording fake left on ``self.eligibility``. It takes the
		real helper's signature and, like its ``has_batch_no`` filter, drops ``non_batch``
		codes when asked for ``batch_controlled`` items. Production passes it a generator, so
		each call's codes are materialised onto ``self.eligibility_codes`` and its keyword
		onto ``self.eligibility_kwargs`` for tests that assert on them.
		"""
		inserted = []
		self.eligibility_codes = []
		self.eligibility_kwargs = []

		def _new_doc(doctype):
			batch = frappe._dict()
			batch.insert = MagicMock()
			inserted.append(batch)
			return batch

		def _eligible(item_codes, batch_controlled=False):
			codes = list(item_codes)
			self.eligibility_codes.append(codes)
			self.eligibility_kwargs.append({"batch_controlled": batch_controlled})
			return {
				code
				for code in codes
				if code in flagged and not (batch_controlled and code in non_batch)
			}

		self.eligibility = MagicMock(side_effect=_eligible)
		mock_dt = MagicMock()
		mock_dt.today.return_value = datetime(2023, 5, 15)

		with patch.object(
			batch_rename, "get_year_code", return_value="A"
		), patch.object(
			batch_rename, "get_next_serial", return_value=serial
		), patch.object(
			batch_rename, "_source_row_rate", return_value=100.0
		), patch.object(
			batch_rename.frappe, "new_doc", side_effect=_new_doc
		), patch.object(
			batch_rename.frappe.db, "exists", return_value=False
		), patch.object(
			batch_rename, "get_customer_gold_receipt_type", return_value=receipt_type
		), patch.object(
			batch_rename, "get_customer_goods_eligible_items", new=self.eligibility
		), patch.object(batch_rename, "datetime", mock_dt):
			batch_rename.create_parent_batches(doc, method=None)
		return inserted

	def _se(self, items):
		return _Doc(
			doctype="Stock Entry",
			stock_entry_type="Customer Goods Received",
			_customer="CUST-1",
			name="SE-1",
			items=items,
		)

	def test_skips_non_se_doctype(self):
		inserted = self._run(_Doc(doctype="Sales Order"))
		self.assertEqual(inserted, [])

	def test_skips_non_24kt_item(self):
		doc = self._se([_Row(item_code="M-G-18KT", batch_no=None, customer=None)])
		inserted = self._run(doc)
		self.assertEqual(inserted, [])

	def test_skips_item_with_existing_batch(self):
		doc = self._se(
			[_Row(item_code="24KT-GOLD", batch_no="B-EXIST", customer="CUST-1")]
		)
		inserted = self._run(doc)
		self.assertEqual(inserted, [])

	def test_skips_without_customer(self):
		doc = _Doc(
			doctype="Stock Entry",
			stock_entry_type="Customer Goods Received",
			_customer=None,
			name="SE-1",
			items=[
				_Row(item_code="24KT-GOLD", batch_no=None, customer=None, name="ROW-1")
			],
		)
		inserted = self._run(doc)
		self.assertEqual(inserted, [])

	def test_mints_batch_for_24kt_row(self):
		row = _Row(
			item_code="24KT-GOLD",
			batch_no=None,
			customer="CUST-1",
			name="ROW-1",
			custom_metal_rate=None,
			basic_rate=100.0,
		)
		doc = self._se([row])
		inserted = self._run(doc)
		self.assertEqual(len(inserted), 1)
		batch = inserted[0]
		expected = "CUST-1-A05-24KT-GOLD-01"
		self.assertEqual(batch.batch_id, expected)
		self.assertEqual(batch.reference_doctype, "Stock Entry")
		self.assertEqual(batch.reference_name, "SE-1")
		self.assertEqual(batch.custom_voucher_detail_no, "ROW-1")
		self.assertEqual(batch.custom_customer, "CUST-1")
		self.assertEqual(batch.custom_inventory_type, "Customer Goods")
		self.assertEqual(batch.custom_customer_voucher_type, "Customer Subcontracting")
		self.assertEqual(batch.custom_metal_rate, 100.0)
		batch.insert.assert_called_once_with(ignore_permissions=True)
		self.assertEqual(row.batch_no, expected)

	@staticmethod
	def _batch_exists_dispatch():
		"""``frappe.db.exists`` stub that dispatches on the DOCTYPE, not on call order.

		This was ``side_effect=[True, False]`` -- a positional list, meaning "the 1st call is a
		collision, the 2nd is free". That encodes an assumption about how many times the code
		under test calls ``frappe.db.exists`` and in what order, which nothing enforces.

		It broke the moment the Customer Gold capability check was added: that check asks
		``frappe.db.exists("DocType", "Subcontracting Settings")`` on the same path, consumed the
		``True``, and the batch collision probe then got the ``False`` -- so the test saw ``-01``
		as free and the serial never incremented. The production code was right; the stub was
		counting.

		Dispatching on the doctype states the intent directly and survives any new caller.
		"""
		seen = {"batch": 0}

		def _exists(doctype, *args, **kwargs):
			if doctype == "Batch":
				# First probe collides, second is free -- the behaviour under test.
				seen["batch"] += 1
				return seen["batch"] == 1
			# Everything else (DocType lookups, capability checks) genuinely exists.
			return True

		return _exists

	def test_batch_name_collision_increments_serial(self):
		"""Bypasses ``_run`` to drive ``frappe.db.exists`` itself, so it pins the same two
		Customer Gold reads ``_run`` does -- flow off -- instead of reading the site's Settings."""
		doc = self._se(
			[
				_Row(
					item_code="24KT-GOLD",
					batch_no=None,
					customer="CUST-1",
					name="ROW-1",
				)
			]
		)
		mock_dt = MagicMock()
		mock_dt.today.return_value = datetime(2023, 5, 15)

		with patch.object(
			batch_rename, "get_year_code", return_value="A"
		), patch.object(
			batch_rename, "get_next_serial", return_value="01"
		), patch.object(
			batch_rename, "_source_row_rate", return_value=0.0
		), patch.object(batch_rename.frappe, "new_doc") as new_doc, patch.object(
			batch_rename.frappe.db, "exists", side_effect=self._batch_exists_dispatch()
		), patch.object(
			batch_rename, "get_customer_gold_receipt_type", return_value=None
		), patch.object(
			batch_rename, "get_customer_goods_eligible_items"
		) as eligibility, patch.object(batch_rename, "datetime", mock_dt):
			batch_rename.create_parent_batches(doc, method=None)
		expected = "CUST-1-A05-24KT-GOLD-02"
		self.assertEqual(new_doc.return_value.batch_id, expected)
		self.assertEqual(doc.items[0].batch_no, expected)
		eligibility.assert_not_called()


# -------------------------------------------------- validate_metal_properties
class TestValidateMetalProperties(_StockEntryTestCase):
	def _row(
		self,
		item_code="M-G-18KT",
		variant="M",
		mwo=None,
		main_slip=None,
		operation=None,
		inventory_type=None,
	):
		return _Row(
			item_code=item_code,
			custom_variant_of=variant,
			custom_manufacturing_work_order=mwo,
			main_slip=main_slip,
			to_main_slip=None,
			manufacturing_operation=operation,
			inventory_type=inventory_type,
			allow_zero_valuation_rate=None,
		)

	def _mwo(
		self,
		metal_type="Gold",
		metal_touch="18K",
		metal_purity="0.75",
		metal_colour="Yellow",
		**extra,
	):
		data = frappe._dict(
			metal_type=metal_type,
			metal_touch=metal_touch,
			metal_purity=metal_purity,
			metal_colour=metal_colour,
			multicolour=0,
			allowed_colours=None,
		)
		data.update(extra)
		return data

	def _msl(
		self,
		metal_type="Gold",
		metal_touch="18K",
		metal_purity="0.75",
		metal_colour="Yellow",
		check_color=1,
		for_subcontracting=0,
		multicolour=0,
		allowed_colours=None,
		**extra,
	):
		data = frappe._dict(
			metal_type=metal_type,
			metal_touch=metal_touch,
			metal_purity=metal_purity,
			metal_colour=metal_colour,
			check_color=check_color,
			for_subcontracting=for_subcontracting,
			multicolour=multicolour,
			allowed_colours=allowed_colours,
		)
		data.update(extra)
		return data

	def _attrs(
		self,
		metal_type="Gold",
		metal_touch="18K",
		metal_purity="0.75",
		metal_colour="Yellow",
	):
		return [
			{"attribute": "Metal Type", "attribute_value": metal_type},
			{"attribute": "Metal Touch", "attribute_value": metal_touch},
			{"attribute": "Metal Purity", "attribute_value": metal_purity},
			{"attribute": "Metal Colour", "attribute_value": metal_colour},
		]

	def _flags(self, is_manufacturing=0, ignore_work_order=0):
		return frappe._dict(
			custom_is_manufacturing_item=is_manufacturing,
			custom_ignore_work_order=ignore_work_order,
		)

	def _company(self, check_purity="Both", check_colour="Both", check_touch="Both"):
		return frappe._dict(
			check_purity=check_purity,
			check_colour=check_colour,
			check_touch=check_touch,
		)

	def _run(
		self,
		rows,
		*,
		doc_mwo=None,
		doc_manufacturer="MFR-1",
		MANUFACTURER=None,
		mwo=None,
		msl=None,
		item_flags=None,
		item_attrs=None,
		company=None,
	):
		doc = _Doc(
			manufacturing_work_order=doc_mwo,
			manufacturer=doc_manufacturer,
			items=rows,
		)
		calls = []

		def _get_value(doctype, name, *args, **kwargs):
			calls.append((doctype, name))
			if doctype == "Manufacturing Work Order":
				return (mwo or {}).get(name)
			if doctype == "Main Slip":
				return (msl or {}).get(name)
			if doctype == "Item":
				return (item_flags or {}).get(name)
			if doctype == "Manufacturing Setting":
				return company
			return None

		def _get_values(doctype, filters, *args, **kwargs):
			if doctype == "Item Variant Attribute":
				calls.append(("Item Variant Attribute", filters.get("parent")))
				rows = (item_attrs or {}).get(filters.get("parent"), [])
				return [frappe._dict(a) for a in rows]
			return []

		with patch.object(
			se_events.frappe.db, "get_value", side_effect=_get_value
		), patch.object(
			se_events.frappe.db, "get_values", side_effect=_get_values
		), patch.object(se_events, "MANUFACTURER", MANUFACTURER), patch.object(
			se_events.frappe, "throw", side_effect=RuntimeError
		) as throw:
			raised = False
			try:
				se_events.validate_metal_properties(doc)
			except RuntimeError:
				raised = True
		return doc, throw, raised, calls

	def test_clean_mwo_row_passes(self):
		row = self._row(mwo="MWO-1")
		_ignored, throw, raised, _calls = self._run(
			[row],
			mwo={"MWO-1": self._mwo()},
			item_attrs={"M-G-18KT": self._attrs()},
			item_flags={"M-G-18KT": self._flags()},
			company=self._company(),
		)
		self.assertFalse(raised)
		throw.assert_not_called()

	def test_metal_type_mismatch_throws(self):
		row = self._row(mwo="MWO-1")
		_ignored, throw, raised, _calls = self._run(
			[row],
			mwo={"MWO-1": self._mwo(metal_type="Silver")},
			item_attrs={"M-G-18KT": self._attrs()},
			company=self._company(),
		)
		self.assertTrue(raised)
		msg = throw.call_args[0][0]
		self.assertIn("Only Silver Metal type allowed", msg)
		self.assertIn("MWO-1", msg)

	def test_missing_company_validation_throws(self):
		row = self._row(mwo="MWO-1")
		_ignored, throw, raised, _calls = self._run(
			[row],
			mwo={"MWO-1": self._mwo()},
			item_attrs={"M-G-18KT": self._attrs()},
			company=frappe._dict(check_purity="Both", check_colour="Both"),
		)
		self.assertTrue(raised)
		msg = throw.call_args[0][0]
		self.assertIn(
			"Please set all validation options in Manufacturing Settings", msg
		)
		self.assertIn("MFR-1", msg)

	def test_no_company_validations_throws(self):
		row = self._row(mwo="MWO-1")
		_ignored, throw, raised, _calls = self._run(
			[row],
			mwo={"MWO-1": self._mwo()},
			item_attrs={"M-G-18KT": self._attrs()},
			company=None,
		)
		self.assertTrue(raised)
		self.assertIn("Please set all validation options", throw.call_args[0][0])

	def test_doc_manufacturer_used_when_module_default_empty(self):
		row = self._row(mwo="MWO-1")
		_ignored, throw, raised, calls = self._run(
			[row],
			mwo={"MWO-1": self._mwo()},
			item_attrs={"M-G-18KT": self._attrs()},
			company=self._company(),
			MANUFACTURER=None,
		)
		self.assertFalse(raised)
		self.assertEqual(
			[_n for d, _n in calls if d == "Manufacturing Setting"],
			[{"manufacturer": "MFR-1"}],
		)

	def test_module_manufacturer_takes_precedence(self):
		row = self._row(mwo="MWO-1")
		_ignored, throw, raised, calls = self._run(
			[row],
			mwo={"MWO-1": self._mwo()},
			item_attrs={"M-G-18KT": self._attrs()},
			company=self._company(),
			MANUFACTURER="MFR-DEFAULT",
		)
		self.assertFalse(raised)
		self.assertEqual(
			[_n for d, _n in calls if d == "Manufacturing Setting"],
			[{"manufacturer": "MFR-DEFAULT"}],
		)

	def test_touch_purity_colour_mismatches_aggregate_in_mwo_message(self):
		row = self._row(mwo="MWO-1")
		_ignored, throw, raised, _calls = self._run(
			[row],
			mwo={
				"MWO-1": self._mwo(
					metal_touch="14K", metal_purity="0.58", metal_colour="White"
				)
			},
			item_attrs={"M-G-18KT": self._attrs()},
			item_flags={"M-G-18KT": self._flags()},
			company=self._company(),
		)
		self.assertTrue(raised)
		msg = throw.call_args[0][0]
		self.assertIn("Metal Touch", msg)
		self.assertIn("Metal Purity", msg)
		self.assertIn("Metal Colour", msg)
		self.assertIn("MWO-1", msg)

	def test_ignore_work_order_skips_colour_check(self):
		row = self._row(mwo="MWO-1")
		_ignored, throw, raised, _calls = self._run(
			[row],
			mwo={"MWO-1": self._mwo(metal_colour="White")},
			item_attrs={"M-G-18KT": self._attrs()},
			item_flags={"M-G-18KT": self._flags(ignore_work_order=1)},
			company=self._company(),
		)
		self.assertFalse(raised)
		throw.assert_not_called()

	def test_manufacturing_item_skips_touch_and_purity(self):
		row = self._row(mwo="MWO-1")
		_ignored, throw, raised, _calls = self._run(
			[row],
			mwo={"MWO-1": self._mwo(metal_touch="14K", metal_purity="0.58")},
			item_attrs={"M-G-18KT": self._attrs()},
			item_flags={"M-G-18KT": self._flags(is_manufacturing=1)},
			company=self._company(),
		)
		self.assertFalse(raised)
		throw.assert_not_called()

	def test_check_touch_variant_gate_skips_touch(self):
		row = self._row(mwo="MWO-1")
		_ignored, throw, raised, _calls = self._run(
			[row],
			mwo={"MWO-1": self._mwo(metal_touch="14K")},
			item_attrs={"M-G-18KT": self._attrs()},
			company=self._company(check_touch="F"),
		)
		self.assertFalse(raised)
		throw.assert_not_called()

	def test_multiple_mwos_per_item_all_validated(self):
		row1 = self._row(mwo="MWO-1")
		row2 = self._row(mwo="MWO-2")
		_ignored, throw, raised, _calls = self._run(
			[row1, row2],
			mwo={
				"MWO-1": self._mwo(metal_touch="14K"),
				"MWO-2": self._mwo(),
			},
			item_attrs={"M-G-18KT": self._attrs()},
			item_flags={"M-G-18KT": self._flags()},
			company=self._company(),
		)
		self.assertTrue(raised)
		msg = throw.call_args[0][0]
		self.assertIn("MWO-1", msg)
		self.assertNotIn("MWO-2", msg)

	def test_doc_manufacturing_work_order_fetched_once(self):
		row = self._row(mwo="MWO-1")
		_ignored, throw, raised, calls = self._run(
			[row],
			doc_mwo="MWO-1",
			mwo={"MWO-1": self._mwo()},
			item_attrs={"M-G-18KT": self._attrs()},
			item_flags={"M-G-18KT": self._flags()},
			company=self._company(),
		)
		self.assertFalse(raised)
		self.assertEqual(
			[_n for d, _n in calls if d == "Manufacturing Work Order"], ["MWO-1"]
		)

	def test_same_item_two_rows_builds_item_data_once(self):
		row1 = self._row(mwo="MWO-1", operation="MOP-1", main_slip="MSL-1")
		row2 = self._row(mwo="MWO-1", operation="MOP-2", main_slip="MSL-2")
		_ignored, throw, raised, calls = self._run(
			[row1, row2],
			mwo={"MWO-1": self._mwo()},
			msl={
				"MSL-1": self._msl(for_subcontracting=1),
				"MSL-2": self._msl(for_subcontracting=1),
			},
			item_attrs={"M-G-18KT": self._attrs()},
			item_flags={"M-G-18KT": self._flags()},
			company=self._company(),
		)
		self.assertFalse(raised)
		self.assertEqual(
			[_n for d, _n in calls if d == "Item Variant Attribute"],
			["M-G-18KT"],
		)

	def test_customer_goods_sets_allow_zero_valuation_rate(self):
		row = self._row(variant="D", inventory_type="Customer Goods")
		doc, _throw, raised, _calls = self._run(
			[row],
			company=self._company(),
		)
		self.assertFalse(raised)
		self.assertEqual(row.allow_zero_valuation_rate, 1)

	def test_skips_row_without_mwo_or_main_slip(self):
		row = self._row()
		_ignored, throw, raised, calls = self._run(
			[row],
			company=self._company(),
		)
		self.assertFalse(raised)
		throw.assert_not_called()
		self.assertNotIn(("Item", "M-G-18KT"), calls)

	def test_skips_row_with_non_mf_variant(self):
		row = self._row(variant="D", mwo="MWO-1")
		_ignored, throw, raised, calls = self._run(
			[row],
			company=self._company(),
		)
		self.assertFalse(raised)
		throw.assert_not_called()
		self.assertNotIn(("Manufacturing Work Order", "MWO-1"), calls)

	def test_msl_touch_purity_colour_mismatches_aggregate(self):
		row = self._row(main_slip="MSL-1")
		_ignored, throw, raised, _calls = self._run(
			[row],
			msl={
				"MSL-1": self._msl(
					metal_touch="14K", metal_purity="0.58", metal_colour="White"
				)
			},
			item_attrs={"M-G-18KT": self._attrs()},
			company=self._company(),
		)
		self.assertTrue(raised)
		msg = throw.call_args[0][0]
		self.assertIn("Metal Touch", msg)
		self.assertIn("Metal Purity", msg)
		self.assertIn("Metal Colour", msg)
		self.assertIn("MSL-1", msg)

	def test_msl_for_subcontracting_skips_checks(self):
		row = self._row(main_slip="MSL-1")
		_ignored, throw, raised, _calls = self._run(
			[row],
			msl={
				"MSL-1": self._msl(
					metal_touch="14K",
					metal_purity="0.58",
					metal_colour="White",
					for_subcontracting=1,
				)
			},
			item_attrs={"M-G-18KT": self._attrs()},
			company=self._company(),
		)
		self.assertFalse(raised)
		throw.assert_not_called()

	def test_msl_colour_mismatch_needs_check_color(self):
		row = self._row(main_slip="MSL-1")
		_ignored, throw, raised, _calls = self._run(
			[row],
			msl={"MSL-1": self._msl(metal_colour="White", check_color=0)},
			item_attrs={"M-G-18KT": self._attrs()},
			company=self._company(),
		)
		self.assertFalse(raised)
		throw.assert_not_called()

	def test_msl_without_metal_colour_skips_all_checks(self):
		row = self._row(main_slip="MSL-1")
		_ignored, throw, raised, _calls = self._run(
			[row],
			msl={"MSL-1": self._msl(metal_touch="14K", metal_colour=None)},
			item_attrs={"M-G-18KT": self._attrs()},
			company=self._company(),
		)
		self.assertFalse(raised)
		throw.assert_not_called()

	def test_msl_multicolour_valid_match_passes(self):
		row = self._row(main_slip="MSL-1")
		_ignored, throw, raised, _calls = self._run(
			[row],
			msl={"MSL-1": self._msl(multicolour=1, allowed_colours=["Y"])},
			item_attrs={"M-G-18KT": self._attrs()},
			company=self._company(),
		)
		self.assertFalse(raised)
		throw.assert_not_called()

	def test_msl_multicolour_invalid_code_throws(self):
		row = self._row(main_slip="MSL-1")
		_ignored, throw, raised, _calls = self._run(
			[row],
			msl={"MSL-1": self._msl(multicolour=1, allowed_colours=["X"])},
			item_attrs={"M-G-18KT": self._attrs()},
			company=self._company(),
		)
		self.assertTrue(raised)
		msg = throw.call_args[0][0]
		self.assertIn("Invalid color code <b>X</b>", msg)
		self.assertIn("MSL-1", msg)

	def test_msl_multicolour_no_match_throws(self):
		row = self._row(main_slip="MSL-1")
		_ignored, throw, raised, _calls = self._run(
			[row],
			msl={"MSL-1": self._msl(multicolour=1, allowed_colours=["W", "P"])},
			item_attrs={"M-G-18KT": self._attrs()},
			company=self._company(),
		)
		self.assertTrue(raised)
		self.assertIn("Metal properties in MSL", throw.call_args[0][0])

	def test_msl_multicolour_no_check_color_no_throw(self):
		row = self._row(main_slip="MSL-1")
		_ignored, throw, raised, _calls = self._run(
			[row],
			msl={
				"MSL-1": self._msl(multicolour=1, allowed_colours=["W"], check_color=0)
			},
			item_attrs={"M-G-18KT": self._attrs()},
			company=self._company(),
		)
		self.assertFalse(raised)
		throw.assert_not_called()

	def test_mop_resolved_via_operation_to_msl_map(self):
		row = self._row(operation="MOP-1", main_slip="MSL-1")
		_ignored, throw, raised, _calls = self._run(
			[row],
			msl={"MSL-1": self._msl(metal_touch="14K")},
			item_attrs={"M-G-18KT": self._attrs()},
			company=self._company(),
		)
		self.assertTrue(raised)
		msg = throw.call_args[0][0]
		self.assertIn("Metal Touch", msg)
		self.assertIn("MSL-1", msg)

	def test_operation_without_msl_skipped(self):
		row = self._row(mwo="MWO-1", operation="MOP-1")
		_ignored, throw, raised, _calls = self._run(
			[row],
			mwo={"MWO-1": self._mwo()},
			item_attrs={"M-G-18KT": self._attrs()},
			company=self._company(),
		)
		self.assertFalse(raised)
		throw.assert_not_called()


# -------------------------------------------------- get_receive_work_order_batch
class TestGetReceiveWorkOrderBatch(_StockEntryTestCase):
	def _row(self, operation="MOP-1", item_code="ITM-1", batch_no=None):
		return _Row(
			manufacturing_operation=operation,
			item_code=item_code,
			batch_no=batch_no,
		)

	def _run(self, rows, batch="B-1"):
		se = _Doc(items=rows)
		with patch.object(se_events.frappe.db, "get_value", return_value=batch) as gv:
			se_events.get_receive_work_order_batch(se)
		return gv

	def test_keeps_existing_batch_without_query(self):
		row = self._row(batch_no="B-X")
		gv = self._run([row])
		gv.assert_not_called()
		self.assertEqual(row.batch_no, "B-X")


# -------------------------------------------------------- allow_zero_valuation
class TestAllowZeroValuation(_StockEntryTestCase):
	def test_sets_rate_for_customer_goods_row(self):
		row = _Row(inventory_type="Customer Goods", allow_zero_valuation_rate=None)
		se_events.allow_zero_valuation(_Doc(items=[row]))
		self.assertEqual(row.allow_zero_valuation_rate, 1)

	def test_skips_other_inventory_types(self):
		rows = [
			_Row(inventory_type=None, allow_zero_valuation_rate=None),
			_Row(inventory_type="Regular Stock", allow_zero_valuation_rate=None),
		]
		se_events.allow_zero_valuation(_Doc(items=rows))
		for row in rows:
			self.assertIsNone(row.allow_zero_valuation_rate)


# ---------------------------------------------- consume_stock_reservation_entry
class TestConsumeStockReservationEntry(_StockEntryTestCase):
	def _sb_entry(self, qty):
		entry = _Row(qty=qty)
		entry.db_update = MagicMock()
		return entry

	def _sre(self, **attrs):
		defaults = {
			"flags": frappe._dict(),
			"reservation_based_on": "Serial and Batch",
			"sb_entries": [],
			"reserved_qty": 5,
			"item_code": "ITM-1",
			"warehouse": "WH-1",
		}
		defaults.update(attrs)
		sre = _Doc(**defaults)
		sre.db_set = MagicMock()
		sre.update_status = MagicMock()
		sre.update_reserved_qty_in_voucher = MagicMock()
		return sre

	def _run(self, sre, update_bin=True):
		bin_doc = MagicMock()
		self.release = MagicMock()
		with patch(
			"erpnext.stock.utils.get_or_make_bin", return_value="BIN-1"
		) as gomb, patch.object(
			se_events.frappe, "get_cached_doc", return_value=bin_doc
		) as gcd, patch(
			"jewellery_erpnext.customer_subcontracting.customer_gold_fulfilment.release_consumed_allocation",
			self.release,
		):
			se_events.consume_stock_reservation_entry(sre, update_bin=update_bin)
		return bin_doc, gomb, gcd

	def test_the_orders_reserved_qty_is_recomputed(self):
		"""F30: ERPNext recomputes it on submit and cancel; consumption skipped it."""
		sre = self._sre()
		self._run(sre, update_bin=False)
		sre.update_reserved_qty_in_voucher.assert_called_once_with(
			update_modified=False
		)

	def test_the_customers_gold_is_released(self):
		"""F29: a consumed reservation releases its customer-gold allocation, as a cancel does."""
		sre = self._sre()
		self._run(sre, update_bin=False)
		self.release.assert_called_once_with(sre)

	def test_updates_sb_entries_delivered_qty(self):
		entries = [self._sb_entry(2), self._sb_entry(3)]
		sre = self._sre(sb_entries=entries)
		bin_doc, gomb, gcd = self._run(sre)
		self.assertEqual([e.delivered_qty for e in entries], [2.0, 3.0])
		for entry in entries:
			entry.db_update.assert_called_once()

	def test_sets_delivered_qty_and_status(self):
		sre = self._sre()
		bin_doc, gomb, gcd = self._run(sre)
		self.assertTrue(sre.flags.ignore_permissions)
		sre.db_set.assert_called_once_with("delivered_qty", 5.0, update_modified=True)
		self.assertEqual(sre.delivered_qty, 5.0)
		sre.update_status.assert_called_once_with(status="Delivered")

	def test_update_bin_true_refreshes_bin(self):
		bin_doc, gomb, gcd = self._run(self._sre())
		gomb.assert_called_once_with("ITM-1", "WH-1")
		gcd.assert_called_once_with("Bin", "BIN-1")
		bin_doc.update_reserved_stock.assert_called_once()

	def test_update_bin_false_skips_bin(self):
		bin_doc, gomb, gcd = self._run(self._sre(), update_bin=False)
		gomb.assert_not_called()
		gcd.assert_not_called()
		bin_doc.update_reserved_stock.assert_not_called()

	def test_non_sb_basis_skips_child_loop(self):
		entry = self._sb_entry(2)
		sre = self._sre(reservation_based_on="Item", sb_entries=[entry])
		bin_doc, gomb, gcd = self._run(sre)
		self.assertNotIn("delivered_qty", entry.__dict__)
		entry.db_update.assert_not_called()

	def test_empty_sb_entries_skips_child_loop(self):
		sre = self._sre(sb_entries=[])
		bin_doc, gomb, gcd = self._run(sre)
		sre.db_set.assert_called_once_with("delivered_qty", 5.0, update_modified=True)


def _department_receipt_stub(reads, stock_entries=None, mr_item_warehouse=None):
	"""A keyed ``frappe.db.get_value`` for the End Transit mappers.

	Answers the Material Request lookup of a Transfer to Department (stamped
	``custom_department_transfer_se`` = SE-DEPT-1, destination WH-DEST), plus the
	optional Stock Entry / Material Request Item reads; everything else falls through.
	"""
	real_get_value = frappe.db.get_value
	stock_entries = stock_entries or {}

	def _get_value(doctype, filters=None, fieldname="name", *args, **kwargs):
		if doctype == "Material Request":
			reads.append(filters)
			if filters == {
				"custom_department_transfer_se": "SE-DEPT-1",
				"docstatus": 1,
			}:
				return "WH-DEST"
			return None
		if doctype == "Stock Entry" and filters in stock_entries:
			return stock_entries[filters]
		if doctype == "Material Request Item" and mr_item_warehouse:
			return mr_item_warehouse
		return real_get_value(doctype, filters, fieldname, *args, **kwargs)

	return _get_value


class _RemainingTransitQtyCases:
	"""Shared by both End Transit mappers (``_run`` comes from the test class).

	Each receipt maps only what the source row has not handed over yet, in the row's own
	UOM: ERPNext keeps ``transferred_qty`` in stock UOM, so the remainder is
	``(transfer_qty - transferred_qty) / conversion_factor``, and a fully received row is
	not mapped at all. Mapping the original ``qty`` again made a second End Transit exceed
	the source.
	"""

	def _row_rules(self):
		source = _Doc(stock_entry_type="Material Transfer", name="SE-OUT-1")
		target = _Doc(stock_entry_type="Material Transfer")
		target.set_missing_values = MagicMock()
		_, kwargs = self._run(source, target)
		detail = kwargs["map_dict"]["Stock Entry Detail"]
		return detail["postprocess"], detail["condition"]

	def _receive(self, **row):
		update_item, _ = self._row_rules()
		source_row = _Row(
			item_code="ITM-1",
			t_warehouse="WH-TRANSIT",
			material_request=None,
			material_request_item=None,
			**row,
		)
		target_row = _Row()
		source_parent = _Doc(
			stock_entry_type="Material Transfer",
			name="SE-OUT-1",
			custom_material_request_reference=None,
		)
		update_item(source_row, target_row, source_parent)
		return target_row

	def test_second_receipt_maps_only_the_remaining_qty(self):
		"""10 sent, 4 already received: the next End Transit carries 6."""
		target_row = self._receive(
			qty=10, transfer_qty=10, transferred_qty=4, conversion_factor=1
		)
		self.assertEqual(target_row.qty, 6)

	def test_remaining_qty_is_converted_back_to_the_row_uom(self):
		"""5 boxes of 2 = 10 in stock UOM, 4 received: 6 left, which is 3 boxes."""
		target_row = self._receive(
			qty=5, transfer_qty=10, transferred_qty=4, conversion_factor=2
		)
		self.assertEqual(target_row.qty, 3)

	def test_fully_received_rows_are_not_mapped_again(self):
		_, condition = self._row_rules()
		self.assertFalse(condition(_Row(transfer_qty=10, transferred_qty=10)))
		self.assertTrue(condition(_Row(transfer_qty=10, transferred_qty=4)))


# -------------------------------------------------------- make_stock_in_entry
class TestMakeStockInEntry(_RemainingTransitQtyCases, _StockEntryTestCase):
	def _run(self, source, target):
		return _run_mapped(se_events.make_stock_in_entry, source, target)

	def test_customer_goods_received_to_issue(self):
		source = _Doc(stock_entry_type="Customer Goods Received", name="SE-1")
		target = _Doc(stock_entry_type="Customer Goods Received")
		target.set_missing_values = MagicMock()
		res, _ = self._run(source, target)
		self.assertEqual(res.stock_entry_type, "Customer Goods Issue")
		self.assertEqual(res.purpose, "Material Issue")
		self.assertEqual(res.custom_cg_issue_against, "SE-1")
		res.set_missing_values.assert_called_once()

	def test_customer_goods_issue_to_received(self):
		source = _Doc(stock_entry_type="Customer Goods Issue", name="SE-1")
		target = _Doc(stock_entry_type="Customer Goods Issue")
		target.set_missing_values = MagicMock()
		res, _ = self._run(source, target)
		self.assertEqual(res.stock_entry_type, "Customer Goods Received")
		self.assertEqual(res.purpose, "Material Receipt")
		res.set_missing_values.assert_called_once()

	def test_customer_goods_transfer(self):
		source = _Doc(stock_entry_type="Customer Goods Transfer", name="SE-1")
		target = _Doc(stock_entry_type="Some Other")
		target.set_missing_values = MagicMock()
		res, _ = self._run(source, target)
		self.assertEqual(res.stock_entry_type, "Customer Goods Transfer")
		self.assertEqual(res.purpose, "Material Transfer")

	def test_update_item(self):
		source = _Doc(stock_entry_type="Other")
		target = _Doc(stock_entry_type="Other")
		target.set_missing_values = MagicMock()
		res, kwargs = self._run(source, target)
		update_item = kwargs["map_dict"]["Stock Entry Detail"]["postprocess"]

		source_parent = _Doc(custom_material_request_reference="MR-1")
		source_row = _Row(
			item_code="ITM-1",
			t_warehouse="WH-SRC",
			qty=5,
			transfer_qty=5,
			conversion_factor=1,
		)
		target_row = _Row()
		mr_doc = _Doc(items=[_Row(item_code="ITM-1", warehouse="WH-MR")])

		with patch.object(se_events.frappe, "get_doc", return_value=mr_doc):
			update_item(source_row, target_row, source_parent)

		self.assertEqual(target_row.t_warehouse, "WH-MR")
		self.assertEqual(target_row.s_warehouse, "WH-SRC")
		self.assertEqual(target_row.qty, 5)

	def test_department_transfer_is_received_into_its_destination(self):
		"""make_department_transfer_stock_entry sends through the destination's transit
		warehouse and carries no custom_material_request_reference; the request stamped
		with it names where End Transit lands the material. Looked up once, not per row."""
		source = _Doc(
			stock_entry_type="Material Transfer (DEPARTMENT)", name="SE-DEPT-1"
		)
		target = _Doc(stock_entry_type="Material Transfer (DEPARTMENT)")
		target.set_missing_values = MagicMock()
		_, kwargs = self._run(source, target)
		update_item = kwargs["map_dict"]["Stock Entry Detail"]["postprocess"]

		source_parent = _Doc(
			stock_entry_type="Material Transfer (DEPARTMENT)",
			name="SE-DEPT-1",
			custom_material_request_reference=None,
		)
		source_rows = [
			_Row(
				item_code="ITM-1",
				t_warehouse="WH-TRANSIT",
				qty=5,
				transfer_qty=5,
				conversion_factor=1,
			),
			_Row(
				item_code="ITM-2",
				t_warehouse="WH-TRANSIT",
				qty=2,
				transfer_qty=2,
				conversion_factor=1,
			),
		]
		target_rows = [_Row(), _Row()]
		reads = []

		with patch.object(
			se_events.frappe.db,
			"get_value",
			side_effect=_department_receipt_stub(reads),
		):
			for source_row, target_row in zip(source_rows, target_rows):
				update_item(source_row, target_row, source_parent)

		self.assertEqual([r.t_warehouse for r in target_rows], ["WH-DEST", "WH-DEST"])
		self.assertEqual([r.s_warehouse for r in target_rows], ["WH-TRANSIT"] * 2)
		self.assertEqual(len(reads), 1)

	def test_other_transit_types_are_not_looked_up(self):
		source = _Doc(stock_entry_type="Customer Goods Transfer", name="SE-CGT-1")
		target = _Doc(stock_entry_type="Customer Goods Transfer")
		target.set_missing_values = MagicMock()
		_, kwargs = self._run(source, target)
		update_item = kwargs["map_dict"]["Stock Entry Detail"]["postprocess"]

		source_parent = _Doc(
			stock_entry_type="Customer Goods Transfer",
			name="SE-CGT-1",
			custom_material_request_reference=None,
		)
		target_row = _Row()
		reads = []
		with patch.object(
			se_events.frappe.db,
			"get_value",
			side_effect=_department_receipt_stub(reads),
		):
			update_item(
				_Row(
					item_code="ITM-1",
					t_warehouse="WH-T",
					qty=1,
					transfer_qty=1,
					conversion_factor=1,
				),
				target_row,
				source_parent,
			)

		self.assertEqual(target_row.t_warehouse, "")
		self.assertEqual(reads, [])


# ---------------------------------------- make_stock_in_entry_on_transit_entry
class TestMakeStockInEntryOnTransitEntry(
	_RemainingTransitQtyCases, _StockEntryTestCase
):
	def _run(self, source, target):
		return _run_mapped(
			se_events.make_stock_in_entry_on_transit_entry, source, target
		)

	def test_set_missing_values(self):
		source = _Doc(stock_entry_type="Material Transfer")
		target = _Doc()
		target.set_missing_values = MagicMock()
		res, _ = self._run(source, target)
		self.assertEqual(res.stock_entry_type, "Material Transfer")
		res.set_missing_values.assert_called_once()

	def test_update_item(self):
		source = _Doc(stock_entry_type="Material Transfer")
		target = _Doc()
		target.set_missing_values = MagicMock()
		res, kwargs = self._run(source, target)
		update_item = kwargs["map_dict"]["Stock Entry Detail"]["postprocess"]

		source_parent = _Doc()
		source_row = _Row(
			material_request_item="MRI-1",
			material_request="MR-1",
			t_warehouse="WH-SRC",
			qty=10,
			transfer_qty=10,
			transferred_qty=2,
			conversion_factor=1,
		)
		target_row = _Row()

		with patch.object(
			se_events.frappe.db, "get_value", return_value=1
		), patch.object(se_events.frappe, "get_value", return_value="WH-MR"):
			update_item(source_row, target_row, source_parent)

		self.assertEqual(target_row.t_warehouse, "WH-MR")
		self.assertEqual(target_row.s_warehouse, "WH-SRC")
		self.assertEqual(target_row.qty, 8)

	def test_department_transfer_is_received_into_its_destination(self):
		"""Its rows' Material Request Item warehouse is the request's old set_warehouse;
		the receipt belongs in custom_destination_warehouse instead."""
		source = _Doc(stock_entry_type="Material Transfer (DEPARTMENT)")
		target = _Doc()
		target.set_missing_values = MagicMock()
		_, kwargs = self._run(source, target)
		update_item = kwargs["map_dict"]["Stock Entry Detail"]["postprocess"]

		source_parent = _Doc(
			stock_entry_type="Material Transfer (DEPARTMENT)", name="SE-DEPT-1"
		)
		source_row = _Row(
			material_request_item="MRI-1",
			material_request="MR-1",
			t_warehouse="WH-TRANSIT",
			qty=3,
			transfer_qty=3,
			transferred_qty=0,
			conversion_factor=1,
		)
		target_row = _Row()
		reads = []

		with patch.object(
			se_events.frappe.db,
			"get_value",
			side_effect=_department_receipt_stub(
				reads,
				stock_entries={"SE-1": 1},
				mr_item_warehouse="WH-OLD-SET",
			),
		):
			update_item(source_row, target_row, source_parent)

		self.assertEqual(target_row.t_warehouse, "WH-DEST")
		self.assertEqual(target_row.s_warehouse, "WH-TRANSIT")
		self.assertEqual(target_row.qty, 3)
		self.assertEqual(len(reads), 1)


# ------------------------------------------------------------- make_mr_on_return
class TestMakeMrOnReturn(_StockEntryTestCase):
	def _run(self, source, target):
		return _run_mapped(se_events.make_mr_on_return, source, target)

	def test_set_missing_values(self):
		source = _Doc(
			stock_entry_type="Customer Goods Transfer",
			items=[_Row(item_code="ITM-1", batch_no="B-1", serial_no="S-1", idx=1)],
		)
		target = _Doc(items=[_Row(item_code="ITM-1", idx=1)])
		target.set_missing_values = MagicMock()
		res, _ = self._run(source, target)
		self.assertEqual(res.material_request_type, "Material Transfer")
		self.assertEqual(res.items[0].custom_batch_no, "B-1")
		self.assertEqual(res.items[0].custom_serial_no, "S-1")
		res.set_missing_values.assert_called_once()

	def test_set_missing_values_copies_every_rows_own_batch_and_serial(self):
		"""Each MR row gets ITS source row's batch/serial, not the last row's."""
		source = _Doc(
			stock_entry_type="Other",
			items=[
				_Row(item_code="ITM-1", batch_no="B-1", serial_no="S-1", idx=1),
				_Row(item_code="ITM-2", batch_no="B-2", serial_no="S-2", idx=2),
				_Row(item_code="ITM-1", batch_no="B-3", serial_no="S-3", idx=3),
			],
		)
		target = _Doc(
			items=[
				_Row(item_code="ITM-1", idx=1),
				_Row(item_code="ITM-2", idx=2),
				_Row(item_code="ITM-1", idx=3),
			]
		)
		target.set_missing_values = MagicMock()
		res, _ = self._run(source, target)
		self.assertEqual(
			[(r.custom_batch_no, r.custom_serial_no) for r in res.items],
			[("B-1", "S-1"), ("B-2", "S-2"), ("B-3", "S-3")],
		)

	def test_update_item(self):
		source = _Doc(stock_entry_type="Other", items=[])
		target = _Doc(items=[])
		target.set_missing_values = MagicMock()
		res, kwargs = self._run(source, target)
		update_item = kwargs["map_dict"]["Stock Entry Detail"]["postprocess"]

		source_parent = _Doc(outgoing_stock_entry="SE-OUT")
		source_row = _Row(
			item_code="ITM-1",
			t_warehouse="WH-T",
			batch_no="B-1",
			creation="2023-01-01 12:00:00.000000",
		)
		target_row = _Row()

		out_se = _Doc(items=[_Row(item_code="ITM-1", s_warehouse="WH-S")])

		with patch.object(
			se_events.frappe, "get_doc", return_value=out_se
		), patch.object(se_events, "get_batch_qty", return_value=15):
			update_item(source_row, target_row, source_parent)

		self.assertEqual(target_row.from_warehouse, "WH-T")
		self.assertEqual(target_row.warehouse, "WH-S")
		self.assertEqual(target_row.qty, 15)


# ---------------------------------- create_material_receipt_for_sales_person
class TestCreateMaterialReceiptForSalesPerson(_StockEntryTestCase):
	def test_creates_receipt_with_filtered_items(self):
		source = _Doc(
			name="SE-1",
			stock_entry_type="Material Issue",
			items=[
				_Row(
					item_code="ITM-1",
					qty=10,
					serial_no="S-1",
					batch_no="B-1",
					s_warehouse="WH-1",
					t_warehouse="WH-2",
				),
				_Row(
					item_code="ITM-2",
					qty=5,
					serial_no="S-2",
					batch_no="B-2",
					s_warehouse="WH-1",
					t_warehouse="WH-2",
				),
			],
		)
		source.as_dict = lambda: {"name": "SE-1"}
		target = _Doc(
			items=[
				_Row(item_code="ITM-1", qty=10, t_warehouse="WH-2", s_warehouse="WH-1"),
				_Row(item_code="ITM-2", qty=5, t_warehouse="WH-2", s_warehouse="WH-1"),
			]
		)
		target.update = MagicMock()
		target.insert = MagicMock()

		def _new_doc(doctype):
			return target

		mock_query = _query_mock(
			side_effect=[
				[se_events.frappe._dict(item_code="ITM-1", quantity=3)],
				[
					se_events.frappe._dict(
						item_code="ITM-1", **{"sum(soic.quantity)": 2}
					)
				],
			]
		)

		with patch.object(
			se_events.frappe, "get_doc", return_value=source
		), patch.object(
			se_events.frappe, "new_doc", side_effect=_new_doc
		), patch.object(
			se_events.frappe.qb, "from_", return_value=mock_query
		), patch.object(
			se_events.frappe.utils, "nowdate", return_value="2023-01-01"
		), patch.object(se_events.frappe.utils, "nowtime", return_value="12:00:00"):
			res = se_events.create_material_receipt_for_sales_person("SE-1")

		self.assertEqual(res.stock_entry_type, "Material Receipt - Sales Person")
		self.assertEqual(res.docstatus, 0)
		self.assertEqual(res.custom_material_return_receipt_number, "SE-1")

		self.assertEqual(len(res.items), 2)
		self.assertEqual(res.items[0].qty, 5)
		self.assertEqual(res.items[1].qty, 5)

		self.assertEqual(res.items[0].serial_no, "S-1")
		self.assertEqual(res.items[0].batch_no, "B-1")
		self.assertEqual(res.items[0].s_warehouse, "WH-2")
		self.assertEqual(res.items[0].t_warehouse, "WH-1")

		target.insert.assert_called_once()


# ------------------------------- create_material_receipt_for_customer_approval
class TestCreateMaterialReceiptForCustomerApproval(_StockEntryTestCase):
	def test_creates_receipt(self):
		source = _Doc(name="SE-1")
		source.as_dict = lambda: {"name": "SE-1"}
		target = _Doc()
		target.name = "NEW-SE"
		target.update = MagicMock()
		target.insert = MagicMock()
		target.append = lambda k, v: getattr(target, k).append(v)
		target.items = []

		def _new_doc(doctype):
			if doctype == "Stock Entry":
				return target

			row = _Row(s_warehouse="", t_warehouse="")

			def _update(d):
				d_items = d.__dict__.items() if hasattr(d, "__dict__") else d.items()
				for k, v in d_items:
					setattr(row, k, v)

			row.update = _update
			return row

		mock_query = _query_mock()
		mock_query.run.return_value = [
			se_events.frappe._dict(item_code="ITM-1", total_quantity=5, serial_no="S-1")
		]

		with patch.object(
			se_events.frappe, "get_doc", return_value=source
		), patch.object(
			se_events.frappe, "new_doc", side_effect=_new_doc
		), patch.object(
			se_events.frappe,
			"get_all",
			return_value=[
				_Row(item_code="ITM-1", s_warehouse="WH-1", t_warehouse="WH-2")
			],
		), patch.object(se_events.frappe.qb, "from_", return_value=mock_query):
			res_name = se_events.create_material_receipt_for_customer_approval(
				"SE-1", "CA-1"
			)

		self.assertEqual(res_name, "NEW-SE")
		self.assertEqual(target.stock_entry_type, "Material Receipt - Sales Person")
		self.assertEqual(target.custom_material_return_receipt_number, "SE-1")
		self.assertEqual(target.custom_customer_approval_reference, "CA-1")

		self.assertEqual(len(target.items), 1)
		self.assertEqual(target.items[0].qty, 5)
		self.assertEqual(target.items[0].serial_no, "S-1")
		self.assertEqual(target.items[0].s_warehouse, "WH-2")

		target.insert.assert_called_once()


# -------------------------------------------------------- convert_metal_purity
class TestConvertMetalPurity(_StockEntryTestCase):
	def test_creates_repack_entry(self):
		f_item = _Doc(
			metal_type="Gold",
			metal_touch="18K",
			metal_purity="0.75",
			metal_colour="Yellow",
			qty=10,
		)
		t_item = _Doc(
			metal_type="Gold",
			metal_touch="14K",
			metal_purity="0.58",
			metal_colour="White",
			qty=15,
		)

		doc = _Doc(items=[])
		doc.append = lambda k, v: getattr(doc, k).append(v)
		doc.save = MagicMock()
		doc.submit = MagicMock()

		with patch.object(
			se_events, "get_item_from_attribute", side_effect=["ITM-F", "ITM-T"]
		), patch.object(se_events.frappe, "new_doc", return_value=doc):
			se_events.convert_metal_purity(f_item, t_item, "WH-S", "WH-T")

		self.assertEqual(doc.stock_entry_type, "Repack")
		self.assertEqual(doc.purpose, "Repack")
		self.assertEqual(doc.inventory_type, "Regular Stock")

		self.assertEqual(len(doc.items), 2)
		self.assertEqual(doc.items[0]["item_code"], "ITM-F")
		self.assertEqual(doc.items[0]["s_warehouse"], "WH-S")
		self.assertEqual(doc.items[0]["t_warehouse"], None)
		self.assertEqual(doc.items[0]["qty"], 10)

		self.assertEqual(doc.items[1]["item_code"], "ITM-T")
		self.assertEqual(doc.items[1]["s_warehouse"], None)
		self.assertEqual(doc.items[1]["t_warehouse"], "WH-T")
		self.assertEqual(doc.items[1]["qty"], 15)

		doc.save.assert_called_once()
		doc.submit.assert_called_once()


# ------------------------------------------- set_target_inventory_dimensions
class _DimRow(_Row):
	"""Stock Entry Detail row that also answers ``.set()`` like a real Document."""

	def set(self, key, value):
		setattr(self, key, value)


class _Meta:
	def __init__(self, fields):
		self._fields = set(fields)

	def has_field(self, fieldname):
		return fieldname in self._fields


_SED_FIELDS = ("inventory_type", "to_inventory_type", "customer", "to_customer")

_INVENTORY_TYPE_DIM = {
	"source_fieldname": "inventory_type",
	"target_fieldname": "inventory_type",
}
_CUSTOMER_DIM = {"source_fieldname": "customer", "target_fieldname": "customer"}


class TestSetTargetInventoryDimensions(_StockEntryTestCase):
	"""ERPNext reads the INWARD leg's dimension off ``to_<field>``; nothing ever wrote it.

	See ``set_target_inventory_dimensions`` -- these pin the two decisions that make the
	fix correct rather than merely present: the mirror overwrites (never falls back with
	``or``), and it is driven off the registered dimension list rather than a hardcoded
	``inventory_type``.
	"""

	def _run(
		self, rows, dimensions=(_INVENTORY_TYPE_DIM,), fields=_SED_FIELDS, docstatus=0
	):
		se = _Doc(docstatus=docstatus, items=list(rows))
		meta = _Meta(fields)
		target = (
			"erpnext.stock.doctype.inventory_dimension.inventory_dimension"
			".get_document_wise_inventory_dimensions"
		)
		with patch(
			target, return_value=[frappe._dict(d) for d in dimensions]
		) as dim_mock, patch.object(
			se_events.frappe, "get_meta", return_value=meta
		) as meta_mock:
			se_events.set_target_inventory_dimensions(se)
		return se, dim_mock, meta_mock

	def test_transfer_row_mirrors_source_onto_target(self):
		row = _DimRow(
			inventory_type="Regular Stock", s_warehouse="WH-A", t_warehouse="WH-B"
		)
		self._run([row])
		self.assertEqual(row.to_inventory_type, "Regular Stock")

	def test_produce_only_row_mirrors(self):
		"""A produce row's own inventory_type IS the ownership of the thing it creates."""
		row = _DimRow(
			inventory_type="Customer Goods", s_warehouse=None, t_warehouse="WH-B"
		)
		self._run([row])
		self.assertEqual(row.to_inventory_type, "Customer Goods")

	def test_consume_only_row_gets_none(self):
		"""No t_warehouse means no inward leg, so the target field must stay empty."""
		row = _DimRow(
			inventory_type="Regular Stock", s_warehouse="WH-A", t_warehouse=None
		)
		self._run([row])
		self.assertIsNone(row.to_inventory_type)

	def test_divergent_existing_target_is_overwritten(self):
		"""The decision test: an ``or`` fallback would preserve "Regular Stock" here.

		The Batch minted by this row reads ``inventory_type``, so a surviving divergent
		target would tag the inward SLE with a lane the batch does not have.
		"""
		row = _DimRow(
			inventory_type="Customer Goods",
			to_inventory_type="Regular Stock",
			s_warehouse="WH-A",
			t_warehouse="WH-B",
		)
		self._run([row])
		self.assertEqual(row.to_inventory_type, "Customer Goods")

	def test_blank_string_source_normalises_to_none(self):
		"""'' vs None is a false mismatch: the validator compares with ``!=``."""
		row = _DimRow(inventory_type="", s_warehouse="WH-A", t_warehouse="WH-B")
		self._run([row])
		self.assertIsNone(row.to_inventory_type)

	def test_stale_target_cleared_when_t_warehouse_removed(self):
		row = _DimRow(
			inventory_type="Regular Stock",
			to_inventory_type="Regular Stock",
			s_warehouse="WH-A",
			t_warehouse=None,
		)
		self._run([row])
		self.assertIsNone(row.to_inventory_type)

	def test_no_dimensions_registered_short_circuits(self):
		row = _DimRow(
			inventory_type="Regular Stock", s_warehouse="WH-A", t_warehouse="WH-B"
		)
		_, _, meta_mock = self._run([row], dimensions=())
		meta_mock.assert_not_called()
		self.assertFalse(hasattr(row, "to_inventory_type"))

	def test_cancelled_document_short_circuits(self):
		row = _DimRow(
			inventory_type="Regular Stock", s_warehouse="WH-A", t_warehouse="WH-B"
		)
		_, dim_mock, _ = self._run([row], docstatus=2)
		dim_mock.assert_not_called()
		self.assertFalse(hasattr(row, "to_inventory_type"))

	def test_source_already_prefixed_to_is_skipped(self):
		"""stock_controller reads both legs off the same field for such a dimension."""
		row = _DimRow(
			to_inventory_type="Regular Stock", s_warehouse="WH-A", t_warehouse="WH-B"
		)
		self._run([row], dimensions=({"source_fieldname": "to_inventory_type"},))
		self.assertEqual(row.to_inventory_type, "Regular Stock")

	def test_missing_target_field_skips_only_that_dimension(self):
		"""``to_customer`` ships from gke_customization only -- absence must not break the rest."""
		row = _DimRow(
			inventory_type="Customer Goods",
			customer="CUST-001",
			s_warehouse="WH-A",
			t_warehouse="WH-B",
		)
		self._run(
			[row],
			dimensions=(_INVENTORY_TYPE_DIM, _CUSTOMER_DIM),
			fields=("inventory_type", "to_inventory_type", "customer"),
		)
		self.assertEqual(row.to_inventory_type, "Customer Goods")
		self.assertFalse(hasattr(row, "to_customer"))

	def test_both_registered_dimensions_are_mirrored(self):
		"""kg-gk and alfarsi register Customer as well as Inventory Type."""
		row = _DimRow(
			inventory_type="Customer Goods",
			customer="CUST-001",
			s_warehouse="WH-A",
			t_warehouse="WH-B",
		)
		self._run([row], dimensions=(_INVENTORY_TYPE_DIM, _CUSTOMER_DIM))
		self.assertEqual(row.to_inventory_type, "Customer Goods")
		self.assertEqual(row.to_customer, "CUST-001")

	def test_every_row_is_visited(self):
		rows = [
			_DimRow(
				inventory_type="Regular Stock", s_warehouse="WH-A", t_warehouse="WH-B"
			),
			_DimRow(
				inventory_type="Customer Goods", s_warehouse=None, t_warehouse="WH-C"
			),
			_DimRow(
				inventory_type="Regular Stock", s_warehouse="WH-A", t_warehouse=None
			),
		]
		self._run(rows)
		self.assertEqual(
			[r.to_inventory_type for r in rows],
			["Regular Stock", "Customer Goods", None],
		)


# ------------------------------------------- work order <-> operation link integrity
# Synthetic names only. MWO-A and MWO-B are sibling work orders of one PMO (the split halves of
# one piece); MWO-C belongs to another PMO. Each owns the operations named after it.
_OWNERS = {
	"MOP-A1": "MWO-A",
	"MOP-A2": "MWO-A",
	"MOP-B1": "MWO-B",
	"MOP-C1": "MWO-C",
}
_MT_WO = "Material Transfer (WORK ORDER)"


def _fake_mop_owners(owners=_OWNERS):
	"""A ``mop_owners`` stand-in that matches names the way MariaDB does (trimmed, any case)."""

	def _lookup(mops):
		wanted = {cstr(m).strip().casefold() for m in mops or () if cstr(m).strip()}
		return {mop: owner for mop, owner in owners.items() if mop.casefold() in wanted}

	return _lookup


def _link_entry(stock_entry_type=_MT_WO, mwo="MWO-A", mop="MOP-A1", rows=()):
	"""A Stock Entry fake for the link rules: header refs plus ``(operation, row work order)`` rows."""
	return _Doc(
		doctype="Stock Entry",
		stock_entry_type=stock_entry_type,
		manufacturing_work_order=mwo,
		manufacturing_operation=mop,
		items=[
			_Row(
				idx=idx,
				manufacturing_operation=row_mop,
				custom_manufacturing_work_order=row_mwo,
			)
			for idx, (row_mop, row_mwo) in enumerate(rows, 1)
		],
	)


class TestValidateMwoMopConsistency(_StockEntryTestCase):
	"""Every operation on a Stock Entry belongs to the work order the entry books it to.

	``mop_owners`` and the reservation gate are stubbed, so these pin the rules themselves;
	``TestMwoMopLinkAgainstRealRows`` runs the same hook against real rows.
	"""

	def _run(self, se, reserves=False, owners=_OWNERS):
		with (
			patch.object(
				se_events, "mop_owners", side_effect=_fake_mop_owners(owners)
			) as lookup,
			patch.object(
				se_events, "creates_mwo_reservation", return_value=reserves
			) as gate,
			patch.object(mwo_mop_link, "enforcing", return_value=True),
		):
			se_events.validate_mwo_mop_consistency(se, method=None)
		return lookup, gate

	def _refused(self, se, reserves=False):
		with self.assertRaises(MWOMOPLinkError) as cm:
			self._run(se, reserves=reserves)
		return str(cm.exception)

	def test_registered_as_a_stock_entry_validate_hook(self):
		"""``validate``, not ``before_validate``: the header operation is filled by
		set_manufacturing_refs and the rows rebuilt by update_batches in before_validate."""
		path = "jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry.validate_mwo_mop_consistency"
		events = app_hooks.doc_events["Stock Entry"]
		self.assertIn(path, events["validate"])
		self.assertNotIn(path, events["before_validate"])

	def test_consistent_entry_passes_with_one_query(self):
		se = _link_entry(rows=[("MOP-A1", "MWO-A"), ("MOP-A2", None)])
		lookup, _gate = self._run(se, reserves=True)
		lookup.assert_called_once()
		self.assertEqual(set(lookup.call_args[0][0]), {"MOP-A1", "MOP-A2"})

	def test_stale_header_operation_of_another_work_order_is_refused(self):
		"""A manual entry that kept the header operation of an adjacent work order: the header
		pairs work order A with an operation of C while every row is A's own."""
		message = self._refused(
			_link_entry(mwo="MWO-A", mop="MOP-C1", rows=[("MOP-A1", None)])
		)
		for name in ("MOP-C1", "MWO-C", "MWO-A"):
			self.assertIn(name, message)

	def test_row_operation_of_a_sibling_is_refused(self):
		"""The injection-entry regression: a row stamped with work order A carries B's operation."""
		message = self._refused(
			_link_entry(rows=[("MOP-A1", "MWO-A"), ("MOP-B1", "MWO-A")])
		)
		self.assertIn(mwo_mop_link.row_problem(2, "MOP-B1", "MWO-B", "MWO-A"), message)

	def test_row_without_its_own_work_order_is_checked_against_the_header(self):
		message = self._refused(_link_entry(rows=[("MOP-B1", None)]))
		self.assertIn(mwo_mop_link.row_problem(1, "MOP-B1", "MWO-B", "MWO-A"), message)

	def test_reserving_entry_refuses_a_row_of_another_work_order(self):
		"""The row agrees with its own work order, but the entry reserves every row under the
		header's -- a reservation Make Receive Entry would later hand to the wrong work order."""
		se = _link_entry(rows=[("MOP-A1", None), ("MOP-B1", "MWO-B")])
		message = self._refused(se, reserves=True)
		self.assertIn(mwo_mop_link.row_problem(2, "MOP-B1", "MWO-B", "MWO-A"), message)
		self.assertIn("reserves its stock", message)

	def test_same_rows_pass_when_the_entry_does_not_reserve(self):
		"""Without a reservation the header does not key the rows: each keeps its own work order."""
		self._run(
			_link_entry(rows=[("MOP-A1", None), ("MOP-B1", "MWO-B")]), reserves=False
		)

	def test_department_transfer_with_rows_of_many_work_orders_passes(self):
		"""The EOD consolidated transfer: no header work order, every row stamped with its own."""
		se = _link_entry(
			stock_entry_type="Material Transfer to Department",
			mwo=None,
			mop=None,
			rows=[("MOP-A1", "MWO-A"), ("MOP-B1", "MWO-B"), ("MOP-C1", "MWO-C")],
		)
		self._run(se)

	def test_non_reserving_type_with_only_a_header_work_order_passes(self):
		"""A Manufacture entry carries its work order on the header only; rows fall back to it."""
		se = _link_entry(
			stock_entry_type="Manufacture", rows=[("MOP-A1", None), ("MOP-A2", "")]
		)
		self._run(se)

	def test_process_loss_with_rows_of_many_work_orders_passes(self):
		"""One Process Loss entry books every loss row of a receive; its header work order is only
		the first row's. Rows are compared with their own work order, never with the header, and the
		reservation rule is not even consulted."""
		se = _link_entry(
			stock_entry_type="Process Loss",
			rows=[
				("MOP-A1", "MWO-A"),
				("MOP-A1", "MWO-A"),
				("MOP-B1", "MWO-B"),
				("MOP-B1", "MWO-B"),
				("MOP-C1", None),
			],
		)
		_lookup, gate = self._run(se, reserves=True)
		gate.assert_not_called()

	def test_process_loss_row_still_matches_its_own_work_order(self):
		message = self._refused(
			_link_entry(stock_entry_type="Process Loss", rows=[("MOP-B1", "MWO-A")])
		)
		self.assertIn(mwo_mop_link.row_problem(1, "MOP-B1", "MWO-B", "MWO-A"), message)

	def test_missing_operation_is_refused_only_on_a_reserving_entry(self):
		"""Stock Entry Detail.manufacturing_operation is Small Text on production, so nothing else
		checks the name. Only a reserving entry depends on it, so only there is it refused."""
		se = _link_entry(rows=[("MOP-GONE", "MWO-A")])
		self._run(se, reserves=False)
		message = self._refused(se, reserves=True)
		self.assertIn(mwo_mop_link.no_owner_problem("MOP-GONE", False, idx=1), message)

	def test_operation_without_a_work_order_is_named_as_such_on_a_reserving_entry(self):
		"""An operation that exists but was saved without a work order is not a wrong name: the
		message says so, instead of claiming it does not exist."""
		owners = {**_OWNERS, "MOP-BARE": None}
		se = _link_entry(rows=[("MOP-A1", None), ("MOP-BARE", "MWO-A")])
		self._run(se, reserves=False, owners=owners)
		with self.assertRaises(MWOMOPLinkError) as cm:
			self._run(se, reserves=True, owners=owners)
		message = str(cm.exception)
		self.assertIn(mwo_mop_link.no_owner_problem("MOP-BARE", True, idx=2), message)
		self.assertNotIn("does not exist", message)

	def test_names_match_case_insensitively(self):
		se = _link_entry(mwo="mwo-a", mop="mop-a1 ", rows=[(" mop-a2", "Mwo-A")])
		self._run(se, reserves=True)

	def test_entry_without_operations_runs_no_query(self):
		se = _link_entry(
			stock_entry_type="Material Receipt",
			mwo=None,
			mop=None,
			rows=[(None, None), ("", None)],
		)
		lookup, gate = self._run(se)
		lookup.assert_not_called()
		gate.assert_not_called()

	def test_header_work_order_alone_runs_no_query(self):
		lookup, _gate = self._run(_link_entry(mop=None, rows=[(None, None)]))
		lookup.assert_not_called()

	def test_warn_mode_logs_and_lets_the_entry_through(self):
		"""``"mwo_mop_link_guard": "warn"`` in site_config: an Error Log and an orange message."""
		se = _link_entry(rows=[("MOP-B1", "MWO-A")])
		with (
			patch.dict(frappe.local.conf, {mwo_mop_link.GUARD_KEY: "warn"}),
			patch.object(se_events, "mop_owners", side_effect=_fake_mop_owners()),
			patch.object(se_events, "creates_mwo_reservation", return_value=False),
			patch.object(mwo_mop_link.frappe, "log_error") as log_error,
			patch.object(mwo_mop_link.frappe, "msgprint") as msgprint,
		):
			se_events.validate_mwo_mop_consistency(se)
		log_error.assert_called_once()
		self.assertEqual(log_error.call_args.kwargs["reference_doctype"], "Stock Entry")
		self.assertIn(
			mwo_mop_link.row_problem(1, "MOP-B1", "MWO-B", "MWO-A"),
			log_error.call_args.kwargs["message"],
		)
		msgprint.assert_called_once()

	def test_current_operation_guard_warn_relaxes_this_check_too(self):
		"""kggk_uat: one switch relaxes every work-order / operation check, so the
		current-operation guard's ``warn`` lets a mismatched entry through as well."""
		se = _link_entry(rows=[("MOP-B1", "MWO-A")])
		with (
			patch.dict(
				frappe.local.conf,
				{
					mwo_mop_link.GUARD_KEY: None,
					mwo_mop_link.CURRENT_OPERATION_GUARD_KEY: "warn",
				},
			),
			patch.object(se_events, "mop_owners", side_effect=_fake_mop_owners()),
			patch.object(se_events, "creates_mwo_reservation", return_value=False),
			patch.object(mwo_mop_link.frappe, "log_error") as log_error,
			patch.object(mwo_mop_link.frappe, "msgprint"),
		):
			se_events.validate_mwo_mop_consistency(se)
		log_error.assert_called_once()


class TestCreatesMwoReservation(_StockEntryTestCase):
	"""The one gate onsubmit and validate_mwo_mop_consistency share."""

	def _run(self, se, configured=(), pc=None):
		with (
			patch.object(se_events.frappe.db, "get_value", return_value=pc),
			patch.object(
				se_events.frappe.db, "get_all", return_value=list(configured)
			) as get_all,
		):
			return se_events.creates_mwo_reservation(se), get_all

	def test_configured_type_reserves(self):
		se = _Doc(stock_entry_type=_MT_WO, product_certification=None)
		self.assertTrue(self._run(se, configured=[_MT_WO])[0])

	def test_unconfigured_type_does_not(self):
		se = _Doc(stock_entry_type="Process Loss", product_certification=None)
		self.assertFalse(self._run(se, configured=[_MT_WO])[0])

	def test_repack_reserves_only_with_both_manufacturing_refs(self):
		def repack(mwo):
			return _Doc(
				stock_entry_type="Repack",
				product_certification=None,
				manufacturing_order="PMO-1",
				manufacturing_work_order=mwo,
			)

		self.assertFalse(self._run(repack(None), configured=["Repack"])[0])
		self.assertTrue(self._run(repack("MWO-A"), configured=["Repack"])[0])

	def test_certification_receive_never_reserves(self):
		se = _Doc(stock_entry_type=_MT_WO, product_certification="PC-1")
		reserves, get_all = self._run(
			se,
			configured=[_MT_WO],
			pc=frappe._dict(type="Receive", service_type="XRF Services"),
		)
		self.assertFalse(reserves)
		get_all.assert_not_called()


class TestInjectionEntriesFollowTheOperationOwner(_StockEntryTestCase):
	"""Employee IR injection entries are booked to the work order that OWNS the row's operation.

	The builders used to copy ``row.manufacturing_work_order`` onto the header, its PMO and every
	row; a row pairing an operation with a sibling's work order therefore produced an entry -- and on
	submit a reservation and MOP Log stamps -- keyed to the sibling.
	"""

	PMO_OF = {"MWO-A": "PMO-1", "MWO-B": "PMO-1", "MWO-C": "PMO-2"}

	@staticmethod
	def _eir(**extra):
		return frappe._dict(
			name="EIR-TEST-1",
			doctype="Employee IR",
			company="Test Co",
			department="Test Dept",
			subcontracting="No",
			subcontractor=None,
			employee="EMP-TEST-1",
			flags=frappe._dict(),
			**extra,
		)

	@staticmethod
	def _row(mop="MOP-A1", mwo="MWO-A", **extra):
		return frappe._dict(
			name="eir-row-1",
			idx=2,
			manufacturing_operation=mop,
			manufacturing_work_order=mwo,
			tree_number=None,
			**extra,
		)

	def _patched(self, stack, owner, enforce=True):
		self.entries = []

		def _new_doc(doctype):
			se = MagicMock()
			se.items = []
			se.append.side_effect = lambda _table, payload: se.items.append(payload)
			self.entries.append(se)
			return se

		def _cached(doctype, name, field=None, *args, **kwargs):
			# The PMO of the work order the header is stamped with; anything else (the
			# tree_number provenance read) has no value here.
			if doctype == "Manufacturing Work Order" and field == "manufacturing_order":
				return self.PMO_OF.get(name)
			return None

		lookup = stack.enter_context(patch.object(msi, "owner_of", return_value=owner))
		stack.enter_context(patch.object(msi.frappe, "new_doc", side_effect=_new_doc))
		stack.enter_context(
			patch.object(msi.frappe, "get_cached_value", side_effect=_cached)
		)
		stack.enter_context(
			patch.object(mwo_mop_link, "enforcing", return_value=enforce)
		)
		return lookup

	@staticmethod
	def _transfer(eir, row):
		msi._build_material_transfer_from_segments(
			eir, row, [{"item_code": "M-ALLOY", "qty": 1.0}], "WH-MSL", "WH-DEPT"
		)

	@staticmethod
	def _repack(eir, row):
		msi._build_repack_from_purity_segments(
			eir,
			row,
			[
				{
					"source_item": "M-PURE",
					"target_item": "M-ALLOY",
					"consume_qty": 0.9,
					"produce_qty": 1.0,
				}
			],
			"WH-MSL",
			"WH-DEPT",
		)

	def test_consistent_row_books_its_own_work_order(self):
		with ExitStack() as stack:
			self._patched(stack, owner="MWO-A")
			self._transfer(self._eir(), self._row())
		[se] = self.entries
		self.assertEqual(se.manufacturing_work_order, "MWO-A")
		self.assertEqual(se.manufacturing_order, "PMO-1")
		self.assertEqual(se.manufacturing_operation, "MOP-A1")
		self.assertEqual(se.items[0]["custom_manufacturing_work_order"], "MWO-A")
		self.assertEqual(se.items[0]["manufacturing_operation"], "MOP-A1")

	def test_row_paired_with_a_sibling_work_order_is_refused(self):
		"""Refused before any entry is built: nothing is left half-stamped."""
		with ExitStack() as stack, self.assertRaises(MWOMOPLinkError) as cm:
			self._patched(stack, owner="MWO-B")
			self._transfer(self._eir(), self._row(mop="MOP-B1", mwo="MWO-A"))
		self.assertIn(
			mwo_mop_link.row_problem(2, "MOP-B1", "MWO-B", "MWO-A"), str(cm.exception)
		)
		self.assertEqual(self.entries, [])

	def test_warn_mode_books_the_owner_and_logs_once_per_row(self):
		"""Two entries for one row (a transfer and a purity repack): both carry the owner and the
		owner's PMO on the header and on every operation row, from ONE lookup and ONE log."""
		eir = self._eir()
		row = self._row(mop="MOP-C1", mwo="MWO-A")
		with ExitStack() as stack:
			lookup = self._patched(stack, owner="MWO-C", enforce=False)
			log_error = stack.enter_context(
				patch.object(mwo_mop_link.frappe, "log_error")
			)
			stack.enter_context(patch.object(mwo_mop_link.frappe, "msgprint"))
			self._transfer(eir, row)
			self._repack(eir, row)

		transfer, repack = self.entries
		for se in (transfer, repack):
			self.assertEqual(se.manufacturing_work_order, "MWO-C")
			self.assertEqual(se.manufacturing_order, "PMO-2")
		self.assertEqual(transfer.items[0]["custom_manufacturing_work_order"], "MWO-C")
		consume, produce = repack.items
		self.assertNotIn("custom_manufacturing_work_order", consume)
		self.assertEqual(produce["custom_manufacturing_work_order"], "MWO-C")
		lookup.assert_called_once_with("MOP-C1")
		log_error.assert_called_once()
		self.assertEqual(log_error.call_args.kwargs["reference_name"], "EIR-TEST-1")

	def test_unresolvable_operation_keeps_the_row_work_order(self):
		with ExitStack() as stack:
			self._patched(stack, owner=None)
			self._transfer(self._eir(), self._row(mop="MOP-GONE"))
		[se] = self.entries
		self.assertEqual(se.manufacturing_work_order, "MWO-A")
		self.assertEqual(se.items[0]["custom_manufacturing_work_order"], "MWO-A")

	def test_injected_metal_is_resolved_from_the_owner(self):
		"""The metal item comes from the work order's attributes: the owner's, on both paths."""
		row = self._row(mop="MOP-C1", mwo="MWO-A", gross_wt=1.0, received_gross_wt=1.5)
		for main_slip in ("MS-TEST-1", None):
			eir = self._eir(is_raw_material=1, main_slip=main_slip)
			with ExitStack() as stack:
				self._patched(stack, owner="MWO-C", enforce=False)
				stack.enter_context(patch.object(mwo_mop_link.frappe, "log_error"))
				stack.enter_context(patch.object(mwo_mop_link.frappe, "msgprint"))
				stack.enter_context(
					patch.object(
						msi, "_resolve_department_warehouse", return_value="WH"
					)
				)
				stack.enter_context(
					patch.object(msi, "_existing_injection_se", return_value=False)
				)
				stack.enter_context(
					patch.object(
						msi, "_existing_injection_se_types", return_value=set()
					)
				)
				stack.enter_context(
					patch.object(msi, "_inject_via_main_slip_batches", return_value=[])
				)
				stack.enter_context(
					patch.object(msi, "_transfer_extra_rows_only", return_value=[])
				)
				resolve_items = stack.enter_context(
					patch.object(msi, "_resolve_inject_metal_items", return_value=[])
				)
				resolve_segments = stack.enter_context(
					patch.object(
						msi, "_resolve_fallback_inject_segments", return_value=[]
					)
				)
				msi.inject_extra_metal_for_eir_receive(eir, row)
			if main_slip:
				resolve_items.assert_called_once_with("MWO-C", 0.5)
			else:
				resolve_segments.assert_called_once_with(eir, "MWO-C", 0.5, "WH")


class TestMwoMopLinkAgainstRealRows(IntegrationTestCase):
	"""The link rules against REAL Manufacturing Work Order / Operation rows.

	The classes above stub ``mop_owners`` / ``owner_of``; these run the real queries. Rows are
	written with ``db_insert`` (no hooks, no masters) under a per-test prefix, and nothing is saved
	through a controller: the hook runs on an unsaved Stock Entry. ``frappe.db.commit`` is stubbed so
	the harness rollback, plus the explicit delete, leaves nothing behind on a shared site.
	"""

	def setUp(self):
		super().setUp()
		self.created = []
		for patcher in (
			patch.object(frappe.db, "commit", lambda *a, **k: None),
			# Inventory workflow: the MOP Settings tests run first and can leave a real EOD lock
			# behind; nothing here saves a guarded document, but nothing may trip over it either.
			patch(
				"jewellery_erpnext.jewellery_erpnext.doctype.mop_settings.eod_lock.is_eod_sync_locked",
				return_value=False,
			),
			patch.object(mwo_mop_link, "enforcing", return_value=True),
		):
			patcher.start()
			self.addCleanup(patcher.stop)
		self.addCleanup(self._delete_created)

		self.prefix = f"_TEST-MWOMOP-{frappe.generate_hash(length=6).upper()}"
		self.pmo = f"{self.prefix}-PMO"
		# Two sibling work orders of one piece, each submitted and pointing at its own operation.
		self.mwo_a, self.mop_a = f"{self.prefix}-MWO-A", f"{self.prefix}-MOP-A"
		self.mwo_b, self.mop_b = f"{self.prefix}-MWO-B", f"{self.prefix}-MOP-B"
		self._work_order(self.mwo_a, pointer=self.mop_a)
		self._work_order(self.mwo_b, pointer=self.mop_b)
		self._operation(self.mop_a, self.mwo_a)
		self._operation(self.mop_b, self.mwo_b)

	def _insert(self, doctype, values):
		frappe.get_doc({"doctype": doctype, **values}).db_insert()
		self.created.append((doctype, values["name"]))

	def _work_order(self, name, pointer=None, docstatus=1):
		self._insert(
			"Manufacturing Work Order",
			{
				"name": name,
				"docstatus": docstatus,
				"status": "Not Started" if docstatus == 1 else "Draft",
				"manufacturing_order": self.pmo,
				"manufacturing_operation": pointer,
				"qty": 1,
			},
		)

	def _operation(self, name, mwo):
		self._insert(
			"Manufacturing Operation",
			{
				"name": name,
				"manufacturing_work_order": mwo,
				"status": "Not Started",
				"type": "Manufacturing Work Order",
				"qty": 1,
			},
		)

	def _delete_created(self):
		for doctype, name in reversed(self.created):
			frappe.db.delete(doctype, {"name": name})

	def _entry(self, stock_entry_type=_MT_WO, mwo=None, mop=None, rows=()):
		se = frappe.new_doc("Stock Entry")
		se.stock_entry_type = stock_entry_type
		se.manufacturing_work_order = mwo
		se.manufacturing_operation = mop
		for row_mop, row_mwo in rows:
			se.append(
				"items",
				{
					"item_code": f"{self.prefix}-ITEM",
					"qty": 1,
					"manufacturing_operation": row_mop,
					"custom_manufacturing_work_order": row_mwo,
				},
			)
		return se

	def _validate(self, se, reserves=False):
		with patch.object(se_events, "creates_mwo_reservation", return_value=reserves):
			se_events.validate_mwo_mop_consistency(se)

	def test_consistent_entry_passes(self):
		se = self._entry(
			mwo=self.mwo_a,
			mop=self.mop_a,
			rows=[(self.mop_a, self.mwo_a), (self.mop_a, None)],
		)
		self._validate(se, reserves=True)

	def test_header_operation_of_a_sibling_is_refused(self):
		se = self._entry(
			mwo=self.mwo_a, mop=self.mop_b, rows=[(self.mop_a, self.mwo_a)]
		)
		with self.assertRaises(MWOMOPLinkError) as cm:
			self._validate(se)
		self.assertIn(self.mop_b, str(cm.exception))
		self.assertIn(self.mwo_b, str(cm.exception))

	def test_reserving_entry_refuses_a_sibling_row_and_a_missing_operation(self):
		missing = f"{self.prefix}-MOP-GONE"
		se = self._entry(
			mwo=self.mwo_a,
			mop=self.mop_a,
			rows=[(self.mop_a, None), (self.mop_b, self.mwo_b), (missing, self.mwo_a)],
		)
		with self.assertRaises(MWOMOPLinkError) as cm:
			self._validate(se, reserves=True)
		message = str(cm.exception)
		self.assertIn(
			mwo_mop_link.row_problem(2, self.mop_b, self.mwo_b, self.mwo_a), message
		)
		self.assertIn(missing, message)

	def test_process_loss_rows_of_both_siblings_pass(self):
		se = self._entry(
			stock_entry_type="Process Loss",
			mwo=self.mwo_a,
			mop=self.mop_a,
			rows=[
				(self.mop_a, self.mwo_a),
				(self.mop_b, self.mwo_b),
				(self.mop_b, None),
			],
		)
		se_events.validate_mwo_mop_consistency(se)

	def test_set_manufacturing_refs_copies_only_an_own_submitted_pointer(self):
		stale = f"{self.prefix}-MWO-STALE"  # submitted, left pointing at a sibling's operation
		child = f"{self.prefix}-MWO-A-CHILD"  # draft split child, still on its parent's pointer
		self._work_order(stale, pointer=self.mop_b)
		self._work_order(child, pointer=self.mop_a, docstatus=0)

		def refs(mwo):
			se = _Doc(
				manufacturing_work_order=mwo,
				manufacturing_order=None,
				manufacturing_operation=None,
			)
			cse_mod.set_manufacturing_refs(se)
			return se.manufacturing_order, se.manufacturing_operation

		self.assertEqual(refs(self.mwo_a), (self.pmo, self.mop_a))
		self.assertEqual(refs(stale), (self.pmo, None))
		self.assertEqual(refs(child), (self.pmo, None))


class TestPureQtyExcludedTypes(IntegrationTestCase):
	"""``_pure_qty_excluded_types`` — the Customer Gold flag's only effect here.

	Three historical types skip the ``custom_pure_qty`` computation. When the
	Customer Gold flow is ON, the CONFIGURED receipt type is dropped from that
	exclusion list so a customer receipt finally gets a real pure quantity, which
	the balance, the PMO allocation and the per-serial split all read.

	This branch had no coverage. ``TestBeforeValidate`` pins the flag OFF so its
	arithmetic cases are deterministic, which would otherwise leave the flag-ON
	path untested entirely — so it is tested here, directly and without a database.
	"""

	@classmethod
	def setUpClass(cls):
		# ERPNext's global bootstrap cannot run on a bench carrying
		# gke_customization: its fixture Custom Field Holiday List-custom_company
		# is reqd, so make_holiday_list() raises MandatoryError at import.
		pass

	def _excluded(self, enabled, configured_type=None):
		settings = frappe._dict(customer_goods_stock_entry_type=configured_type)
		with patch.object(
			cg_settings, "is_customer_gold_enabled", return_value=enabled
		), patch.object(
			cg_settings, "get_customer_gold_settings", return_value=settings
		):
			return se_events._pure_qty_excluded_types()

	def test_flag_off_keeps_the_legacy_list_untouched(self):
		"""Every site today has the flag off and must be unaffected."""
		self.assertEqual(
			self._excluded(enabled=False),
			se_events._PURE_QTY_LEGACY_EXCLUDED_TYPES,
		)

	def test_flag_off_ignores_a_configured_type_entirely(self):
		self.assertEqual(
			self._excluded(enabled=False, configured_type="Customer Goods Received"),
			se_events._PURE_QTY_LEGACY_EXCLUDED_TYPES,
		)

	def test_flag_on_without_a_configured_type_changes_nothing(self):
		"""An enabled-but-unconfigured site must not silently un-exclude anything."""
		self.assertEqual(
			self._excluded(enabled=True, configured_type=None),
			se_events._PURE_QTY_LEGACY_EXCLUDED_TYPES,
		)

	def test_flag_on_un_excludes_only_the_configured_type(self):
		result = self._excluded(enabled=True, configured_type="Customer Goods Received")
		self.assertNotIn("Customer Goods Received", result)
		# Transfer and Issue keep their historical behaviour — this project has
		# not analysed them, and un-excluding them would be an unreviewed change.
		self.assertIn("Customer Goods Transfer", result)
		self.assertIn("Customer Goods Issue", result)

	def test_a_configured_type_outside_the_legacy_list_removes_nothing(self):
		result = self._excluded(enabled=True, configured_type="Some Other Type")
		self.assertEqual(result, se_events._PURE_QTY_LEGACY_EXCLUDED_TYPES)

	def test_the_result_is_a_tuple_so_a_caller_cannot_mutate_the_module_constant(self):
		self.assertIsInstance(self._excluded(enabled=False), tuple)
		self.assertIsInstance(
			self._excluded(enabled=True, configured_type="Customer Goods Received"),
			tuple,
		)


class TestCreateParentBatchesConfiguredDispatch(TestCreateParentBatches):
	"""C05: the configured receipt type and the eligible items must reach batch creation.

	Settings accept a configurable Material Receipt type, but this module gated on two
	literal type strings and a ``24KT`` substring and never read Settings at all. A site
	that configured anything else got no parent batch — and then failed at submit with
	"no batch could be determined", because ``validate_customer_gold_batches`` runs after
	the creators and requires one.

	Which items qualify was once a Settings item list; it is now the Item's "Inventory Type
	Can be Customer Goods" flag, so the item cases below state the same scenarios with
	flags. Both legacy rules — the two type literals and the ``24KT`` token — are retained
	rather than replaced; see ``_is_eligible_item``.
	"""

	def _se_type(self, stock_entry_type, item_code="24KT-GOLD"):
		return _Doc(
			doctype="Stock Entry",
			stock_entry_type=stock_entry_type,
			_customer="CUST-1",
			name="SE-1",
			items=[
				_Row(
					item_code=item_code,
					batch_no=None,
					customer="CUST-1",
					name="ROW-1",
				)
			],
		)

	def test_an_unconfigured_site_still_refuses_a_foreign_type(self):
		"""The legacy gate is unchanged when the flow is off, and no Item flag is read."""
		inserted = self._run(self._se_type("CG Intake"))
		self.assertEqual(inserted, [])
		self.eligibility.assert_not_called()

	def test_the_configured_type_is_accepted(self):
		inserted = self._run(self._se_type("CG Intake"), receipt_type="CG Intake")
		self.assertEqual(len(inserted), 1)

	def test_the_legacy_types_still_work_alongside_a_configured_one(self):
		"""Subcontracting Repack has purpose Repack and can never BE the configured
		type, so replacing the list rather than extending it would kill that leg."""
		for legacy in ("Customer Goods Received", "Subcontracting Repack"):
			inserted = self._run(self._se_type(legacy), receipt_type="CG Intake")
			self.assertEqual(len(inserted), 1, legacy)

	def test_a_flagged_item_is_eligible_without_a_24kt_token(self):
		"""Eligibility by the Item's own flag, not by a substring of the item code (T10)."""
		inserted = self._run(
			self._se_type("CG Intake", item_code="GOLD-PURE-999"),
			receipt_type="CG Intake",
			flagged={"GOLD-PURE-999"},
		)
		self.assertEqual(len(inserted), 1)

	def test_an_unflagged_item_without_the_token_is_still_skipped(self):
		"""Another item being flagged does not qualify this one (T10)."""
		inserted = self._run(
			self._se_type("CG Intake", item_code="M-G-18KT"),
			receipt_type="CG Intake",
			flagged={"GOLD-PURE-999"},
		)
		self.assertEqual(inserted, [])

	def test_the_24kt_token_still_qualifies_when_other_items_are_flagged(self):
		"""Retaining the token rule is what keeps the existing flow working for a 24KT
		item whose own flag is off -- the configured anchor on kg-gk today."""
		inserted = self._run(
			self._se_type("Customer Goods Received", item_code="24KT-GOLD"),
			receipt_type="CG Intake",
			flagged={"GOLD-PURE-999"},
		)
		self.assertEqual(len(inserted), 1)


class TestCreateParentBatchesItemFlag(TestCreateParentBatches):
	"""The Item flag decides which rows without the ``24KT`` token get a parent batch.

	``custom_inventory_type_can_be_customer_goods`` replaced the Subcontracting Settings item
	list and, like the list, is read only while the Customer Gold flow is on: with the flow
	off the token alone decides, exactly as on gk and alfarsi today. The token is kept with
	the flow on too, so an unflagged 24KT item still mints on the legacy types.
	"""

	RECEIPT_TYPE = "CG Intake"
	GOLD_22KT = "M-G-22KT-91.75-Y"
	STONE = "D-NT-RO-MH12A-+9-9.5"
	GOLD_24KT = "M-G-24KT-99.9-Y"
	#: A finished piece: flagged, serial numbered and with no batches, as thousands are on kg-gk.
	SERIAL_PIECE = "BA00893-003"

	def _se_rows(self, stock_entry_type, *item_codes):
		return _Doc(
			doctype="Stock Entry",
			stock_entry_type=stock_entry_type,
			_customer="CUST-1",
			name="SE-1",
			items=[
				_Row(
					item_code=code, batch_no=None, customer="CUST-1", name=f"ROW-{idx}"
				)
				for idx, code in enumerate(item_codes, start=1)
			],
		)

	def _pr_rows(self, *item_codes):
		"""A Subcontracting Purchase Receipt. No ``_customer``: that field is on Stock Entry only
		(see ``TestCreateParentBatchesPurchaseReceiptLeg``)."""
		return _Doc(
			doctype="Purchase Receipt",
			purchase_type="Subcontracting",
			name="PR-1",
			items=[
				_Row(
					item_code=code, batch_no=None, customer="CUST-1", name=f"ROW-{idx}"
				)
				for idx, code in enumerate(item_codes, start=1)
			],
		)

	def _flag_reading_docs(self, *item_codes):
		"""``(label, doc)`` for every document that reads the flag while the flow is on: the
		configured receipt, both legacy Stock Entry Types and a Subcontracting Purchase Receipt."""
		return [
			(self.RECEIPT_TYPE, self._se_rows(self.RECEIPT_TYPE, *item_codes)),
			*(
				(legacy, self._se_rows(legacy, *item_codes))
				for legacy in batch_rename._LEGACY_PARENT_BATCH_TYPES
			),
			("Purchase Receipt", self._pr_rows(*item_codes)),
		]

	def test_a_flagged_gold_item_without_the_token_mints(self):
		"""T10: a 22KT receipt item gets a custody identity from its flag alone."""
		inserted = self._run(
			self._se_rows(self.RECEIPT_TYPE, self.GOLD_22KT),
			receipt_type=self.RECEIPT_TYPE,
			flagged={self.GOLD_22KT},
		)
		self.assertEqual(len(inserted), 1)
		self.assertEqual(inserted[0].item, self.GOLD_22KT)
		self.assertEqual(inserted[0].batch_id, f"CUST-1-A05-{self.GOLD_22KT}-01")
		self.assertEqual(inserted[0].custom_inventory_type, "Customer Goods")

	def test_a_flagged_carat_stone_mints(self):
		"""T10: a diamond never carries ``24KT`` and could never be listed -- the Settings
		validator refused a Carat item -- so its flag is its only route to the parent batch
		that ``validate_customer_gold_batches`` demands at submit."""
		inserted = self._run(
			self._se_rows(self.RECEIPT_TYPE, self.STONE),
			receipt_type=self.RECEIPT_TYPE,
			flagged={self.STONE},
		)
		self.assertEqual(len(inserted), 1)
		self.assertEqual(inserted[0].item, self.STONE)
		self.assertEqual(inserted[0].custom_customer, "CUST-1")
		self.assertEqual(self.eligibility_codes, [[self.STONE]])

	def test_an_unflagged_item_without_the_token_is_skipped_with_the_flow_on(self):
		"""T10: the flag was asked and said no -- the row stays without a parent batch."""
		inserted = self._run(
			self._se_rows(self.RECEIPT_TYPE, self.GOLD_22KT),
			receipt_type=self.RECEIPT_TYPE,
		)
		self.assertEqual(inserted, [])
		self.eligibility.assert_called_once()

	def test_the_flag_is_not_read_while_the_flow_is_off(self):
		"""With the flow off a flagged item without the token mints nothing on the legacy
		types, and the Item is not even queried -- the scope the Settings list had."""
		for legacy in batch_rename._LEGACY_PARENT_BATCH_TYPES:
			inserted = self._run(
				self._se_rows(legacy, self.GOLD_22KT, self.STONE),
				receipt_type=None,
				flagged={self.GOLD_22KT, self.STONE},
			)
			self.assertEqual(inserted, [], legacy)
			self.eligibility.assert_not_called()

	def test_an_unflagged_24kt_item_still_mints_on_the_legacy_types(self):
		"""The token rule is pinned, flow on or off. The configured anchor
		``M-G-24KT-99.9-Y`` is unflagged on kg-gk today, and its legacy receipts must keep
		minting."""
		for receipt_type in (None, self.RECEIPT_TYPE):
			for legacy in batch_rename._LEGACY_PARENT_BATCH_TYPES:
				inserted = self._run(
					self._se_rows(legacy, self.GOLD_24KT), receipt_type=receipt_type
				)
				self.assertEqual(len(inserted), 1, (receipt_type, legacy))
				self.assertEqual(inserted[0].item, self.GOLD_24KT)

	def test_the_flag_is_read_once_per_document(self):
		"""One query for the whole document, never one per row."""
		codes = (self.GOLD_22KT, self.STONE, "M-G-18KT", self.GOLD_24KT)
		inserted = self._run(
			self._se_rows(self.RECEIPT_TYPE, *codes),
			receipt_type=self.RECEIPT_TYPE,
			flagged={self.GOLD_22KT, self.STONE},
		)
		self.eligibility.assert_called_once()
		self.assertEqual(sorted(self.eligibility_codes[0]), sorted(codes))
		self.assertEqual(
			[batch.item for batch in inserted],
			[self.GOLD_22KT, self.STONE, self.GOLD_24KT],
		)

	def test_a_plain_material_receipt_mints_nothing(self):
		"""T12: the type gate comes first. A plain Material Receipt is never a customer
		receipt, whatever the flag or the token says, and the flag is never read."""
		for receipt_type in (None, self.RECEIPT_TYPE):
			inserted = self._run(
				self._se_rows("Material Receipt", self.GOLD_22KT, self.GOLD_24KT),
				receipt_type=receipt_type,
				flagged={self.GOLD_22KT},
			)
			self.assertEqual(inserted, [], receipt_type)
			self.eligibility.assert_not_called()

	def test_the_flag_is_read_for_batch_controlled_items_only(self):
		"""The minting caller must narrow to items that can carry a batch, on every document
		that reads the flag. The helper's default would admit a flagged serial-numbered piece."""
		for label, doc in self._flag_reading_docs(self.GOLD_22KT):
			self._run(doc, receipt_type=self.RECEIPT_TYPE, flagged={self.GOLD_22KT})
			self.assertEqual(
				self.eligibility_kwargs, [{"batch_controlled": True}], label
			)

	def test_a_flagged_item_without_batches_mints_nothing(self):
		"""A flagged item with ``has_batch_no`` off is skipped, not minted: a Batch for it would
		fail ERPNext's "The selected item cannot have Batch" and block the whole submit. Holds on
		the configured receipt, Subcontracting Repack and a Subcontracting Purchase Receipt alike.
		"""
		for label, doc in self._flag_reading_docs(self.SERIAL_PIECE):
			inserted = self._run(
				doc,
				receipt_type=self.RECEIPT_TYPE,
				flagged={self.SERIAL_PIECE},
				non_batch={self.SERIAL_PIECE},
			)
			self.assertEqual(inserted, [], label)
			self.assertIsNone(doc.items[0].batch_no, label)
			self.eligibility.assert_called_once()

	def test_only_the_batch_controlled_flagged_row_mints(self):
		"""The narrowing is per item: a flagged piece without batches does not cost its
		batch-controlled neighbour on the same receipt its parent batch."""
		doc = self._se_rows(self.RECEIPT_TYPE, self.SERIAL_PIECE, self.GOLD_22KT)
		inserted = self._run(
			doc,
			receipt_type=self.RECEIPT_TYPE,
			flagged={self.SERIAL_PIECE, self.GOLD_22KT},
			non_batch={self.SERIAL_PIECE},
		)
		self.assertEqual([batch.item for batch in inserted], [self.GOLD_22KT])
		self.assertIsNone(doc.items[0].batch_no)
		self.assertEqual(doc.items[1].batch_no, inserted[0].batch_id)

	def test_a_flagged_item_mints_on_subcontracting_repack_while_the_flow_is_on(self):
		"""The flag replaced the Settings list for every accepted document, not only the
		configured receipt. Subcontracting Repack can never BE the configured type (its purpose
		is Repack), yet with the flow on its flagged rows without the token mint."""
		doc = self._se_rows("Subcontracting Repack", self.GOLD_22KT)
		inserted = self._run(
			doc, receipt_type=self.RECEIPT_TYPE, flagged={self.GOLD_22KT}
		)
		self.assertEqual(len(inserted), 1)
		self.assertEqual(inserted[0].item, self.GOLD_22KT)
		self.assertEqual(inserted[0].reference_name, "SE-1")
		self.assertEqual(doc.items[0].batch_no, inserted[0].batch_id)
		self.assertEqual(self.eligibility_kwargs, [{"batch_controlled": True}])

	def test_a_flagged_item_mints_on_customer_goods_received_beside_another_configured_type(
		self,
	):
		"""The legacy literal stays accepted when the configured type has a different name, and
		its flagged rows without the token mint as the configured receipt's do."""
		self.assertNotEqual(self.RECEIPT_TYPE, "Customer Goods Received")
		doc = self._se_rows("Customer Goods Received", self.GOLD_22KT)
		inserted = self._run(
			doc, receipt_type=self.RECEIPT_TYPE, flagged={self.GOLD_22KT}
		)
		self.assertEqual(len(inserted), 1)
		self.assertEqual(inserted[0].item, self.GOLD_22KT)
		self.assertEqual(inserted[0].custom_inventory_type, "Customer Goods")
		self.assertEqual(doc.items[0].batch_no, inserted[0].batch_id)
		self.assertEqual(self.eligibility_kwargs, [{"batch_controlled": True}])

	def test_is_eligible_item_accepts_a_flagged_item(self):
		flagged = {self.GOLD_22KT, self.STONE}
		self.assertTrue(batch_rename._is_eligible_item(self.GOLD_22KT, flagged))
		self.assertTrue(batch_rename._is_eligible_item(self.STONE, flagged))

	def test_is_eligible_item_accepts_the_24kt_token_without_a_flag(self):
		self.assertTrue(batch_rename._is_eligible_item(self.GOLD_24KT, set()))

	def test_is_eligible_item_refuses_an_item_with_neither(self):
		self.assertFalse(batch_rename._is_eligible_item(self.GOLD_22KT, set()))
		self.assertFalse(batch_rename._is_eligible_item(self.GOLD_22KT, {self.STONE}))


# ------------------------------------------------------- purity: corrected fixtures
class TestPureQtyWithIsolatedPurityFixtures(TestBeforeValidate):
	"""``custom_pure_qty`` at the real ``purity_percentage`` scale.

	Subclasses ``TestBeforeValidate`` to inherit its harness and its Customer-Gold-flag
	pin; only the fixture values differ.

	WHY A SEPARATE CLASS. The sibling cases above feed purity as ``1.0`` / ``0.75`` --
	ratios, not the percentages ``Attribute Value.purity_percentage`` actually stores
	(99.9, 75.4). The arithmetic is a pure ratio so those cases still pass, but a
	reference purity of ``1.0`` stands in for 100%, and at 100% reference grams and fine
	grams are numerically identical. That makes the ratio fixtures structurally unable to
	show the difference between the two quantities -- the one distinction this flow turns
	on. These cases restate the same computation at the real scale, where the reference is
	99.9 and the two numbers visibly diverge.

	Every purity here comes from ``customer_gold_purity_fixtures``, which declares its
	values explicitly under ``CG-TEST-`` names. Nothing reads the live ``99.9`` Attribute
	Value, whose ``purity_percentage`` is 100.0 on this bench (a live-master defect
	recorded in the P00 manifest) and which must not be repaired from a test.
	"""

	def _pure_qty(self, item_purity, reference_purity, qty):
		"""Run the real ``before_validate`` and return the computed ``custom_pure_qty``."""
		row = self._row(custom_variant_of="M", item_code="CG-TEST-ITEM", qty=qty)
		se = self._pure_se(row)
		purity = {"PURE-ITEM": reference_purity, "CG-TEST-ITEM": item_purity}
		ctx = self._patched_pipeline(
			get_value=patch.object(
				se_events.frappe.db, "get_value", return_value="PURE-ITEM"
			),
			get_purity_percentage=patch.object(
				se_events,
				"get_purity_percentage",
				side_effect=lambda code: purity[code],
			),
			MANUFACTURER=patch.object(se_events, "MANUFACTURER", None),
		)
		with ctx["validate_ir"], ctx["validate_loss_ownership_carried"], ctx[
			"validate_pcs"
		], ctx["validate_metal_properties"], ctx["bulk_map"], ctx["get_value"], ctx[
			"get_purity_percentage"
		], ctx["get_system_settings"], ctx["MANUFACTURER"]:
			se_events.before_validate(se, method=None)
		return row.custom_pure_qty

	# -- the real operating case ---------------------------------------------------
	def test_operating_case_75_4_against_99_9_reference(self):
		"""100 g of 75.4% metal against a 99.9 reference is 75.475 reference grams."""
		self.assertEqual(
			self._pure_qty(
				cg_purity.OPERATING_PURITY, cg_purity.DEFAULT_REFERENCE_PURITY, 100
			),
			75.475,
		)

	def test_operating_case_matches_the_fixture_helper(self):
		"""The app's arithmetic and the fixture helper must not drift apart."""
		self.assertEqual(
			self._pure_qty(
				cg_purity.OPERATING_PURITY, cg_purity.DEFAULT_REFERENCE_PURITY, 100
			),
			cg_purity.reference_grams(
				100, cg_purity.OPERATING_PURITY, cg_purity.DEFAULT_REFERENCE_PURITY
			),
		)

	def test_operating_case_is_reference_grams_not_fine_grams(self):
		"""75.475 reference grams contain 75.400 fine grams. Both are correct."""
		computed = self._pure_qty(
			cg_purity.OPERATING_PURITY, cg_purity.DEFAULT_REFERENCE_PURITY, 100
		)
		fine = cg_purity.fine_grams(100, cg_purity.OPERATING_PURITY)
		self.assertEqual(fine, 75.400)
		self.assertNotEqual(computed, fine)
		# custom_pure_qty is the REFERENCE figure -- the larger of the two, because the
		# reference item is itself below 100%.
		self.assertGreater(computed, fine)

	# -- the distinction, stated at both ends ---------------------------------------
	def test_reference_and_fine_coincide_only_at_a_100_reference(self):
		computed = self._pure_qty(cg_purity.OPERATING_PURITY, 100.0, 100)
		self.assertEqual(
			computed, cg_purity.fine_grams(100, cg_purity.OPERATING_PURITY)
		)
		self.assertEqual(computed, 75.400)

	def test_ten_grams_of_99_9_is_ten_reference_and_9_990_fine(self):
		"""The canonical case: both numbers describe the same physical metal.

		10 g of 99.9% metal measured against a 99.9% reference is exactly 10 reference
		grams -- it IS one reference unit per gram. The same metal contains 9.990 g of
		pure gold on the absolute scale. Neither number is wrong; they answer different
		questions, and only the first is what ``custom_pure_qty`` holds.
		"""
		computed = self._pure_qty(99.9, 99.9, 10)
		self.assertEqual(computed, 10)
		self.assertEqual(cg_purity.fine_grams(10, 99.9), 9.990)

	def test_above_reference_purity_exceeds_gross(self):
		"""100.0% metal against a 99.9 reference is worth MORE than its gross weight."""
		self.assertEqual(self._pure_qty(100.0, 99.9, 10), 10.010)

	# -- fixtures must stay distinguishable -----------------------------------------
	def test_nominal_75_0_is_not_substitutable_for_operating_75_4(self):
		"""The nominal 18KT figure and the real operating figure must not collapse."""
		nominal = self._pure_qty(75.0, cg_purity.DEFAULT_REFERENCE_PURITY, 100)
		operating = self._pure_qty(
			cg_purity.OPERATING_PURITY, cg_purity.DEFAULT_REFERENCE_PURITY, 100
		)
		self.assertEqual(nominal, 75.075)
		self.assertEqual(operating, 75.475)
		self.assertNotEqual(nominal, operating)

	def test_22kt_operating_case(self):
		self.assertEqual(
			self._pure_qty(91.6, cg_purity.DEFAULT_REFERENCE_PURITY, 100), 91.692
		)

	def test_fixture_purities_are_percentages_not_ratios(self):
		"""Guard the correction itself.

		If someone re-introduces ratio-scale fixtures (0.754 for 75.4%) this fails, and
		the fine/reference distinction silently collapses again.
		"""
		for item, purity in cg_purity.purity_map().items():
			self.assertGreater(
				purity, 1.0, f"{item} looks like a ratio, not a percentage"
			)
			self.assertLessEqual(purity, 100.0, f"{item} exceeds 100%")

	def test_default_reference_is_not_100_percent(self):
		"""A 100% reference would make every case above indistinguishable."""
		self.assertNotEqual(cg_purity.DEFAULT_REFERENCE_PURITY, 100.0)
		self.assertEqual(cg_purity.DEFAULT_REFERENCE_PURITY, 99.9)


class TestCreateParentBatchesPurchaseReceiptLeg(TestCreateParentBatches):
	"""The Purchase Receipt leg of ``create_parent_batches``, which had NO coverage.

	``hooks.py`` registers ``create_parent_batches`` on Purchase Receipt ``before_submit``
	as well as Stock Entry, and that branch is gated on ``purchase_type`` rather than on a
	Stock Entry Type. No test exercised it, which is why the defect below survived.

	``_customer`` is a Custom Field on **Stock Entry only** — Purchase Receipt has no such
	field (verified against site metadata), and frappe's ``Document`` defines no
	``__getattr__`` fallback. A bare ``doc._customer`` therefore raises ``AttributeError``
	on this leg and the receipt cannot be submitted at all.

	These PR docs deliberately omit ``_customer`` entirely, rather than setting it to
	``None``: ``_Doc`` is a ``SimpleNamespace``, so omitting the attribute reproduces the
	real doctype, while setting it to ``None`` would mask exactly the bug under test.
	"""

	def _pr(self, item_code="M-G-24KT-99.9-Y", purchase_type="Subcontracting"):
		return _Doc(
			doctype="Purchase Receipt",
			purchase_type=purchase_type,
			name="PR-1",
			items=[
				_Row(
					item_code=item_code,
					batch_no=None,
					customer="CUST-1",
					name="ROW-1",
				)
			],
		)

	def test_legacy_24kt_item_mints_without_crashing(self):
		"""Pre-existing crash path: a 24KT item on a Subcontracting PR, nothing configured."""
		inserted = self._run(self._pr())
		self.assertEqual(len(inserted), 1)
		self.assertEqual(inserted[0].custom_customer, "CUST-1")
		self.assertEqual(inserted[0].custom_inventory_type, "Customer Goods")

	def test_flagged_item_without_the_24kt_token_mints_without_crashing(self):
		"""The path C05 newly opened: an eligible item whose code lacks ``24KT``.

		Before C05 this row was skipped by the substring gate and no batch was minted.
		C05's identity check admits it, so it now reaches the customer stamp — which is
		precisely the line that used to raise. Eligibility here was the Settings item list;
		it is now the Item flag, read for this leg too while the flow is on.
		"""
		inserted = self._run(
			self._pr(item_code="GOLD-PURE-999"),
			receipt_type="CG Intake",
			flagged={"GOLD-PURE-999"},
		)
		self.assertEqual(len(inserted), 1)
		self.assertEqual(inserted[0].custom_customer, "CUST-1")
		self.assertEqual(self.eligibility_codes, [["GOLD-PURE-999"]])

	def test_unflagged_non_24kt_item_is_skipped_with_the_flow_on(self):
		"""The flag replaced the list: without it, a non-24KT item mints nothing here."""
		inserted = self._run(
			self._pr(item_code="GOLD-PURE-999"), receipt_type="CG Intake"
		)
		self.assertEqual(inserted, [])
		self.eligibility.assert_called_once()

	def test_unconfigured_non_24kt_item_is_still_skipped(self):
		"""The legacy gate is unchanged while the flow is off: even a flagged item without
		the token is skipped, and the flag is not read."""
		inserted = self._run(
			self._pr(item_code="GOLD-PURE-999"), flagged={"GOLD-PURE-999"}
		)
		self.assertEqual(inserted, [])
		self.eligibility.assert_not_called()

	def test_non_subcontracting_purchase_receipt_is_ignored(self):
		"""Ignored flow on or off, and the flag is never read for it."""
		for receipt_type in (None, "CG Intake"):
			inserted = self._run(
				self._pr(item_code="GOLD-PURE-999", purchase_type="Regular"),
				receipt_type=receipt_type,
				flagged={"GOLD-PURE-999"},
			)
			self.assertEqual(inserted, [], receipt_type)
			self.eligibility.assert_not_called()
		self.assertEqual(self._run(self._pr(purchase_type="Regular")), [])

	def test_row_customer_is_used_when_the_header_has_no_customer_field(self):
		"""On this leg the row is the only ownership source, and it must be honoured."""
		inserted = self._run(self._pr())
		self.assertEqual(inserted[0].custom_customer, "CUST-1")

	def test_row_without_a_customer_mints_nothing(self):
		"""No owner resolvable on either header or row -> skip, never an unowned batch."""
		doc = self._pr()
		doc.items[0].customer = None
		self.assertEqual(self._run(doc), [])


# ------------------------------------------- metal_utils.skip_pure_gold_calculation
class TestSkipPureGoldCalculation(IntegrationTestCase):
	"""Company "Calculate Pure Gold Qty": only an explicit 0 skips the Pure Gold Item."""

	def _skip(self, company, value=None, has_column=True, found=True):
		from jewellery_erpnext.jewellery_erpnext.customization.utils import metal_utils

		qb = MagicMock()
		run = qb.from_.return_value.select.return_value.where.return_value.run
		run.return_value = [(value,)] if found else []
		with patch.object(
			metal_utils.frappe.db, "has_column", return_value=has_column
		), patch.object(metal_utils.frappe, "qb", qb):
			return metal_utils.skip_pure_gold_calculation(company)

	def test_unticked_skips(self):
		self.assertTrue(self._skip("HALLMARK-CO", value=0))

	def test_ticked_does_not_skip(self):
		self.assertFalse(self._skip("GE", value=1))

	def test_missing_field_before_migrate_does_not_skip(self):
		self.assertFalse(self._skip("GE", value=0, has_column=False))

	def test_unknown_company_or_null_value_does_not_skip(self):
		self.assertFalse(self._skip("NO-SUCH-CO", found=False))
		self.assertFalse(self._skip("GE", value=None))

	def test_no_company_does_not_skip(self):
		self.assertFalse(self._skip(None, value=0))
		self.assertFalse(self._skip(MagicMock(), value=0))
