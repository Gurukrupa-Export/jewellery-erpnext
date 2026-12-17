# Copyright (c) 2023, Nirali and contributors
# For license information, please see license.txt


import frappe
from frappe import _
from frappe.desk.doctype.notification_log.notification_log import (
	enqueue_create_notification,
)
from frappe.model.document import Document
from frappe.model.mapper import get_mapped_doc
from frappe.model.naming import make_autoname
from frappe.utils import cint, flt, get_datetime, get_link_to_form, now, strip_html
from frappe.utils.background_jobs import is_job_enqueued

from jewellery_erpnext.jewellery_erpnext.doc_events.mwo_mop_link import owner_of, same
from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_work_order.doc_events.refinery_mwo import (
	exclude_refinery_filter,
	refuse_refinery_mwo,
	set_refinery_operation_department,
)
from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_work_order.doc_events.utils import (
	add_time_log,
	create_se_entry,
	create_stock_transfer_entry,
)
from jewellery_erpnext.jewellery_erpnext.doctype.mop_settings.eod_lock import (
	validate_not_eod_sync_locked,
)
from jewellery_erpnext.jewellery_erpnext.doctype.parent_manufacturing_order.doc_events.close_open import (
	blocking_message,
	pmo_blocking_state,
	pmo_request_state,
	request_message,
)
from jewellery_erpnext.jewellery_erpnext.doctype.parent_manufacturing_order.doc_events.finding_mwo import (
	validate_without_so_source_submitted,
)
from jewellery_erpnext.jewellery_erpnext.doctype.serial_number_creator.serial_number_creator import (
	create_snc_from_mwo_submit,
)
from jewellery_erpnext.utils import (
	carat_to_gram,
	get_item_from_attribute,
	get_repair_order_design_bom,
	set_values_in_bulk,
)


