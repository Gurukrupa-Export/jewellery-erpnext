import frappe
from frappe import _
from frappe.utils import flt

from jewellery_erpnext.jewellery_erpnext.customization.utils.serial_ownership import (
	_as_of,
	_row_serials,
	last_inward_lanes,
)
from jewellery_erpnext.jewellery_erpnext.doc_events.sales_invoice import (
	get_allowed_item_types,
	set_gst_details,
)

# Sales Types whose rows are booked in a lane fixed by the Sales Type (see ``row_lane``).
LOCKED_SALES_TYPES = ("Outright", "Outwork", "Hybrid")

# A Hybrid note carries this service line for the customer's own metal being worked on.
HYBRID_CHARGE_ITEM = "Subcontracting Charges"


def row_lane(doc, row):
	"""``(inventory_type, customer)`` the Sales Type books this row in, or None to leave it.

	Outright: Regular Stock, no customer.
	Outwork: Customer Goods, the note's customer.
	Hybrid: the "Subcontracting Charges" row is Customer Goods with the note's customer; every
	other row is Regular Stock with no customer.
	"""
	sales_type = doc.get("sales_type")
	if sales_type == "Outright":
		return "Regular Stock", None
	if sales_type == "Outwork":
		return "Customer Goods", doc.customer
	if sales_type == "Hybrid":
		if row.get("item_code") == HYBRID_CHARGE_ITEM:
			return "Customer Goods", doc.customer
		return "Regular Stock", None
	return None


def set_row_inventory_dimension(self, method=None):
	"""Lock each row's Source Inventory Type / Source Customer to the Sales Type.

	See ``row_lane`` for the rule. Any other Sales Type is left exactly as
	``set_sales_inventory_type`` resolved it. Runs after that hook, so the Sales Type wins over
	whatever the batch or the row held, and the user's edit is undone.
	"""
	if self.docstatus > 1:
		return

	rows = self.get("items") or []
	if not rows or self.get("sales_type") not in LOCKED_SALES_TYPES:
		return

	meta = frappe.get_meta(rows[0].doctype)
	if not meta.has_field("inventory_type"):
		return

	mirror = bool(self.get("is_internal_customer")) and meta.has_field(
		"to_inventory_type"
	)

	for row in rows:
		inventory_type, customer = row_lane(self, row)
		row.set("inventory_type", inventory_type)
		if meta.has_field("customer"):
			row.set("customer", customer)
		# Same mirror ``set_sales_inventory_type`` keeps for an internal-customer transfer.
		if mirror and row.get("target_warehouse"):
			row.set("to_inventory_type", inventory_type)
			if meta.has_field("to_customer"):
				row.set("to_customer", customer)


def validate_serial_lane(self, method=None):
	"""Before submit: refuse, naming the rows, a piece that is in stock in another lane.

	ERPNext (``StockLedgerEntry.validate_serial_no_inventory_dimension``) refuses an outward
	serialized entry whose Inventory Type / Customer differs from that serial's last inward
	entry. ``set_row_inventory_dimension`` fixes every row's lane from the Sales Type, so a
	piece received in another lane can never be delivered on that note -- for example a
	company-made piece (Regular Stock, no customer) on an Outwork note. Say so here, with the
	row and both lanes, instead of the generic "not available in the selected inventory
	dimensions".

	Only a lane that is known and different is reported; a piece with no recorded lane is left
	to ERPNext. Other Sales Types are untouched.
	"""
	if self.get("sales_type") not in LOCKED_SALES_TYPES:
		return

	rows = [
		row
		for row in self.get("items") or []
		if row.get("serial_no") or row.get("serial_and_batch_bundle")
	]
	serials_by_row = _row_serials(rows)
	if not serials_by_row:
		return

	lanes = last_inward_lanes(
		{
			(row.item_code, serial)
			for row in rows
			for serial in serials_by_row.get(id(row), ())
		},
		_as_of(self),
	)

	wrong = []
	for row in rows:
		expected = row_lane(self, row)
		for serial in serials_by_row.get(id(row), ()):
			lane = lanes.get((row.item_code, serial))
			if lane and lane[0] and (lane[0], lane[1] or None) != expected:
				wrong.append((row.idx, serial, lane, expected))

	if not wrong:
		return

	def _lane_text(inventory_type, customer):
		return f"{inventory_type} ({customer})" if customer else inventory_type

	lines = [
		_(
			"Row {0}: Serial No {1} is in stock as {2}, but Sales Type {3} books {4}"
		).format(idx, serial, _lane_text(*lane), self.sales_type, _lane_text(*expected))
		for idx, serial, lane, expected in wrong[:10]
	]
	if len(wrong) > 10:
		lines.append(_("... and {0} more").format(len(wrong) - 10))
	frappe.throw(
		_(
			"These pieces are in stock in another lane and cannot be delivered on this note:"
		)
		+ "<br>"
		+ "<br>".join(lines),
		title=_("Inventory Type mismatch"),
	)


