"""One-off: undo the loss a duplicate Employee IR Receive booked, and give the pieces their metal back.

A stale draft Receive submitted after another Receive of the same operations books the
karigar's loss a second time (EMP-IR-Labh-2026-62146 after 62150, 17 Nov 2026). The
second Process Loss entry takes the metal out of WIP into the karigar's warehouse, and its
MOP Log rows put the loss on orphan operations. The Tagging work order then seeds its
opening from the sum of every live MOP Log change, so the Serial Number Creator consumes
less metal than the piece holds and its FG BOM is short by the same amount.

This script corrects one such pair. It never takes a number from the operator: every
quantity and value is read from the documents or computed by ERPNext and the app's own code.

  1. Cancel the duplicate's Process Loss entry. The metal returns to WIP and the karigar is
     no longer charged.
  2. Mark the duplicate's MOP Log rows cancelled and recompute those operations, as the
     Employee IR cancel does. The Employee IR itself is NOT cancelled: its cancel would
     rewind the work orders onto operations the original Receive already moved past.
     Then delete the "Not Started" next operations the duplicate minted, as its cancel
     would, only when nothing points at them any more.
  3. Re-seed each Tagging operation's opening rows with the work order's own query.
  4. Add the metal (and any finding the duplicate charged) to each finished serial with one
     Repack entry (serial out, metal out, same serial in). ERPNext values the serial at its
     old value plus the metal's value.
  5. Rebuild each FG BOM with the Serial Number Creator's own builder, repoint the
     Tracking BOM, and deactivate the short BOM.
  6. Check, item by item, that the operation balance, the new BOM and what is now in the
     serial agree, that the duplicate's loss batches are empty and that WIP is back where
     it started.

The serial and its stamping number are kept. Anything that fails a check rolls back.
Run outside the EOD sync window (Stock Entry refuses to cancel while it runs).

NOT registered in patches.txt; run it manually, always naming the pair. Dry run (does
everything, prints, rolls back):

    bench --site <site> execute \
        jewellery_erpnext.patches.correct_duplicate_employee_ir_receive.execute \
        --kwargs "{'duplicate': 'EMP-IR-Labh-2026-81755', 'original': 'EMP-IR-Labh-2026-81756'}"

Apply: the same with ``'dry_run': False`` added to the kwargs.

Without bench access (Frappe Cloud), run it from System Console as a System Manager. It
returns everything the script prints; leave the console's Commit box off (the script commits
itself only when ``dry_run=0`` and every check passed):

    print(frappe.call(
        "jewellery_erpnext.patches.correct_duplicate_employee_ir_receive.run",
        duplicate="<EIR>", original="<EIR>", dry_run=1,
    ))
"""

import contextlib
import io

import frappe
from erpnext.stock.doctype.batch.batch import get_batch_qty
from frappe.utils import cint, flt

TOLERANCE = 0.001


class Refused(Exception):
	pass


@frappe.whitelist(methods=["POST"])
def run(duplicate, original, dry_run=1):
	"""System Console entry point: the same correction, returning its printed report.

	No defaults for the pair, so a console call always names the Receives it corrects. A dry
	run unless ``dry_run`` is explicitly 0.
	"""
	frappe.only_for("System Manager")
	if not duplicate or not original:
		frappe.throw("Give both the duplicate and the original Employee IR.")
	out = io.StringIO()
	with contextlib.redirect_stdout(out):
		ok = execute(
			duplicate=duplicate, original=original, dry_run=bool(cint(dry_run))
		)
	return f"{out.getvalue()}RESULT: {'OK' if ok else 'NOT APPLIED'}"


