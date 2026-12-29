# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""Client "Customer Goods Test Case" -- the HYBRID scenarios HY01-HY14 (no HY11).

KGGK Hybrid: company metal and diamond, and only the master-set findings (Chains, Golusu,
Nakshi) are the customer's, drawn from the batch received for the order's Ref Customer.

One test per client ID, named after it (see ``customer_goods_matrix.md``). Pure logic in the
suite's idiom: unsaved fake documents, site reads stubbed by key, nothing written. The real
guards run every time; where ``test_hybrid_finding_batches`` already proves an ID, the thin
test here reuses its site stubs and calls the same guard.
"""

from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import frappe

from jewellery_erpnext.customer_subcontracting import hybrid_findings as H
from jewellery_erpnext.customer_subcontracting.sub_utils import snc
from jewellery_erpnext.jewellery_erpnext.customization.stock_entry.doc_events import (
	se_utils,
)
from jewellery_erpnext.jewellery_erpnext.customization.utils import (
	ownership_priority as opri,
)
from jewellery_erpnext.jewellery_erpnext.doc_events import material_request
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events import (
	customer_finding_loss_gate as loss_gate,
)
from jewellery_erpnext.jewellery_erpnext.doctype.parent_manufacturing_order.doc_events import (
	filters_query,
)

# Modules only, so none of their Test* classes is collected again here.
from jewellery_erpnext.jewellery_erpnext.tests import cg_fixtures as fx
from jewellery_erpnext.jewellery_erpnext.tests import (
	test_customer_finding_loss_gate as lg,
)
from jewellery_erpnext.jewellery_erpnext.tests import (
	test_hybrid_finding_batches as hfb,
)

PMO_NAME = hfb.HYBRID_PMO
CUSTOMER = hfb.GK_EXPORT
REF = hfb.REF

ATTRIBUTES = dict(hfb.ATTRIBUTES, **{fx.NAKSHI: fx.FINDING_ATTRIBUTES[fx.NAKSHI]})

OWN_CHAIN = hfb.OWN
OWN_GOLASU = "GJCU0009-2F09-F-GL-01"
OWN_NAKSHI = "GJCU0009-2F09-F-NK-01"
OTHER_CUSTOMER_CHAIN = "MHCU0024-2F09-F-CHA-01"
COMPANY_METAL = "KG2F094-MG22-A1"
COMPANY_DIAMOND = "KG2F094-D-A1"
CUSTOMER_DIAMOND = "GJCU0009-2F09-D-01"

BATCHES = dict(
	hfb.BATCHES,
	**{
		OWN_GOLASU: frappe._dict(hfb.BATCHES[OWN_CHAIN], name=OWN_GOLASU),
		OWN_NAKSHI: frappe._dict(hfb.BATCHES[OWN_CHAIN], name=OWN_NAKSHI),
		OTHER_CUSTOMER_CHAIN: frappe._dict(
			hfb.BATCHES[OWN_CHAIN],
			name=OTHER_CUSTOMER_CHAIN,
			custom_customer=fx.CUSTOMER_B,
		),
		COMPANY_METAL: frappe._dict(hfb.BATCHES[hfb.COMPANY], name=COMPANY_METAL),
		COMPANY_DIAMOND: frappe._dict(hfb.BATCHES[hfb.COMPANY], name=COMPANY_DIAMOND),
	},
)


def _hybrid_order(**fields):
	"""The Hybrid PMO as both ``_is_customer_gold`` and ``hybrid_settlement_context`` read it."""
	values = {
		"name": PMO_NAME,
		"sales_type": "Hybrid",
		"customer": CUSTOMER,
		"ref_customer": REF,
		"is_customer_gold": 0,
		"is_customer_diamond": 0,
		"is_customer_gemstone": 0,
		"is_customer_material": 0,
		"manufacturer": "MFR",
		"diamond_grade": fx.COMPANY_DIAMOND_GRADE,
	}
	values.update(fields)
	return frappe._dict(values)


def _mwo(**fields):
	values = {
		"name": "MWO-HYBRID-1",
		"docstatus": 1,
		"for_fg": 0,
		"manufacturing_order": PMO_NAME,
		"manufacturing_operation": "MOP-1",
		"customer": CUSTOMER,
		"snc_done": 0,
	}
	values.update(fields)
	return hfb._Doc(**values)


def _held(item_code, batch_customer=None, batch_ref_customer=None):
	return fx.receive_row(
		item_code=item_code,
		batch_customer=batch_customer,
		batch_no=f"B-{item_code}-{batch_customer}-{batch_ref_customer}",
		batch_ref_customer=batch_ref_customer,
	)


class TestHybridRules(hfb._Case):
	# ---- site stubs ---------------------------------------------------------------------
	def _validate(self, rows):
		"""``hybrid_findings.validate_hybrid_finding_batches`` on a hand-built MT(WO)."""
		with ExitStack() as stack:
			hfb._site(stack, batches=BATCHES, attributes=ATTRIBUTES)
			stack.enter_context(
				patch(
					"frappe.get_cached_value",
					side_effect=lambda doctype, name, field, *a, **k: (
						1 if (doctype, field) == ("Item", "has_batch_no") else None
					),
				)
			)
			H.validate_hybrid_finding_batches(hfb._entry(rows))

	def _needs_settlement(self, held, order=None, mwo=None):
		"""The live ``snc._mwo_needs_settlement`` with the REAL ``_is_customer_gold``."""
		order = order or _hybrid_order()
		mwo = mwo or _mwo()
		with ExitStack() as stack:
			hfb._site(stack, attributes=ATTRIBUTES)
			stack.enter_context(
				patch(
					"frappe.db.get_value",
					side_effect=hfb._keyed_get_value(
						{"Parent Manufacturing Order": lambda *a, **k: order}
					),
				)
			)
			stack.enter_context(patch.object(snc, "_get_mwo", return_value=mwo))
			stack.enter_context(
				patch.object(snc, "_get_receivable_gold_rows", return_value=held)
			)
			return snc._mwo_needs_settlement(mwo)

	def _assert_valid_hybrid_flow(self, finding, batch_no):
		"""Company metal + company diamond + the customer's own listed finding."""
		self._validate(
			[
				hfb._row(item_code=fx.GOLD_22KT, batch_no=COMPANY_METAL, idx=1),
				hfb._row(item_code=fx.DIAMOND, batch_no=COMPANY_DIAMOND, idx=2),
				hfb._row(item_code=finding, batch_no=batch_no, idx=3),
			]
		)
		self.assertFalse(
			self._needs_settlement(
				[_held(fx.GOLD_22KT), _held(finding, CUSTOMER, REF)],
				order=_hybrid_order(is_customer_gold=1),
			)
		)

	# ---- HY01-HY03: the customer's own listed findings ---------------------------------
	def test_HY01_company_metal_diamond_customer_chain_ok(self):
		self._assert_valid_hybrid_flow(hfb.CHAIN, OWN_CHAIN)

	def test_HY02_golasu_same_customer_ok(self):
		self._assert_valid_hybrid_flow(hfb.GOLUSU_BANGLE, OWN_GOLASU)

	def test_HY03_nakshi_same_customer_ok(self):
		self._assert_valid_hybrid_flow(fx.NAKSHI, OWN_NAKSHI)

	# ---- HY04: another customer's finding --------------------------------------------------
	def test_HY04_other_customer_finding_blocked(self):
		with self.assertRaises(frappe.ValidationError) as raised:
			self._validate(
				[hfb._row(item_code=hfb.CHAIN, batch_no=OTHER_CUSTOMER_CHAIN)]
			)
		message = str(raised.exception)
		self.assertIn(
			"Customer finding does not belong to the selected Work Order customer.",
			message,
		)
		self.assertIn(OTHER_CUSTOMER_CHAIN, message)
		# A company batch is refused too, but it is not "another customer's" finding.
		with self.assertRaises(frappe.ValidationError) as raised:
			self._validate([hfb._row(item_code=hfb.CHAIN, batch_no=hfb.COMPANY)])
		self.assertNotIn("does not belong", str(raised.exception))

	# ---- HY05: no company finding slipped in ----------------------------------------------
	def test_HY05_rejected_no_company_finding_auto_added(self):
		# FIFO fill: company and other-Ref batches come first, yet only the order's own is taken...
		lanes = hfb.TestFifo._allocate(
			self, [(hfb.COMPANY, 5.0), (hfb.OTHER, 5.0), (hfb.OWN, 5.0)]
		)
		self.assertEqual(lanes, {hfb.OWN: ("Customer Goods", CUSTOMER)})
		# ...and with no own batch it throws instead of substituting company stock.
		with self.assertRaises(frappe.ValidationError) as raised:
			hfb.TestFifo._allocate(self, [(hfb.COMPANY, 5.0)], throw=True)
		self.assertIn(REF, str(raised.exception))
		# ...even where the manufacturer allows regular goods instead of customer goods.
		with self.assertRaises(frappe.ValidationError):
			hfb.TestFifo._allocate(
				self, [(hfb.COMPANY, 5.0)], throw=True, manufacturer_allows=True
			)

	# ---- HY06: customer diamond ------------------------------------------------------------
	def test_HY06_customer_grade_diamond_blocked(self):
		order = _hybrid_order()
		# The customer's own diamond batch on a company-diamond Hybrid order.
		row = fx.se_row(fx.DIAMOND, CUSTOMER_DIAMOND, order=order)
		with fx.ownership_guard_site(
			order, {CUSTOMER_DIAMOND: fx.batch(customer=CUSTOMER)}, variant_of="D"
		):
			with self.assertRaises(frappe.ValidationError):
				se_utils.validate_inventory_dimention(fx.stock_entry([row]))
		# A company stone of a Customer Diamond Quality grade.
		grade_row = fx.se_row(fx.CUSTOMER_GRADE_DIAMOND, COMPANY_DIAMOND, order=order)
		with patch.object(
			filters_query,
			"item_diamond_grades",
			return_value={fx.CUSTOMER_GRADE_DIAMOND: fx.CUSTOMER_DIAMOND_GRADE},
		), patch.object(
			filters_query,
			"_grade_flags",
			side_effect=lambda grades: {
				g: int(g == fx.CUSTOMER_DIAMOND_GRADE) for g in grades
			},
		):
			with self.assertRaises(frappe.ValidationError):
				filters_query.refuse_customer_grade_diamond(order, [grade_row])
			# The company grade passes.
			filters_query.refuse_customer_grade_diamond(
				order, [fx.se_row(fx.DIAMOND, COMPANY_DIAMOND, order=order)]
			)

	def test_HY06_own_flagged_grade_exempt_other_flagged_refused(self):
		"""``customer_grade_rows`` through ``validate_inventory_dimention``: a Hybrid order whose
		own ``diamond_grade`` is a flagged grade keeps that stone; another flagged grade is
		still refused."""
		other_grade = "MH99Z"
		other_item = "D-NT-RO-MH99Z-+9.5-10"
		item_grades = {
			fx.DIAMOND: fx.COMPANY_DIAMOND_GRADE,
			fx.CUSTOMER_GRADE_DIAMOND: fx.CUSTOMER_DIAMOND_GRADE,
			other_item: other_grade,
		}
		flags = {fx.CUSTOMER_DIAMOND_GRADE: 1, other_grade: 1}
		order = _hybrid_order(diamond_grade=fx.CUSTOMER_DIAMOND_GRADE)

		def run(item_code):
			row = fx.se_row(item_code, COMPANY_DIAMOND, order=order)
			with fx.ownership_guard_site(
				order, {COMPANY_DIAMOND: fx.batch()}
			), patch.object(
				filters_query,
				"item_diamond_grades",
				side_effect=lambda codes: {
					c: item_grades[c] for c in codes if c in item_grades
				},
			), patch.object(
				filters_query,
				"_grade_flags",
				side_effect=lambda grades: {g: flags.get(g, 0) for g in grades},
			):
				se_utils.validate_inventory_dimention(fx.stock_entry([row]))

		run(fx.CUSTOMER_GRADE_DIAMOND)  # the order's own flagged grade: exempt
		with self.assertRaises(frappe.ValidationError) as raised:
			run(other_item)
		self.assertIn(other_grade, str(raised.exception))

	def test_HY06_material_request_judges_the_alternative_item_before_reserving(self):
		"""A request row reserves its Alternative Item, so a customer-grade stone named there is
		refused too, and before the reserve entry is built."""
		request = SimpleNamespace(
			workflow_state="Material Reserved",
			custom_reserve_se=None,
			manufacturing_order=PMO_NAME,
			items=[
				frappe._dict(
					idx=1,
					item_code=fx.DIAMOND,
					custom_alternative_item=fx.CUSTOMER_GRADE_DIAMOND,
				)
			],
		)
		grades = {
			fx.DIAMOND: fx.COMPANY_DIAMOND_GRADE,
			fx.CUSTOMER_GRADE_DIAMOND: fx.CUSTOMER_DIAMOND_GRADE,
		}
		with patch.object(
			material_request, "validate_gemstone_alternative_items"
		), patch.object(
			material_request, "_diamond_order", return_value=_hybrid_order()
		), patch.object(
			filters_query,
			"item_diamond_grades",
			side_effect=lambda codes: {c: grades[c] for c in codes if c in grades},
		), patch.object(
			filters_query,
			"_grade_flags",
			side_effect=lambda names: {
				g: int(g == fx.CUSTOMER_DIAMOND_GRADE) for g in names
			},
		), patch.object(
			frappe, "new_doc", side_effect=AssertionError("the reserve entry was built")
		):
			with self.assertRaises(frappe.ValidationError) as raised:
				material_request.create_stock_entry(request, None)
		self.assertIn(fx.CUSTOMER_GRADE_DIAMOND, str(raised.exception))

	def test_HY_unlisted_finding_on_company_batch_is_not_an_ownership_error(self):
		"""Customer Gold = Yes makes every finding "customer-provided", but a finding the
		settings table does not list is company stock on a Hybrid order (hybrid_findings): the
		ownership guard must not refuse the company batch the rule forces. Enforced, not
		warn-only, so a refusal would throw."""

		def run(order, item_code):
			row = fx.se_row(item_code, COMPANY_METAL, order=order)
			with ExitStack() as stack:
				hfb._site(stack, batches=BATCHES, attributes=ATTRIBUTES)
				warnings = stack.enter_context(
					fx.ownership_guard_site(order, {COMPANY_METAL: fx.batch()})
				)
				se_utils.validate_inventory_dimention(fx.stock_entry([row]))
			return warnings

		hybrid = _hybrid_order(is_customer_gold=1)
		self.assertEqual(run(hybrid, fx.POST), [])
		# A listed finding still expects the customer's goods...
		with self.assertRaises(frappe.ValidationError):
			run(hybrid, fx.CHAIN)
		# ...and so does an Outwork order's unlisted one: only Hybrid is narrowed.
		outwork = _hybrid_order(
			name=hfb.OUTWORK_PMO, sales_type="Outwork", is_customer_gold=1
		)
		with self.assertRaises(frappe.ValidationError):
			run(outwork, fx.POST)

	def test_HY_lender_keeps_customer_gold_flag(self):
		"""Lender paths keep the plain Customer Gold flag on a Hybrid order: a Hybrid lender
		with Customer Gold = Yes holding its own customer's gold has nothing to lend, and the
		gold it returns keeps that owner. Only settlement-need applies the Hybrid rule."""
		order = _hybrid_order(is_customer_gold=1)
		lender = _mwo(name="MWO-HYBRID-LENDER")
		held = [
			dict(_held(fx.GOLD_22KT, CUSTOMER), batch_no="B-OWN"),
		]

		def get_value(doctype, *args, **kwargs):
			if doctype == "Parent Manufacturing Order":
				return order
			if doctype == "Manufacturing Operation":
				return "In Progress"
			return None

		with ExitStack() as stack:
			hfb._site(stack, attributes=ATTRIBUTES)
			stack.enter_context(patch("frappe.db.get_value", side_effect=get_value))
			# The Customer Gold flag as the lender paths read it, and as settlement reads it.
			self.assertEqual(snc._is_customer_gold(lender, for_settlement=False), 1)
			self.assertEqual(snc._is_customer_gold(lender), 0)
			stack.enter_context(
				patch.object(snc, "_owner_batch_names", return_value=["B-OWN"])
			)
			stack.enter_context(
				patch.object(
					snc,
					"_active_sre_holders",
					return_value=[frappe._dict(mwo=lender.name)],
				)
			)
			stack.enter_context(patch("frappe.get_all", return_value=[lender.name]))
			stack.enter_context(patch.object(snc, "_get_mwo", return_value=lender))
			stack.enter_context(
				patch.object(snc, "_get_receivable_gold_rows", return_value=held)
			)
			lenders = snc._owner_lenders(
				_mwo(name="MWO-BORROWER"), CUSTOMER, fx.GOLD_22KT
			)
		self.assertEqual(lenders, [])

	# ---- HY07 / HY12 / HY13: customer material forces settlement --------------------------
	def test_HY07_customer_metal_forces_settlement(self):
		metal = [_held(fx.GOLD_22KT, CUSTOMER, REF)]
		self.assertTrue(self._needs_settlement(metal))
		# Even when the Hybrid order carries Customer Gold = Yes (was exempt before).
		self.assertTrue(
			self._needs_settlement(metal, order=_hybrid_order(is_customer_gold=1))
		)
		# Company metal alone never needs settlement.
		self.assertFalse(
			self._needs_settlement(
				[_held(fx.GOLD_22KT)], order=_hybrid_order(is_customer_gold=1)
			)
		)

	def test_HY12_restricted_customer_material_triggers_settlement(self):
		for is_customer_gold in (0, 1):
			order = _hybrid_order(is_customer_gold=is_customer_gold)
			# A customer finding outside the master list (Post) is restricted material.
			self.assertTrue(
				self._needs_settlement([_held(fx.POST, CUSTOMER, REF)], order)
			)
			# A listed finding received for another Ref Customer too.
			self.assertTrue(
				self._needs_settlement(
					[_held(hfb.CHAIN, CUSTOMER, hfb.OTHER_REF)], order
				)
			)

	def test_HY13_snc_blocked_while_settlement_pending(self):
		order = _hybrid_order(is_customer_gold=1)
		working = _mwo()
		sibling = frappe._dict(name=working.name, snc_requirement=None, snc_done=0)
		real_get_all = frappe.get_all

		def get_all(doctype, *args, **kwargs):
			if doctype == "Manufacturing Work Order":
				return [sibling]
			return real_get_all(doctype, *args, **kwargs)

		with ExitStack() as stack:
			hfb._site(stack, attributes=ATTRIBUTES)
			stack.enter_context(patch("frappe.get_all", side_effect=get_all))
			stack.enter_context(
				patch(
					"frappe.db.get_value",
					side_effect=hfb._keyed_get_value(
						{"Parent Manufacturing Order": lambda *a, **k: order}
					),
				)
			)
			stack.enter_context(patch.object(snc, "_get_mwo", return_value=working))
			stack.enter_context(
				patch.object(
					snc,
					"_get_receivable_gold_rows",
					return_value=[_held(fx.GOLD_22KT, CUSTOMER, REF)],
				)
			)
			with self.assertRaises(frappe.ValidationError) as raised:
				snc.validate_snc_before_submit(_mwo(name="MWO-HYBRID-FG", for_fg=1))
		self.assertIn("Gold Settlement Pending", str(raised.exception))
		self.assertIn(working.name, str(raised.exception))

	# ---- HY08: the receipt's batch is kept --------------------------------------------------
	def test_HY08_receipt_finding_keeps_batch(self):
		hfb.TestRefCustomerOnBatches.test_a_customer_goods_receipt_stamps_its_ref_customer_on_the_new_batch(
			self
		)
		# And the batch it minted is exactly what the order's finding row must draw.
		self._validate([hfb._row(item_code=hfb.CHAIN, batch_no=OWN_CHAIN)])

	# ---- HY09 / HY10: process loss ----------------------------------------------------------
	def test_HY09_no_loss_on_customer_finding(self):
		blocked = lg.TestGetBlockedFindingBatches._run(
			self,
			[
				lg._mop_row(lg.CHAIN, lg.CG_BATCH, 2.0),
				lg._mop_row(lg.METAL, lg.REG_BATCH, 5.0),
			],
			batches=[
				{
					"name": lg.CG_BATCH,
					"reference_doctype": "Stock Entry",
					"reference_name": lg.RECEIPT_SE,
					"custom_voucher_detail_no": None,
				}
			],
			receipt_ses=[lg.RECEIPT_SE],
		)
		self.assertEqual(blocked, {lg.CG_BATCH: lg.RECEIPT_SE})
		with patch.object(
			loss_gate, "get_blocked_finding_batches", return_value=blocked
		):
			with self.assertRaises(frappe.ValidationError):
				loss_gate.validate_customer_goods_finding_loss_rows(
					lg._DocStub(manual_rows=[lg._loss_row(lg.CHAIN, lg.CG_BATCH)])
				)

	def test_HY10_normal_loss_company_metal(self):
		rows = [
			{"key": "company-metal", "inventory_type": "Regular Stock", "qty": 10.0},
			{"key": "customer-chain", "inventory_type": "Customer Goods", "qty": 2.0},
		]
		allocations, _info = opri.tiered_allocate(
			rows,
			0.25,
			rank_of=lambda r: opri.loss_rank(r["inventory_type"]),
			qty_of=lambda r: r["qty"],
		)
		self.assertEqual(allocations, {"company-metal": 0.25})

	# ---- HY14: the right customer's batch ---------------------------------------------------
	def test_HY14_correct_customer_batch_ok(self):
		self._validate([hfb._row(item_code=hfb.CHAIN, batch_no=OWN_CHAIN)])
		self.assertFalse(self._needs_settlement([_held(hfb.CHAIN, CUSTOMER, REF)]))
