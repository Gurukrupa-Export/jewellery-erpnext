# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""Unit coverage for the casting-tree layer on Employee IR / Tree Number.

These exercise the pure decision logic without standing up a full casting
scenario (BOM -> Manufacturing Plan -> PMO -> MWO -> MOP -> EIR):

  * tree weight / flask arithmetic (tree_utils) — the formulas mirrored from
	Main Slip, must match it exactly.
  * Tree Number status machine (_tree_status): Issued -> Partially Received ->
	Received as the Material Details ledger fills.
  * validate_casting_tree: all-same-metal on one tree. (The all-or-nothing
	re-issue rule is enforced at submit by validate_casting_group_complete, NOT
	here — see TestValidateCastingGroupComplete. That rule is gated by
	MOP Settings.enforce_full_casting_tree_reissue and ships OFF.)

DB access inside the functions is mocked by doctype so the tests stay fast and
independent of master data.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.exceptions import ValidationError
from frappe.tests import IntegrationTestCase

from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events import (
	tree_casting,
)
from jewellery_erpnext.jewellery_erpnext.doctype.tree_number import (
	tree_material_balance as tree_balance,
)
from jewellery_erpnext.jewellery_erpnext.doctype.tree_number import tree_utils
from jewellery_erpnext.jewellery_erpnext.doctype.tree_number.doc_events import (
	tree_stock_entry as tse,
)

# Manufacturing Setting row used by the arithmetic tests.
_MFG_SETTING = {
	"wax_to_gold_18": 16.0,
	"powder_value": 100.0,
	"water_value": 40.0,
	"boric_value": 5.0,
	"special_powder_boric_value": 2.0,
	"power_value_individual": 80.0,
	"water_value_individual": 38.0,
}


class _FakeMWO:
	"""Minimal stand-in for a Manufacturing Work Order doc."""

	def __init__(self, name, **attrs):
		self.name = name
		self._attrs = attrs

	def get(self, key, default=None):
		return self._attrs.get(key, default)


def _md(issue, receive, loss):
	row = SimpleNamespace(issue_qty=issue, receive_qty=receive, loss_qty=loss)
	row.pending_qty = issue - receive - loss
	return row


class _EIROpRow(SimpleNamespace):
	"""Employee IR Operation row that behaves like a real child Document.

	Two things a bare SimpleNamespace does not give us, both of which the casting
	code uses on real child rows:

	  * ``db_set`` -- ``create_tree_on_issue`` writes the tree back onto the row that
	    way (the document is already submitted by then). Recorded here so the
	    issue-stamp tests can assert on it.
	  * ``get`` -- ``unlink_tree_on_issue_cancel`` reads the row with ``row.get(...)``,
	    the same accessor ``frappe.model.document.Document`` provides. Omitting it made
	    the fake diverge from the thing it stands in for, and the tests failed on the
	    FAKE rather than on the code under test.
	"""

	def __init__(self, **kwargs):
		kwargs.setdefault("tree_number", None)
		super().__init__(**kwargs)

	def get(self, key, default=None):
		return getattr(self, key, default)

	def db_set(self, fieldname, value, **kwargs):
		setattr(self, fieldname, value)


class _EIRDoc(SimpleNamespace):
	"""Employee IR parent that behaves like a real Document.

	Same reasoning as ``_EIROpRow``, one level up. The casting code stamps the resolved
	tree onto the EIR HEADER as well as onto its rows, and reaches for ``get``/``db_set``
	to do it -- both of which ``frappe.model.document.Document`` provides and a bare
	SimpleNamespace does not. Leaving them off made the fake diverge from the thing it
	stands in for, so the tests blew up on the FAKE instead of exercising the code.
	"""

	def __init__(self, **kwargs):
		kwargs.setdefault("tree_number", None)
		super().__init__(**kwargs)

	def get(self, key, default=None):
		return getattr(self, key, default)

	def db_set(self, fieldname, value, **kwargs):
		setattr(self, fieldname, value)


def _eir(rows, op="Casting WO", typ="Issue"):
	return _EIRDoc(
		operation=op,
		type=typ,
		employee_ir_operations=[
			_EIROpRow(manufacturing_work_order=name) for name in rows
		],
	)


