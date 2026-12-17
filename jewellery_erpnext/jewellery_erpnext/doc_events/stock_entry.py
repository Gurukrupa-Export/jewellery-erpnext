import copy
import itertools
import json
from datetime import datetime

import frappe
from erpnext.stock.doctype.batch.batch import get_batch_qty
from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import (
	get_available_qty_to_reserve,
	get_sre_reserved_qty_for_voucher_detail_no,
)
from frappe import _, scrub
from frappe.model.mapper import get_mapped_doc
from frappe.query_builder.functions import Sum
from frappe.utils import cint, cstr, flt

# from jewellery_erpnext.jewellery_erpnext.customization.stock_entry.doc_events.se_utils import (
# 	create_repack_for_subcontracting,
# )
from jewellery_erpnext.jewellery_erpnext.customization.utils.metal_utils import (
	get_purity_percentage,
)
from jewellery_erpnext.jewellery_erpnext.customization.utils.row_ownership import (
	validate_loss_ownership_carried,
)
from jewellery_erpnext.jewellery_erpnext.customization.utils.serial_ownership import (
	stamp_serial_row_ownership,
)
from jewellery_erpnext.jewellery_erpnext.customization.utils.zero_valuation import (
	should_allow_zero_valuation,
)
from jewellery_erpnext.jewellery_erpnext.doc_events import supplier_metal_limit
from jewellery_erpnext.jewellery_erpnext.doc_events.mwo_mop_link import (
	bold,
	mop_owners,
	no_owner_problem,
	report,
	row_problem,
	same,
)
from jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log import (
	create_mop_log_for_stock_transfer_to_mo as create_mop_log,
)
from jewellery_erpnext.jewellery_erpnext.lock_order import (
	_mints_new_name,
	lock_bins,
	lock_bins_for_rows,
	lock_items,
	preallocate_series_for_docs,
	sorted_stock_rows,
)
from jewellery_erpnext.permissions import require_doc_perm, require_doctype_perm
from jewellery_erpnext.utils import (
	_get_item_from_attribute,
	bulk_map,
	get_variant_of_item,
	group_aggregate_with_concat,
)

MANUFACTURER = frappe.defaults.get_user_default("manufacturer")

#: Stock Entry Types historically skipped by the ``custom_pure_qty`` computation below.
#: The exclusion is why customer metal carries ``pure_qty = 0`` -- the rows were never
#: reached, so the zeros are "never computed", not "computed as zero". Nothing is wrong with
#: the inputs: the 24KT item carries its Metal Purity attribute and Manufacturing Setting
#: resolves ``pure_gold_item``.
_PURE_QTY_LEGACY_EXCLUDED_TYPES = (
	"Customer Goods Transfer",
	"Customer Goods Issue",
	"Customer Goods Received",
)


def _pure_qty_excluded_types():
	"""Which Stock Entry Types skip the ``custom_pure_qty`` computation.

	When the Customer Gold flow is ON, the configured receipt type is removed from the
	exclusion list so customer receipts finally get a real pure quantity -- the balance
	calculation, PMO allocation and the per-serial split all read it, and a wrong zero would
	propagate into every one of them.

	Scoped deliberately: only the CONFIGURED receipt type is un-excluded, and only while the
	flag is on. Transfer and Issue keep their historical behaviour, because this project has
	not analysed them. Every site with the flag off -- which is every site today -- keeps
	exactly its previous behaviour.
	"""
	from jewellery_erpnext.customer_subcontracting.doctype.subcontracting_settings.subcontracting_settings import (
		get_customer_gold_settings,
		is_customer_gold_enabled,
	)

	if not is_customer_gold_enabled():
		return _PURE_QTY_LEGACY_EXCLUDED_TYPES

	configured_type = get_customer_gold_settings().get(
		"customer_goods_stock_entry_type"
	)
	if not configured_type:
		return _PURE_QTY_LEGACY_EXCLUDED_TYPES

	return tuple(t for t in _PURE_QTY_LEGACY_EXCLUDED_TYPES if t != configured_type)


def set_target_inventory_dimensions(self, method=None):
	"""Mirror every registered inventory dimension from a row's SOURCE field onto its TARGET field.

	ERPNext reads the INWARD leg's dimension off ``to_<source_fieldname>`` and the OUTWARD
	leg off ``<source_fieldname>`` -- erpnext/controllers/stock_controller.py:1186-1195,
	where the inward branch ``continue``s and so skips every fallback. Nothing in this bench
	has ever written ``to_inventory_type`` (0 of 992,836 Stock Entry Detail rows on ``gk``),
	while the blanket default in ``before_validate`` below forces ``inventory_type`` to
	"Regular Stock" on every row. So every inward Stock Entry SLE carried a NULL Inventory
	Type and every outward twin carried "Regular Stock".

	That was harmless until ``StockLedgerEntry.validate_serial_no_inventory_dimension``
	(erpnext#58394, backported as #58419, landed here with erpnext 16.34.1) started
	comparing an outward serialized SLE against that serial's LAST INWARD SLE, rejecting
	the mismatch with ``Inventory Type: expected "Not Set", got "Regular Stock"``.

	MUST run at ``validate``, not ``before_validate``:

	* ``StockEntry.validate_warehouse()`` (erpnext stock_entry.py, called from
	  ``validate()``) is what fills ``d.t_warehouse`` from the header and NULLs it on
	  Material Issue and Manufacture-consume rows. A ``t_warehouse``-gated mirror running
	  earlier is wrong in both directions.
	* ``customer_gold_receipt.validate_customer_gold_receipt`` is the LAST
	  ``before_validate`` hook (hooks.py) and unconditionally rewrites ``row.inventory_type``
	  to "Customer Goods". Mirroring beside the blanket default would freeze "Regular Stock"
	  into ``to_inventory_type`` and tag a customer's gold as company stock -- a worse
	  instance of the bug this fixes.

	The target NEVER diverges from the source, so this overwrites rather than falling back
	with ``or``. The Batch minted by this same row reads ``inventory_type``, not
	``to_inventory_type`` (customization/batch/doc_events/utils.py), so a divergent target
	would tag the inward SLE with a lane the batch it holds does not have. Every builder in
	this app expresses an ownership change as a separate consume row plus a separate produce
	row (metal_conversions.py, melting_loss.py, swap_metal.py), never as one row with two
	lanes -- there is no legitimate divergent value to preserve.

	Driven off the registered dimension list rather than a hardcoded fieldname because
	``Customer`` is a live second dimension on ``kg-gk`` and ``alfarsi`` (``gk`` has only
	``Inventory Type``) and ``to_customer`` has exactly the same never-written defect. The
	``has_field`` guard is load-bearing: ``to_customer`` exists on Stock Entry Detail only
	via the gke_customization fixture.

	NOTE: if the Inventory Dimension is ever set ``reqd = 1``,
	``StockController.validate_inventory_dimension_mandatory`` runs from inside
	``StockEntry.validate()`` -- i.e. BEFORE this hook -- and will demand
	``to_inventory_type``. Move the call into a ``CustomStockEntry.validate_warehouse``
	override (``super()`` first) at that point.
	"""
	from erpnext.stock.doctype.inventory_dimension.inventory_dimension import (
		get_document_wise_inventory_dimensions,
	)

	if self.docstatus > 1:
		return

	# @request_cache'd upstream, so this is one query per request no matter how many
	# Stock Entries a cascade saves.
	dimensions = get_document_wise_inventory_dimensions("Stock Entry Detail")
	if not dimensions:
		return

	meta = frappe.get_meta("Stock Entry Detail")
	pairs = []
	for dimension in dimensions:
		source = dimension.get("source_fieldname")
		# A dimension whose source already starts with "to_" is read for BOTH legs off the
		# same field (stock_controller.py:1189-1190) -- nothing to mirror.
		if not source or source.startswith("to_"):
			continue

		target = f"to_{source}"
		if meta.has_field(source) and meta.has_field(target):
			pairs.append((source, target))

	if not pairs:
		return

	for row in self.items:
		for source, target in pairs:
			# ``or None`` matters: rows already hold "" as well as NULL, and the validator
			# compares with ``!=``, so "" vs None would be a false mismatch.
			row.set(target, (row.get(source) or None) if row.t_warehouse else None)


def before_validate(self, method):
	validate_ir(self)
	validate_mop_is_current(self)
	if self.docstatus == 0:
		# FIFO batch allocation now runs automatically for every draft (incl.
		# brand-new / unsaved docs) — this replaces the old "Get FIFO Batches"
		# button. update_batches() is internally guarded (not self.auto_created)
		# and idempotent (rows whose batch_no is still valid are kept as-is), and
		# only db_update()s when the SE already exists, so it is safe on unsaved
		# inserts: get_fifo_batches' row.db_set is a no-op in-memory set while
		# self.name is None, and the rebuilt items persist on insert.
		# flags.throw_batch_error still controls throw-vs-msgprint inside
		# get_fifo_batches.
		self.update_batches()

	pure_item_purity = None

	dir_staus_data = frappe._dict()

	# has_batch_no is read once per row below; prefetch it for the (post-update_batches)
	# item table so this is one query instead of O(rows). Its only reader sits behind
	# ``not self.auto_created``, so skip the query entirely on auto-created SEs.
	has_batch_map = {}
	# One query, two purposes, and deliberately UNCONDITIONAL now.
	#
	# ``variant_of`` is needed on every save, including auto-created ones, because
	# ``row.custom_variant_of`` cannot be trusted: it is a ``fetch_from`` field with
	# ``allow_on_submit = 0``, and the framework's re-fetch
	# (``base_document.py:1063``) is guarded by
	# ``is_new() or not docstatus.is_submitted() or allow_on_submit``. ``_save`` runs
	# ``set_docstatus()`` BEFORE ``_validate_links()``, so on the SUBMIT transition the
	# child row is already docstatus 1 and the re-fetch is skipped -- while
	# ``frappe/desk/form/save.py`` has accepted the caller's full payload. ``read_only``
	# is a UI property only.
	#
	# Reproduced on a real document: forging ``custom_variant_of`` to another real
	# template (``D``, ``F``, ``G`` and ``ML`` all exist in production) skipped the
	# pure-quantity block entirely and a ``custom_pure_qty`` of 1 persisted on a 100 g
	# receipt. Link validation does not help -- it checks the target exists, not that the
	# value was re-derived.
	item_map = bulk_map(
		"Item", [row.item_code for row in self.items], ["has_batch_no", "variant_of"]
	)
	has_batch_map = item_map

	# Same reason as has_batch_map above: this reads Subcontracting Settings, and the
	# answer cannot change part-way through one document. Called from inside the loop it
	# ran once per M/F row -- 26k times on a consolidated EOD entry -- for a value that is
	# constant across the whole save.
	pure_qty_excluded_types = _pure_qty_excluded_types()

	for row in self.items:
		if (
			not self.auto_created
			and row.s_warehouse
			and not row.batch_no
			and not row.serial_no
			and (has_batch_map.get(row.item_code) or {}).get("has_batch_no")
		):
			# Allocation (update_batches) already ran above; a batch-tracked source
			# row still without a batch means there is genuinely no stock to draw
			# from. Non-batch-tracked source items are exempt.
			frappe.throw(
				_("No stock available to allocate a batch for {0} in {1}").format(
					row.item_code, row.s_warehouse
				)
			)

		if not self.auto_created and row.manufacturing_operation:
			if not dir_staus_data.get(row.manufacturing_operation):
				dir_staus_data[row.manufacturing_operation] = frappe.db.get_value(
					"Manufacturing Operation",
					row.manufacturing_operation,
					"department_ir_status",
				)
			if dir_staus_data[row.manufacturing_operation] == "In-Transit":
				frappe.throw(
					_("Stock Entry not allowed for {0} in between transit").format(
						row.manufacturing_operation
					)
				)
		# Re-derive from the Item rather than trusting the posted row -- see item_map above.
		row.custom_variant_of = (item_map.get(row.item_code) or {}).get("variant_of")

		if (
			row.custom_variant_of in ["M", "F"]
			and self.stock_entry_type not in pure_qty_excluded_types
		):
			if not pure_item_purity:
				if self.stock_entry_type == "Material Transfer":
					manufacturer = None
					if self.to_main_slip:
						manufacturer = frappe.db.get_value(
							"Main Slip", self.to_main_slip, "manufacturer"
						)
					if self.main_slip:
						manufacturer = frappe.db.get_value(
							"Main Slip", self.main_slip, "manufacturer"
						)
					# Fallback so a Material Transfer SE with no Main Slip link (e.g. the Tree
					# Number Issue button) resolves a manufacturer instead of raising
					# UnboundLocalError.
					if not manufacturer:
						manufacturer = self.get("manufacturer") or MANUFACTURER
				elif self.manufacturing_order:
					manufacturer = frappe.db.get_value(
						"Parent Manufacturing Order",
						self.manufacturing_order,
						"manufacturer",
					)
				else:
					# Stock Entry.manufacturer is a custom field (gke_customization ships it
					# in fixtures/custom_field.json) and is therefore NOT guaranteed to be
					# installed: gk.site currently has no such Custom Field and no column,
					# only the Stock Entry Detail one. It is also set as a plain in-memory
					# attribute by callers that know it without persisting it (Refining
					# Entry carries its own onto the SEs it builds). Read it with .get() so
					# a Stock Entry that lacks the field falls back to the session default
					# instead of raising AttributeError mid-save.
					manufacturer = self.get("manufacturer") or MANUFACTURER

				pure_item = frappe.db.get_value(
					"Manufacturing Setting",
					{"manufacturer": manufacturer},
					"pure_gold_item",
				)

				# Manufacturing Setting is keyed by manufacturer, but the live records are
				# per-COMPANY (one row each, named after the company). A manufacturer that is
				# actually set -- on the document, or as a session default -- therefore
				# matches nothing, and this used to abort the save with a message telling the
				# user to set the very thing that broke it. Fall back to the company's own
				# setting, which is what the company-keyed lookup above did before it was
				# commented out.
				#
				# The fallback never GUESSES between manufacturers: it takes the company-wide
				# record (no manufacturer on it) when there is one, else the company's single
				# record. A company that genuinely keeps one setting per manufacturer keeps
				# throwing, because picking an arbitrary sibling there would silently cost the
				# metal off another manufacturer's pure_gold_item.
				if not pure_item and self.company:
					settings = frappe.get_all(
						"Manufacturing Setting",
						filters={"company": self.company},
						fields=["name", "manufacturer", "pure_gold_item"],
						order_by="name",
					)

					if len(settings) == 1:
						pure_item = settings[0].pure_gold_item
					else:
						company_wide = [s for s in settings if not s.manufacturer]
						if len(company_wide) == 1:
							pure_item = company_wide[0].pure_gold_item

				if not pure_item:
					frappe.throw(
						_(
							"Set Pure Gold Item in the Manufacturing Setting for manufacturer {0} or company {1}"
						).format(
							frappe.bold(manufacturer or _("(not set)")),
							frappe.bold(self.company),
						)
					)

				pure_item_purity = get_purity_percentage(pure_item)

			# get_purity_percentage is already @frappe.request_cache'd, so repeated
			# item codes across rows resolve from that cache — no local memo needed.
			item_purity = get_purity_percentage(row.item_code)

			if not item_purity:
				# Zero it rather than leaving whatever arrived: a client-supplied value
				# must never survive just because purity could not be resolved.
				row.custom_pure_qty = 0
				continue

			if pure_item_purity == item_purity:
				row.custom_pure_qty = row.qty

			else:
				row.custom_pure_qty = flt((item_purity * row.qty) / pure_item_purity, 3)

		# set default inventory type as regular stock for material receipt
		if (
			self.stock_entry_type == "Material Receipt"
			and not row.inventory_type
			and not row.batch_no
		):
			row.inventory_type = "Regular Stock"

	# Must run BEFORE the blanket default below, which is what erases the evidence.
	validate_loss_ownership_carried(self)

	# A serial row carries the lane its serial was last received in -- exactly what ERPNext's
	# serial inventory-dimension check compares the outward SLE against. Before the blanket
	# default, which would otherwise book a customer's finished piece as "Regular Stock".
	stamp_serial_row_ownership(self)

	# Ensure all items have a valid inventory_type to prevent None in Stock Ledger Entry
	for row in self.items:
		if not row.inventory_type:
			row.inventory_type = "Regular Stock"

	validate_pcs(self)
	if self.stock_entry_type == "Material Receive (WORK ORDER)":
		get_receive_work_order_batch(self)

	if self.purpose == "Material Transfer" and self.auto_created == 0:
		validate_metal_properties(self)
	else:
		allow_zero_valuation(self)


