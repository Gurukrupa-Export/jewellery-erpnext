# Copyright (c) 2023, Nirali and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, cstr, flt

from jewellery_erpnext.jewellery_erpnext.customization.utils.ownership_priority import (
	stamp_produce_rows_from_consumes,
)
from jewellery_erpnext.utils import get_doc_values, get_item_from_attribute


class MainSlip(Document):
	def autoname(self):
		department = frappe.get_value(
			"Department", self.department, "custom_abbreviation"
		)  # self.department.split("-")[0]
		# initials = department.split(" ")
		if not department:
			frappe.throw(f"{self.department} please set department abbreviation")
		self.dep_abbr = department  # "".join([word[0] for word in initials if word])
		self.type_abbr = self.metal_type[0]
		if self.metal_colour:
			self.color_abbr = self.metal_colour[0]
		elif self.allowed_colours:
			self.color_abbr = str(self.allowed_colours).upper()
		else:
			self.color_abbr = None

	def validate(self):
		dynamic_field = "subcontractor"
		dynamic_value = self.subcontractor
		if not self.for_subcontracting:
			dynamic_field = "employee"
			dynamic_value = self.employee
			self.validate_metal_properties()

		if self.flags.ignore_validations:
			return

		if not self.warehouse:
			self.warehouse = frappe.db.get_value(
				"Warehouse",
				{
					"disabled": 0,
					"company": self.company,
					dynamic_field: dynamic_value,
					"warehouse_type": "Manufacturing",
				},
			)
		if not self.raw_material_warehouse:
			self.raw_material_warehouse = frappe.db.get_value(
				"Warehouse",
				{
					"disabled": 0,
					"company": self.company,
					dynamic_field: dynamic_value,
					"warehouse_type": "Raw Material",
				},
			)

		if not self.warehouse or not self.raw_material_warehouse:
			frappe.throw(
				_("Please set warehouse for {0}: {1}").format(
					"subcontractor" if self.for_subcontracting else "employee",
					self.subcontractor if self.for_subcontracting else self.employee,
				)
			)
		field_map = {
			"10KT": "wax_to_gold_10",
			"14KT": "wax_to_gold_14",
			"18KT": "wax_to_gold_18",
			"22KT": "wax_to_gold_22",
			"24KT": "wax_to_gold_24",
		}
		if self.is_tree_reqd:
			# ratio = frappe.db.get_value(
			# 	"Manufacturing Setting", {"company": self.company}, field_map.get(self.metal_touch)
			# )
			ratio = frappe.db.get_value(
				"Manufacturing Setting",
				{"manufacturer": self.manufacturer},
				field_map.get(self.metal_touch),
			)
			self.computed_gold_wt = flt(self.tree_wax_wt) * flt(ratio)
		if (
			not self.is_new()
			and self.computed_gold_wt > 0
			and not frappe.db.exists("Material Request", {"to_main_slip": self.name})
		):
			create_material_request(self)
		self.update_batch_details()

	def update_batch_details(self):
		batch_details = frappe._dict()
		loss_details = frappe._dict()
		variant_dict = frappe._dict()

		self.issue_metal = 0
		self.receive_metal = 0
		self.operation_issue = 0
		self.operation_receive = 0
		self.pending_metal = 0

		for row in self.stock_details:
			if row.variant_of not in ["M", "F"]:
				continue

			if not variant_dict.get(row.item_code):
				variant_dict[row.item_code] = row.variant_of

			key = (row.item_code, row.batch_no, row.inventory_type)
			batch_data = batch_details.setdefault(
				key,
				frappe._dict(
					{
						"qty": 0,
						"consume_qty": 0,
						"mop_qty": 0,
						"mop_consume_qty": 0,
						"employee_qty": 0,
						"inventory_type": row.inventory_type,
						"customer": row.customer,
					}
				),
			)

			batch_data["qty"] += row.qty
			batch_data["consume_qty"] += row.consume_qty or 0
			batch_data["employee_qty"] += row.employee_qty or 0
			batch_data["mop_qty"] += row.mop_qty
			batch_data["mop_consume_qty"] += row.mop_consume_qty

		for row in self.batch_details:
			key = (row.item_code, row.batch_no, row.inventory_type)

			if not batch_details.get(key):
				continue

			batch_entry = batch_details[key]
			self.issue_metal += batch_entry["qty"]
			self.receive_metal += (
				batch_entry["consume_qty"] + batch_entry["employee_qty"]
			)
			self.operation_issue += batch_entry["mop_qty"]
			self.operation_receive += batch_entry["mop_consume_qty"]

			batch_entry["exists"] = True

			if row.qty != batch_entry["qty"]:
				row.qty = batch_entry["qty"]

			if row.consume_qty != batch_entry["consume_qty"]:
				row.consume_qty = batch_entry["consume_qty"]

			if row.employee_qty != batch_entry["employee_qty"]:
				row.employee_qty = batch_entry["employee_qty"]

			if row.mop_qty != batch_entry["mop_qty"]:
				row.mop_qty = batch_entry["mop_qty"]

			if row.mop_consume_qty != batch_entry["mop_consume_qty"]:
				row.mop_consume_qty = batch_entry["mop_consume_qty"]

			loss_details[key[0]] = loss_details.get(key[0], 0) + (
				(
					batch_entry["qty"]
					- (batch_entry["consume_qty"] + batch_entry["employee_qty"])
				)
				+ batch_entry["mop_qty"]
				- batch_entry["mop_consume_qty"]
			)

		new_batch_entries = []

		for row, batch_entry in batch_details.items():
			if batch_entry.get("exists"):
				continue

			self.issue_metal += batch_entry["qty"]
			self.receive_metal += batch_entry["consume_qty"]
			self.operation_issue += batch_entry["mop_qty"]
			self.operation_receive += batch_entry["mop_consume_qty"]

			new_batch_entries.append(
				frappe._dict(
					{
						"item_code": row[0],
						"batch_no": row[1],
						"qty": batch_entry["qty"],
						"consume_qty": batch_entry["consume_qty"],
						"employee_qty": batch_entry["employee_qty"],
						"mop_qty": batch_entry["mop_qty"],
						"mop_consume_qty": batch_entry["mop_consume_qty"],
						"inventory_type": batch_entry["inventory_type"],
						"customer": batch_entry.get("customer"),
					}
				)
			)

			loss_details[row[0]] = loss_details.get(row[0], 0) + (
				(
					batch_entry["qty"]
					- (batch_entry["consume_qty"] + batch_entry["employee_qty"])
				)
				+ batch_entry["mop_qty"]
				- batch_entry["mop_consume_qty"]
			)

		for row in new_batch_entries:
			self.append("batch_details", row)

		# if new_batch_entries:self.append("batch_details", new_batch_entries)

		# self.batch_details = []
		# loss_details = {}
		# self.issue_metal = 0
		# self.receive_metal = 0
		# self.operation_issue = 0
		# self.operation_receive = 0
		# self.pending_metal = 0
		# for row in batch_details:
		# 	if flt(batch_details[row]["consume_qty"], 3) > flt(batch_details[row]["qty"], 3):
		# 		frappe.throw(_("Can not consume more material then assigned material for {0}").format(row))
		# 	self.issue_metal += batch_details[row]["qty"]
		# 	self.receive_metal += batch_details[row]["consume_qty"]
		# 	self.operation_issue += batch_details[row]["mop_qty"]
		# 	self.operation_receive += batch_details[row]["mop_consume_qty"]
		# 	# self.pending_metal = (self.issue_metal + self.operation_issue) - (
		# 	# 	self.receive_metal + self.operation_receive
		# 	# )
		# 	self.append(
		# 		"batch_details",
		# 		{
		# 			"item_code": row[0],
		# 			"batch_no": row[1],
		# 			"qty": batch_details[row]["qty"],
		# 			"consume_qty": batch_details[row]["consume_qty"],
		# 			"mop_qty": batch_details[row]["mop_qty"],
		# 			"mop_consume_qty": batch_details[row]["mop_consume_qty"],
		# 			"inventory_type": batch_details[row]["inventory_type"],
		# 			"customer": batch_details[row].get("customer"),
		# 		},
		# 	)

		# 	loss_details[row[0]] = loss_details.get(row[0], 0) + (
		# 		(batch_details[row]["qty"] - batch_details[row]["consume_qty"])
		# 		+ batch_details[row]["mop_qty"]
		# 		- batch_details[row]["mop_consume_qty"]
		# 	)
		self.pending_metal = (self.issue_metal + self.operation_issue) - (
			self.receive_metal + self.operation_receive
		)
		# for row,value in batch_details.items():
		# 	if flt(value.get("consume_qty"), 3) > flt(value("qty"), 3):
		# 		frappe.throw(_("Can not consume more material then assigned material for {0}").format(row))
		# 	self.issue_metal += value.get("qty")
		# 	self.receive_metal += value.get("consume_qty")
		# 	self.operation_issue += value.get("mop_qty")
		# 	self.operation_receive += value.get("mop_consume_qty")

		# 	self.append(
		# 		"batch_details",
		# 		{
		# 			"item_code": row[0],
		# 			"batch_no": row[1],
		# 			"qty":value.get("qty"),
		# 			"consume_qty":value.get("consume_qty"),
		# 			"mop_qty":value.get("mop_qty"),
		# 			"mop_consume_qty":value.get("mop_consume_qty"),
		# 			"inventory_type":value.get("inventory_type"),
		# 			"customer":value.get("customer"),
		# 		},
		# 	)

		# 	loss_details[row[0]] = loss_details.get(row[0], 0) + (
		# 		(value.get("qty") - value.get("consume_qty"))
		# 		+ value.get("mop_qty")
		# 		- value.get("mop_consume_qty")
		# 	)
		# self.pending_metal = (self.issue_metal + self.operation_issue) - (
		# 		self.receive_metal + self.operation_receive
		# 	)
		# existing_loss_data = {
		# 	row.item_code: {"msl_qty": flt(row.msl_qty, 3), "received_qty": row.received_qty}
		# 	for row in self.loss_details
		# }

		for row in self.loss_details:
			if not loss_details.get(row.item_code) or loss_details[row.item_code] <= 0:
				continue

			msl_qty = flt(loss_details[row.item_code], 3)

			if row.msl_qty != msl_qty:
				row.msl_qty = msl_qty

			loss_details[row.item_code] = 0

		for row in loss_details:
			if loss_details[row] <= 0:
				continue

			self.append(
				"loss_details",
				{
					"item_code": row,
					"variant_of": variant_dict.get(row),
					"msl_qty": flt(loss_details[row], 3),
				},
			)

	def on_submit(self):
		not_finished_mop = []
		for row in self.main_slip_operation:
			if (
				frappe.db.get_value(
					"Manufacturing Operation", row.manufacturing_operation, "status"
				)
				!= "Finished"
			):
				if row.manufacturing_work_order not in not_finished_mop:
					not_finished_mop.append(row.manufacturing_work_order)

		if not_finished_mop:
			frappe.throw(
				_(
					"Below mentioned Manufacturing Operations are not finished yet.<br> {0}"
				).format(",".join(not_finished_mop))
			)
		# Each loss row mints a metal-loss Repack and then a Material Transfer to
		# Department, each after the previous entry's Bins. Take both counters once, here,
		# before any Bin; with per-type naming the second one would otherwise be taken while
		# Bins are held.
		if self.loss_details:
			from jewellery_erpnext.jewellery_erpnext.lock_order import (
				preallocate_series_for_docs,
				series_stubs,
			)

			preallocate_series_for_docs(
				*series_stubs(self.company, "Repack", "Material Transfer to Department")
			)
		frappe.db.MAX_WRITES_PER_TRANSACTION *= 16
		for row in self.loss_details:
			create_loss_stock_entries(
				self,
				row.item_code,
				row.variant_of,
				row.received_qty,
				(row.msl_qty - row.received_qty),
			)

	def validate_metal_properties(self):
		for row in self.main_slip_operation:
			mwo = frappe.db.get_value(
				"Manufacturing Work Order",
				row.manufacturing_work_order,
				[
					"metal_type",
					"metal_touch",
					"metal_purity",
					"metal_colour",
					"multicolour",
					"allowed_colours",
				],
				as_dict=1,
			)

			if mwo.multicolour == 0:
				if (
					mwo.metal_type != self.metal_type
					or mwo.metal_touch != self.metal_touch
					or mwo.metal_purity != self.metal_purity
					or (self.check_color and mwo.metal_colour != self.metal_colour)
				):
					frappe.throw(
						f"Metal properties in MWO: <b>{row.manufacturing_work_order}</b> do not match the main slip, </br><b>Metal Properties: (MT:{mwo.metal_type}, MTC:{mwo.metal_touch}, MP:{mwo.metal_purity}, MC:{mwo.allowed_colors})</b>"
					)

	def before_insert(self):
		if self.is_tree_reqd:
			self.tree_number = create_tree_number(self)