def execute(duplicate=None, original=None, dry_run=True):
	frappe.db.rollback()
	real_commit, real_begin, real_enqueue = (
		frappe.db.commit,
		frappe.db.begin,
		frappe.enqueue,
	)
	blocked = {"commit": 0, "enqueue": 0}

	def _no_commit(*args, **kwargs):
		blocked["commit"] += 1

	def _no_enqueue(*args, **kwargs):
		blocked["enqueue"] += 1

	# One transaction for the whole correction: nested hooks must not commit half of it.
	frappe.db.commit = _no_commit
	frappe.db.begin = lambda *args, **kwargs: None
	if dry_run:
		frappe.enqueue = _no_enqueue

	ok = False
	try:
		if not duplicate or not original:
			raise Refused("name both the duplicate and the original Employee IR")
		print(f"Duplicate {duplicate}, original {original}, dry_run={bool(dry_run)}")
		plan = _plan(duplicate, original)
		_print_plan(plan)
		before = _snapshot(plan)
		_correct(plan)
		after = _snapshot(plan)
		ok = _check(plan, before, after)
	except Refused as e:
		print(f"REFUSED, nothing changed: {e}")
	except Exception as e:
		# Anything unexpected (e.g. a link check) rolls back the same way and is reported.
		print(f"ERROR, nothing changed: {type(e).__name__}: {e}")
		print(frappe.get_traceback())
	finally:
		frappe.db.commit, frappe.db.begin, frappe.enqueue = (
			real_commit,
			real_begin,
			real_enqueue,
		)
		if ok and not dry_run:
			frappe.db.commit()
			print("COMMITTED.")
		else:
			frappe.db.rollback()
			print(
				"DRY RUN: rolled back."
				if ok
				else "Checks failed or refused: rolled back.",
				f"(intercepted {blocked['commit']} nested commit(s), {blocked['enqueue']} job(s))",
			)
	return ok


# --------------------------------------------------------------------------- plan


def _plan(duplicate, original):
	from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.loss_stock_entry import (
		PROCESS_LOSS_SE_TYPE,
	)

	dup, orig = (frappe.get_doc("Employee IR", n) for n in (duplicate, original))
	for d in (dup, orig):
		if d.docstatus != 1 or d.type != "Receive":
			raise Refused(f"{d.name} is not a submitted Receive")
	dup_mops = {r.manufacturing_operation for r in dup.employee_ir_operations}
	if dup_mops != {r.manufacturing_operation for r in orig.employee_ir_operations}:
		raise Refused(f"{dup.name} and {orig.name} do not receive the same operations")

	loss_ses = frappe.get_all(
		"Stock Entry",
		{
			"employee_ir": dup.name,
			"docstatus": 1,
			"stock_entry_type": PROCESS_LOSS_SE_TYPE,
		},
		pluck="name",
	)
	if not loss_ses:
		raise Refused(f"{dup.name} has no submitted {PROCESS_LOSS_SE_TYPE} entry")

	log_rows = frappe.get_all(
		"MOP Log",
		{"voucher_type": "Employee IR", "voucher_no": dup.name, "is_cancelled": 0},
		["name", "manufacturing_operation"],
	)
	if not log_rows:
		raise Refused(f"{dup.name} has no live MOP Log rows")

	pieces = {}  # metal work order -> piece
	for se_name in loss_ses:
		for row in frappe.get_doc("Stock Entry", se_name).items:
			if row.manufacturing_operation not in dup_mops:
				raise Refused(
					f"{se_name} row {row.idx} is not on an operation of {dup.name}"
				)
			mwo = row.custom_manufacturing_work_order
			if not mwo:
				raise Refused(f"{se_name} row {row.idx} has no work order")
			piece = pieces.setdefault(
				mwo,
				frappe._dict(
					metal_mwo=mwo, duplicate=dup.name, add=[], loss_batches=[]
				),
			)
			if row.s_warehouse and not row.t_warehouse:
				piece.add.append(
					frappe._dict(
						item_code=row.item_code,
						batch_no=row.batch_no,
						qty=row.qty,
						warehouse=row.s_warehouse,
					)
				)
			elif row.t_warehouse and not row.s_warehouse:
				held = flt(get_batch_qty(row.batch_no, row.t_warehouse, row.item_code))
				if held + TOLERANCE < flt(row.qty):
					raise Refused(
						f"loss batch {row.batch_no} holds {held} in {row.t_warehouse}, needs {row.qty}: already used"
					)
				piece.loss_batches.append(
					frappe._dict(
						item_code=row.item_code,
						batch_no=row.batch_no,
						qty=row.qty,
						warehouse=row.t_warehouse,
					)
				)

	for piece in pieces.values():
		pmo = frappe.db.get_value(
			"Manufacturing Work Order", piece.metal_mwo, "manufacturing_order"
		)
		fg_mwo = frappe.db.get_value(
			"Manufacturing Work Order",
			{"manufacturing_order": pmo, "for_fg": 1, "docstatus": 1},
			["name", "manufacturing_operation"],
			as_dict=True,
		)
		if not fg_mwo:
			raise Refused(f"{pmo} has no submitted Tagging work order")
		snc = frappe.db.get_value(
			"Serial Number Creator",
			{"manufacturing_work_order": fg_mwo.name, "docstatus": 1},
			["name", "fg_serial_no", "fg_bom"],
			as_dict=True,
		)
		if not snc or not snc.fg_serial_no or not snc.fg_bom:
			raise Refused(
				f"{fg_mwo.name} has no submitted Serial Number Creator with a serial and FG BOM"
			)
		snc_se = frappe.db.get_value(
			"Stock Entry",
			{
				"custom_serial_number_creator": snc.name,
				"docstatus": 1,
				"purpose": "Manufacture",
			},
		)
		if not snc_se:
			raise Refused(f"{snc.name} has no submitted Manufacture entry")
		serial = frappe.db.get_value(
			"Serial No",
			snc.fg_serial_no,
			["name", "status", "warehouse", "item_code", "custom_stamping_no"],
			as_dict=True,
		)
		if not serial:
			raise Refused(f"serial {snc.fg_serial_no} does not exist")
		if serial.status != "Active" or not serial.warehouse:
			raise Refused(
				f"serial {serial.name} is {serial.status}, not Active in a warehouse"
			)
		sold = frappe.db.sql(
			"""select distinct b.voucher_type from `tabSerial and Batch Entry` e
			join `tabSerial and Batch Bundle` b on b.name = e.parent
			where e.serial_no = %s and b.docstatus = 1 and b.voucher_type != 'Stock Entry'""",
			serial.name,
			pluck=True,
		)
		if sold:
			raise Refused(f"serial {serial.name} is already on {', '.join(sold)}")
		piece.update(
			pmo=pmo,
			fg_mwo=fg_mwo.name,
			fg_mop=fg_mwo.manufacturing_operation,
			snc=snc.name,
			snc_se=snc_se,
			old_bom=snc.fg_bom,
			serial=serial,
		)

	return frappe._dict(
		duplicate=dup.name,
		loss_ses=loss_ses,
		log_rows=log_rows,
		orphans=_plan_orphans(dup),
		pieces=sorted(pieces.values(), key=lambda p: p.pmo),
	)


