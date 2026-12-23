// Copyright (c) 2026, Nirali and contributors
// For license information, please see license.txt

const FCS_METHOD =
	"jewellery_erpnext.jewellery_erpnext.doctype.finding_combination_settings.finding_combination_settings.get_finding_attribute_values";
const FCS_SEPARATOR = " + ";

frappe.ui.form.on("Finding Combination Detail", {
	finding_combinations_add(frm, cdt, cdn) {
		open_combination_dialog(frm, cdt, cdn);
	},
	select_values(frm, cdt, cdn) {
		open_combination_dialog(frm, cdt, cdn);
	},
});

function split_combination(text) {
	return [
		...new Set(
			(text || "")
				.split("+")
				.map((v) => v.trim())
				.filter(Boolean)
		),
	];
}

function open_combination_dialog(frm, cdt, cdn) {
	const row = locals[cdt][cdn];
	const dialog = new frappe.ui.Dialog({
		title: __("Select Finding Combination (Row {0})", [row.idx]),
		fields: [
			{
				label: __("Finding Category"),
				fieldname: "categories",
				fieldtype: "MultiSelectList",
				reqd: 1,
				get_data(txt) {
					return frappe.xcall(FCS_METHOD, { attribute: "Finding Category", txt });
				},
			},
			{
				label: __("Finding Subcategory"),
				fieldname: "subcategories",
				fieldtype: "MultiSelectList",
				reqd: 1,
				description: __(
					"Only subcategories of the selected categories are listed. A subcategory whose category is later unselected is refused on save."
				),
				get_data(txt) {
					const parents = dialog.get_value("categories") || [];
					if (!parents.length) return [];
					return frappe.xcall(FCS_METHOD, {
						attribute: "Finding Sub-Category",
						txt,
						parents,
					});
				},
			},
		],
		primary_action_label: __("Set"),
		primary_action(values) {
			const categories = values.categories || [];
			const subcategories = values.subcategories || [];
			if (!categories.length || !subcategories.length) {
				frappe.msgprint(__("Select at least one Finding Category and one Finding Subcategory."));
				return;
			}
			frappe.model.set_value(cdt, cdn, "finding_category", categories.join(FCS_SEPARATOR));
			frappe.model.set_value(
				cdt,
				cdn,
				"finding_subcategory",
				subcategories.join(FCS_SEPARATOR)
			);
			dialog.hide();
		},
	});
	dialog.show();
	dialog.set_value("categories", split_combination(row.finding_category));
	dialog.set_value("subcategories", split_combination(row.finding_subcategory));
}
