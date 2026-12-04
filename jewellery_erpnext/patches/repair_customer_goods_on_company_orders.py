"""One-off repair for customer gold the Employee IR gain injection booked onto company orders.

Until ``main_slip_inject._order_batch_gate``, the gain injection ranked a karigar's MSL stock
customer-goods-first without looking at the order. On kggk-prod it drew GJCU0009's repair gold
(KG2F102-MGL229175Y0-48K6E, a pre-2026-10-21 Repair Unpack batch still booked Customer Goods) into
21 Outright orders in Nov 2026. ``snc._row_needs_settlement`` exempted every Customer Repair batch,
so no work order was stamped "Need" and the gold went on into finished goods. This puts it right,
in the direction agreed for the client: the customer gets their gold back, and the company orders
end up on company gold. Each leaked (order, batch) lands in one bucket, decided live at run time:

* ``return_msl`` -- the leaked repair batch is still sitting in a karigar/subcontractor Raw Material
  warehouse, where the next gain on a company order would draw it again. The balance is moved to
  ``restore_warehouse`` by a plain Material Transfer (the direct, auto-created shape
  ``cg_settle._transfer`` uses).
* ``finished`` -- the order's Serial Number Creator has consumed the batch into a finished piece.
  The consumed qty is given back to the customer: one "Repack-Metal Conversion" in
  ``restore_warehouse`` turns company Regular Stock of the same item (FIFO, never a repair or
  customer-tagged batch) into a batch PRE-CREATED for the customer with the leaked batch's voucher
  type. Pre-creating it is how Repair Unpack minted these batches, and it is what keeps the
  "not allowed as Customer Goods" guard out of the way for an unflagged item. Then the FG BOM's
  metal/finding rows of that item are set ``is_customer_item = 0`` -- the piece is company gold now,
  and an Outright invoice must bill it.
* ``billed`` -- the finished piece already has a Sales Invoice / Delivery Note (draft included).
  Not touched; needs a business decision (credit note) instead.
* ``short`` -- not enough company Regular Stock of the item in ``restore_warehouse``. Reported.
* ``in_flight`` -- no Serial Number Creator yet. Each working MWO is re-stamped from the live
  ``snc._mwo_needs_settlement``; a "Need" MWO is listed for an operator to click **Create SNC**,
  which receives the customer's gold back and replaces it with company gold. That needs the
  ``_row_needs_settlement`` change deployed: before it, every repair row reads "Not Need" and the
  order is reported as ``not_detected``.
* ``manual`` -- a customer-gold order holding ANOTHER customer's batch. Reported only: there is no
  company gold to swap, the order's own customer's goods should have been used.

NOT registered in patches.txt; run it manually. Dry-run first:

    bench --site <site> execute \
        jewellery_erpnext.patches.repair_customer_goods_on_company_orders.execute

Apply:

    bench --site <site> execute \
        jewellery_erpnext.patches.repair_customer_goods_on_company_orders.execute \
        --kwargs "{'dry_run': False}"

Add ``'pmos': [...]`` to limit it to some orders, ``'restore_warehouse': '...'`` to give the gold
back somewhere other than Central RM. Every unit commits on its own and rolls back alone on
failure. Run it outside the EOD sync and stock reconciliation windows: their validators block
Stock Entry submits. Re-running is safe: moves are sized from the live ledger, a restore is
recognised by its ``CG-RESTORE:`` remark, and stamping is recomputed.
"""

import traceback
from collections import defaultdict

import frappe
from erpnext.stock.doctype.batch.batch import get_batch_qty
from frappe.model.naming import make_autoname
from frappe.utils import flt

from jewellery_erpnext.customer_subcontracting.sub_utils import snc

RESTORE_WAREHOUSE = "Central RM - KGJPL"
CUSTOMER_INVENTORY_TYPES = ("Customer Goods", "Customer Stock")
CUSTOMER_REPAIR = "Customer Repair"
REPACK_SE_TYPE = "Repack-Metal Conversion"
TRANSFER_SE_TYPE = "Material Transfer"
RESTORE_KEY = "CG-RESTORE"
BOM_DETAIL_TABLES = ("BOM Metal Detail", "BOM Finding Detail")

