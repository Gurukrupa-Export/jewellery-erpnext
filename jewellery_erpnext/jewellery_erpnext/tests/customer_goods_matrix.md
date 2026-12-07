# Customer Goods Test Case matrix (kggk_uat, with a kggk_prod column)

Maps every ID in the client PDF "Customer Goods Test Case" to the code that implements it on
`kggk_uat`, the planned test (all new tests go in `test_customer_goods_matrix.py`, built on
`cg_fixtures.py`), and a status.

The kggk_prod column records the port on `kggk_prod`. Its "pass" was seen only in a no-database
harness (every site read stubbed); a real `bench run-tests` on a migrated test site is still due.

Paths are relative to the app root (`jewellery_erpnext/`). `JE/` = `jewellery_erpnext/jewellery_erpnext/`.
Status: **covered** = an existing test already proves it (a thin named test is still added);
**new** = guard exists, no test proves it yet; **gap** = no guard for the rule (see "Gaps" below).
"Settlement" in the PDF = Create SNC (`snc.create_snc`) for work orders; `cg_settle` is the
Customer Gold return Material Request settle, a different flow.

## Outright (company material default)

| ID | Implementing code (verified) | Planned test | Status | kggk_prod |
|---|---|---|---|---|
| OR01 | `JE/customization/stock_entry/doc_events/se_utils.py:validate_inventory_dimention` (company gold + normal-grade company diamond pass, no warning); `snc._row_needs_settlement` False for a company row | `test_cg_outright_rules.py::TestOutrightRules::test_OR01_company_only_wo_works` | pass | pass |
| OR02 | `snc._row_needs_settlement` (regular order: `bool(batch_customer)`) + `snc.validate_snc_before_submit` | `test_cg_outright_rules.py::TestOutrightRules::test_OR02_customer_metal_blocks_snc` | pass (ref `test_snc_submit_guard::TestRowNeedsSettlement`) | pass |
| OR03 | `snc.validate_snc_before_submit` ("Gold Settlement Pending", live `validate_button_visibility` fallback) | `test_cg_outright_rules.py::TestOutrightRules::test_OR03_snc_blocked_without_settlement` | pass (ref `TestSncSubmitGuard::test_blocks_when_sibling_needs_snc_and_not_done`) | pass |
| OR04 | `snc.create_snc` (owner None = company gold replaces customer gold, sets `snc_done`) then `validate_snc_before_submit` passes | `test_cg_outright_rules.py::TestOutrightRules::test_OR04_settlement_done_snc_created` | pass | pass |
| OR05 | `snc.create_snc` -> `_no_owner_stock_message` throw ("Regular metal not available") before any receive/transfer | `test_cg_outright_rules.py::TestOutrightRules::test_OR05_company_stock_unavailable_blocks_settlement` | pass (ref `TestSncLenderSwap::test_no_lender_and_no_store_stock_throws_before_anything_is_booked`) | pass; prod throws "No available stock for <owner>" (no lender step) |
| OR06 | NEW `filters_query.refuse_customer_grade_diamond` (Outright/Hybrid, `is_customer_diamond`=0), called from `se_utils.validate_inventory_dimention` on hand-built D rows of consuming entries only (`se_utils.GRADE_GUARDED_SE_TYPES`: Material Transfer (WORK ORDER), Manufacture, Material Transfer For Manufacture); returns / department moves / repair / repack pass | `test_cg_outright_rules.py::TestOutrightRules::test_OR06_customer_grade_diamond_in_wo_blocked`, `test_OR06_normal_grade_and_outwork_still_pass`, `test_OR06_return_of_held_customer_grade_stone_passes` | pass; G1 closed for Stock Entry (fails without the guard) | pass |
| OR07 | `se_utils.validate_inventory_dimention`: customer-owned diamond hard throw (existing) + customer-grade company stone (new G1 guard), both despite warn-only / manufacturer allowance | `test_cg_outright_rules.py::TestOutrightRules::test_OR07_customer_diamond_manual_se_blocked` | pass (fails without the guard) | pass |
| OR08 | `JE/doc_events/material_request.py:validate_customer_diamond_grade` now calls `refuse_customer_grade_diamond` before the customer-diamond early return | `test_cg_outright_rules.py::TestOutrightRules::test_OR08_customer_grade_diamond_pmo_mr_blocked`, `test_OR08_normal_grade_and_outwork_request_pass` | pass; G2 closed (fails without the guard) | pass |
| OR09 | `ownership_priority.tiered_allocate` / `loss_rank` (company first, then customer) | `test_cg_outright_rules.py::TestOutrightRules::test_OR09_mixed_metal_loss_from_both`; `test_OR09_loss_proportional_per_pdf` (expectedFailure) | pass for "from both"; **gap G5** proportional rule kept as expected failure, needs client confirmation | same as uat (G5 expectedFailure) |
| OR10 | `snc.create_snc` (metal -> `find_owner_rm_warehouse` + `create_repack_metal_conversion`; finding -> same finding only) + `_assert_same_item_class` (compares `Item.variant_of`, M vs F, not `item_group`) | `test_cg_outright_rules.py::TestOutrightRules::test_OR10_24kt_settlement_converts_metal_only` (also finding -> metal refused); `test_snc_submit_guard.py` class tests | pass | pass; class check replaces the `_assert_same_item_group` port of 5dd2ac57 |

