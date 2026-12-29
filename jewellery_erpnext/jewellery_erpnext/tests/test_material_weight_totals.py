# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""Raw-material totals on the Stock Entry header (the W-series).

Seven header fields summed from the item rows, bucketed by MATERIAL FAMILY rather than by
item: metal / alloy / finding / diamond / gemstone weight, plus diamond and gemstone pcs. Nothing
had ever written them -- all four pre-existing fields read 0.000 on every one of the 27,709
submitted Stock Entries on the live site, which is how MAT-STE-28123 came to move 1.46 g of
gold and 1.46 g of findings and report nothing.

**Each total is in the unit of the rows it sums**: metal and finding in grams, diamond and
gemstone in CARATS, with nothing converted anywhere. So every expected weight below is
reachable by adding the qty values of the rows above it up on paper -- if one is not, the
test is wrong, not the code. W25 asserts that property itself rather than a literal.

Pure-logic per the suite convention (see test_stock_entry.py): plain-dict rows, no DB.
``flt(x, 3)`` reaches ``frappe.get_system_settings("rounding_method")``, and every case here
goes through that final round, so all of them pin it -- otherwise flt swallows the lookup
failure into 0.0 and the assertions pass vacuously against zeros. W00 proves the pin is
live before any total is trusted.
"""

from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import flt

from jewellery_erpnext.jewellery_erpnext.customization.utils import (
	material_weights as mw,
)

METAL = "M-G-22KT-91.75-Y"
METAL_LOSS = "ML-G-22KT-91.75-Y"
FIND_A = "F-G-22KT-91.75-Y-PO-BP-1.10*7.50 MM"
FIND_B = "F-G-22KT-91.75-Y-SW-1FSS-9.00 MM"
FIND_LOSS = "FL-G-22KT-91.75-Y-BL-FE2CTB-6.50*3.50 MM"
MSL = "Casting KGJPL - 00294 WH - KGJPL"
DEPT = "Waxing WO - KGJPL"


def row(variant, qty, uom="Gram", pcs=None, s_warehouse=MSL, t_warehouse=None, **extra):
	"""One Stock Entry Detail row. Defaults to a consume row, the commonest shape."""
	d = {
		"item_code": f"{variant}-x",
		"custom_variant_of": variant,
		"qty": qty,
		"uom": uom,
		"stock_uom": uom,
		"pcs": pcs,
		"s_warehouse": s_warehouse,
		"t_warehouse": t_warehouse,
	}
	d.update(extra)
	return d


def produce(variant, qty, **extra):
	return row(variant, qty, s_warehouse=None, t_warehouse=MSL, **extra)


def transfer(variant, qty, **extra):
	return row(variant, qty, s_warehouse=MSL, t_warehouse=DEPT, **extra)


def alloy(qty, **extra):
	"""An alloy row: a variant of M like the gold, told apart by its item group."""
	return row("M", qty, item_code="M-Genia-221", item_group="Alloy", **extra)


def pinned_rounding():
	"""flt(x, precision) reads the rounding method from system settings -- a real DB read.

	Pinned to the value the sites actually run ("Banker's Rounding", ties-to-even), not the
	"(legacy)" variant that rounds ties away from zero. The two differ only at an exact
	half, which used to be unreachable: carat_to_gram multiplied a 3-dp carat figure by 0.2,
	and no value in 0-100 ct lands on a .0005 tie that way. Summing carats raw removes that
	accident, so the pin has to match production rather than merely be deterministic.
	"""
	return patch.object(frappe, "get_system_settings", return_value="Banker's Rounding")


class _Base(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def totals(self, rows):
		with pinned_rounding():
			return mw.material_totals(rows)


# ---------------------------------------------------------------------------
# W00: the harness itself -- everything below is worthless without it
# ---------------------------------------------------------------------------
class TestRoundingIsPinned(_Base):
	def test_w00_flt_actually_rounds_under_the_pin(self):
		"""Without a bound site flt(x, 3) swallows the get_system_settings failure and
		returns 0.0, which would let every weight assertion below pass vacuously against
		zeros. Fail here rather than everywhere, silently."""
		with pinned_rounding():
			self.assertAlmostEqual(flt(1.0, 3), 1.0, places=3)
			# Deliberately not a tie: at an exact half the answer depends on the rounding
			# method, and this test is about flt working at all, not about which method.
			self.assertAlmostEqual(flt(0.1234, 3), 0.123, places=3)


# ---------------------------------------------------------------------------
# W01-W05: the shapes that prompted this
# ---------------------------------------------------------------------------
class TestRealEntries(_Base):
	def test_w01_finding_repack_counts_both_sides(self):
		"""MAT-STE-28123. The entry really did move 1.46 g of each, so both are reported --
		this is the number the user gave."""
		t = self.totals(
			[
				row("M", 1.23),
				produce("F", 1.23),
				row("M", 0.23),
				produce("F", 0.23),
			]
		)
		self.assertAlmostEqual(t["metal"], 1.460, places=3)
		self.assertAlmostEqual(t["finding"], 1.460, places=3)
		self.assertAlmostEqual(t["diamond"], 0.0, places=3)
		self.assertAlmostEqual(t["gemstone"], 0.0, places=3)
		self.assertEqual(t["diamond_pcs"], 0)
		self.assertEqual(t["gemstone_pcs"], 0)

	def test_w02_material_transfer_rows_count(self):
		"""MAT-STE-28124: every row carries BOTH warehouses and must still count."""
		t = self.totals([transfer("M", 2.0), transfer("F", 1.23), transfer("F", 0.23)])
		self.assertAlmostEqual(t["metal"], 2.0, places=3)
		self.assertAlmostEqual(t["finding"], 1.460, places=3)

	def test_w03_process_loss_folds_the_loss_variant_into_metal(self):
		"""M consumed and ML produced are both metal, so a 0.523 g loss reports 1.046."""
		t = self.totals([row("M", 0.523), produce("ML", 0.523)])
		self.assertAlmostEqual(t["metal"], 1.046, places=3)

	def test_w04_finding_loss_folds_into_finding(self):
		t = self.totals([row("F", 0.015), produce("FL", 0.015)])
		self.assertAlmostEqual(t["finding"], 0.030, places=3)

	def test_w05_empty_and_none(self):
		for rows in ([], None):
			t = self.totals(rows)
			self.assertEqual(
				t,
				{
					"metal": 0.0,
					"alloy": 0.0,
					"finding": 0.0,
					"diamond": 0.0,
					"gemstone": 0.0,
					"diamond_pcs": 0,
					"gemstone_pcs": 0,
				},
			)

	def test_w06_metal_conversion_reports_source_alloy_and_target(self):
		"""MAT-STE-19749 (MCON00333): 1.327 + 18.673 g of 24KT and 1.798 g of alloy M-Genia-221
		went in, 21.798 g of 22KT came out -- all three items are variants of M, and the alloy is
		kept out of metal by its item group. Metal is every gold row on both sides, as W01
		counts a repack: a display total, not the metal held, and nothing values from it."""
		t = self.totals(
			[
				row("M", 1.327),
				row("M", 18.673),
				alloy(1.798),
				produce("M", 21.798),
			]
		)
		self.assertAlmostEqual(t["metal"], 41.798, places=3)
		self.assertAlmostEqual(t["alloy"], 1.798, places=3)
		self.assertAlmostEqual(t["finding"], 0.0, places=3)

	def test_w07_alloy_transfer_is_not_metal(self):
		t = self.totals([transfer("M", 2.0), alloy(0.5, t_warehouse=DEPT)])
		self.assertAlmostEqual(t["metal"], 2.0, places=3)
		self.assertAlmostEqual(t["alloy"], 0.5, places=3)


# ---------------------------------------------------------------------------
# W10-W14: what must NOT count -- the whole point of "not item wise"
# ---------------------------------------------------------------------------
class TestExclusions(_Base):
	def test_w10_finished_goods_design_code_is_excluded(self):
		"""An FG row's variant_of is a DESIGN template and its qty is a piece count in Nos.
		Counting it would add 1 to a weight total."""
		t = self.totals([transfer("MU00122", 1, uom="Nos"), transfer("M", 5.0)])
		self.assertAlmostEqual(t["metal"], 5.0, places=3)

	# A first-character rule would bucket every one of these as metal/diamond/etc.
	def test_w11_design_codes_are_not_matched_by_first_letter(self):
		t = self.totals(
			[
				transfer("MU00122", 1, uom="Nos"),
				transfer("MU00033", 1, uom="Nos"),
				transfer("DA00001", 1, uom="Nos"),
				transfer("GX00002", 1, uom="Nos"),
				transfer("FZ00003", 1, uom="Nos"),
			]
		)
		self.assertEqual(
			(t["metal"], t["finding"], t["diamond"], t["gemstone"]),
			(0.0, 0.0, 0.0, 0.0),
		)

	def test_w12_other_and_blank_variants_are_excluded(self):
		t = self.totals(
			[
				transfer("O", 3.0),
				transfer(None, 4.0),
				transfer("", 5.0),
				transfer("M", 1.0),
			]
		)
		self.assertAlmostEqual(t["metal"], 1.0, places=3)

	def test_w13_variant_is_whitespace_tolerant(self):
		t = self.totals([transfer(" M ", 2.0)])
		self.assertAlmostEqual(t["metal"], 2.0, places=3)

	def test_w14_metal_and_finding_pcs_are_ignored(self):
		"""Only stones carry a pcs count; a stray pcs on a metal row must not leak."""
		t = self.totals([row("M", 1.0, pcs="7"), row("F", 1.0, pcs="9")])
		self.assertEqual(t["diamond_pcs"], 0)
		self.assertEqual(t["gemstone_pcs"], 0)


# ---------------------------------------------------------------------------
# W20-W26: stones -- carats in the rows, carats in the header, no conversion
# ---------------------------------------------------------------------------
class TestStoneWeightsStayInCarats(_Base):
	def test_w20_diamond_total_is_carats_not_grams(self):
		"""1 ct in the grid is 1.000 in the header. It used to stamp 0.200."""
		t = self.totals([row("D", 1.0, uom="Carat", pcs="3")])
		self.assertAlmostEqual(t["diamond"], 1.0, places=3)

	def test_w21_the_pair_that_used_to_report_0_113_g(self):
		"""0.497 ct + 0.067 ct -- the numbers the old carat_to_gram path was built around,
		from the drift note in mop_log. The header is now the carat sum, 0.564."""
		t = self.totals([row("D", 0.497, uom="Carat"), row("D", 0.067, uom="Carat")])
		self.assertAlmostEqual(t["diamond"], 0.564, places=3)

	def test_w22_diamond_and_gemstone_total_independently(self):
		t = self.totals([row("D", 1.0, uom="Carat"), row("G", 2.0, uom="Carat")])
		self.assertAlmostEqual(t["diamond"], 1.0, places=3)
		self.assertAlmostEqual(t["gemstone"], 2.0, places=3)

	def test_w23_stone_row_keyed_in_grams_is_summed_as_given(self):
		"""Not reachable on the live site -- all 456,861 D and 53,393 G rows are Carat on
		both uom and stock_uom -- but loss_stock_entry's ``row.stock_uom or "Gram"`` keeps
		it theoretically live. Such a row contradicts its own Item.stock_uom, so its Stock
		Ledger Entry is already wrong; multiplying it by 5 here would hide that behind a
		plausible header instead of leaving the bad row visible in the grid."""
		t = self.totals([row("D", 0.5, uom="Gram")])
		self.assertAlmostEqual(t["diamond"], 0.5, places=3)

	def test_w24_uom_is_not_read_at_all(self):
		"""The same 2 ct lands the same way whatever the row claims its unit is -- there is
		no uom branch left to take a wrong turn in. That is the point: every other carat
		tally in the app (mop_log, manufacturing_operation.get_material_wt) sums raw too,
		so this header and Manufacturing Operation.diamond_wt cannot disagree."""
		for uom in ("Carat", "Gram", "Nos", None, ""):
			with self.subTest(uom=uom):
				t = self.totals([row("D", 2.0, uom=uom)])
				self.assertAlmostEqual(t["diamond"], 2.0, places=3)

	def test_w25_every_header_total_equals_its_child_row_sum(self):
		"""The regression this change is about. Each header weight is the plain sum of the
		qty column it describes, so an operator adding the grid up by hand gets the header
		number back. Asserted against the row list itself rather than a literal, so it
		cannot quietly drift out of agreement with its own fixture."""
		rows = [
			row("M", 1.23),
			produce("ML", 0.523),
			row("F", 0.015),
			produce("FL", 0.23),
			row("D", 0.497, uom="Carat", pcs="12"),
			row("D", 0.067, uom="Carat", pcs="5"),
			produce("G", 2.418, uom="Carat", pcs="3"),
		]
		t = self.totals(rows)
		for bucket, variants in (
			("metal", ("M", "ML")),
			("finding", ("F", "FL")),
			("diamond", ("D",)),
			("gemstone", ("G",)),
		):
			expected = sum(r["qty"] for r in rows if r["custom_variant_of"] in variants)
			self.assertAlmostEqual(t[bucket], expected, places=3, msg=bucket)

	def test_w26_rounded_once_on_the_total_not_per_row(self):
		"""The surviving half of "convert once, on the total". Stock Entry Detail.qty is
		decimal(21,9) whatever precision the form displays, so a row really can carry more
		than 3 dp. Three 0.1234 ct rows are 0.3702 ct -> 0.370; rounding each row to 3 dp
		first would report 0.369."""
		t = self.totals([row("D", 0.1234, uom="Carat") for _ in range(3)])
		self.assertAlmostEqual(t["diamond"], 0.370, places=3)


# ---------------------------------------------------------------------------
# W30-W34: pcs -- a Data field on the row
# ---------------------------------------------------------------------------
class TestPcs(_Base):
	def test_w30_diamond_and_gemstone_pcs_sum_separately(self):
		t = self.totals(
			[
				row("D", 1.0, uom="Carat", pcs="12"),
				row("D", 1.0, uom="Carat", pcs="5"),
				row("G", 1.0, uom="Carat", pcs="3"),
			]
		)
		self.assertEqual(t["diamond_pcs"], 17)
		self.assertEqual(t["gemstone_pcs"], 3)

	def test_w31_blank_and_none_pcs_count_as_zero(self):
		t = self.totals(
			[
				row("D", 1.0, uom="Carat", pcs=None),
				row("D", 1.0, uom="Carat", pcs=""),
				row("D", 1.0, uom="Carat", pcs="4"),
			]
		)
		self.assertEqual(t["diamond_pcs"], 4)

	def test_w32_non_numeric_pcs_counts_as_zero(self):
		t = self.totals([row("D", 1.0, uom="Carat", pcs="abc")])
		self.assertEqual(t["diamond_pcs"], 0)

	def test_w33_negative_pcs_is_summed_as_given(self):
		"""One live gemstone row carries pcs -1. This is a document total, not a running
		balance, so mop_log's clamp_negative_balance does not apply."""
		t = self.totals(
			[row("G", 1.0, uom="Carat", pcs="5"), row("G", 1.0, uom="Carat", pcs="-1")]
		)
		self.assertEqual(t["gemstone_pcs"], 4)

	def test_w34_pcs_counted_on_produce_rows_too(self):
		t = self.totals([produce("D", 1.0, uom="Carat", pcs="6")])
		self.assertEqual(t["diamond_pcs"], 6)


