import frappe
from frappe import _
from frappe.query_builder.custom import ConstantColumn
from frappe.query_builder.functions import Count
from frappe.utils import flt

from jewellery_erpnext.jewellery_erpnext.customization.utils.demo_customer import (
	is_demo_customer,
)
from jewellery_erpnext.jewellery_erpnext.doc_events.making_rate_rule import (
	metal_uses_rate_per_pc,
)
from jewellery_erpnext.jewellery_erpnext.doc_events.tracking_bom_utils import (
	filters_key,
	run_cached,
)


def update_serial_details(self):
	if not self.tag_no:
		return

	if not frappe.db.exists(
		"Serial No Table", {"serial_no": self.tag_no, "bom": self.name}
	):
		sr_doc = frappe.get_doc("Serial No", self.tag_no)
		sr_doc.append(
			"custom_serial_no_table",
			{
				"serial_no": self.tag_no,
				"item_code": self.get("item"),
				"company": self.get("company"),
				"bom": self.name,
				"purchase_document_no": sr_doc.get("purchase_document_no"),
			},
		)
		sr_doc.save()


def calculate_gst_rate(self):
	gold_gst_rate = frappe.db.get_single_value("Jewellery Settings", "gold_gst_rate")
	divide_by = 100 + int(gold_gst_rate)
	self.gold_rate = self.gold_rate_with_gst * 100 / divide_by


def set_bom_rate(self):
	# frappe.throw("hii")
	"""
	Calculates BOM Rate for an Item
	Takes in BOM Document as a parameter
	"""
	fields = {
		# "gold_bom_rate": get_gold_rate(self),
		"diamond_bom_rate": get_diamond_rate(self),
		"gemstone_bom_rate": get_gemstone_rate(self),
		"other_bom_rate": get_other_rate(self),
		"making_charge": get_making_charges(self) or 0,
		# "gold_bom_rate": get_gold_rate(self),
		# "diamond_bom_rate": 0,
		# "gemstone_bom_rate": 0,
		# "other_bom_rate": 0,
		# "making_charge":  0,
	}
	# remove None values
	fields = {k: v for k, v in fields.items() if v is not None}
	bom_fields = {
		k.replace("rate", "amount"): v for k, v in fields.items() if v is not None
	}
	# update the self object
	self.db_set(bom_fields)

	del bom_fields["modified"]
	del bom_fields["modified_by"]
	# Update Quotation in which current BOM is present
	# frappe.db.set_value("Quotation Item", {"quotation_bom": self.name}, fields)

	# calculate and update the total bom amount
	self.total_bom_amount = sum(bom_fields.values())
	# frappe.db.set_value(
	# 	"Quotation Item",
	# 	{"quotation_bom": self.name},
	# 	{"bom_rate": self.total_bom_amount},
	# )

	self.making_fg_purchase = 0
	for row in self.metal_detail + self.finding_detail:
		self.making_fg_purchase += (
			row.fg_purchase_amount if row.fg_purchase_amount else 0
		)

	self.diamond_fg_purchase = 0
	for row in self.diamond_detail:
		self.diamond_fg_purchase += (
			row.fg_purchase_amount if row.fg_purchase_amount else 0
		)

	self.gemstone_fg_purchase = 0
	for row in self.gemstone_detail:
		self.gemstone_fg_purchase += (
			row.fg_purchase_amount if row.fg_purchase_amount else 0
		)

	warn_missing_fg_purchase_rate(self)


# (child table fieldname, label, price master to check)
FG_PURCHASE_RATE_SOURCES = (
	("metal_detail", "Metal Detail", "Making Charge Price"),
	("finding_detail", "Finding Detail", "Making Charge Price"),
	("diamond_detail", "Diamond Detail", "Diamond Price List"),
	("gemstone_detail", "Gemstone Detail", "Gemstone Price List"),
)


def warn_missing_fg_purchase_rate(self):
	"""Report raw-material rows left without a supplier FG purchase rate.

	The per-table lookups fail quietly: `_set_total_making_charges` assigns nothing at all when no
	`Making Charge Price` row matches, and `get_gemstone_rate` bails out of its whole loop on the
	first unpriced stone. Without this the only symptom is a zero rate on the Purchase Order, long
	after the fact.

	Limited to Manufacturing Process BOMs -- that is the `bom_type` the FG Purchase order reads
	via `purchase_order.update_rate`, so warning on any other type would only be noise.
	"""
	if self.bom_type != "Manufacturing Process":
		return

	# The Purchase Order self-heal reports its own consolidated summary across every BOM on the
	# order -- one msgprint per BOM there would be noise.
	if frappe.flags.get("ignore_fg_rate_warning"):
		return

	missing = []
	for fieldname, label, price_master in FG_PURCHASE_RATE_SOURCES:
		for row in self.get(fieldname) or []:
			if not flt(row.get("fg_purchase_rate")):
				missing.append(
					_(
						"{0} Row #{1}: no FG Purchase Rate - check {2} for customer {3}"
					).format(
						label, row.idx, price_master, self.customer or _("(not set)")
					)
				)

	if missing:
		frappe.msgprint(
			"<br>".join(missing),
			title=_("FG Purchase Rate Missing"),
			indicator="orange",
		)


