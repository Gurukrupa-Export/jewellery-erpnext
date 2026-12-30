app_name = "jewellery_erpnext"
app_title = "Jewellery Erpnext"
app_publisher = "Nirali"
app_description = "jewellery custom app"
app_icon = "octicon octicon-file-directory"
app_color = "grey"
app_email = "nirali@ascratech.com"
app_license = "MIT"

app_include_css = "/assets/jewellery_erpnext/css/jewellery.css"
app_include_js = [
	"/assets/jewellery_erpnext/js/override/custom_multi_select_dialog.js",
	"/assets/jewellery_erpnext/js/override/slow_network_notice.js",
	# Running timer + live progress on the frozen "Submitting" screen, and a clear message
	# when a submit's request times out or drops (doc_events/submit_progress.py).
	"/assets/jewellery_erpnext/js/submit_feedback.js",
]
# after_migrate = "jewellery_erpnext.migrate.after_migrate"

# Deliberately NOT the line above, which would apply every custom_fields/*.json in the app.
# This re-asserts one form layout that no earlier hook can hold on to: install.sh installs
# jewellery_erpnext BEFORE gke_customization, so after_sync settles the Material Request
# layout and gke's fixture import then resets the two anchors it owns. migrate.py runs
# after_migrate at the end of post_schema_updates, after sync_fixtures, so it is the only
# hook that sees the finished site. Idempotent, and swallows its own errors.
after_migrate = [
	"jewellery_erpnext.patches.add_material_request_total_pcs_field.after_migrate",
	# Refining Stock Entry naming series: option + counter row. A no-op unless
	# site_config sets refining_se_naming_series (see refining/stock_entry_naming.py).
	"jewellery_erpnext.refining.stock_entry_naming.after_migrate",
	# MOP Log / Serial and Batch read indexes of the locked stock-posting path. The patch
	# restore_missing_perf_indexes builds them once; this re-check also runs on sites where that
	# patch was only marked done, retries a build that gave up on a metadata lock ("busy"),
	# and renames the app's sbb_/sbe_voucher_no_idx to ERPNext's voucher_no_voucher_type_index.
	# Idempotent (no DDL once present), non-fatal, printed as well as logged.
	"jewellery_erpnext.patches.ensure_read_path_indexes.after_migrate",
]

# Provisions this app's custom fields, BEFORE fixtures import (installer.py:360 vs :367).
# That direction is required: a fixture's Dynamic Link record needs its target Link field to
# exist already. It is also what lets a fixture claiming the same (dt, fieldname) under a
# different document name collide -- so provisioning withholds exactly those pairs rather than
# moving hooks. See install.after_install; CI produced both failures in turn.
#
# Also closes the patch gap: `bench install-app` writes a Patch Log row for every patches.txt
# entry WITHOUT importing the module (installer.py:358), so that schema never exists and the
# next migrate skips it as already applied.
# Re-runnable by hand: bench --site <site> execute jewellery_erpnext.install.provision_schema
after_install = "jewellery_erpnext.install.after_install"

# Runs AFTER sync_fixtures/sync_customizations (frappe/installer.py:371), which after_install
# (:360) does not. Reconciles Custom Fields that a sibling app's fixture import dropped: frappe
# wraps a whole fixture FILE in one try/except, so one bad record discards every record after it.
# That catch covers ImportError and DoesNotExistError only (frappe/utils/fixtures.py:45) -- those
# fail with a bare print and exit code 0; anything else, a ValidationError included, propagates
# and kills the run. See install.reconcile_cross_app_fixtures.
after_sync = "jewellery_erpnext.install.after_sync"

doctype_js = {
	"Quotation": "public/js/doctype_js/quotation.js",
	"Customer": "public/js/doctype_js/customer.js",
	"BOM": "public/js/doctype_js/bom.js",
	"Work Order": "public/js/doctype_js/work_order.js",
	"Item": "public/js/doctype_js/item.js",
	"Stock Entry": "public/js/doctype_js/stock_entry.js",
	"Operation": "public/js/doctype_js/operation.js",
	"Job Card": "public/js/doctype_js/job_card.js",
	"Sales Order": "public/js/doctype_js/sales_order.js",
	"Manufacturer": "public/js/doctype_js/manufacturer.js",
	"Quality Inspection Template": "public/js/doctype_js/quality_inspection_template.js",
	"Supplier": "public/js/doctype_js/supplier.js",
	"Material Request": "public/js/doctype_js/material_request.js",
	"Sales Invoice": "public/js/doctype_js/sales_invoice.js",
	"Delivery Note": "public/js/doctype_js/delivery_note.js",
	"Purchase Order": "public/js/doctype_js/purchase_order.js",
	"Purchase Receipt": "public/js/doctype_js/purchase_receipt.js",
	"Purchase Invoice": "public/js/doctype_js/purchase_invoice.js",
	"Supplier Quotation": "public/js/doctype_js/supplier_quotation.js",
	"Stock Reconciliation": "public/js/doctype_js/stock_reconciliation.js",
	"Payment Entry": "public/js/doctype_js/payment_entry.js",
	"Warehouse": "public/js/doctype_js/warehouse.js",
}

doctype_list_js = {
	"Sales Order": "public/js/doctype_list/sales_order_list.js",
	"Payment Entry": "public/js/doctype_list/payment_entry_list.js",
}

# from erpnext.stock.doctype.stock_entry.stock_entry import StockEntry

# from jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry import (
# 	get_bom_scrap_material,
# 	get_scrap_items_from_job_card,
# )

# StockEntry.get_scrap_items_from_job_card = get_scrap_items_from_job_card
# StockEntry.get_bom_scrap_material = get_bom_scrap_material
# from erpnext.manufacturing.doctype.work_order.work_order import WorkOrder

# from jewellery_erpnext.jewellery_erpnext.doc_events.work_order import get_work_orders


# WorkOrder.get_work_orders = get_work_orders

_EOD_LOCK_VALIDATOR = "jewellery_erpnext.jewellery_erpnext.doctype.mop_settings.eod_lock.validate_not_eod_sync_locked"

# Stock Reconciliation Time Window (MOP Settings "enforce_stock_recon_window", default OFF).
# While a department's recon window is open: block every stock movement between it and another
# department, and allow a Stock Reconciliation only inside the window. See stock_recon_window.py.
_RECON_WINDOW_MOVEMENT_VALIDATOR = "jewellery_erpnext.jewellery_erpnext.stock_recon_window.validate_stock_movement_allowed"
_RECON_WINDOW_RECON_VALIDATOR = "jewellery_erpnext.jewellery_erpnext.stock_recon_window.validate_reconciliation_within_window"

# Per-supplier Metal whitelist (Supplier.custom_allowed_item_group). Applies to Metal item
# groups ONLY -- every other item group stays unrestricted. An empty table is a strict deny:
# the supplier may not be used with any metal item. See supplier_allowed_items.py.
_SUPPLIER_ALLOWED_ITEM_VALIDATOR = (
	"jewellery_erpnext.jewellery_erpnext.doc_events.supplier_allowed_items.validate"
)

# Non-retry deadlock reduction: pin this connection to READ COMMITTED (no gap locks)
# for every web request + RQ job. GATED by site_config "use_read_committed" (default
# OFF) so it can be enabled/rolled back without a code change. See db_isolation.py.
before_request = ["jewellery_erpnext.jewellery_erpnext.db_isolation.set_read_committed"]
before_job = ["jewellery_erpnext.jewellery_erpnext.db_isolation.set_read_committed"]