def _plan_orphans(dup):
	"""The next operations the duplicate minted, which nothing ever moved to.

	The duplicate's submit ran ``create_operation_for_next_op`` for every row, stamping
	``employee_ir`` with its own name. The original Receive had already moved each work
	order on, so these operations were never issued: they sit "Not Started" in the
	department and would show in its Issue picker. Removed the way the Employee IR cancel
	removes its next operation, but only when nothing points at them.
	"""
	orphans = []
	for row in dup.employee_ir_operations:
		op = frappe.db.get_value(
			"Manufacturing Operation",
			{"employee_ir": dup.name, "previous_mop": row.manufacturing_operation},
			["name", "status", "manufacturing_work_order"],
			as_dict=True,
		)
		if not op:
			raise Refused(
				f"no next operation minted by {dup.name} after {row.manufacturing_operation};"
				" check the operations by hand"
			)
		if op.status != "Not Started":
			raise Refused(
				f"{op.name} (minted by {dup.name}) is {op.status}, not Not Started"
			)
		pointer = frappe.db.get_value(
			"Manufacturing Work Order",
			op.manufacturing_work_order,
			"manufacturing_operation",
		)
		if pointer == op.name:
			raise Refused(f"{op.manufacturing_work_order} still points at {op.name}")
		after = frappe.db.get_value(
			"Manufacturing Operation", {"previous_mop": op.name}
		)
		if after:
			raise Refused(f"{after} was made from {op.name}")
		orphans.append(op.name)
	return orphans


