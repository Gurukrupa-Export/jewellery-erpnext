# Copyright (c) 2024, Nirali and contributors
# For license information, please see license.txt

import re

import frappe
from erpnext.controllers.queries import get_batch_no
from erpnext.stock.doctype.batch.batch import get_batch_qty
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt

from jewellery_erpnext.jewellery_erpnext.customization.utils.row_ownership import (
	CUSTOMER_INVENTORY_TYPES,
)
from jewellery_erpnext.jewellery_erpnext.doctype.metal_conversions.doc_events.chain_subcontracting import (
	after_validate as after_chain_validate,
)
from jewellery_erpnext.jewellery_erpnext.doctype.metal_conversions.doc_events.chain_subcontracting import (
	cancel_chain,
	chain_issued,
	employee_alloy_purities,
	employee_alloy_qty,
	get_department_chain_flags,
	guard_trash,
	is_chain,
	issued_alloy_qty,
	max_target_qty,
	receive_split,
	run_receive,
	set_issue_warehouses,
	set_to_warehouse,
	subcontracted_purities,
	validate_chain,
	validate_receive,
)
from jewellery_erpnext.customer_subcontracting.cg_format import fmt3
from jewellery_erpnext.customer_subcontracting.customer_gold_components import (
	get_company_component_qty,
)
from jewellery_erpnext.jewellery_erpnext.doctype.metal_conversions.doc_events.lanes import (
	REGULAR_STOCK,
	apportion,
	build_lanes,
	split_allocations,
	split_conversion,
)
from jewellery_erpnext.jewellery_erpnext.doctype.metal_conversions.doc_events.melting_loss import (
	cancel_melting_loss_stock_entries,
	make_melting_loss_stock_entry,
	validate_melting_loss,
)
from jewellery_erpnext.jewellery_erpnext.doctype.metal_conversions.doc_events.utils import (
	get_batch_lane_map,
	is_finding_item,
	update_alloy_betch,
	update_batch_details,
	update_source_betch,
)

CONVERSION_SE_TYPE = "Repack-Metal Conversion"

# Remark sentences offered by the Remarks dropdown. Add a sentence here and it shows up
# in the form with no other change; use "{percentage}" where the document's Percentage
# belongs, or leave it out for a sentence that carries no percentage.
REMARK_TEMPLATES = ("NR {percentage}% PLAIN ROUND BALLS LOSS BOOK",)

# Matches the number a rendered template put in place of "{percentage}".
_PERCENTAGE_PATTERN = "[-0-9.]+"


def render_remark_options(percentage, precision):
	"""Render every remark sentence with this document's Percentage substituted.

	Single source of truth for the Remarks dropdown: the client fills the Select from
	this (via ``MetalConversions.get_remark_options``) and ``set_remarks`` re-renders the
	stored value from it, so the text the user picked and the text we store cannot drift.
	"""
	value = f"{flt(percentage, precision):.{precision}f}"
	return [template.format(percentage=value) for template in REMARK_TEMPLATES]


def template_index(remark):
	"""Index of the REMARK_TEMPLATES entry a stored remark came from, else None.

	Matches on the fixed words only, so a remark rendered at one percentage is still
	recognised after the Percentage has been edited -- that is what lets ``set_remarks``
	re-render it instead of rejecting it.
	"""
	for idx, template in enumerate(REMARK_TEMPLATES):
		body = _PERCENTAGE_PATTERN.join(
			re.escape(part) for part in template.split("{percentage}")
		)
		if re.match("^" + body + "$", remark or ""):
			return idx
	return None


