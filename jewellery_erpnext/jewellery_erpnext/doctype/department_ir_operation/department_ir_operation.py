# Copyright (c) 2023, Nirali and contributors
# For license information, please see license.txt

# import frappe
from frappe.model.document import Document


class DepartmentIROperation(Document):
	def get_invalid_links(self, is_submittable=False):
		invalid_links, cancelled_links = super().get_invalid_links(is_submittable=is_submittable)
		ignored = {"parent_manufacturing_order"}
		return (
			[l for l in invalid_links if l[0] not in ignored],
			[l for l in cancelled_links if l[0] not in ignored],
		)
