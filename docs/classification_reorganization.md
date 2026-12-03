# Classification reorganization (design, 2026-12-03)

Status: design for review. Nothing here is implemented yet. The live database stays untouched while a
campaign holds the Catalog lock.

## 1. Why

`architecture.md` promises that "an inference never overwrites its source value" and that the inference layer
carries confidence, evidence and review status. A read-only audit of the live database on 2026-12-03
(5,601 studies, 9,854 analysis units, schema 3, code 0.6.3) shows how far the implementation has drifted from
that promise. Pool selection now depends on regular expressions run over joined text, including text that
belongs to other analyses of the same study or to text the Catalog does not store.

The audit had four parts:

- the rules and unit identity;
- separation, acquisition and untargeted against each unit's own structured fields;
- the remaining fields and the file level;
- every campaign ledger and raw-header preflight record.

Its scripts and per-unit tables are kept locally beside the campaign data. Counts below are units / studies.

## 2. What the audit found

### 2.1 How the rules work today

Every `infer_*` in `adapters/common.py` joins all its arguments into one casefolded string and applies a fixed
regex order. An argument passed "first" therefore has no priority:

- **Separation:** GC beats DI, which beats LC.
- **Acquisition:** MRM beats SRM, then SIM, AIF, DIA, DDA and FullScan.
- **Ion mode:** a positive word and a negative word anywhere make the unit Both.

For Metabolomics Workbench, the joined text includes the study's HTML detail page. That page describes every
analysis of the study, and the Catalog does not store it.

### 2.2 Defects

| # | Defect | Size | Units with dependent records |
|---|---|---|---|
| D1 | Workbench units stored GC-MS whose own analysis says LC (chromatography_type, ms_type ESI). The GC words come from the unstored study page in 314 of 317. | 317-334 / 168-181 (244-247 on high-resolution instruments), 3.55 TB distinct | 0 |
| D2 | Units stored MRM, SRM or SIM on Orbitrap, QTOF, TOF or FT instruments. Causes: "SRM 1950" and other reference materials; MRM sentences about another instrument; "SIM" inside identifiers. | 185-224 / 131-153 | 0 |
| D3 | Workbench acquisition is read from the unstored page only. No stored field records it. Re-derived from stored data, 965 of 969 DDA/DIA/AIF units would become Unknown. | 965 / 522 | 570 with Class proposals |
| D4 | ion_mode Both from text while the unit's own field says one polarity or nothing. Workbench UNSPECIFIED/empty plus page text: 380 / 307. MetaboLights "Negative control" or a MAF file name: 50 / 26. | 717 / 543 stored Both | 56 proposals, 17 runs |
| D5 | target_omics: the singular "lipid" in a biology sentence makes a unit Lipidomics; "lipids", "metabolites" and "metabolic" are missed. | 440 / 204 stored Lipidomics on such text alone | some |
| D6 | MetaboBank instrument is the first SDRF column containing "instrument". That is usually the chromatograph, an autosampler or a cryostat, not the mass spectrometer. | 176 of 196 | 14 |
| D7 | untargeted: "non-targeted" also matches the targeted rule, so the unit falls to None; "targeted" in unrelated prose sets False. | 197 / 75 at None; 59 / 31 at False | 0 |
| D8 | Missing vocabulary. There is no CE-MS, IC-MS, SFC-MS or NMR separation, so some of these units are stored LC-MS. Workbench keeps 307 NMR analysis records as units, 29 of them stored LC-MS. Chromatography values outside the vocabulary sit verbatim. | 207 non-LC units (98 stored LC-MS); 1,091 / 891 off-vocabulary chromatography | few |
| D9 | Chromatography contradicts the named column. Units stored HILIC have only RP columns (including PR002464 ST004501/ST004502), units stored RP have only HILIC columns, and in some MetaboLights rows a "hilic" word beats Column type. | 93 / 65 HILIC with RP columns; 38 / 29 the reverse | few |
| D10 | Evidence rows claim `method = declared, confidence 1.0` even where they hold inferences. Separation, acquisition, ion mobility, omics and untargeted have no evidence row of their own. | 29,229 of 29,277 rows | n/a |
| D11 | `manual_override` is written but never read. A re-ingest would undo the MB-POST MPST000004 untargeted override. | 2 rows | 2 runs |
| D12 | Post-hash enrichment fills columns after unit_id is computed, so stored columns and the hashed signature differ. | 48 | 3 |
| D13 | File level. MetaboLights units omit spectral files named in a second raw-file column. Workbench lists raw and mzML/mzXML twins and documentation archives as raw archives. Workbench ms_level factor tags are never read. | 204 / 87 omit files; 386 / 228 with twins; 56 / 29 with documentation archives | some |
| D14 | Licence. The Catalog stores `CC BY 4.0` for all 4,504 Workbench studies. On 2026-12-03 the Workbench REST summary returned `CC BY-NC-ND` (license_url by-nc-nd/4.0) for the studies checked, ST000001 included. The Catalog keeps no licence history. | 4,504 studies | all Workbench work |

