# Copyright (c) 2023, Nirali and contributors
# For license information, please see license.txt

import json

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, cstr, flt

from jewellery_erpnext.jewellery_erpnext.doc_events.bom_utils import (
	refetch_fg_purchase_rate,
)
from jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order import (
	make_subcontracting_order,
)
from jewellery_erpnext.jewellery_erpnext.doctype.mould.doc_events.utils import (
	get_mould_id_map,
)
from jewellery_erpnext.jewellery_erpnext.doctype.parent_manufacturing_order.doc_events.filters_query import (
	GRADE_FIELDS,
	is_customer_diamond_flag,
	pick_diamond_grade,
	resolve_diamond_grade,
)
from jewellery_erpnext.jewellery_erpnext.doctype.parent_manufacturing_order.doc_events.finding_mwo import (
	delete_without_so_drafts,
)
from jewellery_erpnext.jewellery_erpnext.doctype.parent_manufacturing_order.doc_events.utils import (
	resolve_parent_chains,
)
from jewellery_erpnext.jewellery_erpnext.doctype.parent_manufacturing_order.parent_manufacturing_order import (
	_resolve_existing_variant_item_code,
	create_mwo,
	make_finding_without_so_order,
	make_manufacturing_order,
)
from jewellery_erpnext.utils import set_value_for_names

# Sales Order fieldname -> Manufacturing Plan fieldname. The names differ because the Sales Order
# side is a mix of a standard field (order_type), an old unprefixed custom field (sales_type) and
# newer prefixed ones (custom_flow_type, custom_design_type), while the plan is app-owned and uses
# the bare names.
ORDER_DIMENSION_MAP = {
	"order_type": "order_type",
	"sales_type": "sales_type",
	"custom_flow_type": "flow_type",
	"custom_design_type": "design_type",
}

# Plan mode that raises finding orders straight from the plan, with no Sales Order, Repair
# Order or existing Manufacturing Work Order behind them.
FINDING_WITHOUT_SO = "Finding Manufacturing - Without SO"

# Select Manufacture Order option -> the Manufacturing Setting Table MultiSelect holding the
# roles allowed to pick it. All four share the Manufacture Order Role child doctype, so a row
# tells which option it belongs to only by its parentfield.
MANUFACTURE_ORDER_ROLE_FIELDS = {
	"Manufacturing": "manufacturing_roles",
	"Repair": "repair_roles",
	"Finding Manufacturing": "finding_manufacturing_roles",
	FINDING_WITHOUT_SO: "finding_without_so_roles",
}


def is_subcontracting_selected(value):
	"""True only when the plan is actually flagged for subcontracting.

	``Manufacturing Plan.is_subcontracting`` is a Select ("Yes"/"No"), so a plain truthiness
	test is wrong -- the string "No" is truthy and would take the subcontracting branch.
	Docs created before the field was converted from Check still hold "1"/"0", so those are
	accepted too."""
	return cstr(value).strip().lower() in ("yes", "1")


