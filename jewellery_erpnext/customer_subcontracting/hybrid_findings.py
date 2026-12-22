"""Customer-batch-only findings for Outwork and Hybrid sales orders.

KG GK builds its orders for GK Export, so every KG GK Sales Order -- and every PMO, MWO and
Customer Goods batch below it -- carries the same customer (GJCU0009). The end customer the
goods really belong to is the order's ``ref_customer``. A "Customer Goods Received" entry
records it on its header (``Stock Entry.ref_customer``) and every batch the entry mints carries
it as ``Batch.custom_ref_customer`` (stamped by ``batch_rename`` and, for batches ERPNext mints,
by ``customization/batch/doc_events/utils.update_inventory_dimentions``).

The rules (client spec "Finding Category & Subcategory Validation and Material Swap Logic"). A
finding is *listed* when its Finding Category -- narrowed to a Finding Sub-Category when the
settings row names one -- is in ``Subcontracting Settings.hybrid_finding_categories``.

* listed   -- Outwork: the customer's, swapped by Ref Customer at Create SNC; Hybrid: only its own
  Ref Customer's batch; Outright: company stock only.
* unlisted -- Outwork: any batch; Hybrid: company stock only; Outright: any batch.

* **Hybrid, listed**: only the order customer's Customer Goods received for the order's Ref
  Customer (``custom_ref_customer == PMO.ref_customer``; compared literally, blank matching
  blank). Never another Ref Customer's, an untagged or a Regular batch.
* **Outwork, listed**: the order's own Ref Customer's batch first; ``batch_rank`` then allows (1) a
  batch of the order's customer received WITHOUT a Ref Customer, unless
  ``refuse_untagged_customer_findings`` is ticked -- kept; (2) one received for ANOTHER Ref
  Customer -- Create SNC swaps it for the order's own Ref Customer's and refuses while none is in
  store (``needs_ref_swap``); (3) company stock when the manufacturer allows "regular goods
  instead of customer goods" -- swapped back by Create SNC.
* **Outright, listed**: the customer's finding is not for an Outright order; company stock only.
* **Unlisted**: a Hybrid order takes company stock only; Outwork and Outright take any batch, and
  a customer's finding on an order that does not own it is swapped back by Create SNC keyed on
  the batch's customer (GJCU0009).
* Another batch customer's goods are never issued (client test HY04).

``hybrid_requirement`` answers ``mode="customer"`` for a listed finding on Outwork / Hybrid and
``mode="company"`` for the company-only cases; ``batch_rank`` / ``batch_is_eligible`` apply
either. Every path reads ``hybrid_requirement``:

* ``se_utils.get_fifo_batches`` -- the FIFO fill of the Department / Reserve entries a Material
  Request builds and of a Material Transfer (WORK ORDER) made on the desk. The From-Reserve and
  Transfer-to-MOP copies inherit the Reserve entry's batch and never re-pick;
* ``main_slip_inject._expand_source_rows_for_fifo`` -- the Employee IR receive leg;
* ``get_batch_no`` -- the batch pickers on the Stock Entry form;
* ``validate_hybrid_finding_batches`` -- the Stock Entry ``validate`` hook, which rejects a batch
  typed by hand or carried over from a Material Request item. Auto-created entries (the copies
  of a Reserve entry) are not re-judged: they move what the Reserve entry already drew.

``snc._row_needs_settlement`` asks ``is_own_hybrid_finding`` so the customer's own findings held
by an Outwork / Hybrid operation are not settled as borrowed gold.

**Fail-open contract.** An empty settings table, an Outright (or other) order, a Stock Entry
Type outside ``HYBRID_FINDING_SE_TYPES`` or a site that has not migrated leaves every path
exactly as it was -- both rules start only once a row is configured.
Nothing here takes a lock.
"""

import frappe
from erpnext.controllers.queries import get_batch_no as erpnext_get_batch_no
from frappe import _
from frappe.utils import cint

from jewellery_erpnext.customer_subcontracting.cg_format import fmt3
from jewellery_erpnext.customer_subcontracting.doctype.subcontracting_settings.subcontracting_settings import (
	get_customer_gold_settings,
	has_settings_capability,
)
from jewellery_erpnext.jewellery_erpnext.customization.utils.row_ownership import (
	CUSTOMER_INVENTORY_TYPES,
)
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.finding_loss_gate import (
	FINDING_CATEGORY_ATTRIBUTE,
	FINDING_PREFIX,
)
from jewellery_erpnext.permissions import require_doctype_perm

