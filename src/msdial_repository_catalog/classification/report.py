"""classify-report: the new classification of every unit beside its stored legacy columns.

STRICTLY READ-ONLY. The database is opened through an sqlite URI with mode=ro and query_only on;
the Catalog class (whose initialize() migrates and writes) is never constructed, the campaign lock
is never read or taken, and no row is written. The report goes to files under the output directory.

What it writes:

- units.jsonl: one line per unit -- identity, the stored legacy columns, the new classification of
  every field with its value, deciding level, state, candidates, conflicts and evidence, the notes
  its extractor left, its dependent records, and its pool membership before and after;
- units.tsv: the same, flat, without the evidence;
- pool_changes.tsv: the units that would enter or leave a pool, with the fields that moved them;
- summary.json: per repository and field, how stored values map to new ones, the states and
  deciding levels, the pool changes (all units and high-resolution instruments), and notes.

The pools are those of the campaign planner (code-campaign scripts/campaign/plan.py, _POOL_WHERE):

- declared: separation LC-MS; acquisition DDA, DIA, AIF or SWATH; untargeted not false; ion mode
  Positive, Negative or Both;
- acquisition_unknown: the same with acquisition Unknown, read later from the raw headers.

A new classification enters a pool only where the fields the pool reads are not contested (design
section 3, principle 3: a contested unit is not planned automatically). The audit of 2026-12-03
counted its pool without the ion-mode rule and with plain Unknown acquisition; the summary also
gives that "audit-comparable" pool so the two can be set side by side.
"""

from __future__ import annotations

import csv
import gzip
import json
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from .engine import FIELDS, classify, is_high_resolution
from .evidence import RULE_VERSION, Resolution
from .extractors import WORKBENCH_ACQUISITION_NOTE, UnitInput, extract
from .vocabulary import HIGH_RESOLUTION_CLASSES, instrument_class

REPORT_SCHEMA = "msdial-catalog-classify-report.v1"
POOL_ACQUISITION = ("DDA", "DIA", "AIF", "SWATH")
POOL_ION_MODES = ("Positive", "Negative", "Both")
NEW_POOL_ION_MODES = (*POOL_ION_MODES, "Switching")
POOL_FIELDS = ("separation", "acquisition_mode", "ion_mode", "untargeted")
LEGACY_COLUMNS = (
    "separation", "chromatography", "ion_mode", "acquisition_mode", "ion_mobility", "instrument",
    "target_omics", "untargeted",
)


def open_read_only(path: str | Path) -> sqlite3.Connection:
    """Open a Catalog database strictly read-only (sqlite URI mode=ro, query_only on)."""
    resolved = Path(path).resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"No database at {resolved}")
    connection = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    return connection


# ---------------------------------------------------------------------------------------------
# Pools.

def legacy_untargeted(value: Any) -> str:
    if value is None:
        return "unknown"
    return "false" if int(value) == 0 else "true"


def legacy_pool(unit: Mapping[str, Any]) -> str | None:
    """The planner's SQL pools, applied to the stored columns."""
    if unit["separation"] != "LC-MS" or unit["ion_mode"] not in POOL_ION_MODES:
        return None
    if unit["untargeted"] is not None and int(unit["untargeted"]) == 0:
        return None
    if unit["acquisition_mode"] in POOL_ACQUISITION:
        return "declared"
    if unit["acquisition_mode"] == "Unknown":
        return "acquisition_unknown"
    return None


def new_pool(classification: Mapping[str, Resolution], dispositions=()) -> tuple[str | None, list[str]]:
    """The same pools on the new classification; a contested pool field keeps a unit out.

    Returns the pool and, when there is none, why.
    """
    separation = classification["separation"]
    acquisition = classification["acquisition_mode"]
    ion_mode = classification["ion_mode"]
    untargeted = classification["untargeted"]
    reasons = []
    for name in POOL_FIELDS:
        if classification[name].state == "contested":
            reasons.append(f"{name} contested")
    if separation.value != "LC-MS":
        reasons.append(f"separation {separation.value}")
    if ion_mode.value not in NEW_POOL_ION_MODES:
        reasons.append(f"ion_mode {ion_mode.value}")
    study_only_targeted = (untargeted.value == 'false' and untargeted.level in {'study_text', 'study_structured'}
                           and is_high_resolution(classification))
    if untargeted.value == "false" and not study_only_targeted:
        reasons.append("untargeted false")
    for item in dispositions:
        if item['scope'] in {'execution', 'review'}:
            reasons.append('disposition ' + item['code'])
    if acquisition.value not in POOL_ACQUISITION and not (acquisition.value == "Unknown" and acquisition.state == "unknown"):
        reasons.append(f"acquisition_mode {acquisition.value}")
    if reasons:
        return None, reasons
    if study_only_targeted:
        return 'header_pending_low_priority', []
    return ("declared" if acquisition.value in POOL_ACQUISITION else "acquisition_unknown"), []


