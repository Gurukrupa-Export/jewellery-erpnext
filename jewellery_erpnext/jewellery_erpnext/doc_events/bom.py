import frappe
from erpnext.controllers.item_variant import (
	create_variant,
	get_variant,
	make_variant_item_code,
)
from frappe import _
from frappe.utils import flt

from jewellery_erpnext.jewellery_erpnext.customization.bom.doc_events.utils import (
	product_ratio,
	update_specifications,
)
from jewellery_erpnext.jewellery_erpnext.customization.utils.demo_customer import (
	is_demo_customer,
	zero_bom_values,
)
from jewellery_erpnext.jewellery_erpnext.doc_events.bom_utils import (
	set_bom_rate,
	update_serial_details,
)


def set_do_not_explode(self):
	"""Tick Do Not Explode on every row of a new Template BOM.

	Quotation, Sales Order, Manufacturing Process and Finish Goods BOMs are copied from the
	Template, and the copy keeps the flag, so ticking the Template is enough. Only on first
	save: rows added to a saved draft, and BOMs saved before this, are left as they are.
	Phantom rows are skipped because ERPNext keeps the flag off for them.
	"""
	if self.bom_type != "Template" or not self.is_new():
		return

	for row in self.get("items"):
		if not row.get("is_phantom_item"):
			row.do_not_explode = 1


def before_validate(self, method):
	set_do_not_explode(self)
	validate_rating(self)
	validate_weight(self)
	if self.bom_type == "Quotation" or self.docstatus == 1:
		precision_data = frappe.db.get_value(
			"Customer",
			self.customer,
			[
				"custom_consider_2_digit_for_bom",
				"custom_consider_2_digit_for_diamond",
				"custom_consider_2_digit_for_gemstone",
				"custom_gemstone_price_list_type",
			],
			as_dict=1,
		)

		gemstone_price_list_type = None

		if self.customer:
			self.doc_pricision = (
				2 if precision_data.get("custom_consider_2_digit_for_bom") else 3
			)
			self.diamond_pricision = (
				2 if precision_data.get("custom_consider_2_digit_for_diamond") else 3
			)
			self.gemstone_pricision = (
				2 if precision_data.get("custom_consider_2_digit_for_gemstone") else 3
			)
			gemstone_price_list_type = precision_data.get(
				"custom_gemstone_price_list_type"
			)
		else:
			self.doc_pricision = 3
			self.diamond_pricision = 3
			self.gemstone_pricision = 3

		if (
			self.customer
			and not gemstone_price_list_type
			and not is_demo_customer(self.customer)
		):
			frappe.throw(
				_("Gemstone Price list type not mentioned into customer {0}").format(
					self.customer
				)
			)

		if gemstone_price_list_type:
			for row in self.gemstone_detail:
				row.price_list_type = gemstone_price_list_type

		system_item_validation(self)
		set_item_variant(self)
		set_bom_items(self)
		update_specifications(self)


def validate(self, method):
	if self.bom_type not in ["Quotation"]:
		return
	# frappe.throw("validate")
	calculate_metal_qty(self)
	calculate_diamond_qty(self)
	calculate_total(self)
	# set_bom_rate(self)
	product_ratio(self)
	# set_sepecifications(self)
	calculate_rates(self)
	if is_demo_customer(self.customer):
		# Demo customer: the piece carries no value.
		zero_bom_values(self)
	if frappe.db.exists("BOM", self.name):
		update_serial_details(self)

	# for row in self.finding_detail:
	# 	if row.item_variant and frappe.db.exists("Item", row.item_variant):
	# 		row.ignore_work_order = frappe.db.get_value(
	# 			"Item", row.item_variant, "custom_ignore_work_order"
	# 		)


def after_insert(self, method):
	update_serial_details(self)


def on_update(self, method):
	pass


def on_update_after_submit(self, method):
	precision_fields = {
		"doc_pricision": "custom_consider_2_digit_for_bom",
		"diamond_pricision": "custom_consider_2_digit_for_diamond",
		"gemstone_pricision": "custom_consider_2_digit_for_gemstone",
	}
	precision_data = (
		frappe.db.get_value(
			"Customer", self.customer, list(precision_fields.values()), as_dict=True
		)
		if self.customer
		else None
	) or {}
	# Match before_validate: each disabled flag (or no customer) restores 3 digits.
	self.db_set(
		{
			field: 2 if precision_data.get(customer_field) else 3
			for field, customer_field in precision_fields.items()
		}
	)

	if is_demo_customer(self.customer):
		# Demo customer: keep the BOM at the zero values it was created with instead of
		# re-pricing it from the price lists.
		return

	set_bom_rate(self)
	calculate_total(self)


