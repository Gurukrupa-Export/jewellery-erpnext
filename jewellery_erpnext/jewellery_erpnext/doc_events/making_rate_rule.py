"""One rule for which Making Charge Price rate a BOM *metal* row takes.

Compare the metal row's own weight (Weight In Gms) with the master's "Rate per gm From Wt
Threshold":

* threshold < weight  -> Rate per pc: making rate = Rate per pc, making amount = Rate per pc.
* otherwise           -> Rate per gm: making rate = Rate per gm, making amount = Rate per gm x weight.

A blank / 0 threshold is just 0, which is less than any weight, so it takes Rate per pc.
Findings keep their own rule.
"""

from frappe.utils import flt


def metal_uses_rate_per_pc(metal_weight, threshold):
	return flt(threshold) < flt(metal_weight)
