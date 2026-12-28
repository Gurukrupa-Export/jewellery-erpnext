// Copyright (c) 2026, Nirali and contributors
// For license information, please see license.txt

// Everything shown here is worked out on the server (daily_stock_reconciliation.py). This script
// only calls the two buttons and colours the result.

const DSR_METHOD =
	"jewellery_erpnext.jewellery_erpnext.doctype.daily_stock_reconciliation.daily_stock_reconciliation";
// The grid draws an empty string as the plain value (0), so a blank cell needs a space.
const DSR_BLANK = "&nbsp;";
const DSR_STATUS_COLOURS = {
	"Not Counted": "orange",
	Matched: "green",
	"Within Tolerance": "blue",
	Excess: "purple",
	Shortage: "red",
};

// The grid gives every row one fixed height; here a row grows to show its whole Likely Reason.
const DSR_ROW = `.frappe-control[data-fieldname="stock_comparison"] .grid-body .grid-row:not(.grid-row-open) .data-row`;
const DSR_STYLE = `
	${DSR_ROW}, ${DSR_ROW} > .col { height: auto !important; min-height: 43px; max-height: none; }
	${DSR_ROW} [data-fieldname="likely_reason"] .static-area { white-space: normal; }
`;

frappe.ui.form.on("Daily Stock Reconciliation", {
	setup(frm) {
		frappe.dom.set_style(DSR_STYLE, "daily-stock-reconciliation-style");
		frm.set_query("warehouse", () => ({
			filters: { company: frm.doc.company, is_group: 0, disabled: 0 },
		}));
		// The counts are never cancelled with their check; the server only frees them.
		frm.ignore_doctypes_on_cancel_all = ["Physical Stock Reconciliation"];
		// An existing count is chosen here, never created: no "+" in Connections or in the field.
		frm.set_query("physical_stock_reconciliation", () => ({
			filters: {
				company: frm.doc.company,
				set_warehouse: frm.doc.warehouse,
				posting_date: frm.doc.posting_date,
				docstatus: ["!=", 2],
				stock_reconcillation: ["is", "not set"],
				daily_stock_reconciliation: ["in", ["", frm.doc.name]],
			},
		}));
		const can_create = frm.can_create.bind(frm);
		frm.can_create = (doctype) => doctype !== "Physical Stock Reconciliation" && can_create(doctype);
		dsr_set_formatters();
	},

	refresh(frm) {
		dsr_set_formatters();
		frm.set_df_property("physical_stock_reconciliation", "only_select", 1);
		const editable = frm.doc.docstatus === 0 && ["", "Draft"].includes(frm.doc.workflow_state || "");
		frm.toggle_display("get_warehouse_wise_stock", editable);
		frm.toggle_display("get_physical_recon", editable && !frm.is_new());
		["company", "posting_date", "warehouse", "physical_stock_reconciliation", "explanation"].forEach(
			(field) => frm.set_df_property(field, "read_only", editable ? 0 : 1)
		);
		if (frm.doc.warehouse && !frm.is_new()) {
			frm.add_custom_button(
				__("Stock Ledger"),
				() =>
					frappe.set_route("query-report", "Stock Ledger", {
						company: frm.doc.company,
						warehouse: [frm.doc.warehouse],
						from_date: frappe.datetime.add_days(frm.doc.posting_date, -7),
						to_date: frm.doc.posting_date,
					}),
				__("View")
			);
		}
	},

	company: dsr_clear_stock,
	posting_date: dsr_clear_stock,
	warehouse: dsr_clear_stock,

	async get_warehouse_wise_stock(frm) {
		for (const field of ["company", "posting_date", "warehouse"]) {
			if (!frm.doc[field]) {
				frappe.msgprint(__("Select the {0} first.", [__(frappe.meta.get_label(frm.doctype, field))]));
				return;
			}
		}
		await frm.call({ doc: frm.doc, method: "get_warehouse_wise_stock", freeze: true });
		frm.refresh();
		if ((frm.doc.items || []).length) {
			frm.dirty();
			frappe.show_alert({
				message: __("{0} batches of {1} items fetched. Save to keep them.", [
					frm.doc.items.length,
					(frm.doc.stock_comparison || []).length ||
						new Set(frm.doc.items.map((row) => row.item_code)).size,
				]),
				indicator: "green",
			});
		}
	},

	async get_physical_recon(frm) {
		if (frm.is_dirty()) await frm.save();
		const result = await frappe.xcall(`${DSR_METHOD}.get_physical_recon`, {
			name: frm.doc.name,
		});
		await frm.reload_doc();
		dsr_show_result(result);
	},
});

