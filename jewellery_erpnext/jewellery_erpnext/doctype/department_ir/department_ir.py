# Copyright (c) 2023, Nirali and contributors
# For license information, please see license.txt

import copy
import json

import frappe
from frappe import _, scrub
from frappe.model.document import Document
from frappe.query_builder import CustomFunction
from frappe.query_builder.functions import IfNull, Sum
from frappe.utils import cint, flt, get_datetime

from jewellery_erpnext.jewellery_erpnext.customization.utils.default_manufacturer import (
	set_default_manufacturer,
)
from jewellery_erpnext.jewellery_erpnext.doc_events import current_operation_guard
from jewellery_erpnext.jewellery_erpnext.doc_events.mwo_closed_guard import (
	block_closed_mwo_operations,
	without_closed_mwo_operations,
)
from jewellery_erpnext.jewellery_erpnext.doc_events.mwo_mop_link import (
	check_rows,
	mop_owners,
	refetch_from_work_order,
	set_current_operation,
)
from jewellery_erpnext.jewellery_erpnext.doctype.department_ir.doc_events.department_ir_utils import (
	WEIGHT_FIELDS,
	get_summary_data,
	valid_reparing_or_next_operation,
	validate_and_update_gross_wt_from_mop,
	validate_mwo,
)
from jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log import (
	create_mop_log_for_department_ir,
	get_last_mop_index,
)
from jewellery_erpnext.utils import (
	ensure_operation_not_in_use,
	is_mwo_refined,
	set_values_in_bulk,
	validate_no_reverted_operations,
)


