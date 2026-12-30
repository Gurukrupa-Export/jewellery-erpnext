frappe.ui.form.on("Sales Order", {
	gold_rate_with_gst: function (frm) {
		if (frm.doc.gold_rate_with_gst) {
			let gold_rate = flt(frm.doc.gold_rate_with_gst / 1.03, 3);
			if (gold_rate != flt(frm.doc.gold_rate, 3)) {
				frappe.model.set_value(frm.doc.doctype, frm.doc.name, "gold_rate", gold_rate);
			}
		}
	},
	gold_rate: function (frm) {
		if (frm.doc.gold_rate) {
			let gold_rate_with_gst = flt(frm.doc.gold_rate * 1.03, 3);
			if (gold_rate_with_gst != flt(frm.doc.gold_rate_with_gst, 3)) {
				frappe.model.set_value(
					frm.doc.doctype,
					frm.doc.name,
					"gold_rate_with_gst",
					gold_rate_with_gst
				);
			}
		}
	},
	refresh: function (frm) {
		toggle_outwork_customer_columns(frm);
		patch_barcode_scanner_for_serial_no_rows(frm);
		patch_items_grid_for_serial_upload(frm);
		patch_serial_no_item_trigger(frm);
		listen_for_background_bom_job(frm);
		if (is_bom_job_pending(frm)) {
			frm.disable_save();
			frm.set_intro(
				__(
					"BOMs and rates are being created in the background. This form will refresh when they are ready."
				),
				"blue"
			);
		}
		if (frm.is_new() && (!frm.doc.sales_type || !frm.doc.custom_flow_type)) {
			let quotation = (frm.doc.items || []).map((d) => d.prevdoc_docname).filter(Boolean)[0];
			if (quotation) {
				frappe.db.get_value(
					"Quotation",
					quotation,
					["custom_sales_type", "custom_flow_type"],
					(r) => {
						if (!r) return;
						if (!frm.doc.sales_type && r.custom_sales_type) {
							frm.set_value("sales_type", r.custom_sales_type);
						}
						// Flow Type normally arrives with the mapper (same fieldname on both
						// doctypes); this only covers a form opened before that landed.
						if (!frm.doc.custom_flow_type && r.custom_flow_type) {
							frm.set_value("custom_flow_type", r.custom_flow_type);
						}
					}
				);
			} else if (frm.doc.customer && !frm.doc.sales_type) {
				get_sales_type(frm);
			}
		}
		frm.add_custom_button(
			__("Customer Approval"),
			function () {
				var customer_approval_dialoge = new frappe.ui.form.MultiSelectDialog({
					doctype: "Customer Approval",
					target: frm,
					setters: [
						{
							label: "date",
							fieldname: "date",
							fieldtype: "Date",
						},
					],
					add_filters_group: 1,
					get_query() {
						return {
							query: "jewellery_erpnext.jewellery_erpnext.doc_events.sales_order.customer_approval_filter",
						};
					},

					action(selections) {
						if (selections.length !== 1) {
							frappe.throw(__("Please select exactly one option."));
							return;
						}
						frappe.call({
							method: "jewellery_erpnext.jewellery_erpnext.doc_events.sales_order.get_customer_approval_data",
							args: {
								customer_approval_data: selections[0],
							},

							callback: (response) => {
								frm.set_value("company", response.message["company"]);
								frm.set_value("order_type", response.message["order_type"]);
								frm.set_value("customer", response.message["customer"]);
								frm.set_value("set_warehouse", response.message["set_warehouse"]);

								frm.clear_table("items");

								for (let items_row of response.message.items) {
									var child_row = frm.add_child("items");
									child_row.item_code = items_row["item_code"];
									child_row.item_name = items_row["item_name"];
									child_row.delivery_date = items_row["delivery_date"];
									child_row.description = items_row["description"];
									child_row.uom = items_row["uom"];
									child_row.conversion_factor = items_row["uom_conversion_factor"];
									child_row.qty = items_row["quantity"];
									child_row.amount = items_row["amount"];
									child_row.serial_no = items_row["serial_no"];
									child_row.bom = items_row["bom_number"];
									child_row.custom_customer_approval = items_row["parent"];
									child_row.custom_customer_approval_item = items_row["name"];
								}
								for (let sales_person_row of response.message.sales_person_child) {
									child_row = frm.add_child("custom_sales_teams");
									child_row.sales_person = sales_person_row["sales_person"];
								}

								customer_approval_dialoge.dialog.hide();
							},
						});
					},
				});
			},
			__("Get Items From")
		);
		//////////////////////////////////////////////////////////////////////////////

		frm.add_custom_button(
			__("Sales Order"),
			function () {
				let dialog = new frappe.ui.form.MultiSelectDialog({
					doctype: "Sales Order",
					target: frm,
					setters: [
						{
							label: "Customer",
							fieldname: "customer",
							fieldtype: "Link",
							options: "Customer",
							// reqd: 1,
							// default: frm.doc.customer || undefined
						},
					],
					add_filters_group: 1,
					get_query() {
						return {
							filters: {
								docstatus: 1,
								status: ["in", ["To Deliver", "To Deliver and Bill"]],
							},
						};
					},
					action(selections) {
						if (!selections || selections.length === 0) return;

						frappe.call({
							method: "jewellery_erpnext.jewellery_erpnext.doc_events.sales_order.make_sales_order_batch",
							args: {
								sales_orders: selections,
								target_doc: frm.doc,
							},

							callback: function (r) {
								if (r.message) {
									frappe.model.sync(r.message);
									frm.refresh();
								}
							},
						});

						dialog.dialog.hide();
					},
				});
			},
			__("Get Sales Order")
		);

		////////////////////////////////////////////////////////////////////////////

		frm.set_df_property("order_type", "options", [
			"",
			"Sales",
			"Maintenance",
			"Shopping Cart",
			"Stock Order",
			"Repair",
		]);

		if (frm.doc.docstatus == 1) {
			frm.add_custom_button(__("Create Production Order"), () => {
				frappe.call({
					method: "jewellery_erpnext.jewellery_erpnext.doctype.production_order.production_order._make_production_order",
					args: {
						sales_order: frm.doc.name,
					},
				});
			});
		}

		// Download COST Sheet button
		frm.add_custom_button(__("Download COST Sheet"), function () {
			open_url_post(
				"/api/method/jewellery_erpnext.jewellery_erpnext.doc_events.sales_order_utils.download_cost_sheet",
				{ sales_order: frm.doc.name }
			);
		});
	},
	before_save: function (frm) {
		throw_if_bom_job_pending(frm);
	},
	before_submit: function (frm) {
		throw_if_bom_job_pending(frm);
	},
	validate: function (frm) {
		const bom_rows = (frm.doc.items || []).filter((d) => d.bom);
		if (!bom_rows.length) return;
		const item_codes = [...new Set(bom_rows.map((d) => d.item_code))];
		// One request for every row's price instead of one per row. Default ordering and
		// first-row-per-item, as the old per-row get_value (limit 1) picked. The promise
		// is returned so the rates are set before the save goes ahead.
		return frappe.db
			.get_list("Item Price", {
				filters: {
					item_code: ["in", item_codes],
					price_list: frm.doc.selling_price_list,
				},
				fields: ["item_code", "price_list_rate"],
				limit: 0,
			})
			.then((prices) => {
				const rate_by_item = {};
				(prices || []).forEach((p) => {
					if (!(p.item_code in rate_by_item)) rate_by_item[p.item_code] = p.price_list_rate;
				});
				return Promise.all(
					bom_rows
						.filter((d) => rate_by_item[d.item_code])
						.map((d) =>
							frappe.model.set_value(d.doctype, d.name, "rate", rate_by_item[d.item_code])
						)
				);
			});
	},
	onload_post_render(frm) {
		filter_customer(frm);
		set_company_address_from_branch(frm);
		// An order mapped from a Quotation opens with the customer already set,
		// so the customer trigger never fires for it.
		if (frm.is_new()) set_precision_from_customer(frm);
	},
	sales_type(frm) {
		filter_customer(frm);
		frm.clear_custom_buttons();
		frm.trigger("refresh");
	},
	customer(frm) {
		get_sales_type(frm);
		set_precision_from_customer(frm);
	},
	branch(frm) {
		set_company_address_from_branch(frm);
	},
});

// Each Branch carries its own registered address/GSTIN, but core ERPNext's
// customer-triggered get_party_details() only fetches the Company's single
// "Is Primary Address" flagged Address, ignoring which branch is actually
// selling. Re-derive company_address (and company_gstin, via its own
// fetch_from) from the selected branch so the form shows the right GSTIN
// immediately, ahead of the same fix on the server (doc_events/sales_order.py
// set_company_address_from_branch).
function set_company_address_from_branch(frm) {
	if (!frm.doc.branch) return;
	frappe.db.get_value("Branch", frm.doc.branch, "branch_address").then((r) => {
		const branch_address = r.message && r.message.branch_address;
		if (branch_address && branch_address !== frm.doc.company_address) {
			frm.set_value("company_address", branch_address);
		}
	});
}