def create_material_request(doc):
	mr = frappe.new_doc("Material Request")
	mr.material_request_type = "Material Transfer"
	item = get_item_from_attribute(
		doc.metal_type, doc.metal_touch, doc.metal_purity, doc.metal_colour
	)
	if not item:
		return
	mr.schedule_date = frappe.utils.nowdate()
	mr.to_main_slip = doc.name
	mr.department = doc.department
	mr.custom_manufacturer = doc.manufacturer
	mr.append(
		"items",
		{
			"item_code": item,
			"qty": doc.computed_gold_wt,
			"warehouse": frappe.db.get_value(
				"Warehouse", {"disabled": 0, "department": doc.department}, "name"
			),
		},
	)
	mr.save()


# def create_tree_number():
# 	doc = frappe.get_doc({"doctype": "Tree Number"}).insert()
# 	return doc.name
def create_tree_number(self):
	doc = frappe.get_doc({"doctype": "Tree Number", "company": self.company}).insert()
	return doc.name


@frappe.whitelist()
def create_stock_entries(
	main_slip,
	actual_qty,
	metal_loss,
	metal_type,
	metal_touch,
	metal_purity,
	metal_colour=None,
):
	item = get_item_from_attribute(metal_type, metal_touch, metal_purity, metal_colour)
	if not item:
		frappe.throw(_("No Item found for selected atrributes in main slip"))
	if flt(actual_qty) <= 0:
		return
	doc = frappe.get_doc("Main Slip", main_slip)

	batch_data = []
	for row in doc.batch_details:
		if row.qty != row.consume_qty and row.item_code == item:
			batch_data.append(
				{
					"batch_no": row.batch_no,
					"qty": row.qty - row.consume_qty,
					"inventory_type": row.inventory_type,
				}
			)

	variant_of = frappe.db.get_value("Item", item, "variant_of")

	create_metal_loss(doc, item, variant_of, flt(metal_loss), batch_data)
	stock_entry = frappe.new_doc("Stock Entry")
	stock_entry.stock_entry_type = "Material Transfer to Department"
	stock_entry.main_slip = doc.name
	stock_entry.subcontractor = doc.subcontractor

	for row in batch_data:
		if actual_qty > 0:
			if (row.consume_qty + actual_qty) <= row.qty:
				se_qty = actual_qty
				actual_qty = 0
			else:
				se_qty = row.qty - row.consume_qty
				actual_qty -= se_qty

		stock_entry.append(
			"items",
			{
				"item_code": item,
				"qty": flt(actual_qty),
				"s_warehouse": doc.warehouse,
				"t_warehouse": doc.loss_warehouse,
				"main_slip": main_slip,
				"to_department": doc.department,
				"manufacturer": doc.manufacturer,
				"inventory_type": row.inventory_type,
			},
		)
	stock_entry.save()
	stock_entry.submit()