def audit_comparable_pool_legacy(unit: Mapping[str, Any]) -> bool:
    """The audit's pool on stored columns: LC-MS, acquisition DDA/DIA/AIF/SWATH/Unknown, untargeted
    not false, ion mode not read."""
    return (
        unit["separation"] == "LC-MS"
        and unit["acquisition_mode"] in (*POOL_ACQUISITION, "Unknown")
        and not (unit["untargeted"] is not None and int(unit["untargeted"]) == 0)
    )


def audit_comparable_pool_new(classification: Mapping[str, Resolution]) -> bool:
    separation = classification["separation"]
    acquisition = classification["acquisition_mode"]
    untargeted = classification["untargeted"]
    return (
        separation.state == "decided" and separation.value == "LC-MS"
        and acquisition.state != "contested" and acquisition.value in (*POOL_ACQUISITION, "Unknown")
        and untargeted.state != "contested" and untargeted.value != "false"
    )


# ---------------------------------------------------------------------------------------------
# Reading.

def _payload(connection: sqlite3.Connection, study_id: str) -> dict[str, Any]:
    row = connection.execute(
        """
        SELECT b.encoding, b.payload, ss.source_payload_json AS snapshot_json, s.source_payload_json AS study_json
        FROM study s
        LEFT JOIN source_snapshot ss ON ss.snapshot_id = s.current_snapshot_id
        LEFT JOIN source_blob b ON b.source_hash = ss.source_blob_hash
        WHERE s.study_id = ?
        """,
        (study_id,),
    ).fetchone()
    if row is None:
        return {}
    if row["payload"] is not None:
        if row["encoding"] != "gzip-json-v1":
            raise RuntimeError(f"Unsupported source blob encoding: {row['encoding']}")
        return json.loads(gzip.decompress(row["payload"]).decode("utf-8"))
    for key in ("snapshot_json", "study_json"):
        text = str(row[key] or "").strip()
        if text and text != "{}":
            return json.loads(text)
    return {}


def _grouped(connection: sqlite3.Connection, sql: str) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in connection.execute(sql):
        grouped[str(row["unit_id"])].append(dict(row))
    return grouped


def _counts(connection: sqlite3.Connection, table: str) -> Counter[str]:
    return Counter({str(row[0]): int(row[1]) for row in connection.execute(
        f"SELECT unit_id, COUNT(*) FROM {table} GROUP BY unit_id"
    )})


def classify_unit(
    repository: str,
    payload: Mapping[str, Any],
    stored: Mapping[str, Any],
    files: Iterable[Mapping[str, Any]] = (),
    *,
    payload_unit: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Resolution], UnitInput, bool]:
    """Classify one stored unit from its study's stored payload. Returns the classification, the
    extractor's input and whether the payload held the unit's own record."""
    subrecord = str(stored.get("source_subrecord_id") or "")
    payload_unit = payload_unit if payload_unit is not None else next(
        (item for item in payload.get("analysis_units") or []
         if isinstance(item, dict) and str(item.get("source_subrecord_id") or "") == subrecord),
        None,
    )
    found = payload_unit is not None
    unit_record = dict(payload_unit or {"source_subrecord_id": subrecord})
    study = {"title": stored.get("title") or "", "description": stored.get("description") or ""}
    unit_input = extract(repository, payload, unit_record, study)
    view = {
        "instrument": stored.get("instrument") or "",
        "samples": [{"attributes": row} for row in unit_input.rows],
        "files": [
            {"path": item.get("path") or item.get("name") or "", "role": item.get("role") or "raw",
             "size_bytes": item.get("size_bytes") or 0}
            for item in files
        ],
        "title": study["title"],
        "description": study["description"],
        "warnings": list(unit_record.get("warnings") or []),
        "ion_mobility": stored.get("ion_mobility") or "Unknown",
    }
    return classify(unit_input.evidence.items(), ion_mobility_view=view), unit_input, found


