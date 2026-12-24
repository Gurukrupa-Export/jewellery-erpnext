// A draft closed by the duplicate-serial popup (doc_events/sales_order_serial_hold.py) reads
// "Closed" instead of "Draft". Every other order keeps ERPNext's own indicator.
(() => {
	const settings = frappe.listview_settings["Sales Order"] || {};
	const core_indicator = settings.get_indicator;

	settings.add_fields = [...(settings.add_fields || []), "custom_closed"];
	// Without this the list labels every draft "Draft" and never asks get_indicator.
	settings.has_indicator_for_draft = 1;
	settings.get_indicator = function (doc) {
		if (doc.docstatus === 0) {
			return doc.custom_closed
				? [__("Closed"), "gray", "custom_closed,=,1"]
				: [__("Draft"), "red", "docstatus,=,0"];
		}
		return core_indicator && core_indicator(doc);
	};

	frappe.listview_settings["Sales Order"] = settings;
})();
