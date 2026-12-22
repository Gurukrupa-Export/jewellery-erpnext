from unittest.mock import MagicMock, patch

import frappe
from erpnext.selling.doctype.quotation.quotation import make_sales_order
from frappe.model.workflow import apply_workflow
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days
from gke_customization.gke_order_forms.doctype.order.order import make_quotation_batch

from jewellery_erpnext.jewellery_erpnext.doc_events.quotation import (
	create_tracking_bom_directly,
)
from jewellery_erpnext.jewellery_erpnext.doc_events.sales_order import (
	_get_bom_context,
	_keep_customer_item_flags,
	before_submit,
	validate_sales_type,
)
from jewellery_erpnext.jewellery_erpnext.tests.test_quotation import (
	create_order,
)
from jewellery_erpnext.patches.add_sales_order_precision_fields import (
	execute as provision_precision_fields,
)
from jewellery_erpnext.patches.split_sales_order_finding_weight import (
	execute as split_finding_weight,
)


class TestSalesOrder(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		cls.branch = frappe.get_value("Branch", {"branch_name": "Test Branch"}, "name")
		cls.department = frappe.get_value(
			"Department",
			{"department_name": "Test_Department", "company": "Test_Company"},
			"name",
		)
		cls.warehouse = frappe.get_value(
			"Warehouse", {"warehouse_name": "Test_Warehouse"}, "name"
		)

	def test_sales_order(self):
		create_quotation(self)
		quotation = frappe.get_value(
			"Quotation", {"workflow_state": "Submitted"}, "name"
		)
		sales_order = make_sales_order(quotation)
		sales_order.sales_type = "Finished Goods"
		sales_order.delivery_date = add_days(sales_order.transaction_date, 3)
		sales_order.custom_diamond_quality = "EF-VVS"
		for row in sales_order.items:
			row.bom_rate = 150000
			row.gold_bom_rate = 120000
			row.diamond_bom_rate = 25000
			row.making_charges = 5000
			row.rate = 150000
			if not row.warehouse:
				row.warehouse = self.warehouse
		sales_order.save()

		for row in sales_order.items:
			self.assertEqual(
				frappe.get_value(
					"Tracking Bom", row.custom_tracking_bom, "reference_doctype"
				),
				"Sales Order",
			)
			self.assertEqual(
				sales_order.name,
				frappe.get_value(
					"Tracking Bom", row.custom_tracking_bom, "reference_docname"
				),
			)
		sales_order.submit()

	def test_validate_sales_type_mandatory(self):
		from jewellery_erpnext.jewellery_erpnext.doc_events import (
			sales_order as so_events,
		)

		class Dummy:
			pass

		d = Dummy()
		d.items = []
		d.sales_type = None
		with self.assertRaises(frappe.ValidationError):
			so_events.validate_sales_type(d)

	def test_set_company_address_from_branch_overrides_default_company_address(self):
		# Regression: core ERPNext's default company-address picker only
		# respects a single "Is Primary Address" company Address, ignoring
		# which branch a Sales Order is actually raised from. On a
		# multi-branch company this let company_address default to a
		# different branch's (e.g. Chennai's) address even when branch was
		# Surat, so India Compliance compared the wrong GSTIN pair and
		# threw "Company GSTIN and Party GSTIN are same" the moment the
		# customer's own address happened to be that same primary address.
		from jewellery_erpnext.jewellery_erpnext.doc_events import (
			sales_order as so_events,
		)

		d = type("SO", (), {})()
		d.branch = "Surat Factory"
		d.company_address = "Gurukrupa Export Private Limited - Chennai-Billing"

		with patch(
			"jewellery_erpnext.jewellery_erpnext.doc_events.sales_order.frappe.db.get_value",
			return_value="Gurukrupa Export Private Limited - Surat Factory-Billing",
		):
			so_events.set_company_address_from_branch(d)

		self.assertEqual(
			d.company_address,
			"Gurukrupa Export Private Limited - Surat Factory-Billing",
		)

	def test_set_company_address_from_branch_noop_without_branch(self):
		from jewellery_erpnext.jewellery_erpnext.doc_events import (
			sales_order as so_events,
		)

		d = type("SO", (), {})()
		d.branch = None
		d.company_address = "Some Existing Address"

		so_events.set_company_address_from_branch(d)

		self.assertEqual(d.company_address, "Some Existing Address")

	def test_validate_snc_sets_reserved_on_save_and_active_on_cancel(self):
		from jewellery_erpnext.jewellery_erpnext.doc_events import (
			sales_order as so_events,
		)

		so = type("SO", (), {})()
		so.items = [
			type("I", (), {"serial_no": "SRL-A", "bom": "BOM-A"})(),
			type("I", (), {"serial_no": "SRL-B", "bom": "BOM-B"})(),
		]

		def assert_one_update(setv, status):
			# One UPDATE for all serials, not one per row.
			setv.assert_called_once()
			doctype, names, values = setv.call_args.args
			self.assertEqual((doctype, values), ("Serial No", {"status": status}))
			self.assertCountEqual(names, ["SRL-A", "SRL-B"])

		with patch(
			"jewellery_erpnext.jewellery_erpnext.doc_events.sales_order.set_value_for_names"
		) as setv:
			so.docstatus = 0
			so_events.validate_snc(so)
			assert_one_update(setv, "Reserved")

			setv.reset_mock()
			so.docstatus = 2
			so_events.validate_snc(so)
			assert_one_update(setv, "Active")

			setv.reset_mock()
			so.items = [type("I", (), {"serial_no": None, "bom": "BOM-C"})()]
			so_events.validate_snc(so)
			setv.assert_not_called()

	def test_validate_quotation_item_copies_from_quotation_when_empty(self):
		from jewellery_erpnext.jewellery_erpnext.doc_events import (
			sales_order as so_events,
		)

		class Parent:
			def __init__(self):
				self.custom_invoice_item = []
				self.items = [type("I", (), {"prevdoc_docname": "QTN-1"})()]

			def append(self, table, row):
				self.custom_invoice_item.append(row)

		p = Parent()
		with patch(
			"jewellery_erpnext.jewellery_erpnext.doc_events.sales_order.frappe.get_all"
		) as ga:
			ga.return_value = [
				frappe._dict(
					parent="QTN-1",
					item_code="X",
					item_name="X",
					uom="Nos",
					qty=2,
					rate=5,
					amount=10,
				)
			]
			so_events.validate_quotation_item(p)
			self.assertEqual(len(p.custom_invoice_item), 1)
			self.assertEqual(p.custom_invoice_item[0]["item_code"], "X")

	def test_validate_sales_type_with_valid_sales_type_and_(self):
		so = frappe.new_doc("Sales Order")
		so.customer = "Test_Customer"
		so.sales_type = ""
		so.company = "Test_Company"

		with self.assertRaises(frappe.ValidationError):
			validate_sales_type(so)

		with self.assertRaises(frappe.ValidationError):
			before_submit(so, self)

	def tearDown(self):
		return super().tearDown()


_SO_MODULE = "jewellery_erpnext.jewellery_erpnext.doc_events.sales_order"


class TestSalesOrderSplitFindingWeight(IntegrationTestCase):
	FIELDS = ("custom_chain_finding_weight", "custom_other_finding_weight")

	def test_patch_provisions_split_finding_fields(self):
		# Idempotent: a re-run must not add another column break.
		split_finding_weight()
		split_finding_weight()

		for doctype in ("Sales Order", "Sales Order Item"):
			meta = frappe.get_meta(doctype)
			for fieldname in self.FIELDS:
				self.assertIsNotNone(
					meta.get_field(fieldname), f"{doctype}.{fieldname}"
				)
				self.assertTrue(frappe.db.has_column(doctype, fieldname))

		so_meta = frappe.get_meta("Sales Order")
		if not so_meta.get_field("custom_finding_weight"):
			# Fresh site (CI): the legacy weight block in custom_fields/*.json is never
			# installed, so there is nothing to hide or re-lay out.
			return

		self.assertTrue(so_meta.get_field("custom_finding_weight").hidden)
		item_finding = frappe.get_meta("Sales Order Item").get_field(
			"custom_finding_weight"
		)
		if item_finding:
			self.assertFalse(item_finding.hidden)

		# 5 columns x 2 rows: exactly four column breaks in the weight block.
		breaks = frappe.get_all(
			"Custom Field",
			filters={"dt": "Sales Order", "fieldname": ["like", "custom_weight_col_%"]},
			pluck="fieldname",
		)
		self.assertEqual(len(breaks), 4)


class TestKeepCustomerItemFlags(IntegrationTestCase):
	"""Outwork ticks made in the Edit BOM dialog survive the rebuild from the serial's BOM."""

	def _doc(self, metal=1, diamond=2, gemstone=0):
		return frappe._dict(
			metal_detail=[frappe._dict(is_customer_item=0) for _ in range(metal)],
			diamond_detail=[frappe._dict(is_customer_item=0) for _ in range(diamond)],
			gemstone_detail=[frappe._dict(is_customer_item=0) for _ in range(gemstone)],
		)

	def _run(self, doc, previous):
		def get_all(child_doctype, filters, **kwargs):
			return previous[filters["parentfield"]]

		with patch(f"{_SO_MODULE}.frappe.get_all", side_effect=get_all):
			_keep_customer_item_flags(doc, "BOM-PREVIOUS")

	def test_flags_copied_by_position(self):
		doc = self._doc()
		self._run(
			doc, {"metal_detail": [1], "diamond_detail": [0, 1], "gemstone_detail": []}
		)

		self.assertEqual([r.is_customer_item for r in doc.metal_detail], [1])
		self.assertEqual([r.is_customer_item for r in doc.diamond_detail], [0, 1])

	def test_table_with_changed_row_count_is_left_alone(self):
		doc = self._doc(diamond=2)
		self._run(
			doc,
			{"metal_detail": [1], "diamond_detail": [1, 1, 1], "gemstone_detail": []},
		)

		self.assertEqual([r.is_customer_item for r in doc.metal_detail], [1])
		self.assertEqual([r.is_customer_item for r in doc.diamond_detail], [0, 0])


class TestSalesOrderPrecisionFields(IntegrationTestCase):
	def test_patch_provisions_precision_fields(self):
		# Idempotent: a no-op once the fields already exist.
		provision_precision_fields()

		meta = frappe.get_meta("Sales Order")
		for fieldname in (
			"custom_precision",
			"custom_precision_for_stone",
			"custom_precision_for_gemstone",
		):
			self.assertTrue(
				meta.has_field(fieldname),
				f"Sales Order.{fieldname} is missing -- _get_bom_context would raise "
				"AttributeError on every Sales Order save",
			)
			self.assertTrue(
				frappe.db.has_column("Sales Order", fieldname),
				f"Sales Order.{fieldname} column is missing on the DB",
			)

	def test_bom_context_defaults_to_3_when_override_off(self):
		# Customer precision fields all unset (None) and no SO override checkbox.
		with patch(
			f"{_SO_MODULE}.frappe.db.get_single_value", MagicMock(return_value=3)
		), patch(
			f"{_SO_MODULE}.frappe.db.get_value",
			MagicMock(return_value=("Internal", 3, None, None, None, None)),
		):
			ctx = _get_bom_context(frappe._dict(customer="Test"))

		# .get("custom_precision") is falsy -> Customer value (None) -> default 3
		self.assertEqual(ctx.metal_precision, 3)
		self.assertEqual(ctx.stone_precision, 3)

	def test_bom_context_honours_customer_value_when_override_off(self):
		with patch(
			f"{_SO_MODULE}.frappe.db.get_single_value", MagicMock(return_value=3)
		), patch(
			f"{_SO_MODULE}.frappe.db.get_value",
			MagicMock(return_value=("Internal", 4, 5, 6, None, None)),
		):
			ctx = _get_bom_context(frappe._dict(customer="Test"))

		# Override off -> the Customer's configured metal/stone precision wins.
		self.assertEqual(ctx.metal_precision, 5)
		self.assertEqual(ctx.stone_precision, 6)
		self.assertEqual(ctx.gemstone_precision, 6)

	def test_bom_context_override_forces_2(self):
		so = frappe._dict(
			customer="Test", custom_precision=1, custom_precision_for_stone=1
		)
		with patch(
			f"{_SO_MODULE}.frappe.db.get_single_value", MagicMock(return_value=3)
		), patch(
			f"{_SO_MODULE}.frappe.db.get_value",
			MagicMock(return_value=("Internal", 4, 5, 6, None, None)),
		):
			ctx = _get_bom_context(so)

		# Checkbox on -> forced 2 regardless of the Customer value.
		self.assertEqual(ctx.metal_precision, 2)
		self.assertEqual(ctx.stone_precision, 2)
		self.assertEqual(ctx.gemstone_precision, 2)

	def test_bom_context_gemstone_override_leaves_diamond_alone(self):
		so = frappe._dict(customer="Test", custom_precision_for_gemstone=1)
		with patch(
			f"{_SO_MODULE}.frappe.db.get_single_value", MagicMock(return_value=3)
		), patch(
			f"{_SO_MODULE}.frappe.db.get_value",
			MagicMock(return_value=("Internal", 4, 5, 6, None, None)),
		):
			ctx = _get_bom_context(so)

		self.assertEqual(ctx.gemstone_precision, 2)
		self.assertEqual(ctx.stone_precision, 6)

	def test_bom_context_does_not_raise_when_field_absent(self):
		# A bare doc with no custom_precision attribute must not crash the read.
		with patch(
			f"{_SO_MODULE}.frappe.db.get_single_value", MagicMock(return_value=3)
		), patch(
			f"{_SO_MODULE}.frappe.db.get_value",
			MagicMock(return_value=("Internal", 3, None, None, None, None)),
		):
			try:
				ctx = _get_bom_context(frappe._dict(customer="Test"))
			except AttributeError as e:
				self.fail(f"_get_bom_context raised on absent override field: {e}")

		self.assertEqual(ctx.metal_precision, 3)


def create_quotation(self):
	create_order(self)
	order = frappe.db.get_value(
		"Order",
		{
			"customer_code": "Test_Customer_External",
			"item": ["is", "set"],
			"workflow_state": "Approved",
			"docstatus": 1,
		},
		"name",
		order_by="creation desc",
	)
	quotation = make_quotation_batch([order])
	quotation.branch = self.branch
	quotation.custom_sales_type = "Finished Goods"
	quotation.gold_rate_with_gst = 15000
	quotation.custom_customer_gold = "No"
	quotation.custom_customer_diamond = "No"
	quotation.custom_customer_stone = "No"
	quotation.custom_customer_good = "No"
	quotation.custom_customer_finding = "No"
	quotation.diamond_quality = "EF-VVS"
	quotation.items[0].diamond_quality = "EF-VVS"
	quotation.selling_price_list = "Standard Selling"
	quotation.price_list_currency = "INR"
	quotation.plc_conversion_rate = 1
	quotation.save()

	apply_workflow(quotation, "Create BOM")
	create_tracking_bom_directly(quotation)
	quotation.reload()

	apply_workflow(quotation, "Submit")


class TestSetValueForNames(IntegrationTestCase):
	"""``jewellery_erpnext.utils.set_value_for_names``: one UPDATE, per-name cache clears."""

	@classmethod
	def setUpClass(cls):
		pass

	def test_one_update_and_a_cache_clear_per_name_only(self):
		from jewellery_erpnext import utils

		with patch.object(utils.frappe.db, "sql") as sql, patch.object(
			utils.frappe, "clear_document_cache"
		) as clear, patch.object(utils.frappe.cache, "delete_keys") as delete_keys:
			utils.set_value_for_names(
				"Serial No", ["SRL-A", "SRL-B", "SRL-A", None], {"status": "Reserved"}
			)
		sql.assert_called_once()
		statement = str(sql.call_args.args[0])
		self.assertIn("UPDATE `tabSerial No`", statement)
		for column in ("`status`", "`modified`", "`modified_by`"):
			self.assertIn(column, statement)
		# Duplicates and blanks dropped; only these documents' cache is cleared --
		# never the whole doctype (a Redis KEYS scan over the entire cache).
		self.assertEqual(
			clear.call_args_list,
			[(("Serial No", "SRL-A"),), (("Serial No", "SRL-B"),)],
		)
		delete_keys.assert_not_called()

	def test_update_modified_false_leaves_the_timestamp(self):
		from jewellery_erpnext import utils

		with patch.object(utils.frappe.db, "sql") as sql, patch.object(
			utils.frappe, "clear_document_cache"
		):
			utils.set_value_for_names(
				"Serial No", ["SRL-A"], {"status": "Active"}, update_modified=False
			)
		statement = str(sql.call_args.args[0])
		self.assertNotIn("`modified`", statement)

	def test_no_names_does_nothing(self):
		from jewellery_erpnext import utils

		with patch.object(utils.frappe.db, "sql") as sql, patch.object(
			utils.frappe, "clear_document_cache"
		) as clear:
			utils.set_value_for_names("Serial No", [], {"status": "Active"})
			utils.set_value_for_names("Serial No", [None, ""], {"status": "Active"})
		sql.assert_not_called()
		clear.assert_not_called()