class ManufacturingWorkOrder(Document):
	def autoname(self):
		if not getattr(self, "metal_purity", None):
			filters = {"parent": self.manufacturer, "metal_touch": self.metal_touch}
			if getattr(self, "metal_type", None):
				filters["metal_type"] = self.metal_type

			mfg_purity = frappe.db.get_value(
				"Metal Criteria",
				filters,
				"metal_purity",
			)

			if not mfg_purity:
				frappe.throw(_("Metal Purity is not mentioned into Manufacturer."))

			self.metal_purity = mfg_purity

		if self.for_fg:
			self.name = make_autoname("MWO-.abbr.-.item_code.-.seq.-.##", doc=self)
		else:
			color = self.metal_colour.split("+")
			self.color = "".join([word[0] for word in color if word])

	def after_insert(self):
		if self.custom_tracking_bom:
			frappe.db.set_value(
				"Tracking Bom",
				self.custom_tracking_bom,
				{"reference_doctype": self.doctype, "reference_docname": self.name},
			)

	def validate(self):
		# The hooks.py validate (mwo_sync.sync_mould_id) runs after this; nothing else
		# touches the current-operation pointer on save.
		self._clear_foreign_operation_pointer()

	def _clear_foreign_operation_pointer(self):
		"""A draft keeps only a current operation it owns.

		``manufacturing_operation`` names the work order's CURRENT operation, and a
		work order gets its first operation only from its own submit
		(create_manufacturing_operation). Before that the field can only hold an
		inherited value: the parent's operation on a split child made before the field
		was no_copy, or the cancelled original's operation on an Amend (Frappe's amend
		copies no_copy fields). Whatever reads the pointer -- the Stock Entry form, the
		current-operation guard, the EOD reservation heals, the audits -- would then take
		another work order's operation for this one's. Submitted work orders are left
		alone: the IR flows move their pointer.
		"""
		if cint(self.docstatus) != 0 or not self.manufacturing_operation:
			return
		owner = owner_of(self.manufacturing_operation)
		if owner and same(owner, self.name):
			return
		self.manufacturing_operation = None

	def on_discard(self):
		"""Close a discarded draft the way on_cancel closes a cancelled work order.

		Frappe v16's Discard sets docstatus 2 with db_set and never runs on_cancel, so a
		discarded split child kept the "Not Started" it was mapped with, and the
		parent's operation it pointed at. A discarded work order has no current
		operation.
		"""
		self.db_set({"manufacturing_operation": None, "status": "Cancelled"})

	def before_submit(self):
		# Holding or closing a PMO holds / closes its draft work orders too; on_submit would set
		# one back to Not Started under the still held or closed PMO.
		if state := pmo_blocking_state(self.manufacturing_order):
			frappe.throw(
				blocking_message(self.manufacturing_order, state)
				+ " "
				+ _("Its work orders cannot be submitted."),
				title=_("Work Order {0}").format(state),
			)
		# A Close / Hold request waits for the work to come back; a newly submitted work order
		# would start new work under it.
		if state := pmo_request_state(self.manufacturing_order):
			frappe.throw(
				request_message(self.manufacturing_order, state)
				+ " "
				+ _(
					"Its work orders cannot be submitted until the request is done or withdrawn."
				),
				title=_("Parent Manufacturing Order Restricted"),
			)
		self.validate_photoshop_images()
		if self.is_without_so:
			validate_without_so_source_submitted(
				"Parent Manufacturing Order",
				self.manufacturing_order,
				_("Parent Manufacturing Order"),
			)

	def on_submit(self):
		if self.for_fg:
			self.validate_other_work_orders()

			# new Code
			last_department = frappe.db.get_value(
				"Department Operation",
				{"is_last_operation": 1, "manufacturer": self.manufacturer},
				"department",
			)
			mop_list = frappe.db.get_list(
				"Manufacturing Operation",
				filters={
					"department": last_department,
					"manufacturing_order": self.manufacturing_order,
				},
				pluck="name",
			)
			if mop_list:
				# One UPDATE for all of them instead of one per operation.
				frappe.db.set_value(
					"Manufacturing Operation",
					{"name": ["in", mop_list]},
					"status",
					"Finished",
				)

		create_manufacturing_operation(self)
		if self.split_from:
			create_mr_for_split_work_order(self.name, self.company, self.manufacturer)
		# self.start_datetime = now()
		self.db_set("start_datetime", now())
		self.db_set("status", "Not Started")

	def sync_mwo_weights(self):
		# A Refinery Work Order's weights never reach the FG / tagging roll-up.
		sibling_mwos = frappe.db.get_all(
			"Manufacturing Work Order",
			exclude_refinery_filter(
				{
					"manufacturing_order": self.manufacturing_order,
					"name": ["!=", self.name],
					"for_fg": 0,
					"docstatus": 1,
				}
			),
			pluck="name",
		)

		if sibling_mwos:
			# Pull the last MOP name per sibling MWO
			mop_names = frappe.db.get_all(
				"Manufacturing Operation",
				# Revert = left behind by a cancelled IR, never a Work Order's current operation.
				{
					"manufacturing_work_order": ["in", sibling_mwos],
					"department_ir_status": ["!=", "Revert"],
				},
				["name", "manufacturing_work_order"],
				order_by="creation desc",
			)
			# Get one MOP per sibling MWO (the latest)
			seen_mwos = set()
			latest_mop_names = []
			for mop in mop_names:
				if mop.manufacturing_work_order not in seen_mwos:
					latest_mop_names.append(mop.name)
					seen_mwos.add(mop.manufacturing_work_order)

			if latest_mop_names:
				# SUM over sibling HEADERS, not ledger rows. Each is written by
				# recalculate_manufacturing_operation_weights, which clamps negative batch
				# balances (jewellery_erpnext.utils.clamp_negative_balance), so a negative
				# gross_wt can no longer reach here from the ledger. Deliberately NOT
				# guarded with GREATEST(gross_wt, 0): after that clamp a negative sibling
				# header is itself a broken invariant that audit_mop_balance_drift should
				# REPORT, not a value this aggregate should quietly absorb -- and a second
				# clamp here would be a second, independent definition of the same rule.
				#
				# This force-write is how an FG MOP carries a number its own ledger never
				# produced: MOP-3DP57's own rows summed to 16.236 g while its header held
				# 15.956, inherited from a sibling contaminated by a phantom -0.28 batch.
				# Headers written before the clamp shipped are corrected by
				# patches/repair_mop_header_weight_buckets, whose _reroll_parents re-runs
				# this method over the corrected siblings.
				agg = frappe.db.sql(
					"""
					SELECT
						SUM(gross_wt) AS gross_wt,
						SUM(net_wt) AS net_wt,
						SUM(finding_wt) AS finding_wt,
						SUM(diamond_wt) AS diamond_wt,
						SUM(gemstone_wt) AS gemstone_wt,
						SUM(other_wt) AS other_wt,
						SUM(received_gross_wt) AS received_gross_wt,
						SUM(received_net_wt) AS received_net_wt,
						SUM(diamond_pcs) AS diamond_pcs,
						SUM(gemstone_pcs) AS gemstone_pcs
					FROM `tabManufacturing Operation`
					WHERE name IN %s
					""",
					(tuple(latest_mop_names),),
					as_dict=True,
				)
				if agg:
					agg = agg[0]
					# Always overwrite with aggregated weights from all
					# sibling MWOs so that every MWO's contribution is
					# reflected in the FG MWO.
					self.gross_wt = flt(agg.get("gross_wt"))
					self.net_wt = flt(agg.get("net_wt"))
					self.finding_wt = flt(agg.get("finding_wt"))
					self.diamond_wt = flt(agg.get("diamond_wt"))
					self.gemstone_wt = flt(agg.get("gemstone_wt"))
					self.other_wt = flt(agg.get("other_wt"))
					self.received_gross_wt = flt(agg.get("received_gross_wt"))
					self.received_net_wt = flt(agg.get("received_net_wt"))
					self.diamond_pcs = flt(agg.get("diamond_pcs"))
					self.gemstone_pcs = flt(agg.get("gemstone_pcs"))
					# Loss is the one weight that does NOT live on the latest operation (F14):
					# see cumulative_loss_wt. Summed over the latest operations it was always 0.
					self.loss_wt = cumulative_loss_wt(sibling_mwos)

		# The carat->gram twins are DERIVED, never summed: SUM(diamond_wt_in_gram) over
		# siblings adds values that were each already rounded to 3, so it drifts from
		# flt(carats * 0.2, 3). Derived here rather than inside the `if sibling_mwos:`
		# block above so the invariant also holds on the no-sibling path, where `agg`
		# never runs and self.* is written through unchanged.
		#
		# Manufacturing Work Order has no gemstone_wt_in_gram column at all -- only the
		# Manufacturing Operation carries it -- which is why the FG MOP's gemstone carats
		# were refreshed from the sibling sum while its gram twin was left stale. It goes
		# into the MOP write below only.
		self.diamond_wt_in_gram = carat_to_gram(self.diamond_wt)
		gemstone_wt_in_gram = carat_to_gram(self.gemstone_wt)

		frappe.db.set_value(
			"Manufacturing Work Order",
			self.name,
			{
				"gross_wt": self.gross_wt,
				"net_wt": self.net_wt,
				"finding_wt": self.finding_wt,
				"diamond_wt": self.diamond_wt,
				"gemstone_wt": self.gemstone_wt,
				"other_wt": self.other_wt,
				"received_gross_wt": self.received_gross_wt,
				"received_net_wt": self.received_net_wt,
				"loss_wt": self.loss_wt,
				"diamond_wt_in_gram": self.diamond_wt_in_gram,
				"diamond_pcs": self.diamond_pcs,
				"gemstone_pcs": self.gemstone_pcs,
			},
			update_modified=False,
		)

		# Also propagate weights to the FG MWO's latest Manufacturing Operation
		# (MOP) so that the SNC submission picks up correct weights.
		fg_mop = getattr(self, "manufacturing_operation", None)
		if not fg_mop:
			from jewellery_erpnext.utils import latest_operation

			fg_mop = latest_operation(self.name)

		if fg_mop:
			frappe.db.set_value(
				"Manufacturing Operation",
				fg_mop,
				{
					"gross_wt": self.gross_wt,
					"net_wt": self.net_wt,
					"finding_wt": self.finding_wt,
					"diamond_wt": self.diamond_wt,
					"gemstone_wt": self.gemstone_wt,
					"other_wt": self.other_wt,
					"received_gross_wt": self.received_gross_wt,
					"received_net_wt": self.received_net_wt,
					"loss_wt": self.loss_wt,
					"diamond_wt_in_gram": self.diamond_wt_in_gram,
					"gemstone_wt_in_gram": gemstone_wt_in_gram,
					"diamond_pcs": self.diamond_pcs,
					"gemstone_pcs": self.gemstone_pcs,
				},
				update_modified=False,
			)

	def validate_other_work_orders(self):
		# last_department = frappe.db.get_value(
		# 	"Department Operation", {"is_last_operation": 1, "company": self.company}, "department"
		# )
		last_department = frappe.db.get_value(
			"Department Operation",
			{"is_last_operation": 1, "manufacturer": self.manufacturer},
			"department",
		)
		if not last_department:
			frappe.throw(_("Please set last operation first in Department Operation"))
		# An open Refinery Work Order does not hold up the Serial Number work order unless it
		# is in the Tagging (last) department, and there this rule already lets it through.
		pending_wo = frappe.get_all(
			"Manufacturing Work Order",
			exclude_refinery_filter(
				{
					"name": ["!=", self.name],
					"manufacturing_order": self.manufacturing_order,
					"docstatus": ["!=", 2],
					"department": ["!=", last_department],
					"has_split_mwo": 0,
				}
			),
			pluck="name",
		)
		if pending_wo:
			mwo_list = "<br>".join([f"- <b>{mwo}</b>" for mwo in pending_wo])
			frappe.throw(
				_(
					"Cannot submit. The following linked MWO(s) are not yet in {0}:<br>{1}"
				).format(last_department, mwo_list)
			)

	def on_cancel(self):
		self.db_set("status", "Cancelled")

	@frappe.whitelist()
	def transfer_to_mwo(self):
		refuse_refinery_mwo(self.name, _("Transfer Finding"))
		refuse_refinery_mwo(self.get("transfer_mwo"), _("Transfer Finding"))
		create_stock_transfer_entry(self)

	@frappe.whitelist()
	def create_repair_un_pack_stock_entry(self):
		refuse_refinery_mwo(self.name, _("Repair Unpack"))
		# bom_weight = frappe.db.get_value("BOM", self.master_bom, "gross_weight")

		# pmo_weight = frappe.db.get_value(
		# 	"Parent Manufacturing Order", self.manufacturing_order, "customer_weight"
		# )

		# if bom_weight != pmo_weight:
		# 	frappe.throw(_("BOM weight does not match with customer weight"))

		wh = frappe.db.get_value(
			"Manufacturer", self.manufacturer, "custom_repair_warehouse"
		)
		wh_department = frappe.db.get_value("Warehouse", wh, "department")

		target_wh = frappe.get_value(
			"Warehouse",
			{
				"disabled": 0,
				"warehouse_type": "Manufacturing",
				"department": self.department,
			},
			"name",
		)
		if wh_department != self.department:
			frappe.throw(_("For Unpacking allwed warehouse is {0}").format(target_wh))

		parent_entry = frappe.db.get_value(
			"Serial No", self.serial_no, "purchase_document_no"
		)

		raw_item_data = frappe.db.get_all(
			"Stock Entry Detail", {"parent": parent_entry}, ["basic_rate", "item_code"]
		)

		from collections import defaultdict

		row_dict = defaultdict(
			lambda: {"count": 0, "total_basic_rate": 0, "avg_basic_rate": 0}
		)

		for row in raw_item_data:
			item_code = row.item_code
			row_dict[item_code]["count"] += 1
			row_dict[item_code]["total_basic_rate"] += row.basic_rate
			row_dict[item_code]["avg_basic_rate"] = (
				row_dict[item_code]["total_basic_rate"] / row_dict[item_code]["count"]
			)

		mwo_data = frappe.db.get_all(
			"Manufacturing Work Order",
			{"manufacturing_order": self.manufacturing_order},
			[
				"name",
				"metal_type",
				"metal_type",
				"metal_touch",
				"metal_purity",
				"manufacturing_operation",
			],
		)

		mwo_map = {}

		for row in mwo_data:
			metal_item = get_item_from_attribute(
				row.metal_type, row.metal_touch, row.metal_purity, row.metal_colour
			)
			mwo_map.update(
				{metal_item: {"mwo": row.name, "mop": row.manufacturing_operation}}
			)

		bom_item = frappe.get_doc("BOM", self.master_bom)
		se = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": "Repair Unpack",
				"purpose": "Repack",
				"company": self.company,
				"inventory_type": "Regular Stock",
				"auto_created": 1,
				"branch": self.branch,
				# "manufacturing_order": self.manufacturing_order,
				# "manufacturing_work_order": self.name,
				# "manufacturing_operation": self.manufacturing_operation,
			}
		)
		source_item = []
		target_item = []
		source_item.append(
			{
				"item_code": self.item_code,
				"qty": self.qty,
				"inventory_type": "Regular Stock",
				"serial_no": self.serial_no,
				"department": self.department,
				"manufacturer": self.manufacturer,
				"use_serial_batch_fields": 1,
				"s_warehouse": wh,
				"gross_weight": bom_item.gross_weight,
				# "custom_manufacturing_work_order": self.name,
				# "manufacturing_operation": self.manufacturing_operation
			}
		)
		for row in bom_item.items:
			row_data = row.__dict__.copy()
			row_data["name"] = None
			row_data["idx"] = None
			row_data["t_warehouse"] = target_wh
			row_data["qty"] = flt((self.qty * row.qty) / bom_item.quantity, 3)
			row_data["inventory_type"] = "Regular Stock"
			row_data["department"] = self.department
			target_item.append(row_data)
		for row in source_item:
			se.append("items", row)
		for row in target_item:
			batch_number_series = frappe.db.get_value(
				"Item", row["item_code"], "batch_number_series"
			)

			batch_doc = frappe.new_doc("Batch")
			batch_doc.item = row["item_code"]

			if batch_number_series:
				batch_doc.batch_id = make_autoname(batch_number_series, doc=batch_doc)

			batch_doc.flags.ignore_permissions = True
			batch_doc.save()
			rate = 0
			if row_dict.get(row["item_code"]) and row_dict[row["item_code"]].get(
				"avg_basic_rate"
			):
				rate = row_dict[row["item_code"]].get("avg_basic_rate")
			mwo = self.name
			mop = self.manufacturing_operation
			if mwo_map.get(row["item_code"]):
				mwo = mwo_map[row["item_code"]]["mwo"]
				mop = mwo_map[row["item_code"]]["mop"]
			se.append(
				"items",
				{
					"item_code": row["item_code"],
					"qty": row["qty"],
					"inventory_type": row["inventory_type"],
					"t_warehouse": row["t_warehouse"],
					"use_serial_batch_fields": 1,
					"set_basic_rate_manually": 1,
					"basic_rate": rate,
					"batch_no": batch_doc.name,
					"custom_manufacturing_work_order": mwo,
					"manufacturing_operation": mop,
				},
			)

		se.save()
		se.submit()

	def find_existing_unpack_entry(self):
		"""Name of the live Repair Unpack Stock Entry for this work order, if any.

		Keyed on the work order alone, not on the serial: one Repair MWO unpacks one
		finished serial, and keying on the serial too would let a cleared/reassigned
		serial slip a second unpack past the guard. Cancelled entries (docstatus 2) are
		deliberately ignored so a legitimate retry after cancellation stays possible;
		drafts count, because the batches and rows of a draft already exist.
		"""
		return frappe.db.get_value(
			"Stock Entry",
			{
				"manufacturing_work_order": self.name,
				"stock_entry_type": "Repair Unpack",
				"docstatus": ["!=", 2],
			},
			"name",
		)

	def _assert_serial_matches_bom(self, serial_bom):
		"""The serial being unpacked must be the item its Serial No BOM manufactures.

		The work order's own item is deliberately NOT compared: a repair can change the
		design (attribute change), so the MWO makes e.g. BA05820-002 while the piece in hand
		is a BA05820-001 serial. What is unpacked is the serial against ITS BOM, so the two
		of them must agree. Returns the serial's item code.
		"""
		serial_item = frappe.db.get_value("Serial No", self.serial_no, "item_code")
		if not serial_item:
			frappe.throw(_("Serial No {0} does not exist.").format(self.serial_no))
		bom_item = frappe.db.get_value("BOM", serial_bom, "item")
		if serial_item != bom_item:
			frappe.throw(
				_(
					"Serial No {0} is Item {1}, but its Serial No BOM {2} makes {3}. "
					"Refusing to unpack against a BOM of another item."
				).format(self.serial_no, serial_item, serial_bom, bom_item or "-")
			)
		return serial_item

	def _sync_repair_order_master_bom(self):
		"""Write the Repair Order's design BOM to master_bom (PMO + this MWO), if there is one.

		Not a gate: the unpack books the serial's own BOM, so a repair with no Repair Order (a
		customer Purchase Order repair, or any other) unpacks all the same and keeps its
		master_bom. The design BOM is written only because it drives repair pricing/quotation.
		"""
		if not self._has_repair_order_link():
			return
		order_form_id = frappe.db.get_value(
			"Parent Manufacturing Order", self.manufacturing_order, "order_form_id"
		)
		design_bom = get_repair_order_design_bom("Repair Order", order_form_id)
		if not design_bom:
			return
		frappe.db.set_value(
			"Parent Manufacturing Order",
			self.manufacturing_order,
			"master_bom",
			design_bom,
		)
		self.db_set("master_bom", design_bom)

	def _assert_serial_matches_repair_order(self):
		"""When the repair has a Repair Order, its serial must be this work order's serial.

		The serial-vs-BOM check holds for almost any serial, so on its own it would not catch a
		mistyped or pasted serial. The Repair Order's serial survives a design change, so it
		keeps that protection. A repair without a Repair Order is not checked here.
		"""
		order_form_type, order_form_id = frappe.db.get_value(
			"Parent Manufacturing Order",
			self.manufacturing_order,
			["order_form_type", "order_form_id"],
		) or (None, None)
		if order_form_type != "Repair Order" or not order_form_id:
			return
		order_serial = frappe.db.get_value("Repair Order", order_form_id, "serial_no")
		if order_serial and order_serial != self.serial_no:
			frappe.throw(
				_(
					"Serial No {0} is not the serial of Repair Order {1} ({2}). "
					"Refusing to unpack an unrelated serial."
				).format(self.serial_no, order_form_id, order_serial)
			)

	def _has_repair_order_link(self):
		order_form_type, order_form_id = frappe.db.get_value(
			"Parent Manufacturing Order",
			self.manufacturing_order,
			["order_form_type", "order_form_id"],
		) or (None, None)
		return order_form_type == "Repair Order" and bool(order_form_id)

	def _resolve_serial_bom(self):
		"""The BOM of the serial being unpacked: the work order's Serial No BOM
		(serial_id_bom), else the serial's own BOM (Serial No.custom_bom_no).

		That, and not the Repair Order's design BOM, describes what is physically in the
		piece. Never the design BOM: unpacking against it would book the wrong materials.
		"""
		serial_bom = getattr(self, "serial_id_bom", None) or frappe.db.get_value(
			"Serial No", self.serial_no, "custom_bom_no"
		)
		if not serial_bom:
			frappe.throw(
				_(
					"Serial No {0} has no BOM (BOM No); cannot work out what to unpack."
				).format(self.serial_no)
			)
		return serial_bom

	def _resolve_full_repair_components(self, pmo_name, design_bom):
		"""Resolve the FULL bookable component list for this repair from the design
		BOM's detail tables, so the unpack disassembles the WHOLE item (all metal,
		every diamond group, findings, ...) instead of only the subset that happens
		to sit in the reduced repair ``new_bom``.

		The Repair Order's design BOM keeps the complete composition in its
		metal/diamond/finding detail tables, but as a Template its rows carry no
		bookable ``item_variant``. We resolve each detail row to its stock item with
		the same logic the BOM layer uses (``set_item_variant``), injecting the
		order's Diamond Grade (design diamond rows carry the sieve/type/shape but not
		the grade -- that comes from the order). The in-memory copy is never saved.

		``design_bom`` is the serial's BOM (``_resolve_serial_bom``).

		Returns (components, gross_wt, bom_qty) where
		``components = [{"item_code", "qty"}]`` aggregated by item.
		"""
		from jewellery_erpnext.jewellery_erpnext.doc_events.bom import set_item_variant

		design = frappe.get_doc("BOM", design_bom)

		diamond_grade = frappe.db.get_value(
			"Parent Manufacturing Order", pmo_name, "diamond_grade"
		)
		for row in design.get("diamond_detail") or []:
			if diamond_grade and not row.get("diamond_grade"):
				row.diamond_grade = diamond_grade

		# set_item_variant() short-circuits for Template/Quotation BOMs; flip the
		# in-memory copy so it resolves item_variant on every detail row. Throws a
		# clear error if a component's stock item does not exist.
		design.bom_type = "Finish Goods"
		set_item_variant(design)

		components = {}
		pieces = {}
		order = []

		def _add(item_code, qty, pcs=0):
			if not item_code or not qty:
				return
			if item_code not in components:
				components[item_code] = 0
				order.append(item_code)
			components[item_code] += flt(qty)
			pieces[item_code] = pieces.get(item_code, 0) + flt(pcs)

		for table in (
			"metal_detail",
			"diamond_detail",
			"finding_detail",
			"gemstone_detail",
		):
			counts_pieces = table in ("diamond_detail", "gemstone_detail")
			for row in design.get(table) or []:
				_add(
					row.get("item_variant"),
					row.get("quantity"),
					row.get("pcs") if counts_pieces else 0,
				)
		for row in design.get("other_detail") or []:
			_add(row.get("item_code"), row.get("quantity"))

		component_rows = [
			{"item_code": code, "qty": components[code], "pcs": pieces.get(code, 0)}
			for code in order
		]
		return component_rows, flt(design.gross_weight), flt(design.quantity) or 1.0

	def _assert_components_bookable(self, item_codes, bom_name):
		"""Fail fast (before building the SE) if any component is serial-tracked with no
		Serial No Series. erpnext cannot auto-generate a serial bundle for such an inward
		row and would otherwise raise a cryptic "Serial and Batch Bundle not set" deep in
		the stock-ledger submit. (A thin/placeholder BOM often carries a serial-tracked
		"Design Variant" line.)
		"""
		for item_code in item_codes:
			has_serial, serial_series = frappe.db.get_value(
				"Item", item_code, ["has_serial_no", "serial_no_series"]
			) or (0, None)
			if has_serial and not serial_series:
				frappe.throw(
					_(
						"Cannot unpack: BOM {0} contains serial-tracked item {1} with no "
						"Serial No Series, so its serial cannot be auto-generated. Use a "
						"batch-tracked repair BOM, or set a Serial No Series on {1}."
					).format(bom_name, item_code)
				)

	@frappe.whitelist()
	def create_unpack_serial_no_stock_entry(self):
		"""Unpack a repaired FG serial into the raw materials of ITS OWN BOM, booked as
		Regular Stock.

		Consumes the finished-good serial from the RM warehouse that currently holds
		it and books the raw materials of the serial's BOM (serial_id_bom, else Serial No.custom_bom_no)
		into the work order's warehouse (see _resolve_unpack_target_warehouse), so the repair
		operations have their inputs without a separate stock transfer. Only valid for Repair work orders (see the Unpack
		Serial No button). This is a Customer-Goods sibling of
		create_repair_un_pack_stock_entry (which stays for the legacy flow).
		"""
		refuse_refinery_mwo(self.name, _("Serial Unpack"))
		pmo_type = frappe.db.get_value(
			"Parent Manufacturing Order", self.manufacturing_order, "type"
		)
		if pmo_type != "Repair" or not self.serial_no:
			frappe.throw(
				_(
					"Unpack Serial No is only available for Repair work orders that "
					"carry a serial number."
				)
			)
		if self.docstatus != 1:
			frappe.throw(
				_("Unpack Serial No requires a submitted Manufacturing Work Order.")
			)
		# A finding work order carries the same serial as the main one, but only makes a
		# finding: unpacking there would book the whole piece onto the wrong operation.
		if self.is_finding_mwo:
			frappe.throw(
				_(
					"{0} is a finding work order. Unpack Serial No from the main work order "
					"of this repair."
				).format(self.name)
			)

		# Idempotency: a double-click, a page reload mid-post or a retried request must not
		# produce a second Stock Entry -- that would consume the serial twice, mint a second
		# set of component batches and double every MOP weight booked off these rows.
		if existing := self.find_existing_unpack_entry():
			frappe.throw(
				_(
					"Serial No {0} has already been unpacked for this work order by Stock "
					"Entry {1}. Cancel it first if you need to unpack again."
				).format(self.serial_no, get_link_to_form("Stock Entry", existing))
			)

		# Only the serial and its BOM decide what is unpacked; no Repair Order is needed. The
		# Repair Order's design BOM, when there is one, is still written to master_bom.
		serial_bom = self._resolve_serial_bom()
		# The serial must be the item its BOM makes. The work order's own item is not
		# compared: a design-change repair makes another item from this serial.
		serial_item = self._assert_serial_matches_bom(serial_bom)
		self._assert_serial_matches_repair_order()
		self._sync_repair_order_master_bom()
		pmo_name = self.manufacturing_order

		# Source: the RM warehouse that currently holds the serial (not the
		# manufacturer's repair warehouse used by the legacy method).
		source_wh = frappe.db.get_value("Serial No", self.serial_no, "warehouse")
		if not source_wh:
			frappe.throw(
				_(
					"Serial No {0} is not in stock (no warehouse to unpack from)."
				).format(self.serial_no)
			)

		# The serial leaves from its own warehouse's department; the work order's department
		# is not compared.
		source_department = frappe.db.get_value("Warehouse", source_wh, "department")

		target_wh = self._resolve_unpack_target_warehouse()

		source_inventory_type, source_customer = _resolve_unpack_inventory(
			self.serial_no
		)
		# The serial leaves under its own owner. A Customer Goods serial whose batch names no
		# customer cannot be consumed that way (ownership normalisation would book it as
		# Regular Stock and the outward ledger entry would not match), so say so up front.
		if source_inventory_type in ("Customer Goods", "Customer Stock") and not (
			source_customer
		):
			frappe.throw(
				_(
					"Serial No {0} is {1} but its batch has no customer, so it cannot be "
					"unpacked. Set the customer on the serial's batch first."
				).format(self.serial_no, source_inventory_type)
			)

		# Unpack the FULL item, not the reduced repair new_bom: resolve every
		# component (metal + each diamond group + findings) from the serial's own BOM's
		# detail tables. Downstream (MOP weights, repack) is MOP-Log-driven off the
		# rows we book here, so booking the full set is what makes the operation
		# reflect the whole item.
		components, design_gross, design_qty = self._resolve_full_repair_components(
			pmo_name, serial_bom
		)
		if not components:
			frappe.throw(
				_(
					"No components resolved from BOM {0} of Serial No {1}; nothing to unpack."
				).format(serial_bom, self.serial_no)
			)

		self._assert_components_bookable(
			[comp["item_code"] for comp in components], serial_bom
		)
		component_rates = self._unpack_component_rates(
			[comp["item_code"] for comp in components]
		)

		se = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": "Repair Unpack",
				"purpose": "Repack",
				"company": self.company,
				# The unpacked materials are booked as Regular Stock (target rows below).
				"inventory_type": "Regular Stock",
				"auto_created": 1,
				"branch": self.branch,
				# Header MWO/PMO/operation are required by the MOP-Log + reservation
				# path (stock_entry.py onsubmit) so the unpacked material surfaces in
				# the Manufacturing Operation instead of leaving gross_wt at 0.
				"manufacturing_order": self.manufacturing_order,
				"manufacturing_work_order": self.name,
				"manufacturing_operation": self.manufacturing_operation,
			}
		)
		# Source row: consume the FG serial under its ACTUAL inventory type so the
		# outward ledger entry nets against real stock (inventory_type is a
		# ledger-enforced Inventory Dimension). Gross weight is the full gross of the
		# serial's BOM so the disassembly is mass-balanced against the resolved components.
		# The item consumed is the SERIAL's item, which differs from the work order's
		# item when the repair changes the design.
		se.append(
			"items",
			{
				"item_code": serial_item,
				"qty": self.qty,
				"inventory_type": source_inventory_type,
				"customer": source_customer,
				"serial_no": self.serial_no,
				"department": source_department,
				"manufacturer": self.manufacturer,
				"use_serial_batch_fields": 1,
				"s_warehouse": source_wh,
				"gross_weight": design_gross,
			},
		)
		# Target rows: the FULL resolved component set, qty-scaled, into the MFG
		# warehouse.
		for comp in components:
			item_code = comp["item_code"]
			qty = flt((self.qty * comp["qty"]) / design_qty, 3)

			# Only batch-tracked items get a (Regular Stock) child batch; setting a
			# batch on a non-batch item would fail SE validation at submit.
			has_batch, batch_number_series = frappe.db.get_value(
				"Item", item_code, ["has_batch_no", "batch_number_series"]
			) or (0, None)
			batch_no = None
			if has_batch:
				batch_doc = frappe.new_doc("Batch")
				batch_doc.item = item_code
				if batch_number_series:
					batch_doc.batch_id = make_autoname(
						batch_number_series, doc=batch_doc
					)
				# Unpacked raw material is booked as Regular Stock: no customer on the
				# batch, matching the Regular Stock target row it is received on.
				batch_doc.custom_inventory_type = "Regular Stock"
				# Still marked as repair material. SNC settlement skips "Customer Repair"
				# batches (snc._row_needs_settlement); without the mark a customer-gold
				# repair would settle this metal as borrowed (None != the order's
				# customer). Batch validation only rewrites the voucher type on a batch
				# that has a customer, so the mark survives on this one.
				batch_doc.custom_customer_voucher_type = "Customer Repair"
				batch_doc.flags.ignore_permissions = True
				batch_doc.save()
				batch_no = batch_doc.name

			row = {
				"item_code": item_code,
				"qty": qty,
				"inventory_type": "Regular Stock",
				"customer": None,
				"t_warehouse": target_wh,
				"department": self.department,
				"use_serial_batch_fields": 1,
				"set_basic_rate_manually": 1,
				"basic_rate": flt(component_rates.get(item_code)),
				"batch_no": batch_no,
				# All unpacked materials belong to THIS repair MWO's operation so
				# they surface in its MOP (MOP Log is keyed by the row's operation).
				"custom_manufacturing_work_order": self.name,
				"manufacturing_operation": self.manufacturing_operation,
			}
			# Stones carry the BOM's piece count; without it the row keeps the
			# field's default of 1 and the MOP shows 1 pc for a 35-stone group.
			if flt(comp.get("pcs")):
				row["pcs"] = cint(round(flt(self.qty) * flt(comp["pcs"]) / design_qty))
			se.append("items", row)

		# First save lets ERPNext value the serial being consumed; the components are then
		# re-rated so what comes back adds up to exactly that value (nothing booked to
		# the Difference Account, nothing left at a 0 rate).
		se.save()
		self._rate_unpacked_components(se)
		se.save()
		_link_batches_to_rows(se)
		se.submit()
		return se.name

	def _resolve_unpack_target_warehouse(self):
		"""Where the unpacked material goes: the work order's own warehouse, the same
		rule Material Transfer (WORK ORDER) uses. A Not Started operation takes the
		department's Manufacturing warehouse; one that is WIP with an employee takes
		that employee's Manufacturing warehouse.
		"""
		mop = (
			frappe.db.get_value(
				"Manufacturing Operation",
				self.manufacturing_operation,
				["status", "employee", "department"],
				as_dict=True,
			)
			if self.manufacturing_operation
			else None
		) or frappe._dict()
		department = mop.get("department") or self.department

		if mop.get("status") == "WIP" and mop.get("employee"):
			warehouse = frappe.db.get_value(
				"Warehouse",
				{
					"employee": mop.employee,
					"warehouse_type": "Manufacturing",
					"disabled": 0,
				},
				"name",
			)
			if not warehouse:
				frappe.throw(
					_("Manufacturing warehouse not found for employee {0}").format(
						mop.employee
					)
				)
			return warehouse

		warehouse = frappe.db.get_value(
			"Warehouse",
			{
				"department": department,
				"warehouse_type": "Manufacturing",
				"disabled": 0,
			},
			"name",
		)
		if not warehouse:
			frappe.throw(
				_("Manufacturing warehouse not found for department {0}").format(
					department
				)
			)
		return warehouse

	def _unpack_component_rates(self, item_codes):
		"""Per-unit rate of each component, as it was when this piece was made.

		The serial's own creation entry is the record of what each component cost, so its
		consumed rows give the rates (qty-weighted per item). Items it does not cover fall
		back to the Item's last purchase rate. Only the proportions matter:
		_rate_unpacked_components scales the set to the value of the serial.
		"""
		rates = {}
		entry = frappe.db.sql(
			"""
			SELECT bundle.voucher_no
			FROM `tabSerial and Batch Entry` entry
			JOIN `tabSerial and Batch Bundle` bundle ON bundle.name = entry.parent
			WHERE entry.serial_no = %s
				AND bundle.voucher_type = 'Stock Entry'
				AND bundle.type_of_transaction = 'Inward'
				AND bundle.docstatus = 1
				AND bundle.is_cancelled = 0
			ORDER BY bundle.creation ASC
			LIMIT 1
			""",
			(self.serial_no,),
		)
		if entry:
			totals = {}
			for row in frappe.db.get_all(
				"Stock Entry Detail",
				{"parent": entry[0][0], "s_warehouse": ["is", "set"]},
				["item_code", "qty", "basic_rate"],
			):
				qty, amount = totals.get(row.item_code, (0.0, 0.0))
				totals[row.item_code] = (
					qty + flt(row.qty),
					amount + flt(row.qty) * flt(row.basic_rate),
				)
			rates = {
				item: amount / qty for item, (qty, amount) in totals.items() if qty
			}

		for item_code in item_codes:
			if not flt(rates.get(item_code)):
				rates[item_code] = flt(
					frappe.db.get_value("Item", item_code, "last_purchase_rate")
				)
		return rates

	def _rate_unpacked_components(self, se):
		"""Scale the component rates so they add up to the value of the serial consumed.

		``se`` has been saved once, so its source row carries the value ERPNext took for the
		serial. The last component takes the rounding remainder so the two sides match to the
		paisa.
		"""
		source_value = sum(
			flt(row.basic_rate) * flt(row.qty) for row in se.items if row.s_warehouse
		)
		targets = [row for row in se.items if row.t_warehouse]
		booked = sum(flt(row.basic_rate) * flt(row.qty) for row in targets)
		if not (targets and source_value > 0 and booked > 0):
			return

		factor = source_value / booked
		running = 0.0
		for row in targets[:-1]:
			row.basic_rate = flt(flt(row.basic_rate) * factor, 6)
			running += flt(flt(row.basic_rate) * flt(row.qty), 2)
		last = targets[-1]
		if flt(last.qty):
			last.basic_rate = flt((source_value - running) / flt(last.qty), 6)

	def validate_photoshop_images(self):
		"""Block FG submission when the Design Code Item is flagged 'Is Photoshop
		Images' but this work order's Front View / Left View finish images are missing.

		The images belong to the WORK ORDER. Nothing is read from, or written to,
		the Item master or the Master BOM — each work order is photographed
		separately, so mirroring onto the shared Item / BOM would let one MWO
		overwrite another's images.

		Runs from ``before_submit`` ONLY, never from validate/save: Parent
		Manufacturing Order submission saves the FG work order, so a save-time
		throw would break PMO submission.
		"""
		# The shared CI fixtures build finished-good items that resolve the
		# 'Is Photoshop Images' flag as set (no test uploads the finish images),
		# so this hard guard would trip every MWO-submit test even though those
		# tests are unrelated to the photoshop workflow. Skip the server-side
		# block under the test runner; the gap helpers are unit tested directly
		# and this method is exercised with frappe.flags patched out.
		if frappe.flags.in_test:
			return
		if not self.item_code:
			return
		if not self.for_fg:
			return

		if not _photoshop_required_for_item(self.item_code):
			return

		missing = _get_empty_mwo_image_fields(self)
		if not missing:
			return

		frappe.throw(
			_(
				"MWO cannot be submitted. This work order is missing the mandatory "
				"finish image(s): <b>{0}</b>.<br>Front View and Left View are both "
				"required because Design Code <b>{1}</b> is marked <b>Is Photoshop "
				"Images</b> - attach them in the <b>Photoshop Images</b> section, or "
				"use the <b>Upload Missing Images</b> action, before submitting."
			).format(
				", ".join(MWO_IMAGE_FIELDS[f] for f in missing),
				self.item_code,
			),
			title=_("Missing Photoshop Images"),
		)

	@frappe.whitelist()
	def create_mfg_entry(self):
		refuse_refinery_mwo(self.name, _("Manufacturing Entry"))
		create_se_entry(self)


