frappe.ui.form.off("Stock Entry", "get_items_from_transit_entry");
// Replaced below. erpnext's handler (v16.36.0) blanks to_warehouse and every row's
// t_warehouse whenever it runs with Add to Transit on, and it runs on every draft load
// through onload_post_render's frm.trigger("stock_entry_type").
frappe.ui.form.off("Stock Entry", "add_to_transit");

frappe.ui.form.on("Stock Entry", {
	gold_rate_with_gst(frm) {
		if (frm.doc.gold_rate_with_gst) {
			frappe.db.get_single_value("Jewellery Settings", "gold_gst_rate").then((gold_gst_rate) => {
				let gold_rate = flt(frm.doc.gold_rate_with_gst / (1 + flt(gold_gst_rate) / 100), 3);
				if (gold_rate != flt(frm.doc.gold_rate, 3)) {
					frappe.model.set_value(frm.doc.doctype, frm.doc.name, "gold_rate", gold_rate);
				}
			});
		}
	},
	gold_rate(frm) {
		if (frm.doc.gold_rate) {
			frappe.db.get_single_value("Jewellery Settings", "gold_gst_rate").then((gold_gst_rate) => {
				let gold_rate_with_gst = flt(frm.doc.gold_rate * (1 + flt(gold_gst_rate) / 100), 3);
				if (gold_rate_with_gst != flt(frm.doc.gold_rate_with_gst, 3)) {
					frappe.model.set_value(
						frm.doc.doctype,
						frm.doc.name,
						"gold_rate_with_gst",
						gold_rate_with_gst
					);
				}
			});
		}
	},
	refresh(frm) {
		apply_wo_transfer_warehouses(frm);
		// What the add_to_transit handler compares against: the value as loaded or saved.
		frm.__add_to_transit_seen = cint(frm.doc.add_to_transit);
		set_html(frm);
		if (
			["Material Transfer to Department", "Consumables Issue to  Department"].includes(
				frm.doc.stock_entry_type
			) &&
			frm.doc.docstatus == 1
		) {
			frm.remove_custom_button("End Transit");
		}
		frm.trigger("get_items_from_customer_goods");

		// Issue: open a NEW unsaved Customer Goods Issue fetched from this Received
		// entry. make_stock_in_entry maps Received -> Issue (purpose Material Issue,
		// custom_cg_issue_against = this entry) and returns an unsaved doc that
		// open_mapped_doc routes the user to. The transit In/End entries are created
		// separately by the user via the existing buttons.
		if (frm.doc.docstatus == 1 && frm.doc.stock_entry_type == "Customer Goods Received") {
			frm.add_custom_button(
				__("Issue"),
				function () {
					show_customer_gold_return_preview(frm);
				},
				__("Create")
			);
		}

		frm.add_custom_button(
			__("Parent Manufacturing Order"),
			function () {
				erpnext.utils.map_current_doc({
					method: "jewellery_erpnext.jewellery_erpnext.customization.stock_entry.doc_events.update_utils.make_stock_in_entry",
					source_doctype: "Parent Manufacturing Order",
					target: frm,
					date_field: "posting_date",
					setters: {
						company: frm.doc.company,
					},
					get_query_filters: {
						docstatus: 1,
					},
					size: "extra-large",
				});
			},
			__("Get Items From")
		);

		if (frm.doc.docstatus == 1) {
			frm.add_custom_button(
				__("Create Return"),
				function () {
					frappe.model.open_mapped_doc({
						method: "jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry.make_mr_on_return",
						frm: frm,
					});
				},
				__("Create")
			);
		}
		if (frm.doc.docstatus == 1) {
			frm.add_custom_button(
				__("Return Receipt"),
				function () {
					return_receipt_button_click(frm);
				},
				__("Create")
			);
			frm.add_custom_button(
				__("Create Return"),
				function () {
					frappe.model.with_doctype("Material Request", function () {
						var mr = frappe.model.get_new_doc("Material Request");
						var items = frm.get_field("items").grid.get_selected_children();
						if (!items.length) {
							items = frm.doc.items;
						}

						mr.work_order = frm.doc.work_order;
						mr.material_request_type = "Material Transfer";
						mr.inventory_type = frm.doc.inventory_type;
						mr._customer = frm.doc._customer;

						items.forEach(function (item) {
							var mr_item = frappe.model.add_child(mr, "items");
							mr_item.item_code = item.item_code;
							mr_item.item_name = item.item_name;
							mr_item.uom = item.uom;
							mr_item.stock_uom = item.stock_uom;
							mr_item.conversion_factor = item.conversion_factor;
							mr_item.item_group = item.item_group;
							mr_item.description = item.description;
							mr_item.image = item.image;
							mr_item.qty = item.qty;
							mr_item.warehouse = item.s_warehouse;
							mr_item.custom_batch_no = item.batch_no;
							mr_item.required_date = frappe.datetime.nowdate();
						});
						frappe.set_route("Form", "Material Request", mr.name);
					});
				},
				__("Create")
			);
		}
	},
	custom_source_employee: function (frm) {
		if (frm.doc.custom_source_employee) {
			frappe.db
				.get_value(
					"Warehouse",
					{ employee: frm.doc.custom_source_employee, warehouse_type: "Raw Material" },
					"name"
				)
				.then((r) => {
					frm.set_value("from_warehouse", r.message.name);
					frappe.db
						.get_value("Employee", frm.doc.custom_source_employee, "department")
						.then((r) => {
							frappe.db
								.get_value(
									"Warehouse",
									{ department: r.message.department, warehouse_type: "Raw Material" },
									"name"
								)
								.then((k) => {
									frm.set_value("to_warehouse", k.message.name);
								});
						});
				});
		}
	},
	custom_target_employee: function (frm) {
		if (frm.doc.custom_target_employee) {
			frappe.db
				.get_value(
					"Warehouse",
					{ employee: frm.doc.custom_target_employee, warehouse_type: "Raw Material" },
					"name"
				)
				.then((r) => {
					frm.set_value("to_warehouse", r.message.name);
					frappe.db
						.get_value("Employee", frm.doc.custom_target_employee, "department")
						.then((r) => {
							frappe.db
								.get_value(
									"Warehouse",
									{ department: r.message.department, warehouse_type: "Raw Material" },
									"name"
								)
								.then((k) => {
									frm.set_value("from_warehouse", k.message.name);
								});
						});
				});
		}
	},
	custom_sales_person: function (frm) {
		frappe.db.get_value("Sales Person", frm.doc.custom_sales_person, "custom_warehouse", function (data) {
			var custom_warehouse = data.custom_warehouse;
			frm.clear_table("items");
			var child_row = frm.add_child("items");
			child_row.t_warehouse = custom_warehouse;
			frm.refresh_field("items");
		});
	},
	validate(frm) {
		var idx = [];
		$.each(frm.doc.items || [], function (i, row) {
			row.custom_insurance_amount = flt(row.custom_insurance_rate) * flt(row.qty);
			row.inventory_type = row.inventory_type ? row.inventory_type : frm.doc.inventory_type;
			row.customer = row.customer ? row.customer : frm.doc._customer;
			row.branch = frm.doc.branch;
			row.department = row.department ? row.department : frm.doc.department;
			row.to_department = row.to_department ? row.to_department : frm.doc.to_department;
			row.main_slip = frm.doc.main_slip;
			row.to_main_slip = frm.doc.to_main_slip;
			row.employee = frm.doc.employee;
			row.to_employee = frm.doc.to_employee;
			row.subcontractor = frm.doc.subcontractor;
			row.to_subcontractor = frm.doc.to_subcontractor;
			row.project = frm.doc.project;
			row.manufacturing_operation = frm.doc.manufacturing_operation
				? frm.doc.manufacturing_operation
				: row.manufacturing_operation;
			row.custom_manufacturing_work_order = frm.doc.manufacturing_work_order
				? frm.doc.manufacturing_work_order
				: row.custom_manufacturing_work_order;
			if (
				// !in_list(
				// 	[
				// 		"Customer Goods Issue",
				// 		"Customer Goods Received",
				// 		"Customer Goods Transfer",
				// 		"Metal Conversion Repack",
				// 		"Material Transfer (WORK ORDER)",
				// 		"Material Transfer to Department",
				// 		"Material Transfer to Employee",
				// 	],
				// 	frm.doc.stock_entry_type
				// ) &&
				![
					"Customer Goods Issue",
					"Customer Goods Received",
					"Customer Goods Transfer",
					"Metal Conversion Repack",
					"Material Transfer (WORK ORDER)",
					// The Stock Entry Type's exact name; includes() is case-sensitive, and the
					// Transfer to Department transit leg carries Customer Goods rows as they are.
					"Material Transfer (DEPARTMENT)",
					"Material Transfer (Employee)",
					"Material Transfer",
				].includes(frm.doc.stock_entry_type) &&
				row.inventory_type == "Customer Goods" &&
				!frm.doc.manufacturing_work_order
			) {
				idx.push(row.idx);
			}
			if (row.inventory_type == "Customer Goods") {
				row.allow_zero_valuation_rate = 1;
			}
		});
		if (idx.length > 0) {
			frappe.throw(
				`Rows #${idx}: Inventory Type is selected as Customer Goods, please select stock entry type of customer goods`
			);
		}
		refresh_field("items");
	},
	get_items_from_customer_goods(frm) {
		if (frm.doc.docstatus === 0 && frm.doc.stock_entry_type == "Customer Goods Issue") {
			frm.add_custom_button(
				__("Customer Goods Received"),
				function () {
					erpnext.utils.map_current_doc({
						method: "jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry.make_stock_in_entry",
						source_doctype: "Stock Entry",
						target: frm,
						date_field: "posting_date",
						setters: {
							stock_entry_type: "Customer Goods Received",
							purpose: "Material Receipt",
							_customer: frm.doc._customer,
							inventory_type: frm.doc.inventory_type,
						},
						get_query_filters: {
							docstatus: 1,
							purpose: "Material Receipt",
						},
						size: "extra-large",
					});
				},
				__("Get Items From")
			);
		} else {
			frm.remove_custom_button(__("Customer Goods Received"), __("Get Items From"));
		}
	},
	get_items_from_transit_entry: function (frm) {
		if (frm.doc.docstatus === 0) {
			frm.add_custom_button(
				__("Transit Entry"),
				function () {
					erpnext.utils.map_current_doc({
						method: "jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry.make_stock_in_entry_on_transit_entry",
						source_doctype: "Stock Entry",
						target: frm,
						date_field: "posting_date",
						setters: {
							stock_entry_type: "Material Transfer",
							purpose: "Material Transfer",
						},
						get_query_filters: {
							docstatus: 1,
							purpose: "Material Transfer",
							add_to_transit: 1,
						},
					});
				},
				__("Get Items From")
			);
		}
	},

	setup: function (frm) {
		// A Material Request stamps its entries (custom_reserve_se and friends) and every
		// entry's rows point back at it, so the cancel dialog walked request -> all its sibling
		// entries and offered to cancel them, the request included, in an order that cannot
		// succeed. on_cancel releases the request server-side; ERPNext's own list is kept.
		frm.ignore_doctypes_on_cancel_all = [
			...new Set([...(frm.ignore_doctypes_on_cancel_all || []), "Material Request"]),
		];
		// The Stock Entry Type the server treats as a Customer Gold receipt, or null when the flow
		// is off. Fetched once because Subcontracting Settings is readable by System Managers only.
		frm._cg_receipt_type = null;
		frappe.call({
			method: "jewellery_erpnext.customer_subcontracting.doctype.subcontracting_settings.subcontracting_settings.get_customer_gold_receipt_type",
			callback: (r) => {
				frm._cg_receipt_type = r.message || null;
			},
		});
		frm.set_query("item_template", function (doc) {
			return { filters: { has_variants: 1 } };
		});
		// docstatus 1 only: MWO.manufacturing_operation is stamped in on_submit
		// (create_manufacturing_operation), so a draft MWO carries a PMO but no
		// operation and silently half-fills the header.
		frm.set_query("manufacturing_work_order", function (doc) {
			return {
				filters: {
					manufacturing_order: frm.doc.manufacturing_order,
					docstatus: 1,
				},
			};
		});
		frm.set_query("manufacturing_operation", function (doc) {
			return {
				filters: {
					manufacturing_work_order: frm.doc.manufacturing_work_order,
					status: ["not in", ["Finished", "Revert"]],
				},
			};
		});
		frm.set_query("department", function (doc) {
			return {
				filters: {
					company: frm.doc.company,
				},
			};
		});
		frm.set_query("to_department", function (doc) {
			return {
				filters: {
					company: frm.doc.company,
				},
			};
		});
		frm.set_query("employee", function (doc) {
			return {
				filters: {
					department: frm.doc.department,
				},
			};
		});
		frm.set_query("to_employee", function (doc) {
			return {
				filters: {
					department: frm.doc.to_department,
				},
			};
		});
		frm.set_query("main_slip", function (doc) {
			return {
				filters: {
					docstatus: 0,
				},
			};
		});
		frm.set_query("to_main_slip", function (doc) {
			return {
				filters: {
					docstatus: 0,
				},
			};
		});
		frm.fields_dict["item_template_attribute"].grid.get_field("attribute_value").get_query = function (
			frm,
			cdt,
			cdn
		) {
			var child = locals[cdt][cdn];
			return {
				query: "jewellery_erpnext.query.item_attribute_query",
				filters: { item_attribute: child.item_attribute },
			};
		};
		set_hybrid_finding_batch_query(frm);
	},
	onload_post_render: function (frm) {
		frm.fields_dict["item_template_attribute"].grid.wrapper.find(".grid-remove-rows").remove();
		frm.fields_dict["item_template_attribute"].grid.wrapper.find(".grid-add-multiple-rows").remove();
		frm.fields_dict["item_template_attribute"].grid.wrapper.find(".grid-add-row").remove();
		// Drafts only. frm.trigger() fans out to every registered stock_entry_type handler
		// (erpnext's, this file's and the site's Client Scripts), and erpnext's chains into
		// add_to_transit. The replacement add_to_transit handler below leaves the targets
		// alone unless the flag actually changed, so a transit draft keeps its Transit
		// targets on load. Submitted entries are still skipped: any set_value there dirties
		// the form and makes Update raise UpdateAfterSubmitError.
		if (frm.doc.docstatus === 0) {
			frm.trigger("stock_entry_type");
		}
	},
	from_job_card: function (frm) {
		$.each(frm.doc.items || [], function (i, d) {
			d.from_job_card = frm.doc.from_job_card;
		});
	},
	to_job_card: function (frm) {
		$.each(frm.doc.items || [], function (i, d) {
			d.to_job_card = frm.doc.to_job_card;
		});
	},
	item_template: function (frm) {
		if (frm.doc.item_template) {
			frm.doc.item_template_attribute = [];
			frappe.model.with_doc("Item", frm.doc.item_template, function () {
				var item_template = frappe.model.get_doc("Item", frm.doc.item_template);
				$.each(item_template.attributes, function (index, d) {
					let row = frm.add_child("item_template_attribute");
					row.item_attribute = d.attribute;
				});
				frm.refresh_field("item_template_attribute");
			});
		}
	},
	add_item: function (frm) {
		if (!frm.doc.item_template_attribute || !frm.doc.item_template) {
			frappe.throw(__("Please select Item Template."));
		}
		frappe.call({
			method: "jewellery_erpnext.utils.set_items_from_attribute",
			args: {
				item_template: frm.doc.item_template,
				item_template_attribute: frm.doc.item_template_attribute,
			},
			callback: function (r) {
				if (r.message) {
					let item = frm.add_child("items");
					item.item_code = r.message.name;
					item.qty = 1;
					item.transfer_qty = 1;
					item.uom = r.message.stock_uom;
					item.stock_uom = r.message.stock_uom;
					item.conversion_factor = 1;
					frm.refresh_field("items");
					frm.set_value("item_template", "");
					frm.doc.item_template_attribute = [];
					frm.refresh_field("item_template_attribute");
				}
			},
		});
	},
	add_to_transit(frm) {
		// erpnext's add_to_transit handler, run only when the flag actually changes (the
		// user ticks it, or a new type fetches a different value). erpnext's own copy also
		// ran on every draft load and on every change of type, and since v16.36.0 it blanks
		// every row's t_warehouse as well as to_warehouse -- wiping the Transit targets of a
		// draft that was already correct (MR > Material Transfer (In Transit)).
		const add_to_transit = cint(frm.doc.add_to_transit);
		if (add_to_transit === frm.__add_to_transit_seen) {
			return;
		}
		frm.__add_to_transit_seen = add_to_transit;

		if (frm.doc.purpose == "Material Transfer" && add_to_transit) {
			frm.set_value("to_warehouse", "");
			(frm.doc.items || []).forEach((item) => {
				if (item.t_warehouse) {
					frappe.model.set_value(item.doctype, item.name, "t_warehouse", "");
				}
			});
			frm.trigger("set_transit_warehouse");
		}
	},
	stock_entry_type(frm) {
		apply_wo_transfer_warehouses(frm);
		// On the Customer Gold receipt, offer only items whose master allows Customer Goods --
		// the same rule the server enforces for every path (scanner, API, import). Evaluated
		// when the picker opens, so it follows every type change, including the early-return
		// branches below that install no query of their own; any other type gets ERPNext's
		// default. The transfer branches further down replace it for their own types, and the
		// final branch keeps the receipt filter (see customer_goods_item_query).
		frm.fields_dict["items"].grid.get_field("item_code").get_query = function () {
			return customer_goods_item_query(frm) || erpnext.queries.item({ is_stock_item: 1 });
		};
		if (
			["Customer Goods Issue", "Customer Goods Received", "Customer Goods Transfer"].includes(
				frm.doc.stock_entry_type
			)
		) {
			frm.set_value("inventory_type", "Customer Goods");
			frm.trigger("get_items_from_customer_goods");
			return;
		}
		// Manual drafts only. A receipt leg is never in transit, and an amendment keeps the
		// original's value (normalize_add_to_transit holds a one-shot move's 0 on the server).
		// auto_created is undefined on a new browser doc, hence cint. Ticking only when it is
		// off keeps an already-ticked draft's targets: the add_to_transit handler clears them.
		if (
			["Material Transfer to Department"].includes(frm.doc.stock_entry_type) &&
			!cint(frm.doc.auto_created) &&
			frm.doc.docstatus === 0 &&
			!frm.doc.outgoing_stock_entry &&
			!frm.doc.amended_from
		) {
			if (!cint(frm.doc.add_to_transit)) {
				frm.set_value("add_to_transit", 1);
			}
			frm.set_df_property("add_to_transit", "read_only", 1);
		}
		if (
			// in_list(["Material Transfer to Department"], frm.doc.stock_entry_type) &&
			["Material Transfer to Department"].includes(frm.doc.stock_entry_type) &&
			frm.doc._customer &&
			frm.doc.auto_created === 0
		) {
			frm.set_value("inventory_type", "Customer Goods");
			// frm.set_value("add_to_transit", "1");

			return;
		}
		// frm.set_value("inventory_type", "Regular Stock");

		// The warehouse queries read frm.doc when the picker opens, not when the type was
		// chosen, so a later change of company or Add to Transit is honoured. While Add to
		// Transit is on (and this is not the receipt leg) ERPNext rejects any target that is
		// not a Transit warehouse (validate_transit_warehouses, v16.36.0), so only those are
		// offered -- the rule erpnext's own t_warehouse query applies, which these replace.
		const transit_target_query = () => {
			if (
				frm.doc.purpose === "Material Transfer" &&
				cint(frm.doc.add_to_transit) &&
				!frm.doc.outgoing_stock_entry
			) {
				return {
					filters: {
						company: frm.doc.company,
						is_group: 0,
						warehouse_type: "Transit",
					},
				};
			}
		};
		const jewellery_warehouse_query = (field) => {
			return {
				query: "jewellery_erpnext.jewellery_erpnext.customization.stock_entry.doc_events.filters.warehouse_query_filters",
				filters: {
					company: frm.doc.company,
					stock_entry_type: frm.doc.stock_entry_type,
					field: field,
					add_to_transit: cint(frm.doc.add_to_transit),
					receive_leg: frm.doc.outgoing_stock_entry ? 1 : 0,
				},
			};
		};
		if (
			[
				"Material Transfer (DEPARTMENT)",
				"Material Transfer",
				"Material Transfer (WORK ORDER)",
				"Material Transfer (Subcontracting Work Order)",
			].includes(frm.doc.stock_entry_type)
		) {
			frm.fields_dict["items"].grid.get_field("s_warehouse").get_query = function () {
				return jewellery_warehouse_query("s_warehouse");
			};
			frm.fields_dict["items"].grid.get_field("t_warehouse").get_query = function () {
				return transit_target_query() || jewellery_warehouse_query("t_warehouse");
			};
			if (frm.doc.stock_entry_type != "Material Transfer (DEPARTMENT)") {
				frm.fields_dict["items"].grid.get_field("item_code").get_query = function (frm, cdt, cdn) {
					return {
						query: "jewellery_erpnext.jewellery_erpnext.customization.stock_entry.doc_events.filters.item_query_filters",
					};
				};
			} else {
				frm.fields_dict["items"].grid.get_field("item_code").get_query = function (frm, cdt, cdn) {
					return {
						filters: {
							is_stock_item: 1,
						},
					};
				};
			}
		} else {
			frm.fields_dict["items"].grid.get_field("item_code").get_query = function () {
				// A configured receipt type outside the literal Customer Goods list lands here.
				return customer_goods_item_query(frm) || { filters: { is_stock_item: 1 } };
			};
			frm.fields_dict["items"].grid.get_field("s_warehouse").get_query = function () {
				return {
					filters: {
						company: frm.doc.company,
						is_group: 0,
					},
				};
			};
			frm.fields_dict["items"].grid.get_field("t_warehouse").get_query = function () {
				return (
					transit_target_query() || {
						filters: {
							company: frm.doc.company,
							is_group: 0,
						},
					}
				);
			};
		}
	},
	inventory_type(frm) {
		$.each(frm.doc.items || [], function (i, d) {
			if (
				// in_list(["Customer Goods Issue", "Customer Goods Received", "Customer Goods Transfer"],frm.doc.stock_entry_type) ||
				["Customer Goods Issue", "Customer Goods Received", "Customer Goods Transfer"].includes(
					frm.doc.stock_entry_type
				) ||
				!d.inventory_type
			) {
				d.inventory_type = frm.doc.inventory_type;
			}
		});
	},
	_customer(frm) {
		if (!frm.doc._customer) return;
		$.each(frm.doc.items || [], function (i, d) {
			d.customer = frm.doc._customer;
		});
	},
	branch(frm) {
		$.each(frm.doc.items || [], function (i, d) {
			d.branch = frm.doc.branch;
		});
	},
	department(frm) {
		if (frm.doc.purpose != "Manufacture" && frm.doc.purpose != "Repack") {
			frappe.db
				.get_value(
					"Warehouse",
					{ department: frm.doc.department, warehouse_type: "Raw Material" },
					"name"
				)
				.then((r) => {
					if (!frm.doc.from_warehouse) frm.set_value("from_warehouse", r.message.name);
				});
		}
	},
	to_department(frm) {
		$.each(frm.doc.items || [], function (i, d) {
			d.to_department = frm.doc.to_department;
		});
	},
	main_slip(frm) {
		if (frm.doc.main_slip) {
			frappe.db.get_value("Main Slip", frm.doc.main_slip, "employee", (r) => {
				frm.set_value("employee", r.employee);
			});
		}
	},
	to_main_slip(frm) {
		if (frm.doc.to_main_slip) {
			frappe.db.get_value("Main Slip", frm.doc.to_main_slip, "employee", (r) => {
				frm.set_value("to_employee", r.employee);
			});
		}
		if (frm.doc.to_employee) {
			frappe.db
				.get_value(
					"Warehouse",
					{ employee: frm.doc.to_employee, warehouse_type: "Raw Material" },
					"name"
				)
				.then((r) => {
					frm.set_value("to_warehouse", r.message.name);
				});
		}

		$.each(frm.doc.items || [], function (i, d) {
			d.to_main_slip = frm.doc.to_main_slip;
		});
	},
	employee(frm) {
		$.each(frm.doc.items || [], function (i, d) {
			d.employee = frm.doc.employee;
		});
		if (frm.doc.stock_entry_type == "Material Receive (WORK ORDER)") {
			if (frm.doc.employee) {
				frappe.db
					.get_value(
						"Warehouse",
						{ employee: frm.doc.employee, warehouse_type: "Manufacturing" },
						"name"
					)
					.then((r) => {
						frm.set_value("from_warehouse", r.message.name);
						frm.set_df_property("from_warehouse", "read_only", 1);
					});
				frappe.db
					.get_value(
						"Manufacturing Operation",
						{ name: frm.doc.manufacturing_operation },
						"department"
					)
					.then((r) => {
						frm.set_value("department", r.message.department);
						frm.set_value("to_department", r.message.department);
					});
			} else if (frm.doc.docstatus === 0) {
				frm.set_value("from_warehouse", null);
				frm.set_value("department", null);
			}
		}
	},
	to_employee(frm) {
		// $.each(frm.doc.items || [], function (i, d) {
		// 	d.to_employee = frm.doc.to_employee;
		// });
		if (
			frm.doc.purpose != "Manufacture" &&
			frm.doc.purpose != "Repack" &&
			frm.doc.stock_entry_type != "Material Transfer"
		) {
			if (frm.doc.to_employee) {
				frappe.db
					.get_value(
						"Warehouse",
						{ employee: frm.doc.to_employee, warehouse_type: "Manufacturing" },
						"name"
					)
					.then((r) => {
						frm.set_value("to_warehouse", r.message.name);
					});
			} else if (frm.doc.docstatus === 0) {
				frm.set_value("to_warehouse", null);
			}
		}

		frappe.db.get_value("Employee", frm.doc.to_employee, "department").then((r) => {
			frm.set_value("to_department", r.message.department);
		});
		// frappe.db.get_value("Main Slip", { employee: frm.doc.to_employee }, "name").then((r) => {
		// 	console.log(r.message.name);
		// 	frm.set_value("to_main_slip", r.message.name);
		// });
	},
	manufacturing_work_order(frm) {
		// Guard the empty case: frappe.call drops an undefined `filters` arg, and
		// frappe.client.get_value then runs an unfiltered get_list and hands back the
		// first arbitrary MWO in the table.
		if (!frm.doc.manufacturing_work_order) {
			return frm.set_value({ manufacturing_order: "", manufacturing_operation: "" });
		}
		// Returned so script_manager.trigger awaits this call instead of falling back
		// to frappe.after_server_call(); two quick MWO changes used to land out of order.
		return frappe.db
			.get_value("Manufacturing Work Order", frm.doc.manufacturing_work_order, [
				"manufacturing_order",
				"manufacturing_operation",
			])
			.then((r) => {
				// r.message is undefined whenever the request errored. Dereferencing it
				// raised inside the promise and aborted *both* set_value calls silently,
				// leaving manufacturing_operation blank. before_validate fills it server
				// side either way; this just stops the form going out of sync.
				const mwo = r.message || {};
				return frm.set_value({
					manufacturing_order: mwo.manufacturing_order || "",
					manufacturing_operation: mwo.manufacturing_operation || "",
				});
			});
	},
	subcontractor(frm) {
		$.each(frm.doc.items || [], function (i, d) {
			d.subcontractor = frm.doc.subcontractor;
		});
	},
	to_subcontractor(frm) {
		$.each(frm.doc.items || [], function (i, d) {
			d.to_subcontractor = frm.doc.to_subcontractor;
		});
	},
	project(frm) {
		$.each(frm.doc.items || [], function (i, d) {
			d.project = frm.doc.project;
		});
	},
	manufacturing_operation(frm) {
		$.each(frm.doc.items || [], function (i, d) {
			d.manufacturing_operation = frm.doc.manufacturing_operation;
		});

		if (frm.doc.stock_entry_type == "Material Transfer (WORK ORDER)") {
			frappe.db
				.get_value("Manufacturing Operation", frm.doc.manufacturing_operation, [
					"status",
					"employee",
					"department",
				])
				.then((r) => {
					if (r.message.status == "WIP") frm.set_value("to_employee", r.message.employee);

					if (r.message.status == "Not Started") {
						frm.set_df_property("to_employee", "hidden", 1);
						frm.set_df_property("employee", "hidden", 1);
					} else {
						frm.set_df_property("to_employee", "hidden", 0);
						frm.set_df_property("employee", "hidden", 0);
					}
					frm.set_value("to_department", r.message.department);
					frm.set_value("department", r.message.department);
					apply_wo_transfer_warehouses(frm, true);
				});
		}
		if (frm.doc.stock_entry_type == "Material Receive (WORK ORDER)") {
			frappe.db
				.get_value("Manufacturing Operation", frm.doc.manufacturing_operation, [
					"status",
					"employee",
					"department",
				])
				.then((r) => {
					if (r.message.status == "WIP") frm.set_value("employee", r.message.employee);

					if (r.message.status == "Not Started") {
						frappe.db
							.get_value(
								"Warehouse",
								{
									department: r.message.department,
									warehouse_type: "Manufacturing",
								},
								"name"
							)
							.then((k) => {
								frm.set_value("from_warehouse", k.message.name);
							});
					}

					if (frm.doc.stock_entry_type) {
						frm.set_df_property("to_employee", "hidden", 1);
						frm.set_df_property("employee", "read_only", 1);

						if (frm.doc.department) {
							frm.set_df_property("department", "read_only", 1);
						}
					} else {
						frm.set_df_property("to_employee", "hidden", 0);
					}
					frm.set_value("to_department", r.message.department);
					frm.set_value("department", r.message.department);
				});
		}
	},
	custom_get_pmo(frm) {
		let type_list = [];

		if (frm.doc.stock_entry_type == "Work Order for Customer Approval Issue") {
			type_list = ["Issue", "Receive"];
		} else if (frm.doc.stock_entry_type == "Work Order for Customer Approval Receive") {
			type_list = ["Issue", "", null];
		}

		erpnext.utils.map_current_doc({
			method: "jewellery_erpnext.jewellery_erpnext.doctype.parent_manufacturing_order.doc_events.finding_mwo.get_items_for_pmo",
			source_doctype: "Parent Manufacturing Order",
			target: frm,
			setters: {
				customer: frm.doc.customer || undefined,
			},
			get_query_filters: {
				docstatus: 1,
				sent_for_customer_approval: 1,
				customer_status: ["NOT IN", type_list],
			},
		});
		refresh_field("items");
		// frappe.db.get_value("Parent Manufacturing Order", source_name, "customer_status", "Issue")
	},
});

