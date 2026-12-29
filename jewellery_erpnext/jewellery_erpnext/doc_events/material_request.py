import json
from contextlib import contextmanager

import frappe
from frappe import _
from frappe.model import no_value_fields, table_fields
from frappe.model.mapper import get_mapped_doc
from frappe.utils import (
	cint,
	cstr,
	flt,
	get_datetime,
	get_timedelta,
	getdate,
	nowdate,
	strip_html_tags,
)
from frappe.utils.background_jobs import is_job_enqueued

from jewellery_erpnext.jewellery_erpnext.customization.material_request.material_request import (
	get_submitted_from_reserve_se,
	make_department_mop_stock_entry,
	make_department_transfer_stock_entry,
	make_mop_stock_entry,
)
from jewellery_erpnext.jewellery_erpnext.customization.material_request.utils.before_validate import (
	get_variant_warehouse_map,
	set_reservation_warehouse,
	update_pure_qty,
	validate_alternative_item_warehouse,
	validate_warehouse,
)
from jewellery_erpnext.jewellery_erpnext.customization.material_request.utils.prefetch import (
	mri_warehouse_map,
)
from jewellery_erpnext.jewellery_erpnext.doc_events.process_enforcement import (
	check_material_request_transfer,
)
from jewellery_erpnext.jewellery_erpnext.doctype.parent_manufacturing_order.doc_events.filters_query import (
	refuse_customer_grade_diamond,
)


def _get_default_gemstone_item(manufacturer):
	"""Get the default dummy gemstone item for a manufacturer."""
	if not manufacturer:
		return None
	return frappe.db.get_value(
		"Manufacturing Setting",
		{"manufacturer": manufacturer},
		"default_gemstone_item",
	)


# def _is_dummy_gemstone_item(item_code, manufacturer):
# 	"""Check if item is the default dummy gemstone item."""
# 	default_gemstone_item = _get_default_gemstone_item(manufacturer)
# 	return item_code == default_gemstone_item if default_gemstone_item else False


def validate_gemstone_alternative_items(self, method=None):
	# Run only when clicking "Send for Reservation"
	if self.workflow_state != "Material Reserved":
		return

	if self.material_request_type != "Manufacture":
		return

	manufacturer = self.custom_manufacturer or frappe.defaults.get_user_default(
		"manufacturer"
	)

	if not manufacturer:
		return

	default_gemstone_item = _get_default_gemstone_item(manufacturer)

	if not default_gemstone_item:
		return

	errors = []

	for idx, row in enumerate(self.items, 1):
		# Check only dummy gemstone items
		if row.item_code == default_gemstone_item:
			# Alternative item mandatory
			if not row.custom_alternative_item:
				errors.append(
					_(
						"Row {0}: Please select Alternative Item for dummy gemstone item."
					).format(idx)
				)

			# Prevent same dummy item again
			elif row.custom_alternative_item == default_gemstone_item:
				errors.append(
					_(
						"Row {0}: Alternative Item cannot be dummy gemstone item."
					).format(idx)
				)

	if errors:
		frappe.throw("<br>".join(errors))


def before_validate(self, method):
	# Auto-derive the transfer type ONLY when it has not been set yet. Once a
	# value exists (chosen manually, or defaulted on a prior save) it is
	# respected and never overwritten on subsequent saves. ``or None`` normalises
	# a blank ("") vs NULL custom_branch so two no-branch warehouses are treated
	# as the same branch (Transfer To Department) instead of "" != None.
	if not self.custom_transfer_type:
		if self.set_warehouse and self.set_from_warehouse:
			source_branch = (
				frappe.db.get_value(
					"Warehouse", self.set_from_warehouse, "custom_branch"
				)
				or None
			)
			target_branch = (
				frappe.db.get_value("Warehouse", self.set_warehouse, "custom_branch")
				or None
			)

			if source_branch == target_branch:
				self.custom_transfer_type = "Transfer To Department"
			else:
				self.custom_transfer_type = "Transfer To Branch"

		elif self.material_request_type == "Manufacture":
			self.custom_transfer_type = "Transfer to Reserve"

	# Deliberately after the block above: that derivation reads ``set_warehouse``, so it must
	# keep seeing the pre-fill value for a Manufacture request to land on "Transfer to Reserve"
	# rather than the branch-comparison path.
	set_reservation_warehouse(self)
	validate_alternative_item_warehouse(self)

	update_pure_qty(self)
	validate_target_item(self)
	validate_warehouse(self)

	if self.custom_manufacturing_operation:
		linked_mo = frappe.db.get_value(
			"Manufacturing Operation",
			self.custom_manufacturing_operation,
			"manufacturing_order",
		)
		if self.manufacturing_order != linked_mo:
			frappe.throw(
				_("Manufacturing Order and Manufacturing Operation are not linked.")
			)


# Header fields guarded once a request has left Draft. The header is deliberately NOT a
# blanket diff: workflow transitions legitimately set custom_manufacturing_operation /
# custom_reserve_se / custom_mop_se / custom_department_transfer_se and the destination
# fields as each one runs, and update_pure_qty recomputes custom_total_quantity.
GUARDED_MR_HEADER_FIELDS = ("company", "material_request_type")

# Every Material Request Item field IS guarded (see _guarded_item_fields), except these.
# custom_scan_alternate_item is a barcode input: the form resolves the scan into
# custom_alternative_item -- which is guarded -- and clears the input straight away.
ITEM_FIELDS_NOT_GUARDED = frozenset({"custom_scan_alternate_item"})

_FLOAT_FIELDTYPES = frozenset({"Float", "Currency", "Percent"})
_INT_FIELDTYPES = frozenset({"Int", "Check"})


def _guarded_item_fields():
	"""``{fieldname: (label, fieldtype)}`` for every Material Request Item field a user can
	type into: value fields that are not read-only, from the live meta, so a custom field added
	later is locked too without touching this list.

	Read-only fields are left out: the form cannot edit them, and they are the ones the
	client and the server derive (item_name, stock_qty, projected_qty, custom_pure_qty ...).
	"""
	meta = frappe.get_meta("Material Request Item")
	return {
		df.fieldname: (df.label or df.fieldname, df.fieldtype)
		for df in meta.fields
		if df.fieldtype not in no_value_fields
		and df.fieldtype not in table_fields
		and not df.read_only
		and df.fieldname not in ITEM_FIELDS_NOT_GUARDED
	}


def _comparable(value, fieldtype):
	"""Normalise a field value so an unchanged one never reads as a change: the request
	carries what the client sent (strings for dates, floats as typed), the snapshot carries
	what the database returned (date objects, 9-decimal floats, None for blanks)."""
	if fieldtype in _FLOAT_FIELDTYPES:
		# round() rather than flt(value, 9): flt's precision path reads System Settings.
		return round(flt(value), 9)
	if fieldtype in _INT_FIELDTYPES:
		return cint(value)
	if not value:
		return None
	if fieldtype == "Date":
		return getdate(value)
	if fieldtype == "Datetime":
		return get_datetime(value)
	if fieldtype == "Time":
		return get_timedelta(value)
	return cstr(value)


