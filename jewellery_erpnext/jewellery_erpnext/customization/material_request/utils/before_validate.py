import json

import frappe
from frappe import _
from frappe.utils import cint, flt

from jewellery_erpnext.jewellery_erpnext.customization.utils.bom_weights import (
	get_weights_for_serials,
	row_serials,
)
from jewellery_erpnext.jewellery_erpnext.customization.utils.metal_utils import (
	get_purity_percentage,
	prefetch_purity_percentages,
	skip_pure_gold_calculation,
)


def _is_pure_qty_row(self, row, skip_pure_gold=False):
	"""Rows whose pure quantity is derived from metal purity.

	Written once and used by both the prefetch and the loop below so the two can never come
	to select different rows. ``skip_pure_gold``: Company."Calculate Pure Gold Qty" is
	unticked, so no row is (``skip_pure_gold_calculation``).
	"""
	return (
		not skip_pure_gold
		and row.custom_variant_of in ["M", "F"]
		and self.custom_transfer_type != "Transfer To Branch"
	)


def update_pure_qty(self):
	self.custom_total_quantity = 0
	self.custom_total_pcs = 0
	pure_item_purity = None
	# Company."Calculate Pure Gold Qty" unticked: no Pure Gold Item lookup, Pure Qty blank.
	skip_pure_gold = skip_pure_gold_calculation(getattr(self, "company", None))

	# One query for every purity this document needs, rather than one per distinct item.
	# ``get_purity_percentage`` is request-cached, so priming it here also serves the Stock
	# Entry that ``create_stock_entry`` saves later in this same request -- its
	# ``before_validate`` looks up the very same item codes once per row.
	prefetch_purity_percentages(
		row.custom_alternative_item or row.item_code
		for row in self.items
		if _is_pure_qty_row(self, row, skip_pure_gold)
	)

	for row in self.items:
		# Accumulated at the top of the loop, deliberately unlike custom_total_quantity
		# below: the ``continue`` in the branch that follows skips the rest of this
		# iteration, so a metal/findings row whose item carries no purity percentage
		# drops out of custom_total_quantity. Total Pcs is a plain count of what the
		# grid holds and must not inherit that. ``cint`` because ``pcs`` is a Data
		# field and arrives as a string -- the same cast material_weights applies to
		# Stock Entry Detail.pcs.
		self.custom_total_pcs += cint(row.pcs)

		if skip_pure_gold and row.custom_variant_of in ["M", "F"]:
			# Nothing is computed for this company; never keep a client-supplied value.
			row.custom_pure_qty = 0

		if _is_pure_qty_row(self, row, skip_pure_gold):
			if not pure_item_purity:
				# pure_item = frappe.db.get_value("Manufacturing Setting", self.company, "pure_gold_item")

				pure_item = frappe.db.get_value(
					"Manufacturing Setting",
					{"manufacturer": self.custom_manufacturer},
					"pure_gold_item",
				)

				if not pure_item:
					# frappe.throw(_("Pure Item not mentioned in Manufacturing Setting"))
					frappe.throw(
						_("Select Manufacturer in session defaults or in Filed")
					)

				pure_item_purity = get_purity_percentage(pure_item)

			item_purity = get_purity_percentage(
				row.custom_alternative_item or row.item_code
			)

			if not item_purity:
				continue

			if pure_item_purity == item_purity:
				row.custom_pure_qty = row.qty

			else:
				row.custom_pure_qty = flt((item_purity * row.qty) / pure_item_purity, 3)

		self.custom_total_quantity += row.qty


def get_variant_warehouse_map(manufacturer):
	"""``{variant: target_warehouse}`` from ``Manufacturer.custom_reservation_table``.

	Filtered on the full parent/parenttype/parentfield tuple: ``Manufacturer`` carries three
	sibling child tables and nothing on the child doctype prevents a stray row.
	"""
	if not manufacturer:
		return {}

	rows = frappe.db.get_all(
		"Variant based Warehouse",
		{
			"parent": manufacturer,
			"parenttype": "Manufacturer",
			"parentfield": "custom_reservation_table",
		},
		["variant", "target_warehouse"],
		order_by="idx",
	)

	return {
		row.variant: row.target_warehouse
		for row in rows
		if row.variant and row.target_warehouse
	}


def get_reservation_target(self):
	"""The warehouse the Manufacturer's reservation table routes this request to, or None."""
	if self.material_request_type != "Manufacture":
		return None

	manufacturer = self.custom_manufacturer or frappe.defaults.get_user_default(
		"manufacturer"
	)
	warehouse_map = get_variant_warehouse_map(manufacturer)
	if not warehouse_map:
		return None

	# A row with an Alternative Item is routed by the alternative's variant: the dummy
	# gemstone item has none of its own.
	alternatives = {
		row.custom_alternative_item
		for row in self.items
		if getattr(row, "custom_alternative_item", None)
	}
	alternative_variant = (
		dict(
			frappe.db.get_all(
				"Item",
				{"name": ["in", list(alternatives)]},
				["name", "variant_of"],
				as_list=True,
			)
		)
		if alternatives
		else {}
	)

	# Every row must resolve to the same warehouse. A row whose variant is unmapped (or blank,
	# as on the dummy gemstone item) contributes None, which fails this check -- deliberately,
	# so a partially-mappable request is left alone rather than half-routed.
	targets = {
		warehouse_map.get(
			alternative_variant.get(row.custom_alternative_item)
			if getattr(row, "custom_alternative_item", None)
			else row.custom_variant_of
		)
		for row in self.items
	}
	if len(targets) != 1:
		return None

	target = targets.pop()
	if not target:
		return None

	# Manufacturer.company is informational -- nothing filters or validates it, and the live
	# data already disagrees in places -- so a mismatched custom_manufacturer would otherwise
	# write another company's warehouse onto the rows.
	if frappe.get_cached_value("Warehouse", target, "company") != self.company:
		return None

	return target