class MetalConversions(Document):
	def before_submit(self):
		if is_chain(self):
			# Only the workflow's Receive action may submit a chain conversion.
			validate_receive(self)

	def on_submit(self):
		if is_chain(self):
			# Receive: Repack and Process Loss with the employee or supplier, then the
			# return to the department (chain_subcontracting.run_receive). The target was
			# typed in, so the purity check and the alloy balance do not apply.
			run_receive(self)
			return
		if self.get("is_melting_loss"):
			# Pure loss-recording mode: book ONLY the Loss Qty as a Process Loss SE
			# (RM -> Scrap). No conversion Stock Entry is created.
			make_melting_loss_stock_entry(self)
			return
		if self.multiple_metal_converter == 0:
			if (
				self.target_item
				and self.target_item.startswith("M")
				and "24KT" in self.target_item
			):
				pass
			else:
				self.get_alloy_bailance()
			make_metal_stock_entry(self)
		if self.multiple_metal_converter == 1:
			if self.mc_source_table == []:
				frappe.throw(_("Source Item Missing"))
			if self.m_target_qty <= 0 or self.m_target_item is None:
				frappe.throw(_("Target Item or Target Qty Missing"))
			if self.alloy_qty <= 0 or self.alloy is None:
				frappe.throw(_("Alloy Item or Alloy Qty Missing"))
			self.get_alloy_bailance()
			make_multiple_metal_stock_entry(self)

		if self.multiple_metal_converter == 0:
			if self.target_qty <= 0 or self.source_qty <= 0:
				frappe.throw(
					_("Source Qty or Target Qty not allowed Zero to post transaction")
				)

	def before_validate(self):
		update_batch_details(self)

	def validate(self):
		# if not self.batch and self.multiple_metal_converter == 0:
		# 	frappe.throw(_("Batch Missing"))
		# Melting-loss guards + conversion-field clearing MUST run first so the
		# downstream alloy / batch helpers see the cleared state.
		validate_melting_loss(self)
		# Chain fields are resolved before the allocation, which reads source_warehouse.
		validate_chain(self)
		validate_source_target_differ(self)
		validate_finding_to_finding(self)
		# Once Issue has moved the metal (and an employee's alloy) out, the allocation is a
		# record, not a plan: re-allocating against the department warehouse would find
		# nothing there.
		if not chain_issued(self):
			# A chain conversion's Alloy Qty is sized by the server; Source Alloy is checked at
			# Issue (with a message naming the conversion), so a Draft saves without it.
			if not (is_chain(self) and not self.source_alloy):
				update_alloy_betch(self)
			update_source_betch(self)
			validate_customer_metal_target(self)
			validate_customer_finding_source(self)
		self.set_remarks()
		# Last: the Issue action books its transfer and PO from the finished allocation.
		after_chain_validate(self)

	def set_remarks(self):
		"""Guard Remarks and keep it in step with Percentage.

		Remarks is a Select whose option TEXT carries the document's Percentage, so the
		option list is per-document and cannot live in the DocType JSON. The JSON
		therefore ships no ``options``, which makes frappe skip its own Select check
		(``base_document._validate_selects`` returns early on a falsy ``df.options``) --
		this method is the replacement guard.

		It also RE-RENDERS the stored sentence, so a Percentage edited after the remark
		was picked can never leave a stale number behind, whether the edit came from the
		form, the API or an import.
		"""
		if not self.remarks:
			return

		idx = template_index(self.remarks)
		if idx is None:
			frappe.throw(
				_(
					"Remarks must be chosen from the list. {0} is not a valid remark."
				).format(frappe.bold(self.remarks))
			)

		self.remarks = render_remark_options(
			self.percentage, self.precision("percentage")
		)[idx]

	@frappe.whitelist()
	def get_remark_options(self):
		"""Remark sentences for this document's Percentage -- fills the client dropdown."""
		return render_remark_options(self.percentage, self.precision("percentage"))

	def on_cancel(self):
		if is_chain(self):
			# Final transfer, Process Loss, Repack, then Issue -- see cancel_chain.
			cancel_chain(self)
			return
		# Scoped cascade: cancels only auto-created Process Loss SEs owned by this
		# document; a no-op for conversion-mode documents.
		cancel_melting_loss_stock_entries(self)

	def on_trash(self):
		guard_trash(self)

	@frappe.whitelist()
	def refresh_chain_details(self):
		"""Fill the To Employee's or the Supplier's warehouse for the form."""
		# After Issue the work warehouse holds the metal and is frozen.
		if not is_chain(self) or chain_issued(self):
			return
		set_to_warehouse(self)
		set_issue_warehouses(self)

	@frappe.whitelist()
	def get_chain_receive_qtys(self):
		"""Receive figures for the form: the Target Qty a subcontracted chain conversion
		converts to (None when its items carry no purity -- then it is typed in), the
		Process Loss the current Target Qty books, and the alloy an employee conversion
		needs. An employee making a lower Target Metal Purity gets Source Qty + that
		alloy."""
		if not is_chain(self):
			return {"max_target_qty": None, "loss_qty": 0, "alloy_qty": 0}
		precision = _qty_precision()
		source_qty = flt(self.source_qty, precision)
		alloy_qty = 0
		fill = None
		if subcontracted_purities(self):
			fill = max_target_qty(self, source_qty)
		elif employee_alloy_purities(self):
			# Draft: the alloy to issue; after Issue: what was issued.
			alloy_qty = (
				issued_alloy_qty(self)
				if chain_issued(self)
				else employee_alloy_qty(self, precision)
			)
			if alloy_qty:
				fill = flt(source_qty + alloy_qty, precision)
		loss_qty = receive_split(self, precision)[1] if flt(self.target_qty) else 0
		return {"max_target_qty": fill, "loss_qty": loss_qty, "alloy_qty": alloy_qty}

	@frappe.whitelist()
	def clear_fields(self):
		for field in self.meta.fields:
			if field.fieldname not in (
				"name",
				"creation",
				"modified",
				"multiple_metal_converter",
				"employee",
				"company",
				"department",
				"manufacturer",
				"date",
				"source_warehouse",
				"target_warehouse",
				# Document-level header fields (Details tab), not mode-specific ones --
				# switching converter mode must not silently drop the operator's remark.
				"percentage",
				"remarks",
			):
				self.set(field.fieldname, None)

	@frappe.whitelist()
	def set_attribute_value(self):
		return frappe.db.get_value(
			"Item Variant Attribute", {"parent": self.source_item}, "attribute_value"
		)

	@frappe.whitelist()
	def get_batch_detail(self):
		"""Balance and supplier for a hand-picked batch.

		Ownership is deliberately NOT returned: a conversion draws FIFO across
		whatever ownerships the warehouse holds, so a single batch cannot describe
		it. The Batch itself is the source of truth for who owns what, and the
		Stock Entry records what was booked.
		"""
		bal_qty = ""
		supplier = ""
		error = []
		if self.batch:
			bal_qty = get_batch_qty(
				batch_no=self.batch, warehouse=self.source_warehouse
			)
			reference_doctype, reference_name = frappe.get_value(
				"Batch", self.batch, ["reference_doctype", "reference_name"]
			)
			if not bal_qty:
				error.append("Batch Qty zero")
			if reference_doctype == "Purchase Receipt":
				supplier = frappe.get_value(
					reference_doctype, reference_name, "supplier"
				)
			if error:
				frappe.throw(", ".join(error))

			return (bal_qty or None, supplier or None)

	@frappe.whitelist()
	def get_child_batch_detail(self, table_item, talble_source_warehouse, table_batch):
		bal_qty = None
		supplier = None
		customer = None
		inventory_type = None
		error = []
		if table_batch:
			bal_qty = get_batch_qty(
				batch_no=table_batch, warehouse=self.source_warehouse
			)
			reference_doctype, reference_name = frappe.get_value(
				"Batch", table_batch, ["reference_doctype", "reference_name"]
			)
			if not bal_qty:
				error.append("Batch Qty zero")
			if reference_doctype:
				if reference_doctype == "Purchase Receipt":
					supplier = frappe.get_value(
						reference_doctype, reference_name, "supplier"
					)
					inventory_type = "Regular Stock"
				if reference_doctype == "Stock Entry":
					inventory_type = frappe.get_value(
						reference_doctype, reference_name, "inventory_type"
					)
					if inventory_type == "Customer Goods":
						customer = frappe.get_value(
							reference_doctype, reference_name, "_customer"
						)
			if error:
				frappe.throw(", ".join(error))
		return (
			bal_qty or None,
			supplier or None,
			customer or None,
			inventory_type or None,
		)

	@frappe.whitelist()
	def get_detail_tab_value(self):
		errors = []
		company = frappe.get_value("Employee", self.employee, "company")
		dpt, branch = frappe.get_value(
			"Employee", self.employee, ["department", "branch"]
		)
		if not dpt:
			errors.append(
				f"Department Messing against <b>{self.employee} Employee Master</b>"
			)
		if company == "Gurukrupa Export Private Limited" and not branch:
			errors.append(
				f"Branch Messing against <b>{self.employee} Employee Master</b>"
			)
		mnf = frappe.get_value("Department", dpt, "manufacturer")
		if not mnf:
			errors.append("Manufacturer Messing against <b>Department Master</b>")
		s_wh = frappe.get_value(
			"Warehouse",
			{"disabled": 0, "department": dpt, "warehouse_type": "Raw Material"},
			"name",
		)
		if not s_wh:
			errors.append("Warehouse Missing Warehouse Master Department Not Set")
		if errors:
			frappe.throw("<br>".join(errors))
		if dpt and mnf and s_wh:
			self.department = dpt
			self.branch = branch
			self.manufacturer = mnf
			self.source_warehouse = s_wh
			self.target_warehouse = s_wh
			# Chain Manufacturing is offered only where the department allows it.
			manufacturing, subcontracting = get_department_chain_flags(dpt)
			self.dept_is_chain_manufacturing = cint(manufacturing)
			self.dept_is_chain_subcontracting = cint(subcontracting)
			if not manufacturing:
				self.is_chain_manufacturing = "No"
			if not (manufacturing and subcontracting):
				self.is_chain_subcontracting = 0

	@frappe.whitelist()
	def calculate_metal_conversion(self):
		source_item_purity = get_metal_purity_percentage(self.source_item)
		target_item_purity = get_metal_purity_percentage(self.target_item)

		if not source_item_purity:
			frappe.throw(
				_(
					"<b>Source Item</b> in Attribute Value doctype <b>Purity Percentage</b> Missing"
				)
			)
		if not target_item_purity:
			frappe.throw(
				_(
					"<b>Target Item</b> in Attribute Value doctype <b>Purity Percentage</b> Missing"
				)
			)

		if source_item_purity:
			if target_item_purity:
				if target_item_purity != 0:
					target_qty = round(
						float(
							(self.source_qty * source_item_purity) / target_item_purity
						),
						3,
					)
					alloy_qty = round(float((target_qty - self.source_qty)), 3)
				else:
					frappe.throw(_("Error: Target Item Purity value is zero."))
			else:
				frappe.throw(_("Error: Target Item Purity not found."))
		else:
			frappe.throw(_("Error: Source Item Purity not found."))
		return target_qty, alloy_qty

	@frappe.whitelist()
	def calculate_Multiple_conversion(self):
		if not self.m_target_item:
			frappe.throw(_("Target Item Code Missing"))

		target_item_purity = get_metal_purity_percentage(self.m_target_item)
		if not target_item_purity:
			frappe.throw(
				_(
					"<b>Target Item</b> in Attribute Value doctype <b>Purity Percentage</b> Missing"
				)
			)

		sum_total = 0
		sum_source_qty = 0
		inventory_types_source = set()
		for row in self.mc_source_table:
			inventory_types_source.add(row.inventory_type)
			sum_total += row.total
			sum_source_qty += row.qty
		target_qty = round(sum_total / target_item_purity, 3)
		alloy_qty = round(float((target_qty - sum_source_qty)), 3)
		return target_qty, alloy_qty

	@frappe.whitelist()
	def get_alloy_bailance(self):
		if self.multiple_metal_converter == 0:
			_alloy_qty = self.source_alloy_qty or self.target_alloy_qty
			if _alloy_qty:
				_alloy = self.source_alloy or self.target_alloy
				if not _alloy:
					frappe.throw(_("Alloy Missing"))
				alloy_qty_bail = frappe.get_value(
					"Bin",
					{"warehouse": self.source_warehouse, "item_code": _alloy},
					"actual_qty",
				)

				if alloy_qty_bail:
					if flt(_alloy_qty) > alloy_qty_bail:
						frappe.throw(
							f"Alloy <b>{_alloy}</b> Bailance qty is {fmt3(alloy_qty_bail)}</br>We need {fmt3(_alloy_qty)} Respective <b>{self.source_warehouse}</b> Warehouse."
						)
				else:
					frappe.throw(
						f"Alloy <b>{_alloy}</b> Stock Not Available Respective <b>{self.source_warehouse}</b> Warehouse."
					)
		else:
			if self.alloy_qty:
				if not self.alloy:
					frappe.throw(_("Alloy Missing"))
				actual_qty = frappe.get_value(
					"Bin",
					{"warehouse": self.source_warehouse, "item_code": self.alloy},
					"actual_qty",
				)

				if actual_qty:
					if self.alloy_qty > actual_qty:
						frappe.throw(
							f"Alloy <b>{self.alloy}</b> Bailance qty is {fmt3(actual_qty)}</br>We need {fmt3(self.alloy_qty)} Respective <b>{self.source_warehouse}</b> Warehouse."
						)
				else:
					frappe.throw(
						f"Alloy <b>{self.alloy}</b> Stock Not Available Respective <b>{self.source_warehouse}</b> Warehouse."
					)

	@frappe.whitelist()
	def get_mc_table_purity(self, item_code, qty):
		if not item_code:
			frappe.throw(_("Item Code Missing"))

		source_item_purity = get_metal_purity_percentage(item_code)
		if not source_item_purity:
			frappe.throw(
				_(
					"<b>Source Item</b> in Attribute Value doctype <b>Purity Percentage</b> Missing"
				)
			)

		total = qty * source_item_purity
		return total, source_item_purity


