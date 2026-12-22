from __future__ import annotations

import html
import re
import urllib.parse
from typing import Any

from ..class_proposal import (
    CONVERTED_SUFFIXES,
    PACKED_ARCHIVE_SUFFIXES,
    UNREADABLE_SUFFIXES,
    VENDOR_RAW_SUFFIXES,
)
from .common import (
    RepositoryHttpClient,
    display_field_name,
    extract_publications,
    html_text,
    infer_acquisition,
    infer_chromatography,
    infer_ion_mobility,
    infer_ion_mode,
    infer_omics,
    infer_separation,
    infer_untargeted,
    parse_name_value_pairs,
    parse_records,
    parse_size,
    parse_tab_blocks,
    source_evidence,
)


class MetabolomicsWorkbenchAdapter:
    name = "metabolomics_workbench"
    base = "https://www.metabolomicsworkbench.org"

    def __init__(self, client: RepositoryHttpClient | None = None) -> None:
        self.client = client or RepositoryHttpClient()

    def list_accessions(self) -> list[str]:
        text = self.client.get_text(f"{self.base}/rest/study/study_id/ST/available/json")
        return sorted(set(re.findall(r"(?m)^study_id\t(ST\d+)", text)))

    def reparse_units(self, payload: dict[str, Any]) -> list[dict[str, Any]] | None:
        """Re-apply this adapter's sample attribution to a stored payload, without the network.

        WHY A LOCAL RE-PARSE EXISTS. A crawl skips a study whose source hash and parser version
        both match what is stored, so an adapter fix does not reach the records it was written
        for until the parser version is bumped -- and even then it costs a full re-fetch. The
        2026-09-21 crawl took twenty-five hours and re-applied nothing, because the code it
        changed was in a process that had imported the module before the merge, and because the
        remote payloads had not changed.

        The payloads are kept, so the fix can be applied to them where it depends only on what
        was stored. This re-applies the SAMPLE ATTRIBUTION and nothing else: the study-level
        factor table is rebuilt from repository_metadata["factors"] and split per unit by the ion
        mode the unit already records.

        WHAT IT DELIBERATELY DOES NOT REDO. inspect_metadata also reads the study's HTML detail
        page and its download page, and neither is stored. Every inferred field -- acquisition
        mode, chromatography, target omics, untargeted -- is derived from text that includes the
        detail page, so re-deriving them here would silently change them using less evidence than
        the original crawl had. Those fields are left exactly as stored. Re-deriving them needs a
        real re-crawl.

        Returns None when the payload does not carry what this needs, so the caller records the
        study as not re-parsable rather than rewriting it from nothing.
        """
        if (payload.get("repository_metadata") or {}).get("stored_sources"):
            from ..offline_reparse import workbench_units

            return workbench_units(payload)
        metadata = payload.get("repository_metadata")
        units = payload.get("analysis_units")
        if not isinstance(metadata, dict) or not isinstance(units, list) or not units:
            return None
        factors = metadata.get("factors")
        if not isinstance(factors, list) or not factors:
            return None
        samples = _samples(factors)
        if not samples:
            return None
        multiple = len(units) > 1
        rebuilt: list[dict[str, Any]] = []
        for unit in units:
            if not isinstance(unit, dict):
                return None
            ion_mode = str(unit.get("ion_mode") or "Unknown")
            unit_samples, reason = _partition_samples(samples, ion_mode, multiple)
            warnings = [
                item
                for item in (unit.get("warnings") or [])
                if "factors are study-level" not in str(item)
                and "Samples were split from the study-level factor table" not in str(item)
            ]
            if multiple and reason:
                warnings.append(
                    "Metabolomics Workbench factors are study-level and this unit's samples could "
                    f"not be split from the study's: {reason}. Every sample of the study is listed "
                    "here, so verify that each one belongs to this analysis_id before running it."
                )
            elif multiple:
                warnings.append(
                    "Samples were split from the study-level factor table by the ion mode their "
                    f"raw-file names state: {len(unit_samples)} of {len(samples)} belong to this "
                    "analysis unit."
                )
            ambiguous = any(
                "could not be assigned uniquely" in str(item)
                or str(item).startswith(_UNASSIGNED_WARNING)
                for item in warnings
            )
            rebuilt.append(
                {
                    **unit,
                    "sample_metadata": unit_samples,
                    "warnings": warnings,
                    "review_status": "needs_review" if reason or ambiguous else "unreviewed",
                }
            )
        return rebuilt

    def list_archives(self, accession: str) -> tuple[list[dict[str, Any]], list[str]]:
        """The raw archives one study's download page lists today, and its unrecognised entries.

        Raises when the page cannot be read or is not that study's. A crawl reads such a page as a
        study without archives; a files-only refresh must not.
        """
        text = self.client.get_text(self._download_page(accession))
        if accession not in text:
            raise ValueError(f"The response is not the download page of {accession}.")
        return _download_list(text, self.base)

    def assign_archives(
        self, units: list[dict[str, Any]], archives: list[dict[str, Any]]
    ) -> tuple[list[tuple[list[dict[str, Any]], bool]], list[dict[str, Any]]]:
        """Per stored unit, the archives a crawl would give it and whether they are only shared; and
        the archives it would give to none."""
        assigned = [
            _partition_archives(
                archives,
                str(unit.get("source_subrecord_id") or ""),
                str(unit.get("ion_mode") or "Unknown"),
                len(units) > 1,
            )
            for unit in units
        ]
        return assigned, _unassigned_archives(archives, [files for files, _ in assigned])

    def replace_file_warnings(
        self,
        warnings: list[str],
        files: list[dict[str, Any]],
        ambiguous: bool,
        unassigned: list[dict[str, Any]],
        unrecognised: list[str],
    ) -> list[str]:
        """A unit's warnings with those about the download page written anew."""
        about_the_page = (
            _SHARED_ARCHIVES_WARNING, _NO_ARCHIVE_WARNING, _NO_CHECKSUM_WARNING, _UNASSIGNED_WARNING,
            _UNRECOGNISED_WARNING,
        )
        kept = [item for item in warnings if not str(item).startswith(about_the_page)]
        return [*kept, *_file_warnings(files, ambiguous), *_page_warnings(unassigned, unrecognised)]

    def _download_page(self, accession: str) -> str:
        return f"{self.base}/data/DRCCStudySummary.php?Mode=SetupRawDataDownload&StudyID={accession}"

    def inspect_metadata(self, accession: str) -> dict[str, Any]:
        accession = accession.upper()
        summary_url = f"{self.base}/rest/study/study_id/{accession}/summary/json"
        analysis_url = f"{self.base}/rest/study/study_id/{accession}/analysis/json"
        factors_url = f"{self.base}/rest/study/study_id/{accession}/factors/json"
        summary = parse_tab_blocks(self.client.get_text(summary_url))
        analyses = parse_records(self.client.get_text(analysis_url))
        try:
            factors = parse_records(self.client.get_text(factors_url))
        except Exception:
            factors = []
        row = summary[0] if summary else {}
        public_url = row.get(
            "study_url",
            f"{self.base}/data/DRCCMetadata.php?Mode=Study&StudyID={accession}",
        )
        try:
            detail_text = html_text(self.client.get_text(public_url))
        except Exception:
            detail_text = ""
        download_url = self._download_page(accession)
        try:
            archives, unrecognised = _download_list(self.client.get_text(download_url), self.base)
        except Exception:
            archives, unrecognised = [], []
        samples = _samples(factors)
        study_text = " ".join(
            [row.get("study_title", ""), row.get("study_summary", ""), detail_text]
        )
        if not analyses:
            analyses = [{"analysis_id": "study", "analysis_type": row.get("analysis_type", "")}]
        multiple = len(analyses) > 1
        units = []
        for index, analysis in enumerate(analyses, start=1):
            analysis_id = str(analysis.get("analysis_id") or f"analysis-{index}")
            combined = " ".join([study_text, *map(str, analysis.values())])
            ion_mode = infer_ion_mode(analysis.get("ion_mode"), analysis.get("polarity"))
            if ion_mode == "Unknown":
                ion_mode = infer_ion_mode(analysis.get("analysis_summary"), combined)
            unit_files, ambiguous_files = _partition_archives(archives, analysis_id, ion_mode, multiple)
            unit_samples, unpartitioned_reason = _partition_samples(samples, ion_mode, multiple)
            warnings: list[str] = []
            if multiple and unpartitioned_reason:
                # The warning this used to carry unconditionally said "verify that each sample
                # belongs to this analysis_id" and nothing ever did. It is now raised only when
                # the split genuinely could not be made, and it says what stopped it.
                warnings.append(
                    "Metabolomics Workbench factors are study-level and this unit's samples could "
                    f"not be split from the study's: {unpartitioned_reason}. Every sample of the "
                    "study is listed here, so verify that each one belongs to this analysis_id "
                    "before running it."
                )
            elif multiple:
                warnings.append(
                    f"Samples were split from the study-level factor table by the ion mode their "
                    f"raw-file names state: {len(unit_samples)} of {len(samples)} belong to this "
                    "analysis unit."
                )
            warnings.extend(_file_warnings(unit_files, ambiguous_files))
            units.append(
                {
                    "source_subrecord_id": analysis_id,
                    "label": str(analysis.get("analysis_type") or analysis_id),
                    "separation": infer_separation(analysis.get("analysis_type"), combined),
                    "chromatography": str(analysis.get("chromatography_type") or infer_chromatography(combined)),
                    "ion_mode": ion_mode,
                    "acquisition_mode": infer_acquisition(combined),
                    "ion_mobility": infer_ion_mobility(combined),
                    "instrument": str(analysis.get("ms_instrument_name") or analysis.get("instrument_name") or analysis.get("instrument") or ""),
                    "target_omics": infer_omics(study_text, combined),
                    "untargeted": infer_untargeted(study_text, combined),
                    # needs_review used to mean only "this study had more than one unit", which was true of
                    # every multi-unit study and therefore said nothing. It now means the sample
                    # split could not be made, the archives could not be assigned to one unit, or one on
                    # the page went to none (below).
                    "review_status": "needs_review" if unpartitioned_reason or ambiguous_files else "unreviewed",
                    "sample_metadata": unit_samples,
                    "files": unit_files,
                    "evidence": [
                        source_evidence(analysis_url, "analysis_id", analysis_id),
                        source_evidence(analysis_url, "analysis_type", analysis.get("analysis_type", "")),
                        source_evidence(analysis_url, "ion_mode", analysis.get("ion_mode", "")),
                    ],
                    "warnings": warnings,
                }
            )
        unassigned = _unassigned_archives(archives, [unit["files"] for unit in units])
        for unit in units:
            unit["warnings"].extend(_page_warnings(unassigned, unrecognised))
            if unassigned:
                unit["review_status"] = "needs_review"
        return {
            "repository": self.name,
            "accession": accession,
            "title": row.get("study_title", ""),
            "description": row.get("study_summary", ""),
            "public_url": public_url,
            "license": row.get("license", ""),
            "publications": extract_publications(row, detail_text),
            "metadata_sources": [summary_url, analysis_url, factors_url, public_url, download_url],
            "source_updated_at": row.get("last_update", ""),
            "analysis_units": units,
            "repository_metadata": {"summary": summary, "analysis": analyses, "factors": factors},
        }


