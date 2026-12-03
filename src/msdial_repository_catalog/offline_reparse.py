"""Pure reconstruction from stored responses. This module never contacts a repository."""

from __future__ import annotations

import copy
import hashlib
import json
import re
import urllib.parse
from collections import defaultdict
from typing import Any

from .adapters.common import parse_name_value_pairs


class StoredResponseClient:
    def __init__(self, responses: dict[str, Any]):
        self.responses = responses

    def get_json(self, url: str) -> Any:
        if url not in self.responses:
            raise ValueError(f"Response was not stored: {url}")
        return copy.deepcopy(self.responses[url])

    def get_text(self, url: str) -> str:
        value = self.get_json(url)
        return value if isinstance(value, str) else json.dumps(value)


def reparse_stored(repository: str, payload: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Replay only stored metadata through the adapters, then project the evidence engine.

    Optional absent responses remain absent. Unlike the network client this client has no
    fallback. Original file sizes/checksums are restored when the old crawl did not store an index.
    """
    metadata = payload.get("repository_metadata") or {}
    accession = str(payload.get("accession") or "")
    if repository == "metabobank":
        return _bank_units(payload)
    if repository == "mb_post":
        return _post_units(payload)
    if repository == "metabolights":
        from .adapters.metabolights import MetaboLightsAdapter

        if not all(key in metadata for key in ("study_api", "assay_listing", "assays")):
            return None
        adapter = MetaboLightsAdapter()
        root = f"{adapter.api}/studies/{accession}"
        responses = {root: metadata["study_api"], root + "/assays": metadata["assay_listing"],
                     f"{adapter.public}/{accession}/s_{accession}.txt": metadata.get("study_table", "")}
        responses.update({root + "/" + urllib.parse.quote(name): value
                          for name, value in metadata["assays"].items()})
    else:
        raise ValueError(f"Unsupported stored replay: {repository}")
    adapter.client = StoredResponseClient(responses)
    rebuilt = adapter.inspect_metadata(accession)
    units = rebuilt["analysis_units"]
    original_files = {str(f.get("name") or f.get("path") or "").replace("\\", "/").casefold(): f
                      for u in payload.get("analysis_units", []) for f in u.get("files", [])}
    for unit in units:
        for item in unit.get("files", []):
            original = original_files.get(str(item.get("name") or "").replace("\\", "/").casefold())
            if original:
                for key in ("size_bytes", "checksum"):
                    if not item.get(key) and original.get(key):
                        item[key] = original[key]
    return project_units(repository, {**payload, "analysis_units": units}, units)


def project_units(repository: str, payload: dict[str, Any], units: list[dict[str, Any]]) -> list[dict[str, Any]]:
    from .classification.report import classify_unit

    result = []
    for unit in units:
        classification, _, _ = classify_unit(repository, payload, {
            **unit, "title": payload.get("title", ""), "description": payload.get("description", "")}, payload_unit=unit)
        projected = dict(unit)
        for name, resolution in classification.items():
            if name == "untargeted":
                projected[name] = {"true": True, "false": False}.get(resolution.value)
            else:
                projected[name] = resolution.value
        projected["classification"] = {name: value.as_dict() for name, value in classification.items()}
        if any(x.state == "contested" for x in classification.values()):
            projected["review_status"] = "needs_review"
        result.append(projected)
    return result


def factor_values(sample: dict[str, Any]) -> dict[str, str]:
    values = {**parse_name_value_pairs(sample["factors"]), **parse_name_value_pairs(sample["additional"])}
    return {re.sub(r"[^a-z0-9]", "", key.casefold()): value for key, value in values.items()}


def factor_acquisition(values: dict[str, str]) -> set[str]:
    from .classification.vocabulary import acquisition_from_field

    modes: set[str] = set()
    for key in ("acquisition", "acquisitionmode", "scantype", "samplesource"):
        raw = values.get(key, "")
        # Sample-source is a heterogeneous field: only exact acquisition tokens are meaningful.
        if key != "samplesource" or raw.casefold() in {"dda", "dia", "aif", "swath", "ms1", "fullscan"}:
            modes.update(acquisition_from_field(raw))
    if values.get("mslevel", "").strip() == "1":
        modes.add("FullScan")
    return modes


def workbench_units(payload: dict[str, Any]) -> list[dict[str, Any]] | None:
    from .stored_sources import parse_mwtab

    metadata = payload.get("repository_metadata") or {}
    mwtab = (metadata.get("stored_sources") or {}).get("mwtab") or {}
    old_units = payload.get("analysis_units")
    if not isinstance(old_units, list):
        return None
    units = []
    for parent in old_units:
        identifier = str(parent.get("parent_source_subrecord_id") or parent["source_subrecord_id"])
        record = mwtab.get(identifier)
        if not record:
            units.append({**parent, "reparse_status": "mwtab_not_stored"})
            continue
        parsed = parse_mwtab(record["text"])
        if parsed["identity"].get("ANALYSIS_ID") != identifier:
            raise ValueError("mwTab belongs to another analysis")
        by_file: dict[str, list[tuple[dict[str, Any], dict[str, str]]]] = defaultdict(list)
        for sample in parsed["samples"]:
            values = factor_values(sample)
            name = values.get("rawfilenamerawfilename") or values.get("rawfilename") or sample["sample"]
            by_file[name.replace("\\", "/")].append((sample, values))
        if not by_file:
            units.append({**parent, "reparse_status": "no_mwtab_samples"})
            continue
        groups: dict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)
        for name, entries in by_file.items():
            modes = set().union(*(factor_acquisition(values) for _, values in entries))
            raw_values: dict[str, str] = {}
            for sample, _ in entries:
                for key, value in {**parse_name_value_pairs(sample["factors"]),
                                   **parse_name_value_pairs(sample["additional"])}.items():
                    if key in raw_values and raw_values[key] != value:
                        raw_values[key] = " | ".join(sorted(set(raw_values[key].split(" | ") + [value])))
                    else:
                        raw_values[key] = value
            groups[tuple(sorted(modes))].append({"sample_id": entries[0][0]["sample"],
                "source_name": entries[0][0]["subject"], "raw_file": name, "values": raw_values,
                "factor_records": [sample for sample, _ in entries]})
        for modes, samples in sorted(groups.items()):
            member_names = sorted(x["raw_file"] for x in samples)
            suffix = hashlib.sha256(json.dumps(member_names, ensure_ascii=False).encode()).hexdigest()[:20]
            child = {**parent, "source_subrecord_id": identifier if len(groups) == 1 else f"{identifier}#members:{suffix}",
                "parent_source_subrecord_id": identifier, "sample_metadata": samples,
                "acquisition_factor_values": list(modes), "reparse_status": "mwtab_samples",
                "label": parent.get("label", identifier) + (" / " + "+".join(modes or ("Unknown",)) if len(groups) > 1 else "")}
            units.append(child)
    return project_units("metabolomics_workbench", {**payload, "analysis_units": units}, units)


def member_names(unit: dict[str, Any]) -> set[str]:
    names = {str(x.get("raw_file") or "").replace("\\", "/") for x in unit.get("sample_metadata") or []}
    return names - {""}


def matching_units(original: dict[str, Any], rebuilt: list[dict[str, Any]], repository: str) -> list[dict[str, Any]]:
    source = str(original.get("source_subrecord_id") or "")
    if repository in {"metabolomics_workbench", "metabolights"}:
        return [u for u in rebuilt if (u.get("parent_source_subrecord_id") or u.get("source_subrecord_id")) == source]
    members = member_names(original)
    if members:
        return [u for u in rebuilt if members & member_names(u)]
    return [u for u in rebuilt if u.get("source_subrecord_id") == source]


def _group_by_evidence(repository, payload, rows):
    """Group by the resolved unit evidence, never the legacy joined-text inference signature."""
    from .classification.engine import FIELDS

    projected = project_units(repository, {**payload, "analysis_units": rows}, rows)
    groups = {}
    for unit in projected:
        classification = unit["classification"]
        key = tuple((field, classification[field]["value"], classification[field]["state"],
                     tuple(sorted(str(c.get("value")) for c in classification[field].get("candidates", []))))
                    for field in FIELDS)
        if unit.get("metadata_missing"):
            key += (("missing", unit["source_subrecord_id"]),)
        group = groups.setdefault(key, {**unit, "sample_metadata": [], "files": []})
        group["sample_metadata"].extend(unit["sample_metadata"])
        group["files"].extend(unit["files"])
    result = []
    for unit in groups.values():
        members = sorted(member_names(unit))
        digest = hashlib.sha256(json.dumps(members, ensure_ascii=False).encode()).hexdigest()[:20]
        unit["source_subrecord_id"] = "members:" + digest
        unit["files"] = list({(f.get("url"), f.get("name")): f for f in unit["files"]}.values())
        unit["reparse_status"] = "stored_unit_evidence"
        result.append(unit)
    # Re-resolve combined evidence to retain every distinct source row, not just the first row.
    return project_units(repository, {**payload, "analysis_units": result}, result)


def _bank_units(payload):
    from .adapters.metabobank import _files, _raw_references, _samples

    metadata = payload.get("repository_metadata") or {}
    if not all(k in metadata for k in ("sdrf_rows", "filelist", "data_root")):
        return None
    rows = []
    for index, row in enumerate(metadata["sdrf_rows"]):
        files, _ = _files(metadata["filelist"], _raw_references([row]), metadata["data_root"])
        rows.append({"source_subrecord_id": str(index), "sample_metadata": _samples([row]),
                     "files": files, "label": "Stored SDRF assay", "warnings": []})
    return _group_by_evidence("metabobank", payload, rows)


def _post_units(payload):
    from .adapters.mbpost import _sample
    from .adapters.common import sidecar_name

    metadata = payload.get("repository_metadata") or {}
    if not all(k in metadata for k in ("project", "file_listing", "raw_file_details")):
        return None
    project = metadata["project"]
    location = str(project.get("location") or payload["accession"] + ".0")
    items = [x for x in metadata["file_listing"].get("list", []) if x.get("type") == "raw"]
    rows = []
    for item in items:
        name = str(item.get("name") or "")
        if sidecar_name(name):
            continue
        detail = metadata["raw_file_details"].get(name.casefold(), metadata["raw_file_details"].get(name))
        included = [item] + [x for x in items if sidecar_name(str(x.get("name") or ""))
                            and str(x.get("name") or "").casefold().startswith(name.casefold() + ".")]
        files = [{"name": x["name"], "size_bytes": int(x.get("size") or 0),
                  "url": f"https://repository.massbank.jp/api/download/{location}",
                  "role": "sidecar" if sidecar_name(x["name"]) else "raw",
                  "checksum": x.get("checksum", "")} for x in included]
        rows.append({"source_subrecord_id": name, "label": "Stored file assay",
                     "sample_metadata": [_sample(item, detail or {}, project)], "files": files,
                     "warnings": [], "metadata_missing": detail is None})
    return _group_by_evidence("mb_post", payload, rows)