def get_metal_purity_percentage(item_code):
	item_variant_attribute_value = frappe.get_all(
		"Item Variant Attribute",
		filters={"parent": item_code, "attribute": "Metal Purity"},
		fields=["parent", "attribute", "attribute_value"],
	)
	if not item_variant_attribute_value:
		frappe.throw(_("Attribute Value Missing"))
	target_purity = float(
		frappe.get_value(
			"Attribute Value",
			item_variant_attribute_value[0].get("attribute_value"),
			"purity_percentage",
		)
	)
	return target_purity


def make_metal_stock_entry(self):
	target_wh = self.target_warehouse
	source_wh = self.source_warehouse
	# Ownership is no longer a document-level property: every row takes its
	# inventory_type / customer from its own lane (see build_conversion_lanes).
	# RULE B (canonical lock order): pre-lock the source/target Bins in sorted order so
	# concurrent metal conversions acquire shared item+warehouse Bins in the same sequence
	# (breaks 1213 reverse-order cycles). Additive — does not change the Stock Entry built.
	from jewellery_erpnext.jewellery_erpnext.lock_order import (
		lock_bins,
		preallocate_series_for_docs,
	)

	# RULE A (canonical lock order): pin the Stock Entry naming-series row (canonical
	# position 2) BEFORE the Bins so this flow acquires Series-then-Bin like every
	# conformant SE submit -- fixes the Bin-before-Series inversion behind F-002 1213
	# deadlock cycles. Additive: preallocate_series is SELECT ... FOR UPDATE only (no
	# increment), re-entrant with the real naming at insert. company/stock_entry_type
	# are set so the series prefix (and any future sharded/DNR counter) resolves.
	_series_stub = frappe.new_doc("Stock Entry")
	_series_stub.company = self.company
	_series_stub.stock_entry_type = "Repack-Metal Conversion"
	preallocate_series_for_docs(_series_stub)

	lock_bins(
		[
			(self.source_item, source_wh),
			(self.source_alloy, source_wh),
			(self.target_item, target_wh),
			(self.target_alloy, target_wh),
		]
	)
	precision = self.precision("target_qty") or 3

	# The ownership split is derived here, from what the document already holds: the
	# FIFO allocation in source_batch_details plus each batch's own ownership on
	# tabBatch. Nothing about the lanes is stored -- the Batch stays the single source
	# of truth for who owns what, and the Stock Entry below records what was booked.
	lanes = split_conversion(
		build_lanes(
			self.source_batch_details or [],
			get_batch_lane_map(
				[row.batch for row in (self.source_batch_details or [])]
			),
		),
		flt(self.target_qty),
		precision,
	)
	if not lanes:
		frappe.throw(
			_(
				"No source batches are allocated for this document. Please re-save it and try again."
			)
		)

	weights = [lane["source_qty"] for lane in lanes]

	# The alloy totals are apportioned from what is STORED on the document -- not
	# recomputed from the purities -- because those are the figures the operator saw
	# and the figures get_alloy_bailance checked against Bin. Apportioning guarantees
	# the lane shares sum back to the validated total exactly, so no lane can quietly
	# consume alloy that was never confirmed available.
	source_alloy_needs = target_alloy_qtys = [0.0 for _ in lanes]
	source_alloy_rows = [[] for _ in lanes]

	if self.source_alloy and flt(self.source_alloy_qty) > 0:
		source_alloy_needs = apportion(flt(self.source_alloy_qty), weights, precision)
		source_alloy_rows = split_allocations(
			self.alloy_batch_details or [], source_alloy_needs, precision
		)
	if self.target_alloy and flt(self.target_alloy_qty) > 0:
		target_alloy_qtys = apportion(flt(self.target_alloy_qty), weights, precision)

	# The header can only describe an unambiguous voucher. inventory_type is set only
	# for a single-lane draw; _customer opens create_child_batches' gate (which is now
	# row-aware) and is left blank when no lane is customer-owned so that path is
	# skipped entirely for an all-Regular conversion.
	single_lane = lanes[0]["inventory_type"] if len(lanes) == 1 else None
	header_customer = next(
		(lane["customer"] for lane in lanes if lane["customer"]), None
	)

	se = frappe.get_doc(
		{
			"doctype": "Stock Entry",
			"stock_entry_type": "Repack-Metal Conversion",
			"purpose": "Repack",
			"company": self.company,
			"custom_metal_conversion_reference": self.name,
			"inventory_type": single_lane,
			"_customer": header_customer,
			"auto_created": 1,
			"branch": self.branch,
		}
	)

	def _common():
		return {
			"department": self.department,
			"employee": self.employee,
			"manufacturer": self.manufacturer,
		}

	# Rows are emitted lane by lane -- each lane's sources immediately followed by its
	# target -- so the voucher reads source/target/source/target and every row carries
	# the lane it belongs to.
	booked_target = 0.0

	for idx, lane in enumerate(lanes):
		tag = lane_tag(lane["inventory_type"], lane["customer"])
		lane_inv_type = lane["inventory_type"] or REGULAR_STOCK

		for allocation in lane["batches"]:
			se.append(
				"items",
				dict(
					_common(),
					item_code=self.source_item,
					qty=flt(allocation["qty"], precision),
					inventory_type=lane_inv_type,
					customer=lane["customer"],
					batch_no=allocation["batch"],
					s_warehouse=source_wh,
					custom_conversion_lane=tag,
					use_serial_batch_fields=True,
				),
			)

		# Alloy stays "Regular Stock" -- it IS company stock being consumed -- but it is
		# tagged to the lane it funds so its origin entries and Batch Rate contribution
		# can be attributed to the right target batch.
		for allocation in source_alloy_rows[idx]:
			se.append(
				"items",
				dict(
					_common(),
					item_code=self.source_alloy,
					qty=flt(allocation["qty"], precision),
					inventory_type=REGULAR_STOCK,
					batch_no=allocation["batch"],
					s_warehouse=source_wh,
					custom_conversion_lane=tag,
					use_serial_batch_fields=True,
				),
			)

		se.append(
			"items",
			dict(
				_common(),
				item_code=self.target_item,
				qty=flt(lane["target_qty"], precision),
				inventory_type=lane_inv_type,
				customer=lane["customer"],
				t_warehouse=target_wh,
				custom_conversion_lane=tag,
			),
		)
		booked_target = flt(
			booked_target + flt(lane["target_qty"], precision), precision
		)

		released_alloy = flt(target_alloy_qtys[idx], precision)
		if released_alloy > 0:
			# Alloy freed by raising the purity belongs to the lane whose metal freed
			# it, customer included -- otherwise a customer's alloy would silently
			# become company stock.
			#
			# C09 CARVE-OUT. That rule is right for metal the customer supplied, and
			# wrong for the part of the melt the COMPANY supplied. When company alloy
			# was blended into a customer lane on an earlier conversion, raising the
			# purity again frees some of that same company alloy -- and handing all of
			# it back tagged to the customer converts company stock into customer
			# stock with no transaction and no counterparty.
			#
			# The split is taken from RECORDED components (customer_gold_components),
			# never re-derived from the source batches' current tags, which are mutable.
			# ``get_company_component_qty`` returns 0.0 for a batch with no recorded
			# components, so on a site with no component history this branch emits
			# exactly the single row it always did -- which is why shipping it changes
			# no existing behaviour and no existing test.
			company_alloy = 0.0
			if lane["customer"]:
				company_alloy = min(
					released_alloy,
					flt(
						get_company_component_qty(
							[allocation["batch"] for allocation in lane["batches"]]
						),
						precision,
					),
				)

			customer_alloy = flt(released_alloy - company_alloy, precision)

			if customer_alloy > 0:
				se.append(
					"items",
					dict(
						_common(),
						item_code=self.target_alloy,
						qty=customer_alloy,
						inventory_type=lane_inv_type,
						customer=lane["customer"],
						t_warehouse=target_wh,
						custom_conversion_lane=tag,
					),
				)

			if company_alloy > 0:
				# Same lane tag on purpose: it funded this lane and its Batch Rate
				# contribution still belongs to this lane's target batch. Only the
				# OWNERSHIP differs.
				se.append(
					"items",
					dict(
						_common(),
						item_code=self.target_alloy,
						qty=company_alloy,
						inventory_type=REGULAR_STOCK,
						customer=None,
						t_warehouse=target_wh,
						custom_conversion_lane=tag,
					),
				)

	# Replaces the old "Inventory types in Source Table are not consistent" throw. That
	# guard existed only because this voucher used to be single-ownership by
	# construction; mixed ownership is now the point. What must still hold is that the
	# lane targets sum back to the document's Target Qty -- i.e. apportioning across
	# lanes neither invented nor dropped metal. (Per-lane source qty needs no check: the
	# consume rows are emitted straight from the lane's own allocation.)
	tolerance = 1.0 / (10 ** (precision + 1))
	if abs(booked_target - flt(self.target_qty, precision)) > tolerance:
		frappe.throw(
			_(
				"Target Qty {0} does not match the {1} booked across conversion lanes. Please re-save the document."
			).format(fmt3(self.target_qty), fmt3(booked_target))
		)

	se.save()
	se.submit()
	self.stock_entry = se.name


