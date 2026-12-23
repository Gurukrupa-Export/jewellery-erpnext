# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""Make Receive popup pcs after stones were received and sent back in again.

kggk-prod MOP-2612-0D3E97, pear D-NT-PR-6B-3.20*2.00 MM, batch ...07BH9:
  MAT-STE-112285  transfer   +0.09 ct / +1 pc   (issue against the Material Request)
  MAT-STE-112289  Make Receive -0.09 ct / -1 pc  (taken back to the department RM)
  MAT-STE-112294  transfer   +0.09 ct / +2 pcs  (sent back in; 2 is the real count)
The operation held 2 pcs (MOP Log balance, header 34), but the popup gave the line the pcs
of the FIRST 0.09 ct transfer -- 1 -- and the form refused 2. Returns are now taken off the
transfers they gave back before the popup matches lines to transfers.

DB-free per the suite convention: ``setUpClass`` is neutralised and every lookup patched.
"""

from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase

from jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry import (
	warn_pcs_differs_from_last_receive,
)
from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation import (
	manufacturing_operation as _mo_module,
)
from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation.manufacturing_operation import (
	create_mr_wo_stock_entry,
	get_make_receive_entry_rows,
)
from jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log import (
	get_make_receive_returns,
	get_mop_transfer_pcs_rows,
	offset_transfers_by_returns,
)
from jewellery_erpnext.jewellery_erpnext.tests.test_make_receive_entry_mop_cap import (
	_balance_row,
	_batch_sre,
	_make_mo,
	_sb_entry,
)

ML = "jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log"
MO = "jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation.manufacturing_operation"

PEAR = "D-NT-PR-6B-3.20*2.00 MM"
BATCH = "KG2F103-DNTPEX6CB0B00-07BH9"


def _in(name, qty, pcs, when):
	return {"name": name, "qty_change": qty, "pcs_change": pcs, "creation": when}


def _out(name, qty, pcs, when):
	return {"name": name, "qty_change": -qty, "pcs_change": -pcs, "creation": when}


def _pcs(rows):
	return [(round(r["qty_change"], 3), r["pcs_change"], r["name"]) for r in rows]


class TestOffsetTransfersByReturns(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def test_0d3e97_resent_line_keeps_the_new_count(self):
		open_rows = offset_transfers_by_returns(
			[
				_in("112285", 0.09, 1, "2026-12-09 16:15:04"),
				_in("112294", 0.09, 2, "2026-12-09 16:16:38"),
			],
			[_out("112289", 0.09, 1, "2026-12-09 16:15:58")],
		)
		self.assertEqual(_pcs(open_rows), [(0.09, 2, "112294")])

	def test_h561jh_case_follows_the_data(self):
		# dummy MOP-2610-H561JH: 5 pcs issued, received, sent back as 6.
		open_rows = offset_transfers_by_returns(
			[
				_in("70648", 0.108, 5, "2026-10-16 17:01:28"),
				_in("75172", 0.108, 6, "2026-12-09 17:47:09"),
			],
			[_out("75171", 0.108, 5, "2026-12-09 17:43:07")],
		)
		self.assertEqual(_pcs(open_rows), [(0.108, 6, "75172")])

	def test_partial_return_shrinks_the_transfer(self):
		open_rows = offset_transfers_by_returns(
			[_in("T1", 0.108, 5, "2026-12-01 10:00")],
			[_out("R1", 0.05, 2, "2026-12-01 11:00")],
		)
		self.assertEqual(_pcs(open_rows), [(0.058, 3, "T1")])

	def test_return_spanning_two_transfers_eats_oldest_first(self):
		open_rows = offset_transfers_by_returns(
			[
				_in("T1", 0.1, 5, "2026-12-01 10:00"),
				_in("T2", 0.1, 5, "2026-12-01 10:01"),
				_in("T3", 0.1, 5, "2026-12-01 10:02"),
			],
			[_out("R1", 0.15, 7, "2026-12-01 11:00")],
		)
		self.assertEqual(_pcs(open_rows), [(0.05, 3, "T2"), (0.1, 5, "T3")])

	def test_exact_qty_match_beats_oldest(self):
		# The whole 0.09 line went back; the older 0.2 line was untouched.
		open_rows = offset_transfers_by_returns(
			[
				_in("BIG", 0.2, 10, "2026-12-01 10:00"),
				_in("SML", 0.09, 1, "2026-12-01 10:01"),
			],
			[_out("R1", 0.09, 1, "2026-12-01 11:00")],
		)
		self.assertEqual(_pcs(open_rows), [(0.2, 10, "BIG")])

	def test_return_never_touches_a_later_transfer(self):
		open_rows = offset_transfers_by_returns(
			[
				_in("T1", 0.09, 1, "2026-12-01 10:00"),
				_in("T2", 0.09, 2, "2026-12-01 12:00"),
			],
			[
				_out("R1", 0.09, 1, "2026-12-01 11:00"),
				# A second return after the re-send takes T2, not a phantom T1.
				_out("R2", 0.04, 1, "2026-12-01 13:00"),
			],
		)
		self.assertEqual(_pcs(open_rows), [(0.05, 1, "T2")])

	def test_same_instant_transfer_comes_before_its_return(self):
		open_rows = offset_transfers_by_returns(
			[_in("T1", 0.09, 1, "2026-12-01 10:00")],
			[_out("R1", 0.09, 1, "2026-12-01 10:00")],
		)
		self.assertEqual(open_rows, [])

	def test_rows_without_a_stamp_sort_first(self):
		open_rows = offset_transfers_by_returns(
			[
				{"name": "OLD", "qty_change": 0.09, "pcs_change": 1},
				_in("NEW", 0.09, 2, "2026-12-01 12:00"),
			],
			[_out("R1", 0.09, 1, "2026-12-01 11:00")],
		)
		self.assertEqual(_pcs(open_rows), [(0.09, 2, "NEW")])

	def test_returned_pcs_never_drive_a_transfer_negative(self):
		open_rows = offset_transfers_by_returns(
			[_in("T1", 0.2, 3, "2026-12-01 10:00")],
			[_out("R1", 0.1, 9, "2026-12-01 11:00")],
		)
		self.assertEqual(_pcs(open_rows), [(0.1, 0, "T1")])


class TestTransferRowsWithReturns(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def _rows(self, transfers, returns):
		mop_rows = [
			frappe._dict({"item_code": PEAR, "batch_no": BATCH, **t}) for t in transfers
		]
		ret_rows = [
			frappe._dict({"item_code": PEAR, "batch_no": BATCH, **r}) for r in returns
		]
		with patch(f"{ML}.frappe.db.get_all", return_value=mop_rows), patch(
			f"{ML}.get_make_receive_returns", return_value=ret_rows
		) as rets:
			out = get_mop_transfer_pcs_rows("MWO-1")
		return out, rets

	def test_returns_offset_before_the_popup_sees_them(self):
		out, rets = self._rows(
			[
				_in("112285", 0.09, 1, "2026-12-09 16:15:04"),
				_in("112294", 0.09, 2, "2026-12-09 16:16:38"),
			],
			[_out("112289", 0.09, 1, "2026-12-09 16:15:58")],
		)
		self.assertEqual(
			out[(PEAR, BATCH)],
			[{"qty_change": 0.09, "pcs_change": 2, "name": "112294"}],
		)
		rets.assert_called_once_with("MWO-1", {PEAR})

	def test_key_without_returns_keeps_its_shape(self):
		out, _ = self._rows([_in("T1", 0.09, 1, "2026-12-09 16:15:04")], [])
		self.assertEqual(
			out[(PEAR, BATCH)], [{"qty_change": 0.09, "pcs_change": 1, "name": "T1"}]
		)

	def test_no_transfers_means_no_return_lookup(self):
		with patch(f"{ML}.frappe.db.get_all", return_value=[]), patch(
			f"{ML}.get_make_receive_returns"
		) as rets:
			self.assertEqual(get_mop_transfer_pcs_rows("MWO-1"), {})
		rets.assert_not_called()

	def test_return_lookup_tolerates_mocked_sql_shapes(self):
		for fake in ([], [(0,)], None):
			with patch(f"{ML}.frappe.db.sql", return_value=fake):
				self.assertEqual(get_make_receive_returns("MWO-1", [PEAR]), [])

	def test_return_lookup_needs_a_work_order_and_items(self):
		with patch(f"{ML}.frappe.db.sql") as sql:
			self.assertEqual(get_make_receive_returns("", [PEAR]), [])
			self.assertEqual(get_make_receive_returns("MWO-1", []), [])
		sql.assert_not_called()


class TestPopupAfterReturn(IntegrationTestCase):
	"""End to end through ``get_make_receive_entry_rows`` for the 0D3E97 line."""

	@classmethod
	def setUpClass(cls):
		pass

	def test_popup_offers_the_two_pcs_the_operation_holds(self):
		mop_rows = [
			_balance_row(PEAR, BATCH, qty_batch=0.09, pcs_batch=2),
			frappe._dict(
				{
					"name": "112285",
					"item_code": PEAR,
					"batch_no": BATCH,
					"qty_change": 0.09,
					"pcs_change": 1,
					"creation": "2026-12-09 16:15:04",
				}
			),
			frappe._dict(
				{
					"name": "112294",
					"item_code": PEAR,
					"batch_no": BATCH,
					"qty_change": 0.09,
					"pcs_change": 2,
					"creation": "2026-12-09 16:16:38",
				}
			),
		]

		def _dispatcher(doctype, *args, **kwargs):
			if doctype == "Stock Reservation Entry":
				return [_batch_sre(item_code=PEAR)]
			if doctype == "MOP Log":
				return list(mop_rows)
			if doctype == "Serial and Batch Entry":
				return [_sb_entry("SB1", "SRE-D", BATCH, 0.09)]
			return []

		returns = [
			frappe._dict(
				{
					"item_code": PEAR,
					"batch_no": BATCH,
					**_out("112289", 0.09, 1, "2026-12-09 16:15:58"),
				}
			)
		]
		mo = _make_mo()
		with ExitStack() as stack:
			stack.enter_context(patch(f"{MO}.frappe.get_doc", return_value=mo))
			if hasattr(_mo_module, "get_doc_values"):
				# Branches that read the operation's header fields without a full get_doc.
				stack.enter_context(
					patch.object(
						_mo_module,
						"get_doc_values",
						side_effect=lambda doctype, name, fields: frappe._dict(
							{f: getattr(mo, f, None) for f in fields}
						),
					)
				)
			stack.enter_context(
				patch(f"{MO}.frappe.db.get_value", return_value="WH-Raw")
			)
			stack.enter_context(
				patch(f"{MO}.frappe.db.get_single_value", return_value=3)
			)
			stack.enter_context(patch(f"{MO}.frappe.db.sql", return_value=[]))
			stack.enter_context(patch("frappe.db.get_all", side_effect=_dispatcher))
			stack.enter_context(
				patch(f"{ML}.get_make_receive_returns", return_value=returns)
			)
			rows = get_make_receive_entry_rows("MOP-1")["rows"]

		self.assertEqual(len(rows), 1)
		self.assertEqual(rows[0]["available_to_receive_pcs"], 2)
		self.assertEqual(rows[0]["mop_available_pcs"], 2)


ROUND = "D-NT-RO-4-+7.5-8"
I173P = "KG2F095-DNTROX3G05H00-I173P"


def _run_popup(
	item_code, batch_no, line_qty, balance_pcs, transfers, returns, batch_qty=None
):
	"""One reserved batch line through ``get_make_receive_entry_rows``."""
	mop_rows = [
		_balance_row(
			item_code,
			batch_no,
			qty_batch=line_qty if batch_qty is None else batch_qty,
			pcs_batch=balance_pcs,
		)
	]
	mop_rows += [
		frappe._dict({"item_code": item_code, "batch_no": batch_no, **t})
		for t in transfers
	]
	ret_rows = [
		frappe._dict({"item_code": item_code, "batch_no": batch_no, **r})
		for r in returns
	]

	def _dispatcher(doctype, *args, **kwargs):
		if doctype == "Stock Reservation Entry":
			return [_batch_sre(item_code=item_code)]
		if doctype == "MOP Log":
			return list(mop_rows)
		if doctype == "Serial and Batch Entry":
			return [_sb_entry("SB1", "SRE-D", batch_no, line_qty)]
		return []

	mo = _make_mo()
	with ExitStack() as stack:
		stack.enter_context(patch(f"{MO}.frappe.get_doc", return_value=mo))
		if hasattr(_mo_module, "get_doc_values"):
			stack.enter_context(
				patch.object(
					_mo_module,
					"get_doc_values",
					side_effect=lambda doctype, name, fields: frappe._dict(
						{f: getattr(mo, f, None) for f in fields}
					),
				)
			)
		stack.enter_context(patch(f"{MO}.frappe.db.get_value", return_value="WH-Raw"))
		stack.enter_context(patch(f"{MO}.frappe.db.get_single_value", return_value=3))
		stack.enter_context(patch(f"{MO}.frappe.db.sql", return_value=[]))
		stack.enter_context(patch("frappe.db.get_all", side_effect=_dispatcher))
		stack.enter_context(
			patch(f"{ML}.get_make_receive_returns", return_value=ret_rows)
		)
		return get_make_receive_entry_rows("MOP-1")["rows"]


# kggk-prod MOP-2612-HST9J8, batch I173P, 9 Dec 2026 (all by hand on the desk).
# MAT-STE-112051 sent 0.582 ct back in as 18 pcs after 112050 took it out as 23.
HST9J8_TRANSFERS = [
	_in("112000", 0.582, 23, "2026-12-09 15:27:55"),
	_in("112034", 0.196, 5, "2026-12-09 15:33:24"),
	_in("112044", 0.196, 5, "2026-12-09 15:35:10"),
	_in("112051", 0.582, 18, "2026-12-09 15:36:14"),
	_in("112062", 0.778, 23, "2026-12-09 15:39:17"),
]
HST9J8_RETURNS = [
	_out("112040", 0.196, 5, "2026-12-09 15:34:27"),
	_out("112050", 0.582, 23, "2026-12-09 15:35:43"),
	_out("112057a", 0.582, 23, "2026-12-09 15:38:22"),
	_out("112057b", 0.196, 5, "2026-12-09 15:38:22"),
]


class TestPopupPcsNeverAboveBalance(IntegrationTestCase):
	"""The popup must not offer pcs the server's MOP Log balance cap will refuse."""

	@classmethod
	def setUpClass(cls):
		pass

	def test_hst9j8_popup_offers_the_balance_not_the_last_transfer(self):
		rows = _run_popup(ROUND, I173P, 0.778, 18, HST9J8_TRANSFERS, HST9J8_RETURNS)
		self.assertEqual(len(rows), 1)
		# Before: 23 (the last transfer's own pcs); the server then refused 23 > 18.
		self.assertEqual(rows[0]["available_to_receive_pcs"], 18)
		self.assertEqual(rows[0]["mop_available_pcs"], 18)

	def test_after_the_count_is_corrected_the_popup_offers_23(self):
		rows = _run_popup(ROUND, I173P, 0.778, 23, HST9J8_TRANSFERS, HST9J8_RETURNS)
		self.assertEqual(rows[0]["available_to_receive_pcs"], 23)

	def test_balance_above_the_transfer_keeps_the_transfer_pcs(self):
		# A line's own count still wins when the batch holds more carats than it.
		rows = _run_popup(
			ROUND,
			I173P,
			0.582,
			30,
			[_in("T1", 0.582, 23, "2026-12-09 10:00")],
			[],
			batch_qty=0.8,
		)
		self.assertEqual(rows[0]["available_to_receive_pcs"], 23)

	def test_non_positive_balance_is_left_to_the_transfer(self):
		# The server skips its pcs cap when the balance is not positive; so does the popup.
		rows = _run_popup(
			ROUND, I173P, 0.582, 0, [_in("T1", 0.582, 23, "2026-12-09 10:00")], []
		)
		self.assertEqual(rows[0]["available_to_receive_pcs"], 23)


