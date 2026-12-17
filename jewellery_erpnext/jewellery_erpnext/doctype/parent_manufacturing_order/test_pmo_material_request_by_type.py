# Copyright (c) 2026, Nirali and Contributors
# See license.txt

"""Create Material Request by Raw Material Type on a Parent Manufacturing Order.

The button asks for Metal, Diamond, Gemstone or Finding and sends the choice to
``create_pmo_material_request(pmo_name, raw_material_type=...)``. These tests pin down what
that call does: only the chosen type's Tracking BOM rows, each at BOM qty x PMO qty whatever
was requested before, one request linked to the PMO, and System Manager / Administrator only.

The unit classes use mocks and need no site data. TestTypedRequestOnSite builds a real
submitted PMO the way TestPMOCreateMaterialRequestFlow does and skips when that is not
possible. This module imports no TestCase class from test_parent_manufacturing_order.py,
because the loader would then collect those classes a second time from here.
"""

import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase, UnitTestCase
from frappe.utils import flt, strip_html

from jewellery_erpnext.jewellery_erpnext.doctype.parent_manufacturing_order.parent_manufacturing_order import (
	_RAW_MATERIAL_TYPE_BUCKET,
	ParentManufacturingOrder,
	add_material_request_comment,
	can_create_pmo_material_request,
	check_pmo_material_request_role,
	create_material_request_for_raw_material_type,
	create_pmo_material_request,
	tracking_bom_is_draft,
	validate_raw_material_type,
)

PMO_MODULE = "jewellery_erpnext.jewellery_erpnext.doctype.parent_manufacturing_order.parent_manufacturing_order"
PMO_NAME = "PMO-TEST-0001"

# The positive rows of _default_bom() per dialog type.
POSITIVE_CODES = {
	"Metal": ["M-G-22KT"],
	"Diamond": ["D-RND-01"],
	"Gemstone": ["G-RUBY-01"],
	"Finding": ["F-HOOK-01"],
}


def _row(item_code, qty, **extra):
	"""A row as get_bom_raw_materials returns it (per-piece BOM qty)."""
	row = {
		"item_code": item_code,
		"qty": qty,
		"from_warehouse": "RM-WH",
		"warehouse": "DEPT-WH",
		"is_customer_item": 0,
		"sub_setting_type": None,
		"pcs": None,
	}
	row.update(extra)
	return row


def _default_bom():
	"""One positive row in each bucket, plus a zero-qty diamond row."""
	return {
		"metal_item": [_row("M-G-22KT", 0.5)],
		"diamond_item": [
			_row("D-ZERO", 0),
			_row("D-RND-01", 0.25, pcs=10, sub_setting_type="Open"),
		],
		"gemstone_item": [_row("G-RUBY-01", 0.4, pcs=3)],
		"finding_item": [_row("F-HOOK-01", 1.1, pcs=2)],
		"other_item": [_row("O-WAX-01", 5, pcs=1)],
	}


def _fake_pmo(qty=3, docstatus=1, bom=None):
	pmo = MagicMock()
	pmo.name = PMO_NAME
	pmo.docstatus = docstatus
	pmo.qty = qty
	pmo.get_bom_raw_materials.return_value = _default_bom() if bom is None else bom
	pmo.make_material_requests.return_value = ["MR-0001"]
	return pmo


class TestRawMaterialTypeBucket(UnitTestCase):
	def test_map_is_exactly_the_four_dialog_types(self):
		self.assertEqual(
			list(_RAW_MATERIAL_TYPE_BUCKET), ["Metal", "Diamond", "Gemstone", "Finding"]
		)
		self.assertEqual(
			list(_RAW_MATERIAL_TYPE_BUCKET.values()),
			["metal_item", "diamond_item", "gemstone_item", "finding_item"],
		)
		self.assertNotIn("other_item", _RAW_MATERIAL_TYPE_BUCKET.values())


