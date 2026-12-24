from __future__ import annotations

import csv
import re
import urllib.error
import urllib.parse
from pathlib import Path
from typing import Any

from .common import (
    RepositoryHttpClient,
    assay_rows,
    display_field_name,
    extract_publications,
    first_matching_value,
    infer_acquisition,
    infer_chromatography,
    infer_ion_mobility,
    infer_ion_mode,
    infer_omics,
    infer_separation,
    infer_untargeted,
    metadata_scalar,
    normalized_text,
    parse_apache_index,
    source_evidence,
)


# WHAT AN ASSAY SAYS IT IS. MetaboLights names an assay file after its technique (a_MTBLS1_LC-MS_positive_...),
# and the technology platform of the study page begins with the same technique in words. Of the 7,812 assays
# listed in December 2026 all but 70 name exactly one technique in one of the two. The joined text of the rows,
# read before, holds none of it for an NMR assay with a sample called "LC blank".
_TECHNIQUES: tuple[tuple[str, re.Pattern[str]], ...] = tuple((name, re.compile(pattern)) for name, pattern in (
    ("NMR", r"\bnmr\b|nuclear magnetic|magnetic resonance|\bmr ?imaging\b"),
    ("MALDI/imaging", r"\bms ?imaging\b|\bimaging ms\b|mass spectrometry imaging|\bmaldi\b|\bdesi\b|laser desorption"),
    ("CE-MS", r"\bce-?ms\b|capillary electrophoresis"),
    ("DI-MS", r"\b(?:di|fia)-?ms\b|\bspe-ims-ms\b|direct infusion|flow injection"),
    ("LC-DAD", r"\blc-dad\b|diode array"),
    ("GC-FID", r"\bgc-fid\b|flame ioni[sz]ation"),
    ("GC-MS", r"\bgc(?:xgc)?-?ms\b|gas chromatography ms"),
    ("LC-MS", r"\blc-?ms\b|liquid chromatography"),
))


def declared_technique(assay_name: str, technology_type: Any, platform: Any) -> str:
    """The one technique the assay declares, or "" when it declares none or several."""
    if "NMR" in _techniques(technology_type):
        return "NMR"
    name, stated = _techniques(assay_name), _techniques(platform)
    for found in (name, stated, name & stated):
        if len(found) == 1:
            return next(iter(found))
    return ""


def _techniques(value: Any) -> set[str]:
    text = normalized_text(value)
    return {name for name, pattern in _TECHNIQUES if pattern.search(text)}


