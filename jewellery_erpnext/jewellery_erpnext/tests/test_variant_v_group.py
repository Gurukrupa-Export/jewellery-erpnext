# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""Variants of the "- V" templates get the "- V" group on the server too (doc_events/item.py),
and the one-off repair moves the ones left on "- T" (patches/move_loss_variants_to_v_group.py).

DB-free: attribute abbreviations, the Consumables query and the Item reads are stubbed; every
other call goes to the real function unchanged.
"""

from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase

from jewellery_erpnext.jewellery_erpnext.doc_events import item as item_events
from jewellery_erpnext.patches import move_loss_variants_to_v_group as repair

ABBR = {"22KT": "22", "Yellow": "Y", "Chains": "CH", "KC": "KC"}


class _Doc(SimpleNamespace):
	def get(self, key, default=None):
		return getattr(self, key, default)


def _row(attribute, value):
	return SimpleNamespace(attribute=attribute, attribute_value=value)


def _variant(variant_of="FL", item_group="Finding - T", attributes=None):
	return _Doc(
		name="FL-G-22KT-Y-CHA-KC",
		variant_of=variant_of,
		item_group=item_group,
		attributes=attributes
		if attributes is not None
		else [
			_row("Metal Touch", "22KT"),
			_row("Finding Category", "Chains"),
			_row("Finding Type", "KC"),
		],
		batch_number_series=None,
		has_batch_no=1,
		create_new_batch=0,
		is_stock_item=1,
		include_item_in_manufacturing=0,
	)


@contextmanager
def _abbreviations(bulk=None):
	"""Abbreviations come from one bulk ``frappe.get_all``; a value it doesn't return falls
	back to ``frappe.db.get_value``. ``bulk`` limits what the bulk query returns (default: all
	of ``ABBR``). Every other call goes to the real function with its arguments untouched."""
	real_get_all = frappe.get_all
	real_get_value = frappe.db.get_value
	bulk = ABBR if bulk is None else bulk

	def get_all(doctype, *args, **kwargs):
		if doctype == "Attribute Value" and kwargs.get("as_list"):
			names = kwargs["filters"]["name"][1]
			return [[n, bulk[n]] for n in names if n in bulk]
		return real_get_all(doctype, *args, **kwargs)

	def get_value(doctype, *args, **kwargs):
		if (
			doctype == "Attribute Value"
			and args
			and args[-1] == "custom_batch_abbreviation"
		):
			return ABBR.get(args[0])
		return real_get_value(doctype, *args, **kwargs)

	with (
		patch.object(frappe, "get_all", side_effect=get_all),
		patch.object(frappe.db, "get_value", side_effect=get_value) as fallback,
	):
		yield fallback


def _dates():
	return (
		patch.object(item_events, "get_year_code", return_value="Y6"),
		patch.object(item_events, "get_month_code", return_value="L"),
		patch.object(item_events, "get_week_code", return_value="2"),
	)


class TestSetVariantVGroup(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def test_every_listed_template_moves_to_its_v_group(self):
		groups = {
			"M": "Metal",
			"ML": "Metal",
			"D": "Diamond",
			"DL": "Diamond",
			"DB": "Diamond",
			"DBK": "Diamond",
			"DM": "Diamond",
			"G": "Gemstone",
			"GL": "Gemstone",
			"GB": "Gemstone",
			"F": "Finding",
			"FL": "Finding",
		}
		for template, group in groups.items():
			doc = _variant(template, f"{group} - T")
			self.assertTrue(item_events.set_variant_v_group(doc), template)
			self.assertEqual(doc.item_group, f"{group} - V")

	def test_other_material_is_left_alone(self):
		# No "Other Material - V" batch code: moving it would only lose the group.
		for template in ("O", "OL"):
			doc = _variant(template, "Other Material - T")
			self.assertFalse(item_events.set_variant_v_group(doc))
			self.assertEqual(doc.item_group, "Other Material - T")

	def test_a_variant_already_on_v_is_left_alone(self):
		doc = _variant("FL", "Finding - V")
		self.assertFalse(item_events.set_variant_v_group(doc))
		self.assertEqual(doc.item_group, "Finding - V")

	def test_other_templates_and_templates_themselves_are_left_alone(self):
		for variant_of in ("DX", "BOM-ITEM", None, ""):
			doc = _variant(variant_of, "Diamond - T")
			self.assertFalse(item_events.set_variant_v_group(doc))
			self.assertEqual(doc.item_group, "Diamond - T")

	def test_a_blank_group_does_not_crash(self):
		self.assertFalse(item_events.set_variant_v_group(_variant("FL", None)))


class TestVGroupBatchSeries(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def _series(self, doc):
		y, m, w = _dates()
		with _abbreviations(), y, m, w:
			item_events.set_v_group_batch_series(doc)
		return doc

	def test_series_and_flags_for_a_finding(self):
		doc = self._series(_variant("FL", "Finding - V"))
		# Finding Category is skipped, as before the refactor.
		self.assertEqual(doc.batch_number_series, "GEY6L2-F22KC-.##.")
		self.assertEqual(
			(
				doc.has_batch_no,
				doc.create_new_batch,
				doc.is_stock_item,
				doc.include_item_in_manufacturing,
			),
			(1, 1, 1, 1),
		)

	def test_each_group_has_its_own_letter(self):
		for group, code in item_events.V_GROUP_BATCH_CODES.items():
			doc = self._series(_variant("M", group, [_row("Metal Touch", "22KT")]))
			self.assertEqual(doc.batch_number_series, f"GEY6L2-{code}22-.##.")

	def test_a_value_the_bulk_query_misses_is_looked_up_alone(self):
		# Matched only by the DB's case-insensitive collation: the bulk dict misses it.
		doc = _variant("FL", "Finding - V", [_row("Metal Touch", "22KT")])
		y, m, w = _dates()
		with _abbreviations(bulk={}) as fallback, y, m, w:
			item_events.set_v_group_batch_series(doc)
		self.assertEqual(doc.batch_number_series, "GEY6L2-F22-.##.")
		fallback.assert_called_once_with(
			"Attribute Value", "22KT", "custom_batch_abbreviation"
		)

	def test_a_missing_abbreviation_still_throws(self):
		doc = _variant("FL", "Finding - V", [_row("Metal Touch", "99KT")])
		with self.assertRaises(frappe.ValidationError):
			self._series(doc)


class TestBeforeInsertMovesTheGroupFirst(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def test_a_server_created_loss_variant_gets_a_batch_series(self):
		doc = _variant("FL", "Finding - T")
		y, m, w = _dates()
		with _abbreviations(), y, m, w, patch.object(frappe, "qb", MagicMock()):
			item_events.before_insert(doc, "before_insert")
		self.assertEqual(doc.item_group, "Finding - V")
		self.assertEqual(doc.batch_number_series, "GEY6L2-F22KC-.##.")

	def test_other_material_keeps_its_group_and_gets_no_series(self):
		doc = _variant("OL", "Other Material - T", [])
		with patch.object(frappe, "qb", MagicMock()):
			item_events.before_insert(doc, "before_insert")
		self.assertEqual(doc.item_group, "Other Material - T")
		self.assertIsNone(doc.batch_number_series)


class TestMoveLossVariantsRepair(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		pass

	def _run(
		self, docs, dry_run, user="Administrator", stocked=(), set_value=None, **kwargs
	):
		by_name = {d.name: d for d in docs}
		real_get_doc = frappe.get_doc
		self.item_filters = []
		db = MagicMock()
		db.set_value.side_effect = set_value
		with ExitStack() as stack:
			stack.enter_context(_abbreviations())
			# Taken after _abbreviations, so Attribute Value reads still reach its stub.
			abbr_get_all = frappe.get_all

			def get_all(doctype, *args, **kw):
				if doctype == "Item":
					self.item_filters.append(kw.get("filters"))
					return list(by_name)
				return abbr_get_all(doctype, *args, **kw)

			def get_doc(doctype, *args, **kw):
				if doctype == "Item" and args and args[0] in by_name:
					return by_name[args[0]]
				return real_get_doc(doctype, *args, **kw)

			for p in (
				*_dates(),
				patch.object(frappe, "get_all", side_effect=get_all),
				patch.object(frappe, "get_doc", side_effect=get_doc),
				patch.object(frappe.db, "commit", db.commit),
				patch.object(frappe.db, "rollback", db.rollback),
				patch.object(frappe.db, "savepoint", db.savepoint),
				patch.object(frappe.db, "set_value", db.set_value),
				patch.object(
					repair, "_has_stock", side_effect=lambda name: name in stocked
				),
				patch.object(frappe.local, "session", frappe._dict(user=user)),
				patch("builtins.print"),
			):
				stack.enter_context(p)
			result = repair.execute(dry_run=dry_run, **kwargs)
		return result, db

	def _docs(self):
		ok = _variant("FL", "Finding - T")
		ok.name, ok.save = "FL-OK", MagicMock()
		other = _variant("OL", "Other Material - T", [])
		other.name, other.save = "OL-1", MagicMock()
		bad = _variant("DL", "Diamond - T", [_row("Diamond Grade", "NO-ABBR")])
		bad.name, bad.save = "DL-BAD", MagicMock()
		return ok, other, bad

	def test_it_can_be_called_from_the_system_console(self):
		# The Console's sandbox reaches app code only through frappe.call -> whitelisted.
		self.assertIn(repair.execute, frappe.whitelisted)

	def test_dry_run_saves_nothing_and_returns_the_lists(self):
		ok, other, bad = self._docs()
		result, db = self._run([ok, other, bad], dry_run=1)
		self.assertTrue(result["dry_run"])
		self.assertEqual(result["counts"], {"moved": 1, "skipped": 1, "failed": 1})
		self.assertEqual(
			result["moved"],
			["FL-OK: Finding - T -> Finding - V, series GEY6L2-F22KC-.##."],
		)
		self.assertTrue(result["skipped"][0].startswith("OL-1 (Other Material - T)"))
		self.assertIn("NO-ABBR", result["failed"][0])
		ok.save.assert_not_called()
		db.set_value.assert_not_called()
		db.savepoint.assert_not_called()
		db.rollback.assert_not_called()
		db.commit.assert_not_called()

	def test_only_batched_items_by_default(self):
		# The batched ones get random batch names; non-batched "- T" loss variants (GL on
		# GEPL) would only be made batched, which ERPNext refuses once they have stock.
		ok, _other, _bad = self._docs()
		result, _db = self._run([ok], dry_run=1)
		self.assertTrue(result["batched_only"])
		self.assertEqual(self.item_filters[0]["has_batch_no"], 1)
		self.assertEqual(self.item_filters[0]["item_group"], ["like", "% - T"])

	def test_batched_only_0_takes_the_non_batched_ones_too(self):
		ok, _other, _bad = self._docs()
		result, _db = self._run([ok], dry_run=1, batched_only="0")
		self.assertFalse(result["batched_only"])
		self.assertNotIn("has_batch_no", self.item_filters[0])

	def test_dry_run_from_the_console_arrives_as_a_string(self):
		ok, _other, _bad = self._docs()
		result, _db = self._run([ok], dry_run="1")
		self.assertTrue(result["dry_run"])
		ok.save.assert_not_called()

	def test_apply_writes_each_movable_item_and_leaves_the_commit_to_the_caller(self):
		ok, other, bad = self._docs()
		result, db = self._run([ok, other, bad], dry_run="0")
		self.assertFalse(result["dry_run"])
		self.assertEqual(result["counts"], {"moved": 1, "skipped": 1, "failed": 1})
		db.set_value.assert_called_once_with(
			"Item",
			"FL-OK",
			{
				"item_group": "Finding - V",
				"batch_number_series": "GEY6L2-F22KC-.##.",
				"has_batch_no": 1,
				"create_new_batch": 1,
				"is_stock_item": 1,
				"include_item_in_manufacturing": 1,
			},
			update_modified=False,
		)
		# The Console's "Commit" checkbox (or bench execute) commits; the script never does.
		db.commit.assert_not_called()

	def test_apply_leaves_last_edited_and_versions_alone(self):
		# doc.save() would stamp modified / modified_by and add a Version entry.
		ok, other, bad = self._docs()
		_result, db = self._run([ok, other, bad], dry_run=0)
		for doc in (ok, other, bad):
			doc.save.assert_not_called()
		self.assertFalse(db.set_value.call_args.kwargs["update_modified"])

	def test_has_batch_no_is_not_turned_on_for_an_item_with_stock(self):
		# batched_only=0 takes non-batched items; ERPNext's cant_change guard still holds.
		stocked = _variant("GL", "Gemstone - T", [_row("Metal Touch", "22KT")])
		stocked.name, stocked.save, stocked.has_batch_no = "GL-STOCK", MagicMock(), 0
		fresh = _variant("GL", "Gemstone - T", [_row("Metal Touch", "22KT")])
		fresh.name, fresh.save, fresh.has_batch_no = "GL-FRESH", MagicMock(), 0
		result, db = self._run(
			[stocked, fresh], dry_run=0, batched_only=0, stocked={"GL-STOCK"}
		)
		self.assertEqual(result["counts"], {"moved": 1, "skipped": 0, "failed": 1})
		self.assertIn("GL-STOCK", result["failed"][0])
		self.assertIn("stock transactions", result["failed"][0])
		db.rollback.assert_called_once_with(save_point=repair.SAVEPOINT)
		db.set_value.assert_called_once()
		self.assertEqual(db.set_value.call_args.args[1], "GL-FRESH")
		self.assertEqual(db.set_value.call_args.args[2]["has_batch_no"], 1)

	def test_an_already_batched_item_with_stock_still_moves(self):
		ok, _other, _bad = self._docs()
		result, db = self._run([ok], dry_run=0, stocked={"FL-OK"})
		self.assertEqual(result["counts"], {"moved": 1, "skipped": 0, "failed": 0})
		db.set_value.assert_called_once()

	def test_a_failed_write_is_undone_alone_and_the_run_goes_on(self):
		ok, _other, _bad = self._docs()
		second = _variant("FL", "Finding - T")
		second.name, second.save = "FL-2", MagicMock()

		def set_value(doctype, name, *args, **kwargs):
			if name == "FL-OK":
				raise frappe.ValidationError("cannot write")

		result, db = self._run([ok, second], dry_run=0, set_value=set_value)
		self.assertEqual(result["counts"], {"moved": 1, "skipped": 0, "failed": 1})
		self.assertIn("FL-OK", result["failed"][0])
		db.rollback.assert_called_once_with(save_point=repair.SAVEPOINT)
		self.assertEqual(db.savepoint.call_count, 2)
		self.assertEqual(db.set_value.call_count, 2)
		db.commit.assert_not_called()

	def test_only_a_system_manager_can_run_it(self):
		ok, _other, _bad = self._docs()
		with (
			patch.object(frappe, "get_roles", return_value=["Stock User"]),
			self.assertRaises(frappe.PermissionError),
		):
			self._run([ok], dry_run=1, user="someone@example.com")
		ok.save.assert_not_called()
