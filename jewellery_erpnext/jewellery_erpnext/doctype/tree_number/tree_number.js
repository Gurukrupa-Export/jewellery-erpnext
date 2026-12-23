// Copyright (c) 2023, Nirali and contributors
// For license information, please see license.txt

frappe.ui.form.on("Tree Number", {
	refresh(frm) {
		// Issue Material posts a Stock Entry on both standalone and casting trees.
		// Receive Material returns leftover material for both tree kinds: standalone trees receive
		// directly; casting trees return the post-cast leftover after the Employee IR books output.
		// The dialog's pending>0 filter + the server (recv+loss)<=pending cap keep it leftover-only.
		if (frm.is_new()) return;

		let status = frm.doc.status;
		if (["Draft", "Issued", "Partially Received"].includes(status)) {
			frm.add_custom_button(__("Issue Material"), () => issue_material_dialog(frm), __("Material"));
		}
		// Receive is only meaningful while the tree still holds material. Server-side the
		// (recv+loss)<=pending cap enforces this; hiding the button just avoids offering an
		// action that can only fail. Never rely on this alone.
		if (["Issued", "Partially Received"].includes(status) && tree_pending(frm) > 0) {
			frm.add_custom_button(__("Receive Material"), () => receive_material_dialog(frm), __("Material"));
		}
		render_work_order_summary(frm);
		render_balance_summary(frm);
		render_batch_balance(frm);
		// Submit Tree: manual finalize once the tree has had some receive activity (Received or
		// Partially Received). Locks the tree at "Submitted" — no further Issue/Receive
		// (server-enforced). A Partially Received tree writes off its remaining pending as loss first.
		if (["Received", "Partially Received"].includes(status)) {
			frm.add_custom_button(
				__("Submit Tree"),
				() => {
					let msg =
						status === "Received"
							? __(
									"Finalize this tree? It will be locked at 'Submitted' — no further Issue/Receive."
							  )
							: __(
									"This tree is only Partially Received. Submitting will write off the remaining pending as loss (to Scrap) and lock the tree at 'Submitted' — no further Issue/Receive. Continue?"
							  );
					frappe.confirm(msg, () => {
						frm.call({
							method: "submit_tree",
							doc: frm.doc,
							freeze: true,
							freeze_message: __("Submitting..."),
						}).then((r) => {
							if (!r.exc) {
								frappe.show_alert({ message: __("Tree submitted"), indicator: "green" });
								frm.reload_doc();
							}
						});
					});
				},
				__("Material")
			);
		}
		// A submitted (locked) tree exposes no mutation actions.
		if (status !== "Submitted") {
			frm.add_custom_button(
				__("Reverse Tree Stock Entries"),
				() => {
					frappe.confirm(
						__("Cancel all Stock Entries this tree created and reset its ledger?"),
						() => {
							frm.call({
								method: "reverse_tree_stock_entries",
								doc: frm.doc,
								freeze: true,
								freeze_message: __("Reversing..."),
							}).then((r) => {
								if (!r.exc) {
									frappe.show_alert({
										message: __("Reversed {0} Stock Entry(s)", [
											(r.message || []).length,
										]),
										indicator: "orange",
									});
									frm.reload_doc();
								}
							});
						}
					);
				},
				__("Material")
			);
		}
	},
	department(frm) {
		// Default the Issue source to the department's Raw Material warehouse.
		if (!frm.doc.department || frm.doc.source_warehouse) return;
		frappe.db
			.get_value(
				"Warehouse",
				{ department: frm.doc.department, warehouse_type: "Raw Material", disabled: 0 },
				"name"
			)
			.then((r) => {
				if (r && r.message && r.message.name) frm.set_value("source_warehouse", r.message.name);
			});
	},
	tree_wax_wt(frm) {
		frm.trigger("compute_gold_wt");
	},
	metal_touch(frm) {
		frm.trigger("compute_gold_wt");
	},
	compute_gold_wt(frm) {
		// Mirror of main_slip.js:147-168 — Wax Tree Weight -> Computed Gold Weight
		if (!frm.doc.metal_touch || !frm.doc.tree_wax_wt) {
			frm.set_value("computed_gold_wt", 0);
			return;
		}
		let field_map = {
			"10KT": "wax_to_gold_10",
			"14KT": "wax_to_gold_14",
			"18KT": "wax_to_gold_18",
			"22KT": "wax_to_gold_22",
			"24KT": "wax_to_gold_24",
		};
		let field = field_map[frm.doc.metal_touch];
		if (!field) return;
		frappe.db.get_value("Manufacturing Setting", frm.doc.manufacturer, field, (r) => {
			frm.set_value("computed_gold_wt", flt(frm.doc.tree_wax_wt) * flt(r[field]));
		});
	},
	powder_wt(frm) {
		frm.trigger("calculate_powder_wt");
	},
	is_wax_setting(frm) {
		frm.trigger("calculate_powder_wt");
	},
	calculate_powder_wt(frm) {
		// Mirror of main_slip.js:86-145 — Powder Wt -> water / boric / special powder weights
		if (!frm.doc.powder_wt) {
			frm.set_value("water_weight", 0);
			frm.set_value("boric_powder_weight", 0);
			frm.set_value("special_powder_weight", 0);
			return;
		}
		frappe.db.get_value(
			"Manufacturing Setting",
			frm.doc.manufacturer,
			[
				"powder_value",
				"water_value",
				"boric_value",
				"special_powder_boric_value",
				"power_value_individual",
				"water_value_individual",
			],
			(r) => {
				let water_value = r.water_value;
				let powder_value = r.powder_value;
				if (frm.doc.is_wax_setting) {
					water_value = r.water_value_individual;
					powder_value = r.power_value_individual;
					frm.set_value(
						"boric_powder_weight",
						(frm.doc.powder_wt * r.boric_value) / r.powder_value
					);
					frm.set_value(
						"special_powder_weight",
						(frm.doc.powder_wt * r.special_powder_boric_value) / r.powder_value
					);
				} else {
					frm.set_value("boric_powder_weight", 0);
					frm.set_value("special_powder_weight", 0);
				}
				frm.set_value("water_weight", (frm.doc.powder_wt * water_value) / powder_value);
			}
		);
	},
});