frappe.ui.form.on("Stock Entry Detail", {
	form_render(frm, cdt, cdn) {
		// The "Editing Row" dialog builds its own field widgets, so the grid-level read-only
		// set in apply_wo_transfer_warehouses does not reach them; lock them here.
		if (
			frm.doc.stock_entry_type == "Material Transfer (WORK ORDER)" &&
			frm.doc.docstatus == 0 &&
			!cint(frm.doc.auto_created) &&
			window.__wo_transfer_lock !== false
		) {
			const gr = frm.fields_dict.items.grid.grid_rows_by_docname[cdn];
			if (gr) ["s_warehouse", "t_warehouse"].forEach((f) => gr.toggle_editable(f, false));
		}
	},
	item_code: function (frm, cdt, cdn) {
		let child = locals[cdt][cdn];
		frappe.db.get_value("Item", child.item_code, "item_group", function (r) {
			if (r.item_group == "Metal - V") {
				child.pcs = 1;
			}
		});
	},
	batch_no: function (frm, cdt, cdn) {
		let d = locals[cdt][cdn];
		if (d.batch_no) {
			frappe.db.get_value("Batch", d.batch_no, "custom_inventory_type", function (r) {
				frappe.model.set_value(cdt, cdn, "inventory_type", r.custom_inventory_type);
			});
			frappe.db.get_value("Batch", d.batch_no, "custom_customer", function (r) {
				frappe.model.set_value(cdt, cdn, "customer", r.custom_customer);
			});
		}
	},
	qty: function (frm, cdt, cdn) {
		var row = locals[cdt][cdn];
		let item_list = [];

		if (row.serial_no && typeof row.serial_no === "string") {
			item_list.push(...row.serial_no.split("\n"));
		}
		if (row.serial_no && item_list.length != row.qty) {
			disableSaveButton();
			frappe.throw(__("Error there are more items in serial no please remove Items"));
		}
	},
	serial_no: function (frm, cdt, cdn) {
		var row = locals[cdt][cdn];
		let serial_item = [];

		if (row.serial_no) {
			frappe.db.get_value("Serial No", row.serial_no, ["custom_gross_wt"]).then((r) => {
				frappe.model.set_value(cdt, cdn, "gross_weight", r.message.custom_gross_wt);
			});
		}

		// Jwelex tags mirror the row's Serial Nos, one per line. Resolved server-side
		// so the form shows exactly what before_validate will store.
		if (row.serial_no) {
			frappe.call({
				method: "jewellery_erpnext.jewellery_erpnext.customization.stock_entry.doc_events.se_utils.get_jwelex_tag_no",
				args: { serial_no: row.serial_no },
				callback: function (r) {
					frappe.model.set_value(cdt, cdn, "custom_jwelex_tag_no", r.message || "");
				},
			});
		} else {
			frappe.model.set_value(cdt, cdn, "custom_jwelex_tag_no", "");
		}

		if (row.serial_no && typeof row.serial_no === "string" && row.serial_no != "") {
			disableSaveButton();
			serial_item.push(...row.serial_no.split("\n"));
		}
		frappe.call({
			method: "jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry.validation_of_serial_item",
			args: {
				issue_doc: frm.doc.name,
			},
			callback: function (response) {
				var serial_item_list = response.message;
				if (serial_item.length > row.qty) {
					disableSaveButton();
					frappe.throw(__("Error: Please remove serial no"));
				} else if (serial_item.length < row.qty) {
					disableSaveButton();
					frappe.throw(__("Error: There are less serial no. Please add"));
				} else {
					for (let i = 0; i <= serial_item.length; i++) {
						if (serial_item[i] != serial_item_list[row.item_code][i]) {
							disableSaveButton();
							frappe.throw(__("Error: Serial number is  not present"));
							return;
						}
					}
					frm.refresh();
				}
			},
		});
	},
	edit_bom: function (frm, cdt, cdn) {
		let row = locals[cdt][cdn];

		if (frm.doc.__islocal) {
			frappe.throw(__("Please save document to edit the BOM."));
		}

		let serial_no = ((row.serial_no || "") + "").split("\n")[0].trim();
		if (!serial_no) {
			frappe.msgprint(__("Row #{0} has no Serial No, so it has no BOM to edit.", [row.idx]));
			return;
		}

		frappe.db.get_value("Serial No", serial_no, "custom_bom_no").then((r) => {
			let bom = r.message && r.message.custom_bom_no;
			if (!bom) {
				frappe.msgprint(__("Serial No {0} has no linked BOM.", [serial_no]));
				return;
			}
			open_stock_entry_edit_bom_dialog(frm, serial_no, bom);
		});
	},
	items_add: function (frm, cdt, cdn) {
		var row = locals[cdt][cdn];
		apply_wo_transfer_warehouses(frm);
		row.from_job_card = frm.doc.from_job_card;
		row.to_job_card = frm.doc.to_job_card;
		row.inventory_type = frm.doc.inventory_type;
		row.customer = frm.doc._customer;
		row.branch = frm.doc.branch;
		row.department = frm.doc.department;
		row.to_department = frm.doc.to_department;
		row.main_slip = frm.doc.main_slip;
		row.to_main_slip = frm.doc.to_main_slip;
		row.employee = frm.doc.employee;
		row.to_employee = frm.doc.to_employee;
		row.subcontractor = frm.doc.subcontractor;
		row.to_subcontractor = frm.doc.to_subcontractor;
		row.project = frm.doc.project;
		row.manufacturing_operation = frm.doc.manufacturing_operation;
		refresh_field("items");

		if (frm.doc.stock_entry_type == "Material Issue - Sales Person") {
			frappe.db.get_value(
				"Sales Person",
				frm.doc.custom_sales_person,
				"custom_warehouse",
				function (data) {
					var custom_warehouse = data.custom_warehouse;
					row.t_warehouse = custom_warehouse;
					frm.refresh_field("items");
				}
			);
		}
	},
});

