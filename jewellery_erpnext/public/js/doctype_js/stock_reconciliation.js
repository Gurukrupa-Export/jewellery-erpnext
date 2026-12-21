// Stock Reconciliation enhancements:
// - live Item Group summary, pure weight and positive / negative difference totals. The server
//   recomputes the same values on save (stock_reonciliation.set_reconciliation_summaries), so these
//   are display-only and never the source of truth;
// - "Fetch Items from Warehouse" with several items (or all of them) at once;
// - "Fetch Items from Employee Warehouse" (Employee Raw Material ticked): the same over every
//   employee (child) warehouse of the chosen parent warehouses;
// - Department from the current user's Employee on a new document.

const SR_METHODS =
	"jewellery_erpnext.jewellery_erpnext.customization.stock_reconciliation.stock_reonciliation";
const SR_PRECISION = 3;
// Stock UOM -> grams. carat / 5 = gram (carat x 0.2). Other UOMs have no gram value.
const SR_GRAM_FACTORS = { Gram: 1, Carat: 0.2 };
// Item groups whose summary row never shows a pure weight (as NO_PURE_WEIGHT_GROUPS on the server).
const SR_NO_PURE_WEIGHT_GROUPS = ["Alloy"];
const SR_EMPLOYEE_BUTTON = __("Fetch Items from Employee Warehouse");

frappe.ui.form.on("Stock Reconciliation", {
	onload(frm) {
		// ERPNext's "Fetch Items from Warehouse" button calls frm.events.get_items. Set in onload,
		// not setup: onload runs after every script's setup, so an older DB Client Script that
		// still overrides get_items in its setup cannot replace this dialog.
		frm.events.get_items = (frm) => sr_get_items_dialog(frm);
		sr_set_department_from_employee(frm);
		sr_colour_differences();
		sr_take_over_get_child_button();
	},

	setup() {
		sr_colour_differences();
		sr_take_over_get_child_button();
	},

	refresh(frm) {
		sr_toggle_employee_button(frm);
		sr_toggle_mwo_comparison(frm);
		// A meta re-sync re-runs the DB Client Script, which adds its button handler again.
		sr_take_over_get_child_button();
		// onload runs once per document per session, but a reload (Reload, save, submit, reopening
		// from the list) re-syncs the meta and replaces the docfields, dropping the formatters.
		if (sr_colour_differences()) {
			frm.refresh_fields([
				"custom_positive_difference_qty",
				"custom_negative_difference_qty",
				"custom_stock_comparison",
				"custom_purity_difference_summary",
			]);
		}
	},

	custom_main_screen(frm) {
		sr_toggle_employee_button(frm);
	},

	// Also triggered by the "Stock Reconciliation Get work Order" Client Script once it has
	// filled Stock Comparison.
	jewellery_recalculate_summaries(frm) {
		sr_recalculate(frm);
	},
});

frappe.ui.form.on("Stock Reconciliation Item", {
	item_code: sr_schedule_recalculate,
	qty: sr_schedule_recalculate,
	item_group: sr_schedule_recalculate,
	stock_uom: sr_schedule_recalculate,
	items_remove(frm) {
		sr_schedule_recalculate(frm);
		sr_toggle_mwo_comparison(frm);
	},
	custom_manufacturing_work_order: sr_toggle_mwo_comparison,
});

// "Manufacturing Work Order Comparison" (custom_mwo, drawn by the DB Client Script "Stock
// Reconciliation Get work Order"): only on a work-order reconciliation, i.e. when an Items row has a
// Manufacturing Work Order (the rule that keys Stock Comparison by work order,
// stock_reonciliation._comparison_by_work_order). An item reconciliation has nothing to compare there.
function sr_toggle_mwo_comparison(frm) {
	if (!frm.fields_dict.custom_mwo) return;
	const by_work_order = (frm.doc.items || []).some((row) => row.custom_manufacturing_work_order);
	frm.toggle_display("custom_mwo", by_work_order);
}