def _print_plan(plan):
	print(
		f"Duplicate {plan.duplicate}: cancel {', '.join(plan.loss_ses)}; cancel {len(plan.log_rows)} MOP Log row(s);"
		f" delete orphan operation(s) {', '.join(plan.orphans) or 'none'}"
	)
	for p in plan.pieces:
		adds = ", ".join(f"{a.qty} {a.item_code} ({a.batch_no})" for a in p.add)
		print(
			f"  {p.pmo}: serial {p.serial.name} (stamp {p.serial.custom_stamping_no}) in {p.serial.warehouse};"
			f" add {adds}; rebuild {p.old_bom} from {p.snc}"
		)


# --------------------------------------------------------------------------- correct


def _correct(plan):
	from jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log import (
		recalculate_manufacturing_operation_weights,
	)

	# 1. the duplicate loss
	for se_name in plan.loss_ses:
		frappe.get_doc("Stock Entry", se_name).cancel()

	# 2. the duplicate's MOP Log rows, exactly as the Employee IR cancel leg does it
	frappe.db.set_value(
		"MOP Log",
		{
			"voucher_type": "Employee IR",
			"voucher_no": plan.duplicate,
			"is_cancelled": 0,
		},
		"is_cancelled",
		1,
	)
	for mop in sorted({r.manufacturing_operation for r in plan.log_rows}):
		if mop not in plan.orphans:
			recalculate_manufacturing_operation_weights(mop)

	# 2b. the operations the duplicate minted, removed as the Employee IR cancel removes them
	_delete_orphans(plan)

	for p in plan.pieces:
		_reseed_fg_opening(p)
		recalculate_manufacturing_operation_weights(p.fg_mop)
		p.repack = _add_metal_to_serial(p)
		p.new_bom = _rebuild_fg_bom(p)


def _delete_orphans(plan):
	from jewellery_erpnext.jewellery_erpnext.lock_order import update_by_primary_key

	for name in plan.orphans:
		previous = frappe.db.get_value("Manufacturing Operation", name, "previous_mop")
		carried, other = [], []
		for log in frappe.get_all(
			"MOP Log",
			{"manufacturing_operation": name, "is_cancelled": 0},
			["name", "voucher_type", "voucher_no", "qty_change", "pcs_change"],
		):
			# The balance the submit copied over from the previous operation, changing nothing
			# (MOP-2612-REL7KZ carries the post this way). Anything else means real movement.
			if (
				log.voucher_type == "Manufacturing Operation"
				and log.voucher_no == previous
				and not flt(log.qty_change)
				and not flt(log.pcs_change)
			):
				carried.append(log.name)
			else:
				other.append(log.name)
		if other:
			raise Refused(f"{name} still has {len(other)} live MOP Log row(s): {other}")
		for log_name in carried:
			frappe.db.set_value("MOP Log", log_name, "is_cancelled", 1)
		# The duplicate's own Process Loss entries (cancelled in step 1) name the orphan, e.g.
		# MAT-STE-109319's header names MOP-2612-2C5ILH; delete_doc's link check counts
		# cancelled documents too. Cleared by primary key, like the Employee IR cancel clears
		# its cancelled Department IR rows. Any other link still refuses the delete.
		_clear_cancelled_loss_links(plan.loss_ses, name, update_by_primary_key)
		# Cancelled Department IR rows naming it would fail delete_doc's link check.
		update_by_primary_key(
			"Department IR Operation",
			{"docstatus": 2, "manufacturing_operation": name},
			"manufacturing_operation",
			None,
		)
		frappe.delete_doc("Manufacturing Operation", name, ignore_permissions=1)


def _clear_cancelled_loss_links(loss_ses, orphan, update_by_primary_key):
	for doctype, parent_field in (
		("Stock Entry", "name"),
		("Stock Entry Detail", "parent"),
	):
		for df in frappe.get_meta(doctype).get_link_fields():
			if df.options != "Manufacturing Operation":
				continue
			update_by_primary_key(
				doctype,
				{parent_field: ["in", loss_ses], "docstatus": 2, df.fieldname: orphan},
				df.fieldname,
				None,
			)


