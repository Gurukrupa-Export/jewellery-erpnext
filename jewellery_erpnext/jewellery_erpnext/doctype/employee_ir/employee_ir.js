// Copyright (c) 2023, Nirali and contributors
// For license information, please see license.txt

frappe.ui.form.on("Employee IR", {
	refresh(frm) {
		set_child_table_batch_filter(frm);
		set_child_table_item_filter(frm);
		set_html(frm);
		if (frm.doc.docstatus == 0 && !frm.doc.__islocal && frm.doc.type == "Receive" && frm.doc.is_qc_reqd) {
			frm.add_custom_button(__("Generate QC"), function () {
				frm.dirty();
				frm.save();
			});
		}
		add_load_full_casting_tree_button(frm);
		toggle_finding_repack_columns(frm);
		set_finding_repack_item_filters(frm);
		toggle_tree_number_column(frm);
		// Auto-load subcategory-driven FG BOM fields for a Receive (only if empty,
		// so user-entered values are never wiped on a refresh).
		if (frm.doc.docstatus == 0 && frm.doc.type == "Receive") {
			load_fg_bom_fields(frm, false);
		}
		load_repeat_flag(frm);
		toggle_process_field(frm);
	},
	refresh_fg_bom_fields(frm) {
		load_fg_bom_fields(frm, true);
	},
	onload(frm) {
		load_process_control(frm);
		frm.fields_dict["employee_ir_operations"].grid.add_new_row = false;
		$(frm.fields_dict["employee_ir_operations"].grid.wrapper).find(".grid-add-row").hide();
		if (frm.is_new()) fill_eir_default_manufacturer(frm);
	},
	manufacturer(frm) {
		// Site Client Scripts set it from the user's Employee record on Company change, which
		// blanks it when that Employee has none.
		fill_eir_default_manufacturer(frm);
	},
	async validate(frm) {
		// Before the form's mandatory check, which would otherwise stop a blank Manufacturer.
		await fill_eir_default_manufacturer(frm);
		await validate_employee_ir_wo_limit(frm);
	},
	setup(frm) {
		frm.ignore_doctypes_on_cancel_all = ["Stock Entry", "Serial and Batch Bundle"];
		frm.set_query("operation", function () {
			const filters = [
				["Department Operation", "department", "=", frm.doc.department],
				["Department Operation", "is_subcontracted", "=", frm.doc.subcontracting == "Yes"],
			];
			// Process control: offer only operations of processes this user may work in. The
			// server checks it again (process_enforcement.check_employee_ir); this is a convenience.
			const pc = frm.__process_control;
			if (pc && pc.controlled) {
				filters.push(["Department Operation", "department_process", "in", pc.allowed]);
			}
			// ...and once a Process is chosen, only that process's operations.
			if (frm.doc.department_process) {
				filters.push(["Department Operation", "department_process", "=", frm.doc.department_process]);
			}
			return { filters: filters };
		});
		// Process picker: this department's enabled processes, and in a controlled department only
		// the ones this user may work in.
		frm.set_query("department_process", function () {
			const pc = frm.__process_control;
			const filters = [
				["Department Process", "department", "=", frm.doc.department],
				["Department Process", "disabled", "=", 0],
			];
			if (pc && pc.controlled) {
				filters.push(["Department Process", "name", "in", pc.allowed]);
			}
			return { filters: filters };
		});
		frm.set_query("department", function () {
			return {
				filters: [["Department", "company", "=", frm.doc.company]],
			};
		});
		if (frm.doc.subcontracting == "No") {
			frm.set_query("main_slip", function (doc) {
				return {
					filters: {
						docstatus: 0,
						employee: frm.doc.employee,
						for_subcontracting: 0,
						workflow_state: "In Use",
					},
				};
			});
		} else {
			frm.set_query("main_slip", function (doc) {
				return {
					filters: {
						docstatus: 0,
						subcontractor: frm.doc.subcontractor,
						for_subcontracting: 1,
						operation: frm.doc.operation,
						workflow_state: "In Use",
					},
				};
			});
		}
		frm.set_query("employee", function (doc) {
			return {
				filters: {
					department: frm.doc.department,
					custom_operation: frm.doc.operation,
				},
			};
		});
		frm.set_query("manufacturing_operation", "employee_ir_operations", function (doc, cdt, cdn) {
			var filters = {
				department: frm.doc.department,
				operation: ["is", "not set"],
			};
			if (doc.subcontracting == "Yes") {
				filters["employee"] = ["is", "not set"];
			} else {
				filters["subcontractor"] = ["is", "not set"];
			}
			add_process_filter(frm, filters);

			return {
				filters: filters,
			};
		});
		frm.set_query("subcontractor", function () {
			return {
				filters: [["Operation MultiSelect", "operation", "=", frm.doc.operation]],
			};
		});
		var parent_fields = [["transfer_type", "Employee IR Reason"]];
		set_filters_on_parent_table_fields(frm, parent_fields);
	},

	type(frm) {
		clear_operations_table(frm);
		load_repeat_flag(frm);
	},
	department(frm) {
		clear_operations_table(frm);
		// A process belongs to one department. When an operation set the department, its process
		// came with it and stays; while a process switch restores the department, so does the process.
		if (!frm.__applying_process && !frm.doc.operation && frm.doc.department_process) {
			frm.set_value("department_process", null);
		}
		load_process_control(frm);
	},
	department_process(frm) {
		apply_process_to_operation(frm);
	},
	operation(frm) {
		// Operation chosen first: show its process (the server stores it on save).
		sync_process_from_operation(frm);
		// Repeat-ness is per (work order, operation), so re-pointing the operation
		// can flip the answer even with the same rows loaded.
		clear_operations_table(frm);
		load_repeat_flag(frm);
		// ...and so does whether it repacks tree metal into findings.
		toggle_finding_repack_columns(frm);
		// Whether this is a casting (tree) operation changes with it.
		toggle_tree_number_column(frm);
	},
	async scan_mwo(frm) {
		if (frm.doc.scan_mwo) {
			let scanned = frm.doc.scan_mwo;
			// Clear the field BEFORE any throw. frappe.throw aborts the handler, so the clear at
			// the end of the success path never runs on a rejected scan -- the field keeps the
			// rejected code, scanning it again fires no change event, and the scanner looks dead.
			frm.set_value("scan_mwo", "");
			let already = (frm.doc.employee_ir_operations || []).some(
				(item) => item.manufacturing_work_order == scanned
			);
			if (already) {
				frappe.throw({
					title: __("Work Order Already Scanned"),
					message: __("Manufacturing Work Order {0} is already scanned on this Employee IR.", [
						scanned,
					]),
				});
			}
			// The check above sees only rows already in the grid, but the row is added only after
			// the four server round trips below. A second scan of the same code inside that window
			// -- a scanner that sends the code twice, or an operator re-scanning because nothing
			// has appeared yet -- passed the check and added the row twice
			// (MWO-KGJPL-MU02335-003-2-91.75-Y-01 on kggk-prod, 16 Dec 2026). Hold the code while
			// its lookup runs and drop the repeat. The save-time guards still reject any duplicate.
			frm._mwo_scans_in_flight = frm._mwo_scans_in_flight || new Set();
			if (frm._mwo_scans_in_flight.has(scanned)) {
				frappe.show_alert({
					message: __("Manufacturing Work Order {0} is still loading.", [scanned]),
					indicator: "orange",
				});
				return;
			}
			frm._mwo_scans_in_flight.add(scanned);
			try {
				let wo_limit = await get_employee_ir_wo_limit(frm);
				let tree_number = await scanned_tree_number(frm, scanned);
				if (wo_limit > 0 && frm.doc.employee_ir_operations.length >= wo_limit) {
					frappe.throw(
						__("Only {0} work order(s) allowed per Employee IR for department {1}.", [
							wo_limit,
							frm.doc.department,
						])
					);
				}
				// One Employee IR = one casting tree. The server twin is
				// tree_casting.validate_single_casting_tree, reached from EmployeeIR.validate on every
				// save; this is the fail-fast copy so the scanner refuses the code at the desk instead
				// of the operator finding out at save -- the same division of labour the
				// duplicate-work-order check above has with validate_duplication_and_gr_wt.
				//
				// Self-scoping: scanned_tree_number already answers null off a Receive and off a
				// non-casting operation, so this is inert on an Issue and on a finding repack. A work
				// order on NO tree abstains exactly as the server does -- its casting Issue may have
				// been cancelled underneath the operator, which is a different problem.
				//
				// Best-effort by nature: rows added through Get Operations carry no tree_number until
				// the next save, so a scan onto such a form cannot see the conflict. The server guard
				// is the enforcement point.
				if (tree_number) {
					let other = (frm.doc.employee_ir_operations || []).find(
						(item) => item.tree_number && item.tree_number !== tree_number
					);
					if (other) {
						frappe.throw({
							title: __("Different Casting Tree"),
							message: __(
								"Manufacturing Work Order {0} is on casting tree {1}, but this Employee IR is already receiving tree {2}. One Employee IR can receive only ONE casting tree — finish this one and start a new Employee IR for {1}.",
								[scanned, tree_number, other.tree_number]
							),
						});
					}
				}
				frm.doc.employee_ir_operations.forEach(function (item) {
					if (item.manufacturing_work_order == frm.doc.scan_mwo)
						frappe.throw(__("{0} Manufacturing Work Order already exists", [frm.doc.scan_mwo]));
				});
				// if (frm.doc.employee_ir_operations.length > 30) {
				// 	frappe.throw(__("Only 30 MOP allowed in one document"));
				// }
				var query_filters = {
					department: frm.doc.department,
					manufacturing_work_order: scanned,
				};
				if (frm.doc.type == "Issue") {
					query_filters["department_ir_status"] = ["not in", ["In-Transit", "Revert"]];
					query_filters["status"] = ["in", ["Not Started"]];
					if (
						!["Computer Aided Designing - GEPL", "Computer Aided Manufacturing - GEPL"].includes(
							frm.doc.department
						)
					)
						query_filters["operation"] = ["is", "not set"];
					// if (
					// 	["Computer Aided Designing - GEPL", "Computer Aided Manufacturing - GEPL"].includes(
					// 		frm.doc.department
					// 	)
					// )
					// 	query_filters["department_ir_status"] = ["=", "Received"];

					if (frm.doc.subcontracting == "Yes") {
						query_filters["employee"] = ["is", "not set"];
					} else {
						query_filters["subcontractor"] = ["is", "not set"];
					}
					add_process_filter(frm, query_filters);
				} else {
					// if (frm.doc.operation != "CAD Updation")
					query_filters["status"] = ["in", ["On Hold", "WIP", "QC Completed"]];
					query_filters["operation"] = frm.doc.operation;
					if (frm.doc.employee && frm.doc.operation != "CAD Updation")
						query_filters["employee"] = frm.doc.employee;
					if (frm.doc.subcontractor && frm.doc.subcontracting == "Yes")
						query_filters["subcontractor"] = frm.doc.subcontractor;
				}

				// Awaited, not chained, so the code stays held (see above) until its row is on the grid.
				let values =
					(
						await frappe.db.get_value("Manufacturing Operation", query_filters, [
							"name",
							"manufacturing_work_order",
							"status",
							"gross_wt",
							"diamond_wt",
							"diamond_pcs",
							"gemstone_wt",
							"gemstone_pcs",
						])
					).message || {};

				if (!values.manufacturing_work_order) {
					frappe.throw({
						title: __("Message"),
						message: __("No Manufacturing Operation found for {0} in {1}", [
							frappe.utils.escape_html(scanned),
							frm.doc.department,
						]),
					});
				}
				let a =
					(
						await frappe.db.get_value(
							"QC",
							{
								manufacturing_work_order: values.manufacturing_work_order,
								manufacturing_operation: values.name,
								status: ["!=", "Rejected"],
								docstatus: 1,
							},
							["name", "received_gross_wt"]
						)
					).message || {};

				// Last look before adding: the grid may have changed while the lookups ran (Get
				// Operations, Load Full Casting Tree, or the same operation reached by another code).
				let on_form = (frm.doc.employee_ir_operations || []).some(
					(item) =>
						item.manufacturing_work_order == values.manufacturing_work_order ||
						item.manufacturing_operation == values.name
				);
				if (!on_form) {
					let row = frm.add_child("employee_ir_operations", {
						manufacturing_work_order: values.manufacturing_work_order,
						manufacturing_operation: values.name,
						qc: a.name,
						received_gross_wt: a.received_gross_wt,
						gross_wt: values.gross_wt,
						diamond_wt: values.diamond_wt,
						diamond_pcs: values.diamond_pcs,
						gemstone_wt: values.gemstone_wt,
						gemstone_pcs: values.gemstone_pcs,
						tree_number: tree_number,
					});
					frm.refresh_field("employee_ir_operations");
					fill_estimated_rpt_wt(frm, row);
					apply_tree_header(frm);
					load_repeat_flag(frm);
					scroll_grid_to_last_row(frm, "employee_ir_operations");
				}
				frm.set_value("scan_mwo", "");
			} finally {
				frm._mwo_scans_in_flight.delete(scanned);
			}
		}
	},
	get_operations(frm) {
		var query_filters = {
			department: frm.doc.department,
		};
		if (frm.doc.main_slip == null) {
			if (frm.doc.type == "Issue") {
				query_filters["department_ir_status"] = ["not in", ["In-Transit", "Revert"]];
				query_filters["status"] = ["in", ["Not Started"]];
				query_filters["operation"] = ["is", "not set"];

				if (frm.doc.subcontracting == "Yes") {
					query_filters["employee"] = ["is", "not set"];
				} else {
					query_filters["subcontractor"] = ["is", "not set"];
				}
				add_process_filter(frm, query_filters);
			} else {
				query_filters["status"] = ["in", ["On Hold", "WIP", "QC Completed"]];
				query_filters["operation"] = frm.doc.operation;

				if (frm.doc.employee) query_filters["employee"] = frm.doc.employee;
				if (frm.doc.subcontractor && frm.doc.subcontracting == "Yes")
					query_filters["subcontractor"] = frm.doc.subcontractor;
			}

			erpnext.utils.map_current_doc({
				method: "jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.employee_ir.get_manufacturing_operations",
				source_doctype: "Manufacturing Operation",
				slip: frm.doc.main_slip,
				target: frm,
				setters: {
					manufacturing_work_order: undefined,
					company: frm.doc.company || undefined,
					department: frm.doc.department,
					manufacturer: frm.doc.manufacturer || undefined,
				},
				get_query_filters: query_filters,
				size: "extra-large",
			});
		} else {
			frappe.db
				.get_value("Main Slip", frm.doc.main_slip, ["metal_colour", "metal_purity"])
				.then((r) => {
					var metal_colour = r.message.metal_colour;
					var metal_purity = r.message.metal_purity;

					if (frm.doc.type == "Issue") {
						query_filters["status"] = ["in", ["Not Started"]];
						query_filters["operation"] = ["is", "not set"];

						if (frm.doc.subcontracting == "Yes") {
							query_filters["employee"] = ["is", "not set"];
						} else {
							query_filters["subcontractor"] = ["is", "not set"];
						}
						add_process_filter(frm, query_filters);
					} else {
						query_filters["status"] = ["in", ["On Hold", "WIP", "QC Completed"]];
						query_filters["operation"] = frm.doc.operation;

						if (frm.doc.employee) query_filters["employee"] = frm.doc.employee;
						if (frm.doc.subcontractor && frm.doc.subcontracting == "Yes")
							query_filters["subcontractor"] = frm.doc.subcontractor;
					}

					erpnext.utils.map_current_doc({
						method: "jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.employee_ir.get_manufacturing_operations",
						source_doctype: "Manufacturing Operation",
						slip: frm.doc.main_slip,
						target: frm,
						setters: {
							manufacturing_work_order: undefined,
							company: frm.doc.company || undefined,
							department: frm.doc.department,
							manufacturer: frm.doc.manufacturer || undefined,
							metal_purity: metal_purity || undefined,
							metal_colour: metal_colour || undefined,
						},
						get_query_filters: query_filters,
						size: "extra-large",
					});
				});
		}
	},
	no_of_moulds(frm) {
		frm.doc.mould_reference = [];
		if (frm.doc.no_of_moulds > 0) {
			for (let i = 0; i < frm.doc.no_of_moulds; i++) {
				frm.add_child("mould_reference", {});
			}
			frm.refresh_field("mould_reference");
		}
	},
	employee(frm) {
		frm.set_query("main_slip", function (doc) {
			return {
				filters: {
					docstatus: 0,
					employee: frm.doc.employee,
					for_subcontracting: 0,
					workflow_state: "In Use",
				},
			};
		});
		clear_operations_table(frm);
	},
	subcontractor(frm) {
		frm.set_query("main_slip", function (doc) {
			return {
				filters: {
					docstatus: 0,
					subcontractor: frm.doc.subcontractor,
					for_subcontracting: 1,
					operation: frm.doc.operation,
					workflow_state: "In Use",
				},
			};
		});
		clear_operations_table(frm);
	},
	subcontracting(frm) {
		if (frm.doc.subcontracting == "Yes") {
			frm.set_value("employee", "");
			frm.set_query("main_slip", function (doc) {
				return {
					filters: {
						docstatus: 0,
						subcontractor: frm.doc.subcontractor,
						for_subcontracting: 1,
						operation: frm.doc.operation,
						workflow_state: "In Use",
					},
				};
			});
		} else {
			frm.set_value("subcontractor", "");
			frm.set_query("main_slip", function (doc) {
				return {
					filters: {
						docstatus: 0,
						employee: frm.doc.employee,
						for_subcontracting: 0,
						workflow_state: "In Use",
					},
				};
			});
		}
		clear_operations_table(frm);
	},
});
// The query-context fields (department, type, operation, employee, subcontracting,
// subcontractor) narrow which Manufacturing Operations are eligible for the table, so
// rows scanned under the old context are invalid once one of them changes and must be
// cleared. FG BOM fields are derived from the loaded operations, so they go too --
// leaving them behind would make validate_fg_bom_fields throw a cryptic mandatory error
// for the new context's fields.
function clear_operations_table(frm) {
	frm.clear_table("employee_ir_operations");
	frm.refresh_field("employee_ir_operations");
	frm.clear_table("custom_fg_bom_fields");
	frm.refresh_field("custom_fg_bom_fields");
}