# A history row never blocks deleting the operation or document it describes (a branch whose
# Department IR / Employee IR cancel deletes the operation it minted, for one).
ignore_links_on_delete = ["Process Transition Log"]

doc_events = {
	# While a PMO's Cancel All Linked Documents runs, refuse any submit that points at that PMO
	# (directly or through its Work Orders / Operations). One Redis read per submit when idle.
	# Then live progress text for a desk Submit of any doctype (MAT-STE-130230, 21 Dec 2026):
	# frappe runs these after the doctype's own hooks, so finish is the last on_submit step;
	# start and finish are no-ops outside the desk request that submits the document.
	"*": {
		"before_submit": [
			"jewellery_erpnext.jewellery_erpnext.doctype.parent_manufacturing_order.doc_events.cancel_all.block_submit_while_pmo_cancels",
			"jewellery_erpnext.jewellery_erpnext.doc_events.submit_progress.start",
		],
		"on_submit": "jewellery_erpnext.jewellery_erpnext.doc_events.submit_progress.finish",
	},
	# Block stock/manufacturing transactions while EOD sync is running.
	# The validator bypasses itself when frappe.flags.in_eod_mop_sync is True
	# so the sync process can create Stock Entries and update MOP Logs unhindered.
	"Employee IR": {
		# Process control (pilot on, controlled departments only): the operation's process is
		# the job's, the worker holds that exact operation, the acting user has access. Plain
		# reads on save; locking reads at submit / cancel, which also mark this document as
		# checked for the Stock Entries it makes in the same request.
		"validate": [
			# The stored Process is always the Operation's (the form may choose a Process first).
			"jewellery_erpnext.jewellery_erpnext.doc_events.process_control.set_employee_ir_process",
			"jewellery_erpnext.jewellery_erpnext.doc_events.process_enforcement.check_employee_ir",
		],
		"before_save": [_EOD_LOCK_VALIDATOR, _RECON_WINDOW_MOVEMENT_VALIDATOR],
		"before_submit": [
			_EOD_LOCK_VALIDATOR,
			_RECON_WINDOW_MOVEMENT_VALIDATOR,
			"jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.validation_utils.validate_no_sample_issue",
			"jewellery_erpnext.jewellery_erpnext.doc_events.process_enforcement.check_employee_ir",
		],
		"before_cancel": [
			_EOD_LOCK_VALIDATOR,
			_RECON_WINDOW_MOVEMENT_VALIDATOR,
			# A Receive whose successor operation has since changed process stays put.
			"jewellery_erpnext.jewellery_erpnext.doc_events.process_control.block_receive_cancel_after_transfer",
			"jewellery_erpnext.jewellery_erpnext.doc_events.process_enforcement.check_employee_ir",
		],
		# After the controller made this document's own Stock Entries.
		"on_submit": "jewellery_erpnext.jewellery_erpnext.doc_events.process_enforcement.release_parent",
		"on_cancel": "jewellery_erpnext.jewellery_erpnext.doc_events.process_enforcement.release_parent",
	},
	"Department IR": {
		# On validate, not before_submit: the operator is told the weight is out of
		# tolerance when the transfer is first saved, and Frappe runs validate on submit
		# too, so this one entry covers both. See the module docstring for which weights
		# it sees on each path -- before_validate refreshes them on save but not submit.
		"validate": [
			"jewellery_erpnext.jewellery_erpnext.doctype.department_ir.doc_events.product_tolerance.validate_product_tolerance",
			# An Issue into a process-controlled department names its destination process.
			"jewellery_erpnext.jewellery_erpnext.doc_events.process_control.validate_department_ir_destination",
			# A Receive shows each work order's process before the Issue (display only).
			"jewellery_erpnext.jewellery_erpnext.doc_events.process_control.fill_department_ir_receive_processes",
			# Source side out of a controlled department; receiving authority into one.
			"jewellery_erpnext.jewellery_erpnext.doc_events.process_enforcement.check_department_ir",
		],
		"before_save": [_EOD_LOCK_VALIDATOR, _RECON_WINDOW_MOVEMENT_VALIDATOR],
		"before_submit": [
			_EOD_LOCK_VALIDATOR,
			_RECON_WINDOW_MOVEMENT_VALIDATOR,
			"jewellery_erpnext.jewellery_erpnext.doctype.department_ir.doc_events.department_ir_utils.validate_no_sample_issue",
			"jewellery_erpnext.jewellery_erpnext.doc_events.process_enforcement.check_department_ir",
		],
		"before_cancel": [
			_EOD_LOCK_VALIDATOR,
			_RECON_WINDOW_MOVEMENT_VALIDATOR,
			"jewellery_erpnext.jewellery_erpnext.doc_events.process_control.block_receive_cancel_after_transfer",
			"jewellery_erpnext.jewellery_erpnext.doc_events.process_enforcement.check_department_ir",
		],
		# After the controller minted / reverted the next department's operations.
		"on_submit": [
			"jewellery_erpnext.jewellery_erpnext.doc_events.process_control.assign_destination_process",
			"jewellery_erpnext.jewellery_erpnext.doc_events.process_enforcement.release_parent",
		],
		"on_cancel": [
			"jewellery_erpnext.jewellery_erpnext.doc_events.process_control.restore_after_department_ir_cancel",
			"jewellery_erpnext.jewellery_erpnext.doc_events.process_enforcement.release_parent",
		],
	},
	"MOP Log": {
		"before_save": [_EOD_LOCK_VALIDATOR, _RECON_WINDOW_MOVEMENT_VALIDATOR],
		"before_submit": [_EOD_LOCK_VALIDATOR, _RECON_WINDOW_MOVEMENT_VALIDATOR],
		"before_cancel": [_EOD_LOCK_VALIDATOR, _RECON_WINDOW_MOVEMENT_VALIDATOR],
	},
	"Quotation": {
		"before_validate": "jewellery_erpnext.jewellery_erpnext.customization.quotation.quotation.before_validate",
		"validate": "jewellery_erpnext.jewellery_erpnext.doc_events.quotation.validate",
		"on_submit": "jewellery_erpnext.jewellery_erpnext.doc_events.quotation.on_submit",
		"before_submit": "jewellery_erpnext.jewellery_erpnext.doc_events.quotation.before_submit",
		"on_cancel": "jewellery_erpnext.jewellery_erpnext.doc_events.quotation.on_cancel",
		"onload": "jewellery_erpnext.jewellery_erpnext.doc_events.quotation.onload",
	},
	"Delivery Note": {
		"validate": [
			"jewellery_erpnext.jewellery_erpnext.doc_events.delivery_note.validate",
			# Last in the list: sees the final item rows, after the e-invoice rebuild above.
			"jewellery_erpnext.jewellery_erpnext.doc_events.serial_reference.set_serial_reference",
			# Fills inventory_type / customer from the source batch, so the SLE this row
			# writes carries a lane instead of NULL. See the module docstring.
			"jewellery_erpnext.jewellery_erpnext.doc_events.inventory_dimension.set_sales_inventory_type",
			# After the line above, so the Sales Type decides the lane: Outright is Regular
			# Stock, Outwork is Customer Goods. Delivery Note only.
			"jewellery_erpnext.jewellery_erpnext.doc_events.delivery_note.set_row_inventory_dimension",
		],
		# C12/CG-T139: entitlement must BLOCK before any SLE exists. before_submit is the only
		# slot both late enough to see the batch and early enough to stop the movement -- see
		# validate_customer_gold_entitlement for why validate and on_submit are not.
		"before_submit": [
			"jewellery_erpnext.customer_subcontracting.customer_gold_fulfilment.validate_customer_gold_entitlement",
			# Outright / Outwork fix the row lane, so name the pieces that are in stock in the
			# other lane before ERPNext refuses them with its generic message.
			"jewellery_erpnext.jewellery_erpnext.doc_events.delivery_note.validate_serial_lane",
		],
		# C12: a Delivery Note ALWAYS posts stock -- there is no update_stock field on it --
		# so every submitted DN is a physical fulfilment and gets a customer-gold event.
		# Delivery Note previously had no on_submit hook at all.
		"on_submit": "jewellery_erpnext.customer_subcontracting.customer_gold_fulfilment.record_fulfilment",
		"on_cancel": [
			"jewellery_erpnext.jewellery_erpnext.doc_events.serial_reference.clear_serial_reference",
			# Reads the ledger rows, not the Serial No pointer, so it does not matter that
			# clear_serial_reference has already wiped that pointer by now.
			"jewellery_erpnext.customer_subcontracting.customer_gold_fulfilment.reverse_fulfilment",
		],
		# C12: first in the list, so a delete that would orphan a custody event is refused
		# before any other on_trash work is done. No-ops unless the Customer Gold flow is on.
		# Sales Order's identical on_trash (:168) is deliberately NOT touched -- a Sales Order
		# moves no stock, so it never satisfies is_physical_fulfilment() and can carry no
		# custody event to orphan.
		"on_trash": [
			"jewellery_erpnext.customer_subcontracting.customer_gold_fulfilment.block_delete_with_customer_gold_events",
			"jewellery_erpnext.jewellery_erpnext.doc_events.serial_reference.clear_serial_reference",
		],
	},
	"Sales Order": {
		"onload": "jewellery_erpnext.jewellery_erpnext.doc_events.sales_order.onload",
		"before_validate": [
			# "jewellery_erpnext.jewellery_erpnext.customization.sales_order.sales_order.before_validate",
			"jewellery_erpnext.jewellery_erpnext.doc_events.sales_order.before_validate",
		],
		# validate (not before_validate): doc_event handlers run AFTER the controller's own
		# method, so by here SalesOrder.validate() and this app's before_validate chain
		# (create_new_bom1, add_hybrid_outwork_row, set_warehouse_from_serial_no, the
		# custom_is_subcontracting_charge_row purge) have all settled the item rows.
		"validate": [
			"jewellery_erpnext.jewellery_erpnext.doc_events.serial_reference.set_serial_reference",
		],
		# "before_submit": "jewellery_erpnext.jewellery_erpnext.doc_events.sales_order.before_submit",
		"before_save": "jewellery_erpnext.jewellery_erpnext.doc_events.sales_order.clear_hybrid_header_tax_rate",
		"set_missing_values": "jewellery_erpnext.jewellery_erpnext.doc_events.sales_order.fetch_sales_type_from_quotation",
		"on_submit": "jewellery_erpnext.jewellery_erpnext.doc_events.sales_order.on_submit",
		"on_cancel": [
			"jewellery_erpnext.jewellery_erpnext.doc_events.sales_order.on_cancel",
			"jewellery_erpnext.jewellery_erpnext.doc_events.serial_reference.clear_serial_reference",
		],
		"on_trash": [
			"jewellery_erpnext.jewellery_erpnext.doc_events.serial_reference.clear_serial_reference",
			"jewellery_erpnext.jewellery_erpnext.doc_events.sales_order.release_boms_on_delete",
		],
		"on_update_after_submit": "jewellery_erpnext.jewellery_erpnext.customization.sales_order.sales_order.on_update_after_submit",
	},
	"BOM": {
		"before_validate": [
			"jewellery_erpnext.jewellery_erpnext.doc_events.bom.before_validate",
			# Last, after anything that sets an image: GK paths whose file is not on this
			# site become absolute GK URLs, so core's attach hook stops logging errors.
			"jewellery_erpnext.foreign_attachments.normalize_foreign_attachments",
		],
		"validate": "jewellery_erpnext.jewellery_erpnext.doc_events.bom.validate",
		"on_update": "jewellery_erpnext.jewellery_erpnext.doc_events.bom.on_update",
		"on_cancel": "jewellery_erpnext.jewellery_erpnext.doc_events.bom.on_cancel",
		"on_submit": "jewellery_erpnext.jewellery_erpnext.doc_events.bom.on_submit",
		"on_update_after_submit": "jewellery_erpnext.jewellery_erpnext.doc_events.bom.on_update_after_submit",
	},
	"Work Order": {
		"before_save": "jewellery_erpnext.jewellery_erpnext.doc_events.work_order.before_save",
		"validate": "jewellery_erpnext.jewellery_erpnext.doc_events.work_order.validate",
	},
	"Item": {
		"before_validate": [
			"jewellery_erpnext.jewellery_erpnext.doc_events.item.before_validate",
			"jewellery_erpnext.foreign_attachments.normalize_foreign_attachments",
		],
		"validate": "jewellery_erpnext.jewellery_erpnext.doc_events.item.validate",
		"before_save": "jewellery_erpnext.jewellery_erpnext.doc_events.item.before_save",
		"on_trash": "jewellery_erpnext.jewellery_erpnext.doc_events.item.on_trash",
		"before_insert": "jewellery_erpnext.jewellery_erpnext.doc_events.item.before_insert",
	},
	# gke_customization doctypes whose image is fetched from item_code.image / design_code.image.
	"Product Return Order": {
		"before_validate": "jewellery_erpnext.foreign_attachments.normalize_foreign_attachments",
	},
	"Customer Design Information Sheet": {
		"before_validate": "jewellery_erpnext.foreign_attachments.normalize_foreign_attachments",
	},
	"Item Attribute": {
		"validate": "jewellery_erpnext.jewellery_erpnext.doc_events.item_attribute.validate"
	},
	# The one place all four reservation-release sites pass through. Make Receive, PC-to-Tagging,
	# process-loss reduction and SNC consumption each cancel SREs; hooking the entry itself is one
	# thing to keep in step instead of four.
	"Stock Reservation Entry": {
		"on_submit": "jewellery_erpnext.customer_subcontracting.customer_gold_fulfilment.record_allocation",
		"on_cancel": "jewellery_erpnext.customer_subcontracting.customer_gold_fulfilment.release_allocation",
	},
	"Stock Entry": {
		# lock_order RULE F (C-01): a Stock Entry minted by an Employee IR / Serial Number
		# Creator / Product Certification cascade whose naming counter that cascade did not
		# pre-lock takes it NOWAIT, after the Bins, instead of waiting. Inert for every other
		# Stock Entry: no plan is recorded for it.
		"before_naming": "jewellery_erpnext.jewellery_erpnext.lock_order.guard_unplanned_stock_entry_counter",
		"validate": [
			# No stock moves for a PMO on Hold or Closed. First, so nothing else runs for an
			# entry that is refused anyway; validate never sees a cancel, so a Close's cancels
			# go through.
			"jewellery_erpnext.jewellery_erpnext.doctype.parent_manufacturing_order.doc_events.close_open.refuse_stock_entry_while_blocked",
			# Fills to_<dimension> from <dimension> on every row. Must be at `validate`, not
			# `before_validate`: StockEntry.validate_warehouse() has not yet resolved
			# t_warehouse there, and validate_customer_gold_receipt (last before_validate
			# hook) still rewrites inventory_type afterwards. See the function docstring.
			"jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry.set_target_inventory_dimensions",
			# Header totals per material family (metal / finding / diamond / gemstone, plus
			# stone pcs). At `validate` because before_validate's update_batches REPLACES
			# self.items wholesale, and because the six fields are allow_on_submit = 0.
			"jewellery_erpnext.jewellery_erpnext.customization.utils.material_weights.set_material_totals",
			"jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry.validate_material_request_warehouses",
			# Orange note when a WORK ORDER transfer's pcs differ from the Make Receive that
			# just took the same carats back (MOP-2612-HST9J8). Warns only, never blocks.
			"jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry.warn_pcs_differs_from_last_receive",
			# Per-role Stock Entry Type whitelist. Fires only on a direct user save of
			# the Stock Entry itself, never on the dozen cascades that mint one from
			# another doctype's lifecycle -- see the module docstring.
			"jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry_type.validate_stock_entry_type_permission",
			# Every operation on the entry belongs to the work order it is booked to (rows, header,
			# and on an entry that reserves for a work order, the header's). At `validate`, so it
			# sees the header operation set_manufacturing_refs fills in before_validate and the rows
			# update_batches rebuilds. See doc_events/mwo_mop_link.py.
			"jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry.validate_mwo_mop_consistency",
			# A Refinery Work Order's material never goes to an employee, main slip or
			# subcontractor, nor out of its refinery department, whichever flow made the entry.
			"jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_work_order.doc_events.refinery_mwo.validate_refinery_stock_entry",
			# A WORK ORDER transfer row may put material in a worker's warehouse only for an operation
			# issued to that worker. At `validate`, after the operation/work-order pairing above, so it
			# judges the rows update_batches rebuilt and validate_warehouse filled, and again at submit.
			"jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry.validate_work_order_transfer_destination",
			# Manual WORK ORDER transfer: department RM source and status-driven target are fixed.
			"jewellery_erpnext.jewellery_erpnext.doc_events.wo_transfer_warehouse.validate_transfer_warehouses",
			# The one case of the above a System Manager or a user with no Employee is held to as well:
			# an operation issued to a worker takes material only into that worker's Manufacturing warehouse.
			"jewellery_erpnext.jewellery_erpnext.doc_events.wo_transfer_warehouse.validate_wip_operation_target",
			# F5: a consuming row must draw the owner's material its PMO was placed on. At
			# `validate` because before_validate's update_batches has by then allocated the
			# batches this reads, and because the original on_submit wiring only complained
			# after the stock had already moved. Restored here rather than by un-commenting
			# its old call site, so the ordering against the other row rewriters is explicit.
			"jewellery_erpnext.jewellery_erpnext.customization.stock_entry.doc_events.se_utils.validate_inventory_dimention",
			# Outwork / Hybrid orders: a finding listed in Subcontracting Settings draws the order
			# customer's Customer Goods (another Ref Customer's is swapped later by Create SNC);
			# a Hybrid order's unlisted finding draws only company stock. At `validate` so it sees
			# the batches before_validate's update_batches filled.
			"jewellery_erpnext.customer_subcontracting.hybrid_findings.validate_hybrid_finding_batches",
			# Process control: material moves against a job only in the job's process, by a user
			# with access to it. Last, so it judges the rows the hooks above settled.
			"jewellery_erpnext.jewellery_erpnext.doc_events.process_enforcement.check_stock_entry",
		],
		"before_save": [_EOD_LOCK_VALIDATOR, _RECON_WINDOW_MOVEMENT_VALIDATOR],
		"before_validate": [
			# FIRST, before update_batches FIFO-fills an empty batch: a receipt-linked Customer
			# Gold return row gets its receipt's batch back (an amended return loses batch_no).
			"jewellery_erpnext.customer_subcontracting.customer_gold_return.fill_return_batch",
			"jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry.before_validate",
			"jewellery_erpnext.jewellery_erpnext.customization.stock_entry.stock_entry.before_validate",
			# Runs last so it sees rows after update_batches has rebuilt self.items.
			# No-op unless Customer Gold Flow is enabled on Subcontracting Settings.
			"jewellery_erpnext.customer_subcontracting.customer_gold_receipt.validate_customer_gold_receipt",
			# The configured Customer Gold return type only: links each row to the receipt row it
			# gives back, sets the liability contra account and checks what the receipt still owes.
			# Covers the desk "Create > Issue" path as well as make_customer_gold_return.
			"jewellery_erpnext.customer_subcontracting.customer_gold_return.prepare_return_entry",
		],
		"before_submit": [
			# An EOD "Unresolved" draft is diagnostic evidence: submitting it moves stock
			# without relocating reservations or syncing MOP Logs. First, before any lock.
			"jewellery_erpnext.jewellery_erpnext.doctype.mop_settings.mop_eod_sync.refuse_unresolved_eod_draft_submit",
			_EOD_LOCK_VALIDATOR,
			_RECON_WINDOW_MOVEMENT_VALIDATOR,
			# A row's Material Request is Stopped / Cancelled: refuse now, before any lock or row is
			# written. ERPNext says the same only at the end of on_submit, after ~1 s per serial row of
			# work that is then rolled back (MAT-STE-130230). Then start the live progress text on
			# the frozen "Submitting" screen before the locks (the "*" start would come after them).
			"jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry_submit_feedback.refuse_stopped_material_request",
			"jewellery_erpnext.jewellery_erpnext.doc_events.submit_progress.start",
			# Supplier pure metal limit, part 1: lock the limited suppliers' rows (the canonical
			# "parent control row" slot, before Series / Bin) and hand prelock_bins their metal Bins.
			"jewellery_erpnext.jewellery_erpnext.doc_events.supplier_metal_limit.lock_supplier_limits",
			"jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry.prelock_bins",
			# Supplier pure metal limit, part 2: after prelock_bins, reads the supplier's Bins it holds.
			"jewellery_erpnext.jewellery_erpnext.doc_events.supplier_metal_limit.validate_supplier_metal_limit",
			# After prelock_bins, so the Bin it reads is already held: a manual entry may not take
			# metal open Tree Numbers are still owed out of their MSL warehouse.
			"jewellery_erpnext.jewellery_erpnext.doctype.tree_number.doc_events.tree_pool_guard.guard_tree_pool",
			# Process control, under the MOP-then-MWO lock: after the Bin (and Tree) locks above,
			# matching lock_order (Tree -> Series -> Bin -> MOP -> MWO).
			"jewellery_erpnext.jewellery_erpnext.doc_events.process_enforcement.check_stock_entry",
			"jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry.before_submit",
			# Cell department: the user's process must match the operation's (blocks submit).
			"jewellery_erpnext.jewellery_erpnext.doc_events.wo_transfer_warehouse.validate_cell_process",
			"jewellery_erpnext.customer_subcontracting.batch_rename.create_parent_batches",
			"jewellery_erpnext.customer_subcontracting.batch_rename.create_child_batches",
			# MUST stay after the two batch creators: a Customer Gold receipt carries no
			# batch_no until create_parent_batches mints it.
			"jewellery_erpnext.customer_subcontracting.customer_gold_receipt.validate_customer_gold_batches",
			# Last, after prelock_bins: the receipt-level recheck of a Customer Gold return, under a
			# lock on the receipt rows so two concurrent returns cannot both pass.
			"jewellery_erpnext.customer_subcontracting.customer_gold_return.lock_return_entitlement",
			# After the batch creators and the return linking: writes the customer / receipt /
			# batch breakup of a Customer Gold receipt or return into `remarks`, which erpnext
			# copies to every GL line at on_submit. No-op for any other entry.
			"jewellery_erpnext.customer_subcontracting.customer_gold_narration.apply_stock_entry_narration",
		],
		"on_submit": [
			"jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry.onsubmit",
			"jewellery_erpnext.jewellery_erpnext.customization.stock_entry.stock_entry.on_submit",
			"jewellery_erpnext.customer_subcontracting.doctype.subcontracting_log.subcontracting_log.create_subcontracting_log",
			# "jewellery_erpnext.customer_subcontracting.sub_utils.repack.create_gold_repack",
			"jewellery_erpnext.customer_subcontracting.sub_utils.snc.stamp_snc_requirement",
			# The custody ledger's OPENING balance. Must stay in on_submit and not earlier:
			# it reads the row's own Stock Ledger Entry for the carrying value, and the
			# controller's on_submit (which posts the SLEs) runs before doc_events handlers.
			"jewellery_erpnext.customer_subcontracting.customer_gold_fulfilment.record_receipt",
			# Custody moves a receipt does not cover. One dispatcher rather than a hook per
			# subsystem: PC-to-Tagging, Employee IR injection and the settlement helpers each
			# build their own Stock Entry, but every one of them arrives here.
			"jewellery_erpnext.customer_subcontracting.customer_gold_fulfilment.record_stock_movement",
			# The Return event and its receipt allocation, for the configured return type.
			"jewellery_erpnext.customer_subcontracting.customer_gold_return.record_return",
			# Central submitting a Refining Entry's draft hand-back marks the entry Transferred.
			"jewellery_erpnext.refining.doc_events.stock_entry.on_submit",
			# A metal return or adjustment for a PMO with a Close / Hold request: its requester
			# is told once the last of the work is back (queued after commit; no-op otherwise).
			"jewellery_erpnext.jewellery_erpnext.doctype.parent_manufacturing_order.doc_events.close_open.queue_ready_check_after_stock_entry",
		],
		"before_cancel": [
			_EOD_LOCK_VALIDATOR,
			_RECON_WINDOW_MOVEMENT_VALIDATOR,
			# F-002/F-012: pre-order this SE's Bins on cancel too, matching every other
			# flow, so a cancel can't race a concurrent submit into a 1213 deadlock.
			"jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry.prelock_bins_on_cancel",
			# Cancelling a movement recorded in a process needs access to that process.
			"jewellery_erpnext.jewellery_erpnext.doc_events.process_enforcement.check_stock_entry",
			# Same rule as guard_tree_pool for the reversal of a manual move INTO an MSL warehouse.
			"jewellery_erpnext.jewellery_erpnext.doctype.tree_number.doc_events.tree_pool_guard.guard_tree_pool_on_cancel",
			# A Customer Gold receipt with live returns or deliveries against it cannot be cancelled.
			"jewellery_erpnext.customer_subcontracting.customer_gold_return.block_receipt_cancel_with_dispositions",
			# A diamond / gemstone loss booked from a Manufacturing Operation cancels only while its
			# operation is current and its reservations are restorable. Last: it reads, locks nothing.
			"jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation.dg_loss_booking.guard_loss_entry_cancel",
		],
		"on_cancel": [
			"jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry.on_cancel",
			# Mirrors record_receipt. Guarded on schema, NOT on the feature flag, so a receipt
			# posted while Customer Gold was on stays reversible after it is switched off.
			"jewellery_erpnext.customer_subcontracting.customer_gold_fulfilment.reverse_receipt",
			# Central cancelling a Refining Entry's hand-back takes the entry back to Completed.
			"jewellery_erpnext.refining.doc_events.stock_entry.on_cancel",
			# A diamond / gemstone loss booked from a Manufacturing Operation gives the loss back to
			# the work order's reservations. After stock_entry.on_cancel, which flags its MOP Logs.
			"jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation.dg_loss_booking.restore_loss_entry_reservations",
			# A cancelled transfer into a Refinery Work Order frees its source work order again.
			"jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_work_order.doc_events.refinery_mwo.release_cancelled_refinery_transfer",
		],
		"on_trash": "jewellery_erpnext.refining.doc_events.stock_entry.on_trash",
		"before_update_after_submit": "jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry.guard_warehouse_change",
		"on_update_after_submit": "jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry.on_update_after_submit",
	},
	"Stock Entry Type": {
		# Keep the Stock Entry naming shard complete. A type added after the shard would
		# otherwise have no Document Naming Rule, so its first document would fall back to
		# the single shared MAT-STE- tabSeries row and reintroduce the 1213 contention.
		# No-op on a site that has not been sharded. See the patch module docstring.
		"after_insert": "jewellery_erpnext.patches.shard_stock_entry_naming_by_type.on_stock_entry_type_insert",
	},
	"Manufacturing Operation": {
		# The operation's process is the job's authoritative process state (Process Transfer).
		"validate": "jewellery_erpnext.jewellery_erpnext.doc_events.process_control.guard_process_field",
	},
	"Department": {
		# Process control may be switched on only for a fully configured cell.
		"validate": "jewellery_erpnext.jewellery_erpnext.doc_events.process_control.validate_department",
	},
	"Manufacturing Work Order": {
		"validate": [
			"jewellery_erpnext.jewellery_erpnext.doctype.mould.doc_events.mwo_sync.sync_mould_id",
			# The job's current process changes only through the process transition service.
			"jewellery_erpnext.jewellery_erpnext.doc_events.process_control.guard_process_field",
		],
		"before_submit": [
			"jewellery_erpnext.customer_subcontracting.sub_utils.snc.validate_snc_before_submit"
		],
		"on_submit": [
			"jewellery_erpnext.customer_subcontracting.sub_utils.repack.validate_and_repack_on_mwo_submit"
		],
		# current_process is allow_on_submit so the transition service can save it; nothing else may.
		"before_update_after_submit": "jewellery_erpnext.jewellery_erpnext.doc_events.process_control.guard_process_field",
	},
	"Mould": {
		"on_trash": "jewellery_erpnext.jewellery_erpnext.doctype.mould.doc_events.utils.clear_item_mould_cache",
	},
	"Job Card": {
		"onload": "jewellery_erpnext.jewellery_erpnext.doc_events.job_card.onload",
		"validate": "jewellery_erpnext.jewellery_erpnext.doc_events.job_card.validate",
		"on_submit": "jewellery_erpnext.jewellery_erpnext.doc_events.job_card.onsubmit",
	},
	"Diamond Weight": {
		"validate": "jewellery_erpnext.jewellery_erpnext.doc_events.diamond_weight.validate"
	},
	"Gemstone Weight": {
		"validate": "jewellery_erpnext.jewellery_erpnext.doc_events.gemstone_weight.validate"
	},
	"Warehouse": {
		"validate": "jewellery_erpnext.jewellery_erpnext.doc_events.warehouse.validate"
	},
	# The roles in the Workflow of the Daily Stock Reconciliation get the rights their steps need.
	"Workflow": {
		"on_update": "jewellery_erpnext.jewellery_erpnext.doctype.daily_stock_reconciliation.workflow_roles.on_workflow_update"
	},
	"Purchase Order": {
		"validate": [
			"jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.validate",
			_SUPPLIER_ALLOWED_ITEM_VALIDATOR,
		],
		"on_cancel": "jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.on_cancel",
	},
	"Purchase Invoice": {
		"before_validate": "jewellery_erpnext.jewellery_erpnext.doc_events.purchase_invoice.before_validate",
		"validate": _SUPPLIER_ALLOWED_ITEM_VALIDATOR,
	},
	"Supplier Quotation": {"validate": _SUPPLIER_ALLOWED_ITEM_VALIDATOR},
	"Supplier": {
		"validate": "jewellery_erpnext.jewellery_erpnext.doc_events.supplier_allowed_items.validate_supplier_rows"
	},
	"Sales Invoice": {
		"before_validate": [
			# "jewellery_erpnext.jewellery_erpnext.doc_events.sales_invoice.before_validate",
			"jewellery_erpnext.jewellery_erpnext.customization.sales_invoice.sales_invoice.before_validate",
			"jewellery_erpnext.jewellery_erpnext.doc_events.sales_invoice.before_validate",
		],
		"validate": [
			"jewellery_erpnext.jewellery_erpnext.doc_events.sales_invoice.validate",
			# Separate hook entry, NOT a call inside sales_invoice.validate: that function
			# returns early for is_return, which would skip every credit note.
			"jewellery_erpnext.jewellery_erpnext.doc_events.serial_reference.set_serial_reference",
			# Fills inventory_type / customer from the source batch. Its own entry for the
			# same is_return reason as above -- a credit note's INWARD leg is exactly the
			# row that was being written with a NULL lane. Last: needs the final rows.
			"jewellery_erpnext.jewellery_erpnext.doc_events.inventory_dimension.set_sales_inventory_type",
		],
		# C12/CG-T139: entitlement must BLOCK before any SLE exists. before_submit is the only
		# slot that is both late enough to see the batch and early enough to stop the movement --
		# see validate_customer_gold_entitlement for why validate and on_submit are not.
		"before_submit": "jewellery_erpnext.customer_subcontracting.customer_gold_fulfilment.validate_customer_gold_entitlement",
		"on_submit": [
			"jewellery_erpnext.jewellery_erpnext.customization.sales_invoice.sales_invoice.on_submit",
			"jewellery_erpnext.jewellery_erpnext.doc_events.sales_invoice.on_submit",
			# C12: the SAME service as Delivery Note. It no-ops unless update_stock is set,
			# which is what separates a bill from a physical movement.
			"jewellery_erpnext.customer_subcontracting.customer_gold_fulfilment.record_fulfilment",
		],
		"on_cancel": [
			"jewellery_erpnext.jewellery_erpnext.doc_events.serial_reference.clear_serial_reference",
			"jewellery_erpnext.customer_subcontracting.customer_gold_fulfilment.reverse_fulfilment",
		],
		# C12: first in the list, so a delete that would orphan a custody event is refused
		# before any other on_trash work is done. No-ops unless the Customer Gold flow is on.
		# Sales Order's identical on_trash (:168) is deliberately NOT touched -- a Sales Order
		# moves no stock, so it never satisfies is_physical_fulfilment() and can carry no
		# custody event to orphan.
		"on_trash": [
			"jewellery_erpnext.customer_subcontracting.customer_gold_fulfilment.block_delete_with_customer_gold_events",
			"jewellery_erpnext.jewellery_erpnext.doc_events.serial_reference.clear_serial_reference",
		],
	},
	"Serial No": {
		# NO stamping hook here, deliberately. `custom_stamping_no` goes onto physical metal
		# and means "the Serial Number Creator produced this piece", so it is minted at
		# exactly ONE call site -- serial_number_creator.update_new_serial_no -- and nowhere
		# else. As a `before_save` hook it stamped EVERY Serial No save: Job Card tagging
		# (doc_events.job_card.create_serial_no), Product Certification
		# (product_certification.add_to_serial_no), the serial_reference sales hooks and
		# every plain desk edit all minted numbers for pieces that are not SNC output.
		# Re-adding it here re-opens that bug; the guard is
		# tests.test_stamping_no.TestStampingIsSncOnly.
		"validate": "jewellery_erpnext.jewellery_erpnext.doc_events.serial_no.update_table",
	},
	"Material Request": {
		"before_validate": [
			# A Material Request of a PMO on Hold or Closed cannot be saved or moved on.
			"jewellery_erpnext.jewellery_erpnext.doctype.parent_manufacturing_order.doc_events.close_open.refuse_material_request_while_blocked",
			# Ahead of before_validate, which back-fills row warehouses and pure qty: the guard
			# must compare only what the caller sent.
			"jewellery_erpnext.jewellery_erpnext.doc_events.material_request.guard_non_system_manager_field_edits",
			"jewellery_erpnext.jewellery_erpnext.doc_events.material_request.before_validate",
		],
		"before_update_after_submit": [
			"jewellery_erpnext.jewellery_erpnext.doctype.parent_manufacturing_order.doc_events.close_open.refuse_material_request_while_blocked",
			# Covers the allow_on_submit item fields (Required By, BOM No ...); Frappe itself
			# refuses every other field once submitted.
			"jewellery_erpnext.jewellery_erpnext.doc_events.material_request.guard_non_system_manager_field_edits",
			"jewellery_erpnext.jewellery_erpnext.doc_events.material_request.before_update_after_submit",
		],
		"validate": "jewellery_erpnext.jewellery_erpnext.doc_events.material_request.create_stock_entry",
		# F11: a customer-diamond order gets the grade it ordered, or an approved substitute.
		"before_submit": "jewellery_erpnext.jewellery_erpnext.doc_events.material_request.validate_customer_diamond_grade",
		"on_submit": "jewellery_erpnext.jewellery_erpnext.doc_events.material_request.on_submit",
	},
	"Serial and Batch Bundle": {
		"after_insert": [
			"jewellery_erpnext.jewellery_erpnext.customization.serial_and_batch_bundle.serial_and_batch_bundle.after_insert",
			# Counts the bundles of a desk submit for its progress text; no-op otherwise.
			"jewellery_erpnext.jewellery_erpnext.doc_events.submit_progress.on_row",
		],
	},
	"Stock Ledger Entry": {
		# Counts the stock ledger rows of a desk submit for its progress text; no-op otherwise.
		"after_insert": "jewellery_erpnext.jewellery_erpnext.doc_events.submit_progress.on_row",
	},
	"GL Entry": {
		# Counts the account entries of a desk submit for its progress text; no-op otherwise.
		"after_insert": "jewellery_erpnext.jewellery_erpnext.doc_events.submit_progress.on_row",
	},
	"Purchase Receipt": {
		"before_validate": "jewellery_erpnext.jewellery_erpnext.customization.purchase_receipt.purchase_receipt.before_validate",
		"validate": [
			"jewellery_erpnext.jewellery_erpnext.customization.purchase_receipt.purchase_receipt.validate",
			_SUPPLIER_ALLOWED_ITEM_VALIDATOR,
		],
		"before_submit": "jewellery_erpnext.customer_subcontracting.batch_rename.create_parent_batches",
		"on_submit": "jewellery_erpnext.jewellery_erpnext.customization.purchase_receipt.purchase_receipt.on_submit",
	},
	"Batch": {
		"validate": "jewellery_erpnext.jewellery_erpnext.customization.batch.batch.validate",
		"autoname": "jewellery_erpnext.jewellery_erpnext.customization.batch.batch.autoname",
	},
	"Stock Reconciliation": {
		# Rows can't change while it is in Send For Approval (also its children's, on their side).
		"before_validate": "jewellery_erpnext.jewellery_erpnext.customization.stock_reconciliation.stock_reonciliation.validate_items_locked_in_approval",
		"validate": [
			# Empty Department -> the current user's Employee department.
			"jewellery_erpnext.jewellery_erpnext.customization.stock_reconciliation.stock_reonciliation.set_department_from_employee",
			# Refuse while a transit transfer from / into one of its departments awaits receipt.
			# On validate, not before_submit: the user sees it on Save, and a submit of more than
			# 100 rows (queued by ERPNext) fails before it is queued, not in the background job.
			"jewellery_erpnext.jewellery_erpnext.customization.stock_reconciliation.stock_reonciliation.validate_no_pending_transit",
			"jewellery_erpnext.jewellery_erpnext.customization.stock_reconciliation.stock_reonciliation.validate_department",
			# A group warehouse on a row saves but fails on Approve (stock ledger): refuse it on save.
			"jewellery_erpnext.jewellery_erpnext.customization.stock_reconciliation.stock_reonciliation.validate_no_group_warehouse_rows",
			# Item Group summary, pure weight, signed Stock Comparison difference and its totals.
			"jewellery_erpnext.jewellery_erpnext.customization.stock_reconciliation.stock_reonciliation.set_reconciliation_summaries",
		],
		"before_save": [_EOD_LOCK_VALIDATOR, _RECON_WINDOW_RECON_VALIDATOR],
		"before_submit": [
			_EOD_LOCK_VALIDATOR,
			_RECON_WINDOW_RECON_VALIDATOR,
		],
		"before_cancel": _EOD_LOCK_VALIDATOR,
		# Reverses the custody event a Customer Gold revaluation wrote. ERPNext already
		# reverses the stock value and the GL on cancel; without this the ledger kept the
		# event, overstating the liability the settlement JE is computed from. A no-op for
		# every Stock Reconciliation that wrote no customer gold events.
		"on_cancel": [
			"jewellery_erpnext.customer_subcontracting.customer_gold_fulfilment.reverse_revaluation",
			# Cancels its submitted Physical Stock Reconciliations (before Frappe's back-link check)
			# and shows them the Cancelled status.
			"jewellery_erpnext.jewellery_erpnext.customization.stock_reconciliation.stock_reonciliation.cancel_child_reconciliations",
		],
		# Submits the draft Physical Stock Reconciliations of this Stock Reconciliation.
		"on_submit": "jewellery_erpnext.jewellery_erpnext.customization.stock_reconciliation.stock_reonciliation.submit_child_reconciliations",
		# Its Physical Stock Reconciliations show its status (Draft, Send For Approval, Submitted...).
		"on_update": "jewellery_erpnext.jewellery_erpnext.customization.stock_reconciliation.stock_reonciliation.sync_child_reconciliation_status",
		"on_update_after_submit": "jewellery_erpnext.jewellery_erpnext.customization.stock_reconciliation.stock_reonciliation.sync_child_reconciliation_status",
	},
	"Payment Entry": {
		"on_submit": "jewellery_erpnext.jewellery_erpnext.doc_events.payment_entry.on_submit",
		"on_update_after_submit": "jewellery_erpnext.jewellery_erpnext.doc_events.payment_entry.on_submit",
		"on_cancel": "jewellery_erpnext.jewellery_erpnext.doc_events.payment_entry.on_cancel",
	},
	"Unreconcile Payment": {
		"before_submit": "jewellery_erpnext.jewellery_erpnext.doc_events.unreconcile_payment.before_submit",
	},
}