# Quantities are 3-dp grams; anything below this is float residue.
QTY_TOLERANCE = 0.0005


def execute(dry_run=True, pmos=None, restore_warehouse=RESTORE_WAREHOUSE):
	if isinstance(pmos, str):
		pmos = [pmos]
	leaks = _find_leaks(pmos)
	manual = _find_other_customer_leaks(pmos)
	results = defaultdict(list)
	results["manual"].extend(manual)

	if not leaks:
		_report(results, dry_run, leaks)
		return dict(results)

	allocated = {}
	for line in _return_msl(leaks, restore_warehouse, dry_run):
		results[line["bucket"]].append(line)

	for pmo, rows in _by_pmo(leaks).items():
		consumed = _snc_consumption(pmo, {r.batch_no for r in rows})
		if consumed:
			for line in _finish(pmo, consumed, restore_warehouse, allocated, dry_run):
				results[line["bucket"]].append(line)
		else:
			line = _in_flight(pmo, rows, dry_run)
			results[line["bucket"]].append(line)

	_report(results, dry_run, leaks)
	return dict(results)


# ---------------------------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------------------------


def _pmo_condition(pmos):
	return (
		("AND se.manufacturing_order IN %(pmos)s", {"pmos": tuple(pmos)})
		if pmos
		else ("", {})
	)


def _find_leaks(pmos=None):
	"""Every consuming row of a submitted gain injection that drew a customer's metal or finding
	on an order whose customer gold is unticked."""
	condition, values = _pmo_condition(pmos)
	return frappe.db.sql(
		f"""
		SELECT se.name AS stock_entry, se.manufacturing_order AS pmo, se.company,
			sed.batch_no, sed.item_code, sed.qty, sed.s_warehouse,
			b.custom_customer AS customer, b.custom_customer_voucher_type AS voucher_type
		FROM `tabStock Entry` se
		JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
		JOIN `tabBatch` b ON b.name = sed.batch_no
		JOIN `tabItem` item ON item.name = sed.item_code
		JOIN `tabParent Manufacturing Order` pmo ON pmo.name = se.manufacturing_order
		WHERE se.docstatus = 1
			AND IFNULL(se.employee_ir, '') != ''
			AND IFNULL(se.custom_eir_operation_row, '') != ''
			AND IFNULL(sed.s_warehouse, '') != ''
			AND b.custom_inventory_type IN %(customer_types)s
			AND IFNULL(b.custom_customer, '') != ''
			AND item.variant_of IN ('M', 'F')
			AND IFNULL(pmo.is_customer_gold, 0) = 0
			{condition}
		ORDER BY se.posting_date, se.posting_time, se.name
		""",
		dict(values, customer_types=CUSTOMER_INVENTORY_TYPES),
		as_dict=True,
	)


def _find_other_customer_leaks(pmos=None):
	condition, values = _pmo_condition(pmos)
	rows = frappe.db.sql(
		f"""
		SELECT se.name AS stock_entry, se.manufacturing_order AS pmo, sed.batch_no,
			sed.item_code, sed.qty, b.custom_customer AS customer, pmo.customer AS pmo_customer
		FROM `tabStock Entry` se
		JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
		JOIN `tabBatch` b ON b.name = sed.batch_no
		JOIN `tabItem` item ON item.name = sed.item_code
		JOIN `tabParent Manufacturing Order` pmo ON pmo.name = se.manufacturing_order
		WHERE se.docstatus = 1
			AND IFNULL(se.employee_ir, '') != ''
			AND IFNULL(se.custom_eir_operation_row, '') != ''
			AND IFNULL(sed.s_warehouse, '') != ''
			AND b.custom_inventory_type IN %(customer_types)s
			AND IFNULL(b.custom_customer, '') != ''
			AND item.variant_of IN ('M', 'F')
			AND IFNULL(pmo.is_customer_gold, 0) = 1
			AND b.custom_customer != IFNULL(pmo.customer, '')
			{condition}
		""",
		dict(values, customer_types=CUSTOMER_INVENTORY_TYPES),
		as_dict=True,
	)
	return [
		{
			"bucket": "manual",
			"pmo": r.pmo,
			"batch_no": r.batch_no,
			"qty": flt(r.qty, 3),
			"note": (
				f"{r.stock_entry}: customer order for {r.pmo_customer} drew {r.customer}'s "
				f"{r.item_code} -- swap it with the order customer's own goods by hand"
			),
		}
		for r in rows
	]


