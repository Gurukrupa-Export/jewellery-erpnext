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
	Positive: "green",
	Negative: "red",
	"Not Weighed": "orange",
	"Not in List": "red",
};
const DSR_CERTAINTY_COLOURS = {
	Likely: "green",
	Possible: "blue",
	"Partly Explained": "orange",
	"Not Explained": "red",
};

// "Why the Stock Does Not Match" (dsr_show_reasons).
const DSR_STYLE = `
	.dsr-why { color: var(--text-color); font-size: var(--text-base); }
	.dsr-why .dsr-tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(110px, 1fr)); gap: 8px; }
	.dsr-why .dsr-tile, .dsr-why .dsr-card { border: 1px solid var(--border-color); border-radius: var(--border-radius-md); }
	.dsr-why .dsr-tile { padding: 8px 12px; }
	.dsr-why .dsr-number { font-size: var(--text-xl); font-weight: 600; }
	.dsr-why .dsr-small { color: var(--text-muted); font-size: var(--text-sm); }
	.dsr-why .dsr-card { margin-top: 12px; }
	.dsr-why .dsr-pager { display: flex; justify-content: center; align-items: center; gap: 8px; }
	.dsr-why summary { cursor: pointer; }
	.dsr-why .dsr-card > summary { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 10px; padding: 10px 14px; background: var(--subtle-fg); border-radius: inherit; }
	.dsr-why .dsr-difference { margin-left: auto; font-weight: 600; white-space: nowrap; }
	.dsr-why .dsr-body { padding: 4px 14px 12px; }
	.dsr-why .dsr-part { display: grid; grid-template-columns: 120px minmax(0, 1fr); gap: 12px; padding: 8px 0; }
	.dsr-why .dsr-part + .dsr-part { border-top: 1px solid var(--border-color); }
	.dsr-why .dsr-part > :last-child { overflow-wrap: anywhere; }
	.dsr-why .dsr-evidence { border-left: 3px solid var(--border-color); padding: 2px 0 2px 10px; margin-bottom: 10px; }
	.dsr-why .dsr-evidence.dsr-fits { border-left-color: var(--green-500); }
	.dsr-why .dsr-fact { display: inline-block; margin-right: 12px; }
	.dsr-why a { text-decoration: underline; }
	.dsr-why .text-success, .dsr-why .text-danger { font-weight: 600; }
	@media (max-width: 767px) { .dsr-why .dsr-part { grid-template-columns: 1fr; gap: 2px; } }
`;
// Items per page.
const DSR_CARDS = 10;