def guard_non_system_manager_field_edits(self, method=None):
	"""Server-side backstop for the System-Manager-only edit restriction.

	``Workflow.allow_edit`` (set by the ``lock_material_request_edit_to_system_manager``
	patch) only disables the desk form's inputs client-side -- it has no effect on a direct
	API/RPC save, so without this a non-System-Manager user could still change these fields on
	a non-Draft request by calling the save endpoint directly instead of using the form.

	Keyed on the state *before* this save (``get_doc_before_save``), not the current one: the
	save that moves a request out of Draft is itself the legitimate transition and must not be
	blocked by the restriction it is about to put in place.

	Every editable Material Request Item field is locked, plus adding or deleting a row: an
	Alternative Item changed after the reserve entry was made sent the transfer job off with
	the reserved batch of a different item (KGJPL-MR-MF-26-52676, -28264, -30226). Hooked
	ahead of ``before_validate`` (and first on ``before_update_after_submit``, for the
	allow_on_submit item fields), so it compares only what the caller sent -- not what
	set_reservation_warehouse / update_pure_qty back-fill later in the same save.

	``getattr`` throughout, not ``self.get``/``row.get``: mirrors ``_current_material_warehouse``
	below -- the tests drive this path with lightweight mocks (``SimpleNamespace`` and similar)
	that carry no ``.get()``, so ``getattr`` is the one accessor that works uniformly for a real
	Document (in production, including ``get_doc_before_save``'s result) and for a test mock.
	"""
	if self.is_new():
		return

	before = (
		self.get_doc_before_save() if hasattr(self, "get_doc_before_save") else None
	)
	if not before:
		return

	prior_state = getattr(before, "workflow_state", None)
	if not prior_state or prior_state == "Draft":
		return

	if "System Manager" in frappe.get_roles():
		return

	changed = []
	for fieldname in GUARDED_MR_HEADER_FIELDS:
		if getattr(self, fieldname, None) != getattr(before, fieldname, None):
			changed.append(fieldname)

	before_items = {
		getattr(row, "name", None): row for row in getattr(before, "items", None) or []
	}
	item_fields = _guarded_item_fields()
	current_names = set()
	for row in self.items:
		row_name = getattr(row, "name", None)
		current_names.add(row_name)
		prior_row = before_items.get(row_name)
		if prior_row is None:
			changed.append(f"Row #{getattr(row, 'idx', '?')}: new item")
			continue
		row_changes = [
			_(label)
			for fieldname, (label, fieldtype) in item_fields.items()
			if _comparable(getattr(row, fieldname, None), fieldtype)
			!= _comparable(getattr(prior_row, fieldname, None), fieldtype)
		]
		if row_changes:
			changed.append(f"Row #{getattr(row, 'idx', '?')}: {', '.join(row_changes)}")

	for name in before_items:
		if name not in current_names:
			changed.append(f"Row {name}: deleted")

	if changed:
		frappe.throw(
			_(
				"Only System Manager can edit {0} once a Material Request has left Draft."
			).format(", ".join(changed)),
			frappe.PermissionError,
		)


def _current_material_warehouse(self):
	"""Where this request's material physically sits right now.

	Normally the Request Items' warehouse -- the "Material Transfer From Reserve" Stock Entry
	put it there on submit. But a Transfer to Department moves it on to
	``custom_destination_warehouse``, and from that state the operator can still go on to
	Transfer to MOP, so the Request Item warehouse is stale for the rest of the document's
	life. ``custom_department_transfer_se`` is the marker that the move actually happened.

	``getattr`` rather than ``self.get``: the tests drive this path with ``SimpleNamespace``
	documents, which carry no ``get``.
	"""
	if getattr(self, "custom_department_transfer_se", None):
		return getattr(self, "custom_destination_warehouse", None)

	return self.items[0].warehouse if self.items else None


# The states where the operation can still be changed AND the material is still in the
# warehouse this rule compares against. Both have a Transfer to MOP ahead of them.
#
# "Material Transferred to MOP" is deliberately absent. By then make_mop_stock_entry has run
# and the material has left that warehouse, so re-asserting the rule on every later Update
# would leave the document unsaveable with no way out -- the same trap
# _workflow_action_just_applied was written for. custom_manufacturing_operation is read_only
# in that state anyway, so there would be nothing for the operator to change. The transition
# *into* the state is still guarded, from the dispatch below.
MOP_DEPARTMENT_STATES = (
	"Material Transfer In Progress",
	"Material Transferred",
	"Material Transferred to Department",
)

# Distinguishes "the caller has already read the department" from "the department is
# genuinely empty", which None alone cannot express. A plain ``mop_department=None`` default
# would silently re-read on the transition path, which has already paid for that query, and
# would turn a real blank into a second lookup.
_UNREAD = object()


def _mop_department_check_applies(self):
	"""Whether this save is one the operation/department rule can be asserted on.

	``getattr`` throughout, mirroring ``_current_material_warehouse`` above: the tests drive
	this path with ``SimpleNamespace`` documents that carry no ``.get()``.
	"""
	# Everything downstream -- the workflow conditions, the Stock Entry makers, the operation
	# itself -- is Manufacture-only. Also what keeps a Material Transfer request that happens
	# to carry an operation out of this.
	if getattr(self, "material_request_type", None) != "Manufacture":
		return False

	# The department route HIDES custom_manufacturing_operation (depends_on, set by
	# add_mr_department_transfer_fields) but leaves whatever value the field already held on
	# the document. Keying the rule on that stale value would block the Transfer to Department
	# action itself -- and for the wrong reason, since the material has not moved yet, which
	# is precisely what that action is for. Phrased as "not the department route", matching
	# every workflow condition here, so a NULL still resolves to Transfer to MOP behaviour.
	if getattr(self, "custom_operation_type", None) == "Transfer to Department":
		return False

	if getattr(self, "workflow_state", None) not in MOP_DEPARTMENT_STATES:
		return False

	# Nothing selected is not this rule's business: the field being mandatory in these states
	# is mandatory_depends_on's job, and the transition below has its own throw for it.
	return bool(getattr(self, "custom_manufacturing_operation", None))


def validate_mop_department(self, mop_department=_UNREAD):
	"""The selected operation must sit in the department the material is actually in.

	One implementation, two callers, both in ``before_update_after_submit``: the save-time
	gate at the top of it, and the "Transfer to MOP" dispatch further down, which passes the
	department it has already read.

	Which warehouse "actually in" means is ``_current_material_warehouse``'s call -- normally
	the Request Items' warehouse, the destination warehouse once a Transfer to Department has
	happened. That second branch is the "check the destination department" half of the rule.

	Deliberately NOT ``custom_department``: that is a write-once stamp of the *source*
	(bagging) department and is never equal to the operation's, so keying on it would let
	every wrong-department operation through.

	Two messages, because the remedy differs by route. Classic: the material is still in the
	Request Items' warehouse and can be moved, so "move it". After a Transfer to Department:
	the operator has already chosen where the material lives and a Stock Entry has put it
	there, so "change the operation".
	"""
	mop = getattr(self, "custom_manufacturing_operation", None)
	if not mop:
		return

	if mop_department is _UNREAD:
		mop_department = frappe.db.get_value(
			"Manufacturing Operation", mop, "department"
		)

	transferred_to_department = bool(
		getattr(self, "custom_department_transfer_se", None)
	)
	current_warehouse = _current_material_warehouse(self)

	if not current_warehouse:
		frappe.throw(
			_("Destination Warehouse is missing from this Material Request.")
			if transferred_to_department
			else _("Warehouse is missing from Request Items.")
		)

	row_department = frappe.db.get_value("Warehouse", current_warehouse, "department")

	# None == None stays a match. Both sides blank is a data-setup gap, not an operator
	# mistake, and there is nothing on this form to fix it with; a one-sided blank still
	# throws, naming the missing side "(not set)".
	if mop_department == row_department:
		return

	if transferred_to_department:
		frappe.throw(
			_(
				"Manufacturing Operation {0} belongs to department {1}, but this "
				"Material Request's material was transferred to {2} in department "
				"{3}. Select a Manufacturing Operation in {3}."
			).format(
				mop,
				mop_department or _("(not set)"),
				current_warehouse,
				row_department or _("(not set)"),
			)
		)

	frappe.throw(
		_(
			"Material is in department {0}, but Manufacturing Operation {1} "
			"belongs to department {2}. Transfer the material to {2} before "
			"using Transfer to MOP."
		).format(
			row_department or _("(not set)"),
			mop,
			mop_department or _("(not set)"),
		)
	)


