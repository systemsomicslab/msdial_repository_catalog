"""Build and validate a new schema-4 file. Never migrates an existing file in place."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .classification.engine import classify
from .classification.evidence import Evidence, RULE_VERSION, resolve
from .classification.manual import override_evidence
from .classification.report import _payload, classify_unit, open_read_only
from .offline_reparse import matching_units, member_names
from .manual_decisions import ManualDecisions
from .stored_sources import SourceStore, SourceValidationError, _atomic, source_url, validate_source
from .unit_identity import canonical_json, canonical_unit_id, migrate_identity, resolve_unit_id


SCHEMA4_SQL = """
CREATE INDEX idx_unit_alias_study ON unit_alias(json_extract(legacy_unit_json,'$.study_id'));
CREATE TABLE schema4_build_info(key TEXT PRIMARY KEY,value_json TEXT NOT NULL);
CREATE TABLE document_blob(sha256 TEXT PRIMARY KEY,payload BLOB NOT NULL);
CREATE TABLE source_document(
    url TEXT NOT NULL,sha256 TEXT NOT NULL REFERENCES document_blob(sha256),
    kind TEXT NOT NULL,identifier TEXT NOT NULL,retrieved_at TEXT NOT NULL,
    receipt_json TEXT NOT NULL,is_current INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(url,sha256)
);
CREATE TABLE unit_field_evidence(
    evidence_id TEXT PRIMARY KEY,unit_id TEXT NOT NULL REFERENCES analysis_unit(unit_id),
    field TEXT NOT NULL,level TEXT NOT NULL,source TEXT NOT NULL,source_field TEXT NOT NULL,
    raw_value TEXT NOT NULL,canonical_value TEXT,rule_id TEXT NOT NULL,rule_version TEXT NOT NULL,
    details_json TEXT NOT NULL
);
CREATE TABLE unit_classification(
    unit_id TEXT NOT NULL REFERENCES analysis_unit(unit_id),field TEXT NOT NULL,
    value TEXT NOT NULL,level TEXT,state TEXT NOT NULL,rule_version TEXT NOT NULL,
    candidates_json TEXT NOT NULL,conflicts_json TEXT NOT NULL,evidence_ids_json TEXT NOT NULL,
    resolved_at TEXT NOT NULL, PRIMARY KEY(unit_id,field)
);
CREATE TABLE unit_projection(
    unit_id TEXT PRIMARY KEY REFERENCES analysis_unit(unit_id),
    source_hash TEXT NOT NULL REFERENCES source_blob(source_hash)
);
CREATE TABLE unit_disposition(
    unit_id TEXT NOT NULL REFERENCES analysis_unit(unit_id),code TEXT NOT NULL,
    scope TEXT NOT NULL,details_json TEXT NOT NULL,PRIMARY KEY(unit_id,code)
);
CREATE INDEX idx_classified_value ON unit_classification(field,value,state);
"""


class EmbeddedSourceStore:
    """Read imported responses without the external folder or network access."""

    def __init__(self, connection):
        self.connection = connection
        self._current_clause = (' AND d.is_current=1' if any(row[1]=='is_current' for row in
                                connection.execute('PRAGMA table_info(source_document)')) else '')

    def read_raw(self, kind, identifier):
        row = self.connection.execute(
            "SELECT d.receipt_json,b.payload FROM source_document d JOIN document_blob b USING(sha256) WHERE d.url=?" + self._current_clause,
            (source_url(kind, identifier),)).fetchone()
        if row is None:
            return None
        receipt = json.loads(row[0])
        data = gzip.decompress(row[1])
        if hashlib.sha256(data).hexdigest() != receipt['sha256']:
            raise ValueError('Embedded source hash mismatch')
        return {**receipt, 'text': data.decode('utf-8-sig')}

    def read(self, kind, identifier):
        record = self.read_raw(kind, identifier)
        if record is not None:
            validate_source(kind, identifier, record['text'])
        return record

    overlay = SourceStore.overlay


def _disposition(connection, unit_id, code, scope, detail):
    connection.execute("INSERT OR REPLACE INTO unit_disposition VALUES(?,?,?,?)",
                       (unit_id, code, scope, canonical_json(detail)))


def _import_sources(connection, store):
    count = 0
    invalid = 0
    hashes = []
    paths = [(p, True) for p in sorted((store.root / 'receipts').glob('*.json'))]
    paths += [(p, False) for p in sorted((store.root / 'retry-original-receipts').glob('*.json'))]
    for path, current in paths:
        receipt = json.loads(path.read_text(encoding="utf-8"))
        data = gzip.decompress((store.root/'objects'/(receipt['sha256']+'.gz')).read_bytes())
        if hashlib.sha256(data).hexdigest() != receipt['sha256']:
            raise ValueError('Source object hash mismatch')
        record = {**receipt, 'text':data.decode('utf-8-sig')}
        if record is None:
            raise ValueError("A receipt disappeared during build")
        try:
            validate_source(receipt['kind'], receipt['identifier'], record['text'])
            record['current_validation_error'] = None
        except SourceValidationError as error:
            record['current_validation_error'] = str(error)
        compressed = (store.root / "objects" / (record["sha256"] + ".gz")).read_bytes()
        connection.execute("INSERT OR IGNORE INTO document_blob VALUES(?,?)", (record["sha256"], compressed))
        inserted = connection.execute("INSERT OR IGNORE INTO source_document VALUES(?,?,?,?,?,?,?)",
            (record["url"], record["sha256"], record["kind"], record["identifier"], record["retrieved_at"],
             canonical_json({k: v for k, v in record.items() if k != "text"}),int(current)))
        hashes.append((record["url"], record["sha256"]))
        count += inserted.rowcount
        invalid += int(bool(record.get('current_validation_error'))) * inserted.rowcount
    return {"documents": count, "valid_documents": count-invalid, "invalid_documents": invalid,
            "source_manifest_sha256": hashlib.sha256(canonical_json(hashes).encode()).hexdigest()}


def _manual_evidence(connection, unit_id):
    rows = connection.execute("SELECT * FROM manual_override WHERE entity_id=? AND status='active' AND LOWER(entity_type) IN ('unit','analysis_unit','analysisunit')", (unit_id,))
    result, unmapped = override_evidence(rows)
    for identifier in unmapped:
        _disposition(connection, unit_id, "unmapped_manual_override", "review", {"override_id": identifier})
    return result


def _put_classification(connection, unit_id, classification, now):
    for field, resolution in classification.items():
        connection.execute("DELETE FROM unit_classification WHERE unit_id=? AND field=?", (unit_id, field))
        connection.execute("DELETE FROM unit_field_evidence WHERE unit_id=? AND field=?", (unit_id, field))
        ids = []
        for evidence in resolution.evidence:
            item = evidence.as_dict()
            identifier = hashlib.sha256(canonical_json([unit_id, item]).encode()).hexdigest()
            connection.execute("INSERT OR IGNORE INTO unit_field_evidence VALUES(?,?,?,?,?,?,?,?,?,?,?)", (
                identifier, unit_id, field, evidence.level, evidence.source, evidence.source_field,
                evidence.raw_value, evidence.canonical_value, evidence.rule_id, evidence.rule_version, canonical_json(item)))
            ids.append(identifier)
        connection.execute("INSERT INTO unit_classification VALUES(?,?,?,?,?,?,?,?,?,?)", (
            unit_id, field, resolution.value, resolution.level, resolution.state, RULE_VERSION,
            canonical_json(resolution.candidates), canonical_json(resolution.conflicts), canonical_json(ids), now))
    from .classification.engine import FIELDS
    contested = {r[0] for r in connection.execute(
        "SELECT field FROM unit_classification WHERE unit_id=? AND state='contested'", (unit_id,))}
    if contested:
        _disposition(connection, unit_id, "contested", "review", {"fields": [f for f in FIELDS if f in contested]})
    else:
        connection.execute("DELETE FROM unit_disposition WHERE unit_id=? AND code='contested'", (unit_id,))


def _apply_snapshot_decisions(connection, decisions):
    """Change only reviewed chromatography in a frozen schema-4 input, not its other rules."""
    from .classification.engine import _combine_chromatography

    if any(record['field'] != 'chromatography' for record in decisions.records):
        raise ValueError('Manual-decisions-only snapshot builds support chromatography only; other fields require a full source rebuild')
    now = datetime.now(timezone.utc).isoformat()
    targets = sorted({u for record in decisions.records for u in record['unit_ids']})
    for unit_id in targets:
        row = connection.execute('SELECT b.payload FROM unit_projection p JOIN source_blob b USING(source_hash) WHERE p.unit_id=?', (unit_id,)).fetchone()
        if row is None:
            continue  # validate() rejects historical/unknown targets without publication.
        projected = json.loads(gzip.decompress(row[0]))
        current = connection.execute("SELECT evidence_ids_json FROM unit_classification WHERE unit_id=? AND field='chromatography'", (unit_id,)).fetchone()
        if current is None:
            raise ValueError('Snapshot has no chromatography classification for a manual target')
        evidence = []
        for identifier in json.loads(current[0]):
            stored = connection.execute('SELECT details_json FROM unit_field_evidence WHERE unit_id=? AND field=? AND evidence_id=?',
                                        (unit_id, 'chromatography', identifier)).fetchone()
            if stored is None:
                raise ValueError('Snapshot classification references missing evidence')
            evidence.append(Evidence(**json.loads(stored[0])))
        manual = decisions.evidence_for(connection, unit_id)
        resolution = resolve('chromatography', evidence + manual, combine=_combine_chromatography)
        _put_classification(connection, unit_id, {'chromatography': resolution}, now)
        connection.execute('UPDATE analysis_unit SET chromatography=? WHERE unit_id=?', (resolution.value, unit_id))
        projected['chromatography'] = resolution.value
        _put_projection(connection, unit_id, projected, now)
    return {'projections': connection.execute('SELECT COUNT(*) FROM unit_projection').fetchone()[0],
            'snapshot_decision_targets': len(targets), 'unrelated_fields_reclassified': False}


def _put_projection(connection, unit_id, unit, now):
    # Scientific raw factor records remain in the hashed mwTab; avoid storing them twice.
    projected = {k: v for k, v in unit.items() if k != "classification"}
    projected["sample_metadata"] = [{k: v for k,v in sample.items() if k != "factor_records"}
                                    for sample in unit.get("sample_metadata") or []]
    data = canonical_json(projected).encode()
    digest = hashlib.sha256(data).hexdigest()
    compressed = gzip.compress(data, mtime=0)
    connection.execute("INSERT OR IGNORE INTO source_blob VALUES(?,?,?,?,?,?)",
                       (digest, "gzip-json-v1", compressed, len(data), len(compressed), now))
    connection.execute("INSERT OR REPLACE INTO unit_projection VALUES(?,?)", (unit_id, digest))


def read_projected_unit(connection, unit_id):
    """Schema-4 consumers use current projection, not a legacy parent's frozen sample scope."""
    resolved = resolve_unit_id(connection, unit_id)
    row = connection.execute("SELECT b.payload FROM unit_projection p JOIN source_blob b ON b.source_hash=p.source_hash WHERE p.unit_id=?", (resolved,)).fetchone()
    if row is None:
        raise KeyError(f"No current projection for {resolved}; inspect its dispositions")
    unit = json.loads(gzip.decompress(row[0]).decode())
    unit["unit_id"] = resolved
    unit["classification"] = {r["field"]: dict(r) for r in connection.execute("SELECT * FROM unit_classification WHERE unit_id=?", (resolved,))}
    unit["dispositions"] = [dict(r) for r in connection.execute("SELECT * FROM unit_disposition WHERE unit_id=?", (resolved,))]
    return unit