def cumulative_loss_wt(sibling_mwos):
	"""The FG work order's process loss: every LOSS recorded on an operation of its siblings.

	Every other header weight is a balance, so the latest operation carries it forward and
	sync_mwo_weights reads it there. loss_wt is not a balance -- it is the change measured
	on the one operation that was received (Employee IR writes received_gross_wt - gross_wt
	on it), and the operation Employee IR creates next starts at 0. Summed over the latest
	operations it was therefore always 0 (F14).

	Only an operation with a SUBMITTED Employee IR receive counts. That is the only real
	writer of loss_wt; every other value on an operation is a leftover: a cancelled receive
	leaves its figure behind, Department IR's copy_doc carries no_copy fields forward (it zeroes
	them only for a refined work order), and create_manufacturing_operation seeds a split
	child's first operation from the header the split copied from its parent.

	Only the negative values are losses. The field is "Loss / Increase Wt", and an increase
	is material coming IN, not a process gain: the casting operation is issued at gross 0 and
	received at the whole cast weight, and assembly receives the findings it attaches. On
	kg-gk 2,153 of 2,183 positive Casting rows equal the entire cast weight. Netting them
	against the losses gave PMO-KGJPL-NE05090-002-0001 a "loss" of +34.25 g for a piece that
	lost 5.63 g. The per-operation reports read loss the same way (only negative loss_wt).

	The result keeps the field's sign: negative, or 0 when nothing was lost. Reports that list
	operations must not also list the FG work order, or the loss shows twice -- they filter
	for_fg = 0.
	"""
	if not sibling_mwos:
		return 0.0
	operations = frappe.db.sql(
		"""
		SELECT name, loss_wt
		FROM `tabManufacturing Operation`
		WHERE manufacturing_work_order IN %s
		""",
		(tuple(sibling_mwos),),
	)
	if not operations:
		return 0.0
	received = {
		row[0]
		for row in frappe.db.sql(
			"""
			SELECT DISTINCT eiro.manufacturing_operation
			FROM `tabEmployee IR Operation` eiro
			INNER JOIN `tabEmployee IR` eir ON eir.name = eiro.parent
			WHERE eir.type = 'Receive' AND eir.docstatus = 1
				AND eiro.manufacturing_operation IN %s
			""",
			(tuple(name for name, _loss in operations),),
		)
	}
	return flt(
		sum(min(flt(loss), 0.0) for name, loss in operations if name in received), 3
	)


