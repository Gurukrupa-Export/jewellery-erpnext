"""Fill the Parent Manufacturing Order's StyleBio and Product Size for existing PMOs.

Both come from the PMO's design Item (item_code): Item.stylebio, and the Item's "Product
Size" attribute row. New and saved PMOs get them in ParentManufacturingOrder.validate; this
fills the rest in two set-based updates. Only blank values are filled, so a re-run changes
nothing.
"""

import frappe

DOCTYPE = "Parent Manufacturing Order"


def execute():
	if not frappe.db.has_column(DOCTYPE, "stylebio") or not frappe.db.has_column(
		DOCTYPE, "product_size"
	):
		return
	frappe.db.sql(
		"""UPDATE `tabParent Manufacturing Order` pmo
		JOIN `tabItem` item ON item.name = pmo.item_code
		SET pmo.stylebio = item.stylebio
		WHERE IFNULL(pmo.stylebio, '') = '' AND IFNULL(item.stylebio, '') != ''"""
	)
	frappe.db.sql(
		"""UPDATE `tabParent Manufacturing Order` pmo
		JOIN `tabItem Variant Attribute` attr
			ON attr.parent = pmo.item_code
			AND attr.parenttype = 'Item'
			AND attr.attribute = 'Product Size'
		SET pmo.product_size = attr.attribute_value
		WHERE IFNULL(pmo.product_size, '') = '' AND IFNULL(attr.attribute_value, '') != ''"""
	)
