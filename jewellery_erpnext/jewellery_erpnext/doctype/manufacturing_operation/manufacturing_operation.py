# Copyright (c) 2023, Nirali and contributors
# For license information, please see license.txt

import json
import string

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.model.naming import make_autoname
from frappe.query_builder import Criterion, CustomFunction
from frappe.query_builder.functions import IfNull, Max, Sum
from frappe.utils import (
	cint,
	cstr,
	flt,
	get_datetime,
	now,
	time_diff,
	time_diff_in_hours,
	time_diff_in_seconds,
)

from jewellery_erpnext.customer_subcontracting.customer_goods_eligibility import (
	CUSTOMER_GOODS_FLAG_LABEL,
	can_be_customer_goods,
)
from jewellery_erpnext.jewellery_erpnext.customization.batch.doc_events.utils import (
	carry_rates_from_source_batches,
)
from jewellery_erpnext.jewellery_erpnext.doc_events.bom_utils import clear_kggk_source
from jewellery_erpnext.jewellery_erpnext.doc_events.mwo_mop_link import (
	bold,
	enforcing,
	report,
	same,
)
from jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log import (
	get_available_qty_pcs_for_mop_item,
	get_current_mop_balance_rows,
	get_employee_ir_loss_map,
	get_last_mop_index,
	get_mop_transfer_pcs_rows,
	get_mwo_balance_rows,
	get_operation_owners,
)
from jewellery_erpnext.refining.constants import BATCH_TYPE_UNUSED
from jewellery_erpnext.utils import (
	carat_to_gram,
	clamp_negative_balance,
	get_doc_values,
	set_values_in_bulk,
	update_existing,
)


class OperationSequenceError(frappe.ValidationError):
	pass


class OverlapError(frappe.ValidationError):
	pass


class ManufacturingOperation(Document):
	# timer code
	def reset_timer_value(self, args):
		self.started_time = None

		if args.get("status") in ["WIP", "Finished"]:
			self.current_time = 0.0

			if args.get("status") == "WIP":
				self.started_time = get_datetime(args.get("start_time"))

		if args.get("status") == "Resume Job":
			args["status"] = "WIP"

		if args.get("status"):
			self.status = args.get("status")

	# timer code
	def add_start_time_log(self, args):
		if "department_from_time" in args:
			self.append("department_time_logs", args)
		else:
			self.append("time_logs", args)

	# timer code
	def add_time_log(self, args):
		last_row = []
		employees = args.employees
		# if isinstance(employees, str):
		# 	employees = json.loads(employees)
		if self.time_logs and len(self.time_logs) > 0:
			last_row = self.time_logs[-1]

		self.reset_timer_value(args)
		if last_row and args.get("complete_time"):
			for row in self.time_logs:
				if not row.to_time:
					row.update(
						{
							"to_time": get_datetime(args.get("complete_time")),
							# "operation": args.get("sub_operation")
							# "completed_qty": args.get("completed_qty") or 0.0,
						}
					)
		elif args.get("start_time"):
			new_args = frappe._dict(
				{
					"from_time": get_datetime(args.get("start_time")),
					# "operation": args.get("sub_operation"),
					# "completed_qty": 0.0,
				}
			)

			if employees:
				# for name in employees:
				new_args.employee = employees
				self.add_start_time_log(new_args)
			else:
				self.add_start_time_log(new_args)

		if self.status in ["QC Pending", "On Hold"]:
			self.current_time = time_diff_in_seconds(
				last_row.to_time, last_row.from_time
			)

		self.save()

	def validate(self):
		if self.flags.ignore_validation:
			self.set_start_finish_time()
			return

		if self.is_new():
			return

		# A desk / API save must not reopen an operation the work order has moved past: that
		# recreates two "current" operations. Internal writers set flags.ignore_validation
		# (returned above) or write with set_value, so they never reach this check.
		from jewellery_erpnext.jewellery_erpnext.doc_events.current_operation_guard import (
			validate_manual_reopen,
		)
		from jewellery_erpnext.jewellery_erpnext.doctype.parent_manufacturing_order.doc_events.close_open import (
			validate_operation_hold,
		)

		validate_manual_reopen(self)
		# Hold here is the PMO's (Hold / Open / Close), not the timer's "On Hold".
		validate_operation_hold(self)

		self.set_start_finish_time()
		# self.sync_weights_from_mop_log()
		# self.validate_loss()
		self.validate_operation()

	def sync_weights_from_mop_log(self):
		"""Recompute header weights from the current MOP Log snapshot so the header
		never drifts from the virtual ledger.

		``MOPLog.validate`` updates one prefix family at a time via ``frappe.db.set_value``
		and does not run through ``ManufacturingOperation.validate``. Without this call
		the header can carry stale ``diamond_wt`` / ``gemstone_wt`` after a Material
		Request bridges new D/G items in (or after a cancellation removes them).

		Skip when the caller asks to bypass (e.g. flow that intentionally overrides
		header weights, or partial-state saves during clone/copy).
		"""
		if self.flags.get("skip_weight_sync"):
			return
		try:
			self.update_weights()
		except Exception:
			frappe.log_error(
				title=f"MOP weight resync failed: {self.name}",
				message=frappe.get_traceback(),
			)

	def validate_operation(self):
		customer = frappe.db.get_value(
			"Parent Manufacturing Order", self.manufacturing_order, "customer"
		)

		ignored_department = []
		if customer:
			ignored_department = frappe.db.get_all(
				"Ignore Department For MOP", {"parent": customer}, ["department"]
			)

		ignored_department = [row.department for row in ignored_department]
		if self.operation in ignored_department:
			frappe.throw(_("Customer not requireed this operation"))

		if self.manufacturing_work_order:
			if (
				self.department == "Computer Aided Designing - GEPL"
				or self.department == "Computer Aided Manufacturing - GEPL"
			):
				item = frappe.get_doc("Item", self.item_code)
				existing_row = (
					item.custom_cam_weight_detail[0]
					if item.custom_cam_weight_detail
					else None
				)
				if existing_row:
					existing_row.cad_numbering_file = self.cad_numbering_file
					existing_row.support_cam_file = self.support_cam_file
					existing_row.platform_wt = self.platform_wt
					existing_row.rpt_wt_issue = self.rpt_wt_issue
					existing_row.rpt_wt_receive = self.rpt_wt_receive
					existing_row.estimated_rpt_wt = self.estimated_rpt_wt
					existing_row.rpt_wt_loss = self.rpt_wt_loss
				else:
					item.append(
						"custom_cam_weight_detail",
						{
							"cad_numbering_file": self.cad_numbering_file,
							"support_cam_file": self.support_cam_file,
							"platform_wt": self.platform_wt,
							"rpt_wt_issue": self.rpt_wt_issue,
							"rpt_wt_receive": self.rpt_wt_receive,
							"estimated_rpt_wt": self.estimated_rpt_wt,
							"rpt_wt_loss": self.rpt_wt_loss,
						},
					)
				item.save()

	def on_update(self):
		self.attach_cad_cam_file_into_item_master()  # To set MOP doctype CAD-CAM Attachment's & respective details into Item Master.
		# self.set_wop_weight_details()  # To Set WOP doctype Weight details from MOP Doctype.
		self.set_pmo_weight_details_in_bulk()  # To Set PMO doctype Weight details from MOP Doctype.

	# timer code
	def validate_time_logs(self):
		self.total_minutes = 0.0
		# self.total_completed_qty = 0.0

		if self.get("time_logs"):
			for d in self.get("time_logs")[-1:]:
				if (
					d.to_time
					and get_datetime(d.from_time) > get_datetime(d.to_time)
					and get_datetime(d.from_time) < get_datetime(d.to_time)
				):
					frappe.throw(
						_("Row {0}: From time must be less than to time").format(d.idx)
					)

				# data = self.get_overlap_for(d)
				# if data:
				# 	frappe.throw(
				# 		_("Row {0}: From Time and To Time of {1} is overlapping with {2}").format(
				# 			d.idx, self.name, data.name
				# 		),
				# 		OverlapError,
				# 	)

				if d.from_time and d.to_time:
					d.time_in_mins = time_diff_in_hours(d.to_time, d.from_time) * 60
					in_hours = time_diff(d.to_time, d.from_time)
					d.time_in_hour = str(in_hours)[:-3]
					for i in self.get("time_logs"):
						self.total_minutes += i.time_in_mins

					default_shift = frappe.db.get_value(
						"Employee", d.employee, "default_shift"
					)
					if default_shift:
						shift_hours = frappe.db.get_value(
							"Shift Type", default_shift, ["start_time", "end_time"]
						)
						total_shift_hours = time_diff(shift_hours[1], shift_hours[0])

						if in_hours >= total_shift_hours:
							d.time_in_days = in_hours / total_shift_hours

		# department timer code
		if self.get("department_time_logs"):
			for d in self.get("department_time_logs")[-1:]:
				if (
					d.department_to_time
					and get_datetime(d.department_from_time)
					> get_datetime(d.department_to_time)
					and get_datetime(d.department_from_time)
					< get_datetime(d.department_to_time)
				):
					frappe.throw(
						_("Row {0}: From time must be less than to time").format(d.idx)
					)

				if d.department_from_time and d.department_to_time:
					d.time_in_mins = (
						time_diff_in_hours(d.department_to_time, d.department_from_time)
						* 60
					)

					in_hours = time_diff(d.department_to_time, d.department_from_time)
					d.time_in_hour = str(in_hours)[:-3]

					time_diff_hour = (
						time_diff_in_hours(d.department_to_time, d.department_from_time)
						/ 24
					)
					d.time_in_days = str(time_diff_hour)[:6]
					# frappe.throw(f"{d.time_in_mins} ||| {d.time_in_hour}   ||| {str(d.time_in_days)[:6]} ||| {d.time_in_days}")

			# frappe.throw('HOLD')

			# if d.completed_qty and not self.sub_operations:
			# 	self.total_completed_qty += d.completed_qty

			# self.total_completed_qty = flt(self.total_completed_qty, self.precision("total_completed_qty"))

		# for row in self.sub_operations:
		# 	self.total_completed_qty += row.completed_qty

	# timer code
	# def update_corrective_in_work_order(self, wo):
	# 	wo.corrective_operation_cost = 0.0
	# 	for row in frappe.get_all(
	# 		"Job Card",
	# 		fields=["total_time_in_mins", "hour_rate"],
	# 		filters={"is_corrective_job_card": 1, "docstatus": 1, "work_order": self.work_order},
	# 	):
	# 		wo.corrective_operation_cost += flt(row.total_time_in_mins) * flt(row.hour_rate)

	# 	wo.calculate_operating_cost()
	# 	wo.flags.ignore_validate_update_after_submit = True
	# 	wo.save()

	# timer code
	def get_current_operation_data(self):
		return frappe.get_all(
			"Job Card",
			fields=[
				"sum(total_time_in_mins) as time_in_mins",
				"sum(total_completed_qty) as completed_qty",
				"sum(process_loss_qty) as process_loss_qty",
			],
			filters={
				"docstatus": 1,
				"work_order": self.work_order,
				"operation_id": self.operation_id,
				"is_corrective_job_card": 0,
			},
		)

	# timer code
	def get_overlap_for(self, args, check_next_available_slot=False):
		production_capacity = 1

		jc = frappe.qb.DocType("Manufacturing Operation")
		# jctl = frappe.qb.DocType("Job Card Time Log")
		jctl = frappe.qb.DocType("Manufacturing Operation Time Log")

		time_conditions = [
			((jctl.from_time < args.from_time) & (jctl.to_time > args.from_time)),
			((jctl.from_time < args.to_time) & (jctl.to_time > args.to_time)),
			((jctl.from_time >= args.from_time) & (jctl.to_time <= args.to_time)),
		]

		if check_next_available_slot:
			time_conditions.append(
				((jctl.from_time >= args.from_time) & (jctl.to_time >= args.to_time))
			)

		query = (
			frappe.qb.from_(jctl)
			.from_(jc)
			.select(jc.name.as_("name"), jctl.from_time, jctl.to_time)
			#    , jc.workstation, jc.workstation_type
			.where(
				(jctl.parent == jc.name)
				& (Criterion.any(time_conditions))
				& (jctl.name != f"{args.name or 'No Name'}")
				& (jc.name != f"{args.parent or 'No Name'}")
				& (jc.docstatus < 2)
			)
			.orderby(jctl.to_time, order=frappe.qb.desc)
		)

		# if self.workstation_type:
		# 	query = query.where(jc.workstation_type == self.workstation_type)

		# if self.workstation:
		# 	production_capacity = (
		# 		frappe.get_cached_value("Workstation", self.workstation, "production_capacity") or 1
		# 	)
		# 	query = query.where(jc.workstation == self.workstation)

		if args.get("employee"):
			# override capacity for employee
			production_capacity = 1
			query = query.where(jctl.employee == args.get("employee"))

		existing = query.run(as_dict=True)
		if not self.has_overlap(production_capacity, existing):
			return {}
		if existing and production_capacity > len(existing):
			return

		# if self.workstation_type:
		# 	if workstation := self.get_workstation_based_on_available_slot(existing):
		# 		self.workstation = workstation
		# 		return None

		return existing[0] if existing else None

	def has_overlap(self, production_capacity, time_logs):
		overlap = False
		if production_capacity == 1 and len(time_logs) >= 1:
			return True
		if not len(time_logs):
			return False

		# sorting overlapping job cards as per from_time
		time_logs = sorted(time_logs, key=lambda x: x.get("from_time"))
		# alloted_capacity has key number starting from 1. Key number will increment by 1 if non sequential job card found
		# if key number reaches/crosses to production_capacity means capacity is full and overlap error generated
		# this will store last to_time of sequential job cards
		alloted_capacity = {1: time_logs[0]["to_time"]}
		# flag for sequential Job card found
		sequential_job_card_found = False
		for i in range(1, len(time_logs)):
			# scanning for all Existing keys
			for key in alloted_capacity.keys():
				# if current Job Card from time is greater than last to_time in that key means these job card are sequential
				if alloted_capacity[key] <= time_logs[i]["from_time"]:
					# So update key's value with last to_time
					alloted_capacity[key] = time_logs[i]["to_time"]
					# flag is true as we get sequential Job Card for that key
					sequential_job_card_found = True
					# Immediately break so that job card to time is not added with any other key except this
					break
			# if sequential job card not found above means it is overlapping  so increment key number to alloted_capacity
			if not sequential_job_card_found:
				# increment key number
				key = key + 1
				# for that key last to time is assigned.
				alloted_capacity[key] = time_logs[i]["to_time"]
		if len(alloted_capacity) >= production_capacity:
			# if number of keys greater or equal to production caoacity means full capacity is utilized and we should throw overlap error
			return True
		return overlap

	def update_weights(self):
		res = get_material_wt(self)
		self.update(res)

	def validate_loss(self):
		if self.is_new() or not self.loss_details:
			return
		items = get_stock_entries_against_mfg_operation(self)
		for row in self.loss_details:
			if row.item_code not in items.keys():
				frappe.throw(
					_("Row #{0}: Invalid item for loss").format(row.idx),
					title=_("Loss Details"),
				)
			if row.stock_uom != items[row.item_code].get("uom"):
				# frappe.throw(
				# 	_(f"Row #{row.idx}: UOM should be {items[row.item_code].get('uom')}"), title="Loss Details"
				# )
				frappe.throw(
					_("Row #{0}: UOM should be {1}").format(
						row.idx, items[row.item_code].get("uom")
					),
					title=_("Loss Details"),
				)
			if row.stock_qty > items[row.item_code].get("qty", 0):
				# frappe.throw(
				# 	_(f"Row #{row.idx}: qty cannot be greater than {items[row.item_code].get('qty',0)}"),
				# 	title="Loss Details",
				# )
				frappe.throw(
					_("Row #{0}: qty cannot be greater than {1}").format(
						row.idx, items[row.item_code].get("qty", 0)
					),
					title=_("Loss Details"),
				)

	def set_start_finish_time(self):
		if self.has_value_changed("status"):
			if self.status == "WIP" and not self.start_time and self.time_logs:
				self.start_time = self.time_logs[0].from_time
			elif not self.department_starttime and self.department_starttime:
				self.department_starttime = self.department_time_logs[
					0
				].department_from_time
			elif self.status == "Finished":
				if not self.start_time and self.time_logs:
					self.start_time = self.time_logs[0].from_time
				if self.time_logs:
					self.finish_time = self.time_logs[-1].to_time

	def attach_cad_cam_file_into_item_master(self):
		# self.ref_name = self.name
		existing_child = self.get_existing_child(
			"Item", self.item_code, "Cam Weight Detail", self.name
		)

		# record_filter_from_mnf_setting = frappe.get_all(
		# 	"CAM Weight Details Mapping",
		# 	filters={"parent": self.company, "parenttype": "Manufacturing Setting"},
		# 	fields=["operation"],
		# )

		record_filter_from_mnf_setting = frappe.get_all(
			"CAM Weight Details Mapping",
			filters={
				"parent": self.manufacturer,
				"parenttype": "Manufacturing Setting",
			},
			fields=["operation"],
		)
		if existing_child:
			# Update the existing row
			existing_child.update(
				{
					"cad_numbering_file": self.cad_numbering_file,
					"support_cam_file": self.support_cam_file,
					"mop_series": self.name,
					"platform_wt": self.platform_wt,
					"rpt_wt_issue": self.rpt_wt_issue,
					"rpt_wt_receive": self.rpt_wt_receive,
					"rpt_wt_loss": self.rpt_wt_loss,
					"estimated_rpt_wt": self.estimated_rpt_wt,
				}
			)
			existing_child.save()
		else:
			# Create a new child record
			filter_record = [
				row.get("operation") for row in record_filter_from_mnf_setting
			]
			if self.operation in filter_record:
				self.add_child_record(
					"Item",
					self.item_code,
					"Cam Weight Detail",
					{
						"cad_numbering_file": self.cad_numbering_file,
						"support_cam_file": self.support_cam_file,
						"mop_reference": self.name,
						"mop_series": self.name,
						"platform_wt": self.platform_wt,
						"rpt_wt_issue": self.rpt_wt_issue,
						"rpt_wt_receive": self.rpt_wt_receive,
						"rpt_wt_loss": self.rpt_wt_loss,
						"estimated_rpt_wt": self.estimated_rpt_wt,
					},
				)

	def get_existing_child(
		self, parent_doctype, parent_name, child_doctype, mop_reference
	):
		# Check if the child record already exists
		existing_child = frappe.get_all(
			child_doctype,
			filters={
				"parent": parent_name,
				"parenttype": parent_doctype,
				"mop_reference": mop_reference,
				"mop_series": self.ref_name,
			},
			fields=["name"],
		)
		if existing_child:
			return frappe.get_doc(child_doctype, existing_child[0]["name"])
		else:
			return None

	def add_child_record(
		self, parent_doctype, parent_name, child_doctype, child_fields
	):
		# Create a new child document
		child_doc = frappe.get_doc(
			{
				"doctype": child_doctype,
				"parent": parent_name,
				"parenttype": parent_doctype,
				"parentfield": "custom_cam_weight_detail",
			}
		)
		# Set values for the child document fields
		for fieldname, value in child_fields.items():
			child_doc.set(fieldname, value)
		# Save the child document
		child_doc.insert()

	@frappe.whitelist()
	def create_fg(self):
		from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_work_order.doc_events.refinery_mwo import (
			refuse_refinery_mwo,
		)

		# A Refinery Work Order carries refinery material, never a finished good.
		refuse_refinery_mwo(self.manufacturing_work_order, _("Finished Goods"))
		se_name, _fg_serial = create_manufacturing_entry(self)
		pmo = frappe.db.get_value(
			"Manufacturing Work Order",
			self.manufacturing_work_order,
			"manufacturing_order",
		)
		wo = frappe.get_all(
			"Manufacturing Work Order", {"manufacturing_order": pmo}, pluck="name"
		)
		set_values_in_bulk("Manufacturing Work Order", wo, {"status": "Completed"})
		create_finished_goods_bom(self, se_name)

	@frappe.whitelist()
	def get_stock_entry(self):
		StockEntry = frappe.qb.DocType("Stock Entry")
		# StockEntryDetail = frappe.qb.DocType("Stock Entry Detail")
		StockEntryMopItem = frappe.qb.DocType("Stock Entry Detail")

		data = (
			frappe.qb.from_(StockEntryMopItem)
			.left_join(StockEntry)
			.on(StockEntryMopItem.parent == StockEntry.name)
			.select(
				StockEntry.manufacturing_work_order,
				StockEntry.manufacturing_operation,
				StockEntry.department,
				StockEntry.to_department,
				StockEntry.employee,
				StockEntry.stock_entry_type,
				StockEntryMopItem.parent,
				StockEntryMopItem.item_code,
				StockEntryMopItem.item_name,
				StockEntryMopItem.qty,
				StockEntryMopItem.uom,
			)
			.where(
				(StockEntry.docstatus == 1)
				& (StockEntryMopItem.manufacturing_operation == self.name)
			)
			.orderby(StockEntry.modified, order=frappe.qb.desc)
		).run(as_dict=True)

		total_qty = len([item["qty"] for item in data])
		return frappe.render_template(
			"jewellery_erpnext/jewellery_erpnext/doctype/manufacturing_operation/stock_entry.html",
			{"data": data, "total_qty": total_qty},
		)

	@frappe.whitelist()
	def get_stock_summary(self):
		StockEntry = frappe.qb.DocType("Stock Entry")
		# StockEntryDetail = frappeqb.DocType("Stock Entry Detail")
		StockEntryMopItem = frappe.qb.DocType("Stock Entry Detail")

		# Subquery for max modified stock entry per manufacturing operation
		max_se_subquery = (
			frappe.qb.from_(StockEntry)
			.select(
				Max(StockEntry.modified).as_("max_modified"),
				StockEntry.manufacturing_operation,
			)
			.where(StockEntry.docstatus == 1)
			.groupby(StockEntry.manufacturing_operation)
		).as_("max_se")

		# Main query
		data = (
			frappe.qb.from_(StockEntryMopItem)
			.left_join(max_se_subquery)
			.on(
				StockEntryMopItem.manufacturing_operation
				== max_se_subquery.manufacturing_operation
			)
			.left_join(StockEntry)
			.on(
				(StockEntryMopItem.parent == StockEntry.name)
				& (StockEntry.modified == max_se_subquery.max_modified)
			)
			.select(
				StockEntry.manufacturing_work_order,
				StockEntry.manufacturing_operation,
				StockEntryMopItem.parent,
				StockEntryMopItem.item_code,
				StockEntryMopItem.item_name,
				StockEntryMopItem.inventory_type,
				StockEntryMopItem.pcs,
				StockEntryMopItem.batch_no,
				StockEntryMopItem.qty,
				StockEntryMopItem.uom,
			)
			.where(
				(StockEntry.docstatus == 1)
				& (StockEntryMopItem.manufacturing_operation == self.name)
			)
		).run(as_dict=True)

		total_qty = 0
		for row in data:
			if row.uom == "Carat":
				total_qty += row.get("qty", 0) * 0.2
			else:
				total_qty += row.get("qty", 0)
		total_qty = round(total_qty, 4)
		return frappe.render_template(
			"jewellery_erpnext/jewellery_erpnext/doctype/manufacturing_operation/stock_summery.html",
			{"data": data, "total_qty": total_qty},
		)

	def set_wop_weight_details(self):
		get_wop_weight = frappe.db.get_value(
			"Manufacturing Operation",
			{
				"manufacturing_work_order": self.manufacturing_work_order,
				"status": ["!=", "Not Started"],
			},
			[
				"gross_wt",
				"net_wt",
				"diamond_wt",
				"gemstone_wt",
				"finding_wt",
				"other_wt",
				"received_gross_wt",
				"received_net_wt",
				"loss_wt",
				"diamond_wt_in_gram",
				"diamond_pcs",
				"gemstone_pcs",
			],
			order_by="modified DESC",
			as_dict=1,
		)
		if get_wop_weight is None:
			return
		else:
			frappe.db.set_value(
				"Manufacturing Work Order",
				self.manufacturing_work_order,
				{
					"gross_wt": get_wop_weight.gross_wt,
					"net_wt": get_wop_weight.net_wt,
					"finding_wt": get_wop_weight.finding_wt,
					"diamond_wt": get_wop_weight.diamond_wt,
					"gemstone_wt": get_wop_weight.gemstone_wt,
					"other_wt": get_wop_weight.other_wt,
					"received_gross_wt": get_wop_weight.received_gross_wt,
					"received_net_wt": get_wop_weight.received_net_wt,
					"loss_wt": get_wop_weight.loss_wt,
					"diamond_wt_in_gram": get_wop_weight.diamond_wt_in_gram,
					"diamond_pcs": get_wop_weight.diamond_pcs,
					"gemstone_pcs": get_wop_weight.gemstone_pcs,
				},
				update_modified=False,
			)
			# frappe.throw(str(get_wop_weight))

	def set_pmo_weight_details(self):
		ManufacturingWorkOrder = frappe.qb.DocType("Manufacturing Work Order")

		get_mwo_weight = (
			frappe.qb.from_(ManufacturingWorkOrder)
			.select(
				Sum(ManufacturingWorkOrder.gross_wt).as_("gross_wt"),
				Sum(ManufacturingWorkOrder.net_wt).as_("net_wt"),
				Sum(ManufacturingWorkOrder.finding_wt).as_("finding_wt"),
				Sum(ManufacturingWorkOrder.diamond_wt).as_("diamond_wt"),
				Sum(ManufacturingWorkOrder.gemstone_wt).as_("gemstone_wt"),
				Sum(ManufacturingWorkOrder.other_wt).as_("other_wt"),
				Sum(ManufacturingWorkOrder.received_gross_wt).as_("received_gross_wt"),
				Sum(ManufacturingWorkOrder.received_net_wt).as_("received_net_wt"),
				Sum(ManufacturingWorkOrder.loss_wt).as_("loss_wt"),
				Sum(ManufacturingWorkOrder.diamond_wt_in_gram).as_(
					"diamond_wt_in_gram"
				),
				Sum(ManufacturingWorkOrder.diamond_pcs).as_("diamond_pcs"),
				Sum(ManufacturingWorkOrder.gemstone_pcs).as_("gemstone_pcs"),
			)
			.where(
				(ManufacturingWorkOrder.manufacturing_order == self.manufacturing_order)
				& (ManufacturingWorkOrder.docstatus == 1)
			)
		).run(as_dict=True)

		if get_mwo_weight is None:
			return
		else:
			# Have to Check this
			frappe.db.set_value(
				"Parent Manufacturing Order",
				self.manufacturing_order,
				{
					"gross_weight": get_mwo_weight[0].gross_wt or 0,
					"net_weight": get_mwo_weight[0].net_wt or 0,
					"diamond_weight": get_mwo_weight[0].diamond_wt or 0,
					"gemstone_weight": get_mwo_weight[0].gemstone_wt or 0,
					"finding_weight": get_mwo_weight[0].finding_wt or 0,
					"other_weight": get_mwo_weight[0].other_wt or 0,
				},
				update_modified=False,
			)

			# To Set Product WT on PMO Tolerance METAL/Diamond/Gemstone Table.
			docname = self.manufacturing_order
			metal_product_tolerance_list = frappe.db.get_all(
				"Metal Product Tolerance", {"parent": docname}, pluck="name"
			)
			for mpt_name in metal_product_tolerance_list:
				frappe.db.set_value(
					"Metal Product Tolerance",
					mpt_name,
					"product_wt",
					get_mwo_weight[0].gross_wt or get_mwo_weight[0].net_wt or 0,
				)

			diamond_product_tolerance_list = frappe.db.get_all(
				"Diamond Product Tolerance", {"parent": docname}, pluck="name"
			)
			for dpt_name in diamond_product_tolerance_list:
				frappe.db.set_value(
					"Diamond Product Tolerance",
					dpt_name,
					"product_wt",
					get_mwo_weight[0].diamond_wt or 0,
				)

			gemstone_product_tolerance_list = frappe.db.get_all(
				"Gemstone Product Tolerance", {"parent": docname}, pluck="name"
			)
			for gpt_name in gemstone_product_tolerance_list:
				frappe.db.set_value(
					"Gemstone Product Tolerance",
					gpt_name,
					"product_wt",
					get_mwo_weight[0].gemstone_wt or 0,
				)

	def set_pmo_weight_details_in_bulk(self):
		ManufacturingWorkOrder = frappe.qb.DocType("Manufacturing Work Order")

		# Step 1: Aggregate MWO weights
		get_mwo_weight = (
			frappe.qb.from_(ManufacturingWorkOrder)
			.select(
				Sum(ManufacturingWorkOrder.gross_wt).as_("gross_wt"),
				Sum(ManufacturingWorkOrder.net_wt).as_("net_wt"),
				Sum(ManufacturingWorkOrder.finding_wt).as_("finding_wt"),
				Sum(ManufacturingWorkOrder.diamond_wt).as_("diamond_wt"),
				Sum(ManufacturingWorkOrder.gemstone_wt).as_("gemstone_wt"),
				Sum(ManufacturingWorkOrder.other_wt).as_("other_wt"),
				Sum(ManufacturingWorkOrder.received_gross_wt).as_("received_gross_wt"),
				Sum(ManufacturingWorkOrder.received_net_wt).as_("received_net_wt"),
				Sum(ManufacturingWorkOrder.loss_wt).as_("loss_wt"),
				Sum(ManufacturingWorkOrder.diamond_wt_in_gram).as_(
					"diamond_wt_in_gram"
				),
				Sum(ManufacturingWorkOrder.diamond_pcs).as_("diamond_pcs"),
				Sum(ManufacturingWorkOrder.gemstone_pcs).as_("gemstone_pcs"),
			)
			.where(
				(ManufacturingWorkOrder.manufacturing_order == self.manufacturing_order)
				& (ManufacturingWorkOrder.docstatus == 1)
			)
		).run(as_dict=True)

		if not get_mwo_weight:
			return

		data = get_mwo_weight[0]

		# Step 2: Update Parent Manufacturing Order
		frappe.db.set_value(
			"Parent Manufacturing Order",
			self.manufacturing_order,
			{
				"gross_weight": data.gross_wt or 0,
				"net_weight": data.net_wt or 0,
				"diamond_weight": data.diamond_wt or 0,
				"gemstone_weight": data.gemstone_wt or 0,
				"finding_weight": data.finding_wt or 0,
				"other_weight": data.other_wt or 0,
			},
			update_modified=False,
		)

		# Step 3: Dynamic bulk update of tolerance tables
		docname = self.manufacturing_order

		tolerance_map = {
			"Metal Product Tolerance": data.gross_wt or data.net_wt or 0,
			"Diamond Product Tolerance": data.diamond_wt or 0,
			"Gemstone Product Tolerance": data.gemstone_wt or 0,
		}

		for doctype, product_wt in tolerance_map.items():
			docnames = frappe.db.get_all(doctype, {"parent": docname}, pluck="name")
			updates = {name: {"product_wt": product_wt} for name in docnames}

			if updates:
				frappe.db.bulk_update(
					doctype=doctype, doc_updates=updates, update_modified=False
				)


def resolve_target_item_code(doc):
	"""Item this doc's FG BOM/operations are for: ``doc.new_item`` if set, else the
	item on ``doc.design_id_bom``. Single source of truth so the Manufacturing
	Operation scoping query (``to_prepare_data_for_make_mnf_stock_entry``) and the FG
	BOM copy (``create_finished_goods_bom``) never disagree about which item they mean.
	"""
	if doc.get("new_item"):
		return doc.new_item
	if doc.get("design_id_bom"):
		return frappe.db.get_value("BOM", doc.design_id_bom, "item")
	return None