function set_filters_on_parent_table_fields(frm, fields) {
	fields.map(function (field) {
		frm.set_query(field[0], function (doc) {
			return {
				query: "jewellery_erpnext.query.item_attribute_query",
				filters: { item_attribute: field[1] },
			};
		});
	});
}
// Live preview of Receive Gross Wt + Finding; validate (doc_events/precision.py) sets the saved value.
function set_received_gross_wt_with_finding(cdt, cdn) {
	const row = locals[cdt][cdn];
	const total = flt(
		flt(row.received_gross_wt, 3) + flt(row.finding_wt1, 3) + flt(row.finding_wt2, 3),
		3
	);
	if (flt(row.received_gross_wt_with_finding, 3) !== total) {
		frappe.model.set_value(cdt, cdn, "received_gross_wt_with_finding", total);
	}
}

frappe.ui.form.on("Employee IR Operation", {
	finding_wt1: function (frm, cdt, cdn) {
		set_received_gross_wt_with_finding(cdt, cdn);
	},
	finding_wt2: function (frm, cdt, cdn) {
		set_received_gross_wt_with_finding(cdt, cdn);
	},
	received_gross_wt: function (frm, cdt, cdn) {
		var child = locals[cdt][cdn];
		// console.log(child.manufacturing_operation);
		if (frm.doc.type == "Issue") {
			frappe.throw(__("Transaction type must be a <b>Receive</b>"));
		}
		set_received_gross_wt_with_finding(cdt, cdn);
		if (child.received_gross_wt && frm.doc.type == "Receive") {
			var mwo = child.manufacturing_work_order;
			var gwt = child.gross_wt || 0;
			var opt = child.manufacturing_operation;
			var r_gwt = child.received_gross_wt;
			// frappe.db.get_value("Manufacturing Work Order", mwo, ['multicolour','allowed_colours'])
			// 	.then(r => {
			// 		console.log(r.message);
			// 		if (r.message.multicolour == 1){
			// 			book_loss_details(frm,mwo,opt,gwt,r_gwt);
			// 		}
			// 	})
		}
	},
});

