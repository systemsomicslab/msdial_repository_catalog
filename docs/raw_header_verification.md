# Step 4 verification (2026-12-04)

This is an offline, metadata-only verification, not activation of the new Catalog.
The existing schema-3 Catalog and campaign ledgers were read only. Source response
retry used a separate store, with no more than one request start per second.

## Frozen input and observations

- 5,601 studies, 9,890 projected analysis rows across the four adapters.
- 763 indexed metadata workspaces (737 have attributed observations); 39,679 deduplicated preflight observations,
  29,915 file identities, and 9,040 curated attribution rows.
- 4,592 observations have no attributable repository object and cannot decide a
  unit merely because they were found in its workspace.
- Collection counters now normalize workspace separators before visiting them.
  Earlier progress totals of 1,522 workspaces / 79,316 records counted visits,
  not unique stored observations; the stored primary keys prevented duplication.
- All 29 validation-rejected responses were retried once. None recovered:
  23 mwTab identity failures, 4 summary identity failures and 2 conflicting
  mwTab header responses remain explicit failures. This was not a network outage.

## Fixed-cohort acceptance

The following are the original cohort identities, not cohorts reselected after
classification. Repeated unit identifiers are counted as separate source rows.

| Original cohort | Decided | Contested | Unknown |
| --- | ---: | ---: | ---: |
| Workbench acquisition (965) | 763 | 86 | 116 |
| Previously contested Workbench acquisition (47) | 6 | 41 | 0 |
| Previously unknown Workbench acquisition (138) | 22 | 0 | 116 |
| Otherwise-eligible HR contested Workbench acquisition (65) | 7 | 58 | 0 |

The six newly decided formerly-contested rows are four DDA, one Mixed and one
FullScan. The 22 formerly-unknown rows are eleven DDA and eleven Mixed. Mixed is
a decided observation of different file modes, **not** permission to run them
together; it carries a sub-unit review disposition. Insufficient coverage and
weak or conflicting evidence remain visible rather than being forced to DDA.

All 587 original QqQ rows remain untargeted=false and outside the pool. Of the
175 HR untargeted-intent cohort, 170 remain false and five remain unknown. The
deciding levels of the 170 are unchanged: 120 study-text and 50 unit-level. The
study-text-only cases can be low-priority header-pending; observed DDA alone does
not override explicit targeting intent. Other eligibility/disposition gates still
apply, so not all 120 become runnable or header-pending.

There are 407 pool transitions against the step-3 source-reparse report. The local
acceptance artifacts contain every row's old/new pool, reasons, dispositions and
classification evidence. No campaign Class approval is copied to changed scope.
The five unknown intent values and three rejected cross-study bindings remain
review items.

The report applies the same `untargeted_unresolved` review gate as the schema-4
builder when a formerly targeted row no longer has evidence that resolves intent.
Those five rows cannot silently become declared pool entries.

## Tests

`PYTHONPATH=src python -m unittest discover -s tests -t tests`

356 tests completed successfully (two existing skips). The added coverage includes
live WAL read-only snapshots, archived ledgers, weak confidence, partial coverage,
curated file selection, ambiguous/shared objects, split scopes, targeting intent,
switching polarity, retries and path-separator normalization.

The NEW schema-4 file is 5,897,568,256 bytes. It embeds 16,396 source documents
(16,367 valid, 29 rejected), 39,679 observations, 168 reconciliation events and
611 historical campaign outcomes. All 5,601 studies were projected with no
reparse exceptions. Missing mwTabs remain explicit, not invented evidence.

All 789 dependent IDs resolve. The live stage4 snapshot's 256 rows / 235 distinct
Catalog IDs and stage4b snapshot's 241 rows / 229 distinct IDs also all resolve.
Foreign-key violations: zero; `PRAGMA quick_check`: `ok`. These counts are read-only
snapshots, not a lock or guarantee about later campaign writes. No cutover or
campaign-consumer change is included here.