class ManufacturingPlan(Document):
	def before_insert(self):
		# A Without-SO plan has no Manufacturing Plan Table; its rows are in Finding Details.
		if (
			self.select_manufacture_order != FINDING_WITHOUT_SO
			and not self.manufacturing_plan_table
		):
			frappe.throw(_("Select atleast one Item"))

	def on_cancel(self):
		if self.select_manufacture_order == FINDING_WITHOUT_SO:
			delete_without_so_drafts(
				"Parent Manufacturing Order", {"manufacturing_plan": self.name}
			)
			return
		frappe.db.sql(
			"""
            UPDATE `tabSales Order Item` soi
            JOIN `tabManufacturing Plan Table` mpt
                ON soi.name = mpt.docname
            JOIN `tabManufacturing Plan` mp
                ON (mpt.parent = mp.name AND mp.name = %(mp_name)s)
            JOIN `tabSales Order` so
				ON (soi.parent = so.name AND so.docstatus = 1)
            SET
                soi.manufacturing_order_qty =
                    COALESCE(soi.manufacturing_order_qty, 0)
                    - COALESCE(mpt.manufacturing_order_qty, 0)
                    - COALESCE(mpt.subcontracting_qty, 0),
                so.modified = NOW(),
                so.modified_by = %(modified_by)s
        """,
			{
				"mp_name": self.name,
				"modified_by": frappe.session.user,
			},
		)

	def on_submit(self):
		if self.select_manufacture_order == FINDING_WITHOUT_SO:
			self.create_finding_without_so_orders()
			return

		is_subcontracting = False
		# customer_diamond_data removed for memory efficiency
		frappe.db.sql(
			"""
					UPDATE `tabSales Order Item` soi
					JOIN `tabManufacturing Plan Table` mpt
						ON soi.name = mpt.docname
					JOIN `tabManufacturing Plan` mp
						ON (mpt.parent = mp.name AND mp.name = %(mp_name)s)
					JOIN `tabSales Order` so
						ON (soi.parent = so.name AND so.docstatus = 1)
					SET
						soi.manufacturing_order_qty =
							COALESCE(soi.manufacturing_order_qty, 0)
							+ COALESCE(mpt.manufacturing_order_qty, 0)
							+ COALESCE(mpt.subcontracting_qty, 0),
						so.modified = NOW(),
						so.modified_by = %(modified_by)s
				""",
			{
				"mp_name": self.name,
				"modified_by": frappe.session.user,
			},
		)

		# Bulk Fetching Data
		cache_data = self.get_manufacturing_plan_data()
		frappe.flags.is_manufactur_order_created = False
		frappe.flags.creating_from_manufacturing_plan = True
		frappe.flags._mp_tracking_bom_queue = []
		try:
			for row in self.manufacturing_plan_table:
				if row.docname or row.mwo:
					# Only claim success for rows that actually produced an order -- a row
					# whose manufacturing_order_qty is 0 creates nothing.
					if create_manufacturing_order(self, row, cache_data):
						frappe.flags.is_manufactur_order_created = True
					if row.subcontracting:
						is_subcontracting = True
					if row.manufacturing_bom is None:
						frappe.throw(f"Row:{row.idx} Manufacturing Bom Missing")
		finally:
			queue = getattr(frappe.flags, "_mp_tracking_bom_queue", None) or []
			for tb_name, ref_docname in queue:
				frappe.db.set_value(
					"Tracking Bom",
					tb_name,
					{
						"reference_doctype": "Parent Manufacturing Order",
						"reference_docname": ref_docname,
					},
				)
			frappe.flags.creating_from_manufacturing_plan = False
			frappe.flags._mp_tracking_bom_queue = []

		if frappe.flags.is_manufactur_order_created:
			frappe.msgprint(_("Manufacturing Orders Created Successfully"))
		elif not is_subcontracting:
			frappe.msgprint(
				_(
					"No Manufacturing Order was created. Check Manufacturing Order Qty on the plan rows."
				),
				indicator="orange",
			)

		if is_subcontracting:
			self.fetch_fg_purchase_rate()
			create_subcontracting_order(self)

		self.create_employee_ir_sales_orders()

	def fetch_fg_purchase_rate(self):
		"""Fetch supplier FG purchase rates into the Manufacturing BOMs before the Purchase Order
		reads them.

		The Manufacturing BOM is the Sales Order BOM re-labelled in place by
		`validate_qty_with_bom_creation`, using a raw `frappe.db.set_value`. So `BOM.validate` has
		never run against `bom_type = "Manufacturing Process"`, and `set_bom_rate` has never fetched
		`fg_purchase_rate` from the customer price lists for it -- the rates are still whatever the
		Quotation-time save produced. `refetch_fg_purchase_rate` runs that fetch, containing each
		BOM in a savepoint so one unpriceable BOM cannot block the whole Manufacturing Plan submit.
		"""
		refetch_fg_purchase_rate(
			row.manufacturing_bom
			for row in self.manufacturing_plan_table
			if row.subcontracting and row.manufacturing_bom
		)

	def create_employee_ir_sales_orders(self):
		"""
		Create a new Sales Order for items linked to Purchase Orders created by Employee IR.
		Groups items by Sales Order so that only one Sales Order is created per Sales Order.
		"""
		so_map = {}
		for row in self.manufacturing_plan_table:
			if row.sales_order and row.docname:
				if row.sales_order not in so_map:
					so_map[row.sales_order] = set()
				so_map[row.sales_order].add(row.docname)

		if not so_map:
			return

		for so_name, so_item_names in so_map.items():
			self.process_so_for_employee_ir(so_name, list(so_item_names))

	def process_so_for_employee_ir(self, so_name, so_item_names):
		# Fetch the original Sales Order Items that are in this Manufacturing Plan
		so_items_in_mp = frappe.get_all(
			"Sales Order Item",
			filters={"name": ["in", so_item_names]},
			fields=["name", "po_no"],
		)

		po_nos = [qi.po_no for qi in so_items_in_mp if qi.po_no]

		# Check which Purchase Orders are created by Employee IR
		valid_pos = set()
		if po_nos:
			valid_pos = set(
				frappe.get_all(
					"Purchase Order",
					filters={"name": ["in", po_nos], "employee_ir": ["!=", ""]},
					pluck="name",
				)
			)

		# Check if at least one item meets the Employee IR condition
		has_employee_ir = any(qi.po_no in valid_pos for qi in so_items_in_mp)
		if not has_employee_ir:
			return

		# Idempotency check: verify if a Sales Order is already created for this plan and items
		existing_so = frappe.db.sql(
			"""
			SELECT soi.parent
			FROM `tabSales Order Item` soi
			JOIN `tabParent Manufacturing Order` pmo ON pmo.name = soi.custom_parent_manufacturing_order
			JOIN `tabSales Order` so ON so.name = soi.parent
			WHERE pmo.manufacturing_plan = %s
			AND pmo.sales_order_item IN %s
			AND so.docstatus < 2
			LIMIT 1
		""",
			(self.name, tuple(so_item_names)),
		)
		if existing_so:
			return

		# Fetch the parent Sales Order
		parent_so = frappe.get_doc("Sales Order", so_name)

		# Create a single new Sales Order
		new_so = frappe.new_doc("Sales Order")
		new_so.customer = parent_so.customer
		new_so.company = parent_so.company
		# Same company and customer as the FG Sales Order, so the same branch and addresses.
		# Explicitly copied (an empty branch as ""): left unset, new_doc fills the submitting
		# user's default Branch, which on this shared site can be a Gurukrupa branch -- and
		# the Sales Order then takes that branch's Gurukrupa address as KGGK's company address.
		new_so.branch = parent_so.get("branch") or ""
		for field in ("company_address", "customer_address", "shipping_address_name"):
			if parent_so.get(field):
				new_so.set(field, parent_so.get(field))
		new_so.currency = parent_so.currency
		# "Subcontracting", not "Hybrid": a Hybrid invoice reads every row's BOM on submit to
		# split out making charges, and this order bills a service row that has no BOM.
		new_so.sales_type = "Subcontracting"
		new_so.transaction_date = frappe.utils.nowdate()
		new_so.delivery_date = frappe.utils.add_days(new_so.transaction_date, 7)

		# Append a row for only the intended items in the Sales Order
		for so_item in parent_so.items:
			if so_item.name not in so_item_names:
				continue
			if so_item.po_no not in valid_pos:
				continue

			pmo_name = frappe.db.get_value(
				"Parent Manufacturing Order",
				{"manufacturing_plan": self.name, "sales_order_item": so_item.name},
				"name",
			)

			rate = get_job_work_rate(so_item)
			new_so.append(
				"items",
				{
					"item_code": "Subcontracting Income",
					"custom_design_code": so_item.item_code,
					"qty": so_item.qty,
					"rate": rate,
					"delivery_date": new_so.delivery_date,
					# No copy_bom / custom_tracking_bom: this row bills the job-work service,
					# not the design (the PMO stays on the FG Sales Order). A Tracking BOM here
					# makes the Sales Order reset the rate to the BOM total on save, replacing
					# the supplier price-list rate above.
					"diamond_quality": getattr(so_item, "diamond_quality", None),
					"custom_parent_manufacturing_order": pmo_name,
					"po_no": so_item.po_no,
					"custom_po_details": so_item.custom_po_details,
				},
			)

		# Calculate totals and save
		new_so.set_missing_values()
		new_so.calculate_taxes_and_totals()
		new_so.insert(ignore_permissions=True)
		new_so.submit()

		# Link every Parent Manufacturing Order with the corresponding new Sales Order and Item row
		# for idx, so_item in enumerate(parent_so.items):
		# 	new_so_item_name = new_so.items[idx].name
		# 	frappe.db.sql(
		# 		"""
		# 		UPDATE `tabParent Manufacturing Order`
		# 		SET sales_order = %s, sales_order_item = %s
		# 		WHERE manufacturing_plan = %s AND sales_order_item = %s
		# 		""",
		# 		(new_so.name, new_so_item_name, self.name, so_item.name)
		# 	)

		frappe.msgprint(
			_("Successfully created Employee IR Sales Order: {0}").format(
				f"<a href='/app/sales-order/{new_so.name}'>{new_so.name}</a>"
			),
			alert=True,
		)

	def validate(self):
		self.clear_references_for_finding_without_so()
		self.validate_manufacture_order_permission()
		self.set_department()
		self.validate_finding_details()
		self.validate_qty_with_bom_creation()
		self.refresh_mould_ids()
		self.set_order_dimensions()
		if self.select_manufacture_order == FINDING_WITHOUT_SO:
			self.total_planned_qty = sum(cint(row.qty) for row in self.finding_details)

	def clear_references_for_finding_without_so(self):
		"""A Without-SO plan carries no Sales Order / Repair Order / MWO rows and is never
		subcontracted. The form hides those fields in this mode, but rows fetched before the
		mode was switched would still be saved, and on submit they would raise ordinary
		Sales Order PMOs -- so drop them here. The reverse holds for every other mode: Finding
		Details rows left over from a switched mode are dropped."""
		if self.select_manufacture_order != FINDING_WITHOUT_SO:
			self.finding_details = []
			return
		self.manufacturing_plan_table = []
		self.setting_type = None
		self.is_subcontracting = "No"
		self.supplier = None
		self.estimated_date = None
		self.purchase_type = None

	def validate_manufacture_order_permission(self):
		"""Refuse a mode the user's roles do not allow (Manufacturing Setting > Manufacturing
		Plan role fields); a mode with no roles set is closed to everyone. The form only offers
		the allowed modes, but a REST write or a stale form reaches save without passing
		through it. Checked only when the mode is set or changed, so a draft someone else
		submits later is not re-judged against the submitter's roles."""
		if not self.select_manufacture_order or not self.has_value_changed(
			"select_manufacture_order"
		):
			return
		roles = get_manufacture_order_roles().get(self.select_manufacture_order)
		if not roles:
			frappe.throw(
				get_manufacture_order_setup_gap()
				or _(
					"No role may create a {0} plan yet. Ask a System Manager to set its roles in Manufacturing Setting."
				).format(frappe.bold(self.select_manufacture_order)),
				frappe.PermissionError,
			)
		if roles & set(frappe.get_roles()):
			return
		frappe.throw(
			_("You are not permitted to create a {0} plan. Allowed roles: {1}").format(
				frappe.bold(self.select_manufacture_order), ", ".join(sorted(roles))
			),
			frappe.PermissionError,
		)

	def set_department(self):
		"""Department belongs to the Without-SO mode only: its PMOs, their Work Orders and the
		first Manufacturing Operation start there instead of in the Manufacturing Setting
		defaults. It defaults to the creator's Employee department and is filled only while
		blank, so a department picked by a user with no Employee department is kept, and a
		later editor or submitter does not move the plan into their own department."""
		if self.select_manufacture_order != FINDING_WITHOUT_SO:
			self.department = None
			return
		if not self.department:
			self.department = get_user_department()
		if not self.department:
			frappe.throw(
				_(
					"Set the Department, or link an active Employee with a Department to user {0}, to create a {1} plan."
				).format(
					frappe.bold(frappe.session.user), frappe.bold(FINDING_WITHOUT_SO)
				)
			)

	def validate_finding_details(self):
		"""Each Finding Details row raises one Parent Manufacturing Order per unit of Qty, so
		Qty must be a whole number of at least 1.

		Each row is also resolved to its finding variant here, on save, rather than on submit:
		every PMO needs an item_code (it is part of the PMO name), and a row whose attributes
		match no ``F`` variant should fail while the plan is still a draft, naming the row.
		``F`` variants carry exactly the seven attributes the row asks for, so the match is
		unique."""
		# mandatory_depends_on is enforced only in the browser, so the server checks it here.
		if (
			self.select_manufacture_order == FINDING_WITHOUT_SO
			and not self.finding_details
		):
			frappe.throw(_("Add at least one row in Finding Details"))
		for row in self.finding_details:
			if cint(row.qty) < 1:
				frappe.throw(
					_("Finding Details Row #{0}: Qty must be at least 1").format(
						row.idx
					)
				)
			row.item_code = _resolve_existing_variant_item_code(
				{**row.as_dict(), "item": "F", "item_variant": None, "item_code": None},
				_("Finding Details"),
			)

	def create_finding_without_so_orders(self):
		"""Raise one Draft Parent Manufacturing Order per unit of Qty on every Finding Details
		row. They are left in Draft for the user to review and submit one by one; the
		Manufacturing Work Order comes from that submit, not from this one."""
		mp_context = get_mp_context()
		validate_finding_without_so_context(mp_context)
		created = 0
		for row in self.finding_details:
			for _i in range(cint(row.qty)):
				make_finding_without_so_order(self, row, mp_context)
				created += 1

		frappe.msgprint(
			_("{0} Parent Manufacturing Order(s) created in Draft").format(created)
		)

	def set_order_dimensions(self):
		"""Stamp Order Type / Sales Type / Flow Type / Design Type from the source Sales Orders.

		These four ride from the Purchase Order down the whole chain, and every hop below the
		plan reads them off a single document: PMO fetches from its one Sales Order, MWO from its
		PMO, SNC from its PMO, Serial No is stamped from the SNC. The plan is the only place in
		that chain that can span several Sales Orders at once, so it is the only place the four
		can disagree -- and a plan that mixes them would fan out into PMOs the operator never
		chose. So a mismatch is a planning error and throws rather than being silently blanked.

		Design Type is held to the same strict rule as the other three, unlike the v15 lineage
		which exempts it via SOFT_ORDER_DIMENSIONS. That exemption exists because a plan there can
		legitimately span several designs; on this site it cannot -- all 340 Manufacturing Plans
		draw from exactly one Sales Order, so a single plan never has two design types to
		reconcile.

		Runs on every validate, i.e. on save AND on submit, so a plan whose rows were re-fetched
		or hand-edited is re-checked and re-stamped. That is cheap because every fetch wipes the
		child table first (see get_items_for_production), so this only ever sees one coherent
		batch of rows.

		Rows sourced from a Manufacturing Work Order instead of a Sales Order carry no
		sales_order and are skipped; a plan built entirely from MWOs leaves all three blank.
		"""
		sales_orders = sorted(
			{
				row.sales_order
				for row in self.manufacturing_plan_table
				if row.get("sales_order")
			}
		)
		if not sales_orders:
			return

		# One query however many orders feed the plan -- a large plan can span dozens of them.
		rows = frappe.get_all(
			"Sales Order",
			filters={"name": ["in", sales_orders]},
			fields=["name", *ORDER_DIMENSION_MAP],
			order_by="name",
		)

		so_meta = frappe.get_meta("Sales Order")
		for so_field, target_field in ORDER_DIMENSION_MAP.items():
			distinct = {row.get(so_field) for row in rows}
			if len(distinct) > 1:
				detail = "<br>".join(
					f"{row.name}: {row.get(so_field) or _('(blank)')}" for row in rows
				)
				frappe.throw(
					_(
						"All Sales Orders on a Manufacturing Plan must share the same {0}. Found:<br>{1}"
					).format(frappe.bold(so_meta.get_label(so_field)), detail)
				)
			self.set(target_field, distinct.pop() if distinct else None)

	def refresh_mould_ids(self):
		"""Keep every plan row's Mould List ID (the Mould docname) in sync with the
		current Mould per Item on every validate -- not only at item-fetch time -- so
		submitted/edited/manually added rows always reflect the current Mould. The
		field is read_only (system-managed), so overwriting is safe."""
		item_codes = {
			row.item_code for row in self.manufacturing_plan_table if row.item_code
		}
		if not item_codes:
			return
		mould_id_map = get_mould_id_map(item_codes)
		for row in self.manufacturing_plan_table:
			row.mould_id = mould_id_map.get(row.item_code)

	def validate_qty_with_bom_creation(self):
		total = 0
		tracking_boms = set()
		for row in self.manufacturing_plan_table:
			# Validate Qty
			if row.custom_tracking_bom:
				tracking_boms.add(row.custom_tracking_bom)
			if not row.subcontracting:
				row.subcontracting_qty = 0
				row.supplier = None
			if (row.manufacturing_order_qty + row.subcontracting_qty) > row.pending_qty:
				error_message = _(
					"Row #{0}: Total Order qty cannot be greater than {1}"
				).format(row.idx, row.pending_qty)
				frappe.throw(error_message)
			total += cint(row.manufacturing_order_qty) + cint(row.subcontracting_qty)
			if row.qty_per_manufacturing_order == 0:
				frappe.throw(_("Qty per Manufacturing Order Can not  be 0"))

			# Set Manufacturing BOM if not set
			if not row.manufacturing_bom:
				row.manufacturing_bom = row.bom
		self.total_planned_qty = total

		# One UPDATE for every row's Tracking BOM instead of one per row (a plan carries
		# up to ~200 rows); written once every row has passed the checks above.
		if tracking_boms:
			set_value_for_names(
				"Tracking Bom",
				list(tracking_boms),
				{"reference_doctype": self.doctype, "reference_docname": self.name},
			)

	def get_manufacturing_plan_data(self):
		so_items = set()
		mwo_items = set()
		bom_names = set()
		customer_names = set()
		item_codes = set()
		customer_diamond_keys = set()

		for row in self.manufacturing_plan_table:
			if row.docname:
				so_items.add(row.docname)
			if row.mwo:
				mwo_items.add(row.mwo)
			if row.manufacturing_bom:
				bom_names.add(row.manufacturing_bom)
			if getattr(row, "bom", None):
				bom_names.add(row.bom)
			if row.serial_id_bom:
				bom_names.add(row.serial_id_bom)
			if row.customer:
				customer_names.add(row.customer)
			if row.item_code:
				item_codes.add(row.item_code)
			if row.customer and row.diamond_quality:
				customer_diamond_keys.add((row.customer, row.diamond_quality))

		so_data_map = fetch_doc_map(
			"Sales Order Item",
			so_items,
			[
				"name",
				"metal_type",
				"metal_touch",
				"metal_colour",
				"diamond_grade",
			],
		)

		mwo_data_map = fetch_doc_map(
			"Manufacturing Work Order",
			mwo_items,
			[
				"name",
				"metal_type",
				"metal_touch",
				"metal_colour",
				"master_bom",
				"custom_tracking_bom",
			],
		)

		bom_data_map = fetch_doc_map(
			"BOM", bom_names, ["name", "metal_type_", "metal_colour", "metal_touch"]
		)

		# Ref Customer per plan row, from the very walk the PMO runs on save -- not a second
		# reading of it. The climb is not obvious (a line's Purchase Order leads back to the
		# PREVIOUS plan's row, and it is THAT row's quotation which records the customer), and
		# the copy this replaced climbed from the current line instead, using the walk's bottom
		# rung as if it were its top. That is what let a plan grade a row against one customer
		# and the PMO it created against another.
		#
		# One batch of queries for the whole table, so this keeps clear of the per-row cost the
		# maps above exist to avoid. The `or row.customer` tail mirrors _set_diamond_grade:
		# the walk itself never falls back to the ordering customer, the grade lookup does.
		#
		# Must stay ABOVE the two customer-keyed fetches below: the ref customers it finds are
		# added to customer_names so their Customer Diamond Grade rows come back in the same query.
		parent_chains = resolve_parent_chains(so_items)

		ref_customer_map = {}
		for row in self.manufacturing_plan_table:
			if not row.docname:
				continue

			chain = parent_chains.get(row.docname)
			ref_customer = (chain.ref_customer if chain else None) or row.customer
			if not ref_customer:
				continue

			ref_customer_map[row.docname] = ref_customer
			customer_names.add(ref_customer)
			if row.diamond_quality:
				customer_diamond_keys.add((ref_customer, row.diamond_quality))

		customer_data_map = fetch_doc_map(
			"Customer", customer_names, ["name", "is_internal_customer"]
		)

		# Fetch Customer Diamond Grades
		customer_diamond_grade_map = {}
		if customer_diamond_keys:
			# We filter by 'parent' IN customer_names.
			cust_grades = frappe.get_all(
				"Customer Diamond Grade",
				filters={"parent": ["in", list(customer_names)]},
				fields=[
					"parent",
					"diamond_quality",
					"diamond_grade_1",
					"diamond_grade_2",
					"diamond_grade_3",
					"diamond_grade_4",
				],
			)
			for cg in cust_grades:
				customer_diamond_grade_map[(cg.parent, cg.diamond_quality)] = cg

		item_data_map = fetch_doc_map("Item", item_codes, ["name", "has_batch_no"])

		# We can fetch all attribute values that are customer diamond qualities just in case.
		attr_values = frappe.get_all(
			"Attribute Value",
			filters={"is_customer_diamond_quality": 1},
			fields=["name"],
		)
		attribute_value_set = {d.name for d in attr_values}

		return {
			"so_data": so_data_map,
			"mwo_data": mwo_data_map,
			"bom_data": bom_data_map,
			"customer_data": customer_data_map,
			"item_data": item_data_map,
			"customer_diamond_grade": customer_diamond_grade_map,
			"attribute_value_set": attribute_value_set,
			"ref_customer": ref_customer_map,
			"mp_context": get_mp_context(),
		}

	@frappe.whitelist()
	def get_items_for_production(self):
		is_subcontracting = is_subcontracting_selected(self.is_subcontracting)

		if self.select_manufacture_order in ["Manufacturing", "Repair"]:
			SalesOrderItem = frappe.qb.DocType("Sales Order Item")
			SalesOrder = frappe.qb.DocType("Sales Order")

			query = (
				frappe.qb.from_(SalesOrderItem)
				.join(SalesOrder)
				.on(SalesOrderItem.parent == SalesOrder.name)
				.select(
					SalesOrderItem.name.as_("docname"),
					SalesOrderItem.parent.as_("sales_order"),
					SalesOrderItem.item_code,
					SalesOrderItem.bom,
					SalesOrderItem.copy_bom,
					SalesOrderItem.custom_tracking_bom,
					SalesOrder.customer,
					SalesOrderItem.diamond_quality,
					SalesOrderItem.custom_customer_sample.as_("customer_sample"),
					SalesOrderItem.custom_customer_voucher_no.as_(
						"customer_voucher_no"
					),
					SalesOrderItem.custom_customer_gold.as_("customer_gold"),
					SalesOrderItem.custom_customer_diamond.as_("customer_diamond"),
					SalesOrderItem.custom_customer_stone.as_("customer_stone"),
					SalesOrderItem.custom_customer_good.as_("customer_good"),
					SalesOrderItem.custom_customer_weight.as_("customer_weight"),
					(SalesOrderItem.qty - SalesOrderItem.manufacturing_order_qty).as_(
						"pending_qty"
					),
					SalesOrderItem.order_form_type,
					SalesOrderItem.custom_repair_type.as_("repair_type"),
					SalesOrderItem.custom_product_type.as_("product_type"),
					SalesOrderItem.serial_no,
					SalesOrderItem.serial_id_bom,
				)
				.where(
					(SalesOrderItem.parent.isin(self.docs_to_append))
					& (SalesOrderItem.qty > SalesOrderItem.manufacturing_order_qty)
				)
			)

			if self.setting_type:
				query = query.where(SalesOrderItem.setting_type == self.setting_type)

			items = query.run(as_dict=True)
		else:
			items = []

		mwo_data = frappe.db.sql(
			"""
			SELECT
				item_code,
				SUM(qty) AS total_qty,
				MIN(name) AS mwo
			FROM `tabManufacturing Work Order`
			WHERE name IN %(docs)s
			GROUP BY item_code
		""",
			{"docs": tuple(self.docs_to_append)},
			as_dict=True,
		)

		mould_id_map = get_mould_id_map(
			[row["item_code"] for row in items] + [row["item_code"] for row in mwo_data]
		)

		self.manufacturing_plan_table = []
		for item_row in items:
			# copy_bom carries the Purchase Order's Copy BOM down the chain (Quotation Item ->
			# Sales Order Item -> here -> PMO.master_bom -> MWO.master_bom -> MOP.design_id_bom).
			# It deliberately does not fall back to Item.master_bom: manufacturing must run on
			# the BOM the customer ordered against, never on the item's master BOM.
			bom = item_row.get("copy_bom")
			if not bom and (
				item_row.get("order_form_type") == "Repair Order"
				or self.select_manufacture_order == "Repair"
			):
				bom = item_row.get("serial_id_bom")
			if bom:
				item_row["manufacturing_order_qty"] = item_row.get("pending_qty")
				if is_subcontracting:
					item_row["subcontracting"] = 1
					item_row["subcontracting_qty"] = item_row.get("pending_qty")
					item_row["supplier"] = self.supplier
					item_row["estimated_delivery_date"] = self.estimated_date
					item_row["purchase_type"] = self.purchase_type
					item_row["manufacturing_order_qty"] = 0

				item_row["qty_per_manufacturing_order"] = 1
				item_row["bom"] = bom
				item_row["order_form_type"] = item_row.get("order_form_type")
				item_row["mould_id"] = mould_id_map.get(item_row["item_code"])
				self.append("manufacturing_plan_table", item_row)
			else:
				item_code = item_row["item_code"]
				frappe.throw(
					_(
						"Copy BOM Not Found for <b>{0}</b>.</br>"
						"Set Copy BOM on the Purchase Order the Quotation was raised against, "
						"then recreate the Quotation and Sales Order."
					).format(item_code)
				)

		for row in mwo_data:
			qty = row["total_qty"]
			self.append(
				"manufacturing_plan_table",
				{
					"item_code": row["item_code"],
					"pending_qty": qty,
					"manufacturing_order_qty": qty,
					"qty_per_manufacturing_order": qty,
					"mwo": row["mwo"],
					"mould_id": mould_id_map.get(row["item_code"]),
				},
			)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_pending_ppo_sales_order(doctype, txt, searchfield, start, page_len, filters):
	SalesOrder = frappe.qb.DocType("Sales Order")
	SalesOrderItem = frappe.qb.DocType("Sales Order Item")

	conditions = (
		(SalesOrderItem.qty > SalesOrderItem.manufacturing_order_qty)
		& (SalesOrderItem.order_form_type != "Repair Order")
		& (SalesOrder.custom_repair_order_form.isnull())
		& (SalesOrder.order_type != "Repair")
	)

	if txt:
		conditions &= SalesOrder.name.like(f"%{txt}%")

	if customer := filters.get("customer"):
		conditions &= SalesOrder.customer == customer

	if company := filters.get("company"):
		conditions &= SalesOrder.company == company

	if branch := filters.get("branch"):
		conditions &= SalesOrder.branch == branch

	if txn_date := filters.get("transaction_date"):
		conditions &= SalesOrder.transaction_date == txn_date

	query = (
		frappe.qb.from_(SalesOrder)
		.distinct()
		.from_(SalesOrderItem)
		.select(
			SalesOrder.name,
			SalesOrder.transaction_date,
			SalesOrder.company,
			SalesOrder.customer,
		)
		.where(
			(SalesOrder.name == SalesOrderItem.parent)
			& (SalesOrder.docstatus == 1)
			& conditions
			& SalesOrderItem.copy_bom.isnotnull()
			& (SalesOrderItem.copy_bom != "")
		)
		.orderby(SalesOrder.transaction_date, order=frappe.qb.desc)
		.limit(page_len)
		.offset(start)
	)
	so_data = query.run(as_dict=True)

	return so_data


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_repair_pending_ppo_sales_order(
	doctype, txt, searchfield, start, page_len, filters
):
	SalesOrder = frappe.qb.DocType("Sales Order")
	SalesOrderItem = frappe.qb.DocType("Sales Order Item")

	conditions = (SalesOrderItem.qty > SalesOrderItem.manufacturing_order_qty) & (
		SalesOrder.order_type == "Repair"
	)

	if txt:
		conditions &= SalesOrder.name.like(f"%{txt}%")

	if customer := filters.get("customer"):
		conditions &= SalesOrder.customer == customer

	if company := filters.get("company"):
		conditions &= SalesOrder.company == company

	if branch := filters.get("branch"):
		conditions &= SalesOrder.branch == branch

	if txn_date := filters.get("transaction_date"):
		conditions &= SalesOrder.transaction_date == txn_date

	query = (
		frappe.qb.from_(SalesOrder)
		.distinct()
		.from_(SalesOrderItem)
		.select(
			SalesOrder.name,
			SalesOrder.transaction_date,
			SalesOrder.company,
			SalesOrder.customer,
		)
		.where(
			(SalesOrder.name == SalesOrderItem.parent)
			& (SalesOrder.docstatus == 1)
			& conditions
		)
		.orderby(SalesOrder.transaction_date, order=frappe.qb.desc)
		.limit(page_len)
		.offset(start)
	)
	so_data = query.run(as_dict=True)

	return so_data


