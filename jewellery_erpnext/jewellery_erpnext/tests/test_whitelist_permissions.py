"""
Permission guards on module-level whitelisted endpoints.

Frappe checks permissions for controller methods but not for module-level
``@frappe.whitelist()`` functions or custom link queries. Every such endpoint in this app
calls a ``jewellery_erpnext.permissions`` helper first, using the doctype's own role
permissions. These tests cover the helpers and sweep every module-level whitelisted
function: called by a user with no roles, each must raise ``frappe.PermissionError``.

Run with:
  bench --site <site> run-tests --module jewellery_erpnext.jewellery_erpnext.tests.test_whitelist_permissions
"""

import ast
import importlib
import inspect
from pathlib import Path

import frappe
from frappe.tests import IntegrationTestCase

import jewellery_erpnext
from jewellery_erpnext.permissions import (
	require_doc_perm,
	require_docs_perm,
	require_doctype_perm,
)

NO_ROLE_USER = "wl-perm-norole@example.com"
ROLE_USER = "wl-perm-itemreader@example.com"

PACKAGE_ROOT = Path(jewellery_erpnext.__file__).parent
SKIP_DIRS = {
	"tests",
	"patches",
	"fixtures",
	"public",
	"templates",
	"__pycache__",
	"node_modules",
}

_J = "jewellery_erpnext.jewellery_erpnext"
_CS = "jewellery_erpnext.customer_subcontracting"

# Module-level whitelisted functions a logged-in user with no roles may call on purpose.
# Each entry needs a reason.
OPEN_ENDPOINTS = {
	f"{_J}.doc_events.bulk_update.custom_submit_cancel_or_update_docs": (
		"override of frappe's bulk submit/cancel/update; each doc is submitted / cancelled / saved"
		" without ignore_permissions, so permissions are checked per document as in core"
	),
	f"{_J}.doc_events.process_enforcement.my_processes": "returns only the session user's own processes",
	f"{_J}.doc_events.quotation.get_gold_rate": "body is commented out; returns None",
	f"{_J}.doctype.manufacturing_plan.manufacturing_plan.map_docs": (
		"dispatcher: refuses non-whitelisted methods; every mapper it calls has its own check"
	),
	f"{_J}.doctype.manufacturing_operation.dg_loss_booking.can_book_loss": (
		"button visibility only: returns False when has_booking_permission refuses, no data"
	),
	# Both check Refining Entry read, but refining_entry.json grants read to the All role, so
	# every user passes on a site without Custom DocPerm (CI). Sites with Custom DocPerm refuse.
	"jewellery_erpnext.refining.doctype.refining_entry.refining_entry.resolve_refining_defaults": (
		"checks Refining Entry read, which the doctype grants to All"
	),
	"jewellery_erpnext.refining.doctype.refining_entry.refining_entry.get_blocked_variants_for": (
		"checks Refining Entry read, which the doctype grants to All"
	),
	f"{_J}.customization.stock_reconciliation.stock_reonciliation.get_employee_parent_warehouses": (
		"reads through frappe.get_list, which applies the user's Warehouse permissions"
	),
	f"{_J}.customization.utils.default_manufacturer.get_default_manufacturer": (
		"returns the user's own default Manufacturer, or the site's only one; the Employee IR"
		" and Department IR forms call it on load"
	),
}

