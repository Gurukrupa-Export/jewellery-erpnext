// Copyright (c) 2026, Nirali and contributors
// For license information, please see license.txt

// Everything shown here is worked out on the server (daily_stock_reconciliation.py). This script asks
// what to fetch (the same dialogs as the Stock Reconciliation: public/js/doctype_js/
// stock_reconciliation.js) and colours the result.

const DSR_METHOD =
	"jewellery_erpnext.jewellery_erpnext.doctype.daily_stock_reconciliation.daily_stock_reconciliation";
const DSR_SR_METHODS =
	"jewellery_erpnext.jewellery_erpnext.customization.stock_reconciliation.stock_reonciliation";
const DSR_ITEMS = "Items";
const DSR_PHYSICAL = "Physical Stock Reconciliation";
// The grid draws an empty string as the plain value (0), so a blank cell needs a space.
const DSR_BLANK = "&nbsp;";
const DSR_STATUS_COLOURS = {
	"Not Counted": "orange",
	Matched: "green",
	"Within Tolerance": "blue",
	Excess: "purple",
	Shortage: "red",
	"Not Weighed": "orange",
	"Not in List": "red",
};

// The grid gives every row one fixed height; here a row grows to show its whole Likely Reason.
const DSR_ROW = `.frappe-control:is([data-fieldname="stock_comparison"], [data-fieldname="work_orders"]) .grid-body .grid-row:not(.grid-row-open) .data-row`;
const DSR_STYLE = `
	${DSR_ROW}, ${DSR_ROW} > .col { height: auto !important; min-height: 43px; max-height: none; }
	${DSR_ROW} [data-fieldname="likely_reason"] .static-area { white-space: normal; }
`;