// Customer "Consider 2 Digit for ..." checkbox -> Sales Order precision checkbox.
// Only a default: the user can still change the Sales Order checkboxes afterwards.
const CUSTOMER_PRECISION_FIELDS = {
	custom_consider_2_digit_for_bom: "custom_precision",
	custom_consider_2_digit_for_diamond: "custom_precision_for_stone",
	custom_consider_2_digit_for_gemstone: "custom_precision_for_gemstone",
};

function set_precision_from_customer(frm) {
	if (!frm.doc.customer || frm.doc.docstatus !== 0) return;
	frappe.db.get_value("Customer", frm.doc.customer, Object.keys(CUSTOMER_PRECISION_FIELDS)).then((r) => {
		const customer = r.message || {};
		const values = {};
		for (const [customer_field, so_field] of Object.entries(CUSTOMER_PRECISION_FIELDS)) {
			values[so_field] = cint(customer[customer_field]);
		}
		frm.set_value(values);
	});
}

let filter_customer = (frm) => {
	if (frm.doc.sales_type) {
		//filtering customer with sales type
		frm.set_query("customer", function (doc) {
			return {
				query: "jewellery_erpnext.utils.customer_query",
				filters: {
					sales_type: frm.doc.sales_type,
				},
			};
		});
	} else {
		// removing filters
		frm.set_query("customer", function (doc) {
			return {};
		});
	}
};