def validate(self, method):
	bom_cache = {}
	for row in self.items:
		if row.bom:
			if row.bom not in bom_cache:
				bom_cache[row.bom] = frappe.get_doc("BOM", row.bom)
			if row.against_sales_order:
				bom_doc = bom_cache[row.bom]
				row.custom_diamond_pcs = bom_doc.total_diamond_pcs
				row.custom_gemstone_pcs = bom_doc.total_gemstone_pcs
				row.custom_other_weight = bom_doc.total_other_weight
				row.custom_metal_weight = bom_doc.total_metal_weight
				row.custom_finding_weight = bom_doc.finding_weight
				row.custom_diamond_weight = bom_doc.total_diamond_weight_in_gms
				row.custom_gemstone_weight = bom_doc.total_gemstone_weight_in_gms
				row.custom_gross_weight = bom_doc.gross_weight
	diamond_pcs = gemstone_pcs = other_weight = metal_weight = 0
	finding_weight = diamond_weight = gemstone_weight = gross_weight = 0
	for r in self.items:
		diamond_pcs += int(r.custom_diamond_pcs or 0)
		gemstone_pcs += float(r.custom_gemstone_pcs or 0)
		other_weight += float(r.custom_other_weight or 0)
		metal_weight += float(r.custom_metal_weight or 0)
		finding_weight += float(r.custom_finding_weight or 0)
		diamond_weight += float(r.custom_diamond_weight or 0)
		gemstone_weight += float(r.custom_gemstone_weight or 0)
		gross_weight += float(r.custom_gross_weight or 0)
	self.custom_diamond_pcs = diamond_pcs
	self.custom_gemstone_pcs = gemstone_pcs
	self.custom_other_weight = other_weight
	self.custom_metal_weight = metal_weight
	self.custom_finding_weight = finding_weight
	self.custom_diamond_weight = diamond_weight
	self.custom_gemstone_weight = gemstone_weight
	self.custom_gross_weight = gross_weight

	# The e-invoice item table and GST used to be copied straight from the
	# Sales Order (a fixed snapshot at mapping time), so removing a row here
	# left stale amounts behind. Rebuild both from whatever items are
	# currently on this Delivery Note instead.
	update_dn_einvoice_items(self, bom_cache)
	self.total = flt(sum(flt(row.amount) for row in self.items))
	set_gst_details(self)
	self.calculate_taxes_and_totals()
	apply_einvoice_item_tax(self)


def _matching_e_invoice_item_parents(sales_type):
	return frappe.get_all(
		"Sales Type Multiselect",
		filters={"parenttype": "E Invoice Item", "sales_type": sales_type},
		pluck="parent",
	)


def _match_einvoice_item(rows, filters):
	"""In-memory equivalent of frappe.db.get_value('E Invoice Item', filters, ['name', 'hsn_code', 'uom'])
	against a prefetched row list. Supports the same filter shapes used here: plain equality,
	('in', [...]) and ('is', 'not set')."""
	for row in rows:
		matched = True
		for field, value in filters.items():
			if isinstance(value, (list, tuple)):
				op, operand = value
				op = str(op).casefold()
				if op == "in":
					if row.get(field) not in operand:
						matched = False
						break
				elif op == "is" and str(operand).casefold() == "not set":
					if row.get(field):
						matched = False
						break
				else:
					raise ValueError(
						f"_match_einvoice_item: unsupported filter operator {op!r}"
					)
			elif row.get(field) != value:
				matched = False
				break
		if matched:
			return row.name, row.hsn_code, row.uom
	return None


