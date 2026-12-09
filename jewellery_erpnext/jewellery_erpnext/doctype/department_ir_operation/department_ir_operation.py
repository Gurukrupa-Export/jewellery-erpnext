# Copyright (c) 2023, Nirali and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


class DepartmentIROperation(Document):
	def get_invalid_links(self, is_submittable=False):
		pass