frappe.ui.form.on("Sales Order Item", {
	edit_bom: function (frm, cdt, cdn) {
		var row = locals[cdt][cdn];

		if (frm.doc.__islocal) {
			frappe.throw(__("Please save document to edit the BOM."));
		}

		// Outwork: the user marks which metal/diamond/gemstone rows the customer supplied.
		const can_tick_customer_item = frm.doc.sales_type === "Outwork" && frm.doc.docstatus === 0;

		// child table data variables
		let metal_data = [];
		let diamond_data = [];
		let gemstone_data = [];
		let finding_data = [];
		let other_data = [];

		// Type	Colour	Purity	Weight in gms	Rate	Amount
		const metal_fields = [
			{ fieldtype: "Data", fieldname: "docname", read_only: 1, hidden: 1 },
			{
				fieldtype: "Link",
				fieldname: "metal_type",
				label: __("Metal Type"),
				reqd: 1,
				read_only: 1,
				columns: 1,
				in_list_view: 1,
				options: "Attribute Value",
				get_query() {
					return {
						query: "jewellery_erpnext.query.item_attribute_query",
						filters: { item_attribute: "Metal Type" },
					};
				},
			},
			{
				fieldtype: "Link",
				fieldname: "metal_touch",
				label: __("Metal Touch"),
				reqd: 1,
				read_only: 1,
				columns: 1,
				// in_list_view: 1,
				options: "Attribute Value",
				get_query() {
					return {
						query: "jewellery_erpnext.query.item_attribute_query",
						filters: { item_attribute: "Metal Touch" },
					};
				},
			},
			{
				fieldtype: "Link",
				fieldname: "metal_purity",
				label: __("Metal Purity"),
				reqd: 1,
				read_only: 1,
				columns: 1,
				// in_list_view: 1,
				options: "Attribute Value",
				get_query() {
					return {
						query: "jewellery_erpnext.query.item_attribute_query",
						filters: { item_attribute: "Metal Purity" },
					};
				},
			},
			{
				fieldtype: "Link",
				fieldname: "customer_metal_purity",
				label: __("Customer Metal Purity"),
				reqd: 1,
				read_only: 1,
				columns: 1,
				in_list_view: 1,
				options: "Attribute Value",
			},
			{
				fieldtype: "Link",
				fieldname: "metal_colour",
				label: __("Metal Colour"),
				reqd: 1,
				read_only: 1,
				columns: 1,

				options: "Attribute Value",
				get_query() {
					return {
						query: "jewellery_erpnext.query.item_attribute_query",
						filters: { item_attribute: "Metal Colour" },
					};
				},
			},
			{ fieldtype: "Column Break", fieldname: "clb1" },
			{
				fieldtype: "Float",
				fieldname: "quantity",
				label: __("Weight In Gms"),
				reqd: 1,
				read_only: 1,
				columns: 1,
				in_list_view: 1,
			},
			{
				fieldtype: "Float",
				fieldname: "quantity_3",
				label: __("Weight In Gms(2 digits)"),
				reqd: 1,
				read_only: 1,
				columns: 1,
			},
			{
				fieldtype: "Float",
				fieldname: "rate",
				label: __("Gold Rate"),
				reqd: 1,
				columns: 1,
				in_list_view: 1,
			},
			{
				fieldtype: "Float",
				fieldname: "amount",
				label: __("Gold Amount"),
				reqd: 1,
				read_only: 1,
				columns: 1,
				in_list_view: 1,
			},
			{ fieldtype: "Column Break", fieldname: "clb2" },
			{
				fieldtype: "Float",
				fieldname: "making_rate",
				label: __("Making Rate"),
				reqd: 1,
				columns: 1,
				in_list_view: 1,
			},
			{
				fieldtype: "Float",
				fieldname: "making_amount",
				label: __("Making Amount"),
				read_only: 1,
				reqd: 1,
				columns: 1,
				in_list_view: 1,
			},
			{
				fieldtype: "Float",
				fieldname: "wastage_rate",
				label: __("Wastage Rate"),
				columns: 1,
				in_list_view: 1,
			},
			{
				fieldtype: "Float",
				fieldname: "wastage_amount",
				label: __("Wastage Amount"),
				columns: 1,
				read_only: 1,
				in_list_view: 1,
			},
			{
				fieldtype: "Float",
				fieldname: "actual_rate",
				columns: 1,
				label: __("Actual Rate"),
				read_only: 1,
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
				fieldtype: "Currency",
				fieldname: "labour_charge",
				label: __("Labour Charge"),
				columns: 1,
				read_only: 1,
			},
			{
				fieldtype: "Check",
				fieldname: "is_customer_item",
				label: __("Is Customer Item"),
				columns: 1,
				read_only: can_tick_customer_item ? 0 : 1,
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
				reqd: 1,
				read_only: 1,
				in_list_view: 1,
				options: "Attribute Value",
				get_query() {
					return {
						query: "jewellery_erpnext.query.item_attribute_query",
						filters: { item_attribute: "Diamond Type" },
					};
				},
			},
			{
				fieldtype: "Link",
				fieldname: "stone_shape",
				label: __("Stone Shape"),
				columns: 1,
				read_only: 1,
				reqd: 1,
				in_list_view: 1,
				options: "Attribute Value",
				get_query() {
					return {
						query: "jewellery_erpnext.query.item_attribute_query",
						filters: { item_attribute: "Stone Shape" },
					};
				},
			},
			{
				fieldtype: "Link",
				fieldname: "diamond_cut",
				label: __("Diamond Cut"),
				columns: 1,
				read_only: 1,
				reqd: 1,
				options: "Attribute Value",
				get_query() {
					return {
						query: "jewellery_erpnext.query.item_attribute_query",
						filters: { item_attribute: "Stone Shape" },
					};
				},
			},
			{
				fieldtype: "Link",
				fieldname: "quality",
				label: __("Diamond Quality"),
				columns: 1,
				read_only: 1,
				reqd: 1,
				in_list_view: 1,
				options: "Attribute Value",
				get_query() {
					return {
						query: "jewellery_erpnext.query.item_attribute_query",
						filters: { item_attribute: "Diamond Quality" },
					};
				},
			},
			{
				fieldtype: "Float",
				fieldname: "diamond_handling_rate",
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
				read_only: 1,
				columns: 1,
				reqd: 1,
				options: "Attribute Value",
				get_query() {
					return {
						query: "jewellery_erpnext.query.item_attribute_query",
						filters: { item_attribute: "Sub Setting Type" },
					};
				},
			},
			{
				fieldtype: "Link",
				fieldname: "diamond_sieve_size",
				label: __("Diamond Sieve Size"),
				columns: 1,
				read_only: 1,
				reqd: 1,
				// in_list_view: 1,
				options: "Attribute Value",
				get_query() {
					return {
						query: "jewellery_erpnext.query.item_attribute_query",
						filters: { item_attribute: "Diamond Sieve Size" },
					};
				},
			},
			{
				fieldtype: "Link",
				fieldname: "sieve_size_range",
				label: __("Sieve Size Range"),
				columns: 1,
				read_only: 1,
				// in_list_view: 1,
				options: "Attribute Value",
				get_query() {
					return {
						query: "jewellery_erpnext.query.item_attribute_query",
						filters: { item_attribute: "Diamond Sieve Size Range" },
					};
				},
			},
			{
				fieldtype: "Float",
				fieldname: "size_in_mm",
				label: __("Size (in MM)"),
				columns: 1,
				read_only: 1,
				in_list_view: 1,
			},
			{ fieldtype: "Column Break", fieldname: "clb2" },
			{
				fieldtype: "Float",
				fieldname: "pcs",
				label: __("Pcs"),
				reqd: 1,
				in_list_view: 1,
				read_only: 1,
				columns: 1,
			},
			{
				fieldtype: "Float",
				fieldname: "quantity",
				label: __("Weight In Cts"),
				precision: 0,
				reqd: 1,
				columns: 1,
				read_only: 1,
				in_list_view: 1,
			},
			{
				fieldtype: "Float",
				fieldname: "quantity_3",
				label: __("Weight In Cts(2 digits)"),
				precision: 0,
				reqd: 1,
				columns: 1,
				read_only: 1,
			},
			{
				fieldtype: "Float",
				fieldname: "weight_per_pcs",
				label: __("Weight Per Piece"),
				read_only: 1,
				columns: 1,
			},
			{
				fieldtype: "Float",
				fieldname: "total_diamond_rate",
				label: __("Rate"),
				columns: 1,
				in_list_view: 1,
			},
			{
				fieldtype: "Float",
				fieldname: "diamond_rate_for_specified_quantity",
				columns: 1,
				read_only: 1,
				label: __("Amount"),
				in_list_view: 1,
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
				read_only: can_tick_customer_item ? 0 : 1,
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
				reqd: 1,
				in_list_view: 1,
				options: "Attribute Value",
				get_query() {
					return {
						query: "jewellery_erpnext.query.item_attribute_query",
						filters: { item_attribute: "Gemstone Type" },
					};
				},
			},
			{
				fieldtype: "Link",
				fieldname: "cut_or_cab",
				label: __("Cut And Cab"),
				columns: 1,
				read_only: 1,
				reqd: 1,
				in_list_view: 1,
				options: "Attribute Value",
				get_query() {
					return {
						query: "jewellery_erpnext.query.item_attribute_query",
						filters: { item_attribute: "Cut Or Cab" },
					};
				},
			},
			{
				fieldtype: "Link",
				fieldname: "stone_shape",
				label: __("Stone Shape"),
				columns: 1,
				read_only: 1,
				reqd: 1,
				in_list_view: 1,
				options: "Attribute Value",
				get_query() {
					return {
						query: "jewellery_erpnext.query.item_attribute_query",
						filters: { item_attribute: "Stone Shape" },
					};
				},
			},
			{ fieldtype: "Column Break", fieldname: "clb1" },
			{
				fieldtype: "Link",
				fieldname: "gemstone_quality",
				label: __("Gemstone Quality"),
				read_only: 1,
				columns: 1,
				reqd: 1,
				in_list_view: 1,
				options: "Attribute Value",
				get_query() {
					return {
						query: "jewellery_erpnext.query.item_attribute_query",
						filters: { item_attribute: "Gemstone Quality" },
					};
				},
			},
			{
				fieldtype: "Link",
				fieldname: "gemstone_size",
				label: __("Gemstone Size"),
				columns: 1,
				read_only: 1,
				reqd: 1,
				in_list_view: 1,
				options: "Attribute Value",
				get_query() {
					return {
						query: "jewellery_erpnext.query.item_attribute_query",
						filters: { item_attribute: "Gemstone Size" },
					};
				},
			},
			{
				fieldtype: "Link",
				fieldname: "sub_setting_type",
				label: __("Sub Setting Type"),
				columns: 1,
				read_only: 1,
				reqd: 1,
				in_list_view: 1,
				options: "Attribute Value",
				get_query() {
					return {
						query: "jewellery_erpnext.query.item_attribute_query",
						filters: { item_attribute: "Sub Setting Type" },
					};
				},
			},
			{ fieldtype: "Column Break", fieldname: "clb2" },
			{
				fieldtype: "Float",
				fieldname: "pcs",
				label: __("Pcs"),
				columns: 1,
				reqd: 1,
				read_only: 1,
				in_list_view: 1,
			},
			{
				fieldtype: "Float",
				fieldname: "quantity",
				label: __("Weight In Cts"),
				precision: 0,
				columns: 1,
				reqd: 1,
				read_only: 1,
				in_list_view: 1,
			},
			{
				fieldtype: "Float",
				fieldname: "quantity_3",
				label: __("Weight In Cts(2 digits)"),
				precision: 0,
				columns: 1,
				reqd: 1,
				read_only: 1,
			},
			{
				fieldtype: "Float",
				fieldname: "total_gemstone_rate",
				columns: 1,
				label: __("Total Gemstone Rate"),
				in_list_view: 1,
			},
			{
				fieldtype: "Float",
				fieldname: "gemstone_rate_for_specified_quantity",
				columns: 1,
				label: __("Amount"),
				read_only: 1,
				in_list_view: 1,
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
				read_only: can_tick_customer_item ? 0 : 1,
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
				reqd: 1,
				in_list_view: 1,
				options: "Attribute Value",
				get_query() {
					return {
						query: "jewellery_erpnext.query.item_attribute_query",
						filters: { item_attribute: "Metal Type" },
					};
				},
			},
			{
				fieldtype: "Link",
				fieldname: "finding_category",
				columns: 1,
				label: __("Category"),
				read_only: 1,
				reqd: 1,
				in_list_view: 1,
				options: "Attribute Value",
				get_query() {
					return {
						query: "jewellery_erpnext.query.item_attribute_query",
						filters: { item_attribute: "Finding Category" },
					};
				},
			},
			{
				fieldtype: "Link",
				fieldname: "finding_type",
				columns: 1,
				label: __("Type"),
				reqd: 1,
				read_only: 1,
				in_list_view: 1,
				options: "Attribute Value",
				get_query() {
					return {
						query: "jewellery_erpnext.query.item_attribute_query",
						filters: { item_attribute: "Finding Sub-Category" },
					};
				},
			},
			{
				fieldtype: "Link",
				fieldname: "metal_touch",
				columns: 1,
				label: __("Metal Touch"),
				read_only: 1,
				reqd: 1,
				in_list_view: 1,
				options: "Attribute Value",
				get_query() {
					return {
						query: "jewellery_erpnext.query.item_attribute_query",
						filters: { item_attribute: "Metal Touch" },
					};
				},
			},
			{
				fieldtype: "Link",
				fieldname: "metal_purity",
				columns: 1,
				label: __("Metal Purity"),
				read_only: 1,
				reqd: 1,
				// in_list_view: 1,
				options: "Attribute Value",
				get_query() {
					return {
						query: "jewellery_erpnext.query.item_attribute_query",
						filters: { item_attribute: "Metal Purity" },
					};
				},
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
				reqd: 1,
				in_list_view: 1,
				options: "Attribute Value",
				get_query() {
					return {
						query: "jewellery_erpnext.query.item_attribute_query",
						filters: { item_attribute: "Finding Size" },
					};
				},
			},
			{
				fieldtype: "Link",
				fieldname: "metal_colour",
				columns: 1,
				label: __("Metal Colour"),
				read_only: 1,
				reqd: 1,
				// in_list_view: 1,
				options: "Attribute Value",
				get_query() {
					return {
						query: "jewellery_erpnext.query.item_attribute_query",
						filters: { item_attribute: "Metal Colour" },
					};
				},
			},
			{
				fieldtype: "Float",
				fieldname: "quantity",
				columns: 1,
				label: __("Quantity"),
				reqd: 1,
				read_only: 1,
				in_list_view: 1,
				default: 1,
			},
			{
				fieldtype: "Float",
				fieldname: "quantity_3",
				columns: 1,
				label: __("Quantity(2 digits)"),
				reqd: 1,
				read_only: 1,

				default: 1,
			},
			{
				fieldtype: "Float",
				fieldname: "rate",
				columns: 1,
				label: __("Rate"),
				reqd: 1,
				in_list_view: 1,
				default: 1,
			},
			{
				fieldtype: "Float",
				fieldname: "actual_rate",
				columns: 1,
				label: __("Actual Rate"),
				read_only: 1,
			},
			{ fieldtype: "Column Break", fieldname: "clb2" },
			{
				fieldtype: "Float",
				fieldname: "amount",
				columns: 1,
				label: __("Amount"),
				reqd: 1,
				read_only: 1,
				in_list_view: 1,
				default: 1,
			},
			{
				fieldtype: "Float",
				fieldname: "making_rate",
				label: __("Making Rate"),
				reqd: 1,
				columns: 1,
				in_list_view: 1,
			},
			{
				fieldtype: "Float",
				fieldname: "making_amount",
				label: __("Making Amount"),
				reqd: 1,
				read_only: 1,
				columns: 1,
				in_list_view: 1,
			},
			{
				fieldtype: "Float",
				fieldname: "wastage_rate",
				label: __("Wastage Rate"),
				columns: 1,
				in_list_view: 1,
			},
			{
				fieldtype: "Float",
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
				fieldtype: "Float",
				fieldname: "difference_qty",
				label: __("Difference(Based on Roundoff)"),
				read_only: 1,
			},
			{
				fieldtype: "Currency",
				fieldname: "labour_charge",
				label: __("Labour Charge"),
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
				reqd: 2,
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
			title: __("Update"),
			fields: [
				{
					fieldname: "barcode_scanner",
					fieldtype: "Data",
					label: "Scan Barcode",
					options: "Barcode",
					onchange: (e) => {
						if (!e) {
							return;
						}

						if (e.target.value) {
							scan_api_call(e.target.value, (r) => {
								if (r.message) {
									update_dialog_values(dialog, row.item_code, r, row);
								}
							});
						}
					},
				},
				{
					fieldtype: "Column Break",
				},
				{
					fieldname: "serial_no",
					fieldtype: "Link",
					label: "Serial No",
					options: "Serial No",
					// read_only: 1,
					default: row.serial_no,
					onchange: (e) => {
						if (e && e.target && e.target.value && dialog.get_value("serial_no")) {
							add_row(dialog.get_value("serial_no"), frm, row)
								.then((row_) => {
									dialog.set_value("bom", row_.bom);
								})
								.catch((error) => {
									console.error(error);
								});
						}
					},
				},
				{
					fieldtype: "Column Break",
				},
				{
					fieldname: "bom",
					fieldtype: "Link",
					label: "BOM-No",
					options: row.serial_no ? "BOM" : "Tracking Bom",
					read_only: 1,
					default: row.serial_no ? row.bom : row.custom_tracking_bom,
					onchange: () => {
						if (dialog.get_value("bom")) {
							edit_bom_documents(
								dialog,
								dialog.get_value("bom"),
								metal_data,
								diamond_data,
								gemstone_data,
								finding_data,
								other_data
							);
						}
					},
				},
				{
					fieldtype: "Section Break",
				},
				{
					fieldname: "metal_detail",
					fieldtype: "Table",
					label: "Metal Detail",
					cannot_add_rows: true,
					cannot_delete_rows: true,
					data: metal_data,
					get_data: () => {
						return metal_data;
					},
					fields: metal_fields,
				},
				{
					fieldname: "finding_detail",
					fieldtype: "Table",
					label: "Finding Detail",
					cannot_add_rows: true,
					cannot_delete_rows: true,
					data: finding_data,
					get_data: () => {
						return finding_data;
					},
					fields: finding_fields,
				},
				{
					fieldname: "diamond_detail",
					fieldtype: "Table",
					label: "Diamond Detail",
					cannot_add_rows: true,
					cannot_delete_rows: true,
					data: diamond_data,
					get_data: () => {
						return diamond_data;
					},
					fields: diamond_fields,
				},
				{
					fieldname: "gemstone_detail",
					fieldtype: "Table",
					label: "Gemstone Detail",
					cannot_add_rows: true,
					cannot_delete_rows: true,
					data: gemstone_data,
					get_data: () => {
						return gemstone_data;
					},
					fields: gemstone_fields,
				},
				{
					fieldname: "other_detail",
					fieldtype: "Table",
					label: "Other Detail",
					cannot_add_rows: true,
					cannot_delete_rows: true,
					data: other_data,
					get_data: () => {
						return other_data;
					},
					fields: other_fields,
				},
				{
					fieldtype: "Section Break",
				},
				{
					fieldname: "gross_weight",
					fieldtype: "Float",
					label: "Gross Weight (In Gram)",
					read_only: 1,
				},
				{
					fieldname: "gross_weight_1",
					fieldtype: "Float",
					label: "Gross Weight (In 2 digits)",
					read_only: 1,
				},
				{
					fieldtype: "Column Break",
				},
				{
					fieldname: "net_weight",
					fieldtype: "Float",
					label: "Net Weight",
					read_only: 1,
				},
				{
					fieldname: "net_weight_2",
					fieldtype: "Float",
					label: "Net Weight (in 2 digit)",
					read_only: 1,
				},
				{
					fieldtype: "Column Break",
				},
				{
					fieldname: "metal_amount",
					fieldtype: "Currency",
					label: "Metal Amount",
					read_only: 1,
				},
				{
					fieldtype: "Column Break",
				},
				{
					fieldname: "making_amount",
					fieldtype: "Currency",
					label: "Making Amount",
					read_only: 1,
				},
				{
					fieldtype: "Section Break",
				},
				{
					fieldname: "finding_weight",
					fieldtype: "Float",
					label: "Finding Weight",
					read_only: 1,
				},
				{
					fieldtype: "Column Break",
				},
				{
					fieldname: "finding_amount",
					fieldtype: "Currency",
					label: "Finding Amount",
					read_only: 1,
				},
				{
					fieldtype: "Column Break",
				},
				{
					fieldname: "other_weight",
					fieldtype: "Float",
					label: "Other Materials Weight (in Gram)",
					read_only: 1,
				},
				{
					fieldtype: "Column Break",
				},
				{
					fieldname: "other_material_amount",
					fieldtype: "Currency",
					label: "Other Materials Amount",
					read_only: 1,
				},
				{
					fieldtype: "Section Break",
				},
				{
					fieldname: "diamond_weight",
					fieldtype: "Float",
					label: "Diamond Weight (in carat)",
					read_only: 1,
				},
				{
					fieldtype: "Column Break",
				},
				{
					fieldname: "diamond_amount",
					fieldtype: "Currency",
					label: "Diamond Amount",
					read_only: 1,
				},
				{
					fieldtype: "Column Break",
				},
				{
					fieldname: "gemstone_weight",
					fieldtype: "Float",
					label: "Gemstone Weight (in carat)",
					read_only: 1,
				},
				{
					fieldtype: "Column Break",
				},
				{
					fieldname: "gemstone_amount",
					fieldtype: "Currency",
					label: "Gemstone Amount",
					read_only: 1,
				},
				{
					fieldtype: "Section Break",
				},
				{
					fieldtype: "Column Break",
				},
				{
					fieldname: "wastage_amount",
					fieldtype: "Currency",
					label: "Wastage Amount",
					read_only: 1,
				},
				{
					fieldtype: "Section Break",
				},
				{
					fieldname: "certification_amount",
					fieldtype: "Currency",
					label: "Certification Amount",
					read_only: 1,
				},
				{
					fieldtype: "Column Break",
				},
				{
					fieldname: "hallmarking_amount",
					fieldtype: "Currency",
					label: "Hallmarking Amount",
					read_only: 1,
				},

				{
					fieldtype: "Column Break",
				},
				{
					fieldname: "custom_duty_amount",
					fieldtype: "Currency",
					label: "Custom Duty Amount",
					read_only: 1,
				},
				{
					fieldtype: "Column Break",
				},
				{
					fieldname: "freight_amount",
					fieldtype: "Currency",
					label: "Freight Amount",
					read_only: 1,
				},
				{
					fieldtype: "Section Break",
				},
				{
					fieldname: "sale_key",
					fieldtype: "Currency",
					label: "Sale Key",
					onchange: () => {
						if (dialog.get_value("sale_key"))
							dialog.set_value(
								"saleAmount",
								dialog.get_value("sale_amount") / dialog.get_value("sale_key") || 0
							);
					},
				},
				{
					fieldname: "total_gemstone_pieces",
					fieldtype: "Int",
					label: "Total Gemstone Pieces",
					read_only: 1,
				},
				{
					fieldtype: "Column Break",
				},
				{
					fieldname: "sale_amount",
					fieldtype: "Currency",
					label: "MRP Sale Amount",
					read_only: 1,
				},
				{
					fieldname: "total_diamond_pieces",
					fieldtype: "Int",
					label: "Total Diamond Pieces",
					read_only: 1,
				},
				{
					fieldtype: "Column Break",
				},
				{
					fieldname: "rate",
					fieldtype: "Currency",
					label: "Rate",
					// read_only: 1,
					default: row.rate,
				},
				{
					fieldtype: "Column Break",
				},
				{
					fieldname: "amount",
					fieldtype: "Currency",
					label: "Amount",
					read_only: 1,
					default: row.amount,
				},
				{
					fieldtype: "Section Break",
				},
				{
					fieldname: "saleAmount",
					fieldtype: "Currency",
					label: "Sale Amount",
					read_only: 1,
					hidden: 1,
				},
				// {
				//     fieldtype: "Column Break",
				// },
				{
					fieldname: "other_amount_",
					fieldtype: "Currency",
					label: "Other Amount",
				},
			],
			primary_action: function () {
				const metal_detail = dialog.get_values()["metal_detail"] || [];
				const diamond_detail = dialog.get_values()["diamond_detail"] || [];
				const gemstone_detail = dialog.get_values()["gemstone_detail"] || [];
				const finding_detail = dialog.get_values()["finding_detail"] || [];

				frappe.call({
					method: "jewellery_erpnext.jewellery_erpnext.doc_events.quotation.update_bom_detail",
					freeze: true,
					args: {
						parent_doctype: "BOM",
						parent_doctype_name: dialog.get_value("bom") || row.bom,
						metal_detail: metal_detail,
						diamond_detail: diamond_detail,
						gemstone_detail: gemstone_detail,
						finding_detail: finding_detail,
					},
					callback: function (r) {
						// Outwork: save so the Customer Gold/Diamond/Stone weights are recalculated.
						if (can_tick_customer_item) frm.dirty();
						frm.is_dirty() ? frm.save() : frm.reload_doc();
					},
				});
				// dialog.hide();
				refresh_field("items");
			},
			primary_action_label: __("Update"),
		});

		if (row.bom) {
			edit_bom_documents(
				dialog,
				row.bom,
				metal_data,
				diamond_data,
				gemstone_data,
				finding_data,
				other_data
			);
		}
		// displaying scan icon
		let scan_btn = dialog.$wrapper.find(".link-btn");
		scan_btn.css("display", "inline");

		// setting bom no if missing from child
		if (!dialog.get_value("bom") && dialog.get_value("serial_no")) {
			frappe.db
				.get_value(
					"BOM",
					{
						tag_no: dialog.get_value("serial_no"),
						is_active: 1,
						customer: frm.doc.customer,
					},
					"name"
				)
				.then((r) => {
					if (r.message && r.message.name) {
						dialog.set_value("bom", r.message.name);
					}
				});
		}

		dialog.show();
		dialog.$wrapper.find(".modal-dialog").css("max-width", "90%");
	},
	serial_no: function (frm, cdt, cdn) {
		let child = locals[cdt][cdn];
		if (child.serial_no && !child.item_code) {
			// Same single bulk call as the CSV upload; ERPNext's own serial_no
			// handler is skipped for such rows (see patch_serial_no_item_trigger).
			fill_items_from_serial_no(frm);
		} else if (child.serial_no) {
			frappe.db
				.get_value("Serial No", child.serial_no, [
					"item_code",
					"custom_bom_no",
					"custom_gross_wt",
					"warehouse",
				])
				.then((r) => {
					if (r && r.message) {
						apply_serial_no_details(frm, cdt, cdn, r.message);
					}
				});
		}
	},
});

