"""Split finished-goods BOM gold rows that were wholly flagged as customer gold.

Before the lane split in ``create_finished_goods_bom`` (``_snc_fg_data_rows``), a piece whose
Manufacture entry consumed an item from BOTH a Customer Goods batch and company stock got ONE
BOM row for it, flagged ``is_customer_item`` because ANY consumed batch was the customer's.
GJCU0009's repair gold (KG2F102-MGL229175Y0-48K6E) went into Stock Order jobs this way:
MAT-STE-98740 used 0.120 g of it and 7.862 g of company gold, and the whole 7.982 g row was
flagged, so the Sales Order priced that piece's gold at 0.

This patch repairs pieces made before that fix, the way the fixed code now builds them:

1. Finds submitted Manufacture entries of a Serial Number Creator that consumed a metal or
   finding item from both lanes, on an order that does not say the customer supplied it
   (repair orders excluded: the repaired piece's own gold is the customer's).
2. On the piece's own BOM, splits the flagged row in the proportion the entry consumed: the
   row keeps the company share as company gold, and a new row carries only the customer's
   share as customer gold. Amount fields are scaled in the same proportion.
3. Re-saves the draft Sales Orders holding those pieces, so their BOMs are rebuilt from the
   corrected piece BOM. Submitted Sales Orders are listed, never changed.

Safe to run again: a BOM that already has a company row for the item (split earlier, or cleared
by hand) is skipped, and so is one with no flagged row left.
"""

import frappe
from frappe.utils import cint, flt

from jewellery_erpnext.jewellery_erpnext.customization.utils.row_ownership import (
	REPAIR_ORDER_TYPE,
	pmo_expects_customer_goods,
)
from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation.manufacturing_operation import (
	CUSTOMER_GOODS_LANE,
	format_attrbute_name,
)

PRECISION = 3

#: Variant letter -> the BOM child table its rows live in.
TABLE_FOR_VARIANT = {
	"M": ("metal_detail", "BOM Metal Detail"),
	"F": ("finding_detail", "BOM Finding Detail"),
}

#: Row fields that measure the row and so follow its share of the quantity.
SCALED_FIELDS = (
	"quantity",
	"qty",
	"amount",
	"making_amount",
	"wastage_amount",
	"fg_purchase_amount",
	"actual_quantity",
)

#: Item attributes that identify which BOM row an item's consumption landed on.
MATCH_ATTRIBUTES = {
	"metal_detail": ("metal_type", "metal_touch", "metal_purity", "metal_colour"),
	"finding_detail": (
		"metal_type",
		"metal_touch",
		"metal_purity",
		"metal_colour",
		"finding_category",
		"finding_type",
		"finding_size",
	),
}


def execute():
	changed, draft_orders, submitted_orders = [], set(), set()

	for entry in _mixed_lane_consumption():
		result = _split_bom_row(entry)
		if not result:
			continue
		changed.append(result)
		for so_name, docstatus in _sales_orders_for_serial(entry.fg_serial_no):
			(draft_orders if docstatus == 0 else submitted_orders).add(so_name)

	for so_name in sorted(draft_orders):
		_resave_sales_order(so_name)

	for line in changed:
		print("split_mixed_customer_gold_fg_bom_rows:", line)
	if submitted_orders:
		print(
			"split_mixed_customer_gold_fg_bom_rows: submitted Sales Orders not changed "
			"(accounts to review):",
			", ".join(sorted(submitted_orders)),
		)
	print(
		f"split_mixed_customer_gold_fg_bom_rows: {len(changed)} BOM rows split, "
		f"{len(draft_orders)} draft Sales Orders re-saved"
	)


def _mixed_lane_consumption():
	"""(Manufacture entry, item) pairs consumed from both lanes, with the piece and its order."""
	rows = frappe.db.sql(
		"""
		SELECT se.name AS stock_entry, se.custom_serial_number_creator AS snc, sed.item_code,
			SUM(IF(sed.inventory_type = %(lane)s, sed.qty, 0)) AS customer_qty,
			SUM(IF(IFNULL(sed.inventory_type, '') != %(lane)s, sed.qty, 0)) AS regular_qty
		FROM `tabStock Entry Detail` sed
		JOIN `tabStock Entry` se ON se.name = sed.parent
		WHERE se.docstatus = 1
			AND se.purpose = 'Manufacture'
			AND IFNULL(se.custom_serial_number_creator, '') != ''
			AND IFNULL(sed.s_warehouse, '') != ''
			AND sed.is_finished_item = 0
		GROUP BY se.name, sed.item_code
		HAVING customer_qty > 0 AND regular_qty > 0
		""",
		{"lane": CUSTOMER_GOODS_LANE},
		as_dict=True,
	)

	for row in rows:
		variant = (frappe.db.get_value("Item", row.item_code, "variant_of") or "")[:1].upper()
		if variant not in TABLE_FOR_VARIANT:
			continue

		snc = frappe.db.get_value(
			"Serial Number Creator",
			row.snc,
			["parent_manufacturing_order", "fg_serial_no", "fg_bom"],
			as_dict=True,
		)
		if not snc or not snc.fg_serial_no:
			continue

		order = frappe.db.get_value(
			"Parent Manufacturing Order",
			snc.parent_manufacturing_order,
			["is_customer_gold", "is_customer_material", "order_type"],
			as_dict=True,
		)
		# An order that says the customer supplied this material keeps its flag, and a repair
		# piece's own gold is the customer's: neither is this bug.
		if not order or order.order_type == REPAIR_ORDER_TYPE:
			continue
		if pmo_expects_customer_goods(order, variant):
			continue

		bom = frappe.db.get_value("Serial No", snc.fg_serial_no, "custom_bom_no") or snc.fg_bom
		if not bom:
			continue

		row.update(variant=variant, fg_serial_no=snc.fg_serial_no, bom=bom)
		yield row