class TestValidateRawMaterialType(UnitTestCase):
	def test_the_four_types_pass(self):
		for raw_material_type in _RAW_MATERIAL_TYPE_BUCKET:
			with self.subTest(raw_material_type):
				self.assertIsNone(validate_raw_material_type(raw_material_type))

	def test_unknown_type_is_refused_and_the_message_lists_the_four(self):
		with self.assertRaises(frappe.ValidationError) as caught:
			validate_raw_material_type("Other")
		for raw_material_type in ("Metal", "Diamond", "Gemstone", "Finding"):
			self.assertIn(raw_material_type, str(caught.exception))

	def test_type_together_with_items_is_refused(self):
		with self.assertRaises(frappe.ValidationError) as caught:
			validate_raw_material_type("Metal", "[]")
		self.assertIn("not both", str(caught.exception))


class TestTypedRequestBuilder(UnitTestCase):
	"""create_material_request_for_raw_material_type on a mocked PMO."""

	def _build(self, doc, raw_material_type, refuse_error=None, draft_error=None):
		with (
			patch(f"{PMO_MODULE}.frappe.get_precision", return_value=3),
			patch(
				f"{PMO_MODULE}.refuse_while_blocked", side_effect=refuse_error
			) as refuse,
			patch(
				f"{PMO_MODULE}.check_tracking_bom_is_draft", side_effect=draft_error
			) as draft,
		):
			# Kept on the instance so a test can look at them after an exception.
			self.refuse, self.draft = refuse, draft
			return create_material_request_for_raw_material_type(doc, raw_material_type)

	def test_each_type_requests_only_its_own_bucket(self):
		for raw_material_type, codes in POSITIVE_CODES.items():
			with self.subTest(raw_material_type):
				doc = _fake_pmo()

				created = self._build(doc, raw_material_type)

				self.assertEqual(created, ["MR-0001"])
				doc.make_material_requests.assert_called_once()
				buckets, multiplier = doc.make_material_requests.call_args.args
				bucket = _RAW_MATERIAL_TYPE_BUCKET[raw_material_type]
				self.assertEqual(list(buckets), [bucket])
				self.assertEqual([row["item_code"] for row in buckets[bucket]], codes)
				self.assertNotIn(
					"O-WAX-01",
					[row["item_code"] for rows in buckets.values() for row in rows],
				)
				self.assertEqual(multiplier, 1)

	def test_full_bom_qty_times_pmo_qty_rounded(self):
		doc = _fake_pmo(qty=3, bom={"metal_item": [_row("M-A", 0.1), _row("M-B", 2.5)]})

		self._build(doc, "Metal")

		rows = doc.make_material_requests.call_args.args[0]["metal_item"]
		# 0.1 x 3 is 0.30000000000000004 as a float; it is rounded to the qty precision.
		self.assertEqual(
			[(row["item_code"], row["qty"]) for row in rows],
			[("M-A", 0.3), ("M-B", 7.5)],
		)

	def test_typed_path_ignores_existing_requests(self):
		doc = _fake_pmo()
		with (
			patch(
				f"{PMO_MODULE}.get_pending_raw_materials",
				side_effect=AssertionError("pending qty was read"),
			) as pending,
			patch(
				f"{PMO_MODULE}._get_requested_qty_by_item",
				side_effect=AssertionError("requested qty was read"),
			) as requested,
			patch(
				f"{PMO_MODULE}.validate_material_request_items",
				side_effect=AssertionError("the pending validation ran"),
			) as validate,
		):
			created = self._build(doc, "Metal")

		self.assertEqual(created, ["MR-0001"])
		for mocked in (pending, requested, validate):
			mocked.assert_not_called()
		rows = doc.make_material_requests.call_args.args[0]["metal_item"]
		self.assertEqual(
			[(row["item_code"], row["qty"]) for row in rows], [("M-G-22KT", 1.5)]
		)

	def test_zero_qty_rows_are_skipped(self):
		doc = _fake_pmo()

		self._build(doc, "Diamond")

		rows = doc.make_material_requests.call_args.args[0]["diamond_item"]
		self.assertEqual([row["item_code"] for row in rows], ["D-RND-01"])
		self.assertEqual(rows[0]["qty"], 0.75)

	def test_row_details_are_kept(self):
		source = _row(
			"D-RND-01",
			0.25,
			from_warehouse="RAW-WH",
			warehouse="DIAMOND-WH",
			is_customer_item=1,
			sub_setting_type="Open",
			pcs=10,
		)
		doc = _fake_pmo(bom={"diamond_item": [source]})

		self._build(doc, "Diamond")

		row = doc.make_material_requests.call_args.args[0]["diamond_item"][0]
		for field in (
			"item_code",
			"from_warehouse",
			"warehouse",
			"is_customer_item",
			"sub_setting_type",
			"pcs",
		):
			self.assertEqual(row[field], source[field], field)
		self.assertEqual(row["qty"], 0.75)
		# The source row is the BOM read's own data and must not be edited in place.
		self.assertEqual(source["qty"], 0.25)

	def test_type_absent_from_bom_is_rejected(self):
		doc = _fake_pmo(bom={"metal_item": [_row("M-G-22KT", 0.5)], "finding_item": []})

		with self.assertRaises(frappe.ValidationError) as caught:
			self._build(doc, "Finding")

		self.assertIn("Finding", str(caught.exception))
		self.assertIn(PMO_NAME, str(caught.exception))
		doc.make_material_requests.assert_not_called()

	def test_only_zero_rows_is_rejected(self):
		doc = _fake_pmo(bom={"gemstone_item": [_row("G-RUBY-01", 0)]})

		with self.assertRaises(frappe.ValidationError) as caught:
			self._build(doc, "Gemstone")

		self.assertIn("Gemstone", str(caught.exception))
		doc.make_material_requests.assert_not_called()

	def test_unsubmitted_pmo_is_refused(self):
		doc = _fake_pmo(docstatus=0)

		with self.assertRaises(frappe.ValidationError) as caught:
			self._build(doc, "Metal")

		self.assertIn("only for a submitted PMO", str(caught.exception))
		doc.get_bom_raw_materials.assert_not_called()
		doc.make_material_requests.assert_not_called()

	def test_blocked_pmo_is_refused(self):
		doc = _fake_pmo()

		with self.assertRaises(frappe.ValidationError):
			self._build(doc, "Metal", refuse_error=frappe.ValidationError)

		self.refuse.assert_called_once_with(PMO_NAME, ANY)
		doc.make_material_requests.assert_not_called()

	def test_submitted_tracking_bom_is_refused(self):
		doc = _fake_pmo()

		with self.assertRaises(frappe.ValidationError):
			self._build(doc, "Metal", draft_error=frappe.ValidationError)

		self.draft.assert_called_once_with(doc)
		doc.make_material_requests.assert_not_called()


