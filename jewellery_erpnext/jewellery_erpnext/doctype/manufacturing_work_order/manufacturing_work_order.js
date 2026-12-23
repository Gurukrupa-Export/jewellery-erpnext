// Copyright (c) 2023, Nirali and contributors
// For license information, please see license.txt

frappe.ui.form.on("Manufacturing Work Order", {
	refresh: function (frm) {
		// A Refinery Work Order only takes material from its PMO's work orders; the regular
		// buttons (SNC, Split, Transfer Finding, unpack) do not apply to it.
		if (frm.doc.is_refinery_mwo) {
			frm.dashboard.set_headline_alert(
				__("Refinery Work Order: kept out of tagging and the regular manufacturing flow."),
				"orange"
			);
			if (frm.doc.docstatus == 1) {
				frm.add_custom_button(__("Material Transfer"), () => refinery_material_transfer(frm));
			}
			return;
		}
		if (frm.doc.docstatus == 1) {
			frappe.call({
				method: "jewellery_erpnext.customer_subcontracting.sub_utils.snc.validate_button_visibility",
				args: {
					mwo: frm.doc.name,
				},
				callback: function (r) {
					if (!r.message) return;
					frm.add_custom_button(__("Create SNC"), function () {
						frappe.call({
							method: "jewellery_erpnext.customer_subcontracting.sub_utils.snc.create_snc",
							args: {
								mwo: frm.doc.name,
							},
							freeze: true,
							freeze_message: __("Creating SNC"),
							callback: function (response) {
								if (!response.message) return;
								const make_receive =
									response.message.make_receive && response.message.make_receive.docname
										? response.message.make_receive.docname
										: __("Not created");
								// Gold taken back from another work order that ran on it (a swap).
								const swaps = (response.message.swaps || [])
									.map((swap) =>
										__("{0}: Material Receive {1}, Material Transfer {2}", [
											swap.lender,
											swap.make_receive || __("None"),
											swap.transfer || __("None"),
										])
									)
									.join("<br>");
								frappe.msgprint({
									title: __("SNC Created"),
									indicator: "green",
									message:
										__(
											"Material Receive: {0}<br>Metal Conversion: {1}<br>Material Transfer: {2}",
											[
												make_receive,
												(response.message.conversions || []).join(", ") || __("None"),
												(response.message.transfers || []).join(", ") || __("None"),
											]
										) +
										// The customer's gold passed on to each store the Regular gold came from.
										(response.message.rebalance
											? "<br>" + __("Store Transfer: {0}", [response.message.rebalance])
											: "") +
										(swaps ? "<br><br>" + __("Taken back from:") + "<br>" + swaps : ""),
								});
								frm.reload_doc();
							},
						});
					});
				},
			});
		}
		if (
			frm.doc.docstatus == 1 &&
			frm.doc.qty < 2 &&
			["In Process", "Not Started"].includes(frm.doc.status)
		) {
			frm.add_custom_button(__("Split Work Order"), function () {
				frm.trigger("split_work_order");
			});
		}
		// Single unpack button, Repair work orders only: unpacks the repaired serial
		// into the linked Repair Order's BOM raw materials as Customer Goods.
		//
		// Eligibility is decided server-side (get_unpack_eligibility) because none of what
		// it depends on -- the PMO's type, whether an unpack Stock Entry already exists --
		// lives on this form. The server re-validates all of it before posting anything,
		// so this call only decides what is shown, never what is allowed.
		if (frm.doc.docstatus == 1) {
			frappe.call({
				method: "jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_work_order.manufacturing_work_order.get_unpack_eligibility",
				args: { mwo: frm.doc.name },
				callback: (r) => {
					if (!r.message) return;
					if (r.message.eligible) {
						frm.add_custom_button(__("Unpack Serial No"), function () {
							frm.trigger("unpack_raw_material");
						});
					} else if (r.message.already_unpacked) {
						// Button stays hidden, but the entry that consumed the serial is one click away.
						frm.add_custom_button(__("Repair Unpack Entry"), function () {
							frappe.set_route("Form", "Stock Entry", r.message.stock_entry);
						});
					}
				},
			});
		}
		if (frm.doc.docstatus == 1 && frm.doc.is_without_so == 1) {
			// Finding Manufacturing - Without SO: one button sends what is left on the current
			// operation to the department Raw Material warehouse. Finish PMO / Transfer Finding
			// belong to findings made for a parent piece, which these orders do not have.
			frm.add_custom_button(__("Finish Operation"), function () {
				frappe.confirm(
					__(
						"Transfer the remaining material to the department Raw Material warehouse and finish the current operation?"
					),
					() =>
						frappe.call({
							method: "jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_work_order.doc_events.without_so_finish.finish_without_so_operation",
							args: { mwo: frm.doc.name },
							freeze: true,
							freeze_message: __("Finishing operation..."),
							callback: (r) => {
								if (!r.exc) frm.reload_doc();
							},
						})
				);
			});
		} else if (frm.doc.docstatus == 1 && frm.doc.is_finding_mwo == 1) {
			if (!frm.doc.final_transfer_entry) {
				frm.add_custom_button(__("Finish PMO"), function () {
					frm.trigger("transfer_to_raw");
				});
			}
			if (!frm.doc.finding_transfer_entry) {
				frm.add_custom_button(__("Transfer Finding"), function () {
					frm.trigger("transfer_finding");
				});
			}
		}
		// if (frm.doc.docstatus == 0 && frm.doc.department && frm.doc.department.startsWith("Serial Number")) {
		// 	frm.add_custom_button(__("Create Repack"), function () {
		// 		frappe.call({
		// 			method: "jewellery_erpnext.customer_subcontracting.sub_utils.repack.create_pending_repack",
		// 			args: {
		// 				mwo_name: frm.doc.name,
		// 			},
		// 			freeze: true,
		// 			freeze_message: __("Creating Repack..."),
		// 			callback: function (r) {
		// 				if (!r.exc) {
		// 					frappe.msgprint(__("Customer Gold Repack Created"));

		// 					frm.reload_doc();
		// 				}
		// 			},
		// 		});
		// 	});
		// }

		// Photoshop images live on THIS work order (never on the Item or the BOM).
		// Hide the section outright when the Design Code Item is not flagged, and
		// offer "Upload Missing Images" while either slot is still empty.
		toggle_photoshop_section(frm);

		set_html(frm);
	},
	before_submit: function (frm) {
		// Client-side intercept: on FG work orders whose Design Code Item is
		// flagged 'Is Photoshop Images', the Finish Front View AND Left View
		// images are mandatory ON THIS WORK ORDER. Catch it here so the user gets
		// the upload dialog instead of a bare server throw.
		if (!frm.doc.item_code || !frm.doc.for_fg) return;

		frappe.call({
			method: "jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_work_order.manufacturing_work_order.get_missing_photoshop_images",
			args: {
				manufacturing_work_order: frm.doc.name,
			},
			async: false,
			callback: function (r) {
				if (!r.message || !r.message.check_required) return;

				const missing = r.message.missing || [];
				if (!missing.length) return;

				const image_fields = r.message.image_fields || {};
				const labels = missing.map((f) => __(image_fields[f] || f));

				frappe.validated = false;
				frappe.msgprint({
					title: __("Missing Photoshop Images"),
					indicator: "orange",
					message: __(
						"MWO cannot be submitted. Finish <b>Front View</b> and <b>Left View</b> " +
							"images are mandatory on this work order.<br>" +
							"Missing: <b>{0}</b><br>" +
							"Attach them in the <b>Photoshop Images</b> section, or click " +
							"<b>Upload Missing Images</b> to upload them now.",
						[labels.join(", ")]
					),
				});
				// Open the upload dialog automatically
				setTimeout(function () {
					open_upload_images_dialog(frm);
				}, 500);
			},
		});
	},
	transfer_to_raw: function (frm) {
		frm.call({
			doc: frm.doc,
			method: "create_mfg_entry",
			freeze: true,
			freeze_message: __("Manufacturing...."),
			callback: (r) => {
				if (!r.exc) {
					frappe.msgprint(__("Manufacturing Entry has been generated."));
					frm.refresh();
				}
			},
		});
	},
	transfer_finding: function (frm) {
		const dialog = new frappe.ui.Dialog({
			title: __("Transfer to another MWO"),
			fields: [
				{
					fieldname: "mwo",
					fieldtype: "Link",
					options: "Manufacturing Work Order",
					label: "Manufacturing Work Order",
					reqd: 1,
					get_query: () => {
						return {
							filters: {
								manufacturing_order: frm.doc.manufacturing_order,
								docstatus: 1,
								is_finding_mwo: 0,
							},
						};
					},
				},
			],
			primary_action: function () {
				frm.doc.transfer_mwo = dialog.get_values()["mwo"];
				frm.call({
					doc: frm.doc,
					method: "transfer_to_mwo",
					freeze: true,
					freeze_message: __("Transfering...."),
					callback: (r) => {
						if (!r.exc) {
							frappe.msgprint(__("Material Tranfered to the MWO."));
							frm.refresh();
						}
					},
				});
				dialog.hide();
			},
			primary_action_label: __("Submit"),
		});
		dialog.show();
	},
	unpack_raw_material: function (frm) {
		frm.call({
			doc: frm.doc,
			method: "create_unpack_serial_no_stock_entry",
			freeze: true,
			freeze_message: __("Unpacking...."),
			callback: (r) => {
				if (!r.exc) {
					frappe.msgprint(__("Serial No unpacked into raw materials via {0}.", [r.message]));
					// Refresh re-runs the eligibility call, which now reports
					// already_unpacked and swaps the button for a link to the entry.
					frm.refresh();
				}
			},
		});
	},
	split_work_order: function (frm) {
		// Stock the work order's Material Requests already moved has to be reversed first:
		// list it and offer to cancel it, rather than let the split fail with that list.
		frappe.call({
			method: "jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_work_order.manufacturing_work_order.get_split_blocking_stock_entries",
			args: { docname: frm.doc.name },
			freeze: true,
			callback: function (r) {
				const blockers = r.message || {};
				if ((blockers.entries || []).length) {
					frm.events.confirm_split_cancel(frm, blockers);
				} else {
					frm.events.show_split_dialog(frm);
				}
			},
		});
	},
	confirm_split_cancel: function (frm, blockers) {
		const entries = blockers.entries
			.map(
				(se) =>
					`<li>${frappe.utils.get_form_link(
						"Stock Entry",
						se.name,
						true
					)} — ${frappe.utils.escape_html(
						se.stock_entry_type || ""
					)}, ${frappe.datetime.str_to_user(se.posting_date)}</li>`
			)
			.join("");
		const requests = blockers.material_requests
			.map((mr) => frappe.utils.get_form_link("Material Request", mr, true))
			.join(", ");
		let html = `<p>${__(
			"Material Request {0} has already moved stock. To split {1}, these Stock Entries will be cancelled, latest first:",
			[requests, `<b>${frappe.utils.escape_html(frm.doc.name)}</b>`]
		)}</p><ol>${entries}</ol>`;
		if ((blockers.stopped || []).length) {
			html += `<p>${__("Material Request {0} is Stopped and will be re-opened.", [
				blockers.stopped.join(", "),
			])}</p>`;
		}
		const dialog = new frappe.ui.Dialog({
			title: __("Cancel Stock Entries to Split"),
			fields: [{ fieldtype: "HTML", fieldname: "entries_html", options: html }],
			primary_action_label: __("Cancel Stock Entries"),
			primary_action: function () {
				dialog.disable_primary_action();
				frappe.call({
					method: "jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_work_order.manufacturing_work_order.cancel_split_blocking_stock_entries",
					args: { docname: frm.doc.name },
					freeze: true,
					callback: function () {
						dialog.hide();
						frm.reload_doc();
					},
					always: function () {
						dialog.enable_primary_action();
					},
				});
			},
		});
		dialog.show();
	},
	show_split_dialog: function (frm) {
		const dialog = new frappe.ui.Dialog({
			title: __("Update"),
			fields: [
				{
					fieldname: "split_count",
					fieldtype: "Int",
					label: "Split Into",
				},
			],
			primary_action: function () {
				frappe.call({
					method: "jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_work_order.manufacturing_work_order.create_split_work_order",
					freeze: true,
					args: {
						docname: frm.doc.name,
						company: frm.doc.company,
						manufacturer: frm.doc.manufacturer,
						count: dialog.get_values()["split_count"],
					},
					callback: function (r) {
						frm.reload_doc();
					},
				});
				dialog.hide();
			},
			primary_action_label: __("Submit"),
		});
		dialog.show();
		// dialog.$wrapper.find('.modal-dialog').css("max-width", "90%");
	},
	on_submit: function (frm) {
		let attempts = 0;
		function try_fetch_snc() {
			frappe.call({
				method: "frappe.client.get_list",
				args: {
					doctype: "Serial Number Creator",
					filters: { manufacturing_work_order: frm.doc.name, docstatus: ["!=", 2] },
					fields: ["name"],
					limit_page_length: 1,
				},
				callback: function (r) {
					if (r.message && r.message.length) {
						frappe.set_route("Form", "Serial Number Creator", r.message[0].name);
					} else {
						attempts++;
						if (attempts < 5) {
							setTimeout(try_fetch_snc, 2000); // retry after 2 seconds
						} else {
							frappe.msgprint("Serial Number Creator is not ready yet. Please refresh later.");
						}
					}
				},
			});
		}
		try_fetch_snc();
	},
});

