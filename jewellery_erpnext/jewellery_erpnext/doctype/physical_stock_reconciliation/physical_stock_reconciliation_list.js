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
		const status = doc.stock_reconciliation_status;
		// A draft count of one submitted before counts followed it is still a draft.
		const state = !status || ["Submitted", "Cancelled"].includes(status) ? "Draft" : status;
		return [
			__(state),
			CHILD_RECO_DRAFT_STATES[state] || "orange", // an approval step the Workflow calls something else
			`stock_reconciliation_status,=,${state}`,
		];
	},
};
