from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase, UnitTestCase

from jewellery_erpnext.jewellery_erpnext.doc_events import purchase_order as po_events

# Captured at import, before any patch replaces the attribute, so a side_effect can
# still reach the real implementation.
_REAL_DB_GET_VALUE = frappe.db.get_value


def _bom_state_only(bom_state):
	"""``frappe.db.get_value`` side effect that answers the BOM lookup and nothing else.

	A blanket ``return_value`` is not safe here. ``update_rate`` rounds through
	``flt(value, row.precision("rate"))``, and flt's rounding method comes from
	System Settings via ``frappe.db.get_value`` -- so a blanket mock hands the BOM
	state dict back as the rounding method and the rate silently comes out 0.0.
	Worse, it only bites the first test to run: later ones read a warm cache and
	look fine, which makes the failure look unrelated to the mock.
	"""

	def side_effect(*args, **kwargs):
		if args and args[0] == "BOM":
			return bom_state
		return _REAL_DB_GET_VALUE(*args, **kwargs)

	return side_effect


def _bom_calls(mock_get_value):
	"""Only the BOM state lookups, so incidental framework reads do not count."""
	return [c for c in mock_get_value.call_args_list if c.args and c.args[0] == "BOM"]


class DummyPORow(frappe._dict):
	"""Purchase Order Item stub.

	Real child rows are Documents, so the production code rounds through
	``row.precision("rate")``. A bare ``frappe._dict`` answers a missing attribute
	with ``None`` rather than raising, so ``row.precision`` would be ``None`` and
	the call fails with "'NoneType' object is not callable" -- several steps away
	from the real cause. Mirrors the opposite trap noted in CLAUDE.md, where a row
	had to be a plain object BECAUSE ``frappe._dict`` is dict-like.
	"""

	def precision(self, fieldname):
		# PO Item.rate is Currency; 2 matches the default and keeps the arithmetic
		# in these tests exact.
		return 2


class DummyPO:
	def __init__(self, **kwargs):
		self.name = kwargs.get("name", "PO-1")
		self.purchase_type = kwargs.get("purchase_type", "Finished Goods")
		self.company = kwargs.get("company", "Gurukrupa Export Private Limited")
		self.supplier_address = kwargs.get("supplier_address", "Addr1")
		self.company_address = kwargs.get("company_address", "Addr2")
		self.billing_address = kwargs.get("billing_address", "Addr2")
		self.total = kwargs.get("total", 1000.0)
		# Always present, even when the test passes none: a real Purchase Order
		# always has the child table, and _quotation_rates iterates it before the
		# main loop gets a chance to short-circuit.
		self.items = kwargs.get("items", [])
		if "taxes" in kwargs:
			self.taxes = kwargs["taxes"]
		self.custom_customer_po = kwargs.get("custom_customer_po", "CUST-PO")
		self.transaction_date = kwargs.get("transaction_date", "2026-08-01")
		self.ref_customer = kwargs.get("ref_customer", "Customer X")
		self._is_new = kwargs.get("is_new", False)
		self.calculate_taxes_and_totals = MagicMock()
		# update_rate re-runs both of these after repricing, because the controller's
		# own validate already ran against the pre-update rates. Real Purchase Orders
		# inherit them from AccountsController.
		self.set_total_in_words = MagicMock()

		for k, v in kwargs.items():
			if k != "is_new":
				setattr(self, k, v)

	def append(self, key, val):
		if not hasattr(self, key):
			setattr(self, key, [])
		getattr(self, key).append(val)

	def get(self, k, d=None):
		return getattr(self, k, d)

	def is_new(self):
		return self._is_new


class DummyQuotation:
	def __init__(self, **kwargs):
		self.company = kwargs.get("company", "Test Company")
		self.currency = kwargs.get("currency", "INR")
		self.transaction_date = kwargs.get("transaction_date", "2026-08-01")
		self.items = kwargs.get("items", [])
		for k, v in kwargs.items():
			setattr(self, k, v)

	def update(self, d):
		pass

	def run_method(self, method_name):
		pass

	def set(self, k, v):
		setattr(self, k, v)

	def append(self, key, val):
		getattr(self, key).append(val)