frappe.ui.form.on("Stock Comparison", {
	qty: sr_schedule_recalculate,
	currenty_qty: sr_schedule_recalculate,
	custom_stock_comparison_remove: sr_schedule_recalculate,
});

// Positive amounts green, negative red (zero stays neutral). The difference is physical - this
// reconciliation, so positive = more counted than the books hold. Display only: a formatter on the
// docfield, used by the read-only header totals and the Stock Comparison grid.
const SR_SIGN_COLOURS = [
	// [doctype, fieldname, which sign the stored value means]
	["Stock Reconciliation", "custom_positive_difference_qty", "positive"],
	["Stock Reconciliation", "custom_negative_difference_qty", "negative"], // stored as a magnitude
	["Stock Comparison", "diff_qty", "signed"],
	["Stock Comparison", "pure_weight", "signed"],
	["Stock Reconciliation Purity Difference", "positive_difference_qty", "positive"],
	["Stock Reconciliation Purity Difference", "negative_difference_qty", "negative"], // a magnitude
	["Stock Reconciliation Purity Difference", "pure_positive_difference_qty", "positive"],
	["Stock Reconciliation Purity Difference", "pure_negative_difference_qty", "negative"], // a magnitude
];

function sr_sign_formatter(sign) {
	return (value, docfield, options, doc) => {
		const html = frappe.form.formatters.Float(value, docfield, options, doc);
		const v = flt(value);
		let cls = "";
		if (sign === "positive" && v > 0) cls = "text-success";
		else if (sign === "negative" && v > 0) cls = "text-danger";
		else if (sign === "signed") cls = v > 0 ? "text-success" : v < 0 ? "text-danger" : "";
		return cls ? `<div class="${cls}">${html}</div>` : html;
	};
}

// One function per sign, so "already attached?" is an identity check that survives frappe
// replacing the docfield objects when it re-syncs the meta.
const SR_SIGN_FORMATTERS = {
	positive: sr_sign_formatter("positive"),
	negative: sr_sign_formatter("negative"),
	signed: sr_sign_formatter("signed"),
};

// (Re)attach the colour formatters wherever they are missing; true when any was attached.
function sr_colour_differences() {
	let attached = false;
	SR_SIGN_COLOURS.forEach(([doctype, fieldname, sign]) => {
		const df = frappe.meta.docfield_map?.[doctype]?.[fieldname];
		if (!df || df.formatter === SR_SIGN_FORMATTERS[sign]) return;
		df.formatter = SR_SIGN_FORMATTERS[sign];
		attached = true;
	});
	return attached;
}

function sr_schedule_recalculate(frm) {
	// Several fields change together (item_code fetches item_group and stock_uom): recalculate once.
	clearTimeout(frm._sr_recalculate_timer);
	frm._sr_recalculate_timer = setTimeout(() => sr_recalculate(frm), 300);
}

async function sr_purities(frm, item_codes) {
	frm._sr_purity_cache = frm._sr_purity_cache || {};
	const cache = frm._sr_purity_cache;
	const missing = [...new Set(item_codes.filter((code) => code && !(code in cache)))];
	if (missing.length) {
		const found = await frappe.xcall(`${SR_METHODS}.get_purity_percentages`, {
			item_codes: missing,
		});
		missing.forEach((code) => (cache[code] = flt((found || {})[code])));
	}
	return cache;
}

// qty x purity % / 100 in whole units of 1e-9 (qty in 0.001, purity in 0.0001): exact, so a sum
// of rows is exact too and 1.835 never becomes 1.834 (stock_reonciliation.pure_weight_exact).
function sr_pure_units(qty, purity) {
	return Math.round(flt(qty) * 1e3) * Math.round(flt(purity) * 1e4);
}

// Pure weight units cut (never rounded up) to 3 decimals: 0.45875 -> 0.458, -1.146875 -> -1.146
// (stock_reonciliation.truncate_pure_weight).
function sr_truncate_pure_units(units) {
	return Math.trunc(units / 1e6) / 1e3 || 0;
}