# Endpoints that check permissions only after loading the named document (or after a site
# setting / input check), so a dummy name fails with DoesNotExistError / ValidationError
# before the check is reached. Each was reviewed to perform the check before any read or write.
CHECK_AFTER_LOAD = {
	f"{_CS}.customer_gold_return.make_customer_gold_return": "feature flag, then Stock Entry create",
	f"{_CS}.customer_gold_return.get_customer_gold_return_preview": "entry.check_permission('read')",
	f"{_CS}.customer_gold_revaluation.revalue_customer_gold": "feature flag, then Stock Reconciliation create",
	f"{_CS}.sub_utils.cg_settle.settle_material_request": "mr.check_permission('write')",
	f"{_J}.customization.material_request.material_request.get_pmo_data": "get_mapped_doc",
	f"{_J}.customization.stock_entry.doc_events.update_utils.make_stock_in_entry": "get_mapped_doc",
	f"{_J}.customization.stock_reconciliation.stock_reonciliation.get_warehouse_items": "Warehouse read",
	f"{_J}.customization.stock_reconciliation.stock_reonciliation.get_child_reconciliation_totals": (
		"Stock Reconciliation read on the doc"
	),
	f"{_J}.doc_events.data_export.download_template": "get_meta, then doctype read (mirrors core)",
	f"{_J}.doc_events.material_request.retry_transfer_se": "mr.check_permission('write')",
	f"{_J}.doc_events.purchase_order.get_po_ref_customer": "None for unknown names, else Purchase Order read",
	f"{_J}.doc_events.purchase_receipt.make_purchase_invoice": "core mapper (get_mapped_doc)",
	f"{_J}.doc_events.quotation.update_status": "Quotation write on the doc",
	f"{_J}.doc_events.search.get_link_title": "doc.check_permission()",
	f"{_J}.doc_events.supplier_metal_limit.get_supplier_pure_holding": "Supplier read on the doc",
	f"{_J}.doctype.manufacturing_work_order.doc_events.without_so_finish.finish_without_so_operation": (
		"doc.check_permission('write')"
	),
	f"{_J}.doctype.manufacturing_work_order.manufacturing_work_order.get_unpack_eligibility": (
		"doc.check_permission('read')"
	),
	f"{_J}.doctype.manufacturing_work_order.manufacturing_work_order.get_split_blocking_stock_entries": (
		"MWO read on the doc"
	),
	f"{_J}.doctype.manufacturing_work_order.manufacturing_work_order.cancel_split_blocking_stock_entries": (
		"MWO read on the doc"
	),
	f"{_J}.doctype.manufacturing_work_order.manufacturing_work_order.update_photoshop_images": (
		"doc.check_permission('write')"
	),
	f"{_J}.doctype.tracking_bom.tracking_bom.update_tracking_bom_detail": "write on the doc",
	f"{_J}.doctype.manufacturing_work_order.doc_events.refinery_mwo.get_refinery_transfer_candidates": (
		"refinery.check_permission('read')"
	),
	f"{_J}.doctype.manufacturing_work_order.doc_events.refinery_mwo.transfer_to_refinery_mwo": (
		"input check, then refinery.check_permission('write')"
	),
	"jewellery_erpnext.refining.kggk_po.get_refining_po": "Purchase Order read on the doc",
	"jewellery_erpnext.refining.kggk_po.apply_gk_receipt": "Purchase Order write on the doc",
	"jewellery_erpnext.refining.kggk_po.reverse_gk_receipt": "Purchase Order write on the doc",
	f"{_J}.doctype.tree_number.tree_number.get_batch_balance": "tree.check_permission('read')",
	f"{_J}.doctype.tree_number.tree_number.get_work_order_summary": "tree.check_permission('read')",
}

QUERY_ARGS = ("doctype", "txt", "searchfield", "start", "page_len", "filters")


def _ensure_user(email, roles=()):
	if not frappe.db.exists("User", email):
		frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": email.split("@")[0],
				"send_welcome_email": 0,
			}
		).insert(ignore_permissions=True)
	user = frappe.get_doc("User", email)
	user.set("roles", [])
	for role in roles:
		user.append("roles", {"role": role})
	user.save(ignore_permissions=True)
	return email


def _is_whitelist_decorator(node):
	target = node.func if isinstance(node, ast.Call) else node
	return isinstance(target, ast.Attribute) and target.attr == "whitelist"


def _module_level_whitelisted():
	"""(module_name, function_name) for every module-level @frappe.whitelist() function."""
	found = []
	for path in sorted(PACKAGE_ROOT.rglob("*.py")):
		rel = path.relative_to(PACKAGE_ROOT.parent)
		if SKIP_DIRS.intersection(rel.parts) or path.name.startswith("test_"):
			continue
		tree = ast.parse(path.read_text())
		module = ".".join(rel.with_suffix("").parts)
		for node in tree.body:
			if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and any(
				_is_whitelist_decorator(d) for d in node.decorator_list
			):
				found.append((module, node.name))
	return found


def _dummy_kwargs(fn):
	params = inspect.signature(fn).parameters
	names = [
		p.name
		for p in params.values()
		if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)
	]
	if tuple(names[:6]) == QUERY_ARGS:
		return {
			"doctype": "Item",
			"txt": "",
			"searchfield": "name",
			"start": 0,
			"page_len": 10,
			"filters": {},
		}
	# "{}" is a valid JSON object, a harmless name and an empty iterable; a mapper's
	# target_doc is None as when the desk opens a new document
	return {
		p.name: None if p.name == "target_doc" else "{}"
		for p in params.values()
		if p.default is inspect.Parameter.empty
		and p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)
	}


