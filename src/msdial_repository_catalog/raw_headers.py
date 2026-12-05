"""Offline file observations. Inputs are metadata only; all existing databases are read-only."""

from __future__ import annotations

import gzip
import hashlib
import json
import re
import sqlite3
from dataclasses import replace
from collections import Counter, defaultdict
from pathlib import Path

from .classification.evidence import Evidence
from .classification.report import open_read_only
from .classification.vocabulary import ACQUISITION, instrument_class
from .unit_identity import canonical_json

REPOSITORIES = ('metabolomics_workbench', 'metabolights', 'metabobank', 'mb_post')
HEADER_RULE = 'raw-header-evidence-1.0'
TABLES = ('header_source', 'file_observation', 'observation_attribution', 'header_reconciliation', 'campaign_outcome')
SQL = """
CREATE TABLE header_source(source_hash TEXT PRIMARY KEY,source_path TEXT NOT NULL,kind TEXT NOT NULL,payload BLOB NOT NULL);
CREATE TABLE file_observation(
 observation_id TEXT PRIMARY KEY,file_key TEXT NOT NULL,repository TEXT NOT NULL,accession TEXT NOT NULL,
 object_url TEXT NOT NULL,object_sha256 TEXT NOT NULL,member_path TEXT NOT NULL,source_hash TEXT NOT NULL REFERENCES header_source,
 record_index INTEGER NOT NULL,source_path TEXT NOT NULL,extractor_version TEXT NOT NULL,fields_json TEXT NOT NULL
);
CREATE INDEX idx_file_observation_object ON file_observation(object_url,member_path);
CREATE INDEX idx_file_observation_study ON file_observation(repository,accession);
CREATE TABLE observation_attribution(
 observation_id TEXT NOT NULL REFERENCES file_observation,unit_id TEXT NOT NULL,workspace TEXT NOT NULL,
 coverage TEXT NOT NULL,curated INTEGER NOT NULL,details_json TEXT NOT NULL,
 PRIMARY KEY(observation_id,unit_id,workspace)
);
CREATE TABLE campaign_outcome(
 outcome_id TEXT PRIMARY KEY,unit_id TEXT NOT NULL,repository TEXT NOT NULL,accession TEXT NOT NULL,
 code TEXT NOT NULL,source_path TEXT NOT NULL,details_json TEXT NOT NULL
);
CREATE TABLE header_reconciliation(
 event_id TEXT PRIMARY KEY,source_path TEXT NOT NULL,unit_id TEXT NOT NULL,workspace TEXT NOT NULL,event_json TEXT NOT NULL
);
"""


def norm(value):
    return str(value or '').replace('\\', '/').rstrip('/')


def basename(value):
    return norm(value).rsplit('/', 1)[-1]


