// Copyright (c) 2024, 8848 Digital LLP and contributors
// For license information, please see license.txt

frappe.ui.form.on("Physical Stock Reconciliation", {
	setup(frm) {
		// Only the Stock Reconciliations in Draft, of this child's department.
		frm.set_query("stock_reconcillation", () => ({
			query: "jewellery_erpnext.jewellery_erpnext.customization.stock_reconciliation.stock_reonciliation.draft_stock_reconciliation_query",
			filters: { department: frm.doc.department || "" },
		}));
	},

	stock_reconcillation(frm) {
		//     if(frm.doc.previous_child_stock_reconciliation==0){
		//         {frm.doc.items.forEach(function(item) {
		//         frm.set_query("item_code","items", function() {
		//             return {
		//                 filters: {
		//                     'warehouse': item.warehouse
		//                 }
		//             }
		//         })
		//     })
		// }
		//     }
		if (frm.doc.stock_reconcillation && frm.doc.set_warehouse) {
			frm.doc.items.forEach(function (item) {
				item.warehouse = frm.doc.set_warehouse;
			});
			frm.refresh_field("items");
		}
		frappe.call({
			method: "fetch_stock_reconciliation_item",
			doc: frm.doc,
			callback: function () {
				refresh_field("items");
			},
		});
	},
	get_previous_child_stock_reconcilliation_number(frm) {
		frappe.call({
			method: "fetch_previous_child_stock_reconcilation",
			doc: frm.doc,
			callback: function (r) {
				frm.doc.previous_child_stock.forEach(function (item) {
					if (r.message) {
						// frappe.module.set_value(item.stock_reconciliation_number,r.message)
						item.stock_reconciliation_number = r.message;
					}
				});
				frm.refresh_field("previous_child_stock");
			},
		});
	},
});

// While its Stock Reconciliation waits for approval the rows are fixed (the server refuses a change:
// PhysicalStockReconciliation.before_validate). The scan fields add rows (DB Client Script
// "Child Stock Reconcilation", kept under its old name), so they are locked too. Header fields stay
// editable.
const CHILD_SR_APPROVAL_STATE = "Send For Approval";
const CHILD_SR_ROW_FIELDS = ["items", "scan_barcode", "scan_barcode_manufacturing_work_order"];

frappe.ui.form.on("Physical Stock Reconciliation", {
	refresh(frm) {
		const locked =
			frm.doc.docstatus === 0 && frm.doc.stock_reconciliation_status === CHILD_SR_APPROVAL_STATE;
		CHILD_SR_ROW_FIELDS.forEach((fieldname) => {
			if (!frm.fields_dict[fieldname]) return;
			const base = frappe.meta.get_docfield(frm.doctype, fieldname);
			frm.set_df_property(fieldname, "read_only", locked ? 1 : cint(base?.read_only));
		});
	},
});

// Pure weight = qty x purity % / 100, truncated to 3 decimals (metal and finding items, else 0). The
// server recomputes it on save (PhysicalStockReconciliation.set_pure_weight); this keeps the grid
// current while typing.
frappe.ui.form.on("Child Stock Reconcilation Item", {
	item_code: set_child_pure_weight,
	qty: set_child_pure_weight,
});

// qty x purity % / 100 cut (never rounded up) to 3 decimals, as stock_reonciliation.pure_weight.
// Whole numbers (qty in 0.001, purity in 0.0001, product in 1e-9), so 1.835 never becomes 1.834.
function physical_pure_weight(qty, purity) {
	const units = Math.round(flt(qty) * 1e3) * Math.round(flt(purity) * 1e4);
	return Math.trunc(units / 1e6) / 1e3 || 0;
}

async function set_child_pure_weight(frm, cdt, cdn) {
	const row = locals[cdt][cdn];
	frm._purity_cache = frm._purity_cache || {};
	if (row.item_code && !(row.item_code in frm._purity_cache)) {
		const found = await frappe.xcall(
			"jewellery_erpnext.jewellery_erpnext.customization.stock_reconciliation.stock_reonciliation.get_purity_percentages",
			{ item_codes: [row.item_code] }
		);
		frm._purity_cache[row.item_code] = flt((found || {})[row.item_code]);
	}
	const purity = row.item_code ? frm._purity_cache[row.item_code] : 0;
	const pure_weight = purity ? physical_pure_weight(row.qty, purity) : 0;
	if (flt(row.pure_weight) !== pure_weight) {
		frappe.model.set_value(cdt, cdn, "pure_weight", pure_weight);
	}
}