class TestTreeUtils(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def test_computed_gold_wt(self):
		with patch.object(tree_utils.frappe.db, "get_value", return_value=16.0):
			self.assertEqual(
				tree_utils.get_computed_gold_wt("MFR", "18KT", 10.0), 160.0
			)

	def test_unknown_touch_returns_zero(self):
		# No field map entry -> ratio 0 -> computed weight 0 (no DB call needed).
		self.assertEqual(tree_utils.get_computed_gold_wt("MFR", "GARBAGE", 10.0), 0.0)

	def test_flask_weights_without_wax_setting(self):
		with patch.object(
			tree_utils.frappe.db, "get_value", return_value=dict(_MFG_SETTING)
		):
			w = tree_utils.get_flask_weights("MFR", 100.0, is_wax_setting=False)
		# water = 100 * 40 / 100 = 40 ; boric/special suppressed
		self.assertEqual(w["water_weight"], 40.0)
		self.assertEqual(w["boric_powder_weight"], 0.0)
		self.assertEqual(w["special_powder_weight"], 0.0)

	def test_flask_weights_with_wax_setting(self):
		with patch.object(
			tree_utils.frappe.db, "get_value", return_value=dict(_MFG_SETTING)
		):
			w = tree_utils.get_flask_weights("MFR", 100.0, is_wax_setting=True)
		# water uses individual values: 100 * 38 / 80 = 47.5
		self.assertEqual(w["water_weight"], 47.5)
		# boric/special divide by ORIGINAL powder_value (100), matching main_slip
		self.assertEqual(w["boric_powder_weight"], 5.0)  # 100 * 5 / 100
		self.assertEqual(w["special_powder_weight"], 2.0)  # 100 * 2 / 100

	def tearDown(self):
		return super().tearDown()


class TestTreeStatus(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def test_issued_when_no_receipts(self):
		tree = SimpleNamespace(material_details=[_md(10, 0, 0)])
		self.assertEqual(tree_casting._tree_status(tree), "Issued")

	def test_partially_received(self):
		tree = SimpleNamespace(material_details=[_md(10, 4, 0)])
		self.assertEqual(tree_casting._tree_status(tree), "Partially Received")

	def test_received_when_pending_cleared_by_receive_and_loss(self):
		tree = SimpleNamespace(material_details=[_md(10, 9, 1)])
		self.assertEqual(tree_casting._tree_status(tree), "Received")

	def test_received_requires_all_rows_done(self):
		tree = SimpleNamespace(material_details=[_md(10, 10, 0), _md(5, 2, 0)])
		self.assertEqual(tree_casting._tree_status(tree), "Partially Received")

	def test_never_issued_row_blocks_received(self):
		# Row A issued+received (done), Row B never touched (all zeros — e.g. an unreceived
		# multicolour colour). Must NOT flip to "Received" while B still needs receiving.
		tree = SimpleNamespace(material_details=[_md(10, 10, 0), _md(0, 0, 0)])
		self.assertEqual(tree_casting._tree_status(tree), "Partially Received")

	def test_issue_zero_with_receive_is_never_received(self):
		# The GEPL-TR-26-00154 defect: metal recorded as received against a tree that was never
		# issued. Without issued metal there is nothing to have received, so the tree must never
		# read "Received" — it is an over-draw for the audit to flag.
		tree = SimpleNamespace(material_details=[_md(0, 8, 0)])
		self.assertEqual(tree_casting._tree_status(tree), "Partially Received")

	def test_untouched_tree_is_draft(self):
		tree = SimpleNamespace(material_details=[_md(0, 0, 0)])
		self.assertEqual(tree_casting._tree_status(tree), "Draft")

	def test_tree_without_material_rows_is_draft(self):
		# Bare Main Slip-created trees carry no ledger at all.
		self.assertEqual(
			tree_casting._tree_status(SimpleNamespace(material_details=[])), "Draft"
		)

	def test_received_when_receive_plus_loss_equals_issue_float_dust(self):
		# Regression for GEPL-TR-26-00147: 3 - 2.9 - 0.1 leaves floating-point dust (~8e-17)
		# just ABOVE zero, so a strict pending <= 0 wrongly stuck the tree at "Partially
		# Received" and the manual Submit button (shown only at "Received") never appeared.
		# The eps tolerance must treat it as fully received.
		self.assertGreater(_md(3, 2.9, 0.1).pending_qty, 0)  # confirm the dust is > 0
		tree = SimpleNamespace(material_details=[_md(3, 2.9, 0.1)])
		self.assertEqual(tree_casting._tree_status(tree), "Received")

	def test_partial_when_pending_above_eps(self):
		# A genuine shortfall larger than eps (0.1g remaining) must stay Partially Received.
		tree = SimpleNamespace(material_details=[_md(3, 2.8, 0.1)])
		self.assertEqual(tree_casting._tree_status(tree), "Partially Received")

	def tearDown(self):
		return super().tearDown()


class TestValidateCastingTree(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def _run(self, eir, mwos, tree_links=None, tree_status=None):
		"""Invoke validate_casting_tree with DB calls mocked.

		mwos: {name: _FakeMWO}
		tree_links: {mwo_name: tree_name}  (current MWO.tree_number)
		tree_status: {tree_name: status}
		"""
		tree_links = tree_links or {}
		tree_status = tree_status or {}

		def fake_get_value(doctype, name, field, *a, **k):
			if doctype == "Department Operation":
				return 1  # tree_no_reqd -> casting
			if doctype == "Manufacturing Work Order" and field == "tree_number":
				return tree_links.get(name)
			if doctype == "Tree Number" and field == "status":
				return tree_status.get(name)
			return None

		with (
			patch.object(
				tree_casting.frappe.db, "get_value", side_effect=fake_get_value
			),
			patch.object(
				tree_casting.frappe, "get_cached_doc", side_effect=lambda dt, n: mwos[n]
			),
		):
			tree_casting.validate_casting_tree(eir)

	def test_same_metal_passes(self):
		mwos = {
			"MWO-A": _FakeMWO(
				"MWO-A",
				metal_type="Gold",
				metal_touch="18KT",
				metal_purity="75",
				metal_colour="Y",
			),
			"MWO-B": _FakeMWO(
				"MWO-B",
				metal_type="Gold",
				metal_touch="18KT",
				metal_purity="75",
				metal_colour="Y",
			),
		}
		self._run(_eir(["MWO-A", "MWO-B"]), mwos)  # no throw

	def test_metal_mismatch_throws(self):
		mwos = {
			"MWO-A": _FakeMWO(
				"MWO-A",
				metal_type="Gold",
				metal_touch="18KT",
				metal_purity="75",
				metal_colour="Y",
			),
			"MWO-B": _FakeMWO(
				"MWO-B",
				metal_type="Gold",
				metal_touch="22KT",
				metal_purity="91",
				metal_colour="Y",
			),
		}
		with self.assertRaises(ValidationError):
			self._run(_eir(["MWO-A", "MWO-B"]), mwos)

	def test_multicolour_skips_colour_check(self):
		mwos = {
			"MWO-A": _FakeMWO(
				"MWO-A",
				metal_type="Gold",
				metal_touch="18KT",
				metal_purity="75",
				metal_colour="Y",
				multicolour=1,
			),
			"MWO-B": _FakeMWO(
				"MWO-B",
				metal_type="Gold",
				metal_touch="18KT",
				metal_purity="75",
				metal_colour="W",
				multicolour=1,
			),
		}
		self._run(_eir(["MWO-A", "MWO-B"]), mwos)  # colour differs but allowed

	def test_active_tree_no_longer_blocks_in_validate(self):
		# The atomic-issue block was REMOVED from validate_casting_tree: a work order still linked to
		# an active (non-terminal) tree no longer throws here. Whole-group vs partial re-issue is now
		# enforced at submit by validate_casting_group_complete (see TestValidateCastingGroupComplete),
		# so validate must stay silent to keep partial drafts saveable during row assembly.
		mwos = {
			"MWO-A": _FakeMWO(
				"MWO-A",
				metal_type="Gold",
				metal_touch="18KT",
				metal_purity="75",
				metal_colour="Y",
			),
		}
		# Prior tree still Issued (active) — previously this threw; now it must not.
		self._run(
			_eir(["MWO-A"]),
			mwos,
			tree_links={"MWO-A": "2026-01-01-0001"},
			tree_status={"2026-01-01-0001": "Issued"},
		)  # no throw

	def test_validate_ignores_tree_state_entirely(self):
		# validate_casting_tree no longer inspects Tree Number status at all: a whole-group re-issue
		# passes here for EVERY prior-tree state (this reproduces the GEPL-TR-26-00147 report — a tree
		# stuck at "Partially Received" no longer blocks the re-issue; the received-state decision
		# moved to submit).
		mwos = {
			"MWO-A": _FakeMWO(
				"MWO-A",
				metal_type="Gold",
				metal_touch="18KT",
				metal_purity="75",
				metal_colour="Y",
			),
			"MWO-B": _FakeMWO(
				"MWO-B",
				metal_type="Gold",
				metal_touch="18KT",
				metal_purity="75",
				metal_colour="Y",
			),
		}
		for status in ("Issued", "Partially Received", "Received", "Submitted"):
			self._run(
				_eir(["MWO-A", "MWO-B"]),
				mwos,
				tree_links={
					"MWO-A": "2026-01-01-0001",
					"MWO-B": "2026-01-01-0001",
				},
				tree_status={"2026-01-01-0001": status},
			)  # no throw for any tree state

	def tearDown(self):
		return super().tearDown()


class _MWODoc(SimpleNamespace):
	"""Fake MWO supporting both attribute access and .get() (like a real Document)."""

	def get(self, key, default=None):
		return getattr(self, key, default)


class _FakeTreeDoc:
	"""Captures the Tree Number the issue path builds, without touching the DB."""

	def __init__(self):
		self.material_details = []
		self.name = "TREE-TEST-0001"
		self.flags = SimpleNamespace()

	def set(self, key, value):
		setattr(self, key, value)

	def get(self, key, default=None):
		return getattr(self, key, default)

	def append(self, _table, row):
		child = SimpleNamespace(**row)
		self.material_details.append(child)
		return child

	def insert(self, *a, **k):
		pass


class TestCastingIssueQtySeed(IntegrationTestCase):
	"""create_tree_on_issue lists the metal-item rows with issue_qty=0; the Tree Number
	Issue Material button owns issue_qty (button-driven casting ledger). The
	casting_issue_qty_by_item helper (MWO.metal_weight) stays the planned reference."""

	def test_helper_sums_metal_weight_ignoring_gross_wt(self):
		attrs = dict(
			metal_type="Gold",
			metal_touch="22KT",
			metal_purity="91.9",
			metal_colour="Yellow",
		)
		rows = [
			(None, _MWODoc(name="A", metal_weight=7.657, gross_wt=0.0, **attrs)),
			(None, _MWODoc(name="B", metal_weight=2.343, gross_wt=0.0, **attrs)),
		]
		with patch.object(
			tree_casting, "get_item_from_attribute", return_value="M-G-22KT-91.9-Y"
		):
			out = tree_casting.casting_issue_qty_by_item(rows)
		# Both MWOs resolve to the same metal item -> summed; gross_wt (0) is irrelevant.
		self.assertEqual(out, {"M-G-22KT-91.9-Y": 10.0})

	def test_create_tree_on_issue_lists_rows_with_zero_issue_qty(self):
		mwo = _MWODoc(
			name="MWO-A",
			metal_type="Gold",
			metal_touch="22KT",
			metal_purity="91.9",
			metal_colour="Yellow",
			metal_weight=7.657,
			gross_wt=0.0,  # casting issue: no metal on the operation yet
		)
		eir = _EIRDoc(
			name="EIR-1",
			company="C",
			manufacturer="M",
			department="Waxing",
			operation="Casting",
			employee="E",
			employee_ir_operations=[_EIROpRow(manufacturing_work_order="MWO-A")],
		)
		fake_tree = _FakeTreeDoc()

		def fake_get_value(doctype, name, field, *a, **k):
			if doctype == "Department Operation":
				return 1  # tree_no_reqd -> casting
			return None

		with (
			patch.object(
				tree_casting.frappe.db, "get_value", side_effect=fake_get_value
			),
			patch.object(
				tree_casting.frappe, "get_cached_doc", side_effect=lambda dt, n: mwo
			),
			patch.object(tree_casting.frappe, "new_doc", return_value=fake_tree),
			patch.object(
				tree_casting, "get_item_from_attribute", return_value="M-G-22KT-91.9-Y"
			),
			patch.object(tree_casting.frappe.db, "set_value"),
		):
			tree_casting.create_tree_on_issue(eir)

		self.assertEqual(len(fake_tree.material_details), 1)
		md = fake_tree.material_details[0]
		self.assertEqual(md.item_code, "M-G-22KT-91.9-Y")
		# issue_qty starts at 0 (button-owned); the row just lists the metal item.
		self.assertEqual(md.issue_qty, 0)
		self.assertEqual(md.pending_qty, 0)


class TestIssueStampsTreeOnEirRows(IntegrationTestCase):
	"""The Issue that creates a casting tree stamps it onto its OWN operation rows.

	Before this, ``create_tree_on_issue`` wrote the tree only onto the work orders, so a
	casting Issue Employee IR showed an empty Tree Number column while the Receive that
	closed the loop showed a filled one. Both ends now carry it.

	The stamp is scoped to casting operations by ``is_casting_eir``
	(``Department Operation.tree_no_reqd``), never by the operation's name.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	def _issue(self, work_orders, casting=True):
		"""Run create_tree_on_issue over `work_orders`; return the EIR and the fake tree."""
		mwos = {
			name: _MWODoc(
				name=name,
				metal_type="Gold",
				metal_touch="22KT",
				metal_purity="91.9",
				metal_colour="Yellow",
				metal_weight=1.0,
				gross_wt=0.0,
			)
			for name in work_orders
		}
		eir = _EIRDoc(
			name="EIR-1",
			company="C",
			manufacturer="M",
			department="Waxing",
			operation="Casting",
			employee="E",
			employee_ir_operations=[
				_EIROpRow(manufacturing_work_order=n) for n in work_orders
			],
		)
		fake_tree = _FakeTreeDoc()

		def fake_get_value(doctype, name, field, *a, **k):
			if doctype == "Department Operation":
				return 1 if casting else 0
			return None

		with (
			patch.object(
				tree_casting.frappe.db, "get_value", side_effect=fake_get_value
			),
			patch.object(
				tree_casting.frappe, "get_cached_doc", side_effect=lambda dt, n: mwos[n]
			),
			patch.object(tree_casting.frappe, "new_doc", return_value=fake_tree),
			patch.object(
				tree_casting, "get_item_from_attribute", return_value="M-G-22KT-91.9-Y"
			),
			patch.object(tree_casting.frappe.db, "set_value"),
		):
			tree_casting.create_tree_on_issue(eir)

		return eir, fake_tree

	def test_every_row_carries_the_new_tree(self):
		eir, tree = self._issue(["MWO-A", "MWO-B"])
		for row in eir.employee_ir_operations:
			self.assertEqual(row.tree_number, tree.name)

	def test_the_row_stamp_matches_the_work_order_stamp(self):
		# One tree per casting Issue: the row and its work order can never disagree.
		eir, tree = self._issue(["MWO-A"])
		self.assertEqual(eir.employee_ir_operations[0].tree_number, "TREE-TEST-0001")
		self.assertEqual(tree.name, "TREE-TEST-0001")

	def test_a_non_casting_issue_stamps_nothing(self):
		eir, _tree = self._issue(["MWO-A"], casting=False)
		self.assertIsNone(eir.employee_ir_operations[0].tree_number)

	def test_the_header_carries_the_new_tree(self):
		# An Issue builds exactly one tree, so the header can always be filled -- unlike a
		# Receive, which may draw from several and has to leave it blank.
		eir, tree = self._issue(["MWO-A", "MWO-B"])
		self.assertEqual(eir.tree_number, tree.name)

	def test_a_non_casting_issue_leaves_the_header_blank(self):
		eir, _tree = self._issue(["MWO-A"], casting=False)
		self.assertIsNone(eir.tree_number)

	def tearDown(self):
		return super().tearDown()


class TestUnlinkTreeOnIssueCancel(IntegrationTestCase):
	"""Cancelling a casting Issue force-deletes the tree, so every stamp must come off.

	A row left pointing at a deleted Tree Number is a dangling link -- the whole reason
	the clear is not optional. It is scoped to the tree being deleted: on a re-issue a row
	may already have been re-stamped onto a newer tree, and that one must survive.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	def _cancel(
		self,
		rows,
		tree_name="TREE-0001",
		casting=True,
		header_tree="TREE-0001",
		draft_index=None,
		answer=None,
	):
		"""rows: [(mwo, row_tree_number, live_mwo_tree_number)].

		``header_tree`` defaults to the tree being deleted because that is what
		``create_tree_on_issue`` would have stamped on the way out. ``draft_index`` is what
		the guard reports as the Employee IR Operation ``manufacturing_work_order`` index
		(``None``: not created yet); ``answer(query)`` returns rows for the faked SQL.
		"""
		from jewellery_erpnext.jewellery_erpnext.doc_events import (
			current_operation_guard,
		)

		eir = _EIRDoc(
			name="EIR-1",
			operation="Casting",
			tree_number=header_tree,
			employee_ir_operations=[
				_EIROpRow(manufacturing_work_order=mwo, tree_number=row_tree)
				for mwo, row_tree, _live in rows
			],
		)
		live = {mwo: live_tree for mwo, _row_tree, live_tree in rows}
		tree = SimpleNamespace(
			name=tree_name,
			status="Issued",
			material_details=[
				SimpleNamespace(receive_qty=0.0, loss_qty=0.0),
			],
		)

		def fake_get_value(doctype, name, field, *a, **k):
			if doctype == "Department Operation":
				return 1 if casting else 0
			if doctype == "Tree Number":
				return tree_name
			if doctype == "Manufacturing Work Order":
				return live.get(name)
			return None

		from jewellery_erpnext.jewellery_erpnext.doctype.tree_number.doc_events import (
			tree_stock_entry,
		)

		with (
			patch.object(
				tree_casting.frappe.db, "get_value", side_effect=fake_get_value
			),
			patch.object(tree_casting.frappe, "get_doc", return_value=tree),
			patch.object(tree_casting.frappe.db, "set_value"),
			# The draft scrub runs raw UPDATEs across other documents; capture them rather
			# than letting the suite touch real rows, and so TestScrubDraftTreeStamps below
			# can assert on what they said.
			patch.object(tree_casting.frappe.db, "sql") as sql,
			patch.object(tree_casting.frappe, "delete_doc") as delete_doc,
			patch.object(tree_stock_entry, "cancel_tree_stock_entries"),
			patch.object(
				current_operation_guard, "_draft_index_name", return_value=draft_index
			),
		):
			order = []

			def fake_sql(query, *a, **k):
				order.append("sql")
				return answer(query) if answer else None

			sql.side_effect = fake_sql
			delete_doc.side_effect = lambda *a, **k: order.append("delete_doc")
			tree_casting.unlink_tree_on_issue_cancel(eir)
			self.sql = sql
			self.delete_doc = delete_doc
			self.order = order

		return eir

	def test_the_row_stamp_is_cleared(self):
		eir = self._cancel([("MWO-A", "TREE-0001", "TREE-0001")])
		self.assertIsNone(eir.employee_ir_operations[0].tree_number)

	def test_every_row_is_cleared(self):
		eir = self._cancel(
			[
				("MWO-A", "TREE-0001", "TREE-0001"),
				("MWO-B", "TREE-0001", "TREE-0001"),
			]
		)
		for row in eir.employee_ir_operations:
			self.assertIsNone(row.tree_number)

	def test_a_row_re_stamped_onto_a_newer_tree_survives(self):
		# The work order was re-issued onto TREE-0002 before this cancel ran; clearing
		# it here would desync the live tree from its issue.
		eir = self._cancel([("MWO-A", "TREE-0002", "TREE-0002")])
		self.assertEqual(eir.employee_ir_operations[0].tree_number, "TREE-0002")

	def test_a_non_casting_cancel_touches_nothing(self):
		eir = self._cancel([("MWO-A", "TREE-0001", "TREE-0001")], casting=False)
		self.assertEqual(eir.employee_ir_operations[0].tree_number, "TREE-0001")
		self.assertEqual(eir.tree_number, "TREE-0001")

	def test_the_header_stamp_is_cleared(self):
		# The tree is force-deleted at the end of the cancel, so a header still pointing
		# at it would be a dangling link -- the same reason the row stamps come off.
		eir = self._cancel([("MWO-A", "TREE-0001", "TREE-0001")])
		self.assertIsNone(eir.tree_number)

	def test_a_header_re_stamped_onto_a_newer_tree_survives(self):
		# Scoped to the tree being deleted, exactly as the row clear is: a re-issue may
		# already have moved this EIR's header onto a tree that is still live.
		eir = self._cancel(
			[("MWO-A", "TREE-0002", "TREE-0002")], header_tree="TREE-0002"
		)
		self.assertEqual(eir.tree_number, "TREE-0002")

	def tearDown(self):
		return super().tearDown()


class TestReceiveStampsTreeOnEirHeader(IntegrationTestCase):
	"""``pin_tree_numbers_on_receive`` summarises the rows onto the header -- but only
	when they agree.

	One Link cannot hold two trees, and a receive legitimately spans several (the same
	reason ``_stamp_loss_tree`` leaves the combined loss Stock Entry unstamped in that
	case). Filling it with whichever tree sorted first would read as fact, so it stays
	blank and the per-row column remains the answer.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	def _receive(self, row_trees):
		"""Run pin_tree_numbers_on_receive over rows carrying `row_trees`.

		A row that already has a tree short-circuits the resolve loop. A row that does NOT
		falls through to ``_row_tree_and_item``, which loads the work order -- so the MWO
		fetch is faked here rather than assumed away, and answers with a work order that is
		on no tree either.
		"""
		eir = _EIRDoc(
			name="EIR-1",
			operation="Casting",
			employee_ir_operations=[
				_EIROpRow(manufacturing_work_order="MWO-%d" % i, tree_number=tree)
				for i, tree in enumerate(row_trees)
			],
		)
		with patch.object(
			tree_casting.frappe,
			"get_cached_doc",
			side_effect=lambda _dt, name: _MWODoc(name=name, tree_number=None),
		):
			tree_casting.pin_tree_numbers_on_receive(eir)
		return eir

	def test_one_tree_fills_the_header(self):
		eir = self._receive(["TREE-0001", "TREE-0001"])
		self.assertEqual(eir.tree_number, "TREE-0001")

	def test_several_trees_leave_the_header_blank(self):
		eir = self._receive(["TREE-0001", "TREE-0002"])
		self.assertIsNone(eir.tree_number)

	def test_the_rows_keep_their_trees_when_the_header_is_blank(self):
		# The header abstaining must not cost the per-row answer -- that column is the
		# whole fallback for a multi-tree receive.
		eir = self._receive(["TREE-0001", "TREE-0002"])
		self.assertEqual(
			[row.tree_number for row in eir.employee_ir_operations],
			["TREE-0001", "TREE-0002"],
		)

	def test_a_receive_on_no_tree_at_all_leaves_the_header_blank(self):
		eir = self._receive([None, None])
		self.assertIsNone(eir.tree_number)

	def tearDown(self):
		return super().tearDown()


def _mwo_doc(name, tree_number):
	"""Fake MWO for the receive-aggregation path (needs attribute access for _metal_item and
	.get('tree_number'))."""
	return _MWODoc(
		name=name,
		metal_type="Gold",
		metal_touch="18KT",
		metal_purity="75",
		metal_colour="Y",
		tree_number=tree_number,
	)


def _recv_eir(rows, typ="Receive", loss_rows=None, is_raw_material=1):
	"""Receive EIR. rows: [(mwo, received_gross_wt[, gross_wt])] — gross_wt defaults to received
	(exact fill / no gain); loss_rows: [(mwo, proportionally_loss)]."""

	def _op(r):
		name, recv = r[0], r[1]
		gross = r[2] if len(r) > 2 else recv
		return _EIROpRow(
			manufacturing_work_order=name, received_gross_wt=recv, gross_wt=gross
		)

	return SimpleNamespace(
		operation="Casting WO",
		type=typ,
		is_raw_material=is_raw_material,
		manually_book_loss_details=[
			SimpleNamespace(
				variant_of="M", manufacturing_work_order=m, proportionally_loss=n
			)
			for m, n in (loss_rows or [])
		],
		employee_loss_details=[],
		employee_ir_operations=[_op(r) for r in rows],
	)


def _ledger_tree(issue=0.0, receive=0.0, loss=0.0, item="M-G-18KT-75-Y"):
	"""Fake Tree Number carrying one material row, for the receive guard."""
	tree = SimpleNamespace(
		name="TREE-0001",
		status="Issued",
		flags=SimpleNamespace(),
		material_details=[
			SimpleNamespace(
				item_code=item,
				issue_qty=issue,
				receive_qty=receive,
				# Provenance split of receive_qty + the informational gross weight.
				wo_receive_qty=receive,
				manual_receive_qty=0.0,
				wo_received_gross_wt=0.0,
				loss_qty=loss,
				pending_qty=issue - receive - loss,
			)
		],
	)

	def _save(*a, **k):
		# Mirror TreeNumber.calculate_material_pending: manual_receive_qty is derived on
		# every save, never accumulated.
		for md in tree.material_details:
			md.manual_receive_qty = max(0.0, md.receive_qty - md.wo_receive_qty)

	tree.save = _save
	return tree


class TestValidateCastingReceive(IntegrationTestCase):
	"""validate_casting_receive guards a casting Receive EIR against the metal ISSUED onto its tree.

	Only the per-row gain (received_gross_wt - gross_wt) is drawn from the tree — that is exactly
	what the Main Slip injection mints out of the MSL warehouse the tree funds. A receive with no
	gain touches nothing. A gain needs both a Main Slip to source it physically and enough
	outstanding tree balance to back it."""

	ITEM = "M-G-18KT-75-Y"

	@classmethod
	def setUpClass(cls):
		pass

	def _run(self, eir, mwos=None, tree=None):
		mwos = mwos or {"MWO-A": _mwo_doc("MWO-A", "TREE-0001")}
		tree = tree if tree is not None else _ledger_tree(issue=100.0, item=self.ITEM)

		db = MagicMock()
		db.get_value.side_effect = lambda dt, *a, **k: (
			1 if dt == "Department Operation" else None
		)
		with (
			patch.object(tree_casting.frappe, "db", db),
			patch.object(
				tree_casting.frappe, "get_cached_doc", side_effect=lambda dt, n: mwos[n]
			),
			patch.object(tree_casting.frappe, "get_doc", return_value=tree),
			patch.object(tree_casting.frappe, "get_precision", return_value=3),
			patch.object(
				tree_casting, "get_item_from_attribute", return_value=self.ITEM
			),
		):
			tree_casting.validate_casting_receive(eir)

	def test_normal_receive_passes(self):
		# received (8) == gross (8) -> no gain, nothing drawn from the tree, no ledger read.
		self._run(_recv_eir([("MWO-A", 8.0, 8.0)]), tree=_ledger_tree(issue=0.0))

	def test_under_receipt_passes(self):
		# received 3 < gross 8 (rest is loss) -> no gain, tree untouched.
		self._run(_recv_eir([("MWO-A", 3.0, 8.0)]), tree=_ledger_tree(issue=0.0))

	def test_gain_draws_excess_from_tree(self):
		# received 10 > gross 8; the tree holds 100 outstanding -> the 2 fits, allowed.
		self._run(_recv_eir([("MWO-A", 10.0, 8.0)]))

	def test_gain_without_tree_issue_throws(self):
		# The headline rule: a 2g gain against a tree that was never issued has nothing behind it.
		with self.assertRaises(ValidationError):
			self._run(_recv_eir([("MWO-A", 10.0, 8.0)]), tree=_ledger_tree(issue=0.0))

	def test_gain_beyond_tree_pending_throws(self):
		# Gain 2.0 but only 1.5 outstanding on the tree -> block the whole receive.
		with self.assertRaises(ValidationError):
			self._run(_recv_eir([("MWO-A", 10.0, 8.0)]), tree=_ledger_tree(issue=1.5))

	def test_gain_without_main_slip_throws(self):
		# received 10 > gross 8 but no Main Slip to source the excess -> nothing can move.
		with self.assertRaises(ValidationError):
			self._run(_recv_eir([("MWO-A", 10.0, 8.0)], is_raw_material=0))

	def test_normal_receive_with_loss_passes(self):
		# recv 4 + loss 1 == gross 5. Booked metal loss never leaves the MSL pool, so it is not
		# a tree draw; the tree ledger stays out of it entirely.
		self._run(
			_recv_eir([("MWO-A", 4.0, 5.0)], loss_rows=[("MWO-A", 1.0)]),
			tree=_ledger_tree(issue=0.0),
		)

	def test_loss_over_book_is_not_a_tree_concern(self):
		# Over-booking loss is owned by validate_loss_qty / validate_loss_tables_required, which
		# cap total loss at (gross - received). The tree guard must not double-police it: with no
		# gain there is no tree draw, so this passes here.
		self._run(
			_recv_eir([("MWO-A", 4.0, 5.0)], loss_rows=[("MWO-A", 1.5)]),
			tree=_ledger_tree(issue=0.0),
		)

	def test_issue_type_is_ignored(self):
		# type != "Receive" -> early return, no guard even when grossly over.
		self._run(_recv_eir([("MWO-A", 99.0, 1.0)], typ="Issue"))

	def tearDown(self):
		return super().tearDown()


class TestUpdateTreeOnReceiveCancel(IntegrationTestCase):
	"""update_tree_on_receive(cancel=True) subtracts the same magnitude the forward pass added.

	The draw is computed at sign=+1 and the RESULT negated. Negating the inputs instead would push
	every gain through max(received - gross, 0) as a negative and silently reverse nothing, leaving
	the ledger inflated and the Issue EIR permanently uncancellable."""

	ITEM = "M-G-18KT-75-Y"

	@classmethod
	def setUpClass(cls):
		pass

	def _cancel(self, eir, tree, mwos=None):
		mwos = mwos or {"MWO-A": _mwo_doc("MWO-A", "TREE-0001")}
		db = MagicMock()
		db.get_value.side_effect = lambda dt, *a, **k: (
			1 if dt == "Department Operation" else None
		)
		with (
			patch.object(tree_casting.frappe, "db", db),
			patch.object(
				tree_casting.frappe, "get_cached_doc", side_effect=lambda dt, n: mwos[n]
			),
			patch.object(tree_casting.frappe, "get_doc", return_value=tree),
			patch.object(tree_casting.frappe, "get_precision", return_value=3),
			patch.object(
				tree_casting, "get_item_from_attribute", return_value=self.ITEM
			),
			# _credit_wo_received_gross reads child rows directly for any tree this
			# receive only REPORTS against (no draw); keep it off the real DB.
			patch.object(tree_casting.frappe, "get_all", return_value=[]),
		):
			tree_casting.update_tree_on_receive(eir, cancel=True)

	def test_cancel_reverses_the_gain(self):
		# Forward drew 2.0 (gross 8 -> received 10) against an issue of 5.
		tree = _ledger_tree(issue=5.0, receive=2.0, item=self.ITEM)
		self._cancel(_recv_eir([("MWO-A", 10.0, 8.0)]), tree)
		self.assertEqual(tree.material_details[0].receive_qty, 0.0)
		self.assertEqual(tree.material_details[0].issue_qty, 5.0)

	def test_cancel_without_guard(self):
		# Cancel is a credit, not a draw — the availability guard must never fire, even on a
		# tree with no issued balance at all.
		tree = _ledger_tree(issue=0.0, receive=2.0, item=self.ITEM)
		self._cancel(_recv_eir([("MWO-A", 10.0, 8.0)]), tree)
		self.assertEqual(tree.material_details[0].receive_qty, 0.0)

	def test_cancel_of_a_no_gain_receive_is_a_no_op(self):
		# received == gross drew nothing forward, so cancelling must take nothing back.
		tree = _ledger_tree(issue=5.0, receive=5.0, item=self.ITEM)
		self._cancel(_recv_eir([("MWO-A", 8.0, 8.0)]), tree)
		self.assertEqual(tree.material_details[0].receive_qty, 5.0)

	def test_cancel_never_drives_receive_negative(self):
		tree = _ledger_tree(issue=5.0, receive=1.0, item=self.ITEM)
		self._cancel(_recv_eir([("MWO-A", 10.0, 8.0)]), tree)
		self.assertGreaterEqual(tree.material_details[0].receive_qty, 0.0)

	def test_cancel_leaves_issue_and_loss_untouched(self):
		# The EIR path owns receive_qty only; issue_qty is button-owned and loss_qty belongs to
		# the tree's own Receive/Submit legs.
		tree = _ledger_tree(issue=5.0, receive=2.0, loss=0.5, item=self.ITEM)
		self._cancel(_recv_eir([("MWO-A", 10.0, 8.0)]), tree)
		self.assertEqual(tree.material_details[0].issue_qty, 5.0)
		self.assertEqual(tree.material_details[0].loss_qty, 0.5)

	def tearDown(self):
		return super().tearDown()


def _grp_mwo(name, group):
	"""Fake MWO for the casting-group path: carries only casting_group + name."""
	return _FakeMWO(name, casting_group=group)


def _grp_eir(work_orders, typ="Issue"):
	"""Issue EIR whose rows carry (manufacturing_work_order). work_orders: list of names."""
	return SimpleNamespace(
		operation="Casting WO",
		type=typ,
		department="Casting Dept",
		subcontracting="No",
		employee_ir_operations=[
			_EIROpRow(manufacturing_work_order=name) for name in work_orders
		],
	)


class TestValidateCastingGroupComplete(IntegrationTestCase):
	"""validate_casting_group_complete — no partial re-issue of a casting tree. The required set is
	EVERY member sharing the casting_group; a member still at casting is 'addable' (button), one
	that has advanced past casting is 'blocked' (must be reversed first). Grouping is via
	casting_group, so it holds even after the tree was cancelled/deleted (tree_number cleared).

	The rule is gated by MOP Settings.enforce_full_casting_tree_reissue, which ships OFF. Every
	enforcement test here forces it ON via _run(enforce=True) (the default) so they keep pinning
	the RULE; the gate itself is covered by the test_gate_* tests at the end of the class."""

	def _run(
		self, eir, present_mwos, required, eligible_mwos, casting=True, enforce=True
	):
		"""present_mwos: {name: _FakeMWO with casting_group}; required: full member name list;
		eligible_mwos: member names still issue-eligible (returned by eligible_casting_group_mops).

		``enforce`` drives the MOP Settings master switch
		(``enforce_full_casting_tree_reissue``). It defaults to True so the enforcement tests
		below keep asserting the RULE rather than the gate -- at the shipped default (OFF) the
		"no throw" ones would otherwise pass vacuously. Returns the get_single_value mock so the
		gate tests can assert whether, and with what, the switch was read.
		"""

		def fake_get_value(doctype, name, field, *a, **k):
			if doctype == "Department Operation":
				return 1 if casting else 0
			return None

		def fake_get_all(doctype, filters=None, *a, **k):
			return list(required)  # the "Manufacturing Work Order" casting_group query

		def fake_eligible(department, subcontracting, groups):
			return [
				{"manufacturing_work_order": m, "manufacturing_operation": f"MOP-{m}"}
				for m in eligible_mwos
			]

		# frappe.db is a LocalProxy, so an auto-created patch would mint an AsyncMock whose
		# truthy coroutine return would pin the gate ON in every test. Inject a real MagicMock.
		single = MagicMock(return_value=1 if enforce else 0)

		with (
			patch.object(tree_casting.frappe.db, "get_single_value", single),
			patch.object(
				tree_casting.frappe.db, "get_value", side_effect=fake_get_value
			),
			patch.object(
				tree_casting.frappe,
				"get_cached_doc",
				side_effect=lambda dt, n: present_mwos[n],
			),
			patch.object(tree_casting.frappe, "get_all", side_effect=fake_get_all),
			patch.object(
				tree_casting, "eligible_casting_group_mops", side_effect=fake_eligible
			),
		):
			tree_casting.validate_casting_group_complete(eir)

		return single

	def test_first_issue_no_group_skips(self):
		# No casting_group yet (stamped on submit) -> nothing to complete even if siblings exist.
		self._run(
			_grp_eir(["MWO-A"]),
			{"MWO-A": _grp_mwo("MWO-A", None)},
			required=["MWO-A", "MWO-B"],
			eligible_mwos=["MWO-A", "MWO-B"],
		)  # no throw

	def test_reissue_full_set_passes(self):
		self._run(
			_grp_eir(["MWO-A", "MWO-B"]),
			{"MWO-A": _grp_mwo("MWO-A", "G"), "MWO-B": _grp_mwo("MWO-B", "G")},
			required=["MWO-A", "MWO-B"],
			eligible_mwos=["MWO-A", "MWO-B"],
		)  # no throw

	def test_reissue_partial_set_throws_naming_missing(self):
		with self.assertRaises(ValidationError) as cm:
			self._run(
				_grp_eir(["MWO-A"]),
				{"MWO-A": _grp_mwo("MWO-A", "G")},
				required=["MWO-A", "MWO-B"],
				eligible_mwos=["MWO-A", "MWO-B"],  # B still at casting -> addable
			)
		self.assertIn("MWO-B", str(cm.exception))

	def test_advanced_sibling_blocks_with_reverse_message(self):
		# B is a member but no longer issue-eligible (advanced past casting): re-issue is blocked
		# and the message tells the operator to reverse it back first.
		with self.assertRaises(ValidationError) as cm:
			self._run(
				_grp_eir(["MWO-A"]),
				{"MWO-A": _grp_mwo("MWO-A", "G")},
				required=["MWO-A", "MWO-B"],
				eligible_mwos=["MWO-A"],  # B NOT eligible -> blocked
			)
		msg = str(cm.exception)
		self.assertIn("MWO-B", msg)
		self.assertIn("reverse", msg.lower())

	def test_group_retained_after_cancel_still_enforced(self):
		# tree_number is None here (tree was cancelled/deleted); grouping survives via casting_group.
		with self.assertRaises(ValidationError):
			self._run(
				_grp_eir(["MWO-A"]),
				{"MWO-A": _grp_mwo("MWO-A", "G")},
				required=["MWO-A", "MWO-B", "MWO-C"],
				eligible_mwos=["MWO-B", "MWO-C"],
			)

	def test_mixed_group_plus_new_mwo_throws(self):
		# A belongs to group G; N is brand-new (no group). N adds no group and does not satisfy G.
		with self.assertRaises(ValidationError) as cm:
			self._run(
				_grp_eir(["MWO-A", "MWO-N"]),
				{"MWO-A": _grp_mwo("MWO-A", "G"), "MWO-N": _grp_mwo("MWO-N", None)},
				required=["MWO-A", "MWO-B"],
				eligible_mwos=["MWO-A", "MWO-B"],
			)
		self.assertIn("MWO-B", str(cm.exception))

	def test_receive_type_skips(self):
		self._run(
			_grp_eir(["MWO-A"], typ="Receive"),
			{"MWO-A": _grp_mwo("MWO-A", "G")},
			required=["MWO-A", "MWO-B"],
			eligible_mwos=["MWO-A", "MWO-B"],
		)  # no throw

	def test_non_casting_eir_skips(self):
		self._run(
			_grp_eir(["MWO-A"]),
			{"MWO-A": _grp_mwo("MWO-A", "G")},
			required=["MWO-A", "MWO-B"],
			eligible_mwos=["MWO-A", "MWO-B"],
			casting=False,  # Department Operation.tree_no_reqd = 0
		)  # no throw

	def test_group_key_falls_back_to_tree_number(self):
		# Defense-in-depth: a tree'd MWO that lacks a casting_group must still be enforced via its
		# tree_number (the group key falls back), so a partial re-issue is still caught now that
		# validate_casting_tree no longer blocks in validate().
		with self.assertRaises(ValidationError) as cm:
			self._run(
				_grp_eir(["MWO-A"]),
				{"MWO-A": _FakeMWO("MWO-A", casting_group=None, tree_number="G")},
				required=["MWO-A", "MWO-B"],
				eligible_mwos=["MWO-A", "MWO-B"],
			)
		self.assertIn("MWO-B", str(cm.exception))

	# ------------------------------------------------------------------
	# MOP Settings gate: enforce_full_casting_tree_reissue (default OFF).
	# Every test above forces it ON; these prove the switch works both ways.
	# ------------------------------------------------------------------

	def test_gate_off_allows_partial_reissue(self):
		# THE REGRESSION TEST. Byte-identical inputs to
		# test_reissue_partial_set_throws_naming_missing, opposite outcome -- driven only by
		# the setting. OFF is the shipped default, so out of the box a partial re-issue submits.
		self._run(
			_grp_eir(["MWO-A"]),
			{"MWO-A": _grp_mwo("MWO-A", "G")},
			required=["MWO-A", "MWO-B"],
			eligible_mwos=["MWO-A", "MWO-B"],
			enforce=False,
		)  # no throw

	def test_gate_off_allows_partial_reissue_with_advanced_sibling(self):
		# The "blocked" branch (sibling already past casting, normally "reverse these back
		# first") is gated too: OFF means the whole rule is off, not just the addable half.
		self._run(
			_grp_eir(["MWO-A"]),
			{"MWO-A": _grp_mwo("MWO-A", "G")},
			required=["MWO-A", "MWO-B"],
			eligible_mwos=["MWO-A"],  # B not eligible -> would be "blocked" when ON
			enforce=False,
		)  # no throw

	def test_gate_off_allows_partial_reissue_via_tree_number_fallback(self):
		# The defence-in-depth tree_number group key is gated as well -- no leak through it.
		self._run(
			_grp_eir(["MWO-A"]),
			{"MWO-A": _FakeMWO("MWO-A", casting_group=None, tree_number="G")},
			required=["MWO-A", "MWO-B"],
			eligible_mwos=["MWO-A", "MWO-B"],
			enforce=False,
		)  # no throw

	def test_gate_on_preserves_message_and_title(self):
		# Switch ON -> today's error surface unchanged. Assertions stay tag-free: msgprint
		# strips HTML when stdin is a tty (interactive bench) but keeps it in CI, so only
		# markup-free substrings are stable across both.
		with self.assertRaises(ValidationError) as cm:
			self._run(
				_grp_eir(["MWO-A"]),
				{"MWO-A": _grp_mwo("MWO-A", "G")},
				required=["MWO-A", "MWO-B"],
				eligible_mwos=["MWO-A", "MWO-B"],
				enforce=True,
			)
		msg = str(cm.exception)
		self.assertIn("must be re-issued in full", msg)
		self.assertIn("Load Full Casting Tree", msg)
		self.assertIn("MWO-B", msg)

	def test_gate_on_full_group_reissue_still_passes(self):
		# Unchanged happy path under the switch: whole group present -> no throw.
		self._run(
			_grp_eir(["MWO-A", "MWO-B"]),
			{"MWO-A": _grp_mwo("MWO-A", "G"), "MWO-B": _grp_mwo("MWO-B", "G")},
			required=["MWO-A", "MWO-B"],
			eligible_mwos=["MWO-A", "MWO-B"],
			enforce=True,
		)  # no throw

	def test_gate_reads_the_mop_settings_switch(self):
		# Pins the wiring: exact Single + exact fieldname, read once. A typo in either makes
		# frappe.db.get_single_value throw "Field ... does not exist" in PRODUCTION, because it
		# resolves the df from meta before returning (frappe/database/database.py:914-920).
		single = self._run(
			_grp_eir(["MWO-A"]),
			{"MWO-A": _grp_mwo("MWO-A", "G")},
			required=["MWO-A", "MWO-B"],
			eligible_mwos=["MWO-A", "MWO-B"],
			enforce=False,
		)
		single.assert_called_once_with(
			"MOP Settings", "enforce_full_casting_tree_reissue"
		)

	def test_gate_not_consulted_for_non_casting_eir(self):
		# EmployeeIR.before_submit runs this for EVERY Issue EIR, not just casting ones
		# (employee_ir.py:100-102). The switch must therefore be read only AFTER the
		# type/casting guard, so a site running this code before `bench migrate` installs the
		# field cannot break every Issue submit with "Field ... does not exist".
		single = self._run(
			_grp_eir(["MWO-A"]),
			{"MWO-A": _grp_mwo("MWO-A", "G")},
			required=["MWO-A", "MWO-B"],
			eligible_mwos=["MWO-A", "MWO-B"],
			casting=False,
			enforce=False,
		)  # no throw
		single.assert_not_called()

	def test_gate_not_consulted_for_receive_type(self):
		single = self._run(
			_grp_eir(["MWO-A"], typ="Receive"),
			{"MWO-A": _grp_mwo("MWO-A", "G")},
			required=["MWO-A", "MWO-B"],
			eligible_mwos=["MWO-A", "MWO-B"],
			enforce=False,
		)  # no throw
		single.assert_not_called()

	def tearDown(self):
		return super().tearDown()


class TestCastingGroupStamp(IntegrationTestCase):
	"""create_tree_on_issue stamps ONE coalesced casting_group on every row: the fresh tree's name
	on a first issue, or an existing group carried forward on a re-issue (never split)."""

	def _stamp(self, mwos):
		"""Run create_tree_on_issue over `mwos` (dict name->_MWODoc); return {name: updates_dict}."""
		fake_tree = _FakeTreeDoc()  # .name == "TREE-TEST-0001"
		eir = _EIRDoc(
			name="EIR-1",
			company="C",
			manufacturer="M",
			department="Waxing",
			operation="Casting",
			employee="E",
			employee_ir_operations=[
				_EIROpRow(manufacturing_work_order=n) for n in mwos
			],
		)

		def fake_get_value(doctype, name, field, *a, **k):
			return 1 if doctype == "Department Operation" else None

		with (
			patch.object(
				tree_casting.frappe.db, "get_value", side_effect=fake_get_value
			),
			patch.object(
				tree_casting.frappe, "get_cached_doc", side_effect=lambda dt, n: mwos[n]
			),
			patch.object(tree_casting.frappe, "new_doc", return_value=fake_tree),
			patch.object(
				tree_casting, "get_item_from_attribute", return_value="M-ITEM"
			),
			patch.object(tree_casting.frappe.db, "set_value") as set_value,
		):
			tree_casting.create_tree_on_issue(eir)

		return {c.args[1]: c.args[2] for c in set_value.call_args_list}, fake_tree.name

	def _mwo(self, name, group):
		return _MWODoc(
			name=name,
			metal_type="Gold",
			metal_touch="18KT",
			metal_purity="75",
			metal_colour="Y",
			metal_weight=1.0,
			gross_wt=0.0,
			casting_group=group,
		)

	def test_first_issue_stamps_tree_name(self):
		updates, tree_name = self._stamp(
			{"MWO-A": self._mwo("MWO-A", None), "MWO-B": self._mwo("MWO-B", None)}
		)
		for name in ("MWO-A", "MWO-B"):
			self.assertEqual(updates[name]["tree_number"], tree_name)
			self.assertEqual(updates[name]["casting_group"], tree_name)

	def test_reissue_keeps_existing_group(self):
		updates, tree_name = self._stamp(
			{"MWO-A": self._mwo("MWO-A", "G-OLD"), "MWO-B": self._mwo("MWO-B", None)}
		)
		# A already on the group -> casting_group not re-written; B pulled onto the SAME group,
		# never the new tree name.
		self.assertNotIn("casting_group", updates["MWO-A"])
		self.assertEqual(updates["MWO-B"]["casting_group"], "G-OLD")
		self.assertNotEqual(updates["MWO-B"]["casting_group"], tree_name)

	def test_coalesces_two_prior_groups(self):
		updates, _ = self._stamp(
			{"MWO-A": self._mwo("MWO-A", "G1"), "MWO-B": self._mwo("MWO-B", "G2")}
		)
		# First-found group wins; the physically single tree ends up on ONE id.
		self.assertNotIn("casting_group", updates["MWO-A"])  # already G1
		self.assertEqual(updates["MWO-B"]["casting_group"], "G1")

	def tearDown(self):
		return super().tearDown()


class TestGetCastingGroupOperations(IntegrationTestCase):
	"""The 'Load Full Casting Tree' whitelist returns exactly the still-at-casting siblings not yet
	present — so one click satisfies the submit-time completeness check."""

	def _call(self, present, mop_to_mwo, groups, eligible):
		from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir import employee_ir

		def fake_get_all(doctype, filters=None, *a, **k):
			if doctype == "Manufacturing Operation":
				return [mop_to_mwo[m] for m in filters["name"][1]]
			if doctype == "Manufacturing Work Order":
				return list(groups)
			return []

		def fake_eligible(department, subcontracting, grps):
			return eligible

		with (
			patch.object(employee_ir.frappe, "get_all", side_effect=fake_get_all),
			patch.object(
				tree_casting, "eligible_casting_group_mops", side_effect=fake_eligible
			),
		):
			return employee_ir.get_casting_group_operations(
				"Casting Dept", "No", present
			)

	def test_returns_missing_siblings(self):
		out = self._call(
			present=["MOP-A"],
			mop_to_mwo={"MOP-A": "MWO-A"},
			groups=["G"],
			eligible=[
				{
					"manufacturing_operation": "MOP-A",
					"manufacturing_work_order": "MWO-A",
				},
				{
					"manufacturing_operation": "MOP-B",
					"manufacturing_work_order": "MWO-B",
				},
			],
		)
		self.assertEqual([r["manufacturing_operation"] for r in out], ["MOP-B"])

	def test_returns_empty_when_full(self):
		out = self._call(
			present=["MOP-A", "MOP-B"],
			mop_to_mwo={"MOP-A": "MWO-A", "MOP-B": "MWO-B"},
			groups=["G"],
			eligible=[
				{
					"manufacturing_operation": "MOP-A",
					"manufacturing_work_order": "MWO-A",
				},
				{
					"manufacturing_operation": "MOP-B",
					"manufacturing_work_order": "MWO-B",
				},
			],
		)
		self.assertEqual(out, [])

	def test_empty_present_returns_empty(self):
		self.assertEqual(
			self._call(present=[], mop_to_mwo={}, groups=[], eligible=[]), []
		)

	def tearDown(self):
		return super().tearDown()


class _FakeSE:
	"""Captures the Stock Entry the helper builds without touching the DB."""

	def __init__(self, index=0):
		self.items = []
		self.name = None
		self.flags = SimpleNamespace()
		self.submitted = False
		self._index = index

	def append(self, _table, row):
		child = SimpleNamespace(**row)
		self.items.append(child)
		return child

	def get(self, key, default=None):
		return getattr(self, key, default)

	def insert(self, *a, **k):
		self.name = f"SE-TREE-TEST-{self._index:04d}"

	def submit(self, *a, **k):
		self.submitted = True


class _RunResult(list):
	"""The list of FakeSEs a helper created (in build order), plus ``.value`` = its return."""

	value = None


def _new_tree(employee_ir=None, material_details=None):
	"""A real (un-inserted) Tree Number doc with .save stubbed out."""
	tree = frappe.new_doc("Tree Number")
	tree.company = "_Test Company"
	tree.department = "_Test Dept"
	tree.employee = "_Test Emp"
	if employee_ir:
		tree.employee_ir = employee_ir
	for md in material_details or []:
		tree.append("material_details", md)
	tree.save = MagicMock()
	return tree


def _run(
	fn,
	*args,
	source_wh="SRC-MFG",
	msl_wh="EMP-MSL",
	rm_wh="DEPT-RM",
	scrap_wh="DEPT-SCRAP",
	loss_item="GOLD-18KT-ML",
	owed=None,
	ownership=None,
	fallback=None,
):
	"""Call an op helper with persistence + warehouse/loss-item resolution mocked.

	Returns a _RunResult (list of every FakeSE created, in build order — receive posts the
	received transfer first, then the loss Repack); ``.value`` holds the helper's return.

	``owed`` stubs the tree's owed-batch pool (``_tree_owed_batches``) — a ``[(batch_no, qty)]``
	list, or a ``{item_code: [(batch_no, qty)]}`` dict for multi-item trees. It defaults to a
	single unbounded batch per item so shape-focused tests need not model batch provenance;
	``TestTreeOwedBatches`` / ``TestReceiveBatchParity`` cover that layer directly.
	``ownership`` stubs ``_batch_ownership`` (``{batch_no: (inventory_type, customer)}``).
	``fallback`` stubs the same-ownership-tier substitute pool (``_tree_fallback_batches``), in the
	same shape as ``owed``. It defaults to EMPTY, not to an unbounded batch: a test that does not
	opt in gets the strict pre-fallback behaviour, and no test reaches the database for it.
	"""
	fakes = _RunResult()

	def _mint(*_a, **_k):
		fake = _FakeSE(index=len(fakes))
		fakes.append(fake)
		return fake

	def _owed(_se, _tree, item_code, _msl_wh):
		if owed is None:
			return [(f"{item_code}-BATCH", 1e9)]
		if isinstance(owed, dict):
			return list(owed.get(item_code, []))
		return list(owed)

	def _fallback(_se, _tree, item_code, _msl_wh, offered=None, limit=None):
		if fallback is None:
			return []
		rows = (
			list(fallback.get(item_code, []))
			if isinstance(fallback, dict)
			else list(fallback)
		)
		# Mirror the real helper: SUBTRACT what the own pool already offers (never skip the
		# batch outright), and stop at `limit`.
		out = []
		remaining = float(limit) if limit is not None else float("inf")
		for batch_no, avail in rows:
			if remaining <= 0:
				break
			free = float(avail) - float((offered or {}).get(batch_no, 0))
			if free <= 0:
				continue
			take = min(free, remaining)
			out.append((batch_no, take))
			remaining -= take
		return out

	def _priority(batch_nos, with_no_wastage=False):
		# Same `ownership` stub the legacy _batch_ownership patch below uses, in the
		# richer shape ownership_priority.batch_priority_map returns. Keeping one
		# source means a test that declares ownership drives BOTH the receive-leg
		# ranking and the row stamping.
		out = {}
		for b in batch_nos or []:
			inv, cust = (ownership or {}).get(b, (None, None))
			out[b] = frappe._dict(
				inventory_type=inv, customer=cust, creation="", no_wastage=False
			)
		return out

	with (
		patch.object(tse.frappe, "new_doc", side_effect=_mint),
		patch.object(tse.frappe, "has_permission", return_value=True),
		patch.object(tse.frappe, "get_precision", return_value=3),
		patch.object(tse, "_apply_fifo_batches_to_stock_entry"),
		patch.object(tse, "preallocate_series_for_docs"),
		patch.object(tse, "lock_bins"),
		# Month-start close is exercised by its own suite; here it must not reach
		# the database.
		patch.object(tse, "validate_no_prior_period_pending"),
		patch.object(tse, "batch_priority_map", side_effect=_priority),
		patch.object(tse, "_tree_owed_batches", side_effect=_owed),
		patch.object(tse, "_tree_fallback_batches", side_effect=_fallback),
		patch.object(tse, "_batch_ownership", return_value=ownership or {}),
		patch.object(tse, "_resolve_source_warehouse", return_value=source_wh),
		patch.object(tse, "_resolve_msl_warehouse", return_value=msl_wh),
		patch.object(tse, "_get_department_rm_warehouse", return_value=rm_wh),
		patch.object(tse, "_resolve_scrap_warehouse", return_value=scrap_wh),
		patch.object(tse, "_resolve_tree_loss_item", return_value=loss_item),
	):
		fakes.value = fn(*args)
	return fakes


# ---------------------------------------------------------------------------
# Issue Material
# ---------------------------------------------------------------------------
class TestIssueMaterial(IntegrationTestCase):
	def test_issue_builds_material_transfer_source_to_msl(self):
		tree = _new_tree()
		fake = _run(tse.issue_material, tree, "GOLD-18KT", 5.0)[0]

		# Plain Material Transfer (NOT WORK ORDER) => ledger-invisible, no reservation.
		self.assertEqual(fake.stock_entry_type, "Material Transfer")
		self.assertEqual(fake.auto_created, 1)
		self.assertEqual(fake.custom_tree_number, tree.name)
		self.assertTrue(fake.submitted)
		self.assertEqual(len(fake.items), 1)
		self.assertEqual(fake.items[0].s_warehouse, "SRC-MFG")
		self.assertEqual(fake.items[0].t_warehouse, "EMP-MSL")
		self.assertEqual(fake.items[0].qty, 5.0)

	def test_issue_updates_ledger_and_status(self):
		tree = _new_tree()
		_run(tse.issue_material, tree, "GOLD-18KT", 5.0)

		self.assertEqual(len(tree.material_details), 1)
		md = tree.material_details[0]
		self.assertEqual(md.item_code, "GOLD-18KT")
		self.assertEqual(md.issue_qty, 5.0)
		self.assertEqual(md.pending_qty, 5.0)
		self.assertEqual(tree.status, "Issued")
		tree.save.assert_called_once()

	def test_issue_accumulates_same_item(self):
		tree = _new_tree()
		_run(tse.issue_material, tree, "GOLD-18KT", 5.0)
		_run(tse.issue_material, tree, "GOLD-18KT", 3.0)
		self.assertEqual(len(tree.material_details), 1)
		self.assertEqual(tree.material_details[0].issue_qty, 8.0)
		self.assertEqual(tree.material_details[0].pending_qty, 8.0)

	def test_issue_zero_qty_throws(self):
		tree = _new_tree()
		with self.assertRaises(ValidationError):
			_run(tse.issue_material, tree, "GOLD-18KT", 0)

	def test_issue_no_item_throws(self):
		tree = _new_tree()
		with self.assertRaises(ValidationError):
			_run(tse.issue_material, tree, "", 5.0)


class TestIssueMaterialSameMetal(IntegrationTestCase):
	"""Only metal of the tree's own type / touch / purity may be issued onto it.

	One crucible melts one alloy. Colour is NOT checked: a multicolour tree legitimately holds one
	ledger row per colour (live tree GEPL-TR-26-00109 carries both -Y and -P), and a Tree Number
	only has room for a single metal_colour."""

	@classmethod
	def setUpClass(cls):
		pass

	def _tree(self, touch="18KT", purity="75.4"):
		tree = _new_tree()
		tree.metal_type = "Gold"
		tree.metal_touch = touch
		tree.metal_purity = purity
		tree.metal_colour = "Yellow"
		return tree

	def _issue(self, tree, item_code, attrs, qty=5.0):
		"""Run issue_material with the item's attribute lookup stubbed."""
		with patch.object(
			tse.tree_balance, "item_metal_attributes", return_value={item_code: attrs}
		):
			return _run(tse.issue_material, tree, item_code, qty)

	GOLD_18KT = {"Metal Type": "Gold", "Metal Touch": "18KT", "Metal Purity": "75.4"}

	def test_matching_metal_issues(self):
		tree = self._tree()
		self._issue(tree, "M-G-18KT-75.4-Y", self.GOLD_18KT)
		self.assertEqual(tree.material_details[0].issue_qty, 5.0)

	def test_different_colour_is_allowed(self):
		# Same alloy, other colour -> fine. This is the multicolour tree case.
		tree = self._tree()
		attrs = dict(self.GOLD_18KT)
		self._issue(tree, "M-G-18KT-75.4-P", attrs)
		self.assertEqual(tree.material_details[0].item_code, "M-G-18KT-75.4-P")

	def test_wrong_touch_throws(self):
		tree = self._tree()
		attrs = {"Metal Type": "Gold", "Metal Touch": "22KT", "Metal Purity": "75.4"}
		with self.assertRaises(ValidationError):
			self._issue(tree, "M-G-22KT-91.9-Y", attrs)

	def test_wrong_purity_throws(self):
		tree = self._tree()
		attrs = {"Metal Type": "Gold", "Metal Touch": "18KT", "Metal Purity": "91.9"}
		with self.assertRaises(ValidationError):
			self._issue(tree, "M-G-18KT-91.9-Y", attrs)

	def test_wrong_type_throws(self):
		tree = self._tree()
		attrs = {"Metal Type": "Silver", "Metal Touch": "18KT", "Metal Purity": "75.4"}
		with self.assertRaises(ValidationError):
			self._issue(tree, "M-S-18KT-75.4-Y", attrs)

	def test_item_without_attributes_throws(self):
		# The master alloys (M-AL, M-Alloy 381, ...) declare only Metal Type. They belong in the
		# melt, not on a tree, and cannot be shown to match -- so they are rejected.
		tree = self._tree()
		with self.assertRaises(ValidationError):
			self._issue(tree, "M-AL", {"Metal Type": "Gold"})

	def test_purity_is_compared_as_a_string(self):
		# "75.40" is a different Attribute Value from "75.4"; coercing to float would accept a
		# purity the rest of the app (BOM, variant resolution) treats as distinct.
		tree = self._tree(purity="75.4")
		attrs = {"Metal Type": "Gold", "Metal Touch": "18KT", "Metal Purity": "75.40"}
		with self.assertRaises(ValidationError):
			self._issue(tree, "M-G-18KT-75.40-Y", attrs)

	def test_tree_without_metal_is_unconstrained(self):
		# Bare trees created by Main Slip carry no metal at all (377 of them live). They must stay
		# issuable -- there is nothing to match against.
		tree = _new_tree()
		self.assertEqual(tree_balance.tree_metal_attributes(tree), {})
		_run(tse.issue_material, tree, "ANYTHING", 5.0)
		self.assertEqual(tree.material_details[0].issue_qty, 5.0)

	def test_message_names_both_sides(self):
		tree = self._tree()
		attrs = {"Metal Type": "Gold", "Metal Touch": "22KT", "Metal Purity": "75.4"}
		with self.assertRaises(ValidationError) as ctx:
			self._issue(tree, "M-G-22KT-91.9-Y", attrs)
		msg = str(ctx.exception)
		for token in ("M-G-22KT-91.9-Y", "22KT", "18KT", "Metal Touch"):
			self.assertIn(token, msg)

	def tearDown(self):
		return super().tearDown()


# ---------------------------------------------------------------------------
# Receive Material
# ---------------------------------------------------------------------------
class TestReceiveMaterial(IntegrationTestCase):
	def _issued_tree(self, issue=10.0):
		return _new_tree(
			material_details=[
				{
					"item_code": "GOLD-18KT",
					"issue_qty": issue,
					"receive_qty": 0,
					"loss_qty": 0,
					"pending_qty": issue,
				}
			]
		)

	def test_receive_builds_transfer_and_loss_repack(self):
		tree = self._issued_tree()
		fakes = _run(
			tse.receive_material,
			tree,
			[{"item_code": "GOLD-18KT", "receive_qty": 6.0, "loss_qty": 1.0}],
		)
		# Two SEs: [0] received transfer, [1] loss Repack. Return value lists both names.
		self.assertEqual(len(fakes), 2)
		se_recv, se_loss = fakes
		self.assertEqual(fakes.value, [se_recv.name, se_loss.name])

		# Received leg: plain Material Transfer (standalone), MSL -> Dept RM, same metal item.
		self.assertEqual(se_recv.stock_entry_type, "Material Transfer")
		self.assertEqual(len(se_recv.items), 1)
		received = se_recv.items[0]
		self.assertEqual(received.item_code, "GOLD-18KT")
		self.assertEqual(
			(received.s_warehouse, received.t_warehouse), ("EMP-MSL", "DEPT-RM")
		)
		self.assertEqual(received.qty, 6.0)

		# Loss leg: Process Loss Repack — consume metal @ MSL, produce ML variant @ Scrap.
		self.assertEqual(se_loss.stock_entry_type, "Process Loss")
		self.assertEqual(se_loss.purpose, "Repack")
		self.assertEqual(se_loss.auto_created, 1)
		self.assertEqual(se_loss.custom_tree_number, tree.name)
		self.assertEqual(len(se_loss.items), 2)
		consume, produce = se_loss.items
		self.assertEqual(consume.item_code, "GOLD-18KT")
		self.assertEqual((consume.s_warehouse, consume.t_warehouse), ("EMP-MSL", None))
		self.assertEqual(consume.qty, 1.0)
		# Produce row is the resolved ML loss variant, written off into Scrap.
		self.assertEqual(produce.item_code, "GOLD-18KT-ML")
		self.assertEqual(
			(produce.s_warehouse, produce.t_warehouse), (None, "DEPT-SCRAP")
		)
		self.assertEqual(produce.qty, 1.0)
		self.assertEqual(produce.is_finished_item, 1)
		self.assertEqual(produce.set_basic_rate_manually, 1)
		# basic_rate is deliberately NOT set by the builder: CustomStockEntry.set_basic_rate
		# assigns it from the consumed rows once ERPNext has resolved their outgoing rates
		# (customization/utils/loss_valuation) -- see test_process_loss_valuation.py.
		self.assertFalse(getattr(produce, "basic_rate", None))

	def test_receive_partial_then_full_status(self):
		tree = self._issued_tree(10.0)
		_run(
			tse.receive_material,
			tree,
			[{"item_code": "GOLD-18KT", "receive_qty": 6.0, "loss_qty": 1.0}],
		)
		md = tree.material_details[0]
		self.assertEqual(md.receive_qty, 6.0)
		self.assertEqual(md.loss_qty, 1.0)
		self.assertEqual(md.pending_qty, 3.0)
		self.assertEqual(tree.status, "Partially Received")

		# Clear the remaining 3 -> Received.
		_run(
			tse.receive_material,
			tree,
			[{"item_code": "GOLD-18KT", "receive_qty": 3.0, "loss_qty": 0.0}],
		)
		self.assertEqual(tree.material_details[0].pending_qty, 0.0)
		self.assertEqual(tree.status, "Received")

	def test_receive_only_loss_leg_when_no_receive(self):
		tree = self._issued_tree(4.0)
		fakes = _run(
			tse.receive_material,
			tree,
			[{"item_code": "GOLD-18KT", "receive_qty": 0, "loss_qty": 4.0}],
		)
		# Loss-only receive: a single Process Loss Repack SE (no transfer leg).
		self.assertEqual(len(fakes), 1)
		se_loss = fakes[0]
		self.assertEqual(se_loss.stock_entry_type, "Process Loss")
		self.assertEqual(se_loss.purpose, "Repack")
		consume, produce = se_loss.items
		self.assertEqual((consume.s_warehouse, consume.t_warehouse), ("EMP-MSL", None))
		self.assertEqual(produce.item_code, "GOLD-18KT-ML")
		self.assertEqual(
			(produce.s_warehouse, produce.t_warehouse), (None, "DEPT-SCRAP")
		)
		self.assertEqual(tree.material_details[0].pending_qty, 0.0)
		self.assertEqual(tree.status, "Received")

	def test_receive_over_pending_throws(self):
		tree = self._issued_tree(10.0)
		with self.assertRaises(ValidationError):
			_run(
				tse.receive_material,
				tree,
				[{"item_code": "GOLD-18KT", "receive_qty": 9.0, "loss_qty": 2.0}],
			)

	def test_receive_unknown_item_throws(self):
		tree = self._issued_tree(10.0)
		with self.assertRaises(ValidationError):
			_run(
				tse.receive_material,
				tree,
				[{"item_code": "SILVER-925", "receive_qty": 1.0, "loss_qty": 0}],
			)

	def test_receive_nothing_throws(self):
		tree = self._issued_tree(10.0)
		with self.assertRaises(ValidationError):
			_run(
				tse.receive_material,
				tree,
				[{"item_code": "GOLD-18KT", "receive_qty": 0, "loss_qty": 0}],
			)


# ---------------------------------------------------------------------------
# Casting (employee_ir-seeded) tree buttons + resolvers
# ---------------------------------------------------------------------------
class TestCastingTreeButtons(IntegrationTestCase):
	"""Casting trees: Issue posts a `Material Transfer` SE and owns issue_qty; the
	Employee IR Receive books the cast output, and the Receive button returns the post-cast
	leftover (bounded by the pending cap, so it can never re-receive the EIR-booked qty)."""

	def test_casting_issue_posts_material_transfer_se(self):
		tree = _new_tree(employee_ir="EIR-CASTING-0001")
		fake = _run(tse.issue_material, tree, "GOLD-18KT", 5.0)[0]
		# Casting Issue posts a plain Material Transfer (ledger-invisible).
		self.assertEqual(fake.stock_entry_type, "Material Transfer")
		self.assertTrue(fake.submitted)
		self.assertEqual(fake.items[0].s_warehouse, "SRC-MFG")
		self.assertEqual(fake.items[0].t_warehouse, "EMP-MSL")
		self.assertEqual(tree.material_details[0].issue_qty, 5.0)

	def test_standalone_issue_stays_plain_material_transfer(self):
		tree = _new_tree()  # standalone (employee_ir empty)
		fake = _run(tse.issue_material, tree, "GOLD-18KT", 5.0)[0]
		self.assertEqual(fake.stock_entry_type, "Material Transfer")

	def _casting_tree(self, issue=3.0, receive=2.0, loss=0.0):
		# A casting tree whose Employee IR Receive has already booked `receive` (the cast output),
		# leaving `issue - receive - loss` as the returnable leftover still sitting in MSL.
		return _new_tree(
			employee_ir="EIR-CASTING-0001",
			material_details=[
				{
					"item_code": "GOLD-18KT",
					"issue_qty": issue,
					"receive_qty": receive,
					"loss_qty": loss,
					"pending_qty": issue - receive - loss,
				}
			],
		)

	def test_casting_receive_no_longer_throws(self):
		# Casting trees return the post-cast leftover via the tree button as a Material Transfer.
		tree = self._casting_tree(issue=3.0, receive=2.0)  # EIR booked 2 -> pending 1
		fake = _run(
			tse.receive_material, tree, [{"item_code": "GOLD-18KT", "receive_qty": 1.0}]
		)[0]
		self.assertEqual(fake.stock_entry_type, "Material Transfer")
		self.assertEqual(len(fake.items), 1)
		self.assertEqual(
			(fake.items[0].s_warehouse, fake.items[0].t_warehouse),
			("EMP-MSL", "DEPT-RM"),
		)
		self.assertEqual(fake.items[0].qty, 1.0)
		md = tree.material_details[0]
		self.assertEqual(md.receive_qty, 3.0)
		self.assertEqual(md.pending_qty, 0.0)
		self.assertEqual(tree.status, "Received")

	def test_casting_receive_pending_cap_blocks_over_receive(self):
		# The (recv + loss) <= pending cap still fires for casting -> leftover-only, no double-count.
		tree = self._casting_tree(issue=3.0, receive=2.0)  # pending 1
		with self.assertRaises(ValidationError):
			_run(
				tse.receive_material,
				tree,
				[{"item_code": "GOLD-18KT", "receive_qty": 2.0}],
			)

	def test_casting_receive_stamps_employee(self):
		# The receive SE records the employee (tree.employee == the Issue Employee IR's employee).
		tree = self._casting_tree(issue=3.0, receive=2.0)
		fake = _run(
			tse.receive_material, tree, [{"item_code": "GOLD-18KT", "receive_qty": 1.0}]
		)[0]
		self.assertEqual(fake.employee, tree.employee)

	def test_casting_receive_legs_transfer_and_loss_repack(self):
		tree = self._casting_tree(issue=2.0, receive=0.0)  # pending 2
		fakes = _run(
			tse.receive_material,
			tree,
			[{"item_code": "GOLD-18KT", "receive_qty": 1.0, "loss_qty": 1.0}],
		)
		self.assertEqual(len(fakes), 2)
		se_recv, se_loss = fakes
		# Received leg -> Material Transfer, MSL -> Dept RM.
		self.assertEqual(se_recv.stock_entry_type, "Material Transfer")
		self.assertEqual(
			(se_recv.items[0].s_warehouse, se_recv.items[0].t_warehouse),
			("EMP-MSL", "DEPT-RM"),
		)
		# Loss leg -> Process Loss Repack, metal @ MSL consumed, ML variant @ Scrap produced.
		self.assertEqual(se_loss.stock_entry_type, "Process Loss")
		self.assertEqual(se_loss.employee, tree.employee)
		consume, produce = se_loss.items
		self.assertEqual((consume.s_warehouse, consume.t_warehouse), ("EMP-MSL", None))
		self.assertEqual(produce.item_code, "GOLD-18KT-ML")
		self.assertEqual(
			(produce.s_warehouse, produce.t_warehouse), (None, "DEPT-SCRAP")
		)
		self.assertEqual(tree.status, "Received")

	def test_casting_receive_partial_then_status(self):
		tree = self._casting_tree(issue=3.0, receive=2.0)  # pending 1
		_run(
			tse.receive_material, tree, [{"item_code": "GOLD-18KT", "receive_qty": 0.5}]
		)
		self.assertEqual(tree.material_details[0].pending_qty, 0.5)
		self.assertEqual(tree.status, "Partially Received")
		_run(
			tse.receive_material, tree, [{"item_code": "GOLD-18KT", "receive_qty": 0.5}]
		)
		self.assertEqual(tree.material_details[0].pending_qty, 0.0)
		self.assertEqual(tree.status, "Received")

	def test_is_casting_tree(self):
		self.assertTrue(
			tse._is_casting_tree(SimpleNamespace(get=lambda k, d=None: "EIR-1"))
		)
		self.assertFalse(
			tse._is_casting_tree(SimpleNamespace(get=lambda k, d=None: None))
		)


class TestWarehouseResolvers(IntegrationTestCase):
	def test_msl_warehouse_resolves_from_employee(self):
		tree = SimpleNamespace(name="T1", employee="EMP-1")
		with patch.object(tse.frappe.db, "get_value", return_value="EMP-1 RM"):
			self.assertEqual(tse._resolve_msl_warehouse(tree), "EMP-1 RM")

	def test_msl_warehouse_missing_throws(self):
		tree = SimpleNamespace(name="T1", employee="EMP-1")
		with patch.object(tse.frappe.db, "get_value", return_value=None):
			with self.assertRaises(ValidationError):
				tse._resolve_msl_warehouse(tree)

	def test_msl_warehouse_no_employee_throws(self):
		tree = SimpleNamespace(name="T1", employee=None)
		with self.assertRaises(ValidationError):
			tse._resolve_msl_warehouse(tree)

	def test_scrap_warehouse_unique(self):
		with patch.object(
			tse.frappe.db, "get_all", return_value=[SimpleNamespace(name="SCRAP-1")]
		):
			self.assertEqual(tse._resolve_scrap_warehouse("DEPT"), "SCRAP-1")

	def test_scrap_warehouse_none_throws(self):
		with patch.object(tse.frappe.db, "get_all", return_value=[]):
			with self.assertRaises(ValidationError):
				tse._resolve_scrap_warehouse("DEPT")

	def test_scrap_warehouse_multiple_throws(self):
		dupes = [SimpleNamespace(name="SCRAP-1"), SimpleNamespace(name="SCRAP-2")]
		with patch.object(tse.frappe.db, "get_all", return_value=dupes):
			with self.assertRaises(ValidationError):
				tse._resolve_scrap_warehouse("DEPT")

	def test_source_warehouse_resolves_to_dept_rm(self):
		# Default Issue source = the department Raw Material warehouse (not Manufacturing).
		tree = SimpleNamespace(name="T1", department="DEPT", get=lambda k, d=None: None)
		with patch.object(tse, "_get_department_rm_warehouse", return_value="DEPT-RM"):
			self.assertEqual(tse._resolve_source_warehouse(tree), "DEPT-RM")

	def test_source_warehouse_explicit_arg_wins(self):
		# An explicit arg short-circuits before any tree/dept resolution.
		tree = SimpleNamespace(
			name="T1", department="DEPT", get=lambda k, d=None: "TREE-SRC"
		)
		self.assertEqual(
			tse._resolve_source_warehouse(tree, "EXPLICIT-WH"), "EXPLICIT-WH"
		)

	def test_source_warehouse_tree_value_wins_over_dept(self):
		# A source already stored on the tree wins over the dept-RM fallback.
		tree = SimpleNamespace(
			name="T1", department="DEPT", get=lambda k, d=None: "TREE-SRC"
		)
		self.assertEqual(tse._resolve_source_warehouse(tree), "TREE-SRC")


# ---------------------------------------------------------------------------
# Loss -> ML variant resolution
# ---------------------------------------------------------------------------
class TestLossItemResolution(IntegrationTestCase):
	def test_resolve_loss_item_missing_variant_of_throws(self):
		tree = SimpleNamespace(name="T1", company="_Test Company")
		with patch.object(tse.frappe.db, "get_value", return_value=None):
			with self.assertRaises(ValidationError):
				tse._resolve_tree_loss_item(tree, "GOLD-18KT")

	def test_resolve_loss_item_delegates_to_get_item_loss_item(self):
		tree = SimpleNamespace(name="T1", company="_Test Company")
		with (
			patch.object(tse.frappe.db, "get_value", return_value="M"),
			patch(
				"jewellery_erpnext.jewellery_erpnext.doctype.main_slip.main_slip.get_item_loss_item",
				return_value="GOLD-18KT-ML",
			) as m,
		):
			out = tse._resolve_tree_loss_item(tree, "GOLD-18KT")
		self.assertEqual(out, "GOLD-18KT-ML")
		# variant_of derived from the Item; loss_type defaults to "Loss".
		m.assert_called_once_with("_Test Company", "GOLD-18KT", "M", "Loss")


# ---------------------------------------------------------------------------
# Submit-to-lock (manual finalize)
# ---------------------------------------------------------------------------
class TestSubmitAndLock(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		# submit_tree looks up the Manufacturing Operations stamped with the tree; default
		# to none so these tests stay DB-free. Tests that need some set return_value.
		patcher = patch.object(frappe, "get_all", return_value=[])
		self.get_all = patcher.start()
		self.addCleanup(patcher.stop)

	def test_submit_tree_blocks_while_a_mop_is_not_finished(self):
		tree = self._received_tree()
		self.get_all.return_value = [
			frappe._dict(name="MOP-0001", status="WIP"),
			frappe._dict(name="MOP-0002", status="Not Started"),
		]
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(tse, "receive_material") as mock_recv,
			self.assertRaises(ValidationError) as ctx,
		):
			tree.submit_tree()
		message = str(ctx.exception)
		self.assertIn("MOP-0001 (WIP)", message)
		self.assertIn("MOP-0002 (Not Started)", message)
		# Nothing is written off or locked when the gate refuses.
		mock_recv.assert_not_called()
		self.assertNotEqual(tree.status, "Submitted")
		tree.save.assert_not_called()

	def test_submit_tree_only_looks_at_unfinished_mops_of_this_tree(self):
		tree = self._received_tree()
		with patch.object(frappe, "has_permission", return_value=True):
			tree.submit_tree()
		args, kwargs = self.get_all.call_args
		self.assertEqual(args[0], "Manufacturing Operation")
		self.assertEqual(
			kwargs["filters"],
			{"tree_number": tree.name, "status": ["!=", "Finished"]},
		)

	def test_submit_tree_waits_for_the_mop_before_writing_off_loss(self):
		# A partially received tree would book its leftover as loss; with an unfinished MOP
		# that must not happen.
		tree = _new_tree(
			material_details=[
				{
					"item_code": "GOLD-18KT",
					"issue_qty": 10.0,
					"receive_qty": 3.0,
					"loss_qty": 0.0,
					"pending_qty": 7.0,
				}
			]
		)
		self.get_all.return_value = [frappe._dict(name="MOP-0001", status="WIP")]
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(tse, "receive_material") as mock_recv,
			self.assertRaises(ValidationError),
		):
			tree.submit_tree()
		mock_recv.assert_not_called()

	def _received_tree(self):
		# Fully reconciled: issue 10 = receive 8 + loss 2, pending 0 -> _tree_status == "Received".
		return _new_tree(
			material_details=[
				{
					"item_code": "GOLD-18KT",
					"issue_qty": 10.0,
					"receive_qty": 8.0,
					"loss_qty": 2.0,
					"pending_qty": 0.0,
				}
			]
		)

	def test_submit_tree_sets_submitted(self):
		# Fully received (pending 0): nothing to write off, so receive_material is never called.
		tree = self._received_tree()
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(tse, "receive_material") as mock_recv,
		):
			tree.submit_tree()
		mock_recv.assert_not_called()
		self.assertEqual(tree.status, "Submitted")
		tree.save.assert_called_once()

	def test_submit_tree_writes_off_partial_then_locks(self):
		# Partially Received (pending 7): submit books the leftover as loss via receive_material and
		# then locks the tree at "Submitted".
		tree = _new_tree(
			material_details=[
				{
					"item_code": "GOLD-18KT",
					"issue_qty": 10.0,
					"receive_qty": 3.0,
					"loss_qty": 0.0,
					"pending_qty": 7.0,
				}
			]
		)
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(tse, "receive_material") as mock_recv,
		):
			tree.submit_tree()
		mock_recv.assert_called_once()
		called_tree, called_rows = mock_recv.call_args[0]
		self.assertIs(called_tree, tree)
		self.assertEqual(called_rows, [{"item_code": "GOLD-18KT", "loss_qty": 7.0}])
		self.assertEqual(tree.status, "Submitted")

	def test_submit_tree_rejects_an_over_drawn_ledger(self):
		# Over-drawn: 2.36 received against nothing issued. The write-off below only picks up
		# POSITIVE pending, so without this guard the tree locks at "Submitted" with a broken
		# ledger and no correction path.
		tree = _new_tree(
			material_details=[
				{
					"item_code": "GOLD-18KT",
					"issue_qty": 0.0,
					"receive_qty": 2.36,
					"loss_qty": 0.0,
					"pending_qty": -2.36,
				}
			]
		)
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(tse, "receive_material") as mock_recv,
			self.assertRaises(ValidationError),
		):
			tree.submit_tree()
		mock_recv.assert_not_called()
		self.assertNotEqual(tree.status, "Submitted")

	def test_submit_tree_rederives_pending_before_judging_it(self):
		# Regression, found by driving the real app against GEPL-TR-26-00154: rows written before
		# the floor was removed persist pending_qty 0 on a ledger that is really over-drawn.
		# Trusting the stored column waved those trees straight through to "Submitted".
		tree = _new_tree(
			material_details=[
				{
					"item_code": "GOLD-18KT",
					"issue_qty": 0.0,
					"receive_qty": 2.36,
					"loss_qty": 0.0,
					"pending_qty": 0.0,  # stale: the old code floored this
				}
			]
		)
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(tse, "receive_material") as mock_recv,
			self.assertRaises(ValidationError),
		):
			tree.submit_tree()
		mock_recv.assert_not_called()
		self.assertNotEqual(tree.status, "Submitted")

	def test_submit_tree_rejects_when_never_received(self):
		# No receive activity at all -> _tree_status == "Issued" -> cannot submit (receive/reverse first).
		tree = _new_tree(
			material_details=[
				{
					"item_code": "GOLD-18KT",
					"issue_qty": 10.0,
					"receive_qty": 0.0,
					"loss_qty": 0.0,
					"pending_qty": 10.0,
				}
			]
		)
		with patch.object(frappe, "has_permission", return_value=True):
			with self.assertRaises(ValidationError):
				tree.submit_tree()

	def test_submitted_tree_blocks_issue(self):
		tree = self._received_tree()
		tree.status = "Submitted"
		with self.assertRaises(ValidationError):
			_run(tse.issue_material, tree, "GOLD-18KT", 1.0)

	def test_submitted_tree_blocks_receive(self):
		tree = self._received_tree()
		tree.status = "Submitted"
		with self.assertRaises(ValidationError):
			_run(
				tse.receive_material,
				tree,
				[{"item_code": "GOLD-18KT", "receive_qty": 1.0}],
			)