def create_loss_stock_entries(self, item, variant_of, actual_qty, metal_loss):
	if not item:
		frappe.throw(_("No Item found for selected atrributes in main slip"))
	if flt(actual_qty) <= 0 and metal_loss == 0:
		return

	batch_data = []
	for row in self.batch_details:
		if (row.qty != row.employee_qty) and row.item_code == item:
			batch_data.append(
				{
					"batch_no": row.batch_no,
					"qty": flt(row.qty - row.employee_qty, 3),
					"inventory_type": row.inventory_type,
				}
			)
		# if (row.qty != row.consume_qty) and row.item_code == item:
		# 	batch_data.append(
		# 		{
		# 			"batch_no": row.batch_no,
		# 			"qty": flt(row.qty - row.consume_qty, 3),
		# 			"inventory_type": row.inventory_type,
		# 		}
		# 	)
		# elif (row.mop_qty != row.mop_consume_qty) and row.item_code == item:
		# 	batch_data.append(
		# 		{
		# 			"batch_no": row.batch_no,
		# 			"mop_qty": flt(row.mop_qty - row.mop_consume_qty, 3),
		# 			"inventory_type": row.inventory_type,
		# 		}
		# 	)

	create_metal_loss(self, item, variant_of, flt(metal_loss, 3), batch_data)
	if actual_qty > 0:
		stock_entry = frappe.new_doc("Stock Entry")
		stock_entry.stock_entry_type = "Material Transfer to Department"
		stock_entry.main_slip = self.name
		stock_entry.subcontractor = self.subcontractor
		stock_entry.auto_created = 1
		dep_warehouse = frappe.db.get_value(
			"Warehouse",
			{
				"company": self.company,
				"disabled": 0,
				"department": self.department,
				"warehouse_type": "Raw Material",
			},
		)
		for row in batch_data:
			qty = 0
			if row.get("qty"):
				warehouse = self.raw_material_warehouse
				qty = row.get("qty")
			elif row.get("mop_qty"):
				warehouse = self.warehouse
				qty = row.get("mop_qty")
			if actual_qty > 0 and qty > 0:
				if actual_qty <= qty:
					se_qty = actual_qty
					actual_qty = 0
				else:
					se_qty = qty
					actual_qty -= se_qty

				stock_entry.append(
					"items",
					{
						"item_code": item,
						"qty": flt(se_qty, 3),
						"s_warehouse": warehouse,
						"t_warehouse": dep_warehouse,  # self.loss_warehouse changes by Rajnibhai
						"main_slip": self.name,
						"to_department": self.department,
						"manufacturer": self.manufacturer,
						"inventory_type": row["inventory_type"],
						"batch_no": row["batch_no"],
						"use_serial_batch_fields": 1,
					},
				)

		stock_entry.save()
		stock_entry.submit()


