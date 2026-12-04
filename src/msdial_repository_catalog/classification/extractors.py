"""Evidence extractors: one per repository, reading ONLY what the Catalog stored for a study.

Each extractor reads the study's stored source payload (the JSON the adapter returned, kept in
source_blob) and the unit's stored rows, and emits Evidence at the level it belongs to. It never
contacts a repository service, and it never joins text from two levels into one string.

What each repository stores, and so what can be read offline:

- Metabolomics Workbench: REST summaries, per-analysis records and factors, plus the external
  hashed source store when supplied. Without that store, unavailable mwTab/page evidence is not
  invented. The mwTab is per analysis; the HTML page remains study-level text.
- MetaboLights: the ISA study (with each assay's technologyPlatform, technologyType and
  measurementType), every assay table, and the study sample table.
- MetaboBank: the search entry (IDF properties) and the SDRF rows; a unit's rows are the SDRF rows
  the crawl grouped into it.
- MB-POST: the project record and each raw file's preset detail.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from .engine import EvidenceSet, study_text_acquisition
from .vocabulary import (
    acquisition_from_field,
    acquisition_in_text,
    chromatography_from_column,
    chromatography_from_declared,
    chromatography_in_text,
    file_fragmentation,
    file_polarity,
    fragmentation_from_field,
    instrument_class,
    ion_mode_from_field,
    ion_mode_in_text,
    mass_spectrometer_part,
    omics_from_field,
    omics_in_text,
    separation_from_chromatograph,
    separation_from_ionization,
    separation_values,
    text_of,
    untargeted_from_field,
    untargeted_in_text,
)

WORKBENCH_ACQUISITION_NOTE = (
    "Metabolomics Workbench: no stored field records acquisition (the mwTab MS section is not "
    "stored until step 3 of the design, and the HTML detail page the crawl read is not stored), so "
    "acquisition is Unknown unless the unit's own analysis summary names it: header-pending."
)


@dataclass
class UnitInput:
    """What one unit's classification reads: its evidence, its own rows (for ion mobility) and notes."""

    evidence: EvidenceSet = field(default_factory=EvidenceSet)
    rows: list[dict[str, str]] = field(default_factory=list)
    chromatographs: list[str] = field(default_factory=list)
    instrument_names: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def scalar(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, dict):
        return scalar(value.get("annotationValue") or value.get("value") or value.get("name"))
    if isinstance(value, list):
        return "; ".join(filter(None, (scalar(item) for item in value)))
    return " ".join(str(value).split())


def _missing(value: str) -> bool:
    return text_of(value) in {"", "missing", "none", "n/a", "na", "-", "not applicable", "unspecified", "not supplied"}


# ---------------------------------------------------------------------------------------------
# Shared readers.

def _structured_separation(out: UnitInput, level: str, source: str, field_name: str, raw: str, rule: str) -> None:
    out.evidence.add("separation", level, source, field_name, raw, separation_values(raw, structured=True), rule)


def _ionization(out: UnitInput, level: str, source: str, field_name: str, raw: str) -> None:
    values, excludes = separation_from_ionization(raw)
    out.evidence.add("separation", level, source, field_name, raw, values, "separation.from_ionization",
                     excludes=excludes)


def _chromatograph(out: UnitInput, source: str, field_name: str, raw: str) -> None:
    """A chromatograph's name is instrument evidence, kept apart from the mass spectrometer. What
    separation it suggests is read one level down, as unit text: a flow-injection analysis is run
    on an LC system's pumps, and a GC named beside a declared reversed phase is a typing slip in
    one of the two, not a reason to override the declared type."""
    if _missing(raw):
        return
    out.chromatographs.append(raw)
    out.evidence.add("separation", "unit_text", source, field_name, raw, separation_from_chromatograph(raw),
                     "separation.from_chromatograph", keep_unmapped=False)


