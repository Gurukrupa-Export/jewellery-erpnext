# Copyright (c) 2026, Nirali and contributors
# For license information, please see license.txt

"""In-memory ``tabBatch`` fakes for ``batch_rename.create_child_batches`` tests.

Copied from kggk_uat's ``test_create_child_batches_namespace`` (helpers only; its test
classes target kggk_uat's child-batch allocator). Used by ``test_hybrid_finding_batches``.
"""

import re
from types import SimpleNamespace

import frappe


CUSTOMER = "GJCU0009"
ITEM_22KT = "M-G-22KT-91.75-Y"
LOSS_ITEM = "ML-G-22KT-91.75-Y"
PARENT_12_A = "GJCU0009-2F09-M-G-22KT-91.75-Y-12-A"
COLLAPSED_POOL = "GJCU0009-2F09-ML-G-22KT-91.75-Y-A"
PROCESS_LOSS = "Process Loss"


def _like(name, pattern):
	"""MariaDB LIKE under utf8mb4_unicode_ci: case-insensitive, backslash escapes."""
	regex = []
	i = 0
	while i < len(pattern):
		char = pattern[i]
		if char == "\\" and i + 1 < len(pattern):
			regex.append(re.escape(pattern[i + 1]))
			i += 2
			continue
		regex.append(".*" if char == "%" else "." if char == "_" else re.escape(char))
		i += 1
	return (
		re.fullmatch("".join(regex), name, flags=re.IGNORECASE | re.DOTALL) is not None
	)


class _BatchTable:
	"""The slice of ``tabBatch`` the allocator reads and writes."""

	def __init__(self, names=(), hidden=()):
		self.names = set(names)
		# Committed by another submit after this transaction's snapshot: invisible to
		# plain reads, still rejected by the primary key.
		self.hidden = set(hidden)
		self.statements = []
		self.minted = []
		self.attempts = 0
		# InnoDB with innodb_snapshot_isolation on reports such a clash as a deadlock.
		self.deadlock = False

	def taken(self, name):
		folded = name.casefold()
		return any(n.casefold() == folded for n in self.names | self.hidden)

	def sql(self, query, values=None, *args, **kwargs):
		text = " ".join(str(query).split())
		lowered = text.lower()
		self.statements.append(lowered)
		if lowered.startswith(
			("savepoint", "rollback to savepoint", "release savepoint")
		):
			return []
		if "for update" in lowered:
			wanted = (values or {}).get("names") or ()
			return [(n,) for n in sorted(wanted) if n in self.names]
		if " like " in lowered:
			pattern = values[0] if isinstance(values, list | tuple) else values
			matched = [n for n in self.names if _like(n, pattern)]
			if "order by name desc" in lowered:
				matched.sort(key=str.casefold, reverse=True)
			if "limit 1" in lowered:
				matched = matched[:1]
			if kwargs.get("pluck"):
				return matched
			if kwargs.get("as_dict"):
				return [frappe._dict(name=n) for n in matched]
			return [(n,) for n in matched]
		return []

	def exists(self, doctype, name=None, *args, **kwargs):
		if doctype == "Batch" and isinstance(name, str):
			folded = name.casefold()
			return next((n for n in self.names if n.casefold() == folded), None)
		return None


class _FakeBatch:
	def __init__(self, table):
		self._table = table
		self.batch_id = None
		self.item = None
		self.custom_customer = None
		self.custom_inventory_type = None
		self.custom_metal_rate = 0.0
		self.custom_voucher_detail_no = None
		self.reference_doctype = None
		self.reference_name = None
		self.custom_customer_voucher_type = None

	def insert(self, ignore_permissions=False):
		self._table.attempts += 1
		if self._table.deadlock:
			raise frappe.QueryDeadlockError("1213")
		if self._table.taken(self.batch_id):
			# What BaseDocument.db_insert does on a primary-key clash.
			frappe.msgprint(f"Batch {self.batch_id} already exists")
			raise frappe.DuplicateEntryError("Batch", self.batch_id, None)
		self._table.names.add(self.batch_id)
		self._table.minted.append(self)
		return self


def _row(name, **fields):
	values = {
		"name": name,
		"item_code": ITEM_22KT,
		"s_warehouse": None,
		"t_warehouse": None,
		"batch_no": None,
		"inventory_type": "Customer Goods",
		"customer": CUSTOMER,
		"basic_rate": 100.0,
		"custom_metal_rate": 0.0,
		"qty": 0.01,
	}
	values.update(fields)
	row = SimpleNamespace(**values)
	row.get = lambda key, default=None: getattr(row, key, default)
	return row


def _consume(name, batch_no, item_code=ITEM_22KT, **fields):
	return _row(
		name,
		item_code=item_code,
		s_warehouse="Casting WIP WH 1 - KGJPL",
		batch_no=batch_no,
		**fields,
	)


def _produce(name, item_code=LOSS_ITEM, **fields):
	return _row(name, item_code=item_code, t_warehouse="Waxing Scrap - KGJPL", **fields)


def _entry(items, stock_entry_type=PROCESS_LOSS, customer=None, name="MAT-STE-TEST-1"):
	return SimpleNamespace(
		doctype="Stock Entry",
		name=name,
		items=items,
		_customer=customer,
		stock_entry_type=stock_entry_type,
		purpose="Repack",
	)