@frappe.whitelist()
def create_process_loss(
	main_slip,
	mop,
	item,
	qty,
	consume_qty,
	metal_loss,
	batch_no,
	inventory_type,
	customer=None,
):
	qty = flt(qty, 3)
	metal_loss = flt(metal_loss, 3)

	doc = get_doc_values(
		"Main Slip",
		main_slip,
		[
			"name",
			"company",
			"department",
			"employee",
			"manufacturer",
			"raw_material_warehouse",
			"subcontractor",
		],
	)

	se_doc = frappe.new_doc("Stock Entry")
	se_doc.stock_entry_type = "Process Loss"
	se_doc.purpose = "Repack"
	se_doc.manufacturing_operation = mop
	se_doc.department = doc.department
	se_doc.to_department = doc.department
	se_doc.employee = doc.employee
	se_doc.subcontractor = doc.subcontractor
	se_doc.auto_created = 1

	dust_item = get_item_loss_item(
		doc.company,
		item,
		item[0],
	)
	variant_of = item[0]

	variant_loss_details = frappe.db.get_value(
		"Variant Loss Warehouse",
		{"parent": doc.manufacturer, "variant": variant_of},
		["loss_warehouse", "consider_department_warehouse", "warehouse_type"],
		as_dict=1,
	)

	loss_warehouse = None
	if variant_loss_details:
		if variant_loss_details.get("loss_warehouse"):
			loss_warehouse = variant_loss_details.get("loss_warehouse")

		elif variant_loss_details.get(
			"consider_department_warehouse"
		) and variant_loss_details.get("warehouse_type"):
			loss_warehouse = frappe.db.get_value(
				"Warehouse",
				{
					"disabled": 0,
					"department": doc.department,
					"warehouse_type": variant_loss_details.get("warehouse_type"),
				},
			)

	if not loss_warehouse:
		frappe.throw(_("Default loss warehouse is not set in Manufacturer loss table"))

	se_doc.append(
		"items",
		{
			"item_code": item,
			"s_warehouse": doc.raw_material_warehouse,
			"t_warehouse": None,
			"to_employee": None,
			"employee": doc.employee,
			"to_subcontractor": None,
			"use_serial_batch_fields": True,
			"serial_and_batch_bundle": None,
			"subcontractor": doc.subcontractor,
			"main_slip": doc.name,
			"qty": abs(metal_loss),
			"manufacturing_operation": mop,
			"department": doc.department,
			"to_department": doc.department,
			"manufacturer": doc.manufacturer,
			"material_request": None,
			"material_request_item": None,
			"inventory_type": inventory_type,
			"batch_no": batch_no,
		},
	)
	if frappe.db.get_value("Item", dust_item, "valuation_rate") == 0:
		frappe.db.set_value(
			"Item", dust_item, "valuation_rate", se_doc.items[0].get("basic_rate") or 1
		)
	se_doc.append(
		"items",
		{
			"item_code": dust_item,
			"s_warehouse": None,
			"t_warehouse": loss_warehouse,
			"to_employee": None,
			"employee": doc.employee,
			"to_subcontractor": None,
			"use_serial_batch_fields": True,
			"serial_and_batch_bundle": None,
			"subcontractor": doc.subcontractor,
			"to_main_slip": None,
			"qty": abs(metal_loss),
			"department": doc.department,
			"to_department": doc.department,
			"manufacturer": doc.manufacturer,
			"material_request": None,
			"material_request_item": None,
			"inventory_type": inventory_type,
		},
	)

	se_doc.save()
	se_doc.submit()

	return se_doc.name


