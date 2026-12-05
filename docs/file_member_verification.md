# Step 5 verification (2026-12-04)

Metadata only; existing Catalogs, source stores, manifests, ledgers and raw files
were not modified. Every inventory and schema-4 output uses a NEW filename.

## Retained inventory

The final read-only seed replay contains 17,930 repository-object records,
147,620 members and 1,400 same-stem encoding candidates (150,089,728 bytes).
Inventory collection/replay reported zero errors. Foreign-key check: zero
violations; quick_check: `ok`. Virtual directory members are not additional
physical files and their component bytes must not be counted twice.

The full report covers 5,601 studies / 9,890 projected rows. It records 7,271
membership/role changes with per-row source evidence; 2,512 require a new Class
decision. Changed scope never extends an existing Class authorization.

## Original-cohort acceptance

- MetaboLights: all 204 units in 87 studies recover every originally omitted
  additional spectral-column file. Zero unrecovered units; all 204 require a
  new Class decision. Assay rows and their biological samples are not duplicated.
- Workbench's 386 multi-encoding-archive units in 228 studies are all accounted
  for. Retained spectral listings exist in 66; 320 still contain unknown archive
  contents. Those are **not** promoted to verified twin spectra merely because
  both raw and converted archive names were declared.
- The original 56-unit / 29-study nonraw-name cohort is a heuristic, not ground
  truth. 29 units have flagged document/result archives classified as such;
  four have flagged archives that retained listings show contain spectra, and
  30 have flagged archives whose contents remain unknown. These groups overlap
  when a unit contains several archives. Method-number, supplement or quantitation
  words alone do not prove that an archive is nonspectral.
- The unit report retains 13,866 same-assay-row declared encoding associations
  and 10,386 unique-stem candidates. Counts are per projected row, not distinct
  physical spectra. Neither kind is proof of identical scan content.
- 301 projected rows have only known nonspectral/unsupported inputs and receive
  `no_supported_spectral_inputs`. mzXML/mzData remain metadata-only encodings,
  not a supported reader/conversion route in this change.

## Download estimates

Distinct repository/accession/object keys, not sums of repeated unit references:

| Scenario | Object keys | Known bytes | Unknown-size keys |
| --- | ---: | ---: | ---: |
| Declared | 351,304 | 63,086,877,404,854 | 136,642 |
| Known-role filtering, all eligible encodings | 226,055 | 61,803,948,994,068 | 121,395 |
| Raw preferred for declared assay-row pairs | 216,673 | 61,449,674,657,157 | 115,458 |

These are known-size estimates, **not** a claim that total downloads would equal
these numbers. Unknown sizes stay unknown. Member selection cannot save its
enclosing archive's download. No transfer or deletion was performed.

There are 238 additional pool transitions against the final step-4 report.
Classification-cohort outcomes remain unchanged; the changes are file eligibility
gates, not invented acquisition evidence. Complete row-level pool transitions and
membership evidence are retained with the local verification artifacts.
The combined step-3 to final step-5 comparison has 641 changed rows (the two
stepwise counts must not simply be added, because some rows change twice).

## Tests

`PYTHONPATH=src python -m unittest discover -s tests -t tests`

366 tests completed successfully (two existing skips). Added coverage includes
retained listing provenance, safe member paths, vendor folders, seed replay,
unsupported encodings, explicit document/packed-table roles, all spectral columns,
encoding associations, scope-review flags and MS1-only unit-member projection.

## Final schema-4 output

The NEW file is 6,094,471,168 bytes, finalized on 2026-12-05 JST for this
2026-12-04 verification task. It has 9,897 analysis-unit rows (including retained
legacy scopes), 9,854 aliases and 38,176 unit/member associations. The source report
is a different, source-row view and need not have an identical row count.
High-confidence headers mark 3,819 raw and 1,982 converted unit/member associations
as MS1-only; 7,734 unresolved declarations stay `declared_pending`.

All 789 dependent IDs resolve. The stage4 snapshot has 256 rows / 235 distinct IDs,
all resolved; stage4b has 241 rows / 229 distinct IDs, all resolved. Foreign-key
violations: zero; quick_check: `ok`; all 5,601 studies projected without reparse
exceptions. All five original HR unknown-intent rows were also checked directly
in the final database and retain `untargeted_unresolved` review gates.

The build's `published=true` means that its NEW local file passed validation; it
does not mean GitHub data publication or live activation. The campaign consumer
and cutover remain steps 7/8; this PR does not change a running campaign.