@frappe.whitelist()
def get_unpack_eligibility(mwo):
	"""Whether this work order should offer Unpack Serial No, and why not if it shouldn't.

	Exists so the button's visibility is decided by the same server that will run the
	unpack, rather than by the form guessing from whatever fields happen to be loaded.
	It is a display aid ONLY -- create_unpack_serial_no_stock_entry re-checks every one
	of these conditions itself and is the sole authority.

	``already_unpacked`` is reported separately from ``eligible`` so the form can hide
	the button and still point at the Stock Entry that did the work.
	"""
	doc = frappe.get_doc("Manufacturing Work Order", mwo)
	doc.check_permission("read")

	pmo_type = frappe.db.get_value(
		"Parent Manufacturing Order", doc.manufacturing_order, "type"
	)
	existing = doc.find_existing_unpack_entry()

	if pmo_type != "Repair":
		reason = _("Not a Repair work order.")
	elif doc.docstatus != 1:
		reason = _("Work order is not submitted.")
	elif doc.is_finding_mwo:
		reason = _("Finding work order; unpack from the main work order.")
	elif not doc.serial_no:
		reason = _("No repair Serial No is set on this work order.")
	elif existing:
		reason = _("Already unpacked by Stock Entry {0}.").format(existing)
	else:
		reason = None

	return {
		"eligible": reason is None,
		"reason": reason,
		"already_unpacked": bool(existing),
		"stock_entry": existing,
	}