def on_cancel(self, method):
	pass


def on_submit(self, method):
	if self.bom_type == "Template":
		return frappe.throw(_("Template BOM Can't Be Submitted"))


def system_item_validation(self):
	if frappe.db.get_value("Item", self.item, "is_system_item"):
		frappe.throw(_("Cannot create BOM for system item {0}.").format(self.item))


def set_item_variant(self):
	if self.bom_type in ["Template", "Quotation", "Sales Order"]:
		return
	bom_tables = ["metal_detail", "diamond_detail", "gemstone_detail", "finding_detail"]

	attributes = {}

	item_variant_data = frappe._dict()

	item_name_data = frappe._dict()

	# Resolved variant per (template, attribute values), so identical rows resolve once.
	variant_code_cache = {}
	variant_cache = {}

	for bom_table in bom_tables:
		if not self.get(bom_table):
			continue
		for row in self.get(bom_table):
			if not item_variant_data.get(row.item):
				item_variant_data[row.item] = frappe.db.get_all(
					"Item Variant Attribute",
					{"parent": row.item},
					pluck="attribute",
					order_by="idx",
				)
			item_attribute_data = item_variant_data.get(row.item)
			if row.item not in attributes:
				attributes[row.item] = item_attribute_data
				# attributes[row.item] = [
				# 	attr.attribute for attr in item_attribure_details
				# ]

			if not item_name_data.get(row.item):
				item_name_data[row.item] = frappe.db.get_value(
					"Item", row.item, "item_name"
				)

			item_name = item_name_data.get(row.item)
			args = {}
			for attr in attributes[row.item]:
				key = attr
				normalized_attr = frappe.scrub(key)
				if attr == "Finding Sub-Category":
					key = "Finding Sub-Category"
					normalized_attr = "finding_type"

				if row.get(normalized_attr):
					args[key] = row.get(normalized_attr)

			variant_key = (row.item, frozenset(args.items()))
			if bom_table != "gemstone_detail":
				if variant_key in variant_code_cache:
					row.item_variant = variant_code_cache[variant_key]
					continue

				temp_variant = frappe._dict()

				variant_attributes = []

				for d in item_attribute_data:
					variant_attributes.append(
						frappe._dict({"attribute": d, "attribute_value": args.get(d)})
					)

				temp_variant.setdefault("attributes", variant_attributes)

				make_variant_item_code(row.item, item_name, temp_variant)

				if not temp_variant.item_code or not frappe.db.exists(
					"Item", temp_variant.item_code
				):
					frappe.throw(
						_("{0} does not exists for {1}").format(
							temp_variant.item_code, self.name
						)
					)

				row.item_variant = temp_variant.item_code
				variant_code_cache[variant_key] = temp_variant.item_code
				# frappe.throw(str(variant_attributes))

			else:
				# Only found variants are memoised: a row after one that created its
				# variant still looks it up, exactly as before.
				variant = variant_cache.get(variant_key) or get_variant(
					row.item, args
				)  # Get the variant for the current item and attribute values
				if variant:
					variant_cache[variant_key] = variant
					row.item_variant = variant
				else:
					# Create a new variant
					variant = create_variant(row.item, args)
					variant_item_group = frappe.db.get_value(
						"Variant Item Group",
						{"parent": self.company, "item_variant": row.item},
						"item_group",
					)
					if variant_item_group:
						variant.item_group = variant_item_group
					variant.flags.ignore_permissions = True
					variant.save()
					row.item_variant = variant.name