def _conversion_header(doc, lanes):
	"""The Stock Entry header for a conversion voucher built from ``lanes``.

	The header can only describe an unambiguous voucher. ``inventory_type`` is set only
	when every lane has ONE ownership -- a customer's two batches are two lanes but still
	one owner. ``_customer`` opens create_child_batches' gate (which is row-aware) and is
	left blank when no lane is customer-owned, so that path is skipped entirely for an
	all-Regular conversion.
	"""
	ownerships = {(lane["inventory_type"], lane["customer"]) for lane in lanes}
	return {
		"doctype": "Stock Entry",
		"stock_entry_type": CONVERSION_SE_TYPE,
		"purpose": "Repack",
		"company": doc.company,
		"custom_metal_conversion_reference": doc.name,
		"inventory_type": lanes[0]["inventory_type"] if len(ownerships) == 1 else None,
		"_customer": next(
			(lane["customer"] for lane in lanes if lane["customer"]), None
		),
		"auto_created": 1,
		"branch": doc.branch,
	}


def _append_lane_rows(
	se,
	lane,
	tag,
	common,
	*,
	source_item,
	source_wh,
	alloy_item,
	alloy_rows,
	target_item,
	target_wh,
	precision,
):
	"""Append one lane's rows -- its sources, the alloy it consumes, its target -- and
	return the target qty booked.

	Every row carries ``tag``: provenance (``update_parent_batch_id``), child-batch naming
	(``create_child_batches``) and the Customer Gold ledger all read the lane from it, and
	the rows stay contiguous so the lane pricer values the lane on its own.
	"""
	lane_inv_type = lane["inventory_type"] or REGULAR_STOCK

	for allocation in lane["batches"]:
		se.append(
			"items",
			dict(
				common,
				item_code=allocation.get("item_code") or source_item,
				qty=flt(allocation["qty"], precision),
				inventory_type=lane_inv_type,
				customer=lane["customer"],
				batch_no=allocation["batch"],
				s_warehouse=source_wh,
				custom_conversion_lane=tag,
				use_serial_batch_fields=True,
			),
		)

	# Alloy stays "Regular Stock" -- it IS company stock being consumed -- but it is
	# tagged to the lane it funds so its origin entries and Batch Rate contribution
	# can be attributed to the right target batch.
	for allocation in alloy_rows:
		se.append(
			"items",
			dict(
				common,
				item_code=alloy_item,
				qty=flt(allocation["qty"], precision),
				inventory_type=REGULAR_STOCK,
				batch_no=allocation["batch"],
				s_warehouse=source_wh,
				custom_conversion_lane=tag,
				use_serial_batch_fields=True,
			),
		)

	target_qty = flt(lane["target_qty"], precision)
	se.append(
		"items",
		dict(
			common,
			item_code=target_item,
			qty=target_qty,
			inventory_type=lane_inv_type,
			customer=lane["customer"],
			t_warehouse=target_wh,
			custom_conversion_lane=tag,
		),
	)
	return target_qty