def _instrument(out: UnitInput, level: str, source: str, field_name: str, raw: str) -> None:
    if _missing(raw):
        return
    out.instrument_names.append(raw)
    out.evidence.add("instrument", level, source, field_name, raw, {raw}, "instrument.name")
    cls = instrument_class(raw)
    out.evidence.add("instrument_class", level, source, field_name, raw, {cls} if cls else set(),
                     "instrument_class.from_name", keep_unmapped=False)
    if separation_values(raw, structured=False) & {"NMR"}:
        out.evidence.add("separation", level, source, field_name, raw, {"NMR"}, "separation.nmr_instrument")


def _analyzer(out: UnitInput, level: str, source: str, field_name: str, raw: str) -> None:
    if _missing(raw):
        return
    cls = instrument_class(raw)
    out.evidence.add("instrument_class", level, source, field_name, raw, {cls} if cls else set(),
                     "instrument_class.from_analyzer")


def _unit_text(out: UnitInput, source: str, field_name: str, raw: str, *, ion_mode: bool = True,
               separation: bool = True) -> None:
    """A short unit-level label or summary: an analysis summary, a preset name, an assay name."""
    if not raw:
        return
    level = "unit_text"
    if separation:
        out.evidence.add("separation", level, source, field_name, raw, separation_values(raw, structured=False),
                         "separation.text", keep_unmapped=False)
    out.evidence.add("chromatography", level, source, field_name, raw, chromatography_in_text(raw),
                     "chromatography.text", keep_unmapped=False)
    if ion_mode:
        out.evidence.add("ion_mode", level, source, field_name, raw, ion_mode_in_text(raw, strict=False),
                         "ion_mode.unit_label", keep_unmapped=False)
    out.evidence.add("acquisition_mode", level, source, field_name, raw, acquisition_in_text(raw),
                     "acquisition.unit_text", keep_unmapped=False)
    out.evidence.add("untargeted", level, source, field_name, raw, untargeted_in_text(raw),
                     "untargeted.text", keep_unmapped=False)
    out.evidence.add("target_omics", level, source, field_name, raw, omics_in_text(raw),
                     "target_omics.text", keep_unmapped=False)


def _file_names(out: UnitInput, source: str, names: Iterable[str]) -> None:
    """Polarity and fragmentation stated token-wise by the unit's own file names."""
    polarities: dict[str, list[str]] = {}
    fragmentations: dict[str, list[str]] = {}
    for name in names:
        if not name:
            continue
        polarity = file_polarity(name.replace("\\", "/").rsplit("/", 1)[-1])
        if polarity:
            polarities.setdefault(polarity, []).append(name)
        fragmentation = file_fragmentation(name)
        if fragmentation:
            fragmentations.setdefault(fragmentation, []).append(name)
    for polarity, files in polarities.items():
        out.evidence.add("ion_mode", "unit_text", source, "file names",
                         f"{len(files)} file(s), e.g. {files[0]}", {polarity}, "ion_mode.file_name_token")
    for value, files in fragmentations.items():
        out.evidence.add("fragmentation", "unit_text", source, "file names",
                         f"{len(files)} file(s), e.g. {files[0]}", {value}, "fragmentation.file_name_token")


def _study_text(out: UnitInput, source: str, field_name: str, raw: str) -> None:
    if not raw:
        return
    level = "study_text"
    out.evidence.add("separation", level, source, field_name, raw, separation_values(raw, structured=False),
                     "separation.text", keep_unmapped=False)
    out.evidence.add("chromatography", level, source, field_name, raw, chromatography_in_text(raw),
                     "chromatography.text", keep_unmapped=False)
    out.evidence.add("ion_mode", level, source, field_name, raw, ion_mode_in_text(raw, strict=True),
                     "ion_mode.study_text", keep_unmapped=False)
    out.evidence.add("untargeted", level, source, field_name, raw, untargeted_in_text(raw),
                     "untargeted.text", keep_unmapped=False)
    out.evidence.add("target_omics", level, source, field_name, raw, omics_in_text(raw),
                     "target_omics.text", keep_unmapped=False)