def _project_studies(connection, store, progress, headers=None, members=None, decisions=None):
    from .adapters import native_adapter

    now = datetime.now(timezone.utc).isoformat()
    stats = {"studies": 0, "projections": 0, "missing_mwtab_units": 0, "reparse_failures": []}
    columns = [r[1] for r in connection.execute("PRAGMA table_info(analysis_unit)")]
    studies = list(connection.execute("SELECT * FROM study ORDER BY repository,accession"))
    for study in studies:
        if progress:
            progress(f"Projecting {study['repository']} {study['accession']}")
        payload = store.overlay(_payload(connection, study["study_id"]))
        originals = payload.get("analysis_units") or []
        try:
            units = native_adapter(study["repository"]).reparse_units(payload)
            if units is None:
                raise ValueError("Stored source payload cannot be reparsed")
        except Exception as error:
            stats["reparse_failures"].append({"repository": study["repository"], "accession": study["accession"], "error": str(error)})
            units = originals
        coalesced = {}
        for unit in units:
            key = canonical_unit_id(study["repository"], study["accession"], unit)
            if key in coalesced:
                existing = coalesced[key]
                existing['sample_metadata'] = [*existing.get('sample_metadata', []), *unit.get('sample_metadata', [])]
                existing['files'] = [*existing.get('files', []), *unit.get('files', [])]
                existing['identity_scope_conflict'] = True
            else:
                coalesced[key] = dict(unit)
        units = list(coalesced.values())
        view = {**payload, "analysis_units": units}
        old_aliases = list(connection.execute("SELECT * FROM unit_alias WHERE json_extract(legacy_unit_json,'$.study_id')=?", (study["study_id"],)))
        old_units = [(row, json.loads(row["legacy_unit_json"])) for row in old_aliases]
        written = set()
        for unit in units:
            canonical = canonical_unit_id(study["repository"], study["accession"], unit)
            member_info={}
            if members is not None:
                from .file_members import put_unit_members, scope_names
                member_info=members.describe_unit(study['repository'],study['accession'],unit)
                unit={**unit,**member_info}
            lineage = []
            for alias, old in old_units:
                original = next((o for o in originals if o.get("source_subrecord_id") == old["source_subrecord_id"]), None)
                if original and unit in matching_units(original, [unit], study["repository"]):
                    lineage.append(alias["canonical_unit_id"])
            if canonical in written:
                raise ValueError("Reparse emitted duplicate canonical units; refusing to choose one")
            written.add(canonical)
            base = connection.execute("SELECT * FROM analysis_unit WHERE unit_id=?", (canonical,)).fetchone()
            if base is None:
                seed = {name: "" for name in columns}
                seed.update({"unit_id": canonical, "study_id": study["study_id"],
                    "source_subrecord_id": unit["source_subrecord_id"], "signature": "identity-v2:" + canonical,
                    "untargeted": None, "review_status": "unreviewed", "warnings_json": "[]"})
                connection.execute(f"INSERT INTO analysis_unit({','.join(columns)}) VALUES({','.join('?' for _ in columns)})", [seed[k] for k in columns])
            if unit.get('identity_scope_conflict'):
                _disposition(connection, canonical, 'duplicate_member_scope', 'review', {
                    'reason': 'Different technical groups refer to the same member set; no group was discarded'})
            for parent in set(lineage) - {canonical}:
                connection.execute("INSERT OR IGNORE INTO unit_lineage VALUES(?,?,?)", (parent, canonical, "source-reparse"))
                _disposition(connection, parent, "superseded_by_subunits", "current-projection", {"child": canonical})
            classification, inputs, _ = classify_unit(study["repository"], view, unit, payload_unit=unit)
            manual = _manual_evidence(connection, canonical)
            if decisions is not None:
                manual += decisions.evidence_for(connection, canonical)
            header_evidence, header_info = [], {}
            if headers is not None:
                legacy_ids = [alias['old_unit_id'] for alias, old in old_units
                              if alias['canonical_unit_id'] in set(lineage) | {canonical}]
                header_evidence, header_info = headers.project(study['repository'], study['accession'], unit,
                                                               unit_ids=legacy_ids,all_units=units)
                if header_info['class_decision_required']:
                    _disposition(connection,canonical,'header_members_need_class_mapping','review',{
                        'class_decision_required':True,'reason':'Object/member technical attribution is not biological sample equivalence'})
                for disposition in header_info['dispositions']:
                    _disposition(connection, canonical, disposition['code'], disposition['scope'], disposition['details'])
            if manual or header_evidence:
                classification = classify(inputs.evidence.items() + manual + header_evidence, ion_mobility_view={
                    "instrument": unit.get("instrument", ""), "samples": [{"attributes": r} for r in inputs.rows],
                    "files": unit.get("files") or []})
            _put_classification(connection, canonical, classification, now)
            if members is not None:
                put_unit_members(connection,members,study['repository'],study['accession'],canonical,{**unit,'raw_header':header_info})
                for disposition in member_info.get('file_dispositions') or []:
                    _disposition(connection,canonical,disposition['code'],disposition['scope'],disposition['details'])
                old_scope=set().union(*(scope_names(original) for original in originals
                                       if unit in matching_units(original,[unit],study['repository'])))
                new_scope=scope_names(unit)
                if old_scope!=new_scope:
                    _disposition(connection,canonical,'scope_changed_after_member_reconciliation','review',{
                        'old_members':sorted(old_scope),'current_members':sorted(new_scope),
                        'class_decision_required':True,'authorization':'No inherited approval for changed membership'})
            from .classification.report import new_pool
            pool, _ = new_pool(classification, header_info.get('dispositions') or [])
            if pool in {'header_pending_low_priority','acquisition_unknown'}:
                _disposition(connection,canonical,pool,'planning',{
                    'priority':'lowest' if pool=='header_pending_low_priority' else 'header-first',
                    'reason':'Unresolved acquisition or study-only targeted assertion requires headers'})
            if base is not None and base['untargeted']==0 and classification['untargeted'].state=='unknown':
                _disposition(connection,canonical,'untargeted_unresolved','review',{})
            updates = {name: resolution.value for name,resolution in classification.items() if name in columns}
            updates["untargeted"] = {"true": 1, "false": 0}.get(classification["untargeted"].value)
            updates["label"] = unit.get("label") or unit["source_subrecord_id"]
            projection_fields = {name: value.value for name, value in classification.items()}
            projection_fields['untargeted'] = {"true": True, "false": False}.get(classification['untargeted'].value)
            _put_projection(connection, canonical, {**unit, **projection_fields, 'raw_header': header_info}, now)
            if any(x.state == "contested" for x in classification.values()):
                updates["review_status"] = "needs_review"
            connection.execute("UPDATE analysis_unit SET " + ",".join(k+"=?" for k in updates) + " WHERE unit_id=?", [*updates.values(), canonical])
            if not member_names(unit):
                _disposition(connection, canonical, "empty_members", "execution", {})
            if unit.get("reparse_status") in {"mwtab_not_stored", "no_mwtab_samples"}:
                stats["missing_mwtab_units"] += 1
                _disposition(connection, canonical, unit["reparse_status"], "review", {})
            for parent in set(lineage) & {canonical}:
                old_members = {r[0].replace('\\', '/') for r in connection.execute("SELECT raw_file FROM sample WHERE unit_id=?", (parent,)) if r[0]}
                if old_members != member_names(unit):
                    _disposition(connection, canonical, "scope_changed_after_reparse", "review", {
                        "old_members": len(old_members), "current_members": len(member_names(unit)),
                        "class_authorization": "original proposal scopes only"})
            stats["projections"] += 1
        for alias, old in old_units:
            if alias["canonical_unit_id"] not in written:
                _disposition(connection, alias["canonical_unit_id"], "legacy_scope_only", "current-projection", {})
        summary = (payload.get("repository_metadata") or {}).get("stored_sources", {}).get("summary")
        if summary and summary.get("license", {}).get("license"):
            connection.execute("UPDATE study SET license=? WHERE study_id=?", (summary["license"]["license"], study["study_id"]))
        stats["studies"] += 1
    return stats


