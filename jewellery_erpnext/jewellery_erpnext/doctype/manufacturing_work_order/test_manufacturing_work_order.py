# Copyright (c) 2023, Nirali and Contributors
# See license.txt

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.model.mapper import map_fields
from frappe.tests import IntegrationTestCase, UnitTestCase
from frappe.utils import cint, flt

from jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_work_order import (
	manufacturing_work_order as mwo_mod,
)
from jewellery_erpnext.jewellery_erpnext.doctype.parent_manufacturing_order.test_parent_manufacturing_order import (
	create_man_plan,
)


class TestManufacturingWorkOrder(IntegrationTestCase):
	@classmethod
	def setUpClass(clas):
		clas.department = frappe.get_value(
			"Department", {"department_name": "Test_Department"}, "name"
		)
		clas.branch = frappe.get_value("Branch", {"branch_name": "Test Branch"}, "name")

		clas.warehouse = frappe.get_value(
			"Warehouse", {"warehouse_name": "Test_Warehouse"}, "name"
		)

	def test_submit_creates_manufacturing_operation_and_validates_pending_work_orders(
		self,
	):
		create_pmo(self)
		pmo = frappe.get_last_doc("Parent Manufacturing Order")
		mwo_list = frappe.get_all(
			"Manufacturing Work Order",
			filters={
				"manufacturing_order": pmo.name,
			},
			fields=["name", "department"],
		)

		for mwo_name in mwo_list:
			mwo = frappe.get_doc("Manufacturing Work Order", mwo_name.name)
			if mwo.department != "Serial Number - T":
				mwo.submit()

				mo = frappe.get_last_doc("Manufacturing Operation")
				self.assertEqual(mwo.name, mo.manufacturing_work_order)
				self.assertEqual(mwo.manufacturing_operation, mo.name)
				self.assertEqual(mwo.manufacturing_order, mo.manufacturing_order)
				self.assertEqual(mwo.manufacturing_plan, mo.manufacturing_plan)
				self.assertEqual(mwo.item_code, mo.item_code)
				self.assertEqual(mwo.master_bom, mo.design_id_bom)
				self.assertEqual(mwo.metal_type, mo.metal_type)
				self.assertEqual(mwo.metal_touch, mo.metal_touch)
				self.assertEqual(mwo.metal_colour, mo.metal_colour)
				self.assertEqual(mwo.metal_purity, mo.metal_purity)

			else:
				with self.assertRaises(frappe.ValidationError) as context:
					mwo.submit()

				self.assertIn(
					"Cannot submit. The following linked MWO(s) are not yet in",
					str(context.exception),
				)

	def test_cancel_sets_status_cancelled(self):
		create_pmo(self)
		mwo = frappe.get_last_doc(
			"Manufacturing Work Order",
			filters={"department": ["not in", ["Serial Number - T"]]},
		)
		if mwo.docstatus == 0:
			mwo.submit()

		mwo.cancel()
		mwo.reload()
		self.assertEqual(mwo.status, "Cancelled")

	def test_transfer_to_mwo_delegates_to_stock_transfer_entry(self):
		create_pmo(self)
		mwo = frappe.get_last_doc(
			"Manufacturing Work Order",
			filters={"department": ["not in", ["Serial Number - T"]]},
		)

		with patch(
			"jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_work_order.manufacturing_work_order.create_stock_transfer_entry"
		) as mock_transfer:
			mwo.transfer_to_mwo()
			mock_transfer.assert_called_once_with(mwo)

	def test_create_mfg_entry_delegates_to_create_se_entry(self):
		create_pmo(self)
		mwo = frappe.get_last_doc(
			"Manufacturing Work Order",
			filters={"department": ["not in", ["Serial Number - T"]]},
		)

		with patch(
			"jewellery_erpnext.jewellery_erpnext.doctype.manufacturing_work_order.manufacturing_work_order.create_se_entry"
		) as mock_create_se:
			mwo.create_mfg_entry()
			mock_create_se.assert_called_once_with(mwo)


class TestCreateMrForSplitWorkOrder(UnitTestCase):
	"""Unit coverage for ``create_mr_for_split_work_order`` -- F-04/F-06 in the PR #1236
	review: the split-MR stage-stamp reset and MOP inheritance had no test coverage, and
	the function's behaviour when the source MWO has no ``manufacturing_operation`` yet
	was unconfirmed.

	Mocked rather than built on ``create_pmo``, and ``UnitTestCase`` rather than
	``IntegrationTestCase``: the function's own DB calls (``get_value``, ``count``,
	``get_doc``, ``copy_doc``) are simple enough to stub directly, and doing so avoids both
	the full Parent Manufacturing Order/BOM fixture chain ``create_pmo`` needs and
	``IntegrationTestCase.setUpClass``'s auto-generated test records for "Manufacturing Work
	Order" (which cascades into Company and fails on a site without that base fixture) --
	this test never touches the database at all.
	"""

	def _run(self, mwo_operation="MOP-NEW"):
		item_a = MagicMock(qty=5, pcs=3)
		item_b = MagicMock(qty=2, pcs=1)
		old_mr = MagicMock(title="MRD-LH-(TEST-001)-2")
		new_mr = MagicMock(title="MRD-LH-(TEST-001)-2", items=[item_a, item_b])
		new_mr.flags = SimpleNamespace()

		def _gv(doctype, filters, fieldname=None):
			if (
				doctype == "Manufacturing Work Order"
				and fieldname == "manufacturing_order"
			):
				return "PMO-1"
			if (
				doctype == "Manufacturing Work Order"
				and fieldname == "manufacturing_operation"
			):
				return mwo_operation
			if doctype == "Material Request":
				return "OLD-MR-1"
			return None

		with (
			patch("frappe.db.get_value", side_effect=_gv),
			patch("frappe.db.count", return_value=1),
			patch("frappe.get_doc", return_value=old_mr),
			patch("frappe.copy_doc", return_value=new_mr),
			patch("frappe.msgprint"),
		):
			mwo_mod.create_mr_for_split_work_order(
				"MWO-CHILD-1", "Test_Company", "Test_Manufacturer"
			)

		return new_mr, item_a, item_b

	def test_stage_stamps_are_cleared(self):
		"""The bug this closed: copy_doc otherwise carries the old (about-to-be-cancelled)
		MR's Reserve/MOP/Department Transfer Stock Entry links onto the new split MR."""
		new_mr, *_ = self._run()
		self.assertIsNone(new_mr.custom_reserve_se)
		self.assertIsNone(new_mr.custom_mop_se)
		self.assertIsNone(new_mr.custom_department_transfer_se)
		# Carried over as "Done", these made MR.on_submit skip the new MR's own
		# "Material Transfer From Reserve", leaving its stock in the reserve warehouse.
		self.assertIsNone(new_mr.custom_transfer_se)
		self.assertIsNone(new_mr.custom_transfer_se_state)
		self.assertIsNone(new_mr.custom_transfer_se_error)

	def test_manufacturing_operation_left_blank_for_manual_selection(self):
		"""custom_manufacturing_operation is a manual field the user picks from the dropdown
		themselves -- it must always start blank on the new split MR, regardless of what the
		source MWO's own manufacturing_operation currently is, and regardless of whatever
		copy_doc would otherwise have carried over from old_mr."""
		new_mr, *_ = self._run(mwo_operation="MOP-XYZ")
		self.assertIsNone(new_mr.custom_manufacturing_operation)

	def test_manufacturing_work_order_linked(self):
		new_mr, *_ = self._run()
		self.assertEqual(new_mr.custom_manufacturing_work_order, "MWO-CHILD-1")

	def test_item_quantities_reset_to_zero(self):
		_, item_a, item_b = self._run()
		self.assertEqual(item_a.qty, 0)
		self.assertEqual(item_a.pcs, 0)
		self.assertEqual(item_b.qty, 0)
		self.assertEqual(item_b.pcs, 0)

	def test_workflow_state_reset_to_draft(self):
		new_mr, *_ = self._run()
		self.assertEqual(new_mr.workflow_state, "Draft")

	def test_saved_with_ignore_mandatory_and_validate(self):
		new_mr, *_ = self._run()
		self.assertTrue(new_mr.flags.ignore_mandatory)
		self.assertTrue(new_mr.flags.ignore_validate)
		new_mr.save.assert_called_once()