// -- Edit BOM (Stock Entry Detail) -------------------------------------------
// Mirrors Sales Order Item's "Edit BOM" button/dialog (public/js/doctype_js/
// sales_order.js), adapted for Stock Entry:
//  - Stock Entry Detail has no field like Sales Order Item's own `bom` Link (its
//    core `bom_no` is unused by this app -- confirmed 0% populated on live data),
//    so the target BOM is resolved via row.serial_no -> Serial No.custom_bom_no
//    (see the `edit_bom` handler above), same lookup
//    doc_events/sales_order.py::create_serial_no_bom already uses.
//  - Sales Order's dialog re-derives several display columns (actual_rate,
//    customer_metal_purity, difference) from the *customer's* metal purity and
//    the Sales Order's own gold_rate_with_gst -- neither concept applies to a
//    Stock Entry row. This version reads those columns directly off the BOM's
//    own stored child-row values instead (BOM Metal/Diamond/Gemstone/Finding
//    Detail already carry rate/amount/difference/customer_metal_purity), so no
//    customer/gold-rate context is needed and no async per-row recompute runs.
let open_stock_entry_edit_bom_dialog = (frm, serial_no, bom) => {
	const metal_fields = [
		{ fieldtype: "Data", fieldname: "docname", read_only: 1, hidden: 1 },
		{
			fieldtype: "Link",
			fieldname: "metal_type",
			label: __("Metal Type"),
			read_only: 1,
			columns: 1,
			in_list_view: 1,
			options: "Attribute Value",
		},
		{
			fieldtype: "Link",
			fieldname: "metal_touch",
			label: __("Metal Touch"),
			read_only: 1,
			columns: 1,
			options: "Attribute Value",
		},
		{
			fieldtype: "Link",
			fieldname: "metal_purity",
			label: __("Metal Purity"),
			read_only: 1,
			columns: 1,
			options: "Attribute Value",
		},
		{
			fieldtype: "Link",
			fieldname: "customer_metal_purity",
			label: __("Customer Metal Purity"),
			read_only: 1,
			columns: 1,
			in_list_view: 1,
			options: "Attribute Value",
		},
		{
			fieldtype: "Link",
			fieldname: "metal_colour",
			label: __("Metal Colour"),
			read_only: 1,
			columns: 1,
			options: "Attribute Value",
		},
		{ fieldtype: "Column Break", fieldname: "clb1" },
		{
			fieldtype: "Float",
			fieldname: "quantity",
			label: __("Weight In Gms"),
			read_only: 1,
			columns: 1,
			in_list_view: 1,
		},
		{
			fieldtype: "Float",
			fieldname: "quantity_3",
			label: __("Weight In Gms(2 digits)"),
			read_only: 1,
			columns: 1,
		},
		{
			fieldtype: "Currency",
			fieldname: "rate",
			label: __("Gold Rate"),
			columns: 1,
			in_list_view: 1,
		},
		{
			fieldtype: "Currency",
			fieldname: "amount",
			label: __("Gold Amount"),
			read_only: 1,
			columns: 1,
			in_list_view: 1,
		},
		{ fieldtype: "Column Break", fieldname: "clb2" },
		{
			fieldtype: "Currency",
			fieldname: "making_rate",
			label: __("Making Rate"),
			columns: 1,
			in_list_view: 1,
		},
		{
			fieldtype: "Currency",
			fieldname: "making_amount",
			label: __("Making Amount"),
			read_only: 1,
			columns: 1,
			in_list_view: 1,
		},
		{
			fieldtype: "Currency",
			fieldname: "wastage_rate",
			label: __("Wastage Rate"),
			columns: 1,
			in_list_view: 1,
		},
		{
			fieldtype: "Currency",
			fieldname: "wastage_amount",
			label: __("Wastage Amount"),
			columns: 1,
			read_only: 1,
			in_list_view: 1,
		},
		{
			fieldtype: "Currency",
			fieldname: "difference",
			label: __("Difference(Based on Metal Purity)"),
			columns: 1,
			read_only: 1,
		},
		{
			fieldtype: "Float",
			fieldname: "difference_qty",
			label: __("Difference(Based on Roundoff)"),
			read_only: 1,
		},
		{
			fieldtype: "Check",
			fieldname: "is_customer_item",
			label: __("Is Customer Item"),
			columns: 1,
			read_only: 1,
			in_list_view: 1,
		},
	];

	const diamond_fields = [
		{ fieldtype: "Data", fieldname: "docname", read_only: 1, hidden: 1 },
		{
			fieldtype: "Link",
			fieldname: "diamond_type",
			label: __("Diamond Type"),
			columns: 1,
			read_only: 1,
			in_list_view: 1,
			options: "Attribute Value",
		},
		{
			fieldtype: "Link",
			fieldname: "stone_shape",
			label: __("Stone Shape"),
			columns: 1,
			read_only: 1,
			in_list_view: 1,
			options: "Attribute Value",
		},
		{
			fieldtype: "Data",
			fieldname: "diamond_cut",
			label: __("Diamond Cut"),
			columns: 1,
			read_only: 1,
		},
		{
			fieldtype: "Link",
			fieldname: "quality",
			label: __("Diamond Quality"),
			columns: 1,
			read_only: 1,
			in_list_view: 1,
			options: "Attribute Value",
		},
		{
			fieldtype: "Currency",
			fieldname: "handling_rate",
			label: __("Diamond Handling Rate"),
			columns: 1,
			read_only: 1,
			in_list_view: 1,
		},
		{ fieldtype: "Column Break", fieldname: "clb1" },
		{
			fieldtype: "Link",
			fieldname: "sub_setting_type",
			label: __("Sub Setting Type"),
			columns: 1,
			read_only: 1,
			options: "Attribute Value",
		},
		{
			fieldtype: "Int",
			fieldname: "pcs",
			label: __("Pcs"),
			columns: 1,
			read_only: 1,
			in_list_view: 1,
		},
		{
			fieldtype: "Float",
			fieldname: "quantity",
			label: __("Weight In Cts"),
			columns: 1,
			read_only: 1,
			in_list_view: 1,
		},
		{
			fieldtype: "Float",
			fieldname: "quantity_3",
			label: __("Weight In Cts(2 digits)"),
			columns: 1,
			read_only: 1,
		},
		{
			fieldtype: "Currency",
			fieldname: "total_diamond_rate",
			columns: 1,
			label: __("Total Diamond Rate"),
			in_list_view: 1,
		},
		{
			fieldtype: "Currency",
			fieldname: "diamond_rate_for_specified_quantity",
			columns: 1,
			label: __("Amount"),
			read_only: 1,
			in_list_view: 1,
		},
		{
			fieldtype: "Float",
			fieldname: "difference",
			label: __("Difference"),
			read_only: 1,
		},
		{
			fieldtype: "Check",
			fieldname: "is_customer_item",
			label: __("Is Customer Item"),
			columns: 1,
			read_only: 1,
			in_list_view: 1,
		},
	];

	const gemstone_fields = [
		{ fieldtype: "Data", fieldname: "docname", read_only: 1, hidden: 1 },
		{
			fieldtype: "Link",
			fieldname: "gemstone_type",
			label: __("Gemstone Type"),
			columns: 1,
			read_only: 1,
			in_list_view: 1,
			options: "Attribute Value",
		},
		{
			fieldtype: "Link",
			fieldname: "cut_or_cab",
			label: __("Cut And Cab"),
			columns: 1,
			read_only: 1,
			in_list_view: 1,
			options: "Attribute Value",
		},
		{
			fieldtype: "Link",
			fieldname: "stone_shape",
			label: __("Stone Shape"),
			columns: 1,
			read_only: 1,
			in_list_view: 1,
			options: "Attribute Value",
		},
		{ fieldtype: "Column Break", fieldname: "clb1" },
		{
			fieldtype: "Link",
			fieldname: "gemstone_quality",
			label: __("Gemstone Quality"),
			read_only: 1,
			columns: 1,
			in_list_view: 1,
			options: "Attribute Value",
		},
		{
			fieldtype: "Link",
			fieldname: "gemstone_size",
			label: __("Gemstone Size"),
			columns: 1,
			read_only: 1,
			in_list_view: 1,
			options: "Attribute Value",
		},
		{
			fieldtype: "Link",
			fieldname: "sub_setting_type",
			label: __("Sub Setting Type"),
			columns: 1,
			read_only: 1,
			in_list_view: 1,
			options: "Attribute Value",
		},
		{ fieldtype: "Column Break", fieldname: "clb2" },
		{
			fieldtype: "Int",
			fieldname: "pcs",
			label: __("Pcs"),
			columns: 1,
			read_only: 1,
			in_list_view: 1,
		},
		{
			fieldtype: "Float",
			fieldname: "quantity",
			label: __("Weight In Cts"),
			columns: 1,
			read_only: 1,
			in_list_view: 1,
		},
		{
			fieldtype: "Float",
			fieldname: "quantity_3",
			label: __("Weight In Cts(2 digits)"),
			columns: 1,
			read_only: 1,
		},
		{
			fieldtype: "Currency",
			fieldname: "total_gemstone_rate",
			columns: 1,
			label: __("Total Gemstone Rate"),
			in_list_view: 1,
		},
		{
			fieldtype: "Currency",
			fieldname: "gemstone_rate_for_specified_quantity",
			columns: 1,
			label: __("Amount"),
			read_only: 1,
			in_list_view: 1,
		},
		{
			fieldtype: "Float",
			fieldname: "difference",
			label: __("Difference"),
			read_only: 1,
		},
		{
			fieldtype: "Check",
			fieldname: "is_customer_item",
			label: __("Is Customer Item"),
			columns: 1,
			read_only: 1,
			in_list_view: 1,
		},
	];

	const finding_fields = [
		{ fieldtype: "Data", fieldname: "docname", read_only: 1, hidden: 1 },
		{
			fieldtype: "Link",
			fieldname: "metal_type",
			columns: 1,
			label: __("Metal Type"),
			read_only: 1,
			in_list_view: 1,
			options: "Attribute Value",
		},
		{
			fieldtype: "Link",
			fieldname: "finding_category",
			columns: 1,
			label: __("Category"),
			read_only: 1,
			in_list_view: 1,
			options: "Attribute Value",
		},
		{
			fieldtype: "Link",
			fieldname: "finding_type",
			columns: 1,
			label: __("Type"),
			read_only: 1,
			in_list_view: 1,
			options: "Attribute Value",
		},
		{
			fieldtype: "Link",
			fieldname: "metal_touch",
			columns: 1,
			label: __("Metal Touch"),
			read_only: 1,
			options: "Attribute Value",
		},
		{
			fieldtype: "Link",
			fieldname: "metal_purity",
			columns: 1,
			label: __("Metal Purity"),
			read_only: 1,
			options: "Attribute Value",
		},
		{
			fieldtype: "Link",
			fieldname: "customer_metal_purity",
			label: __("Customer Metal Purity"),
			read_only: 1,
			columns: 1,
			in_list_view: 1,
			options: "Attribute Value",
		},
		{ fieldtype: "Column Break", fieldname: "clb1" },
		{
			fieldtype: "Link",
			fieldname: "finding_size",
			columns: 1,
			label: __("Size"),
			read_only: 1,
			in_list_view: 1,
			options: "Attribute Value",
		},
		{
			fieldtype: "Link",
			fieldname: "metal_colour",
			columns: 1,
			label: __("Metal Colour"),
			read_only: 1,
			options: "Attribute Value",
		},
		{
			fieldtype: "Float",
			fieldname: "quantity",
			columns: 1,
			label: __("Quantity"),
			read_only: 1,
			in_list_view: 1,
		},
		{
			fieldtype: "Float",
			fieldname: "quantity_3",
			columns: 1,
			label: __("Quantity(2 digits)"),
			read_only: 1,
		},
		{
			fieldtype: "Currency",
			fieldname: "rate",
			columns: 1,
			label: __("Rate"),
			in_list_view: 1,
		},
		{ fieldtype: "Column Break", fieldname: "clb2" },
		{
			fieldtype: "Currency",
			fieldname: "amount",
			columns: 1,
			label: __("Amount"),
			read_only: 1,
			in_list_view: 1,
		},
		{
			fieldtype: "Currency",
			fieldname: "making_rate",
			label: __("Making Rate"),
			columns: 1,
			in_list_view: 1,
		},
		{
			fieldtype: "Currency",
			fieldname: "making_amount",
			label: __("Making Amount"),
			read_only: 1,
			columns: 1,
			in_list_view: 1,
		},
		{
			fieldtype: "Currency",
			fieldname: "wastage_rate",
			label: __("Wastage Rate"),
			columns: 1,
			in_list_view: 1,
		},
		{
			fieldtype: "Currency",
			fieldname: "wastage_amount",
			label: __("Wastage Amount"),
			columns: 1,
			read_only: 1,
			in_list_view: 1,
		},
		{
			fieldtype: "Currency",
			fieldname: "difference",
			label: __("Difference(Based on Metal Purity)"),
			columns: 1,
			read_only: 1,
			in_list_view: 1,
		},
		{
			fieldtype: "Check",
			fieldname: "is_customer_item",
			label: __("Is Customer Item"),
			columns: 1,
			read_only: 1,
			in_list_view: 1,
		},
	];

	const other_fields = [
		{ fieldtype: "Data", fieldname: "docname", read_only: 1, hidden: 1 },
		{
			fieldtype: "Link",
			fieldname: "item_code",
			read_only: 1,
			options: "Item",
			columns: 2,
			in_list_view: 1,
		},
		{
			fieldtype: "Float",
			fieldname: "weight",
			read_only: 1,
			label: __("WT in (GMS)"),
			columns: 2,
			in_list_view: 1,
		},
		{
			fieldtype: "Float",
			fieldname: "qty",
			read_only: 1,
			label: __("Qty"),
			columns: 2,
			in_list_view: 1,
		},
		{
			fieldtype: "Link",
			fieldname: "uom",
			columns: 1,
			read_only: 1,
			label: __("UOM"),
			in_list_view: 1,
			options: "UOM",
		},
		{
			fieldtype: "Check",
			fieldname: "is_customer_item",
			label: __("Is Customer Item"),
			columns: 1,
			read_only: 1,
			in_list_view: 1,
		},
	];

	const dialog = new frappe.ui.Dialog({
		title: __("Edit BOM"),
		fields: [
			{
				fieldname: "serial_no",
				fieldtype: "Link",
				label: __("Serial No"),
				options: "Serial No",
				read_only: 1,
				default: serial_no,
			},
			{ fieldtype: "Column Break" },
			{
				fieldname: "bom",
				fieldtype: "Link",
				label: __("BOM"),
				options: "BOM",
				read_only: 1,
				default: bom,
			},
			{ fieldtype: "Section Break" },
			{
				fieldname: "metal_detail",
				fieldtype: "Table",
				label: __("Metal Detail"),
				cannot_add_rows: true,
				cannot_delete_rows: true,
				fields: metal_fields,
			},
			{
				fieldname: "finding_detail",
				fieldtype: "Table",
				label: __("Finding Detail"),
				cannot_add_rows: true,
				cannot_delete_rows: true,
				fields: finding_fields,
			},
			{
				fieldname: "diamond_detail",
				fieldtype: "Table",
				label: __("Diamond Detail"),
				cannot_add_rows: true,
				cannot_delete_rows: true,
				fields: diamond_fields,
			},
			{
				fieldname: "gemstone_detail",
				fieldtype: "Table",
				label: __("Gemstone Detail"),
				cannot_add_rows: true,
				cannot_delete_rows: true,
				fields: gemstone_fields,
			},
			{
				fieldname: "other_detail",
				fieldtype: "Table",
				label: __("Other Detail"),
				cannot_add_rows: true,
				cannot_delete_rows: true,
				fields: other_fields,
			},
			{ fieldtype: "Section Break" },
			{
				fieldname: "gross_weight",
				fieldtype: "Float",
				label: __("Gross Weight (In Gram)"),
				read_only: 1,
			},
			{ fieldname: "net_weight", fieldtype: "Float", label: __("Net Weight"), read_only: 1 },
			{ fieldtype: "Column Break" },
			{ fieldname: "metal_amount", fieldtype: "Currency", label: __("Metal Amount"), read_only: 1 },
			{ fieldname: "making_amount", fieldtype: "Currency", label: __("Making Amount"), read_only: 1 },
			{ fieldtype: "Section Break" },
			{ fieldname: "finding_weight", fieldtype: "Float", label: __("Finding Weight"), read_only: 1 },
			{ fieldname: "finding_amount", fieldtype: "Currency", label: __("Finding Amount"), read_only: 1 },
			{ fieldtype: "Column Break" },
			{
				fieldname: "other_weight",
				fieldtype: "Float",
				label: __("Other Materials Weight (in Gram)"),
				read_only: 1,
			},
			{
				fieldname: "other_material_amount",
				fieldtype: "Currency",
				label: __("Other Materials Amount"),
				read_only: 1,
			},
			{ fieldtype: "Section Break" },
			{
				fieldname: "diamond_weight",
				fieldtype: "Float",
				label: __("Diamond Weight (in carat)"),
				read_only: 1,
			},
			{ fieldname: "diamond_amount", fieldtype: "Currency", label: __("Diamond Amount"), read_only: 1 },
			{ fieldtype: "Column Break" },
			{
				fieldname: "gemstone_weight",
				fieldtype: "Float",
				label: __("Gemstone Weight (in carat)"),
				read_only: 1,
			},
			{
				fieldname: "gemstone_amount",
				fieldtype: "Currency",
				label: __("Gemstone Amount"),
				read_only: 1,
			},
			{ fieldtype: "Section Break" },
			{ fieldname: "wastage_amount", fieldtype: "Currency", label: __("Wastage Amount"), read_only: 1 },
			{ fieldtype: "Column Break" },
			{
				fieldname: "certification_amount",
				fieldtype: "Currency",
				label: __("Certification Amount"),
				read_only: 1,
			},
			{ fieldtype: "Section Break" },
			{
				fieldname: "hallmarking_amount",
				fieldtype: "Currency",
				label: __("Hallmarking Amount"),
				read_only: 1,
			},
			{ fieldtype: "Column Break" },
			{
				fieldname: "custom_duty_amount",
				fieldtype: "Currency",
				label: __("Custom Duty Amount"),
				read_only: 1,
			},
			{ fieldtype: "Column Break" },
			{ fieldname: "freight_amount", fieldtype: "Currency", label: __("Freight Amount"), read_only: 1 },
		],
		primary_action: function () {
			const metal_detail = dialog.get_values()["metal_detail"] || [];
			const diamond_detail = dialog.get_values()["diamond_detail"] || [];
			const gemstone_detail = dialog.get_values()["gemstone_detail"] || [];
			const finding_detail = dialog.get_values()["finding_detail"] || [];
			const other_detail = dialog.get_values()["other_detail"] || [];

			frappe.call({
				method: "jewellery_erpnext.jewellery_erpnext.doc_events.quotation.update_bom_detail",
				freeze: true,
				args: {
					parent_doctype: "BOM",
					parent_doctype_name: bom,
					metal_detail: metal_detail,
					diamond_detail: diamond_detail,
					gemstone_detail: gemstone_detail,
					finding_detail: finding_detail,
					other_detail: other_detail,
				},
				callback: function () {
					frm.reload_doc();
				},
			});
			dialog.hide();
		},
		primary_action_label: __("Update"),
	});

	frappe.call({
		method: "frappe.client.get",
		freeze: true,
		args: { doctype: "BOM", name: bom },
		callback(r) {
			if (r.message) {
				populate_stock_entry_bom_dialog(r.message, dialog);
			}
		},
	});

	dialog.show();
	dialog.$wrapper.find(".modal-dialog").css("max-width", "90%");
};

