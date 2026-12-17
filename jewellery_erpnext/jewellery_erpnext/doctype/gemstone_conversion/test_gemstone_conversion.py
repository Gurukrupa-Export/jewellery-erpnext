# Copyright (c) 2024, Nirali and Contributors
# See license.txt

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase

from jewellery_erpnext.jewellery_erpnext.doctype.gemstone_conversion.gemstone_conversion import (
	GemstoneConversion,
	get_loss_item,
	validate_gemstone_item,
)
from jewellery_erpnext.jewellery_erpnext.doctype.main_slip.main_slip import (
	get_item_loss_item,
)
from jewellery_erpnext.utils import set_items_from_attribute

GEMSTONE_CONVERSION_MODULE = "jewellery_erpnext.jewellery_erpnext.doctype.gemstone_conversion.gemstone_conversion"

SOURCE_ITEM = "G-GRS-PR-SEP-X-6.00*4.00 MM-FC-60-PC"

# The eight attributes carried by a real gemstone variant, taken from SOURCE_ITEM.
SOURCE_ATTRIBUTES = {
	"Gemstone Type": "Green Stone",
	"Stone Shape": "Pear",
	"Gemstone Quality": "Semi-Precious",
	"Gemstone Grade": "Onyx",
	"Gemstone Size": "6.00*4.00 MM",
	"Cut or Cab": "Faceted",
	"Gemstone PR": "60",
	"Per Pc or Per Carat": "Per Carat",
}

# Immediate lower / higher Gemstone PR values around the source's 60.
SOURCE_PR_NEIGHBOURS = [55.0, 65.0]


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


class TestGemstoneItemAttributeValidation(IntegrationTestCase):
	"""validate_gemstone_item: every attribute must match except Gemstone PR, which
	must move to the immediate lower or higher Gemstone PR value in the Item
	Attribute Value table. That lookup is mocked to the 55 / 65 neighbours of 60 so
	the result does not depend on the site's attribute data."""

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

	def _target(self, item_code, **overrides):
		"""A target item identical to the source except for the given attributes."""
		attributes = dict(SOURCE_ATTRIBUTES)
		for attribute, value in overrides.items():
			if value is None:
				attributes.pop(attribute, None)
			else:
				attributes[attribute] = value
		return item_code, attributes

	def _validate(self, targets, loss_item=None):
		"""Run the validator over `targets` (a list of (item_code, attributes))."""
		attribute_map = {SOURCE_ITEM: dict(SOURCE_ATTRIBUTES)}
		attribute_map.update(dict(targets))

		doc = frappe._dict(
			g_source_item=SOURCE_ITEM,
			g_loss_item=loss_item,
			sc_target_table=[
				frappe._dict(item_code=item_code) for item_code, _attrs in targets
			],
		)

		with patch(
			f"{GEMSTONE_CONVERSION_MODULE}._get_item_attributes",
			side_effect=lambda item_code: attribute_map[item_code],
		), patch(
			f"{GEMSTONE_CONVERSION_MODULE}._get_gemstone_pr_neighbours",
			return_value=SOURCE_PR_NEIGHBOURS,
		):
			validate_gemstone_item(doc)

	def test_accepts_each_neighbour_pr(self):
		"""Source PR 60 converts to its immediate neighbours, 55 and 65."""
		for pr in (55, 65):
			with self.subTest(gemstone_pr=pr):
				self._validate(
					[self._target(f"G-TARGET-{pr}", **{"Gemstone PR": str(pr)})]
				)

	def test_rejects_pr_beyond_immediate_neighbour(self):
		"""50 and 70 skip past a neighbour, so they are not allowed."""
		for pr in (50, 70):
			with self.subTest(gemstone_pr=pr):
				with self.assertRaises(frappe.ValidationError):
					self._validate(
						[self._target(f"G-TARGET-{pr}", **{"Gemstone PR": str(pr)})]
					)

	def test_rejects_unchanged_pr(self):
		"""A zero delta is not a conversion, even on a differently-named item."""
		with self.assertRaises(frappe.ValidationError) as cm:
			self._validate([self._target("G-TARGET-60")])
		self.assertIn("Gemstone PR", str(cm.exception))

	def test_rejects_pr_delta_off_the_notch(self):
		"""63 is between 60 and its neighbour 65, but is not a neighbour itself."""
		with self.assertRaises(frappe.ValidationError):
			self._validate([self._target("G-TARGET-63", **{"Gemstone PR": "63"})])

	def test_rejects_pr_delta_beyond_two_notches(self):
		with self.assertRaises(frappe.ValidationError):
			self._validate([self._target("G-TARGET-80", **{"Gemstone PR": "80"})])

	def test_rejects_gemstone_size_mismatch(self):
		"""The old validator allowed a smaller target size; it must not any more."""
		with self.assertRaises(frappe.ValidationError) as cm:
			self._validate(
				[
					self._target(
						"G-TARGET-SMALL",
						**{"Gemstone PR": "65", "Gemstone Size": "5.00*3.00 MM"},
					)
				]
			)
		self.assertIn("Gemstone Size", str(cm.exception))

	def test_rejects_stone_shape_mismatch(self):
		"""The old validator exempted Stone Shape; it must not any more."""
		with self.assertRaises(frappe.ValidationError) as cm:
			self._validate(
				[
					self._target(
						"G-TARGET-ROUND",
						**{"Gemstone PR": "65", "Stone Shape": "Round"},
					)
				]
			)
		self.assertIn("Stone Shape", str(cm.exception))

	def test_rejects_attribute_present_on_only_one_item(self):
		"""A target missing an attribute the source has is a mismatch, not a pass."""
		with self.assertRaises(frappe.ValidationError) as cm:
			self._validate(
				[
					self._target(
						"G-TARGET-NO-CUT",
						**{"Gemstone PR": "65", "Cut or Cab": None},
					)
				]
			)
		self.assertIn("Cut or Cab", str(cm.exception))

	def test_rejects_missing_gemstone_pr(self):
		with self.assertRaises(frappe.ValidationError) as cm:
			self._validate([self._target("G-TARGET-NO-PR", **{"Gemstone PR": None})])
		self.assertIn("Gemstone PR", str(cm.exception))

	def test_skips_loss_item_row(self):
		"""The auto-appended loss row shares no attributes and must be exempt."""
		self._validate(
			[
				self._target("G-TARGET-65", **{"Gemstone PR": "65"}),
				("G-LOSS-ITEM", {"Gemstone Type": "Loss"}),
			],
			loss_item="G-LOSS-ITEM",
		)

	def test_rejects_target_equal_to_source(self):
		with self.assertRaises(frappe.ValidationError) as cm:
			self._validate([(SOURCE_ITEM, dict(SOURCE_ATTRIBUTES))])
		self.assertIn("Same Item", str(cm.exception))