frappe.ui.form.on("Manually Book Loss Details", {
	item_code(frm, cdt, cdn) {
		let d = locals[cdt][cdn];
		if (d.item_code[0] === "D" || d.item_code[0] === "G") {
			frm.set_df_property("pcs", "reqd", 1);
			frm.set_df_property("sub_setting_type", "reqd", 1);
		}
		frappe.db.get_value("Item", d.item_code, "item_group", function (r) {
			if (r.item_group == "Metal - V") {
				d.pcs = 1;
			}
		});
	},
});

// function book_loss_details(frm, mwo, opt, gwt, r_gwt) {
// 	if (gwt == r_gwt) {
// 		frm.clear_table("employee_loss_details");
// 		frm.refresh_field("employee_loss_details");
// 		frm.save();
// 	}
// 	frappe.call({
// 		method: "jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.employee_ir.book_metal_loss",
// 		freeze: true,
// 		args: {
// 			doc: frm.doc,
// 			mwo: mwo,
// 			opt: opt,
// 			gwt: gwt,
// 			r_gwt: r_gwt,
// 		},
// 		callback: function (r) {
// 			if (r.message) {
// 				console.log(r.message);
// 				frm.clear_table("employee_loss_details");
// 				var r_data = r.message[0];
// 				for (var i = 0; i < r_data.length; i++) {
// 					if (r_data[i].proportionally_loss > 0) {
// 						var child = frm.add_child("employee_loss_details");
// 						child.item_code = r_data[i].item_code;
// 						child.net_weight = r_data[i].qty;
// 						child.stock_uom = r_data[i].stock_uom;
// 						child.batch_no = r_data[i].batch_no;
// 						child.manufacturing_work_order = r_data[i].manufacturing_work_order;
// 						child.manufacturing_operation = r_data[i].manufacturing_operation;
// 						child.proportionally_loss = r_data[i].proportionally_loss;
// 						child.received_gross_weight = r_data[i].received_gross_weight;
// 						child.main_slip_consumption = r_data[i].main_slip_consumption;
// 						child.inventory_type = r_data[i].inventory_type;
// 					}
// 				}