def _workflow_action_just_applied(self):
	"""True when this save is the one that moved the document to a new workflow state.

	``before_update_after_submit`` fires on EVERY update-after-submit save -- any Update on a
	submitted document -- not only the save ``apply_workflow`` performs. The dispatch below
	keys on the *current* state, so without this the Transfer to MOP guards would re-run on
	every later Update, long after the material has left the warehouse they compare against.
	That leaves the document unsaveable, with no way for the operator to get past a check
	whose premise no longer holds.

	``check_if_latest`` loads ``_doc_before_save`` before the before-save methods run
	(frappe ``model/document.py``), so the previous value is always available here. An object
	with no earlier version -- the SimpleNamespace stand-ins the tests build -- counts as a
	transition: there is no prior state it could already have been in.
	"""
	before = (
		self.get_doc_before_save() if hasattr(self, "get_doc_before_save") else None
	)
	return not before or before.get("workflow_state") != self.workflow_state


# Where a Transfer to Department sent the material, and the entry that sent it. End Transit
# (doc_events.stock_entry._department_transfer_destination) and Transfer to MOP read the
# destination off the request when they run, so once the entry exists these must not move.
DEPARTMENT_TRANSFER_FROZEN_FIELDS = (
	"custom_destination_department",
	"custom_destination_warehouse",
	"custom_department_transfer_se",
)


def _department_transfer_frozen_labels():
	# Built per call, with literal strings, so each is translated in the user's language
	# and picked up by the translation extractor.
	return {
		"custom_destination_department": _("Destination Department"),
		"custom_destination_warehouse": _("Destination Warehouse"),
		"custom_department_transfer_se": _("Department Transfer SE"),
	}


def validate_department_transfer_frozen(self):
	"""Refuse to change a request's destination once its Transfer to Department exists.

	All three fields are allow_on_submit. The form locks the destination through
	``read_only_depends_on``, but that is client-side only: an Update from the API or a
	``set_value`` would still reach the database, and End Transit would then land stock
	that is already in transit somewhere else. The entry's own link is frozen too, or
	clearing it in one save would unlock the destination for the next.

	Keyed on the previous version, like ``_workflow_action_just_applied``: the save that
	creates the entry starts without it (the maker stamps it with ``db_set``), so choosing
	the destination and running the transfer is unaffected.
	"""
	before = (
		self.get_doc_before_save() if hasattr(self, "get_doc_before_save") else None
	)
	transfer_se = before.get("custom_department_transfer_se") if before else None
	if not transfer_se:
		return

	changed = [
		fieldname
		for fieldname in DEPARTMENT_TRANSFER_FROZEN_FIELDS
		if (getattr(self, fieldname, None) or None) != (before.get(fieldname) or None)
	]
	if changed:
		labels = _department_transfer_frozen_labels()
		frappe.throw(
			_(
				"{0} cannot be changed: Stock Entry {1} has already sent this request's "
				"material to {2}."
			).format(
				", ".join(labels[fieldname] for fieldname in changed),
				frappe.bold(transfer_se),
				frappe.bold(before.get("custom_destination_warehouse")),
			),
			title=_("Department Transfer Already Made"),
		)


def _entry_belongs_to(stock_entry, mr_name):
	"""Whether ``stock_entry`` is a submitted Stock Entry booked against ``mr_name``.

	Read from the entry's own rows, never from the Material Request's ``custom_*_se`` link
	alone: ``copy_doc`` (split work orders) and desk Duplicate carry those links over
	verbatim, so a link can point at another request's entry. On the prod copy of
	2026-10-01, 25 split requests showed "Done" against their original's transfer.
	"""
	if not stock_entry or not mr_name:
		return False

	return bool(
		frappe.db.sql(
			"""
			SELECT 1 FROM `tabStock Entry` se
			JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
			WHERE se.name = %s AND se.docstatus = 1 AND sed.material_request = %s
			LIMIT 1
			""",
			(stock_entry, mr_name),
		)
	)


# The states an action moves INTO that ship the material on out of set_warehouse -- the
# warehouse only the deferred "Material Transfer From Reserve" entry fills.
TRANSFER_SE_DEPENDENT_STATES = (
	"Material Transferred to Department",
	"Material Transferred to MOP",
)

# "Transfer Material" submits the request into TRANSFER_IN_PROGRESS_STATE, not straight into
# "Material Transferred": the "Material Transfer From Reserve" entry is only queued by that
# submit, so showing "Material Transferred" then claimed a transfer that might never happen.
# The deferred job moves the request on once the entry is submitted; if it fails the request
# stays here, with the error and the Retry button. Both states are docstatus 1, so a failure
# cannot fall back to "Material Reserved" (docstatus 0) -- the request is already submitted.
# patches/add_mr_transfer_in_progress_state adds the state to the workflow.
TRANSFER_IN_PROGRESS_STATE = "Material Transfer In Progress"
TRANSFERRED_STATE = "Material Transferred"

# Where a request can still be waiting on its transfer entry: the new state, and requests that
# reached "Material Transferred" before it existed.
TRANSFER_RETRY_STATES = (TRANSFER_IN_PROGRESS_STATE, TRANSFERRED_STATE)


def _transfer_done_values(mr, transfer_se):
	"""Field values for a request whose transfer entry ``transfer_se`` is submitted.

	Moves the workflow on only from TRANSFER_IN_PROGRESS_STATE. A request in any other state
	was moved by something else (an older request already in "Material Transferred", or an
	administrator), and is left where it is.
	"""
	values = {"custom_transfer_se": transfer_se, "custom_transfer_se_state": "Done"}
	if mr.get("workflow_state") == TRANSFER_IN_PROGRESS_STATE:
		values["workflow_state"] = TRANSFERRED_STATE
	return values


def validate_transfer_se_created(self):
	"""Refuse to move material the deferred transfer never delivered.

	"Transfer Material" submits the request and only *queues* the "Material Transfer From
	Reserve" Stock Entry (``on_submit`` -> ``materialize_transfer_se``). Until that job has
	created it the material is still in the department's Reserve warehouse, so a Transfer to
	Department sourced from set_warehouse dies on negative stock, and a Transfer to MOP takes
	the stock straight out of Reserve. The job does fail -- 1205 on the shared MAT-STE-
	naming row, 17 requests on the prod copy of 2026-10-01 -- and nothing else looked at the
	state. Both routes are held here, at the transition; ``validate_from_reserve_done`` in
	the department maker stays as its own precondition.

	``getattr`` throughout, mirroring ``_current_material_warehouse``: the tests drive this
	path with ``SimpleNamespace`` documents.
	"""
	if not getattr(self, "custom_reserve_se", None):
		# on_submit queues nothing without a reserve entry, so there is no transfer to wait for.
		return

	name = getattr(self, "name", None)

	# After a Transfer to Department the next step reads custom_destination_warehouse, which
	# the deferred transfer never fed -- and that transition was itself held to this check.
	# Only this request's own entry counts: a split request carries its original's link.
	if _entry_belongs_to(getattr(self, "custom_department_transfer_se", None), name):
		return

	transfer_se = getattr(self, "custom_transfer_se", None)
	if transfer_se and get_submitted_from_reserve_se(name, transfer_se):
		return

	title = _("Material Transfer From Reserve Missing")

	if transfer_se:
		owner = frappe.db.get_value(
			"Stock Entry Detail", {"parent": transfer_se}, "material_request"
		)
		if owner and owner != name:
			frappe.throw(
				_(
					"Transfer Stock Entry {0} belongs to Material Request {1}, not this one -- "
					"it was copied here with the request. This request's own material was never "
					"transferred from the Reserve warehouse, so it cannot be moved on."
				).format(transfer_se, owner),
				title=title,
			)

		frappe.throw(
			_(
				"Transfer Stock Entry {0} is not submitted, so this request's material is still "
				"in the Reserve warehouse."
			).format(transfer_se),
			title=title,
		)

	if getattr(self, "custom_transfer_se_state", None) == "Failed":
		error = strip_html_tags(getattr(self, "custom_transfer_se_error", None) or "")
		frappe.throw(
			_(
				"The Material Transfer From Reserve Stock Entry for this Material Request failed, "
				"so the material is still in the Reserve warehouse. Fix the cause and use "
				"<b>Retry Transfer From Reserve</b>.<br><br>Error: {0}"
			).format(error or _("(not recorded)")),
			title=title,
		)

	frappe.throw(
		_(
			"The Material Transfer From Reserve Stock Entry for this Material Request has not "
			"been created yet. Reload in a minute; if it is still missing, use "
			"<b>Retry Transfer From Reserve</b>."
		),
		title=title,
	)


