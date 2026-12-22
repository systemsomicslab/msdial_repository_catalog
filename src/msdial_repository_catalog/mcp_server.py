from __future__ import annotations

import hashlib
import json
import os
import threading
from pathlib import Path
from typing import Any, Callable, TypeVar

from .campaign_lock import CampaignLockedError, campaign_lock_status
from .class_proposal import (
    ABSTENTION_KIND,
    ANALYSIS_INPUT_MODEL,
    analysis_samples,
    build_class_proposal_request,
    field_based_proposal,
    validate_class_proposal,
)
from .class_selection import abstention_record, automatic_class_proposal, select_class_fields
from .ion_mobility import ion_mobility_evidence

from .models import ClassAssignment, ClassProposal, stable_id
from .ratification import ACCEPTED_STATUS, RatificationError, normalize_ratification
from .storage import Catalog
from .update_jobs import REPOSITORIES, UpdateJobManager

DEFAULT_DATABASE = Path(
    os.environ.get(
        "MSDIAL_REPOSITORY_CATALOG",
        str(Path.home() / ".msdial" / "repository-catalog.sqlite"),
    )
).expanduser()

try:
    from mcp.server import MCPServer

    mcp = MCPServer("MS-DIAL Repository Metadata Catalog")
except ImportError:
    mcp = None

F = TypeVar("F", bound=Callable[..., Any])
_UPDATE_MANAGERS: dict[Path, UpdateJobManager] = {}
_UPDATE_MANAGERS_LOCK = threading.Lock()


def tool() -> Callable[[F], F]:
    if mcp is None:
        return lambda function: function
    return mcp.tool()


def _database(value: str = "") -> Path:
    return Path(value).expanduser().resolve() if value.strip() else DEFAULT_DATABASE.resolve()


def _update_manager(database: str = "") -> UpdateJobManager:
    path = _database(database)
    with _UPDATE_MANAGERS_LOCK:
        return _UPDATE_MANAGERS.setdefault(path, UpdateJobManager(path))


@tool()
def msdial_catalog_status(database: str = "") -> dict[str, Any]:
    """Report the local catalog path, schema, indexed record counts, and any campaign lock."""
    with Catalog(_database(database)) as catalog:
        return {**catalog.stats(), "campaign_lock": campaign_lock_status(catalog.path)}


@tool()
def msdial_catalog_update_start(
    repositories: list[str] | None = None,
    mode: str = "indexed",
    limit: int | None = None,
    confirmed: bool = False,
    database: str = "",
) -> dict[str, Any]:
    """Start a metadata-only catalog update; public repository services are contacted.

    Refused while a campaign lock exists beside the database, stale or not: an update rewrites the
    rows a running campaign's approved Class proposals and run records depend on.
    """
    selected = repositories or list(REPOSITORIES)

    def refused(report: dict[str, Any]) -> dict[str, Any]:
        return {
            "started": False,
            "refused": "campaign_lock",
            "campaign_lock": report,
            "message": (
                f"A catalog update is refused while a campaign holds this catalog. {report.get('message', '')}"
            ),
            "repositories": selected,
            "mode": mode,
        }

    lock = campaign_lock_status(_database(database))
    if lock["locked"]:
        return refused(lock)
    if not confirmed:
        return {
            "confirmation_required": True,
            "message": (
                "This contacts public repository services. Confirm the repository list and "
                "whether the scope is indexed, unindexed-only, or discover-and-refresh-all."
            ),
            "repositories": selected,
            "mode": mode,
            "limit": limit,
        }
    try:
        return _update_manager(database).start(selected, mode=mode, limit=limit)
    except CampaignLockedError as error:  # Taken between the check above and the start.
        return refused(error.report)


@tool()
def msdial_catalog_update_status(database: str = "") -> dict[str, Any]:
    """Report progress, elapsed time, ETA, and outcomes for the current update job."""
    return _update_manager(database).status()


@tool()
def msdial_catalog_update_cancel(database: str = "") -> dict[str, Any]:
    """Request cancellation after the accession currently being read finishes."""
    return _update_manager(database).cancel()