# Department-wise visibility for Employee (MSL) warehouses (req #6). Scopes ONLY
# employee warehouses to the viewer's department; all shared warehouses stay visible.
permission_query_conditions = {
	"Warehouse": "jewellery_erpnext.jewellery_erpnext.doc_events.warehouse.get_permission_query_conditions",
	# Per-role Stock Entry Type whitelist (Stock Entry Type.custom_allowed_roles).
	# Filters the stock_entry_type dropdown, the list-view standard filter and report
	# filters in one place -- the link search runs through frappe.get_list. Types with
	# no roles listed stay visible to everyone.
	"Stock Entry Type": "jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry_type.get_permission_query_conditions",
	# Department Voucher Viewer: users whose only read on these vouchers comes from that role
	# see the vouchers their own department took part in. No-op for everyone else.
	"Department IR": "jewellery_erpnext.jewellery_erpnext.doc_events.department_voucher_visibility.department_ir_query_conditions",
	"Employee IR": "jewellery_erpnext.jewellery_erpnext.doc_events.department_voucher_visibility.employee_ir_query_conditions",
	"Stock Entry": "jewellery_erpnext.jewellery_erpnext.doc_events.department_voucher_visibility.stock_entry_query_conditions",
	# Each user the reconciliations of their own department (System Manager and approvers: all).
	"Daily Stock Reconciliation": "jewellery_erpnext.jewellery_erpnext.doc_events.reconciliation_visibility.query_conditions",
	"Physical Stock Reconciliation": "jewellery_erpnext.jewellery_erpnext.doc_events.reconciliation_visibility.query_conditions",
}