HYBRID_SALES_TYPE = "Hybrid"
OUTWORK_SALES_TYPE = "Outwork"
OUTRIGHT_SALES_TYPE = "Outright"
#: The Sales Types the customer-batch-only finding rule applies to. Outright orders run on
#: company stock and are never narrowed. ``HYBRID_SALES_TYPE`` alone stays for SNC's
#: Hybrid-only settlement rule (``snc._is_customer_gold``).
CUSTOMER_FINDING_SALES_TYPES = (OUTWORK_SALES_TYPE, HYBRID_SALES_TYPE)

#: Why ``hybrid_requirement`` holds a row to company stock (``COMPANY_MODE``).
UNLISTED_ON_HYBRID = "unlisted_on_hybrid"
LISTED_ON_OUTRIGHT = "listed_on_outright"

#: ``hybrid_requirement`` modes: a listed finding draws the order's own customer batch; an unlisted
#: finding of a Hybrid order draws only company stock.
CUSTOMER_MODE = "customer"
COMPANY_MODE = "company"

#: ``batch_rank`` answers, best first.
OWN_BATCH_RANK = 0
UNTAGGED_BATCH_RANK = 1
OTHER_REF_BATCH_RANK = 2
COMPANY_BATCH_RANK = 3
CUSTOMER_GOODS = "Customer Goods"
FINDING_SUB_CATEGORY_ATTRIBUTE = "Finding Sub-Category"
RULES_FIELD = "hybrid_finding_categories"
#: A "refuse" flag, not an "allow" one: a Check that a site has never saved reads 0 (Frappe's
#: ``_fix_numeric_types``), so the fallback must be what 0 means -- on right after migrate.
REFUSE_UNTAGGED_FIELD = "refuse_untagged_customer_findings"
MANUFACTURER_ALLOWANCE_FIELD = "custom_allow_regular_goods_instead_of_customer_goods"
BATCH_REF_CUSTOMER_FIELD = "custom_ref_customer"
STOCK_ENTRY_REF_CUSTOMER_FIELD = "ref_customer"

#: The PMO issue chain -- the Stock Entry Types on which a batch is CHOSEN for an order's raw
#: material. "Material Transfer From Reserve" is a background copy of the Reserve entry and
#: never re-picks, so it is left out.
HYBRID_FINDING_SE_TYPES = (
	"Material Transfer (DEPARTMENT)",
	"Material transfer to Reserve",
	"Material Transfer (WORK ORDER)",
)

#: ``snc.create_material_transfer_work_order`` tags its own settlement transfers this way.
SNC_REQUEST_PREFIX = "SNC-"

#: Filter keys the Stock Entry form adds for ``get_batch_no``; never passed on to ERPNext.
PICKER_CONTEXT_KEYS = (
	"stock_entry_type",
	"parent_manufacturing_order",
	"manufacturing_order",
	"manufacturing_work_order",
)

_CACHE_FLAG = "hybrid_finding_cache"


def _get(obj, key):
	"""Read ``key`` off a Document, a dict or a plain namespace alike."""
	if obj is None:
		return None
	if isinstance(obj, dict) or hasattr(obj, "get"):
		return obj.get(key)
	return getattr(obj, key, None)


def _cache(doc):
	"""Per-document memo, held on ``doc.flags`` for the duration of the save."""
	flags = getattr(doc, "flags", None)
	if flags is None:
		return {}
	if isinstance(flags, dict):
		cache = flags.get(_CACHE_FLAG)
		if cache is None:
			cache = flags[_CACHE_FLAG] = {}
		return cache
	cache = getattr(flags, _CACHE_FLAG, None)
	if cache is None:
		cache = {}
		setattr(flags, _CACHE_FLAG, cache)
	return cache


def get_hybrid_finding_rules():
	"""``{finding_category: None | {sub_category, ...}}`` from Subcontracting Settings.

	``None`` means every sub-category of the category. A category listed both bare and with a
	sub-category resolves to ``None``: the bare row already covers the narrower one. Empty when
	the table is empty or the site has not migrated -- the fail-open case.
	"""
	if not has_settings_capability(RULES_FIELD):
		return {}

	rules = {}
	for row in get_customer_gold_settings().get(RULES_FIELD) or []:
		category = row.get("finding_category")
		if not category:
			continue
		sub_category = row.get("finding_sub_category")
		if not sub_category:
			rules[category] = None
		elif category not in rules:
			rules[category] = {sub_category}
		elif rules[category] is not None:
			rules[category].add(sub_category)
	return rules


def untagged_fallback_allowed():
	"""Whether a batch received without a Ref Customer may stand in for the order's own.

	On until ``refuse_untagged_customer_findings`` is ticked -- including on a site that has not
	migrated the field yet, and on one that has but never saved the settings since.
	"""
	if not has_settings_capability(REFUSE_UNTAGGED_FIELD):
		return True
	return not cint(get_customer_gold_settings().get(REFUSE_UNTAGGED_FIELD))