def create_metal_loss(doc, item, variant_of, metal_loss, batch_data, mop=None):
	variant_loss_details = frappe.db.get_value(
		"Variant Loss Warehouse",
		{"parent": doc.manufacturer, "variant": variant_of},
		["loss_warehouse", "consider_department_warehouse", "warehouse_type"],
		as_dict=1,
	)

	if variant_loss_details and variant_loss_details.get("loss_warehouse"):
		loss_warehouse = variant_loss_details.get("loss_warehouse")

	elif variant_loss_details.get(
		"consider_department_warehouse"
	) and variant_loss_details.get("warehouse_type"):
		loss_warehouse = frappe.db.get_value(
			"Warehouse",
			{
				"disabled": 0,
				"department": doc.department,
				"warehouse_type": variant_loss_details.get("warehouse_type"),
			},
		)

	if not loss_warehouse:
		frappe.throw(_("Default loss warehouse is not set in Manufacturer loss table"))

	if metal_loss <= 0:
		return
	metal_loss_item = get_item_loss_item(doc.company, item, variant_of)

	if not item:
		frappe.msgprint(
			_(
				"Please set item for metal loss in Manufacturing Setting for selected company"
			)
		)
		return
	se = frappe.new_doc("Stock Entry")
	se.stock_entry_type = "Repack"
	se.main_slip = doc.name
	se.subcontractor = doc.subcontractor
	se.auto_created = 1
	se.manufacturing_opeartion = mop

	repack_qty = metal_loss
	for row in batch_data:
		if row.get("qty") == 0:
			continue
		warehouse = doc.raw_material_warehouse
		qty = row.get("qty")
		if metal_loss > 0:
			if metal_loss <= qty:
				se_qty = metal_loss
				metal_loss = 0
			else:
				se_qty = qty
				metal_loss -= se_qty
			row["qty"] -= se_qty
			se.append(
				"items",
				{
					"item_code": item,
					"qty": se_qty,
					"s_warehouse": warehouse,
					"t_warehouse": None,
					"main_slip": doc.name,
					"to_department": doc.department,
					"manufacturer": doc.manufacturer,
					"inventory_type": row["inventory_type"],
					"customer": row.get("customer"),
					"batch_no": row["batch_no"],
					"use_serial_batch_fields": True,
				},
			)
	# The produce row's ownership is NOT hardcoded. It used to be pinned to
	# "Regular Stock", so repacking a customer's metal minted company scrap: the
	# batch created from this row reads inventory_type/customer straight off it via
	# Batch.custom_voucher_detail_no. Leave it unset and let the shared stamper
	# carry the consumed rows' ownership across, splitting pro-rata if the consume
	# rows belong to different owners.
	se.append(
		"items",
		{
			"item_code": metal_loss_item,
			"qty": repack_qty,
			"s_warehouse": None,
			"t_warehouse": loss_warehouse or warehouse,
			"main_slip": doc.name,
			"to_department": doc.department,
			"manufacturer": doc.manufacturer,
		},
	)
	stamp_produce_rows_from_consumes(se)

	se.save()
	se.submit()