def _hash(value):
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def _json(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def _value(record, *keys):
    value = record
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value.get('value') if isinstance(value, dict) and 'value' in value else value


def _fact(record, group, key):
    value = (record.get(group) or {}).get(key)
    if isinstance(value, dict):
        return value
    # Older metadata records without confidence are retained but cannot decide a field alone.
    return {'value': value, 'confidence': 0, 'source': 'unspecified'}


def header_fields(record):
    acquisition = record.get('acquisition') or {}
    fields = {key: _fact(record, 'acquisition', key) for key in
              ('polarity', 'method', 'separation', 'hasIonMobility', 'hasMs1', 'hasMs2', 'fragmentation')}
    fields.update({key: _fact(record, 'instrument', key) for key in ('model', 'serialNumber')})
    fields['msLevels'] = _value(record, 'acquisition', 'msLevels') or []
    width = _value(record, 'acquisition', 'isolationWidth')
    width_source = 'acquisition.isolationWidth'
    if width is None:
        # Some extractor versions retain the measured median only in their evidence string.
        match = re.search(r'median width\s+([0-9.]+)\s*Da', str(fields['method'].get('evidence') or ''), re.I)
        width = float(match[1]) if match else None
        width_source = 'acquisition.method.evidence' if match else 'unavailable'
    fields['isolation_width'] = {'value': width, 'source': width_source}
    fields['schemaVersion'] = record.get('schemaVersion')
    return fields


def iter_workspaces(roots):
    """Fixed metadata depth; never recurse through raw trees or download-store extractions."""
    seen = set()
    for root in roots:
        for repository in REPOSITORIES:
            directory = Path(root) / repository
            if not directory.is_dir():
                continue
            for study in sorted(directory.iterdir()):
                if not study.is_dir() or study.name.startswith('_'):
                    continue
                for workspace in sorted(study.iterdir()):
                    if (workspace.is_dir() and not workspace.name.startswith(('_', '.'))
                            and (workspace / 'provenance').is_dir()):
                        key = str(workspace.resolve())
                        if key not in seen:
                            seen.add(key)
                            yield repository, study.name, workspace


def _ledger_snapshot(path):
    """One consistent WAL-aware read transaction, never immutable and never a writer."""
    path = Path(path).resolve()
    connection = open_read_only(path)
    immutable = False
    try:
        try:
            connection.execute('BEGIN')
            connection.execute('SELECT name FROM sqlite_master LIMIT 1').fetchone()
        except sqlite3.OperationalError:
            connection.close()
            if Path(str(path) + '-wal').exists():
                raise
            # Archived, checkpointed WAL-mode files can lack sidecars. Never create them.
            connection = sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)
            connection.row_factory = sqlite3.Row
            connection.execute('PRAGMA query_only=ON')
            connection.execute('BEGIN')
            immutable = True
        units = [dict(row) for row in connection.execute('SELECT * FROM unit')]
        names = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        events = ([dict(row) for row in connection.execute('SELECT * FROM campaign_event')]
                  if 'campaign_event' in names else [])
        if immutable and Path(str(path) + '-wal').exists():
            raise RuntimeError('Ledger writer started during archived snapshot; retry with WAL-aware read')
        return units, events
    finally:
        connection.close()


def _lineage(manifest):
    value = manifest.get('input_lineage') or {}
    return value.get('rows') or [] if isinstance(value, dict) else value


def _locate(path, manifest):
    """Only explicit lineage or an unambiguous extraction destination supplies object identity."""
    candidates = set()
    for row in _lineage(manifest):
        if norm(path) not in {norm(row.get('path')), norm(row.get('console_path'))}:
            continue
        source = row.get('source') or {}
        archive = source.get('archive') or {}
        url = archive.get('url') or source.get('url') or source.get('download_url')
        member = source.get('member') or ''
        if url:
            candidates.add((url, archive.get('sha256') or source.get('sha256') or '', norm(member)))
    if not candidates:
        for extraction in manifest.get('archive_extractions') or []:
            destination = norm(extraction.get('destination'))
            if destination and norm(path).startswith(destination + '/') and extraction.get('source_url'):
                candidates.add((extraction['source_url'], extraction.get('archive_sha256') or '',
                                norm(path)[len(destination)+1:]))
        for item in manifest.get('downloads') or []:
            if norm(path) == norm(item.get('path')) and item.get('source_url'):
                candidates.add((item['source_url'], item.get('sha256') or '', ''))
    return next(iter(candidates)) if len(candidates) == 1 else ('', '', '')