### 2.3 Raw headers already disagree with the Catalog

Campaigns have recorded raw-header facts for 505 units / 303 studies: 32,082 distinct files and 4.65 TB in
per-file preflight records. The Catalog holds none of them. Where headers and the Catalog disagree:

- **File manifest.** This is the largest class: in stage3b, 164 units failed attribution because Catalog file
  names did not match the archive.
- **Acquisition.**
  - 111 units declared DDA have only MS1 files among their attributed inputs.
  - 120 units were excluded as FullScan-only.
  - 30 units declared DIA read as DDA.
  - Headers resolved Unknown acquisition in 31 units.
  - PRM and product-ion-only data appear in a few units.
- **Polarity.**
  - Polarity-switching files appear in 102 units.
  - About 7 units contradict their declared polarity on their own rows.
- **Instrument model.** It differs within a vendor in 44 units.
- **Fragmentation.** No Catalog field or extractor field records it. OAD was found only from file names.

### 2.4 Identity is what makes every correction expensive

- **How it is computed.** `unit_id = sha256(repository, accession, source_subrecord_id, seven inferred fields)[:20]`.
  MetaboBank and MB-POST also group rows by the inferred signature.
- **What a correction does.** It re-keys the unit, and the re-key cascades a delete of samples, files, Class
  proposals and analysis runs.
- **What it orphans.** Manual overrides, handoff files, campaign manifests, ledgers, workspaces and download
  claims.
- **What is exposed.** 787 units have such records: 671 Class proposals and 325 units with run records.
- **The routine re-crawl risk.** A routine Workbench re-crawl re-ingests a study whenever its HTML page changes.
  It could delete up to 575 Workbench proposals and 266 run records, without any rule change.

The 2026-10-03 ion-mobility fix shows the way out: keep the stored identity-bearing value and project the
corrected value. But it does not reach pool selection. The planner selects pools by SQL on the stored
separation, acquisition_mode, untargeted and ion_mode columns.

## 3. Principles

1. **Evidence before inference, unit before study.** Each field is decided from the highest evidence level
   that speaks:
   - raw header (per file);
   - unit structured field;
   - unit free text;
   - study structured field;
   - study free text.

   Levels are never joined into one string. A lower level fills Unknown, or raises a conflict. It never
   overrides a higher one. This generalizes the ion-mobility rule of 2026-10-03.
2. **Every classified value carries its evidence:**
   - canonical value and raw value;
   - deciding level, source and source field;
   - rule id and rule version;
   - conflicts.

   "Declared" means a repository field said it, nothing else.
3. **Conflict is a state, not a coin toss.** When evidence at the deciding level disagrees, the field is
   `contested`, with every candidate kept. A contested unit is not planned automatically. Its headers, or a
   person, settle it.
4. **Identity never depends on inference.** A unit is keyed by repository identifiers. A classification change
   never re-keys a unit and never deletes its records.
5. **Consumers read the classification, not frozen columns.** The planner, the handoff and Interactive read one
   versioned classification record.
6. **Everything re-derives offline.** Every source the rules read is stored, so a rule change re-applies with
   no network.

## 4. Design

### 4.1 Classification record

There are two new tables:

- **`unit_field_evidence`.** One row per piece of evidence per field. Columns: unit_id, field, level, source,
  source_field, raw_value, canonical_value, rule_id, rule_version, observed_at, and file key for raw-header
  rows.
- **`unit_classification`.** One resolved row per unit and field. Columns: value, level, rule_version, state
  (`decided`, `contested`, `unknown`), candidates_json, evidence ids, resolved_at.

A resolver applies the precedence in section 3. The stored legacy columns stay readable for old code until
cutover, and become views of `unit_classification` afterwards.