def _check_lane_owners(lanes):
	"""A customer-owned lane must name its customer.

	Its target batch is minted for that customer. With none, ``create_child_batches``
	falls back to the voucher's first customer and would hand this batch's metal to
	another owner, so the conversion is refused rather than guessed: the batch master
	needs its customer first.
	"""
	for lane in lanes:
		if lane["inventory_type"] in CUSTOMER_INVENTORY_TYPES and not lane["customer"]:
			frappe.throw(
				_(
					"Batch {0} is {1} but names no customer, so its converted metal would "
					"have no owner. Set the customer on the batch, then convert it."
				).format(frappe.bold(lane.get("batch") or ""), lane["inventory_type"])
			)


def _qty_precision():
	"""Decimals a conversion posts its quantities at: the Stock Entry row's ``transfer_qty``.

	ERPNext rounds each row's ``transfer_qty`` at that field's own precision
	(``StockEntry.set_transfer_qty``), so the builder rounds exactly as the posting will. It
	used the conversion's float precision instead: on gk (2) a 0.477 g source row became 0.48 g
	and overdrew its batch, although the row posts at 3 there -- the app's Property Setter
	(``property_setter_guard``) pins ``transfer_qty`` at 3, and kg-gk's float precision is 3.
	"""
	return cint(frappe.get_precision("Stock Entry Detail", "transfer_qty")) or 3