def before_update_after_submit(self, method):
	"""Dispatch the workflow's final step, whichever route ``custom_operation_type`` chose.

	The routes are mutually exclusive per transition -- the workflow conditions see to that --
	but they are not exclusive over the document's life: "Material Transferred to Department"
	also offers Transfer to MOP, so a request can pass through both branches in turn.

	Everything below the sync call belongs to the workflow action, so it doesn't run on a
	plain Update. The sync itself deliberately runs on every save, workflow action or not: once
	the request is submitted, ``before_validate`` never fires again (Frappe only runs it for the
	"save"/"submit" actions, not "update_after_submit"), so this is the only hook left that can
	keep custom_manufacturing_operation tracking the MWO's current operation as the job moves
	departments -- including a plain Update where the user is just looking at the form before
	deciding to click "Transfer to MOP".
	"""
	# Every update-after-submit save, workflow action or not: the lock has to hold against
	# a plain Update and the API as much as the form.
	validate_department_transfer_frozen(self)

	action_applied = _workflow_action_just_applied(self)

	# Ahead of the department gate: while the transfer is missing the material is still in
	# the Reserve warehouse, and a department mismatch computed against a warehouse it never
	# reached is the wrong thing to tell the operator. Transitions only -- a plain Update has
	# to stay possible, it is how the destination and operation get filled in.
	if action_applied and self.workflow_state in TRANSFER_SE_DEPENDENT_STATES:
		validate_transfer_se_created(self)

	# This hook rather than before_validate, which is where an "on save" check would
	# normally go. frappe runs before_validate only for _action "save"/"submit", never
	# "update_after_submit" (model/document.py run_before_save_methods) -- and every
	# request carrying an operation is already submitted, so a check there would fire on
	# none of them.
	if _mop_department_check_applies(self):
		validate_mop_department(self)

	if not action_applied:
		return

	if self.workflow_state == "Material Transferred to Department":
		make_department_transfer_stock_entry(self)
		return

	if self.workflow_state != "Material Transferred to MOP":
		return

	if not self.custom_manufacturing_operation:
		frappe.throw(_("Please select a Manufacturing Operation."))

	mop_fields = frappe.db.get_value(
		"Manufacturing Operation",
		self.custom_manufacturing_operation,
		["status", "department"],
		as_dict=True,
	)

	if not mop_fields:
		frappe.throw(
			_("Manufacturing Operation {0} not found.").format(
				self.custom_manufacturing_operation
			)
		)

	if mop_fields.status == "Finished":
		frappe.throw(_("Cannot select an operation that is already Finished."))

	# Same rule and same function as the save-time gate at the top of this hook. The
	# department is passed in rather than re-read: it came back with ``status`` above.
	#
	# There is no exemption. The MWO's first operation is minted in Manufacturing Setting's
	# ``default_department`` (manufacturing_work_order.create_manufacturing_operation) and
	# used to be let through unchecked as a "gathering point" for material staged across
	# several departments, keyed on its missing ``previous_mop``. That is the hole
	# wrong-department operations went through, so it is gone.
	validate_mop_department(self, mop_fields.department)

	# Process control (pilot on, controlled departments only): the job is judged as it is now,
	# under the MOP-then-MWO lock a competing transfer takes, not as it was when the request was
	# raised. The Stock Entry built below is checked again when it submits.
	check_material_request_transfer(self, self.custom_manufacturing_operation)

	if self.custom_department:
		make_department_mop_stock_entry(self, mop=self.custom_manufacturing_operation)
	else:
		make_mop_stock_entry(self, mop=self.custom_manufacturing_operation)


def _dimension_key(attribute_value):
	"""Normalise an attribute value the way MariaDB's collation compares it.

	``utf8mb4_unicode_ci`` is case-insensitive and PAD SPACE, so ``"+11-12 "`` and
	``"+11-12"`` are the same string to the database.
	"""
	return (attribute_value or "").strip().casefold()


def _get_dimension(dimension_map, attribute_value):
	"""Look up an Attribute Value row, exact match first, collation-equivalent second."""
	return dimension_map.get(attribute_value) or dimension_map.get(
		_dimension_key(attribute_value)
	)


def validate_target_item(self):
	rows = [row for row in self.items if getattr(row, "custom_alternative_item", None)]
	if not rows:
		return

	# Sieve size + dimensions are fetched for the whole table up front. Per row this cost up
	# to four queries -- two Item Variant Attribute reads and two Attribute Value reads, and
	# only for rows carrying an alternative item -- which is now two queries for the whole
	# document. One "Diamond Sieve Size" row per item is expected; should a malformed
	# duplicate appear, first-win via setdefault keeps the newest row, which is the same one
	# the replaced frappe.db.get_value returned (both resolve to ORDER BY creation DESC).
	item_codes = {row.item_code for row in rows if row.item_code}
	item_codes.update(row.custom_alternative_item for row in rows)
	sieve_size_map = {}
	for d in frappe.get_all(
		"Item Variant Attribute",
		filters={
			"attribute": "Diamond Sieve Size",
			"parent": ("in", sorted(item_codes)),
		},
		fields=["parent", "attribute_value"],
	):
		sieve_size_map.setdefault(d.parent, d.attribute_value)

	attribute_values = {value for value in sieve_size_map.values() if value}
	dimension_map = {}
	if attribute_values:
		for d in frappe.get_all(
			"Attribute Value",
			filters={"name": ("in", sorted(attribute_values))},
			fields=["name", "height", "weight"],
		):
			dimension_map[d.name] = d
			# Item Variant Attribute.attribute_value is free-text Data, so it carries no
			# guarantee of matching an Attribute Value name byte for byte. The replaced
			# frappe.db.get_value compared in SQL, where the collation forgives case and
			# trailing spaces; a bare dict lookup does not, and a miss here would skip the
			# size check below entirely -- failing open on a validation. Keep a normalised
			# key alongside the exact one so that tolerance survives.
			dimension_map.setdefault(_dimension_key(d.name), d)

	for row in rows:
		attr_value = sieve_size_map.get(row.item_code)
		if not attr_value:
			continue

		alternative_item_attr_value = sieve_size_map.get(row.custom_alternative_item)

		if not alternative_item_attr_value:
			continue

		height_weight = _get_dimension(dimension_map, attr_value)
		alt_height_weight = _get_dimension(dimension_map, alternative_item_attr_value)

		if not height_weight or not alt_height_weight:
			continue

		height, weight = height_weight.height, height_weight.weight
		alt_height, alt_weight = alt_height_weight.height, alt_height_weight.weight

		if height is None or weight is None or alt_height is None or alt_weight is None:
			continue

		if abs(alt_height - height) > 0.5 or abs(weight - alt_weight) > 0.5:
			frappe.throw(
				_(
					"The Diamond Sieve Size in <b>{0}</b> is not within the size range of <b>{1}</b>."
				).format(row.item_code, row.custom_alternative_item)
			)