def set_bom_items(self):
	"""
	Sets BOM Items Based On METAL, DIAMOND, GEMSTONE, FINDING Child Tables.
	If BOM Type is TEMPLATE or QUOTATION set defualt Item from Jewellery Settings to avoid garbage items creation.
	"""
	# Place a dummy Item if Bom type is Template or Quotation
	default_item = frappe.db.get_single_value("Jewellery Settings", "defualt_item")
	if self.bom_type in ["Template", "Quotation"]:
		if not default_item:
			frappe.throw(_("Please set the Default Item in Jewellery Settings."))
		uom = frappe.db.get_value("Item", default_item, "stock_uom")
		if not uom:
			frappe.throw(
				_(
					"Default Item {0} in Jewellery Settings must exist and have a Stock UOM."
				).format(default_item)
			)
		self.items = []
		self.append(
			"items",
			{
				"item_code": default_item,
				"qty": 1,
				"uom": uom,
				"rate": 0,
			},
		)
	else:
		# Set Item Based On Child Tables
		_set_bom_items_by_child_tables(self, default_item)


def _set_bom_items_by_child_tables(self, default_item):
	# A variant can repeat within and across the detail tables; its BOM Item
	# carries the total quantity, in the Item's stock UOM.
	bom_items = {}
	for table in (
		"metal_detail",
		"diamond_detail",
		"gemstone_detail",
		"finding_detail",
	):
		for row in self.get(table):
			if row.quantity:
				bom_items[row.item_variant] = flt(
					bom_items.get(row.item_variant)
				) + flt(row.quantity)
	item_codes = list(bom_items) + [row.item_code for row in self.other_detail]
	if bom_items:
		item_codes.extend(row.item_code for row in self.items)
	item_metadata = _get_bom_item_metadata(item_codes)
	if bom_items:
		# defualt_item = frappe.db.get_single_value("Jewellery Settings", "defualt_item")
		items = frappe.get_all(
			"Jewellery System Item", {"parent": "Jewellery Settings"}, "item_code"
		)
		item_list = [row.get("item_code") for row in items]
		to_remove = [
			d
			for d in self.items
			if (
				self.bom_type not in ["Template", "Quotation"]
				and d.item_code == default_item
			)
			or (item_metadata.get(d.item_code) or {}).get("variant_of") in item_list
		]
		for d in to_remove:
			self.remove(d)

		for item_code, qty in bom_items.items():
			self.append(
				"items",
				{
					"item_code": item_code,
					"qty": qty,
					"uom": (item_metadata.get(item_code) or {}).get("stock_uom"),
					"rate": 0,
				},
			)

	if len(self.other_detail) > 0:
		# Other Detail is the source for these Items, so replace their rows
		# rather than appending another copy on every rebuild.
		other_item_codes = {row.item_code for row in self.other_detail}
		for d in [d for d in self.items if d.item_code in other_item_codes]:
			self.remove(d)
		for row in self.other_detail:
			self.append(
				"items",
				{
					"item_code": row.item_code,
					"qty": row.quantity,
					"uom": (item_metadata.get(row.item_code) or {}).get("stock_uom"),
					"rate": 0,
				},
			)


def _get_bom_item_metadata(item_codes):
	"""Batch Item metadata for this rebuild, keeping individual IN queries bounded."""
	item_codes = list(dict.fromkeys(code for code in item_codes if code))
	metadata = {}
	for start in range(0, len(item_codes), 200):
		for item in frappe.get_all(
			"Item",
			filters={"name": ["in", item_codes[start : start + 200]]},
			fields=["name", "stock_uom", "variant_of"],
			order_by=None,
		):
			metadata[item.name] = item
	# SQL name comparisons can be case/accent insensitive. A batch returns the
	# stored name, whereas callers may carry another spelling of that same link.
	# Resolve unmatched inputs with the original lookup semantics (also preserving
	# None for an actually missing Item), once per distinct input spelling.
	for item_code in item_codes:
		if item_code not in metadata:
			metadata[item_code] = frappe.db.get_value(
				"Item", item_code, ["stock_uom", "variant_of"], as_dict=True
			)
	return metadata


def update_item_price(self):
	if frappe.db.exists(
		"Item Price",
		{
			"item_code": self.item,
			"price_list": self.buying_price_list,
			"bom_no": self.name,
		},
	):
		name = frappe.db.get_value(
			"Item Price",
			{
				"item_code": self.item,
				"price_list": self.buying_price_list,
				"bom_no": self.name,
			},
			"name",
		)
		item_doc = frappe.get_doc("Item Price", name)
		item_doc.db_set("price_list_rate", self.total_cost)
		item_doc.db_update()
	else:
		_create_new_price_list(self)


