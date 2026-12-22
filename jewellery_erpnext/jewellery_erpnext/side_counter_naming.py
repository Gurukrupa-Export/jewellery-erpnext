"""Side-counter naming for the Stock Entries an Employee IR Receive mints (opt-in).

Why
---
Frappe increments a naming counter (a matching rule's counter -- its ``tabDocument Naming
Rule`` row before frappe a533703fb7, the ``tabSeries`` row of its resolved prefix since; see
:func:`rules_count_in_series` -- else the ``tabSeries`` row of the naming series) inside the
transaction that inserts the
document, and that row stays locked until the transaction ends. An Employee IR Receive mints
its Stock Entries row by row -- a Casting receive posts a Repack and a Material Transfer per
row -- so a big receive holds the shared ``MAT-STE-`` row and the Repack rule row for
minutes, and every other submit that needs either one fails after the 50 s lock wait (MariaDB
1205), whatever department it is in.

What
----
While :func:`receive_scope` is active, :func:`name_from_side_counter` (a Stock Entry
``before_insert`` hook) names each new Stock Entry itself: it takes the next number from the
SAME counter frappe would use, but on a second database connection that commits at once, so
the counter row is locked for milliseconds. The name is built the way frappe builds it
(``DocumentNamingRule.apply`` / ``set_name_by_naming_series``) and handed to frappe's own
``Document.set_new_name(set_name=...)``, which also names the child rows and marks the
document as named, so frappe's naming step (and the C-01 ``before_naming`` guard) is skipped.
Inside the scope ``lock_order.preallocate_series_for_docs`` pins no Stock Entry counter
either (``lock_order.numbered_on_side_counter``): the Stock Entry ``prelock_bins`` hook would
otherwise re-take the shared ``MAT-STE-`` row and hold it until commit.

The cost is numbering gaps: a number taken on the side connection is not returned when the
receive later fails and rolls back. That is why this is OFF unless the site config sets
``eir_receive_side_counter_naming`` (GK sign-off).

Deadlock note: the receive holds Bins while it asks the side connection for a number. If
another transaction holds the counter row in its own transaction and waits for one of those
Bins, the database cannot see the cycle (one side of it is this process waiting on its own
second connection). The side connection therefore waits at most ``eir_side_counter_wait``
seconds (default 10) and then refuses the submit with :class:`~lock_order.NamingCounterBusy`.
"""

from contextlib import contextmanager

import frappe
from frappe import _
from frappe.utils import cint, now

from jewellery_erpnext.jewellery_erpnext.lock_order import (
	SIDE_COUNTER_SCOPE_FLAG,
	NamingCounterBusy,
	matching_document_naming_rule,
)

CONFIG_KEY = "eir_receive_side_counter_naming"
WAIT_CONFIG_KEY = "eir_side_counter_wait"
DEFAULT_WAIT_SECONDS = 10

#: frappe.flags key holding the active :class:`SideCounter` while a receive mints.
SCOPE_FLAG = SIDE_COUNTER_SCOPE_FLAG

#: The C-01 guard is the only ``before_naming`` hook this module knowingly skips.
_KNOWN_BEFORE_NAMING = {
	"jewellery_erpnext.jewellery_erpnext.lock_order.guard_unplanned_stock_entry_counter",
}


def is_enabled():
	"""True when the site config switches side-counter naming on."""
	return bool(cint(frappe.conf.get(CONFIG_KEY)))


def wait_seconds():
	"""How long the side connection may wait for a counter row (at least 1 s)."""
	return max(1, cint(frappe.conf.get(WAIT_CONFIG_KEY)) or DEFAULT_WAIT_SECONDS)


def active_counter():
	"""The :class:`SideCounter` of the receive being submitted, or ``None``."""
	return frappe.flags.get(SCOPE_FLAG)


@contextmanager
def receive_scope():
	"""Name every Stock Entry inserted inside the block from a side counter.

	Does nothing (yields ``None``) unless the site config enables it. The side connection is
	opened on first use and always closed on exit; the previous scope, if any, is restored.
	"""
	if not is_enabled():
		yield None
		return

	counter = SideCounter(wait_seconds())
	previous = frappe.flags.get(SCOPE_FLAG)
	frappe.flags[SCOPE_FLAG] = counter
	try:
		yield counter
	finally:
		frappe.flags[SCOPE_FLAG] = previous
		counter.close()