# One entry of a study's download list. The checksum is optional, because the page states none for
# many archives: this pattern used to require one, and an archive listed without it was dropped as if
# the study had deposited nothing. The size is optional too, for a link into the download folder.
_DOWNLOAD_ENTRY = re.compile(
    r'<a\s+href=["\'](?P<href>[^"\']+)["\'][^>]*>(?P<name>[^<]+)</a>(?:\s*<b>\((?P<size>[^)]*)\)</b>)?'
    r'(?:\s*\(Checksum:\s*(?P<checksum>[a-fA-F0-9]+)\s*\))?',
    re.IGNORECASE,
)
_DOWNLOAD_FOLDER = "/studydownload/"
_ARCHIVE_SUFFIXES = (
    *PACKED_ARCHIVE_SUFFIXES, *VENDOR_RAW_SUFFIXES, *CONVERTED_SUFFIXES, *UNREADABLE_SUFFIXES,
)
# The same list carries documents: a results table per analysis (ST..._AN..._Results.txt) and the odd
# metadata PDF or workbook. They are not raw data. Requiring a checksum had kept them out by accident.
_DOCUMENT_SUFFIXES = (
    ".txt", ".csv", ".tsv", ".json", ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".rtf", ".htm", ".html",
)


def _download_list(text: str, base: str) -> tuple[list[dict[str, Any]], list[str]]:
    """The raw archives a study's download page lists, and the entries that are not known to be one.

    An archive the page states no checksum for is kept with an empty checksum and `checksum_status`
    not_declared, so a missing declaration reads as the repository's own and not as one lost here. An
    archive with a checksum has no such key: its entry is what it always was, and a re-crawl of a
    study that did not change still reads unchanged. A size the page does not state is 0, unknown.

    Documents are left out. Any other entry with a checksum is kept, as it always was. One without is
    kept when its suffix is that of a packed or raw file, and returned by name when it is not, so the
    units can say that it was not stored.
    """
    files: list[dict[str, Any]] = []
    unrecognised: list[str] = []
    for match in _DOWNLOAD_ENTRY.finditer(text):
        if match["size"] is None and _DOWNLOAD_FOLDER not in match["href"].casefold():
            continue  # The page's own navigation.
        name = html.unescape(match["name"])
        lowered = name.strip().casefold()
        if lowered.endswith(_DOCUMENT_SUFFIXES):
            continue
        checksum = (match["checksum"] or "").lower()
        if not checksum and not lowered.endswith(_ARCHIVE_SUFFIXES):
            unrecognised.append(name)
            continue
        item: dict[str, Any] = {
            "name": name,
            "size_bytes": parse_size(match["size"] or ""),
            "url": urllib.parse.urljoin(base, match["href"]),
            "checksum": checksum,
            "role": "raw_archive",
        }
        if not checksum:
            item["checksum_status"] = "not_declared"
        files.append(item)
    return files, unrecognised