def _reseed_fg_opening(p):
	"""The Tagging operation's opening rows, recomputed with the work order's own query."""
	siblings = frappe.get_all(
		"Manufacturing Work Order",
		{"manufacturing_order": p.pmo, "docstatus": 1, "name": ["!=", p.fg_mwo]},
		pluck="name",
	)
	totals = {
		(r.item_code, r.batch_no): r
		for r in frappe.db.sql(
			"""select item_code, batch_no, sum(qty_change) as total_qty, sum(pcs_change) as total_pcs
			from `tabMOP Log` where manufacturing_work_order in %s and is_cancelled = 0
			group by item_code, batch_no""",
			(tuple(siblings),),
			as_dict=True,
		)
	}
	p.reseeded = []
	for row in frappe.get_all(
		"MOP Log",
		{
			"manufacturing_operation": p.fg_mop,
			"voucher_type": "Manufacturing Work Order",
			"voucher_no": p.fg_mwo,
			"flow_index": 0,
			"is_cancelled": 0,
		},
		["name", "item_code", "batch_no", "qty_after_transaction_batch_based"],
	):
		total = totals.get((row.item_code, row.batch_no))
		if (
			not total
			or abs(flt(total.total_qty) - flt(row.qty_after_transaction_batch_based))
			<= TOLERANCE
		):
			continue
		qty = flt(total.total_qty)
		frappe.db.set_value(
			"MOP Log",
			row.name,
			{
				"qty_after_transaction_batch_based": qty,
				"qty_after_transaction": qty,
				"qty_after_transaction_item_based": qty,
			},
		)
		p.reseeded.append(
			(row.item_code, row.batch_no, row.qty_after_transaction_batch_based, qty)
		)


def _add_metal_to_serial(p):
	"""Serial out, metal out, the same serial back in: ERPNext adds the metal's value to the serial."""
	snc_se = frappe.get_doc("Stock Entry", p.snc_se)
	fg_row = next(r for r in snc_se.items if r.is_finished_item)
	se = frappe.new_doc("Stock Entry")
	se.stock_entry_type = "Repack"
	se.purpose = "Repack"
	for field in (
		"company",
		"manufacturer",
		"branch",
		"department",
		"to_department",
		"manufacturing_order",
		"manufacturing_work_order",
		"manufacturing_operation",
	):
		if se.meta.has_field(field):
			se.set(field, snc_se.get(field))
	se.remarks = (
		f"Adds the metal that duplicate Employee IR Receive {p.duplicate} wrongly booked as loss"
		f" back into {p.serial.name} ({p.snc})."
	)
	common = {
		"inventory_type": fg_row.get("inventory_type"),
		"use_serial_batch_fields": 1,
	}
	se.append(
		"items",
		{
			**common,
			"item_code": p.serial.item_code,
			"qty": 1,
			"s_warehouse": p.serial.warehouse,
			"serial_no": p.serial.name,
		},
	)
	for a in p.add:
		se.append(
			"items",
			{
				**common,
				"item_code": a.item_code,
				"qty": a.qty,
				"s_warehouse": a.warehouse,
				"batch_no": a.batch_no,
			},
		)
	se.append(
		"items",
		{
			**common,
			"item_code": p.serial.item_code,
			"qty": 1,
			"t_warehouse": p.serial.warehouse,
			"serial_no": p.serial.name,
			"is_finished_item": 1,
		},
	)
	se.insert(ignore_permissions=True)
	se.submit()
	return se.name