# Same rule for a single document (form, API, print). Frappe hooks can only deny, so this
# narrows the read the Department Voucher Viewer role grants and returns True for all others.
has_permission = {
	"Department IR": "jewellery_erpnext.jewellery_erpnext.doc_events.department_voucher_visibility.has_permission",
	"Employee IR": "jewellery_erpnext.jewellery_erpnext.doc_events.department_voucher_visibility.has_permission",
	"Stock Entry": "jewellery_erpnext.jewellery_erpnext.doc_events.department_voucher_visibility.has_permission",
	"Daily Stock Reconciliation": "jewellery_erpnext.jewellery_erpnext.doc_events.reconciliation_visibility.has_permission",
	"Physical Stock Reconciliation": "jewellery_erpnext.jewellery_erpnext.doc_events.reconciliation_visibility.has_permission",
}

override_whitelisted_methods = {
	"erpnext.manufacturing.doctype.job_card.job_card.make_stock_entry": "jewellery_erpnext.jewellery_erpnext.doc_events.job_card.make_stock_entry",
	"erpnext.stock.doctype.material_request.material_request.make_stock_entry": "jewellery_erpnext.jewellery_erpnext.doc_events.material_request.make_stock_entry",
	"erpnext.stock.doctype.stock_entry.stock_entry.make_stock_in_entry": "jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry.make_stock_in_entry",
	"frappe.desk.doctype.bulk_update.bulk_update.submit_cancel_or_update_docs": "jewellery_erpnext.jewellery_erpnext.doc_events.bulk_update.custom_submit_cancel_or_update_docs",
	# Core returns None when a title-link doctype's title_field is empty, which blanks the
	# Link input until a page reload (Manufacturing Operation with no `operation`).
	"frappe.desk.search.get_link_title": "jewellery_erpnext.jewellery_erpnext.doc_events.search.get_link_title",
	"erpnext.buying.doctype.purchase_order.purchase_order.make_purchase_receipt": "jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.make_purchase_receipt",
	"erpnext.buying.doctype.purchase_order.purchase_order.make_purchase_invoice": "jewellery_erpnext.jewellery_erpnext.doc_events.purchase_order.make_purchase_invoice",
	"erpnext.stock.doctype.purchase_receipt.purchase_receipt.make_purchase_invoice": "jewellery_erpnext.jewellery_erpnext.doc_events.purchase_receipt.make_purchase_invoice",
	# The built-in list-view "Action → Export" writes raw DB floats, so Serial No
	# weights export as 25.3796 while the UI shows 25.38. Round Float cells to the
	# same precision the UI uses for Serial No exports only.
	"frappe.core.doctype.data_import.data_import.download_template": "jewellery_erpnext.jewellery_erpnext.doc_events.data_export.download_template",
	# Single Variant "Create": reject Attribute Value "Not Allowed" combinations
	# before the dialog closes, instead of only when the new item is saved.
	"erpnext.controllers.item_variant.get_variant": "jewellery_erpnext.jewellery_erpnext.doc_events.item.get_variant",
}