def collect_headers(output, *, analysis_roots=(), ledgers=(), workspaces=None, progress=None):
    """Write a NEW, self-contained evidence file from surviving preflights and ledger snapshots."""
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation also refuses a race with another collector.
    with output.open('xb'):
        pass
    connection = sqlite3.connect(output)
    connection.executescript(SQL)
    stats = {'workspaces': 0, 'records': 0, 'errors': [], 'ledgers': [], 'curated_records': 0}
    workspace_units = defaultdict(set)
    curated = defaultdict(set)
    manifests = {}
    try:
        for ledger in ledgers:
            units, events = _ledger_snapshot(ledger)
            by_key = {row.get('unit_key'): row for row in units}
            for event in events:
                if event.get('kind') != 'header_reconciliation':
                    continue
                unit = by_key.get(event.get('unit_key')) or {}
                uid = unit.get('catalog_unit_id') or unit.get('unit_id')
                detail = json.loads(event.get('detail_json') or '{}')
                if uid:
                    connection.execute('INSERT OR IGNORE INTO header_reconciliation VALUES(?,?,?,?,?)',
                        (_hash([str(ledger),event.get('seq'),event]),str(ledger),uid,norm(unit.get('workspace')),canonical_json(event)))
                for file in detail.get('files') or []:
                    if file.get('outcome') == 'ok' and uid:
                        curated[(uid, norm(unit.get('workspace')))].add(norm(file.get('member_path') or file.get('file')))
            for row in units:
                uid = row.get('catalog_unit_id') or row.get('unit_id')
                if not uid:
                    continue
                workspace_units[norm(row.get('workspace'))].add(uid)
                state = row.get('state')
                if state not in {'done', 'excluded', 'held', 'split'}:
                    continue
                code = 'campaign_' + state
                workspace_path = row.get('workspace')
                if workspace_path and workspace_path not in manifests:
                    manifest_path = Path(workspace_path)/'provenance'/'run-manifest.json'
                    try:
                        manifests[workspace_path] = _json(manifest_path) if manifest_path.is_file() else {}
                    except (OSError,ValueError):
                        manifests[workspace_path] = {}
                project = (manifests.get(workspace_path) or {}).get('project') or {}
                scope = [f.get('name') or f.get('path') for f in project.get('files') or [] if f.get('name') or f.get('path')]
                detail = {'unit': row, 'member_scope': scope, 'events': [e for e in events if e.get('unit_key') == row.get('unit_key')
                         and e.get('kind') != 'header_reconciliation']}
                connection.execute('INSERT INTO campaign_outcome VALUES(?,?,?,?,?,?,?)',
                    (_hash([str(ledger), row.get('unit_key'), code]), uid, row.get('repository') or '',
                     row.get('accession') or '', code, str(ledger), canonical_json(detail)))
            stats['ledgers'].append({'path': str(ledger), 'units': len(units), 'events': len(events)})
        locations = iter_workspaces(analysis_roots)
        if workspaces is not None:
            roots = [Path(root).resolve() for root in analysis_roots]
            locations = []
            paths = {Path(workspace).resolve() for workspace in
                     set(map(str,workspaces)) | set(workspace_units) if workspace}
            for path in sorted(paths):
                if not any(path.is_relative_to(root) for root in roots):
                    raise ValueError('Workspace index entry is outside the allowed analysis roots')
                repository, accession = path.parent.parent.name, path.parent.name
                if repository in REPOSITORIES:
                    locations.append((repository,accession,path))
        for repository, accession, workspace in locations:
            preflight = workspace / 'provenance' / 'raw-metadata-preflight.json'
            if not preflight.is_file():
                continue
            if progress:
                progress(f'Reading header metadata: {repository} {accession} {workspace.name}')
            try:
                data = preflight.read_bytes()
                value = json.loads(data.decode('utf-8-sig'))
                records = value if isinstance(value, list) else value.get('files') or value.get('records') or [value]
                manifest_path = workspace / 'provenance' / 'run-manifest.json'
                manifest = _json(manifest_path) if manifest_path.is_file() else {}
                project = manifest.get('project') or {}
                if project.get('repository', repository) != repository or project.get('accession', accession) != accession:
                    raise ValueError('Manifest study binding disagrees with its workspace')
                unit_ids = set(workspace_units[norm(workspace)])
                if project.get('analysis_unit_id'):
                    unit_ids.add(project['analysis_unit_id'])
                digest = hashlib.sha256(data).hexdigest()
                connection.execute('INSERT OR IGNORE INTO header_source VALUES(?,?,?,?)',
                                   (digest, str(preflight), 'raw-metadata-preflight', gzip.compress(data, mtime=0)))
                for index, record in enumerate(records):
                    if not isinstance(record, dict):
                        continue
                    path = _value(record, 'source', 'filePath') or ''
                    url, object_hash, member = _locate(path, manifest)
                    file_key = _hash([repository, accession, url, member, object_hash] if url else ['unattributed', digest, index])
                    identifier = _hash([file_key, digest, index])
                    connection.execute('INSERT OR IGNORE INTO file_observation VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                        (identifier, file_key, repository, accession, url, object_hash, member, digest, index,
                         path, str(_value(record, 'source', 'readerVersion') or ''), canonical_json(header_fields(record))))
                    for uid in unit_ids:
                        matched = curated[(uid, norm(workspace))]
                        # Exact member first; a bare event filename is accepted only when it is unambiguous in this preflight.
                        is_curated = bool(member and member in matched)
                        if not is_curated and basename(member) in matched:
                            is_curated = sum(basename(_value(r, 'source', 'filePath')) == basename(path)
                                             for r in records if isinstance(r, dict)) == 1
                        coverage = 'triage_member_verified' if is_curated else 'member_match_required' if url else 'unattributed_object'
                        connection.execute('INSERT OR IGNORE INTO observation_attribution VALUES(?,?,?,?,?,?)',
                            (identifier, uid, str(workspace), coverage, int(is_curated), canonical_json({'preflight': str(preflight)})))
                stats['workspaces'] += 1
                connection.commit()
            except (OSError, ValueError, TypeError) as error:
                stats['errors'].append({'path': str(preflight), 'error': str(error)})
        connection.commit()
        stats['records'] = connection.execute('SELECT COUNT(*) FROM file_observation').fetchone()[0]
        stats['curated_records'] = connection.execute(
            'SELECT COUNT(*) FROM observation_attribution WHERE curated=1').fetchone()[0]
        stats['file_keys'] = connection.execute('SELECT COUNT(DISTINCT file_key) FROM file_observation').fetchone()[0]
        stats['unattributed_records'] = connection.execute("SELECT COUNT(*) FROM file_observation WHERE object_url='' ").fetchone()[0]
        return stats
    finally:
        connection.close()


