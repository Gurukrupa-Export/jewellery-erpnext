// A draft Physical Stock Reconciliation shows the workflow state of its Stock Reconciliation or Daily Stock
// Reconciliation (Draft, Send For Approval) instead of Frappe's plain "Draft". frappe.get_indicator uses these settings for both the
// list and the form header. Submitted / Cancelled keep Frappe's own indicators: the child is
// submitted and cancelled together with its Stock Reconciliation or Daily Stock Reconciliation.
const CHILD_RECO_DRAFT_STATES = {
	Draft: "red",
	"Send For Approval": "orange",
};

frappe.listview_settings["Physical Stock Reconciliation"] = {
	add_fields: ["stock_reconciliation_status", "docstatus"],
	has_indicator_for_draft: true,

	get_indicator(doc) {
		if (doc.docstatus !== 0) return;
		const state =
			doc.stock_reconciliation_status in CHILD_RECO_DRAFT_STATES
				? doc.stock_reconciliation_status
				: "Draft";
		return [__(state), CHILD_RECO_DRAFT_STATES[state], `stock_reconciliation_status,=,${state}`];
	},
};
