# Copyright (c) 2023, Nirali and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt

from jewellery_erpnext.jewellery_erpnext.doctype.tree_number import (
	tree_material_balance as tree_balance,
)
from jewellery_erpnext.jewellery_erpnext.doctype.tree_number.tree_utils import (
	get_computed_gold_wt,
	get_flask_weights,
)
from jewellery_erpnext.permissions import require_doctype_perm


class TreeNumber(Document):
	def validate(self):
		# Snapshot the persisted violations BEFORE recomputing, so validate_row_balance can tell
		# a pre-existing over-draw (historical data, must stay openable) from a new one.
		previous_violations = tree_balance.stored_row_violations(self)
		self.calculate_tree_details()
		self.calculate_flask_details()
		self.calculate_material_pending()
		tree_balance.validate_row_balance(self, previous_violations=previous_violations)
		# Defence in depth for the same-metal rule: the Issue Material button is the only path
		# that can add a ledger row, but a direct API write bypasses it. Every live row already
		# matches its tree, so this needs no non-worsening escape hatch.
		tree_balance.validate_material_details_metal(self)

	def calculate_tree_details(self):
		"""Wax tree weight -> computed gold weight using the KT conversion factor."""
		self.computed_gold_wt = get_computed_gold_wt(
			self.manufacturer, self.metal_touch, self.tree_wax_wt
		)

	def calculate_flask_details(self):
		"""Powder weight -> water / boric / special powder weights."""
		weights = get_flask_weights(
			self.manufacturer, self.powder_wt, self.is_wax_setting
		)
		self.water_weight = weights["water_weight"]
		if self.is_wax_setting:
			self.boric_powder_weight = weights["boric_powder_weight"]
			self.special_powder_weight = weights["special_powder_weight"]
		else:
			self.boric_powder_weight = 0
			self.special_powder_weight = 0

	def calculate_material_pending(self):
		"""Pending Qty = Issue Qty - Receive Qty - Loss Qty per material row, and the
		derived half of the receive provenance split.

		THE single writer of ``pending_qty`` — ``validate`` runs on every save, so whatever the
		Issue/Receive paths compute is re-derived here. Keeping one writer is what stops the four
		call paths drifting apart again.

		Deliberately UNFLOORED for casting trees too. The old floor was there to hide the negative
		left by a receive booked against a tree that was never issued; now that the receive itself
		is capped at what the tree holds, a negative can only mean historical over-draw — which
		must stay visible for the audit rather than being silently clamped to zero.
		"""
		precision = tree_balance.qty_precision()
		for row in self.material_details:
			tree_balance.recompute_row_pending(row, precision)
			# manual_receive_qty is derived, not accumulated, so the two provenance
			# halves always sum back to receive_qty. See derive_manual_receive.
			tree_balance.derive_manual_receive(row, precision)

	def after_insert(self):
		counter = cint(frappe.db.sql("select max(counter) from `tabTree Number`")[0][0])
		self.db_set("counter", counter + 1)

	@frappe.whitelist()
	def issue_material(self, item_code, qty, source_warehouse=None):
		"""Issue material into this (standalone) tree's MSL warehouse via a Material Transfer SE."""
		from jewellery_erpnext.jewellery_erpnext.doctype.tree_number.doc_events.tree_stock_entry import (
			issue_material as _issue_material,
		)

		return _issue_material(self, item_code, qty, source_warehouse)

	@frappe.whitelist()
	def receive_material(self, rows):
		"""Receive / book loss for this tree via a Material Transfer SE."""
		from jewellery_erpnext.jewellery_erpnext.doctype.tree_number.doc_events.tree_stock_entry import (
			receive_material as _receive_material,
		)

		return _receive_material(self, rows)

	@frappe.whitelist()
	def submit_tree(self):
		"""Finalize a received tree: write off any remaining pending as loss, then lock it at
		'Submitted' (no further Issue/Receive).

		Allowed once the tree has had SOME receive activity — status 'Received' OR 'Partially
		Received'. A never-received tree ('Issued'/'Draft') cannot be submitted (reverse or receive
		it first). When the tree is only Partially Received, the leftover pending on each row is
		booked as loss to the department Scrap warehouse — a 'Process Loss' entry that mirrors the
		Receive button's loss leg (consume metal @ MSL, produce the ML variant @ Scrap) — so the
		ledger balances to pending 0 before the tree locks. 'Submitted' is a manual, terminal,
		code-driven state; once set, issue_material / receive_material / update_tree_on_receive all
		refuse to touch the tree.
		"""
		from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.tree_casting import (
			lock_tree,
		)

		frappe.has_permission("Tree Number", "write", self, throw=True)
		# Parent control row first (lock_order position 1) — receive_material below takes Series
		# and Bin locks, so the tree must already be held before it runs.
		lock_tree(self.name)
		if tree_balance.tree_status(self) not in ("Received", "Partially Received"):
			frappe.throw(
				_(
					"Tree {0} can be submitted only after material has been received "
					"(status Received or Partially Received)."
				).format(self.name)
			)

		# The casting work behind the tree has to be done before the tree is locked.
		unfinished = frappe.get_all(
			"Manufacturing Operation",
			filters={"tree_number": self.name, "status": ["!=", "Finished"]},
			fields=["name", "status"],
			order_by="name asc",
		)
		if unfinished:
			frappe.throw(
				_(
					"Tree {0} cannot be submitted until its Manufacturing Operation(s) are "
					"Finished: {1}."
				).format(
					self.name,
					", ".join(f"{op.name} ({op.status})" for op in unfinished),
				),
				title=_("Manufacturing Operation Not Finished"),
			)

		eps = tree_balance.pending_eps()

		# Re-derive pending from the quantities before judging it. The stored column cannot be
		# trusted here: rows written before the floor was removed persisted pending 0 on a ledger
		# that is really over-drawn, so reading it straight would wave those trees through.
		self.calculate_material_pending()

		# An over-drawn row cannot be written off — the leftover selection below only picks up
		# POSITIVE pending, so a negative one would slip through and the tree would lock with a
		# permanently broken ledger and no correction path.
		over_drawn = [md for md in self.material_details if flt(md.pending_qty) < -eps]
		if over_drawn:
			frappe.throw(
				_(
					"Tree {0} cannot be submitted: {1} has been received/lost beyond what was "
					"issued (pending {2}). Reconcile the ledger before locking the tree."
				).format(
					self.name,
					", ".join(md.item_code for md in over_drawn),
					", ".join(str(flt(md.pending_qty)) for md in over_drawn),
				),
				title=_("Tree Ledger Over-Drawn"),
			)

		# Write off any remaining pending (above the dust tolerance) as loss so the ledger balances
		# to pending 0 before the tree locks. Reuses receive_material's loss leg (Process Loss SE +
		# ledger update + canonical lock ordering); it saves the tree with the updated ledger/status.
		leftover = [
			{"item_code": md.item_code, "loss_qty": flt(md.pending_qty)}
			for md in self.material_details
			if flt(md.pending_qty) > eps
		]
		if leftover:
			from jewellery_erpnext.jewellery_erpnext.doctype.tree_number.doc_events.tree_stock_entry import (
				receive_material as _receive_material,
			)

			_receive_material(self, leftover)

		self.status = "Submitted"
		self.save(ignore_permissions=True)

	@frappe.whitelist()
	def reverse_tree_stock_entries(self):
		"""Cancel the tree's Issue SEs + reset the ledger (unwind a mis-issue). Only allowed
		BEFORE any receive activity — mirrors unlink_tree_on_issue_cancel. This blocks reversing
		a tree whose casting EIR already physically received (which would cancel the Source->MSL
		SE against a drained MSL -> negative stock) or desync a received tree from a live EIR."""
		from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.tree_casting import (
			lock_tree,
		)

		frappe.has_permission("Tree Number", "write", self, throw=True)
		lock_tree(self.name)
		if any(
			flt(r.receive_qty) or flt(r.loss_qty) for r in self.material_details
		) or (self.status in ("Partially Received", "Received", "Submitted")):
			frappe.throw(
				_(
					"Cannot reverse Tree {0}: material has already been received. Cancel the "
					"receive Employee IR(s) first."
				).format(self.name)
			)
		from jewellery_erpnext.jewellery_erpnext.doctype.tree_number.doc_events.tree_stock_entry import (
			cancel_tree_stock_entries,
		)

		cancelled = cancel_tree_stock_entries(self)
		# Zero the issue ledger so the tree can be re-issued cleanly. Status is then derived, not
		# asserted: an emptied ledger is "Draft", never "Issued" — nothing is on the tree any more.
		for md in self.material_details:
			md.issue_qty = 0
			md.pending_qty = 0
			# wo_received_gross_wt has to be cleared here too. The guard above only
			# refuses a reversal when receive_qty or loss_qty is set, and a casting
			# receive that returns LESS than it took out draws nothing from the tree --
			# so it leaves receive_qty at 0 while still recording a gross weight. Left
			# behind, the Material Balance table would report metal received against a
			# tree whose ledger reads issued 0 / received 0 / pending 0.
			md.wo_received_gross_wt = 0
			md.wo_receive_qty = 0
		self.status = tree_balance.tree_status(self)
		self.save(ignore_permissions=True)
		return cancelled


