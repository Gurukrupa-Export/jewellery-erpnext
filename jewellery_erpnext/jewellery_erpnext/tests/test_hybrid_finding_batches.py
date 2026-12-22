# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""Customer-batch-only findings for Outwork / Hybrid sales orders.

The module under test is ``customer_subcontracting/hybrid_findings``. Every KG GK order is GK
Export's (GJCU0009); the end customer is the order's Ref Customer. In an Outwork or Hybrid order
(never Outright), a finding listed in Subcontracting Settings may draw only a Customer Goods batch
of GJCU0009 received for that Ref Customer; a Hybrid order's unlisted finding draws only company
stock. Covers the rule, the Stock Entry validator, the batch
picker, both FIFO allocators, Ref Customer stamping on parent / child / ERPNext-minted batches,
and the SNC exemption.

Pure logic in the suite's idiom: fake docs, every site read stubbed by key (anything else goes to
the real call), nothing written.
"""

from contextlib import ExitStack
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase

from jewellery_erpnext.customer_subcontracting import batch_rename
from jewellery_erpnext.customer_subcontracting import hybrid_findings as H
from jewellery_erpnext.customer_subcontracting.sub_utils import snc
from jewellery_erpnext.jewellery_erpnext.customization.batch.doc_events import (
	utils as batch_utils,
)
from jewellery_erpnext.jewellery_erpnext.customization.stock_entry.doc_events import (
	se_utils,
)
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events import (
	main_slip_inject as msi,
)
from jewellery_erpnext.jewellery_erpnext.tests import (
	test_create_child_batches_namespace as namespace,
)

GK_EXPORT = "GJCU0009"
REF = "TNCU0085"
OTHER_REF = "MHCU0024"
MT_WO = "Material Transfer (WORK ORDER)"
RESERVE = "Material transfer to Reserve"

HYBRID_PMO = "PMO-HYBRID-1"
OTHER_HYBRID_PMO = "PMO-HYBRID-2"
NO_REF_PMO = "PMO-HYBRID-NOREF"
OUTRIGHT_PMO = "PMO-OUTRIGHT-1"
OUTWORK_PMO = "PMO-OUTWORK-1"

CHAIN = "F-G-22KT-91.75-Y-CHA-6SC-8.00 INCH"
GOLUSU_BANGLE = "F-G-22KT-91.75-Y-GL-GLB-1.00 INCH"
GOLUSU_OTHER = "F-G-22KT-91.75-Y-GL-GLX-1.00 INCH"
POST = "F-G-22KT-91.75-Y-PO-SOP-1.60*10.00 MM"
METAL = "M-G-22KT-91.75-Y"

# Nakshi / Chains whole; Golusu narrowed to Golusu Bangles -- the four values of the request.
RULES = {"Nakshi": None, "Chains": None, "Golusu": {"Golusu Bangles"}}

ATTRIBUTES = {
	CHAIN: ("Chains", "6 Sadak Chain"),
	GOLUSU_BANGLE: ("Golusu", "Golusu Bangles"),
	GOLUSU_OTHER: ("Golusu", "Golusu Chain"),
	POST: ("Posts", "Screw Post"),
}

PMOS = {
	HYBRID_PMO: frappe._dict(
		name=HYBRID_PMO,
		sales_type="Hybrid",
		customer=GK_EXPORT,
		ref_customer=REF,
		manufacturer="MFR",
	),
	OTHER_HYBRID_PMO: frappe._dict(
		name=OTHER_HYBRID_PMO,
		sales_type="Hybrid",
		customer=GK_EXPORT,
		ref_customer=OTHER_REF,
	),
	NO_REF_PMO: frappe._dict(
		name=NO_REF_PMO, sales_type="Hybrid", customer=GK_EXPORT, ref_customer=None
	),
	OUTRIGHT_PMO: frappe._dict(
		name=OUTRIGHT_PMO, sales_type="Outright", customer=GK_EXPORT, ref_customer=REF
	),
	OUTWORK_PMO: frappe._dict(
		name=OUTWORK_PMO,
		sales_type="Outwork",
		customer=GK_EXPORT,
		ref_customer=REF,
		manufacturer="MFR",
	),
}

OWN = "GJCU0009-2F09-F-CHA-17"
OTHER = "GJCU0009-2F09-F-CHA-18"
NO_REF = "GJCU0009-2F09-F-CHA-19"
COMPANY = "KG2F094-FCHA-A1"
# Another BATCH customer's chain -- never issued to a GK Export order (client test HY04).
FOREIGN = "KACU0043-2F09-F-CHA-01"

BATCHES = {
	OWN: frappe._dict(
		name=OWN,
		custom_inventory_type="Customer Goods",
		custom_customer=GK_EXPORT,
		custom_ref_customer=REF,
	),
	OTHER: frappe._dict(
		name=OTHER,
		custom_inventory_type="Customer Goods",
		custom_customer=GK_EXPORT,
		custom_ref_customer=OTHER_REF,
	),
	NO_REF: frappe._dict(
		name=NO_REF,
		custom_inventory_type="Customer Goods",
		custom_customer=GK_EXPORT,
		custom_ref_customer=None,
	),
	COMPANY: frappe._dict(
		name=COMPANY,
		custom_inventory_type="Regular Stock",
		custom_customer=None,
		custom_ref_customer=None,
	),
	FOREIGN: frappe._dict(
		name=FOREIGN,
		custom_inventory_type="Customer Goods",
		custom_customer="KACU0043",
		custom_ref_customer=REF,
	),
}

_REAL_GET_ALL = frappe.get_all


class _Doc(SimpleNamespace):
	def get(self, key, default=None):
		return getattr(self, key, default)


class _Row(_Doc):
	def db_set(self, key, value):
		setattr(self, key, value)

	def as_dict(self):
		return dict(self.__dict__)


def _entry(rows=(), stock_entry_type=MT_WO, **fields):
	values = {
		"doctype": "Stock Entry",
		"name": "MAT-STE-TEST",
		"stock_entry_type": stock_entry_type,
		"manufacturing_order": None,
		"manufacturing_work_order": None,
		"custom_request_id": None,
		"items": list(rows),
		"flags": frappe._dict(),
	}
	values.update(fields)
	return _Doc(**values)


def _row(item_code=CHAIN, batch_no=OWN, pmo=HYBRID_PMO, idx=1, **fields):
	values = {
		"idx": idx,
		"item_code": item_code,
		"batch_no": batch_no,
		"s_warehouse": "Waxing RM - KGJPL",
		"t_warehouse": "Waxing WO - KGJPL",
		"custom_parent_manufacturing_order": pmo,
		"custom_manufacturing_work_order": None,
		"serial_and_batch_bundle": None,
		"qty": 1.0,
	}
	values.update(fields)
	return _Row(**values)


def _requirement(**fields):
	values = {
		"mode": H.CUSTOMER_MODE,
		"pmo": HYBRID_PMO,
		"customer": GK_EXPORT,
		"ref_customer": REF,
		"problem": None,
		"item_code": CHAIN,
		"finding_category": "Chains",
		"finding_sub_category": "6 Sadak Chain",
	}
	values.update(fields)
	return frappe._dict(values)


def _keyed_get_all(pmos, batches):
	"""``frappe.get_all`` answering the PMO and Batch reads; everything else is real."""

	def get_all(doctype, filters=None, fields=None, **kwargs):
		if doctype in ("Parent Manufacturing Order", "Batch") and isinstance(
			filters, dict
		):
			table = pmos if doctype == "Parent Manufacturing Order" else batches
			wanted = filters["name"][1]
			return [table[name] for name in wanted if name in table]
		return _REAL_GET_ALL(doctype, filters=filters, fields=fields, **kwargs)

	return get_all


def _keyed_get_value(answers):
	"""``frappe.db.get_value`` answering ``answers[doctype]``; every other read is real.

	Never a blanket stub: Frappe loads DocType meta through ``get_value`` too.
	"""
	real = frappe.db.get_value

	def get_value(doctype, *args, **kwargs):
		if doctype in answers:
			return answers[doctype](*args, **kwargs)
		return real(doctype, *args, **kwargs)

	return get_value


def _company_requirement(pmo=HYBRID_PMO, item_code=POST):
	category, sub_category = ATTRIBUTES[item_code]
	return frappe._dict(
		mode=H.COMPANY_MODE,
		pmo=pmo,
		customer=None,
		ref_customer=None,
		problem=None,
		item_code=item_code,
		finding_category=category,
		finding_sub_category=sub_category,
	)


def _site(
	stack,
	rules=RULES,
	pmos=PMOS,
	batches=BATCHES,
	attributes=ATTRIBUTES,
	migrated=True,
	untagged=False,
	manufacturer_allows=False,
):
	"""Enter the patches that stand in for Subcontracting Settings, PMOs, Batches and Items.

	``untagged`` is the untagged-batch fallback setting and ``manufacturer_allows`` the PMO
	manufacturer's "regular goods instead of customer goods"; both off keeps the strict rule.
	"""
	stack.enter_context(
		patch.object(H, "has_settings_capability", return_value=migrated)
	)
	# An unmigrated site reads an empty table, as get_hybrid_finding_rules does.
	rules_mock = stack.enter_context(
		patch.object(
			H, "get_hybrid_finding_rules", return_value=rules if migrated else {}
		)
	)
	stack.enter_context(
		patch.object(H, "untagged_fallback_allowed", return_value=untagged)
	)
	stack.enter_context(
		patch.object(
			H, "_manufacturer_allows_substitution", return_value=manufacturer_allows
		)
	)
	stack.enter_context(
		patch.object(
			H,
			"get_finding_attribute_map",
			side_effect=lambda codes: {
				c: attributes[c] for c in codes if c in attributes
			},
		)
	)
	stack.enter_context(
		patch.object(H, "batch_has_ref_customer_field", return_value=True)
	)
	stack.enter_context(
		patch("frappe.get_all", side_effect=_keyed_get_all(pmos, batches))
	)
	return rules_mock


class _Case(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		# Build the translation cache before any frappe.get_all stub: the first _() reads
		# Translation through get_all and would cache a broken map if the stub caught it.
		frappe._("Customer Batch Required")


class TestRules(_Case):
	def test_a_bare_category_covers_every_sub_category_and_wins_over_a_narrow_row(self):
		settings = frappe._dict(
			hybrid_finding_categories=[
				frappe._dict(finding_category="Nakshi", finding_sub_category=None),
				frappe._dict(
					finding_category="Golusu", finding_sub_category="Golusu Bangles"
				),
				frappe._dict(
					finding_category="Chains", finding_sub_category="6 Sadak Chain"
				),
				frappe._dict(finding_category="Chains", finding_sub_category=None),
			]
		)
		with (
			patch.object(H, "has_settings_capability", return_value=True),
			patch.object(H, "get_customer_gold_settings", return_value=settings),
		):
			rules = H.get_hybrid_finding_rules()
		self.assertEqual(rules, RULES)

	def test_an_unmigrated_site_has_no_rules(self):
		with (
			patch.object(H, "has_settings_capability", return_value=False),
			patch.object(H, "get_customer_gold_settings") as settings,
		):
			self.assertEqual(H.get_hybrid_finding_rules(), {})
		settings.assert_not_called()

	def test_the_untagged_fallback_is_on_until_refused(self):
		# A migrated site that never saved the settings reads the Check as 0 (Frappe's
		# _fix_numeric_types), so 0 and a missing value must both mean "fallback on".
		for stored, expected in ((None, True), (0, True), ("0", True), (1, False)):
			settings = frappe._dict({H.REFUSE_UNTAGGED_FIELD: stored})
			with (
				patch.object(H, "has_settings_capability", return_value=True),
				patch.object(H, "get_customer_gold_settings", return_value=settings),
			):
				self.assertIs(H.untagged_fallback_allowed(), expected, stored)
		with (
			patch.object(H, "has_settings_capability", return_value=False),
			patch.object(H, "get_customer_gold_settings") as unread,
		):
			self.assertTrue(H.untagged_fallback_allowed())
		unread.assert_not_called()

	def test_the_manufacturer_allowance_reads_its_flag(self):
		for stored, expected in ((1, True), ("1", True), (0, False), (None, False)):
			with patch(
				"frappe.db.get_value",
				side_effect=_keyed_get_value({"Manufacturer": lambda *a, **k: stored}),
			):
				self.assertIs(H._manufacturer_allows_substitution("MFR"), expected)
		with patch("frappe.db.get_value") as unread:
			self.assertFalse(H._manufacturer_allows_substitution(None))
		unread.assert_not_called()

	def test_matching(self):
		self.assertTrue(H.matches_rule(RULES, "Chains", "Kodi Chain"))
		self.assertTrue(H.matches_rule(RULES, "Nakshi", None))
		self.assertTrue(H.matches_rule(RULES, "Golusu", "Golusu Bangles"))
		self.assertFalse(H.matches_rule(RULES, "Golusu", "Golusu Chain"))
		self.assertFalse(H.matches_rule(RULES, "Posts", "Screw Post"))
		self.assertFalse(H.matches_rule(RULES, None, None))
		self.assertFalse(H.matches_rule({}, "Chains", None))


class TestHybridRequirement(_Case):
	def _requirement(self, row, entry=None, **site):
		entry = entry or _entry([row])
		with ExitStack() as stack:
			rules = _site(stack, **site)
			return H.hybrid_requirement(entry, row), rules

	def test_a_listed_finding_of_a_hybrid_order_needs_the_ref_customers_batch(self):
		requirement, _rules = self._requirement(_row())
		self.assertEqual(requirement.customer, GK_EXPORT)
		self.assertEqual(requirement.ref_customer, REF)
		self.assertEqual(requirement.pmo, HYBRID_PMO)
		self.assertIsNone(requirement.problem)
		self.assertEqual(requirement.finding_category, "Chains")

	def test_a_sub_category_row_covers_only_that_sub_category(self):
		listed = self._requirement(_row(item_code=GOLUSU_BANGLE))[0]
		self.assertEqual(listed.mode, H.CUSTOMER_MODE)
		# The sibling sub-category is unlisted: company stock on a Hybrid order.
		unlisted = self._requirement(_row(item_code=GOLUSU_OTHER))[0]
		self.assertEqual(unlisted.mode, H.COMPANY_MODE)

	def test_an_unlisted_finding_of_a_hybrid_order_takes_only_company_stock(self):
		requirement = self._requirement(_row(item_code=POST))[0]
		self.assertEqual(requirement.mode, H.COMPANY_MODE)
		self.assertEqual(requirement.pmo, HYBRID_PMO)
		self.assertTrue(H.batch_is_eligible(BATCHES[COMPANY], requirement))
		for batch in (OWN, OTHER, NO_REF):
			self.assertFalse(H.batch_is_eligible(BATCHES[batch], requirement))
		customer_stock = frappe._dict(BATCHES[COMPANY], custom_inventory_type="Customer Stock")
		self.assertFalse(H.batch_is_eligible(customer_stock, requirement))

	def test_an_unlisted_finding_of_an_outwork_or_outright_order_is_left_alone(self):
		for pmo in (OUTWORK_PMO, OUTRIGHT_PMO):
			self.assertIsNone(self._requirement(_row(item_code=POST, pmo=pmo))[0])

	def test_a_row_shared_by_outwork_and_hybrid_orders_holds_an_unlisted_finding_to_company(self):
		requirement = self._requirement(
			_row(item_code=POST, pmo=f"{OUTWORK_PMO}, {HYBRID_PMO}")
		)[0]
		self.assertEqual(requirement.mode, H.COMPANY_MODE)
		self.assertEqual(requirement.pmo, HYBRID_PMO)

	def test_an_unmigrated_site_leaves_every_order_alone(self):
		for item_code in (CHAIN, POST):
			requirement, _rules = self._requirement(
				_row(item_code=item_code), migrated=False
			)
			self.assertIsNone(requirement)

	def test_the_fallbacks_ride_on_the_requirement(self):
		strict = self._requirement(_row(pmo=OUTWORK_PMO))[0]
		self.assertFalse(strict.allow_untagged)
		self.assertFalse(strict.allow_company)
		relaxed = self._requirement(
			_row(pmo=OUTWORK_PMO), untagged=True, manufacturer_allows=True
		)[0]
		self.assertTrue(relaxed.allow_untagged)
		self.assertTrue(relaxed.allow_company)

	def test_company_stock_is_an_outwork_fallback_only(self):
		# HY05: a Hybrid order never takes company stock for a listed finding...
		hybrid = self._requirement(_row(), manufacturer_allows=True)[0]
		self.assertFalse(hybrid.allow_company)
		# ...and neither does a row that also serves one.
		shared = self._requirement(
			_row(pmo=f"{OUTWORK_PMO}, {HYBRID_PMO}"), manufacturer_allows=True
		)[0]
		self.assertFalse(shared.allow_company)

	def test_a_listed_finding_of_an_outwork_order_ranks_its_ref_customers_batch_first(self):
		requirement = self._requirement(_row(pmo=OUTWORK_PMO))[0]
		self.assertEqual(requirement.pmo, OUTWORK_PMO)
		self.assertEqual(requirement.ref_customer, REF)
		self.assertEqual(H.batch_rank(BATCHES[OWN], requirement), H.OWN_BATCH_RANK)
		# Another Ref Customer's chain may be issued; Create SNC swaps it by Ref Customer.
		self.assertEqual(
			H.batch_rank(BATCHES[OTHER], requirement), H.OTHER_REF_BATCH_RANK
		)
		self.assertFalse(H.batch_is_eligible(BATCHES[COMPANY], requirement))
		self.assertFalse(H.batch_is_eligible(BATCHES[FOREIGN], requirement))

	def test_a_listed_finding_of_an_outright_order_takes_only_company_stock(self):
		"""Client spec point 1: a finding set in Subcontracting Settings is the customer's and
		not for an Outright order."""
		requirement = self._requirement(_row(pmo=OUTRIGHT_PMO))[0]
		self.assertEqual(requirement.mode, H.COMPANY_MODE)
		self.assertEqual(requirement.reason, H.LISTED_ON_OUTRIGHT)
		self.assertEqual(requirement.pmo, OUTRIGHT_PMO)
		self.assertTrue(H.batch_is_eligible(BATCHES[COMPANY], requirement))
		for batch in (OWN, OTHER, NO_REF):
			self.assertFalse(H.batch_is_eligible(BATCHES[batch], requirement))
		self.assertIn("Outright order", H.shortfall_hint(requirement))

	def test_a_row_shared_by_an_outright_and_a_hybrid_order_must_be_split(self):
		# The Outright order may not take the customer's chain the Hybrid order must take.
		requirement = self._requirement(_row(pmo=f"{OUTRIGHT_PMO}, {HYBRID_PMO}"))[0]
		self.assertEqual(requirement.problem, "conflict")
		for batch in (OWN, COMPANY):
			self.assertFalse(H.batch_is_eligible(BATCHES[batch], requirement))

	def test_an_empty_table_switches_both_rules_off(self):
		for pmo in (HYBRID_PMO, OUTWORK_PMO):
			for item_code in (CHAIN, POST):
				requirement, _rules = self._requirement(
					_row(item_code=item_code, pmo=pmo), rules={}
				)
				self.assertIsNone(requirement)

	def test_an_out_of_scope_entry_never_reads_the_settings(self):
		row = _row()
		requirement, rules = self._requirement(
			row, entry=_entry([row], stock_entry_type="Material Transfer From Reserve")
		)
		self.assertIsNone(requirement)
		rules.assert_not_called()

	def test_a_non_finding_row_never_reads_the_settings(self):
		requirement, rules = self._requirement(_row(item_code=METAL))
		self.assertIsNone(requirement)
		rules.assert_not_called()

	def test_the_order_falls_back_to_the_header_then_the_work_order(self):
		row = _row(pmo=None)
		on_header = self._requirement(
			row, entry=_entry([row], manufacturing_order=HYBRID_PMO)
		)[0]
		self.assertEqual(on_header.pmo, HYBRID_PMO)

		row = _row(pmo=None)
		entry = _entry([row], manufacturing_work_order="MWO-1")
		with patch(
			"frappe.db.get_value",
			side_effect=_keyed_get_value(
				{"Manufacturing Work Order": lambda *a, **k: HYBRID_PMO}
			),
		):
			on_mwo = self._requirement(row, entry=entry)[0]
		self.assertEqual(on_mwo.ref_customer, REF)

	def test_an_order_without_ref_customer_prefers_batches_without_one(self):
		"""KGGK-SO-26-00417 / KGJPL-SE-CGR-26-00002: both blank, and blank matches blank."""
		requirement = self._requirement(_row(pmo=NO_REF_PMO))[0]
		self.assertIsNone(requirement.problem)
		self.assertIsNone(requirement.ref_customer)
		self.assertEqual(H.batch_rank(BATCHES[NO_REF], requirement), H.OWN_BATCH_RANK)
		# A Hybrid order (this one) takes its own batches only: a tagged one is another end
		# customer's.
		for batch in (OWN, OTHER, COMPANY):
			self.assertFalse(H.batch_is_eligible(BATCHES[batch], requirement))

	def test_a_row_for_two_orders_of_different_ref_customers_matches_nothing(self):
		for pmos in (
			f"{HYBRID_PMO}, {OTHER_HYBRID_PMO}",
			# Blank is a Ref Customer of its own here, not a wildcard.
			f"{HYBRID_PMO}, {NO_REF_PMO}",
		):
			requirement = self._requirement(_row(pmo=pmos))[0]
			self.assertEqual(requirement.problem, "conflict")
			self.assertFalse(H.batch_is_eligible(BATCHES[OWN], requirement))
			self.assertFalse(H.batch_is_eligible(BATCHES[NO_REF], requirement))


class TestBatchEligibility(_Case):
	def test_only_the_ref_customers_customer_goods_batch_is_eligible(self):
		requirement = _requirement()
		self.assertTrue(H.batch_is_eligible(BATCHES[OWN], requirement))
		self.assertFalse(H.batch_is_eligible(BATCHES[OTHER], requirement))
		self.assertFalse(H.batch_is_eligible(BATCHES[NO_REF], requirement))
		self.assertFalse(H.batch_is_eligible(BATCHES[COMPANY], requirement))
		self.assertFalse(H.batch_is_eligible(None, requirement))

	def test_ranks_own_then_untagged_then_other_ref_then_company(self):
		requirement = _requirement(
			allow_untagged=True, allow_other_ref=True, allow_company=True
		)
		self.assertEqual(H.batch_rank(BATCHES[OWN], requirement), H.OWN_BATCH_RANK)
		self.assertEqual(
			H.batch_rank(BATCHES[NO_REF], requirement), H.UNTAGGED_BATCH_RANK
		)
		self.assertEqual(
			H.batch_rank(BATCHES[OTHER], requirement), H.OTHER_REF_BATCH_RANK
		)
		self.assertEqual(
			H.batch_rank(BATCHES[COMPANY], requirement), H.COMPANY_BATCH_RANK
		)
		# Another BATCH customer's goods are never a fallback (HY04).
		self.assertIsNone(H.batch_rank(BATCHES[FOREIGN], requirement))
		# Without the issuing flag (Create SNC's own context) another Ref Customer's is no
		# fallback either: SNC swaps it instead of keeping it.
		self.assertIsNone(H.batch_rank(BATCHES[OTHER], _requirement()))
		customer_stock = frappe._dict(
			BATCHES[COMPANY], custom_inventory_type="Customer Stock"
		)
		self.assertIsNone(H.batch_rank(customer_stock, requirement))

	def test_untagged_is_own_for_an_order_without_ref_customer(self):
		requirement = _requirement(ref_customer=None)
		self.assertEqual(H.batch_rank(BATCHES[NO_REF], requirement), H.OWN_BATCH_RANK)
		self.assertIsNone(H.batch_rank(BATCHES[OWN], requirement))

	def test_another_owners_batch_is_not_eligible_even_for_the_same_ref_customer(self):
		batch = frappe._dict(BATCHES[OWN], custom_customer="KACU0043")
		self.assertFalse(H.batch_is_eligible(batch, _requirement()))


class TestValidator(_Case):
	def _validate(self, entry, **site):
		with ExitStack() as stack:
			_site(stack, **site)
			stack.enter_context(
				patch(
					"frappe.get_cached_value",
					side_effect=lambda doctype, name, field, *a, **k: 1
					if (doctype, field) == ("Item", "has_batch_no")
					else None,
				)
			)
			H.validate_hybrid_finding_batches(entry)

	def test_the_ref_customers_batch_passes(self):
		self._validate(_entry([_row(batch_no=OWN)]))

	def test_a_company_batch_is_rejected_naming_the_ref_customer(self):
		with self.assertRaises(frappe.ValidationError) as raised:
			self._validate(_entry([_row(batch_no=COMPANY)]))
		message = str(raised.exception)
		self.assertIn(COMPANY, message)
		self.assertIn(REF, message)

	def test_another_ref_customers_batch_passes_on_outwork_for_create_snc_to_swap(self):
		self._validate(_entry([_row(batch_no=OTHER, pmo=OUTWORK_PMO)]))

	def test_a_hybrid_order_takes_only_its_own_ref_customers_batch(self):
		"""Client spec point 2: not TNCU0022's, not untagged, not Regular -- whatever the
		fallback settings say."""
		for batch in (OTHER, NO_REF, COMPANY):
			with self.assertRaises(frappe.ValidationError, msg=batch):
				self._validate(
					_entry([_row(batch_no=batch)]),
					untagged=True,
					manufacturer_allows=True,
				)
		self._validate(_entry([_row(batch_no=OWN)]))

	def test_another_batch_customers_finding_is_rejected(self):
		"""Client HY04: the client's own wording leads the message."""
		with self.assertRaises(frappe.ValidationError) as raised:
			self._validate(_entry([_row(batch_no=FOREIGN, pmo=OUTWORK_PMO)]))
		message = str(raised.exception)
		self.assertIn(H.foreign_finding_message(), message)
		self.assertIn(FOREIGN, message)

	def test_a_row_with_no_batch_is_rejected(self):
		with self.assertRaises(frappe.ValidationError):
			self._validate(_entry([_row(batch_no=None)]))

	def test_an_order_without_ref_customer_passes_with_a_batch_without_one(self):
		self._validate(_entry([_row(batch_no=NO_REF, pmo=NO_REF_PMO)]))

	def test_an_order_without_ref_customer_rejects_another_end_customers_batch(self):
		with self.assertRaises(frappe.ValidationError) as raised:
			self._validate(_entry([_row(batch_no=OWN, pmo=NO_REF_PMO)]))
		self.assertIn("has no Ref Customer", str(raised.exception))

	def test_an_outright_order_rejects_a_listed_customer_finding(self):
		for batch in (OWN, OTHER):
			with self.assertRaises(frappe.ValidationError) as raised:
				self._validate(_entry([_row(batch_no=batch, pmo=OUTRIGHT_PMO)]))
			self.assertIn("Outright order", str(raised.exception))
			self.assertNotIn("list the finding", str(raised.exception))
		self._validate(_entry([_row(batch_no=COMPANY, pmo=OUTRIGHT_PMO)]))

	def test_the_reserve_entry_is_checked_too(self):
		with self.assertRaises(frappe.ValidationError):
			self._validate(_entry([_row(batch_no=COMPANY)], stock_entry_type=RESERVE))

	def test_snc_settlement_transfers_are_left_to_snc(self):
		self._validate(
			_entry([_row(batch_no=COMPANY)], custom_request_id="SNC-0123456789")
		)

	def test_the_from_reserve_copy_is_not_checked(self):
		self._validate(
			_entry(
				[_row(batch_no=COMPANY)],
				stock_entry_type="Material Transfer From Reserve",
			)
		)

	def test_an_outwork_order_rejects_a_company_batch_and_passes_its_own(self):
		with self.assertRaises(frappe.ValidationError) as raised:
			self._validate(_entry([_row(batch_no=COMPANY, pmo=OUTWORK_PMO)]))
		message = str(raised.exception)
		self.assertIn(OUTWORK_PMO, message)
		self.assertNotIn("Hybrid order", message)
		self._validate(_entry([_row(batch_no=OWN, pmo=OUTWORK_PMO)]))

	def test_outright_rows_and_company_batches_of_unlisted_findings_pass(self):
		self._validate(
			_entry(
				[
					_row(batch_no=COMPANY, pmo=OUTRIGHT_PMO),
					_row(item_code=POST, batch_no=COMPANY, idx=2),
				]
			)
		)

	def test_an_untagged_batch_passes_on_outwork_only_while_the_fallback_is_on(self):
		with self.assertRaises(frappe.ValidationError):
			self._validate(_entry([_row(batch_no=NO_REF, pmo=OUTWORK_PMO)]))
		self._validate(
			_entry([_row(batch_no=NO_REF, pmo=OUTWORK_PMO)]), untagged=True
		)

	def test_an_outwork_order_takes_company_stock_only_when_its_manufacturer_allows(self):
		entry = _entry([_row(batch_no=COMPANY, pmo=OUTWORK_PMO)])
		with self.assertRaises(frappe.ValidationError):
			self._validate(entry)
		self._validate(
			_entry([_row(batch_no=COMPANY, pmo=OUTWORK_PMO)]), manufacturer_allows=True
		)
		# Never a Hybrid order (HY05), and never another batch customer's goods (HY04).
		with self.assertRaises(frappe.ValidationError):
			self._validate(_entry([_row(batch_no=COMPANY)]), manufacturer_allows=True)
		with self.assertRaises(frappe.ValidationError):
			self._validate(
				_entry([_row(batch_no=FOREIGN, pmo=OUTWORK_PMO)]),
				untagged=True,
				manufacturer_allows=True,
			)

	def test_the_auto_created_copy_of_a_reserve_is_not_re_judged(self):
		"""A reserve made before a settings change still reaches its MOP."""
		self._validate(_entry([_row(batch_no=COMPANY)], auto_created=1))
		with self.assertRaises(frappe.ValidationError):
			self._validate(_entry([_row(batch_no=COMPANY)], auto_created=0))

	def test_a_hybrid_orders_unlisted_finding_rejects_a_customer_batch(self):
		with self.assertRaises(frappe.ValidationError) as raised:
			self._validate(_entry([_row(item_code=POST, batch_no=OWN)]))
		message = str(raised.exception)
		self.assertIn(OWN, message)
		self.assertIn("Customer Batch Only Finding Categories", message)
		self.assertIn("company (Regular Stock) batch", message)
		self.assertNotIn(H.foreign_finding_message(), message)

	def test_a_hybrid_orders_unlisted_finding_without_a_batch_is_not_this_rules_business(self):
		self._validate(_entry([_row(item_code=POST, batch_no=None)]))

	def test_outwork_and_outright_orders_may_draw_an_unlisted_customer_finding(self):
		self._validate(
			_entry(
				[
					_row(item_code=POST, batch_no=OWN, pmo=OUTWORK_PMO),
					_row(item_code=POST, batch_no=OTHER, pmo=OUTRIGHT_PMO, idx=2),
				]
			)
		)

	def test_inward_rows_are_not_checked(self):
		self._validate(_entry([_row(batch_no=COMPANY, s_warehouse=None)]))


