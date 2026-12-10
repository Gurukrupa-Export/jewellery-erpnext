# Copyright (c) 2023, Nirali and Contributors
# See license.txt

"""Tests for QC: validate, reading evaluation, submit/force-approve, and
``receive_gross_wt_from_qc``.

Pure-logic per the suite convention: ``setUpClass`` is neutralized, documents are
``SimpleNamespace`` fakes running the real controller methods, and every DB read/write
is patched -- no document is created. Stubs answer only the call they own and pass every
other call to the real function unchanged.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.exceptions import ValidationError
from frappe.tests import IntegrationTestCase

from jewellery_erpnext.jewellery_erpnext.doctype.qc import qc

_PASS = object()
_real_get_doc = frappe.get_doc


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
	def get(self, key, default=None):
		return getattr(self, key, default)

	def update(self, values):
		for key, value in values.items():
			setattr(self, key, value)

	def db_set(self, field, value):
		setattr(self, field, value)


def _reading(**fields):
	values = {
		"idx": 1,
		"name": "R-1",
		"status": None,
		"manual_inspection": 0,
		"formula_based_criteria": 0,
		"acceptance_formula": None,
		"numeric": 0,
		"value": None,
		"reading_value": None,
		"min_value": None,
		"max_value": None,
	}
	values.update({f"reading_{i}": None for i in range(1, 11)})
	values.update(fields)
	return _Row(**values)


class _QC(SimpleNamespace):
	"""Fake QC running the REAL controller methods."""

	after_insert = qc.QC.after_insert
	on_submit = qc.QC.on_submit
	validate = qc.QC.validate
	force_approve = qc.QC.force_approve
	get_specification_details = qc.QC.get_specification_details
	inspect_and_set_status = qc.QC.inspect_and_set_status
	set_status_based_on_acceptance_values = qc.QC.set_status_based_on_acceptance_values
	min_max_criteria_passed = qc.QC.min_max_criteria_passed
	set_status_based_on_acceptance_formula = (
		qc.QC.set_status_based_on_acceptance_formula
	)
	get_formula_evaluation_data = qc.QC.get_formula_evaluation_data
	calculate_mean = qc.QC.calculate_mean

	def has_value_changed(self, field):
		return field in self._changed

	def set(self, field, value):
		setattr(self, field, value)

	def append(self, field, value):
		row = _Row(**value)
		getattr(self, field).append(row)
		return row

	def db_set(self, field, value):
		setattr(self, field, value)


def _qc(**fields):
	values = {
		"name": "QC-0001",
		"manufacturing_operation": "MOP-0001",
		"status": "Pending",
		"readings": [],
		"manual_inspection": 0,
		"quality_inspection_template": "Casting QC",
		"duplicate_qc": None,
		"start_time": "2026-12-01 09:00:00",
		"finish_time": None,
		"time_taken": None,
		"gross_wt": 10.0,
		"received_gross_wt": 9.9,
		"allowed_loss_percentage": 1.0,
		"allowed_diamond_loss": 0,
		"allowed_gemstone_loss": 0,
		"_changed": set(),
	}
	values.update(fields)
	doc = _QC(**values)
	doc.save = MagicMock()
	return doc


class _Base(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def setUp(self):
		super().setUp()
		self.msgprint = self._start(patch.object(frappe, "msgprint"))

	def _start(self, patcher):
		mock = patcher.start()
		self.addCleanup(patcher.stop)
		return mock


# ---------------------------------------------------------------------------
# after_insert / on_submit
# ---------------------------------------------------------------------------


class TestSubmit(_Base):
	def setUp(self):
		super().setUp()
		self.pending_qc = None
		self.set_value = self._start(
			patch(
				"frappe.db.set_value",
				side_effect=_forwarding(
					_real_db("set_value"),
					lambda *a, **k: None
					if a[:1] in (("QC",), ("Manufacturing Operation",))
					else _PASS,
				),
			)
		)
		self.get_value = self._start(
			patch(
				"frappe.db.get_value",
				side_effect=_forwarding(
					_real_db("get_value"),
					lambda *a, **k: self.pending_qc if a[:1] == ("QC",) else _PASS,
				),
			)
		)

	def _mop_status(self):
		return [
			c.args[2]["status"]
			for c in self.set_value.call_args_list
			if c.args[:1] == ("Manufacturing Operation",)
		]

	def test_after_insert_marks_the_operation_qc_pending(self):
		_qc().after_insert()
		self.assertEqual(self._mop_status(), ["QC Pending"])

	def test_pending_status_cannot_be_submitted(self):
		with self.assertRaisesRegex(ValidationError, "Accepted or Rejected"):
			_qc(status="Pending").on_submit()

	def test_reading_without_status_cannot_be_submitted(self):
		doc = _qc(
			status="Accepted", readings=[_reading(status="Accepted"), _reading(idx=2)]
		)
		with self.assertRaisesRegex(ValidationError, "Accepted or Rejected"):
			doc.on_submit()

	def test_accepted_with_no_other_pending_qc_completes_the_operation(self):
		_qc(status="Accepted", readings=[_reading(status="Accepted")]).on_submit()
		self.assertEqual(self._mop_status(), ["QC Completed"])

	def test_accepted_with_another_pending_qc_keeps_the_operation_pending(self):
		self.pending_qc = "QC-0002"
		_qc(status="Accepted", readings=[_reading(status="Accepted")]).on_submit()
		self.assertEqual(self._mop_status(), ["QC Pending"])

	def test_force_approved_counts_as_accepted(self):
		_qc(
			status="Force Approved", readings=[_reading(status="Force Approved")]
		).on_submit()
		self.assertEqual(self._mop_status(), ["QC Completed"])

	def test_rejected_raises_a_pending_duplicate_and_returns_the_operation_to_wip(self):
		duplicate = SimpleNamespace(name="QC-0002", previous_qc=None, save=MagicMock())
		self._start(
			patch.object(
				frappe,
				"get_doc",
				side_effect=_forwarding(
					_real_get_doc,
					lambda *a, **k: SimpleNamespace(name="QC-0001")
					if a[:1] == ("QC",)
					else _PASS,
				),
			)
		)
		self._start(patch.object(frappe, "copy_doc", return_value=duplicate))
		doc = _qc(status="Rejected", readings=[_reading(status="Rejected")])
		doc.on_submit()
		self.assertEqual(duplicate.previous_qc, "QC-0001")
		duplicate.save.assert_called_once()
		self.set_value.assert_any_call("QC", "QC-0002", "status", "Pending")
		self.assertEqual(doc.duplicate_qc, "QC-0002")
		doc.save.assert_called_once()
		self.assertEqual(self._mop_status(), ["WIP"])


class TestForceApprove(_Base):
	def test_rejected_readings_are_force_approved_and_the_qc_submitted(self):
		doc = _qc(
			status="Rejected",
			readings=[_reading(status="Rejected"), _reading(idx=2, status="Accepted")],
		)
		with patch.object(_QC, "on_submit") as on_submit:
			doc.force_approve()
		self.assertEqual(doc.status, "Force Approved")
		self.assertEqual(
			[r.status for r in doc.readings], ["Force Approved", "Accepted"]
		)
		on_submit.assert_called_once_with()

	def test_force_approval_cascades_to_the_duplicate_qc(self):
		duplicate = MagicMock()
		with patch.object(_QC, "on_submit"), patch.object(
			frappe,
			"get_doc",
			side_effect=_forwarding(
				_real_get_doc,
				lambda *a, **k: duplicate if a[:2] == ("QC", "QC-0002") else _PASS,
			),
		):
			_qc(duplicate_qc="QC-0002").force_approve()
		duplicate.force_approve.assert_called_once_with()


# ---------------------------------------------------------------------------
# validate
# ---------------------------------------------------------------------------


class TestValidate(_Base):
	def test_force_approved_status_cannot_be_chosen(self):
		with self.assertRaisesRegex(ValidationError, "Force Approved"):
			_qc(status="Force Approved", readings=[_reading()]).validate()

	def test_force_approved_reading_cannot_be_chosen(self):
		with self.assertRaisesRegex(ValidationError, "Force Approved"):
			_qc(readings=[_reading(status="Force Approved")]).validate()

	def test_no_readings_loads_the_template(self):
		doc = _qc(readings=[])
		with patch.object(_QC, "get_specification_details") as spec, patch.object(
			_QC, "inspect_and_set_status"
		) as inspect:
			doc.validate()
		spec.assert_called_once_with()
		inspect.assert_not_called()

	def test_readings_are_inspected(self):
		doc = _qc(readings=[_reading()])
		with patch.object(_QC, "get_specification_details") as spec, patch.object(
			_QC, "inspect_and_set_status"
		) as inspect:
			doc.validate()
		inspect.assert_called_once_with()
		spec.assert_not_called()

	def test_finish_time_is_stamped_when_status_turns_final(self):
		doc = _qc(status="Accepted", readings=[_reading()], _changed={"status"})
		with patch.object(_QC, "inspect_and_set_status"), patch.object(
			qc, "now", return_value="2026-12-01 10:30:00"
		), patch.object(qc, "time_diff", return_value="1:30:00") as time_diff:
			doc.validate()
		self.assertEqual(
			(doc.finish_time, doc.time_taken), ("2026-12-01 10:30:00", "1:30:00")
		)
		time_diff.assert_called_once_with("2026-12-01 10:30:00", "2026-12-01 09:00:00")

	def test_finish_time_is_not_stamped_when_status_is_unchanged(self):
		doc = _qc(status="Accepted", readings=[_reading()])
		with patch.object(_QC, "inspect_and_set_status"):
			doc.validate()
		self.assertIsNone(doc.finish_time)


class TestSpecificationDetails(_Base):
	def test_no_template_leaves_readings_alone(self):
		doc = _qc(quality_inspection_template=None, readings=["KEEP"])
		doc.get_specification_details()
		self.assertEqual(doc.readings, ["KEEP"])

	def test_template_parameters_become_manual_readings(self):
		params = [
			{"specification": "Gross Weight", "numeric": 1},
			{"specification": "Finish", "numeric": 0},
		]
		doc = _qc(readings=["STALE"])
		with patch.object(qc, "get_template_details", return_value=params) as details:
			doc.get_specification_details()
		details.assert_called_once_with("Casting QC")
		self.assertEqual(
			[(r.specification, r.numeric, r.manual_inspection) for r in doc.readings],
			[("Gross Weight", 1, 1), ("Finish", 0, 1)],
		)


# ---------------------------------------------------------------------------
# reading evaluation
# ---------------------------------------------------------------------------


class TestReadingEvaluation(_Base):
	def test_text_reading_matching_the_value_is_accepted(self):
		reading = _reading(reading_value="OK", value="OK")
		doc = _qc(readings=[reading])
		doc.inspect_and_set_status()
		self.assertEqual((reading.status, doc.status), ("Accepted", "Accepted"))

	def test_text_reading_not_matching_is_rejected(self):
		reading = _reading(reading_value="Scratch", value="OK")
		doc = _qc(readings=[reading])
		doc.inspect_and_set_status()
		self.assertEqual((reading.status, doc.status), ("Rejected", "Rejected"))

	def test_numeric_readings_within_range_are_accepted_and_blanks_ignored(self):
		reading = _reading(
			numeric=1,
			min_value=9.5,
			max_value=10.5,
			reading_1="9.8",
			reading_2="  ",
			reading_3="10.5",
		)
		_qc(readings=[reading]).inspect_and_set_status()
		self.assertEqual(reading.status, "Accepted")

	def test_numeric_reading_out_of_range_is_rejected(self):
		reading = _reading(
			numeric=1, min_value=9.5, max_value=10.5, reading_1="9.8", reading_2="11"
		)
		_qc(readings=[reading]).inspect_and_set_status()
		self.assertEqual(reading.status, "Rejected")

	def test_manual_reading_status_is_not_recomputed(self):
		reading = _reading(
			manual_inspection=1, status="Accepted", reading_value="X", value="OK"
		)
		_qc(readings=[reading]).inspect_and_set_status()
		self.assertEqual(reading.status, "Accepted")

	def test_one_rejected_reading_rejects_the_qc(self):
		readings = [
			_reading(reading_value="OK", value="OK"),
			_reading(idx=2, reading_value="Bad", value="OK"),
			_reading(idx=3, reading_value="OK", value="OK"),
		]
		doc = _qc(readings=readings)
		doc.inspect_and_set_status()
		self.assertEqual(doc.status, "Rejected")

	def test_manual_qc_status_is_not_overwritten(self):
		doc = _qc(
			manual_inspection=1,
			status="Pending",
			readings=[_reading(reading_value="Bad", value="OK")],
		)
		doc.inspect_and_set_status()
		self.assertEqual(doc.status, "Pending")

	def test_formula_true_accepts_false_rejects(self):
		passing = _reading(
			formula_based_criteria=1,
			acceptance_formula="mean >= 9.5",
			numeric=1,
			reading_1="10",
		)
		failing = _reading(
			idx=2,
			formula_based_criteria=1,
			acceptance_formula="mean >= 9.5",
			numeric=1,
			reading_1="9",
		)
		_qc(readings=[passing, failing]).inspect_and_set_status()
		self.assertEqual((passing.status, failing.status), ("Accepted", "Rejected"))

	def test_formula_can_use_the_qc_weights(self):
		reading = _reading(
			formula_based_criteria=1,
			numeric=1,
			acceptance_formula="(gross_wt - received_gross_wt) * 100 / gross_wt <= allowed_loss_percentage",
		)
		_qc(readings=[reading]).inspect_and_set_status()
		self.assertEqual(reading.status, "Accepted")

	def test_missing_formula_blocks(self):
		with self.assertRaisesRegex(ValidationError, "Formula is required"):
			_qc(readings=[_reading(formula_based_criteria=1)]).inspect_and_set_status()

	def test_unknown_field_in_formula_blocks(self):
		reading = _reading(
			formula_based_criteria=1, acceptance_formula="no_such_field > 1"
		)
		with self.assertRaisesRegex(ValidationError, "not a valid reading field"):
			_qc(readings=[reading]).inspect_and_set_status()

	def test_mean_ignores_blank_readings(self):
		reading = _reading(reading_1="2", reading_2=" ", reading_3="4", reading_4=None)
		self.assertEqual(_qc().calculate_mean(reading), 3)
		self.assertEqual(_qc().calculate_mean(_reading()), 0)


# ---------------------------------------------------------------------------
# receive_gross_wt_from_qc
# ---------------------------------------------------------------------------


class TestReceiveGrossWeightFromQC(_Base):
	def setUp(self):
		super().setUp()
		self.db = self._start(patch.object(qc, "db"))
		self.qcs = {
			"QC-1": SimpleNamespace(employee_loss_details=["old"], save=MagicMock()),
			"QC-2": SimpleNamespace(employee_loss_details=["old"], save=MagicMock()),
		}
		self.eir = SimpleNamespace(
			employee_ir_operations=[SimpleNamespace(received_gross_wt=None)],
			employee_loss_details=["old"],
			save=MagicMock(),
			book_metal_loss=MagicMock(),
		)

		def _append(table, row):
			r = _Row(**row)
			getattr(self.eir, table).append(r)
			return r

		self.eir.append = _append

		def _get_doc(*args, **kwargs):
			if args[:1] == ("QC",):
				return self.qcs[args[1]]
			if args[:1] == ("Employee IR",):
				return self.eir
			return _PASS

		self._start(
			patch.object(
				frappe, "get_doc", side_effect=_forwarding(_real_get_doc, _get_doc)
			)
		)
		self.get_list = self._start(
			patch.object(
				frappe, "get_list", return_value=[{"name": "QC-1"}, {"name": "QC-2"}]
			)
		)
		self.set_value = self._start(
			patch(
				"frappe.db.set_value",
				side_effect=_forwarding(
					_real_db("set_value"),
					lambda *a, **k: None if a[:1] == ("QC",) else _PASS,
				),
			)
		)
		# The received weight goes through the bulk helper (one UPDATE, per-name cache
		# clears), not frappe.db.set_value.
		self.set_value_for_names = self._start(patch.object(qc, "set_value_for_names"))

	def _run(self, g_wt, r_gwt):
		return qc.receive_gross_wt_from_qc(
			"QC-1", "MWO-1", "MOP-1", "EIR-1", g_wt, r_gwt
		)

	def test_received_weight_is_stamped_on_every_qc_of_the_operation(self):
		self._run("10", "10")
		self.get_list.assert_called_once_with(
			"QC",
			fields=["name"],
			filters={
				"manufacturing_work_order": "MWO-1",
				"manufacturing_operation": "MOP-1",
			},
		)
		# One UPDATE for every QC of the operation (same value).
		self.set_value_for_names.assert_called_once_with(
			"QC", ["QC-1", "QC-2"], {"received_gross_wt": "10"}
		)
		self.assertNotIn(
			"received_gross_wt",
			[c.args[2] for c in self.set_value.call_args_list if len(c.args) > 2],
		)

	def test_equal_weights_clear_the_loss_tables(self):
		self._run("10", "10")
		for qc_doc in self.qcs.values():
			self.assertEqual(qc_doc.employee_loss_details, [])
			qc_doc.save.assert_called_once()
		self.assertEqual(self.eir.employee_loss_details, [])
		self.assertEqual(self.eir.employee_ir_operations[0].received_gross_wt, "10")
		self.eir.book_metal_loss.assert_not_called()
		self.db.commit.assert_called_once()

	def test_weight_difference_books_loss_and_copies_it_everywhere(self):
		loss = [
			{
				"item_code": "M-G-22KT",
				"qty": 0.1,
				"stock_uom": "Gram",
				"manufacturing_work_order": "MWO-1",
				"proportionally_loss": 0.1,
				"received_gross_weight": 9.9,
				"main_slip_consumption": 0,
			}
		]
		self.eir.book_metal_loss.return_value = (loss, None)
		qc_rows = {name: [] for name in self.qcs}
		for name, qc_doc in self.qcs.items():
			qc_doc.append = (
				lambda table, row, _n=name: qc_rows[_n].append(_Row(**row))
				or qc_rows[_n][-1]
			)

		result = self._run("10", "9.9")

		self.assertEqual(result, loss)
		self.eir.book_metal_loss.assert_called_once_with(
			mwo="MWO-1", opt="MOP-1", gwt="10", r_gwt="9.9"
		)
		self.assertEqual(
			[
				(r.item_code, r.net_weight, r.proportionally_loss)
				for r in self.eir.employee_loss_details
			],
			[("M-G-22KT", 0.1, 0.1)],
		)
		self.eir.save.assert_called_once()
		for name, qc_doc in self.qcs.items():
			self.assertEqual([r.item_code for r in qc_rows[name]], ["M-G-22KT"])
			qc_doc.save.assert_called_once()

	def test_failure_rolls_back_and_reports(self):
		self.eir.save.side_effect = RuntimeError("lock wait timeout")
		with self.assertRaisesRegex(ValidationError, "lock wait timeout"):
			self._run("10", "10")
		self.db.rollback.assert_called_once()
		self.db.commit.assert_not_called()