@frappe.whitelist()
def get_details_to_append(source_names, target_doc=None):
	if not target_doc:
		target_doc = frappe.new_doc("Manufacturing Plan")
	elif isinstance(target_doc, str):
		target_doc = frappe.get_doc(json.loads(target_doc))
	target_doc.docs_to_append = json.loads(source_names)
	target_doc.get_items_for_production()
	return target_doc


@frappe.whitelist()
def map_docs(method, source_names, target_doc, args=None):
	method = frappe.get_attr(frappe.override_whitelisted_method(method))
	if method not in frappe.whitelisted:
		raise frappe.PermissionError
	_args = (
		(source_names, target_doc, json.loads(args))
		if args
		else (source_names, target_doc)
	)
	target_doc = method(*_args)
	return target_doc


# Finding Details fieldname -> the ``F`` template's variant attribute it holds.
FINDING_ATTRIBUTE_FIELDS = {
	"finding_category": "Finding Category",
	"finding_type": "Finding Sub-Category",
	"metal_type": "Metal Type",
	"metal_touch": "Metal Touch",
	"metal_purity": "Metal Purity",
	"metal_colour": "Metal Colour",
	"finding_size": "Finding Size",
}


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def finding_attribute_query(doctype, txt, searchfield, start, page_len, filters):
	"""Link query for one Finding Details attribute: only the values that occur on an enabled
	``F`` variant also carrying every attribute already picked on the row.

	The plain attribute query offers every value of the attribute, so a row could be built
	from values that each exist but never together on one item -- and only fail on save,
	when no variant matches. Narrowing here keeps each pick on a combination that exists.

	``filters`` carries ``fieldname`` (the column being searched) and ``selected``
	({fieldname: value} for the row's other filled attributes)."""
	if isinstance(filters, str):
		filters = json.loads(filters)
	filters = filters or {}

	attribute = FINDING_ATTRIBUTE_FIELDS.get(filters.get("fieldname"))
	if not attribute:
		return []

	selected = filters.get("selected") or {}
	if isinstance(selected, str):
		selected = json.loads(selected)

	conditions = []
	values = {
		"attribute": attribute,
		"txt": f"%{txt}%",
		"start": cint(start),
		"page_len": cint(page_len),
	}
	for i, (fieldname, value) in enumerate(selected.items()):
		other = FINDING_ATTRIBUTE_FIELDS.get(fieldname)
		if not other or other == attribute or not value:
			continue
		conditions.append(
			f"""AND EXISTS (
				SELECT 1 FROM `tabItem Variant Attribute` o{i}
				WHERE o{i}.parent = v.parent
					AND o{i}.attribute = %(attr_{i})s
					AND o{i}.attribute_value = %(val_{i})s
			)"""
		)
		values[f"attr_{i}"] = other
		values[f"val_{i}"] = value

	return frappe.db.sql(
		f"""
		SELECT DISTINCT v.attribute_value
		FROM `tabItem Variant Attribute` v
		INNER JOIN `tabItem` i ON i.name = v.parent
		WHERE i.variant_of = 'F'
			AND i.disabled = 0
			AND v.attribute = %(attribute)s
			AND v.attribute_value LIKE %(txt)s
			{" ".join(conditions)}
		ORDER BY v.attribute_value
		LIMIT %(start)s, %(page_len)s
		""",
		values,
	)