def validate_mop_is_current(self):
	"""Reject rows booked against a Manufacturing Operation the piece has already left.

	When an Employee / Department IR receives a MOP it marks it Finished, creates the
	next MOP and repoints ``Manufacturing Work Order.manufacturing_operation`` at it,
	carrying forward only the stock the old MOP held at that moment. Stock booked on the
	old MOP afterwards is stranded there: the next MOP never sees it, but the FG MWO's
	SNC initialisation sums qty_change across every MOP of the MWO and picks it up, so
	the serial-number source table disagrees with the piece's net weight
	(MAT-STE-48359: +0.02 g issued to MOP-2609-215WTE six seconds after its receive).

	Runs from before_validate, which also fires on submit, so a draft saved before the
	receive and submitted after it is caught. Scoped to user-created entries like the
	In-Transit guard in before_validate: EOD sync, SNC and the other cascades set
	auto_created.
	"""
	if self.auto_created:
		return

	mops = [
		row.manufacturing_operation
		for row in self.items
		if row.get("manufacturing_operation")
	]
	if not mops:
		return

	mop_map = bulk_map(
		"Manufacturing Operation", mops, ["status", "manufacturing_work_order"]
	)
	mwo_map = bulk_map(
		"Manufacturing Work Order",
		[mop.manufacturing_work_order for mop in mop_map.values()],
		["manufacturing_operation"],
	)

	for row in self.items:
		mop = mop_map.get(row.get("manufacturing_operation"))
		if not mop:
			continue

		current = (mwo_map.get(mop.manufacturing_work_order) or {}).get(
			"manufacturing_operation"
		)
		superseded = current and current != row.manufacturing_operation
		if mop.status != "Finished" and not superseded:
			continue

		if superseded:
			frappe.throw(
				_(
					"Row #{0}: Manufacturing Operation {1} is no longer active; Manufacturing Work Order {2} has moved on to {3}. Stock booked on {1} will not carry forward, so create this Stock Entry against {3} instead."
				).format(
					row.idx,
					frappe.bold(row.manufacturing_operation),
					frappe.bold(mop.manufacturing_work_order),
					frappe.bold(current),
				),
				title=_("Manufacturing Operation Not Current"),
			)

		frappe.throw(
			_(
				"Row #{0}: Manufacturing Operation {1} is already Finished, so stock booked on it will not carry forward. Book it against the active operation of Manufacturing Work Order {2} instead."
			).format(
				row.idx,
				frappe.bold(row.manufacturing_operation),
				frappe.bold(mop.manufacturing_work_order),
			),
			title=_("Manufacturing Operation Not Current"),
		)


class WorkOrderDestinationError(frappe.ValidationError):
	"""A WORK ORDER transfer row puts material in a worker's warehouse its operation was not issued to."""


def validate_work_order_transfer_destination(self, method=None):
	"""Material reaches a worker's warehouse through a WORK ORDER transfer only once the operation is issued to them.

	The form routes the entry from the operation (``manufacturing_operation`` in
	public/js/doctype_js/stock_entry.js): a Not Started operation to its department's Manufacturing
	warehouse, a WIP one to its employee's. It sets the HEADER only, and ERPNext's validate_warehouse
	copies the header into a row only when the row is blank, so a row target edited by hand used to
	post as typed. MAT-STE-72835 sent 0.2 g into a casting karigar's main-slip warehouse for an
	operation nobody had been issued, with the header still on Waxing WO.

	A row whose target belongs to an employee or a subcontractor must therefore name an operation
	that is WIP for that same worker, and the target must be their Manufacturing warehouse -- where
	the Employee IR issue books the operation's stock (its MOP Logs) and where the form and the
	Material Request "Transfer to MOP" builder send it. Department and store targets are not this
	rule's concern: the Employee IR receive injection, for one, sends a still-WIP operation's metal to
	the department.

	A ``validate`` hook, so it sees the rows after update_batches rebuilt them and validate_warehouse
	filled the blank ones, and it runs again on submit and in the Submission Queue worker: a draft
	saved while the operation was issued is re-read against the operation as it is now.

	Not waived for ``auto_created``. The only waiver is ``flags.restores_withdrawn_stock``, which
	flags cannot carry in from a request (frappe's RESERVED_KEYWORDS). The SNC and Customer Gold
	settle builders set it: each puts an equal weight back into the warehouse its own Make Receive
	leg just drew from (MAT-STE-72278 -> 72279), which can be a worker's warehouse holding a stale
	reservation.
	"""
	if self.get("stock_entry_type") != "Material Transfer (WORK ORDER)":
		return
	if self.flags.get("restores_withdrawn_stock"):
		return

	rows = [row for row in self.get("items") or () if row.get("t_warehouse")]
	warehouses = _by_casefold(
		bulk_map(
			"Warehouse",
			[row.t_warehouse for row in rows],
			["employee", "subcontractor", "warehouse_type"],
		)
	)
	header_mop = cstr(self.get("manufacturing_operation")).strip()
	worker_rows = [
		(row, warehouse, cstr(row.get("manufacturing_operation")).strip() or header_mop)
		for row in rows
		if (warehouse := warehouses.get(cstr(row.t_warehouse).strip().casefold()))
		and (warehouse.employee or warehouse.subcontractor)
	]
	if not worker_rows:
		return

	mops = _by_casefold(
		bulk_map(
			"Manufacturing Operation",
			[mop_name for _row, _warehouse, mop_name in worker_rows],
			[
				"status",
				"employee",
				"subcontractor",
				"for_subcontracting",
				"department",
				"company",
			],
		)
	)

	routing = {}
	problems = []
	for row, warehouse, mop_name in worker_rows:
		mop = mops.get(mop_name.casefold())
		if mop and _issued_to(mop, warehouse):
			continue
		problems.append(_destination_problem(row, mop_name, mop, warehouse, routing))

	if problems:
		frappe.throw(
			"<br>".join(problems),
			title=_("Work Order Transfer Destination"),
			exc=WorkOrderDestinationError,
		)


def _by_casefold(mapping):
	"""``bulk_map`` keyed the way MariaDB compares names; row values are not always normalised."""
	return {cstr(name).casefold(): value for name, value in mapping.items()}


def _assignee(mop):
	"""Who ``mop`` is issued to: its employee, or its subcontractor on a subcontracted operation."""
	if mop.status != "WIP":
		return None
	return mop.employee or (mop.subcontractor if cint(mop.for_subcontracting) else None)


def _issued_to(mop, warehouse):
	if warehouse.warehouse_type != "Manufacturing":
		return False
	return same(_assignee(mop), warehouse.employee or warehouse.subcontractor)


def _destination_problem(row, mop_name, mop, warehouse, routing):
	owner = warehouse.employee or warehouse.subcontractor
	lead = _("Row #{0}: {1} is the warehouse of {2}").format(
		row.idx, bold(row.t_warehouse), bold(owner)
	)
	if not mop:
		missing = (
			_("Manufacturing Operation {0} does not exist").format(bold(mop_name))
			if mop_name
			else _("the row names no Manufacturing Operation")
		)
		return lead + _(
			", but {0}. Material goes to a worker's warehouse only for an operation issued to that worker."
		).format(missing)

	department_warehouse, assignee_warehouse = get_warehouse_details(mop, routing)
	assignee = _assignee(mop)
	if assignee:
		send_to = (
			bold(assignee_warehouse)
			if assignee_warehouse
			else _("the Manufacturing warehouse of {0}").format(bold(assignee))
		)
		if same(assignee, owner):
			return lead + _(
				", not their Manufacturing warehouse. Material for Manufacturing Operation {0} goes to {1}."
			).format(bold(mop_name), send_to)
		return lead + _(
			", but Manufacturing Operation {0} is issued to {1}. Send the material to {2}."
		).format(bold(mop_name), bold(assignee), send_to)
	if mop.status == "Not Started":
		send_to = (
			bold(department_warehouse)
			if department_warehouse
			else _("the Manufacturing warehouse of {0}").format(bold(mop.department))
		)
		return lead + _(
			", but Manufacturing Operation {0} is Not Started and has not been issued to anyone. Send the material to {1}, or issue the operation to {2} through an Employee IR first."
		).format(bold(mop_name), send_to, bold(owner))
	return lead + _(
		", but Manufacturing Operation {0} is {1}, not issued to {2}, so material cannot go to their warehouse."
	).format(bold(mop_name), bold(mop.status), bold(owner))


def validate_ir(self):
	if self.auto_created == 0:
		if self.stock_entry_type in [
			"Material Receive (WORK ORDER)",
			"Material Transfer (WORK ORDER)",
		]:
			if self.manufacturing_work_order:
				if self.manufacturing_work_order:
					dept_ir_mwo = frappe.get_all(
						"Department IR Operation",
						filters={
							"manufacturing_work_order": self.manufacturing_work_order,
							"docstatus": 0,
						},
						fields=["parent"],
					)

					if dept_ir_mwo:
						ir_names = ", ".join(
							f"'{row['parent']}'" for row in dept_ir_mwo
						)
						frappe.throw(
							f"{self.manufacturing_work_order} is already present in Draft :{ir_names} . Please submit or cancel them first."
						)

					emp_ir_mwo = frappe.get_all(
						"Employee IR Operation",
						filters={
							"manufacturing_work_order": self.manufacturing_work_order,
							"docstatus": 0,
						},
						fields=["parent"],
					)

					if emp_ir_mwo:
						ir_names = ", ".join(f"'{row['parent']}'" for row in emp_ir_mwo)
						frappe.throw(
							f"{self.manufacturing_work_order} is already present in Draft :{ir_names} . Please submit or cancel them first."
						)


def validate_pcs(self):
	# A single Material Request Item's qty can be split across several batch
	# rows (see get_fifo_batches). The MR Item's PCS is the authoritative total
	# for that item; it must be carried by exactly one row's worth of count so
	# the per-item PCS is not multiplied by the number of batches.
	#
	# Historically every row after the first was zeroed — but a batch row that
	# physically holds stock should never read 0 PCS. So each extra batch row
	# now defaults to 1, and the first row absorbs the deduction. The per-item
	# total is preserved: e.g. 71 split across two batches → 70 + 1 (not 71 + 0).
	#
	# The total is read from the MR Item (not the rows) so this stays idempotent
	# when re-run on already-split rows — e.g. the MOP Stock Entry is a copy of
	# the reserve Stock Entry and runs before_validate again.
	rows_by_mri = {}
	for row in self.items:
		if row.material_request_item:
			rows_by_mri.setdefault(row.material_request_item, []).append(row)

	for mri, rows in rows_by_mri.items():
		if len(rows) <= 1:
			continue
		total = cint(frappe.db.get_value("Material Request Item", mri, "pcs"))
		if total <= 0:
			# No authoritative total — leave the rows untouched.
			continue
		first, extras = rows[0], rows[1:]
		if total > len(extras):
			# Enough to keep at least 1 on every row.
			for r in extras:
				r.pcs = 1
			first.pcs = total - len(extras)
		else:
			# Not enough PCS to spread one-each; keep the whole count on the
			# first row (prior behaviour) rather than driving it below 1.
			for r in extras:
				r.pcs = 0
			first.pcs = total
	self.flags.ignore_mandatory = True


def get_receive_work_order_batch(self):
	batch_data = {}
	for entry in self.items:
		key = (entry.manufacturing_operation, entry.item_code)

		if entry.batch_no:
			batch_data[key] = entry.batch_no

		if not batch_data.get(key):
			batch_data[key] = frappe.db.get_value(
				"MOP Log",
				{
					"manufacturing_operation": entry.manufacturing_operation,
					"item_code": entry.item_code,
					"is_cancelled": 0,
				},
				"batch_no",
				order_by="flow_index desc, creation desc",
			)

		if entry.batch_no not in batch_data.get(key, []):
			entry.batch_no = batch_data[key]


# Warehouse fields are immutable once the entry is submitted -- the Stock Ledger Entries were
# already written against them, so a post-submit rewrite makes the document lie about where the
# stock physically went. erpnext ships these fields without ``allow_on_submit``, so frappe's own
# ``_validate_update_after_submit`` normally rejects the change -- but a site-level Property Setter
# silently unlocks them, and that is exactly how the ``gk`` site accumulated 700 submitted Stock
# Entries with rewritten target warehouses. Guard here instead: this runs regardless of the site's
# Property Setters, and regardless of which client posted the change (app JS, a DB-stored Client
# Script, or a stale browser tab still running an old bundle).
_PARENT_WAREHOUSE_FIELDS = ("from_warehouse", "to_warehouse")
_ROW_WAREHOUSE_FIELDS = ("s_warehouse", "t_warehouse")