_SHARED_ARCHIVES_WARNING = (
    "Raw-data archives could not be assigned uniquely to this analysis_id; shared archives are retained."
)
_NO_ARCHIVE_WARNING = "No public raw-data archive was identified for this analysis unit."
_NO_CHECKSUM_WARNING = "The download page declares no checksum for "
_UNASSIGNED_WARNING = "The download page lists raw-data archives that match no analysis unit of this study: "
_UNRECOGNISED_WARNING = "The download page lists entries that were not stored, as neither an archive nor a document: "


def _file_warnings(files: list[dict[str, Any]], ambiguous: bool) -> list[str]:
    """What a unit's warnings say about the archives assigned to it."""
    warnings = []
    if ambiguous:
        warnings.append(_SHARED_ARCHIVES_WARNING)
    if not files:
        warnings.append(_NO_ARCHIVE_WARNING)
    undeclared = [str(item["name"]) for item in files if not item.get("checksum")]
    if undeclared:
        warnings.append(
            f"{_NO_CHECKSUM_WARNING}{', '.join(undeclared)}; a download cannot be compared with a "
            "value from the repository."
        )
    return warnings


def _partition_archives(
    archives: list[dict[str, Any]], analysis_id: str, ion_mode: str, multiple: bool
) -> tuple[list[dict[str, Any]], bool]:
    if not multiple:
        return list(archives), False
    tokens = [analysis_id.casefold()]
    if ion_mode == "Positive":
        tokens.extend(("positive", "_pos", "-pos"))
    elif ion_mode == "Negative":
        tokens.extend(("negative", "_neg", "-neg"))
    matched = [item for item in archives if any(token in item["name"].casefold() for token in tokens)]
    if matched:
        return matched, False
    return [{**item, "role": "shared_raw_archive"} for item in archives], bool(archives)