// Reads the BOM's own stored child-row values directly -- no customer/gold-rate
// recompute, unlike Sales Order's set_edit_bom_details (see comment above).
let populate_stock_entry_bom_dialog = (doc, dialog) => {
	dialog.fields_dict.metal_detail.df.data = (doc.metal_detail || []).map((d) => ({
		docname: d.name,
		metal_type: d.metal_type,
		metal_touch: d.metal_touch,
		metal_purity: d.metal_purity,
		customer_metal_purity: d.customer_metal_purity,
		metal_colour: d.metal_colour,
		is_customer_item: d.is_customer_item,
		quantity: d.quantity,
		quantity_3: d.quantity_3,
		rate: d.rate,
		amount: d.amount,
		making_rate: d.making_rate,
		making_amount: d.making_amount,
		wastage_rate: d.wastage_rate,
		wastage_amount: d.wastage_amount,
		difference: d.difference,
		difference_qty: d.difference_qty,
	}));
	dialog.fields_dict.metal_detail.grid.refresh();

	dialog.fields_dict.diamond_detail.df.data = (doc.diamond_detail || []).map((d) => ({
		docname: d.name,
		diamond_type: d.diamond_type,
		stone_shape: d.stone_shape,
		diamond_cut: d.diamond_cut,
		quality: d.quality,
		handling_rate: d.handling_rate,
		sub_setting_type: d.sub_setting_type,
		pcs: d.pcs,
		quantity: d.quantity,
		quantity_3: d.quantity_3,
		total_diamond_rate: d.total_diamond_rate,
		diamond_rate_for_specified_quantity: d.diamond_rate_for_specified_quantity,
		difference: d.difference,
		is_customer_item: d.is_customer_item,
	}));
	dialog.fields_dict.diamond_detail.grid.refresh();

	dialog.fields_dict.gemstone_detail.df.data = (doc.gemstone_detail || []).map((d) => ({
		docname: d.name,
		gemstone_type: d.gemstone_type,
		cut_or_cab: d.cut_or_cab,
		stone_shape: d.stone_shape,
		gemstone_quality: d.gemstone_quality,
		gemstone_size: d.gemstone_size,
		sub_setting_type: d.sub_setting_type,
		pcs: d.pcs,
		quantity: d.quantity,
		quantity_3: d.quantity_3,
		total_gemstone_rate: d.total_gemstone_rate,
		gemstone_rate_for_specified_quantity: d.gemstone_rate_for_specified_quantity,
		difference: d.difference,
		is_customer_item: d.is_customer_item,
	}));
	dialog.fields_dict.gemstone_detail.grid.refresh();

	dialog.fields_dict.finding_detail.df.data = (doc.finding_detail || []).map((d) => ({
		docname: d.name,
		metal_type: d.metal_type,
		finding_category: d.finding_category,
		finding_type: d.finding_type,
		finding_size: d.finding_size,
		metal_touch: d.metal_touch,
		metal_purity: d.metal_purity,
		customer_metal_purity: d.customer_metal_purity,
		metal_colour: d.metal_colour,
		quantity: d.quantity,
		quantity_3: d.quantity_3,
		rate: d.rate,
		amount: d.amount,
		making_rate: d.making_rate,
		making_amount: d.making_amount,
		wastage_rate: d.wastage_rate,
		wastage_amount: d.wastage_amount,
		difference: d.difference,
		is_customer_item: d.is_customer_item,
	}));
	dialog.fields_dict.finding_detail.grid.refresh();

	dialog.fields_dict.other_detail.df.data = (doc.other_detail || []).map((d) => ({
		docname: d.name,
		item_code: d.item_code,
		qty: d.qty,
		weight: d.weight,
		uom: d.uom,
	}));
	dialog.fields_dict.other_detail.grid.refresh();

	let total_wastage_amount = doc.total_wastage_amount || 0;
	for (let row of doc.finding_detail || []) {
		total_wastage_amount += row.wastage_amount || 0;
	}

	dialog.set_value("gross_weight", doc.gross_weight);
	dialog.set_value("net_weight", doc.metal_and_finding_weight || 0);
	dialog.set_value("metal_amount", doc.total_metal_amount);
	dialog.set_value("making_amount", doc.making_charge);
	dialog.set_value("finding_weight", doc.total_finding_weight_per_gram || 0);
	dialog.set_value("finding_amount", doc.finding_bom_amount);
	dialog.set_value("other_weight", doc.other_weight || 0);
	dialog.set_value("diamond_weight", doc.diamond_weight || 0);
	dialog.set_value("diamond_amount", doc.total_diamond_amount);
	dialog.set_value("gemstone_weight", doc.gemstone_weight || 0);
	dialog.set_value("gemstone_amount", doc.total_gemstone_amount);
	dialog.set_value("wastage_amount", total_wastage_amount);
	dialog.set_value("certification_amount", doc.certification_amount);
	dialog.set_value("hallmarking_amount", doc.hallmarking_amount);
	dialog.set_value("custom_duty_amount", doc.custom_duty_amount);
	dialog.set_value("freight_amount", doc.freight_amount);
};