class TestTypedEndpoint(UnitTestCase):
	"""create_pmo_material_request with and without a Raw Material Type."""

	def _manager(self):
		calls = MagicMock()
		doc = _fake_pmo()
		calls.get_doc.return_value = doc
		calls.builder.return_value = ["MR-0009"]
		calls.pending.return_value = [{"item_code": "M-G-22KT", "pending_qty": 0.8}]
		calls.validate.return_value = {"metal_item": [_row("M-G-22KT", 0.8)]}
		return calls, doc

	def _invoke(self, calls, *args, patch_role=True, **kwargs):
		with ExitStack() as stack:
			stack.enter_context(patch.object(frappe.db, "get_value", calls.lock))
			stack.enter_context(patch(f"{PMO_MODULE}.frappe.get_doc", calls.get_doc))
			stack.enter_context(
				patch(
					f"{PMO_MODULE}.create_material_request_for_raw_material_type",
					calls.builder,
				)
			)
			stack.enter_context(
				patch(f"{PMO_MODULE}.add_material_request_comment", calls.comment)
			)
			stack.enter_context(
				patch(f"{PMO_MODULE}.get_pending_raw_materials", calls.pending)
			)
			stack.enter_context(
				patch(f"{PMO_MODULE}.validate_material_request_items", calls.validate)
			)
			if patch_role:
				stack.enter_context(
					patch(f"{PMO_MODULE}.check_pmo_material_request_role")
				)
			return create_pmo_material_request(PMO_NAME, *args, **kwargs)

	def test_invalid_type_is_rejected_before_the_lock(self):
		for bad_type in ("Other", "metal", "", ["Metal"], {"Metal": 1}, 1):
			with self.subTest(repr(bad_type)):
				calls, _doc = self._manager()

				with self.assertRaises(frappe.ValidationError):
					self._invoke(calls, None, bad_type)

				# frappe.throw itself reads through frappe.db.get_value (patched here as
				# ``lock``), so assert only that the PMO row was never locked.
				self.assertFalse(
					any(c.kwargs.get("for_update") for c in calls.lock.call_args_list)
				)
				calls.get_doc.assert_not_called()
				calls.builder.assert_not_called()

	def test_type_with_items_is_rejected_before_the_lock(self):
		for items in ('[{"item_code": "M-G-22KT", "qty": 1}]', "[]"):
			with self.subTest(items):
				calls, _doc = self._manager()

				with self.assertRaises(frappe.ValidationError):
					self._invoke(calls, items, "Metal")

				calls.lock.assert_not_called()
				calls.get_doc.assert_not_called()
				calls.builder.assert_not_called()

	def test_typed_call_locks_then_loads_then_builds(self):
		calls, doc = self._manager()

		created = self._invoke(calls, None, "Metal")

		self.assertEqual(created, ["MR-0009"])
		self.assertEqual(
			[name for name, _args, _kwargs in calls.mock_calls if "." not in name],
			["lock", "get_doc", "builder", "comment"],
		)
		self.assertEqual(
			calls.lock.call_args,
			(
				("Parent Manufacturing Order", PMO_NAME, "name"),
				{"for_update": True},
			),
		)
		doc.check_permission.assert_called_once_with("read")
		calls.builder.assert_called_once_with(doc, "Metal")
		calls.comment.assert_called_once_with(doc, ["MR-0009"], "Metal")
		calls.pending.assert_not_called()
		calls.validate.assert_not_called()
		doc.make_material_requests.assert_not_called()

	def test_non_system_manager_is_refused_before_loading(self):
		calls, _doc = self._manager()
		with (
			patch.dict(frappe.local.session, {"user": "someone@example.com"}),
			patch(
				f"{PMO_MODULE}.frappe.get_roles", return_value=["Manufacturing Manager"]
			),
			patch(
				f"{PMO_MODULE}.frappe.get_all", return_value=["Manufacturing Manager"]
			) as get_all,
		):
			with self.assertRaises(frappe.PermissionError):
				self._invoke(calls, None, "Metal", patch_role=False)

		get_all.assert_not_called()
		calls.lock.assert_not_called()
		calls.get_doc.assert_not_called()
		calls.builder.assert_not_called()

	def test_untyped_call_still_uses_pending(self):
		calls, doc = self._manager()

		created = self._invoke(calls)

		self.assertEqual(created, ["MR-0001"])
		calls.pending.assert_called_once_with(doc, for_update=True)
		self.assertEqual(
			calls.validate.call_args.args,
			(doc, [{"item_code": "M-G-22KT", "qty": 0.8}]),
		)
		doc.make_material_requests.assert_called_once_with(
			calls.validate.return_value, 1
		)
		calls.comment.assert_called_once_with(doc, ["MR-0001"])
		calls.builder.assert_not_called()

	def test_items_positional_call_still_validates(self):
		calls, doc = self._manager()

		created = self._invoke(calls, '[{"item_code": "M-G-22KT", "qty": 0.8}]')

		self.assertEqual(created, ["MR-0001"])
		calls.validate.assert_called_once_with(
			doc, [{"item_code": "M-G-22KT", "qty": 0.8}]
		)
		calls.pending.assert_not_called()
		calls.builder.assert_not_called()
		calls.comment.assert_called_once_with(doc, ["MR-0001"])