function sr_pure_weight(qty, purity) {
	return purity ? sr_truncate_pure_units(sr_pure_units(qty, purity)) : 0;
}

// The physical quantity is a count once Get Physical fetched it, or when it is non-zero (typed in);
// stock_reonciliation._child_qty_known.
function sr_child_qty_known(row) {
	return Boolean(cint(row.child_qty_fetched) || flt(row.qty));
}

async function sr_recalculate(frm) {
	if (frm.doc.docstatus !== 0) return;
	const items = frm.doc.items || [];
	const comparison = frm.doc.custom_stock_comparison || [];
	const purity = await sr_purities(frm, [
		...items.map((row) => row.item_code),
		...comparison.map((row) => row.item_code),
	]);

	// Pure weight of each item row
	if (frappe.meta.has_field("Stock Reconciliation Item", "custom_pure_weight")) {
		items.forEach((row) => {
			row.custom_pure_weight = sr_pure_weight(row.qty, purity[row.item_code]);
		});
	}

	// Item Group summary, with the pure weight of its metal / finding rows ("" for Alloy and for
	// groups without them)
	if (frappe.meta.has_field(frm.doctype, "custom_item_group_summary")) {
		const totals = {};
		const pure = {};
		items.forEach((row) => {
			if (!row.item_code) return;
			const key = JSON.stringify([row.item_group || "", row.stock_uom || ""]);
			totals[key] = (totals[key] || 0) + flt(row.qty);
			if (!SR_NO_PURE_WEIGHT_GROUPS.includes(row.item_group) && purity[row.item_code]) {
				// Exact, truncated once per group below (as on the server).
				pure[key] = (pure[key] || 0) + sr_pure_units(row.qty, purity[row.item_code]);
			}
		});
		frm.clear_table("custom_item_group_summary");
		let grand_total = 0;
		Object.keys(totals)
			.sort()
			.forEach((key) => {
				const [item_group, uom] = JSON.parse(key);
				const factor = SR_GRAM_FACTORS[uom];
				const in_gram = factor ? flt(totals[key] * factor, SR_PRECISION) : 0;
				grand_total += in_gram;
				const row = frm.add_child("custom_item_group_summary");
				row.item_group = item_group || null;
				row.uom = uom || null;
				row.total_qty = flt(totals[key], SR_PRECISION);
				row.total_qty_in_gram = in_gram;
				row.pure_weight =
					key in pure ? sr_truncate_pure_units(pure[key]).toFixed(SR_PRECISION) : "";
			});
		frm.doc.custom_grand_total_gram = flt(grand_total, SR_PRECISION);
	}

	// Signed difference (Physical Stock Reconciliation qty - Stock Reconciliation qty) and its totals
	let positive = 0;
	let negative = 0;
	const comparison_pure_weight = frappe.meta.has_field("Stock Comparison", "pure_weight");
	comparison.forEach((row) => {
		// A row not counted yet (Save added it before Get Physical) has no difference, as on the
		// server.
		row.diff_qty = sr_child_qty_known(row)
			? flt(flt(row.qty) - flt(row.currenty_qty), SR_PRECISION)
			: 0;
		if (row.diff_qty > 0) positive += row.diff_qty;
		if (row.diff_qty < 0) negative -= row.diff_qty;
		if (comparison_pure_weight) {
			row.pure_weight = sr_pure_weight(row.diff_qty, purity[row.item_code]);
		}
	});
	if (frappe.meta.has_field(frm.doctype, "custom_positive_difference_qty")) {
		frm.doc.custom_positive_difference_qty = flt(positive, SR_PRECISION);
		frm.doc.custom_negative_difference_qty = flt(negative, SR_PRECISION);
	}

	frm.refresh_fields([
		"items",
		"custom_item_group_summary",
		"custom_grand_total_gram",
		"custom_stock_comparison",
		"custom_positive_difference_qty",
		"custom_negative_difference_qty",
	]);
}