def _manufacturer_allows_substitution(manufacturer):
	"""The Manufacturer's "allow regular goods instead of customer goods" flag."""
	if not manufacturer:
		return False
	return bool(
		cint(
			frappe.db.get_value(
				"Manufacturer", manufacturer, MANUFACTURER_ALLOWANCE_FIELD
			)
		)
	)


def matches_rule(rules, category, sub_category):
	if not rules or not category or category not in rules:
		return False
	sub_categories = rules[category]
	return sub_categories is None or sub_category in sub_categories


def get_finding_attribute_map(item_codes):
	"""Bulk ``{item_code: (finding_category, finding_sub_category)}`` for finding items.

	One ``Item Variant Attribute`` query for both attributes, following
	``finding_loss_gate.get_finding_category_map``: non-finding codes are dropped up front.
	"""
	codes = sorted({c for c in (item_codes or []) if c and c[0] == FINDING_PREFIX})
	if not codes:
		return {}

	attributes = {}
	for row in frappe.get_all(
		"Item Variant Attribute",
		filters={
			"parent": ["in", codes],
			"attribute": [
				"in",
				[FINDING_CATEGORY_ATTRIBUTE, FINDING_SUB_CATEGORY_ATTRIBUTE],
			],
		},
		fields=["parent", "attribute", "attribute_value"],
		order_by=None,
	):
		category, sub_category = attributes.get(row.parent, (None, None))
		if row.attribute == FINDING_CATEGORY_ATTRIBUTE:
			category = row.attribute_value
		else:
			sub_category = row.attribute_value
		attributes[row.parent] = (category, sub_category)
	return attributes


def batch_has_ref_customer_field():
	"""Whether ``tabBatch`` carries the Ref Customer column yet (``add_ref_customer_fields`` ran).

	Asked of the column cache, not the meta: ``batch_rename`` runs under tests that stub
	``frappe.db.sql``, where a cold meta load would cache a broken Batch meta. A cold column
	cache under such a stub reads no columns and raises ``TableMissingError`` -- "not yet".
	"""
	try:
		return frappe.db.has_column("Batch", BATCH_REF_CUSTOMER_FIELD)
	except frappe.db.TableMissingError:
		return False


def get_batch_ownership_map(batch_nos):
	"""``{batch_no: _dict(custom_inventory_type, custom_customer, custom_ref_customer)}``."""
	names = sorted({b for b in (batch_nos or []) if b})
	if not names:
		return {}

	fields = ["name", "custom_inventory_type", "custom_customer"]
	if batch_has_ref_customer_field():
		fields.append(BATCH_REF_CUSTOMER_FIELD)
	return {
		row.name: row
		for row in frappe.get_all(
			"Batch", filters={"name": ["in", names]}, fields=fields, order_by=None
		)
	}


def get_batch_ref_customer_map(batch_nos):
	"""``{batch_no: custom_ref_customer}`` read through ``frappe.db.sql``.

	For ``batch_rename``, whose callers run inside the Stock Entry submit. Empty when the column
	has not been provisioned yet.
	"""
	names = sorted({b for b in (batch_nos or []) if b})
	if not names or not batch_has_ref_customer_field():
		return {}

	rows = frappe.db.sql(
		"SELECT name, custom_ref_customer FROM `tabBatch` WHERE name IN %(names)s",
		{"names": names},
	)
	return {row[0]: row[1] for row in rows or ()}


def _rules(doc):
	cache = _cache(doc)
	if "rules" not in cache:
		cache["rules"] = get_hybrid_finding_rules()
	return cache["rules"]


def _untagged_allowed(doc):
	cache = _cache(doc)
	if "untagged" not in cache:
		cache["untagged"] = untagged_fallback_allowed()
	return cache["untagged"]


def _company_allowed(doc, pmos):
	"""Outwork orders whose manufacturers all allow company stock in the customer's place."""
	if any(pmo.sales_type != OUTWORK_SALES_TYPE for pmo in pmos):
		return False
	allows = _cache(doc).setdefault("manufacturer_allows", {})
	for pmo in pmos:
		manufacturer = pmo.get("manufacturer")
		if manufacturer not in allows:
			allows[manufacturer] = _manufacturer_allows_substitution(manufacturer)
		if not allows[manufacturer]:
			return False
	return True


def _attributes(doc, item_code):
	cache = _cache(doc).setdefault("attributes", {})
	if item_code not in cache:
		cache[item_code] = get_finding_attribute_map([item_code]).get(
			item_code, (None, None)
		)
	return cache[item_code]


