# Copyright (c) 2024, Nirali and Contributors
# See license.txt

from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase

from jewellery_erpnext.jewellery_erpnext.doctype.main_slip.main_slip import (
	get_item_loss_item,
)
from jewellery_erpnext.utils import set_items_from_attribute


class TestGemstoneConversion(IntegrationTestCase):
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
		cls.company = frappe.get_value("Company", "Test_Company", "name")

	def test_set_items_from_attribute_is_idempotent(self):
		"""When the loss/target variant already exists but get_variant() fails to
		match it (template has fewer attributes than the source item), the helper
		must return the existing Item instead of re-inserting it and raising
		DuplicateEntryError."""
		attributes = [
			{"item_attribute": "Gemstone Type", "attribute_value": "Synthetic"}
		]
		existing = frappe.get_doc({"doctype": "Item", "item_code": "GL-EXISTING-TEST"})

		created_variant = MagicMock()
		created_variant.item_code = "GL-EXISTING-TEST"
		created_variant.attributes = []

		with patch("jewellery_erpnext.utils.get_variant", return_value=None), patch(
			"jewellery_erpnext.utils.create_variant", return_value=created_variant
		), patch("frappe.db.exists", return_value="GL-EXISTING-TEST"), patch(
			"frappe.get_doc", return_value=existing
		):
			result = set_items_from_attribute("GL", attributes)

		self.assertIs(result, existing)
		created_variant.save.assert_not_called()

	def test_unconfigured_loss_type_raises_instead_of_source_item(self):
		"""When the selected loss type has no Variant Loss Table mapping for the
		variant, get_item_loss_item must raise a clear error rather than silently
		falling back to the source's own template (which resolves to the source
		item and trips 'Same Item should not allow')."""
		with patch("frappe.db.get_value", return_value=None) as mock_get_value, patch(
			"jewellery_erpnext.utils.set_items_from_attribute"
		) as mock_set_items:
			with self.assertRaises(frappe.ValidationError):
				get_item_loss_item(
					self.company,
					"G-BUS-SQR-SYN-AD-5.00*5.00 MM-FC-35-PC",
					"G",
					"Missing",
				)
		# It must fail at the Variant Loss Table lookup, never reaching item creation.
		# frappe.throw / translation also call frappe.db.get_value, so count only the
		# Variant Loss Table lookups instead of every call.
		loss_table_lookups = [
			c
			for c in mock_get_value.call_args_list
			if c.args[:1] == ("Variant Loss Table",)
		]
		self.assertEqual(len(loss_table_lookups), 1)
		mock_set_items.assert_not_called()
