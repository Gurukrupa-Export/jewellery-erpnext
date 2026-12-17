import json
from io import BytesIO

import frappe
from frappe import _
from frappe.utils import flt, get_datetime
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter

from jewellery_erpnext.jewellery_erpnext.customization.utils.demo_customer import (
	is_demo_customer,
)
from jewellery_erpnext.jewellery_erpnext.doc_events.bom import update_totals
from jewellery_erpnext.jewellery_erpnext.doc_events.bom_utils import (
	calculate_gst_rate,
	set_bom_item_details,
)
from jewellery_erpnext.jewellery_erpnext.doc_events.quotation_pricing import (
	_apply_kg_gk_pricing,
	_apply_standard_pricing,
)
from jewellery_erpnext.jewellery_erpnext.doc_events.tracking_bom_utils import (
	keep_po_rate,
	run_cached,
	set_tracking_bom_rate_in_quotation,
	tracking_bom_run_cache,
)


def _get_values_map(doctype, names, fields):
	"""Fetch ``fields`` of many documents in one query, keyed by name.

	Replaces a ``frappe.db.get_value`` per item row. Read it through ``_lookup``.
	"""
	names = list({name for name in names if name})
	if not names:
		return {}
	return {
		d.name: d
		for d in frappe.get_all(
			doctype, filters={"name": ["in", names]}, fields=["name", *fields]
		)
	}


def _lookup(values_map, doctype, name, fieldname):
	"""Read one value from a ``_get_values_map`` result.

	A name the bulk query did not return (empty, missing, or matched only by the database's
	case-insensitive collation) falls back to the original ``frappe.db.get_value``, so the
	result is exactly what the per-row lookup used to give.
	"""
	row = values_map.get(name) if name else None
	if row is not None:
		return row.get(fieldname)
	return frappe.db.get_value(doctype, name, fieldname)


def _get_doc_cached(doctype, name, doc_cache):
	"""``frappe.get_doc`` once per name for the duration of one call (read-only use)."""
	if name not in doc_cache:
		doc_cache[name] = frappe.get_doc(doctype, name)
	return doc_cache[name]


def _query_item_bom(item_code, serial_no):
	bom = frappe.qb.DocType("BOM")
	query = (
		frappe.qb.from_(bom)
		.select(bom.name)
		.where(
			(bom.item == item_code)
			& (
				(bom.tag_no == serial_no)
				| (
					(bom.bom_type == "Finished Goods")
					& (bom.is_active == 1)
					& (bom.docstatus == 1)
				)
				| ((bom.bom_type == "Template") & (bom.docstatus < 2))
			)
		)
		.orderby(
			frappe.qb.terms.Case()
			.when(bom.tag_no == serial_no, 1)
			.when(bom.bom_type == "Finished Goods", 2)
			.when(bom.bom_type == "Template", 3)
			.else_(0),
		)
		.orderby(bom.creation)
		.limit(1)
	)
	return query.run(as_dict=True)


def _find_item_bom(item_code, serial_no, bom_cache):
	"""The item's BOM, else its variant parent's (template item's) BOM.

	Memoised per (item_code, serial_no) for one call: a Quotation repeating an item would
	otherwise run the same queries once per row.
	"""
	key = (item_code, serial_no)
	if key not in bom_cache:
		bom_result = _query_item_bom(item_code, serial_no)

		# If no BOM found for the item, try to find BOM for the variant parent (template item)
		if not bom_result:
			variant_of = frappe.db.get_value("Item", item_code, "variant_of")
			if variant_of:
				bom_result = _query_item_bom(variant_of, serial_no)

		bom_cache[key] = bom_result
	return bom_cache[key]


@frappe.whitelist()
def update_status(quotation_id):
	# The Close / Re-open buttons are only shown to users with submit on the Quotation.
	frappe.has_permission("Quotation", "submit", quotation_id, throw=True)
	status = frappe.db.get_value("Quotation", quotation_id, "status")
	if status != "Closed":
		frappe.db.set_value("Quotation", quotation_id, "status", "Closed")
	else:
		frappe.db.set_value("Quotation", quotation_id, "status", "Open")


def sync_quotation_tax_rate_with_item(self):
	"""
	Quotation has no sales_type field (unlike Sales Order / Sales Invoice /
	Delivery Note), so there's no business-rule template lookup to reuse
	here (see sales_invoice.set_gst_details / sales_order.sync_header_tax_rate).
	Fall back to whatever Item Tax Template the first item resolved on its
	own (core's standard item / item group tax template matching).

	Mirrors doc_events/purchase_invoice.py's sync_tax_row_rate_with_item(),
	adapted for the Sales side's RCM convention: Sales Taxes and Charges
	encodes the RCM deduction as a negative rate directly on the row (no
	add_deduct_tax flag), while the item's own Item Tax Template only
	stores the positive magnitude -- so RCM heads need negating.
	"""
	if not self.get("items") or not self.get("taxes"):
		return

	first_item = self.items[0]
	item_tax_template = first_item.get("item_tax_template")
	if not item_tax_template:
		return

	template_rates = {}
	for row in frappe.get_all(
		"Item Tax Template Detail",
		filters={"parent": item_tax_template},
		fields=["tax_type", "tax_rate"],
	):
		tax_type = row.tax_type or ""
		if "Output" not in tax_type:
			continue
		rate = flt(row.tax_rate)
		if "RCM" in tax_type:
			rate = -abs(rate)
		template_rates[tax_type] = rate

	if not template_rates:
		return

	for tax in self.taxes:
		if tax.account_head in template_rates:
			tax.rate = flt(template_rates[tax.account_head], tax.precision("rate"))


def seed_repair_copy_bom(self):
	"""Use the Repair Order's New BOM as the Copy BOM of a repair row.

	A repair carries two BOMs: ``custom_serial_id_bom`` (the serial's own BOM, unpacked) and
	``custom_new_bom`` (the BOM the repair is manufactured on). Copy BOM is what the Sales
	Order, Manufacturing Plan and the Purchase Order to the job worker run on, so it must be
	the New BOM -- not the item master BOM the later writers would otherwise look up. A Repair
	Order without a New BOM (Manual / CAD design) keeps that lookup.
	"""
	for row in self.items:
		if (
			row.get("order_form_type") == "Repair Order"
			and row.get("custom_new_bom")
			and not row.get("copy_bom")
		):
			row.copy_bom = row.custom_new_bom


def _unserialised_finished_items(rows):
	"""``{row idx: message}`` for finished-piece items that cannot get a serial number later.

	A Quotation row's item becomes a serialised finished piece: the Serial Number Creator makes
	its serial at the end of manufacturing. An item with Maintain Stock or Has Serial No off
	fails only there, weeks later, and by then the submitted Quotation and Sales Order lock both
	fields (ERPNext refuses the change once submitted transactions exist). RI15330-001 reached
	KGGK-SO-26-00615 like that: a sync retry re-saved its template on KGGK, and Item Variant
	Settings copied the template's 0/0 onto the variant.

	Templates and batch-tracked items (findings, metal) are not finished pieces and are skipped.
	One query for all the rows' items.
	"""
	item_codes = list({row.item_code for row in rows if row.get("item_code")})
	if not item_codes:
		return {}

	items = {
		d.name: d
		for d in frappe.get_all(
			"Item",
			filters={"name": ["in", item_codes]},
			fields=["name", "has_variants", "has_batch_no", "is_stock_item", "has_serial_no"],
		)
	}

	messages = {}
	for row in rows:
		item = items.get(row.get("item_code"))
		if not item or item.has_variants or item.has_batch_no:
			continue
		missing = [
			label
			for fieldname, label in (
				("is_stock_item", _("Maintain Stock")),
				("has_serial_no", _("Has Serial No")),
			)
			if not item.get(fieldname)
		]
		if missing:
			messages[row.idx] = _("Row #{0}: Item {1} has {2} turned off.").format(
				row.idx, frappe.bold(item.name), _(" and ").join(missing)
			)
	return messages