def _row_fields(out: UnitInput, source: str, rows: list[Mapping[str, Any]]) -> None:
    """The structured fields of a unit's own rows (MetaboLights assay rows, MetaboBank SDRF rows)."""
    level = "unit_structured"
    seen: set[tuple[str, str]] = set()
    instrument_keys = {"parameter value[instrument]"}
    has_parameter_instrument = any(
        not _missing(scalar(value)) for row in rows for key, value in row.items()
        if key.strip().casefold() in instrument_keys
    )
    for row in rows:
        for key, value in row.items():
            raw = scalar(value)
            name = key.strip()
            lowered = name.casefold()
            # Each distinct (field, value) of the unit's rows is one piece of evidence.
            if not raw or (lowered, raw) in seen:
                continue
            seen.add((lowered, raw))
            if _missing(raw):
                continue
            if lowered == "parameter value[instrument]" or (
                lowered == "factor value[instrument]" and not has_parameter_instrument
            ):
                _instrument(out, level, source, name, raw)
            elif "mass analyzer" in lowered:
                _analyzer(out, level, source, name, raw)
            elif "scan polarity" in lowered or lowered.endswith("[ion mode]") or lowered.endswith("[polarity]"):
                out.evidence.add("ion_mode", level, source, name, raw, ion_mode_from_field(raw), "ion_mode.field")
            elif "column type" in lowered:
                declared = chromatography_from_declared(raw)
                out.evidence.add("chromatography", level, source, name, raw, declared, "chromatography.declared")
                lc = {"LC-MS"} if declared & {"Reversed phase", "HILIC", "Normal phase", "Ion exchange", "Mixed mode"} else set()
                out.evidence.add("separation", level, source, name, raw, lc, "separation.from_column_type",
                                 keep_unmapped=False)
            elif "column model" in lowered:
                out.evidence.add("chromatography", level, source, name, raw, chromatography_from_column(raw),
                                 "chromatography.column_name")
            elif "chromatography instrument" in lowered:
                _chromatograph(out, source, name, raw)
            elif lowered in {"parameter value[ce instrument]"}:
                out.evidence.add("separation", level, source, name, raw, {"CE-MS"}, "separation.ce_instrument")
            elif lowered in {"parameter value[fia instrument]", "parameter value[di instrument]"}:
                out.evidence.add("separation", level, source, name, raw, {"DI-MS"}, "separation.infusion_instrument")
            elif "ion source" in lowered:
                _ionization(out, level, source, name, raw)
            elif "scan m/z range" in lowered or "data file content" in lowered or "acquisition" in lowered \
                    or "scan type" in lowered or "instrument mode" in lowered or "scan mode" in lowered:
                out.evidence.add("acquisition_mode", level, source, name, raw, acquisition_from_field(raw),
                                 "acquisition.field", keep_unmapped="acquisition" in lowered or "mode" in lowered)
            elif "fragmentation" in lowered or "dissociation" in lowered or "activation" in lowered:
                out.evidence.add("fragmentation", level, source, name, raw, fragmentation_from_field(raw),
                                 "fragmentation.field")


def _row_text(out: UnitInput, source: str, rows: list[Mapping[str, Any]], skip: Iterable[str]) -> None:
    """Acquisition and targeted words in the free text of a unit's own rows (assay names, sample
    titles, file names), each distinct value read on its own."""
    skipped = {item.casefold() for item in skip}
    values: dict[str, str] = {}
    for row in rows:
        for key, value in row.items():
            lowered = key.strip().casefold()
            if lowered in skipped or lowered.startswith(("term accession", "term source", "parameter value", "factor value")):
                continue
            raw = scalar(value)
            if raw and not raw.startswith("http") and raw not in values:
                values[raw] = key
    for raw, key in values.items():
        out.evidence.add("acquisition_mode", "unit_text", source, key, raw, acquisition_in_text(raw),
                         "acquisition.unit_text", keep_unmapped=False)
        out.evidence.add("untargeted", "unit_text", source, key, raw, untargeted_in_text(raw),
                         "untargeted.text", keep_unmapped=False)


# ---------------------------------------------------------------------------------------------
# Metabolomics Workbench.

