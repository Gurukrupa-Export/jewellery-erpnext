"""Scrap Refining with From/To Date takes only the scrap received in that period: the fetch,
the System Quantity and the submit's batch draw all use the batches first received into the
Scrap warehouse between the two dates. Refinery Flow sends everything and is never narrowed.

DB-free: the entry is a namespace bound to the real methods and every lookup is patched.

Run with:
  bench --site <site> run-tests --module jewellery_erpnext.refining.doctype.refining_entry.test_scrap_date_range
"""

import datetime
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from jewellery_erpnext.refining.doctype.refining_entry.refining_entry import RefiningEntry

MOD = "jewellery_erpnext.refining.doctype.refining_entry.refining_entry"
WH = "Diamond Setting Scrap - KG"
_real_get_value = frappe.db.get_value


def _get_value(answers):
	"""frappe.db.get_value answering only ``answers`` ({doctype: value}). Everything else goes
	to the real one: flt() reads the System Settings rounding method through it, and a blanket
	mock rounds every quantity to 0 once that setting is not cached (as under run-tests)."""

	def get_value(doctype, *args, **kwargs):
		if doctype in answers:
			return answers[doctype]
		return _real_get_value(doctype, *args, **kwargs)

	return get_value
OCTOBER = {"ML-22": [("B-OCT-1", 2.5), ("B-OCT-2", 1.0)], "DBK-7": [("B-OCT-D", 0.032)]}


def _entry(**fields):
	entry = SimpleNamespace(
		refining_type="Scrap Refining",
		is_external=1,
		refinery_flow=0,
		date_from="2026-10-01",
		date_to="2026-10-31",
		employee=None,
		docstatus=0,
		material_items=[],
		warehouse=WH,
	)
	entry.__dict__.update(fields)
	for name in (
		"_scrap_date_range",
		"validate_scrap_date_range",
		"_dust_available_qty",
		"_fetch_loss_items_from_warehouse",
		"allocate_fifo_batches",
	):
		setattr(entry, name, getattr(RefiningEntry, name).__get__(entry))
	entry._scrap_in_range = lambda warehouse: OCTOBER if warehouse == WH else {}
	entry._blocked_item_codes = lambda codes: set()
	entry._is_blocked_customer_batch = lambda batch: False
	entry.is_dust_opening_item = lambda row: row.get("source_type") != "Scrap"
	entry.get_item_purity = lambda item: "22KT"

	def append(table, row):
		row = frappe._dict(row, idx=len(entry.material_items) + 1)
		entry.material_items.append(row)
		return row

	entry.append = append
	return entry


class TestScrapDateRange(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		return

	def test_range_applies_only_with_both_dates_and_outside_refinery_flow(self):
		self.assertEqual(
			_entry()._scrap_date_range(),
			(datetime.date(2026, 10, 1), datetime.date(2026, 10, 31)),
		)
		self.assertIsNone(_entry(refinery_flow=1)._scrap_date_range())
		self.assertIsNone(_entry(date_to=None)._scrap_date_range())
		self.assertIsNone(_entry(refining_type="Work Order Refining")._scrap_date_range())
		# Refinery Flow only exists for external entries.
		self.assertIsNotNone(_entry(is_external=0, refinery_flow=1)._scrap_date_range())

	def test_system_quantity_and_fetch_count_only_the_period(self):
		entry = _entry()
		self.assertAlmostEqual(entry._dust_available_qty(WH), 3.532)
		with patch(f"{MOD}.frappe.db.get_value", side_effect=_get_value({"Item": "Gram"})):
			entry._fetch_loss_items_from_warehouse(WH)
		self.assertEqual(
			{r.item_code: r.qty for r in entry.material_items}, {"ML-22": 3.5, "DBK-7": 0.032}
		)
		self.assertTrue(all(not r.get("batch_no") for r in entry.material_items))

	def test_batch_draw_takes_only_the_period_batches(self):
		entry = _entry()
		stock = [
			{"batch_no": "B-SEP", "qty": 5.0},  # older: plain FIFO would take it first
			{"batch_no": "B-OCT-1", "qty": 2.5},
			{"batch_no": "B-OCT-2", "qty": 1.0},
		]
		with (
			patch("erpnext.stock.doctype.batch.batch.get_batch_qty", return_value=stock),
			patch(f"{MOD}.frappe.db.get_value", side_effect=_get_value({"Bin": 100.0})),
		):
			allocs = entry.allocate_fifo_batches(
				"ML-22", WH, 3.0, throw_if_missing=False, only_batches={"B-OCT-1", "B-OCT-2"}
			)
			plain = entry.allocate_fifo_batches("ML-22", WH, 3.0, throw_if_missing=False)
		self.assertEqual(allocs, [{"batch_no": "B-OCT-1", "qty": 2.5}, {"batch_no": "B-OCT-2", "qty": 0.5}])
		self.assertEqual(plain[0]["batch_no"], "B-SEP")

	def test_a_batch_from_outside_the_period_is_refused(self):
		entry = _entry()
		entry.material_items = [
			frappe._dict(idx=1, item_code="ML-22", warehouse=WH, batch_no="B-OCT-1", source_type="Scrap"),
			frappe._dict(idx=2, item_code="ML-22", warehouse=WH, batch_no="B-SEP", source_type="Scrap"),
			# The physical-excess row is minted by the entry itself: never checked.
			frappe._dict(idx=3, item_code="ML-22", warehouse=WH, batch_no="B-NEW", source_type="Opening"),
		]
		with self.assertRaises(frappe.ValidationError) as ctx:
			entry.validate_scrap_date_range()
		self.assertIn("B-SEP", str(ctx.exception))
		self.assertNotIn("B-NEW", str(ctx.exception))

		entry.material_items = entry.material_items[:1]
		entry.validate_scrap_date_range()

	def test_from_date_after_to_date_is_refused(self):
		with self.assertRaises(frappe.ValidationError):
			_entry(date_from="2026-10-31", date_to="2026-10-01").validate_scrap_date_range()

	def test_without_dates_nothing_is_checked(self):
		entry = _entry(date_from=None, date_to=None)
		entry.material_items = [
			frappe._dict(idx=1, item_code="ML-22", warehouse=WH, batch_no="B-SEP", source_type="Scrap")
		]
		entry.validate_scrap_date_range()