class _ReachedOpenOperationsCheck(Exception):
	"""Raised by the stubbed frappe.get_all: reaching it means the eligibility gate and the
	split-count check both passed and create_split_work_order moved on to its open-operations
	query, before anything was written."""


MPM_LINK = "Manufacturing Plan & Management  - KGJPL"


class TestSplitWorkOrderEligibility(UnitTestCase):
	"""``create_split_work_order`` may only split a submitted, not-yet-split MWO that sits in
	Manufacturing Plan & Management with zero gross weight on both its header and its
	current Manufacturing Operation.

	Mock-only for the same reason as TestCreateMrForSplitWorkOrder. frappe.db.get_value is
	stubbed with a keyed side_effect (never a blanket return, which would also answer
	DocType meta reads), and flt's rounding method is pinned: without a bound site
	flt(x, 3) returns 0.0, which would make every "weight blocks" case pass vacuously.
	"""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		# The first _() in a process builds the merged translation cache, and that build
		# reads the Translation table through frappe.get_all under suppress(Exception).
		# Left to happen inside _run, it would hit the stubbed get_all and cache an
		# incomplete map for the rest of the test run -- so build it here, unpatched.
		frappe._("Work Order")

	def _run(
		self,
		*,
		docstatus=1,
		has_split_mwo=0,
		department=MPM_LINK,
		department_name="Manufacturing Plan & Management",
		gross_wt=0,
		mop="MOP-1",
		mop_gross_wt=0,
		count=1,
		limit=0,
		split_from=None,
		split_mrs=(),
		moved=(),
		receipts=(),
		cancel_order=None,
	):
		calls = []

		def _gv(doctype, filters=None, fieldname="name", *args, **kwargs):
			calls.append((doctype, filters, fieldname))
			if doctype == "Manufacturing Work Order" and fieldname == [
				"manufacturing_order",
				"split_from",
			]:
				return ("PMO-1", split_from)
			if doctype == "Manufacturing Work Order" and isinstance(fieldname, list):
				return frappe._dict(
					docstatus=docstatus,
					has_split_mwo=has_split_mwo,
					department=department,
					gross_wt=gross_wt,
					manufacturing_operation=mop,
				)
			if doctype == "Department" and fieldname == "department_name":
				return department_name
			if doctype == "Manufacturing Operation" and fieldname == "gross_wt":
				return mop_gross_wt
			if doctype == "Manufacturing Setting" and fieldname == "wo_split_limit":
				return limit
			return None

		open_operation_queries = []
		mr_queries = []
		stock_queries = []
		receipt_queries = []
		order_queries = []
		real_get_all = frappe.get_all

		def _ga(doctype, *args, **kwargs):
			# Only the open-operations query is the sentinel; anything the framework itself
			# reads (e.g. Translation) goes to the real get_all.
			if doctype == "Manufacturing Operation":
				open_operation_queries.append(kwargs)
				raise _ReachedOpenOperationsCheck
			if doctype == "Material Request":
				mr_queries.append(kwargs)
				return list(split_mrs)
			if doctype == "Stock Entry Detail":
				stock_queries.append(kwargs)
				return [frappe._dict(row) for row in moved]
			if doctype == "Stock Entry":
				filters = kwargs.get("filters") or {}
				if "outgoing_stock_entry" in filters:
					receipt_queries.append(kwargs)
					return list(receipts)
				order_queries.append(kwargs)
				if cancel_order is not None:
					return list(cancel_order)
				return sorted(filters["name"][1], reverse=True)
			return real_get_all(doctype, *args, **kwargs)

		with (
			patch("frappe.db.get_value", side_effect=_gv),
			patch.object(
				frappe, "get_system_settings", return_value="Banker's Rounding"
			),
			patch("frappe.get_all", side_effect=_ga),
			patch("frappe.db.set_value") as set_value,
			patch.object(mwo_mod, "get_mapped_doc") as mapped,
		):
			try:
				mwo_mod.create_split_work_order("MWO-1", "Test_Company", "Labh", count)
			finally:
				set_value.assert_not_called()
				mapped.assert_not_called()
				self.calls = calls
				self.open_operation_queries = open_operation_queries
				self.mr_queries = mr_queries
				self.stock_queries = stock_queries
				self.receipt_queries = receipt_queries
				self.order_queries = order_queries

	def assert_allowed(self, **kwargs):
		with self.assertRaises(_ReachedOpenOperationsCheck):
			self._run(**kwargs)

	def assert_blocked(self, pattern, **kwargs):
		with self.assertRaisesRegex(frappe.ValidationError, pattern) as ctx:
			self._run(**kwargs)
		self.assertFalse(self.open_operation_queries)
		return ctx.exception

	def test_00_flt_actually_rounds_under_the_pin(self):
		with patch.object(
			frappe, "get_system_settings", return_value="Banker's Rounding"
		):
			self.assertAlmostEqual(flt(0.034, 3), 0.034, places=3)
			self.assertAlmostEqual(flt(0.1234, 3), 0.123, places=3)

	def test_mpm_with_zero_weight_is_allowed(self):
		self.assert_allowed()
		self.assertIn(("Department", MPM_LINK, "department_name"), self.calls)
		self.assertIn(("Manufacturing Operation", "MOP-1", "gross_wt"), self.calls)

	def test_existing_split_count_check_still_runs(self):
		self.assert_blocked("Invalid split count", count=0)

	def test_other_department_is_blocked_before_split_count_check(self):
		self.assert_blocked(
			"can be split only in",
			department="Waxing - KGJPL",
			department_name="Waxing",
			count=0,
		)
		self.assertFalse([c for c in self.calls if c[0] == "Manufacturing Setting"])

	def test_department_matched_on_department_name_not_link(self):
		self.assert_blocked(
			"can be split only in",
			department="Manufacturing Plan & Management - KGJPL",
			department_name="Casting",
		)

	def test_missing_department_is_blocked(self):
		self.assert_blocked("no department", department=None, department_name=None)
		self.assertFalse([c for c in self.calls if c[0] == "Department"])

	def test_header_gross_wt_blocks(self):
		self.assert_blocked("Gross Wt is 0", gross_wt=0.034)

	def test_mop_gross_wt_blocks(self):
		"""The live case: 0.171 ct of diamond issued onto an MPM operation while the MWO
		header still reads 0."""
		self.assert_blocked(
			"MOP-2609-ER55V4", mop="MOP-2609-ER55V4", mop_gross_wt=0.034
		)

	def test_smallest_rounded_weight_blocks(self):
		self.assert_blocked("Gross Wt is 0", mop_gross_wt=0.001)

	def test_negative_weight_blocks(self):
		self.assert_blocked("Gross Wt is 0", mop_gross_wt=-0.01)

	def test_sub_precision_weight_is_treated_as_zero(self):
		self.assert_allowed(gross_wt=1e-7, mop_gross_wt=0.0004)

	def test_missing_operation_is_treated_as_zero(self):
		self.assert_allowed(mop=None)
		self.assertFalse([c for c in self.calls if c[0] == "Manufacturing Operation"])

	def test_already_split_is_blocked(self):
		self.assert_blocked("already been split", has_split_mwo=1)

	def test_draft_is_blocked(self):
		self.assert_blocked("must be submitted", docstatus=0)

	def test_split_child_with_stock_on_its_own_mr_is_blocked(self):
		"""The live case: a split child whose own MR already moved stock. Cancelling that MR
		by writing docstatus would strand the stock, so the split is refused -- before the
		split-count check and before anything is written."""
		exc = self.assert_blocked(
			"already moved stock",
			split_from="MWO-0",
			split_mrs=["MR-B"],
			moved=[{"material_request": "MR-B", "parent": "STE-1"}],
			count=0,
		)
		self.assertIn("MR-B", str(exc))
		self.assertIn("STE-1", str(exc))
		self.assertEqual(
			self.mr_queries[0]["filters"],
			{"custom_manufacturing_work_order": "MWO-1", "docstatus": ["!=", 2]},
		)
		self.assertFalse([c for c in self.calls if c[0] == "Manufacturing Setting"])

	def test_original_with_stock_on_the_pmo_mrd_is_blocked(self):
		self.assert_blocked(
			"already moved stock",
			split_mrs=["MR-ORIG"],
			moved=[{"material_request": "MR-ORIG", "parent": "STE-9"}],
		)
		self.assertEqual(
			self.mr_queries[0]["filters"],
			{
				"manufacturing_order": "PMO-1",
				"title": ["like", "MRD%"],
				"custom_manufacturing_work_order": ["is", "not set"],
				"docstatus": ["!=", 2],
			},
		)

	def test_moved_stock_lists_every_entry_latest_first(self):
		"""The live case, KGJPL-MR-MF-26-46334: the error named only its reserve entry -- the
		one that has to be cancelled last -- so it was cancelled first and ERPNext refused."""
		exc = self.assert_blocked(
			"latest first",
			split_mrs=["MR-ORIG"],
			moved=[
				{"material_request": "MR-ORIG", "parent": "STE-RESERVE"},
				{"material_request": "MR-ORIG", "parent": "STE-TRANSFER"},
				{"material_request": "MR-ORIG", "parent": "STE-DEPT"},
			],
			receipts=["STE-RECEIPT"],
			cancel_order=["STE-RECEIPT", "STE-DEPT", "STE-TRANSFER", "STE-RESERVE"],
		)
		message = str(exc)
		listed = [
			message.index(f">{se}<")
			for se in ("STE-RECEIPT", "STE-DEPT", "STE-TRANSFER", "STE-RESERVE")
		]
		self.assertEqual(listed, sorted(listed))
		self.assertEqual(message.count(">MR-ORIG<"), 1)
		# The receipt has no material_request on its rows: it is found through its transfer.
		self.assertEqual(
			self.receipt_queries[0]["filters"],
			{
				"outgoing_stock_entry": [
					"in",
					["STE-DEPT", "STE-RESERVE", "STE-TRANSFER"],
				],
				"docstatus": 1,
			},
		)
		self.assertEqual(
			self.order_queries[0]["filters"],
			{
				"name": [
					"in",
					["STE-DEPT", "STE-RECEIPT", "STE-RESERVE", "STE-TRANSFER"],
				]
			},
		)
		self.assertEqual(
			self.order_queries[0]["order_by"],
			"posting_date desc, posting_time desc, creation desc",
		)

	def test_moved_stock_offers_to_cancel_the_entries(self):
		"""The refusal carries the Split confirmation's own button. It names only the work
		order: the endpoint works the entries out again rather than trust the client."""
		frappe.clear_messages()
		self.assert_blocked(
			"already moved stock",
			split_mrs=["MR-ORIG"],
			moved=[{"material_request": "MR-ORIG", "parent": "STE-1"}],
		)
		action = frappe.message_log[-1].primary_action
		self.assertEqual(action["args"], {"docname": "MWO-1"})
		self.assertTrue(action["hide_on_success"])
		self.assertIs(
			frappe.get_attr(action["server_action"]),
			mwo_mod.cancel_split_blocking_stock_entries,
		)

	def test_mrs_without_moved_stock_are_allowed(self):
		self.assert_allowed(split_from="MWO-0", split_mrs=["MR-B"])
		self.assertEqual(
			self.stock_queries[0]["filters"],
			{"material_request": ["in", ["MR-B"]], "docstatus": 1},
		)

	def test_no_mrs_skips_the_stock_query(self):
		self.assert_allowed()
		self.assertFalse(self.stock_queries)