class TestPicker(_Case):
	ERPNEXT_LIST = [(OWN, 5.0), (OTHER, 3.0), (NO_REF, 4.0), (COMPANY, 9.0)]

	def _pick(self, filters, erpnext_list=None, **site):
		with ExitStack() as stack:
			_site(stack, **site)
			erpnext = stack.enter_context(
				patch.object(
					H,
					"erpnext_get_batch_no",
					return_value=list(erpnext_list or self.ERPNEXT_LIST),
				)
			)
			result = H.get_batch_no("Batch", "", "name", 0, 20, filters)
		return result, erpnext.call_args.args[-1]

	def test_anything_else_gets_erpnexts_list_unchanged(self):
		result, passed = self._pick({"item_code": CHAIN, "warehouse": "WH"})
		self.assertEqual(result, self.ERPNEXT_LIST)
		self.assertEqual(dict(passed), {"item_code": CHAIN, "warehouse": "WH"})

	def test_a_hybrid_finding_lists_only_its_own_ref_customers_batches(self):
		result, passed = self._pick(
			{
				"item_code": CHAIN,
				"warehouse": "WH",
				"stock_entry_type": MT_WO,
				"parent_manufacturing_order": HYBRID_PMO,
				"manufacturing_order": None,
				"manufacturing_work_order": None,
			}
		)
		# Client spec point 2: only its own Ref Customer's batches are shown.
		self.assertEqual(result, [(OWN, 5.0)])
		# The context keys never reach ERPNext's query.
		self.assertEqual(dict(passed), {"item_code": CHAIN, "warehouse": "WH"})

	def test_an_outwork_finding_lists_its_customers_batches_own_ref_first(self):
		result, _passed = self._pick(
			{
				"item_code": CHAIN,
				"warehouse": "WH",
				"stock_entry_type": MT_WO,
				"parent_manufacturing_order": OUTWORK_PMO,
			}
		)
		self.assertEqual(result, [(OWN, 5.0), (OTHER, 3.0)])

	def test_the_list_is_ranked_own_then_untagged_then_other_ref_then_company(self):
		result, _passed = self._pick(
			{
				"item_code": CHAIN,
				"warehouse": "WH",
				"stock_entry_type": MT_WO,
				"parent_manufacturing_order": OUTWORK_PMO,
			},
			erpnext_list=[
				(COMPANY, 9.0),
				(FOREIGN, 2.0),
				(NO_REF, 4.0),
				(OTHER, 3.0),
				(OWN, 5.0),
			],
			untagged=True,
			manufacturer_allows=True,
		)
		self.assertEqual(
			result, [(OWN, 5.0), (NO_REF, 4.0), (OTHER, 3.0), (COMPANY, 9.0)]
		)

	def test_a_hybrid_orders_unlisted_finding_lists_only_company_batches(self):
		result, _passed = self._pick(
			{
				"item_code": POST,
				"warehouse": "WH",
				"stock_entry_type": MT_WO,
				"parent_manufacturing_order": HYBRID_PMO,
			}
		)
		self.assertEqual(result, [(COMPANY, 9.0)])

	def test_an_outright_order_lists_only_company_batches_for_a_listed_finding(self):
		result, _passed = self._pick(
			{
				"item_code": CHAIN,
				"warehouse": "WH",
				"stock_entry_type": MT_WO,
				"parent_manufacturing_order": OUTRIGHT_PMO,
			}
		)
		self.assertEqual(result, [(COMPANY, 9.0)])

	def test_an_outright_orders_unlisted_finding_gets_erpnexts_list_unchanged(self):
		result, _passed = self._pick(
			{
				"item_code": POST,
				"warehouse": "WH",
				"stock_entry_type": MT_WO,
				"parent_manufacturing_order": OUTRIGHT_PMO,
			}
		)
		self.assertEqual(result, self.ERPNEXT_LIST)

	def test_an_order_without_ref_customer_lists_its_batches_without_one(self):
		"""The reported form: row PMO empty (key not sent), order on the header, both blank."""
		result, _passed = self._pick(
			{
				"item_code": CHAIN,
				"warehouse": "WH",
				"stock_entry_type": MT_WO,
				"manufacturing_order": NO_REF_PMO,
				"manufacturing_work_order": "MWO-1",
			}
		)
		# A Hybrid order: its own (untagged) batches only.
		self.assertEqual(result, [(NO_REF, 4.0)])

	def test_a_hybrid_order_lists_only_its_own_ref_customers_batches_whatever_the_fallbacks(self):
		result, _passed = self._pick(
			{
				"item_code": CHAIN,
				"warehouse": "WH",
				"stock_entry_type": MT_WO,
				"parent_manufacturing_order": HYBRID_PMO,
			},
			untagged=True,
			manufacturer_allows=True,
		)
		self.assertEqual(result, [(OWN, 5.0)])


