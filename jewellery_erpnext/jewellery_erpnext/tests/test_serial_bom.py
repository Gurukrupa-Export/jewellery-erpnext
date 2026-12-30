"""A repair PMO's "Serial No BOM" is the BOM of its own serial.

The quotation / plan row carries the item's design BOM for a repair, so the PMO derives the
BOM from the serial itself (``utils.get_serial_bom``) in ``after_insert``. DB-free.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase

from jewellery_erpnext.jewellery_erpnext.doc_events import sales_order
from jewellery_erpnext.jewellery_erpnext.doctype.parent_manufacturing_order.parent_manufacturing_order import (
	ParentManufacturingOrder,
)
from jewellery_erpnext.utils import get_serial_bom

PMO_MOD = "jewellery_erpnext.jewellery_erpnext.doctype.parent_manufacturing_order.parent_manufacturing_order"


class TestPMOAfterInsertSerialIdBom(IntegrationTestCase):
	def _run(self, serial_no, serial_id_bom, tagged_bom, serial_custom_bom=None):
		written = {}
		fake = SimpleNamespace(
			custom_tracking_bom=None,
			serial_no=serial_no,
			serial_id_bom=serial_id_bom,
			# Not a repair raised from a customer's Purchase Order.
			sales_order_item=None,
			db_set=lambda field, value: written.__setitem__(field, value),
		)
		mock_db = MagicMock()
		mock_db.get_value.return_value = serial_custom_bom
		tagged = (
			[frappe._dict(name=tagged_bom, custom_creation_doctype=None)]
			if tagged_bom
			else []
		)
		with patch(f"{PMO_MOD}.frappe.db", mock_db), patch(
			f"{PMO_MOD}.frappe.get_all", return_value=tagged
		):
			ParentManufacturingOrder.after_insert(fake)
		return written

	def test_derives_from_tag_when_row_had_none(self):
		written = self._run("SN-1", None, "BOM-FROM-TAG")
		self.assertEqual(written.get("serial_id_bom"), "BOM-FROM-TAG")

	def test_the_serials_tagged_bom_replaces_a_design_bom_already_on_the_pmo(self):
		written = self._run("SN-1", "BOM-DESIGN", "BOM-FROM-TAG")
		self.assertEqual(written.get("serial_id_bom"), "BOM-FROM-TAG")

	def test_the_serials_own_bom_no_wins_over_a_tagged_bom(self):
		written = self._run(
			"SN-1", "BOM-DESIGN", "BOM-FROM-TAG", serial_custom_bom="BOM-AS-BUILT"
		)
		self.assertEqual(written.get("serial_id_bom"), "BOM-AS-BUILT")

	def test_a_value_already_equal_is_not_rewritten(self):
		self.assertNotIn(
			"serial_id_bom", self._run("SN-1", "BOM-FROM-TAG", "BOM-FROM-TAG")
		)

	def test_the_existing_value_stands_when_the_serial_has_no_bom_of_its_own(self):
		self.assertNotIn("serial_id_bom", self._run("SN-1", "BOM-EXISTING", None))

	def test_no_serial_means_no_derivation(self):
		self.assertNotIn("serial_id_bom", self._run(None, None, "BOM-FROM-TAG"))

	def test_untagged_serial_leaves_it_blank(self):
		self.assertNotIn("serial_id_bom", self._run("SN-1", None, None))


class TestGetSerialBom(IntegrationTestCase):
	"""utils.get_serial_bom: the serial's own BOM, never a Template that shares its tag."""

	def _bom(self, custom_bom_no, *tagged):
		mock_db = MagicMock()
		mock_db.get_value.return_value = custom_bom_no
		rows = [frappe._dict(name=n, custom_creation_doctype=c) for n, c in tagged]
		with patch("jewellery_erpnext.utils.frappe.db", mock_db), patch(
			"jewellery_erpnext.utils.frappe.get_all", return_value=rows
		) as get_all:
			return get_serial_bom("SN-1"), get_all

	def test_the_serials_own_bom_no_is_used(self):
		bom, _get_all = self._bom("BOM-AS-BUILT", ("BOM-TAGGED", None))
		self.assertEqual(bom, "BOM-AS-BUILT")

	def test_a_tagged_bom_is_the_fallback(self):
		self.assertEqual(self._bom(None, ("BOM-TAGGED", None))[0], "BOM-TAGGED")

	def test_a_sales_orders_copy_is_skipped(self):
		bom, _get_all = self._bom(
			None, ("BOM-SO-COPY", "Sales Order"), ("BOM-TAGGED", "")
		)
		self.assertEqual(bom, "BOM-TAGGED")

	def test_only_a_submitted_finish_goods_bom_counts_as_tagged(self):
		_bom, get_all = self._bom(None, ("BOM-TAGGED", None))
		self.assertEqual(
			get_all.call_args.kwargs["filters"],
			{"tag_no": "SN-1", "bom_type": "Finish Goods", "docstatus": 1},
		)

	def test_no_serial_or_no_bom_gives_none(self):
		self.assertIsNone(get_serial_bom(None))
		self.assertIsNone(self._bom(None)[0])


SO_MOD = "jewellery_erpnext.jewellery_erpnext.doc_events.sales_order"


class TestSubmitOrderBoms(IntegrationTestCase):
	"""An order's BOMs are submitted with it: each material once, large orders in a job."""

	def test_item_rows_are_emptied_before_submit(self):
		bom = MagicMock(is_default=0, items=["row"])
		bom.get.side_effect = lambda table: [{"quantity": 1}]
		with patch(f"{SO_MOD}.frappe.get_doc", return_value=bom), patch(
			f"{SO_MOD}.frappe.db", MagicMock()
		):
			sales_order._submit_order_bom("BOM-1")
		self.assertEqual(bom.items, [])
		bom.submit.assert_called_once()

	def _submit(self, count):
		names = [f"BOM-{i}" for i in range(count)]
		with patch(f"{SO_MOD}._order_draft_boms", return_value=names), patch(
			f"{SO_MOD}._submit_order_bom"
		) as one, patch(f"{SO_MOD}.frappe.enqueue") as enqueue, patch(
			f"{SO_MOD}.frappe.msgprint"
		), patch.dict(frappe.flags, {"in_test": False}):
			sales_order.submit_order_boms(
				SimpleNamespace(name="SO-1", doctype="Sales Order")
			)
		return one.call_count, enqueue.call_count

	def test_a_small_order_submits_in_the_request(self):
		self.assertEqual(self._submit(2), (2, 0))

	def test_a_large_order_submits_in_a_job(self):
		self.assertEqual(self._submit(sales_order.SO_BOM_BACKGROUND_THRESHOLD), (0, 1))

	def test_the_job_does_nothing_for_a_cancelled_order(self):
		db = MagicMock()
		db.get_value.return_value = 2
		with patch(f"{SO_MOD}._order_draft_boms", return_value=["BOM-1"]), patch(
			f"{SO_MOD}._submit_order_bom"
		) as one, patch(f"{SO_MOD}.frappe.db", db), patch(f"{SO_MOD}.frappe.get_doc"):
			sales_order.submit_order_boms_in_background("SO-1")
		one.assert_not_called()
