# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""Client "Customer Goods Test Case" -- OUTRIGHT (company material by default), OR01-OR10.

One test per PDF ID, named after it. Each calls the real guard; only site reads (PMO / Batch /
Item / Attribute Value lookups) and the stock-moving collaborators of ``create_snc`` are
stubbed, in the idiom of ``test_snc_submit_guard`` and ``test_stock_entry_customer_ownership_guard``.
Nothing is written. See ``customer_goods_matrix.md`` for the guard behind each ID.
"""

import unittest
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from jewellery_erpnext.customer_subcontracting.sub_utils import snc
from jewellery_erpnext.jewellery_erpnext.customization.stock_entry.doc_events import (
	se_utils,
)
from jewellery_erpnext.jewellery_erpnext.customization.utils import (
	ownership_priority as opri,
)
from jewellery_erpnext.jewellery_erpnext.doc_events import material_request
from jewellery_erpnext.jewellery_erpnext.doctype.parent_manufacturing_order.doc_events import (
	filters_query,
)
from jewellery_erpnext.jewellery_erpnext.tests import cg_fixtures as fx

COMPANY_GOLD = "B-REG-GOLD"
CUSTOMER_GOLD = "B-CUST-GOLD"
COMPANY_DIAMOND = "B-REG-DIA"
CUSTOMER_DIAMOND = "B-CUST-DIA"

BATCHES = {
	COMPANY_GOLD: fx.batch(),
	CUSTOMER_GOLD: fx.batch(fx.CUSTOMER_A),
	COMPANY_DIAMOND: fx.batch(),
	CUSTOMER_DIAMOND: fx.batch(fx.CUSTOMER_A),
}

#: Item -> Diamond Grade, and grade -> is_customer_diamond_quality (the Attribute Value flag).
ITEM_GRADES = {
	fx.DIAMOND: fx.COMPANY_DIAMOND_GRADE,
	fx.CUSTOMER_GRADE_DIAMOND: fx.CUSTOMER_DIAMOND_GRADE,
}
GRADE_FLAGS = {fx.COMPANY_DIAMOND_GRADE: 0, fx.CUSTOMER_DIAMOND_GRADE: 1}


@contextmanager
def grade_master():
	"""Stand in for the Item Variant Attribute / Attribute Value reads of ``filters_query``."""
	with patch.object(
		filters_query,
		"item_diamond_grades",
		side_effect=lambda codes: {
			c: ITEM_GRADES[c] for c in codes if c in ITEM_GRADES
		},
	), patch.object(
		filters_query,
		"_grade_flags",
		side_effect=lambda grades: {g: GRADE_FLAGS.get(g, 0) for g in grades if g},
	):
		yield


def validate_se(order, rows, auto_created=0, stock_entry_type=fx.MT_WO, **site):
	"""Run the real ``validate_inventory_dimention``; returns the logged warnings."""
	doc = fx.stock_entry(
		rows, stock_entry_type=stock_entry_type, auto_created=auto_created
	)
	with fx.ownership_guard_site(order, BATCHES, **site) as warnings, grade_master():
		se_utils.validate_inventory_dimention(doc)
	return warnings


def _template_of(item_code):
	return item_code.split("-")[0]


# Create SNC also refuses unless every work order of the PMO is in the last department
# (snc._throw_unless_all_in_last_department, covered by test_create_snc_last_department).
# The work orders here are mocks with no PMO on the site, so that check is switched off.
_last_department_check = patch.object(snc, "_throw_unless_all_in_last_department")


def setUpModule():
	_last_department_check.start()


def tearDownModule():
	_last_department_check.stop()


class _Case(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def setUp(self):
		super().setUp()
		self.stack = ExitStack()
		self.addCleanup(self.stack.close)
		self.enter = self.stack.enter_context

	def run_create_snc(self, order, received, owner_batches, rm_sources):
		"""Drive the real ``snc.create_snc`` with its stock-moving collaborators stubbed.

		``owner_batches`` / ``rm_sources`` map item_code -> what ``find_owner_batch`` /
		``find_owner_rm_warehouse`` return (absent = nothing found).
		"""
		mwo = fx.mwo(order)
		mocks = {}
		for name, effect in {
			"_get_mwo": lambda *a, **k: mwo,
			"validate_button_visibility": lambda *a, **k: True,
			"_is_customer_gold": lambda *a, **k: order.is_customer_gold,
			"_hybrid_finding_context": lambda *a, **k: None,
			"_get_original_material_transfer": lambda *a, **k: fx.Doc(
				company=mwo.company, branch="BR"
			),
			"_get_receivable_gold_rows": lambda *a, **k: received,
			"_item_template": _template_of,
			"_get_snc_source_warehouses": lambda *a, **k: ["Central RM"],
			"find_owner_batch": lambda owner, item, *a, **k: owner_batches.get(item),
			"find_owner_rm_warehouse": lambda owner, item, *a, **k: rm_sources.get(
				item
			),
			"_claim_from_lenders": lambda *a, **k: None,
			"_prelock_settlement_counters": lambda *a, **k: None,
			"trigger_make_receive": lambda *a, **k: {"docname": "MR-1"},
			"create_repack_metal_conversion": lambda **k: {
				"stock_entry": "REPACK-" + k["required_item_code"],
				"target_batch": "CONV-1",
			},
			"create_material_transfer_work_order": lambda *a, **k: "MT-1",
			# _no_owner_stock_message's stock lookups.
			"_owner_store_holdings": lambda *a, **k: {},
			"_other_purity_store_holdings": lambda *a, **k: [],
			"_get_item_purity": lambda *a, **k: 91.75,
			"_elsewhere_notes": lambda *a, **k: [],
		}.items():
			mocks[name] = self.enter(patch.object(snc, name, side_effect=effect))
		mocks["set_value"] = self.enter(patch.object(snc.frappe.db, "set_value"))
		return snc.create_snc(mwo.name), mocks


class TestOutrightRules(_Case):
	order = fx.outright_pmo()

	# ---- OR01 ---------------------------------------------------------------------------
	def test_OR01_company_only_wo_works(self):
		"""Company gold + company diamond of a normal grade: no refusal, no warning, no SNC."""
		warnings = validate_se(
			self.order,
			[
				fx.se_row(fx.GOLD_22KT, COMPANY_GOLD, self.order, idx=1),
				fx.se_row(fx.DIAMOND, COMPANY_DIAMOND, self.order, idx=2),
			],
		)
		self.assertEqual(warnings, [])
		mwo = fx.mwo(self.order)
		self.assertFalse(
			snc._row_needs_settlement(mwo, fx.receive_row(), pmo_is_customer_gold=0)
		)

	# ---- OR02 ---------------------------------------------------------------------------
	def test_OR02_customer_metal_blocks_snc(self):
		"""Customer metal drawn on an Outright WO must be settled (ref
		``test_snc_submit_guard::TestRowNeedsSettlement``)."""
		mwo = fx.mwo(self.order)
		row = fx.receive_row(batch_customer=fx.CUSTOMER_A)
		self.assertTrue(snc._row_needs_settlement(mwo, row, pmo_is_customer_gold=0))
		# ... and that pending settlement blocks the FG MWO (the SNC step).
		fg = fx.mwo(self.order, name="MWO-FG-1", for_fg=1)
		pending = [fx.Doc(name="MWO-WORK-1", snc_requirement="Need", snc_done=0)]
		with patch.object(snc.frappe, "get_all", return_value=pending):
			with self.assertRaises(frappe.ValidationError) as raised:
				snc.validate_snc_before_submit(fg)
		self.assertIn("Gold Settlement Pending", str(raised.exception))

	# ---- OR03 ---------------------------------------------------------------------------
	def test_OR03_snc_blocked_without_settlement(self):
		"""Ref ``TestSncSubmitGuard::test_blocks_when_sibling_needs_snc_and_not_done``."""
		fg = fx.mwo(self.order, name="MWO-FG-1", for_fg=1)
		pending = [fx.Doc(name="MWO-WORK-1", snc_requirement=None, snc_done=0)]
		with patch.object(snc.frappe, "get_all", return_value=pending), patch.object(
			snc, "validate_button_visibility", return_value=True
		):
			with self.assertRaises(frappe.ValidationError) as raised:
				snc.validate_snc_before_submit(fg)
		self.assertIn("MWO-WORK-1", str(raised.exception))

	# ---- OR04 ---------------------------------------------------------------------------
	def test_OR04_settlement_done_snc_created(self):
		"""Create SNC settles the borrowed customer gold with company gold and marks the MWO
		done; the FG submit then passes (ref ``test_allows_when_sibling_settled``)."""
		received = [
			fx.receive_row(batch_customer=fx.CUSTOMER_A, batch_no=CUSTOMER_GOLD)
		]
		owner = {
			fx.GOLD_22KT: {
				"batch_no": COMPANY_GOLD,
				"warehouse": "Central RM",
				"item_code": fx.GOLD_22KT,
				"qty": 1.0,
			}
		}
		result, mocks = self.run_create_snc(self.order, received, owner, {})
		self.assertEqual(result["transfers"], ["MT-1"])
		# The company (owner None) supplies the replacement on an Outright order.
		self.assertIsNone(mocks["find_owner_batch"].call_args[0][0])
		mocks["set_value"].assert_called_once_with(
			"Manufacturing Work Order", "MWO-WORK-1", "snc_done", 1
		)
		fg = fx.mwo(self.order, name="MWO-FG-1", for_fg=1)
		done = [fx.Doc(name="MWO-WORK-1", snc_requirement="Need", snc_done=1)]
		with patch.object(snc.frappe, "get_all", return_value=done):
			snc.validate_snc_before_submit(fg)

	# ---- OR05 ---------------------------------------------------------------------------
	def test_OR05_company_stock_unavailable_blocks_settlement(self):
		"""No company gold anywhere: Create SNC throws before anything is received or moved
		(ref ``TestSncLenderSwap::test_no_lender_and_no_store_stock_throws_...``)."""
		received = [
			fx.receive_row(batch_customer=fx.CUSTOMER_A, batch_no=CUSTOMER_GOLD)
		]
		with self.assertRaises(frappe.ValidationError) as raised:
			_result, _mocks = self.run_create_snc(self.order, received, {}, {})
		self.assertIn("No available stock", str(raised.exception))
		snc.trigger_make_receive.assert_not_called()
		snc.create_material_transfer_work_order.assert_not_called()
		snc.frappe.db.set_value.assert_not_called()

	# ---- OR06 ---------------------------------------------------------------------------
	def test_OR06_customer_grade_diamond_in_wo_blocked(self):
		"""A Customer Diamond Quality grade cannot go into an Outright work order, even from a
		company Regular Stock batch (G1, new guard)."""
		with self.assertRaises(frappe.ValidationError) as raised:
			validate_se(
				self.order,
				[fx.se_row(fx.CUSTOMER_GRADE_DIAMOND, COMPANY_DIAMOND, self.order)],
			)
		self.assertIn("Customer Diamond Quality grade", str(raised.exception))
		self.assertIn(fx.CUSTOMER_DIAMOND_GRADE, str(raised.exception))

	def test_OR06_normal_grade_and_outwork_still_pass(self):
		"""Valid flows unchanged: a normal grade on Outright, a customer grade on a customer
		diamond Outwork order, and an auto-created follow-on entry."""
		self.assertEqual(
			validate_se(
				self.order, [fx.se_row(fx.DIAMOND, COMPANY_DIAMOND, self.order)]
			),
			[],
		)
		outwork = fx.outwork_pmo()
		self.assertEqual(
			validate_se(
				outwork,
				[fx.se_row(fx.CUSTOMER_GRADE_DIAMOND, CUSTOMER_DIAMOND, outwork)],
			),
			[],
		)
		self.assertEqual(
			validate_se(
				self.order,
				[fx.se_row(fx.CUSTOMER_GRADE_DIAMOND, COMPANY_DIAMOND, self.order)],
				auto_created=1,
			),
			[],
		)

	def test_OR06_return_of_held_customer_grade_stone_passes(self):
		"""The grade guard covers only consuming transfers into work: returning (or sending to
		repair / refining) a customer-grade stone the order already holds is not refused,
		while the same row on a Manufacture-like consumption still is."""
		row = fx.se_row(fx.CUSTOMER_GRADE_DIAMOND, COMPANY_DIAMOND, self.order)
		for se_type in (
			"Material Receive (WORK ORDER)",
			"Material Transfer (DEPARTMENT)",
			"Repair Unpack",
			"Repack",
		):
			with self.subTest(se_type=se_type):
				self.assertEqual(
					validate_se(self.order, [row], stock_entry_type=se_type), []
				)
		for se_type in ("Manufacture", "Material Transfer For Manufacture"):
			with self.subTest(se_type=se_type):
				with self.assertRaises(frappe.ValidationError):
					validate_se(self.order, [row], stock_entry_type=se_type)

	# ---- OR07 ---------------------------------------------------------------------------
	def test_OR07_customer_diamond_manual_se_blocked(self):
		"""Manual Stock Entry: a customer-owned diamond batch is refused whatever the staged
		rollout says (ref ``TestCustomerGoodsOnACompanyOrder``), and so is a customer-grade
		stone of company stock (G1)."""
		with self.assertRaises(frappe.ValidationError) as owned:
			validate_se(
				self.order,
				[fx.se_row(fx.DIAMOND, CUSTOMER_DIAMOND, self.order)],
				warn_only=True,
			)
		self.assertIn("non provided customer Item", str(owned.exception))
		with self.assertRaises(frappe.ValidationError) as graded:
			validate_se(
				self.order,
				[fx.se_row(fx.CUSTOMER_GRADE_DIAMOND, COMPANY_DIAMOND, self.order)],
				warn_only=True,
				allow_substitution=1,
			)
		self.assertIn("Customer Diamond Quality grade", str(graded.exception))

	# ---- OR08 ---------------------------------------------------------------------------
	def _submit_mr(self, order, items):
		doc = fx.Doc(
			doctype="Material Request",
			manufacturing_order=order.name,
			items=items,
			custom_diamond_substitution_reason=None,
			custom_diamond_substitution_by=None,
		)
		real_get_value = frappe.db.get_value

		def get_value(doctype, *args, **kwargs):
			if doctype == "Parent Manufacturing Order":
				return order
			return real_get_value(doctype, *args, **kwargs)

		def get_all(doctype, filters=None, **kwargs):
			# The existing F11 substitution check's own Item Variant Attribute read.
			assert doctype == "Item Variant Attribute", doctype
			return [
				frappe._dict(parent=code, attribute_value=ITEM_GRADES[code])
				for code in filters["parent"][1]
				if code in ITEM_GRADES
			]

		with patch("frappe.db.get_value", side_effect=get_value), patch(
			"frappe.get_all", side_effect=get_all
		), grade_master():
			material_request.validate_customer_diamond_grade(doc)
		return doc

	def test_OR08_customer_grade_diamond_pmo_mr_blocked(self):
		"""A PMO Material Request on an Outright order cannot reserve a customer grade (G2)."""
		with self.assertRaises(frappe.ValidationError) as raised:
			self._submit_mr(
				self.order,
				[fx.Doc(idx=1, item_code=fx.CUSTOMER_GRADE_DIAMOND)],
			)
		self.assertIn("Customer Diamond Quality grade", str(raised.exception))

	def test_OR08_normal_grade_and_outwork_request_pass(self):
		self._submit_mr(self.order, [fx.Doc(idx=1, item_code=fx.DIAMOND)])
		outwork = fx.outwork_pmo(diamond_grade=fx.CUSTOMER_DIAMOND_GRADE)
		doc = self._submit_mr(
			outwork, [fx.Doc(idx=1, item_code=fx.CUSTOMER_GRADE_DIAMOND)]
		)
		self.assertIsNone(doc.custom_diamond_substitution_by)

	# ---- OR09 ---------------------------------------------------------------------------
	@staticmethod
	def _loss(rows, total):
		alloc, _info = opri.tiered_allocate(
			rows,
			total,
			rank_of=lambda r: opri.loss_rank(r["inv"]),
			qty_of=lambda r: r["qty"],
			key_of=lambda r: r["key"],
		)
		return alloc

	def test_OR09_mixed_metal_loss_from_both(self):
		"""Company + customer metal on one operation: the loss reaches both owners once it
		exceeds company metal, and is booked per owner row (ref ``TestTieredAllocate``)."""
		rows = [
			{"key": "CG", "qty": 4.0, "inv": fx.CUSTOMER_GOODS},
			{"key": "RS", "qty": 6.0, "inv": fx.REGULAR_STOCK},
		]
		self.assertEqual(self._loss(rows, 8.0), {"RS": 6.0, "CG": 2.0})

	@unittest.expectedFailure
	def test_OR09_loss_proportional_per_pdf(self):
		"""GAP G5: the PDF says "proportionally from both" (6:4 -> 0.6 / 0.4 of 1 g). The code
		takes it from company metal first. Kept as an expected failure until the client
		confirms which rule is wanted; do not change the waterfall without that."""
		rows = [
			{"key": "CG", "qty": 4.0, "inv": fx.CUSTOMER_GOODS},
			{"key": "RS", "qty": 6.0, "inv": fx.REGULAR_STOCK},
		]
		self.assertEqual(self._loss(rows, 1.0), {"RS": 0.6, "CG": 0.4})

	# ---- OR10 ---------------------------------------------------------------------------
	def test_OR10_24kt_settlement_converts_metal_only(self):
		"""Company holds only 24KT: the 22KT metal row is converted from it, the borrowed
		finding is replaced by the same finding, never converted."""
		received = [
			fx.receive_row(fx.GOLD_22KT, 2.0, fx.CUSTOMER_A, "B-CUST-M"),
			fx.receive_row(fx.CHAIN, 1.0, fx.CUSTOMER_A, "B-CUST-F"),
		]
		owner = {
			fx.CHAIN: {
				"batch_no": "B-REG-F",
				"warehouse": "Central RM",
				"item_code": fx.CHAIN,
				"qty": 1.0,
			}
		}
		rm = {
			fx.GOLD_22KT: {
				"batch_no": "B-REG-24",
				"warehouse": "Central RM",
				"item_code": fx.GOLD_24KT,
				"qty": 1.84,
			}
		}
		_result, mocks = self.run_create_snc(self.order, received, owner, rm)
		conversions = [
			(c.kwargs["source_batch"]["item_code"], c.kwargs["required_item_code"])
			for c in mocks["create_repack_metal_conversion"].call_args_list
		]
		# Owner 24KT -> 22KT, and the mirror on the borrowed batch; no finding in either.
		self.assertEqual(
			conversions, [(fx.GOLD_24KT, fx.GOLD_22KT), (fx.GOLD_22KT, fx.GOLD_24KT)]
		)
		searched = [c.args[1] for c in mocks["find_owner_rm_warehouse"].call_args_list]
		self.assertNotIn(fx.CHAIN, searched)
		rows = mocks["create_material_transfer_work_order"].call_args[0][2]
		self.assertIn(
			(fx.CHAIN, "B-REG-F"), [(r["item_code"], r["batch_no"]) for r in rows]
		)
		# The class is the template (variant_of), not item_group: 24KT -> 22KT converts even
		# where the two purities sit in different item groups.
		templates = {fx.GOLD_24KT: "M", fx.GOLD_22KT: "M", fx.CHAIN: "F"}
		groups = {
			fx.GOLD_24KT: "Metal 24",
			fx.GOLD_22KT: "Metal - V",
			fx.CHAIN: "Finding - V",
		}

		def get_value(doctype, name, field, *a, **k):
			return (templates if field == "variant_of" else groups)[name]

		with patch("frappe.db.get_value", side_effect=get_value):
			snc._assert_same_item_class(fx.GOLD_24KT, fx.GOLD_22KT)
			# Metal is never repacked into a finding, nor a finding into metal.
			for source, target in ((fx.GOLD_24KT, fx.CHAIN), (fx.CHAIN, fx.GOLD_22KT)):
				with self.subTest(source=source, target=target):
					with self.assertRaises(frappe.ValidationError):
						snc._assert_same_item_class(source, target)