def _dependent_ids(path):
    value = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    ids = set()
    def visit(v):
        if isinstance(v, str):
            if len(v) == 20 and all(c in '0123456789abcdef' for c in v):
                ids.add(v)
        elif isinstance(v, list):
            for item in v:
                visit(item)
        elif isinstance(v, dict):
            for item in v.values():
                visit(item)
    visit(value)
    return ids


def _ledger_ids(path):
    path = Path(path).resolve()
    before = path.stat()
    connection = open_read_only(path)
    immutable = False
    try:
        try:
            connection.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
        except sqlite3.OperationalError:
            connection.close()
            # A closed, checkpointed WAL-mode file may have no sidecars; don't create them.
            if Path(str(path) + '-wal').exists():
                raise
            connection = sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)
            connection.execute('PRAGMA query_only=ON')
            immutable = True
        columns = {r[1] for r in connection.execute('PRAGMA table_info("unit")')}
        column = 'catalog_unit_id' if 'catalog_unit_id' in columns else 'unit_id'
        if column not in columns:
            raise ValueError('Ledger has no Catalog unit ID column')
        values = [r[0] for r in connection.execute(f'SELECT "{column}" FROM "unit"')]
        after = path.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise ValueError('Ledger changed while reading; repeat validation')
        if immutable and Path(str(path) + '-wal').exists():
            raise ValueError('Ledger writer started while reading; repeat validation')
        return set(str(v) for v in values if v), len(values)
    finally:
        connection.close()