def refetch_fg_purchase_rate(bom_names, quiet=False):
	"""Re-run `BOM.validate` on each BOM so `set_bom_rate` fetches `fg_purchase_rate` from the
	customer price lists for the metal, finding, diamond and gemstone rows, sets
	`fg_purchase_amount = fg_purchase_rate * qty`, and rolls the totals up into the BOM Amount tab.

	Needed because the Manufacturing BOM is the Sales Order BOM re-labelled in place with a raw
	`frappe.db.set_value` (`ManufacturingPlan.validate_qty_with_bom_creation`,
	`sales_order.create_new_bom`), so `BOM.validate` has never run against
	`bom_type = "Manufacturing Process"` and the rates are still whatever the Quotation-time save
	produced.

	Pass `quiet=True` when the caller reports its own summary (the Purchase Order self-heal).

	Returns a dict of `updated` / `skipped` / `failed` BOM names.
	"""
	updated, skipped, failed = [], [], []

	for bom_name in sorted(set(bom_names)):
		# A submitted BOM takes the update_after_submit path on save, which does not run validate --
		# nothing would be fetched, so skip it rather than write for no reason.
		if frappe.db.get_value("BOM", bom_name, "docstatus") == 1:
			skipped.append(bom_name)
			continue

		# BOM.validate can throw (missing gemstone price list type, missing metal purity, and any
		# schema drift on the site). Contain each BOM in a savepoint so one bad BOM neither leaves
		# partial writes behind nor aborts the caller.
		save_point = "sp" + frappe.generate_hash(length=8)
		frappe.db.savepoint(save_point)
		try:
			frappe.get_doc("BOM", bom_name).save(ignore_permissions=True)
			frappe.db.release_savepoint(save_point)
			updated.append(bom_name)
		except Exception:
			frappe.db.rollback(save_point=save_point)
			frappe.log_error(
				title=f"FG Purchase Rate fetch failed: {bom_name}",
				message=frappe.get_traceback(),
			)
			failed.append(bom_name)

	if failed and not quiet:
		frappe.msgprint(
			_("Could not fetch FG Purchase Rate for BOM: {0}").format(
				", ".join(failed)
			),
			title=_("FG Purchase Rate"),
			indicator="orange",
		)

	return {"updated": updated, "skipped": skipped, "failed": failed}


