# Stored classification sources (0.7.1, step 3)

This is a source-only collector, not a Catalog updater. It opens the input database
using SQLite URI `mode=ro` and `PRAGMA query_only=ON`. It does not construct `Catalog`,
migrate a schema, take a campaign lock, change units, or download raw data.

## Bounded collection

```powershell
$env:PYTHONPATH = "src"
python -m msdial_repository_catalog.cli --database catalog-data/old.sqlite collect-sources catalog-data/sources --accession ST000001 --limit 1
```

The default limit is one study. Increase it explicitly only after a pilot is checked.
It requests the study REST summary, the HTML detail page, and the mwTab for each
analysis ID in that study's stored analysis records. URLs are allowlisted by kind
and identifier; no download-archive URL is accepted.

Successful responses are stored as gzip objects addressed by the SHA-256 of the
original response bytes. Per-URL receipts record URL, hash, original byte count,
content type and UTC retrieval time. Summary receipts record the license and its
URL exactly as returned, never a hard-coded license. This records the source
statement, not a legal determination about derivative works.

Only one collector may run against a source directory. Request starts are separated
by at least one second, including across restarts. Successful responses are verified
and reused without a network request. Missing/failed responses are retried on a
later invocation if no response was stored. Validation-failing responses are also
cached for diagnosis, never reused as scientific evidence or silently refetched.
They can be revalidated offline after a parser fix. Redirects are not followed,
because they would bypass the request-start limiter. Hash-corrupt sources fail
rather than being silently refetched.
The summary is checkpointed after each study. Inspect failures and rerun the same
command after fixing connectivity. A crash can leave `collection.lock`; verify that
no collector is running before removing it manually.

## Offline classification

Older mwTab documents may have only a DATATRACK_ID, with no ANALYSIS_ID header.
Recognizable legacy mwTab documents are bound by their requested per-analysis URL,
not falsely described as self-identifying. Explicit mismatched analysis IDs are
always rejected. The current binding and historical retrieval validation result
are recorded separately; a parser correction can validate cached bytes offline.

```powershell
python -m msdial_repository_catalog.cli --database catalog-data/old.sqlite classify-report catalog-data/report --source-store catalog-data/sources
```

Existing behavior is preserved without `--source-store`. With it, verified sources
are attached to copies of the stored payloads, in memory only. CH and MS metadata
are read at unit level, identified by analysis ID. The HTML detail page remains
study text. Evidence records identify the source URL plus its response hash.
Repeated mwTab fields and sample/factor records are retained. Triple-quadrupole
instrument evidence can establish targeted acquisition, but does not invent an
exact MRM/SRM mode. The report includes every pool transition, as before.
The new report pool includes Switching polarity, following the policy to process
positive and negative separately; this does not modify the pinned campaign planner.

## Offline reconstruction

All four adapters expose pure `reparse_units` methods. MetaboLights replays stored
ISA responses without a network client. MetaboBank and MB-POST regroup their own
stored rows/files using the evidence engine, not the old joined-text signatures.
Workbench uses its per-analysis mwTab sample factors. Explicit acquisition tags and
`ms_level=1` split MS1-only/DDA/DIA groups; `ms_level=2` alone never implies DDA.
Contradictions on one file remain contested and cannot duplicate that file across
groups. Member-hash suffixes do not encode the inferred acquisition label.

Reports retain `legacy_parent_unit_id` for split groups. Their temporary report IDs
are not canonical database IDs. Unit JSONL contains the entire lineage; TSVs retain
the parent ID. A legacy mutating `reparse` is refused if it would change IDs or groups.

## Separate work

- Full collection and offline replay results are in [the verification report](stored_sources_verification.md).
  Metadata-only scientific acceptance remains partial where the source is silent or contradictory.
- Canonical identity, aliases, dependent-record migration and schema-4 build tool.
- Header observations, file/member roles, campaign consumer changes and cutover.

The latter items are separate work. Do not run the legacy mutating `reparse` command on a
campaign database. In particular this collector does not authorize a schema upgrade.

Tests use synthetic payloads and temporary databases, with HTTP mocked except for
an explicitly requested local pilot. Run:

```powershell
$env:PYTHONPATH = "src"
python -m unittest discover -s tests -t tests
```