class DepartmentIR(Document):
	def check_if_latest(self):
		# Lock order for a save or submit of an EXISTING document: the guard's MOP -> MWO block,
		# and only then Frappe's check_if_latest, which loads this document's own rows FOR UPDATE
		# (lock_order RULE D). A new document takes the block in before_insert. Before any of
		# them, begin_attempt refuses a save / submit during the EOD sync or a reconciliation
		# window.
		if not self.is_new():
			current_operation_guard.begin_attempt(
				self, frappe.db.get_value(self.doctype, self.name, "docstatus")
			)
			current_operation_guard.lock_before_own_rows(self)
		return super().check_if_latest()

	def before_insert(self):
		# Work-order current-operation guard: a new document takes its MOP/MWO lock block here,
		# BEFORE set_new_name locks the shared naming-series row (lock_order RULE D), after the
		# EOD / reconciliation-window refusal (begin_attempt).
		current_operation_guard.begin_attempt(self)
		current_operation_guard.on_before_insert(self)
		# Before Frappe names the document from its Manufacturer (Department-IR-.manufacturer.-...).
		set_default_manufacturer(self)

	def on_update(self):
		# Terminal NOWAIT re-check that no Employee Issue draft holds these work orders.
		if self.docstatus == 0:
			current_operation_guard.final_draft_check(self)

	def on_discard(self):
		current_operation_guard.on_discard(self)

	def before_validate(self):
		# First statement on save and submit: everything below sits inside
		# `docstatus != 1`, so none of it runs at submit. The guard also runs before
		# validate_and_update_gross_wt_from_mop writes the previous MOP.
		current_operation_guard.on_before_validate(self)
		set_default_manufacturer(self)
		# A row that arrived with only its operation gets that operation's own work order (an
		# insert without link validation skips fetch_from), so validate_allowed_operation, the
		# repairing check and validate_mwo below judge it. A row naming ANOTHER work order is the
		# guard's to judge -- refused above, or logged in its warn mode -- so check_rows' messages
		# are not reported a second time. See doc_events/mwo_mop_link.py.
		check_rows(self.department_ir_operation)
		if self.docstatus != 1:
			# A draft row's order was fetched (fetch_if_empty) from the work order the client posted,
			# before the operation's fetch replaced that work order with the owner: re-read it from the
			# row's final work order.
			refetch_from_work_order(
				self.department_ir_operation,
				{"parent_manufacturing_order": "manufacturing_order"},
			)
			if self.company != frappe.db.get_value(
				"Department", self.current_department, "company"
			):
				frappe.throw(
					_("{0} does not belongs to {1}").format(
						self.current_department, self.company
					)
				)

			other_department = self.previous_department or self.next_department
			if self.company != frappe.db.get_value(
				"Department", other_department, "company"
			):
				frappe.throw(
					_("{0} does not belongs to {1}").format(
						other_department, self.company
					)
				)

			warehouse = frappe.db.get_value(
				"Warehouse",
				{
					"disabled": 0,
					"department": self.current_department,
					"warehouse_type": "Manufacturing",
				},
			)
			if not warehouse:
				frappe.throw(_("MFG Warehouse not available for department"))
			if frappe.db.get_value(
				"Stock Reconciliation",
				{
					"set_warehouse": warehouse,
					"workflow_state": ["in", ["In Progress", "Send for Approval"]],
				},
			):
				frappe.throw(_("Stock Reconciliation is under process"))
			mwo_list = validate_and_update_gross_wt_from_mop(self)
			valid_reparing_or_next_operation(self, mwo_list)

		validate_mwo(self)

	@frappe.whitelist()
	def get_operations(self):
		dir_status = (
			"In-Transit"
			if self.type == "Receive"
			else ["not in", ["In-Transit", "Received", "Revert"]]
		)
		filters = {"department_ir_status": dir_status}
		if self.type == "Issue":
			filters["status"] = ["in", ["Finished", "Revert"]]
			filters["department"] = self.current_department
		# Manufacturing Operation sorts "modified DESC" by default, which makes the row
		# order of this child table drift between fetches. Pin it to insertion order so
		# every leg of a transfer processes its rows in the same, reproducible sequence.
		records = frappe.get_list(
			"Manufacturing Operation",
			filters,
			["name", "gross_wt"],
			order_by="creation asc",
		)
		records = without_closed_mwo_operations(records)
		self.department_ir_operation = []
		if records:
			for row in records:
				self.append(
					"department_ir_operation", {"manufacturing_operation": row.name}
				)

	def validate(self):
		from jewellery_erpnext.jewellery_erpnext.doctype.parent_manufacturing_order.doc_events.close_open import (
			refuse_department_ir_while_requested,
		)

		from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_work_order.doc_events.refinery_mwo import (
			validate_refinery_department_ir,
		)

		# Receive-only field, hidden (not cleared) by the form when a draft is switched to Issue;
		# left set, it blocks the real Receive of that Issue as a duplicate.
		if self.type != "Receive":
			self.receive_against = None

		validate_no_reverted_operations(self, "department_ir_operation")
		block_closed_mwo_operations(self, "department_ir_operation")
		# A Refinery Work Order moves only within its refinery department.
		validate_refinery_department_ir(self, "department_ir_operation")
		# A PMO with a Close / Hold request: its work orders go only to the request department.
		refuse_department_ir_while_requested(self, "department_ir_operation")

	def before_save(self):
		self.set_parent_manufacturing_order_count()

	def set_parent_manufacturing_order_count(self):
		# Rebuilt from the whole table each time, so added, edited and deleted rows all count.
		self.parent_manufacturing_order_count = len(
			{
				row.parent_manufacturing_order
				for row in self.department_ir_operation
				if row.parent_manufacturing_order
			}
		)

	def before_submit(self):
		# An insert-and-submit (REST, docstatus=1) runs before_submit instead of before_save.
		self.set_parent_manufacturing_order_count()
		if not self.department_ir_operation:
			frappe.throw("Add row in <b>Department IR Operations Table</b>")

		if self.type == "Receive" and not self.receive_against:
			frappe.throw("<b>Receive Against</b> is not set for this Receive entry")

		if self.type == "Receive" and self.receive_against:
			self.validate_receive_lineage()

	def validate_receive_lineage(self):
		"""Ensure each child MOP belongs to this Receive's Issue and is still In-Transit."""
		issue = frappe.db.get_value(
			"Department IR",
			self.receive_against,
			["docstatus", "type"],
			as_dict=True,
		)
		if not issue or issue.type != "Issue" or cint(issue.docstatus) != 1:
			frappe.throw(
				_(
					"Receive Against must be a submitted Department IR Issue ({0})"
				).format(self.receive_against)
			)
		for row in self.department_ir_operation:
			mop_name = row.manufacturing_operation
			if not mop_name:
				frappe.throw(
					_(
						"Row {0}: Manufacturing Operation is required for Department IR Receive"
					).format(row.idx)
				)
			meta = frappe.db.get_value(
				"Manufacturing Operation",
				mop_name,
				["department_issue_id", "department_ir_status"],
				as_dict=True,
			)
			if not meta:
				frappe.throw(
					_("Manufacturing Operation {0} does not exist").format(mop_name)
				)
			if meta.department_issue_id != self.receive_against:
				frappe.throw(
					_(
						"Manufacturing Operation {0} is not linked to Department IR Issue {1}"
					).format(mop_name, self.receive_against)
				)
			if meta.department_ir_status != "In-Transit":
				frappe.throw(
					_(
						"Manufacturing Operation {0} must be In-Transit to receive (found {1})"
					).format(mop_name, meta.department_ir_status or "")
				)

	def on_submit(self):
		from jewellery_erpnext.jewellery_erpnext.doctype.parent_manufacturing_order.doc_events.close_open import (
			queue_ready_check_after_transfer,
		)

		if self.type == "Issue":
			self.on_submit_issue_new()
		else:
			self.on_submit_receive()
			# A Receive may bring back the last work order of a PMO with a Close / Hold
			# request: its requester is told once the submit commits.
			queue_ready_check_after_transfer(self, "department_ir_operation")
		# Last statement: a hit here rolls the whole submit back.
		current_operation_guard.final_draft_check(self)

	def on_cancel(self):
		# Refuse a cancel whose effect is no longer the current state (e.g. a Receive cancel
		# after the work order has already been issued onward), before any reversal.
		current_operation_guard.guard_cancel(self)
		if self.type == "Issue":
			self.on_submit_issue_new(cancel=True)
		else:
			self.on_submit_receive(cancel=True)

	# for Receive
	def on_submit_receive(self, cancel=False):
		# se_data = json.loads(self.se_data) if self.se_data else {}
		# if not se_data:
		# 	import copy

		values = {}
		values["department_receive_id"] = self.name
		values["department_ir_status"] = "Received"

		# se_item_list = []
		dt_string = get_datetime()

		in_transit_wh = frappe.db.get_value(
			"Warehouse",
			{
				"disabled": 0,
				"department": self.current_department,
				"warehouse_type": "Manufacturing",
			},
			"default_in_transit_warehouse",
		)

		department_wh = frappe.get_value(
			"Warehouse",
			{
				"disabled": 0,
				"department": self.current_department,
				"warehouse_type": "Manufacturing",
			},
		)
		if cancel:
			from jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log import (
				cancel_voucher_mop_logs,
				recalculate_manufacturing_operation_weights,
			)

			# The bulk flip bypasses MOPLog.validate, so the central recompute is replayed on
			# every operation it touched. Flipped by primary key: a voucher-filtered UPDATE would
			# lock every MOP Log row of the site until this cancel commits (lock_order RULE E).
			for mop_name in cancel_voucher_mop_logs(self.doctype, self.name):
				recalculate_manufacturing_operation_weights(mop_name)
			values.update(
				{
					"department_receive_id": None,
					"department_ir_status": "In-Transit",
					"status": "Not Started",
				}
			)
		# The department moves on the work order that OWNS each received operation (one query for
		# all rows), not on the row's own work order: the two are validated equal, but the kill
		# switch's warn mode lets a mismatched row through, and the operation is what moved.
		owners = mop_owners(
			row.manufacturing_operation for row in self.department_ir_operation
		)
		pmos_to_roll_up = {}
		for row in self.department_ir_operation:
			mwo = (
				owners.get(row.manufacturing_operation) or row.manufacturing_work_order
			)
			if not cancel:
				create_mop_log_for_department_ir(
					self, row, department_wh, in_transit_wh, row.manufacturing_operation
				)

			frappe.db.set_value(
				"Manufacturing Operation", row.manufacturing_operation, values
			)
			# A cancelled receive puts the work order back in transit FROM the sending
			# department, so its department reverts to that department rather than staying at
			# the receiver.
			frappe.db.set_value(
				"Manufacturing Work Order",
				mwo,
				"department",
				(self.previous_department or self.current_department)
				if cancel
				else self.current_department,
			)

			pmo = frappe.db.get_value(
				"Manufacturing Work Order",
				mwo,
				"manufacturing_order",
			)
			if pmo:
				if pmo not in getattr(self, "_pmo_processed_for_dept", set()):
					if not hasattr(self, "_pmo_processed_for_dept"):
						self._pmo_processed_for_dept = set()
					self._pmo_processed_for_dept.add(pmo)

					frappe.db.set_value(
						"Parent Manufacturing Order",
						pmo,
						"department",
						self.current_department,
						update_modified=False,
					)

				# Re-aggregate weights from ALL sibling MWOs on every
				# tagging arrival so the FG MWO accumulates weights from
				# every MWO, not just the first one to arrive.
				if "Tagging" in self.current_department:
					fg_mwo = frappe.db.get_value(
						"Manufacturing Work Order",
						{"manufacturing_order": pmo, "for_fg": 1},
						"name",
					)
					if fg_mwo:
						fg_doc = frappe.get_doc("Manufacturing Work Order", fg_mwo)
						fg_doc.sync_mwo_weights()

			doc = frappe.get_doc("Manufacturing Operation", row.manufacturing_operation)
			time_values = copy.deepcopy(values)
			time_values["department_start_time"] = dt_string
			# One save per operation: the department time log is reset and restarted
			# before the save instead of being written again by add_time_log after it.
			doc.set("department_time_logs", [])
			doc.reset_timer_value(time_values)
			doc.add_start_time_log(
				frappe._dict({"department_from_time": get_datetime(dt_string)})
			)
			# The PMO weight roll-up re-sums the PMO's work orders from the table. After a
			# PMO's last row nothing below changes those work orders (sync_mwo_weights above
			# runs before each save, as before), so one roll-up per PMO after the loop writes
			# the same values the last per-row roll-up wrote.
			doc.flags.skip_pmo_weight_details = True
			doc.save()
			if doc.manufacturing_order:
				pmos_to_roll_up.setdefault(doc.manufacturing_order, doc)

		for pmo_doc in pmos_to_roll_up.values():
			pmo_doc.set_pmo_weight_details_in_bulk()

		from jewellery_erpnext.jewellery_erpnext.doctype.department_ir.doc_events.pc_tagging_stock_sync import (
			process_pc_tagging_stock_sync,
		)

		process_pc_tagging_stock_sync(self, cancel=cancel)
		# else:
		# 	se_item_list = se_data

		# if not se_item_list:
		# 	frappe.msgprint(
		# 		_("No Stock Entries were generated during this Department IR")
		# 	)
		# 	return

		# if not cancel:
		# 	stock_doc = frappe.new_doc("Stock Entry")
		# 	stock_doc.update(
		# 		{
		# 			"stock_entry_type": "Material Transfer to Department",
		# 			"company": self.company,
		# 			"department_ir": self.name,
		# 			"auto_created": True,
		# 			"add_to_transit": 0,
		# 			"inventory_type": None,
		# 		}
		# 	)

		# 	for row in se_item_list:
		# 		stock_doc.append("items", row)

		# 	stock_doc.flags.ignore_permissions = True
		# 	stock_doc.save()
		# 	stock_doc.submit()

		# 	self.update_fg_mwo()  # need to optimze this flow onverheading stock entry creation 50%

		# if cancel:
		# 	se_list = frappe.db.get_list("Stock Entry", {"department_ir": self.name})
		# 	for row in se_list:
		# 		se_doc = frappe.get_doc("Stock Entry", row.name)
		# 		se_doc.cancel()

		# 	for row in self.department_ir_operation:
		# 		frappe.db.set_value(
		# 			"Manufacturing Operation",
		# 			row.manufacturing_operation,
		# 			"status",
		# 			"Not Started",
		# 		)

	def on_submit_issue_new(self, cancel=False):
		# if not self.mop_data:
		dt_string = get_datetime()
		status = "Not Started" if cancel else "Finished"
		values = {"status": status}

		# 	mop_data = frappe._dict({})
		# 	stock_entry_data = []  # Accumulate data for batch update
		if not cancel:
			in_transit_wh = frappe.db.get_value(
				"Warehouse",
				{"department": self.next_department, "warehouse_type": "Manufacturing"},
				"default_in_transit_warehouse",
			)

			department_wh = frappe.db.get_value(
				"Warehouse",
				{
					"department": self.current_department,
					"warehouse_type": "Manufacturing",
				},
			)
			if not department_wh:
				frappe.throw(
					_("Please set warehouse for department {0}").format(
						self.current_department
					)
				)
			if not in_transit_wh:
				frappe.throw(
					_(
						"Please set default in transit warehouse for department {0}"
					).format(self.next_department)
				)
		else:
			from jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log import (
				cancel_voucher_mop_logs,
				recalculate_manufacturing_operation_weights,
			)

			# The bulk flip bypasses MOPLog.validate; replay the recompute after it so prefix
			# buckets shed the just-cancelled rows. Flipped by primary key: a voucher-filtered
			# UPDATE would lock every MOP Log row of the site until this cancel commits
			# (lock_order RULE E).
			for mop_name in cancel_voucher_mop_logs(self.doctype, self.name):
				recalculate_manufacturing_operation_weights(mop_name)
		# Cancel only: the operation this Issue minted is a copy of the row's operation, so it
		# carries that operation's own work order -- find it by the owner, not by the row.
		owners = (
			mop_owners(
				row.manufacturing_operation for row in self.department_ir_operation
			)
			if cancel
			else {}
		)
		for row in self.department_ir_operation:
			if cancel:
				owner = (
					owners.get(row.manufacturing_operation)
					or row.manufacturing_work_order
				)
				se_list = frappe.db.get_list(
					"Stock Entry", {"department_ir": self.name}
				)
				for se in se_list:
					se_doc = frappe.get_doc("Stock Entry", se.name)
					if se_doc.docstatus == 1:
						se_doc.cancel()

					frappe.db.set_value(
						"Stock Entry Detail",
						{"parent": se.name},
						"manufacturing_operation",
						None,
					)

				# Back to the row's operation, on the work order that owns it.
				set_current_operation(
					row.manufacturing_operation,
					expected_mwo=row.manufacturing_work_order,
					doc=self,
				)
				# The operation this IR created is left in place on cancel, not deleted: once later IRs
				# have worked it, MOP Logs, Subcontracting Logs, Stock Entries and the next operation
				# all point at it and the delete could never succeed. The Work Order is moved back to
				# the previous operation above either way. Left "In-Transit" it would still block a
				# Work Order split and show up in every later Receive, so it is marked "Revert", which
				# every operation picker and scanner already skips.
				created_operation = frappe.db.get_value(
					"Manufacturing Operation",
					{
						"department_issue_id": self.name,
						"manufacturing_work_order": owner,
					},
				)
				if created_operation:
					ensure_operation_not_in_use(
						created_operation, self.doctype, self.name
					)
					# Not Started too: a later IR's cancel may have set it back to WIP, which would
					# still count as an open operation (e.g. blocking a Work Order split).
					frappe.db.set_value(
						"Manufacturing Operation",
						created_operation,
						{"department_ir_status": "Revert", "status": "Not Started"},
					)
				# Restore the source operation to the state it was issued from: a Department
				# Issue only ever takes a Not Started operation (client filter + current-operation
				# guard). It used to be set to WIP, which no picker accepts and which reads as
				# false employee custody.
				frappe.db.set_value(
					"Manufacturing Operation",
					row.manufacturing_operation,
					"status",
					"Not Started",
				)
			else:
				values["complete_time"] = dt_string
				new_operation = create_operation_for_next_dept(
					self.name,
					row.manufacturing_work_order,
					row.manufacturing_operation,
					self.next_department,
				)
				# Accumulate data for batch update instead of calling the function here
				# stock_entry_data.append(
				# 	(row.manufacturing_work_order, new_operation.name)
				# )

				frappe.db.set_value(
					"Manufacturing Operation",
					row.manufacturing_operation,
					"status",
					"Finished",
				)
				doc = frappe.get_doc(
					"Manufacturing Operation", row.manufacturing_operation
				)
				# mop_data.update(
				# 	{
				# 		row.manufacturing_work_order: {
				# 			"cur_mop": row.manufacturing_operation,
				# 			"new_mop": new_operation.name,
				# 		}
				# 	}
				# )
				add_time_log(doc, values)
				create_mop_log_for_department_ir(
					self, row, in_transit_wh, department_wh, new_operation.name
				)

		from jewellery_erpnext.jewellery_erpnext.doctype.department_ir.doc_events.pc_tagging_stock_sync import (
			process_pc_tagging_stock_sync,
		)

		process_pc_tagging_stock_sync(self, cancel=cancel)

	@frappe.whitelist()
	def get_summary_data(self):
		return get_summary_data(self)

	@frappe.whitelist()
	def get_manufacturing_operations_from_department_ir(self, docname):
		self.department_ir_operation = []
		# These operations were minted by create_operation_for_next_dept in the Issue's
		# child-row order, so "creation asc" reproduces that order exactly. Without it
		# Manufacturing Operation's default "modified DESC" sort had the Receive leg
		# process rows in a different order than the Issue did.
		#
		# Every weight is read from the in-transit operation itself. This used to take
		# gross_wt from that operation's prev_gross_wt and the other seven buckets from
		# previous_mop, so a single row could mix two operations' readings -- and
		# validate_and_update_gross_wt_from_mop rewrites all eight from the operation on
		# the very next save, so the grid changed under the operator. previous_mop is
		# still read, but only to name the department the goods came from.
		for row in frappe.get_all(
			"Manufacturing Operation",
			{"department_issue_id": docname, "department_ir_status": "In-Transit"},
			[
				"name as manufacturing_operation",
				"manufacturing_work_order",
				"previous_mop",
				"department",
			]
			+ list(WEIGHT_FIELDS),
			order_by="creation asc",
		):
			self.current_department = row.department
			self.previous_department = frappe.db.get_value(
				"Manufacturing Operation", row.previous_mop, "department"
			)
			self.append(
				"department_ir_operation",
				{
					"manufacturing_operation": row.manufacturing_operation,
					"manufacturing_work_order": row.manufacturing_work_order,
					**{field: row.get(field) for field in WEIGHT_FIELDS},
				},
			)

	def update_fg_mwo(self):
		"""Update FG MWO MOP Balance Table from MOP Log."""

		manufacturer = self.manufacturer

		if not manufacturer:
			manufacturer = frappe.defaults.get_user_default("manufacturer")

		if not manufacturer:
			frappe.throw("Select manufacturer for updating FG MWO MOP")

		last_operation_department = frappe.db.get_value(
			"Manufacturing Setting",
			self.manufacturer,
			"default_last_operation_department",
		)

		is_last_operation_dept = False
		if self.current_department == last_operation_department:
			is_last_operation_dept = True

		for row in self.department_ir_operation:
			mwo = row.manufacturing_work_order

			if not is_last_operation_dept:
				continue

			result = frappe.db.sql(
				"""
				SELECT child.name
				FROM `tabManufacturing Work Order` AS child
				JOIN `tabManufacturing Work Order` AS parent
					ON child.manufacturing_order = parent.manufacturing_order
				WHERE parent.name = %s
				AND child.for_fg = 1
				AND child.docstatus = 0
				LIMIT 1
			""",
				(mwo,),
				as_dict=True,
			)

			if not result:
				return

			flow_index = get_last_mop_index(row.manufacturing_operation)
			if flow_index is None:
				continue

			mop_log_data = frappe.db.get_all(
				"MOP Log",
				filters={
					"manufacturing_operation": row.manufacturing_operation,
					"is_cancelled": 0,
					"flow_index": flow_index,
				},
				fields=[
					"item_code",
					"batch_no",
					"serial_no",
					"qty_after_transaction_batch_based as qty",
					"pcs_after_transaction_batch_based as pcs",
					"serial_and_batch_bundle",
				],
				order_by="creation asc",
			)

			fg_mwo = result[0].name

			mwo_doc = frappe.get_doc("Manufacturing Work Order", fg_mwo)

			for log_row in mop_log_data:
				if flt(log_row.qty) <= 0 and not log_row.pcs:
					continue
				mwo_doc.append(
					"mwo_mop_balance_table",
					{
						"raw_material": log_row.item_code,
						"batch_no": log_row.batch_no,
						"serial_no": log_row.serial_no,
						"qty": flt(log_row.qty),
						"pcs": log_row.pcs,
					},
				)

			mwo_doc.update_child_table("mwo_mop_balance_table")
			mwo_doc.db_update_all()