def get_gold_rate(self):
	# Get the metal purity from the self object or default to 0
	# frappe.throw("hii")
	# Get the gold GST rate from the Jewellery Settings doctype
	gold_gst_rate = frappe.db.get_single_value("Jewellery Settings", "gold_gst_rate")

	# Initialize the amount variable
	amount = 0
	metal_purity_data = frappe._dict()

	# Set rates in metal_detail and finding_detail child tables
	# for row in self.items:

	# 	item = frappe.get_doc('BOM',row.quotation_bom)
	# 	copyf_bom=frappe.db.get_value('BOM',row.copy_bom)
	# frappe.throw(f"{item.metal_detail}")
	for item in self.metal_detail + self.finding_detail:
		item.actual_quantity = item.quantity
		item.quantity = item.quantity
		item.difference_qty = item.actual_quantity - item.quantity
		purity_key = (self.customer, item.metal_type, item.metal_touch)
		if not metal_purity_data.get(purity_key):
			metal_purity_data[purity_key] = run_cached(
				("metal_criteria_purity", *purity_key),
				lambda: frappe.db.get_value(
					"Metal Criteria",
					{
						"parent": self.customer,
						"metal_type": item.metal_type,
						"metal_touch": item.metal_touch,
					},
					"metal_purity",
				),
			)

		metal_purity = metal_purity_data[purity_key]
		item.customer_metal_purity = metal_purity
		if item.metal_type == "Silver":
			item.rate = 0
			item.amount = 0
			item.difference = 0

			continue
		# company_metal_purity = item.purity_percentage or 0
		# ///////////////////////////////////////////////////////////////////////////
		filters = {
			"customer": self.customer,
			"metal_type": item.metal_type,
			# "setting_type":item.setting_type,
			"from_gold_rate": ["<=", self.gold_rate_with_gst],
			"to_gold_rate": [">=", self.gold_rate_with_gst],
			"metal_touch": item.metal_touch,
		}
		mc = run_cached(
			("gold_making_charge_price", filters_key(filters)),
			lambda: frappe.get_all(
				"Making Charge Price", filters=filters, fields=["name"], limit=1
			),
		)
		# frappe.msgprint(f"{mc}")
		if not mc:
			if not is_demo_customer(self.customer):
				frappe.throw(
					f"""Create a valid Making Charge Price for Customer: {filters["customer"] }, Metal Type:{item.metal_touch}  """
				)
			# Demo customer: no Making Charge Price needed. TrackingBom.calculate_rates zeroes every
			# value of a demo customer's BOM once pricing is done.
			sub = []
		else:
			mc_name = mc[0]["name"]
			sub = run_cached(
				("gold_making_charge_subcategory", mc_name, self.item_subcategory),
				lambda: frappe.db.get_all(
					"Making Charge Price Item Subcategory",
					filters={"parent": mc_name, "subcategory": self.item_subcategory},
					fields=[
						"rate_per_gm",
						"rate_per_pc",
						"supplier_fg_purchase_rate",
						"wastage",
						"subcontracting_rate",
						"subcontracting_wastage",
						"rate_per_gm_threshold",
						"to_diamond",
						"from_diamond",
					],
				),
			)
		# frappe.throw(f"hii{sub}")
		if sub:
			sub_info = sub[0]
		else:
			sub_info = {}

		company_metal_purity = item.purity_percentage or 0

		if not metal_purity:
			# frappe.throw("Customer Metal Criteria is missing")
			metal_purity = company_metal_purity
		# Check if item is a customer item
		if item.is_customer_item:
			# Set rate and amount to 0 if it's a customer item
			item.rate = 0
			item.rate = sub_info.get("subcontracting_rate", 0)
			item.amount = item.rate * item.quantity
		else:
			# Calculate the amount using the gold rate, metal purity and GST rate
			item.rate = (
				flt(self.gold_rate_with_gst)
				* flt(metal_purity)
				/ (100 + int(gold_gst_rate))
			)
			# frappe.throw(f"{item.rate}")
			item.amount = flt(item.quantity) * item.rate

			if company_metal_purity != metal_purity:
				company_rate = (
					flt(self.gold_rate_with_gst)
					* flt(company_metal_purity)
					/ (100 + int(gold_gst_rate))
				)
				company_amount = flt(item.quantity) * company_rate
				item.difference = item.amount - company_amount
			else:
				item.difference = 0
		# Add the current item's amount to the total amount.
		# Mirrors update_totals() in doc_events/bom.py, which also sums
		# metal_detail + finding_detail into gold_bom_amount, so the value
		# computed here at creation matches the one written on Update.
		amount += flt(item.amount)

	# finding_bom_amount is computed by TrackingBom.calculate_rates() instead;
	# a db_set here would fail because validate() is called before insert().
	# if finding_amount:
	# 	self.db_set("finding_bom_amount", finding_amount)

	# Return the total amount
	return amount


def get_diamond_rate(self):
	# Get the customer from the self object
	customer = self.customer

	# Get the diamond price list type for the customer
	self.cust_diamond_price_list_type = run_cached(
		("customer_diamond_price_list", customer),
		lambda: frappe.db.get_value("Customer", customer, "diamond_price_list"),
	)

	# Initialize the diamond amount variable
	diamond_amount = 0
	# create a dict having sieve size range with avg wt for rate acc to range
	ss_range = {}
	diamond_price_list_data = frappe._dict()
	attribute_dict = frappe._dict()

	for diamond in self.diamond_detail:
		actual_qty = diamond.quantity
		diamond.actual_quantity = actual_qty
		diamond.quantity = flt(diamond.quantity, self.diamond_pricision)
		diamond.difference = actual_qty - diamond.quantity
		if not attribute_dict.get(diamond.diamond_sieve_size):
			attribute_dict[diamond.diamond_sieve_size] = run_cached(
				("sieve_size_attribute", diamond.diamond_sieve_size),
				lambda: frappe.db.get_value(
					"Attribute Value",
					diamond.diamond_sieve_size,
					["sieve_size_range", "diameter"],
					as_dict=1,
				),
			)

		diamond.custom_sieve_size_range = attribute_dict[
			diamond.diamond_sieve_size
		].get("sieve_size_range")
		diamond.size_in_mm = attribute_dict[diamond.diamond_sieve_size].get("diameter")
		if not diamond.sieve_size_range:
			continue
		det = ss_range.get(diamond.sieve_size_range) or {}
		# det['pcs'] = flt(det.get("pcs")) + diamond.pcs
		det["pcs"] = (flt(det.get("pcs")) + flt(diamond.get("pcs"))) or 1
		det["quantity"] = flt(flt(det.get("quantity")) + diamond.quantity, 3)
		det["std_wt"] = flt(flt(det["quantity"], 2) / det["pcs"], 3)
		ss_range[diamond.sieve_size_range] = det

	# Iterate through the diamond_detail
	for diamond in self.diamond_detail:
		det = ss_range.get(diamond.sieve_size_range) or {}
		amount = _calculate_diamond_amount(self, diamond, det, diamond_price_list_data)
		diamond_amount += amount
	return diamond_amount