def observation_evidence(row, *, partial=False):
    """Keep low confidence, never promote it based on a triage label or repeated observations."""
    fields = json.loads(row['fields_json'])
    items = []
    mappings = {
        'polarity': ('ion_mode', {'PolaritySwitching': 'Switching', 'Switching': 'Switching', 'Positive': 'Positive', 'Negative': 'Negative'}),
        'method': ('acquisition_mode', {value: value for value in ACQUISITION if value not in {'Unknown', 'Mixed'}}),
        'separation': ('separation', {'LiquidChromatography': 'LC-MS', 'GasChromatography': 'GC-MS',
                                     'CapillaryElectrophoresis': 'CE-MS', 'DirectInfusion': 'DI-MS'}),
        'hasIonMobility': ('ion_mobility', {True: 'Enabled', False: 'Disabled'}),
        'fragmentation': ('fragmentation', {'CID': 'CID/HCD', 'HCD': 'CID/HCD', 'EAD': 'EAD', 'OAD': 'OAD', 'ETD': 'ETD', 'UVPD': 'UVPD'}),
    }
    for key, (field, values) in mappings.items():
        fact = fields[key]
        raw = fact.get('value')
        canonical = values.get(raw) if isinstance(raw, (str, bool)) else None
        confidence = float(fact.get('confidence') or 0)
        decisive = confidence >= 0.8 and fact.get('source') != 'Derived'
        if key == 'method' and partial and canonical in {'PRM', 'FullScan', 'Product-ion only'}:
            decisive = False
        if key == 'separation' and fact.get('source') == 'Derived':
            # A vendor/model default is not an observed chromatographic separation.
            canonical = None
        if canonical:
            items.append(Evidence(field, 'raw_header', row['observation_id'], key, str(raw), canonical,
                                  HEADER_RULE, confidence=confidence, decisive=decisive))
    fact = fields['model']
    if fact.get('value'):
        confidence = float(fact.get('confidence') or 0)
        for field, value in (('instrument', fact['value']), ('instrument_class', instrument_class(fact['value']))):
            if value != 'Unknown':
                items.append(Evidence(field, 'raw_header', row['observation_id'], 'instrument.model', fact['value'], value,
                                      HEADER_RULE, confidence=confidence, decisive=confidence >= .8))
    return items