// No client-side recompute of pending_qty. issue/receive/loss are ledger-owned and read-only,
// written only by the Issue/Receive Material server paths; pending is derived exactly once, in
// TreeNumber.calculate_material_pending. A client mirror could only ever disagree with it.

function tree_pending(frm) {
	// Unfloored on purpose: a negative total means the tree is over-drawn, and that must read
	// as "nothing available to receive", not wrap around into a positive.
	return (frm.doc.material_details || []).reduce(
		(total, row) => total + (flt(row.issue_qty) - flt(row.receive_qty) - flt(row.loss_qty)),
		0
	);
}

function render_balance_summary(frm) {
	let rows = frm.doc.material_details || [];
	if (!rows.length) return;

	let body = rows
		.map((row) => {
			// Rounded to the ledger's qty precision (3, tree_material_balance.qty_precision) before the
			// sign test: unrounded, float noise such as 1170.060 - 1169.990 - 0.070 = -1e-13 flagged
			// ~4 in 10 fully balanced rows as over-drawn.
			let pending = flt(flt(row.issue_qty) - flt(row.receive_qty) - flt(row.loss_qty), 3);
			// Surface an over-draw instead of letting it hide in a column of numbers.
			let flag =
				pending < 0
					? ' <span class="indicator-pill red" style="white-space:nowrap">over-drawn</span>'
					: "";
			// Received splits by provenance and the halves must add back up. A gap means a
			// writer drifted (or the row predates the split and was never backfilled), so
			// show it rather than quietly rendering three numbers that do not reconcile.
			let split = flt(row.wo_receive_qty) + flt(row.manual_receive_qty);
			let split_flag =
				Math.abs(split - flt(row.receive_qty)) > 0.0005
					? ' <span class="indicator-pill orange" style="white-space:nowrap">unsplit</span>'
					: "";
			return `<tr>
				<td>${frappe.utils.escape_html(row.item_code || "")}</td>
				<td class="text-right">${format_number(row.issue_qty)}</td>
				<td class="text-right">${format_number(row.receive_qty)}${split_flag}</td>
				<td class="text-right">${format_number(row.wo_receive_qty)}</td>
				<td class="text-right">${format_number(row.manual_receive_qty)}</td>
				<td class="text-right">${format_number(row.loss_qty)}</td>
				<td class="text-right">${format_number(pending)}${flag}</td>
			</tr>`;
		})
		.join("");

	// width:auto overrides Bootstrap's .table width:100%, which spread the leftover width across
	// every column as empty space: each column is now as wide as its widest header or value.
	// nowrap keeps every header and value on one line; the wrapper scrolls on narrow screens.
	let columns = [
		[__("Item"), ""],
		[__("Issued"), "text-right"],
		[__("Received"), "text-right"],
		[__("Receive MWO"), "text-right"],
		[__("Receive unused Material"), "text-right"],
		[__("Loss"), "text-right"],
		[__("Pending"), "text-right"],
	];
	let header = columns.map(([label, cls]) => `<th class="${cls}">${label}</th>`).join("");
	frm.dashboard.add_section(
		`<div style="overflow-x:auto"><table class="table table-bordered table-sm" style="width:auto; white-space:nowrap">
			<thead><tr>${header}</tr></thead>
			<tbody>${body}</tbody>
		</table></div>`,
		__("Material Balance")
	);
}