// 				frm.set_value("mop_loss_details_total", r.message[1]);
// 				frm.refresh_field("employee_loss_details");
// 				frm.refresh_field("mop_loss_details_total");
// 			}
// 		},
// 	});
// }

function add_subcon_button(frm) {
	if (frm.doc.subcontracting == "Yes") {
		frm.add_custom_button(__("Send To Subcontracting"), () => {
			if (frm.doc.employee_ir_operations.length > 0) {
				frm.doc.employee_ir_operations.forEach((row) => {
					frappe.route_options = {
						department: frm.doc.department,
						manufacturer: frm.doc.manufacturer,
						work_order: row.manufacturing_work_order,
						operation: row.manufacturing_operation,
						supplier: frm.doc.subcontractor,
						employee_ir: frm.doc.name,
						employee_ir_type: frm.doc.type,
					};
				});
				frappe.set_route("Form", "Subcontracting", "new-subcontracting");
			} else {
				frappe.msgprint(__("Please Scan Work Order first"));
			}
		}).addClass("btn-primary");
	}
}

function set_html(frm) {
	var template = `
		<table class="table table-bordered table-hover" width="100%" style="border: 1px solid #d1d8dd;">
			<thead>
				<tr style = "text-align:center">
					<th style="border: 1px solid #d1d8dd; font-size: 11px;">Gross WT</th>
					<th style="border: 1px solid #d1d8dd; font-size: 11px;">Received Gross WT</th>
					<th style="border: 1px solid #d1d8dd; font-size: 11px;">Net WT</th>
					<th style="border: 1px solid #d1d8dd; font-size: 11px;">Finding WT</th>
					<th style="border: 1px solid #d1d8dd; font-size: 11px;">Diamond WT</th>
					<th style="border: 1px solid #d1d8dd; font-size: 11px;">Gemstone WT</th>
					<th style="border: 1px solid #d1d8dd; font-size: 11px;">Diamond PCs</th>
					<th style="border: 1px solid #d1d8dd; font-size: 11px;">Gemstone PCs</th>
				</tr>
			</thead>
			<tbody>
			{% for item in data %}
				<tr style = "text-align:center">
					<td style="border: 1px solid #d1d8dd; font-size: 11px;padding:0.25rem">{{ item.gross_wt }}</td>
					<td style="border: 1px solid #d1d8dd; font-size: 11px;padding:0.25rem">{{ item.received_gross_wt }}</td>
					<td style="border: 1px solid #d1d8dd; font-size: 11px;padding:0.25rem">{{ item.net_wt }}</td>
					<td style="border: 1px solid #d1d8dd; font-size: 11px;padding:0.25rem">{{ item.finding_wt }}</td>
					<td style="border: 1px solid #d1d8dd; font-size: 11px;padding:0.25rem">{{ item.diamond_wt }}</td>
					<td style="border: 1px solid #d1d8dd; font-size: 11px;padding:0.25rem">{{ item.gemstone_wt }}</td>
					<td style="border: 1px solid #d1d8dd; font-size: 11px;padding:0.25rem">{{ item.diamond_pcs }}</td>
					<td style="border: 1px solid #d1d8dd; font-size: 11px;padding:0.25rem">{{ item.gemstone_pcs }}</td>
				</tr>
			{% endfor %}
			</tbody>
		</table>`;
	frappe.call({
		method: "jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.html_utils.get_summary_data",
		args: {
			doc: frm.doc,
		},
		callback: function (r) {
			if (r.message) {
				frm.get_field("summary").$wrapper.html(frappe.render_template(template, { data: r.message }));
			}
		},
	});
}