erpnext.stock.select_batch_and_serial_no = (frm, item) => {
	let get_warehouse_type_and_name = (item) => {
		let value = "";
		if (frm.fields_dict.from_warehouse.disp_status === "Write") {
			value = cstr(item.s_warehouse) || "";
			return {
				type: "Source Warehouse",
				name: value,
			};
		} else {
			value = cstr(item.t_warehouse) || "";
			return {
				type: "Target Warehouse",
				name: value,
			};
		}
	};

	if (item && !item.has_serial_no && !item.has_batch_no) return;
	if (frm.doc.purpose === "Material Receipt") return;

	frappe.require("assets/jewellery_erpnext/js/utils/serial_no_batch_selector.js", function () {
		if (frm.batch_selector?.dialog?.display) return;
		frm.batch_selector = new erpnext.SerialNoBatchSelector({
			frm: frm,
			item: item,
			warehouse_details: get_warehouse_type_and_name(item),
		});
	});
};

erpnext.show_serial_batch_selector = function (frm, d, callback, on_close, show_dialog) {
	let warehouse, receiving_stock, existing_stock;
	if (frm.doc.is_return) {
		if (["Purchase Receipt", "Purchase Invoice"].includes(frm.doc.doctype)) {
			existing_stock = true;
			warehouse = d.warehouse;
		} else if (["Delivery Note", "Sales Invoice"].includes(frm.doc.doctype)) {
			receiving_stock = true;
		}
	} else {
		if (frm.doc.doctype == "Stock Entry") {
			if (frm.doc.purpose == "Material Receipt") {
				receiving_stock = true;
			} else {
				existing_stock = true;
				warehouse = d.s_warehouse;
			}
		} else {
			existing_stock = true;
			warehouse = d.warehouse;
		}
	}

	if (!warehouse) {
		if (receiving_stock) {
			warehouse = ["like", ""];
		} else if (existing_stock) {
			warehouse = ["!=", ""];
		}
	}

	frappe.require("assets/jewellery_erpnext/js/utils/serial_no_batch_selector.js", function () {
		new erpnext.SerialNoBatchSelector(
			{
				frm: frm,
				item: d,
				warehouse_details: {
					type: "Warehouse",
					name: warehouse,
				},
				callback: callback,
				on_close: on_close,
			},
			show_dialog
		);
	});
};

