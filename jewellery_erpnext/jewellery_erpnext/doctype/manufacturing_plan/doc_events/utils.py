import frappe
from frappe.query_builder import Case
from frappe.query_builder.functions import Locate

from jewellery_erpnext.permissions import require_doctype_perm


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_mwo_details(doctype, txt, searchfield, start, page_len, filters):
    require_doctype_perm("Manufacturing Work Order", "select")
    MWO = frappe.qb.DocType("Manufacturing Work Order")

    query = (
        frappe.qb.from_(MWO)
        .select(MWO.name, MWO.company, MWO.customer)
        .distinct()
        .where((MWO.docstatus == 1) & (MWO.is_finding_mwo == 1))
    )
    if filters.get("company"):
        # first_department = frappe.db.get_value(
        # 	"Manufacturing Setting", {"company": filters.get("company")}, "default_department"
        # )
        first_department = frappe.db.get_value(
            "Manufacturing Setting",
            {"manufacturer": filters.get("manufacturer")},
            "default_department",
        )
        if first_department:
            query = query.where(MWO.department == first_department)

    query = (
        query.where(
            (MWO[searchfield].like("%{0}%".format(txt)))
            | (MWO.company.like("%{0}%".format(txt)))
            | (MWO.customer.like("%{0}%".format(txt)))
        )
        .orderby(
            Case().when(Locate(txt, MWO.name) > 0, Locate(txt, MWO.name)).else_(99999)
        )
        .orderby(
            Case()
            .when(Locate(txt, MWO.company) > 0, Locate(txt, MWO.company))
            .else_(99999)
        )
        .orderby(
            Case()
            .when(Locate(txt, MWO.customer) > 0, Locate(txt, MWO.customer))
            .else_(99999)
        )
        .orderby(MWO.idx, order=frappe.qb.desc)
        .orderby(MWO.name)
        .orderby(MWO.company)
        .orderby(MWO.customer)
        .limit(page_len)
        .offset(start)
    )
    mwo_data = query.run(as_dict=True)

    return mwo_data
