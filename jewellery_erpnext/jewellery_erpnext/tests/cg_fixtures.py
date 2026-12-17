# Copyright (c) 2026, Nirali and contributors
# See license.txt

"""Shared fake documents for the Customer Goods test matrix (``customer_goods_matrix.md``).

Pure logic in the suite's idiom (see ``test_stock_entry_customer_ownership_guard``,
``test_snc_submit_guard``, ``test_hybrid_finding_batches``): unsaved ``_Doc`` namespaces and
``frappe._dict`` rows, site reads stubbed by key, nothing written. The real guard functions are
called with these; the guards themselves are never mocked.

Not a test module (no ``test_`` prefix), so nothing here is collected.
"""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import frappe

# --- customers ------------------------------------------------------------------------------
CUSTOMER_A = "GJCU0009"  # KG GK's own customer (GK Export) on every KGGK order
CUSTOMER_B = "GJCU0010"
REF_CUSTOMER_A = "TNCU0085"  # Hybrid end customer (Ref Customer)
REF_CUSTOMER_B = "MHCU0024"

# --- sales types ----------------------------------------------------------------------------
OUTRIGHT = "Outright"
OUTWORK = "Outwork"
HYBRID = "Hybrid"

# --- inventory types ------------------------------------------------------------------------
CUSTOMER_GOODS = "Customer Goods"
REGULAR_STOCK = "Regular Stock"

# --- items (variant letter = first character, as row_ownership reads it) --------------------
GOLD_22KT = "M-G-22KT-91.75-Y"
GOLD_24KT = "M-G-24KT-99.9-Y"
DIAMOND = "D-NT-RO-AA001-+9.5-10"
CUSTOMER_GRADE_DIAMOND = (
	"D-NT-RO-MH12A-+9.5-10"  # grade flagged is_customer_diamond_quality
)
CUSTOMER_DIAMOND_GRADE = "MH12A"
COMPANY_DIAMOND_GRADE = "6B"
CHAIN = "F-G-22KT-91.75-Y-CHA-6SC-8.00 INCH"
GOLASU = "F-G-22KT-91.75-Y-GL-GLB-1.00 INCH"
NAKSHI = "F-G-22KT-91.75-Y-NK-NKX-1.00 INCH"
POST = "F-G-22KT-91.75-Y-PO-SOP-1.60*10.00 MM"  # a finding NOT listed for Hybrid

#: Subcontracting Settings hybrid finding rules, as ``get_hybrid_finding_rules`` returns them.
HYBRID_RULES = {"Nakshi": None, "Chains": None, "Golusu": {"Golusu Bangles"}}
FINDING_ATTRIBUTES = {
	CHAIN: ("Chains", "6 Sadak Chain"),
	GOLASU: ("Golusu", "Golusu Bangles"),
	NAKSHI: ("Nakshi", "Nakshi Bangles"),
	POST: ("Posts", "Screw Post"),
}

MT_WO = "Material Transfer (WORK ORDER)"


class Doc(SimpleNamespace):
	"""SimpleNamespace with Frappe-style ``.get()``."""

	def get(self, key, default=None):
		return getattr(self, key, default)


# --- orders ---------------------------------------------------------------------------------
def pmo(
	sales_type=OUTRIGHT,
	name=None,
	customer=CUSTOMER_A,
	ref_customer=None,
	is_customer_gold=None,
	is_customer_diamond=None,
	is_customer_gemstone=0,
	is_customer_material=0,
	diamond_grade=None,
	manufacturer="MFR",
):
	"""A Parent Manufacturing Order row as ``frappe.db.get_value(..., as_dict=1)`` returns it.

	Outright defaults to company material (flags 0), Outwork to customer material (flags 1),
	Hybrid to company metal/diamond with customer findings handled by ``hybrid_findings``.
	"""
	customer_default = 1 if sales_type == OUTWORK else 0
	return frappe._dict(
		name=name or f"PMO-{sales_type.upper()}-1",
		sales_type=sales_type,
		customer=customer,
		ref_customer=ref_customer,
		is_customer_gold=customer_default
		if is_customer_gold is None
		else is_customer_gold,
		is_customer_diamond=customer_default
		if is_customer_diamond is None
		else is_customer_diamond,
		is_customer_gemstone=is_customer_gemstone,
		is_customer_material=is_customer_material,
		diamond_grade=diamond_grade,
		manufacturer=manufacturer,
	)


def outright_pmo(**kw):
	return pmo(OUTRIGHT, **kw)


def outwork_pmo(**kw):
	return pmo(OUTWORK, **kw)


def hybrid_pmo(ref_customer=REF_CUSTOMER_A, **kw):
	return pmo(HYBRID, ref_customer=ref_customer, **kw)


