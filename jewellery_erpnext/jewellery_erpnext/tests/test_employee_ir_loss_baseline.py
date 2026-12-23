# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""Tests for Employee IR loss baseline + precision-3 reconciliation.

Covers:
- validate_process_loss: ``mop_loss_details_total`` is the pre-deduction MOP
  baseline (sum of gross_wt - received_gross_wt across employee_ir_operations),
  not the post-deduction auto-distributed total.
- book_metal_loss: independently rounded proportional rows are reconciled so
  that sum(employee_loss_details.proportionally_loss) == flt(loss, 3) exactly.
"""

import json
import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.exceptions import ValidationError
from frappe.tests import IntegrationTestCase
from frappe.utils import flt

from jewellery_erpnext.jewellery_erpnext.customization.batch.doc_events import (
	utils as batch_utils,
)
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir import employee_ir
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events import (
	finding_loss_gate,
	loss_stock_entry,
)
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events import (
	main_slip_inject as msi,
)
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.finding_loss_gate import (
	is_loss_booking_blocked,
	validate_loss_rows_against_gate,
)
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.precision import (
	EIR_OPERATION_WEIGHT_FIELDS,
	LOSS_DETAIL_WEIGHT_FIELDS,
	round_employee_ir_weights_to_precision,
	set_received_gross_wt_with_finding,
)
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils import (
	get_loss_qty_in_grams,
	validate_loss_tables_required,
	validate_manually_book_loss_details,
)
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.employee_ir import (
	EmployeeIR,
)
from jewellery_erpnext.jewellery_erpnext.doctype.employee_loss_entry import (
	employee_loss_entry as ele,
)
from jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log import (
	create_mop_log_for_employee_ir_loss,
	get_current_mop_balance_rows,
)
from jewellery_erpnext.property_setter_guard import (
	ensure_field_precision_property_setters,
)


class _StubEIR:
	"""Minimal stand-in that supports the pieces validate_process_loss touches.

	Avoids the full Document machinery so the baseline calculation can be
	verified in isolation without a site-level fixture.
	"""

	def __init__(self, ops, book_metal_loss_returns=None):
		self.docstatus = 0
		self.type = "Receive"
		self.company = "GE"
		self.department = "Trishul - GEPL"
		# Department Operation the receive belongs to; None configures no
		# finding-category loss gate, so the baseline behaviour is unchanged.
		self.operation = None
		self.employee_ir_operations = ops
		self.employee_loss_details = []
		self.manually_book_loss_details = []
		self.mop_loss_details_total = 0
		# Every real Document carries `flags`; validate_process_loss stashes the
		# blocked loss variants on it before booking.
		self.flags = frappe._dict()
		self._bml_returns = book_metal_loss_returns or []

	def append(self, table, row):
		assert table == "employee_loss_details"
		self.employee_loss_details.append(frappe._dict(row))

	def book_metal_loss(self, *args, **kwargs):
		# `validate_process_loss` invokes `self.book_metal_loss(...)`; bind it
		# to a stub return so the baseline calculation under test runs in
		# isolation from the proportional-distribution algorithm.
		return self._bml_returns


class TestMopLossDetailsTotalBaseline(IntegrationTestCase):
	"""mop_loss_details_total reflects the MOP baseline available for loss,
	independent of how that loss is later split between auto and manual rows.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	def _run(self, ops, book_metal_loss_returns=None):
		stub = _StubEIR(ops, book_metal_loss_returns=book_metal_loss_returns)

		patches = [
			patch(
				"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.employee_ir.frappe.get_cached_value",
				return_value=None,
			),
			patch(
				"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.employee_ir.frappe.db.get_value",
				return_value=None,
			),
		]
		for p in patches:
			p.start()
			self.addCleanup(p.stop)

		EmployeeIR.validate_process_loss(stub)
		return stub

	def test_baseline_is_sum_of_gwt_minus_rgwt(self):
		ops = [
			frappe._dict(
				{
					"manufacturing_work_order": "MWO-1",
					"manufacturing_operation": "MOP-1",
					"gross_wt": 4.6528,
					"received_gross_wt": 4.0,
				}
			),
			frappe._dict(
				{
					"manufacturing_work_order": "MWO-2",
					"manufacturing_operation": "MOP-2",
					"gross_wt": 5.0,
					"received_gross_wt": 4.5,
				}
			),
		]
		stub = self._run(ops)
		self.assertAlmostEqual(stub.mop_loss_details_total, 1.153, places=3)

	def test_baseline_ignores_gain_rows(self):
		"""Rows where received >= gross don't contribute to the loss baseline."""
		ops = [
			frappe._dict(
				{
					"manufacturing_work_order": "MWO-1",
					"manufacturing_operation": "MOP-1",
					"gross_wt": 4.0,
					"received_gross_wt": 4.5,
				}
			),
			frappe._dict(
				{
					"manufacturing_work_order": "MWO-2",
					"manufacturing_operation": "MOP-2",
					"gross_wt": 5.0,
					"received_gross_wt": 4.5,
				}
			),
		]
		stub = self._run(ops)
		self.assertAlmostEqual(stub.mop_loss_details_total, 0.5, places=3)

	def test_baseline_independent_of_manual_loss(self):
		"""Adding manual loss rows must NOT shrink mop_loss_details_total —
		that's the whole point of the pre-deduction semantic.
		"""
		ops = [
			frappe._dict(
				{
					"manufacturing_work_order": "MWO-1",
					"manufacturing_operation": "MOP-1",
					"gross_wt": 10.0,
					"received_gross_wt": 7.0,
				}
			),
		]
		stub = self._run(ops)
		stub.manually_book_loss_details = [
			frappe._dict(
				{"proportionally_loss": 1.0, "manufacturing_work_order": "MWO-1"}
			)
		]
		# Re-running validate_process_loss with a manual row present must not
		# change the baseline; only the auto-distributed total would shrink.

		EmployeeIR.validate_process_loss(stub)
		self.assertAlmostEqual(stub.mop_loss_details_total, 3.0, places=3)

	def test_customer_loss_spill_shows_no_popup(self):
		"""Loss landing on customer-owned metal is booked without any dialog."""
		ops = [
			frappe._dict(
				{
					"manufacturing_work_order": "MWO-1",
					"manufacturing_operation": "MOP-1",
					"gross_wt": 2.55,
					"received_gross_wt": 2.51,
				}
			),
		]
		stub = _StubEIR(ops)

		def _book_with_customer_spill(*args, **kwargs):
			stub.flags.setdefault("customer_loss_spill", []).append(
				{
					"customer": "TNCU0085",
					"item_code": "M-G-18KT-75.4-P",
					"batch_no": "B-1",
					"qty": 0.04,
				}
			)
			return []

		stub.book_metal_loss = _book_with_customer_spill
		module = "jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.employee_ir"
		with patch(f"{module}.frappe.get_cached_value", return_value=None), patch(
			f"{module}.frappe.db.get_value", return_value=None
		), patch(f"{module}.frappe.msgprint") as msgprint:
			EmployeeIR.validate_process_loss(stub)

		self.assertTrue(stub.flags.customer_loss_spill)
		msgprint.assert_not_called()


class TestDraftSaveCustomerLossIsSilent(IntegrationTestCase):
	"""A draft save that books loss on customer-owned metal shows no dialog.

	Runs the real validate_process_loss with only the loss engine stubbed. Both
	triggers of the old save-time popup are present -- an automatic row and a
	manually booked row, each on a customer batch -- and the loss must still be
	booked.
	"""

	ROW = {
		"item_code": "M-T",
		"qty": 1.0,
		"batch_no": "B-CUST",
		"manufacturing_work_order": "MWO-T",
		"manufacturing_operation": "MOP-T",
		"proportionally_loss": 0.01,
		"received_gross_weight": 0.99,
		"customer": "CUST-T",
	}

	@classmethod
	def setUpClass(cls):
		pass

	def _stub(self):
		row = self.ROW

		class SpillingStub(_StubEIR):
			def __getattr__(self, name):
				# Anything the stub lacks runs the real EmployeeIR code, so a helper
				# put back on the save path is exercised here rather than skipped.
				attr = getattr(EmployeeIR, name)
				return attr.__get__(self) if hasattr(attr, "__get__") else attr

			def book_metal_loss(self, *args, **kwargs):
				# A flat-split share landing on the customer's batch.
				return [dict(row)]

		stub = SpillingStub(
			[
				frappe._dict(
					{
						"manufacturing_work_order": "MWO-T",
						"manufacturing_operation": "MOP-T",
						"gross_wt": 1.0,
						"received_gross_wt": 0.99,
					}
				)
			]
		)
		stub.manually_book_loss_details = [
			frappe._dict(
				{
					"item_code": "M-T",
					"batch_no": "B-CUST-M",
					"proportionally_loss": 0.02,
				}
			)
		]
		return stub

	def _validate(self, stub, no_wastage_batches=()):
		with (
			patch.object(employee_ir.frappe, "get_cached_value", return_value=None),
			patch.object(employee_ir, "_bulk_variant_of", return_value={}),
			patch.object(
				employee_ir,
				"_bulk_no_wastage_batches",
				return_value=set(no_wastage_batches),
			),
			patch("frappe.msgprint") as msgprint,
			patch("frappe.publish_realtime") as publish,
		):
			EmployeeIR.validate_process_loss(stub)
		return msgprint, publish

	def test_a_no_wastage_customer_batch_still_throws(self):
		with self.assertRaises(frappe.ValidationError):
			self._validate(self._stub(), no_wastage_batches={"B-CUST"})

	def test_loss_on_customer_metal_is_booked_without_a_dialog(self):
		stub = self._stub()
		msgprint, publish = self._validate(stub)

		# Nothing is shown on save.
		msgprint.assert_not_called()
		publish.assert_not_called()
		# The loss is still booked on the customer's batch.
		(booked,) = stub.employee_loss_details
		self.assertEqual(booked.batch_no, "B-CUST")
		self.assertEqual(booked.proportionally_loss, 0.01)


class TestBookMetalLossPrecisionResidual(IntegrationTestCase):
	"""Independently-rounded rows must reconcile to flt(loss, 3) exactly."""

	@classmethod
	def setUpClass(cls):
		pass

	def _run(self, mop_log_rows, gwt, r_gwt, manual_loss_rows=None):
		# Use a simple dict-like object instead of MagicMock to ensure proper iteration
		class DocStub:
			def __init__(self, manual_rows):
				self.manually_book_loss_details = manual_rows or []
				# No finding-category loss gate configured for these baselines.
				self.operation = None

		doc = DocStub(manual_loss_rows)

		patches = [
			patch(
				"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.employee_ir.frappe.get_cached_value",
				return_value=frappe._dict(
					{
						"metal_type": "Gold",
						"metal_touch": "22KT",
						"metal_purity": "91.9",
						"master_bom": "BOM-X",
						"is_finding_mwo": 0,
					}
				),
			),
			patch(
				"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.employee_ir.frappe.get_system_settings",
				return_value="Banker's Rounding (legacy)",
			),
			patch(
				"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.employee_ir.frappe.db.get_all",
				return_value=mop_log_rows,
			),
			patch(
				"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.employee_ir.frappe.db.get_value",
				return_value=frappe._dict(
					{
						"metal_type": "Gold",
						"metal_touch": "22KT",
						"metal_purity": "91.9",
						"master_bom": "BOM-X",
						"is_finding_mwo": 0,
					}
				),
			),
			patch(
				"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.employee_ir.get_item_from_attribute_full",
				return_value=frappe._dict({"name": "M-G-22KT-91.9-Y"}),
			),
		]
		for p in patches:
			p.start()
			self.addCleanup(p.stop)

		return EmployeeIR.book_metal_loss(
			doc,
			mwo="MWO-1",
			opt="MOP-1",
			gwt=gwt,
			r_gwt=r_gwt,
			allowed_loss_percentage=None,
		)

	def test_three_equal_rows_residual_anchored(self):
		"""3 rows × 1.0g, loss 1.0g => each rounds to 0.333 (sum 0.999).
		The residual 0.001 must be added to one row so the sum is 1.000.
		"""
		rows = [
			frappe._dict(
				{
					"item_code": "M-G-22KT-91.9-Y",
					"batch_no": f"B{i}",
					"qty": 1.0,
					"pcs": 0,
				}
			)
			for i in range(3)
		]
		result = self._run(rows, gwt=4.0, r_gwt=3.0)
		total = sum(flt(e["proportionally_loss"], 3) for e in result)
		self.assertAlmostEqual(total, 1.000, places=3)
		# Each row is rounded to 3 dp; one carries the residual.
		for entry in result:
			self.assertEqual(
				entry["proportionally_loss"], flt(entry["proportionally_loss"], 3)
			)

	def test_sum_matches_loss_after_manual_deduction(self):
		"""Manual loss reduces the auto baseline; the auto rows still
		reconcile exactly to (gwt - r_gwt - manual) at precision 3.
		"""
		rows = [
			frappe._dict(
				{"item_code": "M-G-22KT-91.9-Y", "batch_no": "B1", "qty": 1.7, "pcs": 0}
			),
			frappe._dict(
				{"item_code": "F-G-18KT-75.4-Y", "batch_no": "B2", "qty": 1.3, "pcs": 0}
			),
		]
		manual = [
			frappe._dict(
				{
					"manufacturing_work_order": "MWO-1",
					"proportionally_loss": 0.5,
					"stock_uom": "Gram",
				}
			)
		]
		# gwt 5.0 - r_gwt 4.0 - manual 0.5 => loss 0.5 distributed across rows.
		result = self._run(rows, gwt=5.0, r_gwt=4.0, manual_loss_rows=manual)
		total = sum(flt(e["proportionally_loss"], 3) for e in result)
		self.assertAlmostEqual(total, 0.500, places=3)


class TestCreateMopLogForEmployeeIrLoss(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.get_cached_value",
		return_value="Gram",
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.db.exists",
		return_value=False,
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.db.get_value",
		return_value=None,
	)
	@patch("jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.new_doc")
	def test_auto_loss_emits_negative_qty_change(
		self, mock_new_doc, _mock_value, _mock_exists, _mock_uom
	):
		"""Loss row writes qty_change = -loss_weight so MOPLog.validate
		propagates the reduced qty_after_transaction into the prefix bucket.
		"""

		eir = MagicMock()
		eir.name = "EIR-1"

		loss_row = MagicMock()
		loss_row.name = "ELD-row-1"
		loss_row.item_code = "M-G-22KT-91.9-Y"
		loss_row.batch_no = "B-1"
		loss_row.proportionally_loss = 1.126
		loss_row.manufacturing_operation = "MOP-1"
		loss_row.manufacturing_work_order = "MWO-1"

		recorded = {}
		mop_log_doc = MagicMock()

		def _set(name, value):
			recorded[name] = value
			setattr(mop_log_doc, name, value)

		mop_log_doc.set.side_effect = _set
		mock_new_doc.return_value = mop_log_doc

		create_mop_log_for_employee_ir_loss(eir, loss_row, "Auto Employee Loss", 1.130)

		# Real loss delta — qty_change is the negative gram-equivalent.
		self.assertAlmostEqual(mop_log_doc.qty_change, -1.126, places=3)
		# PCS not tracked for metal/finding loss.
		self.assertEqual(mop_log_doc.pcs_change, 0)
		# bridge writer marker
		self.assertEqual(mop_log_doc.is_synced, 1)
		# attribution fields
		self.assertEqual(mop_log_doc.log_category, "Loss Attribution")
		self.assertEqual(mop_log_doc.loss_type, "Auto Employee Loss")
		self.assertAlmostEqual(mop_log_doc.loss_weight, 1.126, places=3)
		self.assertEqual(mop_log_doc.loss_source_row, "ELD-row-1")
		# voucher linkage
		self.assertEqual(mop_log_doc.voucher_type, "Employee IR")
		self.assertEqual(mop_log_doc.voucher_no, "EIR-1")
		mop_log_doc.save.assert_called_once()

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.get_cached_value",
		return_value="Carat",
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.db.exists",
		return_value=False,
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.db.get_value",
		return_value=None,
	)
	@patch("jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.new_doc")
	def test_carat_to_gram_manual_loss(
		self, mock_new_doc, _mock_value, _mock_exists, _mock_uom
	):
		eir = MagicMock()
		eir.name = "EIR-2"
		loss_row = MagicMock()
		loss_row.name = "MBL-1"
		loss_row.item_code = "D-X"
		loss_row.batch_no = "B-D-1"
		loss_row.proportionally_loss = 5.0
		loss_row.manufacturing_operation = "MOP-1"
		loss_row.manufacturing_work_order = "MWO-1"

		mop_log_doc = MagicMock()
		mock_new_doc.return_value = mop_log_doc

		create_mop_log_for_employee_ir_loss(eir, loss_row, "Manually Booked Loss", 5.0)

		# 5 carats × 0.2 = 1 g
		self.assertAlmostEqual(mop_log_doc.loss_weight, 1.0, places=3)
		# qty_change carries the gram-equivalent loss as a negative delta.
		self.assertAlmostEqual(mop_log_doc.qty_change, -1.0, places=3)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.get_cached_value",
		return_value="Gram",
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.db.exists",
		return_value=True,
	)
	@patch("jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.new_doc")
	def test_loss_log_idempotency(self, mock_new_doc, _mock_exists, _mock_uom):
		eir = MagicMock()
		eir.name = "EIR-3"
		loss_row = MagicMock()
		loss_row.name = "ELD-1"
		loss_row.item_code = "M-X"
		loss_row.batch_no = "B-1"
		loss_row.proportionally_loss = 1.0
		loss_row.manufacturing_operation = "MOP-1"
		loss_row.manufacturing_work_order = "MWO-1"

		out = create_mop_log_for_employee_ir_loss(
			eir, loss_row, "Auto Employee Loss", 1.0
		)

		self.assertIsNone(out)
		mock_new_doc.assert_not_called()

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.get_cached_value",
		return_value="Gram",
	)
	@patch("jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.new_doc")
	def test_no_loss_when_zero_or_negative(self, mock_new_doc, _mock_uom):
		eir = MagicMock()
		eir.name = "EIR-4"
		loss_row = MagicMock()
		loss_row.name = "ELD-0"
		loss_row.item_code = "M-X"
		loss_row.batch_no = "B-1"
		loss_row.proportionally_loss = 0
		loss_row.manufacturing_operation = "MOP-1"
		loss_row.manufacturing_work_order = "MWO-1"

		out = create_mop_log_for_employee_ir_loss(
			eir, loss_row, "Auto Employee Loss", 0
		)
		self.assertIsNone(out)
		mock_new_doc.assert_not_called()


class TestManualLossCap(IntegrationTestCase):
	"""Per-MWO total cap: total manual loss cannot exceed (gwt - r_gwt)."""

	@classmethod
	def setUpClass(cls):
		pass

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.db.get_all",
		return_value=[],
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils.frappe.get_cached_value",
		return_value="Gram",
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils.frappe.db.get_single_value",
		return_value=3,
	)
	def test_manual_loss_valid_within_baseline_cap(self, *_):
		"""Manual loss within baseline cap should pass validation."""
		doc = MagicMock()
		doc.docstatus = 0

		# Baseline 1.0 g.
		op = MagicMock()
		op.gross_wt = 10.0
		op.received_gross_wt = 9.0
		op.manufacturing_work_order = "MWO-1"
		doc.employee_ir_operations = [op]

		# 0.5 g manual loss (within 1.0 g baseline).
		mbl = MagicMock()
		mbl.idx = 1
		mbl.item_code = "M-G-22KT-91.9-Y"
		mbl.batch_no = "B-1"
		mbl.manufacturing_operation = "MOP-1"
		mbl.manufacturing_work_order = "MWO-1"
		mbl.proportionally_loss = 0.5
		mbl.pcs = 0
		doc.manually_book_loss_details = [mbl]
		doc.employee_loss_details = []

		try:
			validate_manually_book_loss_details(doc)
		except frappe.exceptions.ValidationError:
			self.fail(
				"validate_manually_book_loss_details raised ValidationError unexpectedly"
			)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.db.get_all",
		return_value=[],
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils.frappe.get_cached_value",
		return_value="Gram",
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils.frappe.db.get_single_value",
		return_value=3,
	)
	def test_manual_loss_combined_with_employee_loss(self, *_):
		"""Employee + manual loss combined cannot exceed baseline."""
		doc = MagicMock()
		doc.docstatus = 0

		# Baseline 1.0 g.
		op = MagicMock()
		op.gross_wt = 10.0
		op.received_gross_wt = 9.0
		op.manufacturing_work_order = "MWO-1"
		doc.employee_ir_operations = [op]

		# Employee loss 0.7 g.
		eld = MagicMock()
		eld.idx = 1
		eld.item_code = "M-X"
		eld.batch_no = "B-1"
		eld.manufacturing_operation = "MOP-1"
		eld.manufacturing_work_order = "MWO-1"
		eld.proportionally_loss = 0.7
		eld.pcs = 0
		doc.employee_loss_details = [eld]

		# Manual loss 0.5 g (0.7 + 0.5 = 1.2 g, exceeds 1.0 g baseline).
		mbl = MagicMock()
		mbl.idx = 1
		mbl.item_code = "M-Y"
		mbl.batch_no = "B-2"
		mbl.manufacturing_operation = "MOP-1"
		mbl.manufacturing_work_order = "MWO-1"
		mbl.proportionally_loss = 0.5
		mbl.pcs = 0
		doc.manually_book_loss_details = [mbl]

		with self.assertRaises(frappe.exceptions.ValidationError):
			validate_manually_book_loss_details(doc)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.db.get_all",
		return_value=[],
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils.frappe.db.get_single_value",
		return_value=3,
	)
	def test_manual_loss_docstatus_submitted_skips_validation(self, *_):
		"""When docstatus != 0, validation should return early."""
		doc = MagicMock()
		doc.docstatus = 1  # Submitted

		result = validate_manually_book_loss_details(doc)

		self.assertIsNone(result)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.db.get_all",
		return_value={"available_pcs": 10},
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils.frappe.get_cached_value",
		return_value="Carat",
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils.frappe.db.get_single_value",
		return_value=3,
	)
	def test_manual_loss_diamond_pcs_validation_negative_pcs_throws(self, *_):
		"""Diamond item with negative PCS should throw error."""
		doc = MagicMock()
		doc.docstatus = 0

		op = MagicMock()
		op.gross_wt = 10.0
		op.received_gross_wt = 9.5
		op.manufacturing_work_order = "MWO-1"
		doc.employee_ir_operations = [op]

		# Diamond item with negative PCS.
		mbl = MagicMock()
		mbl.idx = 1
		mbl.item_code = "D-X"
		mbl.batch_no = "B-D"
		mbl.manufacturing_operation = "MOP-1"
		mbl.manufacturing_work_order = "MWO-1"
		mbl.proportionally_loss = 0.5
		mbl.pcs = -5
		doc.manually_book_loss_details = [mbl]
		doc.employee_loss_details = []

		with self.assertRaises(frappe.exceptions.ValidationError):
			validate_manually_book_loss_details(doc)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.get_available_qty_pcs_for_mop_item"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.db.get_all",
		return_value=[],
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils.frappe.get_cached_value",
		return_value="Carat",
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils.frappe.db.get_single_value",
		return_value=3,
	)
	def test_manual_loss_diamond_pcs_exceeds_available(
		self,
		mock_get_single_value,
		mock_get_cached_value,
		mock_get_all,
		mock_pcs_helper,
	):
		"""Diamond item PCS to book exceeds available PCS should throw."""
		mock_pcs_helper.return_value = {"available_pcs": 5}

		doc = MagicMock()
		doc.docstatus = 0

		op = MagicMock()
		op.gross_wt = 10.0
		op.received_gross_wt = 9.5
		op.manufacturing_work_order = "MWO-1"
		doc.employee_ir_operations = [op]

		# Diamond item attempting to book 10 PCS when only 5 available.
		mbl = MagicMock()
		mbl.idx = 1
		mbl.item_code = "D-X"
		mbl.batch_no = "B-D"
		mbl.manufacturing_operation = "MOP-1"
		mbl.manufacturing_work_order = "MWO-1"
		mbl.proportionally_loss = 0.5
		mbl.pcs = 10
		doc.manually_book_loss_details = [mbl]
		doc.employee_loss_details = []

		with self.assertRaises(frappe.exceptions.ValidationError):
			validate_manually_book_loss_details(doc)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.db.get_all",
		return_value=[],
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils.frappe.get_cached_value",
		return_value="Gram",
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils.frappe.db.get_single_value",
		return_value=3,
	)
	def test_manual_loss_multiple_mwos_independent_baselines(self, *_):
		"""Multiple MWOs should have independent baseline caps."""
		doc = MagicMock()
		doc.docstatus = 0

		# MWO-1: baseline 0.5 g
		op1 = MagicMock()
		op1.gross_wt = 10.0
		op1.received_gross_wt = 9.5
		op1.manufacturing_work_order = "MWO-1"

		# MWO-2: baseline 1.0 g
		op2 = MagicMock()
		op2.gross_wt = 20.0
		op2.received_gross_wt = 19.0
		op2.manufacturing_work_order = "MWO-2"

		doc.employee_ir_operations = [op1, op2]

		# Manual loss for MWO-1: 0.3 g (within 0.5 g baseline).
		mbl1 = MagicMock()
		mbl1.idx = 1
		mbl1.item_code = "M-X"
		mbl1.batch_no = "B-1"
		mbl1.manufacturing_operation = "MOP-1"
		mbl1.manufacturing_work_order = "MWO-1"
		mbl1.proportionally_loss = 0.3
		mbl1.pcs = 0

		# Manual loss for MWO-2: 0.8 g (within 1.0 g baseline).
		mbl2 = MagicMock()
		mbl2.idx = 2
		mbl2.item_code = "M-Y"
		mbl2.batch_no = "B-2"
		mbl2.manufacturing_operation = "MOP-2"
		mbl2.manufacturing_work_order = "MWO-2"
		mbl2.proportionally_loss = 0.8
		mbl2.pcs = 0

		doc.manually_book_loss_details = [mbl1, mbl2]
		doc.employee_loss_details = []

		try:
			validate_manually_book_loss_details(doc)
		except frappe.exceptions.ValidationError:
			self.fail(
				"validate_manually_book_loss_details raised ValidationError unexpectedly"
			)