// -------- Upload Missing Images Dialog --------

const PHOTOSHOP_IMAGE_SECTION = ["photoshop_images_section", "finish_front_view", "finish_left_view"];

// Show the Photoshop Images section (and the upload shortcut) only for FG work
// orders whose Design Code Item is flagged. The section is visible by default in
// the doctype, so a failed call leaves the fields reachable rather than stranded.
function toggle_photoshop_section(frm) {
	if (frm.doc.__islocal || !frm.doc.item_code || !frm.doc.for_fg) return;

	frappe.call({
		method: "jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_work_order.manufacturing_work_order.get_missing_photoshop_images",
		args: {
			manufacturing_work_order: frm.doc.name,
		},
		callback: function (r) {
			if (!r.message) return;

			const required = !!r.message.check_required;
			frm.toggle_display(PHOTOSHOP_IMAGE_SECTION, required);
			if (!required) return;

			if (frm.doc.docstatus == 0 && (r.message.missing || []).length) {
				frm.add_custom_button(
					__("Upload Missing Images"),
					function () {
						open_upload_images_dialog(frm);
					},
					__("Actions")
				);
			}
		},
	});
}

function open_upload_images_dialog(frm) {
	frappe.call({
		method: "jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_work_order.manufacturing_work_order.get_missing_photoshop_images",
		args: {
			manufacturing_work_order: frm.doc.name,
		},
		callback: function (r) {
			if (!r.message || !r.message.check_required) {
				frappe.msgprint(__("Photoshop images are not required for this work order."));
				return;
			}

			const image_fields = r.message.image_fields || {};
			const missing = r.message.missing || [];

			if (!missing.length) {
				frappe.msgprint(__("All images are already uploaded."));
				return;
			}

			// Only the two mandatory slots exist, and they are stored on this work
			// order alone - nothing is written to the Item or the Master BOM.
			let dialog_fields = [
				{
					fieldtype: "Section Break",
					label: __("Mandatory Finish Images ({0})", [frm.doc.name]),
				},
			];
			for (const fieldname of missing) {
				dialog_fields.push({
					fieldname: fieldname,
					fieldtype: "Attach Image",
					label: __(image_fields[fieldname] || fieldname),
					reqd: 1,
				});
			}

			const dlg = new frappe.ui.Dialog({
				title: __("Upload Missing Images"),
				fields: dialog_fields,
				size: "large",
				primary_action_label: __("Upload & Save"),
				primary_action: function () {
					// get_values() returns null when a mandatory slot is empty and has
					// already told the user which one.
					const values = dlg.get_values();
					if (!values) return;

					let images = {};
					for (const fieldname of missing) {
						if (values[fieldname]) images[fieldname] = values[fieldname];
					}

					if (!Object.keys(images).length) {
						frappe.msgprint(__("Please upload at least one image."));
						return;
					}

					frappe.call({
						method: "jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_work_order.manufacturing_work_order.update_photoshop_images",
						args: {
							manufacturing_work_order: frm.doc.name,
							images: JSON.stringify(images),
						},
						freeze: true,
						freeze_message: __("Saving images..."),
						callback: function (res) {
							if (res.message && res.message.success) {
								frappe.show_alert({
									message: __("Images saved on this work order."),
									indicator: "green",
								});
								dlg.hide();
								frm.reload_doc();
							}
						},
					});
				},
			});
			dlg.show();
		},
	});
}