def _resolve_operation_minutes(mop_name, header_minutes=0):
	"""Real total_minutes for one Manufacturing Operation, tolerating a stale/zero
	header value. total_minutes is denormalized from the Time Log child table and can
	go stale/zero; refetch the header once, then fall back to summing the Time Log
	rows directly, before giving up and returning 0.
	"""
	total_minutes = flt(header_minutes)
	if total_minutes or not mop_name:
		return total_minutes

	total_minutes = flt(
		frappe.db.get_value("Manufacturing Operation", mop_name, "total_minutes")
	)
	if total_minutes:
		return total_minutes

	time_log_sum = frappe.db.sql(
		"""SELECT IFNULL(SUM(time_in_mins), 0)
		FROM `tabManufacturing Operation Time Log`
		WHERE parent = %s""",
		(mop_name,),
	)
	return flt(time_log_sum[0][0]) if time_log_sum else 0


def _finished_goods_ownership(row_data):
	"""Who owns the finished piece, derived from the metal actually consumed.

	WHY THE FINISHED ROW CANNOT JUST BE "Regular Stock"
	----------------------------------------------------
	It was, hardcoded, and that silently broke the whole customer-gold flow. A piece made
	entirely from one customer's metal was minted as company stock, so
	``customer_gold_fulfilment._batch_owner`` -- which reads ``Batch.custom_customer`` and
	``custom_inventory_type``, not the batch NAME -- returned ``None`` for it. ``record_fulfilment``
	then skipped the row, ``settle_customer_gold_liability`` received an empty list, and delivering
	the finished jewellery released no liability at all.

	The batch is *named* after the customer (``batch_rename.create_child_batches`` takes the name
	from the row or header), which is exactly why the bug survived: the id looked right while the
	ownership fields said company stock. The SOP's Examples C and D -- settle the booked customer
	value on delivery -- could never close for anything that had been manufactured.

	WHY A SINGLE OWNER ONLY
	-----------------------
	Returning a customer for a job that consumed TWO customers' metal would put a number in the
	liability account that nobody computed. Apportioning a finished piece across owners is a
	business rule (which customer's grams does the delivered piece discharge, and in what ratio)
	that has not been specified, and ``Batch Component`` is where that answer belongs once it is.
	Until then a mixed job stays company-owned and says so out loud, which is recoverable; a
	guessed split posted to a liability account is not.

	Returns ``(inventory_type, customer)`` ready to splat onto the finished row.
	"""
	owners = {
		entry.get("customer")
		for entry in row_data or []
		if entry.get("inventory_type") == "Customer Goods" and entry.get("customer")
	}

	if len(owners) == 1:
		return "Customer Goods", owners.pop()

	if len(owners) > 1:
		frappe.log_error(
			title="Customer Gold: mixed-owner manufacture left as company stock",
			message=(
				f"A manufacture consumed metal owned by {len(owners)} different customers "
				f"({', '.join(sorted(owners))}). The finished row is booked as Regular Stock "
				f"because apportioning one finished piece across owners is not defined, so "
				f"delivering it will release no customer gold liability. Split the job per "
				f"customer, or specify the apportionment rule."
			),
		)

	return "Regular Stock", None


def create_manufacturing_entry(doc, row_data, mo_data=None):
	if mo_data is None:
		mo_data = []

	op_name = getattr(doc, "manufacturing_operation", None) or doc.name

	target_wh = frappe.db.get_value(
		"Warehouse",
		{
			"disabled": 0,
			"department": doc.department,
			"warehouse_type": "Manufacturing",
		},
	)
	# to_wh = frappe.db.get_value(
	# 	"Manufacturing Setting", {"company": doc.company}, "default_fg_warehouse"
	# )
	to_wh = frappe.db.get_value(
		"Manufacturing Setting",
		{"manufacturer": doc.manufacturer},
		"default_fg_warehouse",
	)
	if not to_wh:
		frappe.throw(_("<b>Manufacturing Setting</b> Default FG Warehouse Missing...!"))
	pmo = frappe.db.get_value(
		"Manufacturing Work Order", doc.manufacturing_work_order, "manufacturing_order"
	)
	pmo_det = frappe.db.get_value(
		"Parent Manufacturing Order",
		pmo,
		[
			"name",
			"sales_order",
			"sales_order_item",
			"manufacturing_plan",
			"item_code",
			"qty",
			"new_item",
			"serial_no",
			"repair_type",
			"product_type",
			"type",
		],
		as_dict=1,
	)
	if not pmo_det.qty:
		frappe.throw(f"{pmo_det.name} : Have {pmo_det.qty} Cannot Create Stock Entry")

	# A missing Item reads as falsy, so it still fails here as it did under get_doc.
	if not frappe.get_cached_value("Item", pmo_det.item_code, "has_serial_no"):
		frappe.throw(
			f"The Item {pmo_det.name} does not have Serial No plese check item master"
		)

	finish_other_tagging_operations(doc, pmo)

	finish_item = pmo_det.get("item_code")

	doc.serial_no = pmo_det.get("serial_no")
	doc.new_item = pmo_det.get("new_item")
	if pmo_det.get(
		"repair_type"
	) != "Refresh & Replace Defective Material" and pmo_det.get("new_item"):
		finish_item = pmo_det.get("new_item")

	se = frappe.get_doc(
		{
			"doctype": "Stock Entry",
			"purpose": "Manufacture",
			"manufacturing_order": pmo,
			"stock_entry_type": "Manufacture",
			"department": doc.department,
			"to_department": doc.department,
			"manufacturing_work_order": doc.manufacturing_work_order,
			"manufacturing_operation": op_name,
			"custom_serial_number_creator": doc.name,
			# "inventory_type": "Regular Stock",
			"auto_created": 1,
			"company": doc.company,
		}
	)
	diamond_grade_data = frappe._dict()
	for entry in row_data:
		if diamond_grade := frappe.db.get_value(
			"Item Variant Attribute",
			{"parent": entry["item_code"], "attribute": "Diamond Grade"},
			"attribute_value",
		):
			diamond_grade_data.setdefault(diamond_grade, 0)
			diamond_grade_data[diamond_grade] += entry["qty"]

		s_wh = entry.get("s_warehouse")

		if not s_wh:
			sre_filters = {"item_code": entry["item_code"], "docstatus": 1}
			sre_cols = frappe.db.get_table_columns("Stock Reservation Entry")

			priority_links = [
				("manufacturing_operation", op_name),
				("manufacturing_work_order", doc.manufacturing_work_order),
				("production_manufacturing_order", pmo),
			]

			for link_field, link_val in priority_links:
				if not s_wh and link_val and link_field in sre_cols:
					s_wh = frappe.db.get_value(
						"Stock Reservation Entry",
						{**sre_filters, link_field: link_val},
						"warehouse",
					)

		# Fallback to Sales Order reservation if not found by operation
		if not s_wh and pmo_det.get("sales_order"):
			s_wh = frappe.db.get_value(
				"Stock Reservation Entry",
				{
					**sre_filters,
					"voucher_type": "Sales Order",
					"voucher_no": pmo_det.get("sales_order"),
				},
				"warehouse",
			)

		# Final fallback: Try to resolve from MOP Log if still None
		if not s_wh:
			s_wh = frappe.db.get_value(
				"MOP Log",
				{
					"manufacturing_operation": op_name,
					"item_code": entry["item_code"],
					"batch_no": entry.get("batch_no"),
					"is_cancelled": 0,
					"is_synced": 0,
				},
				"to_warehouse",
				order_by="flow_index desc",
			)

		# If still no warehouse found, get from warehouse that has actual available stock
		if not s_wh and entry.get("batch_no"):
			s_wh = get_warehouse_from_previous_stock_entry(
				entry["item_code"],
				entry.get("batch_no"),
				pmo,
				doc.manufacturing_work_order,
			)

		# Last resort: Use provided warehouse or department default
		# But validate it actually has stock for this batch
		if not s_wh:
			fallback_wh = entry.get("s_warehouse") or target_wh
			if entry.get("batch_no") and fallback_wh:
				# Check if batch actually has stock in this warehouse
				batch_qty_result = frappe.db.sql(
					"""
					SELECT SUM(actual_qty) FROM `tabStock Ledger Entry`
					WHERE item_code = %s AND batch_no = %s AND warehouse = %s AND is_cancelled = 0
					""",
					(entry["item_code"], entry.get("batch_no"), fallback_wh),
					as_dict=True,
				)
				batch_qty = (
					batch_qty_result[0].get("SUM(actual_qty)", 0)
					if batch_qty_result
					else 0
				)

				# If no stock in fallback warehouse, try to find one that has stock
				if not batch_qty or flt(batch_qty) <= 0:
					s_wh = get_warehouse_from_previous_stock_entry(
						entry["item_code"],
						entry.get("batch_no"),
						pmo,
						doc.manufacturing_work_order,
					)
			if not s_wh:
				s_wh = fallback_wh

		se.append(
			"items",
			{
				"item_code": entry["item_code"],
				"qty": entry["qty"],
				"uom": entry["uom"],
				"batch_no": entry.get("batch_no"),
				"inventory_type": entry.get("inventory_type"),
				"customer": entry.get("customer"),
				"custom_sub_setting_type": entry.get("sub_setting_type"),
				"manufacturing_operation": op_name,
				"department": doc.department,
				"pcs": entry.get("pcs"),
				"use_serial_batch_fields": 1,
				"to_department": doc.department,
				"s_warehouse": s_wh,
				"t_warehouse": None,
			},
		)
	sr_no = ""
	# Repair completion: derive the new FG serial from the ORIGINAL piece being
	# repaired (doc.serial_no) as <base>/A, /B, /C ... instead of minting a fresh
	# coded-series serial. Non-repair jobs keep the normal naming series.
	if pmo_det.get("type") == "Repair" and doc.serial_no:
		sr_no = _next_repair_serial(doc.serial_no)
	else:
		compose_series = genrate_serial_no(doc, diamond_grade_data)
		while True:
			sr_no = make_autoname(compose_series)
			if not frappe.db.exists("Serial No", sr_no):
				break

	new_bom_serial_no = sr_no
	# serial_no_pass_entry(doc,sr_no,to_wh,pmo_det)

	fg_to_wh = to_wh
	fg_mop_logs = frappe.db.get_all(
		"MOP Log",
		{
			"manufacturing_operation": op_name,
			"item_code": finish_item,
			"is_cancelled": 0,
		},
		["to_warehouse"],
		order_by="flow_index desc",
		limit=1,
	)
	if fg_mop_logs:
		fg_to_wh = fg_mop_logs[0].to_warehouse

	fg_inventory_type, fg_customer = _finished_goods_ownership(row_data)

	se.append(
		"items",
		{
			"item_code": finish_item,
			"qty": 1,
			"t_warehouse": fg_to_wh,
			"s_warehouse": None,
			"department": doc.department,
			"to_department": doc.department,
			# Derived from the consumed rows, never hardcoded -- see
			# _finished_goods_ownership for what the hardcoded "Regular Stock" broke.
			"inventory_type": fg_inventory_type,
			"customer": fg_customer,
			"manufacturing_operation": op_name,
			"use_serial_batch_fields": 1,
			"serial_no": sr_no,
			"is_finished_item": 1,
			# F22: ``gross_weight`` is the Stock Entry Detail field. The old key,
			# ``custom_gross_wt``, is a Serial No field that Stock Entry Detail does not have,
			# so every finished row on kg-gk (1,302 of 1,302) recorded 0 g.
			"gross_weight": doc.total_weight,
		},
	)

	if not hasattr(frappe.local, "snc_pmo_cache"):
		frappe.local.snc_pmo_cache = {}

	if pmo not in frappe.local.snc_pmo_cache:
		po_data = frappe.db.get_all(
			"Purchase Order Item",
			{"custom_pmo": pmo, "docstatus": 1},
			["name", "parent"],
		)
		pi_data = frappe.db.get_all(
			"Purchase Invoice Item",
			{"custom_pmo": pmo, "docstatus": 1},
			["base_rate", "parent"],
		)
		missing_pi_parents = []
		for row in po_data:
			if not frappe.db.get_value(
				"Purchase Invoice Item", {"po_detail": row.name}
			):
				missing_pi_parents.append(row.parent)

		pi_expense = sum([row.base_rate for row in pi_data])
		pi_description = list(set([row.parent for row in pi_data]))

		frappe.local.snc_pmo_cache[pmo] = {
			"missing_pi_parents": missing_pi_parents,
			"pi_expense": pi_expense,
			"pi_description": pi_description,
		}

	pmo_cache = frappe.local.snc_pmo_cache[pmo]

	for parent in pmo_cache["missing_pi_parents"]:
		msg = _("Purchase Invoice is NOT created for {0}").format(parent)
		if doc.doctype == "Serial Number Creator":
			frappe.msgprint(msg)
		else:
			frappe.throw(msg)

	pi_expense = pmo_cache["pi_expense"]
	pi_description = pmo_cache["pi_description"]

	expense_account = frappe.db.get_value(
		"Company", doc.company, "default_operating_cost_account"
	)

	if not expense_account:
		frappe.throw(_("Default Operating Cost account is not mentioned in Company."))

	# for row in mo_data:
	# 	se.append(
	# 		"additional_costs",
	# 		{
	# 			"expense_account": row.expense_account,
	# 			"amount": row.amount,
	# 			"description": row.description,
	# 			"exchange_rate": row.exchange_rate,
	# 			"custom_manufacturing_operation": row.manufacturing_operation,
	# 			"custom_workstation": row.workstation,
	# 			"custom_time_in_minutes": row.total_minutes,
	# 		},
	# 	)
	# if pi_expense > 0:
	# 	se.append(
	# 		"additional_costs",
	# 		{
	# 			"expense_account": expense_account,
	# 			"amount": pi_expense,
	# 			"description": ", ".join(pi_description),
	# 		},
	# 	)
	total_operating_cost = 0
	operation_descriptions = []

	mop_employees = list(
		set([row.get("employee") for row in mo_data if row.get("employee")])
	)
	workstations = {}
	if mop_employees:
		ws_list = frappe.get_all(
			"Workstation",
			filters={"employee": ["in", mop_employees]},
			fields=["name", "hour_rate", "employee"],
		)
		for ws in ws_list:
			workstations[ws.employee] = ws

	for row in mo_data:
		employee = row.get("employee")
		total_minutes = _resolve_operation_minutes(
			row.get("manufacturing_operation"), row.get("total_minutes") or 0
		)

		ws = workstations.get(employee)
		hour_rate = ws.hour_rate if ws else 0

		if not ws and employee:
			frappe.msgprint(f"No workstation found for employee: {employee}")

		operating_cost = (hour_rate / 60) * (total_minutes or 0)
		total_operating_cost += operating_cost
		desc = row.get("description") or row.get("manufacturing_operation")
		if desc:
			operation_descriptions.append(desc)

	if total_operating_cost > 0:
		se.append(
			"additional_costs",
			{
				"expense_account": expense_account,
				"amount": total_operating_cost,
				"description": (", ".join(operation_descriptions))[:250],
			},
		)
	# End of updated operation cost logic

	if pi_expense > 0:
		se.append(
			"additional_costs",
			{
				"expense_account": expense_account,
				"amount": pi_expense,
				"description": (", ".join(pi_description))[:250],
			},
		)

	se.save()
	if frappe.flags.allow_negative_stock:
		se.flags.allow_negative_stock = 1

	se.submit()
	update_produced_qty(pmo_det)
	frappe.msgprint(_("Finished Good created successfully"))
	frappe.db.set_value(
		"Serial No", sr_no, "custom_product_type", pmo_det.get("product_type")
	)
	frappe.db.set_value("Serial No", sr_no, "custom_gross_wt", doc.total_weight)
	frappe.db.set_value(
		"Serial No", sr_no, "custom_repair_type", pmo_det.get("repair_type")
	)
	# Order Type / Sales Type / Flow Type of the source Sales Order / Quotation, all three
	# already available on the Serial Number Creator via its own fetch_from chain
	# (parent_manufacturing_order.<field>, itself fetched from the Sales Order). They are read
	# off `doc` rather than `pmo_det` because pmo_det is a fixed field list that does not carry
	# them, and Manufacturing Operation has no such fields of its own.
	if doc.get("order_type"):
		frappe.db.set_value("Serial No", sr_no, "custom_order_type", doc.order_type)
	if doc.get("sales_type"):
		frappe.db.set_value("Serial No", sr_no, "custom_sales_type", doc.sales_type)
	if doc.get("flow_type"):
		frappe.db.set_value("Serial No", sr_no, "custom_flow_type", doc.flow_type)
	if doc.for_fg:
		for row in doc.fg_details:
			for entry in row_data:
				if row.id == entry["id"] and row.row_material == entry["item_code"]:
					row.serial_no = get_serial_no(new_bom_serial_no)

	# Return both the Stock Entry name (used as the rate-source identifier in
	# create_finished_goods_bom) and the finished-good serial number.
	return se.name, new_bom_serial_no


def _next_repair_serial(original):
	"""Return the next repair-revision serial for a repaired piece.

	Always suffixes the ORIGINAL base serial (the part before the first "/"), so a
	piece returning as "SN0001/A" still bases off "SN0001" and yields "SN0001/B".
	Mirrors the A->Z child-suffix algorithm in
	customer_subcontracting/batch_rename.py::create_child_batches.
	"""
	base = original.split("/")[0]
	rows = frappe.db.sql(
		"SELECT name FROM `tabSerial No` WHERE name LIKE %s",
		(base + "/%",),
		as_dict=True,
	)
	letters = [
		n.name.split("/")[-1]
		for n in rows
		if n.name.split("/")[-1] in string.ascii_uppercase
	]

	if not letters:
		nxt = "A"
	else:
		idx = string.ascii_uppercase.index(max(letters))
		if idx + 1 >= len(string.ascii_uppercase):
			frappe.throw(
				_("Serial {0} already uses all 26 repair suffixes (A-Z).").format(base)
			)
		nxt = string.ascii_uppercase[idx + 1]

	sr_no = f"{base}/{nxt}"
	while frappe.db.exists("Serial No", sr_no):
		if nxt == "Z":
			frappe.throw(
				_(
					"Cannot create a unique repair serial for {0}: all 26 suffixes "
					"(A-Z) are already used."
				).format(base)
			)
		nxt = chr(ord(nxt) + 1)
		sr_no = f"{base}/{nxt}"

	return sr_no


def genrate_serial_no(doc, diamond_grade_data):
	errors = []
	mwo_no = doc.manufacturing_work_order
	if mwo_no:
		# series_start = frappe.db.get_value("Manufacturing Setting", doc.company, ["series_start"])
		series_start = frappe.db.get_value(
			"Manufacturing Setting",
			{"manufacturer": doc.manufacturer},
			["series_start"],
		)
		metal_type, manufacturer, posting_date = frappe.db.get_value(
			"Manufacturing Work Order",
			mwo_no,
			["metal_type", "manufacturer", "posting_date"],
		)
		m_abbr = frappe.db.get_value("Attribute Value", metal_type, "abbreviation")
		mnf_abbr = frappe.db.get_value(
			"Manufacturer", manufacturer, ["custom_abbreviation"]
		)
		if diamond_grade_data:
			diamond_grade = max(diamond_grade_data, key=diamond_grade_data.get)
			dg_abbr = frappe.db.get_value(
				"Attribute Value", diamond_grade, ["abbreviation"]
			)
		else:
			dg_abbr = "0"
		# diamond_grade = max(diamond_grade_data, key=diamond_grade_data.get)
		# dg_abbr = frappe.db.get_value("Attribute Value", diamond_grade, ["abbreviation"])
		date = f"{posting_date.year % 100:02d}"
		date_to_letter = {
			0: "J",
			1: "A",
			2: "B",
			3: "C",
			4: "D",
			5: "E",
			6: "F",
			7: "G",
			8: "H",
			9: "I",
		}
		final_date = date[0] + date_to_letter[int(date[1])]
		if not series_start:
			errors.append(
				f"Please set value <b>Series Start</b> on Manufacturing Setting for <strong>{doc.company}</strong>"
			)
		if not mnf_abbr:
			errors.append(
				f"Please set value <b>Abbreviation</b> on Manufacturer doctype for <strong>{doc.company}</strong>"
			)
		if not dg_abbr:
			errors.append(
				f"Please set value <b>Abbreviation</b> on Attribute Value doctype respective Diamond Grade:<b>{diamond_grade}</b>"
			)
		if not m_abbr:
			errors.append(
				f"Please set value <b>Abbreviation</b> on Attribute Value doctype respective Metal Type:<b>{diamond_grade}</b>"
			)
	if errors:
		frappe.throw("<br>".join(errors))

	compose_series = str(
		series_start + mnf_abbr + m_abbr + dg_abbr + final_date + ".####"
	)
	return compose_series


def serial_no_pass_entry(doc, sr_no, to_wh, pmo_det):
	serial_nos_details = []
	serial_nos_details.append(
		(
			sr_no,
			sr_no,
			now(),
			now(),
			frappe.session.user,
			frappe.session.user,
			to_wh,
			doc.company,
			pmo_det.item_code,
			# self.item_name,
			# self.description,
			"Active",
			# self.batch_no,
		)
	)

	if serial_nos_details:
		fields = [
			"name",
			"serial_no",
			"creation",
			"modified",
			"owner",
			"modified_by",
			"warehouse",
			"company",
			"item_code",
			# "item_name",
			# "description",
			"status",
			# "batch_no",
		]

		frappe.db.bulk_insert(
			"Serial No", fields=fields, values=set(serial_nos_details)
		)


def update_produced_qty(pmo_det, cancel=False):
	qty = pmo_det.qty * (-1 if cancel else 1)
	if docname := frappe.db.exists(
		"Manufacturing Plan Table",
		{"docname": pmo_det.sales_order_item, "parent": pmo_det.manufacturing_plan},
	):
		update_existing(
			"Manufacturing Plan Table",
			docname,
			{"produced_qty": f"produced_qty + {qty}"},
		)
		update_existing(
			"Manufacturing Plan",
			pmo_det.manufacturing_plan,
			{"total_produced_qty": f"total_produced_qty + {qty}"},
		)


def get_stock_entries_against_mfg_operation(doc):
	if isinstance(doc, str):
		doc = frappe.get_doc("Manufacturing Operation", doc)
	wh = frappe.db.get_value(
		"Warehouse",
		{
			"disabled": 0,
			"department": doc.department,
			"warehouse_type": "Manufacturing",
		},
		"name",
	)
	if doc.employee:
		wh = frappe.db.get_value(
			"Warehouse",
			{
				"disabled": 0,
				"company": doc.company,
				"employee": doc.employee,
				"warehouse_type": "Manufacturing",
			},
			"name",
		)
	if doc.for_subcontracting and doc.subcontractor:
		wh = frappe.db.get_value(
			"Warehouse",
			{"disabled": 0, "company": doc.company, "subcontractor": doc.subcontractor},
			"name",
		)
	sed = frappe.db.get_all(
		"Stock Entry Detail",
		filters={
			"t_warehouse": wh,
			"manufacturing_operation": doc.name,
			"docstatus": 1,
		},
		fields=["item_code", "qty", "uom"],
	)
	items = {}
	for row in sed:
		existing = items.get(row.item_code)
		if existing:
			qty = existing.get("qty", 0) + row.qty
		else:
			qty = row.qty
		items[row.item_code] = {"qty": qty, "uom": row.uom}
	return items


def get_loss_details(docname):
	data = frappe.get_all(
		"Operation Loss Details",
		{"parent": docname},
		["item_code", "stock_qty as qty", "stock_uom as uom"],
	)
	items = {}
	total_loss = 0
	for row in data:
		existing = items.get(row.item_code)
		if existing:
			qty = existing.get("qty", 0) + row.qty
		else:
			qty = row.qty
		total_loss += row.qty * 0.2 if row.uom == "Carat" else row.qty
		items[row.item_code] = {"qty": qty, "uom": row.uom}
	items["total_loss"] = total_loss
	return items


def get_previous_operation(manufacturing_operation):
	mfg_operation = frappe.db.get_value(
		"Manufacturing Operation",
		manufacturing_operation,
		["previous_operation", "manufacturing_work_order"],
		as_dict=1,
	)
	if not mfg_operation.previous_operation:
		return None
	return frappe.db.get_value(
		"Manufacturing Operation",
		{
			"operation": mfg_operation.previous_operation,
			"manufacturing_work_order": mfg_operation.manufacturing_work_order,
		},
	)


def get_material_wt(doc):
	gross_wt = 0
	net_wt = 0
	finding_wt = 0
	diamond_wt = 0
	gemstone_wt = 0
	other_wt = 0
	diamond_pcs = 0
	gemstone_pcs = 0

	mop_logs = get_current_mop_balance_rows(
		doc.name,
		include_fields=[
			"item_code",
			"qty_after_transaction_batch_based as qty",
			"pcs_after_transaction_batch_based as pcs",
			"batch_no",
		],
	)
	for row in mop_logs:
		if not row.item_code:
			continue
		# Same rule as recalculate_manufacturing_operation_weights: a negative batch
		# balance is corruption, not stock. Kept in lockstep so this parallel reader
		# and the MOP Log recompute can never disagree about the same ledger -- which
		# is exactly what the comment below already claims. This path is dead today
		# (sync_weights_from_mop_log is commented out in validate) but is one line from
		# live, and it swallows exceptions, so an un-clamped re-enable would silently
		# reintroduce the understatement with no test failure.
		qty, pcs = clamp_negative_balance(row.qty, row.pcs)
		qty = flt(qty, 3)
		variant_of = row.item_code[0]
		if variant_of == "M":
			net_wt += qty
		elif variant_of == "F":
			finding_wt += qty
		elif variant_of == "D":
			diamond_wt += qty
			diamond_pcs += int(pcs)
		elif variant_of == "G":
			gemstone_wt += qty
			gemstone_pcs += int(pcs)
		elif variant_of == "O":
			other_wt += qty

	# Same derived-view rule as recalculate_manufacturing_operation_weights, so this
	# function and the MOP Log recompute can never disagree about the same ledger.
	# This one used to convert per row and NOT round at all -- a third convention.
	diamond_wt_in_gram = carat_to_gram(diamond_wt)
	gemstone_wt_in_gram = carat_to_gram(gemstone_wt)

	gross_wt = net_wt + finding_wt + diamond_wt_in_gram + gemstone_wt_in_gram + other_wt
	if doc.get("is_finding"):
		# A finding's loss is added back into gross, unless the receive already came in
		# heavier than what was issued, in which case it is netted off instead.
		if frappe.db.get_value(
			"Manufacturing Operation", doc.name, "is_received_gross_greater_than"
		):
			gross_wt -= abs(doc.get("loss_wt") or 0)
		else:
			gross_wt += abs(doc.get("loss_wt") or 0)
	result = {
		"gross_wt": gross_wt,
		"net_wt": net_wt,
		"finding_wt": finding_wt,
		"diamond_wt_in_gram": diamond_wt_in_gram,
		"gemstone_wt_in_gram": gemstone_wt_in_gram,
		"other_wt": other_wt,
		"diamond_pcs": diamond_pcs,
		"gemstone_pcs": gemstone_pcs,
		"diamond_wt": diamond_wt,
		"gemstone_wt": gemstone_wt,
	}

	# res = frappe.db.sql(
	# 	f"""select ifnull(sum(if(sed.uom='Carat',sed.qty*0.2, sed.qty)),0) as gross_wt, ifnull(sum(if(i.variant_of = 'M',sed.qty,0)),0) as net_wt, if(i.variant_of = 'D', pcs, 0) as diamond_pcs, if(i.variant_of = 'G',pcs, 0) as gemstone_pcs,
	# 	ifnull(sum(if(i.variant_of = 'D',sed.qty,0)),0) as diamond_wt, ifnull(sum(if(i.variant_of = 'D',if(sed.uom='Carat',sed.qty*0.2, sed.qty),0)),0) as diamond_wt_in_gram,
	# 	ifnull(sum(if(i.variant_of = 'G',sed.qty,0)),0) as gemstone_wt, ifnull(sum(if(i.variant_of = 'G',if(sed.uom='Carat',sed.qty*0.2, sed.qty),0)),0) as gemstone_wt_in_gram,
	# 	ifnull(sum(if(i.variant_of = 'O',sed.qty,0)),0) as other_wt
	# 	from `tabStock Entry Detail` sed left join `tabStock Entry` se on sed.parent = se.name left join `tabItem` i on i.name = sed.item_code
	# 		where sed.t_warehouse = "{t_warehouse}" and sed.manufacturing_operation = "{doc.name}" and se.docstatus = 1""",
	# 	as_dict=1,
	# )

	# get_previous = []
	# for row in res:
	# 	for key in row:
	# 		if key not in ["diamond_pcs", "gemstone_pcs"] and row.get(key) and row.get(key) != 0:
	# 			get_previous.append(key)

	# if not get_previous:
	# 	res = frappe.db.sql(
	# 		f"""select ifnull(sum(if(sed.uom='Carat',sed.qty*0.2, sed.qty)),0) as gross_wt, ifnull(sum(if(i.variant_of = 'M',sed.qty,0)),0) as net_wt, if(i.variant_of = 'D', pcs, 0) as diamond_pcs, if(i.variant_of = 'G',pcs, 0) as gemstone_pcs,
	# 		ifnull(sum(if(i.variant_of = 'D',sed.qty,0)),0) as diamond_wt, ifnull(sum(if(i.variant_of = 'D',if(sed.uom='Carat',sed.qty*0.2, sed.qty),0)),0) as diamond_wt_in_gram,
	# 		ifnull(sum(if(i.variant_of = 'G',sed.qty,0)),0) as gemstone_wt, ifnull(sum(if(i.variant_of = 'G',if(sed.uom='Carat',sed.qty*0.2, sed.qty),0)),0) as gemstone_wt_in_gram,
	# 		ifnull(sum(if(i.variant_of = 'O',sed.qty,0)),0) as other_wt
	# 		from `tabStock Entry Detail` sed left join `tabStock Entry` se on sed.parent = se.name left join `tabItem` i on i.name = sed.item_code
	# 			where sed.t_warehouse = "{t_warehouse}" and sed.manufacturing_operation = "{doc.previous_mop}" and se.docstatus = 1 limit 1""",
	# 		as_dict=1,
	# 	)

	# if doc.status in ["Not Started", "WIP", "QC Pending", "QC Completed"]:
	# 	los = frappe.db.sql(
	# 		f"""select ifnull(sum(if(sed.uom='Carat',sed.qty*0.2, sed.qty)),0) as gross_wt, ifnull(sum(if(i.variant_of = 'M',sed.qty,0)),0) as net_wt, if(i.variant_of = 'D', pcs, 0) as diamond_pcs, if(i.variant_of = 'G',pcs, 0) as gemstone_pcs,
	# 		ifnull(sum(if(i.variant_of = 'D',sed.qty,0)),0) as diamond_wt, ifnull(sum(if(i.variant_of = 'D',if(sed.uom='Carat',sed.qty*0.2, sed.qty),0)),0) as diamond_wt_in_gram,
	# 		ifnull(sum(if(i.variant_of = 'G',sed.qty,0)),0) as gemstone_wt, ifnull(sum(if(i.variant_of = 'G',if(sed.uom='Carat',sed.qty*0.2, sed.qty),0)),0) as gemstone_wt_in_gram,
	# 		ifnull(sum(if(i.variant_of = 'O',sed.qty,0)),0) as other_wt
	# 		from `tabStock Entry Detail` sed left join `tabStock Entry` se on sed.parent = se.name left join `tabItem` i on i.name = sed.item_code
	# 			where sed.s_warehouse = "{t_warehouse}" and sed.manufacturing_operation = "{doc.name}" and se.docstatus = 1""",
	# 		as_dict=1,
	# 	)
	# 	result = {}
	# 	for key in res[0].keys():
	# 		if key not in ["diamond_pcs", "gemstone_pcs"]:
	# 			result[key] = res[0][key] - los[0][key]
	# 		else:
	# 			result[key] = int(res[0][key]) - int(los[0][key])
	# else:
	# 	result = {}
	# 	for key in res[0].keys():
	# 		result[key] = res[0][key]

	if result:
		return result
	return {}