def guard_warehouse_change(self, method=None):
	if self.flags.get("allow_warehouse_change_after_submit"):
		return

	db_values = frappe.db.get_value(
		"Stock Entry", self.name, list(_PARENT_WAREHOUSE_FIELDS), as_dict=True
	)
	if not db_values:
		return

	for fieldname in _PARENT_WAREHOUSE_FIELDS:
		_reject_warehouse_change(
			"Stock Entry", fieldname, db_values.get(fieldname), self.get(fieldname)
		)

	db_rows = {
		row.name: row
		for row in frappe.db.get_all(
			"Stock Entry Detail",
			filters={"parent": self.name, "parenttype": "Stock Entry"},
			fields=["name", *_ROW_WAREHOUSE_FIELDS],
		)
	}

	for row in self.get("items") or []:
		# A row that is not in the DB is a post-submit insert; the ``items`` table itself has no
		# allow_on_submit, so frappe's table-length check rejects that separately.
		db_row = db_rows.get(row.name)
		if not db_row:
			continue

		for fieldname in _ROW_WAREHOUSE_FIELDS:
			_reject_warehouse_change(
				"Stock Entry Detail",
				fieldname,
				db_row.get(fieldname),
				row.get(fieldname),
				idx=row.idx,
			)


def _reject_warehouse_change(doctype, fieldname, db_value, new_value, idx=None):
	# Normalise None and "" to the same empty value -- a no-op clear of an already-blank field
	# must not trip the guard.
	if (db_value or "") == (new_value or ""):
		return

	label = frappe.get_meta(doctype).get_label(fieldname) or fieldname
	prefix = _("Row #{0}: ").format(idx) if idx else ""

	frappe.throw(
		_(
			"{0}{1} cannot be changed after submission (from {2} to {3}). The stock ledger was"
			" already posted against the original warehouse. Reload the form and try again; if"
			" the change is genuinely intended, cancel and amend this Stock Entry."
		).format(
			prefix,
			frappe.bold(label),
			frappe.bold(db_value or _("(empty)")),
			frappe.bold(new_value or _("(empty)")),
		),
		frappe.UpdateAfterSubmitError,
		title=_("Cannot Update After Submit"),
	)


def on_update_after_submit(self, method):
	if (
		self.subcontracting
		and frappe.db.get_value("Subcontracting", self.subcontracting, "docstatus") == 0
	):
		frappe.get_doc("Subcontracting", self.subcontracting).submit()


def validate_main_slip_warehouse(doc):
	for row in doc.items:
		main_slip = row.main_slip or row.to_main_slip
		if not main_slip:
			return
		warehouse = frappe.db.get_value("Main Slip", main_slip, "warehouse")

		if doc.auto_created == 0:
			warehouse = frappe.db.get_value(
				"Main Slip", main_slip, "raw_material_warehouse"
			)

		if (row.main_slip and row.s_warehouse != warehouse) or (
			row.to_main_slip and row.t_warehouse != warehouse
		):
			frappe.throw(
				_("Selected warehouse does not belongs to main slip {0}").format(
					main_slip
				)
			)


def validate_metal_properties(doc):
	mwo_wise_data = frappe._dict()
	msl_wise_data = frappe._dict()
	item_data = frappe._dict()
	operation_data = frappe._dict()
	msl_mop_dict = frappe._dict()
	if doc.manufacturing_work_order:
		mwo_wise_data[doc.manufacturing_work_order] = frappe.db.get_value(
			"Manufacturing Work Order",
			doc.manufacturing_work_order,
			[
				"metal_type",
				"metal_touch",
				"metal_purity",
				"metal_colour",
				"multicolour",
				"allowed_colours",
			],
			as_dict=1,
		)

	for row in doc.items:
		# allow_zero_valuation Start -- same rule as allow_zero_valuation(); see utils/zero_valuation
		if should_allow_zero_valuation(row, doc):
			row.allow_zero_valuation_rate = 1
		# allow_zero_valuation End

		main_slip = row.main_slip or row.to_main_slip

		if not (
			row.custom_manufacturing_work_order or main_slip
		) or row.custom_variant_of not in [
			"M",
			"F",
		]:
			continue

		if row.custom_manufacturing_work_order and not mwo_wise_data.get(
			row.custom_manufacturing_work_order
		):
			mwo_wise_data[row.custom_manufacturing_work_order] = frappe.db.get_value(
				"Manufacturing Work Order",
				row.custom_manufacturing_work_order,
				[
					"metal_type",
					"metal_touch",
					"metal_purity",
					"metal_colour",
					"multicolour",
					"allowed_colours",
				],
				as_dict=1,
			)

		if main_slip and not msl_wise_data.get(main_slip):
			msl_wise_data[main_slip] = frappe.db.get_value(
				"Main Slip",
				main_slip,
				[
					"metal_type",
					"metal_touch",
					"metal_purity",
					"metal_colour",
					"check_color",
					"for_subcontracting",
					"multicolour",
					"allowed_colours",
					"raw_material_warehouse",
				],
				as_dict=1,
			)

		if not item_data.get(row.item_code):
			attribute_det = frappe.db.get_values(
				"Item Variant Attribute",
				{
					"parent": row.item_code,
					"attribute": [
						"in",
						["Metal Type", "Metal Touch", "Metal Purity", "Metal Colour"],
					],
				},
				["attribute", "attribute_value"],
				as_dict=1,
			)

			item_data[row.item_code] = frappe._dict(
				{scrub(row.attribute): row.attribute_value for row in attribute_det}
			)
			item_data[row.item_code]["mwo"] = (
				[row.custom_manufacturing_work_order]
				if row.custom_manufacturing_work_order
				else []
			)
			key = row.manufacturing_operation or main_slip
			item_data[row.item_code]["mop"] = [key] if key else []
			item_data[row.item_code]["variant"] = row.custom_variant_of
			# Fold the two Item reads for this row (also read as custom_ignore_work_order
			# in the mwo colour check below) into a single fetch.
			itm = (
				frappe.db.get_value(
					"Item",
					row.item_code,
					["custom_is_manufacturing_item", "custom_ignore_work_order"],
					as_dict=True,
				)
				or {}
			)
			item_data[row.item_code]["ignore_touch_and_purity"] = itm.get(
				"custom_is_manufacturing_item"
			)
			item_data[row.item_code]["ignore_work_order"] = itm.get(
				"custom_ignore_work_order"
			)
		else:
			if (
				row.custom_manufacturing_work_order
				and row.custom_manufacturing_work_order
				not in item_data[row.item_code]["mwo"]
			):
				item_data[row.item_code]["mwo"].append(
					row.custom_manufacturing_work_order
				)

			key = row.manufacturing_operation or main_slip
			if key and key not in item_data[row.item_code]["mop"]:
				item_data[row.item_code]["mop"].append(key)

		msl_mop_dict.update({row.manufacturing_operation: main_slip})

		if row.manufacturing_operation and not operation_data.get(
			row.manufacturing_operation
		):
			operation = frappe.db.get_value(
				"Manufacturing Operation", row.manufacturing_operation, "operation"
			)
			if operation:
				operation_data[row.manufacturing_operation] = frappe.db.get_value(
					"Department Operation",
					operation,
					[
						"check_purity_in_main_slip as check_purity",
						"check_touch_in_main_slip as check_touch",
						"check_colour_in_main_slip as check_colour",
					],
					as_dict=True,
				)

	manufacturer = MANUFACTURER or doc.manufacturer
	company_validations = (
		frappe.db.get_value(
			"Manufacturing Setting",
			{"manufacturer": manufacturer},
			["check_purity", "check_colour", "check_touch"],
			as_dict=True,
		)
		or {}
	)
	if (
		(not company_validations.get("check_purity"))
		or (not company_validations.get("check_colour"))
		or (not company_validations.get("check_touch"))
	):
		frappe.throw(
			_(
				"Please set all validation options in Manufacturing Settings for manufacturer {0}"
			).format(manufacturer)
		)

	mwo_erros = {}
	msl_erros = {}

	for item in item_data:
		for mwo in item_data[item]["mwo"]:
			mwo_data = mwo_wise_data.get(mwo)
			mwo_erros.setdefault(mwo, [])

			if mwo_data.metal_type != item_data[item].metal_type:
				frappe.throw(
					_(
						"Only {0} Metal type allowed in Manufacturing Work Order {1}"
					).format(mwo_data.metal_type, mwo)
				)

			if (
				company_validations.get("check_touch")
				and not item_data[item].ignore_touch_and_purity
				and (
					company_validations.get("check_touch")
					in ["Both", item_data[item].variant]
				)
				and mwo_data.metal_touch != item_data[item].metal_touch
			):
				mwo_erros[mwo].append("Metal Touch")

			if (
				company_validations.get("check_purity")
				and not item_data[item].ignore_touch_and_purity
				and (
					company_validations.get("check_purity")
					in ["Both", item_data[item].variant]
				)
				and mwo_data.metal_purity != item_data[item].metal_purity
			):
				mwo_erros[mwo].append("Metal Purity")

			if (
				company_validations.get("check_colour")
				and (
					company_validations.get("check_colour")
					in ["Both", item_data[item].variant]
				)
				and mwo_data.metal_colour.lower()
				!= item_data[item].metal_colour.lower()
				and item_data[item]["ignore_work_order"] == 0
			):
				mwo_erros[mwo].append("Metal Colour")

		for mop in item_data[item]["mop"]:
			if msl_wise_data.get(mop):
				msl = mop
				msl_data = msl_wise_data.get(mop)
			else:
				msl = msl_mop_dict.get(mop)
				if not msl:
					continue
				msl_data = msl_wise_data.get(msl)
			if not msl_data.get("for_subcontracting"):
				msl_erros.setdefault(msl, [])

				if msl_data.metal_colour:
					if (
						company_validations.get("check_touch")
						and not item_data[item].ignore_touch_and_purity
					):
						if msl_data.metal_touch != item_data[item].metal_touch:
							msl_erros[msl].append("Metal Touch")
					if (
						company_validations.get("check_purity")
						and not item_data[item].ignore_touch_and_purity
					):
						if msl_data.metal_purity != item_data[item].metal_purity:
							msl_erros[msl].append("Metal Purity")
					if company_validations.get("check_colour"):
						if (
							msl_data.metal_colour.lower()
							!= item_data[item].metal_colour.lower()
							and msl_data.check_color
						):
							msl_erros[msl].append("Metal Colour")

			if msl_data.allowed_colours:
				if msl_data.multicolour == 1:
					allowed_colors = "".join(
						sorted([color.upper() for color in msl_data.allowed_colours])
					)
					colour_code = {"P": "Pink", "Y": "Yellow", "W": "White"}
					color_matched = False
					for char in allowed_colors:
						if char not in colour_code:
							frappe.throw(
								_(
									"Invalid color code <b>{0}</b> in MSL: <b>{1}</b>"
								).format(char, msl)
							)
						if (
							msl_data.check_color
							and colour_code[char] == item_data[item].metal_colour
						):
							color_matched = True
							break

					if msl_data.check_color and not color_matched:
						frappe.throw(
							f"Metal properties in MSL: <b>{msl}</b> do not match the Item. </br><b>Metal Properties are: (MT:{msl_data.metal_type}, MTC:{msl_data.metal_touch}, MP:{msl_data.metal_purity}, MC:{allowed_colors})</b>"
						)

	all_error_msg = []

	for row in mwo_erros:
		combine_components = ", ".join(set(mwo_erros[row]))
		if combine_components:
			all_error_msg.append(
				"{0} do not match with the selected Manufacturing Work Order : {1}".format(
					combine_components, row
				)
			)

	for row in msl_erros:
		combine_components = ", ".join(set(msl_erros[row]))
		if combine_components:
			all_error_msg.append(
				"{0} do not match with the selected Main Slip : {1}".format(
					combine_components, row
				)
			)

	combined_error_msg = "<br>".join(all_error_msg)
	if combined_error_msg:
		frappe.throw(_("{0}").format(combined_error_msg))


def warn_pcs_differs_from_last_receive(self, method=None):
	"""Warn (never block) when a WORK ORDER transfer sends stones back in with a
	different count from the Make Receive that just took the same carats out.

	MOP-2612-HST9J8: MAT-STE-112050 took 0.582 ct of D-NT-RO-4-+7.5-8 / I173P
	back as 23 pcs, and MAT-STE-112051, one minute later, sent the same 0.582 ct
	in as 18. Nothing said so, and the work order's pcs count stayed 5 short
	until Make Receive refused the real 23. Transfers are not blocked on pcs
	(10 Dec decision: users correct counts on the transfer back), so this only
	shows the earlier count next to the new one.
	"""
	if self.get("stock_entry_type") != "Material Transfer (WORK ORDER)":
		return
	for row in self.get("items") or []:
		item_code = row.get("item_code") or ""
		work_order = row.get("custom_manufacturing_work_order") or self.get(
			"manufacturing_work_order"
		)
		if item_code[:1] not in ("D", "G") or not row.get("batch_no") or not work_order:
			continue
		last = frappe.db.sql(
			"""
			SELECT l.voucher_no, l.pcs_change
			FROM `tabMOP Log` l
			INNER JOIN `tabStock Entry` se ON se.name = l.voucher_no
			WHERE l.voucher_type = 'Stock Entry'
			  AND l.is_cancelled = 0
			  AND l.manufacturing_work_order = %(mwo)s
			  AND l.item_code = %(item)s
			  AND l.batch_no = %(batch)s
			  AND l.qty_change < 0
			  AND ABS(ABS(l.qty_change) - %(qty)s) <= 0.0005
			  AND se.docstatus = 1
			  AND se.stock_entry_type = 'Material Receive (WORK ORDER)'
			  AND se.name != %(name)s
			ORDER BY l.creation DESC
			LIMIT 1
			""",
			{
				"mwo": work_order,
				"item": item_code,
				"batch": row.batch_no,
				"qty": flt(row.get("qty")),
				"name": self.name or "",
			},
			as_dict=True,
		)
		if not last or not isinstance(last[0], dict):
			continue
		received_pcs = abs(cint(last[0].get("pcs_change")))
		sending_pcs = cint(row.get("pcs") or 0)
		if received_pcs != sending_pcs:
			frappe.msgprint(
				_(
					"Row {0} {1} batch {2}: {3} took this {4} ct back as {5} pcs; "
					"this transfer sends {6}. Check the count before you submit."
				).format(
					row.idx,
					item_code,
					row.batch_no,
					last[0].get("voucher_no"),
					# round(), not flt(x, 3): flt with a precision reads the rounding
					# method from System Settings, which a validate hook need not do.
					round(flt(row.get("qty")), 3),
					received_pcs,
					sending_pcs,
				),
				title=_("Pcs differ from the last receive"),
				indicator="orange",
			)


