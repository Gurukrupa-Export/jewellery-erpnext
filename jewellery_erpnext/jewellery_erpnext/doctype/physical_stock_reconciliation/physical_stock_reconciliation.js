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