def _unassigned_archives(
    archives: list[dict[str, Any]], files_of_units: list[list[dict[str, Any]]]
) -> list[dict[str, Any]]:
    """The archives on the page that no unit was given.

    As soon as one archive names a unit's analysis id or polarity, that unit is given only those that
    do, and an archive whose name says neither goes to no unit. It may be the study's main archive
    beside QC archives named for a polarity, so it must not disappear without a word.
    """
    given = {(item["name"], item["url"]) for files in files_of_units for item in files}
    return [item for item in archives if (item["name"], item["url"]) not in given]


def _page_warnings(unassigned: list[dict[str, Any]], unrecognised: list[str]) -> list[str]:
    """What every unit of a study says about the entries of its download page that no unit was given."""
    warnings = []
    if unassigned:
        warnings.append(
            f"{_UNASSIGNED_WARNING}{', '.join(str(item['name']) for item in unassigned)}. They may hold "
            "this unit's data, so check them before running it on the files listed here."
        )
    if unrecognised:
        warnings.append(f"{_UNRECOGNISED_WARNING}{', '.join(unrecognised)}.")
    return warnings


_POLARITY_TOKEN = re.compile(r"^(?P<mode>pos|neg)(?:itive|ative)?\d*$", re.IGNORECASE)


def file_polarity(name: str) -> str:
    """The ion mode a raw-file name states, or "" when it states none.

    Token-wise rather than by substring, because a substring test reads "pos" out of words that
    have nothing to do with polarity. One real study in this catalog is named
    211210_SVC_Pozzi__Lipidomics_NEG_S01.mzXML, and a submitter surname is not an ion mode.
    """
    tokens = re.split(r"[^A-Za-z0-9]+", str(name or ""))
    found = {
        match.group("mode").casefold()
        for token in tokens
        if (match := _POLARITY_TOKEN.match(token))
    }
    if len(found) != 1:
        return ""
    return "Positive" if found.pop() == "pos" else "Negative"


