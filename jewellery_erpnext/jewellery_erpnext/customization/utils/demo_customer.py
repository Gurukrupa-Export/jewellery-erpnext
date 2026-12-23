# Copyright (c) 2026, Nirali and contributors
# For license information, please see license.txt

"""Single source of truth for "Demo Customer – Zero Value".

A Customer with ``custom_is_demo_customer`` ticked orders demo pieces. Every price and value on
their documents is 0 (Quotation, Tracking BOM, Sales Order, BOMs, Delivery Note, Sales Invoice),
missing price masters (Making Charge Price, Metal Criteria, gemstone price list type, Customer
Payment Terms) never block the flow, and the finished piece is received into stock at 0 so it
does not move any other stock's valuation. The raw material the piece consumes still leaves
stock at its own rate; that value goes to the consumed rows' expense account (the company's
Stock Adjustment Account by default).

Every caller asks only through these helpers and only inside an ``if``: a customer without the
box ticked runs exactly the code it ran before.
"""

import frappe

DEMO_CUSTOMER_FIELD = "custom_is_demo_customer"

# BOM / Tracking Bom child tables whose Currency fields are all rates or amounts.
BOM_VALUE_TABLES = (
	"metal_detail",
	"finding_detail",
	"diamond_detail",
	"gemstone_detail",
	"other_detail",
)

# Header Currency fields that are inputs, not values of the piece.
_KEEP_HEADER_FIELDS = frozenset({"gold_rate", "gold_rate_with_gst"})


def is_demo_customer(customer):
	"""True when ``customer`` is flagged as a demo / zero-value customer.

	Returns False until the patch has added the field, so code depending on it is safe to deploy
	before ``bench migrate``.
	"""
	if not customer or not frappe.get_meta("Customer").has_field(DEMO_CUSTOMER_FIELD):
		return False
	return bool(frappe.get_cached_value("Customer", customer, DEMO_CUSTOMER_FIELD))


def is_demo_pmo(pmo):
	"""True when the Parent Manufacturing Order ``pmo`` belongs to a demo customer."""
	if not pmo:
		return False
	return is_demo_customer(
		frappe.get_cached_value("Parent Manufacturing Order", pmo, "customer")
	)


def is_demo_serial(serial_no):
	"""True when ``serial_no`` (one serial, or several separated by new lines as ERPNext stores
	them on a row) includes a piece made for a demo customer.

	The Serial Number Creator stamps the PMO's customer on the serial, which is the customer the
	piece was manufactured for.
	"""
	for serial in (serial_no or "").split("\n"):
		serial = serial.strip()
		if serial and is_demo_customer(
			frappe.get_cached_value("Serial No", serial, "customer")
		):
			return True
	return False


def _currency_fields(doctype):
	return [
		df.fieldname
		for df in frappe.get_meta(doctype).fields
		if df.fieldtype == "Currency"
	]


def zero_bom_values(doc):
	"""Set every rate and amount on a BOM or Tracking Bom to 0, rows and header.

	Weights, purity, quantities and the gold rate inputs are left alone: manufacturing needs them.
	"""
	for table in BOM_VALUE_TABLES:
		rows = doc.get(table) or []
		if not rows:
			continue
		fields = _currency_fields(rows[0].doctype)
		for row in rows:
			for fieldname in fields:
				setattr(row, fieldname, 0)

	for fieldname in _currency_fields(doc.doctype):
		if fieldname not in _KEEP_HEADER_FIELDS:
			setattr(doc, fieldname, 0)


# Item Currency fields the stock ledger owns: left for ERPNext to set.
_KEEP_ITEM_FIELDS = frozenset({"incoming_rate", "valuation_rate"})


def zero_sales_document(doc, einvoice_table):
	"""Set every value on a Delivery Note / Sales Invoice of a demo customer to 0.

	Item rows lose every selling value (rates, amounts, discounts and the BOM component amounts)
	and take ``allow_zero_valuation_rate``: the piece was received into stock at 0, so delivering
	it at 0 is expected rather than a missing valuation. The e-invoice lines in ``einvoice_table``
	keep their item types, HSN and quantities but carry no value. The caller recalculates totals.
	"""
	items = doc.get("items") or []
	if items:
		fields = [
			f for f in _currency_fields(items[0].doctype) if f not in _KEEP_ITEM_FIELDS
		]
		for row in items:
			for fieldname in fields:
				setattr(row, fieldname, 0)
			row.discount_percentage = 0
			row.margin_rate_or_amount = 0
			row.allow_zero_valuation_rate = 1

	lines = (doc.get(einvoice_table) or []) if einvoice_table else []
	if lines:
		fields = _currency_fields(lines[0].doctype)
		for row in lines:
			for fieldname in fields:
				setattr(row, fieldname, 0)
