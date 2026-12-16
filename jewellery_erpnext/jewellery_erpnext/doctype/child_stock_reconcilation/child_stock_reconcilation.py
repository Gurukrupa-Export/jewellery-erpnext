# Copyright (c) 2024, 8848 Digital LLP and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

from jewellery_erpnext.jewellery_erpnext.customization.stock_reconciliation.stock_reonciliation import (
	CHILD_STATUS_FIELD,
	DRAFT_STATE,
	LOCKED_CHILD_ITEM_FIELDS,
	_has_field,
	check_items_locked_in_approval,
	purity_items,
	reconciliation_status,
)
from jewellery_erpnext.jewellery_erpnext.doc_events.supplier_metal_limit import (
	pure_weight,
)


class ChildStockReconcilation(Document):
	def before_validate(self):
		"""Its rows can't change while its Stock Reconciliation is in Send For Approval (the state
		this child showed before the save). Header fields stay editable."""
		check_items_locked_in_approval(
			self,
			CHILD_STATUS_FIELD,
			LOCKED_CHILD_ITEM_FIELDS,
			self.get("stock_reconcillation"),
		)

	def validate(self):
		self.validate_stock_reconciliation_link()
		self.set_stock_reconciliation_status()
		self.validate_item_codes()
		self.set_pure_weight()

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
					"Child Stock Reconcilation is submitted together with its Stock Reconciliation "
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
		Previous Child Stock Reconciliation is ticked (as on the Stock Reconciliation). The form's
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
		"""Pure weight of each row: qty x purity % / 100 (items with a metal purity except
		Alloy, else 0), as on the Stock Reconciliation."""
		purities = purity_items([row.item_code for row in self.items])
		for row in self.items:
			row.pure_weight = (
				pure_weight(row.qty, purities[row.item_code])
				if row.item_code in purities
				else 0.0
			)

	@frappe.whitelist()
	def fetch_previous_child_stock_reconcilation(self):
		if self.previous_child_stock_reconciliation == 1:
			from jewellery_erpnext.utils import get_doc_values

			for item in self.previous_child_stock:
				# Only the name is returned; still raises "not found" like get_doc did.
				stock = get_doc_values(
					"Child Stock Reconcilation",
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