def validate_finished_items_stock_and_serial(self):
	"""Refuse Tracking BOM creation while a finished-piece item is not stock and serialised."""
	messages = _unserialised_finished_items(self.items)
	if messages:
		frappe.throw(
			"<br>".join(messages.values())
			+ "<br><br>"
			+ _(
				"A finished piece needs both Maintain Stock and Has Serial No, or the Serial "
				"Number Creator cannot make its serial number. Ask the item master team to enable "
				"them on the Item, then create the Tracking BOMs again."
			),
			title=_("Item Not Set Up for Serial Numbers"),
		)


def validate(self, method):
	# First, so every copy_bom writer below (and the enqueued BOM job) sees it.
	seed_repair_copy_bom(self)
	validate_gold_rate_with_gst(self)
	sync_quotation_tax_rate_with_item(self)
	self.calculate_taxes_and_totals()
	if self.workflow_state == "Creating BOM":
		validate_finished_items_stock_and_serial(self)
		frappe.enqueue(
			create_bom_scientifically,
			self=self,
			queue="long",
			timeout=10000,
			enqueue_after_commit=True,
			job_id=f"quotation_bom::{self.name}",
			deduplicate=True,
		)
	if self.docstatus == 0:
		clear_tracking_boms_of_other_quotations(self)
		calculate_gst_rate(self)
		if not self.get("__islocal"):
			set_bom_item_details(self)
			# update_si is not called: it reloaded every row's BOM to build e-invoice rows that
			# nothing uses while update_einvoice_items stays disabled (as in customization/quotation).
			validate_invoice_item(self)
		set_tracking_bom_rate_in_quotation(self)


def clear_tracking_boms_of_other_quotations(self):
	"""Drop row links to Tracking BOMs that an older, live Quotation already holds.

	A Tracking BOM is one piece's BOM. Duplicating a Quotation copied those links, so two
	Quotations -- and then two Sales Orders -- shared the same Tracking BOMs. Each Sales Order
	re-points them at itself (_link_tracking_boms_to_sales_order), so cancelling the copy's
	Sales Order left the original order's PMOs on a cancelled Sales Order and their submit
	failed with "Cannot link cancelled document". The oldest live holder keeps the Tracking
	BOM; this copy gets its own from Creating BOM, and before_submit stops a submit until then.
	"""
	names = list(
		{
			row.custom_tracking_bom
			for row in self.items
			if row.get("custom_tracking_bom")
		}
	)
	if not names:
		return

	holders = {}
	for other in frappe.get_all(
		"Quotation Item",
		filters={
			"parenttype": "Quotation",
			"parent": ["!=", self.name or ""],
			"custom_tracking_bom": ["in", names],
			"docstatus": ["!=", 2],
		},
		fields=["parent", "custom_tracking_bom", "creation"],
	):
		held = holders.get(other.custom_tracking_bom)
		if not held or get_datetime(other.creation) < get_datetime(held.creation):
			holders[other.custom_tracking_bom] = other

	cleared = []
	for row in self.items:
		holder = holders.get(row.get("custom_tracking_bom"))
		if not holder:
			continue
		# An unsaved row is always the newer one.
		if row.get("creation") and get_datetime(row.creation) <= get_datetime(
			holder.creation
		):
			continue
		cleared.append(
			_("Row #{0}: Tracking BOM {1} belongs to Quotation {2}").format(
				row.idx, row.custom_tracking_bom, holder.parent
			)
		)
		row.custom_tracking_bom = None

	if cleared:
		frappe.msgprint(
			"<br>".join(cleared)
			+ "<br><br>"
			+ _(
				"These rows were unlinked. Create the Tracking BOMs for this Quotation again."
			),
			title=_("Tracking BOM used by another Quotation"),
			indicator="orange",
		)


def create_bom_scientifically(self):
	create_tracking_bom_directly(self)


@frappe.whitelist()
def generate_bom(name):
	self = frappe.get_doc("Quotation", name)
	self.check_permission("read")
	validate_finished_items_stock_and_serial(self)
	self.flags.can_be_saved = True
	frappe.enqueue(
		create_bom_scientifically,
		self=self,
		queue="long",
		timeout=10000,
		job_id=f"quotation_bom::{name}",
		deduplicate=True,
	)


def onload(self, method):
	return


def on_submit(self, method):
	submit_bom(self)


def on_cancel(self, method):
	cancel_bom(self)


def before_submit(self, method):
	validate_invoice_item(self)

	if self.custom_bom_creation_logs:
		frappe.throw(
			_(
				"Cannot submit Quotation with BOM creation errors. Please resolve the errors first."
			)
		)

	for row in self.items:
		if row.item_code:
			if not row.copy_bom:
				frappe.throw(
					_(
						"Row #{0}: Copy BOM is not set for Item {1}. A valid BOM is required."
					).format(row.idx, row.item_code)
				)
			if not row.custom_tracking_bom:
				frappe.throw(
					_("Row #{0}: Tracking BOM is not created for Item {1}.").format(
						row.idx, row.item_code
					)
				)


def submit_bom(self):
	pass


def cancel_bom(self):
	for row in self.items:
		if row.custom_tracking_bom:
			bom = frappe.get_doc("Tracking Bom", row.custom_tracking_bom)
			bom.is_active = 0
			bom.save()
			row.custom_tracking_bom = None


#: The only parents the BOM-detail dialog is ever opened against. Every call site passes
#: one of these two literals -- ``BOM`` from the Sales Order / Sales Invoice / Delivery
#: Note / Purchase Order / Stock Entry dialogs, ``Tracking Bom`` from Quotation. Kept as an
#: allowlist because ``parent_doctype`` arrives from the client and is fed straight to
#: ``frappe.get_doc``.
BOM_DETAIL_PARENTS = ("BOM", "Tracking Bom")

#: Never accepted from the caller's row payload. ``docname``/``name`` identify the row;
#: the rest are framework-owned. ``parenttype``/``parent`` matter most: Frappe's
#: ``has_child_permission`` resolves the permission target from the row's IN-MEMORY
#: ``parenttype``, so letting a caller set it lets them choose which doctype their own
#: permission is checked against.
_PROTECTED_ROW_FIELDS = (
	"docname",
	"name",
	"parent",
	"parenttype",
	"parentfield",
	"docstatus",
	"owner",
	"creation",
	"modified",
	"modified_by",
)


@frappe.whitelist(methods=["POST"])
def update_bom_detail(
	parent_doctype,
	parent_doctype_name,
	metal_detail,
	diamond_detail,
	gemstone_detail,
	finding_detail,
	other_detail,
):
	"""Update the BOM detail child tables of one BOM or Tracking Bom.

	SECURITY. This endpoint took its caller entirely on trust. It is reachable by any
	authenticated session, and the five child DocTypes it writes are SHARED -- attached to
	ERPNext's ``BOM`` by ``custom_fields/bom.json`` and to ``Order`` / ``Repair Order`` by
	gke_customization. A row name therefore addresses far more than the named parent.

	Four things are fixed here:

	* **POST only.** ``@frappe.whitelist()`` alone leaves the endpoint GET-callable, and
	  Frappe skips CSRF validation for methods outside ``UNSAFE_HTTP_METHODS`` -- so a write
	  endpoint was drive-by triggerable from a link or an ``<img src>``.
	* **Authorization.** There was no permission check at all. The parent's own ``save()``
	  eventually checks ``write``, but only after every child row has already been written
	  and saved individually.
	* **``parent_doctype`` is caller-supplied** and went straight into ``frappe.get_doc``.
	  Now restricted to the two doctypes the dialog actually uses.
	* **Row resolution** -- see ``update_table``.

	``ignore_validate_update_after_submit`` is deliberately left in place: editing a
	submitted BOM's costing rows is what this endpoint is for, and narrowing that is a
	behavioural decision for the business, not part of a security fix.
	"""
	if parent_doctype not in BOM_DETAIL_PARENTS:
		frappe.throw(
			_("{0} is not a valid parent for BOM details.").format(
				frappe.bold(parent_doctype)
			),
			title=_("Invalid Parent DocType"),
			exc=frappe.PermissionError,
		)

	parent = frappe.get_doc(parent_doctype, parent_doctype_name)
	frappe.has_permission(parent_doctype, "write", doc=parent, throw=True)

	set_metal_detail(parent, metal_detail)
	set_diamond_detail(parent, diamond_detail)
	set_gemstone_detail(parent, gemstone_detail)
	set_finding_detail(parent, finding_detail)
	set_other_detail(parent, other_detail)

	parent.reload()
	parent.ignore_validate_update_after_submit = True
	parent.save()

	update_totals(parent_doctype, parent_doctype_name)
	return "BOM Updated"