// A changed header makes the fetched stock another day's or another warehouse's.
function dsr_clear_stock(frm) {
	if (!(frm.doc.items || []).length) return;
	["items", "item_group_summary", "stock_comparison", "purity_difference", "mismatch_trail"].forEach(
		(table) => frm.clear_table(table)
	);
	frm.doc.physical_stock_reconciliation = null;
	frm.doc.stock_fetched_on = null;
	frm.doc.grand_total_gram = 0;
	frm.refresh_fields();
}

function dsr_show_result({ counted, message, approval_required, not_counted }) {
	if (!counted) {
		frappe.msgprint({
			title: __("Nothing Counted Yet"),
			message: __("The Physical Stock Reconciliation has no counted quantity."),
			indicator: "orange",
		});
		return;
	}
	const lines = (message || "").split("\n").map((line) => `<p>${frappe.utils.escape_html(line)}</p>`);
	if (approval_required) {
		lines.push(
			`<p><b>${__(
				"This is above tolerance. Fill Explanation for Approval, then use Send For Approval: it goes to the Chief of Production."
			)}</b></p>`
		);
	}
	frappe.msgprint({
		title: approval_required
			? __("Stock Does Not Match")
			: not_counted
			? __("Some Items Were Not Counted")
			: __("Within Tolerance"),
		message: lines.join(""),
		indicator: approval_required ? "red" : not_counted ? "orange" : "green",
		wide: true,
	});
}

function dsr_set_formatters() {
	const set = (doctype, fieldname, formatter) => {
		const df = frappe.meta.docfield_map?.[doctype]?.[fieldname];
		if (df) df.formatter = formatter;
	};
	set("Daily Stock Comparison", "status", (value) =>
		value
			? `<span class="indicator-pill no-indicator-dot ${DSR_STATUS_COLOURS[value] || "gray"}">${__(
					value
			  )}</span>`
			: ""
	);
	["difference_qty", "difference_weight"].forEach((field) =>
		set("Daily Stock Comparison", field, dsr_signed)
	);
	// Kept as text, not as links: a link here would stop the entry it names from being cancelled.
	const open_as = (doctype) => (value, df, options, doc) => {
		const target = typeof doctype === "function" ? doctype(doc) : doctype;
		return value && target
			? frappe.utils.get_form_link(target, value, true)
			: frappe.utils.escape_html(value || "");
	};
	set(
		"Daily Stock Mismatch Trail",
		"voucher_no",
		open_as((doc) => doc?.voucher_type)
	);
	set("Daily Stock Mismatch Trail", "work_order", open_as("Manufacturing Work Order"));
	set("Daily Stock Mismatch Trail", "batch_no", open_as("Batch"));
	// Not counted is not zero: leave the physical side blank.
	set("Daily Stock Comparison", "physical_qty", (value, df, options, doc) =>
		doc && !cint(doc.counted) ? DSR_BLANK : frappe.form.formatters.Float(value, df, options, doc)
	);
}

function dsr_signed(value, df, options, doc) {
	if (doc && !cint(doc.counted)) return DSR_BLANK;
	const text = frappe.form.formatters.Float(value, df, options, doc);
	if (!flt(value)) return text;
	return `<div class="${flt(value) > 0 ? "text-success" : "text-danger"}">${text}</div>`;
}