def update_stock_entry_dimensions(
	doc, row, manufacturing_operation, for_employee=False
):
	filters = {}
	if for_employee:
		filters["employee" if doc.type == "Receive" else "to_employee"] = doc.employee
		current_dep = doc.department
		next_dep = doc.department
	else:
		current_dep = doc.current_department
		next_dep = doc.next_department
	filters.update(
		{
			"manufacturing_work_order": row.manufacturing_work_order,
			"docstatus": 1,
			"manufacturing_operation": ["is", "not set"],
			"department": current_dep,
			"to_department": next_dep,
		}
	)
	stock_entries = frappe.db.get_all("Stock Entry", filters=filters, pluck="name")
	values = {"manufacturing_operation": manufacturing_operation}
	for stock_entry in stock_entries:
		rows = frappe.db.get_all(
			"Stock Entry Detail", {"parent": stock_entry}, pluck="name"
		)
		set_values_in_bulk("Stock Entry Detail", rows, values)
		values[scrub(doc.doctype)] = doc.name
		frappe.db.set_value("Stock Entry", stock_entry, values)
		del values[scrub(doc.doctype)]


def batch_update_stock_entry_dimensions(
	doc, stock_entry_data, employee, for_employee=False
):
	"""
	Batch update Stock Entry and Stock Entry Detail with manufacturing_operation using ORM.
	stock_entry_data: List of (manufacturing_work_order, manufacturing_operation) tuples.
	"""
	# Prepare filters
	if for_employee:
		emp_field = "employee" if doc.type == "Receive" else "to_employee"
		filters = {emp_field: employee}
		current_dep = doc.department
		next_dep = doc.department
	else:
		filters = {}
		current_dep = doc.current_department
		next_dep = doc.next_department

	# Batch fetch all matching Stock Entries
	mwo_list = [d[0] for d in stock_entry_data]
	filters.update(
		{
			"manufacturing_work_order": ["in", mwo_list],
			"docstatus": 1,
			"manufacturing_operation": ["is", "not set"],
			"department": current_dep,
			"to_department": next_dep,
		}
	)
	stock_entries = frappe.db.get_all("Stock Entry", filters=filters, pluck="name")

	if not stock_entries:
		return

	# Map manufacturing_operation to Stock Entry names
	mwo_to_mop = dict(stock_entry_data)
	se_updates = {}
	sed_updates = {}

	# Fetch all Stock Entry Detail rows in one query
	sed_rows = frappe.db.get_all(
		"Stock Entry Detail",
		filters={"parent": ["in", stock_entries]},
		fields=["name", "parent", "manufacturing_operation"],
	)

	# Prepare batch updates
	for se in stock_entries:
		mop = mwo_to_mop.get(
			frappe.db.get_value("Stock Entry", se, "manufacturing_work_order")
		)
		if mop:
			se_updates[se] = {
				"manufacturing_operation": mop,
				scrub(doc.doctype): doc.name,
			}

	for sed in sed_rows:
		mop = se_updates.get(sed.parent, {}).get("manufacturing_operation")
		if mop:
			sed_updates[sed.name] = {"manufacturing_operation": mop}

	# Batch update Stock Entry
	if se_updates:
		frappe.db.bulk_update(
			"Stock Entry", se_updates, chunk_size=150, update_modified=True
		)

	# Batch update Stock Entry Detail
	if sed_updates:
		frappe.db.bulk_update(
			"Stock Entry Detail", sed_updates, chunk_size=150, update_modified=True
		)


