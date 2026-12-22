import json

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.query_builder import DocType

# timer code
from frappe.utils import (
	cint,
	date_diff,
	flt,
	get_datetime,
	get_first_day,
	get_last_day,
	get_link_to_form,
	getdate,
	now_datetime,
	nowdate,
	time_diff,
	time_diff_in_hours,
	time_diff_in_seconds,
	today,
)

from jewellery_erpnext.jewellery_erpnext.customization.utils.default_manufacturer import (
	set_default_manufacturer,
)
from jewellery_erpnext.jewellery_erpnext.customization.utils.ownership_priority import (
	describe_customer_loss_posted,
	tiered_allocate,
)
from jewellery_erpnext.jewellery_erpnext.customization.utils.row_ownership import (
	CUSTOMER_INVENTORY_TYPES,
	PROCESS_LOSS_SE_TYPE,
)
from jewellery_erpnext.jewellery_erpnext.doc_events import current_operation_guard
from jewellery_erpnext.jewellery_erpnext.doc_events.mwo_closed_guard import (
	block_closed_mwo_operations,
	without_closed_mwo_operations,
)
from jewellery_erpnext.jewellery_erpnext.doc_events.mwo_mop_link import (
	check_rows,
	refetch_from_work_order,
	report,
	set_current_operation,
)
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.customer_finding_loss_gate import (
	get_blocked_finding_batches,
	is_customer_goods_finding_blocked,
	validate_customer_goods_finding_loss_rows,
)
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.employee_ir_utils import (
	get_po_rates,
)
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.finding_loss_gate import (
	get_finding_category_map,
	get_loss_booking_map,
	is_loss_booking_blocked,
	validate_loss_rows_against_gate,
)
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.finding_repack import (
	create_finding_repack_for_row,
	finding_bin_pairs,
	lock_finding_repack_trees,
	reverse_finding_draw_on_trees,
	validate_finding_repack,
)
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.html_utils import (
	get_summary_data,
)
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.loss_stock_entry import (
	cancel_loss_stock_entries,
	create_loss_stock_entries,
)
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.main_slip_inject import (
	cancel_injections_for_eir,
	inject_extra_metal_for_eir_receive,
)
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.material_loss_gate import (
	get_blocked_loss_variants,
	get_variant_of_map,
	validate_loss_gates_left_nothing_to_book,
	validate_loss_rows_against_material_gate,
)
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.mould_utils import (
	create_mould,
)
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.precision import (
	round_employee_ir_weights_to_precision,
	set_received_gross_wt_with_finding,
)
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.subcontracting_utils import (
	create_so_for_subcontracting,
)
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.tree_casting import (
	create_tree_on_issue,
	lock_trees_for_eir,
	pin_tree_numbers_on_receive,
	resolve_receive_tree_numbers,
	unlink_tree_on_issue_cancel,
	update_tree_on_receive,
	validate_casting_group_complete,
	validate_casting_receive,
	validate_casting_tree,
	validate_single_casting_tree,
)
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils import (
	get_loss_qty_in_grams,
	receive_delay_refuses,
	throw_receive_delay,
	validate_duplication_and_gr_wt,
	validate_employee_ir_receive_delay,
	validate_loss_qty,
	validate_loss_tables_required,
	validate_manually_book_loss_details,
)
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.without_so_costing import (
	apply_without_so_working_time,
	is_without_so_mwo,
	reset_without_so_costing_on_receive_cancel,
)
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.without_so_repack import (
	create_without_so_finding_repack,
	release_without_so_repack_reservations,
	restamp_without_so_batches_on_receive_cancel,
	stamp_without_so_worker_cost,
)
from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation.manufacturing_operation import (
	update_new_mop_wtg,
)
from jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log import (
	# create_mop_log_for_employee_ir_loss,
	create_mop_log_for_employee_ir_receive,
	creste_mop_log_for_employee_ir,
)
from jewellery_erpnext.jewellery_erpnext.doctype.mop_settings.mop_eod_sync import (
	_get_t_warehouse_from_logs,
	_resolve_department_warehouse,
)
from jewellery_erpnext.permissions import require_doc_perm, require_doctype_perm
from jewellery_erpnext.utils import (
	ensure_operation_not_in_use,
	get_item_from_attribute_full,  # noqa: F401 – patched by tests
	validate_no_reverted_operations,
)