def _calculate_diamond_amount(self, diamond, range_det, diamond_price_list_data):
	"""
	Calculates Diamond Rate for a single diamond in BOM Diamond Detail.
	Takes a single row of BOM Diamond Detail as a parameter.
	"""
	key = (
		diamond.diamond_type,
		diamond.stone_shape,
		diamond.quality,
		diamond.sieve_size_range,
		diamond.size_in_mm,
		diamond.diamond_size_in_mm,
		range_det.get("std_wt"),
	)

	if not diamond_price_list_data.get(key):
		filters = {
			"price_list": self.selling_price_list,
			"diamond_type": diamond.diamond_type,
			"stone_shape": diamond.stone_shape,
			"diamond_quality": diamond.quality,
			"price_list_type": self.cust_diamond_price_list_type,
			"customer": self.customer,
		}
		if self.cust_diamond_price_list_type == "Weight (in cts)":
			filters.update(
				{
					"from_weight": ["<=", range_det.get("std_wt")],
					"to_weight": [">=", range_det.get("std_wt")],
				}
			)
		elif self.cust_diamond_price_list_type == "Sieve Size Range":
			filters["sieve_size_range"] = diamond.sieve_size_range
		elif self.cust_diamond_price_list_type == "Size (in mm)":
			if diamond.get("size_in_mm"):
				filters["size_in_mm"] = diamond.size_in_mm
			if diamond.diamond_size_in_mm:
				filters["diamond_size_in_mm"] = diamond.diamond_size_in_mm
		else:
			frappe.msgprint(_("Diamond Price List Type Not Specified in Customer"))
		diamond_price_list_data[key] = run_cached(
			("diamond_price_list_rate", filters_key(filters)),
			lambda: frappe.get_list(
				"Diamond Price List",
				filters=filters,
				fields=[
					"rate",
					"handling_rate",
					"supplier_fg_purchase_rate",
					"outright_handling_charges_in_percentage",
					"outright_handling_charges_rate",
					"outwork_handling_charges_in_percentage",
					"outwork_handling_charges_rate",
				],
				order_by="effective_from desc",
				limit=1,
			),
		)
		if not diamond_price_list_data.get(key):
			frappe.msgprint(
				f"Diamond Amount for Sieve Size - {diamond.diamond_sieve_size} is 0\n Please Check if Diamond Price Exists For {filters}"
			)

	diamond_price_list = diamond_price_list_data.get(key)

	if not diamond_price_list:
		# No price row for this customer/price_list_type. Do NOT report 0 and
		# thereby zero the header: an upstream engine may already have priced
		# this row against a different customer -- _apply_kg_gk_pricing prices
		# off the *ref* customer, and on KG GK docs that is the only customer
		# the Diamond Price List has rows for. Fall back to the row's own rate,
		# which is 0 anyway when nothing priced it, so this can only preserve.
		amount = flt(diamond.total_diamond_rate) * flt(diamond.quantity)
		diamond.diamond_rate_for_specified_quantity = amount
		return amount

	# Get Handling Rate of the Diamond if it is a cutomer provided Diamond
	# handling_rate = diamond_price_list[0].get("handling_rate")
	handling_rate = diamond_price_list[0].get("outright_handling_charges_rate") or 0

	rate = (
		handling_rate
		+ (
			handling_rate
			* (diamond_price_list[0].get("outwork_handling_charges_in_percentage") or 0)
		)
		+ (diamond_price_list[0].get("outwork_handling_charges_rate") or 0)
		if diamond.is_customer_item
		else diamond_price_list[0].get("rate")
		+ (
			diamond_price_list[0].get("rate")
			* (
				diamond_price_list[0].get("outright_handling_charges_in_percentage")
				or 0
			)
		)
		+ (diamond_price_list[0].get("outright_handling_charges_rate") or 0)
	)

	# Set the rate and total rate for the diamond
	if self.cust_diamond_price_list_type == "Weight (in cts)":
		diamond.std_wt = range_det.get("std_wt")
		range_det[
			"rate"
		] = rate  # just in case if need to calculate amount after round off quantity(weight)
	diamond.total_diamond_rate = rate
	diamond.diamond_rate_for_specified_quantity = int(rate) * diamond.quantity  # amount

	# FG Rate
	diamond.fg_purchase_rate = diamond_price_list[0].get("supplier_fg_purchase_rate")
	diamond.fg_purchase_amount = diamond.fg_purchase_rate * diamond.quantity

	return int(rate) * diamond.quantity