class MetaboLightsAdapter:
    name = "metabolights"
    api = "https://www.ebi.ac.uk/metabolights/ws"
    public = "https://ftp.ebi.ac.uk/pub/databases/metabolights/studies/public"

    def __init__(self, client: RepositoryHttpClient | None = None) -> None:
        self.client = client or RepositoryHttpClient()

    def list_accessions(self) -> list[str]:
        """Every public study. The list's technology field is empty for most of them, so it selects nothing:
        what a study holds is read from its assays, and an assay without mass spectrometry is labelled so."""
        payload = self.client.get_json(f"{self.api}/studies/technology")
        return sorted({str(item["accession"]) for item in payload})

    def _assay_table(self, accession: str, assay_name: str) -> tuple[Any, str]:
        """(the assay table, the URL it came from). The service answers some tables with an error although
        the same file is public, so the file is the second way."""
        quoted = urllib.parse.quote(assay_name)
        url = f"{self.api}/studies/{accession}/{quoted}"
        try:
            return self.client.get_json(url), url
        except (urllib.error.HTTPError, ValueError):
            url = f"{self.public}/{accession}/{quoted}"
            return {"data": {"rows": _isa_rows(self.client.get_text(url))}}, url

    def reparse_units(self, payload: dict[str, Any]) -> list[dict[str, Any]] | None:
        from ..offline_reparse import reparse_stored

        return reparse_stored(self.name, payload)

    def inspect_metadata(self, accession: str) -> dict[str, Any]:
        accession = accession.upper()
        study_url = f"{self.api}/studies/{accession}"
        study_payload = self.client.get_json(study_url)
        investigation = study_payload.get("isaInvestigation", {})
        mtbls = study_payload.get("mtblsStudy", {})
        studies = investigation.get("studies") or []
        study = studies[0] if studies else {}
        # The study page names the assays itself. The assay listing says the same (875 of 875 stored studies) and
        # fails for some studies with a server error, so it is asked for only when the study page names none.
        declared = {
            str(item["filename"]): item
            for item in study.get("assays") or []
            if isinstance(item, dict) and item.get("filename")
        }
        listing_url = f"{self.api}/studies/{accession}/assays"
        listing = (
            {"data": {"assays": [{"filename": name} for name in declared]}}
            if declared else self.client.get_json(listing_url)
        )
        assay_names = [
            str(item.get("filename") or "")
            for item in listing.get("data", {}).get("assays", [])
            if item.get("filename")
        ]
        files_root = f"{self.public}/{accession}/FILES/"
        try:
            file_index = parse_apache_index(self.client.get_text(files_root))
        except Exception:
            file_index = {}
        study_table_url = f"{self.public}/{accession}/s_{accession}.txt"
        try:
            study_table = self.client.get_text(study_table_url)
        except Exception:
            study_table = ""
        material_values = _material_values(study)
        for key, values in _study_table_values(study_table).items():
            material_values.setdefault(key, {}).update(values)
        units = []
        assay_payloads: dict[str, Any] = {}
        for index, assay_name in enumerate(assay_names, start=1):
            payload, assay_url = self._assay_table(accession, assay_name)
            assay_payloads[assay_name] = payload
            rows = assay_rows(payload)
            samples = _samples(rows, material_values)
            files = _files(accession, rows, file_index, self.public)
            text_values = [assay_name, *[metadata_scalar(value) for row in rows for value in row.values()]]
            combined = " ".join(text_values)
            assay = declared.get(assay_name, {})
            technique = declared_technique(
                assay_name, assay.get("technologyType"), assay.get("technologyPlatform")
            )
            separation = technique or infer_separation(assay_name, combined)
            # A column that states the value decides; the joined text of the rows only fills what no column says.
            ion_mode = _stated(infer_ion_mode, rows, "Parameter Value[Scan polarity]") or infer_ion_mode(
                assay_name, combined
            )
            chromatography = _stated(infer_chromatography, rows, "Parameter Value[Column type]") or infer_chromatography(
                combined
            )
            acquisition = infer_acquisition(combined)
            warnings = []
            if assay_url.startswith(self.public):
                warnings.append(
                    "The assay table was read from the public ISA-Tab file, because the service gave an error. "
                    "It can name a raw file without the .zip that the public folder adds."
                )
            if not files:
                warnings.append("This assay did not expose raw or derived spectral data references.")
            if files and any(int(item.get("size_bytes") or 0) <= 0 for item in files):
                warnings.append("One or more spectral file sizes were unavailable from the public index.")
            if acquisition == "Unknown" and separation == "LC-MS":
                warnings.append("DDA/DIA/AIF must be confirmed from raw scan headers before reanalysis.")
            units.append(
                {
                    "source_subrecord_id": assay_name,
                    "label": assay_name,
                    "separation": separation,
                    "chromatography": chromatography,
                    "ion_mode": ion_mode,
                    "acquisition_mode": acquisition,
                    "ion_mobility": infer_ion_mobility(combined),
                    "instrument": _consistent_row_value(rows, ("Parameter Value[Instrument]", "Instrument")),
                    "target_omics": infer_omics(study.get("title"), study.get("description"), combined),
                    "untargeted": infer_untargeted(study.get("title"), study.get("description"), combined),
                    "review_status": "needs_review" if (separation == "LC-MS" and acquisition == "Unknown") or ion_mode == "Unknown" else "unreviewed",
                    "sample_metadata": samples,
                    "files": files,
                    "evidence": [
                        source_evidence(assay_url, "assay filename", assay_name),
                        *([source_evidence(study_url, "technologyPlatform", assay.get("technologyPlatform"))]
                          if assay.get("technologyPlatform") else []),
                        source_evidence(assay_url, "Scan polarity", ion_mode),
                        source_evidence(assay_url, "Instrument", _consistent_row_value(rows, ("Parameter Value[Instrument]", "Instrument"))),
                    ],
                    "warnings": warnings,
                }
            )
        return {
            "repository": self.name,
            "accession": accession,
            "title": str(study.get("title") or investigation.get("title") or ""),
            "description": str(study.get("description") or ""),
            "public_url": f"https://www.ebi.ac.uk/metabolights/{accession}",
            "license": str(mtbls.get("datasetLicense") or _comment_value(study, "License")),
            "publications": extract_publications(study.get("publications", [])),
            "metadata_sources": [study_url, *([] if declared else [listing_url]), study_table_url, files_root],
            # The day the public revision was made. updatedDate and releaseDate are no longer served.
            "source_updated_at": str(
                mtbls.get("updatedDate") or mtbls.get("releaseDate") or mtbls.get("revisionDatetime")
                or mtbls.get("firstPublicDate") or ""
            ),
            "analysis_units": units,
            "repository_metadata": {
                "study_api": study_payload,
                "assay_listing": listing,
                "assays": assay_payloads,
                "study_table": study_table,
            },
        }