def set_reservation_warehouse(self):
	"""Default ``set_warehouse`` from the Manufacturer's reservation table.

	Only for ``Manufacture`` requests, and only when ``set_warehouse`` is still blank -- an MR
	routed by hand (RM Procurement, Waxing RM, ...) is never overwritten. The desk form
	calls this when an Alternative Item is picked; it also covers programmatic creation.
	"""
	if self.material_request_type != "Manufacture" or self.set_warehouse:
		return

	target = get_reservation_target(self)
	if not target:
		return

	# Only claim the header when the rows agree with it, otherwise ERPNext's
	# reset_default_field_value would clear it straight back out.
	routed = {row.warehouse for row in self.items if row.warehouse}
	if routed - {target}:
		return

	self.set_warehouse = target
	for row in self.items:
		if not row.warehouse:
			row.warehouse = target


def validate_alternative_item_warehouse(self):
	"""Once a row has an Alternative Item, ``set_warehouse`` must be the reservation warehouse
	of that item's variant, except for System Manager. Only a *change* of the warehouse is checked, so a request saved
	earlier with some other warehouse is not suddenly refused on its next save."""
	if self.material_request_type != "Manufacture":
		return

	# ``getattr`` throughout: the tests drive this path with mock documents that carry no
	# ``items`` or ``is_new``.
	rows = getattr(self, "items", None) or []
	if not any(getattr(row, "custom_alternative_item", None) for row in rows):
		return

	if self.is_new():
		return

	before = self.get_doc_before_save()
	if not before or (before.set_warehouse or None) == (self.set_warehouse or None):
		return

	# The form leaves the field editable for System Manager, so they may override it.
	if "System Manager" in frappe.get_roles():
		return

	target = get_reservation_target(self)
	if target and self.set_warehouse != target:
		frappe.throw(
			_(
				"Set Warehouse {0} does not match the Alternative Item. It must be {1}."
			).format(frappe.bold(self.set_warehouse), frappe.bold(target))
		)


@frappe.whitelist()
def get_reservation_warehouse(doc):
	"""The warehouse the reservation table gives this unsaved request, for the desk form's
	Alternative Item trigger. Unlike ``set_reservation_warehouse`` it replaces a warehouse
	already there: picking the alternative is what decides the routing."""
	frappe.has_permission("Material Request", "read", throw=True)
	doc = json.loads(doc) if isinstance(doc, str) else doc
	doc = frappe.get_doc({**doc, "doctype": "Material Request"})
	return get_reservation_target(doc)


def validate_warehouse(self):
	if self.material_request_type == "Material Transfer":
		if self.set_from_warehouse and self.set_warehouse:
			if self.set_from_warehouse == self.set_warehouse:
				frappe.throw(
					_(
						"The source warehouse and the target warehouse cannot be the same."
					)
				)

			for row in self.items:
				if row.from_warehouse == row.warehouse:
					frappe.throw(
						_(
							"The source warehouse and the target warehouse cannot be the same."
						)
					)


def validate_fg_serial_rows(self):
	"""One FG serial per row, qty 1, with that piece's BOM weights stamped.

	Each finished-goods piece is a distinct physical item carrying its own as-built BOM,
	so a row holding several FG serials cannot describe them -- its weights would belong
	to whichever piece happened to be scanned first. The desk form already splits scans
	one row per serial; this is the backstop for the paths that bypass it (direct API
	save, data import, an amended older request).

	Scope is deliberately narrow. Only rows whose serials resolve an as-built BOM are
	touched, which is exactly what "an FG serial" means here. A serialised row that is
	not FG -- and every row with no serial at all -- is left completely alone, so this
	cannot disturb the non-FG serialised flows or the Settle path.

	Throws rather than silently coercing ``qty``: a quiet correction would change a field the
	user is not allowed to edit after Draft (``guard_non_system_manager_field_edits`` locks
	every Material Request Item field), and the request would carry a quantity nobody chose.

	``getattr`` throughout, mirroring that guard: the tests drive this path with
	``SimpleNamespace``-style mocks that carry no ``.get()``.
	"""
	rows = [
		(row, row_serials(getattr(row, "serial_no", None)))
		for row in (getattr(self, "items", None) or [])
	]
	rows = [(row, serials) for row, serials in rows if serials]
	if not rows:
		# The overwhelming majority of Material Requests carry no serials at all, and
		# this runs on every save -- cost nothing on them.
		return

	# One bulk resolve for every serial in the document, not just the single-serial
	# rows: a merged row has to be classified as FG before it can be rejected as one.
	weights = get_weights_for_serials(
		[serial for _, serials in rows for serial in serials]
	)

	for row, serials in rows:
		fg_serials = [serial for serial in serials if serial in weights]
		if not fg_serials:
			continue

		idx = getattr(row, "idx", "?")
		if len(serials) > 1:
			frappe.throw(
				_(
					"Row #{0}: {1} serial numbers on one row. Each finished-goods serial"
					" must be on its own row with quantity 1."
				).format(idx, len(serials))
			)

		if flt(getattr(row, "qty", 0)) != 1:
			frappe.throw(
				_(
					"Row #{0}: quantity must be 1 for finished-goods serial {1}, not {2}."
				).format(idx, serials[0], flt(getattr(row, "qty", 0)))
			)

		for fieldname, value in weights[serials[0]].items():
			setattr(row, fieldname, value)