// Inline style for a wrapper that grows to the height of its column and stacks its content.
const FILL_COLUMN = "display:flex; flex-direction:column; flex:1 1 auto;";

function render_work_order_summary(frm) {
	// Issued / Received / Pending work orders, from the tree's Issue Employee IR and the casting
	// Receives pinned to it. Worked out server-side on every load (tree_number.get_work_order_summary)
	// and drawn into the tree_number_summary HTML field, beside Posting Date ... Company Abbr.
	let $wrapper = frm.fields_dict.tree_number_summary && frm.fields_dict.tree_number_summary.$wrapper;
	if (!$wrapper) return;
	// Cleared first so a tree opened after another never shows the previous tree's numbers, and a
	// reply that lands after a newer refresh (or after the form moved to another tree) is dropped.
	$wrapper.empty();
	let token = (frm.__wo_summary_token = (frm.__wo_summary_token || 0) + 1);
	let name = frm.doc.name;
	frappe
		.call({
			method: "jewellery_erpnext.jewellery_erpnext.doctype.tree_number.tree_number.get_work_order_summary",
			args: { tree_number: name },
		})
		.then((r) => {
			if (token !== frm.__wo_summary_token || frm.doc.name !== name) return;
			let summary = r.message;
			if (!summary) return;
			let heading = `<label class="control-label">${__("Tree Number Summary")}</label>`;
			if (!summary.issued) {
				$wrapper.html(
					`${heading}<p class="text-muted">${__("No work orders issued to this tree.")}</p>`
				);
				return;
			}
			let pending_style = summary.pending > 0 ? " color: var(--orange-600);" : "";
			// One row per figure, label on the left and value on the right. The table fills the
			// whole column: full width, and full height down to the bottom of the section.
			let view = `<button class="btn btn-xs btn-default view-work-orders">${__("View")}</button>`;
			let rows = [
				[__("Issued"), cint(summary.issued), ""],
				[__("Received"), cint(summary.received), ""],
				[__("Pending"), `<b>${cint(summary.pending)}</b>`, pending_style],
				[__("Work Orders"), view, ""],
			]
				.map(([label, value, style]) => {
					// Rows grow to fill the column, so centre each label and value in its row.
					let cell = `vertical-align:middle;${style}`;
					return `<tr><th style="vertical-align:middle">${label}</th><td class="text-right" style="${cell}">${value}</td></tr>`;
				})
				.join("");
			let $summary = $(`<div style="${FILL_COLUMN}">${heading}
				<div style="${FILL_COLUMN} overflow-x:auto">
					<table class="table table-bordered table-sm"
						style="width:100%; height:100%; flex:1; margin-bottom:0; white-space:nowrap">
						<thead><tr>
							<th style="vertical-align:middle">${__("Status")}</th>
							<th class="text-right" style="vertical-align:middle">${__("Manufacturing Work Orders")}</th>
						</tr></thead>
						<tbody>${rows}</tbody>
					</table>
				</div></div>`);
			$summary.find(".view-work-orders").on("click", () => work_order_dialog(summary));
			$wrapper.empty().append($summary);
			// The section's columns already stretch to the same height (.section-body is a flex
			// row), but the column's own wrappers are only as tall as their content. Stretch this
			// column's chain -- .form-column > form > the field's wrapper -- so the table above can
			// fill it. The summary is the only field in its column, so nothing else moves.
			let $column = $wrapper.closest(".form-column");
			[$column, $column.children("form"), $wrapper].forEach(($el) =>
				$el.css({ display: "flex", "flex-direction": "column", flex: "1 1 auto" })
			);
		});
}