def workbench(payload: Mapping[str, Any], unit: Mapping[str, Any], study: Mapping[str, Any]) -> UnitInput:
    out = UnitInput()
    metadata = payload.get("repository_metadata") or {}
    subrecord = str(unit.get("parent_source_subrecord_id") or unit.get("source_subrecord_id") or "")
    analysis = next(
        (item for item in metadata.get("analysis") or [] if str(item.get("analysis_id") or "") == subrecord),
        {},
    )
    summary = (metadata.get("summary") or [{}])[0] or {}
    source = "metabolomics_workbench:analysis"
    level = "unit_structured"

    chromatography_type = scalar(analysis.get("chromatography_type"))
    if chromatography_type:
        _structured_separation(out, level, source, "chromatography_type", chromatography_type, "separation.chromatography_type")
        out.evidence.add("chromatography", level, source, "chromatography_type", chromatography_type,
                         chromatography_from_declared(chromatography_type), "chromatography.declared")
    column = scalar(analysis.get("column_name"))
    if column and not _missing(column):
        out.evidence.add("chromatography", level, source, "column_name", column, chromatography_from_column(column),
                         "chromatography.column_name")
    ms_type = scalar(analysis.get("ms_type"))
    if ms_type and not _missing(ms_type):
        _ionization(out, level, source, "ms_type", ms_type)
        out.evidence.add("acquisition_mode", level, source, "ms_type", ms_type, acquisition_from_field(ms_type),
                         "acquisition.field", keep_unmapped=False)
    instrument_type = scalar(analysis.get("ms_instrument_type"))
    if instrument_type and not _missing(instrument_type):
        out.evidence.add("separation", level, source, "ms_instrument_type", instrument_type,
                         separation_values(instrument_type, structured=True), "separation.instrument_type",
                         keep_unmapped=False)
        _analyzer(out, level, source, "ms_instrument_type", instrument_type)
    _instrument(out, level, source, "ms_instrument_name", scalar(analysis.get("ms_instrument_name")))
    analysis_type = scalar(analysis.get("analysis_type"))
    if analysis_type:
        out.evidence.add("separation", level, source, "analysis_type", analysis_type,
                         separation_values(analysis_type, structured=True), "separation.analysis_type",
                         keep_unmapped=analysis_type.casefold() != "ms")
    _chromatograph(out, source, "chromatography system", scalar(analysis.get("chromatography system")))
    ion_mode = scalar(analysis.get("ion_mode"))
    if ion_mode:
        out.evidence.add("ion_mode", level, source, "ion_mode", ion_mode, ion_mode_from_field(ion_mode), "ion_mode.field")

    _unit_text(out, source, "analysis_summary", scalar(analysis.get("analysis_summary")))
    _file_names(out, "metabolomics_workbench:unit_samples", _unit_file_names(unit))

    study_source = "metabolomics_workbench:summary"
    study_type = scalar(summary.get("analysis_type"))
    if study_type:
        out.evidence.add("separation", "study_structured", study_source, "summary.analysis_type", study_type,
                         separation_values(study_type, structured=True), "separation.study_analysis_type")
    title = scalar(summary.get("study_title")) or scalar(study.get("title"))
    _study_text(out, study_source, "study_title", title)
    _study_text(out, study_source, "study_summary", scalar(study.get("description")))
    for text, field_name in ((title, "study_title"), (scalar(study.get("description")), "study_summary")):
        study_text_acquisition(out.evidence, study_source, field_name, text, out.instrument_names)
    stored_sources = metadata.get("stored_sources") or {}
    for failure in metadata.get('stored_source_errors') or []:
        if failure['identifier'] == subrecord:
            out.notes.append('Stored source rejected for this analysis: ' + failure['error'])
    mwtab = (stored_sources.get("mwtab") or {}).get(subrecord)
    if mwtab:
        _workbench_mwtab(out, mwtab, subrecord)
        if unit.get("reparse_status") == "mwtab_samples":
            import json
            import re
            from ..offline_reparse import factor_acquisition, factor_values

            source = str(mwtab["url"]) + "#sha256=" + str(mwtab["sha256"])
            for sample in unit.get("sample_metadata") or []:
                values = sample.get("values") or {}
                normalized = {re.sub(r"[^a-z0-9]", "", k.casefold()): str(v) for k, v in values.items()}
                records = sample.get("factor_records") or []
                readings = [(json.dumps(r, sort_keys=True), factor_values(r)) for r in records]
                for raw, parsed_values in readings or [(json.dumps(values, sort_keys=True), normalized)]:
                    out.evidence.add("acquisition_mode", "unit_structured", source,
                        "SUBJECT_SAMPLE_FACTORS", raw, factor_acquisition(parsed_values),
                        "acquisition.sample_factors", keep_unmapped=False)
    else:
        out.notes.append(WORKBENCH_ACQUISITION_NOTE)
    detail = stored_sources.get("detail")
    if detail:
        from ..adapters.common import html_text

        # A study page never becomes unit evidence merely because it mentions an instrument.
        _study_text(out, detail["url"], "study detail HTML", html_text(detail["text"]))
    out.rows = [dict(item.get("values") or {}) for item in unit.get("sample_metadata") or []]
    return out


