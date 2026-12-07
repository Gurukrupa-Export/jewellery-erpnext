# Copyright (c) 2023, Nirali and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document

IGNORE_PMO_LINK_DEPARTMENTS = {"Computer Aided Designing - GEPL"}


class DepartmentIROperation(Document):
	def get_invalid_links(self, is_submittable=False):
		invalid_links, cancelled_links = super().get_invalid_links(is_submittable=is_submittable)

		if self._current_department() in IGNORE_PMO_LINK_DEPARTMENTS:
			ignored = {"parent_manufacturing_order"}
			invalid_links = [l for l in invalid_links if l[0] not in ignored]
			cancelled_links = [l for l in cancelled_links if l[0] not in ignored]

		return invalid_links, cancelled_links

	def _current_department(self):
		parent = getattr(self, "parent_doc", None)
		if parent is not None:
			return parent.get("current_department")
		if self.parent:
			return frappe.db.get_value("Department IR", self.parent, "current_department")
