# Full new-file build verification, 2026-12-04

The schema-4 builder completed against a consistent, read-only schema-3 snapshot
and the complete external metadata store. It published a **NEW 5,605,048,320-byte
database** after validation. No live Catalog, campaign code, ledger, service setting,
Class authorization or cutover configuration was modified.

## Preservation and resolution

| Check | Result |
|---|---:|
| Original units / old-to-canonical aliases | 9,854 / 9,854 |
| Canonical identities after identity-only coalescing | 9,853 |
| Proposals retained / proposal aliases | 675 / 675 |
| Class assignments retained | 53,320 |
| Analysis runs retained | 461 |
| Manual overrides retained and applied as evidence | 2 |
| Duplicate sample rows coalesced with original data preserved | 859 |
| Dependent-ID audit resolution | 789 / 789 |
| Stage4 distinct Catalog ID resolution (256 ledger rows) | 235 / 235 |
| Stage4b distinct Catalog ID resolution (241 ledger rows) | 229 / 229 |
| Unresolved references / foreign-key violations | 0 / 0 |
| SQLite quick-check | ok |

The current dependent-ID file contains 789 IDs rather than the design's earlier
787. Every supplied ID was checked, not just the first 787. External ledger IDs
were read without rewriting them. Original ratifications and external curated
digests remain historical records, not new approvals of regenerated scopes.

## Imported sources and projections

- 16,396 source documents: 16,367 valid and 29 rejected diagnostic responses.
- 16,372 distinct compressed response blobs (including deduplication of empty responses).
- All 5,601 studies reparsed, **zero adapter reparse failures**.
- 9,834 current projections, 98,340 resolved field rows and 273,722 evidence rows.
- 9,897 retained/current unit rows in total; 89 lineage edges. Counts differ from
  the report's projected rows because canonical identities coalesce old scopes,
  and historical parents are deliberately retained separately from current children.
- 32 units lack an applicable mwTab (invalid/malformed source IDs, rejected responses
  or cross-study bindings). They are flagged, not populated from unrelated studies.
- The complete mixed-acquisition benchmark was replayed using only responses embedded
  in the new database, with no network or external source folder: 236 MS1-only,
  48 DDA and 36 DIA records, all matching their stored canonical projections.

The source manifest hash in the build report is
`e82c1705f522754c2cc8227023c6832ee73ca1b1e6ecb13dc5cd4aeaf2a5a7ca`.
It hashes canonical URL/hash pairs in receipt-filename order. A separately generated
URL-sorted audit manifest is a different serialization, not a different source set.

## Review dispositions, not execution permission

The new file records 756 contested units, seven duplicate member scopes, ten empty
member scopes, 63 historical-only/superseded scopes and 2,276 changed member scopes.
These counts overlap and are **not** independent exclusion totals. A structural
validation pass establishes reference integrity, not scientific validity, file
attribution or campaign authorization. Current projections cannot silently reuse an
old member set's approval. Consumers must inspect dispositions and original proposal
scope; the campaign-facing consumer implementation remains a separate step.

Scientific metadata acceptance is documented in
[the stored-source verification](stored_sources_verification.md). It remains partial
for absent or contradictory acquisition metadata and lower-confidence targeted
claims. Header observations, file/member reconciliation, author review and cutover
are not silently claimed complete by this build.

## Tests

`PYTHONPATH=src python -m unittest discover -s tests -t tests` ran **345 tests**, OK,
with two existing skips. Builder tests cover new-file publication, source preservation,
split scopes, embedded response replay, manual evidence, refusal to replace an
existing file and refusal to publish unresolved external references. The schema-3
input still reports schema 3 and contains no alias migration tables.