@frappe.whitelist()
def get_batch_balance(tree_number):
	"""HTML for the form's Batch-wise Balance section. Read-only; see ``tree_batch_balance``.

	Takes the name and reads the saved tree rather than running as a doc method: a doc method is
	sent the form's copy and refuses it once someone else has saved the tree, which would turn a
	view into an error.
	"""
	from jewellery_erpnext.jewellery_erpnext.doctype.tree_number.tree_batch_balance import (
		render_tree,
	)

	tree = frappe.get_doc("Tree Number", tree_number)
	tree.check_permission("read")
	return render_tree(tree)


# --- Tree Number Summary: work orders issued / received / pending --------------------------------
#
# Worked out from the Employee IRs on every call; nothing is stored, so there is nothing to drift.
#
# Issued -- the work orders on the tree's own Issue Employee IR (``Tree Number.employee_ir``). One
# casting Issue builds exactly one tree and cancelling it deletes the tree, so that document IS the
# issued set. ``Employee IR Operation.tree_number`` is not used for it: Issues submitted before the
# row stamp existed (240 of 450 trees on kggk-dummy) carry no tree on their rows.
#
# Received -- work orders on a submitted Receive Employee IR of the tree's own operation (Casting)
# whose row is pinned to this tree. ``tree_number`` travels with the work order into every later
# operation (Hammer, Pre Polish, Setting ... ~35k rows), so a Receive at another operation is not
# the tree coming back and must not be counted.
#
# Pending -- issued and not yet received, per work order (a repeat receive counts once).