def _workbench_mwtab(out: UnitInput, record: Mapping[str, Any], subrecord: str) -> None:
    from ..stored_sources import parse_mwtab, validate_source

    validate_source('mwtab', subrecord, str(record.get('text') or ''))
    parsed = parse_mwtab(str(record.get("text") or ""))
    source = str(record["url"]) + "#sha256=" + str(record["sha256"])
    for key, parts in parsed["fields"].items():
        raw = " ".join(parts)
        if key in {"MS:INSTRUMENT_NAME", "MS:INSTRUMENT"}:
            _instrument(out, "unit_structured", source, key, raw)
        elif key == "MS:INSTRUMENT_TYPE":
            _analyzer(out, "unit_structured", source, key, raw)
            if instrument_class(raw) == "QqQ":
                out.evidence.add("untargeted", "unit_structured", source, key, raw, {"false"},
                                 "untargeted.triple_quadrupole")
        elif key == "MS:ION_MODE":
            out.evidence.add("ion_mode", "unit_structured", source, key, raw,
                             ion_mode_from_field(raw), "ion_mode.field")
        elif key in {"MS:MS_TYPE", "MS:IONIZATION_TYPE"}:
            _ionization(out, "unit_structured", source, key, raw)
        elif key == "CH:CHROMATOGRAPHY_TYPE":
            _structured_separation(out, "unit_structured", source, key, raw,
                                   "separation.chromatography_type")
            out.evidence.add("chromatography", "unit_structured", source, key, raw,
                             chromatography_from_declared(raw), "chromatography.declared")
        elif key == "CH:COLUMN_NAME":
            out.evidence.add("chromatography", "unit_structured", source, key, raw,
                             chromatography_from_column(raw), "chromatography.column_name")
        elif key in {"MS:MS_COMMENTS", "MS:ACQUISITION_MODE", "MS:ACQUISITION_TYPE",
                     "MS:SCAN_TYPE", "MS:SCANNING_CYCLE", "MS:SCANNING_RANGE",
                     "MS:SCAN_RANGE_MOVERZ", "MS:FRAGMENTATION_METHOD", "MS:COLLISION_ENERGY"}:
            _unit_text(out, source, key, raw, ion_mode=False, separation=False)
            if key == 'MS:FRAGMENTATION_METHOD':
                out.evidence.add('fragmentation', 'unit_structured', source, key, raw,
                                 fragmentation_from_field(raw), 'fragmentation.field')
    out.notes.append("Stored per-analysis mwTab read; sample factors retained with analysis attribution.")


def _unit_file_names(unit: Mapping[str, Any]) -> list[str]:
    names = [str(item.get("raw_file") or "") for item in unit.get("sample_metadata") or []]
    names += [str(item.get("name") or item.get("path") or "") for item in unit.get("files") or []]
    return [name for name in dict.fromkeys(names) if name]


# ---------------------------------------------------------------------------------------------
# MetaboLights.