def validate_finding_without_so_context(mp_context):
	"""A Without-SO plan raises PMOs that need a manufacturer to make their work order, so stop
	the submit before any PMO is made without one. Their department is the plan's own
	(ManufacturingPlan.set_department), not the Manufacturing Setting default."""
	if not mp_context.get("manufacturer"):
		frappe.throw(
			_("Set a default Manufacturer for your user before submitting this plan.")
		)


def get_manufacture_order_roles():
	"""{Select Manufacture Order option: roles allowed to pick it}, from the per-option role
	fields (MANUFACTURE_ORDER_ROLE_FIELDS) of the user's manufacturer's Manufacturing Setting.
	An option whose field is empty is absent from the map, i.e. closed to everyone."""
	manufacturer = frappe.defaults.get_user_default("manufacturer")
	if not manufacturer:
		return {}
	setting = frappe.db.get_value(
		"Manufacturing Setting", {"manufacturer": manufacturer}, "name"
	)
	if not setting:
		return {}

	option_by_field = {
		fieldname: option for option, fieldname in MANUFACTURE_ORDER_ROLE_FIELDS.items()
	}
	option_roles = {}
	for row in frappe.get_all(
		"Manufacture Order Role",
		filters={
			"parenttype": "Manufacturing Setting",
			"parent": setting,
			"parentfield": ["in", list(option_by_field)],
		},
		fields=["parentfield", "role"],
	):
		option_roles.setdefault(option_by_field[row.parentfield], set()).add(row.role)
	return option_roles


