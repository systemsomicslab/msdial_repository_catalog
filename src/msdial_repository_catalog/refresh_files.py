"""Update the file rows of named Metabolomics Workbench studies from their download pages, and nothing else.

WHY THIS EXISTS. A crawl is the only other way to change a study's files, and it rewrites the whole
study: a unit whose technical fields read differently today comes back under a new unit_id, and the
upsert cascade deletes the old one with its Class proposals and run records (storage.py). An archive
the crawler overlooked, or one deposited later, does not need any of that. A file is no part of a
unit_id, so its row can be written while the unit stays what it is. A local re-parse (reparse.py)
cannot do it either: the download page is not stored.

WHAT IT WRITES. For each named study, one request reads the download page, and the archives on it are
assigned to the stored units as a crawl assigns them. Where a unit's rows differ, its raw_file rows are
rewritten. Its warnings about the page are written anew, and review_status becomes needs_review if the
archives can only be shared or if one on the page goes to no unit. The files are written into the
stored source payload as well, as a new snapshot, because a re-parse rebuilds raw_file from that
payload and would otherwise undo the refresh. Unit ids and technical fields, samples, Class proposals
and run records are not written.

WHAT IT DOES NOT LOSE. A row the page no longer lists is kept and reported (kept_not_on_page); a page
that lists no archive changes nothing. A row whose archive is still on the page but would now go to no
unit is kept and reported (kept_of_no_unit); a crawl drops it. A checksum the page no longer states is
kept unless the page states another size than it was declared with (kept_checksum): an archive of
another size is another file, and the old checksum does not describe it. A row is removed from a unit
only when another unit is given its archive, such as one named for that unit's polarity.
"""

from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime, timezone
from typing import Any, Callable

from .adapters.workbench import MetabolomicsWorkbenchAdapter
from .campaign_lock import CampaignLockedError, refuse_while_campaign_locked
from .models import stable_id
from .normalize import _file_from_payload, project_to_study
from .schema import SCHEMA_VERSION
from .storage import Catalog, _json

_FIELDS = ("path", "role", "size_bytes", "checksum", "download_url", "sample_id")