def validate_material_request_warehouses(self, method=None):
	"""A Stock Entry mapped from a Material Request does not own its warehouse routing.

	make_stock_entry's update_item copies the MR row's warehouses onto the Stock Entry
	row, and make_in_transit_stock_entry then re-points every t_warehouse at the target
	warehouse's transit warehouse. Either way the routing is the decision recorded on the
	Material Request, so a row that no longer agrees with it was edited afterwards.

	The in-transit form also locks the two grid columns
	(toggle_mr_transit_warehouse_lock in public/js/doctype_js/stock_entry.js); that lock
	is cosmetic, this is the enforcement, and it covers API and script writes too.

	Runs as a `validate` doc_event, so it sees the rows after update_batches has rebuilt
	them (a FIFO split keeps material_request_item and both warehouses on every split row)
	and after ERPNext's validate_warehouse has filled or nulled blanks by purpose.
	"""
	if not self.get("custom_material_request_reference"):
		return

	rows = [
		row for row in self.items if row.material_request and row.material_request_item
	]
	if not rows:
		return

	mr_items = bulk_map(
		"Material Request Item",
		[row.material_request_item for row in rows],
		["parent", "warehouse", "from_warehouse"],
	)
	mr_types = bulk_map(
		"Material Request",
		[row.material_request for row in rows],
		["material_request_type"],
	)
	# Only the target side has a second accepted value, so the transit lookup is limited
	# to the expected targets this entry actually references.
	transit_map = bulk_map(
		"Warehouse",
		[
			(mr_items.get(row.material_request_item) or {}).get("warehouse")
			for row in rows
		],
		["default_in_transit_warehouse"],
	)

	for row in rows:
		# material_request / material_request_item are written by the mapper but are
		# API-writable, so they are treated as untrusted: a row whose provenance cannot be
		# resolved, or whose item belongs to some other request, must not reach the
		# warehouse comparison -- it would enforce routing taken from an unrelated
		# Material Request. Deliberately per row: "Get Items From -> Material Request" is
		# multi-select, so one entry may legitimately carry rows from several requests and
		# custom_material_request_reference keeps only the last of them.
		mr_item = mr_items.get(row.material_request_item)
		if not mr_item:
			frappe.throw(
				_(
					"Row #{0}: Material Request Item {1} no longer exists. Its Material Request link must be corrected before this entry can be saved."
				).format(row.idx, frappe.bold(row.material_request_item))
			)

		if mr_item.parent != row.material_request:
			frappe.throw(
				_(
					"Row #{0}: Material Request Item {1} belongs to Material Request {2}, but the row is linked to {3}."
				).format(
					row.idx,
					frappe.bold(row.material_request_item),
					frappe.bold(mr_item.parent),
					frappe.bold(row.material_request),
				)
			)

		# Mirrors update_item in doc_events/material_request.py, which decides which side
		# of the row it fills from the Material Request type.
		mr_type = (mr_types.get(row.material_request) or {}).get(
			"material_request_type"
		)
		if mr_type == "Material Issue":
			expected_source, expected_target = mr_item.warehouse, None
		elif mr_type == "Customer Provided":
			expected_source, expected_target = None, mr_item.warehouse
		else:
			expected_source, expected_target = mr_item.from_warehouse, mr_item.warehouse

		# Neither a blank expectation nor a blank row value is an assertion that the side
		# is wrong. validate_warehouse has already run (controller methods precede
		# doc_event handlers) and it nulls whichever side the purpose does not use --
		# a Material Transfer request received as Customer Goods Received legitimately
		# ends up with no s_warehouse. Where the purpose *does* need the side, that same
		# ERPNext check rejects a blank before this handler is reached.
		if expected_source and row.s_warehouse and row.s_warehouse != expected_source:
			_throw_warehouse_mismatch(
				row, _("Source Warehouse"), expected_source, row.s_warehouse
			)

		if (
			not expected_target
			or not row.t_warehouse
			or row.t_warehouse == expected_target
		):
			continue

		# The in-transit button routes through the target's transit warehouse rather than
		# the target itself, so both readings are "as per the Material Request".
		transit = (transit_map.get(expected_target) or {}).get(
			"default_in_transit_warehouse"
		)
		if transit and row.t_warehouse == transit:
			continue

		_throw_warehouse_mismatch(
			row,
			_("Target Warehouse"),
			" / ".join(w for w in (expected_target, transit) if w),
			row.t_warehouse,
		)


def _throw_warehouse_mismatch(row, label, expected, actual):
	frappe.throw(
		_("Row #{0}: {1} must be {2} as per Material Request {3}, not {4}").format(
			row.idx,
			label,
			frappe.bold(expected),
			frappe.bold(row.material_request),
			frappe.bold(actual or _("(blank)")),
		)
	)


# Multi-work-order by design: one Process Loss entry books the loss of every operation on an Employee IR
# in a single Repack, and its header work order is merely the FIRST loss row's
# (loss_stock_entry._build_combined_loss_se). The header says nothing about the other rows, so they are
# compared only with their own work order. It reserves nothing, so the reservation rule never applies.
_MULTI_WORK_ORDER_STOCK_ENTRY_TYPES = frozenset({"Process Loss"})


def validate_mwo_mop_consistency(self, method=None):
	"""Refuse an entry that pairs a Manufacturing Operation with a work order that does not own it.

	Three rules, one query for every operation on the entry (see ``doc_events/mwo_mop_link`` for why the
	operation, never the work order, is the anchor):

	1. Every row with an operation: the operation belongs to the row's ``custom_manufacturing_work_order``,
	   or to the header work order when the row carries none (except on a multi-work-order type).
	2. The header operation belongs to the header work order.
	3. An entry that reserves for a work order on submit (``creates_mwo_reservation``): every row's
	   operation belongs to the HEADER work order -- so it exists, and has a work order.
	   ``stock_reservation_entry_for_mwo`` keys every reservation, Sales Order line and MOP Log row of the
	   entry off the header, so a row of another work order is reserved under the wrong key -- the
	   reservation Make Receive Entry later hands to the wrong work order. ``Stock Entry
	   Detail.manufacturing_operation`` is Small Text on production, so no link validation ever checked
	   that the operation exists.

	A blank work order on either side is not checked (the reservation path refuses a reserving entry
	without a header work order on its own), and an operation with no owner -- missing, or saved without
	a work order -- is left alone unless the entry reserves. Checked against the production data: the
	only stored entries these rules refuse are the few already known to be wrong; Process Loss entries
	pass with rows of many work orders.

	A ``validate`` hook, so it runs on save, on submit and in the Submission Queue worker, after
	``before_validate`` (``set_manufacturing_refs`` fills the header operation there, ``update_batches``
	rebuilds the rows). Warn mode (``mwo_mop_link_guard``) logs instead of raising.
	"""
	header_mwo = cstr(self.get("manufacturing_work_order")).strip()
	header_mop = cstr(self.get("manufacturing_operation")).strip()
	rows = [
		row
		for row in self.get("items") or ()
		if cstr(row.get("manufacturing_operation")).strip()
	]
	if not rows and not (header_mop and header_mwo):
		return

	owners = _owners_by_casefold(
		[header_mop, *(row.get("manufacturing_operation") for row in rows)]
	)

	header_problems = []
	if header_mop and header_mwo:
		owner = owners.get(header_mop.casefold())
		if owner and not same(owner, header_mwo):
			header_problems.append(
				_(
					"Operation {0} belongs to work order {1}, not {2}, the work order of this Stock Entry."
				).format(bold(header_mop), bold(owner), bold(header_mwo))
			)

	# A multi-work-order entry's rows are never compared with its header, by either rule.
	multi_mwo = self.get("stock_entry_type") in _MULTI_WORK_ORDER_STOCK_ENTRY_TYPES
	reserves = bool(rows) and not multi_mwo and creates_mwo_reservation(self)
	fallback_mwo = "" if multi_mwo else header_mwo
	row_problems = []
	off_header = False
	for row in rows:
		idx = row.get("idx") or "?"
		mop = cstr(row.get("manufacturing_operation")).strip()
		owner = owners.get(mop.casefold())
		if not owner:
			if reserves:
				# ``owners`` holds every EXISTING operation, with or without a work order, so the
				# message can tell a wrong name from an operation saved without a work order.
				row_problems.append(
					no_owner_problem(mop, mop.casefold() in owners, idx=idx)
				)
			continue

		expected = (
			cstr(row.get("custom_manufacturing_work_order")).strip() or fallback_mwo
		)
		if expected and not same(owner, expected):
			row_problems.append(row_problem(idx, mop, owner, expected))
		elif reserves and header_mwo and not same(owner, header_mwo):
			row_problems.append(row_problem(idx, mop, owner, header_mwo))
			off_header = True

	if off_header:
		# Said once, ahead of the rows: those rows are consistent with their own work order and are
		# refused only because this entry reserves everything under the header's.
		row_problems.insert(
			0,
			_(
				"This {0} entry reserves its stock for work order {1}, so every operation on it must "
				"belong to that work order."
			).format(bold(self.get("stock_entry_type")), bold(header_mwo)),
		)

	report(header_problems + row_problems, doc=self)


def _owners_by_casefold(mops):
	"""``mop_owners`` keyed case-insensitively.

	MariaDB matches names case-insensitively, so ``mop_owners`` can answer for a value whose case differs
	from the stored name; Small Text row values are never normalised by link validation.
	"""
	return {cstr(mop).casefold(): owner for mop, owner in mop_owners(mops).items()}


def on_cancel(self, method=None):
	update_manufacturing_operation(self, True)
	sync_mop_log_for_stock_entry(self, is_cancelled=True)
	release_material_request_links(self)


# The Material Request fields that record "this step was done by Stock Entry X". All but
# custom_mop_se (Data) are Link fields, which is what makes the request a back-link.
_MR_STEP_ENTRY_FIELDS = (
	"custom_reserve_se",
	"custom_transfer_se",
	"custom_department_transfer_se",
	"custom_mop_se",
)


def release_material_request_links(self):
	"""Let this entry cancel without its Material Request, and take it off the request.

	The request stamps its entries (_MR_STEP_ENTRY_FIELDS) while every entry's rows point
	back through material_request, so frappe's back-link check made each wait for the other
	to be cancelled first -- neither ever could, and the desk's "Cancel All" walked that loop
	into the request and every sibling entry. The request is ignored here, not in
	before_cancel: ERPNext's StockEntry.on_cancel assigns ignore_linked_doctypes outright,
	and check_no_back_links_exist reads it only after every on_cancel hook has run.

	A stamp naming this entry is cleared, since the step it records is undone. Only the
	submitted requests on this entry's own rows are touched: a draft is no back-link, and a
	request carrying a copied link (split work order, desk Duplicate) is not this entry's.
	"""
	self.ignore_linked_doctypes = (
		*(self.get("ignore_linked_doctypes") or ()),
		"Material Request",
	)

	requests = {row.material_request for row in self.items if row.material_request}
	if not requests:
		return

	for mr in frappe.get_all(
		"Material Request",
		filters={"name": ["in", sorted(requests)], "docstatus": 1},
		fields=["name", *_MR_STEP_ENTRY_FIELDS],
	):
		stamps = {f: None for f in _MR_STEP_ENTRY_FIELDS if mr.get(f) == self.name}
		if not stamps:
			continue
		if "custom_transfer_se" in stamps:
			stamps.update(custom_transfer_se_state=None, custom_transfer_se_error=None)
		# Not a save: validate_department_transfer_frozen refuses any normal update that
		# touches custom_department_transfer_se.
		frappe.db.set_value("Material Request", mr.name, stamps, update_modified=False)


# Stock Entry types whose already-saved drafts are submitted from the desk / Submission Queue
# with nothing later in the same transaction minting another Stock Entry name: no before_submit
# or on_submit hook of these types creates a Stock Entry (Phase 2 HS-06 audit, 15 Dec 2026; a
# traced 96-row Material Transfer (DEPARTMENT) submit runs exactly one MAT-STE- statement, the
# pre-lock itself). For them the shared MAT-STE- pre-lock guards nothing, yet it held the row
# every other Stock Entry mints from for the whole submit and closed a 1213 cycle with cascades
# (check_if_latest's gap lock after the draft vs. a cascade already holding MAT-STE-).
# Allowlist, not a blanket skip: a type is added only after its submit has been traced.
SKIP_SERIES_PRELOCK_FOR_NAMED_TYPES = frozenset(
	{
		"Material Transfer (DEPARTMENT)",
		"Material Transfer (WORK ORDER)",
	}
)


def _needs_series_prelock(doc):
	"""False only for an already-named Stock Entry of an allowlisted type.

	An unnamed doc still mints its name and keeps the pre-lock. A doc named in this same
	transaction already holds its counter row from insert, so skipping its re-entrant pre-lock
	changes nothing; a doc named in an earlier transaction never increments the counter again.
	"""
	allowlisted = doc.get("stock_entry_type") in SKIP_SERIES_PRELOCK_FOR_NAMED_TYPES
	return not allowlisted or _mints_new_name(doc)


