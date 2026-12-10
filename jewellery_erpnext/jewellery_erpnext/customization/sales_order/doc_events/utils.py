import frappe
from frappe import _
from frappe.query_builder import DocType

from jewellery_erpnext.utils import set_value_for_names


def update_delivery_date(self):
	if self.custom_updated_delivery_date:
		pmo_list = frappe.db.get_list(
			"Parent Manufacturing Order", {"sales_order": self.name}, pluck="name"
		)

		# One UPDATE for every PMO of the order instead of one per PMO (up to ~200).
		if pmo_list:
			set_value_for_names(
				"Parent Manufacturing Order",
				pmo_list,
				{"custom_updated_delivery_date": self.custom_updated_delivery_date},
			)

		frappe.msgprint(_("Update Delivery Date is updated"))


def validate_duplicate_so(self):
	to_remove = []

	if self.status != "Closed" and self.docstatus == 0:
		for idx, row in enumerate(self.items):
			if self.po_no:
				row.custom_child_po_no = f"{self.po_no}/{idx + 1}"
			if row.qty == 0:
				to_remove.append(row)

			if row.serial_no:
				so = DocType("Sales Order")
				soi = DocType("Sales Order Item")
				values = (
					frappe.qb.from_(so)
					.inner_join(soi)
					.on(soi.parent == so.name)
					.select(soi.name)
					.where(soi.qty > soi.delivered_qty)
					.where(soi.serial_no == row.serial_no)
					.where(soi.parent != self.name)
					.where(so.customer == self.customer)
				).run(as_dict=1)

				if values:
					frappe.throw(_("Sales Order exists with same Serial Number"))

	for row in to_remove:
		self.remove(row)