def fetch_and_update(doc, row, manufacturing_operation):
	filters = {}
	current_dep = doc.current_department
	filters.update(
		{
			"manufacturing_work_order": row.manufacturing_work_order,
			"docstatus": 1,
			# "manufacturing_operation": ["is", "not set"],
			"to_department": current_dep,
			#  "t_warehouse": department_wh
		}
	)
	stock_entries = frappe.get_all("Stock Entry", filters=filters, pluck="name")

	if not stock_entries:
		return False
	else:
		values = {"manufacturing_operation": manufacturing_operation}
		for stock_entry in stock_entries:
			rows = frappe.get_all(
				"Stock Entry Detail", {"parent": stock_entry}, pluck="name"
			)
			set_values_in_bulk("Stock Entry Detail", rows, values)
			values[scrub(doc.doctype)] = doc.name
			frappe.db.set_value("Stock Entry", stock_entry, values)
			del values[scrub(doc.doctype)]


def create_operation_for_next_dept(ir_name, mwo, mop, next_department):
	new_mop_doc = frappe.copy_doc(frappe.get_doc("Manufacturing Operation", mop))
	new_mop_doc.name = None
	new_mop_doc.status = "Not Started"
	new_mop_doc.department_issue_id = ir_name
	new_mop_doc.department_ir_status = "In-Transit"
	new_mop_doc.department_receive_id = None
	new_mop_doc.previous_operation = new_mop_doc.operation
	new_mop_doc.department = next_department
	new_mop_doc.previous_mop = mop
	new_mop_doc.operation = None
	new_mop_doc.previous_se_data_updated = 0
	# The copy keeps `mop`'s own work order, and that is the one whose refining and pointer matter
	# here; `mwo` is only what the Issue row says (validated equal, except in warn mode).
	owner = new_mop_doc.manufacturing_work_order or mwo
	if is_mwo_refined(owner):
		# The MWO's metal has left for the refinery: every operation created after
		# the Refining Entry must start at 0. copy_doc above keeps no_copy fields
		# (default ignore_no_copy=True), so the source operation's pre-refining
		# weight buckets would otherwise be carried into the new operation.
		for field in (
			"qty",
			"gross_wt",
			"net_wt",
			"finding_wt",
			"diamond_wt",
			"diamond_wt_in_gram",
			"diamond_pcs",
			"gemstone_wt",
			"gemstone_wt_in_gram",
			"gemstone_pcs",
			"other_wt",
			"prev_gross_wt",
			"received_gross_wt",
			"received_net_wt",
			"loss_wt",
		):
			if hasattr(new_mop_doc, field):
				setattr(new_mop_doc, field, 0)
	new_mop_doc.insert()
	# Point the new operation's OWNER at it; a row whose `mwo` disagrees is reported, never obeyed.
	set_current_operation(
		new_mop_doc.name,
		expected_mwo=mwo,
		doc=frappe._dict(doctype="Department IR", name=ir_name),
	)
	return new_mop_doc