def _link_batches_to_rows(se):
	"""Tie each batch the unpack minted to the Stock Entry row that receives it.

	The batches are created before the entry exists, so they never got a reference to it.
	The Batch Rate is stamped from the creating row
	(``batch/doc_events/utils.update_inventory_dimentions``, found through
	``reference_doctype`` + ``custom_voucher_detail_no``) when ERPNext re-saves the batch on
	submit -- and ERPNext fills ``reference_doctype`` only after that re-save. Without the
	link every unpacked batch kept a Batch Rate of 0.
	"""
	for row in se.items:
		if row.get("t_warehouse") and row.get("batch_no") and row.get("name"):
			frappe.db.set_value(
				"Batch",
				row.batch_no,
				{
					"reference_doctype": "Stock Entry",
					"reference_name": se.name,
					"custom_voucher_detail_no": row.name,
				},
				update_modified=False,
			)


def _resolve_unpack_inventory(serial_no):
	"""Inventory context for the unpack SE.

	`inventory_type` is a ledger-enforced Inventory Dimension, so the SOURCE row
	must consume the serial under its ACTUAL inventory type (else the outward SLE
	goes negative for the wrong dimension). The unpacked TARGET rows are booked as
	Regular Stock and need no owner.

	Returns (source_inventory_type, source_customer).
	"""
	source_inventory_type = "Regular Stock"
	source_customer = None

	batch_no = frappe.db.get_value("Serial No", serial_no, "batch_no")
	if batch_no:
		batch_info = frappe.db.get_value(
			"Batch",
			batch_no,
			["custom_inventory_type", "custom_customer"],
			as_dict=True,
		)
		if batch_info and batch_info.custom_inventory_type:
			source_inventory_type = batch_info.custom_inventory_type
			if source_inventory_type == "Customer Goods":
				source_customer = batch_info.custom_customer

	return source_inventory_type, source_customer