def metabolights(payload: Mapping[str, Any], unit: Mapping[str, Any], study: Mapping[str, Any]) -> UnitInput:
    from ..adapters.common import assay_rows

    out = UnitInput()
    metadata = payload.get("repository_metadata") or {}
    assay_name = str(unit.get("source_subrecord_id") or "")
    rows = assay_rows((metadata.get("assays") or {}).get(assay_name))
    isa_study = (((metadata.get("study_api") or {}).get("isaInvestigation") or {}).get("studies") or [{}])[0] or {}
    isa_assay = next(
        (item for item in isa_study.get("assays") or [] if str(item.get("filename") or "") == assay_name), {}
    )
    level = "unit_structured"
    source = "metabolights:isa_assay"

    technology_type = scalar(isa_assay.get("technologyType"))
    if technology_type:
        out.evidence.add("separation", level, source, "technologyType", technology_type,
                         {"NMR"} if "nmr" in technology_type.casefold() else set(), "separation.technology_type",
                         keep_unmapped=False)
    platform = scalar(isa_assay.get("technologyPlatform"))
    if platform:
        out.evidence.add("separation", level, source, "technologyPlatform", platform,
                         separation_values(platform, structured=False), "separation.technology_platform")
        out.evidence.add("chromatography", "unit_text", source, "technologyPlatform", platform,
                         chromatography_in_text(platform), "chromatography.text", keep_unmapped=False)
        out.evidence.add("ion_mode", "unit_text", source, "technologyPlatform", platform,
                         ion_mode_from_field(platform) if "alternating" in platform.casefold()
                         else ion_mode_in_text(platform, strict=False), "ion_mode.unit_label", keep_unmapped=False)
    measurement = scalar(isa_assay.get("measurementType"))
    if measurement:
        out.evidence.add("untargeted", level, source, "measurementType", measurement,
                         untargeted_from_field(measurement), "untargeted.measurement_type")

    _row_fields(out, "metabolights:assay_table", rows)
    _unit_text(out, "metabolights:assay_table", "assay file name", assay_name, ion_mode=False)
    _file_names(out, "metabolights:assay_table", [
        scalar(row.get(key)) for row in rows
        for key in ("Raw Spectral Data File", "Derived Spectral Data File", "Raw Data File")
    ] + [assay_name])
    _row_text(out, "metabolights:assay_table", rows, skip=(
        "Metabolite Assignment File", "Sample Name", "Source Name", "Protocol REF",
    ))

    study_source = "metabolights:isa_study"
    for descriptor in isa_study.get("studyDesignDescriptors") or []:
        raw = scalar(descriptor)
        out.evidence.add("untargeted", "study_structured", study_source, "studyDesignDescriptors", raw,
                         untargeted_from_field(raw), "untargeted.design_descriptor", keep_unmapped=False)
        out.evidence.add("target_omics", "study_structured", study_source, "studyDesignDescriptors", raw,
                         omics_from_field(raw), "target_omics.design_descriptor", keep_unmapped=False)
        out.evidence.add("separation", "study_structured", study_source, "studyDesignDescriptors", raw,
                         separation_values(raw, structured=False), "separation.design_descriptor",
                         keep_unmapped=False)
    _study_text(out, study_source, "title", scalar(isa_study.get("title")) or scalar(study.get("title")))
    _study_text(out, study_source, "description", scalar(isa_study.get("description")) or scalar(study.get("description")))
    for protocol in isa_study.get("protocols") or []:
        description = scalar(protocol.get("description"))
        name = f"protocol[{scalar(protocol.get('name'))}]"
        out.evidence.add("ion_mode", "study_text", study_source, name, description,
                         ion_mode_in_text(description, strict=True), "ion_mode.study_text", keep_unmapped=False)
        study_text_acquisition(out.evidence, study_source, name, description, out.instrument_names)
    out.rows = [{str(key): scalar(value) for key, value in row.items()} for row in rows]
    return out


# ---------------------------------------------------------------------------------------------
# MetaboBank.