class TestFifo(_Case):
	"""``se_utils.get_fifo_batches`` -- the Reserve / Department / desk MT(WO) fill."""

	def _allocate(
		self,
		fifo,
		pmo=HYBRID_PMO,
		throw=False,
		customer_gold=0,
		item_code=CHAIN,
		qty=1.0,
		**site,
	):
		entry = _entry(
			stock_entry_type=RESERVE,
			date=None,
			posting_time=None,
			posting_date=None,
			source_warehouse=None,
			main_slip=None,
			to_main_slip=None,
			flags=frappe._dict(throw_batch_error=throw),
		)
		row = _row(
			item_code=item_code,
			batch_no=None,
			pmo=pmo,
			qty=qty,
			inventory_type=None,
			customer=None,
			custom_variant_of="F",
			manufacturing_operation=None,
		)

		def pmo_flags(*args, **kwargs):
			# A Hybrid PMO is not customer gold (an Outwork one usually is), and the
			# manufacturer allows company stock in place of customer goods -- the fallback
			# the rule must override.
			return frappe._dict(
				is_customer_gold=customer_gold,
				is_customer_diamond=0,
				is_customer_gemstone=0,
				is_customer_material=0,
				customer=GK_EXPORT,
				manufacturer="MFR",
			)

		with ExitStack() as stack:
			_site(stack, **site)
			stack.enter_context(
				patch.object(
					se_utils,
					"get_auto_batch_nos",
					return_value=[frappe._dict(batch_no=b, qty=q) for b, q in fifo],
				)
			)
			stack.enter_context(
				patch.object(se_utils, "is_customer_sample_batch", return_value=False)
			)
			stack.enter_context(
				patch.object(se_utils, "bulk_map", return_value=BATCHES)
			)
			stack.enter_context(
				patch(
					"frappe.db.get_value",
					side_effect=_keyed_get_value(
						{
							"Parent Manufacturing Order": pmo_flags,
							"Manufacturer": lambda *a, **k: 1,
						}
					),
				)
			)
			rows = se_utils.get_fifo_batches(entry, row)
		return {
			r.get("batch_no"): (r.get("inventory_type"), r.get("customer"))
			for r in rows
		}

	def test_a_hybrid_finding_skips_earlier_batches_for_its_customers_own(self):
		lanes = self._allocate([(COMPANY, 5.0), (OTHER, 5.0), (OWN, 5.0)])
		self.assertEqual(lanes, {OWN: ("Customer Goods", GK_EXPORT)})

	def test_an_outwork_finding_prefers_its_own_ref_customers_batch(self):
		# Customer gold alone would take OTHER: same owner (GJCU0009), another Ref Customer.
		for customer_gold in (0, 1):
			lanes = self._allocate(
				[(COMPANY, 5.0), (OTHER, 5.0), (OWN, 5.0)],
				pmo=OUTWORK_PMO,
				customer_gold=customer_gold,
			)
			self.assertEqual(lanes, {OWN: ("Customer Goods", GK_EXPORT)})

	def test_own_batches_first_then_untagged_ones(self):
		lanes = self._allocate(
			[(COMPANY, 5.0), (NO_REF, 5.0), (OTHER, 5.0), (OWN, 5.0)],
			pmo=OUTWORK_PMO,
			customer_gold=1,
			qty=8.0,
			untagged=True,
		)
		self.assertEqual(list(lanes), [OWN, NO_REF])
		self.assertEqual(lanes[NO_REF], ("Customer Goods", GK_EXPORT))

	def test_a_hybrid_order_draws_only_its_own_ref_customers_batch(self):
		fifo = [(OTHER, 5.0), (NO_REF, 5.0), (COMPANY, 5.0), (OWN, 5.0)]
		lanes = self._allocate(fifo, untagged=True, manufacturer_allows=True)
		self.assertEqual(lanes, {OWN: ("Customer Goods", GK_EXPORT)})
		with self.assertRaises(frappe.ValidationError):
			self._allocate(
				fifo[:3], throw=True, untagged=True, manufacturer_allows=True
			)

	def test_an_outright_orders_listed_finding_skips_customer_batches(self):
		lanes = self._allocate(
			[(OWN, 5.0), (OTHER, 5.0), (COMPANY, 5.0)], pmo=OUTRIGHT_PMO
		)
		self.assertEqual(lanes, {COMPANY: ("Regular Stock", None)})
		with self.assertRaises(frappe.ValidationError) as raised:
			self._allocate([(OWN, 5.0)], pmo=OUTRIGHT_PMO, throw=True)
		self.assertIn("Outright order", str(raised.exception))

	def test_another_ref_customers_finding_comes_after_the_orders_own(self):
		lanes = self._allocate(
			[(OTHER, 5.0), (COMPANY, 5.0), (OWN, 2.0)],
			pmo=OUTWORK_PMO,
			customer_gold=1,
			qty=4.0,
			manufacturer_allows=True,
		)
		self.assertEqual(list(lanes), [OWN, OTHER])
		self.assertEqual(lanes[OTHER], ("Customer Goods", GK_EXPORT))

	def test_an_outwork_order_falls_back_to_company_stock_last(self):
		lanes = self._allocate(
			[(COMPANY, 5.0), (FOREIGN, 5.0), (OWN, 2.0)],
			pmo=OUTWORK_PMO,
			customer_gold=1,
			qty=4.0,
			manufacturer_allows=True,
		)
		self.assertEqual(list(lanes), [OWN, COMPANY])
		self.assertEqual(lanes[OWN], ("Customer Goods", GK_EXPORT))
		# The company batch travels in its own lane, so Create SNC can swap it back.
		self.assertEqual(lanes[COMPANY][0], "Regular Stock")

	def test_a_hybrid_order_never_falls_back_to_company_stock(self):
		with self.assertRaises(frappe.ValidationError):
			self._allocate([(COMPANY, 5.0)], throw=True, manufacturer_allows=True)

	def test_a_hybrid_orders_unlisted_finding_skips_customer_batches(self):
		# With Customer Gold = Yes the order expects Customer Goods for findings; the rule wins.
		for customer_gold in (0, 1):
			lanes = self._allocate(
				[(OWN, 5.0), (OTHER, 5.0), (COMPANY, 5.0)],
				item_code=POST,
				customer_gold=customer_gold,
			)
			self.assertEqual(lanes, {COMPANY: ("Regular Stock", None)})

	def test_a_hybrid_orders_unlisted_finding_short_of_company_stock_says_why(self):
		with self.assertRaises(frappe.ValidationError) as raised:
			self._allocate([(OWN, 5.0)], item_code=POST, throw=True)
		self.assertIn("Customer Batch Only Finding Categories", str(raised.exception))

	def test_outwork_and_outright_unlisted_findings_keep_plain_fifo(self):
		for pmo in (OUTWORK_PMO, OUTRIGHT_PMO):
			lanes = self._allocate([(OWN, 5.0), (COMPANY, 5.0)], pmo=pmo, item_code=POST)
			self.assertEqual(list(lanes), [OWN])

	def test_other_sales_types_keep_plain_fifo(self):
		lanes = self._allocate([(COMPANY, 5.0), (OWN, 5.0)], pmo=OUTRIGHT_PMO)
		self.assertEqual(list(lanes), [COMPANY])

	def test_an_order_without_ref_customer_takes_its_batch_without_one(self):
		lanes = self._allocate(
			[(COMPANY, 5.0), (OWN, 5.0), (NO_REF, 5.0)], pmo=NO_REF_PMO
		)
		self.assertEqual(lanes, {NO_REF: ("Customer Goods", GK_EXPORT)})

	def test_a_shortfall_names_the_ref_customer(self):
		with self.assertRaises(frappe.ValidationError) as raised:
			self._allocate([(COMPANY, 5.0), (FOREIGN, 5.0)], throw=True)
		self.assertIn(REF, str(raised.exception))