def _rebuild_fg_bom(p):
	"""The SNC's own FG BOM builder, fed the corrected piece weights from the operation."""
	from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation.manufacturing_operation import (
		create_finished_goods_bom,
	)
	from jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log import (
		get_current_mop_balance_rows,
	)
	from jewellery_erpnext.jewellery_erpnext.doctype.serial_number_creator.serial_number_creator import (
		_resolve_snc_mnf_qty,
	)

	balance = {}
	for r in get_current_mop_balance_rows(
		p.fg_mop, include_fields=["item_code", "qty_after_transaction_batch_based"]
	):
		balance[r["item_code"]] = flt(balance.get(r["item_code"])) + flt(
			r["qty_after_transaction_batch_based"]
		)

	snc = frappe.get_doc("Serial Number Creator", p.snc)
	mnf_qty = _resolve_snc_mnf_qty(snc) or 1
	added = {a.item_code for a in p.add}
	for row in snc.fg_details:
		# Only what the duplicate charged is put back; diamonds, gemstones and any other row
		# stay exactly as the Serial Number Creator built them.
		new_qty = (
			flt(balance.get(row.row_material) / mnf_qty, 3)
			if row.row_material in balance and row.row_material in added
			else row.qty
		)
		if abs(flt(new_qty) - flt(row.qty)) > TOLERANCE:
			row.qty = new_qty
			row.db_set("qty", new_qty, update_modified=False)
	snc._compute_total_weight()
	snc.db_set("total_weight", snc.total_weight, update_modified=False)

	operation_data = frappe.get_all(
		"Manufacturing Operation",
		{"manufacturing_order": p.pmo, "docstatus": ["!=", 2]},
		["name as manufacturing_operation", "employee", "total_minutes", "operation"],
	)
	create_finished_goods_bom(snc, p.snc_se, operation_data)
	new_bom = snc.fg_bom

	for name in frappe.get_all(
		"Tracking Bom", {"reference_docname": p.old_bom}, pluck="name"
	):
		frappe.db.set_value("Tracking Bom", name, "reference_docname", new_bom)

	# Serial No.custom_gross_wt is a fetch_from copy of its BOM's gross_weight, taken when the
	# serial was made; repointing custom_bom_no does not refresh it. This is the weight the
	# Serial No form shows (3.99 on KLHGX62F6244).
	frappe.db.set_value(
		"Serial No",
		p.serial.name,
		"custom_gross_wt",
		frappe.db.get_value("BOM", new_bom, "gross_weight"),
	)

	old = frappe.get_doc("BOM", p.old_bom)
	old.db_set("is_active", 0)
	# What ERPNext runs when a submitted BOM is deactivated on the form; present in every
	# ERPNext v16 build (``_unset_default_bom`` is not).
	old.manage_default_bom()
	return new_bom


# --------------------------------------------------------------------------- check


def _snapshot(plan):
	snap = {}
	for p in plan.pieces:
		serial = frappe.db.get_value(
			"Serial No",
			p.serial.name,
			[
				"status",
				"warehouse",
				"custom_stamping_no",
				"custom_bom_no",
				"custom_gross_wt",
			],
			as_dict=True,
		)
		value = frappe.db.sql(
			"""select coalesce(sum(sle.stock_value_difference), 0) from `tabStock Ledger Entry` sle
			join `tabSerial and Batch Entry` e on e.parent = sle.serial_and_batch_bundle
			where sle.is_cancelled = 0 and e.serial_no = %s""",
			p.serial.name,
		)[0][0]
		snap[p.pmo] = frappe._dict(
			serial=serial,
			serial_value=flt(value, 2),
			wip={
				(a.batch_no, a.warehouse): flt(
					get_batch_qty(a.batch_no, a.warehouse, a.item_code), 3
				)
				for a in p.add
			},
			loss={
				(b.batch_no, b.warehouse): flt(
					get_batch_qty(b.batch_no, b.warehouse, b.item_code), 3
				)
				for b in p.loss_batches
			},
			mop_gross=flt(
				frappe.db.get_value("Manufacturing Operation", p.fg_mop, "gross_wt"), 3
			),
		)
	return snap


def _in_serial_by_item(p):
	"""Per item put back: consumed into the serial by the SNC Manufacture entry plus the Repack."""
	items = tuple({a.item_code for a in p.add})
	rows = frappe.db.sql(
		"""select item_code, coalesce(sum(qty), 0) from `tabStock Entry Detail`
		where parent in %s and item_code in %s and s_warehouse is not null
		group by item_code""",
		((p.snc_se, p.repack), items),
	)
	return {item: flt(qty, 3) for item, qty in rows}


def _bom_qty_by_item(bom, items):
	"""Item -> qty on a BOM; ``items=None`` gives every row."""
	if items is None:
		rows = frappe.db.sql(
			"""select item_code, coalesce(sum(qty), 0) from `tabBOM Item`
			where parent = %s group by item_code""",
			bom,
		)
	else:
		rows = frappe.db.sql(
			"""select item_code, coalesce(sum(qty), 0) from `tabBOM Item`
			where parent = %s and item_code in %s group by item_code""",
			(bom, tuple(items)),
		)
	return {item: flt(qty, 3) for item, qty in rows}