def create_operation_for_next_dept_new(ir_name, mwo, mop, next_department):
	operation = frappe.db.get_value("Manufacturing Operation", mop, "operation")
	new_mop_doc = frappe.new_doc("Manufacturing Operation")
	new_mop_doc.department_issue_id = ir_name
	new_mop_doc.department_ir_status = "In-Transit"
	new_mop_doc.department_receive_id = None
	new_mop_doc.previous_operation = operation
	new_mop_doc.department = next_department
	new_mop_doc.previous_mop = mop
	new_mop_doc.operation = None
	new_mop_doc.previous_se_data_updated = 0
	new_mop_doc.insert()
	frappe.db.set_value(
		"Manufacturing Work Order", mwo, "manufacturing_operation", new_mop_doc.name
	)
	return new_mop_doc.name


@frappe.whitelist()
def get_manufacturing_operations(source_name, target_doc=None):
	if not target_doc:
		target_doc = frappe.new_doc("Department IR")
	elif isinstance(target_doc, str):
		target_doc = frappe.get_doc(json.loads(target_doc))

	# All eight buckets, not just gross_wt and diamond_wt: the grid used to sit on a
	# half-populated row until the first save, when validate_and_update_gross_wt_from_mop
	# filled the rest in from the same operation. Reading them here makes what the
	# operator picks and what the save writes the same numbers.
	operation = frappe.db.get_value(
		"Manufacturing Operation",
		source_name,
		["manufacturing_work_order", "status"] + list(WEIGHT_FIELDS),
		as_dict=1,
	)
	if not target_doc.get(
		"department_ir_operation",
		{"manufacturing_work_order": operation["manufacturing_work_order"]},
	):
		target_doc.append(
			"department_ir_operation",
			{
				"manufacturing_operation": source_name,
				"manufacturing_work_order": operation["manufacturing_work_order"],
				"status": operation["status"],
				**{field: operation.get(field) for field in WEIGHT_FIELDS},
			},
		)
	return target_doc