def refresh_files(
    catalog: Catalog,
    accessions: list[str],
    *,
    apply: bool = False,
    adapter: MetabolomicsWorkbenchAdapter | None = None,
    pause_seconds: float = 1.0,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Report, and with `apply` write, the file-row changes of the named studies.

    Refuses while a campaign lock exists, dry run included, before it contacts the repository. Each
    study is one transaction, which reads the lock again under the write lock as ingest_study does; a
    campaign that takes the lock in between stops the refresh, and `stopped` says so beside the
    studies already written. A study that cannot be refreshed is reported as failed and left alone.
    """
    refuse_while_campaign_locked(catalog.path, "a files-only refresh")
    version = catalog.connection.execute("SELECT version FROM schema_info").fetchone()
    if version is None or int(version[0]) != SCHEMA_VERSION:
        raise RuntimeError(f"A files-only refresh writes schema {SCHEMA_VERSION} catalogs only.")
    adapter = adapter or MetabolomicsWorkbenchAdapter()
    if not apply:
        catalog.connection.execute("PRAGMA query_only = ON")
    studies: list[dict[str, Any]] = []
    stopped = ""
    try:
        for index, accession in enumerate(dict.fromkeys(item.strip().upper() for item in accessions)):
            if progress:
                progress(accession)
            try:
                _study_row(catalog, adapter.name, accession)  # An unknown accession costs no request.
                if index and pause_seconds:
                    time.sleep(pause_seconds)
                archives, unrecognised = adapter.list_archives(accession)
                if apply:
                    with catalog.connection:
                        catalog.connection.execute("BEGIN IMMEDIATE")
                        refuse_while_campaign_locked(catalog.path, f"the file refresh of {accession}")
                        study = _refresh_study(
                            catalog, adapter, accession, archives, unrecognised, write=True
                        )
                else:
                    study = _refresh_study(catalog, adapter, accession, archives, unrecognised, write=False)
            except CampaignLockedError as error:
                stopped = str(error)
                break
            except Exception as error:  # One unreadable study must not stop the others.
                study = {"accession": accession, "status": "failed", "error": str(error), "units": []}
            studies.append(study)
    finally:
        catalog.connection.execute("PRAGMA query_only = OFF")
    return {
        "database": str(catalog.path),
        "applied": apply,
        "stopped": stopped,
        **{
            status: sum(1 for study in studies if study["status"] == status)
            for status in ("changed", "unchanged", "no_archive_on_page", "failed")
        },
        "studies": studies,
    }


def _refresh_study(
    catalog: Catalog,
    adapter: MetabolomicsWorkbenchAdapter,
    accession: str,
    archives: list[dict[str, Any]],
    unrecognised: list[str],
    *,
    write: bool,
) -> dict[str, Any]:
    study = _study_row(catalog, adapter.name, accession)
    result: dict[str, Any] = {
        "accession": accession, "status": "unchanged", "archives_on_page": len(archives),
        "archives_of_no_unit": [], "unrecognised_on_page": unrecognised, "units": [],
    }
    if not archives:
        return {**result, "status": "no_archive_on_page"}
    stored = {str(row["unit_id"]): row for row in catalog.connection.execute(
        """
        SELECT u.unit_id, u.source_subrecord_id, u.ion_mode, u.chromatography, u.review_status,
               u.warnings_json,
               (SELECT COUNT(*) FROM class_proposal p WHERE p.unit_id = u.unit_id) AS class_proposals,
               (SELECT COUNT(*) FROM analysis_run a WHERE a.unit_id = u.unit_id) AS analysis_runs
          FROM analysis_unit u WHERE u.study_id = ?
        """,
        (study["study_id"],),
    )}
    payload = catalog._stored_payload(adapter.name, accession)
    units = list(payload.get("analysis_units") or [])
    # The payload names its units by position, the database by unit_id. The ids are derived from the
    # payload, so the two describe the same units exactly when the derived ids are the stored ones.
    unit_ids = [unit.unit_id for unit in project_to_study(payload).analysis_units] if units else []
    if sorted(unit_ids) != sorted(stored):
        raise ValueError(f"The stored source payload of {accession} does not describe its indexed units.")

    on_page = {(item["name"], item["url"]) for item in archives}
    assigned, unassigned = adapter.assign_archives(units, archives)
    result["archives_of_no_unit"] = sorted(item["name"] for item in unassigned)
    changed = False
    for index, (listed, ambiguous) in enumerate(assigned):
        unit_id = unit_ids[index]
        rows = [dict(row) for row in catalog.connection.execute(
            f"SELECT {', '.join(_FIELDS)} FROM raw_file WHERE unit_id = ? ORDER BY rowid", (unit_id,)
        )]
        files, kept = _merge(listed, rows, on_page, unassigned)
        records = [_file_from_payload(item) for item in files]
        before = {(row["path"], row["download_url"]): row for row in rows}
        after = {
            (item.path, item.download_url): {name: getattr(item, name) for name in _FIELDS}
            for item in records
        }
        row = stored[unit_id]
        read = (files, ambiguous, unassigned, unrecognised)
        old_warnings = json.loads(row["warnings_json"])
        warnings = adapter.replace_file_warnings(old_warnings, *read)
        review_status = "needs_review" if ambiguous or unassigned else row["review_status"]
        unit_change: dict[str, Any] = {
            "unit_id": unit_id,
            "source_subrecord_id": row["source_subrecord_id"],
            "ion_mode": row["ion_mode"],
            "chromatography": row["chromatography"],
            "class_proposals": row["class_proposals"],
            "analysis_runs": row["analysis_runs"],
            "files_before": len(rows),
            "files_after": len(records),
            "added": [after[key] for key in after if key not in before],
            "removed": [before[key] for key in before if key not in after],
            "changed": [
                {"path": key[0], **{
                    name: [before[key][name], after[key][name]]
                    for name in _FIELDS if before[key][name] != after[key][name]
                }}
                for key in after if key in before and before[key] != after[key]
            ],
            **kept,
            "warnings_added": [item for item in warnings if item not in old_warnings],
            "warnings_removed": [item for item in old_warnings if item not in warnings],
            "review_status": [row["review_status"], review_status],
        }
        result["units"].append(unit_change)
        rows_differ = bool(unit_change["added"] or unit_change["removed"] or unit_change["changed"])
        if not (
            rows_differ or unit_change["warnings_added"] or unit_change["warnings_removed"]
            or review_status != row["review_status"]
        ):
            continue
        changed = True
        units[index] = {
            **units[index],
            **({"files": files} if rows_differ else {}),
            "warnings": adapter.replace_file_warnings(list(units[index].get("warnings") or []), *read),
            **({"review_status": "needs_review"} if ambiguous or unassigned else {}),
        }
        if write:
            if rows_differ:
                catalog.connection.execute("DELETE FROM raw_file WHERE unit_id = ?", (unit_id,))
                catalog._insert_files(unit_id, records)
            catalog.connection.execute(
                "UPDATE analysis_unit SET warnings_json = ?, review_status = ? WHERE unit_id = ?",
                (_json(warnings), review_status, unit_id),
            )
    if changed:
        result["status"] = "changed"
        if write:
            _store_payload(catalog, study, {**payload, "analysis_units": units})
    return result


def _merge(
    listed: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    on_page: set[tuple[str, str]],
    unassigned: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    """The unit's files: what the page gives it, with what the stored rows know and the page does not."""
    stored = {(row["path"], row["download_url"]): row for row in rows}
    of_no_unit = {(item["name"], item["url"]): item for item in unassigned}
    kept: dict[str, list[str]] = {"kept_checksum": [], "kept_not_on_page": [], "kept_of_no_unit": []}

    def known(item: dict[str, Any], row: dict[str, Any] | None) -> dict[str, Any]:
        """The page's entry, with the size and the checksum it no longer states."""
        if row is None:
            return item
        item = {**item, "size_bytes": item["size_bytes"] or row["size_bytes"]}
        if row["checksum"] and not item["checksum"] and row["size_bytes"] == item["size_bytes"]:
            kept["kept_checksum"].append(item["name"])
            item["checksum"] = row["checksum"]
            item.pop("checksum_status", None)
        return item

    files = [known(item, stored.get((item["name"], item["url"]))) for item in listed]
    for key, row in stored.items():
        if key in of_no_unit:
            files.append(known({**of_no_unit[key], "role": row["role"]}, row))
            kept["kept_of_no_unit"].append(row["path"])
        elif key not in on_page:
            files.append({
                "name": row["path"], "size_bytes": row["size_bytes"], "url": row["download_url"],
                "checksum": row["checksum"], "role": row["role"],
                **({} if row["checksum"] else {"checksum_status": "not_declared"}),
                **({"sample_id": row["sample_id"]} if row["sample_id"] else {}),
            })
            kept["kept_not_on_page"].append(row["path"])
    return files, kept


def _study_row(catalog: Catalog, repository: str, accession: str) -> Any:
    row = catalog.connection.execute(
        "SELECT study_id, parser_version, source_urls_json FROM study "
        "WHERE repository = ? AND accession = ?",
        (repository, accession),
    ).fetchone()
    if row is None:
        raise ValueError(f"{accession} is not in this catalog.")
    return row


def _store_payload(catalog: Catalog, study: Any, payload: dict[str, Any]) -> None:
    """Make `payload` the study's current snapshot. The one it replaces keeps its row and its blob."""
    text = _json(payload)
    source_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()  # as StudyRecord.source_hash
    snapshot_id = stable_id(study["study_id"], source_hash, study["parser_version"])
    catalog._store_source_blob(source_hash, text)
    catalog._store_snapshot(
        snapshot_id, study["study_id"], source_hash, datetime.now(timezone.utc).isoformat(),
        study["parser_version"], study["source_urls_json"],
    )
    catalog.connection.execute(
        "UPDATE study SET source_hash = ?, current_snapshot_id = ?, source_payload_json = '' "
        "WHERE study_id = ?",
        (source_hash, snapshot_id, study["study_id"]),
    )