# Connections tab: the Customer Gold breakup (Customer Gold Allocation) on the documents it
# links -- receipt, settlement JE, Delivery Note and Sales Invoice. Same effect as
# Customize Form > Links, but on every site.
override_doctype_dashboards = {
	"BOM": "jewellery_erpnext.jewellery_erpnext.doc_events.bom_dashboard.get_data",
	"Stock Entry": "jewellery_erpnext.customer_subcontracting.customer_gold_dashboards.stock_entry",
	"Journal Entry": "jewellery_erpnext.customer_subcontracting.customer_gold_dashboards.journal_entry",
	"Delivery Note": "jewellery_erpnext.customer_subcontracting.customer_gold_dashboards.delivery_note",
	"Sales Invoice": "jewellery_erpnext.customer_subcontracting.customer_gold_dashboards.sales_invoice",
}

override_doctype_class = {
	"Stock Entry": "jewellery_erpnext.jewellery_erpnext.customization.stock_entry.stock_entry.CustomStockEntry",
	"Stock Reconciliation": [
		"jewellery_erpnext.jewellery_erpnext.doctype.stock_reconciliation_template.stock_reconciliation_template_utils.CustomStockReconciliation",
		# NOTE: the module file really is spelled `stock_reonciliation` (missing the "c").
		# Correcting only this path without renaming the file makes the import fail, which
		# silently skips custom_field.json fixture sync — and the Workflow fixture that
		# follows then dies with "Unknown column 'workflow_state'" because the custom field
		# it depends on was never created. Matches the two references above.
		"jewellery_erpnext.jewellery_erpnext.customization.stock_reconciliation.stock_reonciliation.CustomStockReconciliation",
	],
	"Stock Ledger Entry": "jewellery_erpnext.jewellery_erpnext.customization.stock_ledger_entry.stock_ledger_entry.CustomStockLedgerEntry",
	"Stock Reservation Entry": "jewellery_erpnext.jewellery_erpnext.customization.stock_reservation_entry.stock_reservation_entry.CustomStockReservationEntry",
	"Serial and Batch Bundle": "jewellery_erpnext.jewellery_erpnext.customization.serial_and_batch_bundle.serial_and_batch_bundle.CustomSerialandBatchBundle",
	"Submission Queue": "jewellery_erpnext.jewellery_erpnext.customization.submission_queue.submission_queue.CustomSubmissionQueue",
	# "Purchase Receipt": "jewellery_erpnext.jewellery_erpnext.doc_events.purchase_receipt.CustomPurchaseReceipt",
	# "Purchase Invoice": "jewellery_erpnext.jewellery_erpnext.doc_events.purchase_invoice.CustomPurchaseInvoice"
}