def _snc_se_detail_maps(se_name):
	"""Per-item rate and inventory-type maps from a Manufacture Stock Entry.

	Reads the consumed Stock Entry Detail rows of ``se_name`` grouped by item_code:

	- ``rate_map``: qty-weighted Batch Rate — the maintained ``custom_metal_rate``
	  (fetched onto the SE detail from the batch), falling back to ``basic_rate``
	  when unset. Covers metal/findings (Batch Rate) and diamond/gemstone (basic_rate).
	- ``inv_map``: inventory type. The aggregated SNC ``fg_details`` rows do NOT carry
	  inventory_type, so the FG BOM's ``is_customer_item`` was always 0. Re-derive it
	  here from the SE — the same batch-master-corrected value the user sees as
	  "Customer Goods" on the Manufacture entry. The query groups by item_code, so an
	  item split across Regular + Customer-Goods batches is collapsed: it is marked
	  "Customer Goods" if ANY consumed batch is Customer Goods.
	"""
	se_rates = frappe.db.sql(
		"""
		SELECT item_code,
			SUM(COALESCE(NULLIF(custom_metal_rate, 0), basic_rate) * qty)
				/ NULLIF(SUM(qty), 0) AS rate,
			MAX(inventory_type = 'Customer Goods') AS is_customer_goods
		FROM `tabStock Entry Detail`
		WHERE parent = %s
			AND IFNULL(s_warehouse, '') != ''
			AND is_finished_item = 0
		GROUP BY item_code
		""",
		(se_name,),
		as_dict=True,
	)
	# Consumed rows only (F27). A produced row -- the finished piece, or scrap booked back as
	# the same metal item -- would otherwise be averaged into that item's consumed rate and
	# could mark it Customer Goods on the strength of an output.
	rate_map = {r.item_code: r.rate for r in se_rates}
	inv_map = {
		r.item_code: ("Customer Goods" if r.is_customer_goods else "Regular Stock")
		for r in se_rates
	}
	return rate_map, inv_map


def _stone_se_rate(consumed_rate, item_valuation_rate):
	"""se_rate for a diamond/gemstone BOM row.

	Diamonds/gemstones consume with ``basic_rate`` 0 in most Manufacture SEs
	(``custom_metal_rate`` is metal-only), so the qty-weighted consumed rate is 0.
	Fall back to the Item master's maintained ``valuation_rate`` so se_rate isn't
	left blank. Returns 0.0 only when neither source has a value.
	"""
	return flt(consumed_rate) or flt(item_valuation_rate)


def _keep_as_built_bom_off_default(bom):
	"""An as-built FG BOM describes one piece; it must never become the item's default (F21).

	``BOM.is_default`` is ``no_copy`` with a default of 1, so ``copy_doc`` handed every as-built
	BOM ``is_default = 1``, and ERPNext's ``manage_default_bom`` then made it the item's default
	and unchecked the design BOM. KLHGX62F1119's own BOM became ``EA02652-001``'s default, so any
	flow resolving the item's default BOM got one piece's composition. With 0 here ERPNext still
	defaults it when the item has no other submitted default, and not otherwise.
	"""
	bom.is_default = 0


def _consumed_bom_items(data, fg_item):
	"""Standard BOM Item rows for an as-built BOM: each consumed material once, summed.

	Never the finished item itself, and never a sub-assembly link: ``do_not_explode`` makes
	ERPNext blank ``bom_no`` instead of filling it from ``Item.default_bom`` (bom.py
	set_bom_material_details / get_bom_material_detail), so neither validate_bom_no nor the
	recursion check can see a BOM these rows never referred to.
	"""
	rows = {}
	for d in data or []:
		item_code = d.get("item_code")
		qty = flt(d.get("qty"))
		if not item_code or item_code == fg_item or qty <= 0:
			continue
		row = rows.setdefault(
			item_code,
			{
				"item_code": item_code,
				"qty": 0.0,
				"uom": d.get("uom"),
				"rate": 0,
				"do_not_explode": 1,
			},
		)
		row["qty"] += qty
	return list(rows.values())


def _detail_tables_rebuild_items(bom):
	"""Whether doc_events/bom.py _set_bom_items_by_child_tables will re-add standard items."""
	return any(
		flt(row.get("quantity"))
		for table in (
			"metal_detail",
			"diamond_detail",
			"gemstone_detail",
			"finding_detail",
		)
		for row in bom.get(table) or []
	) or bool(bom.get("other_detail"))


