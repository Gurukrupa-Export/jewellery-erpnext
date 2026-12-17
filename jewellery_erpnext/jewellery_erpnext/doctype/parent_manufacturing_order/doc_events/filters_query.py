import json

import frappe
from frappe import _
from frappe.utils import cint, cstr

from jewellery_erpnext.permissions import require_doctype_perm

# from frappe.query_builder import Case
# from frappe.query_builder.functions import Locate

# @frappe.whitelist()
# def get_diamond_grade(doctype, txt, searchfield, start, page_len, filters):
# 	data1 = frappe.db.get_all(
# 		"Customer Diamond Grade",
# 		{"parent": filters.get("customer")},
# 		["diamond_grade_1", "diamond_grade_2", "diamond_grade_3", "diamond_grade_4"],
# 	)

# 	lst = [tuple([row[i]]) for row in data1 for i in row if row.get(i)]

# 	return tuple(lst)


GRADE_FIELDS = [
	"diamond_grade_1",
	"diamond_grade_2",
	"diamond_grade_3",
	"diamond_grade_4",
]

# Sales Type -> the is_customer_diamond it implies. Outright is a company-owned sale, Outwork a
# customer-supplied one, so each admits only one kind of grade. Hybrid, Branch Sales,
# Certification and Repairing are deliberately absent: they admit either kind.
SALES_TYPE_CUSTOMER_DIAMOND = {"Outright": 0, "Outwork": 1}


def is_customer_diamond_flag(value):
	"""Read the Sales Order Item's Yes/No text as the PMO's is_customer_diamond checkbox.

	The two sides used to disagree on case -- Manufacturing Plan lowercased the string while
	the PMO compared it to "Yes" -- so a row saved as "yes" resolved its grade one way at plan
	time and the other way on the PMO. One reading of the value keeps them in step.
	"""
	return 1 if cstr(value).strip().lower() == "yes" else 0


def _grade_flags(grades):
	"""is_customer_diamond_quality for every grade name, in one query."""
	names = [g for g in grades if g]
	if not names:
		return {}

	return {
		d.name: cint(d.is_customer_diamond_quality)
		for d in frappe.get_all(
			"Attribute Value",
			filters={"name": ["in", names]},
			fields=["name", "is_customer_diamond_quality"],
		)
	}


def pick_diamond_grade(grades, is_customer_diamond, flags=None):
	"""Choose one grade out of an ordered diamond_grade_1..4 sequence.

	Customer diamond: only an Attribute Value flagged is_customer_diamond_quality will do, so an
	unflagged grade is never a substitute. Returning None here is what makes the PMO throw
	instead of silently stamping the wrong grade onto the tracking BOM and the item variant.

	Not customer diamond: either kind is acceptable. Plain grades are preferred so a correctly
	configured customer keeps resolving to the grade it always has; the flagged one is only
	taken when nothing else is configured for the quality.

	``flags`` maps grade name -> truthy is_customer_diamond_quality. Callers that already hold
	those values pass them in; leaving it None looks them up.
	"""
	grades = [g for g in grades if g]
	if not grades:
		return None

	if flags is None:
		flags = _grade_flags(grades)

	if cint(is_customer_diamond):
		for grade in grades:
			if flags.get(grade):
				return grade
		return None

	for grade in grades:
		if not flags.get(grade):
			return grade

	return grades[0]


def custom_override_grades(all_grades, sales_type, is_customer_diamond, flags=None):
	"""The grades the manual override (use_custom_diamond_grade) may offer.

	Sales Type and the checkbox have to agree, because Sales Type is what sets
	custom_customer_diamond on the quotation in the first place (public/js/doctype_js/quotation.js)
	and that is what becomes is_customer_diamond here. A PMO where the two disagree has been
	edited into a state neither answer fits, so the list is empty on purpose: that sends the user
	back to fix one of them rather than letting them pick a grade the sale does not support.

	``flags`` is the same optional grade -> is_customer_diamond_quality map pick_diamond_grade
	takes, for callers that already hold those values.
	"""
	expected = SALES_TYPE_CUSTOMER_DIAMOND.get(sales_type)
	if expected is None:
		# No Outright/Outwork rule to apply -- including a PMO whose read-only sales_type never
		# fetched, which is every PMO created before the field existed.
		return all_grades

	if expected != cint(is_customer_diamond):
		return []

	if flags is None:
		flags = _grade_flags(all_grades)

	return [g for g in all_grades if cint(bool(flags.get(g))) == expected]


