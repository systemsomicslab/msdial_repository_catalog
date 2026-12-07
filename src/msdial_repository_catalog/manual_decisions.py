"""Explicit, source-backed classification decisions for offline schema-4 builds."""

from __future__ import annotations

import gzip
import hashlib
import json
import re
from datetime import date
from pathlib import Path

from .classification.evidence import Evidence
from .classification.vocabulary import VOCABULARY
from .unit_identity import canonical_json


MANUAL_SQL = """
CREATE TABLE IF NOT EXISTS manual_decision(
    decision_id TEXT PRIMARY KEY,
    source_sha256 TEXT NOT NULL REFERENCES document_blob(sha256),
    record_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS manual_decision_unit(
    decision_id TEXT NOT NULL REFERENCES manual_decision(decision_id),
    unit_id TEXT NOT NULL REFERENCES analysis_unit(unit_id),
    PRIMARY KEY(decision_id,unit_id)
);
"""


def _text(value):
    return isinstance(value, str) and bool(value.strip())


class ManualDecisions:
    """No aliases, study-wide matching or inheritance onto new child scopes."""

    def __init__(self, path=None):
        self.records = []
        self.documents = {}
        self.matched = set()
        self.sha256 = None
        if path is None:
            return
        path = Path(path).resolve()
        data = path.read_bytes()
        self.sha256 = hashlib.sha256(data).hexdigest()
        payload = json.loads(data.decode('utf-8-sig'))
        if (not isinstance(payload, dict) or set(payload) != {'schema_version', 'decisions'}
                or type(payload['schema_version']) is not int or payload['schema_version'] != 1
                or not isinstance(payload['decisions'], list)):
            raise ValueError('Invalid manual-decisions schema')
        identifiers, assignments = set(), set()
        for record in payload['decisions']:
            required = {'decision_id', 'unit_ids', 'field', 'value', 'approval', 'reason', 'source'}
            if not isinstance(record, dict) or not required <= set(record) or set(record) - required - {'column'}:
                raise ValueError('Invalid manual decision record')
            identifier = record['decision_id']
            if not _text(identifier) or identifier in identifiers:
                raise ValueError('Duplicate or empty manual decision ID')
            identifiers.add(identifier)
            field = record['field']
            if not isinstance(field, str) or field not in VOCABULARY or record['value'] not in VOCABULARY[field]:
                raise ValueError('Manual decisions require a canonical classification field/value; not Class')
            targets = record['unit_ids']
            if (not isinstance(targets, list) or not targets
                    or any(not isinstance(u, str) or not re.fullmatch('[a-f0-9]{20}', u) for u in targets)
                    or len(set(targets)) != len(targets)):
                raise ValueError('Manual decisions require explicit canonical unit IDs')
            for unit in targets:
                if (unit, field) in assignments:
                    raise ValueError('Duplicate manual decision for unit/field')
                assignments.add((unit, field))
            approval = record['approval']
            if (not isinstance(approval, dict) or set(approval) != {'author', 'date'}
                    or not _text(approval['author']) or not _text(approval['date'])
                    or not _text(record['reason'])):
                raise ValueError('Manual decision requires author, approval date and reason')
            if date.fromisoformat(approval['date']).isoformat() != approval['date']:
                raise ValueError('Approval date must use YYYY-MM-DD')
            if 'column' in record and (field != 'chromatography' or not _text(record['column'])):
                raise ValueError('A column belongs only to a chromatography decision')
            source = record['source']
            if (not isinstance(source, dict)
                    or set(source) != {'document', 'path', 'sha256', 'locator', 'excerpt'}
                    or not all(_text(v) for v in source.values())
                    or not re.fullmatch('[a-f0-9]{64}', source['sha256'])):
                raise ValueError('Manual decision requires document, SHA-256, locator and excerpt')
            relative = Path(source['path'])
            document = (path.parent / relative).resolve()
            if relative.is_absolute() or not document.is_relative_to(path.parent):
                raise ValueError('Decision source must be relative to the decisions file directory')
            content = document.read_bytes()
            digest = hashlib.sha256(content).hexdigest()
            if digest != source['sha256']:
                raise ValueError('Manual decision source hash mismatch')
            self.documents[digest] = content
            # Persist portable provenance, not the local lookup path.
            self.records.append({**record, 'source': {k: v for k, v in source.items() if k != 'path'}})

    def import_into(self, connection):
        connection.executescript(MANUAL_SQL)
        for digest, content in self.documents.items():
            connection.execute('INSERT OR IGNORE INTO document_blob VALUES(?,?)',
                               (digest, gzip.compress(content, mtime=0)))
        for record in self.records:
            connection.execute('INSERT INTO manual_decision VALUES(?,?,?)',
                               (record['decision_id'], record['source']['sha256'], canonical_json(record)))

    def evidence_for(self, connection, unit_id):
        evidence = []
        for record in self.records:
            if unit_id not in record['unit_ids']:
                continue
            identifier = record['decision_id']
            self.matched.add((identifier, unit_id))
            connection.execute('INSERT INTO manual_decision_unit VALUES(?,?)', (identifier, unit_id))
            evidence.append(Evidence(
                record['field'], 'manual', 'manual_decision:' + identifier,
                'column' if 'column' in record else record['source']['locator'],
                record.get('column', record['source']['excerpt']), record['value'],
                'manual.source_backed_decision'))
        return evidence

    def validate(self):
        expected = {(r['decision_id'], u) for r in self.records for u in r['unit_ids']}
        if expected != self.matched:
            raise ValueError('Manual decisions reference non-current or unknown canonical units: '
                             + canonical_json(sorted(expected - self.matched)))
        return {'input_sha256': self.sha256, 'decisions': len(self.records),
                'documents': len(self.documents), 'unit_applications': len(self.matched)}
