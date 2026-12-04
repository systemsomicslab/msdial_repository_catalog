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

## Tests

`PYTHONPATH=src python -m unittest discover -s tests -t tests`

366 tests completed successfully (two existing skips). Added coverage includes
retained listing provenance, safe member paths, vendor folders, seed replay,
unsupported encodings, explicit document/packed-table roles, all spectral columns,
encoding associations, scope-review flags and MS1-only unit-member projection.

Final NEW schema-4 dependent/ledger reference verification is recorded separately
in its build validation JSON. The campaign consumer and cutover remain steps 7/8;
this PR does not activate a new planner or change a running campaign.