let edit_bom_documents = (dialog, bom, metal_data, diamond_data, gemstone_data, finding_data, other_data) => {
	/*
	  function to get BOM doc from model or client
	  args using:
		  bom: Link of BOM
  */
	var doc = frappe.model.get_doc("BOM", bom);
	if (!doc) {
		frappe.call({
			method: "frappe.client.get",
			freeze: true,
			args: {
				doctype: "BOM",
				name: bom,
			},
			callback(r) {
				if (r.message) {
					set_edit_bom_details(
						r.message,
						dialog,
						metal_data,
						diamond_data,
						gemstone_data,
						finding_data,
						other_data
					);
				}
			},
		});
	} else {
		set_edit_bom_details(doc, dialog, metal_data, diamond_data, gemstone_data, finding_data, other_data);
	}
};

let set_edit_bom_details = (
	doc,
	dialog,
	metal_data,
	diamond_data,
	gemstone_data,
	finding_data,
	other_data
) => {
	/*
	  function to set fields and child tables values of dialog ui
	  args:
		  dialog: dialog form
		  metal_data, diamond_data, gemstone_data, finding_data, other_data => variables used to append table data
  */

	// clearing all tables
	dialog.fields_dict.metal_detail.df.data = [];
	dialog.fields_dict.metal_detail.grid.refresh();

	dialog.fields_dict.diamond_detail.df.data = [];
	dialog.fields_dict.diamond_detail.grid.refresh();

	dialog.fields_dict.gemstone_detail.df.data = [];
	dialog.fields_dict.gemstone_detail.grid.refresh();

	dialog.fields_dict.finding_detail.df.data = [];
	dialog.fields_dict.finding_detail.grid.refresh();

	dialog.fields_dict.other_detail.df.data = [];
	dialog.fields_dict.other_detail.grid.refresh();

	// clearing all field values
	dialog.set_value("gross_weight", 0);
	dialog.set_value("gross_weight_1", 0);

	dialog.set_value("metal_amount", 0);
	dialog.set_value("making_amount", 0);
	dialog.set_value("wastage_amount", 0);
	dialog.set_value("gemstone_amount", 0);
	dialog.set_value("diamond_amount", 0);
	dialog.set_value("saleAmount", 0);

	// total amount calculation
	var metal_amount = 0;
	var wastage_amount = 0;
	var total_wastage_amount = 0;
	var diamond_amount = 0;
	var finding_amount = 0;
	var finding_weight = 0;
	var gemstone_amount = 0;
	var other_material_amount = 0;

	metal_data.length = 0;
	diamond_data.length = 0;
	gemstone_data.length = 0;
	finding_data.length = 0;
	other_data.length = 0;

	frappe.db.get_single_value("Jewellery Settings", "gold_gst_rate").then((gold_gst_rate) => {
		let metal_data = [];
		$.each(doc.metal_detail, function (index, d) {
			metal_amount += d.amount;
			wastage_amount += d.wastage_amount;

			frappe.call({
				method: "jewellery_erpnext.query.get_customer_mtel_purity",
				args: {
					customer: cur_frm.doc.customer,
					metal_type: d.metal_type,
					metal_touch: d.metal_touch,
				},
				callback: function (response) {
					let metal_purity_value = response.message || "N/A";
					let gold_rate_with_gst = flt(cur_frm.doc.gold_rate_with_gst || 0);
					let metal_purity = flt(metal_purity_value || 0);

					let calculated_actual_rate =
						(metal_purity * gold_rate_with_gst) / (100 + parseInt(gold_gst_rate));
					let calculated_gold_rate =
						(d.customer_metal_purity * gold_rate_with_gst) / (100 + parseInt(gold_gst_rate));
					let calculated_gold_rate_quantity = calculated_gold_rate * d.quantity;
					let calculated_actual_rate_quantity = calculated_actual_rate * d.quantity;

					let difference_actual_gold_rate =
						calculated_actual_rate_quantity - calculated_gold_rate_quantity;

					let making_rate_to_use = d.making_rate;

					// let rate_to_use = calculated_actual_rate;

					// let rate_to_use = gold_rate_with_gst;
					let gold_amount = calculated_actual_rate * d.quantity;

					// if (
					// 	cur_frm.doc.company === "KG GK Jewellers Private Limited" &&
					// 	cur_frm.doc.customer === "GJCU0009"
					// ) {
					// 	rate_to_use = d.se_rate;
					// 	// rate_to_use=calculated_gold_rate
					// 	making_rate_to_use = d.making_rate;
					// 	// d.making_amount = making_rate_to_use * d.quantity;
					// 	gold_amount = rate_to_use * d.quantity;
					// } else if (
					// 	cur_frm.doc.company === "Gurukrupa Export Private Limited" &&
					// 	cur_frm.doc.customer_name === "Gurukrupa Export Private Limited - Chennai"
					// ) {
					// 	making_rate_to_use = d.making_rate || 0;
					// 	console.log("hii", making_rate_to_use)
					// }
					making_rate_to_use = d.making_rate;
					metal_data.push({
						docname: d.name,
						metal_type: d.metal_type,
						metal_touch: d.metal_touch,
						metal_purity: d.metal_purity,
						is_customer_item: d.is_customer_item,
						metal_colour: d.metal_colour,
						// amount: gold_amount,
						amount: d.amount,
						rate: d.rate,
						actual_rate: calculated_gold_rate,
						quantity: d.quantity,
						quantity_3: d.quantity_3,
						wastage_rate: d.wastage_rate,
						wastage_amount: d.wastage_amount,
						making_rate: making_rate_to_use,
						making_amount: d.making_amount,
						labour_charge: d.labour_charge,
						customer_metal_purity: metal_purity_value,
						difference: difference_actual_gold_rate,
					});

					// Check if last call
					if (metal_data.length === doc.metal_detail.length) {
						dialog.fields_dict.metal_detail.df.data = metal_data;
						let grid = dialog.fields_dict.metal_detail.grid;
						grid.update_docfield_property("rate", "precision", 2);
						grid.update_docfield_property("amount", "precision", 2);
						dialog.fields_dict.metal_detail.grid.refresh();
					}
				},
			});
		});
	});

	// let total_sum_diamond = 0;
	let count = 0;
	let total_calls = doc.diamond_detail.length;

	$.each(doc.diamond_detail, function (index, d) {
		console.log("hii");
		let witout_precision = d.quantity;
		let without_precision_rate = witout_precision * d.total_diamond_rate;
		// frappe.call({
		// 	method: "frappe.client.get_value",
		// 	args: {
		// 		doctype: "Customer",
		// 		filters: { name: cur_frm.doc.customer },
		// 		fieldname: "custom_precision_variable"
		// 	},
		// 	callback: function (response) {
		// 		let precision = 0;
		// 		// Check if the custom_consider_2_digit_for_diamond field is checked
		// 		if (response.message && response.message.custom_precision_variable) {
		// 			precision =response.message.custom_precision_variable ;  // Set precision to 2 if the checkbox is checked
		// 		}

		let quantity_value = precision === 2 ? parseFloat(d.quantity).toFixed(2) : d.quantity;
		let with_precision_rate = quantity_value * d.total_diamond_rate;

		// Calculate the difference
		let difference_qty = without_precision_rate - with_precision_rate;
		// let total_diamond_rate_qty = (d.quantity * parseFloat(d.total_diamond_rate)).toFixed(2);
		let total_diamond_rate_qty = d.diamond_rate_for_specified_quantity;
		let total_sum_diamond = doc.total_diamond_amount;
		let amount = parseFloat(total_diamond_rate_qty);
		let rate_to_use = d.total_diamond_rate;

		// if (
		// 	cur_frm.doc.company === "KG GK Jewellers Private Limited" &&
		// 	cur_frm.doc.customer === "GJCU0009"
		// ) {
		// 	rate_to_use = flt(d.se_rate || 0);
		// }

		// if (
		// 	cur_frm.doc.company === "Gurukrupa Export Private Limited" &&
		// 	cur_frm.doc.customer === "TNCU0002" &&
		// 	cur_frm.doc.sales_type === "Branch"

		// ) {

		// 	rate_to_use = flt(d.fg_purchase_rate || 0);
		// }
		rate_to_use = flt(d.total_diamond_rate || 0);
		// console.log("hiioo11", d.stone_shape, d.weight_per_pcs, cur_frm.doc.customer);
		// frappe.db.get_list('Diamond Price List', {
		// 	filters: {
		// 		from_weight: ['<=', d.weight_per_pcs],
		// 		to_weight: ['>=', d.weight_per_pcs],
		// 		stone_shape: d.stone_shape,
		// 		quality: d.quality,
		// 		customer: cur_frm.doc.customer
		// 	},
		// 	fields: ['outright_handling_charges_rate'],
		// 	limit: 1
		// }).then(records => {
		// 		console.log("hiioo11");
		// 	let handling_rate = 0;

		// 	if (records && records.length > 0) {
		// 		console.log("hiioo11");
		// 		handling_rate = records[0].outright_handling_charges_rate || 0;
		// 	}
		// 	console.log("hiioo",handling_rate);

		dialog.fields_dict.diamond_detail.df.data.push({
			docname: d.name,
			diamond_type: d.diamond_type,
			stone_shape: d.stone_shape,
			quality: d.quality,
			pcs: d.pcs,
			diamond_rate_for_specified_quantity: d.diamond_rate_for_specified_quantity,
			diamond_cut: d.diamond_cut,
			sub_setting_type: d.sub_setting_type,
			diamond_grade: d.diamond_grade,
			diamond_sieve_size: d.diamond_sieve_size,
			sieve_size_range: d.sieve_size_range,
			size_in_mm: d.size_in_mm,
			quantity: d.quantity,
			quantity_3: d.quantity_3,

			weight_per_pcs: d.weight_per_pcs,
			total_diamond_rate: rate_to_use,
			diamond_handling_rate: d.handling_rate,
			// diamond_rate_for_specified_quantity: d.diamond_rate_for_specified_quantity,
			// outright_handling_charges_rate:d.outright_handling_charges_rate,
			// outright_handling_charges_amount:d.outright_handling_charges_amount,
			is_customer_item: d.is_customer_item,
			total_diamond_rate_qty: total_diamond_rate_qty,
			difference_qty: difference_qty,
		});

		count++;
		// Set diamond amount only after all calls are done
		if (count === total_calls) {
			dialog.set_value("diamond_amount", total_sum_diamond.toFixed(2));
			let grid = dialog.fields_dict.diamond_detail.grid;

			// grid.update_docfield_property("total_diamond_rate_qty", "precision", 2);

			grid.refresh();
		}
		//  });
		// }

		// });
	});

	let rows = [];
	$.each(doc.gemstone_detail, function (index, d) {
		gemstone_amount += d.gemstone_rate_for_specified_quantity;
		rows.push(d);
	});

	frappe.call({
		method: "frappe.client.get_value",
		args: {
			doctype: "Customer",
			filters: { name: cur_frm.doc.customer },
			fieldname: "custom_precision_variable",
		},
		callback: function (response) {
			let precision = 0;

			if (response.message && response.message.custom_precision_variable) {
				precision = response.message.custom_precision_variable;
			}

			// Clear existing data before pushing
			dialog.fields_dict.gemstone_detail.df.data = [];

			$.each(rows, function (index, d) {
				let witout_precision = d.quantity;
				let without_precision_rate = witout_precision * d.total_gemstone_rate;

				let quantity_value = precision === 2 ? parseFloat(d.quantity).toFixed(2) : d.quantity;
				let with_precision_rate = quantity_value * d.total_gemstone_rate;

				let difference_qty = without_precision_rate - with_precision_rate;

				dialog.fields_dict.gemstone_detail.df.data.push({
					docname: d.name,
					gemstone_type: d.gemstone_type,
					stone_shape: d.stone_shape,
					sub_setting_type: d.sub_setting_type,
					cut_or_cab: d.cut_or_cab,
					pcs: d.pcs,
					gemstone_quality: d.gemstone_quality,
					gemstone_grade: d.gemstone_grade,
					gemstone_size: d.gemstone_size,
					quantity: d.quantity,
					quantity_3: d.quantity_3,
					total_gemstone_rate: d.total_gemstone_rate,
					gemstone_rate_for_specified_quantity: d.gemstone_rate_for_specified_quantity,
					is_customer_item: d.is_customer_item,
					difference_qty: difference_qty,
				});
			});

			gemstone_data = dialog.fields_dict.gemstone_detail.df.data;
			dialog.fields_dict.gemstone_detail.grid.refresh();
		},
	});

	// finding details table append
	frappe.db.get_single_value("Jewellery Settings", "gold_gst_rate").then((gold_gst_rate) => {
		let pending = doc.finding_detail.length;
		let local_finding_data = [];
		// Charged per piece: a finding row shows the piece rate as its Making Amount, though
		// the BOM stores 0 so that the piece is counted once, on the metal row.
		const metal_charged_per_pc = (doc.metal_detail || []).some(
			(m) => flt(m.making_rate) && flt(m.making_amount) === flt(m.making_rate) && flt(m.quantity) !== 1
		);
		// dialog.fields_dict.finding_detail.df.data = [];
		$.each(doc.finding_detail, function (index, d) {
			// finding_amount += amount;
			// let rate_to_use = d.rate;

			total_wastage_amount += wastage_amount + d.wastage_amount;
			// console.log('total_wastage_amount', total_wastage_amount);
			// dialog.set_value("finding_amount", finding_amount);
			let making_rate_to_use = d.making_rate;
			frappe.call({
				method: "jewellery_erpnext.query.get_customer_mtel_purity",
				args: {
					customer: cur_frm.doc.customer,
					metal_type: d.metal_type,
					metal_touch: d.metal_touch,
				},
				callback: function (response) {
					let metal_purity_value = response.message || "N/A";
					let metal_purity = flt(metal_purity_value || 0);
					let gold_rate_with_gst = flt(cur_frm.doc.gold_rate_with_gst || 0);

					let calculated_actual_rate =
						(metal_purity * gold_rate_with_gst) / (100 + parseInt(gold_gst_rate));
					let calculated_gold_rate =
						(d.customer_metal_purity * gold_rate_with_gst) / (100 + parseInt(gold_gst_rate));
					let rate_to_use = calculated_gold_rate;
					// let amount = calculated_actual_rate* d.quantity
					let calculated_gold_rate_quantity = calculated_gold_rate * d.quantity;
					let calculated_actual_rate_quantity = calculated_actual_rate * d.quantity;
					let difference_actual_gold_rate =
						calculated_actual_rate_quantity - calculated_gold_rate_quantity;
					// d.amount=amount
					// finding_amount += d.amount;
					// finding_weight +=d.quantity;
					// dialog.set_value("finding_amount", finding_amount);
					// dialog.set_value("finding_weight", finding_weight);
					if (
						cur_frm.doc.company === "KG GK Jewellers Private Limited" &&
						cur_frm.doc.customer === "GJCU0009"
					) {
						rate_to_use = flt(d.se_rate || 0);
						calculated_actual_rate = rate_to_use;
						making_rate_to_use = d.making_rate;
					} else if (
						cur_frm.doc.company === "Gurukrupa Export Private Limited" &&
						cur_frm.doc.customer_name === "Gurukrupa Export Private Limited - Chennai"
					) {
						making_rate_to_use = d.making_rate;
						// console.log("hii",making_rate_to_use)
					}
					// d.making_amount = making_rate_to_use * d.quantity;
					let amount = calculated_actual_rate * d.quantity;
					local_finding_data.push({
						docname: d.name,
						metal_type: d.metal_type,
						finding_category: d.finding_category,
						finding_type: d.finding_type,
						finding_size: d.finding_size,
						metal_touch: d.metal_touch,
						metal_purity: d.metal_purity,
						customer_metal_purity: metal_purity_value,
						// amount: amount,
						// rate: calculated_actual_rate,
						amount: d.amount,
						rate: d.rate,
						actual_rate: calculated_gold_rate,
						metal_colour: d.metal_colour,
						quantity: d.quantity,
						quantity_3: d.quantity_3,
						wastage_rate: d.wastage_rate,
						wastage_amount: d.wastage_amount,
						labour_charge: d.labour_charge,
						making_rate: making_rate_to_use,
						making_amount:
							metal_charged_per_pc && !d.is_customer_item && !flt(d.making_amount)
								? d.making_rate
								: d.making_amount,
						difference: difference_actual_gold_rate,
						is_customer_item: d.is_customer_item,
					});

					// finding_data = dialog.fields_dict.finding_detail.df.data;
					// dialog.fields_dict.finding_detail.grid.refresh();
					pending--;
					if (pending === 0) {
						dialog.fields_dict.finding_detail.df.data = local_finding_data;
						finding_data = local_finding_data;
						let grid = dialog.fields_dict.finding_detail.grid;
						let precision = 3;
						grid.update_docfield_property("rate", "precision", 2);
						grid.update_docfield_property("amount", "precision", 2);
						// Refresh the grid
						finding_data = dialog.fields_dict.finding_detail.df.data;
						grid.refresh();
					}
				},
			});
		});
	});

	// other details table append
	$.each(doc.other_detail, function (index, d) {
		dialog.fields_dict.other_detail.df.data.push({
			docname: d.name,
			item_code: d.item_code,
			qty: d.qty,
			weight: d.weight,
			uom: d.uom,
		});
		other_data = dialog.fields_dict.other_detail.df.data;
		dialog.fields_dict.other_detail.grid.refresh();
	});

	// dialog fields value fetch from BOM
	dialog.set_value("gross_weight", doc.gross_weight);
	dialog.set_value("gross_weight_1", flt(doc.gross_weight, 2));
	dialog.set_value("making_amount", doc.making_charge);
	dialog.set_value("metal_amount", doc.total_metal_amount);
	dialog.set_value("certification_amount", doc.certification_amount);
	dialog.set_value("hallmarking_amount", doc.hallmarking_amount);
	dialog.set_value("total_diamond_pieces", doc.total_diamond_pcs);
	dialog.set_value("total_gemstone_pieces", doc.total_gemstone_pcs);
	dialog.set_value("custom_duty_amount", doc.custom_duty_amount);
	dialog.set_value("freight_amount", doc.freight_amount);
	dialog.set_value(
		"rate",
		doc.total_bom_amount + doc.hallmarking_amount + doc.making_charge + doc.certification_amount
	);
	dialog.set_value(
		"amount",
		doc.total_bom_amount + doc.hallmarking_amount + doc.making_charge + doc.certification_amount
	);
	dialog.set_value("sale_amount", doc.sale_amount);

	frappe.call({
		method: "frappe.client.get_value",
		args: {
			doctype: "Customer",
			filters: { name: cur_frm.doc.customer },
			fieldname: "custom_consider_2_digit_for_diamond",
		},
		callback: function (response) {
			let precision = 3;

			if (response.message && response.message.custom_consider_2_digit_for_diamond) {
				precision = 2;
			}

			let total_wastage_amount = doc.total_wastage_amount || 0;
			for (let row of doc.finding_detail || []) {
				total_wastage_amount += row.wastage_amount || 0;
			}
			// Set all fields from BOM
			// console.log('total_wastage amount', total_wastage_amount);
			dialog.set_value("metal_amount", doc.total_metal_amount);
			dialog.set_value("making_amount", doc.making_charge);
			dialog.set_value("wastage_amount", total_wastage_amount);
			dialog.set_value("gemstone_amount", gemstone_amount || 0);
			dialog.set_value("finding_amount", doc.finding_bom_amount);

			// Set remaining fields
			// dialog.set_value("net_weight", doc.metal_and_finding_weight || 0);
			// dialog.set_value("finding_weight", doc.finding_weight_ || 0);
			dialog.set_value("net_weight", doc.metal_and_finding_weight || 0);
			dialog.set_value("net_weight_2", flt(doc.metal_and_finding_weight, 2) || 0);
			// dialog.set_value(
			// 	"gross_weight",
			// 	parseFloat(((doc.total_metal_weight) || 0) +
			// 	((doc.total_finding_weight_per_gram) || 0) +
			// 	((doc.total_diamond_weight_in_gms) || 0) +
			// 	((doc.total_gemstone_weight_in_gms) || 0)).toFixed(2)
			// );
			dialog.set_value("gross_weight", doc.gross_weight);
			// dialog.set_df_property("gross_weight", "precision", 2);
			dialog.set_value("finding_weight", doc.total_finding_weight_per_gram || 0);
			// Set diamond_weight with dynamic precision
			let diamond_weight = doc.diamond_weight || 0;

			dialog.set_value("diamond_weight", parseFloat(diamond_weight).toFixed(precision));
			dialog.set_df_property("diamond_weight", "precision", precision);

			let gemstone_weight = doc.gemstone_weight || 0;
			dialog.set_value("gemstone_weight", parseFloat(gemstone_weight).toFixed(precision));
			dialog.set_df_property("gemstone_weight", "precision", precision);
			dialog.set_value("other_weight", doc.other_weight || 0);

			// Sale Amount calculation
			if (dialog.get_value("sale_key")) {
				let sale_amount = dialog.get_value("sale_amount") || 0;
				let sale_key = dialog.get_value("sale_key") || 1;
				dialog.set_value("saleAmount", (sale_amount / sale_key).toFixed(2));
			}
		},
	});
};
function patch_barcode_scanner_for_serial_no_rows(frm) {
	if (frm.__serial_no_barcode_scanner_patched) {
		return;
	}

	let scanner = frm.cscript && frm.cscript.barcode_scanner;
	if (!scanner) {
		return;
	}

	frm.__serial_no_barcode_scanner_patched = true;

	let original_get_row_to_modify_on_scan = scanner.get_row_to_modify_on_scan;
	scanner.get_row_to_modify_on_scan = function (...args) {
		if (this.__scanning_serial_no) {
			return undefined;
		}
		return original_get_row_to_modify_on_scan.apply(this, args);
	};

	let original_update_table = scanner.update_table;
	scanner.update_table = function (data) {
		this.__scanning_serial_no = !!data.serial_no;
		return original_update_table.call(this, data);
	};
}