def _by_pmo(leaks):
	grouped = defaultdict(list)
	for row in leaks:
		grouped[row.pmo].append(row)
	return grouped


def _snc_consumption(pmo, batch_nos):
	"""``{batch_no: {qty, item_code, customer, voucher_type, snc, stock_entry}}`` consumed by the
	order's submitted Serial Number Creator Manufacture entries."""
	if not batch_nos:
		return {}
	rows = frappe.db.sql(
		"""
		SELECT se.name AS stock_entry, se.custom_serial_number_creator AS snc,
			sed.batch_no, sed.item_code, sed.qty,
			b.custom_customer AS customer, b.custom_customer_voucher_type AS voucher_type
		FROM `tabStock Entry` se
		JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
		JOIN `tabBatch` b ON b.name = sed.batch_no
		WHERE se.docstatus = 1
			AND se.purpose = 'Manufacture'
			AND se.manufacturing_order = %(pmo)s
			AND IFNULL(se.custom_serial_number_creator, '') != ''
			AND IFNULL(sed.s_warehouse, '') != ''
			AND sed.batch_no IN %(batches)s
		""",
		{"pmo": pmo, "batches": tuple(batch_nos)},
		as_dict=True,
	)
	consumed = {}
	for r in rows:
		entry = consumed.setdefault(
			r.batch_no,
			frappe._dict(
				qty=0.0,
				item_code=r.item_code,
				customer=r.customer,
				voucher_type=r.voucher_type,
				snc=r.snc,
				stock_entry=r.stock_entry,
			),
		)
		entry.qty = flt(entry.qty + flt(r.qty), 3)
	return {b: e for b, e in consumed.items() if e.qty > QTY_TOLERANCE}


# ---------------------------------------------------------------------------------------------
# Step 1 -- repair gold out of karigar / subcontractor MSL warehouses
# ---------------------------------------------------------------------------------------------


def _personal_rm_warehouses(warehouses):
	if not warehouses:
		return set()
	return set(
		frappe.get_all(
			"Warehouse",
			filters={
				"name": ["in", list(warehouses)],
				"warehouse_type": "Raw Material",
			},
			or_filters={"employee": ["is", "set"], "subcontractor": ["is", "set"]},
			pluck="name",
		)
	)


def _return_msl(leaks, restore_warehouse, dry_run):
	repair = {}
	for row in leaks:
		if row.voucher_type == CUSTOMER_REPAIR:
			repair.setdefault(row.batch_no, row)

	lines = []
	for batch_no, row in repair.items():
		balances = [
			b
			for b in (get_batch_qty(batch_no=batch_no) or [])
			if flt(b.get("qty")) > QTY_TOLERANCE
		]
		personal = _personal_rm_warehouses({b["warehouse"] for b in balances})
		for balance in balances:
			warehouse = balance["warehouse"]
			if warehouse not in personal or warehouse == restore_warehouse:
				continue
			qty = flt(snc._consumable_batch_qty(batch_no, row.item_code, warehouse), 3)
			if qty <= QTY_TOLERANCE:
				continue
			line = {
				"bucket": "return_msl",
				"batch_no": batch_no,
				"qty": qty,
				"note": f"{warehouse} -> {restore_warehouse}",
			}
			lines.append(
				_unit(
					line,
					dry_run,
					lambda: _transfer(
						row.company,
						row.item_code,
						qty,
						batch_no,
						warehouse,
						restore_warehouse,
						row.customer,
					),
				)
			)
	return lines