def create_finished_goods_bom(self, se_name, mo_data, total_time=0):
	# frappe.throw("create_finished_goods_bom")
	# If called from Serial Number Creator, use its prepared table as source of truth
	if getattr(self, "doctype", None) == "Serial Number Creator" and self.get(
		"fg_details"
	):
		# se_rate_map: per-item Batch Rate, qty-weighted across the consumed batches.
		# se_inv_map: per-item inventory type re-derived from the Manufacture SE (see
		# _snc_se_detail_maps) — the fg_details rows don't carry it.
		se_rate_map, se_inv_map = _snc_se_detail_maps(se_name)

		data = [
			{
				"item_code": d.row_material,
				"qty": d.qty,
				"pcs": d.pcs,
				"uom": d.uom,
				"rate": getattr(d, "rate", None) or se_rate_map.get(d.row_material, 0),
				"custom_sub_setting_type": getattr(d, "sub_setting_type", None),
				"inventory_type": se_inv_map.get(d.row_material),
			}
			for d in self.fg_details
		]
	else:
		data = get_stock_entry_data(self)

	ref_customer = frappe.db.get_value(
		"Parent Manufacturing Order", self.parent_manufacturing_order, "ref_customer"
	)
	diamond_price_list_ref_customer = frappe.db.get_value(
		"Customer", ref_customer, "diamond_price_list"
	)
	gemstone_price_list_ref_customer = frappe.db.get_value(
		"Customer", ref_customer, "custom_gemstone_price_list_type"
	)
	diamond_price_list = frappe.get_all(
		"Diamond Price List",
		filters={
			"customer": ref_customer,
			"price_list_type": diamond_price_list_ref_customer,
		},
		fields=["name", "price_list_type"],
	)
	# frappe.throw(f"{diamond_price_list}")
	gemstone_price_list = frappe.get_all(
		"Gemstone Price List",
		filters={
			"customer": ref_customer,
			"price_list_type": gemstone_price_list_ref_customer,
		},
		fields=["name", "price_list_type"],
	)
	# frappe.throw(f"{gemstone_price_list}")

	# resolve_target_item_code(self) mirrors this branching -- new_item wins, else
	# design_id_bom's own item. Kept as its own lookup here (rather than a variable
	# threaded through) because this block also needs the BOM-existence check/throw,
	# which is specific to the "new_item" case and not part of "what item is this".
	bom_doc = None
	if self.get("new_item"):
		if frappe.db.exists("BOM", {"is_default": 1, "item": self.new_item}):
			bom_doc = frappe.get_doc("BOM", {"is_default": 1, "item": self.new_item})
		else:
			frappe.throw(_("Create default BOM for New Item"))
	if not bom_doc:
		bom_doc = frappe.get_doc("BOM", self.design_id_bom)

	pmo_data = frappe.db.get_value(
		"Parent Manufacturing Order",
		self.parent_manufacturing_order,
		["diamond_quality", "qty", "sales_order", "quotation", "customer"],
		as_dict=1,
	)
	# Missing PMO is a real data error, not a transient one: surface it clearly instead of
	# crashing later with "NoneType has no attribute get" / "/ NoneType" deep in the BOM math.
	if not pmo_data:
		frappe.throw(
			_("Parent Manufacturing Order {0} not found").format(
				self.parent_manufacturing_order
			)
		)

	gold_rate_with_gst = 0
	if pmo_data.get("quotation"):
		gold_rate_with_gst = frappe.db.get_value(
			"Quotation", pmo_data.get("quotation"), "gold_rate_with_gst"
		)
	elif pmo_data.get("sales_order"):
		gold_rate_with_gst = frappe.db.get_value(
			"Sales Order", pmo_data.get("sales_order"), "gold_rate_with_gst"
		)

	new_bom = frappe.copy_doc(bom_doc)
	new_bom.gold_rate_with_gst = flt(gold_rate_with_gst)
	new_bom.is_active = 1
	_keep_as_built_bom_off_default(new_bom)
	clear_kggk_source(new_bom)
	new_bom.custom_creation_doctype = self.doctype
	new_bom.custom_creation_docname = self.name
	new_bom.company = self.company
	new_bom.bom_type = "Finish Goods"
	new_bom.tag_no = get_serial_no(se_name)
	new_bom.custom_serial_number_creator = self.name
	new_bom.total_operation_time = total_time
	new_bom.actual_operation_time = 0

	# The FG BOM inherits the design BOM's customer via copy_doc, but GEPL design BOMs
	# frequently leave it blank while the real order customer lives on the PMO. Without a
	# customer, the GEPL making-charge lookup below (and the on-save recompute in
	# set_bom_rate, which keys on BOM.customer) find no Making Charge Price and making_amount
	# comes out 0. Backfill from the PMO when missing so making charges resolve. GEPL only:
	# KGJPL sources making via ref_customer in the other branch and its customers aren't
	# guaranteed to carry a gemstone price-list type (which BOM validation would then demand).
	if (
		self.company == "Gurukrupa Export Private Limited"
		and not new_bom.customer
		and pmo_data.get("customer")
	):
		new_bom.customer = pmo_data.get("customer")

	# Clear existing child tables to rebuild from Stock Entry data
	new_bom.metal_detail = []
	new_bom.finding_detail = []
	new_bom.diamond_detail = []
	new_bom.gemstone_detail = []
	new_bom.other_detail = []
	new_bom.operations = []
	# The design BOM's standard items are not this piece's materials: a design BOM made by
	# the order form carries the finished item itself as its only row. Copied here, ERPNext
	# fills that row's bom_no from Item.default_bom and then refuses the draft default ("BOM
	# ... must be submitted", SNC 48ara8a7ti) or, with a submitted default, raises BOM
	# recursion. The as-built BOM lists what was actually consumed.
	new_bom.items = []
	for row in _consumed_bom_items(data, new_bom.item):
		new_bom.append("items", row)
	if not new_bom.items:
		frappe.throw(
			_(
				"{0} {1} consumed no materials to build the finished goods BOM from"
			).format(_(self.doctype), self.name)
		)

	# Reset header totals to avoid stale data from copied template
	for field in [
		"total_metal_weight",
		"total_metal_amount",
		"custom_metal_amount",
		"custom_fg_metal_amount",
		"total_diamond_weight",
		"total_diamond_pcs",
		"total_diamond_amount",
		"diamond_bom_amount",
		"diamond_fg_purchase",
		"total_gemstone_weight",
		"total_gemstone_pcs",
		"total_gemstone_amount",
		"gemstone_bom_amount",
		"gemstone_fg_purchase",
		"finding_weight",
		"finding_weight_",
		"total_finding_weight",
		"total_finding_pcs",
		"total_finding_amount",
		"finding_bom_amount",
		"finding_fg_amount",
		"gold_bom_amount",
		"other_bom_amount",
		"net_weight",
		"gross_weight",
		"making_charge",
		"total_bom_amount",
		# Charges of the copied BOM's sale (repairs copy the sold piece's BOM); a sale
		# re-derives them from the buyer's Customer Certification Price.
		"certification_amount",
		"hallmarking_amount",
	]:
		if hasattr(new_bom, field):
			setattr(new_bom, field, 0)
	if mo_data:
		new_bom.with_operations = 1
		new_bom.transfer_material_against = None

		mop_names = [row.manufacturing_operation for row in mo_data]
		mops = {
			m.name: m
			for m in frappe.get_all(
				"Manufacturing Operation",
				filters={"name": ["in", mop_names]},
				fields=["name", "employee", "total_minutes", "operation"],
			)
		}

		employees = list(set(m.employee for m in mops.values() if m.employee))
		workstations = {}
		if employees:
			ws_data = frappe.get_all(
				"Workstation",
				filters={"employee": ["in", employees]},
				fields=["name", "hour_rate", "employee"],
			)
			for ws in ws_data:
				workstations[ws.employee] = ws

		for row in mo_data:
			mop_doc = mops.get(row.manufacturing_operation)
			if not mop_doc:
				continue

			employee = mop_doc.employee
			# Same stale/zero-header fallback create_manufacturing_entry uses for its
			# Additional Costs row -- without it, every row here fell back to the flat
			# 0.01 literal below whenever the MOP's own total_minutes hadn't been kept
			# up to date, showing the same wrong Operation Time for every row.
			total_minutes = _resolve_operation_minutes(
				row.manufacturing_operation, mop_doc.total_minutes or 0
			)

			ws = workstations.get(employee)
			if ws:
				workstation_name = ws.name
				hour_rate = ws.hour_rate
			else:
				hour_rate = 0
				workstation_name = ""
				if employee:
					frappe.msgprint(f"No workstation found for employee: {employee}")

			if not workstation_name:
				continue

			operating_cost = (hour_rate / 60) * total_minutes
			operation_data = {
				"manufacturing_operation": row.manufacturing_operation,
				"workstation": workstation_name,
				"hour_rate": hour_rate,
				"time_in_mins": total_minutes or 0.01,
				"operating_cost": operating_cost,
			}
			new_bom.append("operations", operation_data)

	if not new_bom.get("operations"):
		new_bom.with_operations = 0

	new_bom.operation_time_diff = (
		new_bom.total_operation_time - new_bom.actual_operation_time
	)
	diamond_price_list_customer = frappe.db.get_value(
		"Customer", new_bom.customer, "diamond_price_list"
	)

	gemstone_price_list_customer = frappe.db.get_value(
		"Customer", ref_customer, "custom_gemstone_price_list_type"
	)
	diamond_price_customer = frappe.get_all(
		"Diamond Price List",
		filters={
			"customer": new_bom.customer,
			"price_list_type": diamond_price_list_customer,
		},
		fields=["name", "price_list_type"],
	)

	gemstone_price_customer = frappe.get_all(
		"Gemstone Price List",
		filters={
			"customer": new_bom.customer,
			"price_list_type": gemstone_price_list_customer,
		},
		fields=["name", "price_list_type"],
	)
	gemstone_price_list_type = frappe.db.get_value(
		"Customer", new_bom.customer, "custom_gemstone_price_list_type"
	)
	ref_gemstone_price_list_type = frappe.db.get_value(
		"Customer", ref_customer, "custom_gemstone_price_list_type"
	)
	if new_bom.customer and not gemstone_price_list_type:
		frappe.throw(_("Gemstone Price list type not mentioned into customer"))

	se_qty_pcs_totals = {}
	for item in data:
		item_row = frappe.get_doc("Item", item["item_code"])
		# Robust category detection consistent with PMO and SNC
		v_of = getattr(item_row, "custom_variant_of", None) or getattr(
			item_row, "variant_of", None
		)
		if v_of:
			category = v_of[0].upper()
		else:
			# Fallback to item group
			ig = item_row.item_group or ""
			if "Metal" in ig:
				category = "M"
			elif "Diamond" in ig:
				category = "D"
			elif "Gemstone" in ig:
				category = "G"
			elif "Finding" in ig:
				category = "F"
			else:
				category = item["item_code"][0].upper()

		if category == "D":
			row = {}
			row["stock_uom"] = item.get("uom")
			# row["is_customer_item"] = item_row.is_customer_provided_item

			# frappe.throw(f"{row["is_customer_item"]}")
			row["rate"] = new_bom.gold_rate_with_gst
			row["se_rate"] = _stone_se_rate(item.get("rate"), item_row.valuation_rate)
			sieve_size_range = ""
			for attribute in item_row.attributes:
				atrribute_name = format_attrbute_name(attribute.attribute)
				row[atrribute_name] = attribute.attribute_value
				# frappe.throw(f"{attribute.attribute}")
				if attribute.attribute == "Diamond Sieve Size":
					sieve_size_range = frappe.db.get_value(
						"Attribute Value", attribute.attribute_value, "sieve_size_range"
					)
					sieve_size_mm = frappe.db.get_value(
						"Attribute Value", attribute.attribute_value, "diameter"
					)
					weight_per_pcs = frappe.db.get_value(
						"Attribute Value", attribute.attribute_value, "weight_in_cts"
					)
					if attribute.attribute_value.startswith("+"):
						row["weight_per_pcs"] = weight_per_pcs
					elif "MM" in attribute.attribute_value:
						# Every diamond row of the same Stock Entry needs the same totals: sum
						# them once per parent instead of once per row.
						se_parent = item.get("parent")
						if se_parent not in se_qty_pcs_totals:
							se_qty_pcs_totals[se_parent] = frappe.db.sql(
								"""
								SELECT SUM(qty) AS total_qty, SUM(pcs) AS total_pcs
								FROM `tabStock Entry Detail`
								WHERE parent = %s
							""",
								(se_parent),
								as_dict=True,
							)
						stock_entry_details = se_qty_pcs_totals[se_parent]
						# SQL SUM() returns NULL (-> None) when no detail rows match; flt() keeps
						# the division operands numeric so None/None can't raise TypeError.
						row["total_qty"] = (
							flt(stock_entry_details[0]["total_qty"])
							if stock_entry_details
							else 0
						)
						row["total_pcs"] = (
							flt(stock_entry_details[0]["total_pcs"])
							if stock_entry_details
							else 0
						)
						row["weight_per_pcs"] = (
							row["total_qty"] / row["total_pcs"]
							if row["total_pcs"]
							else 0
						)

					elif "MM" in attribute.attribute_value:
						stock_entry_details = frappe.db.sql(
							"""
							SELECT SUM(qty) AS total_qty, SUM(pcs) AS total_pcs
							FROM `tabStock Entry Detail`
							WHERE parent = %s
						""",
							(item.get("parent")),
							as_dict=True,
						)
						# SQL SUM() returns NULL (-> None) when no detail rows match; flt() keeps
						# the division operands numeric so None/None can't raise TypeError.
						row["total_qty"] = (
							flt(stock_entry_details[0]["total_qty"])
							if stock_entry_details
							else 0
						)
						row["total_pcs"] = (
							flt(stock_entry_details[0]["total_pcs"])
							if stock_entry_details
							else 0
						)
						row["weight_per_pcs"] = (
							row["total_qty"] / row["total_pcs"]
							if row["total_pcs"]
							else 0
						)

			row["quantity"] = flt(item["qty"]) / (flt(pmo_data.get("qty")) or 1.0)
			row["sieve_size_range"] = sieve_size_range
			row["sieve_size_mm"] = sieve_size_mm
			row["is_customer_item"] = (
				1 if item.get("inventory_type") == "Customer Goods" else 0
			)
			row["pcs"] = flt(item.get("pcs", 0)) / (flt(pmo_data.get("qty")) or 1.0)
			row["sub_setting_type"] = item.get("custom_sub_setting_type")
			row["total_diamond_rate"] = 0
			if pmo_data.get("diamond_quality"):
				row["quality"] = pmo_data.get("diamond_quality")
			if self.company == "Gurukrupa Export Private Limited":
				if diamond_price_customer and any(
					dpl["price_list_type"] == diamond_price_list_customer
					for dpl in diamond_price_customer
				):
					if diamond_price_list_customer == "Size (in mm)":
						size_in_mm_diamond_price_list_entry = frappe.db.sql(
							"""
							SELECT name, supplier_fg_purchase_rate,rate,outright_handling_charges_rate,outright_handling_charges_in_percentage,
							outwork_handling_charges_rate,outwork_handling_charges_in_percentage
							FROM `tabDiamond Price List`
							WHERE customer = %s
							AND price_list_type = %s
							AND size_in_mm = %s
							ORDER BY creation DESC
							LIMIT 1
							""",
							(
								new_bom.customer,
								diamond_price_list_customer,
								row["sieve_size_mm"],
							),
							as_dict=True,
						)

						if size_in_mm_diamond_price_list_entry:
							latest_entry = size_in_mm_diamond_price_list_entry[0]
							# row["total_diamond_rate"] = latest_entry.get("rate", 0)
							row["fg_purchase_rate"] = latest_entry.get(
								"supplier_fg_purchase_rate", 0
							)
							row["fg_purchase_amount"] = (
								row["fg_purchase_rate"] * row["quantity"]
							)
							if row["is_customer_item"]:
								row["total_diamond_rate"] = latest_entry.get(
									"outwork_handling_charges_rate", 0
								)
								row["diamond_rate_for_specified_quantity"] = (
									row["total_diamond_rate"] * row["sieve_size_mm"]
								)
								if (
									latest_entry.get("outwork_handling_charges_rate")
									== 0
								):
									percentage = latest_entry.get(
										"outwork_handling_charges_in_percentage",
										0,
									)
									amount = latest_entry.get("rate", 0) * (
										percentage / 100
									)
									row["total_diamond_rate"] = amount
									row["diamond_rate_for_specified_quantity"] = (
										row["total_diamond_rate"] * row["sieve_size_mm"]
									)
							else:
								row["total_diamond_rate"] = latest_entry.get(
									"rate", 0
								) + latest_entry.get(
									"outright_handling_charges_rate", 0
								)
								row["diamond_rate_for_specified_quantity"] = (
									row["total_diamond_rate"] * row["sieve_size_mm"]
								)
								if (
									latest_entry.get("outright_handling_charges_rate")
									== 0
								):
									percentage = latest_entry.get(
										"outright_handling_charges_in_percentage",
										0,
									)
									rate = latest_entry.get("rate", 0) * (
										percentage / 100
									)
									row["total_diamond_rate"] = rate + latest_entry.get(
										"rate", 0
									)
									row["diamond_rate_for_specified_quantity"] = (
										row["total_diamond_rate"] * row["sieve_size_mm"]
									)

					if diamond_price_list_customer == "Sieve Size Range":
						sieve_size_range_diamond_price_list_entry = frappe.db.sql(
							"""
							SELECT name, supplier_fg_purchase_rate,rate,outright_handling_charges_rate
							FROM `tabDiamond Price List`
							WHERE customer = %s
							AND price_list_type = %s
							AND sieve_size_range = %s
							ORDER BY creation DESC
							LIMIT 1
							""",
							(
								new_bom.customer,
								diamond_price_list_customer,
								row["sieve_size_range"],
							),
							as_dict=True,
						)
						if sieve_size_range_diamond_price_list_entry:
							latest_entry = sieve_size_range_diamond_price_list_entry[
								0
							]  # Get the first entry
							row["total_diamond_rate"] = latest_entry.get("rate", 0)
							row["fg_purchase_rate"] = latest_entry.get(
								"supplier_fg_purchase_rate", 0
							)
							row["fg_purchase_amount"] = (
								row["fg_purchase_rate"] * row["quantity"]
							)

					if diamond_price_list_customer == "Weight (in cts)":
						latest_diamond_price_list_entry = frappe.db.sql(
							"""
							SELECT name, from_weight, to_weight, supplier_fg_purchase_rate,rate,outright_handling_charges_rate,outright_handling_charges_in_percentage,
							outwork_handling_charges_rate,outwork_handling_charges_in_percentage
							FROM `tabDiamond Price List`
							WHERE customer = %s
							AND price_list_type = %s
							AND %s BETWEEN from_weight AND to_weight
							ORDER BY creation DESC
							LIMIT 1
							""",
							(
								new_bom.customer,
								diamond_price_list_customer,
								row["weight_per_pcs"],
							),
							as_dict=True,
						)

						if latest_diamond_price_list_entry:
							latest_entry = latest_diamond_price_list_entry[0]
							row["fg_purchase_rate"] = latest_entry.get(
								"supplier_fg_purchase_rate", 0
							)
							row["fg_purchase_amount"] = (
								row["fg_purchase_rate"] * row["quantity"]
							)
							if row["is_customer_item"]:
								row["total_diamond_rate"] = latest_entry.get(
									"outwork_handling_charges_rate", 0
								)
								row["diamond_rate_for_specified_quantity"] = (
									row["total_diamond_rate"] * row["weight_per_pcs"]
								)

								if (
									latest_entry.get("outwork_handling_charges_rate")
									== 0
								):
									percentage = latest_entry.get(
										"outwork_handling_charges_in_percentage",
										0,
									)
									amount = latest_entry.get("rate", 0) * (
										percentage / 100
									)
									row["total_diamond_rate"] = amount
									row["diamond_rate_for_specified_quantity"] = (
										row["total_diamond_rate"]
										* row["weight_per_pcs"]
									)

							else:
								row["total_diamond_rate"] = latest_entry.get(
									"rate", 0
								) + latest_entry.get(
									"outright_handling_charges_rate", 0
								)
								row["diamond_rate_for_specified_quantity"] = (
									row["total_diamond_rate"] * row["weight_per_pcs"]
								)
								if (
									latest_entry.get("outright_handling_charges_rate")
									== 0
								):
									percentage = latest_entry.get(
										"outright_handling_charges_in_percentage",
										0,
									)
									rate = latest_entry.get("rate", 0) * (
										percentage / 100
									)
									row["total_diamond_rate"] = rate + latest_entry.get(
										"rate", 0
									)
									row["diamond_rate_for_specified_quantity"] = (
										row["total_diamond_rate"]
										* row["weight_per_pcs"]
									)

				# row["diamond_rate_for_specified_quantity"] = row["total_diamond_rate"] * row["quantity"]

			else:
				row["is_customer_item"] = (
					1 if item.get("inventory_type") == "Customer Goods" else 0
				)
				if diamond_price_list and any(
					dpl["price_list_type"] == diamond_price_list_ref_customer
					for dpl in diamond_price_list
				):
					if diamond_price_list_ref_customer == "Size (in mm)":
						size_in_mm_diamond_price_list_entry = frappe.db.sql(
							"""
							SELECT name, supplier_fg_purchase_rate,rate,outwork_handling_charges_in_percentage,
							outright_handling_charges_in_percentage,outright_handling_charges_rate,outwork_handling_charges_rate
							FROM `tabDiamond Price List`
							WHERE customer = %s
							AND price_list_type = %s
							AND size_in_mm = %s
							ORDER BY creation DESC
							LIMIT 1
							""",
							(
								ref_customer,
								diamond_price_list_ref_customer,
								row["sieve_size_mm"],
							),
							as_dict=True,
						)
						if size_in_mm_diamond_price_list_entry:
							latest_entry = size_in_mm_diamond_price_list_entry[0]
							row["fg_purchase_rate"] = latest_entry.get(
								"supplier_fg_purchase_rate", 0
							)
							row["fg_purchase_amount"] = (
								row["fg_purchase_rate"] * row["quantity"]
							)
							if row["is_customer_item"]:
								row["total_diamond_rate"] = latest_entry.get(
									"outwork_handling_charges_rate", 0
								)
								row["diamond_rate_for_specified_quantity"] = (
									row["total_diamond_rate"] * row["sieve_size_mm"]
								)
								if (
									latest_entry.get("outwork_handling_charges_rate")
									== 0
								):
									percentage = latest_entry.get(
										"outwork_handling_charges_in_percentage",
										0,
									)
									amount = latest_entry.get("rate", 0) * (
										percentage / 100
									)
									row["total_diamond_rate"] = amount
									row["diamond_rate_for_specified_quantity"] = (
										row["total_diamond_rate"] * row["sieve_size_mm"]
									)
							else:
								row["total_diamond_rate"] = latest_entry.get(
									"rate", 0
								) + latest_entry.get(
									"outright_handling_charges_rate", 0
								)
								row["diamond_rate_for_specified_quantity"] = (
									row["total_diamond_rate"] * row["sieve_size_mm"]
								)
								if (
									latest_entry.get("outright_handling_charges_rate")
									== 0
								):
									percentage = latest_entry.get(
										"outright_handling_charges_in_percentage",
										0,
									)
									rate = latest_entry.get("rate", 0) * (
										percentage / 100
									)
									row["total_diamond_rate"] = rate + latest_entry.get(
										"rate", 0
									)
									row["diamond_rate_for_specified_quantity"] = (
										row["total_diamond_rate"] * row["sieve_size_mm"]
									)

					if diamond_price_list_ref_customer == "Sieve Size Range":
						sieve_size_range_diamond_price_list_entry = frappe.db.sql(
							"""
							SELECT name, supplier_fg_purchase_rate,rate
							FROM `tabDiamond Price List`
							WHERE customer = %s
							AND price_list_type = %s
							AND sieve_size_range = %s
							ORDER BY creation DESC
							LIMIT 1
							""",
							(
								ref_customer,
								diamond_price_list_ref_customer,
								row["sieve_size_range"],
							),
							as_dict=True,
						)
						if sieve_size_range_diamond_price_list_entry:
							latest_entry = sieve_size_range_diamond_price_list_entry[0]
							row["total_diamond_rate"] = latest_entry.get("rate", 0)
							row["fg_purchase_rate"] = latest_entry.get(
								"supplier_fg_purchase_rate", 0
							)
							row["fg_purchase_amount"] = (
								row["fg_purchase_rate"] * row["quantity"]
							)
							# For sieve range, amount is usually rate * quantity
							row["diamond_rate_for_specified_quantity"] = (
								row["total_diamond_rate"] * row["quantity"]
							)

					if diamond_price_list_ref_customer == "Weight (in cts)":
						latest_diamond_price_list_entry = frappe.db.sql(
							"""
							SELECT name, from_weight, to_weight, supplier_fg_purchase_rate,rate
							FROM `tabDiamond Price List`
							WHERE customer = %s
							AND price_list_type = %s
							AND %s BETWEEN from_weight AND to_weight
							ORDER BY creation DESC
							LIMIT 1
							""",
							(
								ref_customer,
								diamond_price_list_ref_customer,
								row["weight_per_pcs"],
							),
							as_dict=True,
						)

						if latest_diamond_price_list_entry:
							latest_entry = latest_diamond_price_list_entry[0]
							row["fg_purchase_rate"] = latest_entry.get(
								"supplier_fg_purchase_rate", 0
							)
							row["fg_purchase_amount"] = (
								row["fg_purchase_rate"] * row["quantity"]
							)
							if row["is_customer_item"]:
								row["total_diamond_rate"] = latest_entry.get(
									"outwork_handling_charges_rate", 0
								)
								row["diamond_rate_for_specified_quantity"] = (
									row["total_diamond_rate"] * row["weight_per_pcs"]
								)
								if (
									latest_entry.get("outwork_handling_charges_rate")
									== 0
								):
									percentage = latest_entry.get(
										"outwork_handling_charges_in_percentage",
										0,
									)
									amount = latest_entry.get("rate", 0) * (
										percentage / 100
									)
									row["total_diamond_rate"] = amount
									row["diamond_rate_for_specified_quantity"] = (
										row["total_diamond_rate"]
										* row["weight_per_pcs"]
									)
							else:
								row["total_diamond_rate"] = latest_entry.get(
									"rate", 0
								) + latest_entry.get(
									"outright_handling_charges_rate", 0
								)
								row["diamond_rate_for_specified_quantity"] = (
									row["total_diamond_rate"] * row["weight_per_pcs"]
								)
								if (
									latest_entry.get("outright_handling_charges_rate")
									== 0
								):
									percentage = latest_entry.get(
										"outright_handling_charges_in_percentage",
										0,
									)
									row["total_diamond_rate"] = latest_entry.get(
										"rate", 0
									) * (percentage / 100)
									row["diamond_rate_for_specified_quantity"] = (
										row["total_diamond_rate"]
										* row["weight_per_pcs"]
									)

			row["amount"] = row.get("diamond_rate_for_specified_quantity", 0)
			new_bom.append("diamond_detail", row)

		elif category == "M":
			row = {}
			rate_per_gm = 0
			fg_purchase_rate = 0
			fg_purchase_amount = 0
			wastage_rate = 0

			row["stock_uom"] = item.get("uom")
			row["quantity"] = flt(item["qty"]) / (flt(pmo_data.get("qty")) or 1.0)
			row["is_customer_item"] = (
				1 if item.get("inventory_type") == "Customer Goods" else 0
			)

			if self.company == "Gurukrupa Export Private Limited":
				making_charge_price_list = frappe.get_all(
					"Making Charge Price",
					filters={
						"customer": new_bom.customer,
						"setting_type": new_bom.setting_type,
					},
					fields=["name"],
				)

				making_charge_price_list_with_gold_rate = frappe.get_all(
					"Making Charge Price",
					filters={
						"customer": new_bom.customer,
						"setting_type": new_bom.setting_type,
						"from_gold_rate": ["<=", new_bom.gold_rate_with_gst],
						"to_gold_rate": [">=", new_bom.gold_rate_with_gst],
					},
					fields=["name"],
				)

				if making_charge_price_list:
					making_charge_price_subcategories = frappe.get_all(
						"Making Charge Price Item Subcategory",
						filters={"parent": making_charge_price_list[0]["name"]},
						fields=[
							"subcategory",
							"rate_per_gm",
							"supplier_fg_purchase_rate",
							"wastage",
							"subcontracting_rate",
							"subcontracting_wastage",
						],
					)

					matching_subcategory = next(
						(
							row
							for row in making_charge_price_subcategories
							if row.get("subcategory") == new_bom.item_subcategory
						),
						None,
					)

					if matching_subcategory:
						rate_per_gm = matching_subcategory.get("rate_per_gm", 0)
						fg_purchase_rate = matching_subcategory.get(
							"supplier_fg_purchase_rate", 0
						)
						fg_purchase_amount = fg_purchase_rate * row["quantity"]

						if row["is_customer_item"]:
							row["rate"] = matching_subcategory.get(
								"subcontracting_rate", 0
							)
							wastage_rate = (
								matching_subcategory.get("subcontracting_wastage", 0)
								/ 100
							)
							fg_purchase_rate = 0
							fg_purchase_amount = 0
							rate_per_gm = 0
						else:
							row["rate"] = new_bom.gold_rate_with_gst
							wastage_rate = matching_subcategory.get("wastage", 0) / 100

				# Ensure 'rate' is set to avoid KeyError
				if "rate" not in row:
					row["rate"] = 0

				row["wastage_rate"] = wastage_rate
				row["amount"] = row["rate"] * row["quantity"]
				row["wastage_amount"] = row["wastage_rate"] * row["amount"]
				row["se_rate"] = item.get("rate")

				for attribute in item_row.attributes:
					attribute_name = format_attrbute_name(attribute.attribute)
					row[attribute_name] = attribute.attribute_value

				row["fg_purchase_rate"] = fg_purchase_rate
				row["fg_purchase_amount"] = fg_purchase_amount
				row["pcs"] = item.get("pcs")
				row["making_rate"] = rate_per_gm
				row["making_amount"] = row["making_rate"] * row["quantity"]

				new_bom.append("metal_detail", row)

				# Custom Metal Amount
				if not hasattr(new_bom, "custom_metal_amount"):
					new_bom.custom_metal_amount = 0
				if new_bom.get("metal_detail"):
					total_making_amount = sum(
						flt(r.get("making_amount", 0))
						for r in new_bom.get("metal_detail", [])
					)
					new_bom.custom_metal_amount = total_making_amount

				# Custom FG Metal Amount
				if not hasattr(new_bom, "custom_fg_metal_amount"):
					new_bom.custom_fg_metal_amount = 0
				if new_bom.get("metal_detail"):
					total_fg_purchase_amount = sum(
						flt(r.get("fg_purchase_amount", 0))
						for r in new_bom.get("metal_detail", [])
					)
					new_bom.custom_fg_metal_amount = total_fg_purchase_amount

			else:
				making_charge_price_list = frappe.get_all(
					"Making Charge Price",
					filters={
						"customer": ref_customer,
						"setting_type": new_bom.setting_type,
					},
					fields=["name"],
				)

				making_charge_price_list_with_gold_rate = frappe.get_all(
					"Making Charge Price",
					filters={
						"customer": ref_customer,
						"setting_type": new_bom.setting_type,
						"from_gold_rate": ["<=", new_bom.gold_rate_with_gst],
						"to_gold_rate": [">=", new_bom.gold_rate_with_gst],
					},
					fields=["name"],
				)

				if making_charge_price_list:
					making_charge_price_subcategories = frappe.get_all(
						"Making Charge Price Item Subcategory",
						filters={"parent": making_charge_price_list[0]["name"]},
						fields=[
							"subcategory",
							"rate_per_gm",
							"supplier_fg_purchase_rate",
							"wastage",
							"subcontracting_rate",
							"subcontracting_wastage",
						],
					)

					matching_subcategory = next(
						(
							row
							for row in making_charge_price_subcategories
							if row.get("subcategory") == new_bom.item_subcategory
						),
						None,
					)

					if matching_subcategory:
						rate_per_gm = matching_subcategory.get("rate_per_gm", 0)
						fg_purchase_rate = matching_subcategory.get(
							"supplier_fg_purchase_rate", 0
						)
						fg_purchase_amount = fg_purchase_rate * row["quantity"]

						if row["is_customer_item"]:
							row["rate"] = matching_subcategory.get(
								"subcontracting_rate", 0
							)
							wastage_rate = (
								matching_subcategory.get("subcontracting_wastage", 0)
								/ 100
							)
							fg_purchase_rate = 0
							fg_purchase_amount = 0
							rate_per_gm = 0
						else:
							row["rate"] = new_bom.gold_rate_with_gst
							wastage_rate = matching_subcategory.get("wastage", 0) / 100

				# Ensure 'rate' is set to avoid KeyError
				if "rate" not in row:
					row["rate"] = 0

				row["wastage_rate"] = wastage_rate
				row["se_rate"] = item.get("rate")
				row["amount"] = row["rate"] * row["quantity"]
				row["wastage_amount"] = row["wastage_rate"] * row["amount"]

				for attribute in item_row.attributes:
					attribute_name = format_attrbute_name(attribute.attribute)
					row[attribute_name] = attribute.attribute_value

				row["fg_purchase_rate"] = fg_purchase_rate
				row["fg_purchase_amount"] = fg_purchase_amount
				row["pcs"] = item.get("pcs")
				row["making_rate"] = rate_per_gm
				row["making_amount"] = row["making_rate"] * row["quantity"]

				new_bom.append("metal_detail", row)

				# Custom Metal Amount
				if not hasattr(new_bom, "custom_metal_amount"):
					new_bom.custom_metal_amount = 0
				if new_bom.get("metal_detail"):
					total_making_amount = sum(
						flt(r.get("making_amount", 0))
						for r in new_bom.get("metal_detail", [])
					)
					new_bom.custom_metal_amount = total_making_amount

				# Custom FG Metal Amount
				if not hasattr(new_bom, "custom_fg_metal_amount"):
					new_bom.custom_fg_metal_amount = 0
				if new_bom.get("metal_detail"):
					total_fg_purchase_amount = sum(
						flt(r.get("fg_purchase_amount", 0))
						for r in new_bom.get("metal_detail", [])
					)
					new_bom.custom_fg_metal_amount = total_fg_purchase_amount

		elif category == "F":
			row = {}
			row["stock_uom"] = item.get("uom")
			rate_per_gm = 0
			fg_purchase_rate = 0
			fg_purchase_amount = 0
			wastage_rate = 0
			row["se_rate"] = item.get("rate")
			row["quantity"] = flt(item["qty"]) / (flt(pmo_data.get("qty")) or 1.0)
			finding_type_value = None
			row["is_customer_item"] = (
				1 if item.get("inventory_type") == "Customer Goods" else 0
			)

			for attribute in item_row.attributes:
				atrribute_name = format_attrbute_name(attribute.attribute)
				if atrribute_name == "finding_sub_category":
					atrribute_name = "finding_type"
					finding_type_value = attribute.attribute_value
				row[atrribute_name] = attribute.attribute_value

			row["finding_type"] = finding_type_value

			if self.company == "Gurukrupa Export Private Limited":
				making_charge_price_list = frappe.get_all(
					"Making Charge Price",
					filters={
						"customer": new_bom.customer,
						"setting_type": new_bom.setting_type,
					},
					fields=["name"],
				)

				making_charge_price_list_with_gold_rate = frappe.get_all(
					"Making Charge Price",
					filters={
						"customer": new_bom.customer,
						"setting_type": new_bom.setting_type,
						"from_gold_rate": ["<=", new_bom.gold_rate_with_gst],
						"to_gold_rate": [">=", new_bom.gold_rate_with_gst],
					},
					fields=["name"],
				)

				matching_subcategory = None

				if making_charge_price_list:
					if finding_type_value:
						matching_subcategory = frappe.db.get_value(
							"Making Charge Price Finding Subcategory",
							{
								"parent": making_charge_price_list[0]["name"],
								"subcategory": finding_type_value,
							},
							[
								"rate_per_gm",
								"wastage",
								"supplier_fg_purchase_rate",
								"subcontracting_rate",
								"subcontracting_wastage",
							],
							order_by="creation DESC",
							as_dict=True,
						)

					if not matching_subcategory:
						making_charge_price_subcategories = frappe.get_all(
							"Making Charge Price Item Subcategory",
							filters={"parent": making_charge_price_list[0]["name"]},
							fields=[
								"subcategory",
								"rate_per_gm",
								"supplier_fg_purchase_rate",
								"wastage",
								"subcontracting_rate",
								"subcontracting_wastage",
							],
						)

						if making_charge_price_subcategories:
							matching_subcategory = next(
								(
									row
									for row in making_charge_price_subcategories
									if row.get("subcategory")
									== new_bom.item_subcategory
								),
								None,
							)

						if matching_subcategory:
							rate_per_gm = matching_subcategory.get("rate_per_gm", 0)
							fg_purchase_rate = matching_subcategory.get(
								"supplier_fg_purchase_rate", 0
							)
							fg_purchase_amount = fg_purchase_rate * row["quantity"]

							if row["is_customer_item"]:
								row["rate"] = matching_subcategory.get(
									"subcontracting_rate", 0
								)
								wastage_rate = (
									matching_subcategory.get(
										"subcontracting_wastage", 0
									)
									/ 100
								)
								fg_purchase_rate = 0
								fg_purchase_amount = 0
								rate_per_gm = 0
							else:
								row["rate"] = new_bom.gold_rate_with_gst
								wastage_rate = (
									matching_subcategory.get("wastage", 0) / 100
								)

				row["wastage_rate"] = wastage_rate
				row["making_rate"] = rate_per_gm
				row["rate"] = row.get("rate", 0)  # Ensure rate is always set
				row["amount"] = row["rate"] * row["quantity"]

				if making_charge_price_list_with_gold_rate:
					row["making_amount"] = row["making_rate"] * row["quantity"]
					row.setdefault("wastage_rate", 0)

				row["qty"] = flt(item.get("pcs", 0)) / (flt(pmo_data.get("qty")) or 1.0)
				row["fg_purchase_rate"] = fg_purchase_rate
				row["fg_purchase_amount"] = fg_purchase_amount
				row["wastage_amount"] = row.get("wastage_rate", 0) * row["amount"]

			else:
				making_charge_price_list = frappe.get_all(
					"Making Charge Price",
					filters={
						"customer": ref_customer,
						"setting_type": new_bom.setting_type,
					},
					fields=["name"],
				)

				row["is_customer_item"] = (
					1 if item.get("inventory_type") == "Customer Goods" else 0
				)

				making_charge_price_list_with_gold_rate = frappe.get_all(
					"Making Charge Price",
					filters={
						"customer": ref_customer,
						"setting_type": new_bom.setting_type,
						"from_gold_rate": ["<=", new_bom.gold_rate_with_gst],
						"to_gold_rate": [">=", new_bom.gold_rate_with_gst],
					},
					fields=["name"],
				)

				matching_subcategory = None

				if making_charge_price_list:
					if finding_type_value:
						matching_subcategory = frappe.db.get_value(
							"Making Charge Price Finding Subcategory",
							{
								"parent": making_charge_price_list[0]["name"],
								"subcategory": finding_type_value,
							},
							[
								"rate_per_gm",
								"wastage",
								"supplier_fg_purchase_rate",
								"subcontracting_rate",
								"subcontracting_wastage",
							],
							order_by="creation DESC",
							as_dict=True,
						)

					if not matching_subcategory:
						making_charge_price_subcategories = frappe.get_all(
							"Making Charge Price Item Subcategory",
							filters={"parent": making_charge_price_list[0]["name"]},
							fields=[
								"subcategory",
								"rate_per_gm",
								"supplier_fg_purchase_rate",
								"wastage",
								"subcontracting_rate",
								"subcontracting_wastage",
							],
						)

						if making_charge_price_subcategories:
							matching_subcategory = next(
								(
									row
									for row in making_charge_price_subcategories
									if row.get("subcategory")
									== new_bom.item_subcategory
								),
								None,
							)

					if matching_subcategory:
						rate_per_gm = matching_subcategory.get("rate_per_gm", 0)
						fg_purchase_rate = matching_subcategory.get(
							"supplier_fg_purchase_rate", 0
						)
						fg_purchase_amount = fg_purchase_rate * row["quantity"]

						if row["is_customer_item"]:
							row["rate"] = matching_subcategory.get(
								"subcontracting_rate", 0
							)
							wastage_rate = (
								matching_subcategory.get("subcontracting_wastage", 0)
								/ 100
							)
							fg_purchase_rate = 0
							fg_purchase_amount = 0
							rate_per_gm = 0
						else:
							row["rate"] = new_bom.gold_rate_with_gst
							wastage_rate = matching_subcategory.get("wastage", 0) / 100

				row["wastage_rate"] = wastage_rate
				row["making_rate"] = rate_per_gm
				row["rate"] = row.get("rate", 0)  # Ensure rate is always set

				if making_charge_price_list_with_gold_rate:
					row["making_amount"] = row["making_rate"] * row["quantity"]
					row.setdefault("wastage_rate", 0)

				row["qty"] = flt(item.get("pcs", 0)) / (flt(pmo_data.get("qty")) or 1.0)
				row["fg_purchase_rate"] = fg_purchase_rate
				row["fg_purchase_amount"] = fg_purchase_amount
				row["amount"] = row["rate"] * row["quantity"]
				row["wastage_amount"] = row.get("wastage_rate", 0) * row["amount"]

			# Append row
			new_bom.append("finding_detail", row)

		elif category == "G":
			row = {}
			row["stock_uom"] = item.get("uom")
			# Fetching basic details
			row["se_rate"] = _stone_se_rate(item.get("rate"), item_row.valuation_rate)
			row["rate"] = new_bom.gold_rate_with_gst
			row["quantity"] = flt(item.get("qty", 0)) / flt(pmo_data.get("qty", 1))
			row["pcs"] = flt(item.get("pcs", 0)) / (flt(pmo_data.get("qty")) or 1.0)
			row["sub_setting_type"] = item.get("custom_sub_setting_type")
			if self.company == "KG GK Jewellers Private Limited":
				row["price_list_type"] = ref_gemstone_price_list_type
			else:
				row["price_list_type"] = gemstone_price_list_type

			# Fetching attributes
			attributes = frappe.db.sql(
				"""
				SELECT attribute, attribute_value
				FROM `tabItem Variant Attribute`
				WHERE parent = %s
				AND attribute IN (
					'Gemstone Type', 'Stone Shape', 'Cut or Cab',
					'Gemstone Grade', 'Gemstone Size', 'Gemstone Quality', 'Gemstone PR'
				)
				""",
				(item_row.name,),
				as_dict=True,
			)

			# Mapping attributes to row
			attribute_map = {
				"Gemstone Type": "gemstone_type",
				"Stone Shape": "stone_shape",
				"Cut or Cab": "cut_or_cab",
				"Gemstone Grade": "gemstone_grade",
				"Gemstone Size": "gemstone_size",
				"Gemstone Quality": "gemstone_quality",
				"Gemstone PR": "gemstone_pr",
			}

			for attr in attributes:
				if attr.get("attribute") in attribute_map:
					row[attribute_map[attr["attribute"]]] = attr["attribute_value"]
			if self.company == "Gurukrupa Export Private Limited":
				# Validate gemstone price list
				if gemstone_price_list and any(
					dpl["price_list_type"] == gemstone_price_customer
					for dpl in gemstone_price_list
				):
					if gemstone_price_customer == "Multiplier":
						combined_query = frappe.db.sql(
							"""
							SELECT gpl.name, gpl.cut_or_cab, gpl.gemstone_grade,
								gm.item_category, gm.precious, gm.semi_precious, gm.synthetic,
								sfm.precious AS supplier_precious, sfm.semi_precious AS supplier_semi_precious, sfm.synthetic AS supplier_synthetic
							FROM `tabGemstone Price List` gpl
							INNER JOIN `tabGemstone Multiplier` gm
								ON gm.parent = gpl.name AND gm.item_category = %s AND gm.parentfield = 'gemstone_multiplier'
							LEFT JOIN `tabGemstone Multiplier` sfm
								ON sfm.parent = gpl.name AND sfm.item_category = %s AND sfm.parentfield = 'supplier_fg_multiplier'
							WHERE gpl.customer = %s
							AND gpl.price_list_type = %s
							AND gpl.cut_or_cab = %s
							AND gpl.gemstone_grade = %s
							ORDER BY gpl.creation DESC
							LIMIT 1
							""",
							(
								new_bom.item_category,
								new_bom.item_category,
								new_bom.customer,
								gemstone_price_customer,
								row.get("cut_or_cab"),
								row.get("gemstone_grade"),
							),
							as_dict=True,
						)

						if combined_query:
							entry = combined_query[0]
							gemstone_quality = row.get("gemstone_quality")
							gemstone_pr = flt(row.get("gemstone_pr", 0))

							multiplier_selected_value = (
								entry.get("precious")
								if gemstone_quality == "Precious"
								else entry.get("semi_precious")
								if gemstone_quality == "Semi Precious"
								else entry.get("synthetic")
								if gemstone_quality == "Synthetic"
								else None
							)

							supplier_selected_value = (
								entry.get("supplier_precious")
								if gemstone_quality == "Precious"
								else entry.get("supplier_semi_precious")
								if gemstone_quality == "Semi Precious"
								else entry.get("supplier_synthetic")
								if gemstone_quality == "Synthetic"
								else None
							)

							if multiplier_selected_value is not None:
								row["total_gemstone_rate"] = multiplier_selected_value
								row["gemstone_rate_for_specified_quantity"] = (
									row["total_gemstone_rate"] * gemstone_pr
								)

							if supplier_selected_value is not None:
								row["fg_purchase_rate"] = supplier_selected_value
								row["fg_purchase_amount"] = (
									row["fg_purchase_rate"] * gemstone_pr
								)

					if gemstone_price_customer == "Weight (in cts)":
						import re

						gemstone_size_str = row.get("gemstone_size", "")
						numbers = re.findall(r"[-+]?\d*\.\d+|\d+", gemstone_size_str)

						if len(numbers) == 2:
							min_size, _max_size = (
								float(min(numbers)),
								float(max(numbers)),
							)
						elif len(numbers) == 1:
							min_size = float(numbers[0])
						else:
							frappe.throw(
								f"Invalid gemstone size format: {gemstone_size_str}"
							)

						# SQL Query for weight-based price list
						weight_in_cts_gemstone_price_list_entry = frappe.db.sql(
							"""
							SELECT name, cut_or_cab, gemstone_type, stone_shape, gemstone_grade,
								supplier_fg_purchase_rate, from_weight, to_weight, rate, per_pc_or_per_carat
							FROM `tabGemstone Price List`
							WHERE customer = %s
							AND price_list_type = %s
							AND cut_or_cab = %s
							AND gemstone_grade = %s
							AND %s BETWEEN from_weight AND to_weight
							ORDER BY creation DESC
							LIMIT 1
							""",
							(
								new_bom.customer,
								gemstone_price_customer,
								row.get("cut_or_cab"),
								row.get("gemstone_grade"),
								min_size,
							),
							as_dict=True,
						)

						if weight_in_cts_gemstone_price_list_entry:
							entry = weight_in_cts_gemstone_price_list_entry[0]

							# Add safe access with .get()
							row["fg_purchase_rate"] = flt(
								entry.get("supplier_fg_purchase_rate", 0)
							)
							row["total_gemstone_rate"] = flt(entry.get("rate", 0))

							# Ensure safe multiplication
							row["fg_purchase_amount"] = (
								row.get("fg_purchase_rate", 0) * row.get("quantity", 0)
								if entry.get("per_pc_or_per_carat") == "Per Carat"
								else row.get("fg_purchase_rate", 0) * row.get("pcs", 0)
							)

					if gemstone_price_customer == "Fixed":
						fixed_gemstone_price_list_entry = frappe.db.sql(
							"""
							SELECT name, stone_shape, gemstone_type, cut_or_cab, gemstone_grade,
								supplier_fg_purchase_rate, rate, per_pc_or_per_carat
							FROM `tabGemstone Price List`
							WHERE customer = %s
							AND price_list_type = %s
							AND stone_shape = %s
							AND gemstone_type = %s
							AND cut_or_cab = %s
							AND gemstone_grade = %s
							ORDER BY creation DESC
							LIMIT 1
							""",
							(
								new_bom.customer,
								gemstone_price_customer,
								row.get("stone_shape"),
								row.get("gemstone_type"),
								row.get("cut_or_cab"),
								row.get("gemstone_grade"),
							),
							as_dict=True,
						)

						if fixed_gemstone_price_list_entry:
							entry = fixed_gemstone_price_list_entry[0]

							row["fg_purchase_rate"] = flt(
								entry.get("supplier_fg_purchase_rate", 0)
							)
							row["total_gemstone_rate"] = flt(entry.get("rate", 0))

							row["fg_purchase_amount"] = row.get(
								"fg_purchase_rate", 0
							) * row.get("quantity", 0)
				# Add attributes to row
				for attribute in item_row.attributes:
					attribute_name = attribute.attribute.lower().replace(" ", "_")
					row[attribute_name] = attribute.attribute_value

				# Check for Customer Goods
				if item.get("inventory_type") == "Customer Goods":
					row["is_customer_item"] = 1

				row["pcs"] = item.get("pcs", 0)
			else:
				if gemstone_price_list and any(
					dpl["price_list_type"] == gemstone_price_list_ref_customer
					for dpl in gemstone_price_list
				):
					if gemstone_price_list_ref_customer == "Multiplier":
						combined_query = frappe.db.sql(
							"""
							SELECT gpl.name, gpl.cut_or_cab, gpl.gemstone_grade,
								gm.item_category, gm.precious, gm.semi_precious, gm.synthetic,
								sfm.precious AS supplier_precious, sfm.semi_precious AS supplier_semi_precious, sfm.synthetic AS supplier_synthetic
							FROM `tabGemstone Price List` gpl
							INNER JOIN `tabGemstone Multiplier` gm
								ON gm.parent = gpl.name AND gm.item_category = %s AND gm.parentfield = 'gemstone_multiplier'
							LEFT JOIN `tabGemstone Multiplier` sfm
								ON sfm.parent = gpl.name AND sfm.item_category = %s AND sfm.parentfield = 'supplier_fg_multiplier'
							WHERE gpl.customer = %s
							AND gpl.price_list_type = %s
							AND gpl.cut_or_cab = %s
							AND gpl.gemstone_grade = %s
							ORDER BY gpl.creation DESC
							LIMIT 1
							""",
							(
								new_bom.item_category,
								new_bom.item_category,
								ref_customer,
								gemstone_price_list_ref_customer,
								row.get("cut_or_cab"),
								row.get("gemstone_grade"),
							),
							as_dict=True,
						)

						if combined_query:
							entry = combined_query[0]
							gemstone_quality = row.get("gemstone_quality")
							gemstone_pr = flt(row.get("gemstone_pr", 0))

							multiplier_selected_value = (
								entry.get("precious")
								if gemstone_quality == "Precious"
								else entry.get("semi_precious")
								if gemstone_quality == "Semi Precious"
								else entry.get("synthetic")
								if gemstone_quality == "Synthetic"
								else None
							)

							supplier_selected_value = (
								entry.get("supplier_precious")
								if gemstone_quality == "Precious"
								else entry.get("supplier_semi_precious")
								if gemstone_quality == "Semi Precious"
								else entry.get("supplier_synthetic")
								if gemstone_quality == "Synthetic"
								else None
							)

							if multiplier_selected_value is not None:
								row["total_gemstone_rate"] = multiplier_selected_value
								row["gemstone_rate_for_specified_quantity"] = (
									row["total_gemstone_rate"] * gemstone_pr
								)

							if supplier_selected_value is not None:
								row["fg_purchase_rate"] = supplier_selected_value
								row["fg_purchase_amount"] = (
									row["fg_purchase_rate"] * gemstone_pr
								)

							# Handle Fixed price list
					if gemstone_price_list_ref_customer == "Fixed":
						fixed_gemstone_price_list_entry = frappe.db.sql(
							"""
							SELECT name, stone_shape, gemstone_type, cut_or_cab, gemstone_grade,
								supplier_fg_purchase_rate, rate, per_pc_or_per_carat
							FROM `tabGemstone Price List`
							WHERE customer = %s
							AND price_list_type = %s
							AND stone_shape = %s
							AND gemstone_type = %s
							AND cut_or_cab = %s
							AND gemstone_grade = %s
							ORDER BY creation DESC
							LIMIT 1
							""",
							(
								ref_customer,
								gemstone_price_list_ref_customer,
								row.get("stone_shape"),
								row.get("gemstone_type"),
								row.get("cut_or_cab"),
								row.get("gemstone_grade"),
							),
							as_dict=True,
						)

						if fixed_gemstone_price_list_entry:
							entry = fixed_gemstone_price_list_entry[0]

							row["fg_purchase_rate"] = flt(
								entry.get("supplier_fg_purchase_rate", 0)
							)
							row["total_gemstone_rate"] = flt(entry.get("rate", 0))

							row["fg_purchase_amount"] = row.get(
								"fg_purchase_rate", 0
							) * row.get("quantity", 0)

					if gemstone_price_list_ref_customer == "Weight (in cts)":
						import re

						gemstone_size_str = row.get("gemstone_size", "")
						numbers = re.findall(r"[-+]?\d*\.\d+|\d+", gemstone_size_str)

						if len(numbers) == 2:
							min_size, _max_size = (
								float(min(numbers)),
								float(max(numbers)),
							)
						elif len(numbers) == 1:
							min_size = float(numbers[0])
						else:
							frappe.throw(
								f"Invalid gemstone size format: {gemstone_size_str}"
							)

						# SQL Query for weight-based price list
						weight_in_cts_gemstone_price_list_entry = frappe.db.sql(
							"""
							SELECT name, cut_or_cab, gemstone_type, stone_shape, gemstone_grade,
								supplier_fg_purchase_rate, from_weight, to_weight, rate, per_pc_or_per_carat
							FROM `tabGemstone Price List`
							WHERE customer = %s
							AND price_list_type = %s
							AND cut_or_cab = %s
							AND gemstone_grade = %s
							AND %s BETWEEN from_weight AND to_weight
							ORDER BY creation DESC
							LIMIT 1
							""",
							(
								ref_customer,
								gemstone_price_list_ref_customer,
								row.get("cut_or_cab"),
								row.get("gemstone_grade"),
								min_size,
							),
							as_dict=True,
						)

						if weight_in_cts_gemstone_price_list_entry:
							entry = weight_in_cts_gemstone_price_list_entry[0]

							# Add safe access with .get()
							row["fg_purchase_rate"] = flt(
								entry.get("supplier_fg_purchase_rate", 0)
							)
							row["total_gemstone_rate"] = flt(entry.get("rate", 0))

							# Ensure safe multiplication
							row["fg_purchase_amount"] = (
								row.get("fg_purchase_rate", 0) * row.get("quantity", 0)
								if entry.get("per_pc_or_per_carat") == "Per Carat"
								else row.get("fg_purchase_rate", 0) * row.get("pcs", 0)
							)

				# Add attributes to row
				for attribute in item_row.attributes:
					attribute_name = attribute.attribute.lower().replace(" ", "_")
					row[attribute_name] = attribute.attribute_value

				# Check for Customer Goods
				if item.get("inventory_type") == "Customer Goods":
					row["is_customer_item"] = 1

				row["pcs"] = item.get("pcs", 0)

			row["gemstone_rate_for_specified_quantity"] = row.get(
				"total_gemstone_rate", 0
			) * row.get("quantity", 0)
			row["amount"] = row["gemstone_rate_for_specified_quantity"]
			# Append to BOM
			new_bom.append("gemstone_detail", row)

			# Calculate totals safely with flt() to avoid NoneType errors
			new_bom.gemstone_bom_amount = sum(
				flt(row.get("gemstone_rate_for_specified_quantity", 0))
				for row in new_bom.get("gemstone_detail", [])
			)
			new_bom.gemstone_fg_purchase = sum(
				flt(row.get("fg_purchase_rate", 0))
				for row in new_bom.get("gemstone_detail", [])
			)

		elif category == "O":
			row = {}
			row["se_rate"] = item.get("rate")
			for attribute in item_row.attributes:
				atrribute_name = format_attrbute_name(attribute.attribute)
				row[atrribute_name] = attribute.attribute_value
			row["item_code"] = item_row.name
			row["quantity"] = item["qty"] / (pmo_data.get("qty") or 1)
			row["qty"] = flt(item.get("pcs", 0)) / (flt(pmo_data.get("qty")) or 1.0)
			row["uom"] = "Gram"
			new_bom.append("other_detail", row)

	# FINAL RECALCULATION OF ALL HEADER TOTALS
	# Metals
	new_bom.total_metal_weight = sum(
		flt(r.get("quantity", 0)) for r in new_bom.get("metal_detail", [])
	)
	new_bom.total_metal_amount = sum(
		flt(r.get("amount", 0)) for r in new_bom.get("metal_detail", [])
	)
	new_bom.custom_metal_amount = sum(
		flt(r.get("making_rate", 0) * r.get("quantity", 0))
		for r in new_bom.get("metal_detail", [])
	)
	new_bom.custom_fg_metal_amount = sum(
		flt(r.get("fg_purchase_amount", 0)) for r in new_bom.get("metal_detail", [])
	)
	new_bom.total_wastage_amount = sum(
		flt(r.get("wastage_amount", 0)) for r in new_bom.get("metal_detail", [])
	)

	# Findings
	new_bom.finding_weight_ = sum(
		flt(r.get("quantity", 0)) for r in new_bom.get("finding_detail", [])
	)
	new_bom.total_finding_weight_per_gram = new_bom.finding_weight_
	new_bom.total_finding_amount = sum(
		flt(r.get("amount", 0)) for r in new_bom.get("finding_detail", [])
	)
	new_bom.custom_finding_amount = sum(
		flt(r.get("making_rate", 0) * r.get("quantity", 0))
		for r in new_bom.get("finding_detail", [])
	)
	new_bom.custom_finding_fg_amount = sum(
		flt(r.get("fg_purchase_amount", 0)) for r in new_bom.get("finding_detail", [])
	)
	new_bom.finding_pcs = sum(
		flt(r.get("qty", 0)) for r in new_bom.get("finding_detail", [])
	)
	new_bom.finding_bom_amount = new_bom.total_finding_amount

	# Diamonds
	new_bom.total_diamond_pcs = sum(
		flt(r.get("pcs", 0)) for r in new_bom.get("diamond_detail", [])
	)
	new_bom.total_diamond_weight = sum(
		flt(r.get("quantity", 0)) for r in new_bom.get("diamond_detail", [])
	)
	new_bom.total_diamond_amount = sum(
		flt(r.get("amount", 0)) for r in new_bom.get("diamond_detail", [])
	)
	new_bom.diamond_bom_amount = sum(
		flt(r.get("diamond_rate_for_specified_quantity", 0))
		for r in new_bom.get("diamond_detail", [])
	)

	# Gemstones
	new_bom.total_gemstone_pcs = sum(
		flt(r.get("pcs", 0)) for r in new_bom.get("gemstone_detail", [])
	)
	new_bom.total_gemstone_weight = sum(
		flt(r.get("quantity", 0)) for r in new_bom.get("gemstone_detail", [])
	)
	new_bom.total_gemstone_amount = sum(
		flt(r.get("amount", 0)) for r in new_bom.get("gemstone_detail", [])
	)
	new_bom.total_gemstone_rate_for_specified_quantity = sum(
		flt(r.get("gemstone_rate_for_specified_quantity", 0))
		for r in new_bom.get("gemstone_detail", [])
	)

	new_bom.gold_bom_amount = new_bom.total_metal_amount
	new_bom.other_bom_amount = sum(
		flt(r.get("amount", 0)) for r in new_bom.get("other_detail", [])
	)

	new_bom.operating_cost = sum(
		flt(r.get("operating_cost", 0)) for r in new_bom.get("operations", [])
	)

	new_bom.making_charge = new_bom.custom_metal_amount + new_bom.custom_finding_amount
	new_bom.making_fg_purchase = (
		new_bom.custom_fg_metal_amount + new_bom.custom_finding_fg_amount
	)

	new_bom.finding_weight = new_bom.finding_weight_
	new_bom.metal_weight = new_bom.total_metal_weight
	new_bom.metal_and_finding_weight = new_bom.finding_weight_ + new_bom.metal_weight
	new_bom.net_weight = new_bom.metal_and_finding_weight

	new_bom.diamond_weight = new_bom.total_diamond_weight
	new_bom.total_diamond_weight_in_gms = new_bom.diamond_weight / 5
	new_bom.gemstone_weight = new_bom.total_gemstone_weight
	new_bom.total_gemstone_weight_in_gms = new_bom.gemstone_weight / 5

	new_bom.other_weight = sum(
		flt(r.get("quantity", 0)) for r in new_bom.get("other_detail", [])
	)

	new_bom.gross_weight = (
		new_bom.metal_weight
		+ new_bom.finding_weight_
		+ new_bom.total_diamond_weight_in_gms
		+ new_bom.total_gemstone_weight_in_gms
		+ new_bom.other_weight
	)
	new_bom.total_bom_amount = (
		new_bom.diamond_bom_amount
		+ new_bom.total_metal_amount
		+ new_bom.making_charge
		+ new_bom.finding_bom_amount
		+ new_bom.gemstone_bom_amount
		+ new_bom.other_bom_amount
		+ new_bom.operating_cost
	)
	new_bom.gold_to_diamond_ratio = (
		flt(new_bom.metal_weight + new_bom.finding_weight_)
		/ flt(new_bom.total_diamond_weight_in_gms)
		if new_bom.total_diamond_weight_in_gms
		else 0
	)
	new_bom.diamond_ratio = (
		flt(new_bom.total_diamond_weight_in_gms) / flt(new_bom.total_diamond_pcs)
		if new_bom.total_diamond_pcs
		else 0
	)
	# Copy subcategory-driven values captured on the Employee IR Receive into the
	# configured BOM fields (Dynamic FG BOM Field Mapping).
	_apply_fg_bom_dynamic_fields(new_bom, self)

	new_bom.flags.ignore_links = True

	if self.company == "Gurukrupa Export Private Limited":
		new_bom.custom_gk_cost_gold_bom_amount = sum(
			flt(row.se_rate) * flt(row.quantity)
			for row in new_bom.get("metal_detail", [])
		)
		new_bom.custom_gk_cost_diamond_bom_amount = sum(
			flt(row.se_rate) * flt(row.quantity)
			for row in new_bom.get("diamond_detail", [])
		)
		new_bom.custom_gk_cost_gemstone_bom_amount = sum(
			flt(row.se_rate) * flt(row.quantity)
			for row in new_bom.get("gemstone_detail", [])
		)
		new_bom.custom_gk_cost_finding_bom_amount = sum(
			flt(row.se_rate) * flt(row.quantity)
			for row in new_bom.get("finding_detail", [])
		)
		new_bom.custom_gk_cost_other_bom_amount = sum(
			flt(row.se_rate) * flt(row.quantity)
			for row in new_bom.get("other_detail", [])
		)
	elif self.company == "KG GK Jewellers Private Limited":
		new_bom.custom_kg_cost_gold_bom_amount = sum(
			flt(row.se_rate) * flt(row.quantity)
			for row in new_bom.get("metal_detail", [])
		)
		new_bom.custom_kg_cost_diamond_bom_amount = sum(
			flt(row.se_rate) * flt(row.quantity)
			for row in new_bom.get("diamond_detail", [])
		)
		new_bom.custom_kg_cost_gemstone_bom_amount = sum(
			flt(row.se_rate) * flt(row.quantity)
			for row in new_bom.get("gemstone_detail", [])
		)
		new_bom.custom_kg_cost_finding_bom_amount = sum(
			flt(row.se_rate) * flt(row.quantity)
			for row in new_bom.get("finding_detail", [])
		)
		new_bom.custom_kg_cost_other_bom_amount = sum(
			flt(row.se_rate) * flt(row.quantity)
			for row in new_bom.get("other_detail", [])
		)
		# Total labour/operating cost for the job -- summed straight from the Operations
		# table's own (real, persisted) operating_cost per row.
		new_bom.custom_kg_cost_making_charge = sum(
			flt(row.operating_cost) for row in new_bom.get("operations", [])
		)
		new_bom.custom_kg_cost_total_bom_amount = (
			flt(new_bom.custom_kg_cost_finding_bom_amount)
			+ flt(new_bom.custom_kg_cost_other_bom_amount)
			+ flt(new_bom.custom_kg_cost_making_charge)
		)

	new_bom.insert(ignore_mandatory=True, ignore_links=True)
	# doc_events/bom.py rebuilds the standard items from the detail tables on submit and
	# APPENDS them without removing what is there; hand it an empty table, or every material
	# would be listed twice. Kept only when there is nothing to rebuild from, so the BOM is
	# never submitted without raw materials.
	if _detail_tables_rebuild_items(new_bom):
		new_bom.items = []
	new_bom.submit()
	frappe.db.set_value("Serial No", new_bom.tag_no, "custom_bom_no", new_bom.name)
	self.fg_bom = new_bom.name
	self.db_set("fg_bom", new_bom.name, update_modified=False)