class TestPurchaseOrderEvents(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		# Not a demo customer. The real check loads the Customer meta (and the flag) through
		# frappe.db, which in a cold process would consume the tests' get_value side_effect
		# lists. test_demo_customer covers the demo path.
		patcher = patch.object(po_events, "is_demo_customer", return_value=False)
		patcher.start()
		self.addCleanup(patcher.stop)

	def test_validate(self):
		po = DummyPO(
			purchase_type="FG Purchase",
			supplier_address="Address1",
			company_address="Address2",
			items=[
				frappe._dict(
					item_code="Item1",
					manufacturing_bom="BOM1",
					metal_amount=100,
					item_tax_rate="{}",
					taxable_value=100,
				)
			],
		)
		with patch(
			"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.update_rate"
		) as mock_ur, patch(
			"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.set_gst_details"
		) as mock_sgd:
			po_events.validate(po, "validate")
			mock_ur.assert_called_once_with(po)
			mock_sgd.assert_called_once_with(po)
			po.calculate_taxes_and_totals.assert_called_once()

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_value"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.get_all"
	)
	def test_set_gst_details_in_state(self, mock_get_all, mock_get_value):
		po = DummyPO(
			items=[
				frappe._dict(
					item_code="Item1", item_tax_rate="{}", taxable_value=1000.0
				)
			],
			taxes=[],
		)

		def get_value_side_effect(doctype, filters, fieldname=None, **kwargs):
			if doctype == "Address":
				return "24"
			if doctype == "Purchase Taxes and Charges Template":
				return "In State GST"
			return None

		mock_get_value.side_effect = get_value_side_effect

		def get_all_side_effect(doctype, filters, **kwargs):
			if doctype == "Item Tax Template Detail":
				return [
					frappe._dict(tax_type="Output CGST", tax_rate=1.5),
					frappe._dict(tax_type="Output SGST", tax_rate=1.5),
				]
			if doctype == "Purchase Taxes and Charges":
				return [
					frappe._dict(
						charge_type="Actual",
						account_head="CGST",
						description="CGST",
						rate=1.5,
						cost_center="Main",
					),
					frappe._dict(
						charge_type="Actual",
						account_head="SGST",
						description="SGST",
						rate=1.5,
						cost_center="Main",
					),
				]
			return []

		mock_get_all.side_effect = get_all_side_effect

		po_events.set_gst_details(po)
		self.assertEqual(po.tax_category, "In-State")
		self.assertEqual(po.taxes_and_charges, "In State GST")
		self.assertEqual(len(po.taxes), 2)
		self.assertEqual(po.items[0].cgst_rate, 1.5)
		self.assertEqual(po.items[0].sgst_rate, 1.5)
		self.assertEqual(po.items[0].igst_rate, 0.0)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_value"
	)
	def test_update_rate(self, mock_get_value):
		po = DummyPO(
			purchase_type="FG Purchase",
			items=[DummyPORow(manufacturing_bom="BOM-1", metal_amount=1000)],
		)
		mock_get_value.side_effect = _bom_state_only(
			frappe._dict(
				making_fg_purchase=100,
				finding_bom_amount=50,
				diamond_fg_purchase=200,
				gemstone_fg_purchase=10,
				certification_amount=5,
				freight_amount=15,
				hallmarking_amount=20,
				custom_duty_amount=0,
			)
		)
		po_events.update_rate(po)
		item = po.items[0]
		self.assertEqual(item.making_amount, 100)
		# metal_amount (1000) and finding_bom_amount (50) are NOT in the rate --
		# both are valuations at the BOM's own gold rate, which is a selling figure
		# rather than what the supplier charges. Only the FG Purchase components sum.
		self.assertEqual(item.rate, 100 + 200 + 10 + 5 + 15 + 20 + 0)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.new_doc"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_single_value"
	)
	def test_make_subcontracting_order(self, mock_get_single_value, mock_new_doc):
		mock_get_single_value.return_value = "Subcontracting Service"
		doc = frappe._dict(
			name="MPLAN-1",
			company="Test Company",
			manufacturing_plan_table=[
				frappe._dict(
					supplier="Supplier A",
					customer="Customer X",
					purchase_type="FG Purchase",
					customer_po="PO-1",
					item_code="Item 1",
					subcontracting_qty=2,
					manufacturing_bom="BOM-1",
					diamond_quality="VVS",
					child_po="CPO-1",
					name="MP-Det-1",
				),
				frappe._dict(
					supplier="Supplier B",
					customer="Customer Y",
					purchase_type="Subcontracting",
					customer_po="PO-2",
					item_code="Item 2",
					subcontracting_qty=3,
					estimated_delivery_date="2026-08-10",
					child_po="CPO-2",
					name="MP-Det-2",
				),
			],
		)
		mock_po = MagicMock()
		mock_new_doc.return_value = mock_po
		po_events.make_subcontracting_order(doc)
		self.assertEqual(mock_new_doc.call_count, 2)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.new_doc"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_single_value"
	)
	def test_make_subcontracting_order_stamps_order_dimensions(
		self, mock_get_single_value, mock_new_doc
	):
		"""Every Purchase Order raised from a plan carries the plan's four order dimensions."""
		mock_get_single_value.return_value = "Subcontracting Service"
		doc = frappe._dict(
			name="MPLAN-4",
			company="Test Company",
			order_type="Sales",
			sales_type="Regular",
			flow_type="MTO",
			design_type="Fancy",
			manufacturing_plan_table=[
				frappe._dict(
					supplier=supplier,
					customer="Customer X",
					purchase_type="Subcontracting",
					customer_po="PO-1",
					item_code="Item 1",
					subcontracting_qty=1,
					estimated_delivery_date="2026-08-10",
					child_po="CPO-1",
					name=f"MP-Det-{supplier}",
				)
				for supplier in ("Supplier A", "Supplier B")
			],
		)
		po_docs = [MagicMock(), MagicMock()]
		mock_new_doc.side_effect = po_docs
		po_events.make_subcontracting_order(doc)

		expected = {
			"custom_order_type": "Sales",
			"custom_sales_type": "Regular",
			"custom_flow_type": "MTO",
			"custom_design_type": "Fancy",
		}
		for po_doc in po_docs:
			stamped = {
				call.args[0]: call.args[1]
				for call in po_doc.set.call_args_list
				if call.args[0] in expected
			}
			self.assertEqual(stamped, expected)
			po_doc.save.assert_called_once()

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.new_doc"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_single_value"
	)
	def test_make_subcontracting_order_carries_repair_serial_and_both_boms(
		self, mock_get_single_value, mock_new_doc
	):
		"""A repair row sends the job worker its Copy BOM, the serial and the serial's own BOM."""
		mock_get_single_value.return_value = "Subcontracting Service"
		common = dict(
			customer="Customer X",
			customer_po="PO-1",
			item_code="Item 1",
			subcontracting_qty=1,
			copy_bom="BOM-NEW-1",
			serial_no="SR-0001",
			serial_id_bom="BOM-SERIAL-1",
			estimated_delivery_date="2026-08-10",
		)
		doc = frappe._dict(
			name="MPLAN-R",
			company="Test Company",
			manufacturing_plan_table=[
				frappe._dict(
					supplier="Supplier A",
					purchase_type="FG Purchase",
					name="MP-R-1",
					**common,
				),
				frappe._dict(
					supplier="Supplier B",
					purchase_type="Subcontracting",
					name="MP-R-2",
					**common,
				),
			],
		)
		po_docs = [MagicMock(), MagicMock()]
		mock_new_doc.side_effect = po_docs
		po_events.make_subcontracting_order(doc)

		for po_doc in po_docs:
			items = [
				c.args[1] for c in po_doc.append.call_args_list if c.args[0] == "items"
			]
			self.assertEqual(len(items), 1)
			self.assertEqual(items[0]["custom_copy_bom"], "BOM-NEW-1")
			self.assertEqual(items[0]["serial_no"], "SR-0001")
			self.assertEqual(items[0]["custom_serial_id_bom"], "BOM-SERIAL-1")

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.get_doc"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.new_doc"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.get_cached_value"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_value"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.get_exchange_rate"
	)
	def test_make_quotation(
		self,
		mock_get_exchange_rate,
		mock_get_value,
		mock_get_cached,
		mock_new_doc,
		mock_get_doc,
	):
		po_doc = DummyPO(
			company="Test Company",
			items=[
				frappe._dict(
					idx=1,
					name="ItemDet-1",
					branch="B1",
					project="P1",
					item_code="Item1",
					qty=1,
					diamond_quality="VVS",
					rate=500,
					custom_copy_bom="BOM-PO-1",
				)
			],
		)
		quotation_doc = DummyQuotation()
		mock_get_doc.side_effect = (
			lambda dt, name=None, **kwargs: po_doc
			if dt == "Purchase Order"
			else (dt if not isinstance(dt, str) else None)
		)
		mock_new_doc.return_value = quotation_doc
		mock_get_cached.return_value = "INR"
		mock_get_value.return_value = "Cust1"
		mock_get_exchange_rate.return_value = 1
		with patch(
			"erpnext.controllers.accounts_controller.get_default_taxes_and_charges"
		) as mock_get_taxes, patch(
			"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.exists",
			return_value=True,
		):
			mock_get_taxes.return_value = {"taxes": []}
			res = po_events.make_quotation("PO-1", None)
			self.assertEqual(res.po_no, "CUST-PO")
			self.assertEqual(len(res.items), 1)
			self.assertEqual(res.ref_customer, "Customer X")
			# The Purchase Order's Copy BOM is the origin of the whole manufacturing chain.
			self.assertEqual(res.items[0]["copy_bom"], "BOM-PO-1")

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.get_doc"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.new_doc"
	)
	def test_make_quotation_without_copy_bom_throws(self, mock_new_doc, mock_get_doc):
		"""A Purchase Order row with no Copy BOM must never reach a Quotation.

		Copy BOM is the origin of the manufacturing chain, so the failure belongs on the
		button the user pressed, not at the far end of the enqueued BOM job.
		"""
		po_doc = DummyPO(
			company="Test Company",
			items=[
				frappe._dict(
					idx=1, name="ItemDet-1", item_code="Item1", qty=1, rate=500
				)
			],
		)
		mock_get_doc.side_effect = (
			lambda dt, name=None, **kwargs: po_doc
			if dt == "Purchase Order"
			else (dt if not isinstance(dt, str) else None)
		)
		mock_new_doc.return_value = DummyQuotation()

		with self.assertRaises(frappe.ValidationError) as ctx:
			po_events.make_quotation("PO-1", None)

		self.assertIn("Copy BOM", str(ctx.exception))

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.get_doc"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.new_doc"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.exists",
		return_value=False,
	)
	def test_make_quotation_unknown_copy_bom_throws(
		self, mock_exists, mock_new_doc, mock_get_doc
	):
		"""A mirrored Purchase Order can name a BOM that was never replicated to this site.

		gke_customization only pushes a BOM when setting_type == "Nova Glow" and
		bom_type == "Template", so this is a real state, not a hypothetical one. It must read
		as a Copy BOM problem rather than a raw DoesNotExistError.
		"""
		po_doc = DummyPO(
			company="Test Company",
			items=[
				frappe._dict(
					idx=1,
					name="ItemDet-1",
					item_code="Item1",
					qty=1,
					rate=500,
					custom_copy_bom="BOM-NOT-HERE",
				)
			],
		)
		mock_get_doc.side_effect = (
			lambda dt, name=None, **kwargs: po_doc
			if dt == "Purchase Order"
			else (dt if not isinstance(dt, str) else None)
		)
		mock_new_doc.return_value = DummyQuotation()

		with self.assertRaises(frappe.ValidationError) as ctx:
			po_events.make_quotation("PO-1", None)

		self.assertIn("BOM-NOT-HERE", str(ctx.exception))

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.exists",
		return_value=True,
	)
	def test_validate_copy_bom_reports_every_bad_row(self, mock_exists):
		"""One round trip to fix a Purchase Order, not one per bad row."""
		mock_exists.side_effect = lambda dt, name: name != "BOM-NOT-HERE"
		po_doc = DummyPO(
			items=[
				frappe._dict(idx=1, item_code="Item1", custom_copy_bom="BOM-OK"),
				frappe._dict(idx=2, item_code="Item2"),
				frappe._dict(idx=3, item_code="Item3", custom_copy_bom="BOM-NOT-HERE"),
			]
		)

		with self.assertRaises(frappe.ValidationError) as ctx:
			po_events.validate_copy_bom(po_doc)

		message = str(ctx.exception)
		self.assertIn("Row #2", message)
		self.assertIn("Row #3", message)
		self.assertIn("BOM-NOT-HERE", message)
		self.assertNotIn("BOM-OK", message)

	def test_set_gst_details_invalid_purchase_type(self):
		po = DummyPO(purchase_type="Invalid Type")
		po_events.set_gst_details(po)
		self.assertNotIn("tax_category", po.__dict__)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_value"
	)
	def test_set_gst_details_missing_state(self, mock_get_value):
		po = DummyPO()
		mock_get_value.return_value = None
		po_events.set_gst_details(po)
		self.assertNotIn("tax_category", po.__dict__)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_value"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.get_all"
	)
	def test_set_gst_details_out_state(self, mock_get_all, mock_get_value):
		po = DummyPO(
			items=[
				frappe._dict(
					item_code="Item1", item_tax_rate="{}", taxable_value=1000.0
				)
			]
		)

		def get_value_side_effect(*args, **kwargs):
			if args[0] == "Address":
				return "24" if args[1] == "Addr1" else "25"
			if args[0] == "Purchase Taxes and Charges Template":
				return "Out State GST"
			return None

		mock_get_value.side_effect = get_value_side_effect

		def get_all_side_effect(*args, **kwargs):
			if args[0] == "Item Tax Template Detail":
				return [frappe._dict(tax_type="Output IGST", tax_rate=3.0)]
			if args[0] == "Purchase Taxes and Charges":
				return [
					frappe._dict(
						charge_type="Actual",
						account_head="IGST",
						description="IGST",
						rate=3.0,
						cost_center="Main",
					)
				]
			return []

		mock_get_all.side_effect = get_all_side_effect

		po_events.set_gst_details(po)
		self.assertEqual(po.tax_category, "Out-State")
		self.assertEqual(po.items[0].igst_rate, 3.0)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_value"
	)
	def test_set_gst_details_no_tax_template(self, mock_get_value):
		po = DummyPO(company="Unknown Company")
		mock_get_value.return_value = "24"
		po_events.set_gst_details(po)
		self.assertNotIn("taxes_and_charges", po.__dict__)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.log_error"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_value"
	)
	def test_set_gst_details_no_taxes_and_charges(self, mock_get_value, mock_log_error):
		po = DummyPO()
		mock_get_value.side_effect = (
			lambda *args, **kw: "24" if args[0] == "Address" else None
		)
		po_events.set_gst_details(po)
		mock_log_error.assert_called_once()
		self.assertNotIn("taxes", po.__dict__)

	def test_update_rate_not_fg_purchase(self):
		po = DummyPO(purchase_type="Subcontracting")
		po_events.update_rate(po)
		self.assertTrue(True)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_value"
	)
	def test_update_rate_no_bom(self, mock_get_value):
		po = DummyPO(
			purchase_type="FG Purchase", items=[DummyPORow(manufacturing_bom=None)]
		)
		po_events.update_rate(po)
		self.assertEqual(_bom_calls(mock_get_value), [])

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.get_doc"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.new_doc"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.get_cached_value"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_value"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.get_exchange_rate"
	)
	def test_make_quotation_different_currency(
		self,
		mock_get_exchange_rate,
		mock_get_value,
		mock_get_cached,
		mock_new_doc,
		mock_get_doc,
	):
		po_doc = DummyPO(company="Test Company", items=[])
		quotation_doc = DummyQuotation(currency="USD")
		mock_get_doc.side_effect = (
			lambda dt, name=None, **kwargs: po_doc
			if dt == "Purchase Order"
			else (dt if not isinstance(dt, str) else None)
		)
		mock_new_doc.return_value = quotation_doc
		mock_get_cached.return_value = "INR"
		mock_get_exchange_rate.return_value = 80.0
		with patch(
			"erpnext.controllers.accounts_controller.get_default_taxes_and_charges"
		) as mock_get_taxes:
			mock_get_taxes.return_value = {"taxes": [{"account_head": "Tax 1"}]}
			res = po_events.make_quotation("PO-1", None)
			self.assertEqual(res.conversion_rate, 80.0)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.get_doc"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.get_cached_value"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_value"
	)
	def test_make_quotation_with_target_doc_string(
		self, mock_get_value, mock_get_cached, mock_get_doc
	):
		po_doc = DummyPO(company="Test Company", items=[])
		quotation_doc = DummyQuotation()
		mock_get_doc.side_effect = (
			lambda dt, name=None, **kwargs: po_doc
			if dt == "Purchase Order"
			else quotation_doc
		)
		mock_get_cached.return_value = "INR"
		with patch(
			"erpnext.controllers.accounts_controller.get_default_taxes_and_charges"
		) as mock_get_taxes:
			mock_get_taxes.return_value = {}
			res = po_events.make_quotation("PO-1", '{"company": "Test Company"}')
			self.assertEqual(res.po_no, "CUST-PO")

	def test_on_cancel(self):
		po_events.on_cancel(frappe._dict())
		self.assertTrue(True)

	def test_update_rate_no_items_is_a_noop(self):
		"""An FG Purchase order with an empty item table must not throw.

		Was ``test_update_rate_is_new``, which asserted nothing: ``update_rate`` has
		no ``is_new`` guard -- its only early return is the ``purchase_type`` check --
		so the flag it passed was never read. What is worth pinning is that
		``_quotation_rates`` tolerates an order with no rows, since it iterates
		``doc.items`` before the main loop can short-circuit.
		"""
		po = DummyPO(purchase_type="FG Purchase")
		po_events.update_rate(po)
		self.assertEqual(po.items, [])

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_value"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.get_all"
	)
	def test_set_gst_details_skip_rcm_and_input(self, mock_get_all, mock_get_value):
		po = DummyPO(
			items=[
				frappe._dict(
					item_code="Item1", item_tax_rate="{}", taxable_value=1000.0
				)
			]
		)
		mock_get_value.side_effect = (
			lambda *args, **kw: "24" if args[0] == "Address" else "In State GST"
		)
		mock_get_all.side_effect = (
			lambda *args, **kw: [
				frappe._dict(tax_type="Output CGST - RCM", tax_rate=1.5),
				frappe._dict(tax_type="Input CGST", tax_rate=1.5),
				frappe._dict(tax_type="Output CGST", tax_rate=5.0),
			]
			if args[0] == "Item Tax Template Detail"
			else []
		)
		po_events.set_gst_details(po)
		self.assertEqual(po.items[0].cgst_rate, 5.0)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_value"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.get_all"
	)
	def test_set_gst_details_empty_item_code(self, mock_get_all, mock_get_value):
		po = DummyPO(
			items=[
				frappe._dict(item_code=None, item_tax_rate="{}", taxable_value=1000.0)
			]
		)
		mock_get_value.side_effect = (
			lambda *args, **kw: "24" if args[0] == "Address" else "In State GST"
		)
		mock_get_all.return_value = []
		po_events.set_gst_details(po)
		self.assertEqual(po.items[0].get("cgst_rate", None), None)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_value"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.get_all"
	)
	def test_set_gst_details_no_items(self, mock_get_all, mock_get_value):
		po = DummyPO(items=[], taxes=[])
		mock_get_value.side_effect = (
			lambda *args, **kw: "24" if args[0] == "Address" else "In State GST"
		)
		mock_get_all.return_value = []
		po_events.set_gst_details(po)
		self.assertEqual(po.get("taxes", []), [])

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_value"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.get_all"
	)
	def test_set_gst_details_missing_item_tax_rate(self, mock_get_all, mock_get_value):
		po = DummyPO(
			items=[
				frappe._dict(
					item_code="Item1", item_tax_rate=None, taxable_value=1000.0
				)
			]
		)
		mock_get_value.side_effect = (
			lambda *args, **kw: "24" if args[0] == "Address" else "In State GST"
		)
		mock_get_all.return_value = []
		po_events.set_gst_details(po)
		self.assertEqual(po.items[0].cgst_rate, 0.0)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_value"
	)
	def test_update_rate_multiple_items_same_bom(self, mock_get_value):
		po = DummyPO(
			purchase_type="FG Purchase",
			items=[
				DummyPORow(manufacturing_bom="BOM-1", metal_amount=1000),
				DummyPORow(manufacturing_bom="BOM-1", metal_amount=2000),
			],
		)
		mock_get_value.side_effect = _bom_state_only(
			frappe._dict(
				making_fg_purchase=100,
				finding_bom_amount=50,
				diamond_fg_purchase=200,
				gemstone_fg_purchase=10,
				certification_amount=5,
				freight_amount=15,
				hallmarking_amount=20,
				custom_duty_amount=0,
			)
		)
		po_events.update_rate(po)
		# One BOM state snapshot, reused: both rows get the same component sum, and
		# their differing metal_amount does not enter the rate.
		self.assertEqual(len(_bom_calls(mock_get_value)), 1)
		self.assertEqual(po.items[0].rate, 350)
		self.assertEqual(po.items[1].rate, 350)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.new_doc"
	)
	def test_make_subcontracting_order_empty_plan_table(self, mock_new_doc):
		doc = frappe._dict(
			name="MPLAN-2", company="Test Company", manufacturing_plan_table=[]
		)
		po_events.make_subcontracting_order(doc)
		mock_new_doc.assert_not_called()

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.new_doc"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_single_value"
	)
	def test_make_subcontracting_order_fg_purchase_schedule_date_fallback(
		self, mock_get_single_value, mock_new_doc
	):
		mock_get_single_value.return_value = "Subcontracting Service"
		doc = frappe._dict(
			name="MPLAN-3",
			company="Test Company",
			manufacturing_plan_table=[
				frappe._dict(
					supplier="Supplier A",
					customer="Customer X",
					purchase_type="FG Purchase",
					customer_po="PO-1",
					item_code="Item 1",
					subcontracting_qty=2,
					manufacturing_bom="BOM-1",
					diamond_quality="VVS",
					child_po="CPO-1",
					name="MP-Det-1",
				)
			],
		)
		mock_po = MagicMock()
		mock_po.transaction_date = "2026-08-01"
		mock_new_doc.return_value = mock_po
		po_events.make_subcontracting_order(doc)
		self.assertEqual(mock_po.schedule_date, "2026-08-01")

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.get_doc"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.new_doc"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.get_cached_value"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_value"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.get_exchange_rate"
	)
	def test_make_quotation_missing_item_fields(
		self,
		mock_get_exchange_rate,
		mock_get_value,
		mock_get_cached,
		mock_new_doc,
		mock_get_doc,
	):
		po_doc = DummyPO(
			items=[
				frappe._dict(
					idx=1,
					name="ItemDet-1",
					item_code="Item1",
					qty=1,
					rate=500,
					custom_copy_bom="BOM-PO-1",
				)
			]
		)
		quotation_doc = DummyQuotation()
		mock_get_doc.side_effect = (
			lambda dt, name=None, **kwargs: po_doc
			if dt == "Purchase Order"
			else (dt if not isinstance(dt, str) else None)
		)
		mock_new_doc.return_value = quotation_doc
		mock_get_cached.return_value = "INR"
		mock_get_exchange_rate.return_value = 1
		with patch(
			"erpnext.controllers.accounts_controller.get_default_taxes_and_charges"
		) as mock_get_taxes, patch(
			"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.exists",
			return_value=True,
		):
			mock_get_taxes.return_value = {"taxes": []}
			res = po_events.make_quotation("PO-2", None)
			self.assertEqual(res.items[0].get("branch"), None)
			self.assertEqual(res.items[0]["item_code"], "Item1")

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_value"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.get_all"
	)
	def test_set_gst_details_invalid_json_tax_rate(self, mock_get_all, mock_get_value):
		po = DummyPO(
			items=[
				frappe._dict(
					item_code="Item1",
					item_tax_rate="INVALID JSON",
					taxable_value=1000.0,
				)
			]
		)
		mock_get_value.side_effect = (
			lambda *args, **kw: "24" if args[0] == "Address" else "In State GST"
		)
		mock_get_all.return_value = [
			frappe._dict(
				charge_type="Actual",
				account_head="CGST",
				description="CGST",
				rate=1.5,
				cost_center="Main",
			)
		]
		try:
			po_events.set_gst_details(po)
		except Exception:
			pass

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_value"
	)
	def test_set_gst_details_missing_customer_state(self, mock_get_value):
		po = DummyPO(supplier_address="Addr1", company_address="Addr2")
		mock_get_value.side_effect = (
			lambda *args, **kw: None if args[1] == "Addr1" else "24"
		)
		po_events.set_gst_details(po)
		self.assertNotIn("tax_category", po.__dict__)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_value"
	)
	def test_set_gst_details_missing_company_state(self, mock_get_value):
		po = DummyPO(supplier_address="Addr1", company_address="Addr2")
		mock_get_value.side_effect = (
			lambda *args, **kw: "24" if args[1] == "Addr1" else None
		)
		po_events.set_gst_details(po)
		self.assertNotIn("tax_category", po.__dict__)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_value"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.get_all"
	)
	def test_set_gst_details_subcontracting_template(
		self, mock_get_all, mock_get_value
	):
		po = DummyPO(
			purchase_type="Subcontracting",
			items=[
				frappe._dict(item_code="I1", taxable_value=100.0, item_tax_rate="{}")
			],
		)
		mock_get_value.side_effect = (
			lambda *args, **kw: "24" if args[0] == "Address" else "Temp"
		)
		mock_get_all.return_value = []
		po_events.set_gst_details(po)
		self.assertEqual(po.tax_category, "In-State")
		self.assertEqual(po.taxes_and_charges, "Temp")

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_value"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.get_all"
	)
	def test_set_gst_details_branch_purchase_template(
		self, mock_get_all, mock_get_value
	):
		po = DummyPO(
			purchase_type="Branch Purchase",
			company="KG GK Jewellers Private Limited",
			items=[
				frappe._dict(item_code="I1", taxable_value=100.0, item_tax_rate="{}")
			],
		)
		mock_get_value.side_effect = (
			lambda *args, **kw: "24" if args[0] == "Address" else "Temp"
		)
		mock_get_all.return_value = []
		po_events.set_gst_details(po)
		self.assertEqual(po.taxes_and_charges, "Temp")

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_value"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.get_all"
	)
	def test_set_gst_details_other_tax_type(self, mock_get_all, mock_get_value):
		po = DummyPO(
			items=[
				frappe._dict(item_code="I1", item_tax_rate="{}", taxable_value=100.0)
			]
		)
		mock_get_value.side_effect = (
			lambda *args, **kw: "24" if args[0] == "Address" else "Temp"
		)
		mock_get_all.side_effect = (
			lambda *args, **kw: [frappe._dict(tax_type="Output CESS", tax_rate=10.0)]
			if args[0] == "Item Tax Template Detail"
			else []
		)
		po_events.set_gst_details(po)
		self.assertEqual(po.items[0].cgst_rate, 0.0)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_value"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.get_all"
	)
	def test_set_gst_details_item_tax_rate_override(self, mock_get_all, mock_get_value):
		# Rate now comes from "Item Tax Template Detail" (the item's real
		# Item Tax Template), not from item.item_tax_rate -- that field is
		# computed by core ERPNext's update_item_tax_map(), which silently
		# backfills any account head the template doesn't define with the
		# stale Purchase Taxes and Charges Template rate, so it can't be
		# trusted as the source of truth. See sync_tax_row_rate_with_item()
		# in doc_events/purchase_invoice.py for the same fix.
		po = DummyPO(
			items=[frappe._dict(item_code="I1", taxable_value=1000.0)], taxes=[]
		)
		mock_get_value.side_effect = (
			lambda *args, **kw: "24" if args[0] == "Address" else "Temp"
		)

		def get_all_side_effect(doctype, filters=None, **kw):
			if doctype == "Purchase Taxes and Charges":
				return [
					frappe._dict(
						charge_type="Actual",
						account_head="Input CGST_ACC",
						description="CGST",
						rate=9.0,
						cost_center="Main",
						add_deduct_tax="Add",
					)
				]
			if doctype == "Item Tax Template Detail":
				return [frappe._dict(tax_type="Input CGST_ACC", tax_rate=2.5)]
			return []

		mock_get_all.side_effect = get_all_side_effect
		po_events.set_gst_details(po)
		self.assertEqual(po.taxes[0]["rate"], 2.5)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_value"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.get_all"
	)
	def test_set_gst_details_multiple_tax_rows_total_override(
		self, mock_get_all, mock_get_value
	):
		po = DummyPO(
			items=[
				frappe._dict(item_code="I1", item_tax_rate="{}", taxable_value=1000.0)
			]
		)
		mock_get_value.side_effect = (
			lambda *args, **kw: "24" if args[0] == "Address" else "Temp"
		)
		mock_get_all.side_effect = (
			lambda *args, **kw: [
				frappe._dict(
					charge_type="Actual",
					account_head="CGST",
					description="CGST",
					rate=5.0,
					cost_center="Main",
				),
				frappe._dict(
					charge_type="Actual",
					account_head="SGST",
					description="SGST",
					rate=10.0,
					cost_center="Main",
				),
			]
			if args[0] == "Purchase Taxes and Charges"
			else []
		)
		po_events.set_gst_details(po)
		self.assertEqual(len(po.taxes), 2)
		self.assertEqual(po.taxes[0]["rate"], 5.0)
		self.assertEqual(po.taxes[1]["rate"], 10.0)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.new_doc"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_single_value"
	)
	def test_make_subcontracting_order_other_purchase_type(
		self, mock_get_single_value, mock_new_doc
	):
		mock_get_single_value.return_value = "Subcontracting Service"
		doc = frappe._dict(
			name="MPLAN-5",
			company="Test",
			manufacturing_plan_table=[
				frappe._dict(
					supplier="Supp A",
					purchase_type="Unknown Type",
					estimated_delivery_date="2026-08-10",
					item_code="FG1",
					subcontracting_qty=1,
				)
			],
		)
		mock_po = MagicMock()
		mock_new_doc.return_value = mock_po
		po_events.make_subcontracting_order(doc)
		self.assertEqual(mock_po.is_subcontracted, 1)

	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.get_doc"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.new_doc"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.get_cached_value"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.frappe.db.get_value"
	)
	@patch(
		"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.get_exchange_rate"
	)
	def test_make_quotation_empty_items(
		self,
		mock_get_exchange_rate,
		mock_get_value,
		mock_get_cached,
		mock_new_doc,
		mock_get_doc,
	):
		po_doc = DummyPO(
			name="PO-3", custom_customer_po="CUST-3", company="Test", items=[]
		)
		mock_get_doc.side_effect = (
			lambda dt, name=None, **kwargs: po_doc
			if dt == "Purchase Order"
			else (dt if not isinstance(dt, str) else None)
		)
		mock_new_doc.return_value = DummyQuotation()
		mock_get_cached.return_value = "INR"
		with patch(
			"erpnext.controllers.accounts_controller.get_default_taxes_and_charges"
		) as mock_get_taxes:
			mock_get_taxes.return_value = {}
			res = po_events.make_quotation("PO-3", None)
			self.assertEqual(len(res.items), 0)


