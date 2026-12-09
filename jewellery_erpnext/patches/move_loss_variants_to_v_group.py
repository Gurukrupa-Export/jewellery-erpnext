"""One-off repair: variants of the "- V" templates that were left in the template's "- T" group.

Client Script Item-Form-118 moves a variant of M, ML, D, DL, DBK, G, GL, F, FL, O, OL from
"<group> - T" to "<group> - V" when its Item form opens. Variants created on the server --
the loss variants ``main_slip.create_loss_item`` / ``set_items_from_attribute`` make during
loss posting -- never opened the form, so they stayed on "- T": no batch number series, and every batch got ERPNext's random
7-character name (FL-G-18KT-75.4-Y-SW-PBS-6.20*1.10*10.50 MM: E3ECD0B, B6C9198, ...). New
variants now get "- V" in ``doc_events/item.before_insert``; this moves the ones made before.

Each item gets the "- V" group and the batch number series ``before_insert`` would have
given it. The fields are written straight to the row with ``update_modified=False``, not
through ``doc.save()``: the item's "Last edited by" / ``modified`` stay as they were, and no
Version entry is added -- a data repair, not a user's edit. ERPNext's own guard against
turning on Has Batch No for an item that already has stock is applied here instead.

Batches that already exist keep their names; new ones get KG-style names. "Other
Material - T" items are left alone: the batch naming has no code for "Other Material - V".

Only batched items are moved by default (``batched_only=1``): they are the ones getting random
batch names. Non-batched "- T" loss variants are left as they are (on KGGK every stuck one is
batched, so this changes nothing there; on GEPL it leaves GL/GB alone); moving them
would also make them batched, and ERPNext refuses that for an item with stock transactions.
Pass ``batched_only=0`` to move them too.

NOT registered in patches.txt. Run it from the System Console (System Manager only).

Dry run -- leave "Commit" unticked:

    r = frappe.call("jewellery_erpnext.patches.move_loss_variants_to_v_group.execute", dry_run=1)
    print(r["counts"])
    for line in r["moved"] + r["skipped"] + r["failed"]:
        print(line)

Apply -- tick "Commit":

    r = frappe.call("jewellery_erpnext.patches.move_loss_variants_to_v_group.execute", dry_run=0)
    print(r["counts"])
    for line in r["failed"]:
        print(line)

Nothing is committed here: the Console's "Commit" checkbox decides, so with it unticked even
``dry_run=0`` saves nothing. Each item is written under its own savepoint; one that fails is
undone alone and reported, and the run goes on. Pass ``names=[...]`` to limit it to some items.

From a shell, ``bench --site <site> execute
jewellery_erpnext.patches.move_loss_variants_to_v_group.execute --kwargs "{'dry_run': 0}"``
does the same and commits at the end.
"""

import frappe
from frappe import _
from frappe.utils import cint

from jewellery_erpnext.jewellery_erpnext.doc_events import item as item_events

SAVEPOINT = "move_loss_variant_to_v_group"

# What set_variant_v_group + set_v_group_batch_series change on the item.
REPAIRED_FIELDS = (
	"item_group",
	"batch_number_series",
	"has_batch_no",
	"create_new_batch",
	"is_stock_item",
	"include_item_in_manufacturing",
)


@frappe.whitelist()
def execute(dry_run=1, names=None, batched_only=1):
	frappe.only_for("System Manager")
	dry_run = cint(dry_run)
	batched_only = cint(batched_only)
	if isinstance(names, str):
		names = frappe.parse_json(names)
	moved, skipped, failed = [], [], []

	for name in _candidates(names, batched_only):
		doc = frappe.get_doc("Item", name)
		old_group = doc.item_group
		if not item_events.set_variant_v_group(doc):
			skipped.append(f"{name} ({old_group}): no batch-named '- V' group")
			continue
		was_batched = doc.has_batch_no
		messages = len(getattr(frappe.local, "message_log", None) or [])
		try:
			if not dry_run:
				frappe.db.savepoint(SAVEPOINT)
			item_events.set_v_group_batch_series(doc)
			if not was_batched and _has_stock(name):
				# The check ERPNext's Item.validate does (cant_change); set_value skips it.
				frappe.throw(
					_(
						"Has Batch No can't be turned on: the item has stock transactions"
					)
				)
			if not dry_run:
				# Not doc.save(): that stamps modified / modified_by and adds a Version.
				frappe.db.set_value(
					"Item",
					name,
					{field: doc.get(field) for field in REPAIRED_FIELDS},
					update_modified=False,
				)
		except Exception as e:
			if not dry_run:
				frappe.db.rollback(save_point=SAVEPOINT)
			_drop_messages_after(messages)
			failed.append(f"{name} ({old_group}): {e}")
			continue
		moved.append(
			f"{name}: {old_group} -> {doc.item_group}, series {doc.batch_number_series}"
		)

	_report(moved, skipped, failed, dry_run, batched_only)
	return {
		"dry_run": bool(dry_run),
		"batched_only": bool(batched_only),
		"counts": {"moved": len(moved), "skipped": len(skipped), "failed": len(failed)},
		"moved": moved,
		"skipped": skipped,
		"failed": failed,
	}


def _has_stock(item_code):
	return bool(
		frappe.db.exists(
			"Stock Ledger Entry", {"item_code": item_code, "is_cancelled": 0}
		)
	)


def _candidates(names=None, batched_only=1):
	filters = {
		"variant_of": ["in", item_events.V_GROUP_TEMPLATES],
		"item_group": ["like", "% - T"],
	}
	if batched_only:
		filters["has_batch_no"] = 1
	if names:
		filters["name"] = ["in", names]
	return frappe.get_all("Item", filters=filters, pluck="name", order_by="name asc")


def _drop_messages_after(count):
	"""A failed item's frappe.throw is reported in the result; don't also pop it up."""
	log = getattr(frappe.local, "message_log", None)
	if log is not None:
		del log[count:]


def _report(moved, skipped, failed, dry_run, batched_only=1):
	"""Printed for ``bench execute``; the Console shows the returned lists instead."""
	print(
		("DRY RUN -- nothing saved. " if dry_run else "")
		+ "Variants of the '- V' templates still in a '- T' group"
		+ (" (batched only):" if batched_only else ":")
	)
	for label, rows in (
		("would move" if dry_run else "moved", moved),
		("skipped", skipped),
		("failed", failed),
	):
		if not rows:
			continue
		print(f"\n[{label}] {len(rows)}")
		for line in rows:
			print(f"  {line}")
