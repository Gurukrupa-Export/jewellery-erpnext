import hashlib
import json
from decimal import Decimal

import frappe
import requests
from frappe import _
from frappe.utils import flt
from frappe.utils.background_jobs import is_job_enqueued

from jewellery_erpnext.jewellery_erpnext.customization.utils.demo_customer import (
	is_demo_customer,
	zero_bom_values,
)
from jewellery_erpnext.jewellery_erpnext.doc_events.bom_utils import (
	set_bom_item_details,
)
from jewellery_erpnext.jewellery_erpnext.doc_events.making_rate_rule import (
	metal_uses_rate_per_pc,
)
from jewellery_erpnext.jewellery_erpnext.doc_events.sales_order_serial_hold import (
	check_serial_hold,
)
from jewellery_erpnext.jewellery_erpnext.doc_events.tracking_bom_utils import (
	keep_po_rate,
)
from jewellery_erpnext.utils import set_value_for_names

# Companies allowed to use Sales Type "Hybrid" (3% on company-owned material +
# 5% on customer-supplied material within the same BOM). Extend this tuple to
# roll Hybrid out to more companies later.
HYBRID_ENABLED_COMPANIES = (
	"KG GK Jewellers Private Limited",
	"Gurukrupa Export Private Limited",
)

# Placeholder item that carries the aggregated customer-supplied (5%) amount
# for Hybrid Sales Orders — see add_hybrid_outwork_row().
HYBRID_OUTWORK_ITEM = "Subcontracting Charges"

# Item Tax Templates for Hybrid rows, by company — same "Outright"
# (owned, 3%) / "Outwork" (customer-supplied, 5%) template naming
# already used in tax() and set_gst_details() above. Also used directly by
# set_sales_type_tax_template() for plain (non-Hybrid) Outright /
# Outwork orders.
SALES_TYPE_ITEM_TAX_TEMPLATE = {
	"Outright": {
		"Gurukrupa Export Private Limited": "GST 3% - GEPL",
		"KG GK Jewellers Private Limited": "GST 3% - KGJPL",
	},
	"Outwork": {
		"Gurukrupa Export Private Limited": "GST 5% - GEPL",
		"KG GK Jewellers Private Limited": "GST 5% - KGJPL",
	},
}


def before_validate(self, method):
	# Drop any Hybrid Outwork-charge row left over from a previous
	# save before create_new_bom1 runs, so it never gets treated as a real
	# serial-no/BOM row. add_hybrid_outwork_row() rebuilds it fresh.
	self.items = [
		row for row in self.items if not row.get("custom_is_subcontracting_charge_row")
	]

	validate_no_pending_bom_job(self)
	set_company_address_from_branch(self)
	validate_sales_type(self)
	validate_quotation_item(self)
	validate_tracking_bom_not_shared(self)
	check_serial_hold(self)
	set_repair_serial_bom(self)
	if should_create_boms_in_background(self):
		enqueue_bom_creation(self)
	elif self.docstatus == 1 and is_bom_pricing_current(self):
		pass  # priced by the last save or background job; see is_bom_pricing_current
	else:
		create_new_bom1(self)
	add_hybrid_outwork_row(self)
	set_missing_tax_category_and_template(self)
	set_sales_type_tax_template(self)
	validate_serial_number(self)
	set_warehouse_from_serial_no(self)
	# set_gst_details(self)  # superseded by add_hybrid_outwork_row() for Hybrid; see history for why
	validate_item_dharm(self)
	if not self.get("__islocal") and self.docstatus == 0:
		set_bom_item_details(self)


def set_company_address_from_branch(self):
	"""
	Each Branch carries its own registered ``branch_address`` (its own GST
	registration/GSTIN) - but core ERPNext's default company-address picker
	(``get_party_details`` -> ``get_company_address`` ->
	``get_default_address("Company", company, sort_key="is_primary_address")``)
	only respects a single company Address flagged "Is Primary Address",
	regardless of which branch is actually transacting. On a multi-branch,
	multi-GSTIN company this silently attaches the wrong company_address
	(e.g. always the primary-flagged branch's address) to orders raised
	from every other branch, corrupting tax_category and letting India
	Compliance's company/party GSTIN checks compare the wrong pair.
	Force company_address to the selling branch's own address whenever
	branch is set, ahead of set_missing_tax_category_and_template()/
	set_sales_type_tax_template() which both derive their GST logic from it.
	"""
	if not self.branch:
		return

	branch_address = frappe.db.get_value("Branch", self.branch, "branch_address")
	if branch_address:
		self.company_address = branch_address


def set_missing_tax_category_and_template(self):
	"""
	Re-derive tax_category and taxes_and_charges when either is blank (e.g.
	cleared by a user on an existing order), so GST still comes through
	automatically instead of staying empty forever. Only fills in what's
	missing - never overrides a value already on the doc.

	Deliberately narrower than the old (disabled) set_gst_details(): it does
	NOT set item-level cgst_rate/sgst_rate/igst_rate using the
	customer-specific "Sales Type Multiselect" rate - that's left entirely
	to set_sales_type_tax_template()/sync_header_tax_rate(), which already
	drives the real 3%/5% rate from the company's Item Tax Template.

	The taxes child table itself IS rebuilt here (copied straight from the
	template's own Sales Taxes and Charges rows) rather than relying on
	core's AccountsController.set_taxes_and_charges() - that only fires when
	Accounts Settings.add_taxes_from_taxes_and_charges_template is enabled,
	which isn't guaranteed to be on on every site (confirmed off on at least
	one), so doing it explicitly here keeps this independent of that setting.
	"""
	if self.sales_type not in ("Outright", "Outwork", "Branch Sales", "Hybrid"):
		return
	if self.tax_category and self.taxes_and_charges and self.get("taxes"):
		return

	address_states = {
		a.name: a.gst_state_number
		for a in frappe.get_all(
			"Address",
			filters={
				"name": ["in", list({self.customer_address, self.company_address})]
			},
			fields=["name", "gst_state_number"],
		)
	}
	customer_state = address_states.get(self.customer_address)
	company_state = address_states.get(self.company_address)
	if not customer_state or not company_state:
		return

	if not self.tax_category:
		self.tax_category = (
			"In-State" if customer_state == company_state else "Out-State"
		)

	if not self.taxes_and_charges:
		taxes_and_charges = frappe.db.get_value(
			"Sales Taxes and Charges Template",
			{"company": self.company, "tax_category": self.tax_category, "disabled": 0},
			"name",
		)
		if not taxes_and_charges:
			frappe.log_error(
				f"No Sales Taxes and Charges Template found for "
				f"Company: {self.company}, Tax Category: {self.tax_category}",
				"set_missing_tax_category_and_template",
			)
			return
		self.taxes_and_charges = taxes_and_charges

	if not self.get("taxes"):
		tax_rows = frappe.get_all(
			"Sales Taxes and Charges",
			filters={"parent": self.taxes_and_charges},
			fields=[
				"charge_type",
				"account_head",
				"description",
				"rate",
				"cost_center",
			],
			order_by="idx asc",
		)
		for t in tax_rows:
			self.append(
				"taxes",
				{
					"charge_type": t.charge_type,
					"account_head": t.account_head,
					"description": t.description,
					"rate": t.rate,
					"cost_center": t.cost_center,
				},
			)


def set_repair_serial_bom(self):
	"""Bridge the repair BOM Quotation -> Sales Order for header-order_type repairs.

	A repair is marked at the header level via ``order_type == "Repair"``. The manufacturing BOM for
	such rows comes from the source Quotation item, but the Quotation field ``custom_serial_id_bom``
	has a different name than the Sales Order Item field ``serial_id_bom``, so ``get_mapped_doc`` does
	NOT auto-copy it (and ``quotation_item`` is a Data field, so ``fetch_from`` can't bridge it).
	Here we copy it explicitly for each mapped repair row that doesn't already have a ``serial_id_bom``.
	The downstream Manufacturing Plan repair fetch resolves the row BOM from this field.
	"""
	if self.get("order_type") != "Repair":
		return

	for item in self.items:
		if item.get("serial_id_bom") or not item.get("quotation_item"):
			continue
		bom = frappe.db.get_value(
			"Quotation Item",
			item.quotation_item,
			["custom_serial_id_bom", "custom_repair_bom"],
			as_dict=True,
		)
		if not bom:
			continue
		item.serial_id_bom = bom.custom_serial_id_bom or bom.custom_repair_bom


def on_submit(self, method):
	validate_snc(self)
	submit_order_boms(self)


def submit_order_boms(self):
	"""Lock the BOMs made for this order, without making any the item's default."""
	row_boms = [row.bom for row in self.items if row.bom]
	if not row_boms:
		return
	# One query, so rows whose BOM is not to be submitted are never loaded.
	names = frappe.get_all(
		"BOM",
		filters={
			"name": ["in", row_boms],
			"docstatus": 0,
			"custom_creation_doctype": self.doctype,
			"custom_creation_docname": self.name,
		},
		pluck="name",
		order_by="name",
	)
	for name in names:
		bom = frappe.get_doc("BOM", name)
		default_bom = frappe.db.get_value("Item", bom.item, "default_bom")
		bom.is_default = 0
		bom.flags.ignore_permissions = True
		try:
			bom.submit()
		except frappe.ValidationError as e:
			frappe.throw(_("BOM {0} could not be submitted: {1}").format(name, e))
		# ERPNext still makes it the default when the item has no submitted default.
		if bom.is_default:
			bom.db_set("is_default", 0)
			frappe.db.set_value("Item", bom.item, "default_bom", default_bom)


def before_submit(self, method):
	if not self.get("custom_invoice_item"):
		frappe.throw(_("Invoice Item table is mandatory for submission."))


def release_boms_on_delete(self, method):
	"""A BOM naming this order as its creator must not stop the draft being deleted."""
	for bom in frappe.get_all(
		"BOM",
		filters={
			"custom_creation_doctype": self.doctype,
			"custom_creation_docname": self.name,
		},
		pluck="name",
	):
		frappe.db.set_value(
			"BOM", bom, "custom_creation_docname", None, update_modified=False
		)


def on_cancel(self, method):
	# The order's BOMs keep naming it; that must not block the cancel.
	self.ignore_linked_doctypes = [*(self.get("ignore_linked_doctypes") or []), "BOM"]
	for row in self.items:
		# Cancel tracking BOM if present
		if row.custom_tracking_bom:
			tb = frappe.get_doc("Tracking Bom", row.custom_tracking_bom)
			if tb.docstatus == 1:
				tb.cancel()
		# Also handle legacy BOM references; the BOM itself is untouched (never was saved)
		if row.bom:
			row.bom = ""
	# cancel_bom(self)
	validate_snc(self)


def tax(self):
	for row in self.items:
		item_tax_template = ""
		account_list = []
		customer_state = frappe.db.get_value(
			"Address", {"name": self.customer_address}, "gst_state_number"
		)
		company_state = frappe.db.get_value(
			"Address", {"name": self.company_address}, "gst_state_number"
		)
		self.tax_category = (
			"In-State" if customer_state == company_state else "Out-State"
		)
		# Map Sales Type + Company to appropriate Item Tax Template
		template_map = {
			"Outright": {
				"Gurukrupa Export Private Limited": "GST 3% - GEPL",
				"KG GK Jewellers Private Limited": "GST 3% - KGJPL",
			},
			"Outwork": {
				"Gurukrupa Export Private Limited": "GST 5% - GEPL",
				"KG GK Jewellers Private Limited": "GST 5% - KGJPL",
			},
		}
		item_tax_template = template_map.get(self.sales_type, {}).get(self.company, "")
		if frappe.db.get_value("Item", row.item_code, "item_subcategory"):
			if item_tax_template:
				row.item_tax_template = item_tax_template

				# Per-line indicative GST split for UI; actual accounts come from template
			if self.tax_category == "Out-State":
				row.igst = 5.0 if self.sales_type == "Outwork" else 3.0
				row.igst_amount = round((row.net_rate or 0) * (row.igst / 100), 2)
				row.cgst_amount = 0
				row.sgst_amount = 0

			else:
				rate = 5.0 if self.sales_type == "Outwork" else 3.0
				row.cgst = rate / 2
				row.sgst = rate / 2
				row.cgst_amount = (row.net_rate or 0) * (row.cgst / 100)
				row.sgst_amount = (row.net_rate or 0) * (row.sgst / 100)
				row.igst_amount = 0

		self.taxes = []

		if item_tax_template:
			if item_tax_template not in [
				"Exempted - GEPL",
				"Exempted - KGJPL",
				"Exempted - SHC",
				"Exempted - SD",
			]:
				row.item_tax_template = item_tax_template
				row.gst_treatment = "Taxable"

				if self.tax_category == "In-State":
					if not self.is_reverse_charge:
						tax = frappe.db.sql(
							f"""select tax_type,tax_rate
								from `tabItem Tax Template Detail`
								where parent = '{item_tax_template}'
									and tax_type not like '%IGST%'
									and tax_type like 'Output%'
									and tax_type not like '%RCM%'""",
							as_dict=1,
						)
					else:
						tax = frappe.db.sql(
							f"""select tax_type,tax_rate
								from `tabItem Tax Template Detail`
								where parent = '{item_tax_template}'
									and (tax_type like '%RCM%' or (tax_type like 'Output%' and tax_type not like 'Input%'))
									and tax_type not like '%IGST%'""",
							as_dict=1,
						)

				else:
					if not self.is_reverse_charge:
						tax = frappe.db.sql(
							f"""select tax_type,tax_rate
								from `tabItem Tax Template Detail`
								where parent = '{item_tax_template}'
									and tax_type like '%IGST%'
									and tax_type like 'Output%'
									and tax_type not like '%RCM%'""",
							as_dict=1,
						)
					else:
						tax = frappe.db.sql(
							f"""select tax_type,tax_rate
								from `tabItem Tax Template Detail`
								where parent = '{item_tax_template}'
									and (tax_type like '%RCM%' or tax_type like 'Output%')
									and tax_type like '%IGST%'""",
							as_dict=1,
						)
					# frappe.throw(f"{tax}")

				account_list = []
				for j in tax:
					if j.get("tax_type") in account_list:
						continue
					account_list.append(j.get("tax_type"))

					if "IGST RCM" in j.get("tax_type"):
						gst_tax_type = "igst_rcm"
					elif "SGST RCM" in j.get("tax_type"):
						gst_tax_type = "sgst_rcm"
					elif "CGST RCM" in j.get("tax_type"):
						gst_tax_type = "cgst_rcm"
					elif "IGST" in j.get("tax_type"):
						gst_tax_type = "igst"
					elif "SGST" in j.get("tax_type"):
						gst_tax_type = "sgst"
					elif "CGST" in j.get("tax_type"):
						gst_tax_type = "cgst"
					else:
						gst_tax_type = None

					add_deduct_tax = "Deduct" if "RCM" in j.get("tax_type") else "Add"

					self.append(
						"taxes",
						{
							"category": "Total",
							"add_deduct_tax": add_deduct_tax,
							"charge_type": "On Net Total",
							"account_head": j.get("tax_type"),
							"description": j.get("tax_type").replace(" - GE", ""),
							"rate": j.get("tax_rate"),
							"tax_amount": (self.total or 0)
							* (j.get("tax_rate", 0) / 100),
							"total": self.total
							+ (self.total or 0) * (j.get("tax_rate", 0) / 100),
							"gst_tax_type": gst_tax_type,
						},
					)
				self.grand_total = self.total + (self.total or 0) * (
					j.get("tax_rate", 0) / 100
				)
				self.rounded_total = self.grand_total


def set_gst_details(self):
	if self.sales_type not in ("Outright", "Outwork", "Branch Sales", "Hybrid"):
		return

	customer_state = frappe.db.get_value(
		"Address", self.customer_address, "gst_state_number"
	)
	company_state = frappe.db.get_value(
		"Address", self.company_address, "gst_state_number"
	)

	if not customer_state or not company_state:
		return

	self.tax_category = "In-State" if customer_state == company_state else "Out-State"

	item_template_map = {
		"Outright": {
			"Gurukrupa Export Private Limited": "GST 3% - GEPL",
			"KG GK Jewellers Private Limited": "GST 3% - KGJPL",
		},
		"Branch Sales": {"Gurukrupa Export Private Limited": "GST 3% - GEPL"},
		"Outwork": {
			"Gurukrupa Export Private Limited": "GST 5% - GEPL",
			"KG GK Jewellers Private Limited": "GST 5% - KGJPL",
		},
	}
	# Hybrid has no rate/template of its own — for account-head selection
	# only, it borrows the Outright template; the real 3%/5% rates
	# come from the customer's Outright / Outwork rows (see
	# _set_hybrid_gst_details below).
	item_template_map["Hybrid"] = item_template_map["Outright"]

	item_tax_template = item_template_map.get(self.sales_type, {}).get(self.company)
	# frappe.throw(f"{item_tax_template}")
	if not item_tax_template:
		return

	taxes_and_charges = frappe.db.get_value(
		"Sales Taxes and Charges Template",
		{
			"company": self.company,
			"tax_category": self.tax_category,
			"disabled": 0,
		},
		"name",
	)

	if not taxes_and_charges:
		frappe.log_error(
			f"No Sales Taxes and Charges Template found for "
			f"Company: {self.company}, Tax Category: {self.tax_category}",
			"set_gst_details",
		)
		return

	self.taxes_and_charges = taxes_and_charges

	if self.sales_type == "Hybrid":
		_set_hybrid_gst_details(self, item_tax_template)
		return

	template_rates = frappe.get_all(
		"Item Tax Template Detail",
		filters={"parent": item_tax_template},
		fields=["tax_type", "tax_rate"],
	)

	tax_rate = frappe.db.get_value(
		"Sales Type Multiselect",
		{"parent": self.customer, "sales_type": self.sales_type},
		"tax_rate",
	)

	tax_rate_f = flt(tax_rate)
	cgst_rate = sgst_rate = igst_rate = 0.0
	for r in template_rates:
		tax_type = r.tax_type or ""
		if "Output" not in tax_type or "RCM" in tax_type:
			continue
		if "CGST" in tax_type:
			cgst_rate = flt(tax_rate_f)  # noqa: F841 - kept for parity with account_rate_map below
		elif "SGST" in tax_type:
			sgst_rate = flt(tax_rate_f)  # noqa: F841 - kept for parity with account_rate_map below
		elif "IGST" in tax_type:
			igst_rate = flt(tax_rate_f)  # noqa: F841 - kept for parity with account_rate_map below

	account_rate_map = {}
	for r in template_rates:
		tax_type = r.tax_type or ""
		if "Output" not in tax_type or "RCM" in tax_type:
			continue
		account_rate_map[r.tax_type] = flt(tax_rate_f)

	self.taxes = []
	tax_rows = frappe.get_all(
		"Sales Taxes and Charges",
		filters={"parent": self.taxes_and_charges},
		fields=["charge_type", "account_head", "description", "rate", "cost_center"],
		order_by="idx asc",
	)
	for t in tax_rows:
		correct_rate = account_rate_map.get(t.account_head, t.rate)
		self.append(
			"taxes",
			{
				"charge_type": t.charge_type,
				"account_head": t.account_head,
				"description": t.description,
				"rate": correct_rate,
				"cost_center": t.cost_center,
				"tax_amount": correct_rate * self.total / 100,
			},
		)
	for item in self.items:
		if not item.item_code:
			continue

		item.item_tax_template = item_tax_template
		item.gst_treatment = "Taxable"
		item.cgst_rate = 0.0
		item.sgst_rate = 0.0
		item.igst_rate = 0.0
		item.cgst_amount = 0.0
		item.sgst_amount = 0.0
		item.igst_amount = 0.0

		taxable_value = flt(item.taxable_value)

		if self.tax_category == "In-State":
			item.cgst_rate = tax_rate / 2
			item.sgst_rate = tax_rate / 2
			item.cgst_amount = flt(taxable_value * item.cgst_rate / 100, 2)
			item.sgst_amount = flt(taxable_value * item.sgst_rate / 100, 2)
		else:
			item.igst_rate = tax_rate
			item.igst_amount = flt(taxable_value * item.igst_rate / 100, 2)


def _set_hybrid_gst_details(self, item_tax_template):
	"""
	Hybrid: each Sales Order Item row carries both company-owned material
	(taxed at the customer's Outright rate, e.g. 3%) and
	customer-supplied material (taxed at the customer's Outwork
	rate, e.g. 5%) — split earlier into row.custom_company_owned_amount /
	row.custom_customer_supplied_amount by _update_bom_totals().

	A single row can't carry two distinct legal GST rates, so the row's
	cgst_rate/sgst_rate/igst_rate become a blended (weighted-average) rate
	while cgst_amount/sgst_amount/igst_amount are the exact correct rupee
	totals. The header "taxes" table is not limited that way, so it gets
	the clean real-rate breakdown instead (e.g. CGST 1.5% + SGST 1.5% on
	the owned portion, CGST 2.5% + SGST 2.5% on the supplied portion).
	"""
	if self.company not in HYBRID_ENABLED_COMPANIES:
		frappe.throw(
			_("Hybrid Sales Type is not yet enabled for company {0}").format(
				self.company
			)
		)

	fg_rate = flt(
		frappe.db.get_value(
			"Sales Type Multiselect",
			{"parent": self.customer, "sales_type": "Outright"},
			"tax_rate",
		)
	)
	sc_rate = flt(
		frappe.db.get_value(
			"Sales Type Multiselect",
			{"parent": self.customer, "sales_type": "Outwork"},
			"tax_rate",
		)
	)

	total_owned = sum(flt(item.custom_company_owned_amount) for item in self.items)
	total_supplied = sum(
		flt(item.custom_customer_supplied_amount) for item in self.items
	)

	self.taxes = []
	tax_rows = frappe.get_all(
		"Sales Taxes and Charges",
		filters={"parent": self.taxes_and_charges},
		fields=["charge_type", "account_head", "description", "rate", "cost_center"],
		order_by="idx asc",
	)

	# One template row per account head (CGST/SGST/IGST) — reused for both
	# the Outright and Outwork rows we append below.
	account_by_type = {}
	for t in tax_rows:
		head = t.account_head or ""
		if "IGST" in head:
			account_by_type.setdefault("IGST", t)
		elif "CGST" in head:
			account_by_type.setdefault("CGST", t)
		elif "SGST" in head:
			account_by_type.setdefault("SGST", t)

	def _append_tax_row(account_key, rate, amount, label):
		template = account_by_type.get(account_key)
		if not template:
			return
		self.append(
			"taxes",
			{
				"charge_type": template.charge_type,
				"account_head": template.account_head,
				"description": f"{template.description} ({label})",
				"rate": rate,
				"cost_center": template.cost_center,
				"tax_amount": amount,
			},
		)

	if self.tax_category == "In-State":
		_append_tax_row(
			"CGST", fg_rate / 2, round(total_owned * fg_rate / 2 / 100, 2), "Outright"
		)
		_append_tax_row(
			"SGST", fg_rate / 2, round(total_owned * fg_rate / 2 / 100, 2), "Outright"
		)
		_append_tax_row(
			"CGST", sc_rate / 2, round(total_supplied * sc_rate / 2 / 100, 2), "Outwork"
		)
		_append_tax_row(
			"SGST", sc_rate / 2, round(total_supplied * sc_rate / 2 / 100, 2), "Outwork"
		)
	else:
		_append_tax_row(
			"IGST", fg_rate, round(total_owned * fg_rate / 100, 2), "Outright"
		)
		_append_tax_row(
			"IGST", sc_rate, round(total_supplied * sc_rate / 100, 2), "Outwork"
		)

	for item in self.items:
		if not item.item_code:
			continue

		item.item_tax_template = item_tax_template
		item.gst_treatment = "Taxable"

		owned = flt(item.custom_company_owned_amount)
		supplied = flt(item.custom_customer_supplied_amount)
		taxable_value = owned + supplied

		if self.tax_category == "In-State":
			cgst_amount = round(
				owned * fg_rate / 2 / 100 + supplied * sc_rate / 2 / 100, 2
			)
			item.cgst_amount = cgst_amount
			item.sgst_amount = cgst_amount
			item.igst_amount = 0.0
			item.cgst_rate = (
				round(cgst_amount / taxable_value * 100, 4) if taxable_value else 0.0
			)
			item.sgst_rate = item.cgst_rate
			item.igst_rate = 0.0
		else:
			igst_amount = round(owned * fg_rate / 100 + supplied * sc_rate / 100, 2)
			item.igst_amount = igst_amount
			item.cgst_amount = 0.0
			item.sgst_amount = 0.0
			item.cgst_rate = 0.0
			item.sgst_rate = 0.0
			item.igst_rate = (
				round(igst_amount / taxable_value * 100, 4) if taxable_value else 0.0
			)