class TestStrictRole(UnitTestCase):
	"""System Manager and Administrator only; Jewellery Settings roles no longer count."""

	def _can(self, user_roles, allowed_roles=(), user="someone@example.com"):
		with (
			patch(
				f"{PMO_MODULE}.frappe.get_roles", return_value=list(user_roles)
			) as get_roles,
			patch(
				f"{PMO_MODULE}.frappe.get_all", return_value=list(allowed_roles)
			) as get_all,
		):
			result = can_create_pmo_material_request(user)
		return result, get_roles, get_all

	def test_listed_jewellery_settings_role_is_denied(self):
		result, _get_roles, get_all = self._can(
			["Stock User", "Manufacturing Manager"],
			allowed_roles=["Manufacturing Manager"],
		)

		self.assertFalse(result)
		get_all.assert_not_called()

	def test_system_manager_is_allowed(self):
		result, _get_roles, get_all = self._can(["System Manager", "Stock User"])

		self.assertTrue(result)
		get_all.assert_not_called()

	def test_administrator_is_allowed(self):
		result, get_roles, get_all = self._can([], user="Administrator")

		self.assertTrue(result)
		get_roles.assert_not_called()
		get_all.assert_not_called()

	def test_user_without_any_role_is_denied(self):
		result, _get_roles, _get_all = self._can([])

		self.assertFalse(result)

	def test_check_raises_permission_error_for_listed_role(self):
		with (
			patch.dict(frappe.local.session, {"user": "someone@example.com"}),
			patch(
				f"{PMO_MODULE}.frappe.get_roles", return_value=["Manufacturing Manager"]
			),
			patch(
				f"{PMO_MODULE}.frappe.get_all", return_value=["Manufacturing Manager"]
			),
		):
			self.assertRaises(frappe.PermissionError, check_pmo_material_request_role)