def _expanded_units(stored_units, original_payload, rebuilt_payload, repository):
    from ..models import stable_id
    from ..offline_reparse import matching_units

    originals = original_payload.get("analysis_units") or []
    rebuilt = rebuilt_payload.get("analysis_units") or []
    for stored in stored_units:
        original = next((u for u in originals if u.get("source_subrecord_id") == stored["source_subrecord_id"]), None)
        matches = matching_units(original, rebuilt, repository) if original else []
        if not matches:
            # Keep the old unit's own evidence when a source is unavailable, not only its study text.
            yield dict(stored), original
            continue
        for unit in matches:
            projected = dict(stored)
            if len(matches) > 1 or unit["source_subrecord_id"] != stored["source_subrecord_id"]:
                projected["unit_id"] = stable_id("report-subunit", stored["unit_id"], unit["source_subrecord_id"])
            projected["source_subrecord_id"] = unit["source_subrecord_id"]
            projected["legacy_parent_unit_id"] = stored["unit_id"]
            projected["label"] = unit.get("label", stored["label"])
            yield projected, unit


def _legacy_value(field: str, stored: Mapping[str, Any]) -> str:
    if field == "untargeted":
        return legacy_untargeted(stored["untargeted"])
    if field == "instrument_class":
        return instrument_class(stored["instrument"]) or "Unknown"
    if field == "fragmentation":
        return "(none stored)"
    return str(stored[field] if stored[field] is not None else "")


def _same(field: str, legacy: str, new: str) -> bool:
    if field == "instrument":
        return "".join(ch for ch in legacy.casefold() if ch.isalnum()) == "".join(ch for ch in new.casefold() if ch.isalnum())
    return legacy == new