def get_gemstone_rate(self):
	gemstone_amount = 0
	item_category = run_cached(
		("item_category", self.item),
		lambda: frappe.db.get_value("Item", self.item, "item_category"),
	)
	for stone in self.gemstone_detail:
		actual_qty = stone.quantity
		stone.actual_quantity = actual_qty
		stone.quantity = flt(stone.quantity, self.gemstone_pricision)
		stone.difference = actual_qty - stone.quantity
		# Calculate the weight per piece
		stone.pcs = int(stone.pcs) or 1
		gemstone_weight_per_pcs = stone.quantity / stone.pcs

		# Create filters for retrieving the Gemstone Price List
		filters = {
			"price_list": self.selling_price_list,
			"price_list_type": stone.price_list_type,
			"customer": self.customer,
			"cut_or_cab": stone.cut_or_cab,
			"gemstone_grade": stone.gemstone_grade,
			"gemstone_pr": stone.gemstone_pr,
			"per_pc_or_per_carat": stone.per_pc_or_per_carat,
		}
		if stone.price_list_type == "Weight (in cts)":
			filters.update(
				{
					"gemstone_type": stone.gemstone_type,
					"stone_shape": stone.stone_shape,
					"gemstone_quality": stone.gemstone_quality,
					"from_weight": ["<=", gemstone_weight_per_pcs],
					"to_weight": [">=", gemstone_weight_per_pcs],
				}
			)
		# elif stone.price_list_type == "Multiplier" and stone.gemstone_size:
		# 	filters.update(
		# 		{
		# 			"to_size_weight": [">=", stone.size_weight],
		# 			"to_size_height": [">=", stone.size_height],
		# 			"from_size_weight": ["<=", stone.size_weight],
		# 			"from_size_height": ["<=", stone.size_height],
		# 		}
		# 	)
		# filters.update(
		# 	{
		# 		"to_stone_size": [">=", stone.gemstone_size],
		# 		"from_stone_size": ["<=", stone.gemstone_size],
		# 	}
		# )
		else:
			filters["gemstone_type"] = stone.gemstone_type
			filters["stone_shape"] = stone.stone_shape
			filters["gemstone_quality"] = stone.gemstone_quality
			filters["gemstone_quality"] = stone.gemstone_quality
			filters["gemstone_size"] = stone.gemstone_size

		# Retrieve the Gemstone Price List and calculate the rate
		gemstone_price_list = run_cached(
			("gemstone_price_list_rate", filters_key(filters)),
			lambda: frappe.get_list(
				"Gemstone Price List",
				filters=filters,
				fields=[
					"name",
					"rate",
					"handling_rate",
					"supplier_fg_purchase_rate",
					"outright_handling_charges_in_percentage",
					"outright_handling_charges_rate",
					"outwork_handling_charges_in_percentage",
					"outwork_handling_charges_rate",
				],
				order_by="effective_from desc",
				limit=1,
			),
		)
		multiplier = 0
		if stone.price_list_type == "Multiplier":
			quality_field = frappe.scrub(stone.gemstone_quality)
			for row in gemstone_price_list:
				multiplier = (
					run_cached(
						(
							"gemstone_multiplier_value",
							row.name,
							item_category,
							"gemstone_multiplier",
							quality_field,
						),
						lambda: frappe.db.get_value(
							"Gemstone Multiplier",
							{
								"parent": row.name,
								"item_category": item_category,
								"parentfield": "gemstone_multiplier",
							},
							quality_field,
						),
					)
					or 0
				)
				fg_multiplier = (
					run_cached(
						(
							"gemstone_multiplier_value",
							row.name,
							item_category,
							"supplier_fg_multiplier",
							quality_field,
						),
						lambda: frappe.db.get_value(
							"Gemstone Multiplier",
							{
								"parent": row.name,
								"item_category": item_category,
								"parentfield": "supplier_fg_multiplier",
							},
							quality_field,
						),
					)
					or 0
				)

		if not gemstone_price_list:
			frappe.msgprint(
				f"Gemstone Amount for {stone.gemstone_type} is 0\n Please Check if Gemstone Price Exists For {filters}"
			)
			return 0

		# Get Handling Rate of the Diamond if it is a cutomer provided Diamond
		pr = int(stone.gemstone_pr)
		if stone.price_list_type == "Multiplier":
			rate = multiplier * pr
		else:
			rate = (
				gemstone_price_list[0].get("handling_rate")
				+ (
					gemstone_price_list[0].get("handling_rate")
					+ gemstone_price_list[0].get("outwork_handling_charges_rate")
				)
				+ gemstone_price_list[0].get("outwork_handling_charges_rate")
				if stone.is_customer_item
				else gemstone_price_list[0].get("rate")
				+ (
					gemstone_price_list[0].get("rate")
					+ gemstone_price_list[0].get(
						"outright_handling_charges_in_percentage"
					)
				)
				+ gemstone_price_list[0].get("outright_handling_charges_rate")
			)
		stone.total_gemstone_rate = rate
		stone.gemstone_rate_for_specified_quantity = int(rate) * stone.quantity
		gemstone_amount += int(rate) * stone.quantity

		if stone.price_list_type != "Multiplier":
			stone.fg_purchase_rate = gemstone_price_list[0].get(
				"supplier_fg_purchase_rate"
			)
			stone.fg_purchase_amount = stone.quantity * stone.fg_purchase_rate
		else:
			stone.fg_purchase_rate = pr * fg_multiplier
			stone.fg_purchase_amount = stone.quantity * stone.fg_purchase_rate

	return gemstone_amount


