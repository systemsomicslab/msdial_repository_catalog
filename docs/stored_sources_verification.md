# Full stored-source verification, 2026-12-04

The input was a consistent, read-only schema-3 snapshot: 5,601 studies and 9,854
legacy analysis units. The live campaign Catalog, campaign locks, code and ledgers
were not changed. No raw data was downloaded. Source collection used one collector,
durable request-start spacing of at least one second, and no automatic redirects.

## Source collection

All 4,508 stored Workbench studies were visited. All **16,396 distinct valid metadata
URLs** have stored response bytes: 4,508 summaries, 4,508 HTML detail pages and 7,380
analysis mwTabs. There are no missing responses for these URLs. The old payloads
contain four malformed analysis-ID entries and three repeated valid analysis IDs;
these do not create additional valid metadata URLs.

- Valid for scientific extraction: 4,504 summaries, 4,508 detail pages, 7,355 mwTabs.
- Rejected responses: 29 (25 empty, four missing/conflicting/mismatched identities).
  Their original bytes remain available for diagnosis, not scientific evidence.
- Three additional study/analysis bindings refer to a valid mwTab naming a different
  study. They are quarantined for that requesting study, not reassigned silently.
- Legacy DATATRACK-only mwTabs: 55 revalidated offline with explicit URL binding.
- Compressed objects: 480,794,823 bytes; receipts: 7,431,006 bytes. The whole store,
  including collection logs/checkpoints, was 489,195,929 bytes at verification.
- All 4,504 valid REST summaries returned `CC BY-NC-ND` and its 4.0 license URL.
  Four empty summaries do not establish a license. Observations retain their date.
- A complete resume/revalidation fetched zero responses: cached successes were not
  downloaded again. Rejected responses also remain immutable.

## Offline replay and acceptance

All four adapters implement offline `reparse_units`. The explicit mixed-acquisition
benchmark reconstructs 236 MS1-only, 48 DDA and 36 DIA sample records. A sample with
conflicting factors remains contested; MS level 2 alone is not treated as DDA.

The full report covers every input study and legacy unit. Its 9,890 projected rows
are **not** a count of distinct canonical units: splitting and overlapping old scopes
can produce multiple rows. Each row retains its legacy parent ID.

The fixed acceptance cohorts are reproduced from the original audit and step-1
report, rather than replaced by newly selected cohorts:

| Cohort | Size | Decided | Contested | Unknown |
|---|---:|---:|---:|---:|
| Workbench acquisition: stored DDA/DIA/AIF, legacy stored-payload rerun Unknown | 965 | 780 | 47 | 138 |
| QqQ newly entering the step-1 planner acquisition-unknown pool | 587 | 587 | 0 | 0 |
| HR Workbench stored untargeted=0 newly entering the audit-comparable pool | 175 | 170 | 0 | 5 |

The 780 acquisition decisions are 683 DDA, 46 AIF, 40 DIA, eight FullScan and three
SWATH. A previous DDA label is not used as ground truth where source evidence says
FullScan. The QqQ decisions establish targeted eligibility, not invented MRM/SRM
transition observations; all 587 leave the potential untargeted pool.

The 170 untargeted decisions are `false`: two use unit-structured evidence, 48 use
unit text and 120 use study text. The deciding level remains visible. Study-text
decisions are not promoted to unit-level declarations or header confirmations.

**Scientific acceptance is partial**, not 965/965: metadata cannot resolve the
remaining missing or contradictory modes. They require header observations or
author review. The five remaining untargeted values stay unknown, never forced true.
No report result constitutes a new Class approval or permission to run a campaign.

## All pool changes

The report emits every changed row with source evidence and legacy lineage in
`pool_changes.tsv`; `units.jsonl` also includes unchanged rows and all evidence.
Counts below are projected report rows, not distinct studies or canonical units.

| Repository | Enters | Leaves | Moves between pools |
|---|---:|---:|---:|
| MB-POST | 0 | 25 | 1 |
| MetaboBank | 17 | 5 | 3 |
| MetaboLights | 51 | 204 | 168 |
| Workbench | 407 | 686 | 185 |

Switching remains eligible for separate positive/negative runs. Contested pool
fields stay out. These are report projections, not changes to the pinned planner.

## Tests and author decisions

Step 3: `PYTHONPATH=src python -m unittest discover -s tests -t tests` ran 335 tests,
OK, with two existing skips. Tests cover response caching, rate limiting, invalid
sources, source binding, all offline adapters, factor splits and evidence scope.

Before campaign-facing activation, the author must decide how to resolve the 185
non-decided acquisition records and five unknown untargeted records, and whether
the 120 study-text-only targeted decisions need stronger evidence. Existing curated
header observations are the next evidence source; no new raw download is implied.
Source-ID anomalies remain quarantined until reviewed. Schema-4 identity/build
verification is documented separately. Campaign consumer changes and cutover are
not part of this step.