# ---------------------------------------------------------------------------
# Batch provenance: Receive returns the batches the Issue put in
# ---------------------------------------------------------------------------
class TestTreeOwedBatches(IntegrationTestCase):
	"""``_tree_owed_batches`` — netting the tree's OWN Stock Entries, capped at physical stock.

	Regression origin: on GEPL-TR-26-00150 the Issue moved 6g of a Customer-Goods batch into the
	employee's shared MSL warehouse and the Receive handed back 6g of a *company* batch that
	merely happened to be one day older (blind warehouse-wide FIFO). Netting states the defect as
	an invariant: a batch with ``taken_out > issued_in`` is metal the tree never received.
	"""

	MSL = "EMP-MSL"

	def _call(self, rows, available, item_code="GOLD-18KT"):
		"""Drive the allocator over faked SED rows + faked physical availability."""
		db = MagicMock()
		db.sql.return_value = rows
		se = SimpleNamespace(posting_date="2026-07-17", posting_time="10:00:00")
		with (
			patch.object(tse, "frappe", MagicMock(db=db, _dict=frappe._dict)),
			patch.object(tse, "_ensure_posting_datetime"),
			patch.object(
				tse,
				"capped_auto_batch_nos",
				return_value=[frappe._dict(b) for b in available],
			),
			patch.object(tse, "_pending_eps", return_value=0.0005),
		):
			return tse._tree_owed_batches(
				se, SimpleNamespace(name="TREE-1"), item_code, self.MSL
			)

	def _in(self, batch, qty):
		return frappe._dict(
			batch_no=batch, s_warehouse="SRC", t_warehouse=self.MSL, qty=qty
		)

	def _out(self, batch, qty, t_warehouse="DEPT-RM"):
		return frappe._dict(
			batch_no=batch, s_warehouse=self.MSL, t_warehouse=t_warehouse, qty=qty
		)

	def test_issued_batch_is_owed_back(self):
		out = self._call(
			[self._in("B-CUST", 6.0)], [{"batch_no": "B-CUST", "qty": 10.226}]
		)
		# Capped at what the tree issued (6.0), not at everything of that batch sitting in MSL.
		self.assertEqual(out, [("B-CUST", 6.0)])

	def test_prior_receive_and_loss_net_out(self):
		rows = [
			self._in("B1", 6.0),
			self._out("B1", 2.0),  # earlier receive leg
			self._out("B1", 0.5, t_warehouse=None),  # earlier loss leg's consume row
		]
		out = self._call(rows, [{"batch_no": "B1", "qty": 99.0}])
		self.assertEqual(out, [("B1", 3.5)])

	def test_fully_returned_batch_drops_out(self):
		out = self._call(
			[self._in("B1", 6.0), self._out("B1", 6.0)],
			[{"batch_no": "B1", "qty": 99.0}],
		)
		self.assertEqual(out, [])

	def test_capped_at_physical_when_drawn_out_untagged(self):
		"""Netting alone would still claim 6.0; the physical cap is what keeps it honest.

		The casting EIR injection now DOES stamp ``custom_tree_number`` (``_stamp_se_header``), so
		its draws net out of the pool on their own. The cap still has to hold: entries posted
		before that stamp existed carry no tree, and neither do the untagged
		``Material Transfer to Department`` movements that also leave the MSL warehouse.
		"""
		out = self._call([self._in("B1", 6.0)], [{"batch_no": "B1", "qty": 1.25}])
		self.assertEqual(out, [("B1", 1.25)])

	def test_batch_gone_from_msl_yields_empty_pool(self):
		self.assertEqual(self._call([self._in("B1", 6.0)], []), [])

	def test_multi_batch_issue_keeps_availability_order(self):
		"""capped_auto_batch_nos orders by (Batch.creation, batch_no).

		The pool re-buckets that order by ownership tier and NOTHING else, so with a
		single tier — here, no resolvable ownership at all — the availability order
		survives untouched. Note B-NEW sorts alphabetically before B-OLD, so an
		ownership sort that fell back to the batch name would flip these two.
		"""
		out = self._call(
			[self._in("B-NEW", 4.0), self._in("B-OLD", 3.0)],
			[{"batch_no": "B-OLD", "qty": 50.0}, {"batch_no": "B-NEW", "qty": 50.0}],
		)
		self.assertEqual(out, [("B-OLD", 3.0), ("B-NEW", 4.0)])

	def test_customer_batches_are_returned_before_company_batches(self):
		"""Consuming order: the customer's own metal comes back off the tree first.

		B-REG is first in availability (FIFO) order and would win on creation alone;
		the customer tier must lift B-CUST above it.
		"""
		ranks = {
			"B-CUST": frappe._dict(
				inventory_type="Customer Goods", customer="CUST-1", no_wastage=False
			),
			"B-REG": frappe._dict(
				inventory_type="Regular Stock", customer=None, no_wastage=False
			),
		}
		with patch.object(tse, "batch_priority_map", return_value=ranks):
			out = self._call(
				[self._in("B-REG", 4.0), self._in("B-CUST", 3.0)],
				[
					{"batch_no": "B-REG", "qty": 50.0},
					{"batch_no": "B-CUST", "qty": 50.0},
				],
			)
		self.assertEqual(out, [("B-CUST", 3.0), ("B-REG", 4.0)])

	def test_query_filters_to_submitted_rows_of_this_tree(self):
		"""Cancelled SEs must not count — cancel_tree_stock_entries leaves their SED rows intact."""
		db = MagicMock()
		db.sql.return_value = []
		se = SimpleNamespace(posting_date="2026-07-17", posting_time="10:00:00")
		with (
			patch.object(tse, "frappe", MagicMock(db=db, _dict=frappe._dict)),
			patch.object(tse, "_ensure_posting_datetime"),
			patch.object(tse, "_pending_eps", return_value=0.0005),
		):
			tse._tree_owed_batches(
				se, SimpleNamespace(name="TREE-1"), "GOLD-18KT", self.MSL
			)
		query, params = db.sql.call_args[0][0], db.sql.call_args[0][1]
		self.assertIn("se.docstatus = 1", query)
		self.assertIn("se.custom_tree_number = %(tree)s", query)
		self.assertEqual(
			params, {"tree": "TREE-1", "item_code": "GOLD-18KT", "msl": self.MSL}
		)

	def test_sub_eps_owed_dust_is_dropped(self):
		out = self._call(
			[self._in("B1", 6.0), self._out("B1", 5.9999)],
			[{"batch_no": "B1", "qty": 99.0}],
		)
		self.assertEqual(out, [])