def spectral_files(row: dict[str, Any]) -> list[dict[str, str]]:
    """Keep every spectral column, including numbered duplicates and list-valued cells."""
    result=[]
    pattern=re.compile(r'^(?:raw spectral data file|derived spectral data file|raw data file)(?:\s*(?:\[\d+\]|\(\d+\)|\.\d+|\d+))?$',re.I)
    for key,value in row.items():
        if not pattern.fullmatch(re.sub(r'[_-]+',' ',str(key).strip())):
            continue
        values=value if isinstance(value,list) else [value]
        for item in values:
            for name in re.split(r'\s*[;|]\s*',metadata_scalar(item)):
                if name.strip():
                    result.append({'name':name.strip(),'source_field':str(key)})
    return result


def _files(
    accession: str, rows: list[dict[str, Any]], index: dict[str, int], root: str
) -> list[dict[str, Any]]:
    selected: dict[str, dict[str, Any]] = {}
    from ..file_members import file_role
    for row_index,row in enumerate(rows):
        for reference in spectral_files(row):
            value = reference['name']
            normalized = value.replace("\\", "/").lstrip("/")
            if not normalized.upper().startswith("FILES/"):
                normalized = "FILES/" + normalized
            relative = normalized[6:]
            lower = relative.casefold()
            role,supported = file_role(relative)
            parsed=urllib.parse.urlsplit(value)
            url=value if parsed.scheme in {'http','https','ftp'} else f"{root}/{accession}/" + urllib.parse.quote(normalized, safe="/")
            selected.setdefault(
                lower,
                {
                    "name": value,
                    "size_bytes": index.get(relative, index.get(Path(relative).name, 0)),
                    "url": url,
                    "role": role,
                    "supported": supported,
                    "source_field": reference['source_field'],
                    "assay_row": row_index,
                    "membership_rule": 'metabolights.all_spectral_columns',
                },
            )
    return sorted(selected.values(), key=lambda item: item["name"].casefold())