// Assigned directly rather than via set_value: setting the header warehouse that
// way makes ERPNext set (and fetch stock for) the warehouse of every row.
function apply_serial_no_details(frm, cdt, cdn, details) {
	let child = locals[cdt][cdn];
	child.bom = details.custom_bom_no;
	child.custom_gross_weight = details.custom_gross_wt;
	if (details.warehouse) {
		child.warehouse = details.warehouse;
		if (!frm.doc.set_warehouse) {
			frm.doc.set_warehouse = details.warehouse;
			frm.refresh_field("set_warehouse");
		}
	}
	frm.dirty();
	frm.refresh_field("items");
}

// ERPNext's serial_no handler runs a full get_item_details for a row without an
// item_code; such rows are filled by fill_items_from_serial_no instead.
function patch_serial_no_item_trigger(frm) {
	if (frm.__serial_no_trigger_patched || !frm.cscript || !frm.cscript.serial_no) {
		return;
	}
	frm.__serial_no_trigger_patched = true;

	let original_serial_no = frm.cscript.serial_no;
	frm.cscript.serial_no = function (doc, cdt, cdn) {
		let row = locals[cdt] && locals[cdt][cdn];
		if (cdt === "Sales Order Item" && row && row.serial_no && !row.item_code) {
			row.use_serial_batch_fields = 1;
			return;
		}
		return original_serial_no.apply(this, arguments);
	};
}