@frappe.whitelist()
def department_receive_query(doctype, txt, searchfield, start, page_len, filters):
	from jewellery_erpnext.jewellery_erpnext.doc_events.department_voucher_visibility import (
		is_viewer_only,
	)

	# Picker for a new Receive. A Department Voucher Viewer cannot create one, and the raw
	# query below would list every department's open Issues, so return nothing.
	if is_viewer_only("Department IR"):
		return []
	DIR = frappe.qb.DocType("Department IR")
	DP = frappe.qb.DocType("Department IR")
	query = (
		frappe.qb.from_(DIR)
		.select(DIR.name)
		.where(
			(DIR.type == "Issue")
			& (DIR.docstatus == 1)
			& (DIR.name.like("%{0}%".format(txt)))
			& (
				DIR.name.notin(
					frappe.qb.from_(DP)
					.select(DP.receive_against)
					.where(
						(DP.docstatus == 1)
						& (DP.type == "Receive")
						& (DP.receive_against.isnotnull())
					)
				)
			)
		)
	)
	if filters.get("current_department") and filters.get("current_department") != "":
		query = query.where(DIR.current_department == filters.get("current_department"))

	if filters.get("next_department") and filters.get("next_department") != "":
		query = query.where(DIR.next_department == filters.get("next_department"))
	data = query.run()

	return data if data else []