function set_child_table_batch_filter(frm) {
	frm.fields_dict["manually_book_loss_details"].grid.get_field("batch_no").get_query = function (
		frm,
		cdt,
		cdn
	) {
		let d = locals[cdt][cdn];
		return {
			query: "jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.filters.get_batch_details",
			filters: {
				item_code: d.item_code,
				manufacturing_operation: d.manufacturing_operation,
				manufacturing_work_order: d.manufacturing_work_order,
			},
		};
	};
}
function scroll_grid_to_last_row(frm, fieldname) {
	var grid_wrapper = frm.fields_dict[fieldname].grid.wrapper;
	var last_row = grid_wrapper.find(".grid-body .rows > .grid-row").last();
	if (last_row.length) {
		last_row[0].scrollIntoView({ behavior: "smooth", block: "center" });
	}
}
// This button pulls in the still-at-casting siblings of whatever casting tree(s) are already on
// the form so the operator can complete the tree in one click. The submit-time validator
// (doc_events/tree_casting.py) blocks a partial re-issue only when
// MOP Settings.enforce_full_casting_tree_reissue is ticked; this button is shown either way,
// since assembling the full tree is useful regardless of whether the rule is enforced.
function set_child_table_item_filter(frm) {
	// The first argument Frappe passes here is the parent DOC, not the form --
	// link.js calls get_query((this.frm && this.frm.doc) || this.doc, ...). Naming
	// it `frm` shadowed the enclosing form and made frm.doc.operation unreachable;
	// the body only ever used locals[cdt][cdn], so renaming it changes nothing else.
	frm.fields_dict["manually_book_loss_details"].grid.get_field("item_code").get_query = function (
		doc,
		cdt,
		cdn
	) {
		let d = locals[cdt][cdn];
		return {
			query: "jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.filters.get_manual_loss_items",
			filters: {
				manufacturing_work_order: d.manufacturing_work_order,
				manufacturing_operation: d.manufacturing_operation,
				// Read off the live form, so an operation changed after refresh is
				// picked up. get_manual_loss_items fails open when this is blank.
				operation: frm.doc.operation,
			},
		};
	};
}