class TestSplitCancelsMaterialRequests(UnitTestCase):
	"""Which Material Requests ``create_split_work_order`` cancels once the split goes ahead.

	The bug this closed: the cancel only matched MRDs with no custom_manufacturing_work_order,
	so splitting a split child left the MR minted for it (stamped with its own name) open.
	The eligibility gate is patched out -- TestSplitWorkOrderEligibility covers it.
	"""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		# See TestSplitWorkOrderEligibility.setUpClass: build the translation cache unpatched.
		frappe._("Work Order")

	def _run(self, *, split_from=None, split_mrs=("MR-1", "MR-2")):
		mr_queries = []
		real_get_all = frappe.get_all

		def _gv(doctype, filters=None, fieldname="name", *args, **kwargs):
			if doctype == "Manufacturing Setting" and fieldname == "wo_split_limit":
				return 0
			if doctype == "Manufacturing Work Order" and fieldname == [
				"manufacturing_order",
				"split_from",
			]:
				return ("PMO-1", split_from)
			return None

		def _ga(doctype, *args, **kwargs):
			if doctype == "Manufacturing Operation":
				# The open-operations query (or_filters) finds nothing blocking; the pending
				# query returns one operation for the split to mark Finished.
				return [] if "or_filters" in kwargs else ["MOP-P1"]
			if doctype == "Material Request":
				mr_queries.append(kwargs)
				return list(split_mrs)
			return real_get_all(doctype, *args, **kwargs)

		with (
			patch.object(mwo_mod, "validate_split_eligibility"),
			patch("frappe.db.get_value", side_effect=_gv),
			patch("frappe.get_all", side_effect=_ga),
			patch.object(mwo_mod, "get_mapped_doc") as mapped,
			patch.object(mwo_mod, "set_values_in_bulk") as bulk,
			patch("frappe.db.set_value") as set_value,
		):
			mwo_mod.create_split_work_order("MWO-B", "Test_Company", "Labh", 2)

		self.mr_queries = mr_queries
		self.mapped = mapped
		self.bulk = bulk
		return [c.args for c in set_value.call_args_list]

	def test_split_child_cancels_the_mr_stamped_with_it(self):
		writes = self._run(split_from="MWO-A")
		self.assertEqual(
			self.mr_queries[0],
			{
				"filters": {
					"custom_manufacturing_work_order": "MWO-B",
					"docstatus": ["!=", 2],
				},
				"pluck": "name",
			},
		)
		cancelled = {"docstatus": 2, "workflow_state": "Cancelled"}
		self.assertIn(("Material Request", "MR-1", cancelled), writes)
		self.assertIn(("Material Request", "MR-2", cancelled), writes)

	def test_original_cancels_the_unclaimed_pmo_mrds(self):
		self._run()
		self.assertEqual(
			self.mr_queries[0]["filters"],
			{
				"manufacturing_order": "PMO-1",
				"title": ["like", "MRD%"],
				"custom_manufacturing_work_order": ["is", "not set"],
				"docstatus": ["!=", 2],
			},
		)

	def test_nothing_to_cancel_only_closes_the_work_order(self):
		writes = self._run(split_from="MWO-A", split_mrs=())
		self.assertEqual(
			writes,
			[
				(
					"Manufacturing Work Order",
					"MWO-B",
					{"has_split_mwo": 1, "status": "Closed"},
				)
			],
		)

	def test_children_created_and_pending_operations_finished(self):
		self._run()
		self.assertEqual(self.mapped.call_count, 2)
		self.bulk.assert_called_once_with(
			"Manufacturing Operation", ["MOP-P1"], {"status": "Finished"}
		)