### 4.2 Canonical vocabulary

The raw value is always kept beside the canonical one.

| Field | Canonical values |
|---|---|
| separation | LC-MS, GC-MS, CE-MS, IC-MS, SFC-MS, DI-MS, MALDI/imaging, NMR, Unknown |
| chromatography | Reversed phase, HILIC, Normal phase, Ion exchange, Mixed mode, Not applicable, Unknown; column name kept as evidence |
| acquisition_mode | DDA, DIA, AIF, SWATH, PRM, FullScan (MS1-only), MRM, SRM, SIM, Product-ion only, Mixed, Unknown |
| ion_mode | Positive, Negative, Switching (one file, both polarities), Both (separate files of each), Unknown |
| instrument | vendor, model, class (QTOF-type, FT, QqQ, ion trap, other); the class sets the peak-height step |
| fragmentation | CID/HCD, EAD, OAD, UVPD, ETD, Unknown |
| ion_mobility | Enabled, Disabled, Unknown |
| target_omics | Lipidomics, Metabolomics, Both, Unknown, with level |
| untargeted | true, false, unknown |

### 4.3 Rules per field

- **Separation.**
  - Workbench takes chromatography_type and ms_type (ESI/APCI to LC or DI per chromatography; EI/CI to GC),
    then ms_instrument_type, then the study's summary.analysis_type.
  - MetaboLights reads ISA `technologyPlatform` (stored and unused today) before assay text.
  - MetaboBank and MB-POST read their typed columns first.
  - Instrument names such as "LCMS-8060" are instrument evidence, not separation text.
- **Acquisition.**
  - Reference-material tokens (`SRM <catalogue number>`, `NIST SRM 1950`, `SRM1950`, `SRM-1957`) are removed
    before any rule reads the text.
  - Targeted words count only at unit level or in a sentence that names this unit's instrument.
  - The Workbench mwTab MS section (stored, per analysis, section 4.6) is unit-level text.
  - A study sentence such as "data independent analysis software" cannot set DIA.
- **Ion mode.** The unit's own polarity field decides. File names give unit-level evidence. Study text can
  only fill Unknown, and never makes a single-polarity unit Both.
- **Chromatography.** The declared type and the column name are both evidence. A known RP column (C18, C8,
  T3, HSS T3, PFP) under a declared HILIC, or the reverse, is `contested`.
- **Instrument.** MetaboBank reads `Parameter Value[Instrument]` exactly and keeps the chromatograph
  separately.
- **target_omics.** Unit evidence decides: the analysis or assay named lipidomics, MB-POST compounds measured,
  column chemistry. A biology sentence ("lipid metabolism") is not evidence. The word lists cover plurals and
  adjectives.
- **untargeted.** "non-targeted" and "nontargeted" are untargeted. Reference materials are removed first, as
  open PR #16 began.
- **Fragmentation and ion mobility.** Only unit fields, file names and headers decide.

### 4.4 Raw-header evidence

A new `file_observation` table is keyed by repository object plus archive member path. It holds:

- observed polarity per scan type;
- MS levels;
- acquisition class and its confidence;
- isolation width;
- instrument model and serial;
- fragmentation when the header names it;
- the extractor version.

The records are ingested from the per-file preflight JSON the campaigns already keep, for units whose file
attribution was curated. Other units are ingested with a coverage flag. Each unit's projection becomes the
`raw_header` evidence level.

Terminal scientific outcomes become unit dispositions, so a unit is never planned and downloaded again for
nothing:

- FullScan-only;
- PRM;
- product-ion-only;
- switching;
- non-CID fragmentation;
- ion mobility.

### 4.5 Identity

- **Workbench:** `unit_id` = hash(repository, accession, analysis_id).
- **MetaboLights:** `unit_id` = hash(repository, accession, assay file name).
- **MetaboBank and MB-POST:** `unit_id` = hash(repository, accession, sorted member set). A member set changes
  only when files change.

A `unit_alias` table maps every old id to its canonical id, so existing manifests, ledgers, workspaces,
handoffs and download claims still resolve. Class proposals move to the canonical id. `proposal_id` and the
approved Class digest are recomputed once at migration, and the alias table records the old digest beside the
new one so that a running manifest can still be matched.

### 4.6 Stored sources

**Workbench.**
- Store the per-analysis mwTab, at least the CH, MS and SUBJECT/SAMPLE factor sections, and the study summary
  text.
