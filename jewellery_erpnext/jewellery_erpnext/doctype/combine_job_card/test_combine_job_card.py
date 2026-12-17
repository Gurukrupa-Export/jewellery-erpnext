# Copyright (c) 2023, Nirali and Contributors
# See license.txt

"""Tests for Combine Job Card: validate / save / submit, time-log rules, weight totals,
the per-Job-Card split on submit, and the stock entry endpoints.

Pure-logic per the suite convention: ``setUpClass`` is neutralized, documents are
``SimpleNamespace`` fakes running the real controller methods, and every DB read/write
is patched -- no document is created. The HTML weight tables (``get_*_weight`` /
``get_totals``) are query-builder renders and are stubbed where a test drives a hook that
calls them. Stubs answer only the call they own and pass every other call through.
"""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import frappe
from frappe.exceptions import ValidationError
from frappe.tests import IntegrationTestCase

from jewellery_erpnext.jewellery_erpnext.doctype.combine_job_card import (
	combine_job_card as cjc,
)

_PASS = object()
_real_get_doc = frappe.get_doc

T0 = datetime(2026, 12, 1, 9, 0, 0)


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


class _Doc(SimpleNamespace):
	"""Fake Combine Job Card running the REAL controller methods."""

	validate = cjc.CombineJobCard.validate
	before_save = cjc.CombineJobCard.before_save
	on_submit = cjc.CombineJobCard.on_submit
	render_job_card_data = cjc.CombineJobCard.render_job_card_data
	set_in_weight_fields = cjc.CombineJobCard.set_in_weight_fields
	get_wastages = cjc.CombineJobCard.get_wastages
	validate_time_logs = cjc.CombineJobCard.validate_time_logs
	submit_job_card = cjc.CombineJobCard.submit_job_card
	get_job_cards = cjc.CombineJobCard.get_job_cards
	set_individual_in_and_out_weights = (
		cjc.CombineJobCard.set_individual_in_and_out_weights
	)

	def get(self, key, default=None):
		return getattr(self, key, default)


def _doc(**fields):
	values = {
		"operation": "Filing",
		"workstation_type": "Filing Bench",
		"production_plan": "PP-1",
		"details": [
			_Row(job_card="JC-1", for_quantity=1, work_order="WO-1"),
			_Row(job_card="JC-2", for_quantity=1, work_order="WO-2"),
		],
		"time_logs": [],
		"scrap_items": [],
		"total_in_gross_weight": 0,
		"total_out_gross_weight": 0,
		"total_metal_loss": 0,
	}
	values.update(fields)
	return _Doc(**values)


def _log(from_time, to_time, **fields):
	values = {
		"idx": 1,
		"employee": "EMP-1",
		"operation": "Filing",
		"time_in_mins": None,
	}
	values.update(fields)
	return _Row(from_time=from_time, to_time=to_time, **values)