def add_hybrid_outwork_row(self):
	"""
	Hybrid: each real row's amount is currently owned + supplied combined
	(see the custom_company_owned_amount / custom_customer_supplied_amount
	split computed in _update_bom_totals). Move the supplied portion out of
	every row and into a single aggregated HYBRID_Outwork_ITEM row,
	so each row ends up taxed at one clean rate instead of a blended one —
	real rows at the Outright rate, this row at the Outwork
	rate (the item itself carries 5% Item Tax Templates).
	"""
	if self.sales_type != "Hybrid":
		return

	ctx = _get_bom_context(self)
	_prec = int(ctx.precision or 2)

	fg_template = SALES_TYPE_ITEM_TAX_TEMPLATE["Outright"].get(self.company)
	sc_template = SALES_TYPE_ITEM_TAX_TEMPLATE["Outwork"].get(self.company)

	total_supplied = 0.0
	for row in self.items:
		# Every remaining row is owned-only after the split below, so it
		# always gets the Outright (3%) template.
		if fg_template:
			row.item_tax_template = fg_template

		supplied = flt(row.custom_customer_supplied_amount)
		if not supplied:
			continue
		row.amount = round(flt(row.amount) - supplied, _prec)
		row.rate = row.amount
		row.custom_customer_supplied_amount = 0
		total_supplied += supplied

	if total_supplied:
		gst_hsn_code = frappe.db.get_value("Item", HYBRID_OUTWORK_ITEM, "gst_hsn_code")
		self.append(
			"items",
			{
				"item_code": HYBRID_OUTWORK_ITEM,
				"item_name": HYBRID_OUTWORK_ITEM,
				"description": HYBRID_OUTWORK_ITEM,
				"qty": 1,
				"uom": "Nos",
				"conversion_factor": 1,
				"rate": round(total_supplied, _prec),
				"amount": round(total_supplied, _prec),
				"gst_hsn_code": gst_hsn_code,
				"item_tax_template": sc_template,
				"custom_is_subcontracting_charge_row": 1,
			},
		)

	self.total = round(sum(flt(item.amount) for item in self.items), _prec)


def clear_hybrid_header_tax_rate(self, method=None):
	"""
	Hybrid mixes two rates (3% owned + 5% supplied) in one order, so unlike
	Outright / Outwork there's no single correct number for
	sync_header_tax_rate() to put on the header row. Every row already
	carries its own item_tax_template (set in add_hybrid_outwork_row),
	which is what actually drives the computed tax_amount — so the header
	row's own rate is just as cosmetically unused here as it is there.
	Rather than leave the Sales Taxes and Charges Template's generic
	nominal rate (e.g. 9%) showing — which asserts a specific number
	that's actually wrong for both halves of the order — clear it to 0
	instead of picking either one. The correct per-rate detail still shows
	in the GST breakup table.

	Hooked on before_save (not before_validate): the `taxes` table isn't
	populated from the template yet during before_validate on a brand-new
	order — it only exists once core's tax calculation has run as part of
	validate(). Running this before_save (after that, and after India
	Compliance's own before_save hook, since this app is last in
	apps.txt) guarantees there's something to clear on every save,
	first save included.
	"""
	if self.sales_type != "Hybrid":
		return

	for row in self.taxes:
		if row.gst_tax_type:
			row.rate = 0


def set_sales_type_tax_template(self):
	"""
	Outright / Outwork (non-Hybrid): set each row's
	item_tax_template from sales_type + company, same as
	add_hybrid_outwork_row() does for Hybrid rows. Without this,
	item_tax_template stays blank and India Compliance silently falls back
	to the header Sales Taxes and Charges Template's own flat nominal rate
	(e.g. 9%+9%) instead of the correct 3%/5% — confirmed against several
	live Sales Orders where this was wrong.
	"""
	if self.sales_type not in ("Outright", "Outwork"):
		return

	template = SALES_TYPE_ITEM_TAX_TEMPLATE[self.sales_type].get(self.company)
	if not template:
		return

	for row in self.items:
		if row.item_code:
			row.item_tax_template = template

	sync_header_tax_rate(self, template)


def sync_header_tax_rate(self, template):
	"""
	Outright / Outwork: the header Sales Taxes and Charges
	Template row carries a generic nominal rate (e.g. 9%) that has nothing
	to do with jewellery GST — the real 3%/5% comes entirely from each
	item's item_tax_template (set above), which already drives the actual
	computed tax_amount regardless of what the header row's own rate says.
	That leaves the header showing "9%" next to a correctly-computed
	3%/5% amount, which reads as wrong even though the money is right.

	Cosmetic-only: overwrite the header row's displayed rate to match the
	same Item Tax Template already driving the real calculation, so the
	number on screen can never drift from the number being charged. Only
	safe here because these sales types have exactly one rate for the
	whole order — Hybrid mixes two rates and needs the header row's rate
	to stay as-is (see _set_hybrid_gst_details / the GST breakup table).
	"""
	if not self.taxes:
		return

	rate_by_account = {}
	for d in frappe.get_all(
		"Item Tax Template Detail",
		filters={"parent": template},
		fields=["tax_type", "tax_rate"],
	):
		tax_type = d.tax_type or ""
		rate = flt(d.tax_rate)
		if "RCM" in tax_type:
			# Sales Taxes and Charges encodes the RCM deduction as a
			# negative rate directly on the row (no add_deduct_tax flag,
			# unlike the purchase side) -- the item's own Item Tax
			# Template only stores the positive magnitude, so negate it
			# here; otherwise an RCM row would flip from a correct
			# negative (deduct) rate to a wrong positive (add) one.
			rate = -abs(rate)
		rate_by_account[tax_type] = rate

	for row in self.taxes:
		if row.account_head in rate_by_account:
			row.rate = rate_by_account[row.account_head]


CHUNK_SIZE = 10
ENQUEUE_THRESHOLD = 10


_gold_rate_cache = {}
_company_ctx_cache = {}  # (company, key)            → cctx
_making_charge_cache = {}  # (customer, metal_type, setting_type, gold_rate, touch) → (mc_name, sub_info, threshold)
_metal_purity_cache = {}  # (customer, metal_type, metal_touch) → metal_purity
_ccp_cache = {}  # customer → ccp_doc | None
_gemstone_pl_cache = {}  # customer → price_list_type
_data_migration_cache = {}  # singleton "Data Migration in KGGK" doc — same record every call


def _get_data_migration_settings():
	if "doc" not in _data_migration_cache:
		_data_migration_cache["doc"] = frappe.get_single("Data Migration in KGGK")
	return _data_migration_cache["doc"]


def _clear_caches():
	_company_ctx_cache.clear()
	_making_charge_cache.clear()
	_metal_purity_cache.clear()
	_ccp_cache.clear()
	_gemstone_pl_cache.clear()
	_data_migration_cache.clear()


def _get_bom_context(self):
	gold_gst_rate = frappe.db.get_single_value("Jewellery Settings", "gold_gst_rate")
	(
		customer_group,
		precision,
		metal_precision,
		stone_precision,
		precision_for_net_weight,
		precision_for_gross_weight,
	) = frappe.db.get_value(
		"Customer",
		self.customer,
		[
			"customer_group",
			"custom_precision_variable",
			"custom_precision_for_metal",
			"custom_precision_for_stone",
			"custom_precision_for_net_weight",
			"custom_precision_for_gross_weight",
		],
	)
	# A ticked "(2 Digit)" box forces 2, matching the Customer's "Consider 2 Digit for ..."
	# that the form copies into it.
	if self.get("custom_precision"):
		metal_precision = 2
	# Diamond covers diamonds and gemstones; Gemstone overrides gemstones alone.
	gemstone_precision = stone_precision
	if self.get("custom_precision_for_stone"):
		stone_precision = 2
		gemstone_precision = 2
	if self.get("custom_precision_for_gemstone"):
		gemstone_precision = 2
	return frappe._dict(
		gold_gst_rate=gold_gst_rate,
		customer_group=customer_group,
		precision=precision,
		metal_precision=metal_precision or 3,
		stone_precision=stone_precision or 3,
		gemstone_precision=gemstone_precision or 3,
		precision_for_net_weight=precision_for_net_weight or 3,
		precision_for_gross_weight=precision_for_gross_weight or 3,
	)


def _get_company_context(self, row, ctx):
	"""
	Cached version — most rows on the same SO share identical company context.
	KG GK  : keyed by serial_no (each serial has its own manufacturing chain)
	Gurukrupa internal : keyed by custom_parent_sales_order (same for whole SO)
	everything else    : nothing is queried, return empty dict immediately
	"""
	if self.company == "KG GK Jewellers Private Limited":
		cache_key = ("KGGK", row.serial_no)
	elif (
		self.company == "Gurukrupa Export Private Limited"
		and ctx.customer_group == "Internal"
	):
		cache_key = ("GEPL", self.custom_parent_sales_order)
	else:
		# No DB work needed — skip cache overhead
		return frappe._dict(
			reference_customer=None,
			billing_currency=None,
			exchange_rate=None,
			reference_customer_c2c=None,
		)

	if cache_key not in _company_ctx_cache:
		cctx = frappe._dict(
			reference_customer=None,
			billing_currency=None,
			exchange_rate=None,
			reference_customer_c2c=None,
		)

		if self.company == "KG GK Jewellers Private Limited":
			creation_no = frappe.get_value("Serial No", row.serial_no, "reference_name")
			serial_no_creator = frappe.get_value(
				"Stock Entry", creation_no, "custom_serial_number_creator"
			)
			snc = frappe.get_value(
				"Serial Number Creator", serial_no_creator, "parent_manufacturing_order"
			)
			ref_customer = frappe.get_value(
				"Parent Manufacturing Order", snc, "ref_customer"
			)
			if not ref_customer:
				sales_order = frappe.get_value(
					"Parent Manufacturing Order", snc, "sales_order"
				)
				ref_customer = frappe.db.get_value(
					"Sales Order", sales_order, "ref_customer"
				)
			exchange_rate = frappe.db.sql(
				"""SELECT exchange_rate FROM `tabCurrency Exchange`
                   WHERE for_selling = 1 ORDER BY modified DESC LIMIT 1""",
				pluck="exchange_rate",
			)
			cctx.reference_customer = ref_customer
			cctx.exchange_rate = exchange_rate[0] if exchange_rate else None
			cctx.billing_currency = frappe.get_value(
				"Customer", ref_customer, "default_currency"
			)

		elif (
			self.company == "Gurukrupa Export Private Limited"
			and ctx.customer_group == "Internal"
		):
			cctx.reference_customer_c2c = frappe.get_value(
				"Sales Order", self.custom_parent_sales_order, "customer"
			)

		_company_ctx_cache[cache_key] = cctx

	cctx = _company_ctx_cache[cache_key]
	if self.company == "KG GK Jewellers Private Limited":
		row.ref_customer = cctx.reference_customer

	return cctx


def _get_making_charge(self, doc, touch, ctx, cctx):
	"""
	Cached — keyed by subcategory too so different BOM types
	don't share each other's making charge rows.
	"""
	# if self.company == "KG GK Jewellers Private Limited":
	#     effective_customer = cctx.reference_customer
	#     # frappe.throw(f"{effective_customer}")
	# elif self.company == "Gurukrupa Export Private Limited" and ctx.customer_group == "Internal":
	#     effective_customer = cctx.reference_customer_c2c
	# else:
	effective_customer = self.customer

	# ← FIX: include item_subcategory in cache key
	cache_key = (
		effective_customer,
		doc.metal_type,
		doc.setting_type,
		self.gold_rate_with_gst,
		touch,
		doc.item_subcategory,  # ← added
	)
	_dmk = _get_data_migration_settings()
	from_site = _dmk.from_site_1
	api_key = _dmk.api_key
	# raise_exception=False: no secret stored must read as empty, as before, not abort the save.
	api_secret = _dmk.get_password("api_secret", raise_exception=False)

	use_api = bool(from_site)

	if cache_key not in _making_charge_cache:
		if use_api:
			url = f"{from_site}/api/method/gke_customization.gke_order_forms.doc_events.item.get_making_charge"
			headers = {"Authorization": f"token {api_key}:{api_secret}"}
			data = {
				"customer": effective_customer,
				"metal_type": doc.metal_type,
				"setting_type": doc.setting_type,
				"gold_rate": self.gold_rate_with_gst,
				"metal_touch": touch,
				"subcategory": doc.item_subcategory,
			}
			try:
				response = requests.post(
					url,
					headers=headers,
					json=data,
					timeout=30,
				)

				response.raise_for_status()
				response = response.json()

			except requests.exceptions.RequestException as e:
				frappe.throw(f"Failed to fetch Making Charge: {e}")
			if not response or not response.get("message"):
				if not is_demo_customer(effective_customer):
					frappe.throw(
						f"Unable to fetch Making Charge for Customer: {effective_customer}"
					)
				# Demo/zero-price customer: no making charge.
				response = {"message": frappe._dict()}
			sub_info = response["message"]
			mc_name = sub_info.get("parent")
			threshold = sub_info.get("rate_per_gm_threshold") or 2
			diamond_pcs = doc.total_diamond_pcs or 0
		else:
			filters = {
				"customer": effective_customer,
				"metal_type": doc.metal_type,
				"setting_type": doc.setting_type,
				"from_gold_rate": ["<=", self.gold_rate_with_gst],
				"to_gold_rate": [">=", self.gold_rate_with_gst],
				"metal_touch": touch,
			}
			mc = frappe.get_all(
				"Making Charge Price", filters=filters, fields=["name"], limit=1
			)
			if not mc:
				if not is_demo_customer(effective_customer):
					frappe.throw(
						f"Create a valid Making Charge Price for Customer: {effective_customer}, "
						f"Metal Type: {touch}, Setting Type: {doc.setting_type}"
					)
				# Demo/zero-price customer: no Making Charge Price, so every making rate is 0.
				_making_charge_cache[cache_key] = (None, frappe._dict(), 2)
				return _making_charge_cache[cache_key]

			mc_name = mc[0]["name"]

			# Fetch ALL subcategory rows for this mc_name upfront
			all_sub_rows = frappe.db.get_all(
				"Making Charge Price Item Subcategory",
				filters={"parent": mc_name},
				fields=[
					"subcategory",
					"rate_per_gm",
					"rate_per_pc",
					"supplier_fg_purchase_rate",
					"wastage",
					"wastage_per_pcs",
					"subcontracting_rate",
					"Subcontracting_wastage",
					"rate_per_gm_threshold",
					"to_diamond",
					"from_diamond",
				],
			)

			# Filter to this BOM's subcategory
			sub_rows = [
				r for r in all_sub_rows if r.subcategory == doc.item_subcategory
			]

			if not sub_rows and is_demo_customer(effective_customer):
				# Demo/zero-price customer: no row for this subcategory, so no making charge.
				sub_rows = [frappe._dict()]

			if not sub_rows:
				frappe.throw(
					f"No Making Charge Price subcategory row found for subcategory: "
					f'"{doc.item_subcategory}" in Making Charge Price: {mc_name}'
				)

			sub_info = sub_rows[0]
			threshold = sub_info.get("rate_per_gm_threshold") or 2

			diamond_pcs = doc.total_diamond_pcs or 0
		if doc.metal_and_finding_weight < threshold:
			if sub_info.get("from_diamond") and int(
				sub_info.get("from_diamond")
			) <= int(diamond_pcs) <= int(sub_info.get("to_diamond")):
				pass
		_making_charge_cache[cache_key] = (mc_name, sub_info, threshold)
	# frappe.throw(str(_making_charge_cache[cache_key]))
	return _making_charge_cache[cache_key]


def _get_metal_purity(customer, metal_type, metal_touch):
	key = (customer, metal_type, metal_touch)

	if key not in _metal_purity_cache:
		_metal_purity_cache[key] = frappe.db.get_value(
			"Metal Criteria",
			{"parent": customer, "metal_type": metal_type, "metal_touch": metal_touch},
			"metal_purity",
		)
	return _metal_purity_cache[key]


def _get_calculated_gold_rate(
	customer, metal_type, metal_touch, gold_rate_with_gst, gold_gst_rate
):
	key = (customer, metal_type, metal_touch, gold_rate_with_gst, gold_gst_rate)
	if key not in _gold_rate_cache:
		purity = _get_metal_purity(customer, metal_type, metal_touch)
		if not purity and is_demo_customer(customer):
			# Demo customer without Metal Criteria: the piece carries no value anyway.
			_gold_rate_cache[key] = 0
		else:
			_gold_rate_cache[key] = (float(purity) * gold_rate_with_gst) / (
				100 + int(gold_gst_rate)
			)
	return _gold_rate_cache[key]


def get_stock_entry_additional_cost(self, doc):
	creation_docname = getattr(doc, "custom_creation_docname", None)
	if not creation_docname:
		return 0

	stock_entry = frappe.db.get_value(
		"Stock Entry",
		{"custom_serial_number_creator": creation_docname},
		["name", "total_additional_costs"],
		as_dict=True,
	)

	return stock_entry.total_additional_costs if stock_entry else 0


def _outwork_metal_wastage_rate(doc, mc_name, sub_info):
	"""Outwork customer-item metal wastage rate (fraction) from Making Charge Price.

	BOM with a Chains finding: Finding Subcategory row for that finding type.
	Otherwise: the BOM item-subcategory row (sub_info). Uses `wastage` (percent).
	"""
	chain = next(
		(f for f in doc.get("finding_detail", []) if f.finding_category == "Chains"),
		None,
	)
	if chain:
		row = next(
			(
				r
				for r in _get_all_finding_sub_rows(mc_name)
				if r.subcategory == chain.finding_type
			),
			None,
		)
		return flt(row.get("wastage")) / 100.0 if row else 0
	return flt((sub_info or {}).get("wastage")) / 100.0


def _process_metal_detail1(self, doc, ctx, cctx):
	doc.flags.metal_charged_per_pc = False
	if not hasattr(doc, "metal_detail"):
		return
	metal_prec = int(ctx.metal_precision or 3)

	# operational_cost = get_stock_entry_additional_cost(self, doc)
	for s in doc.metal_detail:
		customer_metal_purity = _metal_purity_cache.get(
			(self.customer, s.metal_type, s.metal_touch)
		)
		s.quantity = round(s.quantity, metal_prec)

		if (
			self.company == "Gurukrupa Export Private Limited"
			and ctx.customer_group == "Internal"
		):
			mc_name, sub_info, threshold = _get_making_charge(
				self, doc, s.metal_touch, ctx, cctx
			)
			# frappe.throw(str(sub_info))

			if s.is_customer_item:
				s.rate = 0
				# s.making_rate = operational_cost / total_weight
				s.making_rate = sub_info.get("rate_per_gm", 0)
				s.wastage_rate = 0
				s.wastage_amount = 0
				if self.sales_type == "Outwork":
					s.wastage_rate = _outwork_metal_wastage_rate(doc, mc_name, sub_info)
			else:
				s.rate = round(s.se_rate, 2)
				s.wastage_rate = 0
				# s.making_rate = operational_cost / total_weight
				s.making_rate = sub_info.get("rate_per_gm", 0)
				frappe.msgprint(f"{s.making_rate}")
				s.wastage_amount = 0
				s.customer_metal_purity = customer_metal_purity
			s.amount = round(s.rate * s.quantity, 2)
			s.making_amount = round(s.making_rate * s.quantity, 2)

		elif (
			self.company == "KG GK Jewellers Private Limited"
			and ctx.customer_group == "Internal"
		):
			mc_name, sub_info, threshold = _get_making_charge(
				self, doc, s.metal_touch, ctx, cctx
			)
			# frappe.throw(str(sub_info))
			calculated_gold_rate = _get_calculated_gold_rate(
				self.customer,
				s.metal_type,
				s.metal_touch,
				self.gold_rate_with_gst,
				ctx.gold_gst_rate,
			)
			if s.is_customer_item:
				s.rate = 0
				s.amount = 0
				# s.making_rate=operational_cost/total_weight
				s.making_rate = sub_info.get("rate_per_gm", 0)
				s.making_amount = round(s.making_rate * s.quantity, 2)
				s.wastage_rate = 0
				s.wastage_amount = 0
				if self.sales_type == "Outwork":
					s.wastage_rate = _outwork_metal_wastage_rate(doc, mc_name, sub_info)
				s.fg_purchase_rate = 0
				s.fg_purchase_amount = 0
			else:
				if cctx.billing_currency == "USD":
					s.se_rate = s.se_rate * cctx.exchange_rate
					# s.making_rate=(operational_cost/total_weight)*cctx.exchange_rate
					s.making_rate = sub_info.get("rate_per_gm", 0) * cctx.exchange_rate
				else:
					# s.making_rate=operational_cost/total_weight
					s.making_rate = sub_info.get("rate_per_gm", 0)

				# s.rate           = s.se_rate
				s.rate = round(calculated_gold_rate, 2)
				s.wastage_rate = 0
				s.wastage_amount = 0
				s.making_amount = round(s.making_rate * s.quantity, 2)
			s.amount = round(s.rate * s.quantity, 2)

		else:
			mc_name, sub_info, threshold = _get_making_charge(
				self, doc, s.metal_touch, ctx, cctx
			)
			# frappe.throw(str(sub_info))
			calculated_gold_rate = _get_calculated_gold_rate(
				self.customer,
				s.metal_type,
				s.metal_touch,
				self.gold_rate_with_gst,
				ctx.gold_gst_rate,
			)

			# Metal row: the master's threshold < this row's own weight -> Rate per pc (flat),
			# otherwise Rate per gm x weight. See making_rate_rule.
			use_rate_per_pc = metal_uses_rate_per_pc(
				s.quantity, sub_info.get("rate_per_gm_threshold")
			)
			if use_rate_per_pc:
				making_rate = sub_info.get("rate_per_pc", 0)
				wastage_rate_value = sub_info.get("wastage_per_pcs", 0) / 100.0
			else:
				making_rate = sub_info.get("rate_per_gm", 0)
				wastage_rate_value = sub_info.get("wastage", 0) / 100.0

			if s.is_customer_item:
				s.rate = 0
				s.amount = 0
				s.making_rate = sub_info.get("subcontracting_rate", 0)
				s.making_amount = s.making_rate * s.quantity
				if self.sales_type == "Outwork":
					s.wastage_rate = _outwork_metal_wastage_rate(doc, mc_name, sub_info)
					s.wastage_amount = s.wastage_rate * s.amount
			else:
				wastage = (
					sub_info.get("subcontracting_wastage", 0) / 100.0
					if getattr(doc, "is_customer_item", False)
					else wastage_rate_value
				)
				s.customer_metal_purity = customer_metal_purity
				s.rate = round(calculated_gold_rate, 2)
				s.amount = round(s.rate * s.quantity, 2)
				s.making_rate = making_rate
				s.making_amount = (
					s.making_rate if use_rate_per_pc else s.making_rate * s.quantity
				)
				if use_rate_per_pc:
					doc.flags.metal_charged_per_pc = True
					doc.flags.metal_rate_per_pc = making_rate
				s.wastage_rate = wastage
				s.wastage_amount = (
					s.wastage_rate * s.amount
					if self.customer != "TNCU0101"
					else s.wastage_rate * s.quantity * self.gold_rate
				)
				# frappe.throw(str(s.making_rate))

	doc.total_metal_amount = sum(flt(r.amount) for r in doc.get("metal_detail", []))
	doc.total_wastage_amount = sum(
		flt(r.wastage_amount) for r in doc.get("metal_detail", [])
	)
	# frappe.msgprint(f"it7t6{doc.total_wastage_amount},{sum(flt(r.wastage_amount) for r in doc.get("finding_detail",   []))}")
	doc.total_making_amount = sum(
		flt(r.making_amount) for r in doc.get("metal_detail", [])
	)


_finding_sub_cache = {}


def _get_all_finding_sub_rows(mc_name):
	if mc_name not in _finding_sub_cache:
		_finding_sub_cache[mc_name] = frappe.db.get_all(
			"Making Charge Price Finding Subcategory",
			filters={"parent": mc_name},
			fields=[
				"subcategory",
				"rate_per_gm",
				"rate_per_pc",
				"wastage",
				"wastage_per_pcs",
				"supplier_fg_purchase_rate",
				"subcontracting_rate",
				"subcontracting_wastage",
			],
		)
	return _finding_sub_cache[mc_name]


def _get_finding_sub_info(mc_name, finding_type, doc):
	"""
	Returns find_data for a given finding_type, using the
	fetch-all cache. Falls back to item_subcategory rows
	(also from cache) if no direct match.
	"""
	if not mc_name:
		# Only a demo/zero-price customer gets here without a Making Charge Price
		# (see _get_making_charge): no finding making charge either.
		return frappe._dict()

	_dmk = _get_data_migration_settings()
	from_site = _dmk.from_site_1
	api_key = _dmk.api_key
	# raise_exception=False: no secret stored must read as empty, as before, not abort the save.
	api_secret = _dmk.get_password("api_secret", raise_exception=False)
	use_api = bool(from_site)
	if use_api:
		url = f"{from_site}/api/method/gke_customization.gke_order_forms.doc_events.item.get_finding_charge"
		headers = {"Authorization": f"token {api_key}:{api_secret}"}
		data = {"parent": mc_name, "subcategory": finding_type}
		response = requests.post(url=url, headers=headers, data=data)
		result = response.json()
		find_data = result.get("message") if response else None
		if find_data:
			return find_data

		else:
			url = f"{from_site}/api/method/gke_customization.gke_order_forms.doc_events.item.get_making_charge_price"
			headers = {"Authorization": f"token {api_key}:{api_secret}"}
			payload = {"parent": mc_name, "subcategory": doc.item_subcategory}
			response = requests.post(url, headers=headers, data=payload)
			result = response.json()
			find_data = result.get("message") if response else None
			# frappe.throw(str(find_data))
		f_threshold = find_data.get("rate_per_gm_threshold") or 2
		diamond_pcs = doc.total_diamond_pcs or 0

		return find_data
	else:
		all_finding_rows = _get_all_finding_sub_rows(mc_name)

		# Try direct match by finding_type (subcategory)
		match = next(
			(r for r in all_finding_rows if r.subcategory == finding_type), None
		)
		if match:
			return match

		# Fall back: use item_subcategory rows from Making Charge Price Item Subcategory
		# (already fetched & cached inside _get_making_charge via all_sub_rows)
		# Re-fetch from DB only if not already in the making charge cache path.
		all_item_sub = frappe.db.get_all(
			"Making Charge Price Item Subcategory",
			filters={"parent": mc_name},
			fields=[
				"subcategory",
				"rate_per_gm",
				"rate_per_pc",
				"supplier_fg_purchase_rate",
				"wastage",
				"wastage_per_pcs",
				"subcontracting_rate",
				"subcontracting_wastage",
				"name",
				"to_diamond",
				"from_diamond",
				"rate_per_gm_threshold",
			],
		)
		sub_rows = [r for r in all_item_sub if r.subcategory == doc.item_subcategory]
		find_data = sub_rows[0] if sub_rows else frappe._dict()
		f_threshold = find_data.get("rate_per_gm_threshold") or 2
		diamond_pcs = doc.total_diamond_pcs or 0

		if doc.metal_and_finding_weight < f_threshold:
			for sf_row in sub_rows:
				if sf_row.from_diamond and (
					int(sf_row.from_diamond)
					<= int(diamond_pcs)
					<= int(sf_row.to_diamond)
				):
					find_data = sf_row
					break

		return find_data