## Outwork (customer material default)

| ID | Implementing code | Planned test | Status | kggk_prod |
|---|---|---|---|---|
| OW01 | `se_utils.validate_inventory_dimention` (own metal + diamond pass, nothing logged); `snc._mwo_needs_settlement` False | `test_cg_outwork_rules.py::TestOutworkRules::test_OW01_customer_only_wo_works` | written, not run | pass |
| OW02 | `ownership_priority.consume_rank` (customer first), `row_ownership.resolve_batch_ownership` (batch wins over row), `se_utils.validate_inventory_dimention` | `test_cg_outwork_rules.py::TestOutworkRules::test_OW02_customer_metal_consumed` | written, not run | pass |
| OW03 | `snc._row_needs_settlement` (customer-gold order, company batch -> True), `snc._mwo_needs_settlement` | `test_cg_outwork_rules.py::TestOutworkRules::test_OW03_company_metal_requires_settlement` | written, not run | pass |
| OW04 | `se_utils.validate_inventory_dimention` on Outwork with `is_customer_diamond=0`; `resolve_batch_ownership` keeps diamond Regular Stock and gold Customer Goods | `test_cg_outwork_rules.py::TestOutworkRules::test_OW04_company_diamond_tracked_separately` | written, not run; G6 open (with `is_customer_diamond=1` a company diamond is refused, not tracked) | pass |
| OW05 | `snc.validate_snc_before_submit` ("Gold Settlement Pending") | `test_cg_outwork_rules.py::TestOutworkRules::test_OW05_snc_blocked_without_settlement` | written, not run (also `test_snc_submit_guard::test_blocks_when_sibling_needs_snc_and_not_done`) | pass |
| OW06 | `snc.validate_snc_before_submit` (snc_done sibling passes), `snc.validate_button_visibility` False after settle | `test_cg_outwork_rules.py::TestOutworkRules::test_OW06_settlement_then_snc_ok` | written, not run | pass |
| OW07 | `ownership_priority.tiered_allocate` (company tier first, spill to customer) | `test_cg_outwork_rules.py::TestOutworkRules::test_OW07_both_metals_loss_from_both` | written, not run; asserts current waterfall; G5 open (PDF says proportional) | pass |
| OW08 | `snc._row_needs_settlement` False for own batch, `_mwo_needs_settlement` False, FG submit with "Not Need" passes | `test_cg_outwork_rules.py::TestOutworkRules::test_OW08_customer_only_settlement_not_mandatory` | written, not run | pass |
| OW09 | `snc.create_snc` throws (no owner store stock, no lender) before any entry is booked | `test_cg_outwork_rules.py::TestOutworkRules::test_OW09_company_stock_insufficient_blocks` | written, not run | pass; prod message "No available stock for <owner>" |
| OW10 | `se_utils.validate_inventory_dimention` strict D lane: company or other-customer customer-grade diamond refused despite warn-only; own passes | `test_cg_outwork_rules.py::TestOutworkRules::test_OW10_customer_diamond_invalid_flow_blocked` | written, not run; no grade guard in se_utils yet (G1), test uses the ownership check | pass |

## Hybrid (KGGK)

