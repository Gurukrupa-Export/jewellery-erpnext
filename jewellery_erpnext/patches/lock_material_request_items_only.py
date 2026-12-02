"""Past Draft, lock only a Material Request's Items for non-System-Manager users, not the whole form.

``lock_material_request_edit_to_system_manager`` set ``allow_edit = "System Manager"`` on every
non-Draft state of the (DB-only) "Material Request" workflow. Frappe applies allow_edit to the
whole form (frappe.workflow.is_read_only), so everyone else got "This form is not editable due
to a Workflow" -- including on custom_manufacturing_operation, which the operator must fill in
"Material Transferred" before "Transfer to MOP" can run (MRG-SH-(EA15215-001)-4 on gepl-prod).

``lock_material_request_fields_read_only_after_draft`` was written to replace that lock with
field-level ones, but it never put allow_edit back, so on every migrated site the whole-form
lock stayed. This patch finishes the job:

* allow_edit goes back to "All" on every state that has "System Manager", except Hold and
  Closed -- the PMO flow writes those, nothing is done from them, and they stay locked.
* The Items table (and ``scan_barcode``, which adds rows to it) gets the same read-only-past-
  Draft expression as the existing field-level locks. A read-only Table hides Add Row, Delete
  and row editing; the rest of the form stays editable.

The server guard ``doc_events.material_request.guard_non_system_manager_field_edits`` already
refuses item edits, added rows and deleted rows, so it remains the hard block behind this.

Silent skip of the workflow half when the workflow does not exist, like every sibling patch on
this workflow. Idempotent: only states still on "System Manager" and setters still missing or
different are written, so a site already fixed by hand from System Console is left as it is.
"""

import frappe

from jewellery_erpnext.patches.lock_material_request_fields_read_only_after_draft import (
	DOCTYPE,
	MR_EXPRESSION,
	_ensure_read_only_depends_on,
)

WORKFLOW = "Material Request"
LOCKED_ROLE = "System Manager"
OPEN_ROLE = "All"
# Written by the PMO Hold/Close flow; no action starts from them, so they stay locked.
STATES_KEPT_LOCKED = ("Hold", "Closed")
ITEM_FIELDS = ("items", "scan_barcode")


def _unlock_workflow_states():
	if not frappe.db.exists("Workflow", WORKFLOW):
		return []

	doc = frappe.get_doc("Workflow", WORKFLOW)
	unlocked = []
	for state in doc.states:
		if state.allow_edit == LOCKED_ROLE and state.state not in STATES_KEPT_LOCKED:
			state.allow_edit = OPEN_ROLE
			unlocked.append(state.state)

	if unlocked:
		doc.save(ignore_permissions=True)
	return unlocked


def execute():
	unlocked = _unlock_workflow_states()
	setters = {
		fieldname: _ensure_read_only_depends_on(DOCTYPE, fieldname, MR_EXPRESSION)
		for fieldname in ITEM_FIELDS
	}
	frappe.clear_cache(doctype=DOCTYPE)

	frappe.db.commit()
	frappe.logger().info(
		"lock_material_request_items_only: "
		f"states unlocked={unlocked or 'none'}; "
		+ ", ".join(f"{k}={v}" for k, v in setters.items())
	)