def _outwork_finding_making_rate(f, mc_name, sub_info):
	"""Outwork customer-item finding making rate from Making Charge Price.

	Chains: Finding Subcategory row matching the finding type -> subcontracting_rate
	(0 if no row). Others: the BOM item-subcategory row -> rate_per_gm.
	"""
	if f.finding_category == "Chains":
		row = next(
			(
				r
				for r in _get_all_finding_sub_rows(mc_name)
				if r.subcategory == f.finding_type
			),
			None,
		)
		return flt(row.get("subcontracting_rate")) if row else 0
	return flt((sub_info or {}).get("rate_per_gm"))


def _process_finding_detail1(self, doc, ctx, cctx):
	if not hasattr(doc, "finding_detail") or not doc.finding_detail:
		doc.total_finding_amount = 0
		return

	finding_cache = {}  # local per-BOM-doc: finding_type → find_data
	f_metal_prec = int(ctx.metal_precision or 3)

	for f in doc.finding_detail:
		# frappe.msgprint("jhgh")
		customer_metal_purity = _metal_purity_cache.get(
			(self.customer, f.metal_type, f.metal_touch)
		)

		f.customer_metal_purity = customer_metal_purity
		mc_name, sub_info, threshold = _get_making_charge(
			self, doc, f.metal_touch, ctx, cctx
		)

		finding_type = f.finding_type
		if finding_type not in finding_cache:
			finding_cache[finding_type] = _get_finding_sub_info(
				mc_name, finding_type, doc
			)

		find_data = finding_cache[finding_type]

		f.customer_metal_purity = customer_metal_purity
		f.quantity = round(f.quantity, f_metal_prec)

		# if f.is_customer_item:
		# 	f.rate = 0
		# 	f.amount = 0
		# 	f.making_rate    = find_data.get("subcontracting_rate")
		# 	f.wastage_rate = 0
		# 	f.wastage_amount = 0
		# 	f.making_amount = round(f.making_rate * f.quantity, 2)

		if (
			self.company == "Gurukrupa Export Private Limited"
			and ctx.customer_group == "Internal"
		):
			if f.is_customer_item:
				f.rate = 0
				f.amount = 0
				f.making_rate = flt(find_data.get("rate_per_gm"))
				if self.sales_type == "Outwork":
					f.making_rate = _outwork_finding_making_rate(f, mc_name, sub_info)
				if self.sales_type == "Hybrid" and f.finding_category == "Chains":
					f.making_rate = 0
				f.wastage_rate = 0
				f.wastage_amount = 0
				f.making_amount = round(f.making_rate * f.quantity, 2)
			#  f.rate           = round(calculated_gold_rate, 2)
			else:
				f.rate = round(f.se_rate, 2)
				f.amount = round(f.rate * f.quantity, 2)
				# f.making_rate    = 550 if f.finding_category != 'Chains' else 200
				# f.making_rate = operational_cost / total_weight
				f.making_rate = flt(find_data.get("rate_per_gm"))
				f.wastage_rate = 0
				f.wastage_amount = 0
				f.making_amount = round(f.making_rate * f.quantity, 2)

		elif (
			self.company == "KG GK Jewellers Private Limited"
			and ctx.customer_group == "Internal"
		):
			mc_name, sub_info, threshold = _get_making_charge(
				self, doc, f.metal_touch, ctx, cctx
			)

			finding_type = f.finding_type
			if finding_type not in finding_cache:
				finding_cache[finding_type] = _get_finding_sub_info(
					mc_name, finding_type, doc
				)

			find_data = finding_cache[finding_type]
			if f.is_customer_item:
				f.rate = 0
				f.amount = 0
				# f.making_rate=operational_cost/total_weight
				f.making_rate = flt(find_data.get("rate_per_gm"))
				if self.sales_type == "Outwork":
					f.making_rate = _outwork_finding_making_rate(f, mc_name, sub_info)
				if self.sales_type == "Hybrid" and f.finding_category == "Chains":
					f.making_rate = 0
				f.making_amount = round(f.making_rate * f.quantity, 2)
				f.wastage_rate = 0
				f.wastage_amount = 0
				f.fg_purchase_rate = 0
				f.fg_purchase_amount = 0
			else:
				if cctx.billing_currency == "USD":
					f.se_rate = f.se_rate * cctx.exchange_rate
				else:
					# f.making_rate = operational_cost / total_weight
					f.making_rate = find_data.get("rate_per_gm", 0)

				calculated_gold_rate = _get_calculated_gold_rate(
					self.customer,
					f.metal_type,
					f.metal_touch,
					self.gold_rate_with_gst,
					ctx.gold_gst_rate,
				)
				f.rate = round(calculated_gold_rate, 2)
				# f.rate = round(f.se_rate, 2)
				f.amount = round(f.rate * f.quantity, 2)
				f.wastage_rate = 0
				f.wastage_amount = 0
				f.making_amount = round(f.making_rate * f.quantity, 2)
				f.fg_purchase_rate = 0
				f.fg_purchase_amount = 0

		else:
			mc_name, sub_info, threshold = _get_making_charge(
				self, doc, f.metal_touch, ctx, cctx
			)

			finding_type = f.finding_type
			if finding_type not in finding_cache:
				finding_cache[finding_type] = _get_finding_sub_info(
					mc_name, finding_type, doc
				)

			find_data = finding_cache[finding_type]

			calculated_gold_rate = _get_calculated_gold_rate(
				self.customer,
				f.metal_type,
				f.metal_touch,
				self.gold_rate_with_gst,
				ctx.gold_gst_rate,
			)
			if f.is_customer_item:
				f.rate = 0
				f.amount = 0
				f.making_rate = flt(find_data.get("rate_per_gm"))
				if self.sales_type == "Outwork":
					f.making_rate = _outwork_finding_making_rate(f, mc_name, sub_info)
				if self.sales_type == "Hybrid" and f.finding_category == "Chains":
					f.making_rate = 0
				f.wastage_rate = 0
				f.wastage_amount = 0
				f.making_amount = round(f.making_rate * f.quantity, 2)
			else:
				f.rate = round(calculated_gold_rate, 2)
				f.amount = round(f.rate * f.quantity, 2)
				finding_weight = getattr(doc, "metal_and_finding_weight", None)
				if finding_weight is not None and finding_weight < threshold:
					making_rate = find_data.get("rate_per_pc", 0)
					wastage_rate = find_data.get("wastage_per_pcs", 0) / 100.0
					f.making_amount = making_rate
				else:
					making_rate = find_data.get("rate_per_gm", 0)
					wastage_rate = find_data.get("wastage", 0) / 100.0
					f.making_amount = making_rate * f.quantity
				f.making_rate = making_rate
				# frappe.msgprint(f"kjh{f.making_amount}")
				f.wastage_rate = wastage_rate
				f.wastage_amount = (
					f.wastage_rate * f.amount
					if self.customer != "TNCU0101"
					else f.wastage_rate * f.quantity * self.gold_rate
				)

	# Charged per piece, a finding shows the same rate as the metal but adds nothing:
	# the piece is charged once, on the metal row.
	if doc.flags.metal_charged_per_pc:
		for f in doc.finding_detail:
			# A customer's finding keeps its own rate: validate_item_dharm bills rate x weight.
			if f.is_customer_item:
				continue
			f.making_rate = doc.flags.metal_rate_per_pc
			f.making_amount = 0

	doc.total_finding_amount = sum(flt(r.amount) for r in doc.get("finding_detail", []))

	doc.total_finding_making_amount = sum(
		flt(r.making_amount) for r in doc.get("finding_detail", [])
	)
	doc.total_finding_wastage_amount = sum(
		flt(r.wastage_amount) for r in doc.get("finding_detail", [])
	)


# Condition if  Data Migration in KGGK doc from site and to site is there
def _process_gemstone_detail(self, doc, ctx, cctx):
	if not hasattr(doc, "gemstone_detail"):
		return

	if self.customer not in _gemstone_pl_cache:
		_gemstone_pl_cache[self.customer] = frappe.db.get_value(
			"Customer", self.customer, "custom_gemstone_price_list_type"
		)
	gemstone_price_list_customer = _gemstone_pl_cache[self.customer]

	_dmk = _get_data_migration_settings()
	from_site = _dmk.from_site_1
	api_key = _dmk.api_key
	# raise_exception=False: no secret stored must read as empty, as before, not abort the save.
	api_secret = _dmk.get_password("api_secret", raise_exception=False)
	use_api = bool(from_site)

	HEADERS = {"Authorization": f"token {api_key}:{api_secret}"}

	gemstone_prec = int(ctx.gemstone_precision or 3)
	for gem in doc.gemstone_detail:
		gem.quantity = round(gem.quantity, gemstone_prec)

		if (
			self.company == "Gurukrupa Export Private Limited"
			and ctx.customer_group == "Internal"
		):
			gem.total_gemstone_rate = round(gem.se_rate, 2)

			gem.gemstone_rate_for_specified_quantity = round(
				float(gem.total_gemstone_rate) / 100 * float(gem.quantity), 2
			)

		elif (
			self.company == "KG GK Jewellers Private Limited"
			and ctx.customer_group == "Internal"
		):
			if gem.is_customer_item:
				gem.total_gemstone_rate = 0
				gem.fg_purchase_rate = 0
				gem.gemstone_rate_for_specified_quantity = 0
				gem.fg_purchase_amount = 0
				gem.se_rate = 0

			else:
				gem.total_gemstone_rate = round(
					gem.se_rate * cctx.exchange_rate
					if cctx.billing_currency == "USD"
					else gem.se_rate,
					2,
				)
				gem.gemstone_rate_for_specified_quantity = round(
					float(gem.total_gemstone_rate) * float(gem.quantity)
					if gem.per_pc_or_per_carat == "Per Carat"
					else float(gem.total_gemstone_rate) * float(gem.pcs),
					2,
				)
				# gem.total_gemstone_rate = 0
				gem.fg_purchase_rate = 0
				gem.fg_purchase_amount = 0

		# ---------------- Fixed ----------------
		elif gemstone_price_list_customer == "Fixed" and ctx.customer_group != "Retail":
			if use_api:
				response = requests.post(
					url=f"{from_site}/api/method/gke_customization.gke_order_forms.doc_events.item.get_fixed_retail_rate",
					headers=HEADERS,
					data={
						"customer": self.customer,
						"price_list_type": gemstone_price_list_customer,
						"per_pc_or_per_carat": gem.get("per_pc_or_per_carat"),
						"cut_or_cab": gem.get("cut_or_cab"),
						"gemstone_type": gem.get("gemstone_type"),
						"stone_shape": gem.get("stone_shape"),
						"gemstone_grade": gem.get("gemstone_grade"),
					},
				)
				gpc = response.json().get("message", {})
			else:
				gpc = frappe.get_all(
					"Gemstone Price List",
					filters={
						"customer": self.customer,
						"price_list_type": gemstone_price_list_customer,
						"per_pc_or_per_carat": gem.get("per_pc_or_per_carat"),
						"cut_or_cab": gem.get("cut_or_cab"),
						"gemstone_type": gem.get("gemstone_type"),
						"stone_shape": gem.get("stone_shape"),
						"gemstone_grade": gem.get("gemstone_grade"),
					},
					fields=[
						"name",
						"price_list_type",
						"rate",
						"handling_rate",
						"outwork_handling_charges_rate",
					],
				)
			if not gpc:
				gem.gemstone_rate_for_specified_quantity = 0
				gem.total_gemstone_rate = 0
				frappe.msgprint(
					f'No Gemstone Price List found: {gem.get("per_pc_or_per_carat")}, '
					f'{gem.get("cut_or_cab")}, {gem.get("gemstone_type")}, {gem.get("stone_shape")}'
				)

		# ---------------- Retail ----------------
		elif ctx.customer_group == "Retail":
			gpc = frappe.get_all(
				"Gemstone Price List",
				filters={
					"is_retail_customer": 1,
					"price_list_type": gemstone_price_list_customer,
					"per_pc_or_per_carat": gem.get("per_pc_or_per_carat"),
					"cut_or_cab": gem.get("cut_or_cab"),
					"gemstone_type": gem.get("gemstone_type"),
					"stone_shape": gem.get("stone_shape"),
				},
				fields=[
					"name",
					"price_list_type",
					"rate",
					"handling_rate",
					"outwork_handling_charges_rate",
				],
			)
			if not gpc and not is_demo_customer(self.customer):
				frappe.throw("No Retail Gemstone Price List found")
			# Demo customer without a price list: rate 0 (the BOM is zeroed afterwards anyway).
			rate = (
				0
				if not gpc
				else gpc[0]["outwork_handling_charges_rate"]
				if gem.is_customer_item
				else gpc[0]["rate"] or 0
			)
			gem.total_gemstone_rate = round(rate, 2)
			gem.gemstone_rate_for_specified_quantity = round(
				float(rate) * float(gem.quantity)
				if gem.per_pc_or_per_carat == "Per Carat"
				else float(rate) * float(gem.pcs),
				2,
			)

		# ---------------- Diamond Range ----------------
		elif (
			gemstone_price_list_customer == "Diamond Range"
			and ctx.customer_group != "Retail"
		):
			if use_api:
				response = requests.post(
					url=f"{from_site}/api/method/gke_customization.gke_order_forms.doc_events.item.get_diamond_range_rate",
					headers=HEADERS,
					data={
						"customer": self.customer,
						"cut_or_cab": gem.get("cut_or_cab"),
						"gemstone_grade": gem.get("gemstone_grade"),
					},
				)
				result = response.json().get("message", {})
				if not result:
					frappe.msgprint("No Multiplier Price List found")
				else:
					gpc_doc = result.get("doc", {})
					rate = 0
					quality_map = {
						"Precious": (
							"outwork_precious_percentage",
							"precious_percentage",
						),
						"Semi-Precious": (
							"outwork_semi_precious_percentage",
							"semi_precious_percentage",
						),
						"Synthetic": (
							"outwork_synthetic_percentage",
							"synthetic_percentage",
						),
					}
					for mul in gpc_doc.get("gemstone_multiplier", []):
						if (
							mul.get("gemstone_type") == gem.gemstone_type
							and flt(doc.diamond_weight) >= flt(mul.get("from_weight"))
							and flt(doc.diamond_weight) <= flt(mul.get("to_weight"))
						):
							outwork_field, standard_field = quality_map.get(
								gem.gemstone_quality, (None, None)
							)
							rate = (
								mul.get(outwork_field, 0)
								if gem.is_customer_item
								else mul.get(standard_field, 0)
							)
							gem.total_gemstone_rate = round(rate, 2)
							gem.gemstone_rate_for_specified_quantity = round(
								float(rate) * float(gem.gemstone_pr)
								if mul.get("is_rate")
								else float(rate) / 100 * float(gem.gemstone_pr),
								2,
							)
							break
			else:
				gpc = frappe.get_all(
					"Gemstone Price List",
					filters={
						"customer": self.customer,
						"price_list_type": gemstone_price_list_customer,
						"cut_or_cab": gem.get("cut_or_cab"),
						"gemstone_grade": gem.get("gemstone_grade"),
					},
					fields=["name", "price_list_type"],
				)
				if not gpc:
					frappe.msgprint("No Multiplier Price List found")
				else:
					gpc_doc = frappe.get_doc("Gemstone Price List", gpc[0].name)
					rate = 0
					quality_map = {
						"Precious": (
							"outwork_precious_percentage",
							"precious_percentage",
						),
						"Semi-Precious": (
							"outwork_semi_precious_percentage",
							"semi_precious_percentage",
						),
						"Synthetic": (
							"outwork_synthetic_percentage",
							"synthetic_percentage",
						),
					}
					for mul in gpc_doc.get("gemstone_multiplier", []):
						if mul.gemstone_type == gem.gemstone_type and (
							flt(doc.diamond_weight) >= flt(mul.from_weight)
							and flt(doc.diamond_weight) <= flt(mul.to_weight)
						):
							outwork_field, standard_field = quality_map.get(
								gem.gemstone_quality, (None, None)
							)
							rate = (
								getattr(mul, outwork_field, 0)
								if gem.is_customer_item
								else getattr(mul, standard_field, 0)
							)
						gem.total_gemstone_rate = round(rate, 2)
						gem.gemstone_rate_for_specified_quantity = round(
							float(rate) * float(gem.gemstone_pr)
							if mul.is_rate
							else float(rate) / 100 * float(gem.gemstone_pr),
							2,
						)

			gem.price_list_type = "Diamond Range"

	doc.total_gemstone_amount = sum(
		flt(r.gemstone_rate_for_specified_quantity)
		for r in doc.get("gemstone_detail", [])
	)


# Condition if  Data Migration in KGGK doc from site and to site is there
# def _process_diamond_detail(self, doc, ctx, row, cctx):
#     if not hasattr(doc, "diamond_detail"):
#         return

#     from_site = frappe.db.get_single_value("Data Migration in KGGK", "from_site_1")
#     api_key = frappe.db.get_single_value("Data Migration in KGGK", "api_key")
#     api_secret = frappe.db.get_single_value("Data Migration in KGGK", "api_secret")
#     use_api   = bool(from_site)

#     customer_key = (
#         cctx.reference_customer
#         if self.company == "KG GK Jewellers Private Limited" and ctx.customer_group == "Internal"
#         else self.customer
#     )
#     if self.custom_diamond_quality:
#         row.diamond_quality = self.custom_diamond_quality
#     stone_prec = int(ctx.stone_precision or 3)

#     _DIAMOND_RATE_URL     = f"{from_site}/api/method/gke_customization.gke_order_forms.doc_events.item.get_diamond_rate"
#     _DIAMOND_RATE_HEADERS = {"Authorization": f"token {api_key}:{api_secret}"}

#     for d in doc.diamond_detail:
#         d.quality        = row.diamond_quality
#         d.quantity       = round(d.quantity, stone_prec)
#         d.weight_per_pcs = d.quantity / d.pcs
#         if 0.001 < d.weight_per_pcs > 0.005:
#             d.weight_per_pcs = round(d.weight_per_pcs, 3)

#         pl_result = frappe.db.sql(
#             """SELECT diamond_price_list FROM `tabDiamond Price List Table`
#                 WHERE parent = %s AND diamond_shape = %s""",
#             (customer_key, d.stone_shape), as_dict=True,
#         )
#         if not pl_result:
#             d.total_diamond_rate                  = 0
#             d.diamond_rate_for_specified_quantity = 0
#             continue

#         price_list_type = pl_result[0]["diamond_price_list"]

#         # -------- fetch latest rate --------
#         if use_api:
#             try:
#                 response = requests.post(
#                     url=_DIAMOND_RATE_URL,
#                     headers=_DIAMOND_RATE_HEADERS,
#                     data={
#                         "customer":          customer_key,
#                         "diamond_type":      d.diamond_type,
#                         "stone_shape":       d.stone_shape,
#                         "diamond_quality":   d.quality,
#                         "price_list_type":   price_list_type,
#                         "sieve_size_range":  d.sieve_size_range   if price_list_type == "Sieve Size Range"  else None,
#                         "weight_per_pcs":    d.weight_per_pcs     if price_list_type == "Weight (in cts)"   else None,
#                         "diamond_size_in_mm": d.diamond_sieve_size if price_list_type == "Size (in mm)"     else None,
#                     },
#                 )
#                 latest = response.json().get("message", {})
#             except Exception as e:
#                 frappe.log_error(frappe.get_traceback(), f"Diamond Rate API Error: {e}")
#                 latest = {}

#         else:
#             common_filters = {
#                 "price_list":      "Standard Selling",
#                 "price_list_type": price_list_type,
#                 "customer":        customer_key,
#                 "diamond_type":    d.diamond_type,
#                 "stone_shape":     d.stone_shape,
#                 "diamond_quality": d.quality,
#             }
#             fields = [
#                 "rate", "outright_handling_charges_rate",
#                 "outright_handling_charges_in_percentage",
#                 "outwork_handling_charges_rate",
#                 "outwork_handling_charges_in_percentage",
#                 "supplier_fg_purchase_rate",
#             ]

#             if price_list_type == "Sieve Size Range":
#                 latest = frappe.db.get_value(
#                     "Diamond Price List",
#                     {**common_filters, "sieve_size_range": d.sieve_size_range},
#                     fields, as_dict=True,
#                 )
#             elif price_list_type == "Weight (in cts)":
#                 conds = " AND ".join(f"{k} = %s" for k in common_filters)
#                 rows  = frappe.db.sql(
#                     f"""SELECT {", ".join(fields)} FROM `tabDiamond Price List`
#                         WHERE {conds} AND %s BETWEEN from_weight AND to_weight LIMIT 1""",
#                     list(common_filters.values()) + [d.weight_per_pcs], as_dict=True,
#                 )
#                 latest = rows[0] if rows else None
#             elif price_list_type == "Size (in mm)":
#                 latest = frappe.db.get_value(
#                     "Diamond Price List",
#                     {**common_filters, "diamond_size_in_mm": d.diamond_sieve_size},
#                     fields, as_dict=True,
#                 )
#             else:
#                 latest = None

#         # -------- no rate found --------
#         if not(self.company == "KG GK Jewellers Private Limited" or ctx.customer_group == "Internal"):
#             if not latest :
#                 frappe.msgprint(f'No Diamond Pricelist for {d.quality}, {d.weight_per_pcs}')
#                 d.total_diamond_rate                  = 0
#                 d.diamond_rate_for_specified_quantity = 0
#                 continue
#         if self.company == "KG GK Jewellers Private Limited" and ctx.customer_group == "Internal":
#             if cctx.billing_currency == "USD":
#                 d.se_rate = d.se_rate * cctx.exchange_rate
#             d.total_diamond_rate = d.se_rate * 1.15
#             if d.quantity > 0.005:
#                 d.quantity = round(d.quantity, stone_prec)
#             d.diamond_rate_for_specified_quantity = round(
#                 d.quantity * (d.handling_rate + d.se_rate), 2
#             )

#         elif self.company == "Gurukrupa Export Private Limited" and ctx.customer_group == "Internal":
#             # d.fg_purchase_rate   = latest.get("supplier_fg_purchase_rate", 0)
#             d.total_diamond_rate = d.se_rate
#             # frappe.throw(f"{ d.total_diamond_rate}")
#             d.quantity           = round(d.quantity, stone_prec)
#             d.weight_per_pcs     = d.quantity / d.pcs
#             d.quantity_3         = round(d.quantity, 2)
#             d.diamond_rate_for_specified_quantity = round(d.quantity * d.total_diamond_rate, 2)

#         # -------- extract rate fields --------
#         base_rate = latest.get("rate", 0)
#         out_rate  = latest.get("outright_handling_charges_rate", 0)
#         out_pct   = latest.get("outright_handling_charges_in_percentage", 0)
#         work_rate = latest.get("outwork_handling_charges_rate", 0)
#         work_pct  = latest.get("outwork_handling_charges_in_percentage", 0)
#         is_cust   = getattr(d, "is_customer_item", False)

#         d.handling_rate = (
#             work_rate or (base_rate * (work_pct / 100))
#             if is_cust
#             else out_rate or (base_rate + base_rate * (out_pct / 100)) if out_pct else 0
#         )

#         # -------- apply rate by company / customer_group --------
#         if self.company == "KG GK Jewellers Private Limited" and ctx.customer_group == "Internal":
#             if cctx.billing_currency == "USD":
#                 d.se_rate = d.se_rate * cctx.exchange_rate
#             d.total_diamond_rate = d.se_rate
#             if d.quantity > 0.005:
#                 d.quantity = round(d.quantity, stone_prec)
#             d.diamond_rate_for_specified_quantity = round(
#                 d.quantity * (d.handling_rate + d.se_rate), 2
#             )

#         elif self.company == "Gurukrupa Export Private Limited" and ctx.customer_group == "Internal":
#             d.fg_purchase_rate   = latest.get("supplier_fg_purchase_rate", 0)
#             d.total_diamond_rate = d.fg_purchase_rate
#             d.quantity           = round(d.quantity, stone_prec)
#             d.weight_per_pcs     = d.quantity / d.pcs
#             d.quantity_3         = round(d.quantity, 2)
#             d.diamond_rate_for_specified_quantity = round(d.quantity * d.total_diamond_rate, 2)