def validate_weight(self):
	total_metal_quantity = 0.0
	total_diamond_weight = 0.0
	total_finding_weight = 0.0
	total_gemstone_weight = 0.0
	total_other_weight = 0.0
	# Sum of metal_detail quantities
	for row in self.metal_detail:
		if row.quantity:
			total_metal_quantity += row.quantity

	# Sum of diamond_detail (quantity * pcs)
	for row in self.diamond_detail:
		if row.quantity:
			total_diamond_weight += row.quantity

	for row in self.finding_detail:
		if row.quantity:
			total_finding_weight += flt(row.quantity)

	for row in self.gemstone_detail:
		if row.quantity:
			# gemstone weight in carat is usually sum of quantities
			total_gemstone_weight += flt(row.quantity)

	for row in self.get("other_detail", []):
		if row.quantity:
			total_other_weight += flt(row.quantity)

	self.metal_weight = total_metal_quantity
	self.diamond_weight = total_diamond_weight
	self.finding_weight = total_finding_weight
	self.finding_weight_ = total_finding_weight
	self.total_finding_weight_per_gram = total_finding_weight
	self.gemstone_weight = total_gemstone_weight
	self.other_weight = total_other_weight
	self.total_diamond_weight_in_gms = flt(self.diamond_weight / 5, 3)
	self.total_gemstone_weight_in_gms = flt(self.gemstone_weight / 5, 3)

	# self.metal_and_finding_weight = flt(self.metal_weight) + flt(self.finding_weight)
	# self.gross_weight = (
	# 	flt(self.metal_and_finding_weight)
	# 	+ flt(self.total_diamond_weight_in_gms)
	# 	+ flt(self.total_gemstone_weight_in_gms)
	# 	+ flt(self.other_weight)
	# )


def _create_new_price_list(self):
	item_price = frappe.new_doc("Item Price")
	item_price.price_list = self.buying_price_list
	item_price.item_code = self.item
	item_price.bom_no = self.name
	item_price.price_list_rate = self.total_cost
	item_price.save()


def validate_rating(self):
	# Exit quietly if ratio not provided
	if not self.gold_to_diamond_ratio:
		return

	try:
		ratio_value = float(self.gold_to_diamond_ratio)
	except (ValueError, TypeError):
		# If it's not a valid float, skip logic
		return

	gc_ratio_master = frappe.get_single("GC Ratio Master")
	for row in gc_ratio_master.gc_ratio:
		range_text = row.metal_to_gold_ratio_group.strip()
		try:
			if "-" in range_text:
				lower, upper = [float(x.strip()) for x in range_text.split("-")]
				if lower <= ratio_value <= upper:
					self.custom_rating = row.rating
					break

			elif "Above" in range_text:
				threshold = float(range_text.replace("Above", "").strip())
				if ratio_value > threshold:
					self.custom_rating = row.rating
					break

			elif "Below" in range_text:
				threshold = float(range_text.replace("Below", "").strip())
				if ratio_value < threshold:
					self.custom_rating = row.rating
					break

		except ValueError:
			frappe.msgprint(f"Skipping invalid range value: {range_text}")


def calculate_metal_qty(self):
	if self.metal_detail:
		color = []
		for row in self.metal_detail:
			if row.metal_colour and row.metal_colour not in color:
				color.append(row.metal_colour)

			if row.cad_weight and row.cad_to_finish_ratio:
				row.quantity = flt(row.cad_weight * row.cad_to_finish_ratio / 100)
		if color:
			AV = frappe.qb.DocType("Attribute Value")
			conditions = []
			for value in color:
				condition = AV.name.like(f"%{value}%")
				conditions.append(condition)
			query = frappe.qb.from_(AV).select(AV.name).where((AV.is_metal_colour == 1))
			for cond in conditions:
				query = query.where(cond)

			metal_colours = query.run()

			metal_colour = [
				i[0] for i in metal_colours if len(i[0].split("+")) == len(color)
			]
			if metal_colour:
				self.metal_colour = metal_colour[0]


def calculate_diamond_qty(self):
	for row in self.diamond_detail + self.gemstone_detail:
		row.weight_in_gms = flt(flt(row.quantity) / 5, 3)