def _cast_fg_bom_value(value, field_type):
	"""Coerce a stored string value to the type expected by the target BOM field."""
	if value in (None, ""):
		return None
	if field_type in ("Int", "Check"):
		return cint(value)
	if field_type in ("Float", "Currency"):
		return flt(value)
	return value


def _apply_fg_bom_dynamic_fields(new_bom, doc):
	"""Copy Employee IR Receive dynamic-field values into the FG BOM.

	The Employee IR Receive where a value is entered runs on a MANUFACTURING
	operation (e.g. Final Polish), while this FG BOM is built by the Serial Number
	Creator on the TAGGING operation -- different manufacturing_operation values.
	The only thing that ties them together is the shared Parent Manufacturing Order,
	so we match by PMO + the FG's item_subcategory (not manufacturing_operation).
	Writes each configured value into the mapped BOM field (only fields that still
	exist on BOM). Missing PMO / subcategory / IR / config => no-op.
	"""
	pmo = getattr(doc, "parent_manufacturing_order", None)
	if not pmo and getattr(doc, "manufacturing_work_order", None):
		pmo = frappe.db.get_value(
			"Manufacturing Work Order",
			doc.manufacturing_work_order,
			"manufacturing_order",
		)

	subcategory = new_bom.get("item_subcategory")
	if not subcategory and new_bom.get("item"):
		subcategory = frappe.db.get_value("Item", new_bom.item, "item_subcategory")

	if not pmo or not subcategory:
		return

	Field = frappe.qb.DocType("Employee IR FG BOM Field")
	EmployeeIR = frappe.qb.DocType("Employee IR")
	EmployeeIROperation = frappe.qb.DocType("Employee IR Operation")
	MWO = frappe.qb.DocType("Manufacturing Work Order")
	rows = (
		frappe.qb.from_(Field)
		.join(EmployeeIR)
		.on((Field.parent == EmployeeIR.name) & (Field.parenttype == "Employee IR"))
		.join(EmployeeIROperation)
		.on(
			(EmployeeIROperation.parent == EmployeeIR.name)
			# Tie the field to ITS OWN operation, not just any operation on the same
			# Employee IR -- otherwise a multi-operation receive can resolve the PMO
			# through an unrelated operation and leak the value into another PMO's BOM.
			& (
				EmployeeIROperation.manufacturing_operation
				== Field.manufacturing_operation
			)
		)
		.join(MWO)
		.on(EmployeeIROperation.manufacturing_work_order == MWO.name)
		.select(Field.field_name, Field.fg_bom_field, Field.field_type, Field.value)
		.where(
			(EmployeeIR.type == "Receive")
			& (EmployeeIR.docstatus == 1)
			& (MWO.manufacturing_order == pmo)
			& (Field.subcategory == subcategory)
		)
		.orderby(EmployeeIR.modified, order=frappe.qb.desc)
	).run(as_dict=True)
	if not rows:
		return

	# Resolve each target from the LIVE config (subcategory + field_name), not the
	# capture-time snapshot on the Employee IR child row. Rows captured before the
	# config was mapped store fg_bom_field=None; reading the config here lets a later
	# mapping take effect for any not-yet-built BOM without re-capturing the Receive.
	config_map = {
		r.field_name: r.fg_bom_field
		for r in frappe.get_all(
			"FG BOM Field Config Detail",
			filters={
				"parenttype": "FG BOM Field Configuration",
				"subcategory": subcategory,
				"is_active": 1,
			},
			fields=["field_name", "fg_bom_field"],
		)
		if r.fg_bom_field
	}

	bom_meta = frappe.get_meta("BOM")
	seen = set()
	for row in rows:
		# Prefer the stored mapping; fall back to the live config for pre-mapping captures.
		target = row.fg_bom_field or config_map.get(row.field_name)
		# Latest Employee IR wins; an IR with N operations yields N duplicate join rows.
		if not target or target in seen:
			continue
		if not bom_meta.has_field(target):
			continue
		cast_value = _cast_fg_bom_value(row.value, row.field_type)
		if cast_value is None:
			continue
		new_bom.set(target, cast_value)
		seen.add(target)


def get_stock_entry_data(self):
	pmo = frappe.db.get_value(
		"Manufacturing Work Order", self.manufacturing_work_order, "manufacturing_order"
	)
	# se = frappe.new_doc("Stock Entry")
	# se.stock_entry_type = "Manufacture"
	mop = frappe.get_all(
		"Manufacturing Work Order",
		{
			"name": ["!=", self.manufacturing_work_order],
			"manufacturing_order": pmo,
			"docstatus": ["!=", 2],
		},
		pluck="manufacturing_operation",
	)

	# if not mop:
	# 	return []

	StockEntry = frappe.qb.DocType("Stock Entry")
	StockEntryDetail = frappe.qb.DocType("Stock Entry Detail")
	# IFNULL(NULLIF(custom_metal_rate, 0), basic_rate): prefer the maintained Batch
	# Rate, fall back to basic_rate when it is unset/zero.
	NullIf = CustomFunction("NULLIF", ["expr", "value"])

	data = (
		frappe.qb.from_(StockEntryDetail)
		.left_join(StockEntry)
		.on(StockEntryDetail.parent == StockEntry.name)
		.select(
			StockEntryDetail.custom_manufacturing_work_order,
			StockEntryDetail.manufacturing_operation,
			Max(StockEntryDetail.parent).as_("parent"),
			StockEntryDetail.item_code,
			Max(StockEntryDetail.item_name).as_("item_name"),
			StockEntryDetail.custom_sub_setting_type,
			Sum(StockEntryDetail.qty).as_("qty"),
			StockEntryDetail.uom,
			StockEntryDetail.inventory_type,
			Sum(StockEntryDetail.pcs).as_("pcs"),
			(
				Sum(
					IfNull(
						NullIf(StockEntryDetail.custom_metal_rate, 0),
						StockEntryDetail.basic_rate,
					)
					* StockEntryDetail.qty
				)
				/ NullIf(Sum(StockEntryDetail.qty), 0)
			).as_("rate"),
		)
		.where(
			(StockEntry.docstatus == 1)
			& (
				(StockEntryDetail.manufacturing_operation.isin(mop) if mop else False)
				| (
					StockEntryDetail.manufacturing_operation
					== self.manufacturing_operation
				)
			)
		)
		.groupby(
			StockEntryDetail.custom_manufacturing_work_order,
			StockEntryDetail.manufacturing_operation,
			StockEntryDetail.item_code,
			StockEntryDetail.uom,
			StockEntryDetail.inventory_type,
			StockEntryDetail.custom_sub_setting_type,
		)
	).run(as_dict=True)

	return data


def format_attrbute_name(input_string):
	# Replace spaces with underscores and convert to lowercase
	formatted_string = input_string.replace(" ", "_").replace("-", "_").lower()
	return formatted_string


def get_serial_no(se_name):
	if not se_name:
		return ""
	if frappe.db.exists("Stock Entry", se_name):
		se_doc = frappe.get_doc("Stock Entry", se_name)
		for row in se_doc.items:
			if row.is_finished_item and row.serial_no:
				return row.serial_no.split("\n")[0].strip()
	return se_name
	return se_name


def finish_other_tagging_operations(doc, pmo):
	ManufacturingOperation = frappe.qb.DocType("Manufacturing Operation")

	op_name = getattr(doc, "manufacturing_operation", None) or doc.name
	mop_data = (
		frappe.qb.from_(ManufacturingOperation)
		.select(
			ManufacturingOperation.manufacturing_order,
			ManufacturingOperation.name.as_("manufacturing_operation"),
			ManufacturingOperation.status,
		)
		.where(
			(ManufacturingOperation.manufacturing_order == pmo)
			& (ManufacturingOperation.name != op_name)
			& (ManufacturingOperation.status != "Finished")
			& (ManufacturingOperation.department == doc.department)
		)
	).run(as_dict=True)  # name

	# One UPDATE for all of them instead of one per operation.
	if mop_data:
		frappe.db.set_value(
			"Manufacturing Operation",
			{"name": ["in", [mop.manufacturing_operation for mop in mop_data]]},
			"status",
			"Finished",
		)


# timer code
@frappe.whitelist()
def make_time_log(data):
	if isinstance(data, str):
		args = json.loads(data)
	args = frappe._dict(args)
	doc = frappe.get_doc("Manufacturing Operation", args.job_card_id)
	# doc.validate_sequence_id()
	doc.add_time_log(args)


@frappe.whitelist()
def get_bom_summary(design_id_bom: str = None):
	if design_id_bom:
		# use get_all with parent filter

		bom_data = frappe.db.get_all(
			"BOM Item",
			filters={"parent": design_id_bom},
			fields=["item_code", "qty", "uom"],
		)

		# bom_data = frappe.get_doc("BOM", self.design_id_bom)
		item_records = [
			{"item_code": row.item_code, "qty": row.qty, "uom": row.uom}
			for row in bom_data
		]
		# for bom_row in bom_data.items:
		# 	item_record = {"item_code": bom_row.item_code, "qty": bom_row.qty, "uom": bom_row.uom}
		# 	item_records.append(item_record)
		return frappe.render_template(
			"jewellery_erpnext/jewellery_erpnext/doctype/manufacturing_operation/bom_summery.html",
			{"data": item_records},
		)


@frappe.whitelist()
def get_linked_stock_entries_for_serial_number_creator(
	mwo, department, design_id_bom, qty
):
	target_wh = frappe.db.get_value(
		"Warehouse",
		{"disabled": 0, "department": department, "warehouse_type": "Manufacturing"},
	)
	pmo = frappe.db.get_value("Manufacturing Work Order", mwo, "manufacturing_order")
	se = frappe.new_doc("Stock Entry")
	se.stock_entry_type = "Manufacture"
	operations = frappe.get_all(
		"Manufacturing Work Order",
		{
			"name": ["!=", mwo],
			"manufacturing_order": pmo,
			"docstatus": ["!=", 2],
			"department": ["=", department],
			"finding_transfer_entry": "",
		},
		pluck="manufacturing_operation",
	)
	StockEntry = frappe.qb.DocType("Stock Entry")
	StockEntryDetail = frappe.qb.DocType("Stock Entry Detail")
	IF = CustomFunction("IF", ["condition", "true_expr", "false_expr"])
	data = (
		frappe.qb.from_(StockEntryDetail)
		.left_join(StockEntry)
		.on(StockEntryDetail.parent == StockEntry.name)
		.select(
			StockEntryDetail.custom_manufacturing_work_order,
			StockEntryDetail.manufacturing_operation,
			StockEntryDetail.name,
			StockEntryDetail.parent,
			StockEntryDetail.item_code,
			StockEntryDetail.item_name,
			StockEntryDetail.batch_no,
			StockEntryDetail.qty,
			StockEntryDetail.uom,
			StockEntryDetail.inventory_type,
			StockEntryDetail.pcs,
			StockEntryDetail.custom_sub_setting_type,
			IfNull(
				Sum(
					IF(
						StockEntryDetail.uom == "Carat",
						StockEntryDetail.qty * 0.2,
						StockEntryDetail.qty,
					)
				),
				0,
			).as_("gross_wt"),
		)
		.where(
			(StockEntry.docstatus == 1)
			& (StockEntryDetail.manufacturing_operation.isin(operations))
			& (StockEntryDetail.t_warehouse == target_wh)
		)
		.groupby(
			StockEntryDetail.manufacturing_operation,
			StockEntryDetail.item_code,
			StockEntryDetail.qty,
			StockEntryDetail.uom,
		)
	).run(as_dict=True)

	total_qty = 0
	for row in data:
		total_qty += row.get("gross_wt", 0)
	total_qty = round(total_qty, 4)  # sum(item['qty'] for item in data)
	bom_id = design_id_bom  # self.fg_bom
	mnf_qty = qty
	return data, bom_id, mnf_qty, total_qty


@frappe.whitelist()
def get_linked_stock_entries(mwo, department):
	from jewellery_erpnext.jewellery_erpnext.doc_events.department_voucher_visibility import (
		get_viewer_departments,
		is_viewer_only,
	)

	# A Department Voucher Viewer may only list stock entries of their own department.
	if is_viewer_only("Stock Entry"):
		company = frappe.db.get_value("Manufacturing Work Order", mwo, "company")
		if not department or get_viewer_departments().get(company) != department:
			return
	target_wh = frappe.db.get_value(
		"Warehouse", {"disabled": 0, "department": department}
	)
	pmo = frappe.db.get_value("Manufacturing Work Order", mwo, "manufacturing_order")
	se = frappe.new_doc("Stock Entry")
	se.stock_entry_type = "Manufacture"
	mwo = frappe.get_all(
		"Manufacturing Work Order",
		{
			"name": ["!=", mwo],
			"manufacturing_order": pmo,
			"docstatus": ["!=", 2],
			"department": ["=", department],
		},
		pluck="name",
	)
	if mwo == []:
		return
	StockEntry = frappe.qb.DocType("Stock Entry")
	StockEntryDetail = frappe.qb.DocType("Stock Entry Detail")
	IF = CustomFunction("IF", ["condition", "true_expr", "false_expr"])
	data = (
		frappe.qb.from_(StockEntryDetail)
		.left_join(StockEntry)
		.on(StockEntryDetail.parent == StockEntry.name)
		.select(
			StockEntry.manufacturing_work_order,
			StockEntry.manufacturing_operation,
			StockEntryDetail.parent,
			StockEntryDetail.item_code,
			StockEntryDetail.item_name,
			StockEntryDetail.batch_no,
			StockEntryDetail.qty,
			StockEntryDetail.uom,
			IfNull(
				Sum(
					IF(
						StockEntryDetail.uom == "Carat",
						StockEntryDetail.qty * 0.2,
						StockEntryDetail.qty,
					)
				),
				0,
			).as_("gross_wt"),
		)
		.where(
			(StockEntry.docstatus == 1)
			& (StockEntry.manufacturing_work_order.isin(mwo))
			& (StockEntryDetail.t_warehouse == target_wh)
		)
		.groupby(
			StockEntryDetail.manufacturing_operation,
			StockEntryDetail.item_code,
			StockEntryDetail.qty,
			StockEntryDetail.uom,
		)
	).run(as_dict=True)

	total_qty = 0
	for row in data:
		total_qty += row.get("gross_wt", 0)
	total_qty = round(total_qty, 4)  # sum(item['qty'] for item in data)

	return frappe.render_template(
		"jewellery_erpnext/jewellery_erpnext/doctype/manufacturing_operation/stock_entry_details.html",
		{"data": data, "total_qty": total_qty},
	)


def _sres_on_foreign_operations(sres, manufacturing_work_order):
	"""The reservations in ``sres`` whose operation belongs to ANOTHER work order.

	THE one rule Make Receive Entry applies on both sides: ``get_make_receive_entry_rows``
	leaves these reservations out of the popup and ``create_mr_wo_stock_entry`` refuses them,
	so the two cannot disagree -- they once did, about availability, when each resolved it its
	own way. The Receive Unused/Loose Material twin reaches both through
	``get_make_scrap_entry_rows`` and ``create_scrap_wo_stock_entry``. Both sides also read
	the guard's kill switch the same way (``mwo_mop_link.enforcing``).

	Why: an Employee IR row once paired an operation with a sibling's work order, so the Stock
	Entry it injected -- and the reservation that entry created -- carried the sibling's MWO
	next to the right operation. Make Receive Entry lists reservations by MWO only, and the
	sibling consumed it: the cast metal came out of the wrong half and the ledgers of both
	halves ended crossed. The operation is the anchor, so a reservation whose operation
	another work order owns is that work order's material, whatever MWO it is keyed to.

	Only a PROVEN foreign owner counts. A reservation that names an earlier operation of the
	same work order is normal (the stamp is written once and not moved on handoff), and one
	whose operation is blank, deleted or has no work order cannot be judged -- refusing it
	would strand really reserved stock behind a missing label.

	Returns ``{sre_name: (operation, owning work order)}`` from a single owner lookup.
	"""
	sres = list(sres or ())
	owners = get_operation_owners(sre.get("manufacturing_operation") for sre in sres)
	foreign = {}
	for sre in sres:
		mop = cstr(sre.get("manufacturing_operation")).strip()
		owner = owners.get(mop) if mop else None
		if owner and not same(owner, manufacturing_work_order):
			foreign[sre.get("name")] = (mop, owner)
	return foreign


def _foreign_sre_message(sre_name, mop, owner, manufacturing_work_order):
	return _(
		"Stock Reservation Entry {0} is keyed to work order {1} but reserves the material of "
		"operation {2}, which belongs to work order {3}. Receiving it here would consume the "
		"other work order's reservation; ask Central to correct the reservation."
	).format(bold(sre_name), bold(manufacturing_work_order), bold(mop), bold(owner))