def get_manufacture_order_setup_gap():
	"""Why get_manufacture_order_roles() found no roles before reaching the role fields: the user
	has no Default Manufacturer, or that manufacturer has no Manufacturing Setting. None when
	both are in place, i.e. the roles themselves are what is missing."""
	manufacturer = frappe.defaults.get_user_default("manufacturer")
	if not manufacturer:
		return _(
			"Set a Default Manufacturer in Session Defaults (avatar menu) before choosing Select Manufacture Order."
		)
	if not frappe.db.exists("Manufacturing Setting", {"manufacturer": manufacturer}):
		return _("No Manufacturing Setting exists for Manufacturer {0}.").format(
			frappe.bold(manufacturer)
		)
	return None


@frappe.whitelist()
def get_allowed_manufacture_orders():
	"""The Select Manufacture Order options the session user may pick: those whose roles in
	Manufacturing Setting include one of the user's. Manufacturing Setting is readable by
	System Manager only, so the form asks here instead of reading the table."""
	option_roles = get_manufacture_order_roles()
	user_roles = set(frappe.get_roles())
	options = frappe.get_meta("Manufacturing Plan").get_options(
		"select_manufacture_order"
	)
	return [
		option
		for option in options.split("\n")
		if option and option_roles.get(option, set()) & user_roles
	]