// Batch picker on the items grid. erpnext's stock_entry.js registers its batch_no query in its
// own setup, which runs before this file's, so it is wrapped rather than replaced: its filters are
// kept, and on the Stock Entry Types listed in hybrid_findings.HYBRID_FINDING_SE_TYPES the query
// goes through hybrid_findings.get_batch_no with the row's order. The server narrows the list to
// the customer's batches only for a Hybrid order's listed finding and returns erpnext's list
// unchanged for everything else.
function set_hybrid_finding_batch_query(frm) {
	const hybrid_finding_se_types = [
		"Material Transfer (DEPARTMENT)",
		"Material transfer to Reserve",
		"Material Transfer (WORK ORDER)",
	];
	const erpnext_query = frm.fields_dict.items.grid.get_field("batch_no").get_query;
	frm.set_query("batch_no", "items", function (doc, cdt, cdn) {
		const row = locals[cdt][cdn];
		const query = erpnext_query
			? erpnext_query(doc, cdt, cdn)
			: {
					query: "erpnext.controllers.queries.get_batch_no",
					filters: { item_code: row.item_code, warehouse: row.s_warehouse || row.t_warehouse },
			  };
		if (
			!hybrid_finding_se_types.includes(doc.stock_entry_type) ||
			!query ||
			query.query !== "erpnext.controllers.queries.get_batch_no"
		) {
			return query;
		}
		// Only the keys that have a value: an empty one shows up as "<key> equals empty" in the
		// link field's "Filtered by" line, and the server reads missing and empty the same.
		const context = {
			stock_entry_type: doc.stock_entry_type,
			parent_manufacturing_order: row.custom_parent_manufacturing_order,
			manufacturing_order: doc.manufacturing_order,
			manufacturing_work_order: row.custom_manufacturing_work_order || doc.manufacturing_work_order,
		};
		const filters = Object.assign({}, query.filters);
		for (const [key, value] of Object.entries(context)) {
			if (value) filters[key] = value;
		}
		return {
			query: "jewellery_erpnext.customer_subcontracting.hybrid_findings.get_batch_no",
			filters: filters,
		};
	});
}