# A loss variant always has to be able to RECEIVE stock; its template never does.
# The app seeds the loss templates non-stock on purpose (create_test_data seeds ML
# and FL with is_stock_item = 0, has_variants = 1), and ERPNext copies
# is_stock_item down from template to variant whenever that field is listed in
# Item Variant Settings -- which it is by default, since set_default_fields only
# excludes has_variants, attributes and a handful of naming/price fields. So a
# loss variant is BORN non-stock, and the only thing that corrects it is the
# follow-up save in get_item_loss_item below.
#
# Worse, Item.on_update -> update_variants re-pushes the template's flags onto
# every existing variant, and does it in a background job (enqueue_after_commit)
# once a template has more than 30 variants -- always true for diamonds. So a
# loss item that was corrected weeks ago silently goes non-stock again the next
# time anyone saves its template.
#
# Without this guard the Process Loss Stock Entry dies inside ERPNext's
# validate_item with a bare "<item> is not a stock Item", naming an item the
# operator has never heard of and cannot fix.
LOSS_ITEM_REQUIRED_FLAGS = {"is_stock_item": 1, "has_variants": 0}


def ensure_loss_item_stockable(item_code):
	"""Guarantee a resolved loss item can actually receive stock.

	Call this at the POINT OF USE -- immediately before a Stock Entry is built
	from the loss item -- not inside ``get_item_loss_item``. That function already
	returns a doc it has just saved with ``is_stock_item = 1``, so a check there
	would be provably redundant; what it cannot cover is the template's
	``update_variants`` job committing in the gap between resolution and the Stock
	Entry insert, which is exactly where the live failure happened.

	Returns ``item_code`` unchanged so callers can wrap a resolution expression.
	A correct item costs exactly one extra read, which is the normal case.

	Repairs through ``frappe.db.set_value`` rather than ``doc.save()`` on purpose:
	``Item.validate`` -> ``cant_change()`` throws outright when ``is_stock_item``
	changes on an item that already has linked submitted documents, which would
	turn a repairable state into a hard failure in the middle of a submit.
	``update_modified=False`` keeps the repair from bumping ``modified``, so it
	cannot feed back into the template's own variant push.
	"""
	if not item_code:
		return item_code

	current = frappe.db.get_value(
		"Item", item_code, ["is_stock_item", "has_variants", "disabled"], as_dict=True
	)
	# Best effort, and deliberately so. A missing Item, or any answer that is not
	# the mapping this asked for, means the flags cannot be read -- and this repair
	# must never itself be what breaks a submit. Falling through leaves the
	# pre-existing behaviour intact: the caller's own "could not resolve" guard and
	# ERPNext's validate_item both report an unusable loss item far more clearly
	# than a half-read of the Item master would.
	if not isinstance(current, dict) or not current:
		return item_code

	if cint(current.get("disabled")):
		frappe.throw(
			_(
				"Loss item <b>{0}</b> is disabled, so process loss cannot be booked "
				"against it. Re-enable the item, or point the Variant Loss Table at "
				"a different loss variant."
			).format(item_code)
		)

	changed = {
		field: value
		for field, value in LOSS_ITEM_REQUIRED_FLAGS.items()
		if cint(current.get(field)) != value
	}
	if not changed:
		return item_code

	frappe.db.set_value("Item", item_code, changed, update_modified=False)
	# Logged rather than silent: this repairing repeatedly for the same item means
	# its template is re-pushing non-stock flags, which is a data fix (drop
	# is_stock_item from Item Variant Settings), not something code should hide.
	frappe.logger("jewellery_erpnext").info(
		f"ensure_loss_item_stockable: repaired {item_code} -> {changed}"
	)
	return item_code