def _blocking(entries=("STE-LATE", "STE-EARLY"), requests=("MR-1",)):
	"""What _split_blocking_stock returns: the entries already in cancel order."""
	return frappe._dict(material_requests=list(requests), entries=list(entries))


class TestCancelSplitBlockingStockEntries(UnitTestCase):
	"""The Split button's "Cancel Stock Entries": list, confirm, cancel latest first.

	MWO-KGJPL-EA12952-001-1-91.75-Y-01: the split listed MAT-STE-57562 and MAT-STE-57561
	and the planner had to cancel each by hand, in that order. Mock-only -- the rules for
	what blocks a split have their own class above.
	"""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		# Build the translation cache before frappe.get_all is stubbed.
		frappe._("Stock Entry")

	# --- get_split_blocking_stock_entries --------------------------------------------

	def test_other_refusals_are_raised_before_any_stock_is_read(self):
		with (
			patch.object(mwo_mod.frappe, "has_permission"),
			patch.object(
				mwo_mod,
				"_validate_split_basics",
				side_effect=frappe.ValidationError("can be split only in"),
			),
			patch.object(mwo_mod, "_split_blocking_stock") as blocking,
		):
			with self.assertRaisesRegex(frappe.ValidationError, "can be split only in"):
				mwo_mod.get_split_blocking_stock_entries("MWO-1")
		blocking.assert_not_called()

	def test_entries_come_back_in_cancel_order_with_stopped_requests(self):
		real_get_all = frappe.get_all

		def _ga(doctype, *args, **kwargs):
			if doctype == "Stock Entry":
				# The database's order, not the cancel order: the cancel order has to win.
				return [
					frappe._dict(
						name=n, stock_entry_type="T", posting_date="2026-10-07"
					)
					for n in ("STE-EARLY", "STE-LATE")
				]
			return real_get_all(doctype, *args, **kwargs)

		with (
			patch.object(mwo_mod.frappe, "has_permission"),
			patch.object(mwo_mod, "_validate_split_basics"),
			patch.object(mwo_mod, "_split_blocking_stock", return_value=_blocking()),
			patch.object(mwo_mod, "_stopped_requests", return_value=["MR-1"]),
			patch.object(mwo_mod.frappe, "get_all", side_effect=_ga),
		):
			out = mwo_mod.get_split_blocking_stock_entries("MWO-1")
		self.assertEqual([e.name for e in out["entries"]], ["STE-LATE", "STE-EARLY"])
		self.assertEqual(out["material_requests"], ["MR-1"])
		self.assertEqual(out["stopped"], ["MR-1"])

	# --- cancel_split_blocking_stock_entries ------------------------------------------

	def _queue(
		self, *, blocking=None, stopped=(), enqueued=False, permission=None, eod=None
	):
		with (
			patch.object(
				mwo_mod.frappe, "has_permission", side_effect=permission
			) as has_permission,
			patch.object(mwo_mod, "_validate_split_basics"),
			patch.object(
				mwo_mod, "_split_blocking_stock", return_value=blocking or _blocking()
			),
			patch.object(mwo_mod, "_stopped_requests", return_value=list(stopped)),
			patch.object(mwo_mod, "validate_not_eod_sync_locked", side_effect=eod),
			patch.object(mwo_mod, "is_job_enqueued", return_value=enqueued),
			patch.object(mwo_mod.frappe, "enqueue") as enqueue,
			patch.object(mwo_mod.frappe, "msgprint") as msgprint,
		):
			try:
				mwo_mod.cancel_split_blocking_stock_entries("MWO-1")
			finally:
				self.enqueue = enqueue
				self.has_permission = has_permission
				self.msgprint = msgprint

	def test_nothing_blocking_queues_nothing(self):
		self._queue(blocking=_blocking(entries=(), requests=()))
		self.enqueue.assert_not_called()
		self.assertIn("Nothing to cancel", self.msgprint.call_args[0][0])

	def test_missing_cancel_right_on_any_entry_queues_nothing(self):
		def _permission(doctype, ptype="read", doc=None, **kwargs):
			if doctype == "Stock Entry" and ptype == "cancel" and doc == "STE-EARLY":
				raise frappe.PermissionError
			return True

		with self.assertRaises(frappe.PermissionError):
			self._queue(permission=_permission)
		self.enqueue.assert_not_called()

	def test_a_stopped_request_needs_write_on_it(self):
		self._queue(stopped=["MR-1"])
		self.has_permission.assert_any_call(
			"Material Request", "write", "MR-1", throw=True
		)

	def test_eod_lock_refuses_up_front(self):
		with self.assertRaises(frappe.ValidationError):
			self._queue(eod=frappe.ValidationError("EOD sync is in progress"))
		self.enqueue.assert_not_called()

	def test_a_second_click_while_queued_is_refused(self):
		with self.assertRaisesRegex(frappe.ValidationError, "already being cancelled"):
			self._queue(enqueued=True)
		self.enqueue.assert_not_called()

	def test_queues_one_long_job_per_work_order(self):
		self._queue()
		for se in ("STE-LATE", "STE-EARLY"):
			for ptype in ("write", "cancel"):
				self.has_permission.assert_any_call(
					"Stock Entry", ptype, se, throw=True
				)
		self.enqueue.assert_called_once()
		args, kwargs = self.enqueue.call_args
		self.assertIs(args[0], mwo_mod._cancel_split_blocking_stock_entries)
		self.assertEqual(
			kwargs,
			{
				"queue": "long",
				"timeout": 4500,
				"job_id": "split_cancel_se::MWO-1",
				"deduplicate": True,
				"enqueue_after_commit": True,
				"docname": "MWO-1",
				"requested_by": frappe.session.user,
				"reopen": [],
			},
		)

	def test_queued_job_carries_the_requests_it_may_reopen(self):
		self._queue(stopped=["MR-1"])
		self.assertEqual(self.enqueue.call_args.kwargs["reopen"], ["MR-1"])
		self.assertIn("MR-1 will be re-opened first", self.msgprint.call_args[0][0])

	# --- the job ------------------------------------------------------------------------

	def _run_job(
		self,
		*,
		stopped=(),
		reopen=None,
		already_cancelled=(),
		fail_on=None,
		permission=None,
		request_write_denied=False,
		basics=None,
	):
		calls = []

		def _get_doc(doctype, name=None, *args, **kwargs):
			if doctype == "Material Request":
				mr = MagicMock()

				def _check(ptype):
					calls.append(("check", name, ptype))
					if request_write_denied:
						raise frappe.PermissionError

				mr.check_permission.side_effect = _check
				mr.update_status.side_effect = lambda status: calls.append(
					("reopen", name, status)
				)
				return mr
			if doctype == "Stock Entry":
				entry = MagicMock()
				entry.docstatus = 2 if name in already_cancelled else 1

				def _cancel():
					if name == fail_on:
						raise frappe.ValidationError(
							"Batch <strong>B1</strong>\n\t\t\t\thas negative stock"
						)
					calls.append(("cancel", name))

				entry.cancel.side_effect = _cancel
				return entry
			raise AssertionError(f"unexpected get_doc on {doctype}")

		with (
			patch.object(
				mwo_mod.frappe,
				"set_user",
				side_effect=lambda u: calls.append(("user", u)),
			),
			patch.object(mwo_mod, "_validate_split_basics", side_effect=basics),
			patch.object(mwo_mod, "_split_blocking_stock", return_value=_blocking()),
			patch.object(mwo_mod, "_stopped_requests", return_value=list(stopped)),
			patch.object(mwo_mod.frappe, "has_permission", side_effect=permission),
			patch.object(mwo_mod, "validate_not_eod_sync_locked"),
			patch.object(mwo_mod.frappe, "get_doc", side_effect=_get_doc),
			patch("frappe.db.commit", side_effect=lambda: calls.append(("commit",))),
			patch(
				"frappe.db.rollback", side_effect=lambda: calls.append(("rollback",))
			),
			patch.object(mwo_mod.frappe, "log_error") as log_error,
			patch.object(mwo_mod, "_report_split_cancel") as report,
		):
			previous_user = frappe.session.user
			mwo_mod._cancel_split_blocking_stock_entries(
				"MWO-1", "planner@example.com", reopen=reopen
			)
		# The job hands the session back to whoever ran it, whatever happened inside.
		self.assertEqual(calls.pop(), ("user", previous_user))
		return calls, report, log_error

	def test_job_runs_as_the_requester_and_reopens_before_cancelling(self):
		calls, _, _ = self._run_job(stopped=["MR-1"], reopen=["MR-1"])
		self.assertEqual(calls[0], ("user", "planner@example.com"))
		self.assertLess(
			calls.index(("reopen", "MR-1", "Submitted")),
			calls.index(("cancel", "STE-LATE")),
		)

	def test_write_is_checked_on_the_request_right_before_reopening(self):
		"""update_status is ERPNext's controller method, which checks no permission."""
		calls, _, _ = self._run_job(stopped=["MR-1"], reopen=["MR-1"])
		reopened_at = calls.index(("reopen", "MR-1", "Submitted"))
		self.assertEqual(calls[reopened_at - 1], ("check", "MR-1", "write"))

	def test_a_request_stopped_after_the_click_is_not_reopened(self):
		"""GK-SPLIT-CANCEL-AUTH-001: the click saw no Stopped request, so it checked no MR
		write right; one stopped while the job waited must not be re-opened unchecked."""
		calls, report, _ = self._run_job(stopped=["MR-1"], reopen=[])
		self.assertEqual(calls[1:], [("rollback",)])
		message = report.call_args[0][2]
		self.assertFalse(report.call_args.kwargs["ok"])
		self.assertIn("Nothing was changed", message)
		self.assertIn("MR-1 was stopped after the cancellation was confirmed", message)

	def test_request_write_missing_at_run_time_changes_nothing(self):
		def _permission(doctype, ptype="read", doc=None, **kwargs):
			if doctype == "Material Request":
				raise frappe.PermissionError
			return True

		calls, report, _ = self._run_job(
			stopped=["MR-1"], reopen=["MR-1"], permission=_permission
		)
		self.assertEqual(calls[1:], [("rollback",)])
		self.assertIn("Nothing was changed", report.call_args[0][2])

	def test_rights_lost_after_the_precheck_stop_before_the_reopen(self):
		calls, report, _ = self._run_job(
			stopped=["MR-1"], reopen=["MR-1"], request_write_denied=True
		)
		self.assertNotIn(("reopen", "MR-1", "Submitted"), calls)
		self.assertEqual([c for c in calls if c[0] in ("commit", "cancel")], [])
		self.assertIn("Nothing was changed", report.call_args[0][2])

	def test_a_work_order_that_left_planning_is_left_alone(self):
		calls, report, _ = self._run_job(
			basics=frappe.ValidationError("can be split only in Manufacturing Plan")
		)
		self.assertEqual(calls[1:], [("rollback",)])
		self.assertIn(
			"Nothing was changed: can be split only in", report.call_args[0][2]
		)

	def test_missing_cancel_right_on_the_last_entry_changes_nothing(self):
		def _permission(doctype, ptype="read", doc=None, **kwargs):
			if doctype == "Stock Entry" and ptype == "cancel" and doc == "STE-EARLY":
				raise frappe.PermissionError
			return True

		calls, report, _ = self._run_job(permission=_permission)
		self.assertEqual(calls[1:], [("rollback",)])
		self.assertIn("Nothing was changed", report.call_args[0][2])

	def test_cancels_latest_first_committing_each(self):
		calls, report, log_error = self._run_job()
		self.assertEqual(
			calls[1:],
			[("cancel", "STE-LATE"), ("commit",), ("cancel", "STE-EARLY"), ("commit",)],
		)
		log_error.assert_not_called()
		_, _, message = report.call_args[0]
		self.assertIn("STE-LATE, STE-EARLY", message)
		self.assertTrue(report.call_args.kwargs["ok"])

	def test_an_entry_cancelled_meanwhile_is_skipped(self):
		calls, _, _ = self._run_job(already_cancelled=("STE-LATE",))
		self.assertEqual(
			[c for c in calls if c[0] == "cancel"], [("cancel", "STE-EARLY")]
		)

	def test_stops_at_the_first_failure_and_keeps_what_is_done(self):
		calls, report, log_error = self._run_job(fail_on="STE-EARLY")
		self.assertEqual(
			calls[1:], [("cancel", "STE-LATE"), ("commit",), ("rollback",)]
		)
		log_error.assert_called_once()
		_, _, message = report.call_args[0]
		self.assertFalse(report.call_args.kwargs["ok"])
		self.assertIn("Stopped at STE-EARLY", message)
		self.assertIn("Batch B1 has negative stock", message)
		self.assertIn("Already cancelled: STE-LATE", message)

	# --- reporting ------------------------------------------------------------------------

	def test_report_reaches_timeline_bell_and_popup(self):
		mwo = MagicMock()
		real_get_value = frappe.db.get_value

		def _gv(doctype, filters=None, fieldname="name", *args, **kwargs):
			if doctype == "User":
				return "planner@example.com"
			return real_get_value(doctype, filters, fieldname, *args, **kwargs)

		with (
			patch.object(mwo_mod.frappe, "get_doc", return_value=mwo),
			patch("frappe.db.get_value", side_effect=_gv),
			patch.object(mwo_mod, "enqueue_create_notification") as notify,
			patch.object(mwo_mod.frappe, "publish_realtime") as popup,
		):
			mwo_mod._report_split_cancel(
				"MWO-1", "planner", "Stopped at STE-1", ok=False
			)

		mwo.add_comment.assert_called_once_with("Comment", "Stopped at STE-1")
		notify.assert_called_once_with(
			"planner@example.com",
			{
				"type": "Alert",
				"document_type": "Manufacturing Work Order",
				"document_name": "MWO-1",
				"subject": "Stopped at STE-1",
			},
		)
		event, payload = popup.call_args[0]
		self.assertEqual(event, "msgprint")
		self.assertEqual(payload["indicator"], "red")
		self.assertEqual(
			popup.call_args.kwargs, {"user": "planner", "after_commit": True}
		)