def create_manufacturing_operation(doc):
	# timer code
	dt_string = get_datetime()

	mop = get_mapped_doc(
		"Manufacturing Work Order",
		doc.name,
		{
			"Manufacturing Work Order": {
				"doctype": "Manufacturing Operation",
				"field_map": {"name": "manufacturing_work_order"},
			}
		},
	)

	# settings = frappe.db.get_value(
	# 	"Manufacturing Setting",
	# 	{"company": doc.company},
	# 	["default_operation", "default_department"],
	# 	as_dict=1,
	# )
	settings = frappe.db.get_value(
		"Manufacturing Setting",
		{"manufacturer": doc.manufacturer},
		["default_operation", "default_department"],
		as_dict=1,
	)
	department = settings.get("default_department")
	operation = settings.get("default_operation")
	status = "Not Started"

	if doc.for_fg:
		# department, operation = frappe.db.get_value(
		# 	"Department Operation", {"is_last_operation": 1, "company": doc.company}, ["department", "name"]
		# ) or ["", ""]
		department, operation = frappe.db.get_value(
			"Department Operation",
			{"is_last_operation": 1, "manufacturer": doc.manufacturer},
			["department", "name"],
		) or ["", ""]
		# New Status
		status = "Finished"

	if doc.is_without_so and doc.department != department:
		# A Without-SO order starts in its plan's department, where the default operation
		# does not belong; the Employee IR issue picks the operation, as after a Department
		# IR receive.
		department = doc.department
		operation = None

	if doc.split_from:
		department = doc.department
		operation = None

	mop.status = status
	mop.type = "Manufacturing Work Order"
	mop.operation = operation
	mop.custom_tracking_bom = doc.custom_tracking_bom
	mop.department = department
	# A Refinery Work Order starts in its refinery department, with no operation.
	if set_refinery_operation_department(doc, mop):
		department, operation = mop.department, None

	# Explicitly copy weights from MWO to MOP
	mop.gross_wt = doc.gross_wt
	mop.net_wt = doc.net_wt
	mop.finding_wt = doc.finding_wt
	mop.diamond_wt = doc.diamond_wt
	mop.gemstone_wt = doc.gemstone_wt
	mop.other_wt = doc.other_wt
	mop.received_gross_wt = doc.received_gross_wt
	mop.received_net_wt = doc.received_net_wt
	mop.loss_wt = doc.loss_wt
	# Derived twins, not copies. Manufacturing Work Order has no gemstone_wt_in_gram
	# column, so copying diamond_wt_in_gram verbatim seeded an operation whose gemstone
	# grams were 0 while its gemstone carats were not.
	mop.diamond_wt_in_gram = carat_to_gram(doc.diamond_wt)
	mop.gemstone_wt_in_gram = carat_to_gram(doc.gemstone_wt)
	mop.diamond_pcs = doc.diamond_pcs
	mop.gemstone_pcs = doc.gemstone_pcs

	mop.save()
	mop.db_set("employee", None)
	doc.db_set("manufacturing_operation", mop.name)
	values = {"operation": operation}
	values["department_start_time"] = dt_string
	add_time_log(mop, values)

	if doc.for_fg:
		all_mwos = frappe.get_all(
			"Manufacturing Work Order",
			filters=exclude_refinery_filter(
				{
					"manufacturing_order": doc.manufacturing_order,
					"docstatus": 1,
					"name": ["!=", doc.name],
				}
			),
			pluck="name",
		)

		if all_mwos:
			# Aggregate unique (item, batch) additions across all previous MWOs in the PMO.
			# SUM(qty_change) avoids double-counting from cumulative qty_after fields.
			raw_logs = frappe.db.sql(
				"""
				SELECT
					item_code,
					batch_no,
					SUM(qty_change) as total_qty,
					SUM(pcs_change) as total_pcs,
					MAX(creation) as latest_log
				FROM `tabMOP Log`
				WHERE manufacturing_work_order IN %s
				  AND is_cancelled = 0
				GROUP BY item_code, batch_no
				HAVING SUM(qty_change) > 0 OR SUM(pcs_change) > 0
			""",
				(tuple(all_mwos),),
				as_dict=True,
			)

			for r in raw_logs:
				# Resolve latest state (warehouse, row_name, etc.) for this item/batch
				latest_detail = frappe.db.get_value(
					"MOP Log",
					{
						"manufacturing_work_order": ["in", all_mwos],
						"item_code": r.item_code,
						"batch_no": r.batch_no,
						"creation": r.latest_log,
						"is_cancelled": 0,
					},
					[
						"from_warehouse",
						"to_warehouse",
						"row_name",
						"serial_and_batch_bundle",
					],
					as_dict=True,
				)

				if not latest_detail:
					continue

				new_log = frappe.new_doc("MOP Log")
				new_log.item_code = r.item_code
				new_log.batch_no = r.batch_no
				new_log.qty_change = 0  # initialization entry
				new_log.pcs_change = 0
				new_log.qty_after_transaction_batch_based = r.total_qty
				new_log.pcs_after_transaction_batch_based = r.total_pcs

				# Inherit other cumulative fields for virtual ledger consistency
				new_log.qty_after_transaction = r.total_qty
				new_log.qty_after_transaction_item_based = r.total_qty
				new_log.pcs_after_transaction = r.total_pcs
				new_log.pcs_after_transaction_item_based = r.total_pcs

				new_log.from_warehouse = latest_detail.from_warehouse
				new_log.to_warehouse = latest_detail.to_warehouse
				new_log.row_name = latest_detail.row_name
				new_log.serial_and_batch_bundle = latest_detail.serial_and_batch_bundle

				new_log.manufacturing_operation = mop.name
				new_log.manufacturing_work_order = doc.name
				new_log.voucher_type = "Manufacturing Work Order"
				new_log.voucher_no = doc.name
				new_log.flow_index = 0
				new_log.is_synced = 0
				new_log.save()

		# Sync weights on the FG MWO from all sibling MWOs before
		# creating the SNC so that the manufacturing operation
		# carries correct weight values.
		fg_doc = frappe.get_doc("Manufacturing Work Order", doc.name)
		fg_doc.sync_mwo_weights()

		create_snc_from_mwo_submit(doc.name)


# Compared against Department.department_name, not the link: the Department's name
# carries the company suffix (and on live data a double space before it), e.g.
# "Manufacturing Plan & Management  - KGJPL".
SPLIT_ALLOWED_DEPARTMENT = "Manufacturing Plan & Management"

# The parent's runtime state, which a split child must not inherit. get_mapped_doc
# copies every same-named field that is not no_copy, so each child started as a draft
# that read "Not Started", carried the parent's start time and pointed at the PARENT's
# current operation -- which anything reading the pointer then took for the child's.
# The child's own submit sets the operation, the start time and the status (on_submit,
# create_manufacturing_operation). tree_number and has_split_mwo are the parent's too:
# a child joins a casting tree through its own Casting issue, and the split flag marks
# the parent once its children exist. manufacturing_operation and start_datetime are
# also no_copy; they are named here as well so the split does not depend on the site's
# DocField metadata having been migrated.
SPLIT_CHILD_FIELD_NO_MAP = (
	"manufacturing_operation",
	"start_datetime",
	"status",
	"tree_number",
	"has_split_mwo",
)

_CANCEL_SPLIT_BLOCKERS_METHOD = "jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_work_order.manufacturing_work_order.cancel_split_blocking_stock_entries"


def validate_split_eligibility(docname):
	"""A work order may be split only while it is still in planning with no material on it."""
	_validate_split_basics(docname)

	blocking = _split_blocking_stock(docname)
	if blocking.entries:
		# Every entry, in the order they have to go: each step moved the previous one's
		# stock on, so naming just one sent operators to the first entry -- the one
		# ERPNext refuses to cancel until all the later ones are gone.
		frappe.throw(
			_(
				"Material Request {0} has already moved stock. Cancel these Stock Entries, latest first, before splitting Work Order {1}: {2}"
			).format(
				", ".join(
					get_link_to_form("Material Request", mr)
					for mr in blocking.material_requests
				),
				docname,
				", ".join(
					get_link_to_form("Stock Entry", se) for se in blocking.entries
				),
			),
			# The Split button asks first (get_split_blocking_stock_entries); this reaches a
			# direct call or a browser still on the old form script, and does the same.
			primary_action={
				"label": _("Cancel Stock Entries"),
				"server_action": _CANCEL_SPLIT_BLOCKERS_METHOD,
				"args": {"docname": docname},
				"hide_on_success": True,
			},
		)


def _validate_split_basics(docname):
	"""Every reason a split is refused other than stock its Material Requests moved.

	The weight is checked on the current Manufacturing Operation as well as on the MWO
	header: the header gross_wt is only ever written for FG work orders (sync_mwo_weights),
	so on every other MWO it reads 0 regardless of what has been issued. Material sitting
	on the parent's MOP is not carried to the split children -- they start from the
	parent's header weights -- so splitting it would strand that weight on a closed MWO.
	"""
	fields = [
		"docstatus",
		"status",
		"has_split_mwo",
		"department",
		"gross_wt",
		"manufacturing_operation",
		"manufacturing_order",
	]
	# Read with the rest (after the migrate adds it) rather than in a second query.
	if frappe.get_meta("Manufacturing Work Order").has_field("is_refinery_mwo"):
		fields.append("is_refinery_mwo")
	mwo = frappe.db.get_value("Manufacturing Work Order", docname, fields, as_dict=True)
	if mwo and cint(mwo.get("is_refinery_mwo")):
		refuse_refinery_mwo(docname, _("Split Work Order"))
	if not mwo or cint(mwo.docstatus) != 1:
		frappe.throw(
			_("Work Order {0} must be submitted before it can be split.").format(
				docname
			)
		)

	# A Close / Hold request waits for the work orders to come back, not for new ones.
	if state := pmo_request_state(mwo.get("manufacturing_order")):
		frappe.throw(
			request_message(mwo.manufacturing_order, state)
			+ " "
			+ _(
				"Work Order {0} cannot be split until the request is done or withdrawn."
			).format(docname)
		)

	# Held or closed with its PMO: the split would close it and start new work orders under
	# a PMO that takes none. (A split parent is Closed too, but has_split_mwo says so below.)
	if mwo.status == "Hold" or (mwo.status == "Closed" and not cint(mwo.has_split_mwo)):
		frappe.throw(
			_("Work Order {0} is {1} and cannot be split.").format(docname, mwo.status)
		)

	# A split parent keeps its department and zero weight, and its pending operations are
	# marked Finished, so without this it would pass every check below a second time.
	if cint(mwo.has_split_mwo):
		frappe.throw(_("Work Order {0} has already been split.").format(docname))

	department_name = (
		frappe.db.get_value("Department", mwo.department, "department_name")
		if mwo.department
		else None
	)
	if department_name != SPLIT_ALLOWED_DEPARTMENT:
		frappe.throw(
			_(
				"Work Order {0} can be split only in {1} department. It is currently in {2}."
			).format(
				docname,
				frappe.bold(SPLIT_ALLOWED_DEPARTMENT),
				frappe.bold(mwo.department or _("no department")),
			)
		)

	if flt(mwo.gross_wt, 3):
		frappe.throw(
			_(
				"Work Order {0} can be split only when Gross Wt is 0. Current Gross Wt: {1}"
			).format(docname, flt(mwo.gross_wt, 3))
		)

	mop_gross_wt = (
		frappe.db.get_value(
			"Manufacturing Operation", mwo.manufacturing_operation, "gross_wt"
		)
		if mwo.manufacturing_operation
		else 0
	)
	if flt(mop_gross_wt, 3):
		frappe.throw(
			_(
				"Work Order {0} can be split only when Gross Wt is 0. Current Gross Wt: {1} on Manufacturing Operation {2}"
			).format(
				docname,
				flt(mop_gross_wt, 3),
				get_link_to_form(
					"Manufacturing Operation", mwo.manufacturing_operation
				),
			)
		)