#         else:
#             d.total_diamond_rate = round(base_rate, 2)
#             d.quantity_3         = round(d.quantity, 2)
#             d.diamond_rate_for_specified_quantity = round(
#                 d.quantity * (d.handling_rate + d.total_diamond_rate), 2
#             )
#             d.weight_per_pcs = d.quantity / d.pcs
#             if 0.001 < d.weight_per_pcs > 0.005:
#                 d.weight_per_pcs = round(d.quantity / d.pcs, 3)


#         doc.total_diamond_amount = sum(
#             flt(r.diamond_rate_for_specified_quantity) for r in doc.get("diamond_detail", [])
#         )
#         doc.diamond_bom_amount = doc.total_diamond_amount
def _process_diamond_detail(self, doc, ctx, row, cctx):
	if not hasattr(doc, "diamond_detail"):
		doc.total_diamond_amount = 0
		return
	_dmk = _get_data_migration_settings()
	from_site = _dmk.from_site_1
	api_key = _dmk.api_key
	# raise_exception=False: no secret stored must read as empty, as before, not abort the save.
	api_secret = _dmk.get_password("api_secret", raise_exception=False)
	use_api = bool(from_site)

	# customer_key = (
	#     cctx.customer_key
	#     if self.company == "KG GK Jewellers Private Limited" and ctx.customer_group == "Internal"
	#     else self.customer
	# )
	customer_key = self.customer
	if self.custom_diamond_quality:
		row.diamond_quality = self.custom_diamond_quality
	stone_prec = int(ctx.stone_precision or 3)
	diamond_additional_cost = frappe.db.get_single_value(
		"Jewellery Settings", "inter_company_diamond_additional_cost"
	)
	_DIAMOND_RATE_URL = f"{from_site}/api/method/gke_customization.gke_order_forms.doc_events.item.get_diamond_rate"
	_DIAMOND_RATE_HEADERS = {"Authorization": f"token {api_key}:{api_secret}"}

	for d in doc.diamond_detail:
		d.quality = row.diamond_quality
		d.quantity = round(d.quantity, stone_prec)
		d.weight_per_pcs = d.quantity / d.pcs if d.pcs else d.quantity
		if 0.001 < d.weight_per_pcs > 0.005:
			d.weight_per_pcs = round(d.weight_per_pcs, 3)

		pl_result = frappe.db.sql(
			"""SELECT diamond_price_list FROM `tabDiamond Price List Table`
                WHERE parent = %s AND diamond_shape = %s""",
			(customer_key, d.stone_shape),
			as_dict=True,
		)
		# Internal customers of KGJPL / GEPL are priced from the BOM's own se_rate below, not
		# from a Diamond Price List, so a missing price-list entry for the shape must not
		# zero their row (it left Rate/Amount 0 and the invoice diamond row empty).
		uses_se_rate = ctx.customer_group == "Internal" and self.company in (
			"KG GK Jewellers Private Limited",
			"Gurukrupa Export Private Limited",
		)
		if not pl_result and not uses_se_rate:
			d.total_diamond_rate = 0
			d.diamond_rate_for_specified_quantity = 0
			continue

		price_list_type = pl_result[0]["diamond_price_list"] if pl_result else None

		# -------- fetch latest rate --------
		if price_list_type is None:
			latest = None
		elif use_api:
			try:
				response = requests.post(
					url=_DIAMOND_RATE_URL,
					headers=_DIAMOND_RATE_HEADERS,
					data={
						"customer": customer_key,
						"diamond_type": d.diamond_type,
						"stone_shape": d.stone_shape,
						"diamond_quality": d.quality,
						"price_list_type": price_list_type,
						"sieve_size_range": d.sieve_size_range
						if price_list_type == "Sieve Size Range"
						else None,
						"weight_per_pcs": d.weight_per_pcs
						if price_list_type == "Weight (in cts)"
						else None,
						"diamond_size_in_mm": d.diamond_sieve_size
						if price_list_type == "Size (in mm)"
						else None,
					},
				)
				latest = response.json().get("message", {})
			except Exception as e:
				frappe.log_error(frappe.get_traceback(), f"Diamond Rate API Error: {e}")
				latest = {}

		else:
			common_filters = {
				"price_list": "Standard Selling",
				"price_list_type": price_list_type,
				"customer": customer_key,
				"diamond_type": d.diamond_type,
				"stone_shape": d.stone_shape,
			}
			if self.company != "KG GK Jewellers Private Limited":
				common_filters["diamond_quality"] = d.quality
			fields = [
				"rate",
				"outright_handling_charges_rate",
				"outright_handling_charges_in_percentage",
				"outwork_handling_charges_rate",
				"outwork_handling_charges_in_percentage",
				"supplier_fg_purchase_rate",
			]

			if price_list_type == "Sieve Size Range":
				latest = frappe.db.get_value(
					"Diamond Price List",
					{**common_filters, "sieve_size_range": d.sieve_size_range},
					fields,
					as_dict=True,
				)
			elif price_list_type == "Weight (in cts)":
				conds = " AND ".join(f"{k} = %s" for k in common_filters)
				rows = frappe.db.sql(
					f"""SELECT {", ".join(fields)} FROM `tabDiamond Price List`
                        WHERE {conds} AND %s BETWEEN from_weight AND to_weight LIMIT 1""",
					list(common_filters.values()) + [d.weight_per_pcs],
					as_dict=True,
				)
				latest = rows[0] if rows else None
			elif price_list_type == "Size (in mm)":
				latest = frappe.db.get_value(
					"Diamond Price List",
					{**common_filters, "diamond_size_in_mm": d.diamond_sieve_size},
					fields,
					as_dict=True,
				)
			else:
				latest = None

		# -------- no rate found --------
		if (
			not latest
			and ctx.customer_group != "Internal"
			and is_demo_customer(self.customer)
		):
			# Demo customer without a Diamond Price List row: no value, no message.
			d.total_diamond_rate = 0
			d.diamond_rate_for_specified_quantity = 0
			continue
		if not (
			self.company == "KG GK Jewellers Private Limited"
			or ctx.customer_group == "Internal"
		):
			if not latest:
				frappe.msgprint(
					f"No Diamond Pricelist for {d.quality}, {d.weight_per_pcs}"
				)
				d.total_diamond_rate = 0
				d.diamond_rate_for_specified_quantity = 0
				doc.total_diamond_amount = sum(
					flt(r.diamond_rate_for_specified_quantity)
					for r in doc.get("diamond_detail", [])
				)
				continue
		if self.sales_type == "Outwork" and d.is_customer_item:
			# Outwork, customer-supplied stone: the stone itself is not charged, so
			# Rate shows 0. Only the handling charge of the customer's Diamond Price
			# List is billed, i.e. Amount = handling rate x weight in cts.
			d.total_diamond_rate = 0
			d.handling_rate = flt((latest or {}).get("outwork_handling_charges_rate"))
			d.quantity_3 = round(d.quantity, 2)
			d.diamond_rate_for_specified_quantity = round(
				d.quantity * d.handling_rate, 2
			)
		elif (
			self.company == "KG GK Jewellers Private Limited"
			and ctx.customer_group == "Internal"
		):
			if d.is_customer_item:
				d.fg_purchase_rate = 0
				d.fg_purchase_amount = 0
				# d.handling_rate   = latest.get("supplier_fg_purchase_rate", 0)
				# d.diamond_rate_for_specified_quantity = round(
				#     d.quantity * (d.handling_rate), 2
				# )
				d.handling_rate = 0
				d.diamond_rate_for_specified_quantity = 0
				d.total_diamond_rate = 0
			else:
				if cctx.billing_currency == "USD":
					d.se_rate = d.se_rate * cctx.exchange_rate
				# d.total_diamond_rate = d.se_rate * 1.15
				d.total_diamond_rate = d.se_rate * (
					1 + (int(diamond_additional_cost) / 100)
				)
				if d.quantity > 0.005:
					d.quantity = round(d.quantity, stone_prec)
				d.diamond_rate_for_specified_quantity = round(
					d.quantity * (d.handling_rate + d.total_diamond_rate), 2
				)

		elif (
			self.company == "Gurukrupa Export Private Limited"
			and ctx.customer_group == "Internal"
		):
			# d.fg_purchase_rate   = latest.get("supplier_fg_purchase_rate", 0)
			d.total_diamond_rate = d.se_rate
			# frappe.throw(f"{ d.total_diamond_rate}")
			d.quantity = round(d.quantity, stone_prec)
			d.weight_per_pcs = d.quantity / d.pcs
			d.quantity_3 = round(d.quantity, 2)
			d.diamond_rate_for_specified_quantity = round(
				d.quantity * d.total_diamond_rate, 2
			)
		# -------- extract rate fields --------

		# -------- apply rate by company / customer_group --------

		else:
			base_rate = latest.get("rate", 0)
			out_rate = latest.get("outright_handling_charges_rate", 0)
			out_pct = latest.get("outright_handling_charges_in_percentage", 0)
			work_rate = latest.get("outwork_handling_charges_rate", 0)
			work_pct = latest.get("outwork_handling_charges_in_percentage", 0)
			is_cust = getattr(d, "is_customer_item", False)

			# Only the charge itself: the Amount below adds the diamond's Rate to it.
			d.handling_rate = (
				work_rate or (base_rate * (work_pct / 100))
				if is_cust
				else out_rate
				or (flt(latest.get("supplier_fg_purchase_rate")) * (out_pct / 100))
				if out_pct
				else 0
			)
			d.total_diamond_rate = round(base_rate, 2)
			d.quantity_3 = round(d.quantity, 2)
			d.diamond_rate_for_specified_quantity = round(
				d.quantity * (d.handling_rate + d.total_diamond_rate), 2
			)
			d.weight_per_pcs = d.quantity / d.pcs
			if 0.001 < d.weight_per_pcs > 0.005:
				d.weight_per_pcs = round(d.quantity / d.pcs, 3)

		doc.total_diamond_amount = sum(
			flt(r.diamond_rate_for_specified_quantity)
			for r in doc.get("diamond_detail", [])
		)
		doc.diamond_bom_amount = doc.total_diamond_amount


def _reconcile_metal_weights(doc, ctx, target=None, so_self=None, cctx=None):
	"""
	After gross/net weights are computed, adjust the highest-quantity metal row
	so that sum(metal + non-chain finding quantities) == target.
	Finding rows (chain or non-chain) are never touched.
	Only the difference caused by gross-weight rounding is absorbed here.

	target must be the pure metal+finding weight (diamond excluded) so that
	diamond_gms are never absorbed into metal row quantities across saves.
	"""
	if target is None:
		target = flt(doc.metal_and_finding_weight)
	if not doc.metal_detail or not target:
		return

	precision = int(ctx.metal_precision or 3)

	non_chain_finding_sum = sum(
		flt(r.quantity)
		for r in (doc.finding_detail or [])
		if r.finding_category != "Chains"
	)
	current = sum(flt(r.quantity) for r in doc.metal_detail) + non_chain_finding_sum

	diff = round(current - target, precision)
	if not diff:
		return

	# Adjust only the highest-quantity metal row
	highest_row = max(doc.metal_detail, key=lambda r: flt(r.quantity))
	new_qty = round(flt(highest_row.quantity) - diff, precision)
	if new_qty <= 0:
		# Difference is too large to absorb safely — skip reconcile rather than
		# produce a negative quantity that would break e-invoice aggregation.
		return
	highest_row.quantity = new_qty
	highest_row.quantity_3 = round(flt(highest_row.quantity), 2)
	highest_row.amount = round(flt(highest_row.rate) * flt(highest_row.quantity), 2)

	if (
		doc.company == "KG GK Jewellers Private Limited"
		or ctx.customer_group == "Internal"
	):
		highest_row.making_amount = round(
			flt(highest_row.making_rate) * flt(highest_row.quantity), 2
		)

	if so_self and cctx:
		_, _, _threshold = _get_making_charge(
			so_self, doc, highest_row.metal_touch, ctx, cctx
		)
		if doc.metal_and_finding_weight < _threshold:
			highest_row.making_amount = round(flt(highest_row.making_rate), 2)
		else:
			highest_row.making_amount = round(
				flt(highest_row.making_rate) * flt(highest_row.quantity), 2
			)
	else:
		highest_row.making_amount = round(
			flt(highest_row.making_rate) * flt(highest_row.quantity), 2
		)
	# frappe.msgprint(f"{highest_row.making_amount}")
	if flt(highest_row.wastage_rate):
		highest_row.wastage_amount = round(
			flt(highest_row.wastage_rate) * flt(highest_row.amount), 2
		)

	# Recompute metal-level totals so downstream steps use corrected values
	doc.total_metal_amount = sum(flt(r.amount) for r in doc.metal_detail)
	doc.total_wastage_amount = sum(flt(r.wastage_amount) for r in doc.metal_detail)
	doc.total_making_amount = sum(flt(r.making_amount) for r in doc.metal_detail)
	doc.total_metal_weight = sum(flt(r.quantity) for r in doc.metal_detail)


CUSTOMER_MATERIAL_WEIGHT_FIELDS = (
	"custom_customer_gold_weight",
	"custom_customer_diamond_weight",
	"custom_customer_stone_weight",
)


def customer_material_weights(bom):
	"""Weights of the BOM rows ticked "Is Customer Item": metal in gms, diamond and
	gemstone in cts."""

	def ticked(table):
		return sum(flt(r.quantity) for r in bom.get(table) or [] if r.is_customer_item)

	return {
		"custom_customer_gold_weight": ticked("metal_detail"),
		"custom_customer_diamond_weight": ticked("diamond_detail"),
		"custom_customer_stone_weight": ticked("gemstone_detail"),
	}


def sync_customer_material_weights(bom, method=None):
	"""BOM on_change: refresh the customer weights of draft Outwork Sales Order rows
	using this BOM.

	The weights are otherwise only worked out on a Sales Order save, so a tick changed
	on the BOM itself (BOM form, or the Edit BOM dialog without a save) would not show
	on the order until it was saved again.

	Skipped for the BOM saves a Sales Order save makes itself: that save has just set
	the weights, and Sales Order Item.bom is not indexed.
	"""
	if bom.flags.skip_customer_weight_sync:
		return

	SalesOrder = frappe.qb.DocType("Sales Order")
	SalesOrderItem = frappe.qb.DocType("Sales Order Item")
	rows = (
		frappe.qb.from_(SalesOrderItem)
		.join(SalesOrder)
		.on(SalesOrder.name == SalesOrderItem.parent)
		.select(SalesOrderItem.name)
		.where(
			(SalesOrderItem.bom == bom.name)
			& (SalesOrder.docstatus == 0)
			& (SalesOrder.sales_type == "Outwork")
		)
		.run(pluck=True)
	)
	if not rows:
		return

	weights = customer_material_weights(bom)
	for name in rows:
		frappe.db.set_value("Sales Order Item", name, weights, update_modified=False)


def _update_bom_totals(self, doc, row, ctx, item_code, serial_no, cctx=None):
	making_charges_on = frappe.db.get_value(
		"Customer", self.customer, "compute_making_charges_on"
	)

	# Safe precision locals — prevents TypeError if customer fields are unset
	_prec = int(ctx.precision or 2)
	_net_wt_prec = int(ctx.precision_for_net_weight or 3)
	_gross_wt_prec = int(ctx.precision_for_gross_weight or 3)

	# ── 1. Diamond weight ────────────────────────────────────────
	doc.diamond_weight = sum(r.quantity for r in doc.diamond_detail)
	doc.total_metal_weight = sum(r.quantity for r in doc.metal_detail)
	doc.total_diamond_weight_in_gms = round(doc.diamond_weight / 5, 3)

	# ── 2. Chain weight ──────────────────────────────────────────
	chain_weight = sum(
		r.quantity for r in doc.finding_detail if r.finding_category == "Chains"
	)

	# ── 3. Gemstone weights ──────────────────────────────────────
	doc.total_gemstone_weight = sum(r.quantity for r in doc.gemstone_detail)
	doc.custom_total_gemstone_weight2_digits = sum(
		r.quantity_3 for r in doc.gemstone_detail
	)
	doc.gemstone_weight = doc.custom_total_gemstone_weight2_digits
	doc.total_gemstone_weight_in_gms = round(doc.total_gemstone_weight / 5, 3)

	# ── 4. Finding weights ───────────────────────────────────────
	doc.finding_weight = sum(r.quantity for r in doc.finding_detail)
	doc.custom_finding_weight2_digits = sum(r.quantity_3 for r in doc.finding_detail)
	doc.finding_weight_ = doc.custom_finding_weight2_digits
	doc.total_finding_weight_per_gram = doc.finding_weight

	# ── 5. Pcs and other ─────────────────────────────────────────
	doc.total_diamond_pcs = sum(flt(r.pcs) for r in doc.diamond_detail)
	doc.total_gemstone_pcs = sum(flt(r.pcs) for r in doc.gemstone_detail)
	doc.total_other_weight = sum(r.quantity for r in doc.other_detail)
	doc.other_weight = doc.total_other_weight

	# ── 6. Raw component weights (from current doc rows) ─────────
	raw_metal_weight = sum(r.quantity for r in doc.metal_detail)
	raw_finding_weight = sum(
		r.quantity for r in doc.finding_detail if r.finding_category != "Chains"
	)
	doc.metal_weight = raw_metal_weight  # for ratio calc

	# ── 7. Net weight DIRECTLY from components ──────────────────────
	# Compute net before touching metal rows so the reconcile target
	# is always derived from the SNC-sourced (pre-adjustment) quantities.
	diamond_gms = flt(doc.total_diamond_weight_in_gms)
	gem_gms = flt(doc.total_gemstone_weight_in_gms)

	if making_charges_on == "Diamond Inclusive":
		# Diamond weight is part of the net metal pool
		doc.metal_and_finding_weight = round(
			raw_metal_weight + raw_finding_weight + diamond_gms, _net_wt_prec
		)
	else:
		# Diamond Exclusive — only metal + non-chain finding
		doc.metal_and_finding_weight = round(
			raw_metal_weight + raw_finding_weight, _net_wt_prec
		)

	# ── 8. Reconcile metal rows to match net weight ──────────────
	if not (
		self.company == "KG GK Jewellers Private Limited"
		or ctx.customer_group == "Internal"
	):
		_reconcile_metal_weights(
			doc, ctx, doc.metal_and_finding_weight, so_self=self, cctx=cctx
		)

	# ── 9. Gross weight ONCE from reconciled rows ────────────────
	# DI: diamond_gms is absorbed into metal rows by reconcile — do
	#     NOT add it again or gross will double-count it every save.
	# DE: diamond is separate, add normally.
	if making_charges_on == "Diamond Inclusive":
		doc.gross_weight = round(
			sum(flt(r.quantity) for r in doc.metal_detail)
			+ raw_finding_weight
			+ chain_weight
			+ gem_gms
			+ flt(doc.total_other_weight),
			_gross_wt_prec,
		)
	else:
		doc.gross_weight = round(
			sum(flt(r.quantity) for r in doc.metal_detail)
			+ raw_finding_weight
			+ chain_weight
			+ diamond_gms
			+ gem_gms
			+ flt(doc.total_other_weight),
			_gross_wt_prec,
		)

	# ── 9. Ratios ────────────────────────────────────────────────
	doc.gold_to_diamond_ratio = (
		flt(doc.metal_and_finding_weight) / flt(doc.diamond_weight)
		if doc.diamond_weight
		else 0
	)
	doc.diamond_ratio = (
		flt(doc.diamond_weight) / flt(doc.total_diamond_pcs)
		if doc.total_diamond_pcs
		else 0
	)
	doc.metal_to_diamond_ratio_excl_of_finding = (
		flt(doc.metal_weight) / flt(doc.diamond_weight) if doc.diamond_weight else 0
	)

	# ── 10. Pure weight ──────────────────────────────────────────
	doc.custom_total_pure_weight = sum(
		r.quantity * (flt(r.metal_purity) / 100) for r in doc.metal_detail
	)
	doc.custom_total_pure_finding_weight = sum(
		r.quantity * (flt(r.metal_purity) / 100) for r in doc.finding_detail
	)
	doc.custom_net_pure_weight = (
		doc.custom_total_pure_weight + doc.custom_total_pure_finding_weight
	)

	# ── 11. Certification / hallmarking ──────────────────────────
	if self.customer not in _ccp_cache:
		ccp = frappe.db.get_all(
			"Customer Certification Price",
			filters={"customer": self.customer},
			limit=1,
		)
		_ccp_cache[self.customer] = (
			frappe.get_doc("Customer Certification Price", ccp[0].name) if ccp else None
		)

	ccp_doc = _ccp_cache[self.customer]
	if ccp_doc:
		doc.certification_amount = round(
			ccp_doc.per_pc_rate
			if doc.diamond_weight <= ccp_doc.wt_threshold
			else ccp_doc.per_carat_rate * doc.diamond_weight,
			_prec,
		)
		doc.hallmarking_amount = ccp_doc.hallmarking_amount

	# if "Earrings" in (doc.item_subcategory or ""):
	# 	doc.hallmarking_amount = (doc.hallmarking_amount or 0) * 2

	# ── 12. BOM amounts ──────────────────────────────────────────
	doc.diamond_bom_amount = round(doc.total_diamond_amount, _prec)
	doc.gold_bom_amount = round(doc.total_metal_amount, _prec)
	doc.gemstone_bom_amount = round(doc.total_gemstone_amount, _prec)
	doc.finding_bom_amount = round(doc.total_finding_amount, _prec)

	doc.total_bom_amount = round(
		doc.diamond_bom_amount
		+ doc.gold_bom_amount
		+ doc.gemstone_bom_amount
		+ doc.finding_bom_amount
		+ doc.total_wastage_amount
		+ sum(flt(r.wastage_amount) for r in doc.get("finding_detail", [])),
		_prec,
	)

	doc.making_charge = round(
		sum(r.making_amount for r in doc.metal_detail)
		+ sum(r.making_amount for r in doc.finding_detail),
		_prec,
	)
	if (
		self.company == "KG GK Jewellers Private Limited"
		or ctx.customer_group == "Internal"
	):
		doc.custom_kg_selling_gold_bom_amount = doc.gold_bom_amount
		doc.custom_kg_selling_total_bom_amount = doc.total_bom_amount
		doc.custom_kg_selling_making_charge = doc.making_charge
		doc.custom_kg_selling_other_bom_amount = doc.other_bom_amount
		doc.custom_kg_selling_finding_bom_amount = doc.finding_bom_amount
		doc.custom_kg_selling_gemstone_bom_amount = doc.gemstone_bom_amount
		doc.custom_kg_selling_diamond_bom_amount = doc.diamond_bom_amount
	else:
		doc.custom_gk_sell_gold_bom_amount = doc.gold_bom_amount
		doc.custom_gk_sell_total_bom_amount = doc.total_bom_amount
		doc.custom_gk_sell_making_charge = doc.making_charge
		doc.custom_gk_sell_other_bom_amount = doc.other_bom_amount
		doc.custom_gk_sell_finding_bom_amount = doc.finding_bom_amount
		doc.custom_gk_sell_gemstone_bom_amount = doc.gemstone_bom_amount
		doc.custom_gk_sell_diamond_bom_amount = doc.diamond_bom_amount
	# ── 13. Total amount ─────────────────────────────────────────
	total_amount = round(
		doc.total_bom_amount
		+ doc.making_charge
		+ flt(doc.certification_amount)
		+ flt(doc.custom_duty_amount)
		+ flt(doc.hallmarking_amount)
		+ flt(doc.freight_amount)
		+ flt(doc.sale_amount),
		_prec,
	)

	if self.sales_type == "Repairing":
		total_amount = doc.total_bom_amount

	# ── 14. Assign row fields ────────────────────────────────────
	row.item_code = item_code
	row.serial_no = serial_no
	row.qty = 1
	row.rate = round(total_amount, _prec)
	row.amount = round(total_amount, _prec)
	row.gold_bom_rate = round(doc.gold_bom_amount, _prec)
	row.diamond_bom_rate = round(doc.diamond_bom_amount, _prec)
	row.gemstone_bom_rate = round(doc.gemstone_bom_amount, _prec)
	row.other_bom_rate = round(doc.other_bom_amount, _prec)
	row.making_charge = round(doc.making_charge, _prec)
	row.custom_diamond_pcs = doc.total_diamond_pcs
	row.custom_gemstone_pcs = doc.total_gemstone_pcs
	row.custom_other_weight = doc.total_other_weight
	row.custom_metal_weight = doc.total_metal_weight
	row.custom_finding_weight = doc.finding_weight
	row.custom_chain_finding_weight = chain_weight
	row.custom_other_finding_weight = raw_finding_weight
	row.custom_diamond_weight = doc.total_diamond_weight_in_gms
	row.custom_gemstone_weight = doc.total_gemstone_weight_in_gms
	row.custom_gross_weight = doc.gross_weight
	self.custom_diamond_pcs = sum(flt(r.custom_diamond_pcs) for r in self.items)
	self.custom_gemstone_pcs = sum(flt(r.custom_gemstone_pcs) for r in self.items)
	self.custom_other_weight = sum(flt(r.custom_other_weight) for r in self.items)
	self.custom_metal_weight = sum(flt(r.custom_metal_weight) for r in self.items)
	self.custom_finding_weight = sum(flt(r.custom_finding_weight) for r in self.items)
	self.custom_chain_finding_weight = sum(
		flt(r.custom_chain_finding_weight) for r in self.items
	)
	self.custom_other_finding_weight = sum(
		flt(r.custom_other_finding_weight) for r in self.items
	)
	self.custom_diamond_weight = sum(flt(r.custom_diamond_weight) for r in self.items)
	self.custom_gemstone_weight = sum(flt(r.custom_gemstone_weight) for r in self.items)
	self.custom_gross_weight = sum(flt(r.custom_gross_weight) for r in self.items)

	def _split_weight(detail, factor=1.0):
		return (
			sum(r.quantity for r in detail if not r.is_customer_item) * factor,
			sum(r.quantity for r in detail if r.is_customer_item) * factor,
		)

	m_co, m_ci = _split_weight(doc.metal_detail)
	f_co, f_ci = _split_weight(doc.finding_detail)
	d_co, d_ci = _split_weight(doc.diamond_detail, 0.2)
	g_co, g_ci = _split_weight(doc.gemstone_detail, 0.2)

	# row.custom_company_rm_weight = m_co + f_co + d_co + g_co
	# row.custom_customer_weight = m_ci + f_ci + d_ci + g_ci
	row.custom_company_rm_weight = m_co + f_co + d_co + g_co
	row.custom_customer_weight = m_ci + f_ci + d_ci + g_ci

	# Outwork: customer-supplied metal (gms), diamond (cts) and gemstone (cts), 0 otherwise.
	weights = customer_material_weights(doc) if self.sales_type == "Outwork" else {}
	for fieldname in CUSTOMER_MATERIAL_WEIGHT_FIELDS:
		row.set(fieldname, weights.get(fieldname, 0))

	# ── Hybrid: split this row's taxable amount into company-owned
	# (is_customer_item = 0, taxed at the Outright rate) vs
	# customer-supplied (is_customer_item = 1, taxed at the Outwork
	# rate) material, so set_gst_details() can blend the two rates without
	# needing to re-walk the BOM. Certification/hallmarking/freight/custom
	# duty/sale amount are always treated as company-owned.
	if self.sales_type == "Hybrid":

		def _material_vs_labour(detail):
			"""Metal/Finding: material amount is owned-gated (already 0
			when is_customer_item=1); making+wastage is always labour —
			it's job-work value whether it's our metal or the customer's."""
			owned = supplied = 0.0
			for r in detail:
				owned += flt(r.amount)
				supplied += flt(r.making_amount) + flt(r.wastage_amount)
			return owned, supplied

		def _material_vs_handling(detail):
			"""Diamond: base stone rate is owned-gated (already 0 when
			is_customer_item=1); handling_rate is always labour, set for
			both owned and supplied rows."""
			owned = supplied = 0.0
			for r in detail:
				owned += flt(r.quantity) * flt(r.total_diamond_rate)
				supplied += flt(r.quantity) * flt(r.handling_rate)
			return owned, supplied

		def _owned_supplied_gemstone(detail):
			# Gemstone has no separate handling_rate field — total_gemstone_rate
			# is either the material rate or the handling rate depending on
			# is_customer_item, never both — so it stays ownership-gated.
			owned = supplied = 0.0
			for r in detail:
				value = flt(r.gemstone_rate_for_specified_quantity)
				if r.is_customer_item:
					supplied += value
				else:
					owned += value
			return owned, supplied

		m_owned, m_supplied = _material_vs_labour(doc.metal_detail)
		f_owned, f_supplied = _material_vs_labour(doc.finding_detail)
		d_owned, d_supplied = _material_vs_handling(doc.diamond_detail)
		g_owned, g_supplied = _owned_supplied_gemstone(doc.gemstone_detail)
		misc_owned = (
			flt(doc.certification_amount)
			+ flt(doc.hallmarking_amount)
			+ flt(doc.custom_duty_amount)
			+ flt(doc.freight_amount)
			+ flt(doc.sale_amount)
		)

		row.custom_company_owned_amount = round(
			m_owned + f_owned + d_owned + g_owned + misc_owned, _prec
		)
		row.custom_customer_supplied_amount = round(
			m_supplied + f_supplied + d_supplied + g_supplied, _prec
		)
	else:
		row.custom_company_owned_amount = 0
		row.custom_customer_supplied_amount = 0

	if self.custom_diamond_quality:
		row.diamond_quality = self.custom_diamond_quality

	# ── 15. Accumulate SO total ──────────────────────────────────
	self.total = round(self.total + row.amount, _prec)

	if self.custom_diamond_quality:
		row.diamond_quality = self.custom_diamond_quality

	# ── 15. Accumulate SO total ──────────────────────────────────
	self.total = round(self.total + row.amount, _prec)