def prelock_bins(self, method=None):
	"""RULE B (canonical lock order): before ERPNext posts SLEs / updates Bins, acquire a
	FOR UPDATE lock on every (item_code, warehouse) Bin this Stock Entry will touch, in
	sorted order. Concurrent SE submits then acquire shared Bins in the SAME sequence,
	which removes the reverse-order cycles that cause 1213 deadlocks. Applied to ALL Stock
	Entries (one place covers MR / repack / metal-conversion / main-slip injection / EOD /
	loss / SNC etc.). Additive — ERPNext locks these same Bins during posting anyway; this
	only fixes the acquisition order."""
	# EXPERIMENTAL (F-004, opt-in, OFF by default): canonical position 0 -- serialize
	# same-item submits so ERPNext core's cross-voucher repost locks can't deadlock. Broadest
	# scope, so acquired FIRST to avoid inverting against Series/Bin. Real throughput cost;
	# enable per site with site_config "serialize_stock_submit_by_item": 1 and A/B measure.
	if frappe.conf.get("serialize_stock_submit_by_item"):
		lock_items([r.item_code for r in self.items])
	# Canonical position 2: pin this SE's naming counter FOR UPDATE *before* any Bin lock,
	# so a transaction can never hold a Bin while waiting on the counter row another
	# transaction holds while waiting on that Bin.
	#
	# What this costs depends on whether naming is sharded, and the helper decides per doc:
	#   * NOT sharded — the SE falls back to the single shared MAT-STE- tabSeries row, which
	#     a nested SE minted by an on_submit cascade will also want. Pinned unconditionally,
	#     exactly as before, so the cascade can never take it after its Bin locks.
	#   * SHARDED — the SE names off its own per-(company x type) Document Naming Rule
	#     counter. By this point the doc is always already named (frappe runs set_new_name()
	#     inside insert() BEFORE run_before_save_methods(), and the update path never names),
	#     so it will not increment that counter again and nothing is pinned.
	# Pinning the shared row here for every submit is what made it the dominant 1213 source
	# in the Sep-2026 production Error Log; sharding is what actually removes the contention.
	#   * An already-named entry of an allowlisted type (SKIP_SERIES_PRELOCK_FOR_NAMED_TYPES)
	#     skips the series pre-lock even when not sharded: nothing in its submit mints a
	#     Stock Entry, so there is no nested getseries() for the pre-lock to cover. The Bin
	#     locks below are unchanged.
	if _needs_series_prelock(self):
		preallocate_series_for_docs(self)
	# Supplier metal limit (supplier_metal_limit.lock_supplier_limits, the hook before this one):
	# the limited suppliers' existing metal Bins join THIS sorted batch, so the limit check reads
	# them under lock without a second, out-of-order Bin acquisition (RULE B).
	supplier_pairs = (getattr(self, "flags", None) or {}).get(
		supplier_metal_limit.BIN_PAIRS_FLAG
	)
	if supplier_pairs:
		pairs = [
			(row.item_code, row.get(attr))
			for row in self.items
			for attr in ("s_warehouse", "t_warehouse")
		]
		self.flags[supplier_metal_limit.LOCKED_BINS_FLAG] = lock_bins(
			pairs + list(supplier_pairs)
		)
	else:
		lock_bins_for_rows(self.items, "s_warehouse", "t_warehouse")


def prelock_bins_on_cancel(self, method=None):
	"""Canonical Bin ordering on the CANCEL path (F-002 / F-012 fix).

	ERPNext's StockEntry.on_cancel reverses SLEs and re-acquires the same (item,
	warehouse) Bin rows, but in lazy row-iteration order -- no canonical sort -- so a
	cancel racing a concurrent conformant submit could take Bins in the opposite order
	and deadlock (1213). before_cancel previously carried only the EOD-lock validator,
	so nothing pre-ordered the cancel's Bins. Pin them up front, sorted, matching every
	other flow. No series pre-lock: a cancel mints no new document name. Additive --
	these are the same Bins core's update_stock_ledger() takes anyway, just earlier and
	in canonical order; lock_bins_for_rows skips any (item, warehouse) with no Bin."""
	lock_bins_for_rows(self.items, "s_warehouse", "t_warehouse")


def before_submit(self, method):
	# validation_for_stock_entry_submission(self)
	if self.stock_entry_type != "Manufacture":
		self.posting_time = frappe.utils.nowtime()

	# group_se_items_and_update_mop_items(self, method)


def onsubmit(self, method):
	validate_items(self)
	if creates_mwo_reservation(self):
		stock_reservation_entry_for_mwo(self)
		sync_mop_log_for_stock_entry(self)


def creates_mwo_reservation(self):
	"""True when this entry's ``on_submit`` reserves its rows for a work order.

	The one gate both ``onsubmit`` and ``validate_mwo_mop_consistency`` read, so the "every operation
	belongs to the header work order" rule applies to exactly the entries that reserve under the header.
	"""
	# Hard skip reservation logic for Product Certification Receive
	# (Fire Assy Service / XRF Services), regardless of reservation settings.
	pc_name = getattr(self, "product_certification", None)
	if pc_name:
		pc = frappe.db.get_value(
			"Product Certification",
			pc_name,
			["service_type", "type"],
			as_dict=True,
		)
		if (
			pc
			and pc.type == "Receive"
			and pc.service_type
			in [
				"Fire Assy Service",
				"XRF Services",
			]
		):
			return False

	# A producer that writes its own reservation and MOP Log rows (the Without-SO finding
	# repack) opts out here: the generic bridge would log its consumed rows as positive.
	flags = getattr(self, "flags", None)
	if isinstance(flags, dict) and flags.get("skip_mwo_reservation"):
		return False

	types_for_reservation = frappe.db.get_all(
		"Stock Entry Type To Reservation",
		filters={"parent": "MOP Settings"},
		pluck="stock_entry_type_to_reservation",
	)
	if self.stock_entry_type not in types_for_reservation:
		return False
	if self.stock_entry_type == "Repack" and (
		not (self.manufacturing_order and self.manufacturing_work_order)
	):
		return False
	return True


def sync_mop_log_for_stock_entry(self, is_cancelled=False):
	"""Bridge Stock Entry lines onto MOP Log so the virtual ledger sees diamond /
	gemstone / metal items moved by Material Request and other work-order transfers.

	Stock has already moved physically at this point, so rows are written with
	``is_synced=True`` to keep MOP EOD Sync from materializing a duplicate Stock
	Entry on top of the existing one. Idempotent on ``(voucher_no, row_name,
	manufacturing_operation)`` so the reservation path's existing writes and any
	resubmit / replay do not create duplicates.
	"""
	if is_cancelled:
		# Read this voucher's rows first (plain read; they were all written by its own submit,
		# and the cancel holds the Stock Entry) and flip them by primary key. A voucher-filtered
		# UPDATE has no index to use on production: it scanned and locked every MOP Log row of
		# the site until the cancel committed (lock_order RULE E) -- on every Stock Entry
		# cancel, including those an Employee / Department IR cancel makes after its
		# current-operation lock block.
		names = [
			r[0]
			for r in frappe.db.sql(
				"""
				SELECT name FROM `tabMOP Log`
				WHERE voucher_type = 'Stock Entry'
				  AND voucher_no = %s
				  AND is_cancelled = 0
				""",
				(self.name,),
			)
		]
		if names:
			frappe.db.sql(
				"""
				UPDATE `tabMOP Log`
				SET is_cancelled = 1
				WHERE name IN %(names)s
				  AND is_cancelled = 0
				""",
				{"names": sorted(names)},
			)
		return

	# Nothing to sync unless at least one row is MOP-bound; skip the snapshot query
	# entirely rather than scanning tabMOP Log for a voucher that cannot match.
	if not any(
		row.get("manufacturing_operation") and row.item_code for row in self.items
	):
		return

	# Prefetch the existing (row_name, manufacturing_operation) pairs for this voucher
	# in one query instead of a per-row exists() check. row.name is unique per row, so
	# a create_mop_log earlier in this loop can never satisfy a later row's check — the
	# pre-loop snapshot is equivalent to re-querying each iteration.
	existing_mop_logs = {
		(r.row_name, r.manufacturing_operation)
		for r in frappe.get_all(
			"MOP Log",
			filters={
				"voucher_type": "Stock Entry",
				"voucher_no": self.name,
				"is_cancelled": 0,
			},
			fields=["row_name", "manufacturing_operation"],
		)
	}
	for row in self.items:
		if not (row.get("manufacturing_operation") and row.item_code):
			continue
		if (row.name, row.manufacturing_operation) in existing_mop_logs:
			continue
		create_mop_log(self, row, is_synced=True)


SRE_PROVENANCE_FIELDS = (
	"from_voucher_type",
	"from_voucher_no",
	"from_voucher_detail_no",
)


def set_sre_provenance(sre, stock_entry, stock_entry_detail):
	"""Record the Stock Entry row a reservation was created from.

	``voucher_*`` on a manufacturing reservation points at the Sales Order -- that is what
	ERPNext reserves against -- so it is no route back to the Stock Entry Detail that
	actually moved the material. That row is the only carrier of ``pcs`` and
	``custom_sub_setting_type``, and Serial Number Creator needs both: a reservation, a
	Batch and a Serial and Batch Entry all lack them.

	No-op when there is no source row. The EOD heal paths rebuild a reservation from live
	batch stock and have nothing to point at; inventing a link there would be worse than
	the bounded (operation, item, batch) fallback Serial Number Creator falls back to.
	"""
	if not (stock_entry and stock_entry_detail):
		return
	sre.from_voucher_type = "Stock Entry"
	sre.from_voucher_no = stock_entry
	sre.from_voucher_detail_no = stock_entry_detail


def copy_sre_provenance(source, target):
	"""Carry the source-row link across a cancel-and-rebuild.

	Relocating a reservation -- PC/Tagging, the EOD sync, a partial Material Receive -- is
	not a new reservation, so it keeps the link it already had. Dropping it would strand
	every relocated reservation on the fallback.

	``source`` may be a Document or a plain dict, since the call sites have both.
	"""
	getter = (
		source.get
		if hasattr(source, "get")
		else lambda f, d=None: getattr(source, f, d)
	)
	for field in SRE_PROVENANCE_FIELDS:
		value = getter(field, None)
		if value is not None:
			setattr(target, field, value)


def reservation_voucher(mwo, sales_order, sales_order_item):
	"""``(voucher_type, voucher_no, voucher_detail_no)`` a Stock Reservation Entry for this
	Manufacturing Work Order is anchored to, given its Parent Manufacturing Order's Sales
	Order line.

	The Sales Order line, as always. A Finding Manufacturing - Without SO work order has no
	Sales Order, so it is anchored to the work order itself: ``Manufacturing Work Order`` is
	an allowed SRE voucher type (the ``voucher_type`` options Property Setter in
	``custom/stock_reservation_entry.json``), and ERPNext enforces a reservation by item /
	warehouse / batch whatever its voucher type, so the stock is protected the same way.
	Every app reader of these reservations filters by ``manufacturing_work_order`` /
	``manufacturing_operation``, not by voucher.

	Any other work order without a Sales Order keeps the old ``("Sales Order", None, None)``,
	so its callers throw or skip exactly as before. The flag is only read when there is no
	Sales Order, so a Sales Order work order costs no extra query.
	"""
	if not sales_order and frappe.db.get_value(
		"Manufacturing Work Order", mwo, "is_without_so"
	):
		return "Manufacturing Work Order", mwo, mwo
	return "Sales Order", sales_order, sales_order_item


def get_mwo_reservation_voucher(mwo):
	"""``reservation_voucher`` for a work order, reading its Sales Order line itself.
	``(None, None, None)`` when it has neither a Sales Order nor the Without-SO flag."""
	pmo = frappe.db.get_value("Manufacturing Work Order", mwo, "manufacturing_order")
	sales_order, sales_order_item = (
		frappe.db.get_value(
			"Parent Manufacturing Order", pmo, ["sales_order", "sales_order_item"]
		)
		if pmo
		else None
	) or (None, None)
	voucher = reservation_voucher(mwo, sales_order, sales_order_item)
	return voucher if voucher[1] else (None, None, None)