function sr_warehouse_filters(frm) {
	// The department's master warehouses, as in the earlier single-item dialog.
	return {
		company: frm.doc.company,
		department: frm.doc.custom_department,
		warehouse_type: ["in", ["Raw Material", "Reserve", "Scrap"]],
	};
}

async function sr_set_department_from_employee(frm) {
	if (!frm.is_new() || !frappe.meta.has_field(frm.doctype, "custom_department")) return;
	const { message } = await frappe.db.get_value(
		"Employee",
		{ user_id: frappe.session.user, status: "Active" },
		"department"
	);
	if (message && message.department && frm.doc.custom_department !== message.department) {
		frm.set_value("custom_department", message.department);
	}
}

function sr_toggle_employee_button(frm) {
	// "Employee Raw Material" box: fieldname custom_main_screen (gke_customization).
	frm.remove_custom_button(SR_EMPLOYEE_BUTTON);
	if (frm.doc.docstatus === 0 && cint(frm.doc.custom_main_screen) && !sr_items_locked(frm)) {
		frm.add_custom_button(SR_EMPLOYEE_BUTTON, () => sr_get_employee_items_dialog(frm));
	}
}

function sr_get_items_dialog(frm) {
	if (sr_items_locked(frm)) {
		sr_items_locked_message(frm);
		return;
	}
	const dialog = new frappe.ui.Dialog({
		title: __("Get Items"),
		fields: [
			{
				label: __("Warehouse"),
				fieldname: "warehouse",
				fieldtype: "Link",
				options: "Warehouse",
				reqd: 1,
				get_query: () => ({ filters: sr_warehouse_filters(frm) }),
				onchange() {
					dialog.set_value("item_codes", []);
					// Default Warehouse follows this field: set, replaced or cleared as it changes.
					sr_set_default_warehouse(frm, dialog.get_value("warehouse"));
				},
			},
			{
				label: __("Select All Items"),
				fieldname: "select_all",
				fieldtype: "Check",
				description: __("Fetch every item in the warehouse"),
			},
			{
				label: __("Items"),
				fieldname: "item_codes",
				fieldtype: "MultiSelectList",
				depends_on: "eval:!doc.select_all",
				get_data(txt) {
					const warehouse = dialog.get_value("warehouse");
					if (!warehouse) return [];
					return frappe.xcall(`${SR_METHODS}.get_warehouse_items`, { warehouse, txt });
				},
			},
			{
				label: __("Ignore Empty Stock"),
				fieldname: "ignore_empty_stock",
				fieldtype: "Check",
				// Ticked by default (items with no stock are skipped); the user can untick it.
				default: 1,
			},
		],
		primary_action_label: __("Update"),
		async primary_action(values) {
			const item_codes = values.item_codes || [];
			if (!values.select_all && !item_codes.length) {
				frappe.msgprint(__("Select at least one item, or tick Select All Items."));
				return;
			}
			const rows = await frappe.xcall(`${SR_METHODS}.get_items_for_reconciliation`, {
				warehouse: values.warehouse,
				posting_date: frm.doc.posting_date,
				posting_time: frm.doc.posting_time,
				company: frm.doc.company,
				item_codes,
				select_all: values.select_all ? 1 : 0,
				ignore_empty_stock: values.ignore_empty_stock ? 1 : 0,
			});
			dialog.hide();
			sr_add_fetched_items(frm, rows || []);
		},
	});
	dialog.show();
}

// The Get Items dialog's warehouse is the Default Warehouse (set_warehouse), which a Physical Stock
// Reconciliation fetches from its Stock Reconciliation: set when chosen, replaced when changed,
// cleared when emptied. Set directly, not with frm.set_value: ERPNext's set_warehouse handler
// (autofill_warehouse) would rewrite the warehouse of every row already in the table.
function sr_set_default_warehouse(frm, warehouse) {
	warehouse = warehouse || null;
	if ((frm.doc.set_warehouse || null) === warehouse) return;
	frm.doc.set_warehouse = warehouse;
	frm.refresh_field("set_warehouse");
	frm.dirty();
}