@frappe.whitelist()
def get_make_receive_entry_rows(manufacturing_operation, target_warehouse=None):
	"""Return rows for the Make Receive Entry dialog, sourced from active
	Stock Reservation Entry rows linked to the MOP's Manufacturing Work Order.

	Returns a dict ``{"rows": [...], "skipped": [...], "active_sre_count": N,
	"excluded": [...]}`` so the JS dialog can distinguish:

	  * No active SRE at all (active_sre_count == 0).
	  * Active SRE but every row consumed by loss / no MOP balance left
	    (rows == [], skipped non-empty with reason="mop_zero_balance").
	  * Actionable rows present.

	``excluded`` lists reservations keyed to this work order whose operation belongs to
	another one (see ``_sres_on_foreign_operations``). They are left out before anything
	else is derived from the list -- they count in neither ``active_sre_count`` nor any
	balance -- and an orange message names them, since the dialog knows nothing of them.

	Available qty is the SRE's own remaining (reserved_qty - delivered_qty);
	we do NOT subtract previous Material Receive Stock Entries because partial
	receives are handled by cancel-and-recreate of the SRE — the active SRE
	already reflects the remaining stock. When MOP Log has no row for a given
	(item, batch), we still surface the SRE row with a ``warning`` flag and
	available_to_receive_qty = sre_remaining; ``create_mr_wo_stock_entry``
	already silences the MOP cap when ``mop_data_present`` is False.
	"""
	mo = get_doc_values(
		"Manufacturing Operation",
		manufacturing_operation,
		["department", "manufacturing_work_order"],
	)

	if not mo.manufacturing_work_order:
		frappe.throw(_("Manufacturing Work Order is required for Make Receive Entry"))

	if target_warehouse:
		t_warehouse = target_warehouse
	else:
		t_warehouse = frappe.db.get_value(
			"Warehouse",
			{"warehouse_type": "Raw Material", "department": mo.department},
			"name",
		)
	if not t_warehouse:
		frappe.throw(
			_("No Raw Material Warehouse found for Department({0})").format(
				mo.department
			)
		)

	precision = cint(frappe.db.get_single_value("System Settings", "float_precision"))
	tolerance = _receive_tolerance(precision)

	# MWO-scoped fetch: every active SRE under this Manufacturing Work
	# Order, regardless of which MOP it was created against. ERPNext's SRE
	# `status` flips to "Cancelled" / "Reservation Not Available" / etc.
	# in normal operation; only docstatus=1 AND status not in the
	# terminal-cancelled bucket are actionable. We also reject "Delivered"
	# because reserved_qty - delivered_qty == 0 there (no work to do).
	sres = frappe.db.get_all(
		"Stock Reservation Entry",
		filters={
			"manufacturing_work_order": mo.manufacturing_work_order,
			"docstatus": 1,
			"status": ["not in", ("Cancelled", "Delivered")],
		},
		fields=[
			"name",
			"item_code",
			"warehouse",
			"reserved_qty",
			"delivered_qty",
			"stock_uom",
			"voucher_type",
			"voucher_no",
			"voucher_detail_no",
			"has_serial_no",
			"has_batch_no",
			"reservation_based_on",
			"status",
			"manufacturing_work_order",
			"manufacturing_operation",
		],
	)

	# A reservation whose operation another work order owns is not this work order's to
	# receive -- the same rule create_mr_wo_stock_entry refuses by, through the same helper.
	# Dropped here, before any key, balance, PCS split or count is derived from the list. In
	# the guard's warn mode it stays, and the validator logs it when it is received.
	excluded = []
	foreign_sres = _sres_on_foreign_operations(sres, mo.manufacturing_work_order)
	if foreign_sres and enforcing():
		excluded = [
			{
				"stock_reservation_entry": sre.name,
				"item_code": sre.item_code,
				"warehouse": sre.warehouse,
				"manufacturing_operation": foreign_sres[sre.name][0],
				"operation_work_order": foreign_sres[sre.name][1],
				"reason": "operation_of_another_work_order",
			}
			for sre in sres
			if sre.name in foreign_sres
		]
		sres = [sre for sre in sres if sre.name not in foreign_sres]
		frappe.msgprint(
			"<br>".join(
				_foreign_sre_message(
					row["stock_reservation_entry"],
					row["manufacturing_operation"],
					row["operation_work_order"],
					mo.manufacturing_work_order,
				)
				for row in excluded
			),
			title=_("Reservation Of Another Work Order Left Out"),
			indicator="orange",
		)

	# Batch the already-received aggregations: ONE SQL per metric covering
	# every (item_code, s_warehouse) referenced by the SREs, instead of
	# 2 SQLs per SRE row. Saves N-1 round-trips per popup open. Numbers
	# remain informational only — never subtracted from active SRE remaining.
	already_received_qty_map = {}
	already_received_pcs_map = {}
	if sres:
		# DISTINCT (item_code, warehouse) pairs minimise the IN-list size.
		distinct_pairs = sorted({(s.item_code, s.warehouse) for s in sres})
		item_codes = sorted({pair[0] for pair in distinct_pairs})
		warehouses = sorted({pair[1] for pair in distinct_pairs})
		# Build positional placeholders so MariaDB can index-scan; use single
		# IN-list per axis and filter post-fetch by exact (item, warehouse)
		# pair to keep results minimal.
		item_ph = ", ".join(["%s"] * len(item_codes))
		wh_ph = ", ".join(["%s"] * len(warehouses))
		params = (
			mo.manufacturing_work_order,
			*item_codes,
			*warehouses,
		)
		agg_rows = frappe.db.sql(
			f"""
			SELECT
			    sed.item_code,
			    sed.s_warehouse,
			    sed.batch_no,
			    COALESCE(SUM(sed.qty), 0) AS sum_qty,
			    COALESCE(SUM(CAST(NULLIF(sed.pcs, '') AS UNSIGNED)), 0) AS sum_pcs
			FROM `tabStock Entry Detail` sed
			INNER JOIN `tabStock Entry` se ON se.name = sed.parent
			WHERE se.docstatus = 1
			  AND se.stock_entry_type = 'Material Receive (WORK ORDER)'
			  AND se.manufacturing_work_order = %s
			  AND sed.item_code IN ({item_ph})
			  AND sed.s_warehouse IN ({wh_ph})
			GROUP BY sed.item_code, sed.s_warehouse, sed.batch_no
			""",
			params,
		)
		# agg_rows tuples: (item_code, s_warehouse, batch_no, sum_qty, sum_pcs).
		# Map keys: (item_code, s_warehouse, batch_no) — batch_no may be None
		# for non-batch items. Defensive against mocked test returns of shape
		# [(0,)]; older 4-col tuples are also accepted (no batch_no in mock)
		# and bucketed under batch_no=None.
		for r in agg_rows:
			if not isinstance(r, (list, tuple)):
				continue
			if len(r) >= 5:
				key = (r[0], r[1], r[2])
				already_received_qty_map[key] = flt(r[3] or 0)
				already_received_pcs_map[key] = cint(r[4] or 0)
			elif len(r) >= 4:
				# Legacy mock shape — no batch_no column.
				key = (r[0], r[1], None)
				already_received_qty_map[key] = flt(r[2] or 0)
				already_received_pcs_map[key] = cint(r[3] or 0)

	# Batch fetch all sb_entries rows for all batch-based SREs — one query
	# instead of one per SRE.
	sb_entries_by_sre = {}
	batch_sre_names = [
		s.name for s in sres if cint(s.has_batch_no) and s.reservation_based_on != "Qty"
	]
	if batch_sre_names:
		all_sb = frappe.db.get_all(
			"Serial and Batch Entry",
			filters={"parent": ["in", batch_sre_names]},
			fields=["name", "parent", "batch_no", "qty", "delivered_qty"],
		)
		for sb in all_sb:
			sb_entries_by_sre.setdefault(sb["parent"], []).append(sb)

	# Every (item, batch) pair any reserved line will ask about.
	all_keys: set = set()
	for s in sres:
		is_batch = cint(s.has_batch_no) and s.reservation_based_on != "Qty"
		if is_batch:
			for sb in sb_entries_by_sre.get(s.name, []):
				all_keys.add((s.item_code, sb["batch_no"]))
		else:
			all_keys.add((s.item_code, None))

	# ONE balance map for every line, MWO-scoped, keyed (item_code, batch_no): the
	# latest row across the work order's own operations (see ``get_mwo_balance_rows``).
	# There is deliberately no manufacturing_operation component: on handoff the source
	# operation is zeroed and the destination carries the balance forward, while the SRE
	# keeps pointing at the operation it was created against. Reading per-MOP is how this
	# popup came to show a balance its own server-side validator then rejected.
	# ``create_mr_wo_stock_entry`` MUST build this map the same way.
	mop_log_balance_map: dict[tuple, dict] = {
		(row.get("item_code"), row.get("batch_no")): row
		for row in get_mwo_balance_rows(mo.manufacturing_work_order, keys=all_keys)
	}

	# Per-(item, batch) incoming-transfer PCS rows. Each reserved batch line
	# maps 1:1 to a Material Transfer row, so we surface that row's OWN pcs
	# instead of the batch-wide running balance (which is identical for every
	# line sharing an item+batch and made the popup show the summed total).
	# MWO-scoped (not MOP-scoped): the per-row transfer PCS is logged once at the
	# operation that first received the material; downstream operations carry only
	# balance clones (pcs_change=0). The MWO is constant across operations, so this
	# recovers the per-line breakdown no matter which operation opens the popup.
	transfer_by_key = get_mop_transfer_pcs_rows(
		mo.manufacturing_work_order, keys=all_keys
	)

	# Collect every reserved line that will become a popup row, grouped by
	# (item, batch). PCS is allocated per group in one deterministic pass below
	# so each line's displayed pcs never depends on the order the popup happens
	# to iterate sibling lines sharing the same item+batch.
	lines_by_key: dict[tuple, list] = {}
	for s in sres:
		is_batch = cint(s.has_batch_no) and s.reservation_based_on != "Qty"
		if is_batch:
			for sb in sb_entries_by_sre.get(s.name, []):
				rem = flt(sb["qty"]) - flt(sb["delivered_qty"])
				if rem <= tolerance:
					continue
				lines_by_key.setdefault((s.item_code, sb["batch_no"]), []).append(
					(("sb", sb["name"]), rem)
				)
		else:
			rem = flt(s.reserved_qty) - flt(s.delivered_qty)
			if rem <= tolerance:
				continue
			lines_by_key.setdefault((s.item_code, None), []).append(
				(("sre", s.name), rem)
			)

	def _allocate_key_pcs(lines, transfers, balance_pcs, is_pcs_item):
		"""Distribute one (item, batch) group's available PCS across its
		reserved lines, independent of iteration order.

		Each reserved line maps 1:1 to an incoming Material Transfer row. A line
		whose remaining qty still equals its transfer qty took no loss / partial
		receive, so it keeps that transfer's full PCS. Lines that shrank (loss
		booked, or partially received) are "lossy" and share whatever PCS is left
		in ``balance_pcs`` — the live MOP-Log batch balance — so the per-group
		sum never exceeds what actually remains. Example: transfers of 47 and 15
		pcs with a 5-pcs loss on the larger line (balance 57) → the untouched 15
		line keeps 15 and the lossy line gets 57 - 15 = 42.

		``transfers`` empty (legacy / single-line data with no per-row MOP Log
		rows) → every line falls back to the batch aggregate, preserving prior
		behaviour. Non-D/G items carry no PCS.
		"""
		if not is_pcs_item:
			return {tok: 0 for tok, _ in lines}
		if not transfers:
			return {tok: cint(balance_pcs) for tok, _ in lines}

		pending = list(transfers)
		matched: dict = {}
		# Exact-qty match first: an untouched (no-loss) line claims its own row,
		# regardless of where it sits in the iteration order.
		for tok, rem in lines:
			i = next(
				(
					j
					for j, t in enumerate(pending)
					if abs(flt(t["qty_change"]) - flt(rem)) <= tolerance
				),
				None,
			)
			if i is not None:
				matched[tok] = pending.pop(i)
		# Lossy / partial lines take the leftover transfers, oldest-first.
		for tok, rem in lines:
			if tok not in matched:
				matched[tok] = pending.pop(0) if pending else None

		out: dict = {}
		clean_total = 0
		lossy = []
		# The server (create_mr_wo_stock_entry) refuses more pcs than the MOP Log
		# batch balance whenever that balance is positive. A transfer typed with
		# the wrong count leaves the balance below the transfer's own pcs:
		# MOP-2612-HST9J8 sent 0.582 ct back in as 18 pcs after it left as 23,
		# so the balance read 18 while the last transfer said 23, and the popup
		# offered 23 that the server then rejected. Untouched lines therefore
		# share the positive balance too, never more than it in total.
		clean_cap = cint(balance_pcs) if cint(balance_pcs) > 0 else None
		for tok, rem in lines:
			t = matched.get(tok)
			if t and abs(flt(t["qty_change"]) - flt(rem)) <= tolerance:
				pcs = cint(t["pcs_change"])
				if clean_cap is not None:
					pcs = max(0, min(pcs, clean_cap - clean_total))
				out[tok] = pcs
				clean_total += out[tok]
			else:
				lossy.append((tok, t))
		# Balance left after the untouched lines is shared by the lossy lines,
		# each still capped by its own originally-transferred pcs.
		remaining = max(0, cint(balance_pcs) - clean_total)
		for tok, t in lossy:
			cap = cint(t["pcs_change"]) if t else remaining
			give = max(0, min(cap, remaining))
			out[tok] = give
			remaining -= give
		return out

	pcs_by_token: dict = {}
	for key, lines in lines_by_key.items():
		item_code, batch_no = key
		is_pcs_item = bool(item_code) and item_code[0] in ("D", "G")
		bal_row = mop_log_balance_map.get((item_code, batch_no))
		balance_pcs = (
			cint(bal_row.get("pcs_after_transaction_batch_based")) if bal_row else 0
		)
		allocated = _allocate_key_pcs(
			lines, transfer_by_key.get(key) or [], balance_pcs, is_pcs_item
		)
		# When these lines hold all the batch's carats, receiving them all must
		# receive the whole count (create_mr_wo_stock_entry refuses anything
		# else). Transfer rows can carry fewer pcs than the count -- dummy
		# MOP-2610-JSX5XZ read 5 against a 4-pc transfer after a receive left
		# 1 pc behind -- so the rest goes to the largest line; otherwise the
		# dialog, which caps each line at its offered pcs, could never reach it.
		if is_pcs_item and balance_pcs > 0 and lines and bal_row:
			lines_qty = sum(flt(rem) for _tok, rem in lines)
			batch_qty = flt(bal_row.get("qty_after_transaction_batch_based"))
			left = balance_pcs - sum(allocated.values())
			if left > 0 and lines_qty >= batch_qty - tolerance:
				largest = max(lines, key=lambda line: flt(line[1]))[0]
				allocated[largest] = allocated.get(largest, 0) + left
		pcs_by_token.update(allocated)

	rows = []
	skipped = []
	for sre in sres:
		batch_based = cint(sre.has_batch_no) and sre.reservation_based_on != "Qty"
		if batch_based:
			sb_entries = sb_entries_by_sre.get(sre.name, [])
			for sb in sb_entries:
				# SRE remaining for this batch row.
				sre_remaining = flt(sb.qty) - flt(sb.delivered_qty)
				if sre_remaining <= tolerance:
					# Nothing left in the SRE for this batch — no row to show.
					continue
				batch_key = (sre.item_code, sre.warehouse, sb.batch_no)
				already_received_for_item = already_received_qty_map.get(batch_key, 0)
				already_received_pcs_for_item = already_received_pcs_map.get(
					batch_key, 0
				)
				ctx = get_available_qty_pcs_for_mop_item(
					manufacturing_operation=manufacturing_operation,
					item_code=sre.item_code,
					batch_no=sb.batch_no,
					warehouse=sre.warehouse,
					stock_reservation_entry=sre.name,
					stock_reservation_entry_detail=sb.name,
					manufacturing_work_order=sre.manufacturing_work_order,
					sre_remaining_qty=sre_remaining,
					already_received_qty=already_received_for_item,
					already_received_pcs=already_received_pcs_for_item,
					mop_log_balance_map=mop_log_balance_map,
				)
				warning = None
				available_to_receive_qty = flt(ctx["available_qty"])
				if not ctx["mop_data_present"]:
					# No MOP Log row for (item, batch). SRE is the only signal
					# we have; surface the row so the operator can act.
					# create_mr_wo_stock_entry's MOP-balance cap silently
					# falls back to SRE-only when mop_data_present is False.
					warning = "MOP balance unknown — falling back to SRE remaining"
					available_to_receive_qty = sre_remaining
				elif available_to_receive_qty <= tolerance:
					# MOP Log row exists but balance is zero (loss/consumption
					# since the SRE was created). User cannot receive against
					# this row — surface as a diagnostic so the dialog can
					# explain why it is unactionable, and `continue` so it is
					# NOT also emitted as an actionable row. Without the
					# continue the line was reported as skipped AND rendered
					# with Available = 0, which the validator then rejects.
					# The qty-based branch below has always done this.
					skipped.append(
						{
							"sre": sre.name,
							"sb": sb.name,
							"item_code": sre.item_code,
							"batch_no": sb.batch_no,
							"sre_remaining": sre_remaining,
							"mop_available_qty": flt(ctx["mop_log_balance_qty"]),
							"reason": "mop_zero_balance",
						}
					)
					continue
				row_available_pcs = (
					pcs_by_token.get(("sb", sb.name), 0) if ctx["is_pcs_item"] else 0
				)
				rows.append(
					{
						"stock_reservation_entry": sre.name,
						"stock_reservation_entry_detail": sb.name,
						"item_code": sre.item_code,
						# The source is the warehouse of THIS reservation row —
						# never re-derived. An active SRE is where the reserved WIP
						# physically is (the standing rule in this app; see
						# `pc_tagging_stock_sync`), and the same (item, batch) is
						# routinely reserved by dozens of sibling work orders under
						# one Sales Order, each in its own WIP warehouse. Resolving
						# by item/batch/Sales Order therefore picked an arbitrary
						# sibling's warehouse and issued another work order's metal.
						"s_warehouse": sre.warehouse,
						"t_warehouse": t_warehouse,
						"batch_no": sb.batch_no,
						# Reserved Qty in the popup is the SRE remaining
						# (not the original), per spec. The original
						# `sre.reserved_qty` stays accessible via the SRE
						# document if anyone needs it.
						"reserved_qty": sre_remaining,
						"delivered_qty": flt(sb.delivered_qty),
						"mop_available_qty": flt(ctx["mop_log_balance_qty"]),
						"available_to_receive_qty": available_to_receive_qty,
						"reserved_pcs": row_available_pcs
						if ctx["is_pcs_item"]
						else cint(ctx["reserved_pcs"] or 0),
						"mop_available_pcs": cint(ctx["mop_log_balance_pcs"]),
						"available_to_receive_pcs": row_available_pcs,
						"already_received_qty": already_received_for_item,
						"already_received_pcs": ctx["already_received_pcs"],
						"is_pcs_item": ctx["is_pcs_item"],
						"mop_log_reference": ctx["mop_log_reference"],
						"mop_data_present": ctx["mop_data_present"],
						"warning": warning,
						"voucher_type": sre.voucher_type,
						"voucher_no": sre.voucher_no,
						"voucher_detail_no": sre.voucher_detail_no,
						"reservation_based_on": sre.reservation_based_on,
						"stock_uom": sre.stock_uom,
						"manufacturing_work_order": sre.manufacturing_work_order,
						"manufacturing_operation": sre.manufacturing_operation,
						"department": mo.department,
					}
				)
		else:
			sre_remaining = flt(sre.reserved_qty) - flt(sre.delivered_qty)
			if sre_remaining <= tolerance:
				continue
			qty_key = (sre.item_code, sre.warehouse, None)
			already_received_for_item = already_received_qty_map.get(qty_key, 0)
			already_received_pcs_for_item = already_received_pcs_map.get(qty_key, 0)
			ctx = get_available_qty_pcs_for_mop_item(
				manufacturing_operation=manufacturing_operation,
				item_code=sre.item_code,
				batch_no=None,
				warehouse=sre.warehouse,
				stock_reservation_entry=sre.name,
				stock_reservation_entry_detail=None,
				manufacturing_work_order=sre.manufacturing_work_order,
				sre_remaining_qty=sre_remaining,
				already_received_qty=already_received_for_item,
				already_received_pcs=already_received_pcs_for_item,
				mop_log_balance_map=mop_log_balance_map,
			)
			warning = None
			available_to_receive_qty = flt(ctx["available_qty"])
			if not ctx["mop_data_present"]:
				warning = "MOP balance unknown — falling back to SRE remaining"
				available_to_receive_qty = sre_remaining
			elif available_to_receive_qty <= tolerance:
				skipped.append(
					{
						"sre": sre.name,
						"sb": None,
						"item_code": sre.item_code,
						"batch_no": None,
						"sre_remaining": sre_remaining,
						"mop_available_qty": flt(ctx["mop_log_balance_qty"]),
						"reason": "mop_zero_balance",
					}
				)
				continue
			row_available_pcs = (
				pcs_by_token.get(("sre", sre.name), 0) if ctx["is_pcs_item"] else 0
			)
			rows.append(
				{
					"stock_reservation_entry": sre.name,
					"stock_reservation_entry_detail": None,
					"item_code": sre.item_code,
					# Same rule as the batch branch above: this reservation's own
					# warehouse, never re-derived from item / Sales Order.
					"s_warehouse": sre.warehouse,
					"t_warehouse": t_warehouse,
					"batch_no": None,
					"reserved_qty": sre_remaining,
					"delivered_qty": flt(sre.delivered_qty),
					"mop_available_qty": flt(ctx["mop_log_balance_qty"]),
					"available_to_receive_qty": available_to_receive_qty,
					"reserved_pcs": row_available_pcs
					if ctx["is_pcs_item"]
					else cint(ctx["reserved_pcs"] or 0),
					"mop_available_pcs": cint(ctx["mop_log_balance_pcs"]),
					"available_to_receive_pcs": row_available_pcs,
					"already_received_qty": already_received_for_item,
					"already_received_pcs": ctx["already_received_pcs"],
					"is_pcs_item": ctx["is_pcs_item"],
					"mop_log_reference": ctx["mop_log_reference"],
					"mop_data_present": ctx["mop_data_present"],
					"warning": warning,
					"voucher_type": sre.voucher_type,
					"voucher_no": sre.voucher_no,
					"voucher_detail_no": sre.voucher_detail_no,
					"reservation_based_on": sre.reservation_based_on,
					"stock_uom": sre.stock_uom,
					"manufacturing_work_order": sre.manufacturing_work_order,
					"manufacturing_operation": sre.manufacturing_operation,
					"department": mo.department,
				}
			)

	return {
		"rows": rows,
		"skipped": skipped,
		"active_sre_count": len(sres),
		"excluded": excluded,
	}


def _float_tolerance(precision=None):
	"""Return the tolerance value used to compare floats against zero.
	Falls back to 0.0001 when System Settings has no precision configured.
	"""
	if precision is None:
		precision = cint(
			frappe.db.get_single_value("System Settings", "float_precision")
		)
	return 10**-precision if precision else 0.0001


def _receive_tolerance(precision=None):
	"""Tolerance for the Make Receive Entry quantity checks: half a unit at the
	float precision (0.0005 at precision 3).

	``_float_tolerance`` is a FULL unit, which equals the smallest quantity the
	system can hold, so a real 0.001 g reservation compared as zero
	(``0.001 <= 0.001``) and the popup silently dropped it ("no receivable MOP
	balance"), the validator accepted a 0.001 over-receive, and a 0.001 leftover
	got no replacement SRE. Half a unit still absorbs binary float noise.
	Employee IR loss handling keeps ``_float_tolerance``: its one-unit slack is
	intentional.
	"""
	if precision is None:
		precision = cint(
			frappe.db.get_single_value("System Settings", "float_precision")
		)
	return 0.5 * 10**-precision if precision else 0.0001


def _is_positive_qty(qty, tolerance=None):
	"""True iff qty is strictly greater than the float tolerance.
	Centralised so every zero-or-near-zero check uses the same rule and
	never falls into the "Available Qty to Reserve is required" trap."""
	if tolerance is None:
		tolerance = _receive_tolerance()
	return flt(qty) > tolerance


def _build_replacement_sre(original_sre, remaining_qty, sb_remaining=None):
	"""Construct a new Stock Reservation Entry for the leftover qty after a
	partial Material Receive. Mirrors the field set used by
	stock_reservation_entry_for_mwo in doc_events/stock_entry.py.

	original_sre: the cancelled SRE document.
	remaining_qty: total remaining qty for the new SRE (Qty-based).
	sb_remaining: list of {"batch_no": ..., "qty": ...} for batch-based SREs.

	Returns the new SRE name on success, or None when the inputs would
	otherwise create a zero-qty / empty-batch SRE. Callers must treat None
	as "no replacement needed".

	ERPNext's `Stock Reservation Entry.validate_mandatory` requires
	`available_qty` (label "Available Qty to Reserve") in addition to
	`reserved_qty`. We mirror the existing project convention from
	`stock_reservation_entry_for_mwo` in doc_events/stock_entry.py:
	  available_qty = max(get_available_qty_to_reserve(...), reserved_qty)
	and use `insert(ignore_links=1)` rather than `save()` to match how the
	project saves SREs everywhere else.
	"""
	from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import (
		get_available_qty_to_reserve,
	)

	tolerance = _receive_tolerance()

	# Filter batch rows once; we use the filtered list for both the SRE check
	# and the actual append loop to keep them in lockstep.
	positive_sb_rows = []
	if sb_remaining:
		for sb in sb_remaining:
			if _is_positive_qty(sb.get("qty"), tolerance):
				positive_sb_rows.append(sb)

	# Guard 1: zero / near-zero total reserved qty -> no replacement.
	if not _is_positive_qty(remaining_qty, tolerance):
		return None

	# Guard 2: Serial-and-Batch reservations require at least one positive
	# sb_entries row; otherwise the SRE will fail validation.
	is_batch_based = getattr(original_sre, "reservation_based_on", None) != "Qty"
	if is_batch_based and not positive_sb_rows:
		return None

	new_sre = frappe.new_doc("Stock Reservation Entry")
	new_sre.voucher_type = original_sre.voucher_type
	new_sre.voucher_no = original_sre.voucher_no
	new_sre.voucher_detail_no = original_sre.voucher_detail_no
	new_sre.item_code = original_sre.item_code
	new_sre.warehouse = original_sre.warehouse
	new_sre.voucher_qty = original_sre.voucher_qty
	new_sre.reserved_qty = remaining_qty
	new_sre.company = original_sre.company
	new_sre.stock_uom = original_sre.stock_uom
	new_sre.reservation_based_on = original_sre.reservation_based_on
	new_sre.manufacturing_work_order = original_sre.manufacturing_work_order
	new_sre.manufacturing_operation = original_sre.manufacturing_operation
	# Carried forward, not re-derived: this is a RELOCATION of an existing reservation,
	# so it keeps its link to the Stock Entry Detail it was created from. Dropping it
	# here would strand every relocated SRE without a sub_setting_type source.
	from jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry import (
		copy_sre_provenance,
	)

	copy_sre_provenance(original_sre, new_sre)

	# has_batch_no / has_serial_no — required so ERPNext picks the right
	# validation branch. Resolve from Item master (matches stock_entry.py:667).
	has_batch_no, has_serial_no = frappe.get_cached_value(
		"Item", original_sre.item_code, ["has_batch_no", "has_serial_no"]
	)
	new_sre.has_batch_no = cint(has_batch_no)
	new_sre.has_serial_no = cint(has_serial_no)

	# available_qty (label "Available Qty to Reserve") is mandatory in
	# ERPNext's validate_mandatory. For batch-tracked items pass the first
	# batch's qty for the lookup; otherwise warehouse-level.
	if positive_sb_rows and cint(has_batch_no):
		available_qty_to_reserve = get_available_qty_to_reserve(
			original_sre.item_code,
			original_sre.warehouse,
			batch_no=positive_sb_rows[0].get("batch_no"),
		)
	else:
		available_qty_to_reserve = get_available_qty_to_reserve(
			original_sre.item_code, original_sre.warehouse
		)
	# Mirror existing project pattern in stock_entry.py:720.
	new_sre.available_qty = max(flt(available_qty_to_reserve), flt(remaining_qty))

	for sb in positive_sb_rows:
		new_sre.append(
			"sb_entries",
			{"batch_no": sb["batch_no"], "qty": sb["qty"]},
		)

	new_sre.flags.ignore_permissions = True
	# insert(ignore_links=1) matches stock_entry.py:737 — required because
	# the source MR is cancelled before we get here.
	new_sre.insert(ignore_links=1)
	new_sre.submit()
	return new_sre.name


def _existing_receive_se(
	mo_name, request_id, stock_entry_type="Material Receive (WORK ORDER)"
):
	"""The receive Stock Entry a previous call with this ``request_id`` already made.

	The single definition of "this request has already been served", shared by
	``create_mr_wo_stock_entry``'s idempotency guard and by the Receive Unused/Loose
	Material pre-flight, so the two can never disagree about whether a call is a replay."""
	if not (request_id and mo_name):
		return None
	return frappe.db.get_value(
		"Stock Entry",
		{
			"custom_request_id": request_id,
			"manufacturing_operation": mo_name,
			"stock_entry_type": stock_entry_type,
			"docstatus": ["!=", 2],
		},
		"name",
	)


@frappe.whitelist()
def create_mr_wo_stock_entry(
	se_data,
	request_id=None,
	target_warehouse=None,
	stock_entry_type="Material Receive (WORK ORDER)",
):
	"""Refactored Make Receive Entry creator.

	- Re-fetches every Stock Reservation Entry server-side (client values are
	  advisory only).
	- Validates available_qty = reserved_qty - delivered_qty (for active SRE)
	  on each requested row, with float-precision tolerance.
	- Creates a single Stock Entry of type ``stock_entry_type`` (default
	  "Material Receive (WORK ORDER)") stamped with custom_request_id for
	  double-submit idempotency.
	- After SE submit, cancels (full) or cancels+recreates (partial) each SRE.
	- Relies on doc_events/stock_entry.sync_mop_log_for_stock_entry to bridge
	  MOP Log rows (is_synced=1).
	- A receive item may carry its own ``t_warehouse`` (Create SNC lands each borrowed
	  row where its settlement draws from); otherwise it uses the call's target.
	"""
	if isinstance(se_data, str):
		se_data = json.loads(se_data)

	if not se_data.get("receive_items"):
		return frappe.msgprint("No Receive Items Found.")

	mo_name = se_data.get("manufacturing_operation")
	if not mo_name:
		frappe.throw(_("Manufacturing Operation is required"))

	mo = get_doc_values(
		"Manufacturing Operation",
		mo_name,
		[
			"name",
			"status",
			"department",
			"manufacturing_order",
			"manufacturing_work_order",
		],
	)
	if not mo.manufacturing_work_order:
		frappe.throw(_("Manufacturing Work Order is required for Make Receive Entry"))
	if mo.status == "Finished":
		frappe.throw(
			_(
				"Cannot create Material Receive Entry on a Finished Manufacturing Operation."
			)
		)

	# Idempotency: same request_id under same MOP + SE type returns the existing SE.
	existing = _existing_receive_se(mo.name, request_id, stock_entry_type)
	if existing:
		return {
			"doctype": "Stock Entry",
			"docname": existing,
			"request_id": request_id,
			"idempotent": True,
		}

	if target_warehouse:
		t_warehouse = target_warehouse
	else:
		t_warehouse = frappe.db.get_value(
			"Warehouse",
			{"warehouse_type": "Raw Material", "department": mo.department},
			"name",
		)
	if not t_warehouse:
		frappe.throw(_("No warehouse found for warehouse type Raw Material"))

	precision = cint(frappe.db.get_single_value("System Settings", "float_precision"))
	tolerance = _receive_tolerance(precision)

	# ONE MWO-wide balance map shared by every row, built exactly the way
	# `get_make_receive_entry_rows` builds the popup's — same function, same
	# scope, same keys. That identity is the point: this validator used to
	# resolve the balance per row against `sre.manufacturing_operation`, so the
	# popup and the server read different operations and reported different
	# availability for the same line. See `get_mwo_balance_rows`.
	#
	# Built lazily, and once: the reserved-qty cap below must keep rejecting
	# without touching MOP Log at all (see the reject-fast note on that check),
	# and the code this replaces paid one MOP Log query per row.
	_balance_map_holder: list = []

	def _mwo_balance_map():
		if not _balance_map_holder:
			_balance_map_holder.append(
				{
					(brow.get("item_code"), brow.get("batch_no")): brow
					for brow in get_mwo_balance_rows(mo.manufacturing_work_order)
				}
			)
		return _balance_map_holder[0]

	# Re-fetch and validate every requested row server-side.
	# Build (validated_rows, sre_actions) before creating the SE.
	validated_rows = []
	# sre_actions: list of dicts describing what to do with each SRE post-submit.
	sre_actions = []
	# PCS and qty asked for in THIS receive, per D/G (item, batch), with the rows
	# that asked and the batch's MOP Log count and carats. Two rules use it:
	# - the pcs total may not exceed the count. Each row's own check compares it
	#   with the batch's whole count, so two rows of one batch could together take
	#   more: MOP-2612-HST9J8's MAT-STE-112057 took 23 + 5 against 23 and left the
	#   count at -5;
	# - receiving all the carats must receive all the pcs, and receiving all the
	#   pcs must receive all the carats. Otherwise stones stay on the count with no
	#   carats and the next transfer over-counts (dummy MOP-2610-JSX5XZ's
	#   MAT-STE-75259 took all 0.35 ct as 3 of 4 pcs), or carats stay with no
	#   stones (11 pcs / 10.67 ct received as 11 pcs / 10 ct).
	pcs_requested: dict = {}
	for row in se_data.get("receive_items"):
		sre_name = row.get("stock_reservation_entry")
		if not sre_name:
			frappe.throw(
				_("Row {0}: Stock Reservation Entry is required").format(
					row.get("idx") or "?"
				)
			)

		sre = frappe.db.get_value(
			"Stock Reservation Entry",
			sre_name,
			[
				"name",
				"docstatus",
				"item_code",
				"warehouse",
				"reserved_qty",
				"delivered_qty",
				"stock_uom",
				"has_batch_no",
				"reservation_based_on",
				"manufacturing_work_order",
				"manufacturing_operation",
			],
			as_dict=True,
		)
		if not sre or sre.docstatus != 1:
			frappe.throw(
				_("Row {0}: Stock Reservation Entry {1} is not active").format(
					row.get("idx") or "?", sre_name
				)
			)
		if sre.manufacturing_work_order != mo.manufacturing_work_order:
			frappe.throw(
				_(
					"Row {0}: Stock Reservation Entry {1} does not belong to "
					"this Manufacturing Work Order"
				).format(row.get("idx") or "?", sre_name)
			)
		# Keyed to this work order is not enough: the popup's own rule, through the same
		# helper, refuses a reservation whose operation another work order owns. The popup
		# never offers one, so this catches a stale dialog or a direct call. Warn mode logs
		# it and lets the receive through, exactly as the popup then lists it.
		foreign_sre = _sres_on_foreign_operations([sre], mo.manufacturing_work_order)
		if foreign_sre:
			mop, owner = foreign_sre[sre.name]
			report(
				[
					_("Row {0}: {1}").format(
						row.get("idx") or "?",
						_foreign_sre_message(
							sre.name, mop, owner, mo.manufacturing_work_order
						),
					)
				],
				doc=frappe._dict(doctype="Stock Reservation Entry", name=sre.name),
				title=_("Reservation Of Another Work Order"),
			)

		# Authoritative SRE-side remaining qty.
		batch_based = cint(sre.has_batch_no) and sre.reservation_based_on != "Qty"
		sb_row = None
		if batch_based:
			sb_detail = row.get("stock_reservation_entry_detail")
			if not sb_detail:
				frappe.throw(
					_(
						"Row {0}: Batch reservation requires "
						"stock_reservation_entry_detail"
					).format(row.get("idx") or "?")
				)
			sb_row = frappe.db.get_value(
				"Serial and Batch Entry",
				sb_detail,
				["name", "batch_no", "qty", "delivered_qty"],
				as_dict=True,
			)
			if not sb_row:
				frappe.throw(
					_("Row {0}: Stock Reservation batch row {1} not found").format(
						row.get("idx") or "?", sb_detail
					)
				)
			sre_remaining_qty = flt(sb_row.qty) - flt(sb_row.delivered_qty)
		else:
			sre_remaining_qty = flt(sre.reserved_qty) - flt(sre.delivered_qty)

		batch_no = (sb_row.batch_no if sb_row else row.get("batch_no")) or None

		req_qty = flt(row.get("qty"))
		if req_qty <= 0:
			frappe.throw(
				_("Row {0}: Receive Qty must be greater than 0").format(
					row.get("idx") or "?"
				)
			)
		# 1) Reserved-qty cap. Protects the SRE contract; cheap to check
		#    BEFORE we hit the MOP Log helper so reject-fast tests don't
		#    need MOP Log mocks.
		if req_qty > sre_remaining_qty + tolerance:
			frappe.throw(
				_(
					"Row {0}: Receive Qty {1} exceeds reserved qty {2} on "
					"Stock Reservation Entry {3}"
				).format(
					row.get("idx") or "?",
					req_qty,
					round(sre_remaining_qty, precision),
					sre_name,
				)
			)

		# Reconciled context: MOP Log balance + min(SRE remaining, MOP balance).
		# Computed for ALL rows (not just D/G) so qty validation enforces both
		# the SRE cap and the MOP-balance cap. The helper's `available_qty`
		# already encodes min(SRE, MOP).
		#
		# Scope is MWO-wide, via the map hoisted above — NOT
		# `sre.manufacturing_operation`. That field is a plain Data stamp,
		# written once when the reservation was created and never re-stamped as
		# work hands off (replacement SREs inherit it too). On handoff the
		# source operation's MOP Log balance is explicitly zeroed and the
		# destination carries it forward, so resolving against the SRE's stamp
		# read the zeroed row and rejected receives the popup had just offered
		# — with a "loss/consumption since reservation" message when no loss had
		# occurred at all.
		ctx = get_available_qty_pcs_for_mop_item(
			manufacturing_operation=mo.name,
			item_code=sre.item_code,
			batch_no=batch_no,
			warehouse=sre.warehouse,
			stock_reservation_entry=sre.name,
			manufacturing_work_order=sre.manufacturing_work_order,
			sre_remaining_qty=sre_remaining_qty,
			mop_log_balance_map=_mwo_balance_map(),
		)
		mop_available_qty = flt(ctx["mop_log_balance_qty"])
		available_to_receive_qty = flt(ctx["available_qty"])

		# 2) MOP-balance cap — protects against receiving material that has
		#    been lost or consumed via Employee IR loss / MOP loss deltas
		#    since the SRE was created. Skipped when the helper has no MOP
		#    data for (item, batch) — in that case `available_to_receive_qty`
		#    falls back to `sre_remaining_qty` and the cap is silent.
		#
		#    Report BOTH inputs and the work order the balance came from. The
		#    old message printed min(SRE, MOP) under the label "MOP available
		#    qty" and asserted a cause it had not established, which made a
		#    scope bug read as a stock problem.
		if req_qty > available_to_receive_qty + tolerance:
			frappe.throw(
				_(
					"Row {0} item {1} batch {2}: Receive Qty {3} exceeds "
					"available qty {4} (reserved {5}, work order {6} balance {7})"
				).format(
					row.get("idx") or "?",
					sre.item_code,
					batch_no,
					req_qty,
					round(available_to_receive_qty, precision),
					round(sre_remaining_qty, precision),
					sre.manufacturing_work_order,
					round(mop_available_qty, precision),
				)
			)

		# PCS reconciliation (server-side, authoritative). For non-D/G items
		# PCS is meaningless and is force-zeroed regardless of client value.
		# For D/G items, the same context above carries the MOP-side PCS cap.
		first_char = (sre.item_code or "")[0] if sre.item_code else ""
		is_pcs_item = 1 if first_char in ("D", "G") else 0
		if not is_pcs_item:
			req_pcs = 0
		else:
			req_pcs = cint(row.get("pcs") or 0)
			if req_pcs < 0:
				frappe.throw(
					_("Row {0}: Receive PCS must be >= 0").format(row.get("idx") or "?")
				)
			# SRE has no PCS field in this codebase — `reserved_pcs` is None
			# (unknown). When `available_pcs` is positive (MOP knows the
			# value), cap by it. Otherwise PCS is unconstrained from the
			# server's perspective; the caller still enforces >= 0.
			if ctx["available_pcs"] and req_pcs > ctx["available_pcs"]:
				frappe.throw(
					_(
						"Row {0} item {1} batch {2}: Receive PCS {3} exceeds "
						"MOP available PCS {4}"
					).format(
						row.get("idx") or "?",
						sre.item_code,
						batch_no,
						req_pcs,
						ctx["available_pcs"],
					)
				)
			asked = pcs_requested.setdefault(
				(sre.item_code, batch_no),
				{
					"pcs": 0,
					"qty": 0.0,
					"rows": [],
					"count": cint(ctx["available_pcs"]),
					"carats": flt(ctx["mop_log_balance_qty"]),
				},
			)
			asked["pcs"] += req_pcs
			asked["qty"] += req_qty
			asked["rows"].append(str(row.get("idx") or "?"))
			if ctx["available_pcs"] and asked["pcs"] > ctx["available_pcs"]:
				frappe.throw(
					_(
						"Rows {0} item {1} batch {2}: Receive PCS {3} in this entry "
						"exceeds MOP available PCS {4}"
					).format(
						", ".join(asked["rows"]),
						sre.item_code,
						batch_no,
						asked["pcs"],
						ctx["available_pcs"],
					)
				)

		# The SRE row being received IS the physical location of this material,
		# so the source warehouse is read straight off it — exactly what
		# `get_make_receive_entry_rows` shows the operator. This used to run a
		# multi-source resolver keyed on (item, batch, Sales Order); because one
		# Sales Order spans dozens of work orders that each reserve the same
		# batch in their own WIP warehouse, that resolver returned an arbitrary
		# sibling's warehouse (and would even adopt a Delivered reservation's),
		# issuing material the operation had never been given.
		resolved_warehouse = sre.warehouse

		# Inventory type / customer must correspond to the batch actually being
		# received — not the client payload. The receive dialog sends neither
		# field, so trusting the row would leave inventory_type empty and let
		# validate() default it to "Regular Stock", mismatching a Customer Goods
		# batch in the ledger. The Batch master is authoritative here, mirroring
		# the batch-selection convention (stock_entry.js) and repack.
		batch_inventory_type = None
		batch_customer = None
		if batch_no:
			batch_inventory_type, batch_customer = frappe.db.get_value(
				"Batch", batch_no, ["custom_inventory_type", "custom_customer"]
			) or (None, None)

		row_inventory_type = batch_inventory_type or row.get("inventory_type")
		row_customer = (
			batch_customer
			if row_inventory_type in ("Customer Goods", "Customer Stock")
			else row.get("customer")
		)

		row_t_warehouse = row.get("t_warehouse") or t_warehouse
		t_warehouse_parts = _receive_warehouse_parts(
			row, req_qty, row_t_warehouse, tolerance
		)
		validated_rows.append(
			{
				"item_code": sre.item_code,
				"qty": req_qty,
				"pcs": req_pcs,
				"batch_no": batch_no,
				"s_warehouse": resolved_warehouse,
				"t_warehouse": row_t_warehouse,
				"t_warehouse_parts": t_warehouse_parts,
				"inventory_type": row_inventory_type,
				"customer": row_customer,
			}
		)

		full = abs(req_qty - sre_remaining_qty) <= tolerance
		# `mop_data_present` lets the replacement-SRE block distinguish
		# "MOP Log shows 0g for this batch" (cap replacement to 0g) from
		# "MOP Log has no row for this (item, batch)" (no cap, fall back
		# to SRE-only). Without this signal the safe rule would shrink
		# every replacement to 0 in environments without MOP data.
		sre_actions.append(
			{
				"sre_name": sre.name,
				"batch_based": batch_based,
				"sb_row_name": sb_row.name if sb_row else None,
				"req_qty": req_qty,
				"sre_remaining_qty": sre_remaining_qty,
				"mop_available_qty": mop_available_qty,
				"mop_data_present": bool(ctx.get("mop_log_reference")),
				"full": full,
			}
		)

	# All the carats of a batch received <-> all its pcs received: part of each, or
	# all of both. Checked after every row is in, since the carats can arrive over
	# several rows. A count of 0 or below carries no pcs signal and stays
	# unchecked, as above.
	for (item_code, batch_no), asked in pcs_requested.items():
		if asked["count"] <= 0 or asked["carats"] <= tolerance:
			continue
		all_carats = asked["qty"] >= asked["carats"] - tolerance
		all_pcs = asked["pcs"] == asked["count"]
		if all_pcs and not all_carats:
			frappe.throw(
				_(
					"Rows {0} item {1} batch {2}: receiving all {3} pcs must receive "
					"all {4} ct (entered {5}). If the count is wrong, correct it first."
				).format(
					", ".join(asked["rows"]),
					item_code,
					batch_no,
					asked["count"],
					round(asked["carats"], precision),
					round(asked["qty"], precision),
				)
			)
		if all_carats and not all_pcs:
			frappe.throw(
				_(
					"Rows {0} item {1} batch {2}: receiving all {3} ct must receive "
					"all {4} pcs (entered {5}). If the count is wrong, correct it first."
				).format(
					", ".join(asked["rows"]),
					item_code,
					batch_no,
					round(asked["carats"], precision),
					asked["count"],
					asked["pcs"],
				)
			)

	# Each row now carries the warehouse of its OWN reservation, so the rows of
	# one receive can legitimately span warehouses. The header default only
	# means anything when they all agree; stamping row 0's warehouse on a mixed
	# receive would mislabel the entry (the per-row `s_warehouse` below is what
	# actually drives the ledger either way).
	source_warehouses = {vrow["s_warehouse"] for vrow in validated_rows}
	# Same rule for targets: rows normally share the call's target, but a row may
	# carry its own, and then the header is left blank.
	target_warehouses = {
		warehouse
		for vrow in validated_rows
		for warehouse, _qty in vrow["t_warehouse_parts"]
	}

	# Build the Stock Entry. All preceding validations succeeded.
	frappe.db.savepoint("make_receive_entry")
	try:
		se_doc = frappe.new_doc("Stock Entry")
		se_doc.update(
			{
				"stock_entry_type": stock_entry_type,
				"manufacturing_work_order": mo.manufacturing_work_order,
				"manufacturing_order": mo.manufacturing_order,
				"manufacturing_operation": mo.name,
				"department": mo.department,
				"to_warehouse": next(iter(target_warehouses))
				if len(target_warehouses) == 1
				else None,
				"from_warehouse": next(iter(source_warehouses))
				if len(source_warehouses) == 1
				else None,
			}
		)

		# Checked per row, not against the header: a mixed receive leaves the header
		# blank, and one bad row must still be caught. Per row, like ERPNext's own
		# check -- with per-row targets one row's target may be another row's source.
		clashing = sorted(
			{
				warehouse
				for vrow in validated_rows
				for warehouse, _qty in vrow["t_warehouse_parts"]
				if warehouse == vrow["s_warehouse"]
			}
		)
		if clashing:
			frappe.throw(
				_(
					"Source Warehouse and Target Warehouse cannot be the same ({0}). Please check the department's warehouse configuration."
				).format(", ".join(clashing))
			)

		if request_id:
			se_doc.custom_request_id = request_id

		for vrow in validated_rows:
			# One SE line per target part (one line unless the row was split). The
			# reservation was validated and is settled once for the whole row above;
			# only the landing is split. PCS ride on the first line.
			for index, (part_warehouse, part_qty) in enumerate(
				vrow["t_warehouse_parts"]
			):
				se_doc.append(
					"items",
					{
						"item_code": vrow["item_code"],
						"qty": part_qty,
						"pcs": vrow["pcs"] if index == 0 else 0,
						"use_serial_batch_fields": 1,
						"batch_no": vrow["batch_no"],
						"manufacturing_operation": mo.name,
						"s_warehouse": vrow["s_warehouse"],
						"t_warehouse": part_warehouse,
						"inventory_type": vrow["inventory_type"],
						"customer": vrow["customer"],
					},
				)

		# Preserve existing flag — load-bearing for downstream pcs handling.
		frappe.flags.update_pcs = True

		se_doc.save()

		# Post-submit SRE mutation. Full receive cancels; partial cancels and
		# recreates with remaining qty, preserving voucher_*, batch metadata.
		# Replacement qty is capped at the remaining MOP balance after the
		# receive (the safe rule): a reservation must never claim material
		# that MOP Log says is already lost/consumed. When the helper had no
		# MOP data, `mop_available_qty` falls back to `sre_remaining_qty`
		# which makes the cap silent and preserves the prior behavior.
		sre_outcomes = []
		for action in sre_actions:
			original = frappe.get_doc("Stock Reservation Entry", action["sre_name"])
			# A "full" receive against the SRE remaining cancels with no
			# replacement regardless of MOP balance — there is nothing left
			# to reserve.
			if action["full"] and not action["batch_based"]:
				original.cancel()
				sre_outcomes.append(
					{"old": action["sre_name"], "new": None, "action": "cancelled"}
				)
				continue

			if action["batch_based"]:
				# Recompute remaining batch rows: for the consumed batch the
				# replacement qty is min(SRE-remaining-after, MOP-remaining-after)
				# when MOP data is present; otherwise SRE-remaining-after
				# alone. Untouched batches keep their full SRE remaining
				# (their MOP balance is independent of the consumed batch).
				sb_remaining = []
				new_total = 0.0
				for sb in frappe.get_all(
					"Serial and Batch Entry",
					filters={"parent": original.name},
					fields=["name", "batch_no", "qty", "delivered_qty"],
				):
					if sb.name == action["sb_row_name"]:
						reserved_after = max(
							0.0,
							flt(sb.qty) - flt(sb.delivered_qty) - action["req_qty"],
						)
						if action.get("mop_data_present"):
							mop_after = max(
								0.0,
								flt(action["mop_available_qty"]) - action["req_qty"],
							)
							left = min(reserved_after, mop_after)
						else:
							left = reserved_after
					else:
						left = flt(sb.qty) - flt(sb.delivered_qty)
					if _is_positive_qty(left, tolerance):
						sb_remaining.append({"batch_no": sb.batch_no, "qty": left})
						new_total += left
				original.cancel()
				new_name = None
				if _is_positive_qty(new_total, tolerance):
					new_name = _build_replacement_sre(
						original, new_total, sb_remaining=sb_remaining
					)
				sre_outcomes.append(
					{
						"old": action["sre_name"],
						"new": new_name,
						"action": "recreated" if new_name else "cancelled",
					}
				)
			else:
				# Qty-based partial: cancel + recreate with the safe-rule cap.
				# When MOP data is present:
				#   replacement_qty = min(remaining_reserved_after_receive,
				#                          remaining_mop_after_receive)
				# When MOP data is absent (test envs / freshly-created MOPs):
				#   replacement_qty = remaining_reserved_after_receive
				reserved_after = max(
					0.0,
					flt(action["sre_remaining_qty"]) - flt(action["req_qty"]),
				)
				if action.get("mop_data_present"):
					mop_after = max(
						0.0,
						flt(action["mop_available_qty"]) - flt(action["req_qty"]),
					)
					remaining = min(reserved_after, mop_after)
				else:
					remaining = reserved_after
				original.cancel()
				new_name = None
				if _is_positive_qty(remaining, tolerance):
					new_name = _build_replacement_sre(original, remaining)
				sre_outcomes.append(
					{
						"old": action["sre_name"],
						"new": new_name,
						"action": "recreated" if new_name else "cancelled",
					}
				)
		se_doc.submit()
		frappe.db.release_savepoint("make_receive_entry")
	except Exception:
		frappe.db.rollback(save_point="make_receive_entry")
		raise

	return {
		"doctype": se_doc.doctype,
		"docname": se_doc.name,
		"request_id": request_id,
		"sre_actions": sre_outcomes,
		"idempotent": False,
	}


