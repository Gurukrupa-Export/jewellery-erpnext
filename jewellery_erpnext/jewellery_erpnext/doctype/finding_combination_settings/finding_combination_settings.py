# Copyright (c) 2026, Nirali and contributors
# For license information, please see license.txt

"""Finding Category / Finding Subcategory combinations for Finding Manufacturing - Without SO.

Each row holds several Finding Category values and several Finding Sub-Category values, stored
as one text each, joined with " + " ("Balls + Chains"). A Without-SO Manufacturing Plan's
Finding Details row picks one of these combinations, and every subcategory in it (paired with
its own category, ``Attribute Value.parent_attribute_value``) becomes a separate Parent
Manufacturing Order -- and so a separate Work Order -- per unit of Qty.
"""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cstr

SETTINGS = "Finding Combination Settings"
CATEGORY_ATTRIBUTE = "Finding Category"
SUBCATEGORY_ATTRIBUTE = "Finding Sub-Category"
SEPARATOR = " + "
# The Manufacturing Plan Finding Detail columns holding the text are varchar of this length.
MAX_LENGTH = 500


def split_combination(text):
	"""The values of a joined combination text, in order, without blanks or repeats. No Finding
	Category or Sub-Category value contains "+", so splitting on it is exact."""
	values = []
	for value in cstr(text).split("+"):
		value = value.strip()
		if value and value not in values:
			values.append(value)
	return values


def join_combination(values):
	return SEPARATOR.join(values)


def _attribute_values(attribute):
	return frappe.get_all(
		"Item Attribute Value",
		filters={"parent": attribute, "parenttype": "Item Attribute"},
		pluck="attribute_value",
		order_by="idx",
	)


def _subcategory_parents(subcategories):
	"""{subcategory: its Finding Category}, from ``Attribute Value.parent_attribute_value``."""
	if not subcategories:
		return {}
	return dict(
		frappe.get_all(
			"Attribute Value",
			filters={"name": ["in", list(subcategories)]},
			fields=["name", "parent_attribute_value"],
			as_list=True,
		)
	)


class FindingCombinationSettings(Document):
	def validate(self):
		categories = set(_attribute_values(CATEGORY_ATTRIBUTE))
		subcategories = set(_attribute_values(SUBCATEGORY_ATTRIBUTE))
		seen = {}
		for row in self.finding_combinations:
			key = self._validate_row(row, categories, subcategories)
			if key in seen:
				frappe.throw(
					_("Row {0}: the same combination is already in Row {1}.").format(
						row.idx, seen[key]
					)
				)
			seen[key] = row.idx

	def _validate_row(self, row, categories, subcategories):
		row_categories = split_combination(row.finding_category)
		row_subcategories = split_combination(row.finding_subcategory)
		if not row_categories or not row_subcategories:
			frappe.throw(
				_(
					"Row {0}: select at least one Finding Category and one Finding Subcategory."
				).format(row.idx)
			)

		unknown = [v for v in row_categories if v not in categories]
		if unknown:
			frappe.throw(
				_("Row {0}: {1} is not a value of Item Attribute {2}.").format(
					row.idx,
					", ".join(frappe.bold(v) for v in unknown),
					CATEGORY_ATTRIBUTE,
				)
			)
		unknown = [v for v in row_subcategories if v not in subcategories]
		if unknown:
			frappe.throw(
				_("Row {0}: {1} is not a value of Item Attribute {2}.").format(
					row.idx,
					", ".join(frappe.bold(v) for v in unknown),
					SUBCATEGORY_ATTRIBUTE,
				)
			)

		parents = _subcategory_parents(row_subcategories)
		for subcategory in row_subcategories:
			parent = parents.get(subcategory)
			if parent not in row_categories:
				frappe.throw(
					_(
						"Row {0}: Finding Subcategory {1} belongs to Finding Category {2}, "
						"which is not selected in this row."
					).format(
						row.idx,
						frappe.bold(subcategory),
						frappe.bold(parent or _("None")),
					)
				)
		row.finding_category = join_combination(row_categories)
		row.finding_subcategory = join_combination(row_subcategories)
		for label, text in (
			(_("Finding Category"), row.finding_category),
			(_("Finding Subcategory"), row.finding_subcategory),
		):
			if len(text) > MAX_LENGTH:
				frappe.throw(
					_(
						"Row {0}: {1} is longer than {2} characters; split it into two rows."
					).format(row.idx, label, MAX_LENGTH)
				)
		return (frozenset(row_categories), frozenset(row_subcategories))


