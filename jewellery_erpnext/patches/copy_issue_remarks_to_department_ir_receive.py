"""Copy each Department IR Issue's Remarks onto the Receives made against it.

``Department IR.remarks`` now fetches from ``receive_against.remarks``, so a Receive shows its Issue's remark on
the form and on every draft save. Receives made before that (drafts and submitted ones) still have it empty;
this fills them from their Issue. A remark already typed on a Receive is never overwritten, ``modified`` is
untouched, and a second run changes nothing.
"""

import frappe


def execute():
	if not frappe.db.has_column("Department IR", "remarks"):
		return
	frappe.db.sql(
		"""
		UPDATE `tabDepartment IR` r
		JOIN `tabDepartment IR` i ON i.name = r.receive_against
		SET r.remarks = i.remarks
		WHERE r.type = 'Receive'
		  AND IFNULL(i.remarks, '') != ''
		  AND IFNULL(r.remarks, '') = ''
		"""
	)