def _samples(rows: list[dict[str, Any]], materials: dict[str, dict[str, str]]) -> list[dict[str, Any]]:
    result = []
    for index, row in enumerate(rows, start=1):
        references=spectral_files(row)
        from ..file_members import file_role
        preferred=sorted(references,key=lambda item:{'raw':0,'converted':1,'converted_unsupported':2}.get(file_role(item['name'])[0],3))
        raw_file = preferred[0]['name'] if preferred else ''
        sample_id = first_matching_value(row, ("sample name", "source name", "sample identifier")) or Path(raw_file.replace("\\", "/")).stem or f"sample_{index}"
        source_name = first_matching_value(row, ("source name",)) or sample_id
        values = dict(materials.get(sample_id.casefold(), {}))
        values.update(materials.get(source_name.casefold(), {}))
        spectral_fields={reference['source_field'] for reference in references}
        for key, value in row.items():
            if key in spectral_fields:
                continue
            if str(key).strip().casefold() in {
                "raw spectral data file", "derived spectral data file", "raw data file", "sample name", "source name"
            }:
                continue
            text = metadata_scalar(value)
            if text:
                values[display_field_name(key)] = text
        result.append({"sample_id": sample_id, "source_name": source_name, "raw_file": raw_file, "values": values,
                       "spectral_files":list(dict.fromkeys(item['name'] for item in references)),
                       "spectral_file_columns":references})
    return result


def _material_values(study: dict[str, Any]) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    for group_name in ("sources", "samples"):
        for item in study.get("materials", {}).get(group_name, []) or []:
            if not isinstance(item, dict):
                continue
            name = metadata_scalar(item.get("name"))
            if not name:
                continue
            values = result.setdefault(name.casefold(), {})
            for collection in ("characteristics", "factorValues"):
                for entry in item.get(collection, []) or []:
                    if not isinstance(entry, dict):
                        continue
                    field = metadata_scalar(entry.get("category") or entry.get("factorName") or entry.get("name"))
                    value = metadata_scalar(entry.get("value") or entry.get("annotationValue"))
                    if field and value:
                        values[field] = value
    return result


def _study_table_values(text: str) -> dict[str, dict[str, str]]:
    lines = [line for line in text.splitlines() if line.strip()]
    result: dict[str, dict[str, str]] = {}
    if not lines:
        return result
    for row in csv.DictReader(lines, delimiter="\t"):
        sample = first_matching_value(row, ("sample name",))
        if not sample:
            continue
        values = result.setdefault(sample.casefold(), {})
        for key, value in row.items():
            text_value = metadata_scalar(value)
            if text_value and ("characteristics[" in key.casefold() or "factor value[" in key.casefold()):
                values[display_field_name(key)] = text_value
    return result


def _isa_rows(text: str) -> list[dict[str, str]]:
    """The rows of an ISA-Tab table as the service gives them: a repeated header becomes "Unit.1", "Unit.2"."""
    table = [line for line in csv.reader(text.splitlines(), delimiter="\t") if any(cell.strip() for cell in line)]
    seen: dict[str, int] = {}
    headers = []
    for header in table[0] if table else []:
        headers.append(f"{header}.{seen[header]}" if header in seen else header)
        seen[header] = seen.get(header, 0) + 1
    return [dict(zip(headers, [*line, *[""] * (len(headers) - len(line))])) for line in table[1:]]


def _stated(infer: Any, rows: list[dict[str, Any]], column: str) -> str:
    """What the values of one column say, read with `infer`; "" when the column is empty or says nothing known."""
    value = infer(" ".join(sorted({first_matching_value(row, (column,)) for row in rows})))
    return "" if value == "Unknown" else value


def _consistent_row_value(rows: list[dict[str, Any]], names: tuple[str, ...]) -> str:
    values = {
        first_matching_value(row, names)
        for row in rows
        if first_matching_value(row, names)
    }
    return next(iter(values)) if len(values) == 1 else ""


def _comment_value(study: dict[str, Any], name: str) -> str:
    for item in study.get("comments", []) or []:
        if str(item.get("name") or "").casefold() == name.casefold():
            return str(item.get("value") or "")
    return ""