def _row_pmo_names(doc, row):
	"""The row's PMOs: its own (Small Text, may be comma-joined), else the header's, else the MWO's.

	The MWO fallback covers a Material Transfer (WORK ORDER) made on the desk, whose header PMO is
	filled by ``set_manufacturing_refs`` only after FIFO has run.
	"""
	value = _get(row, "custom_parent_manufacturing_order") or _get(
		doc, "manufacturing_order"
	)
	if not value:
		mwo = _get(row, "custom_manufacturing_work_order") or _get(
			doc, "manufacturing_work_order"
		)
		if mwo:
			mwo_pmo = _cache(doc).setdefault("mwo_pmo", {})
			if mwo not in mwo_pmo:
				mwo_pmo[mwo] = frappe.db.get_value(
					"Manufacturing Work Order", mwo, "manufacturing_order"
				)
			value = mwo_pmo[mwo]
	return [name.strip() for name in (value or "").split(",") if name.strip()]


def _pmo_rows(doc, pmo_names):
	cache = _cache(doc).setdefault("pmo", {})
	missing = [name for name in pmo_names if name not in cache]
	if missing:
		for row in frappe.get_all(
			"Parent Manufacturing Order",
			filters={"name": ["in", missing]},
			fields=["name", "sales_type", "customer", "ref_customer", "manufacturer"],
			order_by=None,
		):
			cache[row.name] = row
		for name in missing:
			cache.setdefault(name, None)
	return [cache[name] for name in pmo_names if cache.get(name)]


def hybrid_requirement(doc, row):
	"""What an Outwork / Hybrid order requires of ``row``'s batch; ``None`` when nothing applies.

	A finding listed in the settings table: ``_dict(mode="customer", pmo, customer, ref_customer,
	problem, item_code, finding_category, finding_sub_category, allow_untagged, allow_company)``.
	``ref_customer`` is the order's and may be blank (see ``batch_rank``). ``problem`` is
	``"conflict"`` when the row serves orders of different Ref Customers or customers; no batch is
	then eligible and the validator says so. ``allow_untagged`` / ``allow_company`` are the two
	fallbacks (module docstring).

	``mode="company"`` (same shape, no customer, plus ``reason``) holds the row to company stock:
	an unlisted finding on a Hybrid order, or a listed one on an Outright order. Otherwise
	``None``.

	Gates run cheapest first, so a non-finding row, an out-of-scope Stock Entry Type or an empty
	settings table costs no query.
	"""
	if _get(doc, "stock_entry_type") not in HYBRID_FINDING_SE_TYPES:
		return None

	item_code = _get(row, "item_code")
	if not item_code or item_code[0] != FINDING_PREFIX:
		return None

	rules = _rules(doc)
	if not rules:
		return None

	all_pmos = _pmo_rows(doc, _row_pmo_names(doc, row))
	pmos = [pmo for pmo in all_pmos if pmo.sales_type in CUSTOMER_FINDING_SALES_TYPES]
	outright_pmos = [pmo for pmo in all_pmos if pmo.sales_type == OUTRIGHT_SALES_TYPE]
	if not pmos and not outright_pmos:
		return None

	category, sub_category = _attributes(doc, item_code)

	def company_only(for_pmos, reason):
		return frappe._dict(
			mode=COMPANY_MODE,
			reason=reason,
			pmo=", ".join(pmo.name for pmo in for_pmos),
			customer=None,
			ref_customer=None,
			problem=None,
			item_code=item_code,
			finding_category=category,
			finding_sub_category=sub_category,
		)

	if not matches_rule(rules, category, sub_category):
		hybrid_pmos = [pmo for pmo in pmos if pmo.sales_type == HYBRID_SALES_TYPE]
		if not hybrid_pmos:
			return None
		return company_only(hybrid_pmos, UNLISTED_ON_HYBRID)

	# A listed finding is the customer's: never an Outright order's (client spec point 1).
	if outright_pmos and not pmos:
		return company_only(outright_pmos, LISTED_ON_OUTRIGHT)

	ref_customers = {pmo.ref_customer or None for pmo in pmos}
	customers = {pmo.customer or None for pmo in pmos}
	problem = None
	# A row serving an Outright order and an Outwork / Hybrid one at once, or orders of
	# different (Ref) Customers, needs batches no single draw can satisfy.
	if outright_pmos or len(ref_customers) > 1 or len(customers) > 1:
		problem = "conflict"
		pmos = all_pmos

	# Only an Outwork order takes a stand-in for its own Ref Customer's batch; a Hybrid order
	# takes that batch alone -- never another Ref Customer's, an untagged or a company one
	# (client spec point 2).
	outwork_only = not problem and all(
		pmo.sales_type == OUTWORK_SALES_TYPE for pmo in pmos
	)
	return frappe._dict(
		mode=CUSTOMER_MODE,
		pmo=", ".join(pmo.name for pmo in pmos),
		customer=pmos[0].customer if len(customers) == 1 else None,
		ref_customer=None if problem else (pmos[0].ref_customer or None),
		problem=problem,
		item_code=item_code,
		finding_category=category,
		finding_sub_category=sub_category,
		allow_untagged=outwork_only and _untagged_allowed(doc),
		allow_other_ref=outwork_only,
		allow_company=outwork_only and _company_allowed(doc, pmos),
	)