def _transfer(company, item_code, qty, batch_no, from_wh, to_wh, customer):
	se = _new_se(
		company, TRANSFER_SE_TYPE, "Material Transfer", from_wh, to_wh, customer
	)
	se.remarks = f"Repair gold returned from a karigar MSL warehouse ({batch_no})"
	snc._append_item(
		se,
		{
			"item_code": item_code,
			"qty": flt(qty, 3),
			"batch_no": batch_no,
			"s_warehouse": from_wh,
			"t_warehouse": to_wh,
			"inventory_type": "Customer Goods",
			"customer": customer,
		},
	)
	se.insert(ignore_permissions=True)
	snc._submit_consuming_stock_entry(se)
	return se.name


def _new_se(company, se_type, purpose, from_wh, to_wh, customer):
	se = frappe.new_doc("Stock Entry")
	se.update(
		{
			"stock_entry_type": se_type,
			"purpose": purpose,
			"company": company,
			"branch": frappe.db.get_value(
				"Warehouse", from_wh or to_wh, "custom_branch"
			),
			"from_warehouse": from_wh,
			"to_warehouse": to_wh,
			# Direct one-shot entry, never routed through a transit warehouse.
			"add_to_transit": 0,
			"inventory_type": "Customer Goods" if customer else "Regular Stock",
			"_customer": customer,
			# update_batches is a no-op on an auto-created entry, so the batches move as given.
			"auto_created": 1,
		}
	)
	return se


# ---------------------------------------------------------------------------------------------
# Step 2 -- finished pieces: give the gold back to the customer, make the piece company gold
# ---------------------------------------------------------------------------------------------


def _finish(pmo, consumed, restore_warehouse, allocated, dry_run):
	lines = []
	for batch_no, use in consumed.items():
		snc_doc = (
			frappe.db.get_value(
				"Serial Number Creator",
				use.snc,
				["fg_serial_no", "fg_bom"],
				as_dict=True,
			)
			or frappe._dict()
		)
		base = {"pmo": pmo, "batch_no": batch_no, "qty": use.qty}

		billed = _serial_billed(snc_doc.fg_serial_no)
		if billed:
			lines.append(
				dict(
					base,
					bucket="billed",
					note=f"{snc_doc.fg_serial_no} on {', '.join(billed)} -- needs a business call",
				)
			)
			continue

		key = _restore_key(pmo, batch_no)
		done = _existing_restore(key)
		sources = None
		if not done:
			sources = _regular_sources(
				use.item_code, restore_warehouse, use.qty, allocated
			)
			if sources is None:
				lines.append(
					dict(
						base,
						bucket="short",
						note=f"not enough company {use.item_code} in {restore_warehouse}",
					)
				)
				continue

		bom_rows = _bom_rows_to_flip(snc_doc.fg_bom, use.item_code)
		note = (
			f"{'already restored by ' + done if done else 'restore'} {use.qty} g {use.item_code} "
			f"to {use.customer}; {snc_doc.fg_bom}: {len(bom_rows)} row(s) -> company"
		)
		line = dict(base, bucket="finished", note=note)

		def apply(
			use=use, sources=sources, key=key, done=done, bom_rows=bom_rows, line=line
		):
			if not done:
				line["note"] += " via " + _restore(
					pmo, use, sources, restore_warehouse, key
				)
			for doctype, name in bom_rows:
				frappe.db.set_value(
					doctype, name, "is_customer_item", 0, update_modified=False
				)

		lines.append(_unit(line, dry_run, apply))
	return lines


def _restore_key(pmo, batch_no):
	return f"{RESTORE_KEY}:{pmo}:{batch_no}"


def _existing_restore(key):
	return frappe.db.get_value(
		"Stock Entry", {"docstatus": 1, "remarks": ["like", f"{key}%"]}, "name"
	)