def sales_type_expects(sales_type):
	"""The is_customer_diamond this Sales Type requires, or None when it dictates nothing."""
	return SALES_TYPE_CUSTOMER_DIAMOND.get(sales_type)


def validate_outright_grade(sales_type, grade, customer, diamond_quality):
	"""Refuse a customer-diamond-quality grade on an Outright order.

	pick_diamond_grade lets a non-customer-diamond order fall back to a flagged grade when the
	customer has no plain one for the quality, which Hybrid and the other neutral Sales Types
	still rely on. An Outright order is company-owned stock, so that fallback only hides a
	missing plain grade in the customer master while the flagged grade goes onto the tracking
	BOM and selects the diamond variants.
	"""
	if not grade or sales_type_expects(sales_type) != 0:
		return

	if not _grade_flags([grade]).get(grade):
		return

	frappe.throw(
		_(
			"Customer {0} has no normal Diamond Grade for quality {1}, only the Customer "
			"Diamond Quality grade {2}, which an Outright order cannot use. Add a normal grade "
			"to the customer's Diamond Grades table."
		).format(
			frappe.bold(customer), frappe.bold(diamond_quality), frappe.bold(grade)
		),
		title=_("Diamond Grade Missing"),
	)


#: Sales Types whose company-diamond orders may never draw a customer-diamond-quality stone
#: (client test cases OR06/OR07/OR08 and HY06). Outwork is the customer's own stone.
CUSTOMER_GRADE_REFUSED_SALES_TYPES = ("Outright", "Hybrid")


def refuses_customer_grade(order):
	"""True when ``order`` (a PMO dict) is a company-diamond Outright or Hybrid order."""
	return bool(
		order
		and order.get("sales_type") in CUSTOMER_GRADE_REFUSED_SALES_TYPES
		and not cint(order.get("is_customer_diamond"))
	)


def item_diamond_grades(item_codes):
	"""Item code -> its Diamond Grade variant attribute, in one query."""
	names = sorted({code for code in item_codes if code})
	if not names:
		return {}
	return {
		attr.parent: attr.attribute_value
		for attr in frappe.get_all(
			"Item Variant Attribute",
			filters={"parent": ["in", names], "attribute": "Diamond Grade"},
			fields=["parent", "attribute_value"],
		)
		if attr.attribute_value
	}


def customer_grade_rows(order, rows):
	"""``(idx, item_code, grade)`` for every row drawing a customer-diamond-quality grade that
	``order`` may not use; empty when the order admits it.

	A Hybrid order whose own resolved ``diamond_grade`` is a flagged grade keeps it: Hybrid may
	fall back to a flagged grade at PMO save (``pick_diamond_grade``), and refusing the stone
	the order itself names would strand it. Outright cannot carry one (``validate_outright_grade``).
	"""
	if not refuses_customer_grade(order):
		return []
	grades = item_diamond_grades([row.get("item_code") for row in rows])
	if not grades:
		return []
	flags = _grade_flags(set(grades.values()))
	exempt = order.get("diamond_grade") if order.get("sales_type") == "Hybrid" else None
	return [
		(row.get("idx"), row.get("item_code"), grades[row.get("item_code")])
		for row in rows
		if grades.get(row.get("item_code"))
		and flags.get(grades[row.get("item_code")])
		and grades[row.get("item_code")] != exempt
	]