def calculate_total(self):
	"""Calculate the total weight of metal, diamond, gemstone, and finding.
	Also calculate the gold to diamond ratio, and the diamond ratio.
	"""
	self.total_metal_weight = sum(row.quantity for row in self.metal_detail)
	self.metal_weight = self.total_metal_weight
	self.diamond_weight = sum(row.quantity for row in self.diamond_detail)
	self.total_diamond_weight_in_gms = (
		sum(row.quantity for row in self.diamond_detail) / 5
	)
	self.total_gemstone_weight = sum(row.quantity for row in self.gemstone_detail)
	self.gemstone_weight = self.total_gemstone_weight
	self.total_gemstone_weight_in_gms = (
		sum(row.quantity for row in self.gemstone_detail) / 5
	)
	self.finding_weight = sum(row.quantity for row in self.finding_detail)
	self.finding_weight_ = self.finding_weight
	self.total_diamond_pcs = sum(flt(row.pcs) for row in self.diamond_detail)
	self.total_gemstone_pcs = sum(flt(row.pcs) for row in self.gemstone_detail)
	self.total_other_weight = sum(row.quantity for row in self.other_detail)
	self.other_weight = self.total_other_weight
	# self.total_diamond_amount  = sum(row.diamond_rate_for_specified_quantity for row in self.diamond_detail)
	self.total_diamond_amount = sum(
		row.diamond_rate_for_specified_quantity or 0.0 for row in self.diamond_detail
	)
	# self.diamond_bom_amount = sum(row.diamond_rate_for_specified_quantity for row in self.diamond_detail)
	self.diamond_bom_amount = sum(
		row.diamond_rate_for_specified_quantity or 0.0 for row in self.diamond_detail
	)

	# self.metal_and_finding_weight = flt(self.metal_weight) + flt(self.finding_weight)
	# self.gold_to_diamond_ratio = (
	# 	flt(self.metal_and_finding_weight) / flt(self.diamond_weight) if self.diamond_weight else 0
	# )
	# self.diamond_ratio = (
	# 	flt(self.diamond_weight) / flt(self.total_diamond_pcs) if self.total_diamond_pcs else 0
	# )
	# self.gross_weight = (
	# 	flt(self.metal_and_finding_weight)
	# 	+ flt(self.total_diamond_weight_in_gms)
	# 	+ flt(self.total_gemstone_weight_in_gms)
	# 	+ flt(self.total_other_weight)
	# )
	# self.metal_to_diamond_ratio_excl_of_finding=(
	# 	flt(self.metal_weight) / flt(self.diamond_weight) if self.diamond_weight else 0
	# )
	# # frappe.throw(f"{self.metal_to_diamond_ratio_excl_of_finding}")
	# # Jay Added
	# self.custom_total_pure_weight = sum(
	# 	row.quantity * (flt(row.metal_purity) / 100) for row in self.metal_detail
	# )
	# self.custom_total_pure_finding_weight = sum(
	# 	row.quantity * (flt(row.metal_purity) / 100) for row in self.finding_detail
	# )
	# self.custom_net_pure_weight = (
	# 	self.custom_total_pure_weight + self.custom_total_pure_finding_weight
	# )
	# -----


def set_sepecifications(self):
	"""
	Sets Defualt Specifications(For Template BOM) and Modified Specifications FOR BOM
	"""
	fields_list = [
		"item_category",
		"item_subcategory",
		"product_size",
		"metal_target",
		"diamond_target",
		"metal_colour",
		"enamal",
		"rhodium",
		"gemstone_type",
		"gemstone_quality",
		"back_belt_patti",
		"black_beed",
		"black_beed_line",
		"two_in_one",
		"chain",
		"chain_type",
		"chain_length",
		"customer_chain",
		"chain_weight",
		"detachable",
		"total_length",
		"back_chain",
		"back_chain_size",
		"back_side_size",
		"chain_size",
		"kadi_to_mugappu",
		"space_between_mugappu",
		"breadth",
		"width",
		"back_belt_length",
	]

	# Set Defualt Specification For Template BOM
	if self.bom_type == "Template":
		bom = frappe.db.get_list("BOM", {"name": self.name}, "*")
		if bom:
			specifications = "".join(
				f"{key} - {val} \n"
				for key, val in bom[0].items()
				if key in fields_list and val is not None
			)
			self.defualt_specifications = specifications
	else:
		set_specifications_for_modified_bom(self, fields_list)