def _serial_billed(serial_no):
	"""Sales Invoices / Delivery Notes (draft or submitted) that carry ``serial_no``."""
	if not serial_no:
		return []
	hits = frappe.db.sql(
		"""
		SELECT DISTINCT sbb.voucher_no
		FROM `tabSerial and Batch Entry` sbe
		JOIN `tabSerial and Batch Bundle` sbb ON sbb.name = sbe.parent
		WHERE sbe.serial_no = %(serial)s
			AND sbb.voucher_type IN ('Sales Invoice', 'Delivery Note')
			AND sbb.docstatus < 2
			AND IFNULL(sbb.is_cancelled, 0) = 0
		""",
		{"serial": serial_no},
		pluck=True,
	)
	for child in ("Sales Invoice Item", "Delivery Note Item"):
		hits += frappe.db.sql(
			f"""
			SELECT DISTINCT parent FROM `tab{child}`
			WHERE docstatus < 2 AND serial_no LIKE %(serial)s
			""",
			{"serial": f"%{serial_no}%"},
			pluck=True,
		)
	return sorted(set(hits))


def _regular_sources(item_code, warehouse, need, allocated):
	"""``[(batch_no, qty)]`` of company Regular Stock covering ``need`` in ``warehouse``, FIFO by
	batch creation; ``None`` when it cannot be covered.

	Never a customer's batch, and never a batch carrying a voucher type -- a Regular Stock repair
	batch (Repair Unpack since 2026-10-21) belongs to its repair order. ``allocated`` is shared by
	the whole run so two restores are not handed the same grams.
	"""
	balances = {
		b["batch_no"]: flt(b.get("qty"))
		for b in (get_batch_qty(item_code=item_code, warehouse=warehouse) or [])
		if b.get("batch_no") and flt(b.get("qty")) > QTY_TOLERANCE
	}
	if not balances:
		return None
	meta = frappe.get_all(
		"Batch",
		filters={"name": ["in", list(balances)]},
		fields=[
			"name",
			"creation",
			"custom_inventory_type",
			"custom_customer",
			"custom_customer_voucher_type",
		],
	)
	candidates = sorted(
		(
			m
			for m in meta
			if (m.custom_inventory_type or "Regular Stock") == "Regular Stock"
			and not m.custom_customer
			and not m.custom_customer_voucher_type
		),
		key=lambda m: (m.creation or "", m.name),
	)

	remaining = flt(need, 3)
	picked = []
	for m in candidates:
		if remaining <= QTY_TOLERANCE:
			break
		key = (m.name, warehouse)
		free = flt(
			snc._consumable_batch_qty(m.name, item_code, warehouse)
			- allocated.get(key, 0),
			3,
		)
		if free <= QTY_TOLERANCE:
			continue
		take = flt(min(free, remaining), 3)
		picked.append((m.name, take))
		remaining = flt(remaining - take, 3)
	if remaining > QTY_TOLERANCE:
		return None
	for batch_no, take in picked:
		key = (batch_no, warehouse)
		allocated[key] = flt(allocated.get(key, 0) + take, 3)
	return picked


def _restore(pmo, use, sources, warehouse, key):
	company = frappe.db.get_value("Parent Manufacturing Order", pmo, "company")
	target_batch = _precreate_customer_batch(
		use.item_code, use.customer, use.voucher_type
	)

	se = _new_se(company, REPACK_SE_TYPE, "Repack", warehouse, warehouse, None)
	se.remarks = (
		f"{key} -- returns {use.qty} g of {use.item_code} to {use.customer}: the gain injection "
		f"booked their batch onto company order {pmo}, consumed by {use.stock_entry}"
	)
	for batch_no, qty in sources:
		snc._append_item(
			se,
			{
				"item_code": use.item_code,
				"qty": qty,
				"batch_no": batch_no,
				"s_warehouse": warehouse,
				"inventory_type": "Regular Stock",
				"customer": None,
			},
		)
	snc._append_item(
		se,
		{
			"item_code": use.item_code,
			"qty": flt(use.qty, 3),
			"batch_no": target_batch,
			"t_warehouse": warehouse,
			"inventory_type": "Customer Goods",
			"customer": use.customer,
		},
	)
	se.insert(ignore_permissions=True)
	snc._submit_consuming_stock_entry(se)

	# The batch keeps its owner and voucher type through every save (no reference voucher, like
	# Repair Unpack's); re-assert them so a later validator change cannot silently drop them.
	frappe.db.set_value(
		"Batch",
		target_batch,
		{
			"custom_inventory_type": "Customer Goods",
			"custom_customer": use.customer,
			"custom_customer_voucher_type": use.voucher_type,
		},
		update_modified=False,
	)
	return se.name