def _receive_warehouse_parts(row, req_qty, t_warehouse, tolerance):
	"""``[(warehouse, qty)]`` a receive row lands in.

	A row may carry ``t_warehouse_parts`` -- ``[(warehouse, qty)]`` -- to split its landing
	across several target warehouses (Create SNC returns borrowed gold to each store warehouse
	in exactly the qty its replacement was drawn from there). The parts must add up to the
	row's receive qty. Without parts the row lands whole in ``t_warehouse``, as always.
	"""
	parts = row.get("t_warehouse_parts")
	if not parts:
		return [(t_warehouse, req_qty)]

	precision = 3
	cleaned = []
	for part in parts:
		warehouse, qty = (
			(part.get("warehouse"), part.get("qty"))
			if isinstance(part, dict)
			else (part[0], part[1])
		)
		qty = flt(qty, precision)
		if not warehouse or qty <= 0:
			frappe.throw(
				_(
					"Row {0}: every target warehouse part needs a warehouse and a qty above 0."
				).format(row.get("idx") or "?")
			)
		cleaned.append((warehouse, qty))

	total = flt(sum(qty for _warehouse, qty in cleaned), precision)
	if abs(total - flt(req_qty, precision)) > tolerance:
		frappe.throw(
			_(
				"Row {0}: target warehouse parts add up to {1}, but the receive qty is {2}."
			).format(row.get("idx") or "?", total, flt(req_qty, precision))
		)
	return cleaned


@frappe.whitelist()
def get_make_scrap_entry_rows(manufacturing_operation):
	"""Auto-fill rows for the Receive Unused/Loose Material dialog.

	Mirrors Make Receive Entry exactly — same source (the SRE reservation warehouse) and
	same target (the department Raw Material warehouse), and the material is denoted the
	same way Make Receive Entry denotes its received material.
	"""
	return get_make_receive_entry_rows(manufacturing_operation)


@frappe.whitelist()
def create_scrap_wo_stock_entry(se_data, request_id=None):
	"""Receive Unused/Loose Material.

	The operation's unused material is received into the department Raw Material warehouse
	via the Make Receive machinery (SRE validation, MOP caps, idempotency, SRE
	cancel/recreate — same source/target allocation and item code as Make Receive Entry),
	then repacked onto its DEDICATED unused/loose item (``M-`` -> ``ML-``, ``F-`` -> ``FL-``,
	same purity and colour) under a NEW batch tagged
	``custom_batch_type = "Unused/Loose Material"``. Unused/Loose Material Refining
	fetches only those batches (get_scrap_items_balance), so ordinary department stock
	sharing the warehouse is never pulled into a refining entry.

	The item swap happens in the repack, not the receive: the receive SE has to stay on the
	reserved item code or the SRE cancel/recreate and the MOP Log deductions would no longer
	line up with what was issued.

	Every row's target is resolved BEFORE any stock moves, so an item-master gap makes this
	a clean no-op instead of a submit-then-unwind. The receive and the repack then run under
	one savepoint of their own: ``create_mr_wo_stock_entry`` releases its inner savepoint as
	soon as the receive is submitted, so without this outer one a throw from the repack could
	only be undone by the request handler's blanket rollback — leaving any non-HTTP caller
	with a submitted receive whose material was never tagged.
	"""
	if isinstance(se_data, str):
		se_data = json.loads(se_data)

	# The pre-flight reads the CLIENT's rows, so it must only gate a genuinely new
	# receive. On a replay (same request_id) create_mr_wo_stock_entry short-circuits to
	# the existing SE without looking at the payload at all, and this call exists purely
	# to re-run a repack that never landed. Validating a stale payload there could reject
	# a retry over SREs the receive no longer depends on — the repack does its own
	# resolution against the SE's ACTUAL rows and blocks there if a target is missing.
	if not _existing_receive_se(se_data.get("manufacturing_operation"), request_id):
		_refuse_customer_finding_batches(se_data)
		_preflight_unused_loose_targets(se_data)

	# Take both naming counters this action mints, the receive's and the Repack's, before
	# the receive cancels its reservations and locks its Bins. Left to the inserts, the
	# Repack's rule row came last, after MAT-STE- and the receive's Bins, while Employee IR,
	# Serial Number Creator and Product Certification take it first (rule row, then
	# MAT-STE-, then Bins). Opposite orders on the same rows can deadlock.
	mop = se_data.get("manufacturing_operation")
	if mop:
		from jewellery_erpnext.jewellery_erpnext.lock_order import (
			preallocate_series_for_docs,
			series_stubs,
		)

		preallocate_series_for_docs(
			*series_stubs(
				frappe.db.get_value("Manufacturing Operation", mop, "company"),
				"Material Receive (WORK ORDER)",
				"Repack",
			)
		)

	frappe.db.savepoint("receive_unused_loose")
	try:
		result = create_mr_wo_stock_entry(se_data, request_id=request_id)
		receive_se = result.get("docname") if isinstance(result, dict) else None
		if receive_se:
			# The receive SE creates MOP Log entries as a side effect of the on-submit hook.
			# This material comes OUT of the metal issued to the operation, so those deductions
			# MUST reduce the MOP/MWO balance exactly like a normal receive — the weight is no
			# longer work-in-progress. So the MOP Log rows are KEPT.
			#
			# Called even when the receive was idempotent: a replay whose repack never landed
			# self-heals here, and the repack has its own idempotency guard.
			_convert_received_scrap_to_scrap_batch(receive_se, request_id=request_id)
	except Exception:
		frappe.db.rollback(save_point="receive_unused_loose")
		raise
	frappe.db.release_savepoint("receive_unused_loose")
	return result


def _preflight_unused_loose_targets(se_data):
	"""Resolve every requested row's unused/loose target before any stock moves.

	Item codes are re-read from the Stock Reservation Entry rather than trusted from the
	client, exactly as ``create_mr_wo_stock_entry`` does.

	The row filter mirrors ``_convert_received_scrap_to_scrap_batch``: rows with no qty are
	ignored, and a source item that is not batch-tracked is skipped rather than blocked —
	the repack already msgprints those and they must not start hard-failing.
	"""
	sre_names = {
		row.get("stock_reservation_entry")
		for row in (se_data.get("receive_items") or [])
		if row.get("stock_reservation_entry") and flt(row.get("qty")) > 0
	}
	if not sre_names:
		return

	item_codes = set(
		frappe.db.get_all(
			"Stock Reservation Entry",
			filters={"name": ["in", list(sre_names)]},
			pluck="item_code",
		)
	)
	for item_code in sorted(item_codes):
		if not frappe.db.get_value("Item", item_code, "has_batch_no"):
			continue
		probe = _probe_unused_loose_item(item_code)
		if probe.status not in (UNUSED_OK, UNUSED_OUT_OF_SCOPE):
			frappe.throw(probe.message, title=probe.title)


def _refuse_customer_finding_batches(se_data):
	"""A customer's finding cannot be received back as unused/loose material.

	Findings the customer supplies (the subcontracting rows of a Hybrid order) stay the
	customer's: they are not taken back into unused/loose stock under any ownership. Every
	requested finding row is checked against the batch the receive would actually take -
	the reserved Serial and Batch Entry when there is one, as ``create_mr_wo_stock_entry``
	reads it - and the whole receive is refused, before any stock moves, if one is
	customer-owned. Metal and every other family are unaffected.
	"""
	from jewellery_erpnext.jewellery_erpnext.customization.utils.row_ownership import (
		resolve_batch_ownership,
	)

	rows = [
		row
		for row in (se_data.get("receive_items") or [])
		if row.get("stock_reservation_entry") and flt(row.get("qty")) > 0
	]
	if not rows:
		return

	sre_items = dict(
		frappe.get_all(
			"Stock Reservation Entry",
			filters={
				"name": ["in", list({row["stock_reservation_entry"] for row in rows})]
			},
			fields=["name", "item_code"],
			as_list=True,
		)
	)
	findings = {
		name
		for name, variant_of in frappe.get_all(
			"Item",
			filters={"name": ["in", list(set(sre_items.values()))]},
			fields=["name", "variant_of"],
			as_list=True,
		)
		if UNUSED_SOURCE_FAMILY.get(variant_of) == "finding"
	}
	if not findings:
		return

	blocked = []
	for row in rows:
		item_code = sre_items.get(row["stock_reservation_entry"])
		if item_code not in findings:
			continue
		batch_no = row.get("batch_no")
		if row.get("stock_reservation_entry_detail"):
			batch_no = (
				frappe.db.get_value(
					"Serial and Batch Entry",
					row["stock_reservation_entry_detail"],
					"batch_no",
				)
				or batch_no
			)
		inventory_type, customer = resolve_batch_ownership(
			frappe._dict(
				item_code=item_code,
				batch_no=batch_no,
				inventory_type=row.get("inventory_type"),
				customer=row.get("customer"),
			)
		)
		if inventory_type in ("Customer Goods", "Customer Stock"):
			blocked.append((item_code, batch_no, customer))

	if blocked:
		frappe.throw(
			_(
				"Customer findings cannot be received as unused/loose material:<br>{0}"
			).format(
				"<br>".join(
					_("{0} batch {1} belongs to customer {2}").format(
						frappe.bold(item_code),
						frappe.bold(batch_no or "-"),
						frappe.bold(customer),
					)
					for item_code, batch_no, customer in blocked
				)
			),
			title=_("Customer Finding"),
		)


#: Source item template -> the FAMILY whose unused/loose material template its returns
#: book onto. Metal and Finding only; every other template (D/G/O and the alloys) keeps
#: its own item code, exactly as before.
#:
#: Both item-code conventions in use are listed as SOURCE keys, because a site can mix
#: them: the live site's sources are ``M-``/``F-`` while its Unused/Loose Material items
#: may already use the descriptive names.
UNUSED_SOURCE_FAMILY = {
	"M": "metal",
	"Metal": "metal",
	"F": "finding",
	"Finding": "finding",
}

#: Family -> candidate target templates, most specific FIRST. The descriptive template is
#: the one an operator creates deliberately for this purpose; the short code is the legacy
#: LOSS template (Variant Loss Table maps M->ML, F->FL) that doubles as the unused/loose
#: target on sites that never created a dedicated one. A candidate is skipped unless it is
#: a real template WITH at least one live variant, so a half-provisioned descriptive
#: template does not black-hole every receive.
UNUSED_TARGET_TEMPLATES = {
	"metal": ("Metal Unused/Loose Material", "ML"),
	"finding": ("Finding Unused/Loose Material", "FL"),
}

#: Family -> the name the operator knows this material by. Derived from the FAMILY and not
#: from the resolved template, so the message reads "Metal Unused/Loose Material item is
#: not there" even on a site whose template is literally called "ML".
UNUSED_FAMILY_LABEL = {
	"metal": "Metal Unused/Loose Material",
	"finding": "Finding Unused/Loose Material",
}

#: Attribute names carrying the purity. "Purity" is a legacy alias still present on some
#: items — RefiningEntry._compute_item_purity accepts both, so mirror it here.
_PURITY_ATTRIBUTES = ("Metal Purity", "Purity")
_COLOUR_ATTRIBUTE = "Metal Colour"

#: Probe outcomes. Only OK and OUT_OF_SCOPE let a receive proceed.
UNUSED_OK = "OK"
UNUSED_OUT_OF_SCOPE = "OUT_OF_SCOPE"
UNUSED_NO_TEMPLATE = "NO_TEMPLATE"
UNUSED_HALF_CONFIGURED = "HALF_CONFIGURED"
UNUSED_NO_MATCH = "NO_MATCH"
UNUSED_NARROWED_TO_NONE = "NARROWED_TO_NONE"
UNUSED_AMBIGUOUS = "AMBIGUOUS"
UNUSED_NOT_BATCH_TRACKED = "NOT_BATCH_TRACKED"
UNUSED_UOM_MISMATCH = "UOM_MISMATCH"
UNUSED_SERIAL_TRACKED = "SERIAL_TRACKED"


#: How many candidate item codes to name before summarising. The legacy FL template can
#: match 59 variants on purity+colour alone; a dialog listing all of them is unreadable.
_UNUSED_MAX_LISTED = 8


def _format_item_list(item_codes, limit=_UNUSED_MAX_LISTED):
	"""``"a, b, c and 56 more"`` — enough to recognise, short enough to read."""
	item_codes = list(item_codes)
	if len(item_codes) <= limit:
		return ", ".join(item_codes)
	return _("{0} and {1} more").format(
		", ".join(item_codes[:limit]), len(item_codes) - limit
	)


def _item_attributes(item_code):
	"""``{attribute: value}`` for every Item Variant Attribute row of ``item_code``.

	The metal attributes live ONLY in ``Item Variant Attribute`` — there are no
	``custom_metal_*`` fields on Item anywhere in the bench."""
	rows = frappe.db.get_all(
		"Item Variant Attribute",
		filters={"parent": item_code},
		fields=["attribute", "attribute_value"],
	)
	return {r.attribute: r.attribute_value for r in rows if r.attribute_value}


def _item_metal_attributes(item_code):
	"""``(purity, colour)`` off the item's Item Variant Attribute rows, or ``(None, None)``."""
	values = _item_attributes(item_code)
	purity = next((values[a] for a in _PURITY_ATTRIBUTES if values.get(a)), None)
	return purity, values.get(_COLOUR_ATTRIBUTE)


def _unused_target_template(family):
	"""THE unused/loose template for ``family`` — descriptive convention preferred.

	A candidate qualifies as soon as the Item exists, is a template (``has_variants``) and
	is not disabled. The site's convention is decided by which template EXISTS, so the
	descriptive one wins the moment it is created; the short code (``ML``/``FL``) serves
	only sites that never created a dedicated one.

	Exactly ONE template is returned and resolution searches only that one — there is no
	per-item fallthrough. If the chosen template has no variant at the source's purity and
	colour, the receive is BLOCKED. Falling back to the other convention would silently
	book the material onto the legacy loss item and hide a missing (or deliberately
	disabled) item master entry, which is exactly what this feature exists to prevent."""
	for template in UNUSED_TARGET_TEMPLATES.get(family) or ():
		meta = frappe.db.get_value(
			"Item", template, ["has_variants", "disabled"], as_dict=True
		)
		if meta and meta.has_variants and not meta.disabled:
			return template
	return None


def _unused_candidates(target_template, purity, colour):
	"""Live variants of ``target_template`` matching BOTH purity and colour.

	Purity and colour are the whole match key, as specified. ``attribute_value`` is
	free-text Data, so the comparison is left to SQL (collation-tolerant) rather than
	being done in Python."""
	ItemDoc = frappe.qb.DocType("Item")
	Attr = frappe.qb.DocType("Item Variant Attribute")
	purity_attr = (
		frappe.qb.from_(Attr)
		.select(Attr.parent)
		.where(
			Attr.attribute.isin(list(_PURITY_ATTRIBUTES))
			& (Attr.attribute_value == purity)
		)
	)
	colour_attr = (
		frappe.qb.from_(Attr)
		.select(Attr.parent)
		.where((Attr.attribute == _COLOUR_ATTRIBUTE) & (Attr.attribute_value == colour))
	)
	return (
		frappe.qb.from_(ItemDoc)
		.select(ItemDoc.name)
		.where(
			(ItemDoc.variant_of == target_template)
			& (ItemDoc.disabled == 0)
			& ItemDoc.name.isin(purity_attr)
			& ItemDoc.name.isin(colour_attr)
		)
		.orderby(ItemDoc.name)
		.run(pluck=True)
	)


def _template_attribute_names(template):
	"""Attribute names the template DECLARES, so narrowing never asks for one it lacks."""
	return set(
		frappe.db.get_all(
			"Item Variant Attribute", filters={"parent": template}, pluck="attribute"
		)
	)


def _narrow_unused_candidates(candidates, source_attributes, target_template):
	"""Candidates that ALSO match every other attribute BOTH sides carry.

	Only ever called when purity+colour matched more than one variant — a state that is a
	hard error otherwise, which is what makes this monotone: it can turn a throw into a
	resolution or a better-worded throw, never change a match that already succeeds.

	The legacy ``FL`` template carries the full finding attribute set (Finding Category /
	Sub-Category / Size), so dozens of its variants share a purity+colour pair; narrowing
	picks the one that is actually the same finding.

	Only attributes the TARGET TEMPLATE declares are used. A template keyed on purity and
	colour alone therefore has nothing to narrow with, and the caller reports a plain
	ambiguity ("disable the duplicates") instead of a misleading "create the exact
	counterpart" — the twin it would be asking for cannot exist under that template.

	The test is EXACT, never a best-guess score: a surviving candidate carries the same
	value for every narrowed attribute. Booking a clasp's gold onto a jump-ring code would
	be invisible, so a near miss is dropped rather than preferred."""
	shared = _template_attribute_names(target_template)
	narrow_on = {
		attribute: value
		for attribute, value in source_attributes.items()
		if attribute not in _PURITY_ATTRIBUTES
		and attribute != _COLOUR_ATTRIBUTE
		and attribute in shared
	}
	if not narrow_on:
		return candidates, narrow_on

	rows = frappe.db.get_all(
		"Item Variant Attribute",
		filters={"parent": ["in", candidates], "attribute": ["in", list(narrow_on)]},
		fields=["parent", "attribute", "attribute_value"],
	)
	found = {}
	for row in rows:
		found.setdefault(row.parent, {})[row.attribute] = row.attribute_value

	narrowed = [
		candidate for candidate in candidates if found.get(candidate, {}) == narrow_on
	]
	return narrowed, narrow_on


def _probe_unused_loose_item(item_code):
	"""Classify ``item_code``'s unused/loose target WITHOUT throwing.

	Returns a dict carrying ``status`` (one of the ``UNUSED_*`` constants), the resolved
	``target`` when there is one, and a ready-to-show ``message``/``title``. The resolver,
	the pre-flight and the audit report all go through here, so what the audit lists and
	what the button blocks on can never drift apart."""
	result = frappe._dict(
		item_code=item_code,
		status=UNUSED_OUT_OF_SCOPE,
		target=None,
		family=None,
		template=None,
		purity=None,
		colour=None,
		candidates=[],
		narrowed_on={},
		title=None,
		message=None,
	)

	source = frappe.db.get_value(
		"Item", item_code, ["variant_of", "stock_uom"], as_dict=True
	)
	family = UNUSED_SOURCE_FAMILY.get(source and source.variant_of)
	if not family:
		# Diamonds, gemstones, "other" — no unused/loose counterpart by design.
		return result
	result.family = family
	label = UNUSED_FAMILY_LABEL[family]

	purity, colour = _item_metal_attributes(item_code)
	result.purity, result.colour = purity, colour
	if not purity and not colour:
		# An alloy (M-AL, M-394, M-Genia-221): nothing to match on at all, and those
		# receives work today. Out of scope, as before.
		return result

	def block(status, message, title=None):
		result.status = status
		result.title = title or _("{0} item is not there").format(label)
		result.message = message
		return result

	if not purity or not colour:
		return block(
			UNUSED_HALF_CONFIGURED,
			_(
				"{0} has {1} but no {2}, so its Unused/Loose Material item cannot be "
				"resolved. Set both Metal Purity and Metal Colour on the item, or clear "
				"both if it is an alloy that should keep its own item code."
			).format(
				frappe.bold(item_code),
				_("Metal Purity") if purity else _("Metal Colour"),
				_("Metal Colour") if purity else _("Metal Purity"),
			),
			title=_("{0} item cannot be resolved").format(label),
		)

	template = _unused_target_template(family)
	result.template = template
	if not template:
		return block(
			UNUSED_NO_TEMPLATE,
			_(
				"This site has no {0} item template. Expected one of: <b>{1}</b>. Create "
				"the template and its variants before receiving."
			).format(label, ", ".join(UNUSED_TARGET_TEMPLATES[family])),
		)

	# One template, no fallthrough. A missing or disabled variant under it BLOCKS rather
	# than quietly resolving under the other convention.
	candidates = _unused_candidates(template, purity, colour)
	result.candidates = candidates

	if len(candidates) > 1:
		narrowed, narrow_on = _narrow_unused_candidates(
			candidates, _item_attributes(item_code), template
		)
		result.narrowed_on = narrow_on
		if not narrow_on:
			return block(
				UNUSED_AMBIGUOUS,
				_(
					"{0} matches more than one {1} item of template <b>{2}</b> with Metal "
					"Purity <b>{3}</b> and Metal Colour <b>{4}</b>: {5}. Please disable the "
					"ones that should not be used."
				).format(
					frappe.bold(item_code),
					label,
					template,
					purity,
					colour,
					frappe.bold(_format_item_list(candidates)),
				),
				title=_("More than one {0} item matches").format(label),
			)
		if not narrowed:
			return block(
				UNUSED_NARROWED_TO_NONE,
				_(
					"No {0} item matches {1} exactly. {2} item(s) of template <b>{3}</b> "
					"share Metal Purity <b>{4}</b> and Metal Colour <b>{5}</b> ({6}), but "
					"none of them also match {7}. Create the exact counterpart, or disable "
					"all but one of the near matches."
				).format(
					label,
					frappe.bold(item_code),
					len(candidates),
					template,
					purity,
					colour,
					_format_item_list(candidates),
					", ".join(f"{k} {v}" for k, v in sorted(narrow_on.items())),
				),
			)
		if len(narrowed) > 1:
			return block(
				UNUSED_AMBIGUOUS,
				_(
					"{0} matches more than one {1} item of template <b>{2}</b>, even after "
					"matching {3}: {4}. Please disable the ones that should not be used."
				).format(
					frappe.bold(item_code),
					label,
					template,
					", ".join(f"{k} {v}" for k, v in sorted(narrow_on.items())),
					frappe.bold(_format_item_list(narrowed)),
				),
				title=_("More than one {0} item matches").format(label),
			)
		candidates = narrowed
		result.candidates = narrowed

	if not candidates:
		return block(
			UNUSED_NO_MATCH,
			_(
				"{0} (Metal Purity <b>{1}</b>, Metal Colour <b>{2}</b>) has no {3} "
				"counterpart. Create an enabled variant of template <b>{4}</b> with that "
				"purity and colour and <b>Has Batch No</b> enabled, then receive again."
			).format(frappe.bold(item_code), purity, colour, label, template),
		)

	target = candidates[0]
	result.target = target
	target_meta = frappe.db.get_value(
		"Item", target, ["has_batch_no", "has_serial_no", "stock_uom"], as_dict=True
	)

	if not target_meta.has_batch_no:
		# The material would be produced onto an untagged item and would never be
		# fetchable for refining. Skipping would lose it silently.
		return block(
			UNUSED_NOT_BATCH_TRACKED,
			_(
				"{0} is the Unused/Loose Material item for {1} (Metal Purity <b>{2}</b>, "
				"Metal Colour <b>{3}</b>), but <b>Has Batch No</b> is off, so the received "
				"material cannot be tagged for refining. Enable Has Batch No on {0}, then "
				"receive again."
			).format(frappe.bold(target), frappe.bold(item_code), purity, colour),
			title=_("{0} item is not usable").format(label),
		)

	if target_meta.has_serial_no:
		# The repack rows carry a batch and no serials; a serial-tracked target would
		# fail deep inside Stock Entry submit with an opaque message.
		return block(
			UNUSED_SERIAL_TRACKED,
			_(
				"{0} is the Unused/Loose Material item for {1}, but it is serial-tracked. "
				"Unused/Loose Material is received by weight under a batch, so the target "
				"item must not have Has Serial No enabled."
			).format(frappe.bold(target), frappe.bold(item_code)),
			title=_("{0} item is not usable").format(label),
		)

	if (target_meta.stock_uom or "") != (source.stock_uom or ""):
		# The repack copies the received qty verbatim onto the produce row, so a
		# different unit would silently book grams as something else.
		return block(
			UNUSED_UOM_MISMATCH,
			_(
				"{0} is stocked in <b>{1}</b> but its Unused/Loose Material item {2} is "
				"stocked in <b>{3}</b>. The received quantity cannot be booked across two "
				"units — set both items to the same Default Unit of Measure."
			).format(
				frappe.bold(item_code),
				source.stock_uom,
				frappe.bold(target),
				target_meta.stock_uom,
			),
			title=_("{0} item is not usable").format(label),
		)

	result.status = UNUSED_OK
	return result