def _check(plan, before, after):
	from jewellery_erpnext.jewellery_erpnext.doctype.mop_log.mop_log import (
		get_current_mop_balance_rows,
	)

	ok = True

	def check(label, good, detail):
		nonlocal ok
		ok = ok and good
		print(f"    [{'ok' if good else 'FAIL'}] {label}: {detail}")

	for p in plan.pieces:
		b, a = before[p.pmo], after[p.pmo]
		bom = frappe.db.get_value(
			"BOM",
			p.new_bom,
			["metal_weight", "gross_weight", "tag_no", "is_active"],
			as_dict=True,
		)
		# Per item: the duplicate can book loss on findings as well as metal, and BOM
		# metal_weight covers the metal alone.
		added_items = {x.item_code for x in p.add}
		balance = {}
		for r in get_current_mop_balance_rows(
			p.fg_mop,
			include_fields=["item_code", "qty_after_transaction_batch_based"],
		):
			if r["item_code"] in added_items:
				balance[r["item_code"]] = flt(balance.get(r["item_code"])) + flt(
					r["qty_after_transaction_batch_based"]
				)
		in_serial = _in_serial_by_item(p)
		in_bom = _bom_qty_by_item(p.new_bom, added_items)
		print(
			f"  {p.pmo} / {p.serial.name}: Repack {p.repack}, FG BOM {p.old_bom} -> {p.new_bom}; reseeded {p.reseeded}"
		)
		for item in sorted(added_items):
			bal = flt(balance.get(item), 3)
			check(
				f"{item}: operation balance = in serial = new BOM",
				abs(bal - flt(in_serial.get(item))) <= TOLERANCE
				and abs(bal - flt(in_bom.get(item))) <= TOLERANCE,
				f"{bal} / {in_serial.get(item)} / {in_bom.get(item)}",
			)
		old_rows = _bom_qty_by_item(p.old_bom, None)
		new_rows = _bom_qty_by_item(p.new_bom, None)
		untouched = sorted(set(old_rows) - added_items)
		check(
			"every other BOM row (diamonds, gemstones, untouched findings) unchanged",
			all(
				abs(old_rows[i] - flt(new_rows.get(i))) <= TOLERANCE for i in untouched
			),
			", ".join(f"{i} {old_rows[i]} -> {new_rows.get(i)}" for i in untouched),
		)
		check(
			"serial gross weight = new BOM gross",
			abs(flt(a.serial.custom_gross_wt, 3) - flt(bom.gross_weight, 3))
			<= TOLERANCE,
			f"{flt(b.serial.custom_gross_wt, 3)} -> {flt(a.serial.custom_gross_wt, 3)}",
		)
		check(
			"new BOM gross = operation gross",
			abs(flt(bom.gross_weight, 3) - a.mop_gross) <= TOLERANCE,
			f"{flt(bom.gross_weight, 3)} / {a.mop_gross} (was {b.mop_gross})",
		)
		check(
			"loss batches emptied by the cancel",
			all(
				abs(a.loss[k] - (b.loss[k] - x.qty)) <= TOLERANCE
				for x in p.loss_batches
				for k in [(x.batch_no, x.warehouse)]
			),
			f"{b.loss} -> {a.loss}",
		)
		check(
			"WIP batch back to its starting balance",
			all(abs(a.wip[k] - b.wip[k]) <= TOLERANCE for k in b.wip),
			f"{b.wip} -> {a.wip}",
		)
		check(
			"serial, stamping number and warehouse unchanged",
			(a.serial.status, a.serial.warehouse, a.serial.custom_stamping_no)
			== (b.serial.status, b.serial.warehouse, b.serial.custom_stamping_no),
			f"{a.serial.status} {a.serial.warehouse} {a.serial.custom_stamping_no}",
		)
		check(
			"serial points at the new BOM, tagged to it",
			a.serial.custom_bom_no == p.new_bom
			and bom.tag_no == p.serial.name
			and bom.is_active,
			f"{b.serial.custom_bom_no} -> {a.serial.custom_bom_no}",
		)
		check(
			"serial value went up",
			a.serial_value > b.serial_value,
			f"{b.serial_value} -> {a.serial_value}",
		)
	left = [n for n in plan.orphans if frappe.db.exists("Manufacturing Operation", n)]
	check("orphan operations deleted", not left, f"{plan.orphans} (left: {left})")
	return ok