@tool()
def msdial_catalog_storage_report(database: str = "") -> dict[str, Any]:
    """Report local database size and compressed source-payload storage use."""
    with Catalog(_database(database)) as catalog:
        return catalog.storage_report()


@tool()
def msdial_catalog_search(
    text: str = "",
    repository: str = "",
    accessions: list[str] | None = None,
    separation: str = "",
    chromatography: str = "",
    ion_mode: str = "",
    acquisition_mode: str = "",
    target_omics: str = "",
    biological_context: str = "",
    review_status: str = "",
    max_download_gb: float | None = None,
    limit: int = 50,
    database: str = "",
) -> dict[str, Any]:
    """Search local analysis units without contacting a public repository or using an LLM."""
    with Catalog(_database(database)) as catalog:
        matches = catalog.search(
            text=text,
            repository=repository,
            accessions=accessions,
            separation=separation,
            chromatography=chromatography,
            ion_mode=ion_mode,
            acquisition_mode=acquisition_mode,
            target_omics=target_omics,
            biological_context=biological_context,
            review_status=review_status,
            max_download_bytes=(
                int(max_download_gb * 1024**3) if max_download_gb is not None else None
            ),
            limit=limit,
        )
    requested = [str(item).strip() for item in (accessions or []) if str(item).strip()]
    found = sorted({str(item["accession"]) for item in matches})
    return {
        "query": {
            "text": text,
            "repository": repository,
            "accessions": requested,
            "biological_context": biological_context,
        },
        "matches": matches,
        "accessions_found": found,
        "accessions_missing": [item for item in requested if item not in found],
    }