class TestBookMetalLossSpecExamples(IntegrationTestCase):
	"""Run the spec's worked examples directly through book_metal_loss and
	assert the proportional loss values. Verifies the C4 fix is correct.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	def _run(self, mop_log_rows, gwt, r_gwt, manual_loss_rows=None):
		class DocStub:
			def __init__(self, manual_rows):
				self.manually_book_loss_details = manual_rows or []
				# No finding-category loss gate configured for these baselines.
				self.operation = None

		doc = DocStub(manual_loss_rows)

		patches = [
			patch(
				"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.employee_ir.frappe.get_cached_value",
				return_value=frappe._dict(
					{
						"metal_type": "Gold",
						"metal_touch": "22KT",
						"metal_purity": "91.9",
						"master_bom": "BOM-X",
						"is_finding_mwo": 0,
					}
				),
			),
			patch(
				"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.employee_ir.frappe.get_system_settings",
				return_value="Banker's Rounding (legacy)",
			),
			patch(
				"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.employee_ir.frappe.db.get_all",
				return_value=mop_log_rows,
			),
			patch(
				"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.employee_ir.get_item_from_attribute_full",
				return_value=frappe._dict({"name": "M-G-22KT-91.9-Y"}),
			),
		]
		for p in patches:
			p.start()
			self.addCleanup(p.stop)

		return EmployeeIR.book_metal_loss(
			doc,
			mwo="MWO-1",
			opt="MOP-1",
			gwt=gwt,
			r_gwt=r_gwt,
			allowed_loss_percentage=None,
		)

	def test_example1_same_metal_multiple_batches(self):
		"""Example 1 from the spec:
		25.75 + 0.09 = 25.84, total loss 1.130
		Proportional => 1.126 / 0.004
		"""
		rows = [
			frappe._dict(
				{
					"item_code": "M-G-22KT-91.9-Y",
					"batch_no": "B1",
					"qty": 25.75,
					"pcs": 0,
				}
			),
			frappe._dict(
				{
					"item_code": "M-G-22KT-91.9-Y",
					"batch_no": "B2",
					"qty": 0.09,
					"pcs": 0,
				}
			),
		]
		result = self._run(rows, gwt=25.84, r_gwt=24.71)

		by_batch = {entry["batch_no"]: entry for entry in result}
		self.assertAlmostEqual(by_batch["B1"]["proportionally_loss"], 1.126, places=2)
		self.assertAlmostEqual(by_batch["B2"]["proportionally_loss"], 0.004, places=2)
		total_loss = sum(e["proportionally_loss"] for e in result)
		self.assertAlmostEqual(total_loss, 1.130, places=2)

	def test_example2_metal_and_finding(self):
		"""Example 2 from the spec:
		Items 2, 0.5, 1.5, 1 (total 5), loss 1
		Expected: 0.4, 0.1, 0.3, 0.2
		"""
		rows = [
			frappe._dict(
				{"item_code": "M-G-22KT-91.9-Y", "batch_no": "B1", "qty": 2.0, "pcs": 0}
			),
			frappe._dict(
				{"item_code": "M-G-22KT-91.9-Y", "batch_no": "B2", "qty": 0.5, "pcs": 0}
			),
			frappe._dict(
				{
					"item_code": "F-G-18KT-75.4-Y-BL",
					"batch_no": "B3",
					"qty": 1.5,
					"pcs": 0,
				}
			),
			frappe._dict(
				{
					"item_code": "F-G-18KT-75.4-Y-CHA",
					"batch_no": "B4",
					"qty": 1.0,
					"pcs": 0,
				}
			),
		]
		result = self._run(rows, gwt=5.0, r_gwt=4.0)

		by_batch = {entry["batch_no"]: entry for entry in result}
		self.assertAlmostEqual(by_batch["B1"]["proportionally_loss"], 0.4, places=2)
		self.assertAlmostEqual(by_batch["B2"]["proportionally_loss"], 0.1, places=2)
		self.assertAlmostEqual(by_batch["B3"]["proportionally_loss"], 0.3, places=2)
		self.assertAlmostEqual(by_batch["B4"]["proportionally_loss"], 0.2, places=2)

	def test_no_loss_when_gwt_equals_r_gwt(self):
		"""gwt == r_gwt => no loss, empty result."""
		rows = [
			frappe._dict(
				{"item_code": "M-G-22KT-91.9-Y", "batch_no": "B1", "qty": 5.0, "pcs": 0}
			),
		]
		result = self._run(rows, gwt=5.0, r_gwt=5.0)
		self.assertEqual(result, [])

	def test_single_tier_still_splits_proportionally(self):
		"""Explicit regression: with one ownership tier the waterfall IS the old split."""
		rows = [
			frappe._dict(
				{"item_code": "M-G-22KT-91.9-Y", "batch_no": "B1", "qty": 3.0, "pcs": 0}
			),
			frappe._dict(
				{"item_code": "M-G-22KT-91.9-Y", "batch_no": "B2", "qty": 1.0, "pcs": 0}
			),
		]
		result = self._run(rows, gwt=10.0, r_gwt=9.6)
		by_batch = {e["batch_no"]: e for e in result}
		self.assertAlmostEqual(by_batch["B1"]["proportionally_loss"], 0.3, places=3)
		self.assertAlmostEqual(by_batch["B2"]["proportionally_loss"], 0.1, places=3)

	def test_dgo_rows_excluded_from_auto_loss(self):
		"""Rows with item_code prefix not in M/F must not be allocated loss."""
		rows = [
			frappe._dict(
				{"item_code": "M-G-22KT-91.9-Y", "batch_no": "B1", "qty": 1.0, "pcs": 0}
			),
			frappe._dict({"item_code": "D-X", "batch_no": "BD1", "qty": 2.0, "pcs": 5}),
			frappe._dict(
				{"item_code": "G-X", "batch_no": "BG1", "qty": 3.0, "pcs": 10}
			),
			frappe._dict({"item_code": "O-X", "batch_no": "BO1", "qty": 4.0, "pcs": 0}),
		]
		result = self._run(rows, gwt=1.0, r_gwt=0.5)

		batches = {entry["batch_no"] for entry in result}
		self.assertEqual(batches, {"B1"})


class TestLossLogIncludedInBalance(IntegrationTestCase):
	"""Loss attribution rows post a real qty_change reduction, so the balance
	helper MUST include them so downstream consumers (Make Receive Entry
	availability, manual loss validation, EOD SRE reconcile) see the
	post-loss balance.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.db.get_all"
	)
	def test_get_current_mop_balance_rows_does_not_filter_log_category(
		self, mock_get_all
	):
		mock_get_all.return_value = []

		get_current_mop_balance_rows("MOP-1")

		_args, kwargs = mock_get_all.call_args
		filters = kwargs["filters"]
		# Filter must NOT exclude loss-attribution rows — they affect balance.
		self.assertNotIn("log_category", filters)
		self.assertEqual(filters["is_cancelled"], 0)
		self.assertEqual(filters["manufacturing_operation"], "MOP-1")


class TestLossMopLogReducesBalance(IntegrationTestCase):
	"""Negative qty_change must reduce qty_after_transaction across the three
	balance views (overall prefix, item-based, batch-based) and PCS balances
	must be preserved (loss is recorded by weight, not by piece count).
	"""

	@classmethod
	def setUpClass(cls):
		pass

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.get_cached_value",
		return_value="Gram",
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.db.exists",
		return_value=False,
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.db.get_value",
		return_value=None,
	)
	@patch("jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.new_doc")
	def test_no_prior_balance_yields_negative_qty_after_transaction(
		self, mock_new_doc, _mock_value, _mock_exists, _mock_uom
	):
		"""Edge case: no prior MOP Log row for this (item, batch). Loss still
		records the delta so MOP Log + Manufacturing Operation reflect the
		discrepancy (a missing prior balance is itself a problem the operator
		needs to see).
		"""

		recorded = {}
		mop_log_doc = MagicMock()

		def _set(name, value):
			recorded[name] = value

		mop_log_doc.set.side_effect = _set
		mock_new_doc.return_value = mop_log_doc

		eir = MagicMock()
		eir.name = "EIR-EMPTY"
		loss_row = MagicMock()
		loss_row.name = "ELD-EMPTY"
		loss_row.item_code = "M-X"
		loss_row.batch_no = "B-X"
		loss_row.proportionally_loss = 0.5
		loss_row.manufacturing_operation = "MOP-EMPTY"
		loss_row.manufacturing_work_order = "MWO-EMPTY"

		create_mop_log_for_employee_ir_loss(eir, loss_row, "Auto Employee Loss", 0.5)

		# qty_change is -0.5 regardless of prior balance.
		self.assertAlmostEqual(mop_log_doc.qty_change, -0.5, places=3)
		# qty_after_transaction = 0 - 0.5 = -0.5 (balance now negative; flag
		# to operator that prior balance was missing).
		self.assertAlmostEqual(recorded["qty_after_transaction"], -0.5, places=3)


class TestManualLossDgPcsValidation(IntegrationTestCase):
	"""validate_manually_book_loss_details adds a D/G PCS cap that consults
	the same MOP Log balance helper used by Make Receive Entry.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	def _make_doc(self, manual_rows, op_baseline=None):
		"""Compose the minimum doc-shape needed for validate_*."""
		doc = MagicMock()
		doc.docstatus = 0
		doc.manually_book_loss_details = manual_rows
		# Baseline source for the per-MWO cap; default = generous (10g).
		op = MagicMock()
		if op_baseline:
			op.gross_wt, op.received_gross_wt, op.manufacturing_work_order = op_baseline
		else:
			op.gross_wt = 100.0
			op.received_gross_wt = 90.0
			op.manufacturing_work_order = "MWO-1"
		doc.employee_ir_operations = [op]
		return doc

	def _mbl(self, item_code, batch_no, loss_qty, pcs):
		row = MagicMock()
		row.idx = 1
		row.item_code = item_code
		row.batch_no = batch_no
		row.proportionally_loss = loss_qty
		row.pcs = pcs
		row.manufacturing_operation = "MOP-1"
		row.manufacturing_work_order = "MWO-1"
		row.variant_of = item_code[0]
		return row

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils.frappe.db.get_single_value",
		return_value=3,
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils.frappe.get_cached_value",
		return_value="Carat",
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils.frappe.db.get_value",
		# qty_after_transaction_batch_based balance lookup → 5g (covers loss).
		return_value=5.0,
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.db.get_all"
	)
	def test_t17_d_pcs_within_available_passes(self, mock_get_all, *_):
		"""T17 — D row with PCS <= available_pcs passes validation."""

		# Helper sees MOP Log batch with 10 PCS available.
		mock_get_all.return_value = [
			frappe._dict(
				{
					"item_code": "D-X",
					"batch_no": "BD1",
					"qty_after_transaction_batch_based": 5.0,
					"pcs_after_transaction_batch_based": 10,
					"name": "MOPLOG-D17",
				}
			)
		]
		doc = self._make_doc([self._mbl("D-X", "BD1", 1.0, 5)])
		# 1 carat == 0.2g loss; baseline 10g → cap fine; PCS 5 ≤ 10 → fine.
		validate_manually_book_loss_details(doc)  # must not raise

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils.frappe.db.get_single_value",
		return_value=3,
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils.frappe.get_cached_value",
		return_value="Carat",
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils.frappe.db.get_value",
		return_value=5.0,
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.db.get_all"
	)
	def test_t18_d_pcs_over_available_throws(self, mock_get_all, *_):
		"""T18 — D row with PCS > available_pcs throws."""

		mock_get_all.return_value = [
			frappe._dict(
				{
					"item_code": "D-X",
					"batch_no": "BD1",
					"qty_after_transaction_batch_based": 5.0,
					"pcs_after_transaction_batch_based": 3,
					"name": "MOPLOG-D18",
				}
			)
		]
		doc = self._make_doc([self._mbl("D-X", "BD1", 1.0, 5)])
		with self.assertRaises(frappe.exceptions.ValidationError):
			validate_manually_book_loss_details(doc)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils.frappe.db.get_single_value",
		return_value=3,
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils.frappe.get_cached_value",
		return_value="Carat",
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils.frappe.db.get_value",
		return_value=5.0,
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.db.get_all"
	)
	def test_t19_g_pcs_over_available_throws(self, mock_get_all, *_):
		"""T19 — G row with PCS > available_pcs throws (same rule as D)."""

		mock_get_all.return_value = [
			frappe._dict(
				{
					"item_code": "G-X",
					"batch_no": "BG1",
					"qty_after_transaction_batch_based": 5.0,
					"pcs_after_transaction_batch_based": 2,
					"name": "MOPLOG-G19",
				}
			)
		]
		doc = self._make_doc([self._mbl("G-X", "BG1", 1.0, 5)])
		with self.assertRaises(frappe.exceptions.ValidationError):
			validate_manually_book_loss_details(doc)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils.frappe.db.get_single_value",
		return_value=3,
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils.frappe.get_cached_value",
		return_value="Carat",
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils.frappe.db.get_value",
		return_value=5.0,
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.db.get_all",
		return_value=[],
	)
	def test_t20_d_negative_pcs_throws(self, *_):
		"""T20 — D row with negative pcs throws."""

		doc = self._make_doc([self._mbl("D-X", "BD1", 1.0, -1)])
		with self.assertRaises(frappe.exceptions.ValidationError):
			validate_manually_book_loss_details(doc)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils.frappe.db.get_single_value",
		return_value=3,
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils.frappe.get_cached_value",
		return_value="Gram",
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils.frappe.db.get_value",
		return_value=5.0,
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.db.get_all"
	)
	def test_t21_mf_loss_skips_pcs_check(self, mock_get_all, *_):
		"""T21 — M/F manual loss does not invoke PCS gate even when pcs is 0
		on a balance that would otherwise cap to 0; i.e. no spurious throw.
		"""

		mock_get_all.return_value = []
		doc = self._make_doc([self._mbl("M-X", "B1", 1.0, 0)])
		validate_manually_book_loss_details(doc)


class TestLossMopLogPcsRegression(IntegrationTestCase):
	"""Regression guards for the existing D/G negative pcs_change contract
	in create_mop_log_for_employee_ir_loss. PCS reconciliation must NOT
	change the loss MOP Log emission rules.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	def _setup(self, item_code, pcs):
		eir = MagicMock()
		eir.name = "EIR-PCS"
		loss_row = MagicMock()
		loss_row.name = "MBL-PCS"
		loss_row.item_code = item_code
		loss_row.batch_no = "B1"
		loss_row.proportionally_loss = 1.0
		loss_row.pcs = pcs
		loss_row.manufacturing_operation = "MOP-1"
		loss_row.manufacturing_work_order = "MWO-1"
		return eir, loss_row

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.get_cached_value",
		return_value="Gram",
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.db.exists",
		return_value=False,
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.db.get_value",
		return_value=None,
	)
	@patch("jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.new_doc")
	def test_t22_d_loss_emits_negative_pcs_change(self, mock_new_doc, *_):
		"""T22 — D loss MOP Log must emit pcs_change = -loss_row.pcs."""

		eir, loss_row = self._setup("D-X", 4)
		mop_log_doc = MagicMock()
		mock_new_doc.return_value = mop_log_doc
		create_mop_log_for_employee_ir_loss(eir, loss_row, "Manually Booked Loss", 1.0)
		self.assertEqual(mop_log_doc.pcs_change, -4)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.get_cached_value",
		return_value="Gram",
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.db.exists",
		return_value=False,
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.db.get_value",
		return_value=None,
	)
	@patch("jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log.frappe.new_doc")
	def test_t23_m_loss_emits_zero_pcs_change(self, mock_new_doc, *_):
		"""T23 — M loss MOP Log keeps pcs_change=0 even when loss_row.pcs is set."""

		eir, loss_row = self._setup("M-X", 4)  # pcs would be ignored for M
		mop_log_doc = MagicMock()
		mock_new_doc.return_value = mop_log_doc
		create_mop_log_for_employee_ir_loss(eir, loss_row, "Manually Booked Loss", 1.0)
		self.assertEqual(mop_log_doc.pcs_change, 0)


# Resolve to the app root so the tests stay path-independent.
_APP_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))


def _load_doctype_json(rel_path: str) -> dict:
	with open(os.path.join(_APP_ROOT, rel_path)) as f:
		return json.load(f)


def _float_fields_with_precision(doctype_json: dict) -> dict[str, str | None]:
	return {
		f["fieldname"]: f.get("precision")
		for f in doctype_json["fields"]
		if f.get("fieldtype") == "Float"
	}


class TestSchemaPrecision(IntegrationTestCase):
	"""DocType JSON precision attribute is the source of truth at migrate
	time — every covered Float weight field must declare precision=3.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	def test_employee_ir_operation_weight_fields_precision_3(self):
		j = _load_doctype_json(
			"doctype/employee_ir_operation/employee_ir_operation.json"
		)
		fields = _float_fields_with_precision(j)
		for f in EIR_OPERATION_WEIGHT_FIELDS:
			self.assertEqual(
				fields.get(f),
				"3",
				f"{f} on Employee IR Operation must have precision=3",
			)

	def test_employee_loss_details_precision_3(self):
		j = _load_doctype_json(
			"doctype/employee_loss_details/employee_loss_details.json"
		)
		fields = _float_fields_with_precision(j)
		for f in LOSS_DETAIL_WEIGHT_FIELDS:
			self.assertEqual(fields.get(f), "3", f"{f} must have precision=3")

	def test_manually_book_loss_details_precision_3(self):
		j = _load_doctype_json(
			"doctype/manually_book_loss_details/manually_book_loss_details.json"
		)
		fields = _float_fields_with_precision(j)
		for f in LOSS_DETAIL_WEIGHT_FIELDS:
			self.assertEqual(fields.get(f), "3", f"{f} must have precision=3")

	def test_employee_ir_mop_loss_details_total_precision_3(self):
		j = _load_doctype_json("doctype/employee_ir/employee_ir.json")
		fields = _float_fields_with_precision(j)
		self.assertEqual(fields.get("mop_loss_details_total"), "3")

	def test_manufacturing_operation_weight_fields_precision_3(self):
		j = _load_doctype_json(
			"doctype/manufacturing_operation/manufacturing_operation.json"
		)
		fields = _float_fields_with_precision(j)
		# Subset directly tied to weight bookkeeping; Int / time / pcs
		# fields are intentionally excluded from precision=3.
		for f in (
			"gross_wt",
			"net_wt",
			"finding_wt",
			"diamond_wt",
			"gemstone_wt",
			"diamond_wt_in_gram",
			"gemstone_wt_in_gram",
			"received_gross_wt",
			"received_net_wt",
			"loss_wt",
			"prev_gross_wt",
			"other_wt",
		):
			self.assertEqual(
				fields.get(f),
				"3",
				f"{f} on Manufacturing Operation must have precision=3",
			)


class TestRuntimePrecisionRounder(IntegrationTestCase):
	"""``round_employee_ir_weights_to_precision`` rounds in-memory doc
	values before validate. Any field with sub-3-decimal input loses tail
	digits.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	def _doc_with_op(self, **op_overrides):
		doc = MagicMock()
		op = frappe._dict({f: 0.0 for f in EIR_OPERATION_WEIGHT_FIELDS})
		op.update(op_overrides)
		# child.set must mutate the underlying dict.
		op_mock = MagicMock()
		for k, v in op.items():
			setattr(op_mock, k, v)
		op_mock.set.side_effect = lambda k, v: setattr(op_mock, k, v)
		doc.employee_ir_operations = [op_mock]
		doc.mop_loss_details_total = None
		doc.employee_loss_details = []
		doc.manually_book_loss_details = []
		return doc, op_mock

	def test_employee_ir_operation_gross_wt_rounded_to_3(self):
		doc, op = self._doc_with_op(gross_wt=1.234567)
		round_employee_ir_weights_to_precision(doc)
		self.assertAlmostEqual(op.gross_wt, 1.235, places=6)

	def test_received_gross_wt_rounded_to_3(self):
		doc, op = self._doc_with_op(received_gross_wt=2.111199)
		round_employee_ir_weights_to_precision(doc)
		self.assertAlmostEqual(op.received_gross_wt, 2.111, places=6)

	def test_mop_loss_details_total_rounded_when_present(self):
		doc, _op = self._doc_with_op()
		doc.mop_loss_details_total = 5.6789
		round_employee_ir_weights_to_precision(doc)
		self.assertAlmostEqual(doc.mop_loss_details_total, 5.679, places=6)

	def test_loss_detail_proportionally_loss_rounded(self):
		doc, _op = self._doc_with_op()
		row = MagicMock()
		row.proportionally_loss = 0.123456
		row.net_weight = 0.0
		row.received_gross_weight = 0.0
		row.main_slip_consumption = 0.0
		row.set.side_effect = lambda k, v: setattr(row, k, v)
		doc.manually_book_loss_details = [row]
		round_employee_ir_weights_to_precision(doc)
		self.assertAlmostEqual(row.proportionally_loss, 0.123, places=6)


def _eir(
	rows,
	employee_loss_details=None,
	manually_book_loss_details=None,
	type_="Receive",
	docstatus=0,
):
	doc = MagicMock()
	doc.docstatus = docstatus
	doc.type = type_
	doc.employee_ir_operations = [frappe._dict(r) for r in rows]
	doc.employee_loss_details = [frappe._dict(r) for r in (employee_loss_details or [])]
	doc.manually_book_loss_details = [
		frappe._dict(r) for r in (manually_book_loss_details or [])
	]
	return doc