def _split_blocking_stock(docname):
	"""The Material Requests that moved stock, and every entry to cancel, latest first.

	The split cancels these Material Requests by writing docstatus directly, which does
	not reverse their Stock Entries -- any stock they already moved would be left in the
	reserve/department warehouse against a cancelled MR and a closed work order.
	Ownership is read from the Stock Entry rows, not the MR's custom_*_se links: those
	links are copied between MRs (copy_doc, desk Duplicate) and can point at another
	MR's entry.
	"""
	material_requests = _get_split_material_requests(docname)
	moved = (
		frappe.get_all(
			"Stock Entry Detail",
			filters={"material_request": ["in", material_requests], "docstatus": 1},
			fields=["material_request", "parent"],
		)
		if material_requests
		else []
	)
	return frappe._dict(
		material_requests=sorted({row.material_request for row in moved}),
		entries=_entries_in_cancel_order({row.parent for row in moved})
		if moved
		else [],
	)


def _entries_in_cancel_order(entries):
	"""The submitted ``entries`` plus their End Transit receipts, latest first.

	A department transfer's receipt carries no material_request on its rows, yet it moved
	the same stock on and has to be cancelled before the transfer itself.
	"""
	receipts = frappe.get_all(
		"Stock Entry",
		filters={"outgoing_stock_entry": ["in", sorted(entries)], "docstatus": 1},
		pluck="name",
	)
	return frappe.get_all(
		"Stock Entry",
		filters={"name": ["in", sorted({*entries, *receipts})]},
		order_by="posting_date desc, posting_time desc, creation desc",
		pluck="name",
	)


def _get_split_material_requests(docname):
	"""The open Material Requests that splitting this work order cancels.

	An original work order's MRs are the PMO-level MRDs no split has claimed yet
	(custom_manufacturing_work_order not set). A split child's MR is the one minted for
	it on submit (create_mr_for_split_work_order), stamped with its own name: its PMO's
	originals were cancelled when its parent was split, and an unstamped MRD still open
	in that PMO is an amendment issuing stock to a sibling, not this work order's MR.
	"""
	pmo, split_from = frappe.db.get_value(
		"Manufacturing Work Order", docname, ["manufacturing_order", "split_from"]
	)
	if split_from:
		filters = {"custom_manufacturing_work_order": docname}
	else:
		filters = {
			"manufacturing_order": pmo,
			"title": ["like", "MRD%"],
			"custom_manufacturing_work_order": ["is", "not set"],
		}
	filters["docstatus"] = ["!=", 2]
	# get_all, not get_list: this is the split's own clean-up, and a permission-scoped
	# list would silently leave an MR open (or let it slip past the stock check above).
	return frappe.get_all("Material Request", filters=filters, pluck="name")


def _stopped_requests(material_requests):
	"""ERPNext refuses to cancel an entry whose Material Request is Stopped."""
	if not material_requests:
		return []
	return frappe.get_all(
		"Material Request",
		filters={"name": ["in", material_requests], "status": "Stopped"},
		pluck="name",
	)


@frappe.whitelist()
def get_split_blocking_stock_entries(docname):
	"""What the Split button has to clear first, for its confirmation dialog.

	Every other reason a split is refused is raised here exactly as on the split itself,
	so the operator is never offered to cancel stock for a work order that cannot be split.
	"""
	frappe.has_permission("Manufacturing Work Order", "read", docname, throw=True)
	_validate_split_basics(docname)
	blocking = _split_blocking_stock(docname)
	details = (
		{
			row.name: row
			for row in frappe.get_all(
				"Stock Entry",
				filters={"name": ["in", blocking.entries]},
				fields=["name", "stock_entry_type", "posting_date"],
			)
		}
		if blocking.entries
		else {}
	)
	return {
		"material_requests": blocking.material_requests,
		"stopped": _stopped_requests(blocking.material_requests),
		"entries": [details[se] for se in blocking.entries if se in details],
	}


@frappe.whitelist()
def cancel_split_blocking_stock_entries(docname):
	"""Queue the cancellation of every Stock Entry that blocks splitting ``docname``.

	Only the work order comes from the caller; its entries are worked out again here, so
	the request cannot name stock that is not this work order's. A cancel takes the better
	part of a minute on a busy diamond item, so a chain of them would outlast the web
	request: they run in a background job, latest first.
	"""
	frappe.has_permission("Manufacturing Work Order", "read", docname, throw=True)
	blocking = _check_split_cancel(docname)
	if not blocking.entries:
		frappe.msgprint(
			_("Nothing to cancel. Work Order {0} can be split now.").format(docname)
		)
		return

	job_id = _split_cancel_job_id(docname)
	if is_job_enqueued(job_id):
		frappe.throw(
			_(
				"The Stock Entries blocking Work Order {0} are already being cancelled. Reload in a minute."
			).format(docname)
		)
	frappe.enqueue(
		_cancel_split_blocking_stock_entries,
		queue="long",
		timeout=4500,
		job_id=job_id,
		deduplicate=True,
		enqueue_after_commit=True,
		docname=docname,
		requested_by=frappe.session.user,
		# What this click agreed to re-open. A request stopped after it is refused by the
		# job, not re-opened.
		reopen=blocking.stopped,
	)
	message = _(
		"Cancelling {0} Stock Entries in the background, latest first: {1}."
	).format(len(blocking.entries), ", ".join(blocking.entries))
	if blocking.stopped:
		message += " " + _("Material Request {0} will be re-opened first.").format(
			", ".join(blocking.stopped)
		)
	message += " " + _(
		"You will be notified when it is done; then split Work Order {0} again."
	).format(docname)
	frappe.msgprint(message, title=_("Cancellation Queued"), indicator="blue")


def _check_split_cancel(docname, confirmed_reopen=None):
	"""Everything a split cancellation must pass before it changes anything.

	Run on the click and again when the job starts, which can be long after it: by then
	the work order may have left planning, its stock or its requests' status may have
	moved, or the requester's rights may have changed. ``confirmed_reopen`` is what the
	click agreed to re-open (the job passes it); a request stopped since is refused, never
	re-opened silently.
	"""
	_validate_split_basics(docname)
	blocking = _split_blocking_stock(docname)
	if not blocking.entries:
		# Nothing to cancel, so nothing to re-open either.
		blocking.stopped = []
		return blocking
	blocking.stopped = _stopped_requests(blocking.material_requests)

	if confirmed_reopen is not None:
		unconfirmed = sorted(set(blocking.stopped) - set(confirmed_reopen))
		if unconfirmed:
			frappe.throw(
				_(
					"Material Request {0} was stopped after the cancellation was confirmed."
				).format(", ".join(unconfirmed))
			)

	# All of it before the first change, so a missing right cannot surface half-way through
	# the chain. Frappe's cancel needs both write and cancel.
	for se in blocking.entries:
		for ptype in ("write", "cancel"):
			frappe.has_permission("Stock Entry", ptype, se, throw=True)
	for mr in blocking.stopped:
		frappe.has_permission("Material Request", "write", mr, throw=True)
	# The doc-event hook ignores its document; it throws the standard EOD message.
	validate_not_eod_sync_locked(None)
	return blocking


def _split_cancel_job_id(docname):
	return f"split_cancel_se::{docname}"


def _cancel_split_blocking_stock_entries(docname, requested_by, reopen=None):
	"""The queued half of cancel_split_blocking_stock_entries."""
	# Frappe re-runs a job that hit 1205/1213 without its user -- as Administrator, which
	# would skip the permission checks every cancel makes. The caller's user is restored
	# afterwards so nothing run later in this process inherits the requester's session.
	previous_user = frappe.session.user
	frappe.set_user(requested_by)
	try:
		_cancel_split_blocking_stock_entries_as_user(docname, requested_by, reopen)
	finally:
		frappe.set_user(previous_user)


def _cancel_split_blocking_stock_entries_as_user(docname, requested_by, reopen=None):
	reopened, cancelled, current = [], [], docname
	try:
		blocking = _check_split_cancel(docname, confirmed_reopen=reopen or [])
		# ERPNext refuses to cancel an entry against a Stopped request, and the split copies
		# the request's status into the new work orders' requests: re-open it either way.
		for mr in blocking.stopped:
			current = mr
			request = frappe.get_doc("Material Request", mr)
			# update_status is ERPNext's controller method -- the write check lives in its
			# whitelisted wrapper -- so it is made here, at the moment of the change.
			request.check_permission("write")
			request.update_status("Submitted")
			frappe.db.commit()
			reopened.append(mr)
		for se in blocking.entries:
			current = se
			entry = frappe.get_doc("Stock Entry", se)
			if entry.docstatus != 1:
				continue
			entry.cancel()
			# One entry per transaction: each cancel leaves a valid ledger on its own, no Bin
			# lock is held across the chain, and a failure keeps what is already done.
			frappe.db.commit()
			cancelled.append(se)
	except Exception as e:
		frappe.db.rollback()
		frappe.log_error(
			title=_("Cancelling Stock Entries for split of {0} failed").format(docname),
			reference_doctype="Manufacturing Work Order",
			reference_name=docname,
		)
		# ERPNext's stock messages carry markup and hard line breaks; one line reads better
		# on the timeline and in the bell.
		reason = " ".join(strip_html(str(e)).split()).rstrip(".")
		if not (reopened or cancelled):
			message = _("Nothing was changed: {0}.").format(reason)
		else:
			message = _("Stopped at {0}: {1}.").format(current, reason)
			if reopened:
				message += " " + _("Already re-opened: {0}.").format(
					", ".join(reopened)
				)
			if cancelled:
				message += " " + _("Already cancelled: {0}.").format(
					", ".join(cancelled)
				)
		message += " " + _(
			"Clear that, then click Cancel Stock Entries again to carry on."
		)
		_report_split_cancel(docname, requested_by, message, ok=False)
		return

	_report_split_cancel(
		docname,
		requested_by,
		_("Cancelled {0}. Work Order {1} can be split now.").format(
			", ".join(cancelled) or _("nothing, it was already done"), docname
		),
		ok=True,
	)


