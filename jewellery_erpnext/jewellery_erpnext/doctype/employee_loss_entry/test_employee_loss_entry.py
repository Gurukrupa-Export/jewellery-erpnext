# Copyright (c) 2026, Nirali and Contributors
# See license.txt

"""Tests for Employee Loss Entry: validate, the submit/cancel lifecycle, and the
"Process Loss" Repack Stock Entry it books.

Pure-logic per the suite convention: ``setUpClass`` is neutralized, documents are
``SimpleNamespace`` fakes that borrow the real controller methods, and every DB read is
patched. No document is created. The warehouse / loss-item resolvers are covered in
``tests/test_employee_ir_loss_baseline.py::TestResolvers``.

Stubs answer only the call they own and pass everything else to the real function
unchanged: Frappe loads DocType meta through ``frappe.db.get_value(filters=...)`` and
translations through ``frappe.get_all``, so a fake that swallowed those would make the
tests depend on cache state.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import frappe
from frappe.exceptions import ValidationError
from frappe.tests import IntegrationTestCase
from frappe.utils import flt

from jewellery_erpnext.jewellery_erpnext.doctype.employee_loss_entry import (
	employee_loss_entry as ele,
)

LOCK_ORDER = "jewellery_erpnext.jewellery_erpnext.lock_order"
LEDGER = (
	"jewellery_erpnext.jewellery_erpnext.customization.stock.batch_valuation_ledger"
)
TRACKING = "jewellery_erpnext.jewellery_erpnext.doc_events.warehouse_tracking"

MSL = "EMP-0001 RM - GK"
SCRAP = "Casting Scrap - GK"
METAL = "M-G-18KT-75.4-Y"
METAL_LOSS = "ML-G-18KT-75.4-Y"
FINDING = "F-G-18KT-75.4-Y"
FINDING_LOSS = "FL-G-18KT-75.4-Y"

_PASS = object()
_real_get_doc = frappe.get_doc
_real_new_doc = frappe.new_doc
_real_get_cached_value = frappe.get_cached_value
_real_get_system_settings = frappe.get_system_settings


def _real_db(method):
	"""The Database class method itself: frappe.db.<method> is the patched attribute."""

	def run(*args, **kwargs):
		return getattr(type(frappe.local.db), method)(frappe.local.db, *args, **kwargs)

	return run


def _forwarding(real, answer):
	"""side_effect: ``answer(*args, **kwargs)``, or the real call, unchanged, when the
	answer is ``_PASS``."""

	def fake(*args, **kwargs):
		out = answer(*args, **kwargs)
		return real(*args, **kwargs) if out is _PASS else out

	return fake


def _system_settings(key=None, *args, **kwargs):
	# Pinned so flt(x, precision) rounds deterministically even on a cold process,
	# where the real lookup can fail inside flt() and silently return 0.0.
	if key == "rounding_method":
		return "Banker's Rounding"
	if key == "time_zone":
		return "Asia/Kolkata"
	return _real_get_system_settings(key, *args, **kwargs)


class _Doc(SimpleNamespace):
	"""Fake Employee Loss Entry that runs the REAL controller methods."""

	validate = ele.EmployeeLossEntry.validate
	_validate_items = ele.EmployeeLossEntry._validate_items
	on_submit = ele.EmployeeLossEntry.on_submit
	on_cancel = ele.EmployeeLossEntry.on_cancel


def _row(item_code=METAL, qty=5.0, batch_no=None, idx=1):
	return SimpleNamespace(item_code=item_code, qty=qty, batch_no=batch_no, idx=idx)


def _doc(**fields):
	values = {
		"name": "EMP-LOSS-00001",
		"company": "GK",
		"branch": "Main",
		"department": "Casting - GK",
		"manufacturer": "Shubh",
		"employee": "EMP-0001",
		"posting_date": "2026-07-10",
		"posting_time": "10:00:00",
		"msl_warehouse": MSL,
		"scrap_warehouse": SCRAP,
		"stock_entry": None,
		"items": [_row()],
	}
	values.update(fields)
	doc = _Doc(**values)
	doc.db_set = MagicMock()
	return doc


class _FakeSE:
	"""Captures the Stock Entry payload the builder constructs."""

	def __init__(self, payload):
		self.payload = payload
		self.items = []
		self.name = "SE-LOSS-0001"
		self.flags = SimpleNamespace()
		self.saved = False
		self.submitted = False

	def append(self, table, row):
		assert table == "items", table
		self.items.append(row)

	def save(self):
		self.saved = True

	def submit(self):
		assert self.saved, "submitted before save"
		self.submitted = True


class _Base(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def setUp(self):
		super().setUp()
		self._start(patch.object(ele, "_loss_precision", return_value=3))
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
	def setUp(self):
		super().setUp()
		self.msl = self._start(
			patch.object(ele, "_resolve_msl_warehouse", return_value=MSL)
		)
		self.scrap = self._start(
			patch.object(ele, "_resolve_scrap_warehouse", return_value=SCRAP)
		)
		self.get_value = self._start(
			patch(
				"frappe.db.get_value",
				side_effect=_forwarding(
					_real_db("get_value"),
					lambda *a, **k: "Dept Mfr"
					if a[:1] == ("Department",) and len(a) >= 3
					else _PASS,
				),
			)
		)

	def _department_lookups(self):
		return [
			c for c in self.get_value.call_args_list if c.args[:1] == ("Department",)
		]

	def test_blank_posting_date_and_time_are_filled(self):
		doc = _doc(posting_date=None, posting_time=None)
		with patch.object(ele, "today", return_value="2026-12-01"), patch.object(
			ele, "nowtime", return_value="09:30:00"
		):
			doc.validate()
		self.assertEqual(
			(doc.posting_date, doc.posting_time), ("2026-12-01", "09:30:00")
		)

	def test_given_posting_date_and_time_are_kept(self):
		doc = _doc()
		with patch.object(ele, "today", return_value="2026-12-01"), patch.object(
			ele, "nowtime", return_value="09:30:00"
		):
			doc.validate()
		self.assertEqual(
			(doc.posting_date, doc.posting_time), ("2026-07-10", "10:00:00")
		)

	def test_warehouses_come_from_the_resolvers(self):
		doc = _doc(msl_warehouse="stale", scrap_warehouse="stale")
		doc.validate()
		self.assertEqual((doc.msl_warehouse, doc.scrap_warehouse), (MSL, SCRAP))
		self.msl.assert_called_once_with(doc)
		self.scrap.assert_called_once_with(doc)

	def test_blank_manufacturer_falls_back_to_the_department(self):
		doc = _doc(manufacturer=None)
		doc.validate()
		self.assertEqual(doc.manufacturer, "Dept Mfr")
		self.assertEqual(
			self._department_lookups(),
			[call("Department", "Casting - GK", "manufacturer")],
		)

	def test_set_manufacturer_is_kept_and_not_looked_up(self):
		doc = _doc(manufacturer="Shubh")
		doc.validate()
		self.assertEqual(doc.manufacturer, "Shubh")
		self.assertEqual(self._department_lookups(), [])

	def test_no_items_blocks(self):
		with self.assertRaisesRegex(ValidationError, "at least one loss item"):
			_doc(items=[]).validate()

	def test_zero_qty_row_blocks_naming_the_row(self):
		doc = _doc(items=[_row(idx=1), _row(qty=0, idx=2)])
		with self.assertRaisesRegex(ValidationError, "Row 2"):
			doc.validate()

	def test_negative_qty_row_blocks(self):
		with self.assertRaises(ValidationError):
			_doc(items=[_row(qty=-0.5)]).validate()

	def test_qty_that_rounds_to_zero_blocks(self):
		with self.assertRaises(ValidationError):
			_doc(items=[_row(qty=0.0004)]).validate()


# ---------------------------------------------------------------------------
# submit / cancel lifecycle
# ---------------------------------------------------------------------------


class TestLifecycle(_Base):
	def test_submit_books_the_entry_then_refreshes_tracking(self):
		doc = _doc()
		order = MagicMock()
		with patch.object(
			ele, "make_employee_loss_stock_entry", side_effect=order.book
		), patch.object(ele, "_refresh_msl_tracking", side_effect=order.refresh):
			doc.on_submit()
		self.assertEqual(order.mock_calls, [call.book(doc), call.refresh(MSL)])

	def test_cancel_cancels_the_entry_then_refreshes_tracking(self):
		doc = _doc()
		order = MagicMock()
		with patch.object(
			ele, "cancel_employee_loss_stock_entries", side_effect=order.cancel
		), patch.object(ele, "_refresh_msl_tracking", side_effect=order.refresh):
			doc.on_cancel()
		self.assertEqual(order.mock_calls, [call.cancel(doc), call.refresh(MSL)])


# ---------------------------------------------------------------------------
# make_employee_loss_stock_entry
# ---------------------------------------------------------------------------

LOSS_ITEMS = {METAL: METAL_LOSS, FINDING: FINDING_LOSS}


class TestBuildLossStockEntry(_Base):
	def setUp(self):
		super().setUp()
		self.live_ses = set()
		self.built = []
		self.order = MagicMock()

		def _get_doc(*args, **kwargs):
			if (
				args
				and isinstance(args[0], dict)
				and args[0].get("doctype") == "Stock Entry"
			):
				se = _FakeSE(args[0])
				self.built.append(se)
				return se
			return _PASS

		def _exists(*args, **kwargs):
			if args[:1] == ("Stock Entry",) and isinstance(args[1], dict):
				return args[1]["name"] in self.live_ses
			return _PASS

		def _new_doc(*args, **kwargs):
			if args[:1] == ("Stock Entry",):
				return SimpleNamespace(company=None, stock_entry_type=None)
			return _PASS

		self._start(
			patch.object(
				frappe, "get_doc", side_effect=_forwarding(_real_get_doc, _get_doc)
			)
		)
		self.exists = self._start(
			patch(
				"frappe.db.exists", side_effect=_forwarding(_real_db("exists"), _exists)
			)
		)
		self._start(
			patch.object(
				frappe, "new_doc", side_effect=_forwarding(_real_new_doc, _new_doc)
			)
		)
		self.preallocate = self._start(
			patch(
				f"{LOCK_ORDER}.preallocate_series_for_docs",
				side_effect=self.order.preallocate,
			)
		)
		self.lock_bins = self._start(
			patch(f"{LOCK_ORDER}.lock_bins", side_effect=self.order.lock_bins)
		)
		self.loss_item = self._start(
			patch.object(
				ele,
				"_resolve_loss_item",
				side_effect=lambda doc, item: LOSS_ITEMS[item],
			)
		)
		self.fifo = self._start(
			patch.object(
				ele,
				"_fifo_batches",
				side_effect=lambda doc, item, wh, qty: [
					frappe._dict(batch_no=f"{item}-B1", qty=qty)
				],
			)
		)

	def _build(self, doc):
		ele.make_employee_loss_stock_entry(doc)
		self.assertLessEqual(len(self.built), 1, "more than one Stock Entry built")
		return self.built[0] if self.built else None

	@staticmethod
	def _consume(se):
		return [r for r in se.items if r.get("s_warehouse")]

	@staticmethod
	def _produce(se):
		return [r for r in se.items if r.get("t_warehouse")]

	def test_existing_live_entry_is_not_rebuilt(self):
		self.live_ses.add("SE-EXISTING")
		doc = _doc(stock_entry="SE-EXISTING")
		self.assertIsNone(self._build(doc))
		self.lock_bins.assert_not_called()
		doc.db_set.assert_not_called()

	def test_link_to_a_cancelled_entry_builds_a_new_one(self):
		doc = _doc(stock_entry="SE-CANCELLED")  # not in live_ses: docstatus 2
		se = self._build(doc)
		self.assertIsNotNone(se)
		doc.db_set.assert_called_once_with("stock_entry", "SE-LOSS-0001")

	def test_header(self):
		se = self._build(_doc())
		self.assertEqual(
			se.payload,
			{
				"doctype": "Stock Entry",
				"stock_entry_type": "Process Loss",
				"purpose": "Repack",
				"company": "GK",
				"branch": "Main",
				"department": "Casting - GK",
				"manufacturer": "Shubh",
				"inventory_type": "Regular Stock",
				"posting_date": "2026-07-10",
				"posting_time": "10:00:00",
				"set_posting_time": 1,
				"auto_created": 1,
			},
		)
		self.assertTrue(se.flags.ignore_permissions)

	def test_consume_and_produce_rows(self):
		se = self._build(_doc())
		self.assertEqual(
			self._consume(se),
			[
				{
					"item_code": METAL,
					"qty": 5.0,
					"s_warehouse": MSL,
					"batch_no": f"{METAL}-B1",
					"inventory_type": "Regular Stock",
					"department": "Casting - GK",
					"employee": "EMP-0001",
					"manufacturer": "Shubh",
					"use_serial_batch_fields": 1,
				}
			],
		)
		self.assertEqual(
			self._produce(se),
			[
				{
					"item_code": METAL_LOSS,
					"qty": 5.0,
					"t_warehouse": SCRAP,
					"is_finished_item": 1,
					"set_basic_rate_manually": 1,
					"inventory_type": "Regular Stock",
					"department": "Casting - GK",
					"employee": "EMP-0001",
					"manufacturer": "Shubh",
					"use_serial_batch_fields": 1,
				}
			],
		)
		self.assertNotIn("batch_no", self._produce(se)[0], "loss batch must be minted")

	def test_row_batch_is_used_without_fifo(self):
		se = self._build(_doc(items=[_row(batch_no="CHOSEN-BATCH")]))
		self.fifo.assert_not_called()
		self.assertEqual([r["batch_no"] for r in self._consume(se)], ["CHOSEN-BATCH"])

	def test_fifo_split_gives_one_consume_row_per_batch_and_one_produce_row(self):
		self.fifo.side_effect = lambda doc, item, wh, qty: [
			frappe._dict(batch_no="B-OLD", qty=3.0),
			frappe._dict(batch_no="B-NEW", qty=2.0),
		]
		se = self._build(_doc())
		self.fifo.assert_called_once()
		self.assertEqual(self.fifo.call_args.args[1:], (METAL, MSL, 5.0))
		self.assertEqual(
			[(r["batch_no"], r["qty"]) for r in self._consume(se)],
			[("B-OLD", 3.0), ("B-NEW", 2.0)],
		)
		self.assertEqual(
			[(r["item_code"], r["qty"]) for r in self._produce(se)], [(METAL_LOSS, 5.0)]
		)

	def test_rows_are_consumed_in_lock_key_order(self):
		# FINDING sorts before METAL ("F" < "M"); entered the other way round.
		se = self._build(
			_doc(items=[_row(METAL, 5.0, idx=1), _row(FINDING, 1.0, idx=2)])
		)
		self.assertEqual([r["item_code"] for r in self._consume(se)], [FINDING, METAL])
		self.assertEqual(
			[r["item_code"] for r in self._produce(se)], [FINDING_LOSS, METAL_LOSS]
		)

	def test_series_is_pinned_before_the_bins_are_locked(self):
		self._build(_doc(items=[_row(METAL, 5.0), _row(FINDING, 1.0, idx=2)]))
		self.assertEqual(
			[c[0] for c in self.order.mock_calls], ["preallocate", "lock_bins"]
		)
		stub = self.preallocate.call_args.args[0]
		self.assertEqual((stub.company, stub.stock_entry_type), ("GK", "Process Loss"))
		self.assertEqual(
			sorted(self.lock_bins.call_args.args[0]),
			sorted(
				[
					(FINDING, MSL),
					(METAL, MSL),
					(FINDING_LOSS, SCRAP),
					(METAL_LOSS, SCRAP),
				]
			),
		)

	def test_entry_is_saved_submitted_and_linked(self):
		doc = _doc()
		se = self._build(doc)
		self.assertTrue(se.saved and se.submitted)
		doc.db_set.assert_called_once_with("stock_entry", "SE-LOSS-0001")

	def test_missing_warehouses_are_resolved(self):
		with patch.object(
			ele, "_resolve_msl_warehouse", return_value="RESOLVED RM"
		) as msl, patch.object(
			ele, "_resolve_scrap_warehouse", return_value="RESOLVED SCRAP"
		) as scrap:
			se = self._build(_doc(msl_warehouse=None, scrap_warehouse=None))
		msl.assert_called_once()
		scrap.assert_called_once()
		self.assertEqual(self._consume(se)[0]["s_warehouse"], "RESOLVED RM")
		self.assertEqual(self._produce(se)[0]["t_warehouse"], "RESOLVED SCRAP")

	def test_unresolvable_loss_item_books_nothing(self):
		self.loss_item.side_effect = frappe.ValidationError("no loss item")
		with self.assertRaises(frappe.ValidationError):
			self._build(_doc())
		self.lock_bins.assert_not_called()
		self.assertEqual(self.built, [])


# ---------------------------------------------------------------------------
# _fifo_batches
# ---------------------------------------------------------------------------


class TestFifoBatches(_Base):
	def setUp(self):
		super().setUp()
		self.has_batch = 1
		self._start(
			patch.object(
				frappe,
				"get_cached_value",
				side_effect=_forwarding(
					_real_get_cached_value,
					lambda *a, **k: self.has_batch
					if a[:1] == ("Item",) and a[2:3] == ("has_batch_no",)
					else _PASS,
				),
			)
		)
		self.ledger = self._start(patch(f"{LEDGER}.capped_auto_batch_nos"))

	def test_non_batch_item_is_one_unbatched_row(self):
		self.has_batch = 0
		rows = ele._fifo_batches(_doc(), METAL, MSL, 5.0)
		self.assertEqual(rows, [{"batch_no": None, "qty": 5.0}])
		self.ledger.assert_not_called()

	def test_batch_item_uses_the_capped_fifo_ledger(self):
		batches = [
			frappe._dict(batch_no="B-OLD", qty=3.0),
			frappe._dict(batch_no="B-NEW", qty=2.0),
		]
		self.ledger.return_value = batches
		self.assertEqual(ele._fifo_batches(_doc(), METAL, MSL, 5.0), batches)
		kwargs = self.ledger.call_args.args[0]
		self.assertEqual(
			{k: kwargs[k] for k in ("item_code", "warehouse", "qty", "posting_date")},
			{
				"item_code": METAL,
				"warehouse": MSL,
				"qty": 5.0,
				"posting_date": "2026-07-10",
			},
		)
		self.assertFalse(kwargs["consider_negative_batches"])

	def test_short_stock_blocks(self):
		self.ledger.return_value = [frappe._dict(batch_no="B-OLD", qty=3.0)]
		with self.assertRaisesRegex(ValidationError, "Insufficient stock"):
			ele._fifo_batches(_doc(), METAL, MSL, 5.0)

	def test_no_batches_blocks(self):
		self.ledger.return_value = None
		with self.assertRaisesRegex(ValidationError, "Insufficient stock"):
			ele._fifo_batches(_doc(), METAL, MSL, 5.0)


# ---------------------------------------------------------------------------
# cancel_employee_loss_stock_entries
# ---------------------------------------------------------------------------


class TestCancelLossStockEntry(_Base):
	def setUp(self):
		super().setUp()
		self.se_status = {}
		self.se_doc = MagicMock()

		def _get_value(*args, **kwargs):
			if args[:1] == ("Stock Entry",) and isinstance(args[1], str):
				status = self.se_status.get(args[1])
				return (
					None
					if status is None
					else frappe._dict(name=args[1], docstatus=status)
				)
			return _PASS

		def _get_doc(*args, **kwargs):
			return self.se_doc if args[:1] == ("Stock Entry",) else _PASS

		self.get_value = self._start(
			patch(
				"frappe.db.get_value",
				side_effect=_forwarding(_real_db("get_value"), _get_value),
			)
		)
		self.get_doc = self._start(
			patch.object(
				frappe, "get_doc", side_effect=_forwarding(_real_get_doc, _get_doc)
			)
		)

	def test_no_linked_entry_is_a_no_op(self):
		ele.cancel_employee_loss_stock_entries(_doc(stock_entry=None))
		self.get_doc.assert_not_called()

	def test_submitted_entry_is_cancelled(self):
		self.se_status["SE-1"] = 1
		ele.cancel_employee_loss_stock_entries(_doc(stock_entry="SE-1"))
		self.get_doc.assert_called_once_with("Stock Entry", "SE-1")
		self.se_doc.cancel.assert_called_once_with()

	def test_draft_or_cancelled_entry_is_left_alone(self):
		for status in (0, 2):
			self.se_status["SE-1"] = status
			ele.cancel_employee_loss_stock_entries(_doc(stock_entry="SE-1"))
		self.se_doc.cancel.assert_not_called()

	def test_deleted_entry_is_left_alone(self):
		ele.cancel_employee_loss_stock_entries(_doc(stock_entry="SE-GONE"))
		self.se_doc.cancel.assert_not_called()


# ---------------------------------------------------------------------------
# _refresh_msl_tracking
# ---------------------------------------------------------------------------


class TestRefreshMslTracking(_Base):
	def setUp(self):
		super().setUp()
		self.recalc = self._start(patch(f"{TRACKING}._recalculate_msl_tracking"))
		self.log_error = self._start(patch.object(frappe, "log_error"))

	def test_no_warehouse_is_a_no_op(self):
		ele._refresh_msl_tracking(None)
		self.recalc.assert_not_called()

	def test_recalculates_the_warehouse(self):
		ele._refresh_msl_tracking(MSL)
		self.recalc.assert_called_once_with(MSL)
		self.log_error.assert_not_called()

	def test_failure_is_logged_not_raised(self):
		"""A tracking refresh failure must not roll back the loss booking."""
		self.recalc.side_effect = RuntimeError("tracking broke")
		ele._refresh_msl_tracking(MSL)
		self.log_error.assert_called_once()
		self.assertIn(
			"tracking refresh failed", self.log_error.call_args.kwargs["title"]
		)