// function:get_items(frm) {

// },

// Counting for a Daily Stock Reconciliation: the items are added or scanned by hand.
// "Counted" ticks itself when a quantity or weight is entered and unticks itself when both are cleared;
// tick it by hand for a real zero.
frappe.ui.form.on("Physical Stock Reconciliation", {
	setup(frm) {
		frm.set_query("daily_stock_reconciliation", () => ({
			filters: {
				department: frm.doc.department || "",
				docstatus: 0,
				workflow_state: ["in", ["", "Draft"]],
			},
		}));
	},

	onload(frm) {
		daily_set_department(frm);
	},

	refresh(frm) {
		frm._daily_weighed = new Set();
		// Everybody but a System Manager counts for the department of their own Employee record.
		frm.set_df_property("department", "read_only", frappe.user.has_role("System Manager") ? 0 : 1);
		daily_set_formatter();
		daily_count_grid(frm);
		// Opened from the Daily Stock Reconciliation: the link is already set, no change event fires.
		if (frm.is_new() && frm.doc.daily_stock_reconciliation && !frm.doc.set_warehouse) {
			daily_fetch_header(frm);
		}
		daily_lock_while_waiting(frm);
		daily_say_submitted_together(frm);
	},

	// A daily check of the department chosen before does not belong to this count.
	department(frm) {
		const before = frm._daily_department;
		frm._daily_department = frm.doc.department;
		if (before && before !== frm.doc.department && frm.doc.daily_stock_reconciliation) {
			frm.set_value("daily_stock_reconciliation", null);
		}
	},

	daily_stock_reconciliation(frm) {
		daily_count_grid(frm);
		if (frm.doc.daily_stock_reconciliation) daily_fetch_header(frm);
	},
});

frappe.ui.form.on("Child Stock Reconcilation Item", {
	// Clearing the quantity clears the count, so its weight goes too: left behind, it would keep
	// Counted ticked and make a zero. A weight entered just now stays: the quantity comes from it.
	async qty(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (
			frm.doc.daily_stock_reconciliation &&
			!flt(row.qty) &&
			flt(row.gross_weight) &&
			!frm._daily_weighed?.has(cdn)
		) {
			await frappe.model.set_value(cdt, cdn, "gross_weight", 0);
		}
		daily_mark_counted(frm, cdt, cdn);
	},
	gross_weight(frm, cdt, cdn) {
		if (flt(locals[cdt][cdn].gross_weight)) frm._daily_weighed?.add(cdn);
		else frm._daily_weighed?.delete(cdn);
		daily_mark_counted(frm, cdt, cdn);
	},
});

// While its daily check waits for approval nothing here can change (the server refuses every save:
// PhysicalStockReconciliation.validate_daily_link).
function daily_lock_while_waiting(frm) {
	const state = frm.doc.stock_reconciliation_status;
	const waiting = Boolean(
		frm.doc.docstatus === 0 && frm.doc.daily_stock_reconciliation && state && state !== "Draft"
	);
	if (!waiting && !frm._daily_locked) return;
	frm._daily_locked = waiting;
	frm.fields.forEach(({ df }) => {
		if (!df.fieldname || frappe.model.layout_fields.includes(df.fieldtype)) return;
		// The department has its own rule, set on every refresh.
		if (!waiting && df.fieldname === "department") return;
		const base = frappe.meta.get_docfield(frm.doctype, df.fieldname);
		frm.set_df_property(df.fieldname, "read_only", waiting ? 1 : cint(base?.read_only));
	});
	if (!waiting) return;
	frm.disable_save();
	frm.dashboard.clear_headline(); // Frappe's "Submit this document to confirm"
	frm.set_intro(
		__("Nothing can be changed here: {0} is {1}.", [
			frappe.utils.get_form_link(
				"Daily Stock Reconciliation",
				frm.doc.daily_stock_reconciliation,
				true
			),
			__(state),
		]),
		"orange"
	);
}