def create_serial_no_bom(self, row, ctx=None):
	"""Return (unsaved Sales Order BOM copied from the serial's BOM, serial's BOM).

	The caller processes and saves it once. On a re-save, the row's own draft BOM
	from the previous save (see _get_reusable_so_boms) is overwritten in place
	instead of a new BOM being created every time.
	"""
	serial_no_bom = frappe.db.get_value("Serial No", row.serial_no, "custom_bom_no")
	if not serial_no_bom:
		return None, None
	# frappe.msgprint(f"{serial_no_bom}")
	bom_doc = frappe.get_doc("BOM", serial_no_bom)
	if ctx is not None and "ignore_certification" in ctx:
		product_certification = ctx.ignore_certification
	else:
		product_certification = frappe.db.get_value(
			"Customer", self.customer, "custom_ignore_po_creation_for_certification"
		)
	doc = frappe.copy_doc(bom_doc)
	# The copy carries the source BOM's creator (Serial Number Creator). The order's name
	# is set after the save: a new order is not in the database yet.
	doc.custom_creation_doctype = self.doctype
	doc.custom_creation_docname = None
	doc.customer = self.customer
	if product_certification:
		doc.hallmarking_amount = 0
		doc.certification_amount = 0
	doc.gold_rate_with_gst = self.gold_rate_with_gst
	# The order's Diamond Quality wins; without one, the row takes the BOM's.
	if self.custom_diamond_quality:
		row.diamond_quality = self.custom_diamond_quality
	elif doc.get("diamond_quality"):
		row.diamond_quality = doc.diamond_quality
	if hasattr(doc, "diamond_detail"):
		for diamond in doc.diamond_detail or []:
			diamond.quality = row.diamond_quality

	# Apply customer precision rounding to all quantities so the
	# new Sales Order BOM starts with correctly rounded design weights.
	# frappe.throw(f"{ctx}")
	if ctx:
		_m_prec = int(ctx.metal_precision or 3)
		_s_prec = int(ctx.stone_precision or 3)
		_g_prec = int(ctx.gemstone_precision or 3)
		for m in doc.metal_detail:
			m.quantity = round(flt(m.quantity), _m_prec)
		for f in doc.finding_detail or []:
			f.quantity = round(flt(f.quantity), _m_prec)
		for d in doc.diamond_detail or []:
			d.quantity = round(flt(d.quantity), _s_prec)
		for g in doc.gemstone_detail or []:
			g.quantity = round(flt(g.quantity), _g_prec)
		for o in doc.other_detail or []:
			o.quantity = round(flt(o.quantity), _m_prec)

	existing = (ctx.reusable_boms if ctx else {}).get(row.bom)
	if existing and existing.item == doc.item:
		# Saved as an update of the existing BOM: same name, child rows replaced.
		doc.name = existing.name
		doc.owner = existing.owner
		doc.creation = existing.creation
		doc.modified = existing.modified
		doc.set("__islocal", 0)

	# Whether the row's previous BOM is overwritten above or replaced by a new one (it
	# is not reusable once submitted), the Outwork ticks on it must not be lost.
	if (
		self.sales_type == "Outwork"
		and row.bom
		and frappe.db.get_value("BOM", row.bom, "item") == doc.item
	):
		_keep_customer_item_flags(doc, row.bom)

	return doc, bom_doc


# Child tables whose "Is Customer Item" an Outwork user ticks in the Edit BOM dialog.
CUSTOMER_ITEM_TABLES = (
	("metal_detail", "BOM Metal Detail"),
	("diamond_detail", "BOM Diamond Detail"),
	("gemstone_detail", "BOM Gemstone Detail"),
)


def _keep_customer_item_flags(doc, existing_bom):
	"""Carry "Is Customer Item" over from the row's previous BOM.

	Every save rebuilds the row's BOM from the serial's source BOM, which would reset
	the ticks made in the Edit BOM dialog. Rows are matched by position, as the
	quantity reset in _process_single_row does; a table whose row count changed is
	left as the source has it, since its positions no longer line up.
	"""
	for table_field, child_doctype in CUSTOMER_ITEM_TABLES:
		flags = frappe.get_all(
			child_doctype,
			filters={
				"parent": existing_bom,
				"parenttype": "BOM",
				"parentfield": table_field,
			},
			pluck="is_customer_item",
			order_by="idx asc",
		)
		rows = doc.get(table_field) or []
		if len(flags) != len(rows):
			continue
		for target, flag in zip(rows, flags):
			target.is_customer_item = flag


def _get_reusable_so_boms(self):
	"""Draft BOMs created for this Sales Order's rows by an earlier save.

	Only a row's own copy qualifies: a draft of the serial BOM's type that is not
	itself a serial's source BOM, is not used by any other Sales Order and is not
	shared by two rows of this one (the second row's update would fail on the
	timestamp the first one changed).
	"""
	if self.is_new():
		return {}

	row_boms = [
		row.bom
		for row in self.items
		if row.bom and row.serial_no and not row.custom_tracking_bom
	]
	boms = [bom for bom in set(row_boms) if row_boms.count(bom) == 1]
	if not boms:
		return {}

	candidates = {
		d.name: d
		for d in frappe.get_all(
			"BOM",
			filters={"name": ["in", boms], "docstatus": 0, "bom_type": "Finish Goods"},
			fields=["name", "item", "owner", "creation", "modified"],
		)
	}
	if not candidates:
		return {}

	excluded = set(
		frappe.get_all(
			"Serial No",
			filters={"custom_bom_no": ["in", list(candidates)]},
			pluck="custom_bom_no",
		)
	)
	excluded.update(
		frappe.get_all(
			"Sales Order Item",
			filters={"bom": ["in", list(candidates)], "parent": ["!=", self.name]},
			pluck="bom",
		)
	)
	return {name: d for name, d in candidates.items() if name not in excluded}


def _process_single_row(self, row, ctx):
	serial_no = row.serial_no
	item_code = row.item_code
	cctx = _get_company_context(self, row, ctx)  # ← now cached

	# ── Step 1: build the Sales Order BOM from the serial's BOM ──
	if not row.custom_tracking_bom:
		doc, _snc = create_serial_no_bom(self, row, ctx)
		if not doc:
			return
		# ── Step 2: process it, then save once (insert, or update on re-save) ──
		# frappe.throw(f"{doc.as_dict()}")
		# ── Reset quantities from original Serial No BOM ─────────────
		# On every save, restore design quantities from the source BOM
		# (Serial No → custom_bom_no) with customer precision rounding.
		# This prevents reconcile drift from accumulating across saves —
		# each save always starts from the same clean design weights.
		if _snc:
			_m_prec = int(ctx.metal_precision or 3)
			_s_prec = int(ctx.stone_precision or 3)
			_g_prec = int(ctx.gemstone_precision or 3)
			for m_d, m_s in zip(doc.metal_detail, _snc.metal_detail):
				m_d.quantity = round(flt(m_s.quantity), _m_prec)
			for f_d, f_s in zip(doc.finding_detail, _snc.finding_detail):
				f_d.quantity = round(flt(f_s.quantity), _m_prec)
			for d_d, d_s in zip(doc.diamond_detail, _snc.diamond_detail):
				d_d.quantity = round(flt(d_s.quantity), _s_prec)
			for g_d, g_s in zip(doc.gemstone_detail, _snc.gemstone_detail):
				g_d.quantity = round(flt(g_s.quantity), _g_prec)
			for o_d, o_s in zip(doc.other_detail or [], _snc.other_detail or []):
				o_d.quantity = round(flt(o_s.quantity), _m_prec)

		# Pre-compute metal_and_finding_weight with Diamond Inclusive/Exclusive
		# logic so threshold checks in _process_metal_detail1 / _process_finding_detail1
		# are correct (quantities are already reset from SNC BOM above).
		_pre_making_charges_on = ctx.making_charges_on
		_pre_chain = sum(
			r.quantity for r in doc.finding_detail if r.finding_category == "Chains"
		)
		_pre_non_chain = sum(
			r.quantity for r in doc.finding_detail if r.finding_category != "Chains"
		)
		_pre_metal = sum(r.quantity for r in doc.metal_detail)
		_pre_dia_gms = round(sum(r.quantity for r in doc.diamond_detail) / 5, 3)
		_pre_gem_gms = round(sum(r.quantity for r in doc.gemstone_detail) / 5, 3)
		_pre_other = sum(r.quantity for r in (doc.other_detail or []))
		_pre_gross = (
			_pre_metal
			+ _pre_non_chain
			+ _pre_chain
			+ _pre_dia_gms
			+ _pre_gem_gms
			+ _pre_other
		)

		if _pre_making_charges_on == "Diamond Inclusive":
			doc.metal_and_finding_weight = round(
				_pre_gross - _pre_gem_gms - _pre_other - _pre_chain, 3
			)
		else:
			doc.metal_and_finding_weight = round(
				_pre_gross - _pre_dia_gms - _pre_gem_gms - _pre_other - _pre_chain, 3
			)

		_process_gemstone_detail(self, doc, ctx, cctx)
		_process_metal_detail1(self, doc, ctx, cctx)
		_process_finding_detail1(self, doc, ctx, cctx)
		_process_diamond_detail(self, doc, ctx, row, cctx)
		_update_bom_totals(self, doc, row, ctx, item_code, serial_no, cctx=cctx)
		if is_demo_customer(self.customer):
			_zero_demo_row(doc, row)

		# _update_bom_totals already set this row's customer weights.
		doc.flags.skip_customer_weight_sync = True
		doc.save(ignore_permissions=True)
		doc.db_set("custom_creation_docname", self.name)
		row.bom = doc.name
		row.bom_no = doc.name

	elif not row.bom and _tracking_bom_exists(row.custom_tracking_bom, ctx):
		# row.bom = row.custom_tracking_bom
		# Linked to this Sales Order in one bulk write by create_new_bom1 after the loop;
		# nothing in the loop reads these fields back.
		ctx.tracking_boms_to_link.append(row.custom_tracking_bom)
		# Only the amounts are read below, and the link write above does not touch them.
		doc = ctx.tracking_bom_data.get(row.custom_tracking_bom) or frappe.get_doc(
			"Tracking Bom", row.custom_tracking_bom
		)
		row.gold_bom_rate = doc.gold_bom_amount
		row.diamond_bom_rate = doc.diamond_bom_amount
		row.gemstone_bom_rate = doc.gemstone_bom_amount
		row.other_bom_rate = doc.other_bom_amount
		row.making_charge = doc.making_charge
		row.bom_rate = doc.total_bom_amount
		# Outwork rows from a Purchase Order keep the rate carried from the Quotation
		# (see keep_po_rate); amount follows from it in calculate_taxes_and_totals.
		if not keep_po_rate(self, row):
			row.rate = doc.total_bom_amount


# Sales Order Item value fields set from the BOM by _update_bom_totals.
_DEMO_ROW_VALUE_FIELDS = (
	"rate",
	"amount",
	"gold_bom_rate",
	"diamond_bom_rate",
	"gemstone_bom_rate",
	"other_bom_rate",
	"making_charge",
	"custom_company_owned_amount",
	"custom_customer_supplied_amount",
)


def _zero_demo_row(doc, row):
	"""Demo customer: the Sales Order BOM and its row carry no value.

	Weights, purity and quantities computed by the pricing pass are kept.
	"""
	zero_bom_values(doc)
	for fieldname in _DEMO_ROW_VALUE_FIELDS:
		setattr(row, fieldname, 0)


_TRACKING_BOM_AMOUNT_FIELDS = (
	"gold_bom_amount",
	"diamond_bom_amount",
	"gemstone_bom_amount",
	"other_bom_amount",
	"making_charge",
	"total_bom_amount",
)


def _get_tracking_bom_amounts(self):
	"""Amounts of every Tracking BOM linked on the items, keyed by name, in one query."""
	names = list(
		{
			row.custom_tracking_bom
			for row in self.items
			if row.get("custom_tracking_bom")
		}
	)
	if not names:
		return {}
	return {
		d.name: d
		for d in frappe.get_all(
			"Tracking Bom",
			filters={"name": ["in", names]},
			fields=["name", *_TRACKING_BOM_AMOUNT_FIELDS],
		)
	}


def _tracking_bom_exists(name, ctx):
	"""``frappe.db.exists("Tracking Bom", name)`` answered from the prefetched map.

	A name the bulk query did not return (missing, or matched only by the database's
	case-insensitive collation) is checked exactly as before.
	"""
	if name and name in ctx.tracking_bom_data:
		return True
	return frappe.db.exists("Tracking Bom", name)


def validate_tracking_bom_not_shared(self):
	"""Refuse a row whose Tracking BOM a submitted Sales Order already uses.

	Every save re-points the rows' Tracking BOMs at this Sales Order
	(_link_tracking_boms_to_sales_order). When two orders share one, the later order takes it
	over, and cancelling that order leaves the first order's PMOs linked to a cancelled Sales
	Order: their submit fails with "Cannot link cancelled document". Rows of this same order
	may share one. Only submitted orders count: a draft made from the same Quotation and left
	behind must not block the order that replaces it.
	"""
	names = list(
		{
			row.custom_tracking_bom
			for row in self.items
			if row.get("custom_tracking_bom")
		}
	)
	if not names:
		return

	used_by = {}
	for other in frappe.get_all(
		"Sales Order Item",
		filters={
			"parenttype": "Sales Order",
			"parent": ["!=", self.name or ""],
			"custom_tracking_bom": ["in", names],
			"docstatus": 1,
		},
		fields=["parent", "custom_tracking_bom"],
		order_by="creation asc",
	):
		used_by.setdefault(other.custom_tracking_bom, other.parent)

	messages = [
		_(
			"Row #{0}: Tracking BOM {1} is already used by submitted Sales Order {2}"
		).format(row.idx, row.custom_tracking_bom, used_by[row.custom_tracking_bom])
		for row in self.items
		if row.get("custom_tracking_bom") in used_by
	]
	if messages:
		frappe.throw(
			"<br>".join(messages)
			+ "<br><br>"
			+ _(
				"Each Tracking BOM belongs to one order. Make this Sales Order from a Quotation "
				"with its own Tracking BOMs."
			),
			title=_("Tracking BOM used by another Sales Order"),
		)


def _link_tracking_boms_to_sales_order(self, tracking_bom_names):
	"""Point the rows' Tracking BOMs at this Sales Order in one UPDATE.

	Same values the per-row ``frappe.db.set_value`` wrote. A failure is logged like the per-row
	failures in create_new_bom1 rather than stopping the save.
	"""
	names = list(dict.fromkeys(tracking_bom_names))
	if not names:
		return
	try:
		frappe.db.set_value(
			"Tracking Bom",
			{"name": ["in", names]},
			{
				"bom_type": "Sales Order",
				"reference_doctype": "Sales Order",
				"reference_docname": self.name,
				"gold_rate_with_gst": self.gold_rate_with_gst,
			},
		)
	except Exception:
		frappe.log_error(
			frappe.get_traceback(),
			f"BOM failed — {self.name} linking Tracking BOMs",
		)


def _bulk_update_child_rows(self):
	"""
	Replace N individual set_value calls with a single
	UPDATE … CASE WHEN … END statement.
	"""
	if not self.items:
		return

	child_doctype = self.items[0].doctype
	fields = [
		"bom",
		"bom_no",
		"rate",
		"amount",
		"gold_bom_rate",
		"diamond_bom_rate",
		"gemstone_bom_rate",
		"other_bom_rate",
		"making_charge",
		"custom_company_rm_weight",
		"custom_customer_weight",
	]

	# Build CASE blocks
	cases = {f: [] for f in fields}
	names = []

	for row in self.items:
		n = frappe.db.escape(row.name)
		names.append(n)
		vals = {
			"bom": row.bom or "",
			"bom_no": getattr(row, "bom_no", row.bom) or "",
			"rate": row.rate or 0,
			"amount": row.amount or 0,
			"gold_bom_rate": row.gold_bom_rate or 0,
			"diamond_bom_rate": row.diamond_bom_rate or 0,
			"gemstone_bom_rate": row.gemstone_bom_rate or 0,
			"other_bom_rate": row.other_bom_rate or 0,
			"making_charge": row.making_charge or 0,
			"custom_company_rm_weight": getattr(row, "custom_company_rm_weight", 0)
			or 0,
			"custom_customer_weight": getattr(row, "custom_customer_weight", 0) or 0,
		}
		for f in fields:
			v = frappe.db.escape(str(vals[f]))
			cases[f].append(f"WHEN {n} THEN {v}")

	set_clause = ", ".join(
		f"`{f}` = CASE `name` {' '.join(cases[f])} END" for f in fields
	)
	name_list = ", ".join(names)

	frappe.db.sql(
		f"""
        UPDATE `tab{child_doctype}`
        SET {set_clause}
        WHERE `name` IN ({name_list})
    """
	)


def create_new_bom1(self):
	"""
	Process all BOM rows synchronously with caching.
	No RQ jobs. No chunking. No queue explosion.

	Performance improvements vs original:
	                • _get_company_context  : queried once per serial_no/SO  (was once per row)
	                • _get_making_charge    : queried once per unique combo   (was once per row)
	                • Metal purity lookups  : queried once per (customer, type, touch)
	                • CCP doc               : queried once per customer
	                • Gemstone PL type      : queried once per customer
	                • Child row writes      : 1 bulk UPDATE                  (was N set_value calls)
	"""
	_clear_caches()  # always start fresh — never use stale data from a prior call

	self.total = 0
	ctx = _get_bom_context(self)
	ctx.making_charges_on, ctx.ignore_certification = frappe.db.get_value(
		"Customer",
		self.customer,
		["compute_making_charges_on", "custom_ignore_po_creation_for_certification"],
	) or (None, None)
	ctx.reusable_boms = _get_reusable_so_boms(self)
	# Tracking BOM rows: amounts read in one query (was an exists + get_doc per row) and the
	# Sales Order link written in one UPDATE (was a set_value per row).
	ctx.tracking_bom_data = _get_tracking_bom_amounts(self)
	ctx.tracking_boms_to_link = []
	failures = []

	for i, row in enumerate(self.items):
		# A failed row must leave neither a half-saved BOM behind nor rates
		# computed for a BOM that was never saved.
		row_snapshot = row.as_dict()
		message_count = len(frappe.local.message_log)
		frappe.db.savepoint("so_bom_row")
		try:
			_process_single_row(self, row, ctx)
		except Exception as e:
			try:
				frappe.db.rollback(save_point="so_bom_row")
			except Exception:
				# The savepoint is gone: the database already rolled back the whole
				# transaction (e.g. a deadlock with a concurrent save), so this save
				# cannot continue. Surface the original error, not the savepoint one.
				raise e from None
			row.update(row_snapshot)
			# The failing BOM's own msgprint/throw would otherwise pop up once per
			# row; one summary is shown after the loop instead.
			del frappe.local.message_log[message_count:]
			failures.append(
				{"idx": row.idx, "serial_no": row.serial_no, "error": _short_error(e)}
			)
			frappe.log_error(
				frappe.get_traceback(),
				f"BOM failed — {self.name} row {i} serial_no {row.serial_no}",
			)

	self.flags.bom_failures = failures
	if failures and not self.flags.in_so_bom_job:
		frappe.msgprint(
			get_bom_failure_message(failures),
			title=_("BOM not created for {0} rows").format(len(failures)),
			indicator="orange",
		)
	_link_tracking_boms_to_sales_order(self, ctx.tracking_boms_to_link)
	_bulk_update_child_rows(self)
	if failures:
		# Failed rows must be priced again at Submit, so this order must not
		# count as priced (an older key from a clean save is dropped too).
		forget_bom_pricing(self)
	else:
		remember_bom_pricing(self)
	# frappe.db.set_value(self.doctype, self.name, "total", self.total)
	# frappe.db.commit()
	for row in self.items:
		row.net_amount = flt(row.amount) / flt(row.conversion_factor or 1)
		row.base_amount = flt(row.amount)


# Draft saves with at least this many serial rows create their BOMs in a
# background job (~0.5s per row), so the save returns in seconds instead of
# holding the request and the Sales Order naming lock for minutes.
SO_BOM_BACKGROUND_THRESHOLD = 50
SO_BOM_JOB_PENDING_KEY = "so_bom_job_pending:{}"
SO_BOM_JOB_ID = "so_bom::{}"
SO_BOM_JOB_TIMEOUT = 30 * 60
SO_BOM_JOB_DONE_EVENT = "so_bom_job_done"


def _short_error(e):
	return (
		frappe.utils.strip_html(str(e) or type(e).__name__)
		.split("Note:")[0]
		.strip()[:200]
	)