WO_STATUS_RECEIVED = "Received"
WO_STATUS_PENDING = "Pending"


@frappe.whitelist()
def get_work_order_summary(tree_number):
	"""Issued / Received / Pending work orders for the form's Tree Number Summary section.

	Read-only. Takes the name for the same reason as ``get_batch_balance``.
	"""
	tree = frappe.get_doc("Tree Number", tree_number)
	tree.check_permission("read")
	issued_rows = _tree_issued_rows(tree.employee_ir)
	mwos = sorted({row["manufacturing_work_order"] for row in issued_rows})
	receive_rows = _tree_receive_rows(tree.name, tree.operation, mwos)
	return build_work_order_summary(issued_rows, receive_rows)


def build_work_order_summary(issued_rows, receive_rows):
	"""Pure: issued rows + casting receive rows -> ``{issued, received, pending, work_orders}``.

	``issued_rows``: dicts with ``manufacturing_work_order``, ``item_code``.
	``receive_rows``: dicts with ``manufacturing_work_order``, ``receive_eir``, ``received_on``,
	``received_gross_wt_with_finding``.
	A work order is counted once however many rows name it. A receive for a work order that is not
	on the Issue is ignored -- the tree's counts can never add up to more than it issued.
	"""
	issued = {}
	for row in issued_rows or ():
		mwo = row.get("manufacturing_work_order")
		if mwo and mwo not in issued:
			issued[mwo] = row

	first_receive = {}
	for row in receive_rows or ():
		mwo = row.get("manufacturing_work_order")
		if mwo not in issued:
			continue
		current = first_receive.get(mwo)
		if current is None or _receive_sort_key(row) < _receive_sort_key(current):
			first_receive[mwo] = row

	work_orders = []
	for mwo, row in issued.items():
		receive = first_receive.get(mwo) or {}
		work_orders.append(
			{
				"manufacturing_work_order": mwo,
				"item_code": row.get("item_code"),
				"status": WO_STATUS_RECEIVED if receive else WO_STATUS_PENDING,
				"receive_eir": receive.get("receive_eir"),
				"received_on": receive.get("received_on"),
				# The Issue side carries no weight (a casting Issue goes out as wax), so the only
				# gross weight there is to show is what came back -- findings repacked out of the
				# tree on the Receive (finding_wt1 / finding_wt2) included.
				"received_gross_wt_with_finding": receive.get("received_gross_wt_with_finding"),
			}
		)
	# Pending first: that is the list the user opens the dialog for.
	work_orders.sort(
		key=lambda d: (d["status"] != WO_STATUS_PENDING, d["manufacturing_work_order"])
	)

	received = len(first_receive)
	return {
		"issued": len(issued),
		"received": received,
		"pending": len(issued) - received,
		"work_orders": work_orders,
	}