// The grid's CSV upload writes row values directly without firing field
// triggers, so rows arrive with a serial_no but no item_code. Fill them all in
// one server call after the grid refreshes; per-row triggers would fire an
// item details call and a full form refresh for every row and freeze the page.
function patch_items_grid_for_serial_upload(frm) {
	if (frm.__serial_upload_patched) {
		return;
	}

	let grid = frm.fields_dict.items && frm.fields_dict.items.grid;
	if (!grid) {
		return;
	}

	frm.__serial_upload_patched = true;
	frm.__serial_not_found = new Set();

	let fill_rows = frappe.utils.debounce(() => fill_items_from_serial_no(frm), 300);
	let original_refresh = grid.refresh;
	grid.refresh = function (...args) {
		let result = original_refresh.apply(this, args);
		if (!frm.__serial_filling && get_rows_to_fill_from_serial_no(frm).length) {
			fill_rows();
		}
		return result;
	};
}

function get_rows_to_fill_from_serial_no(frm) {
	// The form object is reused across documents; serials not found on one
	// order must be looked up again on the next.
	if (frm.__serial_not_found_doc !== frm.doc.name) {
		frm.__serial_not_found = new Set();
		frm.__serial_not_found_doc = frm.doc.name;
	}
	return (frm.doc.items || []).filter(
		(d) => d.serial_no && !d.item_code && !frm.__serial_not_found.has(d.serial_no)
	);
}