def get_bom_failure_message(failures):
	rows = "".join(
		f"<tr><td>{f['idx']}</td><td>{frappe.utils.escape_html(f['serial_no'] or '')}</td>"
		f"<td>{frappe.utils.escape_html(f['error'])}</td></tr>"
		for f in failures
	)
	return (
		_("These rows were saved without a BOM and rate:")
		+ "<table class='table table-bordered table-sm mt-2'>"
		+ f"<tr><th>{_('Row')}</th><th>{_('Serial No')}</th><th>{_('Reason')}</th></tr>"
		+ rows
		+ "</table>"
	)


def is_bom_job_pending(sales_order):
	# The flag alone could outlive a worker that was killed before its finally
	# block ran, so the job must also still be queued or running.
	return bool(
		sales_order
		and frappe.cache.get_value(SO_BOM_JOB_PENDING_KEY.format(sales_order))
		and is_job_enqueued(SO_BOM_JOB_ID.format(sales_order))
	)


@frappe.whitelist()
def clear_bom_job_flag(sales_order):
	"""Release a Sales Order whose background BOM job is known to be gone."""
	frappe.only_for("System Manager")
	frappe.cache.delete_value(SO_BOM_JOB_PENDING_KEY.format(sales_order))


# Submit re-prices every BOM (minutes for a large order) unless the order is
# exactly as it was when last priced, at most this long ago.
SO_BOM_PRICED_KEY = "so_bom_priced:{}"
SO_BOM_PRICING_VALID_FOR = 30 * 60

_BOM_PRICING_HEADER_FIELDS = (
	"customer",
	"company",
	"sales_type",
	"gold_rate",
	"gold_rate_with_gst",
	"custom_precision",
	"custom_precision_for_stone",
	"custom_precision_for_gemstone",
	"custom_parent_sales_order",
	"custom_diamond_quality",  # copied into every row's diamonds while pricing
)
_BOM_PRICING_ROW_FIELDS = (
	"serial_no",
	"item_code",
	"diamond_quality",
	"bom",
	"custom_tracking_bom",
)
_BOM_PRICING_ROW_NUMBERS = ("qty", "rate")


def _normalized(value):
	# The same order arrives as DB values on save and as browser JSON on submit
	# (0 vs 0.0, "" vs None), so values are compared in one canonical form.
	if value in (None, ""):
		return None
	if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
		return flt(value, 6)
	return str(value)


def _bom_pricing_fingerprint(self):
	data = [[_normalized(self.get(f)) for f in _BOM_PRICING_HEADER_FIELDS]]
	for row in self.items:
		if row.get("custom_is_subcontracting_charge_row"):
			continue  # rebuilt by add_hybrid_outwork_row on every save
		data.append(
			[_normalized(row.get(f)) for f in _BOM_PRICING_ROW_FIELDS]
			+ [flt(row.get(f), 6) for f in _BOM_PRICING_ROW_NUMBERS]
		)
	return hashlib.sha1(json.dumps(data).encode()).hexdigest()


def remember_bom_pricing(self):
	key = SO_BOM_PRICED_KEY.format(self.name)
	# Taken from the final committed values, so it matches what submit receives.
	frappe.db.after_commit.add(
		lambda: frappe.cache.set_value(
			key, _bom_pricing_fingerprint(self), expires_in_sec=SO_BOM_PRICING_VALID_FOR
		)
	)


def forget_bom_pricing(self):
	frappe.cache.delete_value(SO_BOM_PRICED_KEY.format(self.name))


def is_bom_pricing_current(self):
	if self.sales_type == "Hybrid":
		# The Subcontracting Charges row is rebuilt from per-row supplied amounts
		# that only pricing sets (the previous save zeroes them), so a Hybrid
		# order must always be priced.
		return False
	return frappe.cache.get_value(
		SO_BOM_PRICED_KEY.format(self.name)
	) == _bom_pricing_fingerprint(self)


def onload(self, method=None):
	# Lets the form disable Save/Submit while the background job holds this
	# Sales Order; a request sent anyway would wait on the job's row lock and
	# fail with a lock timeout before any validation could explain why.
	if self.flags.bom_job_enqueued or is_bom_job_pending(self.name):
		self.set_onload("bom_job_pending", 1)


def validate_no_pending_bom_job(self):
	if (
		not self.flags.in_so_bom_job
		and not self.is_new()
		and is_bom_job_pending(self.name)
	):
		frappe.throw(
			_(
				"BOMs for this Sales Order are still being created in the background. "
				"Please wait for the form to refresh, then try again."
			),
			title=_("BOM creation in progress"),
		)


def should_create_boms_in_background(self):
	if self.flags.in_so_bom_job or self.docstatus != 0 or frappe.flags.in_test:
		return False
	rows = sum(1 for row in self.items if row.serial_no and not row.custom_tracking_bom)
	return rows >= SO_BOM_BACKGROUND_THRESHOLD


def enqueue_bom_creation(self):
	key = SO_BOM_JOB_PENDING_KEY.format(self.name)
	self.flags.bom_job_enqueued = True  # read by onload, which runs before the commit
	# deduplicate only sees jobs already in the queue, and this one is pushed
	# after commit, so a second save of the order in the same request must not
	# queue it again.
	queued = frappe.flags.so_bom_jobs_queued = frappe.flags.so_bom_jobs_queued or set()
	if self.name in queued:
		return
	queued.add(self.name)
	# Marked pending only once this save is committed, so a failed save never
	# leaves the Sales Order locked.
	frappe.db.after_commit.add(
		lambda: frappe.cache.set_value(
			key, 1, expires_in_sec=SO_BOM_JOB_TIMEOUT + 5 * 60
		)
	)
	frappe.enqueue(
		"jewellery_erpnext.jewellery_erpnext.doc_events.sales_order.create_boms_in_background",
		queue="long",
		timeout=SO_BOM_JOB_TIMEOUT,
		job_id=SO_BOM_JOB_ID.format(self.name),
		deduplicate=True,
		enqueue_after_commit=True,
		sales_order=self.name,
		user=frappe.session.user,
	)
	frappe.msgprint(
		_(
			"BOMs and rates for {0} rows are being created in the background. "
			"This form will refresh when they are ready."
		).format(
			sum(
				1 for row in self.items if row.serial_no and not row.custom_tracking_bom
			)
		),
		alert=True,
		indicator="blue",
	)


def create_boms_in_background(sales_order, user=None):
	"""Re-save the Sales Order with BOM creation run inline (see before_validate)."""
	# Frappe retries a job (RetryBackgroundJobError below) without its user, so a
	# retry would otherwise save the order and its BOMs as Administrator.
	if user and frappe.session.user != user:
		frappe.set_user(user)
	failures, error = [], None
	try:
		doc = frappe.get_doc("Sales Order", sales_order)
		if doc.docstatus == 0:
			doc.flags.in_so_bom_job = True
			doc.save(ignore_permissions=True)
			failures = doc.flags.bom_failures or []
		frappe.db.commit()
	except Exception as e:
		frappe.db.rollback()
		if isinstance(e, (frappe.QueryDeadlockError, frappe.QueryTimeoutError)) or (
			frappe.db.is_deadlocked(e) or frappe.db.is_timedout(e)
		):
			# Let execute_job retry the whole job; it is safe to repeat because a
			# re-save reuses the order's own draft BOMs. The flag stays set and the
			# job keeps its id, so the order remains locked while it retries.
			raise frappe.RetryBackgroundJobError from e
		error = _short_error(e)
		frappe.log_error(title=f"Background BOM creation failed — {sales_order}")
	frappe.cache.delete_value(SO_BOM_JOB_PENDING_KEY.format(sales_order))

	frappe.publish_realtime(
		SO_BOM_JOB_DONE_EVENT,
		{
			"sales_order": sales_order,
			"error": error,
			"failures": len(failures),
			"failure_message": get_bom_failure_message(failures) if failures else None,
		},
		user=user,
	)


def create_sales_order_bom(self, row, diamond_grade_data):
	doc = frappe.copy_doc(frappe.get_doc("BOM", row.quotation_bom))
	# doc = get_mapped_doc(
	# 	"BOM",
	# 	row.quotation_bom,
	# 	{
	# 		"BOM": {
	# 			"doctype": "BOM",
	# 		}
	# 	},
	# 	ignore_permissions=True,
	# )
	try:
		doc.custom_creation_doctype = self.doctype
		doc.is_default = 0
		doc.is_active = 1
		doc.bom_type = "Sales Order"
		doc.gold_rate_with_gst = self.gold_rate_with_gst
		doc.customer = self.customer
		doc.selling_price_list = self.selling_price_list
		doc.reference_doctype = "Sales Order"
		doc.reference_docname = self.name
		doc.custom_creation_docname = None
		# doc.save(ignore_permissions=True)
		for diamond in doc.diamond_detail:
			if row.diamond_grade:
				diamond.diamond_grade = row.diamond_grade
				diamond.quality = self.custom_diamond_quality

			else:
				if not diamond_grade_data.get(row.diamond_quality):
					diamond_grade_data[row.diamond_quality] = frappe.db.get_value(
						"Customer Diamond Grade",
						{
							"parent": doc.customer,
							"diamond_quality": row.diamond_quality,
						},
						"diamond_grade_1",
					)

				diamond.diamond_grade = diamond_grade_data.get(row.diamond_quality)
			if row.diamond_quality:
				diamond.quality = row.diamond_quality

		# This Save will Call before_save and validate method in BOM and Rates Will be Calculated as diamond_quality is calculated too
		doc.save(ignore_permissions=True)
		doc.db_set("custom_creation_docname", self.name)
		row.bom = doc.name
		row.gold_bom_rate = doc.gold_bom_amount
		row.diamond_bom_rate = doc.diamond_bom_amount
		row.gemstone_bom_rate = doc.gemstone_bom_amount
		row.other_bom_rate = doc.other_bom_amount
		row.making_charge = doc.making_charge
		row.bom_rate = doc.total_bom_amount
		row.rate = doc.total_bom_amount
		# frappe.msgprint(f"{row.rate}HERE13")
		self.total = doc.total_bom_amount
		# frappe.throw(f"{self.total}")
	except Exception as e:
		frappe.logger("utils").exception(e)
		frappe.log_error(
			title=f"Error while creating Sales Order from {row.quotation_bom}",
			message=str(e),
		)
		frappe.throw(_("Row {0} {1}").format(row.idx, e))


def validate_snc(self):
	# One UPDATE for every serial on the order instead of one per row (an order carries
	# up to ~360). Still a raw write like before: no Serial No hooks run.
	serial_nos = list({row.serial_no for row in self.items if row.serial_no})
	if not serial_nos:
		return
	status = "Active" if self.docstatus == 2 else "Reserved"
	set_value_for_names("Serial No", serial_nos, {"status": status})


def submit_bom(self):
	for row in self.items:
		if row.bom:
			bom_doc = frappe.get_doc("BOM", row.bom)
			if bom_doc.docstatus == 0:
				bom_doc.submit()
			# frappe.enqueue(enqueue_submit_bom, job_name="Submitting SO BOM", bom=row.bom)


# def enqueue_submit_bom(bom):
# 	bom_doc = frappe.get_doc("BOM", bom)
# 	if bom_doc.docstatus == 0:
# 		bom_doc.submit()


def cancel_bom(self):
	# The BOM is NOT deactivated: the old code loaded it and set is_active = 0 but never
	# saved, so the load was wasted. Whether a cancel should deactivate the BOM is a
	# business decision, not made here.
	for row in self.items:
		if row.bom:
			row.bom = ""


def validate_serial_number(self):
	# The duplicate-serial check (serial already on a submitted Sales Order) is
	# disabled, so its per-row lookup is not run: it took ~60 ms per row and its
	# result was never used.
	return


def set_warehouse_from_serial_no(self):
	if not self.set_warehouse:
		for row in self.items:
			if row.serial_no:
				warehouse = frappe.db.get_value("Serial No", row.serial_no, "warehouse")
				if warehouse:
					self.set_warehouse = warehouse
					for r in self.items:
						if not r.warehouse:
							r.warehouse = warehouse
					break
			# if existing:
			# 	so_name = existing[0].parent
			# 	frappe.throw(f"Serial No {row.serial_no} is already used in submitted Sales Order {so_name}.")


@frappe.whitelist()
def fill_items_from_serial_no(serial_nos):
	"""Item values for rows that carry only a serial_no (e.g. from the grid's CSV upload).

	Only what the form needs to save is fetched, in two bulk queries; the full
	item details (price, taxes, defaults) are filled by set_missing_values on
	save, and rates come from the BOM there. Running get_item_details per row
	here took ~25s for 300 rows.
	"""
	frappe.has_permission("Sales Order", "create", throw=True)
	frappe.has_permission("Serial No", "read", throw=True)
	frappe.has_permission("Item", "read", throw=True)

	# Results are keyed by the text the client sent, which may differ from the
	# stored name in case or surrounding spaces (the name lookup ignores both).
	serial_nos = list(dict.fromkeys(frappe.parse_json(serial_nos) or []))
	requested = {s: s.strip() for s in serial_nos if s and s.strip()}
	if not requested:
		return {"details": {}, "missing": serial_nos}

	# get_list, not get_all: the per-row lookup this replaces applied the user's
	# User Permissions, so a serial or item outside them is reported as missing.
	serials = frappe.get_list(
		"Serial No",
		filters={"name": ["in", list(set(requested.values()))]},
		fields=["name", "item_code", "custom_bom_no", "custom_gross_wt", "warehouse"],
		limit_page_length=0,
	)
	item_codes = list({d.item_code for d in serials if d.item_code})
	items = (
		{
			d.name: d
			for d in frappe.get_list(
				"Item",
				filters={"name": ["in", item_codes]},
				limit_page_length=0,
				fields=[
					"name",
					"item_name",
					"description",
					"item_group",
					"stock_uom",
					"is_stock_item",
					"gst_hsn_code",
					"image",
					"grant_commission",
				],
			)
		}
		if item_codes
		else {}
	)

	found = {}
	for d in serials:
		item = items.get(d.item_code)
		if not item:
			continue

		found[d.name.casefold()] = {
			"serial_no": d.name,
			"item_code": item.name,
			"item_name": item.item_name,
			"description": item.description,
			"item_group": item.item_group,
			"stock_uom": item.stock_uom,
			"uom": item.stock_uom,
			"conversion_factor": 1,
			"is_stock_item": item.is_stock_item,
			"gst_hsn_code": item.gst_hsn_code,
			"image": item.image,
			"grant_commission": item.grant_commission,
			"bom": d.custom_bom_no,
			"custom_gross_weight": d.custom_gross_wt,
			"warehouse": d.warehouse,
		}

	details = {
		sent: found[stripped.casefold()]
		for sent, stripped in requested.items()
		if stripped.casefold() in found
	}
	return {"details": details, "missing": [s for s in serial_nos if s not in details]}


@frappe.whitelist()
def xl_preview_sales_order(docname):
	# openpyxl is only needed by this one export, so it is imported lazily rather than at
	# module level — the module is loaded on every Sales Order save.
	from io import BytesIO

	from openpyxl import Workbook
	from openpyxl.styles import Alignment, Font
	from openpyxl.utils import get_column_letter

	doc = frappe.get_doc("Sales Order", docname)
	rows_diamond = []

	# Excel columns (Diamond Rate pehle, Diamond Amount baadme shift kiya hai)
	columns = [
		"Index",
		"Item Code",
		"Serial No",
		"Item Name",
		"Diamond Quality",
		"PCS",
		"Diamond Weight",
		"Average",
		"Total Cts",
		"Grams",
		"Total Diamond Rate",
		"Diamond Amount",
		"Gross Weight",
		"Gemstone Weight",
		"Other Weight",
		"Gold Rate",
		"Net Weight",
		"Gold Amount",
		"Customer Purity",
		"Chain Weight",
		"Chain Amount",
		"Chain Purity",
		"Per Gram MC",
		"Chain MC",
		"Chain Wastage %",
		"Chain Wastage Amount",
		"Jewellery Per Gram MC",
		"Jewellery MC",
		"Gold Wastage %",
		"Jewellery Wastage",
		"Gemstone Pcs",
		"Gemstone Cts",
		"Gemstone Amount",
		"Cert Charge",
		"Hallmark Charge",
		"Total Amt",
	]

	# --- Populate rows_diamond ---
	for item in doc.items:
		#  New logic for BOM selection
		bom_name = None
		if item.custom_tracking_bom:
			bom_name = item.custom_tracking_bom
		elif (
			hasattr(item, "bom") and item.bom
		):  # Check if BOM field exists in Sales Order Item
			bom_name = item.bom

		if not bom_name:
			continue  # Skip if no BOM found

		bom_doc = frappe.get_doc("BOM", bom_name)

		total_qty = sum([float(d.quantity or 0) for d in bom_doc.diamond_detail])
		# frappe.throw(f"{total_qty}")
		grams = total_qty * 0.2

		gross_weight = float(bom_doc.gross_weight or 0)
		gross_weight = round(gross_weight, 2)

		gemstone_weight = float(bom_doc.total_gemstone_weight_in_gms or 0)
		other_weight = float(bom_doc.other_weight or 0)
		net_weight = float(bom_doc.metal_and_finding_weight or 0)

		gemstone_pcs_rows = (
			[float(g.pcs or 0) for g in bom_doc.gemstone_detail]
			if bom_doc.gemstone_detail
			else []
		)
		gemstone_cts_rows = (
			[float(g.quantity or 0) for g in bom_doc.gemstone_detail]
			if bom_doc.gemstone_detail
			else []
		)
		gemstone_amount_rows = (
			[
				float(g.gemstone_rate_for_specified_quantity or 0)
				for g in bom_doc.gemstone_detail
			]
			if bom_doc.gemstone_detail
			else []
		)

		chain_weight_val, chain_mc_val, chain_wastage_val = 0.0, 0.0, 0.0
		chain_weight, chain_amount, chain_mc, chain_wastage, chain_purity = (
			0,
			0,
			0,
			0,
			0,
		)
		per_gram_mc, chain_wastage_amount = 0, 0
		net_weight_from_findings = 0.0

		if bom_doc.finding_detail:
			for f in bom_doc.finding_detail:
				qty = float(f.quantity or 0)
				if f.finding_category and f.finding_category.lower() == "chains":
					chain_weight_val += qty
					chain_purity = float(f.customer_metal_purity or 0)
					per_gram_mc = float(f.making_rate or 0)
					# frappe.throw(f"{per_gram_mc}")
					chain_mc_val = float(f.making_amount or 0)
					chain_wastage_val = float(f.wastage_rate or 0)
				else:
					net_weight_from_findings += qty

		net_weight_display = net_weight + net_weight_from_findings

		#  Net Weight se chain weight minus karna ---
		if chain_weight > 0:
			net_weight_display = net_weight_display - chain_weight

		if bom_doc.metal_detail:
			customer_metal_purity = float(
				bom_doc.metal_detail[0].customer_metal_purity or 0
			)
			gold_wastage = float(bom_doc.metal_detail[0].wastage_rate or 0)
			jewellery_per_gram_mc = float(bom_doc.metal_detail[0].making_rate or 0)
		else:
			customer_metal_purity, gold_wastage, jewellery_per_gram_mc = 0.0, 0, 0

		quotation_gold_rate = float(doc.gold_rate or 0)
		calculated_gold_rate = (quotation_gold_rate * customer_metal_purity) / 100
		calculated_gold_rate = float(f"{calculated_gold_rate:.2f}")  # Always 2 decimals
		# --- FIXED CHAIN AMOUNT CALCULATION ---
		if chain_weight_val > 0:
			chain_weight = chain_weight_val
			quotation_gold_rate = float(doc.gold_rate or 0)
			# chain_amount = (quotation_gold_rate * chain_purity / 100) * chain_weight
			chain_amount = chain_weight * calculated_gold_rate
			chain_mc = chain_mc_val
			# per_gram_mc = float(f.making_rate or 0)
			chain_wastage = chain_wastage_val
			chain_wastage_amount = (
				(chain_amount * chain_wastage_val) if chain_wastage_val else 0
			)

		cert_charge = float(bom_doc.certification_amount or 0)
		hallmark_charge = float(bom_doc.hallmarking_amount or 0)

		for i, diamond in enumerate(bom_doc.diamond_detail):
			pcs = float(diamond.pcs or 0)
			qty = float(diamond.quantity or 0)  #
			qty = float(f"{qty:.2f}")
			# total_qty = sum([float(diamond.quantity or 0)])
			avg = (qty / pcs) if pcs else 0
			rate = float(diamond.total_diamond_rate or 0)
			# diamond_amount = rate * qty
			diamond_amount = diamond.diamond_rate_for_specified_quantity

			gold_amount_val = (
				calculated_gold_rate * bom_doc.metal_weight if i == 0 else 0
			)
			# gold_amount_val = calculated_gold_rate * net_weight_display if i == 0 else 0
			jewellery_wastage_val = (
				gold_amount_val * (gold_wastage / 100) if i == 0 else 0
			)

			gemstone_pcs_val = gemstone_pcs_rows[i] if i < len(gemstone_pcs_rows) else 0
			gemstone_cts_val = gemstone_cts_rows[i] if i < len(gemstone_cts_rows) else 0
			gemstone_amount_val = (
				gemstone_amount_rows[i] if i < len(gemstone_amount_rows) else 0
			)

			jewellery_mc_val = (
				net_weight_display * jewellery_per_gram_mc if i == 0 else 0
			)

			total_amt = (
				hallmark_charge
				+ cert_charge
				+ jewellery_mc_val
				+ gemstone_amount_val
				+ gold_amount_val
				+ jewellery_wastage_val
				+ diamond_amount
			)

			rows_diamond.append(
				[
					item.idx if i == 0 else "",
					item.item_code if i == 0 else "",
					item.serial_no if i == 0 else "",
					bom_doc.item_category if i == 0 else "",
					item.diamond_quality,
					pcs,
					f"{qty:.2f}",
					f"{avg:.3f}",  #
					round(total_qty, 3) if (i == 0 and total_qty != 0) else "",
					round(grams, 2) if (i == 0 and grams != 0) else "",
					round(rate, 2),  #
					round(diamond_amount, 2),  #
					round(gross_weight, 2) if (i == 0 and gross_weight != 0) else "",
					round(gemstone_weight, 2)
					if (i == 0 and gemstone_weight != 0)
					else "",
					round(other_weight, 2) if (i == 0 and other_weight != 0) else "",
					f"{calculated_gold_rate:.2f}" if i == 0 else "",
					bom_doc.metal_weight if i == 0 else "",
					f"{gold_amount_val:.2f}" if i == 0 else "",
					customer_metal_purity if i == 0 else "",
					round(chain_weight, 2) if i == 0 else "",
					round(chain_amount, 2) if i == 0 else "",
					chain_purity if i == 0 else "",
					round(per_gram_mc, 2) if i == 0 else "",
					round(chain_mc, 2) if i == 0 else "",
					round(chain_wastage, 2) if i == 0 else "",
					round(chain_wastage_amount, 2) if i == 0 else "",
					round(jewellery_per_gram_mc, 2) if i == 0 else "",
					round(jewellery_mc_val, 2) if i == 0 else "",
					round(gold_wastage, 2) if i == 0 else "",
					round(jewellery_wastage_val, 2) if i == 0 else "",
					gemstone_pcs_val if gemstone_pcs_val != 0 else "",
					round(gemstone_cts_val, 2) if gemstone_cts_val != 0 else "",
					round(gemstone_amount_val, 2) if gemstone_amount_val != 0 else "",
					round(cert_charge, 2) if i == 0 else "",
					round(hallmark_charge, 2) if i == 0 else "",
					round(total_amt, 2),
				]
			)

	# --- SUM ROW ---
	sum_row = [""] * len(columns)
	sum_row[5] = round(sum(float(r[5] or 0) for r in rows_diamond), 2)
	sum_row[6] = round(sum(float(r[6] or 0) for r in rows_diamond), 2)
	sum_row[8] = round(sum(float(r[8] or 0) for r in rows_diamond), 2)
	sum_row[10] = round(
		sum(float(r[10] or 0) for r in rows_diamond), 2
	)  # Total Diamond Rate
	sum_row[11] = round(
		sum(float(r[11] or 0) for r in rows_diamond), 2
	)  # Diamond Amount
	sum_row[12] = round(sum(float(r[12] or 0) for r in rows_diamond), 2)
	sum_row[13] = round(sum(float(r[13] or 0) for r in rows_diamond), 2)
	sum_row[14] = round(sum(float(r[14] or 0) for r in rows_diamond), 2)
	sum_row[16] = round(sum(float(r[16] or 0) for r in rows_diamond), 3)
	sum_row[17] = round(sum(float(r[17] or 0) for r in rows_diamond), 2)
	sum_row[19] = round(sum(float(r[19] or 0) for r in rows_diamond), 3)
	sum_row[20] = round(sum(float(r[20] or 0) for r in rows_diamond), 2)
	sum_row[23] = round(sum(float(r[23] or 0) for r in rows_diamond), 2)
	sum_row[25] = round(sum(float(r[25] or 0) for r in rows_diamond), 2)
	sum_row[27] = round(
		sum(float(r[27] or 0) for r in rows_diamond), 2
	)  #  Jewellery MC total
	sum_row[29] = round(sum(float(r[29] or 0) for r in rows_diamond), 2)
	sum_row[30] = round(sum(float(r[30] or 0) for r in rows_diamond), 2)
	sum_row[31] = round(sum(float(r[31] or 0) for r in rows_diamond), 2)
	sum_row[32] = round(sum(float(r[32] or 0) for r in rows_diamond), 2)
	sum_row[33] = round(sum(float(r[33] or 0) for r in rows_diamond), 2)
	sum_row[34] = round(sum(float(r[34] or 0) for r in rows_diamond), 2)
	sum_row[35] = round(sum(float(r[35] or 0) for r in rows_diamond), 2)

	rows_diamond.append(sum_row)

	# --- Create Workbook ---
	wb = Workbook()
	ws = wb.active
	ws.title = "Diamond Detail"

	# --- Add Company Name ---
	company_name = "M/S. GURUKRUPA EXPORT PVT LIMITED"
	ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(columns))
	cell = ws.cell(row=1, column=1, value=company_name)
	cell.font = Font(bold=True, size=15)
	cell.alignment = Alignment(horizontal="center", vertical="center")

	# --- Add Headers ---
	for col_num, column_title in enumerate(columns, 1):
		c = ws.cell(row=2, column=col_num, value=column_title)
		c.font = Font(bold=True)
		c.alignment = Alignment(horizontal="center", vertical="center")

	# --- Add Data Rows ---
	for row_num, row_data in enumerate(rows_diamond, 3):
		for col_num, cell_value in enumerate(row_data, 1):
			ws.cell(row=row_num, column=col_num, value=cell_value)

	# --- Auto column width ---
	for i, column in enumerate(columns, 1):
		ws.column_dimensions[get_column_letter(i)].width = 15

	# --- Save to BytesIO and Download ---
	output = BytesIO()
	wb.save(output)
	output.seek(0)
	frappe.local.response.filecontent = output.read()
	frappe.local.response.filename = f"Diamond_Detail_SO_{docname}.xlsx"
	frappe.local.response.type = "download"