class TestTreeFallbackBatches(IntegrationTestCase):
	"""``_tree_fallback_batches`` — same-ownership-tier stand-ins for a consumed batch.

	Regression origin: KGJPL-TR-26-00015. Seventeen trees issued into ONE batch at the casting
	employee's shared MSL warehouse; the untagged ``Material Transfer (WORK ORDER)`` draws consumed
	it oldest-first until it hit exactly zero, each tree having correctly drawn its own share. Three
	trees were left holding a real ledger claim against a batch that no longer existed — unable to
	Receive, and unable even to write off through ``submit_tree``, which settles leftovers through
	this same allocator. Batch identity does not survive casting; ownership does, and ownership is
	what the GEPL-TR-26-00150 regression actually violated.
	"""

	MSL = "EMP-MSL"

	def _call(
		self,
		own,
		available,
		ownership,
		limit,
		offered=None,
		item_code="GOLD-18KT",
		restrict_to=None,
	):
		se = SimpleNamespace(posting_date="2026-08-27", posting_time="10:00:00")

		def _priority(batch_nos, with_no_wastage=False):
			out = {}
			for b in batch_nos or []:
				inv, cust = ownership.get(b, (None, None))
				out[b] = frappe._dict(
					inventory_type=inv, customer=cust, creation="", no_wastage=False
				)
			return out

		with (
			patch.object(tse, "_tree_netted_owed", return_value=dict(own)),
			patch.object(tse, "_ensure_posting_datetime"),
			patch.object(
				tse,
				"capped_auto_batch_nos",
				return_value=[frappe._dict(b) for b in available],
			),
			patch.object(tse, "batch_priority_map", side_effect=_priority),
			patch.object(tse, "_pending_eps", return_value=0.0005),
			patch.object(tse, "_se_precision", return_value=3),
		):
			return tse._tree_fallback_batches(
				se,
				SimpleNamespace(name="TREE-1"),
				item_code,
				self.MSL,
				offered=dict(offered or {}),
				limit=limit,
				restrict_to=restrict_to,
			)

	REG = ("Regular Stock", None)
	CUST1 = ("Customer Goods", "CUST-1")
	CUST2 = ("Customer Goods", "CUST-2")

	def test_company_metal_stands_in_for_a_consumed_company_batch(self):
		"""The KGJPL-TR-26-00015 case: own batch gone, same-tier metal present."""
		out = self._call(
			own={"B-GONE": 471.18},
			available=[{"batch_no": "B-OTHER", "qty": 388.608}],
			ownership={"B-GONE": self.REG, "B-OTHER": self.REG},
			limit=5.0,
		)
		self.assertEqual(out, [("B-OTHER", 5.0)])

	def test_customer_metal_never_repays_a_company_issue(self):
		out = self._call(
			own={"B-GONE": 6.0},
			available=[{"batch_no": "B-CUST", "qty": 50.0}],
			ownership={"B-GONE": self.REG, "B-CUST": self.CUST1},
			limit=5.0,
		)
		self.assertEqual(out, [])

	def test_restrict_to_keeps_a_mixed_tree_off_its_customer_tier(self):
		"""The Employee IR finding repack passes the tree's company tiers: on a mixed tree the
		customer's metal, though of a tier the tree issued, must not stand in -- and it ranks
		first, so without the restriction it would be taken before the company's."""
		out = self._call(
			own={"B-REG-GONE": 1.0, "B-CUST": 3.0},
			available=[
				{"batch_no": "B-CUST", "qty": 50.0},
				{"batch_no": "B-REG", "qty": 50.0},
			],
			ownership={
				"B-REG-GONE": self.REG,
				"B-CUST": self.CUST1,
				"B-REG": self.REG,
			},
			limit=1.0,
			restrict_to={self.REG},
		)
		self.assertEqual(out, [("B-REG", 1.0)])

	def test_company_metal_never_repays_a_customer_issue(self):
		"""The GEPL-TR-26-00150 regression, restated for the fallback."""
		out = self._call(
			own={"B-CUST": 6.0},
			available=[{"batch_no": "B-REG", "qty": 50.0}],
			ownership={"B-CUST": self.CUST1, "B-REG": self.REG},
			limit=5.0,
		)
		self.assertEqual(out, [])

	def test_one_customers_issue_is_repaid_only_from_that_same_customer(self):
		out = self._call(
			own={"B-C1": 6.0},
			available=[
				{"batch_no": "B-C2", "qty": 50.0},
				{"batch_no": "B-C1B", "qty": 50.0},
			],
			ownership={
				"B-C1": self.CUST1,
				"B-C1B": self.CUST1,
				"B-C2": self.CUST2,
			},
			limit=4.0,
		)
		self.assertEqual(out, [("B-C1B", 4.0)])

	def test_blank_inventory_type_is_company_metal_on_both_sides(self):
		"""``normalize_ownership`` collapses a blank type to the company default.

		Without that, a tree that issued unlabelled metal would match no candidate and the
		fallback would be silently dead for exactly the commonest case.
		"""
		out = self._call(
			own={"B-GONE": 6.0},
			available=[{"batch_no": "B-REG", "qty": 50.0}],
			ownership={"B-GONE": (None, None), "B-REG": self.REG},
			limit=5.0,
		)
		self.assertEqual(out, [("B-REG", 5.0)])

	def test_limit_caps_the_substitution_not_the_pool(self):
		"""``limit`` is the caller's unmet need, itself bounded by the ledger's pending."""
		out = self._call(
			own={"B-GONE": 9999.0},
			available=[{"batch_no": "B-REG", "qty": 500.0}],
			ownership={"B-GONE": self.REG, "B-REG": self.REG},
			limit=3.0,
		)
		self.assertEqual(out, [("B-REG", 3.0)])

	def test_spills_across_several_same_tier_batches(self):
		out = self._call(
			own={"B-GONE": 100.0},
			available=[
				{"batch_no": "B-A", "qty": 2.0},
				{"batch_no": "B-B", "qty": 10.0},
			],
			ownership={"B-GONE": self.REG, "B-A": self.REG, "B-B": self.REG},
			limit=6.0,
		)
		self.assertEqual(out, [("B-A", 2.0), ("B-B", 4.0)])

	def test_customer_tier_comes_back_first_when_the_tree_spans_both(self):
		out = self._call(
			own={"B-C1": 5.0, "B-GONE": 5.0},
			available=[
				{"batch_no": "B-REG", "qty": 50.0},
				{"batch_no": "B-C1B", "qty": 3.0},
			],
			ownership={
				"B-C1": self.CUST1,
				"B-C1B": self.CUST1,
				"B-GONE": self.REG,
				"B-REG": self.REG,
			},
			limit=5.0,
		)
		self.assertEqual(out, [("B-C1B", 3.0), ("B-REG", 2.0)])

	def test_what_the_own_pool_already_offers_is_not_offered_twice(self):
		"""The own pool puts up all 4.0 of B-MINE left (of 6.0 owed), so the fallback must not
		re-offer any of it; the other 2.0 owed comes from a same-tier batch."""
		out = self._call(
			own={"B-MINE": 6.0},
			available=[
				{"batch_no": "B-MINE", "qty": 4.0},
				{"batch_no": "B-REG", "qty": 50.0},
			],
			ownership={"B-MINE": self.REG, "B-REG": self.REG},
			limit=2.0,
			offered={"B-MINE": 4.0},
		)
		self.assertEqual(out, [("B-REG", 2.0)])

	def test_the_residual_of_the_trees_own_batch_is_still_available_to_it(self):
		"""Owed 81.38 of a batch the warehouse holds 326.814 of, and 100 of another own batch that
		is gone: the residual of the first is same-tier metal like any other, and stranding the
		tree next to it would be the same bug in a new place. Regression: KGJPL-TR-26-00040
		projected 223.61 g short while that residual sat unclaimed in its own batch.
		"""
		out = self._call(
			own={"B-MINE": 81.38, "B-GONE": 100.0},
			available=[{"batch_no": "B-MINE", "qty": 326.814}],
			ownership={"B-MINE": self.REG, "B-GONE": self.REG},
			limit=100.0,
			offered={"B-MINE": 81.38},
		)
		self.assertEqual(out, [("B-MINE", 100.0)])

	def test_no_stand_in_beyond_what_the_tree_still_owes_of_that_owner(self):
		"""The tree issued 81.38 and its own pool already offers all of it: the residual of the
		same batch belongs to other jobs, so nothing more is handed back (GEPL-TR-26-00591)."""
		out = self._call(
			own={"B-MINE": 81.38},
			available=[{"batch_no": "B-MINE", "qty": 326.814}],
			ownership={"B-MINE": self.REG},
			limit=100.0,
			offered={"B-MINE": 81.38},
		)
		self.assertEqual(out, [])

	def test_a_tree_that_issued_nothing_gets_no_substitute(self):
		out = self._call(
			own={},
			available=[{"batch_no": "B-REG", "qty": 50.0}],
			ownership={"B-REG": self.REG},
			limit=5.0,
		)
		self.assertEqual(out, [])

	def test_zero_limit_short_circuits_before_any_query(self):
		se = SimpleNamespace(posting_date="2026-08-27", posting_time="10:00:00")
		with (
			patch.object(tse, "_tree_netted_owed") as netted,
			patch.object(tse, "capped_auto_batch_nos") as avail,
			patch.object(tse, "_pending_eps", return_value=0.0005),
			patch.object(tse, "_se_precision", return_value=3),
		):
			out = tse._tree_fallback_batches(
				se,
				SimpleNamespace(name="TREE-1"),
				"GOLD-18KT",
				self.MSL,
				offered={},
				limit=0.0,
			)
		self.assertEqual(out, [])
		netted.assert_not_called()
		avail.assert_not_called()

	def test_empty_same_tier_pool_returns_empty_so_the_caller_throws(self):
		out = self._call(
			own={"B-GONE": 6.0},
			available=[],
			ownership={"B-GONE": self.REG},
			limit=5.0,
		)
		self.assertEqual(out, [])