# ---------------------------------------------------------------------------
# W40-W42: the doc-event wrapper
# ---------------------------------------------------------------------------
class _FakeMeta:
	def __init__(self, fields):
		self._fields = set(fields)

	def has_field(self, fieldname):
		return fieldname in self._fields


class _FakeDoc(SimpleNamespace):
	def get(self, key, default=None):
		return getattr(self, key, default)

	def set(self, key, value):
		setattr(self, key, value)


class TestSetMaterialTotals(_Base):
	def _doc(self, rows, fields=None):
		fields = fields if fields is not None else list(mw.TARGET_FIELDS.values())
		doc = _FakeDoc(items=rows, meta=_FakeMeta(fields))
		for f in fields:
			setattr(doc, f, 0)
		return doc

	def test_w40_stamps_every_field(self):
		doc = self._doc(
			[row("M", 1.23), produce("F", 1.23), row("D", 2.0, uom="Carat", pcs="8")]
		)
		with pinned_rounding():
			mw.set_material_totals(doc)
		self.assertAlmostEqual(doc.custom_total_metal_weight, 1.23, places=3)
		self.assertAlmostEqual(doc.custom_total_finding_weight, 1.23, places=3)
		# 2 ct of diamond stamps 2.0, the grams pair beside it stays grams -- the two units
		# sit in adjacent header fields and each keeps its own.
		self.assertAlmostEqual(doc.custom_total_diamond_weight, 2.0, places=3)
		self.assertAlmostEqual(doc.custom_total_gemstone_weight, 0.0, places=3)
		self.assertEqual(doc.custom_total_diamond_pcs, 8)
		self.assertEqual(doc.custom_total_gemstone_pcs, 0)

	def test_w41_recomputes_rather_than_accumulating(self):
		"""validate runs on every save; a second pass must not double the totals."""
		doc = self._doc([row("M", 4.0)])
		with pinned_rounding():
			mw.set_material_totals(doc)
			mw.set_material_totals(doc)
		self.assertAlmostEqual(doc.custom_total_metal_weight, 4.0, places=3)

	def test_w42_missing_pcs_fields_do_not_break_the_save(self):
		"""A site that has not run the patch yet has no pcs columns; the weights must
		still be stamped rather than the whole save failing."""
		weight_only = [
			mw.TARGET_FIELDS[k] for k in ("metal", "finding", "diamond", "gemstone")
		]
		doc = self._doc([row("M", 2.0)], fields=weight_only)
		with pinned_rounding():
			mw.set_material_totals(doc)
		self.assertAlmostEqual(doc.custom_total_metal_weight, 2.0, places=3)
		self.assertFalse(hasattr(doc, "custom_total_diamond_pcs"))


