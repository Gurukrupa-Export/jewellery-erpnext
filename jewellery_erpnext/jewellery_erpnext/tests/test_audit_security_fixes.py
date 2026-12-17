# Copyright (c) 2026, Nirali and contributors
# See license.txt
#
# Security fix from the Lens audit: the Gemstone Size parser on Gemstone Conversion
# (was eval() of attribute text). The Metal Criteria lookup on Sales Invoice is already
# parameterised on the base branch (_customer_metal_purity). DB-free.

import frappe
from frappe.tests import IntegrationTestCase

from jewellery_erpnext.jewellery_erpnext.doctype.gemstone_conversion import (
	gemstone_conversion,
)


class TestGemstoneSizeProduct(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	@classmethod
	def tearDownClass(cls):
		pass

	def test_single_dimension(self):
		self.assertAlmostEqual(
			gemstone_conversion._gemstone_size_product("1.60 MM"), 1.6
		)

	def test_two_dimensions_multiply(self):
		self.assertAlmostEqual(
			gemstone_conversion._gemstone_size_product("10.00*6.50 MM"), 65.0
		)

	def test_matches_previous_ordering(self):
		bigger = gemstone_conversion._gemstone_size_product("10.00*8.00 MM")
		smaller = gemstone_conversion._gemstone_size_product("10.00*7.50 MM")
		self.assertLess(smaller, bigger)

	def test_non_numeric_text_is_rejected_not_executed(self):
		for size in ("__import__('os').system('id') MM", "2+3 MM", "", None):
			with self.assertRaises(frappe.ValidationError):
				gemstone_conversion._gemstone_size_product(size)
