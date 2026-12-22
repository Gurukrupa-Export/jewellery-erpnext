"""
DB-free tests for the Department IR receive single-save path.
Run with: bench --site <site> run-tests --module jewellery_erpnext.jewellery_erpnext.doctype.department_ir.tests.test_dir_receive_single_save
"""
import unittest
from unittest.mock import MagicMock

import frappe

from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation.manufacturing_operation import (
	ManufacturingOperation,
)


def _fake_mop(skip):
	mop = MagicMock()
	mop.flags = frappe._dict({"skip_pmo_weight_details": skip} if skip else {})
	return mop


class TestManufacturingOperationOnUpdate(unittest.TestCase):
	def test_rolls_up_pmo_weights_by_default(self):
		mop = _fake_mop(skip=False)
		ManufacturingOperation.on_update(mop)
		mop.attach_cad_cam_file_into_item_master.assert_called_once_with()
		mop.set_pmo_weight_details_in_bulk.assert_called_once_with()

	def test_flag_skips_only_the_pmo_roll_up(self):
		mop = _fake_mop(skip=True)
		ManufacturingOperation.on_update(mop)
		mop.attach_cad_cam_file_into_item_master.assert_called_once_with()
		mop.set_pmo_weight_details_in_bulk.assert_not_called()


if __name__ == "__main__":
	unittest.main()