def update_dn_einvoice_items(self, bom_cache=None):
	if bom_cache is None:
		bom_cache = {}
	is_branch_customer = frappe.db.get_value(
		"Sales Type Multiselect", {"parent": self.customer, "sales_type": "Branch"}
	)
	# A customer can carry both Outright and Branch; only a Branch Sales
	# document drops making charges (the Sales Order bills them otherwise).
	skip_making = is_branch_customer and self.sales_type == "Branch Sales"
	matching_parents = _matching_e_invoice_item_parents(self.sales_type)
	einvoice_items = frappe.get_all(
		"E Invoice Item",
		fields=[
			"name",
			"hsn_code",
			"uom",
			"is_for_metal",
			"is_for_labour",
			"is_for_making",
			"is_for_finding",
			"is_for_finding_making",
			"is_for_diamond",
			"is_for_gemstone",
			"is_for_hallmarking",
			"is_for_certification",
			"metal_type",
			"metal_purity",
			"finding_category",
			"diamond_type",
		],
		# frappe.db.get_value(dict filters) resolves to ORDER BY creation DESC LIMIT 1
		# (database.py:666 rewrites the sentinel to "creation"; query.py:1349 defaults a
		# directionless field to DESC because db_query_compat is False, while get_all runs
		# with db_query_compat=True and would default to ASC). Match it exactly.
		order_by="creation desc",
	)

	aggregated_metal_items = {}
	aggregated_metal_making_items = {}
	aggregated_finding_items = {}
	aggregated_finding_making_items = {}
	aggregated_diamond_items = {}
	aggregated_gemstone_items = {}
	aggregated_hallmarking_items = {}
	aggregated_certification_items = {}

	def get_einvoice_item(filters):
		return _match_einvoice_item(einvoice_items, filters) or (None, None, None)

	# Prefer the hallmarking item on the customer's Payment Terms (same as the
	# Sales Order); fall back to the newest one only if none is configured.
	allowed_item_types = get_allowed_item_types(self.customer, self.sales_type)
	hallmarking_item, hallmarking_hsn, hallmarking_uom = (
		get_einvoice_item(
			{"is_for_hallmarking": 1, "name": ["in", list(allowed_item_types)]}
		)
		if allowed_item_types
		else (None, None, None)
	)
	if not hallmarking_item:
		hallmarking_item, hallmarking_hsn, hallmarking_uom = get_einvoice_item(
			{"is_for_hallmarking": 1}
		)
	certification_item, certification_hsn, certification_uom = get_einvoice_item(
		{"is_for_certification": 1}
	)
	gemstone_item, gemstone_hsn, gemstone_uom = get_einvoice_item(
		{"is_for_gemstone": 1, "name": ["in", matching_parents]}
	)

	def add(bucket, item_code, hsn, uom, amount, qty):
		if not item_code:
			return
		uom = uom or "Nos"
		key = (item_code, uom)
		if key not in bucket:
			bucket[key] = {
				"item_code": item_code,
				"item_name": item_code,
				"uom": uom,
				"hsn_code": hsn,
				"qty": 0,
				"amount": 0,
			}
		bucket[key]["qty"] += qty
		bucket[key]["amount"] += amount

	for row in self.items:
		if not row.bom:
			continue
		bom_doc = bom_cache.get(row.bom)
		if bom_doc is None:
			bom_doc = bom_cache[row.bom] = frappe.get_doc("BOM", row.bom)

		for i in bom_doc.metal_detail:
			if i.is_customer_item:
				continue

			metal_item, metal_hsn, metal_uom = get_einvoice_item(
				{
					"is_for_metal": 1,
					"metal_type": i.metal_type,
					"metal_purity": i.metal_touch,
					"name": ["in", matching_parents],
				}
			)
			add(
				aggregated_metal_items,
				metal_item,
				metal_hsn,
				metal_uom,
				flt(i.amount),
				flt(i.quantity),
			)

			if not skip_making:
				making_item, making_hsn, making_uom = get_einvoice_item(
					{
						"is_for_making": 1,
						"metal_type": i.metal_type,
						"metal_purity": i.metal_touch,
					}
				)
				making_amount = flt(i.making_amount) + flt(i.wastage_amount)
				add(
					aggregated_metal_making_items,
					making_item,
					making_hsn,
					making_uom,
					making_amount,
					flt(i.quantity),
				)

		for i in bom_doc.finding_detail:
			if i.is_customer_item:
				continue

			finding_item, finding_hsn, finding_uom = get_einvoice_item(
				{
					"is_for_finding": 1,
					"metal_type": i.metal_type,
					"metal_purity": i.metal_touch,
					"finding_category": i.finding_category,
				}
			)
			if finding_item:
				add(
					aggregated_finding_items,
					finding_item,
					finding_hsn,
					finding_uom,
					flt(i.amount),
					flt(i.quantity),
				)
			else:
				metal_item, metal_hsn, metal_uom = get_einvoice_item(
					{
						"is_for_metal": 1,
						"metal_type": i.metal_type,
						"metal_purity": i.metal_touch,
						"finding_category": ["is", "not set"],
						"name": ["in", matching_parents],
					}
				)
				add(
					aggregated_metal_items,
					metal_item,
					metal_hsn,
					metal_uom,
					flt(i.amount),
					flt(i.quantity),
				)

			if not skip_making:
				making_amount = flt(i.making_amount) + flt(i.wastage_amount)
				finding_making_item, fm_hsn, fm_uom = get_einvoice_item(
					{
						"is_for_finding_making": 1,
						"metal_type": i.metal_type,
						"metal_purity": i.metal_touch,
						"finding_category": i.finding_category,
					}
				)
				if finding_making_item:
					add(
						aggregated_finding_making_items,
						finding_making_item,
						fm_hsn,
						fm_uom,
						making_amount,
						flt(i.quantity),
					)
				else:
					metal_making_item, mm_hsn, mm_uom = get_einvoice_item(
						{
							"is_for_making": 1,
							"metal_type": i.metal_type,
							"metal_purity": i.metal_touch,
						}
					)
					add(
						aggregated_metal_making_items,
						metal_making_item,
						mm_hsn,
						mm_uom,
						making_amount,
						flt(i.quantity),
					)

		for i in bom_doc.diamond_detail:
			if i.is_customer_item:
				continue
			result = get_einvoice_item(
				{
					"is_for_diamond": 1,
					"diamond_type": i.diamond_type,
					"name": ["in", matching_parents],
				}
			)
			einvoice_item, hsn_code, uom = result
			if not einvoice_item:
				continue
			amount = flt(i.diamond_rate_for_specified_quantity)
			add(
				aggregated_diamond_items,
				einvoice_item,
				hsn_code,
				uom,
				amount,
				flt(i.quantity),
			)

		for i in bom_doc.gemstone_detail:
			if i.is_customer_item:
				continue
			if not gemstone_item:
				continue
			if is_branch_customer:
				amount = flt(i.se_rate) * flt(i.quantity)
			else:
				amount = flt(i.gemstone_rate_for_specified_quantity)
			add(
				aggregated_gemstone_items,
				gemstone_item,
				gemstone_hsn,
				gemstone_uom,
				amount,
				flt(i.quantity),
			)

		if bom_doc.hallmarking_amount:
			add(
				aggregated_hallmarking_items,
				hallmarking_item,
				hallmarking_hsn,
				hallmarking_uom,
				flt(bom_doc.hallmarking_amount),
				1,
			)

		if bom_doc.certification_amount:
			add(
				aggregated_certification_items,
				certification_item,
				certification_hsn,
				certification_uom,
				flt(bom_doc.certification_amount),
				1,
			)

	self.set("custom_invoice_item", [])
	for bucket in (
		aggregated_diamond_items,
		aggregated_metal_items,
		aggregated_finding_items,
		aggregated_gemstone_items,
		aggregated_metal_making_items,
		aggregated_finding_making_items,
		aggregated_hallmarking_items,
		aggregated_certification_items,
	):
		for data in bucket.values():
			data["rate"] = data["amount"] / data["qty"] if data["qty"] else 0
			qty = -data["qty"] if self.is_return else data["qty"]
			self.append(
				"custom_invoice_item",
				{
					"item_code": data["item_code"],
					"item_name": data["item_name"],
					"uom": data["uom"],
					"qty": qty,
					"rate": data["rate"],
					"amount": flt(data["amount"], 3),
				},
			)


def apply_einvoice_item_tax(self):
	"""set_gst_details() already stamped cgst_rate/sgst_rate/igst_rate on
	self.items (all rows share the same rate) - reuse that same rate on the
	custom_invoice_item rows, which don't go through calculate_taxes_and_totals."""
	if not self.get("custom_invoice_item"):
		return
	overall_rate = 0
	if self.items:
		first = self.items[0]
		overall_rate = flt(first.igst_rate) or (
			flt(first.cgst_rate) + flt(first.sgst_rate)
		)
	for row in self.custom_invoice_item:
		row.tax_rate = overall_rate
		row.tax_amount = flt(flt(row.amount) * overall_rate / 100, 2)
		row.amount_with_tax = flt(row.amount) + row.tax_amount