def build_report(
    database: str | Path,
    output_directory: str | Path,
    *,
    repositories: Iterable[str] | None = None,
    limit: int | None = None,
    progress: Any = None,
    source_store: str | Path | None = None,
    header_store: str | Path | None = None,
    member_store: str | Path | None = None,
) -> dict[str, Any]:
    """Classify every unit of a Catalog database read-only and write the report files."""
    started = datetime.now(timezone.utc)
    from ..stored_sources import SourceStore

    sources = SourceStore(source_store) if source_store is not None else None
    from ..raw_headers import HeaderStore
    headers = HeaderStore(header_store) if header_store is not None else None
    from ..file_members import MemberStore, scope_names
    members = MemberStore(member_store) if member_store is not None else None
    membership_changes=[]
    download_objects={name:{} for name in ('declared','role_filtered','raw_preferred_declared_pairs')}
    output = Path(output_directory)
    output.mkdir(parents=True, exist_ok=True)
    connection = open_read_only(database)
    try:
        schema = connection.execute("SELECT MAX(version) FROM schema_info").fetchone()[0]
        selected = sorted(set(repositories or ()))
        where = ""
        parameters: list[Any] = []
        if selected:
            where = "WHERE s.repository IN (" + ", ".join("?" for _ in selected) + ")"
            parameters = list(selected)
        studies = [dict(row) for row in connection.execute(
            f"SELECT s.study_id, s.repository, s.accession, s.title, s.description FROM study s {where} "
            "ORDER BY s.repository, s.accession", parameters,
        )]
        if limit:
            studies = studies[:limit]
        units_by_study: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in connection.execute("SELECT * FROM analysis_unit ORDER BY study_id, source_subrecord_id"):
            units_by_study[str(row["study_id"])].append(dict(row))
        files = _grouped(connection, "SELECT unit_id, path, role, size_bytes, download_url FROM raw_file")
        proposals = _counts(connection, "class_proposal")
        runs = _counts(connection, "analysis_run")

        summary = _Summary()
        with (output / "units.jsonl").open("w", encoding="utf-8", newline="\n") as jsonl, \
                (output / "units.tsv").open("w", encoding="utf-8", newline="") as tsv_handle, \
                (output / "pool_changes.tsv").open("w", encoding="utf-8", newline="") as pool_handle:
            tsv = csv.writer(tsv_handle, delimiter="\t", lineterminator="\n")
            tsv.writerow(_tsv_header())
            pool_tsv = csv.writer(pool_handle, delimiter="\t", lineterminator="\n")
            pool_tsv.writerow([
                "change", "repository", "accession", "unit_id", "source_subrecord_id", "legacy_pool", "new_pool",
                "high_resolution", "instrument", "instrument_class", "bytes", "class_proposals", "analysis_runs",
                "moved_by", "new_out_reasons",
                *[f"{name}_{part}" for name in POOL_FIELDS for part in ("legacy", "new", "state", "level")],
                "legacy_parent_unit_id",
            ])
            for index, study in enumerate(studies, start=1):
                if progress and index % 250 == 0:
                    progress(f"{index}/{len(studies)} studies")
                try:
                    payload = _payload(connection, study["study_id"])
                    original_payload = payload
                    if sources is not None:
                        payload = sources.overlay(payload)
                        from ..adapters import native_adapter

                        rebuilt = native_adapter(study["repository"]).reparse_units(payload)
                        if rebuilt is not None:
                            payload = {**payload, "analysis_units": rebuilt}
                    payload_error = ""
                except Exception as error:  # A corrupt blob is reported, not fatal.
                    payload, original_payload, payload_error = {}, {}, f"{type(error).__name__}: {error}"
                stored_units = units_by_study.get(study["study_id"], [])
                expanded = (_expanded_units(stored_units, original_payload, payload, study["repository"])
                            if sources is not None else ((dict(s), None) for s in stored_units))
                for stored, payload_unit in expanded:
                    stored = {**stored, "repository": study["repository"], "accession": study["accession"],
                              "title": study["title"], "description": study["description"]}
                    parent_id = stored.get("legacy_parent_unit_id", stored["unit_id"])
                    unit_files = files.get(parent_id, [])
                    classification, unit_input, found = classify_unit(study["repository"], payload, stored, unit_files,
                                                                     payload_unit=payload_unit)
                    header_info = {}
                    if headers is not None:
                        header_evidence, header_info = headers.project(study['repository'], study['accession'],
                            payload_unit or stored, unit_ids=[parent_id], all_units=payload.get('analysis_units') or [])
                        classification = classify(unit_input.evidence.items() + header_evidence,
                            ion_mobility_view={'instrument': stored.get('instrument') or '',
                                'samples': [{'attributes': r} for r in unit_input.rows], 'files': unit_files})
                    notes = list(unit_input.notes)
                    if payload_error:
                        notes.append(f"the stored payload could not be read: {payload_error}")
                    elif not found:
                        notes.append(
                            "the stored payload holds no unit record with this source_subrecord_id; only "
                            "study-level evidence was read"
                        )
                    record = _record(stored, classification, unit_input, notes, unit_files,
                                     proposals[parent_id], runs[parent_id])
                    if headers is not None:
                        record['raw_header'] = header_info
                        pool, reasons = new_pool(classification, [*record['review_dispositions'],
                                                                 *(header_info.get('dispositions') or [])])
                        record['pool'].update(new=pool, new_out_reasons=reasons)
                    if members is not None and payload_unit is not None:
                        profile=members.describe_unit(study['repository'],study['accession'],payload_unit)
                        legacy_unit=next((u for u in stored_units if u['unit_id']==parent_id),stored)
                        old_units=[u for u in original_payload.get('analysis_units') or []
                                   if u.get('source_subrecord_id')==legacy_unit['source_subrecord_id']]
                        old_files={(str(f.get('name') or f.get('path') or ''),str(f.get('role') or 'raw'))
                                   for u in old_units for f in u.get('files') or []}
                        new_files={(str(f.get('name') or f.get('path') or ''),str(f.get('role') or 'raw'))
                                   for f in profile['files']}
                        old_scope=set().union(*(scope_names(u) for u in old_units))
                        info={'old_files':sorted(old_files),'new_files':sorted(new_files),
                              'changed':old_files!=new_files or bool(header_info.get('class_decision_required')),
                              'class_decision_required':old_scope!=scope_names(payload_unit) or bool(header_info.get('class_decision_required')),
                              'observed_member_scope':header_info.get('selected_members') or [],
                              **profile}
                        record['membership']=info
                        pool,reasons=new_pool(classification,[*record['review_dispositions'],
                                                             *(header_info.get('dispositions') or []),
                                                             *(profile.get('file_dispositions') or [])])
                        record['pool'].update(new=pool,new_out_reasons=reasons)
                        for category,objects in profile['download'].items():
                            if category in download_objects:
                                for url,size in objects.items():
                                    key=study['repository']+'|'+study['accession']+'|'+url
                                    download_objects[category][key]=max(download_objects[category].get(key,0),size)
                        if info['changed']:
                            membership_changes.append({'repository':study['repository'],'accession':study['accession'],
                                'unit_id':record['unit_id'],'legacy_parent_unit_id':parent_id,
                                'class_decision_required':info['class_decision_required'],
                                'old_files':json.dumps(info['old_files'],ensure_ascii=False),
                                'new_files':json.dumps(info['new_files'],ensure_ascii=False),
                                'evidence':json.dumps({'declared_files':[{'name':f.get('name'),
                                    'source_field':f.get('source_field'),'rule':f.get('membership_rule'),
                                    'role_evidence':f.get('role_evidence')} for f in profile['files']],
                                    'observed_scope':info['observed_member_scope']},ensure_ascii=False)})
                    jsonl.write(json.dumps(record, ensure_ascii=False, sort_keys=False) + "\n")
                    tsv.writerow(_tsv_row(record))
                    change = _pool_change(record)
                    if change:
                        pool_tsv.writerow(_pool_row(change, record))
                    summary.add(record, classification, unit_files)
        result = summary.result()
        if members is not None:
            fields=['repository','accession','unit_id','legacy_parent_unit_id','class_decision_required','old_files','new_files','evidence']
            with (output/'membership_changes.tsv').open('w',encoding='utf-8',newline='') as handle:
                writer=csv.DictWriter(handle,fields,delimiter='\t',lineterminator='\n')
                writer.writeheader()
                writer.writerows(membership_changes)
            result['file_membership']={'changed_rows':len(membership_changes),
                'class_decision_required':sum(r['class_decision_required'] for r in membership_changes),
                'download_scenarios':{category:{'unique_objects':len(objects),'known_bytes':sum(objects.values()),
                                     'unknown_size_objects':sum(size==0 for size in objects.values())}
                                      for category,objects in download_objects.items()},
                'note':'Estimates, not downloads. Role-filtered keeps all eligible encodings; raw-preferred uses only repository-declared assay-row pairs. Same-stem candidates do not claim savings.'}
        if sources is not None:
            result["workbench_acquisition"]["note"] = (
                "Verified external sources were read where cached; missing sources remain "
                "header-pending. The per-unit notes identify coverage. Sample-factor acquisition "
                "sub-units carry their legacy_parent_unit_id; report IDs are not canonical DB IDs."
            )
        result.update({
            "schema": REPORT_SCHEMA,
            "rule_version": RULE_VERSION,
            "code_version": _code_version(),
            "database": str(Path(database).resolve()),
            "database_schema_version": schema,
            "source_store": str(Path(source_store).resolve()) if source_store is not None else None,
            "header_store": str(Path(header_store).resolve()) if header_store is not None else None,
            "member_store": str(Path(member_store).resolve()) if member_store is not None else None,
            "opened": "read-only (sqlite URI mode=ro, PRAGMA query_only=ON); no row written, campaign lock not taken",
            "repositories": selected or "all",
            "study_count": len(studies),
            "started_at": started.isoformat(),
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "pool_rules": {
                "declared": "separation LC-MS; acquisition DDA, DIA, AIF or SWATH; untargeted not false; ion mode Positive, Negative or Both",
                "acquisition_unknown": "separation LC-MS; acquisition Unknown; untargeted not false; ion mode Positive, Negative or Both",
                "new_classification": "the same rules, plus Switching polarity (run separately by polarity), and none of separation, acquisition_mode, ion_mode or untargeted contested",
                "study_only_targeted_hr": "study-level targeted assertions on high-resolution units remain header_pending_low_priority, not excluded",
                "raw_header_dispositions": "execution/review dispositions prevent automatic planning; historical campaign outcomes are scoped, not new authorizations",
                "audit_comparable": "separation LC-MS (decided); acquisition DDA, DIA, AIF, SWATH or Unknown (not contested); untargeted not false (not contested); ion mode not read",
                "source": "code-campaign scripts/campaign/plan.py _POOL_WHERE (read only)",
            },
            "files": {name: str(output / name) for name in ("units.jsonl", "units.tsv", "pool_changes.tsv", "summary.json")},
        })
        (output / "summary.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
        return result
    finally:
        connection.close()
        if headers is not None:
            headers.close()
        if members is not None:
            members.close()


def _code_version() -> str:
    from .. import __version__

    return __version__


def _record(
    stored: Mapping[str, Any],
    classification: Mapping[str, Resolution],
    unit_input: UnitInput,
    notes: list[str],
    files: list[Mapping[str, Any]],
    proposals: int,
    runs: int,
) -> dict[str, Any]:
    legacy = {name: stored[name] for name in LEGACY_COLUMNS}
    legacy_pool_name = legacy_pool(stored)
    review_dispositions = ([{'code':'untargeted_unresolved','scope':'review'}]
                           if stored['untargeted'] == 0 and classification['untargeted'].state == 'unknown' else [])
    new_pool_name, out_reasons = new_pool(classification, review_dispositions)
    return {
        "unit_id": stored["unit_id"],
        "legacy_parent_unit_id": stored.get("legacy_parent_unit_id", stored["unit_id"]),
        "repository": stored["repository"],
        "accession": stored["accession"],
        "source_subrecord_id": stored["source_subrecord_id"],
        "label": stored["label"],
        "legacy": legacy,
        "classification": {name: classification[name].as_dict() for name in FIELDS},
        "review_dispositions": review_dispositions,
        "chromatographs": sorted(set(unit_input.chromatographs)),
        "notes": notes,
        "high_resolution": is_high_resolution(classification),
        "bytes": sum(int(item.get("size_bytes") or 0) for item in files),
        "file_count": len(files),
        "dependents": {"class_proposals": proposals, "analysis_runs": runs},
        "pool": {
            "legacy": legacy_pool_name,
            "new": new_pool_name,
            "new_out_reasons": out_reasons,
            "audit_comparable_legacy": audit_comparable_pool_legacy(stored),
            "audit_comparable_new": audit_comparable_pool_new(classification),
            "legacy_high_resolution": (instrument_class(stored["instrument"]) in HIGH_RESOLUTION_CLASSES),
        },
    }


def _tsv_header() -> list[str]:
    columns = ["repository", "accession", "unit_id", "source_subrecord_id"]
    for name in FIELDS:
        columns += [f"{name}_legacy", f"{name}_new", f"{name}_state", f"{name}_level"]
    return columns + ["legacy_pool", "new_pool", "high_resolution", "bytes", "class_proposals", "analysis_runs", "legacy_parent_unit_id"]


def _legacy_for(field: str, record: Mapping[str, Any]) -> str:
    return _legacy_value(field, {**record["legacy"], "instrument": record["legacy"]["instrument"]}) \
        if field in ("untargeted", "instrument_class", "fragmentation") else str(record["legacy"].get(field) or "")


def _tsv_row(record: Mapping[str, Any]) -> list[Any]:
    row: list[Any] = [record["repository"], record["accession"], record["unit_id"], record["source_subrecord_id"]]
    for name in FIELDS:
        item = record["classification"][name]
        row += [_legacy_for(name, record), item["value"], item["state"], item["level"] or ""]
    return row + [
        record["pool"]["legacy"] or "", record["pool"]["new"] or "", int(record["high_resolution"]),
        record["bytes"], record["dependents"]["class_proposals"], record["dependents"]["analysis_runs"],
        record["legacy_parent_unit_id"],
    ]


def _pool_change(record: Mapping[str, Any]) -> str:
    legacy, new = record["pool"]["legacy"], record["pool"]["new"]
    if legacy == new:
        return ""
    if legacy is None:
        return "enters"
    if new is None:
        return "leaves"
    return "moves"


def _moved_by(record: Mapping[str, Any]) -> list[str]:
    moved = []
    for name in POOL_FIELDS:
        item = record["classification"][name]
        legacy = _legacy_for(name, record)
        if item["state"] == "contested" or item["value"] != legacy:
            moved.append(name)
    return moved


def _pool_row(change: str, record: Mapping[str, Any]) -> list[Any]:
    classification = record["classification"]
    row = [
        change, record["repository"], record["accession"], record["unit_id"], record["source_subrecord_id"],
        record["pool"]["legacy"] or "", record["pool"]["new"] or "", int(record["high_resolution"]),
        classification["instrument"]["value"], classification["instrument_class"]["value"], record["bytes"],
        record["dependents"]["class_proposals"], record["dependents"]["analysis_runs"],
        ",".join(_moved_by(record)), "; ".join(record["pool"]["new_out_reasons"]),
    ]
    for name in POOL_FIELDS:
        item = classification[name]
        row += [_legacy_for(name, record), item["value"], item["state"], item["level"] or ""]
    row.append(record["legacy_parent_unit_id"])
    return row


class _Summary:
    def __init__(self) -> None:
        self.units: Counter[str] = Counter()
        self.legacy_units: dict[str, set[str]] = defaultdict(set)
        self.studies: dict[str, set[str]] = defaultdict(set)
        self.transitions: dict[str, dict[str, Counter[str]]] = defaultdict(lambda: defaultdict(Counter))
        self.states: dict[str, dict[str, Counter[str]]] = defaultdict(lambda: defaultdict(Counter))
        self.levels: dict[str, dict[str, Counter[str]]] = defaultdict(lambda: defaultdict(Counter))
        self.changed: dict[str, Counter[str]] = defaultdict(Counter)
        self.pools: dict[str, dict[str, Any]] = defaultdict(lambda: defaultdict(Counter))
        self.pool_moved_by: dict[str, Counter[str]] = defaultdict(Counter)
        self.pool_out_reasons: dict[str, Counter[str]] = defaultdict(Counter)
        self.missing_unit_record: Counter[str] = Counter()
        self.causes: dict[str, Counter[str]] = defaultdict(Counter)
        self.defects: dict[str, Counter[str]] = defaultdict(Counter)
        self.workbench_acquisition: Counter[str] = Counter()
        self.objects: dict[str, dict[str, int]] = defaultdict(dict)

    def add(self, record: Mapping[str, Any], classification: Mapping[str, Resolution],
            files: Iterable[Mapping[str, Any]] = ()) -> None:
        objects = {str(item.get("download_url") or item.get("path") or ""): int(item.get("size_bytes") or 0)
                   for item in files}
        repository = record["repository"]
        self.units[repository] += 1
        self.legacy_units[repository].add(record["legacy_parent_unit_id"])
        self.studies[repository].add(record["accession"])
        for name in FIELDS:
            item = record["classification"][name]
            legacy = _legacy_for(name, record)
            self.transitions[repository][name][f"{legacy} -> {item['value']}" + (
                f" [{item['state']}]" if item["state"] != "decided" else "")] += 1
            self.states[repository][name][item["state"]] += 1
            self.levels[repository][name][item["level"] or "none"] += 1
            if item["state"] == "contested" or not _same(name, legacy, item["value"]):
                self.changed[repository][name] += 1
        for note in record["notes"]:
            if note.startswith("the stored payload holds no unit"):
                self.missing_unit_record[repository] += 1
        change = _pool_change(record)
        pools = self.pools[repository]
        pools["legacy"][record["pool"]["legacy"] or "none"] += 1
        pools["new"][record["pool"]["new"] or "none"] += 1
        hr = "high_resolution" if record["high_resolution"] else "other_or_unknown_instrument"
        if change:
            key = f"{change}"
            pools[key]["units"] += 1
            pools[key][hr] += 1
            pools[key]["bytes"] += record["bytes"]
            pools[key]["with_class_proposals"] += int(record["dependents"]["class_proposals"] > 0)
            pools[key]["with_analysis_runs"] += int(record["dependents"]["analysis_runs"] > 0)
            pools[key][f"instrument_class {record['classification']['instrument_class']['value'] or 'Unknown'}"] += 1
            self.objects[f"{repository}|{key}"].update(objects)
            pools.setdefault(f"{key}_studies", set()).add(record["accession"])
            for moved in _moved_by(record):
                self.pool_moved_by[f"{repository}|{change}"][moved] += 1
            self.causes[f"{repository}|{change}|{hr}"][_cause(record)] += 1
            for reason in record["pool"]["new_out_reasons"]:
                self.pool_out_reasons[repository][reason] += 1
        self._defects(record)
        legacy_ac, new_ac = record["pool"]["audit_comparable_legacy"], record["pool"]["audit_comparable_new"]
        if legacy_ac != new_ac:
            key = "audit_comparable_enters" if new_ac else "audit_comparable_leaves"
            pools[key]["units"] += 1
            pools[key][hr] += 1
            pools[key]["bytes"] += record["bytes"]
            pools.setdefault(f"{key}_studies", set()).add(record["accession"])
            pools[key][f"instrument_class {record['classification']['instrument_class']['value'] or 'Unknown'}"] += 1
            self.objects[f"{repository}|{key}"].update(objects)
            self.causes[f"{repository}|{key}|{hr}"][_cause(record)] += 1
            if new_ac and record["high_resolution"]:
                pools.setdefault("audit_comparable_enters_high_resolution_studies", set()).add(record["accession"])

    def _defects(self, record: Mapping[str, Any]) -> None:
        """Tallies for the audit's defect classes (design section 2.2), on the new classification."""
        repository = record["repository"]
        legacy = record["legacy"]
        new = {name: record["classification"][name] for name in FIELDS}
        tally = self.defects[repository]
        if legacy["separation"] == "GC-MS" and new["separation"]["value"] == "LC-MS":
            tally["D1 separation GC-MS -> LC-MS"] += 1
        if legacy["acquisition_mode"] in ("MRM", "SRM", "SIM") and record["high_resolution"]                 and new["acquisition_mode"]["value"] not in ("MRM", "SRM", "SIM"):
            tally["D2 targeted acquisition on a high-resolution instrument no longer targeted"] += 1
        if repository == "metabolomics_workbench" and legacy["acquisition_mode"] in POOL_ACQUISITION:
            tally[f"D3 Workbench {legacy['acquisition_mode']} -> {new['acquisition_mode']['value']}"
                  f" ({new['acquisition_mode']['state']})"] += 1
        if legacy["ion_mode"] == "Both" and new["ion_mode"]["value"] != "Both":
            tally[f"D4 ion_mode Both -> {new['ion_mode']['value']} ({new['ion_mode']['state']})"] += 1
        if legacy["target_omics"] != new["target_omics"]["value"]:
            tally[f"D5 target_omics {legacy['target_omics']} -> {new['target_omics']['value']}"] += 1
        if repository == "metabobank" and not _same("instrument", str(legacy["instrument"] or ""), new["instrument"]["value"]):
            tally[f"D6 MetaboBank instrument changed ({new['instrument']['state']})"] += 1
        legacy_untargeted_value = legacy_untargeted(legacy["untargeted"])
        if legacy_untargeted_value != new["untargeted"]["value"]:
            tally[f"D7 untargeted {legacy_untargeted_value} -> {new['untargeted']['value']}"
                  f" ({new['untargeted']['state']})"] += 1
        if new["separation"]["value"] in ("CE-MS", "IC-MS", "SFC-MS", "NMR", "MALDI/imaging")                 and legacy["separation"] != new["separation"]["value"]:
            tally[f"D8 separation {legacy['separation']} -> {new['separation']['value']}"] += 1
        if legacy["chromatography"] not in ("Reversed phase", "HILIC", "Normal phase", "Unknown"):
            tally["D8 off-vocabulary stored chromatography mapped"] += 1
        if new["chromatography"]["state"] == "contested":
            pair = "+".join(sorted(str(item["value"]) for item in new["chromatography"].get("candidates", [])))
            tally[f"D9 chromatography contested ({pair})"] += 1
        if repository == "metabolomics_workbench":
            acquisition = new["acquisition_mode"]
            self.workbench_acquisition[f"{acquisition['value']} | {acquisition['state']} | {acquisition['level'] or 'no level'}"] += 1

    def result(self) -> dict[str, Any]:
        def plain(value: Any) -> Any:
            if isinstance(value, set):
                return len(value)
            if isinstance(value, Counter):
                return dict(value.most_common())
            if isinstance(value, dict):
                return {key: plain(item) for key, item in value.items()}
            return value

        totals: dict[str, Any] = {"units": sum(self.units.values()),
                                  "studies": sum(len(item) for item in self.studies.values())}
        return {
            "totals": totals,
            "units": dict(self.units),
            "legacy_unit_count": {key: len(value) for key, value in self.legacy_units.items()},
            "studies": {key: len(value) for key, value in self.studies.items()},
            "changed_units_per_field": plain(self.changed),
            "states": plain(self.states),
            "deciding_levels": plain(self.levels),
            "transitions": {repo: {name: dict(counter.most_common(40)) for name, counter in fields.items()}
                            for repo, fields in self.transitions.items()},
            "pools": plain(self.pools),
            "pool_change_distinct_bytes": {
                key: {"objects": len(value), "bytes": sum(value.values())} for key, value in sorted(self.objects.items())
            },
            "bytes_note": (
                "pools[...].bytes sums each unit's raw_file sizes (a study's shared archive counts once per unit); "
                "pool_change_distinct_bytes counts each download object once per repository and change"
            ),
            "pool_changes_moved_by": plain(self.pool_moved_by),
            "new_pool_out_reasons": {repo: dict(counter.most_common(30)) for repo, counter in self.pool_out_reasons.items()},
            "units_whose_payload_lacks_their_record": dict(self.missing_unit_record),
            "pool_change_causes": {key: dict(counter.most_common(25)) for key, counter in sorted(self.causes.items())},
            "defect_classes": {repo: dict(sorted(counter.items())) for repo, counter in self.defects.items()},
            "workbench_acquisition": {
                "note": WORKBENCH_ACQUISITION_NOTE,
                "value | state | deciding level": dict(self.workbench_acquisition.most_common()),
            },
        }


def _cause(record: Mapping[str, Any]) -> str:
    """The pool fields that moved a unit, as "field legacy->new" (a contested field marked *)."""
    parts = []
    for name in POOL_FIELDS:
        item = record["classification"][name]
        legacy = _legacy_for(name, record)
        if item["state"] == "contested":
            parts.append(f"{name} {legacy}->contested")
        elif item["value"] != legacy:
            parts.append(f"{name} {legacy}->{item['value']}")
    return "; ".join(parts) or "(no pool field changed)"