// It is submitted with its daily check (the server refuses it alone), so no Submit button until then.
function daily_say_submitted_together(frm) {
	if (
		frm.is_new() ||
		frm.doc.docstatus !== 0 ||
		!frm.doc.daily_stock_reconciliation ||
		frm.doc.stock_reconciliation_status !== "Draft"
	) {
		return;
	}
	if (!frm.is_dirty()) frm.page.clear_primary_action();
	frm.dashboard.clear_headline();
	frm.set_intro(
		__("This count is submitted together with {0}.", [
			frappe.utils.get_form_link(
				"Daily Stock Reconciliation",
				frm.doc.daily_stock_reconciliation,
				true
			),
		]),
		"blue"
	);
}

// Not counted yet is not zero: show it empty.
function daily_set_formatter() {
	const fields = frappe.meta.docfield_map?.["Child Stock Reconcilation Item"] || {};
	const blank_until_counted = (value, docfield, options, doc) =>
		doc && cur_frm?.doc.daily_stock_reconciliation && !cint(doc.counted) && !flt(value)
			? "&nbsp;" // the grid draws an empty string as 0
			: frappe.form.formatters.Float(value, docfield, options, doc);
	["qty", "gross_weight"].forEach((field) => {
		if (fields[field]) fields[field].formatter = blank_until_counted;
	});
}

async function daily_set_department(frm) {
	if (!frm.is_new() || frm.doc.amended_from) return;
	const chooses = frappe.user.has_role("System Manager");
	if (chooses && frm.doc.department) return;
	const { department } = await frappe.xcall(
		"jewellery_erpnext.jewellery_erpnext.doctype.daily_stock_reconciliation.daily_stock_reconciliation.my_department"
	);
	if (department) {
		if (!(chooses && frm.doc.department)) await frm.set_value("department", department);
	} else if (!chooses) {
		frappe.msgprint({
			title: __("Department Missing"),
			message: __(
				"Your user has no active Employee record with a department, so you can't make a count. Ask HR to set it."
			),
			indicator: "orange",
		});
	}
}

async function daily_fetch_header(frm) {
	if (frm._daily_fetching) return;
	frm._daily_fetching = true;
	try {
		await frm.call({ doc: frm.doc, method: "fetch_daily_stock_header", freeze: true });
		frm.refresh_fields();
		daily_count_grid(frm);
	} finally {
		frm._daily_fetching = false;
	}
}

function daily_mark_counted(frm, cdt, cdn) {
	const row = locals[cdt][cdn];
	// A work order that was scanned was found, with or without a weight.
	if (!frm.doc.daily_stock_reconciliation || (row.manufacturing_work_order && !row.item_code)) return;
	const counted = flt(row.qty) || flt(row.gross_weight) ? 1 : 0;
	if (cint(row.counted) === counted) return;
	frappe.model.set_value(cdt, cdn, "counted", counted);
	if (!counted) {
		frappe.show_alert({
			message: __("Row {0} is not counted now. Tick Counted if it is really zero.", [row.idx]),
			indicator: "orange",
		});
	}
}

// Item, Quantity, Weight, Counted for a daily count (Work Order, Weight when the check covers work
// orders); the usual columns otherwise.
async function daily_count_grid(frm) {
	const grid = frm.fields_dict.items?.grid;
	const name = frm.doc.daily_stock_reconciliation;
	const daily = Boolean(name);
	if (!grid) return;
	const type = daily
		? (await frappe.db.get_value("Daily Stock Reconciliation", name, "check_type")).message?.check_type
		: null;
	if (frm.doc.daily_stock_reconciliation !== name) return;
	const work_orders = Boolean(type) && type !== "Items";
	const layout = daily ? (work_orders ? "work orders" : "items") : "";
	if ((frm._daily_grid || "") === layout) return;
	frm._daily_grid = layout;
	const change = (fieldname, values) =>
		Object.entries(values).forEach(([property, value]) =>
			grid.update_docfield_property(fieldname, property, value)
		);
	const items = daily && !work_orders;
	change("counted", { hidden: items ? 0 : 1, in_list_view: items ? 1 : 0 });
	change("manufacturing_work_order", { in_list_view: work_orders ? 1 : 0, columns: 3 });
	["item_code", "qty", "pure_weight"].forEach((field) =>
		change(field, { in_list_view: work_orders ? 0 : 1 })
	);
	change("gross_weight", {
		in_list_view: daily ? 1 : 0,
		columns: 2,
		label: daily ? __("Weight (g)") : __("Gross Weight"),
	});
	["warehouse", "valuation_rate"].forEach((field) => change(field, { in_list_view: daily ? 0 : 1 }));
	grid.reset_grid();
}