class TestMergePool(IntegrationTestCase):
	"""``_merge_pool`` — one entry per batch, first-seen order.

	``allocate_in_order`` keys its shared ``taken`` ledger by batch, so a batch appearing twice
	would have the second entry's free qty measured against the first entry's consumption and
	silently under-offer. That is reachable in production the moment the fallback tops up a batch
	the tree's own pool already put up.
	"""

	def test_duplicate_batches_are_summed_not_repeated(self):
		self.assertEqual(
			tse._merge_pool([("B-1", 2.0)], [("B-1", 3.0)]),
			[("B-1", 5.0)],
		)

	def test_first_seen_order_is_preserved(self):
		self.assertEqual(
			tse._merge_pool([("B-A", 1.0), ("B-B", 1.0)], [("B-C", 1.0), ("B-A", 4.0)]),
			[("B-A", 5.0), ("B-B", 1.0), ("B-C", 1.0)],
		)

	def test_empty_and_none_pools_are_tolerated(self):
		self.assertEqual(tse._merge_pool([], None, [("B-1", 1.0)]), [("B-1", 1.0)])
		self.assertEqual(tse._merge_pool(), [])


class TestAllocateTreeBatches(IntegrationTestCase):
	def _alloc(self, pool, need):
		with (
			patch.object(tse, "_tree_owed_batches", return_value=pool),
			patch.object(tse, "_se_precision", return_value=3),
			patch.object(tse, "_pending_eps", return_value=0.0005),
		):
			return tse._allocate_tree_batches(
				SimpleNamespace(),
				SimpleNamespace(name="TREE-1"),
				"GOLD-18KT",
				"EMP-MSL",
				need,
			)

	def test_allocates_in_pool_order_across_batches(self):
		self.assertEqual(
			self._alloc([("B-OLD", 2.0), ("B-NEW", 5.0)], 6.0),
			[("B-OLD", 2.0), ("B-NEW", 4.0)],
		)

	def test_stops_once_need_is_covered(self):
		self.assertEqual(self._alloc([("B1", 10.0), ("B2", 5.0)], 3.0), [("B1", 3.0)])

	def test_shortfall_throws_rather_than_returning_a_foreign_batch(self):
		with self.assertRaises(ValidationError) as cm:
			self._alloc([("B1", 2.0)], 5.9)
		msg = str(cm.exception)
		self.assertIn("need 5.9", msg)
		self.assertIn("only 2.0", msg)
		self.assertIn("B1: 2.0", msg)

	def test_empty_pool_throws_naming_none(self):
		with self.assertRaises(ValidationError) as cm:
			self._alloc([], 1.0)
		self.assertIn("none", str(cm.exception))