def set_metal_detail(parent, metal_detail):
	metal_data = json.loads(metal_detail)
	tolerance = frappe.db.get_value("Company", parent.company, "custom_metal_tolerance")
	for d in metal_data:
		validate_rate(parent, tolerance, d, "Metal")
		update_table(parent, "BOM Metal Detail", "metal_detail", d)


def set_diamond_detail(parent, diamond_detail):
	diamond_data = json.loads(diamond_detail)
	tolerance = frappe.db.get_value(
		"Company", parent.company, "custom_diamond_tolerance"
	)
	for d in diamond_data:
		validate_rate(parent, tolerance, d, "Diamond")
		update_table(parent, "BOM Diamond Detail", "diamond_detail", d)


def set_gemstone_detail(parent, gemstone_detail):
	gemstone_data = json.loads(gemstone_detail)
	tolerance = frappe.db.get_value(
		"Company", parent.company, "custom_gemstone_tolerance"
	)
	for d in gemstone_data:
		validate_rate(parent, tolerance, d, "Gemstone")
		update_table(parent, "BOM Gemstone Detail", "gemstone_detail", d)


def set_finding_detail(parent, finding_detail):
	finding_data = json.loads(finding_detail)
	tolerance = frappe.db.get_value("Company", parent.company, "custom_metal_tolerance")
	for d in finding_data:
		validate_rate(parent, tolerance, d, "Metal")
		update_table(parent, "BOM Finding Detail", "finding_detail", d)


def set_other_detail(parent, other_material):
	other_material = json.loads(other_material)
	for d in other_material:
		update_table(parent, "BOM Other Detail", "other_detail", d)


def update_table(parent, table, table_field, doc):
	"""Update one row of ``table_field`` on ``parent``.

	Existing rows are resolved from the PARENT's own child table, never globally by name.
	``frappe.get_doc(table, docname)`` looked the row up by primary key alone and never
	checked it belonged to ``parent`` -- and because these child DocTypes are shared with
	ERPNext's ``BOM`` and with gke's ``Order`` / ``Repair Order``, a caller could name a row
	under any of them and have it rewritten through a parent they were allowed to touch.

	Framework-owned keys are stripped from the payload rather than merged. ``parenttype``
	is the one that matters: ``frappe.permissions.has_child_permission`` reads it from the
	row IN MEMORY, so a caller who could set it could choose which doctype their own
	permission was checked against -- steering the check meant to police them.
	"""
	docname = doc.get("docname")

	if not docname:
		child_doc = parent.append(table_field, {})
	else:
		child_doc = next(
			(row for row in parent.get(table_field) or [] if row.name == docname), None
		)
		if not child_doc:
			frappe.throw(
				_("Row {0} does not belong to {1} {2}.").format(
					frappe.bold(docname),
					_(parent.doctype),
					frappe.bold(parent.name),
				),
				title=_("Invalid Row Reference"),
				exc=frappe.PermissionError,
			)

	for field in _PROTECTED_ROW_FIELDS:
		doc.pop(field, None)

	child_doc.update(doc)
	child_doc.flags.ignore_validate_update_after_submit = True
	child_doc.save()


def validate_rate(parent, tolerance, doc, table):
	table_dic = {
		"Metal": ["rate", "actual_rate"],
		"Gemstone": ["total_gemstone_rate", "actual_total_gemstone_rate"],
		"Diamond": ["total_diamond_rate", "actual_total_diamond_rate"],
	}
	if doc.get(table_dic.get(table)[0]) and doc.get(table_dic.get(table)[1]):
		tolerance_range = (doc.get(table_dic.get(table)[1]) * tolerance) / 100

		if (
			doc.get(table_dic.get(table)[1]) - tolerance_range
			<= doc.get(table_dic.get(table)[0])
			<= doc.get(table_dic.get(table)[1]) + tolerance_range
		):
			pass
		else:
			frappe.throw("Enter the rate within the tolerance range.")


def new_finding_item(parent_doc, child_doctype, child_docname, finding_item):
	child_item = frappe.new_doc(child_doctype, parent_doc, child_docname)
	child_item.item = "F"
	child_item.metal_type = finding_item.get("metal_type")
	child_item.finding_category = finding_item.get("finding_category")
	child_item.finding_type = finding_item.get("finding_type")
	child_item.finding_size = finding_item.get("finding_size")
	child_item.metal_purity = finding_item.get("metal_purity")
	child_item.metal_colour = finding_item.get("metal_colour")
	child_item.quantity = finding_item.get("quantity")
	return child_item


@frappe.whitelist()
def get_gold_rate(party_name=None, currency=None):
	if not party_name:
		return
	# cust_terr = frappe.db.get_value("Customer", party_name, "territory")
	# gold_rate_with_gst = frappe.db.get_value(
	# 	"Gold Price List",
	# 	{"territory": cust_terr, "currency": currency},
	# 	"rate",
	# 	order_by="effective_from desc",
	# )
	# if not gold_rate_with_gst:
	# 	frappe.msgprint(f"Gold Price List Not Found For {cust_terr}, {currency}")
	# return gold_rate_with_gst