- Store the HTML detail page as study-level text only.
- Read sample factors such as `ms_level:1` and batch. A Workbench analysis can then be split into acquisition
  sub-units (MS1-only, DDA, DIA), as in PR002464, where each LC study holds 236 MS1-only, 48 DDA and 36 DIA
  files.

**All repositories.** Each implements `reparse_units`, so a rule change re-applies offline.

### 4.7 File level

- An archive member table, keyed by object URL and member path, becomes the key for file-level facts. The
  per-download member listings already exist.
- Duplicate encodings (raw beside mzML or mzXML) and documentation or results archives get roles and are not
  treated as raw inputs.
- MetaboLights reads every raw and derived spectral column of an assay row.

### 4.8 Consumers

- **Planner.** It selects pools from `unit_classification`, and from the unit dispositions, not from the
  legacy columns.
- **Handoff.** It carries each field's value, level and state.
- **Interactive.** Its accession-level `_infer_*` rules duplicate this module. When an accession is in the
  Catalog, Interactive reads the Catalog's classification and stops inferring on its own. Its own rules are
  kept only for accessions the Catalog does not hold, and then in the same evidence order.

### 4.9 Overrides and licence

- **Overrides.** `manual_override` becomes evidence at the `manual` level, re-applied at every ingest, with
  author and reason.
- **Licence.** The licence is stored per crawl with the date retrieved, so a change (D14) is visible and
  dated.

## 5. Migration and cutover

- **The live database is not written while a campaign holds the lock.** Stage4 and stage4b run code pinned
  at 0.6.3. That code reads the live database by unit_id and refuses any schema above 3.
- **Schema 4 is built as a new database file.** It is made from the stored payloads, plus a bounded crawl of
  Workbench mwTab metadata (metadata only, no raw data), with the alias table filled from the old ids. The old
  file is only read.
- **Validation before cutover.**
  - Replay every rule over the stored payloads and compare the result with the audit's per-unit tables.
  - Check that every unit with a proposal, run, handoff or manifest entry resolves through the alias table.
  - Report every unit whose pool membership changes, with its deciding evidence.
- **Cutover after stage4 and stage4b end.** Later campaigns, starting with stage4c, plan from schema 4. The old
  file is kept read-only for the old ledgers.
- **First beneficiaries.** The defect sets that touch no dependent record go first: D1, D2 and the reference
  materials. The audit estimates that unit-level evidence adds 828 high-resolution units / 475 studies to the
  LC-MS DDA/DIA pool (10.61 TB distinct), and removes 222.

## 6. Work plan

The work goes in this order. Each step is a PR with its own tests.

1. **Rule engine** (`classification/`). Evidence levels, canonical vocabulary, resolver, contested state and
   reference-material stripping, replacing `infer_*`. The adapters emit evidence instead of joined strings.
   PR #16 is folded in. Tests replay stored payload fixtures.
2. **Identity.** Repository-identifier unit_id, `unit_alias`, and migration of proposals and runs.
3. **Stored sources.** Workbench mwTab storage, plus `reparse_units` for all four adapters.
4. **Raw-header evidence.** `file_observation`, preflight ingestion and unit dispositions.
5. **File level.** Member table, file roles and MetaboLights spectral columns.
6. **Schema 4 build tool.** A new file with a validation report.
7. **Consumers.** Planner, handoff fields and Interactive reading the Catalog classification. This step is
   coordinated with the campaign code and Interactive.
8. **Cutover,** after stage4 and stage4b.

## 7. Decisions for the author

1. **Scope.** Do SFC-MS, CE-MS and IC-MS units stay outside the LC campaign, classified but not planned?
   Recommended: yes.
2. **MS1-only data** (FullScan units, and the MS1-only parts of studies such as PR002464). Recommended: classify
   them as their own units, outside campaign pools, available for guided analyses such as the PR002464
   benchmark.
3. **Contested units.** Recommended: they enter a review list and are not planned automatically; a header read
   after a download-only step can settle them when the author approves that download.
4. **Workbench licence (D14).** How does `CC BY-NC-ND` bear on redistributing spectra derived from Workbench
   data? Recommended: record it now, and hold public redistribution of Workbench-derived spectra until the
   author decides.
5. **Identity and the new-file migration (sections 4.5 and 5).** Recommended: approve. It changes the contract
   that campaign manifests and Class digests rely on.
