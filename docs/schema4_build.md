# Building a separate schema-4 Catalog

This is an offline build, not an in-place migration or a cutover. Existing schema-3
applications and campaigns continue to use their existing files. Their schema guard
is unchanged. Do not point them at a schema-4 file.

## Inputs and output

Use a consistent SQLite backup of the old Catalog and a completed source store.
The tool opens its input with SQLite `mode=ro` and `query_only=ON`, pins a read
transaction, and backs it up to a temporary file beside the NEW output. It never
constructs the mutating Catalog API for that input or takes a campaign lock.

```sh
PYTHONPATH=src python -m msdial_repository_catalog.cli \
  --database old-copy.sqlite build-schema4 new-schema4.sqlite \
  --source-store catalog-sources \
  --report-directory build-report \
  --dependent-unit-list dependent-unit-ids.json \
  --ledger campaign-ledger.sqlite
```

The dependent list is an explicit JSON list of Catalog unit IDs (or a dictionary
of such lists), not an arbitrary manifest containing unrelated hashes. Repeat
the dependent-list and ledger options as needed. Ledgers are read-only; the
`catalog_unit_id` column is used rather than a campaign's own unit key.

The output must not exist. Publication is no-clobber and happens only after
foreign-key checks, SQLite quick-check and external-reference validation pass.
`validation.json` records counts and missing IDs; `build-failure.json` records a
failed build. Neither success nor failure changes service configuration, manifests,
campaign ledgers, author ratifications or the live database.

The source store is locked against concurrent collection during import/projection.
All response bytes, including validation-rejected diagnostic responses, are retained
as hashed gzip documents. Invalid responses cannot become scientific evidence.
`EmbeddedSourceStore` can replay imported responses without network access or the
original external folder. The build records a deterministic source manifest hash.

## Identity, history and current scope

`unit_alias` resolves every old ID to a canonical repository-keyed ID. A split
analysis retains its canonical parent and `unit_lineage` points to current children.
An old ID never silently resolves to an arbitrary child. Historical proposal/run
rows remain attached to their original scope. Proposal IDs/digests are rekeyed
once, with original values, assignments and member sets in `proposal_alias`.
Ratification JSON and external signed manifests are not rewritten.

`unit_projection` is the current, compressed adapter projection. Schema-4 consumers
must use `read_projected_unit`, rather than interpreting a legacy parent's frozen
sample rows as its children's current sample set. A retained historical parent
without a current projection raises `KeyError`; inspect `unit_disposition` and
`unit_lineage`. Split children receive no automatic Class approval. Scope changes,
empty scopes, duplicate member scopes, missing mwTabs and contested classifications
are explicit dispositions, not silent evidence or authorizations.

Manual overrides are retained and applied as highest-priority evidence only to
their original canonical unit, never to newly split children. Invalid canonical
override values fail the build; unmapped fields are retained and flagged for review.

The builder deliberately does not implement the campaign planner, raw-header
ingestion, file-twin reconciliation, or activation of the new Catalog. Those are
separate steps with their own review and approval boundaries.