def get_item_loss_item(
	company, item, variant_of="M", loss_type=None, loss_variant=None
):
	"""``loss_variant`` is a mapping the caller has already resolved (e.g. scoped to one
	Manufacturer). The unscoped Variant Loss Table lookup below returns whichever
	manufacturer's row it meets first, so a caller that knows the manufacturer must pass it."""
	if loss_variant:
		variant_name = loss_variant
	elif loss_type:
		variant_name = frappe.db.get_value(
			"Variant Loss Table",
			{"variant": variant_of, "loss_type": loss_type},
			"loss_variant",
		)
		# Resolve strictly by loss type: when no loss variant is configured for
		# this variant + loss type, do NOT fall back to the source's own template
		# (that would resolve to the source item itself). Surface a clear error so
		# the mapping can be configured in the Variant Loss Table.
		if not variant_name:
			frappe.throw(
				_(
					"No Loss Variant is configured for variant <b>{0}</b> and Loss Type "
					"<b>{1}</b>. Please configure it in the Variant Loss Table."
				).format(variant_of, loss_type)
			)
	else:
		variant_name = frappe.db.get_value(
			"Variant Loss Table", {"variant": variant_of}, "loss_variant"
		)
		if not variant_name:
			variant_name = variant_of

	item_attr_dict = {}
	for row in frappe.db.get_all(
		"Item Variant Attribute", {"parent": item}, ["attribute", "attribute_value"]
	):
		item_attr_dict.update({row.attribute: row.attribute_value})
	from jewellery_erpnext.utils import set_items_from_attribute

	# loss_item = get_any_item_from_attribute(variant_name, item_attr_dict)
	loss_item = set_items_from_attribute(
		variant_name,
		frappe.db.get_all(
			"Item Variant Attribute",
			{"parent": item},
			["attribute as item_attribute", "attribute_value"],
		),
		# Born stockable, rather than inserted with the template's is_stock_item = 0
		# and corrected by the save below. The correction is still needed for items
		# that already exist, but a fresh one should never hit the database wrong.
		stockable=True,
	)

	if loss_item:
		return _sync_loss_item(loss_item)
	else:
		return create_loss_item(variant_name, item_attr_dict)