def _resolve_unused_loose_item(item_code):
	"""The unused/loose item ``item_code``'s returns should be booked onto, or ``None``.

	Material a karigar did not consume is received back onto a DEDICATED item carrying the
	SAME purity and colour as the item it came from — a variant of the ``Metal Unused/Loose
	Material`` / ``Finding Unused/Loose Material`` template, or of the legacy ``ML``/``FL``
	template on a site that never created the descriptive one. The target is resolved from
	the template plus the source item's own attributes, so nothing is hardcoded to a
	particular site's item master.

	Returns ``None`` (meaning "leave this row on its own item code") only when the row is
	genuinely out of scope: a template with no mapping (D/G/O), or an item carrying NEITHER
	purity nor colour — the alloys (``M-AL``, ``M-394``, ``M-Genia-221``). An alloy has
	nothing to match on by design; those receives work today and must not start failing.

	Throws when the row IS in scope but the target cannot be pinned down or cannot hold the
	material. All of those are item-master problems a human has to resolve; guessing would
	silently book the metal onto the wrong purity.

	Note on gk.site: the pure loss item ``ML-G-24KT-99.9-Y`` is also the legitimate target
	for unused 24KT-Yellow metal. That overlap is intentional — 24KT unused metal IS 24KT
	metal, and ``Batch.custom_batch_type`` is what separates the two populations for
	``RefiningEntry.get_scrap_items_balance``."""
	probe = _probe_unused_loose_item(item_code)
	if probe.status in (UNUSED_OK, UNUSED_OUT_OF_SCOPE):
		return probe.target
	frappe.throw(probe.message, title=probe.title)


def _create_scrap_batch(
	item_code,
	employee=None,
	company=None,
	inventory_type=None,
	customer=None,
	sources=None,
):
	"""Create a new batch of ``item_code`` tagged custom_batch_type = 'Unused/Loose Material'.

	``sources`` is the ``[(batch_no, qty)]`` this material was repacked from; its Batch Rate /
	Alloy Rate carry onto the new batch. Needed for the same reason the fields below are stamped
	explicitly -- a hand-built batch has no ``custom_voucher_detail_no``, so the rate stamper in
	``customization/batch/doc_events/utils`` can never resolve a source row for it. Without this
	every Unused/Loose Material batch is created at rate 0.

	``employee`` stamps Batch.custom_employee so it can be fetched employee-wise in
	Unused/Loose Material Refining. The batch is created directly (before any Stock Entry
	links it), so the usual SE->batch employee copy never runs; stamp it explicitly here
	from the operation's employee. ``company`` and the ownership pair are stamped for the
	same reason — nothing else will fill them in for an auto-created repack.

	Returns None for non-batch items (they cannot carry the Scrap marker)."""
	if not frappe.db.get_value("Item", item_code, "has_batch_no"):
		return None
	batch = frappe.new_doc("Batch")
	batch.item = item_code
	batch.custom_batch_type = BATCH_TYPE_UNUSED
	if employee:
		batch.custom_employee = employee
	if company:
		# get_batch_company_abbr falls back to the SESSION user's default company and
		# throws when none resolves, so the batch id would carry the wrong abbreviation
		# on a multi-company site (and fail outright in a background job). Stamp the
		# operation's own company, as RefiningEntry._auto_create_batch does.
		batch.custom_company = company
	if inventory_type:
		# Material issued from a customer's batch and returned unused is still that
		# customer's. The repack is auto_created, so CustomStockEntry.update_batches
		# skips the generic batch->row ownership backfill and doc_events/stock_entry
		# would default the rows to "Regular Stock" — carry it explicitly.
		batch.custom_inventory_type = inventory_type
		batch.custom_customer = customer
	# Set batch_type before insert so it persists whether the item auto-names the
	# batch (batch_number_series) or we generate an id below.
	if not frappe.db.get_value("Item", item_code, "batch_number_series"):
		ts = get_datetime().strftime("%y%m%d%H%M%S")
		batch.batch_id = f"{item_code}-SCRAP-{ts}-{frappe.generate_hash(length=4)}"
	carry_rates_from_source_batches(batch, sources)
	batch.insert(ignore_permissions=True)
	return batch.name


def _unused_row_ownership(row, target_item):
	"""``(source_ownership, target_ownership)``, each an ``(inventory_type, customer)``.

	The two sides are resolved SEPARATELY and are not always equal.

	The **source** side comes from the consumed batch through the app's single source of
	truth (``resolve_batch_ownership``) and is what the consume row must carry. Stock is
	deducted along the ``inventory_type`` dimension, and this Stock Entry is
	``auto_created`` — so ``CustomStockEntry.update_batches`` skips the usual batch->row
	backfill and whatever is stamped here is what reaches the Stock Ledger Entry. Consuming
	a Customer Goods batch under "Regular Stock" would deduct the wrong dimension.

	The **target** side is the same ownership, EXCEPT that it downgrades to Regular Stock
	when the target item is not allowed to hold customer goods. The target is a different
	item from the source, so the source carrying that flag guarantees nothing, and minting
	a Customer Goods batch for an item without it hard-fails in
	``Batch.update_inventory_dimentions``. That downgrade is a real change of ownership and
	is announced, not silent."""
	from jewellery_erpnext.jewellery_erpnext.customization.utils.row_ownership import (
		resolve_batch_ownership,
	)

	inventory_type, customer = resolve_batch_ownership(row)
	source = (inventory_type, customer)
	if inventory_type not in ("Customer Goods", "Customer Stock"):
		return source, source
	if not can_be_customer_goods(target_item):
		frappe.msgprint(
			_(
				"{0} cannot hold customer goods, so the unused/loose material received "
				"from {1} is booked as Regular Stock. Enable {2} on {0} to retain the "
				"customer's ownership."
			).format(
				frappe.bold(target_item),
				frappe.bold(row.item_code),
				frappe.bold(_(CUSTOMER_GOODS_FLAG_LABEL)),
			),
			indicator="orange",
			alert=True,
		)
		return source, ("Regular Stock", None)
	return source, source


def _convert_received_scrap_to_scrap_batch(receive_se_name, request_id=None):
	"""Repack the just-received material onto its unused/loose item and a tagged batch.

	Same warehouse and same qty; the batch ALWAYS changes (to a fresh one tagged
	``custom_batch_type = "Unused/Loose Material"``) and the item code changes too whenever
	``_resolve_unused_loose_item`` maps it — metal becomes the matching Metal Unused/Loose
	Material variant and findings the matching Finding Unused/Loose Material variant, at the
	same purity and colour. Rows with no mapping (D/G/O, alloys) keep their own item code and
	are isolated by the batch tag alone, as before."""
	se = frappe.get_doc("Stock Entry", receive_se_name)
	if cint(se.docstatus) != 1:
		return

	base_id = (request_id or receive_se_name)[:30]
	scrap_request_id = f"{base_id}-scrap"
	# Idempotent: the receive is idempotent by request_id, so its scrap repack must
	# be too — never double-convert the same received material. Both keys are checked:
	# the request-derived one is what a first pass writes, and the SE-derived one covers
	# a replay that reached us with a different request_id for the same receive.
	# custom_request_id is Data(36), so "-scrap" must stay within the 30-char prefix.
	fallback_request_id = f"{receive_se_name[:30]}-scrap"
	if frappe.db.exists(
		"Stock Entry",
		{
			"custom_request_id": ["in", list({scrap_request_id, fallback_request_id})],
			"docstatus": ["!=", 2],
		},
	):
		return

	rows = []
	skipped_non_batch = set()
	for item in se.items:
		if not flt(item.qty) or not item.t_warehouse:
			continue
		if not frappe.db.get_value("Item", item.item_code, "has_batch_no"):
			skipped_non_batch.add(item.item_code)
			continue
		rows.append(item)

	if not rows:
		if skipped_non_batch:
			frappe.msgprint(
				_(
					"Received unused/loose material for non-batch item(s) {0} could not "
					"be tagged and will not be available for Unused/Loose Material Refining."
				).format(", ".join(sorted(skipped_non_batch))),
				indicator="orange",
				alert=True,
			)
		return

	repack = frappe.new_doc("Stock Entry")
	repack.stock_entry_type = "Repack"
	repack.purpose = "Repack"
	repack.company = se.company
	repack.auto_created = 1
	repack.custom_request_id = scrap_request_id
	op_employee = None
	if getattr(se, "manufacturing_operation", None):
		repack.manufacturing_operation = se.manufacturing_operation
		# The operation's karigar is the employee responsible for this material; stamp it
		# on the minted batches so the refining fetch can be scoped employee-wise.
		op_employee = frappe.db.get_value(
			"Manufacturing Operation", se.manufacturing_operation, "employee"
		)
	repack.remarks = _("Unused/Loose Material batch conversion for {0}").format(
		receive_se_name
	)

	for item in rows:
		target_item = _resolve_unused_loose_item(item.item_code) or item.item_code
		(src_type, src_customer), (out_type, out_customer) = _unused_row_ownership(
			item, target_item
		)
		new_batch = _create_scrap_batch(
			target_item,
			employee=op_employee,
			company=se.company,
			inventory_type=out_type,
			customer=out_customer,
			sources=[(item.batch_no, item.qty)],
		)
		if not new_batch:
			if target_item != item.item_code:
				# Unreachable: _probe_unused_loose_item blocks a non-batch-tracked target
				# before any stock moves. Kept so a future edit cannot quietly start
				# producing material onto an untagged, unfetchable item.
				frappe.throw(
					_(
						"Unused/Loose Material item {0} is not batch-tracked, so the "
						"material received from {1} cannot be tagged for refining. Please "
						"enable Has Batch No on {0}."
					).format(frappe.bold(target_item), frappe.bold(item.item_code))
				)
			continue
		# Fetch valuation rate so the finished-good row has a valid basic_rate
		# when set_basic_rate_manually is enabled (required by ERPNext when
		# multiple finished goods exist in a single Repack entry). Source and target
		# share a purity, so the same rate conserves value and the Repack posts no
		# Stock Adjustment.
		val_rate = flt(item.valuation_rate or item.basic_rate or 0)
		# Consume the received material from its current (ordinary) batch...
		repack.append(
			"items",
			{
				"item_code": item.item_code,
				"qty": item.qty,
				"uom": item.uom or "Gram",
				"s_warehouse": item.t_warehouse,
				"batch_no": item.batch_no,
				"use_serial_batch_fields": 1,
				"is_finished_item": 0,
				"set_basic_rate_manually": 1,
				"basic_rate": val_rate,
				# The consumed batch's OWN dimension — stock is deducted along it.
				"inventory_type": src_type,
				"customer": src_customer,
			},
		)
		# ...and produce the same qty onto the unused/loose item under the tagged batch.
		# The target's stock_uom is pinned equal to the source's by the probe, so the
		# received qty carries across without a unit conversion.
		repack.append(
			"items",
			{
				"item_code": target_item,
				"qty": item.qty,
				"uom": frappe.db.get_value("Item", target_item, "stock_uom")
				or item.uom
				or "Gram",
				"t_warehouse": item.t_warehouse,
				"batch_no": new_batch,
				"use_serial_batch_fields": 1,
				"is_finished_item": 1,
				"set_basic_rate_manually": 1,
				"basic_rate": val_rate,
				# Matches the minted batch: the source's ownership, downgraded to Regular
				# Stock only when the target item cannot hold customer goods.
				"inventory_type": out_type,
				"customer": out_customer,
			},
		)

	if not repack.items:
		return

	repack.insert(ignore_permissions=True)
	repack.submit()

	if skipped_non_batch:
		frappe.msgprint(
			_(
				"Received unused/loose material for non-batch item(s) {0} could not "
				"be tagged and will not be available for Unused/Loose Material Refining."
			).format(", ".join(sorted(skipped_non_batch))),
			indicator="orange",
			alert=True,
		)


def update_new_mop_wtg(
	self,
	employee_ir_doc=None,
	employee_ir_operation_row=None,
	from_warehouse=None,
	to_warehouse=None,
):
	"""Initialise the new Manufacturing Operation's ``flow_index = 0``
	baseline rows. When Employee IR Receive context is supplied, the same
	clone loop subtracts the loss for each ``(item, batch)`` directly from
	the cloned baseline — **one** MOP Log row per item/batch, already
	reduced by loss. No separate post-pass loss writer.

	Behavioural rules:
	  * D/G qty stays in carats; ``MOPLog.validate`` does the carat→gram
	    conversion when writing ``diamond_wt_in_gram`` /
	    ``gemstone_wt_in_gram`` on the Manufacturing Operation. We do not
	    multiply by 0.2 here.
	  * D/G PCS reduces by ``loss_pcs``. M/F/O PCS is left as the cloned
	    baseline (``loss_pcs`` is forced to 0 for non-D/G prefixes).
	  * A loss key with NO matching baseline row on the previous MOP is
	    silently SKIPPED, not thrown on — the orphan-loss throw was
	    removed for good in 73dbe941. ``create_loss_stock_entries`` still
	    posts the Process Loss Stock Entry for that key, so an orphan loss
	    moves stock without reducing any MOP Log tier. Detect it with
	    ``mop_lineage_audit.audit_mop_balance_drift``; do not re-add the
	    throw here without also gating the Stock Entry.
	  * Throws when ``loss_qty`` would make the cloned batch balance WORSE
	    than the one it INHERITED — i.e. drive a healthy balance below
	    zero, or push an already-negative inherited balance further down
	    (both within precision-3 tolerance). The floor is a DELTA, not an
	    absolute: a baseline that arrives negative is corruption from an
	    earlier operation, a loss of 0.0 cannot have caused it, and
	    blocking the receive would neither fix nor reveal it.
	  * Idempotent on ``get_last_mop_index(self.name) is None`` — runs
	    once per new operation.

	Caller contract: pass ``employee_ir_doc`` and
	``employee_ir_operation_row`` to apply loss. Do not call any other
	"new MOP loss" writer separately.
	"""
	if not (self.previous_mop and (not self.gross_wt)):
		return
	if get_last_mop_index(self.name) is not None:
		return

	# Build (item, batch) → loss bucket map filtered to this Receive row.
	#
	# Keyed on the Employee IR row's OWN labels (operation, work order), never on a MOP Log
	# stamp: book_metal_loss copies both from the operation row into employee_loss_details,
	# and manual loss rows are booked against an operation row's pair. Stamping the new rows
	# with this operation's own work order (below) therefore does not change which loss is
	# applied, and once the IR row's work order is checked against its operation the
	# work-order half of the key is redundant. (A manual loss row pairing an operation with a
	# DIFFERENT row's work order matches neither row and is not applied here, while its
	# Process Loss entry still posts -- that pair has to be refused where the IR rows are.)
	loss_map: dict = {}
	if employee_ir_doc is not None and employee_ir_operation_row is not None:
		full_loss_map = get_employee_ir_loss_map(employee_ir_doc) or {}
		src_mop = employee_ir_operation_row.manufacturing_operation
		src_mwo = employee_ir_operation_row.manufacturing_work_order
		for key, bucket in full_loss_map.items():
			mop, mwo, item_code, batch_no = key
			if mop == src_mop and mwo == src_mwo:
				loss_map[(item_code, batch_no)] = bucket

	tolerance = _float_tolerance()

	mop_logs = get_current_mop_balance_rows(
		self.previous_mop,
		exclude_voucher_no=employee_ir_doc.name if employee_ir_doc else None,
	)

	# First pass: validate each (item, batch) against its own loss bucket and work
	# out the batch-tier balance. Nothing is written until every row has passed, so
	# a throw below leaves no half-built baseline behind.
	prepared = []
	# Inherited-anomaly findings, reported once AFTER the write pass so a throw
	# below can never emit a half-true notice.
	negative_baselines: list = []
	for log in mop_logs:
		key = (log.item_code, log.batch_no)
		loss_bucket = loss_map.get(key)

		# Loss qty in the item's stock UOM (carats for D/G, grams for
		# M/F/O). Loss PCS only meaningful for D/G — force-zero elsewhere.
		loss_qty = flt(loss_bucket.get("loss_qty"), 3) if loss_bucket else 0.0
		raw_loss_pcs = cint(loss_bucket.get("loss_pcs") or 0) if loss_bucket else 0
		first_char = (log.item_code or "")[0] if log.item_code else ""
		loss_pcs = raw_loss_pcs if first_char in ("D", "G") else 0

		# The floor is a DELTA, not an absolute zero.
		# ``qty_after_transaction_batch_based`` is inherited verbatim from the
		# previous operation and can already BE negative: a Material Receive
		# capped MWO-wide but posted per-MOP, a receive row whose batch_no
		# differs from the transfer it answers, an FG-MWO seed row admitted by
		# ``HAVING SUM(qty_change) > 0 OR SUM(pcs_change) > 0``, a refining pass
		# that skips a negative row instead of clearing it. That is real
		# corruption -- and it is not this Employee IR's doing. Comparing
		# ``baseline - loss`` against a hard zero made a receive that books NO
		# loss at all (empty loss_map, loss_qty 0.0) die with "0.0 exceeds the
		# available balance (-0.28)", which is unanswerable on the shop floor:
		# nothing the operator can change alters the inherited number.
		#
		# What must still be refused is this receive's loss making the balance
		# WORSE: a healthy row may not be driven below zero, and a negative row
		# may not be driven further down.
		#
		# The shortfall is ROUNDED before the comparison. All three operands are
		# already flt(x, 3), so an unrounded ``new < floor - tolerance`` is
		# decided by 1 ulp of the binary difference and disagrees with the
		# intended rule for ~21% of milligram baselines. Rounding first makes
		# baseline >= 0 byte-identical to the guard this replaces (qty_floor is
		# 0.0, so flt(new - 0.0, 3) is new) and reduces baseline < 0 to the exact
		# rule ``loss_qty > tolerance``.
		baseline_qty_batch = flt(log.qty_after_transaction_batch_based, 3)
		new_qty_batch = flt(baseline_qty_batch - loss_qty, 3)
		baseline_is_negative = baseline_qty_batch < -tolerance
		qty_floor = baseline_qty_batch if baseline_is_negative else 0.0
		if flt(new_qty_batch - qty_floor, 3) < -tolerance:
			if baseline_is_negative:
				qty_msg = _(
					"Loss for Item {0}, Batch {1}, Manufacturing Operation "
					"{2}, Manufacturing Work Order {3} ({4}) would push an "
					"already negative inherited balance ({5}) further down to "
					"{6}. That balance is a ledger anomaly carried forward from "
					"an earlier operation, not an error in the loss you booked. "
					"Remove the loss row for this batch to submit, and send the "
					"Operation / Item / Batch above to Central for "
					"reconciliation."
				).format(
					log.item_code,
					log.batch_no,
					self.previous_mop,
					log.manufacturing_work_order,
					loss_qty,
					baseline_qty_batch,
					new_qty_batch,
				)
			else:
				qty_msg = _(
					"Loss for Item {0}, Batch {1}, Manufacturing Operation "
					"{2}, Manufacturing Work Order {3} ({4}) exceeds the "
					"available balance ({5}) on the new operation baseline. "
					"Review the Employee IR loss details before submit."
				).format(
					log.item_code,
					log.batch_no,
					self.previous_mop,
					log.manufacturing_work_order,
					loss_qty,
					baseline_qty_batch,
				)
			frappe.throw(qty_msg)

		# Same delta rule. PCS is an Int column on both tiers, so the arithmetic
		# is exact and carries no tolerance term -- adding one would invent a
		# fractional-piece concept the tier does not have.
		baseline_pcs_batch = cint(log.pcs_after_transaction_batch_based or 0)
		new_pcs_batch = baseline_pcs_batch - loss_pcs
		pcs_floor = min(0, baseline_pcs_batch)
		if new_pcs_batch < pcs_floor:
			if baseline_pcs_batch < 0:
				pcs_msg = _(
					"Loss PCS for Item {0}, Batch {1} ({2}) would push an "
					"already negative inherited PCS balance ({3}) further down "
					"to {4}. Correct that balance on Manufacturing Operation "
					"{5} before booking more loss against it."
				).format(
					log.item_code,
					log.batch_no,
					loss_pcs,
					baseline_pcs_batch,
					new_pcs_batch,
					self.previous_mop,
				)
			else:
				pcs_msg = _(
					"Loss PCS for Item {0}, Batch {1} ({2}) exceeds the "
					"available PCS ({3}) on the new operation baseline."
				).format(log.item_code, log.batch_no, loss_pcs, baseline_pcs_batch)
			frappe.throw(pcs_msg)

		if baseline_is_negative or baseline_pcs_batch < 0:
			negative_baselines.append(
				"{0} / {1} (qty {2}, pcs {3})".format(
					log.item_code,
					log.batch_no or _("no batch"),
					baseline_qty_batch,
					baseline_pcs_batch,
				)
			)

		prepared.append(
			{
				"log": log,
				"loss_bucket": loss_bucket,
				"loss_qty": loss_qty,
				"loss_pcs": loss_pcs,
				"new_qty_batch": new_qty_batch,
				"new_pcs_batch": new_pcs_batch,
			}
		)

	# Second pass: write the rows, accumulating the family- and item-wide tiers as
	# running totals over the batch tier.
	#
	# ``qty_after_transaction`` is the total for the item-code FAMILY (every ``F-``
	# item shares the ``finding`` bucket) and ``*_item_based`` the total for one item
	# code. Deriving them as ``source_value - loss_qty`` was a category error: loss_qty
	# is scoped to one (item, batch), so when two findings lost weight in the same
	# Employee IR each row netted only its own loss out of the shared family total and
	# neither held the true figure. Accumulating instead makes the last row of each
	# family carry the correct total, which is the invariant the tier always meant to
	# hold. The same fix covers one item spread across several batches at the item tier.
	#
	# The batch tier is still written ABSOLUTELY from the previous operation's balance:
	# this row IS the new operation's opening balance and the operation has no rows
	# yet, so a computed balance would open it at -loss_qty instead of
	# baseline - loss_qty.
	running_qty_prefix: dict = {}
	running_qty_item: dict = {}
	running_pcs_prefix: dict = {}
	running_pcs_item: dict = {}
	for prep in prepared:
		log = prep["log"]
		loss_bucket = prep["loss_bucket"]
		loss_qty = prep["loss_qty"]
		loss_pcs = prep["loss_pcs"]
		new_qty_batch = prep["new_qty_batch"]
		new_pcs_batch = prep["new_pcs_batch"]

		family = (log.item_code or "")[:1]
		running_qty_prefix[family] = flt(
			flt(running_qty_prefix.get(family)) + new_qty_batch, 3
		)
		running_qty_item[log.item_code] = flt(
			flt(running_qty_item.get(log.item_code)) + new_qty_batch, 3
		)
		running_pcs_prefix[family] = (
			cint(running_pcs_prefix.get(family)) + new_pcs_batch
		)
		running_pcs_item[log.item_code] = (
			cint(running_pcs_item.get(log.item_code)) + new_pcs_batch
		)

		mop_log = frappe.new_doc("MOP Log")
		mop_log.item_code = log.item_code
		mop_log.batch_no = log.batch_no

		mop_log.qty_after_transaction = running_qty_prefix[family]
		mop_log.qty_after_transaction_item_based = running_qty_item[log.item_code]
		mop_log.qty_after_transaction_batch_based = new_qty_batch

		mop_log.pcs_after_transaction = running_pcs_prefix[family]
		mop_log.pcs_after_transaction_item_based = running_pcs_item[log.item_code]
		mop_log.pcs_after_transaction_batch_based = new_pcs_batch

		mop_log.qty_change = -loss_qty
		mop_log.pcs_change = -loss_pcs
		mop_log.from_warehouse = (
			from_warehouse if from_warehouse else log.from_warehouse
		)
		mop_log.to_warehouse = to_warehouse if to_warehouse else log.to_warehouse
		mop_log.manufacturing_operation = self.name
		# The NEW operation's own work order, never the source row's stamp: copying it
		# carried a sibling's label from a mis-paired receive onto every successor, and the
		# work order's own Make Receive / EOD readers then lost the balance to the sibling.
		# MOPLog.validate derives the same owner; writing it here keeps the writer honest.
		mop_log.manufacturing_work_order = self.manufacturing_work_order
		mop_log.serial_and_batch_bundle = log.serial_and_batch_bundle
		mop_log.is_synced = 0
		# flow_index = 0: baseline + loss are part of the new MOP's initial
		# balance tier, not a downstream movement.
		mop_log.flow_index = 0

		if loss_bucket:
			# Tie the row to the EIR voucher so the cancel cascade
			# (UPDATE tabMOP Log WHERE voucher_type=... AND voucher_no=...)
			# picks it up symmetrically with the other EIR logs.
			mop_log.voucher_type = employee_ir_doc.doctype
			mop_log.voucher_no = employee_ir_doc.name
			mop_log.row_name = employee_ir_operation_row.name
		else:
			# Plain baseline clone -- keep the prior voucher tagging so
			# downstream readers that care about source provenance can still
			# find the originating Manufacturing Operation.
			mop_log.voucher_type = "Manufacturing Operation"
			mop_log.voucher_no = log.manufacturing_operation
			mop_log.row_name = log.row_name

		mop_log.save()

	_report_inherited_negative_baselines(self, negative_baselines)


def _report_inherited_negative_baselines(new_mop, negative_baselines):
	"""Surface -- without blocking -- a batch balance inherited NEGATIVE.

	A negative batch tier is impossible in reality, so it is corruption from an
	earlier voucher. It is carried forward VERBATIM (clamping it up to zero would
	invent metal), and the receive is allowed through because a loss of 0.0
	cannot have caused it. The throw that used to fire here was, accidentally,
	the only thing that made the anomaly visible at the moment of handoff, so it
	is replaced by two channels rather than one:

	* ``frappe.log_error`` -- the durable one. Employee IR submit can run through
	  Frappe's Submission Queue, where a ``msgprint`` lands in the job log and
	  never reaches the operator (the same reason employee_ir.py's
	  ``_announce_customer_loss_posted`` leaves a timeline comment).
	* ``frappe.msgprint`` without ``alert=True`` -- a dialog the operator must
	  dismiss, not a toast that vanishes during the submit's form reload.

	Aggregated per new operation, so a MOP carrying several bad rows raises one
	message rather than one per row. De-duplicated with ``dict.fromkeys`` rather
	than ``sorted`` on purpose: ``batch_no`` is blank/None on unbatched items and
	sorting mixed ``None``/``str`` keys would raise ``TypeError`` here -- AFTER
	every MOP Log row is committed.

	Everything below is advisory and runs after the baseline is written, so it
	must never be able to fail the submit that wrote it.
	"""
	if not negative_baselines:
		return

	keys = ", ".join(dict.fromkeys(negative_baselines))
	detail = _(
		"Manufacturing Operation {0} handed Manufacturing Operation {1} a "
		"negative balance for {2}. The new operation inherits it unchanged — "
		"the loss booked here did not cause it. Downstream loss and gain "
		"attribution on the NEXT receive reads this row, so repair it before "
		"the work order moves on: run "
		"jewellery_erpnext.mop_lineage_audit.audit_negative_batch_balances "
		"on this work order."
	).format(new_mop.previous_mop, new_mop.name, keys)

	try:
		frappe.log_error(
			title=f"MOP inherited negative balance - {new_mop.name}"[:140],
			message=detail,
		)
		frappe.msgprint(detail, indicator="orange")
	except Exception:
		# The durable record is audit_negative_batch_balances. Losing one
		# advisory dialog is never worth losing a correct ledger write.
		pass


def get_warehouse_from_previous_stock_entry(
	item_code, batch_no, pmo, manufacturing_work_order
):
	if not batch_no:
		return None

	# First, get the total available quantity by warehouse from Stock Ledger
	# This shows us which warehouses actually have positive stock for this batch
	warehouses_with_stock = frappe.db.get_list(
		"Stock Ledger Entry",
		filters={
			"item_code": item_code,
			"batch_no": batch_no,
			"is_cancelled": 0,
		},
		fields=["warehouse", "sum(actual_qty) as total_qty"],
		group_by="warehouse",
		order_by="total_qty desc",
	)

	# Filter to only warehouses with positive balance
	valid_warehouses = [
		wh["warehouse"]
		for wh in warehouses_with_stock
		if flt(wh.get("total_qty", 0)) > 0
	]

	if valid_warehouses:
		# Prefer warehouse that's part of this manufacturing flow if available
		# Otherwise use the one with most stock
		return valid_warehouses[0]

	return None


@frappe.whitelist()
def get_mop_log_balance(manufacturing_operation):
	"""Return the current balance snapshot from MOP Log for a given Manufacturing Operation.

	Used by client-side code (Swap Metal, Make Receive Entry) as a replacement for
	the removed mop_balance_table child table.
	"""
	return get_current_mop_balance_rows(
		manufacturing_operation,
		include_fields=[
			"item_code",
			"qty_after_transaction_batch_based as qty",
			"pcs_after_transaction_batch_based as pcs",
			"batch_no",
			"from_warehouse as s_warehouse",
			"to_warehouse as t_warehouse",
		],
	)