def metabobank(payload: Mapping[str, Any], unit: Mapping[str, Any], study: Mapping[str, Any]) -> UnitInput:
    out = UnitInput()
    metadata = payload.get("repository_metadata") or {}
    entry = metadata.get("search_entry") or {}
    properties = entry.get("properties") or {}
    rows = [dict(item.get("values") or {}) for item in unit.get("sample_metadata") or []]

    _row_fields(out, "metabobank:sdrf", rows)
    for key in ("Assay Name", "Comment[sample_title]", "Comment[description]"):
        for raw in dict.fromkeys(scalar(row.get(key)) for row in rows):
            if raw:
                _unit_text(out, "metabobank:sdrf", key, raw, separation=False)
    _file_names(out, "metabobank:sdrf", _unit_file_names(unit))

    study_source = "metabobank:idf"

    def prop(name: str) -> list[str]:
        value = properties.get(name)
        values = value if isinstance(value, list) else [value]
        return [scalar(item) for item in values if scalar(item)]

    for raw in prop("Comment[Submission type]"):
        out.evidence.add("separation", "study_structured", study_source, "Comment[Submission type]", raw,
                         separation_values(raw, structured=True), "separation.submission_type")
    for raw in prop("Comment[Experiment type]"):
        separation = separation_values(raw, structured=False)
        out.evidence.add("separation", "study_structured", study_source, "Comment[Experiment type]", raw,
                         separation, "separation.experiment_type", keep_unmapped=False)
        # A study-level type names acquisition for the whole study; a targeted mode there is not
        # read (design 4.3: targeted words count only at unit level or beside this unit's instrument).
        modes = acquisition_from_field(raw) - {"MRM", "SRM", "SIM"}
        out.evidence.add("acquisition_mode", "study_structured", study_source, "Comment[Experiment type]", raw,
                         modes, "acquisition.experiment_type", keep_unmapped=False)
    for raw in prop("Comment[Study type]"):
        out.evidence.add("untargeted", "study_structured", study_source, "Comment[Study type]", raw,
                         untargeted_from_field(raw), "untargeted.study_type")
        out.evidence.add("target_omics", "study_structured", study_source, "Comment[Study type]", raw,
                         omics_from_field(raw), "target_omics.study_type", keep_unmapped=False)
    title = scalar(entry.get("title")) or "; ".join(prop("Study Title")) or scalar(study.get("title"))
    description = scalar(entry.get("description")) or "; ".join(prop("Study Description")) or scalar(study.get("description"))
    _study_text(out, study_source, "Study Title", title)
    _study_text(out, study_source, "Study Description", description)
    for index, text in enumerate(prop("Protocol Description"), start=1):
        out.evidence.add("ion_mode", "study_text", study_source, f"Protocol Description[{index}]", text,
                         ion_mode_in_text(text, strict=True), "ion_mode.study_text", keep_unmapped=False)
        study_text_acquisition(out.evidence, study_source, f"Protocol Description[{index}]", text, out.instrument_names)
    for text, field_name in ((title, "Study Title"), (description, "Study Description")):
        study_text_acquisition(out.evidence, study_source, field_name, text, out.instrument_names)
    out.rows = [{str(key): scalar(value) for key, value in row.items()} for row in rows]
    return out


# ---------------------------------------------------------------------------------------------
# MB-POST.