def validate_invoice_item(self):
	self.set("custom_invoice_item", [])
	if not self.custom_invoice_item:
		customer_payment_term_doc = None
		try:
			customer_payment_term_doc = frappe.get_doc(
				"Customer Payment Terms", {"customer": self.party_name}
			)
		except frappe.DoesNotExistError:
			pass

		e_invoice_items = []
		if customer_payment_term_doc:
			for item_detail in customer_payment_term_doc.customer_payment_details:
				item_type = item_detail.item_type
				if item_type and frappe.db.exists("E Invoice Item", item_type):
					e_invoice_item_doc = frappe.get_doc("E Invoice Item", item_type)
					# Match specific sales_type
					matched_sales_type_row = None
					for row in e_invoice_item_doc.sales_type:
						if row.sales_type == self.custom_sales_type:
							matched_sales_type_row = row
							break

					# Skip item if no matching sales_type and custom_sales_type is set
					if self.custom_sales_type and not matched_sales_type_row:
						continue
					e_invoice_items.append(
						{
							"item_type": item_type,
							"metal_purity": e_invoice_item_doc.metal_purity or "N/A",
							"is_for_metal": e_invoice_item_doc.is_for_metal,
							"metal_type": e_invoice_item_doc.metal_type or "N/A",
							"is_for_diamond": e_invoice_item_doc.is_for_diamond,
							"is_for_finding": e_invoice_item_doc.is_for_finding,
							"diamond_type": e_invoice_item_doc.diamond_type or "N/A",
							"is_for_gemstone": e_invoice_item_doc.is_for_gemstone,
							"is_for_making": e_invoice_item_doc.is_for_making,
							"is_for_finding_making": e_invoice_item_doc.is_for_finding_making,
							"uom": e_invoice_item_doc.uom or "N/A",
							"tax_rate": matched_sales_type_row.tax_rate
							if matched_sales_type_row
							else 0,
						}
					)

		self.set("custom_invoice_item", [])

		aggregated_diamond_items = {}
		aggregated_metal_making_items = {}
		aggregated_metal_amount_items = {}
		aggregated_finding_items = {}
		aggregated_finding_making_items = {}
		aggregated_gemstone_items = {}

		# Per-call caches: the lookups below used to run once per item row.
		bom_cache = {}
		tracking_bom_docs = {}
		order_map = _get_values_map(
			"Order",
			[
				item.order_form_id
				for item in self.items
				if item.get("item_code")
				and not item.get("copy_bom")
				and not item.get("custom_po_details")
				and item.order_form_type == "Order"
			],
			["mod_reason", "new_bom"],
		)

		for item in self.items:
			if not item.get("item_code"):
				continue

			# Second, independent writer of copy_bom from the item master. A row mapped from
			# a Purchase Order is excluded outright: its Copy BOM comes from that Purchase
			# Order, and a blank one is already refused at make_quotation, so anything this
			# resolved for such a row would be the item master BOM creeping back in.
			if not item.get("copy_bom") and not item.get("custom_po_details"):
				bom_result = _find_item_bom(
					item.get("item_code"), item.get("serial_no"), bom_cache
				)

				if item.order_form_type == "Order":
					mod_reason = _lookup(
						order_map, "Order", item.order_form_id, "mod_reason"
					)
					if "F-G" in item.item_code or mod_reason == "Change in Metal Touch":
						new_bom = _lookup(
							order_map, "Order", item.order_form_id, "new_bom"
						)
						if new_bom:
							bom_result = [{"name": new_bom}]

				if bom_result:
					item.db_set("copy_bom", bom_result[0].get("name"))
					item.copy_bom = bom_result[0].get("name")

			if item.custom_tracking_bom:
				bom_doc = _get_doc_cached(
					"Tracking Bom", item.custom_tracking_bom, tracking_bom_docs
				)
				for diamond in bom_doc.diamond_detail:
					for e_item in e_invoice_items:
						if (
							e_item["is_for_diamond"]
							and e_item["diamond_type"] == diamond.diamond_type
						):
							key = e_item["item_type"]
							if key not in aggregated_diamond_items:
								aggregated_diamond_items[key] = {
									"item_code": e_item["item_type"],
									"item_name": e_item["item_type"],
									"uom": e_item["uom"],
									"qty": 0,
									"rate": diamond.total_diamond_rate,
									"amount": 0,
									"tax_rate": e_item["tax_rate"],
									"tax_amount": 0,
									"amount_with_tax": 0,
								}
							multiplied_qty = diamond.quantity * item.qty
							diamond_amount = diamond.total_diamond_rate * multiplied_qty

							# Update quantity and amount
							aggregated_diamond_items[key]["qty"] += multiplied_qty
							aggregated_diamond_items[key]["amount"] += diamond_amount

							# Calculate tax amount
							tax_rate_decimal = (
								aggregated_diamond_items[key]["tax_rate"] / 100
							)
							aggregated_diamond_items[key]["tax_amount"] += (
								diamond_amount * tax_rate_decimal
							)

							# Update amount with tax
							aggregated_diamond_items[key]["amount_with_tax"] = (
								aggregated_diamond_items[key]["amount"]
								+ aggregated_diamond_items[key]["tax_amount"]
							)

				for metal in bom_doc.metal_detail:
					for e_item in e_invoice_items:
						if (
							e_item["is_for_making"]
							and e_item["metal_type"] == metal.metal_type
							and e_item["metal_purity"] == metal.metal_touch
						):
							key = e_item["item_type"]
							if key not in aggregated_metal_making_items:
								aggregated_metal_making_items[key] = {
									"item_code": e_item["item_type"],
									"item_name": e_item["item_type"],
									"uom": e_item["uom"],
									"qty": 0,
									"rate": metal.making_rate,
									"amount": 0,
									"tax_rate": e_item["tax_rate"],
									"tax_amount": 0,
									"amount_with_tax": 0,
								}
							multiplied_qty = metal.quantity * item.qty
							metal_making_amount = metal.making_rate * multiplied_qty

							# Update quantity and amount
							aggregated_metal_making_items[key]["qty"] += multiplied_qty
							aggregated_metal_making_items[key][
								"amount"
							] += metal_making_amount

							# Calculate tax amount
							tax_rate_decimal = (
								aggregated_metal_making_items[key]["tax_rate"] / 100
							)
							aggregated_metal_making_items[key]["tax_amount"] += (
								metal_making_amount * tax_rate_decimal
							)

							# Update amount with tax
							aggregated_metal_making_items[key]["amount_with_tax"] = (
								aggregated_metal_making_items[key]["amount"]
								+ aggregated_metal_making_items[key]["tax_amount"]
							)

				for metal in bom_doc.metal_detail:
					for e_item in e_invoice_items:
						if (
							e_item["is_for_metal"]
							and e_item["metal_type"] == metal.metal_type
							and e_item["metal_purity"] == metal.metal_touch
						):
							key = e_item["item_type"]
							if key not in aggregated_metal_amount_items:
								aggregated_metal_amount_items[key] = {
									"item_code": e_item["item_type"],
									"item_name": e_item["item_type"],
									"uom": e_item["uom"],
									"qty": 0,
									"rate": metal.rate,
									"amount": 0,
									"tax_rate": e_item["tax_rate"],
									"tax_amount": 0,
									"amount_with_tax": 0,
								}

							multiplied_qty = metal.quantity * item.qty
							metal_amount = metal.rate * multiplied_qty

							# Update quantity and amount
							aggregated_metal_amount_items[key]["qty"] += multiplied_qty
							aggregated_metal_amount_items[key]["amount"] += metal_amount

							# Calculate tax amount
							tax_rate_decimal = (
								aggregated_metal_amount_items[key]["tax_rate"] / 100
							)
							aggregated_metal_amount_items[key]["tax_amount"] += (
								metal_amount * tax_rate_decimal
							)

							# Update amount with tax
							aggregated_metal_amount_items[key]["amount_with_tax"] = (
								aggregated_metal_amount_items[key]["amount"]
								+ aggregated_metal_amount_items[key]["tax_amount"]
							)

				for finding in bom_doc.finding_detail:
					for e_item in e_invoice_items:
						if (
							e_item["is_for_finding"]
							and e_item["metal_type"] == finding.metal_type
							and e_item["metal_purity"] == finding.metal_touch
						):
							key = e_item["item_type"]
							if key not in aggregated_finding_items:
								aggregated_finding_items[key] = {
									"item_code": e_item["item_type"],
									"item_name": e_item["item_type"],
									"uom": e_item["uom"],
									"qty": 0,
									"rate": finding.rate,
									"amount": 0,
									"tax_rate": e_item["tax_rate"],
									"tax_amount": 0,
									"amount_with_tax": 0,
								}

							multiplied_qty = finding.quantity * item.qty
							finding_amount = finding.rate * multiplied_qty

							# Update quantity and amount
							aggregated_finding_items[key]["qty"] += multiplied_qty
							aggregated_finding_items[key]["amount"] += finding_amount

							# Calculate tax amount
							tax_rate_decimal = (
								aggregated_finding_items[key]["tax_rate"] / 100
							)
							aggregated_finding_items[key]["tax_amount"] += (
								finding_amount * tax_rate_decimal
							)

							# Update amount with tax
							aggregated_finding_items[key]["amount_with_tax"] = (
								aggregated_finding_items[key]["amount"]
								+ aggregated_finding_items[key]["tax_amount"]
							)

				for finding_making in bom_doc.finding_detail:
					for e_item in e_invoice_items:
						if (
							e_item["is_for_finding_making"]
							and e_item["metal_type"] == finding_making.metal_type
							and e_item["metal_purity"] == finding_making.metal_touch
						):
							key = e_item["item_type"]
							if key not in aggregated_finding_making_items:
								aggregated_finding_making_items[key] = {
									"item_code": e_item["item_type"],
									"item_name": e_item["item_type"],
									"uom": e_item["uom"],
									"qty": 0,
									"rate": finding_making.making_rate,
									"amount": 0,
									"tax_rate": e_item["tax_rate"],
									"tax_amount": 0,
									"amount_with_tax": 0,
								}

							multiplied_qty = finding_making.quantity * item.qty
							finding_making_amount = (
								finding_making.making_rate * multiplied_qty
							)

							# Update quantity and amount
							aggregated_finding_making_items[key][
								"qty"
							] += multiplied_qty
							aggregated_finding_making_items[key][
								"amount"
							] += finding_making_amount

							# Calculate tax amount
							tax_rate_decimal = (
								aggregated_finding_making_items[key]["tax_rate"] / 100
							)
							aggregated_finding_making_items[key]["tax_amount"] += (
								finding_making_amount * tax_rate_decimal
							)

							# Update amount with tax
							aggregated_finding_making_items[key]["amount_with_tax"] = (
								aggregated_finding_making_items[key]["amount"]
								+ aggregated_finding_making_items[key]["tax_amount"]
							)
				for gemstone in bom_doc.gemstone_detail:
					for e_item in e_invoice_items:
						# frappe.throw(f"{gemstone.uom}")
						if e_item["is_for_gemstone"]:
							key = e_item["item_type"]
							if key not in aggregated_gemstone_items:
								aggregated_gemstone_items[key] = {
									"item_code": e_item["item_type"],
									"item_name": e_item["item_type"],
									"uom": e_item["uom"],
									"qty": 0,
									"rate": gemstone.total_gemstone_rate,
									"amount": 0,
									"tax_rate": e_item["tax_rate"],
									"tax_amount": 0,
									"amount_with_tax": 0,
								}

							multiplied_qty = gemstone.quantity * item.qty
							gemstone_amount = (
								gemstone.total_gemstone_rate * multiplied_qty
							)

							# Update quantity and amount
							aggregated_gemstone_items[key]["qty"] += multiplied_qty
							aggregated_gemstone_items[key]["amount"] += gemstone_amount
							# Calculate tax amount
							tax_rate_decimal = (
								aggregated_gemstone_items[key]["tax_rate"] / 100
							)
							aggregated_gemstone_items[key]["tax_amount"] += (
								gemstone_amount * tax_rate_decimal
							)

							# Update amount with tax
							aggregated_gemstone_items[key]["amount_with_tax"] = (
								aggregated_gemstone_items[key]["amount"]
								+ aggregated_gemstone_items[key]["tax_amount"]
							)
		# Calculate final rates and append to custom_invoice_item
		for aggregated_dict in [
			aggregated_diamond_items,
			aggregated_metal_making_items,
			aggregated_metal_amount_items,
			aggregated_finding_items,
			aggregated_finding_making_items,
			aggregated_gemstone_items,
		]:
			for item in aggregated_dict.values():
				if item["qty"] > 0:
					item["rate"] = item["amount"] / item["qty"]
				self.append("custom_invoice_item", item)


