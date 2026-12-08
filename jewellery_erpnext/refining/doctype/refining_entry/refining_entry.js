// Copyright (c) 2026, Nirali and contributors
// For license information, please see license.txt

frappe.ui.form.on("Refining Entry", {
	setup(frm) {
		// Filters
		frm.set_query("department", () => {
			// Global rule: the Source Department dropdown only offers the logged-in
			// user's own department (from their Employee record, stashed in onload).
			// Users without an Employee record (e.g. Administrator) see all departments.
			const filters = { company: frm.doc.company, is_group: 0 };
			if (frm.__employee_department) {
				filters.name = frm.__employee_department;
			}
			return { filters };
		});
		frm.set_query("refining_department", () => ({
			filters: { company: frm.doc.company, is_group: 0 },
		}));
		frm.set_query("loss_item", () => ({
			filters: { is_stock_item: 1 },
		}));
		frm.set_query("pricing_item", () => ({
			// The pricing categories from the price sheet live in these two groups
			// (seeded by seed_refining_masters).
			filters: { item_group: ["in", ["Refining Scrap", "Refining Chemical"]] },
		}));
		frm.set_query("warehouse", () => {
			// The Source Warehouse is fetched from the Source Department by refining type
			// (RefiningEntry.set_refining_defaults) and is read-only; this only scopes it.
			const filters = { company: frm.doc.company, is_group: 0 };
			if (frm.doc.department) filters.department = frm.doc.department;
			return { filters };
		});

		// Child table filters. Variants restricted for this refining type (Manufacturing
		// Setting -> Refining Variant Restrictions) are filtered out of the picker: `name`
		// catches the template itself and `variant_of` its variants. DatabaseQuery emits
		// `ifnull(variant_of,'') not in (...)` for "not in", so plain non-variant items are
		// NOT dropped. Fails open — an empty/unfetched list means no extra filter, and the
		// server-side check stays authoritative.
		frm.set_query("item_code", "material_items", () => {
			const blocked = frm.__blocked_variants || [];
			const filters = { is_stock_item: 1 };
			if (blocked.length) {
				filters.name = ["not in", blocked];
				filters.variant_of = ["not in", blocked];
			}
			return { filters };
		});
		frm.set_query("item_code", "refined_gold", () => ({
			filters: { variant_of: "M" },
		}));
		frm.set_query("item", "recovered_diamond", () => ({
			filters: { variant_of: "D" },
		}));
		frm.set_query("item", "recovered_gemstone", () => ({
			filters: { variant_of: "G" },
		}));
	},

	onload(frm) {
		// Fetch the logged-in user's Employee department once: it both defaults the
		// Source Department on new entries AND restricts the department dropdown to
		// only that department (see the set_query in setup) — the global rule that
		// refining is scoped to the user's own department.
		frappe.db.get_value("Employee", { user_id: frappe.session.user }, "department").then((r) => {
			if (r.message && r.message.department) {
				frm.__employee_department = r.message.department;
				if (frm.is_new() && !frm.doc.department) {
					frm.set_value("department", r.message.department);
				}
			}
			frm.trigger("set_field_visibility");
			// A saved draft only re-locks its fields on load; validate re-applies the values
			// on save, so opening it does not mark it dirty.
			frm.__defaults_lock_only = !frm.is_new();
			frm.trigger("apply_refining_defaults");
		});

		frm.trigger("load_variant_restrictions");
	},

	load_variant_restrictions(frm) {
		// Cached on the form so the item_code query above is synchronous. Restrictions are
		// scoped by refining type, so re-fetch whenever the type or company changes.
		// Fetched BY ARGUMENTS (the form's current, possibly unsaved values): frm.call() would
		// post the whole document to run_doc_method, whose check_if_latest() takes
		// SELECT ... FOR UPDATE on this entry and its child tables, so opening an entry while
		// its submission was running waited on that submission's row lock.
		frm.__blocked_variants = [];
		if (frm.doc.__islocal && !frm.doc.company) return;
		frappe
			.call({
				method: "jewellery_erpnext.refining.doctype.refining_entry.refining_entry.get_blocked_variants_for",
				args: {
					company: frm.doc.company,
					refining_type: frm.doc.refining_type,
					manufacturer: frm.doc.manufacturer,
				},
			})
			.then((r) => {
				frm.__blocked_variants = (r && r.message) || [];
			})
			.catch(() => {
				frm.__blocked_variants = [];
			});
	},

	refresh(frm) {
		frm.trigger("set_field_visibility");
		frm.trigger("add_action_buttons");
		frm.trigger("set_recovery_grid_editability");

		// Suppress Frappe Workflow's auto-generated action buttons on submitted docs,
		// AND on child duplicate entries (which rely entirely on custom processing buttons).
		// The Workflow transitions only change state but don't call the actual Python
		// methods (which create stock entries, batches, etc). Our custom "Refining Process"
		// group handles both state transitions AND business logic correctly.
		if (frm.doc.docstatus === 1 || frm.doc.parent_refining_entry) {
			setTimeout(() => {
				// Clear the standard Actions menu
				frm.page.clear_actions_menu();

				// Remove Frappe workflow action buttons from the page header
				frm.page.wrapper.find('.btn-primary-dark[data-action="action_btn"]').hide();
				frm.page.wrapper.find('.btn-primary-light[data-action="action_btn"]').hide();
				frm.page.wrapper.find(".actions-btn-group").hide();
			}, 50);

			// Delayed cleanup for async-rendered workflow buttons
			setTimeout(() => {
				frm.page.clear_actions_menu();
				frm.page.wrapper.find('.btn-primary-dark[data-action="action_btn"]').hide();
				frm.page.wrapper.find('.btn-primary-light[data-action="action_btn"]').hide();
				// Remove "like" workflow action entries from inner action bar
				frm.page.wrapper.find('.inner-group-button [data-action="action_btn"]').parent().hide();
			}, 500);
		}
	},

	refining_type(frm) {
		frm.trigger("set_field_visibility");
		frm.trigger("set_naming_series");
		frm.trigger("department");
		frm.trigger("load_variant_restrictions");
		// Re-derive the Pricing Category for the new type (only fills when blank).
		if (frm.doc.is_external) {
			frm.set_value("pricing_item", null);
			frm.trigger("set_default_pricing_item");
		}
	},

	company(frm) {
		frm.trigger("load_variant_restrictions");
		frm.trigger("apply_refining_defaults");
	},

	apply_refining_defaults(frm) {
		// External refining: Source Warehouse, Refinery Department and the External checkbox
		// follow the company, Source Department and refining type (resolve_refining_defaults,
		// which validate applies authoritatively). Internal refining keeps its own warehouse
		// rule (set_internal_warehouse). Only on draft original entries.
		if (frm.doc.docstatus !== 0 || frm.doc.parent_refining_entry) return;
		frappe
			.call({
				method: "jewellery_erpnext.refining.doctype.refining_entry.refining_entry.resolve_refining_defaults",
				args: {
					company: frm.doc.company,
					department: frm.doc.department,
					refining_type: frm.doc.refining_type,
				},
			})
			.then((r) => {
				const d = r.message || {};
				const lock_only = frm.__defaults_lock_only;
				frm.__defaults_lock_only = false;
				if (lock_only) {
					frm.__external_locked = !!d.is_external;
					frm.__refinery_dept_locked = !!(frm.doc.is_external && d.refining_department);
					frm.trigger("set_field_visibility");
					return;
				}
				// Ticked and locked for the external-only companies (KGGK); a tick this set is
				// taken back when the company changes to one that refines in-house too.
				const was_locked = frm.__external_locked;
				frm.__external_locked = !!d.is_external;
				if (d.is_external && !frm.doc.is_external) {
					frm.set_value("is_external", 1);
					frm.__external_auto = true;
				} else if (!d.is_external && (frm.__external_auto || was_locked) && frm.doc.is_external) {
					frm.set_value("is_external", 0);
					frm.__external_auto = false;
				}
				if (!(d.is_external || frm.doc.is_external)) {
					// Internal refining: nothing fetched or locked beyond what it always had.
					frm.__refinery_dept_locked = false;
					frm.trigger("set_internal_warehouse");
					frm.trigger("set_field_visibility");
					return;
				}
				frm.__refinery_dept_locked = !!d.refining_department;
				if (d.refining_department && frm.doc.refining_department !== d.refining_department) {
					frm.set_value("refining_department", d.refining_department);
				}
				if (cint(frm.doc.refinery_flow) !== cint(d.refinery_flow)) {
					frm.set_value("refinery_flow", cint(d.refinery_flow));
				}
				const multi_dept =
					frm.doc.refining_type === "Scrap Refining" &&
					frm.doc.multiple_department &&
					!d.refinery_flow;
				if (frm.doc.department && !multi_dept && frm.doc.warehouse !== d.warehouse) {
					frm.set_value("warehouse", d.warehouse || null);
					if (!d.warehouse && d.warehouse_type) {
						frappe.show_alert({
							message: __("Department {0} has no {1} warehouse.", [
								frm.doc.department,
								d.warehouse_type,
							]),
							indicator: "orange",
						});
					}
				}
				frm.trigger("set_field_visibility");
			});
	},

	refining_department(frm) {
		if (frm.doc.refining_department) {
			frappe.db
				.get_value(
					"Warehouse",
					{ department: frm.doc.refining_department, warehouse_type: "Raw Material" },
					"name"
				)
				.then((r) => {
					if (r.message && r.message.name) {
						frm.set_value("refining_warehouse", r.message.name);
					}
				});
		}
	},

	is_external(frm) {
		frm.trigger("apply_refining_defaults");
		frm.trigger("set_field_visibility");
		frm.trigger("add_action_buttons");
		if (!frm.doc.is_external) {
			frm.set_value("supplier", null);
			frm.set_value("supplier_warehouse", null);
			frm.set_value("pricing_item", null);
		} else {
			frm.trigger("set_default_pricing_item");
		}
	},

	set_default_pricing_item(frm) {
		// Pricing Category defaults from the Refining Type (per the price sheet):
		// Serial/MWO price as Finish & Semi Finish Scrap, Unused/Loose Material as Metal
		// Refining Scrap, Scrap as the Dust Item (the operator switches to Vacuum Bag /
		// Tools Dust / Ultra Liquid as applicable). Server-side defaulting in
		// before_submit_external stays authoritative.
		if (!frm.doc.is_external || frm.doc.pricing_item) return;
		const map = {
			"Serial Number Refining": "REF-FSJ-001",
			"Work Order Refining": "REF-FSJ-001",
			"Unused/Loose Material Refining": "REF-RMS-001",
			"Scrap Refining": "REF-MD-001",
		};
		const item = map[frm.doc.refining_type];
		if (!item) return;
		frappe.db.exists("Item", item).then((exists) => {
			if (exists) frm.set_value("pricing_item", item);
		});
	},

	supplier(frm) {
		// External refining: auto-fetch the supplier's linked warehouse
		// (Warehouse.subcontractor) as soon as the supplier is selected. Prefer a Raw
		// Material-type warehouse (mirrors the server-side _get_supplier_warehouse
		// resolution, which stays authoritative at submit).
		if (!frm.doc.is_external || !frm.doc.supplier) {
			frm.set_value("supplier_warehouse", null);
			return;
		}
		const base = {
			subcontractor: frm.doc.supplier,
			company: frm.doc.company,
			disabled: 0,
			is_group: 0,
		};
		frappe.db.get_value("Warehouse", { ...base, warehouse_type: "Raw Material" }, "name").then((r) => {
			if (r.message && r.message.name) {
				frm.set_value("supplier_warehouse", r.message.name);
				return;
			}
			frappe.db.get_value("Warehouse", base, "name").then((r2) => {
				frm.set_value("supplier_warehouse", r2.message && r2.message.name ? r2.message.name : null);
			});
		});
	},

	department(frm) {
		frm.trigger("apply_refining_defaults");
	},

	set_internal_warehouse(frm) {
		// Internal refining's Source Warehouse, by refining type, as it always was.
		if (frm.doc.is_external || !frm.doc.department) return;
		let wh_type = "Scrap";
		if (frm.doc.refining_type === "Unused/Loose Material Refining") {
			wh_type = "Raw Material";
		} else if (frm.doc.refining_type === "Work Order Refining") {
			wh_type = "Manufacturing";
		} else if (frm.doc.refining_type === "Serial Number Refining") {
			wh_type = ["in", ["Finished Goods", "Transit of Tagging", "Product Certification"]];
		}
		frappe.db
			.get_value("Warehouse", { department: frm.doc.department, warehouse_type: wh_type }, "name")
			.then((r) => {
				if (r.message && r.message.name) {
					frm.set_value("warehouse", r.message.name);
				}
			});
	},

	set_recovery_grid_editability(frm) {
		// Only the recovered_pcs / recovered_weight columns are operator-editable, and
		// only while recovery is being entered (on the child processing entry). The
		// present pcs/weight columns stay read-only (they are the seeded reference).
		const editable =
			!!frm.doc.parent_refining_entry &&
			["Refining In Progress", "Recovery Entered"].includes(frm.doc.status);
		["recovered_diamond", "recovered_gemstone"].forEach((table) => {
			const grid = frm.fields_dict[table] && frm.fields_dict[table].grid;
			if (!grid) return;
			grid.update_docfield_property("recovered_pcs", "read_only", editable ? 0 : 1);
			grid.update_docfield_property("recovered_weight", "read_only", editable ? 0 : 1);
			grid.refresh();
		});
	},

	// --- Barcode scan handlers ---

	scan_mwo(frm) {
		if (!frm.doc.scan_mwo) return;
		frappe.show_alert(__("Fetching MWO details..."));
		frm.call("scan_mwo_action", { barcode: frm.doc.scan_mwo }).then(() => {
			frm.refresh();
		});
	},

	scan_serial_no(frm) {
		if (!frm.doc.scan_serial_no) return;
		frappe.show_alert(__("Fetching Serial No details..."));
		frm.call("scan_serial_no_action", { barcode: frm.doc.scan_serial_no }).then(() => {
			frm.refresh();
		});
	},

	scan_scrap_qr(frm) {
		if (!frm.doc.scan_scrap_qr) return;
		frappe.show_alert(__("Fetching Unused/Loose Material details..."));
		frm.call("scan_scrap_qr_action", { barcode: frm.doc.scan_scrap_qr }).then(() => {
			frm.refresh();
		});
	},

	// --- Physical verification ---
	physical_quantity(frm) {
		if (frm.doc.refining_type !== "Scrap Refining") return;

		const recompute = () => {
			let diff = flt(frm.doc.physical_quantity) - flt(frm.doc.system_quantity);
			frm.set_value("difference_quantity", diff);
			frm.set_value("additional_dust_qty", diff > 0 ? diff : 0);
		};

		// Refinery Change Step 2: auto-fetch System Quantity from the Scrap warehouse
		// for comparison once a physical quantity is entered.
		if (frm.doc.warehouse || frm.doc.multiple_department) {
			frm.call("fetch_dust_balance")
				.then((r) => {
					if (r && r.message !== undefined && r.message !== null) {
						frm.set_value("system_quantity", r.message);
					}
				})
				.finally(recompute);
		} else {
			recompute();
		}
	},

	employee(frm) {
		// Employee scopes which batches the fetch pulls, so changing it makes
		// any already-fetched System Quantity / Material Items stale. Clear the
		// auto-fetched dust state (preserving manually added consumable rows) and prompt
		// a re-fetch. Scrap rows are hand-picked from a dialog, so only warn there rather
		// than destroying the operator's selection. Never auto-refetch: fetch is
		// side-effecting (fetch_dust_materials saves; the scrap path opens a modal).
		if (frm.is_new()) return;

		if (frm.doc.refining_type === "Scrap Refining") {
			const kept = (frm.doc.material_items || []).filter(
				(r) => r.is_consumable || r.source_type === "Consumable"
			);
			frm.clear_table("material_items");
			kept.forEach((r) => {
				const row = frm.add_child("material_items");
				Object.assign(row, r);
			});
			frm.refresh_field("material_items");
			frm.set_value("system_quantity", 0);
			frm.set_value("physical_quantity", 0);
			frm.set_value("difference_quantity", 0);
			frappe.show_alert({
				message: __("Employee changed — re-run Fetch Scrap Balance and Fetch Scrap Materials."),
				indicator: "orange",
			});
		} else if (frm.doc.refining_type === "Unused/Loose Material Refining") {
			frappe.show_alert({
				message: __("Employee changed — re-run Fetch Unused/Loose Material."),
				indicator: "orange",
			});
		}
	},

	multiple_operation(frm) {
		// A depends_on-hidden Link keeps its value; clear a stale employee so it can't
		// silently scope a multiple-operation dust run (employee-wise is single-op only).
		if (frm.doc.multiple_operation && frm.doc.employee) {
			frm.set_value("employee", null);
		}
	},

	multiple_department(frm) {
		if (frm.doc.multiple_department && frm.doc.employee) {
			frm.set_value("employee", null);
		}
	},

	// --- Custom triggers ---

	set_naming_series(frm) {
		// Must stay in step with RefiningEntry.set_naming_series, which is the one that
		// actually names the document (before_insert runs ahead of autoname).
		const series_map = {
			"Scrap Refining": "RFN-SCP-.YY.-.#####",
			"Work Order Refining": "RFN-MWO-.YY.-.#####",
			"Serial Number Refining": "RFN-SRN-.YY.-.#####",
			"Unused/Loose Material Refining": "RFN-ULM-.YY.-.#####",
		};
		if (series_map[frm.doc.refining_type]) {
			frm.set_value("naming_series", series_map[frm.doc.refining_type]);
		}
	},

	add_consumables_dialog(frm) {
		frappe
			.call(
				"jewellery_erpnext.refining.doctype.refining_entry.refining_entry.get_refining_consumable_items"
			)
			.then((r) => {
				const items = r.message || [];
				if (!items.length) {
					frappe.msgprint(__("No refining consumable items found."));
					return;
				}
				const d = new frappe.ui.Dialog({
					title: __("Add Consumables"),
					size: "large",
					fields: [
						{
							fieldname: "items",
							fieldtype: "Table",
							label: __("Consumables"),
							cannot_add_rows: true,
							in_place_edit: true,
							data: items.map((i) => ({
								item_code: i.item_code,
								item_name: i.item_name,
								uom: i.stock_uom,
								qty: 0,
							})),
							fields: [
								{
									fieldname: "item_code",
									fieldtype: "Link",
									options: "Item",
									label: __("Item"),
									in_list_view: 1,
									read_only: 1,
								},
								{
									fieldname: "item_name",
									fieldtype: "Data",
									label: __("Item Name"),
									in_list_view: 1,
									read_only: 1,
								},
								{
									fieldname: "qty",
									fieldtype: "Float",
									label: __("Qty"),
									in_list_view: 1,
								},
								{
									fieldname: "uom",
									fieldtype: "Link",
									options: "UOM",
									label: __("UOM"),
									in_list_view: 1,
									read_only: 1,
								},
							],
						},
					],
					primary_action_label: __("Add"),
					primary_action(values) {
						const picked = (values.items || []).filter((row) => flt(row.qty) > 0);
						if (!picked.length) {
							frappe.msgprint(__("Enter a quantity for at least one consumable."));
							return;
						}
						picked.forEach((row) => {
							const child = frm.add_child("material_items");
							child.item_code = row.item_code;
							child.item_name = row.item_name;
							child.qty = flt(row.qty);
							child.uom = row.uom;
							child.warehouse = frm.doc.warehouse;
							child.source_type = "Consumable";
							child.is_consumable = 1;
						});
						frm.refresh_field("material_items");
						frm.dirty();
						d.hide();
						frappe.show_alert({
							message: __("{0} consumable(s) added — save the entry.", [picked.length]),
							indicator: "green",
						});
					},
				});
				d.show();
			});
	},

	add_central_transfer_buttons(frm) {
		// Scrap / Unused/Loose Material hand the refined material back to Central as a draft
		// transfer into Central Transit, which Central submits.
		if (frm.doc.transfer_se) {
			frm.add_custom_button(
				__("View Central Transfer"),
				() => frappe.set_route("Form", "Stock Entry", frm.doc.transfer_se),
				__("Refining Process")
			);
			return;
		}
		const hand_back = ["Scrap Refining", "Unused/Loose Material Refining"].includes(
			frm.doc.refining_type
		);
		if (!hand_back || frm.doc.status !== "Completed") return;
		const btn = frm.add_custom_button(
			__("Create Central Transfer"),
			() => {
				btn.prop("disabled", true);
				frm.call("create_central_transfer")
					.then(() => frm.reload_doc())
					.finally(() => btn.prop("disabled", false));
			},
			__("Refining Process")
		);
		btn.addClass("btn-primary");
	},

	set_field_visibility(frm) {
		const type = frm.doc.refining_type;
		// Scrap-specific sections. Physical verification applies to external scrap
		// refining too — the counted physical quantity is what actually goes to the
		// supplier, and the excess over system stock is receipted and sent along.
		const is_dust = type === "Scrap Refining";
		frm.toggle_display("section_break_dust", is_dust);
		frm.toggle_display(
			"section_break_verification",
			is_dust || type === "Unused/Loose Material Refining"
		);

		// MWO-specific
		frm.toggle_display("scan_mwo", type === "Work Order Refining");
		frm.toggle_display("mwo_details", type === "Work Order Refining");

		// SN-specific
		frm.toggle_display("scan_serial_no", type === "Serial Number Refining");
		frm.toggle_display("serial_no_details", type === "Serial Number Refining");

		// Unused/Loose Material
		frm.toggle_display("scan_scrap_qr", type === "Unused/Loose Material Refining");

		// The Source Warehouse is never picked by hand (external: by refining type; internal:
		// its own rule). For external refining the Source Department is the user's own and the
		// Refinery Department is the company's, both locked; the External checkbox is locked
		// for the external-only companies (see apply_refining_defaults).
		frm.set_df_property("warehouse", "read_only", 1);
		frm.set_df_property(
			"department",
			"read_only",
			frm.doc.is_external && frm.__employee_department ? 1 : 0
		);
		frm.set_df_property("refining_department", "read_only", frm.__refinery_dept_locked ? 1 : 0);
		frm.set_df_property("is_external", "read_only", frm.__external_locked ? 1 : 0);

		// Refinery Flow departments send ALL their scrap, so the narrowing filters are off.
		// Un-hiding leaves the fields to their own depends_on.
		const all_scrap = is_dust && !!frm.doc.is_external && !!frm.doc.refinery_flow;
		[
			"employee",
			"operation",
			"multiple_operation",
			"multiple_department",
			"date_from",
			"date_to",
		].forEach((f) => frm.toggle_display(f, !all_scrap));
	},

	kggk_po_dialog(frm) {
		frappe.call({
			method: "jewellery_erpnext.refining.doctype.refining_entry.refining_entry.list_kggk_refining_pos",
			args: { company: frm.doc.company },
			freeze: true,
			freeze_message: __("Fetching Purchase Orders from KGGK..."),
		}).then((r) => {
			const pos = r.message || [];
			if (!pos.length) {
				frappe.msgprint(__("KGGK has no open refining Purchase Order for this company."));
				return;
			}
			const rows = pos
				.map(
					(po) => `<tr>
						<td>${frappe.utils.escape_html(po.name)}</td>
						<td>${frappe.datetime.str_to_user(po.transaction_date) || ""}</td>
						<td>${frappe.utils.escape_html(po.refining_entry || "")}</td>
						<td class="text-right">${format_number(po.total_qty || 0, null, 3)}</td>
						<td class="text-right">${format_currency(po.grand_total || 0)}</td>
					</tr>`
				)
				.join("");
			const d = new frappe.ui.Dialog({
				title: __("Get Items from KGGK Purchase Order"),
				fields: [
					{
						fieldname: "purchase_order",
						fieldtype: "Select",
						label: __("KGGK Purchase Order"),
						options: pos.map((po) => po.name),
						default: frm.doc.source_purchase_order || pos[0].name,
						reqd: 1,
					},
					{
						fieldname: "po_list",
						fieldtype: "HTML",
						options: `<table class="table table-bordered table-sm" style="margin-top:8px">
							<thead><tr>
								<th>${__("Purchase Order")}</th><th>${__("Date")}</th>
								<th>${__("KGGK Refining Entry")}</th>
								<th class="text-right">${__("Qty")}</th>
								<th class="text-right">${__("Amount")}</th>
							</tr></thead><tbody>${rows}</tbody></table>`,
					},
				],
				primary_action_label: __("Get Items"),
				primary_action(values) {
					d.get_primary_btn().prop("disabled", true);
					frm.call({
						doc: frm.doc,
						method: "set_from_kggk_purchase_order",
						args: { purchase_order: values.purchase_order },
						freeze: true,
						freeze_message: __("Fetching the Purchase Order from KGGK..."),
					})
						.then((res) => {
							d.hide();
							frm.refresh_fields();
							frm.dirty();
							const info = res.message || {};
							if (!info.customer) {
								frappe.msgprint(
									__("Select the Customer KGGK is on this site, then save.")
								);
								return;
							}
							frm.save();
						})
						.finally(() => d.get_primary_btn().prop("disabled", false));
				},
			});
			d.show();
		});
	},

	add_action_buttons(frm) {
		const status = frm.doc.status;

		// Scrap-specific: fetch balance, only before processing has started
		// An entry filled from a KGGK Purchase Order gets its material from that PO, not
		// from this site's warehouses, so the fetch buttons stay hidden on it.
		const show_dust_btn =
			frm.doc.refining_type === "Scrap Refining" &&
			!frm.doc.source_purchase_order &&
			frm.doc.docstatus === 0 &&
			(!status || status === "Draft" || status === "Received");

		if (show_dust_btn) {
			frm.add_custom_button(__("Fetch Scrap Balance"), () => {
				if (!frm.doc.warehouse && !frm.doc.multiple_department) {
					frappe.msgprint(__("Please select a Source Warehouse first."));
					return;
				}
				frm.call("fetch_dust_balance").then((r) => {
					if (r && r.message !== undefined && r.message !== null) {
						frm.set_value("system_quantity", r.message);
						frappe.show_alert({
							message: __("System Qty updated to: {0}", [r.message]),
							indicator: "green",
						});
					}
				});
			});

			// Refinery Change Step 3: populate the Material Items table with all
			// available scrap materials (grouped by item group) from the Scrap warehouse.
			frm.add_custom_button(__("Fetch Scrap Materials"), () => {
				if (frm.is_new()) {
					frappe.msgprint(__("Please save the entry first."));
					return;
				}
				frappe.show_alert(__("Fetching scrap materials..."));
				frm.call("fetch_dust_materials").then((r) => {
					// With an employee selected, an empty result is a legitimate state
					// (that employee has no scrap/dust batches) — flag it so it is not
					// mistaken for a misconfiguration.
					if (frm.doc.employee && (!r || !r.message)) {
						frappe.msgprint(__("No scrap batches found for the selected Employee."));
					}
					frm.reload_doc();
				});
			});
		}

		// Refining consumables (REF-* items) travel to the refinery on the same Scrap entry.
		// A Refinery Flow department sends its whole scrap first, so the button waits for
		// the scrap rows there; validate_refinery_flow enforces it at submit.
		if (show_dust_btn && frm.doc.is_external && !frm.doc.parent_refining_entry) {
			frm.add_custom_button(__("Add Consumables"), () => {
				const has_scrap = (frm.doc.material_items || []).some(
					(r) => r.source_type === "Scrap" && !r.is_consumable
				);
				if (frm.doc.refinery_flow && !has_scrap) {
					frappe.msgprint(
						__("Refinery Flow is enabled for {0}: fetch all the scrap materials first.", [
							frm.doc.department,
						])
					);
					return;
				}
				frm.trigger("add_consumables_dialog");
			});
		}

		// Unused/Loose Material: fetch across all departments
		const show_scrap_btn =
			frm.doc.refining_type === "Unused/Loose Material Refining" &&
			!frm.doc.source_purchase_order &&
			frm.doc.docstatus === 0 &&
			(!status || status === "Draft");

		if (show_scrap_btn) {
			frm.add_custom_button(__("Fetch Unused/Loose Material"), () => {
				frm.call("get_scrap_items_balance").then((r) => {
					if (r.message && r.message.length > 0) {
						let d = new frappe.ui.Dialog({
							title: __("Select Unused/Loose Material"),
							size: "extra-large",
							fields: [
								{
									fieldtype: "HTML",
									fieldname: "instruction",
									options:
										'<div class="text-muted mb-2">Tick the rows you want to refine. Physical Qty is pre-filled with the full available balance — adjust it to refine less.</div>',
								},
								{
									fieldname: "scrap_items",
									fieldtype: "Table",
									cannot_add_rows: true,
									cannot_delete_rows: true,
									in_place_edit: true,
									data: r.message,
									get_data: () => {
										return r.message;
									},
									fields: [
										{
											fieldtype: "Data",
											fieldname: "item_code",
											label: "Item Code",
											in_list_view: 1,
											read_only: 1,
											columns: 2,
										},
										{
											fieldtype: "Data",
											fieldname: "item_group",
											label: "Item Group",
											in_list_view: 1,
											read_only: 1,
											columns: 1,
										},
										{
											fieldtype: "Data",
											fieldname: "warehouse",
											label: "Warehouse",
											in_list_view: 1,
											read_only: 1,
											columns: 2,
										},
										{
											fieldtype: "Data",
											fieldname: "batch_no",
											label: "Batch",
											in_list_view: 1,
											read_only: 1,
											columns: 2,
										},
										{
											fieldtype: "Float",
											fieldname: "actual_qty",
											label: "Available Qty",
											in_list_view: 1,
											read_only: 1,
											columns: 1,
										},
										{
											fieldtype: "Float",
											fieldname: "qty",
											label: "Physical Qty",
											in_list_view: 1,
											reqd: 1,
											columns: 2,
										},
									],
								},
							],
							primary_action_label: "Add to Table",
							primary_action: function (values) {
								// Only add the rows the operator actually TICKED. Physical Qty is
								// pre-filled on every row, so filtering by qty>0 alone (the old
								// behaviour) added every fetched row regardless of the checkboxes.
								let checked = d.fields_dict.scrap_items.grid.get_selected_children();
								if (!checked.length) {
									frappe.msgprint(__("Please tick the rows you want to add."));
									return;
								}
								let selected = checked.filter((row) => row.qty > 0);
								if (selected.length === 0) {
									frappe.msgprint(
										__("Set a Physical Qty greater than 0 on the ticked rows.")
									);
									return;
								}
								if (selected.length > 0) {
									selected.forEach((row) => {
										let existing = (frm.doc.material_items || []).find(
											(m) =>
												m.item_code === row.item_code && m.batch_no === row.batch_no
										);
										if (existing) {
											frappe.model.set_value(
												existing.doctype,
												existing.name,
												"qty",
												row.qty
											);
										} else {
											let child = frm.add_child("material_items");
											child.item_code = row.item_code;
											child.item_group = row.item_group;
											child.warehouse = row.warehouse;
											child.batch_no = row.batch_no;
											child.qty = row.qty;
											child.uom = row.uom;
											child.purity = row.purity;
											child.source_type = "Unused/Loose Material";
										}
									});
									frm.refresh_field("material_items");
									frm.save();
								}
								d.hide();
							},
						});
						d.show();
					} else {
						frappe.msgprint(__("No available unused/loose material found."));
					}
				});
			});
		}

		// Refiner side of external refining: receive KGGK's refining Purchase Order.
		if (
			frm.doc.docstatus === 0 &&
			!frm.doc.is_external &&
			!frm.doc.parent_refining_entry &&
			(!status || status === "Draft")
		) {
			frm.add_custom_button(__("Get Items from KGGK Purchase Order"), () =>
				frm.trigger("kggk_po_dialog")
			);
		}

		if (frm.is_new()) return;

		// External refining has its own submit-only lifecycle (no classify/repack/
		// verify/complete/transfer) — the internal "Refining Process" buttons below don't
		// apply. Everything happens on this one document: submit auto-creates an
		// optional service Purchase Order, and "Receive Material from Supplier"
		// records the physical receipt directly here (no second Refining Entry).
		if (frm.doc.is_external) {
			if (frm.doc.refining_entry_po) {
				frm.add_custom_button(
					__("View Purchase Order"),
					() => frappe.set_route("Form", "Purchase Order", frm.doc.refining_entry_po),
					__("Refining Process")
				);
			}

			if (frm.doc.docstatus === 1 && !frm.doc.repack_se) {
				let btn = frm.add_custom_button(
					__("Receive Material from Supplier"),
					() => {
						frappe.prompt(
							[
								{
									fieldname: "recovery_weight",
									fieldtype: "Float",
									label: __("Recovery Weight"),
									reqd: 1,
									default: frm.doc.qty_to_refine || 0,
								},
							],
							(values) => {
								// Disable the trigger button for the duration of the call —
								// the dialog itself closes immediately on submit, so without
								// this a user can re-open it and fire a second request before
								// the first one's reload_doc() lands.
								btn.prop("disabled", true);
								frappe.show_alert(__("Receiving Material..."));
								frm.call("receive_from_supplier", {
									recovery_weight: values.recovery_weight,
								})
									.then(() => frm.reload_doc())
									.finally(() => btn.prop("disabled", false));
							},
							__("Receive Material from Supplier"),
							__("Receive")
						);
					},
					__("Refining Process")
				);
				btn.addClass("btn-primary");
			}
			if (frm.doc.docstatus === 1) {
				frm.trigger("add_central_transfer_buttons");
			}
			return;
		}

		// Parent only buttons
		if (!frm.doc.parent_refining_entry) {
			if (status === "Submitted") {
				let btn = frm.add_custom_button(
					__("Receive Materials"),
					() => {
						btn.prop("disabled", true);
						frappe.show_alert(__("Receiving Materials..."));
						frm.call("receive_materials")
							.then((r) => {
								if (r.message) {
									frappe.set_route("Form", "Refining Entry", r.message);
								} else {
									frm.reload_doc();
								}
							})
							.finally(() => btn.prop("disabled", false));
					},
					__("Refining Process")
				);
				btn.addClass("btn-primary");
			} else if (status === "Received" || status === "Transferred" || status === "Completed") {
				frm.add_custom_button(
					__("View Duplicate Processing Entry"),
					() => {
						frappe.db
							.get_value("Refining Entry", { parent_refining_entry: frm.doc.name }, "name")
							.then((r) => {
								if (r.message && r.message.name) {
									frappe.set_route("Form", "Refining Entry", r.message.name);
								} else {
									frappe.msgprint(__("Duplicate processing entry not found."));
								}
							});
					},
					__("Refining Process")
				);
			}
		}

		// Child (Processing Duplicate) only buttons
		if (frm.doc.parent_refining_entry) {
			if (status === "Received" || status === "Draft") {
				let btn = frm.add_custom_button(
					__("Classify & Generate Recovery"),
					() => {
						btn.prop("disabled", true);
						frappe.show_alert(__("Classifying Materials..."));
						frm.call("generate_recovery_table")
							.then(() => frm.reload_doc())
							.finally(() => btn.prop("disabled", false));
					},
					__("Refining Process")
				);
				btn.addClass("btn-primary");
			}

			if (status === "Classified") {
				let btn = frm.add_custom_button(
					__("Start Refining"),
					() => {
						btn.prop("disabled", true);
						frappe.show_alert(__("Starting Refining..."));
						frm.call("start_refining")
							.then(() => frm.reload_doc())
							.finally(() => btn.prop("disabled", false));
					},
					__("Refining Process")
				);
				btn.addClass("btn-primary");
			}

			if (status === "Refining In Progress") {
				frm.add_custom_button(
					__("Enter Recovered Gold"),
					() => {
						frappe.prompt(
							[
								{
									fieldname: "total_recovered_weight",
									fieldtype: "Float",
									label: __("Total Recovered Gold Weight"),
									reqd: 1,
									default: frm.doc.actual_recovery || 0,
								},
							],
							(values) => {
								frappe.show_alert(__("Distributing Recovered Gold..."));
								frm.call("distribute_recovered_gold", {
									total_recovered_weight: values.total_recovered_weight,
								}).then(() => frm.reload_doc());
							},
							__("Recovered Gold"),
							__("Distribute")
						);
					},
					__("Refining Process")
				);
			}

			if (status === "Recovery Entered") {
				let btn = frm.add_custom_button(
					__("Verify Recovery"),
					() => {
						btn.prop("disabled", true);
						frappe.show_alert(__("Verifying Recovery..."));
						frm.call("verify_recovery")
							.then(() => frm.reload_doc())
							.finally(() => btn.prop("disabled", false));
					},
					__("Refining Process")
				);
				btn.addClass("btn-primary");
			}

			if (status === "Recovery Verified") {
				let btn = frm.add_custom_button(
					__("Complete Refining"),
					() => {
						btn.prop("disabled", true);
						frappe.show_alert(__("Completing Refining..."));
						frm.call("complete_refining")
							.then(() => frm.reload_doc())
							.finally(() => btn.prop("disabled", false));
					},
					__("Refining Process")
				);
				btn.addClass("btn-primary");
			}

			if (status === "Completed") {
				let btn = frm.add_custom_button(
					__("Transfer to Department"),
					() => {
						btn.prop("disabled", true);
						frappe.show_alert(__("Transferring Materials..."));
						frm.call("transfer_recovered_materials")
							.then(() => frm.reload_doc())
							.finally(() => btn.prop("disabled", false));
					},
					__("Refining Process")
				);
				btn.addClass("btn-primary");
			}
		}
	},
});