@frappe.whitelist()
def get_customer_approval_data(customer_approval_data):
	doc = frappe.get_doc("Customer Approval", customer_approval_data)
	return doc


@frappe.whitelist()
def customer_approval_filter(doctype, txt, searchfield, start, page_len, filters):
	CustomerApproval = frappe.qb.DocType("Customer Approval")
	StockEntry = frappe.qb.DocType("Stock Entry")

	query = (
		frappe.qb.from_(CustomerApproval)
		.left_join(StockEntry)
		.on(CustomerApproval.name == StockEntry.custom_customer_approval_reference)
		.select(CustomerApproval.name)
		.where(
			(
				(StockEntry.custom_customer_approval_reference != CustomerApproval.name)
				| (StockEntry.custom_customer_approval_reference.isnull())
			)
			& (CustomerApproval.docstatus == 1)
			& (CustomerApproval[searchfield].like(f"%{txt}%"))
		)
	)

	if filters.get("date"):
		query = query.where(CustomerApproval.date == filters["date"])

	dialoge_filter = query.run(as_dict=True)

	return dialoge_filter


OTHER_WEIGHT_INVOICE_ITEM = "Other Weight"

# Outwork: these invoice item rows all show the same amount -- the sum of the Edit BOM
# making (metal + finding), diamond and gemstone amounts over the order's items.
# Compared case-insensitively: the item codes exist as e.g. "Subcontracting income".
OUTWORK_CHARGE_INVOICE_ITEMS = (
	"hallmarking charges",
	"subcontracting income",
	"diamond certification charges",
)


def _set_outwork_charge_rows_amount(self, precision):
	rows = [
		r
		for r in self.get("custom_invoice_item") or []
		if (r.item_code or "").strip().lower() in OUTWORK_CHARGE_INVOICE_ITEMS
	]
	if not rows:
		return

	total = 0
	for item in self.items:
		if not item.bom:
			continue
		bom = frappe.get_doc("BOM", item.bom)
		bom_amount = (
			sum(flt(r.making_amount) for r in bom.metal_detail)
			+ sum(flt(r.making_amount) for r in bom.finding_detail)
			+ sum(
				flt(r.diamond_rate_for_specified_quantity) for r in bom.diamond_detail
			)
			+ sum(
				flt(r.gemstone_rate_for_specified_quantity) for r in bom.gemstone_detail
			)
		)
		total += bom_amount * flt(item.qty)

	total = flt(total, precision or 2)
	for r in rows:
		r.amount = total
		r.rate = flt(total / r.qty, precision or 2) if flt(r.qty) else 0
		r.tax_amount = flt(total * flt(r.tax_rate) / 100, precision or 2)
		r.amount_with_tax = total + r.tax_amount


def validate_item_dharm(self):
	precision = frappe.db.get_value(
		"Customer", self.customer, "custom_precision_variable"
	)
	allowed = (
		"Outright",
		"Outwork",
		"Certification",
		"Branch Sales",
		"Repairing",
		"Hybrid",
	)
	if self.sales_type in allowed:
		if self.sales_type == "Hybrid" and self.company not in HYBRID_ENABLED_COMPANIES:
			frappe.throw(
				_("Hybrid Sales Type is not yet enabled for company {0}").format(
					self.company
				)
			)

		customer_payment_term_name = frappe.db.get_value(
			"Customer Payment Terms", {"customer": self.customer}
		)
		if not customer_payment_term_name and is_demo_customer(self.customer):
			# Demo customer without Customer Payment Terms: no invoice lines to build.
			self.set("custom_invoice_item", [])
			return

		customer_payment_term_doc = frappe.get_doc(
			"Customer Payment Terms",
			customer_payment_term_name or {"customer": self.customer},
		)

		e_invoice_items = []

		# Prepare invoice items as before
		for row in customer_payment_term_doc.customer_payment_details:
			item_type = row.item_type
			e_invoice_item = frappe.get_doc("E Invoice Item", item_type)

			if self.sales_type == "Hybrid":
				# Hybrid carries no tax_rate of its own — job-work item
				# types (repair/labour, used for customer-supplied
				# material) get the Outwork rate, everything else
				# (owned material, making, hallmarking, certification)
				# gets the Outright rate.
				lookup_sales_type = (
					"Outwork"
					if (e_invoice_item.is_for_repair or e_invoice_item.is_for_labour)
					else "Outright"
				)
			else:
				lookup_sales_type = self.sales_type

			matched_sales_type_row = None
			for st_row in e_invoice_item.sales_type:
				if st_row.sales_type == lookup_sales_type:
					matched_sales_type_row = st_row
					break

			if self.sales_type and not matched_sales_type_row:
				continue

			e_invoice_items.append(
				{
					"item_type": item_type,
					"is_for_metal": e_invoice_item.is_for_metal,
					"is_for_hallmarking": e_invoice_item.is_for_hallmarking,
					"is_for_certification": e_invoice_item.is_for_certification,
					"is_for_labour": e_invoice_item.is_for_labour,
					"is_for_diamond": e_invoice_item.is_for_diamond,
					"diamond_type": e_invoice_item.diamond_type,
					"is_for_making": e_invoice_item.is_for_making,
					"is_for_finding": e_invoice_item.is_for_finding,
					"is_for_finding_making": e_invoice_item.is_for_finding_making,
					"is_for_gemstone": e_invoice_item.is_for_gemstone,
					"metal_type": e_invoice_item.metal_type,
					"metal_purity": e_invoice_item.metal_purity,
					"uom": e_invoice_item.uom,
					"finding_category": e_invoice_item.finding_category,
					"tax_rate": matched_sales_type_row.tax_rate
					if matched_sales_type_row
					else 0,
					"is_for_repair": e_invoice_item.is_for_repair,
				}
			)

		self.set("custom_invoice_item", [])
		aggregated_metal_items = {}
		aggregated_metal_labour_items = {}
		aggregated_metal_making_items = {}
		aggregated_hallmarking_items = {}
		aggregated_certification_items = {}
		aggregated_diamond_items = {}
		aggregated_gemstone_items = {}
		aggregated_finding_items = {}
		aggregated_finding_making_items = {}
		aggregated_repairing_items = {}
		for item in self.items:
			bom_doc = None
			if item.bom:
				bom_doc = frappe.get_doc("BOM", item.bom)
			item.custom_gross_weight = bom_doc.gross_weight if bom_doc else None
			if bom_doc:
				if bom_doc.hallmarking_amount:
					# frappe.throw("hii")
					for e_item in e_invoice_items:
						if e_item["is_for_hallmarking"]:
							key = (e_item["item_type"], e_item["uom"])

							if key not in aggregated_hallmarking_items:
								aggregated_hallmarking_items[key] = {
									"item_code": e_item["item_type"],
									"item_name": e_item["item_type"],
									"uom": e_item["uom"],
									"qty": 0,
									"amount": 0,
									"tax_rate": e_item["tax_rate"],
									"tax_amount": 0,
									"amount_with_tax": 0,
									"delivery_date": self.delivery_date,
								}

							aggregated_hallmarking_items[key][
								"amount"
							] += bom_doc.hallmarking_amount
							# frappe.msgprint(f"hii{bom_doc.hallmarking_amount}")
							aggregated_hallmarking_items[key]["qty"] += 1
							if bom_doc.item_category == "Earrings":
								aggregated_hallmarking_items[key]["qty"] += 1
							tax_rate_decimal = (
								aggregated_hallmarking_items[key]["tax_rate"] / 100
							)
							aggregated_hallmarking_items[key]["tax_amount"] += (
								bom_doc.hallmarking_amount * tax_rate_decimal
							)

							aggregated_hallmarking_items[key]["amount_with_tax"] = (
								aggregated_hallmarking_items[key]["amount"]
								+ aggregated_hallmarking_items[key]["tax_amount"]
							)

				if bom_doc.certification_amount:
					# frappe.throw("hii")
					for e_item in e_invoice_items:
						if e_item["is_for_certification"]:
							key = (e_item["item_type"], e_item["uom"])
							if key not in aggregated_certification_items:
								aggregated_certification_items[key] = {
									"item_code": e_item["item_type"],
									"item_name": e_item["item_type"],
									"uom": e_item["uom"],
									"qty": 0,
									"amount": 0,
									"tax_rate": e_item["tax_rate"],
									"tax_amount": 0,
									"amount_with_tax": 0,
									"delivery_date": self.delivery_date,
								}
							aggregated_certification_items[key][
								"amount"
							] += bom_doc.certification_amount
							# frappe.msgprint(f"hii{bom_doc.certification_amount}")
							aggregated_certification_items[key]["qty"] += 1
							tax_rate_decimal = (
								aggregated_certification_items[key]["tax_rate"] / 100
							)
							aggregated_certification_items[key]["tax_amount"] += (
								bom_doc.certification_amount * tax_rate_decimal
							)

							aggregated_certification_items[key]["amount_with_tax"] = (
								aggregated_certification_items[key]["amount"]
								+ aggregated_certification_items[key]["tax_amount"]
							)
				for metal in bom_doc.metal_detail:
					if not metal.is_customer_item:
						# frappe.msgprint(f"hkhii{metal.metal_touch},{metal.stock_uom},{metal.metal_type})")
						for e_item in e_invoice_items:
							if (
								e_item["is_for_metal"]
								and metal.metal_type == e_item["metal_type"]
								and metal.metal_touch == e_item["metal_purity"]
								and metal.stock_uom == e_item["uom"]
							):
								key = (e_item["item_type"], e_item["uom"])

								if key not in aggregated_metal_items:
									aggregated_metal_items[key] = {
										"item_code": e_item["item_type"],
										"item_name": e_item["item_type"],
										"uom": e_item["uom"],
										"qty": 0,
										"amount": 0,
										"tax_rate": e_item["tax_rate"],
										"tax_amount": 0,
										"amount_with_tax": 0,
										"delivery_date": self.delivery_date,
									}

								multiplied_qty = metal.quantity * item.qty

								# metal_rate = metal.se_rate if self.company == "KG GK Jewellers Private Limited" and self.customer == "GJCU0009" else metal.rate
								# making_amount=metal.making_amount
								metal_rate = metal.rate
								metal_amount = round(
									metal_rate * multiplied_qty, precision
								)
								# Sum quantities and amounts
								aggregated_metal_items[key]["qty"] += multiplied_qty
								aggregated_metal_items[key]["amount"] += metal_amount
								# frappe.throw(f"hiii")

								# Calculate tax amount
								tax_rate_decimal = (
									aggregated_metal_items[key]["tax_rate"] / 100
								)
								aggregated_metal_items[key]["tax_amount"] += (
									metal_amount * tax_rate_decimal
								)

								aggregated_metal_items[key]["amount_with_tax"] = (
									aggregated_metal_items[key]["amount"]
									+ aggregated_metal_items[key]["tax_amount"]
								)
								break

						for e_item in e_invoice_items:
							if (
								e_item["is_for_making"]
								and metal.metal_type == e_item["metal_type"]
								and metal.metal_touch == e_item["metal_purity"]
								and metal.stock_uom == e_item["uom"]
							):
								key = (e_item["item_type"], e_item["uom"])

								if key not in aggregated_metal_making_items:
									aggregated_metal_making_items[key] = {
										"item_code": e_item["item_type"],
										"item_name": e_item["item_type"],
										"uom": e_item["uom"],
										"qty": 0,
										"rate": metal.making_rate,  # initial rate, will be overwritten with average later
										"amount": 0,
										"tax_rate": e_item["tax_rate"],
										"tax_amount": 0,
										"amount_with_tax": 0,
										"delivery_date": self.delivery_date,
									}

								# is_per_pc = (
								# 	flt(metal.making_rate) > 0
								# 	and abs(flt(metal.making_amount) - flt(metal.making_rate)) < 0.01
								# )
								# if is_per_pc:
								# 	frappe.msgprint(f"oiuhgvbjb{metal.making_amount},{metal.making_rate}")
								multiplied_qty = metal.quantity * item.qty
								metal_making_amount = round(
									metal.making_amount * item.qty
									+ (metal.wastage_amount * item.qty),
									precision,
								)
								aggregated_metal_making_items[key][
									"qty"
								] += multiplied_qty
								# frappe.msgprint(f"poihuuhg{metal_making_amount}, {multiplied_qty}")
								aggregated_metal_making_items[key][
									"amount"
								] += metal_making_amount

								tax_rate_decimal = (
									aggregated_metal_making_items[key]["tax_rate"] / 100
								)
								aggregated_metal_making_items[key]["tax_amount"] += (
									metal_making_amount * tax_rate_decimal
								)

								aggregated_metal_making_items[key][
									"amount_with_tax"
								] = (
									aggregated_metal_making_items[key]["amount"]
									+ aggregated_metal_making_items[key]["tax_amount"]
								)
								break

								# frappe.throw(f"{multiplied_qty},{aggregated_metal_items[key]["qty"]}")
					else:
						for e_item in e_invoice_items:
							# frappe.throw(f"{metal.stock_uom},{e_item["uom"]}")
							if (
								e_item["is_for_repair"]
								# metal.metal_type == e_item["metal_type"] and
								# metal.metal_touch == e_item["metal_purity"] and
								# metal.stock_uom == e_item["uom"]
							):
								key = e_item["item_type"]

								# frappe.throw("hii")
								if key not in aggregated_repairing_items:
									aggregated_repairing_items[key] = {
										"item_code": e_item["item_type"],
										"item_name": e_item["item_type"],
										# "uom": e_item["uom"],
										"qty": 0,
										"rate": metal.making_rate,  # initial rate, will be overwritten with average later
										"amount": 0,
										"tax_rate": e_item["tax_rate"],
										"tax_amount": 0,
										"amount_with_tax": 0,
										"delivery_date": self.delivery_date,
									}

								multiplied_qty = metal.quantity * item.qty
								metal_making_amount = metal.making_rate * multiplied_qty
								aggregated_repairing_items[key]["qty"] += multiplied_qty
								aggregated_repairing_items[key][
									"amount"
								] += metal_making_amount

								tax_rate_decimal = (
									aggregated_repairing_items[key]["tax_rate"] / 100
								)
								aggregated_repairing_items[key]["tax_amount"] += (
									metal_making_amount * tax_rate_decimal
								)

								aggregated_repairing_items[key]["amount_with_tax"] = (
									aggregated_repairing_items[key]["amount"]
									+ aggregated_repairing_items[key]["tax_amount"]
								)
								break
						for e_item in e_invoice_items:
							if (
								e_item["is_for_labour"]
								# and metal.stock_uom == e_item["uom"]
								# and metal.metal_type == e_item["metal_type"]
								and metal.metal_touch == e_item["metal_purity"]
							):
								key = (e_item["item_type"], e_item["uom"])
								if key not in aggregated_metal_labour_items:
									aggregated_metal_labour_items[key] = {
										"item_code": e_item["item_type"],
										"item_name": e_item["item_type"],
										"uom": e_item["uom"],
										"qty": 0,
										"amount": 0,
										"tax_rate": e_item["tax_rate"],
										"tax_amount": 0,
										"amount_with_tax": 0,
										"delivery_date": self.delivery_date,
									}

								multiplied_qty = metal.quantity * item.qty
								# metal_rate = metal.se_rate if self.company == "KG GK Jewellers Private Limited" and self.customer == "GJCU0009" else metal.making_rate
								metal_rate = metal.making_rate
								metal_amount = metal_rate * multiplied_qty

								aggregated_metal_labour_items[key][
									"qty"
								] += multiplied_qty
								aggregated_metal_labour_items[key][
									"amount"
								] += metal_amount
								tax_rate_decimal = (
									aggregated_metal_labour_items[key]["tax_rate"] / 100
								)
								aggregated_metal_labour_items[key]["tax_amount"] += (
									metal_amount * tax_rate_decimal
								)
								aggregated_metal_labour_items[key][
									"amount_with_tax"
								] = (
									aggregated_metal_labour_items[key]["amount"]
									+ aggregated_metal_labour_items[key]["tax_amount"]
								)

				for diamond in bom_doc.diamond_detail:
					if not diamond.is_customer_item:
						# frappe.msgprint(f"gytffy{diamond.diamond_type},{diamond.stock_uom}")
						for e_item in e_invoice_items:
							if (
								e_item["is_for_diamond"]
								and e_item["diamond_type"] == diamond.diamond_type
								and e_item["uom"] == diamond.stock_uom
							):
								key = (e_item["item_type"], e_item["uom"])
								# frappe.msgprint("hii")
								if key not in aggregated_diamond_items:
									aggregated_diamond_items[key] = {
										"item_code": e_item["item_type"],
										"item_name": e_item["item_type"],
										"uom": e_item["uom"],
										"qty": 0,
										"rate": 0,
										"amount": 0,
										"tax_rate": e_item["tax_rate"],
										"tax_amount": 0,
										"amount_with_tax": 0,
										"delivery_date": self.delivery_date,
									}

								multiplied_qty = diamond.quantity * item.qty
								if self.sales_type == "Hybrid":
									# Hybrid: only the base stone value is Outright
									# material here — handling_rate is always
									# job-work value, folded into the labour/
									# Outwork bucket below regardless of
									# is_customer_item.
									diamond_amount = round(
										flt(diamond.quantity)
										* flt(diamond.total_diamond_rate)
										* item.qty,
										precision,
									)
								else:
									diamond_amount = round(
										float(
											diamond.diamond_rate_for_specified_quantity
										),
										precision,
									)
								# frappe.msgprint(f"hii{diamond_amount}")
								aggregated_diamond_items[key]["qty"] += multiplied_qty
								aggregated_diamond_items[key][
									"amount"
								] += diamond_amount

								# Calculate average rate after accumulation
								if aggregated_diamond_items[key]["qty"] > 0:
									aggregated_diamond_items[key]["rate"] = (
										aggregated_diamond_items[key]["amount"]
										/ aggregated_diamond_items[key]["qty"]
									)
								else:
									aggregated_diamond_items[key]["rate"] = 0

								tax_rate_decimal = (
									aggregated_diamond_items[key]["tax_rate"] / 100
								)
								aggregated_diamond_items[key]["tax_amount"] += (
									diamond_amount * tax_rate_decimal
								)

								aggregated_diamond_items[key]["amount_with_tax"] = (
									aggregated_diamond_items[key]["amount"]
									+ aggregated_diamond_items[key]["tax_amount"]
								)

						if self.sales_type == "Hybrid":
							# Handling charge is always job-work value, whether
							# the stone is company-owned or customer-supplied —
							# route it to the same labour/Outwork bucket
							# used by the customer-supplied branch below.
							handling_amount = round(
								flt(diamond.quantity)
								* flt(diamond.handling_rate)
								* item.qty,
								precision,
							)
							if handling_amount:
								for e_item in e_invoice_items:
									if (
										e_item["is_for_labour"]
										and e_item["uom"] == diamond.stock_uom
									):
										key = (e_item["item_type"], e_item["uom"])
										if key not in aggregated_metal_labour_items:
											aggregated_metal_labour_items[key] = {
												"item_code": e_item["item_type"],
												"item_name": e_item["item_type"],
												"uom": e_item["uom"],
												"qty": 0,
												"rate": 0,
												"amount": 0,
												"tax_rate": e_item["tax_rate"],
												"tax_amount": 0,
												"amount_with_tax": 0,
												"delivery_date": self.delivery_date,
											}
										multiplied_qty = diamond.quantity * item.qty
										aggregated_metal_labour_items[key][
											"qty"
										] += multiplied_qty
										aggregated_metal_labour_items[key][
											"amount"
										] += handling_amount
										tax_rate_decimal = (
											aggregated_metal_labour_items[key][
												"tax_rate"
											]
											/ 100
										)
										aggregated_metal_labour_items[key][
											"tax_amount"
										] += handling_amount * tax_rate_decimal
										aggregated_metal_labour_items[key][
											"amount_with_tax"
										] = (
											aggregated_metal_labour_items[key]["amount"]
											+ aggregated_metal_labour_items[key][
												"tax_amount"
											]
										)
										break
					else:
						for e_item in e_invoice_items:
							if e_item["is_for_repair"]:
								key = e_item["item_type"]

								# frappe.throw("hii")
								if key not in aggregated_repairing_items:
									aggregated_repairing_items[key] = {
										"item_code": e_item["item_type"],
										"item_name": e_item["item_type"],
										"uom": e_item["uom"],
										"qty": 0,
										"rate": 0,
										"amount": 0,
										"tax_rate": e_item["tax_rate"],
										"tax_amount": 0,
										"amount_with_tax": 0,
										"delivery_date": self.delivery_date,
									}

								multiplied_qty = (diamond.quantity * item.qty) / 5
								diamond_amount = round(
									float(diamond.diamond_rate_for_specified_quantity),
									precision,
								)

								aggregated_repairing_items[key]["qty"] += multiplied_qty
								aggregated_repairing_items[key][
									"amount"
								] += diamond_amount

								# Calculate average rate after accumulation
								if aggregated_repairing_items[key]["qty"] > 0:
									aggregated_repairing_items[key]["rate"] = (
										aggregated_repairing_items[key]["amount"]
										/ aggregated_repairing_items[key]["qty"]
									)
								else:
									aggregated_repairing_items[key]["rate"] = 0

								tax_rate_decimal = (
									aggregated_repairing_items[key]["tax_rate"] / 100
								)
								aggregated_repairing_items[key]["tax_amount"] += (
									diamond_amount * tax_rate_decimal
								)

								aggregated_repairing_items[key]["amount_with_tax"] = (
									aggregated_repairing_items[key]["amount"]
									+ aggregated_repairing_items[key]["tax_amount"]
								)
								break
						for e_item in e_invoice_items:
							if (
								e_item["is_for_labour"]
								# and e_item["diamond_type"] == diamond.diamond_type
								# and e_item["uom"] == diamond.stock_uom
							):
								key = (e_item["item_type"], e_item["uom"])

								if key not in aggregated_metal_labour_items:
									aggregated_metal_labour_items[key] = {
										"item_code": e_item["item_type"],
										"item_name": e_item["item_type"],
										"uom": e_item["uom"],
										"qty": 0,
										"rate": 0,
										"amount": 0,
										"tax_rate": e_item["tax_rate"],
										"tax_amount": 0,
										"amount_with_tax": 0,
										"delivery_date": self.delivery_date,
									}

								multiplied_qty = diamond.quantity * item.qty
								diamond_amount = float(
									diamond.diamond_rate_for_specified_quantity
								)

								aggregated_metal_labour_items[key]["qty"] += (
									multiplied_qty / 5
								)
								aggregated_metal_labour_items[key][
									"amount"
								] += diamond_amount
								# Calculate average rate after accumulation
								if aggregated_metal_labour_items[key]["qty"] > 0:
									aggregated_metal_labour_items[key]["rate"] = (
										aggregated_metal_labour_items[key]["amount"]
										/ aggregated_metal_labour_items[key]["qty"]
									)
								else:
									aggregated_metal_labour_items[key]["rate"] = 0

								tax_rate_decimal = (
									aggregated_metal_labour_items[key]["tax_rate"] / 100
								)
								aggregated_metal_labour_items[key]["tax_amount"] += (
									diamond_amount * tax_rate_decimal
								)

								aggregated_metal_labour_items[key][
									"amount_with_tax"
								] = (
									aggregated_metal_labour_items[key]["amount"]
									+ aggregated_metal_labour_items[key]["tax_amount"]
								)

				for gemstone in bom_doc.gemstone_detail:
					for e_item in e_invoice_items:
						if not gemstone.is_customer_item:
							if (
								e_item["is_for_gemstone"]
								and e_item["uom"] == gemstone.stock_uom
							):
								key = (e_item["item_type"], e_item["uom"])

								if key not in aggregated_gemstone_items:
									aggregated_gemstone_items[key] = {
										"item_code": e_item["item_type"],
										"item_name": e_item["item_type"],
										"uom": e_item["uom"],
										"qty": 0,
										"rate": gemstone.total_gemstone_rate,  # initial rate; average will be calculated later
										"amount": 0,
										"tax_rate": e_item["tax_rate"],
										"tax_amount": 0,
										"amount_with_tax": 0,
										"delivery_date": self.delivery_date,
									}

								multiplied_qty = gemstone.quantity * item.qty
								gemstone_amount = round(
									float(
										gemstone.gemstone_rate_for_specified_quantity
									),
									precision,
								)

								aggregated_gemstone_items[key]["qty"] += multiplied_qty
								aggregated_gemstone_items[key][
									"amount"
								] += gemstone_amount

								# Calculate average rate after accumulation
								if aggregated_gemstone_items[key]["qty"] > 0:
									aggregated_gemstone_items[key]["rate"] = (
										aggregated_gemstone_items[key]["amount"]
										/ aggregated_gemstone_items[key]["qty"]
									)
								else:
									aggregated_gemstone_items[key]["rate"] = 0

								tax_rate_decimal = (
									aggregated_gemstone_items[key]["tax_rate"] / 100
								)
								aggregated_gemstone_items[key]["tax_amount"] += (
									gemstone_amount * tax_rate_decimal
								)

								aggregated_gemstone_items[key]["amount_with_tax"] = (
									aggregated_gemstone_items[key]["amount"]
									+ aggregated_gemstone_items[key]["tax_amount"]
								)
						else:
							if (
								e_item["is_for_labour"]
								and e_item["uom"] == gemstone.stock_uom
							):
								key = (e_item["item_type"], e_item["uom"])

								if key not in aggregated_metal_labour_items:
									aggregated_metal_labour_items[key] = {
										"item_code": e_item["item_type"],
										"item_name": e_item["item_type"],
										"uom": e_item["uom"],
										"qty": 0,
										"rate": gemstone.total_gemstone_rate,  # initial rate; average will be calculated later
										"amount": 0,
										"tax_rate": e_item["tax_rate"],
										"tax_amount": 0,
										"amount_with_tax": 0,
										"delivery_date": self.delivery_date,
									}

								multiplied_qty = gemstone.quantity * item.qty
								gemstone_amount = round(
									float(
										gemstone.gemstone_rate_for_specified_quantity
									),
									precision,
								)

								aggregated_metal_labour_items[key]["qty"] += (
									multiplied_qty / 5
								)
								aggregated_metal_labour_items[key][
									"amount"
								] += gemstone_amount
								# Calculate average rate after accumulation
								if aggregated_metal_labour_items[key]["qty"] > 0:
									aggregated_metal_labour_items[key]["rate"] = (
										aggregated_metal_labour_items[key]["amount"]
										/ aggregated_metal_labour_items[key]["qty"]
									)
								else:
									aggregated_metal_labour_items[key]["rate"] = 0

								tax_rate_decimal = (
									aggregated_metal_labour_items[key]["tax_rate"] / 100
								)
								aggregated_metal_labour_items[key]["tax_amount"] += (
									gemstone_amount * tax_rate_decimal
								)

								aggregated_metal_labour_items[key][
									"amount_with_tax"
								] = (
									aggregated_metal_labour_items[key]["amount"]
									+ aggregated_metal_labour_items[key]["tax_amount"]
								)

				for finding in bom_doc.finding_detail:
					if not finding.is_customer_item:
						finding_handled = False
						for e_item in e_invoice_items:
							if (
								e_item["is_for_finding"]
								and e_item["metal_type"] == finding.metal_type
								and e_item["metal_purity"] == finding.metal_touch
								and e_item["uom"] == finding.stock_uom
								and e_item["finding_category"]
								== finding.finding_category
							):
								finding_handled = True
								key = (e_item["item_type"], e_item["uom"])
								if key not in aggregated_finding_items:
									aggregated_finding_items[key] = {
										"item_code": e_item["item_type"],
										"item_name": e_item["item_type"],
										"uom": e_item["uom"],
										"qty": 0,
										"rate": 0,
										"amount": 0,
										"tax_rate": e_item["tax_rate"],
										"tax_amount": 0,
										"amount_with_tax": 0,
										"delivery_date": self.delivery_date,
									}
								multiplied_qty = finding.quantity * item.qty
								finding_rate = 0
								if (
									self.company == "KG GK Jewellers Private Limited"
									and self.customer == "GJCU0009"
								):
									finding_rate = finding.se_rate
								elif (
									self.company == "KG GK Jewellers Private Limited"
									and self.customer == "GJCU0009"
								):
									finding_rate = finding.se_rate
								elif (
									self.company == "KG GK Jewellers Private Limited"
									and self.customer == "GJCU0009"
								):
									finding_rate = finding.se_rate
								finding_making_amount = finding.rate * multiplied_qty
								# frappe.throw(f"{multiplied_qty}")
								aggregated_finding_items[key]["qty"] += multiplied_qty
								aggregated_finding_items[key][
									"amount"
								] += finding_making_amount

								aggregated_finding_items[key]["rate"] = finding_rate

								tax_rate_decimal = (
									aggregated_finding_items[key]["tax_rate"] / 100
								)
								aggregated_finding_items[key]["tax_amount"] += (
									finding_making_amount * tax_rate_decimal
								)

								aggregated_finding_items[key]["amount_with_tax"] = (
									aggregated_finding_items[key]["amount"]
									+ aggregated_finding_items[key]["tax_amount"]
								)
								break

						if not finding_handled:
							for e_item in e_invoice_items:
								if (
									e_item["is_for_metal"]
									and finding.metal_type == e_item["metal_type"]
									and finding.metal_touch == e_item["metal_purity"]
									and finding.stock_uom == e_item["uom"]
									and e_item["finding_category"] is None
								):
									key = (e_item["item_type"], e_item["uom"])
									if key not in aggregated_metal_items:
										aggregated_metal_items[key] = {
											"item_code": e_item["item_type"],
											"item_name": e_item["item_type"],
											"uom": e_item["uom"],
											"qty": 0,
											"amount": 0,
											"tax_rate": e_item["tax_rate"],
											"tax_amount": 0,
											"amount_with_tax": 0,
											"delivery_date": self.delivery_date,
											"rate": 0,
										}

									finding_rate = (
										finding.se_rate
										if self.company
										== "KG GK Jewellers Private Limited"
										and self.customer == "GJCU0009"
										else finding.rate
									)
									multiplied_qty = finding.quantity * item.qty
									finding_making_amount = (
										finding.rate * multiplied_qty
									)

									aggregated_metal_items[key]["qty"] += multiplied_qty
									aggregated_metal_items[key][
										"amount"
									] += finding.amount
									aggregated_metal_items[key]["rate"] = finding_rate

									tax_rate_decimal = (
										aggregated_metal_items[key]["tax_rate"] / 100
									)
									aggregated_metal_items[key]["tax_amount"] += (
										finding_making_amount * tax_rate_decimal
									)
									aggregated_metal_items[key]["amount_with_tax"] = (
										aggregated_metal_items[key]["amount"]
										+ aggregated_metal_items[key]["tax_amount"]
									)
									break

						finding_making_handled = False
						for e_item in e_invoice_items:
							if (
								e_item["is_for_finding_making"]
								and e_item["metal_type"] == finding.metal_type
								and e_item["metal_purity"] == finding.metal_touch
								and e_item["uom"] == finding.stock_uom
								and e_item["finding_category"]
								== finding.finding_category
							):
								finding_making_handled = True
								key = (e_item["item_type"], e_item["uom"])
								if key not in aggregated_finding_making_items:
									aggregated_finding_making_items[key] = {
										"item_code": e_item["item_type"],
										"item_name": e_item["item_type"],
										"uom": e_item["uom"],
										"qty": 0,
										"rate": finding.making_rate,
										"amount": 0,
										"tax_rate": e_item["tax_rate"],
										"tax_amount": 0,
										"amount_with_tax": 0,
										"delivery_date": self.delivery_date,
									}

								multiplied_qty = finding.quantity * item.qty
								# frappe.throw(f"{finding.quantity},{item.qty}")
								finding_making_amount = (
									finding.making_amount * item.qty
								) + (finding.wastage_amount * item.qty)

								aggregated_finding_making_items[key][
									"qty"
								] += multiplied_qty
								aggregated_finding_making_items[key][
									"amount"
								] += finding_making_amount
								# frappe.throw(f"{aggregated_finding_making_items[key]["amount"]}")
								# if aggregated_finding_making_items[key]["qty"] > 0:
								# 	aggregated_finding_making_items[key]["rate"] = aggregated_finding_making_items[key]["amount"] / aggregated_finding_making_items[key]["qty"]
								# else:
								# 	aggregated_finding_making_items[key]["rate"] = 0

								tax_rate_decimal = (
									aggregated_finding_making_items[key]["tax_rate"]
									/ 100
								)
								aggregated_finding_making_items[key]["tax_amount"] += (
									finding_making_amount * tax_rate_decimal
								)
								aggregated_finding_making_items[key][
									"amount_with_tax"
								] = (
									aggregated_finding_making_items[key]["amount"]
									+ aggregated_finding_making_items[key]["tax_amount"]
								)
								break

						if not finding_making_handled:
							is_finding_per_pc = (  # noqa: F841 - consumed by the check commented out below
								flt(finding.making_rate) > 0
								and abs(
									flt(finding.making_amount)
									- flt(finding.making_rate)
								)
								< 0.01
							)
							# if is_finding_per_pc:
							# 	continue
							for e_item in e_invoice_items:
								if (
									e_item["is_for_making"]
									and e_item["metal_type"] == finding.metal_type
									and e_item["metal_purity"] == finding.metal_touch
									and e_item["uom"] == finding.stock_uom
								):
									key = (e_item["item_type"], e_item["uom"])
									if key not in aggregated_metal_making_items:
										aggregated_metal_making_items[key] = {
											"item_code": e_item["item_type"],
											"item_name": e_item["item_type"],
											"uom": e_item["uom"],
											"qty": 0,
											"rate": finding.making_rate,
											"amount": 0,
											"tax_rate": e_item["tax_rate"],
											"tax_amount": 0,
											"amount_with_tax": 0,
											"delivery_date": self.delivery_date,
										}

									multiplied_qty = finding.quantity * item.qty
									finding_making_amount = round(
										finding.making_amount * item.qty
										+ finding.wastage_amount * item.qty,
										precision,
									)
									aggregated_metal_making_items[key][
										"qty"
									] += multiplied_qty
									aggregated_metal_making_items[key][
										"amount"
									] += finding_making_amount

									tax_rate_decimal = (
										aggregated_metal_making_items[key]["tax_rate"]
										/ 100
									)
									aggregated_metal_making_items[key][
										"tax_amount"
									] += finding_making_amount * tax_rate_decimal
									aggregated_metal_making_items[key][
										"amount_with_tax"
									] = (
										aggregated_metal_making_items[key]["amount"]
										+ aggregated_metal_making_items[key][
											"tax_amount"
										]
									)
									break
					else:
						for e_item in e_invoice_items:
							if e_item["is_for_repair"]:
								key = e_item["item_type"]
								if key not in aggregated_repairing_items:
									aggregated_repairing_items[key] = {
										"item_code": e_item["item_type"],
										"item_name": e_item["item_type"],
										# "uom": e_item["uom"],
										"qty": 0,
										"rate": finding.making_rate,
										"amount": 0,
										"tax_rate": e_item["tax_rate"],
										"tax_amount": 0,
										"amount_with_tax": 0,
										"delivery_date": self.delivery_date,
									}

								multiplied_qty = finding.quantity * item.qty
								finding_making_amount = (
									finding.making_rate * multiplied_qty
								)
								aggregated_repairing_items[key]["qty"] += multiplied_qty
								aggregated_repairing_items[key][
									"amount"
								] += finding_making_amount

								if aggregated_repairing_items[key]["qty"] > 0:
									aggregated_repairing_items[key]["rate"] = (
										aggregated_repairing_items[key]["amount"]
										/ aggregated_repairing_items[key]["qty"]
									)
								else:
									aggregated_repairing_items[key]["rate"] = 0

								tax_rate_decimal = (
									aggregated_repairing_items[key]["tax_rate"] / 100
								)
								aggregated_repairing_items[key]["tax_amount"] += (
									finding_making_amount * tax_rate_decimal
								)
								aggregated_repairing_items[key]["amount_with_tax"] = (
									aggregated_repairing_items[key]["amount"]
									+ aggregated_repairing_items[key]["tax_amount"]
								)
								break
						for e_item in e_invoice_items:
							if e_item["is_for_labour"]:
								key = (e_item["item_type"], e_item["uom"])
								if key not in aggregated_metal_labour_items:
									aggregated_metal_labour_items[key] = {
										"item_code": e_item["item_type"],
										"item_name": e_item["item_type"],
										"uom": e_item["uom"],
										"qty": 0,
										"rate": finding.making_rate,
										"amount": 0,
										"tax_rate": e_item["tax_rate"],
										"tax_amount": 0,
										"amount_with_tax": 0,
										"delivery_date": self.delivery_date,
									}

								multiplied_qty = finding.quantity * item.qty
								finding_making_amount = (
									finding.making_rate * multiplied_qty
								)
								aggregated_metal_labour_items[key][
									"qty"
								] += multiplied_qty
								aggregated_metal_labour_items[key][
									"amount"
								] += finding_making_amount

								if aggregated_metal_labour_items[key]["qty"] > 0:
									aggregated_metal_labour_items[key]["rate"] = (
										aggregated_metal_labour_items[key]["amount"]
										/ aggregated_metal_labour_items[key]["qty"]
									)
								else:
									aggregated_metal_labour_items[key]["rate"] = 0

								tax_rate_decimal = (
									aggregated_metal_labour_items[key]["tax_rate"] / 100
								)
								aggregated_metal_labour_items[key]["tax_amount"] += (
									finding_making_amount * tax_rate_decimal
								)
								aggregated_metal_labour_items[key][
									"amount_with_tax"
								] = (
									aggregated_metal_labour_items[key]["amount"]
									+ aggregated_metal_labour_items[key]["tax_amount"]
								)
								break

		# Hybrid: making charge is always job-work value (Outwork rate),
		# regardless of is_customer_item — metal/finding making charges
		# above got aggregated into the Outright-taxed "making" buckets
		# by default, so for Hybrid fold them into the labour/
		# Outwork bucket instead of listing them separately.
		if self.sales_type == "Hybrid":
			for making_dict in (
				aggregated_metal_making_items,
				aggregated_finding_making_items,
			):
				for key, val in making_dict.items():
					labour_item = next(
						(
							e
							for e in e_invoice_items
							if e["is_for_labour"] and e["uom"] == val["uom"]
						),
						None,
					)
					if not labour_item:
						continue
					target_key = (labour_item["item_type"], labour_item["uom"])
					if target_key not in aggregated_metal_labour_items:
						aggregated_metal_labour_items[target_key] = {
							"item_code": labour_item["item_type"],
							"item_name": labour_item["item_type"],
							"uom": labour_item["uom"],
							"qty": 0,
							"rate": 0,
							"amount": 0,
							"tax_rate": labour_item["tax_rate"],
							"tax_amount": 0,
							"amount_with_tax": 0,
							"delivery_date": val["delivery_date"],
						}
					target = aggregated_metal_labour_items[target_key]
					target["qty"] += val["qty"]
					target["amount"] += val["amount"]
					tax_rate_decimal = target["tax_rate"] / 100
					target["tax_amount"] += val["amount"] * tax_rate_decimal
					target["amount_with_tax"] = target["amount"] + target["tax_amount"]
				making_dict.clear()

		# After aggregation, calculate average rate = total amount / total qty per key
		for key, val in aggregated_diamond_items.items():
			val["amount"] = round(val["amount"], precision)
			val["rate"] = val["amount"] / val["qty"] if val["qty"] else 0
			val["rate"] = round(val["rate"], precision)
			self.append("custom_invoice_item", val)

		for key, val in aggregated_metal_items.items():
			if val["qty"] > 0:
				average_rate = val["amount"] / val["qty"]
			else:
				average_rate = 0
			val["rate"] = average_rate
			val["rate"] = round(val["rate"], precision)
			val["amount"] = round(val["amount"], precision)
			self.append("custom_invoice_item", val)

		for key, val in aggregated_finding_items.items():
			val["amount"] = round(val["amount"], precision)
			val["rate"] = val["amount"] / val["qty"] if val["qty"] else 0
			val["rate"] = round(val["rate"], precision)

			self.append("custom_invoice_item", val)

		for key, val in aggregated_gemstone_items.items():
			val["amount"] = round(val["amount"], precision)
			val["rate"] = val["amount"] / val["qty"] if val["qty"] else 0
			val["rate"] = round(val["rate"], precision)

			self.append("custom_invoice_item", val)

		for key, val in aggregated_metal_making_items.items():
			val["amount"] = round(val["amount"], precision)
			val["rate"] = val["amount"] / val["qty"] if val["qty"] else 0
			val["rate"] = round(val["rate"], precision)
			self.append("custom_invoice_item", val)

		for key, val in aggregated_finding_making_items.items():
			val["amount"] = round(val["amount"], precision)
			val["rate"] = val["amount"] / val["qty"] if val["qty"] else 0
			val["rate"] = round(val["rate"], precision)

			self.append("custom_invoice_item", val)

		for key, val in aggregated_hallmarking_items.items():
			val["amount"] = round(val["amount"], precision)
			val["rate"] = val["amount"] / val["qty"] if val["qty"] else 0
			val["rate"] = round(val["rate"], precision)
			self.append("custom_invoice_item", val)

		for key, val in aggregated_metal_labour_items.items():
			val["amount"] = round(val["amount"], precision)
			val["rate"] = val["amount"] / val["qty"] if val["qty"] else 0
			val["qty"] = round(val["qty"], 2)
			val["rate"] = round(val["rate"], precision)
			self.append("custom_invoice_item", val)

		for key, val in aggregated_repairing_items.items():
			val["rate"] = val["amount"] / val["qty"] if val["qty"] else 0
			val["rate"] = round(val["rate"], precision)
			val["amount"] = round(val["amount"], precision)
			self.append("custom_invoice_item", val)

		for key, val in aggregated_certification_items.items():
			val["rate"] = val["amount"] / val["qty"] if val["qty"] else 0
			self.append("custom_invoice_item", val)

		if self.sales_type == "Outwork":
			_set_outwork_charge_rows_amount(self, precision)

		# Other weight is shown for reference only: quantity, no rate or tax.
		if flt(self.custom_other_weight):
			self.append(
				"custom_invoice_item",
				{
					"item_code": OTHER_WEIGHT_INVOICE_ITEM,
					"item_name": OTHER_WEIGHT_INVOICE_ITEM,
					"uom": "Gram",
					"qty": flt(self.custom_other_weight, 3),
					"rate": 0,
					"amount": 0,
					"tax_rate": 0,
					"tax_amount": 0,
					"amount_with_tax": 0,
					"delivery_date": self.delivery_date,
				},
			)


