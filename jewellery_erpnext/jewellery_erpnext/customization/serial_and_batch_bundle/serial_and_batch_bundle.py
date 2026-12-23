import frappe
from jewellery_erpnext.jewellery_erpnext.customization.serial_and_batch_bundle.doc_events.utils import (
	update_parent_batch_id,
)
from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import get_available_serial_nos
from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import SerialandBatchBundle
from collections import defaultdict
from frappe.utils import add_days, cint, cstr, flt, get_link_to_form, now, nowtime, today
from frappe.query_builder.functions import CombineDatetime, Sum
from frappe import _, _dict, bold
import hashlib
import inspect


def _method_source_hash(method):
	"""sha256 of a method's source with trailing spaces and blank lines dropped."""
	lines = (line.rstrip() for line in inspect.getsource(method).splitlines())
	return hashlib.sha256(
		"\n".join(line for line in lines if line).encode()
	).hexdigest()


# ERPNext 16.60.0 SerialandBatchBundle.check_future_entries_exists
# (erpnext/stock/doctype/serial_and_batch_bundle/serial_and_batch_bundle.py:1148-1230).
# The fast path below copies its decisions; on any other ERPNext body (16.51/16.52 join the parent,
# 16.61+ already split the query upstream) the override calls super() unchanged.
FUTURE_CHECK_SOURCE_HASHES = {
	"b844694683e9c1b6e0bca0147f81f0e1496a726061034e68adbebb2ed6413455"
}
try:
	FUTURE_CHECK_FAST_PATH = (
		_method_source_hash(SerialandBatchBundle.check_future_entries_exists)
		in FUTURE_CHECK_SOURCE_HASHES
	)
except (OSError, TypeError):
	FUTURE_CHECK_FAST_PATH = False

# site -> whether tabSerial and Batch Entry has an index led by serial_no (ERPNext 16.53+ declares
# it; patches/add_sbe_serial_no_index builds one where the site's sync did not). Without it the split serial query picks a range on `parent` and is slower than the OR's
# full scan, so the override keeps the original query. Indexes only change on migrate, which
# restarts the workers.
_SERIAL_NO_INDEX = {}


def has_serial_no_index():
	site = getattr(frappe.local, "site", None)
	if site not in _SERIAL_NO_INDEX:
		_SERIAL_NO_INDEX[site] = bool(
			frappe.db.sql(
				"""SHOW INDEX FROM `tabSerial and Batch Entry`
				WHERE Seq_in_index = 1 AND Column_name = 'serial_no'"""
			)
		)
	return _SERIAL_NO_INDEX[site]


def after_insert(self, method):
	update_parent_batch_id(self)

class SerialNoDuplicateError(frappe.ValidationError):
	pass

class CustomSerialandBatchBundle(SerialandBatchBundle):
	def validate_serial_nos_duplicate(self):
		# Don't inward same serial number multiple times
		if self.voucher_type in ["POS Invoice", "Pick List"]:
			return

		if not self.warehouse:
			return

		if self.voucher_type in ["Stock Reconciliation", "Stock Entry"] and self.docstatus != 1:
			return

		if not (self.has_serial_no and self.type_of_transaction == "Inward"):
			return

		serial_nos = [d.serial_no for d in self.entries if d.serial_no]

		purchase_type = "Branch Purchase"
		if self.voucher_type == "Purchase Receipt" and self.voucher_no:

			if (
				frappe.db.get_value("Purchase Receipt", self.voucher_no, "purchase_type")
				== "FG Purchase"
			):
				purchase_type = "FG Purchase"

		kwargs = frappe._dict(
			{
				"item_code": self.item_code,
				"posting_date": self.posting_date,
				"posting_time": self.posting_time,
				"serial_nos": serial_nos,
				"check_serial_nos": True,
				"purchase_type": purchase_type
			}
		)
		# frappe.throw(f"{kwargs}")
		if self.returned_against and self.docstatus == 1:
			kwargs["ignore_voucher_detail_no"] = self.voucher_detail_no

		if self.docstatus == 1:
			kwargs["voucher_no"] = self.voucher_no

		available_serial_nos = get_available_serial_nos(kwargs)
		# frappe.throw(f"{kwargs['purchase_type']}")
		if kwargs["purchase_type"] not in ["Branch Purchase", "FG Purchase"]:
			for data in available_serial_nos:
				if data.serial_no in serial_nos:
					self.throw_error_message(
						f"Serial No {bold(data.serial_no)} is already present in the warehouse {bold(data.warehouse)}.",
						SerialNoDuplicateError,
					)

	def throw_error_message(self, message, exception=frappe.ValidationError):
		frappe.throw(_(message), exception, title=_("Error"))

	def check_future_entries_exists(self, is_cancelled=False):
		"""Same result as ERPNext 16.60.0, without the OR that defeats the indexes.

		For a serial item (not Stock Reconciliation, serial check not skipped) 16.60.0 runs one query
		with ``serial_no IN (S) OR (warehouse = W AND voucher_type = 'Stock Reconciliation')`` under
		common filters, then throws if it finds any row. MariaDB cannot serve that OR from one index, so
		on a warehouse with tens of thousands of entries every bundle costs ~0.4 s. The two halves are
		run here as separate indexed queries with the same common filters: their union is exactly the
		OR's row set. Nothing found -> return, as the original does. Anything found -> super(), which
		re-runs the original query and throws the original message and exception. Every other bundle
		shape, and a site without the serial_no index, goes straight to super().
		"""
		if (
			not FUTURE_CHECK_FAST_PATH
			or not self._future_check_can_split()
			or not has_serial_no_index()
		):
			return super().check_future_entries_exists(is_cancelled=is_cancelled)

		from erpnext.stock.valuation_adjustment import is_adjustment_voucher

		if is_adjustment_voucher(self.voucher_type, self.voucher_no):
			return

		serial_nos = [d.serial_no for d in self.entries if d.serial_no]
		if not serial_nos:
			return super().check_future_entries_exists(is_cancelled=is_cancelled)

		child = frappe.qb.DocType("Serial and Batch Entry")
		branches = (
			child.serial_no.isin(serial_nos),
			(child.warehouse == self.warehouse)
			& (child.voucher_type == "Stock Reconciliation"),
		)
		for branch in branches:
			if self._future_entries_query(child).where(branch).limit(1).run():
				return super().check_future_entries_exists(is_cancelled=is_cancelled)

	def _future_check_can_split(self):
		# the 16.60.0 branch that builds "serial_no IN (S) OR (warehouse SR)"; also the early return
		# for Landed Cost Voucher stays with super()
		return bool(
			not (self.flags and self.flags.via_landed_cost_voucher)
			and self.voucher_type != "Stock Reconciliation"
			and not self.flags.ignore_validate_serial_batch
			and self.has_serial_no
		)

	def _future_entries_query(self, child):
		# common filters of ERPNext 16.60.0 check_future_entries_exists, unchanged
		return (
			frappe.qb.from_(child)
			.select(child.serial_no)
			.where(
				(child.parent != self.name)
				& (child.item_code == self.item_code)
				& (child.docstatus == 1)
				& (child.is_cancelled == 0)
				& (child.type_of_transaction.isin(["Inward", "Outward"]))
			)
			.where(child.posting_datetime > self.posting_datetime)
		)