def batch_rank(batch_info, requirement):
	"""How well the batch meets ``requirement``: ``OWN_BATCH_RANK`` best, ``None`` not at all.

	Customer mode:

	* ``OWN_BATCH_RANK`` -- the order customer's Customer Goods, received for its Ref Customer. The
	  Ref Customer is compared literally, blank matching blank: an order with no Ref Customer
	  takes batches received without one;
	* ``UNTAGGED_BATCH_RANK`` -- the same customer's Customer Goods received without a Ref
	  Customer, for an order that has one, while ``allow_untagged``;
	* ``OTHER_REF_BATCH_RANK`` -- the same customer's Customer Goods received for another Ref
	  Customer, while ``allow_other_ref`` (issuing only; Create SNC swaps it by Ref Customer);
	* ``COMPANY_BATCH_RANK`` -- a batch that is no customer's, while ``allow_company``.

	Company mode: ``OWN_BATCH_RANK`` for any batch that is no customer's (Customer Goods or
	Customer Stock), ``None`` for a customer's.
	"""
	if not requirement:
		return None
	info = batch_info or {}
	inventory_type = info.get("custom_inventory_type")
	is_customers = inventory_type in CUSTOMER_INVENTORY_TYPES
	if requirement.get("mode") == COMPANY_MODE:
		return None if is_customers else OWN_BATCH_RANK

	if requirement.problem or not requirement.customer:
		return None
	if (
		inventory_type == CUSTOMER_GOODS
		and info.get("custom_customer") == requirement.customer
	):
		batch_ref = info.get(BATCH_REF_CUSTOMER_FIELD) or None
		if batch_ref == (requirement.ref_customer or None):
			return OWN_BATCH_RANK
		if batch_ref is None and requirement.get("allow_untagged"):
			return UNTAGGED_BATCH_RANK
		if batch_ref is not None and requirement.get("allow_other_ref"):
			return OTHER_REF_BATCH_RANK
		return None
	if not is_customers and requirement.get("allow_company"):
		return COMPANY_BATCH_RANK
	return None


def batch_is_eligible(batch_info, requirement):
	"""True when ``batch_rank`` accepts the batch at all."""
	return batch_rank(batch_info, requirement) is not None


def rank_sort_key(batch_info, requirement):
	"""Sort key putting eligible batches best-rank first; ineligible ones last."""
	rank = batch_rank(batch_info, requirement)
	return COMPANY_BATCH_RANK + 1 if rank is None else rank


def foreign_finding_message():
	"""The client's wording (test case HY04) for another customer's finding on such an order."""
	return _("Customer finding does not belong to the selected Work Order customer.")


def is_foreign_customer_batch(batch_info, requirement):
	"""True when the batch is Customer Goods of another batch customer than the order's (HY04)."""
	info = batch_info or {}
	return bool(
		requirement
		and requirement.get("mode") != COMPANY_MODE
		and info.get("custom_inventory_type") == CUSTOMER_GOODS
		and info.get("custom_customer") != requirement.customer
	)


def _finding_label(requirement):
	if not requirement.finding_category:
		return requirement.item_code
	if requirement.finding_sub_category:
		return f"{requirement.finding_category} / {requirement.finding_sub_category}"
	return requirement.finding_category


def shortfall_hint(requirement):
	"""One line appended to a FIFO "missing" message for an Outwork / Hybrid row."""
	if requirement.get("mode") == COMPANY_MODE:
		if requirement.get("reason") == LISTED_ON_OUTRIGHT:
			return _(
				"Outright order {0}: {1} is set in Subcontracting Settings > Customer Batch Only "
				"Finding Categories as a customer finding, so only company (Regular Stock) "
				"batches can be used."
			).format(frappe.bold(requirement.pmo), frappe.bold(_finding_label(requirement)))
		return _(
			"Hybrid order {0}: {1} is not listed in Subcontracting Settings > Customer Batch Only "
			"Finding Categories, so only company (Regular Stock) batches can be used."
		).format(frappe.bold(requirement.pmo), frappe.bold(_finding_label(requirement)))
	if requirement.problem == "conflict":
		return _(
			"This row serves orders {0} that need different batches (another Ref Customer or "
			"Sales Type); split it per order."
		).format(frappe.bold(requirement.pmo))
	if not requirement.ref_customer:
		return _(
			"Order {0} has no Ref Customer: only Customer Goods batches of {1} received without "
			"a Ref Customer can be used for {2} findings."
		).format(
			frappe.bold(requirement.pmo),
			frappe.bold(requirement.customer),
			frappe.bold(_finding_label(requirement)),
		)
	hint = _(
		"Order {0}: {2} findings come from Customer Goods batches received for Ref Customer {1}."
	).format(
		frappe.bold(requirement.pmo),
		frappe.bold(requirement.ref_customer),
		frappe.bold(_finding_label(requirement)),
	)
	return hint + _fallback_note(requirement)