class SideCounter:
	"""A second connection that increments naming counters and commits each one at once.

	Raw SQL only: frappe's query builder (``get_value`` / ``set_value``) runs on the global
	``frappe.db``, i.e. inside the receive's own transaction, which is exactly what this
	class exists to avoid.
	"""

	def __init__(self, wait):
		self.wait = wait
		self._db = None

	def _connection(self):
		if self._db is None:
			from frappe.database import get_db

			main = frappe.db
			side = get_db(
				socket=main.socket,
				host=main.host,
				user=main.user,
				password=main.password,
				port=main.port,
				cur_db_name=main.cur_db_name,
			)
			side.connect()
			side.sql("SET SESSION innodb_lock_wait_timeout = %s", (cint(self.wait),))
			self._db = side
		return self._db

	def close(self):
		side, self._db = self._db, None
		if side is None:
			return
		try:
			side.rollback()
		except Exception:
			pass
		side.close()

	def _bump(self, label, bump):
		"""Run ``bump(side)`` and commit it; a busy row refuses the submit, nothing is kept."""
		side = self._connection()
		try:
			value = bump(side)
			side.commit()
		except (frappe.QueryTimeoutError, frappe.QueryDeadlockError):
			self._rollback_quietly(side)
			frappe.throw(
				_(
					"{0} numbering is in use by another submission. Nothing was posted; "
					"please submit again."
				).format(label),
				NamingCounterBusy,
				title=_("Numbering busy"),
			)
		except Exception:
			self._rollback_quietly(side)
			raise
		return value

	@staticmethod
	def _rollback_quietly(side):
		try:
			side.rollback()
		except Exception:
			pass

	def next_rule_value(self, rule, label):
		"""``DocumentNamingRule.apply``'s increment (counter + 1, ``modified`` stamped)."""

		def bump(side):
			row = side.sql(
				"SELECT `counter` FROM `tabDocument Naming Rule` WHERE `name` = %s FOR UPDATE",
				(rule,),
			)
			value = cint(row[0][0] if row else 0) + 1
			side.sql(
				"UPDATE `tabDocument Naming Rule` SET `counter` = %s, `modified` = %s,"
				" `modified_by` = %s WHERE `name` = %s",
				(value, now(), frappe.session.user, rule),
			)
			return value

		value = self._bump(label, bump)
		# frappe.db.set_value clears the cached rule document; so does this.
		frappe.clear_document_cache("Document Naming Rule", rule)
		return value

	def next_series_value(self, key, label):
		"""``frappe.model.naming.getseries``'s increment, on the side connection."""

		def bump(side):
			row = side.sql(
				"SELECT `current` FROM `tabSeries` WHERE `name` = %s FOR UPDATE", (key,)
			)
			if row and row[0][0] is not None:
				side.sql(
					"UPDATE `tabSeries` SET `current` = `current` + 1 WHERE `name` = %s",
					(key,),
				)
				return cint(row[0][0]) + 1
			side.sql(
				"INSERT INTO `tabSeries` (`name`, `current`) VALUES (%s, 1)", (key,)
			)
			return 1

		return self._bump(label, bump)


def _naming_is_customised(doc):
	"""True when something besides a naming rule or the naming series could name ``doc``.

	An ``autoname`` controller method or hook, or a ``before_naming`` hook other than the C-01
	guard, could change the name frappe gives; such a document is left to frappe.
	"""
	if callable(getattr(doc, "autoname", None)):
		return True
	doc_events = frappe.get_doc_hooks()
	for key in (doc.doctype, "*"):
		events = doc_events.get(key, {})
		if events.get("autoname"):
			return True
		if set(events.get("before_naming", [])) - _KNOWN_BEFORE_NAMING:
			return True
	return False


def rules_count_in_series():
	"""True when this frappe numbers Document Naming Rules through ``tabSeries``.

	frappe a533703fb7 (version-16, Dec 2026, "key naming rule counters per resolved prefix")
	changed ``DocumentNamingRule.apply`` from the rule's own ``counter`` field to
	``getseries(<resolved prefix>, digits)``, and its module imports ``getseries`` for that. Older
	frappe neither imports it nor uses it. The side counter must bump the store frappe reads, or
	the two hand out the same number.
	"""
	from frappe.core.doctype.document_naming_rule import document_naming_rule

	return hasattr(document_naming_rule, "getseries")


def side_counter_name(doc, counter):
	"""The name frappe's ``set_new_name`` would give ``doc``, with the number taken from
	``counter`` instead of inside the current transaction; ``None`` to leave ``doc`` to frappe.
	"""
	from frappe.model.naming import (
		NamingSeries,
		get_default_naming_series,
		parse_naming_series,
	)

	if doc.get("amended_from") or _naming_is_customised(doc):
		return None

	label = doc.get("stock_entry_type") or doc.doctype

	# 1. A Document Naming Rule, as set_naming_from_document_naming_rule applies it.
	rule_name = matching_document_naming_rule(doc)
	if rule_name:
		rule = frappe.get_cached_doc("Document Naming Rule", rule_name)
		prefix = parse_naming_series(rule.prefix, doc=doc)
		if rules_count_in_series():
			# getseries(prefix, digits): the series row of the resolved prefix
			value = counter.next_series_value(prefix, label)
		else:
			value = counter.next_rule_value(rule_name, label)
		return prefix + ("%0" + str(rule.prefix_digits) + "d") % value

	# 2. The naming series, as set_name_from_naming_options -> set_name_by_naming_series.
	autoname = (frappe.get_meta(doc.doctype).autoname or "").lower()
	if not autoname.startswith("naming_series:"):
		return None
	if not doc.get("naming_series"):
		doc.naming_series = get_default_naming_series(doc.doctype)
	if not doc.get("naming_series"):
		frappe.throw(_("Naming Series mandatory"))

	series = NamingSeries(doc.naming_series + ".#####")
	series.validate()

	def _number(key, digits):
		return ("%0" + str(digits) + "d") % counter.next_series_value(key, label)

	return parse_naming_series(
		series.series.split("."), doc=doc, number_generator=_number
	)


def name_from_side_counter(doc, method=None):
	"""Stock Entry ``before_insert`` hook: inside :func:`receive_scope`, name ``doc`` from a
	side counter. Frappe runs ``before_insert`` immediately before ``set_new_name``.
	"""
	counter = active_counter()
	if counter is None or doc.flags.name_set:
		return
	name = side_counter_name(doc, counter)
	if name:
		doc.set_new_name(set_name=name)
