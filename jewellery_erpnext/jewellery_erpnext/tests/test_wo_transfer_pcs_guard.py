# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""Tests for the manual WORK ORDER transfer pcs guard (``validate_transfer_pcs``).

Case from gkexport-dummy-v16, MOP-2610-H561JH: Make Receive MAT-STE-75171 took 0.108 ct /
5 pcs of D-NT-RO-6B-+6-6.5 into Diamond Setting RM; a desk transfer MAT-STE-75172 sent the
same 0.108 ct back as 6 pcs, so the operation read 70 pcs against a BOM of 69.

DB-free per the suite convention: ``setUpClass`` is neutralised, the request gate and the pool
query are patched.
"""

from unittest.mock import patch

import frappe
from frappe.exceptions import ValidationError
from frappe.tests import IntegrationTestCase

from jewellery_erpnext.jewellery_erpnext.doc_events.wo_transfer_warehouse import (
	RECEIVE_SE_TYPE,
	SE_TYPE,
	_released_pool,
	_transfer_keys,
	find_excess_pcs,
	validate_transfer_pcs,
)

MOD = "jewellery_erpnext.jewellery_erpnext.doc_events.wo_transfer_warehouse"

MWO = "MWO-KGJPL-NE23069-002-1-91.75-Y-02"
DIA = "D-NT-RO-6B-+6-6.5"
GEM = "G-RUBY-RO-2.00"
METAL = "M-G-22KT-91.75-Y"
BATCH = "KG2F084-DNTROX6F00F05-Q89Z3"
RM = "Diamond Setting RM - KGJPL"
WO = "Diamond Setting WO - KGJPL"
HAMMER = "Hammer WIP WH 32 - KGJPL"
KEY = (MWO, DIA, RM)
BATCH_2 = "KG2F103-DNTPEX6CB0B00-07BH9"


def _receive(qty, pcs, item=DIA, batch=BATCH):
	return frappe._dict(
		mwo=MWO,
		se_type=RECEIVE_SE_TYPE,
		item_code=item,
		batch_no=batch,
		s_warehouse=HAMMER,
		t_warehouse=RM,
		qty=qty,
		pcs=pcs,
	)


def _sent_back(qty, pcs, item=DIA, batch=BATCH):
	return frappe._dict(
		mwo=MWO,
		se_type=SE_TYPE,
		item_code=item,
		batch_no=batch,
		s_warehouse=RM,
		t_warehouse=WO,
		qty=qty,
		pcs=pcs,
	)


def _row(qty, pcs, item=DIA, batch=BATCH, idx=1):
	return frappe._dict(
		idx=idx,
		item_code=item,
		batch_no=batch,
		s_warehouse=RM,
		t_warehouse=WO,
		qty=qty,
		pcs=str(pcs),
	)


def _doc(rows, se_type=SE_TYPE):
	return frappe._dict(
		name="MAT-STE-NEW",
		stock_entry_type=se_type,
		manufacturing_work_order=MWO,
		items=rows,
	)


class TestPoolMath(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def test_receive_adds_transfer_back_subtracts(self):
		pool = _released_pool(
			[_receive(0.108, 5), _receive(0.05, 2), _sent_back(0.05, 2)]
		)
		self.assertAlmostEqual(pool[KEY]["qty"], 0.108)
		self.assertEqual(pool[KEY]["pcs"], 5)
		self.assertTrue(pool[KEY]["received"])

	def test_pcs_stored_as_text_or_blank(self):
		pool = _released_pool([_receive(0.108, "5"), _sent_back(0.0, "")])
		self.assertEqual(pool[KEY]["pcs"], 5)

	def test_transfer_keys_sum_rows_and_skip_metal(self):
		keys = _transfer_keys(
			_doc(
				[
					_row(0.05, 2, idx=1),
					_row(0.058, 3, idx=2),
					_row(
						18.411, 0, item=METAL, batch="KG2F102-MGL229175Y0-T02A1", idx=3
					),
				]
			)
		)
		self.assertEqual(list(keys), [KEY])
		self.assertAlmostEqual(keys[KEY]["qty"], 0.108)
		self.assertEqual(keys[KEY]["pcs"], 5)
		self.assertEqual(keys[KEY]["idx"], 1)


class TestFindExcessPcs(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def _excess(self, rows, pool_rows):
		return find_excess_pcs(_transfer_keys(_doc(rows)), _released_pool(pool_rows))

	def test_h561jh_case_more_pcs_same_carats_is_flagged(self):
		excess = self._excess([_row(0.108, 6)], [_receive(0.108, 5)])
		self.assertEqual(len(excess), 1)
		self.assertEqual(excess[0][2]["pcs"], 5)

	def test_equal_pcs_passes(self):
		self.assertEqual(self._excess([_row(0.108, 5)], [_receive(0.108, 5)]), [])

	def test_fewer_pcs_passes(self):
		self.assertEqual(self._excess([_row(0.05, 2)], [_receive(0.108, 5)]), [])

	def test_extra_carats_with_extra_pcs_passes(self):
		# Replacement stones from department stock: weight rises with the count.
		self.assertEqual(self._excess([_row(0.13, 6)], [_receive(0.108, 5)]), [])

	def test_net_pool_after_partial_send_back(self):
		pool_rows = [_receive(0.108, 5), _receive(0.05, 2), _sent_back(0.05, 3)]
		# 0.108 ct / 4 pcs left in RM.
		self.assertEqual(len(self._excess([_row(0.108, 5)], pool_rows)), 1)
		self.assertEqual(self._excess([_row(0.108, 4)], pool_rows), [])

	def test_never_received_key_is_not_capped(self):
		self.assertEqual(self._excess([_row(0.108, 9)], []), [])

	def test_pcs_moved_between_batches_of_one_item_passes(self):
		# Received 1 + 0 over two batches (a split issue), sent back 0 + 1: same total.
		pool_rows = [_receive(0.06, 1), _receive(0.11, 0, batch=BATCH_2)]
		rows = [_row(0.06, 0, idx=1), _row(0.11, 1, batch=BATCH_2, idx=2)]
		self.assertEqual(self._excess(rows, pool_rows), [])

	def test_item_total_over_released_across_batches_is_flagged(self):
		# MAT-STE-79423 (kggk-prod copy): released 1 + 0, sent back 1 + 1.
		pool_rows = [_receive(0.06, 1), _receive(0.11, 0, batch=BATCH_2)]
		rows = [_row(0.06, 1, idx=1), _row(0.11, 1, batch=BATCH_2, idx=2)]
		excess = self._excess(rows, pool_rows)
		self.assertEqual(len(excess), 1)
		self.assertEqual(excess[0][1]["pcs"], 2)
		self.assertEqual(excess[0][2]["pcs"], 1)

	def test_gemstone_is_checked(self):
		excess = self._excess(
			[_row(0.5, 4, item=GEM, batch="GB1")],
			[_receive(0.5, 3, item=GEM, batch="GB1")],
		)
		self.assertEqual(len(excess), 1)


class TestValidateTransferPcs(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def setUp(self):
		# Tests run as Administrator, who holds System Manager: judge as a floor user.
		sm = patch(f"{MOD}._is_system_manager", return_value=False)
		sm.start()
		self.addCleanup(sm.stop)

	def test_system_manager_may_correct_a_wrong_issue_count(self):
		# MOP-2612-0D3E97: issued 1 pc / 0.09 ct, BOM and packet 2, MAT-STE-112294 sent back 2.
		with patch(f"{MOD}._is_system_manager", return_value=True), patch(
			f"{MOD}._is_direct_user_save", return_value=True
		), patch(f"{MOD}._fetch_pool_rows") as fetch:
			validate_transfer_pcs(_doc([_row(0.09, 2)]))
		fetch.assert_not_called()

	def test_floor_user_is_told_to_ask_a_system_manager(self):
		with patch(f"{MOD}._is_direct_user_save", return_value=True), patch(
			f"{MOD}._fetch_pool_rows", return_value=[_receive(0.09, 1)]
		):
			with self.assertRaises(ValidationError) as ctx:
				validate_transfer_pcs(_doc([_row(0.09, 2)]))
		self.assertIn("System Manager", str(ctx.exception))

	def test_direct_save_with_excess_throws(self):
		with patch(f"{MOD}._is_direct_user_save", return_value=True), patch(
			f"{MOD}._fetch_pool_rows", return_value=[_receive(0.108, 5)]
		) as fetch:
			with self.assertRaises(ValidationError) as ctx:
				validate_transfer_pcs(_doc([_row(0.108, 6)]))
		self.assertIn("5 pcs", str(ctx.exception))
		self.assertEqual(fetch.call_args.kwargs["exclude"], "MAT-STE-NEW")

	def test_direct_save_within_pool_passes(self):
		with patch(f"{MOD}._is_direct_user_save", return_value=True), patch(
			f"{MOD}._fetch_pool_rows", return_value=[_receive(0.108, 5)]
		):
			validate_transfer_pcs(_doc([_row(0.108, 5)]))

	def test_auto_created_or_background_save_is_ignored(self):
		with patch(f"{MOD}._is_direct_user_save", return_value=False), patch(
			f"{MOD}._fetch_pool_rows"
		) as fetch:
			validate_transfer_pcs(_doc([_row(0.108, 6)]))
		fetch.assert_not_called()

	def test_other_entry_types_are_ignored(self):
		with patch(f"{MOD}._is_direct_user_save", return_value=True), patch(
			f"{MOD}._fetch_pool_rows"
		) as fetch:
			validate_transfer_pcs(_doc([_row(0.108, 6)], se_type=RECEIVE_SE_TYPE))
		fetch.assert_not_called()