scheduler_events = {
	# Per-minute check: enqueues EOD sync when configured time window fires.
	# Lightweight — only reads MOP Settings and enqueues; no MOP Log processing.
	"cron": {
		"* * * * *": [
			"jewellery_erpnext.jewellery_erpnext.doctype.mop_settings.scheduler.check_and_enqueue_eod_sync"
		],
	},
	# Hourly cleanup: auto-releases any EOD sync lock that outlived its 2-hour window.
	"hourly": [
		"jewellery_erpnext.jewellery_erpnext.doctype.mop_settings.eod_lock.release_expired_eod_sync_lock",
		# Puts back the workflow state of a Stock Reconciliation whose background submit never
		# finished (worker killed / restarted): Draft, yet labelled submitted.
		"jewellery_erpnext.jewellery_erpnext.customization.stock_reconciliation.stock_reonciliation.heal_stuck_submissions",
	],
}

# from erpnext.stock import get_item_details
# from jewellery_erpnext.erpnext_override import get_price_list_rate_for
# get_item_details.get_price_list_rate_for = get_price_list_rate_for

# from erpnext.stock.doctype.item_price.item_price import ItemPrice
# from jewellery_erpnext.jewellery_erpnext.doc_events.item_price import check_duplicates
# ItemPrice.check_duplicates = check_duplicates