def refuse_customer_grade_diamond(order, rows, pmo_name=None):
	"""Throw when ``rows`` draw a customer-diamond-quality grade on a company-diamond order."""
	found = customer_grade_rows(order, rows)
	if not found:
		return
	frappe.throw(
		_(
			"{0} is a {1} order on company diamonds, so a Customer Diamond Quality grade cannot "
			"be used: {2}."
		).format(
			frappe.bold(pmo_name or order.get("name")),
			order.get("sales_type"),
			", ".join(
				_("row {0}: {1} ({2})").format(idx, item, grade)
				for idx, item, grade in found
			),
		),
		title=_("Customer Diamond Grade Not Allowed"),
	)


def customer_grades(customer, diamond_quality):
	"""Every grade configured for a customer/quality pair, in diamond_grade_1..4 order."""
	if not (customer and diamond_quality):
		return []

	row = frappe.db.get_value(
		"Customer Diamond Grade",
		{"parent": customer, "diamond_quality": diamond_quality},
		GRADE_FIELDS,
	)
	if not row:
		return []

	grades = []
	for grade in row:
		if grade and grade not in grades:
			grades.append(grade)

	return grades


@frappe.whitelist()
def get_allowed_custom_diamond_grades(
	customer=None,
	ref_customer=None,
	diamond_quality=None,
	sales_type=None,
	is_customer_diamond=0,
):
	"""The grades a manual override may legitimately hold.

	The same answer the link query gives the dropdown and the controller enforces on save, so
	the form can tell whether a value already in the field has just become invalid.
	"""
	require_doctype_perm("Parent Manufacturing Order", "read")
	return custom_override_grades(
		customer_grades(ref_customer or customer, diamond_quality),
		sales_type,
		is_customer_diamond,
	)


def resolve_diamond_grade(customer, diamond_quality, is_customer_diamond):
	"""Pick the grade to auto-apply for a customer/quality pair.

	Both the PMO controller (on save) and the form (on field change) must resolve the grade
	through here. When the two sides disagree, the form overwrites the stored grade every time
	the record is opened, which marks it dirty without any user edit.
	"""
	if not (customer and diamond_quality):
		return None

	row = frappe.db.get_value(
		"Customer Diamond Grade",
		{"parent": customer, "diamond_quality": diamond_quality},
		GRADE_FIELDS,
	)
	if not row:
		return None

	return pick_diamond_grade(row, is_customer_diamond)


@frappe.whitelist()
def get_auto_diamond_grade(
	customer=None, ref_customer=None, diamond_quality=None, is_customer_diamond=0
):
	"""Form-side preview of the grade the PMO controller will store on save."""
	require_doctype_perm("Parent Manufacturing Order", "read")
	return resolve_diamond_grade(
		ref_customer or customer, diamond_quality, is_customer_diamond
	)


@frappe.whitelist()
def get_diamond_grade(doctype, txt, searchfield, start, page_len, filters):
	require_doctype_perm("Attribute Value", "select")
	if isinstance(filters, str):
		filters = json.loads(filters)

	# Same customer the controller resolves against: a PMO with a Ref Customer stores that
	# customer's grade, so listing the ordering customer's grades here offers values the save
	# would immediately replace.
	customer = filters.get("ref_customer") or filters.get("customer")
	diamond_quality = filters.get("diamond_quality")
	use_custom = filters.get("use_custom_diamond_grade")
	is_customer_diamond = cint(filters.get("is_customer_diamond"))
	sales_type = filters.get("sales_type")

	all_grades = customer_grades(customer, diamond_quality)
	if not all_grades:
		return []

	if use_custom:
		# Manual override: offer the grades this sale admits, so a user can pick one the
		# automatic rule would not -- but not one Outright/Outwork rules out.
		return [
			(g,)
			for g in sorted(
				custom_override_grades(all_grades, sales_type, is_customer_diamond)
			)
		]

	grade = pick_diamond_grade(all_grades, is_customer_diamond)

	return [(grade,)] if grade else []