def _partition_samples(
    samples: list[dict[str, Any]], ion_mode: str, multiple: bool
) -> tuple[list[dict[str, Any]], str]:
    """Return the study samples that belong to THIS analysis unit, and why.

    WHAT THIS ENDS. Metabolomics Workbench publishes its factor table at study level, so this
    adapter computed the sample list once and gave the same list to every analysis unit -- and
    said so, in a warning on every such unit: "Metabolomics Workbench factors are study-level;
    verify that each sample belongs to this analysis_id." Nothing ever verified it. Measured on
    2026-09-21: of 536 studies holding a campaign-eligible LC-MS unit, 291 had units whose file
    lists were byte-for-byte identical. ST003038's "DDA Positive" and "DDA Negative" units each
    held the same twenty files, ten named POS and ten named NEG, so either unit would have
    aligned both polarities together.

    The evidence to split them was already present and unused: every sample carries a raw_file
    name, and those names state the polarity. This uses that, the same way _partition_archives
    already uses it for archive names.

    WHAT IT WILL NOT DO. It never invents a split. If the file names do not state a polarity, if
    only one polarity is present, or if the unit itself is labelled Both or Unknown, the whole
    list is returned with a reason, and the caller marks the unit for review rather than
    recording a determination nothing supports.
    """
    if not multiple or ion_mode not in {"Positive", "Negative"}:
        return samples, ""
    labelled = [(item, file_polarity(item.get("raw_file", ""))) for item in samples]
    stated = {polarity for _, polarity in labelled if polarity}
    if not stated:
        return samples, "raw-file names state no ion mode, so samples could not be split by polarity"
    if len(stated) == 1:
        # Every file names the same polarity. Either the study really is single-polarity and the
        # unit list is already right, or the unit's own label disagrees with every file it holds.
        only = stated.pop()
        if only != ion_mode:
            return samples, (
                f"every raw-file name states {only} but this unit is labelled {ion_mode}"
            )
        return samples, ""
    matched = [item for item, polarity in labelled if polarity == ion_mode]
    unstated = [item for item, polarity in labelled if not polarity]
    if not matched:
        return samples, (
            f"the study holds both polarities and none of the raw-file names states {ion_mode}"
        )
    if unstated:
        return samples, (
            f"{len(unstated)} of {len(samples)} raw-file names state no ion mode, so the split "
            "would silently drop them"
        )
    return matched, ""


def _samples(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result = []
    for index, row in enumerate(rows, start=1):
        sample_id = str(
            row.get("local_sample_id") or row.get("sample_id") or row.get("sample") or f"sample_{index}"
        ).strip()
        values: dict[str, str] = {}
        values.update(parse_name_value_pairs(str(row.get("factors") or "")))
        values.update(parse_name_value_pairs(str(row.get("additional_sample_data") or "")))
        for key, value in row.items():
            if key not in {"study_id", "local_sample_id", "sample_id", "sample", "factors"}:
                values.setdefault(display_field_name(key), str(value or "").strip())
        result.append(
            {
                "sample_id": sample_id,
                "source_name": str(row.get("subject_id") or row.get("subject") or sample_id),
                "raw_file": str(row.get("raw_data") or row.get("raw_file") or row.get("filename") or sample_id),
                "values": values,
            }
        )
    return result
