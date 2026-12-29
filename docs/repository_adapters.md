# Repository adapters

## Scope

Native adapters retrieve public metadata, assay/sample tables, and download
manifests. They do not download raw data. Every response used for normalization
is preserved in `source_snapshot` through the study source payload.

## Metabolomics Workbench

`analysis_id` is the unit boundary. Declared analysis polarity,
chromatography, and instrument fields take precedence over study prose. The
factors endpoint is frequently study-level and does not always identify which
analysis owns a sample. For mixed studies, factors and shared archives are
retained with a review warning. The species comes from the study summary; the
taxonomy id is only on the study's detail page, which is not stored.

The download page states a checksum for some archives and none for others, and
the same archive can lose its checksum between two crawls. Both are listed: an
archive without one is stored with an empty `checksum`, its entry in the source
payload says `checksum_status: not_declared`, and the unit carries a warning
that names it. `download_objects` reports such an object with
`checksum_scope: none`. The reanalysis handoff repeats `checksum_status:
not_declared` on that file's entry in `files`. A consumer needs it, because an
empty `checksum` alone does not say whether the page stated none or the value
was lost. The handoff leaves it out when the study lists the same URL with a
checksum, or when an earlier snapshot did, unless the two stated sizes differ. A
size that either page does not state counts as no difference.

Results tables, PDFs and workbooks on the same page are documents, not raw data,
and are left out. An entry without a checksum whose suffix is neither an
archive's, a raw file's nor a document's is not stored either, and every unit
names it in a warning. An archive listed without a size has size 0, which
`download_objects` reports as unknown.

An archive is given to a unit by the analysis id or the polarity in its name.
Once one archive names a unit, that unit gets only the archives that do, so an
archive whose name says neither goes to no unit. It can be the main archive
beside QC archives named for a polarity, or an archive an earlier crawl shared
with every unit, whose row the new crawl then drops. Every unit of the study
names such an archive in a warning and is marked `needs_review`.

`refresh-files` updates only the file rows of named studies, for an archive the
crawl overlooked or one deposited later:

```powershell
msdial-repository-catalog --database <catalog> refresh-files --accession ST000001
msdial-repository-catalog --database <catalog> refresh-files --accession ST000001 --apply
```

Without `--apply` it prints the row changes and writes nothing. It reads one
page per study and assigns the archives as a crawl does. Unit ids and technical
fields, samples, Class proposals and run records stay as they are, which a
re-crawl does not promise. It keeps a row the page no longer lists, a row whose
archive would now go to no unit, and a checksum the page no longer states while
the size is the same, and reports all three. It writes the warnings about the
page and `needs_review` as a crawl does. It refuses while a campaign lock
exists, dry run included. An archive name may still contradict the unit's
column or polarity: the assignment reads only the analysis id and the polarity
in the name, so read the output before `--apply`.

Live validation: `ST000941` produced `AN001543` (normal-phase positive LC-MS)
and `AN001544` (normal-phase negative LC-MS). That record exposes processed
result files but no raw archive on its download page.

## MetaboLights

Each ISA assay file is one analysis unit. Technical fields, samples, and raw or
derived spectral references come from the assay. Study material and sample
table fields add biological context without changing the assay boundary.

Discovery lists every public study, whatever its `technology` field says. That
field is empty for most studies, and a study the Catalog does not know cannot be
told from one it left out. What a study holds is read from its assays, and an
assay without LC-MS or GC-MS is labelled so and enters no LC-MS or GC-MS
selection.

`separation` is the one technique the assay declares, in its file name
(`a_MTBLS1_LC-MS_positive_...`) or in the study page's technology platform:
`LC-MS`, `GC-MS` (GCxGC included), `CE-MS`, `DI-MS` (direct infusion and flow
injection), `MALDI/imaging`, `NMR`, `LC-DAD` or `GC-FID`. Only an assay that
declares none, or several at once, is inferred from the joined text of its rows,
as before. The columns `Scan polarity` and `Column type` decide polarity and
chromatography in the same way: the joined text fills only what they leave open.
A label of an indexed unit is part of its `unit_id`, so a crawl of a study
indexed under an older label gives that unit a new id (see the upsert cascade in
`storage.py`).