class TestValidateLossTablesRequired(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def test_receive_loss_without_loss_tables_rejected(self):
		"""gross > received with both tables empty → throw."""
		doc = _eir(
			rows=[
				{
					"gross_wt": 10.0,
					"received_gross_wt": 8.5,
					"manufacturing_work_order": "MWO-1",
				}
			],
		)
		with self.assertRaises(frappe.exceptions.ValidationError):
			validate_loss_tables_required(doc)

	def test_rounded_zero_loss_does_not_require_loss_tables(self):
		"""Loss = 0.0004 rounds to 0.000 → allowed even with empty tables."""
		doc = _eir(
			rows=[
				{
					"gross_wt": 10.0004,
					"received_gross_wt": 10.0000,
					"manufacturing_work_order": "MWO-1",
				}
			],
		)
		validate_loss_tables_required(doc)  # must not throw

	def test_manual_loss_only_allowed(self):
		"""Only manually_book_loss_details populated → allowed."""
		doc = _eir(
			rows=[
				{
					"gross_wt": 10.0,
					"received_gross_wt": 9.0,
					"manufacturing_work_order": "MWO-1",
				}
			],
			manually_book_loss_details=[
				{"item_code": "M-X", "proportionally_loss": 1.0}
			],
		)
		validate_loss_tables_required(doc)

	def test_employee_loss_only_allowed(self):
		"""Only employee_loss_details populated → allowed."""
		doc = _eir(
			rows=[
				{
					"gross_wt": 10.0,
					"received_gross_wt": 9.0,
					"manufacturing_work_order": "MWO-1",
				}
			],
			employee_loss_details=[{"item_code": "M-X", "proportionally_loss": 1.0}],
		)
		validate_loss_tables_required(doc)

	def test_no_loss_no_tables_allowed(self):
		"""gross == received → no loss → tables not required."""
		doc = _eir(
			rows=[
				{
					"gross_wt": 10.0,
					"received_gross_wt": 10.0,
					"manufacturing_work_order": "MWO-1",
				}
			],
		)
		validate_loss_tables_required(doc)

	def test_validator_runs_at_submit_docstatus_zero(self):
		"""Validator is now called from on_submit (docstatus still 0). With
		baseline > 0 and empty tables it must throw — no docstatus skip.
		"""
		doc = _eir(
			rows=[
				{
					"gross_wt": 10.0,
					"received_gross_wt": 8.0,
					"manufacturing_work_order": "MWO-1",
				}
			],
			docstatus=0,
		)
		with self.assertRaises(frappe.exceptions.ValidationError):
			validate_loss_tables_required(doc)

	def test_issue_type_skips_validation(self):
		"""type != "Receive" → validator no-ops."""
		doc = _eir(
			rows=[
				{
					"gross_wt": 10.0,
					"received_gross_wt": 8.0,
					"manufacturing_work_order": "MWO-1",
				}
			],
			type_="Issue",
		)
		validate_loss_tables_required(doc)

	def test_loss_total_must_match_baseline_short_rejects(self):
		"""baseline=2 but tables sum to 1 → throw (under-allocated)."""
		doc = _eir(
			rows=[
				{
					"gross_wt": 10.0,
					"received_gross_wt": 8.0,
					"manufacturing_work_order": "MWO-1",
				}
			],
			manually_book_loss_details=[
				{"item_code": "M-X", "proportionally_loss": 1.0}
			],
		)
		with self.assertRaises(frappe.exceptions.ValidationError):
			validate_loss_tables_required(doc)

	def test_loss_total_must_match_baseline_over_rejects(self):
		"""baseline=1 but combined tables sum to 1.5 → throw (over-allocated)."""
		doc = _eir(
			rows=[
				{
					"gross_wt": 10.0,
					"received_gross_wt": 9.0,
					"manufacturing_work_order": "MWO-1",
				}
			],
			employee_loss_details=[{"item_code": "M-X", "proportionally_loss": 1.0}],
			manually_book_loss_details=[
				{"item_code": "M-Y", "proportionally_loss": 0.5}
			],
		)
		with self.assertRaises(frappe.exceptions.ValidationError):
			validate_loss_tables_required(doc)

	def test_loss_total_match_dg_carat_converted_to_grams(self):
		"""D-item proportionally_loss = 5 carats → 1.0 g; baseline = 1.0 g.
		Carat-to-gram conversion via get_loss_qty_in_grams must match."""
		doc = _eir(
			rows=[
				{
					"gross_wt": 10.0,
					"received_gross_wt": 9.0,
					"manufacturing_work_order": "MWO-1",
				}
			],
			manually_book_loss_details=[
				{"item_code": "D-BRI-VS1", "proportionally_loss": 5.0}
			],
		)
		validate_loss_tables_required(doc)  # 5 carat × 0.2 = 1.0 g == 1.0

	def test_loss_total_within_precision_tolerance(self):
		"""Sub-precision drift (< 0.0005) is allowed; >= 0.001 rejected."""
		# Within tolerance: baseline 1.000, total 1.0004 → flt(_,3) = 1.000.
		doc_ok = _eir(
			rows=[
				{
					"gross_wt": 10.0,
					"received_gross_wt": 9.0,
					"manufacturing_work_order": "MWO-1",
				}
			],
			manually_book_loss_details=[
				{"item_code": "M-X", "proportionally_loss": 1.0004}
			],
		)
		validate_loss_tables_required(doc_ok)

		# Beyond tolerance: baseline 1.000, total 1.0006 → rounds to 1.001 → throw.
		doc_bad = _eir(
			rows=[
				{
					"gross_wt": 10.0,
					"received_gross_wt": 9.0,
					"manufacturing_work_order": "MWO-1",
				}
			],
			manually_book_loss_details=[
				{"item_code": "M-X", "proportionally_loss": 1.0006}
			],
		)
		with self.assertRaises(frappe.exceptions.ValidationError):
			validate_loss_tables_required(doc_bad)


class TestGetLossQtyInGrams(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def setUp(self):
		self.norm = get_loss_qty_in_grams

	def test_diamond_carat_to_gram(self):
		# 1 carat = 0.2 g
		self.assertAlmostEqual(self.norm("D-G-18KT-75.4-Y", 1.0), 0.200, places=3)

	def test_gemstone_carat_to_gram(self):
		# 2 carat = 0.4 g
		self.assertAlmostEqual(self.norm("G-G-18KT-75.4-Y", 2.0), 0.400, places=3)

	def test_metal_unchanged(self):
		self.assertAlmostEqual(self.norm("M-G-22KT-91.9-Y", 1.0), 1.000, places=3)

	def test_finding_unchanged(self):
		self.assertAlmostEqual(self.norm("F-G-18KT-75.4-Y", 1.0), 1.000, places=3)

	def test_other_unchanged(self):
		self.assertAlmostEqual(self.norm("O-MISC-001", 1.0), 1.000, places=3)

	def test_zero_qty(self):
		self.assertEqual(self.norm("D-G-18KT-75.4-Y", 0), 0.0)
		self.assertEqual(self.norm("M-G-22KT-91.9-Y", 0), 0.0)

	def test_none_item_code_returns_qty_unchanged(self):
		# Defensive path for callers that hand in a missing item_code.
		self.assertAlmostEqual(self.norm(None, 1.5), 1.500, places=3)
		self.assertAlmostEqual(self.norm("", 1.5), 1.500, places=3)

	def test_precision_3_rounding(self):
		# 5 carat -> 1 g exactly; ensure we round to 3 dp not extend precision.
		self.assertEqual(self.norm("D-X", 5.0), 1.000)
		# 0.333... carat -> 0.0666... g -> rounded to 0.067
		self.assertAlmostEqual(self.norm("D-X", 1.0 / 3), 0.067, places=3)

	def test_dg_prefix_decided_by_first_char_only(self):
		# Items with prefix Dx-... or Gx-... still convert (single-char rule).
		self.assertAlmostEqual(self.norm("D2-FOO", 5.0), 1.000, places=3)
		# An item code starting with another letter does NOT convert even if
		# 'D' or 'G' appears later.
		self.assertAlmostEqual(self.norm("MD-FOO", 5.0), 5.000, places=3)

	def test_negative_qty_preserved(self):
		# Gain rows (negative loss) should normalize the sign too.
		self.assertAlmostEqual(self.norm("D-X", -1.0), -0.200, places=3)

	def test_mixed_basket_sum_matches_expected(self):
		# Smoke test for the pattern callers will use: sum a heterogeneous
		# loss basket and verify the gram-normalized total.
		basket = [
			("M-G-22KT-91.9-Y", 0.300),
			("F-G-18KT-75.4-Y", 0.200),
			("D-G-18KT-75.4-Y", 1.000),  # 1 ct -> 0.2 g
			("G-G-18KT-75.4-Y", 0.500),  # 0.5 ct -> 0.1 g
		]
		total = sum(self.norm(code, qty) for code, qty in basket)
		self.assertAlmostEqual(total, 0.800, places=3)


# The bug scenario: the operation-matched (Grinding) SRE holds only 0.010 while
# the sibling Casting SRE holds 5.395, both in "Waxing WO - T". A 0.015 loss
# exceeds the op-matched SRE alone but fits the 5.405 batch aggregate.
_WAREHOUSE = "Waxing WO - T"


def _sre_row(name, reserved_qty, mop, warehouse=_WAREHOUSE):
	return {
		"name": name,
		"warehouse": warehouse,
		"reserved_qty": reserved_qty,
		"available_qty": reserved_qty,
		"voucher_qty": 0,
		"reservation_based_on": "Serial and Batch",
		"has_batch_no": 1,
		"company": "KG GK Jewellers Private Limited",
		"voucher_type": "Sales Order",
		"voucher_no": "SAL-ORD-2026-00001",
		"voucher_detail_no": "soi-1",
		"stock_uom": "Gram",
		"manufacturing_operation": mop,
	}


def _row(**fields):
	defaults = {
		"idx": 1,
		"item_code": "M-G-18KT-75.4-Y",
		"batch_no": "KG2F054-MGL18754Y0-F874H",
		"manufacturing_operation": "MOP-525LX",  # Grinding (current op)
	}
	defaults.update(fields)
	return SimpleNamespace(**defaults)


def _mock_sre_eir(**fields):
	defaults = {"name": "gugsvhhbcc"}
	defaults.update(fields)
	return SimpleNamespace(**defaults)


class TestLossSreSelection(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def _find_sre(self, rows, row, qty):
		"""Run _find_sre with frappe.db.sql + frappe.get_doc patched."""

		def fake_get_doc(_doctype, name):
			match = next(r for r in rows if r["name"] == name)
			return SimpleNamespace(
				name=match["name"],
				warehouse=match["warehouse"],
				reserved_qty=match["reserved_qty"],
			)

		with patch(
			"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.loss_stock_entry.frappe"
		) as mock_frappe:
			mock_frappe.db.sql.return_value = rows
			mock_frappe.get_doc.side_effect = fake_get_doc
			return loss_stock_entry._find_sre(
				_mock_sre_eir(),
				row,
				"MWO-T-NE01084-007-14-75.4-Y-01",
				"employee_loss_details",
				qty,
			)

	def test_find_sre_picks_covering_sibling_over_tiny_op_match(self):
		# Op-matched SRE (0.010) cannot cover 0.015; the 5.395 sibling can.
		rows = [
			_sre_row("MAT-SRE-2026-88092", 0.010, "MOP-525LX"),
			_sre_row("MAT-SRE-2026-88093", 5.395, "MOP-UG559"),
		]
		sre_doc, candidates = self._find_sre(rows, _row(), 0.015)

		self.assertEqual(sre_doc.name, "MAT-SRE-2026-88093")
		# Candidates confined to one warehouse, op-match ordered first.
		self.assertEqual(
			[c["name"] for c in candidates],
			["MAT-SRE-2026-88092", "MAT-SRE-2026-88093"],
		)
		self.assertEqual({c["warehouse"] for c in candidates}, {_WAREHOUSE})

	def test_find_sre_keeps_op_match_when_it_covers(self):
		# Op-matched SRE (1.0) covers 0.015, so it wins over the larger sibling.
		rows = [
			_sre_row("MAT-SRE-OPMATCH", 1.0, "MOP-525LX"),
			_sre_row("MAT-SRE-BIG", 5.395, "MOP-UG559"),
		]
		sre_doc, _candidates = self._find_sre(rows, _row(), 0.015)
		self.assertEqual(sre_doc.name, "MAT-SRE-OPMATCH")

	def test_find_sre_confines_to_op_match_warehouse(self):
		# A same-batch SRE in another warehouse must be excluded from candidates.
		rows = [
			_sre_row("MAT-SRE-88092", 0.010, "MOP-525LX", warehouse=_WAREHOUSE),
			_sre_row("MAT-SRE-88093", 5.395, "MOP-UG559", warehouse=_WAREHOUSE),
			_sre_row("MAT-SRE-OTHER", 9.0, "MOP-OTHER", warehouse="Some Other WH"),
		]
		sre_doc, candidates = self._find_sre(rows, _row(), 0.015)
		self.assertEqual(sre_doc.name, "MAT-SRE-88093")
		self.assertEqual({c["warehouse"] for c in candidates}, {_WAREHOUSE})

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.loss_stock_entry._"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.loss_stock_entry.frappe"
	)
	def test_validate_passes_when_selected_sre_covers(
		self, mock_frappe, mock_underscore
	):
		mock_underscore.side_effect = lambda x: x
		candidates = [
			_sre_row("MAT-SRE-2026-88092", 0.010, "MOP-525LX"),
			_sre_row("MAT-SRE-2026-88093", 5.395, "MOP-UG559"),
		]
		sre_doc = SimpleNamespace(
			name="MAT-SRE-2026-88093", warehouse=_WAREHOUSE, reserved_qty=5.395
		)
		# 0.015 <= 5.395 -> no exception.
		loss_stock_entry._validate_sre_qty(
			_mock_sre_eir(), _row(), sre_doc, candidates, 0.015, "employee_loss_details"
		)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.loss_stock_entry._"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.loss_stock_entry.frappe"
	)
	def test_validate_throws_when_no_single_sre_covers(
		self, mock_frappe, mock_underscore
	):
		mock_underscore.side_effect = lambda x: x
		mock_frappe.throw.side_effect = ValidationError
		# 0.010 + 0.008 = 0.018 >= 0.015 in aggregate, but no single SRE covers
		# 0.015 -> must throw (single-covering-SRE policy).
		candidates = [
			_sre_row("A", 0.010, "MOP-525LX"),
			_sre_row("B", 0.008, "MOP-UG559"),
		]
		sre_doc = SimpleNamespace(name="A", warehouse=_WAREHOUSE, reserved_qty=0.010)
		with self.assertRaises(ValidationError):
			loss_stock_entry._validate_sre_qty(
				_mock_sre_eir(),
				_row(),
				sre_doc,
				candidates,
				0.015,
				"employee_loss_details",
			)

	def tearDown(self):
		return super().tearDown()


_TOTAL_RESERVED_PATH = (
	"erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry"
	".get_sre_reserved_qty_for_voucher_detail_no"
)


def _sre(**fields):
	defaults = {
		"voucher_type": "Sales Order",
		"voucher_no": "SAL-ORD-2026-00956",
		"voucher_detail_no": "soi-1",
		"item_code": "M-G-22KT-91.9-Y",
		"name": "MAT-SRE-2026-73342",
		"voucher_qty": 28.2675,
	}
	defaults.update(fields)
	return SimpleNamespace(**defaults)


class TestReservationVoucherQty(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def test_over_reserved_so_lifts_voucher_qty(self):
		# Other active SREs already hold 22.2 against a 28.2675 SO line; the
		# reduced reservation of 7.76 would otherwise exceed the 6.068 allowance.
		sre = _sre()
		with patch(_TOTAL_RESERVED_PATH, return_value=22.2) as mock_total:
			result = loss_stock_entry._reservation_voucher_qty(sre, 7.76)

		self.assertAlmostEqual(result, 29.96)
		mock_total.assert_called_once_with(
			"M-G-22KT-91.9-Y",
			"Sales Order",
			"SAL-ORD-2026-00956",
			"soi-1",
			ignore_sre="MAT-SRE-2026-73342",
		)

	def test_keeps_base_when_not_over_reserved(self):
		# total + qty (5.0 + 7.76 = 12.76) is below the SO qty → keep base.
		sre = _sre()
		with patch(_TOTAL_RESERVED_PATH, return_value=5.0):
			result = loss_stock_entry._reservation_voucher_qty(sre, 7.76)

		self.assertAlmostEqual(result, 28.2675)

	def test_non_sales_order_returns_base(self):
		sre = _sre(voucher_type="Work Order")
		with patch(_TOTAL_RESERVED_PATH) as mock_total:
			result = loss_stock_entry._reservation_voucher_qty(sre, 7.76)

		self.assertAlmostEqual(result, 28.2675)
		mock_total.assert_not_called()

	def test_missing_voucher_detail_returns_base(self):
		sre = _sre(voucher_detail_no=None)
		with patch(_TOTAL_RESERVED_PATH) as mock_total:
			result = loss_stock_entry._reservation_voucher_qty(sre, 7.76)

		self.assertAlmostEqual(result, 28.2675)
		mock_total.assert_not_called()


def _det_flt(value, precision=None, rounding_method=None):
	try:
		num = float(value or 0)
	except (TypeError, ValueError):
		return 0.0
	return round(num, precision) if precision is not None else num


def _se_row(item_code, qty, batch_no=None, idx=1):
	return SimpleNamespace(item_code=item_code, qty=qty, batch_no=batch_no, idx=idx)


def _doc(**fields):
	defaults = {
		"name": "EMP-LOSS-00001",
		"company": "GK",
		"branch": "Main",
		"department": "Casting - GK",
		"manufacturer": "Shubh",
		"employee": "EMP-0001",
		"posting_date": "2026-07-10",
		"posting_time": "10:00:00",
		"msl_warehouse": "EMP-0001 RM - GK",
		"scrap_warehouse": "Casting Scrap - GK",
		"stock_entry": None,
		"subcontracting": "No",
		"items": [_se_row("M-G-18KT-75.4-Y", 5.0)],
	}
	defaults.update(fields)
	d = SimpleNamespace(**defaults)
	d.db_set = MagicMock()
	return d


class _FakeSE:
	"""Captures the Stock Entry payload the builder constructs."""

	def __init__(self, payload):
		self.payload = payload
		self.items = []
		self.name = "SE-LOSS-0001"
		self.saved = False
		self.submitted = False
		self.flags = SimpleNamespace()

	def append(self, table, row):
		self.items.append(row)

	def save(self):
		self.saved = True

	def submit(self):
		self.submitted = True


class TestResolvers(IntegrationTestCase):
	def test_msl_warehouse_found(self):
		with patch("frappe.db.get_value", return_value="EMP RM - GK"):
			self.assertEqual(ele._resolve_msl_warehouse(_doc()), "EMP RM - GK")

	def test_msl_warehouse_missing_throws(self):
		with patch("frappe.db.get_value", return_value=None):
			with self.assertRaises(ValidationError):
				ele._resolve_msl_warehouse(_doc())

	def test_msl_warehouse_no_employee_throws(self):
		with self.assertRaises(ValidationError):
			ele._resolve_msl_warehouse(_doc(employee=None))

	def test_raw_material_and_non_raw_resolve_identically(self):
		"""The behavioural claim of the routing change, not just that it runs.

		Before, ``is_raw_material`` short-circuited to the employee's or
		subcontractor's Raw Material warehouse and returned ``row.item_code``
		unchanged. All four (is_raw_material, subcontracting) combinations must now
		converge on the department Scrap warehouse AND on the manufacturer's loss
		variant -- so the assertion that matters is that the raw-material answer is
		no longer the ORIGINAL item.
		"""
		answers = set()
		for is_raw, sub in [(0, "No"), (1, "No"), (0, "Yes"), (1, "Yes")]:
			eir = _doc(
				is_raw_material=is_raw, subcontracting=sub, subcontractor="Sub-1"
			)
			row = SimpleNamespace(
				item_code="ORIGINAL-ITEM",
				variant_of="VARIANT",
				idx=1,
				loss_type="Loss",
				manufacturing_work_order="MWO-1",
			)

			with patch(
				"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.loss_stock_entry._resolve_scrap_warehouse",
				return_value="Scrap - GK",
			), patch(
				"jewellery_erpnext.jewellery_erpnext.doctype.main_slip.main_slip.get_item_loss_item",
				return_value="LOSS-ITEM-1",
			), patch(
				"frappe.db.get_value",
				side_effect=TestLossManufacturerFallback._get_value(),
			):
				answers.add(
					(
						loss_stock_entry._resolve_t_warehouse(eir),
						loss_stock_entry._resolve_loss_item(
							eir, row, "employee_loss_details"
						),
					)
				)

		# One answer for all four inputs: the branch really is gone.
		self.assertEqual(answers, {("Scrap - GK", "LOSS-ITEM-1")})
		# And it is the loss variant, not the item that was consumed.
		self.assertNotEqual(answers.pop()[1], "ORIGINAL-ITEM")

	def test_scrap_warehouse_resolves_the_single_enabled_warehouse(self):
		with patch(
			"frappe.db.get_all",
			return_value=[frappe._dict({"name": "Casting Scrap - GK"})],
		):
			self.assertEqual(
				loss_stock_entry._resolve_scrap_warehouse(_doc()), "Casting Scrap - GK"
			)

	def test_scrap_warehouse_missing_throws(self):
		"""F3's first precondition: zero enabled Scrap warehouses blocks the submit."""
		with patch("frappe.db.get_all", return_value=[]):
			with self.assertRaises(ValidationError):
				loss_stock_entry._resolve_scrap_warehouse(_doc())

	def test_scrap_warehouse_ambiguous_throws_and_names_both(self):
		"""F3's second precondition: two is as fatal as none, and easier to miss."""
		with patch(
			"frappe.db.get_all",
			return_value=[
				frappe._dict({"name": "Casting Scrap - GK"}),
				frappe._dict({"name": "Casting Scrap 2 - GK"}),
			],
		):
			with self.assertRaises(ValidationError) as ctx:
				loss_stock_entry._resolve_scrap_warehouse(_doc())
		message = str(ctx.exception)
		self.assertIn("Casting Scrap - GK", message)
		self.assertIn("Casting Scrap 2 - GK", message)

	def test_scrap_warehouse_without_department_throws(self):
		with patch("frappe.db.get_all") as mock_get_all:
			with self.assertRaises(ValidationError):
				loss_stock_entry._resolve_scrap_warehouse(_doc(department=None))
		mock_get_all.assert_not_called()

	def test_process_loss_resolves_under_the_manufacturers_own_template(self):
		"""Two manufacturers map the same variant + loss type to different templates. The
		Employee IR's own manufacturer's template must reach get_item_loss_item, whose own
		Variant Loss Table lookup carries no manufacturer filter."""
		from types import SimpleNamespace

		from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events import (
			loss_stock_entry,
		)

		mappings = {"MFR-A": "ML-A", "MFR-B": "ML-B"}
		real_get_value = frappe.db.get_value

		def get_value(doctype, filters=None, *args, **kwargs):
			if doctype == "Variant Loss Table":
				return mappings.get(filters.get("parent"))
			return real_get_value(doctype, filters, *args, **kwargs)

		eir = _doc(manufacturer="MFR-A")
		row = SimpleNamespace(
			item_code="M-G-22KT-91.9-Y", variant_of="M", idx=1, loss_type="Loss"
		)
		with (
			patch("frappe.db.get_value", side_effect=get_value),
			patch(
				"jewellery_erpnext.jewellery_erpnext.doctype.main_slip.main_slip.get_item_loss_item",
				return_value="ML-A-G-22KT-91.9-Y",
			) as mock_resolve,
			patch(
				"jewellery_erpnext.jewellery_erpnext.doctype.main_slip.main_slip.ensure_loss_item_stockable",
				side_effect=lambda item: item,
			),
		):
			loss_item = loss_stock_entry._resolve_loss_item(
				eir, row, "employee_loss_details"
			)

		self.assertEqual(loss_item, "ML-A-G-22KT-91.9-Y")
		mock_resolve.assert_called_once_with(
			eir.company, "M-G-22KT-91.9-Y", "M", "Loss", loss_variant="ML-A"
		)

	def test_scrap_warehouse(self):
		with patch(
			"jewellery_erpnext.jewellery_erpnext.doctype.gemstone_conversion.gemstone_conversion.get_scrap_warehouse",
			return_value="Scrap - GK",
		):
			self.assertEqual(ele._resolve_scrap_warehouse(_doc()), "Scrap - GK")

	def test_scrap_warehouse_no_department_throws(self):
		with self.assertRaises(ValidationError):
			ele._resolve_scrap_warehouse(_doc(department=None))

	def test_loss_item_no_variant_throws(self):
		with patch("frappe.db.get_value", return_value=None):
			with self.assertRaises(ValidationError):
				ele._resolve_loss_item(_doc(), "ITEM-X")

	def test_loss_item_no_manufacturer_throws(self):
		with patch("frappe.db.get_value", return_value="M"):
			with self.assertRaises(ValidationError):
				ele._resolve_loss_item(_doc(manufacturer=None), "M-G-18KT-75.4-Y")

	def test_loss_item_none_throws(self):
		with patch("frappe.db.get_value", return_value="M"), patch(
			"jewellery_erpnext.jewellery_erpnext.doctype.main_slip.main_slip.get_item_loss_item",
			return_value=None,
		):
			with self.assertRaises(ValidationError):
				ele._resolve_loss_item(_doc(), "M-G-18KT-75.4-Y")

	def test_loss_item_happy(self):
		with patch("frappe.db.get_value", return_value="M"), patch(
			"jewellery_erpnext.jewellery_erpnext.doctype.main_slip.main_slip.get_item_loss_item",
			return_value="ML-G-18KT-75.4-Y",
		):
			self.assertEqual(
				ele._resolve_loss_item(_doc(), "M-G-18KT-75.4-Y"), "ML-G-18KT-75.4-Y"
			)


class TestProcessLossStockEntryFinalRows(IntegrationTestCase):
	def test_produce_row_uses_correct_item_and_warehouse(self):
		from types import SimpleNamespace

		from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events import (
			loss_stock_entry,
		)

		# Internal Employee route
		eir_internal = _doc(subcontracting="No")
		row_internal = SimpleNamespace(
			item_code="ORIGINAL-ITEM",
			variant_of="VARIANT",
			idx=1,
			loss_type="Loss",
			batch_no="B1",
			manufacturing_work_order="MWO-1",
			proportionally_loss=5.0,
		)

		# Subcontractor route
		eir_sub = _doc(subcontracting="Yes", subcontractor="Sub-1")
		row_sub = SimpleNamespace(
			item_code="ORIGINAL-ITEM",
			variant_of="VARIANT",
			idx=1,
			loss_type="Loss",
			batch_no="B1",
			manufacturing_work_order="MWO-1",
			proportionally_loss=5.0,
		)

		with patch(
			"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.loss_stock_entry._resolve_scrap_warehouse",
			return_value="Scrap - GK",
		), patch(
			"jewellery_erpnext.jewellery_erpnext.doctype.main_slip.main_slip.get_item_loss_item",
			return_value="LOSS-ITEM-1",
		), patch("frappe.db.get_value", return_value="Some Value"), patch(
			"frappe.get_precision", return_value=3
		), patch(
			"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.loss_stock_entry.batch_owner_no_wastage",
			return_value=False,
		), patch(
			"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.loss_stock_entry._find_sre",
			return_value=(
				SimpleNamespace(
					warehouse="Source WH - GK", name="SRE-1", get=lambda x: None
				),
				[],
			),
		), patch(
			"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.loss_stock_entry._sre_remaining",
			return_value=10.0,
		), patch(
			"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.loss_stock_entry._resolve_batch_inventory",
			return_value=("Internal", None),
		):
			res_internal = loss_stock_entry._prepare_loss_row(
				eir_internal, row_internal, "employee_loss_details"
			)
			self.assertEqual(res_internal["loss_item"], "LOSS-ITEM-1")
			self.assertEqual(res_internal["t_warehouse"], "Scrap - GK")
			self.assertEqual(res_internal["s_warehouse"], "Source WH - GK")

			res_sub = loss_stock_entry._prepare_loss_row(
				eir_sub, row_sub, "employee_loss_details"
			)
			self.assertEqual(res_sub["loss_item"], "LOSS-ITEM-1")
			self.assertEqual(res_sub["t_warehouse"], "Scrap - GK")
			self.assertEqual(res_sub["s_warehouse"], "Source WH - GK")


class TestLossManufacturerFallback(IntegrationTestCase):
	"""``_resolve_manufacturer``: EIR -> row's MWO -> Department, then throw.

	``Employee IR.manufacturer`` is optional. Routing raw-material loss to the
	Scrap warehouse made the Variant Loss Table lookup (which is keyed by
	Manufacturer) reachable for receives that previously posted without ever
	reading the field, so a blank one must still resolve.
	"""

	@staticmethod
	def _get_value(mwo_manufacturer=None, department_manufacturer=None):
		"""Stub ``frappe.db.get_value`` for only the doctypes under test."""

		def side_effect(doctype, filters=None, fieldname="name", *args, **kwargs):
			if doctype == "Manufacturing Work Order":
				return mwo_manufacturer
			if doctype == "Department":
				return department_manufacturer
			if doctype == "Variant Loss Table":
				return "LOSS-VARIANT-TEMPLATE"
			if doctype == "Item":
				# ``ensure_loss_item_stockable`` reads the resolved loss item's flags
				# at the point of use. Answer with flags already correct so it is a
				# pass-through and never repairs.
				return {"is_stock_item": 1, "has_variants": 0, "disabled": 0}
			raise AssertionError(f"unexpected get_value on {doctype}")

		return side_effect

	@staticmethod
	def _row(**fields):
		defaults = {
			"item_code": "ORIGINAL-ITEM",
			"variant_of": "VARIANT",
			"idx": 1,
			"loss_type": "Loss",
			"manufacturing_work_order": "MWO-1",
		}
		defaults.update(fields)
		return SimpleNamespace(**defaults)

	def test_eir_manufacturer_wins(self):
		with patch(
			"frappe.db.get_value", side_effect=self._get_value("MWO-MFR")
		) as mock_get:
			self.assertEqual(
				loss_stock_entry._resolve_manufacturer(
					_doc(manufacturer="Shubh"), self._row(), "employee_loss_details"
				),
				"Shubh",
			)
		mock_get.assert_not_called()

	def test_falls_back_to_row_mwo(self):
		with patch(
			"frappe.db.get_value",
			side_effect=self._get_value(mwo_manufacturer="MWO-MFR"),
		):
			self.assertEqual(
				loss_stock_entry._resolve_manufacturer(
					_doc(manufacturer=None), self._row(), "employee_loss_details"
				),
				"MWO-MFR",
			)

	def test_falls_back_to_department_when_mwo_has_none(self):
		with patch(
			"frappe.db.get_value",
			side_effect=self._get_value(department_manufacturer="DEPT-MFR"),
		):
			self.assertEqual(
				loss_stock_entry._resolve_manufacturer(
					_doc(manufacturer=None), self._row(), "employee_loss_details"
				),
				"DEPT-MFR",
			)

	def test_falls_back_to_department_when_row_has_no_mwo(self):
		with patch(
			"frappe.db.get_value",
			side_effect=self._get_value(department_manufacturer="DEPT-MFR"),
		):
			self.assertEqual(
				loss_stock_entry._resolve_manufacturer(
					_doc(manufacturer=None),
					self._row(manufacturing_work_order=None),
					"employee_loss_details",
				),
				"DEPT-MFR",
			)

	def test_throws_when_nothing_resolves(self):
		with patch("frappe.db.get_value", side_effect=self._get_value()):
			with self.assertRaises(ValidationError):
				loss_stock_entry._resolve_manufacturer(
					_doc(manufacturer=None), self._row(), "employee_loss_details"
				)

	def test_loss_item_resolves_with_blank_eir_manufacturer(self):
		"""The F2 regression: a blank manufacturer must stay postable."""
		with patch(
			"frappe.db.get_value",
			side_effect=self._get_value(mwo_manufacturer="MWO-MFR"),
		), patch(
			"jewellery_erpnext.jewellery_erpnext.doctype.main_slip.main_slip.get_item_loss_item",
			return_value="LOSS-ITEM-1",
		) as mock_loss_item:
			self.assertEqual(
				loss_stock_entry._resolve_loss_item(
					_doc(manufacturer=None), self._row(), "employee_loss_details"
				),
				"LOSS-ITEM-1",
			)
		mock_loss_item.assert_called_once_with(
			"GK",
			"ORIGINAL-ITEM",
			"VARIANT",
			"Loss",
			loss_variant="LOSS-VARIANT-TEMPLATE",
		)

	def test_loss_item_uses_the_template_of_the_resolved_manufacturer(self):
		"""Two manufacturers map one variant + loss type to different loss variants: each must
		resolve its own, never whichever row an unscoped lookup meets first."""
		templates = {"MFR-A": "LOSS-TEMPLATE-A", "MFR-B": "LOSS-TEMPLATE-B"}

		def get_value(doctype, filters=None, fieldname="name", *args, **kwargs):
			if doctype == "Variant Loss Table":
				return templates[filters["parent"]]
			return TestLossManufacturerFallback._get_value()(
				doctype, filters, fieldname
			)

		for manufacturer, expected in templates.items():
			with self.subTest(manufacturer=manufacturer), patch(
				"frappe.db.get_value", side_effect=get_value
			), patch(
				"jewellery_erpnext.jewellery_erpnext.doctype.main_slip.main_slip.get_item_loss_item",
				return_value="LOSS-ITEM-1",
			) as mock_loss_item:
				loss_stock_entry._resolve_loss_item(
					_doc(manufacturer=manufacturer),
					self._row(),
					"employee_loss_details",
				)
			self.assertEqual(mock_loss_item.call_args.kwargs["loss_variant"], expected)

	def test_loss_item_throws_when_no_variant_loss_mapping(self):
		def no_mapping(doctype, filters=None, fieldname="name", *args, **kwargs):
			if doctype == "Variant Loss Table":
				return None
			if doctype == "Item":
				return {"is_stock_item": 1, "has_variants": 0, "disabled": 0}
			return "MWO-MFR" if doctype == "Manufacturing Work Order" else None

		with patch("frappe.db.get_value", side_effect=no_mapping):
			with self.assertRaises(ValidationError):
				loss_stock_entry._resolve_loss_item(
					_doc(manufacturer=None), self._row(), "employee_loss_details"
				)


class TestFifoBatches(IntegrationTestCase):
	def setUp(self):
		self._patches = [
			patch.object(ele, "_loss_precision", return_value=3),
			patch.object(ele, "flt", _det_flt),
		]
		for p in self._patches:
			p.start()

	def tearDown(self):
		for p in self._patches:
			p.stop()

	def test_non_batch_item(self):
		with patch("frappe.get_cached_value", return_value=0):
			out = ele._fifo_batches(_doc(), "PURE-G", "WH", 5.0)
		self.assertEqual(len(out), 1)
		self.assertIsNone(out[0].batch_no)
		self.assertEqual(out[0].qty, 5.0)

	def test_allocates(self):
		batches = [
			SimpleNamespace(batch_no="B1", qty=3.0),
			SimpleNamespace(batch_no="B2", qty=2.0),
		]
		with patch("frappe.get_cached_value", return_value=1), patch(
			"jewellery_erpnext.jewellery_erpnext.customization.stock.batch_valuation_ledger.capped_auto_batch_nos",
			return_value=batches,
		):
			out = ele._fifo_batches(_doc(), "M-G", "WH", 5.0)
		self.assertEqual([b.batch_no for b in out], ["B1", "B2"])

	def test_insufficient_throws(self):
		batches = [SimpleNamespace(batch_no="B1", qty=3.0)]
		with patch("frappe.get_cached_value", return_value=1), patch(
			"jewellery_erpnext.jewellery_erpnext.customization.stock.batch_valuation_ledger.capped_auto_batch_nos",
			return_value=batches,
		):
			with self.assertRaises(ValidationError):
				ele._fifo_batches(_doc(), "M-G", "WH", 5.0)


class TestBuilder(IntegrationTestCase):
	def setUp(self):
		self._patches = [
			patch.object(ele, "_loss_precision", return_value=3),
			patch.object(ele, "flt", _det_flt),
		]
		for p in self._patches:
			p.start()

	def tearDown(self):
		for p in self._patches:
			p.stop()

	def _build(self, doc, existing=False, fifo=None):
		captured = {}

		def _get_doc(payload):
			se = _FakeSE(payload)
			captured["se"] = se
			return se

		default_fifo = fifo or [SimpleNamespace(batch_no="B-001", qty=5.0)]

		with patch("frappe.db.exists", return_value=existing), patch(
			"frappe.new_doc", return_value=SimpleNamespace()
		), patch("frappe.get_doc", side_effect=_get_doc), patch.object(
			ele, "_resolve_loss_item", return_value="ML-G-18KT-75.4-Y"
		), patch.object(ele, "_fifo_batches", return_value=default_fifo), patch(
			"jewellery_erpnext.jewellery_erpnext.lock_order.lock_bins"
		), patch(
			"jewellery_erpnext.jewellery_erpnext.lock_order.preallocate_series_for_docs"
		), patch(
			"jewellery_erpnext.jewellery_erpnext.lock_order.stock_lock_key",
			side_effect=lambda i, w, b=None: (i, w, b or ""),
		):
			ele.make_employee_loss_stock_entry(doc)
		return captured.get("se")

	def test_idempotency_guard_skips(self):
		doc = _doc(stock_entry="SE-OLD")
		se = self._build(doc, existing=True)
		self.assertIsNone(se)
		doc.db_set.assert_not_called()

	def test_se_header_and_rows(self):
		doc = _doc()
		se = self._build(doc)
		self.assertEqual(se.payload["stock_entry_type"], "Process Loss")
		self.assertEqual(se.payload["purpose"], "Repack")
		self.assertEqual(se.payload["auto_created"], 1)
		self.assertEqual(se.payload["manufacturer"], "Shubh")
		self.assertEqual(se.payload["company"], "GK")
		self.assertNotIn("_customer", se.payload)
		# 1 consume + 1 produce
		self.assertEqual(len(se.items), 2)
		consume, produce = se.items[0], se.items[1]
		self.assertEqual(consume["item_code"], "M-G-18KT-75.4-Y")
		self.assertEqual(consume["s_warehouse"], "EMP-0001 RM - GK")
		self.assertEqual(consume["batch_no"], "B-001")
		self.assertEqual(consume["use_serial_batch_fields"], 1)
		self.assertNotIn("t_warehouse", consume)
		self.assertEqual(produce["item_code"], "ML-G-18KT-75.4-Y")
		self.assertEqual(produce["qty"], 5.0)
		self.assertEqual(produce["t_warehouse"], "Casting Scrap - GK")
		self.assertEqual(produce["is_finished_item"], 1)
		self.assertEqual(produce["set_basic_rate_manually"], 1)
		self.assertEqual(produce["inventory_type"], "Regular Stock")
		self.assertNotIn("batch_no", produce)
		# basic_rate is deliberately NOT set by the builder: CustomStockEntry.set_basic_rate
		# assigns it from the consumed rows once ERPNext has resolved their outgoing rates
		# (customization/utils/loss_valuation) -- see test_process_loss_valuation.py.
		self.assertNotIn("basic_rate", produce)
		self.assertTrue(se.saved and se.submitted)
		doc.db_set.assert_called_once_with("stock_entry", "SE-LOSS-0001")

	def test_multiple_items_produce_per_row(self):
		doc = _doc(
			items=[
				_se_row("M-G-18KT-75.4-Y", 5.0),
				_se_row("F-G-18KT-75.4-Y", 2.0, idx=2),
			]
		)
		se = self._build(doc)
		# 2 consume + 2 produce
		self.assertEqual(len(se.items), 4)
		produce_rows = [r for r in se.items if r.get("t_warehouse")]
		self.assertEqual(len(produce_rows), 2)

	def test_batch_specified_on_row_used_directly(self):
		doc = _doc(items=[_se_row("M-G-18KT-75.4-Y", 4.0, batch_no="B-USER")])
		captured = {}

		def _get_doc(payload):
			se = _FakeSE(payload)
			captured["se"] = se
			return se

		with patch("frappe.db.exists", return_value=False), patch(
			"frappe.new_doc", return_value=SimpleNamespace()
		), patch("frappe.get_doc", side_effect=_get_doc), patch.object(
			ele, "_resolve_loss_item", return_value="ML-G-18KT-75.4-Y"
		), patch.object(
			ele, "_fifo_batches", side_effect=AssertionError("FIFO must not run")
		), patch("jewellery_erpnext.jewellery_erpnext.lock_order.lock_bins"), patch(
			"jewellery_erpnext.jewellery_erpnext.lock_order.preallocate_series_for_docs"
		), patch(
			"jewellery_erpnext.jewellery_erpnext.lock_order.stock_lock_key",
			side_effect=lambda i, w, b=None: (i, w, b or ""),
		):
			ele.make_employee_loss_stock_entry(doc)
		se = captured["se"]
		consume = se.items[0]
		self.assertEqual(consume["batch_no"], "B-USER")
		self.assertEqual(consume["qty"], 4.0)


class TestCancel(IntegrationTestCase):
	def test_noop_when_no_se(self):
		doc = _doc(stock_entry=None)
		with patch("frappe.get_doc") as m:
			ele.cancel_employee_loss_stock_entries(doc)
			m.assert_not_called()

	def test_cancels_linked_se(self):
		doc = _doc(stock_entry="SE-LOSS-0001")
		cancelled = []
		fake = SimpleNamespace(cancel=lambda: cancelled.append(True))
		with patch(
			"frappe.db.get_value",
			return_value=SimpleNamespace(name="SE-LOSS-0001", docstatus=1),
		), patch("frappe.get_doc", return_value=fake):
			ele.cancel_employee_loss_stock_entries(doc)
		self.assertEqual(len(cancelled), 1)

	def test_skips_already_cancelled_se(self):
		doc = _doc(stock_entry="SE-LOSS-0001")
		called = []
		with patch(
			"frappe.db.get_value",
			return_value=SimpleNamespace(name="SE-LOSS-0001", docstatus=2),
		), patch("frappe.get_doc", side_effect=lambda *a, **k: called.append(1)):
			ele.cancel_employee_loss_stock_entries(doc)
		self.assertEqual(called, [])


def _inv_row(**fields):
	defaults = {
		"idx": 1,
		"item_code": "M-G-18KT-75.4-Y",
		"batch_no": "Kanish Ext-2F05-M-G-18KT-75.4-Y-01-A",
		"inventory_type": None,
		"customer": None,
	}
	defaults.update(fields)
	return SimpleNamespace(**defaults)


class TestLossBatchInventoryResolution(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def _resolve(self, row, batch_value):
		# The rules moved to customization/utils/row_ownership (shared with the
		# tree and warehouse loss builders); loss_stock_entry._resolve_batch_inventory
		# now delegates there, so `frappe` must be patched where the lookup happens.
		with patch(
			"jewellery_erpnext.jewellery_erpnext.customization.utils."
			"row_ownership.frappe"
		) as mock_frappe:
			mock_frappe.db.get_value.return_value = batch_value
			return loss_stock_entry._resolve_batch_inventory(row)

	def test_customer_goods_batch_flows_through(self):
		# The reported bug: source batch is Customer Goods -> row must be too.
		inv, cust = self._resolve(
			_inv_row(),
			{
				"custom_inventory_type": "Customer Goods",
				"custom_customer": "Kanish Ext",
			},
		)
		self.assertEqual(inv, "Customer Goods")
		self.assertEqual(cust, "Kanish Ext")

	def test_regular_stock_batch_yields_no_customer(self):
		# Batch has no custom_inventory_type -> Regular Stock and no stray customer.
		inv, cust = self._resolve(
			_inv_row(), {"custom_inventory_type": None, "custom_customer": None}
		)
		self.assertEqual(inv, "Regular Stock")
		self.assertIsNone(cust)

	def test_batch_wins_over_row_value(self):
		# The batch is the physical truth; a stale value on the loss row must not win.
		inv, cust = self._resolve(
			_inv_row(inventory_type="Regular Stock", customer="Someone Else"),
			{
				"custom_inventory_type": "Customer Goods",
				"custom_customer": "Kanish Ext",
			},
		)
		self.assertEqual(inv, "Customer Goods")
		self.assertEqual(cust, "Kanish Ext")

	def test_regular_stock_drops_stray_batch_customer(self):
		# Defensive coherence: a Regular Stock row never carries a customer, even
		# if the batch record somehow has one.
		inv, cust = self._resolve(
			_inv_row(),
			{"custom_inventory_type": "Regular Stock", "custom_customer": "X"},
		)
		self.assertEqual(inv, "Regular Stock")
		self.assertIsNone(cust)

	def test_row_value_used_when_batch_missing_the_field(self):
		# Batch exists but custom_inventory_type unset -> fall back to the row's
		# own value (e.g. a manually_book_loss_details row the user tagged).
		inv, cust = self._resolve(
			_inv_row(inventory_type="Customer Stock", customer="Kanish Ext"),
			{"custom_inventory_type": None, "custom_customer": None},
		)
		self.assertEqual(inv, "Customer Stock")
		self.assertEqual(cust, "Kanish Ext")

	def test_customer_type_without_customer_downgrades_to_regular(self):
		# Malformed batch: Customer Goods but no customer anywhere. Emitting a
		# customer type with no customer would defeat the scrap-batch guard
		# exemption and hard-fail the submit, so it downgrades to Regular Stock.
		inv, cust = self._resolve(
			_inv_row(),
			{"custom_inventory_type": "Customer Goods", "custom_customer": None},
		)
		self.assertEqual(inv, "Regular Stock")
		self.assertIsNone(cust)

	def test_no_batch_no_defaults_to_regular(self):
		inv, cust = self._resolve(_inv_row(batch_no=None), None)
		self.assertEqual(inv, "Regular Stock")
		self.assertIsNone(cust)


class TestProcessLossCustomerGoodsExemption(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def _is_exempt(self, batch, se_type):
		with patch(
			"jewellery_erpnext.jewellery_erpnext.customization.batch."
			"doc_events.utils.frappe"
		) as mock_frappe:
			mock_frappe.db.get_value.return_value = se_type
			return batch_utils.is_process_loss_repack(batch)

	def _batch(self, **fields):
		defaults = {
			"reference_doctype": "Stock Entry",
			"reference_name": "MAT-STE-48001",
			"custom_customer": "Kanish Ext",
			"item": "ML-G-18KT-75.4-Y",
		}
		defaults.update(fields)
		return SimpleNamespace(**defaults)

	def test_process_loss_with_customer_is_exempt(self):
		self.assertTrue(self._is_exempt(self._batch(), "Process Loss"))

	def test_non_stock_entry_not_exempt(self):
		# Returns before any get_value; se_type is irrelevant.
		self.assertFalse(
			self._is_exempt(
				self._batch(reference_doctype="Purchase Receipt"), "Process Loss"
			)
		)

	def test_no_customer_not_exempt(self):
		self.assertFalse(
			self._is_exempt(self._batch(custom_customer=None), "Process Loss")
		)

	def test_other_stock_entry_type_not_exempt(self):
		# A non-loss SE must still be blocked when the item disallows customer goods.
		self.assertFalse(self._is_exempt(self._batch(), "Repack"))


_RESOLVE = (
	"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events."
	"main_slip_inject._resolve_source_warehouse_raw_material"
)
_RECALC = (
	"jewellery_erpnext.jewellery_erpnext.doc_events.warehouse_tracking."
	"recalculate_msl_tracking"
)
_QUEUE = (
	"jewellery_erpnext.jewellery_erpnext.doc_events.warehouse_tracking."
	"queue_msl_tracking_refresh"
)


class TestEmployeeIRMSLTracking(IntegrationTestCase):
	"""The Issue/Receive submit and cancel paths all end in ``_refresh_msl_tracking``,
	which now only schedules the refresh for after the commit (C-04)."""

	def setUp(self):
		# Keep whatever is pending outside this test; each test starts with no callbacks.
		pending = list(frappe.db.after_commit._functions)
		frappe.db.after_commit.reset()

		def _restore():
			frappe.db.after_commit.reset()
			for fn in pending:
				frappe.db.after_commit.add(fn)

		self.addCleanup(_restore)

	def _make_eir(self):
		# Bare instance is enough: _refresh_msl_tracking only passes ``self`` to
		# the (patched) resolver and never touches other attributes.
		return EmployeeIR.__new__(EmployeeIR)

	def test_schedules_refresh_after_commit(self):
		"""The resolved MSL warehouse is handed to the after-commit scheduler; the
		recompute itself never runs inside the submit transaction."""
		with patch(
			_RESOLVE, return_value="Assembly MSL WH - 6 - GEPL"
		) as resolve, patch(_RECALC) as recalc, patch(_QUEUE) as queue:
			self._make_eir()._refresh_msl_tracking()

		resolve.assert_called_once()
		queue.assert_called_once_with("Assembly MSL WH - 6 - GEPL")
		recalc.assert_not_called()

	def test_registers_a_callback_and_does_no_io(self):
		"""Unpatched scheduler: one after-commit callback, and no enqueue, no cache
		write and no recompute until the commit runs it."""
		with patch(_RESOLVE, return_value="MSL-WH"), patch(_RECALC) as recalc, patch(
			"frappe.enqueue"
		) as enqueue, patch.object(frappe.cache, "set_value") as set_value:
			self._make_eir()._refresh_msl_tracking()

			self.assertEqual(len(frappe.db.after_commit._functions), 1)
			enqueue.assert_not_called()
			set_value.assert_not_called()

			frappe.db.after_commit.run()  # what frappe.db.commit() does after COMMIT

		recalc.assert_not_called()
		enqueue.assert_called_once()
		self.assertEqual(enqueue.call_args.kwargs["job_id"], "msl::MSL-WH")
		self.assertTrue(enqueue.call_args.kwargs["deduplicate"])

	def test_no_warehouse_is_a_no_op(self):
		"""No employee/subcontractor Raw Material warehouse -> nothing to refresh
		(e.g. a subcontractor with no MSL warehouse); no callback is registered."""
		with patch(_RESOLVE, return_value=None), patch(_RECALC) as recalc:
			self._make_eir()._refresh_msl_tracking()

		recalc.assert_not_called()
		self.assertEqual(len(frappe.db.after_commit._functions), 0)

	def test_resolver_lock_and_connection_errors_propagate(self):
		"""1205 / 1213 / a lost connection mean the submit transaction is already lost:
		they must reach the Submission Queue (Failed), never be logged and swallowed
		(E-W708: a swallowed 1213 left the row Finished while the receive was undone)."""
		errors = (
			frappe.QueryTimeoutError("Lock wait timeout exceeded"),
			frappe.QueryDeadlockError("Deadlock found when trying to get lock"),
			frappe.db.OperationalError(2013, "Lost connection to server during query"),
			frappe.db.InterfaceError(0, ""),
		)
		for exc in errors:
			with self.subTest(error=type(exc).__name__):
				with patch(_RESOLVE, side_effect=exc), patch(
					"frappe.log_error"
				) as log_error, patch(_QUEUE) as queue:
					with self.assertRaises(type(exc)):
						self._make_eir()._refresh_msl_tracking()

				log_error.assert_not_called()
				queue.assert_not_called()

	def test_resolver_other_failure_is_logged_and_skipped(self):
		"""Any other refresh problem must never roll back the stock posting: it is
		logged, and nothing is scheduled."""
		with patch(_RESOLVE, side_effect=RuntimeError("boom")), patch(
			"frappe.log_error"
		) as log_error, patch(_QUEUE) as queue:
			# Must not raise.
			self._make_eir()._refresh_msl_tracking()

		log_error.assert_called_once()
		self.assertEqual(
			log_error.call_args.kwargs.get("title"),
			"Employee IR: MSL tracking refresh failed",
		)
		queue.assert_not_called()
		self.assertEqual(len(frappe.db.after_commit._functions), 0)

	def test_recompute_lock_error_cannot_reach_the_submit(self):
		"""The old in-transaction path: a 1213 from the Warehouse save. The submit no
		longer runs the recompute at all, so it can neither fail nor swallow it."""
		with patch(_RESOLVE, return_value="MSL-WH"), patch(
			_RECALC, side_effect=frappe.QueryDeadlockError("deadlock")
		) as recalc, patch("frappe.log_error") as log_error:
			self._make_eir()._refresh_msl_tracking()

		recalc.assert_not_called()
		log_error.assert_not_called()
		self.assertEqual(len(frappe.db.after_commit._functions), 1)

	def test_the_sibling_refreshes_reraise_a_deadlock_and_log_the_rest(self):
		from jewellery_erpnext.jewellery_erpnext.doc_events import warehouse_stock_entry

		for label, call, target in (
			(
				"Employee Loss Entry",
				lambda: ele._refresh_msl_tracking("MSL-WH"),
				_RECALC,
			),
			(
				"Warehouse Issue/Receive",
				lambda: warehouse_stock_entry._refresh_tracking("MSL-WH"),
				"jewellery_erpnext.jewellery_erpnext.doc_events.warehouse_stock_entry."
				"recalculate_msl_tracking",
			),
		):
			with self.subTest(label):
				with patch(
					target, side_effect=frappe.QueryDeadlockError("1213")
				), patch("frappe.log_error") as log_error:
					with self.assertRaises(frappe.QueryDeadlockError):
						call()
				log_error.assert_not_called()
				with patch(target, side_effect=RuntimeError("boom")), patch(
					"frappe.log_error"
				) as log_error:
					call()  # an ordinary failure still never fails the posting
				log_error.assert_called_once()


def _eir_msi(**overrides):
	base = dict(
		name="EIR-R-001",
		doctype="Employee IR",
		company="GE",
		department="Trishul - GE",
		employee="EMP-001",
		subcontractor=None,
		subcontracting="No",
		main_slip="MS-001",
		is_raw_material=1,
	)
	base.update(overrides)
	doc = SimpleNamespace(**base)
	# Every real Document carries `flags`; the injection caches the Main Slip batch
	# pool there so all work orders on one Employee IR share one depleting ledger.
	doc.flags = frappe._dict()
	return doc


def _row_msi(**overrides):
	base = dict(
		name="eiro-001",
		manufacturing_operation="MOP-1",
		manufacturing_work_order="MWO-1",
		gross_wt=10.0,
		received_gross_wt=12.0,
	)
	base.update(overrides)
	return SimpleNamespace(**base)


class TestMainSlipInjectGate(IntegrationTestCase):
	def test_skips_when_is_raw_material_false(self):
		eir = _eir_msi(is_raw_material=0)
		row = _row_msi()
		with patch.object(msi, "_existing_injection_se") as mock_exists:
			out = msi.inject_extra_metal_for_eir_receive(eir, row)
		self.assertEqual(out, [])
		mock_exists.assert_not_called()

	def test_skips_when_no_extra_qty(self):
		eir = _eir_msi()
		row = _row_msi(received_gross_wt=10.0, gross_wt=10.0)
		with patch.object(msi, "_existing_injection_se") as mock_exists:
			out = msi.inject_extra_metal_for_eir_receive(eir, row)
		self.assertEqual(out, [])
		mock_exists.assert_not_called()

	def test_skips_when_negative_delta(self):
		eir = _eir_msi()
		row = _row_msi(received_gross_wt=8.0, gross_wt=10.0)
		with patch.object(msi, "_existing_injection_se") as mock_exists:
			out = msi.inject_extra_metal_for_eir_receive(eir, row)
		self.assertEqual(out, [])
		mock_exists.assert_not_called()


class TestMainSlipInjectIdempotency(IntegrationTestCase):
	def test_existing_repack_se_short_circuits(self):
		eir = _eir_msi()
		row = _row_msi()
		with (
			patch.object(msi, "_resolve_department_warehouse", return_value="WH-Dept"),
			patch.object(
				msi, "_existing_injection_se", return_value=True
			) as mock_exists,
			patch.object(msi, "_resolve_inject_metal_items") as mock_resolve,
			patch.object(msi, "_inject_via_main_slip_batches") as mock_inject_ms,
		):
			out = msi.inject_extra_metal_for_eir_receive(eir, row)
		self.assertEqual(out, [])
		mock_exists.assert_called_once()
		mock_resolve.assert_not_called()
		mock_inject_ms.assert_not_called()


_MSI_PATH = "jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.main_slip_inject"


class TestMainSlipInjectMetalResolution(IntegrationTestCase):
	@patch(f"{_MSI_PATH}.get_item_from_attribute")
	@patch(f"{_MSI_PATH}.frappe.get_cached_value")
	def test_single_colour_emits_one_item(self, mock_get_value, mock_get_item):
		mock_get_value.return_value = {
			"metal_type": "Gold",
			"metal_touch": "18KT",
			"metal_purity": "75.4",
			"metal_colour": "Yellow",
			"multicolour": 0,
			"allowed_colours": "",
		}
		mock_get_item.return_value = "M-G-18KT-Y"
		items = msi._resolve_inject_metal_items("MWO-1", 2.0)
		self.assertEqual(len(items), 1)
		self.assertEqual(items[0]["item_code"], "M-G-18KT-Y")
		self.assertEqual(items[0]["qty"], 2.0)

	@patch(f"{_MSI_PATH}.get_item_from_attribute")
	@patch(f"{_MSI_PATH}.frappe.get_cached_value")
	def test_multicolour_even_splits(self, mock_get_value, mock_get_item):
		mock_get_value.return_value = {
			"metal_type": "Gold",
			"metal_touch": "18KT",
			"metal_purity": "75.4",
			"metal_colour": None,
			"multicolour": 1,
			"allowed_colours": "Yellow, White, Rose",
		}

		def _item_for(mt, mtc, mp, colour):
			return f"M-G-18KT-{colour[0]}"

		mock_get_item.side_effect = _item_for
		items = msi._resolve_inject_metal_items("MWO-1", 3.0)
		self.assertEqual(len(items), 3)
		self.assertEqual(
			[i["item_code"] for i in items], ["M-G-18KT-Y", "M-G-18KT-W", "M-G-18KT-R"]
		)
		for i in items:
			self.assertAlmostEqual(i["qty"], 1.0)

	@patch(f"{_MSI_PATH}.frappe.get_cached_value")
	def test_throws_when_mwo_missing_attributes(self, mock_get_value):
		mock_get_value.return_value = {
			"metal_type": "Gold",
			"metal_touch": None,
			"metal_purity": "75.4",
			"metal_colour": "Yellow",
			"multicolour": 0,
			"allowed_colours": "",
		}
		with self.assertRaises(frappe.ValidationError):
			msi._resolve_inject_metal_items("MWO-1", 2.0)

	@patch(f"{_MSI_PATH}.get_item_from_attribute", return_value=None)
	@patch(f"{_MSI_PATH}.frappe.get_cached_value")
	def test_throws_when_metal_item_not_resolvable(self, mock_get_value, mock_get_item):
		mock_get_value.return_value = {
			"metal_type": "Gold",
			"metal_touch": "18KT",
			"metal_purity": "75.4",
			"metal_colour": "Yellow",
			"multicolour": 0,
			"allowed_colours": "",
		}
		with self.assertRaises(frappe.ValidationError):
			msi._resolve_inject_metal_items("MWO-1", 2.0)


class TestMainSlipInjectWarehouseResolution(IntegrationTestCase):
	@patch(f"{_MSI_PATH}.frappe.get_cached_value")
	def test_employee_warehouse_for_non_subcontracting(self, mock_get_value):
		mock_get_value.return_value = "WH-Emp"
		out = msi._resolve_source_warehouse(
			_eir_msi(subcontracting="No", employee="EMP-7")
		)
		self.assertEqual(out, "WH-Emp")
		args = mock_get_value.call_args
		self.assertEqual(args[0][0], "Warehouse")
		self.assertEqual(args[0][1].get("employee"), "EMP-7")
		self.assertNotIn("subcontractor", args[0][1])

	@patch(f"{_MSI_PATH}.frappe.get_cached_value")
	def test_subcontractor_warehouse_for_subcontracting(self, mock_get_value):
		mock_get_value.return_value = "WH-Sub"
		out = msi._resolve_source_warehouse(
			_eir_msi(subcontracting="Yes", subcontractor="SUB-1", employee=None)
		)
		self.assertEqual(out, "WH-Sub")
		args = mock_get_value.call_args
		self.assertEqual(args[0][1].get("subcontractor"), "SUB-1")


class TestMainSlipInjectStockCheck(IntegrationTestCase):
	@patch(
		f"{_MSI_PATH}.frappe.db.get_all",
		return_value=[{"item_code": "M-G-18KT-Y", "actual_qty": 0.5}],
	)
	def test_insufficient_stock_throws(self, mock_get_all):
		transfer_segs = [{"item_code": "M-G-18KT-Y", "qty": 2.0}]
		with self.assertRaises(frappe.ValidationError):
			msi._validate_fallback_segments_against_source_bin(
				transfer_segs, [], "WH-Emp"
			)

	@patch(
		f"{_MSI_PATH}.frappe.db.get_all",
		return_value=[{"item_code": "M-G-18KT-Y", "actual_qty": 50.0}],
	)
	def test_sufficient_stock_passes_silently(self, mock_get_all):
		transfer_segs = [{"item_code": "M-G-18KT-Y", "qty": 2.0}]
		# No exception = pass.
		msi._validate_fallback_segments_against_source_bin(transfer_segs, [], "WH-Emp")


class TestFallbackInjectSegments(IntegrationTestCase):
	@patch(f"{_MSI_PATH}._resolve_source_warehouse_raw_material", return_value="WH-Emp")
	@patch(f"{_MSI_PATH}._get_bin_qty", return_value=100.0)
	@patch(f"{_MSI_PATH}.get_item_from_attribute", return_value="M-G-18KT-Y")
	@patch(f"{_MSI_PATH}.frappe.get_cached_value")
	def test_sufficient_alloy_stock_uses_transfer_mode(self, mock_get_value, *_):
		mock_get_value.return_value = {
			"metal_type": "Gold",
			"metal_touch": "18KT",
			"metal_purity": "75.4",
			"metal_colour": "Yellow",
			"multicolour": 0,
			"allowed_colours": "",
		}
		segs = msi._resolve_fallback_inject_segments(
			_eir_msi(main_slip=None), "MWO-1", 2.0, "WH-Dept"
		)
		self.assertEqual(len(segs), 1)
		self.assertEqual(segs[0]["mode"], "transfer")
		self.assertEqual(segs[0]["item_code"], "M-G-18KT-Y")
		self.assertEqual(segs[0]["qty"], 2.0)

	@patch(f"{_MSI_PATH}._resolve_source_warehouse_raw_material", return_value="WH-Emp")
	@patch(f"{_MSI_PATH}._get_bin_qty", return_value=0.0)
	@patch(f"{_MSI_PATH}.get_item_from_attribute", return_value="M-G-18KT-Y")
	@patch(f"{_MSI_PATH}._pure_metal_item_for_mwo", return_value="M-G-24KT")
	@patch(f"{_MSI_PATH}._get_item_metal_purity")
	@patch(f"{_MSI_PATH}.frappe.get_cached_value")
	def test_no_alloy_stock_uses_purity_mode(self, mock_get_value, mock_purity, *_):
		mock_get_value.return_value = {
			"metal_type": "Gold",
			"metal_touch": "18KT",
			"metal_purity": "75.4",
			"metal_colour": "Yellow",
			"multicolour": 0,
			"allowed_colours": "",
		}

		def _purity(item):
			return {"M-G-24KT": 99.9, "M-G-18KT-Y": 75.4}.get(item)

		mock_purity.side_effect = lambda ic: _purity(ic)

		segs = msi._resolve_fallback_inject_segments(
			_eir_msi(main_slip=None), "MWO-1", 2.0, "WH-Dept"
		)
		self.assertEqual(len(segs), 1)
		self.assertEqual(segs[0]["mode"], "purity")
		self.assertEqual(segs[0]["source_item"], "M-G-24KT")
		self.assertEqual(segs[0]["target_item"], "M-G-18KT-Y")
		self.assertEqual(segs[0]["produce_qty"], 2.0)
		self.assertAlmostEqual(
			segs[0]["consume_qty"], round(2.0 * 75.4 / 99.9, 3), places=3
		)

	@patch(f"{_MSI_PATH}._resolve_source_warehouse_raw_material", return_value="WH-Emp")
	def test_partial_alloy_emits_transfer_plus_purity(self, mock_src_wh):
		mwo_row = {
			"metal_type": "Gold",
			"metal_touch": "18KT",
			"metal_purity": "75.4",
			"metal_colour": "Yellow",
			"multicolour": 0,
			"allowed_colours": "",
		}

		def _bin_qty(item_code, wh):
			if item_code == "M-G-18KT-Y":
				return 1.0
			return 0.0

		with (
			patch(f"{_MSI_PATH}.frappe.get_cached_value", return_value=mwo_row),
			patch(f"{_MSI_PATH}.get_item_from_attribute", return_value="M-G-18KT-Y"),
			patch(f"{_MSI_PATH}._get_bin_qty", side_effect=_bin_qty),
			patch(f"{_MSI_PATH}._pure_metal_item_for_mwo", return_value="M-G-24KT"),
			patch(f"{_MSI_PATH}._get_item_metal_purity") as mock_purity,
		):

			def _purity(item):
				return {"M-G-24KT": 99.9, "M-G-18KT-Y": 75.4}.get(item)

			mock_purity.side_effect = lambda ic: _purity(ic)
			segs = msi._resolve_fallback_inject_segments(
				_eir_msi(main_slip=None), "MWO-1", 2.0, "WH-Dept"
			)

		self.assertEqual(len(segs), 2)
		self.assertEqual(segs[0]["mode"], "transfer")
		self.assertEqual(segs[0]["qty"], 1.0)
		self.assertEqual(segs[1]["mode"], "purity")
		self.assertEqual(segs[1]["produce_qty"], 1.0)


class TestBuildStockEntryFromFallbackSegments(IntegrationTestCase):
	@patch(f"{_MSI_PATH}.frappe.get_cached_value", return_value="PMO-1")
	@patch(f"{_MSI_PATH}.frappe.new_doc")
	def test_material_transfer_segments_stamped_to_mop(
		self, mock_new_doc, mock_get_value
	):
		se = MagicMock()
		se.items = []
		se.append.side_effect = lambda _, payload: se.items.append(payload)
		mock_new_doc.return_value = se

		eir = _eir_msi(subcontracting="No", employee="EMP-7", main_slip=None)
		row = _row_msi(manufacturing_operation="MOP-ABC")
		segments = [
			{
				"mode": "transfer",
				"item_code": "M-G-18KT-Y",
				"qty": 1.5,
				"s_warehouse": "WH-Emp",
				"t_warehouse": "WH-Dept",
			}
		]
		msi._build_material_transfer_from_segments(
			eir, row, segments, "WH-Emp", "WH-Dept"
		)

		self.assertEqual(se.stock_entry_type, "Material Transfer (WORK ORDER)")
		self.assertEqual(se.employee_ir, "EIR-R-001")
		self.assertEqual(len(se.items), 1)
		self.assertEqual(se.items[0]["s_warehouse"], "WH-Emp")
		self.assertEqual(se.items[0]["t_warehouse"], "WH-Dept")
		self.assertEqual(se.items[0]["manufacturing_operation"], "MOP-ABC")

	@patch(f"{_MSI_PATH}.frappe.get_cached_value", return_value="PMO-1")
	@patch(f"{_MSI_PATH}.frappe.new_doc")
	def test_repack_purity_segments_consume_produce_stamped_to_mop(
		self, mock_new_doc, mock_get_value
	):
		se = MagicMock()
		se.items = []
		se.append.side_effect = lambda _, payload: se.items.append(payload)
		mock_new_doc.return_value = se

		eir = _eir_msi(subcontracting="No", employee="EMP-7", main_slip=None)
		row = _row_msi(manufacturing_operation="MOP-ABC")
		segments = [
			{
				"mode": "purity",
				"source_item": "M-G-24KT",
				"target_item": "M-G-18KT-Y",
				"consume_qty": 1.5,
				"produce_qty": 1.0,
				"s_warehouse": "WH-Emp",
				"t_warehouse": "WH-Dept",
			}
		]
		msi._build_repack_from_purity_segments(eir, row, segments, "WH-Emp", "WH-Dept")

		self.assertEqual(se.stock_entry_type, "Repack")
		self.assertEqual(se.employee_ir, "EIR-R-001")
		self.assertEqual(len(se.items), 2)
		self.assertEqual(se.items[0]["s_warehouse"], "WH-Emp")
		self.assertIsNone(se.items[0].get("t_warehouse"))
		self.assertEqual(se.items[1]["t_warehouse"], "WH-Dept")
		self.assertEqual(se.items[1]["manufacturing_operation"], "MOP-ABC")
		self.assertEqual(se.items[1]["custom_manufacturing_work_order"], "MWO-1")


class TestMainSlipInjectCancel(IntegrationTestCase):
	@patch(f"{_MSI_PATH}.frappe.get_doc")
	@patch(f"{_MSI_PATH}.frappe.db.get_all", return_value=["SE-AUTO-1", "SE-AUTO-2"])
	def test_cancel_cancels_every_auto_se(self, mock_get_all, mock_get_doc):
		docs = [MagicMock(), MagicMock()]
		mock_get_doc.side_effect = docs
		out = msi.cancel_injections_for_eir("EIR-R-001")
		self.assertEqual(out, ["SE-AUTO-1", "SE-AUTO-2"])
		for d in docs:
			d.cancel.assert_called_once()
		# Filter now matches both Repack and Material Transfer (WORK ORDER).
		filters = mock_get_all.call_args[1]["filters"]
		self.assertIn("auto_created", filters)
		self.assertEqual(
			set(filters["stock_entry_type"][1]),
			{"Repack", "Material Transfer (WORK ORDER)"},
		)


# ---------------------------------------------------------------------------
# Main Slip batch-walking path
# ---------------------------------------------------------------------------


def _batch_row(**overrides):
	base = dict(
		name="MSSED-1",
		batch_no="BATCH-1",
		item_code="M-G-18KT-Y",
		qty=5.0,
		consume_qty=0.0,
		inventory_type="Regular Stock",
		customer=None,
		variant_of="M",
		creation="2026-04-19 09:00:00",
	)
	base.update(overrides)
	# The real iterator resolves ownership from the Batch and hands it down as
	# _owner_meta; tests that stub the iterator must carry it too, or the
	# Repack-vs-Material-Transfer branch falls back to the row.
	base.setdefault("_owner_meta", (base.get("inventory_type"), base.get("customer")))
	return base


class TestMainSlipBatchIterator(IntegrationTestCase):
	"""The walk ranks on the BATCH, never on the Main Slip row.

	``Main Slip SE Details.inventory_type`` is a write-once ``fetch_from`` snapshot
	of a Stock Entry Detail row (``fetch_if_empty: 1``), and ``batch_details`` rows
	carry no ``se_item`` at all, so it is frozen the moment it is written while the
	Batch keeps being re-resolved. These tests therefore give the row and the batch
	CONTRADICTORY values and assert the batch wins.
	"""

	@staticmethod
	def _ranks(**by_batch):
		"""Stub `batch_priority_map` output: {batch_no: _dict(inventory_type, customer)}."""
		return {
			b: frappe._dict(
				inventory_type=inv,
				customer=("CUST-1" if inv and inv.startswith("Customer") else None),
				creation="",
				no_wastage=False,
			)
			for b, inv in by_batch.items()
		}

	@patch(f"{_MSI_PATH}.frappe.db.get_all")
	def test_priority_order_customer_then_regular_then_pure(self, mock_get_all):
		"""Consumption draws the customer's own metal down before the company's.

		Creation dates are deliberately the reverse of the expected order, so only
		the ownership rank can produce this result.
		"""
		mock_get_all.return_value = [
			_batch_row(
				name="B-PURE",
				batch_no="BATCH-PURE",
				creation="2026-04-01 00:00:00",
			),
			_batch_row(
				name="B-REG",
				batch_no="BATCH-REG",
				creation="2026-04-02 00:00:00",
			),
			_batch_row(
				name="B-CUST",
				batch_no="BATCH-CUST",
				creation="2026-04-03 00:00:00",
			),
		]
		ranks = self._ranks(
			**{
				"BATCH-PURE": "Pure Metal",
				"BATCH-REG": "Regular Stock",
				"BATCH-CUST": "Customer Goods",
			}
		)
		with patch.object(msi, "batch_priority_map", return_value=ranks):
			ordered = [r["name"] for r in msi._iter_main_slip_batches("MS-001")]
		self.assertEqual(ordered, ["B-CUST", "B-REG", "B-PURE"])

	@patch(f"{_MSI_PATH}.frappe.db.get_all")
	def test_batch_overrides_a_stale_row_value(self, mock_get_all):
		"""The row says Regular Stock; the Batch says Customer Goods. Batch wins.

		This is the real drift: `customer_subcontracting.batch_rename` hard-sets a
		batch to Customer Goods long after the Main Slip row was frozen. Ranking on
		the row would consume the customer's metal LAST while `_stamp_row_ownership`
		still bills it to them.
		"""
		mock_get_all.return_value = [
			_batch_row(
				name="B-STALE",
				batch_no="BATCH-CUST",
				inventory_type="Regular Stock",
				creation="2026-04-01 00:00:00",
			),
			_batch_row(
				name="B-REG",
				batch_no="BATCH-REG",
				inventory_type="Regular Stock",
				creation="2026-04-02 00:00:00",
			),
		]
		ranks = self._ranks(
			**{"BATCH-CUST": "Customer Goods", "BATCH-REG": "Regular Stock"}
		)
		with patch.object(msi, "batch_priority_map", return_value=ranks):
			rows = list(msi._iter_main_slip_batches("MS-001"))
		self.assertEqual([r["name"] for r in rows], ["B-STALE", "B-REG"])
		self.assertEqual(rows[0]["_owner_meta"], ("Customer Goods", "CUST-1"))

	@patch(f"{_MSI_PATH}.frappe.db.get_all")
	def test_customer_goods_without_a_customer_ranks_as_regular(self, mock_get_all):
		"""Rank is taken AFTER normalize_ownership, so it cannot contradict the stamp.

		A Customer Goods batch with no customer normalizes to Regular Stock when the
		SE row is stamped. Ranking it 0 would consume it first while booking it as
		company metal -- the same contradiction, mirrored.
		"""
		mock_get_all.return_value = [
			_batch_row(name="B-ORPHAN", batch_no="BATCH-ORPHAN"),
			_batch_row(name="B-CUST", batch_no="BATCH-CUST"),
		]
		ranks = {
			"BATCH-ORPHAN": frappe._dict(
				inventory_type="Customer Goods",
				customer=None,
				creation="",
				no_wastage=False,
			),
			"BATCH-CUST": frappe._dict(
				inventory_type="Customer Goods",
				customer="CUST-1",
				creation="",
				no_wastage=False,
			),
		}
		with patch.object(msi, "batch_priority_map", return_value=ranks):
			rows = list(msi._iter_main_slip_batches("MS-001"))
		self.assertEqual([r["name"] for r in rows], ["B-CUST", "B-ORPHAN"])
		self.assertEqual(rows[1]["_owner_meta"], ("Regular Stock", None))

	@patch(f"{_MSI_PATH}.frappe.db.get_all")
	def test_unresolvable_batch_falls_back_to_the_row(self, mock_get_all):
		"""`batch_no` is not `reqd` and both Main Slip tables are `allow_on_submit`.

		With nothing to resolve, the row's own claim stands -- normalized, so a
		customer type still needs a customer to survive.
		"""
		mock_get_all.return_value = [
			_batch_row(
				name="B-NOBATCH",
				batch_no=None,
				inventory_type="Customer Goods",
				customer="CUST-1",
			),
		]
		with patch.object(msi, "batch_priority_map", return_value={}):
			rows = list(msi._iter_main_slip_batches("MS-001"))
		self.assertEqual(rows[0]["_owner_meta"], ("Customer Goods", "CUST-1"))

	@patch(f"{_MSI_PATH}.frappe.db.get_all")
	def test_unresolvable_batch_with_no_customer_downgrades(self, mock_get_all):
		mock_get_all.return_value = [
			_batch_row(
				name="B-NOBATCH", batch_no=None, inventory_type="Customer Goods"
			),
		]
		with patch.object(msi, "batch_priority_map", return_value={}):
			rows = list(msi._iter_main_slip_batches("MS-001"))
		self.assertEqual(rows[0]["_owner_meta"], ("Regular Stock", None))

	@patch(f"{_MSI_PATH}.frappe.db.get_all")
	def test_customer_stock_ranks_with_customer_goods(self, mock_get_all):
		"""``Customer Stock`` used to fall to the old dict's ``99`` default.

		The retired module-local INVENTORY_TYPE_PRIORITY had no key for it, so it
		sorted behind even Pure Metal. CONSUME_PRIORITY ranks it with Customer Goods.
		"""
		mock_get_all.return_value = [
			_batch_row(
				name="B-PURE", batch_no="BATCH-PURE", creation="2026-04-01 00:00:00"
			),
			_batch_row(
				name="B-CSTOCK", batch_no="BATCH-CSTOCK", creation="2026-04-02 00:00:00"
			),
			_batch_row(
				name="B-REG", batch_no="BATCH-REG", creation="2026-04-03 00:00:00"
			),
		]
		ranks = self._ranks(
			**{
				"BATCH-PURE": "Pure Metal",
				"BATCH-CSTOCK": "Customer Stock",
				"BATCH-REG": "Regular Stock",
			}
		)
		with patch.object(msi, "batch_priority_map", return_value=ranks):
			ordered = [r["name"] for r in msi._iter_main_slip_batches("MS-001")]
		self.assertEqual(ordered, ["B-CSTOCK", "B-REG", "B-PURE"])

	@patch(f"{_MSI_PATH}.frappe.db.get_all")
	def test_skips_rows_with_no_available_qty(self, mock_get_all):
		mock_get_all.return_value = [
			_batch_row(name="B-FULL", qty=2.0, consume_qty=2.0),
			_batch_row(name="B-OK", qty=3.0, consume_qty=0.5),
		]
		ordered = [r["name"] for r in msi._iter_main_slip_batches("MS-001")]
		self.assertEqual(ordered, ["B-OK"])


class TestMainSlipInjectViaBatches(IntegrationTestCase):
	def _setup_common_mocks(self, stack, target_item="M-G-18KT-Y"):
		"""Patch the helpers used by _inject_via_main_slip_batches and return
		a submit-recorder that logs each SE that was saved+submitted."""
		submitted = []

		def _recorder(se):
			se.flags = getattr(se, "flags", MagicMock())
			se.save = MagicMock()
			se.submit = MagicMock()
			se.name = f"SE-AUTO-{len(submitted) + 1}"
			submitted.append(se)
			return se

		# inject_extra_metal_for_eir_receive resolves target items and dept wh
		stack.append(
			patch(
				f"{_MSI_PATH}._resolve_inject_metal_items",
				return_value=[{"item_code": target_item, "qty": 2.0}],
			)
		)
		stack.append(
			patch(f"{_MSI_PATH}._resolve_department_warehouse", return_value="WH-Dept")
		)
		stack.append(
			patch(
				f"{_MSI_PATH}._resolve_source_warehouse_raw_material",
				return_value="WH-Src",
			)
		)
		stack.append(patch(f"{_MSI_PATH}._existing_injection_se", return_value=False))
		return submitted

	@patch(f"{_MSI_PATH}.frappe.new_doc")
	@patch(f"{_MSI_PATH}._iter_main_slip_batches")
	def test_regular_stock_emits_material_transfer(self, mock_iter, mock_new_doc):
		mock_iter.return_value = iter(
			[
				_batch_row(
					item_code="M-G-18KT-Y",
					inventory_type="Regular Stock",
					qty=3.0,
					consume_qty=0.0,
				)
				| {"available_qty": 3.0},
			]
		)
		se = MagicMock()
		se.items = []
		se.append.side_effect = lambda _, payload: se.items.append(payload)
		mock_new_doc.return_value = se

		with (
			patch(
				f"{_MSI_PATH}._resolve_inject_metal_items",
				return_value=[{"item_code": "M-G-18KT-Y", "qty": 2.0}],
			),
			patch(f"{_MSI_PATH}._resolve_department_warehouse", return_value="WH-Dept"),
			patch(
				f"{_MSI_PATH}._resolve_source_warehouse_raw_material",
				return_value="WH-Src",
			),
			patch(f"{_MSI_PATH}._existing_injection_se", return_value=False),
			patch(f"{_MSI_PATH}._apply_fifo_batches_to_stock_entry"),
			patch(f"{_MSI_PATH}.frappe.get_cached_value", return_value="PMO-1"),
		):
			out = msi.inject_extra_metal_for_eir_receive(
				_eir_msi(main_slip="MS-1"), _row_msi()
			)

		self.assertEqual(len(out), 1)
		self.assertEqual(se.stock_entry_type, "Material Transfer (WORK ORDER)")
		# One SE with one item row, stamped to MOP.
		self.assertEqual(len(se.items), 1)
		self.assertEqual(se.items[0]["qty"], 2.0)
		self.assertEqual(se.items[0]["t_warehouse"], "WH-Dept")
		self.assertEqual(
			se.items[0]["manufacturing_operation"], _row_msi().manufacturing_operation
		)

	@patch(f"{_MSI_PATH}.frappe.new_doc")
	@patch(f"{_MSI_PATH}._iter_main_slip_batches")
	def test_subcontracting_pure_metal_emits_repack_with_purity_conversion(
		self, mock_iter, mock_new_doc
	):
		# Source 24KT pure, target 18KT (75%) alloy.
		mock_iter.return_value = iter(
			[
				_batch_row(
					item_code="M-G-24KT",
					inventory_type="Pure Metal",
					qty=5.0,
					consume_qty=0.0,
				)
				| {"available_qty": 5.0},
			]
		)
		se = MagicMock()
		se.items = []
		se.append.side_effect = lambda _, payload: se.items.append(payload)
		mock_new_doc.return_value = se

		def _fake_cached_value(doctype, filters_or_name, fieldname=None, **_kw):
			if doctype == "Item Variant Attribute":
				if filters_or_name.get("parent") == "M-G-24KT":
					return "99.9"
				if filters_or_name.get("parent") == "M-G-18KT-Y":
					return "75.4"
			if doctype == "Manufacturing Work Order":
				return "PMO-1"
			return None

		with (
			patch(
				f"{_MSI_PATH}._resolve_inject_metal_items",
				return_value=[{"item_code": "M-G-18KT-Y", "qty": 2.0}],
			),
			patch(f"{_MSI_PATH}._resolve_department_warehouse", return_value="WH-Dept"),
			patch(
				f"{_MSI_PATH}._resolve_source_warehouse_raw_material",
				return_value="WH-Sub",
			),
			patch(f"{_MSI_PATH}._existing_injection_se", return_value=False),
			patch(f"{_MSI_PATH}._apply_fifo_batches_to_stock_entry"),
			patch(
				f"{_MSI_PATH}.frappe.get_cached_value", side_effect=_fake_cached_value
			),
		):
			out = msi.inject_extra_metal_for_eir_receive(
				_eir_msi(
					main_slip="MS-1",
					subcontracting="Yes",
					subcontractor="SUB-1",
					employee=None,
				),
				_row_msi(),
			)

		self.assertEqual(len(out), 1)
		self.assertEqual(se.stock_entry_type, "Repack")
		self.assertEqual(len(se.items), 2)
		consume = se.items[0]
		produce = se.items[1]
		self.assertEqual(consume["item_code"], "M-G-24KT")
		self.assertEqual(consume["s_warehouse"], "WH-Sub")
		self.assertEqual(produce["item_code"], "M-G-18KT-Y")
		self.assertEqual(produce["t_warehouse"], "WH-Dept")
		self.assertEqual(
			produce["manufacturing_operation"], _row_msi().manufacturing_operation
		)
		# produce_qty = consume_qty * 75.4 / 99.9 -> we requested 2.0 produced
		# so consume should be 2.0 * 75.4 / 99.9
		self.assertAlmostEqual(produce["qty"], 2.0, places=3)
		self.assertAlmostEqual(consume["qty"], round(2.0 * 75.4 / 99.9, 3), places=3)

	@patch(f"{_MSI_PATH}.frappe.new_doc")
	@patch(f"{_MSI_PATH}._iter_main_slip_batches")
	def test_insufficient_batches_throws(self, mock_iter, mock_new_doc):
		# Only 1g available but we need 2g.
		mock_iter.return_value = iter(
			[
				_batch_row(
					item_code="M-G-18KT-Y",
					inventory_type="Regular Stock",
					qty=1.0,
					consume_qty=0.0,
				)
				| {"available_qty": 1.0},
			]
		)
		se = MagicMock()
		se.items = []
		se.append.side_effect = lambda _, payload: se.items.append(payload)
		mock_new_doc.return_value = se

		with (
			patch(
				f"{_MSI_PATH}._resolve_inject_metal_items",
				return_value=[{"item_code": "M-G-18KT-Y", "qty": 2.0}],
			),
			patch(f"{_MSI_PATH}._resolve_department_warehouse", return_value="WH-Dept"),
			patch(
				f"{_MSI_PATH}._resolve_source_warehouse_raw_material",
				return_value="WH-Src",
			),
			patch(f"{_MSI_PATH}._existing_injection_se", return_value=False),
			patch(f"{_MSI_PATH}._apply_fifo_batches_to_stock_entry"),
			patch(f"{_MSI_PATH}.frappe.get_cached_value", return_value="PMO-1"),
		):
			with self.assertRaises(frappe.ValidationError):
				msi.inject_extra_metal_for_eir_receive(
					_eir_msi(main_slip="MS-1"), _row_msi()
				)

	@patch(f"{_MSI_PATH}.frappe.new_doc")
	@patch(f"{_MSI_PATH}._iter_main_slip_batches")
	def test_batch_item_mismatch_skips_non_pure_batches(self, mock_iter, mock_new_doc):
		# Wrong alloy in Main Slip and nothing matching -> throws short.
		mock_iter.return_value = iter(
			[
				_batch_row(
					item_code="M-G-22KT-Y",
					inventory_type="Regular Stock",
					qty=5.0,
					consume_qty=0.0,
				)
				| {"available_qty": 5.0},
			]
		)
		se = MagicMock()
		mock_new_doc.return_value = se
		with (
			patch(
				f"{_MSI_PATH}._resolve_inject_metal_items",
				return_value=[{"item_code": "M-G-18KT-Y", "qty": 2.0}],
			),
			patch(f"{_MSI_PATH}._resolve_department_warehouse", return_value="WH-Dept"),
			patch(
				f"{_MSI_PATH}._resolve_source_warehouse_raw_material",
				return_value="WH-Src",
			),
			patch(f"{_MSI_PATH}._existing_injection_se", return_value=False),
			patch(f"{_MSI_PATH}._apply_fifo_batches_to_stock_entry"),
			patch(f"{_MSI_PATH}.frappe.get_cached_value", return_value="PMO-1"),
		):
			with self.assertRaises(frappe.ValidationError):
				msi.inject_extra_metal_for_eir_receive(
					_eir_msi(main_slip="MS-1"), _row_msi()
				)

	@patch(f"{_MSI_PATH}.frappe.new_doc")
	@patch(f"{_MSI_PATH}._iter_main_slip_batches")
	def test_non_subcontracting_pure_metal_falls_to_material_transfer(
		self, mock_iter, mock_new_doc
	):
		# Non-subcontracting: Pure Metal is treated as a direct Material Transfer
		# (no purity conversion). Pure Metal item MUST match target item; if it
		# does not, the batch is skipped and the helper throws short.
		mock_iter.return_value = iter(
			[
				_batch_row(
					item_code="M-G-18KT-Y",
					inventory_type="Pure Metal",
					qty=3.0,
					consume_qty=0.0,
				)
				| {"available_qty": 3.0},
			]
		)
		se = MagicMock()
		se.items = []
		se.append.side_effect = lambda _, payload: se.items.append(payload)
		mock_new_doc.return_value = se

		with (
			patch(
				f"{_MSI_PATH}._resolve_inject_metal_items",
				return_value=[{"item_code": "M-G-18KT-Y", "qty": 2.0}],
			),
			patch(f"{_MSI_PATH}._resolve_department_warehouse", return_value="WH-Dept"),
			patch(
				f"{_MSI_PATH}._resolve_source_warehouse_raw_material",
				return_value="WH-Emp",
			),
			patch(f"{_MSI_PATH}._existing_injection_se", return_value=False),
			patch(f"{_MSI_PATH}._apply_fifo_batches_to_stock_entry"),
			patch(f"{_MSI_PATH}.frappe.get_cached_value", return_value="PMO-1"),
		):
			out = msi.inject_extra_metal_for_eir_receive(
				_eir_msi(main_slip="MS-1", subcontracting="No"), _row_msi()
			)
		self.assertEqual(len(out), 1)
		self.assertEqual(se.stock_entry_type, "Material Transfer (WORK ORDER)")


# ---------------------------------------------------------------------------
# Destination-reservable FIFO batch selection
# ---------------------------------------------------------------------------


class TestSelectFifoBatchesReservableAtDest(IntegrationTestCase):
	def _se(self):
		return SimpleNamespace(posting_date="2026-06-04", posting_time="10:00:00")

	@patch(f"{_MSI_PATH}.frappe.db.sql")
	@patch(f"{_MSI_PATH}.get_batch_qty")
	@patch(f"{_MSI_PATH}.frappe.db.get_all")
	@patch(f"{_MSI_PATH}.capped_auto_batch_nos")
	def test_skips_over_reserved_batch_and_picks_safe(
		self, mock_auto, mock_get_all, mock_batch_qty, mock_sql
	):
		# FIFO-first batch (oldest) holds the bulk of the source stock but is
		# over-reserved at the destination; the next batches are reservable.
		mock_auto.return_value = [
			frappe._dict(batch_no="B-OLD", qty=37.0),
			frappe._dict(batch_no="B-SAFE1", qty=0.5),
			frappe._dict(batch_no="B-SAFE2", qty=0.5),
		]
		mock_get_all.return_value = [
			{"name": "B-OLD", "creation": "2026-01-01 00:00:00"},
			{"name": "B-SAFE1", "creation": "2026-02-01 00:00:00"},
			{"name": "B-SAFE2", "creation": "2026-03-01 00:00:00"},
		]
		mock_batch_qty.return_value = []  # nothing of this item physically at dest
		mock_sql.return_value = [{"batch_no": "B-OLD", "qty": 3.8}]  # over-reserved

		out = msi._select_fifo_batches_reservable_at_dest(
			self._se(), "ITEM-1", "WH-Src", "WH-Dest", 0.035
		)
		self.assertIsNotNone(out)
		self.assertEqual([a.batch_no for a in out], ["B-SAFE1"])
		self.assertAlmostEqual(out[0].qty, 0.035)
		# Destination actual was queried ignoring reservations.
		self.assertEqual(mock_batch_qty.call_args[1]["warehouse"], "WH-Dest")
		self.assertTrue(mock_batch_qty.call_args[1]["ignore_reserved_stock"])

	@patch(f"{_MSI_PATH}.frappe.db.sql")
	@patch(f"{_MSI_PATH}.get_batch_qty")
	@patch(f"{_MSI_PATH}.frappe.db.get_all")
	@patch(f"{_MSI_PATH}.capped_auto_batch_nos")
	def test_spills_across_multiple_safe_batches(
		self, mock_auto, mock_get_all, mock_batch_qty, mock_sql
	):
		mock_auto.return_value = [
			frappe._dict(batch_no="B-SAFE1", qty=0.02),
			frappe._dict(batch_no="B-SAFE2", qty=0.05),
		]
		mock_get_all.return_value = [
			{"name": "B-SAFE1", "creation": "2026-02-01 00:00:00"},
			{"name": "B-SAFE2", "creation": "2026-03-01 00:00:00"},
		]
		mock_batch_qty.return_value = []
		mock_sql.return_value = []

		out = msi._select_fifo_batches_reservable_at_dest(
			self._se(), "ITEM-1", "WH-Src", "WH-Dest", 0.035
		)
		self.assertEqual([a.batch_no for a in out], ["B-SAFE1", "B-SAFE2"])
		self.assertAlmostEqual(out[0].qty, 0.02)
		self.assertAlmostEqual(out[1].qty, 0.015)

	@patch(f"{_MSI_PATH}.frappe.db.sql")
	@patch(f"{_MSI_PATH}.get_batch_qty")
	@patch(f"{_MSI_PATH}.frappe.db.get_all")
	@patch(f"{_MSI_PATH}.capped_auto_batch_nos")
	def test_returns_none_when_no_safe_batch_covers_need(
		self, mock_auto, mock_get_all, mock_batch_qty, mock_sql
	):
		mock_auto.return_value = [frappe._dict(batch_no="B-OLD", qty=37.0)]
		mock_get_all.return_value = [
			{"name": "B-OLD", "creation": "2026-01-01 00:00:00"}
		]
		mock_batch_qty.return_value = []
		mock_sql.return_value = [{"batch_no": "B-OLD", "qty": 3.8}]

		out = msi._select_fifo_batches_reservable_at_dest(
			self._se(), "ITEM-1", "WH-Src", "WH-Dest", 0.035
		)
		self.assertIsNone(out)

	@patch(f"{_MSI_PATH}.capped_auto_batch_nos", return_value=[])
	def test_returns_none_when_no_source_batches(self, _mock_auto):
		out = msi._select_fifo_batches_reservable_at_dest(
			self._se(), "ITEM-1", "WH-Src", "WH-Dest", 0.035
		)
		self.assertIsNone(out)


class TestExpandSourceRowsPrefersReservableBatch(IntegrationTestCase):
	@patch(f"{_MSI_PATH}._select_fifo_batches_reservable_at_dest")
	@patch(f"{_MSI_PATH}.frappe.db.get_all")
	@patch(f"{_MSI_PATH}.capped_auto_batch_nos")
	@patch(f"{_MSI_PATH}.frappe.get_cached_value", return_value=1)
	def test_transfer_row_uses_dest_reservable_selection(
		self, _mock_item, mock_auto, mock_get_all, mock_select
	):
		# Plain FIFO would pick the over-reserved batch; the dest-aware selector
		# overrides it with a reservable one.
		mock_auto.return_value = [frappe._dict(batch_no="B-OLD", qty=0.035)]
		mock_select.return_value = [frappe._dict(batch_no="B-SAFE1", qty=0.035)]
		mock_get_all.return_value = [
			{
				"name": "B-SAFE1",
				"custom_inventory_type": "Regular Stock",
				"custom_customer": None,
			}
		]

		se = SimpleNamespace(posting_date="2026-06-04", posting_time="10:00:00")
		row = {
			"item_code": "ITEM-1",
			"s_warehouse": "WH-Src",
			"t_warehouse": "WH-Dest",
			"qty": 0.035,
			"serial_no": None,
			"batch_no": None,
		}
		out = msi._expand_source_rows_for_fifo(se, row)
		self.assertEqual([r["batch_no"] for r in out], ["B-SAFE1"])
		self.assertEqual(out[0]["qty"], 0.035)
		mock_select.assert_called_once()

	@patch(f"{_MSI_PATH}._select_fifo_batches_reservable_at_dest")
	@patch(f"{_MSI_PATH}.frappe.db.get_all")
	@patch(f"{_MSI_PATH}.capped_auto_batch_nos")
	@patch(f"{_MSI_PATH}.frappe.get_cached_value", return_value=1)
	def test_falls_back_to_plain_fifo_when_selector_returns_none(
		self, _mock_item, mock_auto, mock_get_all, mock_select
	):
		mock_auto.return_value = [frappe._dict(batch_no="B-OLD", qty=0.035)]
		mock_select.return_value = None  # no reservable allocation -> fall back
		mock_get_all.return_value = [
			{
				"name": "B-OLD",
				"custom_inventory_type": "Regular Stock",
				"custom_customer": None,
			}
		]

		se = SimpleNamespace(posting_date="2026-06-04", posting_time="10:00:00")
		row = {
			"item_code": "ITEM-1",
			"s_warehouse": "WH-Src",
			"t_warehouse": "WH-Dest",
			"qty": 0.035,
			"serial_no": None,
			"batch_no": None,
		}
		out = msi._expand_source_rows_for_fifo(se, row)
		self.assertEqual([r["batch_no"] for r in out], ["B-OLD"])
		mock_select.assert_called_once()

	@patch(f"{_MSI_PATH}._select_fifo_batches_reservable_at_dest", return_value=None)
	@patch(f"{_MSI_PATH}.frappe.db.get_all")
	@patch(f"{_MSI_PATH}.capped_auto_batch_nos")
	@patch(f"{_MSI_PATH}.frappe.get_cached_value", return_value=1)
	def test_phantom_batch_dropped_allocates_from_real_batches(
		self, _mock_item, mock_auto, mock_get_all, _mock_select
	):
		# capped_auto_batch_nos has already dropped the phantom (orphan-inflated)
		# batch, so the allocator only ever sees real batches and spreads `need`
		# across them instead of over-committing an empty batch and blowing up with
		# BatchNegativeStockError at submit.
		mock_auto.return_value = [
			frappe._dict(batch_no="B-REAL1", qty=0.02),
			frappe._dict(batch_no="B-REAL2", qty=0.015),
		]
		mock_get_all.return_value = [
			{
				"name": "B-REAL1",
				"custom_inventory_type": "Regular Stock",
				"custom_customer": None,
			},
			{
				"name": "B-REAL2",
				"custom_inventory_type": "Regular Stock",
				"custom_customer": None,
			},
		]
		se = SimpleNamespace(posting_date="2026-06-04", posting_time="10:00:00")
		row = {
			"item_code": "ITEM-1",
			"s_warehouse": "WH-Src",
			"t_warehouse": "WH-Dest",
			"qty": 0.035,
			"serial_no": None,
			"batch_no": None,
		}
		out = msi._expand_source_rows_for_fifo(se, row)
		self.assertEqual([r["batch_no"] for r in out], ["B-REAL1", "B-REAL2"])
		self.assertAlmostEqual(sum(r["qty"] for r in out), 0.035)

	@patch(f"{_MSI_PATH}._select_fifo_batches_reservable_at_dest", return_value=None)
	@patch(f"{_MSI_PATH}.capped_auto_batch_nos")
	@patch(f"{_MSI_PATH}.frappe.get_cached_value", return_value=1)
	def test_throws_cleanly_when_real_batches_short(
		self, _mock_item, mock_auto, _mock_select
	):
		# After the phantom is dropped, real stock genuinely cannot cover `need`:
		# expect the clean "insufficient FIFO batch stock" shortfall throw, NOT a raw
		# BatchNegativeStockError surfacing later at SLE submit.
		mock_auto.return_value = [frappe._dict(batch_no="B-REAL1", qty=0.01)]
		se = SimpleNamespace(posting_date="2026-06-04", posting_time="10:00:00")
		row = {
			"item_code": "ITEM-1",
			"s_warehouse": "WH-Src",
			"t_warehouse": "WH-Dest",
			"qty": 0.035,
			"serial_no": None,
			"batch_no": None,
		}
		with self.assertRaises(frappe.ValidationError):
			msi._expand_source_rows_for_fifo(se, row)


# from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.loss_stock_entry import (
# 	_find_sre,
# )

_LOSS = "jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.loss_stock_entry"
_EOD = "jewellery_erpnext.jewellery_erpnext.doctype.mop_settings.mop_eod_sync"


def _sre_row_heal(warehouse="WH-X"):
	return {
		"name": "SRE-NEW",
		"warehouse": warehouse,
		"reserved_qty": 5.0,
		"available_qty": 5.0,
		"voucher_qty": 100.0,
		"reservation_based_on": "Serial and Batch",
		"has_batch_no": 1,
		"company": "Co",
		"voucher_type": "Sales Order",
		"voucher_no": "SO-1",
		"voucher_detail_no": "SOI-1",
		"stock_uom": "Gram",
		"manufacturing_operation": "MOP-1",
	}


class TestWFindSreSelfHeal(IntegrationTestCase):
	"""_find_sre self-heals an EOD-orphaned WIP reservation instead of throwing.

	When EOD sync cancels a batch's source SREs and silently skips re-reserving (v16 SBB
	batch stock parked at a non-target warehouse), zero active SREs remain and Process Loss
	used to hard-fail with "No active Stock Reservation Entry found". _find_sre now re-creates
	the reservation at the batch's physical warehouse and re-queries; the loss then consumes
	from that warehouse (s_warehouse = sre_doc.warehouse), never negative.
	"""

	def _row(self):
		return SimpleNamespace(
			item_code="M-1", batch_no="B1", manufacturing_operation="MOP-1", idx=5
		)

	def _eir(self):
		return SimpleNamespace(name="EIR-1", company="Co")

	def test_orphaned_reservation_is_healed_and_consumes_from_physical_wh(self):
		# First lookup empty; after the heal the re-query returns the new SRE at WH-X.
		with patch(
			f"{_LOSS}._query_batch_and_qty_sres",
			side_effect=[[], [_sre_row_heal("WH-X")]],
		), patch(
			f"{_EOD}._reserve_batch_at_physical_warehouse", return_value=["SRE-NEW"]
		) as heal, patch(
			f"{_LOSS}.frappe.get_doc",
			return_value=SimpleNamespace(name="SRE-NEW", warehouse="WH-X"),
		):
			sre_doc, candidates = loss_stock_entry._find_sre(
				self._eir(), self._row(), "MWO-1", "employee_loss_details", 0.01
			)

		heal.assert_called_once_with("MWO-1", "M-1", "B1", 0.01, "MOP-1", "Co")
		# The loss will consume from the healed warehouse (physical truth), not negative stock.
		self.assertEqual(sre_doc.warehouse, "WH-X")
		self.assertEqual(candidates[0]["warehouse"], "WH-X")

	def test_still_missing_after_heal_throws_original_error(self):
		# Heal cannot reserve (no warehouse holds free batch qty) -> original throw preserved.
		with patch(f"{_LOSS}._query_batch_and_qty_sres", return_value=[]), patch(
			f"{_EOD}._reserve_batch_at_physical_warehouse", return_value=None
		):
			with self.assertRaises(frappe.exceptions.ValidationError):
				loss_stock_entry._find_sre(
					self._eir(), self._row(), "MWO-1", "employee_loss_details", 0.01
				)

	def test_healthy_lookup_never_calls_heal(self):
		# An SRE already exists -> the self-heal path is never reached (zero cost).
		with patch(
			f"{_LOSS}._query_batch_and_qty_sres", return_value=[_sre_row_heal("WH-X")]
		), patch(f"{_EOD}._reserve_batch_at_physical_warehouse") as heal, patch(
			f"{_LOSS}.frappe.get_doc",
			return_value=SimpleNamespace(name="SRE-NEW", warehouse="WH-X"),
		):
			loss_stock_entry._find_sre(
				self._eir(), self._row(), "MWO-1", "employee_loss_details", 0.01
			)

		heal.assert_not_called()


class TestWLossStockEntryPrecision(IntegrationTestCase):
	"""Regression guard for the Employee IR Process Loss SE sub-precision crash.

	Employee IR's auto-created Process Loss Stock Entry builds rows as small as 0.001 g. With
	System Settings float_precision = 2 and no per-field precision, ERPNext rounds flt(0.001, 2)
	= 0.0 at two layers and aborts the whole EIR submit:
	  * Stock Entry Detail.transfer_qty -- set_transfer_qty() throws
	    "Qty in Stock UOM can not be zero." on the SE row.
	  * Serial and Batch Entry.qty -- the Serial and Batch Bundle built on submit rounds the
	    batch qty to 0 and throws "At row 1: Qty is mandatory for the batch ...".
	The fix pins these fields to precision 3 via Property Setters (property_setter_guard). The
	same guard also pins the Stock Reservation Entry qty fields (reserved_qty, available_qty,
	delivered_qty, voucher_qty, consumed_qty, transferred_qty): the Transfer-to-Reserve Material
	Request flow submits SREs whose validate_with_allowed_qty rounds a genuine sub-0.01 ct
	available qty to 0 and throws "Cannot reserve more than Allowed Qty 0.0". These tests fail
	loudly if any of that provisioning ever regresses.
	"""

	def test_guard_provisions_transfer_qty_precision(self):
		# Idempotent: safe to run even if already provisioned.
		ensure_field_precision_property_setters()

		self.assertTrue(
			frappe.db.exists(
				"Property Setter", "Stock Entry Detail-transfer_qty-precision"
			),
			"transfer_qty precision Property Setter is missing -- Process Loss SE submit would "
			"round 0.001 g to 0 and crash the Employee IR submit",
		)

		self.assertGreaterEqual(
			frappe.get_precision("Stock Entry Detail", "transfer_qty"),
			3,
			"Stock Entry Detail.transfer_qty precision must be >= 3 so a 0.001 g process loss "
			"survives set_transfer_qty",
		)

	def test_guard_provisions_serial_and_batch_entry_qty_precision(self):
		# Idempotent: safe to run even if already provisioned.
		ensure_field_precision_property_setters()

		self.assertTrue(
			frappe.db.exists("Property Setter", "Serial and Batch Entry-qty-precision"),
			"Serial and Batch Entry.qty precision Property Setter is missing -- the Process Loss "
			"SE's Serial and Batch Bundle would round 0.001 g to 0 and throw 'Qty is mandatory "
			"for the batch', crashing the Employee IR submit",
		)

		self.assertGreaterEqual(
			frappe.get_precision("Serial and Batch Entry", "qty"),
			3,
			"Serial and Batch Entry.qty precision must be >= 3 so a 0.001 g batch loss survives "
			"SerialBatchCreation.set_serial_batch_entries",
		)

	def test_sub_precision_loss_qty_is_representable(self):
		ensure_field_precision_property_setters()
		# The exact failing value from the reported EIRs (uoq5um7vvt, 54hej2sdud). It must not
		# round to 0 at the live precision of EITHER precision-sensitive field.
		for doctype, fieldname in (
			("Stock Entry Detail", "transfer_qty"),
			("Serial and Batch Entry", "qty"),
		):
			precision = frappe.get_precision(doctype, fieldname)
			self.assertGreater(
				flt(0.001, precision),
				0,
				f"0.001 g must not round to 0 at the live {doctype}.{fieldname} precision",
			)

	def test_guard_provisions_stock_reservation_entry_qty_precision(self):
		# Idempotent: safe to run even if already provisioned.
		ensure_field_precision_property_setters()

		self.assertTrue(
			frappe.db.exists(
				"Property Setter", "Stock Reservation Entry-reserved_qty-precision"
			),
			"Stock Reservation Entry.reserved_qty precision Property Setter is missing -- SRE submit "
			"would round a sub-0.01 ct available qty to 0 in validate_with_allowed_qty and throw "
			"'Cannot reserve more than Allowed Qty 0.0', aborting the Transfer-to-Reserve MR flow",
		)

		for fieldname in (
			"reserved_qty",
			"available_qty",
			"delivered_qty",
			"voucher_qty",
			"consumed_qty",
			"transferred_qty",
		):
			self.assertGreaterEqual(
				frappe.get_precision("Stock Reservation Entry", fieldname),
				3,
				f"Stock Reservation Entry.{fieldname} precision must be >= 3 so a sub-0.01 ct "
				"reservation qty survives the reserve->deliver->consume->transfer lifecycle",
			)

	def test_sub_precision_reserve_qty_is_representable(self):
		ensure_field_precision_property_setters()
		# The exact failing value from the reported SRE (Item D-NT-RO-7-+000-00 against
		# SAL-ORD-2026-01072): 0.005 ct available must not round to 0 at the live reserved_qty
		# precision, else allowed_qty collapses to 0.0 and the reservation is rejected.
		precision = frappe.get_precision("Stock Reservation Entry", "reserved_qty")
		self.assertGreater(
			flt(0.0050000000000000044, precision),
			0,
			"0.005 ct must not round to 0 at the live Stock Reservation Entry.reserved_qty precision",
		)


# ---------------------------------------------------------------------------
# Ownership waterfall: loss lands on company metal before customer metal
# ---------------------------------------------------------------------------

_EIR_PATH = "jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.employee_ir"


class TestBookMetalLossFlatSplit(IntegrationTestCase):
	"""Loss is split flat across every item, whatever its inventory type.

	Each row loses the same share of its own MOP balance: no Regular Stock ->
	Pure Metal -> Customer Goods priority and no reservation cap.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	def _run(self, mop_log_rows, gwt, r_gwt):
		class DocStub:
			# No spill / overflow collectors on purpose: the flat split must not call
			# them, and an AttributeError here would say it still does.
			def __init__(self):
				self.manually_book_loss_details = []
				self.operation = None
				self.flags = frappe._dict()

		patches = [
			patch(
				f"{_EIR_PATH}.frappe.get_cached_value",
				return_value=frappe._dict(
					{
						"metal_type": "Gold",
						"metal_touch": "22KT",
						"metal_purity": "91.9",
						"master_bom": "BOM-X",
						"is_finding_mwo": 0,
					}
				),
			),
			patch(
				f"{_EIR_PATH}.frappe.get_system_settings",
				return_value="Banker's Rounding (legacy)",
			),
			patch(
				f"{_EIR_PATH}.get_item_from_attribute_full",
				return_value=frappe._dict({"name": "M-G-22KT-91.9-Y"}),
			),
		]
		for p in patches:
			p.start()
			self.addCleanup(p.stop)
		get_all = patch(f"{_EIR_PATH}.frappe.db.get_all", return_value=mop_log_rows)
		self.get_all = get_all.start()
		self.addCleanup(get_all.stop)

		result = EmployeeIR.book_metal_loss(
			DocStub(), mwo="MWO-1", opt="MOP-1", gwt=gwt, r_gwt=r_gwt
		)
		return {e["batch_no"]: e for e in result}

	@staticmethod
	def _rows(*specs):
		return [
			frappe._dict(
				{"item_code": "M-G-22KT-91.9-Y", "batch_no": b, "qty": q, "pcs": 0}
			)
			for b, q in specs
		]

	def test_customer_and_regular_share_the_loss_in_proportion(self):
		# 10 g customer + 4 g regular, loss 3 g: each loses 3/14 of its balance.
		by = self._run(self._rows(("BCG", 10.0), ("BRS", 4.0)), gwt=20.0, r_gwt=17.0)
		self.assertAlmostEqual(by["BCG"]["proportionally_loss"], 2.143, places=3)
		self.assertAlmostEqual(by["BRS"]["proportionally_loss"], 0.857, places=3)

	def test_every_row_loses_the_same_percentage(self):
		# Customer 10 g, regular 2 g, pure metal 3 g, loss 5 g: one third of each.
		by = self._run(
			self._rows(("BCG", 10.0), ("BRS", 2.0), ("BPM", 3.0)), gwt=20.0, r_gwt=15.0
		)
		self.assertAlmostEqual(by["BCG"]["proportionally_loss"], 3.333, places=3)
		self.assertAlmostEqual(by["BRS"]["proportionally_loss"], 0.667, places=3)
		self.assertAlmostEqual(by["BPM"]["proportionally_loss"], 1.0, places=3)

	def test_ownership_is_never_looked_up(self):
		# The only read is the MOP balance itself; no Batch is queried for its
		# inventory type, customer or reservation.
		self._run(self._rows(("BCG", 10.0), ("BRS", 4.0)), gwt=20.0, r_gwt=17.0)
		self.assertEqual([c.args[0] for c in self.get_all.call_args_list], ["MOP Log"])

	def test_booked_total_always_equals_the_shortfall(self):
		rows = self._rows(("BCG", 7.0), ("BRS", 3.0))
		for shortfall in (0.001, 1.0, 3.0, 4.567, 9.999):
			by = self._run(rows, gwt=20.0, r_gwt=20.0 - shortfall)
			booked = flt(sum(e["proportionally_loss"] for e in by.values()), 3)
			self.assertEqual(booked, flt(shortfall, 3))

	def test_received_gross_weight_is_balance_less_loss(self):
		by = self._run(self._rows(("BCG", 6.0), ("BRS", 4.0)), gwt=20.0, r_gwt=19.0)
		self.assertAlmostEqual(by["BCG"]["received_gross_weight"], 5.4, places=3)
		self.assertAlmostEqual(by["BRS"]["received_gross_weight"], 3.6, places=3)


class TestMainSlipPoolSharedAcrossWorkOrders(IntegrationTestCase):
	"""One Main Slip pool per Employee IR, depleting across every work order.

	``inject_extra_metal_for_eir_receive`` runs once per ``employee_ir_operations``
	row. Re-reading the pool per row meant each work order saw the batch at its full
	quantity — depletion was written only to the local list, never back to the Main
	Slip — so two work orders could each mint 6 g out of the same 10 g batch and the
	shortfall guard could never fire.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	def test_pool_is_resolved_once_and_reused(self):
		eir = _eir_msi()
		rows = [_batch_row(name="B1", batch_no="BATCH-1", qty=10.0, consume_qty=0.0)]
		with patch.object(
			msi, "_iter_main_slip_batches", return_value=iter(rows)
		) as it:
			first = msi._main_slip_pool(eir)
			second = msi._main_slip_pool(eir)
		it.assert_called_once()
		self.assertIs(first, second)

	def test_second_work_order_sees_the_first_one_s_depletion(self):
		eir = _eir_msi()
		rows = [_batch_row(name="B1", batch_no="BATCH-1", qty=10.0, consume_qty=0.0)]
		with patch.object(msi, "_iter_main_slip_batches", return_value=iter(rows)):
			pool = msi._main_slip_pool(eir)
			pool[0]["available_qty"] = 10.0
			# Work order 1 draws 6 g.
			pool[0]["available_qty"] -= 6.0
			pool[0]["_drawn"] = 6.0
			# Work order 2 must see the remainder, not a fresh 10 g.
			again = msi._main_slip_pool(eir)
		self.assertEqual(again[0]["available_qty"], 4.0)

	def test_consume_qty_is_persisted_for_drawn_rows_only(self):
		pool = [
			_batch_row(name="B1", batch_no="BATCH-1", qty=10.0, consume_qty=2.0)
			| {"_drawn": 6.0},
			_batch_row(name="B2", batch_no="BATCH-2", qty=5.0, consume_qty=0.0),
		]
		with patch.object(msi.frappe.db, "set_value") as sv, patch(
			"frappe.get_precision", return_value=3
		):
			msi._persist_main_slip_consumption(pool)
		sv.assert_called_once()
		args = sv.call_args[0]
		self.assertEqual(args[0], "Main Slip SE Details")
		self.assertEqual(args[1], "B1")
		self.assertEqual(args[2], "consume_qty")
		self.assertEqual(args[3], 8.0)  # 2.0 already consumed + 6.0 drawn now

	def test_persisting_clears_the_draw_so_it_cannot_double_post(self):
		pool = [
			_batch_row(name="B1", batch_no="BATCH-1", qty=10.0, consume_qty=0.0)
			| {"_drawn": 4.0}
		]
		with patch.object(msi.frappe.db, "set_value") as sv, patch(
			"frappe.get_precision", return_value=3
		):
			msi._persist_main_slip_consumption(pool)
			msi._persist_main_slip_consumption(pool)
		sv.assert_called_once()
		self.assertEqual(pool[0]["consume_qty"], 4.0)


class _Row(SimpleNamespace):
	"""An employee_ir_operations row."""

	def get(self, key, default=None):
		return getattr(self, key, default)


def _eir_worker(
	type="Receive", operation="Filing", name="EMP-IR-1", rows=None, **fields
):
	"""An Employee IR carrying just enough for set_repeat_receive_flag."""
	defaults = {
		"type": type,
		"operation": operation,
		"name": name,
		"employee_ir_operations": rows if rows is not None else [],
		"is_repeat_receive": 0,
		"worker_performance": None,
	}
	defaults.update(fields)
	doc = SimpleNamespace(**defaults)
	# Bind the real method to the stand-in; we are testing the method, not the ORM.
	doc.set_repeat_receive_flag = (
		lambda: employee_ir.EmployeeIR.set_repeat_receive_flag(doc)
	)
	return doc


def _row_worker(mwo="MWO-0001", mop="MOP-0001"):
	return _Row(manufacturing_work_order=mwo, manufacturing_operation=mop)


class TestResolveWorkOrders(IntegrationTestCase):
	"""_resolve_work_orders: rows may reach us without their work order."""

	@classmethod
	def setUpClass(cls):
		pass

	def test_uses_the_row_value_without_a_lookup(self):
		with patch.object(employee_ir.frappe, "get_all") as get_all:
			out = employee_ir._resolve_work_orders(
				[
					{
						"manufacturing_work_order": "MWO-1",
						"manufacturing_operation": "MOP-1",
					}
				]
			)
		self.assertEqual(out, {"MWO-1"})
		get_all.assert_not_called()

	def test_blank_work_order_is_resolved_through_its_mop(self):
		# A freshly scanned row carries only the MOP (manufacturing_work_order is
		# fetch_from + fetch_if_empty). Skipping it would hide the field on exactly
		# the entries a shop-floor user creates by scanning.
		with patch.object(
			employee_ir.frappe,
			"get_all",
			return_value=[
				SimpleNamespace(name="MOP-9", manufacturing_work_order="MWO-9")
			],
		) as get_all:
			out = employee_ir._resolve_work_orders(
				[{"manufacturing_work_order": None, "manufacturing_operation": "MOP-9"}]
			)
		self.assertEqual(out, {"MWO-9"})
		get_all.assert_called_once()
		self.assertEqual(get_all.call_args[0][0], "Manufacturing Operation")

	def test_only_the_missing_rows_are_looked_up(self):
		with patch.object(
			employee_ir.frappe,
			"get_all",
			return_value=[
				SimpleNamespace(name="MOP-B", manufacturing_work_order="MWO-B")
			],
		) as get_all:
			out = employee_ir._resolve_work_orders(
				[
					{
						"manufacturing_work_order": "MWO-A",
						"manufacturing_operation": "MOP-A",
					},
					{
						"manufacturing_work_order": "",
						"manufacturing_operation": "MOP-B",
					},
				]
			)
		self.assertEqual(out, {"MWO-A", "MWO-B"})
		self.assertEqual(get_all.call_args[1]["filters"], {"name": ["in", ["MOP-B"]]})

	def test_rows_with_neither_reference_are_ignored(self):
		with patch.object(employee_ir.frappe, "get_all") as get_all:
			out = employee_ir._resolve_work_orders(
				[{"manufacturing_work_order": None, "manufacturing_operation": None}]
			)
		self.assertEqual(out, set())
		get_all.assert_not_called()

	def test_duplicate_work_orders_collapse(self):
		out = employee_ir._resolve_work_orders(
			[
				{
					"manufacturing_work_order": "MWO-1",
					"manufacturing_operation": "MOP-1",
				},
				{
					"manufacturing_work_order": "MWO-1",
					"manufacturing_operation": "MOP-2",
				},
			]
		)
		self.assertEqual(out, {"MWO-1"})


class TestRepeatQuery(IntegrationTestCase):
	"""The predicates that decide what counts as a completed prior cycle."""

	@classmethod
	def setUpClass(cls):
		pass

	def _sql(self, **kwargs):
		kwargs.setdefault("mwos", {"MWO-1"})
		kwargs.setdefault("operation", "Filing")
		return employee_ir._repeat_query(
			kwargs["mwos"], kwargs["operation"], kwargs.get("employee_ir")
		).get_sql()

	def test_counts_only_submitted_receives(self):
		sql = self._sql()
		# docstatus=1, NOT <>2: a draft or cancelled Receive did not complete a cycle,
		# so it must not make the next Receive look like rework.
		self.assertIn("`docstatus`=1", sql.replace(" ", ""))
		self.assertIn("Receive", sql)

	def test_scopes_to_the_operation(self):
		self.assertIn("Polishing", self._sql(operation="Polishing"))

	def test_filters_on_the_requested_work_orders(self):
		sql = self._sql(mwos={"MWO-7", "MWO-8"})
		self.assertIn("MWO-7", sql)
		self.assertIn("MWO-8", sql)

	def test_excludes_the_current_document(self):
		sql = self._sql(employee_ir="EMP-IR-42")
		self.assertIn("EMP-IR-42", sql)
		self.assertIn("<>", sql)

	def test_no_self_exclusion_for_an_unsaved_document(self):
		self.assertNotIn("<>", self._sql(employee_ir=None))

	def test_joins_the_child_table_on_parent(self):
		sql = self._sql()
		self.assertIn("Employee IR Operation", sql)
		self.assertIn("JOIN", sql.upper())


class TestGetRepeatWorkOrders(IntegrationTestCase):
	"""The whitelisted resolver's short-circuits."""

	@classmethod
	def setUpClass(cls):
		pass

	def test_accepts_a_json_string_from_the_client(self):
		with patch.object(employee_ir, "_repeat_query") as query, patch.object(
			employee_ir.frappe, "get_all"
		):
			query.return_value.run.return_value = ["MWO-1"]
			out = employee_ir.get_repeat_work_orders(
				'[{"manufacturing_work_order": "MWO-1", "manufacturing_operation": "MOP-1"}]',
				"Filing",
			)
		self.assertEqual(out, ["MWO-1"])

	def test_no_operation_short_circuits(self):
		with patch.object(employee_ir, "_repeat_query") as query:
			self.assertEqual(employee_ir.get_repeat_work_orders([{"x": 1}], None), [])
		query.assert_not_called()

	def test_no_resolvable_work_orders_short_circuits(self):
		with patch.object(employee_ir, "_repeat_query") as query, patch.object(
			employee_ir.frappe, "get_all", return_value=[]
		):
			self.assertEqual(employee_ir.get_repeat_work_orders([], "Filing"), [])
		query.assert_not_called()


class TestSetRepeatReceiveFlag(IntegrationTestCase):
	"""The document-level stamp: the ANY rule, and clearing a stale verdict."""

	@classmethod
	def setUpClass(cls):
		pass

	def test_first_ever_receive_is_not_a_repeat(self):
		doc = _eir_worker(rows=[_row_worker()])
		with patch.object(employee_ir, "get_repeat_work_orders", return_value=[]):
			doc.set_repeat_receive_flag()
		self.assertEqual(doc.is_repeat_receive, 0)

	def test_prior_submitted_receive_flags_it(self):
		doc = _eir_worker(rows=[_row_worker()])
		with patch.object(
			employee_ir, "get_repeat_work_orders", return_value=["MWO-0001"]
		):
			doc.set_repeat_receive_flag()
		self.assertEqual(doc.is_repeat_receive, 1)

	def test_any_repeat_row_flags_a_mixed_receive(self):
		# Pins the ANY rule: one repeat work order alongside a first-timer still asks
		# the question. Switching to ALL would make this assertion fail.
		doc = _eir_worker(
			rows=[_row_worker("MWO-NEW", "MOP-1"), _row_worker("MWO-OLD", "MOP-2")]
		)
		with patch.object(
			employee_ir, "get_repeat_work_orders", return_value=["MWO-OLD"]
		):
			doc.set_repeat_receive_flag()
		self.assertEqual(doc.is_repeat_receive, 1)

	def test_issue_never_asks_and_clears_any_value(self):
		doc = _eir_worker(type="Issue", rows=[_row_worker()], worker_performance="YES")
		with patch.object(employee_ir, "get_repeat_work_orders") as resolver:
			doc.set_repeat_receive_flag()
		self.assertEqual(doc.is_repeat_receive, 0)
		self.assertIsNone(doc.worker_performance)
		resolver.assert_not_called()

	def test_stale_verdict_is_cleared_when_no_longer_a_repeat(self):
		# The earlier Receive got cancelled after somebody answered; a hidden field
		# must not keep a verdict that is no longer being asked for.
		doc = _eir_worker(rows=[_row_worker()], worker_performance="YES")
		with patch.object(employee_ir, "get_repeat_work_orders", return_value=[]):
			doc.set_repeat_receive_flag()
		self.assertEqual(doc.is_repeat_receive, 0)
		self.assertIsNone(doc.worker_performance)

	def test_answer_survives_on_a_genuine_repeat(self):
		doc = _eir_worker(rows=[_row_worker()], worker_performance="YES")
		with patch.object(
			employee_ir, "get_repeat_work_orders", return_value=["MWO-0001"]
		):
			doc.set_repeat_receive_flag()
		self.assertEqual(doc.worker_performance, "YES")

	def test_empty_grid_is_not_a_repeat(self):
		doc = _eir_worker(rows=[])
		with patch.object(employee_ir, "get_repeat_work_orders", return_value=[]):
			doc.set_repeat_receive_flag()
		self.assertEqual(doc.is_repeat_receive, 0)

	def test_passes_operation_and_own_name_to_the_resolver(self):
		doc = _eir_worker(
			operation="Setting", name="EMP-IR-99", rows=[_row_worker("MWO-5", "MOP-5")]
		)
		with patch.object(
			employee_ir, "get_repeat_work_orders", return_value=[]
		) as resolver:
			doc.set_repeat_receive_flag()
		ops, operation, name = resolver.call_args[0]
		self.assertEqual(operation, "Setting")
		self.assertEqual(name, "EMP-IR-99")  # self-exclusion reaches the query
		self.assertEqual(
			ops,
			[{"manufacturing_operation": "MOP-5", "manufacturing_work_order": "MWO-5"}],
		)


GATE = "jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.finding_loss_gate"
EIR = "jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.employee_ir"

METAL = "M-G-22KT-91.9-Y"
CHAIN = "F-G-22KT-91.9-Y-CHA-KC-2.50 MM"
CLASP = "F-G-22KT-91.9-Y-CLA-LC-3.00 MM"


def _row_loss(item_code, batch_no, qty, pcs=0):
	return frappe._dict(
		{"item_code": item_code, "batch_no": batch_no, "qty": qty, "pcs": pcs}
	)


class _DocStub:
	"""Stand-in for the pieces of Employee IR that book_metal_loss touches."""

	def __init__(self, operation="Casting", manual_rows=None):
		self.operation = operation
		self.manually_book_loss_details = manual_rows or []


class TestIsLossBookingBlocked(IntegrationTestCase):
	"""The pure predicate — no DB, no patching needed."""

	@classmethod
	def setUpClass(cls):
		pass

	def test_blocked_when_category_listed_and_flag_off(self):
		self.assertTrue(
			is_loss_booking_blocked(CHAIN, {"Chains": 0}, {CHAIN: "Chains"})
		)

	def test_not_blocked_when_flag_on(self):
		self.assertFalse(
			is_loss_booking_blocked(CHAIN, {"Chains": 1}, {CHAIN: "Chains"})
		)

	def test_not_blocked_when_category_unlisted(self):
		# Fail-open: the operation gates Clasps, this item is a Chain.
		self.assertFalse(
			is_loss_booking_blocked(CHAIN, {"Clasps": 0}, {CHAIN: "Chains"})
		)

	def test_not_blocked_when_no_table_configured(self):
		self.assertFalse(is_loss_booking_blocked(CHAIN, {}, {CHAIN: "Chains"}))

	def test_metal_never_blocked(self):
		# The gate is finding-only; a metal item is never excluded even if some
		# category were somehow mapped to it.
		self.assertFalse(
			is_loss_booking_blocked(METAL, {"Chains": 0}, {METAL: "Chains"})
		)

	def test_not_blocked_when_item_has_no_category(self):
		self.assertFalse(is_loss_booking_blocked(CHAIN, {"Chains": 0}, {}))

	def test_handles_missing_item_code(self):
		self.assertFalse(is_loss_booking_blocked(None, {"Chains": 0}, {}))
		self.assertFalse(is_loss_booking_blocked("", {"Chains": 0}, {}))


class TestBookMetalLossFindingGate(IntegrationTestCase):
	"""End-to-end through book_metal_loss: exclusion + redistribution."""

	@classmethod
	def setUpClass(cls):
		pass

	def _run(
		self,
		mop_log_rows,
		gwt,
		r_gwt,
		booking_map=None,
		category_map=None,
		manual_rows=None,
	):
		doc = _DocStub(manual_rows=manual_rows)
		patches = [
			patch(f"{EIR}.frappe.db.get_all", return_value=mop_log_rows),
			patch(
				f"{EIR}.get_loss_booking_map",
				return_value=booking_map if booking_map is not None else {},
			),
			patch(
				f"{EIR}.get_finding_category_map",
				return_value=category_map if category_map is not None else {},
			),
			# _DocStub carries a real operation name, so without this the blanket
			# per-material gate would issue a live Department Operation lookup.
			# An empty set is its fail-open state: these cases exercise the
			# finding-category gate only.
			patch(f"{EIR}.get_blocked_loss_variants", return_value=set()),
		]
		for p in patches:
			p.start()
			self.addCleanup(p.stop)

		return EmployeeIR.book_metal_loss(
			doc,
			mwo="MWO-1",
			opt="MOP-1",
			gwt=gwt,
			r_gwt=r_gwt,
			allowed_loss_percentage=None,
		)

	def test_blocked_finding_excluded_and_metal_absorbs_full_loss(self):
		"""Metal 80g + Chain 20g, received 98g of 100g.

		With Chains gated off the chain books nothing and the metal takes the
		whole 2.000 g — not the 1.600 g it would take if the chain participated.
		"""
		rows = [_row_loss(METAL, "B-M", 80.0), _row_loss(CHAIN, "B-F", 20.0)]
		result = self._run(
			rows,
			gwt=100.0,
			r_gwt=98.0,
			booking_map={"Chains": 0},
			category_map={CHAIN: "Chains"},
		)

		by_item = {entry["item_code"]: entry for entry in result}
		self.assertNotIn(CHAIN, by_item, "gated finding must not appear in the pool")
		self.assertEqual(flt(by_item[METAL]["proportionally_loss"], 3), 2.000)
		self.assertEqual(
			flt(sum(e["proportionally_loss"] for e in result), 3),
			2.000,
			"booked total must still equal gross_wt - received_gross_wt",
		)

	def test_finding_participates_when_flag_on(self):
		"""Same weights, Chains ticked on => the pre-change proportional split."""
		rows = [_row_loss(METAL, "B-M", 80.0), _row_loss(CHAIN, "B-F", 20.0)]
		result = self._run(
			rows,
			gwt=100.0,
			r_gwt=98.0,
			booking_map={"Chains": 1},
			category_map={CHAIN: "Chains"},
		)

		by_item = {entry["item_code"]: entry for entry in result}
		self.assertEqual(flt(by_item[METAL]["proportionally_loss"], 3), 1.600)
		self.assertEqual(flt(by_item[CHAIN]["proportionally_loss"], 3), 0.400)
		self.assertEqual(flt(sum(e["proportionally_loss"] for e in result), 3), 2.000)

	def test_unlisted_category_books_loss(self):
		"""Fail-open: the operation gates Clasps only, so the Chain still books."""
		rows = [_row_loss(METAL, "B-M", 80.0), _row_loss(CHAIN, "B-F", 20.0)]
		result = self._run(
			rows,
			gwt=100.0,
			r_gwt=98.0,
			booking_map={"Clasps": 0},
			category_map={CHAIN: "Chains"},
		)

		by_item = {entry["item_code"]: entry for entry in result}
		self.assertEqual(flt(by_item[METAL]["proportionally_loss"], 3), 1.600)
		self.assertEqual(flt(by_item[CHAIN]["proportionally_loss"], 3), 0.400)

	def test_empty_table_is_unchanged_behaviour(self):
		"""No table configured => byte-identical to the pre-change split.

		This is the guarantee that shipping the feature changes nothing on any
		existing Department Operation.
		"""
		rows = [_row_loss(METAL, "B-M", 80.0), _row_loss(CHAIN, "B-F", 20.0)]
		result = self._run(rows, gwt=100.0, r_gwt=98.0, booking_map={})

		by_item = {entry["item_code"]: entry for entry in result}
		self.assertEqual(flt(by_item[METAL]["proportionally_loss"], 3), 1.600)
		self.assertEqual(flt(by_item[CHAIN]["proportionally_loss"], 3), 0.400)

	def test_only_the_blocked_category_is_excluded(self):
		"""Two finding categories, one gated: the other still shares the loss."""
		rows = [
			_row_loss(METAL, "B-M", 50.0),
			_row_loss(CHAIN, "B-F1", 30.0),
			_row_loss(CLASP, "B-F2", 20.0),
		]
		result = self._run(
			rows,
			gwt=100.0,
			r_gwt=99.0,
			booking_map={"Chains": 0, "Clasps": 1},
			category_map={CHAIN: "Chains", CLASP: "Clasps"},
		)

		by_item = {entry["item_code"]: entry for entry in result}
		self.assertNotIn(CHAIN, by_item)
		# Pool is now 50 + 20 = 70; loss 1.0 splits 50/70 and 20/70.
		self.assertEqual(flt(by_item[METAL]["proportionally_loss"], 3), 0.714)
		self.assertEqual(flt(by_item[CLASP]["proportionally_loss"], 3), 0.286)
		self.assertEqual(flt(sum(e["proportionally_loss"] for e in result), 3), 1.000)

	def test_all_eligible_rows_blocked_books_nothing_without_throwing(self):
		"""An emptied pool is not an error on the save path.

		This used to throw here, testing the RAW gross_wt - received_gross_wt
		before ``total_mannual_loss`` had been computed 57 lines further down. A
		shortfall the operator had already hand-booked in carats therefore could
		not suppress it and the document could not be saved at all. The
		submit-time ``validate_loss_gates_left_nothing_to_book`` explains an empty
		table instead, and stays silent once either loss table is populated.
		"""
		rows = [_row_loss(CHAIN, "B-F", 20.0)]
		result = self._run(
			rows,
			gwt=20.0,
			r_gwt=19.0,
			booking_map={"Chains": 0},
			category_map={CHAIN: "Chains"},
		)
		self.assertEqual(result, [])

	def test_manual_booking_lets_a_fully_blocked_pool_save(self):
		"""The regression: 0.010 ct covers a 0.002 g shortfall exactly.

		Mirrors EMP-IR-Labh-2026-12933 -- every eligible row gated out, and the
		operator has already booked the whole shortfall by hand against a diamond
		the operation still allows. That must save.
		"""
		manual = [
			frappe._dict(
				{
					"item_code": "D-NT-RO-4-+12.5-13",
					"manufacturing_work_order": "MWO-1",
					"stock_uom": "Carat",
					"proportionally_loss": 0.010,
				}
			)
		]
		rows = [_row_loss(CHAIN, "B-F", 20.0)]
		result = self._run(
			rows,
			gwt=4.787,
			r_gwt=4.785,
			booking_map={"Chains": 0},
			category_map={CHAIN: "Chains"},
			manual_rows=manual,
		)
		self.assertEqual(result, [])

	def test_manual_carat_row_converts_without_stock_uom(self):
		"""``total_mannual_loss`` keys on the item code, not the fetched UOM.

		``stock_uom`` is a read_only ``fetch_from`` field that is not ``reqd``, so
		a row written with ``flags.ignore_links`` or straight through
		``frappe.db.set_value`` carries none. Counting that carat qty as grams
		would be a silent 5x under-deduction.
		"""
		manual = [
			frappe._dict(
				{
					"item_code": "D-NT-RO-4-+12.5-13",
					"manufacturing_work_order": "MWO-1",
					"stock_uom": None,
					"proportionally_loss": 0.500,
				}
			)
		]
		rows = [_row_loss(METAL, "B-M", 20.0)]
		# Shortfall 0.200 g. 0.500 ct = 0.100 g, so 0.100 g is left for the metal
		# row. Read as 0.500 *grams* the residual would be negative and the metal
		# would book nothing -- the two readings give different answers here, which
		# is what makes this a real guard.
		result = self._run(rows, gwt=10.302, r_gwt=10.102, manual_rows=manual)
		self.assertEqual(
			flt(sum(e["proportionally_loss"] for e in result), 3),
			0.100,
			"a blank stock_uom must not turn 0.500 ct into 0.500 g",
		)

	def test_gain_on_receive_does_not_throw_when_all_blocked(self):
		"""r_gwt > gwt is not a shortfall, so there is nothing to attribute."""
		rows = [_row_loss(CHAIN, "B-F", 20.0)]
		result = self._run(
			rows,
			gwt=20.0,
			r_gwt=21.0,
			booking_map={"Chains": 0},
			category_map={CHAIN: "Chains"},
		)
		self.assertEqual(result, [])

	def test_dg_rows_still_excluded_alongside_the_gate(self):
		"""The pre-existing M/F filter is preserved, not replaced."""
		rows = [
			_row_loss(METAL, "B-M", 80.0),
			_row_loss(CHAIN, "B-F", 20.0),
			_row_loss("D-1-2-3", "B-D", 5.0, pcs=10),
			_row_loss("G-1-2-3", "B-G", 5.0, pcs=10),
			_row_loss("O-1-2-3", "B-O", 5.0),
		]
		result = self._run(
			rows,
			gwt=100.0,
			r_gwt=98.0,
			booking_map={"Chains": 0},
			category_map={CHAIN: "Chains"},
		)

		self.assertEqual([e["item_code"] for e in result], [METAL])
		self.assertEqual(flt(result[0]["proportionally_loss"], 3), 2.000)


class TestValidateLossRowsAgainstGate(IntegrationTestCase):
	"""The submit/validate guard covering both loss tables."""

	@classmethod
	def setUpClass(cls):
		pass

	def _doc(self, employee_rows=None, manual_rows=None, doc_type="Receive"):
		return frappe._dict(
			{
				"name": "EMP-IR-0001",
				"type": doc_type,
				"operation": "Casting",
				"employee_loss_details": employee_rows or [],
				"manually_book_loss_details": manual_rows or [],
			}
		)

	def _patch(self, booking_map, category_map):
		for target, value in (
			("get_loss_booking_map", booking_map),
			("get_finding_category_map", category_map),
		):
			p = patch(f"{GATE}.{target}", return_value=value)
			p.start()
			self.addCleanup(p.stop)

	def test_manual_row_on_blocked_category_throws(self):
		self._patch({"Chains": 0}, {CHAIN: "Chains"})
		doc = self._doc(manual_rows=[frappe._dict({"idx": 1, "item_code": CHAIN})])
		with self.assertRaises(ValidationError) as ctx:
			validate_loss_rows_against_gate(doc)
		message = str(ctx.exception)
		self.assertIn("Chains", message)
		self.assertIn("Manually Book Loss Details", message)

	def test_stale_auto_row_on_blocked_category_throws(self):
		"""Draft saved before the flag was flipped must fail at submit."""
		self._patch({"Chains": 0}, {CHAIN: "Chains"})
		doc = self._doc(employee_rows=[frappe._dict({"idx": 1, "item_code": CHAIN})])
		with self.assertRaises(ValidationError) as ctx:
			validate_loss_rows_against_gate(doc)
		self.assertIn("Employee Loss Details", str(ctx.exception))

	def test_allowed_category_passes(self):
		self._patch({"Chains": 1}, {CHAIN: "Chains"})
		doc = self._doc(manual_rows=[frappe._dict({"idx": 1, "item_code": CHAIN})])
		validate_loss_rows_against_gate(doc)

	def test_metal_row_passes(self):
		self._patch({"Chains": 0}, {METAL: None})
		doc = self._doc(manual_rows=[frappe._dict({"idx": 1, "item_code": METAL})])
		validate_loss_rows_against_gate(doc)

	def test_issue_type_is_skipped(self):
		# The gate is Receive-only; an Issue has no loss tables to police.
		self._patch({"Chains": 0}, {CHAIN: "Chains"})
		doc = self._doc(
			manual_rows=[frappe._dict({"idx": 1, "item_code": CHAIN})],
			doc_type="Issue",
		)
		validate_loss_rows_against_gate(doc)

	def test_no_table_configured_short_circuits(self):
		"""An operation with no gate must not even resolve item categories."""
		p = patch(f"{GATE}.get_loss_booking_map", return_value={})
		p.start()
		self.addCleanup(p.stop)
		category = patch(f"{GATE}.get_finding_category_map")
		mock_category = category.start()
		self.addCleanup(category.stop)

		doc = self._doc(manual_rows=[frappe._dict({"idx": 1, "item_code": CHAIN})])
		validate_loss_rows_against_gate(doc)
		mock_category.assert_not_called()


class TestGateMapBuilders(IntegrationTestCase):
	"""The two prefetch maps."""

	@classmethod
	def setUpClass(cls):
		pass

	def test_loss_booking_map_shape(self):
		rows = [
			frappe._dict({"finding_category": "Chains", "loss_booking": 0}),
			frappe._dict({"finding_category": "Clasps", "loss_booking": 1}),
			frappe._dict({"finding_category": None, "loss_booking": 0}),
		]
		with patch(f"{GATE}.frappe.get_all", return_value=rows) as mock_get_all:
			result = finding_loss_gate.get_loss_booking_map("Casting")
		self.assertEqual(result, {"Chains": 0, "Clasps": 1})
		mock_get_all.assert_called_once()

	def test_loss_booking_map_without_operation_does_not_query(self):
		with patch(f"{GATE}.frappe.get_all") as mock_get_all:
			self.assertEqual(finding_loss_gate.get_loss_booking_map(None), {})
		mock_get_all.assert_not_called()

	def test_category_map_queries_findings_only(self):
		rows = [frappe._dict({"parent": CHAIN, "attribute_value": "Chains"})]
		with patch(f"{GATE}.frappe.get_all", return_value=rows) as mock_get_all:
			result = finding_loss_gate.get_finding_category_map(
				[METAL, CHAIN, "D-1-2-3", None]
			)
		self.assertEqual(result, {CHAIN: "Chains"})
		# Only the F-prefixed code is sent to the database.
		self.assertEqual(
			mock_get_all.call_args.kwargs["filters"]["parent"], ["in", [CHAIN]]
		)

	def test_category_map_without_findings_does_not_query(self):
		with patch(f"{GATE}.frappe.get_all") as mock_get_all:
			self.assertEqual(
				finding_loss_gate.get_finding_category_map([METAL, "D-1-2-3"]), {}
			)
		mock_get_all.assert_not_called()


_LSE = "jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.loss_stock_entry"


def _loss_row(**fields):
	base = {
		"idx": 1,
		"item_code": "M-G-22KT-91.9-Y",
		"batch_no": "BATCH-A",
		"manufacturing_operation": "MOP-CURRENT",
		"proportionally_loss": 0.143,
	}
	base.update(fields)
	return SimpleNamespace(**base)


def _sb(batch_no, qty, delivered_qty=0.0):
	return SimpleNamespace(
		batch_no=batch_no, qty=qty, delivered_qty=delivered_qty, idx=1
	)


def _sre_loss(sb_entries, reserved, **extra):
	base = {
		"name": "SRE-1",
		"warehouse": "WH",
		"reserved_qty": reserved,
		"delivered_qty": 0.0,
		"transferred_qty": 0.0,
		"consumed_qty": 0.0,
		"available_qty": reserved,
		"voucher_qty": reserved,
		"voucher_type": "Material Request",
		"voucher_no": "MR-1",
		"voucher_detail_no": "MRI-1",
		"reservation_based_on": "Serial and Batch",
		"sb_entries": sb_entries,
		"cancel": MagicMock(),
	}
	base.update(extra)
	return SimpleNamespace(**base)


def _clone(sb_entries):
	return SimpleNamespace(
		sb_entries=sb_entries,
		flags=SimpleNamespace(ignore_permissions=False),
		insert=MagicMock(),
		submit=MagicMock(),
	)


class TestSnapshotFieldProvisioned(IntegrationTestCase):
	"""The column must exist, or every Employee IR cancel raises 1054."""

	def test_snapshot_column_exists(self):
		self.assertTrue(
			frappe.db.has_column(
				"Stock Reservation Entry", "custom_replaced_sre_snapshot"
			),
			"Stock Reservation Entry.custom_replaced_sre_snapshot is missing -- "
			"_restore_reduced_sres would raise 1054 on every Employee IR cancel. "
			"Run jewellery_erpnext.patches.add_sre_replaced_snapshot_field.execute",
		)

	def test_patch_is_wired_into_patches_txt(self):
		"""The column only reaches other sites if migrate runs the patch."""
		patches = frappe.get_file_items(
			frappe.get_app_path("jewellery_erpnext", "patches.txt")
		)

		self.assertIn(
			"jewellery_erpnext.patches.add_sre_replaced_snapshot_field", patches
		)

	def test_both_restore_markers_exist(self):
		"""_restore_reduced_sres queries employee_ir too; it must be a real column."""
		for column in ("employee_ir", "custom_replaced_sre_snapshot"):
			self.assertTrue(
				frappe.db.has_column("Stock Reservation Entry", column),
				f"Stock Reservation Entry.{column} is missing -- the restore lookup "
				f"would raise 1054",
			)

	def test_snapshot_field_is_long_text_and_no_copy(self):
		"""Data would truncate a multi-batch snapshot; a copied snapshot names a foreign EIR."""
		meta = frappe.get_meta("Stock Reservation Entry")
		field = meta.get_field("custom_replaced_sre_snapshot")

		self.assertIsNotNone(field)
		self.assertEqual(field.fieldtype, "Long Text")
		self.assertTrue(field.no_copy)


class TestReduceSreStampsMarkers(IntegrationTestCase):
	"""_reduce_sre must record BOTH markers, or the reduction cannot be undone."""

	def test_stamps_employee_ir_and_snapshot(self):
		sre = _sre_loss([_sb("BATCH-A", 3.0), _sb("BATCH-B", 2.0)], 5.0)
		clone = _clone([_sb("BATCH-A", 3.0), _sb("BATCH-B", 2.0)])

		with patch("frappe.copy_doc", return_value=clone):
			loss_stock_entry._reduce_sre(
				SimpleNamespace(name="EIR-1"),
				_loss_row(batch_no="BATCH-A"),
				sre,
				0.5,
				"employee_loss_details",
			)

		self.assertEqual(clone.employee_ir, "EIR-1")
		snapshot = json.loads(clone.custom_replaced_sre_snapshot)
		self.assertEqual(snapshot["employee_ir"], "EIR-1")
		self.assertEqual(snapshot["original_reserved_qty"], 5.0)
		self.assertEqual(snapshot["batch_no"], "BATCH-A")
		self.assertEqual(snapshot["original_sb_qty"], 3.0)

	def test_snapshot_records_remaining_not_gross_for_delivered_sre(self):
		"""reserved 5 / delivered 4: restore must give back 1, not 5."""
		sre = _sre_loss(
			[_sb("BATCH-A", 5.0, delivered_qty=4.0)], 5.0, delivered_qty=4.0
		)
		clone = _clone([_sb("BATCH-A", 5.0, delivered_qty=4.0)])

		with patch("frappe.copy_doc", return_value=clone):
			loss_stock_entry._reduce_sre(
				SimpleNamespace(name="EIR-1"),
				_loss_row(batch_no="BATCH-A"),
				sre,
				0.5,
				"employee_loss_details",
			)

		snapshot = json.loads(clone.custom_replaced_sre_snapshot)
		self.assertEqual(snapshot["original_reserved_qty"], 5.0)
		self.assertEqual(snapshot["original_delivered_qty"], 4.0)
		self.assertEqual(snapshot["original_sb_qty"], 1.0)

	def test_spent_sre_is_never_stamped(self):
		"""A spent reservation is left alone, so there is nothing to mark."""
		sre = MagicMock()
		sre.reserved_qty = 3.396
		sre.delivered_qty = 3.396
		sre.transferred_qty = 0.0
		sre.consumed_qty = 0.0

		loss_stock_entry._reduce_sre(
			SimpleNamespace(name="EIR-1"),
			_loss_row(),
			sre,
			0.143,
			"employee_loss_details",
		)

		sre.cancel.assert_not_called()


class TestRestoreLookup(IntegrationTestCase):
	"""The lookup must match the new exact key AND the legacy snapshot rows."""

	def _run(self, rows):
		db = MagicMock()
		db.sql.return_value = rows
		with patch("frappe.db", db):
			loss_stock_entry._restore_reduced_sres(SimpleNamespace(name="EIR-1"))
		return db.sql.call_args

	def test_queries_employee_ir_exactly_and_snapshot_as_legacy_fallback(self):
		query, params = self._run([])[0]

		self.assertIn("employee_ir = %(eir)s", query)
		self.assertIn("custom_replaced_sre_snapshot LIKE %(legacy)s", query)
		self.assertEqual(params["eir"], "EIR-1")
		self.assertEqual(params["legacy"], '%"employee_ir": "EIR-1"%')

	def test_returns_the_number_of_reservations_found(self):
		"""cancel_loss_stock_entries relies on this to spot unrestorable reductions."""
		db = MagicMock()
		db.sql.return_value = []
		with patch("frappe.db", db):
			self.assertEqual(
				loss_stock_entry._restore_reduced_sres(SimpleNamespace(name="EIR-1")), 0
			)


class TestRestoreClearsMarkers(IntegrationTestCase):
	"""A restored reservation is whole again and must not match a second cancel."""

	def test_clears_both_markers_on_the_restored_entry(self):
		snapshot = json.dumps(
			{
				"employee_ir": "EIR-1",
				"original_reserved_qty": 5.0,
				"original_delivered_qty": 0.0,
				"batch_no": "BATCH-A",
				"original_sb_qty": 3.0,
			}
		)
		sre_doc = _sre_loss([_sb("BATCH-A", 2.5)], 2.5)
		restored = _clone([_sb("BATCH-A", 2.5)])
		restored.employee_ir = "EIR-1"
		restored.custom_replaced_sre_snapshot = snapshot

		db = MagicMock()
		# as_dict=True yields frappe._dict, which the restore loop reads by attribute.
		db.sql.return_value = [
			frappe._dict(name="SRE-2", custom_replaced_sre_snapshot=snapshot)
		]
		with (
			patch("frappe.db", db),
			patch("frappe.get_doc", return_value=sre_doc),
			patch("frappe.copy_doc", return_value=restored),
			patch(f"{_LSE}._reservation_voucher_qty", return_value=5.0),
		):
			loss_stock_entry._restore_reduced_sres(SimpleNamespace(name="EIR-1"))

		self.assertIsNone(restored.employee_ir)
		self.assertIsNone(restored.custom_replaced_sre_snapshot)
		# Only the snapshot's batch row is restored, not every row.
		self.assertEqual(restored.sb_entries[0].qty, 3.0)
		restored.submit.assert_called_once()


class TestOrphanedReductionGuard(IntegrationTestCase):
	"""Historical reductions carry no marker; cancelling them would silently short stock."""

	def _eir(self):
		return SimpleNamespace(name="EIR-1")

	def test_no_throw_when_markers_exist(self):
		db = MagicMock()
		with (
			patch("frappe.db", db),
			patch(f"{_LSE}._restore_marker_count", return_value=3),
		):
			loss_stock_entry._assert_no_orphaned_reductions(self._eir(), ["SE-1"])

		db.sql.assert_not_called()

	def test_no_throw_when_nothing_was_ever_reduced(self):
		"""Every SRE spent or fully consumed: zero markers is the correct outcome."""
		db = MagicMock()
		db.sql.side_effect = [
			[("2026-06-18 10:00:00", "2026-06-18 10:00:05")],  # SE window
			[],  # no orphan signature
		]
		with (
			patch("frappe.db", db),
			patch(f"{_LSE}._restore_marker_count", return_value=0),
		):
			loss_stock_entry._assert_no_orphaned_reductions(self._eir(), ["SE-1"])

	def test_throws_on_the_orphan_signature(self):
		db = MagicMock()
		db.sql.side_effect = [
			[("2026-06-18 10:00:00", "2026-06-18 10:00:05")],  # SE window
			[("SRE-OLD", "SRE-NEW")],  # cancelled -> unmarked replacement
		]
		with (
			patch("frappe.db", db),
			patch(f"{_LSE}._restore_marker_count", return_value=0),
		):
			with self.assertRaises(frappe.ValidationError) as ctx:
				loss_stock_entry._assert_no_orphaned_reductions(self._eir(), ["SE-1"])

		message = str(ctx.exception)
		self.assertIn("EIR-1", message)
		self.assertIn("SRE-OLD", message)
		self.assertIn("SRE-NEW", message)

	def test_no_throw_when_the_stock_entries_have_no_creation_window(self):
		db = MagicMock()
		db.sql.side_effect = [[(None, None)]]
		with (
			patch("frappe.db", db),
			patch(f"{_LSE}._restore_marker_count", return_value=0),
		):
			loss_stock_entry._assert_no_orphaned_reductions(self._eir(), ["SE-1"])


_LSE = "jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.loss_stock_entry"


def _sre_row_loss(name, warehouse, reserved, delivered=0.0, mop=None, **extra):
	row = {
		"name": name,
		"warehouse": warehouse,
		"reserved_qty": reserved,
		"delivered_qty": delivered,
		"transferred_qty": 0.0,
		"consumed_qty": 0.0,
		"available_qty": reserved,
		"voucher_qty": reserved,
		"reservation_based_on": "Serial and Batch",
		"manufacturing_operation": mop,
	}
	row.update(extra)
	return row


def _loss_row(**fields):
	base = {
		"idx": 1,
		"item_code": "M-G-22KT-91.9-Y",
		"batch_no": "BATCH-A",
		"manufacturing_operation": "MOP-CURRENT",
		"proportionally_loss": 0.143,
	}
	base.update(fields)
	return SimpleNamespace(**base)


def _sb(batch_no, qty, delivered_qty=0.0):
	return SimpleNamespace(
		batch_no=batch_no, qty=qty, delivered_qty=delivered_qty, idx=1
	)


class TestSreRemaining(IntegrationTestCase):
	"""_sre_remaining mirrors ERPNext's Bin formula for dicts and Documents alike."""

	def test_active_reservation_reports_remaining(self):
		self.assertEqual(
			loss_stock_entry._sre_remaining(
				_sre_row_loss("A", "WH", 3.4, delivered=1.0)
			),
			2.4,
		)

	def test_fully_delivered_reports_zero(self):
		self.assertEqual(
			loss_stock_entry._sre_remaining(
				_sre_row_loss("A", "WH", 3.396, delivered=3.396)
			),
			0.0,
		)

	def test_counts_transferred_and_consumed(self):
		row = _sre_row_loss("A", "WH", 5.0)
		row["transferred_qty"] = 2.0
		row["consumed_qty"] = 1.0
		self.assertEqual(loss_stock_entry._sre_remaining(row), 2.0)

	def test_accepts_a_document_not_just_a_dict(self):
		doc = SimpleNamespace(
			reserved_qty=3.0, delivered_qty=0.5, transferred_qty=0.0, consumed_qty=0.0
		)
		self.assertEqual(loss_stock_entry._sre_remaining(doc), 2.5)


class TestFindSrePrefersActive(IntegrationTestCase):
	"""_find_sre must never pick a spent reservation while an active one exists."""

	def test_prefers_active_sre_over_delivered_sibling(self):
		rows = [
			_sre_row_loss(
				"SPENT", "Waxing WO", 3.396, delivered=3.396, mop="MOP-CURRENT"
			),
			_sre_row_loss("ACTIVE", "Waxing WO", 3.400, delivered=0.0, mop="MOP-OTHER"),
		]
		got = MagicMock(
			return_value=SimpleNamespace(name="ACTIVE", warehouse="Waxing WO")
		)
		with (
			patch(f"{_LSE}._query_batch_and_qty_sres", return_value=rows),
			patch("frappe.get_doc", got),
		):
			doc, candidates = loss_stock_entry._find_sre(
				SimpleNamespace(name="EIR-1", company="C"),
				_loss_row(),
				"MWO-1",
				"employee_loss_details",
				0.143,
			)

		# Op-match would have chosen SPENT; remaining-awareness must reject it.
		got.assert_called_once_with("Stock Reservation Entry", "ACTIVE")
		self.assertEqual([c["name"] for c in candidates], ["ACTIVE"])

	def test_covering_test_uses_remaining_not_gross(self):
		"""A large-but-mostly-delivered SRE must not be treated as covering."""
		rows = [
			_sre_row_loss("BIG", "WH", 5.0, delivered=4.95),  # remaining 0.05
			_sre_row_loss("SMALL", "WH", 0.5, delivered=0.0),  # remaining 0.5
		]
		got = MagicMock(return_value=SimpleNamespace(name="SMALL", warehouse="WH"))
		with (
			patch(f"{_LSE}._query_batch_and_qty_sres", return_value=rows),
			patch("frappe.get_doc", got),
		):
			loss_stock_entry._find_sre(
				SimpleNamespace(name="EIR-1", company="C"),
				_loss_row(manufacturing_operation=None),
				"MWO-1",
				"employee_loss_details",
				0.2,
			)

		got.assert_called_once_with("Stock Reservation Entry", "SMALL")


class TestFindSreAllSpent(IntegrationTestCase):
	"""When every reservation is spent, the warehouse must come from physical stock."""

	def test_picks_warehouse_that_physically_holds_the_batch(self):
		rows = [
			# Largest reserved_qty, but the metal has left this warehouse.
			_sre_row_loss("STALE", "Tagging Transit", 3.5, delivered=3.5),
			_sre_row_loss("SPENT", "Waxing WO", 3.396, delivered=3.396),
		]
		physical = {"Tagging Transit": 0.0, "Waxing WO": 568.557}
		got = MagicMock(
			return_value=SimpleNamespace(name="SPENT", warehouse="Waxing WO")
		)
		with (
			patch(f"{_LSE}._query_batch_and_qty_sres", return_value=rows),
			patch(
				f"{_LSE}._physical_batch_qty", side_effect=lambda i, b, w: physical[w]
			),
			patch("frappe.get_doc", got),
		):
			doc, candidates = loss_stock_entry._find_sre(
				SimpleNamespace(name="EIR-1", company="C"),
				_loss_row(),
				"MWO-1",
				"employee_loss_details",
				0.143,
			)

		got.assert_called_once_with("Stock Reservation Entry", "SPENT")
		self.assertEqual([c["name"] for c in candidates], ["SPENT"])

	def test_throws_when_no_warehouse_physically_covers(self):
		rows = [_sre_row_loss("SPENT", "Waxing WO", 3.396, delivered=3.396)]
		with (
			patch(f"{_LSE}._query_batch_and_qty_sres", return_value=rows),
			patch(f"{_LSE}._physical_batch_qty", return_value=0.0),
			patch(
				f"{_LSE}._warehouses_with_physical_batch",
				return_value=[("Final Polish RM", 2.5)],
			),
			self.assertRaises(frappe.ValidationError) as ctx,
		):
			loss_stock_entry._find_sre(
				SimpleNamespace(name="EIR-1", company="C"),
				_loss_row(),
				"MWO-1",
				"employee_loss_details",
				0.143,
			)

		msg = str(ctx.exception)
		self.assertIn("already fully consumed upstream", msg)
		self.assertIn("Final Polish RM", msg)

	def test_does_not_self_heal_a_spent_reservation(self):
		"""_reserve_batch_at_physical_warehouse is for ORPHANS, not released stock."""
		rows = [_sre_row_loss("SPENT", "Waxing WO", 3.396, delivered=3.396)]
		heal = MagicMock()
		with (
			patch(f"{_LSE}._query_batch_and_qty_sres", return_value=rows),
			patch(f"{_LSE}._physical_batch_qty", return_value=500.0),
			patch(
				"frappe.get_doc",
				return_value=SimpleNamespace(name="SPENT", warehouse="Waxing WO"),
			),
			patch(
				"jewellery_erpnext.jewellery_erpnext.doctype.mop_settings.mop_eod_sync."
				"_reserve_batch_at_physical_warehouse",
				heal,
			),
		):
			loss_stock_entry._find_sre(
				SimpleNamespace(name="EIR-1", company="C"),
				_loss_row(),
				"MWO-1",
				"employee_loss_details",
				0.143,
			)

		heal.assert_not_called()


class TestValidateSreQty(IntegrationTestCase):
	"""_validate_sre_qty gates on remaining reservation, or on physical stock when spent."""

	def _eir(self):
		return SimpleNamespace(name="EIR-1")

	def test_rejects_loss_exceeding_remaining_even_when_gross_covers(self):
		sre = SimpleNamespace(
			name="SRE-1",
			warehouse="WH",
			reserved_qty=5.0,
			delivered_qty=4.95,
			transferred_qty=0.0,
			consumed_qty=0.0,
		)
		with self.assertRaises(frappe.ValidationError) as ctx:
			loss_stock_entry._validate_sre_qty(
				self._eir(),
				_loss_row(),
				sre,
				[_sre_row_loss("SRE-1", "WH", 5.0, 4.95)],
				0.2,
				"employee_loss_details",
			)
		self.assertIn("cannot be covered", str(ctx.exception))

	def test_spent_sre_passes_when_physical_stock_covers(self):
		sre = SimpleNamespace(
			name="SRE-1",
			warehouse="Waxing WO",
			reserved_qty=3.396,
			delivered_qty=3.396,
			transferred_qty=0.0,
			consumed_qty=0.0,
		)
		with patch(f"{_LSE}._physical_batch_qty", return_value=568.557):
			loss_stock_entry._validate_sre_qty(
				self._eir(), _loss_row(), sre, [], 0.143, "employee_loss_details"
			)  # must not raise

	def test_spent_sre_throws_when_physical_stock_short(self):
		sre = SimpleNamespace(
			name="SRE-1",
			warehouse="Waxing WO",
			reserved_qty=3.396,
			delivered_qty=3.396,
			transferred_qty=0.0,
			consumed_qty=0.0,
		)
		with (
			patch(f"{_LSE}._physical_batch_qty", return_value=0.05),
			self.assertRaises(frappe.ValidationError) as ctx,
		):
			loss_stock_entry._validate_sre_qty(
				self._eir(), _loss_row(), sre, [], 0.143, "employee_loss_details"
			)
		self.assertIn("exceeds the physical stock", str(ctx.exception))


class TestReduceSreSkipsSpent(IntegrationTestCase):
	"""The regression guard: never cancel/recreate a reservation that holds nothing."""

	def test_no_op_for_fully_delivered_sre(self):
		sre = MagicMock()
		sre.reserved_qty = 3.396
		sre.delivered_qty = 3.396
		sre.transferred_qty = 0.0
		sre.consumed_qty = 0.0

		loss_stock_entry._reduce_sre(
			SimpleNamespace(name="EIR-1"),
			_loss_row(),
			sre,
			0.143,
			"employee_loss_details",
		)

		sre.cancel.assert_not_called()

	def test_create_loss_stock_entries_skips_reduction_when_flagged(self):
		"""End-to-end wiring: a pending entry marked spent never reaches _reduce_sre."""
		eir = SimpleNamespace(
			name="EIR-1",
			employee_loss_details=[_loss_row()],
			manually_book_loss_details=[],
		)
		spent = {
			"row": _loss_row(),
			"table_name": "employee_loss_details",
			"qty": 0.143,
			"sre_doc": SimpleNamespace(warehouse="Waxing WO"),
			"needs_sre_reduction": False,
		}
		reduce_mock = MagicMock()
		db = MagicMock()
		db.exists.return_value = False
		with (
			patch("frappe.db", db),
			patch(f"{_LSE}._prepare_loss_row", side_effect=[spent]),
			patch(f"{_LSE}._reduce_sre", reduce_mock),
			patch(f"{_LSE}._build_combined_loss_se", return_value=MagicMock()),
		):
			loss_stock_entry.create_loss_stock_entries(eir)

		reduce_mock.assert_not_called()


class TestReduceSreBatchHandling(IntegrationTestCase):
	"""_reduce_sre must decrement only the affected batch and reset the no-copy counters."""

	def _sre(self, sb_entries, reserved):
		return SimpleNamespace(
			name="SRE-1",
			warehouse="WH",
			reserved_qty=reserved,
			delivered_qty=0.0,
			transferred_qty=0.0,
			consumed_qty=0.0,
			available_qty=reserved,
			voucher_qty=reserved,
			voucher_type="Material Request",
			voucher_no="MR-1",
			voucher_detail_no="MRI-1",
			reservation_based_on="Serial and Batch",
			sb_entries=sb_entries,
			cancel=MagicMock(),
		)

	def test_decrements_only_the_matching_batch_row(self):
		sre = self._sre([_sb("BATCH-A", 3.0), _sb("BATCH-B", 2.0)], 5.0)
		clone = SimpleNamespace(
			sb_entries=[_sb("BATCH-A", 3.0), _sb("BATCH-B", 2.0)],
			flags=SimpleNamespace(ignore_permissions=False),
			insert=MagicMock(),
			submit=MagicMock(),
		)
		with patch("frappe.copy_doc", return_value=clone):
			loss_stock_entry._reduce_sre(
				SimpleNamespace(name="EIR-1"),
				_loss_row(batch_no="BATCH-A"),
				sre,
				0.5,
				"employee_loss_details",
			)

		self.assertEqual(
			[(s.batch_no, s.qty) for s in clone.sb_entries],
			[("BATCH-A", 2.5), ("BATCH-B", 2.0)],
		)
		# ERPNext recomputes reserved_qty = sum(sb_entries.qty) on submit; agree with it.
		self.assertEqual(clone.reserved_qty, 4.5)
		# no_copy counters must not ride along onto a brand-new reservation.
		self.assertEqual(clone.delivered_qty, 0)
		self.assertEqual(clone.transferred_qty, 0)
		self.assertEqual(clone.consumed_qty, 0)
		clone.submit.assert_called_once()

	def test_throws_when_the_sre_does_not_reserve_this_batch(self):
		"""Silently no-op'ing would let ERPNext reset reserved_qty and lose the reduction."""
		sre = self._sre([_sb("BATCH-B", 2.0)], 2.0)
		with self.assertRaises(frappe.ValidationError) as ctx:
			loss_stock_entry._reduce_sre(
				SimpleNamespace(name="EIR-1"),
				_loss_row(batch_no="BATCH-A"),
				sre,
				0.5,
				"employee_loss_details",
			)
		self.assertIn("BATCH-A", str(ctx.exception))
		sre.cancel.assert_not_called()

	def test_partially_delivered_sre_is_rebased_on_remaining_not_gross(self):
		"""reserved 5 / delivered 4 nets to 1 reserved; the replacement must not re-reserve 4."""
		sre = self._sre([_sb("BATCH-A", 5.0, delivered_qty=4.0)], 5.0)
		sre.delivered_qty = 4.0
		clone = SimpleNamespace(
			sb_entries=[_sb("BATCH-A", 5.0, delivered_qty=4.0)],
			flags=SimpleNamespace(ignore_permissions=False),
			insert=MagicMock(),
			submit=MagicMock(),
		)
		with patch("frappe.copy_doc", return_value=clone):
			loss_stock_entry._reduce_sre(
				SimpleNamespace(name="EIR-1"),
				_loss_row(batch_no="BATCH-A"),
				sre,
				0.5,
				"employee_loss_details",
			)

		# remaining 1.0 - loss 0.5 = 0.5, and delivered restarts at 0.
		self.assertEqual(clone.reserved_qty, 0.5)
		self.assertEqual(clone.sb_entries[0].qty, 0.5)
		self.assertEqual(clone.sb_entries[0].delivered_qty, 0)
		self.assertEqual(clone.delivered_qty, 0)

	def test_drops_the_batch_row_when_fully_consumed(self):
		sre = self._sre([_sb("BATCH-A", 0.5), _sb("BATCH-B", 2.0)], 2.5)
		clone = SimpleNamespace(
			sb_entries=[_sb("BATCH-A", 0.5), _sb("BATCH-B", 2.0)],
			flags=SimpleNamespace(ignore_permissions=False),
			insert=MagicMock(),
			submit=MagicMock(),
		)
		with patch("frappe.copy_doc", return_value=clone):
			loss_stock_entry._reduce_sre(
				SimpleNamespace(name="EIR-1"),
				_loss_row(batch_no="BATCH-A"),
				sre,
				0.5,
				"employee_loss_details",
			)

		self.assertEqual([s.batch_no for s in clone.sb_entries], ["BATCH-B"])
		self.assertEqual(clone.reserved_qty, 2.0)


class _OperationRow(dict):
	"""Employee IR Operation stand-in: the ``get`` / ``set`` a child Document offers."""

	def set(self, key, value):
		self[key] = value


class TestReceivedGrossWtWithFinding(IntegrationTestCase):
	"""``set_received_gross_wt_with_finding``: Receive Gross Wt + Finding on every operation row."""

	def setUp(self):
		# flt(x, 3) reads the rounding method; pinned so a cold CI process cannot zero it.
		pin = patch.object(frappe, "get_system_settings", return_value="Banker's Rounding")
		pin.start()
		self.addCleanup(pin.stop)
		self.assertEqual(flt(1.0, 3), 1.0, "flt(x, 3) is zeroing -- this test cannot fail")

	def _set(self, *rows):
		doc = SimpleNamespace(employee_ir_operations=[_OperationRow(r) for r in rows])
		set_received_gross_wt_with_finding(doc)
		return [row["received_gross_wt_with_finding"] for row in doc.employee_ir_operations]

	def test_adds_both_finding_weights(self):
		self.assertEqual(
			self._set({"received_gross_wt": 10.0, "finding_wt1": 0.5, "finding_wt2": 0.25}), [10.75]
		)

	def test_without_findings_is_the_received_gross_wt(self):
		self.assertEqual(
			self._set(
				{"received_gross_wt": 4.2},
				{"received_gross_wt": 4.2, "finding_wt1": None, "finding_wt2": 0},
			),
			[4.2, 4.2],
		)

	def test_rounds_each_part_and_the_total_to_three_places(self):
		self.assertEqual(
			self._set({"received_gross_wt": 1.2345, "finding_wt1": 0.5, "finding_wt2": 0.25}), [1.984]
		)

	def test_issue_row_with_nothing_received_is_zero(self):
		self.assertEqual(self._set({"gross_wt": 5.0}), [0.0])
