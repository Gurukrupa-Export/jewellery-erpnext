# Copyright (c) 2024, 8848 Digital LLP and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt

from jewellery_erpnext.jewellery_erpnext.customization.stock_reconciliation.stock_reonciliation import (
	CHILD_STATUS_FIELD,
	DRAFT_STATE,
	GRAM_FACTORS,
	LOCKED_CHILD_TABLES,
	PRECISION,
	_has_field,
	check_items_locked_in_approval,
	pure_weight,
	purity_items,
	reconciliation_status,
)
from jewellery_erpnext.utils import bulk_map

DAILY = "Daily Stock Reconciliation"


def _counted_rows(doc):
	return doc.get("daily_stock_reconciliation"), [
		(row.item_code, flt(row.qty), flt(row.gross_weight), cint(row.counted))
		for row in doc.get("items") or []
	]


def match_qty_and_weight(row_name, typed, saved, factor):
	"""``(qty, weight)`` of a gram or carat item, saying the same. ``typed`` and ``saved`` are such pairs.
	The one changed since the last save sets the other, so a corrected weight reaches the quantity,
	which is what the daily check compares. Used by the count and by a daily check counted in place."""
	qty, weight = (flt(value, PRECISION) for value in typed)
	from_weight = flt(weight / factor, PRECISION)
	if not weight or qty == from_weight or flt(qty * factor, PRECISION) == weight:
		return typed
	qty_changed = not saved or flt(saved[0], PRECISION) != qty
	weight_changed = not saved or flt(saved[1], PRECISION) != weight
	if weight_changed and (not qty or not qty_changed):
		return from_weight, typed[1]
	if weight_changed:
		frappe.throw(
			_(
				"{0} has quantity {1} but weight {2} g, which is quantity {3}. Correct one of them, or clear one and it is worked out."
			).format(
				row_name,
				f"{qty:.{PRECISION}f}",
				f"{weight:.{PRECISION}f}",
				f"{from_weight:.{PRECISION}f}",
			),
			title=_("Quantity and Weight Differ"),
		)
	return typed[0], flt(qty * factor, PRECISION) if qty_changed else typed[1]