def validate_gold_rate_with_gst(self):
	order_map = _get_values_map("Order", [i.order_form_id for i in self.items], ["qty"])
	for i in self.items:
		if i.order_form_id:
			order_qty = _lookup(order_map, "Order", i.order_form_id, "qty")
			if order_qty is not None and i.qty > order_qty:
				frappe.throw(
					_(
						"Row {0} : Quotation Item Qty ({1}) cannot be greater than Order Form Qty ({2})"
					).format(i.idx, i.qty, order_qty)
				)
		if i.metal_type == "Gold":
			if not self.gold_rate_with_gst:
				frappe.throw(_("Gold Rate with GST is mandatory."))


def create_tracking_bom_directly(self):
	"""Create Tracking BOM directly from Template BOM.

	The whole run shares one master-data cache (see ``tracking_bom_run_cache``): every Tracking
	BOM it builds prices off the same price lists, making charges and customer settings.
	"""
	with tracking_bom_run_cache():
		_create_tracking_bom_directly(self)


def _create_tracking_bom_directly(self):
	item_codes = tuple([row.item_code for row in self.items if row.item_code])

	metal_criteria = (
		frappe.get_list(
			"Metal Criteria",
			{"parent": self.party_name},
			["metal_type", "metal_touch", "metal_purity"],
			ignore_permissions=1,
		)
		or {}
	)
	metal_criteria = {
		(row.metal_type, row.metal_touch): row.metal_purity for row in metal_criteria
	}
	error_logs = []
	self.custom_bom_creation_logs = None
	attribute_data = frappe._dict()
	item_tracking_data = frappe._dict()
	bom_data = frappe._dict()

	tracking_boms_to_insert = []

	# Per-call caches: the lookups below used to run once per item row. Nothing they read is
	# written until the loop is over (Tracking BOMs are inserted after it).
	tracking_bom_map = _get_values_map(
		"Tracking Bom",
		[row.custom_tracking_bom for row in self.items],
		["docstatus"],
	)
	order_map = _get_values_map(
		"Order",
		[row.order_form_id for row in self.items],
		["mod_reason", "new_bom"],
	)
	bom_cache = {}
	source_bom_docs = {}
	pricing_cache = {}

	# Checked again here: this runs in a background job, after the item may have changed. A throw
	# would be lost in the job, so the rows go to the BOM creation log, which blocks submit.
	unserialised = _unserialised_finished_items(self.items)
	error_logs.extend(unserialised.values())

	for row in self.items:
		if row.idx in unserialised:
			continue
		if item_tracking_data.get(row.item_code):
			row.custom_tracking_bom = item_tracking_data.get(row.item_code)

		if bom_data.get(row.item_code):
			row.copy_bom = bom_data.get(row.item_code)

		if row.custom_tracking_bom:
			# Same as frappe.db.exists: only a Tracking BOM that no longer exists is rebuilt.
			if (
				_lookup(
					tracking_bom_map,
					"Tracking Bom",
					row.custom_tracking_bom,
					"docstatus",
				)
				is None
			):
				row.custom_tracking_bom = None
			else:
				continue

		# The Purchase Order's Copy BOM is the BOM the customer ordered against, and it is the
		# origin of copy_bom for the entire manufacturing chain. Rows mapped from a Purchase
		# Order (and Order-form rows, seeded from Order.new_bom) already carry it, so the
		# item-level BOM lookup below must not run for them -- that lookup resolves the item's
		# master BOM, which is exactly what this replaces.
		if row.copy_bom:
			bom_result = [{"name": row.copy_bom}]
		elif row.custom_po_details:
			# A Purchase Order row whose Copy BOM was cleared by hand -- the field is editable on
			# Quotation Item. Fail it rather than falling through: resolving the item's master BOM
			# here is the exact substitution this change exists to prevent.
			bom_result = []
		else:
			bom_result = _find_item_bom(
				row.get("item_code"), row.get("serial_no"), bom_cache
			)

			if row.order_form_type == "Order":
				mod_reason = _lookup(
					order_map, "Order", row.order_form_id, "mod_reason"
				)
				if "F-G" in row.item_code or mod_reason == "Change in Metal Touch":
					bom_result = [
						{
							"name": _lookup(
								order_map, "Order", row.order_form_id, "new_bom"
							)
						}
					]

		if bom_result:
			try:
				tb_doc = _create_single_tracking_bom(
					self,
					row,
					bom_result[0].get("name"),
					attribute_data,
					metal_criteria,
					item_tracking_data,
					bom_data,
					order_map=order_map,
					source_bom_docs=source_bom_docs,
					pricing_cache=pricing_cache,
				)
				if tb_doc:
					tracking_boms_to_insert.append(tb_doc)
			except Exception as e:
				frappe.log_error(title="Quotation Tracking BOM Error", message=f"{e}")
				error_logs.append(f"Row {row.idx} : {e}")
		elif row.custom_po_details:
			error_logs.append(
				f"Row {row.idx}: Copy BOM is not set on the Purchase Order for item {row.item_code}"
			)
		else:
			error_logs.append(f"Row {row.idx}: No BOM found for item {row.item_code}")

	if tracking_boms_to_insert:
		for tb_doc in tracking_boms_to_insert:
			try:
				tb_doc.insert(ignore_permissions=True)
			except Exception as e:
				frappe.log_error("Tracking BOM Bulk Insert Error", str(e))
				error_logs.append(f"Failed to insert Tracking BOM {tb_doc.name}: {e}")

	if error_logs:
		import html2text

		error_str = "<br>".join(error_logs)
		error_str = html2text.html2text(error_str)
		frappe.db.set_value(
			self.doctype, self.name, "custom_bom_creation_logs", error_str
		)
	else:
		if self.flags.can_be_saved:
			self.save()
		else:
			self.calculate_taxes_and_totals()
			for row in self.items:
				row.db_update()
			self.db_update()
		frappe.db.set_value(
			self.doctype,
			self.name,
			{"workflow_state": "BOM Created", "custom_bom_creation_logs": None},
		)

	if item_codes:
		frappe.db.sql(
			"""
            UPDATE `tabItem` i
            INNER JOIN `tabQuotation Item` qi
                ON qi.item_code = i.name
            LEFT JOIN `tabOrder` o
                ON o.name = i.custom_cad_order_id
            LEFT JOIN `tabOrder Form` ofm
                ON ofm.name = i.custom_cad_order_form_id
            SET
                i.custom_cad_order_id = qi.order_form_id,
                i.custom_cad_order_form_id = NULL
            WHERE
                i.name IN %(items)s
                AND qi.parent = %(quotation)s
                AND o.docstatus = 2
                AND ofm.docstatus = 2
        """,
			{"items": item_codes, "quotation": self.name},
		)

	frappe.msgprint("Tracking BOM(s) created")