function work_order_dialog(summary) {
	let rows = summary.work_orders || [];
	let esc = (v) => frappe.utils.escape_html(v == null ? "" : String(v));
	let link = (doctype, name) =>
		name
			? `<a href="/app/${frappe.router.slug(doctype)}/${encodeURIComponent(name)}">${esc(name)}</a>`
			: "";

	let render = (filter) => {
		let shown = filter === "All" ? rows : rows.filter((d) => d.status === filter);
		if (!shown.length) return `<p class="text-muted">${__("No work orders.")}</p>`;
		let body = shown
			.map((d) => {
				let color = d.status === "Pending" ? "orange" : "green";
				return `<tr>
					<td>${link("Manufacturing Work Order", d.manufacturing_work_order)}</td>
					<td>${esc(d.item_code)}</td>
					<td><span class="indicator-pill ${color}">${__(d.status)}</span></td>
					<td>${link("Employee IR", d.receive_eir)}</td>
					<td>${d.received_on ? esc(frappe.datetime.str_to_user(d.received_on)) : ""}</td>
					<td class="text-right">${d.receive_eir ? format_number(d.received_gross_wt_with_finding) : ""}</td>
				</tr>`;
			})
			.join("");
		return `<div style="overflow-x:auto"><table class="table table-bordered table-sm">
			<thead><tr>
				<th>${__("Work Order")}</th>
				<th>${__("Item")}</th>
				<th>${__("Status")}</th>
				<th>${__("Receive Employee IR")}</th>
				<th>${__("Received On")}</th>
				<th class="text-right">${__("Receive Gross Wt + Finding")}</th>
			</tr></thead>
			<tbody>${body}</tbody>
		</table></div>`;
	};

	let default_filter = summary.pending > 0 ? "Pending" : "All";
	let d = new frappe.ui.Dialog({
		title: __("Work Orders — Issued {0}, Received {1}, Pending {2}", [
			cint(summary.issued),
			cint(summary.received),
			cint(summary.pending),
		]),
		size: "extra-large",
		fields: [
			{
				fieldtype: "Select",
				fieldname: "filter",
				label: __("Show"),
				options: ["All", "Pending", "Received"].join("\n"),
				default: default_filter,
				onchange: () => d.fields_dict.list.$wrapper.html(render(d.get_value("filter"))),
			},
			{ fieldtype: "HTML", fieldname: "list" },
		],
	});
	d.fields_dict.list.$wrapper.html(render(default_filter));
	d.show();
}

function render_batch_balance(frm) {
	// Per batch: what this tree moved in and out of its MSL warehouse and what the warehouse holds,
	// plus whether it holds enough for every open tree there. Rendered server-side
	// (tree_batch_balance.py) -- the same table the Receive shortfall error shows. Only where
	// Receive can still run; the server returns nothing for other trees either.
	if (!["Issued", "Partially Received"].includes(frm.doc.status) || !frm.doc.msl_warehouse) {
		return;
	}
	if (tree_pending(frm) <= 0) return;
	frappe
		.call({
			method: "jewellery_erpnext.jewellery_erpnext.doctype.tree_number.tree_number.get_batch_balance",
			args: { tree_number: frm.doc.name },
		})
		.then((r) => {
			if (r.message) frm.dashboard.add_section(r.message, __("Batch-wise Balance"));
		});
}