def on_submit(self, method=None):
	if not self.custom_reserve_se or getattr(self, "custom_transfer_se", None):
		# Nothing to queue, so no job will ever move the request out of the in-progress
		# state: move it now.
		if self.get("workflow_state") == TRANSFER_IN_PROGRESS_STATE:
			self.db_set("workflow_state", TRANSFERRED_STATE, update_modified=False)
		return

	# Defer the secondary "Material Transfer From Reserve" SE to a background job.
	# Previously this copied + submitted a second full Stock Entry INSIDE the Material
	# Request submit transaction, holding Series/Bin/SLE/SRE row locks for its whole
	# duration (a top deadlock/lock-wait contributor). That SE has no synchronous
	# same-request consumer — it is read later by PMO / mapped-SE creation — so it is
	# safe to materialise it just after the MR commits (eventual consistency, seconds).
	# Idempotent + reconcilable via custom_transfer_se / custom_transfer_se_state.
	self.db_set("custom_transfer_se_state", "Pending", update_modified=False)
	_enqueue_transfer_se(self.name)


def _transfer_se_job_id(mr_name):
	return f"mr_transfer_se::{mr_name}"


def _enqueue_transfer_se(mr_name):
	frappe.enqueue(
		materialize_transfer_se,
		queue="long",
		enqueue_after_commit=True,
		job_id=_transfer_se_job_id(mr_name),
		deduplicate=True,
		mr_name=mr_name,
	)


@frappe.whitelist()
def retry_transfer_se(mr_name):
	"""Re-queue the deferred "Material Transfer From Reserve" Stock Entry for one request.

	The way out of ``validate_transfer_se_created`` for a request whose job failed or never
	finished. Only in TRANSFER_RETRY_STATES ("Material Transfer In Progress", or "Material
	Transferred" for a request that got there before the in-progress state existed): past
	those the next step has already been booked from somewhere else, and a late transfer
	would put a second copy of the material into set_warehouse -- those requests are what
	``patches/repair_missing_mr_transfer_se`` is for.
	"""
	mr = frappe.get_doc("Material Request", mr_name)
	mr.check_permission("write")

	if mr.docstatus != 1 or not mr.custom_reserve_se:
		frappe.throw(
			_(
				"Only a submitted Material Request with a Reserve Stock Entry has a transfer "
				"to retry."
			)
		)

	if mr.custom_transfer_se:
		frappe.throw(
			_(
				"Transfer Stock Entry {0} is already linked to this Material Request."
			).format(mr.custom_transfer_se)
		)

	if mr.workflow_state not in TRANSFER_RETRY_STATES:
		frappe.throw(
			_(
				"The transfer can only be retried in the {0} or {1} state. This request is "
				"in {2}."
			).format(
				_(TRANSFER_IN_PROGRESS_STATE), _(TRANSFERRED_STATE), mr.workflow_state
			)
		)

	# Checked here rather than left to the job, so the operator is told now instead of
	# finding the request back in Failed.
	if not _entry_belongs_to(mr.custom_reserve_se, mr.name):
		frappe.throw(_reserve_se_not_owned_message(mr.custom_reserve_se, mr.name))

	if is_job_enqueued(_transfer_se_job_id(mr.name)):
		frappe.throw(
			_("The transfer is already queued or running. Reload in a minute.")
		)

	mr.db_set(
		{"custom_transfer_se_state": "Pending", "custom_transfer_se_error": None},
		update_modified=False,
	)
	_enqueue_transfer_se(mr.name)


def _reserve_se_not_owned_message(reserve_se, mr_name):
	return _(
		"Reserve Stock Entry {0} is not a submitted entry of Material Request {1} -- it was "
		"copied from another request. Transferring it would move that request's material "
		"again."
	).format(reserve_se, mr_name)


# The deferred transfer's one contended lock is the shared MAT-STE- naming row, which every
# Stock Entry submit pins until COMMIT (doc_events.stock_entry.prelock_bins). One slow submit
# holds it for minutes -- 3+ min on 2026-09-21 and 2026-09-29, when InnoDB's default 50 s x 3
# attempts failed 8 requests each time. A background job can afford to keep its place in that
# queue; giving up is what strands the material in Reserve. 3 x 300 s stays inside the long
# queue's 1500 s job timeout.
TRANSFER_SE_LOCK_WAIT_SECONDS = 300


@contextmanager
def _innodb_lock_wait(seconds):
	"""Raise this connection's ``innodb_lock_wait_timeout`` for the block, then put it back.

	``SET SESSION`` survives a rollback and a worker's connection can outlive the job (see
	``db_isolation``), so the previous value is restored explicitly -- best-effort, so a
	broken connection never masks the error that broke it.
	"""
	previous = frappe.db.sql("SELECT @@SESSION.innodb_lock_wait_timeout")[0][0]
	frappe.db.sql("SET SESSION innodb_lock_wait_timeout = %s", (seconds,))
	try:
		yield
	finally:
		try:
			frappe.db.sql("SET SESSION innodb_lock_wait_timeout = %s", (previous,))
		except Exception:
			frappe.logger("jewellery_erpnext").debug(
				"restoring innodb_lock_wait_timeout failed", exc_info=True
			)


def materialize_transfer_se(mr_name):
	"""Idempotently create + submit the 'Material Transfer From Reserve' SE for an MR.

	Deferred from ``MR.on_submit`` so the submit transaction stays short. Safe to
	re-run: guards on ``custom_transfer_se`` and on an already-existing transfer SE,
	serialises per-MR, and retries only transient 1205/1213 -- each attempt waiting up to
	TRANSFER_SE_LOCK_WAIT_SECONDS for a lock instead of InnoDB's 50 s default. A genuine
	failure is recorded on the MR (state=Failed + error) and logged to Error Log; the
	request is then held by ``validate_transfer_se_created`` until ``retry_transfer_se``
	re-queues it. If this runs during the EOD sync window, the Stock Entry's EOD-lock
	validator blocks the submit and it is recorded as Failed (re-submit after EOD).
	"""
	from jewellery_erpnext.jewellery_erpnext.bounded_retry import run_with_retry
	from jewellery_erpnext.jewellery_erpnext.serialize import (
		LockTimeoutError,
		conflict_lock,
	)

	try:
		with (
			conflict_lock("mr_transfer_se", mr_name, timeout=30),
			_innodb_lock_wait(TRANSFER_SE_LOCK_WAIT_SECONDS),
		):
			run_with_retry(_create_transfer_se, mr_name)
	except LockTimeoutError:
		# deduplicate normally prevents a second concurrent job; if one slips through,
		# the other holder is already doing the work — just yield.
		return
	except Exception as e:
		frappe.db.rollback()
		frappe.db.set_value(
			"Material Request",
			mr_name,
			{
				"custom_transfer_se_state": "Failed",
				"custom_transfer_se_error": str(e)[:140],
			},
			update_modified=False,
		)
		frappe.db.commit()
		frappe.log_error(
			title=f"MR transfer SE failed: {mr_name}", message=frappe.get_traceback()
		)
		raise


def _transfer_se_manufacturer(mr, se_doc):
	"""The manufacturer the 'Material Transfer From Reserve' entry is booked under: the
	request's own, else the reserve entry's, else its Parent Manufacturing Order's."""
	manufacturer = mr.get("custom_manufacturer") or se_doc.get("manufacturer")
	if not manufacturer and mr.get("manufacturing_order"):
		manufacturer = frappe.db.get_value(
			"Parent Manufacturing Order", mr.get("manufacturing_order"), "manufacturer"
		)
	return manufacturer