def mwo(order, name="MWO-WORK-1", for_fg=0, snc_done=0, snc_requirement=None, **fields):
	"""A submitted working Manufacturing Work Order on ``order``."""
	values = {
		"doctype": "Manufacturing Work Order",
		"name": name,
		"docstatus": 1,
		"for_fg": for_fg,
		"manufacturing_order": order.name,
		"manufacturing_operation": "MOP-1",
		"customer": order.customer,
		"company": "KG GK Jewellers Private Limited",
		"snc_done": snc_done,
		"snc_requirement": snc_requirement,
	}
	values.update(fields)
	return Doc(**values)


# --- batches --------------------------------------------------------------------------------
def batch(customer=None, ref_customer=None, voucher_type="Customer Subcontracting"):
	"""Batch ownership fields; ``customer=None`` is company Regular Stock."""
	return {
		"custom_inventory_type": CUSTOMER_GOODS if customer else REGULAR_STOCK,
		"custom_customer": customer,
		"custom_ref_customer": ref_customer,
		"custom_voucher_type": voucher_type if customer else None,
	}


# --- Stock Entry ----------------------------------------------------------------------------
def se_row(item_code, batch_no, order=None, idx=1, **fields):
	"""A consuming Stock Entry Detail row against ``order``."""
	values = {
		"idx": idx,
		"item_code": item_code,
		"batch_no": batch_no,
		"s_warehouse": "Waxing RM - KGJPL",
		"t_warehouse": "Waxing WO - KGJPL",
		"inventory_type": None,
		"customer": None,
		"custom_parent_manufacturing_order": order.name if order else None,
		"custom_manufacturing_work_order": None,
		"custom_variant_of": None,
		"serial_and_batch_bundle": None,
		"qty": 1.0,
	}
	values.update(fields)
	return Doc(**values)


def stock_entry(rows, stock_entry_type=MT_WO, auto_created=0, **fields):
	values = {
		"doctype": "Stock Entry",
		"name": "MAT-STE-TEST",
		"stock_entry_type": stock_entry_type,
		"manufacturing_order": None,
		"manufacturing_work_order": None,
		"custom_request_id": None,
		"auto_created": auto_created,
		"items": list(rows),
		"flags": frappe._dict(),
	}
	values.update(fields)
	return Doc(**values)


# --- SNC receivable row ---------------------------------------------------------------------
def receive_row(
	item_code=GOLD_22KT,
	qty=1.0,
	batch_customer=None,
	batch_no="B-1",
	voucher_type="Customer Subcontracting",
	batch_ref_customer=None,
):
	"""A normalized held row as ``snc._get_receivable_gold_rows`` returns it."""
	return {
		"item_code": item_code,
		"batch_no": batch_no,
		"qty": qty,
		"custom_pure_qty": round(qty * 0.9175, 3),
		"batch_customer": batch_customer,
		"customer": batch_customer,
		"batch_ref_customer": batch_ref_customer,
		"batch_voucher_type": voucher_type,
		"inventory_type": CUSTOMER_GOODS if batch_customer else REGULAR_STOCK,
		"s_warehouse": "Setting WO",
		"pcs": 1,
		"stock_reservation_entry": "SRE-1",
		"stock_reservation_entry_detail": None,
	}


def hybrid_context(order, item_codes=(CHAIN, GOLASU, NAKSHI)):
	"""What ``hybrid_findings.hybrid_settlement_context`` returns for ``order``."""
	return frappe._dict(
		pmo=order.name,
		customer=order.customer,
		ref_customer=order.ref_customer or None,
		item_codes=set(item_codes),
	)


# --- site stubs -----------------------------------------------------------------------------
@contextmanager
def ownership_guard_site(
	order, batches, variant_of=None, allow_substitution=0, warn_only=False
):
	"""Stand in for the reads of ``se_utils.validate_inventory_dimention``; yields warnings.

	``batches`` maps batch_no -> ``batch(...)``. ``variant_of`` overrides the Item variant
	letter (default: the item code's first character).
	"""
	from jewellery_erpnext.jewellery_erpnext.customization.stock_entry.doc_events import (
		se_utils,
	)

	real_get_value = frappe.db.get_value
	warnings = []

	def get_value(doctype, *args, **kwargs):
		if doctype == "Parent Manufacturing Order":
			return order
		if doctype == "Manufacturer":
			return allow_substitution
		return real_get_value(doctype, *args, **kwargs)

	def bulk_map(doctype, names, fields):
		if doctype == "Batch":
			return {n: dict(batches.get(n) or {}) for n in names if n}
		return {n: {"variant_of": variant_of or n[0]} for n in names if n}

	with patch.object(se_utils, "bulk_map", side_effect=bulk_map), patch.object(
		se_utils, "WARN_ONLY_PMO_ROW_OWNERSHIP", warn_only
	), patch.object(
		se_utils, "_log_ownership_warning", side_effect=warnings.append
	), patch("frappe.db.get_value", side_effect=get_value):
		yield warnings