def stock_reservation_entry_for_mwo(self):
	# EIR injection: main_slip_inject.py stamps employee_ir on every auto-created
	# SE header. Such an entry lands metal beyond the Material Requests, so below it
	# lifts the Sales Order voucher-quantity cap instead of being capped by it. It does
	# NOT bypass the reservation gate: creates_mwo_reservation applies the MOP Settings
	# list to these entries like to any other.
	_eir_ref = getattr(self, "employee_ir", None)
	is_eir_injection = isinstance(_eir_ref, str) and bool(_eir_ref.strip())

	if not (self.manufacturing_order and self.manufacturing_work_order):
		frappe.throw(
			_(
				"Parent Manufacturing Order and Manufacturing Work Order is required to create Stock Reservation Entry"
			)
		)

	# Every reservation is keyed to the work order that OWNS its row's operation, never to the header
	# blindly (doc_events/mwo_mop_link.py): Make Receive Entry picks reservations by work order alone, so a
	# row of a sibling work order reserved under the header's key is later received into the wrong one.
	# On a consistent entry every owner IS the header work order and nothing below changes. A row whose
	# operation belongs elsewhere is refused here, before anything is locked or reserved; in warn mode it
	# is logged and its reservation keyed to the owner and the owner's Sales Order line.
	operation_owners = {}
	if self.stock_entry_type != "Material Receive (WORK ORDER)":
		reserve_rows = [r for r in self.items if r.get("t_warehouse")]
		operation_owners = _owners_by_casefold(
			r.get("manufacturing_operation") for r in reserve_rows
		)
		problems = []
		for r in reserve_rows:
			mop = cstr(r.get("manufacturing_operation")).strip()
			owner = operation_owners.get(mop.casefold())
			if (
				owner
				and not same(owner, self.manufacturing_work_order)
				and self.stock_entry_type not in _MULTI_WORK_ORDER_STOCK_ENTRY_TYPES
			):
				problems.append(
					row_problem(
						r.get("idx") or "?", mop, owner, self.manufacturing_work_order
					)
				)
		report(problems, doc=self)

	sales_order, sales_order_item, base_mr_voucher_qty = _mwo_reservation_so_line(
		self, self.manufacturing_order
	)
	so_lines = {
		self.manufacturing_order: (sales_order, sales_order_item, base_mr_voucher_qty)
	}

	# RULE B (canonical lock order): pre-lock every inbound Bin this reservation will
	# touch, in sorted (item_code, warehouse) order, so concurrent Stock Entry submits
	# acquire shared Bins in the same sequence — breaks 1213 reverse-order and
	# Series<->Bin deadlock cycles. Skipped for Material Receive (WORK ORDER), which
	# only writes MOP Logs and reserves nothing.
	if self.stock_entry_type != "Material Receive (WORK ORDER)":
		lock_bins_for_rows(
			[r for r in self.items if r.get("t_warehouse")], "t_warehouse"
		)
	# RULE A: iterate in canonical (item_code, warehouse, batch_no) order. A stable sort
	# keeps rows competing for the same key in their original relative order, so the
	# reserved quantity each row receives is unchanged.
	for row in sorted_stock_rows(self.items, warehouse_attr="t_warehouse"):
		if self.stock_entry_type == "Material Receive (WORK ORDER)":
			create_mop_log(self, row, is_synced=True)
			continue
		# Repack / issue rows only have s_warehouse; reserve against inbound stock only.
		if not row.get("t_warehouse"):
			continue
		has_batch_no, has_serial_no = frappe.get_cached_value(
			"Item", row.item_code, ["has_batch_no", "has_serial_no"]
		)
		# ERPNext's SRE before_submit (validate_with_allowed_qty) re-checks availability at the
		# WAREHOUSE ledger level (get_available_qty_to_reserve without batch_no -> get_stock_balance
		# / qty_after_transaction), NOT the batch bundle. That figure is the hard ceiling on what
		# this reservation may claim, so read it up front for every row.
		wh_available_qty = get_available_qty_to_reserve(row.item_code, row.t_warehouse)
		if has_batch_no and row.get("batch_no"):
			available_qty_to_reserve = get_available_qty_to_reserve(
				row.item_code, row.t_warehouse, batch_no=row.batch_no
			)
		else:
			available_qty_to_reserve = wh_available_qty
		qty_to_be_reserved = flt(min(flt(row.qty), available_qty_to_reserve))
		# A batch booked by this same transaction reads 0 until it settles (and Employee IR
		# extra-metal injections land stock whose availability lags the same way). Fall back to the
		# inbound line qty rather than refusing to reserve stock that demonstrably just landed.
		if qty_to_be_reserved <= 0 and flt(row.qty) > 0:
			qty_to_be_reserved = flt(row.qty)
		# Apply the ledger ceiling LAST, so neither the fallback above nor a precision-3 batch qty
		# can claim more than ERPNext's re-check will allow ("Cannot reserve more than Allowed
		# Qty"). A 0 ledger means "cannot tell yet", not "nothing there" -- it must not zero out a
		# reservation the fallback just rescued.
		if wh_available_qty > 0:
			qty_to_be_reserved = flt(min(qty_to_be_reserved, wh_available_qty))
		if qty_to_be_reserved <= 0:
			frappe.throw(
				_(
					"No available stock to reserve for Item {0} in Warehouse {1} in batch {2} available: {3}"
				).format(
					row.item_code,
					row.t_warehouse,
					row.batch_no,
					available_qty_to_reserve,
				)
			)

		# The work order this row is reserved for is its operation's owner, and the Sales Order line is
		# that work order's PMO's. On a consistent entry that is the header's and costs no extra read.
		row_mwo = (
			operation_owners.get(
				cstr(row.get("manufacturing_operation")).strip().casefold()
			)
			or self.manufacturing_work_order
		)
		row_pmo = self.manufacturing_order
		if not same(row_mwo, self.manufacturing_work_order):
			row_pmo = (
				frappe.get_cached_value(
					"Manufacturing Work Order", row_mwo, "manufacturing_order"
				)
				or self.manufacturing_order
			)
		if row_pmo not in so_lines:
			so_lines[row_pmo] = _mwo_reservation_so_line(self, row_pmo)
		sales_order, sales_order_item, base_mr_voucher_qty = so_lines[row_pmo]
		# The Sales Order line, or for a Without-SO work order the work order itself.
		voucher_type, voucher_no, voucher_detail_no = reservation_voucher(
			row_mwo, sales_order, sales_order_item
		)

		total_so_reserved = get_sre_reserved_qty_for_voucher_detail_no(
			row.item_code, voucher_type, voucher_no, voucher_detail_no
		)
		effective_voucher_qty = (
			flt(base_mr_voucher_qty) if base_mr_voucher_qty is not None else 0
		)
		if is_eir_injection:
			effective_voucher_qty = max(
				effective_voucher_qty,
				flt(total_so_reserved) + qty_to_be_reserved,
			)
		elif not effective_voucher_qty and base_mr_voucher_qty is None:
			effective_voucher_qty = flt(total_so_reserved) + qty_to_be_reserved

		new_stock_reservation_entries_mwo = frappe.new_doc("Stock Reservation Entry")
		new_stock_reservation_entries_mwo.voucher_type = voucher_type
		new_stock_reservation_entries_mwo.voucher_no = voucher_no
		new_stock_reservation_entries_mwo.item_code = row.item_code
		new_stock_reservation_entries_mwo.voucher_qty = effective_voucher_qty
		new_stock_reservation_entries_mwo.reserved_qty = qty_to_be_reserved
		new_stock_reservation_entries_mwo.company = self.company
		new_stock_reservation_entries_mwo.stock_uom = row.uom

		new_stock_reservation_entries_mwo.warehouse = row.t_warehouse
		new_stock_reservation_entries_mwo.manufacturing_work_order = row_mwo
		new_stock_reservation_entries_mwo.manufacturing_operation = (
			row.manufacturing_operation
		)
		new_stock_reservation_entries_mwo.voucher_detail_no = voucher_detail_no
		# The Stock Entry row this reservation was created from. ``voucher_*`` points at
		# the Sales Order (that is what ERPNext reserves against), so without these three
		# there is NO link back to the Stock Entry Detail — and that row is the only
		# carrier of custom_sub_setting_type, which Serial Number Creator needs. Standard
		# ERPNext fields, unused by this app until now. Every path that cancels and
		# recreates an SRE must carry them forward or the link is lost on the first
		# relocation; see _build_sre_from_context / _build_and_submit_mwo_sre /
		# _build_replacement_sre.
		set_sre_provenance(new_stock_reservation_entries_mwo, self.name, row.name)
		new_stock_reservation_entries_mwo.available_qty = max(
			available_qty_to_reserve, qty_to_be_reserved
		)
		new_stock_reservation_entries_mwo.has_batch_no = cint(has_batch_no)
		new_stock_reservation_entries_mwo.has_serial_no = cint(has_serial_no)
		if has_batch_no and row.get("batch_no"):
			new_stock_reservation_entries_mwo.reservation_based_on = "Serial and Batch"
			new_stock_reservation_entries_mwo.append(
				"sb_entries",
				{
					"batch_no": row.batch_no,
					"warehouse": row.t_warehouse,
					"qty": qty_to_be_reserved,
				},
			)
		else:
			new_stock_reservation_entries_mwo.reservation_based_on = "Qty"
		new_stock_reservation_entries_mwo.insert(ignore_links=1)
		new_stock_reservation_entries_mwo.submit()
		create_mop_log(self, row, is_synced=True)


def _mwo_reservation_so_line(self, pmo):
	"""``(sales_order, sales_order_item, base_mr_voucher_qty)`` for reservations under ``pmo``.

	The Sales Order line is the PMO's, and the voucher quantity that caps reservations on that line is the
	PMO's Material Request total plus the manufacturer's tolerance. Both are read from the same PMO, so a
	reservation keyed to another work order's PMO (warn mode only) is capped by that line, not the header's.
	"""
	sales_order, sales_order_item, manufacturer = frappe.get_cached_value(
		"Parent Manufacturing Order",
		pmo,
		["sales_order", "sales_order_item", "manufacturer"],
	)
	voucher_qty_row = frappe.db.sql(
		"""
        SELECT sum(custom_total_quantity) FROM `tabMaterial Request`
        WHERE manufacturing_order=%s AND docstatus!=2
        """,
		(pmo,),
	)
	base_mr_voucher_qty = None
	if voucher_qty_row and voucher_qty_row[0] and voucher_qty_row[0][0] is not None:
		base_mr_voucher_qty = flt(voucher_qty_row[0][0])
		addition_maximum_item__tolerance_percentage = frappe.db.get_value(
			"Manufacturing Setting",
			self.manufacturer or manufacturer,
			"addition_maximum_item__tolerance_percentage",
		)
		if addition_maximum_item__tolerance_percentage:
			base_mr_voucher_qty = base_mr_voucher_qty + (
				base_mr_voucher_qty
				* (flt(addition_maximum_item__tolerance_percentage) / 100)
			)
	return sales_order, sales_order_item, base_mr_voucher_qty


def validate_items(self):
	if self.stock_entry_type != "Broken / Loss":
		return
	bom_item_codes = set(
		frappe.get_all("BOM Item", filters={"parent": self.bom_no}, pluck="item_code")
	)
	for i in self.items:
		if i.get("item_code") not in bom_item_codes:
			return frappe.throw(
				f"Item {i.get('item_code')} Not Present In BOM {self.bom_no}"
			)


def allow_zero_valuation(self):
	# Customer-owned INPUT rows only: never a finished good or secondary row that ERPNext derives,
	# which would be zeroed on the next validate pass (F3). The authoritative enforcement is in
	# CustomStockEntry.set_basic_rate, because a repost never reaches this hook.
	for row in self.items:
		if should_allow_zero_valuation(row, self):
			row.allow_zero_valuation_rate = 1


def update_material_request_status(self):
	try:
		if self.purpose != "Material Transfer for Manufacture":
			return
		mr_doc = frappe.db.get_value(
			"Material Request", {"docstatus": 0, "job_card": self.job_card}, "name"
		)
		frappe.msgprint(mr_doc)
		if mr_doc:
			mr_doc = frappe.get_doc(
				"Material Request", {"docstatus": 0, "job_card": self.job_card}, "name"
			)
			mr_doc.per_ordered = 100
			mr_doc.status = "Transferred"
			mr_doc.save()
			mr_doc.submit()
	except Exception as e:
		frappe.logger("utils").exception(e)


def create_finished_bom(self):
	"""
	-> This function creates a Finieshed Goods BOM based on the items in a stock entry
	-> It separates the items into manufactured items, raw materials and scrap items
	-> Subtracts the scrap quantity from the raw materials quantity
	-> Sets the properties of the BOM document before saving it,
	                                and retrieves properties from the Work Order BOM and assigns them to the newly created BOM
	"""
	if self.stock_entry_type != "Manufacture":
		return
	bom_doc = frappe.new_doc("BOM")
	items_to_manufacture = []
	raw_materials = []
	scrap_item = []
	# Seperate Items Into Items To Manufacture, Raw Materials and Scrap Items
	for item in self.items:
		if not item.s_warehouse and item.t_warehouse:
			variant_of = frappe.db.get_value("Item", item.item_code, "variant_of")
			if not variant_of and item.item_code not in ["METAL LOSS", "FINDING LOSS"]:
				items_to_manufacture.append(item.item_code)
			else:
				scrap_item.append({"item_code": item.item_code, "qty": item.qty})
		else:
			raw_materials.append({"item_code": item.item_code, "qty": item.qty})

	# Subtract Scrap Quantity from actual quantity
	for scrap, rm in itertools.product(scrap_item, raw_materials):
		variant_of = get_variant_of_item(rm.get("item_code"))
		if scrap.get("item_code") == rm.get("item_code"):
			rm["qty"] = rm["qty"] - scrap["qty"]

	bom_doc.item = items_to_manufacture[0]
	# Loop-invariant (depends only on self.bom_no) — fetch once, not once per raw item.
	diamond_quality = frappe.db.get_value(
		"BOM Diamond Detail", {"parent": self.bom_no}, "quality"
	)
	for raw_item in raw_materials:
		qty = raw_item.get("qty") or 1
		# Set all the items into respective Child Tables For BOM rate Calculation
		updated_bom = set_item_details(
			raw_item.get("item_code"), bom_doc, qty, diamond_quality
		)
	bom_info = (
		frappe.db.get_value(
			"BOM",
			self.bom_no,
			["customer", "gold_rate_with_gst", "tag_no"],
			as_dict=True,
		)
		or {}
	)
	updated_bom.customer = bom_info.get("customer")
	updated_bom.gold_rate_with_gst = bom_info.get("gold_rate_with_gst")
	updated_bom.is_default = 0
	updated_bom.tag_no = bom_info.get("tag_no")
	updated_bom.bom_type = "Finished Goods"
	updated_bom.reference_doctype = "Work Order"
	updated_bom.save(ignore_permissions=True)


def set_item_details(item_code, bom_doc, qty, diamond_quality):
	"""
	-> This function takes in an item_code, a bom_doc, a quantity and diamond_quality as its inputs,
	-> It then adds the item attributes and details in the corresponding child table of BOM document.
	-> It returns the updated BOM document.
	"""
	variant_of = get_variant_of_item(item_code)
	item_doc = frappe.get_doc("Item", item_code)
	attr_dict = {"item_variant": item_code, "quantity": qty}
	for attr in item_doc.attributes:
		attr_doc = frappe.as_json(attr)
		attr_doc = json.loads(attr_doc)
		for key, val in attr_doc.items():
			if key == "attribute":
				attr_dict[attr_doc[key].replace(" ", "_").lower()] = attr_doc[
					"attribute_value"
				]
	# Determine child table name based on variant
	child_table_name = ""
	if variant_of == "M":
		child_table_name = "metal_detail"
	elif variant_of == "D":
		child_table_name = "diamond_detail"
		weight_per_pcs = frappe.db.get_value(
			"Attribute Value", attr_dict.get("diamond_sieve_size"), "weight_in_cts"
		)
		attr_dict["weight_per_pcs"] = weight_per_pcs
		attr_dict["quality"] = diamond_quality
		attr_dict["pcs"] = qty / weight_per_pcs
	elif variant_of == "G":
		child_table_name = "gemstone_detail"
	elif variant_of == "F":
		child_table_name = "finding_detail"
	else:
		return
	bom_doc.append(child_table_name, attr_dict)
	return bom_doc


def custom_get_scrap_items_from_job_card(self):
	if not self.pro_doc:
		self.set_work_order_details()

	JobCard = frappe.qb.DocType("Job Card")
	JobCardScrapItem = frappe.qb.DocType("Job Card Scrap Item")

	query = (
		frappe.qb.from_(JobCardScrapItem)
		.join(JobCard)
		.on(JobCardScrapItem.parent == JobCard.name)
		.select(
			JobCardScrapItem.item_code,
			JobCardScrapItem.item_name,
			Sum(JobCardScrapItem.stock_qty).as_("stock_qty"),
			JobCardScrapItem.stock_uom,
			JobCardScrapItem.description,
			JobCard.wip_warehouse,
		)
		.where(
			(JobCard.docstatus == 1)
			& (JobCardScrapItem.item_code.isnotnull())
			& (JobCard.work_order == self.work_order)
		)
		.groupby(JobCardScrapItem.item_code)
	)

	scrap_items = query.run(as_dict=1)
	# custom change in query JC.wip_warehouse

	pending_qty = flt(self.pro_doc.qty) - flt(self.pro_doc.produced_qty)
	if pending_qty <= 0:
		return []

	used_scrap_items = self.get_used_scrap_items()
	for row in scrap_items:
		row.stock_qty -= flt(used_scrap_items.get(row.item_code))
		row.stock_qty = (row.stock_qty) * flt(self.fg_completed_qty) / flt(pending_qty)

		if used_scrap_items.get(row.item_code):
			used_scrap_items[row.item_code] -= row.stock_qty

		if cint(frappe.get_cached_value("UOM", row.stock_uom, "must_be_whole_number")):
			row.stock_qty = frappe.utils.ceil(row.stock_qty)

	return scrap_items