def _create_single_tracking_bom(
	self,
	row,
	source_bom_name,
	attribute_data,
	metal_criteria,
	item_tracking_data,
	bom_data,
	order_map=None,
	source_bom_docs=None,
	pricing_cache=None,
):
	"""Create a single Tracking BOM from a source BOM template/FG, with price optimization.

	``order_map``, ``source_bom_docs`` and ``pricing_cache`` are per-call caches passed in by
	``create_tracking_bom_directly`` so repeated rows skip repeated lookups; without them every
	value is fetched as before.
	"""
	copy_bom = source_bom_name
	# Guarded on custom_po_details: a row mapped from a Purchase Order takes its Copy BOM from
	# that Purchase Order and nothing else may replace it.
	if row.order_form_id and not row.custom_po_details:
		order_form_bom = _lookup(order_map or {}, "Order", row.order_form_id, "new_bom")
		if order_form_bom:
			copy_bom = order_form_bom

	row.copy_bom = copy_bom
	# The source BOM is only read from here on (copied into the new Tracking BOM), so one
	# loaded copy can serve every row that shares it.
	source_bom = _get_doc_cached(
		"BOM", copy_bom, source_bom_docs if source_bom_docs is not None else {}
	)

	# Create Tracking BOM
	tracking_bom = frappe.new_doc("Tracking Bom")
	tracking_bom.item = source_bom.item
	tracking_bom.company = self.company
	tracking_bom.item_uom = source_bom.uom
	tracking_bom.quantity = source_bom.quantity
	tracking_bom.bom_type = "Quotation"
	tracking_bom.reference_doctype = "Quotation"
	tracking_bom.reference_docname = self.name
	tracking_bom.customer = self.party_name
	tracking_bom.selling_price_list = self.selling_price_list
	tracking_bom.gold_rate_with_gst = self.gold_rate_with_gst
	tracking_bom.hallmarking_amount = row.custom_hallmarking_amount
	tracking_bom.setting_type = source_bom.setting_type
	tracking_bom.item_subcategory = source_bom.item_subcategory
	tracking_bom.item_category = source_bom.item_category

	# Copy child tables from source BOM
	_copy_bom_child_tables(source_bom, tracking_bom)

	# Apply customer-specific pricing
	_apply_customer_pricing(
		self,
		row,
		tracking_bom,
		source_bom,
		attribute_data,
		metal_criteria,
		pricing_cache=pricing_cache,
	)

	# Copy operations and raw materials
	for bom_op in source_bom.operations:
		tracking_bom.append(
			"operations",
			{
				"operation": bom_op.operation,
				"workstation": bom_op.workstation,
				"time_in_mins": bom_op.time_in_mins,
				"hour_rate": bom_op.hour_rate,
				"operating_cost": bom_op.operating_cost,
			},
		)

	# Validate calculates all rates (read into the quotation row below) and waits for the bulk
	# insert. run_method runs the validate hooks here, once, so the insert can skip validate
	# instead of calculating every rate a second time.
	tracking_bom.set_new_name()
	tracking_bom.run_method("before_validate")
	tracking_bom.run_method("validate")
	tracking_bom.flags.ignore_validate = True

	# Update quotation item maps
	item_tracking_data[row.item_code] = tracking_bom.name
	bom_data[row.item_code] = copy_bom
	row.custom_tracking_bom = tracking_bom.name
	row.copy_bom = copy_bom

	row.gold_bom_rate = tracking_bom.gold_bom_amount
	row.diamond_bom_rate = tracking_bom.diamond_bom_amount
	row.gemstone_bom_rate = tracking_bom.gemstone_bom_amount
	row.other_bom_rate = tracking_bom.other_bom_amount
	row.making_charge = tracking_bom.making_charge
	row.bom_rate = tracking_bom.total_bom_amount
	# Outwork rows pulled from a Purchase Order keep that order's rate (see keep_po_rate).
	if not keep_po_rate(self, row):
		row.rate = tracking_bom.total_bom_amount

	return tracking_bom


def _copy_bom_child_tables(source_bom, tracking_bom):
	"""Copy metal, diamond, gemstone, finding, other detail from source BOM to Tracking BOM."""

	for raw in source_bom.items:
		d = tracking_bom.append("items", {})
		for field in raw.as_dict():
			if field not in (
				"name",
				"parent",
				"parenttype",
				"parentfield",
				"idx",
				"doctype",
				"docstatus",
				"owner",
				"creation",
				"modified",
				"modified_by",
			):
				d.set(field, raw.get(field))

	for metal in source_bom.metal_detail:
		d = tracking_bom.append("metal_detail", {})
		for field in metal.as_dict():
			if field not in (
				"name",
				"parent",
				"parenttype",
				"parentfield",
				"idx",
				"doctype",
				"docstatus",
				"owner",
				"creation",
				"modified",
				"modified_by",
			):
				d.set(field, metal.get(field))

	for diamond in source_bom.diamond_detail:
		d = tracking_bom.append("diamond_detail", {})
		for field in diamond.as_dict():
			if field not in (
				"name",
				"parent",
				"parenttype",
				"parentfield",
				"idx",
				"doctype",
				"docstatus",
				"owner",
				"creation",
				"modified",
				"modified_by",
			):
				d.set(field, diamond.get(field))

	for gem in source_bom.gemstone_detail:
		d = tracking_bom.append("gemstone_detail", {})
		for field in gem.as_dict():
			if field not in (
				"name",
				"parent",
				"parenttype",
				"parentfield",
				"idx",
				"doctype",
				"docstatus",
				"owner",
				"creation",
				"modified",
				"modified_by",
			):
				d.set(field, gem.get(field))

	for finding in source_bom.finding_detail:
		d = tracking_bom.append("finding_detail", {})
		for field in finding.as_dict():
			if field not in (
				"name",
				"parent",
				"parenttype",
				"parentfield",
				"idx",
				"doctype",
				"docstatus",
				"owner",
				"creation",
				"modified",
				"modified_by",
			):
				d.set(field, finding.get(field))

	for other in source_bom.other_detail:
		d = tracking_bom.append("other_detail", {})
		for field in other.as_dict():
			if field not in (
				"name",
				"parent",
				"parenttype",
				"parentfield",
				"idx",
				"doctype",
				"docstatus",
				"owner",
				"creation",
				"modified",
				"modified_by",
			):
				d.set(field, other.get(field))


def _apply_customer_pricing(
	self,
	row,
	tracking_bom,
	source_bom,
	attribute_data,
	metal_criteria,
	pricing_cache=None,
):
	"""Apply customer-specific pricing to Tracking BOM child tables.
	Handles KG GK company-specific logic and standard company logic.

	The price-list context depends only on the Quotation and its customer, not on the row, so
	with a ``pricing_cache`` it is fetched once per customer for a whole Tracking BOM run.
	"""
	if pricing_cache is not None and tracking_bom.customer in pricing_cache:
		pricing_context = pricing_cache[tracking_bom.customer]
	else:
		pricing_context = _get_customer_pricing_context(self, tracking_bom.customer)
		if pricing_cache is not None:
			pricing_cache[tracking_bom.customer] = pricing_context

	(
		ref_customer,
		diamond_price_list_ref_customer,
		gemstone_price_list_ref_customer,
		diamond_price_list_customer,
		gemstone_price_list_customer,
		diamond_price_list_ref,
		gemstone_price_list,
		diamond_pricing_customer,
		diamond_pricing_type,
		diamond_pricing_list,
	) = pricing_context

	if not attribute_data:
		# run_cached: when no value is flagged the dict stays empty, which re-ran this query
		# for every row.
		attribute_data.update(
			{
				v: True
				for v in run_cached(
					("consider_as_gold_attribute_values",),
					lambda: frappe.db.get_all(
						"Attribute Value",
						{"custom_consider_as_gold_item": 1},
						pluck="name",
					),
				)
			}
		)

	if self.company == "KG GK Jewellers Private Limited":
		_apply_kg_gk_pricing(
			self,
			row,
			tracking_bom,
			ref_customer,
			diamond_price_list_ref_customer,
			gemstone_price_list_ref_customer,
			diamond_price_list_customer,
			gemstone_price_list_customer,
			diamond_price_list_ref,
			gemstone_price_list,
		)
	else:
		_apply_standard_pricing(
			self,
			row,
			tracking_bom,
			attribute_data,
			metal_criteria,
			diamond_pricing_type,
			gemstone_price_list_customer,
			diamond_pricing_list,
			gemstone_price_list,
			diamond_pricing_customer,
		)

	# Apply finding metal purity
	for idx, metal in enumerate(tracking_bom.metal_detail, start=1):
		if not metal.metal_purity:
			touch = (metal.metal_touch or "").strip()
			purity = metal_criteria.get(touch)
			if not purity and row.get("metal_purity"):
				purity = row.metal_purity
			if purity:
				metal.metal_purity = purity
			elif not is_demo_customer(tracking_bom.customer):
				frappe.throw(
					f"Tracking BOM Metal Detail Row #{idx}: Value missing for: Metal Purity for Metal Touch '{touch}'"
				)

	for idx, find in enumerate(tracking_bom.finding_detail, start=1):
		if not find.metal_purity:
			touch = (find.metal_touch or "").strip()
			purity = metal_criteria.get(touch)
			if not purity and row.get("metal_purity"):
				purity = row.metal_purity
			if purity:
				find.metal_purity = purity
			elif not is_demo_customer(tracking_bom.customer):
				frappe.throw(
					f"Tracking BOM Finding Detail Row #{idx}: Value missing for: Metal Purity for Metal Touch '{touch}'"
				)