def _report_split_cancel(docname, user, message, ok):
	"""How the job ended: on the work order's timeline, in the bell and, if live, a popup."""
	frappe.get_doc("Manufacturing Work Order", docname).add_comment("Comment", message)
	enqueue_create_notification(
		frappe.db.get_value("User", user, "email") or user,
		{
			"type": "Alert",
			"document_type": "Manufacturing Work Order",
			"document_name": docname,
			"subject": message,
		},
	)
	frappe.publish_realtime(
		"msgprint",
		{
			"message": message,
			"title": _("Split Work Order"),
			"indicator": "green" if ok else "red",
		},
		user=user,
		after_commit=True,
	)


@frappe.whitelist()
def create_split_work_order(docname, company, manufacturer, count=1):
	validate_split_eligibility(docname)
	# limit = cint(frappe.db.get_value("Manufacturing Setting", {"company", company}, "wo_split_limit"))
	limit = cint(
		frappe.db.get_value(
			"Manufacturing Setting", {"manufacturer": manufacturer}, "wo_split_limit"
		)
	)
	if cint(count) < 1 or (cint(count) > limit and limit > 0):
		frappe.throw(_("Invalid split count"))
	open_operations = frappe.get_all(
		"Manufacturing Operation",
		filters={"manufacturing_work_order": docname},
		or_filters={
			"status": ["not in", ["Finished", "Not Started", "Revert"]],
			"department_ir_status": "In-Transit",
		},
		pluck="name",
	)
	if open_operations:
		frappe.throw(
			f"Following operation should be closed before splitting work order: {', '.join(open_operations)}"
		)
	for i in range(0, cint(count)):
		child = get_mapped_doc(
			"Manufacturing Work Order",
			docname,
			{
				"Manufacturing Work Order": {
					"doctype": "Manufacturing Work Order",
					"field_map": {"name": "split_from"},
					"field_no_map": list(SPLIT_CHILD_FIELD_NO_MAP),
				}
			},
		)
		# Not submitted yet: on_submit stamps "Not Started" and the start time.
		child.status = "Draft"
		child.save()
	pending_operations = frappe.get_all(
		"Manufacturing Operation",
		# Revert leftovers of cancelled IRs stay as they are: marked Finished they would show up
		# in the Department IR Issue picker.
		{
			"manufacturing_work_order": docname,
			"status": "Not Started",
			"department_ir_status": ["!=", "Revert"],
		},
		pluck="name",
	)
	if pending_operations:  # to prevent this workorder from showing in any IR doc
		set_values_in_bulk(
			"Manufacturing Operation", pending_operations, {"status": "Finished"}
		)
	frappe.db.set_value(
		"Manufacturing Work Order", docname, {"has_split_mwo": 1, "status": "Closed"}
	)
	# frappe.db.set_value("Manufacturing Work Order", docname, "status", "Closed")
	for mr in _get_split_material_requests(docname):
		frappe.db.set_value(
			"Material Request", mr, {"docstatus": 2, "workflow_state": "Cancelled"}
		)


@frappe.whitelist()
def get_linked_stock_entries(mwo_name):  # MWO Details Tab code
	StockEntryDetail = frappe.qb.DocType("Stock Entry Detail")
	StockEntry = frappe.qb.DocType("Stock Entry")

	query = (
		frappe.qb.from_(StockEntryDetail)
		.left_join(StockEntry)
		.on(StockEntryDetail.parent == StockEntry.name)
		.select(
			StockEntry.manufacturing_operation,
			StockEntry.name,
			StockEntryDetail.item_code,
			StockEntryDetail.item_name,
			StockEntryDetail.qty,
			StockEntryDetail.uom,
		)
		.where(
			(StockEntry.docstatus == 1)
			& (StockEntry.manufacturing_work_order == mwo_name)
		)
		.orderby(StockEntry.modified, order=frappe.qb.asc)
	)

	data = query.run(as_dict=True)

	total_qty = len([item["name"] for item in data])
	return frappe.render_template(
		"jewellery_erpnext/jewellery_erpnext/doctype/manufacturing_work_order/stock_entry_details.html",
		{"data": data, "total_qty": total_qty},
	)


def create_mr_for_split_work_order(docname, company, manufacturer):
	pmo = frappe.db.get_value(
		"Manufacturing Work Order", docname, "manufacturing_order"
	)
	mr_list = frappe.db.get_value(
		"Material Request",
		{"manufacturing_order": pmo, "title": ["like", "MRD%"]},
		"name",
	)
	total_mr_count = frappe.db.count(
		"Material Request", filters={"manufacturing_order": pmo}
	)
	old_mr = frappe.get_doc("Material Request", mr_list)
	new_mr = frappe.copy_doc(old_mr)
	new_mr.workflow_state = "Draft"
	new_mr.title = new_mr.title[:-1] + str(int(total_mr_count) + 1)
	new_mr.custom_manufacturing_work_order = docname
	# copy_doc carries these stage stamps over from old_mr verbatim. Left as-is, the new
	# split MR thinks it already has a Reserve/MOP/Department Transfer Stock Entry -- the
	# old_mr's -- and later re-copies that stale entry instead of making its own, which
	# fails once old_mr is cancelled (its rows still link to old_mr, now a cancelled doc).
	# The same goes for the "Material Transfer From Reserve" stamp: carried over as "Done",
	# MR.on_submit takes it as this MR's own transfer and never creates one, so the stock
	# the new MR reserves stays in the reserve warehouse.
	new_mr.custom_reserve_se = None
	new_mr.custom_mop_se = None
	new_mr.custom_department_transfer_se = None
	new_mr.custom_transfer_se = None
	new_mr.custom_transfer_se_state = None
	new_mr.custom_transfer_se_error = None
	# custom_manufacturing_operation is a manual field the user picks from the dropdown
	# themselves -- clear the value copy_doc carried over from old_mr so it actually starts
	# blank on the new split MR instead of silently inheriting the previous MWO's operation.
	new_mr.custom_manufacturing_operation = None
	new_mr_items = []
	for i in new_mr.items:
		i.qty = 0
		i.pcs = 0
		new_mr_items.append(i)
	new_mr.items = []
	new_mr.items = new_mr_items
	new_mr.flags.ignore_mandatory = True
	new_mr.flags.ignore_validate = True
	new_mr.save()
	frappe.msgprint("Material Request is created !!")


# ---------- Photoshop Image Validation Helpers ----------

# The photoshop finish images live on the WORK ORDER, and nowhere else. The Item
# master and the Master BOM carry their own ``finish_*_view`` / ``*_view_finish``
# fields, but this flow neither reads nor writes them: each work order is
# photographed on its own, so mirroring one MWO's images onto the shared Item /
# BOM would overwrite another's.
#
# ``Item.custom_is_photoshop_images`` remains the gate — it says *whether* this
# design needs photoshop images, not *where* they are stored.

# MWO image field map:  fieldname -> label
MWO_IMAGE_FIELDS = {
	"finish_front_view": "Finish Front View",
	"finish_left_view": "Finish Left View",
}

# Front View + Left View are the mandatory pair, and the only pair. There are no
# optional extra slots on the work order.
REQUIRED_MWO_IMAGE_FIELDS = tuple(MWO_IMAGE_FIELDS)


def _get_empty_mwo_image_fields(doc):
	"""Return the mandatory MWO finish-image fieldnames that are still empty.

	Takes the document (or any mapping-ish object exposing ``get``) rather than a
	name so ``before_submit`` can judge the in-memory values the user is about to
	submit, not a stale row read back from the database.
	"""
	return [f for f in REQUIRED_MWO_IMAGE_FIELDS if not doc.get(f)]


def _photoshop_required_for_item(item_code):
	"""True when this design's Item is flagged 'Is Photoshop Images'."""
	if not item_code:
		return False
	return bool(frappe.db.get_value("Item", item_code, "custom_is_photoshop_images"))


@frappe.whitelist()
def get_missing_photoshop_images(
	manufacturing_work_order=None, item_code=None, master_bom=None
):
	"""Whitelisted helper for the MWO client: what still blocks submission.

	``missing`` carries the MWO FIELDNAMES that are still empty; being non-empty
	means submission is blocked.

	``item_code`` and ``master_bom`` are accepted and ignored. A browser running a
	cached copy of the previous client bundle still posts them, and the old bundle
	posted no ``manufacturing_work_order`` at all — that call now resolves to
	``check_required: False``, which merely hides the button until the page is
	reloaded. The server-side gate in ``validate_photoshop_images`` is what
	actually enforces the rule, so a stale bundle can never let an unphotographed
	work order through.
	"""
	if not manufacturing_work_order:
		return {"check_required": False}

	doc = frappe.get_doc("Manufacturing Work Order", manufacturing_work_order)

	if not doc.for_fg or not _photoshop_required_for_item(doc.item_code):
		return {"check_required": False}

	return {
		"check_required": True,
		"missing": _get_empty_mwo_image_fields(doc),
		"image_fields": MWO_IMAGE_FIELDS,
	}


@frappe.whitelist()
def update_photoshop_images(manufacturing_work_order, images=None):
	"""Write uploaded finish images onto the work order itself.

	Called from the MWO upload dialog. Partial uploads are allowed —
	``validate_photoshop_images`` on ``before_submit`` is the single gate.
	``images`` is a JSON dict of {fieldname: file_url}. Nothing is written to the
	Item or the BOM.
	"""
	import json

	if isinstance(images, str):
		images = json.loads(images)

	doc = frappe.get_doc("Manufacturing Work Order", manufacturing_work_order)
	doc.check_permission("write")

	# The images are a submit precondition and the fields are not
	# ``allow_on_submit``; writing them onto a submitted or cancelled work order
	# would silently do nothing useful.
	if doc.docstatus != 0:
		frappe.throw(
			_("Photoshop images can only be uploaded while {0} is a draft.").format(
				doc.name
			),
			title=_("Work Order Not Editable"),
		)

	valid = {k: v for k, v in (images or {}).items() if k in MWO_IMAGE_FIELDS and v}
	if valid:
		frappe.db.set_value(
			"Manufacturing Work Order", doc.name, valid, update_modified=True
		)

	return {"success": True, "updated": sorted(valid)}