def _fallback_note(requirement):
	"""Which fallbacks were tried, so a shortage message says what else could have served."""
	notes = []
	if requirement.get("allow_untagged"):
		notes.append(
			_("batches of {0} received without a Ref Customer").format(
				frappe.bold(requirement.customer)
			)
		)
	if requirement.get("allow_other_ref"):
		notes.append(
			_("another Ref Customer's batch of {0} (swapped back by Create SNC)").format(
				frappe.bold(requirement.customer)
			)
		)
	if requirement.get("allow_company"):
		notes.append(_("company stock (the manufacturer allows it)"))
	if not notes:
		return ""
	return " " + _("After those: {0}.").format(_(", then ").join(notes))


def throw_no_customer_batch(requirement, item_code, warehouse, need, available=0):
	company = requirement.get("mode") == COMPANY_MODE
	held_by = _("the company's batches") if company else _("the order's customer batches")
	frappe.throw(
		_("Not enough {0} in {1}: need {2}, {3} hold {4}.").format(
			frappe.bold(item_code),
			frappe.bold(warehouse),
			fmt3(need),
			held_by,
			fmt3(available),
		)
		+ "<br>"
		+ shortfall_hint(requirement),
		title=_("Company Batch Required") if company else _("Customer Batch Required"),
	)


def _describe_batch(info):
	info = info or {}
	inventory_type = info.get("custom_inventory_type") or _("Regular Stock")
	if inventory_type != CUSTOMER_GOODS:
		return _("a {0} batch").format(inventory_type)
	ref_customer = info.get(BATCH_REF_CUSTOMER_FIELD)
	if not ref_customer:
		return _("a Customer Goods batch of {0} with no Ref Customer").format(
			info.get("custom_customer") or "-"
		)
	return _("a Customer Goods batch of {0} for Ref Customer {1}").format(
		info.get("custom_customer") or "-", ref_customer
	)


def _row_batches(row):
	"""The batches a source row draws: ``batch_no``, else the entries of its bundle."""
	if _get(row, "batch_no"):
		return [row.batch_no]
	bundle = _get(row, "serial_and_batch_bundle")
	if not bundle:
		return []
	return [
		batch
		for batch in frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": bundle},
			pluck="batch_no",
			order_by=None,
		)
		if batch
	]


