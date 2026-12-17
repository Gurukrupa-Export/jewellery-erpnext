# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""Customer "Demo Customer – Zero Value" (customization/utils/demo_customer.py).

For a demo customer every value on their documents is 0 and missing price masters never block;
for every other customer each guarded branch must behave exactly as before. Each case below is
checked both ways.

Pure-logic: fake documents, every DB read stubbed and keyed (an unexpected read fails loudly),
nothing written.
"""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe

from jewellery_erpnext.jewellery_erpnext.customization.utils import demo_customer
from jewellery_erpnext.jewellery_erpnext.doc_events import bom_utils, tracking_bom_utils
from jewellery_erpnext.jewellery_erpnext.doc_events import purchase_order as po_module
from jewellery_erpnext.jewellery_erpnext.doc_events import sales_invoice as si_module
from jewellery_erpnext.jewellery_erpnext.doc_events import sales_order as so_module
from jewellery_erpnext.jewellery_erpnext.doctype.tracking_bom import tracking_bom

CUSTOMER = "DEMO-CUST"
GOLD_RATE_WITH_GST = 103.0
GOLD_GST_RATE = 3
PURITY = 91.6


# ── fakes ──────────────────────────────────────────────────────────────────


class FakeDoc(SimpleNamespace):
	"""Enough of a Document for the code under test: get(), set() and a doctype."""

	def get(self, key, default=None):
		return getattr(self, key, default)

	def set(self, key, value):
		setattr(self, key, value)


def _meta(*fields):
	"""A DocType meta whose ``fields`` are (fieldname, fieldtype) pairs."""
	meta = MagicMock()
	meta.fields = [SimpleNamespace(fieldname=f, fieldtype=t) for f, t in fields]
	meta.has_field.side_effect = lambda name: name in {f for f, _t in fields}
	return meta


META = {
	"Customer": _meta((demo_customer.DEMO_CUSTOMER_FIELD, "Check")),
	"BOM": _meta(
		("gold_rate_with_gst", "Currency"),
		("gold_bom_amount", "Currency"),
		("total_bom_amount", "Currency"),
		("making_charge", "Currency"),
		("gross_weight", "Float"),
	),
	"BOM Metal Detail": _meta(
		("rate", "Currency"),
		("amount", "Currency"),
		("making_rate", "Currency"),
		("se_rate", "Currency"),
		("quantity", "Float"),
		("purity_percentage", "Float"),
	),
	"BOM Diamond Detail": _meta(
		("total_diamond_rate", "Currency"),
		("diamond_rate_for_specified_quantity", "Currency"),
		("quantity", "Float"),
	),
	"Sales Invoice Item": _meta(
		("rate", "Currency"),
		("amount", "Currency"),
		("price_list_rate", "Currency"),
		("metal_amount", "Currency"),
		("incoming_rate", "Currency"),
		("qty", "Float"),
	),
	"Sales Invoice E Invoice Item": _meta(
		("rate", "Currency"),
		("amount", "Currency"),
		("qty", "Float"),
	),
}


def _get_meta(doctype, *args, **kwargs):
	if doctype in META:
		return META[doctype]
	raise AssertionError(f"unexpected get_meta({doctype})")


def _db_stub(values=None):
	"""frappe.db stand-in. ``values`` maps (doctype, field) to what get_value returns."""
	values = values or {}
	db = MagicMock()

	def get_single_value(doctype, field, *args, **kwargs):
		if (doctype, field) == ("Jewellery Settings", "gold_gst_rate"):
			return GOLD_GST_RATE
		raise AssertionError(f"unexpected get_single_value({doctype}, {field})")

	def get_value(doctype, filters=None, fieldname=None, *args, **kwargs):
		key = (doctype, fieldname if isinstance(fieldname, str) else None)
		if key in values:
			return values[key]
		raise AssertionError(f"unexpected get_value({doctype}, {fieldname})")

	def get_all(doctype, *args, **kwargs):
		raise AssertionError(f"unexpected db.get_all({doctype})")

	db.get_single_value.side_effect = get_single_value
	db.get_value.side_effect = get_value
	db.get_all.side_effect = get_all
	return db


def _get_all_no_mcp(doctype, *args, **kwargs):
	if doctype == "Making Charge Price":
		return []
	raise AssertionError(f"unexpected get_all({doctype})")


class _Base(unittest.TestCase):
	db_values = {}

	def setUp(self):
		# frappe.throw raises straight away instead of building a translated message dialog.
		muted = frappe.flags.mute_messages
		frappe.flags.mute_messages = True
		self.addCleanup(setattr, frappe.flags, "mute_messages", muted)
		self._start(patch.object(frappe, "db", _db_stub(self.db_values)))
		self._start(patch.object(frappe, "get_all", side_effect=_get_all_no_mcp))
		self._start(patch.object(frappe, "get_meta", side_effect=_get_meta))

	def _start(self, patcher):
		mock = patcher.start()
		self.addCleanup(patcher.stop)
		return mock

	def demo(self, value, *modules):
		"""Make ``is_demo_customer`` return ``value`` wherever the modules imported it."""
		for module in modules:
			self._start(patch.object(module, "is_demo_customer", return_value=value))


# ── the flag ───────────────────────────────────────────────────────────────


class TestFlag(_Base):
	def test_false_before_the_field_exists(self):
		with patch.object(
			frappe, "get_meta", return_value=_meta(("customer_name", "Data"))
		), patch.object(
			frappe, "get_cached_value", side_effect=AssertionError("no column yet")
		):
			self.assertFalse(demo_customer.is_demo_customer(CUSTOMER))

	def test_reads_the_customer_flag(self):
		with patch.object(frappe, "get_cached_value", return_value=1) as cached:
			self.assertTrue(demo_customer.is_demo_customer(CUSTOMER))
		cached.assert_called_once_with(
			"Customer", CUSTOMER, demo_customer.DEMO_CUSTOMER_FIELD
		)

	def test_unticked_and_blank_customer_are_not_demo(self):
		with patch.object(frappe, "get_cached_value", return_value=0):
			self.assertFalse(demo_customer.is_demo_customer(CUSTOMER))
		self.assertFalse(demo_customer.is_demo_customer(None))

	def test_pmo_and_serial_resolve_to_their_customer(self):
		owners = {
			("Parent Manufacturing Order", "PMO-1"): CUSTOMER,
			("Serial No", "SN-DEMO"): CUSTOMER,
			("Serial No", "SN-REAL"): "REAL-CUST",
			("Customer", CUSTOMER): 1,
			("Customer", "REAL-CUST"): 0,
		}
		with patch.object(
			frappe,
			"get_cached_value",
			side_effect=lambda dt, name, field: owners.get((dt, name)),
		):
			self.assertTrue(demo_customer.is_demo_pmo("PMO-1"))
			self.assertFalse(demo_customer.is_demo_pmo(None))
			self.assertTrue(demo_customer.is_demo_serial("SN-REAL\nSN-DEMO"))
			self.assertFalse(demo_customer.is_demo_serial("SN-REAL"))
			self.assertFalse(demo_customer.is_demo_serial(None))


# ── zeroing helpers ────────────────────────────────────────────────────────


class TestZeroing(_Base):
	def test_zero_bom_values_keeps_weights_purity_and_gold_rate(self):
		metal = FakeDoc(
			doctype="BOM Metal Detail",
			rate=60.0,
			amount=600.0,
			making_rate=500.0,
			se_rate=55.0,
			quantity=10.0,
			purity_percentage=PURITY,
		)
		diamond = FakeDoc(
			doctype="BOM Diamond Detail",
			total_diamond_rate=40000.0,
			diamond_rate_for_specified_quantity=8000.0,
			quantity=0.2,
		)
		bom = FakeDoc(
			doctype="BOM",
			metal_detail=[metal],
			diamond_detail=[diamond],
			gold_rate_with_gst=GOLD_RATE_WITH_GST,
			gold_bom_amount=600.0,
			total_bom_amount=8600.0,
			making_charge=5000.0,
			gross_weight=10.04,
		)
		demo_customer.zero_bom_values(bom)

		self.assertEqual(
			(metal.rate, metal.amount, metal.making_rate, metal.se_rate), (0, 0, 0, 0)
		)
		self.assertEqual((metal.quantity, metal.purity_percentage), (10.0, PURITY))
		self.assertEqual(
			(diamond.total_diamond_rate, diamond.diamond_rate_for_specified_quantity),
			(0, 0),
		)
		self.assertEqual(diamond.quantity, 0.2)
		self.assertEqual(
			(bom.gold_bom_amount, bom.total_bom_amount, bom.making_charge), (0, 0, 0)
		)
		self.assertEqual(
			(bom.gold_rate_with_gst, bom.gross_weight), (GOLD_RATE_WITH_GST, 10.04)
		)

	def test_zero_sales_document(self):
		item = FakeDoc(
			doctype="Sales Invoice Item",
			rate=9000.0,
			amount=9000.0,
			price_list_rate=9000.0,
			metal_amount=6000.0,
			incoming_rate=7000.0,
			qty=1,
			discount_percentage=5,
			margin_rate_or_amount=10,
			allow_zero_valuation_rate=0,
		)
		line = FakeDoc(
			doctype="Sales Invoice E Invoice Item", rate=6000.0, amount=6000.0, qty=10
		)
		si = FakeDoc(items=[item], invoice_item=[line])
		demo_customer.zero_sales_document(si, "invoice_item")

		self.assertEqual(
			(item.rate, item.amount, item.price_list_rate, item.metal_amount),
			(0, 0, 0, 0),
		)
		self.assertEqual((item.discount_percentage, item.margin_rate_or_amount), (0, 0))
		self.assertEqual(item.allow_zero_valuation_rate, 1)
		self.assertEqual(item.incoming_rate, 7000.0)  # stock ledger owns it
		self.assertEqual((line.rate, line.amount, line.qty), (0, 0, 10))

	def test_zero_sales_document_without_einvoice_table(self):
		item = FakeDoc(doctype="Sales Invoice Item", rate=1.0, amount=1.0)
		demo_customer.zero_sales_document(FakeDoc(items=[item]), None)
		self.assertEqual(item.rate, 0)


# ── A. Quotation / Tracking BOM ────────────────────────────────────────────


def _metal_row(**kw):
	row = FakeDoc(
		doctype="BOM Metal Detail",
		parentfield="metal_detail",
		metal_type="Gold",
		metal_touch="22KT",
		quantity=10.0,
		is_customer_item=0,
		purity_percentage=PURITY,
		rate=0,
		amount=0,
		making_rate=500.0,
		se_rate=0,
	)
	row.__dict__.update(kw)
	return row


def _tracking_bom(*rows):
	return FakeDoc(
		doctype="BOM",
		customer=CUSTOMER,
		gold_rate_with_gst=GOLD_RATE_WITH_GST,
		item_subcategory="Ring",
		metal_detail=list(rows),
		finding_detail=[],
		gold_bom_amount=0,
		total_bom_amount=0,
		making_charge=0,
		gross_weight=0,
	)


class TestTrackingBom(_Base):
	db_values = {("Metal Criteria", "metal_purity"): PURITY}

	def test_get_gold_rate_still_throws_for_a_normal_customer(self):
		self.demo(False, bom_utils)
		with self.assertRaises(frappe.ValidationError) as ctx:
			bom_utils.get_gold_rate(_tracking_bom(_metal_row()))
		self.assertIn("Create a valid Making Charge Price", str(ctx.exception))

	def test_get_gold_rate_skips_the_error_for_a_demo_customer(self):
		self.demo(True, bom_utils)
		row = _metal_row()
		amount = bom_utils.get_gold_rate(_tracking_bom(row))
		self.assertAlmostEqual(amount, GOLD_RATE_WITH_GST * PURITY / 103 * 10.0)

	def test_calculate_rates_prices_nothing_and_zeroes_for_a_demo_customer(self):
		self.demo(True, tracking_bom)
		self._start(
			patch.object(
				tracking_bom, "get_gold_rate", side_effect=AssertionError("priced")
			)
		)
		doc = _tracking_bom(_metal_row(rate=60.0, amount=600.0))
		doc.gold_bom_amount = 600.0
		doc.total_bom_amount = 600.0
		tracking_bom.TrackingBom.calculate_rates(doc)
		self.assertEqual((doc.gold_bom_amount, doc.total_bom_amount), (0, 0))
		self.assertEqual(
			(doc.metal_detail[0].rate, doc.metal_detail[0].making_rate), (0, 0)
		)
		self.assertEqual(doc.metal_detail[0].quantity, 10.0)

	def test_calculate_rates_prices_as_before_for_a_normal_customer(self):
		self.demo(False, tracking_bom)
		self._start(
			patch.object(
				tracking_bom, "get_gold_rate", side_effect=RuntimeError("priced")
			)
		)
		with self.assertRaisesRegex(RuntimeError, "priced"):
			tracking_bom.TrackingBom.calculate_rates(_tracking_bom(_metal_row()))

	def test_keep_po_rate_never_applies_to_a_demo_customer(self):
		row = FakeDoc(custom_po_details="PO-ROW")
		quotation = FakeDoc(
			doctype="Quotation", party_name=CUSTOMER, custom_sales_type="Outwork"
		)
		self.demo(True, tracking_bom_utils)
		self.assertFalse(tracking_bom_utils.keep_po_rate(quotation, row))

	def test_keep_po_rate_unchanged_for_a_normal_customer(self):
		row = FakeDoc(custom_po_details="PO-ROW")
		quotation = FakeDoc(
			doctype="Quotation", party_name=CUSTOMER, custom_sales_type="Outwork"
		)
		self.demo(False, tracking_bom_utils)
		self.assertTrue(tracking_bom_utils.keep_po_rate(quotation, row))


# ── B. Sales Order ─────────────────────────────────────────────────────────


class TestSalesOrder(_Base):
	db_values = {
		("Metal Criteria", "metal_purity"): None,
		("Customer", "custom_precision_variable"): 2,
		("Customer Payment Terms", None): None,
	}

	def setUp(self):
		super().setUp()
		for cache in (
			so_module._making_charge_cache,
			so_module._gold_rate_cache,
			so_module._metal_purity_cache,
		):
			cache.clear()
			self.addCleanup(cache.clear)
		self._start(
			patch.object(
				so_module,
				"_get_data_migration_settings",
				# get_password: newer code reads the secret through it rather than api_secret.
				return_value=FakeDoc(
					from_site_1=None,
					api_key=None,
					api_secret=None,
					get_password=lambda *args, **kwargs: None,
				),
			)
		)

	def _making_charge(self):
		so = FakeDoc(customer=CUSTOMER, gold_rate_with_gst=GOLD_RATE_WITH_GST)
		bom = FakeDoc(
			metal_type="Gold",
			setting_type="Open",
			item_subcategory="Ring",
			total_diamond_pcs=0,
			metal_and_finding_weight=10.0,
		)
		return so_module._get_making_charge(so, bom, "22KT", None, None)

	def test_making_charge_throws_for_a_normal_customer(self):
		self.demo(False, so_module)
		with self.assertRaises(frappe.ValidationError) as ctx:
			self._making_charge()
		self.assertIn("Create a valid Making Charge Price", str(ctx.exception))

	def test_making_charge_is_empty_for_a_demo_customer(self):
		self.demo(True, so_module)
		mc_name, sub_info, threshold = self._making_charge()
		self.assertIsNone(mc_name)
		self.assertEqual(sub_info.get("rate_per_gm", 0), 0)
		self.assertEqual(threshold, 2)

	def test_finding_lookup_without_making_charge_price_is_empty(self):
		self.assertEqual(so_module._get_finding_sub_info(None, "Chain", FakeDoc()), {})

	def test_missing_metal_criteria_still_fails_for_a_normal_customer(self):
		self.demo(False, so_module)
		with self.assertRaises(TypeError):
			so_module._get_calculated_gold_rate(CUSTOMER, "Gold", "22KT", 103.0, 3)

	def test_missing_metal_criteria_gives_rate_0_for_a_demo_customer(self):
		self.demo(True, so_module)
		self.assertEqual(
			so_module._get_calculated_gold_rate(CUSTOMER, "Gold", "22KT", 103.0, 3), 0
		)

	def test_zero_demo_row(self):
		bom = _tracking_bom(_metal_row(rate=60.0, amount=600.0))
		bom.total_bom_amount = 600.0
		row = FakeDoc(rate=600.0, amount=600.0, gold_bom_rate=600.0, making_charge=50.0)
		so_module._zero_demo_row(bom, row)
		self.assertEqual(
			(row.rate, row.amount, row.gold_bom_rate, row.making_charge), (0, 0, 0, 0)
		)
		self.assertEqual(bom.total_bom_amount, 0)

	def _sales_order(self):
		return FakeDoc(
			doctype="Sales Order",
			customer=CUSTOMER,
			sales_type="Outright",
			company="Gurukrupa Export Private Limited",
			custom_invoice_item=["stale line"],
		)

	def test_payment_terms_still_required_for_a_normal_customer(self):
		self.demo(False, so_module)
		self._start(
			patch.object(
				frappe, "get_doc", side_effect=frappe.DoesNotExistError("not found")
			)
		)
		with self.assertRaises(frappe.DoesNotExistError):
			so_module.validate_item_dharm(self._sales_order())

	def test_payment_terms_optional_for_a_demo_customer(self):
		self.demo(True, so_module)
		self._start(
			patch.object(frappe, "get_doc", side_effect=AssertionError("looked up"))
		)
		so = self._sales_order()
		so_module.validate_item_dharm(so)
		self.assertEqual(so.custom_invoice_item, [])


# ── D. Purchase Order ──────────────────────────────────────────────────────


class TestPurchaseOrder(_Base):
	def _po(self):
		return FakeDoc(purchase_type="FG Purchase", ref_customer=CUSTOMER, items=[])

	def test_demo_customer_keeps_the_entered_rate(self):
		self.demo(True, po_module)
		self._start(
			patch.object(
				po_module, "_quotation_rates", side_effect=AssertionError("priced")
			)
		)
		po_module.update_rate(self._po())

	def test_normal_customer_is_priced_as_before(self):
		self.demo(False, po_module)
		self._start(
			patch.object(
				po_module, "_quotation_rates", side_effect=RuntimeError("priced")
			)
		)
		with self.assertRaisesRegex(RuntimeError, "priced"):
			po_module.update_rate(self._po())


# ── E. Sales Invoice ───────────────────────────────────────────────────────


class TestSalesInvoiceSubmit(_Base):
	def _si(self):
		return FakeDoc(
			company="Gurukrupa Export Private Limited",
			customer=CUSTOMER,
			is_return=0,
			sales_type="Hybrid",
			items=[],
		)

	def test_demo_customer_creates_no_extra_invoice(self):
		self.demo(True, si_module)
		self._start(
			patch.object(frappe, "new_doc", side_effect=AssertionError("new SI"))
		)
		si_module.on_submit(self._si(), "on_submit")