def _preset_group(detail: Mapping[str, Any], category: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for group in detail.get("presets", []) or []:
        if str(group.get("category") or "").casefold() != category.casefold():
            continue
        for item in group.get("presets", []) or []:
            result[str(item.get("key") or item.get("label") or "")] = scalar(item.get("value"))
    return result


def mbpost(payload: Mapping[str, Any], unit: Mapping[str, Any], study: Mapping[str, Any]) -> UnitInput:
    out = UnitInput()
    metadata = payload.get("repository_metadata") or {}
    project = metadata.get("project") or {}
    details = metadata.get("raw_file_details") or {}
    level = "unit_structured"
    source = "mb_post:file_detail"
    conditions: list[dict[str, str]] = []
    for sample in unit.get("sample_metadata") or []:
        name = str(sample.get("raw_file") or "")
        detail = details.get(name.casefold()) or details.get(name) or {}
        conditions.append(_preset_group(detail, "analyticalCondition"))
    seen: set[tuple[str, str]] = set()
    for condition in conditions:
        for key, raw in condition.items():
            if not raw or (key, raw) in seen:
                continue
            seen.add((key, raw))
            field_name = f"analyticalCondition/{key}"
            if key == "methodType":
                _structured_separation(out, level, source, field_name, raw, "separation.method_type")
            elif key == "chromatographyType":
                _structured_separation(out, level, source, field_name, raw, "separation.chromatography_type")
                out.evidence.add("chromatography", level, source, field_name, raw,
                                 chromatography_from_declared(raw), "chromatography.declared")
            elif key == "polarity":
                out.evidence.add("ion_mode", level, source, field_name, raw, ion_mode_from_field(raw), "ion_mode.field")
            elif key == "instrument":
                ms, chromatograph = mass_spectrometer_part(raw)
                _instrument(out, level, source, field_name, ms)
                if chromatograph:
                    _chromatograph(out, source, field_name + " (chromatograph)", chromatograph)
            elif key == "instrumentMode":
                out.evidence.add("acquisition_mode", level, source, field_name, raw, acquisition_from_field(raw),
                                 "acquisition.field")
            elif key == "fragmentationMethod":
                out.evidence.add("fragmentation", level, source, field_name, raw, fragmentation_from_field(raw),
                                 "fragmentation.field")
            elif key == "ionization":
                _ionization(out, level, source, field_name, raw)
            elif key == "presetName":
                _unit_text(out, source, field_name, raw)
            elif key == "note":
                out.evidence.add("chromatography", "unit_text", source, field_name, raw,
                                 chromatography_from_column(_column_phrase(raw)) or chromatography_in_text(raw),
                                 "chromatography.note_column", keep_unmapped=False)
    _file_names(out, "mb_post:file_listing", _unit_file_names(unit))

    study_source = "mb_post:project"
    keywords = scalar(project.get("keywords"))
    if keywords:
        out.evidence.add("target_omics", "study_structured", study_source, "keywords", keywords,
                         omics_from_field(keywords), "target_omics.keywords", keep_unmapped=False)
        out.evidence.add("untargeted", "study_structured", study_source, "keywords", keywords,
                         untargeted_in_text(keywords), "untargeted.keywords", keep_unmapped=False)
    title = scalar(project.get("title")) or scalar(study.get("title"))
    description = scalar(project.get("description")) or scalar(study.get("description"))
    _study_text(out, study_source, "title", title)
    _study_text(out, study_source, "description", description)
    for text, field_name in ((title, "title"), (description, "description")):
        study_text_acquisition(out.evidence, study_source, field_name, text, out.instrument_names)
    out.rows = [
        {f"analyticalCondition / {key}": value for key, value in condition.items()} for condition in conditions
    ]
    return out


def _column_phrase(note: str) -> str:
    """The column a free-text condition note names ("Column: Shim-pack Velox C18 (2.1 x 50 mm)")."""
    import re

    match = re.search(r"column[s]?\s*[:,]?\s*([^;.]{3,120})", note, re.IGNORECASE)
    return match.group(1) if match else ""


EXTRACTORS = {
    "metabolomics_workbench": workbench,
    "metabolights": metabolights,
    "metabobank": metabobank,
    "mb_post": mbpost,
}


def extract(repository: str, payload: Mapping[str, Any], unit: Mapping[str, Any], study: Mapping[str, Any]) -> UnitInput:
    """Evidence for one unit of a study, from the study's stored payload.

    `unit` is the payload's own record of the unit (an element of payload["analysis_units"], matched
    by source_subrecord_id); `study` holds the stored study row's title and description.
    """
    try:
        extractor = EXTRACTORS[repository]
    except KeyError as error:
        raise ValueError(f"No evidence extractor for repository {repository!r}") from error
    return extractor(payload, unit, study)