def _receive_sort_key(row):
	# Earliest receive wins; one without a timestamp sorts last instead of failing a None compare.
	received_on = row.get("received_on")
	return (received_on is None, str(received_on or ""), row.get("receive_eir") or "")


def _tree_issued_rows(issue_eir):
	if not issue_eir:
		return []
	# Filtered on ``parent`` (indexed). docstatus/type guard a tree whose link was hand-edited.
	return frappe.db.sql(
		"""
		SELECT eiro.manufacturing_work_order, mwo.item_code
		FROM `tabEmployee IR Operation` eiro
		JOIN `tabEmployee IR` eir ON eir.name = eiro.parent
		LEFT JOIN `tabManufacturing Work Order` mwo ON mwo.name = eiro.manufacturing_work_order
		WHERE eiro.parent = %(eir)s
		  AND eiro.parenttype = 'Employee IR'
		  AND eir.docstatus = 1
		  AND eir.type = 'Issue'
		  AND IFNULL(eiro.manufacturing_work_order, '') != ''
		ORDER BY eiro.idx
		""",
		{"eir": issue_eir},
		as_dict=True,
	)


def _tree_receive_rows(tree_name, operation, mwos):
	if not (tree_name and operation and mwos):
		return []
	# Driven by the issued work orders so it can use manufacturing_work_order_index;
	# Employee IR Operation.tree_number has no index.
	# Receive Gross Wt + Finding is summed from its parts rather than read from the stored
	# received_gross_wt_with_finding, so a Receive submitted before that field existed shows the
	# same total. Same formula as precision.received_gross_wt_with_finding.
	return frappe.db.sql(
		"""
		SELECT eiro.manufacturing_work_order, eir.name AS receive_eir, eir.date_time AS received_on,
			ROUND(
				IFNULL(eiro.received_gross_wt, 0) + IFNULL(eiro.finding_wt1, 0)
				+ IFNULL(eiro.finding_wt2, 0),
				3
			) AS received_gross_wt_with_finding
		FROM `tabEmployee IR Operation` eiro
		JOIN `tabEmployee IR` eir ON eir.name = eiro.parent
		WHERE eiro.manufacturing_work_order IN %(mwos)s
		  AND eiro.parenttype = 'Employee IR'
		  AND eiro.tree_number = %(tree)s
		  AND eir.docstatus = 1
		  AND eir.type = 'Receive'
		  AND eir.operation = %(operation)s
		""",
		{"mwos": tuple(mwos), "tree": tree_name, "operation": operation},
		as_dict=True,
	)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def tree_metal_item_query(doctype, txt, searchfield, start, page_len, filters):
	"""Items issuable to a tree: same Metal Type, Metal Touch and Metal Purity.

	Powers the Issue Material dialog's Item field. Convenience only -- the load-bearing check is
	``tree_material_balance.validate_item_matches_tree_metal`` on the server. A tree with no metal
	set (the bare ones Main Slip creates) is left unfiltered, matching the guard.

	Metal COLOUR is deliberately not filtered: a multicolour tree holds one row per colour.
	"""
	require_doctype_perm("Item", "select")
	tree = frappe.db.get_value(
		"Tree Number",
		(filters or {}).get("tree_number"),
		["metal_type", "metal_touch", "metal_purity"],
		as_dict=True,
	)
	wanted = tree_balance.tree_metal_attributes(tree) if tree else {}

	conditions = ["i.disabled = 0", "i.name like %(txt)s"]
	values = {"txt": f"%{txt}%", "start": start, "page_len": page_len}
	for idx, (attribute, value) in enumerate(wanted.items()):
		# One EXISTS per attribute: an item must carry ALL of them, and a plain join would
		# multiply rows instead of intersecting them.
		conditions.append(
			f"""EXISTS (SELECT 1 FROM `tabItem Variant Attribute` a{idx}
				WHERE a{idx}.parent = i.name
				  AND a{idx}.attribute = %(attr{idx})s
				  AND a{idx}.attribute_value = %(val{idx})s)"""
		)
		values[f"attr{idx}"] = attribute
		values[f"val{idx}"] = value

	return frappe.db.sql(
		f"""SELECT i.name, i.item_name FROM `tabItem` i
			WHERE {" AND ".join(conditions)}
			ORDER BY i.name LIMIT %(start)s, %(page_len)s""",
		values,
	)