class TestTypedComment(UnitTestCase):
	def _comment(self, material_requests, raw_material_type=None):
		doc = MagicMock()
		with patch(
			f"{PMO_MODULE}.get_link_to_form",
			side_effect=lambda doctype, name: f"<a>{name}</a>",
		):
			add_material_request_comment(doc, material_requests, raw_material_type)
		return doc

	def test_typed_comment_names_the_type_without_pending(self):
		doc = self._comment(["MR-0001"], "Gemstone")

		comment_type, content = doc.add_comment.call_args.args
		self.assertEqual(comment_type, "Info")
		self.assertIn("Gemstone", content)
		self.assertIn("<a>MR-0001</a>", content)
		self.assertNotIn("pending", content)

	def test_untyped_comment_text_unchanged(self):
		doc = self._comment(["MR-0001", "MR-0002"])

		comment_type, content = doc.add_comment.call_args.args
		self.assertEqual(comment_type, "Info")
		self.assertIn("<a>MR-0001</a>, <a>MR-0002</a>", content)
		self.assertIn("created for pending raw materials.", content)

	def test_no_comment_without_requests(self):
		doc = self._comment([], "Metal")

		doc.add_comment.assert_not_called()


class TestTypedMaterialRequestDocument(UnitTestCase):
	"""The request the typed path builds, through the real make_material_requests."""

	def _under_harness(self, call):
		pmo = SimpleNamespace(
			name=PMO_NAME,
			manufacturer="MNF",
			company="CO",
			item_code="RI00650",
			customer=None,
		)
		created = []
		real_get_value = frappe.db.get_value
		fake_values = {
			"Manufacturing Setting": "G-PER-DUM-PRE-CC",
			"Warehouse": "Test_Department",
		}

		def get_value(doctype, *args, **kwargs):
			if doctype in fake_values:
				return fake_values[doctype]
			return real_get_value(doctype, *args, **kwargs)

		def new_doc(doctype):
			mr = MagicMock(name="mr")
			mr.name = f"MR-{len(created) + 1:04d}"
			created.append(mr)
			return mr

		with (
			patch(f"{PMO_MODULE}.frappe.new_doc", side_effect=new_doc),
			patch(f"{PMO_MODULE}.frappe.get_value", return_value="LH"),
			patch.object(frappe.db, "get_value", side_effect=get_value),
			patch(f"{PMO_MODULE}.pmo_expects_customer_goods", return_value=False),
		):
			result = call(pmo)
		return result, created

	def _rows(self, mr):
		return [c.args[1] for c in mr.append.call_args_list]

	def test_one_request_linked_to_the_pmo_at_the_given_qty(self):
		items = {"metal_item": [frappe._dict(_row("M-G-22KT", 0.3))]}

		names, created = self._under_harness(
			lambda pmo: ParentManufacturingOrder.make_material_requests(pmo, items, 1)
		)

		self.assertEqual(names, ["MR-0001"])
		self.assertEqual(len(created), 1)
		mr = created[0]
		self.assertEqual(mr.manufacturing_order, PMO_NAME)
		self.assertEqual(mr.material_request_type, "Manufacture")
		rows = self._rows(mr)
		self.assertEqual(
			[(row["item_code"], row["qty"]) for row in rows], [("M-G-22KT", 0.3)]
		)
		mr.save.assert_called_once()

	def test_typed_builder_output_becomes_one_linked_request(self):
		def call(pmo):
			doc = MagicMock()
			doc.name = PMO_NAME
			doc.docstatus = 1
			doc.qty = 3
			doc.get_bom_raw_materials.return_value = {
				"metal_item": [_row("M-G-22KT", 0.1)],
				"diamond_item": [_row("D-RND-01", 0.25)],
			}
			doc.make_material_requests.side_effect = (
				lambda items,
				multiplier: ParentManufacturingOrder.make_material_requests(
					pmo, items, multiplier
				)
			)
			with (
				patch(f"{PMO_MODULE}.frappe.get_precision", return_value=3),
				patch(f"{PMO_MODULE}.refuse_while_blocked"),
				patch(f"{PMO_MODULE}.check_tracking_bom_is_draft"),
			):
				return create_material_request_for_raw_material_type(doc, "Metal")

		names, created = self._under_harness(call)

		self.assertEqual(names, ["MR-0001"])
		self.assertEqual(len(created), 1)
		mr = created[0]
		self.assertEqual(mr.manufacturing_order, PMO_NAME)
		self.assertEqual(mr.material_request_type, "Manufacture")
		rows = self._rows(mr)
		self.assertEqual(
			[(row["item_code"], row["qty"]) for row in rows], [("M-G-22KT", 0.3)]
		)

	def test_typed_gemstone_request_uses_the_default_gemstone_item(self):
		def call(pmo):
			doc = MagicMock()
			doc.name = PMO_NAME
			doc.docstatus = 1
			doc.qty = 2
			doc.get_bom_raw_materials.return_value = {
				"gemstone_item": [_row("G-RUBY-01", 0.4, pcs=3)]
			}
			doc.make_material_requests.side_effect = (
				lambda items,
				multiplier: ParentManufacturingOrder.make_material_requests(
					pmo, items, multiplier
				)
			)
			with (
				patch(f"{PMO_MODULE}.frappe.get_precision", return_value=3),
				patch(f"{PMO_MODULE}.refuse_while_blocked"),
				patch(f"{PMO_MODULE}.check_tracking_bom_is_draft"),
			):
				return create_material_request_for_raw_material_type(doc, "Gemstone")

		_names, created = self._under_harness(call)

		row = self._rows(created[0])[0]
		self.assertEqual(
			(row["item_code"], row["description"], row["qty"], row["pcs"]),
			("G-PER-DUM-PRE-CC", "G-RUBY-01", 0.8, 3),
		)