# from gst_india.gst_india.utils.transaction_data import GSTTransactionData

# from jewellery_erpnext.gurukrupa_exports.overrides.einvoice_override import (
# 	custom_get_all_item_details,
# )

# GSTTransactionData.get_all_item_details = custom_get_all_item_details

# User Data Protection
# --------------------

user_data_fields = [
	{
		"doctype": "{doctype_1}",
		"filter_by": "{filter_by}",
		"redact_fields": ["{field_1}", "{field_2}"],
		"partial": 1,
	},
	{
		"doctype": "{doctype_2}",
		"filter_by": "{filter_by}",
		"partial": 1,
	},
	{
		"doctype": "{doctype_3}",
		"strict": False,
	},
	{"doctype": "{doctype_4}"},
]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
# 	"jewellery_erpnext.auth.validate"
# ]

fixtures = [
	{
		"doctype": "Workflow",
		"filters": [
			[
				"name",
				"in",
				[
					"Sketch Order Form Approval",
					"Sketch Order Approval with Purchase 1",
					"Refining Entry Workflow",
				],
			]
		],
	},
	"Workflow State",
	"Workflow Action Master",
	{
		"doctype": "Role",
		"filters": [
			[
				"name",
				"in",
				[
					"GK sales user",
					"Sketch QC",
					"All",
					"Refining User",
					"Refining Manager",
					"Process Transfer User",
					"Process Access Manager",
				],
			]
		],
	},
	{
		"doctype": "Custom Field",
		"filters": [
			[
				"name",
				"in",
				[
					"Sketch Order Form-workflow_state",
					"Sketch Order-inventory_dimension",
					"Sketch Order-inventory_type",
					"Sketch Order-workflow_state",
					"Sketch Order-custom_sketch_workflow_state",
					"Sketch Order-custom_sketch_order_customer_approval_flow",
					"Sketch Order-manufacturer",
					"Sketch Order-custom_nakshi_from",
					"Sketch Order-custom_item",
					"Stock Entry-custom_refining_entry",
				],
			]
		],
	},
	# Deliberately NOT listed here: "Stock Entry Type". Its masters are seeded by
	# patches/seed_stock_entry_types.py instead, create-only. Shipping them as a fixture
	# made every migrate delete and re-create the records, which destroyed the
	# custom_allowed_roles rows an administrator had set in the desk. Re-adding it here
	# would let `bench export-fixtures` recreate the file and reinstate that wipe.
	# {
	#     "doctype":"Custom Field", "filters":{"module":["in",["Jewellery Erpnext"]]}
	# }
]