def get_combinations():
	"""Every configured row as {finding_category, finding_subcategory}."""
	return [
		frappe._dict(
			finding_category=row.finding_category,
			finding_subcategory=row.finding_subcategory,
		)
		for row in frappe.get_cached_doc(SETTINGS).finding_combinations
	]


def find_combination(category_text, subcategory_text):
	"""The configured row matching the two texts as sets of values, or None."""
	key = (
		frozenset(split_combination(category_text)),
		frozenset(split_combination(subcategory_text)),
	)
	if not all(key):
		return None
	for row in get_combinations():
		row_key = (
			frozenset(split_combination(row.finding_category)),
			frozenset(split_combination(row.finding_subcategory)),
		)
		if row_key == key:
			return row
	return None


def get_members(category_text, subcategory_text):
	"""[(finding_category, finding_subcategory), ...]: each subcategory of the combination with
	its own category, in the order the combination lists them. Empty when the two texts are not
	a configured combination."""
	row = find_combination(category_text, subcategory_text)
	if not row:
		return []
	subcategories = split_combination(row.finding_subcategory)
	parents = _subcategory_parents(subcategories)
	return [(parents.get(s), s) for s in subcategories]


@frappe.whitelist()
def get_finding_attribute_values(attribute, txt=None, parents=None):
	"""Values for the Select dialog: Finding Category values, or the Finding Sub-Category values
	of the given categories. Each carries its category as the description."""
	if attribute not in (CATEGORY_ATTRIBUTE, SUBCATEGORY_ATTRIBUTE):
		return []
	parents = frappe.parse_json(parents) if isinstance(parents, str) else parents

	ItemAttributeValue = frappe.qb.DocType("Item Attribute Value")
	AttributeValue = frappe.qb.DocType("Attribute Value")
	query = (
		frappe.qb.from_(ItemAttributeValue)
		.left_join(AttributeValue)
		.on(AttributeValue.name == ItemAttributeValue.attribute_value)
		.select(
			ItemAttributeValue.attribute_value, AttributeValue.parent_attribute_value
		)
		.where(ItemAttributeValue.parent == attribute)
		.where(ItemAttributeValue.parenttype == "Item Attribute")
		.orderby(ItemAttributeValue.idx)
	)
	if attribute == SUBCATEGORY_ATTRIBUTE:
		if not parents:
			return []
		query = query.where(AttributeValue.parent_attribute_value.isin(list(parents)))
	if txt:
		query = query.where(ItemAttributeValue.attribute_value.like(f"%{txt}%"))

	return [
		{"value": value, "description": parent or ""} for value, parent in query.run()
	]


@frappe.whitelist()
def category_combination_query(txt=None, **kwargs):
	"""Autocomplete options for a plan row's Finding Category: the distinct category texts."""
	values = []
	for row in get_combinations():
		if row.finding_category not in values and _matches(row.finding_category, txt):
			values.append(row.finding_category)
	return values


@frappe.whitelist()
def subcategory_combination_query(txt=None, finding_category=None, **kwargs):
	"""Autocomplete options for a plan row's Finding Sub Category: the subcategory texts of the
	rows whose category text is the row's Finding Category."""
	if not finding_category:
		return []
	wanted = frozenset(split_combination(finding_category))
	values = []
	for row in get_combinations():
		if (
			frozenset(split_combination(row.finding_category)) == wanted
			and row.finding_subcategory not in values
			and _matches(row.finding_subcategory, txt)
		):
			values.append(row.finding_subcategory)
	return values


def _matches(text, txt):
	return not txt or cstr(txt).lower() in cstr(text).lower()
