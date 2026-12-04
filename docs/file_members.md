# File-level inventory and encodings (step 5)

The inventory reads surviving download-store `entry.json` and `members.tsv`
metadata, not raw files. Older downloads can use checksum-verified extraction
listings retained beside their run manifests. Inputs and existing databases are
never changed; each collection/build writes a NEW file. This is not a campaign,
handoff change or cutover.

```sh
PYTHONPATH=src python -m msdial_repository_catalog.cli collect-members members.sqlite \
  --analysis-root analysis --workspace-list workspaces.json
PYTHONPATH=src python -m msdial_repository_catalog.cli --database old-copy.sqlite \
  classify-report file-report --source-store sources --header-store headers.sqlite \
  --member-store members.sqlite
PYTHONPATH=src python -m msdial_repository_catalog.cli --database old-copy.sqlite \
  build-schema4 new-schema4.sqlite --source-store sources --header-store headers.sqlite \
  --member-store members.sqlite --report-directory build-report
```

Roots may repeat; the optional JSON workspace index accelerates the fallback
scan without searching raw trees. `collect-members --header-store headers.sqlite`
can also seed a new combined evidence store by read-only backup. It does not
change the input header store.

`--seed-member-store prior-members.sqlite` replays an existing read-only inventory
and additional fallback listings into a NEW file, without rescanning its download
objects. Roles and candidate twins are recomputed. It cannot be combined with a
header-store seed.

## Objects and members

`repository_object` identifies the repository/accession, download URL and known
object SHA-256. `member` records the archive-relative path, size, role and retained
listing hash/source. Vendor directory inputs are represented as logical container
members, with their component files kept separately as `vendor_internal`.
Directory bytes aggregate components; they must not be added a second time to
the component bytes when computing expanded storage. `unit_member` in a NEW
schema-4 build associates the current unit with unambiguous matching members.

A basename shared by different objects is not an attribution without a unique
object/member match. Missing listings stay missing; remote metadata does not
pretend to be an extracted archive listing. Unit projections retain their declared
file references even when no downloaded member inventory exists yet.

Roles distinguish raw inputs, converted mzML, unsupported converted encodings,
documentation, results, auxiliary/vendor files and archives needing inspection.
An observed spectral member can correct an archive's misleading filename role.
An uninspected archive stays unknown rather than being advertised as known raw.
`supported` means a recognized MS-DIAL format family, not a guarantee that every
vendor variant or operating system has a reader. **mzXML and mzData are metadata
only, not supported MS-DIAL inputs.** High-confidence matching FullScan headers
mark per-unit members as MS1-only, even inside an otherwise DDA acquisition.
Verified header-selected members can resolve technical file references even when
repository sample aliases differ. Unreconciled declarations then remain
`declared_pending`, not promoted to verified inputs. This does not infer biological
sample identity or extend a Class approval.

## Encoding relationships

`file_twin` records same-stem **candidates** from retained listings. The unit
projection also records candidates among repository-declared files, including
different directories with a unique matching basename stem. Names alone do not
prove identical scans and do not cause automatic byte savings or deletion.

MetaboLights preserves all raw/derived spectral columns, including numbered and
duplicate TSV headers and list-valued cells. Each file retains its source column
and assay-row index. Each biological sample stays one row with `spectral_files`
and `spectral_file_columns`; file references are not Class factors. Raw/derived
files declared on the same row are recorded as `declared_assay_row` relationships,
not experimentally verified equivalence. A changed sample/member scope is flagged
as requiring a new Class decision. No approval is extended or copied.

## Reports and bytes

`classify-report --member-store` adds `membership_changes.tsv`: every changed unit,
the before/after file sets, file-role/source-column evidence and whether a new
Class decision is required. Unit JSON retains encoding relationships and file
roles. `summary.json` gives three distinct-object download scenarios:

- repository-declared objects;
- role-filtered objects (all eligible encodings kept);
- raw preferred only for repository-declared assay-row encoding pairs.

A shared archive is counted once, not once per member or unit. Choosing a member
does not save its enclosing archive's download. Unknown sizes are counted and
reported, not filled in with invented values. These are estimates of a future
selection, **not transfers, deletions or a new planner policy**. The campaign
owner implements that policy in step 7 after reviewing this data model.