class HeaderStore:
    def __init__(self, path):
        self.connection = open_read_only(path)
        self.path = Path(path)
        self._studies = {}

    def close(self):
        self.connection.close()

    def _study(self, repository, accession):
        key = repository, accession
        if key not in self._studies:
            self._studies[key] = [dict(row) for row in self.connection.execute(
                'SELECT f.*,a.unit_id,a.curated,a.coverage,a.workspace FROM file_observation f '
                'JOIN observation_attribution a USING(observation_id) WHERE f.repository=? AND f.accession=?', key)]
        return self._studies[key]

    def project(self, repository, accession, unit, *, unit_ids=(), all_units=None):
        from .offline_reparse import member_names

        names = {norm(name) for name in member_names(unit)}
        names_by_base=defaultdict(set)
        for name in names:
            names_by_base[basename(name)].add(name)
        ids = set(unit_ids)
        parent = bool(unit.get('parent_source_subrecord_id') and
                      unit.get('source_subrecord_id') != unit.get('parent_source_subrecord_id'))
        rows = self._study(repository, accession)
        object_urls = {str(f.get('url') or f.get('download_url') or '') for f in unit.get('files') or []} - {''}
        rows = [row for row in rows if not object_urls or row['object_url'] in object_urls]
        owners=defaultdict(dict)
        for candidate in all_units or []:
            for file in candidate.get('files') or []:
                url=file.get('url') or file.get('download_url')
                if url:
                    owners[url][candidate.get('source_subrecord_id')]=candidate
        def stem(name):
            return re.sub(r'\.(?:raw|wiff2?|mzml|mzxml|lcd|qgd|cdf|d)$','',basename(name),flags=re.I)
        extensionless={name for name in names if stem(name)==basename(name)}
        extensionless_by_base=defaultdict(set)
        for name in extensionless:
            extensionless_by_base[basename(name)].add(name)
        stems=defaultdict(set)
        for row in rows:
            if row['object_url']:
                stems[stem(row['member_path'] or row['source_path'])].add(row['file_key'])
        by_base = defaultdict(set)
        for row in rows:
            if row['object_url']:
                by_base[basename(row['member_path'] or row['source_path'])].add(row['file_key'])
        selected = {}
        matched_names = set()
        curated_count = 0
        technical_routes=set()
        for row in rows:
            if not row['object_url']:
                continue
            member = row['member_path'] or basename(row['source_path'])
            exact = {member} if member in names and len(by_base[basename(member)]) == 1 else set()
            fallback = names_by_base.get(basename(member),set()) if len(by_base[basename(member)]) == 1 else set()
            curated_match = row['unit_id'] in ids and bool(row['curated']) and not parent
            stem_matches=extensionless_by_base.get(stem(member),set()) if len(stems[stem(member)])==1 else set()
            candidates=list(owners[row['object_url']].values())
            polarity=json.loads(row['fields_json'])['polarity']
            observed=polarity.get('value') if float(polarity.get('confidence') or 0)>=.8 else None
            matching_owners=[c for c in candidates if c.get('ion_mode')==observed]
            routing=False
            if candidates and not curated_match:
                if len(candidates)==1 and candidates[0].get('source_subrecord_id')==unit.get('source_subrecord_id'):
                    routing=True
                elif observed in {'Positive','Negative'} and len(matching_owners)==1:
                    if matching_owners[0].get('source_subrecord_id')!=unit.get('source_subrecord_id'):
                        continue
                    routing=True
            if not (exact or fallback or curated_match or stem_matches or routing):
                continue
            # An object shared across technical units is not enough: member evidence above is required.
            previous = selected.get(row['observation_id'])
            if previous is None or not (previous['curated'] and previous['unit_id'] in ids):
                selected[row['observation_id']] = row
            matched_names.update(exact or fallback or stem_matches)
            if routing and not (exact or fallback or stem_matches):
                technical_routes.add(row['observation_id'])
            curated_count += int(curated_match)
        preferred_keys = {r['file_key'] for r in selected.values() if r['curated'] and r['unit_id'] in ids}
        selected = {key:row for key,row in selected.items() if row['file_key'] not in preferred_keys
                    or (row['curated'] and row['unit_id'] in ids)}
        curated_selection={key:row for key,row in selected.items() if row['curated'] and row['unit_id'] in ids}
        if curated_selection:
            selected=curated_selection
        matched_names=set()
        unmapped_keys=set()
        for row in selected.values():
            member=row['member_path'] or basename(row['source_path'])
            matched=({member} if member in names and len(by_base[basename(member)])==1 else set())
            if len(by_base[basename(member)])==1:
                matched.update(names_by_base.get(basename(member),set()))
            if len(stems[stem(member)])==1:
                matched.update(extensionless_by_base.get(stem(member),set()))
            matched_names.update(matched)
            if not matched:
                unmapped_keys.add(row['file_key'])
        partial = not names or len(matched_names) < len(names)
        class_decision_required=bool(unmapped_keys) or bool(curated_selection and partial)
        evidence = [item for row in selected.values() for item in observation_evidence(row, partial=partial)]
        file_modes=defaultdict(set)
        verified_ids=set()
        for row in selected.values():
            for item in observation_evidence(row,partial=False):
                if item.field=='acquisition_mode' and item.decisive:
                    file_modes[row['file_key']].add(item.canonical_value)
                    verified_ids.add(row['observation_id'])
        modes_across_files=set().union(*file_modes.values()) if file_modes else set()
        heterogeneous=(len(modes_across_files)>1 and all(len(values)==1 for values in file_modes.values()))
        if heterogeneous:
            evidence=[replace(item,canonical_value=None)
                      if item.field=='acquisition_mode' and item.source in verified_ids and item.confidence>=.8
                      else item for item in evidence]
            evidence.append(Evidence('acquisition_mode','raw_header',_hash(sorted(verified_ids)),
                'distinct_file_modes',','.join(sorted(modes_across_files)),'Mixed',HEADER_RULE+'.distinct_file_modes',
                confidence=min(float(json.loads(r['fields_json'])['method']['confidence'])
                               for r in selected.values() if r['observation_id'] in verified_ids)))
        modes = {item.canonical_value for item in evidence if item.field == 'acquisition_mode' and item.decisive}
        dispositions = []
        if heterogeneous:
            dispositions.append({'code':'mixed_acquisition_requires_subunits','scope':'review',
                                 'details':{'modes':sorted(modes_across_files),'basis':'Different files, not contradictory readings of one file'}})
        if modes and modes <= {'FullScan'} and not partial:
            dispositions.append({'code': 'fullscan_only', 'scope': 'execution', 'details': {'coverage': 'complete'}})
        if modes and modes <= {'Product-ion only'} and not partial:
            dispositions.append({'code': 'product_ion_only', 'scope': 'execution', 'details': {}})
        if modes and modes <= {'PRM'}:
            dispositions.append({'code': 'prm', 'scope': 'execution', 'details': {}})
        for item in evidence:
            if item.decisive and ((item.field == 'fragmentation' and item.canonical_value in {'EAD','OAD','ETD','UVPD'})
                                 or (item.field == 'ion_mobility' and item.canonical_value == 'Enabled')):
                dispositions.append({'code': 'non_cid_fragmentation' if item.field == 'fragmentation' else 'ion_mobility',
                                     'scope': 'review' if partial else 'execution',
                                     'details': {'observation': item.source, 'value': item.canonical_value}})
        # Keep all historical outcomes; only the original unsplit unit is eligible for a terminal disposition.
        outcomes = [dict(row) for row in self.connection.execute(
            'SELECT * FROM campaign_outcome WHERE repository=? AND accession=?', (repository, accession)) if row['unit_id'] in ids]
        for outcome in outcomes:
            detail = json.loads(outcome['details_json'])
            previous_scope = {basename(value).casefold() for value in detail.get('member_scope') or []}
            same_scope = (not class_decision_required and bool(names and previous_scope)
                          and {basename(value).casefold() for value in names} == previous_scope)
            dispositions.append({'code': outcome['code'], 'scope': 'execution' if same_scope and not parent else 'historical-campaign',
                                 'details': detail})
        return evidence, {'observations': len(selected), 'file_keys': len({r['file_key'] for r in selected.values()}),
            'expected_members': len(names), 'matched_members': len(matched_names), 'partial': partial,
            'curated_observations':len(curated_selection),'technical_member_routes':len(technical_routes & selected.keys()),
            'class_decision_required':class_decision_required,
            'selected_members':[{'url':r['object_url'],'sha256':r['object_sha256'],'member':r['member_path']}
                                for r in {r['file_key']:r for r in selected.values()}.values()],
            'acquisition_modes_observed':sorted(modes_across_files),'dispositions': dispositions}


def import_headers(destination, store):
    destination.executescript(SQL)
    counts = {}
    for name in TABLES:
        columns = [row[1] for row in store.connection.execute(f'PRAGMA table_info({name})')]
        destination.executemany(f"INSERT INTO {name} VALUES({','.join('?' for _ in columns)})",
                                store.connection.execute(f'SELECT * FROM {name}'))
        counts[name] = destination.execute(f'SELECT COUNT(*) FROM {name}').fetchone()[0]
    return counts