def validate_hybrid_finding_batches(doc, method=None):
	"""Stock Entry ``validate``: an Outwork / Hybrid order's listed finding draws its own batch,
	and a Hybrid order's unlisted finding draws no customer's batch.

	Runs after ``before_validate``, where ``update_batches`` has already FIFO-filled empty
	batches. Catches what FIFO never sees: a batch typed or picked by hand, or one carried over
	from a Material Request item. SNC's own settlement transfers are left to SNC.

	Auto-created entries are not judged. The Material Transfer (WORK ORDER) a Material Request
	makes to its MOP is a copy of the Reserve entry and moves the batch that entry already drew
	-- and was checked on -- so a reserve made before a settings change still reaches its MOP.
	Read-only.
	"""
	if _get(doc, "stock_entry_type") not in HYBRID_FINDING_SE_TYPES:
		return
	if (_get(doc, "custom_request_id") or "").startswith(SNC_REQUEST_PREFIX):
		return
	if cint(_get(doc, "auto_created")):
		return
	if not _rules(doc):
		return

	checks = []
	for row in doc.get("items") or []:
		if not _get(row, "s_warehouse"):
			continue
		requirement = hybrid_requirement(doc, row)
		if requirement:
			checks.append((row, requirement, _row_batches(row)))
	if not checks:
		return

	batch_info = get_batch_ownership_map(
		[batch for _row, _requirement, batches in checks for batch in batches]
	)

	errors = []
	foreign = False
	modes = set()
	unlisted = False
	for row, requirement, batches in checks:
		label = _("Row #{0}: {1}").format(row.idx, frappe.bold(row.item_code))
		if requirement.problem:
			errors.append(f"{label} -- {shortfall_hint(requirement)}")
			modes.add(requirement.mode)
			continue
		if not batches:
			# Company mode refuses only a customer's batch; a missing one is not its business.
			if requirement.mode == COMPANY_MODE:
				continue
			if frappe.get_cached_value("Item", row.item_code, "has_batch_no"):
				errors.append(
					_("{0} has no batch. {1}").format(
						label, shortfall_hint(requirement)
					)
				)
				modes.add(requirement.mode)
			continue
		for batch in batches:
			info = batch_info.get(batch)
			if not batch_is_eligible(info, requirement):
				foreign = foreign or is_foreign_customer_batch(info, requirement)
				modes.add(requirement.mode)
				unlisted = unlisted or requirement.get("reason") == UNLISTED_ON_HYBRID
				errors.append(
					_("{0} draws batch {1}, which is {2}. {3}").format(
						label,
						frappe.bold(batch),
						_describe_batch(info),
						shortfall_hint(requirement),
					)
				)

	if errors:
		if foreign:
			errors.insert(0, foreign_finding_message())
		advice = []
		if CUSTOMER_MODE in modes:
			advice.append(
				_(
					"Receive the customer's findings with a <b>Customer Goods Received</b> "
					"entry that names the Ref Customer, then pick that batch."
				)
			)
		if COMPANY_MODE in modes:
			advice.append(
				_(
					"Pick a company (Regular Stock) batch, or list the finding in Subcontracting "
					"Settings if the customer supplies it."
				)
				if unlisted
				else _("Pick a company (Regular Stock) batch.")
			)
		frappe.throw(
			"<br>".join(errors) + "<br><br>" + "<br>".join(advice),
			title=_("Customer Batch Required")
			if CUSTOMER_MODE in modes
			else _("Company Batch Required"),
		)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_batch_no(doctype, txt, searchfield, start, page_len, filters):
	"""ERPNext's batch query, narrowed by ``hybrid_requirement`` (customer or company batches).

	The Stock Entry form adds ``PICKER_CONTEXT_KEYS`` to the filters; anything else (another
	doctype, an Outright order, an Outwork order's unlisted finding) gets ERPNext's result
	unchanged.
	"""
	require_doctype_perm("Stock Entry", "read")
	filters = frappe._dict(filters or {})
	context = {key: filters.pop(key, None) for key in PICKER_CONTEXT_KEYS}
	batches = erpnext_get_batch_no(doctype, txt, searchfield, start, page_len, filters)

	requirement = hybrid_requirement(
		frappe._dict(
			stock_entry_type=context["stock_entry_type"],
			manufacturing_order=context["manufacturing_order"],
			manufacturing_work_order=context["manufacturing_work_order"],
			flags=frappe._dict(),
		),
		frappe._dict(
			item_code=filters.get("item_code"),
			custom_parent_manufacturing_order=context["parent_manufacturing_order"],
		),
	)
	if not requirement:
		return batches

	batch_info = get_batch_ownership_map([batch[0] for batch in batches])
	eligible = [
		batch
		for batch in batches
		if batch_is_eligible(batch_info.get(batch[0]), requirement)
	]
	# Best rank first; ERPNext's own order is kept within a rank (sorted is stable).
	return sorted(
		eligible, key=lambda batch: rank_sort_key(batch_info.get(batch[0]), requirement)
	)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_finding_sub_categories(doctype, txt, searchfield, start, page_len, filters):
	"""Link query for ``Hybrid Finding Category.finding_sub_category``.

	The sibling of ``department_operation.get_finding_categories``: sourced from the Item
	Attribute, which holds the strings finding items actually carry.
	"""
	require_doctype_perm("Item Attribute", "select")
	IAV = frappe.qb.DocType("Item Attribute Value")
	return (
		frappe.qb.from_(IAV)
		.select(IAV.attribute_value)
		.distinct()
		.where(
			(IAV.parent == FINDING_SUB_CATEGORY_ATTRIBUTE)
			& (IAV.attribute_value.like(f"%{txt}%"))
		)
		.orderby(IAV.attribute_value)
		.limit(page_len)
		.offset(start)
	).run()


def validate_hybrid_finding_categories(settings):
	"""Subcontracting Settings: keep the Outwork / Hybrid finding table resolvable.

	Same two failure modes ``department_operation.validate_finding_loss_booking`` guards: a
	duplicate row, and a value no finding item can ever carry (anything outside the Finding
	Category / Finding Sub-Category Item Attributes), which would make the row a silent no-op.
	"""
	rows = settings.get(RULES_FIELD) or []
	if not rows:
		return

	seen = {}
	for row in rows:
		key = (row.finding_category, row.finding_sub_category or None)
		if key in seen:
			frappe.throw(
				_("Row #{0}: {1} is already listed in row #{2} of {3}.").format(
					row.idx,
					frappe.bold(" / ".join(filter(None, key))),
					seen[key],
					_("Customer Batch Only Finding Categories"),
				)
			)
		seen[key] = row.idx

	for attribute, fieldname in (
		(FINDING_CATEGORY_ATTRIBUTE, "finding_category"),
		(FINDING_SUB_CATEGORY_ATTRIBUTE, "finding_sub_category"),
	):
		values = {row.get(fieldname): row.idx for row in rows if row.get(fieldname)}
		if not values:
			continue
		valid = set(
			frappe.get_all(
				"Item Attribute Value",
				filters={"parent": attribute, "attribute_value": ["in", list(values)]},
				pluck="attribute_value",
			)
		)
		unknown = [(value, idx) for value, idx in values.items() if value not in valid]
		if unknown:
			frappe.throw(
				_(
					"Row #{0}: <b>{1}</b> is not a value of the <b>{2}</b> Item Attribute, so no "
					"finding item can ever match it."
				).format(unknown[0][1], unknown[0][0], attribute)
			)