def _qty_unit(precision):
	"""One unit at ``precision``, plus float slack: the most two correct figures -- the form's
	round() and the server's Banker's flt() -- can differ by on a rounding tie."""
	return 1.0 / (10**precision) + 1e-9


def _allocations_by_lane(self):
	"""``{lane key: [{batch, qty}]}`` for the whole allocation, in FIFO order.

	The lane rows carry their batches as a display string only, so the authoritative
	allocation is re-read from ``source_batch_details`` and grouped with the same
	``get_batch_lane_map`` the lanes were built from -- the two therefore cannot
	disagree. Built once per voucher rather than once per lane, since it costs a
	query.
	"""
	rows = list(self.source_batch_details or [])
	lane_map = get_batch_lane_map([row.batch for row in rows])

	grouped = {}
	for row in rows:
		inventory_type, customer = lane_map.get(row.batch, (REGULAR_STOCK, None))
		key = (inventory_type or REGULAR_STOCK, customer or None)
		grouped.setdefault(key, []).append({"batch": row.batch, "qty": flt(row.qty)})

	return grouped


def make_multiple_metal_stock_entry(self):
	source_wh = self.source_warehouse
	# RULE B (canonical lock order): pre-lock source + target Bins in sorted order so
	# concurrent conversions acquire shared item+warehouse Bins in the same sequence.
	from jewellery_erpnext.jewellery_erpnext.lock_order import (
		lock_bins,
		preallocate_series_for_docs,
	)

	# RULE A (canonical lock order): pin the Stock Entry naming-series row BEFORE the
	# Bins (Series-then-Bin) -- fixes the Bin-before-Series inversion behind F-002
	# 1213 cycles. Additive: SELECT ... FOR UPDATE only, re-entrant with insert naming.
	_series_stub = frappe.new_doc("Stock Entry")
	_series_stub.company = self.company
	_series_stub.stock_entry_type = "Repack-Metal Conversion"
	preallocate_series_for_docs(_series_stub)

	_prelock = [(r.item_code, source_wh) for r in self.mc_source_table]
	_prelock.append((self.get("m_target_item"), self.get("target_warehouse")))
	lock_bins(_prelock)
	se = frappe.get_doc(
		{
			"doctype": "Stock Entry",
			"stock_entry_type": "Repack-Metal Conversion",
			"purpose": "Repack",
			"company": self.company,
			"custom_metal_conversion_reference": self.name,
			# "inventory_type": inventory_type,
			# "_customer": self.customer,
			"auto_created": 1,
			"branch": self.branch,
		}
	)
	se.branch = self.branch
	inventory_types_source = set()
	source_item = []
	target_item = []
	inventory_wise_data = {}
	for row in self.mc_source_table:
		if inventory_wise_data.get(row.inventory_type):
			inventory_wise_data[row.inventory_type]["qty"] += row.total
		else:
			inventory_wise_data[row.inventory_type] = {
				"customer": row.get("customer"),
				"qty": row.total,
			}
		source_item.append(
			{
				"item_code": row.item_code,
				"qty": row.qty,
				"inventory_type": row.inventory_type or "Regular Stock",
				"batch_no": row.batch,
				"department": self.department,
				"employee": self.employee,
				"manufacturer": self.manufacturer,
				"s_warehouse": source_wh,
			},
		)
		se.inventory_type = row.inventory_type or "Regular Stock"
		inventory_types_source.add(row.inventory_type or "Regular Stock")
	if len(inventory_types_source) > 1:
		frappe.throw(
			_(
				"Inventory types in <b>Source Table</b> are not consistent. Please check."
			)
		)

	for row in inventory_wise_data:
		qty, purity_percentage = self.get_mc_table_purity(
			self.m_target_item, self.m_target_qty
		)
		target_item.append(
			{
				"item_code": self.m_target_item,
				"qty": (inventory_wise_data[row]["qty"] / purity_percentage),
				"inventory_type": row,
				"customer": inventory_wise_data[row].get("customer"),
				"department": self.department,
				"employee": self.employee,
				"manufacturer": self.manufacturer,
				"t_warehouse": source_wh,
			}
		)
	if self.alloy and self.alloy_qty > 0:
		if self.alloy_check == 0:
			source_item.append(
				{
					"item_code": self.alloy,
					"qty": self.alloy_qty,
					"inventory_type": se.inventory_type or "Regular Stock",
					"batch_no": self.alloy_batch,
					"department": self.department,
					"employee": self.employee,
					"manufacturer": self.manufacturer,
					"s_warehouse": source_wh,
				}
			)
		if self.alloy_check == 1:
			target_item.append(
				{
					"item_code": self.alloy,
					"qty": self.alloy_qty,
					"inventory_type": se.inventory_type or "Regular Stock",
					"department": self.department,
					"employee": self.employee,
					"manufacturer": self.manufacturer,
					"t_warehouse": source_wh,
				}
			)
	for row in source_item:
		se.append(
			"items",
			{
				"item_code": row["item_code"],
				"qty": row["qty"],
				"inventory_type": row["inventory_type"] or "Regular Stock",
				"batch_no": row["batch_no"],
				"department": row["department"],
				"employee": row["employee"],
				"manufacturer": row["manufacturer"],
				"s_warehouse": row["s_warehouse"],
				"use_serial_batch_fields": True,
			},
		)
	for row in target_item:
		se.append(
			"items",
			{
				"item_code": row["item_code"],
				"qty": row["qty"],
				"inventory_type": row["inventory_type"] or "Regular Stock",
				"department": row["department"],
				"employee": row["employee"],
				"manufacturer": row["manufacturer"],
				"t_warehouse": row["t_warehouse"],
			},
		)

	se.save()
	se.submit()
	frappe.db.set_value(self.doctype, self.name, "stock_entry", se.name)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_filtered_batches(doctype, txt, searchfield, start, page_len, filters):
	data = get_batch_no(doctype, txt, searchfield, start, page_len, filters)
	return data


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_source_batches(doctype, txt, searchfield, start, page_len, filters):
	"""Batch picker for Source Batch Details: the Source Item's batches in the warehouse.

	Customer batches are left out wherever the save would refuse them -- a Finding source
	(point 4), a Finding target (point 1) or a melting loss -- so they are not selectable.
	"""
	if not filters.get("item_code"):
		return []
	batches = get_batch_no(doctype, txt, searchfield, start, page_len, filters)
	regular_only = (
		cint(filters.get("is_melting_loss"))
		or is_finding_item(filters.get("item_code"))
		or is_finding_item(filters.get("target_item"))
	)
	if not regular_only:
		return batches
	lane_map = get_batch_lane_map([row[0] for row in batches])
	return [
		row
		for row in batches
		if lane_map.get(row[0], (REGULAR_STOCK, None))[0]
		not in CUSTOMER_INVENTORY_TYPES
	]