def _get_customer_pricing_context(self, customer):
	"""Price lists and price-list types for the Quotation's customer and ref customer.

	``customer`` is the Tracking BOM's customer (the Quotation's party).
	"""
	ref_customer = frappe.db.get_value("Quotation", self.name, "ref_customer")
	diamond_price_list_ref_customer = frappe.db.get_value(
		"Customer", ref_customer, "diamond_price_list"
	)
	gemstone_price_list_ref_customer = frappe.db.get_value(
		"Customer", ref_customer, "custom_gemstone_price_list_type"
	)
	diamond_price_list_customer = frappe.db.get_value(
		"Customer", customer, "diamond_price_list"
	)
	gemstone_price_list_customer = frappe.db.get_value(
		"Customer", customer, "custom_gemstone_price_list_type"
	)

	diamond_price_list = frappe.get_all(
		"Diamond Price List",
		filters={
			"customer": customer,
			"price_list_type": diamond_price_list_customer,
		},
		fields=["name", "price_list_type"],
	)
	# The KG GK branch gates and prices diamonds on the ref customer's list, so
	# it needs the list fetched for that same customer -- fetching by the party
	# customer and then testing against the ref customer's price_list_type makes
	# the gate permanently False whenever the two customers differ.
	diamond_price_list_ref = frappe.get_all(
		"Diamond Price List",
		filters={
			"customer": ref_customer,
			"price_list_type": diamond_price_list_ref_customer,
		},
		fields=["name", "price_list_type"],
	)
	gemstone_price_list = frappe.get_all(
		"Gemstone Price List",
		filters={
			"customer": customer,
			"price_list_type": gemstone_price_list_customer,
		},
		fields=["name", "price_list_type"],
	)

	# Resolve which customer the standard branch should price diamonds against.
	# The party may not be a pricing entity at all -- the internal factory
	# customer holds none of the Diamond Price List rows, because its correct
	# diamond price depends on the end customer, which varies per quotation.
	# Only in that case fall back to the ref customer; a party that has its own
	# rows keeps using them, so already-priced documents are untouched.
	diamond_pricing_customer = customer
	diamond_pricing_type = diamond_price_list_customer
	diamond_pricing_list = diamond_price_list
	if ref_customer and not frappe.db.count(
		"Diamond Price List", {"customer": customer}
	):
		diamond_pricing_customer = ref_customer
		diamond_pricing_type = diamond_price_list_ref_customer
		diamond_pricing_list = diamond_price_list_ref

	return (
		ref_customer,
		diamond_price_list_ref_customer,
		gemstone_price_list_ref_customer,
		diamond_price_list_customer,
		gemstone_price_list_customer,
		diamond_price_list_ref,
		gemstone_price_list,
		diamond_pricing_customer,
		diamond_pricing_type,
		diamond_pricing_list,
	)


create_new_bom = create_tracking_bom_directly