# ---------------------------------------------------------------------------
# W50-W58: Total Source / Target Qty per material, Repack only
# ---------------------------------------------------------------------------
class TestSourceTargetQty(_Base):
	def _stamp(self, rows, purpose="Repack", fields=None):
		if fields is None:
			fields = list(mw.SOURCE_TARGET_FIELDS.values())
		doc = _FakeDoc(items=rows, purpose=purpose, meta=_FakeMeta(fields))
		for f in fields:
			setattr(doc, f, 0)
		return self._restamp(doc)

	def _restamp(self, doc):
		with pinned_rounding():
			mw.set_material_totals(doc)
		return doc

	def assertSides(self, doc, **expected):
		"""Every source and target field: the ones named, and 0 for the rest."""
		for key, fieldname in mw.SOURCE_TARGET_FIELDS.items():
			with self.subTest(key=key):
				self.assertAlmostEqual(getattr(doc, fieldname), expected.get(key, 0.0), places=3)

	def test_w50_each_side_is_split_by_material(self):
		"""MAT-STE-104745: a finding loss and two metal losses on one entry."""
		rows = [
			row("F", 0.04),
			produce("FL", 0.04),
			row("M", 0.003),
			produce("ML", 0.003),
			row("M", 0.467),
			produce("ML", 0.467),
		]
		self.assertSides(
			self._stamp(rows),
			source_metal=0.47,
			target_metal=0.47,
			source_finding=0.04,
			target_finding=0.04,
		)
		totals = self.totals(rows)
		self.assertAlmostEqual(totals["metal"], 0.94, places=3)
		self.assertAlmostEqual(totals["finding"], 0.08, places=3)

	def test_w51_stones_and_unequal_sides(self):
		rows = [
			row("D", 0.5, uom="Carat"),
			produce("D", 0.3, uom="Carat"),
			produce("G", 0.2, uom="Carat"),
		]
		self.assertSides(
			self._stamp(rows), source_diamond=0.5, target_diamond=0.3, target_gemstone=0.2
		)

	def test_w52_finished_goods_are_left_out(self):
		rows = [row("MU00122", 1, uom="Nos"), produce("M", 2.614)]
		self.assertSides(self._stamp(rows), target_metal=2.614)

	def test_w53_other_purposes_store_zero(self):
		"""Including an entry whose purpose was changed after the totals were stamped."""
		self.assertSides(self._stamp([transfer("M", 2.0)], purpose="Material Transfer"))

		doc = self._stamp([row("M", 1.0), produce("M", 1.0)])
		doc.purpose = "Material Issue"
		self.assertSides(self._restamp(doc))

	def test_w54_recomputes_rather_than_accumulating(self):
		doc = self._stamp([row("M", 4.0), produce("M", 4.0)])
		self.assertSides(self._restamp(doc), source_metal=4.0, target_metal=4.0)

	def test_w55_missing_fields_do_not_break_the_save(self):
		doc = self._stamp([row("M", 1.0)], fields=[])
		self.assertFalse(hasattr(doc, "custom_total_source_metal_qty"))

	def test_w56_rounded_once_on_the_total(self):
		doc = self._stamp([row("D", 0.1234, uom="Carat")] * 3)
		self.assertSides(doc, source_diamond=0.370)

	def test_w57_alloy_is_apart_from_metal(self):
		"""MAT-STE-104748: 2.000 g of 24KT and 0.180 g of alloy melted into 2.180 g of 22KT."""
		rows = [row("M", 2.0, item_group="Metal - V"), alloy(0.18), produce("M", 2.18)]
		doc = self._stamp(rows)
		self.assertSides(doc, source_metal=2.0, source_alloy=0.18, target_metal=2.18)
		totals = self.totals(rows)
		self.assertAlmostEqual(totals["metal"], 4.18, places=3)
		self.assertAlmostEqual(totals["alloy"], 0.18, places=3)

	def test_w58_alloy_on_both_sides(self):
		rows = [alloy(0.5), alloy(0.4, s_warehouse=None, t_warehouse=MSL)]
		self.assertSides(self._stamp(rows), source_alloy=0.5, target_alloy=0.4)