function sr_get_employee_items_dialog(frm) {
	if (!frm.doc.custom_department) {
		frappe.msgprint(__("Set the Department first."));
		return;
	}
	const dialog = new frappe.ui.Dialog({
		title: __("Get Items from Employee Warehouses"),
		fields: [
			{
				label: __("Parent Warehouse"),
				fieldname: "parent_warehouses",
				fieldtype: "MultiSelectList",
				reqd: 1,
				description: __("Items are fetched from every employee warehouse under these."),
				get_data(txt) {
					return frappe.xcall(`${SR_METHODS}.get_employee_parent_warehouses`, {
						department: frm.doc.custom_department,
						company: frm.doc.company,
						txt,
					});
				},
				onchange() {
					dialog.set_value("item_codes", []);
					// Default Warehouse follows the first Parent Warehouse: set, replaced or cleared.
					sr_set_default_warehouse(frm, (dialog.get_value("parent_warehouses") || [])[0]);
				},
			},
			{
				label: __("Select All Items"),
				fieldname: "select_all",
				fieldtype: "Check",
				description: __("Fetch every item in the employee warehouses"),
			},
			{
				label: __("Items"),
				fieldname: "item_codes",
				fieldtype: "MultiSelectList",
				depends_on: "eval:!doc.select_all",
				get_data(txt) {
					const parent_warehouses = dialog.get_value("parent_warehouses") || [];
					if (!parent_warehouses.length) return [];
					return frappe.xcall(`${SR_METHODS}.get_warehouse_items`, {
						parent_warehouses,
						txt,
					});
				},
			},
			{
				label: __("Ignore Empty Stock"),
				fieldname: "ignore_empty_stock",
				fieldtype: "Check",
				// Ticked by default (items with no stock are skipped); the user can untick it.
				default: 1,
			},
		],
		primary_action_label: __("Update"),
		async primary_action(values) {
			const parent_warehouses = values.parent_warehouses || [];
			const item_codes = values.item_codes || [];
			if (!parent_warehouses.length) {
				frappe.msgprint(__("Select at least one Parent Warehouse."));
				return;
			}
			if (!values.select_all && !item_codes.length) {
				frappe.msgprint(__("Select at least one item, or tick Select All Items."));
				return;
			}
			const rows = await frappe.xcall(`${SR_METHODS}.get_items_from_employee_warehouses`, {
				parent_warehouses,
				posting_date: frm.doc.posting_date,
				posting_time: frm.doc.posting_time,
				company: frm.doc.company,
				item_codes,
				select_all: values.select_all ? 1 : 0,
				ignore_empty_stock: values.ignore_empty_stock ? 1 : 0,
			});
			dialog.hide();
			sr_add_fetched_items(frm, rows || []);
		},
	});
	dialog.show();
}

function sr_add_fetched_items(frm, rows) {
	const key = (row) => [row.item_code, row.warehouse, row.batch_no || ""].join("::");

	// Drop the empty starter row (no item and no work order) before adding.
	const blank = (frm.doc.items || []).filter(
		(row) => !row.item_code && !row.custom_manufacturing_work_order
	);
	blank.forEach((row) => frappe.model.clear_doc(row.doctype, row.name));

	const existing = new Set((frm.doc.items || []).map(key));
	let added = 0;
	let skipped = 0;
	rows.forEach((row) => {
		if (existing.has(key(row))) {
			skipped++;
			return;
		}
		existing.add(key(row));
		const item = frm.add_child("items");
		$.extend(item, row);
		item.qty = item.qty || 0;
		item.valuation_rate = item.valuation_rate || 0;
		item.use_serial_batch_fields = cint(frappe.user_defaults?.use_serial_batch_fields);
		added++;
	});

	frm.refresh_field("items");
	sr_recalculate(frm);
	frappe.show_alert({
		message: __("{0} item(s) added, {1} already in the table", [added, skipped]),
		indicator: added ? "green" : "orange",
	});
}