class TestGemstoneConversionEndpointPermission(FrappeTestCase):
	"""Whitelisted endpoints require write access on Gemstone Conversion."""

	def _as_guest(self, fn):
		user = frappe.session.user
		frappe.set_user("Guest")
		try:
			fn()
		finally:
			frappe.set_user(user)

	def test_get_loss_item_denied_without_permission(self):
		with patch(
			f"{GEMSTONE_CONVERSION_MODULE}.get_item_loss_item"
		) as mock_loss_item:
			with self.assertRaises(frappe.PermissionError):
				self._as_guest(lambda: get_loss_item("Test Company", SOURCE_ITEM))
		mock_loss_item.assert_not_called()

	def test_get_loss_item_allowed_with_permission(self):
		with patch(
			f"{GEMSTONE_CONVERSION_MODULE}.get_item_loss_item", return_value="G-LOSS"
		) as mock_loss_item:
			self.assertEqual(get_loss_item("Test Company", SOURCE_ITEM, "L"), "G-LOSS")
		mock_loss_item.assert_called_once_with("Test Company", SOURCE_ITEM, "G", "L")

	def test_doc_methods_denied_without_permission(self):
		doc = SimpleNamespace(employee="EMP-1", batch="B-1", company="Test Company")
		for method in (
			GemstoneConversion.get_detail_tab_value,
			GemstoneConversion.get_batch_detail,
		):
			with self.subTest(method=method.__name__):
				with patch(
					f"{GEMSTONE_CONVERSION_MODULE}.frappe.get_value"
				) as mock_get_value:
					with self.assertRaises(frappe.PermissionError):
						self._as_guest(lambda: method(doc))
				mock_get_value.assert_not_called()
