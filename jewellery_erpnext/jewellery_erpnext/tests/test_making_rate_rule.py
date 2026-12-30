# Copyright (c) 2026, Nirali and contributors
# For license information, please see license.txt

"""``metal_uses_rate_per_pc``: which Making Charge Price rate a BOM metal row takes.

Master "Rate per gm From Wt Threshold" < the metal's Weight In Gms -> Rate per pc (flat, as
both making rate and making amount). Otherwise -> Rate per gm, amount = Rate per gm x weight.
A blank / 0 threshold is 0, so it takes Rate per pc.

The rule and the invoice's use of it need no database (the price list lookup is patched).
"""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import frappe

from jewellery_erpnext.jewellery_erpnext.doc_events import sales_invoice
from jewellery_erpnext.jewellery_erpnext.doc_events.making_rate_rule import (
	metal_uses_rate_per_pc,
)


class TestMakingRateRule(unittest.TestCase):
	def test_threshold_below_weight_takes_rate_per_pc(self):
		self.assertTrue(metal_uses_rate_per_pc(5, 2))

	def test_threshold_equal_to_weight_takes_rate_per_gm(self):
		self.assertFalse(metal_uses_rate_per_pc(5, 5))

	def test_threshold_above_weight_takes_rate_per_gm(self):
		self.assertFalse(metal_uses_rate_per_pc(5, 8))

	def test_blank_or_zero_threshold_takes_rate_per_pc(self):
		for blank in (None, "", 0, 0.0):
			with self.subTest(threshold=blank):
				self.assertTrue(metal_uses_rate_per_pc(5, blank))

	def test_fractional_weights_and_string_values_from_the_database(self):
		# get_value / child rows can hand back strings or Decimals; flt() normalises them.
		self.assertTrue(metal_uses_rate_per_pc("1.250", "1.249"))
		self.assertFalse(metal_uses_rate_per_pc("1.250", "1.250"))

	def test_blank_weight_never_takes_rate_per_pc(self):
		# No weight -> nothing is "greater than" the threshold: 0 < 0 is false, so Rate per gm
		# (and a zero amount), never a flat per-pc charge on an empty row.
		for blank in (None, "", 0):
			with self.subTest(weight=blank):
				self.assertFalse(metal_uses_rate_per_pc(blank, 0))


class TestInvoiceChargesPerPieceOnce(unittest.TestCase):
	"""The invoice re-prices a BOM: a per-piece metal charge covers the findings there too."""

	def _price(self, metal_threshold, customer_finding=False):
		def row(parentfield, quantity, is_customer_item=0):
			return frappe._dict(
				parentfield=parentfield,
				idx=1,
				quantity=quantity,
				metal_type="Gold",
				metal_touch="18KT",
				is_customer_item=is_customer_item,
				amount=0,
				making_amount=0,
			)

		metal = row("metal_detail", 2.0)
		finding = row("finding_detail", 0.05, int(customer_finding))
		bom = SimpleNamespace(
			customer="C",
			company="Gurukrupa Export Private Limited",
			flags=frappe._dict(),
			metal_and_finding_weight=2.05,
			metal_detail=[metal],
			finding_detail=[finding],
		)
		rates = frappe._dict(
			rate_per_gm=1000,
			rate_per_pc=1155,
			rate_per_gm_threshold=metal_threshold,
			subcontracting_rate=100,
		)

		def value(cache, doctype, *args, **kwargs):
			if doctype == "Item":
				return {"item_subcategory": "Ring", "setting_type": "Open"}
			return "Retail"

		with patch.object(sales_invoice, "_cached_get_value", value), patch.object(
			sales_invoice, "_cached_run", return_value=[rates]
		):
			for r in (metal, finding):
				sales_invoice.update_making_charges(
					frappe._dict(item_code="ITEM"), bom, r, 12900, cache={}
				)
		return finding, bom.making_charge

	def test_a_per_piece_piece_is_charged_once(self):
		finding, total = self._price(metal_threshold=0)
		self.assertEqual((finding.making_rate, finding.making_amount), (1155, 0))
		self.assertEqual(total, 1155)

	def test_per_gram_adds_the_finding(self):
		# Metal 2.0 g and piece 2.05 g: a threshold between them is per gram for both.
		finding, total = self._price(metal_threshold=2.02)
		self.assertEqual(finding.making_amount, 50)
		self.assertEqual(total, 2050)

	def test_a_customers_finding_keeps_its_own_rate(self):
		finding, total = self._price(metal_threshold=0, customer_finding=True)
		self.assertEqual((finding.making_rate, finding.making_amount), (100, 5))
		self.assertEqual(total, 1160)
