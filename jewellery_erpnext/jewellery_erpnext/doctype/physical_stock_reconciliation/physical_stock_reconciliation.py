# Copyright (c) 2024, 8848 Digital LLP and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, cstr, flt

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


def people_text(people):
	"""One user a line, each once, as ``counted_by`` keeps them."""
	return "\n".join(dict.fromkeys(user for user in people if user)) or None


def people_of(count):
	"""Everyone who entered or changed a quantity of a count. One saved before ``counted_by`` existed
	knows only who made it and who saved it last."""
	names = cstr(count.get("counted_by")).split("\n")
	return [count.get("owner"), *(names if any(names) else [count.get("modified_by")])]


def _quantities(doc):
	return [
		(
			cstr(row.item_code) or cstr(row.get("manufacturing_work_order")),
			flt(row.qty),
			flt(row.gross_weight),
			bool(flt(row.qty) or flt(row.gross_weight) or cint(row.counted)),
		)
		for row in doc.get("items") or []
	]


def _counted_rows(doc):
	return doc.get("daily_stock_reconciliation"), [
		(
			row.item_code or row.get("manufacturing_work_order"),
			flt(row.qty),
			flt(row.gross_weight),
			cint(row.counted),
		)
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
	if qty_changed and not qty:
		# Not counted, or none found? A wrong guess would hide a shortage, or make one up.
		frappe.throw(
			_(
				"{0}: the quantity was cleared, but its weight {1} g is still there. Clear the weight too. Then tick Counted if none was found, or untick it if it was not counted."
			).format(row_name, f"{weight:.{PRECISION}f}"),
			title=_("Clear the Weight Too"),
		)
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


def check_pieces(row_name, qty, weight, uom):
	"""Of an item in pieces the weight does not give the quantity: alone, it would count as none."""
	if flt(weight) and not flt(qty):
		frappe.throw(
			_(
				"{0} is counted in {1}, so its weight alone is not enough. Enter the quantity, or clear the weight."
			).format(row_name, uom),
			title=_("Quantity Missing"),
		)


class PhysicalStockReconciliation(Document):
	def insert(self, *args, **kwargs):
		"""A count cancelled with its daily check still names it when amended, and Frappe refuses a link
		to a cancelled document. It goes to the draft that amends that check, else it is free."""
		daily = self.get("amended_from") and self.get("daily_stock_reconciliation")
		if daily and frappe.db.get_value(DAILY, daily, "docstatus") == 2:
			self.daily_stock_reconciliation = frappe.db.get_value(
				DAILY,
				{
					"amended_from": daily,
					"docstatus": 0,
					"workflow_state": ["in", ["", DRAFT_STATE]],
				},
				"name",
			)
		return super().insert(*args, **kwargs)

	def before_validate(self):
		"""Its rows can't change while its Stock Reconciliation is in Send For Approval (the state
		this child showed before the save). Header fields stay editable. The count of a daily check has
		its own rule, for the whole form: validate_daily_link."""
		before = self.get_doc_before_save()
		if before and before.get("daily_stock_reconciliation"):
			return
		check_items_locked_in_approval(
			self,
			CHILD_STATUS_FIELD,
			LOCKED_CHILD_TABLES,
			self.get("stock_reconcillation"),
		)

	def validate(self):
		self.set_department()
		if self.get("daily_stock_reconciliation"):
			self.set_daily_header()
		self.validate_daily_link()
		self.validate_stock_reconciliation_link()
		self.set_stock_reconciliation_status()
		self.validate_item_codes()
		self.set_daily_counts()
		self.set_counted_by()
		self.set_pure_weight()

	def on_update(self):
		self.release_from_daily_check()

	def before_cancel(self):
		"""The count of a daily check that is sent or submitted stays with it: it is cancelled together
		with the check, never alone."""
		self.check_daily_in_draft()
		if self.get("daily_stock_reconciliation"):
			self.set(CHILD_STATUS_FIELD, reconciliation_status(None, 2))
		if not self.counted_by:
			# Saved before the field existed: the cancel replaces who changed it last.
			self.counted_by = people_text(
				people_of(
					frappe.db.get_value(
						self.doctype, self.name, ["owner", "modified_by"], as_dict=True
					)
				)
			)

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
		follows the parent's (Draft, Send For Approval, Submitted). So is the count of a daily check
		(DailyStockReconciliation.on_submit)."""
		daily = self.get("daily_stock_reconciliation")
		state = daily and self._daily_state(daily)
		if state and state.docstatus != 1:
			frappe.throw(
				_(
					"This count is submitted together with its Daily Stock Reconciliation {0} ({1}). "
					"Submit or approve that one instead."
				).format(
					frappe.bold(daily),
					reconciliation_status(state.workflow_state, state.docstatus),
				),
				title=_("Submitted With Its Daily Check"),
			)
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

	def _daily_state(self, daily):
		return frappe.db.get_value(
			DAILY, daily, ["docstatus", "workflow_state"], as_dict=True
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
		"""Show the status of the linked Stock Reconciliation (kept in step by its hooks) or daily check
		(DailyStockReconciliation.show_state_on_counts)."""
		if self.get("daily_stock_reconciliation"):
			state = self._daily_state(self.daily_stock_reconciliation)
			if state:
				self.set(
					CHILD_STATUS_FIELD,
					reconciliation_status(state.workflow_state, state.docstatus),
				)
			return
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

	def set_department(self):
		"""A System Manager chooses the department. Everybody else counts for the department of their own
		Employee record; a draft saved before keeps the one it has, whoever saves it. A count submitted
		with its Stock Reconciliation is left alone."""
		from jewellery_erpnext.jewellery_erpnext.doctype.daily_stock_reconciliation.daily_stock_reconciliation import (
			chooses_department,
			my_department,
		)

		if (
			self.docstatus != 0
			or self.flags.ignore_permissions
			or chooses_department()
			or frappe.session.user == "Administrator"
		):
			return
		saved = (
			None
			if self.is_new()
			else frappe.db.get_value(self.doctype, self.name, "department")
		)
		if saved and saved == self.department:
			return
		own = my_department()["department"]
		if not own:
			frappe.throw(
				_(
					"Your user has no active Employee record with a department, so you can't make a count. Ask HR to set it."
				),
				title=_("Department Missing"),
			)
		if self.department and self.department != own:
			frappe.throw(
				_("You can count only for your own department, {0}.").format(
					frappe.bold(own)
				),
				title=_("Different Department"),
			)
		self.department = own

	# --- counts for a Daily Stock Reconciliation --------------------------------------------------

	def set_daily_header(self):
		"""Company, warehouse and date are the daily check's own, whatever the form sent. Its department
		must be this count's: chosen by mistake, another department's check would get these figures."""
		from jewellery_erpnext.jewellery_erpnext.doctype.daily_stock_reconciliation.mismatch_trail import (
			warehouses_of,
		)

		daily = frappe.db.get_value(
			DAILY,
			self.daily_stock_reconciliation,
			["company", "warehouse", "department", "posting_date", "check_type"],
			as_dict=True,
		)
		if not daily:
			return
		self.flags.counts_work_orders = daily.check_type not in (None, "", "Items")
		if self.docstatus == 1:
			return  # submitted with its check, as it was compared there
		if not self.department:
			self.department = daily.department
		elif daily.department and daily.department != self.department:
			frappe.throw(
				_("{0} is a daily check of {1}, not of {2}. Choose one of {2}.").format(
					frappe.bold(self.daily_stock_reconciliation),
					frappe.bold(daily.department),
					frappe.bold(self.department),
				),
				title=_("Different Department"),
			)
		self.company, self.posting_date = daily.company, daily.posting_date
		self.purpose = self.purpose or "Stock Reconciliation"
		if self.flags.counts_work_orders:
			return  # work orders are counted by department, whatever the warehouse
		self.set_warehouse = daily.warehouse
		covered = warehouses_of(daily.warehouse)
		for row in self.get("items") or []:
			# Of a parent, the row says which employee's warehouse was counted.
			if row.warehouse not in covered:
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
			return  # submitted as it was saved: before_submit looks at the daily check's state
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
		"""A row is counted when it has a quantity or a weight, or is ticked Counted (really zero). A
		work order in the count of a work order check was scanned, so it was found."""
		if not self.get("daily_stock_reconciliation"):
			return
		if self.flags.counts_work_orders:
			for row in self.items:
				if row.item_code or flt(row.gross_weight) < 0:
					frappe.throw(
						_(
							"Row #{0}: {1} checks work orders. Scan a work order, and enter its gross weight."
						).format(row.idx, frappe.bold(self.daily_stock_reconciliation))
					)
				row.counted = 1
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
			elif self.docstatus == 0 and row.item_code in units:
				check_pieces(
					_("Row #{0}: {1}").format(row.idx, frappe.bold(row.item_code)),
					row.qty,
					row.gross_weight,
					units[row.item_code].get("stock_uom"),
				)
			row.counted = int(
				bool(flt(row.qty) or flt(row.gross_weight) or cint(row.counted))
			)

	def set_counted_by(self):
		"""Keep everyone who entered or changed a quantity, for the daily check that uses this
		count. Worked out here, whatever the form sent."""
		old = self.get_doc_before_save()
		earlier = old or (
			frappe.get_doc(self.doctype, self.amended_from)
			if self.get("amended_from")
			else None
		)
		people = people_of(earlier) if earlier else []
		if not old or _quantities(self) != _quantities(old):
			people.append(frappe.session.user)
		self.counted_by = people_text(people)

	@frappe.whitelist()
	def fetch_daily_stock_header(self):
		"""Company, warehouse and date of the linked Daily Stock Reconciliation. What is counted is added
		or scanned by hand; rows already here stay."""
		daily = frappe.get_doc(DAILY, self.daily_stock_reconciliation)
		daily.check_permission("read")
		self.set_daily_header()
		if self.flags.counts_work_orders:  # only what is scanned
			self.set("items", [r for r in self.items if r.manufacturing_work_order])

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