class TestEmployeeIrInjection(_Case):
	"""``main_slip_inject._expand_source_rows_for_fifo`` -- the Employee IR receive leg."""

	def _expand(self, pool, requirement=None):
		entry = _entry(
			manufacturing_order=HYBRID_PMO,
			posting_date="2026-10-06",
			posting_time="10:00:00",
		)
		row = {
			"item_code": CHAIN,
			"s_warehouse": "Labh Main Slip - KGJPL",
			"t_warehouse": "Waxing WO - KGJPL",
			"qty": 1.0,
			"serial_no": None,
			"batch_no": None,
		}
		with ExitStack() as stack:
			stack.enter_context(
				patch.object(
					msi,
					"capped_auto_batch_nos",
					return_value=[frappe._dict(batch_no=b, qty=q) for b, q in pool],
				)
			)
			stack.enter_context(
				patch.object(
					msi, "_select_fifo_batches_reservable_at_dest", return_value=None
				)
			)
			stack.enter_context(
				patch(
					"frappe.get_cached_value",
					side_effect=lambda doctype, name, field, *a, **k: 1
					if (doctype, field) == ("Item", "has_batch_no")
					else None,
				)
			)
			stack.enter_context(
				patch.object(
					msi, "hybrid_requirement", return_value=requirement or _requirement()
				)
			)
			stack.enter_context(
				patch.object(msi, "get_batch_ownership_map", return_value=BATCHES)
			)
			stack.enter_context(
				patch.object(
					msi,
					"batch_priority_map",
					side_effect=lambda names: {
						name: {
							"inventory_type": BATCHES[name].custom_inventory_type,
							"customer": BATCHES[name].custom_customer,
						}
						for name in names
					},
				)
			)
			stack.enter_context(
				patch.object(msi, "batch_sort_key", side_effect=lambda *a, **k: 0)
			)
			return msi._expand_source_rows_for_fifo(entry, row)

	def test_only_the_customers_own_batch_is_drawn(self):
		out = self._expand([(COMPANY, 5.0), (OTHER, 5.0), (OWN, 5.0)])
		self.assertEqual([line["batch_no"] for line in out], [OWN])
		self.assertEqual(out[0]["qty"], 1.0)

	def test_no_own_batch_throws_naming_the_ref_customer(self):
		with self.assertRaises(frappe.ValidationError) as raised:
			self._expand([(COMPANY, 5.0), (OTHER, 5.0)])
		self.assertIn(REF, str(raised.exception))

	def test_too_little_own_stock_throws_naming_the_ref_customer(self):
		with self.assertRaises(frappe.ValidationError) as raised:
			self._expand([(OWN, 0.4), (COMPANY, 5.0)])
		self.assertIn(REF, str(raised.exception))

	def test_own_batches_are_drawn_before_untagged_ones(self):
		out = self._expand(
			[(NO_REF, 5.0), (OTHER, 5.0), (OWN, 5.0)],
			_requirement(allow_untagged=True),
		)
		self.assertEqual([line["batch_no"] for line in out], [OWN])
		out = self._expand(
			[(NO_REF, 5.0), (OTHER, 5.0)], _requirement(allow_untagged=True)
		)
		self.assertEqual([line["batch_no"] for line in out], [NO_REF])

	def test_a_hybrid_orders_unlisted_finding_draws_only_company_stock(self):
		out = self._expand(
			[(OWN, 5.0), (OTHER, 5.0), (COMPANY, 5.0)], _company_requirement()
		)
		self.assertEqual([line["batch_no"] for line in out], [COMPANY])

	def test_a_hybrid_orders_unlisted_finding_with_only_customer_stock_throws(self):
		with self.assertRaises(frappe.ValidationError) as raised:
			self._expand([(OWN, 5.0), (OTHER, 5.0)], _company_requirement())
		self.assertIn("Customer Batch Only Finding Categories", str(raised.exception))