def custom_get_bom_scrap_material(self, qty):
	from erpnext.manufacturing.doctype.bom.bom import get_bom_items_as_dict

	# item dict = { item_code: {qty, description, stock_uom} }
	item_dict = (
		get_bom_items_as_dict(
			self.bom_no, self.company, qty=qty, fetch_exploded=0, fetch_scrap_items=1
		)
		or {}
	)

	for row in self.get_scrap_items_from_job_card():
		if row.stock_qty <= 0:
			continue

		item_row = item_dict.get(row.item_code)
		if not item_row:
			item_row = frappe._dict({})

		item_row.update(
			{
				"uom": row.stock_uom,
				"from_warehouse": "",
				"qty": row.stock_qty + flt(item_row.stock_qty),
				"converison_factor": 1,
				"is_scrap_item": 1,
				"item_name": row.item_name,
				"description": row.description,
				"allow_zero_valuation_rate": 1,
				"to_warehouse": row.wip_warehouse,  # custom change
			}
		)

		item_dict[row.item_code] = item_row

	return item_dict


def update_manufacturing_operation(doc, is_cancelled=False):
	pass


def validate_duplicate_batches(entry, batch_data):
	key = (entry.manufacturing_operation, entry.item_code)
	if not batch_data.get(key):
		batch_data[key] = frappe.db.get_all(
			"MOP Log",
			filters={
				"manufacturing_operation": entry.manufacturing_operation,
				"item_code": entry.item_code,
				"is_cancelled": 0,
			},
			pluck="batch_no",
			order_by="flow_index desc, creation desc",
		)

	if entry.batch_no not in batch_data[key]:
		frappe.throw(
			_(
				"Row {0}: Selected Item {1} Batch <b>{2}</b> does not belong to <b>{3}</b><br><br><b>Allowed Batches:</b> {4}"
			).format(
				entry.idx,
				entry.item_code,
				entry.batch_no,
				entry.manufacturing_operation,
				", ".join(str(b) for b in batch_data[key] if b),
			)
		)


def get_warehouse_details(
	mop_doc, warehouse_data, se_employee=None, se_subcontractor=None
):
	d_warehouse = None
	e_warehouse = None
	if mop_doc.department and not warehouse_data.get(mop_doc.department):
		warehouse_data[mop_doc.department] = frappe.db.get_value(
			"Warehouse",
			{
				"disabled": 0,
				"department": mop_doc.department,
				"warehouse_type": "Manufacturing",
			},
		)
	d_warehouse = warehouse_data.get(mop_doc.department)
	mop_employee = mop_doc.employee or se_employee
	if mop_employee:
		if not warehouse_data.get(mop_employee):
			warehouse_data[mop_employee] = frappe.db.get_value(
				"Warehouse",
				{
					"disabled": 0,
					"company": mop_doc.company,
					"employee": mop_employee,
					"warehouse_type": "Manufacturing",
				},
			)

		e_warehouse = warehouse_data[mop_employee]

	mop_subcontractor = (
		None if mop_employee else mop_doc.subcontractor or se_subcontractor
	)
	# An operation issued to nobody has no worker warehouse; looking one up by a blank
	# subcontractor would match any Manufacturing warehouse without one.
	if mop_subcontractor:
		if not warehouse_data.get(mop_subcontractor):
			warehouse_data[mop_subcontractor] = frappe.db.get_value(
				"Warehouse",
				{
					"disabled": 0,
					"company": mop_doc.company,
					"subcontractor": mop_subcontractor,
					"warehouse_type": "Manufacturing",
				},
			)
		e_warehouse = warehouse_data[mop_subcontractor]

	return d_warehouse, e_warehouse


def _customer_gold_issue_plan(source_name):
	"""For a Customer Gold receipt: the return type to create and what each receipt row still
	has to give back. ``(None, None)`` for any other Stock Entry.

	The Issue used to be mapped with the full receipt quantity every time, so a receipt already
	half returned offered its whole quantity again -- and nothing downstream checked it. The
	return hook now enforces the limit; mapping only what is left keeps the form honest too.
	A quantity chosen in the return preview arrives as ``frappe.flags.args.qty``.
	"""
	from jewellery_erpnext.customer_subcontracting.customer_gold_allocations import (
		effective_receipt_events,
		is_allocation_schema_ready,
	)
	from jewellery_erpnext.customer_subcontracting.customer_gold_receipt import (
		_receipt_settings,
	)
	from jewellery_erpnext.customer_subcontracting.customer_gold_return import (
		_qty_precision,
		receipt_remaining,
	)
	from jewellery_erpnext.customer_subcontracting.doctype.subcontracting_settings.subcontracting_settings import (
		get_customer_gold_settings,
		is_customer_gold_enabled,
	)

	source = frappe.db.get_value(
		"Stock Entry",
		source_name,
		["name", "company", "stock_entry_type", "purpose", "docstatus"],
		as_dict=True,
	)
	if not source:
		return None, None
	source.doctype = "Stock Entry"
	if source.stock_entry_type != "Customer Goods Received" and not (
		is_customer_gold_enabled() and _receipt_settings(source)
	):
		return None, None

	return_type = (
		get_customer_gold_settings().get("customer_gold_return_stock_entry_type")
		or "Customer Goods Issue"
	)
	if not (is_customer_gold_enabled() and is_allocation_schema_ready()):
		return return_type, None

	events = effective_receipt_events({"reference_docname": source.name})
	if not events:
		return return_type, None
	remaining = receipt_remaining(source.company, events[0].customer, events)
	requested = flt((frappe.flags.args or {}).get("qty")) if frappe.flags.args else 0.0
	requested_row = (
		(frappe.flags.args or {}).get("receipt_row") if frappe.flags.args else None
	)

	# The precision the return's entitlement check judges at, so what is offered here passes it.
	precision = _qty_precision()
	left = {}
	for event in events:
		qty = max(flt(remaining.get(event.name)), 0.0)
		if requested_row and requested_row != event.cg_source_row:
			qty = 0.0
		elif requested:
			qty = min(qty, requested)
		left[event.cg_source_row] = flt(qty, precision)
	return return_type, left


def _department_transfer_destination(source):
	"""Where a Transfer to Department transit leg is received into, if ``source`` is one.

	``make_department_transfer_stock_entry`` sends the material to the destination's
	transit warehouse and stamps the entry on its request as
	``custom_department_transfer_se``; the request's ``custom_destination_warehouse`` is
	where it lands. The entry carries no ``custom_material_request_reference`` and its rows'
	Material Request Item warehouse is the request's old ``set_warehouse``, so neither End
	Transit mapper's own routing fits it.
	"""
	if source.get("stock_entry_type") != "Material Transfer (DEPARTMENT)":
		return None

	return frappe.db.get_value(
		"Material Request",
		{"custom_department_transfer_se": source.get("name"), "docstatus": 1},
		"custom_destination_warehouse",
	)


def _department_destination_lookup():
	"""``_department_transfer_destination`` memoised per mapping: one query, not one per row."""
	destinations = {}

	def lookup(source):
		key = source.get("name")
		if key not in destinations:
			destinations[key] = _department_transfer_destination(source)
		return destinations[key]

	return lookup


def _remaining_transit_qty(row, precision):
	"""Stock-UOM quantity of a transit row not received yet.

	ERPNext's own ``make_stock_in_entry`` rule. ``transferred_qty`` is kept in stock UOM
	(``StockEntry.update_transferred_qty`` sums the receipts' ``transfer_qty``), so it is
	taken off ``transfer_qty``, never off the row's transaction-UOM ``qty``. A row with
	nothing left is not mapped again, and a later End Transit carries only the remainder.
	"""
	return flt(
		flt(row.get("transfer_qty")) - flt(row.get("transferred_qty")), precision
	)


def _remaining_transit_row_qty(row, precision):
	"""``_remaining_transit_qty`` in the row's own UOM, for the receipt's ``qty``."""
	return _remaining_transit_qty(row, precision) / (
		flt(row.get("conversion_factor")) or 1
	)


def _issue_row_qty(row, issue_left, precision):
	"""Quantity a Create > Issue / End Transit maps for ``row``.

	A Customer Gold receipt maps only what that receipt row still has to give back
	(``_customer_gold_issue_plan``: the preview's row and quantity, capped at what remains).
	Any other entry maps the part of a transit row not received yet.
	"""
	if issue_left is not None:
		return flt(issue_left.get(row.get("name")), precision)
	return _remaining_transit_row_qty(row, precision)


def _issue_row_mapped(row, issue_left, precision):
	"""Whether ``row`` is offered at all: a receipt row with nothing left to give back, or a
	transit row already received in full, is not mapped again."""
	if issue_left is not None:
		return flt(issue_left.get(row.get("name"))) > 0
	return _remaining_transit_qty(row, precision) > 0


@frappe.whitelist()
def make_stock_in_entry(source_name, target_doc=None):
	require_doc_perm("Stock Entry", source_name)
	issue_type, issue_left = _customer_gold_issue_plan(source_name)
	department_destination = _department_destination_lookup()
	qty_precision = frappe.get_precision("Stock Entry Detail", "transfer_qty")

	def set_missing_values(source, target):
		if issue_type or target.stock_entry_type == "Customer Goods Received":
			target.stock_entry_type = issue_type or "Customer Goods Issue"
			target.purpose = "Material Issue"
			target.custom_cg_issue_against = source.name
		elif target.stock_entry_type == "Customer Goods Issue":
			target.stock_entry_type = "Customer Goods Received"
			target.purpose = "Material Receipt"
		elif source.stock_entry_type == "Customer Goods Transfer":
			target.stock_entry_type = "Customer Goods Transfer"
			target.purpose = "Material Transfer"
		target.set_missing_values()

	def update_item(source_doc, target_doc, source_parent):
		target_doc.t_warehouse = ""
		# getting target warehouse on end transit
		target_wh = ""
		if source_parent.custom_material_request_reference:
			ref_mr = frappe.get_doc(
				"Material Request", source_parent.custom_material_request_reference
			)
			for wh in ref_mr.items:
				if wh.item_code == source_doc.item_code:
					target_wh = wh.warehouse
			target_doc.t_warehouse = target_wh

		destination = department_destination(source_parent)
		if destination:
			target_doc.t_warehouse = destination

		target_doc.s_warehouse = source_doc.t_warehouse
		target_doc.qty = _issue_row_qty(source_doc, issue_left, qty_precision)
		if issue_type:
			# Issue exactly the receipt's batch: the outward bundle must be built from the mapped
			# batch_no, never re-picked by FIFO from a shared custody warehouse.
			target_doc.use_serial_batch_fields = 1
			target_doc.serial_and_batch_bundle = None

	doclist = get_mapped_doc(
		"Stock Entry",
		source_name,
		{
			"Stock Entry": {
				"doctype": "Stock Entry",
				"field_map": {"name": "outgoing_stock_entry"},
				"validation": {"docstatus": ["=", 1]},
			},
			"Stock Entry Detail": {
				"doctype": "Stock Entry Detail",
				"field_map": {
					"name": "ste_detail",
					"parent": "against_stock_entry",
					"serial_no": "serial_no",
					"batch_no": "batch_no",
				},
				"postprocess": update_item,
				# A receipt row with nothing left to give back, or a transit row already
				# received in full, is not offered again.
				"condition": lambda doc: _issue_row_mapped(
					doc, issue_left, qty_precision
				),
			},
		},
		target_doc,
		set_missing_values,
	)

	return doclist


def convert_metal_purity(from_item: dict, to_item: dict, s_warehouse, t_warehouse):
	"""Create and submit a Repack Stock Entry between two attribute-resolved items.

	Not used by Employee IR injection (see ``main_slip_inject``). **Unsafe for
	batch-tracked metal** as written: ``before_validate`` requires ``batch_no`` on
	outgoing rows unless serialised; this helper does not run FIFO batch allocation.
	Parameters are typed as ``dict`` but the implementation uses attribute access
	(``from_item.metal_type``, …)—pass ``SimpleNamespace`` / ``frappe._dict`` or
	refactor to subscripting. Prefer EIR/MOP injection builders + shared FIFO helpers
	for production metal flows.
	"""
	f_item = _get_item_from_attribute(
		from_item.metal_type,
		from_item.metal_touch,
		from_item.metal_purity,
		from_item.metal_colour,
	)
	t_item = _get_item_from_attribute(
		to_item.metal_type,
		to_item.metal_touch,
		to_item.metal_purity,
		to_item.metal_colour,
	)
	doc = frappe.new_doc("Stock Entry")
	doc.stock_entry_type = "Repack"
	doc.purpose = "Repack"
	doc.inventory_type = "Regular Stock"
	doc.auto_created = True
	doc.append(
		"items",
		{
			"item_code": f_item,
			"s_warehouse": s_warehouse,
			"t_warehouse": None,
			"qty": from_item.qty,
			"inventory_type": "Regular Stock",
		},
	)
	doc.append(
		"items",
		{
			"item_code": t_item,
			"s_warehouse": None,
			"t_warehouse": t_warehouse,
			"qty": to_item.qty,
			"inventory_type": "Regular Stock",
		},
	)
	doc.save()
	doc.submit()


@frappe.whitelist()
def make_mr_on_return(source_name, target_doc=None):
	def set_missing_values(source, target):
		# One NEW dict per source row. This used to update and append a single shared
		# dict (named `dict`, shadowing the builtin), so every entry carried the LAST
		# row's values and only that row's batch/serial reached the Material Request.
		itm_batch = [
			{
				"item": i.item_code,
				"batch": i.batch_no,
				"serial": i.serial_no,
				"idx": i.idx,
			}
			for i in source.items
		]

		for itm in target.items:
			for b in itm_batch:
				if itm.item_code == b.get("item") and itm.idx == b.get("idx"):
					itm.custom_batch_no = b.get("batch")
					itm.custom_serial_no = b.get("serial")

		if source.stock_entry_type == "Customer Goods Transfer":
			target.material_request_type = "Material Transfer"
		target.set_missing_values()

	def update_item(source_doc, target_doc, source_parent):
		target_doc.from_warehouse = source_doc.t_warehouse
		target_wh = ""
		if source_parent.outgoing_stock_entry:
			ref_se = frappe.get_doc("Stock Entry", source_parent.outgoing_stock_entry)
			for wh in ref_se.items:
				if wh.item_code == source_doc.item_code:
					target_wh = wh.s_warehouse

		timestamp_obj = datetime.strptime(
			str(source_doc.creation), "%Y-%m-%d %H:%M:%S.%f"
		)

		date = timestamp_obj.strftime("%Y-%m-%d")
		time = timestamp_obj.strftime("%H:%M:%S.%f")

		wh_qty = get_batch_qty(
			batch_no=source_doc.batch_no,
			warehouse=source_doc.t_warehouse,
			item_code=source_doc.item_code,
			posting_date=date,
			posting_time=time,
		)

		target_doc.warehouse = target_wh
		target_doc.qty = wh_qty

	doclist = get_mapped_doc(
		"Stock Entry",
		source_name,
		{
			"Stock Entry": {
				"doctype": "Material Request",
			},
			"Stock Entry Detail": {
				"doctype": "Material Request Item",
				"field_map": {
					"custom_serial_no": "serial_no",
					"custom_batch_no": "batch_no",
				},
				"postprocess": update_item,
			},
		},
		target_doc,
		set_missing_values,
	)

	return doclist