// The Tree Number header field and grid column are only ever filled for a tree (casting)
// operation -- see doc_events/tree_casting.py. Showing them everywhere would put a
// permanently blank field on every other department's form and a permanently blank column
// in its grid, so reveal both off the same Department Operation.tree_no_reqd flag the
// server keys on.
function toggle_tree_number_column(frm) {
	const grid = frm.fields_dict.employee_ir_operations.grid;
	const apply = (show) => {
		grid.toggle_display("tree_number", show);
		frm.toggle_display("tree_number", show);
		return show;
	};
	// Cached for scanned_tree_number below, which needs the same answer and must not pay for a
	// second round trip on every scan. Stored as a PROMISE, not a boolean, so a scan landing
	// while this one is still in flight awaits the real answer instead of reading undefined.
	if (!frm.doc.operation) {
		frm.__is_tree_operation = Promise.resolve(apply(false));
		return;
	}
	frm.__is_tree_operation = frappe.db
		.get_value("Department Operation", frm.doc.operation, "tree_no_reqd")
		.then((r) => apply(!!(r.message && r.message.tree_no_reqd)));
}

// The casting tree lives on the WORK ORDER and a scan IS a work order code, so this needs no
// extra callback level: it resolves beside the work-order-limit await at the top of scan_mwo and
// the row built further down simply carries the answer.
//
// Receive only, and only on a tree (casting) operation -- the same two gates
// tree_casting.resolve_receive_tree_numbers opens with. On an Issue the tree does not exist yet
// (create_tree_on_issue mints it at submit) and on a re-issue the work order still points at the
// PREVIOUS tree, so filling it would show last round's tree as this one's.
//
// Two jobs: the tree appears the instant the code is scanned, and the one-tree guard in scan_mwo
// has something to compare against. EmployeeIR.validate re-resolves it from the work order on
// every save, and that value -- not this one -- is what is ever persisted.
async function scanned_tree_number(frm, work_order) {
	if (frm.doc.type !== "Receive") return null;
	if (!(await frm.__is_tree_operation)) return null;
	const r = await frappe.db.get_value("Manufacturing Work Order", work_order, "tree_number");
	return (r && r.message && r.message.tree_number) || null;
}

// Mirrors tree_casting.single_tree_or_none: one Link can only tell the truth when every row
// agrees. A casting Receive now always does -- the scan guard above and
// tree_casting.validate_single_casting_tree reject a work order from a second tree -- so this
// normally just names that tree.
//
// Keep the `trees.length === 1` ternary rather than `trees[0] || null`: rows added through Get
// Operations carry no tree at all, and a document created before the rule can still hold two.
// Promoting one of those onto the header before the server rejects the save would read as fact.
function apply_tree_header(frm) {
	const trees = [
		...new Set((frm.doc.employee_ir_operations || []).map((d) => d.tree_number).filter(Boolean)),
	];
	frm.set_value("tree_number", trees.length === 1 ? trees[0] : null);
}

const FINDING_REPACK_FIELDS = ["finding_item1", "finding_wt1", "finding_item2", "finding_wt2"];

// The finding item/weight pairs only mean anything on an operation that repacks tree metal
// into findings -- see doc_events/finding_repack.py. Reveal them off the same
// Department Operation.is_finding_repack_requirement flag the server keys on, the way
// add_load_full_casting_tree_button reads tree_no_reqd for casting.
//
// The flag is read from Department Operation rather than from the mirrored
// Employee IR.is_finding_repack_reqd: on an operation change the mirror is filled by an
// asynchronous fetch_from that has not necessarily landed when this runs, so reading it here
// would toggle off a stale value. The mirror exists for the child rows' depends_on (which the
// refresh_field below re-evaluates once the fetch settles), not for this.
function toggle_finding_repack_columns(frm) {
	const grid = frm.fields_dict.employee_ir_operations.grid;
	const apply = (show) => {
		FINDING_REPACK_FIELDS.forEach((fieldname) => grid.toggle_display(fieldname, show));
		frm.refresh_field("employee_ir_operations");
	};
	if (!frm.doc.operation) {
		apply(false);
		return;
	}
	frappe.db
		.get_value("Department Operation", frm.doc.operation, "is_finding_repack_requirement")
		.then((r) => {
			apply(!!(r.message && r.message.is_finding_repack_requirement));
		});
}

// Only F- variants can be repacked into: MOP Log buckets a weight by the item code's first
// character (FIELD_MAP in mop_log.py), so anything else would land in the wrong bucket on the
// Manufacturing Operation. Convenience only -- validate_finding_repack rejects it server-side.
function set_finding_repack_item_filters(frm) {
	const grid = frm.fields_dict.employee_ir_operations.grid;
	["finding_item1", "finding_item2"].forEach((fieldname) => {
		const field = grid.get_field(fieldname);
		if (!field) return;
		field.get_query = () => ({ filters: { variant_of: "F", disabled: 0 } });
	});
}