class TestRefCustomerOnBatches(_Case):
	def test_a_customer_goods_receipt_stamps_its_ref_customer_on_the_new_batch(self):
		inserted = []

		def new_doc(doctype):
			batch = frappe._dict(insert=MagicMock())
			inserted.append(batch)
			return batch

		doc = _Doc(
			doctype="Stock Entry",
			stock_entry_type="Customer Goods Received",
			_customer=GK_EXPORT,
			ref_customer=REF,
			name="KGJPL-SE-CGR-TEST",
			items=[
				_Row(
					name="row-1",
					item_code="M-G-24KT-99.9-Y",
					batch_no=None,
					customer=GK_EXPORT,
				)
			],
		)
		today = MagicMock()
		today.today.return_value = datetime(2026, 10, 6)
		with (
			patch.object(batch_rename, "get_year_code", return_value="2F"),
			patch.object(batch_rename, "get_next_serial", return_value="01"),
			patch.object(batch_rename, "_source_row_rate", return_value=0.0),
			patch.object(
				batch_rename, "_get_customer_gold_receipt_type", return_value=None
			),
			patch.object(batch_rename.frappe, "new_doc", side_effect=new_doc),
			patch.object(batch_rename.frappe.db, "exists", return_value=False),
			patch.object(batch_rename, "datetime", today),
		):
			batch_rename.create_parent_batches(doc)

		self.assertEqual(len(inserted), 1)
		self.assertEqual(inserted[0].custom_ref_customer, REF)
		self.assertEqual(inserted[0].custom_customer, GK_EXPORT)

	def _mint_children(self, doc, ref_customers):
		table = namespace._BatchTable(
			{row.batch_no for row in doc.items if row.batch_no}
		)
		with (
			patch(
				"frappe.new_doc",
				side_effect=lambda doctype: namespace._FakeBatch(table),
			),
			patch("frappe.db.sql", side_effect=table.sql),
			patch("frappe.db.exists", side_effect=table.exists),
			patch.object(
				batch_rename,
				"get_batch_ref_customer_map",
				side_effect=lambda names: {n: ref_customers.get(n) for n in names},
			),
		):
			batch_rename.create_child_batches(doc)
		return table.minted

	def test_each_process_loss_keeps_the_ref_customer_of_its_own_source(self):
		first = "GJCU0009-2F09-M-G-22KT-91.75-Y-03-A"
		second = "GJCU0009-2F09-M-G-22KT-91.75-Y-04"
		doc = namespace._entry(
			[
				namespace._consume("c1", first),
				namespace._produce("p1"),
				namespace._consume("c2", second),
				namespace._produce("p2"),
			]
		)
		minted = self._mint_children(doc, {first: REF, second: OTHER_REF})
		self.assertEqual([b.custom_ref_customer for b in minted], [REF, OTHER_REF])

	def test_a_conversion_of_one_ref_customers_material_keeps_it(self):
		a = "GJCU0009-2F09-M-G-24KT-99.9-Y-12"
		b = "GJCU0009-2F09-M-G-24KT-99.9-Y-13"
		doc = namespace._entry(
			[
				namespace._consume("c1", a, item_code="M-G-24KT-99.9-Y"),
				namespace._consume("c2", b, item_code="M-G-24KT-99.9-Y"),
				namespace._produce("p1", item_code="M-G-22KT-91.75-Y"),
			],
			stock_entry_type="Repack-Metal Conversion",
		)
		minted = self._mint_children(doc, {a: REF, b: REF})
		self.assertEqual([m.custom_ref_customer for m in minted], [REF])

	def test_a_conversion_mixing_two_ref_customers_is_left_blank(self):
		a = "GJCU0009-2F09-M-G-24KT-99.9-Y-12"
		b = "GJCU0009-2F09-M-G-24KT-99.9-Y-13"
		doc = namespace._entry(
			[
				namespace._consume("c1", a, item_code="M-G-24KT-99.9-Y"),
				namespace._consume("c2", b, item_code="M-G-24KT-99.9-Y"),
				namespace._produce("p1", item_code="M-G-22KT-91.75-Y"),
			],
			stock_entry_type="Repack-Metal Conversion",
		)
		minted = self._mint_children(doc, {a: REF, b: OTHER_REF})
		self.assertEqual([m.custom_ref_customer for m in minted], [None])

	def _stamp(self, batch, ref_customer=REF, columns=True, is_customer_inventory=True):
		db = MagicMock()
		db.has_column.return_value = columns
		db.get_value.side_effect = (
			lambda doctype, name=None, fieldname=None, **kw: ref_customer
			if (doctype, fieldname) == ("Stock Entry", "ref_customer")
			else None
		)
		with patch.object(batch_utils.frappe, "db", db):
			batch_utils._stamp_ref_customer(batch, is_customer_inventory)
		return batch

	def _batch(self, **fields):
		values = {
			"reference_doctype": "Stock Entry",
			"reference_name": "KGJPL-SE-CGR-TEST",
			"custom_ref_customer": None,
		}
		values.update(fields)
		return SimpleNamespace(**values)

	def test_an_erpnext_minted_customer_batch_takes_its_receipts_ref_customer(self):
		self.assertEqual(self._stamp(self._batch()).custom_ref_customer, REF)

	def test_a_stamped_batch_is_never_restamped(self):
		batch = self._stamp(self._batch(custom_ref_customer=OTHER_REF))
		self.assertEqual(batch.custom_ref_customer, OTHER_REF)

	def test_company_batches_and_unmigrated_sites_are_left_alone(self):
		self.assertIsNone(
			self._stamp(self._batch(), is_customer_inventory=False).custom_ref_customer
		)
		self.assertIsNone(self._stamp(self._batch(), columns=False).custom_ref_customer)
		self.assertIsNone(
			self._stamp(
				self._batch(reference_doctype="Purchase Receipt")
			).custom_ref_customer
		)