function fill_items_from_serial_no(frm) {
	let rows = get_rows_to_fill_from_serial_no(frm);
	if (frm.__serial_filling || !rows.length) {
		return;
	}

	frm.__serial_filling = true;
	frappe
		.call({
			method: "jewellery_erpnext.jewellery_erpnext.doc_events.sales_order.fill_items_from_serial_no",
			args: { serial_nos: [...new Set(rows.map((d) => d.serial_no))] },
			// Only an upload needs the overlay; a typed serial fills in well under a second.
			freeze: rows.length > 5,
			freeze_message: __("Fetching item details from Serial No..."),
		})
		.then((r) => {
			if (!r.message) {
				return;
			}

			let { details, missing } = r.message;
			// Assigned directly (not via set_value) so per-row triggers don't fire;
			// the remaining item details and rates are filled on save.
			rows.forEach((d) => {
				let values = details[d.serial_no];
				if (!values) {
					return;
				}
				let { warehouse, ...item_values } = values;
				Object.assign(d, item_values);
				d.qty = d.qty || 1;
				// Uploaded rows skip the items_add event that copies the header date.
				d.delivery_date = d.delivery_date || frm.doc.delivery_date;
				d.stock_qty = d.qty * d.conversion_factor;
				if (warehouse) {
					d.warehouse = warehouse;
					if (!frm.doc.set_warehouse) {
						frm.doc.set_warehouse = warehouse;
					}
				}
			});

			frm.dirty();
			frm.refresh_field("items");
			frm.refresh_field("set_warehouse");

			if (missing.length) {
				missing.forEach((serial_no) => frm.__serial_not_found.add(serial_no));
				frappe.msgprint({
					title: __("Serial No Not Found"),
					message: __("Could not fetch Item Code for these Serial Nos: {0}", [missing.join(", ")]),
					indicator: "orange",
				});
			}
		})
		// frappe.call returns a jQuery promise, which has no .finally (TypeError
		// left __serial_filling stuck true and aborted multi-row paste).
		.always(() => {
			frm.__serial_filling = false;
		});
}

