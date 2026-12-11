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
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation import (
	manufacturing_operation as _mo_module,
)
from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation.manufacturing_operation import (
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


def _run_popup(item_code, batch_no, line_qty, balance_pcs, transfers, returns):
	"""One reserved batch line through ``get_make_receive_entry_rows``."""
	mop_rows = [
		_balance_row(item_code, batch_no, qty_batch=line_qty, pcs_batch=balance_pcs)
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
		# A line's own count still wins when the batch holds more.
		rows = _run_popup(
			ROUND, I173P, 0.582, 30, [_in("T1", 0.582, 23, "2026-12-09 10:00")], []
		)
		self.assertEqual(rows[0]["available_to_receive_pcs"], 23)

	def test_non_positive_balance_is_left_to_the_transfer(self):
		# The server skips its pcs cap when the balance is not positive; so does the popup.
		rows = _run_popup(
			ROUND, I173P, 0.582, 0, [_in("T1", 0.582, 23, "2026-12-09 10:00")], []
		)
		self.assertEqual(rows[0]["available_to_receive_pcs"], 23)
