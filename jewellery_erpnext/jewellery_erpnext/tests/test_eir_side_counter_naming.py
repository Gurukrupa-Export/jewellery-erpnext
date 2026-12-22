"""Side-counter naming for Employee IR Receive Stock Entries (site_config opt-in).

The unit classes mock every database touch. ``TestSideCounterOnDatabase`` uses real
connections and COMMITS (its own throwaway rule and series row, removed afterwards), so it
runs only under ``bench run-tests`` on a test site.
"""

import os
import random
import string
from unittest.mock import MagicMock, patch

import frappe
from frappe.core.doctype.document_naming_rule.document_naming_rule import (
	DocumentNamingRule,
)
from frappe.model import naming as frappe_naming
from frappe.tests import IntegrationTestCase
from frappe.utils import now_datetime

from jewellery_erpnext.jewellery_erpnext import lock_order
from jewellery_erpnext.jewellery_erpnext import side_counter_naming as scn
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir import (
	employee_ir as eir_mod,
)
from jewellery_erpnext.jewellery_erpnext.doctype.employee_ir.doc_events import (
	main_slip_inject,
	receive_naming,
)

HOOK = "jewellery_erpnext.jewellery_erpnext.side_counter_naming.name_from_side_counter"
PL = "Process Loss"


class _FakeSide:
	"""Stands in for the side ``Database``: records statements, answers the SELECTs."""

	def __init__(self, select_rows=((5,),), fail_on=None):
		self.select_rows = select_rows
		self.fail_on = fail_on
		self.statements = []
		self.commits = self.rollbacks = self.closes = self.connects = 0

	def connect(self):
		self.connects += 1

	def sql(self, query, values=()):
		self.statements.append((query, values))
		if self.fail_on and self.fail_on in query:
			raise self.fail_exc
		if query.lstrip().upper().startswith("SELECT"):
			return self.select_rows
		return ()

	def commit(self):
		self.commits += 1

	def rollback(self):
		self.rollbacks += 1

	def close(self):
		self.closes += 1