def _realign_alternatives_to_reserve(mr, reserve_rows):
	"""Point each request row whose alternative changed after reservation back at the item
	its reserve row moved. Written without validation: rows are locked after Draft, and this
	only restores what the reservation already booked."""
	rows_by_name = {row.name: row for row in mr.items}
	for reserved in reserve_rows:
		row = rows_by_name.get(reserved.material_request_item)
		if (
			not row
			or (row.custom_alternative_item or row.item_code) == reserved.item_code
		):
			continue
		frappe.db.set_value(
			"Material Request Item",
			row.name,
			"custom_alternative_item",
			reserved.item_code,
			update_modified=False,
		)
		row.custom_alternative_item = reserved.item_code


def _create_transfer_se(mr_name):
	"""Core copy + submit, factored out so it can be retried as one idempotent unit."""
	mr = frappe.get_doc("Material Request", mr_name)
	if not mr.custom_reserve_se or mr.get("custom_transfer_se"):
		return

	# Belt-and-suspenders idempotency: a submitted transfer SE already linked to this MR.
	existing = get_submitted_from_reserve_se(mr_name)
	if existing:
		mr.db_set(
			_transfer_done_values(mr, existing), update_modified=False, notify=True
		)
		return

	# A copied request (split work order, desk Duplicate) can carry another request's reserve
	# entry, and copying that would move the other request's material a second time --
	# KGJPL-MR-MT-26-03295 tried exactly that. Recorded as Failed like any other error, which
	# validate_transfer_se_created then holds the request on.
	if not _entry_belongs_to(mr.custom_reserve_se, mr_name):
		frappe.throw(_reserve_se_not_owned_message(mr.custom_reserve_se, mr_name))

	se_doc = frappe.get_doc("Stock Entry", mr.custom_reserve_se)
	new_se_doc = frappe.copy_doc(se_doc)

	new_se_doc.stock_entry_type = "Material Transfer From Reserve"
	# copy_doc keeps no_copy fields, so a reserve SE saved with add_to_transit = 1 (every
	# one created before create_stock_entry started clearing it) would carry it here, and a
	# 1 is never fetched away. ERPNext rejects Add to Transit into the Reserve/RM targets
	# below. Clearing it lets the type's 0 come back; the flag holds it regardless of type.
	new_se_doc.add_to_transit = 0
	new_se_doc.flags.no_transit = True

	# The pure-gold lookup in stock_entry.validate keys on the entry's manufacturer. A reserve
	# entry carries none, and this type is neither "Material Transfer" nor linked to a
	# manufacturing order, so it falls back to a session default that the background worker
	# does not have -- and a company with only per-manufacturer Manufacturing Settings then
	# throws "Set Pure Gold Item ... manufacturer (not set)" (gepl-prod 4gco4fe5bn). The
	# request knows its manufacturer; hand it over.
	manufacturer = _transfer_se_manufacturer(mr, se_doc)
	if manufacturer:
		new_se_doc.manufacturer = manufacturer

	# The reserve entry already moved ``custom_alternative_item or item_code`` as it stood at
	# reservation, with that item's own batch, so the transfer moves exactly that. Swapping in
	# an alternative chosen after reservation paired the reserved batch with another item
	# ("Batch ... does not belong to Item", KGJPL-MR-MF-26-66012: 6B reserved, 4 set later).
	# The request row is pointed back at the reserved item so this entry, and the steps
	# after it, match the row.
	_realign_alternatives_to_reserve(mr, new_se_doc.items)

	# ``mr`` is already loaded with its child rows, and the copied SE's rows were stamped from
	# them, so the warehouses are resolved in memory instead of read back. Being in-memory
	# also keeps this correct across a bounded_retry rollback, which re-runs the whole
	# function -- an up-front read hoisted out of the loop would not be re-taken.
	mri_warehouse_by_name = mri_warehouse_map(new_se_doc.items, mr)

	for row in new_se_doc.items:
		original_t_warehouse = mri_warehouse_by_name.get(row.material_request_item)
		row.s_warehouse = row.t_warehouse
		row.t_warehouse = original_t_warehouse
		row.serial_and_batch_bundle = None

	new_se_doc.auto_created = 1
	new_se_doc.save()
	new_se_doc.submit()

	# Only now, with the entry submitted, does the request read "Material Transferred".
	# notify so a form left open on the request reloads into the new state by itself.
	mr.db_set(
		_transfer_done_values(mr, new_se_doc.name), update_modified=False, notify=True
	)


@frappe.whitelist()
def make_stock_in_entry(source_name, target_doc=None):
	def set_missing_values(source, target):
		target.material_request_type = "Material Transfer"
		target.customer = source._customer
		target.set_missing_values()
		target.custom_reserve_se = None

	def update_item(source_doc, target_doc, source_parent):
		target_doc.material_request = source_doc.parent
		target_doc.material_request_item = source_doc.name
		target_doc.warehouse = ""
		target_doc.from_warehouse = source_doc.t_warehouse
		target_doc.qty = source_doc.qty

	return get_mapped_doc(
		"Stock Entry",
		source_name,
		{
			"Stock Entry": {
				"doctype": "Material Request",
				"validation": {"docstatus": ["=", 1]},
			},
			"Stock Entry Detail": {
				"doctype": "Material Request Item",
				"field_map": {
					"name": "ste_detail",
					"parent": "against_stock_entry",
					"serial_no": "serial_no",
					"batch_no": "batch_no",
				},
				"postprocess": update_item,
			},
		},
		target_doc,
		set_missing_values,
	)


@frappe.whitelist()
def make_stock_entry(source_name, target_doc=None):
	def update_item(obj, target, source_parent):
		qty = (
			flt(flt(obj.stock_qty) - flt(obj.ordered_qty)) / target.conversion_factor
			if flt(obj.stock_qty) > flt(obj.ordered_qty)
			else 0
		)
		target.qty = qty
		target.transfer_qty = qty * obj.conversion_factor
		target.conversion_factor = obj.conversion_factor

		if source_parent.material_request_type in [
			"Material Transfer",
			"Customer Provided",
		]:
			target.t_warehouse = obj.warehouse
		else:
			target.s_warehouse = obj.warehouse

		if source_parent.material_request_type == "Customer Provided":
			target.allow_zero_valuation_rate = 1

		if source_parent.material_request_type == "Material Transfer":
			target.s_warehouse = obj.from_warehouse

	def set_missing_values(source, target):
		target.purpose = source.material_request_type
		target.custom_material_request_reference = source.name

		if source.job_card:
			target.purpose = "Material Transfer for Manufacture"
		elif source.material_request_type == "Customer Provided":
			target.purpose = "Material Receipt"

		target.set_transfer_qty()
		target.set_actual_qty()
		target.calculate_rate_and_amount(raise_error_if_no_rate=False)

		if (
			source.material_request_type == "Material Transfer"
			and source.inventory_type == "Customer Goods"
		):
			target.stock_entry_type = "Customer Goods Transfer"
		else:
			target.stock_entry_type = target.purpose

		target.set_job_card_data()

		# Keyed on the source row's name, not (item_code, idx). The child map's
		# ``condition`` below drops source rows whose ordered_qty has caught up with
		# stock_qty, which renumbers target idx -- so an (item_code, idx) key stops
		# lining up as soon as one row is filtered. That used to be mostly harmless
		# (the key missed and .get returned None), but an FG serial transfer now
		# carries one row per serial and every one of them shares an item_code, so a
		# stale key would start *hitting the wrong row* and cross-assign serials.
		# ``material_request_item`` is the source row name, mapped by field_map below.
		batch_map = {
			i.name: {"batch": i.batch_no, "serial": i.serial_no} for i in source.items
		}
		for itm in target.items:
			mapped_data = batch_map.get(itm.material_request_item)
			if mapped_data:
				itm.batch_no = mapped_data["batch"]
				itm.serial_no = mapped_data["serial"]

				# Stock Entry Detail hides serial_no/batch_no behind
				# ``depends_on: use_serial_batch_fields === 1`` and the flag defaults
				# to 0. Material Request Item has no such field for the mapper to
				# copy, so without this the serial is present in the data but its
				# column is invisible on the draft -- which defeats the point of
				# transferring per-serial rows. ERPNext forces the same flag at
				# submit (stock_controller.set_use_serial_batch_fields), so this only
				# brings the draft in line with what submit will do anyway.
				if mapped_data["serial"] or mapped_data["batch"]:
					itm.use_serial_batch_fields = 1

		if source.job_card:
			job_card_details = frappe.get_value(
				"Job Card", source.job_card, ["bom_no", "for_quantity"], as_dict=True
			)
			if job_card_details:
				target.bom_no = job_card_details.bom_no
				target.fg_completed_qty = job_card_details.for_quantity
				target.from_bom = 1

	return get_mapped_doc(
		"Material Request",
		source_name,
		{
			"Material Request": {
				"doctype": "Stock Entry",
				"field_no_map": ["manufacturing_order"],
				"validation": {
					"docstatus": ["=", 1],
					"material_request_type": [
						"in",
						["Material Transfer", "Material Issue", "Customer Provided"],
					],
				},
			},
			"Material Request Item": {
				"doctype": "Stock Entry Detail",
				"field_map": {
					"name": "material_request_item",
					"parent": "material_request",
					"uom": "stock_uom",
					"job_card_item": "job_card_item",
				},
				"postprocess": update_item,
				"condition": lambda doc: flt(
					doc.ordered_qty, doc.precision("ordered_qty")
				)
				< flt(doc.stock_qty, doc.precision("ordered_qty")),
			},
		},
		target_doc,
		set_missing_values,
	)