"""
create_material_receipt_for_sales_person function
creates a return receipt for items issued. i.e. Stock Enty to Stock Entry.
"""


@frappe.whitelist()
def create_material_receipt_for_sales_person(source_name):
	require_doc_perm("Stock Entry", source_name)
	require_doctype_perm("Stock Entry", "create")
	source_doctype = "Stock Entry"
	# target_doctype = "Stock Entry"
	source_doc = frappe.get_doc("Stock Entry", source_name)
	target_doc = frappe.new_doc(source_doctype)
	target_doc.update(source_doc.as_dict())

	StockEntry = frappe.qb.DocType("Stock Entry")
	StockEntryDetail = frappe.qb.DocType("Stock Entry Detail")

	query = (
		frappe.qb.from_(StockEntry)
		.left_join(StockEntryDetail)
		.on(StockEntryDetail.parent == StockEntry.name)
		.select(
			StockEntry.name,
			StockEntryDetail.item_code,
			Sum(StockEntryDetail.qty).as_("quantity"),
		)
		.where(StockEntry.custom_material_return_receipt_number == source_doc.name)
		.groupby(StockEntry.name, StockEntryDetail.item_code)
	)

	material_receipts = query.run(as_dict=True)

	item_qty_material_receipt = {}
	for row in material_receipts:
		if row.item_code not in item_qty_material_receipt:
			item_qty_material_receipt[row.item_code] = row.quantity
		else:
			item_qty_material_receipt[row.item_code] += row.quantity

	target_doc.stock_entry_type = "Material Receipt - Sales Person"
	target_doc.docstatus = 0
	# The clone above copies the issue's transit fields too. A return receipt is neither
	# in transit nor the receipt leg of a transit entry, and ERPNext rejects Add to Transit
	# into a non-Transit warehouse.
	target_doc.add_to_transit = 0
	target_doc.outgoing_stock_entry = None
	target_doc.posting_date = frappe.utils.nowdate()
	target_doc.posting_time = frappe.utils.nowtime()

	CustomerApproval = frappe.qb.DocType("Customer Approval")
	SalesOrderItemChild = frappe.qb.DocType("Sales Order Item Child")

	query = (
		frappe.qb.from_(CustomerApproval)
		.left_join(SalesOrderItemChild)
		.on(SalesOrderItemChild.parent == CustomerApproval.name)
		.select(SalesOrderItemChild.item_code, Sum(SalesOrderItemChild.quantity))
		.where(CustomerApproval.stock_entry_reference.like(source_name))
		.groupby(SalesOrderItemChild.item_code)
	)
	items_quantity_ca = query.run(as_dict=True)

	items_quantity_ca = {
		item["item_code"]: flt(item["sum(soic.quantity)"]) for item in items_quantity_ca
	}
	items_quantity = item_qty_material_receipt.copy()
	for item_code in items_quantity_ca:
		if item_code in items_quantity:
			items_quantity[item_code] += items_quantity_ca[item_code]
		else:
			items_quantity[item_code] = items_quantity_ca[item_code]

	filtered_items = []
	for item in target_doc.items:
		if item.item_code not in items_quantity:
			filtered_items.append(item)
		elif item.item_code in items_quantity:
			if item.qty != items_quantity[item.item_code]:
				item.qty -= items_quantity[item.item_code]
				filtered_items.append(item)

	serial_and_batch_items = {}
	for item in source_doc.items:
		serial_and_batch_items[item.item_code] = [item.serial_no, item.batch_no]
	target_doc.items = filtered_items
	target_doc.stock_entry_type = "Material Receipt - Sales Person"
	target_doc.custom_material_return_receipt_number = source_doc.name
	for item in target_doc.items:
		if item.item_code in serial_and_batch_items:
			item.serial_no = serial_and_batch_items[item.item_code][0]
			item.batch_no = serial_and_batch_items[item.item_code][1]
		item.s_warehouse, item.t_warehouse = item.t_warehouse, item.s_warehouse
	target_doc.insert()
	# total_return_receipt_for_issue = {}

	return target_doc


"""
create_material_receipt_for_customer_approval function
creates a return receipt for items issued. i.e. Customer Approval to Stock Entry.
"""


@frappe.whitelist()
def create_material_receipt_for_customer_approval(source_name, cust_name):
	require_doc_perm("Customer Approval", cust_name)
	require_doc_perm("Stock Entry", source_name)
	require_doctype_perm("Stock Entry", "create")
	CustomerApproval = frappe.qb.DocType("Customer Approval")
	SalesOrderItemChild = frappe.qb.DocType("Sales Order Item Child")

	query = (
		frappe.qb.from_(CustomerApproval)
		.left_join(SalesOrderItemChild)
		.on(SalesOrderItemChild.parent == CustomerApproval.name)
		.select(
			SalesOrderItemChild.item_code,
			Sum(SalesOrderItemChild.quantity).as_("total_quantity"),
			SalesOrderItemChild.serial_no,
		)
		.where(
			(CustomerApproval.stock_entry_reference.like(source_name))
			& (CustomerApproval.name == cust_name)
		)
		.groupby(SalesOrderItemChild.item_code, SalesOrderItemChild.serial_no)
	)
	items_quantity_ca = query.run(as_dict=True)

	item_qty = {
		item["item_code"]: {
			"total_quantity": item["total_quantity"],
			"serial_no": item["serial_no"],
		}
		for item in items_quantity_ca
	}

	target_doc = frappe.new_doc("Stock Entry")

	target_doc.update(frappe.get_doc("Stock Entry", source_name).as_dict())
	target_doc.docstatus = 0
	# Same as create_material_receipt_for_sales_person: never a transit entry or leg.
	target_doc.add_to_transit = 0
	target_doc.outgoing_stock_entry = None

	target_doc.items = []
	for item in frappe.get_all(
		"Stock Entry Detail", filters={"parent": source_name}, fields=["*"]
	):
		se_item = frappe.new_doc("Stock Entry Detail")
		item.serial_and_batch_bundle = None
		se_item.update(item)
		se_item.qty = item_qty.get(item.item_code, {}).get("total_quantity", 0)
		se_item.serial_no = item_qty.get(item.item_code, {}).get("serial_no", "")
		target_doc.append("items", se_item)

	target_doc.stock_entry_type = "Material Receipt - Sales Person"
	target_doc.custom_material_return_receipt_number = source_name
	target_doc.custom_customer_approval_reference = cust_name

	for item in target_doc.items:
		item.s_warehouse, item.t_warehouse = item.t_warehouse, item.s_warehouse

	target_doc.insert()
	return target_doc.name


"""
create_material_receipt_for_customer_approval
validates serial items entered are equal to quantity or not if not appropriate errors received

"""


@frappe.whitelist()
def make_stock_in_entry_on_transit_entry(source_name, target_doc=None):
	department_destination = _department_destination_lookup()
	qty_precision = frappe.get_precision("Stock Entry Detail", "transfer_qty")

	def set_missing_values(source, target):
		target.stock_entry_type = source.stock_entry_type
		target.set_missing_values()

	def update_item(source_doc, target_doc, source_parent):
		target_doc.t_warehouse = ""

		if source_doc.material_request_item and source_doc.material_request:
			add_to_transit = frappe.db.get_value(
				"Stock Entry", source_name, "add_to_transit"
			)
			if add_to_transit:
				warehouse = frappe.get_value(
					"Material Request Item",
					source_doc.material_request_item,
					"warehouse",
				)
				target_doc.t_warehouse = warehouse

		destination = department_destination(source_parent)
		if destination:
			target_doc.t_warehouse = destination

		target_doc.s_warehouse = source_doc.t_warehouse
		target_doc.qty = _remaining_transit_row_qty(source_doc, qty_precision)

	doclist = get_mapped_doc(
		"Stock Entry",
		source_name,
		{
			"Stock Entry": {
				"doctype": "Stock Entry",
				"field_map": {"name": "outgoing_stock_entry"},
				"validation": {"docstatus": ["=", 1]},
			},
			"Stock Entry Detail": {
				"doctype": "Stock Entry Detail",
				"field_map": {
					"name": "ste_detail",
					"parent": "against_stock_entry",
					"serial_no": "serial_no",
					"batch_no": "batch_no",
				},
				"postprocess": update_item,
				"condition": lambda doc: _remaining_transit_qty(doc, qty_precision) > 0,
			},
		},
		target_doc,
		set_missing_values,
	)

	return doclist


@frappe.whitelist()
def validation_of_serial_item(issue_doc):
	require_doc_perm("Stock Entry", issue_doc)
	doc = frappe.get_doc("Stock Entry", issue_doc)
	serial_item = {}
	for item in doc.items:
		check_serial_no = frappe.db.get_list(
			"Item", filters={"item_code": item.item_code}, fields=["has_serial_no"]
		)
		if check_serial_no[0]["has_serial_no"] == 1:
			serial_item[item.item_code] = item.serial_no.split("\n")
	return serial_item


@frappe.whitelist()
def set_filter_for_main_slip(doctype, txt, searchfield, start, page_len, filters):
	require_doctype_perm("Manufacturing Work Order", "read")
	mnf = filters.get("mnf")
	metal_purity = frappe.db.get_value(
		"Manufacturing Work Order", {mnf}, "metal_purity"
	)
	# frappe.throw(str(metal_purity))
	return metal_purity


def group_se_items_and_update_mop_items(doc, method):
	if not doc.items:
		return

	doc.set("custom_mop_items", [])

	for row in doc.items:
		mop_row = copy.deepcopy(row.as_dict())
		mop_row["name"] = None
		mop_row["idx"] = None

		if row.get("doctype") == "Stock Entry MOP Item":
			row.doctype = "Stock Entry Detail"
		else:
			mop_row["doctype"] = "Stock Entry MOP Item"

		doc.append("custom_mop_items", mop_row)

	doc.update_child_table("items")
	doc.update_child_table("custom_mop_items")

	if doc.auto_created:
		doc_dict = doc.as_dict()
		grouped_se_items = group_se_items(doc_dict.get("custom_mop_items"))

		if grouped_se_items and len(grouped_se_items) < len(doc.items):
			doc.set("items", [])

			for row in grouped_se_items:
				row["name"] = None
				row["idx"] = None
				row["doctype"] = "Stock Entry Detail"
				doc.append("items", row)

	doc.calculate_rate_and_amount()
	doc.update_child_table("items")


def group_se_items(se_items: list):
	if not se_items:
		return

	group_keys = ["item_code", "batch_no"]
	sum_keys = ["qty", "transfer_qty", "pcs"]
	concat_keys = [
		"custom_parent_manufacturing_order",
		"custom_manufacturing_work_order",
		"manufacturing_operation",
	]
	exclude_keys = [
		"name",
		"idx",
		"valuation_rate",
		"basic_rate",
		"amount",
		"basic_amount",
		"taxable_value",
		"actual_qty",
	]
	grouped_items = group_aggregate_with_concat(
		se_items, group_keys, sum_keys, concat_keys, exclude_keys
	)

	return grouped_items


def get_last_mwo_wh_based_on_index(mwo):
	filters = {"manufacturing_work_order": mwo, "is_cancelled": 0}
	last_index, last_log_name, to_warehouse = frappe.db.get_value(
		"MOP Log", filters, ["max(flow_index) as flow_index", "name", "to_warehouse"]
	)
	return last_index, last_log_name, to_warehouse


def consume_stock_reservation_entry(sre_doc, update_bin=True):
	"""Mark a Stock Reservation Entry as consumed/delivered instead of cancelling it.

	Sets ``delivered_qty = reserved_qty`` and updates the status to "Delivered".
	This keeps the SRE record intact for audit / tracking while properly releasing
	the Bin's reserved-stock counter (ERPNext's formula:
	``reserved = reserved_qty - delivered_qty - transferred_qty - consumed_qty``).

	If the SRE has Serial and Batch child entries (``sb_entries``), each child row's
	``delivered_qty`` is also set to match its ``qty`` so the batch-level reservation
	is released as well.

	Call ``frappe.clear_document_cache("Bin")`` before/after as needed — just like
	the old cancel flow did.
	"""
	from erpnext.stock.utils import get_or_make_bin

	sre_doc.flags.ignore_permissions = True

	# Update batch-level child entries if present
	if sre_doc.reservation_based_on == "Serial and Batch" and sre_doc.sb_entries:
		for entry in sre_doc.sb_entries:
			entry.delivered_qty = flt(entry.qty)
			entry.db_update()

	# Set delivered_qty = reserved_qty → triggers status "Delivered"
	sre_doc.db_set("delivered_qty", flt(sre_doc.reserved_qty), update_modified=True)
	sre_doc.delivered_qty = flt(sre_doc.reserved_qty)

	# Explicitly set status to "Delivered"
	sre_doc.update_status(status="Delivered")

	# F30: the order's reserved quantity is summed from its live reservations, so it has to be
	# recomputed now -- ERPNext does this on submit and cancel, and consumption skipped it (946
	# Sales Order rows on kg-gk still show stock reserved that was consumed long ago).
	sre_doc.update_reserved_qty_in_voucher(update_modified=False)

	# F29: give the customer's gold back to the free quantity, as a cancel would.
	from jewellery_erpnext.customer_subcontracting.customer_gold_fulfilment import (
		release_consumed_allocation,
	)

	release_consumed_allocation(sre_doc)

	# Refresh bin reserved stock so the physical stock becomes available
	if update_bin:
		bin_name = get_or_make_bin(sre_doc.item_code, sre_doc.warehouse)
		bin_doc = frappe.get_cached_doc("Bin", bin_name)
		bin_doc.update_reserved_stock()