def validate_quotation_item(self):
	if not self.custom_invoice_item:
		for row in self.items:
			if row.prevdoc_docname:
				quotation_id = row.prevdoc_docname
				invoice_items = frappe.get_all(
					"Quotation E Invoice Item",
					filters={"parent": quotation_id},
					fields=["item_code", "item_name", "uom", "qty", "rate", "amount"],
				)
				if invoice_items:
					for invoice_item in invoice_items:
						self.append(
							"custom_invoice_item",
							{
								"item_code": invoice_item.item_code,
								"item_name": invoice_item.item_name,
								"uom": invoice_item.uom,
								"qty": invoice_item.qty,
								"rate": invoice_item.rate,
								"amount": invoice_item.amount,
							},
						)


def validate_sales_type(self):
	for r in self.items:
		if not r.prevdoc_docname and not r.custom_customer_approval:
			pass
	if not self.sales_type:
		frappe.throw("Sales Type is mandatory.")


def fetch_sales_type_from_quotation(doc, method=None):
	"""When a Sales Order is mapped from a Quotation (Create > Sales Order),
	carry over the Quotation's Sales Type (Quotation.custom_sales_type ->
	Sales Order.sales_type). The mapper's generic same-fieldname copy misses
	this since the fieldnames differ; Order Type already copies fine on its
	own since both doctypes use the same fieldname.

	Runs as the mapper's postprocess step (target.run_method("set_missing_values")
	inside quotation.py's _make_sales_order), which fires server-side while the
	mapped doc is being built -- before it's sent to the browser -- so the value
	is already populated on the fresh, unsaved Sales Order form.

	Skips if sales_type is already set (never overrides a manual choice) or if
	there's no prevdoc_docname (Sales Order not created from a Quotation), so it
	never interferes with the Customer-based get_sales_type() flow.

	Flow Type needs NO bridge here and none should be added: both doctypes call it
	custom_flow_type, so the mapper's generic copy carries it exactly like
	order_type. It is only re-asserted below as a safety net for Sales Orders built
	by paths that bypass the mapper (make_sales_order_batch), under the same
	"never override" guard.
	"""
	quotation = next((r.prevdoc_docname for r in doc.items if r.prevdoc_docname), None)
	if not quotation:
		return

	source = frappe.db.get_value(
		"Quotation", quotation, ["custom_sales_type", "custom_flow_type"], as_dict=True
	)
	if not source:
		return

	if not doc.sales_type and source.custom_sales_type:
		doc.sales_type = source.custom_sales_type
	if not doc.get("custom_flow_type") and source.custom_flow_type:
		doc.custom_flow_type = source.custom_flow_type


@frappe.whitelist()
def make_sales_order_batch(sales_orders, target_doc=None):
	if isinstance(sales_orders, str):
		sales_orders = json.loads(sales_orders)

	if target_doc:
		if isinstance(target_doc, str):
			target_doc = json.loads(target_doc)

		target_doc = frappe.get_doc(target_doc)
	else:
		target_doc = frappe.new_doc("Sales Order")

	target_doc.items = []

	for so_name in sales_orders:
		so = frappe.db.get_value("Sales Order", so_name, "*", as_dict=True)
		if not so:
			continue
		target_doc.custom_diamond_quality = so.custom_diamond_quality
		target_doc.order_type = so.order_type
		target_doc.sales_type = so.sales_type
		target_doc.custom_parent_sales_order = so.name
		items = frappe.get_all(
			"Sales Order Item", filters={"parent": so_name}, fields="*"
		)

		# Depends only on so_name, not on the item — fetch once per Sales
		# Order instead of once per item (was re-fetching identical results
		# for every item in the loop below).
		snc_list = frappe.db.get_list(
			"Serial Number Creator",
			filters={"sales_order_id": so_name},
			fields=["name"],
		)

		stock_entries = []
		for snc in snc_list:
			stock_entry = frappe.db.get_value(
				"Stock Entry", {"custom_serial_number_creator": snc.name}, "name"
			)
			if stock_entry:
				stock_entries.append(stock_entry)

		# The last Stock Entry Detail row (highest idx) per (stock entry, item), read in
		# ONE parameterized query for the whole order instead of one f-string query per
		# item per stock entry. Keyed case-insensitively, as the database compared the
		# item_code; the exact-match check below is unchanged.
		last_sed_rows = {}
		item_codes = {it.item_code for it in items if it.item_code}
		if stock_entries and item_codes:
			for sed in frappe.db.sql(
				"""
				SELECT sed.parent, sed.serial_no, sed.item_code
				FROM `tabStock Entry Detail` sed
				WHERE sed.parent IN %(parents)s
				AND sed.item_code IN %(item_codes)s
				ORDER BY sed.idx DESC
				""",
				{"parents": tuple(set(stock_entries)), "item_codes": tuple(item_codes)},
				as_dict=1,
			):
				last_sed_rows.setdefault(
					(sed.parent, (sed.item_code or "").casefold()), sed
				)

		item_serials = []
		for it in items:
			available_serials = []
			if it.item_code:
				for stock_entry in stock_entries:
					serial_no = last_sed_rows.get(
						(stock_entry, it.item_code.casefold())
					)
					if serial_no and serial_no["item_code"] == it.item_code:
						available_serials.append(serial_no["serial_no"])

			if not available_serials:
				continue

			serials_to_add = []
			for s_no in available_serials:
				if len(serials_to_add) < it.qty:
					serials_to_add.append(s_no)
				else:
					break
			item_serials.append((it, serials_to_add))

		# Serial No -> BOM for every serial being added, in one query.
		serial_names = {
			s_no for _it, serials in item_serials for s_no in serials if s_no
		}
		serial_boms = (
			dict(
				frappe.get_all(
					"Serial No",
					filters={"name": ["in", list(serial_names)]},
					fields=["name", "custom_bom_no"],
					as_list=True,
				)
			)
			if serial_names
			else {}
		)

		for it, serials_to_add in item_serials:
			for s_no in serials_to_add:
				if s_no in serial_boms:
					bom = serial_boms[s_no]
				else:
					# Not returned by the bulk query (missing, or matched only by the
					# database's case-insensitive collation): look it up as before.
					bom = frappe.db.get_value("Serial No", s_no, "custom_bom_no")
				target_doc.append(
					"items",
					{
						"item_code": it.item_code,
						"item_name": it.item_name,
						"serial_no": s_no,
						"bom": bom,
						"diamond_quality": so.custom_diamond_quality,
						"description": it.description,
						"qty": 1,
						"rate": it.rate,
						"warehouse": it.warehouse,
						"against_sales_order": so_name,
						"uom": it.uom,
					},
				)

	return target_doc