@frappe.whitelist()
def make_in_transit_stock_entry(
	source_name, to_warehouse, transfer_type, pmo=None, mnfr=None
):
	# All three fields come off the same Warehouse row, so read it once.
	to_department, warehouse_type, in_transit_warehouse = frappe.db.get_value(
		"Warehouse",
		to_warehouse,
		["department", "warehouse_type", "default_in_transit_warehouse"],
	)
	from_department, set_warehouse = frappe.db.get_value(
		"Material Request", source_name, ["set_from_warehouse", "set_warehouse"]
	)

	check_frm_warehus_type = None
	if from_department:
		check_frm_warehus_type = frappe.db.get_value(
			"Warehouse", from_department, "warehouse_type"
		)

	if not in_transit_warehouse:
		frappe.throw(_("Transit warehouse is not mentioned in Target Warehouse"))

	ste_doc = make_stock_entry(source_name)
	if not getattr(ste_doc, "employee", None):
		ste_doc.add_to_transit = 1

	stock_entry_type = frappe.db.get_value(
		"Transfer Type", transfer_type, "stock_entry_type"
	)
	if not stock_entry_type:
		frappe.throw(
			_("Please specify a Stock Entry Type for the selected Transfer Type.")
		)

	if ste_doc.items and ste_doc.items[0].customer:
		ste_doc.stock_entry_type = "Customer Goods Transfer"
	else:
		if (
			check_frm_warehus_type
			and to_department
			and check_frm_warehus_type == "Consumables"
			and warehouse_type == "Consumables"
		):
			ste_doc.stock_entry_type = "Consumables Issue to  Department"
			ste_doc.to_warehouse = set_warehouse
		else:
			ste_doc.stock_entry_type = stock_entry_type
			ste_doc.to_warehouse = in_transit_warehouse
			ste_doc.to_department = to_department

	if mnfr and pmo:
		pmo_doc = frappe.get_value(
			"Parent Manufacturing Order",
			pmo,
			[
				"customer_sample",
				"customer_voucher_no",
				"customer_gold",
				"customer_diamond",
				"customer_stone",
				"customer_good",
				"customer",
			],
			as_dict=True,
		)

		if pmo_doc and all(
			[
				pmo_doc.customer_sample,
				pmo_doc.customer_voucher_no,
				pmo_doc.customer_gold,
				pmo_doc.customer_diamond,
				pmo_doc.customer_stone,
				pmo_doc.customer_good,
			]
		):
			ste_doc.inventory_type = "Customer Goods"
			ste_doc.customer = pmo_doc.customer
			for row in ste_doc.items:
				row.inventory_type = "Customer Goods"
				row.customer = pmo_doc.customer

	for row in ste_doc.items:
		if ste_doc.stock_entry_type == "Consumables Issue to  Department":
			row.t_warehouse = set_warehouse
		else:
			row.t_warehouse = in_transit_warehouse

	return ste_doc


@frappe.whitelist()
def create_stock_entry(self, method):
	validate_gemstone_alternative_items(self)

	if (
		self.workflow_state != "Material Reserved"
		or self.custom_reserve_se
		or not self.manufacturing_order
	):
		return

	# Refuse before the reserve entry is built: it moves the stone, and a request refused only
	# at submit was left holding the reserved stock.
	refuse_customer_grade_diamond(
		_diamond_order(self.manufacturing_order),
		self.items,
		pmo_name=self.manufacturing_order,
	)

	se_doc = frappe.new_doc("Stock Entry")
	se_doc.company = self.company

	stock_entry_type = frappe.db.get_value(
		"Transfer Type", self.custom_transfer_type, "stock_entry_type"
	)
	if not stock_entry_type:
		frappe.throw(
			_("Please specify a Stock Entry type for the selected Transfer type.")
		)

	se_doc.stock_entry_type = stock_entry_type
	se_doc.purpose = "Material Transfer"
	# Every row lands in the department's Reserve warehouse, never a Transit one, and
	# ERPNext rejects add_to_transit on a non-Transit target. Nothing reads this entry as
	# an outgoing transit leg either: the follow-up transfers copy it and re-route rows.
	# The 0 alone does not survive a Transfer Type whose Stock Entry Type carries
	# add_to_transit (the fetch treats 0 as empty); the flag holds it through
	# normalize_add_to_transit.
	se_doc.add_to_transit = 0
	se_doc.flags.no_transit = True

	# Rows nearly always share a handful of source warehouses, so each distinct one is
	# resolved once rather than costing two queries on every row. The two lookups are
	# memoised separately because the reserve warehouse depends only on the department:
	# several source warehouses in the same department then share one resolution. That
	# second query filters on disabled/department/warehouse_type, none of which is indexed
	# on tabWarehouse, so it is the expensive half and worth collapsing hardest.
	department_map = {}
	reserve_warehouse_map = {}
	source_warehouse_map = {}

	for row in self.items:
		# Source Warehouse is hidden on anything but a Material Transfer request, so only
		# rows written by the Parent Manufacturing Order carry one; a row typed into the
		# grid afterwards has it blank and no way for the user to fill it. Fall back to
		# the request's own department, which the PMO derives from that very field, and
		# from there to the department's Raw Material warehouse -- the warehouse the
		# populated rows point at anyway.
		if row.from_warehouse and row.from_warehouse not in department_map:
			department_map[row.from_warehouse] = frappe.db.get_value(
				"Warehouse", row.from_warehouse, "department"
			)

		department = department_map.get(row.from_warehouse) or self.custom_department

		if not department:
			frappe.throw(
				_(
					"Row {0} ({1}): could not determine a department. Set Source Warehouse on the row, or Department on this Material Request."
				).format(row.idx, row.item_code)
			)

		s_warehouse = row.from_warehouse

		if not s_warehouse:
			if department not in source_warehouse_map:
				source_warehouse_map[department] = frappe.db.get_value(
					"Warehouse",
					{
						"disabled": 0,
						"department": department,
						"warehouse_type": "Raw Material",
					},
					"name",
				)

			s_warehouse = source_warehouse_map[department]

			if not s_warehouse:
				frappe.throw(
					_(
						"Row {0} ({1}): Source Warehouse is not set and no Raw Material warehouse exists for department {2}."
					).format(row.idx, row.item_code, department)
				)

			row.from_warehouse = s_warehouse

		if department not in reserve_warehouse_map:
			t_warehouse = frappe.db.get_value(
				"Warehouse",
				{"disabled": 0, "department": department, "warehouse_type": "Reserve"},
				"name",
			)

			if not t_warehouse:
				frappe.throw(
					_(
						"Row {0} ({1}): Reserve warehouse not found for department {2}."
					).format(row.idx, row.item_code, department)
				)

			reserve_warehouse_map[department] = t_warehouse

		t_warehouse = reserve_warehouse_map[department]

		se_doc.append(
			"items",
			{
				"material_request": self.name,
				"material_request_item": row.name,
				"s_warehouse": s_warehouse,
				"t_warehouse": t_warehouse,
				"item_code": row.custom_alternative_item or row.item_code,
				"qty": row.qty,
				"inventory_type": row.inventory_type,
				"customer": row.customer,
				"batch_no": row.batch_no,
				"pcs": row.pcs,
				"cost_center": row.cost_center,
				"sub_setting_type": row.custom_sub_setting_type,
				"use_serial_batch_fields": True,
				"custom_parent_manufacturing_order": self.manufacturing_order,
				# Carried explicitly, not left to the ``fetch_from: item_code.variant_of``
				# on Stock Entry Detail. That fetch runs in ``validate``, but this entry's
				# batches are allocated one step earlier in ``before_validate``
				# (``update_batches`` -> ``get_fifo_batches``), which needs the letter to
				# decide whether the row draws the CUSTOMER's stones. Without it every
				# customer-diamond / customer-gemstone reserve silently took company stock.
				# ``get_fifo_batches`` also falls back to the Item master, so this is the
				# belt to that braces -- it additionally makes the stored row self-describing.
				"custom_variant_of": row.custom_variant_of,
			},
		)

	se_doc.flags.throw_batch_error = True
	se_doc.save()
	self.custom_reserve_se = se_doc.name
	se_doc.submit()

	frappe.msgprint(_("Reserved Stock Entry {0} has been created").format(se_doc.name))