def _qty_sre(name, item_code=ROUND, reserved_qty=0.6):
	return frappe._dict(
		{
			"name": name,
			"docstatus": 1,
			"item_code": item_code,
			"warehouse": "WH-Src",
			"reserved_qty": reserved_qty,
			"delivered_qty": 0.0,
			"stock_uom": "Carat",
			"has_batch_no": 1,
			"reservation_based_on": "Qty",
			"manufacturing_work_order": "MWO-1",
		}
	)


class TestReceivePcsBatchTotal(IntegrationTestCase):
	"""Rows of one batch in one receive may not together take more pcs than its count.

	MOP-2612-HST9J8's MAT-STE-112057 took 23 + 5 pcs of I173P against a count of 23;
	each row passed on its own and the count went to -5.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	def _receive(self, rows, balance_pcs, item_code=ROUND, balance_qty=0.778):
		"""rows: [(sre_name, qty, pcs)] all of batch I173P."""
		sres = {name: _qty_sre(name, item_code=item_code) for name, _q, _p in rows}

		def _get_value(doctype, name=None, *args, **kwargs):
			if doctype == "Stock Reservation Entry":
				return sres[name]
			if doctype == "Batch":
				return ("Regular Stock", None)
			if doctype == "Warehouse":
				return "WH-Raw"
			return None

		balance = frappe._dict(
			{
				"name": "MOPLOG-BAL",
				"item_code": item_code,
				"batch_no": I173P,
				"qty_after_transaction_batch_based": balance_qty,
				"pcs_after_transaction_batch_based": balance_pcs,
				"is_cancelled": 0,
			}
		)
		stock_entry = MagicMock()
		stock_entry.doctype = "Stock Entry"
		stock_entry.name = "STE-SUM"
		appended = []
		stock_entry.append.side_effect = lambda table, values: appended.append(values)
		stock_entry.update.side_effect = lambda values: [
			setattr(stock_entry, k, v) for k, v in values.items()
		]
		with ExitStack() as stack:
			mo = _make_mo()
			stack.enter_context(patch(f"{MO}.frappe.get_doc", return_value=mo))
			if hasattr(_mo_module, "get_doc_values"):
				# Branches that read the operation's header fields without a full get_doc.
				stack.enter_context(
					patch.object(
						_mo_module,
						"get_doc_values",
						side_effect=lambda doctype, name, fields: frappe._dict(
							{f: getattr(mo, f, None) for f in fields}
						),
					)
				)
			stack.enter_context(
				patch(f"{MO}.frappe.db.get_single_value", return_value=3)
			)
			stack.enter_context(
				patch(f"{MO}.frappe.db.get_value", side_effect=_get_value)
			)
			stack.enter_context(
				patch(f"{ML}.frappe.db.get_all", return_value=[balance])
			)
			for name in ("savepoint", "release_savepoint", "rollback"):
				stack.enter_context(patch(f"{MO}.frappe.db.{name}"))
			new_doc = stack.enter_context(patch(f"{MO}.frappe.new_doc"))
			new_doc.return_value = stock_entry
			create_mr_wo_stock_entry(
				{
					"manufacturing_operation": "MOP-1",
					"receive_items": [
						{
							"stock_reservation_entry": name,
							"qty": qty,
							"pcs": pcs,
							"batch_no": I173P,
							"idx": idx,
						}
						for idx, (name, qty, pcs) in enumerate(rows, start=1)
					],
				},
				request_id="t-batch-total",
			)
		return appended

	def test_hst9j8_23_plus_5_against_23_is_refused(self):
		with self.assertRaises(frappe.exceptions.ValidationError) as ctx:
			self._receive([("SRE-A", 0.582, 23), ("SRE-B", 0.196, 5)], balance_pcs=23)
		self.assertIn("Rows 1, 2", str(ctx.exception))
		self.assertIn(
			"Receive PCS 28 in this entry exceeds MOP available PCS 23",
			str(ctx.exception),
		)

	def test_rows_within_the_count_together_pass(self):
		appended = self._receive(
			[("SRE-A", 0.582, 18), ("SRE-B", 0.196, 5)], balance_pcs=23
		)
		self.assertEqual([r["pcs"] for r in appended], [18, 5])

	def test_single_row_at_the_count_passes(self):
		# All 23 pcs with all the batch's 0.582 ct: all pcs needs all carats too.
		appended = self._receive(
			[("SRE-A", 0.582, 23)], balance_pcs=23, balance_qty=0.582
		)
		self.assertEqual([r["pcs"] for r in appended], [23])

	def test_count_of_zero_or_below_is_left_unchecked(self):
		# As the per-row check: a non-positive count gives the server no pcs signal.
		for balance in (0, -5):
			appended = self._receive(
				[("SRE-A", 0.582, 23), ("SRE-B", 0.196, 5)], balance_pcs=balance
			)
			self.assertEqual([r["pcs"] for r in appended], [23, 5])

	def test_metal_rows_carry_no_pcs(self):
		appended = self._receive(
			[("SRE-A", 0.3, 23), ("SRE-B", 0.2, 5)],
			balance_pcs=1,
			item_code="M-G-22KT-91.75-Y",
		)
		self.assertEqual([r["pcs"] for r in appended], [0, 0])


SE_MOD = "jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry"


def _transfer(
	qty, pcs, stock_entry_type="Material Transfer (WORK ORDER)", item_code=ROUND
):
	row = frappe._dict(
		{
			"idx": 1,
			"item_code": item_code,
			"batch_no": I173P,
			"qty": qty,
			"pcs": str(pcs),  # Stock Entry Detail.pcs is a Data field ("23")
			"custom_manufacturing_work_order": "MWO-1",
		}
	)
	return frappe._dict(
		{
			"name": "new-stock-entry-1",
			"stock_entry_type": stock_entry_type,
			"manufacturing_work_order": "MWO-1",
			"items": [row],
		}
	)


class TestTransferPcsWarning(IntegrationTestCase):
	"""A WORK ORDER transfer whose pcs differ from the receive that just took the
	same carats back gets an orange note, never an error (10 Dec decision)."""

	@classmethod
	def setUpClass(cls):
		pass

	def _run(self, doc, last_receive):
		with patch(f"{SE_MOD}.frappe.db.sql", return_value=last_receive) as sql, patch(
			f"{SE_MOD}.frappe.msgprint"
		) as msg:
			warn_pcs_differs_from_last_receive(doc)
		return sql, msg

	def test_hst9j8_slip_warns(self):
		# MAT-STE-112051: 0.582 ct sent as 18 right after MAT-STE-112050 took it back as 23.
		sql, msg = self._run(
			_transfer(0.582, 18),
			[frappe._dict(voucher_no="MAT-STE-112050", pcs_change=-23)],
		)
		msg.assert_called_once()
		text = msg.call_args[0][0]
		self.assertIn("MAT-STE-112050 took this 0.582 ct back as 23 pcs", text)
		self.assertIn("this transfer sends 18", text)
		self.assertEqual(msg.call_args.kwargs["indicator"], "orange")
		self.assertEqual(sql.call_args[0][1]["qty"], 0.582)

	def test_same_count_is_quiet(self):
		_sql, msg = self._run(
			_transfer(0.196, 5),
			[frappe._dict(voucher_no="MAT-STE-112040", pcs_change=-5)],
		)
		msg.assert_not_called()

	def test_no_matching_receive_is_quiet(self):
		# MAT-STE-112062 sent 0.778 ct; no receive ever took 0.778 back.
		_sql, msg = self._run(_transfer(0.778, 23), [])
		msg.assert_not_called()

	def test_other_entry_types_are_not_checked(self):
		sql, msg = self._run(
			_transfer(0.582, 18, stock_entry_type="Material Receive (WORK ORDER)"),
			[frappe._dict(voucher_no="X", pcs_change=-23)],
		)
		sql.assert_not_called()
		msg.assert_not_called()

	def test_metal_rows_are_not_checked(self):
		sql, msg = self._run(
			_transfer(0.582, 18, item_code="M-G-22KT-91.75-Y"),
			[frappe._dict(voucher_no="X", pcs_change=-23)],
		)
		sql.assert_not_called()
		msg.assert_not_called()

	def test_hook_is_wired_on_stock_entry_validate(self):
		hooks = frappe.get_hooks("doc_events", app_name="jewellery_erpnext")
		self.assertIn(
			f"{SE_MOD}.warn_pcs_differs_from_last_receive",
			hooks["Stock Entry"]["validate"],
		)


class TestReceiveAllCaratsAllPcs(TestReceivePcsBatchTotal):
	"""Receiving all of a batch's carats must receive all its pcs.

	User case 11 Dec: 0.579 ct / 24 pcs received as 0.579 ct / 18 pcs. Dummy
	MOP-2610-JSX5XZ, MAT-STE-75259: all 0.35 ct taken as 2 + 1 of 4 pcs left the
	count at 0 ct / 1 pc, and the next transfer read 5 for 4 stones.
	"""

	def test_all_carats_with_fewer_pcs_is_refused(self):
		with self.assertRaises(frappe.exceptions.ValidationError) as ctx:
			self._receive([("SRE-A", 0.579, 18)], balance_pcs=24, balance_qty=0.579)
		self.assertIn(
			"receiving all 0.579 ct must receive all 24 pcs (entered 18)",
			str(ctx.exception),
		)

	def test_jsx5xz_two_rows_short_by_one_is_refused(self):
		with self.assertRaises(frappe.exceptions.ValidationError) as ctx:
			self._receive(
				[("SRE-A", 0.05, 2), ("SRE-B", 0.3, 1)], balance_pcs=4, balance_qty=0.35
			)
		self.assertIn("Rows 1, 2", str(ctx.exception))
		self.assertIn("must receive all 4 pcs (entered 3)", str(ctx.exception))

	def test_all_carats_with_all_pcs_passes(self):
		appended = self._receive(
			[("SRE-A", 0.579, 24)], balance_pcs=24, balance_qty=0.579
		)
		self.assertEqual([r["pcs"] for r in appended], [24])

	def test_part_of_the_carats_stays_free_on_pcs(self):
		appended = self._receive(
			[("SRE-A", 0.3, 10)], balance_pcs=24, balance_qty=0.579
		)
		self.assertEqual([r["pcs"] for r in appended], [10])

	def test_all_pcs_with_part_of_the_carats_is_refused(self):
		# 11 pcs / 10.67 ct received as 11 pcs / 10 ct would leave carats with no stones.
		with self.assertRaises(frappe.exceptions.ValidationError) as ctx:
			self._receive([("SRE-A", 0.3, 24)], balance_pcs=24, balance_qty=0.579)
		self.assertIn(
			"receiving all 24 pcs must receive all 0.579 ct (entered 0.3)",
			str(ctx.exception),
		)

	def test_all_pcs_over_two_rows_with_part_of_the_carats_is_refused(self):
		with self.assertRaises(frappe.exceptions.ValidationError) as ctx:
			self._receive(
				[("SRE-A", 0.2, 20), ("SRE-B", 0.1, 4)],
				balance_pcs=24,
				balance_qty=0.579,
			)
		self.assertIn("Rows 1, 2", str(ctx.exception))
		self.assertIn("must receive all 0.579 ct (entered 0.3)", str(ctx.exception))

	def test_count_of_zero_or_below_leaves_a_full_receive_free(self):
		for balance in (0, -1):
			appended = self._receive(
				[("SRE-A", 0.579, 18)], balance_pcs=balance, balance_qty=0.579
			)
			self.assertEqual([r["pcs"] for r in appended], [18])


class TestPopupOffersTheWholeCount(IntegrationTestCase):
	"""When the popup's lines hold all the batch's carats, their pcs add up to the count."""

	@classmethod
	def setUpClass(cls):
		pass

	def test_count_above_the_transfer_goes_to_the_line(self):
		# JSX5XZ after MAT-STE-75260: transfer 0.35 ct / 4 pcs, count 5.
		rows = _run_popup(
			"D-NT-MAR-6B-3.70 MM",
			"KG2F-5E8A6",
			0.35,
			5,
			[_in("75260", 0.35, 4, "2026-12-11 11:30")],
			[],
		)
		self.assertEqual(rows[0]["available_to_receive_pcs"], 5)

	def test_full_line_offers_the_count_when_it_holds_all_carats(self):
		rows = _run_popup(
			ROUND, I173P, 0.582, 30, [_in("T1", 0.582, 23, "2026-12-09 10:00")], []
		)
		self.assertEqual(rows[0]["available_to_receive_pcs"], 30)


GEM = "G-RS-OVL-SEP-O-8.00*6.00 MM-FC-35-PC"


class TestGemstonesFollowTheSameRules(TestReceivePcsBatchTotal):
	"""Gemstones (G-) carry pcs like diamonds (D-), so every rule applies to them too."""

	def test_gemstone_all_carats_with_fewer_pcs_is_refused(self):
		with self.assertRaises(frappe.exceptions.ValidationError) as ctx:
			self._receive(
				[("SRE-A", 0.579, 18)], balance_pcs=24, item_code=GEM, balance_qty=0.579
			)
		self.assertIn("must receive all 24 pcs (entered 18)", str(ctx.exception))

	def test_gemstone_rows_above_the_count_are_refused(self):
		with self.assertRaises(frappe.exceptions.ValidationError) as ctx:
			self._receive(
				[("SRE-A", 0.3, 20), ("SRE-B", 0.2, 6)],
				balance_pcs=24,
				item_code=GEM,
				balance_qty=0.579,
			)
		self.assertIn(
			"Receive PCS 26 in this entry exceeds MOP available PCS 24",
			str(ctx.exception),
		)

	def test_gemstone_all_pcs_with_part_of_the_carats_is_refused(self):
		with self.assertRaises(frappe.exceptions.ValidationError) as ctx:
			self._receive(
				[("SRE-A", 0.3, 24)], balance_pcs=24, item_code=GEM, balance_qty=0.579
			)
		self.assertIn("must receive all 0.579 ct (entered 0.3)", str(ctx.exception))

	def test_gemstone_all_carats_with_all_pcs_passes(self):
		appended = self._receive(
			[("SRE-A", 0.579, 24)], balance_pcs=24, item_code=GEM, balance_qty=0.579
		)
		self.assertEqual([r["pcs"] for r in appended], [24])

	def test_gemstone_popup_offers_the_whole_count(self):
		rows = _run_popup(
			GEM, I173P, 0.35, 5, [_in("T1", 0.35, 4, "2026-12-11 11:30")], []
		)
		self.assertEqual(rows[0]["available_to_receive_pcs"], 5)

	def test_gemstone_transfer_slip_warns(self):
		with patch(
			f"{SE_MOD}.frappe.db.sql",
			return_value=[frappe._dict(voucher_no="MAT-STE-1", pcs_change=-24)],
		), patch(f"{SE_MOD}.frappe.msgprint") as msg:
			warn_pcs_differs_from_last_receive(_transfer(0.579, 18, item_code=GEM))
		msg.assert_called_once()
		self.assertIn("took this 0.579 ct back as 24 pcs", msg.call_args[0][0])