@frappe.whitelist()
def get_user_department():
	"""Department of the session user's active Employee: where a Without-SO plan's orders start."""
	return frappe.db.get_value(
		"Employee", {"user_id": frappe.session.user, "status": "Active"}, "department"
	)


def get_mp_context():
	"""The user's manufacturer and its default department, read once per plan submit and
	shared by every PMO the plan raises."""
	manufacturer = frappe.defaults.get_user_default("manufacturer")
	finding_default_department = None
	if manufacturer:
		finding_default_department = frappe.db.get_value(
			"Manufacturing Setting",
			{"manufacturer": manufacturer},
			"default_department",
		)
	return {
		"manufacturer": manufacturer,
		"finding_default_department": finding_default_department,
	}


def fetch_doc_map(doctype, names, fields, key_field="name"):
	if not names:
		return {}

	data = frappe.get_all(
		doctype,
		filters={"name": ["in", list(names)]},
		fields=fields,
	)

	return {d[key_field]: d for d in data}


def create_manufacturing_order(doc, row, cache_data=None):
	"""Create one Parent Manufacturing Order per unit of the row. Returns the number created."""
	if cache_data is None:
		cache_data = {}

	cnt = int(row.manufacturing_order_qty / row.qty_per_manufacturing_order)

	if not cnt:
		return 0

	so_data_map = cache_data.get("so_data", {})
	mwo_data_map = cache_data.get("mwo_data", {})
	bom_data_map = cache_data.get("bom_data", {})
	customer_data_map = cache_data.get("customer_data", {})
	item_data_map = cache_data.get("item_data", {})
	attribute_value_set = cache_data.get("attribute_value_set", set())
	customer_diamond_grade_map = cache_data.get("customer_diamond_grade", {})
	ref_customer_map = cache_data.get("ref_customer", {})

	so_det = {}
	# Use plain dict copy instead of frappe._dict for memory/speed
	if row.sales_order and row.docname in so_data_map:
		so_det = so_data_map[row.docname].copy()
	elif row.mwo and row.mwo in mwo_data_map:
		so_det = mwo_data_map[row.mwo].copy()
	else:
		# Fallback
		doc_type, docname = (
			("Sales Order Item", row.docname)
			if row.sales_order
			else ("Manufacturing Work Order", row.mwo)
		)
		fields = ["metal_type", "metal_touch", "metal_colour"]
		if row.mwo:
			fields.append("master_bom")

		fetched_val = frappe.get_value(doc_type, docname, fields, as_dict=1)
		if fetched_val:
			so_det = fetched_val

	master_bom = None
	if doc.select_manufacture_order == "Manufacturing":
		master_bom = row.manufacturing_bom
	elif doc.select_manufacture_order == "Repair":
		master_bom = row.serial_id_bom

	if master_bom:
		# caching check
		bom_details = bom_data_map.get(master_bom)
		if not bom_details:
			bom_details = frappe.db.get_value(
				"BOM",
				master_bom,
				["metal_type_", "metal_colour", "metal_touch"],
				as_dict=1,
			)

		if bom_details:
			# Update dictionary values using subscript notation
			so_det["metal_type"] = bom_details.get("metal_type_") or so_det.get(
				"metal_type"
			)
			so_det["metal_colour"] = bom_details.get("metal_colour") or so_det.get(
				"metal_colour"
			)
			so_det["metal_touch"] = bom_details.get("metal_touch") or so_det.get(
				"metal_touch"
			)

	# The customer this row is actually graded against -- the ref customer the parent chain
	# resolved, else the ordering customer. Resolved BEFORE the internal-customer gate below,
	# not inside it: the gate and the grade lookup have to describe the SAME customer. Reading
	# the flag off row.customer while grading the ref customer let an internal ordering customer
	# with an external ref customer skip the resolver entirely, and the PMO -- which resolves
	# through ref_customer -- then produced a grade the plan never did. That is precisely the
	# plan/PMO disagreement this resolver exists to remove.
	effective_customer = ref_customer_map.get(row.docname) or row.customer

	# Check for internal customer
	customer_info = customer_data_map.get(effective_customer)
	is_internal_customer = (
		customer_info.get("is_internal_customer")
		if customer_info
		else frappe.db.get_value("Customer", effective_customer, "is_internal_customer")
	)

	if row.diamond_quality and not is_internal_customer:
		# Same rule, same customer and same reading of the Yes/No flag as the PMO applies in
		# before_save. This used to be a second implementation that graded against row.customer
		# and fell back to diamond_grade_1, so a plan could throw on a row the PMO would have
		# resolved -- or hand it a grade the PMO then quietly replaced.
		is_customer_diamond = is_customer_diamond_flag(row.customer_diamond)
		grade_row = customer_diamond_grade_map.get(
			(effective_customer, row.diamond_quality)
		)

		if grade_row:
			grades = [grade_row.get(f) for f in GRADE_FIELDS]
			# attribute_value_set is the prefetched set of Attribute Values flagged
			# is_customer_diamond_quality, so passing it keeps this per-row and query-free.
			diamond_grade = pick_diamond_grade(
				grades,
				is_customer_diamond,
				flags={g: g in attribute_value_set for g in grades if g},
			)
		else:
			# Same fallback shape as the maps above: the caller may not have passed cache_data,
			# and the ref customer resolved here may not have been in the prefetch either.
			diamond_grade = resolve_diamond_grade(
				effective_customer, row.diamond_quality, is_customer_diamond
			)

		so_det["diamond_grade"] = diamond_grade

		has_batch_no = False
		item_info = item_data_map.get(row.item_code)
		if item_info:
			has_batch_no = item_info.get("has_batch_no")
		else:
			has_batch_no = frappe.db.get_value("Item", row.item_code, "has_batch_no")

		if not so_det.get("diamond_grade") and not has_batch_no:
			# Names the customer actually consulted -- with a Ref Customer in play that is not
			# row.customer, and pointing at the ordering customer sends people to the wrong master.
			frappe.throw(
				_("Diamond Grade is not mentioned in customer {0}").format(
					effective_customer
				)
			)

	mp_context = cache_data.get("mp_context") if cache_data else None
	for i in range(0, cnt):
		make_manufacturing_order(
			doc,
			row,
			master_bom=master_bom,
			so_det=so_det,
			mp_context=mp_context,
		)

	return cnt