@frappe.whitelist()
def get_reservation_warehouses(manufacturer):
	"""``{variant: target_warehouse}`` for the desk form's set_warehouse auto-fill."""
	return get_variant_warehouse_map(manufacturer)


@frappe.whitelist()
def get_item_details(args, for_update=False):
	if isinstance(args, str):
		args = json.loads(args)

	Item = frappe.qb.DocType("Item")
	ItemDefault = frappe.qb.DocType("Item Default")

	item_data = (
		frappe.qb.from_(Item)
		.left_join(ItemDefault)
		.on(
			(Item.name == ItemDefault.parent)
			& (ItemDefault.company == args.get("company"))
		)
		.select(
			Item.name,
			Item.stock_uom,
			Item.description,
			Item.image,
			Item.item_name,
			Item.item_group,
			Item.has_batch_no,
			Item.sample_quantity,
			Item.has_serial_no,
			Item.allow_alternative_item,
			ItemDefault.expense_account,
			ItemDefault.buying_cost_center,
		)
		.where(
			(Item.name == args.get("item_code"))
			& (Item.disabled == 0)
			& (
				(Item.end_of_life.isnull())
				| (Item.end_of_life < "1900-01-01")
				| (Item.end_of_life > nowdate())
			)
		)
	).run(as_dict=True)

	if not item_data:
		frappe.throw(
			_("Item {0} is inactive or its end-of-life has been reached.").format(
				args.get("item_code")
			)
		)

	item = item_data[0]

	return frappe._dict(
		{
			"uom": item.stock_uom,
			"stock_uom": item.stock_uom,
			"description": item.description,
			"image": item.image,
			"item_name": item.item_name,
			"qty": args.get("qty"),
			"transfer_qty": args.get("qty"),
			"conversion_factor": 1,
			"actual_qty": 0,
			"basic_rate": 0,
			"has_serial_no": item.has_serial_no,
			"has_batch_no": item.has_batch_no,
			"sample_quantity": item.sample_quantity,
			"expense_account": item.expense_account,
		}
	)


#: May submit a customer-diamond order's Material Request for a grade other than the one ordered.
#: Created by ``patches.add_mr_diamond_substitution_fields``.
DIAMOND_SUBSTITUTION_APPROVER_ROLE = "Diamond Substitution Approver"


def _diamond_order(pmo):
	"""The Parent Manufacturing Order fields the diamond grade rules read."""
	return frappe.db.get_value(
		"Parent Manufacturing Order",
		pmo,
		["is_customer_diamond", "diamond_grade", "sales_type"],
		as_dict=True,
	)


def validate_customer_diamond_grade(doc, method=None):
	"""``before_submit``: a customer-diamond order gets the grade it ordered, or an approved substitute (F11).

	KLHGX62F1119's PMO is a customer-diamond order for grade MH12A. Its diamond Material Request
	was edited to the company's 6B before submit -- the customer was charged for a company stone
	at a mark-up -- and nothing recorded who allowed it. On kg-gk 3 submitted Material Requests on
	customer-diamond orders carry a grade other than the order's.

	A diamond row whose Diamond Grade differs from ``Parent Manufacturing Order.diamond_grade``
	is refused unless a Diamond Substitution Approver records a reason, and the approver is
	stamped on the request. Ownership of the stone that is then issued is a separate question,
	answered by its batch (F5).
	"""
	pmo = doc.get("manufacturing_order")
	if not pmo:
		return

	order = _diamond_order(pmo)
	doc.custom_diamond_substitution_by = None
	# OR08/HY06: a company-diamond Outright or Hybrid order may not reserve a Customer Diamond
	# Quality grade. No substitution approval lifts this: it is the wrong owner's stone class.
	refuse_customer_grade_diamond(order, doc.get("items") or [], pmo_name=pmo)
	if not order or not order.is_customer_diamond or not order.diamond_grade:
		return

	item_codes = {row.item_code for row in doc.get("items") or [] if row.item_code}
	grades = (
		{
			attr.parent: attr.attribute_value
			for attr in frappe.get_all(
				"Item Variant Attribute",
				filters={
					"parent": ["in", list(item_codes)],
					"attribute": "Diamond Grade",
				},
				fields=["parent", "attribute_value"],
			)
		}
		if item_codes
		else {}
	)

	substituted = [
		(row.idx, row.item_code, grades[row.item_code])
		for row in doc.get("items") or []
		if grades.get(row.item_code) and grades[row.item_code] != order.diamond_grade
	]
	if not substituted:
		return

	reason = (doc.get("custom_diamond_substitution_reason") or "").strip()
	if reason and DIAMOND_SUBSTITUTION_APPROVER_ROLE in frappe.get_roles():
		doc.custom_diamond_substitution_by = frappe.session.user
		return

	frappe.throw(
		_(
			"{0} is a customer-diamond order for grade {1}, but this request asks for {2}. A {3} "
			"may submit it after entering a Diamond Substitution Reason."
		).format(
			frappe.bold(pmo),
			frappe.bold(order.diamond_grade),
			", ".join(
				_("row {0}: {1} ({2})").format(idx, item, grade)
				for idx, item, grade in substituted
			),
			frappe.bold(DIAMOND_SUBSTITUTION_APPROVER_ROLE),
		),
		title=_("Customer Diamond Substituted"),
	)