def get_making_charges(self):
	"""
	Calculates Making Charges IN BOM
	Takes BOM document as a parameter
	"""

	# If Customer Provided Metal/Finding, User will update the Making Rate Manually
	for metal in self.metal_detail:
		if metal.is_customer_item:
			metal.making_amount = metal.making_rate * metal.quantity

	for finding in self.finding_detail:
		if finding.is_customer_item and finding.get("making_rate"):
			finding.making_amount = finding.making_rate * finding.quantity

	item_details = run_cached(
		("item_making_details", self.item),
		lambda: frappe.db.get_value(
			"Item", self.item, ["item_subcategory", "setting_type"], as_dict=True
		),
	)
	sub_category, setting_type = (
		item_details.get("item_subcategory"),
		item_details.get("setting_type"),
	)
	return get_metal_and_finding_making_rate(self, sub_category, setting_type)


def get_metal_and_finding_making_rate(self, sub_category, setting_type):
	# Get Making Charge From Making Charge Price Master for mentioned Combinations
	self.set_additional_rate = False
	making_charge_data = frappe._dict()
	finding_subcategory_data = frappe._dict()
	subcategory_data = frappe._dict()
	customer_data = run_cached(
		("customer_making_settings", self.customer),
		lambda: frappe.db.get_value(
			"Customer",
			self.customer,
			["compute_making_charges_on", "custom_making_rates_based_on_custom_code"],
			as_dict=1,
		),
	)
	if customer_data:
		self.compute_making_charges_on = customer_data.get("compute_making_charges_on")
	# self.do_not_use_subcategory = customer_data.get("custom_making_rates_based_on_custom_code")

	# new_sub_category = frappe._dict()

	# if self.do_not_use_subcategory:
	# 	new_sub_category = frappe.db.get_value(
	# 		"Customer Item Code", {"parent": self.customer}, ["outright_code", "outwork_code"], as_dict=1
	# 	)

	for row in self.metal_detail + self.finding_detail:
		if row.metal_type == "Silver":
			row.making_rate = 0
			row.making_amount = 0
			row.wastage_rate = 0
			row.wastage_amount = 0
			row.fg_purchase_rate = 0
			row.fg_purchase_amount = 0
			continue
		MCP = frappe.qb.DocType("Making Charge Price")
		MCPIS = frappe.qb.DocType("Making Charge Price Item Subcategory")
		MCPFS = frappe.qb.DocType("Making Charge Price Finding Subcategory")

		if row.parentfield == "metal_detail":
			child_table = MCPIS
		else:
			child_table = MCPFS

		subcat_subcategory = (
			sub_category if not row.get("finding_type") else row.get("finding_type")
		)
		if (
			not subcategory_data.get(subcat_subcategory)
			and subcategory_data.get(subcat_subcategory) is not False
		):
			subquery = run_cached(
				(
					"mcp_subcategory_count",
					row.parentfield,
					subcat_subcategory,
					self.customer,
				),
				lambda: (
					frappe.qb.from_(child_table)
					.left_join(MCP)
					.on(child_table.parent == MCP.name)
					.select(Count(child_table.name))
					.where(
						(child_table.subcategory == subcat_subcategory)
						& (MCP.customer == self.customer)
					)
					.run()
				),
			)
			subcategory_data[subcat_subcategory] = (
				True if (subquery and subquery[0][0]) else False
			)

		key = (child_table, row.parentfield, row.metal_type, subcat_subcategory)
		if not making_charge_data.get(key) and subcategory_data.get(subcat_subcategory):
			# Build query
			query = (
				frappe.qb.from_(MCP)
				.left_join(child_table)
				.on(child_table.parent == MCP.name)
				.select(
					child_table.rate_per_gm,
					child_table.rate_per_pc,
					child_table.rate_per_gm_threshold,
					child_table.wastage,
					child_table.supplier_fg_purchase_rate,
				)
				.where(
					(MCP.customer == self.customer)
					& (MCP.setting_type == setting_type)
					& (MCP.metal_type == row.metal_type)
				)
			)
			# Subquery to check for existence

			query = query.where(child_table.subcategory == subcat_subcategory)
			# else:
			# 	query = query.where((child_table.subcategory.isnull()) | (child_table.subcategory == ""))

			# Add dynamic conditions
			# if row.parentfield != "metal_detail":
			# 	query = query.where(child_table.metal_touch == row.metal_touch)

			query = query.limit(1)
			making_charge_data[key] = run_cached(
				(
					"mcp_making_rate",
					row.parentfield,
					self.customer,
					setting_type,
					row.metal_type,
					subcat_subcategory,
				),
				lambda: query.run(as_dict=True),
			)

		# AND mcp.metal_purity = '{row.metal_purity}'
		if not making_charge_data.get(key) and row.parentfield != "metal_detail":
			# Subquery to check for existence
			if (
				not finding_subcategory_data.get(sub_category)
				and finding_subcategory_data.get(sub_category) is not False
			):
				subquery = run_cached(
					("mcp_item_subcategory_count", sub_category, self.customer),
					lambda: (
						frappe.qb.from_(MCPIS)
						.left_join(MCP)
						.on(MCPIS.parent == MCP.name)
						.select(Count(MCPIS.name))
						.where(
							(MCPIS.subcategory == sub_category)
							& (MCP.customer == self.customer)
						)
						.run()
					),
				)
				finding_subcategory_data[sub_category] = True if subquery else False

			key = (child_table, row.parentfield, row.metal_type, subcat_subcategory)
			query = (
				frappe.qb.from_(MCP)
				.left_join(MCPIS)
				.on(MCPIS.parent == MCP.name)
				.select(
					# MCP.metal_purity,
					MCPIS.rate_per_gm,
					MCPIS.rate_per_pc,
					MCPIS.rate_per_gm_threshold,
					MCPIS.wastage,
					MCPIS.subcategory,
					MCPIS.supplier_fg_purchase_rate,
					ConstantColumn(1).as_("non_finding_rate"),
				)
				.where(
					(MCP.customer == self.customer)
					& (MCP.setting_type == setting_type)
					& (MCP.metal_type == row.metal_type)
				)
				.limit(1)
			)
			if finding_subcategory_data.get(sub_category):
				query = query.where(MCPIS.subcategory == sub_category)
			else:
				query = query.where(
					(MCPIS.subcategory.isnull()) | (MCPIS.subcategory == "")
				)

			making_charge_data[key] = run_cached(
				(
					"mcp_finding_fallback_rate",
					self.customer,
					setting_type,
					row.metal_type,
					sub_category,
					bool(finding_subcategory_data.get(sub_category)),
				),
				lambda: query.run(as_dict=True),
			)

			# AND mcp.metal_purity = '{row.metal_purity}'

		_set_total_making_charges(self, row, making_charge_data.get(key) or [])

	amount = sum(flt(metal.making_amount) for metal in self.metal_detail)
	amount += sum(flt(metal.making_amount) for metal in self.finding_detail)
	return amount