@tool()
def msdial_catalog_get_analysis_unit(
    unit_id: str,
    database: str = "",
    include_samples: bool = False,
    sample_limit: int = 0,
    include_files: bool = False,
    file_limit: int = 0,
    include_inputs: bool = False,
    input_limit: int = 0,
) -> dict[str, Any]:
    """Return one bounded MS-DIAL-compatible analysis unit with its sample and file manifests.

    Samples, files and analysis inputs are all written beside the database and
    named by path rather than inlined. A 200-file unit returned 57,647
    characters, 99.6% of it the file list, which no caller could receive.
    """
    database_path = _database(database)
    with Catalog(database_path) as catalog:
        unit = catalog.get_unit(unit_id)
    samples = list(unit.get("samples", []))
    files = list(unit.get("files", []))
    inputs = list(unit.get("analysis_inputs", []))
    handoffs = database_path.parent / "handoffs"
    handoffs.mkdir(parents=True, exist_ok=True)
    sample_path = handoffs / f"{unit_id}-samples.json"
    file_path = handoffs / f"{unit_id}-files.json"
    input_path = handoffs / f"{unit_id}-inputs.json"
    sample_path.write_text(
        json.dumps(samples, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    file_path.write_text(
        json.dumps(files, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    input_path.write_text(
        json.dumps(inputs, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    response = dict(unit)
    response["sample_count"] = len(samples)
    response["sample_table_path"] = str(sample_path.resolve())
    response["file_count"] = len(files)
    response["file_manifest_path"] = str(file_path.resolve())
    response["analysis_input_count"] = len(inputs)
    response["analysis_input_manifest_path"] = str(input_path.resolve())
    if include_inputs:
        limit = max(0, int(input_limit))
        response["analysis_inputs"] = inputs[:limit] if limit else inputs
        response["analysis_inputs_truncated"] = bool(limit and len(inputs) > limit)
    else:
        response["analysis_inputs"] = []
        response["analysis_inputs_omitted"] = True
    if include_samples:
        limit = max(0, int(sample_limit))
        response["samples"] = samples[:limit] if limit else samples
        response["samples_truncated"] = bool(limit and len(samples) > limit)
    else:
        response["samples"] = []
        response["samples_omitted"] = True
    if include_files:
        limit = max(0, int(file_limit))
        response["files"] = files[:limit] if limit else files
        response["files_truncated"] = bool(limit and len(files) > limit)
    else:
        response["files"] = []
        response["files_omitted"] = True
    return response


@tool()
def msdial_catalog_class_request(
    unit_id: str,
    purpose: str,
    database: str = "",
    include_samples: bool = False,
    sample_limit: int = 0,
) -> dict[str, Any]:
    """Build the bounded metadata request used by an agent to propose Class and contrasts."""
    database_path = _database(database)
    with Catalog(database_path) as catalog:
        unit = catalog.get_unit(unit_id)
    unit = {**unit, "samples": analysis_samples(unit)}
    request = build_class_proposal_request(
        unit,
        purpose,
        include_samples=include_samples,
        sample_limit=max(0, int(sample_limit)),
    )
    sample_path = database_path.parent / "handoffs" / f"{unit_id}-samples.json"
    sample_path.parent.mkdir(parents=True, exist_ok=True)
    sample_path.write_text(
        json.dumps(unit.get("samples", []), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    request["sample_table_path"] = str(sample_path.resolve())
    return request


@tool()
def msdial_catalog_class_selection(
    unit_id: str,
    purpose: str = "",
    database: str = "",
) -> dict[str, Any]:
    """Report which declared experimental factor would define Class for a unit, or why none does.

    Read-only: it saves nothing. An agent reanalysing a whole repository cannot ask anyone
    which column is the design, so this chooses only among the columns a submitter declared
    as experimental factors and abstains rather than guessing from the other metadata. The
    returned record names what was adopted, what was refused and on what measurement.
    """
    with Catalog(_database(database)) as catalog:
        unit = catalog.get_unit(unit_id)
    proposal, decision = automatic_class_proposal(unit, purpose)
    if proposal is not None:
        counts: dict[str, int] = {}
        for item in proposal.assignments:
            counts[item.class_label] = counts.get(item.class_label, 0) + 1
        decision["class_counts"] = dict(sorted(counts.items(), key=lambda item: (-item[1], item[0])))
        decision["assignment_count"] = len(proposal.assignments)
    return decision


@tool()
def msdial_catalog_save_class_proposal(
    unit_id: str,
    purpose: str,
    selected_fields: list[str],
    assignments_json: str,
    rationale: str,
    contrast_definition_json: str = "{}",
    model: str = "agent",
    confirmed: bool = False,
    database: str = "",
    abstain: bool = False,
    ratification: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate and save an agent Class proposal only after explicit user confirmation.

    Leaving `selected_fields` empty and `assignments_json` empty asks the catalog to choose
    from the columns the submitter declared as experimental factors, which is what an agent
    reanalysing a whole repository has to do; it abstains rather than guessing when nothing
    was declared. The confirmation is required either way.

    `abstain=True` records that abstention, so that the unit can run with no contrast: every
    sample in one Class, with the reason and the factors considered. It is saved only where the
    catalog abstains, and only after the same confirmation, because declining to compare is a
    decision the person ratifies like a grouping.

    `ratification` is a campaign approval standing in for that confirmation, for a campaign that
    cannot ask a person once per unit: {"approval_id", "manifest_digest"} of the
    msdial-campaign-authorization.v1 record the person approved, optionally "authorization_sha256"
    (of that record as read), "campaign_id", and "proposal_id" (the Class digest the approved
    manifest names for this unit; a different proposal is refused). A ratified save needs no
    confirmed=true, for a proposal or an abstention alike; the ratification is stored with the
    proposal and returned. One that lacks the approval id or the digest is refused, never ignored.
    """
    try:
        checked = normalize_ratification(ratification)
    except RatificationError as error:
        return {"saved": False, "ratification_refused": error.codes, "message": str(error)}
    # The campaign approval is the confirmation; without one, nothing here changes.
    approved = confirmed or checked is not None

    def save(proposal: ClassProposal, **extra: Any) -> dict[str, Any]:
        proposal.status = ACCEPTED_STATUS
        try:
            with Catalog(_database(database)) as catalog:
                stored = catalog.save_class_proposal(
                    proposal, ratification=ratification if checked is not None else None
                )
        except RatificationError as error:
            return {"saved": False, "ratification_refused": error.codes, "message": str(error)}
        result = {"saved": True, **extra, "proposal": proposal.as_dict()}
        if stored is not None:
            result["ratification"] = stored
        return result

    assignments_payload = json.loads(assignments_json) if assignments_json.strip() else []
    contrast = json.loads(contrast_definition_json or "{}")
    with Catalog(_database(database)) as catalog:
        unit = catalog.get_unit(unit_id)
    if abstain:
        if assignments_payload or selected_fields:
            return {"saved": False, "message": "An abstention names no field and no assignment."}
        try:
            record, decision = abstention_record(unit, purpose)
        except ValueError as exc:
            return {"saved": False, "message": f"The abstention could not be recorded: {exc}"}
        if record is None:
            return {
                "saved": False,
                "class_selection": decision,
                "message": (
                    "The declared experimental factors define a Class for this unit, so there is no abstention "
                    "to record. Review and save that proposal instead."
                ),
            }
        if not approved:
            return {
                "confirmation_required": True,
                "abstention_preview": {
                    "unit_id": unit_id,
                    "reason": decision["reason"],
                    "rationale": record.rationale,
                    "class_label": record.contrast_definition["class_label"],
                    "assignment_count": len(record.assignments),
                    "contrast_definition": record.contrast_definition,
                    "warnings": record.warnings,
                },
                "class_selection": decision,
                "message": (
                    "Review the abstention before saving it: the run will carry no contrast, and every sample "
                    "will take one Class."
                ),
            }
        return save(record, abstention=True)
    if contrast.get("kind") == ABSTENTION_KIND:
        # An abstention is the catalog's own record of its selection, never an agent's contrast.
        return {"saved": False, "message": "An abstention is recorded with abstain=True, not as a contrast definition."}
    if not assignments_payload:
        decision: dict[str, Any] | None = None
        if selected_fields:
            proposal = field_based_proposal(unit, purpose, selected_fields, rationale)
            proposal.contrast_definition = contrast
            proposal.model = model or proposal.model
        else:
            # No fields named: choose from the declared experimental factors. The choice is
            # still only a proposal, and saving it still needs the same confirmation.
            selected, decision = automatic_class_proposal(unit, purpose)
            if selected is None:
                return {
                    "saved": False,
                    "class_selection": decision,
                    "message": decision["notice"],
                    "next": "To let the unit run with no contrast, record this abstention with abstain=True; "
                            "it needs the same confirmation as a proposal.",
                }
            proposal = selected
            if contrast:
                proposal.contrast_definition = contrast
            if model and model != "agent":
                proposal.model = model
            if rationale.strip():
                proposal.rationale = rationale
        if not approved:
            counts: dict[str, int] = {}
            for item in proposal.assignments:
                counts[item.class_label] = counts.get(item.class_label, 0) + 1
            return {
                "confirmation_required": True,
                "proposal_preview": {
                    "unit_id": unit_id,
                    "selected_fields": proposal.selected_fields,
                    "class_counts": counts,
                    "assignment_count": len(proposal.assignments),
                    "rationale": proposal.rationale,
                    "contrast_definition": proposal.contrast_definition,
                    "warnings": proposal.warnings,
                },
                "class_selection": decision,
                "message": (
                    "Review the Class chosen from the declared experimental factors before saving it."
                    if decision is not None
                    else "Review the deterministic field projection before saving it."
                ),
            }
        return save(proposal)
    if not approved:
        return {
            "confirmation_required": True,
            "message": "Review the selected fields, every sample assignment, rationale, and contrast before saving.",
        }
    assignments = [
        ClassAssignment(
            sample_id=str(item["sample_id"]),
            class_label=str(item["class_label"]),
            values={str(key): str(value) for key, value in dict(item.get("values") or {}).items()},
        )
        for item in assignments_payload
    ]
    prompt_payload = json.dumps(
        {
            "unit_id": unit_id,
            "purpose": purpose,
            "selected_fields": selected_fields,
            "assignments": assignments_payload,
            "rationale": rationale,
            "contrast": contrast,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    proposal = ClassProposal(
        proposal_id=stable_id("agent-class-proposal", prompt_payload),
        unit_id=unit_id,
        purpose=purpose,
        selected_fields=selected_fields,
        assignments=assignments,
        rationale=rationale,
        contrast_definition=contrast,
        model=model,
        prompt_hash=hashlib.sha256(prompt_payload.encode("utf-8")).hexdigest(),
    )
    validate_class_proposal(unit, proposal)
    return save(proposal)


@tool()
def msdial_catalog_reanalysis_handoff(
    unit_id: str,
    class_proposal_id: str = "",
    database: str = "",
) -> dict[str, Any]:
    """Create a structured handoff for MS-DIAL Interactive without downloading raw data."""
    database_path = _database(database)
    with Catalog(database_path) as catalog:
        unit = catalog.get_unit(unit_id)
        proposal = catalog.get_class_proposal(class_proposal_id) if class_proposal_id else None
        scope = catalog.download_scope(
            [str(item.get("download_url") or "") for item in unit["files"]]
        )
        undeclared = (
            catalog.undeclared_checksums(unit["repository"], unit["accession"])
            if any(not str(item.get("checksum") or "").strip() for item in unit["files"]) else set()
        )
    required_review = [
        field
        for field in ("separation", "ion_mode", "acquisition_mode")
        if str(unit.get(field) or "Unknown") == "Unknown"
    ]
    blocking_reasons = [f"technical_metadata:{field}" for field in required_review]
    if proposal is None:
        blocking_reasons.append("class_proposal:missing")
    elif str(proposal.get("unit_id") or "") != unit_id:
        # A Class record saved for another unit settles nothing here, however it was ratified.
        blocking_reasons.append("class_proposal:other_unit")
    elif str(proposal.get("status") or "") != ACCEPTED_STATUS:
        blocking_reasons.append("class_proposal:not_accepted")
    # ONE ANALYSIS INPUT PER SAMPLE. get_unit returns the projected view, so the files, the sample
    # rows and the analysis inputs below are one projection of the stored rows and agree with each
    # other: a Waters folder is one input and its thirty-odd files are its members, never
    # thirty-odd samples.
    # Additive on v1: checksum_status not_declared, only on a file whose row holds no checksum because the
    # repository's page stated none. An empty checksum alone does not say why it is empty.
    files = [
        {**item, "checksum_status": "not_declared"}
        if not str(item.get("checksum") or "").strip()
        and (str(item.get("path") or ""), str(item.get("download_url") or "")) in undeclared
        else item
        for item in unit["files"]
    ]
    inputs = list(unit.get("analysis_inputs") or [])
    input_issues = list(unit.get("analysis_input_issues") or [])
    blocking_reasons.extend(
        f"analysis_input:{item['code']}" for item in input_issues if item.get("blocking")
    )
    urls = {str(item.get("download_url") or "") for item in files if item.get("download_url")}
    bundle_level = unit["repository"] == "mb_post" or len(urls) < len(files)
    # The unit-level reading, not the stored column: MTBKS217 is stored Enabled on its study
    # abstract and is Unknown here; MTBKS219/220 are Mixed (ion_mobility.py says why).
    mobility = unit.get("ion_mobility_evidence") or ion_mobility_evidence(unit)
    technical_settings = {
        key: unit.get(key)
        for key in (
            "separation", "chromatography", "ion_mode", "acquisition_mode",
            "ion_mobility", "instrument", "target_omics", "untargeted",
        )
    }
    technical_settings["ion_mobility"] = mobility["technical_setting"]
    analysis_rows = list(unit["samples"])
    samples, unit_attributes = _compact_sample_metadata(analysis_rows)
    sample_path = database_path.parent / "handoffs" / f"{unit_id}-samples.json"
    file_path = database_path.parent / "handoffs" / f"{unit_id}-files.json"
    input_path = database_path.parent / "handoffs" / f"{unit_id}-inputs.json"
    sample_path.parent.mkdir(parents=True, exist_ok=True)
    sample_path.write_text(
        json.dumps(samples, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    file_path.write_text(
        json.dumps(files, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    input_path.write_text(
        json.dumps(inputs, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    payload = {
        "schema": "msdial-repository-reanalysis-handoff.v1",
        "repository": unit["repository"],
        "accession": unit["accession"],
        "analysis_unit_id": unit_id,
        "source_subrecord_id": unit["source_subrecord_id"],
        "title": unit.get("title", ""),
        "description": unit.get("description", ""),
        "publications": unit.get("publications", []),
        "publication_status": _publication_status(unit),
        "technical_settings": technical_settings,
        # Additive on v1: the state, its source, and the instruments and container formats behind it.
        "ion_mobility_evidence": mobility,
        "repository_url": unit.get("public_url", ""),
        "files": files,
        "file_manifest_path": str(file_path.resolve()),
        "download_scope": {
            "kind": "accession_bundle_with_file_allowlist" if bundle_level else "unit_files",
            "url_scope": "accession" if bundle_level else "file",
            "allowlist_required": bundle_level,
            "allowlist_keys": ["path", "checksum"],
            "file_count": len(files),
            "analysis_file_count": len(inputs),
            "total_file_bytes": sum(int(item.get("size_bytes") or 0) for item in files),
            "bundle_bytes": scope["bundle_bytes"],
            "bundle_size_known": scope["bundle_size_known"],
            "bundle_shared_unit_count": scope["bundle_shared_unit_count"],
            "bundle_urls": scope["urls"],
            # Additive on v1: one object per URL, as a download store holds it, with every unit that
            # claims it (Catalog.download_objects), so Interactive can pre-claim shared objects
            # without querying the Catalog. An object whose size no listing states has bytes null,
            # and bundle_size_known is false then, and for a unit with no file or a file with no URL.
            "object_count": scope["object_count"],
            "unknown_size_object_count": scope["unknown_size_object_count"],
            "empty_digest_object_count": scope["empty_digest_object_count"],
            "files_without_url": scope["files_without_url"],
            "objects": scope["objects"],
            "note": (
                "Download URLs may resolve to an accession bundle. Retain only paths listed "
                "in files and verify checksums when supplied."
                if bundle_level else "Each URL represents a unit-scoped file."
            ),
        },
        "sample_count": len(analysis_rows),
        "analytical_sample_count": len(inputs),
        # Additive on v1. `files` still lists every file to download, folder members included, and
        # file_count counts them; analysis_inputs lists what MS-DIAL opens, one per sample row. It is
        # declared only when the listing names the inputs: a unit whose data sit inside accession
        # archives, or that publishes only converted files, finds its inputs after the download.
        "analysis_input_model": ANALYSIS_INPUT_MODEL,
        "analysis_inputs_declared": bool(inputs),
        "analysis_input_count": len(inputs),
        "analysis_inputs": inputs,
        "analysis_input_manifest_path": str(input_path.resolve()),
        "analysis_input_issues": input_issues,
        "split_hint": unit.get("split_hint"),
        "warnings": [
            f"analysis_input:{item['code']}: {item['message']}"
            for item in input_issues
            if not item.get("blocking")
        ]
        + list(mobility["warnings"]),
        "unit_attributes": unit_attributes,
        "sample_table_path": str(sample_path.resolve()),
        "sample_metadata": samples,
        "class_proposal": proposal,
        "review_status": unit["review_status"],
        "required_review": required_review,
        "blocking_reasons": blocking_reasons,
        "ready_for_download_planning": not blocking_reasons,
        "next_action": (
            "The sample table and the file listing disagree about the analysis inputs; see "
            "analysis_input_issues."
            if any(item.get("blocking") for item in input_issues)
            else "Pass this handoff to MS-DIAL Interactive for bounded download planning."
            if not required_review and proposal is not None
            else "Resolve required technical metadata and confirm a Class proposal first."
        ),
    }
    handoff_path = database_path.parent / "handoffs" / f"{unit_id}.json"
    handoff_path.parent.mkdir(parents=True, exist_ok=True)
    handoff_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    response = dict(payload)
    response["handoff_path"] = str(handoff_path.resolve())
    response["sample_metadata"] = []
    response["sample_metadata_omitted"] = True
    response["files"] = []
    response["files_omitted"] = True
    response["analysis_inputs"] = []
    response["analysis_inputs_omitted"] = True
    # One object per URL is one per file for a per-file unit, thousands of them: they are in the
    # handoff file, which is what Interactive reads.
    response["download_scope"] = {**payload["download_scope"], "objects": [], "objects_omitted": True}
    return response


@tool()
def msdial_catalog_record_analysis_run(
    run_id: str,
    unit_id: str,
    status: str,
    class_proposal_id: str = "",
    msdial_version: str = "",
    interactive_version: str = "",
    parameter_hash: str = "",
    parameter_file: str = "",
    mztab_path: str = "",
    mztab_sha256: str = "",
    qa_status: str = "",
    gate_verdict: str = "",
    gate_exit_code: int | None = None,
    output_paths: dict[str, str] | None = None,
    started_at: str = "",
    completed_at: str = "",
    provenance: dict[str, Any] | None = None,
    database: str = "",
) -> dict[str, Any]:
    """Record one production MS-DIAL run of a catalog unit in analysis_run. Local only; nothing runs.

    `run_id` is '<unit>[-part]:<production_job_id>' and `unit_id` the catalog unit (the parent of a
    split part). Idempotent on run_id: the same record twice changes nothing, and a later call adds
    or replaces what it passes. Paths are relative to the unit's workspace and no value may carry an
    absolute location. `completed` is reserved for a gate --strict exit 0; a run held only for a
    person's reading is recorded under a status that says so. Run records stay out of catalog
    snapshots unless local decisions are included.
    """
    try:
        with Catalog(_database(database)) as catalog:
            result = catalog.record_analysis_run(
                run_id,
                unit_id=unit_id,
                status=status,
                class_proposal_id=class_proposal_id,
                msdial_version=msdial_version,
                interactive_version=interactive_version,
                parameter_hash=parameter_hash,
                parameter_file=parameter_file,
                mztab_path=mztab_path,
                mztab_sha256=mztab_sha256,
                qa_status=qa_status,
                gate_verdict=gate_verdict,
                gate_exit_code=gate_exit_code,
                output_paths=output_paths,
                started_at=started_at,
                completed_at=completed_at,
                provenance=provenance,
            )
    except (KeyError, ValueError, TypeError) as error:
        return {"recorded": False, "message": str(error).strip("'\"")}
    return {"recorded": True, **result}


def _publication_status(unit: dict[str, Any]) -> str:
    if unit.get("publications"):
        return "recorded"
    warnings = " ".join(str(item) for item in unit.get("warnings", [])).casefold()
    if any(token in warnings for token in ("metadata detail was unavailable", "metadata unavailable", "lookup failed")):
        return "not_retrieved"
    return "none_recorded"


def _compact_sample_metadata(
    samples: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if not samples:
        return [], {}
    common_keys = set(samples[0].get("attributes", {}))
    for sample in samples[1:]:
        common_keys &= set(sample.get("attributes", {}))
    constants = {
        key: samples[0]["attributes"][key]
        for key in common_keys
        if all(
            sample.get("attributes", {}).get(key) == samples[0]["attributes"][key]
            for sample in samples
        )
    }
    compact = [
        {
            "sample_id": sample["sample_id"],
            "raw_file": sample.get("raw_file", ""),
            "related_files": list(sample.get("related_files", [])),
            "attributes": {
                key: value
                for key, value in sample.get("attributes", {}).items()
                if key not in constants
            },
        }
        for sample in samples
    ]
    return compact, constants


def main() -> None:
    if mcp is None:
        raise RuntimeError(
            'The MCP SDK is required. Install this package with: python -m pip install -e ".[mcp]"'
        )
    mcp.run()


if __name__ == "__main__":
    main()