class EmployeeIR(Document):
	@frappe.whitelist()
	def get_operations(self):
		records = frappe.get_list(
			"Manufacturing Operation",
			{
				"department": self.department,
				"employee": ["is", "not set"],
				"operation": ["is", "not set"],
			},
			["name", "gross_wt"],
		)
		records = without_closed_mwo_operations(records)
		self.employee_ir_operations = []
		if records:
			for row in records:
				self.append(
					"employee_ir_operations", {"manufacturing_operation": row.name}
				)

	def check_if_latest(self):
		# Lock order for a save or submit of an EXISTING document: [Receive: Tree -> Series ->
		# Bin] -> the guard's MOP -> MWO block, and only then Frappe's check_if_latest, which
		# loads this document's own rows FOR UPDATE (lock_order RULE D). A new document has no
		# stored version; it takes the same locks in before_insert. Before any of them,
		# begin_attempt refuses a save / submit during the EOD sync or a reconciliation window.
		if not self.is_new():
			stored = frappe.db.get_value(self.doctype, self.name, "docstatus")
			current_operation_guard.begin_attempt(self, stored)
			prelock_receive_submit(
				self, submitting=stored is not None and cint(stored) == 0
			)
			current_operation_guard.lock_before_own_rows(self)
		return super().check_if_latest()

	def before_insert(self):
		# Work-order current-operation guard: a new document takes its MOP/MWO lock block here,
		# BEFORE set_new_name locks the shared naming-series row (lock_order RULE D). A REST
		# insert-and-submit of a Receive takes its Tree / Series / Bin pre-locks first, and
		# begin_attempt (the EOD / reconciliation-window refusal) comes before any lock.
		current_operation_guard.begin_attempt(self)
		prelock_receive_submit(self)
		current_operation_guard.on_before_insert(self)
		# Before Frappe names the document from its Manufacturer (EMP-IR-.manufacturer.-...).
		set_default_manufacturer(self)

	def on_update(self):
		# Terminal NOWAIT re-check that no other Employee Issue draft holds these work orders.
		# Submits run it as the last statement of on_submit instead.
		if self.docstatus == 0:
			current_operation_guard.final_draft_check(self)

	def on_discard(self):
		current_operation_guard.on_discard(self)

	def before_save(self):
		self.set_parent_manufacturing_order_count()

	def set_parent_manufacturing_order_count(self):
		# The rows carry no PMO of their own: read it off each row's work order, which
		# check_rows has already settled in before_validate. Rebuilt from the whole table
		# each time, so added, edited and deleted rows all count.
		work_orders = {
			row.manufacturing_work_order
			for row in self.employee_ir_operations
			if row.manufacturing_work_order
		}
		pmos = (
			frappe.get_all(
				"Manufacturing Work Order",
				filters={"name": ["in", list(work_orders)]},
				pluck="manufacturing_order",
			)
			if work_orders
			else []
		)
		self.parent_manufacturing_order_count = len({pmo for pmo in pmos if pmo})

	def before_submit(self):
		# An insert-and-submit (REST, docstatus=1) runs before_submit instead of before_save.
		self.set_parent_manufacturing_order_count()
		if self.type == "Issue":
			self.issue_submitted_on = now_datetime()
			validate_casting_group_complete(self)
			# A subcontracting Issue posts no Stock Entry (only unsynced MOP Logs the EOD sync
			# moves later), so the Stock Entry guard would not see this metal leave for the supplier.
			from jewellery_erpnext.jewellery_erpnext.doc_events.supplier_metal_limit import (
				validate_employee_ir_supplier_limit,
			)

			validate_employee_ir_supplier_limit(self)
		else:
			validate_employee_ir_receive_delay(self)
			# Refused already when this attempt skipped its pre-locks (prelock_receive_submit):
			# it must not go on without them, so a check that passes only now still refuses.
			if self.flags.get(RECEIVE_DELAY_REFUSED_FLAG):
				throw_receive_delay()

	def on_submit(self):
		from jewellery_erpnext.jewellery_erpnext.doctype.parent_manufacturing_order.doc_events.close_open import (
			queue_ready_check_after_transfer,
		)

		# Runs before validate_loss_tables_required so that when the blanket
		# per-material flags are what emptied the automatic loss table, the operator
		# gets a message naming the flag instead of the generic "no loss details
		# found".
		validate_loss_gates_left_nothing_to_book(self)
		validate_loss_tables_required(self)
		# Re-checked at submit, not just at validate: validate_process_loss and
		# validate_manually_book_loss_details both early-return once docstatus != 0,
		# so a draft saved before the Department Operation flag was flipped would
		# otherwise submit with stale loss rows on a now-blocked category.
		validate_loss_rows_against_gate(self)
		# The blanket per-material flags are submit-only by design, and this is
		# their ONLY throw for operator-entered rows.
		validate_loss_rows_against_material_gate(self)
		# Customer-supplied findings, same submit-only contract and for the same
		# reason: book_metal_loss already excludes these batches from the automatic
		# table, so this is the only throw operator-entered rows ever see.
		validate_customer_goods_finding_loss_rows(self)
		validate_qc(self)
		if self.type == "Issue":
			self.validate_qc("Warn")
			self.on_submit_issue_new()
			if self.subcontracting == "Yes":
				self.create_subcontracting_order()
		else:
			self.on_submit_receive()
			# After the receive closed each operation's timer, so the work order's worker
			# cost includes this operation.
			stamp_without_so_worker_cost(self)
			self._announce_customer_loss_posted()
			# A Receive may hand back the last work order of a PMO with a Close / Hold
			# request: its requester is told once the submit commits.
			queue_ready_check_after_transfer(self, "employee_ir_operations")
		# Last statement: a hit here rolls the whole submit back.
		current_operation_guard.final_draft_check(self)

	def before_validate(self):
		# First statement on every save and submit path (desk, REST, bulk, the Submission
		# Queue worker): before_validate runs even under flags.ignore_validate, and before any
		# QC, MOP, MOP Log, time-log or stock side effect. The legacy checks below still return
		# early once docstatus != 0, which is why the guard has to come first. (A Receive submit
		# already took its Tree / Series / Bin pre-locks -- in check_if_latest, or in
		# before_insert for a REST insert-and-submit -- so the guard may take its block now.)
		current_operation_guard.on_before_validate(self)
		set_default_manufacturer(self)
		# A row that arrived with only its operation gets that operation's own work order (an
		# insert without link validation skips fetch_from), on every path the guard covers and
		# before anything below or in validate reads a row's work order. A row naming ANOTHER
		# work order is the guard's to judge -- refused above, or logged in its warn mode -- so
		# check_rows' messages are not reported a second time. See doc_events/mwo_mop_link.py.
		check_rows(self.employee_ir_operations)
		if self.docstatus != 0:
			return
		# The row's work order has just been re-fetched from its operation, but is_finding_mwo was
		# fetched BEFORE that, from the work order the client posted (Frappe validates the row's
		# links in field order). Read it again from the final work order before validate_mwo
		# relies on it below.
		refetch_from_work_order(
			self.employee_ir_operations, {"is_finding_mwo": "is_finding_mwo"}
		)
		warehouse = frappe.db.get_value(
			"Warehouse",
			{
				"disabled": 0,
				"department": self.department,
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

		validate_duplication_and_gr_wt(self)

	def validate(self):
		from jewellery_erpnext.jewellery_erpnext.doctype.parent_manufacturing_order.doc_events.close_open import (
			refuse_employee_ir_while_requested,
		)

		from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_work_order.doc_events.refinery_mwo import (
			block_refinery_in_employee_ir,
		)

		validate_no_reverted_operations(self, "employee_ir_operations")
		block_closed_mwo_operations(self, "employee_ir_operations")
		# A Refinery Work Order is never issued to or received from an employee.
		block_refinery_in_employee_ir(self, "employee_ir_operations")
		# A PMO with a Close / Hold request: its work orders are not issued to an employee.
		refuse_employee_ir_while_requested(self, "employee_ir_operations")
		# self.validate_gross_wt()
		# self.validate_main_slip()
		# self.update_main_slip()
		round_employee_ir_weights_to_precision(self)
		set_received_gross_wt_with_finding(self)
		self.validate_process_loss()
		# After validate_process_loss, which rebuilds the automatic loss table of a draft from
		# the operation rows.
		self.validate_loss_work_orders()
		validate_manually_book_loss_details(self)
		validate_loss_rows_against_gate(self)
		# NOTE: no material-gate check here, deliberately. The blanket
		# dont_allow_loss_* flags must never block a SAVE: book_metal_loss already
		# drops blocked items from the automatic pool and redistributes their share,
		# and a manually booked row is only refused at submit
		# (see validate_loss_rows_against_material_gate in material_loss_gate.py).
		# The customer-supplied-finding gate is omitted here for the same reason:
		# on an operation whose only material is the customer's finding an emptied
		# automatic pool is the normal case, so refusing the save would make the
		# document unsaveable (see customer_finding_loss_gate.py).
		# valid_reparing_or_next_operation(self)
		validate_loss_qty(self)
		# Resolve the casting tree onto the rows BEFORE the receive guard reads them:
		# validate_casting_receive -> tree_draw_by_tree -> _row_tree_and_item prefers the ROW
		# value over the live work order, so resolving after it would judge this receive
		# against whatever tree a PREVIOUS save had resolved.
		resolve_receive_tree_numbers(self)
		# One EIR = one casting tree. Straight after the resolve so it judges the tree each
		# work order is on NOW, and before the two casting validators below so the operator
		# gets the cause rather than a same-metal / tree-balance symptom derived from it.
		validate_single_casting_tree(self)
		validate_casting_tree(self)
		validate_casting_receive(self)
		validate_finding_repack(self)
		self.validate_fg_bom_fields()
		self.set_repeat_receive_flag()

	def validate_loss_work_orders(self):
		"""Loss rows pair an operation with a work order too, and must name the operation's OWN one.

		update_new_mop_wtg applies a loss row only to the operation row with the same (operation,
		work order) pair, so a loss row naming another work order -- typed into the manual table,
		or posted by a client -- would still post its Process Loss entry yet never reach the
		operation's ledger. A blank work order is left as it is: book_metal_loss always sets one
		and the manual table requires it. The current-operation guard checks only the operation
		rows, so this is the one check on the loss tables. See doc_events/mwo_mop_link.py.
		"""
		problems = []
		for label, table in (
			(_("Manually Book Loss Details"), self.manually_book_loss_details),
			(_("Employee Loss Details"), self.employee_loss_details),
		):
			problems += [
				f"{label}: {problem}" for problem in check_rows(table, fill_blank=False)
			]
		report(problems, doc=self)

	def set_repeat_receive_flag(self):
		"""Stamp ``is_repeat_receive`` and clear a Worker Performance that no longer applies.

		Recomputed from the database rather than trusted from the client, the same
		stance validate_fg_bom_fields takes: the flag drives a depends_on, so a
		posted value could otherwise reveal (or hide) the field at will.

		The flag is ANY-of-rows: one Employee IR carries a single answer but many
		work orders, so a Receive containing at least one repeat asks the question.
		"""
		if self.type != "Receive":
			self.is_repeat_receive = 0
			self.worker_performance = None
			return

		ops = [
			{
				"manufacturing_operation": row.manufacturing_operation,
				"manufacturing_work_order": row.manufacturing_work_order,
			}
			for row in (self.employee_ir_operations or [])
		]
		repeats = _get_repeat_work_orders(ops, self.operation, self.name)
		self.is_repeat_receive = 1 if repeats else 0
		if not self.is_repeat_receive:
			# A Receive can stop being a repeat (the earlier one gets cancelled)
			# after somebody answered; a hidden field must not keep a stale verdict.
			self.worker_performance = None

	def validate_fg_bom_fields(self):
		"""Enforce subcategory-driven FG BOM fields on Receive.

		Recomputes the required fields from the configuration (not from the
		client-populated grid) so a receive submitted with an empty/tampered
		custom_fg_bom_fields table cannot bypass mandatory entry, then validates
		each entered value against its configured type.
		"""
		if self.type != "Receive":
			return

		ops = [
			{
				"manufacturing_operation": r.manufacturing_operation,
				"manufacturing_work_order": r.manufacturing_work_order,
			}
			for r in (self.employee_ir_operations or [])
		]
		expected = _get_fg_bom_fields(ops)
		entered = {
			(r.manufacturing_operation, r.field_name): r
			for r in (self.custom_fg_bom_fields or [])
		}
		for cfg in expected:
			if not cfg.get("is_mandatory"):
				continue
			row = entered.get((cfg["manufacturing_operation"], cfg["field_name"]))
			if not row or not (row.value or "").strip():
				frappe.throw(
					_("FG BOM Field '{0}' is mandatory.").format(
						cfg["field_label"] or cfg["field_name"]
					)
				)

		for row in self.custom_fg_bom_fields or []:
			_validate_fg_bom_field_value(row)

	def on_cancel(self):
		if self.type == "Issue":
			# The Issue's own tree first (parent control row), then the MOP/MWO block.
			lock_trees_for_eir(self)
			current_operation_guard.guard_cancel(self)
			self.on_submit_issue_new(cancel=True)
		else:
			# Before the receive cancel reverses the Without-SO repack: ERPNext will not take
			# a reserved finding batch back out of the warehouse.
			release_without_so_repack_reservations(self)
			self.on_submit_receive(cancel=True)
			reset_without_so_costing_on_receive_cancel(self)
			restamp_without_so_batches_on_receive_cancel(self)

	def on_submit_issue_new(self, cancel=False):
		# if self.mop_data:
		# 	mop_data = json.loads(self.mop_data)
		# 	return create_single_se_entry(self, mop_data)
		if cancel:
			from jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log import (
				cancel_voucher_mop_logs,
				recalculate_manufacturing_operation_weights,
			)

			# Flipped by primary key: a voucher-filtered UPDATE would lock every MOP Log row of the
			# site until this cancel commits (lock_order RULE E).
			for mop_name in cancel_voucher_mop_logs(self.doctype, self.name):
				recalculate_manufacturing_operation_weights(mop_name)
			# Back to the true pre-issue state: the time log this Issue opened goes (read before
			# the bulk update below clears the subcontractor it is matched on), and so does the
			# running timer (started_time, below).
			_delete_issue_open_time_logs(self)
		# Set initial values based on cancel flag
		employee = None if cancel else self.employee
		operation = None if cancel else self.operation
		status = "Not Started" if cancel else "WIP"
		values = {"operation": operation, "status": status}
		if cancel:
			values["started_time"] = None
		if self.subcontracting == "Yes":
			values["for_subcontracting"] = 1
			values["subcontractor"] = None if cancel else self.subcontractor
		else:
			values["employee"] = employee

		# mop_data = {}
		mops_to_update = {}
		time_log_args = []
		# stock_entry_data = []
		start_time = frappe.utils.now() if not cancel else None
		from_warehouse = frappe.db.get_value(
			"Warehouse",
			{
				"disabled": 0,
				"department": self.department,
				"warehouse_type": "Manufacturing",
			},
		)
		if self.subcontracting == "Yes":
			to_warehouse = frappe.db.get_value(
				"Warehouse",
				{
					"disabled": 0,
					"company": self.company,
					"subcontractor": self.subcontractor,
					"warehouse_type": "Manufacturing",
				},
			)
		else:
			to_warehouse = frappe.db.get_value(
				"Warehouse",
				{
					"warehouse_type": "Manufacturing",
					"disabled": 0,
					"employee": self.employee,
				},
			)
		if not (to_warehouse and from_warehouse):
			frappe.throw(_("To Warehouse or From Warehouse not available"))
		for row in self.employee_ir_operations:
			# A fresh dict per row: one shared dict, mutated in the loop, left every operation
			# of a multi-row Issue holding the LAST row's rpt_wt_issue.
			row_values = {
				**values,
				"operation": operation,
				"rpt_wt_issue": row.rpt_wt_issue,
				"start_time": start_time,
			}
			mops_to_update[row.manufacturing_operation] = row_values
			if not cancel:
				# stock_entry_data.append(
				# 	(row.manufacturing_work_order, row.manufacturing_operation)
				# )
				# mop_data[row.manufacturing_work_order] = row.manufacturing_operation
				time_log_args.append((row.manufacturing_operation, row_values))
				creste_mop_log_for_employee_ir(self, row, from_warehouse, to_warehouse)

		if mops_to_update:
			frappe.db.bulk_update(
				"Manufacturing Operation",
				mops_to_update,
				chunk_size=100,
				update_modified=True,
			)

		# Batch add time logs
		if time_log_args and not cancel:
			batch_add_time_logs(self, time_log_args)

		# Casting tree: create on issue, release+remove on issue cancel.
		if not cancel:
			create_tree_on_issue(self)
		else:
			unlink_tree_on_issue_cancel(self)

		self._refresh_msl_tracking()

	# for receive
	def on_submit_receive(self, cancel=False):
		# A submit attempt that took its pre-locks early (take_receive_prelocks, from
		# check_if_latest / before_insert, followed by the guard's block) already holds every
		# lock below; re-taking them would only repeat the statements.
		prelocked = not cancel and bool(
			self.flags.get(current_operation_guard.RECEIVE_PRELOCKS_FLAG)
		)
		if prelocked:
			# C-01: a REST insert-and-submit took the early pre-locks in before_insert, before
			# the document had a name, so its plan could not be recorded for the Stock Entry
			# before_naming guard then. Record it now (idempotent for a saved draft's submit).
			planned = self.flags.get("planned_stock_entry_types")
			if planned is not None:
				from jewellery_erpnext.jewellery_erpnext.lock_order import (
					record_stock_entry_plan,
				)

				record_stock_entry_plan(self, self.company, planned)
		else:
			if not cancel:
				# C-06: the in-memory row checks the loop below would make, made before the
				# first lock, so a bad row fails without holding a Tree, a naming counter or a
				# Bin. The loop keeps its own copy of the check.
				_validate_received_gross_wt(self)
			# Canonical lock order (lock_order.py): the Tree Number is a PARENT CONTROL ROW and
			# must be locked at position 1 — before any tabSeries / tabBin lock taken further down
			# by the Main Slip injection and the Process Loss entries. Locking it only at
			# update_tree_on_receive time (the tail of this method) would let this transaction
			# hold Bins while waiting on a Tree that a concurrent Tree Number button holds while
			# waiting on those same Bins: a textbook 1213 cycle.
			lock_trees_for_eir(self)
			# ...and the trees the finding repack draws from, which lock_trees_for_eir does not
			# cover: it is scoped to casting operations, while a finding repack can run on any
			# operation whose work order still carries a tree.
			lock_finding_repack_trees(self)

		precision = cint(
			frappe.db.get_single_value("System Settings", "float_precision")
		)

		mwo_loss_dict = {}
		for row in self.manually_book_loss_details + self.employee_loss_details:
			if row.variant_of in ["M", "F"]:
				mwo_loss_dict.setdefault(row.manufacturing_work_order, 0)
				mwo_loss_dict[row.manufacturing_work_order] += row.proportionally_loss

		is_mould_operation = frappe.db.get_value(
			"Department Operation", self.operation, "is_mould_manufacturer"
		)

		# Resolve warehouses for MOP Log entries
		department_wh, actor_wh = _receive_warehouses(self)

		curr_time = frappe.utils.now()

		if cancel:
			# Refuse a cancel whose effect is no longer the current state (the trees are already
			# locked above, so this keeps Tree -> MOP -> MWO). Before any reversal side effect.
			current_operation_guard.guard_cancel(self)
			# Cancel Process Loss SEs and restore SREs before MOP Log flip.
			cancel_loss_stock_entries(self)

			from jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log import (
				cancel_voucher_mop_logs,
				recalculate_manufacturing_operation_weights,
			)

			# The operations needing a bucket recompute are captured by the flip itself (the
			# rows drop out of the recompute's `is_cancelled = 0` filter afterwards). Flipped by
			# primary key: a voucher-filtered UPDATE would lock every MOP Log row of the site
			# until this cancel commits (lock_order RULE E).
			affected_mops = cancel_voucher_mop_logs(self.doctype, self.name)
			# Cancel any auto-created Main Slip Repack SEs; their on_cancel hook
			# flips the matching MOP Log rows to is_cancelled=1 via the bridge.
			cancel_injections_for_eir(self.name)
			# The bulk flip above bypasses MOPLog.validate, so the prefix buckets stay stale
			# showing pre-cancel balances. Re-run the central aggregator on each affected MOP so
			# gross_wt restores to the remaining-active-rows balance.
			for mop_name in affected_mops:
				recalculate_manufacturing_operation_weights(mop_name)

		if not cancel:
			if not prelocked:
				_lock_receive_series_and_bins(self, department_wh, actor_wh)
			# Authoritative work-order current-operation check, after the Tree / Series / Bin
			# pre-locks and before the row loop moves anything: keeps the Stock Entry order
			# Tree -> Series -> Bin -> MOP -> MWO (lock_order RULE D/E). A no-op when this
			# attempt already decided under the block right after its early pre-locks.
			current_operation_guard.check_after_receive_prelocks(self)

		for row in self.employee_ir_operations:
			if is_mould_operation and not cancel:
				create_mould(self, row)
			net_loss_wt = mwo_loss_dict.get(row.manufacturing_work_order) or 0

			net_wt = frappe.db.get_value(
				"Manufacturing Operation", row.manufacturing_operation, "net_wt"
			)
			is_received_gross_greater_than = (
				True if row.received_gross_wt > row.gross_wt else False
			)
			difference_wt = flt(row.received_gross_wt, precision) - flt(
				row.gross_wt, precision
			)

			res = frappe._dict(
				{
					"received_gross_wt": row.received_gross_wt,
					"loss_wt": difference_wt,
					"received_net_wt": flt(net_wt - net_loss_wt, precision),
					"status": "WIP",
					"is_received_gross_greater_than": is_received_gross_greater_than,
				}
			)

			if row.received_gross_wt == 0 and row.gross_wt != 0:
				frappe.throw(_("Row {0}: Received Gross Wt Missing").format(row.idx))

			time_log_args = []
			if not cancel:
				res["status"] = "Finished"
				res["employee"] = self.employee
				new_operation = create_operation_for_next_op(
					row.manufacturing_operation,
					employee_ir=self.name,
					gross_wt=row.gross_wt,
				)

				# The successor is a copy of the row's operation, so it belongs to THAT operation's
				# work order: point the owner at it. Writing row.manufacturing_work_order moved a
				# sibling's pointer and left the real owner stuck on its Finished operation.
				set_current_operation(
					new_operation.name,
					expected_mwo=row.manufacturing_work_order,
					doc=self,
				)
				time_log_args.append(
					(row.manufacturing_operation, {**res, "complete_time": curr_time})
				)

				# Finding repack: when the operation has is_finding_repack_requirement,
				# convert this row's share of the casting tree's metal into the finding
				# items named on it. Runs BEFORE the injection below for two reasons —
				# the findings' batches must exist before the Material Transfer that
				# carries them is built, and the tree draw it books has to be on the
				# ledger before update_tree_on_receive re-checks the gain against what
				# the tree still has outstanding.
				finding_rows = create_finding_repack_for_row(self, row)

				# Main Slip gain injection: when is_raw_material and
				# received_gross_wt > gross_wt, repack the delta from the
				# employee/subcontractor warehouse into the MOP warehouse.
				# The SE bridge then writes the positive MOP Log row that
				# create_mop_log_for_employee_ir_receive will see.
				# The finding rows ride the same Material Transfer (WORK ORDER) leg, so
				# their weight reaches the operation exactly the way the extra metal's
				# does — via the MOP Log bridge, bucketed to finding_wt by item prefix.
				stock_entry_name = inject_extra_metal_for_eir_receive(
					self, row, extra_transfer_rows=finding_rows
				)

				# Finding Manufacturing - Without SO: the metal this receive brought in becomes
				# the work order's finding item. Before the MOP Log calls below, so the balance
				# carried to the next operation is the finding.
				create_without_so_finding_repack(self, row, stock_entry_name)

				# Combined-loss receive: create_mop_log_for_employee_ir_receive
				# now subtracts employee_loss_details + manually_book_loss_details
				# directly from each receive MOP Log row. There is no longer a
				# separate Loss Attribution writer pass — the loss audit
				# metadata (loss_weight, loss_source_row, loss_type) lives on
				# the combined receive row itself, and MOPLog.validate updates
				# Manufacturing Operation buckets exactly once.
				# The receive audit clones land on the SOURCE MOP, which may
				# belong to a different department than the EIR header. Resolve
				# a guaranteed destination so to_warehouse is never blank:
				# header department WH -> row MOP's department WH -> latest
				# non-null to_warehouse already on the MWO's logs. Fallback only;
				# we never block the submit (see _resolve_department_warehouse /
				# _get_t_warehouse_from_logs in mop_eod_sync).
				row_to_wh = department_wh
				if not row_to_wh:
					row_to_wh = _resolve_department_warehouse(
						frappe.get_cached_doc(
							"Manufacturing Operation", row.manufacturing_operation
						)
					) or _get_t_warehouse_from_logs(
						frappe.get_all(
							"MOP Log",
							filters={
								"manufacturing_work_order": row.manufacturing_work_order,
								"is_cancelled": 0,
							},
							fields=["to_warehouse", "flow_index", "creation"],
						)
					)

				create_mop_log_for_employee_ir_receive(
					self, row, actor_wh, row_to_wh, stock_entry_name
				)

				# update_new_mop_wtg now does both jobs in one pass:
				# clones the previous MOP's flow_index=0 baseline rows AND
				# subtracts loss in-place per (item, batch). One MOP Log
				# row per item/batch on the new operation. Source MOP is
				# left unchanged.
				update_new_mop_wtg(
					new_operation,
					employee_ir_doc=self,
					employee_ir_operation_row=row,
					from_warehouse=actor_wh,
					to_warehouse=row_to_wh,
				)
			else:
				for sre in frappe.db.get_all(
					"Stock Reservation Entry",
					{
						"manufacturing_work_order": row.manufacturing_work_order,
						"manufacturing_operation": row.manufacturing_operation,
						"docstatus": 1,
					},
					pluck="name",
				):
					frappe.get_doc("Stock Reservation Entry", sre).cancel()

				# Back to the row's operation, on the work order that owns it (see the submit
				# branch above); the successor kept below as Revert history has the same owner.
				set_current_operation(
					row.manufacturing_operation,
					expected_mwo=row.manufacturing_work_order,
					doc=self,
				)
				# The next operation this IR created is left in place on cancel, not deleted: once
				# later IRs have worked it, logs, stock entries and the following operation point at
				# it and the delete could never succeed. The Work Order moves back above either way.
				# Left as "Not Started" in the same department it would sit next to the row's own
				# operation and could be picked by the Issue scanner, so it is marked "Revert", which
				# every operation picker and scanner already skips.
				next_operation = frappe.db.get_value(
					"Manufacturing Operation",
					{
						"employee_ir": self.name,
						"previous_mop": row.manufacturing_operation,
					},
				)
				if next_operation:
					ensure_operation_not_in_use(next_operation, self.doctype, self.name)
					# Not Started too: a later IR's cancel may have set it back to WIP, which would
					# still count as an open operation (e.g. blocking a Work Order split).
					frappe.db.set_value(
						"Manufacturing Operation",
						next_operation,
						{"department_ir_status": "Revert", "status": "Not Started"},
					)

				frappe.db.set_value(
					"Manufacturing Operation",
					row.manufacturing_operation,
					"status",
					"Not Started",
				)

			if row.rpt_wt_receive:
				issue_wt = frappe.db.get_value(
					"Manufacturing Operation",
					row.manufacturing_operation,
					"rpt_wt_issue",
				)
				res["rpt_wt_receive"] = row.rpt_wt_receive
				res["rpt_wt_loss"] = flt(row.rpt_wt_receive - issue_wt, 3)

			frappe.db.set_value(
				"Manufacturing Operation", row.manufacturing_operation, res
			)

			if time_log_args and not cancel:
				batch_add_time_logs(self, time_log_args)

		if not cancel:
			# ONE Repack SE for all loss rows across the entire EIR.
			create_loss_stock_entries(self)

		# Casting tree: this receive draws metal OUT of the tree only to the extent it returned
		# more than the operation carried (received_gross_wt - gross_wt, per row) — exactly what
		# the Main Slip injection minted out of the tree's MSL warehouse. The tree Receive button
		# separately returns the post-cast LEFTOVER to Dept RM, and both are capped by pending, so
		# the two can never overlap. Runs on submit and cancel. Early-returns for non-casting EIRs.
		if not cancel:
			# Pin the tree per row BEFORE applying, so a later re-issue (which repoints
			# MWO.tree_number at a brand-new tree) cannot make this voucher's cancel reverse
			# against the wrong ledger.
			pin_tree_numbers_on_receive(self)
		update_tree_on_receive(self, cancel=cancel)

		if cancel:
			# Give the trees back what the finding repacks took. The Repack Stock Entries
			# themselves are already reversed by cancel_injections_for_eir above (they are
			# auto_created and carry employee_ir); this is the ledger half. Runs AFTER
			# update_tree_on_receive so both credits land on a tree that is read fresh under
			# its own lock, never on one cached across the two writers.
			reverse_finding_draw_on_trees(self)

		self._refresh_msl_tracking()

	def _refresh_msl_tracking(self):
		"""Schedule a refresh of the employee's Raw Material (MSL) warehouse tracking
		table for AFTER this Issue/Receive submit or cancel commits.

		``custom_msl_tracking`` is a display-only materialized cache: its only source of
		truth is ``recalculate_msl_tracking``, a full recompute from the Stock Ledger, and
		the Receive maths read the ledger live. Recomputing it here locked the Warehouse
		row and rewrote its child rows while this transaction still held the shared Stock
		Entry naming rows and Bins, and the old ``except Exception`` could swallow a 1213
		after InnoDB had already rolled the whole submit back (or a 1205 while the submit
		kept its locks). Nothing is written here now, and a rollback discards the
		scheduled refresh.

		A refresh problem still never fails the posting, except for lock and connection
		errors (1205, 1213, or 1020 under snapshot isolation): those mean this
		transaction is already lost or still holds its locks, so they always propagate.
		"""
		from jewellery_erpnext.jewellery_erpnext.bounded_retry import (
			RETRYABLE_LOCK_ERRORS,
		)
		from jewellery_erpnext.jewellery_erpnext.doc_events.warehouse_tracking import (
			queue_msl_tracking_refresh,
		)
		from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.main_slip_inject import (
			_resolve_source_warehouse_raw_material,
		)

		try:
			msl_wh = _resolve_source_warehouse_raw_material(self)
		except RETRYABLE_LOCK_ERRORS:
			raise  # 1205/1213: never swallow inside the submit transaction
		except (frappe.db.OperationalError, frappe.db.InterfaceError):
			raise  # lost connection: the transaction is gone
		except Exception:
			frappe.log_error(
				title="Employee IR: MSL tracking refresh failed",
				message=frappe.get_traceback(),
			)
			return
		queue_msl_tracking_refresh(msl_wh)

	def validate_qc(self, action="Warn"):
		if not self.is_qc_reqd or self.type == "Receive":
			return

		qc_list = []
		for row in self.employee_ir_operations:
			operation = frappe.db.get_value(
				"Manufacturing Operation",
				row.manufacturing_operation,
				["status"],
				as_dict=1,
			)
			if operation.get("status") == "Not Started":
				if action == "Warn":
					create_qc_record(row, self.operation, self.name)
				qc_list.append(row.manufacturing_operation)
		if qc_list:
			msg = _("Please complete QC for the following: {0}").format(
				", ".join(qc_list)
			)
			if action == "Warn":
				frappe.msgprint(msg)
			elif action == "Stop":
				frappe.msgprint(msg)

	@frappe.whitelist()
	def create_subcontracting_order(self):
		service_item = frappe.db.get_value(
			"Department Operation", self.operation, "service_item"
		)
		if not service_item:
			frappe.throw(_("Please set service item for {0}").format(self.operation))
		po = frappe.new_doc("Purchase Order")
		po.supplier = self.subcontractor
		company = frappe.db.get_value(
			"Company", {"supplier_code": self.subcontractor}, "name"
		)
		po.company = company or self.company
		po.employee_ir = self.name
		po.purchase_type = "FG Purchase"

		for row in self.employee_ir_operations:
			rate = get_po_rates(
				self.subcontractor, self.operation, po.purchase_type, row
			)
			pmo = frappe.db.get_value(
				"Manufacturing Work Order",
				row.manufacturing_work_order,
				"manufacturing_order",
			)
			po.append(
				"items",
				{
					"item_code": service_item,
					"qty": 1,
					"custom_gross_wt": row.gross_wt,
					"rate": flt(rate[0].get("rate_per_gm") * row.gross_wt, 3)
					if rate
					else 0,
					"schedule_date": today(),
					"manufacturing_operation": row.manufacturing_operation,
					"custom_pmo": pmo,
				},
			)
		if not po.items:
			return
		po.flags.ignore_mandatory = True
		po.taxes_and_charges = None
		po.taxes = []
		po.save()
		po.db_set("schedule_date", None)
		for row in po.items:
			row.db_set("schedule_date", None)

		supplier_group = frappe.db.get_value(
			"Supplier", self.subcontractor, "supplier_group"
		)
		if frappe.db.get_value(
			"Supplier Group", supplier_group, "custom_create_so_for_subcontracting"
		):
			create_so_for_subcontracting(po)

	@frappe.whitelist()
	def validate_process_loss(self):
		if (self.docstatus != 0) or self.type == "Issue":
			return
		allowed_loss_percentage = frappe.get_cached_value(
			"Department Operation",
			{"company": self.company, "department": self.department},
			"allowed_loss_percentage",
		)
		# Per-operation finding-category loss gate, read once for the whole
		# document rather than per book_metal_loss call. Keyed on self.operation
		# (the Department Operation actually being received), not on the
		# {company, department} filter dict used for allowed_loss_percentage above.
		booking_map = get_loss_booking_map(self.operation)
		# Blanket per-material loss flags, likewise read once per document. Stashed
		# on self.flags rather than threaded through book_metal_loss as a parameter:
		# that method is whitelisted, and a caller posting an empty list would send
		# the truthy string "[]", silently no-opping the gate for that request.
		self.flags.blocked_loss_variants = get_blocked_loss_variants(self.operation)

		rows_to_append = []
		for child in self.employee_ir_operations:
			if child.received_gross_wt and self.type == "Receive":
				mwo = child.manufacturing_work_order
				gwt = child.gross_wt
				opt = child.manufacturing_operation
				r_gwt = child.received_gross_wt
				rows_to_append += self.book_metal_loss(
					mwo, opt, gwt, r_gwt, allowed_loss_percentage, booking_map
				)

		booked_rows = [
			r for r in rows_to_append if flt(r["proportionally_loss"], 3) > 0
		]
		# Two bulk maps instead of three DB round-trips per booked row
		# (Item.variant_of, plus Batch -> Customer inside batch_owner_no_wastage).
		variant_map = _bulk_variant_of([r["item_code"] for r in booked_rows])
		no_wastage_batches = _bulk_no_wastage_batches(
			[r.get("batch_no") for r in booked_rows]
		)

		self.employee_loss_details = []
		for row in booked_rows:
			proportionally_loss = flt(row["proportionally_loss"], 3)
			# No wastage for customer-supplied material: block loss on a no-wastage
			# customer's batch so it never becomes a customer-owned scrap batch. The
			# operator must receive the full weight (received == issued) for the
			# operation holding this customer's material; the unused metal returns as
			# raw material. book_metal_loss splits loss flat across every item, so any
			# loss on an operation carrying such a batch reaches it and stops here.
			if row.get("batch_no") in no_wastage_batches:
				frappe.throw(
					_(
						"No wastage is allowed for customer material (MWO {0}, operation "
						"{1}, batch {2}). Set the received gross weight equal to the issued "
						"weight so no loss is booked; the unused metal is returned as raw "
						"material."
					).format(
						row.get("manufacturing_work_order"),
						row.get("manufacturing_operation"),
						row.get("batch_no"),
					)
				)
			self.append(
				"employee_loss_details",
				{
					"item_code": row["item_code"],
					"net_weight": row["qty"],
					# "stock_uom": row["stock_uom"],
					"variant_of": variant_map.get(row["item_code"]),
					"batch_no": row["batch_no"],
					"manufacturing_work_order": row["manufacturing_work_order"],
					"manufacturing_operation": row["manufacturing_operation"],
					"proportionally_loss": proportionally_loss,
					"received_gross_weight": row["received_gross_weight"],
					"main_slip_consumption": row.get("main_slip_consumption"),
					# "inventory_type": row["inventory_type"],
					"customer": row.get("customer"),
				},
			)

		# Pre-deduction MOP baseline: total loss available from the operations
		# before any manual deduction. Drives downstream caps and serves as the
		# reference for `remaining_loss = baseline - sum(manually_book_loss)`.
		mop_baseline = 0.0
		for child in self.employee_ir_operations:
			if child.received_gross_wt and flt(child.gross_wt) > flt(
				child.received_gross_wt
			):
				mop_baseline += flt(child.gross_wt) - flt(child.received_gross_wt)
		self.mop_loss_details_total = flt(mop_baseline, 3)

	@frappe.whitelist()
	def book_metal_loss(
		self, mwo, opt, gwt, r_gwt, allowed_loss_percentage=None, booking_map=None
	):
		doc = self
		# booking_map is prefetched once by validate_process_loss; resolve it here
		# for direct/whitelisted callers so the gate can never be bypassed by
		# calling this method on its own.
		if booking_map is None:
			booking_map = get_loss_booking_map(self.operation)
		# Same contract for the blanket per-material flags, but carried on flags
		# rather than as a parameter: this method is whitelisted, and a caller
		# posting an empty list would send the truthy string "[]" and silently
		# switch the gate off. Read through getattr so a document that never went
		# through validate_process_loss (qc.py calls this method on its own) falls
		# back to resolving the flags itself.
		blocked_variants = getattr(
			getattr(self, "flags", None), "blocked_loss_variants", None
		)
		if blocked_variants is None:
			blocked_variants = get_blocked_loss_variants(self.operation)
		# mnf_opt = frappe.get_doc("Manufacturing Operation", opt)

		# To Check Tollarance which book a loss down side.
		if allowed_loss_percentage:
			cal = round(flt((100 - allowed_loss_percentage) / 100) * flt(gwt), 2)
			if flt(r_gwt) < cal:
				frappe.throw(
					f"Department Operation Standard Process Loss Percentage set by <b>{allowed_loss_percentage}%. </br> Not allowed to book a loss less than {cal}</b>"
				)
		data = []  # for final data list
		# Fetching Stock Entry based on MNF Work Order
		if gwt != r_gwt:
			# Forensic C4 fix: previously aliased pcs_after_transaction_batch_based
			# to BOTH qty and pcs, making the proportional loss formula run on
			# PCS counts instead of grams. Use the weight column for qty so
			# downstream `stock_loss = (entry["qty"] * loss) / total_qty` produces
			# gram-based outputs matching the spec examples.
			fields = [
				"item_code",
				"batch_no",
				"qty_after_transaction_batch_based as qty",
				"pcs_after_transaction_batch_based as pcs",
			]
			mop_balance_table = (
				frappe.db.get_all(
					"MOP Log",
					{
						"manufacturing_work_order": mwo,
						"manufacturing_operation": opt,
						"is_cancelled": 0,
					},
					fields,
					order_by="creation asc",
				)
				or []
			)
			# Declaration & fetch required value
			sum_qty = {}  # for sum of qty matched item

			# Finding-category loss gate: a finding whose category is flagged
			# "no loss booking" for this Department Operation drops out of the
			# proportional pool below, BEFORE total_qty is summed — so the
			# remaining rows absorb its share and the booked total still equals
			# flt(loss, 3). Categories that are not listed book loss as before.
			# Skipped entirely when the operation configures no categories — which
			# is the common case — so the gate costs zero extra queries by default.
			category_map = (
				get_finding_category_map(
					[child["item_code"] for child in mop_balance_table]
				)
				if booking_map
				else {}
			)
			# Blanket per-material gate, same placement and same reason: the skip
			# happens before total_qty is summed, so the survivors absorb the
			# blocked row's share. Resolved only when a box is ticked, so the
			# default path costs zero extra queries.
			variant_map = (
				get_variant_of_map([child["item_code"] for child in mop_balance_table])
				if blocked_variants
				else {}
			)

			# Customer-supplied findings, resolved from the balance rows themselves.
			# Deliberately NOT carried on self.flags nor taken as a parameter, unlike
			# blocked_variants: the batch set is derived from mop_balance_table, which
			# only exists inside this method. So there is nothing to hoist into
			# validate_process_loss, no getattr self-heal is needed for the qc.py
			# caller, and a whitelisted caller cannot switch the gate off by posting
			# the truthy string "[]" -- the hazard documented above for blocked_variants.
			blocked_cg_finding_batches = get_blocked_finding_batches(mop_balance_table)

			# Keep only the latest qty snapshot per (item_code, batch_no).
			# qty_after_transaction_batch_based is a running balance so the last
			# row in creation order is the current stock for that batch.
			# Neither gate throws here, even when between them they empty the pool.
			# Saving must always succeed: the operator may still be about to hand-book
			# the shortfall against a material this operation allows, and refusing the
			# save would stop them reaching the grid to do it. The submit-time
			# validate_loss_gates_left_nothing_to_book explains an empty table, and it
			# stays silent once either loss table is populated.
			latest_per_batch = {}
			for child in mop_balance_table:
				if child["item_code"][0] not in ["M", "F"]:
					continue
				# Per-finding-category gate.
				if is_loss_booking_blocked(
					child["item_code"], booking_map, category_map
				):
					continue
				# Blanket per-material flag.
				if variant_map.get(child["item_code"]) in blocked_variants:
					continue
				# Customer-supplied finding: a finding on a Customer Goods batch that
				# came in on a Customer Goods Received Stock Entry or a Purchase Receipt
				# never carries loss. Skipped, never thrown on -- company metal absorbs
				# the share instead. See customer_finding_loss_gate.
				if is_customer_goods_finding_blocked(
					child["batch_no"], blocked_cg_finding_batches
				):
					continue
				latest_per_batch[(child["item_code"], child["batch_no"])] = child

			total_qty = 0
			for key, child in latest_per_batch.items():
				total_qty += child["qty"]
				sum_qty[key] = {
					"item_code": child["item_code"],
					"qty": child["qty"],
					"batch_no": child["batch_no"],
					"manufacturing_work_order": mwo,
					"manufacturing_operation": opt,
					"pcs": child["pcs"],
					"proportionally_loss": 0.0,
					"received_gross_weight": 0.0,
				}
			data = list(sum_qty.values())

			# -------------------------------------------------------------------------
			# Prepare data and calculation proportionally devide each row based on each qty.
			# Normalised by item-code prefix, not by row.stock_uom: stock_uom is a
			# read_only fetch_from field that is not reqd, so a row written with
			# flags.ignore_links, with a blank item_code, or straight through
			# frappe.db.set_value carries no UOM — and `!= "Carat"` would then count a
			# carat qty as grams, a silent 5x under-deduction. get_loss_qty_in_grams
			# keys on the item_code Link itself, which is reqd, and is already what
			# validate_loss_tables_required and validate_manually_book_loss_details use
			# to gate this same document.
			total_mannual_loss = 0
			if len(doc.manually_book_loss_details) > 0:
				for row in doc.manually_book_loss_details:
					if row.manufacturing_work_order == mwo:
						total_mannual_loss += get_loss_qty_in_grams(
							row.item_code, row.proportionally_loss
						)

			loss = flt(flt(gwt, 3) - flt(r_gwt, 3) - flt(total_mannual_loss, 3), 3)

			ms_consum = 0
			ms_consum_book = 0
			if loss < 0:
				ms_consum = abs(round(loss, 2))

			# Flat split, no ownership priority: every row loses the same share of its
			# MOP balance whatever its inventory type -- Regular Stock, Pure Metal and
			# Customer Goods alike. One tier is the legacy proportional split row for
			# row, and tiered_allocate owns the precision-3 reconciliation: the booked
			# total equals flt(loss, 3) exactly, which validate_loss_tables_required
			# asserts against the gross_wt - received_gross_wt baseline (within 0.0005).
			if total_qty != 0 and loss > 0:
				allocations, _alloc_info = tiered_allocate(
					data,
					loss,
					rank_of=lambda e: 0,
					qty_of=lambda e: flt(e["qty"]),
					precision=3,
					key_of=lambda e: (e["item_code"], e["batch_no"]),
				)
				for entry in data:
					booked = flt(
						allocations.get((entry["item_code"], entry["batch_no"])), 3
					)
					entry["proportionally_loss"] = booked
					entry["received_gross_weight"] = (
						flt(entry["qty"] - booked, 3) if booked else 0
					)
					entry["main_slip_consumption"] = 0
			elif total_qty != 0 and ms_consum:
				# Gain: nothing is lost, the operation drew extra from the Main Slip.
				for entry in data:
					ms_consum_book = round((ms_consum * entry["qty"]) / total_qty, 4)
					entry["proportionally_loss"] = 0
					entry["received_gross_weight"] = 0
					entry["main_slip_consumption"] = ms_consum_book
			# -------------------------------------------------------------------------
		return data

	def _announce_customer_loss_posted(self):
		"""After a successful Receive submit, record which customer metal the loss was posted on.

		The note goes on the timeline as an Info comment and nowhere else -- no dialog,
		on save or on submit. It is written in the submit's own transaction, so a
		rollback discards it, and unlike a ``msgprint`` it also survives a queued submit.
		It is built from the posted Process Loss rows, not from the draft, so it names
		the scrap batch actually made.

		Advisory: it must never be able to fail the submit that posted the loss.
		"""
		try:
			rows = _posted_customer_loss_rows(self.name)
			if not rows:
				return

			entries = ", ".join(
				get_link_to_form("Stock Entry", name)
				for name in dict.fromkeys(row.stock_entry for row in rows)
			)
			message = (
				_(
					"Process Loss {0} moved customer-owned material to customer-owned scrap:"
				).format(entries)
				+ "<br><br>"
				+ "<br>".join(describe_customer_loss_posted(rows))
			)
			self.add_comment("Info", message)
		except frappe.QueryDeadlockError:
			# InnoDB has already rolled back the whole submit; swallowing this would let
			# on_submit carry on in a fresh transaction and commit half a submit.
			raise
		except Exception:
			frappe.log_error(
				title="Employee IR customer-loss announcement failed",
				reference_doctype=self.doctype,
				reference_name=self.name,
			)

	@frappe.whitelist()
	def get_summary_data(self):
		return get_summary_data(self)


def _posted_customer_loss_rows(employee_ir):
	"""Customer-owned produce rows of this IR's submitted Process Loss entry.

	Each produce row is paired with the consume row right before it: the builder emits
	one consume/produce pair per loss (``loss_stock_entry._build_combined_loss_se``).
	The scrap batch is on the row once ``batch_rename.create_child_batches`` has minted
	it; for a parent that module cannot extend, the Serial-and-Batch path minted it into
	the row's bundle instead.
	"""
	return frappe.db.sql(
		"""
		SELECT
			se.name AS stock_entry,
			produce.customer,
			produce.item_code AS loss_item,
			produce.t_warehouse AS warehouse,
			produce.qty,
			produce.stock_uom,
			COALESCE(
				NULLIF(produce.batch_no, ''),
				(
					SELECT MIN(sbe.batch_no)
					FROM `tabSerial and Batch Entry` sbe
					WHERE sbe.parent = produce.serial_and_batch_bundle
				)
			) AS scrap_batch,
			consume.item_code AS source_item,
			consume.batch_no AS source_batch
		FROM `tabStock Entry` se
		JOIN `tabStock Entry Detail` produce
			ON produce.parent = se.name AND produce.parenttype = 'Stock Entry'
		LEFT JOIN `tabStock Entry Detail` consume
			ON consume.parent = se.name
			AND consume.parenttype = 'Stock Entry'
			AND consume.idx = produce.idx - 1
			AND IFNULL(consume.s_warehouse, '') != ''
		WHERE se.employee_ir = %(employee_ir)s
			AND se.stock_entry_type = %(stock_entry_type)s
			AND se.auto_created = 1
			AND se.docstatus = 1
			AND IFNULL(produce.t_warehouse, '') != ''
			AND IFNULL(produce.s_warehouse, '') = ''
			AND IFNULL(produce.customer, '') != ''
			AND produce.inventory_type IN %(inventory_types)s
		ORDER BY se.name, produce.idx
		""",
		{
			"employee_ir": employee_ir,
			"stock_entry_type": PROCESS_LOSS_SE_TYPE,
			"inventory_types": CUSTOMER_INVENTORY_TYPES,
		},
		as_dict=True,
	)


# Set by prelock_receive_submit when the receive-delay rule already refuses the submit attempt.
RECEIVE_DELAY_REFUSED_FLAG = "receive_delay_refused_before_prelocks"


def prelock_receive_submit(eir, submitting=True):
	"""An Employee Receive SUBMIT takes its Tree / Series / Bin pre-locks before the guard's
	MOP/MWO block (lock_order RULE D), i.e. before Frappe names the document (a REST
	insert-and-submit: ``before_insert``) or locks its rows (a saved draft's submit:
	``check_if_latest``). Decided afresh on every attempt (the flag is per attempt); warn mode
	keeps the pre-guard placement inside ``on_submit_receive``. ``submitting``: False when the
	stored document is not a draft (a cancel or an update after submit takes no pre-locks).

	A receive the delay rule refuses (``validate_employee_ir_receive_delay``) takes no pre-locks:
	it is refused in ``before_submit`` with the same message, after the same checks as before,
	instead of first waiting up to 50 s for counters it will never use. The rule is read-only;
	without the pre-locks the guard only reads (``_blocks_now``), as before 11 Dec."""
	eir.flags[current_operation_guard.RECEIVE_PRELOCKS_FLAG] = False
	eir.flags[RECEIVE_DELAY_REFUSED_FLAG] = False
	if (
		submitting
		and eir.type == "Receive"
		and cint(eir.docstatus) == 1
		and current_operation_guard.enforcing()
	):
		# ignore_validate skips before_submit, and with it the delay rule.
		if not eir.flags.ignore_validate and receive_delay_refuses(eir):
			# C-06 still comes first, as in take_receive_prelocks: same refusal, same order.
			_validate_received_gross_wt(eir)
			eir.flags[RECEIVE_DELAY_REFUSED_FLAG] = True
			return
		take_receive_prelocks(eir)


def take_receive_prelocks(eir):
	"""Tree -> Series -> Bin pre-locks of an Employee Receive submit, in canonical order.

	The acquisitions ``on_submit_receive`` otherwise makes itself (lock_order RULE B / D): the
	casting and finding-repack trees, the naming counters of the Stock Entries the receive mints,
	then the Bins it draws on; every lock is re-entrant within the transaction. The rows' trees
	are resolved first because validate re-resolves them on the submit save as well: locking the
	trees the rows will carry keeps any tree from being taken after the work-order block.
	"""
	# C-06: the in-memory row check, before the first lock (also run in on_submit_receive).
	_validate_received_gross_wt(eir)
	resolve_receive_tree_numbers(eir)
	lock_trees_for_eir(eir)
	lock_finding_repack_trees(eir)
	department_wh, actor_wh = _receive_warehouses(eir)
	_lock_receive_series_and_bins(eir, department_wh, actor_wh)
	eir.flags[current_operation_guard.RECEIVE_PRELOCKS_FLAG] = True


def _receive_warehouses(eir):
	"""``(department_wh, actor_wh)`` of an Employee Receive: the department's Manufacturing
	warehouse and the employee's (or the subcontractor's)."""
	department_wh = frappe.db.get_value(
		"Warehouse",
		{
			"disabled": 0,
			"department": eir.department,
			"warehouse_type": "Manufacturing",
		},
	)
	if eir.subcontracting == "Yes":
		actor_wh = frappe.db.get_value(
			"Warehouse",
			{
				"disabled": 0,
				"company": eir.company,
				"subcontractor": eir.subcontractor,
				"warehouse_type": "Manufacturing",
			},
		)
	else:
		actor_wh = frappe.db.get_value(
			"Warehouse",
			{
				"disabled": 0,
				"employee": eir.employee,
				"warehouse_type": "Manufacturing",
			},
		)
	return department_wh, actor_wh


def _lock_receive_series_and_bins(eir, department_wh, actor_wh):
	"""Series then Bin pre-locks of an Employee Receive submit (lock_order RULE B).

	Canonical lock order for the EIR receive cascade: it mints several Stock Entries
	(per-operation metal injections + the combined Process Loss SE), each otherwise locking its
	Bins independently. Pin the Stock Entry series, then pre-lock the manufacturing-warehouse Bins
	this receive draws on, in sorted order, so concurrent EIR/SNC/PC submits acquire shared Bins
	in the same sequence. Loss-SE source Bins resolved later are still locked (in sorted order)
	by each SE's prelock_bins hook; create_loss_stock_entries reduces SREs in stock_lock_key
	order (RULE A).
	"""
	from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.main_slip_inject import (
		_resolve_source_warehouse_raw_material,
	)
	from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.receive_naming import (
		receive_mint_types,
	)
	from jewellery_erpnext.jewellery_erpnext.lock_order import (
		lock_bins,
		preallocate_stock_entry_counters,
	)

	pairs = [
		(getattr(r, "item_code", None), wh)
		for r in (eir.manually_book_loss_details + eir.employee_loss_details)
		for wh in (department_wh, actor_wh)
	]
	# The finding repack consumes tree metal out of the MSL warehouse and produces the findings
	# back into it, then the Material Transfer carries them to the department. Those Bins are
	# only reached at submit time, so they have to join this one sorted acquisition or they would
	# be taken out of sequence (lock_order RULE B).
	pairs += finding_bin_pairs(
		eir, _resolve_source_warehouse_raw_material(eir), department_wh
	)
	# C-01 (lock_order RULE F): pin the naming counter of each Stock Entry type this receive can
	# mint -- the per-(company x type) Document Naming Rule counter, or the tabSeries fallback --
	# BEFORE the Bins, and no other. A receive that mints nothing takes no naming lock at all,
	# and one that books only a Process Loss no longer waits for the Repack rule.
	# receive_mint_types is a superset of the mint sites; a Stock Entry it did not plan for is
	# taken NOWAIT by the before_naming guard.
	eir.flags.planned_stock_entry_types = preallocate_stock_entry_counters(
		eir.company, receive_mint_types(eir), plan_for=eir
	)
	lock_bins(pairs)


def _delete_issue_open_time_logs(eir):
	"""Employee Issue cancel: delete the OPEN time log(s) this Issue's submit opened on its row
	operations, and return their names.

	The submit opened one per operation (``batch_add_time_logs``): ``from_time`` = moments after
	``issue_submitted_on``, no ``to_time``, ``employee`` = the Issue's employee -- empty for a
	subcontracting Issue, whose holder is recorded on the operation instead (``for_subcontracting``
	+ ``subcontractor``). Leaving it would put the operation back to Not Started with a running
	timer.

	Only open rows of THIS Issue's holder are candidates: closed rows are earlier custody, and an
	open row of another holder is not this Issue's. Which candidates are this Issue's own is
	``current_operation_guard.issue_own_open_time_logs``'s decision: on a legacy operation another
	submitted Issue also lists (only the reviewed repair cancels those), the other Issue's running
	timer stays. The row operations are already locked by ``guard_cancel``, and its snapshot check
	refused the cancel if any of them was saved while it waited (every writer of an operation's
	time logs saves the operation), so a plain read of the time logs is current. The delete goes
	by primary key: record locks only, no gap locks on the time-log parent index that would make
	other operations' time-log inserts wait for this cancel.
	"""
	from jewellery_erpnext.jewellery_erpnext.lock_order import (
		lock_manufacturing_operations,
	)

	mops = sorted(
		{
			row.manufacturing_operation
			for row in eir.employee_ir_operations
			if row.manufacturing_operation
		}
	)
	if not mops:
		return []
	if eir.subcontracting == "Yes":
		employee = ""
		mops = sorted(
			name
			for name, op in lock_manufacturing_operations(mops).items()
			if cint(op.for_subcontracting)
			and (op.subcontractor or "") == (eir.subcontractor or "")
		)
		if not mops:
			return []
	else:
		employee = eir.employee or ""
	open_rows = {}
	for r in frappe.db.sql(
		"""
		SELECT name, parent, from_time FROM `tabManufacturing Operation Time Log`
		WHERE parent IN %(mops)s
			AND parenttype = 'Manufacturing Operation'
			AND parentfield = 'time_logs'
			AND to_time IS NULL
			AND IFNULL(employee, '') = %(employee)s
		ORDER BY name
		""",
		{"mops": mops, "employee": employee},
		as_dict=True,
	):
		open_rows.setdefault(r.parent, []).append(r)
	if not open_rows:
		return []
	others = current_operation_guard.other_submitted_issues(
		sorted(open_rows), exclude=eir.name
	)
	names = sorted(
		name
		for mop, rows in open_rows.items()
		for name in current_operation_guard.issue_own_open_time_logs(
			eir, rows, others.get(mop)
		)
	)
	if names:
		frappe.db.sql(
			"DELETE FROM `tabManufacturing Operation Time Log` "
			"WHERE name IN %(names)s AND to_time IS NULL",
			{"names": names},
		)
		for mop in mops:
			frappe.clear_document_cache("Manufacturing Operation", mop)
	return names


def _bulk_variant_of(item_codes):
	"""``{item_code: variant_of}`` in one round-trip.

	Replaces a per-row ``frappe.db.get_value("Item", ..., "variant_of")`` inside the
	loss append loop. Delegates to ``material_loss_gate.get_variant_of_map`` so the
	loss append loop and the per-material gate resolve ``variant_of`` through one
	code path.
	"""
	return get_variant_of_map(item_codes)


def _bulk_no_wastage_batches(batch_nos):
	"""Batches whose owning Customer is flagged ``custom_no_wastage``.

	Same answer as calling ``loss_stock_entry.batch_owner_no_wastage`` per row, in
	two round-trips instead of two per row.
	"""
	batch_nos = sorted({b for b in (batch_nos or []) if b})
	if not batch_nos:
		return set()
	batches = frappe.db.get_all(
		"Batch",
		filters={"name": ["in", batch_nos], "custom_customer": ["is", "set"]},
		fields=["name", "custom_customer"],
	)
	customers = sorted({b["custom_customer"] for b in batches if b["custom_customer"]})
	if not customers:
		return set()
	flagged = {
		c["name"]
		for c in frappe.db.get_all(
			"Customer",
			filters={"name": ["in", customers], "custom_no_wastage": 1},
			fields=["name"],
		)
	}
	return {b["name"] for b in batches if b["custom_customer"] in flagged}


def _validate_received_gross_wt(eir):
	"""Throw on a receive row with no Received Gross Wt for a non-zero Gross Wt.

	The same test, and message, as the one in ``on_submit_receive``'s row loop, run over every
	row before the receive takes any lock (C-06). Nothing in the cascade writes either weight
	on the document's rows, so the loop's copy can only agree.
	"""
	for row in eir.employee_ir_operations:
		if row.received_gross_wt == 0 and row.gross_wt != 0:
			frappe.throw(_("Row {0}: Received Gross Wt Missing").format(row.idx))


def create_operation_for_next_op(docname, employee_ir=None, gross_wt=0):
	new_mop_doc = frappe.copy_doc(
		frappe.get_doc("Manufacturing Operation", docname), ignore_no_copy=False
	)
	new_mop_doc.name = None
	new_mop_doc.department_issue_id = None
	new_mop_doc.status = "Not Started"
	new_mop_doc.department_ir_status = None
	new_mop_doc.department_receive_id = None
	new_mop_doc.prev_gross_wt = gross_wt
	new_mop_doc.employee_ir = employee_ir
	new_mop_doc.employee = None
	new_mop_doc.previous_mop = docname
	new_mop_doc.operation = None
	new_mop_doc.previous_se_data_updated = 0
	new_mop_doc.save()
	return new_mop_doc


@frappe.whitelist()
def get_manufacturing_operations(source_name, target_doc=None):
	require_doc_perm("Manufacturing Operation", source_name)
	if not target_doc:
		target_doc = frappe.new_doc("Employee IR")
	elif isinstance(target_doc, str):
		target_doc = frappe.get_doc(json.loads(target_doc))
	if not target_doc.get(
		"employee_ir_operations", {"manufacturing_operation": source_name}
	):
		operation = frappe.db.get_value(
			"Manufacturing Operation",
			source_name,
			[
				"gross_wt",
				"manufacturing_work_order",
				"diamond_wt",
				"diamond_pcs",
				"gemstone_wt",
				"gemstone_pcs",
			],
			as_dict=1,
		)
		target_doc.append(
			"employee_ir_operations",
			{
				"manufacturing_operation": source_name,
				"gross_wt": operation["gross_wt"],
				"manufacturing_work_order": operation["manufacturing_work_order"],
				"diamond_wt": operation.get("diamond_wt"),
				"diamond_pcs": operation.get("diamond_pcs"),
				"gemstone_wt": operation.get("gemstone_wt"),
				"gemstone_pcs": operation.get("gemstone_pcs"),
			},
		)
	# No tree_number here, deliberately. frappe's map_docs calls this mapper once per SELECTED
	# operation, so resolving the tree here would cost two extra queries per row of a dialog
	# that routinely loads dozens -- to fill a column that EmployeeIR.validate fills correctly
	# on the very next save. The scan handler, which adds one row at a time, does fill it.
	return target_doc


@frappe.whitelist()
def get_casting_group_operations(department, subcontracting, present_operations):
	"""Return the issue-eligible sibling MOP rows of the casting tree(s) already in this EIR.

	Powers the "Load Full Casting Tree" button: given the operations already present, resolve
	their MWOs' casting groups and return every still-at-casting sibling MOP not yet present, so
	one click completes the tree. Shares ``eligible_casting_group_mops`` with the submit-time
	completeness validator, so the button can never disagree with that check when it is enabled.

	Deliberately NOT gated by ``MOP Settings.enforce_full_casting_tree_reissue``: assembling a
	whole tree in one click is useful whether or not the rule is enforced, and gating it would
	only make the helper disappear exactly when someone turns the rule on to use it.
	"""
	require_doctype_perm("Manufacturing Operation", "read")
	from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.tree_casting import (
		eligible_casting_group_mops,
	)

	present = (
		json.loads(present_operations)
		if isinstance(present_operations, str)
		else (present_operations or [])
	)
	present = {p for p in present if p}
	if not present:
		return []

	mwo_names = frappe.get_all(
		"Manufacturing Operation",
		{"name": ["in", list(present)]},
		pluck="manufacturing_work_order",
	)
	groups = set(
		frappe.get_all(
			"Manufacturing Work Order",
			{"name": ["in", [m for m in mwo_names if m]]},
			pluck="casting_group",
		)
	)
	eligible = eligible_casting_group_mops(department, subcontracting, groups)
	return [m for m in eligible if m["manufacturing_operation"] not in present]


def create_qc_record(row, operation, employee_ir):
	item = frappe.db.get_value(
		"Manufacturing Operation", row.manufacturing_operation, "item_code"
	)
	category = frappe.db.get_value("Item", item, "item_category")
	template_based_on_cat = frappe.db.get_all(
		"Category MultiSelect", {"category": category}, pluck="parent"
	)
	templates = frappe.db.get_all(
		"Operation MultiSelect",
		{
			"operation": operation,
			"parent": ["in", template_based_on_cat],
			"parenttype": "Quality Inspection Template",
		},
		pluck="parent",
	)
	if not templates:
		frappe.msgprint(
			f"No Templates found for given category and operation i.e. {category} and {operation}"
		)
	for template in templates:
		# if frappe.db.sql(
		# 	f"""select name from `tabQC` where manufacturing_operation = '{row.manufacturing_operation}' and
		# 			quality_inspection_template = '{template}' and ((docstatus = 1 and status in ('Accepted', 'Force Approved')) or docstatus = 0)"""
		# ):
		QC = DocType("QC")
		query = (
			frappe.qb.from_(QC)
			.select(QC.name)
			.where(
				(QC.manufacturing_operation == row.manufacturing_operation)
				& (QC.quality_inspection_template == template)
				& (
					(
						(QC.docstatus == 1)
						& (QC.status.isin(["Accepted", "Force Approved"]))
					)
					| (QC.docstatus == 0)
				)
			)
		)
		qc_output = query.run(as_dict=True)
		if qc_output:
			continue
		doc = frappe.new_doc("QC")
		doc.manufacturing_work_order = row.manufacturing_work_order
		doc.manufacturing_operation = row.manufacturing_operation
		doc.received_gross_wt = row.received_gross_wt
		doc.employee_ir = employee_ir
		doc.quality_inspection_template = template
		doc.posting_date = frappe.utils.getdate()
		doc.save(ignore_permissions=True)


# timer code
def add_time_log(doc, args):
	doc = frappe.get_doc("Manufacturing Operation", doc)

	doc.status = args.get("status")
	last_row = []
	employees = args.get("employee")

	# if isinstance(employees, str):
	# 	employees = json.loads(employees)
	if doc.time_logs and len(doc.time_logs) > 0:
		last_row = doc.time_logs[-1]

	doc.reset_timer_value(args)
	if last_row and args.get("complete_time"):
		for row in doc.time_logs:
			if not row.to_time:
				row.update(
					{
						"to_time": get_datetime(args.get("complete_time")),
					}
				)
	elif args.get("start_time"):
		new_args = frappe._dict(
			{
				"from_time": get_datetime(args.get("start_time")),
			}
		)

		if employees:
			new_args.employee = employees
			doc.add_start_time_log(new_args)
		else:
			doc.add_start_time_log(new_args)

	if doc.status in ["QC Pending", "On Hold"]:
		# and self.status == "On Hold":
		doc.current_time = time_diff_in_seconds(last_row.to_time, last_row.from_time)

	doc.flags.ignore_validation = True
	doc.flags.ignore_permissions = True
	doc.save()


def batch_add_time_logs(self, mop_args_list):
	"""
	Batch update time logs and Manufacturing Operation fields via doc objects.
	mop_args_list: List of (mop_name, args) tuples.
	"""
	# Batch fetch minimal data for status check
	mop_names = [mop[0] for mop in mop_args_list]
	mop_docs = frappe.get_all(
		"Manufacturing Operation",
		filters={"name": ["in", mop_names]},
		fields=["name", "status"],
	)
	mop_dict = {d.name: d for d in mop_docs}
	full_docs = {}

	for mop_name, args in mop_args_list:
		doc_data = mop_dict.get(mop_name)
		if not doc_data:
			continue

		doc = full_docs.get(mop_name) or frappe.get_doc(
			"Manufacturing Operation", mop_name
		)
		full_docs[mop_name] = doc

		new_status = args.get("status")
		if new_status and doc.status != new_status:
			doc.status = new_status

		last_row = doc.time_logs[-1] if doc.time_logs else None
		doc.reset_timer_value(args)

		if args.get("complete_time") and last_row:
			for row in doc.time_logs:
				if not row.to_time:
					row.to_time = get_datetime(args.get("complete_time"))
					_calculation_time_log(doc, row, self)
					if is_without_so_mwo(doc.manufacturing_work_order):
						apply_without_so_working_time(doc, row, self.employee)
					break

		elif args.get("start_time"):
			employee = args.get("employee")

			new_time_log = frappe._dict(
				{
					"from_time": get_datetime(args.get("start_time")),
					"employee": employee,
				}
			)
			doc.add_start_time_log(new_time_log)

		if (
			doc.status in ["QC Pending", "On Hold"]
			and last_row
			and last_row.to_time
			and last_row.from_time
		):
			doc.current_time = time_diff_in_seconds(
				last_row.to_time, last_row.from_time
			)

	for doc in full_docs.values():
		doc.flags.ignore_validation = True
		doc.flags.ignore_permissions = True
		doc.save()


def validate_qc(self):
	pending_qc = []
	for row in self.employee_ir_operations:
		if not row.get("qc"):
			continue

		if frappe.db.get_value("QC", row.qc, "status") not in [
			"Accepted",
			"Force Approved",
		]:
			pending_qc.append(row.qc)

	if pending_qc:
		frappe.throw(
			_("Following QC are not approved </n> {0}").format(
				", ".join(row for row in pending_qc)
			)
		)


def get_hourly_rate(employee):
	hourly_rate = 0
	now_date = nowdate()
	start_date, end_date = get_first_day(now_date), get_last_day(now_date)
	shift = get_shift(employee, start_date, end_date)
	shift_hours = (
		frappe.utils.flt(frappe.db.get_value("Shift Type", shift, "shift_hours")) or 10
	)

	base = frappe.db.get_value("Employee", employee, "ctc")

	holidays = get_holidays_for_employee(employee, start_date, end_date)
	working_days = date_diff(end_date, start_date) + 1

	working_days -= len(holidays)

	total_working_days = working_days
	target_working_hours = frappe.utils.flt(shift_hours * total_working_days)

	if target_working_hours:
		hourly_rate = frappe.utils.flt(base / target_working_hours)

	return hourly_rate


def get_shift(employee, start_date, end_date):
	Attendance = frappe.qb.DocType("Attendance")

	shift = (
		frappe.qb.from_(Attendance)
		.select(Attendance.shift)
		.distinct()
		.where(
			(Attendance.employee == employee)
			& (Attendance.attendance_date.between(start_date, end_date))
			& (Attendance.shift.notnull())
		)
		.limit(1)
	).run(pluck=True)

	if shift:
		return shift[0]

	return ""


def get_holidays_for_employee(employee, start_date, end_date):
	from erpnext.setup.doctype.employee.employee import get_holiday_list_for_employee
	from hrms.utils.holiday_list import get_holiday_dates_between

	HOLIDAYS_BETWEEN_DATES = "holidays_between_dates"

	holiday_list = get_holiday_list_for_employee(employee)
	key = f"{holiday_list}:{start_date}:{end_date}"
	holiday_dates = frappe.cache().hget(HOLIDAYS_BETWEEN_DATES, key)

	if not holiday_dates:
		holiday_dates = get_holiday_dates_between(holiday_list, start_date, end_date)
		frappe.cache().hset(HOLIDAYS_BETWEEN_DATES, key, holiday_dates)

	return holiday_dates


@frappe.whitelist()
def calculation_time_log(doc, row, self):
	require_doctype_perm("Employee IR", "write")
	return _calculation_time_log(doc=doc, row=row, self=self)


def _calculation_time_log(doc, row, self):
	# calculation of from and to time
	if row.from_time and row.to_time:
		if get_datetime(row.from_time) > get_datetime(row.to_time):
			frappe.throw(
				_("Row {0}: From time must be less than to time").format(row.idx)
			)

		row_date = getdate(row.from_time)
		doc_date = getdate(self.date_time)

		checkin_doc = frappe.db.sql(
			"""
				SELECT name, log_type ,time
				FROM `tabEmployee Checkin`
				WHERE employee = %s
				AND DATE(time) BETWEEN %s AND %s
			""",
			(row.employee, row_date, doc_date),
			as_dict=1,
		)

		# frappe.throw(f"{checkin_doc}")
		out_time = ""
		in_time = ""
		default_shift = frappe.db.get_value("Employee", row.employee, "default_shift")
		# frappe.throw(f"{default_shift}")
		for emp in checkin_doc:
			if emp.log_type == "OUT" and get_datetime(emp.time) >= row.from_time:
				out_time = get_datetime(emp.time)
			if emp.log_type == "IN" and get_datetime(emp.time) <= row.to_time:
				in_time = get_datetime(emp.time)

		if out_time and in_time:
			out_time_min = (
				time_diff_in_hours(out_time, row.from_time) * 60 if out_time else 0
			)
			in_time_min = (
				time_diff_in_hours(row.to_time, in_time) * 60 if in_time else 0
			)

			# Time in minutes
			row.time_in_mins = out_time_min + in_time_min

			# Time in HH:MM format
			out_hours = time_diff(out_time, row.from_time)
			in_hours = time_diff(row.to_time, in_time)
			total_duration = out_hours + in_hours
			row.time_in_hour = str(total_duration)[:-3]

			# Time in days based on shift
			if default_shift:
				shift_hours = frappe.db.get_value(
					"Shift Type", default_shift, ["start_time", "end_time"]
				)
				total_shift_hours = time_diff(shift_hours[1], shift_hours[0])

				if total_duration >= total_shift_hours:
					row.time_in_days = total_duration / total_shift_hours

		else:
			# Time in minutes
			row.time_in_mins = time_diff_in_hours(row.to_time, row.from_time) * 60

			# Time in HH:MM format
			full_hours = time_diff(row.to_time, row.from_time)
			row.time_in_hour = str(full_hours)[:-2]

			# Time in days based on shift
			if default_shift:
				shift_hours = frappe.db.get_value(
					"Shift Type", default_shift, ["start_time", "end_time"]
				)

				total_shift_hours = time_diff(shift_hours[1], shift_hours[0])

				if full_hours >= total_shift_hours:
					row.time_in_days = full_hours / total_shift_hours


def _validate_fg_bom_field_value(row):
	"""Reject an entered FG BOM field value that doesn't match its configured type.

	Config field_type is otherwise only advisory (the grid value is free-text), so
	without this a non-numeric Int would silently coerce to 0 and an off-list Select
	would land verbatim on the BOM.
	"""
	value = (row.value or "").strip()
	if not value:
		return
	label = row.field_label or row.field_name
	ftype = row.field_type
	if ftype == "Int":
		if not value.lstrip("-").isdigit():
			frappe.throw(_("FG BOM Field '{0}' must be a whole number.").format(label))
	elif ftype in ("Float", "Currency"):
		try:
			float(value)
		except ValueError:
			frappe.throw(_("FG BOM Field '{0}' must be a number.").format(label))
	elif ftype == "Check":
		if value not in ("0", "1"):
			frappe.throw(_("FG BOM Field '{0}' must be 0 or 1.").format(label))
	elif ftype == "Date":
		try:
			getdate(value)
		except Exception:
			frappe.throw(
				_("FG BOM Field '{0}' must be a valid date (YYYY-MM-DD).").format(label)
			)
	elif ftype == "Select":
		opts = [o.strip() for o in (row.options or "").splitlines() if o.strip()]
		if opts and value not in opts:
			frappe.throw(
				_("FG BOM Field '{0}' must be one of: {1}.").format(
					label, ", ".join(opts)
				)
			)


def _get_mwo_subcategory(mwo):
	"""Subcategory of the FG item the MWO produces.

	Must mirror what create_finished_goods_bom stamps as the FG BOM's
	item_subcategory (the copy step matches on it): the FG item is the PMO's
	new_item when present (repair replacement), else the MWO item. Resolving it
	the same way here keeps capture and apply on the same subcategory.
	"""
	if not mwo:
		return None
	mwo_row = frappe.db.get_value(
		"Manufacturing Work Order",
		mwo,
		["item_code", "manufacturing_order"],
		as_dict=True,
	)
	if not mwo_row:
		return None
	fg_item = None
	if mwo_row.manufacturing_order:
		fg_item = frappe.db.get_value(
			"Parent Manufacturing Order", mwo_row.manufacturing_order, "new_item"
		)
	fg_item = fg_item or mwo_row.item_code
	if not fg_item:
		return None
	return frappe.db.get_value("Item", fg_item, "item_subcategory")


@frappe.whitelist()
def get_fg_bom_fields(operations):
	"""Resolve the configured FG BOM fields for an Employee IR Receive.

	`operations` is the employee_ir_operations rows (JSON). For each row we derive
	the FG item's subcategory from its MWO and pull the active FG BOM Field
	Configuration rows for that subcategory, one output row per configured field.
	"""
	require_doctype_perm("Manufacturing Work Order", "read")
	return _get_fg_bom_fields(operations=operations)


def _get_fg_bom_fields(operations):
	from jewellery_erpnext.jewellery_erpnext.doctype.fg_bom_field_configuration.fg_bom_field_configuration import (
		_get_active_fields_for_subcategory,
	)

	if isinstance(operations, str):
		operations = json.loads(operations or "[]")

	subcat_cache = {}
	seen = set()
	result = []
	for op in operations or []:
		mwo = op.get("manufacturing_work_order")
		mop = op.get("manufacturing_operation")
		if not mwo:
			continue
		if mwo not in subcat_cache:
			subcat_cache[mwo] = _get_mwo_subcategory(mwo)
		subcategory = subcat_cache[mwo]
		if not subcategory:
			continue
		for cfg in _get_active_fields_for_subcategory(subcategory):
			# One FG per subcategory -> show each configured field once, even when a
			# receive has several operations of the same subcategory. First operation
			# owns the row (the copy step matches on manufacturing_operation).
			key = (subcategory, cfg["field_name"])
			if key in seen:
				continue
			seen.add(key)
			result.append(
				{
					"manufacturing_operation": mop,
					"subcategory": subcategory,
					"field_label": cfg["field_label"],
					"field_name": cfg["field_name"],
					"field_type": cfg["field_type"],
					"options": cfg["options"],
					"is_mandatory": cfg["is_mandatory"],
					"fg_bom_field": cfg["fg_bom_field"],
				}
			)
	return result


def _resolve_work_orders(operations):
	"""Work order names for ``employee_ir_operations`` rows, in one round trip.

	``manufacturing_work_order`` is a read-only ``fetch_from`` of the operation on the
	child row, filled in by the server on save, so a freshly scanned or mapped row can
	reach us carrying only its Manufacturing Operation. Rows like that are resolved
	through their MOP rather than skipped -- dropping them would silently hide the
	field on exactly the entries a shop-floor user creates by scanning.
	"""
	mwos = set()
	missing_mops = set()
	for row in operations or []:
		mwo = row.get("manufacturing_work_order")
		if mwo:
			mwos.add(mwo)
		elif row.get("manufacturing_operation"):
			missing_mops.add(row["manufacturing_operation"])

	if missing_mops:
		for mop in frappe.get_all(
			"Manufacturing Operation",
			filters={"name": ["in", list(missing_mops)]},
			fields=["name", "manufacturing_work_order"],
		):
			if mop.manufacturing_work_order:
				mwos.add(mop.manufacturing_work_order)

	return mwos


@frappe.whitelist()
def get_repeat_work_orders(operations, operation, employee_ir=None):
	"""Work orders on this Receive that already completed a cycle at ``operation``.

	A cycle is counted as a *submitted* Employee IR Receive for the same work order
	at the same Department Operation. Deliberately keyed on
	(manufacturing_work_order, operation) and never on the Manufacturing Operation:
	``create_operation_for_next_op`` copies the MOP and saves a new one per cycle,
	so a MOP name carries no history.

	Returns the list rather than a bare flag so the form can name the offending
	work orders -- with one answer per document, knowing *which* one is rework is
	what makes the question answerable.
	"""
	require_doctype_perm("Employee IR", "read")
	return _get_repeat_work_orders(
		operations=operations, operation=operation, employee_ir=employee_ir
	)


def _get_repeat_work_orders(operations, operation, employee_ir=None):
	if isinstance(operations, str):
		operations = json.loads(operations or "[]")

	if not operation:
		return []

	mwos = _resolve_work_orders(operations)
	if not mwos:
		return []

	return _repeat_query(mwos, operation, employee_ir).run(
		pluck="manufacturing_work_order"
	)


def _repeat_query(mwos, operation, employee_ir=None):
	"""The prior-cycle lookup, split out so its predicates are testable without a DB."""
	EIR = DocType("Employee IR")
	EOP = DocType("Employee IR Operation")
	query = (
		frappe.qb.from_(EIR)
		.inner_join(EOP)
		.on(EOP.parent == EIR.name)
		.select(EOP.manufacturing_work_order)
		.distinct()
		.where(
			# docstatus == 1, not != 2: we are counting COMPLETED history, so a
			# draft or cancelled Receive must not make the next one look like rework.
			(EIR.docstatus == 1)
			& (EIR.type == "Receive")
			& (EIR.operation == operation)
			& (EOP.manufacturing_work_order.isin(sorted(mwos)))
		)
	)
	if employee_ir:
		# Save-after-submit would otherwise match the document against itself.
		query = query.where(EIR.name != employee_ir)
	return query