function is_bom_job_pending(frm) {
	return !frm.is_new() && frm.doc.__onload && frm.doc.__onload.bom_job_pending;
}

function throw_if_bom_job_pending(frm) {
	if (is_bom_job_pending(frm)) {
		frappe.throw({
			title: __("BOM creation in progress"),
			message: __(
				"BOMs for this Sales Order are still being created. Please wait for the form to refresh."
			),
		});
	}
}

// Large draft orders create their BOMs in a background job after saving (see
// enqueue_bom_creation); reload the form with the rates once it is done.
function listen_for_background_bom_job(frm) {
	if (frm.__bom_job_listener) {
		return;
	}
	frm.__bom_job_listener = true;

	frappe.realtime.on("so_bom_job_done", (data) => {
		if (!data || data.sales_order !== frm.doc.name) {
			return;
		}
		frm.reload_doc().then(() => {
			if (data.error) {
				frappe.msgprint({
					title: __("BOM creation failed"),
					message: __("BOMs could not be created: {0}", [data.error]),
					indicator: "red",
				});
			} else if (data.failure_message) {
				frappe.msgprint({
					title: __("BOM not created for {0} rows", [data.failures]),
					message: data.failure_message,
					indicator: "orange",
				});
			} else {
				frappe.show_alert({ message: __("BOMs and rates are ready"), indicator: "green" });
			}
		});
	});
}

function scan_api_call(input, callback) {
	frappe
		.call({
			method: "erpnext.stock.utils.scan_barcode",
			args: {
				search_value: input,
			},
		})
		.then((r) => {
			callback(r);
		});
}

function update_dialog_values(dialog, scanned_item, r, row) {
	const { item_code, barcode, batch_no, serial_no } = r.message;

	dialog.set_value("barcode_scanner", "");
	if (item_code === scanned_item) {
		if (serial_no) {
			dialog.set_value("serial_no", serial_no);
			row.serial_no = serial_no;
		}
	}
}

let add_row = (serial_no, frm, row) => {
	/*
	  function to add row of Sales Invoice Item table using bom details
	  args:
		  serial_no: link of serail no( to fetch bom using serial)
		  frm: current form
		  row: current row
  */
	return new Promise((resolve, reject) => {
		let new_row;
		frappe.call({
			method: "jewellery_erpnext.jewellery_erpnext.doc_events.bom.get_bom_details",
			freeze: true,
			args: {
				serial_no: serial_no,
				customer: frm.doc.customer,
			},
			callback: function (r) {
				if (r.message) {
					let bom = r.message;
					new_row = frm.add_child("items");
					new_row.item_code = bom.item;
					new_row.serial_no = bom.tag_no;
					new_row.bom = bom.name;
					frappe.model.set_value(new_row.doctype, new_row.name, "bom", bom.name);

					// Fetch and set warehouse
					frappe.db.get_value("Serial No", serial_no, "warehouse").then((r) => {
						if (r.message && r.message.warehouse) {
							frappe.model.set_value(
								new_row.doctype,
								new_row.name,
								"warehouse",
								r.message.warehouse
							);
							if (!frm.doc.set_warehouse) {
								frm.set_value("set_warehouse", r.message.warehouse);
							}
						}
					});

					refresh_field("items");
					frm.trigger("item_code", new_row.doctype, new_row.name);
					frm.script_manager.trigger("item_code", new_row.doctype, new_row.name);
					row = new_row;
					resolve(new_row);
				} else {
					reject("Failed to fetch BOM details");
				}
			},
		});
	});
};

// Customer-supplied gold/diamond/stone weights only mean something on Outwork orders.
const OUTWORK_CUSTOMER_FIELDS = [
	"custom_customer_gold_weight",
	"custom_customer_diamond_weight",
	"custom_customer_stone_weight",
];
// The Yes/No ownership flags the weights stand in for on Outwork; still read by
// Manufacturing Plan, so only their grid columns are hidden.
const CUSTOMER_FLAG_FIELDS = ["custom_customer_gold", "custom_customer_diamond", "custom_customer_stone"];

function toggle_outwork_customer_columns(frm) {
	const grid = frm.fields_dict.items && frm.fields_dict.items.grid;
	if (!grid) return;
	include_outwork_columns_in_saved_layout(grid);
	const is_outwork = frm.doc.sales_type === "Outwork";
	grid.set_column_disp_in_list_view(OUTWORK_CUSTOMER_FIELDS, is_outwork);
	grid.set_column_disp_in_list_view(CUSTOMER_FLAG_FIELDS, !is_outwork);
}

// A user's saved grid layout (⚙ settings) replaces in_list_view entirely, so the weight
// columns would never appear for anyone who had saved one. On Outwork orders append them
// to that layout for display only; the saved settings themselves are left untouched.
function include_outwork_columns_in_saved_layout(grid) {
	if (grid.__outwork_columns_patched) return;
	grid.__outwork_columns_patched = true;

	const setup_user_defined_columns = grid.setup_user_defined_columns;
	grid.setup_user_defined_columns = function () {
		setup_user_defined_columns.apply(this, arguments);
		if (!this.user_defined_columns.length || this.frm.doc.sales_type !== "Outwork") return;

		const shown = new Set(this.user_defined_columns.map((df) => df.fieldname));
		for (const fieldname of OUTWORK_CUSTOMER_FIELDS) {
			const df = !shown.has(fieldname) && this.docfields.find((d) => d.fieldname === fieldname);
			if (df) this.user_defined_columns.push(df);
		}
	};
}

let get_sales_type = (frm) => {
	// get purchase type using customer
	frm.set_value("sales_type", "");
	if (frm.doc.customer) {
		frappe.call({
			method: "jewellery_erpnext.utils.get_type_of_party",
			freeze: true,
			args: {
				doc: "Sales Type Multiselect",
				parent: frm.doc.customer,
				field: "sales_type",
			},
			callback: function (r) {
				frm.set_value("sales_type", r.message || "");
			},
		});
	}
};

// One serial, one open Sales Order (doc_events/sales_order_serial_hold.py).
frappe.ui.form.on("Sales Order", {
	refresh: function (frm) {
		// An order's BOMs keep naming it, so Cancel must not offer to cancel them too.
		const ignored = frm.ignore_doctypes_on_cancel_all || [];
		if (!ignored.includes("BOM")) frm.ignore_doctypes_on_cancel_all = [...ignored, "BOM"];

		if (!frm.doc.custom_closed) return;
		frm.disable_save();
		frm.page.set_indicator(__("Closed"), "gray");
		frm.dashboard.clear_headline(); // drops "Submit this document to confirm"
		frm.set_intro(
			__("Closed: {0}", [frappe.utils.escape_html(frm.doc.custom_closed_reason || "")]),
			"orange"
		);
	},
	before_save: async function (frm) {
		delete frm.doc.__so_close_reason;
		const { message: holds } = await frappe.call({
			method: "jewellery_erpnext.jewellery_erpnext.doc_events.sales_order_serial_hold.get_serial_holds",
			args: { doc: frm.doc },
		});
		// A submitted order, or a draft this user may not close: the server explains why.
		if (!holds || !holds.length || holds.some((hold) => !hold.can_close)) return;

		const reason = await ask_to_close_sales_orders(holds);
		if (!reason) {
			frappe.validated = false;
			return;
		}
		frm.doc.__so_close_reason = reason;
	},
});

// Resolves to the reason on "Yes", or to null if the user says no or closes the dialog.
function ask_to_close_sales_orders(holds) {
	const escape = frappe.utils.escape_html;
	const orders = [...new Set(holds.map((hold) => hold.sales_order))];
	const lines = orders.map((order) => {
		const shared = holds.filter((hold) => hold.sales_order === order);
		const left_out = shared[0].left_out;
		let line = __("Sales Order {0} already exists for Serial No {1}. It will be closed.", [
			escape(order).bold(),
			escape(shared.map((hold) => hold.serial_no).join(", ")).bold(),
		]);
		if (left_out.length) {
			line += `<br>${__("Not in this new order, so they will be dropped ({0}):", [
				left_out.length,
			])}<div style="max-height: 150px; overflow-y: auto">${escape(left_out.join(", "))}</div>`;
		}
		return `<p>${line}</p>`;
	});

	return new Promise((resolve) => {
		let reason = null;
		const dialog = new frappe.ui.Dialog({
			title: __("Sales Order already created"),
			fields: [
				{
					fieldtype: "HTML",
					options: `${lines.join("")}<p>${__("Close and create a new one?")}</p>`,
				},
				{
					fieldtype: "Select",
					fieldname: "reason",
					label: __("Reason"),
					options: [
						"",
						"Order Requirement Changed",
						"Duplicate Sales Order",
						"Wrong Order Entry",
						"Customer Order Cancelled",
					],
					reqd: 1,
				},
			],
			primary_action_label: __("Yes"),
			primary_action(values) {
				reason = (values.reason || "").trim();
				if (reason) dialog.hide();
			},
			secondary_action_label: __("No"),
			secondary_action: () => dialog.hide(),
		});
		dialog.onhide = () => resolve(reason);
		dialog.show();
	});
}