def _sync_loss_item(loss_item):
	"""Save the resolved loss item only when a tracked field actually differs.

	``get_item_loss_item`` runs on every loss posting, so an unconditional
	``save()`` re-ran every Item hook -- including DB-resident Server Scripts,
	which are invisible to git -- thousands of times a day. Three of the flags
	below are in ERPNext's ``cant_change`` restricted set, so a no-op re-save is
	not free: it is a chance to throw on an item we had no need to touch.
	"""
	desired = {
		"include_item_in_manufacturing": 1,
		"has_variants": 0,
		"is_stock_item": 1,
		"has_batch_no": 1,
		"create_new_batch": 1,
		"gst_hsn_code": frappe.db.get_value(
			"Item", loss_item.variant_of, "gst_hsn_code"
		),
	}
	if loss_item.is_new():
		# Loss stock is batch-tracked, never serialized: has_serial_no wins over
		# has_batch_no in ERPNext's bundle dispatch (stock/serial_batch_bundle.py)
		# and no serial series is ever configured for a loss variant, so a
		# serialized loss item cannot receive stock at all. Only set on a new doc --
		# cant_change blocks the field once the item has submitted stock.
		desired["has_serial_no"] = 0

	# cstr mirrors cant_change's own diff (0 vs None must not read as a change),
	# so we save exactly when ERPNext would consider something changed.
	changed = {f: v for f, v in desired.items() if cstr(loss_item.get(f)) != cstr(v)}
	if not changed:
		return loss_item.name

	loss_item.update(changed)
	loss_item.save()
	return loss_item.name


def get_main_slip_item(main_slip):
	ms = frappe.db.get_value(
		"Main Slip",
		main_slip,
		["metal_type", "metal_touch", "metal_purity", "metal_colour"],
		as_dict=1,
	)
	item = get_item_from_attribute(
		ms.metal_type, ms.metal_touch, ms.metal_purity, ms.metal_colour
	)
	return item


def create_loss_item(item, item_attr_dict):
	from erpnext.controllers.item_variant import create_variant

	if not item:
		frappe.throw(
			_(
				"Loss Variant Template Item is missing. Please configure Variant Loss Table."
			)
		)

	variant = create_variant(item, item_attr_dict)
	variant.include_item_in_manufacturing = 1
	variant.is_stock_item = 1
	variant.has_batch_no = 1
	# Batch-tracked, never serialized -- create_variant copies has_serial_no down
	# from the loss template, and a serialized loss item cannot receive stock.
	variant.has_serial_no = 0
	variant.create_new_batch = 1
	variant.gst_hsn_code = frappe.db.get_value(
		"Item", variant.variant_of, "gst_hsn_code"
	)
	variant.save()

	return variant.name


@frappe.whitelist()
def get_any_item_from_attribute(variant_of, attributes):
	Item = frappe.qb.DocType("Item")
	ItemVariantAttribute = frappe.qb.DocType("Item Variant Attribute")
	conditions = []
	join_tables = []

	for row in attributes:
		table_name = frappe.scrub(row)
		alias = ItemVariantAttribute.as_(table_name)
		join_tables.append(alias)
		conditions.append(
			(alias.attribute == row) & (alias.attribute_value == attributes[row])
		)

	# Construct the main query
	query = (
		frappe.qb.from_(Item)
		.select(Item.name.as_("item_code"))
		.where(Item.variant_of == variant_of)
	)
	# Add joins
	for alias in join_tables:
		query = query.left_join(alias).on(Item.name == alias.parent)

	# Apply conditions
	for condition in conditions:
		query = query.where(condition)

	query = query.groupby(Item.name)
	# Execute query
	data = query.run()

	if data:
		return data[0][0]
	return None