// --- Child Table Event Handlers ---

frappe.ui.form.on("Refined Gold", {
	refining_gold_weight(frm, cdt, cdn) {
		calculate_pure_weight(frm, cdt, cdn);
	},
	metal_purity(frm, cdt, cdn) {
		calculate_pure_weight(frm, cdt, cdn);
	},
});

frappe.ui.form.on("Refining Material Line", {
	item_code(frm, cdt, cdn) {
		let d = locals[cdt][cdn];
		if (d.item_code) {
			frappe.db
				.get_list("Item Variant Attribute", {
					filters: { parent: d.item_code, attribute: ["in", ["Metal Purity", "Purity"]] },
					fields: ["attribute_value"],
					limit: 1,
				})
				.then((r) => {
					if (r && r.length > 0 && r[0].attribute_value) {
						frappe.model.set_value(cdt, cdn, "purity", r[0].attribute_value);
					} else {
						// Fallback: parse from item code
						let parts = d.item_code.split("-");
						if (parts.length >= 2) {
							let val = parts[parts.length - 2];
							frappe.db.exists("Attribute Value", val).then((exists) => {
								if (exists) {
									frappe.model.set_value(cdt, cdn, "purity", val);
								} else if (parts.length >= 3) {
									let val2 = parts[parts.length - 3];
									frappe.db.exists("Attribute Value", val2).then((exists2) => {
										if (exists2) {
											frappe.model.set_value(cdt, cdn, "purity", val2);
										}
									});
								}
							});
						}
					}
				});
		}
	},
});

function calculate_pure_weight(frm, cdt, cdn) {
	let d = locals[cdt][cdn];
	if (d.refining_gold_weight && d.metal_purity) {
		// Attribute Value stores the purity as `purity_percentage` (e.g. 91.9), NOT
		// `custom_purity_percentage` (which does not exist on the doctype) — reading the
		// wrong field left pure_weight silently un-recomputed on manual grid edits.
		frappe.db.get_value("Attribute Value", d.metal_purity, "purity_percentage").then((r) => {
			if (r.message && r.message.purity_percentage) {
				let pct = flt(r.message.purity_percentage);
				frappe.model.set_value(cdt, cdn, "pure_weight", flt(d.refining_gold_weight) * (pct / 100));
				frm.refresh_field("refined_gold");
			}
		});
	}
}