class TestReceiveBatchParity(IntegrationTestCase):
	"""End-to-end through ``receive_material``: the rows the buttons actually build."""

	def _tree(self, issue=6.0):
		return _new_tree(
			material_details=[
				{
					"item_code": "GOLD-18KT",
					"issue_qty": issue,
					"receive_qty": 0,
					"loss_qty": 0,
					"pending_qty": issue,
				}
			]
		)

	def test_receive_returns_the_issued_batch_with_its_ownership(self):
		"""The reported bug, pinned: an older foreign batch in MSL must not be picked."""
		fakes = _run(
			tse.receive_material,
			self._tree(),
			[{"item_code": "GOLD-18KT", "receive_qty": 5.9, "loss_qty": 0.1}],
			owed=[("B-CUST", 6.0)],
			ownership={"B-CUST": ("Customer Goods", "MHCU0012")},
		)
		se_recv, se_loss = fakes
		received = se_recv.items[0]
		self.assertEqual(received.batch_no, "B-CUST")
		self.assertEqual(received.inventory_type, "Customer Goods")
		self.assertEqual(received.customer, "MHCU0012")
		self.assertEqual(received.qty, 5.9)

		# The loss leg consumes the same batch — it must not write off company metal either.
		consume, produce = se_loss.items
		self.assertEqual(consume.batch_no, "B-CUST")
		self.assertEqual(consume.inventory_type, "Customer Goods")
		self.assertEqual(consume.qty, 0.1)
		# Produce row mints a fresh ML batch on submit, so it stays unstamped.
		self.assertFalse(hasattr(produce, "batch_no"))

	def test_both_legs_share_one_pool_and_never_double_book(self):
		"""6.0 owed, 5.9 received + 0.1 lost: the loss leg draws the remainder, not a second 6.0."""
		fakes = _run(
			tse.receive_material,
			self._tree(),
			[{"item_code": "GOLD-18KT", "receive_qty": 5.9, "loss_qty": 0.1}],
			owed=[("B1", 6.0)],
		)
		booked = sum(i.qty for i in fakes[0].items) + fakes[1].items[0].qty
		self.assertEqual(booked, 6.0)

	def test_allocation_splits_across_batches_and_spans_both_legs(self):
		"""One batch runs out mid-receive; the next covers the rest and then the loss."""
		fakes = _run(
			tse.receive_material,
			self._tree(10.0),
			[{"item_code": "GOLD-18KT", "receive_qty": 6.0, "loss_qty": 1.0}],
			owed=[("B1", 4.0), ("B2", 5.0)],
		)
		se_recv, se_loss = fakes
		self.assertEqual(
			[(i.batch_no, i.qty) for i in se_recv.items], [("B1", 4.0), ("B2", 2.0)]
		)
		# Loss consumes what is left of B2 only — B1 was exhausted by the receive leg.
		self.assertEqual(
			[(i.batch_no, i.qty) for i in se_loss.items if i.s_warehouse], [("B2", 1.0)]
		)

	def test_loss_only_receive_uses_the_issued_batch(self):
		fakes = _run(
			tse.receive_material,
			self._tree(),
			[{"item_code": "GOLD-18KT", "loss_qty": 0.5}],
			owed=[("B-CUST", 6.0)],
			ownership={"B-CUST": ("Customer Goods", "MHCU0012")},
		)
		self.assertEqual(len(fakes), 1)
		consume = fakes[0].items[0]
		self.assertEqual((consume.batch_no, consume.qty), ("B-CUST", 0.5))
		self.assertEqual(consume.customer, "MHCU0012")

	def test_shortfall_throws_before_anything_is_submitted(self):
		fakes = _RunResult()
		with self.assertRaises(ValidationError):
			fakes = _run(
				tse.receive_material,
				self._tree(),
				[{"item_code": "GOLD-18KT", "receive_qty": 5.9}],
				owed=[("B1", 2.0)],
			)
		self.assertFalse([f for f in fakes if f.submitted])

	def test_multi_item_tree_allocates_per_item(self):
		tree = _new_tree(
			material_details=[
				{
					"item_code": "GOLD-18KT",
					"issue_qty": 5.0,
					"receive_qty": 0,
					"loss_qty": 0,
					"pending_qty": 5.0,
				},
				{
					"item_code": "GOLD-22KT",
					"issue_qty": 3.0,
					"receive_qty": 0,
					"loss_qty": 0,
					"pending_qty": 3.0,
				},
			]
		)
		fakes = _run(
			tse.receive_material,
			tree,
			[
				{"item_code": "GOLD-18KT", "receive_qty": 5.0},
				{"item_code": "GOLD-22KT", "receive_qty": 3.0},
			],
			owed={"GOLD-18KT": [("B-18", 5.0)], "GOLD-22KT": [("B-22", 3.0)]},
		)
		self.assertEqual(
			[(i.item_code, i.batch_no, i.qty) for i in fakes[0].items],
			[("GOLD-18KT", "B-18", 5.0), ("GOLD-22KT", "B-22", 3.0)],
		)


class TestReceiveTwoPassOwnership(IntegrationTestCase):
	"""Receive returns the customer's metal; loss is written off against the company's.

	These two rules are OPPOSITE orderings of one pool, so a single ordered walk
	cannot satisfy both. The regression this class pins: allocating ``recv + loss``
	in one pass and slicing it makes the loss leg inherit whatever the receive leg
	did not take, so with customer-first ordering the customer's gold gets scrapped
	as soon as the pool's customer qty covers the combined need.

	Keeps the base ``setUpClass`` (like its sibling ``TestReceiveBatchParity``) --
	``_new_tree`` builds a real Tree Number document and needs the bootstrap.
	"""

	def _tree(self, issue=20.0):
		return _new_tree(
			material_details=[
				{
					"item_code": "GOLD-18KT",
					"issue_qty": issue,
					"receive_qty": 0,
					"loss_qty": 0,
					"pending_qty": issue,
				}
			]
		)

	OWN = {
		"B-CUST": ("Customer Goods", "MHCU0012"),
		"B-REG": ("Regular Stock", None),
	}

	def _receive(self, recv, loss, owed, ownership=None, fallback=None):
		# _new_transfer_se resolves the SE company via get_cached_value on a
		# warehouse name this pure-logic harness never creates; the shared _run
		# helper does not stub it.
		with patch.object(tse.frappe, "get_cached_value", return_value="CO"):
			return _run(
				tse.receive_material,
				self._tree(),
				[{"item_code": "GOLD-18KT", "receive_qty": recv, "loss_qty": loss}],
				owed=owed,
				ownership=self.OWN if ownership is None else ownership,
				fallback=fallback,
			)

	@staticmethod
	def _by_batch(se):
		"""``{batch_no: consumed qty}`` for a leg, ignoring loss-pair produce rows."""
		out = {}
		for row in se.items:
			if not getattr(row, "s_warehouse", None):
				continue  # produce row of the loss pair
			out[row.batch_no] = out.get(row.batch_no, 0) + row.qty
		return out

	def test_the_counterexample_customer_covers_need_but_loss_takes_regular(self):
		"""Pool [CG 10, RS 10], recv 2, loss 3.

		The old single-pass allocator stopped at need = 5 and took it all from the
		customer batch, so the loss leg scrapped customer gold while the Regular
		batch was never touched.
		"""
		se_recv, se_loss = self._receive(
			2.0, 3.0, owed=[("B-CUST", 10.0), ("B-REG", 10.0)]
		)
		self.assertEqual(self._by_batch(se_recv), {"B-CUST": 2.0})
		self.assertEqual(self._by_batch(se_loss), {"B-REG": 3.0})

	def test_pure_write_off_prefers_regular(self):
		"""``Tree Number.submit_tree`` settles leftovers with recv = 0."""
		(se_loss,) = self._receive(0.0, 4.0, owed=[("B-CUST", 10.0), ("B-REG", 10.0)])
		self.assertEqual(self._by_batch(se_loss), {"B-REG": 4.0})

	def test_pure_receive_prefers_customer(self):
		(se_recv,) = self._receive(6.0, 0.0, owed=[("B-CUST", 10.0), ("B-REG", 10.0)])
		self.assertEqual(self._by_batch(se_recv), {"B-CUST": 6.0})

	def test_loss_spills_to_customer_only_once_regular_is_exhausted(self):
		se_recv, se_loss = self._receive(
			1.0, 5.0, owed=[("B-CUST", 10.0), ("B-REG", 2.0)]
		)
		self.assertEqual(self._by_batch(se_recv), {"B-CUST": 1.0})
		self.assertEqual(self._by_batch(se_loss), {"B-REG": 2.0, "B-CUST": 3.0})

	def test_loss_on_customer_metal_raises_no_popup(self):
		with patch.object(tse.frappe, "msgprint") as msgprint:
			_se_recv, se_loss = self._receive(
				1.0, 5.0, owed=[("B-CUST", 10.0), ("B-REG", 2.0)]
			)
		self.assertEqual(self._by_batch(se_loss), {"B-REG": 2.0, "B-CUST": 3.0})
		msgprint.assert_not_called()

	def test_legs_never_double_book_the_same_batch_qty(self):
		se_recv, se_loss = self._receive(
			7.0, 4.0, owed=[("B-CUST", 8.0), ("B-REG", 5.0)]
		)
		taken = {}
		for se in (se_recv, se_loss):
			for batch, qty in self._by_batch(se).items():
				taken[batch] = taken.get(batch, 0) + qty
		self.assertLessEqual(taken["B-CUST"], 8.0)
		self.assertLessEqual(taken.get("B-REG", 0), 5.0)
		self.assertAlmostEqual(sum(taken.values()), 11.0, places=3)

	def test_shortfall_still_throws_before_anything_is_submitted(self):
		with self.assertRaises(frappe.ValidationError):
			self._receive(6.0, 4.0, owed=[("B-CUST", 3.0)])

	def test_single_owner_pool_is_unchanged(self):
		"""A tree with no customer metal allocates exactly as it always did."""
		se_recv, se_loss = self._receive(
			4.0,
			2.0,
			owed=[("B-1", 5.0), ("B-2", 5.0)],
			ownership={
				"B-1": ("Regular Stock", None),
				"B-2": ("Regular Stock", None),
			},
		)
		self.assertEqual(self._by_batch(se_recv), {"B-1": 4.0})
		self.assertEqual(self._by_batch(se_loss), {"B-1": 1.0, "B-2": 1.0})


