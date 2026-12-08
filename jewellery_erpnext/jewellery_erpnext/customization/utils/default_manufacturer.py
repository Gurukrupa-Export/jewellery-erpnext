"""Fill a blank Manufacturer on an Employee IR / Department IR draft.

Manufacturer is mandatory on both doctypes, and both are named from it
(``EMP-IR-.manufacturer.-…``, ``Department-IR-.manufacturer.-…``). On kggk-prod 99 Employee IRs
created in November were inserted without one even though their creator's default Manufacturer
was set, so they were named ``EMP-IR--2026-…`` and later steps (the loss item lookup by
Manufacturer, the Stock Entries built from them) had none to work with.

The fallback, in order: the user's default Manufacturer, then the site's only Manufacturer. With
more than one Manufacturer and no user default nothing is guessed, and the mandatory check still
stops the save. A value already on the document is never replaced.

Called from ``before_insert`` -- Frappe names the document right after it, before
``before_validate`` -- and again from ``before_validate`` for drafts saved later. The forms call
``get_default_manufacturer`` on load, whenever the field is blanked (site Client Scripts on kggk-prod
set it from the user's Employee record, which is often empty) and in ``validate``, which runs
before the form's mandatory check.
"""

import frappe

MANUFACTURER = "Manufacturer"


def set_default_manufacturer(doc):
	if doc.get("manufacturer") or (doc.get("docstatus") or 0) != 0:
		return
	manufacturer = resolve_default_manufacturer()
	if manufacturer:
		doc.manufacturer = manufacturer


@frappe.whitelist()
def get_default_manufacturer():
	"""The same fallback for the form, which must fill the field itself: Manufacturer is mandatory,
	so the form's own required-field check stops a blank save before the server sees it."""
	return resolve_default_manufacturer()


def resolve_default_manufacturer():
	"""The user's default Manufacturer when it exists, else the only Manufacturer, else None."""
	user_default = frappe.defaults.get_user_default("manufacturer")
	if user_default and frappe.db.exists(MANUFACTURER, user_default):
		return user_default

	names = frappe.get_all(MANUFACTURER, pluck="name", limit=2)
	return names[0] if len(names) == 1 else None