| ID | Implementing code | Planned test | Status | kggk_prod |
|---|---|---|---|---|
| HY01 | `customer_subcontracting/hybrid_findings.py:validate_hybrid_finding_batches`, `batch_is_eligible`; `snc._mwo_needs_settlement` | `test_cg_hybrid_rules.py::test_HY01_company_metal_diamond_customer_chain_ok` | pass (also `test_hybrid_finding_batches::TestValidator`) | pass |
| HY02 | same, Golusu rule (`matches_rule`) | `test_cg_hybrid_rules.py::test_HY02_golasu_same_customer_ok` | pass | pass |
| HY03 | same, Nakshi rule | `test_cg_hybrid_rules.py::test_HY03_nakshi_same_customer_ok` | pass | pass |
| HY04 | `hybrid_findings.validate_hybrid_finding_batches` now leads with the PDF message via `is_foreign_customer_batch` / `foreign_finding_message` | `test_cg_hybrid_rules.py::test_HY04_other_customer_finding_blocked` | fixed G7 -- pass (failed before) | pass |
| HY05 | `se_utils.get_fifo_batches` -> `hybrid_findings.throw_no_customer_batch` | `test_cg_hybrid_rules.py::test_HY05_rejected_no_company_finding_auto_added` | pass (reuses `TestFifo._allocate`) | pass |
| HY06 | `se_utils.validate_inventory_dimention` (customer batch refused); `filters_query.refuse_customer_grade_diamond` / `customer_grade_rows` (G1; the order's own flagged `diamond_grade` is exempt, any other flagged grade refused) | `test_cg_hybrid_rules.py::test_HY06_customer_grade_diamond_blocked`, `test_HY06_own_flagged_grade_exempt_other_flagged_refused` | pass | pass |
| HY07 | `snc._is_customer_gold` returns 0 for Hybrid where settlement need is decided (`for_settlement=True`, the default) -> `_row_needs_settlement` settles customer metal even with Customer Gold = Yes; `for_settlement=False` keeps the plain flag for lender paths | `test_cg_hybrid_rules.py::test_HY07_customer_metal_forces_settlement`, `test_HY_lender_keeps_customer_gold_flag` (uat) | fixed -- pass (failed before) | pass; prod has no lender path, so no caller passes `for_settlement=False` yet; pinned by `test_HY_customer_gold_flag_kept_outside_settlement` |
| HY08 | `batch_rename.create_parent_batches` stamps Ref Customer; validator accepts that batch | `test_cg_hybrid_rules.py::test_HY08_receipt_finding_keeps_batch` | pass (reuses `TestRefCustomerOnBatches`) | pass; child batches take the Ref Customer of the whole lane (prod has no per-row run source) |
| HY09 | `JE/doctype/employee_ir/doc_events/customer_finding_loss_gate.py:get_blocked_finding_batches`, `validate_customer_goods_finding_loss_rows` | `test_cg_hybrid_rules.py::test_HY09_no_loss_on_customer_finding` | pass | pass |
| HY10 | `ownership_priority.tiered_allocate` + `loss_rank` | `test_cg_hybrid_rules.py::test_HY10_normal_loss_company_metal` | pass | pass |
| HY12 | `snc._mwo_needs_settlement` / `_row_needs_settlement` (non-master customer finding, other-Ref finding) | `test_cg_hybrid_rules.py::test_HY12_restricted_customer_material_triggers_settlement` | fixed -- pass (failed before for Customer Gold = Yes) | pass |
| HY13 | `snc.validate_snc_before_submit` -> live `validate_button_visibility` | `test_cg_hybrid_rules.py::test_HY13_snc_blocked_while_settlement_pending` | fixed -- pass (failed before for Customer Gold = Yes) | pass |
| HY14 | `hybrid_findings.batch_is_eligible` + `is_own_hybrid_finding` exemption | `test_cg_hybrid_rules.py::test_HY14_correct_customer_batch_ok` | pass | pass |

## Common

| ID | Implementing code | Planned test | Status | kggk_prod |
|---|---|---|---|---|
| CM01 | `se_utils.validate_inventory_dimention` refusal 1 (other customer) | `test_cg_common_rules.py::TestCommonCustomerGoodsRules::test_CM01_other_customer_material_blocked`, `test_CM01_other_customer_metal_blocked_when_enforced`, `test_CM01_other_customer_metal_blocked_as_shipped` (expectedFailure) | covered for D/G and for metal when enforced; **gap G3** for metal as shipped (`WARN_ONLY_PMO_ROW_OWNERSHIP=True`) | same as uat (G3 expectedFailure on the as-shipped test) |
| CM02 | `se_utils.validate_inventory_dimention` refusals 2/3 (`row_ownership.pmo_requires_*`) | `test_cg_common_rules.py::TestCommonCustomerGoodsRules::test_CM02_invalid_source_for_sales_type_blocked`, `test_CM02_invalid_metal_source_blocked_as_shipped` (expectedFailure) | covered for D/G both directions; **gap G3** for metal as shipped | same as uat (G3 expectedFailure on the as-shipped test) |
| CM03 | `snc.validate_snc_before_submit` | `test_cg_common_rules.py::TestCommonCustomerGoodsRules::test_CM03_settlement_pending_blocks_snc` | covered | pass |
| CM04 | `snc.create_snc` pass 1 throws before any entry (`_no_owner_stock_message`) | `test_cg_common_rules.py::TestCommonCustomerGoodsRules::test_CM04_settlement_qty_insufficient_blocks` | covered (no receive/transfer/snc_done) | pass; prod message "No available stock for <owner>" |
| CM05 | `snc._find_available_owner_batch` allocation map + `_consumable_batch_qty_map` | `test_cg_common_rules.py::TestCommonCustomerGoodsRules::test_CM05_over_consumption_across_wos_prevented` | covered within one run; across runs relies on Bin/SRE free qty (**G8**, no explicit guard) | pass |
| CM06 | `row_ownership.resolve_batch_ownership` | `test_cg_common_rules.py::TestCommonCustomerGoodsRules::test_CM06_mixed_stock_tracked_per_owner` | covered | pass |
| CM07 | `ownership_priority.stamp_produce_rows_from_consumes` | `test_cg_common_rules.py::TestCommonCustomerGoodsRules::test_CM07_loss_allocated_per_ownership` | covered (pro-rata per owner); tier order of `tiered_allocate` is G5 | pass |
| CM08 | `snc.create_snc` replacement transfer mirrors received rows with owner batch | `test_cg_common_rules.py::TestCommonCustomerGoodsRules::test_CM08_snc_holds_settled_details` | covered | pass |
| CM10 | NEW `snc._throw_if_already_settled`, called at the top of `create_snc` and again inside `_prelock_settlement_counters` with a `for_update` re-read of `snc_done` | `test_cg_common_rules.py::TestCommonCustomerGoodsRules::test_CM10_duplicate_settlement_rejected`, `test_CM10_concurrent_duplicate_rejected_under_prelock`, `test_CM10_first_settlement_still_runs_under_prelock` | implemented ("Gold Settlement is already done ...", title Duplicate Settlement). `cg_settle.settle_material_request` unchanged: a repeat posts nothing and returns "nothing to settle" | pass; locked re-read is `_lock_and_recheck_settled` (MWO row lock), prod has no counter prelock |

## Gaps (where a guard should go)

- **G1 customer-grade diamond in Outright/Hybrid WO and manual SE.** Only the batch OWNER is
  checked (`se_utils.validate_inventory_dimention`, `row_ownership.pmo_requires_company_stock`).
  A company-owned (Regular Stock) diamond whose Diamond Grade attribute is flagged
  `Attribute Value.is_customer_diamond_quality` passes. The grade is enforced only at PMO save
  (`filters_query.validate_outright_grade`, called from `parent_manufacturing_order.py:_set_diamond_grade`,
  and only in automatic mode; Hybrid is not covered at all). Guard location: a grade check next to
  the D-row branch of `se_utils.validate_inventory_dimention` (and MWO BOM rows), using
  `filters_query._grade_flags` + `sales_type_expects(pmo.sales_type) == 0`.
- **G2 OR08 PMO Material Request.** `material_request.validate_customer_diamond_grade` (`before_submit`, hooks.py:596)
  returns early on a non-customer-diamond order, so a customer-grade diamond request on an
  Outright PMO is not refused. Guard: extend that function (or a sibling hook) to refuse
  `is_customer_diamond_quality` grades when `sales_type_expects(...) == 0`.
- **G3 CM01/CM02 for metal and findings.** `se_utils.WARN_ONLY_PMO_ROW_OWNERSHIP = True` (staged
  rollout) and the manufacturer allowance downgrade metal/finding mismatches to a log line. Other
  customer's metal is NOT blocked at Stock Entry; it is caught later only by SNC settlement.
- **G5 OR09/OW07 proportional loss.** `ownership_priority.tiered_allocate` takes loss Regular
  first, then customer (proportional only within a tier). PDF says "proportionally from both".
- **G6 OW04** company diamond on an Outwork order is refused outright, not tracked separately.
- **G7 HY04 wording.** Fixed: the validator now leads with the PDF message when the batch is
  another customer's / Ref Customer's Customer Goods (title stays "Customer Batch Required").
- **G8 CM05** no explicit cross-WO over-consumption guard beyond reservations/bin quantities.

PDF note: the PDF itself was not available in this worktree; IDs and expectations are taken from
the task brief.