class PhysicalStockReconciliation(Document):
	def before_validate(self):
		"""Its rows can't change while its Stock Reconciliation is in Send For Approval (the state
		this child showed before the save). Header fields stay editable."""
		check_items_locked_in_approval(
			self,
			CHILD_STATUS_FIELD,
			LOCKED_CHILD_TABLES,
			self.get("stock_reconcillation"),
		)
		if self.get("daily_stock_reconciliation"):
			self.set_daily_header()

	def validate(self):
		self.validate_daily_link()
		self.validate_stock_reconciliation_link()
		self.set_stock_reconciliation_status()
		self.validate_item_codes()
		self.set_daily_counts()
		self.set_pure_weight()

	def on_update(self):
		self.release_from_daily_check()

	def before_cancel(self):
		"""The count of a daily check that is sent or submitted stays with it. Cancelling the check frees
		the count, with its status unchanged."""
		self.check_daily_in_draft()

	def on_trash(self):
		self.check_daily_in_draft()

	def check_daily_in_draft(self):
		daily = self.get("daily_stock_reconciliation")
		state = daily and frappe.db.get_value(
			DAILY, daily, ["docstatus", "workflow_state"], as_dict=True
		)
		if state and (
			state.docstatus == 1
			or (
				state.docstatus == 0
				and state.workflow_state not in (None, "", DRAFT_STATE)
			)
		):
			frappe.throw(
				_(
					"This count belongs to {0}, which is {1}. It can be cancelled or deleted only "
					"while {0} is in Draft."
				).format(
					frappe.bold(daily),
					reconciliation_status(state.workflow_state, state.docstatus),
				),
				title=_("Daily Stock Reconciliation Not in Draft"),
			)

	def before_submit(self):
		"""A child is submitted together with its Stock Reconciliation (submit_child_reconciliations,
		when the parent is already docstatus 1 in the same transaction), never ahead of it: its state
		follows the parent's (Draft, Send For Approval, Submitted)."""
		if not self.get("stock_reconcillation"):
			return
		reco = self._stock_reconciliation()
		if reco and reco.docstatus != 1:
			frappe.throw(
				_(
					"Physical Stock Reconciliation is submitted together with its Stock Reconciliation "
					"{0} ({1}). Submit or approve the Stock Reconciliation instead."
				).format(
					frappe.bold(self.stock_reconcillation),
					reconciliation_status(reco.get("workflow_state"), reco.docstatus),
				),
				title=_("Submitted With Its Stock Reconciliation"),
			)

	def _stock_reconciliation(self):
		fields = ["docstatus"]
		for field in ("workflow_state", "custom_department"):
			if _has_field("Stock Reconciliation", field):
				fields.append(field)
		return frappe.db.get_value(
			"Stock Reconciliation", self.stock_reconcillation, fields, as_dict=True
		)

	def validate_stock_reconciliation_link(self):
		"""A draft child may only be linked to a Stock Reconciliation in Draft, of the child's own
		department (the form's dropdown offers only those). Checked when the link is set or
		changed; a child submitted together with its (by then submitted) parent is not."""
		if self.docstatus != 0 or not self.get("stock_reconcillation"):
			return
		if not (self.is_new() or self.has_value_changed("stock_reconcillation")):
			return
		reco = self._stock_reconciliation()
		if not reco:
			return
		state = reconciliation_status(reco.get("workflow_state"), reco.docstatus)
		if reco.docstatus != 0 or (reco.get("workflow_state") and state != DRAFT_STATE):
			frappe.throw(
				_(
					"Stock Reconciliation {0} is {1}. Link a Stock Reconciliation in Draft."
				).format(frappe.bold(self.stock_reconcillation), state),
				title=_("Stock Reconciliation Not in Draft"),
			)
		department = reco.get("custom_department")
		if department and self.get("department") and department != self.department:
			frappe.throw(
				_("Stock Reconciliation {0} belongs to {1}, not {2}.").format(
					frappe.bold(self.stock_reconcillation), department, self.department
				),
				title=_("Different Department"),
			)

	def set_stock_reconciliation_status(self):
		"""Show the linked Stock Reconciliation's status (kept in step by its hooks)."""
		if not _has_field(self.doctype, CHILD_STATUS_FIELD) or not self.get(
			"stock_reconcillation"
		):
			return
		reco = self._stock_reconciliation()
		if reco:
			setattr(
				self,
				CHILD_STATUS_FIELD,
				reconciliation_status(reco.get("workflow_state"), reco.docstatus),
			)

	def validate_item_codes(self):
		"""Item Code is required on every row without a Manufacturing Work Order, unless
		Previous Physical Stock Reconciliation is ticked (as on the Stock Reconciliation). The form's
		mandatory_depends_on says the same; the server does not evaluate it."""
		if self.get("previous_child_stock_reconciliation"):
			return
		for row in self.get("items") or []:
			if not row.get("item_code") and not row.get("manufacturing_work_order"):
				frappe.throw(
					_("Row #{0}: Item Code is required.").format(row.idx),
					title=_("Missing Item Code"),
				)

	def set_pure_weight(self):
		"""Pure weight of each row: qty x purity % / 100, truncated to 3 decimals (items with a
		metal purity except Alloy, else 0), as on the Stock Reconciliation."""
		purities = purity_items([row.item_code for row in self.items])
		for row in self.items:
			row.pure_weight = (
				pure_weight(row.qty, purities[row.item_code])
				if row.item_code in purities
				else 0.0
			)

	# --- counts for a Daily Stock Reconciliation --------------------------------------------------

	def set_daily_header(self):
		"""Company and warehouse are the daily check's own, whatever the form sent."""
		daily = frappe.db.get_value(
			DAILY,
			self.daily_stock_reconciliation,
			["company", "warehouse", "department", "posting_date"],
			as_dict=True,
		)
		if not daily:
			return
		self.company, self.set_warehouse = daily.company, daily.warehouse
		self.department, self.posting_date = daily.department, daily.posting_date
		self.purpose = self.purpose or "Stock Reconciliation"
		for row in self.get("items") or []:
			row.warehouse = daily.warehouse

	def validate_daily_link(self):
		"""A count belongs to one document, and changes only while its daily check is in Draft."""
		old = self.get_doc_before_save()
		linked = {
			self.get("daily_stock_reconciliation"),
			old.get("daily_stock_reconciliation") if old else None,
		} - {None, ""}
		if not linked:
			return
		if self.get("stock_reconcillation") and self.get("daily_stock_reconciliation"):
			frappe.throw(
				_(
					"Link either a Stock Reconciliation or a Daily Stock Reconciliation, not both."
				)
			)
		if self.docstatus == 1 and old and _counted_rows(self) == _counted_rows(old):
			return  # submitted by the user as it was saved: allowed whatever the daily check's state
		for name in sorted(linked):
			daily = frappe.db.get_value(
				DAILY, name, ["docstatus", "workflow_state"], as_dict=True
			)
			if daily and (
				daily.docstatus != 0
				or daily.workflow_state not in (None, "", DRAFT_STATE)
			):
				frappe.throw(
					_(
						"{0} is {1}. Its count can be entered or changed only while it is in Draft."
					).format(
						frappe.bold(name),
						reconciliation_status(daily.workflow_state, daily.docstatus),
					),
					title=_("Daily Stock Reconciliation Not in Draft"),
				)

	def release_from_daily_check(self):
		"""The link was taken off here: the daily check that names this count as its chosen one forgets
		it too, so that a count (this one again, or another) can be chosen."""
		old = self.get_doc_before_save()
		daily = old.get("daily_stock_reconciliation") if old else None
		if not daily or daily == self.get("daily_stock_reconciliation"):
			return
		if (
			frappe.db.get_value(DAILY, daily, "physical_stock_reconciliation")
			== self.name
		):
			frappe.db.set_value(DAILY, daily, "physical_stock_reconciliation", None)

	def set_daily_counts(self):
		"""A row is counted when it has a quantity or a weight, or is ticked Counted (really zero)."""
		if not self.get("daily_stock_reconciliation"):
			return
		units = bulk_map("Item", [row.item_code for row in self.items], ["stock_uom"])
		old = self.get_doc_before_save()
		saved = {row.name: row for row in (old.items if old else [])}
		for row in self.items:
			if flt(row.qty) < 0 or flt(row.gross_weight) < 0:
				frappe.throw(
					_("Row #{0}: a counted quantity can't be negative.").format(row.idx)
				)
			factor = GRAM_FACTORS.get((units.get(row.item_code) or {}).get("stock_uom"))
			if factor:
				before = saved.get(row.name)
				row.qty, row.gross_weight = match_qty_and_weight(
					_("Row #{0}: {1}").format(row.idx, frappe.bold(row.item_code)),
					(row.qty, row.gross_weight),
					(before.qty, before.gross_weight) if before else None,
					factor,
				)
			row.counted = int(
				bool(flt(row.qty) or flt(row.gross_weight) or cint(row.counted))
			)

	@frappe.whitelist()
	def fetch_daily_stock_items(self):
		"""One row per item of the linked Daily Stock Reconciliation, to be counted. The system
		quantity is not shown, so the count is what the scale says."""
		daily = frappe.get_doc(DAILY, self.daily_stock_reconciliation)
		daily.check_permission("read")
		self.set_daily_header()
		self.set("items", [])
		for item_code in dict.fromkeys(row.item_code for row in daily.items):
			self.append("items", {"item_code": item_code, "warehouse": daily.warehouse})
		details = bulk_map(
			"Item", [row.item_code for row in self.items], ["item_name", "item_group"]
		)
		for row in self.items:
			item = details.get(row.item_code) or {}
			row.item_name, row.item_group = (
				item.get("item_name"),
				item.get("item_group"),
			)

	@frappe.whitelist()
	def fetch_previous_child_stock_reconcilation(self):
		if self.previous_child_stock_reconciliation == 1:
			from jewellery_erpnext.utils import get_doc_values

			for item in self.previous_child_stock:
				# Only the name is returned; still raises "not found" like get_doc did.
				stock = get_doc_values(
					"Physical Stock Reconciliation",
					{
						"box_number": item.box_number,
						"set_warehouse": self.set_warehouse,
						"docstatus": 1,
					},
					["name"],
				)
				if stock:
					return stock.name

	@frappe.whitelist()
	def fetch_stock_reconciliation_item(self):
		if self.previous_child_stock_reconciliation == 1:
			stock_reconciliation = frappe.get_doc(
				"Stock Reconciliation", self.stock_reconcillation
			)
			self.items = []
			for item in stock_reconciliation.items:
				self.append(
					"items",
					{
						"item_code": item.item_code,
						"warehouse": item.warehouse,
						"qty": item.qty,
						"valuation_rate": item.valuation_rate,
					},
				)

	# pass