class TestSubcontractingOrderCopyBom(UnitTestCase):
	"""The Purchase Order a Manufacturing Plan raises carries each row's Copy BOM.

	KGGK's Quotation from the mirrored PO refuses a row without `custom_copy_bom`
	("Copy BOM is not set on Purchase Order"), so both kinds of PO row must have it.
	"""

	def _po_rows(self, plan_rows):
		pos = []

		def new_po(doctype):
			po = MagicMock()
			pos.append(po)
			return po

		doc = frappe._dict(
			name="MPLAN-1", company="Test Company", manufacturing_plan_table=plan_rows
		)
		with (
			patch.object(po_events.frappe, "new_doc", side_effect=new_po),
			patch.object(
				po_events.frappe.db,
				"get_single_value",
				return_value="Subcontracting Service",
			),
		):
			po_events.make_subcontracting_order(doc)

		return [call.args[1] for po in pos for call in po.append.call_args_list]

	def _plan_row(self, **kwargs):
		row = frappe._dict(
			supplier="Supplier A",
			customer="Customer X",
			customer_po="PO-1",
			item_code="Item 1",
			subcontracting_qty=2,
			manufacturing_bom="BOM-MFG-1",
			copy_bom="BOM-COPY-1",
			diamond_quality="VVS",
			estimated_delivery_date="2026-10-20",
			child_po="CPO-1",
			name="MP-Det-1",
		)
		row.update(kwargs)
		return row

	def test_fg_purchase_row_carries_copy_bom(self):
		(item,) = self._po_rows([self._plan_row(purchase_type="FG Purchase")])
		self.assertEqual(item["custom_copy_bom"], "BOM-COPY-1")
		self.assertEqual(item["manufacturing_bom"], "BOM-MFG-1")

	def test_subcontracting_row_carries_copy_bom_of_the_fg_item(self):
		(item,) = self._po_rows([self._plan_row(purchase_type="Subcontracting")])
		self.assertEqual(item["item_code"], "Subcontracting Service")
		self.assertEqual(item["fg_item"], "Item 1")
		self.assertEqual(item["custom_copy_bom"], "BOM-COPY-1")

	def test_each_row_keeps_its_own_copy_bom(self):
		items = self._po_rows(
			[
				self._plan_row(purchase_type="FG Purchase", copy_bom="BOM-COPY-1"),
				self._plan_row(
					purchase_type="FG Purchase",
					item_code="Item 2",
					copy_bom="BOM-COPY-2",
					name="MP-Det-2",
				),
			]
		)
		self.assertEqual(
			{i["item_code"]: i["custom_copy_bom"] for i in items},
			{"Item 1": "BOM-COPY-1", "Item 2": "BOM-COPY-2"},
		)

	def test_manufacturing_plan_row_stores_copy_bom(self):
		field = frappe.get_meta("Manufacturing Plan Table").get_field("copy_bom")
		self.assertIsNotNone(field)
		self.assertEqual(
			(field.fieldtype, field.options, field.read_only), ("Link", "BOM", 1)
		)