def create_pmo(self):
	create_man_plan(self)
	pmo = frappe.get_last_doc("Parent Manufacturing Order")
	pmo.diamond_department = "Diamond Setting - T"
	pmo.gemstone_department = "Diamond Setting - T"
	pmo.manufacturer = "Shubh"
	pmo.save()
	pmo.submit()
	return pmo


# What a submitted parent carries and a split child must not: on_submit stamps it.
PARENT_START = "2026-01-05 10:00:00"
SPLIT_RUNTIME_FIELDS = {
	"manufacturing_operation",
	"start_datetime",
	"status",
	"tree_number",
	"has_split_mwo",
}


class TestSplitChildStartsClean(UnitTestCase):
	"""A split child is a NEW draft work order. It must not start out with its parent's
	current operation, start time, status, casting tree or split flag.

	The live shape: never-submitted split children pointing at their parent's current
	operation, two of them discarded and still reading "Not Started". The split mapped
	the parent with no field_no_map, frappe.model.mapper.map_fields copies every
	same-named field whose DocField is not no_copy, and Frappe v16's Discard never runs
	on_cancel. The schema half is checked on the site's meta and through Frappe's own
	mapper and copy rules on unsaved documents; the rest is mock-only, like the split
	classes above. TestSplitChildPointerLifecycle runs the same story on the CI seed.
	"""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		# See TestSplitWorkOrderEligibility.setUpClass: build the translation cache unpatched.
		frappe._("Work Order")

	# --- schema --------------------------------------------------------------------------

	def test_pointer_and_start_time_are_no_copy(self):
		meta = frappe.get_meta("Manufacturing Work Order")
		for fieldname in ("manufacturing_operation", "start_datetime"):
			with self.subTest(fieldname=fieldname):
				df = meta.get_field(fieldname)
				self.assertIsNotNone(
					df, f"{fieldname} is missing from Manufacturing Work Order"
				)
				self.assertEqual(cint(df.no_copy), 1)

	def test_a_duplicate_does_not_carry_the_pointer_or_the_start_time(self):
		"""Frappe's own no_copy rule rather than the flag alone; desk Duplicate applies the
		same rule in the browser. Amend still copies no_copy fields, which is what
		validate's pointer check is for."""
		source = frappe.new_doc("Manufacturing Work Order")
		source.update(
			{
				"manufacturing_operation": "MOP-PARENT",
				"start_datetime": PARENT_START,
				"seq": 7,
			}
		)

		duplicate = frappe.copy_doc(source, ignore_no_copy=False)

		self.assertFalse(duplicate.manufacturing_operation)
		self.assertFalse(duplicate.start_datetime)
		self.assertEqual(duplicate.seq, 7)

	# --- create_split_work_order ---------------------------------------------------------

	def _split(self, count=2):
		"""Run the split with the database stubbed: one record per child made, holding the
		table map handed to get_mapped_doc and the status the child was saved with."""
		made = []
		real_get_all = frappe.get_all

		def _mapped(from_doctype, from_docname, table_maps, *args, **kwargs):
			child = MagicMock()
			child.status = "Not Started"  # what the old mapping copied from the parent
			record = frappe._dict(
				source=(from_doctype, from_docname), table_maps=table_maps, saved_as=[]
			)
			child.save.side_effect = lambda: record.saved_as.append(child.status)
			made.append(record)
			return child

		def _gv(doctype, filters=None, fieldname="name", *args, **kwargs):
			if doctype == "Manufacturing Setting" and fieldname == "wo_split_limit":
				return 0
			return None

		def _ga(doctype, *args, **kwargs):
			if doctype == "Manufacturing Operation":
				return []  # nothing open, nothing pending
			return real_get_all(doctype, *args, **kwargs)

		with (
			patch.object(mwo_mod, "validate_split_eligibility"),
			patch.object(mwo_mod, "_get_split_material_requests", return_value=[]),
			patch("frappe.db.get_value", side_effect=_gv),
			patch("frappe.get_all", side_effect=_ga),
			patch.object(mwo_mod, "get_mapped_doc", side_effect=_mapped),
			patch.object(mwo_mod, "set_values_in_bulk"),
			patch("frappe.db.set_value"),
		):
			mwo_mod.create_split_work_order("MWO-PARENT", "Test_Company", "Labh", count)
		return made

	def test_each_child_is_mapped_from_the_parent_and_saved_as_a_draft(self):
		made = self._split(count=2)
		self.assertEqual(len(made), 2)
		for record in made:
			self.assertEqual(record.source, ("Manufacturing Work Order", "MWO-PARENT"))
			self.assertEqual(record.saved_as, ["Draft"])

	def test_the_split_names_the_parents_runtime_fields(self):
		(record,) = self._split(count=1)
		table_map = record.table_maps["Manufacturing Work Order"]
		self.assertEqual(table_map["doctype"], "Manufacturing Work Order")
		self.assertEqual(table_map["field_map"], {"name": "split_from"})
		self.assertEqual(set(table_map["field_no_map"]), SPLIT_RUNTIME_FIELDS)

	def test_the_split_mapping_leaves_the_parents_runtime_state_behind(self):
		"""Drive Frappe's own map_fields with the exact table map the split passes."""
		(record,) = self._split(count=1)
		table_map = record.table_maps["Manufacturing Work Order"]
		parent = frappe.new_doc("Manufacturing Work Order")
		parent.update(
			{
				"name": "MWO-PARENT",
				"manufacturing_operation": "MOP-PARENT",
				"start_datetime": PARENT_START,
				"status": "Not Started",
				"tree_number": "TREE-PARENT",
				"has_split_mwo": 1,
				"seq": 7,
			}
		)

		# Control: a mapping without field_no_map -- the old split -- hands these over.
		bare = frappe.new_doc("Manufacturing Work Order")
		map_fields(parent, bare, {"doctype": "Manufacturing Work Order"}, None)
		self.assertEqual(bare.status, "Not Started")
		self.assertEqual(bare.tree_number, "TREE-PARENT")
		self.assertEqual(cint(bare.has_split_mwo), 1)

		child = frappe.new_doc("Manufacturing Work Order")
		map_fields(parent, child, table_map, None)

		self.assertFalse(child.manufacturing_operation)
		self.assertFalse(child.start_datetime)
		self.assertEqual(child.status, "Draft")
		self.assertFalse(child.tree_number)
		self.assertEqual(cint(child.has_split_mwo), 0)
		# The rest of the parent still comes over, and the child knows where it came from.
		self.assertEqual(child.seq, 7)
		self.assertEqual(child.split_from, "MWO-PARENT")

	# --- validate: a draft keeps only an operation it owns ------------------------------

	def _clear(self, *, docstatus=0, pointer="MOP-PARENT", owner="MWO-PARENT"):
		doc = frappe._dict(
			name="MWO-CHILD", docstatus=docstatus, manufacturing_operation=pointer
		)
		with patch.object(mwo_mod, "owner_of", return_value=owner) as lookup:
			mwo_mod.ManufacturingWorkOrder._clear_foreign_operation_pointer(doc)
		return doc, lookup

	def test_validate_runs_the_pointer_check(self):
		doc = MagicMock()
		mwo_mod.ManufacturingWorkOrder.validate(doc)
		doc._clear_foreign_operation_pointer.assert_called_once_with()

	def test_a_draft_drops_an_operation_another_work_order_owns(self):
		"""A legacy split child, or an Amend of a cancelled work order: Frappe's amend
		copies no_copy fields, so the draft arrives pointing at the original's operation."""
		doc, lookup = self._clear()
		self.assertIsNone(doc.manufacturing_operation)
		lookup.assert_called_once_with("MOP-PARENT")

	def test_a_draft_keeps_an_operation_it_owns(self):
		# Names compare the way MariaDB compares them: case-insensitively.
		doc, _ = self._clear(pointer="MOP-OWN", owner="mwo-child")
		self.assertEqual(doc.manufacturing_operation, "MOP-OWN")

	def test_a_draft_drops_an_operation_that_no_longer_exists(self):
		doc, _ = self._clear(owner=None)
		self.assertIsNone(doc.manufacturing_operation)

	def test_a_submitted_work_order_is_left_to_the_ir_flows(self):
		doc, lookup = self._clear(docstatus=1)
		self.assertEqual(doc.manufacturing_operation, "MOP-PARENT")
		lookup.assert_not_called()

	def test_no_operation_means_no_lookup(self):
		_, lookup = self._clear(pointer=None)
		lookup.assert_not_called()

	# --- on_discard ----------------------------------------------------------------------

	def test_discard_drops_the_pointer_and_cancels(self):
		doc = MagicMock()
		mwo_mod.ManufacturingWorkOrder.on_discard(doc)
		doc.db_set.assert_called_once_with(
			{"manufacturing_operation": None, "status": "Cancelled"}
		)


