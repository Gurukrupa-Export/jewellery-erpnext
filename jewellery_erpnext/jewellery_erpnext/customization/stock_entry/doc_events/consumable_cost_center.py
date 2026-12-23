import frappe
from frappe import _
from frappe.utils.nestedset import get_ancestors_of
 
# Item Groups from the task table.
# Spaces and capital letters don't matter when matching.
MANUFACTURING_CONSUMABLE_GROUPS = [
    "Chemicals",
    "Tools & Accessories",
    "Machinery",
    "Electric Accessories",
    "Electrical Accessories",
]
GENERAL_CONSUMABLE_GROUPS = [
    "Office Supplies",
    "Medical Supplies",
    "Peripherals",
]
 
# Store issue entries (purpose = Material Issue) where this rule applies.
CONSUMABLE_ISSUE_TYPES = [
    "Consumables Issue to Department",
    "Material Issue - Consumables",
    "Material Issue",
]
 
 
def set_consumable_cost_center(doc, method=None):
    """
    Store Material Issue of consumables:
    - Manufacturing Consumables -> expense on the requesting Department's Cost Center
    - General Consumables       -> expense on the Main Store Cost Center (store warehouse)
    Target Warehouse stays blank: ERPNext clears it for Material Issue.
    """
    if doc.purpose != "Material Issue":
        return
    if clean(doc.stock_entry_type) not in [clean(t) for t in CONSUMABLE_ISSUE_TYPES]:
        return
 
    for row in doc.items:
        category = get_consumable_category(row.item_code)
        if not category:
            continue  # not a consumable item, leave this row as it is
 
        if category == "General":
            # Main Store Cost Center = Cost Center of the store warehouse
            warehouse = row.s_warehouse
        else:
            # Dept Cost Center = Cost Center of the department's warehouse
            warehouse = get_department_warehouse(doc, row)
            if not warehouse:
                frappe.throw(
                    _(
                        "Row {0}: Item {1} is a Manufacturing Consumable. "
                        "Could not find the department's Consumables warehouse. "
                        "Please create it from a Material Request or set the Department."
                    ).format(row.idx, row.item_code)
                )
 
        cost_center = frappe.db.get_value("Warehouse", warehouse, "cost_center")
        if not cost_center:
            frappe.throw(
                _("Row {0}: Please set the Cost Center on Warehouse {1}.").format(row.idx, warehouse)
            )
 
        row.cost_center = cost_center
 
 
def get_consumable_category(item_code):
    """Returns 'Manufacturing', 'General' or None, checking the item group and its parents."""
    item_group = frappe.get_cached_value("Item", item_code, "item_group")
    if not item_group:
        return None
 
    manufacturing = [clean(g) for g in MANUFACTURING_CONSUMABLE_GROUPS]
    general = [clean(g) for g in GENERAL_CONSUMABLE_GROUPS]
 
    for group in [item_group] + get_ancestors_of("Item Group", item_group):
        if clean(group) in manufacturing:
            return "Manufacturing"
        if clean(group) in general:
            return "General"
    return None
 
 
def get_department_warehouse(doc, row):
    """Finds the warehouse of the department that asked for the item."""
    department = None
 
    if row.material_request:
        mr = frappe.get_cached_doc("Material Request", row.material_request)
 
        # Transfer request: the department's warehouse is the request's target warehouse
        if mr.material_request_type == "Material Transfer" and row.material_request_item:
            warehouse = frappe.db.get_value(
                "Material Request Item", row.material_request_item, "warehouse"
            )
            if warehouse:
                return warehouse
 
        department = mr.get("custom_department")
 
    department = department or doc.get("to_department") or doc.get("custom_department")
    if not department:
        return None
 
    return frappe.db.get_value(
        "Warehouse",
        {"department": department, "warehouse_type": "Consumables", "disabled": 0},
        "name",
    )
 
 
def clean(text):
    """'Consumables Issue to  Department' -> 'consumables issue to department'"""
    return " ".join((text or "").split()).lower()
 
 
@frappe.whitelist()
def get_consumable_cost_centers(doc):
    """Called from the Stock Entry form to show the right Cost Center before saving."""
    doc = frappe._dict(frappe.parse_json(doc))
    purpose = doc.purpose
    if doc.stock_entry_type:
        purpose = frappe.get_cached_value("Stock Entry Type", doc.stock_entry_type, "purpose") or purpose
    if purpose != "Material Issue":
        return {}
    if clean(doc.stock_entry_type) not in [clean(t) for t in CONSUMABLE_ISSUE_TYPES]:
        return {}
 
    result = {}
    for row in doc.get("items") or []:
        row = frappe._dict(row)
        if not row.item_code:
            continue
        category = get_consumable_category(row.item_code)
        if not category:
            continue
        warehouse = row.s_warehouse if category == "General" else get_department_warehouse(doc, row)
        cost_center = frappe.db.get_value("Warehouse", warehouse, "cost_center") if warehouse else None
        if cost_center:
            result[row.name] = cost_center
    return result