def hybrid_settlement_context(pmo_name, item_codes):
	"""What ``is_own_hybrid_finding`` needs for one MWO, or ``None`` when no row can qualify.

	No query at all unless a finding is among ``item_codes``.
	"""
	codes = [code for code in item_codes or () if code and code[0] == FINDING_PREFIX]
	if not pmo_name or not codes:
		return None
	rules = get_hybrid_finding_rules()
	if not rules:
		return None

	pmo = frappe.db.get_value(
		"Parent Manufacturing Order",
		pmo_name,
		["name", "sales_type", "customer", "ref_customer"],
		as_dict=True,
	)
	# A blank Ref Customer is still an answer: such an order owns the batches received without one.
	if not pmo or pmo.sales_type not in CUSTOMER_FINDING_SALES_TYPES:
		return None

	listed = {
		item_code
		for item_code, (category, sub_category) in get_finding_attribute_map(
			codes
		).items()
		if matches_rule(rules, category, sub_category)
	}
	if not listed:
		return None

	# Not ``items``: on a _dict that name is the dict method, so ``context.items`` never
	# reaches the key.
	# ``allow_untagged`` as issuing has it, so a finding issued from an untagged batch is not
	# swapped straight back out. Never ``allow_company`` or ``allow_other_ref``: those are
	# settled, not kept (``needs_ref_swap``).
	return frappe._dict(
		pmo=pmo.name,
		customer=pmo.customer,
		ref_customer=pmo.ref_customer or None,
		item_codes=listed,
		# Only an Outwork order keeps an untagged finding; a Hybrid order swaps it for its own
		# Ref Customer's (client spec point 2).
		allow_untagged=pmo.sales_type == OUTWORK_SALES_TYPE and untagged_fallback_allowed(),
	)


def _held_batch_info(row):
	"""A ``snc._get_receivable_gold_rows`` row's batch ownership, shaped like a Batch row."""
	return {
		"custom_inventory_type": _get(row, "inventory_type"),
		"custom_customer": _get(row, "batch_customer"),
		BATCH_REF_CUSTOMER_FIELD: _get(row, "batch_ref_customer"),
	}


def is_own_hybrid_finding(context, row):
	"""True when an operation's held row is the Outwork / Hybrid order's own customer finding:
	its own Ref Customer's batch, or an untagged one while that fallback is on.

	``row`` is a ``snc._get_receivable_gold_rows`` row: ownership read off the batch master.
	"""
	if not context or _get(row, "item_code") not in context.item_codes:
		return False
	return batch_rank(_held_batch_info(row), context) in (
		OWN_BATCH_RANK,
		UNTAGGED_BATCH_RANK,
	)


def needs_ref_swap(context, row):
	"""True when Create SNC must swap a held listed finding by Ref Customer.

	The row is the order customer's Customer Goods, but not received for the order's Ref
	Customer: that finding goes back to store and the order's own Ref Customer's replaces it. An
	untagged batch is kept where the context allows it (``allow_untagged``, Outwork only).
	"""
	if not context or _get(row, "item_code") not in context.item_codes:
		return False
	if _get(row, "inventory_type") != CUSTOMER_GOODS:
		return False
	if _get(row, "batch_customer") != context.customer:
		return False
	batch_ref = _get(row, "batch_ref_customer") or None
	if batch_ref == (context.ref_customer or None):
		return False
	return not (batch_ref is None and context.get("allow_untagged"))


def ref_owner_batch_names(customer, item_code, ref_customer):
	"""``customer``'s enabled Customer Goods batches of ``item_code`` received for
	``ref_customer``, oldest first. A blank ``ref_customer`` means the batches received without
	one.

	What Create SNC may swap in for a ``needs_ref_swap`` row.
	"""
	if not customer or not item_code or not batch_has_ref_customer_field():
		return []
	filters = {
		"item": item_code,
		"custom_customer": customer,
		"custom_inventory_type": CUSTOMER_GOODS,
		"disabled": 0,
		BATCH_REF_CUSTOMER_FIELD: ref_customer if ref_customer else ["is", "not set"],
	}
	return frappe.get_all("Batch", filters=filters, pluck="name", order_by="creation asc")