class TestReceiveWithSubstituteBatch(IntegrationTestCase):
	"""End-to-end through ``receive_material`` when the tree's own batch has been consumed.

	The production case this exists for: KGJPL-TR-26-00015 held 255.37 g of ledger pending against
	a batch that seventeen trees had shared and the casting draws had taken to exactly zero, so
	every Receive AND the ``submit_tree`` write-off threw for good. The tree's own metal must still
	be returned first; only the remainder may come from a same-ownership-tier batch.
	"""

	OWN = {
		"B-MINE": ("Regular Stock", None),
		"B-SUB": ("Regular Stock", None),
		"B-SUB2": ("Regular Stock", None),
		"B-CUST": ("Customer Goods", "MHCU0012"),
	}

	def _tree(self, issue=20.0):
		return _new_tree(
			material_details=[
				{
					"item_code": "GOLD-18KT",
					"issue_qty": issue,
					"receive_qty": 0,
					"loss_qty": 0,
					"pending_qty": issue,
				}
			]
		)

	def _receive(self, recv, loss, owed, fallback=None, ownership=None):
		with patch.object(tse.frappe, "get_cached_value", return_value="CO"):
			return _run(
				tse.receive_material,
				self._tree(),
				[{"item_code": "GOLD-18KT", "receive_qty": recv, "loss_qty": loss}],
				owed=owed,
				ownership=self.OWN if ownership is None else ownership,
				fallback=fallback,
			)

	@staticmethod
	def _by_batch(se):
		out = {}
		for row in se.items:
			if not getattr(row, "s_warehouse", None):
				continue  # produce row of the loss pair
			out[row.batch_no] = out.get(row.batch_no, 0) + row.qty
		return out

	def test_a_fully_consumed_own_pool_can_still_receive(self):
		"""KGJPL-TR-26-00015 itself: own pool empty, same-tier metal at the warehouse."""
		(se_recv,) = self._receive(5.0, 0.0, owed=[], fallback=[("B-SUB", 388.608)])
		self.assertEqual(self._by_batch(se_recv), {"B-SUB": 5.0})

	def test_the_trees_own_batch_is_exhausted_before_any_substitute(self):
		(se_recv,) = self._receive(
			5.0, 0.0, owed=[("B-MINE", 2.0)], fallback=[("B-SUB", 100.0)]
		)
		self.assertEqual(self._by_batch(se_recv), {"B-MINE": 2.0, "B-SUB": 3.0})

	def test_substitution_is_capped_at_the_need_not_the_available_pool(self):
		(se_recv,) = self._receive(5.0, 0.0, owed=[], fallback=[("B-SUB", 9999.0)])
		self.assertAlmostEqual(sum(self._by_batch(se_recv).values()), 5.0, places=3)

	def test_no_same_tier_metal_still_throws(self):
		with self.assertRaises(frappe.ValidationError):
			self._receive(5.0, 0.0, owed=[], fallback=[])

	def test_submit_tree_write_off_can_use_a_substitute(self):
		"""``submit_tree`` settles leftovers with recv = 0 through this same allocator.

		Before the fallback existed, a tree whose batch was consumed could not even be closed.
		"""
		(se_loss,) = self._receive(0.0, 4.0, owed=[], fallback=[("B-SUB", 50.0)])
		self.assertEqual(self._by_batch(se_loss), {"B-SUB": 4.0})

	def test_substitute_rows_carry_the_batch_ownership_across(self):
		(se_recv,) = self._receive(5.0, 0.0, owed=[], fallback=[("B-SUB", 50.0)])
		(row,) = [r for r in se_recv.items if getattr(r, "s_warehouse", None)]
		self.assertEqual(row.batch_no, "B-SUB")
		self.assertEqual(row.inventory_type, "Regular Stock")
		# _append_item only stamps `customer` when the batch has one — company metal must not
		# carry a stray customer across the substitution.
		self.assertIsNone(getattr(row, "customer", None))

	def test_both_legs_share_one_extended_pool_without_double_booking(self):
		se_recv, se_loss = self._receive(
			3.0, 2.0, owed=[("B-MINE", 1.0)], fallback=[("B-SUB", 4.0)]
		)
		taken = {}
		for se in (se_recv, se_loss):
			for batch, qty in self._by_batch(se).items():
				taken[batch] = taken.get(batch, 0) + qty
		self.assertLessEqual(taken["B-MINE"], 1.0)
		self.assertLessEqual(taken["B-SUB"], 4.0)
		self.assertAlmostEqual(sum(taken.values()), 5.0, places=3)

	def test_a_sufficient_own_pool_never_consults_the_fallback(self):
		"""No behaviour change for the ordinary case — the fallback is not even called."""
		with patch.object(tse, "_tree_fallback_batches") as fb:
			with patch.object(tse.frappe, "get_cached_value", return_value="CO"):
				_run(
					tse.receive_material,
					self._tree(),
					[
						{
							"item_code": "GOLD-18KT",
							"receive_qty": 4.0,
							"loss_qty": 0,
						}
					],
					owed=[("B-MINE", 10.0)],
					ownership=self.OWN,
				)
		fb.assert_not_called()


class TestRowTreeName(IntegrationTestCase):
	"""``tree_casting.row_tree_name`` — provenance without the metal-item resolution.

	Split out of ``_row_tree_and_item`` so a caller that only needs the tree (stamping a Stock
	Entry) neither pays for ``get_item_from_attribute`` nor inherits its failure modes on a work
	order with incomplete metal attributes.
	"""

	def test_no_work_order_means_no_tree(self):
		self.assertIsNone(
			tree_casting.row_tree_name(SimpleNamespace(manufacturing_work_order=None))
		)

	def test_pinned_row_value_wins_without_touching_the_work_order(self):
		"""No DB call at all when the row already carries the tree."""
		row = SimpleNamespace(
			manufacturing_work_order="MWO-1", tree_number="TREE-PINNED"
		)
		with patch.object(tree_casting.frappe, "get_cached_value") as gcv:
			self.assertEqual(tree_casting.row_tree_name(row), "TREE-PINNED")
		gcv.assert_not_called()

	def test_falls_back_to_the_work_order(self):
		"""The live case at stamping time: pin_tree_numbers_on_receive has not run yet."""
		row = SimpleNamespace(manufacturing_work_order="MWO-1", tree_number=None)
		with patch.object(
			tree_casting.frappe, "get_cached_value", return_value="TREE-FROM-MWO"
		):
			self.assertEqual(tree_casting.row_tree_name(row), "TREE-FROM-MWO")

	def test_no_tree_anywhere_returns_none(self):
		row = SimpleNamespace(manufacturing_work_order="MWO-1", tree_number=None)
		with patch.object(tree_casting.frappe, "get_cached_value", return_value=None):
			self.assertIsNone(tree_casting.row_tree_name(row))

	def test_does_not_resolve_the_metal_item(self):
		"""A work order whose attributes cannot resolve must still yield its tree."""
		row = SimpleNamespace(manufacturing_work_order="MWO-1", tree_number="TREE-1")
		with patch.object(
			tree_casting, "_metal_item", side_effect=AssertionError("must not run")
		):
			self.assertEqual(tree_casting.row_tree_name(row), "TREE-1")

	def test_a_missing_work_order_degrades_to_none_instead_of_raising(self):
		"""Stamping provenance must never abort an otherwise-valid Receive."""
		row = SimpleNamespace(manufacturing_work_order="GONE", tree_number=None)
		with patch.object(tree_casting.frappe, "get_cached_value", return_value=None):
			self.assertIsNone(tree_casting.row_tree_name(row))


class TestCancelTreeStockEntriesOwnership(IntegrationTestCase):
	"""``cancel_tree_stock_entries`` must not reach the Employee IR's own entries.

	Regression origin: once ``_stamp_se_header`` began stamping ``custom_tree_number``, the tree's
	reversal filter (``custom_tree_number`` + ``auto_created``) started matching the casting IR's
	injection and loss entries too — which ``cancel_injections_for_eir`` already owns. Reversing a
	tree would have double-cancelled another document's postings.
	"""

	def test_filter_excludes_employee_ir_owned_entries(self):
		with patch.object(tse.frappe.db, "get_all", return_value=[]) as ga:
			tse.cancel_tree_stock_entries(SimpleNamespace(name="TREE-1"))
		filters = ga.call_args[0][1]
		self.assertEqual(filters["custom_tree_number"], "TREE-1")
		self.assertEqual(filters["auto_created"], 1)
		self.assertEqual(filters["docstatus"], 1)
		self.assertEqual(filters["employee_ir"], ["in", ["", None]])

	def test_accepts_a_plain_tree_name(self):
		with patch.object(tse.frappe.db, "get_all", return_value=[]) as ga:
			tse.cancel_tree_stock_entries("TREE-2")
		self.assertEqual(ga.call_args[0][1]["custom_tree_number"], "TREE-2")


class TestSingleTreeOrNone(IntegrationTestCase):
	"""``single_tree_or_none`` — one Link can only tell the truth when every row agrees.

	Four call sites state this rule (the draft resolve, the submit pin, the combined loss SE
	stamp and the client-side header); they share this one so they cannot drift.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	def test_no_rows_is_no_tree(self):
		self.assertIsNone(tree_casting.single_tree_or_none([]))

	def test_one_tree_is_that_tree(self):
		self.assertEqual(
			tree_casting.single_tree_or_none(["TREE-1", "TREE-1"]), "TREE-1"
		)

	def test_blanks_do_not_count_as_a_second_tree(self):
		self.assertEqual(
			tree_casting.single_tree_or_none([None, "TREE-1", ""]), "TREE-1"
		)

	def test_two_trees_abstain(self):
		self.assertIsNone(tree_casting.single_tree_or_none(["TREE-1", "TREE-2"]))


class TestResolveReceiveTreeNumbers(IntegrationTestCase):
	"""A casting Receive shows its tree while it is still a DRAFT.

	Re-resolved from the work order on every save, never accumulated: nothing is pinned until
	submit, so a value already on the row is only ever an EARLIER save's answer and keeping it
	would let the receive draw from a tree the work order has since left.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	def _resolve(self, rows, typ="Receive", casting=True):
		"""rows: [(mwo, row_tree_number, live_mwo_tree_number)]."""
		eir = _EIRDoc(
			name="EIR-1",
			operation="Casting",
			type=typ,
			tree_number="TREE-STALE",
			employee_ir_operations=[
				_EIROpRow(manufacturing_work_order=mwo, tree_number=row_tree)
				for mwo, row_tree, _live in rows
			],
		)
		live = [
			[mwo, live_tree] for mwo, _row_tree, live_tree in rows if mwo is not None
		]

		with (
			patch.object(
				tree_casting.frappe.db, "get_value", return_value=1 if casting else 0
			),
			patch.object(tree_casting.frappe, "get_all", return_value=live) as ga,
		):
			tree_casting.resolve_receive_tree_numbers(eir)

		self.get_all = ga
		return eir

	def test_each_row_takes_the_tree_from_its_work_order(self):
		eir = self._resolve(
			[("MWO-A", None, "TREE-0001"), ("MWO-B", None, "TREE-0002")]
		)
		self.assertEqual(
			[row.tree_number for row in eir.employee_ir_operations],
			["TREE-0001", "TREE-0002"],
		)

	def test_a_stale_row_value_is_overwritten(self):
		"""The re-issue case: the work order has moved on and the row must follow it."""
		eir = self._resolve([("MWO-A", "TREE-OLD", "TREE-NEW")])
		self.assertEqual(eir.employee_ir_operations[0].tree_number, "TREE-NEW")

	def test_a_work_order_on_no_tree_clears_the_row(self):
		"""What the operator sees after the casting Issue was cancelled underneath them."""
		eir = self._resolve([("MWO-A", "TREE-0001", None)])
		self.assertIsNone(eir.employee_ir_operations[0].tree_number)

	def test_a_row_without_a_work_order_resolves_to_nothing(self):
		eir = self._resolve([(None, "TREE-0001", None)])
		self.assertIsNone(eir.employee_ir_operations[0].tree_number)

	def test_one_tree_fills_the_header(self):
		eir = self._resolve(
			[("MWO-A", None, "TREE-0001"), ("MWO-B", None, "TREE-0001")]
		)
		self.assertEqual(eir.tree_number, "TREE-0001")

	def test_several_trees_leave_the_header_blank(self):
		eir = self._resolve(
			[("MWO-A", None, "TREE-0001"), ("MWO-B", None, "TREE-0002")]
		)
		self.assertIsNone(eir.tree_number)

	def test_an_emptied_grid_returns_the_header_to_blank(self):
		"""Unlike the submit pin, the draft path must be able to CLEAR the header: a draft
		loses rows as well as gaining them."""
		eir = self._resolve([])
		self.assertIsNone(eir.tree_number)

	def test_an_issue_is_untouched(self):
		"""An Issue's tree does not exist until submit, and on a re-issue the work order still
		points at the PREVIOUS one -- filling it here would show last round's tree."""
		eir = self._resolve([("MWO-A", None, "TREE-0001")], typ="Issue")
		self.assertIsNone(eir.employee_ir_operations[0].tree_number)

	def test_an_issue_does_not_read_the_work_orders(self):
		self._resolve([("MWO-A", None, "TREE-0001")], typ="Issue")
		self.get_all.assert_not_called()

	def test_a_non_casting_receive_is_untouched(self):
		eir = self._resolve([("MWO-A", None, "TREE-0001")], casting=False)
		self.assertIsNone(eir.employee_ir_operations[0].tree_number)

	def test_the_whole_grid_is_read_in_one_query(self):
		"""This runs on every save of a document that routinely carries dozens of rows."""
		self._resolve(
			[
				("MWO-A", None, "TREE-0001"),
				("MWO-B", None, "TREE-0001"),
				("MWO-C", None, "TREE-0002"),
			]
		)
		self.assertEqual(self.get_all.call_count, 1)


class TestValidateSingleCastingTree(IntegrationTestCase):
	"""One Employee IR = one casting tree, enforced on the Receive side.

	``employee_ir.js`` refuses the code at the scanner, but every other way a row can appear --
	the Get Operations dialog, a grid bulk edit, Data Import, the REST API -- reaches the server
	unguarded. This is the twin that actually enforces the rule, the same relationship the
	duplicate-work-order check has with ``validation_utils.validate_duplication_and_gr_wt``.

	Placed after TestResolveReceiveTreeNumbers because that function produces the row values
	this one judges, and ``EmployeeIR.validate`` runs them in exactly that order.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	def _validate(self, row_trees, typ="Receive", casting=True, docstatus=0):
		"""Run the guard over one row per entry in `row_trees`."""
		eir = _EIRDoc(
			name="EIR-1",
			operation="Casting",
			type=typ,
			docstatus=docstatus,
			employee_ir_operations=[
				_EIROpRow(manufacturing_work_order="MWO-%d" % i, tree_number=tree)
				for i, tree in enumerate(row_trees)
			],
		)
		with patch.object(
			tree_casting.frappe.db, "get_value", return_value=1 if casting else 0
		):
			tree_casting.validate_single_casting_tree(eir)
		return eir

	def test_one_tree_passes(self):
		self._validate(["TREE-0001", "TREE-0001"])  # no throw

	def test_two_trees_on_one_receive_are_rejected(self):
		with self.assertRaises(ValidationError):
			self._validate(["TREE-0001", "TREE-0002"])

	def test_the_message_names_both_work_orders_and_both_trees(self):
		"""The text IS the user-visible contract -- it has to say which row to take off."""
		with self.assertRaises(ValidationError) as cm:
			self._validate(["TREE-0001", "TREE-0002"])
		message = str(cm.exception)
		for token in ("MWO-0", "MWO-1", "TREE-0001", "TREE-0002"):
			self.assertIn(token, message)

	def test_it_names_the_first_disagreement_not_the_last(self):
		with self.assertRaises(ValidationError) as cm:
			self._validate(["TREE-0001", "TREE-0001", "TREE-0002"])
		message = str(cm.exception)
		self.assertIn("MWO-2", message)
		self.assertIn("MWO-0", message)

	def test_rows_without_a_tree_are_not_a_second_tree(self):
		"""Get Operations deliberately resolves no tree, so its rows arrive blank and stay
		blank until the next save; throwing on those would block the repair."""
		self._validate(["TREE-0001", None, "TREE-0001"])  # no throw

	def test_a_receive_on_no_tree_at_all_passes(self):
		"""Work orders from before the Tree Number feature, or whose Issue was cancelled
		underneath the operator."""
		self._validate([None, None])  # no throw

	def test_an_issue_is_untouched(self):
		"""``create_tree_on_issue`` mints ONE tree for the whole document at submit, so an
		Issue is one-tree by construction; until then its rows still carry last round's."""
		self._validate(["TREE-0001", "TREE-0002"], typ="Issue")  # no throw

	def test_a_non_casting_receive_may_still_span_trees(self):
		"""``row_tree_name`` falls back to ``MWO.tree_number``, which survives past casting, so
		a finding repack legitimately draws from trees its own operation flag says nothing about
		(``finding_repack.lock_finding_repack_trees``). Casting's rule must not leak onto it."""
		self._validate(["TREE-0001", "TREE-0002"], casting=False)  # no throw

	def test_the_guard_also_runs_on_the_submit_save(self):
		"""NOT gated on docstatus, deliberately: ``before_validate`` returns early on
		``docstatus != 0`` and ``submit()`` sets docstatus BEFORE saving, so a draft assembled
		before this rule shipped must not walk past it by being submitted without an
		intervening save."""
		with self.assertRaises(ValidationError):
			self._validate(["TREE-0001", "TREE-0002"], docstatus=1)

	def tearDown(self):
		return super().tearDown()


