"""Stock Entry Detail: tick "Use Serial No / Batch Fields" on submitted inward rows that hold a batch.

ERPNext writes the batch minted for a produce row (Repack / Metal Conversion) back onto the row
after submit with a raw ``db.set_value`` that leaves ``use_serial_batch_fields`` at 0, and
``Stock Entry Detail.batch_no`` is ``depends_on: doc.use_serial_batch_fields === 1`` -- so the batch
was saved but hidden in the grid. ``CustomSerialBatchBundle`` now ticks the flag for new entries;
this backfills the submitted ones.

Display only: the flag is not read by the stock ledger, which reads the Serial and Batch Bundle.
Touches only rows that are inward (``t_warehouse``), have both a ``batch_no`` and a bundle, and
still have the flag at 0, on submitted entries. Idempotent; ``modified`` is left alone.
"""

import frappe


def execute():
	frappe.db.sql(
		"""
		UPDATE `tabStock Entry Detail` sed
		JOIN `tabStock Entry` se ON se.name = sed.parent
		SET sed.use_serial_batch_fields = 1
		WHERE se.docstatus = 1
			AND IFNULL(sed.use_serial_batch_fields, 0) = 0
			AND IFNULL(sed.t_warehouse, '') != ''
			AND IFNULL(sed.batch_no, '') != ''
			AND IFNULL(sed.serial_and_batch_bundle, '') != ''
		"""
	)