class TestTypedRequestOnSite(IntegrationTestCase):
	"""End to end on a real submitted PMO, as TestPMOCreateMaterialRequestFlow builds it.

	Skipped when the site has no such fixture or the PMO's Tracking BOM is already
	submitted. Each test runs inside a savepoint that tearDown rolls back.
	"""

	SAVEPOINT = "pmo_typed_material_request"

	@classmethod
	def setUpClass(cls):
		# No super(), like the other integration classes for the PMO: IntegrationTestCase
		# would generate test records for every doctype the PMO links to, which fails on
		# this app's site. create_man_plan builds on the CI test data instead.
		cls.pmo_name = cls.make_submitted_pmo()

	@classmethod
	def make_submitted_pmo(cls):
		try:
			from jewellery_erpnext.jewellery_erpnext.doctype.parent_manufacturing_order.test_parent_manufacturing_order import (
				create_man_plan,
			)
		except ImportError as error:
			raise unittest.SkipTest(f"create_man_plan is not available: {error}")
		cls.department = frappe.get_value(
			"Department", {"department_name": "Test_Department"}, "name"
		)
		cls.branch = frappe.get_value("Branch", {"branch_name": "Test Branch"}, "name")
		man_plan = create_man_plan(cls)
		pmo = frappe.get_doc(
			"Parent Manufacturing Order", {"manufacturing_plan": man_plan.name}
		)
		pmo.diamond_department = cls.department
		pmo.gemstone_department = cls.department
		pmo.manufacturer = "Shubh"
		pmo.save()
		pmo.submit()
		return pmo.name

	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		frappe.db.savepoint(self.SAVEPOINT)
		if not tracking_bom_is_draft(self.pmo()):
			self.skipTest(
				"the PMO's Tracking BOM is submitted; the feature leaves it alone"
			)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback(save_point=self.SAVEPOINT)
		frappe.local.message_log = []
		super().tearDown()

	def pmo(self):
		return frappe.get_doc("Parent Manufacturing Order", self.pmo_name)

	def test_full_qty_even_after_pending_request(self):
		pmo = self.pmo()
		precision = frappe.get_precision("Material Request Item", "qty")

		# Whatever the untyped button would still ask for goes first. Right after submit
		# nothing is pending, so it refuses; either way the typed request below is
		# independent of it.
		try:
			create_pmo_material_request(self.pmo_name)
		except frappe.ValidationError:
			pass

		bom = pmo.get_bom_raw_materials()
		for raw_material_type, bucket in _RAW_MATERIAL_TYPE_BUCKET.items():
			expected = sorted(
				(row["item_code"], flt(flt(row["qty"]) * flt(pmo.qty), precision))
				for row in bom.get(bucket) or []
				if flt(flt(row["qty"]) * flt(pmo.qty), precision) > 0
			)
			if expected:
				break
		else:
			self.skipTest(
				"the Tracking BOM has no metal, diamond, gemstone or finding rows"
			)

		created = create_pmo_material_request(
			self.pmo_name, raw_material_type=raw_material_type
		)

		self.assertEqual(len(created), 1)
		material_request = frappe.get_doc("Material Request", created[0])
		self.assertEqual(material_request.docstatus, 0)
		self.assertEqual(material_request.material_request_type, "Manufacture")
		self.assertEqual(material_request.manufacturing_order, self.pmo_name)
		# A gemstone is requested as the default gemstone item, its BOM code in the
		# description (see make_material_requests).
		requested = sorted(
			(
				strip_html(row.description or "").strip()
				if bucket == "gemstone_item"
				else row.item_code,
				flt(row.qty, precision),
			)
			for row in material_request.items
		)
		self.assertEqual(requested, expected)
