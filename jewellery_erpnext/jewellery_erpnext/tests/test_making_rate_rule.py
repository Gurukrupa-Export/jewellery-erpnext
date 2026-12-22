# Copyright (c) 2026, Nirali and contributors
# For license information, please see license.txt

"""``metal_uses_rate_per_pc``: which Making Charge Price rate a BOM metal row takes.

Master "Rate per gm From Wt Threshold" < the metal's Weight In Gms -> Rate per pc (flat, as
both making rate and making amount). Otherwise -> Rate per gm, amount = Rate per gm x weight.
A blank / 0 threshold is 0, so it takes Rate per pc.

Pure function, so these tests need no database.
"""

import unittest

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