def xl_preview(docname):
	doc = frappe.get_doc("Quotation", docname)
	precision = frappe.get_value(
		"Customer", doc.party_name, "custom_precision_variable"
	)
	rows_diamond = []

	columns = [
		"Index",
		"Item Code",
		"Serial No",
		"Item Name",
		"Diamond Quality",
		"PCS",
		"Diamond Weight",
		"Average",
		"Total Cts",
		"Grams",
		"Total Diamond Rate",
		"Diamond Amount",
		"Gross Weight",
		"Gemstone Weight",
		"Other Weight",
		"Gold Rate",
		"Net Weight",
		"Gold Amount",
		"Customer Purity",
		"Chain Weight",
		"Chain Amount",
		"Chain Purity",
		"Per Gram MC",
		"Chain MC",
		"Chain Wastage %",
		"Chain Wastage Amount",
		"Jewellery Per Gram MC",
		"Jewellery MC",
		"Gold Wastage %",
		"Jewellery Wastage",
		"Gemstone Pcs",
		"Gemstone Cts",
		"Gemstone Amount",
		"Cert Charge",
		"Hallmark Charge",
		"Total Amt",
	]

	tracking_bom_docs = {}
	for item in doc.items:
		if item.copy_bom:
			# bom_doc = frappe.get_doc("BOM", item.quotation_bom)
			bom_doc = _get_doc_cached(
				"Tracking Bom", item.custom_tracking_bom, tracking_bom_docs
			)

			# total_qty = sum([float(d.quantity or 0) for d in bom_doc.diamond_detail])
			total_qty = sum(
				[round(float(d.quantity or 0), 2) for d in bom_doc.diamond_detail]
			)
			total_qty = round(total_qty, 2)

			grams = total_qty * 0.2
			gross_weight = float(bom_doc.gross_weight or 0)
			gross_weight = round(gross_weight, 2)
			# gross_weight = round(gross_weight, 3)

			gemstone_weight = float(bom_doc.gemstone_weight or 0)
			# other_weight = float(bom_doc.other_weight or 0)

			metal_weight = float(bom_doc.metal_weight or 0)

			gemstone_pcs_rows = (
				[float(g.pcs or 0) for g in bom_doc.gemstone_detail]
				if bom_doc.gemstone_detail
				else []
			)
			gemstone_cts_rows = (
				[float(g.quantity or 0) for g in bom_doc.gemstone_detail]
				if bom_doc.gemstone_detail
				else []
			)
			gemstone_amount_rows = (
				[
					float(g.gemstone_rate_for_specified_quantity or 0)
					for g in bom_doc.gemstone_detail
				]
				if bom_doc.gemstone_detail
				else []
			)

			chain_weight, chain_amount, chain_mc, chain_wastage, chain_purity = (
				0,
				0,
				0,
				0,
				0,
			)
			per_gram_mc, chain_wastage_amount = 0, 0

			if bom_doc.finding_detail:
				for f in bom_doc.finding_detail:
					if f.finding_category and f.finding_category.lower() == "chains":
						chain_weight = float(f.quantity or 0)
						chain_purity = float(f.customer_metal_purity or 0)
						per_gram_mc = float(f.making_rate or 0)
						chain_mc = float(f.making_amount or 0)
						chain_wastage = float(f.wastage_rate or 0)

						if chain_weight > 0:
							quotation_gold_rate = float(doc.gold_rate or 0)
							chain_amount = (
								quotation_gold_rate * chain_purity / 100
							) * chain_weight
						chain_wastage_amount = (
							(chain_amount * chain_wastage) / 100 if chain_wastage else 0
						)
					else:
						metal_weight += float(f.quantity or 0)

			if bom_doc.metal_detail:
				customer_metal_purity = float(
					bom_doc.metal_detail[0].customer_metal_purity or 0
				)
				gold_wastage = float(bom_doc.metal_detail[0].wastage_rate or 0)
				jewellery_per_gram_mc = float(bom_doc.metal_detail[0].making_rate or 0)
			else:
				customer_metal_purity, gold_wastage, jewellery_per_gram_mc = 0.0, 0, 0

			quotation_gold_rate = float(doc.gold_rate or 0)
			calculated_gold_rate = (quotation_gold_rate * customer_metal_purity) / 100
			calculated_gold_rate = float(f"{calculated_gold_rate:.2f}")

			cert_charge = float(bom_doc.certification_amount or 0)
			hallmark_charge = float(bom_doc.hallmarking_amount or 0)

			for i, diamond in enumerate(bom_doc.diamond_detail):
				pcs = float(diamond.pcs or 0)
				qty = float(diamond.quantity or 0)
				qty = float(f"{qty:.2f}")
				avg = (qty / pcs) if pcs else 0
				rate = float(diamond.total_diamond_rate or 0)
				diamond_amount = rate * qty

				# gold_amount_val = calculated_gold_rate * metal_weight if i == 0 else 0
				net_weight = round(metal_weight, 2)
				gold_amount_val = (
					round(calculated_gold_rate * net_weight, 2) if i == 0 else 0
				)
				jewellery_wastage_val = (
					gold_amount_val * (gold_wastage / 100) if i == 0 else 0
				)
				jewellery_mc_val = metal_weight * jewellery_per_gram_mc if i == 0 else 0

				gemstone_pcs_val = (
					gemstone_pcs_rows[i] if i < len(gemstone_pcs_rows) else 0
				)
				gemstone_cts_val = (
					gemstone_cts_rows[i] if i < len(gemstone_cts_rows) else 0
				)
				gemstone_amount_val = (
					gemstone_amount_rows[i] if i < len(gemstone_amount_rows) else 0
				)

				if (
					i < len(bom_doc.finding_detail)
					and bom_doc.finding_detail[i].finding_category
					and bom_doc.finding_detail[i].finding_category.lower() == "chains"
				):
					row_chain_amount = chain_amount
					row_chain_mc = chain_mc
					row_chain_wastage_amount = chain_wastage_amount
				else:
					row_chain_amount = 0
					row_chain_mc = 0
					row_chain_wastage_amount = 0

				total_amt = (
					float(hallmark_charge or 0)
					+ float(cert_charge or 0)
					+ float(gemstone_amount_val or 0)
					+ float(jewellery_wastage_val or 0)
					+ float(jewellery_mc_val or 0)
					+ float(row_chain_wastage_amount)
					+ float(row_chain_mc)
					+ float(row_chain_amount)
					+ float(gold_amount_val or 0)
					+ float(diamond_amount or 0)
				)
				rows_diamond.append(
					[
						item.idx if i == 0 else "",
						item.item_code if i == 0 else "",
						item.serial_no if i == 0 else "",
						item.item_name if i == 0 else "",
						item.diamond_quality,
						pcs,
						f"{qty:.2f}",
						f"{avg:.3f}",
						round(total_qty, 2) if (i == 0 and total_qty != 0) else "",
						# round(grams, 3) if (i == 0 and grams != 0) else "",
						f"{grams:.{precision}f}" if (i == 0 and grams != 0) else "",
						round(rate, 2),
						round(diamond_amount, 2),
						round(gross_weight, 3)
						if (i == 0 and gross_weight != 0)
						else "",
						# f"{gross_weight:.3f}" if (i == 0 and gross_weight != 0) else "",
						round(gemstone_weight, 2)
						if (i == 0 and gemstone_weight != 0)
						else "",
						# round(other_weight, 2) if (i == 0 and other_weight != 0) else "",
						"",
						f"{calculated_gold_rate:.{precision}f}" if i == 0 else "",
						# round(metal_weight, 2) if i == 0 else "",
						f"{metal_weight:.{precision}f}" if i == 0 else "",
						f"{gold_amount_val:.{precision}f}" if i == 0 else "",
						customer_metal_purity if i == 0 else "",
						round(chain_weight, 2) if i == 0 else "",
						round(chain_amount, 2) if i == 0 else "",
						chain_purity if i == 0 else "",
						round(per_gram_mc, 2) if i == 0 else "",
						round(chain_mc, 2) if i == 0 else "",
						round(chain_wastage, 2) if i == 0 else "",
						round(chain_wastage_amount, 2) if i == 0 else "",
						round(jewellery_per_gram_mc, 2) if i == 0 else "",
						round(jewellery_mc_val, 2) if i == 0 else "",
						round(gold_wastage, 2) if i == 0 else "",
						round(jewellery_wastage_val, 2) if i == 0 else "",
						gemstone_pcs_val if gemstone_pcs_val != 0 else "",
						round(gemstone_cts_val, 2) if gemstone_cts_val != 0 else "",
						round(gemstone_amount_val, 2)
						if gemstone_amount_val != 0
						else "",
						round(cert_charge, 2) if i == 0 else "",
						round(hallmark_charge, 2) if i == 0 else "",
						round(total_amt, 2),
					]
				)

	sum_row = [""] * len(columns)
	sum_row[5] = round(sum(float(r[5] or 0) for r in rows_diamond), 2)
	sum_row[6] = round(sum(float(r[6] or 0) for r in rows_diamond), 2)
	sum_row[8] = round(sum(float(r[8] or 0) for r in rows_diamond), 2)
	sum_row[10] = round(sum(float(r[10] or 0) for r in rows_diamond), 2)
	sum_row[11] = round(sum(float(r[11] or 0) for r in rows_diamond), 2)
	sum_row[12] = round(sum(float(r[12] or 0) for r in rows_diamond), 2)
	sum_row[13] = round(sum(float(r[13] or 0) for r in rows_diamond), 2)
	sum_row[14] = round(sum(float(r[14] or 0) for r in rows_diamond), 2)
	sum_row[16] = round(sum(float(r[16] or 0) for r in rows_diamond), 2)
	sum_row[17] = round(sum(float(r[17] or 0) for r in rows_diamond), 2)
	sum_row[19] = round(sum(float(r[19] or 0) for r in rows_diamond), 2)
	sum_row[20] = round(sum(float(r[20] or 0) for r in rows_diamond), 2)
	sum_row[23] = round(sum(float(r[23] or 0) for r in rows_diamond), 2)
	sum_row[25] = round(sum(float(r[25] or 0) for r in rows_diamond), 2)
	sum_row[27] = round(sum(float(r[27] or 0) for r in rows_diamond), 2)
	sum_row[29] = round(sum(float(r[29] or 0) for r in rows_diamond), 2)
	sum_row[30] = round(sum(float(r[30] or 0) for r in rows_diamond), 2)
	sum_row[31] = round(sum(float(r[31] or 0) for r in rows_diamond), 2)
	sum_row[32] = round(sum(float(r[32] or 0) for r in rows_diamond), 2)
	sum_row[33] = round(sum(float(r[33] or 0) for r in rows_diamond), 2)
	sum_row[34] = round(sum(float(r[34] or 0) for r in rows_diamond), 2)
	sum_row[35] = round(sum(float(r[35] or 0) for r in rows_diamond), 2)

	rows_diamond.append(sum_row)

	wb = Workbook()
	ws = wb.active
	ws.title = "Diamond Detail"

	company_name = "M/S. GURUKRUPA EXPORT PVT LIMITED"
	ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(columns))
	cell = ws.cell(row=1, column=1, value=company_name)
	cell.font = Font(bold=True, size=15)
	cell.alignment = Alignment(horizontal="center", vertical="center")

	for col_num, column_title in enumerate(columns, 1):
		c = ws.cell(row=2, column=col_num, value=column_title)
		c.font = Font(bold=True)
		c.alignment = Alignment(horizontal="center", vertical="center")

	for row_num, row_data in enumerate(rows_diamond, 3):
		for col_num, cell_value in enumerate(row_data, 1):
			ws.cell(row=row_num, column=col_num, value=cell_value)

	for i, column in enumerate(columns, 1):
		ws.column_dimensions[get_column_letter(i)].width = 15

	output = BytesIO()
	wb.save(output)
	output.seek(0)
	frappe.local.response.filecontent = output.read()
	frappe.local.response.filename = f"Diamond_Detail_{docname}.xlsx"
	frappe.local.response.type = "download"