class _Base(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def _start(self, patcher):
		mock = patcher.start()
		self.addCleanup(patcher.stop)
		return mock


# ---------------------------------------------------------------------------
# lifecycle
# ---------------------------------------------------------------------------


class TestLifecycle(_Base):
	def test_validate_renders_checks_time_logs_and_updates_job_cards(self):
		order = MagicMock()
		with patch.object(_Doc, "render_job_card_data", order.render), patch.object(
			_Doc, "validate_time_logs", order.time_logs
		), patch.object(
			_Doc, "set_individual_in_and_out_weights", order.weights
		), patch.object(_Doc, "set_wax_weight", order.wax, create=True):
			_doc().validate()
		self.assertEqual(
			[c[0] for c in order.mock_calls], ["render", "time_logs", "weights"]
		)

	def test_tree_making_also_sets_wax_weight(self):
		order = MagicMock()
		with patch.object(_Doc, "render_job_card_data"), patch.object(
			_Doc, "validate_time_logs"
		), patch.object(_Doc, "set_individual_in_and_out_weights"), patch.object(
			_Doc, "set_wax_weight", order.wax, create=True
		):
			_doc(operation="Tree Making").validate()
		order.wax.assert_called_once_with()

	def test_render_builds_every_weight_table(self):
		order = MagicMock()
		names = [
			"get_internal_in_weight",
			"get_external_in_weight",
			"get_out_weights",
			"get_wastages",
			"get_totals",
		]
		for n in names:
			self._start(patch.object(_Doc, n, getattr(order, n), create=True))
		_doc().render_job_card_data()
		self.assertEqual([c[0] for c in order.mock_calls], names)

	def test_before_save_links_each_job_card(self):
		with patch(
			"frappe.db.set_value",
			side_effect=_forwarding(
				_real_db("set_value"),
				lambda *a, **k: None if a[:1] == ("Job Card",) else _PASS,
			),
		) as set_value:
			_doc().before_save()
		self.assertEqual(
			set_value.call_args_list,
			# Both fields in one write per Job Card.
			[
				call(
					"Job Card",
					"JC-1",
					{"in_combined_job_card": True, "workstation_type": "Filing Bench"},
				),
				call(
					"Job Card",
					"JC-2",
					{"in_combined_job_card": True, "workstation_type": "Filing Bench"},
				),
			],
		)

	def test_submit_requires_in_and_out_weights_to_balance(self):
		with patch.object(_Doc, "submit_job_card") as submit:
			with self.assertRaisesRegex(ValidationError, "Should Be 0"):
				_doc(
					total_in_gross_weight=10.0, total_out_gross_weight=9.99
				).on_submit()
			submit.assert_not_called()

	def test_balanced_submit_submits_the_job_cards(self):
		with patch.object(_Doc, "submit_job_card") as submit:
			_doc(total_in_gross_weight=10.0004, total_out_gross_weight=10.0).on_submit()
		submit.assert_called_once_with()


# ---------------------------------------------------------------------------
# weights
# ---------------------------------------------------------------------------


class TestWeights(_Base):
	def test_in_and_out_totals(self):
		doc = _doc(total_in_gross_weight=99, total_out_gross_weight=99)
		doc.set_in_weight_fields(
			[{"gross_wt": 2.5}, {"gross_wt": 1.5}], "total_in_gross_weight"
		)
		doc.set_in_weight_fields([{"gross_wt": 3.0}], "total_out_gross_weight")
		self.assertEqual(
			(doc.total_in_gross_weight, doc.total_out_gross_weight), (4.0, 3.0)
		)

	def test_wastage_is_added_to_the_out_weight(self):
		doc = _doc(
			total_out_gross_weight=3.0,
			scrap_items=[{"stock_qty": 0.25}, {"stock_qty": 0.5}],
		)
		doc.get_wastages()
		self.assertEqual(
			(doc.total_metal_loss, doc.total_out_gross_weight), (0.75, 3.75)
		)


# ---------------------------------------------------------------------------
# time logs
# ---------------------------------------------------------------------------


class TestTimeLogs(_Base):
	def test_no_time_logs_is_fine(self):
		_doc().validate_time_logs()

	def test_from_after_to_blocks(self):
		doc = _doc(time_logs=[_log(datetime(2026, 12, 1, 10), T0)])
		with self.assertRaisesRegex(
			ValidationError, "From time must be less than to time"
		):
			doc.validate_time_logs()

	def test_minutes_are_computed(self):
		log = _log(T0, datetime(2026, 12, 1, 9, 30))
		_doc(time_logs=[log]).validate_time_logs()
		self.assertEqual(log.time_in_mins, 30)

	def test_next_log_must_start_after_every_job_cards_share(self):
		# 30 min per job card x 2 job cards: the first log really ends at 10:30.
		first = _log(T0, datetime(2026, 12, 1, 9, 30))
		overlapping = _log(
			datetime(2026, 12, 1, 10, 15), datetime(2026, 12, 1, 10, 45), idx=2
		)
		with self.assertRaisesRegex(ValidationError, "From time should be after"):
			_doc(time_logs=[first, overlapping]).validate_time_logs()

		later = _log(datetime(2026, 12, 1, 10, 31), datetime(2026, 12, 1, 11, 0), idx=2)
		_doc(
			time_logs=[_log(T0, datetime(2026, 12, 1, 9, 30)), later]
		).validate_time_logs()


# ---------------------------------------------------------------------------
# submit_job_card / set_individual_in_and_out_weights
# ---------------------------------------------------------------------------


class TestSubmitJobCards(_Base):
	def setUp(self):
		super().setUp()
		self.cards = {}

		def _get_doc(*args, **kwargs):
			if args[:1] == ("Job Card",):
				card = self.cards.setdefault(
					args[1],
					SimpleNamespace(
						name=args[1],
						rows={"time_logs": [], "scrap_items": []},
						save=MagicMock(),
						submit=MagicMock(),
						time_logs=[_Row(completed_qty=0), _Row(completed_qty=0)],
					),
				)
				card.append = lambda table, row, _c=card: _c.rows[table].append(row)
				return card
			return _PASS

		self._start(
			patch.object(
				frappe, "get_doc", side_effect=_forwarding(_real_get_doc, _get_doc)
			)
		)

	def test_first_job_card_keeps_the_logged_time_later_ones_are_shifted(self):
		log = _log(T0, datetime(2026, 12, 1, 9, 30), time_in_mins=30)
		_doc(time_logs=[log]).submit_job_card()
		first = self.cards["JC-1"].rows["time_logs"][0]
		second = self.cards["JC-2"].rows["time_logs"][0]
		self.assertEqual(
			(first["from_time"], first["to_time"]), (T0, datetime(2026, 12, 1, 9, 30))
		)
		self.assertEqual(
			(second["from_time"], second["to_time"]),
			(datetime(2026, 12, 1, 9, 30), datetime(2026, 12, 1, 10, 0)),
		)
		self.assertEqual((first["completed_qty"], first["employee"]), (1, "EMP-1"))

	def test_scrap_is_split_evenly_across_job_cards(self):
		scrap = _Row(
			item_code="SCRAP",
			item_name="Scrap",
			description="",
			stock_qty=0.6,
			stock_uom="Gram",
		)
		_doc(
			time_logs=[_log(T0, datetime(2026, 12, 1, 9, 30), time_in_mins=30)],
			scrap_items=[scrap],
		).submit_job_card()
		for name in ("JC-1", "JC-2"):
			self.assertAlmostEqual(
				self.cards[name].rows["scrap_items"][0]["stock_qty"], 0.3
			)

	def test_every_job_card_is_saved_and_submitted(self):
		_doc().submit_job_card()
		for name in ("JC-1", "JC-2"):
			self.cards[name].save.assert_called_once_with(ignore_permissions=True)
			self.cards[name].submit.assert_called_once_with()

	def test_individual_job_card_time_logs_complete_one_each(self):
		_doc().set_individual_in_and_out_weights()
		for name in ("JC-1", "JC-2"):
			self.assertEqual(
				[r.completed_qty for r in self.cards[name].time_logs], [1, 1]
			)
			self.cards[name].save.assert_called_once_with()


class TestGetJobCards(_Base):
	def test_needs_production_plan(self):
		with self.assertRaisesRegex(ValidationError, "production plan"):
			_doc(production_plan=None).get_job_cards()

	def test_needs_operation(self):
		with self.assertRaisesRegex(ValidationError, "operation"):
			_doc(operation=None).get_job_cards()


# ---------------------------------------------------------------------------
# stock entry endpoints
# ---------------------------------------------------------------------------


class TestStockEntryEndpoints(_Base):
	def setUp(self):
		super().setUp()
		self.job_cards = {
			"JC-1": SimpleNamespace(
				get=lambda k, d=None: ["row"] if k == "items" else d
			),
			"JC-2": SimpleNamespace(get=lambda k, d=None: [] if k == "items" else d),
			"JC-3": SimpleNamespace(
				get=lambda k, d=None: ["row"] if k == "items" else d
			),
		}
		self.stock_entries = {"SE-1": MagicMock(), "SE-2": MagicMock()}
		self.stock_entries["SE-2"].submit.side_effect = RuntimeError("negative stock")

		def _get_doc(*args, **kwargs):
			if args[:1] == ("Job Card",):
				return self.job_cards[args[1]]
			if args[:1] == ("Stock Entry",):
				return self.stock_entries[args[1]]
			return _PASS

		self._start(
			patch.object(
				frappe, "get_doc", side_effect=_forwarding(_real_get_doc, _get_doc)
			)
		)
		self.set_value = self._start(
			patch(
				"frappe.db.set_value",
				side_effect=_forwarding(
					_real_db("set_value"),
					lambda *a, **k: None
					if a[:1] == ("Combine Job Card Detail",)
					else _PASS,
				),
			)
		)
		self.log_error = self._start(patch.object(frappe, "log_error"))
		# The row-ownership guard reads the real Combine Job Card Detail; these rows are fakes.
		self.check_write = self._start(
			patch.object(cjc, "_check_combine_job_card_write")
		)

	def test_create_stock_entry_skips_cards_without_items_and_logs_failures(self):
		made = {"JC-1": SimpleNamespace(name="SE-NEW-1", save=MagicMock())}

		def _make(name):
			if name in made:
				return made[name]
			raise RuntimeError("no BOM")

		with patch.object(cjc, "make_stock_entry", side_effect=_make) as make:
			created = cjc.create_stock_entry(
				'[["JC-1", "D-1"], ["JC-2", "D-2"], ["JC-3", "D-3"]]'
			)
		self.assertEqual(created, ["SE-NEW-1"])
		self.assertEqual([c.args[0] for c in make.call_args_list], ["JC-1", "JC-3"])
		self.set_value.assert_called_once_with(
			"Combine Job Card Detail", "D-1", "stock_entry", "SE-NEW-1"
		)
		self.log_error.assert_called_once()
		# Every row that is acted on is checked; JC-2 has no items and is skipped first.
		self.assertEqual(
			[c.args[0] for c in self.check_write.call_args_list], ["D-1", "D-3"]
		)

	def test_submit_stock_entry_returns_the_failures(self):
		failed = cjc.submit_stock_entry('[["SE-1", "D-1"], ["SE-2", "D-2"]]')
		self.assertEqual(failed, ["SE-2"])
		self.stock_entries["SE-1"].submit.assert_called_once_with()
		self.set_value.assert_called_once_with(
			"Combine Job Card Detail", "D-1", "submitted", 1
		)
		self.log_error.assert_called_once()
		self.assertEqual(
			[c.args[0] for c in self.check_write.call_args_list], ["D-1", "D-2"]
		)
