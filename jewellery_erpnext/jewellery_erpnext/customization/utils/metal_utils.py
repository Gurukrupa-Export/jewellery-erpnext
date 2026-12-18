import frappe
from frappe.utils import cint


def skip_pure_gold_calculation(company):
	"""True when Company."Calculate Pure Gold Qty" is unticked.

	A company that does not manufacture (e.g. a hallmarking centre) unticks it, so
	metal rows skip the Manufacturing Setting Pure Gold Item lookup instead of
	blocking the save. A missing field (before migrate) or no company reads as
	ticked and keeps the old behaviour.
	"""
	if not company:
		return False

	value = frappe.get_cached_value("Company", company, "custom_calculate_pure_gold_qty")
	return value is not None and not cint(value)


def get_purity_percentage(item):
	if not item:
		return

	IVA = frappe.qb.DocType("Item Variant Attribute")
	ITEM = frappe.qb.DocType("Item")
	AV = frappe.qb.DocType("Attribute Value")

	purity_percentage = (
		frappe.qb.from_(IVA)
		.join(ITEM)
		.on(ITEM.name == IVA.parent)
		.join(AV)
		.on(IVA.attribute_value == AV.name)
		.select(AV.purity_percentage)
		.where((IVA.attribute == "Metal Purity") & (ITEM.name == item))
	).run()

	if not purity_percentage:
		return

	return purity_percentage[0][0]