def create_subcontracting_order(doc):
	make_subcontracting_order(doc)


@frappe.whitelist()
def get_cad_eligible_items(manufacturing_plan):
	"""Item codes in this plan whose earliest Parent Manufacturing Order has no CAD/CAM MWO yet."""
	item_codes = frappe.db.sql(
		"""
		SELECT DISTINCT item_code
		FROM `tabManufacturing Plan Table`
		WHERE parent = %s AND item_code IS NOT NULL AND item_code != ''
		""",
		(manufacturing_plan,),
	)

	eligible = []
	for (item_code,) in item_codes:
		pmo = frappe.db.get_value(
			"Parent Manufacturing Order",
			{"manufacturing_plan": manufacturing_plan, "item_code": item_code},
			"name",
			order_by="creation asc",
		)
		if not pmo:
			continue
		if frappe.db.get_value(
			"Manufacturing Work Order", {"manufacturing_order": pmo, "for_cad_cam": 1}
		):
			continue
		eligible.append(item_code)
	return eligible


@frappe.whitelist()
def create_cad_mwo(manufacturing_plan, item_code, reason=None):
	"""Create a CAD/CAM Manufacturing Work Order for an item in this plan.

	Attaches to the earliest Parent Manufacturing Order for (manufacturing_plan, item_code),
	since CAD/CAM design work happens once per item, not once per unit.
	"""
	pmo = frappe.db.get_value(
		"Parent Manufacturing Order",
		{"manufacturing_plan": manufacturing_plan, "item_code": item_code},
		"name",
		order_by="creation asc",
	)
	if not pmo:
		frappe.throw(
			_(
				"No Parent Manufacturing Order found for Item {0} in Manufacturing Plan {1}"
			).format(item_code, manufacturing_plan)
		)
	return create_mwo(pmo, None, reason)