def set_specifications_for_modified_bom(self, fields_list):
	"""
	Set Modified Specifications Based On Values Changed From Defualt BOM.
	Defualt Specifications and Modified Specifications are `TEXT` fields.
	"""
	temp_bom = frappe.db.get_list(
		"BOM", {"item": self.item, "bom_type": "Template"}, "*"
	)
	temp_bom_dict = {}
	if temp_bom:
		for key, val in temp_bom[0].items():
			if key in fields_list:
				temp_bom_dict[key] = val
	modified_specifications = ""
	if self.is_new():
		self.defualt_specifications = "".join(
			f"{key} - {val} \n" for key, val in temp_bom_dict.items()
		)
		return

	new_fields = [
		{"item_category": self.item_category},
		{"item_subcategory": self.item_subcategory},
		{"product_size": self.product_size},
		{"metal_target": self.metal_target},
		{"diamond_target": self.diamond_target},
		{"metal_colour": self.metal_colour},
		{"enamal": self.enamal},
		{"rhodium": self.rhodium},
		{"gemstone_type": self.gemstone_type},
		{"gemstone_quality": self.gemstone_quality},
		{"back_belt_patti": self.back_belt_patti},
		{"black_beed": self.black_beed},
		{"black_beed_line": self.black_beed_line},
		{"chain": self.chain},
		{"chain_type": self.chain_type},
		{"chain_length": self.chain_length},
		{"customer_chain": self.customer_chain},
		{"chain_weight": self.chain_weight},
		{"detachable": self.detachable},
		{"total_length": self.total_length},
		{"back_chain": self.back_chain},
		{"back_chain_size": self.back_chain_size},
		{"back_side_size": self.back_side_size},
		{"chain_size": self.chain_size},
		{"kadi_to_mugappu": self.kadi_to_mugappu},
		{"space_between_mugappu": self.space_between_mugappu},
		{"width": self.width},
		{"back_belt_length": self.back_belt_length},
	]
	new_dict = {}
	for i in new_fields:
		for key, val in i.items():
			new_dict[key] = val

	for key, val in new_dict.items():
		if temp_bom_dict.get(key):
			temp_bom_val = temp_bom_dict[key]
			if val != temp_bom_val and val:
				modified_specifications += f"{key} - {val} \n"
	self.defualt_specifications = "".join(
		f"{key} - {val} \n" for key, val in temp_bom_dict.items() if val is not None
	)
	self.modified_specifications = modified_specifications


# @frappe.whitelist()
# def check_diamond_sieve_size_tolerance_value_exist(filters):
# 	result = frappe.get_all(
# 		"Attribute Value Diamond Sieve Size",
# 		fields=[
# 			"diamond_quality",
# 			"diamond_shape",
# 			"from_weight",
# 			"to_weight",
# 			"for_universal_value",
# 		],
# 		filters=filters,
# 	)
# 	return result


@frappe.whitelist()
def check_diamond_sieve_size_tolerance_value_exist(filters):
	if isinstance(filters, str):
		filters = frappe.parse_json(filters)

	result = frappe.get_all(
		"Attribute Value Diamond Sieve Size",
		filters=filters,
		fields=[
			"name",
			"parent",
			"diamond_shape",
			"diamond_quality",
			"from_weight",
			"to_weight",
			"for_universal_value",
		],
	)

	return {
		"site": frappe.local.site,
		"filters_received": filters,
		"result": result,
	}


@frappe.whitelist()
def get_weight_in_cts_from_attribute_value(filters):
	result = frappe.get_all(
		"Attribute Value", fields=["weight_in_cts"], filters=filters
	)
	return result


@frappe.whitelist()
def get_quality_diamond_sieve_size_tolerance_value(filters):
	result = frappe.get_all(
		"Attribute Value Diamond Sieve Size",
		fields=[
			"diamond_quality",
			"diamond_shape",
			"from_weight",
			"to_weight",
			"for_universal_value",
		],
		filters=filters,
	)
	return result


@frappe.whitelist()
def get_records_universal_attribute_value(filters):
	result = frappe.get_all(
		"Attribute Value Diamond Sieve Size",
		fields=["diamond_quality", "diamond_shape", "from_weight", "to_weight"],
		filters=filters,
	)
	return result