def get_batch_details(batch):
	batch_details = frappe.get_doc("Batch", batch)
	return batch_details


def lane_tag(inventory_type, customer):
	"""The value stamped onto ``Stock Entry Detail.custom_conversion_lane``.

	The lane a row belongs to cannot be re-derived downstream for every row: alloy
	consume rows are booked "Regular Stock" yet legitimately fund a customer lane,
	and no per-lane alloy proportion is stored anywhere else. So the builder writes
	the lane explicitly and ``create_child_batches`` /
	``update_parent_batch_id`` key off it.
	"""
	return f"{inventory_type or REGULAR_STOCK}|{customer or ''}"


def cancel_conversion_stock_entries(doc):
	"""Cancel the conversion Stock Entry this document generated, through its controller.

	Found by the reverse link every generated entry carries
	(``custom_metal_conversion_reference``), so conversions submitted before the forward
	``stock_entry`` link was saved are covered too. ERPNext refuses the cancel when an
	output batch has already been used, and that refusal blocks this cancellation as a
	whole: a conversion is never left half-cancelled.
	"""
	for se_name in frappe.db.get_all(
		"Stock Entry",
		{
			"custom_metal_conversion_reference": doc.name,
			"stock_entry_type": CONVERSION_SE_TYPE,
			"auto_created": 1,
			"docstatus": 1,
		},
		pluck="name",
	):
		frappe.get_doc("Stock Entry", se_name).cancel()


def _has_customer_owned_source(rows, lane_map):
	"""True when any source row is customer metal -- by its batch, which is the physical truth
	(``row_ownership`` rule 1); a row without a batch is judged by its own type."""
	for row in rows:
		inventory_type = (
			lane_map.get(row.batch, (REGULAR_STOCK, None))[0]
			if row.get("batch")
			else row.get("inventory_type")
		)
		if inventory_type in CUSTOMER_INVENTORY_TYPES:
			return True
	return False