// The item query for the configured Customer Gold receipt, or null for any other Stock Entry Type.
// frm._cg_receipt_type is fetched in setup and is null while the Customer Gold flow is off.
function customer_goods_item_query(frm) {
	if (!frm.doc.stock_entry_type || frm.doc.stock_entry_type !== frm._cg_receipt_type) {
		return null;
	}
	return erpnext.queries.item({
		is_stock_item: 1,
		has_batch_no: 1,
		custom_inventory_type_can_be_customer_goods: 1,
	});
}

function return_receipt_button_click(frm) {
	frappe.call({
		method: "jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry.create_material_receipt_for_sales_person",
		args: {
			source_name: frm.doc.name,
		},
		callback: function (response) {
			frappe.set_route("Form", "Stock Entry", response.message.name);
		},
	});
}
function disableSaveButton() {
	var saveButton = $(".btn.btn-primary.btn-sm.primary-action");
	saveButton.prop("disabled", true);
}

function set_html(frm) {
	var template = `
		<table class="table table-bordered table-hover" width="100%" style="border: 1px solid #d1d8dd;">
			<thead>
				<tr style = "text-align:center">
					<th style="border: 1px solid #d1d8dd; font-size: 11px;">Item Code</th>
					<th style="border: 1px solid #d1d8dd; font-size: 11px;">Qty</th>
					<th style="border: 1px solid #d1d8dd; font-size: 11px;">PCs</th>
				</tr>
			</thead>
			<tbody>
			{% for item in data %}
				<tr>
					<td style="border: 1px solid #d1d8dd; font-size: 11px;padding:0.25rem">{{ item.item_code }}</td>
					<td style="text-align:center;border: 1px solid #d1d8dd; font-size: 11px;padding:0.25rem">{{ item.qty }}</td>
					<td style="text-align:center;border: 1px solid #d1d8dd; font-size: 11px;padding:0.25rem">{{ item.pcs }} </td>
				</tr>
			{% endfor %}
			</tbody>
		</table>`;

	frappe.call({
		method: "jewellery_erpnext.jewellery_erpnext.customization.stock_entry.stock_entry.get_html_data",
		args: {
			doc: frm.doc,
		},
		callback: function (r) {
			if (r.message) {
				frm.get_field("custom_item_wise_data").$wrapper.html(
					frappe.render_template(template, { data: r.message })
				);
			}
		},
	});
}

// Customer Gold return preview. Reads only: what this receipt can still give back, where its
// metal is now (including converted descendants), and which route applies -- Direct Issue,
// a Material Request to bring it back to custody, or Settle to convert it first.
function show_customer_gold_return_preview(frm, receipt_row, qty) {
	frappe.call({
		method: "jewellery_erpnext.customer_subcontracting.customer_gold_return.get_customer_gold_return_preview",
		args: { receipt: frm.doc.name, receipt_row: receipt_row || null, qty: qty || null },
		freeze: true,
		callback: function (r) {
			const rows = (r.message && r.message.rows) || [];
			if (!rows.length) {
				// The flow is off, or the receipt predates the custody ledger: nothing to preview
				// and nothing to enforce, so the Issue opens exactly as it always did.
				open_customer_goods_issue(frm);
				return;
			}
			const row =
				rows.find((x) => x.receipt_row === receipt_row) ||
				rows.find((x) => x.remaining > 0) ||
				rows[0];
			const dialog = new frappe.ui.Dialog({
				title: __("Return Customer Gold"),
				size: "extra-large",
				fields: [
					{
						fieldname: "receipt_row",
						label: __("Receipt Row"),
						fieldtype: "Select",
						options: rows.map((x) => x.receipt_row),
						default: row.receipt_row,
						onchange: function () {
							const chosen = dialog.get_value("receipt_row");
							if (chosen && chosen !== row.receipt_row) {
								dialog.hide();
								show_customer_gold_return_preview(frm, chosen);
							}
						},
					},
					{
						fieldname: "qty",
						label: __("Quantity to Return ({0})", [row.item_code]),
						fieldtype: "Float",
						default: row.requested,
					},
					{ fieldname: "preview", fieldtype: "HTML" },
				],
				primary_action_label: __("Create Issue"),
				primary_action: function (values) {
					// What is free in the receipt's custody warehouse can go out now, whatever the
					// route for the rest; anything beyond it comes back first (Material Request / Settle).
					if (!(flt(values.qty) > 0) || flt(values.qty) > flt(row.direct_available) + 0.0005) {
						frappe.msgprint(
							__("Only {0} can be issued directly from {1}. Route for the rest: {2}. {3}", [
								format_number(row.direct_available, null, 3),
								row.custody_warehouse,
								row.route,
								row.limiting_factor || "",
							])
						);
						return;
					}
					dialog.hide();
					open_customer_goods_issue(frm, { qty: values.qty, receipt_row: values.receipt_row });
				},
				secondary_action_label: __("Create Material Request"),
				secondary_action: function () {
					dialog.hide();
					make_customer_gold_return_mr(frm, row, dialog.get_value("qty"));
				},
			});
			dialog.fields_dict.preview.$wrapper.html(render_customer_gold_preview(row));
			dialog.show();
		},
	});
}

