"""Inference-independent identities and identity-only migration of a NEW database copy."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Mapping


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def member_set(unit: Mapping[str, Any]) -> list[str]:
    samples = unit.get("sample_metadata") or unit.get("samples") or []
    names = {str(s.get("raw_file") or "").strip().replace("\\", "/") for s in samples}
    if not names - {""}:
        names = {str(f.get("name") or f.get("path") or "").strip().replace("\\", "/")
                 for f in unit.get("files") or [] if f.get("role") not in {"sidecar", "documentation", "results"}}
    return sorted(names - {""})


def identity_input(repository: str, accession: str, unit: Mapping[str, Any], *, parent: bool = False) -> dict[str, Any]:
    key: dict[str, Any] = {"scheme": "repository-unit.v2", "repository": repository, "accession": accession}
    source = str(unit.get("parent_source_subrecord_id") or unit.get("source_subrecord_id") or "").strip()
    if not repository or not accession:
        raise ValueError("Repository and accession are required for identity")
    if repository == "metabolomics_workbench":
        if not source:
            raise ValueError("Workbench analysis ID is required")
        key["analysis_id"] = source.split("#members:", 1)[0]
        if not parent and unit.get("parent_source_subrecord_id") and unit.get("source_subrecord_id") != source:
            key["members"] = member_set(unit)
    elif repository == "metabolights":
        if not source:
            raise ValueError("MetaboLights assay filename is required")
        key["assay_file"] = source.replace("\\", "/")
    elif repository in {"metabobank", "mb_post"}:
        key["members"] = member_set(unit)
    else:
        raise ValueError(f"Unsupported identity repository: {repository}")
    return key


def canonical_unit_id(repository: str, accession: str, unit: Mapping[str, Any], *, parent: bool = False) -> str:
    return hashlib.sha256(canonical_json(identity_input(repository, accession, unit, parent=parent)).encode()).hexdigest()[:20]


IDENTITY_SCHEMA = """
CREATE TABLE unit_alias (
    old_unit_id TEXT PRIMARY KEY,
    canonical_unit_id TEXT NOT NULL REFERENCES analysis_unit(unit_id),
    identity_json TEXT NOT NULL,
    legacy_unit_json TEXT NOT NULL,
    migrated_at TEXT NOT NULL
);
CREATE INDEX idx_unit_alias_canonical ON unit_alias(canonical_unit_id);
CREATE TABLE proposal_alias (
    old_proposal_id TEXT PRIMARY KEY,
    canonical_proposal_id TEXT NOT NULL REFERENCES class_proposal(proposal_id),
    old_class_digest TEXT NOT NULL,
    new_class_digest TEXT NOT NULL,
    original_proposal_json TEXT NOT NULL,
    original_assignments_json TEXT NOT NULL,
    original_member_set_json TEXT NOT NULL,
    authorization_scope TEXT NOT NULL DEFAULT 'original members only; no subunit inheritance',
    migrated_at TEXT NOT NULL
);
CREATE TABLE sample_alias (
    old_sample_pk TEXT PRIMARY KEY,
    canonical_sample_pk TEXT NOT NULL REFERENCES sample(sample_pk),
    original_sample_json TEXT NOT NULL,
    original_attributes_json TEXT NOT NULL,
    original_contexts_json TEXT NOT NULL
);
CREATE TABLE unit_lineage (
    parent_unit_id TEXT NOT NULL REFERENCES analysis_unit(unit_id),
    child_unit_id TEXT NOT NULL REFERENCES analysis_unit(unit_id),
    relationship TEXT NOT NULL,
    PRIMARY KEY(parent_unit_id, child_unit_id)
);
"""


def resolve_unit_id(connection: sqlite3.Connection, identifier: str) -> str:
    row = connection.execute("SELECT canonical_unit_id FROM unit_alias WHERE old_unit_id=?", (identifier,)).fetchone()
    if row:
        return str(row[0])
    if connection.execute("SELECT 1 FROM analysis_unit WHERE unit_id=?", (identifier,)).fetchone():
        return identifier
    raise KeyError(f"Unknown unit identity: {identifier}")


def _unit_record(connection, row):
    unit = dict(row)
    unit["samples"] = [dict(x) for x in connection.execute("SELECT sample_id,raw_file FROM sample WHERE unit_id=?", (row["unit_id"],))]
    if not member_set(unit):
        unit["files"] = [dict(x) for x in connection.execute("SELECT path,role FROM raw_file WHERE unit_id=?", (row["unit_id"],))]
    return unit


def migrate_identity(connection: sqlite3.Connection) -> dict[str, Any]:
    """Rekey a schema-3 COPY. Caller owns the new file and must validate and publish it atomically.

    No authorization JSON, manifest, ledger, workspace, run provenance or assignment is rewritten.
    Proposal digests are changed once, with both forms and the original scope stored alongside.
    Empty-member placeholders remain identities of the empty set, not runnable datasets.
    """
    if connection.execute("PRAGMA query_only").fetchone()[0]:
        raise ValueError("Identity migration requires the writable NEW copy, not its read-only source")
    if connection.in_transaction:
        raise ValueError("Begin migration before any write transaction")
    connection.row_factory = sqlite3.Row
    if connection.execute("SELECT MAX(version) FROM schema_info").fetchone()[0] != 3:
        raise ValueError("Identity migration expects schema 3")
    units = [dict(x) for x in connection.execute(
        "SELECT u.*,s.repository,s.accession FROM analysis_unit u JOIN study s ON s.study_id=u.study_id ORDER BY u.unit_id")]
    original_proposals = {x["proposal_id"]: dict(x) for x in connection.execute("SELECT * FROM class_proposal")}
    aliases = {}
    inputs = {}
    members = {}
    for unit in units:
        record = _unit_record(connection, unit)
        inputs[unit["unit_id"]] = identity_input(unit["repository"], unit["accession"], record)
        members[unit["unit_id"]] = member_set(record)
        aliases[unit["unit_id"]] = canonical_unit_id(unit["repository"], unit["accession"], record)
    now = datetime.now(timezone.utc).isoformat()
    connection.execute("PRAGMA foreign_keys=OFF")
    connection.executescript(IDENTITY_SCHEMA)
    try:
        connection.execute("BEGIN IMMEDIATE")
        for unit in units:
            connection.execute("INSERT INTO unit_alias VALUES(?,?,?,?,?)", (
                unit["unit_id"], aliases[unit["unit_id"]], canonical_json(inputs[unit["unit_id"]]),
                canonical_json(unit), now))
        # Coalescing two legacy keys must not violate sample's (unit,sample,file) uniqueness.
        connection.execute("""CREATE TEMP TABLE sample_rekey AS
            SELECT p.sample_pk AS old_pk,
            MIN(p.sample_pk) OVER (PARTITION BY a.canonical_unit_id,p.sample_id,p.raw_file) AS kept_pk
            FROM sample p JOIN unit_alias a ON a.old_unit_id=p.unit_id""")
        duplicates = list(connection.execute("SELECT old_pk,kept_pk FROM sample_rekey WHERE old_pk<>kept_pk"))
        for duplicate in duplicates:
            old = duplicate["old_pk"]
            original = dict(connection.execute("SELECT * FROM sample WHERE sample_pk=?", (old,)).fetchone())
            attributes = [dict(x) for x in connection.execute("SELECT * FROM sample_attribute WHERE sample_pk=?", (old,))]
            contexts = [dict(x) for x in connection.execute("SELECT * FROM sample_context WHERE sample_pk=?", (old,))]
            connection.execute("INSERT INTO sample_alias VALUES(?,?,?,?,?)", (
                old, duplicate["kept_pk"], canonical_json(original), canonical_json(attributes), canonical_json(contexts)))
            connection.execute("UPDATE sample_attribute SET sample_pk=? WHERE sample_pk=?", (duplicate["kept_pk"], old))
            connection.execute("UPDATE sample_context SET sample_pk=? WHERE sample_pk=?", (duplicate["kept_pk"], old))
            connection.execute("DELETE FROM sample WHERE sample_pk=?", (old,))

        columns = [x[1] for x in connection.execute("PRAGMA table_info(analysis_unit)")]
        connection.execute("DELETE FROM analysis_unit")
        retained = set()
        for unit in units:
            canonical = aliases[unit["unit_id"]]
            if canonical in retained:
                continue
            values = {**unit, "unit_id": canonical, "signature": "identity-v2:" + canonical}
            connection.execute(f"INSERT INTO analysis_unit({','.join(columns)}) VALUES({','.join('?' for _ in columns)})",
                               [values[name] for name in columns])
            retained.add(canonical)
        for table in ("analysis_unit_evidence", "analysis_unit_context", "sample", "raw_file", "class_proposal", "analysis_run"):
            connection.execute(f"UPDATE {table} SET unit_id=(SELECT canonical_unit_id FROM unit_alias WHERE old_unit_id={table}.unit_id)")
        connection.execute("""UPDATE manual_override SET entity_id=(SELECT canonical_unit_id FROM unit_alias
            WHERE old_unit_id=manual_override.entity_id) WHERE entity_id IN (SELECT old_unit_id FROM unit_alias)
            AND LOWER(entity_type) IN ('unit','analysis_unit','analysisunit')""")
        proposals = list(connection.execute("SELECT * FROM class_proposal ORDER BY proposal_id"))
        for proposal in proposals:
            original = original_proposals[proposal["proposal_id"]]
            assignments = [dict(x) for x in connection.execute(
                "SELECT * FROM class_assignment WHERE proposal_id=? ORDER BY sample_id", (proposal["proposal_id"],))]
            old_id = proposal["proposal_id"]
            # Salt with the original record ID so two distinct approvals can never collapse.
            new_id = hashlib.sha256(canonical_json({"scheme": "class-proposal.v2", "unit_id": proposal["unit_id"],
                "original_id": old_id, "purpose": proposal["purpose"], "fields": proposal["selected_fields_json"],
                "assignments": assignments}).encode()).hexdigest()[:20]
            old_unit = original["unit_id"]
            connection.execute("INSERT INTO proposal_alias(old_proposal_id,canonical_proposal_id,old_class_digest,new_class_digest,original_proposal_json,original_assignments_json,original_member_set_json,migrated_at) VALUES(?,?,?,?,?,?,?,?)",
                (old_id, new_id, old_id, new_id, canonical_json(original), canonical_json(assignments), canonical_json(members[old_unit]), now))
            connection.execute("UPDATE class_proposal SET proposal_id=? WHERE proposal_id=?", (new_id, old_id))
            connection.execute("UPDATE class_assignment SET proposal_id=? WHERE proposal_id=?", (new_id, old_id))
            connection.execute("UPDATE analysis_run SET class_proposal_id=? WHERE class_proposal_id=?", (new_id, old_id))
        violations = list(connection.execute("PRAGMA foreign_key_check"))
        if violations:
            raise ValueError(f"Identity migration broke {len(violations)} foreign keys")
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.execute("PRAGMA foreign_keys=ON")
    return {"legacy_units": len(units), "canonical_units": len(retained), "aliases": len(aliases),
            "proposals": len(proposals), "coalesced_sample_rows": len(duplicates),
            "empty_member_units": sum(not m for old, m in members.items()
                                      if inputs[old]["repository"] in {"mb_post", "metabobank"})}