class TestPermissionHelpers(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		_ensure_user(NO_ROLE_USER)
		_ensure_user(ROLE_USER, roles=("Stock User",))

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_unknown_ptype_is_rejected(self):
		with self.assertRaises(ValueError):
			require_doctype_perm("Item", "rd")
		with self.assertRaises(ValueError):
			require_doc_perm("Item", "x", "rd")

	def test_administrator_passes(self):
		require_doctype_perm("Item", "read")
		require_doctype_perm("Item", "select")

	def test_no_role_user_is_refused_at_doctype_level(self):
		frappe.set_user(NO_ROLE_USER)
		with self.assertRaises(frappe.PermissionError):
			require_doctype_perm("Item", "read")

	def test_missing_doc_is_refused_not_reported_missing(self):
		# a user without access to the doctype must not learn whether a name exists
		frappe.set_user(NO_ROLE_USER)
		with self.assertRaises(frappe.PermissionError):
			require_doc_perm("Item", "__wl_perm_missing_item__")

	def test_empty_name_falls_back_to_doctype_check(self):
		frappe.set_user(NO_ROLE_USER)
		with self.assertRaises(frappe.PermissionError):
			require_doc_perm("Item", None)
		frappe.set_user(ROLE_USER)
		require_doc_perm("Item", None)

	def test_role_with_doctype_permission_passes(self):
		frappe.set_user(ROLE_USER)
		require_doctype_perm("Item", "read")
		with self.assertRaises(frappe.PermissionError):
			require_doctype_perm("Item", "delete")

	def test_docs_perm_accepts_list_json_and_single_name(self):
		frappe.set_user(NO_ROLE_USER)
		for names in (["a", "b"], '["a", "b"]', "a"):
			with self.assertRaises(frappe.PermissionError):
				require_docs_perm("Item", names)
		frappe.set_user(ROLE_USER)
		require_docs_perm("Item", [])
		require_docs_perm("Item", "[]")


class TestWhitelistedEndpointsRefuseNoRoleUser(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		_ensure_user(NO_ROLE_USER)

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_db_get_value_endpoint_is_removed(self):
		from jewellery_erpnext import utils

		self.assertFalse(hasattr(utils, "db_get_value"))

	def test_sweep_finds_endpoints(self):
		self.assertGreater(len(_module_level_whitelisted()), 100)

	def test_every_module_level_endpoint_refuses_no_role_user(self):
		allowed = []
		for module_name, fn_name in _module_level_whitelisted():
			path = f"{module_name}.{fn_name}"
			if path in OPEN_ENDPOINTS:
				continue
			# a dummy name cannot reach a check that runs after the document is loaded
			tolerated = (
				(frappe.DoesNotExistError, frappe.ValidationError)
				if path in CHECK_AFTER_LOAD
				else ()
			)
			fn = getattr(importlib.import_module(module_name), fn_name)
			kwargs = _dummy_kwargs(fn)
			with self.subTest(endpoint=path):
				frappe.set_user(NO_ROLE_USER)
				savepoint = "wl_perm_sweep"
				frappe.db.savepoint(savepoint)
				try:
					fn(**kwargs)
				except frappe.PermissionError:
					continue
				except tolerated:
					continue
				except Exception as e:
					allowed.append(f"{path}: {type(e).__name__}: {e}")
				else:
					allowed.append(f"{path}: returned without PermissionError")
				finally:
					try:
						frappe.db.rollback(save_point=savepoint)
					except Exception:
						# the endpoint ended the transaction itself (commit / begin / rollback)
						allowed.append(f"{path}: ended the test transaction")
						frappe.db.rollback()
					frappe.set_user("Administrator")
		self.assertFalse(
			allowed, "Endpoints not refused for a no-role user:\n" + "\n".join(allowed)
		)

	def test_open_endpoints_still_exist(self):
		existing = {f"{m}.{f}" for m, f in _module_level_whitelisted()}
		self.assertFalse(set(OPEN_ENDPOINTS) - existing, "stale OPEN_ENDPOINTS entries")
		self.assertFalse(
			set(CHECK_AFTER_LOAD) - existing, "stale CHECK_AFTER_LOAD entries"
		)
