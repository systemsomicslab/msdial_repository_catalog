# Offline raw-header evidence (step 4)

This is a metadata-only import, not a raw download, campaign or cutover. Existing
Catalogs, manifests and ledgers are never opened for writing. The collector writes
a NEW evidence SQLite file; existing output names are refused.

```sh
PYTHONPATH=src python -m msdial_repository_catalog.cli collect-headers headers.sqlite \
  --analysis-root analysis --ledger campaign/ledger.sqlite
PYTHONPATH=src python -m msdial_repository_catalog.cli --database old-copy.sqlite \
  classify-report header-report --source-store sources --header-store headers.sqlite
PYTHONPATH=src python -m msdial_repository_catalog.cli --database old-copy.sqlite \
  build-schema4 new-schema4.sqlite --source-store sources --header-store headers.sqlite \
  --report-directory build-report --ledger campaign/ledger.sqlite
```

Repeat roots/ledgers as needed. An optional `--workspace-list workspaces.json`
indexes known metadata workspaces without recursively searching raw trees. Ledger
workspaces are added to that index. All indexed paths must be within the allowed
roots. No raw spectrum file is read. Without an index the scan stays at the fixed
repository/accession/workspace metadata depth.

## Attribution and provenance

`file_observation` retains the repository object URL, object content hash and
archive member, with an observation ID per hashed preflight record. It stores
polarity/switching, MS levels, acquisition with original confidence/evidence,
isolation width when available, instrument/serial, named fragmentation, extractor
version and source path. A width parsed from an extractor's median-width evidence
is labelled as such, not invented as a new header measurement. Original preflights
are retained compressed in `header_source`.

Object identity comes from explicit input lineage or an unambiguous recorded
extraction destination. Missing identity is retained as unattributed, not guessed
from the workspace label. Projection requires the current unit's member names or
a curated per-member reconciliation. A nonunique basename is insufficient; object
identity disambiguates it when known. Stage4 curated observations take precedence
over uncurated copies, and an explicit curated file selection excludes unrelated
unreviewed files. A parent identifier retained on an unsplit mwTab is not itself
a split. Actual split children still require their own
member match. Partial coverage remains visible, including expected/matched counts;
a partial MS1-only observation cannot declare the whole unit FullScan-only.

Extensionless declared names can match a unique physical member stem. A repository
object owned by exactly one technical subrecord can supply member-to-technical-unit
attribution; when an object is shared, a confident polarity can route members only
if it selects a unique declared owner. These are not inferred biological sample
aliases: coverage stays partial and a new Class mapping is required. A shared
object or workspace label alone never establishes ownership. Distinct confidently
observed modes on different files produce `Mixed` with a review disposition;
contradictory observations of the same file remain contested. Mixed units require
explicit sub-units before one Console invocation can consume them (step 7).

Ledgers are read in a consistent `mode=ro`, `query_only` transaction. A live WAL
is never read with `immutable`. A checkpointed archived ledger without sidecars
may fall back to an immutable read only when no WAL exists, with a second guard
after the snapshot. Reconciliation events and terminal/hold/split records are
retained with their sources. Historical outcomes do not automatically authorize
Class or a changed member scope; only matching unsplit scopes receive an execution
disposition. Other outcomes remain historical evidence for the campaign owner.

## Resolution and eligibility

Raw headers are above unit/study evidence but below manual decisions. Confidence
is preserved. Acquisition observations below 0.8 cannot decide on their own
(including PRM 0.65 and width-unresolved DDA 0.75); a conflicting low-confidence
observation requires review. Unknown 0.3 is not promoted to a known mode. A derived
vendor default of LC separation is not a measured separation.

Acquisition mode does not by itself establish an experiment's targeting intent:
DDA can use inclusion lists, and FullScan can be untargeted MS1 profiling. Explicit
unit-level targeted evidence remains an exclusion even with observed DDA. PRM,
FullScan-only and product-ion-only are outside this campaign's acquisition scope.
Named non-CID fragmentation and ion mobility have explicit dispositions. Switching
polarity is not an exclusion: downstream campaigns run each polarity separately.
Unresolved acquisition stays header-pending; contested fields stay in review.
High-resolution units deemed targeted only by study-level prose are retained as
`header_pending_low_priority`; unit-structured/unit-text targeted evidence still
excludes. This changes offline classification reports and new schema-4 builds,
not the pinned planner or the live database.

## One-time invalid-response retry

```sh
PYTHONPATH=src python -m msdial_repository_catalog.cli retry-invalid-sources \
  new-source-store --source-store old-source-store
```

Only validation-rejected responses are retried, once, at most one request start
per second, using the existing metadata URL allowlist and no redirects. Valid
responses are never refetched. The original store is not changed. The new store
keeps old rejected receipts/objects for diagnosis; schema-4 import preserves these
as non-current versions. Remaining failures and rejected cross-study bindings
stay review items, not accepted scientific evidence. The new output must not exist.

Steps 7/8 (campaign consumer integration and activation) are deliberately separate.