// Casting re-issue is all-or-nothing (see doc_events/tree_casting.py). This button pulls in the
// still-at-casting siblings of whatever casting tree(s) are already on the form so the operator
// can complete the tree in one click; the submit-time validator blocks a partial re-issue.
function add_load_full_casting_tree_button(frm) {
	if (frm.doc.docstatus !== 0 || frm.doc.type !== "Issue" || !frm.doc.operation) {
		return;
	}
	frappe.db.get_value("Department Operation", frm.doc.operation, "tree_no_reqd").then((r) => {
		if (!r.message || !r.message.tree_no_reqd) {
			return;
		}
		frm.add_custom_button(__("Load Full Casting Tree"), () => {
			let present = (frm.doc.employee_ir_operations || [])
				.map((row) => row.manufacturing_operation)
				.filter(Boolean);
			if (!present.length) {
				frappe.msgprint(__("Add at least one work order first."));
				return;
			}
			frappe.call({
				method: "jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.employee_ir.get_casting_group_operations",
				args: {
					department: frm.doc.department,
					subcontracting: frm.doc.subcontracting,
					present_operations: JSON.stringify(present),
				},
				freeze: true,
				freeze_message: __("Loading full casting tree..."),
				callback: (r) => {
					let rows = r.message || [];
					if (!rows.length) {
						frappe.msgprint(__("Full casting tree already loaded."));
						return;
					}
					rows.forEach((op) => {
						frm.add_child("employee_ir_operations", {
							manufacturing_work_order: op.manufacturing_work_order,
							manufacturing_operation: op.manufacturing_operation,
							gross_wt: op.gross_wt,
							diamond_wt: op.diamond_wt,
							diamond_pcs: op.diamond_pcs,
							gemstone_wt: op.gemstone_wt,
							gemstone_pcs: op.gemstone_pcs,
						});
					});
					frm.refresh_field("employee_ir_operations");
					load_repeat_flag(frm);
					frappe.show_alert({
						message: __("Added {0} work order(s) from the casting tree.", [rows.length]),
						indicator: "green",
					});
				},
			});
		});
	});
}

// Worker Performance is only asked when a work order comes BACK to an operation it
// has already been through. Nothing on the client can know that -- only submitted
// history can -- so the flag is resolved server-side and re-applied here. This is
// purely so the field appears before save; EmployeeIR.set_repeat_receive_flag
// recomputes it authoritatively on validate.
function load_repeat_flag(frm) {
	// A submitted document already carries the stamped flag; don't re-query it.
	if (frm.doc.docstatus !== 0) return;

	if (frm.doc.type !== "Receive" || !frm.doc.operation) {
		apply_repeat_flag(frm, []);
		return;
	}
	const ops = (frm.doc.employee_ir_operations || []).map((r) => ({
		manufacturing_operation: r.manufacturing_operation,
		// May be blank on a freshly scanned row; the server resolves it via the MOP.
		manufacturing_work_order: r.manufacturing_work_order,
	}));
	if (!ops.length) {
		apply_repeat_flag(frm, []);
		return;
	}

	frappe.call({
		method: "jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.employee_ir.get_repeat_work_orders",
		args: {
			operations: JSON.stringify(ops),
			operation: frm.doc.operation,
			employee_ir: frm.doc.__islocal ? null : frm.doc.name,
		},
		callback: (r) => apply_repeat_flag(frm, r.message || []),
	});
}

function apply_repeat_flag(frm, repeats) {
	// Assigned straight onto frm.doc rather than through set_value: this is a derived
	// value the server recomputes on validate, and set_value would mark an otherwise
	// untouched form dirty.
	frm.doc.is_repeat_receive = repeats.length ? 1 : 0;
	// One header answer can cover several work orders, so name the ones that are
	// actually rework -- otherwise the question is unanswerable on a mixed receive.
	frm.set_df_property(
		"worker_performance",
		"description",
		repeats.length ? __("Repeat work order(s) at this operation: {0}", [repeats.join(", ")]) : ""
	);
	// refresh_field alone does NOT re-evaluate depends_on.
	frm.layout.refresh_dependency();
}

function load_fg_bom_fields(frm, force) {
	if (frm.doc.type !== "Receive") return;
	const ops = (frm.doc.employee_ir_operations || [])
		.filter((r) => r.manufacturing_work_order)
		.map((r) => ({
			manufacturing_operation: r.manufacturing_operation,
			manufacturing_work_order: r.manufacturing_work_order,
		}));
	if (!ops.length) return;
	// Don't clobber values the user is entering unless they explicitly reload.
	if (!force && (frm.doc.custom_fg_bom_fields || []).length) return;

	frappe.call({
		method: "jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.employee_ir.get_fg_bom_fields",
		args: { operations: JSON.stringify(ops) },
		freeze: force,
		freeze_message: __("Loading FG BOM fields..."),
		callback: function (r) {
			const rows = r.message || [];
			// Preserve any already-entered values (keyed by operation + field name).
			const prev = {};
			(frm.doc.custom_fg_bom_fields || []).forEach((row) => {
				prev[`${row.manufacturing_operation}::${row.field_name}`] = row.value;
			});
			frm.clear_table("custom_fg_bom_fields");
			rows.forEach((row) => {
				frm.add_child("custom_fg_bom_fields", {
					manufacturing_operation: row.manufacturing_operation,
					subcategory: row.subcategory,
					field_label: row.field_label,
					field_name: row.field_name,
					field_type: row.field_type,
					options: row.options,
					is_mandatory: row.is_mandatory,
					fg_bom_field: row.fg_bom_field,
					value: prev[`${row.manufacturing_operation}::${row.field_name}`] || "",
				});
			});
			frm.refresh_field("custom_fg_bom_fields");
			if (force && !rows.length) {
				frappe.show_alert({
					message: __("No active FG BOM fields configured for this subcategory."),
					indicator: "orange",
				});
			}
		},
	});
}

// Per-department cap on the number of Manufacturing Work Orders in one Employee IR
// (both Issue and Receive). The limit is maintained on the Department doctype
// (custom_employee_ir_work_order_limit); 0 or unset means no limit. Casting is
// exempted purely by setting the casting department's limit to 0 — there is no
// tree_no_reqd / casting-detection code by design.
async function get_employee_ir_wo_limit(frm) {
	if (!frm.doc.department) return 0;
	const r = await frappe.db.get_value(
		"Department",
		frm.doc.department,
		"custom_employee_ir_work_order_limit"
	);
	return cint(r && r.message && r.message.custom_employee_ir_work_order_limit);
}