def _set_total_making_charges(self, metal, making_charge_details):
	# Calculate the making charges for each metal and finding
	# making_charges = charges_details.get(metal.metal_purity) or {}
	if len(making_charge_details) > 0:
		making_charges = making_charge_details[0]
		if not metal.is_customer_item:
			# Set the rate per gram
			metal.making_rate = flt(making_charges.get("rate_per_gm"))

			# set additional_net_weigth
			additional_net_weight = 0
			if not self.set_additional_rate and metal.parentfield == "metal_detail":
				if self.compute_making_charges_on == "Diamond Inclusive":
					if not self.total_diamond_weight_per_gram:
						self.total_diamond_weight_per_gram = flt(
							flt(self.total_diamond_weight) / 5, 3
						)
					metal.additional_net_weight = self.total_diamond_weight_per_gram
					additional_net_weight = metal.additional_net_weight
					self.set_additional_rate = True
			# Calculate the making charges
			if metal.parentfield == "metal_detail":
				# Metal row: threshold < its own weight -> flat Rate per pc as both rate and
				# amount; otherwise Rate per gm and Rate per gm x weight.
				use_rate_per_pc = metal_uses_rate_per_pc(
					metal.quantity, making_charges.get("rate_per_gm_threshold")
				)
			else:
				use_rate_per_pc = self.metal_and_finding_weight < (
					making_charges.get("rate_per_gm_threshold") or 0
				)
			if use_rate_per_pc:
				metal_making_charges = flt(making_charges.get("rate_per_pc"))
				if metal.parentfield == "metal_detail":
					metal.making_rate = metal_making_charges
			else:
				metal_making_charges = metal.making_rate * (
					metal.quantity + additional_net_weight
				)

			# For E-Invoicing purpose
			if making_charges.get("non_finding_rate"):
				metal.non_finding_rate = 1

			# Set the making amount on the metal or finding
			metal.making_amount = metal_making_charges

			# Set wastage rate
			metal.wastage_rate = flt(making_charges.get("wastage"))

			# Add the wastage percentage to the making charges
			metal.wastage_amount = metal.wastage_rate * metal.amount / 100

			# set FG Purcahse rate and amount

			metal.fg_purchase_rate = flt(
				making_charges.get("supplier_fg_purchase_rate")
			)
			metal.fg_purchase_amount = metal.fg_purchase_rate * (
				metal.quantity + additional_net_weight
			)