def get_material_wt(doc, manufacturing_operation):
	SED = frappe.qb.DocType("Stock Entry Detail")
	SE = frappe.qb.DocType("Stock Entry")
	Item = frappe.qb.DocType("Item")

	IF = CustomFunction("IF", ["condition", "true_expr", "false_expr"])
	query = (
		frappe.qb.from_(SED)
		.left_join(SE)
		.on(SED.parent == SE.name)
		.left_join(Item)
		.on(Item.name == SED.item_code)
		.select(
			IfNull(Sum(IF(SED.uom == "Carat", SED.qty * 0.2, SED.qty)), 0).as_(
				"gross_wt"
			),
			IfNull(Sum(IF(Item.variant_of == "M", SED.qty, 0)), 0).as_("net_wt"),
			IfNull(Sum(IF(Item.variant_of == "D", SED.qty, 0)), 0).as_("diamond_wt"),
			IfNull(
				Sum(
					IF(
						Item.variant_of == "D",
						IF(SED.uom == "Carat", SED.qty * 0.2, SED.qty),
						0,
					)
				),
				0,
			).as_("diamond_wt_in_gram"),
			IfNull(Sum(IF(Item.variant_of == "G", SED.qty, 0)), 0).as_("gemstone_wt"),
			IfNull(
				Sum(
					IF(
						Item.variant_of == "G",
						IF(SED.uom == "Carat", SED.qty * 0.2, SED.qty),
						0,
					)
				),
				0,
			).as_("gemstone_wt_in_gram"),
			IfNull(Sum(IF(Item.variant_of == "O", SED.qty, 0)), 0).as_("other_wt"),
		)
		.where(
			(SE[scrub(doc.doctype)] == doc.name)
			& (SED.manufacturing_operation == manufacturing_operation)
			& (SE.docstatus == 1)
		)
	)
	res = query.run(as_dict=True)

	if res:
		return res[0]
	return {}