def _precreate_customer_batch(item_code, customer, voucher_type):
	batch = frappe.new_doc("Batch")
	batch.item = item_code
	series = frappe.db.get_value("Item", item_code, "batch_number_series")
	if series:
		batch.batch_id = make_autoname(series, doc=batch)
	batch.custom_inventory_type = "Customer Goods"
	batch.custom_customer = customer
	batch.custom_customer_voucher_type = voucher_type
	batch.flags.ignore_permissions = True
	batch.save()
	return batch.name


def _bom_rows_to_flip(fg_bom, item_code):
	"""``[(child doctype, row name)]`` of the FG BOM's rows for ``item_code`` still flagged
	customer -- only the consumed item, never another material of the piece."""
	if not fg_bom:
		return []
	rows = []
	for doctype in BOM_DETAIL_TABLES:
		for name in frappe.get_all(
			doctype,
			filters={
				"parent": fg_bom,
				"parenttype": "BOM",
				"item_variant": item_code,
				"is_customer_item": 1,
			},
			pluck="name",
		):
			rows.append((doctype, name))
	return rows


# ---------------------------------------------------------------------------------------------
# Step 3 -- in-flight orders: hand them to Create SNC
# ---------------------------------------------------------------------------------------------


def _in_flight(pmo, rows, dry_run):
	qty = flt(sum(flt(r.qty) for r in rows), 3)
	batches = ", ".join(sorted({r.batch_no for r in rows}))
	mwos = frappe.get_all(
		"Manufacturing Work Order",
		filters={
			"manufacturing_order": pmo,
			"docstatus": 1,
			"for_fg": 0,
			"has_split_mwo": 0,
		},
		pluck="name",
	)
	need = [mwo for mwo in mwos if snc._mwo_needs_settlement(mwo)]
	if not need:
		return {
			"bucket": "not_detected",
			"pmo": pmo,
			"batch_no": batches,
			"qty": qty,
			"note": "no working MWO needs settlement -- is the snc.py repair-order fix deployed?",
		}

	line = {
		"bucket": "in_flight",
		"pmo": pmo,
		"batch_no": batches,
		"qty": qty,
		"note": "click Create SNC on " + ", ".join(need),
	}

	def apply():
		for mwo in need:
			frappe.db.set_value(
				"Manufacturing Work Order",
				mwo,
				{"snc_requirement": "Need", "snc_done": 0},
				update_modified=False,
			)

	return _unit(line, dry_run, apply)


# ---------------------------------------------------------------------------------------------
# Plumbing
# ---------------------------------------------------------------------------------------------


def _unit(line, dry_run, apply):
	"""Apply one unit and commit it alone; on failure roll it back and keep going."""
	if dry_run:
		line["note"] = "would " + line["note"]
		return line
	try:
		apply()
		frappe.db.commit()
	except Exception:
		frappe.db.rollback()
		line["bucket"] = "failed"
		line["note"] += " -- " + traceback.format_exc().strip().splitlines()[-1]
	return line


def _report(results, dry_run, leaks):
	leaked = flt(sum(flt(r.qty) for r in leaks), 3)
	print(
		f"\n{'DRY RUN -- nothing written' if dry_run else 'APPLIED'}: "
		f"{len({r.pmo for r in leaks})} company order(s), {len(leaks)} injection row(s), "
		f"{leaked} g of customer material"
	)
	for bucket in (
		"return_msl",
		"finished",
		"in_flight",
		"billed",
		"short",
		"not_detected",
		"manual",
		"failed",
	):
		lines = results.get(bucket) or []
		if not lines:
			continue
		total = flt(sum(flt(line.get("qty")) for line in lines), 3)
		print(f"\n[{bucket}] {len(lines)} line(s), {total} g")
		for line in lines:
			who = line.get("pmo") or ""
			print(
				f"  {who} {line.get('batch_no', '')} {line.get('qty', '')} g: {line['note']}"
			)