@frappe.whitelist()
def get_bom_details(serial_no, customer):
	try:
		return frappe.get_doc("BOM", {"tag_no": serial_no, "is_active": 1})
	except Exception as e:
		frappe.db.rollback()
		frappe.log_error(e)


def calculate_rates(self):
	gross_weight = self.gross_weight if self.get("gross_weight") else 0
	gemstone_weight = self.gemstone_weight if self.get("gemstone_weight") else 0
	finding_weight = self.finding_weight if self.get("finding_weight") else 0
	other_weight = self.other_weight if self.get("other_weight") else 0
	diamond_weight = self.diamond_weight if self.get("diamond_weight") else 0
	self.diamond_inclusive = flt(
		gross_weight - gemstone_weight - finding_weight - other_weight, 3
	)
	self.net_wt = flt(
		gross_weight
		- (diamond_weight / 5)
		- gemstone_weight
		- finding_weight
		- other_weight,
		3,
	)


def update_totals(parent_doctype, parent_doctype_name):
	self = frappe.get_doc(parent_doctype, parent_doctype_name)
	self.doc_pricision = (
		2
		if frappe.db.get_value(
			"Customer", self.customer, "custom_consider_2_digit_for_bom"
		)
		else 3
	)
	gold_gst_rate = frappe.db.get_single_value("Jewellery Settings", "gold_gst_rate")

	gold_bom_amount = making_charge = total_making_amount = making_fg_purchase = 0
	for row in self.metal_detail + self.finding_detail:
		metal_purity = frappe.db.get_value(
			"Metal Criteria",
			{
				"parent": self.customer,
				"metal_type": row.metal_type,
				"metal_touch": row.metal_touch,
			},
			"metal_purity",
		)
		company_metal_purity = row.purity_percentage or 0
		if not metal_purity:
			metal_purity = company_metal_purity

		row_updates = {
			"amount": flt(row.quantity) * row.rate,
			"fg_purchase_amount": flt(row.quantity) * row.fg_purchase_rate,
			"making_amount": row.making_rate * row.quantity,
		}
		row_updates["wastage_amount"] = row.wastage_rate * row_updates["amount"] / 100

		making_charge += row_updates["making_amount"]
		total_making_amount += row_updates["making_amount"]
		gold_bom_amount += row_updates["amount"]
		making_fg_purchase += row_updates["fg_purchase_amount"]

		if flt(company_metal_purity, 3) != flt(metal_purity, 3):
			# company_rate = (
			# 	flt(self.gold_rate_with_gst) * flt(company_metal_purity) / (100 + int(gold_gst_rate))
			# )
			company_rate = (
				flt(row.rate) * flt(company_metal_purity) / (100 + int(gold_gst_rate))
			)
			company_amount = flt(row.quantity) * company_rate
			row_updates["difference"] = row_updates["amount"] - company_amount
		else:
			row_updates["difference"] = 0

		row.db_set(row_updates)

	self.db_set(
		{
			"gold_bom_amount": gold_bom_amount,
			"making_charge": making_charge,
			"total_making_amount": total_making_amount,
			"making_fg_purchase": making_fg_purchase,
		}
	)

	diamond_bom_amount = 0
	for row in self.diamond_detail:
		diamond_rate_for_specified_quantity = row.total_diamond_rate * row.quantity
		if row.is_customer_item and not row.total_diamond_rate:
			# Customer-supplied stone with a zero Rate (Outwork): only the handling
			# charge is billed, so Amount = handling rate x weight in cts.
			diamond_rate_for_specified_quantity = flt(row.handling_rate) * row.quantity
		row.db_set(
			"diamond_rate_for_specified_quantity", diamond_rate_for_specified_quantity
		)
		diamond_bom_amount += diamond_rate_for_specified_quantity
	self.db_set("diamond_bom_amount", diamond_bom_amount)

	gemstone_bom_amount = 0
	for row in self.gemstone_detail:
		gemstone_rate_for_specified_quantity = row.total_gemstone_rate * row.quantity
		row.db_set(
			"gemstone_rate_for_specified_quantity", gemstone_rate_for_specified_quantity
		)
		gemstone_bom_amount += gemstone_rate_for_specified_quantity
	self.db_set("gemstone_bom_amount", gemstone_bom_amount)