// While the Stock Reconciliation waits for approval its Items and Stock Comparison rows are fixed
// (the server refuses a change: stock_reonciliation.validate_items_locked_in_approval). Header
// fields stay editable.
const SR_APPROVAL_STATE = "Send For Approval";
// Buttons that add or replace rows. "Get Work Orders" comes from the DB Client Script
// "Stock Reconciliation Get work Order", whose refresh runs after this one.
const SR_ROW_BUTTONS = [__("Fetch Items from Warehouse"), SR_EMPLOYEE_BUTTON, "Get Work Orders"];

frappe.ui.form.on("Stock Reconciliation", {
	refresh: sr_lock_items_for_approval,
});

function sr_items_locked(frm) {
	return frm.doc.docstatus === 0 && frm.doc.workflow_state === SR_APPROVAL_STATE;
}

function sr_items_locked_message(frm) {
	frappe.msgprint({
		title: __("Items Locked for Approval"),
		message: __("Items can't be changed while Stock Reconciliation {0} is in {1}.", [
			frm.doc.name,
			__(SR_APPROVAL_STATE),
		]),
		indicator: "orange",
	});
}

function sr_lock_items_for_approval(frm) {
	const locked = sr_items_locked(frm);
	// ERPNext's refresh already resets items' read_only (it keeps an Adjustment Entry read-only),
	// so only the lock is set here.
	if (locked) frm.set_df_property("items", "read_only", 1);
	// Stock Comparison and the scan field: locked, else back to their meta values.
	["scan_barcode", "custom_stock_comparison"].forEach((fieldname) => {
		if (!frm.fields_dict[fieldname]) return;
		const base = frappe.meta.get_docfield(frm.doctype, fieldname);
		frm.set_df_property(fieldname, "read_only", locked ? 1 : cint(base?.read_only));
	});
	// "Get Physical Stock Reconciliation" fills Stock Comparison.
	if (frm.fields_dict.custom_get_child_stock_reconcilliation) {
		const base = frappe.meta.get_docfield(frm.doctype, "custom_get_child_stock_reconcilliation");
		frm.toggle_display("custom_get_child_stock_reconcilliation", !locked && !cint(base?.hidden));
	}
	if (!locked) return;
	const remove_row_buttons = () => {
		if (!sr_items_locked(frm)) return;
		SR_ROW_BUTTONS.forEach((label) => frm.remove_custom_button(label));
	};
	remove_row_buttons();
	// Again once every refresh handler (DB Client Scripts included) has added its buttons.
	frappe.after_ajax(() => setTimeout(remove_row_buttons, 0));
}

// "Get Physical Stock Reconciliation": the physical side of Stock Comparison. This
// reconciliation's own quantities are put there on save
// (stock_reonciliation.sync_comparison_from_items), as rows "not counted yet" (child_qty_fetched
// 0, no difference); this button adds what every Physical Stock Reconciliation (not cancelled)
// counted, as totals, so pressing it again never double-counts, and marks every row fetched. It
// replaces the handler of the DB Client Script "Stock Reconciliation Get work Order" (one child at
// a time, both sides at once); the rest of that script is untouched.
const SR_GET_CHILD_BUTTON = "custom_get_child_stock_reconcilliation";

function sr_take_over_get_child_button() {
	const handlers = frappe.ui.form.handlers?.["Stock Reconciliation"]?.[SR_GET_CHILD_BUTTON] || [];
	if (handlers.length === 1 && handlers[0]._sr_get_child) return;
	frappe.ui.form.off("Stock Reconciliation", SR_GET_CHILD_BUTTON);
	frappe.ui.form.on("Stock Reconciliation", SR_GET_CHILD_BUTTON, (frm) => sr_get_child_quantities(frm));
	const added = frappe.ui.form.handlers["Stock Reconciliation"][SR_GET_CHILD_BUTTON];
	added[added.length - 1]._sr_get_child = true;
}