The study page names the assays. The service's assay listing is asked for only
when it names none, because the listing fails for some studies with HTTP 500. An
assay table that the service answers with an error fails the study, and an indexed
record stays as it is. The public ISA-Tab file of the same name is no substitute:
it can name `Blank1.d` where the service and the public folder have `Blank1.d.zip`.

Live validation: `MTBLS341` produced eight units: two GC-MS assays and six
LC-MS assays separated by tissue/material and positive/negative polarity.

## MB-POST

Every primary raw file has detailed preset metadata. Files are grouped by the
normalized `analyticalCondition` signature. Different polarity, acquisition,
chromatography, mobility, instrument, or target-omics values therefore create
different units even inside one project accession.

Live validation: `MPST000007` produced one 30-sample, negative DDA,
reversed-phase lipidomics unit. Sample, preparation, software, and analytical
condition presets remain available as verbatim sample attributes.

## MetaboBank

SDRF rows are grouped by their technical signature. Raw references are resolved
against the repository file list, including vendor-directory members and SCIEX
sidecars. ABF is used only when the SDRF provides no original vendor reference,
and that fallback is reported.

A vendor directory is stored as its member files, one row each, because each
has its own URL and MD5. The analysis-unit view groups them again: every file
under a `.raw` or `.d` segment is a member of that folder, and the folder is one
analysis input matched to the SDRF row that names it (`raw/x.raw/`).

Live validation: `MTBKS47` exposed polarity-switching LC-MS SDRF rows and a
large Waters directory-file manifest. Its metadata also contains conflicting
`untargeted` and `widely targeted` wording, so untargeted status remains unknown
and the unit requires review.

## Ion mobility

A unit is ion mobility only on its own evidence (decided 2026-10-03): an
instrument field naming a mobility instrument (timsTOF, Synapt, Vion, Agilent
6560, Cyclic IMS, HDMS), a field about ion mobility that says it was on or off,
or a container that holds mobility data. A field that says mobility was not
used names the technique too, and is read as off: "No ion mobility", "TIMS
off", "Ion mobility not used", "DDA without ion mobility". Study-level text --
a title, abstract, description or protocol shared by every unit of the study --
is never evidence.
MetaboBank MTBKS217 (a Waters Xevo G2 QTOF unit) was stored `Enabled` only
because the lipidome-atlas abstract it shares with its sibling accessions
mentions ion mobility.

The stored `ion_mobility` column is not rewritten: it is part of the technical
signature, so a corrected value would return each changed unit under a new
`unit_id` and the upsert cascade would delete the old one with its Class
proposals and run records. `ion_mobility.ion_mobility_evidence(unit)` projects
the unit's view instead, onto `enabled`, `mixed`, `none` or `unknown`, with the
source that decided it (`row_instrument`, `assay_parameter`,
`container_format`, or `study_text` for an unknown state), and the instruments
and container formats seen. `mixed` is mobility evidence beside containers that
hold none, as in MTBKS219/220, whose Bruker BAF folders sit beside TDF folders;
Interactive's per-file header check and split exclude the mobility part.
`Catalog.get_unit` carries the projection as `ion_mobility_evidence`, and the
handoff's `technical_settings.ion_mobility` is its value (`Enabled`, `Mixed`,
`Disabled`, `Unknown`).

The adapters keep storing the crawl's reading for the same reason: a crawl
re-ingests a study whose payload hash moved, so adapters that stored the
corrected value would re-key 350 units of the 2026-10-03 catalog, the pilot's
MTBKS217 negative among them, at the first routine update after a campaign
releases its lock. Storing the corrected value waits until a re-crawl keeps unit
identity, by carrying proposals and run records over to the re-keyed unit or by
keeping `ion_mobility` out of the `unit_id` and the source subrecord id.

## Review policy

The adapters never convert ambiguity into a reviewed fact. Typical review
triggers are:

- unknown LC-MS DDA/DIA/AIF mode;
- unknown or combined polarity requiring raw-header inspection or splitting;
- study-level samples that cannot be mapped uniquely to an analysis;
- shared archive files with no declared analysis ownership;
- conflicting targeted/untargeted descriptions;
- missing or unresolvable raw-data references.