def validate_references(connection, *, dependent_lists=(), ledgers=()):
    result: dict[str, Any] = {"dependent_lists": [], "ledgers": [], "unresolved": []}
    for category, paths in (("dependent_lists", dependent_lists), ("ledgers", ledgers)):
        for path in paths:
            ids, rows = (_ledger_ids(path) if category == 'ledgers' else (_dependent_ids(path), None))
            missing = []
            for identifier in sorted(ids):
                try:
                    resolve_unit_id(connection, identifier)
                except KeyError:
                    missing.append(identifier)
            result[category].append({"path": str(path), "rows": rows, "distinct_ids": len(ids),
                                     "resolved": len(ids)-len(missing), "unresolved": missing})
            result['unresolved'].extend(missing)
    return result


def build_schema4(database, source_store, output_database, report_directory, *, dependent_lists=(), ledgers=(), header_store=None, member_store=None, manual_decisions=None, manual_decisions_only=False, progress: Callable[[str], None] | None = None):
    source = Path(database).resolve()
    output = Path(output_database).resolve()
    if source == output or output.exists():
        raise FileExistsError('Schema 4 requires a NEW output file; no existing file may be replaced')
    decisions = ManualDecisions(manual_decisions)
    if manual_decisions_only and (manual_decisions is None or header_store is not None or member_store is not None or source_store is not None):
        raise ValueError('Manual-decisions-only requires decisions and a frozen schema-4 input, without source/header/member stores')
    if not manual_decisions_only and source_store is None:
        raise ValueError('A full schema-4 build requires a source store')
    output.parent.mkdir(parents=True, exist_ok=True)
    report = Path(report_directory)
    report.mkdir(parents=True, exist_ok=True)
    fd, stage_name = tempfile.mkstemp(prefix='.schema4-', suffix='.sqlite', dir=output.parent)
    os.close(fd)
    stage = Path(stage_name)
    source_connection = open_read_only(source)
    destination = sqlite3.connect(stage)
    store = SourceStore(source_store) if source_store is not None else None
    from .raw_headers import HeaderStore, import_headers
    headers = HeaderStore(header_store) if header_store is not None else None
    from .file_members import MemberStore, import_members
    members=MemberStore(member_store) if member_store is not None else None
    source_lock = store.collection_lock() if store is not None else None
    locked = False
    try:
        source_connection.execute('BEGIN')
        source_connection.execute('SELECT COUNT(*) FROM schema_info').fetchone()
        source_connection.backup(destination, pages=4096, sleep=0.05)
        source_connection.close()
        destination.execute('PRAGMA journal_mode=DELETE')
        input_schema = destination.execute('SELECT MAX(version) FROM schema_info').fetchone()[0]
        if manual_decisions_only:
            if input_schema != 4:
                raise ValueError('Manual-decisions-only requires schema 4')
            destination.row_factory = sqlite3.Row
            decisions.import_into(destination)
            projection = _apply_snapshot_decisions(destination, decisions)
            migration = {'performed': False, 'reason': 'frozen schema-4 snapshot'}
            sources = json.loads(destination.execute("SELECT value_json FROM schema4_build_info WHERE key='source_manifest'").fetchone()[0])
            header_import = {'reimported': False}
        else:
            migration = migrate_identity(destination)
            destination.executescript(SCHEMA4_SQL)
            decisions.import_into(destination)
            source_lock.__enter__()
            locked = True
            sources = _import_sources(destination, store)
            header_import = import_headers(destination, headers) if headers is not None else {}
            if members is not None:
                import_members(destination,members)
            projection = _project_studies(destination, store, progress, headers, members, decisions)
        decision_validation = decisions.validate()
        references = validate_references(destination, dependent_lists=dependent_lists, ledgers=ledgers)
        foreign_keys = [tuple(r) for r in destination.execute('PRAGMA foreign_key_check')]
        check = destination.execute('PRAGMA quick_check').fetchone()[0]
        validation = {"migration": migration, "sources": sources, "headers": header_import, "projection": projection,
            "manual_decisions": decision_validation,
            "references": references, "foreign_key_violations": foreign_keys, "quick_check": check,
            "published": False, "cutover_performed": False}
        _atomic(report/'validation.json', json.dumps(validation, ensure_ascii=False, indent=2).encode())
        if references['unresolved'] or foreign_keys or check != 'ok':
            raise ValueError('Schema-4 validation failed; no output database published')
        now = datetime.now(timezone.utc).isoformat()
        for key, value in {'created_at': now, 'input_schema': input_schema, 'output_schema': 4,
                           'source_database': str(source), 'source_manifest': sources,
                           'manual_decisions': decision_validation}.items():
            destination.execute('INSERT OR REPLACE INTO schema4_build_info VALUES(?,?)', (key, canonical_json(value)))
        destination.execute('UPDATE schema_info SET version=4')
        destination.commit()
        destination.close()
        # Windows rename refuses to replace an existing destination. POSIX link is no-clobber too.
        if os.name == 'nt':
            os.rename(stage, output)
        else:
            os.link(stage, output)
            stage.unlink()
        validation['published'] = True
        validation['database_bytes'] = output.stat().st_size
        _atomic(report/'validation.json', json.dumps(validation, ensure_ascii=False, indent=2).encode())
        return validation
    except BaseException as error:
        _atomic(report/'build-failure.json', json.dumps({'published': False, 'error': str(error),
            'type': type(error).__name__}, indent=2).encode())
        raise
    finally:
        source_connection.close()
        destination.close()
        if headers is not None:
            headers.close()
        if members is not None:
            members.close()
        if locked:
            source_lock.__exit__(None, None, None)
        if stage.exists():
            stage.unlink()
