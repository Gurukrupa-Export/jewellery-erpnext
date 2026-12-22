"""Permission guards for module-level whitelisted endpoints.

Frappe checks permissions for controller methods (``run_doc_method`` loads the
document with ``check_permission=True``) but not for module-level
``@frappe.whitelist()`` functions, nor for custom link-query functions called
through ``search_widget``. Every such endpoint must call one of these helpers
first, using the doctype's own role permissions:

- reads a document by name        -> ``require_doc_perm(dt, name)``
- changes / cancels a document    -> ``require_doc_perm(dt, name, "write" | "cancel")``
- creates documents               -> ``require_doctype_perm(dt, "create")`` (+ ``"submit"``)
- lists a doctype                 -> ``require_doctype_perm(dt)``
- link / search query             -> ``require_doctype_perm(dt, "select")``
"""

import frappe

_PTYPES = frozenset(
	(
		"select",
		"read",
		"write",
		"create",
		"delete",
		"submit",
		"cancel",
		"amend",
		"print",
		"email",
		"report",
		"import",
		"export",
		"share",
	)
)


def _check_ptype(ptype):
	if ptype not in _PTYPES:
		raise ValueError(f"Unknown permission type: {ptype}")


def require_doctype_perm(doctype, ptype="read"):
	"""Throw ``frappe.PermissionError`` unless the user has ``ptype`` on ``doctype``."""
	_check_ptype(ptype)
	frappe.has_permission(doctype, ptype, throw=True)


def require_doc_perm(doctype, name, ptype="read"):
	"""Throw unless the user has ``ptype`` on document ``name``.

	The doctype-level check runs first, so a user without any access to ``doctype`` is refused
	before the document is loaded (no "does not exist" vs "not permitted" difference).
	With an empty ``name`` only the doctype-level check runs.
	"""
	_check_ptype(ptype)
	frappe.has_permission(doctype, ptype, throw=True)
	if name:
		frappe.has_permission(doctype, ptype, doc=name, throw=True)


def require_docs_perm(doctype, names, ptype="read"):
	"""``require_doc_perm`` for each name; ``names`` may be a list or a JSON string."""
	if isinstance(names, str):
		stripped = names.strip()
		names = frappe.parse_json(stripped) if stripped.startswith("[") else [names]
	if not isinstance(names, list | tuple | set):
		names = [names]
	for name in names:
		require_doc_perm(doctype, name, ptype)