function issue_material_dialog(frm) {
	frappe.prompt(
		[
			{
				fieldtype: "Link",
				options: "Item",
				fieldname: "item_code",
				label: __("Item"),
				reqd: 1,
				// Convenience only -- the server rejects a metal mismatch regardless. This just
				// stops offering items that cannot be issued (including the master alloys, which
				// carry no Metal Touch/Purity at all). Metal COLOUR is intentionally not filtered:
				// a multicolour tree legitimately holds one row per colour.
				get_query: () => ({
					query: "jewellery_erpnext.jewellery_erpnext.doctype.tree_number.tree_number.tree_metal_item_query",
					filters: { tree_number: frm.doc.name },
				}),
			},
			{ fieldtype: "Float", fieldname: "qty", label: __("Qty"), reqd: 1 },
			{
				fieldtype: "Link",
				options: "Warehouse",
				fieldname: "source_warehouse",
				label: __("Source Warehouse"),
				default: frm.doc.source_warehouse,
				description: __("Defaults to the department's Raw Material warehouse."),
			},
		],
		(values) => {
			frm.call({
				method: "issue_material",
				doc: frm.doc,
				args: values,
				freeze: true,
				freeze_message: __("Issuing Material..."),
			}).then((r) => {
				if (!r.exc) {
					frappe.show_alert({
						message: __("Issued via Stock Entry {0}", [r.message]),
						indicator: "green",
					});
					frm.reload_doc();
				}
			});
		},
		__("Issue Material"),
		__("Issue")
	);
}

function receive_material_dialog(frm) {
	let pending_rows = (frm.doc.material_details || []).filter((d) => flt(d.pending_qty) > 0);
	if (!pending_rows.length) {
		frappe.msgprint(__("No pending material to receive."));
		return;
	}

	// Receive Material returns leftover: all issued material (standalone) or the post-cast leftover
	// (casting trees). The per-item pending cap on the server keeps casting returns leftover-only.
	let grid_fields = [
		{
			fieldtype: "Link",
			options: "Item",
			fieldname: "item_code",
			label: __("Item"),
			read_only: 1,
			in_list_view: 1,
			columns: 4,
		},
		{
			fieldtype: "Float",
			fieldname: "pending_qty",
			label: __("Pending"),
			read_only: 1,
			in_list_view: 1,
			columns: 2,
		},
		{
			fieldtype: "Float",
			fieldname: "receive_qty",
			label: __("Receive Qty"),
			in_list_view: 1,
			columns: 3,
		},
		{
			fieldtype: "Float",
			fieldname: "loss_qty",
			label: __("Loss Qty"),
			in_list_view: 1,
			columns: 3,
		},
	];

	let fields = [
		{
			fieldtype: "Table",
			fieldname: "rows",
			label: __("Material"),
			cannot_add_rows: true,
			cannot_delete_rows: true,
			in_place_edit: false,
			data: pending_rows.map((row) => ({
				item_code: row.item_code,
				pending_qty: row.pending_qty,
				receive_qty: 0,
				loss_qty: 0,
			})),
			fields: grid_fields,
		},
	];

	let d = new frappe.ui.Dialog({
		title: __("Receive Material"),
		size: "large",
		fields: fields,
		primary_action_label: __("Receive"),
		primary_action: (data) => {
			let rows = (data.rows || []).filter((r) => flt(r.receive_qty) > 0 || flt(r.loss_qty) > 0);
			if (!rows.length) {
				frappe.msgprint(__("Enter a Receive Qty or Loss Qty on at least one row."));
				return;
			}
			frm.call({
				method: "receive_material",
				doc: frm.doc,
				args: { rows: JSON.stringify(rows) },
				freeze: true,
				freeze_message: __("Receiving Material..."),
			}).then((r) => {
				if (!r.exc) {
					d.hide();
					// receive_material returns a list of 1-2 SE names (received transfer + loss Repack).
					let names = Array.isArray(r.message) ? r.message.join(", ") : r.message;
					frappe.show_alert({
						message: __("Received via Stock Entry(s) {0}", [names]),
						indicator: "green",
					});
					frm.reload_doc();
				}
			});
		},
	});
	d.show();
}