class _SCNTestCase(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		frappe.flags.pop(scn.SCOPE_FLAG, None)
		frappe.flags.pop(lock_order.PLANNED_COUNTERS_FLAG, None)
		self.addCleanup(frappe.flags.pop, scn.SCOPE_FLAG, None)
		self.addCleanup(frappe.flags.pop, lock_order.PLANNED_COUNTERS_FLAG, None)

	def _counter(self, side, wait=7):
		counter = scn.SideCounter(wait)
		get_db = patch("frappe.database.get_db", return_value=side)
		self.get_db = get_db.start()
		self.addCleanup(get_db.stop)
		return counter


# --------------------------------------------------------------------------- S1
class TestConfig(_SCNTestCase):
	def test_s1_1_off_unless_configured(self):
		with patch.dict(frappe.conf, {scn.CONFIG_KEY: None}):
			self.assertFalse(scn.is_enabled())
		with patch.dict(frappe.conf, {scn.CONFIG_KEY: 1}):
			self.assertTrue(scn.is_enabled())

	def test_s1_2_wait_defaults_and_floor(self):
		with patch.dict(frappe.conf, {scn.WAIT_CONFIG_KEY: None}):
			self.assertEqual(scn.wait_seconds(), scn.DEFAULT_WAIT_SECONDS)
		with patch.dict(frappe.conf, {scn.WAIT_CONFIG_KEY: 4}):
			self.assertEqual(scn.wait_seconds(), 4)
		with patch.dict(frappe.conf, {scn.WAIT_CONFIG_KEY: -3}):
			self.assertEqual(scn.wait_seconds(), 1)


# --------------------------------------------------------------------------- S2
class TestReceiveScope(_SCNTestCase):
	def test_s2_1_disabled_scope_sets_nothing(self):
		with patch.dict(frappe.conf, {scn.CONFIG_KEY: 0}):
			with scn.receive_scope() as counter:
				self.assertIsNone(counter)
				self.assertIsNone(scn.active_counter())

	def test_s2_2_enabled_scope_is_active_then_closed(self):
		with (
			patch.dict(frappe.conf, {scn.CONFIG_KEY: 1}),
			patch.object(scn.SideCounter, "close") as close,
		):
			with scn.receive_scope() as counter:
				self.assertIsInstance(counter, scn.SideCounter)
				self.assertIs(scn.active_counter(), counter)
			self.assertIsNone(scn.active_counter())
			close.assert_called_once_with()

	def test_s2_3_flag_restored_and_closed_after_an_exception(self):
		sentinel = object()
		frappe.flags[scn.SCOPE_FLAG] = sentinel
		with (
			patch.dict(frappe.conf, {scn.CONFIG_KEY: 1}),
			patch.object(scn.SideCounter, "close") as close,
		):
			with self.assertRaises(RuntimeError):
				with scn.receive_scope():
					raise RuntimeError("boom")
		self.assertIs(scn.active_counter(), sentinel)
		close.assert_called_once_with()


# --------------------------------------------------------------------------- S3
class TestSideCounter(_SCNTestCase):
	def test_s3_1_connection_is_lazy_uses_main_credentials_and_short_wait(self):
		side = _FakeSide()
		counter = self._counter(side, wait=7)
		self.get_db.assert_not_called()
		counter.next_series_value("MAT-STE-", "Process Loss")
		counter.next_series_value("MAT-STE-", "Process Loss")
		self.get_db.assert_called_once_with(
			socket=frappe.db.socket,
			host=frappe.db.host,
			user=frappe.db.user,
			password=frappe.db.password,
			port=frappe.db.port,
			cur_db_name=frappe.db.cur_db_name,
		)
		self.assertEqual(side.connects, 1)
		self.assertEqual(
			side.statements[0], ("SET SESSION innodb_lock_wait_timeout = %s", (7,))
		)

	def test_s3_2_rule_value_mirrors_apply_and_commits(self):
		side = _FakeSide(select_rows=((1390,),))
		counter = self._counter(side)
		with (
			patch.object(frappe, "clear_document_cache") as clear,
			patch.object(frappe.db, "sql", side_effect=AssertionError("main db used")),
		):
			value = counter.next_rule_value("a0h37l6l3v", "Repack")
		self.assertEqual(value, 1391)
		select, update = side.statements[1], side.statements[2]
		self.assertIn("FROM `tabDocument Naming Rule`", select[0])
		self.assertIn("FOR UPDATE", select[0])
		self.assertIn("SET `counter` = %s, `modified` = %s", update[0])
		self.assertEqual(update[1][0], 1391)
		self.assertEqual(update[1][2], frappe.session.user)
		self.assertEqual(update[1][3], "a0h37l6l3v")
		self.assertEqual(side.commits, 1)
		clear.assert_called_once_with("Document Naming Rule", "a0h37l6l3v")

	def test_s3_3_rule_without_counter_starts_at_one(self):
		counter = self._counter(_FakeSide(select_rows=((None,),)))
		with patch.object(frappe, "clear_document_cache"):
			self.assertEqual(counter.next_rule_value("R", "Repack"), 1)

	def test_s3_4_series_value_updates_existing_row(self):
		side = _FakeSide(select_rows=((87683,),))
		counter = self._counter(side)
		self.assertEqual(counter.next_series_value("MAT-STE-", PL), 87684)
		self.assertIn("SET `current` = `current` + 1", side.statements[2][0])
		self.assertEqual(side.commits, 1)

	def test_s3_5_series_value_creates_missing_row(self):
		side = _FakeSide(select_rows=())
		counter = self._counter(side)
		self.assertEqual(counter.next_series_value("NEW-", PL), 1)
		self.assertIn("INSERT INTO `tabSeries`", side.statements[2][0])

	def test_s3_6_busy_row_refuses_without_keeping_anything(self):
		side = _FakeSide(fail_on="FOR UPDATE")
		side.fail_exc = frappe.QueryTimeoutError("1205")
		counter = self._counter(side)
		with self.assertRaises(lock_order.NamingCounterBusy) as ctx:
			counter.next_series_value("MAT-STE-", PL)
		self.assertIn("Process Loss numbering is in use", str(ctx.exception))
		self.assertEqual((side.commits, side.rollbacks), (0, 1))

	def test_s3_7_other_errors_roll_back_and_propagate(self):
		side = _FakeSide(fail_on="UPDATE")
		side.fail_exc = ValueError("odd")
		counter = self._counter(side)
		with self.assertRaises(ValueError):
			counter.next_series_value("MAT-STE-", PL)
		self.assertEqual((side.commits, side.rollbacks), (0, 1))

	def test_s3_8_close_is_idempotent(self):
		side = _FakeSide()
		counter = self._counter(side)
		counter.close()  # never connected: nothing to close
		counter.next_series_value("MAT-STE-", PL)
		counter.close()
		counter.close()
		self.assertEqual((side.rollbacks, side.closes), (1, 1))


# --------------------------------------------------------------------------- S4
class TestSideCounterName(_SCNTestCase):
	"""The side name must be exactly the name frappe would have given."""

	def _se(self, **fields):
		doc = frappe.new_doc("Stock Entry")
		doc.company = "SCN-CO"
		doc.stock_entry_type = fields.pop("stock_entry_type", "Repack")
		doc.update(fields)
		return doc

	def _rule(self, prefix="KGGK-SE-RP-.YY.-", digits=5):
		return frappe.get_doc(
			{
				"doctype": "Document Naming Rule",
				"name": "SCN-RULE",
				"document_type": "Stock Entry",
				"prefix": prefix,
				"prefix_digits": digits,
				"conditions": [],
			}
		)

	def _rule_side_name(self, in_series, value=1391):
		"""The side name for rule ``SCN-RULE``, with the counter store forced; asserts the store."""
		keys = {}

		def side_series(key, label):
			keys["side"] = key
			return value

		counter = MagicMock()
		counter.next_series_value.side_effect = side_series
		counter.next_rule_value.return_value = value
		with (
			patch.object(scn, "matching_document_naming_rule", return_value="SCN-RULE"),
			patch.object(frappe, "get_cached_doc", return_value=self._rule()),
			patch.object(scn, "rules_count_in_series", return_value=in_series),
		):
			side_name = scn.side_counter_name(self._se(), counter)
		if in_series:
			# getseries(<resolved prefix>, digits): the prefix's own tabSeries row
			counter.next_rule_value.assert_not_called()
			self.assertEqual(keys["side"], f"KGGK-SE-RP-{now_datetime():%y}-")
		else:
			counter.next_series_value.assert_not_called()
			counter.next_rule_value.assert_called_once_with("SCN-RULE", "Repack")
		return side_name

	def test_s4_1_rule_name_matches_document_naming_rule_apply(self):
		# Against the installed frappe's own apply, whichever counter it keeps.
		in_series = scn.rules_count_in_series()
		side_name = self._rule_side_name(in_series)

		frappe_doc = self._se()
		if in_series:
			from frappe.core.doctype.document_naming_rule import document_naming_rule as dnr

			keys = {}

			def getseries(key, digits):
				keys["frappe"] = key
				return ("%0" + str(digits) + "d") % 1391

			with patch.object(dnr, "getseries", side_effect=getseries):
				DocumentNamingRule.apply(self._rule(), frappe_doc)
			self.assertEqual(keys["frappe"], f"KGGK-SE-RP-{now_datetime():%y}-")
		else:
			with (
				patch.object(frappe.db, "get_value", return_value=1390),
				patch.object(frappe.db, "set_value"),
			):
				DocumentNamingRule.apply(self._rule(), frappe_doc)
		self.assertEqual(side_name, frappe_doc.name)
		self.assertEqual(side_name, f"KGGK-SE-RP-{now_datetime():%y}-01391")

	def test_s4_1b_either_counter_store_builds_the_same_name(self):
		# frappe before and after a533703fb7: only where the number comes from differs
		expected = f"KGGK-SE-RP-{now_datetime():%y}-01391"
		self.assertEqual(self._rule_side_name(in_series=True), expected)
		self.assertEqual(self._rule_side_name(in_series=False), expected)

	def test_s4_1c_series_counter_is_detected_from_frappe(self):
		from frappe.core.doctype.document_naming_rule import document_naming_rule as dnr

		with patch.dict(dnr.__dict__):
			dnr.__dict__.pop("getseries", None)
			self.assertFalse(scn.rules_count_in_series())  # rule.counter (old frappe)
			dnr.getseries = frappe_naming.getseries
			self.assertTrue(scn.rules_count_in_series())  # tabSeries (a533703fb7)

	def _series_parity(self, naming_series, current):
		keys = {}

		def side_value(key, label):
			keys["side"] = key
			return current

		counter = MagicMock()
		counter.next_series_value.side_effect = side_value
		with patch.object(scn, "matching_document_naming_rule", return_value=None):
			side_name = scn.side_counter_name(
				self._se(stock_entry_type=PL, naming_series=naming_series), counter
			)

		def getseries(key, digits):
			keys["frappe"] = key
			return ("%0" + str(digits) + "d") % current

		frappe_doc = self._se(stock_entry_type=PL, naming_series=naming_series)
		with patch.object(frappe_naming, "getseries", side_effect=getseries):
			frappe_naming.set_name_by_naming_series(frappe_doc)
		self.assertEqual(side_name, frappe_doc.name)
		self.assertEqual(keys["side"], keys["frappe"])
		return side_name

	def test_s4_2_series_name_matches_set_name_by_naming_series(self):
		self.assertEqual(self._series_parity("MAT-STE-", 87684), "MAT-STE-87684")

	def test_s4_3_dated_series_matches_too(self):
		self.assertEqual(
			self._series_parity("MAT-STE-.YYYY.-", 7),
			f"MAT-STE-{now_datetime():%Y}-00007",
		)

	def test_s4_4_blank_series_uses_the_default_like_frappe(self):
		counter = MagicMock()
		counter.next_series_value.return_value = 12
		doc = self._se(stock_entry_type=PL)
		doc.naming_series = None
		with (
			patch.object(scn, "matching_document_naming_rule", return_value=None),
			patch.object(
				frappe_naming, "get_default_naming_series", return_value="MAT-STE-"
			),
		):
			self.assertEqual(scn.side_counter_name(doc, counter), "MAT-STE-00012")
		self.assertEqual(doc.naming_series, "MAT-STE-")

	def test_s4_5_amended_entry_is_left_to_frappe(self):
		counter = MagicMock()
		self.assertIsNone(
			scn.side_counter_name(self._se(amended_from="MAT-STE-1"), counter)
		)
		counter.assert_not_called()

	def test_s4_6_customised_naming_is_left_to_frappe(self):
		counter = MagicMock()
		doc = self._se()
		doc.autoname = lambda: None
		self.assertIsNone(scn.side_counter_name(doc, counter))
		with patch.object(
			frappe,
			"get_doc_hooks",
			return_value={"Stock Entry": {"before_naming": ["other.app.hook"]}},
		):
			self.assertIsNone(scn.side_counter_name(self._se(), counter))
		with patch.object(
			frappe, "get_doc_hooks", return_value={"*": {"autoname": ["x.y"]}}
		):
			self.assertIsNone(scn.side_counter_name(self._se(), counter))
		counter.assert_not_called()

	def test_s4_7_the_c01_guard_alone_is_not_customisation(self):
		guard = next(iter(scn._KNOWN_BEFORE_NAMING))
		with patch.object(
			frappe,
			"get_doc_hooks",
			return_value={"Stock Entry": {"before_naming": [guard]}},
		):
			self.assertFalse(scn._naming_is_customised(self._se()))

	def test_s4_8_rule_resolution_errors_are_not_swallowed(self):
		with patch.object(
			scn, "matching_document_naming_rule", side_effect=RuntimeError("cache")
		):
			with self.assertRaises(RuntimeError):
				scn.side_counter_name(self._se(), MagicMock())


# --------------------------------------------------------------------------- S5
class TestBeforeInsertHook(_SCNTestCase):
	def test_s5_1_inert_outside_a_receive(self):
		doc = frappe.new_doc("Stock Entry")
		with patch.object(scn, "side_counter_name") as name:
			scn.name_from_side_counter(doc)
		name.assert_not_called()
		self.assertFalse(doc.flags.name_set)

	def test_s5_2_names_parent_and_children_once_inside_a_receive(self):
		frappe.flags[scn.SCOPE_FLAG] = MagicMock()
		doc = frappe.new_doc("Stock Entry")
		doc.append("items", {"item_code": "SCN-ITEM", "qty": 1})
		with patch.object(scn, "side_counter_name", return_value="MAT-STE-87684"):
			scn.name_from_side_counter(doc)
		self.assertEqual(doc.name, "MAT-STE-87684")
		self.assertTrue(doc.flags.name_set)
		self.assertTrue(doc.items[0].name)
		# Document.insert's own set_new_name now returns early: the name stays.
		doc.set_new_name()
		self.assertEqual(doc.name, "MAT-STE-87684")

	def test_s5_3_an_already_named_document_is_left_alone(self):
		frappe.flags[scn.SCOPE_FLAG] = MagicMock()
		doc = frappe.new_doc("Stock Entry")
		doc.flags.name_set = True
		with patch.object(scn, "side_counter_name") as name:
			scn.name_from_side_counter(doc)
		name.assert_not_called()

	def test_s5_4_no_side_name_leaves_naming_to_frappe(self):
		frappe.flags[scn.SCOPE_FLAG] = MagicMock()
		doc = frappe.new_doc("Stock Entry")
		with patch.object(scn, "side_counter_name", return_value=None):
			scn.name_from_side_counter(doc)
		self.assertFalse(doc.flags.name_set)

	def test_s5_5_hook_is_wired(self):
		from jewellery_erpnext import hooks

		self.assertEqual(hooks.doc_events["Stock Entry"]["before_insert"], HOOK)


# --------------------------------------------------------------------------- S8
class TestNoCounterPrelockInsideScope(_SCNTestCase):
	"""The Stock Entry prelock_bins hook re-takes a shared tabSeries row even for a named
	entry (lock_order.preallocate_series_for_docs). Inside the scope it must not."""

	def _prelock(self, *docs):
		sql = MagicMock(return_value=())
		with (
			patch.object(lock_order, "document_naming_rule_for_doc", return_value=None),
			patch.object(lock_order, "series_prefix_for_doc", return_value="MAT-STE-"),
			patch.object(frappe.db, "sql", sql),
		):
			lock_order.preallocate_series_for_docs(*docs)
		return [c.args[0] for c in sql.call_args_list]

	def _named_se(self):
		doc = frappe.new_doc("Stock Entry")
		doc.name = "MAT-STE-87684"
		return doc

	def test_s8_1_outside_the_scope_the_shared_row_is_still_pinned(self):
		statements = self._prelock(self._named_se())
		self.assertEqual(len(statements), 1)
		self.assertIn("FROM `tabSeries`", statements[0])

	def test_s8_2_inside_the_scope_no_stock_entry_counter_is_pinned(self):
		frappe.flags[scn.SCOPE_FLAG] = MagicMock()
		self.assertEqual(
			self._prelock(self._named_se(), frappe.new_doc("Stock Entry")), []
		)

	def test_s8_3_other_doctypes_are_still_pinned_inside_the_scope(self):
		frappe.flags[scn.SCOPE_FLAG] = MagicMock()
		other = frappe._dict(doctype="Serial No", name=None)
		self.assertEqual(len(self._prelock(self._named_se(), other)), 1)

	def test_s8_4_scope_flag_is_shared_with_lock_order(self):
		self.assertEqual(scn.SCOPE_FLAG, lock_order.SIDE_COUNTER_SCOPE_FLAG)


# --------------------------------------------------------------------------- S6
class TestReceiveWiring(_SCNTestCase):
	def _receive(self):
		doc = frappe.new_doc("Employee IR")
		doc.name = "EIR-SCN-WIRING"
		doc.type = "Receive"
		doc.company = "SCN-COMPANY"
		doc.department = "SCN-NO-DEPARTMENT"
		doc.employee = "SCN-NO-EMPLOYEE"
		doc.operation = "SCN-NO-OPERATION"
		doc.subcontracting = "No"
		return doc

	def _run(self, doc, plan):
		calls = []

		def _rec(tag):
			return lambda *a, **k: calls.append(tag)

		with (
			patch.object(eir_mod, "lock_trees_for_eir", side_effect=_rec("tree")),
			patch.object(
				eir_mod, "lock_finding_repack_trees", side_effect=_rec("tree")
			),
			patch.object(eir_mod, "finding_bin_pairs", return_value=[]),
			patch.object(
				main_slip_inject,
				"_resolve_source_warehouse_raw_material",
				return_value=None,
			),
			patch.object(receive_naming, "receive_mint_types", return_value=plan),
			patch.object(lock_order, "series_stubs", return_value=[]),
			patch.object(
				lock_order, "preallocate_series_for_docs", side_effect=_rec("series")
			),
			patch.object(lock_order, "lock_bins", side_effect=_rec("bins")),
			patch.object(
				eir_mod, "create_loss_stock_entries", side_effect=_rec("loss")
			),
			patch.object(eir_mod, "pin_tree_numbers_on_receive"),
			patch.object(eir_mod, "update_tree_on_receive"),
			patch.object(eir_mod.EmployeeIR, "_refresh_msl_tracking"),
		):
			doc.on_submit_receive()
		return calls

	def test_s6_1_without_side_naming_the_c01_prelock_is_unchanged(self):
		doc = self._receive()
		calls = self._run(doc, (PL,))
		self.assertEqual(calls, ["tree", "tree", "series", "bins", "loss"])
		self.assertEqual(doc.flags.planned_stock_entry_types, (PL,))

	def test_s6_2_with_side_naming_no_counter_is_pinned_and_bins_still_are(self):
		# The scope only exists when the site config switches side naming on, and the plan is
		# read from that config (the early take_receive_prelocks runs before the scope opens).
		frappe.flags[scn.SCOPE_FLAG] = MagicMock()
		doc = self._receive()
		with patch.dict(frappe.conf, {scn.CONFIG_KEY: 1}):
			calls = self._run(doc, (PL,))
		self.assertEqual(calls, ["tree", "tree", "bins", "loss"])
		self.assertEqual(doc.flags.planned_stock_entry_types, ())
		# The empty plan is recorded, so an entry frappe still names is taken NOWAIT.
		self.assertEqual(
			frappe.flags[lock_order.PLANNED_COUNTERS_FLAG][("Employee IR", doc.name)],
			set(),
		)

	def test_s6_3_on_submit_runs_the_receive_inside_the_scope(self):
		seen = []
		doc = self._receive()
		with (
			patch.dict(frappe.conf, {scn.CONFIG_KEY: 1}),
			patch.object(scn.SideCounter, "close"),
			patch.object(eir_mod, "validate_loss_gates_left_nothing_to_book"),
			patch.object(eir_mod, "validate_loss_tables_required"),
			patch.object(eir_mod, "validate_loss_rows_against_gate"),
			patch.object(eir_mod, "validate_loss_rows_against_material_gate"),
			patch.object(eir_mod, "validate_qc"),
			patch(
				"jewellery_erpnext.jewellery_erpnext.doctype.parent_manufacturing_order"
				".doc_events.close_open.queue_ready_check_after_transfer"
			),
			patch.object(
				eir_mod.EmployeeIR,
				"on_submit_receive",
				lambda self: seen.append(scn.active_counter()),
			),
		):
			doc.on_submit()
		self.assertEqual(len(seen), 1)
		self.assertIsInstance(seen[0], scn.SideCounter)
		self.assertIsNone(scn.active_counter())


# --------------------------------------------------------------------------- S7
def _suffix():
	return "".join(random.choices(string.ascii_uppercase, k=6))


class TestSideCounterOnDatabase(IntegrationTestCase):
	"""Real connections: the side bump is committed, frappe's own naming continues from it,
	and the receive's transaction never holds the counter row."""

	def setUp(self):
		super().setUp()
		# The same gate as `bench run-tests` itself: a test run, on a site that allows tests
		# or in CI. A plain script against a real site never reaches the commits below.
		in_test = getattr(frappe, "in_test", False) or frappe.flags.in_test
		if not (in_test and (frappe.conf.get("allow_tests") or os.environ.get("CI"))):
			self.skipTest("commits on purpose: bench run-tests on a test site only")
		self.tag = _suffix()

	def _probe_nowait(self, sql, key):
		"""True when a third connection can take ``key``'s row at once."""
		from frappe.database import get_db

		main = frappe.db
		probe = get_db(
			socket=main.socket,
			host=main.host,
			user=main.user,
			password=main.password,
			port=main.port,
			cur_db_name=main.cur_db_name,
		)
		probe.connect()
		try:
			probe.sql(sql + " NOWAIT", (key,))
			return True
		except (frappe.QueryTimeoutError, frappe.QueryDeadlockError):
			return False
		finally:
			probe.rollback()
			probe.close()

	def test_s7_1_rule_counter(self):
		company = f"SCN-CO-{self.tag}"
		rule = frappe.get_doc(
			{
				"doctype": "Document Naming Rule",
				"document_type": "Stock Entry",
				"prefix": f"SCN{self.tag}-.YY.-",
				"prefix_digits": 5,
				"conditions": [
					{"field": "company", "condition": "=", "value": company}
				],
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.addCleanup(self._drop_rule, rule.name)
		frappe.cache_manager.clear_doctype_map("Document Naming Rule", "Stock Entry")

		side_doc = frappe.new_doc("Stock Entry")
		side_doc.company = company
		counter = scn.SideCounter(3)
		try:
			side_name = scn.side_counter_name(side_doc, counter)
		finally:
			counter.close()
		yy = f"{now_datetime():%y}"
		self.assertEqual(side_name, f"SCN{self.tag}-{yy}-00001")
		# Committed on the side, and this transaction holds no lock on the counter row: the
		# resolved prefix's series row (frappe a533703fb7 on), else the rule row.
		if scn.rules_count_in_series():
			prefix = f"SCN{self.tag}-{yy}-"
			self.addCleanup(self._drop_series, prefix)
			probe = ("SELECT `current` FROM `tabSeries` WHERE name = %s FOR UPDATE", prefix)
		else:
			probe = (
				"SELECT `counter` FROM `tabDocument Naming Rule` WHERE name = %s FOR UPDATE",
				rule.name,
			)
		self.assertTrue(self._probe_nowait(*probe))
		# Frappe's own naming continues from the side number.
		frappe_doc = frappe.new_doc("Stock Entry")
		frappe_doc.company = company
		frappe_naming.set_naming_from_document_naming_rule(frappe_doc)
		self.assertEqual(frappe_doc.name, f"SCN{self.tag}-{yy}-00002")
		frappe.db.rollback()

	def test_s7_2_series_counter(self):
		key = f"SCNS{self.tag}-"
		self.addCleanup(self._drop_series, key)
		side_doc = frappe.new_doc("Stock Entry")
		side_doc.company = f"SCN-NO-RULE-{self.tag}"
		side_doc.naming_series = key
		counter = scn.SideCounter(3)
		try:
			self.assertEqual(scn.side_counter_name(side_doc, counter), f"{key}00001")
		finally:
			counter.close()
		self.assertTrue(
			self._probe_nowait(
				"SELECT `current` FROM `tabSeries` WHERE name = %s FOR UPDATE", key
			)
		)
		self.assertEqual(frappe_naming.make_autoname(key + ".#####"), f"{key}00002")
		frappe.db.rollback()

	def _drop_rule(self, name):
		frappe.db.rollback()
		frappe.db.sql(
			"DELETE FROM `tabDocument Naming Rule Condition` WHERE parent = %s", (name,)
		)
		frappe.db.sql("DELETE FROM `tabDocument Naming Rule` WHERE name = %s", (name,))
		frappe.db.commit()
		frappe.cache_manager.clear_doctype_map("Document Naming Rule", "Stock Entry")
		frappe.clear_document_cache("Document Naming Rule", name)

	def _drop_series(self, key):
		frappe.db.rollback()
		frappe.db.sql("DELETE FROM `tabSeries` WHERE name = %s", (key,))
		frappe.db.commit()