frappe.ui.form.on("Daily Stock Reconciliation", {
	setup(frm) {
		frappe.dom.set_style(DSR_STYLE, "daily-stock-reconciliation-style");
		frm.set_query("department", () => ({
			filters: { company: frm.doc.company, is_group: 0, disabled: 0 },
		}));
		// The counts are never cancelled with their check; the server only frees them.
		frm.ignore_doctypes_on_cancel_all = ["Physical Stock Reconciliation"];
		// An existing count is chosen here, never created: no "+" in Connections or in the field.
		frm.set_query("physical_stock_reconciliation", () => ({
			filters: {
				company: frm.doc.company,
				...(dsr_of_work_orders(frm)
					? { department: frm.doc.department }
					: { set_warehouse: frm.doc.warehouse }),
				posting_date: frm.doc.posting_date,
				docstatus: ["!=", 2],
				stock_reconcillation: ["is", "not set"],
				daily_stock_reconciliation: ["in", ["", frm.doc.name]],
			},
		}));
		const can_create = frm.can_create.bind(frm);
		frm.can_create = (doctype) => doctype !== "Physical Stock Reconciliation" && can_create(doctype);
		dsr_set_formatters();
		// Frappe hides a read-only table while it is empty. These always show: empty says "none".
		["item_group_summary", "purity_difference"].forEach((table) =>
			frm.set_df_property(table, "get_status", () => (dsr_of_work_orders(frm) ? "None" : "Read"))
		);
	},

	onload(frm) {
		dsr_set_department_from_employee(frm);
	},

	refresh(frm) {
		dsr_set_formatters();
		frm._dsr_department = frm.doc.department;
		frm._dsr_weighed = new Set();
		frm.set_df_property("physical_stock_reconciliation", "only_select", 1);
		const editable = dsr_editable(frm);
		frm.toggle_display("get_physical_recon", editable && !frm.is_new());
		[
			"company",
			"department",
			"employee_raw_material",
			"posting_date",
			"physical_stock_reconciliation",
			"explanation",
		].forEach((field) => frm.set_df_property(field, "read_only", editable ? 0 : 1));
		// Everybody but a System Manager checks the department of their own Employee record.
		if (!frappe.user.has_role("System Manager")) frm.set_df_property("department", "read_only", 1);
		dsr_set_tables(frm);
		dsr_set_fetch_buttons(frm);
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

	company(frm) {
		dsr_clear_warehouse(frm);
	},
	posting_date: dsr_clear_stock,
	employee_raw_material: dsr_set_fetch_buttons,
	physical_stock_reconciliation: dsr_set_tables,
	scan_work_order: dsr_scan_work_order,

	// Another department has other warehouses: ask before the fetched stock goes.
	department(frm) {
		if (frm.doc.department === frm._dsr_department) return;
		const change = () => {
			frm._dsr_department = frm.doc.department;
			dsr_clear_warehouse(frm);
			dsr_set_fetch_buttons(frm);
		};
		if (!dsr_has_stock(frm)) {
			change();
			return;
		}
		frappe.confirm(__("Change the department? What was fetched and counted is cleared."), change, () =>
			frm.set_value("department", frm._dsr_department)
		);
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

frappe.ui.form.on("Daily Stock Comparison", {
	// Clearing the quantity clears the count, so its weight goes too: left behind, it would keep
	// Counted ticked and make a zero. A weight entered just now stays: the quantity comes from it.
	async physical_qty(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (!flt(row.physical_qty) && flt(row.physical_weight) && !frm._dsr_weighed?.has(cdn)) {
			await frappe.model.set_value(cdt, cdn, "physical_weight", 0);
		}
		dsr_mark_counted(frm, cdt, cdn);
	},
	physical_weight(frm, cdt, cdn) {
		if (flt(locals[cdt][cdn].physical_weight)) frm._dsr_weighed?.add(cdn);
		else frm._dsr_weighed?.delete(cdn);
		dsr_mark_counted(frm, cdt, cdn);
	},
	counted(frm, cdt, cdn) {
		dsr_show_difference(frm, locals[cdt][cdn]);
	},
});

frappe.ui.form.on("Daily Stock Work Order", {
	physical_weight(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (flt(row.physical_weight) && !cint(row.counted)) {
			frappe.model.set_value(cdt, cdn, "counted", 1);
		}
		dsr_show_weight_difference(frm, row);
	},
	// Not found has no weight: left behind, the weight would tick it again.
	async counted(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (!cint(row.counted) && flt(row.physical_weight)) {
			await frappe.model.set_value(cdt, cdn, "physical_weight", 0);
		}
		dsr_show_weight_difference(frm, row);
	},
});

function dsr_show_weight_difference(frm, row) {
	row.difference_weight =
		cint(row.counted) && flt(row.physical_weight)
			? flt(flt(row.physical_weight) - flt(row.system_weight), 3)
			: 0;
	frm.fields_dict.work_orders.grid.grid_rows_by_docname[row.name]?.refresh_field("difference_weight");
}

// A scan ticks the work order. One that is not in the list is added: the save says where ERPNext has it.
async function dsr_scan_work_order(frm) {
	const name = (frm.doc.scan_work_order || "").trim();
	if (!name) return;
	frm.set_value("scan_work_order", "");
	let row = (frm.doc.work_orders || []).find((x) => x.manufacturing_work_order === name);
	if (row) {
		if (cint(row.counted)) {
			frappe.show_alert({ message: __("{0} was scanned already.", [name]), indicator: "blue" });
			return;
		}
		await frappe.model.set_value(row.doctype, row.name, "counted", 1);
		frappe.show_alert({
			message: __("{0} found. System gross weight {1} g.", [
				name,
				format_number(row.system_weight, null, 3),
			]),
			indicator: "green",
		});
		return;
	}
	if (!(await frappe.xcall(`${DSR_METHOD}.work_order_exists`, { name }))) {
		frappe.msgprint(__("No such Manufacturing Work Order: {0}", [frappe.utils.escape_html(name)]));
		return;
	}
	// Scanned twice while the first was being looked up: one row.
	if ((frm.doc.work_orders || []).some((x) => x.manufacturing_work_order === name)) return;
	row = frm.add_child("work_orders", {
		manufacturing_work_order: name,
		counted: 1,
		status: "Not in List",
	});
	frm.refresh_field("work_orders");
	frm.dirty();
	frappe.show_alert({ message: __("{0} is not in the list. It was added.", [name]), indicator: "orange" });
}

function dsr_of_work_orders(frm) {
	return Boolean(frm.doc.check_type) && frm.doc.check_type !== DSR_ITEMS;
}

function dsr_has_stock(frm) {
	return Boolean((frm.doc.items || []).length || (frm.doc.work_orders || []).length);
}

// "Counted" ticks itself with a quantity or weight and unticks itself when both are cleared; tick it
// by hand for a real zero (as in the Physical Stock Reconciliation).
function dsr_mark_counted(frm, cdt, cdn) {
	const row = locals[cdt][cdn];
	const counted = flt(row.physical_qty) || flt(row.physical_weight) ? 1 : 0;
	if (cint(row.counted) !== counted) {
		frappe.model.set_value(cdt, cdn, "counted", counted);
		if (!counted) {
			frappe.show_alert({
				message: __("Row {0} is not counted now. Tick Counted if it is really zero.", [row.idx]),
				indicator: "orange",
			});
		}
	}
	dsr_show_difference(frm, row);
}

// Only the difference, so it is seen while typing; the save works out the rest, also the quantity of
// a row that has only a weight.
function dsr_show_difference(frm, row) {
	const known = cint(row.counted) && (flt(row.physical_qty) || !flt(row.physical_weight));
	row.difference_qty = known ? flt(flt(row.physical_qty) - flt(row.system_qty), 3) : 0;
	frm.fields_dict.stock_comparison.grid.grid_rows_by_docname[row.name]?.refresh_field("difference_qty");
}

function dsr_editable(frm) {
	return frm.doc.docstatus === 0 && ["", "Draft"].includes(frm.doc.workflow_state || "");
}

// Items: rows may be removed, or a file uploaded, to say which items are checked. Stock Comparison:
// the count is entered here unless it comes from a Physical Stock Reconciliation. Every table can be
// downloaded; Frappe shows Upload only on one that can be edited.
function dsr_set_tables(frm) {
	const editable = dsr_editable(frm);
	const from_count = frm.doc.physical_stock_reconciliation || frm.doc.count_source === DSR_PHYSICAL;
	frm.set_df_property("items", "cannot_add_rows", 1);
	frm.set_df_property("items", "read_only", editable ? 0 : 1);
	["stock_comparison", "work_orders"].forEach((table) => {
		frm.set_df_property(table, "cannot_add_rows", 1);
		frm.set_df_property(table, "cannot_delete_rows", 1);
		frm.set_df_property(table, "read_only", editable && !from_count ? 0 : 1);
	});
	frm.toggle_display("scan_work_order", dsr_of_work_orders(frm) && editable && !from_count);
}

// The Department master says which buttons show, and which types each one offers.
async function dsr_set_fetch_buttons(frm) {
	const from_warehouse = __("Fetch Items from Warehouse");
	const from_employees = __("Fetch Items from Employee Warehouse");
	const work_orders = __("Get Work Orders");
	const department = frm.doc.department;
	const clear = () =>
		[from_warehouse, work_orders, from_employees].forEach((label) => frm.remove_custom_button(label));
	const editable = dsr_editable(frm);
	if (!editable || !department) {
		clear();
		return;
	}
	const allowed = await frappe.xcall(`${DSR_METHOD}.department_options`, { department });
	// The form moved on while the answer was on its way.
	if (frm.doc.department !== department || !dsr_editable(frm)) return;
	clear();
	frm._dsr_allowed = allowed;
	const { warehouse_types, work_order_types, employee_warehouses } = allowed;
	const nothing = !warehouse_types.length && !work_order_types.length && !employee_warehouses;
	frm.toggle_display(
		"employee_raw_material",
		!dsr_of_work_orders(frm) && Boolean(employee_warehouses || cint(frm.doc.employee_raw_material))
	);
	frm.set_intro("");
	if (nothing) {
		frm.set_intro(
			__(
				"Nothing is set for {0}. What it may fetch is ticked in the Department master, section Daily Stock Reconciliation.",
				[department.bold()]
			),
			"orange"
		);
		return;
	}
	if (warehouse_types.length) frm.add_custom_button(from_warehouse, () => dsr_fetch_dialog(frm));
	if (work_order_types.length) frm.add_custom_button(work_orders, () => dsr_work_order_dialog(frm));
	if (employee_warehouses && cint(frm.doc.employee_raw_material)) {
		frm.add_custom_button(from_employees, () => dsr_employee_dialog(frm));
	}
}

async function dsr_set_department_from_employee(frm) {
	if (!frm.is_new() || frm.doc.amended_from) return;
	const chooses = frappe.user.has_role("System Manager");
	if (chooses && frm.doc.department) return;
	const { department, company } = await frappe.xcall(`${DSR_METHOD}.my_department`);
	if (!department) {
		if (!chooses) {
			frappe.msgprint({
				title: __("Department Missing"),
				message: __(
					"Your user has no active Employee record with a department, so you can't make a daily check. Ask HR to set it."
				),
				indicator: "orange",
			});
		}
		return;
	}
	if (chooses && frm.doc.department) return;
	if (company && company !== frm.doc.company) await frm.set_value("company", company);
	frm._dsr_department = department;
	await frm.set_value("department", department);
	dsr_set_fetch_buttons(frm);
}

function dsr_work_order_dialog(frm) {
	if (!dsr_header_ready(frm)) return;
	const types = frm._dsr_allowed.work_order_types;
	const dialog = new frappe.ui.Dialog({
		title: __("Get Work Orders"),
		fields: [
			{
				label: __("Type"),
				fieldname: "check_type",
				fieldtype: "Select",
				options: types,
				default: types.includes(frm.doc.check_type) ? frm.doc.check_type : types[0],
				reqd: 1,
				description: __(
					"Department Work Order: waiting in the department (Not Started). Employee Work Order: being worked on (WIP)."
				),
			},
		],
		primary_action_label: __("Update"),
		primary_action({ check_type }) {
			const fetch = async () => {
				dialog.hide();
				await dsr_get_work_orders(frm, check_type);
			};
			dsr_confirm_other_type(frm, check_type, fetch);
		},
	});
	dialog.show();
}

// One check covers one type: ask before the other goes.
function dsr_confirm_other_type(frm, check_type, action) {
	const now = frm.doc.check_type || DSR_ITEMS;
	if (now === check_type || !dsr_has_stock(frm)) {
		action();
		return;
	}
	frappe.confirm(
		__("This check covers {0}. Change it to {1}? What was fetched and counted is cleared.", [
			__(now).bold(),
			__(check_type).bold(),
		]),
		action
	);
}

async function dsr_get_work_orders(frm, check_type) {
	const { message } = await frm.call({
		doc: frm.doc,
		method: "get_work_orders",
		args: { check_type },
		freeze: true,
	});
	frm.refresh();
	frm.dirty();
	if (message?.found) {
		frappe.show_alert({
			message: __("{0} work order(s). Save to keep them.", [message.found]),
			indicator: "green",
		});
	}
}

function dsr_header_ready(frm) {
	const missing = ["company", "department", "posting_date"].find((field) => !frm.doc[field]);
	if (missing) {
		frappe.msgprint(__("Select the {0} first.", [__(frappe.meta.get_label(frm.doctype, missing))]));
	}
	return !missing;
}

function dsr_fetch_dialog(frm) {
	if (!dsr_header_ready(frm)) return;
	dsr_items_dialog(
		frm,
		__("Get Items"),
		{
			label: __("Warehouse"),
			fieldtype: "Link",
			options: "Warehouse",
			// The department's master warehouses, as on the Stock Reconciliation.
			get_query: () => ({
				filters: {
					company: frm.doc.company,
					department: frm.doc.department,
					warehouse_type: ["in", frm._dsr_allowed.warehouse_types],
					is_group: 0,
					disabled: 0,
				},
			}),
		},
		(warehouse) => ({ warehouse })
	);
}

async function dsr_employee_dialog(frm) {
	if (!dsr_header_ready(frm)) return;
	const parents = await frappe.xcall(`${DSR_SR_METHODS}.get_employee_parent_warehouses`, {
		department: frm.doc.department,
		company: frm.doc.company,
	});
	if (!parents.length) {
		frappe.msgprint(__("{0} has no parent of employee warehouses.", [frm.doc.department.bold()]));
		return;
	}
	dsr_items_dialog(
		frm,
		__("Get Items from Employee Warehouses"),
		{
			label: __("Parent Warehouse"),
			fieldtype: "Select",
			options: parents.map((row) => row.value),
			default: parents.length === 1 ? parents[0].value : undefined,
			description: __("Items are fetched from every employee warehouse under it."),
		},
		(warehouse) => ({ parent_warehouses: [warehouse] })
	);
}

function dsr_items_dialog(frm, title, warehouse_field, items_of) {
	const dialog = new frappe.ui.Dialog({
		title,
		fields: [
			{
				...warehouse_field,
				fieldname: "warehouse",
				reqd: 1,
				onchange: () => dialog.set_value("item_codes", []),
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
					return frappe.xcall(`${DSR_SR_METHODS}.get_warehouse_items`, {
						...items_of(warehouse),
						txt,
					});
				},
			},
			{
				label: __("Ignore Empty Stock"),
				fieldname: "ignore_empty_stock",
				fieldtype: "Check",
				default: 1,
			},
		],
		primary_action_label: __("Update"),
		primary_action(values) {
			const item_codes = values.select_all ? [] : values.item_codes || [];
			if (!values.select_all && !item_codes.length) {
				frappe.msgprint(__("Select at least one item, or tick Select All Items."));
				return;
			}
			const fetch = async () => {
				dialog.hide();
				await dsr_fetch(frm, { ...values, item_codes });
			};
			if (dsr_of_work_orders(frm)) {
				dsr_confirm_other_type(frm, DSR_ITEMS, fetch);
			} else if ((frm.doc.items || []).length && frm.doc.warehouse !== values.warehouse) {
				frappe.confirm(
					__("Replace the items of {0} with those of {1}? What was counted is cleared.", [
						frm.doc.warehouse.bold(),
						values.warehouse.bold(),
					]),
					fetch
				);
			} else {
				fetch();
			}
		},
	});
	if (frm.doc.warehouse && warehouse_field.fieldtype === "Link" && (frm.doc.items || []).length) {
		dialog.set_value("warehouse", frm.doc.warehouse);
	}
	dialog.show();
}

async function dsr_fetch(frm, { warehouse, item_codes, select_all, ignore_empty_stock }) {
	if (frm.doc.warehouse !== warehouse) frm.doc.physical_stock_reconciliation = null;
	const { message } = await frm.call({
		doc: frm.doc,
		method: "get_warehouse_wise_stock",
		args: {
			warehouse,
			item_codes,
			select_all: select_all ? 1 : 0,
			ignore_empty_stock: ignore_empty_stock ? 1 : 0,
		},
		freeze: true,
	});
	frm.refresh();
	frm.dirty();
	if (!message) return;
	frappe.show_alert({
		message: __("{0} item(s) added, {1} already in the table. Save to keep them.", [
			message.added,
			message.already,
		]),
		indicator: message.added ? "green" : "orange",
	});
}

function dsr_clear_warehouse(frm) {
	dsr_clear_stock(frm);
	frm.doc.warehouse = null;
	frm.refresh_field("warehouse");
}

// A changed header makes the fetched stock another day's or another warehouse's.
function dsr_clear_stock(frm) {
	if (!dsr_has_stock(frm)) return;
	[
		"work_orders",
		"items",
		"item_group_summary",
		"stock_comparison",
		"purity_difference",
		"mismatch_trail",
	].forEach((table) => frm.clear_table(table));
	frm.doc.physical_stock_reconciliation = null;
	frm.doc.count_source = frm.doc.counted_by = frm.doc.counted_for = null;
	frm.doc.all_items = frm.doc.items_left_out = 0;
	frm.doc.stock_fetched_on = null;
	frm.doc.grand_total_gram = 0;
	frm.refresh_fields();
	dsr_set_tables(frm);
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
			? __("Some Were Not Counted")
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
	// Kept as text, not as links: a link here would stop the entry it names from being cancelled.
	const open_as = (doctype) => (value, df, options, doc) => {
		const target = typeof doctype === "function" ? doctype(doc) : doctype;
		return value && target
			? frappe.utils.get_form_link(target, value, true)
			: frappe.utils.escape_html(value || "");
	};
	["Daily Stock Comparison", "Daily Stock Work Order"].forEach((table) =>
		set(table, "status", (value) =>
			value
				? `<span class="indicator-pill no-indicator-dot ${DSR_STATUS_COLOURS[value] || "gray"}">${__(
						value
				  )}</span>`
				: ""
		)
	);
	set("Daily Stock Work Order", "difference_weight", dsr_signed);
	set("Daily Stock Work Order", "physical_weight", dsr_blank_until_counted);
	set("Daily Stock Work Order", "manufacturing_work_order", open_as("Manufacturing Work Order"));
	set("Daily Stock Work Order", "manufacturing_operation", open_as("Manufacturing Operation"));
	["difference_qty", "difference_weight"].forEach((field) =>
		set("Daily Stock Comparison", field, dsr_signed)
	);
	set(
		"Daily Stock Mismatch Trail",
		"voucher_no",
		open_as((doc) => doc?.voucher_type)
	);
	set("Daily Stock Mismatch Trail", "work_order", open_as("Manufacturing Work Order"));
	set("Daily Stock Mismatch Trail", "batch_no", open_as("Batch"));
	set("Daily Stock Comparison", "physical_qty", dsr_blank_until_counted);
}

// Not counted is not zero: leave the physical side blank.
function dsr_blank_until_counted(value, df, options, doc) {
	return doc && !cint(doc.counted) && !flt(value)
		? DSR_BLANK
		: frappe.form.formatters.Float(value, df, options, doc);
}

function dsr_signed(value, df, options, doc) {
	if (doc && !cint(doc.counted)) return DSR_BLANK;
	const text = frappe.form.formatters.Float(value, df, options, doc);
	if (!flt(value)) return text;
	return `<div class="${flt(value) > 0 ? "text-success" : "text-danger"}">${text}</div>`;
}