# timer code
def add_time_log(doc, args):
	last_row = []

	if doc.department_time_logs and len(doc.department_time_logs) > 0:
		last_row = doc.department_time_logs[-1]

	doc.reset_timer_value(args)

	# issue - complete_time
	if last_row and args.get("complete_time"):
		for row in doc.department_time_logs:
			if not row.department_to_time:
				row.update(
					{
						"department_to_time": get_datetime(args.get("complete_time")),
					}
				)

	# receive - department_start_time
	elif args.get("department_start_time"):
		new_args = frappe._dict(
			{
				"department_from_time": get_datetime(args.get("department_start_time")),
			}
		)
		doc.add_start_time_log(new_args)

	doc.update_children()
	doc.db_update_all()


def add_time_log_optimize(mop_name, args):
	status = args.get("status")

	# Normalize status
	if status == "Resume Job":
		status = "WIP"

	# Reset timer values (status, current_time, started_time)
	update_fields = {}
	if status:
		update_fields["status"] = status
	if status in ["WIP", "Finished"]:
		update_fields["current_time"] = 0.0
	if status == "WIP" and args.get("start_time"):
		update_fields["started_time"] = get_datetime(args["start_time"])

	if update_fields:
		frappe.db.set_value("Manufacturing Operation", mop_name, update_fields)

	# 1. If complete_time exists → update all open department_time_logs
	if args.get("complete_time"):
		complete_time = get_datetime(args["complete_time"])
		frappe.db.sql(
			"""
			UPDATE `tabManufacturing Operation Department Time Log`
			SET department_to_time = %s
			WHERE parent = %s
				AND parenttype = 'Manufacturing Operation'
				AND department_to_time IS NULL
			""",
			(complete_time, mop_name),
		)

	# 2. Else if department_start_time exists → insert a department_time_log row
	elif args.get("department_start_time"):
		dept_from_time = get_datetime(args["department_start_time"])
		frappe.db.sql(
			"""
			INSERT INTO `tabManufacturing Operation Department Time Log`
			(name, parent, parenttype, parentfield, creation, modified,
			department_from_time)
			VALUES (%s, %s, 'Manufacturing Operation', 'department_time_logs', NOW(), NOW(), %s)
			""",
			(frappe.generate_hash(), mop_name, dept_from_time),
		)

	# 3. Else if start_time exists → insert into time_logs with optional employee
	elif args.get("start_time"):
		from_time = get_datetime(args["start_time"])
		employee = args.get("employee")
		frappe.db.sql(
			"""
			INSERT INTO `tabManufacturing Operation Time Log`
			(name, parent, parenttype, parentfield, creation, modified,
			from_time, employee)
			VALUES (%s, %s, 'Manufacturing Operation', 'time_logs', NOW(), NOW(), %s, %s)
			""",
			(frappe.generate_hash(), mop_name, from_time, employee),
		)