def _split_bom_row(entry):
	table, child_doctype = TABLE_FOR_VARIANT[entry.variant]
	attributes = _item_attributes(entry.item_code, MATCH_ATTRIBUTES[table])

	rows = frappe.get_all(
		child_doctype,
		filters={"parent": entry.bom, "parenttype": "BOM", "parentfield": table},
		fields=["name", "is_customer_item", *attributes.keys()],
	)
	matching = [r for r in rows if all(r.get(k) == v for k, v in attributes.items())]
	flagged = [r for r in matching if cint(r.is_customer_item)]

	# Exactly one flagged row and no company row for this item: anything else was split
	# already, cleared by hand, or is a shape this patch does not guess at.
	if len(flagged) != 1 or len(matching) != 1:
		return None

	customer_qty, regular_qty = flt(entry.customer_qty), flt(entry.regular_qty)
	customer_share = customer_qty / (customer_qty + regular_qty)

	source = frappe.get_doc(child_doctype, flagged[0].name)
	total_qty = flt(source.quantity)
	customer_row_qty = flt(total_qty * customer_share, PRECISION)
	if customer_row_qty <= 0:
		# The customer's share rounds to nothing: the whole row is company gold.
		frappe.db.set_value(child_doctype, source.name, "is_customer_item", 0, update_modified=False)
		return f"{entry.bom} ({entry.fg_serial_no}) {entry.item_code}: {total_qty} g -> company"

	company_ratio = flt(total_qty - customer_row_qty, PRECISION) / total_qty
	customer_ratio = customer_row_qty / total_qty

	customer_row = frappe.copy_doc(source)
	customer_row.update(
		{
			"parent": source.parent,
			"parenttype": source.parenttype,
			"parentfield": source.parentfield,
			"idx": _next_idx(child_doctype, source.parent, table),
			"docstatus": source.docstatus,
			"is_customer_item": 1,
		}
	)
	company_values = {"is_customer_item": 0}
	for field in SCALED_FIELDS:
		if source.meta.has_field(field):
			customer_row.set(field, flt(flt(source.get(field)) * customer_ratio, PRECISION))
			company_values[field] = flt(flt(source.get(field)) * company_ratio, PRECISION)

	frappe.db.set_value(child_doctype, source.name, company_values, update_modified=False)
	customer_row.db_insert()

	return (
		f"{entry.bom} ({entry.fg_serial_no}) {entry.item_code}: {total_qty} g -> "
		f"{company_values['quantity']} g company + {customer_row_qty} g customer "
		f"(from {entry.stock_entry})"
	)


def _item_attributes(item_code, fields):
	"""``{bom field: value}`` for the Item's attributes that the BOM row carries."""
	values = {}
	for attribute in frappe.get_all(
		"Item Variant Attribute",
		filters={"parent": item_code, "parenttype": "Item"},
		fields=["attribute", "attribute_value"],
	):
		field = format_attrbute_name(attribute.attribute)
		if field in fields:
			values[field] = attribute.attribute_value
	return values


def _next_idx(child_doctype, parent, table):
	idx = frappe.get_all(
		child_doctype,
		filters={"parent": parent, "parenttype": "BOM", "parentfield": table},
		pluck="idx",
		order_by="idx desc",
		limit=1,
	)
	return cint(idx[0] if idx else 0) + 1


def _sales_orders_for_serial(serial_no):
	return frappe.get_all(
		"Sales Order Item",
		filters={"serial_no": serial_no, "docstatus": ["<", 2]},
		fields=["parent", "docstatus"],
		as_list=True,
		distinct=True,
	)


def _resave_sales_order(so_name):
	"""Rebuild a draft Sales Order's BOMs from the corrected piece BOMs.

	A large order queues its rebuild after commit, as on any save. A failure is logged and
	skipped: one order that cannot save must not stop the migrate.
	"""
	frappe.db.savepoint("split_mixed_gold_so")
	try:
		frappe.get_doc("Sales Order", so_name).save(ignore_permissions=True)
		print("split_mixed_customer_gold_fg_bom_rows: re-saved", so_name)
	except Exception:
		frappe.db.rollback(save_point="split_mixed_gold_so")
		frappe.log_error(
			title=f"split_mixed_customer_gold_fg_bom_rows: {so_name} not re-saved",
			message=frappe.get_traceback(),
		)
		print("split_mixed_customer_gold_fg_bom_rows: could not re-save", so_name, "- see Error Log")
