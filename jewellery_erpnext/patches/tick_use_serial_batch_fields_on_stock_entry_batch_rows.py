"""Stock Entry Detail: tick "Use Serial No / Batch Fields" on submitted inward rows that hold a batch.

ERPNext writes the batch minted for a produce row (Repack / Metal Conversion) back onto the row
after submit with a raw ``db.set_value`` that leaves ``use_serial_batch_fields`` at 0, and
``Stock Entry Detail.batch_no`` is ``depends_on: doc.use_serial_batch_fields === 1`` -- so the batch
was saved but hidden in the grid. ``CustomSerialBatchBundle`` now ticks the flag for new entries;
this backfills the submitted ones.

Display only: the flag is not read by the stock ledger, which reads the Serial and Batch Bundle.
Touches only rows that are inward (``t_warehouse``), have both a ``batch_no`` and a bundle, and
still have the flag at 0, on submitted entries. Idempotent; ``modified`` is left alone.

None of the filter columns is indexed, so a single ``UPDATE ... JOIN`` would scan and row-lock all
of ``tabStock Entry Detail`` for the whole migrate. The matching rows are read first (a plain
SELECT is a consistent read and takes no row locks), then updated by primary key in short
committed chunks.
"""

import frappe

CHUNK = 1000


def execute():
	names = frappe.db.sql_list(
		"""
		SELECT sed.name
		FROM `tabStock Entry Detail` sed
		JOIN `tabStock Entry` se ON se.name = sed.parent
		WHERE se.docstatus = 1
			AND IFNULL(sed.use_serial_batch_fields, 0) = 0
			AND IFNULL(sed.t_warehouse, '') != ''
			AND IFNULL(sed.batch_no, '') != ''
			AND IFNULL(sed.serial_and_batch_bundle, '') != ''
		"""
	)

	for start in range(0, len(names), CHUNK):
		frappe.db.set_value(
			"Stock Entry Detail",
			{"name": ("in", names[start : start + CHUNK])},
			"use_serial_batch_fields",
			1,
			update_modified=False,
		)
		frappe.db.commit()