def _pending_siblings_message(fg_name):
	"""What the finished-goods submit gate says about its siblings ("" when none block)."""
	fg = frappe.get_doc("Manufacturing Work Order", fg_name)
	try:
		fg.validate_other_work_orders()
	except frappe.ValidationError as e:
		return str(e)
	finally:
		frappe.clear_messages()
	return ""


class TestSplitChildPointerLifecycle(IntegrationTestCase):
	"""The same story end to end on the CI seed: split a submitted work order into two
	drafts, submit one of them and discard the other.

	setUpClass skips IntegrationTestCase.setUpClass, like TestManufacturingWorkOrder above
	and the other create_pmo-based classes in this app: the base would build Frappe test
	records for every doctype a work order links to. Nothing is rolled back, so run this on
	a disposable site (CI's test_site).

	Two Material Request helpers are stubbed. Both are covered by the mock classes above
	and neither touches the pointer. _get_split_material_requests filters on
	Material Request.custom_manufacturing_work_order, a column that only the
	add_material_request_mwo_field patch creates -- and install-app records patches as
	applied without running them, so a freshly installed CI site has no such column.
	create_mr_for_split_work_order copies the order's MRD for the submitted child.
	"""

	@classmethod
	def setUpClass(cls):
		# What create_pmo's helpers read from their first argument.
		cls.branch = frappe.get_value("Branch", {"branch_name": "Test Branch"}, "name")
		cls.warehouse = frappe.get_value(
			"Warehouse", {"warehouse_name": "Test_Warehouse"}, "name"
		)

		pmo = create_pmo(cls)
		work_orders = frappe.get_all(
			"Manufacturing Work Order",
			filters={"manufacturing_order": pmo.name},
			fields=["name", "for_fg"],
			order_by="creation asc",
		)
		cls.fg_name = next(w.name for w in work_orders if w.for_fg)
		parent = frappe.get_doc(
			"Manufacturing Work Order",
			next(w.name for w in work_orders if not w.for_fg),
		)
		parent.submit()
		cls.parent_name = parent.name
		cls.parent_mop = parent.manufacturing_operation

		with patch.object(mwo_mod, "_get_split_material_requests", return_value=[]):
			mwo_mod.create_split_work_order(
				parent.name, parent.company, parent.manufacturer, 2
			)

		# A snapshot taken before the tests below submit one child and discard the other.
		cls.children = frappe.get_all(
			"Manufacturing Work Order",
			filters={"split_from": parent.name},
			fields=["name", "docstatus", *sorted(SPLIT_RUNTIME_FIELDS)],
			order_by="creation asc",
		)

	def test_children_start_as_drafts_without_the_parents_state(self):
		self.assertTrue(self.parent_mop)
		self.assertEqual(len(self.children), 2)
		for child in self.children:
			with self.subTest(child=child.name):
				self.assertEqual(child.docstatus, 0)
				self.assertEqual(child.status, "Draft")
				self.assertFalse(child.manufacturing_operation)
				self.assertFalse(child.start_datetime)
				self.assertFalse(child.tree_number)
				self.assertEqual(cint(child.has_split_mwo), 0)
		# The split closes the parent but leaves it on its own operation.
		parent = frappe.db.get_value(
			"Manufacturing Work Order",
			self.parent_name,
			["manufacturing_operation", "has_split_mwo"],
			as_dict=True,
		)
		self.assertEqual(parent.manufacturing_operation, self.parent_mop)
		self.assertEqual(cint(parent.has_split_mwo), 1)

	def test_submitting_a_child_points_it_at_its_own_operation(self):
		child = frappe.get_doc("Manufacturing Work Order", self.children[0].name)
		with patch.object(mwo_mod, "create_mr_for_split_work_order") as mint_mr:
			child.submit()
		mint_mr.assert_called_once_with(child.name, child.company, child.manufacturer)

		row = frappe.db.get_value(
			"Manufacturing Work Order",
			child.name,
			["manufacturing_operation", "status", "start_datetime"],
			as_dict=True,
		)
		self.assertTrue(row.manufacturing_operation)
		self.assertNotEqual(row.manufacturing_operation, self.parent_mop)
		self.assertEqual(
			frappe.db.get_value(
				"Manufacturing Operation",
				row.manufacturing_operation,
				"manufacturing_work_order",
			),
			child.name,
		)
		self.assertEqual(row.status, "Not Started")
		self.assertTrue(row.start_datetime)

	def test_saving_a_draft_drops_a_pointer_it_does_not_own(self):
		# The legacy shape, written straight to the database the way the old mapping left
		# it (validate never saw it): a draft pointing at another work order's operation.
		frappe.db.set_value(
			"Manufacturing Work Order",
			self.fg_name,
			"manufacturing_operation",
			self.parent_mop,
			update_modified=False,
		)
		fg = frappe.get_doc("Manufacturing Work Order", self.fg_name)
		self.assertEqual(fg.manufacturing_operation, self.parent_mop)

		fg.save()

		self.assertFalse(
			frappe.db.get_value(
				"Manufacturing Work Order", self.fg_name, "manufacturing_operation"
			)
		)

	def test_discarding_a_child_clears_its_pointer_and_cancels_it(self):
		name = self.children[1].name
		frappe.db.set_value(
			"Manufacturing Work Order",
			name,
			"manufacturing_operation",
			self.parent_mop,
			update_modified=False,
		)
		# A draft sibling blocks the finished-goods submit...
		self.assertIn(f"<b>{name}</b>", _pending_siblings_message(self.fg_name))

		frappe.get_doc("Manufacturing Work Order", name).discard()

		row = frappe.db.get_value(
			"Manufacturing Work Order",
			name,
			["docstatus", "status", "manufacturing_operation"],
			as_dict=True,
		)
		self.assertEqual(row.docstatus, 2)
		self.assertEqual(row.status, "Cancelled")
		self.assertFalse(row.manufacturing_operation)
		# ...a discarded one no longer does: validate_other_work_orders skips docstatus 2.
		self.assertNotIn(f"<b>{name}</b>", _pending_siblings_message(self.fg_name))