class TestSncExemption(_Case):
	MWO = _Doc(
		name="MWO-HYBRID-1",
		docstatus=1,
		manufacturing_order=HYBRID_PMO,
		manufacturing_operation="MOP-1",
		customer=GK_EXPORT,
	)

	@staticmethod
	def _held(item_code, batch_ref_customer, batch_customer=GK_EXPORT):
		return {
			"item_code": item_code,
			"batch_no": f"B-{item_code}-{batch_ref_customer}",
			"qty": 1.0,
			"inventory_type": "Customer Goods" if batch_customer else "Regular Stock",
			"batch_customer": batch_customer,
			"customer": batch_customer,
			"batch_voucher_type": "Customer Subcontracting",
			"batch_ref_customer": batch_ref_customer,
		}

	def _needs_settlement(
		self, held, pmo=HYBRID_PMO, rules=RULES, customer_gold=0, untagged=False
	):
		with ExitStack() as stack:
			_site(stack, rules=rules, untagged=untagged)
			stack.enter_context(
				patch(
					"frappe.db.get_value",
					side_effect=_keyed_get_value(
						{"Parent Manufacturing Order": lambda *a, **k: PMOS[pmo]}
					),
				)
			)
			stack.enter_context(patch.object(snc, "_get_mwo", return_value=self.MWO))
			stack.enter_context(
				patch.object(snc, "_is_customer_gold", return_value=customer_gold)
			)
			stack.enter_context(
				patch.object(snc, "_get_receivable_gold_rows", return_value=held)
			)
			return snc._mwo_needs_settlement(self.MWO)

	def test_the_customers_own_listed_finding_is_not_borrowed(self):
		self.assertFalse(self._needs_settlement([self._held(CHAIN, REF)]))

	def test_another_ref_customers_finding_is_still_borrowed(self):
		self.assertTrue(self._needs_settlement([self._held(CHAIN, OTHER_REF)]))

	def test_an_order_without_ref_customer_owns_its_batch_without_one(self):
		self.assertFalse(
			self._needs_settlement([self._held(CHAIN, None)], pmo=NO_REF_PMO)
		)
		# ...but another end customer's tagged finding is still borrowed.
		self.assertTrue(
			self._needs_settlement([self._held(CHAIN, REF)], pmo=NO_REF_PMO)
		)

	def test_an_unlisted_customer_finding_is_still_borrowed(self):
		self.assertTrue(self._needs_settlement([self._held(POST, REF)]))

	def test_an_outwork_orders_own_listed_finding_is_not_borrowed(self):
		self.assertFalse(
			self._needs_settlement([self._held(CHAIN, REF)], pmo=OUTWORK_PMO)
		)
		self.assertTrue(
			self._needs_settlement([self._held(CHAIN, OTHER_REF)], pmo=OUTWORK_PMO)
		)

	# The swap, keyed on the batch's customer, for findings the settings table does not list.

	def test_an_outright_order_holding_a_customers_unlisted_finding_swaps_it(self):
		self.assertTrue(
			self._needs_settlement([self._held(POST, REF)], pmo=OUTRIGHT_PMO)
		)

	def test_an_outright_order_holding_company_findings_owes_nothing(self):
		self.assertFalse(
			self._needs_settlement(
				[self._held(POST, None, batch_customer=None)], pmo=OUTRIGHT_PMO
			)
		)

	def test_an_outwork_order_holding_its_own_customers_unlisted_finding_keeps_it(self):
		self.assertFalse(
			self._needs_settlement(
				[self._held(POST, REF)], pmo=OUTWORK_PMO, customer_gold=1
			)
		)
		# ...but another customer's is borrowed.
		self.assertTrue(
			self._needs_settlement(
				[self._held(POST, REF, batch_customer="KACU0043")],
				pmo=OUTWORK_PMO,
				customer_gold=1,
			)
		)

	def test_an_untagged_finding_is_kept_on_outwork_and_swapped_on_hybrid(self):
		held = [self._held(CHAIN, None)]
		self.assertFalse(self._needs_settlement(held, pmo=OUTWORK_PMO, untagged=True))
		self.assertTrue(self._needs_settlement(held, pmo=OUTWORK_PMO, untagged=False))
		# A Hybrid order owns only its Ref Customer's batch, whatever the setting.
		self.assertTrue(self._needs_settlement(held, pmo=HYBRID_PMO, untagged=True))

	def test_an_outwork_order_on_company_fallback_stock_is_swapped(self):
		self.assertTrue(
			self._needs_settlement(
				[self._held(CHAIN, None, batch_customer=None)],
				pmo=OUTWORK_PMO,
				customer_gold=1,
			)
		)

	def test_a_hybrid_order_holding_an_unlisted_customer_finding_swaps_it(self):
		# Stock drawn before the company-only rule: still settled as borrowed.
		self.assertTrue(self._needs_settlement([self._held(POST, REF)]))

	def test_other_sales_types_are_unchanged(self):
		self.assertTrue(
			self._needs_settlement([self._held(CHAIN, REF)], pmo=OUTRIGHT_PMO)
		)

	def test_an_empty_table_leaves_settlement_unchanged(self):
		self.assertTrue(self._needs_settlement([self._held(CHAIN, REF)], rules={}))

	def test_metal_rows_never_read_the_hybrid_settings(self):
		with patch.object(H, "get_hybrid_finding_rules") as rules:
			self.assertIsNone(
				H.hybrid_settlement_context(HYBRID_PMO, ["M-G-22KT-91.75-Y"])
			)
		rules.assert_not_called()


