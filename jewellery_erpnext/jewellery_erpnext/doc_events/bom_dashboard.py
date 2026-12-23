from frappe import _


def get_data(data):
	"""List on a BOM the Sales Orders whose item rows use it (Sales Order Item.bom)."""
	data.setdefault("non_standard_fieldnames", {})["Sales Order"] = "bom"
	data["transactions"].append({"label": _("Selling"), "items": ["Sales Order"]})
	data.setdefault("disable_create_buttons", []).append("Sales Order")
	return data