@frappe.whitelist()
def create_cad_mwo_bulk(manufacturing_plan, item_codes, reason=None):
	"""Create CAD/CAM Manufacturing Work Orders for multiple items in this plan.

	Each item is committed as soon as it succeeds, so one item lacking a Parent
	Manufacturing Order doesn't roll back the items already created before it.
	"""
	if isinstance(item_codes, str):
		item_codes = json.loads(item_codes)

	failed = []
	for item_code in item_codes:
		try:
			create_cad_mwo(manufacturing_plan, item_code, reason)
			frappe.db.commit()
		except Exception:
			frappe.db.rollback()
			frappe.log_error(title="CAD MWO bulk creation failed")
			failed.append(item_code)

	if failed:
		frappe.msgprint(
			_("Could not create CAD MWO for: {0}").format(", ".join(failed)),
			indicator="red",
		)


def get_job_work_rate(so_item):
	"""Subcontracting Income rate for one job-work row, from the supplier price list.

	The supplier is the one on the Purchase Order the row came from (KGGK as Gurukrupa's
	supplier), and the price is that supplier's Supplier Services Price for the design's
	Item Subcategory -- the same price list Gurukrupa buys the service at. A missing price
	stops the Manufacturing Plan instead of submitting a zero-rate Sales Order.
	"""
	supplier = frappe.db.get_value("Purchase Order", so_item.po_no, "supplier")
	item_subcategory = frappe.db.get_value(
		"Item", so_item.item_code, "item_subcategory"
	)
	rate = None
	if supplier and item_subcategory:
		rate = frappe.db.sql(
			"""
			SELECT child.supplier_fg_purchase_rate
			FROM `tabSupplier Services Price` parent
			JOIN `tabSupplier Services Price Item Subcategory` child
				ON child.parent = parent.name
			WHERE parent.supplier = %s AND child.sub_category = %s
			ORDER BY parent.modified DESC
			LIMIT 1
			""",
			(supplier, item_subcategory),
		)
	rate = flt(rate[0][0]) if rate else 0
	if not rate:
		frappe.throw(
			_(
				"Set Supplier FG Purchase Rate for Item Subcategory {0} in the Supplier Services "
				"Price of supplier {1} (Purchase Order {2}, design {3})."
			).format(
				frappe.bold(item_subcategory or _("(none on the Item)")),
				frappe.bold(supplier or "-"),
				so_item.po_no,
				so_item.item_code,
			),
			title=_("Job work rate missing"),
		)
	return rate