class TestRefCustomerSwap(_Case):
	"""Create SNC swaps a listed finding by Ref Customer (client: MHCU0012 order, TNCU0022 chain).

	The order customer is GK Export on every KGGK batch, so the end customer is what decides:
	another Ref Customer's chain goes back to store and the order's own Ref Customer's comes in;
	with none of the order's own in store, Create SNC refuses.
	"""

	MWO = _Doc(
		name="MWO-OUTWORK-1",
		docstatus=1,
		manufacturing_order=OUTWORK_PMO,
		manufacturing_operation="MOP-1",
		customer=GK_EXPORT,
		company="KG GK Jewellers Private Limited",
		snc_done=0,
	)

	@staticmethod
	def _held(item_code, batch_ref_customer, batch_customer=GK_EXPORT, qty=1.0):
		return {
			"item_code": item_code,
			"batch_no": f"B-{item_code}-{batch_ref_customer}",
			"qty": qty,
			"custom_pure_qty": round(qty * 0.9175, 3),
			"inventory_type": "Customer Goods" if batch_customer else "Regular Stock",
			"batch_customer": batch_customer,
			"customer": batch_customer,
			"batch_voucher_type": "Customer Subcontracting",
			"batch_ref_customer": batch_ref_customer,
			"s_warehouse": "Waxing WO - KGJPL",
		}

	def _context(self, pmo=OUTWORK_PMO, untagged=False):
		with ExitStack() as stack:
			_site(stack, untagged=untagged)
			stack.enter_context(
				patch(
					"frappe.db.get_value",
					side_effect=_keyed_get_value(
						{"Parent Manufacturing Order": lambda *a, **k: PMOS[pmo]}
					),
				)
			)
			return H.hybrid_settlement_context(pmo, [CHAIN, POST])

	def test_needs_ref_swap_matrix(self):
		context = self._context(untagged=True)
		self.assertTrue(H.needs_ref_swap(context, self._held(CHAIN, OTHER_REF)))
		# The order's own Ref Customer's chain: no swap.
		self.assertFalse(H.needs_ref_swap(context, self._held(CHAIN, REF)))
		# Untagged: no end customer to give it back to, kept.
		self.assertFalse(H.needs_ref_swap(context, self._held(CHAIN, None)))
		# An unlisted finding is not swapped by Ref Customer.
		self.assertFalse(H.needs_ref_swap(context, self._held(POST, OTHER_REF)))
		# Another batch customer's goods are the plain customer settlement's business.
		self.assertFalse(
			H.needs_ref_swap(
				context, self._held(CHAIN, OTHER_REF, batch_customer="KACU0043")
			)
		)
		# Company stock is no customer's.
		self.assertFalse(
			H.needs_ref_swap(context, self._held(CHAIN, None, batch_customer=None))
		)
		# An order without a Ref Customer swaps any tagged batch for an untagged one.
		no_ref = frappe._dict(context, ref_customer=None)
		self.assertTrue(H.needs_ref_swap(no_ref, self._held(CHAIN, REF)))
		self.assertFalse(H.needs_ref_swap(no_ref, self._held(CHAIN, None)))
		self.assertFalse(H.needs_ref_swap(None, self._held(CHAIN, OTHER_REF)))
		# Outwork with the untagged fallback refused, and any Hybrid order: an untagged chain
		# is not the order's Ref Customer's either, so it is swapped.
		self.assertTrue(
			H.needs_ref_swap(self._context(untagged=False), self._held(CHAIN, None))
		)
		hybrid = self._context(pmo=HYBRID_PMO, untagged=True)
		self.assertTrue(H.needs_ref_swap(hybrid, self._held(CHAIN, None)))
		self.assertTrue(H.needs_ref_swap(hybrid, self._held(CHAIN, OTHER_REF)))
		self.assertFalse(H.needs_ref_swap(hybrid, self._held(CHAIN, REF)))

	def _needs_settlement(self, held, pmo=OUTWORK_PMO, customer_gold=1):
		with ExitStack() as stack:
			_site(stack)
			stack.enter_context(
				patch(
					"frappe.db.get_value",
					side_effect=_keyed_get_value(
						{"Parent Manufacturing Order": lambda *a, **k: PMOS[pmo]}
					),
				)
			)
			stack.enter_context(patch.object(snc, "_get_mwo", return_value=self.MWO))
			stack.enter_context(
				patch.object(snc, "_is_customer_gold", return_value=customer_gold)
			)
			stack.enter_context(
				patch.object(snc, "_get_receivable_gold_rows", return_value=held)
			)
			return snc._mwo_needs_settlement(self.MWO)

	def test_a_customer_gold_outwork_order_settles_another_ref_customers_chain(self):
		"""Before: batch customer GK Export == order customer, so never settled."""
		self.assertTrue(self._needs_settlement([self._held(CHAIN, OTHER_REF)]))
		self.assertFalse(self._needs_settlement([self._held(CHAIN, REF)]))
		# Unlisted findings keep the batch-customer rule: GK Export's own, nothing to settle.
		self.assertFalse(self._needs_settlement([self._held(POST, OTHER_REF)]))

	def test_a_hybrid_order_settles_another_ref_customers_chain(self):
		self.assertTrue(
			self._needs_settlement(
				[self._held(CHAIN, OTHER_REF)], pmo=HYBRID_PMO, customer_gold=0
			)
		)

	def _create_snc(self, held, pmo=OUTWORK_PMO, customer_gold=1, found=True):
		mwo = _Doc(**dict(vars(self.MWO), manufacturing_order=pmo))
		calls = frappe._dict(finder=[], transfer=None, receive=None)

		def finder(owner, item_code, qty, **kwargs):
			calls.finder.append((owner, item_code, kwargs.get("batch_nos")))
			if not found:
				return None
			return {
				"batch_no": "B-OWN-REF",
				"item_code": item_code,
				"warehouse": "Store RM - KGJPL",
				"qty": qty,
				"available_qty": 5.0,
			}

		def transfer(_mwo, _original, rows, owner_customer=None):
			calls.transfer = (rows, owner_customer)
			return "MAT-STE-SNC-T"

		def receive(_mwo, warehouse, receive_items=None):
			calls.receive = receive_items
			return "MAT-STE-SNC-R"

		with ExitStack() as stack:
			_site(stack)
			stack.enter_context(
				patch(
					"frappe.db.get_value",
					side_effect=_keyed_get_value(
						{"Parent Manufacturing Order": lambda *a, **k: PMOS[pmo]}
					),
				)
			)
			for name, value in (
				("_get_mwo", mwo),
				("_throw_if_already_settled", None),
				("validate_button_visibility", True),
				("_throw_unless_all_in_last_department", None),
				("_get_original_material_transfer", _Doc(company="KG", branch="B")),
				("_is_customer_gold", customer_gold),
				("_get_receivable_gold_rows", held),
				("_get_snc_source_warehouses", ["Store RM - KGJPL"]),
				("_prelock_settlement_counters", None),
			):
				stack.enter_context(patch.object(snc, name, return_value=value))
			stack.enter_context(
				patch.object(
					snc,
					"ref_owner_batch_names",
					side_effect=lambda customer, item, ref: [f"B-{item}-{ref}"],
				)
			)
			stack.enter_context(
				patch.object(snc, "find_owner_rm_warehouse", side_effect=finder)
			)
			stack.enter_context(
				patch.object(snc, "_consumable_batch_qty_map", return_value={})
			)
			stack.enter_context(
				patch.object(snc, "trigger_make_receive", side_effect=receive)
			)
			stack.enter_context(
				patch.object(
					snc, "create_material_transfer_work_order", side_effect=transfer
				)
			)
			stack.enter_context(patch("frappe.db.set_value"))
			snc.create_snc(mwo.name)
		return calls

	def test_create_snc_swaps_in_the_orders_own_ref_customers_chain(self):
		calls = self._create_snc([self._held(CHAIN, OTHER_REF)])
		# Searched only among the order's own Ref Customer's batches.
		self.assertEqual(calls.finder, [(GK_EXPORT, CHAIN, [f"B-{CHAIN}-{REF}"])])
		# TNCU0022's chain goes back to store; MHCU0012's comes in.
		self.assertEqual(calls.receive[0]["batch_no"], f"B-{CHAIN}-{OTHER_REF}")
		rows, _owner = calls.transfer
		self.assertEqual(rows[0]["batch_no"], "B-OWN-REF")
		self.assertEqual(rows[0]["owner_customer"], GK_EXPORT)

	def test_create_snc_on_a_hybrid_order_brings_the_chain_in_the_customers_lane(self):
		calls = self._create_snc(
			[self._held(CHAIN, OTHER_REF)], pmo=HYBRID_PMO, customer_gold=0
		)
		rows, header_owner = calls.transfer
		# The Hybrid order's header owner is Regular Stock; the swapped chain is GK Export's.
		self.assertIsNone(header_owner)
		self.assertEqual(rows[0]["owner_customer"], GK_EXPORT)

	def test_create_snc_refuses_when_the_orders_own_ref_customer_has_none(self):
		with self.assertRaises(frappe.ValidationError) as raised:
			self._create_snc([self._held(CHAIN, OTHER_REF)], found=False)
		message = str(raised.exception)
		self.assertIn(REF, message)
		self.assertIn(OTHER_REF, message)

	def test_the_transfer_stamps_each_rows_own_owner(self):
		appended = []
		se = MagicMock()
		with (
			patch("frappe.new_doc", return_value=se),
			patch.object(snc, "_append_item", side_effect=lambda _se, v: appended.append(v)),
			patch.object(snc, "_submit_consuming_stock_entry"),
		):
			snc.create_material_transfer_work_order(
				self.MWO,
				_Doc(company="KG", branch="B"),
				[
					{
						"item_code": CHAIN,
						"qty": 1.0,
						"custom_pure_qty": 0.918,
						"batch_no": "B-OWN-REF",
						"s_warehouse": "Store RM - KGJPL",
						"t_warehouse": "Waxing WO - KGJPL",
						"owner_customer": GK_EXPORT,
					},
					{
						"item_code": "M-G-22KT-91.75-Y",
						"qty": 1.0,
						"custom_pure_qty": 0.918,
						"batch_no": "B-REG",
						"s_warehouse": "Store RM - KGJPL",
						"t_warehouse": "Waxing WO - KGJPL",
					},
				],
				None,
			)
		self.assertEqual(
			[(v["inventory_type"], v["customer"]) for v in appended],
			[("Customer Goods", GK_EXPORT), ("Regular Stock", None)],
		)

	def test_another_ref_customers_chain_is_never_lent_to_a_third_order(self):
		"""An Outwork order holding TNCU0022's chain settles it by Ref Customer itself; a third
		order short of GK Export stock must not take it as plain customer stock."""
		lender = _Doc(**dict(vars(self.MWO), name="MWO-LENDER-1"))
		borrower = _Doc(**dict(vars(self.MWO), name="MWO-BORROWER-1"))

		def lenders(held_item, held_ref):
			held = [self._held(held_item, held_ref)]
			with ExitStack() as stack:
				_site(stack)
				stack.enter_context(
					patch(
						"frappe.db.get_value",
						side_effect=_keyed_get_value(
							{
								"Parent Manufacturing Order": lambda *a, **k: PMOS[
									OUTWORK_PMO
								],
								"Manufacturing Operation": lambda *a, **k: "WIP",
							}
						),
					)
				)
				stack.enter_context(
					patch.object(
						snc,
						"_owner_batch_names",
						return_value=[row["batch_no"] for row in held],
					)
				)
				stack.enter_context(
					patch.object(
						snc,
						"_active_sre_holders",
						return_value=[frappe._dict(mwo=lender.name)],
					)
				)
				stack.enter_context(
					patch(
						"frappe.get_all",
						side_effect=lambda doctype, **kw: [lender.name]
						if doctype == "Manufacturing Work Order"
						else _keyed_get_all(PMOS, BATCHES)(doctype, **kw),
					)
				)
				stack.enter_context(patch.object(snc, "_get_mwo", return_value=lender))
				stack.enter_context(
					patch.object(snc, "_get_receivable_gold_rows", return_value=held)
				)
				stack.enter_context(
					patch.object(snc, "_is_customer_gold", return_value=0)
				)
				return snc._owner_lenders(borrower, GK_EXPORT, held_item)

		self.assertEqual(lenders(CHAIN, OTHER_REF), [])
		# A plain borrowed customer finding (unlisted) is still lendable, as before.
		self.assertEqual(len(lenders(POST, OTHER_REF)), 1)