async function validate_employee_ir_wo_limit(frm) {
	const limit = await get_employee_ir_wo_limit(frm);
	const count = (frm.doc.employee_ir_operations || []).length;
	if (limit > 0 && count > limit) {
		frappe.throw(
			__("Only {0} work order(s) allowed per Employee IR for department {1}.", [
				limit,
				frm.doc.department,
			])
		);
	}
}

// CAD receive: pre-fill Estimated RPT WT from the Item. The user can still change it.
// Off a CAD Receive, or on an operation that does not ask for it, the column is hidden, so
// there is nothing to fill. An empty list means every field of the type.
function fill_estimated_rpt_wt(frm, row) {
	if (frm.doc.type != "Receive" || frm.doc.receive_details_type != "CAD") return;
	const fields = frm.doc.receive_detail_fields;
	if (fields && !fields.split(",").includes("estimated_rpt_wt")) return;
	frappe.call({
		method: "jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events.cad_cam_receive.get_estimated_rpt_wt",
		args: { manufacturing_operation: row.manufacturing_operation },
		callback(r) {
			if (r.message) {
				frappe.model.set_value(row.doctype, row.name, "estimated_rpt_wt", r.message);
			}
		},
	});
}

// Process control (manufacturing cells): which processes this user may work in for the
// document's department. Only narrows pickers; the server decides.
function load_process_control(frm) {
	frm.__process_control = null;
	toggle_process_field(frm);
	if (!frm.doc.department) return;
	const department = frm.doc.department;
	frappe
		.xcall("jewellery_erpnext.jewellery_erpnext.doc_events.process_enforcement.my_processes", {
			department: department,
		})
		.then((r) => {
			// A later department change wins over this answer.
			if (frm.doc.department != department) return;
			frm.__process_control = r;
			toggle_process_field(frm);
			set_default_process(frm);
		});
}

// The Process field shows in a department that uses process control, or whenever it has a value.
function toggle_process_field(frm) {
	const pc = frm.__process_control;
	frm.toggle_display("department_process", !!(frm.doc.department_process || (pc && pc.controlled)));
}

// A new draft in a controlled department starts in the user's default process there, or in their
// only one.
function set_default_process(frm) {
	const pc = frm.__process_control;
	if (!pc || !pc.controlled || frm.doc.docstatus != 0 || frm.__applying_process) return;
	if (frm.doc.department_process || frm.doc.operation) return;
	const process = pc.default || (pc.allowed.length == 1 ? pc.allowed[0] : null);
	if (process) frm.set_value("department_process", process);
}

// Process chosen: the process's only operation (if it has exactly one) replaces the operation;
// otherwise an operation of another process is dropped, keeping the department and the chosen
// process (clearing an operation also clears the fields fetched from it). A convenience only: on
// save the server stores the operation's process and checks it (set_employee_ir_process,
// process_enforcement.check_employee_ir).
async function apply_process_to_operation(frm) {
	toggle_process_field(frm);
	if (frm.__applying_process) return;
	const process = frm.doc.department_process;
	if (!process || frm.doc.docstatus != 0) return;
	frm.__applying_process = true;
	try {
		if (frm.doc.operation) {
			const r = await frappe.db.get_value(
				"Department Operation",
				frm.doc.operation,
				"department_process"
			);
			if (((r && r.message) || {}).department_process == process) return;
		}
		const department = frm.doc.department;
		const operations = await frappe.db.get_list("Department Operation", {
			filters: {
				department: department,
				department_process: process,
				is_subcontracted: frm.doc.subcontracting == "Yes" ? 1 : 0,
			},
			fields: ["name"],
			limit: 2,
		});
		if (frm.doc.department_process != process) return; // changed again meanwhile
		if (operations.length == 1) {
			if (frm.doc.operation != operations[0].name) {
				await frm.set_value("operation", operations[0].name);
			}
		} else if (frm.doc.operation) {
			await frm.set_value("operation", null);
		}
		if (frm.doc.department != department) await frm.set_value("department", department);
		if (frm.doc.department_process != process) {
			await frm.set_value("department_process", process);
		}
	} finally {
		frm.__applying_process = false;
	}
}

// Operation chosen: show its process, the value the server will store.
async function sync_process_from_operation(frm) {
	if (!frm.doc.operation || frm.doc.docstatus != 0 || frm.__applying_process) return;
	const operation = frm.doc.operation;
	const r = await frappe.db.get_value("Department Operation", operation, "department_process");
	const process = ((r && r.message) || {}).department_process || null;
	if (frm.doc.operation != operation || (frm.doc.department_process || null) == process) return;
	frm.__applying_process = true;
	try {
		await frm.set_value("department_process", process);
	} finally {
		frm.__applying_process = false;
	}
	toggle_process_field(frm);
}

function add_process_filter(frm, filters) {
	// An Issue offers only jobs already in the selected operation's process.
	const pc = frm.__process_control;
	if (pc && pc.controlled && frm.doc.type == "Issue" && frm.doc.department_process) {
		filters["department_process"] = frm.doc.department_process;
	}
}

// Manufacturer is mandatory and names the document. Fill a blank one on a draft from the user's
// session default, else the site's only Manufacturer (same rule as the server's before_insert).
async function fill_eir_default_manufacturer(frm) {
	if (frm.doc.docstatus !== 0 || frm.doc.manufacturer) return;
	const manufacturer = await frappe.xcall(
		"jewellery_erpnext.jewellery_erpnext.customization.utils.default_manufacturer.get_default_manufacturer"
	);
	if (manufacturer && !frm.doc.manufacturer) {
		await frm.set_value("manufacturer", manufacturer);
	}
}
