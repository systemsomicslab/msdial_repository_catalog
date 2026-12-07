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

## Source-backed manual decisions

`build-schema4 --manual-decisions decisions.json` adds reviewed classification
evidence at the existing `manual` level. Keep real decisions and source documents
outside public Git repositories. The JSON object has `schema_version: 1` and a
`decisions` list. Each decision requires:

- `decision_id`: unique review identifier;
- `unit_ids`: nonempty list of exact, current canonical unit IDs;
- `field` and `value`: canonical classification vocabulary, never Class;
- `approval`: `author` and ISO `date` (`YYYY-MM-DD`);
- `reason`: why the reviewer accepts this value;
- `source`: `document` name, relative `path`, lowercase `sha256`, `locator`
  (section heading), and full supporting `excerpt`;
- optional `column`: the approved column name, only for chromatography.

Source paths must stay within the decisions directory. Bytes are verified against
the supplied SHA-256 and embedded compressed in `document_blob`. The full record
is stored in `manual_decision`, without its local lookup path; application links
are in `manual_decision_unit`. Evidence points to the decision ID and retains the
column as its raw value when present. Approval, rationale and full excerpts are
not truncated to the evidence display limit. Validation and build metadata record
the decisions-file hash, source count and application count.

No title/filename heuristic chooses a column. Existing evidence remains, including
lower-level contradictions. Existing active manual overrides also remain evidence;
a conflicting manual value is contested, not silently replaced. Duplicate IDs or
unit/field assignments, invalid values, corrupt sources, and targets that are not
current canonical projections fail the build without publishing. Decisions never
follow aliases or propagate from historical parents to newly split children.
Explicitly review and list each intended current scope. A rebuild requires the
same input JSON and source bytes; neither Class authorization nor member-scope
review dispositions are granted or cleared by a classification decision.

For a narrowly reviewed chromatography correction to an existing **frozen,
non-live schema-4 snapshot**, use:

```sh
PYTHONPATH=src python -m msdial_repository_catalog.cli \
  --database frozen-schema4.sqlite build-schema4 new-reviewed.sqlite \
  --manual-decisions decisions.json --manual-decisions-only \
  --report-directory review-build-report
```

This mode backs up its input read-only, resolves only the explicitly targeted
chromatography fields from their retained evidence plus the new manual evidence,
and updates their projections and contested-field dispositions. It neither
reparses sources nor reclassifies unrelated fields. Existing compressed blobs,
instrument display spellings, aliases, Class/run rows, review status and scope
gates remain exact; old projection blobs remain historical. No external stores
are accepted. Other classification fields require the full schema-3/source-store
build because their derived-field dependencies must also be replayed. Snapshot
mode still requires a NEW output, reference validation and integrity checks; it
is not an in-place override operation or a cutover.

The builder deliberately does not implement the campaign planner, raw-header
ingestion, file-twin reconciliation, or activation of the new Catalog. Those are
separate steps with their own review and approval boundaries.