function render_customer_gold_preview(row) {
	const esc = frappe.utils.escape_html;
	const lines = row.holdings
		.map(
			(h) => `<tr>
				<td>${esc(h.batch_no)}</td><td>${esc(h.item_code || "")}</td>
				<td>${esc(h.warehouse)}</td><td>${esc(h.stage)}</td>
				<td class="text-right">${format_number(h.qty, null, 3)}</td>
				<td class="text-right">${format_number(h.free_qty, null, 3)}</td>
				<td class="text-right">${format_number(h.receipt_equivalent, null, 3)}</td>
				<td class="text-right">${format_number(h.free_receipt_qty, null, 3)}</td>
			</tr>`
		)
		.join("");
	return `<p>${__("Received")}: <b>${format_number(row.received, null, 3)}</b> &middot;
			${__("Still to return")}: <b>${format_number(row.remaining, null, 3)}</b> &middot;
			${__("Can issue now")}: <b>${format_number(row.direct_available, null, 3)}</b> &middot;
			${__("Route")}: <b>${esc(row.route)}</b></p>
		${row.limiting_factor ? `<p class="text-muted">${esc(row.limiting_factor)}</p>` : ""}
		<table class="table table-bordered table-condensed">
			<thead><tr>
				<th>${__("Batch")}</th><th>${__("Item")}</th><th>${__("Warehouse")}</th>
				<th>${__("Stage")}</th><th>${__("Holding")}</th><th>${__("Free")}</th>
				<th>${__("Receipt-item equivalent")}</th><th>${__("Free for this receipt")}</th>
			</tr></thead>
			<tbody>${lines || `<tr><td colspan="8">${__("No traced holdings")}</td></tr>`}</tbody>
		</table>`;
}

function open_customer_goods_issue(frm, args) {
	frappe.model.open_mapped_doc({
		method: "jewellery_erpnext.jewellery_erpnext.doc_events.stock_entry.make_stock_in_entry",
		frm: frm,
		args: args || {},
	});
}

function make_customer_gold_return_mr(frm, row, qty) {
	// Bring the metal back to the receipt's custody warehouse. Only unused raw metal is asked for
	// (RM, transit, department WIP -- never finished pieces or scrap), and only THIS receipt's
	// free share of it. Same-item holdings are requested as they are; another purity is requested
	// as the receipt's item into the receipt's own batch, for the request's Settle action to convert.
	const returnable = ["RM", "Transit", "WIP"];
	frappe.model.with_doctype("Material Request", function () {
		const mr = frappe.model.get_new_doc("Material Request");
		mr.company = frm.doc.company;
		mr.material_request_type = "Material Transfer";
		mr.inventory_type = "Customer Goods";
		mr._customer = frm.doc._customer;
		const receipt_row = (frm.doc.items || []).find((d) => d.name === row.receipt_row) || {};
		let needed = Math.max(flt(qty) || flt(row.remaining), 0) - flt(row.direct_available);
		const away = row.holdings.filter(
			(h) =>
				returnable.includes(h.stage) &&
				h.free_receipt_qty > 0 &&
				!(h.batch_no === row.batch_no && h.warehouse === row.custody_warehouse)
		);
		away.sort((a, b) => (b.same_item ? 1 : 0) - (a.same_item ? 1 : 0));
		away.forEach((h) => {
			if (needed <= 0) return;
			const take = Math.min(needed, h.free_receipt_qty);
			const item = frappe.model.add_child(mr, "items");
			item.item_code = row.item_code;
			item.qty = take;
			item.uom = receipt_row.stock_uom || receipt_row.uom;
			item.stock_uom = receipt_row.stock_uom || receipt_row.uom;
			item.conversion_factor = 1;
			item.from_warehouse = h.warehouse;
			item.warehouse = row.custody_warehouse;
			item.batch_no = h.same_item ? h.batch_no : row.batch_no;
			item.schedule_date = frappe.datetime.nowdate();
			needed -= take;
		});
		frappe.set_route("Form", "Material Request", mr.name);
	});
}

// Manual Material Transfer (WORK ORDER): source = the user's department Raw Material warehouse,
// target by the operation's status (Not Started -> department WO warehouse, WIP -> the employee's).
// Both header and item-row warehouses are filled and locked; the server re-checks on save/submit
// (doc_events/wo_transfer_warehouse.py).
function apply_wo_transfer_warehouses(frm, force) {
	const locked =
		frm.doc.stock_entry_type == "Material Transfer (WORK ORDER)" &&
		frm.doc.docstatus == 0 &&
		!cint(frm.doc.auto_created);
	const grid = frm.fields_dict.items && frm.fields_dict.items.grid;
	// Other entry types keep their own read-only handling; only this type is touched here.
	const set_lock = (on) => {
		["from_warehouse", "to_warehouse"].forEach((f) => frm.set_df_property(f, "read_only", on ? 1 : 0));
		if (grid) {
			["s_warehouse", "t_warehouse"].forEach((f) =>
				grid.update_docfield_property(f, "read_only", on ? 1 : 0)
			);
		}
	};
	if (!locked) {
		if (frm.doc.stock_entry_type == "Material Transfer (WORK ORDER)") set_lock(false);
		return;
	}
	// Lock straight away (and on every re-render, e.g. browser back/forward) unless an earlier
	// reply showed this user has no Employee/department; the reply below confirms or unlocks.
	set_lock(window.__wo_transfer_lock !== false);
	// erpnext's toggle_related_fields (run on refresh / type change) re-enables from/to warehouse
	// after this handler, which is why a form re-opened with Back/Next came up editable. Re-assert.
	[300, 1000, 2500].forEach((ms) =>
		setTimeout(() => {
			if (
				frm.doc &&
				frm.doc.stock_entry_type == "Material Transfer (WORK ORDER)" &&
				frm.doc.docstatus == 0 &&
				!cint(frm.doc.auto_created) &&
				window.__wo_transfer_lock !== false
			)
				set_lock(true);
		}, ms)
	);
	// Only a new entry, a blank field, or an operation just chosen (force) is written. Opening an
	// already-saved draft must not re-home it to the viewer's department.
	const write = (cur) => force || !cur;
	frappe.call({
		method: "jewellery_erpnext.jewellery_erpnext.doc_events.wo_transfer_warehouse.get_transfer_warehouses",
		args: { manufacturing_operation: frm.doc.manufacturing_operation || null },
		callback(r) {
			const w = r.message || {};
			// Users with no Employee/department get no values; leave the fields editable for them.
			// System Managers get suggested values but keep editable fields.
			window.__wo_transfer_lock = !!w.source && !w.editable;
			set_lock(window.__wo_transfer_lock);
			if (w.source) {
				if (write(frm.doc.from_warehouse) && frm.doc.from_warehouse != w.source)
					frm.set_value("from_warehouse", w.source);
				(frm.doc.items || []).forEach((row) => {
					if (write(row.s_warehouse) && row.s_warehouse != w.source)
						frappe.model.set_value(row.doctype, row.name, "s_warehouse", w.source);
				});
			}
			if (w.target) {
				if (write(frm.doc.to_warehouse) && frm.doc.to_warehouse != w.target)
					frm.set_value("to_warehouse", w.target);
				(frm.doc.items || []).forEach((row) => {
					if (
						!row.manufacturing_operation ||
						row.manufacturing_operation == frm.doc.manufacturing_operation
					) {
						if (write(row.t_warehouse) && row.t_warehouse != w.target)
							frappe.model.set_value(row.doctype, row.name, "t_warehouse", w.target);
					}
				});
			}
		},
	});
}

// Process control (manufacturing cells). For a job in a department that uses process control,
// pre-fill Department Process with the user's default process there and offer only processes
// the user may work in. Convenience only: the server checks the job's process and the user's
// access again (process_enforcement.check_stock_entry), and stamps the process when left empty.
frappe.ui.form.on("Stock Entry", {
	setup(frm) {
		frm.set_query("custom_department_process", function () {
			const pc = frm.__process_control;
			return {
				filters: [["Department Process", "name", "in", (pc && pc.allowed) || []]],
			};
		});
	},
	manufacturing_operation(frm) {
		load_stock_entry_process_control(frm);
	},
});

function load_stock_entry_process_control(frm) {
	frm.__process_control = null;
	if (!frm.fields_dict.custom_department_process || !frm.doc.manufacturing_operation) return;
	frappe.db
		.get_value("Manufacturing Operation", frm.doc.manufacturing_operation, "department")
		.then((r) => {
			const department = r.message && r.message.department;
			if (!department) return;
			return frappe
				.xcall("jewellery_erpnext.jewellery_erpnext.doc_events.process_enforcement.my_processes", {
					department: department,
				})
				.then((pc) => {
					frm.__process_control = pc;
					if (pc.controlled && !frm.doc.custom_department_process && pc.default) {
						frm.set_value("custom_department_process", pc.default);
					}
				});
		});
}

// Live progress for a large Stock Entry submit (MAT-STE-130230, 21 Dec 2026). The server
// (doc_events/stock_entry_submit_feedback.py) sends "stock_entry_submit_progress" while it
// builds bundles and ledger rows. The desk's frozen "Submitting" screen sits above dialogs,
// so the text is written into that screen instead of a progress dialog. Bound once per page.
if (!frappe._jewellery_se_submit_progress_bound) {
	frappe._jewellery_se_submit_progress_bound = true;
	frappe.realtime.on("stock_entry_submit_progress", (data) => {
		if (!data || !data.message) return;
		const frm = window.cur_frm;
		if (!frm || frm.doctype !== "Stock Entry" || frm.doc.name !== data.name) return;
		const $lead = $("#freeze .freeze-message .lead");
		if (!$lead.length) return;
		const percent = cint(data.percent);
		$lead.text(percent ? `${data.message} (${percent}%)` : data.message);
	});
}