// -------- HTML helpers --------

function set_html(frm) {
	if (frm.doc.__islocal && !frm.doc.is_last_operation) {
		frm.get_field("stock_entry_details").$wrapper.html("");
	}
	frappe.call({
		method: "jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_work_order.manufacturing_work_order.get_linked_stock_entries",
		args: {
			mwo_name: frm.doc.name,
		},
		callback: function (r) {
			frm.get_field("stock_entry_details").$wrapper.html(r.message);
		},
	});
	if (frm.doc.for_fg) {
		frappe.call({
			method: "jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_operation.manufacturing_operation.get_bom_summary",
			args: {
				design_id_bom: frm.doc.master_bom,
			},
			callback: function (r) {
				frm.get_field("bom_summary").$wrapper.html(r.message);
			},
		});
	}
}

const REFINERY_METHOD =
	"jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_work_order.doc_events.refinery_mwo";

function refinery_material_transfer(frm) {
	frappe.call({
		method: `${REFINERY_METHOD}.get_refinery_transfer_candidates`,
		args: { refinery_mwo: frm.doc.name },
		callback: (r) => {
			const rows = r.message || [];
			if (!rows.length) {
				frappe.msgprint(
					__("No work order of {0} is waiting in the refinery department.", [
						frm.doc.manufacturing_order,
					])
				);
				return;
			}
			const dialog = new frappe.ui.Dialog({
				title: __("Transfer to Refinery Work Order"),
				size: "large",
				fields: [
					{
						fieldname: "mwos",
						fieldtype: "Table",
						label: __("Work Orders"),
						cannot_add_rows: true,
						in_place_edit: false,
						data: rows.map((d) => ({ ...d, transfer: 1 })),
						fields: [
							{
								fieldname: "transfer",
								fieldtype: "Check",
								label: __("Transfer"),
								in_list_view: 1,
								columns: 1,
							},
							{
								fieldname: "name",
								fieldtype: "Link",
								options: "Manufacturing Work Order",
								label: __("Work Order"),
								in_list_view: 1,
								read_only: 1,
								columns: 4,
							},
							{
								fieldname: "manufacturing_operation",
								fieldtype: "Link",
								options: "Manufacturing Operation",
								label: __("Operation"),
								in_list_view: 1,
								read_only: 1,
								columns: 3,
							},
							{
								fieldname: "status",
								fieldtype: "Data",
								label: __("Status"),
								in_list_view: 1,
								read_only: 1,
								columns: 2,
							},
						],
					},
				],
				primary_action_label: __("Transfer"),
				primary_action: (values) => {
					const source_mwos = (values.mwos || []).filter((d) => d.transfer).map((d) => d.name);
					if (!source_mwos.length) {
						frappe.msgprint(__("Tick at least one work order."));
						return;
					}
					frappe.call({
						method: `${REFINERY_METHOD}.transfer_to_refinery_mwo`,
						args: { refinery_mwo: frm.doc.name, source_mwos },
						freeze: true,
						freeze_message: __("Transferring material"),
						callback: (res) => {
							if (res.exc) return;
							dialog.hide();
							frappe.show_alert({
								message: __("Stock Entries: {0}", [(res.message || []).join(", ")]),
								indicator: "green",
							});
							frm.reload_doc();
						},
					});
				},
			});
			dialog.show();
		},
	});
}