frappe.ui.form.on("Daily Stock Reconciliation", {
	setup(frm) {
		frappe.dom.set_style(DSR_STYLE, "daily-stock-reconciliation-style");
		frm.set_query("department", () => ({
			filters: { company: frm.doc.company, is_group: 0, disabled: 0 },
		}));
		// The server cancels the counts with their check.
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
		// A reload, a save or reopening from the list replaces the docfields: draw the colours again.
		if (dsr_set_formatters()) {
			frm.refresh_fields(["stock_comparison", "work_orders"]);
		}
		dsr_show_reasons(frm);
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
		dsr_say_result(result);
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
	// Work order names are in upper case; the server compares them letter by letter.
	const name = (frm.doc.scan_work_order || "").trim().toUpperCase();
	if (!name) return;
	frm.set_value("scan_work_order", "");
	let row = (frm.doc.work_orders || []).find((x) => x.manufacturing_work_order === name);
	if (row) {
		if (cint(row.counted)) {
			frappe.show_alert({ message: __("{0} was scanned already.", [name]), indicator: "blue" });
			return;
		}
		await frappe.model.set_value(row.doctype, row.name, "counted", 1);
		dsr_go_to_row(frm, row);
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
	dsr_go_to_row(frm, row);
	frm.dirty();
	frappe.show_alert({ message: __("{0} is not in the list. It was added.", [name]), indicator: "orange" });
}

// Show the page of the table the work order is on, ready for its weight.
function dsr_go_to_row(frm, row) {
	const pages = frm.fields_dict.work_orders.grid.grid_pagination;
	const page = Math.ceil(row.idx / pages.page_length);
	if (page !== cint(pages.page_index)) pages.go_to_page(page);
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
	row.pure_weight = null; // of the difference before: blank until the save works it out
	const grid_row = frm.fields_dict.stock_comparison.grid.grid_rows_by_docname[row.name];
	["difference_qty", "pure_weight"].forEach((field) => grid_row?.refresh_field(field));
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
				"Nothing is set for {0}. What it may fetch is ticked in the Department master, section Stock Reconciliation.",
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

function dsr_say_result({ counts, counted }) {
	frappe.show_alert({
		message: counted
			? __("Counts fetched from {0}.", [counts.join(", ")])
			: __("Nothing is counted yet in {0}.", [counts.join(", ")]),
		indicator: counted ? "green" : "orange",
	});
}

// Returns whether anything was (re)attached.
function dsr_set_formatters() {
	let attached = false;
	const set = (doctype, fieldname, formatter) => {
		const df = frappe.meta.docfield_map?.[doctype]?.[fieldname];
		if (!df || df.dsr_formatter) return;
		df.formatter = formatter;
		df.dsr_formatter = 1;
		attached = true;
	};
	// Kept as text, not as links: a link here would stop the entry it names from being cancelled.
	const open_as = (doctype) => (value, df, options, doc) => {
		const target = typeof doctype === "function" ? doctype(doc) : doctype;
		return value && target
			? frappe.utils.get_form_link(target, value, true)
			: frappe.utils.escape_html(value || "");
	};
	["Daily Stock Comparison", "Daily Stock Work Order"].forEach((table) =>
		set(table, "status", dsr_pill(DSR_STATUS_COLOURS))
	);
	set("Daily Stock Work Order", "difference_weight", dsr_signed);
	set("Daily Stock Work Order", "physical_weight", dsr_blank_until_counted);
	set("Daily Stock Work Order", "manufacturing_work_order", open_as("Manufacturing Work Order"));
	set("Daily Stock Work Order", "manufacturing_operation", open_as("Manufacturing Operation"));
	["difference_qty", "difference_weight", "pure_weight"].forEach((field) =>
		set("Daily Stock Comparison", field, dsr_signed)
	);
	set("Daily Stock Comparison", "physical_qty", dsr_blank_until_counted);
	return attached;
}

// Not counted is not zero: leave the physical side blank.
function dsr_blank_until_counted(value, df, options, doc) {
	return doc && !cint(doc.counted) && !flt(value)
		? DSR_BLANK
		: frappe.form.formatters.Float(value, df, options, doc);
}

function dsr_pill(colours) {
	return (value) =>
		value
			? `<span class="indicator-pill no-indicator-dot ${colours[value] || "gray"}">${__(value)}</span>`
			: "";
}

function dsr_signed(value, df, options, doc) {
	if (doc && "counted" in doc && !cint(doc.counted)) return DSR_BLANK;
	const text = frappe.form.formatters.Float(value, df, options, doc);
	if (!flt(value)) return text;
	return `<div class="${flt(value) > 0 ? "text-success" : "text-danger"}">${text}</div>`;
}

// "Why the Stock Does Not Match": the totals, then one card per item or work order with its reason, what
// happened, what to do and the records behind it. Drawn from the hidden tables mismatch_summary and
// mismatch_trail, which the server sends only to those who may read them.
function dsr_show_reasons(frm) {
	const field = frm.fields_dict.mismatch_view;
	if (!field) return;
	const answers = frm.doc.mismatch_summary || [];
	const by_work_order = dsr_of_work_orders(frm);
	const rows = (by_work_order ? frm.doc.work_orders : frm.doc.stock_comparison) || [];
	const key = by_work_order ? "manufacturing_work_order" : "item_code";
	const row_of = Object.fromEntries(rows.map((row) => [row[key], row]));
	const evidence = {};
	(frm.doc.mismatch_trail || []).forEach((line) => {
		const name = by_work_order ? line.work_order : line.item_code;
		(evidence[name] = evidence[name] || []).push(line);
	});
	const cards = answers.map((answer) =>
		dsr_reason_card(answer, row_of[answer.subject], evidence[answer.subject] || [], by_work_order)
	);
	const nothing = `<div class="dsr-small mt-3">${__("Everything counted matches.")}</div>`;
	const download = `<div class="text-right mt-3"><button type="button" class="btn btn-default btn-xs dsr-download">${__(
		"Download"
	)}</button></div>`;
	field.$wrapper.html(
		`<div class="dsr-why">${dsr_reason_totals(frm, rows, answers)}${
			cards.length ? `<div class="dsr-cards"></div>${download}` : nothing
		}</div>`
	);
	field.$wrapper.find(".dsr-download").on("click", () => dsr_download_reasons(frm, answers, evidence));
	if (cards.length) dsr_show_cards(field.$wrapper, cards, 1);
}

function dsr_show_cards($wrapper, cards, page) {
	const pages = Math.ceil(cards.length / DSR_CARDS);
	const button = (to, icon, label, off) =>
		`<button type="button" class="btn btn-default btn-xs" data-page="${to}" title="${label}" ${
			off ? "disabled" : ""
		}>${icon}</button>`;
	const pager =
		pages > 1
			? `<div class="dsr-pager mt-3">
				${button(1, __("First"), __("First"), page === 1)}
				${button(page - 1, "&lsaquo;", __("Previous page"), page === 1)}
				<span>${__("{0} of {1}", [page, pages])}</span>
				${button(page + 1, "&rsaquo;", __("Next page"), page === pages)}
				${button(pages, __("Last"), __("Last"), page === pages)}
			</div>`
			: "";
	const start = (page - 1) * DSR_CARDS;
	$wrapper.find(".dsr-cards").html(cards.slice(start, start + DSR_CARDS).join("") + pager);
	$wrapper.find(".dsr-pager button").on("click", (e) => {
		dsr_show_cards($wrapper, cards, cint(e.currentTarget.dataset.page));
		$wrapper.find(".dsr-cards")[0].scrollIntoView({ block: "center" });
	});
}

function dsr_text(value) {
	return frappe.utils.escape_html(cstr(value)).replace(/\n/g, "<br>");
}

function dsr_number(value) {
	return format_number(flt(value), null, 3);
}

function dsr_reason_totals(frm, rows, answers) {
	const count = (test) => rows.filter(test).length;
	const tile = (label, number, note = "") =>
		`<div class="dsr-tile"><div class="dsr-small">${label}</div><div class="dsr-number">${number}</div><div class="dsr-small">${
			note || "&nbsp;"
		}</div></div>`;
	const grams = (value) => `${dsr_number(value)} ${__("Gram")}`;
	const side = (row) => flt(row.difference_qty) || flt(row.difference_weight);
	const sure = Object.keys(DSR_CERTAINTY_COLOURS)
		.map((label) => [label, answers.filter((answer) => answer.certainty === label).length])
		.filter(([, number]) => number)
		.map(
			([label, number]) =>
				`<span class="indicator-pill no-indicator-dot ${DSR_CERTAINTY_COLOURS[label]}">${number} ${__(
					label
				)}</span>`
		);
	return `<div class="dsr-tiles">
		${tile(
			__("Checked"),
			count((row) => cint(row.counted)),
			__("of {0}", [rows.length])
		)}
		${tile(
			__("Matched"),
			count((row) => row.status === "Matched")
		)}
		${tile(
			__("Negative"),
			count((row) => cint(row.counted) && side(row) < 0),
			grams(frm.doc.shortage_weight)
		)}
		${tile(
			__("Positive"),
			count((row) => cint(row.counted) && side(row) > 0),
			grams(frm.doc.excess_weight)
		)}
		${tile(
			__("Not Counted"),
			count((row) => !cint(row.counted))
		)}
	</div>${sure.length ? `<div class="mt-3">${__("Reasons")}: ${sure.join(" ")}</div>` : ""}`;
}

function dsr_reason_card(answer, row, lines, by_work_order) {
	const uom = dsr_text(__(answer.stock_uom || ""));
	const difference = flt(answer.difference);
	const link = frappe.utils.get_form_link(
		by_work_order ? "Manufacturing Work Order" : "Item",
		answer.subject,
		true
	);
	const system = by_work_order ? row?.system_weight : row?.system_qty;
	const physical = by_work_order ? row?.physical_weight : row?.physical_qty;
	const part = (label, html) =>
		html ? `<div class="dsr-part"><div class="dsr-small">${label}</div><div>${html}</div></div>` : "";
	const fits = lines.filter((line) => line.match !== "Related");
	const others = lines.filter((line) => line.match === "Related");
	const other_records = others.length
		? `<details><summary class="dsr-small">${__("Other records to look at ({0})", [
				others.length,
		  ])}</summary><div class="mt-2">${others.map(dsr_evidence).join("")}</div></details>`
		: "";
	const amounts = [
		`${__("System")} <b>${dsr_number(system)}</b> ${uom}`,
		cint(row?.counted) ? `${__("Physical")} <b>${dsr_number(physical)}</b> ${uom}` : __("Not Counted"),
	].join(" &nbsp;·&nbsp; ");
	return `<details class="dsr-card" open>
		<summary>
			<span>${link}</span>
			${dsr_pill(DSR_STATUS_COLOURS)(answer.status)}
			<span class="dsr-difference ${difference > 0 ? "text-success" : difference < 0 ? "text-danger" : ""}">${
		difference > 0 ? "+" : ""
	}${dsr_number(difference)} ${uom}</span>
		</summary>
		<div class="dsr-body">
			${part(__("Quantity"), row ? amounts : "")}
			${part(
				__("Reason"),
				answer.reason
					? `<b>${dsr_text(answer.reason)}</b> ${dsr_pill(DSR_CERTAINTY_COLOURS)(answer.certainty)}`
					: ""
			)}
			${part(__("What happened"), dsr_text(answer.explanation))}
			${part(__("What to do"), dsr_text(answer.what_to_do))}
			${part(__("Evidence"), fits.map(dsr_evidence).join("") + other_records)}
		</div>
	</details>`;
}

// One ERPNext record: what it is, how well it fits, its document, and where, when and by whom.
function dsr_evidence(line) {
	const fits = {
		"Same Quantity": __("Same quantity as the difference"),
		Part: __("Explains a part"),
	}[line.match];
	const open = (doctype, name) => (doctype && name ? frappe.utils.get_form_link(doctype, name, true) : "");
	const fact = (label, html) =>
		html ? `<span class="dsr-fact"><span class="dsr-small">${label}:</span> ${html}</span>` : "";
	const facts = [
		fact(__(line.voucher_type || "Document"), open(line.voucher_type, line.voucher_no)),
		fact(__("Work Order"), open("Manufacturing Work Order", line.work_order)),
		fact(__("Batch"), open("Batch", line.batch_no)),
		fact(__("From"), dsr_text(line.from_warehouse)),
		fact(__("To"), dsr_text(line.to_warehouse)),
		fact(__("With"), dsr_text(line.with_whom)),
		fact(__("Entered by"), dsr_text(line.done_by && frappe.user.full_name(line.done_by))),
		fact(__("On"), line.happened_on && frappe.datetime.str_to_user(line.happened_on)),
	].filter(Boolean);
	return `<div class="dsr-evidence ${fits ? "dsr-fits" : ""}">
		<div><b>${dsr_text(__(line.source || ""))}</b> · ${dsr_number(line.qty)} ${dsr_text(
		__(line.stock_uom || "")
	)}${fits ? ` · <span class="text-success">${fits}</span>` : ""}</div>
		<div>${facts.join(" ")}</div>
	</div>`;
}

function dsr_download_reasons(frm, answers, evidence) {
	const columns = [
		["source", __("Evidence")],
		["match", __("Match")],
		["qty", __("Quantity")],
		["voucher_type", __("Document Type")],
		["voucher_no", __("Document")],
		["work_order", __("Work Order")],
		["batch_no", __("Batch")],
		["from_warehouse", __("From")],
		["to_warehouse", __("To")],
		["with_whom", __("With")],
		["done_by", __("Entered by")],
		["happened_on", __("On")],
	];
	const fields = [
		"subject",
		"difference",
		"stock_uom",
		"status",
		"certainty",
		"reason",
		"explanation",
		"what_to_do",
	];
	const heads = [
		"Item / Work Order",
		"Difference",
		"UOM",
		"Status",
		"How Sure",
		"Reason",
		"What Happened",
		"What to Do",
	];
	const data = [[...heads.map((label) => __(label)), ...columns.map(([, label]) => label)]];
	answers.forEach((answer) => {
		const lines = evidence[answer.subject]?.length ? evidence[answer.subject] : [{}];
		lines.forEach((line) =>
			data.push([...fields.map((f) => answer[f] ?? ""), ...columns.map(([f]) => line[f] ?? "")])
		);
	});
	frappe.tools.downloadify(data, null, `${frm.doc.name} ${__("Why the Stock Does Not Match")}`);
}