def validate_customer_metal_target(doc):
	"""Customer stock converts only into Metal: refuse a Finding target over customer stock.

	Both a customer Metal and a customer Finding source are refused -- a Finding target is made
	from Regular Stock only.

	Applies to Metal Conversions documents only. SNC settlement's auto-created
	Repack-Metal Conversion entries (``customer_subcontracting/sub_utils/snc.py``) convert a
	customer's metal into the Finding used in that customer's own piece, mirrored by the
	borrowed Finding converted back to metal -- an ownership swap the business approved as an
	exception, so it is deliberately not checked here.

	Single Metal Converter only -- the multiple converter is not used. Ownership is read from
	the source batches of the FIFO draw (``source_batch_details``), as
	``_has_customer_owned_source`` does. The draw already skips customer batches for a Finding
	target (``update_source_betch``); this is the guard that holds whatever filled the rows.
	Melting loss books scrap, not a target item, so it is out of scope.
	"""
	if doc.get("is_melting_loss") or cint(doc.multiple_metal_converter):
		return

	target_item = doc.target_item
	if not is_finding_item(target_item):
		return

	rows = doc.get("source_batch_details") or []

	lane_map = get_batch_lane_map([row.batch for row in rows if row.get("batch")])
	if _has_customer_owned_source(rows, lane_map):
		frappe.throw(
			_(
				"Customer stock (Metal or Finding) cannot be converted into a Finding item ({0}). "
				"Select a Metal target item, or use only Regular Stock as the source."
			).format(frappe.bold(target_item)),
			title=_("Conversion Not Allowed"),
		)


def validate_customer_finding_source(doc):
	"""A customer Finding batch may not be a source, whatever the target (point 4).

	The final guard on the Source Batch Details rows, as ``validate_customer_metal_target`` is
	for point 1: ``update_source_betch`` already skips such batches in its FIFO pick and
	refuses them when entered by hand. Single Metal Converter only; melting loss draws
	Regular Stock alone. SNC settlement's auto-created entries are not Metal Conversions
	documents and stay out of scope (approved exception, as for point 1).
	"""
	if doc.get("is_melting_loss") or cint(doc.multiple_metal_converter):
		return
	if not is_finding_item(doc.source_item):
		return

	rows = doc.get("source_batch_details") or []
	lane_map = get_batch_lane_map([row.batch for row in rows if row.get("batch")])
	if _has_customer_owned_source(rows, lane_map):
		frappe.throw(
			"Customer Finding batches cannot be used as a source in Metal Conversion.",
			title=_("Conversion Not Allowed"),
		)


def validate_source_target_differ(doc):
	"""Refuse a conversion of an item into itself.

	Same item means same purity and attributes, so nothing is converted -- the entry only
	moves the source batches into a new batch (MCON00379). Single Metal Converter only;
	melting loss books scrap, not a target item.
	"""
	if doc.get("is_melting_loss") or cint(doc.multiple_metal_converter):
		return
	if doc.source_item and doc.source_item == doc.target_item:
		frappe.throw(
			_(
				"Source Item and Target Item are the same ({0}). Select a different Target Item "
				"to convert into."
			).format(frappe.bold(doc.source_item)),
			title=_("Conversion Not Allowed"),
		)


FINDING_CATEGORY = "Finding Category"
FINDING_SIZE = "Finding Size"


def validate_finding_to_finding(doc):
	"""Finding -> Finding is a resize only: same Finding Category, a different Finding Size,
	and every other variant attribute (metal type/touch/purity/colour, sub-category) equal.

	Single Metal Converter only -- the multiple converter is not used. A blank Finding Size on
	either side is refused, since a size change cannot be shown. Melting loss books scrap, not
	a target item, so it is out of scope.
	"""
	if doc.get("is_melting_loss") or cint(doc.multiple_metal_converter):
		return
	source_item, target_item = doc.source_item, doc.target_item
	if not (is_finding_item(source_item) and is_finding_item(target_item)):
		return

	attributes = _variant_attributes([source_item, target_item])
	reasons = _finding_resize_errors(
		attributes.get(source_item, {}), attributes.get(target_item, {})
	)
	if reasons:
		frappe.throw(
			_(
				"A Finding can only be converted into a Finding of the same Finding Category "
				"with a different Finding Size and all other attributes the same."
			)
			+ "<br><br>"
			+ _("{0} cannot be converted into {1}:").format(
				frappe.bold(source_item), frappe.bold(target_item)
			)
			+ "<ul>"
			+ "".join(f"<li>{reason}</li>" for reason in reasons)
			+ "</ul>",
			title=_("Conversion Not Allowed"),
		)


def _variant_attributes(item_codes):
	"""``{item_code: {attribute: attribute_value}}`` in one read."""
	attributes = {}
	for row in frappe.get_all(
		"Item Variant Attribute",
		filters={"parent": ["in", list(set(item_codes))]},
		fields=["parent", "attribute", "attribute_value"],
	):
		attributes.setdefault(row.parent, {})[row.attribute] = row.attribute_value
	return attributes


def _finding_resize_errors(source, target):
	"""Why ``source`` may not be resized into ``target`` -- empty when it may."""
	reasons = []
	if source.get(FINDING_CATEGORY) != target.get(FINDING_CATEGORY):
		reasons.append(
			_("{0} differs: {1} → {2}").format(
				FINDING_CATEGORY,
				source.get(FINDING_CATEGORY) or "-",
				target.get(FINDING_CATEGORY) or "-",
			)
		)

	source_size, target_size = source.get(FINDING_SIZE), target.get(FINDING_SIZE)
	if not source_size or not target_size:
		missing_on = [
			side
			for side, size in ((_("source"), source_size), (_("target"), target_size))
			if not size
		]
		reasons.append(
			_("{0} is missing on the {1} item").format(
				FINDING_SIZE, " and ".join(missing_on)
			)
		)
	elif source_size == target_size:
		reasons.append(
			_("{0} is the same ({1}); only a size change is allowed").format(
				FINDING_SIZE, source_size
			)
		)

	for attribute in sorted(
		(set(source) | set(target)) - {FINDING_CATEGORY, FINDING_SIZE}
	):
		if source.get(attribute) != target.get(attribute):
			reasons.append(
				_("{0} differs: {1} → {2}").format(
					attribute,
					source.get(attribute) or "-",
					target.get(attribute) or "-",
				)
			)
	return reasons