def get_doctype_name(self):
	if "QTN" in self.name:
		return "Quotation"
	return "Sales Order" if "ORD" in self.name else None


def get_other_rate(self):
	amount = 0
	for row in self.other_detail:
		row.amount = row.rate * row.quantity
		amount += row.amount

	self.igi_charges = getattr(self, "igi_charges", 0) or 0
	self.dhc_charges = getattr(self, "dhc_charges", 0) or 0
	self.sgl_charges = getattr(self, "sgl_charges", 0) or 0
	self.hallmark_charges = getattr(self, "hallmark_charges", 0) or 0
	# other_details = [
	# 	self.igi_charges,
	# 	self.dhc_charges,
	# 	self.sgl_charges,
	# 	self.hallmark_charges,
	# ]
	return amount
	# return sum(other_details)


def set_bom_item_details(self):
	"""
	This method is called on Save of Quotation/Sales Order/ Sales Invoice before save
	This Functions checks if any specific modifications is provided in Quotation Items and updates BOM rate accordingly
	`self` parameter in this function is quotation/sales_order document.
	"""
	doctype = get_doctype_name(self)
	for item in self.items:
		# remark = ""
		# if item.diamond_quality:
		# 	remark += f"Diamond Quality: {item.diamond_quality} \n"
		# if item.metal_colour:
		# 	remark += f"Colour: {item.metal_colour}"
		if item.quotation_bom:
			bom_doc = (
				frappe.get_doc("BOM", item.quotation_bom)
				if doctype == "Quotation"
				else frappe.get_doc("BOM", item.bom)
			)

			bom_modified = False

			# Set Metal Details Fields
			if item.metal_colour:
				for metal in bom_doc.metal_detail + bom_doc.finding_detail:
					if metal.metal_colour != item.metal_colour:
						metal.metal_colour = item.metal_colour
						bom_modified = True

			# Set Diamond Detail Fields
			for diamond in bom_doc.diamond_detail:
				changed = set_diamond_fields(diamond, item)
				if changed:
					bom_modified = True

			# Save only if modifications were made
			if bom_modified:
				bom_doc.save()
			# Set Gemstone Fields
			# for stone in self.gemstone_detail:
			# 	set_gemstone_fields(stone, item)

		# item.remarks = remark


def set_diamond_fields(diamond, item):
	if item.get("diamond_quality") and diamond.quality != item.diamond_quality:
		diamond.quality = item.diamond_quality
		return True
	return False


def set_gemstone_fields(stone, item):
	if item.gemstone_type:
		stone.gemstone_type = item.gemstone_type
	if item.gemstone_quality:
		stone.gemstone_quality = item.gemstone_quality
	if item.gemstone_grade:
		stone.gemstone_grade = item.gemstone_grade
	if item.gemstone_cut_or_cab:
		stone.cut_or_cab = item.gemstone_cut_or_cab


def set_bom_rate_in_quotation(self):
	"""
	Fetch BOM Rates FROM BOM and replace the rate with BOM RATE
	"""
	for row in self.items:
		if row.quotation_bom:
			field_list = [
				"gold_rate_with_gst",
				"gold_bom_amount",
				"making_charge",
				"finding_bom_amount",
				"diamond_bom_amount",
				"gemstone_bom_amount",
				"certification_amount",
				"freight_amount",
				# "hallmarking_amount",
				"custom_duty_amount",
			]
			bom_data = frappe.db.get_value(
				"BOM", row.quotation_bom, field_list, as_dict=1
			)
			# bom_data = frappe.get_doc("BOM", row.quotation_bom)
			if self.gold_rate_with_gst > 0 and bom_data.gold_rate_with_gst > 0:
				row.metal_amount = (
					bom_data.gold_bom_amount / bom_data.gold_rate_with_gst
				) * self.gold_rate_with_gst
			else:
				row.metal_amount = bom_data.gold_bom_amount
			row.making_amount = bom_data.making_charge
			row.finding_amount = bom_data.finding_bom_amount
			row.diamond_amount = bom_data.diamond_bom_amount
			row.gemstone_amount = bom_data.gemstone_bom_amount
			row.custom_certification_amount = bom_data.certification_amount
			row.custom_freight_amount = bom_data.freight_amount
			row.custom_hallmarking_amount = bom_data.hallmarking_amount
			row.custom_custom_duty_amount = bom_data.custom_duty_amount
			row.metal_amount = row.metal_amount or 0
			row.rate = flt(
				row.metal_amount
				+ row.making_amount
				+ row.finding_amount
				+ row.diamond_amount
				+ row.gemstone_amount
				+ row.custom_certification_amount
				+ row.custom_freight_amount
				+ row.custom_hallmarking_amount
				+ row.custom_custom_duty_amount,
				3,
			)