async function sr_get_child_quantities(frm) {
	if (frm.is_new()) {
		frappe.msgprint(__("Save the Stock Reconciliation first."));
		return;
	}
	if (sr_items_locked(frm)) {
		sr_items_locked_message(frm);
		return;
	}
	// Keyed by Manufacturing Work Order when any item row has one, else by Item Code (as the server).
	const by_work_order = (frm.doc.items || []).some((row) => row.custom_manufacturing_work_order);
	const { children = [], rows: totals = {} } = await frappe.xcall(
		`${SR_METHODS}.get_child_reconciliation_totals`,
		{ stock_reconciliation: frm.doc.name, by_work_order: by_work_order ? 1 : 0 }
	);
	if (!children.length) {
		frappe.msgprint(__("No Physical Stock Reconciliation is linked to {0}.", [frm.doc.name]));
		return;
	}
	const key = (row) => (by_work_order ? row.custom_manufacturing_work_order : row.item_code) || "";
	// This reconciliation's side from Items now, as the server does on save, so the differences
	// are right before saving (items added since the last save would otherwise show 0 here).
	const own = {};
	(frm.doc.items || []).forEach((row) => {
		const k = by_work_order ? row.custom_manufacturing_work_order : row.item_code;
		if (!k) return;
		own[k] = own[k] || { row, qty: 0, gross_weight: 0 };
		own[k].qty += flt(row.qty);
		own[k].gross_weight += flt(row.custom_gross_weight);
	});
	const set_own = (row, k) => {
		row.currenty_qty = own[k] ? flt(own[k].qty, SR_PRECISION) : 0;
		row.gross_weight_in_stock_reconciliation = own[k] ? flt(own[k].gross_weight, SR_PRECISION) : 0;
	};
	const seen = new Set();
	(frm.doc.custom_stock_comparison || []).forEach((row) => {
		const k = key(row);
		const total = totals[k];
		if (k) seen.add(k);
		set_own(row, k);
		// A row the children did not count gets 0 on their side: now a count, not "not counted
		// yet".
		row.qty = total ? flt(total.qty) : 0;
		row.custom_gross_weight = total ? flt(total.gross_weight) : 0;
		row.child_qty_fetched = 1;
		if (total) {
			row.item_code = row.item_code || total.item_code;
			row.warehouse = row.warehouse || total.warehouse;
			row.valuation_rate = row.valuation_rate || total.valuation_rate;
		}
	});
	// Keys not in the table yet: counted by a child and / or in Items.
	const add_row = (k, total, item) => {
		const row = frm.add_child("custom_stock_comparison");
		row.item_code = total?.item_code || item?.item_code;
		row.warehouse = total?.warehouse || item?.warehouse;
		row.valuation_rate = total?.valuation_rate || item?.valuation_rate;
		if (by_work_order) row.custom_manufacturing_work_order = k;
		row.qty = total ? flt(total.qty) : 0;
		row.custom_gross_weight = total ? flt(total.gross_weight) : 0;
		row.child_qty_fetched = 1;
		set_own(row, k);
		seen.add(k);
	};
	Object.entries(totals).forEach(([k, total]) => !seen.has(k) && add_row(k, total, own[k]?.row));
	Object.keys(own).forEach((k) => !seen.has(k) && add_row(k, null, own[k].row));
	frm.refresh_field("custom_stock_comparison");
	await sr_recalculate(frm);
	frm.dirty();
	frappe.msgprint({
		title: __("Physical Quantities Fetched"),
		message: __(
			"Quantities counted in {0} Physical Stock Reconciliation(s): {1}. Save to update the Purity-wise Difference.",
			[children.length, children.join(", ")]
		),
		indicator: "green",
	});
}