class TestDraftResolveMatchesTheSubmitPin(IntegrationTestCase):
	"""The display fix must not move a gram.

	Whatever the draft resolve writes is exactly what ``_row_tree_and_item`` would have answered
	from the work order, so every submit-time consumer -- the pin, the draw, the cancel reversal
	-- sees identical values whether or not validate ran.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	def _eir(self):
		# is_raw_material / subcontracting are what open tree_draw_by_tree's guards: without
		# the injection no metal leaves the MSL pool and the draw is empty for both arms of
		# the comparison, which would make the test pass without proving anything.
		return _EIRDoc(
			name="EIR-1",
			operation="Casting",
			type="Receive",
			is_raw_material=1,
			subcontracting="No",
			employee_ir_operations=[
				_EIROpRow(
					manufacturing_work_order="MWO-A",
					gross_wt=10.0,
					received_gross_wt=12.0,
				),
				_EIROpRow(
					manufacturing_work_order="MWO-B",
					gross_wt=10.0,
					received_gross_wt=11.0,
				),
			],
		)

	def _resolve(self, eir):
		with (
			patch.object(tree_casting.frappe.db, "get_value", return_value=1),
			patch.object(
				tree_casting.frappe,
				"get_all",
				return_value=[["MWO-A", "TREE-0001"], ["MWO-B", "TREE-0001"]],
			),
		):
			tree_casting.resolve_receive_tree_numbers(eir)

	def _draw(self, eir):
		mwos = {
			"MWO-A": _FakeMWO("MWO-A", tree_number="TREE-0001"),
			"MWO-B": _FakeMWO("MWO-B", tree_number="TREE-0001"),
		}
		with (
			patch.object(
				tree_casting.frappe,
				"get_cached_doc",
				side_effect=lambda _dt, name: mwos[name],
			),
			patch.object(tree_casting, "_metal_item", return_value="GOLD-18KT"),
			patch.object(tree_casting, "_se_precision", return_value=3),
			patch.object(tree_casting, "_pending_eps", return_value=0.0005),
		):
			return tree_casting.tree_draw_by_tree(eir)

	def test_the_submit_pin_writes_nothing_after_a_resolve(self):
		eir = self._eir()
		self._resolve(eir)
		for row in eir.employee_ir_operations:
			row.db_set = MagicMock()
		eir.db_set = MagicMock()

		tree_casting.pin_tree_numbers_on_receive(eir)

		for row in eir.employee_ir_operations:
			row.db_set.assert_not_called()

	def test_the_header_pin_agrees_with_the_draft_header(self):
		eir = self._eir()
		self._resolve(eir)
		self.assertEqual(eir.tree_number, "TREE-0001")

	def test_the_draw_is_identical_with_and_without_the_resolve(self):
		without = self._draw(self._eir())

		resolved = self._eir()
		self._resolve(resolved)
		with_resolve = self._draw(resolved)

		self.assertEqual(with_resolve, without)
		self.assertEqual(with_resolve, {"TREE-0001": {"GOLD-18KT": 3.0}})


class TestScrubDraftTreeStamps(IntegrationTestCase):
	"""Cancelling a casting Issue must clear the tree off OTHER documents' drafts first.

	A draft Receive resolves its tree on every save, and the cancel force-deletes the tree --
	which bypasses frappe's own link check. ``_validate_links`` runs BEFORE ``validate``, so a
	left-behind stamp could never be re-resolved away: the draft's next save would die on
	"Could not find ... Tree Number", on a read_only field nobody can clear by hand.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	def _statements(self):
		return [call.args[0] for call in self.sql.call_args_list]

	_cancel = TestUnlinkTreeOnIssueCancel._cancel

	def test_both_the_rows_and_the_headers_are_scrubbed(self):
		self._cancel([("MWO-A", "TREE-0001", "TREE-0001")])
		statements = self._statements()
		self.assertEqual(len(statements), 2)
		self.assertIn("tabEmployee IR Operation", statements[0])
		# The header sweep touches the parent table ONLY -- the rows are the other statement's
		# job, and one UPDATE cannot scope both to docstatus 0.
		self.assertNotIn("Operation", statements[1])

	def test_the_scrub_names_the_tree_being_deleted(self):
		self._cancel([("MWO-A", "TREE-0001", "TREE-0001")])
		for call in self.sql.call_args_list:
			self.assertEqual(call.args[1], {"tree": "TREE-0001"})

	def test_the_scrub_is_scoped_to_drafts(self):
		"""A SUBMITTED receive's stamp is the pin its own cancel reverses against."""
		self._cancel([("MWO-A", "TREE-0001", "TREE-0001")])
		for statement in self._statements():
			self.assertIn("docstatus = 0", statement)

	def test_the_scrub_runs_before_the_tree_is_deleted(self):
		"""Ordering is the whole point: once the tree is gone the drafts are unsaveable."""
		self._cancel([("MWO-A", "TREE-0001", "TREE-0001")])
		self.assertEqual(self.order, ["sql", "sql", "delete_doc"])

	def test_a_non_casting_cancel_scrubs_nothing(self):
		self._cancel([("MWO-A", None, None)], casting=False)
		self.sql.assert_not_called()

	INDEX = "manufacturing_work_order_index"

	def test_a_locking_read_covers_the_issues_own_work_orders(self):
		"""A draft stamped while this cancel waited on its block is newer than its snapshot:
		only a locking read sees it, and only the Issue's work orders can carry this tree."""
		self._cancel(
			[("MWO-B", "TREE-0001", "TREE-0001"), ("MWO-A", "TREE-0001", "TREE-0001")],
			draft_index=self.INDEX,
		)
		locking = [
			call
			for call in self.sql.call_args_list
			if "LOCK IN SHARE MODE NOWAIT" in call.args[0]
		]
		self.assertEqual(len(locking), 1)
		self.assertIn(f"FORCE INDEX (`{self.INDEX}`)", locking[0].args[0])
		self.assertEqual(
			locking[0].args[1], {"mwos": ["MWO-A", "MWO-B"], "tree": "TREE-0001"}
		)

	def test_rows_found_only_by_the_locking_read_are_cleared_with_their_header(self):
		def answer(query):
			if "LOCK IN SHARE MODE NOWAIT" in query:
				return [("ROW-NEW", "EIR-NEW")]
			return None

		self._cancel(
			[("MWO-A", "TREE-0001", "TREE-0001")], draft_index=self.INDEX, answer=answer
		)
		updates = [
			call
			for call in self.sql.call_args_list
			if call.args[0].lstrip().startswith("UPDATE")
		]
		self.assertEqual(len(updates), 2)
		self.assertEqual(updates[0].args[1]["names"], ["ROW-NEW"])
		self.assertEqual(updates[1].args[1]["names"], ["EIR-NEW"])
		for call in updates:
			self.assertIn("docstatus = 0", call.args[0])

	def test_a_row_being_written_right_now_is_busy_not_skipped(self):
		from jewellery_erpnext.jewellery_erpnext.doc_events.current_operation_guard import (
			WorkOrderBusyError,
		)

		def answer(query):
			if "LOCK IN SHARE MODE NOWAIT" in query:
				raise frappe.QueryTimeoutError("lock wait")
			return None

		with self.assertRaises(WorkOrderBusyError):
			self._cancel(
				[("MWO-A", "TREE-0001", "TREE-0001")],
				draft_index=self.INDEX,
				answer=answer,
			)

	def test_without_the_index_only_the_plain_reads_run(self):
		self._cancel([("MWO-A", "TREE-0001", "TREE-0001")], draft_index=None)
		self.assertFalse(
			any("LOCK IN SHARE MODE" in statement for statement in self._statements())
		)


# ---------------------------------------------------------------------------
# Manufacturing Operation carries the casting tree
# ---------------------------------------------------------------------------
class _MopRow(_EIROpRow):
	"""An Employee IR Operation row that also names its Manufacturing Operation."""


class TestMopCarriesTheTree(IntegrationTestCase):
	"""The casting Issue stamps ``Manufacturing Operation.tree_number``; cancelling clears it.

	Submit Tree reads that stamp to tell whether the casting work behind a tree is Finished.
	The stamp is scoped to the tree being deleted, like the row and work order clears.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	def _issue(self, operations, casting=True):
		mwos = {
			f"MWO-{op}": _MWODoc(
				name=f"MWO-{op}",
				metal_type="Gold",
				metal_touch="22KT",
				metal_purity="91.9",
				metal_colour="Yellow",
				metal_weight=1.0,
				gross_wt=0.0,
			)
			for op in operations
		}
		eir = _EIRDoc(
			name="EIR-1",
			company="C",
			manufacturer="M",
			department="Waxing",
			operation="Casting",
			employee="E",
			employee_ir_operations=[
				_MopRow(
					manufacturing_work_order=f"MWO-{op}",
					manufacturing_operation=f"MOP-{op}",
				)
				for op in operations
			],
		)
		fake_tree = _FakeTreeDoc()

		def fake_get_value(doctype, name, field, *a, **k):
			if doctype == "Department Operation":
				return 1 if casting else 0
			return None

		with (
			patch.object(
				tree_casting.frappe.db, "get_value", side_effect=fake_get_value
			),
			patch.object(
				tree_casting.frappe, "get_cached_doc", side_effect=lambda dt, n: mwos[n]
			),
			patch.object(tree_casting.frappe, "new_doc", return_value=fake_tree),
			patch.object(
				tree_casting, "get_item_from_attribute", return_value="M-G-22KT-91.9-Y"
			),
			patch.object(tree_casting.frappe.db, "set_value") as set_value,
		):
			tree_casting.create_tree_on_issue(eir)

		self.mop_writes = [
			c
			for c in set_value.call_args_list
			if c.args[0] == "Manufacturing Operation"
		]
		return fake_tree

	def test_every_casting_mop_is_stamped_with_the_new_tree(self):
		tree = self._issue(["A", "B"])
		self.assertEqual(
			sorted((c.args[1], c.args[2], c.args[3]) for c in self.mop_writes),
			[
				("MOP-A", "tree_number", tree.name),
				("MOP-B", "tree_number", tree.name),
			],
		)

	def test_a_non_casting_issue_stamps_no_mop(self):
		self._issue(["A"], casting=False)
		self.assertEqual(self.mop_writes, [])

	def _cancel(self, mop_tree, tree_name="TREE-0001"):
		from jewellery_erpnext.jewellery_erpnext.doc_events import (
			current_operation_guard,
		)
		from jewellery_erpnext.jewellery_erpnext.doctype.tree_number.doc_events import (
			tree_stock_entry,
		)

		eir = _EIRDoc(
			name="EIR-1",
			operation="Casting",
			tree_number=tree_name,
			employee_ir_operations=[
				_MopRow(
					manufacturing_work_order="MWO-A",
					manufacturing_operation="MOP-A",
					tree_number=tree_name,
				)
			],
		)
		tree = SimpleNamespace(
			name=tree_name,
			status="Issued",
			material_details=[SimpleNamespace(receive_qty=0.0, loss_qty=0.0)],
		)

		def fake_get_value(doctype, name, field, *a, **k):
			if doctype == "Department Operation":
				return 1
			if doctype == "Tree Number":
				return tree_name
			if doctype == "Manufacturing Operation":
				return mop_tree
			if doctype == "Manufacturing Work Order":
				return tree_name
			return None

		with (
			patch.object(
				tree_casting.frappe.db, "get_value", side_effect=fake_get_value
			),
			patch.object(tree_casting.frappe, "get_doc", return_value=tree),
			patch.object(tree_casting.frappe.db, "set_value") as set_value,
			patch.object(tree_casting.frappe.db, "sql"),
			patch.object(tree_casting.frappe, "delete_doc"),
			patch.object(tree_stock_entry, "cancel_tree_stock_entries"),
			patch.object(
				current_operation_guard, "_draft_index_name", return_value=None
			),
		):
			tree_casting.unlink_tree_on_issue_cancel(eir)

		return [
			c
			for c in set_value.call_args_list
			if c.args[0] == "Manufacturing Operation"
		]

	def test_cancel_clears_the_mop_stamp(self):
		writes = self._cancel(mop_tree="TREE-0001")
		self.assertEqual(
			[(c.args[1], c.args[2], c.args[3]) for c in writes],
			[("MOP-A", "tree_number", None)],
		)

	def test_cancel_leaves_a_mop_re_stamped_onto_a_newer_tree(self):
		self.assertEqual(self._cancel(mop_tree="TREE-0002"), [])


# ---------------------------------------------------------------------------
# Department Operation "Allow loss on Tree number"
# ---------------------------------------------------------------------------
class TestTreeLossCap(IntegrationTestCase):
	"""Loss on a tree cannot pass Department Operation.allow_loss_on_tree_number (grams).

	The cap covers the whole tree -- loss already booked on every row plus this call's -- and
	0 / blank means no limit. Submit Tree's write-off goes through receive_material, so it is
	held to the same cap.
	"""

	@classmethod
	def setUpClass(cls):
		pass

	def setUp(self):
		super().setUp()
		patcher = patch.object(frappe, "get_all", return_value=[])
		patcher.start()
		self.addCleanup(patcher.stop)

	def _tree(self, booked_loss=0.0, issue=10.0, receive=0.0):
		tree = _new_tree(
			material_details=[
				{
					"item_code": "GOLD-18KT",
					"issue_qty": issue,
					"receive_qty": receive,
					"loss_qty": booked_loss,
					"pending_qty": issue - receive - booked_loss,
				}
			]
		)
		tree.operation = "Casting"
		return tree

	def _cap(self, allowed):
		return patch.object(tse, "_tree_loss_allowed", return_value=float(allowed or 0))

	def _receive(self, tree, allowed, receive=0.0, loss=0.0):
		with self._cap(allowed):
			return _run(
				tse.receive_material,
				tree,
				[{"item_code": "GOLD-18KT", "receive_qty": receive, "loss_qty": loss}],
			)

	def test_loss_above_the_cap_is_refused(self):
		with self.assertRaises(ValidationError) as ctx:
			self._receive(self._tree(), allowed=5.0, loss=6.0)
		self.assertIn("5", str(ctx.exception))

	def test_loss_already_booked_counts_toward_the_cap(self):
		with self.assertRaises(ValidationError):
			self._receive(self._tree(booked_loss=3.0), allowed=5.0, loss=3.0)

	def test_loss_exactly_at_the_cap_is_allowed(self):
		fakes = self._receive(self._tree(booked_loss=2.0), allowed=5.0, loss=3.0)
		self.assertEqual(len(fakes), 1)

	def test_no_cap_means_no_limit(self):
		for allowed in (0, 0.0, None):
			fakes = self._receive(self._tree(), allowed=allowed, loss=9.0)
			self.assertEqual(len(fakes), 1)

	def test_a_receive_without_loss_is_never_capped(self):
		fakes = self._receive(self._tree(booked_loss=5.0), allowed=5.0, receive=4.0)
		self.assertEqual(len(fakes), 1)

	def test_a_tree_with_no_operation_has_no_cap(self):
		tree = self._tree()
		tree.operation = None
		with patch.object(tse.frappe.db, "get_value") as get_value:
			self.assertEqual(tse._tree_loss_allowed(tree), 0.0)
		get_value.assert_not_called()

	def test_the_cap_is_read_from_the_trees_operation(self):
		with patch.object(tse.frappe.db, "get_value", return_value=4.5) as get_value:
			self.assertEqual(tse._tree_loss_allowed(self._tree()), 4.5)
		get_value.assert_called_once_with(
			"Department Operation", "Casting", "allow_loss_on_tree_number"
		)

	def test_nothing_is_posted_when_the_cap_refuses(self):
		tree = self._tree()
		with (
			patch.object(tse.frappe, "new_doc") as new_doc,
			patch.object(tse.frappe, "has_permission", return_value=True),
			self._cap(1.0),
			self.assertRaises(ValidationError),
		):
			tse.receive_material(
				tree, [{"item_code": "GOLD-18KT", "receive_qty": 0.0, "loss_qty": 2.0}]
			)
		new_doc.assert_not_called()

	def test_submit_tree_write_off_is_held_to_the_cap(self):
		# Partially received: 7 g pending would be written off as loss, past a 5 g cap.
		tree = self._tree(issue=10.0, receive=3.0)
		with (
			patch.object(frappe, "has_permission", return_value=True),
			self._cap(5.0),
			self.assertRaises(ValidationError),
		):
			_run(tree.submit_tree)
		self.assertNotEqual(tree.status, "Submitted")

	def test_submit_tree_write_off_within_the_cap_locks_the_tree(self):
		tree = self._tree(issue=10.0, receive=3.0)
		with patch.object(frappe, "has_permission", return_value=True), self._cap(7.0):
			_run(tree.submit_tree)
		self.assertEqual(tree.status, "Submitted")


class TestThrowTreeShortfall(IntegrationTestCase):
	"""``_throw_tree_shortfall`` -- the message must say what IS available and which metal at the
	warehouse belongs to someone else, so a short Receive is not mistaken for missing stock."""

	MSL = "EMP-MSL"
	REG = ("Regular Stock", None)
	CUST1 = ("Customer Goods", "CUST-1")

	def _throw(self, pool, warehouse, issued, need=10.0, shortfall=4.0):
		"""``warehouse`` is ``{batch: (qty, ownership)}``; ``issued`` the tree's own batches."""

		def _priority(batch_nos, with_no_wastage=False):
			return {
				b: frappe._dict(
					inventory_type=warehouse[b][1][0],
					customer=warehouse[b][1][1],
					creation="",
					no_wastage=False,
				)
				for b in batch_nos or []
			}

		rows = [frappe._dict(batch_no=b, qty=q) for b, (q, _o) in warehouse.items()]
		with (
			patch.object(tse, "_tree_issued_batches", return_value=list(issued)),
			patch.object(tse, "_pending_eps", return_value=0.0005),
			patch.object(tse, "batch_priority_map", side_effect=_priority),
			patch.object(frappe.db, "sql", return_value=rows),
			# The batch-wise table has its own suite (test_tree_batch_balance); the blanket sql
			# patch above would feed it warehouse rows for every query it makes.
			patch.object(tse, "_batch_wise_section", return_value=""),
		):
			with self.assertRaises(ValidationError) as ctx:
				tse._throw_tree_shortfall(
					SimpleNamespace(name="TREE-1"),
					"GOLD-22KT",
					self.MSL,
					need,
					shortfall,
					pool,
					3,
				)
		return str(ctx.exception)

	def test_message_states_the_available_qty_and_the_other_owner_batch(self):
		msg = self._throw(
			pool=[("B-OWN", 6.0)],
			warehouse={"B-OWN": (6.0, self.REG), "B-CUST": (50.0, self.CUST1)},
			issued=["B-OWN"],
		)
		self.assertIn("short by 4.0", msg)
		self.assertIn("Only 6.0 of metal", msg)
		self.assertIn("B-OWN: 6.0", msg)
		self.assertIn(
			"holds 50.0 in 1 batch(es) under a different ownership (Customer Goods / CUST-1)",
			msg,
		)
		self.assertNotIn("already been consumed", msg)

	def test_other_owner_metal_is_one_total_not_a_batch_list(self):
		"""KGJPL-TR-26-00515: nine Regular Stock batches beside one customer batch were each named
		in the message; a total per ownership says the same without the wall of names."""
		warehouse = {"B-OWN": (0.0, self.CUST1)}
		warehouse.update({f"B-REG-{i}": (1.5, self.REG) for i in range(9)})
		msg = self._throw(pool=[], warehouse=warehouse, issued=["B-OWN"])
		self.assertIn(
			"holds 13.5 in 9 batch(es) under a different ownership (Regular Stock)", msg
		)
		self.assertNotIn("B-REG-", msg)

	def test_same_ownership_batch_is_not_called_a_different_ownership(self):
		"""A batch of the tree's own tier that the pool left out is reported as such -- never as
		foreign, and never hidden behind "nothing of this tree's ownership is left"."""
		msg = self._throw(
			pool=[("B-OWN", 6.0)],
			warehouse={"B-OWN": (6.0, self.REG), "B-SAME": (9.0, self.REG)},
			issued=["B-OWN"],
		)
		self.assertNotIn("different ownership", msg)
		self.assertNotIn("No further metal", msg)
		self.assertIn("of this tree's ownership that could not be allocated", msg)
		self.assertIn("B-SAME: 9.0 (Regular Stock)", msg)

	def test_other_and_same_owner_batches_are_listed_separately(self):
		msg = self._throw(
			pool=[("B-OWN", 6.0)],
			warehouse={
				"B-OWN": (6.0, self.REG),
				"B-SAME": (9.0, self.REG),
				"B-CUST": (50.0, self.CUST1),
			},
			issued=["B-OWN"],
		)
		other = msg.index("different ownership")
		same = msg.index("could not be allocated")
		self.assertNotIn("B-CUST", msg)
		self.assertLess(other, same)
		self.assertLess(same, msg.index("B-SAME"))

	def test_nothing_else_in_the_warehouse(self):
		msg = self._throw(
			pool=[("B-OWN", 6.0)],
			warehouse={"B-OWN": (6.0, self.REG)},
			issued=["B-OWN"],
		)
		self.assertNotIn("different ownership", msg)
		self.assertIn("No further metal of this tree's ownership", msg)

	def test_unknown_tree_ownership_lists_nothing(self):
		"""No issue entries to read the tier from: say nothing rather than guess a difference."""
		msg = self._throw(
			pool=[],
			warehouse={"B-CUST": (50.0, self.CUST1)},
			issued=[],
		)
		self.assertNotIn("B-CUST", msg)
		self.assertNotIn("No further metal", msg)
		self.assertIn("Only 0.0 of metal", msg)

	def test_batch_names_are_html_escaped(self):
		msg = self._throw(
			pool=[("B<1>", 6.0)],
			warehouse={"B<1>": (6.0, self.REG)},
			issued=["B<1>"],
		)
		self.assertIn("B&lt;1&gt;: 6.0", msg)
		self.assertNotIn("B<1>", msg)
